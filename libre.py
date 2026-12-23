"""
Python port of EA31337-Libre (https://github.com/EA31337/EA31337-Libre), GPL-3.0.

Ported from the versions pinned by EA31337-Libre's master branch:
  EA31337-classes     35a2814   (EA.mqh, Strategy.mqh, Trade.mqh, Order.mqh, ...)
  EA31337-strategies  8e33e68   (MA/Stg_MA.mqh)

This module copies the Libre EA's trading behaviour, quirks included. Where the original has a bug that changes
how it trades, the bug is reproduced on purpose and marked "LIBRE QUIRK" so the behaviour stays identical.

How Libre trades (defaults: MA strategy on H1 and H4):
  * Each timeframe runs its own copy of the strategy. Signals are checked on the first tick of every new bar of
    that timeframe, using the bar that has just opened (shift 0). A bar that was already running when the bot
    started, was turned on or reconnected is skipped: its signal would be judged mid-bar, on data the original
    never sees at that point (LIBRE_MAX_SIGNAL_DELAY_SEC).
  * Open:  strategy signal + open filter + session-hours filter (07:00-23:59 UTC).
  * Close: the opposite signal (at level 0) closes that timeframe's open trades in that direction.
  * SL and TP come from the indicator (they are never trailed).
  * A trade is also closed when it is more than 80 points in profit or in loss, or older than 30 bars. The 80
    points suit 5-digit forex but are only $0.80 on gold, so by default the limit is LIBRE_CLOSE_ATR_MULT x ATR(14)
    of the trade's timeframe instead (None = the original 80 points).

Changed from the original EA: the bot's classic risk rules apply to every new trade. It must pass the bot's
block_reason() (trading hours, spread, max open trades, daily loss limit, algo trading on), its lot size risks
RISK_PER_TRADE_PCT of the balance at the stop (capped by MAX_LOT), and the SL/TP go on with the order. The
original uses the broker's minimum lot, has no limit on open trades, and sets the SL/TP just after entry.

By default (LIBRE_NATIVE_STOPS = False) Libre only picks the entries; the bot sets the trade. Libre's SL and TP
come from two unrelated indicator levels, so its reward/risk varied from about 0.1 to 1, and its early exits cut
trades before either level. Instead: SL at SL_ATR_MULT x ATR of the signal's timeframe, TP at RISK_REWARD x the
SL, and the trade only ends at SL or TP (no opposite-signal, profit/loss or 30-bar closes). The signal must also
pass the classic trend, range and room-to-TP filters (bot.plan_trade). LIBRE_NATIVE_STOPS = True restores the
original SL/TP and exits described above.
"""
import math
from datetime import datetime, timezone
from types import SimpleNamespace

import numpy as np

import config as C

BUY, SELL = 0, 1
SL, TP = "SL", "TP"
TF_SECS = {"M1": 60, "M5": 300, "M15": 900, "M30": 1800, "H1": 3600, "H4": 14400, "D1": 86400}
COMMENT_PREFIX = "Libre "


def METHOD(method, no):
    """MQL: #define METHOD(method, no) ((method & (1 << no)) == 1 << no)"""
    return (int(method) & (1 << no)) == (1 << no)


def order_direction(cmd, mode):
    """Order::OrderDirection: +1 when the level is above the price (BUY TP / SELL SL), else -1."""
    if cmd == BUY:
        return 1 if mode == TP else -1
    return -1 if mode == TP else 1


# ============================== indicators (MT5 built-in maths) ==============================
def applied_price(o, h, l, c, ap):
    return {
        "CLOSE": c, "OPEN": o, "HIGH": h, "LOW": l,
        "MEDIAN": (h + l) / 2, "TYPICAL": (h + l + c) / 3, "WEIGHTED": (h + l + 2 * c) / 4,
    }[ap]


def ma_series(x, period, method):
    """MT5 iMA. Returns an array aligned with x (NaN until the indicator has enough bars)."""
    n, out = len(x), np.full(len(x), np.nan)
    if n < period:
        return out
    if method == "SMA":
        cs = np.cumsum(np.insert(x, 0, 0.0))
        out[period - 1:] = (cs[period:] - cs[:-period]) / period
    elif method == "LWMA":
        w = np.arange(1, period + 1, dtype=float)
        for i in range(period - 1, n):
            out[i] = np.dot(x[i - period + 1:i + 1], w) / w.sum()
    elif method in ("EMA", "SMMA"):
        a = 2.0 / (period + 1) if method == "EMA" else 1.0 / period
        out[period - 1] = x[:period].mean()       # MT5 seeds both with an SMA of the first `period` values
        for i in range(period, n):
            out[i] = a * x[i] + (1 - a) * out[i - 1]
    else:
        raise ValueError(f"Unknown MA method {method}")
    return out


