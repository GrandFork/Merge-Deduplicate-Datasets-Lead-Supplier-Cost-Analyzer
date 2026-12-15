# Lead Supplier Cost Analyzer

Which leads did only one supplier provide, and what did they cost? Compare up to 20 lead lists, remove duplicates, exclude contacts already in your CRM and see the cost of each supplier’s exclusive leads.

You get a clean dataset, a six-tab Excel report and an audit showing what happened to each input row. Bring your own lists. A delivered lead passed your matching and exclusion rules. The Actor does not test inboxes, find new prospects, write to your CRM or contact anyone.

## Try the demo

1. Under **Action**, select **Try the built-in demo** and start the run. The demo uses fictional data and needs no connections. It generates zero billable Actor events.
2. Open **Run results**. You should see 11 rows scanned and three leads delivered. Two records matched the CRM, two were duplicates, three need review and one was filtered out.
3. Open **Clean leads** and choose **Supplier coverage** to see who provided each lead. Milo is shared. Only North provided Bea. Only South provided Nia.
4. Open **Excel report**. On **Summary**, check each supplier’s exclusive share of the three delivered leads. Select **Audit** to investigate the three held rows.

| Fictional supplier | Spend | Delivered from this supplier | Exclusive | Cost per exclusive lead |
| --- | ---: | ---: | ---: | ---: |
| A · North | $12 | 2 | 1 | $12 |
| B · South | $9 | 2 | 1 | $9 |

North and South overlap on one contact, so their four supplier credits represent **three distinct leads**. The $21 supplier spend works out to **$7 per delivered lead**. Each supplier is the only source for one of the three leads (33.33%). South costs $3 less per exclusive lead in this example.

## Compare your own lists

1. Choose **Preview field mappings**. Paste CSV, Excel cells or JSON, or select a dataset or Google Sheet. Include the header for tabular data. For multiple lists, use **Suppliers** with a different ID for each supplier.
2. Add your CRM list under **Exclusions** if you want to remove existing contacts. Enter spend in USD for each supplier to see unit costs. Use lists covering the same market and time period.
3. Check **Run results** for missing match keys, filtered rows and the estimated comparison fee. A preview samples up to 100 rows per source, delivers no leads and generates zero billable Actor events.
4. Choose **Compare suppliers or clean one source** when the mappings and budget look right. After a successful run, check for **COMPLETE** and open the results.

| Question | Where to look |
| --- | --- |
| How many leads did I get? | **Run results** shows the delivery rate, exclusive and shared leads, supplier spend and the separate Actor fee. |
| Which leads came from only one supplier? | **Supplier coverage** shows the supplier IDs and **Exclusive to**. A blank exclusive field means the lead is shared. |
| How much did each supplier contribute? | **Excel report → Summary** shows **Exclusive share of delivered leads** and cost per exclusive lead. **Suppliers** shows the full breakdown. |
| Why is a row missing? | **Audit** shows the outcome. **CRM matches** lists each matching key, so a single excluded row can appear more than once. |
| Where is the full export? | Use the default dataset and CSV files for all rows. Excel detail tabs include a sample of up to 500 rows each. |

**Measuring a supplier’s impact.** Exclusive share divides the number of leads delivered only by that supplier by all leads delivered in this run. A shared contact may rely on one supplier’s email to pass a CRM check. To measure the actual change, run a second comparison without that supplier, keeping the other lists, CRM data and rules the same. Each comparison can incur fees.

## What a comparison costs

Check the price shown in Apify before starting. There is no flat start fee. For paid comparisons, the fee depends on rows scanned and leads delivered. If the run shows simulated fees, those amounts are estimates. Apify platform usage may still apply.

| Event | USD per unit | Per 1,000 | What counts in a paid run |
| --- | ---: | ---: | --- |
| `source-row` | $0.000010 | $0.01 | Each supplier row processed during Compare, including filtered, duplicate, excluded and held rows |
| `new-lead` | $0.000220 | $0.22 | Each eligible lead written to the default dataset and read back for verification during Compare |

For 100,000 rows scanned and 80,000 leads delivered, the fee is $1.00 + $17.60 = **$18.60**. If the same scan delivers no leads, the fee is **$1.00**. The demo and preview have no Actor event fees. CRM lookups, reports and notifications add no extra events.

**Set a budget.** Enter a dollar limit such as `"1.00"` in `maxChargeUsd`. The lower of this amount and your Apify run limit applies. This setting caps Actor event fees only. If your budget covers scanning but falls short of delivery, you can still be charged for the scan. Each new one-off comparison is a separate purchase.

**Check your charges.** Open `SUMMARY.charges` for this run’s event counts and total in USD.

