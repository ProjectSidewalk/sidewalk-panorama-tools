# The image-tilt estimator, ported: replay parity with the study, the real model on one scene, and the study's 100 cards

*2026-12-12, #270 PR A. Module: `sidewalk_panorama_tools.image_tilt` (docs/geometry.md, "Tilt from the image").
Fixtures: `tests/fixtures/image_tilt/` (capture script, golden file, recorded extras, manifest). Tests:
`tests/test_image_tilt.py`, `tests/test_image_tilt_torch.py`, `tests/test_geocalib_contract.py`. J5 (2026-12-13):
`reports/scripts/image_tilt_j5_rescore.py`, `reports/data/2026-12-13-image-tilt-j5/`,
`tests/test_image_tilt_j5_study.py`.*

## The question

sidewalk-auto-labeler's tilt study (its PR 226, `scripts/image_tilt_study.py` at
`e959f9a8d71f84ddbe84d58749e171a8624a395f`) measured a panorama's world up from its pixels with GeoCalib, in two passes
over nine candidate frames. PR A of #270 moves the GeoCalib path into this package so the store sweep (PR B) and the
sequence check (PR C) share one copy. Before that copy is worth anything, three things had to be shown:

1. **Everything but the model and the renderer is the study's arithmetic**: the frames, the per-view sigma, the
   combination, the frame choice, pass 2.
2. **The renderer reads the same source pixels** the study's `PanoSource.view` read.
3. **With the real model, the port lands where the study lands**, within the study's own run-to-run spread.

## Method

**Replay, in CI.** `capture.py` ran the study's own `GeoCalibEstimator` and `run_estimator(..., passes=2)`, imported
from a checkout it verifies is at e959f9a with the file unmodified, and wrapped the model's `calibrate` to record every
call's raw `gravity.vec3d`, `roll_uncertainty` and `pitch_uncertainty` (ten calls per pano: nine frames, then pass 2).
Test 5 feeds those recorded outputs, in call order, to the port's `estimate_tilt` through a fake `calibrate`, and asserts
every frame score, the chosen frame, the pass-1 up, sigma and views used, and the final up, sigma and views used to
1e-9. The test file's line-by-line transcription of the study (`Study`, used by tests 1, 4 and 7) is held to the real
study the same way: replaying the recorded calls through it gives the study's final up and frame scores to 1e-12 (bit
for bit on the capture machine).

**Inputs.** `samples/sample_pano.jpg` (13312 x 6656, already in the repo) through Pillow's
`resize((2048, 1024), Image.BOX)`, and four rotations of it, re-rendered so the base's up lands at tilt / direction
10/90, 45/225, 81/-6 and 90/0 (`capture.rotated_equirect`: each output ray r reads the base at `Q @ r`,
`Q = rotation_taking(level, up).T`, bilinear through `geometry.sample_bilinear`; the study's own `with_frame`
construction). Both the study (`PanoSource(eq)`, M = I) and the port read the same arrays; the golden file records each
array's sha256.

**Spreads and tolerance.** For each case the capture ran the study four times: on the GPU, again on the GPU, on the
CPU, and on the input with every channel moved by -1, 0 or +1 grey level (seeded). The opt-in test's tolerance is twice
the largest angle between the first run and any other, over the cases that are not near ties (best two frame scores
within 5% of the best).

**The real model against the study** (`SIDEWALK_LIVE_TILT_TESTS=1`): the port's `TiltEstimator` on the same arrays,
the same frame and within the tolerance. Recorded, not asserted: the port on the CPU, the native-width pano, rotations
of 120, 150 and 180 degrees, and seconds per pano.

Machine: Windows 11, RTX 3070 (8 GB), torch 2.14.1+cu126, CUDA 12.6, cuDNN 9.10.2, numpy 2.5.4, OpenCV 5.1.0,
Pillow 13.0.0, Python 3.12.10, GeoCalib `1dedb29f94fc11b896c5f572005978aeebccd67f`, the pinned weights (116,074,121
bytes, sha256 `86d6aeac...708722ac`). TF32 matmul off, cuDNN TF32 on (torch defaults).

## Results

### The study's own results and spreads (`golden_tilts.json`)

| Case | Study tilt | Frame chosen | Score gap | Near tie | Repeat (GPU) | CPU vs GPU | 1 grey level |
|---|---|---|---|---|---|---|---|
| base | 1.377 | 0 (0, 0) | 3.4% | yes | 0.0112 | 0.0166 | 0.0199 |
| t10-d90 | 9.987 | 2 (45, 90) | 13.1% | no | 0.0261 | 0.0285 | 0.0377 |
| t45-d225 | 44.229 | 4 (45, 270) | 7.2% | no | 0.0094 | **0.0511** | 0.0230 |
| t81-d-6 | 82.317 | 1 (45, 0) | 24.8% | no | 0.0392 | 0.0173 | 0.0376 |
| t90-d0 | 91.296 | 5 (90, 45) | 3.8% | yes | 0.0557 | 0.0679 | 0.0445 |

Spreads are angles between unit up vectors, in degrees. Every repeat chose the same frame as the first run, near ties
included. The largest spread over the three asserted cases is 0.0511 degrees (t45-d225, CPU against GPU), so **the
tolerance is 0.102 degrees**, well under the plan's 0.5 degree stop line. The base pano itself leans about 1.4 degrees,
which is why the 81 degree rotation reads as 82.3: the rotation composes with the scene's own tilt.

