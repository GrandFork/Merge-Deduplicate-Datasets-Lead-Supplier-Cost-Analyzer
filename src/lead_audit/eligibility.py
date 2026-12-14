"""Required-list validation, suppression and one disposition per supplier row."""

import sqlite3
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from itertools import groupby
from operator import itemgetter
from typing import Protocol

from .contracts import Row, Spec
from .identity import keys
from .index import Index, guard_disk
from .state import Delta, Hit, fingerprint

_TYPES = {"email": 1, "linkedin": 2, "domain": 4, "placeId": 8}
_REQUIRED = {"contact": ("email", "linkedin"), "company": ("domain",), "location": ("placeId",)}
_OUTCOMES = (
    "delivered",
    "crm",
    "history",
    "review",
    "duplicateWithin",
    "duplicateAcross",
    "diagnostic",
    "unusable",
)


class HistoryView(Protocol):
    def lookup(self, fingerprint: str) -> Hit | None: ...
    def alias_count(self, lead_id: str) -> int: ...


@dataclass(frozen=True)
class Counts:
    dispositions: dict[str, int]
    scanned: int
    delivered: int
    warnings: list[str]
    crm: dict[str, dict[str, int]]


def _tables(db: Index) -> None:
    db.conn.execute("""CREATE TABLE IF NOT EXISTS blocks (
        key TEXT PRIMARY KEY, peer TEXT CHECK(peer <> '')
    ) WITHOUT ROWID""")
    db.conn.execute("""CREATE TABLE IF NOT EXISTS coverage (
        source TEXT PRIMARY KEY, rows INTEGER, email INTEGER, linkedin INTEGER,
        domain INTEGER, placeId INTEGER
    ) WITHOUT ROWID""")


def load_exclusions(db: Index, crm: Iterable[Row], spec: Spec) -> None:
    """Use only trusted keys. A failed page permanently invalidates this index."""
    if db.invalid_crm or db.classified:
        raise ValueError("Cannot update the CRM index")
    _tables(db)
    lists = {item["id"]: item["type"] for item in spec.exclusions}
    totals: dict[str, dict[str, int]] = {}
    try:
        for i, row in enumerate(crm):
            if i % 2000 == 0:
                guard_disk(db.path.parent)
            kind = lists[row.source_id]
            strong = keys(row, kind)
            # A good key cannot hide a second malformed suppression key.
            if (
                kind not in {db.entity, "company"}
                or not strong
                or row.supplier_id
                or len(strong) != sum(bool(row.values.get(k, "").strip()) for k in _REQUIRED[kind])
            ):
                raise ValueError("Invalid suppression row")
            counts = totals.setdefault(row.source_id, dict.fromkeys(("rows", *_TYPES), 0))
            counts["rows"] += 1
            for j, key in enumerate(strong):
                counts[key.partition(":")[0]] += 1
                peer = strong[1 - j] if len(strong) == 2 else None
                # A key associated with two different peers violates the CHECK.
                db.conn.execute(
                    """INSERT INTO blocks VALUES(?,?) ON CONFLICT(key) DO UPDATE
                    SET peer=CASE WHEN blocks.peer<>excluded.peer THEN ''
                                  ELSE COALESCE(blocks.peer,excluded.peer) END""",
                    (key, peer),
                )
        db.conn.executemany(
            """INSERT INTO coverage VALUES(?,?,?,?,?,?)
            ON CONFLICT(source) DO UPDATE SET rows=rows+excluded.rows,email=email+excluded.email,
            linkedin=linkedin+excluded.linkedin,domain=domain+excluded.domain,
            placeId=placeId+excluded.placeId""",
            ((src, *t.values()) for src, t in totals.items()),
        )
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
        db.invalid_crm = True
        raise ValueError(
            "Required CRM input unavailable, malformed or ambiguous. Check mappings and permissions."
        ) from None


def validate_exclusions(db: Index, spec: Spec) -> dict[str, dict[str, int]]:
    """Source freshness, accessibility and immutable lengths are checked at snapshot time."""
    if db.invalid_crm or db.entity != spec.entity:
        raise ValueError("CRM validation did not complete for this entity")
    _tables(db)
    result = {}
    for item in spec.exclusions:
        if item["type"] not in {db.entity, "company"}:
            raise ValueError("CRM list is incompatible with the comparison entity")
        record = db.conn.execute(
            "SELECT rows,email,linkedin,domain,placeId FROM coverage WHERE source=?", (item["id"],)
        ).fetchone()
        if not record and not item.get("allowEmpty"):
            raise ValueError(
                "Required CRM list is empty. Check the source or allow a known empty list."
            )
        result[item["id"]] = dict(
            zip(("rows", *_TYPES, "held"), (*(record or (0,) * 5), 0), strict=True)
        )
    return result


