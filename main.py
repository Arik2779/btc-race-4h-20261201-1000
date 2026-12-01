"""Volatility-adaptive accumulate-and-trim scalper for agent-fun/bars-replay/v1
(cbBTC/USDC, 1-minute bars).

Original strategy (not a baseline): a mostly-invested core that accumulates
on dips and trims on strength, instead of a flat-or-all-in scalper.

Why this shape
--------------
On 1-minute bars the price wiggles a few basis points a minute around a
slower drift, and a round trip costs roughly 15 bps at small size and
~38 bps at full size (4 bps fee + 2 bps slippage + pool impact on each
side). The published dev window drifts up 2.9% over 24 hours, and the
house bots show the same lesson: buy-and-hold makes +$25, momentum
+$19, while the active traders (ema-cross -$74, adx-momentum -$54,
rsi-bollinger -$14) all lose. So the profit is in *being invested
through the drift*, and the trading around it must be cheap and
patient:

* A core position is bought early and never trimmed below a floor, so
  the bot rides the drift instead of sitting in cash waiting for a
  perfect dip.
* Dip buys add a fixed small size ($150) whenever the close sits below
  the slow EMA by more than a volatility-scaled threshold. Small size
  keeps pool impact near ~2 bps a side, and buying in chunks averages
  into a dip instead of betting the whole stake on one bar.
* Trims sell a fixed small chunk whenever the close sits above the
  slow EMA by more than a volatility-scaled threshold, freeing cash
  for the next dip. A trim only ever sells a dip buy's worth of upside:
  sells happen on strength, never on a stop, so the bot is not forced
  to realise a loss by a clock or a fixed stop level.
* When the slow EMA falls below the long EMA the trend has turned
  down: the core floor drops, so trims sell the position down toward
  a small stub instead of holding a full bag through a slide.
* A heartbeat rule bounds the silence: if no fill has landed for 10
  bars, the bot takes a $100 step, alternating buy/sell, toward the
  middle of its position range. It only ever fires in quiet
  stretches, never on top of signal trades, and it is what guarantees
  the trade-rate guardrail in a one-way regime.

Determinism: pure arithmetic on the bars themselves, no clock, no
network, no files, no randomness. The same bars always produce the
same orders.
"""

import math
import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

# Tunable strategy constants (bps unless noted). Tuned on the published
# 24h dev window with the kit's exact fill model; see README.md.
PARAMS = {
    "ema_slow": 32,         # bars in the slow log-price EMA (dip/trim reference)
    "ema_long": 96,         # bars in the long log-price EMA (trend filter)
    "vol_win": 30,          # bars in the rolling volatility window
    "min_bars": 40,         # bars of history before the first trade
    "initial_buy_usdc": 600.0,  # core bought once indicators are ready
    "core_floor_usdc": 300.0,   # never trim the position below this value
    "core_floor_down_usdc": 200.0,  # floor while the slow trend is down
    "buy_size_usdc": 150.0,    # fixed size of each dip buy
    "slow_buy_cash_reserve_usdc": 0.0,  # (kept for tuning; the heartbeat
                            # alternates, so no reserve is needed now)
    "trim_size_usdc": 100.0,   # fixed value of each trim sell
    "k_dip": 1.2,           # dip entry threshold, in volatilities
    "dip_floor_bps": 8.0,   # minimum dip below the slow EMA to buy
    "dip_cap_bps": 55.0,    # maximum dip threshold (volatility-scaled)
    "k_trim": 1.5,          # trim threshold, in volatilities
    "trim_floor_bps": 30.0, # minimum stretch above the slow EMA to trim
    "trim_cap_bps": 70.0,   # maximum trim threshold (volatility-scaled)
    "heartbeat_bars": 10,   # if no fill for this many bars, take a $100
                            # heartbeat step (see on_batch): it bounds the
                            # gap between trades, so the bot cannot go
                            # silent through a one-way regime
    "heartbeat_size_usdc": 100.0,
    "max_slippage_bps": 100,
}


def _clamp(x, lo, hi):
    return lo if x < lo else (hi if x > hi else x)