Two of the five cases are near ties, so the opt-in test asserts on three. On the base, the level frame (1.737) beats
45 degrees toward 90 (1.796) by 3.4%; at 90/0 the (90, 45) frame (2.015) beats (45, 270) (2.092) by 3.8%. The rule is
the plan's: on a near tie a hardware difference may legitimately pick the other frame, and the two frames' results can
differ by more than the spread.

### Replay (test 5)

On all five cases the port reproduces, from the study's recorded model outputs, all nine frame scores, the chosen frame,
the pass-1 up, sigma and views used, and the final up, sigma and views used, to 1e-9 (in CI, no model). The test file's
transcription of the study gives the study's final up from the same calls bit for bit on the capture machine, and to
1e-12 on CI's Linux (next section). So any difference between the
port and the study with the real model comes from the pixels the model sees, nothing downstream of it.

### The renderer (test 6)

The plan expected `render_view` within one grey level of the study's `cv2.remap`. **That holds under OpenCV 5, the
study's and the capture's version, and not under OpenCV 4, CI's** (corrected after review 1; the first version of this
section measured only 4.12.0 and blamed `cv2.remap` in general). Over 16 views (four frames, four headings each) on the
2048-wide base:

| | OpenCV 5.1.0 (study venv, capture) | OpenCV 4.12.0 (CI pin, the Windows test venv) |
|---|---|---|
| `render_view` against `cv2.remap`, max | **1** grey level | 5 |
| same, mean per view | 1e-5 to 2.3e-4 | 0.012 to 0.102 |
| `cv2.remap` against exact float64 bilinear sampling, max | 0.507 | 4.81 |

OpenCV 4's `INTER_LINEAR` uses fixed-point weights (1/32 of a pixel), so on a sharp edge it departs from exact bilinear
sampling; OpenCV 5's is exact to rounding. `render_view` matches an exact float64 bilinear sample of the study's own
map (`mx`, `my`, transcribed) to **0.500026** under either, i.e. rounding to uint8: the port reads exactly the source
points the study read. Test 6 asserts that exact-sampling bound (0.501), and keeps the cv2 comparison with a bound that
follows the installed OpenCV: at most 1 grey level (mean at most 0.001) on 5.x, the measured 5 (mean at most 0.11) on
4.x. The live comparison below ran the study under OpenCV 5.1.0, where the renderers agree to one grey level, so the
port-to-study differences there are not this effect; they are the size of the study's own run-to-run spread.

### The port with the real model

| Case | Port (GPU) to study | same frame | Port (CPU) to study | same frame | Port tilt (GPU) | Study tilt |
|---|---|---|---|---|---|---|
| base (near tie) | 0.0067 | yes | 0.0190 | yes | 1.383 | 1.377 |
| t10-d90 | 0.0154 | yes | 0.0208 | yes | 9.973 | 9.987 |
| t45-d225 | 0.0342 | yes | 0.0406 | yes | 44.195 | 44.229 |
| t81-d-6 | 0.0177 | yes | 0.0193 | yes | 82.316 | 82.317 |
| t90-d0 (near tie) | 0.0361 | yes | 0.0597 | yes | 91.271 | 91.296 |

Degrees, against the study's first GPU run. **The port picks the study's frame in all ten runs, near ties included, and
lands at most 0.036 degrees from the study on the GPU (0.060 on the CPU), inside the 0.102 degree tolerance and inside
the study's own spread** (0.009 to 0.068 degrees in the table above). The three asserted cases are at most 0.034 on the
GPU and 0.041 on the CPU. Review 1's own GPU run of the port gave 0.015, 0.009, 0.027, 0.011 and 0.045 degrees on
the five cases, the same frames; so over two GPU runs the port is 0.007 to 0.045 degrees from the study, the largest
on t90-d0, a near tie. Pass 1 alone agrees to 0.064 degrees or better. Every run used all four views in pass 2, and
sigma agrees to 0.006 degrees. The opt-in test (`SIDEWALK_LIVE_TILT_TESTS=1`) passed on this machine against the
golden file, on the CPU, in a second environment (Python 3.12.10, CPU torch 2.15.0, numpy 2.2.6, Pillow 12.3.0, kornia
0.9.2, GeoCalib at the pin). It ran with no PNG in the fixture folder, so `case_arrays` rebuilt every input, the base
from the JPEG and the rotations from the base, and all three asserted inputs matched the golden sha256 byte for byte
under a different numpy and Pillow from the capture's.

### Failure paths

None fired on any golden case: no zero sigma, no non-finite sigma, no non-finite up, in 50 calls (200 views) on the GPU
and as many on the CPU and on the perturbed inputs. The port's own counters (`TiltEstimate.failures`) were zero on every run above, including
the CPU runs, the native width and the three rotations past 90 degrees. So on this scene J4's rules are dormant; whether
GeoCalib's zero-uncertainty answer occurs on real store panoramas is for PR B's sweep to count.

### The native width, and past 90 degrees (recorded, not asserted)

