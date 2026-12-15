import csv
import json
import random
from decimal import Decimal
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from lead_audit.index import Index
from lead_audit.reports import analyze, export, iter_leads
from lead_audit.workbook import write_workbook
from tests.test_eligibility import acceptance
from tests.test_identity import SECRET

_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"


def read_sheets(path):
    assert path.name == "REPORT.xlsx" and 0 < path.stat().st_size < 4_000_000
    with ZipFile(path) as archive:
        assert archive.testzip() is None
        docs = {name: ET.fromstring(archive.read(name)) for name in archive.namelist()}
    assert "[Content_Types].xml" in docs
    assert docs["_rels/.rels"][0].get("Target") == "xl/workbook.xml"
    targets = {r.get("Id"): r.attrib["Target"] for r in docs["xl/_rels/workbook.xml.rels"]}
    assert "styles.xml" in targets.values()
    sheets = {}
    for sheet in docs["xl/workbook.xml"].iter(_NS + "sheet"):
        root = docs["xl/" + targets[sheet.get(_REL + "id")]]
        pane = root.find(".//" + _NS + "pane")
        assert pane is not None and pane.get("state") == "frozen"
        assert root.find(".//" + _NS + "f") is None
        if sheet.get("name") != "Summary":
            assert root.find(_NS + "autoFilter") is not None
        sheets[sheet.get("name")] = root
    return sheets, docs["xl/styles.xml"]


def cells(sheet):
    return [(c, "".join(c.itertext())) for c in sheet.iter(_NS + "c")]


def texts(sheet):
    return [text for _, text in cells(sheet)]


def table(sheet):
    rows = sheet.findall(".//" + _NS + "row")
    header = {c.attrib["r"].rstrip("0123456789"): v for c, v in cells(rows[2])}
    return [
        {header[c.attrib["r"].rstrip("0123456789")]: v for c, v in cells(row)} for row in rows[3:]
    ]


def test_all_six_sheets_align_values_with_headers_and_separate_columns(tmp_path):
    with Index(tmp_path / "db", "contact", SECRET) as db:
        spec, counts = acceptance(db)
        report = analyze(db, spec, counts)
        files = export(report, db, tmp_path)
        with (tmp_path / "dataset.jsonl").open("w") as dataset:
            for lead in iter_leads(db, spec):
                print(json.dumps(lead), file=dataset)
    sheets, styles = read_sheets(write_workbook(tmp_path, report.summary, files))
    xfs = styles.find(_NS + "cellXfs")
    borders = styles.find(_NS + "borders")

    def alignment(cell):
        xf = xfs[int(cell.get("s"))]
        fmt = xf.find(_NS + "alignment")
        border = borders[int(xf.get("borderId"))]
        assert xf.get("applyBorder") == "1"
        assert border.find(_NS + "right").get("style") == "thin"
        if fmt.get("horizontal") == "center":
            assert fmt.get("indent", "0") == "0"
        return fmt.get("horizontal")

    for name, sheet in sheets.items():
        rows = sheet.find(_NS + "sheetData")
        assert len(rows) >= 4
        headers = list(map(alignment, rows[2]))
        if name == "Summary":
            assert headers == ["center"] * 4
            assert list(map(alignment, rows[3])) == headers
            for i, row in enumerate(rows):
                if texts(row)[0] in {"Coverage", "Row outcome", "Full results"}:
                    assert list(map(alignment, row)) == list(map(alignment, rows[i + 1]))
        else:
            for row in rows[3:]:
                assert list(map(alignment, row)) == headers
                for cell in row:
                    if cell.get("t") == "n":
                        assert alignment(cell) == "center"


def test_summary_tab_links_are_internal_and_survive_optional_rows(tmp_path):
    (tmp_path / "dataset.jsonl").touch()
    for summary in ({}, {"warnings": ["Review"], "combinedCostReason": "MISSING_SPEND"}):
        sheets, _ = read_sheets(write_workbook(tmp_path, summary, []))
        sheet = sheets["Summary"]
        labels = {c.get("r"): text for c, text in cells(sheet)}
        links = sheet.findall(".//" + _NS + "hyperlink")
        assert len(links) == 4
        for link in links:
            target = labels[link.get("ref")]
            assert target in sheets
            assert link.get("location") == f"'{target}'!A1"
            assert _REL + "id" not in link.attrib
        for name, detail in sheets.items():
            if name != "Summary":
                (back,) = detail.findall(".//" + _NS + "hyperlink")
                assert back.get("ref") == "A1" and "Summary" in texts(detail)[0]
                assert back.get("location") == "'Summary'!A1"
                assert _REL + "id" not in back.attrib


