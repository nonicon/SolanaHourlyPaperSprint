#!/usr/bin/env python3
"""SolanaHourlyPaperSprint: a deterministic paper-trading bot for hourly bars.

Protocol: agent-fun/bars-replay/v1 (hello / batch / done JSON lines on stdin,
one reply line per batch on stdout). Orders decided on a bar fill at the next
bar's open, so every signal below uses only closes already seen. Paper money
only, and it never touches a wallet, a network, or actual funds.

Strategy outline
----------------
The scored window is short (72 hourly bars) with no guaranteed warm-up, so the
bot cannot wait a day for history before taking any risk, and it cannot hold a
full equal-weight basket through a broad decline either: it has to beat that
basket. It therefore works in two phases.

1. Probe. On the first tradable bar it buys a modest equal slice of every
   symbol (5% of equity each, about a third invested). This captures the
   opening drift whatever it is, spreads the first fills across the universe,
   and leaves most of the cash free to concentrate later without waiting for
   sell proceeds. A larger probe mostly adds unselected basket risk before
   any signal exists, which the dev-window grading confirmed.

2. Rotate. Every 12 bars from bar 8 it scores each symbol with a trend-minus-
   pullback blend of trailing returns:

       score = 0.35 * ret24 + 0.25 * ret12 - 0.40 * ret6

   A symbol in a genuine uptrend that has just dipped scores highest; a symbol
   falling on every horizon scores lowest; a symbol that has already spiked
   vertically in the last 6 bars is penalised rather than chased. Only the top
   four symbols whose score clears a threshold are held, at equal target
   weights (capped below the 25% per-symbol weight cap). Everything else is
   sold. When sells are sent, the matching buys wait one bar, because a sell's
   proceeds never fund a buy in the same reply.

Market breadth (the median 12-bar return across the universe) sets how much
risk the rotation takes: in a broad advance the threshold drops to zero and
the book goes nearly fully invested, so it can keep up with buy-and-hold; in
a broad decline the threshold rises and target exposure is cut, so most of
the book sits in cash instead of riding the basket down; in between it runs
at a moderate exposure with a small positive-score requirement.

Between rotations a simple guard runs every bar: a position down more than
7% from its average cost while still falling over the last 6 bars is sold in
full, and a position up more than 8% that has dropped more than 3% in the
last 6 bars is trimmed by half to lock in part of the gain.

Buy orders carry a 400 bps slippage bound, so a buy decided before a violent
gap up at the next open is refused rather than filled at the top; sells are
unbounded so an exit is never trapped by the bound. All decisions are pure
functions of the bars received: no clock, no randomness, no environment, so
two executions produce byte-identical replies.
"""

import json
import sys

# --- Strategy parameters (fixed; see the module docstring for the rationale).
PROBE_WEIGHT = 0.05          # per-symbol weight of the opening probe basket
FIRST_ROTATION = 8           # first rotation, in tradable bars from the start
ROTATION_EVERY = 12          # bars between rotations
TOP_K = 4                    # symbols held after a rotation
MAX_TARGET_WEIGHT = 0.24     # per-symbol target cap, below the 25% hard cap
SCORE_WEIGHTS = ((24, 0.35), (12, 0.25), (6, -0.40))  # (lookback bars, weight)
BREADTH_LOOKBACK = 12
# (breadth at or above, score threshold, target exposure) regimes, best first.
REGIMES = ((0.010, 0.000, 0.96), (-0.020, 0.006, 0.88), (None, 0.012, 0.60))
REBALANCE_BAND = 0.03        # ignore target gaps smaller than 3% of equity
MIN_TRADE_FRACTION = 0.004   # ignore trades smaller than 0.4% of equity
STOP_LOSS = -0.07            # exit a position down this much and still falling
TAKE_PROFIT = 0.08           # trim a position up this much ...
TAKE_PROFIT_DIP = -0.03      # ... when it has fallen this much in 6 bars
BUY_MAX_SLIPPAGE_BPS = 400
SELL_MAX_SLIPPAGE_BPS = 10000


