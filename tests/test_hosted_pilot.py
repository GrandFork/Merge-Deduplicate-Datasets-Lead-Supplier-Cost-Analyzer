import json
from urllib.parse import parse_qs, urlsplit

import pytest

from tools import hosted_pilot as pilot

ACTOR, BUILD, OWNER = "a" * 17, "b" * 17, "c" * 17
FIRST, SECOND = "d" * 17, "e" * 17
PIN = ["--owner", OWNER, "--actor", ACTOR, "--build", BUILD]
SECRET = "DO-NOT-ECHO"


def sample(case="compare", account=FIRST, profile="alpha", index=1, buyer=True):
    run_id, ds, kv = [str(100 * index + i).zfill(17) for i in range(3)]
    binding = {"userId": account, "actId": ACTOR, "generalAccess": "RESTRICTED"}
    held = case in ("zero-cap", "scan-cap")
    scanned = 0 if case == "zero-cap" else 5
    delivered = 0 if held else 3
    events = {"source-row": scanned, "new-lead": delivered}
    usd = {"zero-cap": "0", "scan-cap": "0.000050"}.get(case, "0.000710")
    run = {
        **binding,
        "id": run_id,
        "status": "FAILED" if held else "SUCCEEDED",
        "buildId": BUILD,
        "buildNumber": "0.3.4",
        "defaultDatasetId": ds,
        "defaultKeyValueStoreId": kv,
        "usageTotalUsd": usd if buyer else "0.01",
        "stats": {"durationMillis": 100, "memMaxBytes": 300},
        "options": {"maxTotalChargeUsd": usd if buyer else 0},
        "statusMessage": SECRET,
    }
    if buyer:
        run.update(
            pricingInfo={
                "pricingModel": "PAY_PER_EVENT",
                "isPPEPlatformUsagePaidByUser": False,
                "pricingPerEvent": {
                    "actorChargeEvents": {
                        "source-row": {"eventPriceUsd": 0.000010},
                        "new-lead": {"eventPriceUsd": 0.000220, "isPrimaryEvent": True},
                    }
                },
            },
            chargedEventCounts=dict(events),
            accountedChargedEventCounts=dict(events),
            eventUsage={
                "source-row": {"eventTotalUsd": "0.000050" if scanned else "0"},
                "new-lead": {"eventTotalUsd": "0.000660" if delivered else "0"},
            },
        )
    summary = {
        "status": "HELD" if held else "COMPLETE",
        "batchId": "pilot",
        "action": "compare",
        "runId": run_id,
        "scanned": scanned,
        "delivered": delivered,
        "charges": {**events, "totalUsd": usd},
        "simulated": not buyer,
        "diagnostics": {"peakDiskBytes": 250},
        "message": SECRET,
    }
    if held:
        summary.update(
            reasonCode="BUDGET_EXCEEDED",
            billingUncertain=False,
            confirmedCharges={**events, "totalUsd": usd},
            observedEvents=dict(events),
        )
    items = (
        []
        if held
        else [
            {
                "email": f"{name}@example.test",
                "leadId": f"{profile}-{name}",
                "supplierIds": list(ids),
                "batchId": "pilot",
            }
            for name, ids in [("lee", "AB"), ("bea", "A"), (profile, "B")]
        ]
    )
    return {
        "case": case,
        "run": run,
        "summary": summary,
        "dataset": {**binding, "actRunId": run_id, "id": ds, "itemCount": delivered},
        "store": {**binding, "actRunId": run_id, "id": kv},
        "items": items,
    }


def test_default_is_synthetic_and_offline(monkeypatch, capsys):
    monkeypatch.setenv("APIFY_TOKEN", SECRET)
    monkeypatch.setattr("socket.getaddrinfo", lambda *_: pytest.fail("network request"))
    assert pilot.main([]) == 0
    output = capsys.readouterr().out
    assert SECRET not in output
    plan = json.loads(output)
    assert plan["mode"] == "offline-plan"
    assert plan["alpha"]["compare"]["maxChargeUsd"] == "0.000710"
    assert plan["beta"]["scan-cap"]["maxChargeUsd"] == "0.000050"


