"""Compare three local exports from one metered run. Never replay a charge or append."""

import json
import re
import sys
from collections.abc import Iterator
from hashlib import sha256
from itertools import islice
from pathlib import Path

from lead_audit.delivery import charges, digest, encoded

SCAN, LEAD = EVENTS = ("source-row", "new-lead")


def _object(pairs: list[tuple]) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return obj


def _parse(text: str) -> dict:
    obj = json.loads(text, object_pairs_hook=_object)
    if not isinstance(obj, dict):
        raise TypeError("Expected a JSON object")
    return obj


def _ranges(run: dict, journal: dict) -> dict[str, list[dict]]:
    binding = {
        "account": run["userId"],
        "actorId": run["actId"],
        "runId": run["id"],
        "operationId": run["id"],
    }
    if not journal or any(not isinstance(v, str) or not v.strip() for v in binding.values()):
        raise ValueError
    ranges: dict[str, list[dict]] = {SCAN: [], LEAD: []}
    for name, item in journal.items():
        event, offset, count = item["event"], item["offset"], item["count"]
        fields = {**binding, **{k: item[k] for k in ("event", "offset", "count", "sha256")}}
        checksum = item["sha256"]
        if (
            type(offset) is not int
            or type(count) is not int
            or not 0 <= offset < offset + count < 2**63
            or name != f"BILLING-{event}-{offset}"
            or not re.fullmatch("[0-9a-f]{64}", checksum)
            or item != {**fields, "key": digest(encoded(fields)), "phase": item["phase"]}
            or item["phase"] not in ("APPENDING", "CHARGING", "CONFIRMED")
            or (event == SCAN and item["phase"] == "APPENDING")
        ):
            raise ValueError
        ranges[event].append(item)

    # Only the final intent in a serialized operation may lack a receipt.
    pending = False
    for batches in ranges.values():
        batches.sort(key=lambda r: r["offset"])
        end = 0
        for batch in batches:
            if pending or batch["offset"] != end:
                raise ValueError
            pending = batch["phase"] != "CONFIRMED"
            end += batch["count"]
    # The hosted meter submits one scan intent for the full input fingerprint.
    if len(ranges[SCAN]) > 1:
        raise ValueError
    return ranges


def _output(rows: Iterator[dict], count: int) -> tuple[int, str]:
    """Hash the canonical array without buffering a potentially large export."""
    checksum = sha256(b"[")
    seen = 0
    for row in islice(rows, count):
        if seen:
            checksum.update(b",")
        checksum.update(encoded(row))
        seen += 1
    checksum.update(b"]")
    return seen, checksum.hexdigest()


def _valid_counts(counts: object) -> bool:
    return (
        isinstance(counts, dict)
        and all(k in EVENTS for k in counts)
        and all(type(n) is int and 0 <= n < 2**63 for n in counts.values())
    )


def reconcile(run: dict, journal: dict, rows: Iterator[dict]) -> dict:
    actual = run.get("chargedEventCounts")
    if not isinstance(actual, dict) or not _valid_counts(actual):
        return {"status": "HELD", "reasons": ["invalid_totals"]}
    try:
        ranges = _ranges(run, journal)
    except (KeyError, TypeError, ValueError):
        return {"status": "HELD", "reasons": ["invalid_journal"]}

    reasons = set()
    if "accountedChargedEventCounts" in run:
        accounted = run["accountedChargedEventCounts"]
        if not _valid_counts(accounted) or any(
            accounted.get(k, 0) != actual.get(k, 0) for k in EVENTS
        ):
            reasons.add("accounting_unresolved")
    if run.get("status") != "SUCCEEDED":
        reasons.add("run_not_successful")
    confirmed, missing, held = {}, {}, {}
    dataset = verified = 0
    for event, batches in ranges.items():
        paid = actual.get(event, 0)
        confirmed[event] = end = 0
        for item in batches:
            count = item["count"]
            end += count
            if event == LEAD:
                seen, checksum = _output(rows, count)
                dataset += seen
                if seen == count and checksum == item["sha256"]:
                    verified += count
                else:
                    reasons.add("output_mismatch")
            if item["phase"] == "APPENDING":
                reasons.add("append_unresolved")
            elif item["phase"] == "CHARGING":
                if paid == end:
                    reasons.add("possible_lost_ack")
                elif item["offset"] < paid < end:
                    reasons.add("partial_charge")
                else:
                    reasons.add("charge_unresolved")
            elif paid < end:
                reasons.add("confirmed_count_mismatch")
            elif event == SCAN or verified == end:
                confirmed[event] = end
        if paid > end:
            reasons.add("excess_charge")
        missing[event] = max(0, end - paid)
        held[event] = paid - confirmed[event]

    extra = sum(1 for _ in rows)
    if extra:
        reasons.add("extra_output")
    return {
        "status": "HELD" if reasons else "MATCHED",
        "reasons": sorted(reasons),
        "datasetRows": dataset + extra,
        "verifiedRows": verified,
        "charged": charges(actual.get(SCAN, 0), actual.get(LEAD, 0)),
        "confirmed": charges(confirmed[SCAN], confirmed[LEAD]),
        "missing": charges(missing[SCAN], missing[LEAD]),
        "held": charges(held[SCAN], held[LEAD]),
    }


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print("Usage: python -m tools.reconcile_hosted RUN.json JOURNAL.json DATASET.ndjson")
        return 2
    run_path, journal_path, dataset_path = map(Path, argv)
    try:
        run = _parse(run_path.read_text(encoding="utf-8"))
        journal = _parse(journal_path.read_text(encoding="utf-8"))
        with dataset_path.open(encoding="utf-8") as dataset:
            report = reconcile(run.get("data", run), journal, (_parse(line) for line in dataset))
    except (OSError, ValueError, TypeError, AttributeError, RecursionError):
        report = {"status": "HELD", "reasons": ["unreadable_export"]}
    print(json.dumps(report, sort_keys=True))
    return int(report["status"] != "MATCHED")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
