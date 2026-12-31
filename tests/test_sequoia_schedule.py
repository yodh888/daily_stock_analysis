from datetime import date, datetime, timezone
import sqlite3
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from scripts import sequoia_bridge as bridge
from scripts import sequoia_sync as sync
from scripts.sequoia_schedule import scheduled_date, check_session

CRON = "30 11 * * 1-5"


def test_delayed_friday_run_preserves_friday_session():
    # Run #20 created 17:54 UTC, analysis began 18:07 UTC (Saturday in China).
    now = datetime(2026, 12, 25, 18, 7, tzinfo=timezone.utc)
    day = scheduled_date(now, CRON)
    assert day == date(2026, 12, 25)
    assert check_session(day, now)


def test_overnight_run_after_utc_midnight():
    now = datetime(2026, 12, 26, 0, 10, tzinfo=timezone.utc)
    day = scheduled_date(now, CRON)
    assert day == date(2026, 12, 25)
    assert check_session(day, now)


def test_excessively_delayed_run_fails_closed():
    with pytest.raises(ValueError, match="overnight"):
        scheduled_date(datetime(2026, 12, 26, 2, tzinfo=timezone.utc), CRON)


def test_holiday_does_not_force_analysis():
    now = datetime(2026, 10, 1, 12, tzinfo=timezone.utc)
    assert not check_session(scheduled_date(now, CRON), now)


def test_missing_calendar_fails_closed(monkeypatch):
    monkeypatch.setattr("src.core.trading_calendar.get_trading_dates", lambda *a: None)
    with pytest.raises(RuntimeError, match="unavailable"):
        check_session(date(2026, 12, 25), datetime(2026, 12, 25, 18, tzinfo=timezone.utc))


@pytest.mark.parametrize("latest, succeeds", [("2026-12-25", True), ("2026-12-24", False)])
def test_bridge_validates_target_data_and_signal_date(tmp_path, monkeypatch, latest, succeeds):
    db = tmp_path / "bars.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE stock_daily(symbol TEXT,date TEXT,open REAL,high REAL,low REAL,close REAL, volume REAL,turnover REAL, UNIQUE(symbol,date))")
        conn.execute("INSERT INTO stock_daily VALUES (?,?,?,?,?,?,?,?)", ("000088", latest,10,11,9,10,100,1000))
    engine = SimpleNamespace(db_path=str(db), start_date="2024-01-01", get_local_symbols=lambda: ["000088"])
    monkeypatch.setattr(sync, "_request", lambda request, **kw: [["sz.000088","1","stock"]] if request["kind"] == "universe" else [])
    monkeypatch.setattr(sync, "RETRY_PAUSE", 0)
    save = MagicMock()
    class Strategy:
        def __init__(self, **kw): pass
        def run(self): return ["000088"]
    monkeypatch.setattr(bridge, "_load_sequoia", lambda _: (lambda: object(), lambda _: engine, save, [Strategy]))
    monkeypatch.setattr(bridge, "MIN_SYMBOLS_FOR_BACKFILL", 1)
    monkeypatch.setenv("SEQUOIA_TARGET_DATE", "2026-12-25")
    monkeypatch.setenv("SEQUOIA_TARGET_TRADING", "true")
    monkeypatch.setenv("PICKS_FILE", str(tmp_path / "picks.txt"))
    monkeypatch.setattr("sys.argv", ["sequoia_bridge.py"])
    if succeeds:
        bridge.main()
        assert (tmp_path / "picks.txt").read_text() == "000088"
        assert save.call_args.args[1] == "2026-12-25"
    else:
        with pytest.raises(RuntimeError, match="行情不完整"):
            bridge.main()
        save.assert_not_called()
        assert not (tmp_path / "picks.txt").exists()


@pytest.mark.parametrize("now, expected_date, is_open", [
    (datetime(2026, 12, 31, 12, tzinfo=timezone.utc), date(2026, 12, 31), True),
    (datetime(2026, 12, 31, 18, tzinfo=timezone.utc), date(2026, 12, 31), True),
    (datetime(2027, 1, 1, 12, tzinfo=timezone.utc), date(2027, 1, 1), False),
    (datetime(2027, 1, 4, 12, tzinfo=timezone.utc), date(2027, 1, 4), True),
    (datetime(2027, 2, 8, 12, tzinfo=timezone.utc), date(2027, 2, 8), False),
    (datetime(2027, 2, 15, 12, tzinfo=timezone.utc), date(2027, 2, 15), True),
])
def test_year_boundary_and_official_2027_calendar(now, expected_date, is_open):
    assert scheduled_date(now, CRON) == expected_date
    assert check_session(expected_date, now) == is_open


def test_cn_calendar_official_closures_and_unknown_future():
    from src.core.trading_calendar import get_trading_dates, is_market_open
    assert not is_market_open("cn", date(2027, 5, 5))
    assert is_market_open("cn", date(2027, 5, 6))
    assert not is_market_open("cn", date(2027, 5, 8))
    assert len(get_trading_dates("cn", date(2027, 1, 1), date(2027, 12, 31))) == 243