def test_buyer_evidence(tmp_path, monkeypatch, capsys):
    records = [
        sample(case, user, profile, 3 * i + j)
        for i, (user, profile) in enumerate([(FIRST, "alpha"), (SECOND, "beta")])
        for j, case in enumerate(["compare", "zero-cap", "scan-cap"], 1)
    ]
    file = tmp_path / "receipts.json"
    file.write_text(json.dumps(records))
    monkeypatch.setenv("APIFY_TOKEN", SECRET)
    monkeypatch.setattr("socket.getaddrinfo", lambda *_: pytest.fail("network request"))
    args = [*PIN, "--verify", str(file), "--buyers", FIRST, SECOND]
    assert pilot.main(args) == 0
    output = capsys.readouterr().out
    assert all(v not in output for v in [SECRET, FIRST, SECOND, "example.test"])
    results = json.loads(output)["verified"]
    assert len(results) == 6
    for item in results:
        if item["case"] in ("zero-cap", "scan-cap"):
            assert item["reasonCode"] == "BUDGET_EXCEEDED"
            assert item["billingUncertain"] is False
    assert pilot.main([*args[:-1], FIRST]) != 0
    file.write_text(json.dumps(records).replace('"itemCount": 3', '"itemCount": 4,"itemCount": 3'))
    assert pilot.main(args) != 0
    records.pop()
    file.write_text(json.dumps(records))
    assert pilot.main(args) != 0


@pytest.mark.parametrize(
    "mutate",
    [
        lambda e: e["run"]["chargedEventCounts"].update({"source-row": 4}),
        lambda e: e["run"]["accountedChargedEventCounts"].update({"new-lead": 1}),
        lambda e: e["run"]["eventUsage"].pop("source-row"),
        lambda e: e["run"]["options"].update(maxTotalChargeUsd="0.000709"),
        lambda e: e["run"].update(usageTotalUsd="0.000709"),
        lambda e: e["run"]["pricingInfo"].update(isPPEPlatformUsagePaidByUser=True),
        lambda e: e["run"]["pricingInfo"]["pricingPerEvent"]["actorChargeEvents"].update(extra={}),
        lambda e: e["summary"].update(simulated=True),
        lambda e: e["summary"].update(status="HELD"),
        lambda e: e["summary"].update(billingUncertain=True),
        lambda e: e["summary"].update(billingUncertain=0),
        lambda e: e["summary"].update(confirmedCharges={**e["summary"]["charges"], "new-lead": 2}),
        lambda e: e["summary"].update(observedEvents={"source-row": 5, "new-lead": 2}),
        lambda e: e["summary"]["charges"].update(totalUsd="0.000670"),
        lambda e: e["store"].update(userId=SECOND),
        lambda e: e["dataset"].update(generalAccess="FOLLOW_USER_SETTING"),
        lambda e: e["dataset"].update(actRunId=SECOND),
        lambda e: e["items"][-1].update(email="beta@example.test"),
        lambda e: e["items"][0].update(customFields={"note": ["BETA@example.test"]}),
        lambda e: e["items"][1].update(customFields={"other": "known@example.test"}),
        lambda e: e["items"].pop(),
    ],
)
def test_no_partial_or_cross_account_evidence(mutate):
    record = sample()
    mutate(record)
    with pytest.raises(ValueError):
        pilot.verify(record, FIRST, ACTOR, BUILD, "alpha", buyer=True)


