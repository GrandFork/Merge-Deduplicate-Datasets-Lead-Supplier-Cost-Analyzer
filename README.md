**Which supplier brought you leads you couldn't get from the other list?** Merge up to 20 lead lists, remove duplicates, exclude contacts already in your CRM and compare what you paid for each supplier's exclusive leads.

![The built-in demo turns 11 rows into three distinct leads. North provides Bea, South provides Nia and both provide Milo. Supplier spend is $21, or $7 per delivered lead.](https://raw.githubusercontent.com/GrandFork/lead-supplier-cost-analyzer/main/docs/assets/demo-overlap.png)

**[Download the demo Excel report](https://raw.githubusercontent.com/GrandFork/lead-supplier-cost-analyzer/main/docs/assets/demo-report.xlsx)** · [View the full field guide](https://github.com/GrandFork/lead-supplier-cost-analyzer/blob/main/docs/reference.md)

## Try the demo

Choose **Try the built-in demo** under **Action** and start the run with the default settings. You don't need a spreadsheet or a connected account. The demo uses fictional contacts and has no Actor event fees. Apify platform usage may apply.

Open **Clean leads → Supplier coverage**. Both lists include Milo, so he appears once with two supplier IDs. Only North supplied Bea. Only South supplied Nia.

| Supplier | Spend | Exclusive lead | Cost per exclusive lead |
| --- | ---: | --- | ---: |
| A · North | $12 | Bea | $12 |
| B · South | $9 | Nia | **$9** |

Both suppliers added one exclusive contact. **South cost $3 less for the same exclusive count.** Across the two lists, $21 in supplier spend bought three distinct leads at $7 each. Supplier spend is separate from the Actor fee.

### Where did the other eight rows go?

![The audit accounts for 11 rows. Three were delivered, three held for review, two duplicates, two CRM matches and one filtered out.](https://raw.githubusercontent.com/GrandFork/lead-supplier-cost-analyzer/main/docs/assets/demo-audit.png)

Open **Excel report → Audit** to check the reason for each row. Review holds keep uncertain matches out of your export. Correct the source data before comparing those records again.

## Compare your lists

1. **Preview the fields.** Select **Preview field mappings**. Paste CSV, JSON or Excel cells, upload an .xlsx file, or choose an Apify dataset or Google Sheet. Include headers. For multiple lists, add each under **Suppliers** with its own ID and spend in USD.
2. **Exclude existing leads.** Add a CRM export under **Exclusions**. For recurring lists, set a **Delivery history project** to skip previous deliveries for up to 180 days. Leave it blank for independent comparisons.
3. **Check the sample.** Open **Run results**. Look for missing match keys, unexpected filters and cost estimates. Preview reads up to 100 rows per source, delivers no leads and generates no Actor event fees. An estimate marked **Full count needed** requires a count of the entire list.
4. **Run the comparison.** Choose **Compare suppliers or clean one source**. Set a budget and start the run. Wait for Apify to show **SUCCEEDED** and the comparison summary to show **COMPLETE** before using the results.

> **Comparing suppliers fairly**
>
> Use lists from the same period and market. Exclusive share measures who supplied each delivered lead. To see how removing a supplier changes the result, compare again without that supplier. Keep matching and CRM settings the same and leave delivery history blank for both runs. Each comparison can incur fees.

### Choose your input

| Source | How to start |
| --- | --- |
| CSV, Excel cells or JSON | Paste a table with headers or a JSON array. Keep IDs with leading zeroes as text. |
| Excel workbook | Upload a values-only .xlsx file, select its store under **Supplier CSV and Excel stores** and choose the worksheet. The first visible tab is the default. |
| Apify dataset | Select a dataset you can read. For several suppliers, assign the appropriate dataset to each source. |
| Google Sheets | Select **Connect Google Account**, paste the Sheet link and choose a range that includes the header. Use a native Google Sheet for a connected read. |

[Input limits and column mappings](https://github.com/GrandFork/lead-supplier-cost-analyzer/blob/main/docs/reference.md#input-formats) · [Excel uploads](https://github.com/GrandFork/lead-supplier-cost-analyzer/blob/main/docs/reference.md#upload-excel-workbooks) · [Private Sheets setup](https://github.com/GrandFork/lead-supplier-cost-analyzer/blob/main/docs/reference.md#connect-google-account)

## Pricing

**No flat start fee.** A paid comparison has two event charges. Check the live price in Apify before starting. Apify platform usage may also apply.

| Event | USD per unit | Per 1,000 | What counts |
| --- | ---: | ---: | --- |
| `source-row` | $0.000010 | $0.01 | Each supplier row scanned, including duplicates, filtered rows and holds |
| `new-lead` | $0.000220 | $0.22 | Each lead written to the output dataset and read back for verification |

For 100,000 rows scanned and 80,000 leads delivered, the Actor fee is $1.00 + $17.60 = **$18.60**. If the same scan delivers no leads, the fee is **$1.00**.

CRM checks, delivery history, custom exports, Sheets delivery and notifications have no additional Actor events. Previously delivered leads suppressed by history incur only the scan fee.

**Set a spending limit.** Enter a dollar amount such as `"1.00"` in `maxChargeUsd`. The lower of this cap and your Apify run limit applies to Actor events. If the budget covers scanning but falls short of delivery, you can still pay for the scan. Each new comparison is a separate purchase.

**Check the actual charge.** Open `SUMMARY.charges` for this run's event counts and total. Simulated amounts are estimates.

## Excel report and exports

[![Demo Summary worksheet showing three leads from eleven rows, $21 spent and a $0 demo Actor fee. Download the six-tab Excel workbook.](https://raw.githubusercontent.com/GrandFork/lead-supplier-cost-analyzer/main/docs/assets/report-preview.png)](https://raw.githubusercontent.com/GrandFork/lead-supplier-cost-analyzer/main/docs/assets/demo-report.xlsx)

[**Download the sample workbook**](https://raw.githubusercontent.com/GrandFork/lead-supplier-cost-analyzer/main/docs/assets/demo-report.xlsx) and open any of its six tabs.

| Worksheet | Question it answers |
| --- | --- |
| **Summary** | What did I spend per delivered lead? |
| **Suppliers** | How much did each supplier cost per exclusive lead? |
| **Overlap** | Which pairs of suppliers delivered the same leads? |
| **Clean leads** | Who supplied each contact, and who was exclusive? |
| **Audit** | Which rows were filtered, held, excluded or merged? |
| **CRM matches** | Which keys matched an existing customer? |

For the full delivery, use the default dataset and CSV files. Excel detail tabs show up to 500 records each and can reach a size limit sooner. A single CRM row can match on several keys. The **Audit** tab counts source rows.

The `SUMMARY` record lists the available files. Look for `REPORT.xlsx`, `SUPPLIERS.csv`, `OVERLAP.csv`, `AUDIT-*.csv` and `CRM_MATCHES-*.csv`. [See every output and its limits](https://github.com/GrandFork/lead-supplier-cost-analyzer/blob/main/docs/reference.md#find-the-outputs).

## Lead matching

**Contacts** match by email and LinkedIn by default. **Companies** match by domain. **Individual locations** match by place ID. The Actor works with your lists. It doesn't search for new prospects, verify inboxes or contact leads.

| Option | When to use it |
| --- | --- |
| Exact matching | Use the default keys, or set `matchBy` to an ordered list that replaces them. Opt in to phone or shared custom IDs only when those identifiers are reliable across lists. |
| `smartMatching: "review"` | Hold likely duplicates for inspection when similar names and company details suggest a match. |
| `smartMatching: "auto"` | Allow unambiguous pairs that meet the extra identity and job title checks to merge. This rule can make mistakes. Check the audit. |
| Filters | Apply up to 50 conditions before matching. Filtered supplier rows still count toward scanning. |

A confirmed CRM match suppresses linked copies. A contact without a comparable key for a required exclusion list goes to review. For scheduled runs or delivery history, use timestamped CRM exports in Apify storage. The default CRM age limit for those checks is 48 hours.

Keep the same project ID, identity type, ordered keys, matching mode and retention period across recurring runs. Only one comparison can update a project at a time.

[Matching rules](https://github.com/GrandFork/lead-supplier-cost-analyzer/blob/main/docs/reference.md#choose-how-contacts-match) · [Filters and custom fields](https://github.com/GrandFork/lead-supplier-cost-analyzer/blob/main/docs/reference.md#filter-rows-and-retain-custom-fields) · [Repeat delivery rules](https://github.com/GrandFork/lead-supplier-cost-analyzer/blob/main/docs/reference.md#prevent-repeat-deliveries)

## API example

**Set `action` explicitly.** Use `{"action":"demo"}` by itself for the fictional demo. Use `"action":"preview"` to inspect mappings. Omitting `action` with valid data defaults to a potentially billable comparison.

### Compare two suppliers

This separate four-row example uses a shared customer ID, a CRM exclusion and a region filter. It runs a **paid comparison** at the listed event rates.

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

### Read the result

Ava appears in both lists, Bea matches the CRM and only supplier B provides Nia. Here are selected fields from the delivered dataset in JSON Lines format.

```jsonl
{"name":"Nia Shah","customId":"003","supplierIds":["B"],"exclusiveTo":"B"}
{"name":"Ava Lane","customId":"001","supplierIds":["A","B"],"exclusiveTo":null}
```

**Supplier spend** is $21 ÷ 2 = **$10.50** per delivered contact. B supplied one exclusive lead at $9. A's cost per exclusive lead is blank because A had none.

**Actor event fees** for four scanned rows and two deliveries total **$0.000480** at the rates above.

## Prepare a CSV for your CRM

Choose the fields, rename headers, add lookup tables and calculations, and sort the rows before export. The clean dataset stays intact. The Actor does not write directly to your CRM.

This paid example looks up the account owner by email domain and calculates an order estimate. Ava's three units at $12.50 each produce **$37.50**. Nia's missing lookup leaves the owner and estimate blank.

```json
{
  "action": "compare",
  "csvText": "name,email,Units\nAva Lane,ava@north.test,3\nNia Shah,nia@west.test,2\n",
  "export": {
    "columns": [
      "name",
      {"field": "email", "as": "Work email"},
      {"field": "owner", "as": "Account owner"},
      {"field": "total", "as": "Estimated USD"}
    ],
    "calculated": [
      {"name": "site", "op": "domain", "args": ["email"]},
      {"name": "total", "op": "multiply", "args": ["custom.Units", "rate"]}
    ],
    "lookups": [{
      "field": "site",
      "key": "host",
      "rows": [{"host": "north.test", "rep": "Lee", "price": 12.5}],
      "select": {"rep": "owner", "price": "rate"}
    }],
    "sort": [{"field": "total", "direction": "desc", "numeric": true}, {"field": "name"}]
  }
}
```

Download `EXPORT.csv` or the numbered parts listed in `SUMMARY`. Each file includes a header. [See the column, calculation, lookup and size rules](https://github.com/GrandFork/lead-supplier-cost-analyzer/blob/main/docs/reference.md#prepare-a-csv-for-your-crm).

## Google Sheets and webhooks

### Send results to Google Sheets

Use a dedicated destination spreadsheet and grant its service account **Editor** access only to that file. Enter the destination and key in the encrypted output fields. The saved Google input connection stays read-only.

A successful export creates a new tab for that run. Check `SHEETS_EXPORT` for the receipt. A failed transfer leaves the Apify delivery, fees and history intact. Use the existing dataset or CSV to recover the rows. [Set up Sheets export](https://github.com/GrandFork/lead-supplier-cost-analyzer/blob/main/docs/reference.md#send-results-to-google-sheets).

### Notify another system

Enable the webhook with an HTTPS endpoint you control and a dedicated signing secret. The completion message contains run details and counts without contact rows. Verify the signature and deduplicate by the idempotency key. Check the `WEBHOOK` receipt. There are no automatic retries. [Verify webhook deliveries](https://github.com/GrandFork/lead-supplier-cost-analyzer/blob/main/docs/reference.md#send-a-results-webhook).

For downstream jobs, require a successful comparison with `SUMMARY.status` equal to `COMPLETE`. Check that `delivered` matches the dataset size, skip empty results and process each run ID once.

## Troubleshooting and privacy

**The run says HELD or the summary is missing.** Pause scheduled retries. Partial data and charges can exist even when `delivered` is zero. Compare `verifiedDatasetRows`, `confirmedCharges` and Apify event counts before starting again. Keep the original run for investigation.

**A column or row failed.** Check `SUMMARY.message` for the source and row. Match the original column header exactly and keep empty CSV cells in place. [See common fixes](https://github.com/GrandFork/lead-supplier-cost-analyzer/blob/main/docs/reference.md#upload-excel-workbooks).

**Keep customer lists private.** Pasted data remains in the run input. Limit access to the sources, saved tasks, inputs and exports you need. Remove unused data and disconnect credentials you no longer use.

For a general question, use the Actor's **Issues** tab with a fictional example. Keep contact details, private URLs, run IDs, logs and credentials out of public posts. For account or billing questions, [contact Apify support privately](https://apify.com/contact).
