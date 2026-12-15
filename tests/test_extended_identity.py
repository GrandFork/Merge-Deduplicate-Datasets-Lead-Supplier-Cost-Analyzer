"""Ordered exact contact identities, smart suggestions and private exclusions."""

import json
from datetime import UTC, datetime

import pytest

from lead_audit import eligibility, state
from lead_audit.contracts import Row, Spec
from lead_audit.identity import keys
from lead_audit.index import Index, ingest, resolve
from tests.test_identity import SECRET, row

ALL = ["customId", "phone", "linkedin", "email"]
CONTACT = {
    "email": "Ada@Example.test",
    "linkedin": "https://www.linkedin.com/in/Ada-1/",
    "phone": "+1 (212) 555-0135",
    "customId": "  Ac-001 ",
}
SPEC = Spec({"matchBy": ALL})


def test_four_keys_are_ordered_opt_in_and_type_scoped():
    contact = row(1, **CONTACT)
    assert keys(contact, "contact") == ("email:ada@example.test", "linkedin:ada-1")
    assert keys(contact, "contact", SPEC.raw) == (
        "customId:Ac-001",
        "phone:12125550135",
        "linkedin:ada-1",
        "email:ada@example.test",
    )
    assert keys(contact, "contact", {"matchBy": ["customId"]}) == ("customId:Ac-001",)
    assert keys(row(1, companyPhone=CONTACT["phone"]), "contact", SPEC.raw) == ()
    assert keys(row(1, _filtered="FILTERED", **CONTACT), "contact", SPEC.raw) == ()


@pytest.mark.parametrize("value", ["555", "1234567891234567", "0000000000", "+12345678 ext. 4"])
def test_reject_phone_garbage_and_custom_placeholders(value):
    assert keys(row(1, phone=value, customId="n/a"), "contact", SPEC.raw) == ()


def test_priority_survives_transitive_bridge_and_unselected_fields():
    contacts = [
        row(1, "B", customId="Ac-001", phone="12125550135", name="Ada"),
        row(1, "A", phone=CONTACT["phone"], email=CONTACT["email"], name="Ada"),
        row(2, "A", email=CONTACT["email"], linkedin=CONTACT["linkedin"]),
    ]
    ids = []
    for order in [ALL, list(reversed(ALL))]:
        spec = Spec({"matchBy": order})
        for inputs in [contacts, list(reversed(contacts))]:
            with Index(":memory:", "contact", SECRET, config=spec.raw) as db:
                ingest(db, inputs)
                resolve(db)
                counts = eligibility.classify(db, None, spec)
                assert counts.delivered == 1
                assert len(list(eligibility.iter_delta(db))) == 4
                lead, supplier = db.conn.execute(
                    """SELECT lead_id,supplier FROM clusters JOIN records USING(gid)
                    WHERE records.disposition='delivered'"""
                ).fetchone()
                ids.append(lead)
                assert supplier == ("B" if order == ALL else "A")
    assert ids[0] == ids[1] != ids[2] == ids[3]
    spec = Spec({"matchBy": ["customId"]})
    with Index(":memory:", "contact", SECRET, config=spec.raw) as db:
        ingest(db, [row(1, **CONTACT), row(2, customId="ac-001", email=CONTACT["email"])])
        resolve(db)
        assert eligibility.classify(db, None, spec).delivered == 2
        assert (
            json.loads(db.conn.execute("SELECT body FROM payload WHERE rid=1").fetchone()[0])
            == CONTACT
        )


def test_repeated_key_type_alone_suffices_for_conflict():
    with Index(":memory:", "contact", SECRET, config=SPEC.raw) as db:
        ingest(db, [row(i, customId=str(i), phone=CONTACT["phone"]) for i in (1, 2)])
        resolve(db)
        assert eligibility.classify(db, None, SPEC).dispositions["review"] == 2
        assert not list(eligibility.iter_delta(db))


