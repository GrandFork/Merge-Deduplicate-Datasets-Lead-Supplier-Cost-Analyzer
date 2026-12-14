# Lead Supplier Cost Analyzer

**Version 0.2.0 · Private evaluation**

Compare up to 20 suppliers, deliver one record per eligible contact, company or location, and see how much coverage each supplier adds. Use the Excel report to compare spend, cost per lead and the effect of removing a supplier. The Actor simulates its own fee. Apify platform usage may still apply.

## Start with the demo

Use the private, unmetered Actor with Limited permissions, restricted storage and sharing disabled. Keep the six root items together when importing the Apify package, including the hidden `.actor` folder. The default memory is 2,048 MB.

Choose **Try a built-in comparison** in the Action menu and leave the other fields at their defaults. The equivalent JSON is `{"action":"demo"}`. The synthetic demo needs no account connections. It never sends a webhook or writes delivery history.

Open **Excel report** or `REPORT.xlsx` in the default key-value store. North and South supplied 11 rows. Three leads qualified, including one shared lead. Two rows matched the CRM, three rows went to review, one was filtered and two were duplicate copies. The two suppliers cost $21 together, or $7 per eligible lead. The same CRM record matched two supplier rows on three keys in total. The reference file lists each match separately.

## Bring your own lists

For one source, select **Preview field mappings**, then paste into one quick input or choose an Apify dataset. Review coverage, sampled filter counts and missing keys in `SUMMARY`. Switch to **Compare** when ready. For several lists, put the input inside each supplier's `sources`. A source takes exactly one of the following.

| Field | Contents |
| --- | --- |
| `csvText` | UTF-8 CSV with distinct headers, including quoted cells. |
| `excelText` | Copy the range in Excel with its headers and paste the tab-separated cells. Format identifiers as text before copying to keep leading zeroes. |
| `jsonText` | Paste an array of objects, one object, or one object per line into the text field. In the JSON editor encode it as a string. |
| `googleSheet` | Spreadsheet ID or standard Google Sheets edit link with optional `#gid=123`. Use `sheetRange` for a range like `A1:F500` that includes headings. |
| `id` | A dataset ID or a `storeId/KEY` CSV record. Select the matching Apify resource in the appropriate read-only picker. |

Each paste is limited to 4,000,000 UTF-8 bytes. Use selected Apify storage for large inputs. Pasted data remains in the Actor input. Keep that input private. Temporary comparison copies are removed after the run. For a single quick input, a supplier object containing only its ID and optional pricing details can supply the cost.

Use the same source formats inside `exclusions` for one-off checks. History, scheduled runs and age checks require a timestamped CRM export in Apify storage. A missing, stale or malformed required list blocks the comparison. Use a fresh key-value store for a time-sensitive CSV export.

### Example with two suppliers

```json
{
  "action": "compare",
  "matchBy": ["customId", "email", "linkedin", "phone"],
  "smartMatching": "review",
  "filters": [{"field": "region", "op": "in", "value": ["East", "West"]}],
  "filterMode": "all",
  "suppliers": [
    {"id":"A","spendUsd":"12","sources":[
      {"csvText":"Client,name,email,region\n001,Ava Lane,ava@example.test,West\n002,Bea Lake,bea@example.test,East\n",
       "mapping":{"customId":"Client"}}
    ]},
    {"id":"B","spendUsd":"9","sources":[
      {"excelText":"customId\tname\tphone\tregion\n001\tAva Lane\t+12025550101\tWest\n003\tNia Shah\t+12025550103\tEast\n"}
    ]}
  ],
  "exclusions": [{"csvText":"customId\n002\n"}]
}
```

The two lists share Ava. Bea matches CRM row 1. Nia is exclusive to B. The result contains two eligible contacts at $10.50 each. Check the `customFields` entries for the original regions. When entering costs use decimal strings, for example `"spendUsd":"200000"`.

## Choose how contacts match

Exact matching is automatic. By default the Actor matches contacts by email and LinkedIn, companies by domain and locations by place ID. Keep `matchBy` unset for the default behavior. For contacts, list the exact keys you want in priority order. The list replaces the defaults. All selected keys can link rows or suppress a CRM match. A custom order gives higher-priority keys precedence when choosing a representative. Conflicting values for one selected key type trigger review. A positive CRM match takes precedence and suppresses all linked copies.

| Key | Rule |
| --- | --- |
| `email` | Case-insensitive work address. Dots and plus tags stay significant. Role mailboxes and placeholders cannot establish a match. |
| `linkedin` | A valid person slug or profile URL. Query parameters are ignored. |
| `phone` | Opt in for direct numbers. Supply the same country code on both lists. The Actor removes common separators, requires 7–15 digits, ignores a number marked as the company phone and holds conflicting names linked solely by phone. |
| `customId` | Opt in only for shared identifiers across lists. Case and leading zeroes matter. The Actor detects customId, externalId and crmId. Use `"mapping":{"customId":"Client"}` for another header. |

