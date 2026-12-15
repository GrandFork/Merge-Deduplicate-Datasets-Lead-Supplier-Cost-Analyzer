"""Verify optional workflows through the production entry point with local fixtures."""

import csv
import json
from io import BytesIO, StringIO
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import jsonschema
import pytest
from openpyxl import Workbook

from lead_audit import connections
from lead_audit.app import run
from lead_audit.delivery import Ports
from tests.test_meter import PaidHost
from tests.test_paid_platform import RAW, execute

UPLOAD = "https://api.apify.com/v2/key-value-stores/incoming/records/Team%20List.xlsx"
EXCEL = {"excelFile": UPLOAD, "sourceStores": ["incoming"]}
EXPORT = {
    "columns": [{"field": "email", "as": "Work email"}, "team", "label"],
    "sort": [{"field": "email", "direction": "desc"}],
    "lookups": [
        {
            "field": "email",
            "key": "contact",
            "rows": [{"contact": "ava@example.test", "owner": "Sales"}],
            "select": {"owner": "team"},
        }
    ],
    "calculated": [{"name": "label", "op": "upper", "args": ["name"]}],
}


def book(rows=3):
    wb = Workbook()
    src = wb.active
    src.title = "Leads"
    src.append(["email", "name"])
    for index in range(rows):
        name = ["Ava", "Ben", "Cy"][index] if index < 3 else f"User{index}"
        src.append([name.lower() + "@example.test", name])
    tab = wb.create_sheet("Suppression")
    tab.append(["email"])
    tab.append(["ben@example.test"])
    data = BytesIO()
    wb.save(data)
    return data.getvalue()


def host_with_file(rows=3):
    host = PaidHost()
    host.storages["incoming"].records["Team List.xlsx"] = book(rows)
    return host


def test_new_schema_and_defaults():
    schema = json.loads(Path(".actor/input_schema.json").read_text())
    fields = schema["properties"]
    for key in ["excelFile", "crmExcelFile"]:
        assert fields[key]["editor"] == "fileupload"
    for key in [
        "historyScope",
        "historyDays",
        "export",
        "excelSheet",
        "crmExcelSheet",
        "exportToGoogleSheets",
    ]:
        assert fields[key]["editor"] != "hidden"
    for name in ["outputSpreadsheetId", "googleServiceAccount"]:
        assert fields[name]["isSecret"] and "default" not in fields[name]
    for key in ["historyScope", "historyDays", "excelFile", "export"]:
        assert not fields[key].keys() & {"prefill", "default"}
    jsonschema.validate(
        {**EXCEL, "export": EXPORT, "historyScope": "project1", "historyDays": 7}, schema
    )


async def test_xlsx_preview_full_count_and_no_writes(tmp_path):
    host = host_with_file(103)
    result = await execute(
        host, tmp_path, dict(EXCEL, action="preview", historyScope="project", export=EXPORT)
    )
    assert result["supplierRows"] == 103
    assert not host.counts and not host.storages["state"].records
    assert not host.storages["output"].rows
    assert "EXPORT.csv" not in host.storages["report"].records
    assert not list(tmp_path.glob("*.xlsx")) and not list(tmp_path.glob("*.csv"))


async def test_two_tabs_in_one_file_with_crm_custom_export_and_actual_event_counts(tmp_path):
    host = host_with_file()
    request = dict(
        EXCEL,
        excelSheet="Leads",
        crmExcelFile=UPLOAD,
        crmExcelSheet="Suppression",
        crmStores=["incoming"],
        export=EXPORT,
    )
    result = await execute(host, tmp_path, request)
    assert result["status"] == "COMPLETE"
    assert host.counts == {"source-row": 3, "new-lead": 2} and result["dispositions"]["crm"] == 1
    records = host.storages["report"].records
    rows = list(csv.DictReader(StringIO(records["EXPORT.csv"].decode("utf-8-sig"))))
    assert [r["Work email"] for r in rows] == ["cy@example.test", "ava@example.test"]
    assert rows[-1] == {"Work email": "ava@example.test", "team": "Sales", "label": "AVA"}
    assert len(host.storages["output"].rows) == 2
    assert "REPORT.xlsx" in records and "Team List" not in str(records["SUMMARY"])


