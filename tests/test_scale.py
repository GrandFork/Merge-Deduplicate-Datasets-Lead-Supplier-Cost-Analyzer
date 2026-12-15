"""The launch mix, counted independently of the Actor and generator math."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from tools.synthetic import generate, oracle


def test_release_mix(tmp_path: Path) -> None:
    data = generate(tmp_path, rows=10_000, suppliers=2, seed=17, width=1000)
    expected = oracle(data)
    assert expected.dispositions == {
        "delivered": 8000,
        "duplicateWithin": 500,
        "duplicateAcross": 500,
        "crm": 500,
        "history": 500,
    }
    assert expected.raw == {"S00": 5000, "S01": 5000}
    assert expected.eligible == {"S00": 4000, "S01": 4500}
    assert expected.exclusive == {"S00": 3500, "S01": 4000}
    assert expected.shared == 500
    assert data.source_bytes == 10_000_000

    def addresses(path: Path) -> set[str]:
        with path.open("rb") as source:
            return {json.loads(line)["email"] for line in source}

    crm = addresses(data.resources["crm"])
    prior = set().union(*(addresses(data.resources[key]) for key in data.prior.values()))
    leads = set().union(*(addresses(data.resources[key]) for key in data.current.values()))
    assert len(crm) == len(prior) == 1000
    assert crm.isdisjoint(prior)
    assert len(crm - leads) == len(prior - leads) == 500
    assert len(leads - crm - prior) == 8000


@pytest.mark.parametrize("suppliers", [1, 2, 20])
def test_width_skew_and_seed(tmp_path: Path, suppliers: int) -> None:
    data = generate(tmp_path / "first", 400, suppliers, 17, 8000)
    copy = generate(tmp_path / "copy", 400, suppliers, 17, 8000)
    changed = generate(tmp_path / "changed", 400, suppliers, 18, 8000)
    for key, path in data.resources.items():
        assert path.read_bytes() == copy.resources[key].read_bytes()
        assert path.read_bytes() != changed.resources[key].read_bytes()
        if key in data.current.values():
            with path.open("rb") as source:
                assert all(len(line) == 8000 for line in source)
    expected = oracle(data)
    assert len(expected.raw) == suppliers
    assert min(expected.raw.values()) > 0
    assert sum(expected.raw.values()) == 400
    assert expected.dispositions["delivered"] == 320
    assert expected.shared + sum(expected.exclusive.values()) == 320
    if suppliers == 20:
        assert expected.raw["S00"] == 200
        assert max(expected.raw[s] for s in expected.raw if s != "S00") == 11


def test_missing_page_does_not_pass_oracle(tmp_path: Path) -> None:
    data = generate(tmp_path, 10_000, 2, 17, 128)
    path = data.resources["current00"]
    with path.open("r+b") as source:
        source.truncate(path.stat().st_size - 2000 * 128)
    with pytest.raises(ValueError, match="row count"):
        oracle(data)


def test_disk_reserve_before_generation(tmp_path: Path) -> None:
    with (
        patch("tools.synthetic.shutil.disk_usage", return_value=(100_000, 74_900, 25_100)),
        pytest.raises(ValueError, match="disk"),
    ):
        generate(tmp_path, 1000, 2, 17, 1000)
    assert not list(tmp_path.iterdir())


def test_oracle_catches_wrong_membership_or_output(tmp_path: Path) -> None:
    data = generate(tmp_path, 20, 2, 17, 128)
    expected = oracle(data)
    with data.resources["current00"].open("rb") as stream:
        first = json.loads(next(stream))
    lead = {"email": first["email"], "supplierIds": ["S01"], "exclusiveTo": "S01"}
    delivered = tmp_path / "dataset.jsonl"
    delivered.write_text(json.dumps(lead) + "\n")
    with pytest.raises(ValueError, match="membership"):
        expected.verify_output(delivered)
    lead.update(supplierIds=["S00"], exclusiveTo="S00")
    delivered.write_text(json.dumps(lead) + "\n")
    with pytest.raises(ValueError, match="missing"):
        expected.verify_output(delivered)
    delivered.write_text((json.dumps(lead) + "\n") * 2)
    with pytest.raises(ValueError, match="membership"):
        expected.verify_output(delivered)


@pytest.mark.parametrize("mode", ["direct", "grouped"])
async def test_benchmark_uses_fresh_state_and_reconciles(mode: str, tmp_path: Path) -> None:
    from tools.benchmark import benchmark

    report = await benchmark(
        tmp_path,
        rows=200,
        suppliers=2,
        seed=17,
        width=1000,
        mode=mode,
        order="both",
        repeat=True,
        interrupt=False,
    )
    assert "@example.test" not in json.dumps(report)
    assert report["sourceBytes"] == 200_000
    assert report["platformCostUsd"] is report["contributionPct"] is None
    assert len(report["trials"]) == 2
    for trial in report["trials"]:
        assert trial["delivered"] == 160
        assert trial["stageScanEvents"] == (200 if mode == "grouped" else 0)
        assert (trial["afterStagingDiskBytes"] is not None) == (mode == "grouped")
        assert trial["charges"] == {"source-row": 200, "new-lead": 160, "totalUsd": "0.037200"}
        assert trial["exclusive"] == {"S00": 70, "S01": 80}
        assert trial["repeat"]["delivered"] == 0
        assert trial["repeat"]["charges"]["source-row"] == 200
        assert trial["repeat"]["charges"]["totalUsd"] == "0.002000"
        assert trial["replay"]["charges"]["source-row"] == 0
        assert trial["replay"]["charges"]["new-lead"] == 0
        assert trial["peakRssBytes"] > 0
        assert trial["peakDiskBytes"] > 0
        assert trial["outputWrites"] > 0
        assert 0 < trial["maxOutputBytesPerWrite"] < 4_000_000
        assert 0 < trial["maxOutputRowsPerWrite"] <= 1000
        assert 0 < trial["maxInputRowsPerPage"] <= 2000


@pytest.mark.parametrize("mode", ["direct", "grouped"])
async def test_benchmark_interrupts_and_recovers(tmp_path: Path, mode: str) -> None:
    from tools.benchmark import benchmark

    report = await benchmark(
        tmp_path,
        rows=1400,
        suppliers=2,
        seed=17,
        width=128,
        mode=mode,
        order="reverse",
        repeat=False,
        interrupt=True,
    )
    (trial,) = report["trials"]
    assert trial["recoveredRows"] == 1000
    assert trial["delivered"] == trial["charges"]["new-lead"] == 1120
    assert trial["charges"]["source-row"] == 1400


@pytest.mark.parametrize("mode", ["direct", "grouped"])
def test_suppliers_reverse_before_input_normalization(tmp_path: Path, mode: str) -> None:
    from datetime import date

    from lead_audit.contracts import parse_spec
    from tools.benchmark import _jobs

    data = generate(tmp_path, 400, 20, 17, 128)
    jobs = _jobs(data, mode, True, date(2026, 12, 9), 1)
    assert [sid for job in jobs for sid in job.get("sourceDatasets", [])] == list(
        reversed(data.current.values())
    )
    for job in jobs:
        assert parse_spec(job).action == job["action"]


def test_cost_oracle_detects_rounding_or_extra_events() -> None:
    from tools.benchmark import _check_fees

    paid = {"source-row": 100_000, "new-lead": 80_000, "totalUsd": "18.60"}
    _check_fees(paid, 100_000, 80_000)
    with pytest.raises(ValueError, match="charge"):
        _check_fees(dict(paid, totalUsd="18.600001"), 100_000, 80_000)
    with pytest.raises(ValueError, match="charge"):
        _check_fees({**paid, "source-row": 100_001}, 100_000, 80_000)
