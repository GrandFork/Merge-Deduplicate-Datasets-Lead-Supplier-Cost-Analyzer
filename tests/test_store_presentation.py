"""Presentation checks exercise the customer examples without any network calls."""

import json
import re
from pathlib import Path

import pytest

from lead_audit import platform
from tests.test_platform import Host


def table(summary):
    rows = platform._totals(summary)
    assert all(set(r) == {"metric", "value"} for r in rows)
    values = {r["metric"]: r["value"] for r in rows}
    assert len(values) == len(rows)
    return values


async def test_demo_separates_supplier_spend_from_free_delivery(tmp_path):
    host = Host()
    result = await platform.execute(host, host.cfg, {"action": "demo"}, tmp_path)
    values = table(result)
    assert list(values)[:3] == ["Status", "Leads delivered", "Rows scanned"]
    assert values["Delivery rate"] == "27.27%"
    assert values["Exclusive leads"] == "2" and values["Shared leads"] == "1"
    assert values["Actor fee (demo)"] == "$0.00"
    assert values["Supplier spend"] == "$21.00"
    assert values["Cost per lead"] == "$7.00"
    assert values["Excel report"] == "REPORT.xlsx"
    assert [(s["label"], s["eligible"], s["exclusive"]) for s in result["suppliers"]] == [
        ("North", 2, 1),
        ("South", 2, 1),
    ]
    assert "@" not in json.dumps(values)


async def test_store_example_agrees_with_clean_data_and_fees(tmp_path):
    text = Path("README.md").read_text()
    example = json.loads(re.search(r"```json\n(.*?)\n```", text, re.DOTALL)[1])
    sample = re.search(r"```jsonl\n(.*?)\n```", text, re.DOTALL)[1]
    expected = [json.loads(line) for line in sample.splitlines()]
    host = Host()
    result = await platform.execute(host, host.cfg, example, tmp_path)
    actual = host.storages["output"].rows
    assert len(actual) == len(expected) == 2
    for item in expected:
        assert any(item.items() <= row.items() for row in actual)
    values = table(result)
    assert values["Delivery rate"] == "50.00%"
    assert values["Simulated Actor fee"] == "$0.000480"
    assert values["Cost per lead"] == "$10.50"
    assert values["Exclusive leads"] == values["Shared leads"] == "1"
    assert all(v in text for v in ("$0.000480", "$10.50"))
    # For a grouped finalization, the current run and whole group differ.
    result.update(action="finalize", simulated=False, charges={"totalUsd": "0.000440"})
    values = table(result)
    assert values["Actor fee this run"] == "$0.000440"
    assert values["Group fee incl. stages"] == "$0.000480"


async def test_zero_deliveries_and_partial_cents_are_unambiguous(tmp_path):
    raw = {
        "action": "compare",
        "csvText": "email\na@example.test\n",
        "exclusions": [{"csvText": "email\na@example.test\n"}],
        "suppliers": [{"id": "private-marker", "spendUsd": "0.000004"}],
        "excelReport": False,
    }
    host = Host()
    result = await platform.execute(host, host.cfg, raw, tmp_path)
    values = table(result)
    assert values["Supplier spend"] == "$0.000004"
    assert values["Delivery rate"] == "0.00%"
    assert values["Cost per lead"] == "No leads delivered"
    assert "Excel report" not in values and "Exclusive leads" not in values
    assert "private-marker" not in json.dumps(values)
    result["scanned"] = 0
    assert table(result)["Delivery rate"] == "No rows scanned"


def test_clean_and_coverage_views_are_labeled_and_narrow():
    views = json.loads(Path(".actor/dataset_schema.json").read_text())["views"]
    assert views["clean"]["transformation"]["fields"][:3] == ["name", "company", "email"]
    for name in ("clean", "coverage"):
        view = views[name]
        fields = view["transformation"]["fields"]
        labels = view["display"]["properties"]
        assert len(fields) == len(set(fields))
        assert set(labels) == set(fields)
        assert all(x["label"] for x in labels.values())
    assert views["coverage"]["transformation"]["fields"][:3] == [
        "name",
        "supplierIds",
        "exclusiveTo",
    ]
    assert views["provenance"]["transformation"] == {}


async def test_preview_counts_warnings_without_copying_source_details(tmp_path):
    host = Host()
    result = await platform.execute(
        host,
        host.cfg,
        {"action": "preview", "csvText": "name,email\nAlice,\nBob,b@example.test\n"},
        tmp_path,
    )
    values = table(result)
    assert values["Preview fee"] == "$0.00"
    assert (
        int(values["Warnings in SUMMARY"])
        == sum(len(source["warnings"]) for source in result["sources"])
        > 0
    )
    assert "Alice" not in str(values) and "@" not in str(values)
    assert "Leads delivered" not in values


