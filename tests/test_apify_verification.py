"""Reproduce stale Apify counters without making live requests."""

import asyncio
import json
from pathlib import Path

import pytest

from lead_audit import platform as sdk
from tests.test_platform import Host, Storage


def supplier_b(host):
    source = Path(__file__).resolve().parents[1] / "examples" / "supplier-b.csv"
    host.storages["incoming"].records["supplier-b.csv"] = source.read_bytes()
    return {
        "action": "compare",
        "entity": "contact",
        "sourceStores": ["incoming"],
        "suppliers": [
            {
                "id": "B",
                "period": "2026-12",
                "spendUsd": "12",
                "sources": [{"id": "incoming/supplier-b.csv"}],
            }
        ],
    }


@pytest.mark.parametrize("lag", ["page", "metadata", "both", "missing_rows"])
async def test_supplier_b_stale_read_after_one_append(tmp_path, monkeypatch, lag):
    host = Host()
    output = host.storages["output"]
    pauses = []
    get = output.get
    listed = output.list_items

    async def sleep(seconds):
        if seconds > 0:
            pauses.append(seconds)

    async def metadata():
        value = await get()
        if output.rows and sum(pauses) < 5 and lag in {"metadata", "both"}:
            value.item_count = 0
        return value

    async def rows(**kwargs):
        page = await listed(**kwargs)
        if output.rows and sum(pauses) < 5 and lag in {"page", "both", "missing_rows"}:
            page.total = 0
            if lag == "missing_rows":
                page.items = []
                page.count = 0
        return page

    monkeypatch.setattr(asyncio, "sleep", sleep)
    output.get, output.list_items = metadata, rows
    result = await sdk.execute(host, host.cfg, supplier_b(host), tmp_path)
    assert 5 <= sum(pauses) < 10
    assert output.writes == [3]
    assert {x["name"] for x in output.rows} == {"Ben", "Dana", "Kim"}
    assert (result["status"], result["scanned"], result["delivered"]) == ("COMPLETE", 4, 3)
    assert result["dispositions"]["review"] == 1
    assert result["combinedCostPerLeadUsd"] == "4"
    assert host.storages["report"].records["SUMMARY"] == result


@pytest.mark.parametrize("problem", ["permanent", "mismatch", "excess", "access", "timeout"])
async def test_verify_never_reposts_or_releases_bad_output(tmp_path, monkeypatch, problem):
    host = Host()
    output = host.storages["output"]
    pauses = []
    listed = output.list_items
    push = output.push_items

    async def sleep(seconds):
        if seconds > 0:
            pauses.append(seconds)
            assert sum(pauses) < 10

    async def append(body):
        await push(body)
        if problem == "access":
            output.meta.general_access = "ANYONE_WITH_ID_CAN_READ"
        if problem == "timeout":
            raise TimeoutError("signed-url?token=secret")

    async def rows(**kwargs):
        page = await listed(**kwargs)
        if output.rows:
            if problem == "permanent":
                page.total = 0
            if problem == "excess":
                page.total += 1
            if problem == "mismatch":
                page.items[0]["name"] = "changed"
                page.total = 0
        return page

    monkeypatch.setattr(asyncio, "sleep", sleep)
    output.push_items, output.list_items = append, rows
    with pytest.raises((ValueError, TimeoutError)):
        await sdk.execute(host, host.cfg, supplier_b(host), tmp_path)
    assert output.writes == [3]
    held = host.storages["report"].records["SUMMARY"]
    assert held["status"] == "HELD" and held["delivered"] == 0
    assert "token" not in json.dumps(held)
    assert bool(pauses) == (problem == "permanent")


async def test_nonempty_dataset_with_stale_zero_counter_never_appends(tmp_path):
    output = Storage()
    output.rows.append({"leadId": "previous"})
    get = output.get

    async def stale():
        meta = await get()
        meta.item_count = 0
        return meta

    output.get = stale
    payload = tmp_path / "dataset.jsonl"
    payload.write_text('{"leadId":"one"}\n')
    with pytest.raises(ValueError):
        await sdk.publish_rows(output, payload, 1)
    assert output.writes == []


