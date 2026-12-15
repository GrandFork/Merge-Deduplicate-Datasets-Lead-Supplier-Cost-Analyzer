"""Synthetic UTC window scenarios. The test sink stands in for paid delivery."""

import json
import os
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

import pytest

from lead_audit import billing, windows
from lead_audit.app import run
from lead_audit.contracts import Snapshot, Spec
from lead_audit.delivery import Ports, may_enrich, recover

DAY = "2026-12-09"
NEXT = "2026-12-10"


@pytest.fixture
def ports(tmp_path: Path):
    return Ports(
        root=tmp_path,
        run_id="local1",
        now=datetime(2026, 12, 11, 0, 15, tzinfo=UTC),
        account="local",
        resources={},
    )


def spec(window=DAY, **fields):
    return Spec(
        {
            "action": "finalize",
            "history": {"scope": "campaign"},
            "group": {
                "id": "daily",
                "expected": ["B", "A"],
                "firstWindow": DAY,
                **({"window": window} if window else {}),
            },
            **fields,
        }
    )


def incoming(
    ports,
    supplier="A",
    delivery="run1",
    *,
    window=DAY,
    content=b'{"email":"a@example.test"}\n',
    **raw,
):
    source = "ds-" + supplier + "-" + delivery
    path = ports.root / source
    path.write_bytes(content)
    snap = Snapshot(
        source,
        supplier,
        content.count(b"\n"),
        sha256(content).hexdigest(),
        "version1",
        "supplier",
        {"email": "email"},
        path,
    )
    raw.setdefault("history", {"scope": "campaign", "initialize": True})
    settings = spec(
        window,
        action="stage",
        batchId=delivery,
        suppliers=[{"id": supplier, "label": supplier, "sources": [{"id": source}]}],
        **raw,
    )
    return settings, snap, ports


async def sink(spec, snapshots, ports, *, staged):
    assert staged
    return {
        "status": "COMPLETE",
        "batchId": spec.batch_id,
        "window": spec.raw["group"]["window"],
        "suppliers": spec.suppliers,
        "rows": [s.path.read_bytes() for s in snapshots],
        "scanned": spec.raw["_stagedRows"],
    }


async def test_both_orders_restore_same_inputs_without_upstream_access(ports):
    results = []
    base = ports.root
    for order in ("AB", "BA"):
        ports.root = base / order
        ports.root.mkdir()
        for supplier in order:
            settings, snap, _ = incoming(
                ports,
                supplier,
                content=(b'{"email":"a@example.test"}\n' if supplier == "A" else b""),
            )
            first = await windows.stage(settings, snap, ports)
            assert first["status"] == "STAGED" and first["delivered"] == 0
            assert first["charges"]["source-row"] == (1 if supplier == "A" else 0)
            replay = await windows.stage(settings, snap, ports)
            assert replay["status"] == "REPLAY" and replay["charges"]["source-row"] == 0
            snap.path.unlink()
        result = await windows.finalize(spec(), ports, compare=sink)
        assert result["status"] == "COMPLETE"
        assert result["rows"] == [b'{"email":"a@example.test"}\n', b""]
        assert result["scanned"] == 1
        results.append(result)
        assert (await windows.finalize(spec(), ports, compare=sink))["status"] == "REPLAY"
        late = await windows.stage(*incoming(ports, delivery="late"))
        assert late["status"] == "HELD" and late["charges"]["source-row"] == 0
        assert not any(
            b"a@example.test" in f.read_bytes()
            for f in (ports.root / "state").rglob("*")
            if f.is_file()
        )
    assert results[0] == results[1]


