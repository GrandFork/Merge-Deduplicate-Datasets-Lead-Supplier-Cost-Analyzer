"""Optional, run-local Google Sheets delivery after the primary publication is verified."""

import asyncio
import csv
import json
import re
import time
from base64 import urlsafe_b64encode
from collections.abc import Generator, Iterator
from contextlib import closing
from dataclasses import dataclass
from http.client import HTTPSConnection
from pathlib import Path
from tempfile import TemporaryFile
from typing import BinaryIO
from urllib.parse import urlencode

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from .delivery import digest, encoded, safe_id, verify_manifest

INVALID = (
    "Enable Sheets export and provide an output spreadsheet and Google service account JSON key."
)
_TOKEN_URL = "https://oauth2.googleapis.com/token"
_SCOPE = "https://www.googleapis.com/auth/spreadsheets"
_CLEAN = (
    "name",
    "company",
    "email",
    "phone",
    "linkedin",
    "supplierIds",
    "exclusiveTo",
    "domain",
    "title",
    "customId",
    "placeId",
    "entity",
    "leadId",
    "batchId",
)
MAX_ROWS = 100_000
MAX_CELLS = 5_000_000
CHUNK_ROWS = 10_000
CHUNK_BYTES = 1_900_000
MAX_CHUNKS = 50
_MAX_REPLY = 65_536


@dataclass(frozen=True, slots=True, repr=False)
class Destination:
    spreadsheet_id: str
    email: str
    key_id: str
    key: rsa.RSAPrivateKey


def bind(destination: str, credentials: str) -> Destination:
    """Validate decrypted input offline. Discard tab selectors and all OAuth routing fields."""
    from .sheets import parse_sheet

    try:
        doc = parse_sheet(destination).id
        if not isinstance(credentials, str) or len(credentials) > 16_384:
            raise ValueError
        data = json.loads(credentials)
        if (
            data["type"] != "service_account"
            or data.get("token_uri", _TOKEN_URL) != _TOKEN_URL
            or not re.fullmatch(
                r"[a-zA-Z0-9._-]+@(?:[a-zA-Z0-9-]+\.)+gserviceaccount\.com", data["client_email"]
            )
            or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", data["private_key_id"])
        ):
            raise ValueError
        key = serialization.load_pem_private_key(data["private_key"].encode("ascii"), password=None)
        if not isinstance(key, rsa.RSAPrivateKey) or key.key_size < 2048:
            raise ValueError
        return Destination(doc, data["client_email"], data["private_key_id"], key)
    except (
        ValueError,
        TypeError,
        AttributeError,
        LookupError,
        RecursionError,
        OverflowError,
        UnsupportedAlgorithm,
    ):
        # Don't surface key material, JSON parse errors, link fragments or provider messages.
        raise ValueError(INVALID) from None


class _TooLarge(ValueError):
    pass


class _Rejected(ValueError):
    pass


