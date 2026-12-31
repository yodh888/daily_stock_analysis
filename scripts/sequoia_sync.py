"""Verify and synchronize the scheduled A-share universe before any strategy runs.

Use BaoStock's dated trading-status list (not the latest row in a partial DB)
and consistently request post-adjusted prices. Store each completed batch
independently so interrupted runs can resume without deleting valid bars.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta
import json
import math
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import time

# BaoStock's documented universe is Shanghai/Shenzhen; index codes such as
# sh.000001 and B shares must not be confused with A-share codes.
A_SHARE = re.compile(r"(?:sh\.(?:600|601|603|605|688|689)|sz\.(?:000|001|002|003|300|301))\d{3}$")
BATCH_SIZE = 200
MAX_WORKERS = 2
CALL_TIMEOUT = 180
SYNC_BUDGET = 45 * 60
RETRY_PAUSE = 20
MAX_ROUNDS = 3


def _api_worker(request):
    """Child only: a fresh BaoStock login for each bounded batch."""
    import baostock as bs

    login = bs.login()
    if login.error_code != "0":
        raise RuntimeError("BaoStock login failed")
    try:
        if request["kind"] == "universe":
            rs = bs.query_all_stock(day=request["target"])
            result = []
            while rs.error_code == "0" and rs.next():
                result.append(rs.get_row_data())
            if rs.error_code != "0":
                raise RuntimeError("BaoStock trading-status query failed")
            return result

        rows = []
        consecutive_errors = 0
        for symbol, code, start, end in request["tasks"]:
            try:
                rs = bs.query_history_k_data_plus(
                    code, "date,open,high,low,close,volume,amount",
                    start_date=start, end_date=end, frequency="d", adjustflag="1",
                )
                batch = []
                while rs.error_code == "0" and rs.next():
                    batch.append([symbol, *rs.get_row_data()])
                if rs.error_code != "0":
                    raise RuntimeError("BaoStock history query failed")
                rows.extend(batch)
                consecutive_errors = 0
            except Exception:
                consecutive_errors += 1
                if consecutive_errors >= 5:
                    # Stop hammering a broken connection; the next round retries
                    # only names still missing, using a fresh login.
                    break
        return rows
    finally:
        try:
            bs.logout()
        except Exception:
            # A network failure during logout must not discard completed bars.
            pass


def _request(request, timeout=CALL_TIMEOUT):
    # A stuck socket or native crash cannot keep the parent waiting indefinitely.
    with tempfile.TemporaryDirectory() as directory:
        output = Path(directory) / "result.json"
        completed = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--worker", str(output)],
            input=json.dumps(request), text=True, capture_output=True,
            timeout=timeout, check=False,
        )
        if completed.returncode or not output.is_file():
            raise RuntimeError(f"BaoStock worker failed (exit {completed.returncode})")
        return json.loads(output.read_text(encoding="utf-8"))


def _parse_universe(rows):
    active = {}
    suspended = set()
    for row in rows:
        if len(row) < 2 or not A_SHARE.fullmatch(row[0]):
            continue
        code, trade_status = row[:2]
        symbol = code.split(".")[1]
        if trade_status == "1":
            active[symbol] = code
        elif trade_status == "0":
            suspended.add(symbol)
        else:
            raise RuntimeError(f"Unknown trading status for {symbol}")
    if suspended & active.keys():
        raise RuntimeError("Conflicting BaoStock trading statuses")
    return active, suspended


def _local_dates(db_path, target):
    """Only finite, positive OHLC and volume; do not count a suspended row."""
    with sqlite3.connect(db_path) as conn:
        existing = dict(conn.execute(
            """SELECT symbol, MAX(date) FROM stock_daily
               WHERE date <= ? AND open > 0 AND high > 0 AND low > 0
                 AND close > 0 AND volume > 0 AND turnover >= 0
                 AND open < 1e308 AND high < 1e308 AND low < 1e308
                 AND close < 1e308 AND volume < 1e308 AND turnover < 1e308
               GROUP BY symbol""", (target,)
        ))
        latest = conn.execute("SELECT MAX(date) FROM stock_daily").fetchone()[0]
    if latest and latest > target:
        raise RuntimeError(f"行情数据库最新日期为 {latest}，晚于计划日期 {target}")
    return existing


def _valid_rows(rows, tasks):
    allowed = {symbol: (start, end) for symbol, _, start, end in tasks}
    for row in rows:
        try:
            symbol, day, *values = row
            start, end = allowed[symbol]
            if not start <= day <= end or date.fromisoformat(day).isoformat() != day:
                continue
            if len(values) != 6:
                continue
            numbers = [float(x) for x in values]
            if not all(math.isfinite(x) for x in numbers):
                continue
            if min(numbers[:4]) <= 0 or numbers[4] <= 0 or numbers[5] < 0:
                continue
            yield (symbol, day, *numbers)
        except (KeyError, TypeError, ValueError):
            continue


def _store(db_path, rows, tasks):
    valid = list(_valid_rows(rows, tasks))
    with sqlite3.connect(db_path) as conn:
        conn.executemany(
            """INSERT OR REPLACE INTO stock_daily
               (symbol,date,open,high,low,close,volume,turnover)
               VALUES (?,?,?,?,?,?,?,?)""", valid
        )
    return len(valid)


def _record_coverage(target, active, suspended, missing):
    info = {
        "eligible": len(active), "current": len(active) - len(missing),
        "suspended": len(suspended), "missing": len(missing),
        "missing_sample": sorted(missing)[:30],
    }
    print("[bridge] 计划日行情覆盖 " + json.dumps(info, ensure_ascii=False), flush=True)
    path = Path("sequoia_run.json")
    if path.is_file():
        metadata = json.loads(path.read_text(encoding="utf-8"))
        if metadata.get("trade_date") == target:
            metadata["coverage"] = info
            path.write_text(json.dumps(metadata, ensure_ascii=False) + "\n", encoding="utf-8")


def synchronize(engine, target, min_symbols, *, skip_sync=False):
    """Return the complete, dated universe. Never rank an unverifiable subset."""
    deadline = time.monotonic() + SYNC_BUDGET
    for attempt in range(MAX_ROUNDS):
        try:
            active, suspended = _parse_universe(_request({"kind": "universe", "target": target}))
            if len(active) >= min_symbols:
                break
            raise RuntimeError(f"计划日正常交易清单仅 {len(active)} 只，无法确认全市场")
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            if attempt + 1 == MAX_ROUNDS:
                raise RuntimeError("无法确认计划日行情覆盖：交易清单获取失败") from exc
            time.sleep(RETRY_PAUSE)

    for attempt in range(MAX_ROUNDS + 1):
        latest = _local_dates(engine.db_path, target)
        missing = sorted(symbol for symbol in active if latest.get(symbol) != target)
        _record_coverage(target, active, suspended, missing)
        if not missing:
            return sorted(active)
        if skip_sync or attempt == MAX_ROUNDS or time.monotonic() >= deadline:
            raise RuntimeError(f"计划日期行情不完整: {len(missing)}/{len(active)} 只缺失，拒绝选股")
        if attempt:
            time.sleep(RETRY_PAUSE)

        tasks = []
        for symbol in missing:
            last = latest.get(symbol)
            start = (date.fromisoformat(last) + timedelta(days=1)).isoformat() if last else engine.start_date
            tasks.append((symbol, active[symbol], min(start, target), target))
        chunks = [tasks[i:i+BATCH_SIZE] for i in range(0, len(tasks), BATCH_SIZE)]

        def fetch(chunk):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return chunk, []
            try:
                return chunk, _request({"kind": "bars", "tasks": chunk}, timeout=min(CALL_TIMEOUT, remaining))
            except (RuntimeError, subprocess.TimeoutExpired) as exc:
                print(f"[bridge] 行情批次失败: {type(exc).__name__}", flush=True)
                return chunk, []

        count = 0
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            futures = [pool.submit(fetch, chunk) for chunk in chunks]
            for future in as_completed(futures):
                chunk, rows = future.result()
                count += _store(engine.db_path, rows, chunk)
        print(f"[bridge] 补拉第 {attempt + 1} 轮: 写入 {count} 条", flush=True)
    raise RuntimeError("Unreachable synchronization state")


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "--worker":
        raise SystemExit("Internal worker only")
    Path(sys.argv[2]).write_text(json.dumps(_api_worker(json.load(sys.stdin))), encoding="utf-8")
