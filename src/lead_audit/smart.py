"""Conservative, bounded suggestions between exact contact groups."""

import re
import sqlite3
import unicodedata
from collections.abc import Iterator
from itertools import chain, combinations, groupby, islice
from operator import itemgetter

from .identity import phone, placeholder

# Limit the number of distinct profiles compared within each company/initials
# block. Oversized blocks stay on hold instead of producing a quadratic report.
_LIMIT = 24


def normalized(text: str | None) -> str:
    if not text or len(text) > 256:
        return ""
    folded = unicodedata.normalize("NFKD", text.casefold())
    ascii_folded = "".join(ch for ch in folded if not unicodedata.combining(ch))
    result = " ".join(re.findall(r"[^\W_]+", ascii_folded))
    return "" if placeholder(result) else result


def _initials(name: str) -> str:
    parts = name.split()
    if (
        len(name) < 7
        or len(parts) < 2
        or min(len(parts[0]), len(parts[-1])) < 2
        or not all(p.isalpha() for p in parts)
    ):
        return ""
    return parts[0][0] + parts[-1][0]


def _near(a: str, b: str) -> bool:
    """At most one insertion, deletion or substitution, in linear time."""
    if len(a) > len(b):
        a, b = b, a
    if len(b) - len(a) > 1:
        return False
    for i, ch in enumerate(a):
        if ch != b[i]:
            return a[i + int(len(a) == len(b)) :] == b[i + 1 :]
    return True


def _candidates(conn: sqlite3.Connection) -> None:
    sql = conn.execute
    conn.create_function("normalized", 1, normalized, deterministic=True)
    conn.create_function("initials", 1, _initials, deterministic=True)
    # Repeated supplier copies with identical evidence count just once.
    sql("""CREATE TEMP TABLE features AS
        SELECT r.company, r.gid, r.source, r.number,
               normalized(json_extract(p.body,'$.name')) AS person,
               normalized(json_extract(p.body,'$.title')) AS title
        FROM records r JOIN payload p USING(rid)""")
    sql("""CREATE TEMP TABLE inconsistent(gid INTEGER PRIMARY KEY)""")
    sql("""INSERT INTO inconsistent SELECT gid FROM features GROUP BY gid
           HAVING COUNT(DISTINCT NULLIF(person,''))>1 OR COUNT(DISTINCT company)>1
           OR COUNT(DISTINCT NULLIF(title,''))>1""")
    profiles = sql("""WITH ranked AS (
        SELECT *,initials(person) AS prefix, ROW_NUMBER() OVER (
            PARTITION BY gid,company,person,title ORDER BY source,number
        ) n FROM features WHERE company IS NOT NULL
    )
    SELECT company,prefix,gid,source,number,person,title FROM ranked
    WHERE n=1 AND prefix<>'' ORDER BY company,prefix,source,number""")
    for _, block in groupby(profiles, itemgetter(0, 1)):
        sample = list(islice(block, _LIMIT + 1))
        if len(sample) > _LIMIT:
            conn.executemany(
                "INSERT OR IGNORE INTO crowded VALUES(?)",
                ((item[2],) for item in chain(sample, block)),
            )
            continue
        for a, b in combinations(sample, 2):
            if a[2] == b[2] or not _near(a[5], b[5]):
                continue
            strong = len(a[6]) >= 3 and a[6] == b[6]
            for left, right in ((a, b), (b, a)):
                sql(
                    """INSERT INTO suggestions VALUES(?,?,?,?,?,?,?)
                    ON CONFLICT(gid,peer) DO UPDATE SET strong=MIN(strong,excluded.strong)""",
                    (left[2], right[2], left[3], left[4], right[3], right[4], strong),
                )


def resolve(conn: sqlite3.Connection, mode: str, *, check_switchboards: bool = True) -> None:
    """Only disjoint, unambiguous pairs can affect exact group membership."""
    conn.executescript("""
        CREATE TEMP TABLE suggestions (
            gid INTEGER, peer INTEGER, source TEXT, number INTEGER,
            other_source TEXT, other_number INTEGER, strong INTEGER,
            PRIMARY KEY(gid,peer)
        ) WITHOUT ROWID;
        CREATE TEMP TABLE crowded (gid INTEGER PRIMARY KEY);
        CREATE TEMP TABLE choices (
            gid INTEGER PRIMARY KEY, peer INTEGER, n INTEGER, strong INTEGER, evidence TEXT
        );
    """)
    _candidates(conn)
    conn.executescript("""
        DROP TABLE features;
        INSERT INTO choices(gid,peer,n,strong)
            SELECT gid,MIN(peer),COUNT(*),MIN(strong) FROM suggestions GROUP BY gid;
        INSERT OR REPLACE INTO choices(gid,n) SELECT gid,2 FROM crowded;
    """)
    if check_switchboards:
        # A peer's direct number may be marked as a switchboard on any copy,
        # including a partial record that did not provide the name or domain.
        conn.create_function("direct_phone", 1, phone, deterministic=True)
        conn.execute("""INSERT OR IGNORE INTO inconsistent(gid)
            SELECT r.gid FROM records r
            JOIN choices c ON c.gid=r.gid
            JOIN aliases a ON a.gid=c.peer AND a.kind='phone'
            JOIN payload p ON p.rid=r.rid
            WHERE r.gid IS NOT NULL AND c.n=1
              AND a.key='phone:' || direct_phone(
                  COALESCE(json_extract(p.body,'$.companyPhone'),''))""")
    # Two exact groups cannot share a key. If both have the same key type,
    # their values must disagree. A conflict in either group rules out merging.
    conn.execute(
        """UPDATE choices AS c SET evidence = CASE
        WHEN n>1 OR (SELECT n FROM choices WHERE gid=c.peer)>1
            THEN 'SMART_REVIEW_AMBIGUOUS'
        WHEN EXISTS(SELECT 1 FROM phone_conflicts WHERE gid IN (c.gid,c.peer))
          OR EXISTS(SELECT 1 FROM inconsistent WHERE gid IN (c.gid,c.peer))
          OR EXISTS(SELECT kind FROM aliases WHERE gid IN (c.gid,c.peer)
                    GROUP BY kind HAVING COUNT(*)>1)
            THEN 'SMART_REVIEW_CONFLICT'
        WHEN ?='auto' AND strong THEN 'SMART_MERGED_NAME_DOMAIN_TITLE'
        ELSE 'SMART_REVIEW_NAME_DOMAIN' END""",
        (mode,),
    )
    conn.execute("""UPDATE records SET smart=(SELECT evidence FROM choices WHERE gid=records.gid)
                    WHERE gid IN (SELECT gid FROM choices)""")
    if mode == "auto":
        for table in ("records", "aliases"):
            conn.execute(f"""UPDATE {table} SET gid=(SELECT peer FROM choices WHERE gid={table}.gid)
                    WHERE gid IN (SELECT gid FROM choices WHERE gid>peer
                                  AND evidence='SMART_MERGED_NAME_DOMAIN_TITLE')""")


def pairs(conn: sqlite3.Connection) -> Iterator[tuple[str, int, str, int, str]]:
    """Give a reviewer the two source references without names or contact details."""
    if not conn.execute("SELECT 1 FROM sqlite_temp_master WHERE name='suggestions'").fetchone():
        return
    yield from conn.execute("""SELECT source,number,other_source,other_number,evidence
        FROM suggestions JOIN choices USING(gid)
        WHERE (source,number)<(other_source,other_number)
        ORDER BY source,number,other_source,other_number""")
