"""Measure synthetic comparisons through the real local entry point and simulated meter."""

import argparse
import asyncio
import json
import resource
import shutil
import sys
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from tools.synthetic import Expected, Fixture, generate, oracle


def _jobs(data: Fixture, mode: str, reverse: bool, first: date, step: int) -> list[dict]:
    """The day before measurement populates the same direct or grouped history scope."""
    sources = data.prior if step == 0 else data.current
    order = sorted(sources, reverse=reverse)
    day = (first + timedelta(days=step)).isoformat()
    suppliers: list[dict] = [
        {"id": key, "sources": [{"id": sources[key]}], "period": day, "spendUsd": "10"}
        for key in order
    ]
    common = {"history": {"scope": "benchmark", "initialize": step == 0}, "batchId": day}
    crm = {"crmDatasets": ["crm"], "exclusions": [{"id": "crm", "type": "contact"}]}
    if mode == "direct":
        return [
            {
                **common,
                **crm,
                "action": "compare",
                "sourceDatasets": [sources[k] for k in order],
                "suppliers": suppliers,
            }
        ]

    group = {
        "id": "daily",
        "expected": sorted(sources),
        "firstWindow": first.isoformat(),
        "window": day,
    }
    jobs: list[dict] = []
    for i, supplier in enumerate(suppliers):
        sid = supplier["id"]
        jobs.append(
            {
                "action": "stage",
                "group": group,
                "suppliers": [supplier],
                "sourceDatasets": [sources[sid]],
                "batchId": day + "-" + sid,
                "history": {"scope": "benchmark", "initialize": step == 0 and i == 0},
            }
        )
    jobs.append(
        {**common, **crm, "group": group, "action": "finalize", "history": {"scope": "benchmark"}}
    )
    return jobs


def _check_counts(summary: dict, expected: Expected, output: Path, repeat: bool) -> None:
    rows = expected.fixture.rows
    counts = expected.dispositions
    if repeat:
        counts = {"history": rows - counts["crm"], "crm": counts["crm"]}
    delivered = counts.get("delivered", 0)
    if (
        summary["scanned"] != rows
        or summary["delivered"] != delivered
        or Counter(summary["dispositions"]) != Counter(counts)
        or summary["shared"] != (0 if repeat else expected.shared)
    ):
        raise ValueError("Dispositions did not match the independent count")
    if repeat:
        if output.stat().st_size:
            raise ValueError("Repeat produced unexpected output")
        return

    suppliers = summary["suppliers"]
    if sorted(s["id"] for s in suppliers) != sorted(expected.raw):
        raise ValueError("Missing supplier results")
    for result in suppliers:
        sid = result["id"]
        if result["raw"] != expected.raw[sid] or result["eligible"] != expected.eligible[sid]:
            raise ValueError("Supplier denominators did not reconcile")
        if len(suppliers) > 1:
            loss = Decimal(expected.exclusive[sid] * 100) / delivered
            if result["exclusive"] != expected.exclusive[sid] or abs(
                Decimal(result["lossPct"]) - loss
            ) > Decimal("0.005"):
                raise ValueError("Supplier loss did not reconcile")
    expected.verify_output(output)


def _check_fees(paid: dict, scanned: int, delivered: int) -> dict:
    fee = Decimal(scanned * 10 + delivered * 220) / 1_000_000
    if (
        paid["source-row"] != scanned
        or paid["new-lead"] != delivered
        or Decimal(paid["totalUsd"]) != fee
    ):
        raise ValueError("Simulated charge count or fee did not reconcile")
    return {"source-row": scanned, "new-lead": delivered, "totalUsd": f"{fee:.6f}"}


class _Interrupted(RuntimeError):
    pass


def _stop_once(event: str) -> None:
    if event == "after_append":
        raise _Interrupted()


def _disk_bytes(root: Path) -> int:
    return sum(path.stat().st_size for path in root.rglob("*") if path.is_file())


