"""
Multi-timeframe level strategy (STRATEGY = "mtf" in config.py).

Every trade needs three things to line up:
  1. Bias (EMAs on H4 + H1)  H4 trend = EMA_FAST vs EMA_SLOW with price on the same side of EMA_SLOW;
                             H1 trend = EMA_FAST vs EMA_SLOW (and EMA_TREND for the EMA pullback).
  2. A level (H1)            previous day high/low (PDH/PDL), a fresh H1 fair value gap, or the H1 EMA zone.
  3. Confirmation            price comes back to the level, the level holds, and a candle on a lower timeframe
                             confirms it (MTF_CONFIRM_TFS: M15 or M5 for PDH/PDL and FVG, H1 or M15 for the EMA).

Setups
  PDH/PDL break & retest   An H1 candle CLOSES above PDH (below PDL). Price moves away from the level by
                           MTF_DEPART_ATR, comes back to it (within MTF_LEVEL_TOL_ATR), and the level holds: no
                           M15/M5 candle closes back through it and no H1 candle closes back below it (above it for
                           PDL). Then a M15 or M5 candle confirms -> BUY after a PDH break, SELL after a PDL break.
                           Not against the H4 bias (MTF_PD_BIAS). One trade per level per day.
  H1 FVG retest            A fresh H1 fair value gap in the H1 trend direction (H4 not against it). Price's first
                           return into the gap, the gap holds, a M15/M5 candle confirms.
  H1 EMA pullback          H1 EMAs stacked (fast > slow > trend for buys) and H4 agrees. Price pulls back into the
                           zone between the H1 fast and slow EMA, holds, and an H1 or M15 candle confirms.

Confirmation (judged on each candle as it closes; M5 closes trigger the scan)
  * the retest (first touch of the zone) began at most MTF_CONFIRM_WINDOW_BARS candles ago
  * no candle since then closed beyond the far side of the zone: the level was respected
  * the candle that just closed is in the trade direction and closes back beyond the level, and
      M15 / H1: it rejects the level with a long wick (at least MTF_WICK_RATIO of its range) or closes beyond the
                previous candle's high (buys) / low (sells)
      M5:       it closes beyond every high (buys) / low (sells) since the retest began (MTF_M5_CONFIRM =
                "structure"); a single M5 candle was too noisy in testing
  When several setups confirm at once, the one with the most confluence wins (setup, H4/H1 bias agreeing, other
  levels at the same price), then the higher timeframe.

The trade (bot.py, same rules as every engine): stop beyond the retest's extreme and the zone, plus
MTF_SL_BUFFER_ATR x M15 ATR, never closer than MTF_MIN_SL_ATR x H1 ATR; TP at RISK_REWARD x the stop; lots risking
RISK_PER_TRADE_PCT; closed only at SL or TP. Skipped when the stop would be wider than MTF_MAX_SL_ATR x H1 ATR, or
(MTF_MIN_ROOM_R > 0) when a key level (PDH, PDL, today's high/low) sits closer than that many R on the way to TP.

All prices and times are the broker's (MT5 server time). Candle arrays are numpy structured arrays with time, open,
high, low, close, oldest first, closed candles only.
"""
import numpy as np

import config as C

DAY = 86400
TF_MINUTES = {"M5": 5, "M15": 15, "H1": 60}
TF_RANK = {"M5": 1, "M15": 2, "H1": 3}
SETUP_GROUP = {"pdh": "pdh_pdl", "pdl": "pdh_pdl", "fvg": "fvg", "ema": "ema"}
DEFAULT_CONFIRM_TFS = {"pdh_pdl": ("M15", "M5"), "fvg": ("M15", "M5"), "ema": ("H1", "M15")}
DEFAULT_WINDOW_BARS = {"M5": 12, "M15": 4, "H1": 3}
SETUP_NAMES = {"pdh": "PDH break & retest", "pdl": "PDL break & retest",
               "fvg": "H1 FVG retest", "ema": "H1 EMA pullback"}
SETUP_SCORE = {"pdh": 3, "pdl": 3, "fvg": 2, "ema": 1}


