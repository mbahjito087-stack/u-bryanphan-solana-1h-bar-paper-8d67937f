#!/usr/bin/env python3
"""Senja Momentum — deterministic 1h-bar paper trader (bars-replay/v1).

Idea, in plain terms: the final window is only 72 hourly bars and the bar
to clear is an equal-weight buy-and-hold, so the bot must (a) be invested
early enough not to miss a straight-line rally, (b) concentrate into the
symbols that are actually trending instead of holding everything, and
(c) step aside when the whole complex is falling, because flat cash beats
buy-and-hold in a downtrend.

Mechanics:
  * bar 0: a diversified starter basket of the liquid majors at ~40%
    exposure, before any history exists to rank on;
  * from bar 3, every 6 bars: rank every symbol by volatility-adjusted
    multi-horizon momentum (3/6/12/24h log returns) plus an EMA trend
    term, keep the best few that are clearly trending (score, 6h and 12h
    returns and price-vs-EMA all positive), and size them by score with
    a per-symbol cap under the harness cap; new names scale in at half
    size unless the tape is confirmed strong, and a profitable winner
    is let run instead of being trimmed back to target;
  * total exposure follows market breadth / median momentum with a
    day-scale regime brake: near-full in a broad uptrend, scaled down
    through chop, small in a broad decline, and capped early in the
    window until a day of tape exists to judge by;
  * a hard risk exit runs every bar: a trailing stop from the peak
    close since entry, a sharp 3h drop, or a deep unrealised loss with
    the trend against us — momentum scores lag reversals, price does not;
  * hysteresis (only trade a >6%-of-equity gap), an incumbency bonus
    and a 6-bar cadence keep turnover, hence fees, low; sell proceeds
    cannot fund buys in the same reply, so a rotation finishes on the
    next bar;
  * an activity floor makes sure the >=8-trade guardrail is met even in a
    flat market, with small 3% adjustments rather than churn.

Pure stdlib, no clock / env / randomness: the same bars always produce
byte-identical orders.
"""

import json
import math
import sys

# ---- tunables (round numbers on purpose; nothing fitted to the dev set) --
STARTER = (("SOL", 0.15), ("WETH", 0.10), ("JITOSOL", 0.10), ("RAY", 0.05))
REBALANCE_EVERY = 6          # bars between target recomputations
FIRST_RANK_BAR = 3           # need a few closes before ranking means much
MAX_NAMES = 4                # concentration: top-4 trending symbols
WEIGHT_CAP = 0.22            # stay under the 25% harness cap, with room
MIN_WEIGHT = 0.07            # smaller than this is not worth the fee
TRADE_BAND = 0.06            # ignore target gaps below 6% of equity
ENTRY_SCORE = 0.35           # a name must be clearly trending to enter
BUY_SLIP_BPS = 600           # bound vs last close; model slip+impact is tiny
SELL_SLIP_BPS = 1000         # exits should fill even in a fast drop
HORIZONS = ((3, 0.20), (6, 0.30), (12, 0.30), (24, 0.20))


