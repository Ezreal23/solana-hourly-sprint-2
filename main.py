"""Trend-filtered mean-reversion + momentum blend for Solana hourly bars.

Hello, batch, bar and orders, in one paragraph: the harness sends a hello
message first (capital, symbols, caps, any warm-up length), then one batch
per hourly bar; each batch carries the latest bar for every symbol plus the
account, and this bot replies with a list of orders. Orders decided on one
bar fill at the next bar's open, so every decision here uses only closes
already seen -- no look-ahead, no clock, no randomness, fully deterministic.

Strategy
--------
For each symbol we track closes and two EMAs (12h fast, 36h slow). The slow
EMA is the trend filter: we only want to own things whose price is above it,
or that are dipping toward the fast EMA while the fast EMA is still above
the slow one (a dip inside an uptrend, not a falling knife).

Every 8 bars, once at least 20 bars of history exist, we rank the universe:

    score = 0.6 * momentum_z + 0.4 * dip_score

momentum_z is the 12h return, z-scored across the seven symbols that bar, so
it rewards relative strength rather than raw beta. dip_score rewards being
below the fast EMA inside an uptrend (scaled so a 4% dip scores 1.0, capped
at 2.0) and mildly penalises chasing a price stretched above the fast EMA.

We hold the top 3 positive scores that pass the trend filter, sized by
inverse 24h volatility, each capped at 24% of equity (under the 25% harness
cap), total exposure at most 72% in practice (spec ceiling 88%). The cash
buffer is deliberate: over a 72h window, beating buy-and-hold is mostly
about not owning the worst drawdowns, and uninvested cash cannot draw down.
Exposure also scales with market breadth -- the fraction of the universe
trading above its slow EMA. In the kit's dev window every symbol fell
3-14%, and a first version that stayed 72% invested in the "least bad"
names still bled; when breadth is poor the target exposure shrinks toward
85% of normal, because relative strength in a falling market is not the
same as a reason to be long. A pick must also not be in free fall in
absolute terms (12h return above -4%), however good it looks relatively.

Between rebalances, positions exit on a -7% move from their entry reference
price, or on a close more than 3% below the slow EMA (trend broken). A
portfolio-level guard flattens everything if equity falls 10% from its peak
and then cools down for 12 bars before trading again.

Execution hygiene: buys are funded only from cash already in hand (sell
proceeds never fund same-reply buys, per the protocol), buys under 50 USDC
are skipped, a buy whose estimated pool impact exceeds 80 bps is shrunk to
fit or skipped, and every order carries max_slippage_bps=150. If the scored
window is well advanced and fewer than 8 trades have been placed (the
guardrail minimum), the filters relax so the bot still qualifies.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

USDC = 1_000_000  # quote units per USDC (6 decimals)
MIN_BUY = 50 * USDC
MAX_WEIGHT = 0.24
MAX_TOTAL = 0.88
MAX_SLIPPAGE_BPS = 150
MAX_IMPACT_BPS = 80
REBALANCE_EVERY = 8
MIN_HISTORY = 20
STOP_LOSS = 0.07
TREND_BREAK = 0.03
DD_GUARD = 0.10
COOLDOWN_BARS = 12
MIN_TRADES = 8


class Bot:
    def __init__(self):
        self.symbols = []          # universe order, from the hello message
        self.closes = {}           # symbol -> list of close prices (floats)
        self.ema_fast = {}         # symbol -> EMA12 of close
        self.ema_slow = {}         # symbol -> EMA36 of close
        self.entry_ref = {}        # symbol -> reference price when bought
        self.peak_equity = 0
        self.cooldown_until = -1   # scored-bar index; no trading before this
        self.last_rebalance = -10**9
        self.force_rebalance = False
        self.trades = 0            # orders submitted (buys + sells)

    # -- hello -----------------------------------------------------------
    def on_hello(self, state):
        self.symbols = [s["symbol"] for s in state.hello["symbols"]]
        for sym in self.symbols:
            self.closes[sym] = []
        self.peak_equity = state.equity

    # -- helpers ---------------------------------------------------------
    def _update_indicators(self, batch):
        for bar in batch["bars"]:
            sym = bar["symbol"]
            if sym not in self.closes:
                self.closes[sym] = []
                if sym not in self.symbols:
                    self.symbols.append(sym)
            price = float(bar["c"])
            if price <= 0:
                continue
            self.closes[sym].append(price)
            for store, span in ((self.ema_fast, 12), (self.ema_slow, 36)):
                k = 2.0 / (span + 1)
                prev = store.get(sym)
                store[sym] = price if prev is None else prev + k * (price - prev)

    def _volatility(self, sym):
        """Stdev of hourly log returns over the last 24 bars, floored."""
        closes = self.closes[sym][-25:]
        if len(closes) < 3:
            return 0.01
        rets = [math.log(b / a) for a, b in zip(closes, closes[1:]) if a > 0 and b > 0]
        if len(rets) < 2:
            return 0.01
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        return max(math.sqrt(var), 0.002)

    def _scores(self):
        """Return {symbol: (score, passes_trend_filter)} for ranked symbols."""
        momentum = {}
        for sym in self.symbols:
            closes = self.closes.get(sym, [])
            if len(closes) >= 13 and closes[-13] > 0:
                momentum[sym] = closes[-1] / closes[-13] - 1.0
        if not momentum:
            return {}
        vals = list(momentum.values())
        mean = sum(vals) / len(vals)
        var = sum((v - mean) ** 2 for v in vals) / len(vals)
        std = math.sqrt(var)

        out = {}
        for sym, mom in momentum.items():
            z = 0.0 if std <= 1e-12 else (mom - mean) / std
            price = self.closes[sym][-1]
            fast = self.ema_fast[sym]
            slow = self.ema_slow[sym]
            uptrend = fast > slow
            if uptrend and price < fast:
                dip = min((fast - price) / fast / 0.04, 2.0)
            elif price > fast:
                dip = -min((price - fast) / fast / 0.04, 1.0)
            else:
                dip = 0.0
            score = 0.6 * z + 0.4 * dip
            dip_in_uptrend = uptrend and price < fast and price > slow * (1.0 - TREND_BREAK)
            # Trend filter plus an absolute-momentum floor: relative strength
            # alone should not put us long a symbol down >4% in 12h.
            passes = (price > slow or dip_in_uptrend) and mom > -0.04
            out[sym] = (score, passes)
        return out

    def _breadth(self):
        """Fraction of symbols with history trading above their slow EMA."""
        seen = [s for s in self.symbols if self.closes.get(s) and s in self.ema_slow]
        if not seen:
            return 0.0
        return sum(1 for s in seen if self.closes[s][-1] > self.ema_slow[s]) / len(seen)

    def _sell_all(self, state, sym):
        held = state.positions.get(sym)
        if held is None or held.qty <= 0:
            return None
        self.trades += 1
        self.entry_ref.pop(sym, None)
        return {"side": "sell", "symbol": sym, "qty": held.qty,
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    # -- main per-bar decision ------------------------------------------
    def on_batch(self, state, batch):
        # Correct the trade counter for orders the market refused: the
        # guardrail counts filled trades, and a rejected order must not
        # convince us the minimum is already met.
        for fill in batch.get("fills", []):
            if isinstance(fill, dict) and fill.get("status") == "rejected" and self.trades > 0:
                self.trades -= 1
        self._update_indicators(batch)
        if state.warming_up:
            return []  # warm-up bar: build history, orders would be rejected

        scored_seq = state.seq - state.warmup_bars
        equity = state.equity
        if equity > self.peak_equity:
            self.peak_equity = equity

        # Portfolio drawdown guard: flatten and cool down.
        if (self.peak_equity > 0 and equity < self.peak_equity * (1.0 - DD_GUARD)
                and state.positions):
            orders = [o for o in (self._sell_all(state, s) for s in sorted(state.positions)) if o]
            self.cooldown_until = scored_seq + COOLDOWN_BARS
            self.peak_equity = equity  # reset so the guard does not retrigger
            self.force_rebalance = True
            return orders[:16]

        late_and_short = scored_seq >= 56 and self.trades < MIN_TRADES
        if scored_seq < self.cooldown_until and not late_and_short:
            return []

        # Protective exits between rebalances.
        exits = []
        for sym in sorted(state.positions):
            closes = self.closes.get(sym, [])
            if not closes:
                continue
            price = closes[-1]
            ref = self.entry_ref.get(sym)
            slow = self.ema_slow.get(sym)
            if (ref is not None and price <= ref * (1.0 - STOP_LOSS)) or (
                    slow is not None and price < slow * (1.0 - TREND_BREAK)):
                order = self._sell_all(state, sym)
                if order:
                    exits.append(order)
        if exits:
            self.force_rebalance = True
            return exits[:16]

        # Rebalance cadence.
        history = min((len(self.closes.get(s, [])) for s in self.symbols), default=0)
        due = self.force_rebalance or (scored_seq - self.last_rebalance >= REBALANCE_EVERY)
        if late_and_short:
            due = due or (scored_seq - self.last_rebalance >= 4)
        if history < MIN_HISTORY or not due:
            return []
        self.last_rebalance = scored_seq
        self.force_rebalance = False

        scores = self._scores()
        if not scores:
            return []
        ranked = sorted(scores.items(), key=lambda kv: (-kv[1][0], kv[0]))

        if late_and_short:
            # Guardrail rescue: widen the net so >=8 trades actually happen.
            picks = [s for s, (sc, _) in ranked if sc > -1.0][:5]
        else:
            picks = [s for s, (sc, ok) in ranked if sc > 0 and ok][:3]
        if not picks:
            # Nothing qualifies: go to cash rather than hold stale names.
            orders = [o for o in (self._sell_all(state, s) for s in sorted(state.positions)) if o]
            return orders[:16]

        # Inverse-volatility target weights, capped per symbol and in total.
        # Breadth scaling: poor breadth (most symbols below their slow EMA)
        # shrinks exposure toward 85% of normal; full breadth keeps it whole.
        inv = {s: 1.0 / self._volatility(s) for s in picks}
        regime = 0.85 + 0.15 * self._breadth()
        target_total = min(MAX_TOTAL, MAX_WEIGHT * len(picks)) * regime
        # Water-fill: cap each name at MAX_WEIGHT and redistribute the excess
        # to the uncapped names, so the portfolio actually reaches its
        # target instead of falling short whenever one low-vol name caps out.
        weights = {s: 0.0 for s in picks}
        remaining = target_total
        pool = list(picks)
        while pool and remaining > 1e-9:
            total_inv = sum(inv[s] for s in pool)
            capped = [s for s in pool
                      if remaining * inv[s] / total_inv >= MAX_WEIGHT - weights[s]]
            if not capped:
                for s in pool:
                    weights[s] += remaining * inv[s] / total_inv
                break
            for s in capped:
                add = MAX_WEIGHT - weights[s]
                weights[s] += add
                remaining -= add
                pool.remove(s)

        # Sells first: names that dropped out, and trims of overweight names.
        # If any sell is needed we send sells only this bar (their proceeds
        # cannot fund buys in the same reply) and rebalance again next bar.
        sells = []
        for sym in sorted(state.positions):
            held = state.positions[sym]
            value = state.value(sym, held.qty)
            if sym not in weights:
                order = self._sell_all(state, sym)
                if order:
                    sells.append(order)
            else:
                excess = value - int(weights[sym] * equity)
                if excess > 0.05 * equity and value > 0:
                    qty = held.qty * excess // value
                    if qty > 0:
                        self.trades += 1
                        sells.append({"side": "sell", "symbol": sym, "qty": qty,
                                      "max_slippage_bps": MAX_SLIPPAGE_BPS})
        if sells:
            self.force_rebalance = True
            return sells[:16]

        # Buys, funded only from current cash.
        wants = {}
        for sym in picks:
            held = state.positions.get(sym)
            current = state.value(sym, held.qty) if held else 0
            delta = int(weights[sym] * equity) - current
            delta = min(delta, state.weight_room(sym))
            if delta >= MIN_BUY:
                wants[sym] = delta
        if not wants:
            return []
        cash = state.cash
        total_want = sum(wants.values())
        if total_want > cash:
            wants = {s: d * cash // total_want for s, d in wants.items()}

        orders = []
        for sym in picks:  # deterministic order: best score first
            amount = wants.get(sym, 0)
            if amount < MIN_BUY:
                continue
            impact = state.impact_bps(sym, amount)
            if impact is not None and impact > MAX_IMPACT_BPS:
                amount = amount * MAX_IMPACT_BPS // impact
                if amount < MIN_BUY:
                    continue
            price = self.closes[sym][-1]
            held = state.positions.get(sym)
            current = state.value(sym, held.qty) if held else 0
            old_ref = self.entry_ref.get(sym, price)
            if current + amount > 0:
                self.entry_ref[sym] = (old_ref * current + price * amount) / (current + amount)
            self.trades += 1
            orders.append({"side": "buy", "symbol": sym,
                           "notional_quote_units": amount,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
        return orders[:16]


_bot = Bot()

if __name__ == "__main__":
    makefun_bars.run(_bot.on_batch, on_hello=_bot.on_hello)