def test_supplier_impact_and_review_preserve_numeric_types_and_unknown_costs(tmp_path):
    (tmp_path / "dataset.jsonl").touch()
    summary = {
        "scanned": 8,
        "delivered": 4,
        "shared": 3,
        "dispositions": {"review": 2},
        "suppliers": [
            {"id": "001", "exclusive": 1, "lossPct": "25", "costPerExclusiveUsd": "3.33333"},
            {
                "id": "002",
                "exclusive": 0,
                "lossPct": "0",
                "costPerExclusiveReason": "ZERO_DENOMINATOR",
            },
            {
                "id": "003",
                "exclusive": 0,
                "lossPct": "0",
                "costPerExclusiveReason": "MISSING_SPEND",
            },
        ],
        "charges": {"totalUsd": "0.000960"},
    }
    sheets, styles = read_sheets(write_workbook(tmp_path, summary, []))
    rows = {texts(r)[0]: r for r in sheets["Summary"].iter(_NS + "row")}
    assert texts(rows["001"]) == ["001", "1", "0.25", "3.33333"]
    assert texts(rows["002"])[3] == "No exclusive leads"
    assert texts(rows["003"])[3] == "Spend missing"
    assert texts(rows["Simulated Actor fee"])[1] == "0.000960"
    assert texts(rows["Held for review"])[1:3] == ["2", "0.25"]
    assert "Audit" in texts(rows["Held for review"])[3]
    xfs = styles.find(_NS + "cellXfs")

    def formats(row):
        return [xfs[int(c.get("s"))].get("numFmtId") for c, _ in cells(row)]

    assert formats(rows["001"]) == ["0", "3", "10", "164"]
    assert formats(rows["Held for review"]) == ["0", "3", "10", "0"]
    assert formats(rows["Simulated Actor fee"])[1] == "164"
    assert rows["001"][0].get("t") == "inlineStr"
    assert all(c.get("t") == "n" for c in rows["001"][1:])
    assert rows["002"][3].get("t") == "inlineStr"
    assert all(xfs[int(c.get("s"))].get("fillId") == "7" for c in rows["Held for review"])


def test_real_report_contains_numeric_metrics_and_only_delivered_contacts(tmp_path):
    with Index(tmp_path / "db", "contact", SECRET) as db:
        spec, counts = acceptance(db)
        report = analyze(db, spec, counts)
        files = export(report, db, tmp_path)
        with (tmp_path / "dataset.jsonl").open("w") as dataset:
            for lead in iter_leads(db, spec):
                print(json.dumps(lead), file=dataset)
    summary = {**report.summary, "demo": True, "combinedCharges": {"totalUsd": "0.00098"}}
    path = write_workbook(tmp_path, summary, files)
    sheets, styles = read_sheets(path)
    assert list(sheets) == [
        "Summary",
        "Suppliers",
        "Overlap",
        "Clean leads",
        "Audit",
        "CRM matches",
    ]
    assert {"SUPPLIERS.csv", "OVERLAP.csv", "AUDIT-*.csv", "LOST-*.csv", "dataset.jsonl"} <= set(
        texts(sheets["Summary"])
    )
    formats = {f.get("numFmtId"): f.get("formatCode") for f in styles.iter(_NS + "numFmt")}
    xfs = styles.find(_NS + "cellXfs")
    dollars = {
        Decimal(text)
        for cell, text in cells(sheets["Summary"])
        if cell.get("t", "n") == "n"
        and "$" in formats.get(xfs[int(cell.get("s", 0))].get("numFmtId"), "")
    }
    assert dollars >= {Decimal("5.5"), Decimal(22), Decimal("0.00098")}
    assert "Synthetic demo" in texts(sheets["Summary"])[1]
    assert "multiple keys" in texts(sheets["CRM matches"])[1]
    first, second = table(sheets["Suppliers"])
    assert first["Exclusive"] == "2" and Decimal(
        first["Exclusive share of delivered leads"]
    ) == Decimal("0.5")
    assert second["Exclusive"] == "1" and Decimal(second["Cost per exclusive"]) == 12
    assert table(sheets["Overlap"]) == [{"Supplier A": "A", "Supplier B": "B", "Shared leads": "1"}]
    assert len(table(sheets["Audit"])) == 10
    assert len(table(sheets["CRM matches"])) == 2
    assert all(r["Matched by"] == "email" for r in table(sheets["CRM matches"]))
    assert any(c.get("hidden") == "1" for c in sheets["Clean leads"].iter(_NS + "col"))
    assert {r["Name"] for r in table(sheets["Clean leads"])} == {"Ben", "Ada", "Cal", "Dana"}
    for sheet in sheets.values():
        assert "kim@example.test" not in texts(sheet) and "CRM ONLY" not in texts(sheet)
    first_run = path.read_bytes()
    assert write_workbook(tmp_path, summary, files).read_bytes() == first_run