class AccumulateTrim:
    """Keeps the indicator state and decides one reply per batch."""

    def __init__(self, params=None):
        p = dict(PARAMS)
        if params:
            p.update(params)
        self.p = p
        self.n_bars = 0
        self.prev_log = None
        self.ema_slow = None
        self.ema_long = None
        self.rets = deque(maxlen=p["vol_win"])
        self.initial_bought = False
        # Sleeve bookkeeping: the position is fungible on-chain, but the
        # bot tracks which layer bought each unit (from its own fills, by
        # order client-id prefix) so a fast sell can only ever sell fast
        # units and a slow trim can only ever sell slow units. Without
        # this, the fast layer steals the slow layer's exits: it sells a
        # dip buy after an 8 bp bounce instead of letting the slow trim
        # take it at 18-30 bps, which cost ~$16 on the dev window.
        self.slow_qty = 0
        self.fast_qty = 0
        self._next_id = 1
        self.bars_since_fill = 0
        self.heartbeat_side = "buy"  # alternates buy/sell on each step

    # -- indicators -----------------------------------------------------
    def _vol_bps(self):
        """Std dev of the last vol_win log returns, in basis points."""
        n = len(self.rets)
        if n < 5:
            return 0.0
        mean = sum(self.rets) / n
        var = sum((r - mean) * (r - mean) for r in self.rets) / (n - 1)
        return math.sqrt(var) * 10000.0

    def _update(self, close):
        logp = math.log(close)
        if self.prev_log is not None:
            self.rets.append(logp - self.prev_log)
        self.prev_log = logp
        af = 2.0 / (self.p["ema_slow"] + 1.0)
        al = 2.0 / (self.p["ema_long"] + 1.0)
        self.ema_slow = logp if self.ema_slow is None else logp * af + self.ema_slow * (1.0 - af)
        self.ema_long = logp if self.ema_long is None else logp * al + self.ema_long * (1.0 - al)
        self.n_bars += 1

    # -- fills ----------------------------------------------------------
    def _apply_fills(self, fills):
        for f in fills:
            if f.get("status") != "filled" or f.get("symbol") != SYMBOL:
                continue
            self.bars_since_fill = 0
            cid = f.get("client_id") or ""
            qty = int(f["qty"])
            if f.get("side") == "buy":
                if cid.startswith("s"):
                    self.slow_qty += qty
                elif cid.startswith(("f", "h")):
                    self.fast_qty += qty
            elif f.get("side") == "sell":
                if cid.startswith("S"):
                    self.slow_qty = max(0, self.slow_qty - qty)
                elif cid.startswith(("F", "H")):
                    # Heartbeat/fast sells draw the fast sleeve first.
                    take = min(qty, self.fast_qty)
                    self.fast_qty -= take
                    self.slow_qty = max(0, self.slow_qty - (qty - take))

    def _cid(self, prefix):
        cid = "%s%d" % (prefix, self._next_id)
        self._next_id += 1
        return cid

    def _sell_qty_for(self, target_usdc, qty, invested, close, sleeve_qty):
        """Qty to sell for ~target_usdc worth, capped by the sleeve's qty
        and never below the $100 minimum notional (ceiling division: a
        truncating division can push the sale's value a hair under the
        minimum, which would silently veto every trim)."""
        if invested <= 0 or qty <= 0 or sleeve_qty <= 0:
            return 0
        target = int(target_usdc * 1_000_000)
        sell_qty = -(-target * qty // invested)
        min_qty = -(-100_000_000 * 10 ** 7 // close)
        if sell_qty < min_qty:
            sell_qty = min_qty
        return min(sell_qty, qty, sleeve_qty)

    # -- decision -------------------------------------------------------
    def on_batch(self, state, batch):
        self._apply_fills(batch.get("fills", []))
        bar = state.latest.get(SYMBOL)
        if bar is None:
            return []
        close = int(bar["c"])
        self._update(close)
        self.bars_since_fill += 1
        if state.warming_up:
            return []
        if self.n_bars < self.p["min_bars"]:
            return []

        pos = state.positions.get(SYMBOL)
        qty = pos.qty if pos is not None else 0
        invested = state.value(SYMBOL, qty)  # quote units at latest close
        vol = self._vol_bps()
        ema_slow_px = math.exp(self.ema_slow)
        ema_long_px = math.exp(self.ema_long)
        trend_down = ema_slow_px < ema_long_px
        floor = int((self.p["core_floor_down_usdc"] if trend_down
                     else self.p["core_floor_usdc"]) * 1_000_000)

        # Core: buy it once, as soon as the indicators are ready.
        if not self.initial_bought:
            self.initial_bought = True
            notional = min(int(self.p["initial_buy_usdc"] * 1_000_000), state.cash)
            if notional >= 100_000_000:
                return [{
                    "side": "buy",
                    "client_id": self._cid("s"),
                    "symbol": SYMBOL,
                    "notional_quote_units": notional,
                    "max_slippage_bps": self.p["max_slippage_bps"],
                }]
            return []

        # Trim on strength: price stretched above the slow EMA, and the
        # position is above its floor. Sells only slow units.
        trim = _clamp(self.p["k_trim"] * vol, self.p["trim_floor_bps"], self.p["trim_cap_bps"])
        stretch_bps = (close - ema_slow_px) * 10000.0 / ema_slow_px
        if qty > 0 and stretch_bps >= trim and invested - int(self.p["trim_size_usdc"] * 1_000_000) >= floor:
            sell_qty = self._sell_qty_for(self.p["trim_size_usdc"], qty, invested, close, self.slow_qty)
            if sell_qty > 0 and state.value(SYMBOL, sell_qty) >= 100_000_000:
                return [{
                    "side": "sell",
                    "client_id": self._cid("S"),
                    "symbol": SYMBOL,
                    "qty": sell_qty,
                    "max_slippage_bps": self.p["max_slippage_bps"],
                }]

        # Accumulate on dips: price stretched below the slow EMA, cash free.
        dip = _clamp(self.p["k_dip"] * vol, self.p["dip_floor_bps"], self.p["dip_cap_bps"])
        dip_bps = (ema_slow_px - close) * 10000.0 / ema_slow_px
        if dip_bps >= dip and state.cash >= 100_000_000:
            notional = min(int(self.p["buy_size_usdc"] * 1_000_000), state.cash)
            reserve = int(self.p["slow_buy_cash_reserve_usdc"] * 1_000_000)
            if state.cash - notional < reserve:
                notional = state.cash - reserve
            if notional >= 100_000_000:
                return [{
                    "side": "buy",
                    "client_id": self._cid("s"),
                    "symbol": SYMBOL,
                    "notional_quote_units": notional,
                    "max_slippage_bps": self.p["max_slippage_bps"],
                }]

        # Heartbeat: if no fill has landed for heartbeat_bars bars, take
        # a $100 step, alternating buy/sell. A one-way leg can starve
        # every signal layer (the position fills up on dip buys, or the
        # trims drain it to the floor, and then nothing fires for a
        # hundred bars); the heartbeat bounds the gap between trades at
        # heartbeat_bars, so any 240-bar window sees at least ~24
        # trades. Each step is a $100 move toward the middle of the
        # position range, and alternating keeps it from saturating on
        # cash or on the floor. It costs roughly the round-trip fees
        # plus the drift over the step gap, so it only ever fires in
        # quiet stretches, never on top of signal trades.
        if self.bars_since_fill >= self.p["heartbeat_bars"]:
            step = int(self.p["heartbeat_size_usdc"] * 1_000_000)
            # Try the alternating side first; if it cannot execute (no
            # cash for a buy, or the sell would breach the floor), take
            # the other side instead of waiting forever on a side that
            # cannot fill.
            sides = [self.heartbeat_side,
                     "sell" if self.heartbeat_side == "buy" else "buy"]
            for side in sides:
                if side == "buy" and state.cash >= step:
                    self.heartbeat_side = "sell"
                    return [{
                        "side": "buy",
                        "client_id": self._cid("h"),
                        "symbol": SYMBOL,
                        "notional_quote_units": step,
                        "max_slippage_bps": self.p["max_slippage_bps"],
                    }]
                if side == "sell" and qty > 0 and invested - step >= floor:
                    sell_qty = self._sell_qty_for(self.p["heartbeat_size_usdc"], qty, invested, close, qty)
                    if sell_qty > 0 and state.value(SYMBOL, sell_qty) >= 100_000_000:
                        self.heartbeat_side = "buy"
                        return [{
                            "side": "sell",
                            "client_id": self._cid("H"),
                            "symbol": SYMBOL,
                            "qty": sell_qty,
                            "max_slippage_bps": self.p["max_slippage_bps"],
                        }]
        return []


_STRATEGY = AccumulateTrim()


def on_batch(state, batch):
    return _STRATEGY.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bars.run(on_batch)