## Input formats

**API users** — Set `"action":"preview"` to check your data without delivery charges. If you send valid data and omit `action`, the Actor defaults to `compare` and can charge for scans and deliveries. Use `{"action":"demo"}` on its own for the fictional example.

For one source, select **Preview field mappings**, then paste into one quick input or choose an Apify dataset. Open **Run results** to see how many supplier rows the preview sampled, how many the filters removed and how many lack a usable match key. These counts cover up to 100 rows per source and can overlap. CRM counts appear separately. Check each CRM source in `SUMMARY.sources` for `invalidCrmRows` and warnings about missing or incompatible keys. Preview samples up to 100 rows and may miss later fields or errors. Compare checks the full input.

**Estimated scan fee** covers every supplier row, including filtered rows. **Maximum comparison fee** includes that scan plus one possible new lead per supplier row, before any budget cap. Both estimates describe a future comparison. Preview adds no billable events. If the full count is unknown, the table says **Full count needed**. It never projects the sample to the whole list.

Switch to **Compare suppliers or clean one source** when ready. For several lists, put the input inside each supplier's `sources`. Each source takes one of the fields below. For private Sheets, choose a single `googleConnector` at the top level. It applies to all supplier and CRM tabs in the run.

| Field | Contents |
| --- | --- |
| `csvText` | UTF-8 CSV with distinct headers, including quoted cells. |
| `excelText` | Copy the range in Excel with its headers and paste the tab-separated cells. Format identifiers as text before copying to keep leading zeroes. |
| `jsonText` | Paste an array of objects, one object, or one object per line into the text field. In the JSON editor encode it as a string. |
| `googleSheet` | Spreadsheet ID or standard Google Sheets edit link with optional `#gid=123`. Use `sheetRange` for a range like `A1:F500` that includes headings. |
| `id` | A dataset ID or a `storeId/KEY` CSV record. Select the matching Apify resource in the appropriate read-only picker. |

Each paste is limited to 4,000,000 UTF-8 bytes. Use selected Apify storage for large inputs. Pasted data remains in the Actor input. Keep that input private. For a single quick input, a supplier object containing only its ID and optional pricing details can supply the cost. If you need to map columns, move the pasted data or link into **Suppliers** and put the mapping beside that input in the same source object. Clear the quick input.

Use the same source formats inside `exclusions` for one-off checks. For scheduled runs or age checks, use a timestamped CRM export in Apify storage. A missing, stale or malformed required list blocks the comparison. If a lead has no usable key type in common with a required exclusion list, the Actor holds it for review. Scheduled CRM checks default to 48 hours. Override this with a positive integer in `maxAgeHours` for that exclusion list. Manual one-off checks enforce freshness only when an age limit is set. Dataset checks use the last modification time. CSV checks use the store creation time, so use a fresh store for each timestamped CSV export.

**Fixing a CSV row.** The header is row 1. A quoted cell containing a line break still belongs to one row. The status and `SUMMARY.message` identify the source and row and compare the column count with the header. For example, a five-column row with an empty third cell should read `Ava Lane,ava@example.test,,Sales Director,West`. Put double quotes around a cell that contains a comma.

**Fixing a column mapping.** The run status and `SUMMARY.message` point to the field in your original input. For example, `suppliers[0].sources[0].mapping.customId` means the first supplier's first source. Copy the column header exactly, including capitalization and spaces, into the mapping value or rename the source column to match. A suggested header is a spelling hint only. The Actor never substitutes it automatically.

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

### Sample output from this comparison

Selected fields from the synthetic dataset, shown as JSON Lines.

```jsonl
{"name":"Nia Shah","customId":"003","supplierIds":["B"],"exclusiveTo":"B"}
{"name":"Ava Lane","customId":"001","supplierIds":["A","B"],"exclusiveTo":null}
```

B is the only source for Nia, so its exclusive share is 1 of 2 delivered leads (50%). A’s exclusive share is 0%. B's $9 spend buys one exclusive lead. A has no exclusives, so its cost per exclusive is undefined. The Actor fee at the listed rates for four scanned rows and two deliveries is **$0.000480**, separate from $21 in supplier spend.

Use matching periods and markets for cost comparisons. Shared leads count once in combined coverage. Unavailable prices, incompatible scopes or periods and zero denominators can leave costs blank.

## Choose how contacts match

Exact matching is automatic. By default the Actor matches contacts by email and LinkedIn, companies by domain and locations by place ID. Keep `matchBy` unset for the default behavior. For contacts, list the exact keys you want in priority order. The list replaces the defaults. All selected keys can link rows or suppress a CRM match. A custom order gives higher-priority keys precedence when choosing a representative. Conflicting values for one selected key type trigger review. A positive CRM match takes precedence and suppresses all linked copies.

