"""Synthetic contracts and fixtures, with no network or live customer resources."""

import asyncio
import hashlib
import json
import os
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from lead_audit.contracts import parse_spec
from lead_audit.presets import detect
from lead_audit.sources import preview, read_rows, snapshot


def request(**changes):
    return {"datasetId": "north", "suppliers": [{"id": "N"}], **changes}


def test_selected_dataset_binds_without_mutating_input():
    raw = request(batchId="q1")
    before = deepcopy(raw)
    spec = parse_spec(raw)
    assert raw == before
    assert (spec.action, spec.entity, spec.batch_id) == ("compare", "contact", "q1")
    assert spec.suppliers == [{"id": "N", "label": "N", "sources": [{"id": "north"}]}]
    assert spec.exclusions == []


@pytest.mark.parametrize(
    "raw",
    [
        request(datasetId="https://outside.example/secret"),
        request(datasetId="/tmp/file"),
        request(datasetId="../foo"),
        request(datasetId=""),
        request(datasetId=None),
        request(datasetId="north", suppliers=[{"id": "N", "sources": [{"id": "south"}]}]),
        request(
            sourceStores=["store"],
            suppliers=[{"id": "N", "sources": [{"id": "north"}, {"id": "store/../path"}]}],
        ),
        request(crmDatasets=["north"], exclusions=[{"id": "north"}]),
        request(crmDatasets=["customer-list"]),
        request(exclusions=[{"id": "customer-list"}]),
        request(crmDatasets=["crm"], exclusions=[{"id": "crm", "type": "location"}]),
        request(crmDatasets=["crm"], exclusions=[{"id": "crm", "maxAgeHours": 0}]),
        request(crmDatasets=["crm"], exclusions=[{"id": "crm", "allowEmpty": "yes"}]),
        request(token="secret"),
        request(suppliers=[{"id": "N", "apiKey": "secret"}]),
        request(suppliers=[{"id": "N", "spendUsd": "-1"}]),
        request(suppliers=[{"id": "N", "spendUsd": "0.0000001"}]),
        request(suppliers=[{"id": "N", "spendUsd": 0.123}]),
        request(entity="person"),
        request(action="export"),
        request(maxChargeUsd="NaN"),
        request(history={"scope": "../c"}),
        request(history={"scope": "c", "retentionDays": 181}),
        request(history={"scope": "c"}),
        request(savings={"avoidableActions": -1, "pricePerThousandUsd": "3"}),
        {"action": "compare", "suppliers": []},
        {"action": "finalize", "suppliers": [{"id": str(i)} for i in range(21)]},
        {"action": "finalize", "suppliers": [{"id": "same"}, {"id": "same"}]},
    ],
)
def test_bad_or_ungranted_input_fails_before_any_read(raw):
    with pytest.raises(ValueError) as err:
        parse_spec(raw)
    assert "secret" not in str(err.value)


def test_admin_and_scheduled_inputs_may_have_no_supplier_files():
    assert parse_spec({"action": "purge", "history": {"scope": "safe"}}).suppliers == []
    spec = parse_spec(
        {
            "action": "finalize",
            "suppliers": [{"id": "A", "spendUsd": "0.123456"}],
            "crmStores": ["store"],
            "exclusions": [{"id": "store/KEY"}],
        }
    )
    assert spec.exclusions[0]["type"] == "contact"
    assert spec.exclusions[0]["maxAgeHours"] == 48


