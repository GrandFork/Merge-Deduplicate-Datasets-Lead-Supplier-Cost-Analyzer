"""Customer-facing CRM safeguards, exercised through the in-memory hosted adapter."""

from datetime import UTC, datetime, timedelta

import pytest

from lead_audit.platform import _totals
from tests.test_meter import PaidHost
from tests.test_paid_platform import execute
from tests.test_platform import Storage


def _scheduled_request(host, monkeypatch, *, csv_store, age, action):
    monkeypatch.setenv("APIFY_META_ORIGIN", "SCHEDULER")
    monkeypatch.delenv("APIFY_ACTOR_RUN_ORIGIN", raising=False)
    crm = host.storages["incoming"]
    stamp = datetime.now(UTC) - timedelta(hours=age)
    crm.meta.created_at = crm.meta.modified_at = stamp
    crm.records["CRM.csv"] = b"email\nknown@example.test\n"
    crm.rows = [{"email": "known@example.test"}]
    return {
        "action": action,
        "csvText": "email\nnew@example.test\n",
        "crmStores" if csv_store else "crmDatasets": ["incoming"],
        "exclusions": [{"id": "incoming/CRM.csv" if csv_store else "incoming"}],
    }


@pytest.mark.parametrize("action", ["compare", "preview"])
@pytest.mark.parametrize("csv_store", [False, True], ids=["dataset", "csv-store"])
async def test_scheduled_crm_defaults_to_a_freshness_check(
    tmp_path, monkeypatch, action, csv_store
):
    host = PaidHost()
    raw = _scheduled_request(host, monkeypatch, csv_store=csv_store, age=96, action=action)
    with pytest.raises(ValueError, match="(?i)stale|fresh|age"):
        await execute(host, tmp_path, raw)
    assert host.storages["report"].records["SUMMARY"]["status"] == "HELD"
    assert not host.storages["output"].rows and not host.counts


@pytest.mark.parametrize("age,override", [(1, None), (96, 120)])
async def test_scheduled_crm_respects_fresh_data_and_explicit_age(
    tmp_path, monkeypatch, age, override
):
    host = PaidHost()
    raw = _scheduled_request(host, monkeypatch, csv_store=False, age=age, action="compare")
    if override is not None:
        raw["exclusions"][0]["maxAgeHours"] = override
    result = await execute(host, tmp_path, raw)
    assert result["status"] == "COMPLETE" and result["delivered"] == 1


@pytest.mark.parametrize(
    "field,value",
    [("linkedin", "not a link"), ("phone", "bad number"), ("customId", "null")],
)
async def test_preview_warns_when_valid_email_masks_malformed_crm_key(tmp_path, field, value):
    host = PaidHost()
    raw = {
        "action": "preview",
        "matchBy": ["email", field],
        "csvText": "email\nnew@example.test\n",
        "exclusions": [{"csvText": f"email,{field}\nknown@example.test,{value}\n"}],
    }
    result = await execute(host, tmp_path, raw)
    assert result["status"] == "PREVIEW" and not host.counts
    crm = next(source for source in result["sources"] if source["role"] == "crm")
    assert crm["missingKeyRows"] == 0  # The email itself is valid.
    assert crm["invalidCrmRows"] == 1
    assert crm["warnings"], "Compare would reject this CRM row. Preview must warn."
    assert "known@example.test" not in str(crm["warnings"])
    assert any(row["metric"] == "Warnings in SUMMARY" for row in _totals(result))

    # The comparison must still fail closed before any billable scan.
    host.next_run("compare")
    with pytest.raises(ValueError):
        await execute(host, tmp_path / "compare", dict(raw, action="compare"))
    assert not host.storages["output"].rows and not host.counts


async def test_preview_accepts_blank_optional_crm_key(tmp_path):
    host = PaidHost()
    result = await execute(
        host,
        tmp_path,
        {
            "action": "preview",
            "csvText": "email\nnew@example.test\n",
            "exclusions": [{"csvText": "email,linkedin\nknown@example.test,\n"}],
        },
    )
    crm = next(source for source in result["sources"] if source["role"] == "crm")
    assert not crm["warnings"] and not host.counts


async def test_scheduled_crm_storage_only_and_manual_run(tmp_path, monkeypatch):
    host = PaidHost()
    raw = _scheduled_request(host, monkeypatch, csv_store=False, age=49, action="compare")
    del raw["csvText"]
    raw["datasetId"] = "supplier"
    supplier = host.storages["supplier"] = Storage("supplier")
    supplier.meta.act_id = "source"
    supplier.meta.act_run_id = "other"
    supplier.rows = [{"email": "new@example.test"}]
    with pytest.raises(ValueError, match="stale"):
        await execute(host, tmp_path, raw)
    assert not host.counts and not host.storages["output"].rows
    assert "maxAgeHours" not in raw["exclusions"][0]
    monkeypatch.setenv("APIFY_META_ORIGIN", "WEB")
    host.next_run("manual")
    result = await execute(host, tmp_path / "manual", raw)
    assert result["status"] == "COMPLETE" and result["delivered"] == 1


