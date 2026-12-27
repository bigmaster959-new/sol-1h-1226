#!/usr/bin/env python3
"""Regime-scaled core with a mean-reversion tilt, for agent-fun/bars-replay/v1.

Paper money only, long only, deterministic: no clock, no network, no
randomness, standard library only. The wire handling below is written
from the protocol description (one JSON line in, one reply line out per
batch); no SDK code is vendored.

Strategy sketch (hourly bars, seven-symbol Solana universe, 72h final):

* Cold start: on the first tradable bar, buy a modest equal core
  (8% of equity per priced symbol, ~56% invested) instead of waiting
  for indicators or going all-in blind like buy-and-hold.
* Every 12 bars (first at bar 12) targets are recomputed. Total
  exposure follows market regime: the share of symbols whose 24h
  return is positive (breadth) and the median 24h return scale
  exposure from ~30% in a broad sell-off up to ~98% in a broad
  uptrend. Sitting mostly in cash when everything falls is the main
  route to beating equal-weight buy-and-hold; staying near fully
  invested when breadth is strong avoids lagging it in a rally.
* Inside that exposure, weights tilt *against* recent relative
  strength: each symbol gets a risk-adjusted momentum score
  (6h/12h/24h log returns, volatility and drawdown-from-high
  penalties, a small dip bonus when a pullback sits inside a 24h
  uptrend), and target weight is proportional to
  ``max(0, 1 - 0.6 * z(score))``. At hourly horizons on these
  assets, trimming relative winners and adding to relative
  laggards (rebalancing premium / mean reversion) beat chasing
  momentum in local replay, in both the dev window and a mirrored
  uptrend version of it. A symbol in free fall (24h return under
  -10%) has its tilt weight damped so the bot does not catch the
  falling knife at full size.
* Between rebalances, hourly guards exit a position whole if it is
  down 5.5% from cost or 8.5% from its peak close since entry,
  protecting the 25% drawdown guardrail.
* Orders trade toward targets only on the rebalance bar and the
  next two bars (sell proceeds land at the next open, so buys top
  up once cash actually arrives), only when the gap exceeds 3% of
  equity, respecting the per-symbol weight cap, cash on hand, the
  minimum notional and the per-bar order cap. Slippage caps are
  200 bps on buys and 300 bps on sells (400 for guard exits).
"""

import json
import math
import sys

INIT_WEIGHT = 0.08          # per symbol on the first tradable bar
FIRST_REBALANCE = 12         # bars after trading starts
REBALANCE_EVERY = 12
TRADE_WINDOW = 2            # bars after a rebalance that may top up
TILT = 0.6                  # mean-reversion tilt strength
TRADE_THRESHOLD = 0.03      # min gap to target, as a share of equity
STOP_LOSS = 0.055           # exit if value <= cost * (1 - this)
TRAILING_STOP = 0.085       # exit if close <= peak close * (1 - this)
BUY_SLIPPAGE_BPS = 200
SELL_SLIPPAGE_BPS = 300
GUARD_SLIPPAGE_BPS = 400