def atr_closed(h, l, c, n=14):
    """Wilder ATR(n) of the closed bars (the last row is the bar still forming, so it is left out). 0 if too few."""
    h, l, c = h[:-1], l[:-1], c[:-1]
    if len(c) <= n:
        return 0.0
    tr = np.maximum(h[1:] - l[1:], np.maximum(np.abs(h[1:] - c[:-1]), np.abs(l[1:] - c[:-1])))
    a = tr[:n].mean()
    for x in tr[n:]:
        a += (x - a) / n
    return float(a)


class Series:
    """Indicator values addressed like MQL: s[0] = forming bar, s[1] = previous bar, ..."""

    def __init__(self, values):
        self.v = values

    def __getitem__(self, shift):
        i = len(self.v) - 1 - shift
        if i < 0:
            return float("nan")
        return float(self.v[i])

    def valid(self, shift):
        return not math.isnan(self[shift])

    def is_increasing(self, rows=1, shift=0):
        """IndicatorBase::IsIncreasing"""
        for i in range(shift + rows - 1, shift - 1, -1):
            if not (self.valid(i) and self.valid(i + 1) and self[i] > self[i + 1]):
                return False
        return True

    def is_decreasing(self, rows=1, shift=0):
        for i in range(shift + rows - 1, shift - 1, -1):
            if not (self.valid(i) and self.valid(i + 1) and self[i] < self[i + 1]):
                return False
        return True


# ============================== strategies ==============================
class StgMA:
    """EA31337-strategies MA/Stg_MA.mqh with its default inputs (MA_Type = MA)."""
    NAME = "MA"
    P = dict(
        SignalOpenMethod=1, SignalOpenLevel=0.2, SignalOpenFilterMethod=32, SignalOpenFilterTime=3,
        SignalOpenBoostMethod=0, SignalCloseMethod=1, SignalCloseFilter=0, SignalCloseLevel=0.0,
        PriceStopMethod=1, PriceStopLevel=2.0, TickFilterMethod=32, MaxSpread=4.0, Shift=0,
        OrderCloseLoss=80, OrderCloseProfit=80, OrderCloseTime=-30,
        # MA indicator inputs
        MA_Type="MA", MA_Period=26, MA_MA_Shift=0, MA_Method="LWMA", MA_Applied_Price="WEIGHTED",
    )

    def __init__(self, tf):
        self.tf = tf
        if self.P["MA_Type"] != "MA":
            raise NotImplementedError("Only MA_Type = MA (the Libre default) is ported so far.")
        self.ind = None

    def update(self, rates):
        o, h, l, c = (rates[k].astype(float) for k in ("open", "high", "low", "close"))
        price = applied_price(o, h, l, c, self.P["MA_Applied_Price"])
        vals = ma_series(price, self.P["MA_Period"], self.P["MA_Method"])
        if self.P["MA_MA_Shift"]:
            vals = np.concatenate([np.full(self.P["MA_MA_Shift"], np.nan), vals[:-self.P["MA_MA_Shift"]]])
        self.ind = Series(vals)
        self.open = Series(o)
        self._h, self._l, self._c = h, l, c
        self.atr = atr_closed(h, l, c)                # for the profit/loss exits (LIBRE_CLOSE_ATR_MULT)

    def signal_open(self, cmd, method, level, shift, pip_size):
        ind, op = self.ind, self.open
        level_pips = float(np.float32(level * pip_size))      # MQL: (float)(_level * _chart.GetPipSize())
        if cmd == BUY:
            r = ind[shift] >= op[shift] + level_pips
            r = r and (ind[shift + 1] < op[shift + 1] or ind[shift + 2] < op[shift + 2])
            r = r and ind.is_increasing(1, shift)
            if r and method != 0:
                if METHOD(method, 0):
                    r = r and ind.is_increasing(1, shift + 1)
                if METHOD(method, 1):
                    r = r and ind.is_increasing(4, shift + 3)
                if METHOD(method, 2):
                    r = r and max(ind[shift], ind[shift + 1], ind[shift + 2], ind[shift + 3]) == ind[shift]
        else:
            r = ind[shift] <= op[shift] - level_pips
            r = r and (ind[shift + 1] > op[shift + 1] or ind[shift + 2] > op[shift + 2])
            r = r and ind.is_decreasing(1, shift)
            if r and method != 0:
                if METHOD(method, 0):
                    r = r and ind.is_decreasing(1, shift + 1)
                if METHOD(method, 1):
                    r = r and ind.is_decreasing(4, shift + 3)
                if METHOD(method, 2):
                    r = r and min(ind[shift], ind[shift + 1], ind[shift + 2], ind[shift + 3]) == ind[shift]
        return bool(r)

    def summary(self):
        return f"MA {self.ind[0]:.2f} (prev {self.ind[1]:.2f}), bar open {self.open[0]:.2f}"


