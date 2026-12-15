[![Lead Supplier Cost Analyzer by GrandFork. North supplied Bea, South supplied Nia, and both supplied Milo.](../docs/assets/supplier-overlap.png)](https://apify.com/grandfork/merge-deduplicate-datasets-lead-supplier-cost-analyzer-1)

<p align="center">
  <a href="https://apify.com/grandfork/merge-deduplicate-datasets-lead-supplier-cost-analyzer-1"><img src="../docs/assets/run-on-apify.png" width="184" alt="Run on Apify"></a>
</p>

<p align="center">
  <a href="https://github.com/GrandFork/lead-supplier-cost-analyzer/actions/workflows/verify.yml"><img alt="Release checks" src="https://github.com/GrandFork/lead-supplier-cost-analyzer/actions/workflows/verify.yml/badge.svg?branch=main"></a>
  &nbsp; <a href="../README.md"><strong>User guide</strong></a> &nbsp;·&nbsp; <a href="https://raw.githubusercontent.com/GrandFork/lead-supplier-cost-analyzer/main/docs/assets/demo-report.xlsx"><strong>Sample Excel report</strong></a> &nbsp;·&nbsp; <a href="../CHANGELOG.md">Changelog</a>
</p>

## Are you paying twice for the same lead?

North and South each supplied two usable contacts. Both included Milo. Counting the lists separately puts the cost at $5.25 per contact. Combining them reveals the actual cost of **$7 per distinct lead**.

| Demo supplier | Spend | Only this supplier | Also on the other list | Cost per exclusive lead |
| :--- | ---: | :--- | :--- | ---: |
| North | $12 | Bea | Milo | $12 |
| South | $9 | Nia | Milo | **$9** |

Both added one exclusive contact. **South did it for $3 less.** You can trace every number back to the original rows in the report.

[![Summary sheet from the fictional demo showing $21 in supplier spend, three delivered leads, and zero Actor event fees.](../docs/assets/report-preview.png)](https://raw.githubusercontent.com/GrandFork/lead-supplier-cost-analyzer/main/docs/assets/demo-report.xlsx)

## Try it with fictional data

1. [Open the Actor on Apify](https://apify.com/grandfork/merge-deduplicate-datasets-lead-supplier-cost-analyzer-1). Select **Try the built-in demo** and start it with the default settings.
2. Open **Clean leads → Supplier coverage**. Milo has two supplier IDs and appears once.
3. Open **Excel report → Audit** to see why eight of the eleven source rows didn't become separate leads.

![Of the 11 demo rows, 3 were delivered, 3 held for review, 2 duplicates, 2 CRM matches, and 1 filtered out.](../docs/assets/demo-audit.png)

The demo needs no files or connected accounts. Demo and Preview incur no Actor event fees. Apify platform usage may apply.

## Choose a workflow

| If you need to… | Use | What you get |
| --- | --- | --- |
| Clean one export | Exact matching with optional review | One record per eligible lead, with source fields retained |
| Compare suppliers | Supplier IDs and spend in USD | Shared and exclusive leads, pairwise overlap and unit costs |
| Avoid existing customers | CRM exclusions | An audit that identifies matching rows and keys |
| Process recurring lists | A delivery history project | Repeat suppression for up to 180 days |
| Prepare a CRM import | Column selection, lookups and calculations | An ordered CSV or a new Google Sheets tab |

**Inputs** include Apify datasets, CSV, JSON, Excel and Google Sheets. The Actor processes lists you supply. It doesn't source new contacts, verify inboxes or send outreach.

## API quick start

Pass this object as the Actor input on Apify. It previews a fictional CSV with a repeated email address.

```json
{
  "action": "preview",
  "csvText": "name,email\nBea Lake,bea@example.test\nBea Lake,bea@example.test\n"
}
```

Preview samples up to 100 rows per source and delivers no leads. Set `action` explicitly. Omitting it with valid data defaults to a potentially billable comparison.

**Compare pricing** is $0.01 per 1,000 supplier rows scanned plus $0.22 per 1,000 new leads delivered. There is no flat start fee. [See the pricing example and budget controls](../README.md#pricing).

<details>
<summary><strong>See the delivered record for Milo</strong></summary>

The built-in demo returns the following selected fields for the shared contact.

```json
{
  "name": "Milo Hall",
  "supplierIds": ["A", "B"],
  "exclusiveTo": null
}
```

Check for a successful run and `SUMMARY.status` of `COMPLETE` before sending comparison results downstream. Process each run ID only once.

</details>

<details>
<summary><strong>Explore the code and release checks</strong></summary>

- [Input schema](../.actor/input_schema.json) and [dataset views](../.actor/dataset_schema.json)
- [Matching rules](../src/lead_audit/identity.py) and [supplier reports](../src/lead_audit/reports.py)
- [Regression tests](../tests) and [release procedure](../RELEASING.md)

The GitHub workflow and the Docker build run the same release checks. The tests use synthetic inputs, temporary files and mocked services.

</details>

## Help and feedback

[Report a bug](https://github.com/GrandFork/lead-supplier-cost-analyzer/issues/new?template=bug.yml) · [Suggest a feature](https://github.com/GrandFork/lead-supplier-cost-analyzer/issues/new?template=feature.yml) · [Report a security issue privately](../SECURITY.md)

Public issues should contain fictional examples only. Keep lead lists, run IDs, spreadsheet URLs and credentials private. For billing questions, [contact Apify support](https://apify.com/contact).

---

Maintained by [GrandFork](https://github.com/GrandFork) · [Usage rights](../LICENSE)