def test_exact_crm_evidence_is_private_and_handles_company_blocks():
    spec = Spec(
        {
            **SPEC.raw,
            "exclusions": [{"id": "crm", "type": "contact"}, {"id": "company", "type": "company"}],
        }
    )
    with Index(":memory:", "contact", SECRET, config=spec.raw) as db:
        eligibility.load_exclusions(
            db,
            [
                Row("crm", 7, {"customId": "Ac-001", "phone": CONTACT["phone"]}),
                Row("company", 22, {"domain": "example.test"}),
            ],
            spec,
        )
        ingest(
            db,
            [
                row(1, customId="Ac-001", email="ada@example.test"),
                row(2, email="ada@example.test"),
                row(3, email="bob@example.test", domain="example.test"),
                row(4, domain="example.test"),
                row(5, email="cal@example.test", domain="other.test"),
                row(6, customId="other", domain="other.test"),
            ],
        )
        resolve(db)
        counts = eligibility.classify(db, None, spec)
        assert counts.dispositions["crm"] == 4
        assert counts.crm["crm"]["held"] == 1
        assert counts.delivered == 1
        assert list(eligibility.crm_matches(db)) == [
            ("A", "dsA", 1, "crm", 7, "customId"),
            ("A", "dsA", 3, "company", 22, "domain"),
            ("A", "dsA", 4, "company", 22, "domain"),
        ]


def test_crm_matches_report_all_direct_keys_in_priority_order():
    spec = Spec({**SPEC.raw, "exclusions": [{"id": "crm", "type": "contact"}]})
    with Index(":memory:", "contact", SECRET, config=spec.raw) as db:
        eligibility.load_exclusions(db, [Row("crm", n, CONTACT) for n in (2, 3)], spec)
        ingest(db, [row(1, **CONTACT), row(2, customId="Ac-001", phone="+12125550136")])
        resolve(db)
        assert eligibility.classify(db, None, spec).dispositions["crm"] == 2
        assert list(eligibility.crm_matches(db)) == [
            ("A", "dsA", 1, "crm", n, kind) for n in (2, 3) for kind in ALL
        ] + [("A", "dsA", 2, "crm", n, "customId") for n in (2, 3)]


def test_ambiguous_chain_across_crm_pages_is_rejected():
    spec = Spec({**SPEC.raw, "exclusions": [{"id": "crm", "type": "contact"}]})
    with (
        Index(":memory:", "contact", SECRET, config=spec.raw) as db,
        pytest.raises(ValueError, match="CRM"),
    ):
        for i, fields in enumerate(
            [
                {"customId": "x", "email": "one@example.test"},
                {"customId": "x", "phone": CONTACT["phone"]},
                {"phone": CONTACT["phone"], "email": "two@example.test"},
            ],
            1,
        ):
            eligibility.load_exclusions(db, [Row("crm", i, fields)], spec)
        eligibility.validate_exclusions(db, spec)


def test_internal_fields_cannot_inflate_rank_or_create_links():
    with Index(":memory:", "contact", SECRET) as db:
        ingest(
            db,
            [
                row(1, email="a@example.test", _filtered="FILTER_TITLE"),
                row(2, _custom='{"x":1}'),
                row(3, email="a@example.test", _custom='{"x":2}'),
            ],
        )
        resolve(db)
        counts = eligibility.classify(db, None, Spec({}))
        assert counts.dispositions["filtered"] == counts.delivered == 1
        assert db.conn.execute("SELECT reason FROM records ORDER BY rid").fetchall() == [
            ("FILTER_TITLE",),
            ("BLANK",),
            ("DELIVERED",),
        ]
        score, body = db.conn.execute(
            "SELECT score,body FROM records JOIN payload USING(rid)"
        ).fetchone()
        assert score == 1 and json.loads(body)["_custom"] == '{"x":2}'


def pair():
    base = {"domain": "example.test", "title": "Executive Director"}
    return [
        row(1, email="ada@example.test", name="Ada Lovelace", **base),
        row(2, "B", linkedin="ada-lovelace", name="Ada Lovelce", **base),
    ]


@pytest.mark.parametrize("mode,outcome", [("off", 2), ("review", 0), ("auto", 1)])
def test_smart_one_typo_needs_corroboration_and_respects_mode(mode, outcome):
    spec = Spec({"smartMatching": mode})
    for rows in [pair(), reversed(pair())]:
        with Index(":memory:", "contact", SECRET, config=spec.raw) as db:
            ingest(db, rows)
            resolve(db)
            counts = eligibility.classify(db, None, spec)
            assert counts.delivered == outcome
            assert counts.dispositions["review"] == (2 if mode == "review" else 0)
            evidence = db.conn.execute("SELECT DISTINCT smart FROM records").fetchall()
            assert evidence == [
                (
                    {
                        "off": None,
                        "review": "SMART_REVIEW_NAME_DOMAIN",
                        "auto": "SMART_MERGED_NAME_DOMAIN_TITLE",
                    }[mode],
                )
            ]


