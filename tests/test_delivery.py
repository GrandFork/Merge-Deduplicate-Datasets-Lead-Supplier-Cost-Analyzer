"""End-to-end checks against a fresh local store, with interrupted I/O."""

import hashlib
import json
from dataclasses import replace
from pathlib import Path

import pytest

from lead_audit.app import run
from lead_audit.delivery import Ports, may_enrich, output_batches, recover


def example(tmp_path: Path, n=4):
    file = tmp_path / "supplier.jsonl"
    with file.open("w") as out:
        for i in range(n):
            print(json.dumps({"email": f"user{i}@example.test"}), file=out)
    cfg = {
        "datasetId": "src",
        "history": {"scope": "pilot", "initialize": True},
        "batchId": "first",
    }
    return cfg, Ports(tmp_path / "data", {"src": file}, run_id="delivery1")


def read_summary(p):
    return json.loads((p.root / "runs" / p.run_id / "SUMMARY.json").read_text())


def fail_at(moment):
    def interrupt(event):
        if event == moment:
            raise RuntimeError("simulated interruption")

    return interrupt


@pytest.mark.parametrize(
    "when",
    ["after_scan", "before_write", "after_append", "after_charge", "before_commit", "after_commit"],
)
async def test_interruption_and_rebuild(tmp_path, when):
    cfg, p = example(tmp_path, 1003)
    p.hook = fail_at(when)
    with pytest.raises(RuntimeError):
        await run(cfg, p)
    assert read_summary(p)["status"] in ("HELD", "INCOMPLETE")
    assert not may_enrich(read_summary(p), True)
    assert not list(p.root.rglob("*.sqlite"))
    p.hook = None
    result = await recover(p.run_id, p)
    assert result["status"] == "COMPLETE"
    assert result["charges"] == {"source-row": 1003, "new-lead": 1003, "totalUsd": "0.23069"}
    assert may_enrich(result, True) and not may_enrich(result, False)
    output = p.root / "runs" / p.run_id
    lines = (output / "dataset.jsonl").read_text().splitlines()
    assert (
        len(lines)
        == len({json.loads(line)["leadId"] for line in lines})
        == result["delivered"]
        == 1003
    )
    for f in result["manifest"]:
        assert f["sha256"] == hashlib.sha256((output / f["name"]).read_bytes()).hexdigest()
    replay = await run(cfg, replace(p, run_id="second"))
    assert replay["status"] == "REPLAY" and not replay["delivered"]
    assert replay["charges"]["new-lead"] == replay["charges"]["source-row"] == 0
    repeat = await run(dict(cfg, batchId="another"), replace(p, run_id="another"))
    assert repeat["status"] == "COMPLETE" and not repeat["delivered"]
    assert repeat["dispositions"]["history"] == 1003
    assert not may_enrich(repeat, True)


async def test_disallow_changed_inputs(tmp_path):
    cfg, p = example(tmp_path)
    await run(cfg, p)
    p.resources["src"].write_text('{"email":"other@example.test"}\n')
    with pytest.raises(ValueError):
        await run(cfg, replace(p, run_id="changed"))


async def test_refuse_unverified_tail_or_changed_source(tmp_path):
    cfg, p = example(tmp_path)
    p.hook = fail_at("after_append")
    with pytest.raises(RuntimeError):
        await run(cfg, p)
    p.hook = None
    target = p.root / "runs" / p.run_id / "dataset.jsonl"
    target.write_bytes(target.read_bytes()[:-10])
    with pytest.raises(ValueError):
        await recover(p.run_id, p)
    with pytest.raises(ValueError):
        await run(dict(cfg, batchId="conflict"), replace(p, run_id="conflict"))
    p.resources["src"].write_text('{"email":"new@example.test"}\n')
    with pytest.raises(ValueError):
        await recover(p.run_id, p)
    assert read_summary(p)["status"] == "HELD"


