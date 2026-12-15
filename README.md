# Lead Supplier Cost Analyzer

Which leads would you lose if you stopped buying from one supplier? Compare up to 20 lead lists, remove duplicates, exclude contacts already in your CRM and see the cost of each supplier’s exclusive leads.

You get a clean dataset, a six-tab Excel report and an audit showing what happened to each input row. Bring your own lists. A delivered lead passed your matching and exclusion rules. The Actor does not test inboxes, find new prospects, write to your CRM or contact anyone.

## Try the demo

1. Under **Action**, select **Try a free built-in comparison** and start the run. The demo uses fictional data and needs no connections. It generates zero billable Actor events.
2. Open **Run results**. You should see 11 rows scanned and three leads delivered. Two records matched the CRM, two were duplicates, three need review and one was filtered out.
3. Open **Clean leads** and choose **Supplier coverage** to see who provided each lead. Milo is shared. Only North provided Bea. Only South provided Nia.
4. Open **Excel report**. On **Summary**, compare what you would lose by dropping each supplier. Select **Audit** to investigate the three held rows.

| Fictional supplier | Spend | Delivered from this supplier | Exclusive | Cost per exclusive lead |
| --- | ---: | ---: | ---: | ---: |
| A · North | $12 | 2 | 1 | $12 |
| B · South | $9 | 2 | 1 | $9 |

North and South overlap on one contact, so their four supplier credits represent **three distinct leads**. The $21 supplier spend works out to **$7 per delivered lead**. Dropping either supplier would lose one of those three leads. South costs $3 less per exclusive lead in this example.

## Compare your own lists

1. Choose **Preview field mappings**. Paste CSV, Excel cells or JSON, or select a dataset or Google Sheet. Include the header for tabular data. For multiple lists, use **Suppliers** with a different ID for each supplier.
2. Add your CRM list under **Exclusions** if you want to remove existing contacts. Enter spend in USD for each supplier to see unit costs. Use lists covering the same market and time period.
3. Check **Run results** for missing match keys, filtered rows and the estimated comparison fee. A preview samples up to 100 rows per source, delivers no leads and generates zero billable Actor events.
4. Choose **Compare suppliers or clean one source** when the mappings and budget look right. After a successful run, check for **COMPLETE** and open the results.

| Question | Where to look |
| --- | --- |
| How many leads did I get? | **Run results** shows the delivery rate, exclusive and shared leads, supplier spend and the separate Actor fee. |
| Which leads would I lose? | **Supplier coverage** shows the supplier IDs and **Exclusive to**. A blank exclusive field means the lead is shared. |
| How much did each supplier contribute? | **Excel report → Summary** shows the share lost if removed and cost per exclusive lead. **Suppliers** shows the full breakdown. |
| Why is a row missing? | **Audit** shows the outcome. **CRM matches** lists each matching key, so a single excluded row can appear more than once. |
| Where is the full export? | Use the default dataset and CSV files for all rows. Excel detail tabs include a sample of up to 500 rows each. |

## What a comparison costs

Check the pricing on the run before starting. The event prices below apply to paid comparisons. Unmetered runs show simulated fees, and separate platform usage may apply.

| Event | USD per unit | Per 1,000 | What counts in a paid run |
| --- | ---: | ---: | --- |
| `source-row` | $0.000004 | $0.004 | Each supplier row processed on compare or stage, including filtered, duplicate, excluded and held rows |
| `new-lead` | $0.000220 | $0.22 | Each eligible lead written to the default dataset and read back for verification on compare or finalize |

For 100,000 rows and 80,000 deliveries, the fee is $0.40 + $17.60 = **$18.00**. With zero deliveries, the same fresh scan costs **$0.40**. Demo, preview, validation, CRM and history lookups, cleanup, reports, notifications, waiting and recognized replays add no events. Each new one-off comparison is a new purchase.

Multiply the two counts in `SUMMARY.charges` by the unit rates above and compare the sum with `totalUsd` and the run's Apify event counts. A stage incurs scan fees even if its group never completes. Finalization charges for deliveries only. `combinedCharges` includes earlier stages, including superseded paid stages. Avoid adding those charges twice.

Set `maxChargeUsd` as a decimal string such as `"1.00"` to cap Actor event fees for this run. The lower of the input cap and the Apify run cap applies, including zero. This setting does not change the platform limit or cap separate account usage. A budget shortfall before scanning blocks processing. If delivery exceeds the remaining budget after scanning, the scan can still cost money and no clean dataset is released. Interrupted runs can leave partial data and charges.