**Native width.** On the pano at its stored 13312 x 6656, the port reduces once by k = 8 and renders from 1664 wide;
the study samples the full width with `cv2.remap`, unfiltered. In the capture (one run each), both picked the level
frame, the port 0.144 degrees from the study at native width and 0.039 degrees from the study's 2048 result; the study
moved 0.115 degrees between its own two widths. **That 0.039 was one run of a near tie, and it does not repeat as
tightly** (corrected after review 1). The level frame beats (45, 90) at native width by only 0.2 to 1.3%:

| Port, GPU, 13312 wide | Runs | Frame chosen | Gap to second frame | To the study's 2048 result |
|---|---|---|---|---|
| review 1 (`native2.py`) | 7 | level 6, (45, 90) 1 | 0.2 to 1.3% | 0.045 to 0.061 (level); **0.149** ((45, 90)) |
| fix round, same script | 6 | level 6 | 0.43 to 1.25% | 0.040 to 0.055 |
| for comparison: port, GPU, 2048 wide | 6 | level 6 | 0.85 to 4.35% | 0.009 to 0.026 |

So over 13 native-width runs the port lands 0.040 to 0.061 degrees from the study's 2048 estimate when it picks the
level frame, and 0.149 degrees (over the 0.102 tolerance) the one time it picked the other. Box-reducing first does keep
the port nearer the 2048 answer than the study's own unfiltered native run (0.115), as `render_view`'s reason for
`box_reduce` predicts, but the frame search's near tie dominates the repeat spread. This is the study's algorithm, not a
port defect, and it matters for PR B: **a near-level pano is a near tie, so its estimate repeats to about 0.15 degrees,
not 0.04.** The 2048-wide base is itself a near tie whose gap moves between runs (0.85 to 4.35% above; 3.4% in the
capture), which is why the near-tie rule leaves it out of the opt-in test.

**Past 90 degrees** (one scene; a first look, not an answer). Rotated 120, 150 and 180 degrees, both the study and the
port return the antipode of the true up to within 1.07 degrees (178.93 degrees from it): GeoCalib reads the scene's
down as up and the frame search agrees with it, choosing (45, 180) at 120 and 150, and the level frame at 180. The port
and the study agree with each other to 0.033 degrees or better. An upside-down panorama would therefore be reported as
tilted by 180 minus its true tilt, toward the opposite heading, with an ordinary sigma (0.88 to 0.90 degrees). Nothing
in this port detects that; PR B's sweep should not read a confident small tilt as proof of an upright pano.

### J5: the 100-card re-score (added 2026-12-13)

**The question.** The study stored one GeoCalib estimate per card of its 100-card sheet (sidewalk-auto-labeler PR 226
at `26cdb2c806fb5f05768fbdf394b9c4a45fb9599b`, `docs/image-tilt-study.md` sections 6.1 and 8). At its best threshold,
tilted when the tilt exceeds 7.73 degrees, those estimates flag all 5 cards the rater called tilted and leave 90 of the
92 called fine. J5's criterion is that the port, run on the same cards, gives the same counts. The per-card difference
is reported but not gated on: the study's own code, re-run on the same GPU, moved five cards by up to 0.23 degrees from
its stored values.