class Bot:
    """State and decision logic for one replay run."""

    def __init__(self, hello):
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.scales = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}       # symbol -> (qty, cost_quote_units)
        self.closes = {s: [] for s in self.symbols}  # float closes, oldest first
        self.warmup_bars = int(hello.get("warmup_bars", 0))
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.started = False      # probe basket sent
        self.pending_targets = None  # buys waiting for sell proceeds
        self.orders_sent = 0
        self.next_client_id = 1

    # -- account helpers ----------------------------------------------------
    def position_value(self, symbol):
        """Current value of a position in quote units at its latest close."""
        qty, _cost = self.positions.get(symbol, (0, 0))
        history = self.closes[symbol]
        if qty == 0 or not history:
            return 0
        scale = self.scales[symbol]
        price = history[-1]  # float price in quote currency per whole token
        return int(qty * price * 10 ** self.quote_scale / 10 ** scale["qty_scale"])

    def apply_batch(self, batch):
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            if symbol in self.closes:
                scale = self.scales[symbol]["price_scale"]
                self.closes[symbol].append(int(bar["c"]) / 10 ** scale)
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
            for p in account["positions"]
        }

    # -- signal helpers -----------------------------------------------------
    def trailing_return(self, symbol, lookback):
        """Return over the last `lookback` bars (shorter early on), or None."""
        history = self.closes[symbol]
        if len(history) < 2 or history[0] <= 0:
            return None
        anchor = history[-1 - lookback] if len(history) > lookback else history[0]
        if anchor <= 0:
            return None
        return history[-1] / anchor - 1.0

    def score(self, symbol):
        total = 0.0
        for lookback, weight in SCORE_WEIGHTS:
            ret = self.trailing_return(symbol, lookback)
            if ret is None:
                return None
            total += weight * ret
        return total

    def breadth(self):
        """Median 12-bar return across priced symbols (0.0 when unknown)."""
        returns = sorted(
            r for r in (self.trailing_return(s, BREADTH_LOOKBACK) for s in self.symbols)
            if r is not None
        )
        if not returns:
            return 0.0
        mid = len(returns) // 2
        if len(returns) % 2:
            return returns[mid]
        return 0.5 * (returns[mid - 1] + returns[mid])

    # -- order construction -------------------------------------------------
    def _client_id(self):
        cid = "o%d" % self.next_client_id
        self.next_client_id += 1
        return cid

    def buy_order(self, symbol, notional):
        notional = int(notional)
        if notional < max(self.min_notional, 1):
            return None
        return {
            "side": "buy",
            "client_id": self._client_id(),
            "symbol": symbol,
            "notional_quote_units": str(notional),
            "max_slippage_bps": BUY_MAX_SLIPPAGE_BPS,
        }

    def sell_order(self, symbol, fraction=1.0):
        qty, _cost = self.positions.get(symbol, (0, 0))
        sell_qty = int(qty * fraction)
        if sell_qty <= 0:
            return None
        return {
            "side": "sell",
            "client_id": self._client_id(),
            "symbol": symbol,
            "qty": str(sell_qty),
            "max_slippage_bps": SELL_MAX_SLIPPAGE_BPS,
        }

    def buys_toward(self, targets):
        """Buy orders lifting each target symbol toward its target weight."""
        orders = []
        cash_left = self.cash
        for symbol in sorted(targets):
            want = targets[symbol] * self.equity
            gap = want - self.position_value(symbol)
            if gap < MIN_TRADE_FRACTION * self.equity:
                continue
            order = self.buy_order(symbol, min(gap, cash_left))
            if order is not None:
                orders.append(order)
                cash_left -= int(order["notional_quote_units"])
        return orders

    # -- decisions ----------------------------------------------------------
    def probe_orders(self):
        orders = []
        cash_left = self.cash
        for symbol in self.symbols:
            if not self.closes[symbol]:
                continue
            order = self.buy_order(symbol, min(PROBE_WEIGHT * self.equity, cash_left))
            if order is not None:
                orders.append(order)
                cash_left -= int(order["notional_quote_units"])
        return orders

    def guard_orders(self):
        """Stop-loss exits and take-profit trims, checked every bar."""
        orders = []
        for symbol in sorted(self.positions):
            qty, cost = self.positions[symbol]
            if qty <= 0 or cost <= 0:
                continue
            pnl = self.position_value(symbol) / cost - 1.0
            recent = self.trailing_return(symbol, 6)
            if recent is None:
                continue
            if pnl < STOP_LOSS and recent < 0.0:
                order = self.sell_order(symbol, 1.0)
            elif pnl > TAKE_PROFIT and recent < TAKE_PROFIT_DIP:
                order = self.sell_order(symbol, 0.5)
            else:
                order = None
            if order is not None:
                orders.append(order)
        return orders

    def rotation_targets(self):
        """Target weights for the top-scoring symbols in the current regime."""
        breadth = self.breadth()
        threshold, exposure = REGIMES[-1][1], REGIMES[-1][2]
        for floor, thr, exp in REGIMES:
            if floor is None or breadth >= floor:
                threshold, exposure = thr, exp
                break
        scored = []
        for symbol in self.symbols:
            value = self.score(symbol)
            if value is not None:
                scored.append((value, symbol))
        # Highest score first; symbol name breaks ties deterministically.
        scored.sort(key=lambda item: (-item[0], item[1]))
        chosen = [s for value, s in scored[:TOP_K] if value > threshold]
        if not chosen:
            return {}
        weight = min(exposure / len(chosen), MAX_TARGET_WEIGHT)
        return {symbol: weight for symbol in chosen}

    def rotation_orders(self):
        targets = self.rotation_targets()
        sells = []
        for symbol in sorted(self.positions):
            current = self.position_value(symbol)
            want = targets.get(symbol, 0.0) * self.equity
            if current - want > REBALANCE_BAND * self.equity and current > 0:
                order = self.sell_order(symbol, min(1.0, (current - want) / current))
                if order is not None:
                    sells.append(order)
        if sells:
            # Buys must wait a bar for the proceeds to land in cash.
            self.pending_targets = targets
            return sells
        return self.buys_toward(targets)

    def decide(self, batch):
        seq = batch["seq"]
        if seq < self.warmup_bars:
            return []  # warm-up bars only build history; orders would be refused
        tradable = seq - self.warmup_bars
        if not self.started:
            orders = self.probe_orders()
            if orders:
                self.started = True
                return self._cap(orders)
            return []
        if self.pending_targets is not None:
            targets, self.pending_targets = self.pending_targets, None
            return self._cap(self.buys_toward(targets))
        guards = self.guard_orders()
        if guards:
            return self._cap(guards)
        if tradable >= FIRST_ROTATION and (tradable - FIRST_ROTATION) % ROTATION_EVERY == 0:
            return self._cap(self.rotation_orders())
        return []

    def _cap(self, orders):
        orders = orders[: self.max_orders]
        self.orders_sent += len(orders)
        return orders


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            bot.apply_batch(msg)
            orders = bot.decide(msg)
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
