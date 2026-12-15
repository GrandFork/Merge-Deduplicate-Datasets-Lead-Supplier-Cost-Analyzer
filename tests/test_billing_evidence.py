"""Reconcile the hosted adapter's own journal and dataset with an offline Apify double."""

import json
from decimal import Decimal

import pytest

from lead_audit.billing import Held
from tests.test_meter import PaidHost
from tests.test_paid_platform import execute
from tools.reconcile_hosted import main


@pytest.mark.parametrize(
    "issue,reason,paid,held,missing",
    [
        (None, None, 1003, 0, 0),
        ("lost", "possible_lost_ack", 1003, 3, 0),
        ("partial", "partial_charge", 1002, 2, 1),
    ],
)
async def test_reconcile_metered_export(tmp_path, capsys, issue, reason, paid, held, missing):
    host = PaidHost(cap="0.230690")
    host.storages["incoming"].rows = [
        {"email": f"person{i}@example.test", "name": f"Zoë {i}"} for i in range(1003)
    ]
    send = host.charge

    async def charge(event_name, **kwargs):
        if host.counts.get("new-lead") == 1000:
            host.issue = issue
        return await send(event_name, **kwargs)

    host.charge = charge
    request = {"datasetId": "incoming"}
    if issue:
        with pytest.raises(Held):
            await execute(host, tmp_path / "work", request)
    else:
        await execute(host, tmp_path / "work", request)

    records = host.storages["report"].records
    output = host.storages["output"]
    summary = records["SUMMARY"]
    assert summary["status"] == ("HELD" if issue else "COMPLETE")
    assert summary["delivered"] == (0 if issue else 1003)
    assert output.writes == [1000, 3]
    assert [(event, n) for event, n, _ in host.calls] == [
        ("source-row", 1003),
        ("new-lead", 1000),
        ("new-lead", 3),
    ]

    # The in-process run API reports RUNNING. Supply the simulated terminal status
    # and otherwise export the unmodified evidence from the three independent stores.
    snapshot = await host.run(host.cfg.actor_run_id).get()
    run = {
        "id": snapshot.id,
        "userId": snapshot.user_id,
        "actId": snapshot.act_id,
        "status": "FAILED" if issue else "SUCCEEDED",
        "chargedEventCounts": snapshot.charged_event_counts,
    }
    journal = {k: v for k, v in records.items() if k.startswith("BILLING-")}
    paths = [tmp_path / name for name in ("run.json", "journal.json", "dataset.ndjson")]
    paths[0].write_text(json.dumps({"data": run}), encoding="utf-8")
    paths[1].write_text(json.dumps(journal), encoding="utf-8")
    paths[2].write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in output.rows), encoding="utf-8"
    )

    assert main(list(map(str, paths))) == (1 if issue else 0)
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == ("HELD" if issue else "MATCHED")
    assert report["reasons"] == ([reason, "run_not_successful"] if issue else [])
    assert report["datasetRows"] == report["verifiedRows"] == 1003
    assert report["charged"] == summary["charges"]
    assert report["charged"]["source-row"] == 1003
    assert report["charged"]["new-lead"] == paid
    assert report["confirmed"] == (summary["confirmedCharges"] if issue else summary["charges"])
    assert report["confirmed"]["new-lead"] == paid - held
    assert report["held"]["new-lead"] == held
    assert report["missing"]["new-lead"] == missing
    scan_fee = 1003 * Decimal("0.000010")
    lead_rate = Decimal("0.000220")
    assert Decimal(report["charged"]["totalUsd"]) == scan_fee + lead_rate * paid
    assert Decimal(report["confirmed"]["totalUsd"]) == scan_fee + lead_rate * (paid - held)
    assert Decimal(report["held"]["totalUsd"]) == lead_rate * held
    assert Decimal(report["missing"]["totalUsd"]) == lead_rate * missing
