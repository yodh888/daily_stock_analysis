"""Offline regressions for partial/unverifiable market synchronization."""
import json
import sqlite3
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from scripts import sequoia_bridge as bridge, sequoia_sync as sync

TARGET = "2026-12-30"
OLD = "2026-12-29"
A, B, C = "600058", "688005", "000001"


def bar(symbol, day=TARGET, volume=100):
    return [symbol, day, 10, 11, 9, 10, volume, 1000]


@pytest.fixture
def market(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sync, "RETRY_PAUSE", 0)
    monkeypatch.setattr(sync, "BATCH_SIZE", 1)
    path = tmp_path / "market.db"
    with sqlite3.connect(path) as conn:
        conn.execute("""CREATE TABLE stock_daily (symbol TEXT,date TEXT,open REAL,
                     high REAL,low REAL,close REAL,volume REAL,turnover REAL,
                     UNIQUE(symbol,date))""")
        conn.executemany("INSERT INTO stock_daily VALUES (?,?,?,?,?,?,?,?)",
                         [bar(A), bar(B, OLD), bar(C, OLD)])
    (tmp_path / "sequoia_run.json").write_text(json.dumps({"trade_date": TARGET, "is_trading_day": True}))
    return SimpleNamespace(db_path=str(path), start_date="2024-01-01",
                           get_local_symbols=lambda: [A,B,C])


def universe():
    # The final name is an index whose digits collide with a listed stock.
    return [["sh."+A,"1","A"], ["sh."+B,"1","B"],
            ["sz."+C,"0","C"], ["sh.000001","1","Index"]]


def test_retry_only_missing_and_keep_suspended_history(market, monkeypatch):
    requests = []
    def provider(request, **kw):
        if request["kind"] == "universe":
            return universe()
        requests.extend(request["tasks"])
        # Partial failure on the first attempt, complete on the next.
        return [bar(B)] if len(requests) == 2 else []
    monkeypatch.setattr(sync, "_request", provider)
    assert sync.synchronize(market, TARGET, 2) == [A, B]
    assert requests == [(B,"sh."+B,TARGET,TARGET)] * 2
    with sqlite3.connect(market.db_path) as conn:
        assert conn.execute("SELECT count(*) FROM stock_daily").fetchone()[0] == 4
    stats = json.loads(open("sequoia_run.json").read())["coverage"]
    assert stats == {"eligible":2,"current":2,"suspended":1,"missing":0,"missing_sample":[]}


def test_missing_nonshortlisted_symbol_stops_before_ranking(market, monkeypatch):
    monkeypatch.setattr(sync, "_request", lambda request,**kw: universe() if request["kind"]=="universe" else [])
    strategy = MagicMock()
    save = MagicMock()
    monkeypatch.setattr(bridge, "_load_sequoia", lambda _: (lambda: object(), lambda _: market, save, [strategy]))
    monkeypatch.setattr(bridge, "MIN_SYMBOLS_FOR_BACKFILL", 2)
    monkeypatch.setenv("SEQUOIA_TARGET_DATE", TARGET)
    monkeypatch.setenv("SEQUOIA_TARGET_TRADING", "true")
    monkeypatch.setattr("sys.argv", ["sequoia_bridge.py"])
    with pytest.raises(RuntimeError, match="行情不完整"):
        bridge.main()
    strategy.assert_not_called()
    save.assert_not_called()
    assert json.loads(open("sequoia_run.json").read())["coverage"]["missing"] == 1


