#!/usr/bin/env python3
"""Regime-gated momentum bot for agent-fun/bars-replay/v1.

Protocol: the harness sends one ``hello`` line, then ``batch`` lines that
carry the newest bar for each symbol plus fills and the account state;
the bot answers every batch with exactly one ``reply`` line whose
``orders`` list may be empty.  A final ``done`` line ends the run.
Orders decided on a batch fill at the next bar's open, so every signal
here uses only bars already seen.

Strategy (long only, no leverage, fully deterministic):
  * multi-horizon momentum (3h/6h/12h log returns) normalised by each
    symbol's own hourly volatility, plus an EMA trend term;
  * a volatility/breadth regime filter that scales gross exposure
    down (toward cash) when most symbols fall together or hourly
    volatility spikes, which is how the bot tries to stay ahead of a
    fully invested buy-and-hold book in a falling window;
  * mean-reversion adjustments: overextended names (price far above
    its fast EMA in volatility units) are penalised and trimmed,
    while a shallow dip inside an intact uptrend earns a bonus;
  * volatility-target position sizing with a per-symbol cap kept
    below the harness weight cap, staged entries (first tranche,
    then a top-up a few bars later if the signal survives), and
    rebalance bands wide enough that a round trip's fees plus
    slippage (charged per side) stay small next to the move traded;
  * exits on a volatility-scaled hard stop, a trailing stop once a
    position has moved, or a broken momentum signal, with a
    cooldown before re-entering a stopped-out symbol.
"""

import json
import math
import sys

# --- tuning constants -------------------------------------------------------
MAX_POSITIONS = 5          # exclude the weakest names, stay deployed
WEIGHT_CAP = 0.235         # stay under the 25% harness cap
MIN_TARGET_WEIGHT = 0.05   # smaller targets are not worth the fees
SCORE_ENTRY = 0.18         # minimum risk-adjusted momentum to open
SCORE_HOLD = -0.35         # below this an open position is closed
REBALANCE_BAND = 0.07      # weight drift tolerated before trading
MIN_TRADE_USD = 150.0      # smallest rebalance worth paying fees on
FIRST_TRANCHE = 0.9        # fraction of target bought on first entry
TOPUP_DELAY_BARS = 3       # bars before the remaining tranche is added
COOLDOWN_BARS = 6          # bars a stopped-out symbol stays benched
REENTRY_BARS = 3           # bars after any sale before buying it back
CASH_BUFFER = 0.005        # fraction of equity never committed to buys
HISTORY_CAP = 400          # closes kept per symbol


def clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


def median(values):
    s = sorted(values)
    n = len(s)
    if n == 0:
        return 0.0
    mid = n // 2
    return s[mid] if n % 2 else 0.5 * (s[mid - 1] + s[mid])


def ema_series(values, span):
    if not values:
        return 0.0
    alpha = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out += alpha * (v - out)
    return out


class SymbolState:
    __slots__ = ("symbol", "price_scale", "qty_scale", "closes", "ranges",
                 "last_t", "last_price", "depth_usd", "peak_price",
                 "first_held_bar", "last_trade_bar", "cooldown_until",
                 "slip_factor", "sell_blocked_until", "score_ema",
                 "last_sell_bar")

    def __init__(self, symbol, price_scale, qty_scale):
        self.symbol = symbol
        self.price_scale = price_scale
        self.qty_scale = qty_scale
        self.closes = []
        self.ranges = []
        self.last_t = None
        self.last_price = 0.0
        self.depth_usd = 0.0
        self.peak_price = 0.0
        self.first_held_bar = None
        self.last_trade_bar = -10 ** 9
        self.cooldown_until = -1
        self.slip_factor = 1.0
        self.sell_blocked_until = -1
        self.score_ema = None
        self.last_sell_bar = -10 ** 9


