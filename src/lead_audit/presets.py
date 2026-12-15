"""Exact field names only. Synthetic fixtures exercise these candidate presets."""

import re
from difflib import get_close_matches

from .contracts import FIELDS, PRESETS, ColumnMappingError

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


def _displayable(name: str) -> bool:
    """Only show short, plain header labels in the run status. Never quote arbitrary input."""
    return bool(
        re.fullmatch(r"[A-Za-z][A-Za-z _-]{0,31}", name)
        and not re.match(r"sk-|gh[pousr]_", name, re.IGNORECASE)
        and not re.search(
            r"apifyapi|token|secret|password|apikey|authorization|credential",
            _normalized(name),
        )
    )


def _missing(path: str, expected: str, headers: list[str], used: set[str]) -> ColumnMappingError:
    fix = "Copy the exact header into the mapping or rename the source column to match."
    problem = f"does not match a column. {fix}"
    if not _displayable(expected):
        return ColumnMappingError(path, problem)

    # Only suggest an unassigned, unambiguous label. Never change the actual mapping.
    options = {_normalized(h): h for h in headers if h not in used and _displayable(h)}
    key = _normalized(expected)
    matches = [key] if key in options else get_close_matches(key, options, n=2, cutoff=0.8)
    if len(matches) == 1:
        candidate = options[matches[0]]
        fix = f'If you meant "{candidate}", map to it or rename it to "{expected}".'
    return ColumnMappingError(path, problem, f'cannot find column "{expected}". {fix}')


def detect(
    headers: list[str],
    overrides: dict[str, str],
    preset: str | None,
    *,
    infer_custom_id: bool = True,
    source_path: str = "",
    provider_results: bool = False,
) -> dict[str, str]:
    """Return canonical field -> original column. Never infer an email preference."""
    if preset is not None and preset not in PRESETS:
        raise ValueError("Unsupported preset. Use generic mapping or a listed preset.")
    columns = {_normalized(header): header for header in headers}
    if len(columns) != len(headers) or "" in columns:
        raise ValueError("Remove blank or duplicate headers before uploading.")

    mapping = dict(overrides)
    if not mapping.keys() <= FIELDS:
        raise ValueError("Map supported fields to existing column names.")
    path = f"{source_path}.mapping" if source_path else "mapping"
    available = set(headers)
    assigned: dict[str, str] = {}
    for target, header in mapping.items():
        if header not in available:
            raise _missing(f"{path}.{target}", header, headers, set(mapping.values()))
        if header in assigned:
            raise ColumnMappingError(
                f"{path}.{target}",
                f"uses the same column as {path}.{assigned[header]}. Choose separate headers.",
            )
        assigned[header] = target
    used = set(assigned)

    choices = dict(_CANDIDATES.get(preset or "generic", {}))
    if preset == "harvestapi" and "linkedinurl" not in columns:
        choices["linkedin"] = "publicidentifier"
    # An ordinary CRM status does not have the provider-specific meaning of "found".
    signature = {"workemail", "linkedinurl", "companydomain"}
    if preset is None and signature <= columns.keys() and provider_results:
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
            raise ColumnMappingError(
                f"Ambiguous {field} columns.",
                f"Set {path}.{field} to the exact header you want."
                + (
                    " For quick input, move the list and its mapping together into Suppliers."
                    if source_path.startswith("suppliers[")
                    else ""
                ),
            )
        if candidates:
            mapping[field] = candidates[0]
            used.add(candidates[0])
    return mapping
