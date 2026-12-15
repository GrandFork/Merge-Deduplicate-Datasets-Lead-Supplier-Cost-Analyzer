import json

import pytest

from lead_audit.delivery import digest, encoded
from tools.reconcile_hosted import main, reconcile

ROWS: list[dict] = [{"name": "Zoë", "id": 1}, {"name": "Private", "id": 2}, {"id": 3}]


def run(scans=4, leads=3, status="SUCCEEDED"):
    return {
        "id": "private-run",
        "userId": "private-account",
        "actId": "private-actor",
        "status": status,
        "chargedEventCounts": {"source-row": scans, "new-lead": leads},
    }


def record(event="new-lead", offset=0, count=3, phase="CONFIRMED", **changes):
    checksum = digest(encoded(ROWS[offset : offset + count])) if event == "new-lead" else "a" * 64
    fields = {
        "account": "private-account",
        "actorId": "private-actor",
        "runId": "private-run",
        "operationId": "private-run",
        "event": event,
        "offset": offset,
        "count": count,
        "sha256": checksum,
        **changes,
    }
    return {f"BILLING-{event}-{offset}": {**fields, "key": digest(encoded(fields)), "phase": phase}}


def test_verified_ranges_in_offset_order(tmp_path, capsys):
    journal = record(offset=1, count=2) | record(count=1) | record("source-row", count=4)
    paths = [tmp_path / name for name in ("run.json", "journal.json", "dataset.ndjson")]
    paths[0].write_text(json.dumps({"data": run()}))
    paths[1].write_text(json.dumps(journal))
    paths[2].write_text("\n".join(map(json.dumps, ROWS)))
    before = [path.read_bytes() for path in paths]
    assert main(list(map(str, paths))) == 0
    output = capsys.readouterr()
    assert "private" not in output.out.lower() and not output.err
    report = json.loads(output.out)
    assert report["status"] == "MATCHED"
    assert report["confirmed"] == {"source-row": 4, "new-lead": 3, "totalUsd": "0.00070"}
    assert report["verifiedRows"] == report["datasetRows"] == 3
    assert [path.read_bytes() for path in paths] == before


@pytest.mark.parametrize(
    "actual,issue,missing,held",
    [
        (1, "charge_unresolved", 2, 0),
        (2, "partial_charge", 1, 1),
        (3, "possible_lost_ack", 0, 2),
        (4, "excess_charge", 0, 3),
    ],
)
def test_never_assume_a_pending_charge_can_be_retried(actual, issue, missing, held):
    journal = record(count=1) | record(offset=1, count=2, phase="CHARGING")
    result = reconcile(run(0, actual, "FAILED"), journal, iter(ROWS))
    assert result["status"] == "HELD"
    assert issue in result["reasons"]
    assert result["confirmed"]["new-lead"] == 1
    assert result["missing"]["new-lead"] == missing
    assert result["held"]["new-lead"] == held


@pytest.mark.parametrize("rows", [[], ROWS[:1], ROWS])
def test_unverified_append_is_held_even_if_present(rows):
    result = reconcile(run(0, 0), record(phase="APPENDING"), iter(rows))
    assert result["status"] == "HELD"
    assert result["datasetRows"] == len(rows)
    assert result["missing"]["new-lead"] == 3


@pytest.mark.parametrize("rows", [ROWS[:2], ROWS[::-1], ROWS + [{"id": 4}], [{"id": 9}, *ROWS[1:]]])
def test_missing_altered_reordered_or_extra_output_blocks_reconciliation(rows):
    result = reconcile(run(0), record(), iter(rows))
    assert result["status"] == "HELD"
    if len(rows) <= len(ROWS):
        assert result["verifiedRows"] == 0
        assert result["held"]["new-lead"] == 3


@pytest.mark.parametrize(
    "journal",
    [
        record(account="another"),
        record(actorId="another"),
        record(runId="another"),
        record(operationId="another"),
        record(offset=1, count=2),
        record(count=2) | record(offset=1, count=2),
        record(count=1, phase="CHARGING") | record(offset=1, count=2),
        record("source-row", count=4, phase="CHARGING") | record(),
        record("source-row", count=4, phase="APPENDING"),
        record("source-row", count=2) | record("source-row", offset=2, count=2),
        record(phase="UNKNOWN"),
        record(count=True),
        record(count=0),
        record("source-row", count=4, sha256="bad"),
        {"wrong": record()["BILLING-new-lead-0"]},
        {"BILLING-new-lead-0": {**record()["BILLING-new-lead-0"], "key": "x"}},
        {},
    ],
)
def test_untrustworthy_journals_cannot_be_reconciled(journal):
    result = reconcile(run(0), journal, iter(ROWS))
    assert result["status"] == "HELD" and "private" not in str(result)
    assert "invalid_journal" in result["reasons"]


@pytest.mark.parametrize("counts", [None, {"new-lead": True}, {"new-lead": -1}, {"other": 3}])
def test_missing_and_invalid_totals_are_not_zero(counts):
    result = reconcile({**run(), "chargedEventCounts": counts}, record(), iter(ROWS))
    assert result["status"] == "HELD" and "confirmed" not in result


def test_scan_only_failed_run_and_stale_counts():
    journal = record("source-row", count=4)
    snapshot = {**run(), "chargedEventCounts": {"source-row": 4}}
    assert reconcile(snapshot, journal, iter([]))["status"] == "MATCHED"
    for evidence in (run(4, 0, "FAILED"), run(3, 0), run(4, 0, "RUNNING")):
        assert reconcile(evidence, journal, iter([]))["status"] == "HELD"


def test_lost_scan_ack_is_never_counted_as_confirmed():
    result = reconcile(run(4, 0), record("source-row", count=4, phase="CHARGING"), iter([]))
    assert result["status"] == "HELD" and "possible_lost_ack" in result["reasons"]
    assert result["held"]["totalUsd"] == "0.00004"
    assert result["confirmed"]["source-row"] == 0


@pytest.mark.parametrize("bad", ['{"secret":1,"secret":2}', "secret", "null", '{"secret":NaN}'])
def test_invalid_input_does_not_leak_private_values_or_paths(tmp_path, capsys, bad):
    paths = [tmp_path / f"secret-{i}" for i in range(3)]
    for path, payload in zip(paths, [json.dumps(run(0)), json.dumps(record()), bad]):
        path.write_text(payload)
    for _ in range(2):
        assert main(list(map(str, paths))) != 0
        output = capsys.readouterr()
        assert "secret" not in output.out and not output.err
        assert json.loads(output.out)["status"] == "HELD"
        paths[2].unlink(missing_ok=True)


@pytest.mark.parametrize(
    "accounted",
    [
        None,
        {},
        {"source-row": 4, "new-lead": 1},
        {"source-row": 4, "new-lead": 4},
        {"source-row": 4, "new-lead": 3, "unexpected": 0},
        {"source-row": 4, "new-lead": 3.0},
    ],
)
def test_disputed_platform_accounting_keeps_acknowledged_batches_held(accounted):
    snapshot = {**run(), "accountedChargedEventCounts": accounted}
    journal = record() | record("source-row", count=4)
    report = reconcile(snapshot, journal, iter(ROWS))
    assert report["status"] == "HELD"
    assert report["reasons"] == ["accounting_unresolved"]
    assert report["verifiedRows"] == 3


def test_agreeing_platform_counts_allow_omitted_zero_leads():
    snapshot = {**run(4, 0), "accountedChargedEventCounts": {"source-row": 4}}
    report = reconcile(snapshot, record("source-row", count=4), iter([]))
    assert report["status"] == "MATCHED"