**When those estimates were made** (corrected 2026-12-13; this section first said they were sealed before the cards
were rated, which is false). They were computed after the ratings, by code frozen before the ratings were exported.
The study's estimator code last changed in its commit 54f960b, at 13:23 UTC on 2026-12-12; the rater's export is
stamped 14:01:02 UTC (`exported_at` in the verdicts file); the estimation run started at 14:02:39 and wrote its file at
14:51 (the study's build log, not committed). The ratings were never an input to the estimates. They were an input to
the 7.73 threshold, which the study chose from both. "Sealed", in the tables and counts below, means only the estimates
as that run stored them, unchanged since.

**Method.** `reports/scripts/image_tilt_j5_rescore.py` ran the port at cbad2b3 (`TiltEstimator`, CUDA, the RTX 3070,
GeoCalib at the pin, the pinned weights) on all 100 cards at the study's 2048 width, one run, in 1003 s for the 100
cards. Every card's `.js` file and JPEG bytes were checked against the study's `panos_sha256.csv` before the model saw
any of them, and its size as it was decoded, the way the study's `load_equirect` decodes it. Inputs and outputs are in
`reports/data/2026-12-13-image-tilt-j5/`: the study's stored estimates, the rater's verdicts and the card hashes, copied
unchanged from that commit; the port's per-card estimates (`port-estimates.csv`, keyed on pano_id, with each decoded
image's sha256); the run record (`run.json`); and the summary (`score.json`), which
`tests/test_image_tilt_j5_study.py` recomputes from the committed inputs; it also checks this section's main numbers
(the ones the script's `report_numbers` lists, and the run time) against it.

**What can be repeated from this repo.** The `score` step can: its inputs are all committed. **The `estimate` step
cannot**: the 100 cards are not published, here or in the study's repo. The committed hashes let anyone who has the
cards check that they are the same ones, and `port-estimates.csv` is the only record of what the port gave on them.
**The port's commit was not recorded in `run.json`**, so that the run used cbad2b3 is this report's statement, not
something the data shows. The only code change to `image_tilt.py` after cbad2b3 in this PR is the memory fix on the failure
path, which changes no estimate.

**Result: the port misses the criterion by one card.** Over the 100 cards the port flags 5 of 5 tilted cards and
leaves 89 of 92 fine ones; the sealed estimates flag 5 of 5 and leave 90 of 92 (section 8's counts, reproduced
here). The 3 cant_tell cards are flagged by both and are not counted. There are 0 without an estimate, and no
failure counter fired on any card. There are cards whose call flips: 1.

| pano | verdict | sealed tilt | port tilt |
|---|---|---|---|
| 9209845839061175 | fine | 7.730 | 7.804 |

That card is the threshold. The study chose 7.73 by maximising balanced accuracy over thresholds taken from the
estimates themselves (`best_threshold`, ties to the larger value), so 7.73 is this fine card's own stored tilt, and a
card exactly at a threshold is called fine. Any re-run that moves it up by any amount, the study's own included, flags
it. The port moved it 0.074 degrees, inside the 0.23 degrees the study moved between its own runs. The cards nearest
the threshold:

| pano | verdict | sealed tilt | port tilt |
|---|---|---|---|
| 9209845839061175 | fine | 7.730 | 7.804 |
| 940326754416632 | fine | 7.193 | 7.290 |
| 386668255941263 | fine | 6.749 | 6.761 |

Where a threshold could fall: each side's lowest tilt on a card the rater called tilted, and its four highest on cards
called fine.

| estimates | lowest tilted | highest fine |
|---|---|---|
| port | 8.868 | 9.602, 9.156, 7.804, 7.290 |
| study | 8.851 | 9.982, 9.183, 7.730, 7.193 |

Both put the same 5 tilted cards above the same 90 fine cards: any threshold from 7.804034 up to, but not including,
8.86794 gives the port the section 8 counts, as any from 7.73 up to, but not including, 8.851 does for the stored
estimates. **The study's own threshold rule, applied to the port's tilts, gives 7.804 degrees (7.804034), with the
study's balanced accuracy (0.9891) and its counts** (5 of 5 flagged, 90 of 92 left; found in review, and repeated here
with the study's `best_threshold` at 26cdb2c on the committed files). So the one changed card comes from the fixed
threshold sitting on that card's own value, not from a loss of separation. That is recorded, not used: the criterion is
the fixed 7.73, and nothing here was re-run or tuned after the counts came out. Whether a criterion whose threshold is
one card's own value is the right test is for the maintainer.

**Per-card difference** (|port tilt - sealed tilt|, all 100 cards): median 0.029, p90 0.147, max 0.516 degrees;
signed mean -0.009 (no bias). 17 cards differ by more than 0.102 (the opt-in real-model test's tolerance above, quoted
for scale only), and 4 by more than 0.23. The angle between the two up vectors, which also sees a change of direction (up-vector angle: median 0.056,
up-vector p90 0.214, up-vector max 0.950 degrees), is largest on the same near-level card. The largest tilt differences:

| pano | verdict | sealed tilt | port tilt | difference |
|---|---|---|---|---|
| 1844421542956532 | fine | 0.814 | 0.298 | 0.516 |
| 1213572269953123 | fine | 9.982 | 9.602 | 0.380 |
| 1080980655645524 | fine | 4.914 | 4.656 | 0.258 |

The largest is a near-level card, where the direction is meaningless and the tilt is the length of a short vector; the
second is one of the two fine cards both sides flag, and it stays flagged.

**The study's own code, run again (added 2026-12-15).** The 0.23 degrees above was measured on 5 cards, so it could not
say whether a 0.516 gap on one of the 100 is the port or GPU noise. To settle that, the study's own `estimate` command
(sidewalk-auto-labeler at 26cdb2c, GeoCalib only, two passes, the same venv, the RTX 3070) was run once more over the
same 100 cards, after the J5 counts above were known. It was one run, and the port was not re-run. The output is
committed byte for byte (`study-rerun-estimates_2026-12-15.csv`, with its record in `study-rerun-run.json`); the
script's `repeat` step writes `study-rerun-score.json`, which the test recomputes and checks against this part.

At the fixed 7.73 the study's re-run flags 5 of 5 tilted cards and leaves 89 of 92 fine ones: **the study's own code
misses its own criterion by the same card the port does**. The per-card tilt gaps (degrees, all 100 cards; the last
column counts cards past the 0.23 the study quoted):

| pair | median | p90 | max | over 0.23 |
|---|---|---|---|---|
| study re-run vs stored | 0.030 | 0.124 | 0.410 | 3 |
| port vs stored | 0.029 | 0.147 | 0.516 | 4 |
| port vs study re-run | 0.030 | 0.119 | 0.442 | 3 |

The study's code is no closer to its own stored estimates than the port is: the median gaps are the same to the third
decimal, and the port is as close to the study's re-run as the two study runs are to each other. The study's 0.23,
from 5 cards, under-stated its GPU repeat spread on these 100: one more run of the same code moved 3 cards past it. The
cards that matter:

| pano | verdict | stored | study re-run | port |
|---|---|---|---|---|
| 1844421542956532 | fine | 0.814 | 0.493 | 0.298 |
| 1213572269953123 | fine | 9.982 | 9.917 | 9.602 |
| 1080980655645524 | fine | 4.914 | 4.885 | 4.656 |
| 9209845839061175 | fine | 7.730 | 7.848 | 7.804 |

The threshold card moved up in the study's own re-run, by more than the port moved it. The largest port difference is
a near-level card on which the study's two runs also differ by more than 0.23 degrees.

**Decision (2026-12-15, maintainer).** J5 passes. The criterion is recorded as **the study's counts at a threshold not
fitted to the same estimates**: a threshold chosen from one set of estimates sits on one card's value, so any re-run,
the study's own included, can flip that card. Both the port and the stored estimates give 5 of 5 and 90 of 92 at any
threshold from 7.804034 up to, but not including, 8.851.

**Not verified.**
- How far the study itself repeats on these 100 cards beyond one more run: the re-run above is a single sample of its
  spread, not a distribution.
- The port's own repeat on the 100: one run, deliberately (a second run chosen after seeing the first would be
  choosing the outcome).
- Which Pillow the study decoded with. Pillow 13.0.0 (this run) and 12.3.0 decoded all 100 cards to identical pixels
  when compared here, so the decoder is not a factor between those two. Only the 13.0.0 hashes are committed
  (`rgb_sha256`), so the comparison cannot be checked from this repo.

### Cost

Seconds per pano on this machine (RTX 3070, 8 CPU threads), wall clock including rendering:

| | 2048 wide | 13312 wide |
|---|---|---|
| Study, GPU | 6.4 to 9.0 | 6.5 |
| Port, GPU | 8.7 to 9.9 | 11.1 |
| Port, CPU | 44 to 47 | not run |

The port is slower than the study on the GPU at both widths: its 40 views go through numpy's `render_view` (float64
rays and bilinear weights) where the study used `cv2.remap`, and at native width it also box-reduces the whole pano
first. Ten GeoCalib calls are the rest. On the CPU the model dominates. These are single runs, not benchmarks; the plan's
single-frame-first speed-up is out of scope and would be measured against this port.

