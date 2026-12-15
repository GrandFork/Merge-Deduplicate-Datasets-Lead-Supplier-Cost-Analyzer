"""Unknown options must never turn a protected comparison into a one-off delivery."""

import json
from copy import deepcopy
from pathlib import Path

import jsonschema
import pytest

from lead_audit import connections, contracts
from lead_audit import platform as sdk
from lead_audit.contracts import parse_spec
from tests.test_platform import EVENT, Host


@pytest.fixture(scope="module")
def console():
    path = Path(__file__).parents[1] / ".actor" / "input_schema.json"
    return jsonschema.Draft7Validator(json.loads(path.read_text()))


def test_console_and_runtime_agree_on_declared_fields(console):
    def check(obj, expected):
        assert obj["additionalProperties"] is False
        assert obj["properties"].keys() == expected
        for name, schema in obj["properties"].items():
            if name == "filters":
                # Apify cannot declare a scalar-or-list value. The Actor validates it.
                item = schema["items"]
                assert item["additionalProperties"] is True
                assert item["properties"].keys() == contracts._CHILD_FIELDS[name] - {"value"}
                assert set(item["required"]) == {"field", "op"}
            elif name in contracts._CHILD_FIELDS:
                check(schema.get("items", schema), contracts._CHILD_FIELDS[name])

    secrets = {
        "googleAccessToken",
        "privateSheetIds",
        "webhookUrl",
        "webhookSecret",
        "googleServiceAccount",
        "outputSpreadsheetId",
    }
    assert connections.SECRET_FIELDS == secrets
    assert not contracts._OPTIONS & secrets
    assert all(not fields & secrets for fields in contracts._CHILD_FIELDS.values())
    check(console.schema, contracts._OPTIONS | {"payload", "googleConnector"} | secrets)
    fields = console.schema["properties"]
    assert {name for name, field in fields.items() if field.get("isSecret")} == secrets
    for name in secrets:
        assert fields[name]["editor"] == "textfield"
        assert fields[name]["type"] == "string"
        assert not fields[name].keys() & {"default", "prefill"}
        with pytest.raises(ValueError):
            parse_spec({"datasetId": "incoming", name: "private-value"})
    schema = json.dumps(console.schema)
    assert "LEAD_AUDIT_" not in schema and "simulated" not in schema
    assert "$0.01" in schema and "$0.22" in schema and "free" in schema.lower()


def test_apify_json_editor_preserves_ordered_match_keys(console):
    field = console.schema["properties"]["matchBy"]
    assert field["editor"] == "json"
    assert "enum" not in field["items"]  # Only supported with the select editor.
    keys = ["customId", "phone", "email", "linkedin"]
    raw = {"datasetId": "incoming", "matchBy": keys}
    console.validate(raw)
    assert parse_spec(raw).raw["matchBy"] == keys
    for invalid in ([], ["phone", "phone"], ["companyPhone"], ["phoneX"], [3]):
        assert not console.is_valid(dict(raw, matchBy=invalid))


@pytest.mark.parametrize(
    "op,value", [("eq", False), ("gte", 10), ("eq", "US"), ("in", ["US", "CA"])]
)
def test_filter_values_reach_runtime_validation(console, op, value):
    rule = {"field": "column", "op": op, "value": value}
    raw = {"datasetId": "incoming", "filters": [rule]}
    console.validate(raw)
    assert parse_spec(raw).raw["filters"] == [rule]
    with pytest.raises(ValueError, match="valeu"):
        parse_spec(dict(raw, filters=[dict(rule, valeu=1)]))


@pytest.mark.parametrize(
    "path,correct",
    [
        ("hitory", "history"),
        ("batchID", "batchId"),
        ("exclusons", "exclusions"),
        ("history.initalize", "initialize"),
        ("history.retentonDays", "retentionDays"),
        ("suppliers[1].spendUds", "spendUsd"),
        ("suppliers[0].sources[0].presett", "preset"),
        ("suppliers[0].sources[0].mapping.emali", "email"),
        ("exclusions[0].allowEmtpy", "allowEmpty"),
        ("exclusions[0].mapping.comapny", "company"),
        ("savings.avoidableActons", "avoidableActions"),
        ("group.firstWindw", "firstWindow"),
        ("group.resolution.suplierId", "supplierId"),
    ],
)
def test_typo_points_to_original_field_and_suggests_correction(console, path, correct):
    examples = Path(__file__).parents[1] / "examples"
    if path.startswith("group."):
        raw = json.loads((examples / "finalize.json").read_text())
    else:
        raw = json.loads((examples / "compare.json").read_text())
        raw["suppliers"].reverse()  # Report the input index even if the engine sorts by ID.
        raw["savings"] = {"avoidableActions": 5, "pricePerThousandUsd": "1"}
    target = raw
    *parents, wrong = path.split(".")
    for key in parents:
        field, _, index = key.partition("[")
        target = target.setdefault(field, {})
        if index:
            target = target[int(index[:-1])]
    target[wrong] = target.pop(correct, "private-value")
    assert any(
        error.validator == "additionalProperties" and wrong in error.message
        for error in console.iter_errors(raw)
    )
    with pytest.raises(ValueError) as caught:
        parse_spec(raw)
    message = str(caught.value)
    assert path in message and correct in message
    assert "private-value" not in message


