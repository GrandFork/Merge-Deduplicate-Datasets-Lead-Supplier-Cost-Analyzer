"""Read Google Sheets through the Apify MCP proxy for this run only."""

import json
import os
import re
from contextlib import suppress
from dataclasses import dataclass
from http import HTTPStatus
from http.client import HTTPConnection, HTTPException, HTTPResponse, HTTPSConnection
from ipaddress import IPv4Address
from typing import Literal

MAX_BYTES = 16_000_000
_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
INVALID = "Clear both Advanced Google fields when using a saved connection."
PICKER = "Reselect the Google Sheets connection from the Apify picker."
UNAVAILABLE = "Apify did not provide a usable Google connector route."
NO_TOKEN = "The Apify run token is unavailable for the Google connector."
UNSUPPORTED = "The Google connector route format is unsupported."
WORKER_ROUTE = "Apify supplied an unsupported internal Google connector route."
MISSING = "Add a Google Sheets link or clear Connect Google Account."
DENIED = "Check Connect Google Account, Google Sheets access, tab and range."
FILE_HELP = (
    "Google couldn't open this file. For Excel, save a Google Sheets copy. "
    "Check that the connected account can open the link."
)

# The route is supplied by Apify. Never accept an endpoint or bearer from Actor input.
_BASE = re.compile(
    r"https://((?:[a-z0-9-]+\.)+apify\.(?:com|net))(?::443)?((?:/[A-Za-z0-9_-]+)*)/?"
)
_WORKER = re.compile(r"http://(10(?:\.[0-9]{1,3}){3}):8012/?")
_STAGES = {1: "initialization", None: "handshake", 2: "metadata", 3: "values"}
_REASONS = (
    "connection failed",
    "invalid reply",
    "request rejected",
    "tool rejected the request",
    "unsupported protocol",
    "unsupported document",
    "interactive approval required",
    "tool unavailable",
    "invalid range",
    "permission denied",
    "document not found",
    "invalid arguments",
    "method unavailable",
    "precondition failed",
    "insufficient access scope",
    "authentication required",
    "quota exceeded",
    "file not found or unavailable",
    "file unavailable",
    "account unavailable",
    "agent client required",
    "administrator policy",
    "upstream 503",
    "temporary unavailability",
    "service unavailable",
    "connector unavailable",
    "RPC unavailable",
    "read unavailable",
    "invalid upstream reply",
    "upstream timeout",
    "upstream 400",
    "upstream 500",
    "upstream 403",
    "upstream 401",
    "upstream 404",
    "upstream connection failed",
    "connector policy denied",
    "RPC rejected",
    "RPC internal error",
    "tool error",
    "API disabled",
    "invalid tab",
    "invalid data",
    "empty range",
    *(f"HTTP {code.value}" for code in HTTPStatus),
)
MESSAGES = frozenset(
    f"Google connector {stage} failed ({reason})."
    for stage in _STAGES.values()
    for reason in _REASONS
) | {PICKER, INVALID, MISSING, UNAVAILABLE, UNSUPPORTED, WORKER_ROUTE, NO_TOKEN, DENIED, FILE_HELP}


def hosted_base() -> str:
    """Prefer the current platform setting. Never replace a rejected route with another."""
    for key in ("ACTOR_MCP_CONNECTOR_BASE_URL", "ACTOR_MCP_PROXY_URL", "APIFY_MCP_PROXY_URL"):
        if key in os.environ:
            return os.environ[key]
    return ""


class ConnectorError(ValueError):
    """Only static stage and reason labels may reach the status line or receipt."""

    def __init__(self, number: int | None, reason: str) -> None:
        if reason not in _REASONS:
            reason = "request rejected"
        self.reason = reason
        super().__init__(f"Google connector {_STAGES[number]} failed ({reason}).")