def test_default_supplier_and_canonical_references():
    default = parse_spec({"datasetId": "dataset"})
    assert default.suppliers[0]["id"] == "source"
    raw: dict = {
        "sourceDatasets": ["z", "a"],
        "sourceStores": ["store"],
        "suppliers": [
            {"id": "z", "sources": [{"id": "z"}]},
            {"id": "a", "sources": [{"id": "store/file.csv"}, {"id": "a"}]},
        ],
    }
    expected = parse_spec(raw)
    raw["sourceDatasets"].reverse()
    raw["suppliers"].reverse()
    raw["suppliers"][0]["sources"].reverse()
    assert parse_spec(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        request(suppliers=[{"id": "A", "sources": [{"id": "north"}, {"id": "north"}]}]),
        request(
            suppliers=[
                {"id": "A", "sources": [{"id": "north"}]},
                {"id": "B", "sources": [{"id": "north"}]},
            ]
        ),
        request(suppliers=[{"id": "A", "sources": [{"id": "north", "mapping": {"notes": "x"}}]}]),
        request(suppliers=[{"id": "A", "sources": [{"id": "north", "preset": "pipeline"}]}]),
        request(suppliers=[{"id": "A", "sources": [{"id": "north", "entity": "location"}]}]),
        request(
            action="stage",
            sourceDatasets=["south"],
            suppliers=[
                {"id": "A", "sources": [{"id": "north"}]},
                {"id": "B", "sources": [{"id": "south"}]},
            ],
        ),
        request(action="purge"),
        request(suppliers=None),
        request(sourceDatasets="south"),
        request(sourceDatasets=["south", "south"]),
    ],
)
def test_ambiguous_setup_rejected(raw):
    with pytest.raises(ValueError):
        parse_spec(raw)


FIXTURES = Path(__file__).parent / "fixtures" / "sources"


def test_detect_generic_and_competing_emails():
    assert detect(["work_email", "full_name"], {}, None) == {
        "email": "work_email",
        "name": "full_name",
    }
    assert detect([" PERSONAL-email ", "company phone", "notes", "postalAddress"], {}, None) == {
        "companyPhone": "company phone"
    }
    for preset in (None, "code-crafter"):
        with pytest.raises(ValueError, match="email"):
            detect(["email", "workEmail"], {}, preset)
        assert detect(["email", "workEmail"], {"email": "workEmail"}, preset) == {
            "email": "workEmail"
        }


def test_duplicate_header_or_bad_override():
    for names in (["email", "email"], ["email", " EMAIL "], ["email", ""]):
        with pytest.raises(ValueError):
            detect(names, {}, None)
    with pytest.raises(ValueError):
        detect(["email"], {"email": "absent"}, None)
    with pytest.raises(ValueError):
        detect(["email"], {"notes": "email"}, None)


def test_presets_use_one_header_once_and_override_wins():
    assert detect(["website", "placeId", "url", "phone", "title"], {}, "compass") == {
        "domain": "website",
        "placeId": "placeId",
        "companyPhone": "phone",
        "company": "title",
    }
    assert detect(["website", "custom"], {"domain": "custom"}, "compass") == {"domain": "custom"}
    assert detect(["publicIdentifier"], {}, "harvestapi") == {"linkedin": "publicIdentifier"}
    assert detect(["publicIdentifier", "linkedinUrl"], {}, "harvestapi") == {
        "linkedin": "linkedinUrl"
    }
    assert detect(["company.domain", "company.name", "company.email"], {}, None) == {
        "domain": "company.domain",
        "company": "company.name",
    }


def from_fixture(name, entity="contact", **options):
    source_id = "store/KEY" if name.endswith(".csv") else "north"
    selector = {"sourceStores": ["store"]} if "/" in source_id else {"datasetId": "north"}
    spec = parse_spec(
        {
            **selector,
            "entity": entity,
            "suppliers": [{"id": "N", "sources": [{"id": source_id, **options}]}],
        }
    )
    return spec, {source_id: FIXTURES / name}