def P(name, default):
    """A setting from config.py, or its default when it isn't there."""
    return getattr(C, name, default)


# ============================== indicators ==============================
def ema(x, n):
    """Same as bot.ema (seeded with the first value)."""
    a, out = 2.0 / (n + 1), np.empty(len(x))
    v = float(x[0])
    for i, xi in enumerate(np.asarray(x, dtype=float).tolist()):
        v = a * xi + (1 - a) * v
        out[i] = v
    return out


def atr(h, l, c, n=14):
    """Wilder ATR, same as bot.atr."""
    prev = np.concatenate(([c[0]], c[:-1]))
    tr = np.maximum(h - l, np.maximum(np.abs(h - prev), np.abs(l - prev)))
    out, v = np.empty(len(tr)), float(tr[0])
    for i, x in enumerate(tr.tolist()):
        v = (v * (n - 1) + x) / n
        out[i] = v
    return out


def last_atr(r, n=14, bars=150):
    """ATR of the last closed candle, from the last `bars` candles (enough for Wilder's average to settle)."""
    r = r[-bars:]
    return float(atr(r["high"].astype(float), r["low"].astype(float), r["close"].astype(float), n)[-1])


def hhmm(t):
    return f"{(int(t) % DAY) // 3600:02d}:{(int(t) % 3600) // 60:02d}"


# ============================== H1 / H4 context: bias + levels ==============================
def _params():
    names = ("EMA_FAST", "EMA_SLOW", "EMA_TREND", "ATR_PERIOD", "MTF_SETUPS", "MTF_LEVEL_TOL_ATR",
             "MTF_BREAK_MIN_ATR", "MTF_DEPART_ATR", "MTF_PD_BIAS", "MTF_FVG_MIN_ATR", "MTF_FVG_LOOKBACK_H1",
             "MTF_FVG_PER_SIDE", "MTF_EMA_LOOKBACK_H1")
    return tuple(str(getattr(C, k, None)) for k in names)


_cache = {"key": None, "val": None}


def last_context():
    """Bias and levels from the latest scan (h4_bias, h1_bias, pdh, pdl, ...), or None before the first scan."""
    return _cache["val"]


def context(h1, h4, today):
    """Bias, levels and zones from the closed H1/H4 candles. They only change when an H1 candle closes (or the day
    changes), so the result is cached."""
    key = (len(h1), int(h1["time"][-1]), float(h1["close"][-1]), len(h4), int(h4["time"][-1]), today, _params())
    if _cache["key"] != key:
        _cache["val"] = _build_context(h1, h4, today)
        _cache["key"] = key
    return _cache["val"]


def _build_context(h1, h4, today):
    h, l, c = (h1[k].astype(float) for k in ("high", "low", "close"))
    t = h1["time"].astype(np.int64)
    a1 = atr(h, l, c, C.ATR_PERIOD)
    f1, s1, t1 = ema(c, C.EMA_FAST), ema(c, C.EMA_SLOW), ema(c, C.EMA_TREND)
    c4 = h4["close"].astype(float)
    f4, s4 = ema(c4, C.EMA_FAST), ema(c4, C.EMA_SLOW)
    h4_bias = 1 if f4[-1] > s4[-1] and c4[-1] > s4[-1] else -1 if f4[-1] < s4[-1] and c4[-1] < s4[-1] else 0
    h1_bias = 1 if f1[-1] > s1[-1] else -1
    ctx = {"h1_atr": float(a1[-1]), "h1_bias": h1_bias, "h4_bias": h4_bias, "ema_fast": float(f1[-1]),
           "ema_slow": float(s1[-1]), "ema_trend": float(t1[-1]), "zones": [], "notes": [],
           "pdh": None, "pdl": None, "today_high": None, "today_low": None}
    setups = set(P("MTF_SETUPS", ("pdh_pdl", "fvg", "ema")))

    # ---- previous day high / low ----
    day = t // DAY
    prior = day[day < today]
    if len(prior):
        pm = day == prior.max()
        ctx["pdh"], ctx["pdl"] = float(h[pm].max()), float(l[pm].min())
    tm = day == today
    if tm.any():
        ctx["today_high"], ctx["today_low"] = float(h[tm].max()), float(l[tm].min())
    if "pdh_pdl" in setups and ctx["pdh"] is not None:
        _pd_zones(ctx, t, c, a1[-1], np.nonzero(tm)[0], today)
    if "fvg" in setups:
        _fvg_zones(ctx, t, h, l, c, a1)
    if "ema" in setups:
        _ema_zones(ctx, t, c, a1[-1], f1[-1], s1[-1], t1[-1])
    return ctx


