"""Disposable SQLite working index. Rebuild from immutable snapshots after a stop."""

import hmac
import json
import sqlite3
from array import array
from collections.abc import Iterable
from hashlib import sha256
from itertools import groupby
from operator import itemgetter
from pathlib import Path
from shutil import disk_usage
from typing import Self

from . import smart
from .contracts import Row
from .identity import DEFAULT_KEYS, diagnostic, domain, keys, match_fields, phone


def guard_disk(path: Path) -> None:
    usage = disk_usage(path)
    if usage.used * 4 >= usage.total * 3:
        raise ValueError("Local disk is at 75% capacity. Increase run storage before retrying.")


class Index:
    def __init__(self, path: Path | str, entity: str, secret: bytes, config: dict | None = None):
        if entity not in {"contact", "company", "location"} or not secret:
            raise ValueError("Comparison requires one supported entity and a scope secret")
        self.fields = match_fields(entity, config)
        self.smart = (config or {}).get("smartMatching", "off")
        if self.smart not in ("off", "review", "auto") or (
            self.smart != "off" and entity != "contact"
        ):
            raise ValueError("Choose a supported smartMatching mode for contacts.")
        self.config = {"matchBy": self.fields, "smartMatching": self.smart}
        self.entity = entity
        self.secret = secret
        self.path = Path(path)
        self.lead_columns: set[str] = set()
        self.resolved = False
        self.classified = False
        self.invalid_crm = False
        self.crm_ready = False
        guard_disk(self.path.parent)
        if str(path) != ":memory:":
            self.path.touch(mode=0o600, exist_ok=False)
        self.conn = sqlite3.connect(path)
        # No durable journal is necessary here. Every restart rebuilds the index.
        self.conn.executescript("""
            PRAGMA journal_mode = OFF;
            PRAGMA synchronous = OFF;
            PRAGMA temp_store = FILE;
            PRAGMA cache_size = -65536;
            CREATE TABLE records (
              rid INTEGER PRIMARY KEY, supplier TEXT, source TEXT, number INTEGER,
              k1 TEXT, k2 TEXT, k3 TEXT, k4 TEXT, company TEXT, score INTEGER, digest BLOB,
              gid INTEGER, disposition TEXT, reason TEXT, smart TEXT
            );
            CREATE TABLE payload (rid INTEGER PRIMARY KEY, body TEXT);

            CREATE TABLE clusters (
              gid INTEGER PRIMARY KEY, lead_id TEXT, conflict INTEGER, disposition TEXT, reason TEXT
            );
            CREATE TABLE members (
              gid INTEGER, supplier TEXT, PRIMARY KEY(gid,supplier)
            ) WITHOUT ROWID;
        """)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def close(self) -> None:
        self.conn.close()