@pytest.mark.parametrize(
    "case,want",
    [
        (
            from_fixture("code_crafter.jsonl", preset="code-crafter"),
            {
                "email": "synthetic@example.test",
                "linkedin": "https://www.linkedin.com/in/example-test",
                "name": "Synthetic Contact",
                "domain": "example.test",
                "companyPhone": "+1-000-0000",
            },
        ),
        (
            from_fixture("compass.jsonl", "location", preset="compass"),
            {
                "placeId": "synthetic-branch",
                "domain": "https://example.test/",
                "company": "Synthetic Place",
                "companyPhone": "not-a-person-phone",
            },
        ),
        (
            from_fixture("harvestapi.jsonl", preset="harvestapi"),
            {"linkedin": "https://www.linkedin.com/in/example-test", "name": "Example Person"},
        ),
        (
            from_fixture(
                "pipeline.jsonl", mapping={"email": "Business Contact", "domain": "employer.web"}
            ),
            {"email": "pipeline@example.test", "domain": "example.test"},
        ),
        (
            from_fixture("generic.csv"),
            {
                "name": "Last,\nFirst",
                "email": "generic@example.test",
                "company": "Example, Test",
                "phone": "123",
            },
        ),
    ],
)
async def test_stream_original_value_and_preserve_resources(case, want, tmp_path, caplog):
    spec, resources = case
    path = next(iter(resources.values()))
    before = path.stat().st_mtime_ns
    (source,) = await snapshot(spec, tmp_path, resources)
    (row,) = [row async for row in read_rows(source)]
    assert row.values == want
    assert (row.number, row.source_id, row.supplier_id) == (1, next(iter(resources)), "N")
    assert source.role == "supplier" and source.count == 1
    assert source.digest == hashlib.sha256(source.path.read_bytes()).hexdigest()
    assert path.stat().st_mtime_ns == before and not caplog.records


async def test_b2b_requires_explicit_work_email_and_preserves_diagnostic_status(tmp_path):
    spec, res = from_fixture("b2b.jsonl")
    with pytest.raises(ValueError, match="email"):
        await snapshot(spec, tmp_path, res)
    spec, _ = from_fixture("b2b.jsonl", mapping={"email": "workEmail"})
    (source,) = await snapshot(spec, tmp_path, res)
    rows = [r async for r in read_rows(source)]
    assert rows[0].values == {
        "status": "found",
        "email": "b2b@example.test",
        "linkedin": "https://www.linkedin.com/in/b2b-test",
        "domain": "example.test",
    }
    assert rows[1].number == 2 and rows[1].values["status"] == "not_found"


async def test_late_header_can_change_mapping(tmp_path):
    path = tmp_path / "late.jsonl"
    path.write_bytes(
        b'{"email":"contact@example.test"}\n' * 2000 + b'{"workEmail":"other@example.test"}\n'
    )
    with pytest.raises(ValueError, match="email"):
        await snapshot(parse_spec(request()), tmp_path, {"north": path})


@pytest.mark.parametrize(
    "content",
    [
        b"email,EMAIL\nx,y\n",
        b'email\n"unfinished',
        b"email\nmore,fields\n",
        b"email\n\xff",
        b"email\nsecret\x00",
        b"\x1f\x8b\x00",
        b"email\n" + b"x" * 4_000_000,
    ],
)
async def test_reject_malformed_csv_before_comparison(tmp_path, content):
    spec, _ = from_fixture("generic.csv")
    path = tmp_path / "bad.csv"
    path.write_bytes(content)
    with pytest.raises(ValueError) as caught:
        await snapshot(spec, tmp_path, {"store/KEY": path})
    message = str(caught.value)
    row = 2 if content.startswith(b"email\n") else 1
    assert f"row {row}" in message
    assert "secret" not in message and "store/KEY" not in message
    if row == 2:
        assert "Expected 1 column" in message


@pytest.mark.parametrize(
    "content",
    [
        b"[]\n",
        b'{"email":"private","email":"other"}\n',
        b'{"email":NaN}\n',
        b"invalid private text\n",
        b'{"email":"a\x00b"}\n',
    ],
)
async def test_reject_bad_json_without_disclosing_data(tmp_path, content):
    path = tmp_path / "bad.jsonl"
    path.write_bytes(content)
    with pytest.raises(ValueError) as err:
        await snapshot(parse_spec(request()), tmp_path, {"north": path})
    assert "private" not in str(err.value)


