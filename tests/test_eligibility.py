import json
from pathlib import Path

import pytest

from lead_audit.contracts import Row, Spec
from lead_audit.eligibility import classify, iter_delta, load_exclusions, validate_exclusions
from lead_audit.index import Index, ingest, resolve
from lead_audit.state import Delta, Hit, fingerprint
from tests.test_identity import SECRET, row

A, B = "a" * 64, "b" * 64


def fp(key):
    return fingerprint(SECRET, "contact", key)


class Prior:
    def __init__(self, **values):
        self.items = {fp(key): Hit(lead, False) for key, lead in values.items()}

    def lookup(self, fingerprint):
        return self.items.get(fingerprint)

    def alias_count(self, lead_id):
        return sum(hit.lead_id == lead_id for hit in self.items.values())


def acceptance(db, reverse=False):
    path = Path(__file__).parent / "fixtures" / "acceptance" / "suppliers.json"
    data = json.loads(path.read_text())
    suppliers = [
        {"id": "A", "period": "nov", "spendUsd": "10"},
        {"id": "B", "period": "nov", "spendUsd": "12"},
    ]
    if reverse:
        suppliers.reverse()
    spec = Spec({"suppliers": suppliers, "exclusions": [{"id": "crm", "type": "contact"}]})
    load_exclusions(db, [Row("crm", 1, {"email": "kim@example.test", "name": "CRM ONLY"})], spec)
    validate_exclusions(db, spec)
    for src in suppliers:
        label = src["id"]
        ingest(db, (row(i, label, **fields) for i, fields in enumerate(data[label], 1)))
    resolve(db)
    prior = Prior(**{"email:pat@example.test": A, "email:kim@example.test": B})
    return spec, classify(db, prior, spec)


def test_crm_precedes_history(tmp_path):
    with Index(tmp_path / "t", "contact", SECRET) as db:
        _spec, counts = acceptance(db)
        assert sum(counts.dispositions.values()) == counts.scanned == 10
        assert counts.dispositions == {
            "delivered": 4,
            "diagnostic": 0,
            "unusable": 0,
            "crm": 2,
            "history": 1,
            "review": 1,
            "duplicateWithin": 1,
            "duplicateAcross": 1,
        }
        names = {
            json.loads(body)["name"]
            for (body,) in db.conn.execute(
                "SELECT body FROM records JOIN payload USING(rid) WHERE disposition='delivered'"
            )
        }
        assert names == {"Ada", "Ben", "Cal", "Dana"}
        assert len(list(iter_delta(db))) == 4


def test_unreadable_crm_stops_delivery(tmp_path):
    with Index(tmp_path / "t", "contact", SECRET) as db:
        spec = Spec({"exclusions": [{"id": "crm", "type": "contact", "allowEmpty": True}]})

        def unavailable():
            yield Row("crm", 1, {"email": "first@example.test"})
            raise OSError("secret data")

        with pytest.raises(ValueError, match="CRM") as failure:
            load_exclusions(db, unavailable(), spec)
        assert "secret" not in str(failure.value)
        ingest(db, [row(1, email="other@example.test")])
        resolve(db)
        with pytest.raises(ValueError):
            classify(db, None, spec)
        assert not db.classified


@pytest.mark.parametrize(
    "invalid",
    [
        {},
        {"email": "foo"},
        {"email": "x@example.test", "linkedin": "invalid path"},
        {"email": "first@example.test", "linkedin": "two"},
    ],
)
def test_malformed_or_ambiguous_blocks_all_pages(tmp_path, invalid):
    spec = Spec({"exclusions": [{"id": "crm", "type": "contact"}]})
    with Index(tmp_path / "t", "contact", SECRET) as db:
        load_exclusions(
            db, [Row("crm", 1, {"email": "first@example.test", "linkedin": "one"})], spec
        )
        with pytest.raises(ValueError, match="CRM"):
            load_exclusions(db, [Row("crm", 2, invalid)], spec)
            validate_exclusions(db, spec)
        assert not db.classified


def test_empty_lists(tmp_path):
    # Freshness checks use the immutable source version and clock before this stage.
    with Index(tmp_path / "t", "contact", SECRET) as db:
        spec = Spec({"exclusions": [{"id": "crm", "type": "contact"}]})
        with pytest.raises(ValueError):
            validate_exclusions(db, spec)
        spec.exclusions[0]["allowEmpty"] = True
        validate_exclusions(db, spec)
        ingest(db, [row(1, email="x@example.test")])
        resolve(db)
        assert classify(db, None, spec).delivered == 1