## Input formats

For one source, select **Preview field mappings**, then paste into one quick input or choose an Apify dataset. Open **Run results** to see how many supplier rows the preview sampled, how many the filters removed and how many lack a usable match key. These counts cover up to 100 rows per source and can overlap. CRM counts appear separately. See `SUMMARY` for each source’s mapping and coverage.

**Estimated scan fee** covers every supplier row, including filtered rows. **Maximum comparison fee** includes that scan plus one possible new lead per supplier row, before any budget cap. Both estimates describe a future comparison. Preview adds no billable events. If the full count is unknown, the table says **Full count needed**. It never projects the sample to the whole list.

Switch to **Compare suppliers or clean one source** when ready. For several lists, put the input inside each supplier's `sources`. Each source takes one of the fields below. For private Sheets, choose a single `googleConnector` at the top level. It applies to all supplier and CRM tabs in the run.

| Field | Contents |
| --- | --- |
| `csvText` | UTF-8 CSV with distinct headers, including quoted cells. |
| `excelText` | Copy the range in Excel with its headers and paste the tab-separated cells. Format identifiers as text before copying to keep leading zeroes. |
| `jsonText` | Paste an array of objects, one object, or one object per line into the text field. In the JSON editor encode it as a string. |
| `googleSheet` | Spreadsheet ID or standard Google Sheets edit link with optional `#gid=123`. Use `sheetRange` for a range like `A1:F500` that includes headings. |
| `id` | A dataset ID or a `storeId/KEY` CSV record. Select the matching Apify resource in the appropriate read-only picker. |

Each paste is limited to 4,000,000 UTF-8 bytes. Use selected Apify storage for large inputs. Pasted data remains in the Actor input. Keep that input private. Normal shutdown removes temporary working copies. A forced stop can leave temporary files behind. For a single quick input, a supplier object containing only its ID and optional pricing details can supply the cost.

Use the same source formats inside `exclusions` for one-off checks. History, scheduled runs and age checks require a timestamped CRM export in Apify storage. A missing, stale or malformed required list blocks the comparison. If a lead has no usable key type in common with a required exclusion list, the Actor holds it for review. Use a fresh key-value store for a time-sensitive CSV export.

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

Dropping A would leave both leads. Dropping B would lose Nia, half of the eligible list. B's $9 spend buys one exclusive lead. A has no exclusives, so its cost per exclusive is undefined. The Actor fee at the listed rates for four scanned rows and two deliveries is **$0.000456**, separate from $21 in supplier spend.

Use matching periods and markets for cost comparisons. Shared leads count once in combined coverage. Unavailable prices, incompatible scopes or periods and zero denominators can leave costs blank. Use a new comparison with the remaining lists to evaluate multiple removals.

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

## Connect Google Sheets or a results webhook

### Connect Google Account

1. In **Google Sheets**, choose **Connect Google Account**. Select your saved Apify connection. For first-time setup, follow the steps below.
2. Use a Google Sheets file the connected account can open. If you opened an Excel workbook in the iPhone Sheets app, tap **⋯ → Share & export → Save as Google Sheets file**. In Google Drive, tap **⋯** beside the Google Sheets copy and choose **Copy link**. Keep sharing restricted. Paste the link into **Google Sheets URL or ID** and enter a range including the header, such as `A1:F13`. With a range and no tab ID, the saved connection reads the first visible tab. To select a different tab, use its link with `gid`. For several lists, put the links and ranges in **Suppliers** and **Exclusions**.
3. Choose **Preview field mappings**. Check the source count and email coverage before comparing. Leave both Advanced Google fields blank. A denied read stops the run. The Actor uses the selected connection for every linked Sheet in this run and never retries a failed connection publicly.

