# Field 20 after the #227 deploy, and #178's thresholds against the fleet: nothing raises toward the alarm

2026-12-08. For [#230](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/230) (re-read `log.csv`
field 20 after the photosphere deploy) and the measurement step of
[#178](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/178) (the `images-no-success` floor of 10
raises and its 60 s mean-raise gate). The plan is the one agreed on #230
([comment](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/230#issuecomment-7536491690)); its
section numbers are cited below as "section N".

## The question

[`reports/2026-11-05-field20-fleet-raisers.md`](2026-11-05-field20-fleet-raisers.md) sized the analyzer's
steady-raisers rule (rule 11: field 20 at least 3 on each of 7 calendar nights) over 25 nights in which every
steady raiser was a fixable fault, mostly `CAoS` user photospheres the legacy cbk endpoint refuses. It predicted
that once [#227](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/pull/227) fetched those from the photo
host, field 20 would fall to 0 in the seven GSV cities, and that whatever still raised would be the population the
floor is really for. The same deploy carried #178's step 1: each raise's `scrape.log` ERROR line ends
`(after S s)`, the first durable per-raise duration, which is what the 60 s gate was waiting for. So this read
asks three things (section 5):

1. Does a photo-host set make rule 11 warn nightly?
2. Does any other set appear, and at what size?
3. What does a raise cost in seconds?

## What the read found

* **Nothing raised toward the alarm.** In the decision window (nights 2026-11-18 to 2026-12-07, 13 of them with a
  known field 20), every raise in every city was a **photo-host answer**: a photosphere the photo host answered 404.
  `images-no-success` sets those aside (`gsv.is_photo_host_answer`, from b038dea), so not one run had an alarm raise,
  and none was quiet with nothing answered. The context nights (11-05 to 11-15) hold none either: every raise there
  was a photo-host answer too.
* **#227's prediction held for the cbk refusals.** No raise line in the window is a cbk refusal, and none of the
  11-05 study's multi-pano sets (276, 16, 15, 10 and 4 a night) raises any more. What is left is photo-host 404s:
  **seattle-wa's 13 AF1Qip photospheres every night**, **taichung-tw's one**, and a few CIHM and CIAB ids raising
  for a night or two in chicago-il, st-louis-mo and sao-paulo-brazil.
* **seattle-wa's 13 make rule 11 warn every night once 7 known nights pass** (it fired 11-29 to 12-01), as the plan
  expected. The rule is doing what it says, on a set `images-no-success` no longer sees.
* **A photo-host answer costs 0.2 s** (median and p90, 230 lines over both hosts; at most 12.2 s). There is no slow
  perennial raiser to size the gate above.
* **Verdicts:** rule 11's floor and window keep, the count floor keeps, the gate is **left** (the population it
  guards against was not observed), and #178 closes under decision 5 (provisional).

## Method

Every city and every line of the extracts is swept; nothing is sampled.

* **The pull.** Read-only, from the production store's own files, at 2026-12-08 17:14:57 to 17:14:59 PST:
  `reports/scripts/fleet_logs_pull.sh <store-root>`, streamed over one ssh call on an existing connection from a
  campus host that sees the store as a directory, with the payload written only on the local side, so nothing was
  written on the remote host (richmond-va's `scrape.log` still carries a Mapillary token). The payload's gzip CRC
  was checked on decode. Every city's `log.csv` and `scrape.log`, and the queue's `scrape_queue.log`; 65 city
  folders.
* **The pack.** `python reports/scripts/fleet_thresholds.py pack <raw-dir> --prefix 2026-12-08- --since 2026-11-05
  --no-dc-ledger`, contiguous with the 11-05 extracts. The packer redacts Mapillary tokens (one, in richmond-va's
  log). The extracts were also searched by hand for the pulling host's name, its mount path and account names:
  none is present. The raw copy was deleted at 17:16.
* **The reduction.** `python reports/scripts/field20_post_deploy.py --write`, which reads nothing but the committed
  extracts and prints every table below.

Definitions (section 2):

* **A night** is the stamp's own clock minus 12 h. The analyzer groups by UTC date instead; the script evaluates
  rule 11 on both clocks, and its test runs the real `analyze.steady_raisers` on every UTC cut of every city.
* **Code era and host go by a row's instant**, not its night: a row stamped 11-24 at 01:30 would be night 11-23
  but the new host's code. No row is: the cutover's daytime rows are stamped in the 14:00 hour, night 11-24, and no
  row falls between 00:00 and 12:00 that day, so no night is counted in two eras there. Eras: `to-11-15` (the
  box's checkout before 11-16, with #227 and #229 already in it), `8477b32` (from 11-18, the old host), `deee721`
  (from the 11-24 cutover, the new host), `unrecorded` (12-07, whose code is not recorded). Counts pool across the
  host change; durations split by host.
* **A night's field 20** is the max of its passes. A night with no row, with only blank field 20s, or with only
  19-field rows is **unknown**, counted by kind and never filled, and it breaks a streak.
* **A partial night** is one whose every pass paired with a run that stopped on `max-runtime`. It still counts as
  known for rule 11, as the analyzer reads it.
* **A run is paired** with its `log.csv` row from the end backwards on the five image counts, and, where the row
  has it, on field 20 equalling the run's raise-line count (new here). A pair that disagrees stops the pairing for
  that city and is reported.
* **An alarm raise** is a raise that is not a photo-host answer: what `images-no-success` counts. The classifier
  reads the line's text (`is_photo_host_line`); its test holds it to `gsv.is_photo_host_answer` at every
  `raise Photosphere*Error` site in `downloaders/gsv.py`, read from the source.

## The calendar

Span: nights 2026-11-05 to 2026-12-07 (33 calendar nights; 26 with a row); decision window from 2026-11-18 (20 nights). 65 cities, 145792 scrape.log lines swept.

| Night | cities with no run | cities with a blank field 20 | cities with only a 19-field row |
|---|---|---|---|
| 2026-11-05 | 8 | 0 | 0 |
| 2026-11-06 | 8 | 0 | 0 |
| 2026-11-07 | 8 | 0 | 0 |
| 2026-11-08 | 8 | 0 | 0 |
| 2026-11-09 | 8 | 0 | 0 |
| 2026-11-10 | 8 | 0 | 0 |
| 2026-11-11 | 5 | 0 | 0 |
| 2026-11-12 | 8 | 0 | 0 |
| 2026-11-13 | 8 | 0 | 0 |
| 2026-11-14 | 8 | 0 | 0 |
| 2026-11-15 | 8 | 0 | 0 |
| 2026-11-16 | 65 | 0 | 0 |
| 2026-11-17 | 65 | 0 | 0 |
| 2026-11-18 | 6 | 0 | 0 |
| 2026-11-19 | 6 | 0 | 0 |
| 2026-11-20 | 6 | 0 | 0 |
| 2026-11-21 | 6 | 59 | 0 |
| 2026-11-22 | 6 | 59 | 0 |
| 2026-11-23 | 6 | 0 | 0 |
| 2026-11-24 | 6 | 0 | 0 |
| 2026-11-25 | 6 | 0 | 0 |
| 2026-11-26 | 6 | 0 | 0 |
| 2026-11-27 | 6 | 0 | 0 |
| 2026-11-28 | 6 | 0 | 0 |
| 2026-11-29 | 6 | 0 | 0 |
| 2026-11-30 | 6 | 0 | 0 |
| 2026-12-01 | 6 | 0 | 0 |
| 2026-12-02 | 65 | 0 | 0 |
| 2026-12-03 | 65 | 0 | 0 |
| 2026-12-04 | 65 | 0 | 0 |
| 2026-12-05 | 65 | 0 | 0 |
| 2026-12-06 | 65 | 0 | 0 |
| 2026-12-07 | 3 | 0 | 0 |

Nights 11-16, 11-17 and 12-02 to 12-06 had no run in any city; the extracts do not record why. On 11-21 and 11-22
every city that ran failed before the scrape started, so field 20 is blank. On an ordinary night 3 to 8 store
folders have no run: brussels-be, kaysville-ut and sacramento-ca ran on no night of the span, beringen-be and
goiania-br first ran on 11-18, and evansdale-ia, niteroi-br and rio-linda-ca first ran on 12-07. The longest run of
consecutive known nights in the decision window is 9 (11-23 to 12-01).

First photo-host line (#227): night 2026-11-05. First raise line with `(after S s)` (#229): night 2026-11-13.

These are fleet minima over each city's own first line; the first is censored, since night 11-05 is where the span
starts. #229 merged on 11-06, so the suffix first appearing on night 11-13 dates a deploy, and the code it brought
already held b038dea ([#238](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/pull/238), merged 11-13:
photo-host answers set aside, JPEG trailers accepted). seattle-wa's last `images-no-success` night is 11-11, and
zurich's and chicago-il's context sets end on 11-13 (below).

## A. Field 20 per city and code era

Every city whose field 20 was ever nonzero since night 11-05. A night whose rows fall in two eras counts in both.

| City | era | nights with a row | known | nonzero | partial | max | last 7 known (min-max) | longest streak at 3+ | rule 11 fires | nonzero nights with downloads | `images-no-success` nights |
|---|---|---|---|---|---|---|---|---|---|---|---|
| amsterdam | to-11-15 | 11 | 11 | 1 | 0 | 2 | 0-0 | 0 | 0 | 1 | 0 |
| amsterdam | 8477b32 | 6 | 4 | 0 | 0 | 0 | 0-0 | 0 | 0 | 0 | 0 |
| amsterdam | deee721 | 8 | 8 | 0 | 0 | 0 | 0-0 | 0 | 0 | 0 | 0 |
| amsterdam | unrecorded | 1 | 1 | 0 | 0 | 0 | 0-0 | 0 | 0 | 0 | 0 |
| burnaby | to-11-15 | 11 | 11 | 1 | 0 | 3 | 0-0 | 1 | 0 | 1 | 0 |
| burnaby | 8477b32 | 6 | 4 | 0 | 0 | 0 | 0-0 | 0 | 0 | 0 | 0 |
| burnaby | deee721 | 8 | 8 | 0 | 0 | 0 | 0-0 | 0 | 0 | 0 | 0 |
| burnaby | unrecorded | 1 | 1 | 0 | 0 | 0 | 0-0 | 0 | 0 | 0 | 0 |
| chicago-il | to-11-15 | 11 | 11 | 8 | 0 | 50 | 0-2 | 2 | 0 | 8 | 0 |
| chicago-il | 8477b32 | 6 | 4 | 1 | 1 | 8 | 0-8 | 1 | 0 | 1 | 0 |
| chicago-il | deee721 | 8 | 8 | 1 | 0 | 6 | 0-6 | 1 | 0 | 1 | 0 |
| chicago-il | unrecorded | 1 | 1 | 0 | 1 | 0 | 0-0 | 0 | 0 | 0 | 0 |
| cuenca | to-11-15 | 11 | 11 | 9 | 0 | 2 | 0-1 | 0 | 0 | 2 | 0 |
| cuenca | 8477b32 | 6 | 4 | 0 | 0 | 0 | 0-0 | 0 | 0 | 0 | 0 |
| cuenca | deee721 | 8 | 8 | 0 | 0 | 0 | 0-0 | 0 | 0 | 0 | 0 |
| cuenca | unrecorded | 1 | 1 | 0 | 0 | 0 | 0-0 | 0 | 0 | 0 | 0 |
| kaohsiung-tw | to-11-15 | 11 | 11 | 1 | 0 | 2 | 0-0 | 0 | 0 | 1 | 0 |
| kaohsiung-tw | 8477b32 | 6 | 4 | 0 | 0 | 0 | 0-0 | 0 | 0 | 0 | 0 |
| kaohsiung-tw | deee721 | 8 | 8 | 0 | 0 | 0 | 0-0 | 0 | 0 | 0 | 0 |
| kaohsiung-tw | unrecorded | 1 | 1 | 0 | 0 | 0 | 0-0 | 0 | 0 | 0 | 0 |
| knox-oh | to-11-15 | 11 | 11 | 2 | 0 | 13 | 0-0 | 1 | 0 | 2 | 0 |
| knox-oh | 8477b32 | 6 | 4 | 0 | 0 | 0 | 0-0 | 0 | 0 | 0 | 0 |
| knox-oh | deee721 | 8 | 8 | 0 | 0 | 0 | 0-0 | 0 | 0 | 0 | 0 |
| knox-oh | unrecorded | 1 | 1 | 0 | 0 | 0 | 0-0 | 0 | 0 | 0 | 0 |
| paterson-nj | to-11-15 | 11 | 11 | 2 | 0 | 3 | 0-3 | 1 | 0 | 2 | 0 |
| paterson-nj | 8477b32 | 6 | 4 | 0 | 0 | 0 | 0-0 | 0 | 0 | 0 | 0 |
| paterson-nj | deee721 | 8 | 8 | 0 | 0 | 0 | 0-0 | 0 | 0 | 0 | 0 |
| paterson-nj | unrecorded | 1 | 1 | 0 | 0 | 0 | 0-0 | 0 | 0 | 0 | 0 |
| pittsburgh-pa | to-11-15 | 11 | 11 | 2 | 0 | 2 | 0-0 | 0 | 0 | 2 | 0 |
| pittsburgh-pa | 8477b32 | 6 | 4 | 0 | 0 | 0 | 0-0 | 0 | 0 | 0 | 0 |
| pittsburgh-pa | deee721 | 8 | 8 | 0 | 0 | 0 | 0-0 | 0 | 0 | 0 | 0 |
| pittsburgh-pa | unrecorded | 1 | 1 | 0 | 0 | 0 | 0-0 | 0 | 0 | 0 | 0 |
| sao-paulo-brazil | to-11-15 | 11 | 11 | 0 | 0 | 0 | 0-0 | 0 | 0 | 0 | 0 |
| sao-paulo-brazil | 8477b32 | 6 | 4 | 0 | 0 | 0 | 0-0 | 0 | 0 | 0 | 0 |
| sao-paulo-brazil | deee721 | 8 | 8 | 1 | 0 | 1 | 0-1 | 0 | 0 | 1 | 0 |
| sao-paulo-brazil | unrecorded | 1 | 1 | 0 | 0 | 0 | 0-0 | 0 | 0 | 0 | 0 |
| seattle-wa | to-11-15 | 11 | 11 | 11 | 0 | 19 | 13-14 | 11 | 5 | 4 | 5 |
| seattle-wa | 8477b32 | 6 | 4 | 4 | 0 | 13 | 13-13 | 3 | 0 | 2 | 0 |
| seattle-wa | deee721 | 8 | 8 | 8 | 0 | 13 | 13-13 | 8 | 3 | 1 | 0 |
| seattle-wa | unrecorded | 1 | 1 | 1 | 0 | 13 | 13-13 | 1 | 0 | 1 | 0 |
| spgg | to-11-15 | 11 | 11 | 1 | 0 | 5 | 0-0 | 1 | 0 | 1 | 0 |
| spgg | 8477b32 | 6 | 4 | 0 | 0 | 0 | 0-0 | 0 | 0 | 0 | 0 |
| spgg | deee721 | 8 | 8 | 0 | 0 | 0 | 0-0 | 0 | 0 | 0 | 0 |
| spgg | unrecorded | 1 | 1 | 0 | 0 | 0 | 0-0 | 0 | 0 | 0 | 0 |
| st-louis-mo | to-11-15 | 11 | 11 | 1 | 0 | 5 | 0-0 | 1 | 0 | 1 | 0 |
| st-louis-mo | 8477b32 | 6 | 4 | 0 | 1 | 0 | 0-0 | 0 | 0 | 0 | 0 |
| st-louis-mo | deee721 | 8 | 8 | 2 | 0 | 2 | 0-2 | 0 | 0 | 2 | 0 |
| st-louis-mo | unrecorded | 1 | 1 | 0 | 1 | 0 | 0-0 | 0 | 0 | 0 | 0 |
| taichung-tw | to-11-15 | 11 | 11 | 11 | 0 | 2 | 1-1 | 0 | 0 | 2 | 0 |
| taichung-tw | 8477b32 | 6 | 4 | 4 | 0 | 1 | 1-1 | 0 | 0 | 0 | 0 |
| taichung-tw | deee721 | 8 | 8 | 8 | 0 | 1 | 1-1 | 0 | 0 | 0 | 0 |
| taichung-tw | unrecorded | 1 | 1 | 1 | 0 | 1 | 1-1 | 0 | 0 | 0 | 0 |
| taipei | to-11-15 | 11 | 11 | 2 | 0 | 5 | 0-0 | 1 | 0 | 2 | 0 |
| taipei | 8477b32 | 6 | 4 | 0 | 0 | 0 | 0-0 | 0 | 0 | 0 | 0 |
| taipei | deee721 | 8 | 8 | 0 | 0 | 0 | 0-0 | 0 | 0 | 0 | 0 |
| taipei | unrecorded | 1 | 1 | 0 | 0 | 0 | 0-0 | 0 | 0 | 0 | 0 |
| waltham-ma | to-11-15 | 11 | 11 | 1 | 0 | 2 | 0-2 | 0 | 0 | 1 | 0 |
| waltham-ma | 8477b32 | 6 | 4 | 0 | 0 | 0 | 0-0 | 0 | 0 | 0 | 0 |
| waltham-ma | deee721 | 8 | 8 | 0 | 0 | 0 | 0-0 | 0 | 0 | 0 | 0 |
| waltham-ma | unrecorded | 1 | 1 | 0 | 0 | 0 | 0-0 | 0 | 0 | 0 | 0 |
| zurich | to-11-15 | 11 | 11 | 8 | 0 | 18 | 0-5 | 8 | 2 | 3 | 0 |
| zurich | 8477b32 | 6 | 4 | 0 | 0 | 0 | 0-0 | 0 | 0 | 0 | 0 |
| zurich | deee721 | 8 | 8 | 0 | 0 | 0 | 0-0 | 0 | 0 | 0 | 0 |
| zurich | unrecorded | 1 | 1 | 0 | 0 | 0 | 0-0 | 0 | 0 | 0 | 0 |

## B. What raised in the decision window

Ids, URLs and photo ids are replaced by placeholders before kinding; the form is the decoded photo id's
(`gsv.photosphere_form`).

| City | raise kind | pano id form | photo-host answer | lines | distinct panos | nights |
|---|---|---|---|---|---|---|
| chicago-il | photo host answered 404, not 200, for photosphere <pano> (CIAB form): <url> | CAoS CIAB | yes | 9 | 9 | 2 |
| chicago-il | photo host answered 404, not 200, for photosphere <pano> (CIHM form): <url> | CAoS CIHM | yes | 8 | 8 | 1 |
| sao-paulo-brazil | photo host answered 404, not 200, for photosphere <pano> (CIHM form): <url> | CAoS CIHM | yes | 1 | 1 | 1 |
| seattle-wa | photo host answered 404, not 200, for photosphere <pano> (AF1Qip form): <url> | CAoS AF1Qip | yes | 193 | 13 | 13 |
| st-louis-mo | photo host answered 404, not 200, for photosphere <pano> (CIHM form): <url> | CAoS CIHM | yes | 5 | 5 | 2 |
| taichung-tw | photo host answered 404, not 200, for photosphere <pano> (AF1Qip form): <url> | CAoS AF1Qip | yes | 14 | 1 | 13 |

Every line is a photo-host 404. The CIHM and CIAB ids are a different case from the 11-05 study's: a **400** with
the host's error page is the permanent verdict for those forms, and a 404 is transient, so these are retried; none
of them raised on more than two nights.

## C. Steady sets

Field 20 at or above 1 on 7 or more known-consecutive nights, labelled mechanically (section 3 C). Context sets are
the nights before 11-18.

| Window | City | nights | first-last | ended | size (smallest non-partial night) | max | partial nights | attributed nights | label |
|---|---|---|---|---|---|---|---|---|---|
| decision | seattle-wa | 9 | 2026-11-23 to 2026-12-01 | no | 13 | 13 | 0 | 9 | photo-host |
| decision | taichung-tw | 9 | 2026-11-23 to 2026-12-01 | no | 1 | 1 | 0 | 9 | photo-host |
| context | chicago-il | 8 | 2026-11-05 to 2026-11-12 | 2026-11-13 | 1 | 50 | 0 | 8 | photo-host |
| context | cuenca | 9 | 2026-11-05 to 2026-11-13 | 2026-11-14 | 1 | 2 | 0 | 9 | photo-host |
| context | seattle-wa | 11 | 2026-11-05 to 2026-11-15 | no | 13 | 19 | 0 | 11 | photo-host |
| context | taichung-tw | 11 | 2026-11-05 to 2026-11-15 | no | 1 | 2 | 0 | 11 | photo-host |
| context | zurich | 8 | 2026-11-05 to 2026-11-12 | 2026-11-13 | 5 | 18 | 0 | 8 | photo-host |

Both decision-window sets ran into the 12-02 to 12-06 gap, so neither "ended". In the context nights, zurich's set
(5 to 18 a night: photo-host 404s and "not a complete JPEG" bodies) lasted 8 nights and ended on 11-13, which is
the shape section 5's window rule looks for (a set of 7 to 9 nights that ends on its own). It did not end on its
own: 11-13 is the night the trailer fix deployed, a change on our side, and it lies outside the decision window, so
it is context only.

### Jon's annotations

Whether a set has a remedy is Jon's dated call, not a script output. Placeholders, for the two decision-window
sets:

* **seattle-wa, 13 AF1Qip photospheres the photo host 404s every night**: TODO(Jon, dated): remedy or no remedy.
* **taichung-tw, 1 AF1Qip photosphere the photo host 404s every night**: TODO(Jon, dated): remedy or no remedy.

Neither annotation can move a verdict here: both sets are `photo-host`, and section 5's photo-host branch keeps the
floor whatever the annotation says.

## D. Rule 11, swept

Cities each (floor, window) would have flagged on some night of the decision window:

| window (nights) | floor 1 | floor 2 | floor 3 | floor 4 | floor 5 | floor 10 | floor 16 | floor 17 |
|---|---|---|---|---|---|---|---|---|
| 3 | 2 | 1 | 1 | 1 | 1 | 1 | 0 | 0 |
| 5 | 2 | 1 | 1 | 1 | 1 | 1 | 0 | 0 |
| 7 | 2 | 1 | 1 | 1 | 1 | 1 | 0 | 0 |
| 9 | 2 | 1 | 1 | 1 | 1 | 1 | 0 | 0 |

Floor 3 over 7 nights, in the decision window: fires at some point for seattle-wa; on the last night (2026-12-07) for none.

The runner's nights against the analyzer's UTC dates (one day apart, since the queue starts at 19:00 Pacific; the
test checks the analyzer fires on exactly the second column):

| City | rule 11 fires (runner nights) | rule 11 fires (UTC dates, the analyzer's clock) |
|---|---|---|
| seattle-wa | 2026-11-11, 2026-11-12, 2026-11-13, 2026-11-14, 2026-11-15, 2026-11-29, 2026-11-30, 2026-12-01 | 2026-11-12, 2026-11-13, 2026-11-14, 2026-11-15, 2026-11-16, 2026-11-30, 2026-12-01, 2026-12-02 |
| zurich | 2026-11-11, 2026-11-12 | 2026-11-12, 2026-11-13 |

seattle-wa fires on the last nights of each streak long enough for it (the 11-11 to 11-15 fires are the context
nights); on 12-07 it does not, because the five nights before it are unknown. zurich fired twice before its set
ended.

## E. What a raise costs

Per-raise seconds from the `(after S s)` suffix, decision window, by kind and host. p90 is undefined below n = 10,
p99 below n = 100. Lines without the suffix are counted, never read as 0.

| Kind | host | n | median (s) | p90 (s) | p99 (s) | max (s) | lines without seconds |
|---|---|---|---|---|---|---|---|
| photo-host answer | new | 156 | 0.2 | 0.2 | 0.3 | 12.2 | 0 |
| photo-host answer | old | 74 | 0.2 | 0.2 | n/a | 0.4 | 0 |

Only photo-host answers raised, so this is the only kind there is to time.

## F. The runs

Every paired run in the decision window with a raise (several rows per night are the queue's extra passes):

| City | night | era | host | raised (field 20) | photo-host answers | alarm raises | answered | successes | stop | runner mean (s) |
|---|---|---|---|---|---|---|---|---|---|---|
| chicago-il | 2026-11-19 | 8477b32 | old | 1 | 1 | 0 | 61 | 51 | max-runtime | n/a |
| chicago-il | 2026-11-19 | 8477b32 | old | 8 | 8 | 0 | 614 | 511 | none | n/a |
| chicago-il | 2026-11-25 | deee721 | new | 1 | 1 | 0 | 2621 | 2599 | max-runtime | n/a |
| chicago-il | 2026-11-25 | deee721 | new | 6 | 6 | 0 | 1304 | 1264 | max-runtime | n/a |
| chicago-il | 2026-11-25 | deee721 | new | 1 | 1 | 0 | 265 | 250 | none | n/a |
| sao-paulo-brazil | 2026-12-01 | deee721 | new | 1 | 1 | 0 | 722 | 719 | none | n/a |
| seattle-wa | 2026-11-18 | 8477b32 | old | 9 | 9 | 0 | 47 | 47 | max-runtime | n/a |
| seattle-wa | 2026-11-18 | 8477b32 | old | 13 | 13 | 0 | 18 | 18 | none | n/a |
| seattle-wa | 2026-11-19 | 8477b32 | old | 13 | 13 | 0 | 1 | 1 | none | n/a |
| seattle-wa | 2026-11-20 | 8477b32 | old | 13 | 13 | 0 | 0 | 0 | none | n/a |
| seattle-wa | 2026-11-23 | 8477b32 | old | 13 | 13 | 0 | n/a | 0 | none | n/a |
| seattle-wa | 2026-11-24 | deee721 | new | 13 | 13 | 0 | 0 | 0 | none | n/a |
| seattle-wa | 2026-11-24 | deee721 | new | 13 | 13 | 0 | 0 | 0 | none | n/a |
| seattle-wa | 2026-11-25 | deee721 | new | 13 | 13 | 0 | 0 | 0 | none | n/a |
| seattle-wa | 2026-11-26 | deee721 | new | 13 | 13 | 0 | 0 | 0 | none | n/a |
| seattle-wa | 2026-11-27 | deee721 | new | 13 | 13 | 0 | 0 | 0 | none | n/a |
| seattle-wa | 2026-11-28 | deee721 | new | 13 | 13 | 0 | 0 | 0 | none | n/a |
| seattle-wa | 2026-11-29 | deee721 | new | 13 | 13 | 0 | 0 | 0 | none | n/a |
| seattle-wa | 2026-11-30 | deee721 | new | 13 | 13 | 0 | 0 | 0 | none | n/a |
| seattle-wa | 2026-12-01 | deee721 | new | 13 | 13 | 0 | 4 | 4 | none | n/a |
| seattle-wa | 2026-12-07 | unrecorded | new | 1 | 1 | 0 | 25 | 25 | max-runtime | n/a |
| seattle-wa | 2026-12-07 | unrecorded | new | 1 | 1 | 0 | 53 | 52 | max-runtime | n/a |
| seattle-wa | 2026-12-07 | unrecorded | new | 13 | 13 | 0 | 206 | 205 | none | n/a |
| st-louis-mo | 2026-11-28 | deee721 | new | 1 | 1 | 0 | 56 | 56 | max-runtime | n/a |
| st-louis-mo | 2026-11-28 | deee721 | new | 2 | 2 | 0 | 1571 | 1544 | max-runtime | n/a |
| st-louis-mo | 2026-11-28 | deee721 | new | 1 | 1 | 0 | 1278 | 1263 | none | n/a |
| st-louis-mo | 2026-11-29 | deee721 | new | 1 | 1 | 0 | 1512 | 1512 | max-runtime | n/a |
| taichung-tw | 2026-11-18 | 8477b32 | old | 1 | 1 | 0 | 0 | 0 | none | n/a |
| taichung-tw | 2026-11-19 | 8477b32 | old | 1 | 1 | 0 | 0 | 0 | none | n/a |
| taichung-tw | 2026-11-20 | 8477b32 | old | 1 | 1 | 0 | 0 | 0 | none | n/a |
| taichung-tw | 2026-11-23 | 8477b32 | old | 1 | 1 | 0 | n/a | 0 | none | n/a |
| taichung-tw | 2026-11-24 | deee721 | new | 1 | 1 | 0 | 0 | 0 | none | n/a |
| taichung-tw | 2026-11-24 | deee721 | new | 1 | 1 | 0 | 0 | 0 | none | n/a |
| taichung-tw | 2026-11-25 | deee721 | new | 1 | 1 | 0 | 0 | 0 | none | n/a |
| taichung-tw | 2026-11-26 | deee721 | new | 1 | 1 | 0 | 0 | 0 | none | n/a |
| taichung-tw | 2026-11-27 | deee721 | new | 1 | 1 | 0 | 0 | 0 | none | n/a |
| taichung-tw | 2026-11-28 | deee721 | new | 1 | 1 | 0 | 0 | 0 | none | n/a |
| taichung-tw | 2026-11-29 | deee721 | new | 1 | 1 | 0 | 0 | 0 | none | n/a |
| taichung-tw | 2026-11-30 | deee721 | new | 1 | 1 | 0 | 0 | 0 | none | n/a |
| taichung-tw | 2026-12-01 | deee721 | new | 1 | 1 | 0 | 0 | 0 | none | n/a |
| taichung-tw | 2026-12-07 | unrecorded | new | 1 | 1 | 0 | 0 | 0 | none | n/a |

Pairing: 1564 of 1564 image rows since night 2026-11-05 paired with their scrape.log run; mismatches in no city. Field 20 equals the run's raise lines on 1564 of 1564 paired runs that carry it. The runner's `all N attempted panos raised` line agrees with the raise lines on 5 of 5 runs that have it. A one-run shift also passes every pair in 17 cities; raise runs not identified by the counts: taichung-tw. Raise lines in unpaired runs: 0.

taichung-tw's mature runs repeat the same five counts nightly, so the counts alone do not pin which row each run
pairs with; field 20's key does not help there (it is 1 on every night). Its one raise a night is the same id, so
the shift cannot move a figure in this report.

## G. The two arms, swept

Over the decision window's runs, using alarm raises and the runner's own mean:

| Count floor | runs that fire (nothing answered) | cities |
|---|---|---|
| 1 | 0 | - |
| 2 | 0 | - |
| 3 | 0 | - |
| 5 | 0 | - |
| 10 | 0 | - |
| 16 | 0 | - |
| 17 | 0 | - |

| Gate (s) | runs that fire (nothing answered, max-runtime stop) | cities |
|---|---|---|
| 30 | 0 | - |
| 60 | 0 | - |
| 90 | 0 | - |
| 120 | 0 | - |
| 180 | 0 | - |
| 210 | 0 | - |

## H. The blackhole side

U: the smallest of 118 `failed ... in X min` lines (59 cities) on nights 2026-11-21 and 2026-11-22 is 210 s (mean 210.0 s, max 210 s), at the line's 0.1 min resolution; timed from the lines' own stamps, `starting` to `failed`, the same 118 runs took 210.8 to 211.2 s. Outage raises in the decision window: none.

On those nights every city's pano-list request failed, and the last error logged is `[Errno 101] Network is
unreachable`. The stamps say each attempt still waited out the connect timeout: the session is `Retry(total=5,
connect=5, backoff_factor=1)` with `timeout=(30, 600)`, so six attempts at 30 s plus about 30 s of backoff sleeps
is 210 s, and the 118 runs took 210.8 to 211.2 s. Attempts refused at once would have cost about 31 s. So this is
the blackhole the plan named: about 211 s a city for a request that never connects. The same queue log says a
single attempt can wait the whole timeout and still report "unreachable": the roster check makes one 30 s request
per host with no retry, and on each of those nights its three hosts' lines are 30.05 to 30.08 s apart, each
reading `[Errno 101] Network is unreachable`. Why the error reads that way rather than as a timeout is still not
in the logs (one possibility: a second address failing at once after the first timed out, since the last error is
the one reported). A blackholed GSV raise costs more again
(photometa, then the tile probe), so 210 s is the conservative end, as section 3 H says.

L: n/a s (p90 per-raise seconds of ids raising every night (n = 0)). Distinct (city, pano) alarm raisers in the decision window: 0; nothing-answered runs with an alarm raise: 0; runs whose answered count is unknown (in neither population): 58, 0 of them with an alarm raise. Stand-in, photo-host answers: n 230, median 0.2 s, p90 0.2 s, p99 0.4 s, max 12.2 s.

## Reachability (section 5, before the pull)

The two earlier reports already settled part of this. Their steady sets were 1, 1, 1, 4, 10, 15, 16 and 276, and
their nothing-answered runs held 5 and 16 raises (2026-10-06) and 10 and 15 (2026-11-05), each one city's same ids
nightly. So rule 11's floor could only have been raised to 4, the count floor could not be raised at all (burnaby's
10 was a real fault the floor caught), and lowering it needs an uncaught set at twice 16. This window adds no set
that moves either.

## Decision log

* 2026-12-08 (before 17:14 PST): the plan's decision rules written as `rule11_verdict`, `count_floor_verdict`,
  `gate_verdict` and `closes_178`, with a test per branch, a totality test and a mutation pass, and committed as
  b3af963 at **17:14:02 PST** and pushed before any field 20 value or raise duration of the decision window was
  read.
* 2026-12-08 **17:14:57 to 17:14:59 PST**: the pull. Packed and committed as 9e3ee4f at 17:16.
* Then the reducer, tested on synthetic rows first, and this report. One case the rules have no branch for is
  coded as `unsettled` (the blackhole figure at or below the gate, or an unknown L or U); it did not arise.
* 2026-12-08 and 12-09, after the pull, from reviews 1 and 2 of the PR: **the window rule's inputs and body were
  corrected** so that it reads as section 5 is written ("a set at or above the floor lasted 7 to 9 known-consecutive
  nights and then ended"). Three changes, none of which moved a verdict or a reason in this window:
  1. The rule counted a set's nights at field 20 of 1 or more, so a set that fell from 13 to 2 would never have
     read as ended. `steady_sets` now gives each set `runs_at_floor`, every run inside it at or above the floor with
     the known night below the floor after it, and `rule11_verdict`'s window branch judges each run. A first
     version of this fix (review 1) kept only the longest run; review 2 showed a qualifying run could then be
     shadowed by a longer one, so every run is judged. Where the plan is silent, two choices made after the pull:
     a set proposes a longer window if **any** of its runs qualifies, and when two qualify, the longer one + 1,
     which would have caught both. A set written by hand without `runs_at_floor`, as the pre-pull tests write
     them, still takes the old path, so `rule11_verdict` now accepts both shapes.
  2. `OUR_CHANGES` lost 11-23, which rested on a misread of the cutover (review 1, nit 1). seattle-wa's streak also
     holds 11-24, and neither decision-window set ended, so nothing reads it differently.
  3. No other decision rule changed: `count_floor_verdict`, `gate_verdict`, `closes_178`, `_fleet` and the
     constants are as committed in b3af963, and b3af963's tests still pass.

## Verdicts

| Constant | verdict | value | reasons |
|---|---|---|---|
| rule 11 floor (`STEADY_RAISE_MIN_RAISED`) | keep | 3 | seattle-wa: a photo-host set of 13 warns nightly; no floor separates it from the multi-pano sets the rule exists for: keep. The remedy is a count net of photo-host answers (a follow-up); taichung-tw: a photo-host set of 1, below the floor of 3: keep; the miss is recorded |
| rule 11 window (`STEADY_RAISE_NIGHTS`) | keep | 7 | seattle-wa: did not end on a known night: keep; taichung-tw: below the floor: keep |
| count floor (`IMAGE_NO_SUCCESS_MIN_RAISED`) | keep | 10 | no set caught by neither images-no-success nor rule 11: keep |
| mean-raise gate (`IMAGE_NO_SUCCESS_MIN_MEAN_RAISE_SECONDS`) | left | 60.0 | left: the population it guards against was not observed (0 distinct alarm raisers, under 10; 0 nothing-answered runs, under 5) |

#178 closes: yes (decision 5 (provisional): no alarm-raise population, so close).

Provisional decisions (section 9; Jon has not answered them, and the work proceeds on each recommendation):

1. Pulled now rather than waiting for a clean post-outage streak; a second pull under a new prefix is cheap.
2. Decision window from 11-18, earlier nights as context.
3. seattle-wa's photo-host set and rule 11: the constants are left, and the remedy is a count net of photo-host
   answers (a follow-up).
4. A verdict of "change" would have changed the constant in the same PR; none did.
5. With no alarm-raise population, #178 closes: over 13 known nights across the fleet nothing raised toward the
   alarm with photo-host answers set aside, so the count arm's false-alarm rate is zero, the gate is bounded above
   by a measured 210 s (about 211 s from the stamps), and the comments say what was and was not observed. A later
   false alarm would announce itself, since the condition fails the night.
6. Follow-ups are named below, not filed.

## What changed

* `reports/scripts/field20_post_deploy.py`, new: the verdict functions, then the reducer and the tables.
  `tests/test_field20_post_deploy_report.py`, new.
* `reports/scripts/fleet_thresholds.py`: `split_image_runs` keeps each raise's line (and the runner line's
  set-aside count), and `align_runs` pairs on field 20 where a row has it. `build_runs`' output and the 2026-10-06
  JSON are unchanged; the tests are in `tests/test_fleet_thresholds_report.py`.
* `DownloadRunner.py`: the comments on `IMAGE_NO_SUCCESS_MIN_RAISED` and `IMAGE_NO_SUCCESS_MIN_MEAN_RAISE_SECONDS`
  cite this report; `TODO(#161)` and "the reviewer's figure" are gone. No value changed.
* `log_analyzer/analyze.py`: the comments on `STEADY_RAISE_MIN_RAISED` and `STEADY_RAISE_NIGHTS` cite this report.
  No value changed.
* `fleet_logs_pull.sh` and its callers' docstrings: any host that sees the store as a directory, not only the store
  host.

## Wrong turns

* **A wrong turn of its own: I first called 11-21 and 11-22 "not a blackhole".** The logged error is `Network is
  unreachable`, and the first version of this report read that as every request failing at once, with the 210 s
  made of retries. Review 1 timed the same runs from the queue log's stamps: 210.8 to 211.2 s each, which is six
  attempts at the 30 s connect timeout plus the backoff, not 31 s of instant failures. The plan's reading was right,
  and section H now says so. U never fed a verdict here, since the evidence bar was not met.
* **The window rule was fed at the wrong threshold, and then from one run only.** Section 5 counts a set's nights
  "at or above the floor" and needs a known night "below the floor" to call it ended; the first reduction took
  both from the set's nights at 1 or more (review 1). The first fix kept the longest run at the floor, which hid a
  shorter qualifying run in the same set (review 2, with a case from the second reviewer). Neither changed anything
  in this window (seattle-wa is 13 throughout, taichung-tw below the floor); both are tested on synthetic sets.
* **A verdict test whose blocker blocked the wrong thing.** The first "sets point different ways" case gave a
  same-ids set of 6 a neighbour of 4, which lies in [3, 7) and so blocked the raise on its own; there was no split to
  see. The neighbour became 8.
* **The runner line before b038dea.** A first test expected an unflagged line to disagree when the run held a
  photo-host answer; the plan's rule is that N equals the raises when nothing is set aside, which is what the code
  of that era wrote. The test was corrected before the code was written.
* **Kinds folded a status away.** `not 200` first read `not N`; the fold now keeps an HTTP status.
* **The 925fee6 form-less host text is not in the extract.** The classifier still covers it (its test does); the
  real-line pin lists the four kinds that are there.

## Data

* `reports/data/2026-12-08-fleet-log-csv.csv.gz`, `reports/data/2026-12-08-fleet-scrape-log.tsv.gz`,
  `reports/data/2026-12-08-fleet-scrape-queue-log.txt.gz`: the packed, redacted extracts.
* `reports/data/2026-12-08-field20-post-deploy.json`: the reduction, with the verdicts.

## Open questions and follow-ups

* **A rule 11 count net of photo-host answers** (since filed as [#266](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/266)): seattle-wa's 13 warn every night the rule can
  see 7 known nights, and no floor separates them from the multi-pano sets the rule exists for.
* **Timestamps in `scrape.log`** (since filed as [#267](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/267)): a raise line still cannot be dated on its own; this read
  dates them by pairing runs with `log.csv`, which a mature city's identical nightly counts cannot always pin
  (taichung-tw).
* Jon's two annotations above.
* A second read once a longer run of known nights exists (the 12-02 to 12-06 gap cut both sets short).
