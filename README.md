# Pump Sprint: regime-gated pullback bot, 22 mints, hard stops

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a/efrendi111094-crypto/makefun-pump-sprint-20261221/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a/efrendi111094-crypto/makefun-pump-sprint-20261221/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a)

Deterministic paper-trading bot for the make.fun Pump.fun 6H Paper
Sprint (`pumpfun-replay/v2`, NDJSON over stdio, Python standard
library only). It buys only mid-curve coins with real SOL reserve,
proven run-up, a pullback from the peak, and still-positive recent
net buy flow from several distinct buyers — small fixed size, at
most four concurrent positions, stop-loss / take-profit / trailing
stop / time stop, a long halt after two consecutive stop-outs, and
pace-based tiny filler orders so the 20-distinct-mints guardrail is
met without chasing.

Built for [make.fun](https://make.fun) — join with referral
`tzrh51cg`: https://make.fun/r/tzrh51cg