async def test_safe_stage_in_failure_message(tmp_path):
    host = Host()
    output = host.storages["output"]
    progress = sdk._Progress()

    async def failed(body):
        raise TimeoutError("private@example.test?signature=token")

    output.push_items = failed
    with pytest.raises(TimeoutError) as error:
        await sdk.execute(host, host.cfg, supplier_b(host), tmp_path, progress=progress)
    message = progress.failure(error.value)
    assert "writing leads" in message and "TimeoutError" in message
    assert "token" not in message and "private" not in message


async def test_multiple_batches_allow_stale_intermediate_totals(tmp_path, monkeypatch):
    output = Storage()
    listed = output.list_items
    pauses = []

    async def sleep(seconds):
        pauses.append(seconds)

    async def rows(**kwargs):
        page = await listed(**kwargs)
        if output.rows and not pauses:
            page.total = 0
        return page

    output.list_items = rows
    monkeypatch.setattr(asyncio, "sleep", sleep)
    payload = tmp_path / "dataset.jsonl"
    payload.write_text("".join(json.dumps({"id": i}) + "\n" for i in range(1001)))
    await sdk.publish_rows(output, payload, 1001)
    assert output.writes == [1000, 1]
    assert len(pauses) == 1
    assert [x["id"] for x in output.rows] == list(range(1001))


async def test_no_final_summary_on_unconfirmed_count(tmp_path, monkeypatch):
    host = Host()
    output = host.storages["output"]
    get = output.get
    progress = sdk._Progress()

    async def stale():
        meta = await get()
        meta.item_count = 0
        return meta

    async def sleep(seconds):
        pass

    monkeypatch.setattr(asyncio, "sleep", sleep)
    output.get = stale
    with pytest.raises(ValueError) as error:
        await sdk.execute(host, host.cfg, supplier_b(host), tmp_path, progress=progress)
    message = progress.failure(error.value)
    assert "verifying the saved leads" in message
    assert "row count still unconfirmed" in message
    assert output.writes == [3]
    held = host.storages["report"].records["SUMMARY"]
    assert held["status"] == "HELD" and held["delivered"] == 0
    assert "token" not in json.dumps(held)


async def test_final_summary_failure_is_distinct_from_access(tmp_path):
    host = Host()
    store = host.storages["report"]
    original = store.set_record
    progress = sdk._Progress()

    async def fail_last(key, value, **kwargs):
        if key == "SUMMARY" and json.loads(value)["status"] == "COMPLETE":
            raise OSError("private@example.test")
        await original(key, value, **kwargs)

    store.set_record = fail_last
    with pytest.raises(OSError) as error:
        await sdk.execute(host, host.cfg, supplier_b(host), tmp_path, progress=progress)
    assert "saving the final summary" in progress.failure(error.value)
    assert "@" not in progress.failure(error.value)
    assert host.storages["output"].writes == [3]
    assert "SUMMARY" not in store.records


@pytest.mark.parametrize("explicit", [False, True])
async def test_two_supplier_console_only_sees_one_verified_result(tmp_path, explicit):
    """A viewer retaining the first SUMMARY value must see all six leads."""
    host = live_host()
    raw = supplier_b(host)
    raw["suppliers"].insert(
        0,
        {
            "id": "A",
            "period": "2026-12",
            "spendUsd": "10",
            "sources": [{"id": "incoming/supplier-a.csv"}],
        },
    )
    host.storages["incoming"].records["supplier-a.csv"] = (
        b"full_name,work_email,title,company_name\r\n"
        b"Ada,ada@example.test,Manager,\r\nAda,ADA@example.test,,\r\n"
        b"Ben,ben@example.test,,North Coast\r\nCal,cal@example.test,Analyst,\r\n"
        b"Kim,kim@example.test,,\r\nPat,pat@example.test,,\r\n"
    )
    if explicit:
        raw["confirmEntity"] = False
    report = host.storages["report"]
    output = host.storages["output"]
    save = report.set_record
    visible = []

    async def observe(key, value, **options):
        if key == "SUMMARY":
            visible.append((json.loads(value), len(output.rows), set(report.records)))
        await save(key, value, **options)

    report.set_record = observe
    final = await sdk.execute(host, host.cfg, raw, tmp_path)
    assert final["status"] == "COMPLETE"
    assert (final["scanned"], final["delivered"], final["shared"]) == (10, 6, 2)
    assert final["dispositions"]["duplicateWithin"] == final["dispositions"]["review"] == 1
    assert final["dispositions"]["duplicateAcross"] == 2
    assert output.writes == [6]
    values = {r["metric"]: r["value"] for r in host.storages["totals"].rows}
    assert values["Leads delivered"] == "6"
    assert values["Shared leads"] == "2"
    assert values["Cost per lead"] == "$3.67"
    assert values["Supplier spend"] == "$22.00"
    assert sdk._banner(final) == "COMPLETE · 6 delivered · 10 scanned · 3 duplicates · 1 for review"
    assert [entry[0]["status"] for entry in visible] == ["COMPLETE"]
    assert visible[0][:2] == (final, 6)
    assert {"SUPPLIERS.csv", "OVERLAP.csv", "AUDIT-00001.csv", "LOST-00001.csv"} <= visible[0][2]