async def test_replace_and_quarantine(tmp_path):
    cfg, p = example(tmp_path, 1005)
    p.hook = fail_at("after_charge")
    with pytest.raises(RuntimeError):
        await run(cfg, p)
    other = replace(p, run_id="replaced", hook=None)
    with pytest.raises(ValueError):
        await recover(p.run_id, other)
    result = await recover(p.run_id, other, replace_output=True)
    assert result["status"] == "COMPLETE" and result["charges"]["new-lead"] == 1005
    assert result["delivered"] == 1005 and read_summary(p)["status"] == "HELD"
    assert (
        len((other.root / "runs" / "replaced" / "dataset.jsonl").read_text().splitlines()) == 1005
    )


async def test_manual_partial_closure_only_verified(tmp_path):
    cfg, p = example(tmp_path, 1002)
    p.hook = fail_at("after_charge")
    with pytest.raises(RuntimeError):
        await run(cfg, p)
    p.hook = None
    result = await recover(p.run_id, p, close_partial=p.run_id)
    assert result["status"] == "CLOSED_PARTIAL" and result["delivered"] == 1000
    assert not may_enrich(result, True)
    missing = (p.root / "runs" / p.run_id / "MISSING.csv").read_text().splitlines()
    assert len(missing) == 3
    fresh = await run(dict(cfg, batchId="next"), replace(p, run_id="later"))
    assert fresh["delivered"] == 2


async def test_budget_preflight_prevents_delivery(tmp_path):
    cfg, p = example(tmp_path)
    with pytest.raises(ValueError):
        await run(dict(cfg, maxChargeUsd="0.000040"), p)
    s = read_summary(p)
    assert (
        s["status"] == "HELD" and s["charges"]["source-row"] == 4 and s["charges"]["new-lead"] == 0
    )
    assert not (p.root / "runs" / p.run_id / "dataset.jsonl").exists()
    s = await recover(p.run_id, p, approved_cap="0.01")
    assert s["delivered"] == 4 and s["charges"]["source-row"] == 4


async def test_partial_charge_holds_even_on_restart(tmp_path):
    from lead_audit.billing import Simulated

    cfg, p = example(tmp_path)
    p.adapter = Simulated(limit={"new-lead": 2})
    with pytest.raises(ValueError):
        await run(cfg, p)
    assert read_summary(p)["charges"]["new-lead"] == 2
    p.adapter = None
    with pytest.raises(ValueError):
        await recover(p.run_id, p)
    assert read_summary(p)["status"] == "HELD"


def test_bytes_and_rows():
    def sample(n):
        return ({"name": "ø" * n} for _ in range(2001))

    groups = list(output_batches(sample(1)))
    assert [n for n, _ in groups] == [1000, 1000, 1]
    assert all(len(part) < 4_000_000 for _, part in output_batches(sample(2300)))
    with pytest.raises(ValueError):
        next(output_batches(sample(2_000_000)))


async def test_isolated_and_stateless(tmp_path):
    cfg, p = example(tmp_path)
    del cfg["history"]
    a, b = [await run(cfg, replace(p, run_id=r)) for r in ["one", "two"]]
    assert a["delivered"] == b["delivered"] == 4
    assert a["charges"] == b["charges"]
    assert a["manifest"] != b["manifest"]


async def test_unsafe_run_identifiers_rejected(tmp_path):
    cfg, p = example(tmp_path)
    with pytest.raises(ValueError):
        await run(cfg, replace(p, run_id="../oops"))


async def test_preview_and_purge_do_not_charge(tmp_path):
    cfg, p = example(tmp_path)
    s = await run(dict(cfg, action="preview"), p)
    assert s["status"] == "PREVIEW" and "user0" not in json.dumps(s)
    assert not (p.root / "state").exists()
    await run(cfg, replace(p, run_id="compare"))
    purge = await run(
        {"action": "purge", "history": {"scope": "pilot"}}, replace(p, run_id="purge")
    )
    assert purge["status"] == "PURGED" and purge["charges"]["source-row"] == 0


