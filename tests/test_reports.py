import csv
import hashlib
from decimal import Decimal

import pytest

from lead_audit.contracts import Spec
from lead_audit.eligibility import classify
from lead_audit.index import Index, ingest, resolve
from lead_audit.reports import _csv, analyze, export, iter_leads
from tests.test_eligibility import acceptance
from tests.test_identity import SECRET, row


def csv_rows(folder, name):
    with (folder / name).open(encoding="utf8", newline="") as file:
        return list(csv.DictReader(file))


def test_economics_both_orders_and_manifest(tmp_path):
    results = []
    for i in (0, 1):
        folder = tmp_path / str(i)
        with Index(tmp_path / f"test{i}.sqlite", "contact", SECRET) as db:
            spec, counts = acceptance(db, reverse=bool(i))
            report = analyze(db, spec, counts)
            leads = list(iter_leads(db, spec))
            manifest = export(report, db, folder)
        results.append((report.summary, leads, manifest))
        assert [
            (s["id"], s["raw"], s["usable"], s["eligible"], s["exclusive"])
            for s in report.suppliers
        ] == [("A", 6, 5, 3, 2), ("B", 4, 3, 2, 1)]
        assert [Decimal(s["lossPct"]) for s in report.suppliers] == [50, 25]
        assert [Decimal(s["costPerExclusiveUsd"]) for s in report.suppliers] == [5, 12]
        assert report.summary["shared"] == 1
        assert Decimal(report.summary["combinedCostPerLeadUsd"]) == Decimal("5.50")
        names = {lead["leadId"]: lead["name"] for lead in leads}
        ben = next(lead for lead in leads if lead["name"] == "Ben")
        assert ben["supplierIds"] == ["A", "B"] and ben["exclusiveTo"] is None
        assert ben["title"] == "Engineer" and ben["phone"] == "999"
        assert ben["fieldSources"]["title"]["supplierId"] == "A"
        assert ben["fieldSources"]["phone"]["supplierId"] == "B"
        lost = csv_rows(folder, "LOST-00001.csv")
        assert {names[r["leadId"]] for r in lost if r["supplierId"] == "A"} == {"Ada", "Cal"}
        audit = csv_rows(folder, "AUDIT-00001.csv")
        assert len(audit) == 10 and sum(bool(a["leadId"]) for a in audit) == 6
        for item in manifest:
            data = (folder / item["name"]).read_bytes()
            assert hashlib.sha256(data).hexdigest() == item["sha256"]
            assert len(data) == item["bytes"]
            assert b"@example.test" not in data and b"CRM ONLY" not in data
    assert results[0] == results[1]


def test_three_way_overlap_zero_exclusive_and_formula(tmp_path):
    spec = Spec({"suppliers": [{"id": s, "label": " \t=1+2", "spendUsd": "1"} for s in "ABC"]})
    with Index(tmp_path / "index", "contact", SECRET) as db:
        ingest(db, (row(1, s, email="a@example.test") for s in "ABC"))
        resolve(db)
        report = analyze(db, spec, classify(db, None, spec))
        assert report.summary["coverage"] == report.summary["shared"] == 1
        assert [item["count"] for item in report.overlap] == [1, 1, 1]
        for supplier in report.suppliers:
            assert supplier["costPerExclusiveUsd"] is None
            assert supplier["costPerExclusiveReason"] == "ZERO_DENOMINATOR"
        export(report, db, tmp_path)
        assert csv_rows(tmp_path, "SUPPLIERS.csv")[0]["label"].startswith("'")
        assert not csv_rows(tmp_path, "LOST-00001.csv")


@pytest.mark.parametrize(
    "other,reason",
    [
        ({"period": "nov"}, "MISSING_SPEND"),
        ({"period": "dec", "spendUsd": "2"}, "INCOMPATIBLE_PERIOD"),
        ({"period": "nov", "scope": "other", "spendUsd": "2"}, "INCOMPATIBLE_SCOPE"),
    ],
)
def test_cost_boundaries(tmp_path, other, reason):
    spec = Spec(
        {"suppliers": [{"id": "A", "period": "nov", "spendUsd": "0"}, {"id": "B", **other}]}
    )
    with Index(tmp_path / "db", "contact", SECRET) as db:
        ingest(db, [row(1, "A", email="a@example.test"), row(1, "B", email="b@example.test")])
        resolve(db)
        report = analyze(db, spec, classify(db, None, spec))
        assert report.summary["combinedCostPerLeadUsd"] is None
        assert report.summary["combinedCostReason"] == reason
        if reason == "MISSING_SPEND":
            assert Decimal(report.suppliers[0]["costPerExclusiveUsd"]) == 0
        assert report.suppliers[1]["costPerEligibleUsd"] is None


def test_single_supplier_and_chunks(tmp_path):
    spec = Spec({"suppliers": [{"id": "A", "spendUsd": "0.000001"}]})
    with Index(tmp_path / "index", "contact", SECRET) as db:
        ingest(db, (row(i, email=f"p{i}@example.test") for i in range(1, 1002)))
        resolve(db)
        report = analyze(db, spec, classify(db, None, spec))
        assert report.suppliers[0]["newFromThisSource"] == 1001
        assert "exclusive" not in report.suppliers[0] and not report.overlap
        assert Decimal(report.suppliers[0]["costPerEligibleUsd"]) > 0
        files = export(report, db, tmp_path)
        assert all(f["rows"] <= 50_000 and f["bytes"] < 4_000_000 for f in files)
        assert [f["rows"] for f in files if f["name"].startswith("AUDIT")] == [1001]
        assert not list(tmp_path.glob("LOST*"))


def test_no_new_leads(tmp_path):
    spec = Spec({"suppliers": [{"id": s, "spendUsd": "1"} for s in "AB"]})
    with Index(tmp_path / "index", "company", SECRET) as db:
        spec.raw["entity"] = "company"
        resolve(db)
        report = analyze(db, spec, classify(db, None, spec))
        assert report.summary["coverage"] == 0
        assert report.summary["combinedCostReason"] == "ZERO_DENOMINATOR"
        assert report.suppliers[0]["lossPct"] is None
        assert report.overlap[0]["count"] == 0


@pytest.mark.parametrize(
    ("value", "total", "expected"), [("x", 50_001, [50_000, 1]), ("ø" * 1999, 1001, [999, 2])]
)
def test_report_caps_by_records_and_utf8_bytes(tmp_path, value, total, expected):
    parts = list(_csv(tmp_path, "AUDIT", ("ref",), ((value,) for _ in range(total)), split=True))
    assert [item["rows"] for item in parts] == expected
    for item in parts:
        data = (tmp_path / item["name"]).read_bytes()
        assert len(data) == item["bytes"] < 4_000_000
        assert hashlib.sha256(data).hexdigest() == item["sha256"]
        assert len(data.splitlines()) == item["rows"] + 1