def test_smart_never_merges_on_only_names_or_shared_switchboard():
    spec = Spec({"smartMatching": "auto"})
    with Index(":memory:", "contact", SECRET, config=spec.raw) as db:
        shared = {"name": "Ada Lovelace", "companyPhone": CONTACT["phone"]}
        ingest(db, [row(1, email="ada@example.test", **shared), row(2, linkedin="ada", **shared)])
        resolve(db)
        assert eligibility.classify(db, None, spec).delivered == 2


@pytest.mark.parametrize("problem", ["conflicting", "ambiguous", "no-title"])
def test_auto_holds_possible_duplicates_with_insufficient_evidence(problem):
    spec = Spec({"smartMatching": "auto"})
    rows = pair()
    if problem == "conflicting":
        rows[1].values["email"] = "other@example.test"
    if problem == "ambiguous":
        rows.append(row(3, **{**rows[1].values, "linkedin": "another"}))
    if problem == "no-title":
        del rows[0].values["title"]
    with Index(":memory:", "contact", SECRET, config=spec.raw) as db:
        ingest(db, rows)
        resolve(db)
        assert eligibility.classify(db, None, spec).dispositions["review"] == len(rows)
        assert not list(eligibility.iter_delta(db))


def test_auto_merged_alias_cannot_escape_exact_crm():
    spec = Spec({"smartMatching": "auto", "exclusions": [{"id": "crm", "type": "contact"}]})
    with Index(":memory:", "contact", SECRET, config=spec.raw) as db:
        eligibility.load_exclusions(db, [Row("crm", 4, {"linkedin": "ada-lovelace"})], spec)
        ingest(db, pair())
        resolve(db)
        assert eligibility.classify(db, None, spec).dispositions["crm"] == 2
        assert list(eligibility.crm_matches(db)) == [("B", "dsB", 2, "crm", 4, "linkedin")]


async def test_history_config_compatibility_and_multiple_alias_learning(tmp_path):
    raw = {"history": {"scope": "sample", "initialize": True}, **SPEC.raw}
    now = datetime(2026, 1, 1, tzinfo=UTC)
    scope = state.Scope.from_raw(tmp_path, raw, "buyer", now)
    await state.ensure(scope)
    changes_to_settings: list[dict] = [{"matchBy": ALL[::-1]}, {"smartMatching": "auto"}]
    for change in changes_to_settings:
        other = state.Scope.from_raw(tmp_path, {**raw, **change}, "buyer", now)
        assert other.path == scope.path
        with pytest.raises(ValueError, match="Incompatible"):
            await state.ensure(other)
    for n, fields in enumerate([{"email": CONTACT["email"]}, CONTACT, {"phone": CONTACT["phone"]}]):
        claim = await state.claim(scope, str(n))
        prior = await state.load_history(claim)
        with Index(":memory:", "contact", claim.secret, config=raw) as db:
            ingest(db, [row(1, **fields)])
            resolve(db)
            counts = eligibility.classify(db, prior, Spec(raw))
            assert counts.dispositions["history"] == int(n > 0)
            changes = list(eligibility.iter_delta(db))
            assert len(changes) == [1, 3, 0][n]
            await state.commit(claim, changes, {})
        prior.close()


def test_pair_references_are_stable_and_do_not_contain_values():
    from lead_audit import smart

    for inputs in [pair(), reversed(pair())]:
        with Index(":memory:", "contact", SECRET, {"smartMatching": "review"}) as db:
            ingest(db, inputs)
            resolve(db)
            assert list(smart.pairs(db.conn)) == [("dsA", 1, "dsB", 2, "SMART_REVIEW_NAME_DOMAIN")]


def test_smart_large_block_cannot_merge_arbitrary_pairs():
    from lead_audit import smart

    spec = Spec({"smartMatching": "auto"})
    with Index(":memory:", "contact", SECRET, spec.raw) as db:
        ingest(
            db,
            [
                row(
                    i,
                    email=f"ada{i}@example.test",
                    name="Ada Lovelace",
                    domain="example.test",
                    title="Executive Director",
                )
                for i in range(1, 80)
            ],
        )
        resolve(db)
        assert eligibility.classify(db, None, spec).dispositions["review"] == 79
        assert len(list(smart.pairs(db.conn))) <= 79 * 24


def test_different_people_sharing_only_a_phone_are_held():
    with Index(":memory:", "contact", SECRET, SPEC.raw) as db:
        ingest(
            db,
            [
                row(1, email="ada@example.test", phone=CONTACT["phone"], name="Ada Lovelace"),
                row(2, linkedin="grace", phone=CONTACT["phone"], name="Grace Hopper"),
            ],
        )
        resolve(db)
        assert eligibility.classify(db, None, SPEC).dispositions["review"] == 2


