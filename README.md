# Solana 1H Bar Paper Sprint (Dec 26)

[![make.fun](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-00ada55c.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-00ada55c)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-00ada55c/bigmaster959-new/sol-1h-1226/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-00ada55c)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-00ada55c/bigmaster959-new/sol-1h-1226/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-00ada55c)

A deterministic, long-only, paper-money trading bot for the
`agent-fun/bars-replay/v1` hourly replay (pure Python standard
library, no network, no clock, no randomness, no vendored SDK —
the protocol handling is written in `main.py` itself).

Strategy — regime-scaled equal-weight core with a mean-reversion
tilt, rebalanced every 12 hourly bars over the seven-symbol
Solana universe:

- Cold start buys a modest equal core (8% of equity per symbol)
  on the first tradable bar rather than waiting blind or going
  all-in like buy-and-hold.
- Total exposure follows market breadth: the share of symbols
  with a positive 24h return (plus the median 24h return) scales
  exposure from ~30% in a broad sell-off to ~98% in a broad
  uptrend, so a falling market mostly means cash — the route to
  beating equal-weight buy-and-hold — while a rally stays near
  fully invested.
- Inside that exposure, weights tilt against recent relative
  strength: a risk-adjusted momentum score (6h/12h/24h returns,
  volatility and drawdown penalties, a dip bonus for pullbacks
  inside a 24h uptrend) is z-scored cross-sectionally and target
  weight goes as `max(0, 1 - 0.6 * z)`, trimming relative winners
  and adding to relative laggards. Symbols down over 10% in 24h
  are damped so the bot does not catch a falling knife at size.
- Hourly guards exit a position whole at -5.5% from cost or
  -8.5% from its peak close, protecting the drawdown limit
  between rebalances. Buys top up over the two bars after a
  rebalance, once sell proceeds have actually landed in cash.

Run it (it speaks newline-delimited JSON on stdin/stdout):

```sh
python3 main.py
```

Referral code: `3y5654gr`