def _pd_zones(ctx, t, c, a, today_idx, today):
    """PDH/PDL break & retest. The break = the first H1 candle of today that closes beyond the level by
    MTF_BREAK_MIN_ATR. It fails if a later H1 candle closes back beyond the zone's far side."""
    tol, brk_min, dep = (P(k, d) * a for k, d in (("MTF_LEVEL_TOL_ATR", 0.2), ("MTF_BREAK_MIN_ATR", 0.1),
                                                  ("MTF_DEPART_ATR", 0.5)))
    need = str(P("MTF_PD_BIAS", "h4")).lower()
    for kind, side, lvl in (("pdh", "BUY", ctx["pdh"]), ("pdl", "SELL", ctx["pdl"])):
        s, name = (1 if side == "BUY" else -1), kind.upper()
        brk = next((i for i in today_idx if s * (c[i] - lvl) > brk_min), None)
        if brk is None:
            ctx["notes"].append(f"{name} {lvl:.2f} not broken")
            continue
        if any(s * (c[i] - lvl) < -tol for i in today_idx if i > brk):
            ctx["notes"].append(f"{name} {lvl:.2f} broken {hhmm(t[brk])} but lost again")
            continue
        against = {"h4": ctx["h4_bias"] == -s, "h1": ctx["h1_bias"] == -s,
                   "both": ctx["h4_bias"] != s or ctx["h1_bias"] != s, "none": False}.get(need, False)
        if against:
            ctx["notes"].append(f"{name} {lvl:.2f} broken {hhmm(t[brk])}, but the EMA bias is against a {side}")
            continue
        ctx["notes"].append(f"{name} {lvl:.2f} broken {hhmm(t[brk])}: {side} on a retest")
        ctx["zones"].append({
            "kind": kind, "side": side, "level": lvl, "near": lvl + s * tol, "far": lvl - s * tol,
            "reclaim": lvl, "depart": lvl + s * dep, "armed": int(t[brk]) + 3600,
            "departed": bool(s * (c[brk] - lvl) >= dep), "rearm": True,
            "key": f"{kind}-{side}-{today}", "label": f"{name} {lvl:.2f}"})


def _fvg_zones(ctx, t, h, l, c, a1):
    """Fresh H1 fair value gaps in the H1 trend direction (H4 not against it): bullish when candle 1's high is
    below candle 3's low. A gap is dropped once an H1 candle closes beyond its far side."""
    n, look = len(c) - 1, int(P("MTF_FVG_LOOKBACK_H1", 24))
    min_gap, per_side = P("MTF_FVG_MIN_ATR", 0.25), int(P("MTF_FVG_PER_SIDE", 2))
    found = {"BUY": 0, "SELL": 0}
    for c3 in range(n, max(1, n - look), -1):
        c1 = c3 - 2
        for side, s in (("BUY", 1), ("SELL", -1)):
            if found[side] >= per_side or ctx["h1_bias"] != s or ctx["h4_bias"] == -s:
                continue
            bottom, top = (h[c1], l[c3]) if s > 0 else (h[c3], l[c1])
            if top - bottom < min_gap * a1[c3]:
                continue
            later = c[c3 + 1:]
            if (later < bottom).any() if s > 0 else (later > top).any():
                continue
            found[side] += 1
            near, far = (top, bottom) if s > 0 else (bottom, top)
            ctx["zones"].append({
                "kind": "fvg", "side": side, "level": (top + bottom) / 2, "near": near, "far": far,
                "reclaim": (top + bottom) / 2, "depart": near, "armed": int(t[c3]) + 3600, "departed": True,
                "rearm": False, "key": f"fvg-{side}-{int(t[c3])}",
                "label": f"H1 {'bullish' if s > 0 else 'bearish'} FVG {bottom:.2f}-{top:.2f}"})
    if sum(found.values()):
        ctx["notes"].append(f"{found['BUY']} bullish / {found['SELL']} bearish H1 FVG")


