# AGENTS.md

Rules for AI agents (Claude Code and similar) working in `dc311-data`. They are hard rules. Follow them unless Kyle overrides one in the current task.

## The repo

This is a Python pipeline (`pipeline/*.py`) that pulls DC 311 service requests from DC's public ArcGIS service. It builds the dashboards and JSON that other sites read, including the rat data the abatement site uses. The weekly GitHub Actions workflow `.github/workflows/refresh.yml` runs the full pull and deploys to Pages. Unit tests: `python -m unittest discover -s pipeline -p 'test_*.py'`.

## Never run bulk downloads from DC's ArcGIS to "test" a change

**What counts.** These scripts can download a whole year or more of 311 records from DC's ArcGIS service. That is hundreds of thousands of rows and tens of minutes per year:
- `fetch.py`
- `refresh_submission.py`, whenever a checkpoint is stale or its live count has moved (it usually has)
- `smd.py`, `rats.py`, `categories.py`, `anomaly.py`, `enrich_sources.py`
- any call to `fetch_year_records` / `fetch_year_all`

**Why.**
- **It wastes time.** CI re-downloads the current year on every run anyway, so a local pull produces nothing the real run can reuse.
- **It can get us flagged for abuse.** DC's ArcGIS is a shared public service, and repeated full-year pulls from one IP look like scraping. A block there would break the weekly refresh for every downstream site.

On 2026-12-08 an agent ran `refresh_submission.py` locally to "test" a one-line fix. It downloaded all of 2026 (42 minutes), threw the result away, and then the real workflow downloaded it again.

**Do this instead:**
1. **Unit-test the logic with ArcGIS stubbed.** Patch `arcgis_client.get` (see `pipeline/test_arcgis_client.py`) and inject dates and counts. That takes seconds.
2. **Check live state only with metadata and count queries.** That means the service's layer list (`f=json`) or `returnCountOnly=true`. They return in under a second, so they're fine to run.
3. **Run code paths against committed checkpoints** (`data/raw/_all_<year>.csv`), with no network.
4. **The end-to-end test is the workflow itself:** `gh workflow run refresh.yml --ref main`, after the PR is merged and only when Kyle asks for a refresh. Never run a full pull locally as well.

**If you truly need live rows locally,** stop and ask Kyle first. Say how many rows and roughly how long it will take, and pull the smallest slice that answers the question: one month, a `where` clause, or `resultRecordCount`.

## Workflow

- Work in a git worktree off `origin/main` (`~/github/dc311-data.worktrees/<topic>`), never on `main`.
- Every change reaches `main` through a PR. Commits must be signed.
- Merging and manually running the refresh workflow (which deploys the public site) both need Kyle's explicit go-ahead.
