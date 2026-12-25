# The monocular depth wrapper: bit parity with upstream, and the real checkpoint's golden depths

*2026-12-08, #222 step 3; the GPU section added 2026-12-09. Module: `sidewalk_panorama_tools.mono_depth` (docs/geometry.md, "Monocular depth and the
crop"). Fixtures: `tests/fixtures/mono_depth/`. Tests: `tests/test_mono_depth.py`, `tests/test_mono_depth_torch.py`.*

## The question

sidewalk-validator-ai (training) and sidewalk-ai-api (serving) each run Depth Anything V2 on a label view and size the
AI crop from its centre depth, `int(6100 / d)`. This step moves both halves into the installable package so they are
written once. Two things had to be shown before that is worth anything:

1. **The wrapper is upstream's code.** It cannot call upstream's `infer_image`, which moves its input to cuda or mps
   whatever device the model is on, so it rebuilds the preprocessing from upstream's own transforms. Rebuilt code can
   drift from what it copies.
2. **The pinned file gives the depths the deployed models were trained on.** Random weights can prove (1) and nothing
   about this.

## Method

**Parity on the real architecture, in CI.** Test 16 builds upstream's vendored `vits` model with seeded random weights,
saves them, pins that file, loads it through the wrapper, and compares `infer` with upstream's `infer_image` on a square
and a non-square input. Test 15 compares the tensor that reaches the model with upstream's `image2tensor`, bit for bit,
for BGR and RGB input.

**The real checkpoint, once, on a development machine.** `tests/fixtures/mono_depth/capture.py` ran the pinned vitb file
(revision `e96fd0c8cedf1825a55b9c61309f754982948df0`, sha256 `4dad67a7cc10b462bca48e6b8569c762b8eb3c1adada170a3851a6d3ba37bb3e`,
389,964,656 bytes, downloaded at that revision and hashed before use) on CPU. Input: `samples/sample_pano.jpg`
(13312 x 6656), prepared as both consumers prepare a stored pano (`cv2.imread`, `cv2.resize` to 8192 x 4096 with
`INTER_LINEAR`), then 16 label views, `label_view(x_norm, y_norm, fov_h_deg=90.0, size=2048)` with no tilt (the sample
has no pose record), rendered by `render_view`. The 16 points (curbs, crosswalk paint, manholes, sidewalk, a mailbox,
road, near and far) were **chosen by eye before any depth was seen**; this is a sample of label-like points on one
pano, not a sweep. For each view the capture records the centre depth, the half-width, whether `infer` equals
`infer_image` bit for bit, and whether RGB input equals BGR input.

It ran twice on the same machine (x86_64, 8 torch threads, no xformers): with the versions CI pins (torch 2.13.0,
torchvision 0.28.0, opencv-python-headless 4.12.0.88, numpy 2.2.6) and with torch 2.12.1, torchvision 0.27.1,
opencv-python-headless 5.1.0.95 and numpy 2.5.0.

## Results

**Bit parity holds everywhere it was checked.** Test 16 (seeded vits, two input shapes) and all 16 real-checkpoint
views: `infer` equals upstream's `infer_image` bit for bit on the CPU, and RGB input equals the same pixels as BGR. The
review of the plan had run the same comparison on a scratch build before any code existed; it held then too.

**The two environments agree to the last bit.** All 16 centre depths are identical between torch 2.13.0 / OpenCV 4.12
and torch 2.12.1 / OpenCV 5.1. So this capture cannot say how far a depth moves across versions; the only measurement
of that is the validator's, 1.8 mm between torch 2.7.1 and 2.14.1. The committed tolerance is **5 mm**, about 2.8 times
it.

**Golden views must sit away from a truncation boundary.** `int(6100 / d)` changes every `d**2 / 6100` metres: 1.6 cm at
10 m, 6.6 cm at 20 m. A view is golden only when its half-width is the same at `d - 5 mm`, `d` and `d + 5 mm`. 14 of the
16 are; two are within a millimetre of a bin edge and are kept as `near_boundary` (measured, not asserted):

