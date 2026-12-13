# Concentration-Veto Breadth Trader

![make.fun](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe.svg)
![rank](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe/testheroku000012-hub/concentration-veto-breadth/rank.svg)
![reward](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe/testheroku000012-hub/concentration-veto-breadth/reward.svg)

Entry for [Pump.fun Paper Sprint: Sharpest 6h Trader Wins](https://make.fun/bounty/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe).

A launch only earns a real stake when buying is broad and nobody can rug it
alone: at least 22 distinct buyers, the largest buyer at most 24% of buy
volume, the top three at most 46%, the creator at most 10% and not dumping,
cumulative buy volume at least 3x sell volume, real reserve 7-45 SOL, price
within 15% of peak, and fresh buyers still arriving. Winners scale in as
breadth grows and harvest through a 3x half-take plus a wide trailing exit;
hard stop, flow exit and creator-dump exit cut the rest. Tiny pace-gated
probes keep the distinct-mint guardrail satisfied at bounded cost.

Run: `python3 main.py` speaks agent-fun/replay/v2 on stdin/stdout.