def test_uncheckable_held(tmp_path):
    spec = Spec(
        {
            "exclusions": [
                {"id": "emails", "type": "contact"},
                {"id": "profiles", "type": "contact"},
                {"id": "companies", "type": "company"},
            ]
        }
    )
    with Index(tmp_path / "t", "contact", SECRET) as db:
        load_exclusions(
            db,
            [
                Row("emails", 1, {"email": "a@example.test"}),
                Row("profiles", 1, {"linkedin": "u"}),
                Row("companies", 1, {"domain": "www.x.test"}),
            ],
            spec,
        )
        ingest(
            db,
            [
                row(1, email="a@example.test"),
                row(2, email="b@example.test"),
                row(3, linkedin="q", domain="x.test"),
                row(4, email="c@example.test", linkedin="C"),
                row(5, linkedin="C", domain="other.example.test"),
            ],
        )
        resolve(db)
        counts = classify(db, None, spec)
        assert counts.delivered == counts.dispositions["review"] == 1
        assert counts.dispositions["crm"] == 2
        assert counts.crm["profiles"]["held"] == counts.crm["companies"]["held"] == 1
        assert counts.crm["emails"]["held"] == 0
        assert counts.warnings


def test_alias_suppresses_whole_group(tmp_path):
    spec = Spec({"exclusions": [{"id": "crm", "type": "contact"}]})
    with Index(tmp_path / "t", "contact", SECRET) as db:
        load_exclusions(db, [Row("crm", 1, {"linkedin": "person"})], spec)
        ingest(
            db,
            [
                row(1, email="a@example.test"),
                row(2, email="a@example.test", linkedin="person"),
                row(3, email="a@example.test", linkedin="other"),
            ],
        )
        resolve(db)
        counts = classify(db, None, spec)
        assert counts.dispositions["crm"] == 3
        assert list(iter_delta(db)) == []


@pytest.mark.parametrize(
    "prior,changes",
    [
        ({"email:a@example.test": A}, [("linkedin:person", A, "learn")]),
        (
            {"email:a@example.test": A, "linkedin:person": B},
            [("email:a@example.test", A, "collision"), ("linkedin:person", B, "collision")],
        ),
        (
            {"email:a@example.test": A, "linkedin:original": A},
            [("email:a@example.test", A, "collision")],
        ),
    ],
)
def test_historical_alias_updates_only_on_completion(tmp_path, prior, changes):
    with Index(tmp_path / "t", "contact", SECRET) as db:
        ingest(
            db,
            [
                row(1, email="a@example.test", linkedin="person"),
                row(2, linkedin="person"),
                row(3, email="new@example.test", linkedin="new"),
            ],
        )
        resolve(db)
        counts = classify(db, Prior(**prior), Spec({}))
        assert counts.dispositions["history"] == 2 and counts.delivered == 1
        selected = list(iter_delta(db, limit=1))
        assert len(selected) == 2
        assert {x.fingerprint for x in selected} == {
            fp("email:new@example.test"),
            fp("linkedin:new"),
        }
        assert set(iter_delta(db)) == set(selected) | {
            Delta(fp(k), lead, kind) for k, lead, kind in changes
        }
        assert not list(iter_delta(db, limit=0))


def test_history_cannot_be_skipped(tmp_path):
    with Index(tmp_path / "t", "contact", SECRET) as db:
        resolve(db)
        with pytest.raises(ValueError):
            classify(db, None, Spec({"history": {"scope": "my-client"}}))


@pytest.mark.parametrize("known", [False, True])
def test_history_match_precedes_conflict_without_alias_learning(tmp_path, known):
    with Index(tmp_path / "index", "contact", SECRET) as db:
        ingest(
            db,
            [
                row(1, email="a@example.test", linkedin="first"),
                row(2, email="a@example.test", linkedin="second"),
            ],
        )
        resolve(db)
        prior = Prior(**{"linkedin:second": A}) if known else Prior()
        counts = classify(db, prior, Spec({}))
        assert counts.dispositions["history" if known else "review"] == 2
        assert not list(iter_delta(db))


def test_conflict_with_two_existing_histories_keeps_ids_separate(tmp_path):
    with Index(tmp_path / "index", "contact", SECRET) as db:
        ingest(
            db,
            [
                row(1, email="a@example.test", linkedin="first"),
                row(2, email="a@example.test", linkedin="second"),
            ],
        )
        resolve(db)
        prior = Prior(**{"email:a@example.test": A, "linkedin:second": B})
        counts = classify(db, prior, Spec({}))
        assert counts.dispositions["history"] == 2
        assert {(x.kind, x.lead_id) for x in iter_delta(db)} == {("collision", A), ("collision", B)}
