CSA reference automation
========================

Upload these two files to their matching GitHub paths:
  automation/CSA.py
  .github/workflows/csa-catalogue.yml

Keep CSA-capture.html locally and open it in Edge.
Drag Capture CSA page to your favourites bar.
Open the official CSA Health Care and Well-being catalogue. Select only Active, 
100 items per page, do not select Show Newest Editions Only.
Click the bookmark on each page in sequence, waiting for each result.
The final click downloads CSA-reference.json. Upload it to the repository ROOT.

Run CSA catalogue update first with both options unchecked for preview.
If large legacy removals are reported, inspect proposed-changes.json and
legacy-not-in-current-scope.json. Only check replace_scope if you agree that
CSA Health Care and Well-being should replace the old wider shop catalogue.
Check publish on the manual run to commit and approve subsequent scheduled commits.
The nightly job runs at 01:22 Swiss time; it compares the latest supplied reference
with SQLite. It does not contact the CSA website (which returned HTTP 403).
A missing, incomplete or older-than-seven-days reference blocks all updates.
Absence from the active catalogue is not proof of withdrawal; the report labels
such records as absent from scope. Other source rows are not modified.
A local page capture is a manually supplied snapshot, not a live completeness guarantee.

CSA-capture.js is the readable source of the bookmarklet; no upload is required.
