"""Best-effort notifications for verified, explicitly requested publications."""

import asyncio
import hmac
import ipaddress
import os
import re
import socket
import ssl
from contextlib import suppress
from urllib.parse import SplitResult, urlsplit

from .delivery import digest, encoded, safe_id

_TIMEOUT = 5.0
_EVENT = "lead-audit.completed"
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def _public(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip.is_site_local:
        return False
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def _host_allowed(host: str) -> bool:
    if "%" in host:
        return False
    try:
        return _public(host)
    except ValueError:
        # Avoid short names, local suffixes and legacy numeric forms such as 127.1.
        return (
            len(host) <= 253
            and "." in host
            and not host.endswith((".localhost", ".local", ".internal"))
            and not re.fullmatch(r"(?:0x[\da-f]+|\d+)(?:\.(?:0x[\da-f]+|\d+))*", host)
            and all(_LABEL.fullmatch(part) for part in host.split("."))
        )


def _endpoint() -> SplitResult:
    value = os.environ.get("LEAD_AUDIT_WEBHOOK_URL", "")
    try:
        url = urlsplit(value)
        if (
            url.scheme == "https"
            and re.fullmatch(r"[!-~]+", value)
            and "#" not in value
            and "\\" not in value
            and url.username is None
            and url.hostname
            and _host_allowed(url.hostname)
            and not url.netloc.endswith(":")
            and url.port != 0
        ):
            return url
    except ValueError:
        pass  # Do not expose the URL or its components in validation errors.
    raise ValueError("Configure LEAD_AUDIT_WEBHOOK_URL with a public HTTPS endpoint.")


def validate_webhook(raw: dict) -> None:
    """Validate configuration locally. Resolve and pin the address only when sending."""
    enabled = raw.get("webhook", False)
    if not isinstance(enabled, bool):
        raise ValueError("Use true or false for webhook.")  # noqa: TRY004
    if enabled and not raw.get("demo"):
        _endpoint()


def _message(result: dict, event_id: str) -> bytes:
    # Only the verified output owns these IDs. Never copy input resource IDs,
    # supplier labels, batch names, file names, diagnostics or arbitrary dictionaries.
    data: dict = {"event": _EVENT, "id": event_id, "runId": safe_id(result["runId"])}
    for key in ("datasetId", "keyValueStoreId"):
        if key in result:
            data[key] = safe_id(result[key])
    for key in ("scanned", "delivered"):
        value = result[key]
        if type(value) is not int or value < 0:
            raise ValueError("Invalid count.")
        data[key] = value
    for key in ("combinedSpendUsd", "combinedCostPerLeadUsd"):
        value = result.get(key)
        if value is not None and not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
            raise ValueError("Invalid cost.")
        data[key] = value
    return encoded({**data, "action": result["action"], "status": "COMPLETE"})


async def _post(url: SplitResult, event_id: str, body: bytes) -> bool:
    host, port = url.hostname, url.port or 443
    addresses = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    ips = [str(info[4][0]) for info in addresses]
    if not ips or not all(_public(ip) for ip in ips):
        return False
    # Connect to the checked IP, retaining the configured hostname for SNI,
    # certificate verification and Host. No environment proxy or redirect handling.
    reader, writer = await asyncio.open_connection(
        ips[0],
        port,
        ssl=ssl.create_default_context(),
        server_hostname=host,
        limit=16_384,
        ssl_shutdown_timeout=1,
    )
    try:
        target = (url.path or "/") + ("?" + url.query if url.query else "")
        headers = [
            f"POST {target} HTTP/1.1",
            f"Host: {url.netloc}",
            "Content-Type: application/json",
            f"Content-Length: {len(body)}",
            "Connection: close",
            f"Idempotency-Key: {event_id}",
        ]
        secret = os.environ.get("LEAD_AUDIT_WEBHOOK_SECRET")
        if secret:
            signature = hmac.digest(secret.encode(), body, "sha256").hex()
            headers.append(f"X-Lead-Audit-Signature: sha256={signature}")
        writer.write(("\r\n".join(headers) + "\r\n\r\n").encode("ascii") + body)
        await writer.drain()
        response = await reader.readuntil(b"\r\n\r\n")
        return bool(re.match(rb"HTTP/1\.[01] 2[0-9]{2}(?: |\r\n)", response))
    finally:
        writer.close()
        with suppress(OSError):
            await writer.wait_closed()


async def notify(raw: dict, result: dict) -> dict:
    """Call only after publication succeeds. Never retry an ambiguous acknowledgment."""
    if (
        raw.get("webhook") is not True
        or raw.get("action", "compare") not in ("compare", "finalize")
        or raw.get("demo")
        or result.get("demo")
        or result.get("status") != "COMPLETE"
        or result.get("action") not in ("compare", "finalize")
    ):
        return {}
    event_id = digest(encoded([_EVENT, result.get("runId")]))
    try:
        async with asyncio.timeout(_TIMEOUT):
            sent = await _post(_endpoint(), event_id, _message(result, event_id))
    except Exception:  # noqa: BLE001
        # A remote error can contain secrets. Never log it or demote the delivery.
        sent = False
    return {"status": "SENT" if sent else "FAILED", "id": event_id}