| View | x_norm | y_norm | Centre depth (m) | 6100 / d | Half-width (px) | Distance to the nearest bin edge (mm) | Asserted as |
|---|---|---|---|---|---|---|---|
| manhole-right | 0.920 | 0.830 | 9.2014 | 662.9409 | 662 | 0.8 | near boundary |
| road-near | 0.550 | 0.800 | 9.6584 | 631.5738 | 631 | 6.5 | golden |
| manhole-left | 0.278 | 0.704 | 13.2192 | 461.4491 | 461 | 12.9 | golden |
| stop-line-right | 0.960 | 0.660 | 14.7344 | 413.9979 | 413 | 0.1 | near boundary |
| curb-right | 0.860 | 0.630 | 17.2560 | 353.5002 | 353 | 24.4 | golden |
| crosswalk-left | 0.060 | 0.620 | 17.6532 | 345.5463 | 345 | 23.1 | golden |
| road-centre-line | 0.440 | 0.620 | 18.6253 | 327.5107 | 327 | 27.8 | golden |
| mailbox | 0.894 | 0.578 | 19.6213 | 310.8861 | 310 | 7.2 | golden |
| curb-cone | 0.215 | 0.580 | 24.7348 | 246.6163 | 246 | 38.4 | golden |
| corner-curb | 0.330 | 0.585 | 26.1015 | 233.7026 | 233 | 33.2 | golden |
| sidewalk-right | 0.790 | 0.560 | 33.8661 | 180.1209 | 180 | 22.7 | golden |
| house-steps | 0.600 | 0.560 | 38.7338 | 157.4851 | 157 | 119.7 | golden |
| sidewalk-church | 0.120 | 0.540 | 54.6730 | 111.5724 | 111 | 208.8 | golden |
| road-far | 0.495 | 0.520 | 76.9408 | 79.2817 | 79 | 274.4 | golden |
| side-street-far | 0.745 | 0.515 | 78.2520 | 77.9532 | 77 | 46.9 | golden |
| sidewalk-far-left | 0.020 | 0.515 | 78.9840 | 77.2308 | 77 | 236.7 | golden |

Distance to the nearest bin edge is `min(d - 6100 / (h + 1), 6100 / h - d)`, from `golden_depths.json`.

