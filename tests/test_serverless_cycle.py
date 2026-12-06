"""ARAC-01 regression: run_serverless_cycle with simulated services.

Covers: success path with a fresh suggestion, historical-signal suppression,
failures (no current candle, insufficient history, DB down), graceful
degradation (market collector outage, sentiment outage), cross-cycle dedupe
stability, exit flow with release-on-failure, and the worker marking the
analysis run as failed (never fake success).
"""
import contextlib
import os
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Tests must never reach real observability/notification services even when a
# developer .env exists (load_dotenv does not override existing variables).
os.environ["SENTRY_DSN"] = ""
os.environ["ALERT_WEBHOOK_URL"] = ""

import pandas as pd  # noqa: E402

from config.settings import settings  # noqa: E402
from helpers import make_qstash_signature, run_tests  # noqa: E402
from pattern_fixtures import (  # noqa: E402
    BASE,
    build_double_bottom,
    build_noise,
    build_triangle,
)

FAKE_DB_URL = "postgresql://fake:fake@fake.supabase.co:6543/postgres"


@contextlib.contextmanager
def patched_settings(**values):
    saved = {k: getattr(settings, k) for k in values}
    for key, val in values.items():
        setattr(settings, key, val)
    try:
        yield
    finally:
        for key, val in saved.items():
            setattr(settings, key, val)


class RecordingDB:
    """Stub persistence layer: records every call, touches no network."""

    def __init__(self):
        self.calls = []
        self._suggestion_seq = 0

    def save_price_data(self, df, symbol, timeframe):
        self.calls.append(("save_price_data", symbol, timeframe, len(df)))

    def save_signal_for_analysis(self, data):
        self.calls.append(("save_signal", data["pattern"], data["signal"],
                           round(float(data["confidence"]), 2), data["timestamp"], float(data["price"])))

    def create_purchase_suggestion(self, data):
        self._suggestion_seq += 1
        self.calls.append(("create_purchase_suggestion", data["dedupe_key"], data["pattern"]))
        return self._suggestion_seq

    def get_open_positions(self):
        self.calls.append(("get_open_positions",))
        return self._positions if hasattr(self, "_positions") else []

    def claim_position_for_exit(self, position_id):
        self.calls.append(("claim_position_for_exit", position_id))
        return getattr(self, "_claim_result", None)

    def release_position_exit(self, position_id):
        self.calls.append(("release_position_exit", position_id))

    def close_position(self, position_id, exit_price, sell_order_id, reason):
        self.calls.append(("close_position", position_id, exit_price, reason))
        claimed = getattr(self, "_claim_result", None) or {}
        profit = (exit_price - claimed.get("entry_price", exit_price)) * claimed.get("quantity", 0.0)
        return {"id": position_id, "exit_price": exit_price, "profit_loss": profit,
                "exit_reason": reason, "quantity": claimed.get("quantity", 0.0), "symbol": "BTCUSDT"}

    def save_trade_result(self, data):
        self.calls.append(("save_trade_result", data["result"], round(float(data["profit"]), 2)))

    def save_news_sentiment(self, data):
        self.calls.append(("save_news_sentiment",))

    def save_news_article(self, data):
        return True

    def of_type(self, kind):
        return [c for c in self.calls if c[0] == kind]


class StubPredictions:
    def __init__(self):
        self.calls = []

    def create_prediction(self, **kwargs):
        self.calls.append(kwargs)
        return 999


def _build_tracker(db, klines_1m, klines_1h, market_sources=None):
    """Tracker with every external service simulated."""
    from main import AdvancedBitcoinPatternTracker

    tracker = AdvancedBitcoinPatternTracker()
    tracker.db = db
    tracker.api_client.db = db

    def fake_fetch_klines(symbol, interval, limit=500, **kwargs):
        if interval == "1m":
            return klines_1m
        if interval == "1h":
            return klines_1m if klines_1h is None else klines_1h
        return None

    tracker.api_client.fetch_klines = fake_fetch_klines

    def fake_collect(symbol):
        return {"timestamp": pd.Timestamp.now("UTC"), "symbol": symbol,
                "sources": market_sources or {}}

    tracker.market_collector.save_all_market_data = fake_collect

    predictions = StubPredictions()
    tracker.prediction_tracker = predictions
    return tracker, predictions


