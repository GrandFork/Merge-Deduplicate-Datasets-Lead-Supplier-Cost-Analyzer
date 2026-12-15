"""Exercise the complete hosted path without placing any live charges."""

from decimal import Decimal

import pytest

from lead_audit import platform as sdk
from lead_audit.delivery import charges
from tests.test_meter import PaidHost
from tests.test_platform import EVENT

RAW = {
    "action": "compare",
    "csvText": "name,email\nAva,ava@example.test\nBen,ben@example.test\nAva,ava@example.test\nCy,cy@example.test\nBen,ben@example.test\n",
    "maxChargeUsd": "0.01",
}


async def execute(host, path, request=RAW):
    return await sdk.execute(host, host.cfg, request, path, charge=host.charge)


async def test_only_verified_output_is_charged(tmp_path):
    host = PaidHost(cap="0.000710")
    output = host.storages["output"]
    records = host.storages["report"].records
    push, charge = output.push_items, host.charge

    async def append(items):
        assert records["BILLING-new-lead-0"]["phase"] == "APPENDING"
        assert host.counts == {"source-row": 5}
        assert "REPORT.xlsx" not in records
        await push(items)

    async def send(event_name, **kw):
        if event_name == "new-lead":
            assert len(output.rows) == 3 and (0, 4) in output.reads
            assert "SUMMARY" not in records
        return await charge(event_name, **kw)

    output.push_items = append
    host.charge = send
    result = await execute(host, tmp_path)
    assert result == records["SUMMARY"]
    assert result["status"] == "COMPLETE" and result["simulated"] is False
    assert result["charges"] == result["combinedCharges"] == charges(5, 3)
    assert Decimal(result["charges"]["totalUsd"]) == Decimal("0.000710")
    assert host.counts == {"source-row": 5, "new-lead": 3}
    assert records["BILLING-new-lead-0"]["phase"] == "CONFIRMED"
    assert "REPORT.xlsx" in records
    with pytest.raises(ValueError):
        await execute(host, tmp_path / "migration")
    assert len(host.calls) == 2 and len(output.rows) == 3


@pytest.mark.parametrize(
    "cap,scanned", [("0", 0), ("0.000049", 0), ("0.000050", 5), ("0.000709", 5)]
)
@pytest.mark.parametrize("customer", [True, False])
async def test_lower_cap_never_releases_partial_rows(tmp_path, cap, scanned, customer):
    host = PaidHost(cap="0.01" if customer else cap)
    with pytest.raises(ValueError, match="budget"):
        await execute(host, tmp_path, dict(RAW, maxChargeUsd=cap if customer else "0.01"))
    records = host.storages["report"].records
    summary = records["SUMMARY"]
    assert summary["status"] == "HELD" and summary["delivered"] == 0
    assert summary["reasonCode"] == "BUDGET_EXCEEDED" and not summary["billingUncertain"]
    assert summary["charges"] == charges(scanned) and not summary["simulated"]
    assert "REPORT.xlsx" not in records and not host.storages["output"].writes
    assert host.counts == ({"source-row": scanned} if scanned else {})


@pytest.mark.parametrize("paid", [True, False])
async def test_demo_and_preview_never_bill(tmp_path, paid):
    host = PaidHost(cap="0")
    if not paid:
        host.cfg.actor_pricing_info = None
    result = await execute(host, tmp_path, {"action": "demo"})
    assert result["scanned"] == 11 and result["delivered"] == 3
    assert result["simulated"] is (not paid)
    assert result["charges"] == result["combinedCharges"] == charges()
    host.next_run("preview")
    preview = await execute(
        host, tmp_path / "preview", {"action": "preview", "datasetId": "incoming"}
    )
    assert preview["status"] == "PREVIEW" and preview["charges"] == charges()
    assert not host.calls


async def test_no_delivery_fee_for_bad_readback(tmp_path):
    host = PaidHost()
    output = host.storages["output"]
    append = output.push_items

    async def damaged(items):
        await append(items)
        output.rows[0]["leadId"] = "changed"

    output.push_items = damaged
    with pytest.raises(ValueError, match="append"):
        await execute(host, tmp_path)
    records = host.storages["report"].records
    assert "REPORT.xlsx" not in records
    assert records["BILLING-new-lead-0"]["phase"] == "APPENDING"
    assert records["SUMMARY"]["charges"] == charges(5)
    assert records["SUMMARY"]["status"] == "HELD"
    assert len(host.calls) == 1


@pytest.mark.parametrize("issue", ["lost", "partial"])
async def test_stopped_charge_reports_observed_counts_only(tmp_path, issue):
    host = PaidHost()
    send = host.charge

    async def charge(event_name, **kwargs):
        if event_name == "new-lead":
            host.issue = issue
        return await send(event_name, **kwargs)

    host.charge = charge
    with pytest.raises(ValueError):
        await execute(host, tmp_path)
    summary = host.storages["report"].records["SUMMARY"]
    assert summary["status"] == "HELD" and summary["billingUncertain"]
    assert summary["charges"] == charges(5, 3 if issue == "lost" else 2)
    assert len(host.calls) == 2
    assert "REPORT.xlsx" not in host.storages["report"].records


async def test_paid_stage_and_replay_then_finalize(tmp_path, monkeypatch):
    monkeypatch.setenv("LEAD_AUDIT_PRIVATE_STATE", "1")
    host = PaidHost()
    group = {"id": "daily", "expected": ["one"], "firstWindow": "2026-12-12"}
    common = {"group": group, "history": {"scope": "t1"}}
    stage = {
        **common,
        "action": "stage",
        "datasetId": "incoming",
        "suppliers": [{"id": "one"}],
        "group": {**group, "window": "2026-12-12"},
        "batchId": "manual",
    }
    first = await execute(host, tmp_path, {**stage, "history": {"scope": "t1", "initialize": True}})
    assert first["status"] == "STAGED" and first["charges"] == charges(1)
    host.next_run("replay")
    replay = await execute(host, tmp_path / "again", stage)
    assert replay["status"] == "REPLAY" and not host.counts
    host.next_run("final")
    result = await execute(host, tmp_path / "final", {**common, "action": "finalize"})
    assert result["status"] == "COMPLETE" and result["charges"] == charges(0, 1)
    assert result["combinedCharges"] == charges(1, 1)
    assert len(host.calls) == 2


async def test_previously_delivered_and_recognized_batches(tmp_path, monkeypatch):
    monkeypatch.setenv("LEAD_AUDIT_PRIVATE_STATE", "1")
    host = PaidHost()
    raw = {k: v for k, v in EVENT.items() if k != "payload"}
    raw["batchId"] = "one"
    first = await execute(
        host, tmp_path, {**raw, "history": {"scope": "contactList", "initialize": True}}
    )
    assert first["charges"] == charges(1, 1)
    host.next_run("replay")
    replay = await execute(host, tmp_path / "replay", raw)
    assert replay["status"] == "REPLAY" and not host.counts
    host.next_run("newbatch")
    second = await execute(host, tmp_path / "newbatch", {**raw, "batchId": "two"})
    assert second["charges"] == charges(1, 0)
    assert second["delivered"] == 0 and len(host.calls) == 3
