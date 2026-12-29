FAST LOAD VERSION: Read FAST-LOAD-INSTRUCTIONS.txt first; its publishing ZIP instructions supersede the single-file download procedure below.

STANDARDS SELECTOR — SQLITE / GITHUB PAGES

1. Unzip this archive. Keep the vendor folder intact. Upload the CONTENTS of the extracted folder to the root of your existing Standards-Selector GitHub repository, replacing matching files. Commit the changes to the branch used by GitHub Pages. You do not have to delete your old CSV files; this version no longer reads them. Existing unrelated files can remain.
2. Wait for GitHub Pages to deploy, then open https://martincking.github.io/Standards-Selector/ and refresh (Ctrl+F5).
3. The existing links still work, for example:
   https://martincking.github.io/Standards-Selector/?dropdownwindow=ISO&designation=14971&title=&abstract=
   Search exact words or phrases, use * as a wildcard, select a group, and scroll. Use Rank all results for the old relevance-ranking behavior. With it turned off, only matching rows appear. Click a row/checkbox to select it; Show selected displays those records. Export Excel/JSON returns the entire matching selection, not only rendered rows.

ADMINISTRATION
Open https://martincking.github.io/Standards-Selector/admin.html
- The published SQLite file opens automatically. Alternatively open a locally saved SQLite file using Open saved database.
- Import CSV or XLSX (multiple compatible sheets are supported). Standard headers: ASD Acronym, Designation, Title of Standard, Abstract, Link, Source (optional). ISO Standard Number / Title / Link also works. Invalid rows are reported. Preview then Apply import. Existing exact records are skipped, but distinct records/editions are kept. To change existing data, browse/search and use Edit or Delete.
- Download public.sqlite3. Check the filename: browsers may append (1) if a same-named file already exists. Upload the downloaded file under precisely public.sqlite3 and commit it. A successful browser download is NOT a GitHub commit. GitHub Pages is read-only for visitors; only users with repository write access can publish. The admin page itself is not password protected and does not need a GitHub token; it merely edits a local browser copy.
- For a later import, start from the latest published database or your latest saved copy. Edits are not persisted automatically across browser refreshes. Download backups before leaving.

LOCAL TESTING
Windows: double-click START-LOCAL.cmd (requires Python 3). Open http://localhost:8766/ or /admin.html. If the port is already occupied, use another port. You can also run `python -m http.server 8766` from the folder. Do not open index.html by double-clicking it; browsers may block SQLite fetches over file://.

MIGRATION
The database contains 14,211 rows from the 30 CSV files used by the original main page. All records, including repeated URLs and different versions, were retained. Standards_ISO.csv had a different header (Standard Number, Title, Link); these 2,178 records were mapped to the ISO acronym and designation/title/link. Guidance_Team-NB.csv used Windows-1252, decoded accordingly. MEDDEV_Guidance.csv was not loaded by the old public page, so it was not added separately. The PDF checker now looks up designations in the same SQLite file instead of CSVs; PDF.js still uses the original external CDN. The rewritten main and admin search pages need no external script CDN and do not load the original analytics tags. No live repository changes were made.

VALIDATION
SQLite integrity check passed. SQL.js can read the 14,211 records, export an edited snapshot and reopen it. ISO 14971 search returned 7 matches; wildcard, CSV parsing and XLSX structure checked. Live browser interaction for the local page was not authorized, so GUI/admin import and PDF extraction were not fully end-to-end tested.
