"""Deterministic OHLCV fixtures used by the ARAC-01 regression suite.

Every builder is hand-calibrated so the target detector emits a signal at a
known index with a known confidence. Negative variants (truncated lengths)
prove the structural minimums documented in
docs/ARAC01_BACKEND_STABILIZATION.md.
"""
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd

BASE = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)


def df_from(closes, highs, lows, volumes, base=BASE):
    n = len(closes)
    return pd.DataFrame({
        "timestamp": pd.date_range(base, periods=n, freq="1h"),
        "open": np.asarray(closes, dtype=float),
        "high": np.asarray(highs, dtype=float),
        "low": np.asarray(lows, dtype=float),
        "close": np.asarray(closes, dtype=float),
        "volume": np.asarray(volumes, dtype=float),
    })


def build_triangle(base=None):
    """Symmetrical triangle with confirmed upward breakout.

    Fires at index 44 of 48 (lag 3) with confidence 0.80 (volume-confirmed
    breakout). Below 44 candles the detector cannot compare the consolidation
    against the previous range (i >= 40 required) and emits nothing.
    """
    n = 48
    anchors = [(0, 66000), (4, 66900), (9, 65300), (14, 66800), (19, 65400), (23, 66650)]
    closes = np.concatenate([np.interp(np.arange(24), [a[0] for a in anchors], [a[1] for a in anchors]),
                             np.zeros(24)])
    for k in range(20):  # converging oscillation: amplitude 200 -> 45
        amp = 200 * (1 - k / 19.0) + 45
        closes[24 + k] = 66000 + (amp if k % 2 == 0 else -amp)
    closes[44] = 66060
    closes[45] = 66660  # breakout candle (i+1 for the detection at i=44)
    closes[46] = 66740
    closes[47] = 66800
    highs = closes + 60
    lows = closes - 60
    volumes = np.concatenate([np.full(24, 100.0), np.full(20, 70.0), np.full(1, 70.0), np.full(3, 160.0)])
    return df_from(closes, highs, lows, volumes, base=base or BASE)


def build_double_bottom(base=None):
    """Double bottom with bullish RSI divergence and rising volume.

    Fires at indices 39..42 of 48 (freshest lag 5) with confidence 0.95.
    Below 31 candles the detector loop cannot run (range(25, len-5) empty).
    """
    n = 48
    anchors = [
        (0, 63500), (5, 63000), (10, 62600), (15, 61900), (18, 61200), (21, 61060),
        (25, 62500), (27, 62900), (30, 62400), (33, 61900), (37, 61100),
        (40, 61500), (43, 61800), (47, 62000),
    ]
    closes = np.interp(np.arange(n), [a[0] for a in anchors], [a[1] for a in anchors])
    highs = closes + 40
    lows = closes - 40
    lows[21] = 60950; lows[20] = 61100; lows[22] = 61050   # trough 1 (sharp decline -> low RSI)
    lows[37] = 61000; lows[36] = 61250; lows[38] = 61250   # trough 2 (0.08% from trough 1)
    highs[27] = 62950                                       # >= 2% rally measured on lows
    volumes = np.full(n, 100.0)
    volumes[19:23] = 90.0
    volumes[35:39] = 130.0  # vol2 > vol1 * 1.1
    return df_from(closes, highs, lows, volumes, base=base or BASE)


def build_flags(base=None):
    """Bullish flag: strong prior move + tight low-volume consolidation.

    Fires at indices 31..34 of 40 (freshest lag 5) with confidence 0.75.
    Below 36 candles the 30-candle prior-move lookback cannot fit.
    """
    n = 40
    anchors = [(0, 60000), (4, 60100), (10, 60600), (16, 61200), (19, 61400),
               (22, 61700), (25, 61350), (28, 61650), (31, 61450), (34, 61550),
               (36, 61650), (39, 61750)]
    closes = np.interp(np.arange(n), [a[0] for a in anchors], [a[1] for a in anchors])
    highs = closes + 45
    lows = closes - 45
    volumes = np.full(n, 100.0)
    volumes[19:29] = 90.0
    volumes[29:34] = 70.0
    return df_from(closes, highs, lows, volumes, base=base or BASE)


def build_head_shoulders(base=None):
    """Textbook head-and-shoulders: three peaks, two necklines.

    The detector runs from 51 candles (loop range(40, len-10)); this fixture
    (len 62) leaves the pattern fully inside the 40-candle segment of the
    freshest detectable index (i=51). NOTE: the validator currently emits zero
    signals for ANY input because _find_peaks sorts by value (descending) while
    _validate_head_shoulders unpacks chronologically; this fixture pins that
    known bug (see docs/ARAC01_BACKEND_STABILIZATION.md).
    """
    n = 62
    anchors = [
        (0, 42000), (6, 42100),
        (13, 42400), (16, 43000), (18, 42600),  # left shoulder (abs 16)
        (21, 41500),                             # neckline 1 (abs 21)
        (24, 42600), (26, 44100), (28, 42700),  # head (abs 26)
        (31, 41600),                             # neckline 2 (abs 31)
        (34, 42500), (36, 43100), (38, 42650),  # right shoulder (abs 36)
        (44, 42100), (50, 41800), (61, 41500),
    ]
    closes = np.interp(np.arange(n), [a[0] for a in anchors], [a[1] for a in anchors])
    highs = closes + 40
    lows = closes - 40
    highs[16] = 43020; highs[26] = 44120; highs[36] = 43110
    lows[21] = 41460; lows[31] = 41560
    return df_from(closes, highs, lows, np.full(n, 100.0))


def build_noise(length, seed=11, start=66000.0, step=60.0, base=None):
    """Mild random walk that triggers no pattern (used as window filler)."""
    rng = np.random.default_rng(seed)
    closes = start + np.cumsum(rng.normal(0, step, length))
    return df_from(closes, closes + 120, closes - 120, rng.uniform(50, 200, length), base=base or BASE)


# Freshest possible detection lags measured from the fixtures (newest candle
# minus detection index). Buy-capable max lag = 5 -> SIGNAL_FRESHNESS_CANDLES=6.
FRESHEST_LAGS = {
    "triangle_simetrico": 3,   # loop ends at len-4; breakout candle i+1
    "double_bottom": 5,        # loop ends at len-6
    "flag_pennant": 5,         # loop ends at len-6 ('continuation', not buy)
    "head_shoulders": 10,      # loop ends at len-11 ('sell', not buy)
}

# Structural minimum candles per component (docs/ARAC01_BACKEND_STABILIZATION.md)
MINIMUM_CANDLES = {
    "ml_features_last_row": 34,     # MACD(12,26,9) warm-up = 33
    "double_tops_bottoms": 31,      # loop range(25, len-5)
    "detect_flags_pennants": 36,    # prior-move 30 + loop range(15, len-5)
    "detect_triangles": 44,         # prev-range path needs i >= 40 + breakout i+1
    "detect_head_shoulders": 51,    # 40-window + loop range(40, len-10)
}
