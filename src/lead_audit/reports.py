"""Stream eligible leads and reproduce supplier economics from distinct memberships."""

import csv
import hashlib
import io
import json
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from decimal import Decimal, localcontext
from itertools import combinations, groupby, pairwise
from operator import itemgetter
from pathlib import Path

from . import smart
from .contracts import Spec
from .eligibility import Counts, crm_matches
from .index import Index, guard_disk

_MICRO = 1_000_000


@dataclass(frozen=True)
class Report:
    summary: dict
    suppliers: list[dict]
    overlap: list[dict]


def _micros(supplier: dict) -> int | None:
    if "spendUsd" not in supplier:
        return None
    whole, _, fraction = supplier["spendUsd"].partition(".")
    return int(whole) * _MICRO + int(fraction.ljust(6, "0"))


def _ratio(
    numerator: int | None, denominator: int, reason: str | None = None
) -> tuple[str | None, str | None]:
    if reason:
        return None, reason
    if numerator is None:
        return None, "MISSING_SPEND"
    if not denominator:
        return None, "ZERO_DENOMINATOR"
    # Decimal text remains exact for all inputs. Only the displayed quotient rounds.
    with localcontext() as ctx:
        ctx.prec = max(28, len(str(numerator)) + 8)
        return format(Decimal(numerator) / denominator, "f"), None


def analyze(db: Index, spec: Spec, counts: Counts) -> Report:
    if not db.classified or not spec.suppliers:
        raise ValueError("Classify all supplier records before running the comparison")
    sql = db.conn.execute
    suppliers = sorted(spec.suppliers, key=itemgetter("id"))
    multi = len(suppliers) > 1
    raw = dict(sql("SELECT supplier,COUNT(*) FROM records GROUP BY supplier"))
    sizes = {
        supplier: (usable, eligible, exclusive)
        for supplier, usable, eligible, exclusive in sql("""
        WITH fanout AS (SELECT gid,COUNT(*) n FROM members GROUP BY gid)
        SELECT supplier,COUNT(*),SUM(disposition='delivered'),SUM(disposition='delivered' AND n=1)
        FROM members JOIN clusters USING(gid) JOIN fanout USING(gid)
        WHERE NOT conflict GROUP BY supplier""")
    }
    union, shared = sql("""SELECT COUNT(*),COALESCE(SUM(n>1),0) FROM (
        SELECT gid, COUNT(*) n FROM members JOIN clusters USING(gid)
        WHERE disposition='delivered' GROUP BY gid)""").fetchone()
    intersections = {
        (a, b): n
        for a, b, n in sql("""
        SELECT a.supplier,b.supplier,COUNT(*)
        FROM members a JOIN members b ON a.gid=b.gid AND a.supplier<b.supplier
        JOIN clusters c ON c.gid=a.gid WHERE c.disposition='delivered'
        GROUP BY a.supplier,b.supplier""")
    }
    overlap = [
        {
            "supplierA": a["id"],
            "supplierB": b["id"],
            "count": intersections.get((a["id"], b["id"]), 0),
        }
        for a, b in combinations(suppliers, 2)
    ]

    incompatible = None
    if len({s.get("period") for s in suppliers}) > 1:
        incompatible = "INCOMPATIBLE_PERIOD"
    elif len({s.get("scope") for s in suppliers}) > 1:
        incompatible = "INCOMPATIBLE_SCOPE"
    total: int | None = 0
    rows = []
    for s in suppliers:
        sid = s["id"]
        usable, eligible, exclusive = sizes.get(sid, (0, 0, 0))
        spend = _micros(s)
        total = total + spend if total is not None and spend is not None else None
        cost, reason = _ratio(spend, eligible * _MICRO, incompatible)
        item = {
            "id": sid,
            "label": s.get("label", sid),
            "period": s.get("period"),
            "scope": s.get("scope"),
            "raw": raw.get(sid, 0),
            "usable": usable,
            "eligible": eligible,
            "spendUsd": s.get("spendUsd"),
            "costPerEligibleUsd": cost,
            "costPerEligibleReason": reason,
        }
        if multi:
            cost, reason = _ratio(spend, exclusive * _MICRO, incompatible)
            loss, loss_reason = _ratio(exclusive * 100, union)
            item.update(
                shared=eligible - exclusive,
                exclusive=exclusive,
                lossPct=loss,
                lossReason=loss_reason,
                costPerExclusiveUsd=cost,
                costPerExclusiveReason=reason,
            )
        else:
            item["newFromThisSource"] = eligible
        rows.append(item)

    if (
        sum(r["raw"] for r in rows) != counts.scanned
        or counts.scanned != sum(counts.dispositions.values())
        or counts.delivered != union
        or sum(r.get("exclusive", r["eligible"]) for r in rows) + shared != union
        or sum(r["eligible"] for r in rows) != union + counts.dispositions["duplicateAcross"]
    ):
        raise ValueError("Supplier coverage failed reconciliation")
    combined, reason = _ratio(total, union * _MICRO, incompatible)
    summary = {
        "scanned": counts.scanned,
        "delivered": counts.delivered,
        "dispositions": counts.dispositions,
        "warnings": counts.warnings,
        "crm": counts.crm,
        "coverage": union,
        "shared": shared,
        "combinedSpendUsd": _ratio(total, _MICRO, incompatible)[0],
        "combinedCostPerLeadUsd": combined,
        "combinedCostReason": reason,
        "suppliers": rows,
        "overlap": overlap,
    }
    return Report(summary, rows, overlap)


