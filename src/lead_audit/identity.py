"""Conservative, type-scoped exact identifiers. Only mapped fields participate."""

import ipaddress
import re
from urllib.parse import unquote, urlsplit

from .contracts import Row

# Match whole folded values only. Punctuation is ignored for rejection,
# never for identity: an accepted email keeps its dots and plus tags.
_PLACEHOLDERS = frozenset(
    {
        "",
        "0",
        "false",
        "missing",
        "na",
        "nil",
        "noemail",
        "nolinkedin",
        "none",
        "notapplicable",
        "notavailable",
        "notfound",
        "notprovided",
        "null",
        "unavailable",
        "undefined",
        "unknown",
    }
)
_ROLE = _PLACEHOLDERS | {
    "abuse",
    "accounts",
    "admin",
    "administrator",
    "billing",
    "bookings",
    "careers",
    "contact",
    "contactus",
    "customerservice",
    "customersupport",
    "donotreply",
    "enquiries",
    "enquiry",
    "feedback",
    "general",
    "hello",
    "help",
    "helpdesk",
    "hr",
    "info",
    "information",
    "inquiries",
    "inquiry",
    "jobs",
    "marketing",
    "noreply",
    "office",
    "orders",
    "postmaster",
    "press",
    "reception",
    "recruitment",
    "reservations",
    "sales",
    "service",
    "support",
    "team",
    "webmaster",
}
_SHARED = frozenset(
    [
        "aol.com",
        "appleid.com",
        "blogspot.com",
        "facebook.com",
        "fastmail.com",
        "github.com",
        "github.io",
        "gmail.com",
        "google.com",
        "googlemail.com",
        "hotmail.com",
        "icloud.com",
        "instagram.com",
        "linktr.ee",
        "linkedin.com",
        "live.com",
        "mail.com",
        "me.com",
        "msn.com",
        "outlook.com",
        "proton.me",
        "protonmail.com",
        "squarespace.com",
        "tiktok.com",
        "tumblr.com",
        "twitter.com",
        "weebly.com",
        "wixsite.com",
        "wordpress.com",
        "x.com",
        "yahoo.com",
        "youtu.be",
        "youtube.com",
    ]
)
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_MAILBOX = re.compile(r"[\w!#$%&'*+/=?^_`{|}~.-]{1,64}")
_SLUG = re.compile(r"[\w-]{1,150}")
_PLACE = re.compile(r"[A-Za-z0-9_-]{1,512}")


def _host(value: str) -> str:
    try:
        host = value.lower().rstrip(".").encode("idna").decode("ascii")
    except UnicodeError:
        return ""
    labels = host.split(".")
    if len(host) > 253 or len(labels) < 2 or labels[-1].isnumeric():
        return ""
    if any(not _LABEL.fullmatch(label) for label in labels):
        return ""
    return host


def _fold(value: str) -> str:
    return value.casefold().replace(".", "").replace("-", "").replace("_", "")


def email(value: str) -> str:
    local, _, domain = value.strip().casefold().partition("@")
    if (
        not _MAILBOX.fullmatch(local)
        or local.startswith(".")
        or local.endswith(".")
        or ".." in local
        or _fold(local.partition("+")[0]) in _ROLE
        or ("/" in local and placeholder(local.partition("+")[0]))
        or domain.endswith(".")
    ):
        return ""
    host = _host(domain)
    return f"{local}@{host}" if host else ""


def _url(value: str) -> tuple[str, str]:
    if any(c in value for c in "\n\r\t\\"):
        return "", ""
    try:
        parsed = urlsplit(value if "://" in value else "https://" + value.removeprefix("//"))
        if parsed.scheme not in {"http", "https"} or parsed.username is not None or parsed.port:
            return "", ""
        return _host(parsed.hostname or ""), parsed.path
    except ValueError:
        return "", ""


def linkedin(value: str) -> str:
    value = value.strip()
    slug = value
    if not _SLUG.fullmatch(value):
        host, path = _url(value)
        if not re.fullmatch(r"(?:(?:www|[a-z]{2})\.)?linkedin\.com", host):
            return ""
        match = re.fullmatch(r"/in/([^/]+)/?", path)
        if not match:
            return ""
        slug = unquote(match[1])
        if not _SLUG.fullmatch(slug):
            return ""
    return "" if _fold(slug) in _PLACEHOLDERS else slug.casefold()


def domain(value: str) -> str:
    """Reject common shared services, including hosted subdomains and Maps URLs."""
    host, _ = _url(value.strip())
    host = host.removeprefix("www.")
    if not host or "." not in host:
        return ""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return ""
    labels = host.split(".")
    if any(".".join(labels[i:]) in _SHARED for i in range(len(labels) - 1)):
        return ""
    if re.search(r"(?:^|\.)google\.(?:(?:co|com)\.)?[a-z]{2,3}$", host) or host in {
        "goo.gl",
        "maps.app.goo.gl",
        "maps.apple.com",
    }:
        return ""
    return host


def diagnostic(row: Row) -> bool:
    return "status" in row.values and row.values["status"].strip().casefold() != "found"


def phone(value: str) -> str:
    """Strip presentation punctuation only. Never guess a country code or an extension."""
    value = value.strip()
    if not re.fullmatch(r"\+?[0-9 ().-]{7,40}", value):
        return ""
    digits = re.sub(r"[^0-9]", "", value)
    return digits if 7 <= len(digits) <= 15 and len(set(digits)) > 1 else ""


def placeholder(value: str) -> bool:
    return _fold(value).replace("/", "").replace(" ", "") in _PLACEHOLDERS


def custom_id(value: str) -> str:
    """Opaque IDs keep case, leading zeros and internal punctuation."""
    value = value.strip()
    if not 1 <= len(value) <= 512 or not value.isprintable():
        return ""
    if placeholder(value):
        return ""
    return value if any(c.isalnum() for c in value) else ""


DEFAULT_KEYS = ("email", "linkedin")
_CONTACT = {"email": email, "linkedin": linkedin, "phone": phone, "customId": custom_id}


def match_fields(entity: str, config: dict | None = None) -> tuple[str, ...]:
    if entity == "contact":
        fields = tuple((config or {}).get("matchBy", DEFAULT_KEYS))
        if not fields or len(fields) != len(set(fields)) or any(k not in _CONTACT for k in fields):
            raise ValueError("Choose distinct contact keys in matchBy.")
        return fields
    if entity == "company":
        return ("domain",)
    if entity == "location":
        return ("placeId",)
    raise ValueError("Unsupported comparison entity")


def keys(row: Row, entity: str, config: dict | None = None) -> tuple[str, ...]:
    if diagnostic(row) or row.values.get("_filtered"):
        return ()
    fields = row.values
    if entity == "contact":
        return tuple(
            f"{kind}:{normalized}"
            for kind in match_fields(entity, config)
            if fields.get(kind)
            and (normalized := _CONTACT[kind](fields[kind]))
            and (kind != "phone" or normalized != phone(fields.get("companyPhone", "")))
        )
    if entity == "company":
        host = domain(fields.get("domain", ""))
        return ("domain:" + host,) if host else ()
    if entity == "location":
        place = fields.get("placeId", "").strip()
        return (
            ("placeId:" + place,)
            if _PLACE.fullmatch(place) and _fold(place) not in _PLACEHOLDERS
            else ()
        )
    raise ValueError("Unsupported comparison entity")