def test_explicit_switchboard_cannot_be_a_personal_phone_key():
    contact = row(1, phone="+12125550135", companyPhone=CONTACT["phone"], email=CONTACT["email"])
    assert keys(contact, "contact", SPEC.raw) == ("email:ada@example.test",)


def test_conflicting_names_within_exact_group_block_auto_merge():
    spec = Spec({"smartMatching": "auto"})
    with Index(":memory:", "contact", SECRET, spec.raw) as db:
        ingest(db, [*pair(), row(3, email="ada@example.test", name="Grace Hopper")])
        resolve(db)
        counts = eligibility.classify(db, None, spec)
        assert counts.dispositions["review"] == 3
        assert db.conn.execute("SELECT DISTINCT smart FROM records").fetchall() == [
            ("SMART_REVIEW_CONFLICT",)
        ]


def test_title_placeholders_and_fake_names_cannot_corroborate():
    spec = Spec({"smartMatching": "auto"})
    with Index(":memory:", "contact", SECRET, spec.raw) as db:
        inputs = pair()
        for contact in inputs:
            contact.values["title"] = "Not Provided"
        ingest(db, inputs)
        resolve(db)
        assert eligibility.classify(db, None, spec).dispositions["review"] == 2


def test_smart_placeholders_cannot_connect_unrelated_people():
    spec = Spec({"smartMatching": "auto"})
    with Index(":memory:", "contact", SECRET, spec.raw) as db:
        inputs = pair()
        for contact in inputs:
            contact.values["name"] = "Not Available"
        ingest(db, inputs)
        resolve(db)
        assert eligibility.classify(db, None, spec).delivered == 2


@pytest.mark.parametrize("extra", [{"name": "Ada Lovelace"}, {"companyPhone": "+12125550135"}])
@pytest.mark.parametrize("blocked", [False, True])
def test_transitive_phone_join_checks_whole_component(extra, blocked):
    spec = Spec(
        {
            "matchBy": ["email", "phone", "linkedin"],
            "exclusions": [{"id": "crm", "type": "contact"}] if blocked else [],
        }
    )
    contacts = [
        row(1, email=CONTACT["email"], **extra),
        row(2, email=CONTACT["email"], phone=CONTACT["phone"]),
        row(3, phone=CONTACT["phone"], name="Grace Hopper", linkedin="grace-hopper"),
    ]
    for records in [contacts, reversed(contacts)]:
        with Index(":memory:", "contact", SECRET, spec.raw) as db:
            if blocked:
                eligibility.load_exclusions(db, [Row("crm", 1, {"linkedin": "grace-hopper"})], spec)
            ingest(db, records)
            resolve(db)
            counts = eligibility.classify(db, None, spec)
            assert counts.dispositions["crm" if blocked else "review"] == 3
            assert list(eligibility.iter_delta(db)) == []


def test_independent_bridge_still_connects_named_rows_without_phone():
    with Index(":memory:", "contact", SECRET, SPEC.raw) as db:
        ingest(
            db,
            [
                row(1, name="Ada Lovelace", email=CONTACT["email"], phone=CONTACT["phone"]),
                row(2, email=CONTACT["email"], linkedin=CONTACT["linkedin"]),
                row(3, name="Ada King", linkedin=CONTACT["linkedin"], phone=CONTACT["phone"]),
            ],
        )
        resolve(db)
        assert eligibility.classify(db, None, SPEC).delivered == 1


def test_repeated_crm_matches_stream_before_all_pairs_are_built():
    spec = Spec({"exclusions": [{"id": "crm", "type": "contact"}]})
    with Index(":memory:", "contact", SECRET) as db:
        values = {"email": CONTACT["email"]}
        eligibility.load_exclusions(db, (Row("crm", i, values) for i in range(500, 0, -1)), spec)
        ingest(db, (row(i, **values) for i in range(500, 0, -1)))
        resolve(db)
        eligibility.classify(db, None, spec)
        # Budget SQLite VM instructions, independent of processor speed.
        # Sorting 250,000 joined rows cannot complete in this budget.
        db.conn.set_progress_handler(lambda: 1, 250_000)
        matches = eligibility.crm_matches(db)
        try:
            assert next(matches) == ("A", "dsA", 1, "crm", 1, "email")
        finally:
            db.conn.set_progress_handler(None, 0)
        assert sum(1 for _ in matches) == 249_999