@pytest.mark.parametrize("callback", [False, True])
async def test_hitory_stops_before_any_source_or_history_work(
    tmp_path, monkeypatch, caplog, callback
):
    monkeypatch.setenv("LEAD_AUDIT_PRIVATE_STATE", "1")
    host, progress = Host(), sdk._Progress()
    raw = deepcopy(EVENT) if callback else {"datasetId": "incoming", "batchId": "comparison"}
    raw.pop("history", None)
    raw["hitory"] = {"scope": "private-scope"}
    with pytest.raises(ValueError) as caught:
        await sdk.execute(host, host.cfg, raw, tmp_path, progress=progress)
    banner = progress.failure(caught.value)
    assert "hitory" in banner and "history" in banner
    summary = host.storages["report"].records["SUMMARY"]
    assert summary["status"] == "HELD" and summary["delivered"] == 0
    assert summary["message"] == banner
    assert "private-scope" not in banner + caplog.text + str(host.storages["report"].records)
    assert not host.storages["incoming"].reads
    assert not host.storages["output"].writes
    assert not host.storages["state"].records
    assert not host.storages["queue"].requests


def test_unrelated_extra_field_is_also_rejected():
    with pytest.raises(ValueError):
        parse_spec({"datasetId": "incoming", "unsupportedFeature": True})


@pytest.mark.parametrize("key", ["client@example.test\nCOMPLETE", "apify_api_dummy", "x" * 5000])
def test_error_never_echoes_sensitive_or_multiline_input(key):
    raw = {"datasetId": "incoming", key: "private-value"}
    with pytest.raises(ValueError) as caught:
        parse_spec(raw)
    banner = sdk._Progress(step="validating input").failure(caught.value)
    assert "client@example.test" not in banner and "private-value" not in banner
    assert key not in banner and "\n" not in banner and len(banner) < 200


def test_integration_metadata_and_custom_source_column_names_remain_valid(console):
    raw = deepcopy(EVENT)
    raw["payload"]["createdAt"] = "2026-12-12T05:00:00Z"
    raw["payload"]["resource"]["stats"] = {"durationMillis": 42}
    raw["payload"]["eventData"]["actorTaskId"] = "upstream-task"
    column = "Supplier-specific E-mail (primary)"
    raw["suppliers"][0]["sources"] = [{"id": "incoming", "mapping": {"email": column}}]
    console.validate(raw)
    spec = parse_spec(sdk.normalize_event(raw, "analyzer"))
    console.validate(spec.raw)
    assert spec.suppliers[0]["sources"][0]["mapping"] == {"email": column}
    assert spec.raw["upstreamRunId"] == "production"


async def test_typo_cannot_change_or_disable_existing_history(tmp_path, monkeypatch):
    monkeypatch.setenv("LEAD_AUDIT_PRIVATE_STATE", "1")
    host = Host()
    seed = {
        "datasetId": "incoming",
        "batchId": "seed",
        "history": {"scope": "sample", "initialize": True},
    }
    result = await sdk.execute(host, host.cfg, seed, tmp_path / "seed")
    assert result["delivered"] == 1
    state, queue = host.storages["state"], host.storages["queue"]
    before = deepcopy((state.records, queue.requests, host.storages["incoming"].reads))
    host.next_run("mistake")
    invalid = {"datasetId": "incoming", "batchId": "second", "hitory": {"scope": "sample"}}
    with pytest.raises(ValueError, match="hitory"):
        await sdk.execute(host, host.cfg, invalid, tmp_path / "mistake")
    assert not host.storages["output"].writes
    assert (state.records, queue.requests, host.storages["incoming"].reads) == before
    host.next_run("corrected")
    invalid["history"] = invalid.pop("hitory")
    result = await sdk.execute(host, host.cfg, invalid, tmp_path / "corrected")
    assert result["status"] == "COMPLETE" and result["delivered"] == 0
    assert result["dispositions"]["history"] == 1