@pytest.mark.parametrize("case", ["zero-cap", "scan-cap"])
@pytest.mark.parametrize(
    "mutate",
    [
        lambda s: s.pop("reasonCode"),
        lambda s: s.update(reasonCode="FAILED_VALIDATION"),
        lambda s: s.pop("billingUncertain"),
        lambda s: s.update(billingUncertain=True),
        lambda s: s.update(billingUncertain=0),
        lambda s: s.pop("observedEvents"),
        lambda s: s.pop("confirmedCharges"),
        lambda s: s["observedEvents"].update({"new-lead": 1}),
        lambda s: s["observedEvents"].update({"new-lead": False}),
        lambda s: s["confirmedCharges"].update({"source-row": 1}),
        lambda s: s["confirmedCharges"].update(totalUsd="0.02"),
        lambda s: s["confirmedCharges"].update({"new-lead": False}),
    ],
)
def test_budget_stop_requires_definitive_reason_and_settled_charges(case, mutate):
    record = sample(case)
    mutate(record["summary"])
    with pytest.raises(ValueError):
        pilot.verify(record, FIRST, ACTOR, BUILD, "alpha", buyer=True)


@pytest.mark.parametrize("case", ["compare", "zero-cap", "scan-cap"])
async def test_verify_actual_metered_summary_against_synthetic_buyer_export(tmp_path, case):
    from tests.test_meter import PaidHost
    from tests.test_paid_platform import execute

    record = sample(case)
    request = pilot.scenarios("alpha")[case]
    host = PaidHost(cap=request["maxChargeUsd"])
    host.next_run(record["run"]["id"])
    # The synthetic platform starts both counters at zero, before any charges.
    # A real export with missing event keys must remain unverified.
    host.counts.update(dict.fromkeys(pilot.RATES, 0))
    host.cfg.user_id, host.cfg.actor_id = FIRST, ACTOR
    for key in ("report", "output", "runlock"):
        meta = host.storages[key].meta
        meta.user_id, meta.act_id = FIRST, ACTOR
    if case == "compare":
        await execute(host, tmp_path, request)
    else:
        with pytest.raises(ValueError, match="budget"):
            await execute(host, tmp_path, request)
    record["summary"] = host.storages["report"].records["SUMMARY"]
    record["items"] = host.storages["output"].rows
    record["run"]["chargedEventCounts"] = host.counts
    pilot.verify(record, FIRST, ACTOR, BUILD, "alpha", buyer=True)


@pytest.fixture
def host(monkeypatch):
    actor = {
        "id": ACTOR,
        "userId": OWNER,
        "isPublic": False,
        "actorPermissionLevel": "LIMITED_PERMISSIONS",
        "pricingInfos": [],
    }
    build = {
        "id": BUILD,
        "actId": ACTOR,
        "userId": OWNER,
        "buildNumber": "0.3.4",
        "status": "SUCCEEDED",
    }
    data = {"users/me": {"id": OWNER}, f"actors/{ACTOR}": actor, f"actor-builds/{BUILD}": build}
    posts = []

    def request(path, body=None):
        if body is None:
            return data[path]
        url = urlsplit(path)
        assert url.path == f"actors/{ACTOR}/runs"
        params = parse_qs(url.query)
        assert params["build"] == ["0.3.4"] and params["maxTotalChargeUsd"] == ["0"]
        assert SECRET not in json.dumps(body)
        posts.append(body["action"])
        record = sample(account=OWNER, index=len(posts), buyer=False)
        run, summary = record["run"], record["summary"]
        if body["action"] != "compare":
            summary.update(
                action=body["action"], charges={"new-lead": 0, "source-row": 0, "totalUsd": "0"}
            )
            if body["action"] == "preview":
                summary.update(status="PREVIEW", delivered=0, supplierRows=5)
                record["items"] = []
                record["dataset"]["itemCount"] = 0
            else:
                summary.update(scanned=11)
                record["items"][0]["email"] = "milo@example.test"
                record["items"][2]["email"] = "nia@example.test"
        data[f"actor-runs/{run['id']}"] = run
        ds, store = (
            f"datasets/{record['dataset']['id']}",
            f"key-value-stores/{record['store']['id']}",
        )
        data[ds] = record["dataset"]
        data[store] = record["store"]
        data[f"{store}/records/SUMMARY"] = summary
        data[f"{ds}/items?limit=4"] = record["items"]
        return run

    monkeypatch.setenv("APIFY_TOKEN", SECRET)
    monkeypatch.setattr(pilot, "request", request)
    return actor, build, posts