async def test_failed_summary_ack_cannot_overwrite_a_committed_result(tmp_path):
    host = Host()
    report = host.storages["report"]
    save = report.set_record
    writes = []

    async def lose_ack(key, value, **options):
        await save(key, value, **options)
        if key == "SUMMARY":
            writes.append(json.loads(value)["status"])
            if writes[-1] == "COMPLETE":
                raise TimeoutError("ack lost")

    report.set_record = lose_ack
    with pytest.raises(TimeoutError):
        await sdk.execute(host, host.cfg, supplier_b(host), tmp_path)
    assert writes == ["COMPLETE"]
    assert report.records["SUMMARY"]["status"] == "COMPLETE"
    with pytest.raises(ValueError, match="reconciliation"):
        await sdk.execute(host, host.cfg, supplier_b(host), tmp_path / "restart")
    assert writes == ["COMPLETE"]
    assert host.storages["output"].writes == [3]


async def test_interrupted_run_cannot_be_mistaken_for_a_final_result(tmp_path):
    host = Host()
    raw = supplier_b(host)

    async def interrupted(body):
        raise asyncio.CancelledError

    host.storages["output"].push_items = interrupted
    with pytest.raises(asyncio.CancelledError):
        await sdk.execute(host, host.cfg, raw, tmp_path)
    assert "SUMMARY" not in host.storages["report"].records
    with pytest.raises(ValueError, match="reconciliation"):
        await sdk.execute(host, host.cfg, raw, tmp_path / "restart")
    assert not host.storages["output"].writes


async def test_original_error_survives_failure_to_save_hold(tmp_path):
    host = Host()
    raw = supplier_b(host)
    raw["action"] = "invalid"

    async def denied(key, value, **options):
        raise PermissionError("denied")

    host.storages["report"].set_record = denied
    with pytest.raises(ValueError, match="Unsupported action"):
        await sdk.execute(host, host.cfg, raw, tmp_path)
    assert not host.storages["report"].records


def live_host():
    from apify import Configuration

    host = Host()
    host.cfg.actor_storages = Configuration(
        actor_storages_json='{"datasets":{"default":"output","overview":"totals"}}'
    ).actor_storages
    host.storages["totals"] = Storage("totals")
    return host


async def test_live_overview_appears_only_after_final_summary(tmp_path):
    host = live_host()
    overview = host.storages["totals"]
    overview.meta.general_access = "ANYONE_WITH_ID_CAN_READ"
    report = host.storages["report"]
    push = overview.push_items

    async def publish(body):
        assert overview.meta.general_access == "RESTRICTED"
        assert report.records["SUMMARY"]["status"] == "COMPLETE"
        assert len(host.storages["output"].rows) == 3
        await push(body)

    overview.push_items = publish
    progress = sdk._Progress()
    result = await sdk.execute(host, host.cfg, supplier_b(host), tmp_path, progress=progress)
    assert not progress.overview_warning
    assert len(overview.writes) == 1
    values = {r["metric"]: r["value"] for r in overview.rows}
    assert values["Status"] == "COMPLETE"
    assert values["Leads delivered"] == "3"
    assert values["Held for review"] == "1"
    assert values["Cost per lead"] == "$4.00"
    assert "@" not in json.dumps(overview.rows)
    assert host.storages["output"].writes == [3]
    assert sdk._banner(result).startswith("COMPLETE · 3 delivered · 4 scanned")
    assert "1 for review" in sdk._banner(result)


