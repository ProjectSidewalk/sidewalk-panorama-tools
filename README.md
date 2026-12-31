<p align="center">
  <img src="assets/banner.jpg" alt="A stitched Street View panorama with one crop window highlighted, beside the curb-ramp crop it produces" width="100%">
</p>

# sidewalk-panorama-tools

[![Tests](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/actions/workflows/tests.yml/badge.svg)](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/actions/workflows/tests.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/)

Python tooling that turns [Project Sidewalk](https://github.com/ProjectSidewalk/SidewalkWebpage)'s
crowdsourced accessibility labels into machine-learning data: it downloads the Google Street View,
Mapillary and Panoramax panoramas those labels sit on, downloads Google's depth maps for them, and cuts one image per label
out of the panorama. It runs unattended every night, per city, across ~50 deployments.

| Tool | What it does |
|---|---|
| [`DownloadRunner.py`](docs/downloader.md) | Downloads panoramas and depth maps for one city into a pano store. Actively maintained; this is the one in production. |
| [`CropRunner.py`](docs/cropper.md) | Cuts one 3:2 crop per label out of the downloaded panoramas. Works, but is being replaced — bugs may linger. |
| [`scrape_queue.py`](docs/downloader.md#nightly-deployment) | Runs the whole fleet as one serialised queue from a single cron line, instead of a crontab slot per city. |
| [`cron_notify.py`](docs/ops.md#hearing-about-a-bad-night) | The alarm channel: runs the queue under cron and hands its output to a delivery command when there is any, for a host that cannot send mail. |
| [`log_analyzer/analyze.py`](docs/log-analyzer.md) | Watches the nightly run across every city and exits nonzero when one looks broken. |
| [`check_cvmetadata_schema.py`](docs/api-fields.md#checking-the-contract-against-a-live-deployment) | Asks a live deployment which `cvMetadata` fields it serves and exits nonzero when one `CropRunner` requires, or records as a crop's provenance, has stopped arriving. The one thing here that talks to a deployment on purpose — the suite is network-free, so nothing else can see an upstream rename. |
| [`migrate_depth_artifacts.py`](docs/depth.md#migrating-a-pre-v2-store) | One-off, idempotent rewrite of depth artifacts written before the v2 format. |
| [`refetch_panos.py`](docs/ops.md#repairing-fover-era-panoramas) | One-off, idempotent re-fetch of panoramas downloaded at half resolution, replacing one only when the replacement is strictly better. |
| [`readmit_dimless_writeoffs.py`](docs/ops.md#re-admitting-the-dimensionless-write-offs) | One-off: removes the `downloaded=0` ledger rows written for GSV panos that had no width/height before #184, so the next run asks Google for them. Dry run by default; keeps a backup and the removed rows. |
| [`scan_black_bands.py`](docs/ops.md#edge-black-bands) | Read-only, idempotent sweep that measures the exact-black band along each stored panorama's bottom and right edges and lists the panoramas with a deep one. It also records each panorama's `seam_mae`, whether its left and right edges meet (a check for files cut short, recorded here and flagged by the downloader on new stitches). |
| [`downscale_panos.py`](docs/ops.md#display-copies-of-wide-panoramas) | Idempotent sweep that writes the 8192 px display copy beside every wider panorama (or, with `--min-width`, only the ones wider than that). **Neither downloader writes one** — that was switched off on 2026-09-09, so this is the only writer that creates one, and it runs only when you run it. |

## Quick start

```bash
git clone https://github.com/ProjectSidewalk/sidewalk-panorama-tools.git
cd sidewalk-panorama-tools
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\Activate.ps1
pip install -r requirements.txt -c constraints.txt
pip install --no-deps -r requirements-nodeps.txt -c constraints.txt
```

`-c constraints.txt` installs the exact versions production runs (Python 3.12). Drop it if a pin has no wheel
for your Python: numpy 2.2.6 and scipy 1.15.3 stop at 3.13, so on 3.14 they would build from source. `streetlevel`
is installed on its own, with `--no-deps`, so that the torch and CUDA wheels it declares but never imports are not
([#237](https://github.com/ProjectSidewalk/sidewalk-panorama-tools/issues/237)). See
[docs/downloader.md](docs/downloader.md#install).

Download a city's panoramas and depth maps into `/srv/panos/columbus-oh`:

```bash
python3 DownloadRunner.py sidewalk-columbus.cs.washington.edu /srv/panos/columbus-oh
```

Collaborators the Project Sidewalk team has issued SFTP credentials can copy already-scraped panoramas instead
of downloading them — see [Pulling from the Project Sidewalk pano store](docs/downloader.md#pulling-from-the-project-sidewalk-pano-store).
Without that flag, the default is to download from the imagery provider yourself.

Then cut a crop for every label in that city:

```bash
python3 CropRunner.py -d sidewalk-columbus.cs.washington.edu --city columbus-oh \
  -s /srv/panos/columbus-oh -o /srv/crops
```

The server name is any deployed city — visit one to get the dropdown listing the rest. Both tools resume:
re-running skips whatever is already on disk, so an interrupted run costs nothing but the interruption.
Budget a run with `--max-runtime MINUTES`, and see [the downloader docs](docs/downloader.md#nightly-deployment)
for the nightly cron form.

**Perspective views of a label from another project.** `CropRunner.py` cuts equirect windows. A project that
needs a true perspective (gnomonic) view of a label instead, with the rig-tilt correction from #54, can
`pip install` this repo's `sidewalk_panorama_tools` package (numpy only) and call `label_view` /
`render_view`. sidewalk-validator-ai and sidewalk-ai-api pin it so training and serving use the same
framing. See [docs/geometry.md](docs/geometry.md).

> **Requirements** for the scraper and cropper: Python 3.12+ and ~2 GB RAM (a 16384×8192 panorama is 384 MB decoded). Linux is the
> supported production platform; macOS and Windows are fine for development, and install without a
> compiler. **No Docker** — the image and its sshfs entrypoint were
> [retired from the repo in Aug 2026](docs/history.md#the-docker-image-aug-2026), and from the production box
> in Sep 2026.

## Documentation

| | |
|---|---|
| [Downloader](docs/downloader.md) | Install, options, runtime budgets, imagery sources, `config.py`, the nightly queue, and pulling from the pano store |
| [Cropper](docs/cropper.md) | Crop geometry, the two preflights, outcome taxonomy, and what to know before training on the crops |
| [Geometry package](docs/geometry.md) | The pip-installable `sidewalk_panorama_tools`: a perspective view of a label with rig-tilt correction, views cut from store files, the store layout, the GSV tile fetcher, and Depth Anything V2 metric depth with the depth-sized crop, for other projects |
| [Review sheets](docs/review-sheet.md) | The package's page builder for rating image cards by hand: verdicts, notes, a zoom view, browser storage and a JSON export |
| [Depth maps](docs/depth.md) | The `.npz` artifact format, the plane fields, migration — and **what the depth product is and isn't** |
| [Ops](docs/ops.md) | Storage layout, the resume ledgers, the 20-column `log.csv`, how a crashed run reads, and operating the production host (deploy, rollback, adding a city) |
| [Log analyzer](docs/log-analyzer.md) | SFTP setup, the per-city health checks, and the depth backfill report |
| [API fields](docs/api-fields.md) | Every column of `/adminapi/panos` and `/adminapi/labels/cvMetadata`, plus the label type IDs |
| [Testing](docs/testing.md) | What the suite covers and the three ways it is deliberately unusual |
| [History](docs/history.md) | What we removed and why |
| [Contributing](CONTRIBUTING.md) | Setup, conventions, and good first improvements |

## The pano store

One directory per city, sharded by the first two characters of the pano id:

| Path | What |
|---|---|
| `<pano_id[:2]>/<pano_id>.jpg` | Stitched panorama |
| `<pano_id[:2]>/<pano_id>.depth.npz` | Depth artifact |
| `<pano_id[:2]>/<pano_id>.w8192.jpg` | Display copy of a panorama wider than 8192 px (no longer written by the downloaders) |
| `pano_id_log.csv` | Image ledger — a row means the outcome is permanent, and carries when the source answered (blank when a file was already on disk) |
| `depth_log.csv` | Depth ledger — likewise |
| `log.csv` | One 20-column row per run |
| `scrape.log` | Rotating run log |

Transient failures deliberately leave no ledger row, so they retry on the next run; the files on disk are the
ground truth. Details in [Ops](docs/ops.md).

## Before you build on the depth maps

The depth map is **Google's plane-based model of the scene, not a measurement of it**. Vehicles, people, and
vegetation are absent — a ray aimed at a parked car returns the ground behind it. `-1` means "no plane" (sky,
*or* anything unmodeled), not "far away". Curb ramps sit ~0.15 m above the modeled road surface, which is a
bias, not noise. Read [What the depth product is (and isn't)](docs/depth.md#what-the-depth-product-is-and-isnt)
first.

## Reports

[`reports/`](reports/README.md) holds write-ups of the data-driven investigations behind the thresholds and
behaviours in this repo — what was measured, how, what came out, and what changed as a result, wrong turns
included. Each one commits the data it cites and the script that produced it, and is pinned by tests, because
a conclusion about external behaviour gets re-argued months later when nobody can reproduce the original
measurement.

Recent examples: [what the seam fix reaches](reports/2026-08-10-crop-geometry-review.md) (1.52% of 438,410
labels), [the click-noise floor](reports/2026-08-09-click-noise.md) (σ ≈ 0.3°/axis between users), and
[the first Mapillary city](reports/2026-08-11-mapillary-census.md). The [index](reports/README.md) lists all
of them.

## Tests

```bash
pip3 install -r requirements.txt -r requirements-dev.txt -c constraints.txt -c constraints-ci.txt   # and the pytest CI runs
pip3 install --no-deps -r requirements-nodeps.txt -c constraints.txt
python3 -m pytest tests
```

Network-free, `streetlevel` stubbed, run on Ubuntu 24.04 / Python 3.12 in CI for every push and pull request.
See [docs/testing.md](docs/testing.md).

## Contributing

Issues and pull requests are welcome — see [CONTRIBUTING.md](CONTRIBUTING.md) for setup and the conventions
this repo holds itself to (tests first, data committed alongside findings, and a dated write-up for anything
data-driven).

## Related

* [SidewalkWebpage](https://github.com/ProjectSidewalk/SidewalkWebpage) — Project Sidewalk itself, and the
  source of the labels these tools consume.
* [RampNet](https://github.com/ProjectSidewalk/RampNet) — curb-ramp detection trained on 210k+ auto-annotated
  panoramas.
* [label-latlng-estimation](https://github.com/ProjectSidewalk/label-latlng-estimation) — estimating a label's
  real-world latitude and longitude from its position on the panorama.

---

Built by the [Makeability Lab](https://makeabilitylab.cs.washington.edu/) at the University of Washington.