### Fixtures

The capture wrote the five inputs as lossless PNG (Pillow, `optimize=True`):

| File | Bytes |
|---|---|
| equirect-base.png | 2,234,154 |
| equirect-t10-d90.png | 2,107,338 |
| equirect-t45-d225.png | 2,316,487 |
| equirect-t81-d-6.png | 2,563,405 |
| equirect-t90-d0.png | 2,556,274 |
| **all five** | **11,777,658** (11.8 MB) |

**Only `equirect-base.png` is committed** (fixture decision (b), provisional; committing all five is the alternative).
The base pins the JPEG decode, which another Pillow or libjpeg build need not reproduce. The four rotations are rebuilt
from it by `capture.case_arrays` (`rotated_equirect`, pure numpy), and `golden_tilts.json` records the sha256 of every
case's RGB bytes, so the opt-in test checks each rebuild before it compares estimates. On the capture machine the
rebuild matched byte for byte under numpy 2.2.6 / Pillow 12.3.0, against the capture's numpy 2.5.4 / Pillow 13.0.0.
Both runs were on the same Windows machine; other platforms are unchecked, so the gated suite asserts only the base's
sha256, and a rebuild that differs elsewhere shows up as a failed sha256 in the opt-in test, not as a wrong estimate.
Lossless WebP of the base would have been 1,703,434 bytes (measured; not used, PNG is what both readers already
decode). `manifest.json` lists every committed fixture with its size and sha256.

## Departures from the study

- **The renderer** (above): `geometry.render_view` from one `box_reduce`, not `cv2.remap` at full width. At 2048 wide
  k = 1, so the reduction is a no-op on the golden cases; the native-width runs above are where it matters.
  `box_reduce` rounds the reduced pano to uint8 and `render_view` rounds again after sampling, so this path rounds twice
  where `render_view`'s own k > 1 path reduces in float and rounds once (a difference of at most about one grey level;
  the reduction rule and k are the package's).
