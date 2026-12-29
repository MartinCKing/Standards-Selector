STANDARDS & GUIDANCE SELECTOR — ISO DROPDOWN UPDATE

Replace these four files in your existing Standards-Selector repository root,
keeping their names exactly:
  index.html
  standards-search.js
  progressive-loader.js
  catalogue-worker.js

No separate HTML page, replacement database, CSS, admin change or GitHub token
is required. Existing branding, navigation buttons, column widths, continuous
scrolling, search, selection, CSV/Excel/JSON export and abstract toggle remain.

The Group menu now contains two ISO choices:
  ISO Lifescience: existing focused database (public.sqlite3), retaining the
                   existing ISO group filter and old dropdownwindow=ISO links.
  ISO Full:        independently generated iso-full.sqlite3, with its own
                   iso-full-search-index.json.gz fast-load index and cache.

The complete ISO files must first be published by the ISO GitHub Action.
Until publication, selecting ISO Full shows a helpful availability message;
other catalogue groups continue to work. The initial visit does not request
the full ISO files. Switching groups cancels any outdated pending load. Row
selections are maintained separately per database; exports use the active one.
Clear filters stays in ISO Full when it is selected.

Direct links:
  https://martincking.github.io/Standards-Selector/?dropdownwindow=ISO
  https://martincking.github.io/Standards-Selector/?dropdownwindow=ISO-FULL

ISO Full displays the upstream ISO snapshot date, and identifies Relaton as
the source when that snapshot was used. The attribution link uses the existing
ISO-OPEN-DATA-ATTRIBUTION.txt file from the automation package.

Commit these four files together and refresh the published site after GitHub
Pages deploys. Do not upload the README or test data. Local code validation and
simulated switching tests passed; the live browser test could not reach the
local test server, so verify both dropdown choices after deployment.

COPILOT LINK UPDATE
The Copilot column now opens QA-RA AI Validation using its q= parameter.
The URL-encoded query combines each record designation and title.
If the previous ISO dropdown update is installed, only index.html and
standards-search.js need replacing. Both SQL files and admin remain untouched.
