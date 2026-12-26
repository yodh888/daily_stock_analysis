#!/usr/bin/env python3
"""Resolve the intended A-share session for the weekday Sequoia cron."""
from datetime import datetime, timedelta, timezone, date
import argparse
import json
import os
from pathlib import Path
import sys

# Running as a script puts scripts/ on sys.path.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def scheduled_date(now: datetime, cron: str) -> date:
    """Infer the most recent weekday occurrence; reject very late/ambiguous runs."""
    minute, hour, *rest = cron.split()
    if rest != ["*", "*", "1-5"]:
        raise ValueError(f"Unsupported Sequoia schedule: {cron}")
    now = now.astimezone(timezone.utc)
    planned = now.replace(hour=int(hour), minute=int(minute), second=0, microsecond=0)
    if planned > now:
        planned -= timedelta(days=1)
    while planned.weekday() >= 5:
        planned -= timedelta(days=1)
    # GitHub's schedule event has no original scheduled timestamp. Do not
    # guess historical sessions or analyze during the following market day.
    if now - planned > timedelta(hours=13):
        raise ValueError("Scheduled run arrived outside the overnight analysis window")
    return planned.date()


def check_session(target: date, now: datetime) -> bool:
    from src.core.trading_calendar import get_trading_dates, get_effective_trading_date

    sessions = get_trading_dates("cn", target, target)
    if sessions is None:
        raise RuntimeError("A-share trading calendar unavailable; refusing to guess")
    if len(sessions) == 0:
        return False
    if get_effective_trading_date("cn", current_time=now) != target:
        raise RuntimeError("Latest completed A-share session no longer matches scheduled date")
    # Avoid today's live/realtime data leaking into the previous session.
    local = now.astimezone(timezone(timedelta(hours=8)))
    if local.date() > target and (local.hour, local.minute) >= (9, 0):
        raise RuntimeError("Delayed run reached the next local morning; refusing stale analysis")
    return True


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cron", required=True)
    parser.add_argument("--verify", help="Recheck a previously resolved date before DSA")
    args = parser.parse_args()
    now = datetime.now(timezone.utc)
    inferred = scheduled_date(now, args.cron)
    target = date.fromisoformat(args.verify) if args.verify else inferred
    if target != inferred:
        raise RuntimeError("Scheduled date changed during execution")
    trading = check_session(target, now)
    print(f"Scheduled A-share session: {target}; trading={trading}")
    if args.verify:
        if not trading:
            raise SystemExit("Scheduled session is closed")
        return
    metadata = {"trade_date": target.isoformat(), "is_trading_day": trading}
    Path("sequoia_run.json").write_text(json.dumps(metadata, ensure_ascii=False) + "\n", encoding="utf-8")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as fh:
        fh.write(f"trade_date={target.isoformat()}\ntrading={str(trading).lower()}\n")


if __name__ == "__main__":
    main()