async def test_exclusive_share_is_current_coverage_even_when_rerun_changes_crm_match(tmp_path):
    import csv
    from decimal import Decimal
    from io import StringIO

    from tests.test_workbook import _NS, read_sheets, table, texts

    raw = {
        "action": "compare",
        "matchBy": ["customId", "email"],
        "suppliers": [
            {"id": "A", "sources": [{"csvText": "customId,email\n001,ava@example.test\n"}]},
            {"id": "B", "sources": [{"csvText": "customId,email\n001,\n002,bea@example.test\n"}]},
        ],
        "exclusions": [{"csvText": "email\nknown@example.test\n"}],
    }
    host = Host()
    result = await platform.execute(host, host.cfg, raw, tmp_path / "both")
    assert result["delivered"] == 2 and result["shared"] == 1
    assert [Decimal(s["lossPct"]) for s in result["suppliers"]] == [0, 50]
    records = host.storages["report"].records
    lost = list(csv.DictReader(StringIO(records["LOST-00001.csv"].decode("utf-8-sig"))))
    exclusive = next(r for r in host.storages["output"].rows if r["exclusiveTo"] == "B")
    assert lost == [{"supplierId": "B", "leadId": exclusive["leadId"]}]
    other = Host()
    again = await platform.execute(
        other, other.cfg, dict(raw, suppliers=raw["suppliers"][1:]), tmp_path / "only_b"
    )
    assert again["delivered"] == 1 and again["dispositions"]["review"] == 1
    book = tmp_path / "REPORT.xlsx"
    book.write_bytes(records["REPORT.xlsx"])
    sheets, _ = read_sheets(book)
    metric = "Exclusive share of delivered leads"
    summary = {texts(row)[0]: texts(row) for row in sheets["Summary"].iter(_NS + "row")}
    assert summary["Supplier ID"][2] == metric
    assert [Decimal(summary[key][2]) for key in ("A", "B")] == [0, Decimal("0.5")]
    assert [Decimal(row[metric]) for row in table(sheets["Suppliers"])] == [0, Decimal("0.5")]


def test_only_available_actions_and_fields_are_offered():
    import jsonschema

    schema = json.loads(Path(".actor/input_schema.json").read_text())
    check = jsonschema.Draft7Validator(schema)
    props = schema["properties"]
    action = props["action"]
    assert action["prefill"] == "demo"
    assert all(check.is_valid({"action": a}) for a in ("demo", "preview", "compare"))
    assert all(not check.is_valid({"action": a}) for a in ("stage", "finalize", "purge"))
    assert len(action["enumTitles"]) == len(action["enum"]) == 3
    visible = {k for k, v in props.items() if v.get("editor") != "hidden"}
    assert not visible.intersection({"history", "group", "batchId", "confirmation"})
    assert {"maxChargeUsd", "exclusions", "webhook", "googleConnector"} <= visible


async def test_implicit_comparison_and_explicit_preview_have_different_fees(tmp_path):
    from tests.test_meter import PaidHost
    from tests.test_paid_platform import execute

    raw = {"csvText": "email\nava@example.test\n"}
    for action, counts in (({}, {"source-row": 1, "new-lead": 1}), ({"action": "preview"}, {})):
        host = PaidHost()
        result = await execute(host, tmp_path / action.get("action", "implicit"), raw | action)
        assert result["status"] == ("PREVIEW" if action else "COMPLETE")
        assert host.counts == counts


@pytest.mark.parametrize(
    "options",
    [
        {"batchId": "batch", "history": {"scope": "prior"}},
        {"action": "preview", "history": {"scope": "prior"}},
        {"action": "stage"},
        {"action": "finalize"},
        {"action": "purge"},
        {"group": {"id": "day"}},
        {"confirmation": "prior"},
    ],
)
async def test_unavailable_history_is_rejected_before_reading_a_sheet(
    tmp_path, monkeypatch, options
):
    from unittest.mock import Mock

    from lead_audit import sheets
    from tests.test_meter import PaidHost
    from tests.test_paid_platform import execute

    monkeypatch.delenv("LEAD_AUDIT_PRIVATE_STATE", raising=False)
    download = Mock(return_value="email\nava@example.test\n")
    monkeypatch.setattr(sheets, "download", download)
    host = PaidHost()
    raw = {**options, "googleSheet": "private-sheet"}
    with pytest.raises(ValueError):
        await execute(host, tmp_path, raw)
    download.assert_not_called()
    assert not host.counts and not host.storages["output"].rows
    held = host.storages["report"].records["SUMMARY"]
    assert held["status"] == "HELD" and "history" in held["message"].lower()


def test_disabled_history_cannot_bind_a_saved_connector(monkeypatch):
    from unittest.mock import Mock

    from lead_audit import connections, google_connector

    monkeypatch.delenv("LEAD_AUDIT_PRIVATE_STATE", raising=False)
    bind = Mock(side_effect=AssertionError("binding a disabled workflow"))
    monkeypatch.setattr(google_connector, "bind", bind)
    with pytest.raises(ValueError, match="history"):
        connections.extract(
            {"googleConnector": "contact-list", "history": {"scope": "prior"}}, hosted=True
        )
    bind.assert_not_called()


def test_paid_examples_and_public_price_match_the_console_minimum():
    from decimal import Decimal

    from lead_audit.billing import quote

    text = Path("README.md").read_text()
    for event, scan, delivered, per_thousand in (
        ("source-row", 1, 0, "0.01"),
        ("new-lead", 0, 1, "0.22"),
    ):
        price = quote(scan, delivered)
        assert price * 1000 == Decimal(per_thousand)
        assert f"| `{event}` | ${price:.6f} | ${per_thousand} |" in text
    assert quote(100_000, 0) == Decimal("1.00")
    assert quote(100_000, 80_000) == Decimal("18.60")
    assert "$1.00 + $17.60 = **$18.60**" in text
    assert "delivers no leads, the fee is **$1.00**" in text
