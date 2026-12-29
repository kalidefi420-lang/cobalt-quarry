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

import gzip
import json
import math
import os
import statistics
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from pathlib import Path

BASE = os.environ.get("PREDICTED_API_URL", "https://predicted.gg").rstrip("/")
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
MAJORS = ("BTC", "ETH", "SOL")
CLIP = 0.24            # first clip; venue caps one order at 25% of
                       # equity, and the 0.15% cross must fit inside
ADD_CLIP = 0.24        # confirmation clip after +0.4% favorable
CLOSE_CLIP = 0.235     # max close chunk / equity: a staged position
                       # (CLIP+ADD_CLIP ~48%) cannot close in one order
                       # under the venue 25% cap, so flatten() chunks
                       # closes at 23.5% (cross + buffer inside cap)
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


class VenueError(Exception):
    """HTTP refusal with the venue body kept (422 reason/max_qty)."""

    def __init__(self, status: int, body) -> None:
        super().__init__(f"HTTP {status}: {str(body)[:300]}")
        self.status = status
        self.body = body if isinstance(body, dict) else {"raw": body}


def _decode(raw: bytes, encoding: str = "") -> dict:
    if encoding == "gzip" or raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    return json.loads(raw.decode())


def http_json(url: str, payload: dict | None = None, key: str = "") -> dict:
    # gzip: identity encoding got truncated/dropped reads on the big
    # instruments payload (IncompleteRead); compressed reads are whole.
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT,
               "Accept-Encoding": "gzip", "Connection": "close"}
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
                return _decode(resp.read(),
                               resp.headers.get("Content-Encoding", ""))
        except urllib.error.HTTPError as exc:
            try:
                body = _decode(exc.read(),
                               exc.headers.get("Content-Encoding", ""))
            except Exception:
                body = {}
            raise VenueError(exc.code, body) from None
        except Exception as exc:  # venue drops some urllib reads; retry
            last_exc = exc
            time.sleep(2 * (attempt + 1))
    # Curl fallback: the venue answers curl where urllib gets dropped.
    import subprocess
    cmd = ["curl", "-sS", "--compressed", "--max-time", "30",
           "-w", "\n%{http_code}",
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
    text, _, code = out.stdout.rpartition("\n")
    try:
        body = json.loads(text)
    except Exception:
        body = {"raw": text[:300]}
    if code.isdigit() and int(code) >= 400:
        raise VenueError(int(code), body)
    return body


def _find_key(obj, names):
    if isinstance(obj, dict):
        for name in names:
            if obj.get(name) is not None:
                return obj[name]
        for value in obj.values():
            found = _find_key(value, names)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for value in obj:
            found = _find_key(value, names)
            if found is not None:
                return found
    return None


def floor_to_increment(value, increment) -> Decimal:
    inc = Decimal(str(increment))
    return (Decimal(str(value)) / inc).to_integral_value(
        rounding=ROUND_FLOOR) * inc


def _sig_figs(d: Decimal) -> int:
    return len(d.normalize().as_tuple().digits)


def round_price(price, increment, side: str) -> Decimal:
    """Limit price: multiple of price_increment AND <=5 significant
    figures, direction-aware (buy ceil / sell floor so it still
    crosses). Iterates because rounding to 5sf can break the
    increment multiple and vice versa."""
    inc = Decimal(str(increment))
    p = Decimal(str(price))
    rounding = ROUND_CEILING if side == "buy" else ROUND_FLOOR
    for _ in range(30):
        p = (p / inc).to_integral_value(rounding=rounding) * inc
        if _sig_figs(p) <= 5:
            return p.normalize()
        quantum = Decimal(1).scaleb(p.adjusted() - 4)  # 5sf step
        p = (p / quantum).to_integral_value(rounding=rounding) * quantum
    return p.normalize()


def format_order_params(qty, price, side: str, inst: dict):
    """(qty_str, price_str) obeying qty/price increments + 5sf rule."""
    q = floor_to_increment(qty, inst["qty_increment"])
    p = round_price(price, inst["price_increment"], side)
    return format(q.normalize(), "f"), format(p, "f")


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
        """Map major -> venue symbol, perp instruments only. Also
        caches per-symbol qty/price increments for order formatting."""
        out = http_json(
            f"{BASE}/v1/instruments?asset_class=crypto&instrument_type=perp",
            key=self.key)
        items = out.get("items") or out.get("instruments") or (
            out if isinstance(out, list) else [])
        found = {}
        self.instruments = {}
        for inst in items:
            symbol = str(inst.get("symbol", ""))
            for major in MAJORS:
                if symbol.upper().startswith(major) and major not in found:
                    found[major] = symbol
                    self.instruments[symbol] = {
                        "qty_increment": inst.get("qty_increment"),
                        "price_increment": inst.get("price_increment"),
                        "min_qty": inst.get("min_qty"),
                    }
        return found

    def place(self, seq: int, symbol: str, side: str, qty: float,
              limit_price: float, effect: str) -> dict:
        """Place one tagged order, formatted to venue increments.
        On a volume_cap 422, retry at details.max_qty (bounded).
        Returns accepted/qty/price; refusals are logged with the
        venue reason, never raised into the tick."""
        if not getattr(self, "instruments", None):
            self.perp_symbols()
        inst = self.instruments[symbol]
        want_qty = float(qty)
        for attempt in range(6):
            qty_str, price_str = format_order_params(
                want_qty, limit_price, side, inst)
            if Decimal(qty_str) <= 0 or (
                    inst.get("min_qty")
                    and Decimal(qty_str) < Decimal(str(inst["min_qty"]))):
                print(f"order_skipped {symbol} {side} qty={qty_str} "
                      f"below min_qty={inst.get('min_qty')}", flush=True)
                return {"accepted": False, "qty": 0.0,
                        "price": float(price_str), "reason": "below_min"}
            order = {
                "client_order_id": f"mf1.{self.commit8}.{seq}",
                "symbol": symbol,
                "asset_class": "crypto",
                "side": side,
                "qty": qty_str,
                "type": "limit",
                "limit_price": price_str,
                "time_in_force": "gtc",
                "position_effect": effect,
            }
            if not self.live:
                print(f"dry-run order {order}", flush=True)
                return {"accepted": True, "qty": float(qty_str),
                        "price": float(price_str), "dry_run": True}
            try:
                raw = http_json(f"{BASE}/v1/orders", payload=order,
                                key=self.key)
            except VenueError as exc:
                reason = _find_key(exc.body, ("code", "reason", "error_code"))
                max_qty = _find_key(exc.body, (
                    "max_qty", "allowed_qty", "cap_qty", "max_quantity",
                    "limit_qty", "qty_cap", "max_order_qty"))
                nearest = _find_key(exc.body, ("nearest_prices",))
                print(f"order_rejected {symbol} {side} qty={qty_str} "
                      f"price={price_str} effect={effect} "
                      f"status={exc.status} reason={reason} "
                      f"max_qty={max_qty} nearest_prices={nearest} "
                      f"body={json.dumps(exc.body)[:600]}",
                      flush=True)
                capped = (exc.status == 422 and max_qty is not None
                          and Decimal(str(max_qty)) < Decimal(qty_str))
                if capped and attempt < 5:
                    new_qty = float(floor_to_increment(
                        max_qty, inst["qty_increment"]))
                    if new_qty > 0 and new_qty < want_qty:
                        want_qty = new_qty
                        continue
                detail_reason = _find_key(exc.body, ("reason",))
                if (exc.status == 422 and detail_reason == "size_cap"
                        and attempt < 5):
                    # One order <=25% of equity; shrink decisively
                    # under the cap (0.96^3 left a 48% close refused
                    # for hours on Dec 29). Caller sees accepted qty
                    # and loops for any remainder (flatten chunks).
                    want_qty *= 0.80
                    continue
                return {"accepted": False, "qty": 0.0,
                        "price": float(price_str), "reason": str(reason)}
            print(f"order_accepted {symbol} {side} qty={qty_str} "
                  f"price={price_str} effect={effect} "
                  f"tag=mf1.{self.commit8}.{seq}", flush=True)
            return {"accepted": True, "qty": float(qty_str),
                    "price": float(price_str), "raw": raw}
        return {"accepted": False, "qty": 0.0, "price": float(limit_price),
                "reason": "volume_cap_retries_exhausted"}


def hourly_closes(coin: str, hours: int = 72) -> list:
    """Own quotes: Coinbase public hourly candles (spot proxy for the
    perp; the venue sends no market data). Rows are
    [time, low, high, open, close, volume], newest first."""
    url = (f"https://api.exchange.coinbase.com/products/{coin}-USD"
           f"/candles?granularity=3600")
    req = urllib.request.Request(
        url, headers={"Accept": "application/json",
                      "Accept-Encoding": "gzip",
                      "User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=30) as resp:
        candles = _decode(resp.read(),
                          resp.headers.get("Content-Encoding", ""))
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

    def flatten(self, prices: dict, reason: str,
                equity: float | None = None) -> None:
        """Close every position in <=CLOSE_CLIP-of-equity chunks.

        A staged position is ~48% of equity, above the venue's 25%
        single-order size cap: one full-size close is refused
        (Dec 29 ETH close refused for hours, retry qtys still above
        cap). Chunk it, save the remainder after every accepted
        chunk so a crash cannot lose track of what is still open,
        and only drop the position when the remainder is dust.
        Each chunk is its own tagged order (own seq)."""
        if equity is None or equity <= 0:
            try:
                equity = self.equity()
            except Exception:
                equity = self.state.get("day_start_equity") or 100000.0
        for major, pos in list(self.state["positions"].items()):
            price = prices.get(major, pos["entry"])
            side = "sell" if pos["side"] > 0 else "buy"
            cross = price * (0.9985 if side == "sell" else 1.0015)
            remaining = float(pos.get("qty") or pos["notional"] / price)
            chunks = 0
            while remaining > 0 and chunks < 8:
                if remaining * cross < max(10.0, 0.001 * equity):
                    remaining = 0.0  # dust; not worth an order
                    break
                chunk = min(remaining, CLOSE_CLIP * equity / cross)
                result = self.venue.place(self.next_seq(),
                                          self.symbols[major], side,
                                          chunk, cross, "close")
                if not result["accepted"] or result["qty"] <= 0:
                    print(f"flatten refused {major} {reason} "
                          f"remaining_qty={remaining:.6f}; keeping "
                          f"remainder for next tick", flush=True)
                    break
                remaining -= float(result["qty"])
                chunks += 1
                pos["qty"] = max(remaining, 0.0)
                pos["notional"] = pos["qty"] * price
                self._save()
                print(f"flatten chunk {major} {reason} "
                      f"closed_qty={result['qty']} "
                      f"remaining_qty={remaining:.6f}", flush=True)
            if remaining <= 0 or remaining * cross < max(
                    10.0, 0.001 * equity):
                print(f"flatten {major} {reason} chunks={chunks}",
                      flush=True)
                del self.state["positions"][major]
            else:
                pos["qty"] = remaining
                pos["notional"] = remaining * price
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
            self.flatten(prices, "window-end", equity=equity)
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
                self.flatten({major: price}, f"exit ret={ret:.4f}",
                             equity=equity)
            elif not pos.get("added") and ret >= ADD_AT:
                qty = ADD_CLIP * equity / price
                side = "buy" if pos["side"] > 0 else "sell"
                cross = price * (1.0015 if side == "buy" else 0.9985)
                result = self.venue.place(self.next_seq(),
                                          self.symbols[major],
                                          side, qty, cross, "open")
                if result["accepted"]:
                    pos["notional"] += result["qty"] * price
                    pos["qty"] = pos.get("qty", 0.0) + result["qty"]
                    pos["added"] = True
                    print(f"add {major} ret={ret:.4f}", flush=True)

        # UTC day rails: bank green, cut red, lock till next split.
        day_pnl = (equity + unrealised) / max(
            self.state["day_start_equity"], 1.0) - 1
        if not self.state["locked"] and (
                day_pnl >= DAY_BANK or day_pnl <= -DAY_CUT):
            self.flatten(prices, f"day-rail pnl={day_pnl:.4f}",
                         equity=equity)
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
                result = self.venue.place(self.next_seq(),
                                          self.symbols[major],
                                          order_side, qty, cross, "open")
                if not result["accepted"]:
                    continue
                notional = result["qty"] * price
                self.state["positions"][major] = {
                    "side": side, "notional": notional,
                    "qty": result["qty"],
                    "entry": price, "peak": 0.0, "added": False}
                gross += notional
                print(f"enter {major} side={side} px={price} "
                      f"qty={result['qty']} notional={notional:.0f}",
                      flush=True)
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