def ingest(db: Index, rows: Iterable[Row]) -> None:
    """Keep payloads separate so grouping, exclusions and economics skip wide text."""
    if db.resolved:
        raise ValueError("Cannot add records after resolution")
    sql = db.conn.execute
    for i, row in enumerate(rows):
        if i % 2000 == 0:
            guard_disk(db.path.parent)
        if not row.supplier_id or row.number < 1:
            raise ValueError("Missing supplier or row reference")
        strong = keys(row, db.entity, db.config)
        fields = {
            k: v
            for k, v in row.values.items()
            if k not in {"status", "_custom", "_filtered"} and v.strip()
        }
        state = reason = None
        if row.values.get("_filtered"):
            state, reason = "filtered", row.values["_filtered"]
        elif diagnostic(row):
            state, reason = "diagnostic", "DIAGNOSTIC"
        elif not fields:
            state, reason = "unusable", "BLANK"
        elif not strong:
            state, reason = "review", "REVIEW_NO_STRONG_KEY"
        if db.entity == "contact":
            # Rejected selected values must neither boost rank nor mask a usable alias.
            for field in db.fields:
                if field in fields and not any(k.startswith(field + ":") for k in strong):
                    del fields[field]
        score = len(fields)
        if strong and db.entity == "contact" and db.fields != DEFAULT_KEYS:
            # The chosen key outranks completeness (at most eleven mapped fields).
            score += 16 * (len(db.fields) - db.fields.index(strong[0].partition(":")[0]))
        body = json.dumps(fields, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        digest = sha256(body.encode()).digest()
        if strong:
            # Track mapped columns in the existing pass, before adding raw custom payloads.
            db.lead_columns.update(fields)
            if "_custom" in row.values:
                fields["_custom"] = row.values["_custom"]
                body = json.dumps(fields, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        host = domain(fields["domain"]) if "domain" in fields else ""
        rid = sql(
            """INSERT INTO records
            (supplier,source,number,k1,k2,k3,k4,company,score,digest,disposition,reason)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                row.supplier_id,
                row.source_id,
                row.number,
                *strong,
                *([None] * (4 - len(strong))),
                "domain:" + host if host else None,
                score,
                digest,
                state,
                reason,
            ),
        ).lastrowid
        if strong:
            sql("INSERT INTO payload VALUES(?,?)", (rid, body))


def group_aliases(conn: sqlite3.Connection, width: int, *, crm: bool = False) -> None:
    """Union by size with path compression. Only eight bytes per *alias* in memory."""
    # Edges, alias text, row references and final memberships all stay on disk.
    table = "blocks" if crm else "aliases"
    source = "crm_rows" if crm else "records"
    conn.execute(f"""CREATE TABLE {table} (
        node INTEGER PRIMARY KEY, key TEXT UNIQUE, gid INTEGER,
        kind TEXT GENERATED ALWAYS AS (substr(key,1,instr(key,':')-1)) VIRTUAL)""")
    columns = [f"k{i}" for i in range(1, width + 1)]
    union = " UNION ".join(
        f"SELECT DISTINCT {col} FROM {source} WHERE {col} IS NOT NULL" for col in columns
    )
    conn.execute(f"INSERT INTO {table}(key) " + union)
    if (
        width == 1
        or not conn.execute(f"SELECT 1 FROM {source} WHERE k2 IS NOT NULL LIMIT 1").fetchone()
    ):
        conn.execute(f"UPDATE {table} SET gid=node")
        return
    slots = conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] + 1
    parent = array("q", [-1]) * slots

    def find(node: int) -> int:
        root = node
        while parent[root] >= 0:
            root = parent[root]
        while node != root:
            nxt = parent[node]
            parent[node] = root
            node = nxt
        return root

    edges = " UNION ALL ".join(
        f"""SELECT a.node,b.node FROM {source} r
            JOIN {table} a ON a.key=r.k1 JOIN {table} b ON b.key=r.{col}
            WHERE r.{col} IS NOT NULL"""
        for col in columns[1:]
    )
    for first, second in conn.execute(edges):
        a, b = find(first), find(second)
        if a != b:
            if parent[a] > parent[b]:
                a, b = b, a
            parent[a] += parent[b]
            parent[b] = a
    conn.executemany(
        f"UPDATE {table} SET gid=? WHERE node=?", ((find(i), i) for i in range(1, slots))
    )


def _unsafe_phone_join(rows: Iterable[tuple]) -> bool:
    """Check whether removing the phone disconnects differently named copies."""
    components: list[set[str]] = []
    named: set[str] = set()
    phone_only = different_names = False
    first_name = ""
    for _, contact_phone, name, switchboard, *keys_for_row in rows:
        if switchboard and "phone:" + phone(switchboard) == contact_phone:
            return True
        # Each non-conflicting component has at most three non-phone keys.
        # Keep the links from unnamed bridge rows as well as the named copies.
        other = {k for k in keys_for_row if k and k != contact_phone}
        person = smart.normalized(name)
        if person:
            first_name = first_name or person
            different_names |= first_name != person
            phone_only |= not other
            named.update(other)
        if other:
            for previous in components.copy():
                if not other.isdisjoint(previous):
                    other.update(previous)
                    components.remove(previous)
            components.append(other)
    return different_names and (phone_only or not any(named <= group for group in components))


def _phone_conflicts(db: Index) -> None:
    """Check every row in a phone component, even when a row omits the number."""
    db.conn.execute("CREATE TEMP TABLE phone_conflicts(gid INTEGER PRIMARY KEY)")
    if "phone" not in db.fields:
        return
    # Repeated alias types are already held by exact conflict detection.
    rows = db.conn.execute("""WITH candidates AS (
        SELECT gid,MAX(key) FILTER(WHERE kind='phone') AS contact_phone
        FROM aliases GROUP BY gid
        HAVING contact_phone IS NOT NULL AND COUNT(*)=COUNT(DISTINCT kind)
    )
    SELECT gid,contact_phone,json_extract(body,'$.name'),json_extract(body,'$.companyPhone'),
           k1,k2,k3,k4
    FROM records JOIN candidates USING(gid) JOIN payload USING(rid) ORDER BY gid""")
    for gid, group in groupby(rows, itemgetter(0)):
        if _unsafe_phone_join(group):
            db.conn.execute("INSERT INTO phone_conflicts VALUES(?)", (gid,))


def resolve(db: Index) -> None:
    """Materialize all components before selecting any winner or excluding any alias."""
    if db.resolved:
        raise ValueError("Index already resolved")
    guard_disk(db.path.parent)
    conn = db.conn
    # No traversal order enters an output ID.
    prefix = b"lead-id:v1\0" + db.entity.encode() + b"\0"

    def opaque(key: str) -> str:
        return hmac.digest(db.secret, prefix + key.encode(), "sha256").hex()

    conn.create_function("opaque", 1, opaque, deterministic=True)
    group_aliases(conn, len(db.fields))
    guard_disk(db.path.parent)
    conn.executescript("""
        CREATE INDEX alias_group ON aliases(gid);
        UPDATE records SET gid=(SELECT gid FROM aliases WHERE key=records.k1)
        WHERE k1 IS NOT NULL;
    """)
    _phone_conflicts(db)
    if db.smart != "off":
        smart.resolve(
            conn,
            db.smart,
            check_switchboards="phone" in db.fields
            and {"phone", "companyPhone"} <= db.lead_columns,
        )
        guard_disk(db.path.parent)
    conn.execute("CREATE INDEX ranked ON records(gid,score DESC,supplier,digest,source,number)")
    # Preserve the original minimum-key rule for the default configuration.
    preferred = "MIN(key)"
    args: tuple[str, ...] = ()
    if len(db.fields) > 1 and db.fields != DEFAULT_KEYS:
        preferred = "COALESCE(" + ",".join("MIN(key) FILTER(WHERE kind=?)" for _ in db.fields) + ")"
        args = db.fields
    conn.execute(
        f"""INSERT INTO clusters(gid,lead_id,conflict)
          SELECT gid, opaque({preferred}), COUNT(*)>COUNT(DISTINCT kind)
          FROM aliases GROUP BY gid""",
        args,
    )
    conn.execute("UPDATE clusters SET conflict=1 WHERE gid IN (SELECT gid FROM phone_conflicts)")
    conn.execute(
        "INSERT OR IGNORE INTO members SELECT gid,supplier FROM records WHERE gid IS NOT NULL"
    )
    db.resolved = True
    guard_disk(db.path.parent)
