"""Public contract and workflow checks for the 0.2 private release."""

import csv
import io
import json
import zipfile
from copy import deepcopy
from pathlib import Path

import jsonschema
import pytest

from lead_audit import platform
from lead_audit.app import run
from lead_audit.contracts import parse_spec
from lead_audit.delivery import Ports, may_enrich, verify_manifest
from tests.test_platform import Host


def console():
    return jsonschema.Draft7Validator(json.loads(Path(".actor/input_schema.json").read_text()))


def comparison():
    return {
        "suppliers": [
            {
                "id": "A",
                "spendUsd": "200000",
                "sources": [
                    {
                        "csvText": "name,phone,Client,region\nAva,+1 312-555-0192,001,West\nBea,+1 312-555-0193,002,East\n",
                        "mapping": {"customId": "Client"},
                    }
                ],
            },
            {
                "id": "B",
                "spendUsd": "50",
                "sources": [
                    {"excelText": "name\tphone\tregion\tref\r\nAva\t+13125550192\tWest\tref1\r\n"},
                    {
                        "jsonText": '[{"name":"Dee","customId":"003","region":"West","dept":{"tier":2}}]'
                    },
                ],
            },
        ],
        "exclusions": [{"csvText": "customId\n003\n"}],
        "matchBy": ["customId", "phone", "email"],
        "smartMatching": "review",
        "filters": [{"field": "region", "op": "eq", "value": "West"}],
        "filterMode": "all",
        "preserveCustomFields": True,
        "excelReport": True,
    }


@pytest.mark.parametrize(
    "bad",
    [
        {"matchBy": []},
        {"matchBy": ["phone", "phone"]},
        {"matchBy": ["companyPhone"]},
        {"matchBy": "email"},
        {"matchBy": [[]]},
        {"smartMatching": True},
        {"smartMatching": "merge-all"},
        {"entity": "company", "matchBy": ["customId"]},
        {"entity": "location", "smartMatching": "auto"},
        {"preserveCustomFields": 1},
        {"excelReport": "false"},
        {"webhook": "https://example.test"},
        {"filterMode": "or"},
        {"filters": [{"field": "email", "op": "regex", "value": ".*"}]},
        {"filters": [{"field": "email", "op": "empty", "extra": True}]},
        {"csvText": "name\nA\n"},
    ],
)
def test_invalid_options_cannot_bypass_checks(bad):
    with pytest.raises(ValueError):
        parse_spec({"datasetId": "incoming", **bad})


@pytest.mark.parametrize(
    "raw",
    [
        {"action": "demo"},
        {"excelText": "email\tname\na@sample.test\tA"},
        {"jsonText": '[{"email":"j@sample.test"}]'},
        {
            "googleSheet": "https://docs.google.com/spreadsheets/d/123456789012345678901234/edit#gid=9"
        },
        {"datasetId": "incoming", "smartMatching": "auto", "matchBy": ["email", "phone"]},
        comparison(),
    ],
)
def test_console_accepts_workflows(raw):
    console().validate(raw)


async def test_pastes_through_verified_delivery(tmp_path):
    raw = comparison()
    original = deepcopy(raw)
    ports = Ports(tmp_path, {}, run_id="mixed")
    result = await run(raw, ports)
    assert original == raw
    assert result["status"] == "COMPLETE" and result["scanned"] == 4
    assert result["delivered"] == 1
    assert result["dispositions"]["filtered"] == result["dispositions"]["crm"] == 1
    assert result["dispositions"]["duplicateAcross"] == result["shared"] == 1
    assert float(result["combinedSpendUsd"]) == 200050
    lead = json.loads((ports.output / "dataset.jsonl").read_bytes())
    assert lead["name"] == "Ava" and lead["customId"] == "001"
    assert "ref1" in json.dumps(lead["customFields"])
    matches = next(ports.output.glob("CRM_MATCHES*.csv"))
    refs = list(csv.DictReader(matches.read_text(encoding="utf-8-sig").splitlines()))
    assert len(refs) == 1 and refs[0]["crmRow"] == "1" and refs[0]["matchedBy"] == "customId"
    assert refs[0]["crmSourceId"] and "Dee" not in matches.read_text()
    assert not ports.resources and not list(tmp_path.glob("*.csv"))
    for record in ports.journal("mixed").glob("*.json"):
        assert "312-555" not in record.read_text()
    assert "REPORT.xlsx" in {f["name"] for f in result["manifest"]}
    verify_manifest(ports.output, result["manifest"])
    workbook = ports.output / "REPORT.xlsx"
    assert zipfile.is_zipfile(workbook)
    workbook.write_bytes(b"unexpected content")
    with pytest.raises(ValueError, match="integrity"):
        verify_manifest(ports.output, result["manifest"])


