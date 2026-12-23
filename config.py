"""
Settings for the XAUUSD MT5 bot. Edit this file and restart the bot.
(Risk settings can also be changed live from the dashboard's Settings panel.)
"""
import os

# ---------------- Dashboard ----------------
# The dashboard is served by the bot itself. Open http://localhost:8765 in your browser.
DASHBOARD_HOST = "127.0.0.1"     # "127.0.0.1" = only this computer. To reach it from your phone or another
                               # PC, use "0.0.0.0" AND set a password below (the bot refuses to start otherwise).
DASHBOARD_PORT = 8765
DASHBOARD_PASSWORD = os.getenv("DASHBOARD_PASSWORD", "")   # browser asks for it (username can be anything)

# ---------------- MetaTrader 5 bridge ----------------
# Run the MQL5 Expert Advisor in MT5 for Mac. Its inputs must match these values.
BRIDGE_TOKEN = "bda1e832f1874f8d90e60e148facdc9a92756d3a6eeb4f1b"
BRIDGE_PORT = 8766

SYMBOL = "XAUUSD"         # your broker may use "GOLD", "XAUUSD.m", "XAUUSDm", etc.
TIMEFRAME = "M15"         # M1, M5, M15, M30, H1, H4, D1
MAGIC = 560011            # tags this bot's trades so it never touches your manual ones

# Broker server time vs UTC, in hours (e.g. 2 or 3). None = auto-detect while the market is open.
BROKER_UTC_OFFSET_HOURS = None
HISTORY_DAYS = 30         # how far back the dashboard's stats and trade history go

# SAFETY: the bot refuses to trade on a REAL-money account unless this is True.
# Test on a demo account first.
ALLOW_LIVE = False



# ---------------- Which strategy engine runs ----------------
# "mtf"     = multi-timeframe levels (mtf.py, settings below): EMA bias on H4/H1, levels on H1 (previous day high/low
#             break & retest, H1 fair value gaps, H1 EMA pullbacks), entry once a M15/M5 candle confirms the retest.
#             SL beyond the retest, TP at RISK_REWARD x the SL, closed only at SL or TP. Uses M5 candles from the
#             MT5MacBridge EA (recompile + re-attach it; until then it confirms on M15 only).
# "classic" = this bot's own EMA/pullback/FVG strategy below, with the risk rules further down.
# "libre"   = Python port of EA31337-Libre (libre.py). Libre's signals pick the entries on its own timeframes. With
#             LIBRE_NATIVE_STOPS = False (default) the trade itself follows the same rules as classic: SL at
#             SL_ATR_MULT x ATR of the signal's timeframe, TP at RISK_REWARD x the SL, lots risking
#             RISK_PER_TRADE_PCT, closed only at SL or TP, and the signal must pass the classic trend filter, range
#             filter and room-to-TP check. All risk rules below apply too (MAX_OPEN_TRADES, MAX_DAILY_LOSS_PCT,
#             MAX_SPREAD_POINTS, MAX_LOT, DEVIATION_POINTS, trading hours).
#             Requires the updated MT5MacBridge EA (recompile it in MetaEditor and re-attach it).
STRATEGY = "mtf"

# ---- "mtf" strategy (mtf.py). ATR here = ATR(ATR_PERIOD) of H1 unless it says M15. ----
MTF_SETUPS = ("pdh_pdl", "fvg", "ema")  # pdh_pdl = previous day high/low break & retest, fvg = H1 fair value gap
                                        # retest, ema = H1 EMA pullback. Remove one to stop trading it.
MTF_CONFIRM_TFS = {                     # which candles may confirm a retest, per setup
    "pdh_pdl": ("M15", "M5"),
    "fvg": ("M15", "M5"),
    "ema": ("H1", "M15"),               # on M15/M5 alone the EMA pullback lost in testing; on H1/M15 it held up
}
MTF_M5_CONFIRM = "structure"  # M5 confirms by closing beyond every high (buys) / low (sells) since the retest began.
                              # "candle" = one rejection/engulfing M5 candle is enough (lost money in testing)
