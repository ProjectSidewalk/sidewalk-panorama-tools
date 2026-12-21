---
paths:
  - "sidewalk_panorama_tools/review_sheet.py"
  - "sidewalk_panorama_tools/_review_sheet/**"
  - "tests/test_review_sheet*.py"
  - "tests/fixtures/review_sheet/**"
  - "docs/review-sheet.md"
---
# The review-sheet module: `sidewalk_panorama_tools.review_sheet` and `_review_sheet/`

Loaded by Claude Code when a file matching the globs above is read. The repo-wide guidance is `CLAUDE.md` at the repo root; the package's release rules are `.claude/rules/package.md`. `docs/review-sheet.md` is the consumer-facing page.

**What it is.** The rating-page builder, moved from sidewalk-auto-labeler `scripts/review_sheet.py` at `43debb8` (#276). `review_sheet.py` builds one self-contained HTML page; `_review_sheet/` holds the page template, the page's JavaScript (`review_sheet.js`) and Project Sidewalk's `PanoImageAdjustments.js` (vendored unchanged under a two-line header; `test_vendored_adjustments_are_ps_bytes` pins it). They are package data, not a package: no `__init__.py`, three `package-data` globs in `pyproject.toml` (they do not cross a `/`), read with `_asset()` through `importlib.resources` one `/` at a time (a multi-argument `joinpath` fails on 3.9 zip imports). setuptools warns that `_review_sheet` is "absent from the packages configuration": expected, it is data. Issue numbers in the module's comments and tests are sidewalk-auto-labeler's unless they say otherwise.

- **The move is pinned to its source.** `tests/test_review_sheet_package.py` checks the vendored script's git blob id against the literal for `43debb8` (the template and the module script have changed since; the golden comparison holds the rest), and builds `tests/fixtures/review_sheet/golden/`'s pages and compares them outside the module's own script (`golden_compare.py`: an added config key goes in its `ADDED_CONFIG_KEYS`, a deliberate change to the template or the generated markup in its `EDITS`, each with its reason); the CI wheel step runs the same comparison on pages built from the installed wheel. Rebuild the golden pages only with `make_golden.py` from the source repo's files (`git show 43debb8:scripts/<name>`), never from this repo's copy: a fixture built from the moved files cannot confirm the move. `.gitattributes` keeps git from normalising both trees.
- **The storage keys never change** (`test_storage_keys_are_pinned`): a new key shape or items hash starts every part-rated page empty. A new kind of stored data gets its own key outside `reviewsheet:<sheet>:`, or `rsOrphans` offers it as earlier work.
- **Timing never touches a verdict.** It has its own key (`reviewsheet-time:`), its own merge (idempotent and commutative; min of first times, max of counts) and its own save, which never throws and never banners; a rating commits and announces the verdict first and runs the timing step after it inside a try (`rsVerdictThenTiming`). Nothing in `rsApply`, `rsQueue`, `rsUndo*`, `rsCarryOver` or `rsCommit` reads it.
- **The JavaScript is tested under node**, as pure functions exported at the bottom of `review_sheet.js`; there is no DOM stub. Put logic in a pure exported function and keep `rsMount` to wiring. The wiring itself is checked in headless Chrome by `tests/test_review_sheet_browser.py` (it skips without Chrome locally, fails under CI); a new wiring requirement gets a step and an assertion there. Without node the tests skip locally and fail under CI (`CI` set); both CI workflows install node 24.
- **No people's names, private deployments or user ids** in the module, its tests or its fixtures (this repo is public): a rater is `rater1`. The one exception is the golden pages, which are `43debb8`'s own output and keep its bytes, comments included. Say "masked", never "blind", for a rating that hides an answer.
- **Accessibility is part of the contract**: every image has alt text, every control is keyboard reachable with a visible focus, state is never colour alone, and motion respects `prefers-reduced-motion`.
