# ShowTimes dual-mode redesign — finish review

Date: 2026-10-14

Disposition: **ship**, from an independent finish reviewer.

The five design contract sections (THESIS, OWN-WORLD, STORY, FIRST VIEWPORT,
FORM) pass. Desktop and mobile views were examined. An initial mobile
full-page screenshot crop was resolved with viewport captures; the layout
has no document-level horizontal overflow. The task strip intentionally scrolls.

Evidence: `focus-desktop.png`, `overview-desktop.png`,
`focus-mobile-viewport.png`, `overview-mobile-viewport.png`, and the full-page
mobile captures for below-fold content. `live-focus.png` shows the deployed
local console. All ticket activity in interaction tests used the mock fixture.

Verification: full pytest 1343 passed; UI regression suite 27 passed;
Ruff, compileall, and git diff --check passed. The design detector's only
findings were 11px text, changed to 12px before final captures.

The live console responds on 127.0.0.1:5050 with the new stylesheet and
both modes. All four existing jobs are idle. No ticket worker was started,
no Discord notification sent, and no order or payment action performed.
The temporary mock preview on port 5051 was stopped after verification.