def _ema_zones(ctx, t, c, a, fast, slow, trend):
    """H1 EMA pullback: EMAs stacked, H4 agrees, price pulls back between the fast and slow EMA."""
    tol, dep = P("MTF_LEVEL_TOL_ATR", 0.2) * a * 0.5, P("MTF_DEPART_ATR", 0.5) * a
    for side, s in (("BUY", 1), ("SELL", -1)):
        if not (s * (fast - slow) > 0 and s * (slow - trend) > 0 and ctx["h4_bias"] == s):
            continue
        far = min(slow, fast - tol) if s > 0 else max(slow, fast + tol)
        ctx["notes"].append(f"H1 EMAs stacked {'up' if s > 0 else 'down'}: {side} on a pullback to "
                            f"EMA{C.EMA_FAST}-{C.EMA_SLOW}")
        ctx["zones"].append({
            "kind": "ema", "side": side, "level": fast, "near": fast + s * tol, "far": far, "reclaim": fast,
            "depart": fast + s * dep, "armed": int(t[-1]) + 3600 - int(P("MTF_EMA_LOOKBACK_H1", 6)) * 3600,
            "departed": False, "rearm": True, "key": f"ema-{side}-{{touch}}",
            "label": f"H1 EMA{C.EMA_FAST}/{C.EMA_SLOW} zone {min(fast, far):.2f}-{max(fast, far):.2f}"})


# ============================== M15 / M5 confirmation ==============================
def check_zone(z, r, tf):
    """Has the latest closed candle of `r` (M5, M15 or H1 candles, named by tf) confirmed a retest of zone `z`?
    Returns a dict (touch time, stop reference = the retest's extreme beyond the zone, pattern) or None.

    Walks the candles since the zone became valid: wait for price to move away (departure), then the first touch
    of the zone starts a retest; a close beyond the far side kills it (the level was not respected); if no
    confirmation comes within the window, or price moves away again, the zone needs a new retest (PDH/PDL and EMA)
    or is used up (FVG: first touch only). Sells are handled as buys on negated prices."""
    t = r["time"].astype(np.int64)
    if len(t) < 3 or z["armed"] < t[0]:
        return None                                   # history doesn't reach back to the zone's start
    s = 1.0 if z["side"] == "BUY" else -1.0
    o, c = s * r["open"].astype(float), s * r["close"].astype(float)
    h, l = (r["high"].astype(float), r["low"].astype(float)) if s > 0 else \
           (-r["low"].astype(float), -r["high"].astype(float))
    near, far, reclaim, depart = (s * z[k] for k in ("near", "far", "reclaim", "depart"))
    window = max(1, int(dict(DEFAULT_WINDOW_BARS, **P("MTF_CONFIRM_WINDOW_BARS", {}))[tf]))
    n = len(t) - 1
    start = int(np.searchsorted(t, z["armed"], side="left"))
    if start > n:
        return None
    state, touch = ("departed" if z["departed"] else "wait"), -1
    for i in range(start, n):
        if state == "wait":
            if h[i] >= depart:
                state = "departed"
        elif state == "departed":
            if l[i] <= near:
                state, touch = "touched", i
                if c[i] < far:
                    return None
        else:                                         # touched
            if c[i] < far:
                return None                           # closed through the level: not respected
            if i - touch >= window - 1 or h[i] >= depart:
                if not z["rearm"]:
                    return None
                state = "departed" if h[i] >= depart else "wait"
    if state == "departed" and l[n] <= near:
        state, touch = "touched", n
    if state != "touched" or n - touch >= window:
        return None
    if c[touch:n + 1].min() < far:
        return None
    rng = h[n] - l[n]
    if rng <= 0 or not (c[n] > o[n] and c[n] > reclaim):
        return None
    if tf == "M5" and str(P("MTF_M5_CONFIRM", "structure")).lower() == "structure":
        # M5 needs more than one candle: a close beyond every high (buys) / low (sells) since the retest began,
        # i.e. the pullback into the level has turned (a change of character on M5).
        if n - touch < 2 or c[n] <= h[touch:n].max():
            return None
        pattern = "M5 break of the retest's " + ("high" if s > 0 else "low")
    else:
        wick = (min(o[n], c[n]) - l[n]) >= P("MTF_WICK_RATIO", 0.5) * rng
        brk = c[n] > h[n - 1]
        if not (wick or brk):
            return None
        pattern = "rejection wick" if wick else ("close above the previous high" if s > 0
                                                 else "close below the previous low")
    ext = min(l[touch:n + 1].min(), far)
    return {"touch_time": int(t[touch]), "sl_ref": float(s * ext), "close": float(s * c[n]), "pattern": pattern}