@pytest.mark.parametrize("problem", ["collision", "wrongRun", "existing", "lostAck", "missing"])
async def test_optional_overview_cannot_break_or_duplicate_verified_delivery(tmp_path, problem):
    host = live_host()
    overview = host.storages["totals"]
    if problem == "collision":
        host.cfg.actor_storages["datasets"]["overview"] = "output"
    elif problem == "wrongRun":
        overview.meta.act_run_id = "other"
    elif problem == "existing":
        overview.rows = [{"metric": "prior"}]
    elif problem == "missing":
        host.cfg.actor_storages = None
    else:
        push = overview.push_items

        async def lost(body):
            await push(body)
            raise TimeoutError("lost")

        overview.push_items = lost

    progress = sdk._Progress()
    result = await sdk.execute(host, host.cfg, supplier_b(host), tmp_path, progress=progress)
    assert progress.overview_warning
    assert host.storages["output"].writes == [3]
    assert len(overview.writes) == int(problem == "lostAck")
    assert result["status"] == "COMPLETE"
    assert result == host.storages["report"].records["SUMMARY"]


async def test_preview_banner_and_overview_do_not_claim_delivery(tmp_path):
    host = live_host()
    result = await sdk.execute(host, host.cfg, dict(supplier_b(host), action="preview"), tmp_path)
    assert "PREVIEW" in sdk._banner(result)
    assert not host.storages["output"].rows
    rows = host.storages["totals"].rows
    assert {"metric": "Supplier rows", "value": "4"} in rows
    assert {"metric": "Status", "value": "PREVIEW"} in rows
    assert "@" not in json.dumps(rows)


@pytest.mark.parametrize("kind", ["csvText", "excelText", "googleSheet", "storage"])
async def test_table_row_status_uses_input_location_and_no_cell_values(tmp_path, monkeypatch, kind):
    from lead_audit import sheets

    host = live_host()
    table = "name,email,domain,title,region\nAva Lane,ava@example.test,Sales Director,West\n"
    source = {kind: table}
    if kind == "storage":
        raw = supplier_b(host)
        host.storages["incoming"].records["supplier-b.csv"] = table.encode()
        path = "suppliers[0].sources[0]"
    elif kind == "googleSheet":
        monkeypatch.setattr(sheets, "download", lambda *args, **kwargs: table)
        raw = {"googleSheet": "1_test-worksheet"}
        path = "googleSheet"
    elif kind == "excelText":
        raw = {"excelText": table.replace(",", "\t")}
        path = "excelText"
    else:
        raw = {"suppliers": [{"id": "A", "sources": [source]}]}
        path = "suppliers[0].sources[0].csvText"
    progress = sdk._Progress()
    with pytest.raises(ValueError) as caught:
        await sdk.execute(host, host.cfg, raw, tmp_path, progress=progress)
    summary = host.storages["report"].records["SUMMARY"]
    message = summary["message"]
    assert summary["status"] == "HELD" and not host.storages["output"].writes
    assert message == progress.failure(caught.value)
    assert path in message and "row 2" in message
    assert "Expected 5 columns" in message and "found 4" in message
    repair = {"excelText": "tabs", "googleSheet": "selected range"}.get(kind, "commas")
    assert repair in message
    assert "Ava" not in message and "@" not in message and "region" not in message
    assert "No leads delivered" in message


