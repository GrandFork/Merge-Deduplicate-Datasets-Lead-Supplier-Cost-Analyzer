# Releasing the private Actor

Every release must pass the complete regression suite before the Actor image can be produced. This applies to code, schema, dependency and listing changes. The GitHub branch that feeds Apify is `release/actor-0.3-pilot`. The build uses the final Dockerfile stage, `runtime`. Do not publish an intermediate stage or point an Actor at an unchecked build.

## Before updating the release branch

From a clean checkout with Python 3.12 and uv, run the same check as the image build.

```sh
uv sync --locked --group dev
.venv/bin/python checks/release.py
```

The command runs all discovered tests, including new ones. A missing required case, a skip, deselection, expected failure, unexpected pass, collection error, or failing test blocks release. The baseline contains 1,379 individually named cases.  18 cases cover nullable pricing metadata, conflicting platform charges and safe startup diagnostics. These include the 54 audit tests and 223 cases for Excel files, project history, custom columns, calculated fields, joins and Sheets output. Passing a filtered selection is insufficient. Tests use fictional data, mocked service calls and temporary local files. They need no customer credentials. Keep real inputs out of fixtures and build logs.

To review changes to the list of tests, collect identifiers and compare them with the baseline.

```sh
.venv/bin/python -m pytest --collect-only -q tests > /tmp/actor-collected.txt
grep '^tests/.*::' /tmp/actor-collected.txt | LC_ALL=C sort > /tmp/actor-cases.txt
diff -u checks/required-tests.txt /tmp/actor-cases.txt
```

Include new cases in the baseline when adding coverage. Review any rename or replacement against the behavior it protects. Do not drop a failing case, lower the minimum, or convert it to a skip. Keep the baseline and corresponding tests in the same revision. Run the release command again after any changes.

## Verify the build

1. Confirm the intended commit and the private Actor in Apify. Check the build log for the cloned commit, the regression result or a reused successful layer for identical inputs, and the successful final image. A failed build requires a fix and a full rebuild.
2. The regression stage installs development dependencies and runs with the same unprivileged user as the Actor. The runtime depends on its success marker and inherits production dependencies only. The verification files stay out of the runtime image.
3. Keep launch decisions separate. A successful build gives no evidence of settled charges or live access across buyer accounts. Use the owner checklist before any pricing or publication change.