def _series_with_fresh_triangle():
    """52 noise candles + 48-candle triangle fixture => detection at abs 96 of 100.

    Window = tail(72) covers abs 28..99; detection offset 68; lag 3 (fresh).
    """
    noise = build_noise(52, seed=42, start=66000.0, step=45.0)
    fixture = build_triangle(base=BASE + timedelta(hours=52))
    return pd.concat([noise, fixture], ignore_index=True)


def _series_with_old_triangle():
    """24 noise candles + 48-candle triangle fixture + 28 noise candles (100 total).

    Detection lands at abs 68 => window (tail(72), covering abs 28..99) index 40,
    the oldest position the triangle loop can evaluate (i >= 40): detected, but
    with lag 31, far beyond the freshness policy.
    """
    head = build_noise(24, seed=46, start=66000.0, step=45.0)
    fixture = build_triangle(base=BASE + timedelta(hours=24))
    tail = build_noise(28, seed=43, start=66900.0, step=45.0, base=BASE + timedelta(hours=72))
    return pd.concat([head, fixture, tail], ignore_index=True)


def _current_price_df(price):
    ts = pd.Timestamp.now("UTC").floor("min")
    return pd.DataFrame({"timestamp": [ts], "open": [price], "high": [price],
                         "low": [price], "close": [price], "volume": [1.0]})


# ------------------------------------------------------------------ success paths

def test_cycle_creates_suggestion_for_fresh_triangle():
    with patched_settings(DATABASE_URL=FAKE_DB_URL, SENTIMENT_ENABLED=False,
                          ALERT_WEBHOOK_URL="", ENABLE_LIVE_TRADING=False):
        db = RecordingDB()
        history = _series_with_fresh_triangle()
        tracker, predictions = _build_tracker(db, _current_price_df(66650.0), history)
        result = tracker.run_serverless_cycle()

        assert result["price"] == 66650.0
        assert ("save_price_data", "BTCUSDT", "1h", 100) in db.of_type("save_price_data")
        suggestions = result["suggestions"]
        assert len(suggestions) == 1, f"expected exactly the fresh triangle, got {suggestions}"
        sugg = suggestions[0]
        assert sugg["pattern"] == "triangle_simetrico"
        # dedupe key anchored to the SIGNAL candle (abs index 96), not the cycle time
        signal_ts = history.iloc[96]["timestamp"]
        assert sugg["dedupe_key"] == f"BTCUSDT:triangle_simetrico:buy:{signal_ts.isoformat()}"
        assert sugg["entry_price"] == 66650.0
        assert sugg["quantity"] > 0 and sugg["stop_loss"] < 66650.0 < sugg["take_profit"]
        # telemetry for every detected signal, with the signal's own candle timestamp/price
        telemetry = db.of_type("save_signal")
        assert any(c[1] == "triangle_simetrico" and c[4] == signal_ts for c in telemetry)
        assert predictions.calls and predictions.calls[0]["timeframe"] == "24h"


def test_old_triangle_signal_recorded_but_not_actionable():
    with patched_settings(DATABASE_URL=FAKE_DB_URL, SENTIMENT_ENABLED=False,
                          ALERT_WEBHOOK_URL="", ENABLE_LIVE_TRADING=False):
        db = RecordingDB()
        history = _series_with_old_triangle()
        tracker, _ = _build_tracker(db, _current_price_df(66800.0), history)
        result = tracker.run_serverless_cycle()

        assert result["suggestions"] == [], "stale pattern must never become an opportunity"
        telemetry = db.of_type("save_signal")
        assert any(c[1] == "triangle_simetrico" for c in telemetry), \
            "stale signal is kept as telemetry context"
        newest_ts = history.iloc[-1]["timestamp"]
        assert all(c[4] != newest_ts for c in telemetry if c[1] == "triangle_simetrico"), \
            "every recorded triangle detection is older than the newest candle"


