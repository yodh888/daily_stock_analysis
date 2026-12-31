"""A native child exit must be isolated, not terminate the DSA process."""
import os
import sys
from types import SimpleNamespace

import pandas as pd
import pytest

from tests.litellm_stub import ensure_litellm_stub
ensure_litellm_stub()
from data_provider.akshare_fetcher import AkshareFetcher, _akshare_call_with_timeout


def _abrupt_exit():
    os._exit(139)


def test_abrupt_worker_exit_survives():
    with pytest.raises(RuntimeError, match="exit=139"):
        _akshare_call_with_timeout(_abrupt_exit, timeout=10, call_name="chip-crash")


def test_chip_lookup_uses_bounded_child_and_returns_missing_on_failure(monkeypatch):
    api = object()
    monkeypatch.setitem(sys.modules, "akshare", SimpleNamespace(stock_cyq_em=api))
    fetcher = AkshareFetcher(sleep_min=0,sleep_max=0)
    seen = []
    def failed(func, *args, timeout=None, call_name="", **kwargs):
        seen.append((func, timeout, call_name, kwargs))
        raise RuntimeError("child exited")
    monkeypatch.setattr("data_provider.akshare_fetcher._akshare_call_with_timeout", failed)
    assert fetcher.get_chip_distribution("600058") is None
    assert seen == [(api,45.0,"stock_cyq_em",{"symbol":"600058"})]
    frame = pd.DataFrame([{"日期":"2026-12-30","获利比例":0.6,"平均成本":10,
                           "90成本-低":9,"90成本-高":11,"90集中度":0.1,
                           "70成本-低":9.5,"70成本-高":10.5,"70集中度":0.05}])
    monkeypatch.setattr("data_provider.akshare_fetcher._akshare_call_with_timeout", lambda *a,**kw: frame)
    chip = fetcher.get_chip_distribution("600058")
    assert chip and chip.avg_cost == 10
