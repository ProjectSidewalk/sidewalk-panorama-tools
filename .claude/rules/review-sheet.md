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

- **The move is pinned to its source.** `tests/test_review_sheet_package.py` checks the shipped assets' git blob ids against the literals for `43debb8`, and builds `tests/fixtures/review_sheet/golden/`'s pages and compares bytes; the CI wheel step builds the same pages from the installed wheel. Rebuild the golden pages only with `make_golden.py` from the source repo's files (`git show 43debb8:scripts/<name>`), never from this repo's copy: a fixture built from the moved files cannot confirm the move. `.gitattributes` keeps git from normalising both trees.
- **The storage keys never change** (`test_storage_keys_are_pinned`): a new key shape or items hash starts every part-rated page empty. A new kind of stored data gets its own key outside `reviewsheet:<sheet>:`, or `rsOrphans` offers it as earlier work.
- **The JavaScript is tested under node**, as pure functions exported at the bottom of `review_sheet.js`; there is no DOM stub. Put logic in a pure exported function and keep `rsMount` to wiring. Without node the tests skip locally and fail under CI (`CI` set); both CI workflows install node 24.
- **No people's names, private deployments or user ids** in the module, its tests or its fixtures (this repo is public): a rater is `rater1`. Say "masked", never "blind", for a rating that hides an answer.
- **Accessibility is part of the contract**: every image has alt text, every control is keyboard reachable with a visible focus, state is never colour alone, and motion respects `prefers-reduced-motion`.
