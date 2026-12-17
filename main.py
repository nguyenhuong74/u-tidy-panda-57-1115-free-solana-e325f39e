#!/usr/bin/env python3
"""Hourly Solana bars-replay bot: breadth-gated equal-weight rebalancing.

Protocol (agent-fun/bars-replay/v1): read a hello line, then one batch
line per bar on stdin; answer each batch with exactly one reply line of
orders on stdout. Orders decided on a bar fill at the next bar's open.

Strategy, in plain terms:
  * Bar 0: buy an equal slice of every priced symbol (about 92% invested),
    so the bot starts life tracking the equal-weight universe instead of
    sitting in cash while it waits for history to accumulate.
  * Every 12 bars: rebalance back to near-equal weights with a mild
    inverse-volatility tilt (calmer symbols get a little more). Trimming
    what ran and topping up what lagged suits a universe of highly
    correlated hourly bars; drifts under 4% of equity are left alone so
    fees do not eat the rebalancing premium.
  * Market breadth (how many symbols have a positive 12h return, and the
    median 12h return) sets total exposure: near-full when most symbols
    rise, roughly half when most fall, so a broad sell-off is partly sat
    out in cash without giving up the rebound entirely.
  * A held symbol in a clear downtrend (12h return below -4% and price
    more than 3% under its 12h average) is sold outright between
    rebalances instead of waiting for the next one.
  * Sell proceeds do not fund buys in the same reply, so a rebalance that
    needs sells does the sells first and the buys on the next bar.

Everything is deterministic: no clock, no randomness, no network, and
ties are broken by symbol name. Standard library only.
"""

import json
import math
import sys

