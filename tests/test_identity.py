"""Synthetic exact-key and disk-backed grouping tests."""

from itertools import permutations
from pathlib import Path

import pytest

from lead_audit.contracts import Row
from lead_audit.identity import keys
from lead_audit.index import Index, ingest, resolve

SECRET = b"fixture-only; no external resources"


def row(number: int, supplier: str = "A", **values: str) -> Row:
    return Row("ds" + supplier, number, values, supplier)


def groups(path: Path, rows: tuple[Row, ...], entity: str = "contact", page: int = 1) -> list:
    with Index(path, entity, SECRET) as db:
        for start in range(0, len(rows), page):
            ingest(db, rows[start : start + page])
        resolve(db)
        return db.conn.execute("""
            SELECT lead_id, conflict, supplier
            FROM clusters JOIN members USING(gid)
            ORDER BY 1,2,3
            """).fetchall()


def test_bridge_all_orders_and_pages(tmp_path):
    rows = (
        row(1, email="Ada@Example.Test"),
        row(2, email=" ada@example.test ", linkedin="https://www.linkedin.com/in/Ada-ID/"),
        row(1, "B", linkedin="https://uk.linkedin.com/in/ada-id?track=1#x"),
    )
    expected = groups(tmp_path / "base.sqlite", rows)
    assert len(expected) == 2
    assert len({item[0] for item in expected}) == 1
    assert [item[1:] for item in expected] == [(0, "A"), (0, "B")]
    assert len(expected[0][0]) == 64 and "ada@" not in expected[0][0]
    for i, order in enumerate(permutations(rows)):
        assert groups(tmp_path / f"test{i}.sqlite", order, page=i % 3 + 1) == expected


@pytest.mark.parametrize(
    "duplicate",
    [
        row(3, email="a@example.test", linkedin="other"),
        row(3, email="b@example.test", linkedin="person"),
    ],
)
def test_conflict_propagates_through_entire_chain(tmp_path, duplicate):
    rows = (
        row(1, email="a@example.test"),
        row(2, email="a@example.test", linkedin="person"),
        duplicate,
        row(4, linkedin=duplicate.values["linkedin"]),
    )
    assert [item[1] for item in groups(tmp_path / "conflict.sqlite", rows)] == [1]


def test_no_false_person_merge(tmp_path):
    common = {"name": "Same", "company": "Shared", "phone": "+1 999", "domain": "example.test"}
    rows = (
        row(1, email="a@example.test", **common),
        row(2, email="b@example.test", **common),
        row(3, **common),
        row(4, email="sales@example.test", linkedin="bob"),
        row(5, email="sales@example.test", linkedin="kit"),
    )
    assert len(groups(tmp_path / "distinct.sqlite", rows)) == 4
    assert keys(row(1, email="  A.Da+tag@Example.test "), "contact") == (
        "email:a.da+tag@example.test",
    )
    assert not keys(row(1, email="Info+clients@example.test"), "contact")
    assert not keys(row(1, email="ok@example.test", status="not_found"), "contact")
    assert not keys(row(1, email="x@example.test,other@example.test"), "contact")


def test_company_location_boundaries(tmp_path):
    a, b = (row(i, domain="https://www.Example.test/a", placeId=f"Branch_{i}") for i in (1, 2))
    assert len(groups(tmp_path / "loc.sqlite", (a, b), "location")) == 2
    assert len(groups(tmp_path / "co.sqlite", (a, b), "company")) == 1
    assert keys(row(1, domain="www.Bücher.test"), "company") == ("domain:xn--bcher-kva.test",)
    assert keys(row(1, domain="shop.example.test"), "company") == ("domain:shop.example.test",)
    for bad in (
        "facebook.com",
        "instagram.com/path",
        "maps.google.com",
        "https://www.google.com/maps/place/123",
        "x.github.io",
        "gmail.com",
        "mailto:info@example.test",
        "foo:password@bar.test",
        "foo..test",
    ):
        assert not keys(row(1, domain=bad), "company")


@pytest.mark.parametrize(
    "bad",
    [
        "linkedin.com/company/acme",
        "https://linkedin.com.evil.test/in/user",
        "https://www.linkedin.com/in/foo/bar",
        "https://x@linkedin.com/in/user",
        "https://linkedin.com/in/foo%2Fother",
        "not a person",
    ],
)
def test_reject_non_person_urls(bad):
    assert keys(row(1, linkedin=bad), "contact") == ()


@pytest.mark.parametrize(
    "slug",
    [
        "-",
        "_",
        "0",
        "unknown",
        "n-a",
        "NONE",
        "undefined",
        "Not_Available",
        "https://www.linkedin.com/in/unknown/?t=1",
    ],
)
def test_placeholder_profile_ids_cannot_join_people(tmp_path, slug):
    assert not keys(row(1, linkedin=slug), "contact")
    rows = (
        row(1, email="a@example.test", linkedin=slug),
        row(2, email="b@example.test", linkedin=slug),
    )
    assert len(groups(tmp_path / "distinct.sqlite", rows)) == 2


@pytest.mark.parametrize(
    "local",
    [
        "enquiry",
        "inquiry",
        "enquiries",
        "inquiries",
        "unknown",
        "-",
        "null",
        "none",
        "no.email",
        "Customer-Service",
        "do_not_reply",
        "contact.us+leads",
        "sales+region",
    ],
)
def test_role_and_placeholder_emails_never_link_people(local):
    assert not keys(row(1, email=f"{local}@example.test"), "contact")


def test_real_slug_and_work_email_survive_placeholder_checks():
    assert keys(row(1, email="A.Da+tag@example.test", linkedin="ada-sales-4A"), "contact") == (
        "email:a.da+tag@example.test",
        "linkedin:ada-sales-4a",
    )
    assert keys(
        row(1, linkedin="https://www.linkedin.com/in/ada-unknown-123/?trk=a"), "contact"
    ) == ("linkedin:ada-unknown-123",)


@pytest.mark.parametrize("place", ["-", "unknown", "n-a", "null"])
def test_placeholder_place_ids(place):
    assert not keys(row(1, placeId=place), "location")