MTF_PD_BIAS = "h4"            # PDH/PDL trades: "h4" = not against the H4 EMA trend, "h1", "both" (both must agree),
                              # "none". The H1 close through the level is itself the signal.
MTF_BREAK_MIN_ATR = 0.1       # the H1 close must be at least this far beyond PDH/PDL to count as a break
MTF_LEVEL_TOL_ATR = 0.2       # a retest touches the level within this distance; closing further back through it
                              # means the level was not respected (setup dropped for the day)
MTF_DEPART_ATR = 0.5          # price must first move this far away from the level, so a retest is a real return
MTF_CONFIRM_WINDOW_BARS = {"M5": 12, "M15": 4, "H1": 3}   # the confirming candle must close within this many
                              # candles of the first touch of the level (counting the touching candle)
MTF_WICK_RATIO = 0.5          # M15/H1 rejection candle: wick on the level side at least half the candle's range
MTF_FVG_MIN_ATR = 0.25        # ignore H1 gaps smaller than this
MTF_FVG_LOOKBACK_H1 = 24      # only gaps from the last 24 H1 candles; only the first return into a gap counts
MTF_FVG_PER_SIDE = 2          # newest N unfilled gaps per direction
MTF_EMA_LOOKBACK_H1 = 6       # EMA pullback: look this many hours back for the move away and the touch
MTF_EMA_COOLDOWN_H = 4        # at most one EMA pullback trade per direction every 4 hours
MTF_SL_BUFFER_ATR = 0.25      # stop goes this many M15 ATRs beyond the retest's low (buys) / high (sells)
MTF_MIN_SL_ATR = 0.35         # ...but never closer than this to the entry
MTF_MAX_SL_ATR = 2.0          # skip the trade if the stop would be further than this (TP would be too far away).
                              # A wider stop means fewer lots: the risk stays RISK_PER_TRADE_PCT either way.
MTF_MIN_ROOM_R = 0            # >0: skip when PDH/PDL/today's high or low sits closer than this many R toward the TP.
                              # Off: in break & retests today's extreme is usually just ahead, and the check cut
                              # trades by two thirds with a worse result in testing.
MTF_SESSION_UTC = None        # e.g. (7, 21) = only enter 07:00-21:00 UTC. None = any time inside TRADE_HOURS_UTC.
MTF_MIN_SCORE = 0             # minimum confluence score (setup 1-3, +1 per agreeing H4/H1 bias, +1 per other level
                              # at the same price). 0 = take every confirmed setup.

# ---- "libre" strategy (libre.py) ----
LIBRE_STRATEGY = "MA"                 # Libre's default strategy (only MA is ported so far)
LIBRE_TIMEFRAMES = ("H1", "H4")       # Libre's default timeframes
LIBRE_NATIVE_STOPS = False            # True = Libre's own SL/TP and early exits (opposite signal, +/-
                                      # LIBRE_CLOSE_ATR_MULT ATR, 30 bars) and no classic filters. Its SL and TP come
                                      # from unrelated indicator levels, so the reward/risk is not fixed (0.1-1 seen).
LIBRE_MAX_SIGNAL_DELAY_SEC = 60       # a bar is only checked for a signal if the bot saw it open within this many
                                      # seconds; a bar already running at start-up/turn-on/reconnect is skipped
# Only used when LIBRE_NATIVE_STOPS = True:
LIBRE_RISK_MARGIN_MAX = 1.0           # Libre's EA_Risk_MarginMax (caps how far SL/TP can be, in % of account)
LIBRE_CLOSE_ATR_MULT = 1.0            # close a trade once it is this many ATR(14) of its timeframe in profit or in
                                      # loss. Libre's own 80 points (8 pips on 5-digit forex, about 1 H1 ATR there)
                                      # are only $0.80 on gold. None = the original 80 points.

# ---------------- Strategy (EMA crossover + RSI + trend filter, ATR stops) ----------------
EMA_FAST = 20
EMA_SLOW = 50
EMA_TREND = 200           # buys only above it, sells only below it
USE_TREND_FILTER = True
RSI_PERIOD = 14
RSI_BUY_MAX = 70          # don't buy when already overbought
RSI_SELL_MIN = 30         # don't sell when already oversold
ATR_PERIOD = 14
SL_ATR_MULT = 1.5         # stop loss distance = ATR * this (both engines)
RISK_REWARD = 2.0         # take profit distance = stop distance * this (both engines)