- **Two surviving views that disagree** (J4 path only, provisional; added after review 1, narrowed after review 2).
  With two views the medoid's summed angles tie exactly, and the study took whichever rounded lower, so rotating both
  views could change which one came back (18 of 2,000 pairs in review 1's check). With exactly two views the start is
  now the lower sigma, then the first view. The fix round first applied a 1e-4 degree tie window at any view count;
  review 2 found four-view sets inside that window (8 of 300,000 widely spread random sets, 91 of 300,000 model-like
  ones), two of which then came back 13.5 and 12.8 degrees from the study's answer. The rule is now for two views only,
  so three or four views are the study's, near ties included, and both of those sets are tests. The alternative for
  Jon is to drop a frame left with two views that disagree.
- **Failed model calls (J4, provisional).** The study had none of this handling. A view whose sigma is exactly 0
  (GeoCalib's answer when its eigenvalue step fails, which the study then weighted highest) or not finite counts as 90
  degrees; a view whose up is not finite or zero is left out of the combination but its sigma still counts in the frame
  score; a frame whose call raises is dropped (`frame_raised`); a frame with no usable view, or whose views cancel
  (antipodal ups, no mean), is dropped (`frame_empty`). That last rule is my reading of the plan's "drops a frame",
  extended to the no-mean case; the plan did not name it. No frame left, or any failure in pass 2, raises
  `TiltEstimationError`. With no frame left, since review 1, pass 1's first raised error (or, if no call raised, the
  first empty frame) is chained to it and named in its message (a pass-2 failure is chained to its own error), so a systematic fault (a tensor on the wrong device, out of memory, outputs
  of the wrong shape) is not read as "this pano has no estimate". Since review 2 the kept error's frames are cleared:
  keeping it whole kept the failed call's locals, so a 1 GiB CUDA tensor allocated in a failing call stayed allocated
  through the other nine calls and after the return (1, 2 and 3 GiB after three estimates in a row, review 2's script,
  reproduced here on the GPU; 0 throughout after the fix). After the closing check, the "no frame left" exit also
  unbinds the kept errors in a `finally`: bound, the raised error's chain held the caller's pano through a cycle until
  a collection (the closing check measured 37 of 40 failing 5760-wide panos alive at once, 1,841 MB, under Python 3.12; its probe
  here under Python 3.11 gave 40 of 40, 1,991 MB, at cbad2b3, and 0 after the fix).
  Because none of these fired on the golden cases, they cannot account for any difference measured here.
- **One guard not carried over.** The study's `combine_ups` has a "nothing kept" fallback after the medoid test. Once
  non-finite ups are dropped, the medoid is always within its own tolerance, so that branch cannot run. The loop's own
  break (a re-centred mean that keeps nothing) is kept; it fires only when the views are opposite. 200,000 random trials
  (2 to 4 views, tilts 0 to 30 degrees, sigmas 0.05 to 15 degrees, log-uniform) found no other case; the search, run
  against the study checkout:

  ```python
  import sys, importlib.util, numpy as np
  spec = importlib.util.spec_from_file_location('st', sys.argv[1] + '/scripts/image_tilt_study.py')
  st = importlib.util.module_from_spec(spec); spec.loader.exec_module(st)
  rng = np.random.default_rng(0)
  U, ang = st.unit, st.angle_deg
  hits = 0
  for trial in range(200000):
      n = rng.integers(2, 5)
      ups = [st.up_from_tilt(rng.uniform(0, 30), rng.uniform(0, 360)) for _ in range(n)]
      s = np.exp(rng.uniform(np.log(0.05), np.log(15), n))
      Uu = U(np.asarray(ups)); s2 = np.maximum(s, 0.1); w = 1/s2**2
      medoid = Uu[int(np.argmin([ang(Uu, u).sum() for u in Uu]))]
      keep = ang(Uu, medoid) <= 3*np.maximum(s2, 2.0)
      for _ in range(2):
          m = U((Uu[keep]*w[keep,None]).sum(0))
          new = ang(Uu, m) <= 3*np.maximum(s2, 2.0)
          if not new.any():
              hits += 1; break
          keep = new
  print('hits', hits)   # 0
  ```

## The mutation pass

Each mutant was applied to the source, the four test files that touch it (`test_image_tilt.py`,
`test_image_tilt_torch.py`, `test_pano_pose.py`, `test_geometry.py`; 393 tests) were run in the Windows py3.11 venv, and
the source was restored. M1 to M18 are the plan's list; X1 to X7 were added. **No survivors.** The table is the run at 226bee0, the last code change; an earlier run at 17176a4 (386 tests) also had none. The test named is one of
those that failed; the count is all of them. The opt-in live test was skipped in every run, so no mutant was killed by the
real model.

| Mutant | Change | Tests failing | One of them |
|---|---|---|---|
| M1 | skip the 9-frame search (level frame only) | 32 | `TestEndToEnd::test_ninety_degrees_up_vector_only` |
| M2 | pick the highest-sigma frame | 24 | `TestEndToEnd::test_pass_one_alone_is_off_where_the_residual_is_large[...]` |
| M3 | score frames by the combined sigma, not the mean per-view sigma | 10 | `TestFrameSelection::test_the_lowest_mean_per_view_sigma_wins` |
| M4 | tie rule < to <= | 9 | `TestFrameSelection::test_a_tie_goes_to_the_first_frame` |
| M5 | drop pass 2 | 29 | `TestEndToEnd::test_pass_one_alone_is_off_where_the_residual_is_large[...]` |
| M6 | forget C @ up | 16 | `TestEndToEnd::test_the_final_estimate[...]` |
| M7 | build the candidate frames from the pose helpers | 7 | `TestFrames::test_every_candidate_matrix_is_the_studys_minimal_rotation` |
| M8 | swap down / forward in the camera conversion | 29 | `TestEndToEnd::test_the_final_estimate[...]` |
| M9 | flip x in the camera conversion | 16 | `TestEndToEnd::test_the_final_estimate[...]` |
| M10 | flip the roll sign in pose_from_up | 8 | `TestPoseFromUp::test_the_signs` |
| M11 | drop the 2 degree floor | 7 | `TestCombineUps::test_disagreement_inflates_the_sigma_by_the_reduced_chi_square` |
| M12 | 3 sigma to 2.5 | 7 | `TestCombineUps::test_antipodal_views_have_no_mean` |
| M13 | chi-square degrees of freedom 2(n-1) to (n-1) | 16 | `TestCombineUps::test_disagreement_inflates_the_sigma_by_the_reduced_chi_square` |
| M14 | plain mean instead of inverse-variance | 25 | `TestCombineUps::test_equals_the_study_on_random_views[...]` |
| M15a | a second box_reduce | 8 | `TestEndToEnd::test_the_port_reproduces_the_study[...]` |
| M15b | a different k (W // 2048) | 4 | `TestReduction::test_the_factor_and_one_box_reduce[...]` |
| M16 | BGR for RGB | 1 | `TestWhatTheModelSees::test_a_float_batch_in_0_1_nchw_rgb` |
| M17 | skip the checkpoint hash | 1 | `TestCheckpoint::test_the_wrong_hash_is_refused_before_any_load` |
| M18 | treat sigma 0 as a real value | 2 | `TestFailures::test_a_zero_sigma_is_a_failed_view_not_a_certain_one` |
| X1 | no torch version check | 4 | `TestCheckpoint::test_torch_below_2_6_is_refused[...]` |
| X2 | a GeoCalib at another commit accepted | 1 | `TestGeoCalibCommit::test_another_commit_is_refused` |
| X3 | gradients on during calibrate | 1 | `TestWhatTheModelSees::test_no_gradients_on_the_models_device_and_the_focal_prior` |
| X4 | a NaN up kept | 3 | `TestFailures::test_a_nan_up_drops_that_view` |
| X5 | the pass-2 frame from the pose helpers | 5 | `TestReplay::test_the_port_reproduces_the_study_from_its_own_model_calls[...]` |
| X6 | a raise in pass 1 ends the estimate | 4 | `TestFailures::test_a_frame_whose_call_raises_is_dropped` |
| X7 | the focal prior from the study rounded to 250 | 1 | `TestWhatTheModelSees::test_no_gradients_on_the_models_device_and_the_focal_prior` |

**Fix round (after review 1).** Review 1 ran 41 mutants of its own; seven survived (R06 the frame score over the
finite-up views only, R07 a zero up kept, R09a one rejection round, R09b three, R23 the focal prior left on the CPU,
R24 the batch left on the CPU, R32 an empty pano accepted). Each got a test, and the pass was re-run at db2354a with
those seven and seven for the fixes themselves (F1 the pass-1 error not chained, F2 the last error kept instead of the
first, F3 the download written straight to the cache path, F4 a bad download left in place, F5 the two-view tie by index
instead of sigma, F6 no tie tolerance, F7 no remedy named for a bad cached file) beside the 26 above: **40 mutants, 413
tests, no survivors.** The new ones are thin by design (one or two tests each, R09a four, R32 three); R09a and R09b
are killed only by four four-view sets found by searching 200,000 random sets, since one or three rounds change the
kept set in 82 and 1 of them.

**Fix round 2 (after review 2).** Review 2's 16 mutants left five alive: two equivalent (the download's second hash,
which this round removes, and the first error taken from frame 0 only), and three on the 1e-4 degree tie window (widened
to 0.01 and 0.5 degrees, and restricted to two views). The window is gone: the rule now applies to exactly two views,
so those three no longer exist as written. The pass was re-run at 61800d8 with the 40 above (F1, F2, F5 and F6
rewritten for the new code) and ten for this round: G1 an empty frame named over a raised error, G1b a falsy first
error replaced, G2a the kept error not cleared, G2b its chain not cleared, G2c the kept errors not dropped after pass 1,
G2d the raised error kept whole, R22a the two-view rule at every view count, G3a a lost rename always raising, G3b a
lost rename used unverified, G4 the download hashed twice. **50 mutants, 425 tests, no survivors.** Tests failing per new mutant: G1 1, G1b 1,
G2a 3, G2b 1, G2c 1, G2d 3, R22a 18, G3a 2, G3b 1, G4 1; the rewritten F1 5, F2 2, F5 1, F6 1.

**After the closing check.** Seven mutants of the memory fix in 5b7708b (what its `finally` clears) were run against the
two image_tilt test files: all killed, by one or two tests each. With that fix's three tests the four files collect 428.
One mutant of the next review's survived: the failure counts in the "no candidate frame" message replaced by `{}`. Two
tests pin those counts since 2026-12-24, and both fail on it.

The thin ones are the wrapper's (M16, M17, X2, X3, X7: one test each), which is what those tests are for: each pins one
step of the study's tensor conversion or one refusal, and nothing else in the suite sees it.

## Wrong turns

- **One test sat on a four-way tie, and failed on Apple silicon** (2026-12-24).
  `test_the_final_up_is_pass_two_in_the_levelled_frame` leaned all four views by one angle, 5.7 degrees, each toward its
  own forward. Their summed angles then tie, the rejection keeps only the medoid, and the last bit picked another view
  than on Windows and on CI's Linux. The four views now lean by different angles. The estimator is unchanged: its
  medoid keeps the study's behaviour on a tie of three or four views (the open J4 question).
- **The J5 section first said the study sealed its estimates before the cards were rated.** The study calls them sealed
  because they were set aside before being joined to the verdicts, not before the rating. They were computed after it,
  by code frozen before the ratings were exported (the J5 section has the times). The counts are unchanged, but the
  sentence claimed a stronger design than the study had.
- **J5's first launch stopped before any card was used**: the guard that refuses to write inside the panorama
  directory compared a `C:` path with a `D:` one, and `os.path.commonpath` raises on two drives. It now treats another
  drive as outside (a test pins it). No model call had been made; the second launch is the only run.
- **J5's committed-run test first compared the recomputed summary bit for bit**, and CI (Linux) failed it: the
  up-vector p90 differs from Windows in the 12th significant digit. It now compares to a relative 1e-9, the same
  lesson as the transcription test before review 1.
- **The plan said an 8192-wide pano reduces by k = 4. It is 5**: `View(0, 0, 90, 512, 512).reduction_factor(8192)`
  returns 5 (2048 gives 1, 5760 3, 13312 8, 16384 10). Test 7 asserts the measured value; the plan's figure was a
  hand estimate.
- **Test 6 as planned could not pass in the test venv, and I blamed the wrong thing** (the renderer section above). I
  checked the 3 to 5 grey-level differences against an exact sample of the study's map, found the geometry agrees to
  rounding, and put the rest down to `cv2.remap`'s fixed-point weights. True only of OpenCV 4: the venv I measured in
  had 4.12.0, while the study and the capture ran 5.1.0, where the plan's one-grey-level bound holds. Review 1 found
  it; the cv2 bound now follows the OpenCV version.
- **The fixture images came to 11.8 MB**, over the 10 MB line the brief set, so they were held back pending a decision
  (below, "Fixtures"). The opt-in test was then run with no PNG present, and `case_arrays` rebuilt every input to the
  golden sha256 under a different numpy and Pillow, which settled it: only the base is committed.
- **Test errors of my own, fixed before the code they test was committed:** a NaN-up case expected three views kept
  but got one, because the other three views were built leaning toward each camera's own +x, which lands at four
  different world bearings that reject one another (now level); a zero-sigma case asserted a shift under 1e-6 degrees
  where the true shift is about 4e-4; the rounding-edge guard in test 7 had a wrong condition; and a camera-ray grid did
  not match the `[2::4, 2::4]` sampling it was compared with.
- **A first `ValueError` from a fake model counted as an empty frame**, because the empty-frame path also raised
  `ValueError`. It now has its own exception class, so a model's `ValueError` is `frame_raised`, as the rule says.
- **I asserted the transcription bit for bit, and CI's Linux disagreed in the last bits** on three of the five cases
  (the first CI run on the PR): numpy's float64 arithmetic is not bit-identical across platforms. The test now holds it
  to 1e-12. Test 5, the port's replay at 1e-9, passed there unchanged.
- **The contract test could not run in the study's venv**, which has no `backoff` (the repo's conftest imports the GSV
  fetcher). It ran in a separate scratch venv mirroring the weekly job (Python 3.12, CPU torch 2.15.0, kornia 0.9.2,
  GeoCalib at the pin with `--no-deps`): 5 passed. The study's venv was left as it was.