async def test_preview_is_bounded_redacted_and_free(tmp_path, caplog):
    path = tmp_path / "sample.jsonl"
    path.write_bytes(
        b'{"email":"a@example.test","notes":"private"}\n' * 99 + b'{"name":"private"}\n' + b"\xff"
    )
    spec = parse_spec(request(action="preview"))
    result = await preview(spec, {"north": path})
    assert result["status"] == "PREVIEW"
    assert result["supplierRows"] is None and result["maximumChargeUsd"] is None
    (source,) = result["sources"]
    assert source["mapping"] == {"email": "email", "name": "name"}
    assert (source["sampledRows"], source["missingKeyRows"]) == (100, 1)
    assert source["coverage"] == {"email": 99, "name": 1}
    output = json.dumps(result)
    assert "private" not in output and "a@example.test" not in output
    assert not caplog.records and list(tmp_path.iterdir()) == [path]


async def test_preview_separates_supplier_and_crm_rows_and_quotes_exactly():
    spec = parse_spec(request(action="preview", crmDatasets=["crm"], exclusions=[{"id": "crm"}]))
    result = await preview(
        spec, {"north": FIXTURES / "code_crafter.jsonl", "crm": FIXTURES / "code_crafter.jsonl"}
    )
    assert [source["role"] for source in result["sources"]] == ["supplier", "crm"]
    assert result["supplierRows"] == 1
    assert result["minimumScanUsd"] == "0.000010" and result["maximumChargeUsd"] == "0.000230"


async def test_mixed_types_require_confirmation(tmp_path):
    spec, res = from_fixture("compass.jsonl", preset="compass")
    assert (await preview(spec, res))["sources"][0]["warnings"]
    with pytest.raises(ValueError, match="confirmEntity"):
        await snapshot(spec, tmp_path, res)
    spec.raw["confirmEntity"] = True
    assert len(await snapshot(spec, tmp_path, res)) == 1


async def test_unreadable_expired_and_empty_suppression_file(tmp_path):
    raw = request(
        crmDatasets=["crm"],
        exclusions=[{"id": "crm", "maxAgeHours": 48, "updatedAt": "2030-01-01"}],
    )
    with pytest.raises(ValueError, match=r"exclusions\[0\]\.updatedAt"):
        parse_spec(raw)
    del raw["exclusions"][0]["updatedAt"]
    spec = parse_spec(raw)
    res = {"north": FIXTURES / "code_crafter.jsonl"}
    with pytest.raises(ValueError, match="READ"):
        await snapshot(spec, tmp_path, res)
    path = res["crm"] = tmp_path / "crm.jsonl"
    path.write_bytes(b'{"email":"customer@example.test"}\n')
    now = datetime(2026, 12, 11, tzinfo=UTC)
    stamp = now.timestamp() - 48 * 3600
    os.utime(path, (stamp, stamp - 1))
    with pytest.raises(ValueError, match="stale"):
        await preview(spec, res, now=now)
    with pytest.raises(ValueError, match="stale"):
        await snapshot(spec, tmp_path, res, now=now)
    os.utime(path, (stamp, stamp))
    _, crm = await snapshot(spec, tmp_path, res, now=now)
    assert crm.role == "crm" and crm.supplier_id == "" and crm.count == 1
    path.write_bytes(b"")
    with pytest.raises(ValueError, match="empty"):
        await snapshot(spec, tmp_path, res)
    raw["exclusions"][0]["allowEmpty"] = True
    _, empty = await snapshot(parse_spec(raw), tmp_path, res)
    assert empty.count == 0


async def test_stage_empty_supplier_is_explicit(tmp_path):
    path = tmp_path / "empty.jsonl"
    path.write_bytes(b"")
    (source,) = await snapshot(parse_spec(request(action="stage")), tmp_path, {"north": path})
    assert source.count == 0 and not [row async for row in read_rows(source)]