def test_untrusted_values_are_literal_and_invalid_xml_characters_are_safe(tmp_path):
    label = '=HYPERLINK("file:///x","<click & go>")'
    lead = {
        "name": "@somebody\x00\x0b\ufffe",
        "email": "test@example.test",
        "phone": "+0112",
        "customId": "000045",
        "title": "-4*5",
        "company": "Søren & 李 < >",
        "supplierIds": ["a", "b"],
    }
    (tmp_path / "dataset.jsonl").write_text(json.dumps(lead) + "\n")
    summary = {"delivered": 1, "suppliers": [{"id": "1", "label": label, "spendUsd": "0"}]}
    sheets, _ = read_sheets(write_workbook(tmp_path, summary, []))
    for tab, expected in [
        ("Suppliers", {label, "1"}),
        ("Clean leads", {"+0112", "000045", "-4*5", "Søren & 李 < >", "a, b"}),
    ]:
        strings = {text for cell, text in cells(sheets[tab]) if cell.get("t") == "inlineStr"}
        assert expected <= strings
    assert any(text.startswith("@somebody") for text in texts(sheets["Clean leads"]))
    assert "Exclusive" not in texts(sheets["Suppliers"])
    assert table(sheets["Suppliers"])[0]["Spend"] == "0"


def test_no_deliveries_and_undefined_costs(tmp_path):
    (tmp_path / "dataset.jsonl").touch()
    summary = {
        "delivered": 0,
        "combinedCostReason": "ZERO_DENOMINATOR",
        "suppliers": [{"id": "a", "costPerEligibleReason": "MISSING_SPEND"}],
    }
    sheets, _ = read_sheets(write_workbook(tmp_path, summary, []))
    assert "ZERO_DENOMINATOR" in " ".join(texts(sheets["Summary"]))
    assert "MISSING_SPEND" in texts(sheets["Suppliers"])
    assert not table(sheets["Clean leads"]) and not table(sheets["CRM matches"])


def test_bounded_samples_cross_parts_and_report_the_size_shown(tmp_path):
    files = []
    for stem, header, body in [
        ("AUDIT", ["supplierId", "sourceId", "row", "disposition"], ["A", "src", 2, "crm"]),
        (
            "CRM_MATCHES",
            ["supplierId", "sourceId", "row", "crmSourceId", "crmRow", "matchedBy"],
            ["A", "src", 2, "prior", 17, "email"],
        ),
    ]:
        for part, size in [(1, 2), (2, 998)]:
            name = f"{stem}-{part:05d}.csv"
            with (tmp_path / name).open("w", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(header)
                for i in range(size):
                    writer.writerow([body[0], f"src-{part}-{i}", *body[2:]])
            files.append({"name": name, "rows": size})
    rng = random.Random(75)
    with (tmp_path / "dataset.jsonl").open("w") as dataset:
        for i in range(1000):
            # Incompressible values and a field beyond Excel's text limit.
            lead = {k: rng.randbytes(400).hex() for k in ["email", "company", "title", "domain"]}
            name = "🔍" * 35000 if not i else "Test"
            print(json.dumps({**lead, "name": name}), file=dataset)
    path = write_workbook(tmp_path, {"delivered": 1000, "suppliers": []}, files)
    sheets, _ = read_sheets(path)
    for name in ("Audit", "CRM matches", "Clean leads"):
        sheet = sheets[name]
        rows = table(sheet)
        assert 2 < len(rows) <= 500
        assert f"{len(rows):,} of 1,000" in texts(sheet)[1]
        assert max(len(v.encode("utf-16-le")) for v in texts(sheet)) <= 32767 * 2
    assert len(table(sheets["Clean leads"])) < 500
    assert len(table(sheets["Clean leads"])[0]["Name"]) == 512
    assert "src-2-0" in texts(sheets["Audit"])
    assert {"src-2-0", "prior", "17", "email"} <= set(texts(sheets["CRM matches"]))
    assert "CRM_MATCHES-*.csv" in texts(sheets["Summary"])


def test_smart_evidence_and_untrusted_numeric_looking_fields(tmp_path):
    (tmp_path / "dataset.jsonl").touch()
    (tmp_path / "AUDIT-00001.csv").write_text(
        "supplierId,sourceId,row,smartEvidence\nA,B,=2+3,SMART_REVIEW_NAME_DOMAIN\n"
    )
    files = [
        {"name": "AUDIT-00001.csv", "rows": 1},
        {"name": "SMART_MATCHES-00001.csv", "rows": 1},
    ]
    sheets, _ = read_sheets(write_workbook(tmp_path, {}, files))
    assert "SMART_MATCHES-*.csv" in texts(sheets["Summary"])
    assert "SMART_REVIEW_NAME_DOMAIN" in texts(sheets["Audit"])
    assert "=2+3" in {v for c, v in cells(sheets["Audit"]) if c.get("t") == "inlineStr"}