- **The first golden case is a near tie.** The base scene's level frame wins by 3.4%, so the most ordinary case, an
  untilted pano, is not asserted in the opt-in test. It is still replayed in test 5.

- **Review 1 found two faults in the wrapper and the loop, fixed in the fix round:** a pass-1 failure in every frame
  raised with no cause (reproduced with a fake and, by the reviewer, on the GPU with the focal prior left on the CPU),
  and a bad checkpoint download stayed at the cache path, upstream's own by default, so every later call failed the
  same way. The download now lands under a temporary name and is renamed into place only once it verifies. Its
  mutation pass also left seven mutants alive (one or three rejection rounds, the frame score over finite-up views only,
  a zero up kept, the batch or focal prior left on the CPU, an empty pano accepted); each now has a test that kills it.
- **Two of the fix round's own changes needed fixing again (review 2).** The tie window reached four views (above),
  and the error chaining kept the failed call's GPU memory alive and could name an empty frame over the model's real
  error. A third, smaller one: the cold download was hashed twice, and on Windows a second process losing the rename
  raised `PermissionError` (reproduced with two real processes) instead of using the file the first one put there.
  Each now has a test that failed first.

## What changed

`sidewalk_panorama_tools/image_tilt.py`, `pano_pose.up_from_pose` / `pose_from_up` (also in `pose`), the `[tilt]` extra,
version 1.6.0 (1.5.0 until #276's review sheet was released under that number; `run.json` records the version the J5 run
used), the three test files, the fixtures, the CI steps (the package job runs both image_tilt test files at
Python 3.10 and checks the base install in the wheel step; the weekly job installs GeoCalib at the pin and requires the
contract test), the docs and the guidance: the commits on the PR for #270 PR A.