def iter_leads(db: Index, spec: Spec) -> Iterator[dict]:
    """Read in delivery order and fold one ranked group at a time, even for a huge fan-in."""
    if not db.classified:
        raise ValueError("Only classified leads can be delivered")
    # Apify shows missing cells as "undefined". Pad only mapped columns, after
    # merging, so blanks never compete with values or acquire false provenance.
    blanks = dict.fromkeys(sorted(db.lead_columns), "")
    ranked = db.conn.execute("""SELECT c.lead_id,r.supplier,r.source,r.number,p.body
        FROM clusters c INDEXED BY outputs
        CROSS JOIN records r INDEXED BY ranked ON r.gid=c.gid
        CROSS JOIN payload p ON p.rid=r.rid WHERE c.disposition='delivered'
        ORDER BY c.lead_id,r.score DESC,r.supplier,r.digest,r.source,r.number""")
    for lead, group in groupby(ranked, itemgetter(0)):
        fields: dict[str, str] = {}
        custom: dict[str, list[dict]] = {}
        first_custom: dict[str, str] = {}
        custom_size = 0
        origins = {}
        conflicts = set()
        suppliers = set()
        for _, supplier, source, number, body in group:
            suppliers.add(supplier)
            origin = {"supplierId": supplier, "sourceId": source, "row": number}
            values = json.loads(body)
            original = values.pop("_custom", None)
            if original and spec.raw.get("preserveCustomFields", True):
                # Bound even a single identity repeated across millions of rows.
                # Delivery checks the exact final size including mapped fields.
                custom_size += len(original.encode()) + len(source.encode()) + 32
                if custom_size >= 4_000_000:
                    raise ValueError("A merged lead exceeds the single-record byte limit.")
                extras = json.loads(original)
                custom.setdefault(supplier, []).append(
                    {"sourceId": source, "row": number, "fields": extras}
                )
                for key, raw in extras.items():
                    # JSON equality distinguishes true, 1 and "1".
                    encoded = json.dumps(raw, sort_keys=True, ensure_ascii=False)
                    if first_custom.setdefault(key, encoded) != encoded:
                        conflicts.add("customFields." + key)
            for key, value in values.items():
                if key not in fields:
                    fields[key] = value
                    origins[key] = origin
                elif value.strip().casefold() != fields[key].strip().casefold():
                    conflicts.add(key)
        ids = sorted(suppliers)
        yield {
            **blanks,
            **fields,
            "leadId": lead,
            "entity": spec.entity,
            "batchId": spec.batch_id,
            "supplierIds": ids,
            "exclusiveTo": ids[0] if len(ids) == 1 else None,
            "fieldSources": origins,
            "conflicts": sorted(conflicts),
            **({"customFields": custom} if custom else {}),
        }