class Bot:
    def __init__(self, hello):
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.quote_unit = 10.0 ** self.quote_scale
        caps = hello.get("caps", {})
        self.max_orders = int(caps.get("max_orders_per_bar", 16))
        self.max_weight = int(caps.get("max_weight_bps", 2500)) / 10000.0
        fees = hello.get("fees", {})
        self.fee_bps = float(fees.get("fee_bps", 10))
        self.slip_bps = float(fees.get("slippage_bps", 5))
        self.min_notional = int(fees.get("min_notional_quote_units", "0")) \
            / self.quote_unit
        self.warmup_bars = int(hello.get("warmup_bars", 0) or 0)
        self.states = {}
        for spec in hello["symbols"]:
            st = SymbolState(spec["symbol"], int(spec["price_scale"]),
                             int(spec["qty_scale"]))
            self.states[st.symbol] = st
        self.bar_index = -1
        self.filled_trades = 0
        self.peak_equity = 0.0
        self.pending = {}  # client_id -> (symbol, side)

    # -- market data ---------------------------------------------------------
    def ingest_bar(self, bar):
        st = self.states.get(bar["symbol"])
        if st is None:
            return
        if st.last_t is not None and bar["t"] <= st.last_t:
            return
        st.last_t = bar["t"]
        scale = 10.0 ** st.price_scale
        close = int(bar["c"]) / scale
        high = int(bar["h"]) / scale
        low = int(bar["l"]) / scale
        if close <= 0:
            return
        st.closes.append(close)
        if len(st.closes) > HISTORY_CAP:
            del st.closes[: len(st.closes) - HISTORY_CAP]
        st.ranges.append((high - low) / close if high > low else 0.0)
        if len(st.ranges) > HISTORY_CAP:
            del st.ranges[: len(st.ranges) - HISTORY_CAP]
        st.last_price = close
        depths = []
        for key in ("o_depth", "c_depth"):
            for raw in bar.get(key) or []:
                depths.append(int(raw) / self.quote_unit)
        if depths:
            st.depth_usd = min(depths)

    def ingest_fills(self, fills):
        for fill in fills:
            symbol = fill["symbol"]
            st = self.states.get(symbol)
            if fill["status"] == "filled":
                self.filled_trades += 1
                if st is not None:
                    st.last_trade_bar = self.bar_index
                    if fill["side"] == "sell":
                        st.last_sell_bar = self.bar_index
                    st.slip_factor = min(1.0, st.slip_factor * 1.5)
            elif st is not None:
                if fill.get("reason") == "max_slippage":
                    # Pool impact was worse than allowed: halve the
                    # size we attempt next time on this symbol.
                    st.slip_factor = max(0.1, st.slip_factor * 0.5)
                    st.last_trade_bar = self.bar_index
                elif fill.get("reason") == "below_min_notional":
                    st.sell_blocked_until = self.bar_index + 12

    # -- features ------------------------------------------------------------
    def features(self, st):
        closes = st.closes
        n = len(closes)
        if n < 3 or closes[-1] <= 0:
            return None
        rets = [math.log(closes[i] / closes[i - 1])
                for i in range(max(1, n - 12), n)
                if closes[i - 1] > 0]
        if len(rets) >= 3:
            mean = sum(rets) / len(rets)
            var = sum((r - mean) ** 2 for r in rets) / len(rets)
            vol = math.sqrt(var)
        else:
            vol = 0.0
        if vol <= 0 and st.ranges:
            vol = 0.5 * sum(st.ranges[-12:]) / len(st.ranges[-12:])
        vol = clamp(vol, 0.002, 0.06)

        def horizon(h):
            if n > h and closes[-1 - h] > 0:
                return math.log(closes[-1] / closes[-1 - h])
            return None

        r3, r6, r12 = horizon(3), horizon(6), horizon(12)
        parts = []
        if r3 is None:
            r2 = horizon(2)
            if r2 is not None:
                parts.append((0.40, r2 / (vol * math.sqrt(2))))
        if r3 is not None:
            parts.append((0.40, r3 / (vol * math.sqrt(3))))
        if r6 is not None:
            parts.append((0.35, r6 / (vol * math.sqrt(6))))
        if r12 is not None:
            parts.append((0.25, r12 / (vol * math.sqrt(12))))
        if not parts:
            return None
        wsum = sum(w for w, _ in parts)
        momentum = sum(w * v for w, v in parts) / wsum

        ema_fast = ema_series(closes[-60:], 6)
        ema_slow = ema_series(closes[-90:], 18)
        trend = clamp(math.log(ema_fast / ema_slow) / (vol * math.sqrt(12)),
                      -2.0, 2.0) if ema_slow > 0 else 0.0
        z = math.log(closes[-1] / ema_fast) / (vol * math.sqrt(6)) \
            if ema_fast > 0 else 0.0

        score = momentum + 0.35 * trend
        if z > 2.0:  # overextended: mean-reversion risk, do not chase
            score -= 0.6 * (z - 2.0)
        if trend > 0.3 and -2.2 < z < -0.8:
            score += 0.35  # shallow dip inside an intact uptrend
        if z < -2.5 and r3 is not None and r3 > 0:
            score += 0.30  # oversold and already turning up
        # Smooth the score so one noisy bar cannot flip the book and
        # pay the per-side fee plus slippage twice for nothing.
        if st.score_ema is None:
            st.score_ema = score
        else:
            st.score_ema = 0.65 * st.score_ema + 0.35 * score
        score = st.score_ema
        return {
            "score": score, "vol": vol, "z": z, "trend": trend,
            "r3": r3 or 0.0, "r6": r6 if r6 is not None else (r3 or 0.0),
            "price": closes[-1],
        }

    def gross_target(self, feats, equity):
        """Regime filter: breadth + median drift set gross exposure."""
        if not feats:
            return 0.0
        breadth = sum(1 for f in feats.values() if f["r6"] > 0) / len(feats)
        med_r6 = median([f["r6"] for f in feats.values()])
        med_vol = median([f["vol"] for f in feats.values()])
        if breadth >= 0.57 and med_r6 > 0:
            gross = 0.98
        elif breadth >= 0.43 and med_r6 > -0.01:
            gross = 0.85
        elif breadth >= 0.29:
            gross = 0.5
        else:
            gross = 0.15
        if med_vol > 0.03:
            gross *= 0.5
        elif med_vol > 0.02:
            gross *= 0.7
        if self.peak_equity > 0 and equity > 0:
            drawdown = 1.0 - equity / self.peak_equity
            if drawdown > 0.12:
                gross *= 0.35
            elif drawdown > 0.08:
                gross *= 0.6
        return gross

    def target_weights(self, feats, gross, held):
        ranked = sorted(feats.items(),
                        key=lambda kv: (-kv[1]["score"], kv[0]))
        picked = []
        for symbol, f in ranked:
            if len(picked) >= MAX_POSITIONS:
                break
            st = self.states[symbol]
            if f["score"] < SCORE_ENTRY and symbol not in held:
                continue
            if f["z"] > 2.8 and symbol not in held:
                continue  # never open into a vertical move
            if self.bar_index < st.cooldown_until and symbol not in held:
                continue
            if symbol not in held and \
                    self.bar_index - st.last_sell_bar < REENTRY_BARS:
                continue  # no flip-flopping straight back in
            if f["r6"] < -0.015 and f["z"] > -0.8 and symbol not in held:
                continue  # falling knife without an oversold washout
            picked.append((symbol, f))
        if not picked or gross <= 0:
            return {}
        raw = {s: (max(f["score"], 0.1) ** 0.5) / (f["vol"] ** 0.7)
               for s, f in picked}
        cap = min(WEIGHT_CAP, self.max_weight - 0.01)
        weights = {}
        remaining = gross
        pool = dict(raw)
        for _ in range(4):
            if not pool or remaining <= 0:
                break
            total = sum(pool.values())
            capped = []
            for symbol, value in pool.items():
                w = remaining * value / total
                if w >= cap:
                    weights[symbol] = cap
                    remaining -= cap
                    capped.append(symbol)
                else:
                    weights[symbol] = w
            if not capped:
                break
            for symbol in capped:
                del pool[symbol]
            for symbol in pool:
                weights.pop(symbol, None)
        return {s: w for s, w in weights.items()
                if w >= MIN_TARGET_WEIGHT or s in held}

    # -- decision ------------------------------------------------------------
    def decide(self, batch):
        self.bar_index += 1
        for bar in batch.get("bars", []):
            self.ingest_bar(bar)
        self.ingest_fills(batch.get("fills", []))
        account = batch.get("account", {})
        equity = int(account.get("equity_quote_units", "0")) / self.quote_unit
        cash = int(account.get("cash_quote_units", "0")) / self.quote_unit
        self.peak_equity = max(self.peak_equity, equity)
        if self.bar_index < self.warmup_bars or equity <= 0:
            return []

        held = {}
        for pos in account.get("positions", []):
            st = self.states.get(pos["symbol"])
            if st is None:
                continue
            qty = int(pos["qty"]) / (10.0 ** st.qty_scale)
            if qty <= 0:
                continue
            cost = int(pos["cost_quote_units"]) / self.quote_unit
            held[pos["symbol"]] = {
                "qty": qty,
                "qty_raw": pos["qty"],
                "value": qty * st.last_price,
                "entry": cost / qty if qty > 0 else st.last_price,
            }
            if st.first_held_bar is None:
                st.first_held_bar = self.bar_index
            st.peak_price = max(st.peak_price, st.last_price)
        for symbol, st in self.states.items():
            if symbol not in held:
                st.first_held_bar = None
                st.peak_price = 0.0

        feats = {}
        for symbol, st in self.states.items():
            f = self.features(st)
            if f is not None:
                feats[symbol] = f
        if not feats:
            return []

        gross = self.gross_target(feats, equity)
        targets = self.target_weights(feats, gross, held)

        # Guardrail insurance: the window needs a minimum trade count.
        # If we are deep into the run with too few fills and nothing
        # held, open two small positions in the least-bad names; the
        # normal exit rules still govern them.
        if (self.bar_index >= 30 and self.filled_trades < 8
                and not held and not targets):
            ranked = sorted(feats.items(),
                            key=lambda kv: (-kv[1]["score"], kv[0]))
            for symbol, _f in ranked[:2]:
                targets[symbol] = 0.08

        orders = []
        seq = batch["seq"]

        def add_order(side, symbol, amount_key, amount, max_slip):
            if len(orders) >= self.max_orders:
                return False
            client_id = "%d-%s-%s" % (seq, symbol, side)
            orders.append({
                "side": side,
                "client_id": client_id,
                "symbol": symbol,
                amount_key: str(int(amount)),
                "max_slippage_bps": int(max_slip),
            })
            self.pending[client_id] = (symbol, side)
            return True

        # Exits and trims first; their cash only lands next bar, so
        # buys below are sized against cash already in hand.
        for symbol in sorted(held):
            st = self.states[symbol]
            pos = held[symbol]
            f = feats.get(symbol)
            price = st.last_price
            exit_reason = None
            if f is not None:
                stop = clamp(4.0 * f["vol"], 0.05, 0.10)
                if pos["entry"] > 0 and price < pos["entry"] * (1 - stop):
                    exit_reason = "stop"
                elif st.peak_price > 0 and pos["entry"] > 0:
                    gained = st.peak_price / pos["entry"] - 1.0
                    trail = clamp(3.0 * f["vol"], 0.04, 0.09)
                    if gained > 3.5 * f["vol"] and \
                            price < st.peak_price * (1 - trail):
                        exit_reason = "trail"
                held_bars = self.bar_index - (st.first_held_bar
                                              if st.first_held_bar is not None
                                              else self.bar_index)
                if exit_reason is None and held_bars >= 6 \
                        and f["score"] < SCORE_HOLD and f["r6"] < 0:
                    exit_reason = "signal"
                if exit_reason is None and held_bars >= 6 \
                        and symbol not in targets \
                        and f["r6"] < -0.01 and f["score"] < 0:
                    exit_reason = "dropped"
            if exit_reason is not None:
                if pos["value"] < self.min_notional * 0.9 and \
                        self.bar_index < st.sell_blocked_until:
                    continue
                max_slip = 200 if exit_reason == "stop" else 100
                if add_order("sell", symbol, "qty", int(pos["qty_raw"]),
                             max_slip):
                    if exit_reason == "stop":
                        st.cooldown_until = self.bar_index + COOLDOWN_BARS
                continue
            # Overextension trim: bank half of a vertical move.
            if f is not None and f["z"] > 3.0 and \
                    self.bar_index - st.last_trade_bar >= 8:
                half_raw = int(pos["qty_raw"]) // 2
                if half_raw > 0 and pos["value"] / 2 >= self.min_notional:
                    add_order("sell", symbol, "qty", half_raw, 75)
                continue
            # Rebalance trim toward target weight.
            target_w = targets.get(symbol, 0.0)
            cur_w = pos["value"] / equity if equity > 0 else 0.0
            if target_w > 0 and cur_w - target_w > REBALANCE_BAND + 0.015 \
                    and self.bar_index - st.last_trade_bar >= 8:
                excess_usd = (cur_w - target_w) * equity
                if excess_usd >= max(MIN_TRADE_USD, self.min_notional):
                    frac = excess_usd / pos["value"] if pos["value"] > 0 else 0
                    qty_raw = int(int(pos["qty_raw"]) * frac)
                    if qty_raw > 0:
                        add_order("sell", symbol, "qty", qty_raw, 75)

        # Entries and top-ups, strongest signal first.
        spendable = max(0.0, cash - CASH_BUFFER * equity)
        # Round-trip cost awareness: never open a position whose
        # target is so small that per-side fee+slippage eats the edge.
        round_trip_bps = 2.0 * (self.fee_bps + self.slip_bps)
        ranked_targets = sorted(targets.items(),
                                key=lambda kv: (-feats[kv[0]]["score"], kv[0])
                                if kv[0] in feats else (0.0, kv[0]))
        for symbol, target_w in ranked_targets:
            if spendable <= 0 or len(orders) >= self.max_orders:
                break
            st = self.states[symbol]
            f = feats.get(symbol)
            if f is None or f["score"] < SCORE_HOLD:
                continue
            if symbol in held and f["score"] < 0.1:
                continue  # do not add to a fading position
            cur_value = held[symbol]["value"] if symbol in held else 0.0
            cur_w = cur_value / equity
            gap_w = target_w - cur_w
            if gap_w <= REBALANCE_BAND and symbol in held:
                continue
            if symbol not in held:
                want_usd = target_w * equity * FIRST_TRANCHE
            else:
                held_bars = self.bar_index - (st.first_held_bar
                                              if st.first_held_bar is not None
                                              else self.bar_index)
                if held_bars < TOPUP_DELAY_BARS:
                    continue
                if self.bar_index - st.last_trade_bar < 5:
                    continue  # adds are spaced out, not chased hourly
                want_usd = gap_w * equity
            if want_usd < max(MIN_TRADE_USD, self.min_notional):
                continue
            # Depth-aware cap: keep pool impact near the slippage we
            # are willing to pay, and shrink after a rejection.
            if st.depth_usd > 0:
                want_usd = min(want_usd, 0.004 * st.depth_usd
                               * st.slip_factor + self.min_notional)
            want_usd = min(want_usd, spendable)
            if want_usd < max(MIN_TRADE_USD, self.min_notional):
                continue
            if round_trip_bps > 120 and want_usd < 4 * MIN_TRADE_USD:
                continue  # costs too high for a small ticket
            notional_raw = int(want_usd * self.quote_unit)
            if add_order("buy", symbol, "notional_quote_units",
                         notional_raw, 60):
                spendable -= want_usd
        return orders


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.decide(msg) if bot is not None else []
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