async def test_preview_shows_filter_sample_and_comparison_estimates(tmp_path):
    host = live_host()
    raw = {
        "action": "preview",
        "jsonText": '[{"name":"A","email":"a@example.test"},{"email":"b@example.test"}]',
        "filters": [{"field": "name", "op": "notEmpty"}],
        "exclusions": [{"csvText": "email\nblocked@example.test\n"}],
    }
    result = await sdk.execute(host, host.cfg, raw, tmp_path)
    values = {r["metric"]: r["value"] for r in host.storages["totals"].rows}
    assert values["Supplier rows"] == values["Supplier rows sampled"] == "2"
    assert values["Sampled rows filtered out"] == "1"
    assert values["Sampled rows missing a key"] == "0"
    assert values["Estimated scan fee"] == "$0.000020"
    assert values["Maximum comparison fee"] == "$0.000460"
    assert result["charges"]["totalUsd"] == "0"
    assert not host.storages["output"].writes and "@" not in json.dumps(values)


async def test_preview_does_not_quote_from_a_truncated_sample(tmp_path):
    host = live_host()
    raw = dict(supplier_b(host), action="preview")
    host.storages["incoming"].records["supplier-b.csv"] = b"email\n" + b"a@example.test\n" * 102
    result = await sdk.execute(host, host.cfg, raw, tmp_path)
    values = {r["metric"]: r["value"] for r in host.storages["totals"].rows}
    assert values["Supplier rows"] == "Unknown"
    assert values["Supplier rows sampled"] == "100"
    assert values["Sampled rows filtered out"] == "0"
    assert values["Estimated scan fee"] == values["Maximum comparison fee"] == "Full count needed"
    assert "100 supplier rows sampled" in sdk._banner(result)


@pytest.mark.parametrize(
    "record,fix",
    [("unneeded,extra,column", "found 3"), ('"private', "unmatched quotes")],
)
async def test_logical_csv_number_and_exclusion_source_after_multiline(tmp_path, record, fix):
    host = live_host()
    raw = {
        "csvText": "email\na@example.test\n",
        "exclusions": [
            {"csvText": "email\nb@example.test\n"},
            {"csvText": 'email,name\nc@example.test,"line one\nline two"\n' + record},
        ],
    }
    with pytest.raises(ValueError):
        await sdk.execute(host, host.cfg, raw, tmp_path)
    message = host.storages["report"].records["SUMMARY"]["message"]
    assert "exclusions[1].csvText row 3" in message
    assert "Expected 2 columns" in message and fix in message
    assert "private" not in message and "unneeded" not in message


async def test_preview_uses_full_dataset_count_and_separates_crm_sample(tmp_path):
    host = live_host()
    host.storages["incoming"].rows = [{"email": "a@example.test"}] * 120
    raw = {
        "action": "preview",
        "sourceDatasets": ["incoming"],
        "suppliers": [
            {"id": "Z", "sources": [{"id": "incoming"}]},
            {"id": "A", "sources": [{"csvText": "email,name\nb@example.test,Bea\n"}]},
        ],
        "filters": [{"field": "name", "op": "notEmpty"}],
        "exclusions": [{"csvText": "email,name\n,NoKey\n"}],
    }
    await sdk.execute(host, host.cfg, raw, tmp_path)
    values = {r["metric"]: r["value"] for r in host.storages["totals"].rows}
    assert values["Supplier rows"] == "121"
    assert values["Supplier rows sampled"] == "101"
    assert values["Sampled rows filtered out"] == "100"
    assert values["Sampled rows missing a key"] == "0"
    assert values["Sampled CRM rows missing a key"] == "1"
    assert values["Estimated scan fee"] == "$0.001210"
    assert values["Maximum comparison fee"] == "$0.027830"


async def test_already_parsed_pastes_keep_full_count_for_quotes(tmp_path):
    host = live_host()
    raw = {
        "action": "preview",
        "suppliers": [
            {
                "id": "A",
                "sources": [
                    {"csvText": "email,name\n" + 'a@example.test,"a\nb"\n' * 101},
                    {"jsonText": json.dumps([{"email": "b@example.test"}] * 102)},
                ],
            }
        ],
    }
    await sdk.execute(host, host.cfg, raw, tmp_path)
    values = {r["metric"]: r["value"] for r in host.storages["totals"].rows}
    assert values["Supplier rows"] == "203"
    assert values["Supplier rows sampled"] == "200"
    assert values["Estimated scan fee"] == "$0.002030"
    assert values["Maximum comparison fee"] == "$0.046690"
