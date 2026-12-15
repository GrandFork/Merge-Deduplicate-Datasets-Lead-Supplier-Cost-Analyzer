"""CRM export projects the delivered leads without reclassifying or changing them."""

import csv
import hashlib
import json
from copy import deepcopy

import pytest

from lead_audit.contracts import ColumnMappingError
from lead_audit.custom_export import INPUT_MESSAGES, project, validate, write_export
from lead_audit.index import Index
from lead_audit.reports import iter_leads
from tests.test_eligibility import acceptance
from tests.test_identity import SECRET


def _rows(path):
    with path.open(encoding="utf-8", newline="") as source:
        return list(csv.reader(source))


def test_chained_lookup_calculation_and_mixed_sort(tmp_path):
    config = {
        "columns": [{"field": "email", "as": "Work email"}, "team", "amount", "total"],
        "calculated": [
            {"name": "amount", "op": "multiply", "args": ["rate", "custom.Units"]},
            {"name": "total", "op": "add", "args": ["amount", 0.1]},
            {"name": "site", "op": "domain", "args": ["email"]},
        ],
        "lookups": [
            {
                "field": "site",
                "key": "host",
                "caseSensitive": False,
                "csvText": '\ufeffhost,owner,cost\nA.test,"North, West",0.20\nb.test,East,1\n',
                "select": {"owner": "team", "cost": "rate"},
            }
        ],
        "sort": [{"field": "total", "numeric": True, "direction": "desc"}, {"field": "company"}],
    }
    leads = [
        {"email": email, "company": company, "customFields": {"A": [{"fields": {"Units": units}}]}}
        for email, company, units in (
            ("no@match.test", "A", 0),
            ("x@A.test", "B", 10),
            ("y@b.test", "C", 10),
            ("m@b.test", "a", 2),
            ("a@a.test", "a", 10),
            ("f@b.test", "D", 0),
        )
    ]
    original = deepcopy(leads)
    validate(config)
    manifest = write_export(iter(leads), config, tmp_path)
    assert original == leads
    path = tmp_path / "EXPORT.csv"
    assert _rows(path) == [
        ["Work email", "team", "amount", "total"],
        ["y@b.test", "East", "10", "10.1"],
        ["m@b.test", "East", "2", "2.1"],
        ["a@a.test", "North, West", "2", "2.1"],
        ["x@A.test", "North, West", "2", "2.1"],
        ["f@b.test", "East", "0", "0.1"],
        ["no@match.test", "", "", ""],
    ]
    assert manifest == [
        {
            "name": path.name,
            "bytes": path.stat().st_size,
            "rows": 6,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        }
    ]
    assert list(tmp_path.iterdir()) == [path]


def test_json_exact_keys_missing_and_falsy_values(tmp_path):
    config = {
        "columns": ["custom.Id", "owner", "cost", "assigned", "custom.Details"],
        "lookups": [
            {
                "field": "custom.Id",
                "key": "id",
                "rows": [
                    {"id": "001", "name": "Jo", "price": 5},
                    {"id": "Ab", "name": "Kim", "price": 2},
                    {"id": 0, "name": False, "price": 0},
                    {"id": False, "name": "No", "price": None},
                ],
                "select": {"name": "owner", "price": "cost"},
            }
        ],
        "calculated": [
            {"name": "assigned", "op": "coalesce", "args": ["owner", {"value": "Open"}]}
        ],
    }
    leads = [
        {
            "customFields": {
                "B": [{"fields": {"Id": "wrong"}}],
                "A": [{"fields": {"Id": None}}, {"fields": {"Id": key, "Details": [1, False]}}],
            }
        }
        for key in ("001", 1, 0, False, "ab")
    ]
    leads.append({})
    result = list(project(leads, config, tmp_path))
    assert result[1:] == [
        ("001", "Jo", "5", "Jo", "[1,false]"),
        ("1", "", "", "Open", "[1,false]"),
        ("0", "false", "0", "false", "[1,false]"),
        ("false", "No", "", "No", "[1,false]"),
        ("ab", "", "", "Open", "[1,false]"),
        ("", "", "", "Open", ""),
    ]


def test_text_domain_math_and_invalid_operands(tmp_path):
    config = {
        "columns": ["label", "org", "balance", "share"],
        "calculated": [
            {"name": "given", "op": "trim", "args": ["custom.First"]},
            {"name": "surname", "op": "upper", "args": ["custom.Last"]},
            {"name": "suffix", "op": "lower", "args": ["title"]},
            {
                "name": "label",
                "op": "concat",
                "args": ["given", "surname", "suffix"],
                "separator": " ",
            },
            {"name": "org", "op": "domain", "args": ["domain"]},
            {"name": "balance", "op": "subtract", "args": ["customId", 1]},
            {"name": "share", "op": "divide", "args": [1, "balance"]},
        ],
    }
    leads: list[dict] = [
        {
            "title": "CEO",
            "customFields": {"s": [{"fields": {"First": " Ada ", "Last": "Love"}}]},
            "domain": "https://www.EXAMPLE.test/path",
            "customId": "5",
        },
        {"title": "VP", "customId": 1},
        {"customId": "NaN"},
        {"customId": "1e100000000"},
        {"customId": "n/a"},
    ]
    assert list(project(leads, config, tmp_path))[1:] == [
        ("Ada LOVE ceo", "example.test", "4", "0.25"),
        ("vp", "", "0", ""),
        ("", "", "", ""),
        ("", "", "", ""),
        ("", "", "", ""),
    ]