## Open questions

- **J1 to J4 and J6 are provisional** (the PR body lists them): GeoCalib by `--no-deps` at a pinned commit, the weights
  from upstream's release page into its own cache, torch 2.6 or newer, the failure rules above, and the sample pano as
  the only fixture imagery, with only its 2048-wide base committed as PNG (all five PNGs, 11.8 MB, is the alternative).
- **J5 (run 2026-12-13) passes, by the maintainer's decision of 2026-12-15.** At the fixed 7.73 the port gives 5 of 5
  tilted and 89 of 92 fine against section 8's 90 of 92. The one card is the study's threshold itself (its stored tilt
  is 7.73), and the study's own code, run once more on the same cards, flips the same card (the J5 section above). The
  criterion is now the study's counts at a threshold not fitted to the same estimates.
- **What is still not validated.** The parity cases are one scene from one rig. J5 adds the study's 100 cards, from nine
  cities, at the study's 2048 width: there the port agrees with the study's stored estimates (median 0.029, max 0.516
  degrees) and, at the fixed 7.73, with all but one of the study's calls. That is agreement with the study and with one
  rater's fine / tilted verdicts, only five of them tilted, not a measured angle error on those rigs. 7.73 was chosen on
  these same cards, so neither it nor any other threshold is validated on new ones. Tilts past 90 degrees are not
  validated at all.
