"""ARAC-01 regression: historical window policy (positive AND negative tests).

Mapping proven in docs/ARAC01_BACKEND_STABILIZATION.md:

  Component                     Hard minimum (1h candles)   Binding constraint
  ml FeatureEngineer last row   34                          MACD(12,26,9) warm-up 33
  double tops/bottoms           31                          loop range(25, len-5)
  flags/pennants                36                          prior move 30 + loop range(15, len-5)
  triangles                     44                          prev-range path needs i>=40 + breakout i+1
  head & shoulders              51                          40-window + loop range(40, len-10)

Policy: ANALYSIS_WINDOW_CANDLES = 72 (>= 51 with headroom, <= Binance 100-candle
fetch); SIGNAL_FRESHNESS_CANDLES = 6 (>= max buy-capable freshest lag 5).
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import talib  # noqa: E402

from config.settings import settings  # noqa: E402
from helpers import run_tests  # noqa: E402
from ml.feature_engineering import FeatureEngineer  # noqa: E402
from patterns import PatternRecognitionBot  # noqa: E402
from patterns.continuation_patterns import ContinuationPatterns  # noqa: E402
from patterns.reversal_patterns import ReversalPatterns  # noqa: E402
from pattern_fixtures import (  # noqa: E402
    FRESHEST_LAGS,
    MINIMUM_CANDLES,
    build_double_bottom,
    build_flags,
    build_head_shoulders,
    build_triangle,
    build_noise,
)


def _tail(df, n):
    return df.iloc[-n:].reset_index(drop=True)


# ------------------------------------------------------------------ triangles (min 44)

def test_triangle_fires_inside_policy_window():
    df = build_triangle()
    assert len(df) == 48 >= MINIMUM_CANDLES["detect_triangles"]
    signals = ContinuationPatterns(df).detect_triangles()
    fresh = [s for s in signals if s["signal"] == "buy" and s["confidence"] >= settings.MIN_CONFIDENCE]
    assert fresh, "triangle fixture must emit a volume-confirmed buy"
    freshest = max(s["index"] for s in fresh)
    lag = len(df) - 1 - freshest
    assert lag == FRESHEST_LAGS["triangle_simetrico"] == 3
    assert lag <= settings.SIGNAL_FRESHNESS_CANDLES


def test_triangle_below_minimum_emits_nothing():
    df = build_triangle()
    # 43 candles ending now: the i >= 40 prev-range path cannot be reached.
    assert ContinuationPatterns(_tail(df, 43)).detect_triangles() == []


def test_triangle_minimum_boundary_is_exactly_44():
    """Crisp boundary: with 44 candles ending now the detector reaches i=40 and
    emits the breakout signal (lag 3). Below that it is structurally silent."""
    df = build_triangle()
    truncated = _tail(df, 44)
    signals = ContinuationPatterns(truncated).detect_triangles()
    assert [s["index"] for s in signals] == [40]
    assert truncated.iloc[40]["timestamp"] == df.iloc[44]["timestamp"]  # same candle


# ------------------------------------------------------- double top/bottom (min 31)

def test_double_bottom_fires_fresh_with_rsi_divergence():
    df = build_double_bottom()
    signals = ReversalPatterns(df).detect_double_tops_bottoms()
    buys = [s for s in signals if s["pattern"] == "double_bottom"]
    assert buys, "double bottom fixture must emit buy signals"
    freshest = max(s["index"] for s in buys)
    lag = len(df) - 1 - freshest
    assert lag == 5  # freshest possible for this detector (loop ends at len-6)
    assert lag <= settings.SIGNAL_FRESHNESS_CANDLES
    assert all(s["confidence"] >= 0.75 for s in buys)  # RSI divergence honoured (not the NaN 0.75 path)


def test_double_bottom_below_minimum_emits_nothing():
    df = build_double_bottom()
    assert ReversalPatterns(_tail(df, 30)).detect_double_tops_bottoms() == []


# ------------------------------------------------------------ flags/pennants (min 36)

def test_flags_fire_inside_policy_window():
    df = build_flags()
    signals = ContinuationPatterns(df).detect_flags_pennants()
    assert signals and all(s["signal"] == "continuation" for s in signals)
    freshest = max(s["index"] for s in signals)
    lag = len(df) - 1 - freshest
    assert lag == 5


def test_flags_below_minimum_emits_nothing():
    df = build_flags()
    assert ContinuationPatterns(_tail(df, 35)).detect_flags_pennants() == []


# ------------------------------------------------------- head & shoulders (min 51)

def test_head_shoulders_runs_from_51_candles():
    df = build_head_shoulders()
    # Below 51 the loop is structurally empty.
    assert ReversalPatterns(_tail(df, 50)).detect_head_shoulders() == []
    # At 51+ the detector runs and returns a (possibly empty) list.
    result = ReversalPatterns(df).detect_head_shoulders()
    assert isinstance(result, list)


def test_head_shoulders_validator_known_bug_pinned():
    """TRIPWIRE: _find_peaks sorts by value DESC but _validate_head_shoulders
    unpacks (left, head, right) chronologically, so head > left_shoulder*1.01 is
    unsatisfiable and this detector can never fire. Verified on 2000 random
    80-candle walks (0 signals). Out of ARAC-01 scope (strategy logic); when
    this test starts failing, the bug has been fixed and the window policy must
    be re-validated for H&S freshest lag (currently documented as 10)."""
    df = build_head_shoulders()
    assert ReversalPatterns(df).detect_head_shoulders() == []


# ------------------------------------------------------- ML feature warm-up (min 34)

def test_feature_engineer_last_row_valid_from_34_candles():
    df = build_noise(40, seed=23)
    assert len(FeatureEngineer().create_technical_features(_tail(df, 34))) == 1


def test_feature_engineer_empty_below_34_candles():
    df = build_noise(40, seed=23)
    assert FeatureEngineer().create_technical_features(_tail(df, 33)).empty


# ------------------------------------------------------------------- policy constants

def test_policy_constants_cover_all_detector_minimums():
    assert settings.ANALYSIS_WINDOW_CANDLES >= max(MINIMUM_CANDLES.values())  # 72 >= 51
    assert settings.ANALYSIS_WINDOW_CANDLES <= 100  # fits the Binance limit=100 fetch
    buy_capable_lags = [FRESHEST_LAGS["triangle_simetrico"], FRESHEST_LAGS["double_bottom"]]
    assert settings.SIGNAL_FRESHNESS_CANDLES >= max(buy_capable_lags)  # 6 >= 5
    assert settings.SIGNAL_FRESHNESS_CANDLES < settings.ANALYSIS_WINDOW_CANDLES


def test_full_window_yields_signals_where_24_yielded_none():
    """The original bug: analyze_market(historical.tail(24)) could never emit a
    signal (largest detector window is 40). The same candles that produce zero
    signals at 24 produce signals at the policy window size."""
    df = build_double_bottom()
    combined = build_noise(20, seed=5, start=64000.0)
    import pandas as pd
    full = pd.concat([combined, df], ignore_index=True)
    assert len(full) == 68
    assert PatternRecognitionBot().analyze_market(_tail(full, 24)) == []
    signals = PatternRecognitionBot().analyze_market(_tail(full, settings.ANALYSIS_WINDOW_CANDLES))
    patterns = {s["pattern"] for s in signals}
    assert "double_bottom" in patterns


if __name__ == "__main__":
    raise SystemExit(run_tests(globals()))