async def test_source_changes_between_pages_and_tampered_snapshots_halt(tmp_path):
    path = tmp_path / "big.jsonl"
    path.write_bytes(b'{"email":"a@example.test"}\n' * 4001)
    spec = parse_spec(request())
    future = asyncio.create_task(snapshot(spec, tmp_path / "cache", {"north": path}))
    await asyncio.sleep(0)
    with path.open("r+b") as source:
        source.write(b'{"email":"b@example.test"}\n')
    with pytest.raises(ValueError, match="changed"):
        await future
    assert not list((tmp_path / "cache").glob("*"))
    (sound,) = await snapshot(spec, tmp_path / "cache", {"north": path})
    with pytest.raises(ValueError):
        _ = [row async for row in read_rows(replace(sound, count=4000))]
    with sound.path.open("r+b") as source:
        source.write(b'{"email":"x@example.test"}\n')
    with pytest.raises(ValueError):
        _ = [row async for row in read_rows(sound)]


async def test_disk_watermark_stops_partial_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr("lead_audit.sources.shutil.disk_usage", lambda path: (1000, 750, 250))
    spec, res = from_fixture("generic.csv")
    with pytest.raises(ValueError, match="disk"):
        await snapshot(spec, tmp_path, res)
    assert not list(tmp_path.iterdir())


async def test_trusted_paged_count_must_agree_with_sample(tmp_path):
    path = tmp_path / "sample.jsonl"
    path.write_bytes(b'{"email":"a@example.test"}\n' * 100)
    spec = parse_spec(request(action="preview"))
    result = await preview(spec, {"north": path}, counts={"north": 100_000})
    assert (result["minimumScanUsd"], result["maximumChargeUsd"]) == ("1.000000", "23.000000")
    with pytest.raises(ValueError):
        await preview(spec, {"north": path}, counts={"north": 99})


def test_reject_unselected_urls_mixed_entities_and_unsupported_saved_settings():
    for raw in [
        request(url="https://outside.example"),
        request(
            suppliers=[{"id": "N", "sources": [{"id": "north", "url": "https://outside.example"}]}]
        ),
        request(suppliers=[{"id": "N", "entity": "company"}]),
        request(savings={"avoidableActions": 2**63, "pricePerThousandUsd": "10"}),
        request(history={"scope": "c", "initialize": False}, upstreamRunId="run"),
        request(api_token="secret"),
    ]:
        with pytest.raises(ValueError):
            parse_spec(raw)


def test_status_is_not_inferred_from_an_ordinary_contact_database():
    assert detect(["workEmail", "status"], {}, None) == {"email": "workEmail"}
    assert detect(["workEmail", "status"], {"status": "status"}, None) == {
        "email": "workEmail",
        "status": "status",
    }


async def test_future_crm_metadata_is_not_fresh(tmp_path):
    file = tmp_path / "test.jsonl"
    file.write_text('{"email":"a@example.test"}\n')
    then = datetime(2026, 12, 11, tzinfo=UTC)
    future = then.timestamp() + 3600
    os.utime(file, (future, future))
    spec = parse_spec(request(crmDatasets=["crm"], exclusions=[{"id": "crm", "maxAgeHours": 48}]))
    with pytest.raises(ValueError, match="future"):
        await snapshot(spec, tmp_path, {"north": file, "crm": file}, now=then)


async def test_version_includes_changes_to_fields_outside_mapping(tmp_path):
    path = tmp_path / "flat.jsonl"
    snapshots = []
    for note in ["one", "two"]:
        path.write_text(json.dumps({"email": "one@example.test", "notes": note}) + "\n")
        snapshots.extend(await snapshot(parse_spec(request()), tmp_path, {"north": path}))
    first, second = snapshots
    assert first.digest == second.digest and first.version != second.version