async def test_utc_completion_including_midnight_and_earliest_gap(ports):
    previous = incoming(
        ports, window=None, finishedAt="2026-12-10T00:59:59+01:00", upstreamRunId="up1"
    )
    receipt = await windows.stage(*previous)
    assert receipt["window"] == DAY and receipt["deliveryId"] == "up1"
    midnight = incoming(ports, window=None, finishedAt="2026-12-10T00:00:00Z", upstreamRunId="up2")
    assert (await windows.stage(*midnight))["window"] == NEXT
    await windows.stage(*incoming(ports, "B", "second", window=NEXT))
    waiting = await windows.finalize(spec(None), ports, compare=sink)
    assert (waiting["status"], waiting["window"], waiting["missing"]) == ("WAITING", DAY, ["B"])
    assert (await windows.finalize(spec(NEXT), ports, compare=sink))["status"] == "WAITING"
    await windows.stage(*incoming(ports, "B", "late"))
    assert (await windows.finalize(spec(None), ports, compare=sink))["window"] == DAY
    assert (await windows.finalize(spec(None), ports, compare=sink))["window"] == NEXT
    assert (await windows.finalize(spec(None), ports, compare=sink))["status"] == "WAITING"


async def test_open_day_never_freezes_early(ports):
    ports.now = datetime(2026, 12, 9, 23, 59, tzinfo=UTC)
    for supplier in "AB":
        await windows.stage(*incoming(ports, supplier))
    assert (await windows.finalize(spec(), ports, compare=sink))["status"] == "WAITING"
    ports.now += timedelta(minutes=16)
    assert (await windows.finalize(spec(None), ports, compare=sink))["status"] == "COMPLETE"


def resolution(action, **choices):
    request = spec()
    request.raw["group"]["resolution"] = {
        "action": action,
        "window": DAY,
        "groupId": "daily",
        **choices,
    }
    return request


async def test_skip_names_exact_day_and_group_without_delivering(ports):
    for name, value in (("window", NEXT), ("groupId", "other")):
        with pytest.raises(ValueError):
            await windows.finalize(resolution("skip", **{name: value}), ports, compare=sink)
    receipt = await windows.finalize(resolution("skip"), ports, compare=sink)
    assert (receipt["status"], receipt["delivered"]) == ("SKIPPED", 0)
    assert (await windows.finalize(spec(None), ports, compare=sink))["window"] == NEXT
    assert (await windows.stage(*incoming(ports)))["status"] == "HELD"


async def test_dispute_requires_explicit_choice_retains_all_scan_costs(ports):
    await windows.stage(*incoming(ports))
    await windows.stage(*incoming(ports, "B"))
    newer = b'{"email":"different@example.test"}\n'
    dispute = await windows.stage(*incoming(ports, delivery="other", content=newer))
    assert dispute["status"] == "HELD"
    blocked = await windows.finalize(spec(), ports, compare=sink)
    assert blocked["status"] == "HELD" and blocked["conflicts"] == {"A": ["other", "run1"]}
    with pytest.raises(ValueError):
        await windows.finalize(
            resolution("select", supplierId="A", deliveryId="absent"), ports, compare=sink
        )
    prices = resolution("select", supplierId="A", deliveryId="other")
    prices.raw["suppliers"] = [{"id": "A", "spendUsd": "12.50", "period": DAY}]
    result = await windows.finalize(prices, ports, compare=sink)
    assert result["rows"][0] == newer and result["scanned"] == 3
    assert result["suppliers"][0]["spendUsd"] == "12.50"


async def test_freeze_precedes_compare_and_blocks_competing_input(ports):
    for supplier in "AB":
        await windows.stage(*incoming(ports, supplier))

    async def interrupt(*args, **kwargs):
        raise RuntimeError("forced interruption")

    with pytest.raises(RuntimeError):
        await windows.finalize(spec(), ports, compare=interrupt)
    late = await windows.stage(*incoming(ports, delivery="another"))
    assert late["status"] == "HELD" and late["charges"]["source-row"] == 0
    assert (await windows.finalize(resolution("skip"), ports, compare=sink))["status"] == "HELD"
    changed = spec(suppliers=[{"id": "A", "spendUsd": "1"}])
    with pytest.raises(ValueError):
        await windows.finalize(changed, ports, compare=sink)
    assert (await windows.finalize(spec(), ports, compare=sink))["scanned"] == 2