def test_raw_source_change_invalidates_batch_even_if_unused_column(tmp_path):
    from lead_audit.contracts import Snapshot, Spec
    from lead_audit.delivery import fingerprint

    original = Snapshot(
        "in",
        "A",
        1,
        "same-mapped-content",
        "raw-v1",
        "supplier",
        {"email": "email"},
        tmp_path / "in",
    )
    changed = replace(original, version="raw-v2")
    assert fingerprint(Spec({}), [original]) != fingerprint(Spec({}), [changed])


async def test_more_than_one_required_list(tmp_path):
    cfg, p = example(tmp_path, 4)
    for label, record in [("ex1", {"email": "user0@example.test"}), ("ex2", {"linkedin": "other"})]:
        path = tmp_path / (label + ".jsonl")
        path.write_text(json.dumps(record) + "\n")
        p.resources[label] = path
    cfg.update(crmDatasets=["ex1", "ex2"], exclusions=[{"id": "ex1"}, {"id": "ex2"}])
    result = await run(cfg, p)
    assert result["delivered"] == 0 and result["dispositions"]["crm"] == 1
    assert result["dispositions"]["review"] == 3 and result["crm"]["ex2"]["held"] == 3


async def test_uplink_callback_after_initialization(tmp_path):
    cfg, p = example(tmp_path)
    await run(cfg, p)
    event = {
        "payload": {
            "eventType": "ACTOR.RUN.SUCCEEDED",
            "resource": {
                "id": "event1",
                "actId": "upstream",
                "status": "SUCCEEDED",
                "defaultDatasetId": "src",
                "finishedAt": "2026-12-12T18:00:00Z",
            },
        },
        "history": {"scope": "pilot"},
    }
    result = await run(event, replace(p, run_id="callback"))
    assert result["status"] == "COMPLETE" and result["delivered"] == 0
    result = await run(event, replace(p, run_id="repeat"))
    assert result["status"] == "REPLAY" and not result["charges"]["source-row"]


async def test_charge_ceiling_is_not_extended_by_input(tmp_path):
    cfg, p = example(tmp_path)
    p.ceiling = "0.000001"
    with pytest.raises(ValueError, match="budget"):
        await run(dict(cfg, maxChargeUsd="100"), p)
    assert not read_summary(p)["charges"]["source-row"]
    later = await run(cfg, replace(p, run_id="next", ceiling=None))
    assert later["status"] == "COMPLETE" and later["delivered"] == 4


async def test_sealed_journal_is_bounded_and_has_no_inputs(tmp_path):
    cfg, p = example(tmp_path, 2021)
    await run(cfg, p)
    journal = p.journal(p.run_id)
    assert {path.name for path in journal.iterdir()} == {"lock", "done.json", "ranges.jsonl.gz"}
    import gzip

    with gzip.open(journal / "ranges.jsonl.gz", "rb") as history:
        body = history.read()
        entries = [json.loads(line) for line in body.splitlines()]
    assert len(entries) == 5
    assert sum(entry["rows"] for entry in entries if entry["key"].startswith("delivery-")) == 2021
    assert b"@example.test" not in body
    assert b"@example.test" not in (journal / "done.json").read_bytes()


async def test_rejected_validation_has_no_durable_settings(tmp_path):
    cfg, p = example(tmp_path)
    del cfg["history"]
    with pytest.raises(ValueError, match="budget"):
        await run(dict(cfg, maxChargeUsd="0"), p)
    assert not (p.journal(p.run_id) / "operation.json").exists()
    assert read_summary(p)["charges"]["source-row"] == 0


async def test_expired_journal_cleanup_leaves_delivery_alone(tmp_path):
    from datetime import timedelta

    cfg, p = example(tmp_path)
    await run(cfg, p)
    result = await run(
        {"action": "purge", "history": {"scope": "pilot"}},
        replace(p, run_id="sweep", now=p.now + timedelta(days=180)),
    )
    assert result["removed"]["journals"] == 1
    assert not p.journal(p.run_id).exists()
    assert (p.output / "dataset.jsonl").exists()