def test_private_smoke(host, capsys):
    _, _, posts = host
    assert pilot.main([*PIN, "--private"]) == 0
    assert posts == ["demo", "preview", "compare"]
    output = capsys.readouterr()
    assert SECRET not in output.out + output.err
    assert len(json.loads(output.out)["verified"]) == 3


def test_token_only_in_auth_header_and_redirect_is_terminal(monkeypatch, capsys):
    requests = []

    class Redirect:
        status = 307

        def __init__(self, host, timeout):
            assert host == "api.apify.com" and timeout > 0

        def request(self, method, path, body, headers):
            requests.append((method, path, body, headers))

        def getresponse(self):
            return self

        def close(self):
            pass

    monkeypatch.setattr(pilot, "HTTPSConnection", Redirect)
    monkeypatch.delenv("APIFY_TOKEN", raising=False)
    assert pilot.main([*PIN, "--private"]) != 0
    assert requests == []
    monkeypatch.setenv("APIFY_TOKEN", SECRET)
    assert pilot.main([*PIN, "--private"]) != 0
    assert len(requests) == 1
    method, path, body, headers = requests[0]
    assert (method, path, body) == ("GET", "/v2/users/me", None)
    assert headers["Authorization"] == "Bearer " + SECRET
    output = capsys.readouterr()
    assert SECRET not in output.out + output.err


def test_timeout_start_does_not_repost(monkeypatch, host):
    original = pilot.request

    def lost_start(path, body=None):
        result = original(path, body)
        if body is not None:
            raise TimeoutError
        return result

    monkeypatch.setattr(pilot, "request", lost_start)
    assert pilot.main([*PIN, "--private"]) != 0
    assert host[2] == ["demo"]


def test_unexpected_platform_events_abort_remaining_runs(monkeypatch, host):
    original = pilot.request

    def paid(path, body=None):
        result = original(path, body)
        if path.startswith("actor-runs/"):
            result["chargedEventCounts"] = {"source-row": 1}
        return result

    monkeypatch.setattr(pilot, "request", paid)
    assert pilot.main([*PIN, "--private"]) != 0
    assert host[2] == ["demo"]


@pytest.mark.parametrize(
    "mutate",
    [
        lambda a, b: a.update(isPublic=True),
        lambda a, b: a.pop("pricingInfos"),
        lambda a, b: a.update(pricingInfo={"pricingModel": "PAY_PER_EVENT"}),
        lambda a, b: a.update(pricingInfos=[{"pricingModel": "PAY_PER_EVENT"}]),
        lambda a, b: a.update(actorPermissionLevel="FULL_PERMISSIONS"),
        lambda a, b: a.update(userId=FIRST),
        lambda a, b: b.update(buildNumber="latest"),
        lambda a, b: b.update(id=FIRST),
        lambda a, b: b.update(status="FAILED"),
    ],
)
def test_preflight_before_post(host, mutate):
    actor, build, posts = host
    mutate(actor, build)
    assert pilot.main([*PIN, "--private"]) != 0
    assert posts == []


def test_no_retry_or_exception_dump(monkeypatch, capsys):
    calls = []

    def fail(*args):
        calls.append(args)
        raise TimeoutError(SECRET)

    monkeypatch.setattr(pilot, "request", fail)
    monkeypatch.setenv("APIFY_TOKEN", SECRET)
    assert pilot.main([*PIN, "--private"]) != 0
    output = capsys.readouterr()
    assert SECRET not in output.out + output.err
    assert len(calls) == 1


