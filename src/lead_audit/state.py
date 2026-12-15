"""Local, single-filesystem history adapter. All operations use the same POSIX lock.

A signed manifest is the only mutable publication point. Rebuilding the lookup
index from immutable chunks also verifies the complete pre-delivery snapshot.
The caller must keep this directory private and outside the output tree.
"""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import sqlite3
import struct
import tempfile
import zlib
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .identity import DEFAULT_KEYS, match_fields
from .index import guard_disk

RULES = "v1"
DAY = 86400
_RECORD = struct.Struct(">32s32sq?")
_CHUNK = 50_000 * _RECORD.size
_BAD = "History is unavailable or damaged. Restore the restricted scope before retrying."


def _encode(value: object) -> bytes:
    return json.dumps(value, separators=(",", ":"), sort_keys=True).encode()


def fingerprint(secret: bytes, entity: str, key: str) -> str:
    kind, _, value = key.partition(":")
    if not kind or not value:
        raise ValueError("Invalid history key")
    data = _encode(["history", RULES, entity, kind, value])
    return hmac.digest(secret, data, "sha256").hex()


def _binary(value: str) -> bytes:
    if not re.fullmatch("[a-f0-9]{64}", value):
        raise ValueError("Invalid history fingerprint")
    return bytes.fromhex(value)


@dataclass(frozen=True)
class Hit:
    lead_id: str
    collision: bool


@dataclass(frozen=True)
class Delta:
    fingerprint: str
    lead_id: str
    kind: str


@dataclass(frozen=True)
class Scope:
    path: Path
    name: str
    entity: str
    now: datetime
    initialize: bool
    retention_days: int
    version: str = RULES
    max_aliases: int = 2

    @property
    def settings_digest(self) -> str:
        """Bind a hosted project to one entity, exact matching rules and expiry policy."""
        return hashlib.sha256(
            _encode([self.path.name, self.version, self.retention_days])
        ).hexdigest()

    def snapshot_files(self) -> list[Path]:
        """Select only committed history. Leave journals, ledgers and source data local."""
        marker = self.path.with_suffix(".lock")
        with _locked(self) as (manifest, _):
            if manifest["owner"] or marker.read_bytes() != b"initialized":
                raise ValueError(_BAD)
            files = [marker, self.path / "manifest", self.path / "secret"]
            for checksum in manifest["chunks"]:
                _binary(checksum)
                files.append(self.path / (checksum + ".chunk"))
            return files

    @classmethod
    def from_raw(cls, root: Path, raw: dict, account: str, now: datetime) -> Scope:
        history = raw.get("history") or {}
        name = history.get("scope")
        days = history.get("retentionDays", 180)
        if not isinstance(name, str) or not name or type(days) is not int or days < 1:
            raise ValueError("History requires a scope and positive retention period")
        entity = raw.get("entity", "contact")
        workflow = ["direct"]
        if "group" in raw:
            group = raw["group"]
            if (
                not isinstance(group, dict)
                or not isinstance(group.get("id"), str)
                or not group["id"].strip()
            ):
                raise ValueError("Grouped history requires a group ID")
            workflow = ["group", group["id"]]
        # Do not key the path by rules. A rules change must trip the compatibility check.
        scope_id = hashlib.sha256(_encode([account, workflow, entity, name])).hexdigest()
        fields = match_fields(entity, raw)
        smart = raw.get("smartMatching", "off")
        version = RULES
        if entity == "contact" and (fields != DEFAULT_KEYS or smart != "off"):
            version += ":" + hashlib.sha256(_encode([fields, smart])).hexdigest()
        return cls(
            root / "history" / scope_id,
            name,
            entity,
            now,
            history.get("initialize") is True,
            days,
            version,
            len(fields),
        )


@dataclass(frozen=True)
class Claim:
    scope: Scope
    operation_id: str
    generation: int
    secret: bytes = field(repr=False)
    token: str = field(repr=False)
    as_of: int

    def _verify(self, manifest: dict) -> None:
        owner = manifest.get("owner")
        if (
            not owner
            or owner["token"] != self.token
            or owner["op"] != self.operation_id
            or self.generation != manifest["generation"]
        ):
            raise ValueError("History claim lost. Stop delivery and inspect the current operation.")

    def check(self) -> None:
        with _locked(self.scope) as (manifest, _):
            self._verify(manifest)


