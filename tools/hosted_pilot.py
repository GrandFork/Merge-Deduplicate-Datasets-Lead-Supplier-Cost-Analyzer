"""Print synthetic inputs, smoke-test a private free build, or check existing buyer receipts."""

import argparse
import json
import os
import re
import sys
from decimal import Decimal
from http.client import HTTPSConnection
from pathlib import Path

RATES = {"source-row": Decimal("0.000010"), "new-lead": Decimal("0.000220")}
CAPS = {"compare": "0.000710", "zero-cap": "0", "scan-cap": "0.000050"}
PRIVATE = ("demo", "preview", "compare")
PROFILES = ("alpha", "beta")


def scenarios(profile: str) -> dict:
    base = {
        "action": "compare",
        "batchId": "pilot",
        "suppliers": [
            {
                "id": key,
                "sources": [
                    {"csvText": "email\n" + "".join(f"{name}@example.test\n" for name in names)}
                ],
            }
            for key, names in [("A", ("lee", "bea", "known")), ("B", ("lee", profile))]
        ],
        "exclusions": [{"csvText": "email\nknown@example.test\n"}],
    }
    return {
        "demo": {"action": "demo"},
        "preview": {**base, "action": "preview"},
        **{key: {**base, "maxChargeUsd": cap} for key, cap in CAPS.items()},
    }


def check(ok: object) -> None:
    if not ok:
        raise ValueError("Pilot evidence failed verification")


def identifier(value: str) -> str:
    check(isinstance(value, str) and re.fullmatch("[A-Za-z0-9]{17}", value))
    return value


def version(value: str) -> str:
    check(re.fullmatch(r"(?:0|[1-9][0-9]?)\.(?:0|[1-9][0-9]?)\.[1-9][0-9]{0,4}", value))
    return value


def count(value: int) -> int:
    check(type(value) is int and value >= 0)
    return value


def money(value: object) -> Decimal:
    amount = Decimal(str(value))
    check(amount.is_finite() and amount >= 0)
    return amount


def decode(data: bytes):
    """Reject ambiguous exports, particularly duplicate prices and counts."""

    def unique(pairs: list[tuple]) -> dict:
        result = dict(pairs)
        check(len(result) == len(pairs))
        return result

    return json.loads(data, parse_float=Decimal, object_pairs_hook=unique)


def free(info: dict | None) -> bool:
    return info is None or info.get("pricingModel") == "FREE" and not info.get("pricingPerEvent")


def reconcile(run: dict, expected: dict, buyer: bool) -> None:
    # Owner simulations must have no actual events. For buyers require settled,
    # independently itemized evidence, even when the receipt is a budget stop.
    for key in ("chargedEventCounts", "accountedChargedEventCounts"):
        counts = run[key] if buyer else run.get(key)
        if counts is None:
            check(not buyer)
            continue
        check(isinstance(counts, dict))
        # An omitted buyer event cannot establish that the settled count was zero.
        check(counts.keys() == RATES.keys() if buyer else counts.keys() <= RATES.keys())
        for name in RATES:
            check(count(counts.get(name, 0)) == (expected[name] if buyer else 0))
    if not buyer:
        check(free(run.get("pricingInfo")) and not run.get("eventUsage"))
        return
    info = run["pricingInfo"]
    check(info["pricingModel"] == "PAY_PER_EVENT")
    for key in (
        "isPPEPlatformUsagePaidByUser",
        "isPpePlatformUsagePaidByUser",
        "is_ppe_platform_usage_paid_by_user",
    ):
        check(info.get(key) is None or info[key] is False)
    definitions = info["pricingPerEvent"]["actorChargeEvents"]
    usage = run["eventUsage"]
    check(definitions.keys() == RATES.keys() and usage.keys() == RATES.keys())
    for name, price in RATES.items():
        event = definitions[name]
        check(
            event.get("isOneTimeEvent", False) is False
            and event.get("eventTieredPricingUsd") is None
        )
        check(event.get("isPrimaryEvent", False) is (name == "new-lead"))
        check(money(event["eventPriceUsd"]) == price)
        paid = money(usage[name]["eventTotalUsd"])
        check(paid == price * expected[name])


def binding(resource: dict, account: str, actor: str, resource_id: str, run_id: str) -> None:
    check(resource["id"] == identifier(resource_id) and resource["actRunId"] == run_id)
    check(resource["generalAccess"] == "RESTRICTED")
    check(resource["userId"] == account and resource["actId"] == actor)