def _rejection(payload: object) -> str:
    # Never echo remote text. It may contain a sheet link or account information.
    detail = str(payload)[:4096].lower()
    for fragment, reason in (
        ("agentic", "agent client required"),
        ("adminpolicyblock", "administrator policy"),
        ("administrator has blocked", "administrator policy"),
        ("missingrequiredclientcapability", "interactive approval required"),
        ("input_required", "interactive approval required"),
        ("elicitation", "interactive approval required"),
        ("unknown tool", "tool unavailable"),
        ("tool not found", "tool unavailable"),
        ("unable to parse range", "invalid range"),
        ("not supported for this document", "unsupported document"),
        ("unsupported file", "unsupported document"),
        ("unsupported document", "unsupported document"),
        ("failed_precondition", "precondition failed"),
        ("failed precondition", "precondition failed"),
        ("insufficient authentication scopes", "insufficient access scope"),
        ("access_token_scope_insufficient", "insufficient access scope"),
        ("unauthenticated", "authentication required"),
        ("invalid_grant", "authentication required"),
        ("invalid_token", "authentication required"),
        ("not authorized", "authentication required"),
        ("service_disabled", "API disabled"),
        ("has not been used in project", "API disabled"),
        ("tool is not allowed", "connector policy denied"),
        ("not permitted", "connector policy denied"),
        ("permission denied", "permission denied"),
        ("permission_denied", "permission denied"),
        ("does not have permission", "permission denied"),
        ("resource_exhausted", "quota exceeded"),
        ("quota exceeded", "quota exceeded"),
        ("not found or unavailable", "file not found or unavailable"),
        ("not_found", "document not found"),
        ("requested entity was not found", "document not found"),
        ("file not found", "document not found"),
        ("invalid_argument", "invalid arguments"),
        ("invalid argument", "invalid arguments"),
        ("invalid params", "invalid arguments"),
        ("invalid input", "invalid arguments"),
        ("invalid value", "invalid arguments"),
    ):
        if fragment in detail:
            return reason
    if "unavailable" in detail:
        # Unavailability of one file is not evidence of a service outage.
        if re.search(r"\b503\b", detail):
            return "upstream 503"
        for fragments, reason in (
            (
                ("your account", "this account", "consumer", "this user", "your domain"),
                "account unavailable",
            ),
            (("document", "spreadsheet", "file", "resource", "not found"), "file unavailable"),
            (("temporar", "try again later", "retry later"), "temporary unavailability"),
            (("connector", "mcp server", "proxy"), "connector unavailable"),
            (("tool",), "tool unavailable"),
            (("service", "server", "backend"), "service unavailable"),
        ):
            if any(fragment in detail for fragment in fragments):
                return reason
        return (
            "RPC unavailable"
            if isinstance(payload, dict) and "code" in payload
            else "read unavailable"
        )
    if isinstance(payload, dict):
        if "code" in payload and type(payload["code"]) is int:
            return {
                -32601: "method unavailable",
                -32602: "invalid arguments",
                -32603: "RPC internal error",
                400: "invalid arguments",
                401: "authentication required",
                403: "permission denied",
                404: "document not found",
                429: "quota exceeded",
            }.get(payload["code"], "RPC rejected")
        if "isError" in payload:
            return "tool error"
    return "tool rejected the request"


def _gateway_reason(response: HTTPResponse) -> str:
    """Read only a bounded error prefix and expose no third-party message text."""
    try:
        detail = response.read(4096).decode("utf-8", errors="ignore").lower()
    except (HTTPException, OSError):
        return "HTTP 502"
    for phrases, reason in (
        (("token refresh failed", "failed to refresh", "invalid_grant"), "authentication required"),
        (("rate limit", "too many requests", "quota exceeded", "http 429"), "quota exceeded"),
        (("timed out", "timeout", "deadline exceeded"), "upstream timeout"),
        (
            (
                "invalid upstream response",
                "invalid json",
                "failed to parse",
                "schema validation",
                "malformed response",
            ),
            "invalid upstream reply",
        ),
        (
            ("connection refused", "connection reset", "failed to connect", "fetch failed"),
            "upstream connection failed",
        ),
        (("protocol version",), "unsupported protocol"),
        (("elicitation", "missingrequiredclientcapability"), "interactive approval required"),
    ):
        if any(p in detail for p in phrases):
            return reason
    code = re.search(r"\b(?:http|status|code)[\s\"':=]+(400|401|403|404|429|500|503)\b", detail)
    if code:
        return "quota exceeded" if code[1] == "429" else f"upstream {code[1]}"
    return "HTTP 502"


@dataclass(frozen=True, slots=True, repr=False)
class Proxy:
    host: str
    path: str
    token: str
    worker: bool = False

    def connect(self, timeout: int) -> HTTPConnection:
        if self.worker:
            return HTTPConnection(self.host, 8012, timeout=timeout)
        return HTTPSConnection(self.host, timeout=timeout)


def bind(connector: object, base: str, token: str | None, *, hosted: bool = False) -> Proxy:
    # Apify Console can supply a workspace-local ~name instead of an opaque ID.
    # Preserve the tilde for the proxy. Never allow a second path segment.
    if (
        not isinstance(connector, str)
        or len(connector) > 128
        or not re.fullmatch(r"~?[a-zA-Z0-9_-]+", connector)
    ):
        raise ValueError(PICKER)
    if not isinstance(token, str) or not re.fullmatch(r"[!-~]+", token):
        raise ValueError(NO_TOKEN)
    if not base:
        raise ValueError(UNAVAILABLE)
    match = _BASE.fullmatch(base)
    if match:
        return Proxy(match[1], f"{match[2]}/{connector}", token)
    # Apify also places the MCP proxy on the current worker. Only the verified
    # hosted entry point can opt in, using the exact platform-injected address.
    if hosted and base == hosted_base() and base.startswith("http://"):
        worker = _WORKER.fullmatch(base)
        if worker:
            with suppress(ValueError):
                host = str(IPv4Address(worker[1]))
                return Proxy(host, f"/{connector}", token, worker=True)
        raise ValueError(WORKER_ROUTE)
    raise ValueError(UNSUPPORTED)


