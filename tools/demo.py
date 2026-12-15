"""Reproduce the ten-row acceptance case in a fresh local root without a network."""

import asyncio
import json
import os
import shutil
import sys
from pathlib import Path
from uuid import uuid4

BASE = Path(__file__).resolve().parents[1]
SAMPLE = BASE / "examples"


async def demo(root: Path) -> Path:
    sys.path.insert(0, str(BASE / "src"))
    from lead_audit.app import run
    from lead_audit.delivery import Ports

    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    # This is a new export generated from a synthetic template. Never re-date live CRM data.
    fresh = root / "synthetic-crm.jsonl"
    shutil.copyfile(SAMPLE / "crm.jsonl", fresh)
    resources = {
        "known": fresh,
        "first": SAMPLE / "history.jsonl",
        "agency": SAMPLE / "supplier-a.jsonl",
        "samples/LEADS.csv": SAMPLE / "supplier-b.csv",
    }
    for action, run_id, expected, n in [
        ("preview", "preview", "PREVIEW", 0),
        ("seed", "seed", "COMPLETE", 1),
        ("compare", "compare", "COMPLETE", 4),
        ("compare", "replay", "REPLAY", 0),
        ("next", "next", "COMPLETE", 0),
    ]:
        cfg = json.loads((SAMPLE / (action + ".json")).read_text())
        result = await run(cfg, Ports(root, resources, run_id=run_id))
        if result["status"] != expected or result["delivered"] != n:
            raise ValueError("The synthetic check did not reconcile.")
        print(f"{run_id:8} {expected:9} {n} delivered")
    from tools.sample_report import render

    comparison = root / "runs" / "compare"
    (comparison / "Sample-Comparison.html").write_text(render(comparison), encoding="utf-8")
    return root / "runs" / "compare"


if __name__ == "__main__":
    os.umask(0o077)
    output = asyncio.run(demo(Path(".local") / ("demo-" + uuid4().hex[:8])))
    print("Open the comparison in", output)