async def test_sweep_after_seven_days_preserves_gap_and_paid_scans(ports):
    await windows.stage(*incoming(ports))
    ports.now += timedelta(days=7, seconds=-1)
    assert (await windows.purge_group(spec(action="purge"), ports))["staged"]["stagedRemoved"] == 0
    ports.now += timedelta(seconds=1)
    another = spec(action="purge", history={"scope": "another"})
    with pytest.raises(ValueError):
        await windows.purge_group(another, ports)
    assert (await windows.purge_group(spec(action="purge"), ports))["staged"]["stagedRemoved"] == 1
    await windows.stage(*incoming(ports, "B"))
    stopped = await windows.finalize(spec(), ports, compare=sink)
    assert stopped["status"] != "COMPLETE" and stopped["expired"] == ["A"]
    await windows.stage(*incoming(ports, delivery="replacement"))
    assert (await windows.finalize(spec(), ports, compare=sink))["scanned"] == 3


async def test_group_fingerprint_history_and_delivery_guards(ports):
    bad = incoming(ports)
    bad[0].raw.pop("history")
    with pytest.raises(ValueError):
        await windows.stage(*bad)
    await windows.stage(*incoming(ports))
    with pytest.raises(ValueError):
        await windows.stage(*incoming(ports, content=b""))
    with pytest.raises(ValueError):
        await windows.stage(*incoming(ports, window=NEXT))
    different = spec()
    different.raw["group"]["expected"] = ["A"]
    with pytest.raises(ValueError):
        await windows.finalize(different, ports, compare=sink)
    with pytest.raises(ValueError):
        await windows.stage(*incoming(ports, "unknown"))
    isolated = spec(history={"scope": "separate"})
    assert (await windows.finalize(isolated, ports, compare=sink))["missing"] == ["A", "B"]


async def test_corrupt_input_cannot_be_acknowledged_or_billed(ports):
    settings, snapshot, _ = incoming(ports)
    snapshot.path.write_bytes(b"{}\n")
    with pytest.raises(ValueError):
        await windows.stage(settings, snapshot, ports)
    assert (await windows.finalize(spec(), ports, compare=sink))["missing"] == ["A", "B"]


async def test_group_recovery_restores_frozen_inputs_and_charges_once(ports):
    for supplier in "AB":
        selected = supplier + "_data"
        path = ports.root / (selected + ".jsonl")
        path.write_text(
            '{"email":"shared@example.test"}\n'
            + json.dumps({"email": supplier.lower() + "@example.test"})
            + "\n"
        )
        config = spec(
            action="stage",
            batchId="manual-" + supplier,
            datasetId=selected,
            suppliers=[{"id": supplier}],
            history={"scope": "campaign", "initialize": supplier == "A"},
        )
        staged = await run(
            config.raw, replace(ports, run_id="stage-" + supplier, resources={selected: path})
        )
        assert staged["status"] == "STAGED" and staged["charges"]["source-row"] == 2
        assert not may_enrich(staged, True)
        path.unlink()
    crm = ports.root / "crm.jsonl"
    crm.write_text('{"email":"b@example.test"}\n')
    ports.resources["crm"] = crm
    os.utime(crm, (ports.now.timestamp(),) * 2)
    config = spec(crmDatasets=["crm"], exclusions=[{"id": "crm"}])

    def crash(event):
        if event == "after_append":
            raise RuntimeError("stop after grouped delivery")

    with pytest.raises(RuntimeError, match="stop after grouped delivery"):
        await run(config.raw, replace(ports, hook=crash))
    complete = await recover(ports.run_id, ports)
    assert complete["window"] == DAY and complete["delivered"] == 2 and may_enrich(complete, True)
    assert complete["charges"]["source-row"] == 0
    assert complete["combinedCharges"] == {"source-row": 4, "new-lead": 2, "totalUsd": "0.00048"}
    assert len((ports.output / "dataset.jsonl").read_text().splitlines()) == 2
    replay = await run(config.raw, replace(ports, run_id="replay"))
    assert replay["status"] == "REPLAY" and replay["charges"]["new-lead"] == 0