async def test_empty_explicit_csv_and_escaped_newline_count_logical_rows(tmp_path):
    path = tmp_path / "leads.csv"
    path.write_text('email,name\n\n"a@example.test","First\nLast"\n')
    spec, _ = from_fixture("generic.csv")
    (source,) = await snapshot(spec, tmp_path, {"store/KEY": path})
    first, second = [row async for row in read_rows(source)]
    assert first.values == {} and first.number == 1
    assert second.number == 2 and second.values["name"] == "First\nLast"


async def test_incomplete_adapters_do_not_silently_ignore_invalid_numeric_values(tmp_path):
    path = tmp_path / "test.jsonl"
    path.write_text('{"email":"a@example.test","phone":1e999}\n')
    with pytest.raises(ValueError):
        await snapshot(parse_spec(request()), tmp_path, {"north": path})


@pytest.mark.parametrize(
    "malformed",
    [{"value": "kim@example.test"}, {}, ["kim@example.test"], []],
)
async def test_malformed_crm_email_cannot_hide_behind_valid_profile(tmp_path, malformed):
    supplier = tmp_path / "north.jsonl"
    supplier.write_text('{"email":"kim@example.test"}\n')
    crm = tmp_path / "crm.jsonl"
    crm.write_text(
        '{"email":"other@example.test"}\n'
        + json.dumps({"email": malformed, "linkedin": "kim-id"})
        + "\n"
    )
    resources = {"north": supplier, "crm": crm}
    spec = parse_spec(request(crmDatasets=["crm"], exclusions=[{"id": "crm"}]))
    with pytest.raises(ValueError, match="single string or number"):
        await snapshot(spec, tmp_path / "cache", resources)
    assert not list((tmp_path / "cache").iterdir())
    with pytest.raises(ValueError, match="single string or number"):
        await preview(spec, resources)


@pytest.mark.parametrize(
    "bad",
    [
        {"contact": {"address": {"value": "kim@example.test"}}},
        {"contact": {"address": ["kim@example.test"]}},
        {"contact": [{"address": "kim@example.test"}]},
    ],
)
async def test_nested_crm_mapping_rejects_wrong_value_or_container_type(tmp_path, bad):
    crm = tmp_path / "crm.jsonl"
    crm.write_text(
        '{"contact":{"address":"other@example.test"}}\n'
        + json.dumps({**bad, "linkedin": "kim-id"})
        + "\n"
    )
    spec = parse_spec(
        request(
            crmDatasets=["crm"], exclusions=[{"id": "crm", "mapping": {"email": "contact.address"}}]
        )
    )
    with pytest.raises(ValueError):
        await snapshot(spec, tmp_path, {"north": FIXTURES / "code_crafter.jsonl", "crm": crm})


async def test_nested_aliases_and_explicit_leaf_mapping_still_work(tmp_path):
    crm = tmp_path / "crm.jsonl"
    crm.write_text(
        '{"email":{"value":"kim@example.test"},"company":{"domain":"example.test","name":"Example"}}\n'
    )
    spec = parse_spec(
        request(
            crmDatasets=["crm"], exclusions=[{"id": "crm", "mapping": {"email": "email.value"}}]
        )
    )
    _, source = await snapshot(
        spec, tmp_path, {"north": FIXTURES / "code_crafter.jsonl", "crm": crm}
    )
    (row,) = [row async for row in read_rows(source)]
    assert row.values == {
        "email": "kim@example.test",
        "domain": "example.test",
        "company": "Example",
    }


async def test_object_only_crm_identity_field_is_not_silently_ignored(tmp_path):
    crm = tmp_path / "crm.jsonl"
    crm.write_text('{"workEmail":{"value":"kim@example.test"},"linkedin":"kim-id"}\n')
    spec = parse_spec(request(crmDatasets=["crm"], exclusions=[{"id": "crm"}]))
    with pytest.raises(ValueError):
        await snapshot(spec, tmp_path, {"north": FIXTURES / "code_crafter.jsonl", "crm": crm})
