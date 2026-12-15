"""A portable, offline illustration limited to the included synthetic acceptance case."""

import json
from decimal import Decimal
from html import escape
from pathlib import Path


def render(folder: Path) -> str:
    from lead_audit.delivery import verify_manifest

    summary = json.loads((folder / "SUMMARY.json").read_bytes())
    verify_manifest(folder, summary["manifest"])
    leads = [json.loads(line) for line in (folder / "dataset.jsonl").read_bytes().splitlines()]
    membership = {lead["name"]: lead["supplierIds"] for lead in leads}
    a, b = summary["suppliers"]
    if (
        summary.get("status") != "COMPLETE"
        or summary["batchId"] != "comparison"
        or summary["scanned"] != 10
        or summary["delivered"] != 4
        or summary["shared"] != 1
        or membership != {"Ada": ["A"], "Ben": ["A", "B"], "Cal": ["A"], "Dana": ["B"]}
        or [a["id"], b["id"]] != ["A", "B"]
        or [a["spendUsd"], b["spendUsd"]] != ["10", "12"]
    ):
        raise ValueError("This illustration is for the synthetic demo only.")

    table = ""
    mobile: dict[str, list[str]] = {}
    for i, item in enumerate((a, b)):
        td = f'<th scope="row"><i class="dot d{i}"></i>Supplier {item["id"]}</th>'
        for key in (
            "raw",
            "eligible",
            "shared",
            "exclusive",
            "lossPct",
            "spendUsd",
            "costPerExclusiveUsd",
        ):
            v = Decimal(item[key])
            formatted = (
                f"${v:,.2f}" if key.endswith("Usd") else f"{v}%" if key == "lossPct" else str(v)
            )
            td += f"<td>{formatted}</td>"
            mobile.setdefault(key, []).append(formatted)
        table += f"<tr>{td}</tr>"

    compact = ""
    for label, (va, vb) in zip(
        (
            "Raw rows",
            "Eligible",
            "Shared",
            "Exclusive",
            "Exclusive share",
            "Spend",
            "Per exclusive",
        ),
        mobile.values(),
        strict=True,
    ):
        compact += f'<tr><th scope="row">{label}</th><td>{va}</td><td>{vb}</td></tr>'
    totals = summary["dispositions"]
    steps = [
        ("Delivered", totals["delivered"]),
        ("Duplicate copies", totals["duplicateWithin"] + totals["duplicateAcross"]),
        ("In the CRM", totals["crm"]),
        ("Previously delivered", totals["history"]),
        ("Held for review", totals["review"]),
    ]
    cards = "".join(f"<li><span>{label}</span><b>{count}</b></li>" for label, count in steps)
    scenarios = ""
    for sid in ("both", "A", "B"):
        kept = [n for n, ids in membership.items() if sid == "both" or sid in ids]
        cost = sum(Decimal(item["spendUsd"]) for item in (a, b) if sid in ("both", item["id"]))
        caption = "Ben appears on both lists and counts once. The other three contacts each come from one supplier."
        if sid != "both":
            names = sorted(n for n, ids in membership.items() if ids == [sid])
            caption = f"Only {sid} provided {' and '.join(names)} ({len(names) * 25}% of delivered leads). Both suppliers provided Ben."
        tiles = ""
        for name in ["Ada", "Cal", "Ben", "Dana"]:
            providers = membership[name]
            desc = "Both" if len(providers) == 2 else f"Only {providers[0]}"
            cls = "other" if name not in kept else "shared" if len(providers) == 2 else providers[0]
            tiles += f'<div class="tile {cls}"><b>{escape(name)}</b><span>{desc}</span></div>'
        scenarios += f"""<section class="scenario s{sid}">
        <div class="metrics"><div><small>Leads supplied</small><strong>{len(kept)}<em> / 4</em></strong></div>
        <div><small>Supplier spend</small><strong>${cost:,.0f}</strong></div>
        <div><small>Per contact</small><strong>${cost / len(kept):,.2f}</strong></div></div>
        <div class="tiles">{tiles}</div><p class="explain">{caption}</p></section>"""
    return (
        _PAGE.replace("<!--TABLE-->", table)
        .replace("<!--COMPACT-->", compact)
        .replace("<!--STEPS-->", cards)
        .replace("<!--SCENARIOS-->", scenarios)
        .replace("<!--FEE-->", format(Decimal(summary["charges"]["totalUsd"]), ".6f"))
    )