async def _measure(
    root: Path,
    expected: Expected,
    jobs: list[dict],
    *,
    seed: bool = False,
    repeat: bool = False,
    interrupt: bool = False,
) -> dict:
    from lead_audit.app import run
    from lead_audit.delivery import Ports, recover

    data = expected.fixture
    scanned = data.rows // 10 if seed else data.rows
    delivered = scanned if seed else (0 if repeat else expected.dispositions["delivered"])
    staged = 0
    started = perf_counter()
    for job in jobs[:-1]:
        stage = await run(job, Ports(root, data.resources))
        if stage["status"] != "STAGED":
            raise ValueError("Stage did not complete")
        paid = _check_fees(stage["charges"], stage["scanned"], 0)
        staged += paid["source-row"]
    stage_seconds = perf_counter() - started if len(jobs) > 1 else 0
    after_staging = _disk_bytes(root) if len(jobs) > 1 else None
    started = perf_counter()
    ports = Ports(root, data.resources, hook=_stop_once if interrupt else None)
    try:
        summary = await run(jobs[-1], ports)
    except _Interrupted:
        ports.hook = None
        if any(root.rglob("index.sqlite")):
            raise ValueError("Interrupted run retained a temporary index")
        summary = await recover(ports.run_id, ports)
    elapsed = stage_seconds + perf_counter() - started
    peak_rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform != "darwin":
        peak_rss *= 1024

    if (
        summary["status"] != "COMPLETE"
        or summary["delivered"] != delivered
        or staged != (scanned if len(jobs) > 1 else 0)
    ):
        raise ValueError("Delivery or event counts did not reconcile")
    _check_fees(summary["charges"], scanned - staged, delivered)
    combined = _check_fees(summary["combinedCharges"], scanned, delivered)
    if seed:
        return {}

    output = ports.output / "dataset.jsonl"
    _check_counts(summary, expected, output, repeat)
    diag = summary["diagnostics"]
    if (
        not 0 < diag["maxInputRowsPerPage"] <= 2000
        or diag["maxOutputRowsPerWrite"] > 1000
        or diag["maxOutputBytesPerWrite"] >= 4_000_000
        or diag["recoveredRows"] != (min(delivered, 1000) if interrupt else 0)
    ):
        raise ValueError("Page or recovery limits did not reconcile")
    manifest = summary["manifest"]
    disk = _disk_bytes(root)
    return {
        **diag,
        "seconds": round(elapsed, 4),
        "stageSeconds": round(stage_seconds, 4),
        "stageCount": len(jobs) - 1,
        "stageScanEvents": staged,
        "peakRssBytes": peak_rss,
        "peakDiskBytes": max(diag["peakDiskBytes"], disk, after_staging or 0),
        "afterStagingDiskBytes": after_staging,
        "finalDiskBytes": disk,
        "datasetBytes": output.stat().st_size,
        "reportBytes": sum(f["bytes"] for f in manifest if f["name"] != "dataset.jsonl"),
        "reportFiles": len(manifest) - 1,
        "delivered": delivered,
        "dispositions": summary["dispositions"],
        "exclusive": {s["id"]: s.get("exclusive") for s in summary["suppliers"]},
        "charges": combined,
    }


async def _replay(root: Path, data: Fixture, job: dict) -> dict:
    from lead_audit.app import run
    from lead_audit.delivery import Ports

    start = perf_counter()
    result = await run(job, Ports(root, data.resources))
    if result["status"] != "REPLAY" or result["delivered"]:
        raise ValueError("Replay was not recognized")
    charges = _check_fees(result["charges"], 0, 0)
    return {"charges": charges, "seconds": round(perf_counter() - start, 4)}


async def benchmark(
    folder: Path,
    *,
    rows: int,
    suppliers: int,
    seed: int,
    width: int,
    mode: str,
    order: str,
    repeat: bool,
    interrupt: bool,
) -> dict:
    data = generate(folder / "inputs", rows, suppliers, seed, width)
    expected = oracle(data)
    first = datetime.now(UTC).date() - timedelta(days=3)
    prior = folder / "prior"
    await _measure(prior, expected, _jobs(data, mode, False, first, 0), seed=True)
    ram = (4 if rows > 300_000 or width > 1000 else 2) * 1024**3
    target = None
    if mode == "direct" and width == 1000 and not interrupt:
        target = {100_000: 300, 300_000: 900, 1_000_000: 2700}.get(rows)
    trials = []
    for label in ["forward", "reverse"] if order == "both" else [order]:
        with TemporaryDirectory(dir=folder) as directory:
            root = Path(directory)
            shutil.copytree(prior / "state", root / "state")
            reverse = label == "reverse"
            jobs = _jobs(data, mode, reverse, first, 1)
            trial = await _measure(root, expected, jobs, interrupt=interrupt)
            trial.update(
                order=label,
                withinTime=trial["seconds"] <= target if target is not None else None,
                withinRam=trial["peakRssBytes"] <= ram * 0.85,
                withinDisk=trial["peakDiskBytes"] < ram * 2 * 0.75,
            )
            if repeat:
                trial["replay"] = await _replay(root, data, jobs[-1])
                trial["repeat"] = await _measure(
                    root, expected, _jobs(data, mode, reverse, first, 2), repeat=True
                )
            trials.append(trial)
    return {
        "environment": "local-synthetic",
        "rows": rows,
        "suppliers": suppliers,
        "seed": seed,
        "width": width,
        "mode": mode,
        "interrupted": interrupt,
        "sourceBytes": data.source_bytes,
        "crmBytes": data.resources["crm"].stat().st_size,
        "crmRows": rows // 10,
        "priorIdentities": rows // 10,
        "profileRamBytes": ram,
        "targetSeconds": target,
        "platformCostUsd": None,
        "contributionPct": None,
        "trials": trials,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, required=True)
    parser.add_argument("--suppliers", type=int, default=2)
    parser.add_argument("--seed", type=int, default=17)
    parser.add_argument("--width", type=int, default=1000)
    parser.add_argument("--mode", choices=["direct", "grouped"], default="direct")
    parser.add_argument("--order", choices=["forward", "reverse", "both"], default="forward")
    parser.add_argument(
        "--interrupt", action="store_true", help="Rebuild after first output append"
    )
    parser.add_argument(
        "--repeat", action="store_true", help="Replay, then run a fresh empty batch"
    )
    parser.add_argument("--out", type=Path, help="Save aggregate JSON instead of printing")
    options = vars(parser.parse_args())
    out = options.pop("out")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    scratch = Path(".local")
    scratch.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="benchmark-", dir=scratch) as directory:
        report = asyncio.run(benchmark(Path(directory), **options))
    aggregate = json.dumps(report, indent=2, sort_keys=True)
    if out:
        out.write_text(aggregate + "\n", encoding="utf-8")
    else:
        print(aggregate)


if __name__ == "__main__":
    main()
