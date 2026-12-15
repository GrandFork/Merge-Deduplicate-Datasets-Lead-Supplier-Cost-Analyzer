# Releasing Lead Supplier Cost Analyzer

Every release must pass the complete regression suite before the Actor image can be produced. This applies to code, schema, dependency and listing changes. Apify builds the Actor from `main`. The build uses the final Dockerfile stage, `runtime`. Do not publish an intermediate stage or point an Actor at an unchecked build.

## Version numbers

- The software release is tagged on GitHub with the version from `pyproject.toml`, for example `v0.3.0`.
- The Apify Console builds the `0.0` line from `main` and assigns the `latest` tag to the newest successful build. A build such as `0.0.27` identifies one image. A Git tag and an Apify build number have different meanings.
- The Apify integration uses the Console source settings. Keep the version and build tag in `.actor/actor.json` aligned. Publish through the Git integration. The short local project name is different from the Store slug.
- For breaking input or output changes, prepare a separate [Apify version and tag](https://docs.apify.com/actors/development/version-public-actors) and document the migration before changing the default.

## Before updating `main`

Use a short-lived branch and a pull request targeting `main`. Review the diff and wait for **Release checks** to pass. GitHub deletes a merged branch automatically. The Docker build runs the same test suite independently.

The Store reads `README.md`. GitHub displays `.github/README.md`. Keep both pages consistent with the [field reference](docs/reference.md) and the prices in the input form. When demo behavior changes, regenerate the example workbook and diagrams from the fictional demo.

From a clean checkout with Python 3.12 and uv, run the same check as the image build.

```sh
uv sync --locked --group dev
.venv/bin/python checks/release.py
```

The command runs all discovered tests, including new ones. A missing required case, a skip, deselection, expected failure, unexpected pass, collection error, or failing test blocks release. The baseline contains 1,379 individually named cases. 18 cases cover nullable pricing metadata, conflicting platform charges and safe startup diagnostics. These include the 54 audit tests and 223 cases for Excel files, project history, custom columns, calculated fields, joins and Sheets output. Passing a filtered selection is insufficient. Tests use fictional data, mocked service calls and temporary local files. They need no customer credentials. Keep real inputs out of fixtures and build logs.

To review changes to the list of tests, collect identifiers and compare them with the baseline.

```sh
.venv/bin/python -m pytest --collect-only -q tests > /tmp/actor-collected.txt
grep '^tests/.*::' /tmp/actor-collected.txt | LC_ALL=C sort > /tmp/actor-cases.txt
diff -u checks/required-tests.txt /tmp/actor-cases.txt
```

Include new cases in the baseline when adding coverage. Review any rename or replacement against the behavior it protects. Do not drop a failing case, lower the minimum, or convert it to a skip. Keep the baseline and corresponding tests in the same revision. Run the release command again after any changes.

## Verify the build

1. Confirm that the Git commit in Apify matches the intended revision on `main`. Check the build log for the cloned commit, the regression result or a reused successful layer for identical inputs, and the successful final image. A failed build requires a fix and a full rebuild.
2. The regression stage installs development dependencies and runs with the same unprivileged user as the Actor. The runtime depends on its success marker and inherits production dependencies only. The verification files stay out of the runtime image.
3. Check the public Store page and the GitHub overview, including images and the demo workbook link. Confirm the same commit passed GitHub Actions.
4. Tag the verified commit and publish release notes listing the full Git commit, Apify build number, release date and any changes to inputs, outputs or prices. Update [the changelog](CHANGELOG.md) with each software release.

## Roll back a release

Identify the previous working commit and Apify build in the release notes. Revert the faulty change on a new branch, run the release checks, and merge the rollback through a pull request. Confirm the new Apify build used the revert commit and succeeded. Keep the original history intact.

For a delivery or billing incident, pause affected schedules while investigating. Reconcile previous deliveries and charges before retrying any run. Rolling back code does not undo data writes or billing events.
