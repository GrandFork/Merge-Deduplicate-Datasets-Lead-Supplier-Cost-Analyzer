"""Exact field names only. Synthetic fixtures exercise these candidate presets."""

import re

from .contracts import FIELDS, PRESETS

# Keep the path separator significant: company.email is not a person's email.
_ALIASES = {
    "email": ("email", "workemail", "businessemail", "emailaddress", "professionalemail"),
    "linkedin": ("linkedin", "linkedinurl", "linkedinprofile", "linkedinprofileurl"),
    "name": ("name", "fullname", "contactname"),
    "phone": ("phone", "phonenumber", "mobilephone", "directphone"),
    "customId": ("customid", "externalid", "crmid"),
    "domain": (
        "domain",
        "companydomain",
        "company.domain",
        "website",
        "companywebsite",
        "company.website",
    ),
    "company": ("company", "companyname", "company.name"),
    "placeId": ("placeid", "googleplaceid"),
    "title": ("title", "jobtitle"),
    "companyPhone": ("companyphone", "company.phone"),
}
_CANDIDATES = {
    "code-crafter": {
        "linkedin": "linkedin",
        "name": "fullname",
        "domain": "companydomain",
        "companyPhone": "companyphone",
    },
    "compass": {
        "placeId": "placeid",
        "domain": "website",
        "company": "title",
        "companyPhone": "phone",
    },
    "harvestapi": {"linkedin": "linkedinurl", "name": "fullname"},
}


def _normalized(name: str) -> str:
    return re.sub(r"[\s_-]+", "", name.casefold())


def detect(
    headers: list[str],
    overrides: dict[str, str],
    preset: str | None,
    *,
    infer_custom_id: bool = True,
) -> dict[str, str]:
    """Return canonical field -> original column. Never infer an email preference."""
    if preset is not None and preset not in PRESETS:
        raise ValueError("Unsupported preset. Use generic mapping or a listed preset.")
    columns = {_normalized(header): header for header in headers}
    if len(columns) != len(headers) or "" in columns:
        raise ValueError("Remove blank or duplicate headers before uploading.")

    mapping = dict(overrides)
    if not mapping.keys() <= FIELDS or not set(mapping.values()) <= set(headers):
        raise ValueError("Map supported fields to existing column names.")
    used = set(mapping.values())
    if len(used) != len(mapping):
        raise ValueError("Choose separate columns for each mapped field.")

    choices = dict(_CANDIDATES.get(preset or "generic", {}))
    if preset == "harvestapi" and "linkedinurl" not in columns:
        choices["linkedin"] = "publicidentifier"
    # An ordinary CRM status does not have the provider-specific meaning of "found".
    if {"workemail", "linkedinurl", "companydomain"} <= columns.keys():
        choices["status"] = "status"
    for field, alias in choices.items():
        if field not in mapping and alias in columns and columns[alias] not in used:
            mapping[field] = columns[alias]
            used.add(columns[alias])

    for field, aliases in _ALIASES.items():
        if field in mapping or (field == "customId" and not infer_custom_id):
            continue
        candidates = [columns[a] for a in aliases if a in columns and columns[a] not in used]
        if len(candidates) > 1:
            raise ValueError(f"Ambiguous {field} columns. Set an explicit mapping.")
        if candidates:
            mapping[field] = candidates[0]
            used.add(candidates[0])
    return mapping