def test_quoted_headers_and_cells_are_safe_and_raw_values_preserved(tmp_path):
    config = {
        "columns": [{"field": "name", "as": "=SUM(1)"}, "phone", "owner", "note"],
        "lookups": [
            {
                "field": "email",
                "key": "x",
                "rows": [{"x": "a", "n": "  ＠user"}],
                "select": {"n": "owner"},
            }
        ],
        "calculated": [{"name": "note", "op": "concat", "args": [{"value": "\t=42\n"}, "name"]}],
    }
    lead = {"email": "a", "name": "=1", "phone": "+12123456789"}
    raw = list(project([lead], config, tmp_path))
    assert raw == [
        ("=SUM(1)", "phone", "owner", "note"),
        ("=1", "+12123456789", "  ＠user", "\t=42\n=1"),
    ]
    write_export([lead], config, tmp_path)
    assert _rows(tmp_path / "EXPORT.csv") == [
        ["'=SUM(1)", "phone", "owner", "note"],
        ["'=1", "'+12123456789", "'  ＠user", "'\t=42\n=1"],
    ]


def test_default_columns_and_stable_sort_include_derived_fields(tmp_path):
    config = {
        "sort": [{"field": "customId", "numeric": True}],
        "calculated": [{"name": "lowerName", "op": "lower", "args": ["name"]}],
    }
    leads = [
        {"name": name, "leadId": name, "customId": key, "fieldSources": {}}
        for name, key in (
            ("A", "9007199254740993"),
            ("B", "9007199254740992"),
            ("C", ""),
            ("D", "x"),
        )
    ]
    header, *data = project(leads, config, tmp_path)
    assert header == ("leadId", "name", "customId", "lowerName")
    assert [row[-1] for row in data] == ["b", "a", "c", "d"]
    assert list(project([], config, tmp_path)) == [
        ("leadId", "name", "email", "company", "lowerName")
    ]
    manifest = write_export([], {"columns": ["company", "email"]}, tmp_path)
    assert manifest[0]["rows"] == 0
    assert _rows(tmp_path / "EXPORT.csv") == [["company", "email"]]


def test_split_single_pass_and_cleanup(tmp_path):
    rows = ({"name": "M" * 2000, "customId": str(i)} for i in range(2001))
    config = {"columns": ["name", "customId"], "sort": [{"field": "customId", "numeric": True}]}
    files = write_export(rows, config, tmp_path)
    assert [part["name"] for part in files] == ["EXPORT-00001.csv", "EXPORT-00002.csv"]
    assert all(item["bytes"] < 4_000_000 and item["rows"] <= 50_000 for item in files)
    found: list[int] = []
    for item in files:
        header, *data = _rows(tmp_path / item["name"])
        assert header == ["name", "customId"]
        assert len(data) == item["rows"]
        found.extend(int(row[1]) for row in data)
    assert found == list(range(2001))
    generator = project([{"name": "A"}, {"name": "B"}], config, tmp_path)
    next(generator)
    next(generator)
    generator.close()
    assert not any(p.is_dir() for p in tmp_path.iterdir())


_JOIN = {"field": "email", "key": "id", "select": {"rep": "manager"}}
_CALC = {"name": "normal", "op": "trim", "args": ["email"]}