def test_double_bottom_recorded_but_blocked_by_risk_dictionary():
    """Known limitation (documented): 'double_bottom' is absent from
    RiskManager.pattern_performance, so sizing returns 0 and the suggestion is
    dropped even when fresh. Risk parameters are frozen in ARAC-01."""
    with patched_settings(DATABASE_URL=FAKE_DB_URL, SENTIMENT_ENABLED=False,
                          ALERT_WEBHOOK_URL="", ENABLE_LIVE_TRADING=False):
        noise = build_noise(52, seed=44, start=63500.0, step=40.0)
        fixture = build_double_bottom(base=BASE + timedelta(hours=52))
        history = pd.concat([noise, fixture], ignore_index=True)  # detection at abs 94, lag 5
        db = RecordingDB()
        tracker, _ = _build_tracker(db, _current_price_df(62000.0), history)
        result = tracker.run_serverless_cycle()
        assert result["suggestions"] == []
        assert any(c[1] == "double_bottom" for c in db.of_type("save_signal"))


# ------------------------------------------------------------------ failure paths

def test_cycle_fails_without_current_candle():
    with patched_settings(DATABASE_URL=FAKE_DB_URL, SENTIMENT_ENABLED=False):
        db = RecordingDB()
        tracker, _ = _build_tracker(db, None, build_noise(100, seed=1))
        try:
            tracker.run_serverless_cycle()
            raise AssertionError("cycle must fail when Binance 1m candle is unavailable")
        except RuntimeError as exc:
            assert "current candle" in str(exc)


def test_cycle_fails_with_insufficient_history():
    with patched_settings(DATABASE_URL=FAKE_DB_URL, SENTIMENT_ENABLED=False):
        db = RecordingDB()
        tracker, _ = _build_tracker(db, _current_price_df(66000.0), build_noise(60, seed=2))
        try:
            tracker.run_serverless_cycle()
            raise AssertionError("cycle must fail below the policy window")
        except RuntimeError as exc:
            assert "need at least 72" in str(exc)


def test_cycle_fails_when_db_write_fails():
    with patched_settings(DATABASE_URL=FAKE_DB_URL, SENTIMENT_ENABLED=False):
        db = RecordingDB()
        tracker, _ = _build_tracker(db, _current_price_df(66000.0), build_noise(100, seed=3))

        def broken_save(df, symbol, timeframe):
            raise RuntimeError("supabase unreachable")

        tracker.db.save_price_data = broken_save
        try:
            tracker.run_serverless_cycle()
            raise AssertionError("DB failure must not be reported as success")
        except RuntimeError as exc:
            assert "supabase unreachable" in str(exc)


# -------------------------------------------------------------- graceful degradation

def test_cycle_survives_market_collector_outage():
    with patched_settings(DATABASE_URL=FAKE_DB_URL, SENTIMENT_ENABLED=False):
        db = RecordingDB()
        tracker, predictions = _build_tracker(db, _current_price_df(66000.0),
                                              build_noise(100, seed=4), market_sources={})
        result = tracker.run_serverless_cycle()
        assert result["price"] == 66000.0  # oi_ratio/funding fall back to defaults
        assert predictions.calls


def test_cycle_survives_sentiment_outage():
    with patched_settings(DATABASE_URL=FAKE_DB_URL, SENTIMENT_ENABLED=True):
        db = RecordingDB()
        tracker, _ = _build_tracker(db, _current_price_df(66000.0), build_noise(100, seed=5))

        class DeadSentiment:
            def get_current_market_sentiment(self, **kwargs):
                raise RuntimeError("rss feeds down")

        tracker.sentiment_manager = DeadSentiment()
        result = tracker.run_serverless_cycle()  # must not raise
        assert result["price"] == 66000.0


# --------------------------------------------------------------------- dedupe policy

def test_dedupe_key_stable_across_consecutive_cycles():
    """Same pattern instance on consecutive hourly cycles must map to the same
    dedupe key (the DB ON CONFLICT clause then suppresses the duplicate)."""
    with patched_settings(DATABASE_URL=FAKE_DB_URL, SENTIMENT_ENABLED=False):
        db1, db2 = RecordingDB(), RecordingDB()
        history = _series_with_fresh_triangle()
        t1, _ = _build_tracker(db1, _current_price_df(66650.0), history)
        t1.run_serverless_cycle()
        new_candle = build_noise(1, seed=45, start=66810.0, base=history.iloc[-1]["timestamp"] + timedelta(hours=1))
        slid = pd.concat([history, new_candle], ignore_index=True)  # window slides; old candles keep their identity
        t2, _ = _build_tracker(db2, _current_price_df(66800.0), slid)
        t2.run_serverless_cycle()

        key1 = [c[1] for c in db1.of_type("create_purchase_suggestion") if c[2] == "triangle_simetrico"]
        key2 = [c[1] for c in db2.of_type("create_purchase_suggestion") if c[2] == "triangle_simetrico"]
        assert key1 and key2, "the pattern instance must stay fresh in both cycles"
        assert key1 == key2, f"dedupe key drifted across cycles: {key1} vs {key2}"


