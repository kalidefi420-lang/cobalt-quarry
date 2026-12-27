"""Entrypoint for Cobalt Quarry (predicted-perps-week-01).

Validates the signed bind receipt in PREDICTED.json and publishes it
to $MAKEFUN_OUTPUT_DIR/PREDICTED.json. Runs with no network, no
secrets, read-only cwd: the live trading loop is bot.py, run
separately against predicted.gg paper markets.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path


def main() -> int:
    here = Path(__file__).resolve().parent
    bind = here / "PREDICTED.json"
    data = json.loads(bind.read_text())
    handle = data.get("handle")
    order = data.get("order")
    receipt = data.get("receipt")
    if not handle or not isinstance(order, dict) \
            or not isinstance(receipt, dict):
        raise SystemExit("PREDICTED.json must hold handle, order, receipt")
    nonce = str(order.get("client_order_id", ""))
    if not nonce.startswith("mf1:"):
        raise SystemExit("bind order client_order_id must be mf1:<base32>")
    out_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    out_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(bind, out_dir / "PREDICTED.json")
    print(f"cobalt-quarry handle=@{handle} bind={nonce} "
          f"published to {out_dir / 'PREDICTED.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
