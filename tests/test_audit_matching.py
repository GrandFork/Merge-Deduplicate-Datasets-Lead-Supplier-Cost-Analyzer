"""Local regression tests for the comparison audit. All records are fictional."""

import csv
import json

import pytest

from lead_audit.app import run
from lead_audit.delivery import Ports

pytestmark = pytest.mark.asyncio


async def _compare(folder, *sources, **options):
    ports = Ports(folder, {})
    suppliers = [
        {"id": sid, "sources": [source], "spendUsd": "10"} for sid, source in zip("AB", sources)
    ]
    summary = await run({"suppliers": suppliers, "excelReport": False, **options}, ports)
    assert summary["status"] == "COMPLETE"
    return summary, ports.output


_KEYS = ["email", "phone", "customId"]
_A = {"csvText": "name,email,phone,customId\nAmy Lee,amy@example.test,0000000000,N/A\n"}
_B = {"csvText": "email,phone,customId\namy@example.test,+12025550111,001\n"}


async def _first_delivery(folder):
    result, path = await _compare(
        folder, _A, _B, matchBy=_KEYS, exclusions=[{"csvText": "customId\n002\n"}]
    )
    assert result["shared"] == result["delivered"] == 1
    return (path / "dataset.jsonl").read_text(encoding="utf-8")


async def test_rejected_identifiers_cannot_displace_valid_selected_keys(tmp_path):
    lead = json.loads(await _first_delivery(tmp_path))
    assert (lead["phone"], lead["customId"]) == ("+12025550111", "001")
    for key in ("phone", "customId"):
        assert lead["fieldSources"][key]["supplierId"] == "B"
        assert key not in lead["conflicts"]


async def test_previous_delivery_is_reusable_as_a_required_crm_list(tmp_path):
    delivered = await _first_delivery(tmp_path / "first")
    result, _ = await _compare(
        tmp_path / "next",
        {"csvText": "customId\n001\n"},
        matchBy=_KEYS,
        exclusions=[{"jsonText": delivered}],
    )
    assert result["delivered"] == 0
    assert result["dispositions"]["crm"] == 1


@pytest.mark.parametrize("settings", [{}, {"preset": "generic"}], ids=["default", "generic"])
async def test_lifecycle_status_does_not_turn_a_shared_lead_into_an_exclusive(tmp_path, settings):
    data = "workEmail,linkedinUrl,companyDomain,status\namy@example.test,amy-lee,acme.test,Active\n"
    result, path = await _compare(
        tmp_path, {"csvText": data, **settings}, {"csvText": "email\namy@example.test\n"}
    )
    assert result["dispositions"]["diagnostic"] == 0
    assert result["shared"] == result["delivered"] == 1
    assert [s["exclusive"] for s in result["suppliers"]] == [0, 0]
    lead = json.loads((path / "dataset.jsonl").read_text(encoding="utf-8"))
    assert lead["customFields"]["A"][0]["fields"]["status"] == "Active"


async def test_generic_preset_disables_provider_status_inference(tmp_path):
    data = (
        "workEmail,linkedinUrl,companyDomain,status,providerPersonId\n"
        "amy@example.test,amy-lee,acme.test,Active,P-12\n"
    )
    result, path = await _compare(tmp_path, {"csvText": data, "preset": "generic"})
    assert result["delivered"] == 1
    lead = json.loads((path / "dataset.jsonl").read_text(encoding="utf-8"))
    assert lead["customFields"]["A"][0]["fields"]["status"] == "Active"


async def test_explicit_status_mapping_retains_provider_diagnostics(tmp_path):
    data = (
        "workEmail,linkedinUrl,companyDomain,status\n"
        "amy@example.test,amy-lee,acme.test,found\n"
        "bea@example.test,bea-fox,acme.test,not_found\n"
    )
    result, path = await _compare(
        tmp_path, {"csvText": data, "preset": "generic", "mapping": {"status": "status"}}
    )
    assert result["delivered"] == result["dispositions"]["diagnostic"] == 1
    assert (
        json.loads((path / "dataset.jsonl").read_text(encoding="utf-8"))["email"]
        == "amy@example.test"
    )


@pytest.mark.parametrize("partial", [False, True], ids=["same-row", "third-partial-row"])
async def test_smart_pair_cannot_use_a_switchboard_to_pass_a_phone_only_crm_check(
    tmp_path, partial
):
    a = "name,domain,phone,title\nAmy Lee,acme.test,+12025550111,Director\n"
    b = "name,domain,email,companyPhone,title\n"
    if partial:
        b += "Amy Lee,acme.test,amy@example.test,,Director\n,,amy@example.test,+1 (202) 555-0111,\n"
    else:
        b += "Amy Lee,acme.test,amy@example.test,+12025550111,Director\n"
    result, path = await _compare(
        tmp_path,
        {"csvText": a},
        {"csvText": b},
        matchBy=["email", "phone"],
        smartMatching="auto",
        exclusions=[{"csvText": "phone\n+12025550112\n"}],
    )
    assert result["delivered"] == 0
    assert result["dispositions"]["review"] == (3 if partial else 2)
    with (path / "AUDIT-00001.csv").open(encoding="utf-8", newline="") as audit:
        assert {row["smartEvidence"] for row in csv.DictReader(audit)} == {"SMART_REVIEW_CONFLICT"}


async def test_unlinked_switchboard_does_not_block_an_otherwise_safe_pair(tmp_path):
    a = "name,domain,phone,title\nAmy Lee,acme.test,+12025550111,Director\n"
    b = (
        "name,domain,email,companyPhone,title\n"
        "Amy Lee,acme.test,amy@example.test,+12025550112,Director\n"
        ",,,+12025550111,\n"
    )
    result, _ = await _compare(
        tmp_path, {"csvText": a}, {"csvText": b}, matchBy=["email", "phone"], smartMatching="auto"
    )
    assert result["delivered"] == result["shared"] == 1
    assert result["dispositions"]["review"] == 1


async def test_slash_placeholder_email_cannot_create_supplier_overlap(tmp_path):
    result, _ = await _compare(
        tmp_path,
        {"csvText": "name,email\nAmy Lee,n/a@example.test\n"},
        {"csvText": "name,email\nBea Fox,n/a@example.test\n"},
    )
    assert result["shared"] == result["delivered"] == 0
    assert result["dispositions"]["review"] == 2


async def test_slash_placeholder_cannot_establish_a_crm_match(tmp_path):
    with pytest.raises(ValueError, match="CRM"):
        await _compare(
            tmp_path,
            {"csvText": "name,email\nAmy Lee,n/a@example.test\n"},
            exclusions=[{"csvText": "name,email\nBea Fox,n/a@example.test\n"}],
        )


@pytest.mark.parametrize("format", ["jsonText", "csvText"])
async def test_provider_semantics_do_not_need_a_provider_id_for_known_outcomes(tmp_path, format):
    data = (
        "workEmail,linkedinUrl,companyDomain,status\n"
        "amy@example.test,amy-lee,acme.test,found\n"
        "bea@example.test,bea-fox,acme.test,not_found\n"
    )
    text = data if format == "csvText" else json.dumps(list(csv.DictReader(data.splitlines())))
    result, path = await _compare(tmp_path, {format: text})
    assert result["delivered"] == result["dispositions"]["diagnostic"] == 1
    assert json.loads((path / "dataset.jsonl").read_text())["email"] == "amy@example.test"