async def test_persisted_corruption_holds_exact_supplier(ports):
    for supplier in "AB":
        await windows.stage(*incoming(ports, supplier))
    database = next((ports.root / "state" / "windows").rglob("staging.db"))
    with closing(sqlite3.connect(database)) as db, db:
        db.execute(
            "UPDATE chunks SET body=x'ff' WHERE op IN "
            "(SELECT op FROM deliveries WHERE supplier='B')"
        )
    stopped = await windows.finalize(spec(), ports, compare=sink)
    assert stopped["status"] == "HELD" and stopped["corrupt"] == ["B"]
    database.write_bytes(b"")
    with pytest.raises(ValueError):
        await windows.finalize(spec(), ports, compare=sink)


async def test_expiry_does_not_choose_between_disputed_inputs(ports):
    await windows.stage(*incoming(ports))
    ports.now += timedelta(days=3)
    await windows.stage(*incoming(ports, delivery="second"))
    await windows.stage(*incoming(ports, "B"))
    ports.now += timedelta(days=4)
    held = await windows.finalize(spec(), ports, compare=sink)
    assert held["conflicts"] == {"A": ["second"]}
    choice = resolution("select", supplierId="A", deliveryId="second")
    assert (await windows.finalize(choice, ports, compare=sink))["scanned"] == 3


async def test_lost_ack_never_makes_slot_ready_before_reconciliation(ports):
    class Lost(billing.Simulated):
        def charge(self, *args, **kwargs):
            super().charge(*args, **kwargs)
            raise TimeoutError

    ports.adapter = Lost()
    with pytest.raises(billing.Held):
        await windows.stage(*incoming(ports))
    assert (await windows.finalize(spec(), ports, compare=sink))["pending"] == ["A"]
    ports.adapter = None
    ports.now += timedelta(minutes=5)
    resumed = await windows.stage(*incoming(ports))
    assert resumed["status"] == "STAGED" and resumed["charges"]["source-row"] == 0
    await windows.stage(*incoming(ports, "B"))
    assert (await windows.finalize(spec(), ports, compare=sink))["scanned"] == 2


async def test_partial_charge_is_still_unresolved_after_expiry(ports):
    ports.adapter = billing.Simulated(limit={"source-row": 1})
    with pytest.raises(billing.Held):
        await windows.stage(*incoming(ports, content=b"{}\n{}\n"))
    ports.adapter = None
    ports.now += timedelta(days=7)
    await windows.stage(*incoming(ports, delivery="second"))
    await windows.stage(*incoming(ports, "B"))
    result = await windows.finalize(spec(), ports, compare=sink)
    assert result["status"] == "HELD" and result["pending"] == ["A"]


async def test_immediate_cleanup_requires_exact_confirmation_and_group(ports):
    await windows.stage(*incoming(ports))
    wrong = spec(action="purge", confirmation="wrong")
    with pytest.raises(ValueError):
        await windows.purge_group(wrong, ports)
    other = spec(action="purge", confirmation="campaign", group={"id": "different"})
    with pytest.raises(ValueError):
        await windows.purge_group(other, ports)
    assert (await windows.finalize(spec(), ports, compare=sink))["missing"] == ["B"]
    confirmed = spec(action="purge", confirmation="campaign", group={"id": "daily"})
    assert (await windows.purge_group(confirmed, ports))["staged"]["stagedRemoved"] == 1
    assert (await windows.finalize(spec(), ports, compare=sink))["missing"] == ["A", "B"]