async def test_scheduled_demo_keeps_fictional_exclusions(tmp_path, monkeypatch):
    monkeypatch.setenv("APIFY_META_ORIGIN", "SCHEDULER")
    host = PaidHost()
    result = await execute(host, tmp_path, {"action": "demo"})
    assert result["delivered"] == 3 and result["dispositions"]["crm"] == 2
    assert not host.counts


@pytest.mark.parametrize(
    "entity,supplier,kind,crm,disjoint",
    [
        ("contact", "email\nnew@example.test", "contact", "linkedin\nknown-user", True),
        ("contact", "email\nnew@example.test", "company", "domain\nexample.test", True),
        (
            "contact",
            "email,domain\nnew@example.test,example.test",
            "company",
            "domain\nother.test",
            False,
        ),
        ("location", "placeId\nloc1", "company", "domain\nexample.test", True),
        ("location", "placeId,domain\nloc1,example.test", "company", "domain\nother.test", False),
        ("company", "domain\nexample.test", "company", "domain\nother.test", False),
    ],
)
async def test_preview_compares_usable_key_types_not_values(
    tmp_path, entity, supplier, kind, crm, disjoint
):
    host = PaidHost()
    raw = {
        "action": "preview",
        "entity": entity,
        "csvText": supplier,
        "exclusions": [{"type": kind, "csvText": crm}],
    }
    result = await execute(host, tmp_path, raw)
    detail = next(s for s in result["sources"] if s["role"] == "crm")
    assert bool(detail["warnings"]) == disjoint
    assert not host.counts
    host.next_run("compare")
    compared = await execute(host, tmp_path / "compare", dict(raw, action="compare"))
    assert compared["dispositions"]["review"] == int(disjoint)


async def test_preview_excludes_filtered_rows_from_key_overlap(tmp_path):
    host = PaidHost()
    result = await execute(
        host,
        tmp_path,
        {
            "action": "preview",
            "csvText": "email,linkedin,region\nnew@example.test,,West\n,old-user,East",
            "filters": [{"field": "region", "op": "eq", "value": "West"}],
            "exclusions": [{"csvText": "linkedin\nknown-user"}],
        },
    )
    assert result["sources"][1]["warnings"]
    assert not host.counts


async def test_preview_rejectable_crm_rows_counted_once_and_sampled(tmp_path):
    raw = {
        "action": "preview",
        "csvText": "email\nnew@example.test",
        "exclusions": [
            {
                "csvText": "email,linkedin\n"
                + "known@example.test,\n" * 98
                + "bad,not a link\nknown@example.test,not a link\nbad,not a link\n"
            }
        ],
    }
    result = await execute(PaidHost(), tmp_path, raw)
    crm = result["sources"][1]
    assert crm["sampledRows"] == 100
    assert crm["missingKeyRows"] == 1 and crm["invalidCrmRows"] == 2
    assert "99" in str(crm["warnings"]) and "not a link" not in str(crm["warnings"])


async def test_preview_late_json_field_explains_sample_boundary(tmp_path):
    import json

    host = PaidHost()
    rows = [{"name": "Test"} for _ in range(100)] + [{"Work": "amy@example.test"}]
    raw = {
        "action": "preview",
        "suppliers": [
            {"id": "S", "sources": [{"jsonText": json.dumps(rows), "mapping": {"email": "Work"}}]}
        ],
    }
    with pytest.raises(ValueError):
        await execute(host, tmp_path, raw)
    message = host.storages["report"].records["SUMMARY"]["message"]
    assert "100" in message and "sample" in message
    assert "amy@example.test" not in message and not host.calls
    host.next_run("compare")
    result = await execute(host, tmp_path / "compare", dict(raw, action="compare"))
    assert result["status"] == "COMPLETE" and result["delivered"] == 1


async def test_quick_source_mapping_conflict_explains_where_to_move_input(tmp_path):
    host = PaidHost()
    raw = {
        "action": "preview",
        "csvText": "email,workEmail\nava@example.test,amy@example.test\n",
    }
    with pytest.raises(ValueError):
        await execute(host, tmp_path, raw)
    message = host.storages["report"].records["SUMMARY"]["message"]
    assert "mapping.email" in message and "Suppliers" in message
    assert "amy@example.test" not in message and not host.calls
