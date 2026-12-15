"""Abrupt writer loss with synthetic rows and offline payment providers only."""

import asyncio
import json
import multiprocessing
import os
from dataclasses import replace
from datetime import timedelta

import pytest

from lead_audit import billing
from lead_audit.app import run
from lead_audit.delivery import charges, may_enrich, recover
from tests.test_delivery import example, read_summary
from tests.test_meter import PaidHost
from tests.test_paid_platform import execute
from tools.reconcile_hosted import reconcile

CRASH = 73


def _writer(cfg, ports, boundary):
    """Bypass exception handlers, lock cleanup and receipt acknowledgments."""

    def stop(event):
        if event == boundary:
            os._exit(CRASH)

    class Provider(billing.Simulated):
        def charge(self, db, run, key, batch):
            if batch.event == "new-lead":
                stop("before_provider")
                if boundary == "partial":
                    self.limit[batch.event] = batch.count - 1
            paid = super().charge(db, run, key, batch)
            if batch.event == "new-lead":
                stop("partial")
                stop("before_ack")
            return paid

    asyncio.run(run(cfg, replace(ports, hook=stop, adapter=Provider())))


@pytest.mark.parametrize(
    "boundary,paid,can_resume",
    [
        ("after_append", 0, True),
        ("before_provider", 0, False),
        ("partial", 999, False),
        ("before_ack", 1000, True),
        ("after_charge", 1000, True),
    ],
)
async def test_restart_after_process_exit(tmp_path, boundary, paid, can_resume):
    cfg, ports = example(tmp_path, 1003)
    cfg["maxChargeUsd"] = "0.230690"
    process = multiprocessing.get_context("spawn").Process(
        target=_writer, args=(cfg, ports, boundary)
    )
    process.start()
    try:
        process.join(timeout=30)
        assert process.exitcode == CRASH
    finally:
        if process.is_alive():
            process.kill()
            process.join()
        process.close()

    dataset = ports.output / "dataset.jsonl"
    prefix = dataset.read_bytes()
    assert len(prefix.splitlines()) == 1000
    assert read_summary(ports)["status"] == "INCOMPLETE"
    assert not may_enrich(read_summary(ports), True)
    ledger = billing.Ledger(ports.root / "state", ports.run_id)
    before = {"source-row": 1003, "new-lead": paid}
    assert ledger.counts() == before

    calls = []

    class Recorder(billing.Simulated):
        def charge(self, db, run, key, batch):
            calls.append((batch.event, batch.count))
            return super().charge(db, run, key, batch)

    restart = replace(ports, now=ports.now + timedelta(minutes=10), adapter=Recorder())
    if not can_resume:
        for _ in range(2):
            with pytest.raises(billing.Held):
                await recover(ports.run_id, restart)
            summary = read_summary(ports)
            assert summary["status"] == "HELD" and not may_enrich(summary, True)
            assert summary["charges"] == charges(1003, paid)
            assert ledger.counts() == before
            assert dataset.read_bytes() == prefix
            assert not calls
        return

    result = await recover(ports.run_id, restart)
    assert result["status"] == "COMPLETE" and may_enrich(result, True)
    assert result["diagnostics"]["recoveredRows"] == 1000
    assert result["charges"] == {"source-row": 1003, "new-lead": 1003, "totalUsd": "0.23069"}
    assert ledger.counts() == {"source-row": 1003, "new-lead": 1003}
    expected = [("new-lead", 3)] if paid else [("new-lead", 1000), ("new-lead", 3)]
    assert calls == expected
    final = dataset.read_bytes()
    assert final.startswith(prefix)
    rows = final.splitlines()
    assert (
        len({json.loads(row)["leadId"] for row in rows}) == len(rows) == result["delivered"] == 1003
    )
    replay = await run(cfg, replace(restart, run_id="replay"))
    assert replay["status"] == "REPLAY" and replay["charges"] == charges()
    assert replay["delivered"] == 0 and not may_enrich(replay, True)
    assert calls == expected and dataset.read_bytes() == final


@pytest.mark.parametrize(
    "boundary,phase,reason,paid",
    [
        ("append", "APPENDING", "append_unresolved", 1000),
        ("charge", "CHARGING", "charge_unresolved", 1000),
        ("ack", "CHARGING", "possible_lost_ack", 1003),
    ],
)
async def test_cancelled_hosted_writer_requires_review(
    tmp_path, monkeypatch, boundary, phase, reason, paid
):
    host = PaidHost()
    host.storages["incoming"].rows = [{"email": f"p{i}@example.test"} for i in range(1003)]
    output = host.storages["output"]
    records = host.storages["report"].records
    push, send = output.push_items, host.charge

    async def append(items):
        await push(items)
        if boundary == "append" and len(output.writes) == 2:
            raise asyncio.CancelledError

    async def charge(event_name, **kwargs):
        last = host.counts.get("new-lead") == 1000
        if last and boundary == "charge":
            raise asyncio.CancelledError
        receipt = await send(event_name, **kwargs)
        if last and boundary == "ack":
            raise asyncio.CancelledError
        return receipt

    request = {"datasetId": "incoming"}
    with monkeypatch.context() as patch:
        patch.setattr(output, "push_items", append)
        patch.setattr(host, "charge", charge)
        with pytest.raises(asyncio.CancelledError):
            await execute(host, tmp_path / "first", request)

    assert host.counts == {"source-row": 1003, "new-lead": paid}
    assert output.writes == [1000, 3]
    before = list(host.calls)
    with pytest.raises(ValueError, match="Existing publication"):
        await execute(host, tmp_path / "restart", request)

    assert "SUMMARY" not in records and "REPORT.xlsx" not in records
    assert output.writes == [1000, 3] and len({r["leadId"] for r in output.rows}) == 1003
    assert host.calls == before and len(host.calls) == (3 if boundary == "ack" else 2)
    journal = {k: v for k, v in records.items() if k.startswith("BILLING-")}
    assert journal["BILLING-new-lead-1000"]["phase"] == phase
    snapshot = await host.run(host.cfg.actor_run_id).get()
    exported = {
        "id": snapshot.id,
        "userId": snapshot.user_id,
        "actId": snapshot.act_id,
        "status": "ABORTED",
        "chargedEventCounts": snapshot.charged_event_counts,
    }
    report = reconcile(exported, journal, iter(output.rows))
    assert report["status"] == "HELD"
    assert report["reasons"] == [reason, "run_not_successful"]
    assert report["verifiedRows"] == report["datasetRows"] == 1003
    assert report["charged"] == charges(1003, paid)
    assert report["confirmed"] == charges(1003, 1000)
    assert report["held"] == charges(0, paid - 1000)
    assert report["missing"] == charges(0, 1003 - paid)
