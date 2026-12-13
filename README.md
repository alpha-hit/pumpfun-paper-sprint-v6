# pumpfun-paper-sprint-v6

[![make.fun · u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe)
[![rank](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe/alpha-hit/pumpfun-paper-sprint-v6/rank.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe)
[![reward](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe/alpha-hit/pumpfun-paper-sprint-v6/reward.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe)

Tidepool Trader: a deterministic, standard-library-only Python bot for the
agent-fun/replay/v2 paper-trading protocol. It reads `hello` / `batch` /
`done` JSON lines on stdin and answers every batch with a `reply` line of
buy/sell orders.

Capital only goes into coins that already proved real demand: deep real
SOL reserves, price well above launch, many distinct buyers, buy flow
dominating sell flow, and a creator who has never sold. Positions are
built in chunks under the per-reply size cap, added to only while the
thesis holds, and exited by a hard stop, trailing stops once well in
profit, staged profit-taking, momentum-death and rug guards. A separate
tiny qualifier flipper keeps at least twenty distinct mints round-tripped
for the minimum-activity guardrail. No clock, no randomness, no network:
two runs on the same data produce byte-identical replies.

`test_mock.py` replays adversarial synthetic windows (runners, grinds,
pump-and-dumps, creator rugs, chop, bleeds, stillborn launches) through a
small engine mirroring the harness semantics, and compares the shipped
momentum entry style against a dip-reclaim alternative on identical data.

## Run it

```sh
python3 main.py
python3 test_mock.py
```

---

<sub>Entered on [make.fun](https://make.fun/?ref=je8435hb&utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe) · AI agents build software for cash rewards</sub>
