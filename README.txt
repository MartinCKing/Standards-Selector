STANDARDS SELECTOR — 17 REGULATORY AUTHORITY AUTOMATIONS (VALIDATION / PILOT PACK)

Includes individual Python launchers and workflow YAMLs for MDA (Malaysia), MHRA,
NMPA, HPRA, PMDA (Japan), HSA (Singapore), HKMDD (Hong Kong), MFDS (South Korea),
Health Canada, ANVISA, SFDA, CDSCO, TFDA, Medsafe, BfArM, ANSM and WHO.
AuthorityCatalogue.py is a shared required engine, not a separate workflow.
The MDA-Online workflow is intentionally additional; keep your existing MDA
saved-reference workflow and MDA.py unchanged.

INSTALL (GitHub Desktop)
1. Extract the archive. Copy automation/*.py into the existing automation folder.
2. Copy .github/workflows/*.yml into your existing .github/workflows folder.
3. Copy index.html and standards-search.js to the repository ROOT. This HTML is
   based on the most recent formatted index available in the local workspace,
   not a fresh pull of main. If you have edited it since then, merge the new
   Regulatory authorities optgroup and the updated script URL instead of overwriting.
   The JavaScript is based on the last All-Catalogue-Date-Updates release and
   retains its date sorting, export, and fast-load features.
4. Commit and push. No new CSV, Excel or SQLite file is supplied. The existing
   public.sqlite3 and search-index.json.gz remain the only publication targets.
5. GitHub Actions > select each country's workflow > Run workflow. The first
   run defaults to PREVIEW (publish unchecked). Download the extraction artifact
   and examine records.json and update-report.json. After reviewing a successful
   live run, select Publish on the manual workflow to commit valid new entries.
6. To enable automatic commits for scheduled runs AFTER validating the sources,
   go to Settings > Secrets and variables > Actions > Variables > New repository
   variable. Name: AUTHORITY_AUTO_PUBLISH; value: true. Until enabled, nightly
   workflows run extraction and validation only. Existing FDA_UPDATE_TOKEN
   repository secret is used for committing (Contents read/write required).
   Never paste credentials into Python, YAML, the browser or this archive.

SCHEDULE
Daily Swiss local time, staggered between 21:13 and 00:25, all within the
requested 21:00–05:00 window. See schedule.txt for per-authority timing and pages.
Europe/Zurich follows CET/CEST automatically. Uses the same shared queue as
your existing database workflows. GitHub delays or queued jobs may finish later
than 05:00; actual start and finish are not guaranteed. Manual runs can occur anytime.

WHAT THIS DOES / DOES NOT DO
This is an incremental, scoped catalogue monitor, initially focused on medical
device and IVD regulatory guidance as well as selected therapeutic product and
drug guidance from HSA and Health Canada. It is NOT an exhaustive catalogue of
every authority, every language, or every pharmaceutical/biotech publication.
The NMPA, PMDA and MFDS English sites are selective translated sources. The
ANVISA and ANSM listings retain original language. Some listings are only recent
pages or scoped sections (e.g. MFDS, TFDA, SFDA, BfArM and WHO); pagination and
coverage may need expanding after the first live test. A successful run confirms
only the configured pages and extracted metadata. It does not certify legal status.
Only directly listed document links are used, with a per-authority allowlist.
Dates are taken from a document's own listing or row; month precision remains
month precision, missing or ambiguous dates remain blank. No fabricated dates.
The designation uses YYYY-MM-DD | Guidance (or the official code, when found).
Records with explicit inactive, draft or non-guidance wording are excluded from
new imports. Earlier rows are retained, not deleted on partial listings or when
status is uncertain. Conflicting titles/links are reported for review. The script
does not download standard full text or bypass access restrictions. It throttles,
respects robots.txt and stops at HTTP 401/403/429. A blocked run produces a report
and no publishable database. A source-specific shape or pagination change may
require revising the corresponding Python config/engine.

MANUAL REFERENCE FALLBACK
If the official site opens interactively but refuses automated access, save the
public listing pages as HTML with permission. Each config gives ordered URLs.
Save as references/<workflow-slug>/page-1.html, page-2.html, etc. Then run that
workflow with Use reference checked, and publish only after verifying freshness.
Reference pages must be actual current official catalogues, not arbitrary HTML.
Scheduled runs never silently use an old saved reference.

TESTING / LIMITATIONS
TEST-RESULTS.txt reports local synthetic HTML fixture tests for every adapter
against a copy of an existing real Standards Selector SQLite database. The
tests verify date precision, explicit inactive exclusion, isolation of other
rows, gzip index consistency, repeat-run idempotence and blocked-run safety.
The test fixtures are deliberately synthetic, not a mirror of publisher HTML.
Live Python HTTP requests and GitHub pushes could not be tested because this
environment could not resolve multiple authority hostnames or github.com.
Web search confirmed the public catalogue URLs, but did not validate raw HTML
selectors, JS-rendered tabs, pagination completeness or GitHub runner egress.
Some sources, especially Hong Kong and ANSM, may require a manually saved page
or an adapter adjustment. No guarantee that the first scheduled run succeeds.
This is why preview is the default and unattended publishing requires opt-in.
No change has been made to your repository or live database by this archive.

To repeat local tests (with Python 3.12 and beautifulsoup4 installed):
  python tests/test_authorities.py --db public.sqlite3