async def test_disk_limit_distinct_from_corrupt_snapshot(ports, monkeypatch):
    from lead_audit import sources

    for supplier in "AB":
        await windows.stage(*incoming(ports, supplier))
    monkeypatch.setattr(sources.shutil, "disk_usage", lambda *args: (10_000, 7_500, 2_500))
    with pytest.raises(ValueError, match="disk"):
        await windows.finalize(spec(), ports, compare=sink)


async def test_stage_held_summary_reports_exact_partial_charge(ports):
    path = ports.root / "two.jsonl"
    path.write_text('{"email":"a@example.test"}\n{"email":"b@example.test"}\n')
    config = spec(
        action="stage",
        datasetId="two",
        batchId="partial",
        history={"scope": "campaign", "initialize": True},
        suppliers=[{"id": "A"}],
    )
    ports.resources["two"] = path
    ports.adapter = billing.Simulated(limit={"source-row": 1})
    with pytest.raises(billing.Held):
        await run(config.raw, ports)
    held = json.loads((ports.output / "SUMMARY.json").read_text())
    assert held["status"] == "HELD" and not may_enrich(held, True)
    assert held["charges"] == {"source-row": 1, "new-lead": 0, "totalUsd": "0.00001"}


async def test_manual_stage_requires_explicit_first_use(ports):
    with pytest.raises(ValueError):
        await windows.stage(*incoming(ports, history={"scope": "campaign"}))


async def test_bad_crm_corrected_before_freeze(ports):
    for supplier in "AB":
        await windows.stage(*incoming(ports, supplier))
    config = spec(crmDatasets=["crm"], exclusions=[{"id": "crm"}])
    crm = ports.root / "crm.jsonl"
    ports.resources["crm"] = crm
    crm.write_text('{"email":"invalid"}\n')
    os.utime(crm, (ports.now.timestamp(),) * 2)
    with pytest.raises(ValueError):
        await run(config.raw, ports)
    crm.write_text('{"email":"a@example.test"}\n')
    os.utime(crm, (ports.now.timestamp(),) * 2)
    corrected = await run(config.raw, replace(ports, run_id="corrected"))
    assert corrected["status"] == "COMPLETE" and corrected["delivered"] == 0
    assert corrected["dispositions"]["crm"] == 2


@pytest.mark.parametrize("event", ["after_append", "after_commit"])
async def test_original_recoverable_after_later_finalizer_and_stage_expiry(ports, event):
    for supplier in "AB":
        await windows.stage(*incoming(ports, supplier))

    def crash(point):
        if point == event:
            raise RuntimeError("interrupted delivery")

    with pytest.raises(RuntimeError):
        await run(spec().raw, replace(ports, hook=crash))
    if event == "after_append":
        ports.now += timedelta(days=8)
    later = await run(spec().raw, replace(ports, run_id="later"))
    assert later["status"] == "HELD" and not may_enrich(later, True)
    with pytest.raises(ValueError):
        await windows.purge_group(spec(action="purge", confirmation="campaign"), ports)
    recovered = await recover(ports.run_id, ports)
    assert recovered["status"] == "COMPLETE" and recovered["delivered"] == 1
    assert recovered["combinedCharges"]["source-row"] == 2
    assert (await windows.finalize(spec(), ports))["status"] == "REPLAY"


async def test_purge_cannot_remove_history_before_owning_group(ports):
    from lead_audit import state

    scope = state.Scope.from_raw(ports.root / "state", spec().raw, ports.account, ports.now)
    for supplier in "AB":
        await windows.stage(*incoming(ports, supplier))

    async def in_flight(settings, snapshots, ports, *, staged):
        deletion = spec(action="purge", confirmation="campaign")
        with pytest.raises(ValueError, match="busy"):
            await windows.purge_group(deletion, ports)
        await state.ensure(scope)
        return await sink(settings, snapshots, ports, staged=staged)

    result = await windows.finalize(spec(), ports, compare=in_flight)
    assert result["status"] == "COMPLETE"