def _safe(value: object) -> object:
    if isinstance(value, str) and (
        value.startswith(("\t", "\r", "\n"))
        or value.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠"))
    ):
        return "'" + value
    return value


def _csv(
    folder: Path,
    stem: str,
    header: tuple[str, ...],
    rows: Iterable[Iterable[object]],
    *,
    split: bool = False,
) -> Iterator[dict]:
    """Each standalone UTF-8 part has a header, a row count and a digest."""
    part = 1
    buf = io.StringIO(newline="")
    writer = csv.writer(buf)

    def line(values: Iterable[object]) -> bytes:
        buf.seek(0)
        buf.truncate()
        writer.writerow(map(_safe, values))
        return buf.getvalue().encode()

    heading = line(header)
    data = bytearray(heading)
    count = 0
    boundaries = [0]

    def write() -> dict:
        guard_disk(folder)
        name = f"{stem}-{part:05d}.csv" if split else f"{stem}.csv"
        # A report part can span many writes, each bounded to 1,000 data rows.
        with (folder / name).open("wb") as out, memoryview(data) as view:
            for start, end in pairwise([*boundaries, len(data)]):
                out.write(view[start:end])
        return {
            "name": name,
            "rows": count,
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }

    for values in rows:
        row = line(values)
        if len(row) + len(heading) >= 4_000_000:
            raise ValueError("CSV row exceeds the safe output size")
        if count >= 50_000 or len(data) + len(row) >= 4_000_000:
            if not split:
                raise ValueError("Report exceeds the safe output size. Shorten supplier labels.")
            yield write()
            part += 1
            count = 0
            data = bytearray(heading)
            boundaries = [0]
        if count and count % 1000 == 0:
            boundaries.append(len(data))
        data.extend(row)
        count += 1
    yield write()


def export(report: Report, db: Index, folder: Path) -> list[dict]:
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    supplier_header = tuple(report.suppliers[0])
    files = list(_csv(folder, "SUPPLIERS", supplier_header, (r.values() for r in report.suppliers)))
    files.extend(
        _csv(
            folder,
            "OVERLAP",
            ("supplierA", "supplierB", "count"),
            (r.values() for r in report.overlap),
        )
    )
    audit = db.conn.execute("""SELECT r.supplier,r.source,r.number,r.disposition,r.reason,
        CASE WHEN c.disposition='delivered' THEN c.lead_id END,r.smart
        FROM records r LEFT JOIN clusters c ON c.gid=r.gid ORDER BY r.source,r.number""")
    files.extend(
        _csv(
            folder,
            "AUDIT",
            ("supplierId", "sourceId", "row", "disposition", "reason", "leadId", "smartEvidence"),
            audit,
            split=True,
        )
    )
    files.extend(
        _csv(
            folder,
            "CRM_MATCHES",
            ("supplierId", "sourceId", "row", "crmSourceId", "crmRow", "matchedBy"),
            crm_matches(db),
            split=True,
        )
    )
    if db.smart != "off":
        files.extend(
            _csv(
                folder,
                "SMART_MATCHES",
                ("sourceId", "row", "candidateSourceId", "candidateRow", "evidence"),
                smart.pairs(db.conn),
                split=True,
            )
        )
    if len(report.suppliers) > 1:
        lost = db.conn.execute("""SELECT m.supplier,c.lead_id
            FROM clusters c JOIN members m USING(gid) WHERE c.disposition='delivered'
            AND NOT EXISTS(SELECT 1 FROM members x WHERE x.gid=m.gid AND x.supplier<>m.supplier)
            ORDER BY m.supplier,c.lead_id""")
        files.extend(_csv(folder, "LOST", ("supplierId", "leadId"), lost, split=True))
    return files
