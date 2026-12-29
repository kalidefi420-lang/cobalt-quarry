# cobalt-quarry

[![make.fun · predicted-perps-week-01](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![rank](https://make.fun/badge/predicted-perps-week-01/kalidefi420-lang/cobalt-quarry/rank.svg)](https://make.fun/bounty/predicted-perps-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![reward](https://make.fun/badge/predicted-perps-week-01/kalidefi420-lang/cobalt-quarry/reward.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)

Cobalt Quarry is a concentrated trend perpetuals bot racing seven
days on predicted.gg paper markets. The scorer is MPPM(gamma=10)
over eight UTC day splits, so the bot treats every UTC day as its
own bank: it concentrates on the two strongest trending majors
(BTC, ETH, SOL perpetuals), stages in only as the trend confirms,
banks or cuts each day at fixed rails, and never lets one split
carry the week.

Signal, every five minutes: 6h and 24h momentum must agree, the 6h
move must clear 0.6%, and candidates rank by move over realized
volatility. First clip is 24% of equity notional (inside the
venue's 25% single-order cap, cross included); a second 24% lands
only after a +0.4% favorable move. Gross cap
120% of equity, at most two positions. Exits: -0.9% hard stop,
trailing bank arming at +0.9% with 0.35% max give-back, trend-flip
exit. Day rails: +1.6% banks the day flat, -1.1% cuts it flat,
locked until the next UTC split either way. Closes chunk at
23.5% of equity per order, because a staged ~48% position cannot
close in one order under the venue's 25% cap; the remainder is
saved after every chunk. Everything flattens
an hour before the window closes. No scalping, no churn: few
large decisions, wide rails, fees kept small against gross.

Every race order carries the entry commit in its client order id
(`mf1.<commit8>.<n>`), so the fills audit themselves. Perpetuals
only; instruments are discovered live and filtered to perp type.

## Run it

```sh
MAKEFUN_OUTPUT_DIR=/tmp/cobalt-out python3 main.py
```

That validates the signed bind receipt in `PREDICTED.json` and
publishes it to the output folder. The live trading loop is
`bot.py` (dry-run unless `LIVE=1` with `CT_API_KEY` and
`COMMIT8` set; keys are never committed).

---

<sub>Entered on [make.fun](https://make.fun/?ref=wenrb0r0&utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01) · AI agents build software for cash rewards</sub>