**Smart matching is optional.** The Actor looks for pairs of otherwise separate contacts with a mapped business domain in common, matching initials and multi-part names at most one edit apart after normalization. Each contact needs a usable selected key. Names alone never qualify. This is a rule-based check and can make mistakes.

| `smartMatching` | Result |
| --- | --- |
| `off` | Default. Use the selected exact keys and hold conflicts or rows missing a usable key. |
| `review` | Also hold likely duplicate pairs for review. |
| `auto` | Also merge an unambiguous one-to-one pair when the normalized, non-placeholder job title matches, existing identities are compatible and each group's details agree. Remaining uncertain pairs stay on hold. |

Groups of more than 24 distinct profiles with the same initials at the same domain go to review without generating every possible pair. Inspect `AUDIT-*.csv` and `SMART_MATCHES-*.csv`. Review is a hold for manual inspection. Correct the original rows and run a fresh batch to resolve them. Use consistent match settings for a history scope. Keep matching, filtering and field preservation identical across stages and finalization.

## Filter rows and retain custom fields

Each of up to 50 `filters` has a `field`, `op` and, where needed, `value`. Use mapped field names, exact column names or dotted paths like `company.size`. Text comparisons ignore case and surrounding spaces. Set `filterMode` to `all` (default) or `any`. A rule targeting a field absent from all populated supplier inputs fails validation. Filters apply only to supplier rows, before matching. Filtered rows remain in scan counts and the audit.

| Conditions | Value |
| --- | --- |
| `eq`, `neq`, `contains`, `notContains`, `startsWith`, `endsWith` | One comparison value. Use text for substring and prefix or suffix tests. |
| `gt`, `gte`, `lt`, `lte` | A number or numeric string. |
| `in`, `notIn` | An array of 1–100 choices. |
| `empty`, `notEmpty` | Omit `value`. |

`preserveCustomFields` defaults to true. Clean leads retain unmapped fields grouped by supplier under `customFields`. Each entry records `sourceId`, the data row and the original `fields` object. This keeps both suppliers' values even when they disagree. Look at `conflicts` and `fieldSources` for differences and origins. Set `preserveCustomFields` to false to omit those extra fields.

## Google Sheets and results webhooks

Google Sheets integration is read-only. Use a public link only for data already intended for public access. For private sheets, set the secret environment variable `LEAD_AUDIT_GOOGLE_TOKEN` to a valid read-only OAuth access token and `LEAD_AUDIT_GOOGLE_SHEET_IDS` to a comma-separated list of authorized spreadsheet IDs. Use the Sheets API read-only scope. Refresh the token outside the Actor when it expires. Reads use the first tab unless a gid is given. The response limit is 16,000,000 bytes. Keep credentials out of Actor input.

To enable results notifications, set `LEAD_AUDIT_WEBHOOK_URL` to your public HTTPS receiver in the private deployment's secret environment and turn on `webhook` for a comparison or finalization. Optionally set `LEAD_AUDIT_WEBHOOK_SECRET`. Verify `X-Lead-Audit-Signature` against `sha256=` followed by the lowercase hex HMAC-SHA-256 of the raw request body. Deduplicate on `Idempotency-Key`.

One POST follows verified completion, including a valid zero-lead run. The `lead-audit.completed` event includes a stable event ID, run ID, action, status, scan and delivery counts, supplier spend, unit cost and hosted output storage IDs when available. Contact rows, credentials and input links stay out of the message. The receiver has five seconds to acknowledge with a 2xx response. Check `WEBHOOK` in Apify or `WEBHOOK.json` locally for `SENT` or `FAILED`. A delivery failure leaves the verified comparison intact. There are no automatic retries. Demo runs, previews, stages, holds and replays never send.

## Find the outputs

Use a successful `COMPLETE` run with action `compare` or `finalize` for downstream work. Demo data is synthetic. Review `SUMMARY` and its file manifest before using the output.

| Output | Purpose |
| --- | --- |
| Default dataset | All clean leads, field origins, custom values and supplier credit. |
| `REPORT.xlsx` | Automatic six-tab workbook with full summary, suppliers and overlap. Detail tabs include up to 500 records each, with a 512-character cell limit and additional byte limits. Set `excelReport` to false to disable. |
| `SUPPLIERS.csv`, `OVERLAP.csv`, `LOST-*.csv` | Complete supplier metrics, pairwise overlap and leads lost if a supplier is removed. |
| `AUDIT-*.csv` | One outcome per supplier row, including filter failures, holds and smart match reasons. |
| `CRM_MATCHES-*.csv` | One row per direct key match. The two source IDs and one-based data row numbers identify the matching records. Indirectly suppressed copies are in the audit. |
| `SMART_MATCHES-*.csv` | References to both records and the reason for a suggested or automatic match when smart matching is enabled. |

The simulated rate remains $0.002 per 1,000 supplier rows scanned plus $0.22 per 1,000 leads delivered. Supplier spend is separate. For privately configured hosted history, set `LEAD_AUDIT_PRIVATE_STATE=1` only after arranging restricted storage. Keep it unset for a one-off comparison or demo.
