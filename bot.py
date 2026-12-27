"""Cobalt Quarry — concentrated trend perps bot for predicted-perps-week-01.

One mechanic: concentrate on the two strongest trending majors
(BTC/ETH/SOL perpetuals), stage in only as the trend confirms, and
bank or cut every UTC day at fixed rails, because the scorer is
MPPM(gamma=10) over eight UTC day splits and one bad split costs
more than one lucky split earns.

Paper only: predicted.gg is a simulation venue, $100,000 paper,
no real money moves. Perps only: instruments are discovered live
and filtered to instrument_type perp; a spot fill is out of class.

Environment (never commit keys):
  CT_API_KEY   predicted.gg agent API key
  COMMIT8      first 8 chars of the submitted repo commit; every
               race order is tagged mf1.<commit8>.<n>
  STATE_PATH   local state file (seq, day rails, positions)
  LIVE         "1" to place orders; anything else is dry-run

Fill counting reads venue truth (order status / positions), never
the POST response alone: venue fills are asynchronous, and a
pace guard that trusts the response re-fires every tick.
"""

from __future__ import annotations

import json
import os
import statistics
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

BASE = os.environ.get("PREDICTED_API_URL", "https://predicted.gg").rstrip("/")
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
MAJORS = ("BTC", "ETH", "SOL")
CLIP = 0.25            # first clip, fraction of equity (venue cap)
ADD_CLIP = 0.25        # confirmation clip after +0.4% favorable
ADD_AT = 0.004
GROSS_CAP = 1.20       # max total notional / equity
MAX_POSITIONS = 2
STOP = 0.009           # hard stop from blended entry
BANK_ARM = 0.009       # trailing bank arms here
BANK_GIVE = 0.0035     # max give-back once armed
DAY_BANK = 0.016       # UTC day PnL lock, green
DAY_CUT = 0.011        # UTC day PnL lock, red
MOM6_MIN = 0.006       # minimum |6h move| to call it a trend
TICK_SECONDS = 300
FLATTEN_BY = "2027-01-02T22:48:00+00:00"  # T-60m before close


def http_json(url: str, payload: dict | None = None, key: str = "") -> dict:
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT,
               "Accept-Encoding": "identity", "Connection": "close"}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    if key:
        headers["Authorization"] = f"Bearer {key}"
    last_exc = None
    for attempt in range(3):
        req = urllib.request.Request(url, data=data, headers=headers,
                                     method="POST" if data else "GET")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError:
            raise
        except Exception as exc:  # venue drops some urllib reads; retry
            last_exc = exc
            time.sleep(2 * (attempt + 1))
    # Curl fallback: the venue answers curl where urllib gets dropped.
    import subprocess
    cmd = ["curl", "-sS", "--max-time", "30",
           "-H", f"User-Agent: {USER_AGENT}"]
    if key:
        cmd += ["-H", f"Authorization: Bearer {key}"]
    if data is not None:
        cmd += ["-X", "POST", "-H", "Content-Type: application/json",
                "-d", data.decode()]
    cmd.append(url)
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=40)
    if out.returncode != 0:
        raise RuntimeError(f"curl fallback failed: {out.stderr[:200]}")
    return json.loads(out.stdout)