def _message(response: HTTPResponse) -> dict:
    """Bound the complete JSON response or SSE stream including notifications."""
    mime = response.getheader("Content-Type", "").partition(";")[0].strip().lower()
    if mime == "application/json":
        size = response.getheader("Content-Length")
        body = response.read(MAX_BYTES + 1)
        if len(body) > MAX_BYTES or (size is not None and int(size) != len(body)):
            raise ValueError(DENIED)
        return json.loads(body.decode("utf-8-sig"))
    if mime != "text/event-stream":
        raise ValueError(DENIED)
    remaining = MAX_BYTES
    parts = bytearray()
    while remaining:
        line = response.readline(remaining + 1)
        if not line or len(line) > remaining:
            break
        remaining -= len(line)
        line = line.rstrip(b"\r\n")
        if line.startswith(b"data:"):
            parts.extend(line[5:].removeprefix(b" ") + b"\n")
        if not line and parts:
            data = parts.strip()
            parts.clear()
            if not data:
                continue
            obj = json.loads(data.decode("utf-8"))
            if "id" in obj or not obj.get("method", "").startswith("notifications/"):
                return obj
    raise ValueError(DENIED)


class Session:
    """One Streamable HTTP session per sheet. No redirects, retries or interactive grants."""

    def __init__(self, proxy: Proxy) -> None:
        self.proxy = proxy
        self.headers = {
            "Authorization": f"Bearer {proxy.token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Accept-Encoding": "identity",
        }

    def _post(self, method: str, number: int | None = None, **params: object) -> dict:
        request: dict = {"jsonrpc": "2.0", "method": method}
        if number is not None:
            request.update(id=number, params=params)
        client = self.proxy.connect(timeout=20)
        try:
            client.request(
                "POST", self.proxy.path, body=json.dumps(request).encode(), headers=self.headers
            )
            response = client.getresponse()
            # A notification has no JSON-RPC reply. Some proxies return No Content
            # instead of Accepted. All requests with an id still require a result.
            if number is None and response.status in (202, 204):
                return {}
            if response.status == 502:
                raise ConnectorError(number, _gateway_reason(response))
            if response.status != 200 or number is None:
                raise ConnectorError(number, f"HTTP {response.status}")
            msg = _message(response)
            if isinstance(msg, dict) and "error" in msg:
                raise ConnectorError(number, _rejection(msg["error"]))
            if (
                not isinstance(msg, dict)
                or msg.get("jsonrpc") != "2.0"
                or type(msg.get("id")) is not int
                or msg["id"] != number
                or "method" in msg
                or not isinstance(msg.get("result"), dict)
            ):
                raise ValueError(DENIED)
            if method == "initialize":
                session = response.getheader("Mcp-Session-Id")
                if session is not None:
                    if not re.fullmatch(r"[!-~]{1,1024}", session):
                        raise ValueError(DENIED)
                    self.headers["MCP-Session-Id"] = session
            return msg["result"]
        except ConnectorError:
            raise
        except (OSError, HTTPException):
            raise ConnectorError(number, "connection failed") from None
        except (ValueError, AttributeError, TypeError, LookupError):
            raise ConnectorError(number, "invalid reply") from None
        finally:
            client.close()

    def start(self) -> None:
        # Apify terminates the client connection. Negotiate the proxy's
        # protocol and preserve its session ID even for stateless upstreams.
        result = self._post(
            "initialize",
            1,
            protocolVersion=_VERSIONS[0],
            capabilities={},
            clientInfo={"name": "lead-supplier-cost-analyzer", "version": "0.3"},
        )
        if result.get("protocolVersion") not in _VERSIONS:
            raise ConnectorError(1, "unsupported protocol")
        self.headers["MCP-Protocol-Version"] = result["protocolVersion"]
        self._post("notifications/initialized")

    def read(self, name: Literal["get_spreadsheet", "get_values"], **arguments: object) -> dict:
        number = 2 if name == "get_spreadsheet" else 3
        result = self._post("tools/call", number, name=name, arguments=arguments)
        if result.get("resultType") == "input_required":
            raise ConnectorError(number, "interactive approval required")
        if result.get("isError", False) is not False:
            raise ConnectorError(number, _rejection(result))
        data = result.get("structuredContent")
        if data is None:
            (block,) = result["content"]
            if block.get("type") != "text":
                raise ValueError(DENIED)
            data = json.loads(block["text"])
        if not isinstance(data, dict):
            raise TypeError(DENIED)
        return data

    def close(self) -> None:
        if "MCP-Session-Id" not in self.headers:
            return
        # DELETE ends only the ephemeral MCP session. Stateless servers can reject it.
        with suppress(OSError, HTTPException, ValueError):
            client = self.proxy.connect(timeout=5)
            try:
                client.request("DELETE", self.proxy.path, headers=self.headers)
                client.getresponse()
            finally:
                client.close()