def _post(host: str, path: str, body: bytes, token: str = "") -> dict:
    """One direct TLS request. Never redirect, retry, or expose an error body."""
    headers = {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}
    if token:
        headers.update({"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    with closing(HTTPSConnection(host, timeout=30)) as client:
        client.request("POST", path, body=body, headers=headers)
        reply = client.getresponse()
        if 400 <= reply.status < 500 and reply.status != 408:
            raise _Rejected
        mime = reply.getheader("Content-Type", "").partition(";")[0].strip().lower()
        if reply.status != 200 or mime != "application/json":
            raise ValueError
        raw = reply.read(_MAX_REPLY + 1)
        size = reply.getheader("Content-Length")
        if len(raw) > _MAX_REPLY or size is not None and int(size) != len(raw):
            raise ValueError
        data = json.loads(raw)
        if not isinstance(data, dict) or "error" in data:
            raise ValueError
        return data


def _access_token(destination: Destination) -> str:
    """Exchange a five-minute RS256 assertion. No Drive scope or user impersonation."""

    def b64(data: bytes) -> bytes:
        return urlsafe_b64encode(data).rstrip(b"=")

    now = int(time.time())
    header = {"typ": "JWT", "alg": "RS256", "kid": destination.key_id}
    claims = {
        "iss": destination.email,
        "scope": _SCOPE,
        "aud": _TOKEN_URL,
        "iat": now,
        "exp": now + 300,
    }
    message = b64(encoded(header)) + b"." + b64(encoded(claims))
    signature = destination.key.sign(message, padding.PKCS1v15(), hashes.SHA256())
    form = urlencode(
        {
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion": message + b"." + b64(signature),
        }
    )
    reply = _post("oauth2.googleapis.com", "/token", form.encode("ascii"))
    token = reply["access_token"]
    if reply["token_type"] != "Bearer" or not re.fullmatch(r"[A-Za-z0-9._~+/-]{1,8192}=*", token):
        raise ValueError
    return token


def _rows(
    folder: Path, leads: Iterator[dict], parts: list[dict], export: dict | None
) -> Generator[tuple[str, ...]]:
    if export is None:
        yield _CLEAN
        for lead in leads:
            values = {**lead, "supplierIds": ", ".join(lead["supplierIds"])}
            yield tuple("" if values.get(k) is None else values[k] for k in _CLEAN)
        return

    from .custom_export import project
    from .reports import _safe

    # Recreate literal text and check it against every guarded CSV cell. Stripping a
    # leading apostrophe from the CSV alone would also change valid user data.
    with closing(project(leads, export, folder)) as projection:
        header = next(projection)
        yield header
        for item in parts:
            with (folder / item["name"]).open(encoding="utf-8", newline="") as stream:
                reader = csv.reader(stream, strict=True)
                if next(reader) != list(map(_safe, header)):
                    raise ValueError
                for _ in range(item["rows"]):
                    row = next(projection)
                    yield row
                    if next(reader) != list(map(_safe, row)):
                        raise ValueError
                if next(reader, None) is not None:
                    raise ValueError
        if next(projection, None) is not None:
            raise ValueError


def _prepare(
    folder: Path, result: dict, export: dict | None, sheet_id: int, spool: BinaryIO
) -> tuple[str, list[dict]]:
    """Validate the entire projection and spool bounded RAW requests before contacting Google."""
    count = result["delivered"]
    if count > MAX_ROWS:
        raise _TooLarge
    files = result["manifest"]
    (dataset,) = [f for f in files if f["name"] == "dataset.jsonl"]
    parts = [f for f in files if f["name"].startswith("EXPORT")]
    if dataset["rows"] != count or bool(parts) != (export is not None):
        raise ValueError
    source = "dataset.jsonl"
    if parts:
        if sum(f["rows"] for f in parts) != count:
            raise ValueError
        names = [f["name"] for f in parts]
        if names == ["EXPORT.csv"]:
            source = "EXPORT.csv"
        elif names == [f"EXPORT-{n:05d}.csv" for n in range(1, len(parts) + 1)]:
            source = "EXPORT-*.csv"
        else:
            raise ValueError
    verify_manifest(folder, [dataset, *parts])

    grids: list[dict] = []
    rows: list[tuple[str, ...]] = []
    start = width = used = 0

    def flush() -> None:
        nonlocal start, used
        if len(grids) >= MAX_CHUNKS:
            raise _TooLarge
        grid = {
            "sheetId": sheet_id,
            "startRowIndex": start,
            "endRowIndex": start + len(rows),
            "startColumnIndex": 0,
            "endColumnIndex": width,
        }
        data = {"dataFilter": {"gridRange": grid}, "majorDimension": "ROWS", "values": rows}
        body = encoded({"valueInputOption": "RAW", "data": [data]})
        if len(body) > CHUNK_BYTES:
            raise _TooLarge
        spool.write(body + b"\n")
        grids.append(grid)
        start += len(rows)
        rows.clear()
        used = 0

    with (
        (folder / "dataset.jsonl").open("rb") as stream,
        closing(_rows(folder, map(json.loads, stream), parts, export)) as projection,
    ):
        for i, row in enumerate(projection):
            if i == 0:
                width = len(row)
                if width * (count + 1) > MAX_CELLS:
                    raise _TooLarge
            if not width or len(row) != width or i > count:
                raise ValueError
            if any(len(v) > 25_000 and len(v.encode("utf-16-le")) > 100_000 for v in row):
                raise _TooLarge
            size = len(encoded(row)) + 1
            # Reserve room for the envelope and numeric range coordinates.
            if rows and (len(rows) == CHUNK_ROWS or used + size > CHUNK_BYTES - 256):
                flush()
            rows.append(row)
            used += size
    if start + len(rows) != count + 1:
        raise ValueError
    flush()
    spool.seek(0)
    return source, grids


async def _write(
    doc: str, token: str, properties: dict, grids: list[dict], spool: BinaryIO
) -> None:
    """Add only a fresh tab. Every subsequent mutation addresses its immutable numeric ID."""

    async def post(endpoint: str, body: bytes) -> dict:
        reply = await asyncio.to_thread(
            _post, "sheets.googleapis.com", f"/v4/spreadsheets/{doc}{endpoint}", body, token
        )
        if reply["spreadsheetId"] != doc:
            raise ValueError
        return reply

    add = {"addSheet": {"properties": properties}}
    reply = await post(":batchUpdate", encoded({"requests": [add]}))
    (created,) = reply["replies"]
    tab = created["addSheet"]["properties"]
    if (
        tab["sheetId"] != properties["sheetId"]
        or tab["title"] != properties["title"]
        or tab["hidden"] is not True
        or any(tab["gridProperties"][k] != v for k, v in properties["gridProperties"].items())
    ):
        raise ValueError

    for grid, body in zip(grids, spool, strict=True):
        reply = await post("/values:batchUpdateByDataFilter", body.rstrip(b"\n"))
        (update,) = reply["responses"]
        actual = update["dataFilter"]["gridRange"]
        rows = grid["endRowIndex"] - grid["startRowIndex"]
        columns = grid["endColumnIndex"]
        if (
            any(actual.get(k, 0) != v for k, v in grid.items())
            or reply["totalUpdatedSheets"] != 1
            or reply["totalUpdatedRows"] != rows
            or reply["totalUpdatedColumns"] != columns
            or reply["totalUpdatedCells"] != rows * columns
            or update["updatedRows"] != rows
            or update["updatedColumns"] != columns
            or update["updatedCells"] != rows * columns
        ):
            raise ValueError

    show = {
        "updateSheetProperties": {
            "properties": {"sheetId": properties["sheetId"], "hidden": False},
            "fields": "hidden",
        }
    }
    reply = await post(":batchUpdate", encoded({"requests": [show]}))
    if reply["replies"] != [{}]:
        raise ValueError


async def publish(
    destination: Destination | None, folder: Path, result: dict, *, export: dict | None = None
) -> dict:
    """Call only after publication succeeds. A Sheets failure cannot undo a verified delivery."""
    if (
        destination is None
        or result.get("demo")
        or result.get("status") != "COMPLETE"
        or result.get("action") not in ("compare", "finalize")
    ):
        return {}
    reason = "OUTPUT_INVALID"
    try:
        count = result["delivered"]
        if type(count) is not int or count < 0:
            raise ValueError
        if not count:
            return {"status": "SKIPPED", "reason": "NO_ROWS"}
        run = safe_id(result["runId"])
        fingerprint = digest(run.encode())
        # A concurrent or repeated invocation cannot acquire an existing tab, even
        # if it was renamed after an ambiguous acknowledgement. Never delete it.
        sheet_id = int(fingerprint[:8], 16) % 2_147_483_647 + 1
        title = "Leads " + (run if len(run) <= 94 else fingerprint)
        with TemporaryFile(dir=folder) as spool:
            source, grids = await asyncio.to_thread(
                _prepare, folder, result, export, sheet_id, spool
            )
            props = {
                "title": title,
                "sheetId": sheet_id,
                "hidden": True,
                "gridProperties": {
                    "rowCount": count + 1,
                    "columnCount": grids[0]["endColumnIndex"],
                    "frozenRowCount": 1,
                },
            }
            reason = "AUTH_FAILED"
            token = await asyncio.to_thread(_access_token, destination)
            reason = "UNCONFIRMED"
            await _write(destination.spreadsheet_id, token, props, grids, spool)
        return {"status": "SENT", "rows": count, "tab": title, "source": source}
    except Exception as error:  # noqa: BLE001
        # Third-party responses and exceptions can contain tokens, data and links.
        if isinstance(error, _TooLarge):
            reason = "SIZE_LIMIT"
        elif isinstance(error, _Rejected) and reason == "UNCONFIRMED":
            reason = "WRITE_REJECTED"
    return {"status": "FAILED", "reason": reason}