async def test_hosted_demo_is_isolated_and_repeatable(tmp_path):
    host = Host()
    for run_id in ("one", "two"):
        host.next_run(run_id)
        result = await platform.execute(host, host.cfg, {"action": "demo"}, tmp_path / run_id)
        assert result["status"] == "COMPLETE" and result["action"] == "demo"
        assert not may_enrich(result, True)
        assert result["delivered"] == len(host.storages["output"].rows) > 0
        assert result["dispositions"]["crm"] > 0
        assert result["dispositions"]["review"] > 0
        report = host.storages["report"].records
        assert zipfile.is_zipfile(io.BytesIO(report["REPORT.xlsx"]))
        assert report["SUMMARY"] == result
        assert not host.storages["state"].records and not host.storages["incoming"].reads


async def test_paste_and_dataset_share_hosted_validation(tmp_path):
    host = Host()
    raw = {
        "sourceDatasets": ["incoming"],
        "suppliers": [
            {"id": "Original", "sources": [{"id": "incoming"}]},
            {"id": "Paste", "sources": [{"csvText": "email,segment\na@example.test,Pro\n"}]},
        ],
        "excelReport": False,
    }
    result = await platform.execute(host, host.cfg, raw, tmp_path)
    assert result["shared"] == result["delivered"] == 1
    assert "REPORT.xlsx" not in host.storages["report"].records
    assert "Pro" in json.dumps(host.storages["output"].rows[0]["customFields"])


async def test_webhook_waits_for_publication(tmp_path, monkeypatch):
    from lead_audit import notifications

    host = Host()
    calls = []

    async def observe(raw, result, *, connections):
        assert connections.webhook_url == "https://hooks.example.test/report"
        if raw.get("webhook"):
            calls.append(
                (
                    deepcopy(host.storages["report"].records.get("SUMMARY")),
                    len(host.storages["output"].rows),
                    result.get("datasetId"),
                )
            )
            return {"id": "test", "status": "SENT"}
        return {}

    monkeypatch.setattr(notifications, "notify", observe)
    raw = {
        "datasetId": "incoming",
        "webhook": True,
        "webhookUrl": "https://hooks.example.test/report",
        "webhookSecret": "x" * 32,
    }
    result = await platform.execute(host, host.cfg, raw, tmp_path / "ok")
    assert calls == [(result, 1, "output")]
    assert host.storages["report"].records["WEBHOOK"]["status"] == "SENT"
    host.next_run("failed")

    async def broken(*args, **kwargs):
        raise ValueError("no confirmation")

    monkeypatch.setattr(platform, "publish_rows", broken)
    with pytest.raises(ValueError):
        await platform.execute(host, host.cfg, raw, tmp_path / "failed")
    assert len(calls) == 1


async def test_staged_settings_cannot_drift(tmp_path):
    from lead_audit import windows
    from tests.test_windows import incoming, spec

    ports = Ports(tmp_path, {})
    settings, snap, ports = incoming(ports, filters=[{"field": "title", "op": "notEmpty"}])
    assert (await windows.stage(settings, snap, ports))["status"] == "STAGED"
    with pytest.raises(ValueError, match="configuration changed"):
        await windows.finalize(spec(), ports)


@pytest.mark.parametrize(("mode", "count"), [("off", 2), ("review", 0), ("auto", 1)])
async def test_smart_evidence_is_actionable_without_personal_values(tmp_path, mode, count):
    raw = {
        "smartMatching": mode,
        "jsonText": json.dumps(
            [
                {
                    "email": "ada@example.test",
                    "name": "Ada Lovelace",
                    "domain": "example.test",
                    "title": "Executive Director",
                },
                {
                    "linkedin": "ada-lovelace",
                    "name": "Ada Lovelce",
                    "domain": "example.test",
                    "title": "Executive Director",
                },
            ]
        ),
    }
    ports = Ports(tmp_path, {})
    result = await run(raw, ports)
    assert result["delivered"] == count
    if mode == "off":
        assert not list(ports.output.glob("SMART_MATCHES*.csv"))
        return
    pairs = next(ports.output.glob("SMART_MATCHES*.csv")).read_text(encoding="utf-8-sig")
    (pair,) = csv.DictReader(pairs.splitlines())
    assert "ada" not in pairs.lower() and "example.test" not in pairs
    assert {pair["row"], pair["candidateRow"]} == {"1", "2"}
    assert pair["evidence"].startswith("SMART_REVIEW" if mode == "review" else "SMART_MERGED")


async def test_same_paste_replay_and_default_switches(tmp_path):
    raw = {
        "jsonText": '[{"email":"a@sample.test"}]',
        "batchId": "one",
        "history": {"scope": "test", "initialize": True},
    }
    p = Ports(tmp_path, {})
    assert (await run(raw, p))["delivered"] == 1
    del raw["history"]["initialize"]
    raw.update(excelReport=False, smartMatching="off", filterMode="all", webhook=False)
    again = await run(raw, Ports(tmp_path, {}))
    assert again["status"] == "REPLAY" and not again["delivered"]


