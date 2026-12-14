# Lead Supplier Cost Analyzer

Private evaluation · v0.1.0

Compare up to 20 lead suppliers, remove duplicate identities, exclude existing CRM contacts and measure cost per new lead. Use synthetic data for private testing. The Actor simulates its own fees. Apify platform usage may still apply.

## Deploy

Keep all six items at the repository root, including the hidden `.actor` folder. Set the Actor to private, use Limited permissions and restricted storage, and leave paid pricing and automatic integrations disabled. The default memory is 2,048 MB.

## First test

1. Choose **Preview field mappings** and **Contacts**.
2. Select a test dataset under **Single source or upstream dataset**. For CSV files, choose **Supplier CSV stores** instead and specify the matching store ID and record key under **Suppliers**.
3. Start the run. Check the run’s default key-value store for the `SUMMARY` record. A preview returns `PREVIEW` with zero deliveries.
4. With the same input, choose **Compare suppliers or clean one source**. Verify a successful run and a `COMPLETE` summary before using the results.

The default dataset contains the clean leads. The run’s key-value store contains the summary, supplier costs, overlap and audit files.

The separate private test guide provides synthetic CSV files and complete sample inputs. Leave `LEAD_AUDIT_PRIVATE_STATE` unset for its first four tests. The optional history sequence needs a separate private test scope and that variable set to `1`.

The development archive contains the automated test suite, local demo and benchmarks.