@pytest.mark.parametrize("profile", pilot.PROFILES)
async def test_pasted_inputs_match_real_local_engine(tmp_path, profile):
    from lead_audit.app import run
    from lead_audit.delivery import Ports

    for case in ("preview", "compare"):
        ports = Ports(tmp_path / case, {})
        summary = await run(pilot.scenarios(profile)[case], ports)
        record = sample(account=OWNER, buyer=False)
        summary["runId"] = record["run"]["id"]
        record.update(case=case, summary=summary, items=[])
        if case == "preview":
            record["dataset"]["itemCount"] = 0
        else:
            record["items"] = [
                json.loads(line)
                for line in (ports.output / "dataset.jsonl").read_text().splitlines()
            ]
        pilot.verify(record, OWNER, ACTOR, BUILD, profile, buyer=False)


@pytest.mark.parametrize("case", ["zero-cap", "scan-cap"])
@pytest.mark.parametrize(
    "field", ["chargedEventCounts", "accountedChargedEventCounts", "eventUsage"]
)
def test_no_settlement_on_missing_zero(case, field):
    record = sample(case)
    record["run"][field].pop("new-lead")
    with pytest.raises(ValueError):
        pilot.verify(record, FIRST, ACTOR, BUILD, "alpha", buyer=True)


@pytest.mark.parametrize(
    "field,wrong", [("new-lead", 2), ("totalUsd", "999"), ("source-row", True)]
)
def test_contradictory_direct_combined_charges_are_not_evidence(field, wrong):
    record = sample()
    record["summary"]["combinedCharges"] = {**record["summary"]["charges"], field: wrong}
    with pytest.raises(ValueError):
        pilot.verify(record, FIRST, ACTOR, BUILD, "alpha", buyer=True)


@pytest.mark.parametrize("leak", ["beta@example.test", "Known@example.test"])
def test_block_other_customers_or_excluded_contacts_in_summary(leak):
    record = sample()
    record["summary"]["diagnostics"]["note"] = leak
    with pytest.raises(ValueError):
        pilot.verify(record, FIRST, ACTOR, BUILD, "alpha", buyer=True)


@pytest.mark.parametrize(
    "case,mutate",
    [
        ("zero-cap", lambda r: r.update(items={})),
        ("scan-cap", lambda r: r["summary"].update(action="purge")),
        ("scan-cap", lambda r: r["summary"].update(scanned=0)),
        ("zero-cap", lambda r: r["summary"].update(scanned=False)),
        ("compare", lambda r: r["items"][0].update(supplierIds="AB")),
        ("compare", lambda r: r["items"][0].update(leadId=True)),
        ("compare", lambda r: r["items"][0].update(leadId="  ")),
        ("compare", lambda r: r["items"][0].update(batchId="other")),
        ("compare", lambda r: r["summary"].update(batchId="other")),
        ("compare", lambda r: r["summary"].update(reasonCode="BUDGET_EXCEEDED")),
    ],
)
def test_receipt_shape_and_operation_must_match(case, mutate):
    record = sample(case)
    mutate(record)
    with pytest.raises(ValueError):
        pilot.verify(record, FIRST, ACTOR, BUILD, "alpha", buyer=True)


def test_reject_same_shared_row_id_from_different_buyers(tmp_path, capsys):
    records = [
        sample(case, user, profile, 3 * i + j)
        for i, (user, profile) in enumerate([(FIRST, "alpha"), (SECOND, "beta")])
        for j, case in enumerate(["compare", "zero-cap", "scan-cap"], 1)
    ]
    # A shared email has identical supplier membership but a run-local identifier.
    records[3]["items"][0] = records[0]["items"][0].copy()
    path = tmp_path / "receipts.json"
    path.write_text(json.dumps(records))
    assert pilot.main([*PIN, "--verify", str(path), "--buyers", FIRST, SECOND]) == 1
    assert not capsys.readouterr().out
