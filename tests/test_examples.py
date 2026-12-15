import json
import zipfile
from decimal import Decimal
from pathlib import Path

import jsonschema
import pytest

from lead_audit.app import run
from lead_audit.delivery import Ports

BASE = Path(__file__).resolve().parents[1]
EXAMPLES = BASE / "examples"


def test_schema_links_and_example_contracts():
    actor = json.loads((BASE / ".actor/actor.json").read_text())
    for key in ("input", "output"):
        assert (BASE / ".actor" / actor[key]).is_file()
    schema = json.loads((BASE / ".actor" / actor["input"]).read_text())
    jsonschema.Draft7Validator.check_schema(schema)
    configs = list(EXAMPLES.glob("*.json"))
    assert len(configs) >= 5
    for config in configs:
        raw = json.loads(config.read_text())
        validator = jsonschema.Draft7Validator(schema)
        if config.stem in {"stage-a", "stage-b", "finalize"}:
            # Private-engine fixtures must never appear as choices on the Store form.
            errors = list(validator.iter_errors(raw))
            assert [(list(e.path), e.validator) for e in errors] == [(["action"], "enum")]
        else:
            validator.validate(raw)


@pytest.mark.parametrize("reverse", [True, False])
async def test_ten_row_example(tmp_path, reverse):
    (tmp_path / "synthetic-crm.jsonl").write_bytes((EXAMPLES / "crm.jsonl").read_bytes())
    resources = {
        "first": EXAMPLES / "history.jsonl",
        "agency": EXAMPLES / "supplier-a.jsonl",
        "samples/LEADS.csv": EXAMPLES / "supplier-b.csv",
        "known": tmp_path / "synthetic-crm.jsonl",
    }

    def load(name):
        return json.loads((EXAMPLES / f"{name}.json").read_text())

    def ports(id):
        return Ports(tmp_path, resources, run_id=id)

    assert (await run(load("seed"), ports("seed")))["delivered"] == 1
    spec = load("compare")
    if reverse:
        spec["suppliers"].reverse()
    sample = await run(load("preview"), ports("preview"))
    assert sample["status"] == "PREVIEW" and "@example.test" not in json.dumps(sample)
    result = await run(spec, ports("compare"))
    assert result["status"] == "COMPLETE"
    assert result["delivered"] == 4 and result["scanned"] == 10
    assert Decimal(result["combinedCostPerLeadUsd"]) == Decimal("5.50")
    assert Decimal(result["charges"]["totalUsd"]) == Decimal("0.000980")
    assert {k: v for k, v in result["dispositions"].items() if v} == {
        "delivered": 4,
        "history": 1,
        "crm": 2,
        "review": 1,
        "duplicateAcross": 1,
        "duplicateWithin": 1,
    }
    assert {s["id"]: s["exclusive"] for s in result["suppliers"]} == {"A": 2, "B": 1}
    assert {s["id"]: Decimal(s["lossPct"]) for s in result["suppliers"]} == {"A": 50, "B": 25}
    assert {s["id"]: Decimal(s["costPerExclusiveUsd"]) for s in result["suppliers"]} == {
        "A": 5,
        "B": 12,
    }
    out = ports("compare").output
    data = [json.loads(line) for line in (out / "dataset.jsonl").read_text().splitlines()]
    assert {x["name"] for x in data} == {"Ada", "Ben", "Cal", "Dana"}
    assert next(x for x in data if x["name"] == "Ben")["supplierIds"] == ["A", "B"]
    for path in out.iterdir():
        if path.suffix == ".xlsx":
            with zipfile.ZipFile(path) as workbook:
                contents = b"".join(workbook.read(name) for name in workbook.namelist()).decode()
        else:
            contents = path.read_text()
        assert "kim@example.test" not in contents.lower()
        assert "pat@example.test" not in contents.lower()
    assert (await run(spec, ports("replay")))["status"] == "REPLAY"
    assert (await run(load("next"), ports("next")))["delivered"] == 0


async def test_example_scheduled_workflow(tmp_path):
    resources = {"agency": EXAMPLES / "supplier-a.jsonl", "partners": EXAMPLES / "partner.jsonl"}
    for action, status in [("stage-a", "STAGED"), ("stage-b", "STAGED"), ("finalize", "COMPLETE")]:
        result = await run(
            json.loads((EXAMPLES / f"{action}.json").read_text()),
            Ports(tmp_path, resources, run_id=action),
        )
        assert result["status"] == status
    assert result["charges"]["source-row"] == 0
    assert result["combinedCharges"]["source-row"] == 8


async def test_portable_demo(tmp_path):
    from tools.demo import demo

    output = await demo(tmp_path)
    summary = json.loads((output / "SUMMARY.json").read_text())
    assert summary["status"] == "COMPLETE" and summary["delivered"] == 4
    assert output.name == "compare" and (output / "SUPPLIERS.csv").exists()
    assert (output.parent / "next" / "SUMMARY.json").is_file()


async def test_sample_report_verifies_fixture_before_rendering(tmp_path):
    from tools.demo import demo
    from tools.sample_report import render

    folder = await demo(tmp_path)
    output = render(folder)
    assert "$5.50" in output and "Ada" in output and "Ben" in output
    # The sample filters the delivered set by supplier. It cannot rerun CRM checks.
    assert "Exclusive share" in output and "50%" in output and "25%" in output
    assert "Only A" in output and "Only B" in output and "Both" in output
    assert "Loss if dropped" not in output and "Dropping Supplier" not in output
    assert "@example.test" not in output and "Kim" not in output
    assert "Ada" in (folder / "Sample-Comparison.html").read_text()
    with (folder / "dataset.jsonl").open("ab") as file:
        file.write(b"{}\n")
    with pytest.raises(ValueError):
        render(folder)