MAX_SLIPPAGE_BPS = 500
INITIAL_EXPOSURE = 0.92
REBALANCE_EVERY = 12
MIN_TRADE_FRACTION = 0.04  # ignore target drifts under 4% of equity: fees bite


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup = int(hello.get("warmup_bars", 0))
        self.max_weight = hello["caps"]["max_weight_bps"] / 10000.0
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.closes = {s: [] for s in self.symbols}  # raw close ints, per bar
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}  # symbol -> (qty, cost_quote_units)
        self.order_seq = 0
        self.buy_next_bar = False
        self.last_stop = {}  # symbol -> tradable seq of its last stop-out

    # -- accounting helpers -------------------------------------------------
    def value(self, symbol, qty):
        """Quote-unit value of qty of symbol at its latest close."""
        hist = self.closes[symbol]
        if not hist or qty <= 0:
            return 0
        meta = self.meta[symbol]
        return qty * hist[-1] * 10 ** self.quote_scale // 10 ** (
            meta["qty_scale"] + meta["price_scale"]
        )

    def held_value(self, symbol):
        pos = self.positions.get(symbol)
        return self.value(symbol, pos[0]) if pos else 0

    def order(self, side, symbol, amount_key, amount):
        self.order_seq += 1
        return {
            "side": side,
            "client_id": f"o{self.order_seq}",
            "symbol": symbol,
            amount_key: str(int(amount)),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    def buy_order(self, symbol, notional):
        room = int(self.max_weight * self.equity) - self.held_value(symbol)
        notional = min(int(notional), room, self.cash)
        if notional < self.min_notional:
            return None
        self.cash -= notional  # reserve it so later buys this bar stay funded
        return self.order("buy", symbol, "notional_quote_units", notional)

    def sell_order(self, symbol, target_value):
        """Sell down to target_value (quote units); None if nothing to trim."""
        pos = self.positions.get(symbol)
        if not pos:
            return None
        qty, _cost = pos
        current = self.value(symbol, qty)
        excess = current - int(target_value)
        if current <= 0 or excess < max(self.min_notional, MIN_TRADE_FRACTION * self.equity):
            return None
        sell_qty = qty if target_value <= 0 else qty * excess // current
        if sell_qty <= 0:
            return None
        return self.order("sell", symbol, "qty", sell_qty)

    # -- signal -------------------------------------------------------------
    def ret(self, symbol, bars):
        hist = self.closes[symbol]
        if len(hist) <= bars or hist[-1 - bars] <= 0:
            return None
        return hist[-1] / hist[-1 - bars] - 1.0

    def volatility(self, symbol):
        hist = self.closes[symbol][-25:]
        if len(hist) < 4:
            return 0.01
        rets = [math.log(hist[i] / hist[i - 1]) for i in range(1, len(hist)) if hist[i - 1] > 0]
        if len(rets) < 3:
            return 0.01
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        return max(math.sqrt(var), 0.0015)

    def exposure(self):
        rets12 = [self.ret(s, 12) for s in self.symbols if self.closes[s]]
        rets12 = [r for r in rets12 if r is not None]
        if not rets12:
            rets12 = [self.ret(s, 6) or 0.0 for s in self.symbols if self.closes[s]]
        if not rets12:
            return INITIAL_EXPOSURE
        breadth = sum(1 for r in rets12 if r > 0) / len(rets12)
        median = sorted(rets12)[len(rets12) // 2]
        if breadth >= 0.57:
            level = 0.96
        elif breadth >= 0.43:
            level = 0.85
        elif breadth >= 0.29:
            level = 0.75
        else:
            level = 0.55
        if median < -0.03:
            level = min(level, 0.50)
        elif median > 0.03:
            level = max(level, 0.92)
        return level

    def targets(self):
        """Target quote-unit value per symbol for the current bar.

        Equal weight across the priced universe, scaled by the breadth
        exposure level, with a mild volatility tilt: calmer symbols get a
        little more, jumpier ones a little less. Rebalancing back to these
        targets systematically trims what ran and tops up what lagged,
        which suits a universe of highly correlated hourly bars better
        than chasing the last few hours of momentum.
        """
        priced = [s for s in self.symbols if self.closes[s]]
        if not priced:
            return {}
        exposure = self.exposure()
        # Inverse-volatility weights, shrunk halfway back to equal weight
        # so no single calm symbol dominates the book.
        inv = {s: 1.0 / self.volatility(s) for s in priced}
        total_inv = sum(inv.values())
        weights = {}
        for symbol in priced:
            equal = 1.0 / len(priced)
            tilted = 0.5 * equal + 0.5 * inv[symbol] / total_inv
            weights[symbol] = min(tilted * exposure, self.max_weight - 0.01)
        return {s: int(w * self.equity) for s, w in weights.items()}

    # -- per-bar decisions ----------------------------------------------------
    def initial_orders(self):
        priced = [s for s in self.symbols if self.closes[s]]
        if not priced:
            return []
        slice_units = int(INITIAL_EXPOSURE * self.equity / len(priced))
        orders = []
        for symbol in priced:
            order = self.buy_order(symbol, slice_units)
            if order:
                orders.append(order)
        return orders[: self.max_orders]

    def stop_orders(self, tseq):
        orders = []
        for symbol in sorted(self.positions):
            hist = self.closes[symbol]
            if len(hist) < 13 or tseq - self.last_stop.get(symbol, -99) < REBALANCE_EVERY:
                continue
            r12 = self.ret(symbol, 12)
            sma12 = sum(hist[-12:]) / 12.0
            if r12 is not None and r12 < -0.04 and hist[-1] < 0.97 * sma12:
                order = self.sell_order(symbol, 0)
                if order:
                    orders.append(order)
                    self.last_stop[symbol] = tseq
        return orders

    def rebalance_orders(self):
        targets = self.targets()
        sells = []
        for symbol in sorted(self.positions):
            order = self.sell_order(symbol, targets.get(symbol, 0))
            if order:
                sells.append(order)
        if sells:
            # Proceeds land next bar; do the buying then, with fresh targets.
            self.buy_next_bar = True
            return sells[: self.max_orders]
        return self.buy_to_targets(targets)

    def buy_to_targets(self, targets=None):
        if targets is None:
            targets = self.targets()
        orders = []
        # Largest shortfall first, so the cash goes where the tilt wants it.
        gaps = sorted(
            targets.items(),
            key=lambda kv: (-(kv[1] - self.held_value(kv[0])), kv[0]),
        )
        for symbol, target in gaps:
            gap = target - self.held_value(symbol)
            if gap < max(self.min_notional, MIN_TRADE_FRACTION * self.equity):
                continue
            order = self.buy_order(symbol, gap)
            if order:
                orders.append(order)
        return orders[: self.max_orders]

    def on_batch(self, batch):
        for bar in batch["bars"]:
            if bar["symbol"] in self.closes:
                self.closes[bar["symbol"]].append(int(bar["c"]))
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
            for p in account["positions"]
        }
        tseq = batch["seq"] - self.warmup
        if tseq < 0:
            return []  # warm-up bar: build history, orders would be rejected
        if tseq == 0:
            return self.initial_orders()
        if self.buy_next_bar:
            self.buy_next_bar = False
            return self.buy_to_targets()
        if tseq % REBALANCE_EVERY == 0:
            return self.rebalance_orders()
        return self.stop_orders(tseq)


def main():
    bot = None
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            orders = bot.on_batch(msg)
            sys.stdout.write(
                json.dumps({"type": "reply", "seq": msg["seq"], "orders": orders}) + "\n"
            )
            sys.stdout.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