_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Lead supplier comparison · Synthetic sample</title>
<style>
*{box-sizing:border-box}html{color-scheme:light}body{margin:0;background:#f2f5f6;color:#152c38;font:16px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Arial,sans-serif;font-variant-numeric:tabular-nums}
main{width:min(960px,94%);margin:32px auto 48px}header{display:flex;justify-content:space-between;align-items:center;border-bottom:1px solid #c6d3d9;padding:0 0 16px;font-weight:660;font-size:14px}.mark{display:inline-flex;align-items:center;gap:10px}
.tag{color:#536977;font-weight:500;font-size:13px}h1,h2,p{margin:0}h1{letter-spacing:-.04em;line-height:1.11;font-size:clamp(30px,4.7vw,50px);margin:32px 0 8px}h2{letter-spacing:-.025em;font-size:21px}p{color:#465f6e}main>p{max-width:700px}
article,.box{background:white;border:1px solid #d8e1e4;border-radius:17px;padding:26px 30px;margin-top:22px}article{background:#102e3e;color:white;border-color:#102e3e}article p, article small{color:#d8e6ec}
.nav{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap}.switch{display:flex;background:#254554;border-radius:10px;padding:4px;gap:2px}
.switch label{padding:9px 13px;color:#dee9ef;cursor:pointer;font-size:14px;font-weight:600;border-radius:7px}
input{position:absolute;opacity:0;width:1px;height:1px}input:checked+label{background:#f5fcff;color:#0b2b39}input:focus-visible+label{outline:3px solid #ffca76}
.scenario{display:none}article:has(#both:checked) .sboth,article:has(#showA:checked) .sA,article:has(#showB:checked) .sB{display:block}
.metrics,.tiles{display:grid;gap:8px}.metrics{grid-template-columns:repeat(3,1fr);margin:26px 0 23px}.metrics>div+div{border-left:1px solid #436270;padding-left:13%}small,strong{display:block}
small{font-size:14px}strong{letter-spacing:-.035em;font-size:clamp(27px,4.3vw,44px);line-height:1.3}em{font-style:normal;font-size:.5em;color:#b2c5cf;font-weight:400}
.tiles{grid-template-columns:repeat(4,1fr)}.tile{text-align:center;padding:12px 0;border-radius:8px;color:#0d383b}.A{background:#79dfc9}.shared{background:#f6d58d}.B{background:#c4c4ff;color:#2a2d57}.other{color:#c1cdd7;border:1px dashed #7893a4;padding:11px 0}
.tile span{display:block;font-size:12px}.tile b{font-size:17px}.explain{font-size:15px;margin-top:17px}
.scroll{overflow-x:auto;margin:10px 0 14px}table{width:100%;border-collapse:collapse;font-size:14px;text-align:right;white-space:nowrap}td,th{padding:13px 10px;border-bottom:1px solid #dce5e9}thead th{font-size:12px;color:#45616f;font-weight:550}th:first-child{padding-left:0;text-align:left}td:last-child,th:last-child{padding-right:0;font-weight:680}
.dot{display:inline-block;width:10px;height:10px;border-radius:4px;margin-right:7px;background:#209481}.d1{background:#8384d8}.note,footer{font-size:14px;color:#435c69}
.split{display:grid;grid-template-columns:1fr 1fr;gap:22px}.split p{margin-top:10px;font-size:15px}ul{list-style:none;margin:9px 0 0;padding:0}li{display:flex;justify-content:space-between;font-size:15px;padding:5px 0}li+li{border-top:1px solid #e7edf0}
footer{margin-top:17px;text-align:center;font-size:12px}.ok{color:#077761;font-weight:650}
.compact{display:none}@media(max-width:840px){.wide{display:none}.compact{display:table;white-space:normal}.compact td,.compact th{font-size:13px;padding:6px 2px}.compact td{font-weight:500}.compact tbody th{font-weight:500}.compact tbody tr:last-child>*{font-weight:700}}
@media(max-width:680px){main{width:calc(100% - 26px);margin:19px auto}header{font-size:13px}.tag{font-size:12px}h1{margin-top:24px}.box,article{padding:18px 15px;margin-top:15px}.switch{width:100%}.switch label{flex:1;text-align:center;padding:10px 0;font-size:13px}.metrics>div+div{padding-left:10%}.metrics{gap:2px;margin:20px 0 17px}small{font-size:clamp(11px,3.2vw,14px)}strong{font-size:clamp(23px,7vw,33px)}.tiles{gap:5px}.tile b{font-size:15px}.split{display:block}.explain,.note{font-size:14px}h2{font-size:19px}.scroll th:first-child{position:sticky;left:0;background:white}}
@media print{main{width:100%;margin:0}body{font-size:14px}article,.tile{print-color-adjust:exact;-webkit-print-color-adjust:exact}.box,article{break-inside:avoid;padding:15px 18px;margin-top:14px}.switch{display:none}}
</style></head><body>
<main><header><span class="mark"><svg width="28" height="28" viewBox="0 0 28 28" aria-hidden="true"><rect x="1" y="5" width="17" height="18" rx="5" fill="#138877"/><rect x="10" y="5" width="17" height="18" rx="5" fill="#7375c5"/><path d="M10 10q0-5 5-5h-2q5 0 5 5v8q0 5-5 5h2q-5 0-5-5z" fill="#f4d38a"/></svg>Lead Supplier Cost Analyzer</span><span class="tag">Synthetic sample</span></header>
<h1>What does each supplier add?</h1>
<p>Supplier A contributes two exclusive contacts at $5 each. Supplier B adds one at $12. Select a supplier to see its contribution to this comparison.</p>
<article><div class="nav"><h2>Current supplier coverage</h2>
<div class="switch" role="radiogroup" aria-label="Supplier filter">
<input id="both" name="plan" type="radio" checked><label for="both">Both</label>
<input id="showA" name="plan" type="radio"><label for="showA">Supplier A</label>
<input id="showB" name="plan" type="radio"><label for="showB">Supplier B</label>
</div></div><!--SCENARIOS--></article>
<div class="box"><h2>Supplier comparison</h2>
<div class="scroll"><table class="wide"><thead><tr><th>Source</th><th>Raw</th><th>Eligible</th><th>Shared</th><th>Exclusive</th><th>Exclusive share</th><th>Spend</th><th>Per exclusive</th></tr></thead><tbody><!--TABLE--></tbody></table>
<table class="compact"><thead><tr><th>Measure</th><th><i class="dot d0"></i>Supplier A</th><th><i class="dot d1"></i>Supplier B</th></tr></thead><tbody><!--COMPACT--></tbody></table></div>
<p class="note">Both lists include Ben. That gives five supplier matches across four distinct contacts. Exclusive share counts each supplier’s exclusive contacts as a percentage of all four delivered contacts. To measure the effect of removing a supplier, run a new comparison without that supplier.</p></div>
<div class="split"><div class="box"><h2>All 10 rows accounted for</h2><ul><!--STEPS--></ul></div>
<div class="box"><h2>What does this sample include?</h2><p class="ok">Offline test with fictional history.</p><p>This example tests a private history feature. The Store version runs each comparison independently. Add earlier deliveries to your CRM exclusions to filter them out.</p>
<p class="note">The first comparison’s simulated Actor fee was $<!--FEE-->. It is separate from the $22 supplier spend.</p></div></div>
<footer>December 2026 · USD · Synthetic records only · Acquisition cost excludes downstream enrichment and sales.</footer>
</main></body></html>"""
