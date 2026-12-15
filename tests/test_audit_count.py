"""Offline regression checks for stale supplier and exclusion dataset counters."""

import asyncio
from decimal import Decimal

import pytest

from tests.test_meter import PaidHost
from tests.test_paid_platform import execute


def _fixture(monkeypatch, role, advertised, settle_after):
    host = PaidHost()
    source = host.storages["incoming"]
    source.rows = [{"email": "first@example.test"}, {"email": "second@example.test"}]
    original_get = source.get
    original_list = source.list_items
    elapsed = 0.0

    async def advance(seconds):
        nonlocal elapsed
        elapsed += max(0, seconds)
        assert elapsed <= 30, "Retry must have a finite time limit"

    def lagging():
        return settle_after is None or elapsed < settle_after

    async def metadata():
        meta = await original_get()
        if lagging():
            meta.item_count = advertised
        return meta

    async def items(**kwargs):
        page = await original_list(**kwargs)
        # In the zero case even the page total is accurate. In the prefix
        # case a tail read is needed because both counters agree for a while.
        if lagging() and advertised:
            page.total = advertised
        return page

    monkeypatch.setattr(asyncio, "sleep", advance)
    source.get = metadata
    source.list_items = items
    request = {"action": role, "datasetId": "incoming"}
    if role == "crm":
        request = {
            "action": "compare",
            "csvText": "email\nsecond@example.test\n",
            "crmDatasets": ["incoming"],
            "exclusions": [{"id": "incoming", "allowEmpty": advertised == 0}],
        }
    return host, request


@pytest.mark.parametrize("role", ["preview", "compare", "crm"])
@pytest.mark.parametrize("advertised", [0, 1])
async def test_persistent_count_mismatch_holds_before_charging_or_publication(
    monkeypatch, tmp_path, role, advertised
):
    host, request = _fixture(monkeypatch, role, advertised, settle_after=None)
    with pytest.raises(ValueError):
        await execute(host, tmp_path, request)
    assert not host.calls
    assert not host.storages["output"].writes
    summary = host.storages["report"].records["SUMMARY"]
    assert summary["status"] == "HELD"
    assert summary["delivered"] == 0


@pytest.mark.parametrize("role", ["preview", "compare", "crm"])
@pytest.mark.parametrize("advertised", [0, 1])
async def test_counter_lag_resolves_before_estimate_scan_or_crm_exclusion(
    monkeypatch, tmp_path, role, advertised
):
    host, request = _fixture(monkeypatch, role, advertised, settle_after=5.0)
    result = await execute(host, tmp_path, request)
    if role == "preview":
        assert result["status"] == "PREVIEW"
        assert result["supplierRows"] == 2
        assert Decimal(result["minimumScanUsd"]) == Decimal("0.000020")
        assert Decimal(result["maximumChargeUsd"]) == Decimal("0.000460")
        assert not host.calls and not host.storages["output"].writes
    elif role == "compare":
        assert result["status"] == "COMPLETE"
        assert result["scanned"] == result["delivered"] == 2
        assert host.counts == {"source-row": 2, "new-lead": 2}
        assert len(host.storages["output"].rows) == 2
        assert len(host.calls) == 2
    else:
        assert result["status"] == "COMPLETE"
        assert result["scanned"] == result["dispositions"]["crm"] == 1
        assert result["delivered"] == 0
        assert host.counts == {"source-row": 1}
        assert len(host.calls) == 1
        assert not host.storages["output"].writes
