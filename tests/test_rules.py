"""Supplier-only filters, original values and privacy of matching evidence."""

import csv
import json

import pytest

from lead_audit.contracts import Row, Spec, parse_spec
from lead_audit.eligibility import classify, load_exclusions
from lead_audit.index import Index, ingest, resolve
from lead_audit.presets import detect
from lead_audit.reports import analyze, export, iter_leads
from lead_audit.sources import preview, read_rows, snapshot


def spec_for(*sources, **options):
    suppliers = [{"id": key.upper(), "sources": [{"id": key}]} for key in sources]
    return Spec({"suppliers": suppliers, **options})


def jsonl(path, *rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


def test_aliases_are_unambiguous_and_plain_id_requires_opt_in():
    assert detect(["id"], {}, None) == {}
    assert detect(["id"], {"customId": "id"}, None) == {"customId": "id"}
    for alias in ["custom_id", "External ID", "crm-id"]:
        assert detect([alias], {}, None) == {"customId": alias}
    with pytest.raises(ValueError, match="Ambiguous"):
        detect(["custom_id", "externalId"], {}, None)


@pytest.mark.parametrize(
    "bad",
    [
        {"filters": None},
        {"filterMode": "or"},
        {"preserveCustomFields": "false"},
        {"filters": [None]},
        {"filters": [{"field": "phone", "op": []}]},
        {"filters": [{"field": " ", "op": "empty"}]},
        {"filters": [{"field": "secret", "op": "empty", "value": 0}]},
        {"filters": [{"field": "secret", "op": "notEmpty", "extra": False}]},
        {"filters": [{"field": "secret", "op": "in", "value": []}]},
        {"filters": [{"field": "secret", "op": "eq", "value": None}]},
        {"filters": [{"field": "secret", "op": "contains", "value": ""}]},
        {"filters": [{"field": "secret", "op": "gt", "value": "NaN"}]},
        {"filters": [{"field": "secret", "op": "gte", "value": True}]},
        {"filters": [{"field": "secret", "op": "lt", "value": float("inf")}]},
        {"filters": [{"field": "secret", "op": "empty"}] * 51},
    ],
)
def test_invalid_rule_values_are_redacted(bad):
    with pytest.raises(ValueError) as err:
        parse_spec({"datasetId": "a", **bad})
    assert "secret" not in str(err.value)


@pytest.mark.parametrize(
    ("actual", "op", "expected", "accept"),
    [
        (" straße ", "eq", "STRASSE", True),
        (False, "eq", "false", True),
        ("y", "neq", "Y", False),
        (None, "neq", "x", False),
        ("west", "contains", "ES", True),
        ("west", "notContains", "es", False),
        ("west", "startsWith", "we", True),
        ("west", "endsWith", "st", True),
        ("12.75", "gt", 12, True),
        (12, "gte", "12.0", True),
        (12, "lt", 12, False),
        ("9007199254740993", "lte", 9007199254740992, False),
        ("n/a", "gt", 0, False),
        ("inf", "gt", 0, False),
        ("NY", "in", ["NY", "CA"], True),
        ("NY", "notIn", ["ny"], False),
        (["ny", "CA"], "in", ["ca"], True),
        (["ny", "CA"], "notIn", ["NY"], False),
        (" ", "empty", None, True),
        (None, "empty", None, True),
        ([], "empty", None, True),
        (0, "notEmpty", None, True),
        (False, "empty", None, False),
    ],
)
def test_filter_operators(actual, op, expected, accept):
    from lead_audit.rules import filter_reason, validate_rules

    rule = {"field": "sample", "op": op}
    if expected is not None:
        rule["value"] = expected
    raw = {"filters": [rule]}
    validate_rules(raw)
    assert (filter_reason(raw, {"sample": actual}, {}) is None) == accept


async def test_mapped_and_nested_filter_fields_and_unknown_field(tmp_path):
    resources = {
        "a": jsonl(
            tmp_path / "a.jsonl",
            {"workEmail": "first@sample.test", "pay": {"score": 5}},
            {"workEmail": "second@sample.test", "pay": {"score": 12}},
        ),
        "b": jsonl(tmp_path / "b.jsonl", {"email": "third@sample.test"}),
    }
    filters = [
        {"field": "email", "op": "startsWith", "value": "FIRST"},
        {"field": "pay.score", "op": "gte", "value": 10},
    ]
    for mode, expected in (
        ("all", ["FILTER_RULE_2", "FILTER_RULE_1", "FILTER_RULE_1"]),
        ("any", [None, None, "FILTER_NO_MATCH"]),
    ):
        spec = spec_for("a", "b", filters=filters, filterMode=mode, preserveCustomFields=False)
        snaps = await snapshot(spec, tmp_path, resources)
        rows = [row.values for snap in snaps async for row in read_rows(snap)]
        assert [row.get("_filtered") for row in rows] == expected
        assert all("_custom" not in row for row in rows)
    wrong = spec_for("a", filters=[{"field": "privateTypo", "op": "notEmpty"}])
    with pytest.raises(ValueError, match="filter") as err:
        await snapshot(wrong, tmp_path / "scratch", resources)
    assert "privateTypo" not in str(err.value)
    assert not list((tmp_path / "scratch").iterdir())


async def test_preview_and_validation_use_selected_contact_keys(tmp_path):
    resources = {
        "a": jsonl(
            tmp_path / "a.jsonl",
            {"phone": "+1 212 555 0135", "domain": "sample.test"},
            {"externalId": "dealer-01", "domain": "sample.test"},
        )
    }
    spec = spec_for("a", matchBy=["phone", "customId"])
    detail = (await preview(spec, resources))["sources"][0]
    assert detail["missingKeyRows"] == 0 and not detail["warnings"]
    await snapshot(spec, tmp_path, resources)
    spec.raw["exclusions"] = [{"id": "crm", "type": "contact"}]
    for key in ("phone", "externalId"):
        resources["crm"] = jsonl(tmp_path / "crm.jsonl", {key: {"value": "nested"}})
        with pytest.raises(ValueError, match="single string or number"):
            await snapshot(spec, tmp_path, resources)


async def test_custom_values_keep_original_types_conflicts_and_each_origin(tmp_path):
    original = {
        "leadId": "untrusted",
        "id": 42,
        "segment": " X ",
        "_filtered": "untrusted",
        "customFields": {"bucket": [None, True, {"name": "Seller"}]},
        "x.y": 0.5,
    }
    record = {"email": "a@sample.test", "company": {"name": "Sample", "size": 0}, **original}
    resources = {
        "a": jsonl(tmp_path / "a.jsonl", record, record),
        "b": jsonl(tmp_path / "b.jsonl", {"email": "a@sample.test", "segment": "Y"}),
    }
    spec = spec_for("a", "b", preserveCustomFields=True)
    snaps = await snapshot(spec, tmp_path, resources)
    rows = [r for snap in snaps async for r in read_rows(snap)]
    with Index(tmp_path / "db", "contact", b"test") as db:
        ingest(db, rows)
        resolve(db)
        counts = classify(db, None, spec)
        assert counts.scanned == 3 and counts.delivered == 1
        (lead,) = iter_leads(db, spec)
    assert lead["leadId"] != "untrusted" and lead["company"] == "Sample"
    assert "_filtered" not in lead and "_custom" not in lead
    assert lead["customFields"] == {
        "A": [
            {"sourceId": "a", "row": i, "fields": {**original, "company": {"size": 0}}}
            for i in (1, 2)
        ],
        "B": [{"sourceId": "b", "row": 1, "fields": {"segment": "Y"}}],
    }
    assert lead["conflicts"] == ["customFields.segment"]


async def test_filters_never_remove_crm_entries_or_expose_suppressed_values(tmp_path):
    resources = {
        "a": jsonl(
            tmp_path / "a.jsonl",
            {"email": "a@sample.test", "region": "west"},
            {"email": "b@sample.test", "region": "east"},
            {"email": "c@sample.test", "region": "west"},
        ),
        "crm": jsonl(tmp_path / "crm.jsonl", {"email": "a@sample.test", "region": "private"}),
    }
    spec = spec_for(
        "a",
        exclusions=[{"id": "crm", "type": "contact"}],
        preserveCustomFields=True,
        filters=[{"field": "region", "op": "eq", "value": "West"}],
    )
    detail = (await preview(spec, resources))["sources"]
    assert [source["filteredRows"] for source in detail] == [1, 0]
    sales, crm = await snapshot(spec, tmp_path, resources)
    exclusions = [row async for row in read_rows(crm)]
    assert exclusions[0].values == {"email": "a@sample.test"}
    with Index(tmp_path / "db", "contact", b"test") as db:
        load_exclusions(db, exclusions, spec)
        ingest(db, [row async for row in read_rows(sales)])
        resolve(db)
        counts = classify(db, None, spec)
        assert counts.dispositions["filtered"] == counts.dispositions["crm"] == 1
        assert counts.delivered == 1 and counts.scanned == 3
        assert [r["email"] for r in iter_leads(db, spec)] == ["c@sample.test"]
        files = export(analyze(db, spec, counts), db, tmp_path)
    for item in files:
        text = (tmp_path / item["name"]).read_text()
        assert "@sample.test" not in text and "private" not in text
    matches = list(csv.DictReader((tmp_path / "CRM_MATCHES-00001.csv").read_text().splitlines()))
    assert matches == [
        {
            "supplierId": "A",
            "sourceId": "a",
            "row": "1",
            "crmSourceId": "crm",
            "crmRow": "1",
            "matchedBy": "email",
        }
    ]
    audit = list(csv.DictReader((tmp_path / "AUDIT-00001.csv").read_text().splitlines()))
    assert "smartEvidence" in audit[0] and audit[1]["reason"] == "FILTER_RULE_1"


def test_smart_report_uses_references_and_only_appears_when_enabled(tmp_path):
    shared = {"domain": "sample.test", "title": "Analyst"}
    rows = [
        Row("a", 3, {**shared, "email": "ada@sample.test", "name": "Ada Lovelace"}, "A"),
        Row("b", 7, {**shared, "linkedin": "ada-lovelace", "name": "Ada Lovelce"}, "B"),
    ]
    for mode in ("off", "review"):
        spec = spec_for("a", "b", smartMatching=mode)
        with Index(tmp_path / mode, "contact", b"test", config=spec.raw) as db:
            ingest(db, rows)
            resolve(db)
            files = export(analyze(db, spec, classify(db, None, spec)), db, tmp_path)
            if mode == "off":
                assert not any(item["name"].startswith("SMART_MATCHES") for item in files)
    (pair_file,) = [item for item in files if item["name"].startswith("SMART_MATCHES")]
    assert pair_file["rows"] == 1
    pairs_csv = (tmp_path / pair_file["name"]).read_text()
    assert list(csv.DictReader(pairs_csv.splitlines())) == [
        {
            "sourceId": "a",
            "row": "3",
            "candidateSourceId": "b",
            "candidateRow": "7",
            "evidence": "SMART_REVIEW_NAME_DOMAIN",
        }
    ]


async def test_preview_warns_on_absent_sample_field_without_rejecting_later_values(tmp_path):
    rows = [{"email": "one@sample.test"}] * 100 + [{"email": "two@sample.test", "score": 2}]
    resources = {"a": jsonl(tmp_path / "a.jsonl", *rows)}
    spec = spec_for("a", filters=[{"field": "score", "op": "gte", "value": 1}])
    (sample,) = (await preview(spec, resources))["sources"]
    assert sample["filteredRows"] == 100
    assert any("filter" in warning for warning in sample["warnings"])
    (snap,) = await snapshot(spec, tmp_path, resources)
    assert [row.number async for row in read_rows(snap) if "_filtered" not in row.values] == [101]


async def test_csv_preserves_blanks_punctuation_and_leading_zeroes(tmp_path):
    path = tmp_path / "values.csv"
    path.write_text('Work Email,code,notes,other\na@sample.test,001," =1,2 ",\n')
    spec = spec_for("store/rows", preserveCustomFields=True)
    (snap,) = await snapshot(spec, tmp_path, {"store/rows": path})
    (row,) = [row async for row in read_rows(snap)]
    assert json.loads(row.values["_custom"]) == {"code": "001", "notes": " =1,2 ", "other": ""}


async def test_huge_duplicate_custom_payload_stops_before_output(tmp_path):
    row = {"email": "a@sample.test", "notes": "v" * 2_000_000}
    resources = {"a": jsonl(tmp_path / "a.jsonl", row, row)}
    spec = spec_for("a", preserveCustomFields=True)
    (snap,) = await snapshot(spec, tmp_path, resources)
    with Index(tmp_path / "db", "contact", b"test") as db:
        ingest(db, [item async for item in read_rows(snap)])
        resolve(db)
        classify(db, None, spec)
        with pytest.raises(ValueError, match="single-record"):
            next(iter_leads(db, spec))