def _suppress(db: Index, coverage: dict[str, dict[str, int]]) -> None:
    if not any(item["rows"] for item in coverage.values()):
        return
    sql = db.conn.execute
    sql("""UPDATE clusters SET disposition='crm',reason='CRM_MATCH' WHERE gid IN (
           SELECT a.gid FROM blocks b JOIN aliases a ON a.key=b.key)""")
    if any(item["domain"] for item in coverage.values()):
        sql("""UPDATE clusters SET disposition='crm',reason='CRM_COMPANY' WHERE gid IN (
            SELECT gid FROM records WHERE company IN (SELECT key FROM blocks))""")
        sql("""UPDATE records SET disposition='crm',reason='CRM_COMPANY'
            WHERE gid IS NULL AND disposition='review' AND company IN (SELECT key FROM blocks)""")
    # A list is checkable if the component shares at least one key type with it.
    sql("""CREATE TEMP TABLE checks(gid INTEGER PRIMARY KEY,mask INTEGER)""")
    sql("""INSERT INTO checks
        SELECT gid,SUM(CASE WHEN key LIKE 'email:%' THEN 1 WHEN key LIKE 'linkedin:%' THEN 2
                            WHEN key LIKE 'domain:%' THEN 4 ELSE 8 END)
        FROM aliases JOIN clusters USING(gid)
        WHERE NOT conflict AND disposition IS NULL GROUP BY gid""")
    if db.entity != "company" and any(item["domain"] for item in coverage.values()):
        sql(
            "UPDATE checks SET mask=mask|4 WHERE gid IN (SELECT gid FROM records WHERE company IS NOT NULL)"
        )
    for item in coverage.values():
        mask = sum(bit for key, bit in _TYPES.items() if item[key])
        if mask:
            item["held"] = sql(
                "SELECT count(*) FROM checks WHERE mask & ? = 0", (mask,)
            ).fetchone()[0]
            sql(
                """UPDATE clusters SET disposition='review',reason='REVIEW_UNCHECKABLE'
                WHERE gid IN (SELECT gid FROM checks WHERE mask & ? = 0)""",
                (mask,),
            )
    sql("DROP TABLE checks")


def _historical_conflicts(db: Index, prior: HistoryView) -> None:
    """Suppress past deliveries without learning from any contradictory component."""
    sql = db.conn.execute
    # A single conflicted chain may cover the whole batch. Keep matches on disk.
    sql("""CREATE TEMP TABLE tied(
        gid INTEGER,lead TEXT,fp TEXT,blocked INTEGER,PRIMARY KEY(gid,lead)
    ) WITHOUT ROWID""")
    for gid, key in sql("""SELECT c.gid,a.key FROM clusters c CROSS JOIN aliases a USING(gid)
                         WHERE c.reason='REVIEW_CONFLICT'"""):
        fp = fingerprint(db.secret, db.entity, key)
        hit = prior.lookup(fp)
        if hit:
            sql("INSERT OR IGNORE INTO tied VALUES(?,?,?,?)", (gid, hit.lead_id, fp, hit.collision))
    sql("""UPDATE clusters SET disposition='history',reason='HISTORY_MATCH'
           WHERE gid IN (SELECT gid FROM tied)""")
    sql("""UPDATE clusters SET reason='HISTORY_COLLISION'
           WHERE gid IN (SELECT gid FROM tied GROUP BY gid HAVING COUNT(*)>1 OR MAX(blocked))""")
    sql("""INSERT INTO changes SELECT fp,lead,'collision' FROM tied JOIN clusters USING(gid)
           WHERE reason='HISTORY_COLLISION' AND NOT blocked""")
    sql("DROP TABLE tied")