class Bot:
    def __init__(self, hello):
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.caps = hello["caps"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.warmup = int(hello.get("warmup_bars", 0))
        self.closes = {s: [] for s in self.symbols}   # float closes
        self.last_price = {}                          # raw int close
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}                           # symbol -> qty (raw)
        self.cost = {}                                # symbol -> cost units
        self.filled = 0                               # filled order count
        self.pending = 0                              # orders awaiting fill
        self.seq = -1
        self.finish_rotation = False                  # buys deferred a bar
        self.counter = 0
        self.peak = {}                                # symbol -> peak close held

    # -- accounting helpers ------------------------------------------------
    def value(self, symbol, qty):
        price = self.last_price.get(symbol)
        if price is None or qty <= 0:
            return 0
        m = self.meta[symbol]
        return qty * price * 10 ** self.quote_scale // 10 ** (
            int(m["qty_scale"]) + int(m["price_scale"]))

    def weight(self, symbol):
        if self.equity <= 0:
            return 0.0
        return self.value(symbol, self.positions.get(symbol, 0)) / self.equity

    # -- signal ------------------------------------------------------------
    def analyse(self, symbol):
        """Return (score, ret6, vol) or None with too little history."""
        closes = self.closes[symbol]
        if len(closes) < 3:
            return None
        rets = [math.log(closes[i] / closes[i - 1])
                for i in range(max(1, len(closes) - 24), len(closes))]
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        vol = max(math.sqrt(var), 0.0025)             # hourly vol floor
        mom = 0.0
        wsum = 0.0
        for horizon, w in HORIZONS:
            h = min(horizon, len(closes) - 1)
            if h <= 0:
                continue
            mom += w * math.log(closes[-1] / closes[-1 - h]) / math.sqrt(h)
            wsum += w
        mom = mom / wsum if wsum else 0.0             # per-hour-ish drift
        ema_fast = ema_slow = closes[0]
        for c in closes[1:]:
            ema_fast += (c - ema_fast) * (2.0 / 7.0)    # 6-bar EMA
            ema_slow += (c - ema_slow) * (2.0 / 19.0)   # 18-bar EMA
        trend = ema_fast / ema_slow - 1.0
        high24 = max(closes[-24:])
        pullback = closes[-1] / high24 - 1.0          # <= 0
        score = mom / vol + 0.6 * trend / vol + 0.25 * pullback / vol
        h6 = min(6, len(closes) - 1)
        ret6 = math.log(closes[-1] / closes[-1 - h6])
        h24 = min(24, len(closes) - 1)
        ret24 = math.log(closes[-1] / closes[-1 - h24])
        h12 = min(12, len(closes) - 1)
        ret12 = math.log(closes[-1] / closes[-1 - h12])
        above_trend = closes[-1] > ema_slow
        return score, ret6, vol, ret24, above_trend, ret12

    def targets(self):
        """Desired weight per symbol for this rebalance."""
        info = {}
        for s in self.symbols:
            a = self.analyse(s)
            if a is not None:
                info[s] = a
        if not info:
            return {}
        def median(vals):
            vals = sorted(vals)
            m = len(vals)
            return vals[m // 2] if m % 2 else 0.5 * (vals[m // 2 - 1] + vals[m // 2])

        n = len(info)
        median_ret6 = median([v[1] for v in info.values()])
        median_ret24 = median([v[3] for v in info.values()])
        breadth = sum(1 for v in info.values() if v[0] > 0) / n
        trend_breadth = sum(1 for v in info.values() if v[4]) / n
        median_vol = median([v[2] for v in info.values()])

        # Exposure ladder from the broad tape, not from one symbol. The
        # 24h median is the regime brake: in a grinding downtrend, hourly
        # bounces look like momentum but mostly are not, so exposure is
        # capped hard until the day-scale tape actually turns.
        if median_ret6 > 0.004 and breadth >= 0.55:
            exposure = 0.96
        elif median_ret6 > 0.0:
            exposure = 0.82
        elif median_ret6 > -0.004:
            exposure = 0.52
        elif median_ret6 > -0.010:
            exposure = 0.28
        else:
            exposure = 0.10
        if median_ret24 < -0.020:
            exposure = min(exposure, 0.15)
        elif median_ret24 < -0.005:
            exposure = min(exposure, 0.35)
        if trend_breadth < 0.30:
            exposure = min(exposure, 0.25)
        if median_vol > 0.020:                        # wild tape: trim a bit
            exposure *= 0.85
        # Early in the window the 24h brake has no real data behind it
        # (ret24 is really ret-over-whatever-exists), and a bounce off
        # the open looks exactly like a trend. Cap exposure until the
        # bot has actually seen a day of tape; the starter basket plus
        # staged adds still participate in a straight-line rally.
        bars_seen = max(len(c) for c in self.closes.values())
        # "Strong" must also not be a bounce inside a day-scale
        # downtrend: that is precisely where full-size entries die.
        strong_tape = median_ret6 > 0.008 and breadth >= 0.70 \
            and median_ret24 > -0.005
        if bars_seen < 12:
            exposure = min(exposure, 0.85 if strong_tape else 0.55)
        elif bars_seen < 24:
            exposure = min(exposure, 0.95 if strong_tape else 0.75)
        self.strong_tape = strong_tape

        # Incumbency bonus: a held name needs to be clearly beaten
        # before it is rotated out — score noise alone should not
        # churn the book (fees, and selling winners early).
        ranked = sorted(
            info.items(),
            key=lambda kv: kv[1][0] * (1.15 if self.positions.get(kv[0], 0) > 0 else 1.0),
            reverse=True)
        # Only a position that is actually in profit counts as a winner
        # worth letting run; a losing one that fell out of the top-4
        # in a downtrend is just a bounce that failed.
        self.keep = set()
        for s, v in info.items():
            qty = self.positions.get(s, 0)
            cost = self.cost.get(s, 0)
            if qty > 0 and cost > 0 and v[0] > 0.20 and v[4] \
                    and self.value(s, qty) > cost:
                self.keep.add(s)
        picked = []
        for sym, (score, ret6, _vol, _ret24, above, ret12) in ranked:
            if len(picked) >= MAX_NAMES:
                break
            # Absolute filters: clearly trending, rising over both 6h
            # and 12h, and holding above its own slow EMA. No catching
            # knives, and no buying a bounce that is still under the
            # trend line or only a few hours old.
            if score <= ENTRY_SCORE or ret6 <= 0.0 or ret12 <= 0.0 or not above:
                continue
            picked.append((sym, score))
        if not picked:
            return {}
        # Score-proportional sizing with a cap; redistribute the overflow.
        weights = {s: 0.0 for s, _ in picked}
        remaining = exposure
        pool = list(picked)
        while pool and remaining > 1e-9:
            total = sum(max(sc, 0.05) for _s, sc in pool)
            capped = []
            for sym, sc in pool:
                w = remaining * max(sc, 0.05) / total
                if w >= WEIGHT_CAP:
                    weights[sym] = WEIGHT_CAP
                    remaining -= WEIGHT_CAP
                    capped.append((sym, sc))
            if not capped:
                for sym, sc in pool:
                    weights[sym] = remaining * max(sc, 0.05) / total
                break
            pool = [(s, sc) for s, sc in pool if (s, sc) not in capped]
        return {s: w for s, w in weights.items() if w >= MIN_WEIGHT}

    # -- order plumbing ------------------------------------------------------
    def _id(self):
        self.counter += 1
        return "senja-%d" % self.counter

    def buy_order(self, symbol, notional):
        return {"side": "buy", "client_id": self._id(), "symbol": symbol,
                "notional_quote_units": str(int(notional)),
                "max_slippage_bps": BUY_SLIP_BPS}

    def sell_order(self, symbol, qty):
        return {"side": "sell", "client_id": self._id(), "symbol": symbol,
                "qty": str(int(qty)), "max_slippage_bps": SELL_SLIP_BPS}

    def rebalance(self, want):
        """Orders moving current weights toward `want` (dict of weights)."""
        orders = []
        cash_left = self.cash
        sold = False
        # Sells first: exits and trims. (Proceeds land next bar, so buys
        # below are limited to cash already on hand.)
        for sym in sorted(self.positions):
            qty = self.positions[sym]
            if qty <= 0:
                continue
            cur = self.weight(sym)
            goal = want.get(sym, 0.0)
            if goal <= 0.0:
                # Let a still-trending winner run even if it fell out
                # of the top-4; exit only when its own trend breaks.
                if cur >= 0.01 and sym not in getattr(self, "keep", set()):
                    orders.append(self.sell_order(sym, qty))
                    sold = True
            elif cur - goal > 0.10:
                # Trim only a large overshoot; small ones are winners
                # outgrowing their target, which is the point.
                frac = (cur - goal) / cur
                sell_qty = int(qty * frac)
                if sell_qty > 0 and self.value(sym, sell_qty) >= self.min_notional:
                    orders.append(self.sell_order(sym, sell_qty))
                    sold = True
        # Buys, best gap first, within cash and the weight cap.
        gaps = []
        for sym, goal in want.items():
            gap = goal - self.weight(sym)
            if gap > TRADE_BAND or (self.weight(sym) == 0.0 and goal >= MIN_WEIGHT):
                gaps.append((gap, sym))
        for gap, sym in sorted(gaps, reverse=True):
            room = WEIGHT_CAP - self.weight(sym)
            spend = int(min(gap, room) * self.equity)
            if self.weight(sym) == 0.0 and not getattr(self, "strong_tape", False):
                # Scale into a new name at half size; the next
                # rebalance adds the rest only if it is still trending.
                # Bounce-tops are where full-size entries go to die.
                # In a confirmed strong tape, though, half size just
                # lags buy-and-hold, so enter at full size there.
                spend = int(spend * 0.55)
            spend = min(spend, cash_left)
            if spend >= max(self.min_notional, int(0.02 * self.equity)):
                orders.append(self.buy_order(sym, spend))
                cash_left -= spend
        if sold and gaps:
            # Some buys may have been starved by unsettled sell proceeds;
            # come back next bar to finish the rotation.
            self.finish_rotation = True
        return orders

    def risk_exits(self):
        orders = []
        for sym in sorted(self.positions):
            qty = self.positions[sym]
            if qty <= 0:
                continue
            a = self.analyse(sym)
            if a is None:
                continue
            score, _ret6, vol = a[0], a[1], a[2]
            closes = self.closes[sym]
            h3 = min(3, len(closes) - 1)
            drop3 = math.log(closes[-1] / closes[-1 - h3]) if h3 else 0.0
            cost = self.cost.get(sym, 0)
            pnl = (self.value(sym, qty) / cost - 1.0) if cost > 0 else 0.0
            # Trailing stop from the peak close since entry: momentum
            # scores lag a reversal by construction (the 12/24h terms
            # stay positive into a crash), so price itself gets a vote.
            peak = self.peak.get(sym, closes[-1])
            trail = min(0.04, max(0.02, 3.0 * vol))
            trailed_out = closes[-1] < peak * (1.0 - trail) and pnl < 0.01
            crashing = drop3 < -0.02 and pnl < 0.0
            if trailed_out or crashing or \
               (score < 0 and drop3 < -2.2 * vol * math.sqrt(max(h3, 1))) or \
               (pnl < -0.045 and score < 0.0):
                orders.append(self.sell_order(sym, qty))
                self.finish_rotation = True
        return orders

    def activity_floor(self, orders):
        """Guarantee the >=8-trade guardrail without churning.

        Pace check every 6 bars: if filled+pending is behind, make one
        small 3%-of-equity adjustment in the direction of the best score
        (buy it, or trim the biggest holding if cash is the constraint).
        """
        if orders or self.seq < 18 or self.seq % 9 != 0:
            return orders
        pace = min(9, 3 + self.seq // 9)
        if self.filled + self.pending >= pace:
            return orders
        info = {s: self.analyse(s) for s in self.symbols}
        info = {s: v for s, v in info.items() if v is not None}
        if not info:
            return orders
        best = max(info, key=lambda s: info[s][0])
        slice_units = int(0.03 * self.equity)
        if self.cash >= slice_units and self.weight(best) < WEIGHT_CAP - 0.03:
            return [self.buy_order(best, slice_units)]
        held = [s for s in self.positions if self.positions[s] > 0]
        if held:
            biggest = max(held, key=lambda s: self.weight(s))
            qty = self.positions[biggest]
            sell_qty = max(1, int(qty * 0.15))
            if self.value(biggest, sell_qty) >= self.min_notional:
                return [self.sell_order(biggest, sell_qty)]
        return orders

    # -- main per-bar decision ---------------------------------------------
    def on_batch(self, batch):
        self.seq = int(batch["seq"])
        for bar in batch.get("bars", []):
            sym = bar["symbol"]
            if sym not in self.meta:
                continue
            price = int(bar["c"])
            self.last_price[sym] = price
            scale = 10 ** int(self.meta[sym]["price_scale"])
            self.closes[sym].append(price / scale)
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.filled += 1
            if self.pending > 0:
                self.pending -= 1
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {}
        self.cost = {}
        for pos in account.get("positions", []):
            self.positions[pos["symbol"]] = int(pos["qty"])
            self.cost[pos["symbol"]] = int(pos["cost_quote_units"])
        for sym in list(self.peak):
            if self.positions.get(sym, 0) <= 0:
                del self.peak[sym]
        for sym, qty in self.positions.items():
            if qty > 0 and self.closes.get(sym):
                self.peak[sym] = max(self.peak.get(sym, 0.0), self.closes[sym][-1])

        orders = []
        if self.seq < self.warmup:
            return orders
        live_seq = self.seq - self.warmup
        if live_seq == 0:
            basket = [(s, w) for s, w in STARTER if s in self.meta]
            if not basket:                            # unexpected universe
                basket = [(s, 0.5 / len(self.symbols)) for s in self.symbols[:4]]
            cash_left = self.cash
            for sym, w in basket:
                spend = min(int(w * self.equity), cash_left)
                if spend >= self.min_notional:
                    orders.append(self.buy_order(sym, spend))
                    cash_left -= spend
        elif live_seq >= FIRST_RANK_BAR and (
                (live_seq - FIRST_RANK_BAR) % REBALANCE_EVERY == 0
                or self.finish_rotation):
            self.finish_rotation = False
            orders = self.rebalance(self.targets())
        else:
            orders = self.risk_exits()
        orders = self.activity_floor(orders)
        orders = orders[: int(self.caps["max_orders_per_bar"])]
        self.pending += len(orders)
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
            orders = bot.on_batch(msg) if bot is not None else []
            out.write(json.dumps(
                {"type": "reply", "seq": int(msg["seq"]), "orders": orders},
                separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