def _atomic(path: Path, data: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        try:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
            os.replace(file.name, path)
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            Path(file.name).unlink(missing_ok=True)


def _save(scope: Scope, manifest: dict, secret: bytes) -> None:
    data = _encode(manifest)
    _atomic(scope.path / "manifest", hmac.digest(secret, data, "sha256") + data)


@contextmanager
def _locked(scope: Scope, *, create: bool = False) -> Iterator[tuple[dict, bytes]]:
    path = scope.path
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with path.with_suffix(".lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if not path.exists():
                if not create or not scope.initialize or lock.tell():
                    raise ValueError("History not initialized or missing. Inspect the scope first.")
                path.mkdir(mode=0o700)
                secret = secrets.token_bytes(32)
                _atomic(path / "secret", secret)
                _save(
                    scope,
                    {
                        "id": path.name,
                        "version": scope.version,
                        "generation": 0,
                        "chunks": [],
                        "aliases": 0,
                        "receipts": {},
                        "owner": None,
                    },
                    secret,
                )
                # Prevent a later initialize=true from hiding accidental deletion.
                lock.write(b"initialized")
                lock.flush()
                os.fsync(lock.fileno())
            if path.is_symlink() or path.stat().st_mode & 0o777 != 0o700:
                raise ValueError(_BAD)
            secret = (path / "secret").read_bytes()
            signed = (path / "manifest").read_bytes()
            if len(secret) != 32 or not hmac.compare_digest(
                signed[:32], hmac.digest(secret, signed[32:], "sha256")
            ):
                raise ValueError(_BAD)
            manifest = json.loads(signed[32:])
            if manifest["id"] != path.name or manifest["version"] != scope.version:
                raise ValueError("Incompatible history scope or normalization version")
            yield manifest, secret
    except (OSError, sqlite3.Error, zlib.error, struct.error, json.JSONDecodeError):
        raise ValueError(_BAD) from None


def _chunk(scope: Scope, checksum: str) -> bytes:
    path = scope.path / (checksum + ".chunk")
    if path.stat().st_size > 4_000_000:
        raise ValueError(_BAD)
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != checksum:
        raise ValueError(_BAD)
    return data


async def ensure(scope: Scope) -> None:
    """Check every referenced block before accepting a paid stage."""
    with _locked(scope, create=True) as (manifest, _):
        for checksum in manifest["chunks"]:
            _chunk(scope, checksum)


def _batch_key(batch_id: str) -> str:
    return hashlib.sha256(batch_id.encode()).hexdigest()


def _replayed(manifest: dict, scope: Scope, batch_id: str, digest: str) -> dict | None:
    old = manifest["receipts"].get(_batch_key(batch_id))
    if not old or old["until"] <= scope.now.timestamp():
        return None
    if old["digest"] != digest:
        raise ValueError("The batch ID was used for different inputs")
    return {**old["receipt"], "batchId": batch_id, "generation": old["generation"]}


async def replay(scope: Scope, batch_id: str, digest: str) -> dict | None:
    with _locked(scope, create=True) as (manifest, _):
        return _replayed(manifest, scope, batch_id, digest)


async def claim(
    scope: Scope, operation_id: str, batch_id: str = "", digest: str = "", *, resume: bool = False
) -> Claim:
    with _locked(scope, create=not resume) as (manifest, secret):
        owner = manifest["owner"]
        if batch_id and _replayed(manifest, scope, batch_id, digest) is not None:
            raise ValueError("Batch already committed. Check its replay receipt.")
        expected = {
            "op": operation_id,
            "batch": _batch_key(batch_id) if batch_id else "",
            "digest": digest,
            "days": scope.retention_days,
        }
        if (owner or resume) and (
            not resume or not owner or any(owner[k] != v for k, v in expected.items())
        ):
            raise ValueError("History held. Recover the original operation before continuing.")
        token = secrets.token_hex(32)
        as_of = owner["asOf"] if owner else int(scope.now.timestamp())
        manifest["owner"] = {**expected, "token": token, "asOf": as_of}
        _save(scope, manifest, secret)
        return Claim(scope, operation_id, manifest["generation"], secret, token, as_of)


async def release(claim: Claim) -> None:
    """Abandon a claim only if the caller proved that no effects occurred."""
    with _locked(claim.scope) as (manifest, secret):
        claim._verify(manifest)
        manifest["owner"] = None
        _save(claim.scope, manifest, secret)


class HistoryView:
    def __init__(self, db: sqlite3.Connection):
        self._db = db
        self._indexed = False

    def alias_count(self, lead_id: str) -> int:
        """Allow alias learning only when every existing fingerprint is accounted for."""
        if not self._indexed:
            self._db.execute("CREATE INDEX by_lead ON aliases(lead)")
            self._indexed = True
        return self._db.execute(
            "SELECT count(*) FROM aliases WHERE lead=?", (_binary(lead_id),)
        ).fetchone()[0]

    def lookup(self, fingerprint: str) -> Hit | None:
        row = self._db.execute(
            "SELECT lead, collision FROM aliases WHERE fp=?", (_binary(fingerprint),)
        ).fetchone()
        return Hit(row[0].hex(), bool(row[1])) if row else None

    def close(self) -> None:
        self._db.close()


def _index(scope: Scope, manifest: dict, cutoff: int) -> sqlite3.Connection:
    # An empty database name opens a private temporary disk database, removed on close.
    guard_disk(scope.path)
    guard_disk(Path(tempfile.gettempdir()))
    db = sqlite3.connect("")
    try:
        db.executescript("""
            PRAGMA temp_store=FILE;
            PRAGMA cache_size=-8192;
            CREATE TABLE aliases(fp BLOB PRIMARY KEY, lead BLOB, expiry INTEGER,
                                 collision INTEGER) WITHOUT ROWID;
        """)
        count = 0
        for checksum in manifest["chunks"]:
            guard_disk(Path(tempfile.gettempdir()))
            raw = zlib.decompress(_chunk(scope, checksum))
            count += len(raw) // _RECORD.size
            db.executemany(
                "INSERT INTO aliases VALUES(?,?,?,?)",
                (r for r in _RECORD.iter_unpack(raw) if r[2] > cutoff),
            )
        if count != manifest["aliases"]:
            raise ValueError(_BAD)
        return db
    except BaseException:
        db.close()
        raise


async def load_history(claim: Claim) -> HistoryView:
    with _locked(claim.scope) as (manifest, _):
        claim._verify(manifest)
        return HistoryView(_index(claim.scope, manifest, claim.as_of))


def _apply(db: sqlite3.Connection, delta: Iterable[Delta], until: int, max_aliases: int) -> None:
    indexed = False
    for count, change in enumerate(delta):
        if count % 2000 == 0:
            guard_disk(Path(tempfile.gettempdir()))
        lead = _binary(change.lead_id)
        if change.kind == "new":
            db.execute(
                "INSERT INTO aliases VALUES(?,?,?,0)", (_binary(change.fingerprint), lead, until)
            )
            continue
        if not indexed:
            db.execute("CREATE INDEX by_lead ON aliases(lead)")
            indexed = True
        if change.kind == "collision":
            if not db.execute("UPDATE aliases SET collision=1 WHERE lead=?", (lead,)).rowcount:
                raise ValueError("Unknown historical collision")
        elif change.kind == "learn":
            old = db.execute(
                "SELECT expiry,collision FROM aliases WHERE lead=? LIMIT ?", (lead, max_aliases)
            ).fetchall()
            if not old or len(old) >= max_aliases or any(collision for _, collision in old):
                raise ValueError("Cannot add a conflicting historical alias")
            db.execute(
                "INSERT INTO aliases VALUES(?,?,?,0)",
                (_binary(change.fingerprint), lead, old[0][0]),
            )
        else:
            raise ValueError("Unknown history change")


def _publish(scope: Scope, manifest: dict, secret: bytes, db: sqlite3.Connection, now: int) -> int:
    def chunk(records: bytearray) -> str:
        guard_disk(scope.path)
        data = zlib.compress(records, level=1)
        checksum = hashlib.sha256(data).hexdigest()
        path = scope.path / (checksum + ".chunk")
        if not path.exists():
            _atomic(path, data)
        if path.stat().st_size > 4_000_000 or path.read_bytes() != data:
            raise ValueError(_BAD)
        return checksum

    chunks = []
    records = bytearray()
    count = 0
    for row in db.execute("SELECT fp,lead,expiry,collision FROM aliases ORDER BY fp"):
        records.extend(_RECORD.pack(*row))
        count += 1
        if len(records) == _CHUNK:
            chunks.append(chunk(records))
            records.clear()
    if records:
        chunks.append(chunk(records))
    manifest["chunks"] = chunks
    manifest["aliases"] = count
    manifest["owner"] = None
    manifest["receipts"] = {k: v for k, v in manifest["receipts"].items() if v["until"] > now}
    manifest["generation"] += 1
    _save(scope, manifest, secret)
    kept = set(chunks)
    for path in scope.path.glob("*.chunk"):
        if path.stem not in kept:
            path.unlink()
    return manifest["generation"]


async def commit(claim: Claim, delta: Iterable[Delta], receipt: dict) -> int:
    scope = claim.scope
    now = int(scope.now.timestamp())
    with _locked(scope) as (manifest, secret):
        claim._verify(manifest)
        batch = manifest["owner"]["batch"]
        if batch:
            manifest["receipts"][batch] = {
                "generation": claim.generation + 1,
                "receipt": receipt,
                "digest": manifest["owner"]["digest"],
                "until": now + 180 * DAY,
            }
        with closing(_index(scope, manifest, claim.as_of)) as db:
            _apply(db, delta, now + scope.retention_days * DAY, scope.max_aliases)
            return _publish(scope, manifest, secret, db, now)


async def purge(scope: Scope, cutoff: datetime, confirmation: str | None = None) -> dict[str, int]:
    with _locked(scope) as (manifest, secret):
        if manifest["owner"]:
            raise ValueError("History held. Recover before purging.")
        before = manifest["aliases"]
        receipts = len(manifest["receipts"])
        if confirmation is not None:
            if confirmation != scope.name:
                raise ValueError("Exact history scope confirmation required")
            shutil.rmtree(scope.path)
            with scope.path.with_suffix(".lock").open("r+b") as lock:
                lock.truncate(0)
            return {"aliases": before, "receipts": receipts}
        now = int(cutoff.timestamp())
        with closing(_index(scope, manifest, now)) as db:
            _publish(scope, manifest, secret, db, now)
        return {
            "aliases": before - manifest["aliases"],
            "receipts": receipts - len(manifest["receipts"]),
        }
