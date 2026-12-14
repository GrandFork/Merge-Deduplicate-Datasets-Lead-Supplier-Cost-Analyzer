"""Disposable SQLite working index. Rebuild from immutable snapshots after a stop."""

import hmac
import json
import sqlite3
from array import array
from collections.abc import Iterable
from hashlib import sha256
from pathlib import Path
from shutil import disk_usage
from typing import Self

from .contracts import Row
from .identity import diagnostic, domain, keys


def guard_disk(path: Path) -> None:
    usage = disk_usage(path)
    if usage.used * 4 >= usage.total * 3:
        raise ValueError("Local disk is at 75% capacity. Increase run storage before retrying.")


class Index:
    def __init__(self, path: Path, entity: str, secret: bytes):
        if entity not in {"contact", "company", "location"} or not secret:
            raise ValueError("Comparison requires one supported entity and a scope secret")
        self.entity = entity
        self.secret = secret
        self.path = Path(path)
        self.resolved = False
        self.classified = False
        self.invalid_crm = False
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
              k1 TEXT, k2 TEXT, company TEXT, score INTEGER, digest BLOB,
              gid INTEGER, disposition TEXT, reason TEXT
            );
            CREATE TABLE payload (rid INTEGER PRIMARY KEY, body TEXT);
            CREATE TABLE aliases(node INTEGER PRIMARY KEY, key TEXT UNIQUE, gid INTEGER);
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
        strong = keys(row, db.entity)
        fields = {k: v for k, v in row.values.items() if v.strip() and k != "status"}
        state = reason = None
        if diagnostic(row):
            state, reason = "diagnostic", "DIAGNOSTIC"
        elif not fields:
            state, reason = "unusable", "BLANK"
        elif not strong:
            state, reason = "review", "REVIEW_NO_STRONG_KEY"
        if db.entity == "contact":
            for field in ("email", "linkedin"):
                if field in fields and not any(k.startswith(field + ":") for k in strong):
                    del fields[field]
        body = json.dumps(fields, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        host = domain(fields["domain"]) if "domain" in fields else ""
        rid = sql(
            """INSERT INTO records
            (supplier,source,number,k1,k2,company,score,digest,disposition,reason)
            VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (
                row.supplier_id,
                row.source_id,
                row.number,
                strong[0] if strong else None,
                strong[1] if len(strong) > 1 else None,
                "domain:" + host if host else None,
                len(fields),
                sha256(body.encode()).digest(),
                state,
                reason,
            ),
        ).lastrowid
        if strong:
            sql("INSERT INTO payload VALUES(?,?)", (rid, body))


def _connect(conn: sqlite3.Connection) -> None:
    """Union by size with path compression. Only eight bytes per *alias* in memory."""
    # Edges, alias text, row references and final memberships all stay on disk.
    slots = conn.execute("SELECT count(*) FROM aliases").fetchone()[0] + 1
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

    for first, second in conn.execute("""
            SELECT a.node,b.node FROM records r
            JOIN aliases a ON a.key=r.k1 JOIN aliases b ON b.key=r.k2
            WHERE r.k2 IS NOT NULL"""):
        a, b = find(first), find(second)
        if a != b:
            if parent[a] > parent[b]:
                a, b = b, a
            parent[a] += parent[b]
            parent[b] = a
    conn.executemany(
        "UPDATE aliases SET gid=? WHERE node=?", ((find(i), i) for i in range(1, slots))
    )


def resolve(db: Index) -> None:
    """Materialize all components before selecting any winner or excluding any alias."""
    if db.resolved:
        raise ValueError("Index already resolved")
    guard_disk(db.path.parent)
    conn = db.conn
    # Typed keys sort email before profile. No traversal order enters an output ID.
    prefix = b"lead-id:v1\0" + db.entity.encode() + b"\0"

    def opaque(key: str) -> str:
        return hmac.digest(db.secret, prefix + key.encode(), "sha256").hex()

    conn.create_function("opaque", 1, opaque, deterministic=True)
    conn.execute("""INSERT INTO aliases(key)
        SELECT k1 FROM records WHERE k1 IS NOT NULL
        UNION SELECT k2 FROM records WHERE k2 IS NOT NULL""")
    if conn.execute("SELECT 1 FROM records WHERE k2 IS NOT NULL LIMIT 1").fetchone():
        _connect(conn)
    else:
        conn.execute("UPDATE aliases SET gid=node")
    guard_disk(db.path.parent)
    conn.executescript("""
        CREATE INDEX alias_group ON aliases(gid);
        UPDATE records SET gid=(SELECT gid FROM aliases WHERE key=records.k1)
        WHERE k1 IS NOT NULL;
        CREATE INDEX ranked ON records(gid,score DESC,supplier,digest,source,number);
        INSERT INTO clusters(gid,lead_id,conflict)
          SELECT gid, opaque(MIN(key)), COUNT(*)>2 FROM aliases GROUP BY gid;
        INSERT OR IGNORE INTO members SELECT gid,supplier FROM records WHERE gid IS NOT NULL;
    """)
    # Every edge links one email to one profile. A third distinct key proves a
    # contradiction anywhere in the component. Other entities have no edges.
    db.resolved = True
    guard_disk(db.path.parent)