# ============================== the scan ==============================
def confirm_tfs(kind):
    """The timeframes whose candles may confirm a retest for this setup (MTF_CONFIRM_TFS)."""
    v = P("MTF_CONFIRM_TFS", DEFAULT_CONFIRM_TFS)
    if isinstance(v, dict):
        v = v.get(SETUP_GROUP[kind], ())
    return [tf for tf in v if tf in TF_MINUTES]


def in_session(now, offset):
    """Is it inside MTF_SESSION_UTC (start hour inclusive, end hour exclusive, UTC)? None = always."""
    hours = P("MTF_SESSION_UTC", None)
    if not hours:
        return True
    h = ((int(now) - int(offset)) % DAY) // 3600
    a, b = hours
    return a <= h < b if a < b else (h >= a or h < b)


def analyze(m15, h1, h4, now, m5=None, skip_keys=(), offset=0):
    """Scan after a M5 candle has closed (a M15 candle when m5 is None: then nothing confirms on M5).
    m15/m5/h1/h4 = closed candles, now = broker server time, offset = broker time minus UTC in seconds,
    skip_keys = setups already acted on. Returns (signal or None, status line for the log)."""
    if len(h1) < C.EMA_TREND + 5 or len(h4) < C.EMA_SLOW + 5 or len(m15) < 50:
        return None, f"not enough candles yet (H1 {len(h1)}, H4 {len(h4)}, M15 {len(m15)})"
    today = int(now) // DAY
    ctx = context(h1, h4, today)
    bias = f"H4 {'up' if ctx['h4_bias'] > 0 else 'down' if ctx['h4_bias'] < 0 else 'mixed'}, " \
           f"H1 {'up' if ctx['h1_bias'] > 0 else 'down'}"
    status = f"{bias} | " + ("; ".join(ctx["notes"]) or "no level in play")
    if not ctx["zones"]:
        return None, status
    if not in_session(now, offset):
        a, b = P("MTF_SESSION_UTC", (0, 24))
        return None, status + f" | outside the {a:02d}:00-{b:02d}:00 UTC entry session"

    series = {"M15": m15, "M5": m5, "H1": h1}
    # A timeframe is only judged on the candle that has just closed (it ends when the trigger candle ends), so an
    # M15 or H1 candle is never acted on a second time 5 or 10 minutes later at a different price.
    trig = m5 if m5 is not None else m15
    end = int(trig["time"][-1]) + (300 if m5 is not None else 900)
    fresh = {tf: r is not None and int(r["time"][-1]) + TF_MINUTES[tf] * 60 == end for tf, r in series.items()}
    a15, a1 = last_atr(m15, C.ATR_PERIOD), ctx["h1_atr"]
    skip = set(skip_keys)
    cands = []
    for z in ctx["zones"]:
        if "{touch}" not in z["key"] and z["key"] in skip:
            continue
        for tf in confirm_tfs(z["kind"]):
            if not fresh.get(tf):
                continue
            r = series[tf]
            hit = check_zone(z, r, tf)
            if hit is None:
                continue
            key = z["key"].replace("{touch}", str(hit["touch_time"]))
            if key in skip or _ema_cooldown(key, skip, now):
                continue
            s = 1 if z["side"] == "BUY" else -1
            overlap = [o["label"] for o in ctx["zones"] if o is not z and o["side"] == z["side"]
                       and min(o["near"], o["far"]) <= max(z["near"], z["far"])
                       and max(o["near"], o["far"]) >= min(z["near"], z["far"])]
            score = SETUP_SCORE[z["kind"]] + (ctx["h4_bias"] == s) + (ctx["h1_bias"] == s) + len(overlap)
            cands.append((score, TF_RANK[tf], hit["touch_time"], z, hit, key, overlap, tf))
    if not cands:
        return None, status
    cands.sort(key=lambda x: x[:3], reverse=True)          # best score, then the higher timeframe, then newest
    score, _, _, z, hit, key, overlap, tf = cands[0]
    if score < int(P("MTF_MIN_SCORE", 0)):
        return None, status + f" | {SETUP_NAMES[z['kind']]} confirmed but scored {score} < {P('MTF_MIN_SCORE', 0)}"
    s = 1 if z["side"] == "BUY" else -1
    sl_level = hit["sl_ref"] - s * P("MTF_SL_BUFFER_ATR", 0.25) * a15
    # today's high/low so far: closed H1 candles + the M15 candles of the H1 candle still forming
    hi, lo = ctx["today_high"], ctx["today_low"]
    m = (m15["time"].astype(np.int64) // DAY) == today
    if m.any():
        hi = max(v for v in (hi, float(m15["high"][m].max())) if v is not None)
        lo = min(v for v in (lo, float(m15["low"][m].min())) if v is not None)
    levels = [v for v in (ctx["pdh"], ctx["pdl"], hi, lo) if v is not None]
    extras = [f"also {x}" for x in overlap]
    reason = (f"{SETUP_NAMES[z['kind']]}: {z['label']}, retest {hhmm(hit['touch_time'])} confirmed on {tf} "
              f"({hit['pattern']}); {bias}" + ("; " + ", ".join(extras) if extras else "") + f"; score {score}")
    return {
        "side": z["side"], "key": key, "setup": z["kind"], "tf": tf, "score": score, "reason": reason,
        "sl_level": float(sl_level), "min_sl": float(P("MTF_MIN_SL_ATR", 0.35) * a1),
        "max_sl": float(P("MTF_MAX_SL_ATR", 2.0) * a1), "levels": levels,
        "atr": a15, "h1_atr": a1, "close": hit["close"], "level": float(z["level"]),
        "ema_fast": ctx["ema_fast"], "ema_slow": ctx["ema_slow"], "ema_trend": ctx["ema_trend"],
        "ranging": None,
    }, status


def _ema_cooldown(key, skip, now):
    """At most one H1 EMA pullback trade per direction every MTF_EMA_COOLDOWN_H hours."""
    if not key.startswith("ema-"):
        return False
    prefix, gap = key.rsplit("-", 1)[0] + "-", int(P("MTF_EMA_COOLDOWN_H", 4)) * 3600
    for k in skip:
        if k.startswith(prefix):
            try:
                if int(now) - int(k.rsplit("-", 1)[1]) < gap:
                    return True
            except ValueError:
                pass
    return False


def room_check(side, entry, sl_dist, levels):
    """A reason string if a key level (PDH, PDL, today's high/low) sits beyond the entry, on the way to TP, closer
    than MTF_MIN_ROOM_R x the stop distance. Price would have to break it early to reach TP. Else None."""
    min_r = float(P("MTF_MIN_ROOM_R", 0) or 0)
    if min_r <= 0 or sl_dist <= 0:
        return None
    s = 1 if side == "BUY" else -1
    ahead = [v for v in levels if 0 < s * (v - entry) < min_r * sl_dist]
    if not ahead:
        return None
    v = min(ahead, key=lambda x: abs(x - entry))
    return f"key level {v:.2f} is only {abs(v - entry) / sl_dist:.1f}R from entry (need {min_r:g}R of room)"