**First-time setup.** Register a Web application using the [Google Sheets setup instructions](https://developers.google.com/workspace/sheets/api/guides/configure-mcp-server). Personal mode works for the account creating the client. Enable the AI-powered agent option and set the redirect URI to `https://console.apify.com/oauth/mcp-proxy`. In [Apify settings](https://console.apify.com/settings/integrations), add a custom MCP server using `https://sheetsmcp.googleapis.com/mcp/v1`. Select **Your own OAuth client**. Enter the client ID and secret there only. Use Google’s [OAuth endpoints](https://developers.google.com/identity/protocols/oauth2/web-server), request the `spreadsheets.readonly` scope and restrict the connection to this Actor before authorizing. Verify the consent screen. That scope can read all Sheets available to the account, so choose an account with only the data you intend to make accessible. The Actor requests only `get_spreadsheet` and `get_values`. It cannot complete interactive approval prompts during a run. Reauthorize in Apify if prompted.

**Other options.** For an intentionally public spreadsheet, leave Google access blank. For manual private access, leave the picker empty and use the encrypted fields under **Advanced · Manual Google access**. Supply a short-lived read-only token in `googleAccessToken` and comma-separated IDs in `privateSheetIds`. Only those IDs use that token. Renew it yourself before it expires. Each response is limited to 16,000,000 bytes. Keep secrets out of ordinary fields, rows and support messages.

### Send a results webhook

**Webhook.** Enter a public HTTPS endpoint you control in `webhookUrl`, share a dedicated signing secret with your receiver via `webhookSecret`, then set `webhook` to true to confirm control and opt in. Verify `X-Lead-Audit-Signature` against `sha256=` plus the lowercase hexadecimal HMAC-SHA256 of the raw body using that secret. Compare in constant time and deduplicate on `Idempotency-Key`.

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

**Clean leads.** When a mapped text column has values in the batch, a lead without that value gets an empty string in the dataset and JSONL export. Blank cells have no entry in `fieldSources`. Unused columns can be absent. For a shared lead, `exclusiveTo` remains `null`.

**Excel navigation.** On Summary, select an underlined name in the **Workbook tab** column to open that sheet. Select the top title on any detail sheet to return to Summary. If the mobile preview ignores taps, download `REPORT.xlsx` from the run's default key-value store and open it in a spreadsheet app.

## Repeat deliveries and automate safely

Hosted history, callbacks that depend on history, daily groups and purge are disabled by default. The standard comparison works without them. In an enabled installation, initialize once on a manual comparison with `"history":{"scope":"acquisition","initialize":true}` and a unique `batchId`. Omit `initialize` thereafter. Use the same scope, entity and matching settings, and a fresh ID for each intended batch. A recognized completed batch returns a receipt. Reusing its ID with changed data can be rejected.

For upstream success integrations, select the completed run's dataset with read access. Bind `datasetId` to `{{resource.defaultDatasetId}}` and omit the manual batch ID. A repeated recognized callback does not deliver twice. For daily groups, stage one input per expected supplier and finalize after the UTC day closes. A waiting or staged result has no deliverable list.

**Before forwarding leads**, require Apify status `SUCCEEDED`, a matching `SUMMARY` for the same run with action `compare` or `finalize`, status `COMPLETE` and a positive `delivered` count equal to the dataset size. Process that run ID once. A notification alone is insufficient.

## Privacy and deletion

- Grant READ only to the required datasets and stores. Use separate accounts for clients requiring isolation. A history scope is a grouping label inside an account.
- Temporary comparison copies are separate from saved Actor inputs, tasks, outputs and billing receipts. Pasted values remain in input. Restrict access, delete saved inputs and run stores when no longer needed, and remove downloaded files and backups separately. Revoke Google access and rotate signing secrets when retiring connections.
- History uses keyed fingerprints with a default lifetime of 180 days. Staged snapshots include mapped values and retained custom fields. Finalization clears staged data. Cleanup removes expired history and eligible unclaimed stages after their retention periods. Unclaimed stages normally expire after seven days. Frozen batches stay available for reconciliation.
- Schedule `purge` for the same entity, scope and group when history is enabled. Expiration alone does not erase stored data. Deleting the shared history store and queue affects all workflows for the account and Actor. Resolve holds and retire all scopes first.

## Interrupted runs and support

Pause schedules and isolate partial results if a run fails, shows `HELD`, lacks a complete summary or has inconsistent counts. Preserve the run and its receipts. Avoid restarting or deleting evidence while charges are uncertain. Have the operator compare the original event counts, output ranges and manifest before authorizing any replacement. Automatic recovery of an interrupted paid delivery is unverified.

For help, contact the Actor owner privately with the run ID, build, action, status, event counts and a redacted error. Use a synthetic example to reproduce a problem. Omit customer rows, access links, keys and tokens.
