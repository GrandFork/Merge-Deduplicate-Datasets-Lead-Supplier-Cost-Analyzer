"""The Clean leads view must have a value in every row of each populated column."""

import hashlib
import json
from pathlib import Path

from lead_audit import platform
from lead_audit.delivery import encoded
from tests.test_platform import Host


async def test_demo_has_blank_cells_and_verifiable_data(tmp_path):
    host = Host()
    result = await platform.execute(host, host.cfg, {"action": "demo"}, tmp_path)
    rows = host.storages["output"].rows
    assert result["status"] == "COMPLETE" and len(rows) == result["delivered"] == 3
    people = {row["name"]: row for row in rows}
    assert people["Bea Lake"]["linkedin"] == ""
    assert people["Bea Lake"]["phone"] == "+12025550101"
    assert people["Nia Shah"]["phone"] == ""
    assert people["Nia Shah"]["linkedin"] == "nia-shah"
    assert people["Milo Hall"]["phone"] == ""
    assert people["Milo Hall"]["exclusiveTo"] is None
    assert people["Milo Hall"]["supplierIds"] == ["A", "B"]
    for row in rows:
        for key in ("phone", "linkedin"):
            assert (key in row["fieldSources"]) == bool(row[key])
            assert key not in row["conflicts"]
    data = b"".join(encoded(row) + b"\n" for row in rows)
    file = next(item for item in result["manifest"] if item["name"] == "dataset.jsonl")
    assert file["bytes"] == len(data)
    assert file["sha256"] == hashlib.sha256(data).hexdigest()


async def test_sparse_mapped_columns_are_consistent_across_suppliers(tmp_path):
    host = Host()
    request = {
        "suppliers": [
            {"id": "A", "sources": [{"csvText": "email,name\nlee@example.test,Lee\n"}]},
            {
                "id": "B",
                "sources": [
                    {
                        "csvText": "linkedin,company,domain,ID\npat-q,Demo,demo.test,007\n",
                        "mapping": {"customId": "ID"},
                    }
                ],
            },
        ]
    }
    result = await platform.execute(host, host.cfg, request, tmp_path)
    rows = host.storages["output"].rows
    assert len(rows) == result["delivered"] == 2
    schema = json.loads(Path(".actor/dataset_schema.json").read_text())
    view = schema["views"]["clean"]["transformation"]["fields"]
    for key in view:
        if any(key in row for row in rows):
            assert all(key in row for row in rows)
    by_supplier = {row["exclusiveTo"]: row for row in rows}
    assert by_supplier["A"]["customId"] == by_supplier["A"]["domain"] == ""
    assert by_supplier["B"]["name"] == by_supplier["B"]["email"] == ""
    assert by_supplier["B"]["customId"] == "007"
    assert all("placeId" not in row for row in rows)


async def test_empty_columns_do_not_invent_contact_details(tmp_path):
    host = Host()
    request = {
        "csvText": ("email,phone,company\nlee@example.test,,\npat@example.test,+12025550101,\n"),
        "exclusions": [{"csvText": "email\npat@example.test\n"}],
    }
    result = await platform.execute(host, host.cfg, request, tmp_path)
    assert result["dispositions"]["crm"] == 1
    (row,) = host.storages["output"].rows
    assert row["email"] == "lee@example.test"
    assert row["phone"] == ""  # The only supplied phone belongs to an excluded person.
    assert "company" not in row  # Entirely empty in every input.
    assert set(row["fieldSources"]) == {"email"}