async def test_local_workbook_with_mapping_and_repeat_delivery(tmp_path):
    source = tmp_path / "original.xlsx"
    source.write_bytes(book())
    raw = {
        "historyScope": "project",
        "historyDays": 10,
        "sourceStores": ["incoming"],
        "suppliers": [
            {
                "id": "north",
                "sources": [{"excelFile": "incoming/export.xlsx", "mapping": {"email": "email"}}],
            }
        ],
    }
    for rid, n in [("one", 3), ("two", 0)]:
        result = await run(raw, Ports(tmp_path, {"incoming/export.xlsx": source}, run_id=rid))
        assert result["delivered"] == n and result["scanned"] == 3
    assert source.exists()


@pytest.mark.parametrize(
    "request_data",
    [
        {"excelFile": UPLOAD},
        dict(EXCEL, excelFile="https://example.test/sneaky.xlsx"),
        dict(EXCEL, excelFile=UPLOAD + "?token=do-not-log"),
        dict(EXCEL, excelFile="incoming/a%2Fb.xlsx"),
        dict(
            EXCEL,
            excelFile="https://api.apify.com.evil.test/v2/key-value-stores/incoming/records/a",
        ),
        dict(EXCEL, excelSheet="Wrong tab"),
        dict(EXCEL, csvText="email\nx@example.test"),
        dict(EXCEL, sourceStores=["wrong"]),
        dict(RAW, excelSheet="Alone"),
        dict(RAW, crmExcelSheet="Alone"),
        dict(RAW, exportToGoogleSheets=True),
        dict(RAW, outputSpreadsheetId="private-sheet"),
        dict(RAW, googleServiceAccount="do-not-log"),
        dict(RAW, historyDays=3),
        dict(RAW, export={"calculated": [{"op": "eval"}]}),
    ],
)
async def test_invalid_options_do_not_charge_or_leak(tmp_path, request_data):
    host = host_with_file()
    with pytest.raises(ValueError):
        await execute(host, tmp_path, request_data)
    held = host.storages["report"].records["SUMMARY"]
    assert held["status"] == "HELD" and not host.counts and not host.storages["output"].rows
    assert all(value not in str(held) for value in ("do-not-log", "private-sheet", "Wrong tab"))


async def test_nested_upload_source_and_role_boundaries(tmp_path):
    host = host_with_file()
    raw = {
        "suppliers": [
            {"id": "A", "sources": [{"excelFile": UPLOAD}]},
            {"id": "B", "sources": [{"csvText": "email\nava@example.test\n"}]},
        ],
        "sourceStores": ["incoming"],
        "exclusions": [{"excelFile": UPLOAD, "excelSheet": "Suppression"}],
    }
    with pytest.raises(ValueError):
        await execute(host, tmp_path / "denied", raw)
    assert not host.counts
    host = host_with_file()
    result = await execute(host, tmp_path / "ok", dict(raw, crmStores=["incoming"]))
    assert result["shared"] == 1 and result["delivered"] == 2


