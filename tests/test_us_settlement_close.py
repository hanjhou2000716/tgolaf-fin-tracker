import unittest
from datetime import date, datetime, timezone
from unittest.mock import patch

from market_data import MarketDataService, us_settlement_close_date
from quotes import QuoteUnavailableError, get_us_stock_close_on_date


class USSettlementCloseTests(unittest.TestCase):
    def test_winter_friday_close_is_saturday_in_taipei(self):
        slot = datetime(2026, 12, 18, 21, 40, tzinfo=timezone.utc)
        self.assertEqual(us_settlement_close_date(slot), date(2026, 12, 18))

    def test_summer_slot_and_late_backup_use_eastern_trade_date(self):
        slot = datetime(2026, 7, 9, 21, 40, tzinfo=timezone.utc)
        late = datetime(2026, 7, 10, 14, tzinfo=timezone.utc)
        self.assertEqual(us_settlement_close_date(slot), date(2026, 7, 9))
        self.assertEqual(us_settlement_close_date(late, scheduled_window="us", scheduled_date=date(2026, 7, 10)), date(2026, 7, 9))
        self.assertIsNone(us_settlement_close_date(late, scheduled_window="tw"))
        with self.assertRaises(QuoteUnavailableError):
            us_settlement_close_date(late, scheduled_window="us", scheduled_date=date(2026, 7, 9))

    def test_use_unadjusted_daily_close_not_late_session_price(self):
        day = date(2026, 12, 24)
        stamps = [int(datetime(2026, 12, n, 14, 30, tzinfo=timezone.utc).timestamp()) for n in (23, 24)]
        params = []
        def get(url, **kwargs):
            params.append(kwargs["params"])
            return FakeResponse(stamps, [98, 101])
        result = get_us_stock_close_on_date("VT", day, http_get=get)
        self.assertEqual((result["date"], result["price"]), ("2026-12-24", 101))
        self.assertEqual(params[0]["includePrePost"], "false")

    def test_holiday_or_stale_provider_does_not_use_prior_close(self):
        friday = date(2026, 12, 25)
        stamp = int(datetime(2026, 12, 24, 14, 30, tzinfo=timezone.utc).timestamp())
        class FakeTicker:
            def history(self, **kwargs):
                return {"Close": FakeSeries([(date(2026, 12, 24), 100)])}
        with self.assertRaisesRegex(QuoteUnavailableError, "2026-12-25"):
            get_us_stock_close_on_date(
                "VT", friday, http_get=lambda *a, **k: FakeResponse([stamp], [100]),
                ticker_factory=lambda _: FakeTicker(),
            )

    def test_fallback_uses_only_exact_unadjusted_session_close(self):
        day = date(2026, 12, 18)
        calls = []
        class FakeTicker:
            def history(self, **kwargs):
                calls.append(kwargs)
                return {"Close": FakeSeries([(date(2026, 12, 17), 92), (day, 100)])}
        close = get_us_stock_close_on_date(
            "VT", day, http_get=lambda *a, **k: FakeResponse([], []), ticker_factory=lambda _: FakeTicker()
        )
        self.assertEqual((close["price"], close["date"]), (100, day.isoformat()))
        self.assertFalse(calls[0]["auto_adjust"])
        self.assertFalse(calls[0]["prepost"])

    def test_service_rejects_old_session_even_if_fetched_today(self):
        with patch("market_data.get_us_stock_close_on_date", return_value={
            "date": "2026-12-17", "price": 100, "source": "Yahoo", "evidence_hash": "proof",
        }):
            with self.assertRaisesRegex(QuoteUnavailableError, "Unverified US settlement close"):
                MarketDataService().get_us_settlement_close("VT", date(2026, 12, 18))


class FakeResponse:
    def __init__(self, stamps, closes):
        self.stamps, self.closes = stamps, closes

    def raise_for_status(self):
        pass

    def json(self):
        return {"chart": {"result": [{
            "meta": {"regularMarketPrice": 121, "postMarketPrice": 125},
            "timestamp": self.stamps, "indicators": {"quote": [{"close": self.closes}], "adjclose": [{"adjclose": [88, 89]}]},
        }]}}


class FakeSeries:
    def __init__(self, rows):
        self.rows = rows

    def dropna(self):
        return self

    def items(self):
        return iter(self.rows)