def verify_summary_charges(summary: dict, expected: dict, total: Decimal, held: bool) -> None:
    """Budget holds must corroborate every charge, including explicit zero counts."""
    check(summary.get("billingUncertain", None if held else False) is False)
    # Only direct comparisons are in this pilot, so a combined total must agree.
    required = {"charges", "confirmedCharges", "observedEvents"} if held else {"charges"}
    for key in ("charges", "confirmedCharges", "observedEvents", "combinedCharges"):
        if key not in required and key not in summary:
            continue
        check(isinstance(summary.get(key), dict))
        evidence = summary[key]
        if key == "observedEvents":
            check(evidence.keys() == RATES.keys())
        else:
            check(set(evidence) == {*RATES, "totalUsd"} and money(evidence["totalUsd"]) == total)
        for name, n in expected.items():
            check(count(evidence[name]) == n)


def verify(
    record: dict, account: str, actor: str, build: str, profile: str, *, buyer: bool
) -> dict:
    case, run, summary = record["case"], record["run"], record["summary"]
    check(case in (CAPS if buyer else PRIVATE))
    run_id = identifier(run["id"])
    check(run["userId"] == account and run["actId"] == actor and run["buildId"] == build)
    check(run["generalAccess"] == "RESTRICTED" and summary["runId"] == run_id)
    for name, key in (("store", "defaultKeyValueStoreId"), ("dataset", "defaultDatasetId")):
        binding(record[name], account, actor, run[key], run_id)
    held = case in ("zero-cap", "scan-cap")
    check(run["status"] == ("FAILED" if held else "SUCCEEDED"))
    status = "HELD" if held else "PREVIEW" if case == "preview" else "COMPLETE"
    check(summary["status"] == status and summary["simulated"] is (not buyer))
    if held:
        check(summary.get("reasonCode") == "BUDGET_EXCEEDED")
        check(summary.get("action", "compare") == "compare")
        if "scanned" in summary:
            check(count(summary["scanned"]) == (5 if case == "scan-cap" else 0))
    else:
        check(summary.get("reasonCode") is None)
        check(summary["action"] == case)
        check(
            count(summary["supplierRows" if case == "preview" else "scanned"])
            == (11 if case == "demo" else 5)
        )

    expected_rows = {}
    if case == "demo":
        expected_rows = {"milo": "AB", "bea": "A", "nia": "B"}
    elif case == "compare":
        expected_rows = {"lee": "AB", "bea": "A", profile: "B"}
    items = record["items"]
    check(isinstance(items, list))
    if case == "compare":
        check(summary.get("batchId") == "pilot")
    elif held:
        check(summary.get("batchId", "pilot") == "pilot")
    for row in items:
        check(isinstance(row, dict))
        check(isinstance(row.get("leadId"), str) and row["leadId"].strip())
        check(
            isinstance(row.get("supplierIds"), list)
            and all(isinstance(s, str) for s in row["supplierIds"])
        )
        if case == "compare":
            check(row.get("batchId") == "pilot")
    if case != "demo":
        # Include failed-run summaries as well as nested fields in delivered rows.
        rendered = json.dumps([items, summary], default=str).casefold()
        for marker in {"known", *PROFILES} - {profile}:
            check(f"{marker}@example.test" not in rendered)
    size = len(expected_rows)
    check(
        count(summary["delivered"]) == count(record["dataset"]["itemCount"]) == len(items) == size
    )
    check(len({row["leadId"] for row in items}) == size)
    check(
        {row["email"]: sorted(row["supplierIds"]) for row in items}
        == {f"{name}@example.test": list(ids) for name, ids in expected_rows.items()}
    )

    expected = {
        "source-row": 5 if case in ("compare", "scan-cap") else 0,
        "new-lead": 3 if case == "compare" else 0,
    }
    total = sum((RATES[k] * n for k, n in expected.items()), Decimal(0))
    verify_summary_charges(summary, expected, total, held)
    reconcile(run, expected, buyer)
    usage = money(run["usageTotalUsd"])
    if buyer:
        check(usage == total == money(run["options"]["maxTotalChargeUsd"]) == Decimal(CAPS[case]))
    stats = run["stats"]
    disk = summary.get("diagnostics", {}).get("peakDiskBytes")
    # Nothing else from the run, inputs, items or errors may enter this output.
    return {
        "profile": profile,
        "case": case,
        "runId": run_id,
        "buildId": build,
        "buildNumber": version(run["buildNumber"]),
        "status": status,
        **({"reasonCode": "BUDGET_EXCEEDED", "billingUncertain": False} if held else {}),
        "durationMillis": count(stats["durationMillis"]),
        "memMaxBytes": count(stats["memMaxBytes"]),
        "sampledDiskBytes": count(disk) if disk is not None else None,
        "delivered": size,
        "simulated": not buyer,
        "charges": {**expected, "totalUsd": format(total, ".6f")},
        "usageTotalUsd": str(usage),
    }