class Bot:
    def __init__(self, hello):
        self.symbols = [s["symbol"] for s in hello.get("symbols", [])]
        self.meta = {s["symbol"]: s for s in hello.get("symbols", [])}
        self.caps = hello.get("caps", {})
        self.fees = hello.get("fees", {})
        self.quote_scale = int(hello.get("capital", {}).get("quote_scale", 6))
        self.warmup = int(hello.get("warmup_bars", 0) or 0)
        self.cash = 0
        self.equity = 0
        self.positions = {}   # symbol -> (qty, cost) as ints
        self.latest = {}      # symbol -> latest close (raw int)
        self.history = {s: [] for s in self.symbols}
        self.peaks = {}       # symbol -> peak close since position opened
        self.targets = {}
        self.last_rebalance = -10 ** 9
        self.order_seq = 0

    # -- account helpers -------------------------------------------------
    def value_of(self, symbol, qty):
        meta = self.meta.get(symbol)
        close = self.latest.get(symbol)
        if meta is None or close is None or qty <= 0:
            return 0
        scale = int(meta.get("qty_scale", 0)) + int(meta.get("price_scale", 0))
        return qty * close * 10 ** self.quote_scale // 10 ** scale

    def weight_room(self, symbol):
        cap_bps = int(self.caps.get("max_weight_bps", 10000))
        held = self.positions.get(symbol, (0, 0))[0]
        room = cap_bps * self.equity // 10000 - self.value_of(symbol, held)
        return room if room > 0 else 0

    def next_id(self):
        self.order_seq += 1
        return "o%d" % self.order_seq

    # -- signal ----------------------------------------------------------
    def score(self, symbol):
        h = self.history[symbol]
        total, weight_sum = 0.0, 0.0
        for look, weight in ((6, 0.25), (12, 0.35), (24, 0.40)):
            if len(h) > look and h[-1 - look] > 0:
                total += weight * math.log(h[-1] / h[-1 - look]) / math.sqrt(look)
                weight_sum += weight
        if weight_sum == 0:
            return 0.0
        total /= weight_sum
        rets = [math.log(h[j] / h[j - 1]) for j in range(max(1, len(h) - 16), len(h))
                if h[j - 1] > 0 and h[j] > 0]
        if len(rets) >= 5:
            mean = sum(rets) / len(rets)
            vol = math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets))
            total -= 0.08 * vol
            # Dip bonus: a pullback below the 12h mean inside a 24h uptrend.
            if len(h) > 24 and h[-1] > h[-25]:
                window = h[-12:]
                wmean = sum(window) / len(window)
                sd = math.sqrt(sum((x - wmean) ** 2 for x in window) / len(window))
                if sd > 0:
                    z = (h[-1] - wmean) / sd
                    if z < -0.7:
                        total += 0.0012 * min(2.0, -z - 0.7)
        if h:
            high = max(h[-24:])
            if high > 0:
                total -= 0.015 * max(0.0, 1.0 - h[-1] / high)
        return total

    def trend24(self, symbol):
        h = self.history[symbol]
        if len(h) > 24 and h[-25] > 0:
            return math.log(h[-1] / h[-25])
        if len(h) > 1 and h[0] > 0:
            return math.log(h[-1] / h[0])
        return 0.0

    def recompute_targets(self):
        priced = [s for s in self.symbols if s in self.latest]
        if not priced:
            self.targets = {}
            return
        scores = {s: self.score(s) for s in priced}
        trends = {s: self.trend24(s) for s in priced}
        breadth = sum(1 for s in priced if trends[s] > 0) / len(priced)
        median = sorted(trends.values())[len(priced) // 2]
        if breadth >= 0.57:
            exposure = 0.98
        elif breadth >= 0.43:
            exposure = 0.72
        elif median > -0.03:
            exposure = 0.48
        else:
            exposure = 0.30
        values = list(scores.values())
        mean = sum(values) / len(values)
        sd = math.sqrt(sum((v - mean) ** 2 for v in values) / len(values)) or 1e-9
        cap = int(self.caps.get("max_weight_bps", 10000)) / 10000.0
        raw = {}
        for s in priced:
            z = (scores[s] - mean) / sd
            weight = max(0.0, 1.0 - TILT * z)   # tilt against relative strength
            if trends[s] < -0.10:
                weight *= 0.35                   # damp free-falling names
            raw[s] = weight
        # Water-filling: split the exposure by raw weight, but any part
        # a symbol cannot take because of the per-symbol cap is
        # redistributed to the symbols still under the cap instead of
        # silently sitting in cash below the regime's exposure.
        targets = {s: 0.0 for s in priced}
        remaining = exposure
        pool = [s for s in priced if raw[s] > 0]
        while pool and remaining > 1e-12:
            total = sum(raw[s] for s in pool) or 1.0
            capped = [s for s in pool if remaining * raw[s] / total >= cap]
            if not capped:
                for s in pool:
                    targets[s] = remaining * raw[s] / total
                break
            for s in capped:
                targets[s] = cap
                remaining -= cap
                pool.remove(s)
        self.targets = targets

    # -- per-batch decision ----------------------------------------------
    def on_batch(self, seq, batch):
        for bar in batch.get("bars", []) or []:
            symbol = bar.get("symbol")
            if symbol not in self.history:
                continue
            try:
                close = int(bar["c"])
            except (KeyError, TypeError, ValueError):
                continue
            if close > 0:
                self.latest[symbol] = close
                self.history[symbol].append(close)
        account = batch.get("account", {}) or {}
        try:
            self.cash = int(account.get("cash_quote_units", 0))
            self.equity = int(account.get("equity_quote_units", self.cash))
        except (TypeError, ValueError):
            self.cash = self.equity = 0
        self.positions = {}
        for pos in account.get("positions", []) or []:
            try:
                qty, cost = int(pos["qty"]), int(pos["cost_quote_units"])
            except (KeyError, TypeError, ValueError):
                continue
            if qty > 0:
                self.positions[pos["symbol"]] = (qty, cost)
        # Peak-close bookkeeping for the trailing guard.
        for symbol in list(self.peaks):
            if symbol not in self.positions:
                del self.peaks[symbol]
        for symbol in self.positions:
            close = self.latest.get(symbol)
            if close is not None:
                self.peaks[symbol] = max(self.peaks.get(symbol, close), close)

        rel = seq - self.warmup
        if rel < 0 or self.equity <= 0:
            return []  # warm-up bar: build history, never order

        orders = []
        sold = set()
        # Hourly guards first: whole-position exits.
        for symbol in self.symbols:
            if symbol not in self.positions:
                continue
            qty, cost = self.positions[symbol]
            close = self.latest.get(symbol)
            value = self.value_of(symbol, qty)
            peak = self.peaks.get(symbol)
            if (cost > 0 and value <= cost * (1.0 - STOP_LOSS)) or (
                    close is not None and peak and close <= peak * (1.0 - TRAILING_STOP)):
                orders.append({"side": "sell", "client_id": self.next_id(),
                               "symbol": symbol, "qty": str(qty),
                               "max_slippage_bps": GUARD_SLIPPAGE_BPS})
                sold.add(symbol)
                self.targets[symbol] = 0.0

        if rel == 0:
            self.targets = {s: INIT_WEIGHT for s in self.symbols if s in self.latest}
            self.last_rebalance = 0
        elif rel >= FIRST_REBALANCE and (rel - FIRST_REBALANCE) % REBALANCE_EVERY == 0:
            self.recompute_targets()
            self.last_rebalance = rel

        if rel - self.last_rebalance <= TRADE_WINDOW:
            threshold = TRADE_THRESHOLD * self.equity
            min_notional = int(self.fees.get("min_notional_quote_units", 0) or 0)
            # Trim / exit overweight positions toward target.
            for symbol in self.symbols:
                if symbol in sold or symbol not in self.positions:
                    continue
                qty, _cost = self.positions[symbol]
                value = self.value_of(symbol, qty)
                target_value = self.targets.get(symbol, 0.0) * self.equity
                if value - target_value > threshold and value > 0:
                    if target_value <= 0:
                        sell_qty = qty
                    else:
                        sell_qty = qty * int(value - target_value) // value
                    if 0 < sell_qty <= qty:
                        orders.append({"side": "sell", "client_id": self.next_id(),
                                       "symbol": symbol, "qty": str(sell_qty),
                                       "max_slippage_bps": SELL_SLIPPAGE_BPS})
                        sold.add(symbol)
            # Buy underweight symbols with cash actually on hand (sell
            # proceeds only arrive at the next open; the trade window
            # lets the following bars top up).
            cash_left = self.cash
            for symbol in sorted(self.targets, key=lambda s: (-self.targets[s], s)):
                if symbol in sold or symbol not in self.latest:
                    continue
                held_value = self.value_of(symbol, self.positions.get(symbol, (0, 0))[0])
                need = self.targets[symbol] * self.equity - held_value
                if need <= threshold or cash_left <= 0:
                    continue
                spend = int(min(need, cash_left, self.weight_room(symbol)))
                if spend >= max(1, min_notional):
                    orders.append({"side": "buy", "client_id": self.next_id(),
                                   "symbol": symbol,
                                   "notional_quote_units": str(spend),
                                   "max_slippage_bps": BUY_SLIPPAGE_BPS})
                    cash_left -= spend

        max_orders = int(self.caps.get("max_orders_per_bar", 16) or 16)
        return orders[:max_orders]


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin.buffer:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            seq = msg.get("seq", 0)
            try:
                orders = bot.on_batch(int(seq), msg)
            except Exception:
                orders = []  # never break the reply stream
            out.write(json.dumps({"type": "reply", "seq": seq, "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