STRATEGIES = {"MA": StgMA}


# ============================== framework helpers ==============================
# Forex session hours in GMT (MarketTimeForex)
SESSIONS = [  # (bit, open, close)
    (1 << 3, 8, 17),    # London
    (1 << 1, 7, 16),    # Frankfurt
    (1 << 4, 13, 22),   # New York
    (1 << 0, 14, 23),   # Chicago
    (1 << 6, 0, 9),     # Tokyo
    (1 << 2, 1, 10),    # Hong Kong
    (1 << 5, 22, 7),    # Sydney
    (1 << 7, 22, 6),    # Wellington
]


def check_hours(method, hour_gmt):
    """Strategy::SignalOpenFilterTime -> MarketTimeForex::CheckHours."""
    if method == 0:
        return True
    if method < 0:
        raise NotImplementedError("Negative time filter methods are not ported.")
    hopen, hclose = 24, 0
    for bit, o, c in SESSIONS:
        if method & bit:
            hopen, hclose = min(hopen, o), max(hclose, c)
    return (hopen <= hour_gmt <= hclose) if hopen < hclose else (hour_gmt >= hopen or hour_gmt <= hclose)


def open_filter_ok(method):
    """Strategy::SignalOpenFilterMethod.

    LIBRE QUIRK: the trade checks (bits 1, 8, 32) run against the strategy's own Trade object, which never
    receives any orders (Libre sends orders through the EA's Trade object). So they always pass."""
    if method == 0:
        return True
    unsupported = int(method) & ~(1 | 8 | 32)
    if unsupported:
        raise NotImplementedError(f"Open filter method bits {unsupported} are not ported yet.")
    return True


def close_filter_ok(method):
    if method == 0:
        return True
    raise NotImplementedError("Close filter methods other than 0 are not ported yet.")