| Key | Rule |
| --- | --- |
| `email` | Case-insensitive work address. Dots and plus tags stay significant. Role mailboxes and placeholders cannot establish a match. |
| `linkedin` | A valid person slug or profile URL. Query parameters are ignored. |
| `phone` | Opt in for direct numbers. Supply the same country code on both lists. The Actor removes common separators, requires 7–15 digits, ignores a number marked as the company phone and holds conflicting names linked solely by phone. |
| `customId` | Opt in only for shared identifiers across lists. Case and leading zeroes matter. The Actor detects customId, externalId and crmId. Use `"mapping":{"customId":"Client"}` for another header. |

A rejected value in a selected contact key cannot replace a valid value supplied for that lead. If you use provider status codes, map `status` explicitly to accept only `found` records. Without a preset, the Actor recognizes provider exports with work email, LinkedIn URL and company domain columns when the nonblank status values are `found` or `not_found`. Use the `generic` preset and leave `status` unmapped for ordinary CRM lifecycle labels.

**Smart matching is optional.** The Actor looks for pairs of otherwise separate contacts with a mapped business domain in common, matching initials and multi-part names at most one edit apart after normalization. The normalized name needs at least seven characters including spaces. First and last parts need at least two letters each. Automatic merging requires a matching normalized job title of at least three characters. Each contact needs a usable selected key. Names alone never qualify. This is a rule-based check and can make mistakes.

| `smartMatching` | Result |
| --- | --- |
| `off` | Default. Use the selected exact keys and hold conflicts or rows missing a usable key. |
| `review` | Also hold likely duplicate pairs for review. |
| `auto` | Also merge an unambiguous one-to-one pair when the normalized, non-placeholder job title matches, existing identities are compatible and each group's details agree. Remaining uncertain pairs stay on hold. |

Groups of more than 24 distinct profiles with the same initials at the same domain go to review without generating every possible pair. Inspect `AUDIT-*.csv` and `SMART_MATCHES-*.csv`. Review is a hold for manual inspection. Correct the original rows and run a fresh batch to resolve them.

## Filter rows and retain custom fields

Each of up to 50 `filters` has a `field`, `op` and, where needed, `value`. Use mapped field names, exact column names or dotted paths like `company.size`. Text comparisons ignore case and surrounding spaces. Set `filterMode` to `all` (default) or `any`. A rule targeting a field absent from all populated supplier inputs fails validation. Filters apply only to supplier rows, before matching. Filtered rows remain in scan counts and the audit.

| Conditions | Value |
| --- | --- |
| `eq`, `neq`, `contains`, `notContains`, `startsWith`, `endsWith` | One comparison value. Use text for substring and prefix or suffix tests. |
| `gt`, `gte`, `lt`, `lte` | A number or numeric string. |
| `in`, `notIn` | An array of 1–100 choices. |
| `empty`, `notEmpty` | Omit `value`. |

`preserveCustomFields` defaults to true. Clean leads retain unmapped fields grouped by supplier under `customFields`. Each entry records `sourceId`, the data row and the original `fields` object. This keeps both suppliers' values even when they disagree. Look at `conflicts` and `fieldSources` for differences and origins. Set `preserveCustomFields` to false to omit those extra fields. Repeated wide rows can create one merged lead above the 4 MB record limit, even when the input fits. Disable custom fields or reduce large columns before starting that comparison. Scan fees can still apply if output is too large.

## Connect Google Sheets or a results webhook

### Connect Google Account

1. In **Google Sheets**, choose **Connect Google Account**. Select your saved Apify connection. For first-time setup, follow the steps below.
2. Use a Google Sheets file the connected account can open. If you opened an Excel workbook in the iPhone Sheets app, tap **⋯ → Share & export → Save as Google Sheets file**. In Google Drive, tap **⋯** beside the Google Sheets copy and choose **Copy link**. Keep sharing restricted. Paste the link into **Google Sheets URL or ID** and enter a range including the header, such as `A1:F13`. With a range and no tab ID, the saved connection reads the first visible tab. To select a different tab, use its link with `gid`. For several lists, put the links and ranges in **Suppliers** and **Exclusions**.
3. Choose **Preview field mappings**. Check the source count and email coverage before comparing. Leave both Advanced Google fields blank. A denied read stops the run. The Actor uses the selected connection for every linked Sheet in this run and never retries a failed connection publicly.

