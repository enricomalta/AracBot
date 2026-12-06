"""ARAC-01 regression: market data collector data-quality fixes.

Evidence base (verified against the live endpoint on 2026-12-05):
GET https://fapi.binance.com/fapi/v1/fundingRate?symbol=BTCUSDT&limit=1
  -> [{"symbol":"BTCUSDT","fundingTime":1796486400002,"fundingRate":"0.00006574",
       "markPrice":"42254.10000000","rateType":"Regular"}]

The collector used to store fundingRate as mark_price (0.00006574 as a price).
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config.settings import settings  # noqa: E402
from helpers import run_tests  # noqa: E402

LIVE_SHAPE = [{
    "symbol": "BTCUSDT",
    "fundingTime": 1796486400002,
    "fundingRate": "0.00006574",
    "markPrice": "42254.10000000",
    "rateType": "Regular",
}]


class FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


class FakeCursor:
    def __init__(self, log):
        self.log = log

    def execute(self, sql, params=None):
        self.log.append((" ".join(sql.split()), params))

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeConn:
    def __init__(self, log):
        self.log = log

    def cursor(self):
        return FakeCursor(self.log)

    def commit(self):
        pass

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class StubCollectorDB:
    def __init__(self, fail=False):
        self.log = []
        self.fail = fail

    def get_connection(self):
        if self.fail:
            raise RuntimeError("supabase unreachable")
        return FakeConn(self.log)


def _collector(db):
    from data.market_data_collector import AdvancedMarketDataCollector
    return AdvancedMarketDataCollector(db)


def test_funding_rate_mark_price_uses_api_field():
    db = StubCollectorDB()
    collector = _collector(db)
    collector.session = type("S", (), {"get_with_timeout": staticmethod(
        lambda url, params=None, timeout=None: FakeResponse(LIVE_SHAPE))})()
    result = collector.fetch_funding_rate("BTCUSDT")
    assert result["funding_rate"] == 0.00006574
    assert result["mark_price"] == 42254.1  # was 0.00006574 before the fix
    assert result["symbol"] == "BTCUSDT"


def test_funding_rate_missing_mark_price_is_none():
    db = StubCollectorDB()
    collector = _collector(db)
    payload = [{"symbol": "BTCUSDT", "fundingTime": 1796486400002, "fundingRate": "0.0001"}]
    collector.session = type("S", (), {"get_with_timeout": staticmethod(
        lambda url, params=None, timeout=None: FakeResponse(payload))})()
    result = collector.fetch_funding_rate("BTCUSDT")
    assert result["mark_price"] is None


def test_save_to_db_funding_targets_real_table_and_columns():
    db = StubCollectorDB()
    collector = _collector(db)
    collector._save_to_db("funding_rate", {
        "timestamp": __import__("datetime").datetime(2026, 12, 5, 17, 0),
        "symbol": "BTCUSDT",
        "funding_rate": 0.00006574,
        "mark_price": 42254.1,
    })
    sql, params = db.log[0]
    assert sql.startswith("INSERT INTO funding_rates")
    assert "mark_price" in sql
    assert params[2] == 0.00006574 and params[3] == 42254.1


def test_save_to_db_swallows_db_errors():
    """A collector DB outage must degrade to a log line, never crash the cycle."""
    db = StubCollectorDB(fail=True)
    collector = _collector(db)
    collector._save_to_db("open_interest", {"timestamp": None, "symbol": "BTCUSDT",
                                            "oi_current": 1.0, "change_percent": 0.0})
    assert db.log == []


def test_save_all_market_data_degrades_when_all_fetches_fail():
    db = StubCollectorDB()
    collector = _collector(db)
    collector.fetch_open_interest = lambda symbol="BTCUSDT": None
    collector.fetch_funding_rate = lambda symbol="BTCUSDT": None
    collector.fetch_order_book_snapshot = lambda symbol="BTCUSDT", limit=20: None
    result = collector.save_all_market_data("BTCUSDT")
    assert result["sources"] == {}


if __name__ == "__main__":
    raise SystemExit(run_tests(globals()))