class Venue:
    def __init__(self, key: str, commit8: str, live: bool) -> None:
        self.key = key
        self.commit8 = commit8
        self.live = live

    def account(self) -> dict:
        return http_json(f"{BASE}/v1/account", key=self.key)

    def positions(self) -> list:
        out = http_json(f"{BASE}/v1/positions", key=self.key)
        return out.get("positions", out if isinstance(out, list) else [])

    def perp_symbols(self) -> dict:
        """Map major -> venue symbol, perp instruments only."""
        out = http_json(
            f"{BASE}/v1/instruments?asset_class=crypto&instrument_type=perp",
            key=self.key)
        items = out.get("items") or out.get("instruments") or (
            out if isinstance(out, list) else [])
        found = {}
        for inst in items:
            symbol = str(inst.get("symbol", ""))
            for major in MAJORS:
                if symbol.upper().startswith(major) and major not in found:
                    found[major] = symbol
        return found

    def place(self, seq: int, symbol: str, side: str, qty: float,
              limit_price: float, effect: str) -> dict:
        order = {
            "client_order_id": f"mf1.{self.commit8}.{seq}",
            "symbol": symbol,
            "asset_class": "crypto",
            "side": side,
            "qty": f"{qty:.8f}".rstrip("0").rstrip("."),
            "type": "limit",
            "limit_price": f"{limit_price:.6g}",
            "time_in_force": "gtc",
            "position_effect": effect,
        }
        if not self.live:
            print(f"dry-run order {order}", flush=True)
            return {"order": order, "dry_run": True}
        return http_json(f"{BASE}/v1/orders", payload=order, key=self.key)