@pytest.mark.parametrize(
    "config",
    [
        None,
        [],
        False,
        {"unexpected": "private-data"},
        {"columns": []},
        {"columns": [None]},
        {"columns": ["private-data"]},
        {"columns": ["custom."]},
        {"columns": ["email"] * 101},
        {"columns": ["email", {"field": "name", "as": "EMAIL"}]},
        {"columns": [{"field": "name", "as": ""}]},
        {"columns": [{"field": "email", "as": "=x"}, {"field": "name", "as": "'=x"}]},
        {"columns": [{"field": [], "as": "x"}]},
        {"columns": [False]},
        {"sort": [{"field": "unknown"}]},
        {"sort": [{"field": "email", "direction": []}]},
        {"sort": [{"field": "company", "numeric": "yes"}]},
        {"sort": [{"field": "company"}] * 2},
        {"calculated": [dict(_CALC, op=[])]},
        {"calculated": [dict(_CALC, op="eval")]},
        {"calculated": [dict(_CALC, args=[True])]},
        {"calculated": [dict(_CALC, args=[{}])]},
        {"calculated": [dict(_CALC, args=[{"value": []}])]},
        {"calculated": [dict(_CALC, args=["unknown"])]},
        {"calculated": [dict(_CALC, args=["normal"])]},
        {"calculated": [dict(_CALC, op="add")]},
        {"calculated": [dict(_CALC, name="EMAIL")]},
        {"calculated": [dict(_CALC, separator=" ")]},
        {"calculated": [dict(_CALC, args=[float("inf")])]},
        {"lookups": [dict(_JOIN, rows=[{"id": 0, "rep": 0}, {"id": "0", "rep": 1}])]},
        {"lookups": [dict(_JOIN, rows=[{"id": [], "rep": "private-data"}])]},
        {"lookups": [dict(_JOIN, rows=[{"id": "", "rep": 1}])]},
        {"lookups": [dict(_JOIN, rows=[{"id": "X"}])]},
        {"lookups": [dict(_JOIN, rows=[])]},
        {"lookups": [dict(_JOIN, csvText=None)]},
        {"lookups": [dict(_JOIN, csvText="id,rep\nA,1\na,2", caseSensitive=False)]},
        {"lookups": [dict(_JOIN, csvText="id,rep\nA,1\n", rows=[])]},
        {"lookups": [dict(_JOIN, csvText="id,rep\nA,1\n", select={"rep": "name"})]},
        {"lookups": [dict(_JOIN, csvText="id,rep\nA,1\n", caseSensitive=0)]},
        {"lookups": [dict(_JOIN, csvText="id,rep,rep\nA,1,2\n")]},
        {"lookups": [dict(_JOIN, csvText="id,rep\nA,1,2\n")]},
        {"lookups": [dict(_JOIN, csvText='id,rep\nA,"private-data')]},
        {
            "lookups": [dict(_JOIN, csvText="id,rep\nA,1\n", field="normal")],
            "calculated": [dict(_CALC, args=["manager"])],
        },
        {"lookups": [dict(_JOIN, csvText="id,rep\n" + "A,private-data\n" * 160000)]},
    ],
)
def test_reject_unsafe_or_ambiguous_config_before_iteration(tmp_path, config):
    def rows():
        pytest.fail("validation must precede reading leads")
        yield {}

    for operation in (lambda: validate(config), lambda: write_export(rows(), config, tmp_path)):
        with pytest.raises(ValueError, match="export") as caught:
            operation()
        assert "private-data" not in str(caught.value)
        assert isinstance(caught.value, ColumnMappingError) or str(caught.value) in INPUT_MESSAGES


def test_calculation_size_bound(tmp_path):
    config = {
        "columns": ["c2"],
        "calculated": [
            {"name": "c1", "op": "concat", "args": ["name"] * 16},
            {"name": "c2", "op": "concat", "args": ["c1"] * 16},
        ],
    }
    with pytest.raises(ValueError, match="size"):
        write_export([{"name": "A" * 20000}], config, tmp_path)
    assert not list(tmp_path.iterdir())


def test_replay_key_order_does_not_change_projection(tmp_path):
    config = {
        "lookups": [
            dict(_JOIN, csvText="id,rep,cost\nA,1,2\n", select={"rep": "manager", "cost": "price"})
        ]
    }
    rows = [{"email": "A", "leadId": "XX"}]
    original = list(project(rows, config, tmp_path))
    assert original == list(project(rows, json.loads(json.dumps(config, sort_keys=True)), tmp_path))


def test_projects_only_classified_delivery_without_changing_dataset(tmp_path):
    config = {
        "columns": ["name", "phone", "title", "owner", "supplierIds"],
        "lookups": [
            {
                "field": "site",
                "key": "domain",
                "select": {"rep": "owner"},
                "rows": [{"domain": "example.test", "rep": "Lee"}],
            }
        ],
        "calculated": [{"name": "site", "op": "domain", "args": ["email"]}],
        "sort": [{"field": "name"}],
    }
    for reverse in (False, True):
        with Index(tmp_path / f"index-{reverse}", "contact", SECRET) as db:
            spec, counts = acceptance(db, reverse=reverse)
            before = list(iter_leads(db, spec))
            (part,) = write_export(iter_leads(db, spec), config, tmp_path)
            assert part["rows"] == counts.delivered == 4
            assert list(iter_leads(db, spec)) == before
        assert _rows(tmp_path / part["name"]) == [
            ["name", "phone", "title", "owner", "supplierIds"],
            ["Ada", "", "", "Lee", '["A"]'],
            ["Ben", "999", "Engineer", "Lee", '["A","B"]'],
            ["Cal", "", "", "Lee", '["A"]'],
            ["Dana", "", "", "Lee", '["B"]'],
        ]
