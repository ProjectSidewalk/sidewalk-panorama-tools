"""Compares a review-sheet page built now with a golden page built by sidewalk-auto-labeler 43debb8 (#276).

The module's own script (review_sheet.js) has changed since the move, so the comparison leaves it out and holds
everything else to the golden bytes: the template, every card's markup, the vendored image-adjustment script and
the page config. The config may only gain the keys in ADDED_CONFIG_KEYS, appended after the golden config's own
text, which must stay byte for byte (its key order and escaping included); every key the golden page has must keep
its value. tests/test_review_sheet_package.py and the CI wheel step both call check(), so the two cannot drift apart.
"""
import json
import re

# Config keys added since 43debb8, each with the commit of #276 that added it.
ADDED_CONFIG_KEYS = ('exportFields',)   # commit 3: the ground-truth export's rubric, bind hash, count, builder
# Deliberate changes outside the module script since 43debb8, as (old, new) replacements on the golden page. Commit 4:
# the lockout cue's CSS rule, the Back to last rated button beside Undo, and its key in the keys help. 1.6.1: a photo's
# number sits above its photo, not over it (a CSS rule; a card with one photo also loses its number, but neither golden
# page has such a card). Nothing else in the template or the generated markup changed: a sheet's cards and verdict
# buttons are byte for byte 43debb8's.
EDITS = (
    ('    button[aria-pressed="false"] { border: 2px solid #888; background: #f7f7f7; }\n',
     '    button[aria-pressed="false"] { border: 2px solid #888; background: #f7f7f7; }\n'
     '    /* The verdict-input lockout (rsLockView): a press now would be dropped. Faded, and dashed so it is not colour'
     ' alone. */\n'
     '    button[data-verdict].rs-locked { opacity: .55; border-style: dashed; cursor: progress; transition: opacity .1s; }\n'),
    ('disabled>Undo <kbd>Ctrl+Z</kbd></button>\n',
     'disabled>Undo <kbd>Ctrl+Z</kbd></button>\n'
     '    <button type="button" id="rs-back" aria-keyshortcuts="B" title="Go back to the card you rated last; again to go'
     ' further back (b)" disabled>Back to last rated <kbd>b</kbd></button>\n'),
    ('<kbd>n</kbd> goes to the next undecided card. In the zoom view',
     '<kbd>n</kbd> goes to the next undecided card, and <kbd>b</kbd> (or Back to last rated) back to the card you rated'
     ' last; again, further back. In the zoom view'),
    ('    .rs-badge { position: absolute; z-index: 2; top: .3rem; left: .3rem; min-width: 1.6rem; padding: .05rem .35rem;\n',
     '    /* A photo\'s number, on its own line above the photo: over it, it would hide what the photo shows there. */\n'
     '    .rs-badge { display: block; width: fit-content; margin: 0 0 .2rem; min-width: 1.6rem; padding: .05rem .35rem;\n'),
)

_SCRIPT = re.compile(r'<script>\n(.*?)</script>', re.S)
_MOUNT = re.compile(r'rsMount\((.*)\);\n\Z', re.S)


def parts(page, raw=False):
    """(frame, config): the page with its module script and config replaced by placeholders, and the config
    (parsed, or with raw=True its text as the page has it)."""
    scripts = list(_SCRIPT.finditer(page))
    if len(scripts) != 3:
        raise ValueError(f'expected 3 inline scripts (vendor, module, mount), found {len(scripts)}')
    _, module, mount = scripts
    m = _MOUNT.match(mount.group(1))
    if not m:
        raise ValueError('the third script is not rsMount(<config>);')
    frame = (page[:module.start(1)] + '__MODULE_SCRIPT__' + page[module.end(1):mount.start(1)] + '__CONFIG__'
             + page[mount.end(1):])
    return frame, (m.group(1) if raw else json.loads(m.group(1)))


def check(page, golden, added_config_keys=ADDED_CONFIG_KEYS, edits=EDITS):
    """Problems found comparing page with golden (both str), outside the module script; [] when they match.

    edits: (old, new) pairs applied to the golden page's frame first, each of which must occur exactly once:
    the deliberate changes to the template and the generated markup since 43debb8, listed where they are made.
    """
    frame, config = parts(page)
    gframe, gconfig = parts(golden)
    problems = []
    for old, new in edits:
        if gframe.count(old) != 1:
            problems.append(f'edit {old[:60]!r} occurs {gframe.count(old)} times in the golden page, not once')
        gframe = gframe.replace(old, new)
    if frame != gframe:
        i = next((i for i, (a, b) in enumerate(zip(frame, gframe)) if a != b), min(len(frame), len(gframe)))
        problems.append(f'the page outside the module script differs at character {i}: '
                        f'{frame[max(0, i - 60):i + 60]!r} vs {gframe[max(0, i - 60):i + 60]!r}')
    extra = sorted(set(config) - set(gconfig) - set(added_config_keys))
    if extra:
        problems.append(f'config keys not in the golden page and not declared as added: {extra}')
    missing = sorted(set(gconfig) - set(config))
    if missing:
        problems.append(f'config keys the golden page has and this page lost: {missing}')
    changed = sorted(k for k in set(gconfig) & set(config) if gconfig[k] != config[k])
    if changed:
        problems.append(f'config values that changed: {changed}')
    # The added keys come last (review 1 nit), so the golden config's own text is a byte prefix of this one's.
    text, gtext = parts(page, raw=True)[1], parts(golden, raw=True)[1]
    if not (gtext.endswith('}') and text.startswith(gtext[:-1])
            and (text == gtext or text[len(gtext) - 1:].startswith(', "'))):
        problems.append('the config text is not the golden config text with keys appended')
    return problems
