"""Customer failures and receipts should give a usable next step without leaking inputs."""

import json
from decimal import Decimal
from pathlib import Path

import pytest

from tests.test_meter import PaidHost
from tests.test_paid_platform import RAW, execute


async def test_report_failure_retains_both_verified_and_releasable_counts(tmp_path):
    host = PaidHost()
    store = host.storages["report"]
    write = store.set_record

    async def fail_xlsx(key, *args, **kwargs):
        if key == "REPORT.xlsx":
            raise TimeoutError("secret-sentinel")
        await write(key, *args, **kwargs)

    store.set_record = fail_xlsx
    with pytest.raises(TimeoutError):
        await execute(host, tmp_path)
    hold = store.records["SUMMARY"]
    assert hold["status"] == "HELD" and hold["delivered"] == 0
    assert hold["verifiedDatasetRows"] == len(host.storages["output"].rows) == 3
    assert hold["confirmedCharges"]["new-lead"] == 3
    assert Decimal(hold["charges"]["totalUsd"]) == Decimal("0.00071")
    assert len(host.calls) == 2
    assert "secret-sentinel" not in str(hold)


@pytest.mark.parametrize(
    "input,advice",
    [
        ({"action": "demo", "csvText": RAW["csvText"]}, "demo"),
        ({"csvText": RAW["csvText"], "jsonText": "[]"}, "one source"),
        ({"csvText": RAW["csvText"], "exclusions": [{"csvText": "email\nbad-value\n"}]}, "CRM"),
        ({"csvText": RAW["csvText"], "exclusions": [{"csvText": "email\n"}]}, "empty"),
    ],
)
async def test_held_message_is_actionable_and_safe(tmp_path, input, advice):
    host = PaidHost()
    with pytest.raises(ValueError):
        await execute(host, tmp_path, input)
    hold = host.storages["report"].records["SUMMARY"]
    assert not host.calls
    assert advice in hold["message"] and "ValueError" not in hold["message"]
    assert "bad-value" not in str(hold) and "@example.test" not in str(hold)


def test_visible_inputs_do_not_promise_disabled_callbacks():
    fields = json.loads(Path(".actor/input_schema.json").read_text())["properties"]
    assert "connect a successful upstream run" not in fields["datasetId"]["description"]
    assert "Unavailable" in fields["payload"]["description"]


async def test_oversize_aggregate_can_be_held_after_a_scan_and_includes_remedy(tmp_path):
    host = PaidHost()
    csv = "email,body\n" + ("a@example.test," + ("x" * 7600) + "\n") * 522
    assert len(csv.encode()) < 4_000_000
    with pytest.raises(ValueError):
        await execute(host, tmp_path, {"csvText": csv, "action": "compare"})
    hold = host.storages["report"].records["SUMMARY"]
    assert host.counts == {"source-row": 522}
    assert not host.storages["output"].rows
    assert "custom fields" in hold["message"].lower()