def request(path: str, body: dict | None = None):
    """Single HTTPS exchange with no redirects, proxy settings or automatic retries."""
    connection = HTTPSConnection("api.apify.com", timeout=75)
    try:
        connection.request(
            "GET" if body is None else "POST",
            "/v2/" + path,
            None if body is None else json.dumps(body).encode(),
            {
                "Authorization": "Bearer " + os.environ["APIFY_TOKEN"],
                "Content-Type": "application/json",
            },
        )
        response = connection.getresponse()
        check(response.status in (200, 201))
        result = decode(response.read())
        if "/records/" in path or "/items?" in path:
            return result
        return result["data"]
    finally:
        connection.close()


def smoke(owner: str, actor: str, build: str, case: str) -> dict:
    check(request("users/me")["id"] == owner)
    candidate = request("actor-builds/" + build)
    check(candidate["id"] == build and candidate["userId"] == owner and candidate["actId"] == actor)
    check(candidate["status"] == "SUCCEEDED")
    number = version(candidate["buildNumber"])
    meta = request("actors/" + actor)
    check(meta["id"] == actor and meta["userId"] == owner and meta["isPublic"] is False)
    check(meta["actorPermissionLevel"] == "LIMITED_PERMISSIONS")
    prices = meta["pricingInfos"]
    check(free(meta.get("pricingInfo")) and meta.get("pricingModel", "FREE") == "FREE")
    check(isinstance(prices, list) and all(isinstance(p, dict) and free(p) for p in prices))
    started = request(
        f"actors/{actor}/runs?build={number}&maxTotalChargeUsd=0&restartOnError=false"
        "&forcePermissionLevel=LIMITED_PERMISSIONS&timeout=120&memory=2048&waitForFinish=60",
        scenarios("alpha")[case],
    )
    run_id = identifier(started["id"])
    print(f"{case} started {run_id}", file=sys.stderr, flush=True)
    path = "actor-runs/" + run_id
    run = request(path)
    for _ in range(3):
        if run["status"] not in ("READY", "RUNNING"):
            break
        run = request(path + "?waitForFinish=60")
    check(run["id"] == run_id and run["status"] == "SUCCEEDED" and run["buildNumber"] == number)
    check(run["userId"] == owner and run["actId"] == actor and run["buildId"] == build)
    check(run["generalAccess"] == "RESTRICTED" and free(run.get("pricingInfo")))
    evidence = {"case": case, "run": run}
    for name, key, prefix, suffix in (
        ("store", "defaultKeyValueStoreId", "key-value-stores", "records/SUMMARY"),
        ("dataset", "defaultDatasetId", "datasets", "items?limit=4"),
    ):
        resource = identifier(run[key])
        path = f"{prefix}/{resource}"
        evidence[name] = request(path)
        binding(evidence[name], owner, actor, resource, run_id)
        evidence["summary" if name == "store" else "items"] = request(f"{path}/{suffix}")
    return evidence


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--private", action="store_true", help="start three owner runs (platform costs apply)"
    )
    mode.add_argument("--verify", type=Path, help="offline JSON array of existing buyer receipts")
    for flag in ("owner", "actor", "build"):
        parser.add_argument("--" + flag, help=f"expected {flag} ID")
    parser.add_argument("--buyers", nargs=2, metavar=("ALPHA", "BETA"))
    args = parser.parse_args(argv)
    if not (args.private or args.verify):
        print(json.dumps({"mode": "offline-plan", **{p: scenarios(p) for p in PROFILES}}, indent=2))
        return 0
    try:
        actor, build, owner = map(identifier, (args.actor, args.build, args.owner))
        if args.private:
            check(not args.buyers and os.environ.get("APIFY_TOKEN", "").strip())
            profiles = {owner: "alpha"}
            records = (smoke(owner, actor, build, case) for case in PRIVATE)
            label = "private-simulation"
        else:
            profiles = dict(zip(map(identifier, args.buyers), PROFILES, strict=True))
            check(len(profiles) == 2 and owner not in profiles)
            records = decode(args.verify.read_bytes())
            label = "offline-buyer-reconciliation"
        pending = {(p, c) for p in profiles.values() for c in (PRIVATE if args.private else CAPS)}
        seen = set()
        seen_leads: set[str] = set()
        results = []
        for record in records:
            run = record["run"]
            account = run["userId"]
            profile = profiles[account]
            pending.remove((profile, record["case"]))
            for key in ("id", "defaultDatasetId", "defaultKeyValueStoreId"):
                check(run[key] not in seen)
                seen.add(run[key])
            results.append(verify(record, account, actor, build, profile, buyer=not args.private))
            if not args.private:
                lead_ids = {row["leadId"] for row in record["items"]}
                check(seen_leads.isdisjoint(lead_ids))
                seen_leads.update(lead_ids)
        check(not pending and len({r["buildNumber"] for r in results}) == 1)
        print(json.dumps({"mode": label, "verified": results}, indent=2))
        return 0
    except Exception:  # noqa: BLE001
        # API errors and malformed evidence can contain the entire request, keys or contacts.
        print(
            "Pilot stopped. Check the pins, run status and restricted receipts before retrying.",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