# The dedupe test above appends one new candle WITHOUT shifting existing
# timestamps: in production the window slides forward, but historical candles
# keep their identity (that is what makes the dedupe key stable).


# ------------------------------------------------------------------------- exit flow

def _exit_position():
    from datetime import datetime, timezone
    return {"id": 7, "symbol": "BTCUSDT", "pattern": "double_top", "entry_price": 60000.0,
            "quantity": 0.001, "position_size": 60.0, "stop_loss": 70000.0,
            "take_profit": 999999.0, "created_at": datetime.now(timezone.utc)}


def test_exit_flow_sells_and_closes_position():
    with patched_settings(DATABASE_URL=FAKE_DB_URL, ENABLE_LIVE_TRADING=True):
        db = RecordingDB()
        db._positions = [_exit_position()]
        db._claim_result = _exit_position()
        tracker, _ = _build_tracker(db, _current_price_df(68000.0), build_noise(100, seed=6))
        orders = []
        tracker.api_client.place_market_order = (
            lambda symbol, side, quantity: orders.append((symbol, side, quantity)) or {"orderId": 777})
        sales = tracker._close_persisted_positions(68000.0)
        assert orders == [("BTCUSDT", "SELL", 0.001)]
        assert ("close_position", 7, 68000.0, "stop_loss") in db.of_type("close_position")
        assert db.of_type("save_trade_result") and sales[0]["profit_loss"] == 8.0


def test_exit_flow_releases_position_when_order_fails():
    with patched_settings(DATABASE_URL=FAKE_DB_URL, ENABLE_LIVE_TRADING=True):
        db = RecordingDB()
        db._positions = [_exit_position()]
        db._claim_result = _exit_position()
        tracker, _ = _build_tracker(db, _current_price_df(68000.0), build_noise(100, seed=7))

        def boom(symbol, side, quantity):
            raise RuntimeError("binance down")

        tracker.api_client.place_market_order = boom
        try:
            tracker._close_persisted_positions(68000.0)
            raise AssertionError("order failure must propagate")
        except RuntimeError:
            assert db.calls[-1] == ("release_position_exit", 7), "claimed exit must be released"


# ---------------------------------------------------------------- worker integration

def test_worker_marks_analysis_run_failed_and_never_fake_success():
    import api.server
    from fastapi.testclient import TestClient

    with patched_settings(PUBLIC_BASE_URL="https://aracbot-test.example.com",
                          QSTASH_CURRENT_SIGNING_KEY="test-current-key",
                          QSTASH_NEXT_SIGNING_KEY="test-next-key"):
        body = b'{"source":"cron-job.org"}'
        sig = make_qstash_signature(body, "test-current-key",
                                    f"{settings.PUBLIC_BASE_URL}/api/worker")

        class RunDB:
            def __init__(self):
                self.finished = None

            def create_analysis_run(self, message_id=None):
                return 1

            def finish_analysis_run(self, run_id, status, summary=None, error=None):
                self.finished = (status, error)

        class FailTracker:
            def __init__(self):
                pass

            def run_serverless_cycle(self):
                raise RuntimeError("simulated cycle failure")

        run_db = RunDB()
        saved_db = api.server.DatabaseManager
        saved_tracker = api.server.AdvancedBitcoinPatternTracker
        api.server.DatabaseManager = lambda: run_db
        api.server.AdvancedBitcoinPatternTracker = FailTracker
        try:
            client = TestClient(api.server.app, raise_server_exceptions=False)
            response = client.post("/api/worker", content=body, headers={"Upstash-Signature": sig})
            assert response.status_code == 500
            assert run_db.finished is not None and run_db.finished[0] == "failed"
            assert "simulated cycle failure" in (run_db.finished[1] or "")
        finally:
            api.server.DatabaseManager = saved_db
            api.server.AdvancedBitcoinPatternTracker = saved_tracker


if __name__ == "__main__":
    raise SystemExit(run_tests(globals()))