@pytest.mark.parametrize("mode", ["success", "failed", "held", "preview"])
async def test_sheet_receipt_is_separate_and_only_after_verified_compare(
    tmp_path, monkeypatch, mode
):
    from lead_audit import sheet_export

    host = PaidHost()
    config = object()
    bind = Mock(return_value=config)

    async def send(destination, folder, summary, *, export):
        assert destination is config and summary["status"] == "COMPLETE"
        assert host.storages["report"].records["SUMMARY"] == summary
        assert export == EXPORT and (folder / "EXPORT.csv").exists()
        if mode == "failed":
            raise TimeoutError("sensitive-failure")
        return {"status": "SENT", "rows": 3}

    publish = AsyncMock(side_effect=send)
    monkeypatch.setattr(sheet_export, "bind", bind)
    monkeypatch.setattr(sheet_export, "publish", publish)
    raw = dict(
        RAW,
        export=EXPORT,
        exportToGoogleSheets=True,
        googleServiceAccount="test-key",
        outputSpreadsheetId="test-id",
    )
    if mode == "preview":
        raw["action"] = "preview"
    if mode == "held":
        with pytest.raises(ValueError):
            await execute(host, tmp_path, dict(raw, maxChargeUsd="0"))
    else:
        await execute(host, tmp_path, raw)
    records = host.storages["report"].records
    if mode in {"held", "preview"}:
        publish.assert_not_called()
        assert "SHEETS_EXPORT" not in records
    else:
        publish.assert_awaited_once()
        assert records["SHEETS_EXPORT"]["status"] == ("SENT" if mode == "success" else "FAILED")
        assert records["SUMMARY"]["status"] == "COMPLETE"
        assert host.counts == {"source-row": 5, "new-lead": 3}
    assert all(s not in str(records) for s in ["test-key", "test-id", "sensitive-failure"])


def test_new_secrets_stay_out_of_normalized_input(monkeypatch):
    from lead_audit import sheet_export

    monkeypatch.setattr(sheet_export, "bind", Mock(return_value=object()))
    clean, settings = connections.extract(
        dict(
            RAW,
            exportToGoogleSheets=True,
            googleServiceAccount='{\n"private_key":"do-not-log"\n}',
            outputSpreadsheetId="private-sheet",
        ),
        hosted=True,
    )
    assert clean == RAW and settings.sheet_export is not None
    assert "do-not-log" not in repr(settings)


@pytest.mark.parametrize("action", ["preview", "compare"])
async def test_scoped_crm_requires_timestamp_before_comparison(tmp_path, action):
    host = PaidHost()
    with pytest.raises(ValueError, match="timestamped"):
        await execute(
            host,
            tmp_path,
            dict(
                RAW,
                action=action,
                historyScope="safe",
                exclusions=[{"csvText": "email\na@example.test\n"}],
            ),
        )
    assert not host.counts and not host.storages["state"].records


async def test_urls_are_inert_lookup_values_and_constants_only(tmp_path):
    host = PaidHost()
    config = {
        "lookups": [
            {
                "field": "email",
                "key": "contact",
                "rows": [{"contact": "ava@example.test", "site": "https://example.test/"}],
                "select": {"site": "link"},
            }
        ],
        "calculated": [
            {
                "name": "profile",
                "op": "concat",
                "args": [{"value": "https://example.test/profile/"}, "name"],
            }
        ],
        "columns": ["link", "profile"],
    }
    await execute(
        host, tmp_path, {"csvText": "name,email\nAva,ava@example.test\n", "export": config}
    )
    assert (
        "https://example.test/,https://example.test/profile/Ava"
        in host.storages["report"].records["EXPORT.csv"].decode()
    )
    from lead_audit.contracts import parse_spec

    with pytest.raises(ValueError, match="URL"):
        parse_spec({"datasetId": "https://example.test"})
    config["lookups"][0]["rows"][0]["password"] = "sensitive"
    with pytest.raises(ValueError, match="credentials"):
        parse_spec({"datasetId": "incoming", "export": config})


@pytest.mark.parametrize(
    "options,word",
    [
        ({"exportToGoogleSheets": True}, "service account"),
        ({"export": {"columns": ["bogus"]}}, "export field"),
        ({"export": {"columns": ["name", "name"]}}, "distinct"),
        ({"historyScope": ""}, "historyScope"),
        ({"excelFile": UPLOAD}, "READ"),
    ],
)
async def test_settings_failures_give_specific_static_advice(tmp_path, options, word):
    host = host_with_file()
    raw = options if "excelFile" in options else dict(RAW, **options)
    with pytest.raises(ValueError):
        await execute(host, tmp_path, raw)
    assert word in host.storages["report"].records["SUMMARY"]["message"]
    assert not host.calls