# More trades:
SIGNAL_LOOKBACK_BARS = 3      # accept an EMA cross from up to this many closed candles ago if the setup still holds
                              # (1 = old behaviour: only a cross on the very last candle counts)
USE_PULLBACK_ENTRIES = True   # also enter when price pulls back to the fast EMA inside an established trend
PULLBACK_RSI_MIN = 40         # pullback buys need RSI >= this (sells need RSI <= 100 - this)
PULLBACK_COOLDOWN_BARS = 8    # at most one pullback signal per direction every 8 candles (2h on M15)

# Fair Value Gap (FVG) retest: in a trend, price returns into a fresh 3-candle gap and closes back out of it.
USE_FVG_ENTRIES = True
FVG_MIN_ATR = 0.3             # ignore gaps smaller than 0.3 * ATR (noise)
FVG_LOOKBACK_BARS = 30        # only gaps formed in the last 30 candles (7.5h on M15)
FVG_SL_BUFFER_ATR = 0.2       # stop goes this far (in ATR) beyond the far edge of the gap
FVG_MIN_SL_ATR = 0.8          # ...but never closer than 0.8 * ATR from entry

# Range / consolidation filter: skip signals when the market is not trending.
# A signal is treated as "ranging" if EITHER check fails.
RANGE_FILTER = "block"        # "block" = skip ranging signals, "log" = trade anyway but log what would be skipped, "off"
ADX_PERIOD = 14
ADX_MIN = 20                  # ADX below this = weak/no trend
MIN_EMA_SEP_ATR = 0.4         # EMA20 and EMA50 must be at least 0.4 * ATR apart

# Room to reach TP (both engines): skip a trade when a recent high (buys) or low (sells) sits between the entry and
# MIN_ROOM_R x the stop distance. Price would have to break through it early on the way to TP, and such trades
# rarely got there on this account. A level further out than that, or price already beyond every recent level, is OK.
ROOM_LOOKBACK_BARS = 48       # candles of the signal's timeframe to look back (12h on M15, 2 days on H1, 8 on H4)
MIN_ROOM_R = 1.0              # 0 = off

# Turn the bot back on automatically after a restart/reboot if it was on before (needed for VPS hosting).
RESUME_ON_RESTART = True

# ---------------- Risk management ----------------
RISK_PER_TRADE_PCT = 1.0      # % of balance lost if the SL is hit (lots from the SL distance, rounded DOWN to the
                              # volume step, so never more). If the broker's minimum lot would lose more, the trade
                              # is skipped.
MAX_OPEN_TRADES = 1           # bot trades open at once
MAX_DAILY_LOSS_PCT = 3.0      # stop trading for the day (UTC) after losing this % of balance
MAX_SPREAD_POINTS = 60        # skip entries when spread is wider than this (points)
MAX_LOT = 5.0                 # hard cap on lot size
DEVIATION_POINTS = 30         # allowed slippage (points)

# Only trade inside these UTC hours (London + New York overlap is the most liquid for gold).
TRADE_HOURS_UTC = (0, 24)     # start hour inclusive, end hour exclusive. None = always (when market is open)

# ---------------- Recommendation mode ----------------
PROPOSAL_TTL_SEC = 300        # a recommendation expires if you don't answer in 5 minutes
MAX_DRIFT_ATR = 0.3           # if price moved more than 0.3 ATR since the signal, accepting is refused

# ---------------- Optional: Claude as a second opinion ----------------
# When enabled, every signal from the strategy is sent to Claude along with recent candles and
# indicators. Claude replies approve/reject and a short reason. It can only veto, never invent trades.
USE_CLAUDE_FILTER = False
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
CLAUDE_MODEL = "claude-sonnet-5-5"
CLAUDE_FAIL_OPEN = False      # if the Claude call fails: False = skip the trade, True = continue without it