**First-time setup.** If the picker is empty, add a Google Sheets connection in [Apify settings](https://console.apify.com/settings/integrations) using [Google’s setup guide](https://developers.google.com/workspace/sheets/api/guides/configure-mcp-server). Choose the Google account that can open your spreadsheet. Review the requested permissions before you approve. Read-only Sheets access can cover all spreadsheets available to that account. If you prefer to skip setup, copy the cells with their headers and choose **Paste Excel cells**.

**Other options.** For an intentionally public spreadsheet, leave Google access blank. For manual private access, leave the picker empty and use the encrypted fields under **Advanced · Manual Google access**. Supply a short-lived read-only token in `googleAccessToken` and comma-separated IDs in `privateSheetIds`. Only those IDs use that token. Renew it yourself before it expires. Each response is limited to 16,000,000 bytes. Keep secrets out of ordinary fields, rows and support messages.

### Send a results webhook

**Webhook.** Enter a public HTTPS endpoint you control in `webhookUrl`, share a dedicated signing secret with your receiver via `webhookSecret`, then set `webhook` to true to confirm control and opt in. Verify `X-Lead-Audit-Signature` against `sha256=` plus the lowercase hexadecimal HMAC-SHA256 of the raw body using that secret. Compare in constant time and deduplicate on `Idempotency-Key`.

One POST follows verified completion, including a valid zero-lead run. The `lead-audit.completed` event includes a stable event ID, run ID, action, status, scan and delivery counts, supplier spend, unit cost and hosted output storage IDs when available. Contact rows, credentials and input links stay out of the message. The receiver has five seconds to acknowledge with a 2xx response. Check the `WEBHOOK` record in your run for `SENT` or `FAILED`. A delivery failure leaves the verified comparison intact. There are no automatic retries. Demo runs, previews and held comparisons never send a webhook.

## Find the outputs

Open **Run results** for the overview. For a comparison, wait for **COMPLETE** before using the leads. The `SUMMARY` record lists all available files.

| Output | Purpose |
| --- | --- |
| Default dataset | All clean leads, field origins, custom values and supplier credit. |
| `REPORT.xlsx` | Automatic six-tab workbook with full summary, suppliers and overlap. Detail tabs include up to 500 records each, with a 512-character cell limit and additional byte limits. Set `excelReport` to false to disable. |
| `SUPPLIERS.csv`, `OVERLAP.csv`, `LOST-*.csv` | Supplier metrics, pairwise overlap and the IDs of leads exclusive to each supplier in this run. In multi-supplier reports, `lossPct` is the exclusive share as a percentage and `lossReason` explains an unavailable share. |
| `AUDIT-*.csv` | One outcome per supplier row, including filter failures, holds and smart match reasons. |
| `CRM_MATCHES-*.csv` | One row per direct key match. The two source IDs and one-based data row numbers identify the matching records. Indirectly suppressed copies are in the audit. |
| `SMART_MATCHES-*.csv` | References to both records and the reason for a suggested or automatic match when smart matching is enabled. |

**Clean leads.** When a mapped text column has values in the batch, a lead without that value gets an empty string in the dataset and JSONL export. Blank cells have no entry in `fieldSources`. Unused columns can be absent. For a shared lead, `exclusiveTo` remains `null`.

**Excel navigation.** On Summary, select an underlined name in the **Workbook tab** column to open that sheet. Select the top title on any detail sheet to return to Summary. If the mobile preview ignores taps, download `REPORT.xlsx` from the run's default key-value store and open it in a spreadsheet app.

## Using results in another workflow

Send leads to your next step only after Apify shows `SUCCEEDED` and the same run’s `SUMMARY` shows `COMPLETE` for a comparison. Check that `delivered` matches the dataset size. Skip empty results and process each run ID only once.

Delivery history and daily groups are unavailable in this release. Each comparison starts fresh. To avoid receiving the same leads again, include previous deliveries in your CRM list under **Exclusions**.

## Keeping your lists private

- Apify controls read access to the datasets and key-value stores you select. You can use shared inputs when Apify grants access. The Actor leaves source sharing settings unchanged and requires restricted run outputs.
- Give the Actor read access only to the sources you need. Keep saved inputs, tasks and results private. Pasted data stays in your run input.
- Delete saved inputs, outputs and downloaded copies when you no longer need them. Disconnect Google Sheets and remove webhook access when you stop using those connections.

## If a run stops early

A failed or interrupted run can contain partial results and charges. On a held run, `delivered` is zero because the output is on hold. `verifiedDatasetRows` counts rows already read back successfully. Compare `confirmedCharges` and Apify event counts before deciding how to proceed. If you see `HELD`, a missing summary or mismatched counts, pause any scheduled retries. Keep the original run and check your charges before starting again.

For help, send your run ID and a description of the problem through a private support channel. Leave out contact data, spreadsheet links, passwords and access tokens.