**An observation, not a finding.** The near-ground depths read well beyond what flat ground under a car-mounted camera
would give: `manhole-right` sits about 59 degrees below the horizon and the model says 9.2 m. The comparison with
upstream is bit-exact and the input is prepared as the API prepares it, so this is the model's output on this view, not
a wrapper fault. The constant 6100 was tuned on depths from the same model (sidewalk-validator-ai#21), so a consistent
scale is absorbed by it; whether it is consistent is that issue's question, not this step's.

## On a GPU (added 2026-12-09)

**Why.** Everything above ran on a CPU, and both consumers train and serve on GPUs. Review 1 of the PR found that the
capture refused to compare with upstream on any machine with a GPU; once that was fixed, the same capture ran on one.

**Method.** One Slurm job on an NVIDIA A40 GPU on the lab's cluster (compute capability 8.6), from the PR head's
`git archive` (7067ae5), with the same vitb file (sha256 re-checked on the node). Software matched the golden file's
except for the CUDA builds of torch and torchvision and the Python patch release (3.12.16 against 3.12.10): torch 2.13.0+cu130 (CUDA 13.0, cuDNN 9.20, driver 580.196.11), torchvision
0.28.0+cu130, opencv-python-headless 4.12.0.88, numpy 2.2.6, Python 3.12.16, Linux x86_64. TF32 and cuDNN were left
at PyTorch's defaults, as a consumer runs them: TF32 on for cuDNN convolutions, off for matmuls, no cuDNN benchmark or
deterministic mode; xformers absent. The job ran the capture twice with `--device cuda`, then once on the same node's
CPU. All three files are committed beside the golden one, and `TestOtherMachines` in `tests/test_mono_depth.py` checks
the figures below against them.

**Results.**

- **On the GPU the wrapper is still upstream's code bit for bit**: on all 16 views, `infer` equals upstream's
  `infer_image` run on the same GPU, and RGB in equals BGR in.
- **Every depth moved, by at most 1.86 mm** (`stop-line-right`; 1.74 mm over the 14 golden views, `sidewalk-right`).
  **No half-width of the 16 changed.** For the two near-boundary views that is partly luck, not robustness:
  `manhole-right` started 0.82 mm above its bin edge, moved 0.72 mm toward it and kept its half-width with 0.10 mm to
  spare, while `stop-line-right` (0.075 mm of room) moved 1.86 mm away from its edge. The 5 mm tolerance holds with 2.7
  times margin over all 16 (2.9 over the 14 golden views), so it stays.
- **The GPU is deterministic run to run**: the two runs gave the same depths to the last bit.
- **Another x86_64 CPU moves less than a GPU**: the node's CPU, on Linux, differs from the golden file's Windows
  machine by at most 0.019 mm (3 of 16 identical), with no half-width changed. That is this repo's first
  cross-machine CPU measurement, and it is about a hundred times smaller than the GPU's.

| View | CPU golden (m) | A40 − golden (mm) | Other CPU − golden (mm) | Half-width |
|---|---|---|---|---|
| manhole-right | 9.2014 | -0.715 | +0.003 | 662, same |
| road-near | 9.6584 | +0.572 | -0.003 | 631, same |
| manhole-left | 13.2192 | +1.361 | +0.001 | 461, same |
| stop-line-right | 14.7344 | +1.860 | +0.007 | 413, same |
| curb-right | 17.2560 | +1.211 | +0.000 | 353, same |
| crosswalk-left | 17.6532 | +0.795 | -0.002 | 345, same |
| road-centre-line | 18.6253 | +0.103 | -0.006 | 327, same |
| mailbox | 19.6213 | +0.608 | -0.002 | 310, same |
| curb-cone | 24.7348 | -0.261 | +0.002 | 246, same |
| corner-curb | 26.1015 | +0.736 | -0.006 | 233, same |
| sidewalk-right | 33.8661 | +1.736 | +0.004 | 180, same |
| house-steps | 38.7338 | -0.053 | -0.008 | 157, same |
| sidewalk-church | 54.6730 | +1.339 | -0.019 | 111, same |
| road-far | 76.9408 | +0.008 | -0.008 | 79, same |
| side-street-far | 78.2520 | +1.656 | +0.000 | 77, same |
| sidewalk-far-left | 78.9840 | +0.511 | +0.000 | 77, same |

**Not measured.** Whether TF32 is the source of the GPU's millimetres (a run with `torch.backends.cudnn.allow_tf32 =
False` would say); other GPU models; Apple's mps; arm64. Also, from review 2 of the PR:

- Only the centre pixel of 16 views of one panorama was compared, not whole depth maps.
- The Linux CPU run differs from the golden one in several things at once (operating system, CPU, torch build, 4
  threads against 8), so its 0.019 mm cannot be put on any one of them; neither machine's CPU model is recorded.
- Repeatability is two processes in one job on one card. The second run's file is byte-identical to the first and
  carries no time or run id, so the repository alone cannot tell a repeat from a copy (the job log can).
- "As a consumer runs them" is a code search, not a measurement: review 2 found no TF32, cuDNN benchmark or autocast
  switch in sidewalk-validator-ai, and in sidewalk-ai-api only inside its bundled DINOv2 training and evaluation code.

## What the consumer repos hold, against what the issue said (checked 2026-12-08)

The inventory row in #222 was out of date:

- sidewalk-validator-ai (99310d8) and sidewalk-ai-api (f189264) already agreed on `vitb`, `vkitti`, 80 m, the upstream
  commit (a561b84, a submodule in both) and the 518 px input. So this step fixes no live skew; it writes the agreed
  behaviour down once, with pins and tests.
- Both hand the model BGR. The validator renders RGB and flips it inline in several files; the API renders BGR.
- A third copy lives in RampNet `scripts/analysis/validator_score_258.py`, with RampNet's float32 reciprocal form of the
  rule.
- Nothing pinned the checkpoint in code: each copy loaded by file name, the Hugging Face revision lived in a `wget` line
  and the sha256 in a doc, and ViT-L's revision was unpinned. All three are pinned now.
- The crop (centre, clip, 640 px long side, `cv2.INTER_CUBIC`) was repeated in the validator (called from six files),
  the API and RampNet. Test 5 holds the package's arithmetic against line-by-line transcriptions of the validator's
  `centre_crop` and the API's handler, swept over depths 0.3 to 80 m and eight view sizes.
- The `#186` the issue text cites is CropRunner's v2/v3 sizing, a different rule; the reference for this one is
  sidewalk-validator-ai#21.
- sidewalk-auto-labeler and sidewalk-tagger-ai do not use Depth Anything (the auto-labeler's `depth.py` reads Google's
  depth maps), one reason the module is `mono_depth` and not `depth`.

## What each consumer replaces

Each consumer moves in its own PR, not this one:

- **sidewalk-ai-api**: `DepthEstimator` and `depth_sized_crop` (or `centre_depth_m` + `crop_half_px` + `centre_crop`)
  from `sidewalk_panorama_tools.mono_depth`, with `color_order='BGR'`. `sidewalk_ai_api/depthanything.py`, the crop
  arithmetic in `main.py` and the `Depth-Anything-V2` submodule go. `download_models.sh` becomes `fetch_checkpoint()`
  at build time (it works with the image's `HF_HUB_OFFLINE=1`). The package stays installed bare, with the API's own
  torch, torchvision and `opencv-python`.
- **sidewalk-validator-ai**: the same names replace `load_depth_model`, `DEPTH_MODEL_CONFIGS`, `DEPTH_DATASET`,
  `DEPTH_MAX_M`, `CROP_DEPTH_CONSTANT`, `depth_sized_crop` and `centre_crop` in `data_generation.py` and their uses
  elsewhere; `color_order='RGB'` replaces the inline flips; the submodule and the `sys.path` edit go;
  `tests/test_depth_vendoring.py` goes or reads `UPSTREAM_COMMIT`; run records can store `provenance`.
- **RampNet**: `scripts/analysis/validator_score_258.py` can take the wrapper and the rule. It reproduces serving at an
  older API commit, float32 rule included, so whether it moves is that repo's call.
- The two consumers pin 1.0.0 today and must re-pin together.

## Wrong turns

- **Two crop-rule tests in the first draft of the plan would have passed against a wrong implementation**, found by the
  plan's review. A float32 depth of 61.0 catches RampNet's reciprocal form (99 against 100) but not a dropped `float()`
  conversion: 6100 / 61 is exact in float32 too. The added case, `float32(0.3000049293041229)`, gives 20333 without the
  conversion and 20332 with it. And a quotient of 100.5 cannot separate truncation from rounding, because Python rounds
  half to even; the test uses 100.7.
- **Neither float32 case catches a float64 reciprocal**, `int((1 / float(d)) * 6100)`, which agrees with the rule on
  both. Found while writing the tests; `d = 6100 / 98` gives 97 against 98, and a third case was added.
- **The mutation pass found two survivors**, both fixed: dropping the `torchvision` import check survived because
  `fetch_checkpoint`'s message names the `[depth]` extra too (the test now requires "torchvision" in the message); and
  accepting a NaN depth survived because the quotient check refuses it anyway (the test now requires the depth itself to
  be named).
- **Two of my own test expectations were wrong at first:** a non-square crop of 1600 x 1024 resizes to 640 x 409, not
  640 x 320; and the stand-in model's own dtype cast counted as a device move in test 13. Both were test errors, not
  module errors, and are fixed in the commit that added the module.
- **The capture harness refused to run its comparison on any machine with a GPU** (review 1 of the PR), because
  upstream's `infer_image` picks cuda or mps by itself; I had treated that as a reason to refuse rather than to make
  upstream's rule pick the estimator's device. Fixed before the GPU run, which needed exactly that.
- **A capture across two software versions on one machine does not measure version drift** if the two agree bit for bit,
  which they did. The tolerance therefore rests on the validator's earlier measurement, not on this one.

## What changed

The module, the vendored subtree with its manifest, the `[depth]` extra, the CI installs and checks, the docs, and
version 1.4.0: the commits on the PR for #222 step 3.

## Open questions

- Whether the near-ground depth scale above is consistent across views (sidewalk-validator-ai#21).
- Two cross-machine measurements now exist (an A40 GPU, 1.86 mm; another x86_64 CPU, 0.019 mm; "On a GPU" above).
  arm64, Apple's mps and other GPU models are still unmeasured, and so is the GPU figure's cause. The known one-grey-level `INTER_CUBIC` difference between arm64 and x86_64 OpenCV builds is
  documented in docs/geometry.md, not measured here.