async def test_held_paste_discards_temporary_data(tmp_path):
    ports = Ports(tmp_path, {})
    with pytest.raises(ValueError):
        await run({"csvText": "email,email\na@private.test,b@private.test\n"}, ports)
    assert not ports.temporary_inputs and not ports.resources
    assert not any(p.is_file() and b"private.test" in p.read_bytes() for p in tmp_path.rglob("*"))


async def test_ordered_matches_and_filter_preview_preserve_source_counts(tmp_path):
    sample = "phone,region\n+1 (312) 555-0102,North\n+1 312 555 0110,East\n"
    default = await run({"action": "preview", "csvText": sample}, Ports(tmp_path, {}))
    assert default["sources"][0]["missingKeyRows"] == 2
    raw = {
        "action": "preview",
        "csvText": sample,
        "matchBy": ["phone"],
        "filters": [{"field": "region", "op": "eq", "value": "East"}],
    }
    result = await run(raw, Ports(tmp_path, {}))
    assert result["supplierRows"] == 2 and result["delivered"] == 0
    detail = result["sources"][0]
    assert detail["missingKeyRows"] == 0 and detail["filteredRows"] == 1


async def test_recover_from_paste_with_original_config_only(tmp_path, monkeypatch):
    import sys

    from lead_audit.__main__ import local
    from tests.test_delivery import fail_at

    raw = {
        "csvText": "email,region\na@sample.test,Midwest\n",
        "batchId": "one",
        "history": {"scope": "test", "initialize": True},
    }
    ports = Ports(tmp_path, {}, run_id="retry", hook=fail_at("after_append"))
    with pytest.raises(RuntimeError, match="interruption"):
        await run(raw, ports)
    assert not ports.resources
    assert "a@sample.test" not in (ports.journal("retry") / "operation.json").read_text()
    cfg = tmp_path / "input.json"
    monkeypatch.setattr(
        sys, "argv", ["lead_audit", str(cfg), "--root", str(tmp_path), "--recover", "retry"]
    )
    cfg.write_text(json.dumps({**raw, "csvText": "email,region\nx@sample.test,Midwest\n"}))
    with pytest.raises(ValueError, match="differs"):
        await local()
    cfg.write_text(json.dumps(raw))
    await local()
    rows = (ports.output / "dataset.jsonl").read_text().splitlines()
    assert len(rows) == 1 and json.loads(rows[0])["email"] == "a@sample.test"
    assert not list(tmp_path.glob("*.csv"))
    assert json.loads((ports.output / "SUMMARY.json").read_text())["status"] == "COMPLETE"


async def test_multiple_id_columns_are_original_data_until_enabled(tmp_path):
    raw = {"csvText": "email,externalId,crmId\nx@sample.test,003,004\n"}
    ports = Ports(tmp_path, {})
    result = await run(raw, ports)
    assert result["delivered"] == 1
    lead = json.loads((ports.output / "dataset.jsonl").read_bytes())
    assert "customId" not in lead
    assert lead["customFields"]["source"][0]["fields"] == {"externalId": "003", "crmId": "004"}
    with pytest.raises(ValueError, match="Ambiguous customId"):
        await run(dict(raw, matchBy=["email", "customId"]), Ports(tmp_path, {}))


async def test_recovered_demo_remains_isolated(tmp_path):
    from lead_audit.delivery import recover
    from lead_audit.intake import prepare
    from tests.test_delivery import fail_at

    ports = Ports(tmp_path, {}, run_id="retry-demo", hook=fail_at("after_scan"))
    with pytest.raises(RuntimeError, match="interruption"):
        await run({"action": "demo"}, ports)
    fresh = Ports(tmp_path, {}, run_id="retry-demo")
    await prepare({"action": "demo"}, fresh)
    fresh.demo = False
    result = await recover(fresh.run_id, fresh)
    fresh.cleanup_inputs()
    assert result["action"] == "demo" and not may_enrich(result, True)


async def test_store_example_input_delivers_synthetic_results_without_setup(tmp_path):
    """Apify's public smoke run uses the schema prefill and checks the default dataset."""
    schema = console().schema
    example = {
        name: prop.get("prefill", prop.get("default"))
        for name, prop in schema["properties"].items()
        if "prefill" in prop or "default" in prop
    }
    console().validate(example)
    host = Host()
    result = await platform.execute(host, host.cfg, example, tmp_path)
    assert result["status"] == "COMPLETE" and result["action"] == "demo"
    assert len(host.storages["output"].rows) == result["delivered"] == 3
    assert not host.storages["incoming"].reads and not host.storages["state"].records
    assert "WEBHOOK" not in host.storages["report"].records
    assert parse_spec({"datasetId": "incoming"}).action == "compare"