async def test_excel_header_failure_includes_corrective_guidance(tmp_path):
    host = host_with_file()
    wb = Workbook()
    wb.active.append(["email", "Email"])
    wb.active.append(["linda@example.test", "linda@example.test"])
    data = BytesIO()
    wb.save(data)
    host.storages["incoming"].records["Team List.xlsx"] = data.getvalue()
    with pytest.raises(ValueError):
        await execute(host, tmp_path, EXCEL)
    message = host.storages["report"].records["SUMMARY"]["message"]
    assert "header" in message and "linda" not in message and not host.counts


async def test_signed_upload_still_uses_selected_store_and_never_copies_the_signature(tmp_path):
    host = host_with_file()
    signed = UPLOAD + "?signature=privateSignature123"
    with pytest.raises(ValueError, match="READ"):
        await execute(host, tmp_path / "denied", {"excelFile": signed})
    assert not host.counts
    host = host_with_file()
    result = await execute(host, tmp_path / "accepted", dict(EXCEL, excelFile=signed))
    assert result["delivered"] == 3
    assert "privateSignature" not in repr(host.storages["report"].records)
    assert "privateSignature" not in repr(host.storages["output"].rows)


@pytest.mark.parametrize(
    "query", ["?signature=x&token=secret", "?key=abc", "?signature=a#b", "?signature="]
)
async def test_other_upload_query_parameters_are_rejected(tmp_path, query):
    host = host_with_file()
    with pytest.raises(ValueError):
        await execute(host, tmp_path, dict(EXCEL, excelFile=UPLOAD + query))
    assert not host.counts


@pytest.mark.parametrize(
    "config",
    [
        {"columns": ["customFields"]},
        {"columns": ["custom.Units"]},
        {"sort": [{"field": "custom.Units"}]},
        {"calculated": [{"name": "total", "op": "multiply", "args": ["custom.Units", 2]}]},
        {
            "lookups": [
                {
                    "field": "custom.Units",
                    "key": "qty",
                    "rows": [{"qty": "1", "cost": 5}],
                    "select": {"cost": "price"},
                }
            ]
        },
    ],
)
async def test_custom_export_cannot_request_intentionally_discarded_fields(tmp_path, config):
    host = PaidHost()
    with pytest.raises(ValueError):
        await execute(host, tmp_path, dict(RAW, preserveCustomFields=False, export=config))
    assert not host.counts
    assert (
        "Preserve original custom fields" in host.storages["report"].records["SUMMARY"]["message"]
    )


async def test_customer_export_example_is_copyable_and_charges_only_for_leads_and_scans(tmp_path):
    section = Path("README.md").read_text().split("## Prepare a CSV for your CRM", 1)[1]
    raw = json.loads(section.split("```json\n", 1)[1].split("\n```", 1)[0])
    jsonschema.validate(raw, json.loads(Path(".actor/input_schema.json").read_text()))
    host = PaidHost()
    result = await execute(host, tmp_path, raw)
    assert host.counts == {"source-row": 2, "new-lead": 2}
    assert result["charges"]["totalUsd"] == "0.00046" or result["charges"]["totalUsd"] == "0.000460"
    records = host.storages["report"].records
    assert list(csv.reader(StringIO(records["EXPORT.csv"].decode("utf-8-sig")))) == [
        ["name", "Work email", "Account owner", "Estimated USD"],
        ["Ava Lane", "ava@north.test", "Lee", "37.5"],
        ["Nia Shah", "nia@west.test", "", ""],
    ]
    assert "SHEETS_EXPORT" not in records and not host.storages["state"].records