def _history(db: Index, prior: HistoryView) -> None:
    sql = db.conn.execute
    # Conflict components are already held. Every candidate below has at most two aliases.
    aliases = sql("""SELECT a.gid,a.key FROM aliases a INDEXED BY alias_group
        JOIN clusters c USING(gid) WHERE c.disposition IS NULL ORDER BY a.gid""")
    for gid, group in groupby(aliases, itemgetter(0)):
        hits = {}
        missing = []
        for _, key in group:
            fp = fingerprint(db.secret, db.entity, key)
            hit = prior.lookup(fp)
            if hit:
                hits[hit.lead_id] = (fp, hit.collision)
            else:
                missing.append(fp)
        if not hits:
            continue
        owner = next(iter(hits))
        collision = (
            len(hits) > 1 or hits[owner][1] or (bool(missing) and prior.alias_count(owner) > 1)
        )
        if collision:
            for lead, (fp, blocked) in hits.items():
                if not blocked:
                    sql("INSERT INTO changes VALUES(?,?,'collision')", (fp, lead))
        elif missing:
            sql("INSERT INTO changes VALUES(?,?,'learn')", (missing[0], owner))
        sql(
            "UPDATE clusters SET disposition='history',reason=? WHERE gid=?",
            ("HISTORY_COLLISION" if collision else "HISTORY_MATCH", gid),
        )


def _copies(db: Index) -> None:
    """Select the best representative independently of coverage or upload order."""
    sql = db.conn.execute
    sql("UPDATE clusters SET disposition='delivered',reason='DELIVERED' WHERE disposition IS NULL")
    sql("""UPDATE records SET (disposition,reason)=(
        SELECT disposition,reason FROM clusters WHERE clusters.gid=records.gid)
        WHERE gid IS NOT NULL""")
    ranked = sql("""SELECT gid,supplier,rid FROM records INDEXED BY ranked
        WHERE disposition='delivered' ORDER BY gid,score DESC,supplier,digest,source,number""")
    last = None
    seen: set[str] = set()
    for gid, supplier, rid in ranked:
        if gid != last:
            last = gid
            seen = {supplier}
            continue
        same = supplier in seen
        seen.add(supplier)
        sql(
            "UPDATE records SET disposition=?,reason=? WHERE rid=?",
            (
                "duplicateWithin" if same else "duplicateAcross",
                "DUPLICATE_WITHIN" if same else "DUPLICATE_ACROSS",
                rid,
            ),
        )


def classify(db: Index, prior: HistoryView | None, spec: Spec) -> Counts:
    if not db.resolved or db.classified or (spec.raw.get("history") and prior is None):
        raise ValueError("Resolve once and supply the configured history before classification")
    guard_disk(db.path.parent)
    coverage = validate_exclusions(db, spec)
    _suppress(db, coverage)
    sql = db.conn.execute
    conflicts = sql("""UPDATE clusters SET disposition='review',reason='REVIEW_CONFLICT'
        WHERE conflict AND disposition IS NULL""").rowcount
    sql("CREATE TABLE changes(fp TEXT,lead_id TEXT,kind TEXT)")
    if prior is not None:
        if conflicts:
            _historical_conflicts(db, prior)
        _history(db, prior)
    _copies(db)
    sql("CREATE UNIQUE INDEX outputs ON clusters(lead_id) WHERE disposition='delivered'")
    counts = dict.fromkeys(_OUTCOMES, 0)
    for status, n in sql("SELECT disposition,count(*) FROM records GROUP BY disposition"):
        if status not in counts:
            raise ValueError("Unclassified source records")
        counts[status] = n
    warnings = []
    if any(item["held"] for item in coverage.values()):
        warnings.append("Some leads could not be checked against every CRM list and were held.")
    if sql("SELECT 1 FROM clusters WHERE reason='HISTORY_COLLISION' LIMIT 1").fetchone():
        warnings.append("A historical identity collision was suppressed without learning new keys.")
    guard_disk(db.path.parent)
    db.conn.commit()
    db.classified = True
    return Counts(counts, sum(counts.values()), counts["delivered"], warnings, coverage)


def iter_delta(db: Index, limit: int | None = None) -> Iterator[Delta]:
    """Only verified output identities enter a partial commit. Never learn on a partial."""
    if not db.classified or (limit is not None and limit < 0):
        raise ValueError("History requires classified and verified deliveries")
    for lead, key in db.conn.execute(
        """SELECT c.lead_id,a.key FROM
        (SELECT gid,lead_id FROM clusters WHERE disposition='delivered' ORDER BY lead_id LIMIT ?) c
        CROSS JOIN aliases a ON a.gid=c.gid ORDER BY c.lead_id,a.key""",
        (-1 if limit is None else limit,),
    ):
        yield Delta(fingerprint(db.secret, db.entity, key), lead, "new")
    if limit is None:
        for change in db.conn.execute("SELECT fp,lead_id,kind FROM changes ORDER BY lead_id,fp"):
            yield Delta(*change)