def test_ranking_after_backfill_excludes_known_suspended(market, monkeypatch):
    monkeypatch.setattr(sync, "_request", lambda request,**kw: universe() if request["kind"]=="universe" else [bar(B)])
    class Strategy:
        def __init__(self, engine, settings): self.engine = engine
        def run(self):
            assert self.engine.get_local_symbols() == [A,B]
            assert sync._local_dates(self.engine.db_path,TARGET)[B] == TARGET
            return [C,B,A]
    save = MagicMock()
    monkeypatch.setattr(bridge, "_load_sequoia", lambda _: (lambda: object(), lambda _: market, save, [Strategy]))
    monkeypatch.setattr(bridge, "MIN_SYMBOLS_FOR_BACKFILL", 2)
    monkeypatch.setenv("SEQUOIA_TARGET_DATE", TARGET)
    monkeypatch.setenv("SEQUOIA_TARGET_TRADING", "true")
    monkeypatch.setattr("sys.argv", ["sequoia_bridge.py", "--max-picks","2"])
    bridge.main()
    assert open("sequoia_picks.txt").read() == B+","+A
    assert save.call_args.args[-1] == [{"symbol":B},{"symbol":A}]


def test_invalid_bars_and_future_bar_not_accepted(market, monkeypatch):
    monkeypatch.setattr(sync, "_request", lambda request,**kw:
        universe() if request["kind"]=="universe" else
        [bar(B,volume=0),bar(B,"2026-12-31"),bar(A)])
    with pytest.raises(RuntimeError, match="行情不完整"):
        sync.synchronize(market, TARGET, 2)
    assert sync._local_dates(market.db_path,TARGET)[B] == OLD


def test_partial_universe_and_timeout_cannot_pass(market, monkeypatch):
    def broken(request, **kw):
        assert request["kind"] == "universe"
        raise subprocess.TimeoutExpired("worker", 1)
    monkeypatch.setattr(sync, "_request", broken)
    with pytest.raises(RuntimeError, match="交易清单获取失败"):
        sync.synchronize(market,TARGET,2)
    monkeypatch.setattr(sync, "_request", lambda req,**kw: [["sh."+A,"1","A"]])
    with pytest.raises(RuntimeError, match="交易清单获取失败"):
        sync.synchronize(market,TARGET,2)


def test_future_data_in_db_rejected(market):
    with sqlite3.connect(market.db_path) as c:
        c.execute("INSERT INTO stock_daily VALUES (?,?,?,?,?,?,?,?)",bar(A,"2026-12-31"))
    with pytest.raises(RuntimeError, match="晚于计划日期"):
        sync._local_dates(market.db_path,TARGET)


def test_new_listing_history_is_requested_from_start(market, monkeypatch):
    new = "300535"
    tasks = []
    def provider(req, **kw):
        if req["kind"] == "universe":
            return universe()+[["sz."+new,"1","new"]]
        tasks.extend(req["tasks"])
        return [bar(s) for s, _, _, _ in req["tasks"]]
    monkeypatch.setattr(sync,"_request",provider)
    assert sync.synchronize(market,TARGET,2) == [new,A,B]
    assert (new,"sz."+new,"2024-01-01",TARGET) in tasks


def test_worker_reads_dated_status_and_preserves_adjustment(monkeypatch):
    import sys
    calls = []
    class Result:
        error_code = "0"
        def __init__(self, rows):
            self.rows = iter(rows)
            self.current = None
        def next(self):
            self.current = next(self.rows, None)
            return self.current is not None
        def get_row_data(self):
            return self.current
    def stock(day):
        calls.append(("universe", day))
        return Result(universe())
    def history(code, fields, **kwargs):
        calls.append((code, fields, kwargs))
        return Result([bar(B)[1:]])
    fake = SimpleNamespace(login=lambda: SimpleNamespace(error_code="0"),
                           logout=lambda: calls.append("logout"),
                           query_all_stock=stock, query_history_k_data_plus=history)
    monkeypatch.setitem(sys.modules, "baostock", fake)
    assert sync._api_worker({"kind":"universe","target":TARGET}) == universe()
    assert sync._api_worker({"kind":"bars","tasks":[(B,"sh."+B,TARGET,TARGET)]}) == [bar(B)]
    assert calls == [
        ("universe",TARGET), "logout",
        ("sh."+B,"date,open,high,low,close,volume,amount",
         {"start_date":TARGET,"end_date":TARGET,"frequency":"d","adjustflag":"1"}),
        "logout",
    ]