# ============================== engine ==============================
class LibreEngine:
    def __init__(self, mt5, event, close_position, block_reason, risk_lots, plan_trade):
        """block_reason() -> str or None, risk_lots(side, entry, sl) -> (lots, risk_money) and
        plan_trade(side, closed_rates) -> trade dict (raises RuntimeError to skip) are the bot's classic rules,
        shared with the classic strategy."""
        self.mt5, self.event, self.close_position = mt5, event, close_position
        self.block_reason, self.risk_lots, self.plan_trade = block_reason, risk_lots, plan_trade
        self.native = bool(getattr(C, "LIBRE_NATIVE_STOPS", False))
        name = getattr(C, "LIBRE_STRATEGY", "MA")
        self.tfs = list(getattr(C, "LIBRE_TIMEFRAMES", ("H1", "H4")))
        self.strats = {tf: STRATEGIES[name](tf) for tf in self.tfs}
        self.last_tick = {tf: 0 for tf in self.tfs}     # TickFilter method 32 state
        self.orders = {}                                # ticket -> {"last_update": server time}
        self.last_minute = None

    # ---- market data ----
    def info(self):
        i = self.mt5.symbol_info(C.SYMBOL)
        t = self.mt5.symbol_info_tick(C.SYMBOL)
        return i, t

    def pip_size(self, i):
        return i.point * (1 if i.digits % 2 == 0 else 10)

    def trade_dist(self, i):
        return max(i.trade_stops_level, i.trade_freeze_level) * i.point

    def to_pips(self, value, i):
        return value * 10 ** (2 if i.digits < 4 else 4)

    def libre_positions(self, tf=None):
        out = []
        for p in self.mt5.positions_get(symbol=C.SYMBOL) or []:
            if p.magic != C.MAGIC or not str(getattr(p, "comment", "")).startswith(COMMENT_PREFIX):
                continue
            if tf is None or p.comment.split()[-1] == tf:
                out.append(p)
        return out

    # ---- main entry: call on every loop iteration ----
    def tick(self, can_open):
        i, t = self.info()
        if i is None or t is None:
            return
        now = int(t.time)                    # broker server time, like MQL TimeCurrent()
        for tf in self.tfs:
            rates = self.mt5.copy_rates_from_pos(C.SYMBOL, self.mt5.TF_BY_NAME[tf], 0, 300)
            if rates is None or len(rates) < 60:
                continue
            bar_time = int(rates[-1]["time"])
            if not self.last_tick[tf] < bar_time:     # TickFilter 32: only the first tick of a new bar
                continue
            self.last_tick[tf] = max(now, bar_time)
            late = now - bar_time
            if late > getattr(C, "LIBRE_MAX_SIGNAL_DELAY_SEC", 60):
                # The bot did not see this bar open (it just started, was turned on, or reconnected). The forming
                # bar's MA and price have moved since, so judging it now would be a mid-bar signal and a late entry.
                s = self.strats[tf]
                s.update(rates)                       # open trades still need the indicator for SL/TP
                self.event("info", f"Libre {s.NAME} {tf}: bar opened {late // 60} min ago, before the bot was "
                                   f"watching. No signal check until the next bar.")
                continue
            self.process_strategy(tf, rates, i, t, can_open)
        minute = now // 60
        new_minute = minute != self.last_minute
        self.last_minute = minute
        unseen = any(p.ticket not in self.orders for p in self.libre_positions())
        if new_minute or unseen:
            self.process_trades(now)

    def process_strategy(self, tf, rates, i, t, can_open):
        s = self.strats[tf]
        P = s.P
        s.update(rates)
        pip, shift = self.pip_size(i), P["Shift"]
        hour = datetime.now(timezone.utc).hour        # TimeGMT()
        time_ok = check_hours(P["SignalOpenFilterTime"], hour)
        open_buy = s.signal_open(BUY, P["SignalOpenMethod"], P["SignalOpenLevel"], shift, pip) \
            and open_filter_ok(P["SignalOpenFilterMethod"]) and time_ok
        open_sell = s.signal_open(SELL, P["SignalOpenMethod"], P["SignalOpenLevel"], shift, pip) \
            and open_filter_ok(P["SignalOpenFilterMethod"]) and time_ok
        # Strategy::SignalClose(cmd) = SignalOpen(opposite cmd) with the close method/level.
        close_buy = s.signal_open(SELL, P["SignalCloseMethod"], P["SignalCloseLevel"], shift, pip) \
            and close_filter_ok(P["SignalCloseFilter"])
        close_sell = s.signal_open(BUY, P["SignalCloseMethod"], P["SignalCloseLevel"], shift, pip) \
            and close_filter_ok(P["SignalCloseFilter"])
        sig_open = int(open_buy) - int(open_sell)
        sig_close = int(close_buy) - int(close_sell)
        label = f"Libre {s.NAME} {tf}"
        if sig_open == 0 and sig_close == 0:
            self.event("info", f"{label}: no signal - {s.summary()}" + ("" if time_ok else ", outside 07-23 UTC"))
            return
        if sig_close == sig_open:
            return                                   # EA::ProcessTick only queues signals where they differ
        mine = self.libre_positions(tf)
        if self.native and mine and sig_close != 0:   # otherwise trades only end at their SL or TP
            closing_buys = sig_close > 0
            ptype = self.mt5.POSITION_TYPE_BUY if closing_buys else 1
            for p in mine:
                if p.type == ptype:
                    self.close_trade(p, label, f"{'BUY' if closing_buys else 'SELL'} close signal")
        if sig_open != 0:
            side = "BUY" if sig_open > 0 else "SELL"
            br = self.block_reason()                  # classic risk rules, same as the classic strategy
            if br:
                self.event("info", f"{label}: {side} signal skipped: {br} - {s.summary()}")
                return
            if self.native:
                if not can_open:
                    self.event("info", f"{label}: {side} signal (not placed: recommend mode) - {s.summary()}")
                    return
                self.open_order(side, label, i, t, s)
                return
            try:
                trade = self.plan_trade(side, rates[:-1])     # closed candles of this timeframe
            except Exception as e:
                self.event("info", f"{label}: {side} signal skipped: {e} - {s.summary()}")
                return
            if not can_open:
                self.event("info", f"{label}: {side} signal (not placed: recommend mode) - would be {trade['lots']} "
                                   f"lots @ {trade['entry']} (SL {trade['sl']}, TP {trade['tp']}) - {s.summary()}")
                return
            self.send_order(side, label, trade["lots"], trade["entry"], trade["sl"], trade["tp"], s,
                            trade["risk_money"])

    def send_order(self, side, label, lots, entry, sl, tp, s, risk_money=None):
        buy = side == "BUY"
        req = {
            "action": self.mt5.TRADE_ACTION_DEAL, "symbol": C.SYMBOL, "volume": lots,
            "type": self.mt5.ORDER_TYPE_BUY if buy else self.mt5.ORDER_TYPE_SELL,
            "price": entry, "sl": sl, "tp": tp, "deviation": C.DEVIATION_POINTS,
            "magic": C.MAGIC, "comment": label, "type_time": self.mt5.ORDER_TIME_GTC,
            "type_filling": self.mt5.ORDER_FILLING_RETURN,
        }
        res = self.mt5.order_send(req)
        if res is None or res.retcode != self.mt5.TRADE_RETCODE_DONE:
            self.event("error", f"{label}: {side} failed: {getattr(res, 'comment', '')}")
            return
        risk = f", risk {risk_money:.2f}" if risk_money is not None else ""
        self.event("info", f"{label}: placed {side} {lots} lots @ {entry} (SL {sl}, TP {tp}{risk}) - {s.summary()}")
        self.mt5.wait_for_snapshot()                  # so the next timeframe's open-trade check sees this trade

    def open_order(self, side, label, i, t, s):
        """LIBRE_NATIVE_STOPS only. Market order sized by the classic risk rules. The stop is Libre's own indicator
        stop, so the lot size risks RISK_PER_TRADE_PCT of the balance there; then SL/TP are worked out exactly as
        Libre sets them just after entry (for a trade of that size) and sent with the order, so the trade is never
        unprotected."""
        buy = side == "BUY"
        cmd = BUY if buy else SELL
        P = s.P
        entry = t.ask if buy else t.bid
        sl_raw = self.normalize_sltp(self.price_stop(cmd, SL, P["PriceStopMethod"], P["PriceStopLevel"], s, i, t),
                                     cmd, SL, i, t)
        if sl_raw <= 0:
            self.event("warn", f"{label}: {side} signal skipped: no stop loss to size the trade from")
            return
        try:
            lots = self.risk_lots(side, entry, sl_raw)[0]
        except Exception as e:
            self.event("warn", f"{label}: {side} signal skipped: {e}")
            return
        acc = self.mt5.account_info()
        risk = getattr(C, "LIBRE_RISK_MARGIN_MAX", 1.0)
        new = SimpleNamespace(sl=0.0, tp=0.0, price_open=entry, volume=lots)
        sl, sl_ok = self.new_stop(new, cmd, SL, P["PriceStopMethod"], P["PriceStopLevel"], s, i, t, acc, risk)
        tp = self.new_stop(new, cmd, TP, P["PriceStopMethod"], P["PriceStopLevel"], s, i, t, acc, risk)[0]
        if not sl_ok:
            self.event("warn", f"{label}: {side} signal skipped: stop loss {sl_raw} is not valid at {entry}")
            return
        self.send_order(side, label, lots, entry, sl, tp, s)

    # ---- EA::ProcessTrades ----
    def process_trades(self, now):
        if not self.native:
            return            # SL and TP went on with the order; the trade ends at one of them, nothing to manage
        i, t = self.info()
        acc = self.mt5.account_info()
        live = set()
        for p in self.libre_positions():
            live.add(p.ticket)
            tf = p.comment.split()[-1]
            s = self.strats.get(tf)
            if s is None or s.ind is None:
                continue
            P, tf_secs = s.P, TF_SECS[tf]
            # SL/TP already on the trade (sent with the order) count as Libre's update right after entry.
            meta = self.orders.setdefault(p.ticket, {"last_update": p.time if (p.sl or p.tp) else 0})
            if meta["last_update"] + tf_secs > now:          # Order::ShouldUpdate
                continue
            cmd = BUY if p.type == self.mt5.POSITION_TYPE_BUY else SELL
            label = f"Libre {s.NAME} {tf}"
            why = self.close_condition(p, cmd, P, tf_secs, now, i, s)
            if why:
                self.close_trade(p, label, why)
                continue
            risk = getattr(C, "LIBRE_RISK_MARGIN_MAX", 1.0)
            sl_new, sl_ok = self.new_stop(p, cmd, SL, P["PriceStopMethod"], P["PriceStopLevel"], s, i, t, acc, risk)
            tp_new, tp_ok = self.new_stop(p, cmd, TP, P["PriceStopMethod"], P["PriceStopLevel"], s, i, t, acc, risk)
            if sl_ok or tp_ok:
                res = self.mt5.position_modify(p.ticket, sl_new, tp_new)
                if res.retcode == self.mt5.TRADE_RETCODE_DONE:
                    meta["last_update"] = now
                    self.event("info", f"{label}: #{p.ticket} SL {sl_new} TP {tp_new}")
                else:
                    self.event("warn", f"{label}: could not set SL/TP on #{p.ticket}: {res.comment}")
        for k in list(self.orders):
            if k not in live:
                self.orders.pop(k)

    def close_trade(self, p, label, why):
        """Close one Libre trade, then wait for the EA's next snapshot. Until it arrives the closed trade is still
        listed, so the next tick would try to close it again (and the open-trade count would be one too high)."""
        try:
            self.close_position(p)
        except Exception as e:
            self.event("error", f"{label}: close #{p.ticket} failed: {e}")
            return
        self.orders.pop(p.ticket, None)
        self.event("info", f"{label}: closed #{p.ticket} ({why})")
        self.mt5.wait_for_snapshot()

    def close_condition(self, p, cmd, P, tf_secs, now, i, s):
        """Strategy::OnOrderOpen close conditions, checked by Order::ProcessConditions (any one closes)."""
        oct_ = P["OrderCloseTime"]
        if oct_ != 0:
            limit = oct_ * 60 if oct_ > 0 else int(round(-oct_ * tf_secs))
            if now - p.time > limit:
                return f"open longer than {abs(oct_)} {'minutes' if oct_ > 0 else 'bars'}"
        move = (p.price_current - p.price_open) * (1 if cmd == BUY else -1)
        mult = getattr(C, "LIBRE_CLOSE_ATR_MULT", None)
        if mult and s.atr > 0:
            # Changed from the original: its 80-point limits are 8 pips on 5-digit forex (about one H1 ATR there)
            # but only $0.80 on gold, so both limits are mult x ATR(14) of the trade's timeframe instead.
            dist, d = mult * s.atr, i.digits
            if P["OrderCloseLoss"] and move < -dist:
                return f"loss {-move:.{d}f} > {mult:g} ATR ({dist:.{d}f})"
            if P["OrderCloseProfit"] and move > dist:
                return f"profit {move:.{d}f} > {mult:g} ATR ({dist:.{d}f})"
            return None
        # ORDER_PROP_PROFIT_PIPS = (price_current - price_open) * direction * 10^digits, cast to long
        pts = int(move * 10 ** i.digits)
        if P["OrderCloseLoss"] and pts < -P["OrderCloseLoss"]:
            return f"loss {-pts} pts > {P['OrderCloseLoss']}"
        if P["OrderCloseProfit"] and pts > P["OrderCloseProfit"]:
            return f"profit {pts} pts > {P['OrderCloseProfit']}"
        return None

    def new_stop(self, p, cmd, mode, method, level, s, i, t, acc, risk):
        """One side (SL or TP) of EA::ProcessTrades. Returns (value_to_send, is_new_value_valid)."""
        prev = p.sl if mode == SL else p.tp
        value = self.price_stop(cmd, mode, method, level, s, i, t)
        vmax = self.max_sltp(p, cmd, mode, risk, i, t, acc)
        value = self.safer(value, vmax, cmd, mode, i, t)
        value = round(value, i.digits) if value > 0 else 0.0
        ok = self.is_valid_stop(value, cmd, mode, prev, method > 0, i, t)
        return (value if ok else prev), ok

    def price_stop(self, cmd, mode, method, level, s, i, t):
        """Strategy::PriceStop + StrategyPriceStop::GetValue (indicator branch)."""
        if method == 0:
            return 0.0
        dist = self.trade_dist(i)
        d = order_direction(cmd, mode)
        ishift = 12
        vals = [s.ind[k] for k in range(ishift, ishift + 4)]           # BarOHLC from 4 indicator values
        value = max(vals) if d > 0 else min(vals)
        x = abs(value - t.bid)                                         # _chart.GetCloseOffer(0) = Bid
        value = value + (x + abs(x) * level if x != 0 else 0.0) * d    # Math::ChangeByPct
        result, trail = value, dist
        rates = self.last_rates(s)
        o0, h0, l0, c0 = rates[0]
        o1, h1, l1, c1 = rates[ishift]
        if method & (1 << 2):                                          # PRICE
            if method & (1 << 3):
                price = h1 if d > 0 else l1
            else:
                price = (h1 + l1 + 2 * c1) / 4
            result = max(price, result) if d > 0 else min(price, result)
        if method & (1 << 4):                                          # PRICE_PP
            pr = [c0, h0 if d > 0 else l0, h1 if d > 0 else l1, o1]
            hi, lo, cl = max(pr), min(pr), pr[0]
            pp = (hi + lo + cl) / 3
            result = max(2 * pp - lo, result) if d > 0 else min(2 * pp - hi, result)
        if method & (1 << 5):                                          # ADD_PRICE_DIFF
            trail += abs((h0 + l0 + c0) / 3 - (h1 + l1 + c1) / 3)
        if method & (1 << 6):                                          # ADD_RANGE
            trail += h1 - l1
        return (result + trail if d > 0 else result - trail) if result > 0 else 0.0

    def last_rates(self, s):
        o, h, l, c = s.open.v, s._h, s._l, s._c
        n = len(o)
        return [(o[n - 1 - k], h[n - 1 - k], l[n - 1 - k], c[n - 1 - k]) for k in range(0, 13)]

    def max_sltp(self, p, cmd, mode, risk, i, t, acc):
        """Trade::GetMaxSLTP.
        LIBRE QUIRK: ORDER_TYPE_BUY == 0 == NULL, so for buys it takes the order's open price and free margin;
        for sells the current bid and the balance."""
        if cmd == BUY:
            price, money = p.price_open, acc.margin_free / 100 * risk
        else:
            price, money = t.bid, acc.balance / 100 * risk
        tick_value = i.trade_tick_value if i.trade_tick_value > 0 else 1
        margin = money / tick_value * i.point / p.volume if money > 0 and p.volume > 0 else 0.0
        return price + self.trade_dist(i) + margin * order_direction(cmd, mode)

    def normalize_sltp(self, v, cmd, mode, i, t):
        if v == 0:
            return v
        dist = self.trade_dist(i)
        if cmd == BUY:
            return min(v, t.bid - dist) if mode == SL else max(v, t.bid + dist)
        return max(v, t.ask + dist) if mode == SL else min(v, t.ask - dist)

    def safer(self, v1, v2, cmd, mode, i, t):
        """Trade::GetSaferSLTP"""
        if v1 <= 0 or v2 <= 0:
            return self.normalize_sltp(max(v1, v2), cmd, mode, i, t)
        if cmd == BUY:
            v = max(v1, v2) if mode == SL else min(v1, v2)
        else:
            v = min(v1, v2) if mode == SL else max(v1, v2)
        return self.normalize_sltp(v, cmd, mode, i, t)

    def is_valid_stop(self, v, cmd, mode, prev, locked, i, t):
        """Trade::IsValidOrderSL / IsValidOrderTP.
        LIBRE QUIRK: with a 'locked' stop (price stop method > 0) and an existing value, the check requires the
        order to be both a BUY and a SELL, so an SL/TP is only ever set once and never moved."""
        valid = v >= 0 and v != prev
        if v == 0 and v == prev:
            return valid
        min_pips = self.trade_dist(i) / i.point / (10 ** (i.digits - (2 if i.digits < 4 else 4)))
        price = t.ask if cmd == BUY else t.bid
        above = (mode == TP) == (cmd == BUY)          # BUY TP / SELL SL sit above the price
        if above:
            valid = valid and v > price and self.to_pips(abs(v - price), i) > min_pips
        else:
            valid = valid and v < price and self.to_pips(abs(price - v), i) > min_pips
        if valid and prev > 0:
            valid = self.to_pips(abs(v - prev), i) > min_pips
        if valid and prev > 0 and locked:
            valid = False
        return valid