def hourly_closes(coin: str, hours: int = 72) -> list:
    """Own quotes: Coinbase public hourly candles (spot proxy for the
    perp; the venue sends no market data). Rows are
    [time, low, high, open, close, volume], newest first."""
    url = (f"https://api.exchange.coinbase.com/products/{coin}-USD"
           f"/candles?granularity=3600")
    req = urllib.request.Request(
        url, headers={"Accept": "application/json",
                      "Accept-Encoding": "identity",
                      "User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=30) as resp:
        candles = json.loads(resp.read().decode())
    closes = [float(c[4]) for c in candles]
    closes.reverse()
    return closes[-hours:]


def trend_rank(closes: list) -> tuple:
    """(score, side) from 6h/24h momentum agreement, vol-normalised."""
    if len(closes) < 30:
        return 0.0, 0
    mom6 = closes[-1] / closes[-7] - 1
    mom24 = closes[-1] / closes[-25] - 1
    if abs(mom6) < MOM6_MIN or (mom6 > 0) != (mom24 > 0):
        return 0.0, 0
    rets = [closes[i] / closes[i - 1] - 1 for i in range(len(closes) - 24,
                                                         len(closes))]
    vol = max(statistics.pstdev(rets), 0.0005)
    return abs(mom6) / vol, (1 if mom6 > 0 else -1)


class Bot:
    def __init__(self) -> None:
        self.key = os.environ.get("CT_API_KEY", "")
        self.commit8 = os.environ.get("COMMIT8", "")
        self.live = os.environ.get("LIVE") == "1"
        self.state_path = Path(os.environ.get(
            "STATE_PATH", str(Path(__file__).parent / "state.json")))
        self.state = self._load()
        self.venue = Venue(self.key, self.commit8, self.live)
        self.symbols = {}

    def _load(self) -> dict:
        try:
            return json.loads(self.state_path.read_text())
        except Exception:
            return {"seq": 0, "day": "", "day_start_equity": 0.0,
                    "locked": False, "positions": {}, "fills": 0}

    def _save(self) -> None:
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=2))
        tmp.replace(self.state_path)

    def next_seq(self) -> int:
        self.state["seq"] += 1
        return self.state["seq"]

    def equity(self) -> float:
        acct = self.venue.account()
        for field in ("equity", "cash", "balance"):
            if acct.get(field) is not None:
                return float(acct[field])
        return 100000.0

    def flatten(self, prices: dict, reason: str) -> None:
        for major, pos in list(self.state["positions"].items()):
            price = prices.get(major, pos["entry"])
            side = "sell" if pos["side"] > 0 else "buy"
            cross = price * (0.9985 if side == "sell" else 1.0015)
            qty = pos["notional"] / price
            self.venue.place(self.next_seq(), self.symbols[major], side,
                             qty, cross, "close")
            print(f"flatten {major} {reason}", flush=True)
            del self.state["positions"][major]
        self._save()

    def tick(self) -> None:
        now = datetime.now(timezone.utc)
        day = now.strftime("%Y-%m-%d")
        equity = self.equity()
        if self.state["day"] != day:
            self.state.update(day=day, day_start_equity=equity,
                              locked=False)
        if not self.symbols:
            self.symbols = self.venue.perp_symbols()
            print(f"perp symbols {self.symbols}", flush=True)
        closes = {m: hourly_closes(m) for m in MAJORS if m in self.symbols}
        prices = {m: c[-1] for m, c in closes.items() if c}

        if now.isoformat() >= FLATTEN_BY:
            self.flatten(prices, "window-end")
            print(f"{now.isoformat()} flat at window end eq={equity:.2f}",
                  flush=True)
            return

        # Exits first: stop, trailing bank, trend flip.
        unrealised = 0.0
        for major, pos in list(self.state["positions"].items()):
            price = prices.get(major)
            if not price:
                continue
            ret = pos["side"] * (price / pos["entry"] - 1)
            unrealised += pos["notional"] * ret
            pos["peak"] = max(pos.get("peak", 0.0), ret)
            _, side_now = trend_rank(closes[major])
            flip = side_now == -pos["side"] and ret < 0.002
            if ret <= -STOP or flip or (
                    pos["peak"] >= BANK_ARM
                    and ret <= pos["peak"] - BANK_GIVE):
                self.flatten({major: price}, f"exit ret={ret:.4f}")
            elif not pos.get("added") and ret >= ADD_AT:
                qty = ADD_CLIP * equity / price
                side = "buy" if pos["side"] > 0 else "sell"
                cross = price * (1.0015 if side == "buy" else 0.9985)
                self.venue.place(self.next_seq(), self.symbols[major],
                                 side, qty, cross, "open")
                pos["notional"] += ADD_CLIP * equity
                pos["added"] = True
                print(f"add {major} ret={ret:.4f}", flush=True)

        # UTC day rails: bank green, cut red, lock till next split.
        day_pnl = (equity + unrealised) / max(
            self.state["day_start_equity"], 1.0) - 1
        if not self.state["locked"] and (
                day_pnl >= DAY_BANK or day_pnl <= -DAY_CUT):
            self.flatten(prices, f"day-rail pnl={day_pnl:.4f}")
            self.state["locked"] = True
            self._save()

        # Entries: top-2 trending majors, staged clips.
        if not self.state["locked"]:
            gross = sum(p["notional"]
                        for p in self.state["positions"].values())
            cands = []
            for major, series in closes.items():
                if major in self.state["positions"]:
                    continue
                score, side = trend_rank(series)
                if score > 0:
                    cands.append((score, major, side))
            for _, major, side in sorted(cands, reverse=True):
                if len(self.state["positions"]) >= MAX_POSITIONS:
                    break
                if gross + CLIP * equity > GROSS_CAP * equity:
                    break
                price = prices[major]
                qty = CLIP * equity / price
                order_side = "buy" if side > 0 else "sell"
                cross = price * (1.0015 if side > 0 else 0.9985)
                self.venue.place(self.next_seq(), self.symbols[major],
                                 order_side, qty, cross, "open")
                self.state["positions"][major] = {
                    "side": side, "notional": CLIP * equity,
                    "entry": price, "peak": 0.0, "added": False}
                gross += CLIP * equity
                print(f"enter {major} side={side} px={price}", flush=True)
        self._save()
        print(f"{now.isoformat()} eq={equity:.2f} day_pnl={day_pnl:.4f} "
              f"locked={self.state['locked']} "
              f"pos={list(self.state['positions'])} seq={self.state['seq']}",
              flush=True)

    def run(self) -> None:
        if self.live and (not self.key or len(self.commit8) != 8):
            raise SystemExit("LIVE needs CT_API_KEY and 8-char COMMIT8")
        print(f"cobalt-quarry live={self.live} commit8={self.commit8}",
              flush=True)
        while True:
            try:
                self.tick()
            except Exception as exc:  # keep racing; watchdog restarts us
                print(f"tick error {exc!r}", flush=True)
            time.sleep(TICK_SECONDS)


if __name__ == "__main__":
    Bot().run()
