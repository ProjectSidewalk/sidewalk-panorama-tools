"""Tests for DownloadRunner.py: subprocess runs of the whole script, plus in-process calls.

Subprocess tests: the unsupported-source pano CSV filters every pano out before any phase runs, so those runs
exercise argument parsing, phase orchestration, and log.csv writing with no network I/O. The gsv-source CSVs
feed the budget tests: those runs stub the per-pano download (via a driver script for subprocess runs) and cap
the depth phase at 0 requests, so they count what the image phase actually downloads — still no network I/O.

In-process tests: since #52.1 the module imports inertly (argv, filesystem, logging, and signal setup all live
in main()), so tests import it normally and either call main() with a controlled argv — after replacing
DownloadRunner.download_pano, bound at its import by `from downloaders import ...` — or call the phase
functions directly with plain arguments.
"""

import ast
import csv
import json
import itertools
import logging
import logging.handlers
import os
import re
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

import io
import requests
from PIL import Image

import downloaders
from sidewalk_panorama_tools import gsv_tiles
import downloaders.common
import DownloadRunner

import pytest

from conftest import posix_only
from test_gsv_stitcher import probe_retry_error
from test_gsv_stitcher import BLACK_BODY as CBK_BLACK_BODY, canned_cbk

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUNNER = os.path.join(REPO_ROOT, 'DownloadRunner.py')
CSV_HEADER = 'pano_id,width,height,lat,lng,camera_heading,camera_pitch,source,has_labels\n'
# The subprocess budget tests' corpus; distinct from GSV_PANO_IDS below, which feeds the in-process ones.
GSV_BUDGET_PANO_IDS = ['testPanoIdGsvAAAAAAAAA', 'testPanoIdGsvBBBBBBBBB']


def write_pano_csv(tmp_path):
    csv_path = tmp_path / 'panos.csv'
    csv_path.write_text(CSV_HEADER
                        + 'testPanoIdAAAAAAAAAAAA,16384,8192,47.6,-122.3,180.0,0.0,unsupported,True\n'
                        + 'testPanoIdBBBBBBBBBBBB,16384,8192,47.7,-122.4,90.0,0.0,unsupported,True\n')
    return str(csv_path)


def run_downloader(tmp_path, *extra_args):
    storage = tmp_path / 'storage'
    result = subprocess.run(
        [sys.executable, RUNNER, 'sidewalk-test.invalid', str(storage), '-c', write_pano_csv(tmp_path), *extra_args],
        cwd=str(tmp_path), capture_output=True, text=True, timeout=120)
    return storage, result


def unappendable_ledger(storage):
    """A healthy, read-only pano_id_log.csv: the read succeeds and the image phase's append open raises
    PermissionError - an uncaught crash inside the phase, after the XML-stub fields are known and before any
    image or depth field exists. (A directory in the file's place used to be this crash; since #203 the read
    that fails on it is an unusable ledger, which the phase sits out instead of raising.) Read-only works as
    non-root on Linux and through the read-only attribute on Windows; root ignores the mode, so a run as root
    (a container) skips rather than fails with a crash that never came (#226 review)."""
    if hasattr(os, 'geteuid') and os.geteuid() == 0:
        pytest.skip('a read-only ledger does not stop root from appending; the crash this stages cannot happen')
    path = storage / 'pano_id_log.csv'
    path.write_text('pano_id,downloaded,fetched_at\n')
    os.chmod(path, 0o444)


def last_log_fields(storage):
    with open(storage / 'log.csv') as f:
        return f.read().strip().splitlines()[-1].split(',')


def ledger_verdict_rows(storage, sort=True):
    """The image ledger's `pano_id,downloaded` pairs, with the fetch timestamp dropped.

    Rows gained a third field, `fetched_at`, in #114. Every assertion in this file is about WHICH panos got
    WHICH verdict and none is about when - and a wall-clock stamp is not something an equality assertion
    can name anyway - so the column is dropped here rather than in the twenty-odd literal expectations that
    would otherwise each have to grow a wildcard.

    Deliberately blind to the timestamp rather than tolerant of it: the stamp is pinned on its own in
    TestTheFetchTimestamp, and a helper that quietly accepted a row with or without one would let the
    writer stop emitting it with nothing failing.
    """
    lines = (storage / 'pano_id_log.csv').read_text().strip().splitlines()[1:]
    pairs = [','.join(line.split(',')[:2]) for line in lines]
    return sorted(pairs) if sort else pairs


def test_scrape_log_lands_in_storage_not_cwd(tmp_path):
    """A relative scrape.log resolves against whatever CWD cron happened to hand the process. It must live on
    the pano store next to log.csv, where a failed run's evidence survives and the operator looks (#49)."""
    storage, result = run_downloader(tmp_path)
    assert result.returncode == 0, result.stderr
    assert (storage / 'scrape.log').exists()
    # run_downloader's cwd is tmp_path, so this is where the old relative path would have put it.
    assert not (tmp_path / 'scrape.log').exists()


def test_crash_mid_run_still_writes_a_full_width_log_row(tmp_path):
    """An exception between phases must not leave a short log.csv line the analyzer can't parse (#49).

    The completed phases' fields survive (misaugstad: a failure in phase 3 must not discard what phase 2
    downloaded); the phases that never finished are blank, not fake zeros.
    """
    storage = tmp_path / 'storage'
    storage.mkdir()
    # A ledger the image phase can read but not append to crashes it on the append open - after the xml-stub
    # fields are known, before any image or depth fields exist. (A malformed ledger no longer crashes: the
    # row-tolerant reader skips bad lines, see test_damaged_ledger_rows_are_skipped_not_fatal, and an unusable
    # one is sat out, #203.)
    unappendable_ledger(storage)

    _, result = run_downloader(tmp_path)

    assert result.returncode != 0, "the crash must still fail the run loudly"
    fields = last_log_fields(storage)
    assert len(fields) == DownloadRunner.LOG_CSV_FIELD_COUNT
    assert fields[0] != ''  # run start timestamp
    assert fields[1:6] == ['0'] * 5  # xml stub completed before the crash
    assert fields[6:18] == [''] * 12  # image/depth/total never completed - blank, not fabricated
    # The depth corpus size is not a phase result: it was known before the crash, so it is recorded (#43).
    # This corpus has no GSV pano, hence 0 - a count, not a blank.
    assert fields[18] == '0'
    # The traceback must land in scrape.log, not just stderr - under cron, stderr goes to mail at best.
    # `.exists()` is not enough: the FileHandler opens the file eagerly, so an empty file proves nothing.
    scrape_log = (storage / 'scrape.log').read_text()
    assert 'Traceback' in scrape_log


def test_webserver_fetch_failure_still_leaves_evidence(tmp_path):
    """A server outage - the single most likely nightly failure - crashes before any phase runs (#49).

    It must still fail loudly AND leave both kinds of evidence: the traceback in scrape.log, and a blank-padded
    20-field log.csv row whose real timestamp shows a run started and produced nothing - the depth corpus
    size included, since the list it is counted from never arrived.
    """
    storage = tmp_path / 'storage'
    # No -c flag, so the runner fetches from the webserver; the .invalid TLD guarantees the fetch raises.
    result = subprocess.run(
        [sys.executable, RUNNER, 'sidewalk-test.invalid', str(storage)],
        cwd=str(tmp_path), capture_output=True, text=True, timeout=120)

    assert result.returncode != 0, "a run that scraped nothing must not report success"
    fields = last_log_fields(storage)
    assert len(fields) == DownloadRunner.LOG_CSV_FIELD_COUNT
    assert fields[0] != ''  # a real timestamp: evidence the run started
    assert fields[1:] == [''] * 19  # no phase ran - all blank, not fake zeros
    assert 'Traceback' in (storage / 'scrape.log').read_text()


def test_log_csv_keeps_20_positional_fields(tmp_path):
    storage, result = run_downloader(tmp_path)
    assert result.returncode == 0, result.stderr

    fields = last_log_fields(storage)
    assert len(fields) == DownloadRunner.LOG_CSV_FIELD_COUNT
    # Field 1 is the run timestamp; with every pano filtered out, the xml stub, image, and depth counts are all 0.
    assert fields[1:6] == ['0'] * 5
    assert fields[6:12] == ['0'] * 6
    assert fields[12:17] == ['0'] * 5
    # Field 19 is the depth corpus size (#43): every pano here is of an unsupported source, so 0 GSV panos.
    assert fields[18] == '0'
    # Field 20 is tonight's raised image attempts (#182): the image phase finished over an empty list, so 0.
    assert fields[19] == '0'


def test_skip_depth_writes_zero_depth_columns_and_no_ledger(tmp_path):
    storage, result = run_downloader(tmp_path, '--skip-depth')
    assert result.returncode == 0, result.stderr

    fields = last_log_fields(storage)
    assert len(fields) == DownloadRunner.LOG_CSV_FIELD_COUNT
    assert fields[12:17] == ['0'] * 5
    assert fields[18] == '0'  # the corpus size is a fact about the input, recorded whether or not depth ran
    assert not (storage / 'depth_log.csv').exists()


def test_deprecated_attempt_depth_flag_warns_but_runs(tmp_path):
    storage, result = run_downloader(tmp_path, '--attempt-depth', '--skip-depth')
    assert result.returncode == 0, result.stderr
    assert '--attempt-depth is deprecated' in result.stdout
    assert len(last_log_fields(storage)) == DownloadRunner.LOG_CSV_FIELD_COUNT


def test_max_depth_requests_flag_is_accepted(tmp_path):
    storage, result = run_downloader(tmp_path, '--max-depth-requests', '10')
    assert result.returncode == 0, result.stderr
    assert len(last_log_fields(storage)) == DownloadRunner.LOG_CSV_FIELD_COUNT


class TestDepthBudgetMessages:
    """stdout messages for the --min-depth-runtime budget split (cron mails stdout, so these lines are the
    operator's only signal). What the split actually *does* is pinned in TestImageBudgetBehaviour below —
    these runs use the unsupported-source CSV, so both phases see empty pano lists.
    """

    def test_default_makes_no_reservation(self, tmp_path):
        # The fleet plans to drastically lower --max-runtime; a default reservation would silently zero the
        # image phase on every city whose slot is at or under it. Reserving is opt-in.
        storage, result = run_downloader(tmp_path, '--max-runtime', '120')
        assert result.returncode == 0, result.stderr
        assert 'reserved for depth' not in result.stdout
        assert 'NO images' not in result.stdout

    def test_no_backlog_means_no_reservation(self, tmp_path):
        # No gsv panos in this CSV, so the depth ledger has no unresolved work to reserve for.
        storage, result = run_downloader(tmp_path, '--max-runtime', '120', '--min-depth-runtime', '45')
        assert result.returncode == 0, result.stderr
        assert 'no unresolved depth work' in result.stdout
        assert 'reserved for depth' not in result.stdout

    def test_zero_reservation_is_silent(self, tmp_path):
        storage, result = run_downloader(tmp_path, '--max-runtime', '120', '--min-depth-runtime', '0')
        assert result.returncode == 0, result.stderr
        assert 'reserved for depth' not in result.stdout

    def test_skip_depth_gives_images_the_whole_budget(self, tmp_path):
        storage, result = run_downloader(tmp_path, '--max-runtime', '120', '--skip-depth')
        assert result.returncode == 0, result.stderr
        assert 'reserved for depth' not in result.stdout

    def test_no_max_runtime_means_no_reservation(self, tmp_path):
        storage, result = run_downloader(tmp_path)
        assert result.returncode == 0, result.stderr
        assert 'reserved for depth' not in result.stdout


class TestMinDepthRuntimeValidation:
    """--min-depth-runtime inputs that would otherwise silently no-op or zero the image phase (#43 review):
    -5 and nan silently made no reservation, inf silently zeroed the image phase. Reject them at parse time,
    and tell an operator who typed the flag in a combination where it cannot apply."""

    @pytest.mark.parametrize('bad', ['-5', 'nan', 'inf', '-inf', 'abc'])
    def test_rejects_negative_nan_and_inf(self, tmp_path, bad):
        storage, result = run_downloader(tmp_path, '--max-runtime', '120', '--min-depth-runtime', bad)
        assert result.returncode == 2
        assert '--min-depth-runtime' in result.stderr

    def test_warns_when_given_without_max_runtime(self, tmp_path):
        storage, result = run_downloader(tmp_path, '--min-depth-runtime', '45')
        assert result.returncode == 0, result.stderr
        assert 'WARNING: --min-depth-runtime has no effect without --max-runtime' in result.stdout

    def test_warns_when_given_with_skip_depth(self, tmp_path):
        storage, result = run_downloader(tmp_path, '--max-runtime', '120', '--min-depth-runtime', '45',
                                         '--skip-depth')
        assert result.returncode == 0, result.stderr
        assert 'WARNING: --min-depth-runtime has no effect with --skip-depth' in result.stdout

    def test_effective_combination_does_not_warn(self, tmp_path):
        storage, result = run_downloader(tmp_path, '--max-runtime', '120', '--min-depth-runtime', '45')
        assert result.returncode == 0, result.stderr
        assert 'has no effect' not in result.stdout


def write_gsv_csv(tmp_path):
    """Two labelled GSV panos — a supported source, so they reach the image phase's budget guard."""
    csv_path = tmp_path / 'gsv_panos.csv'
    csv_path.write_text(CSV_HEADER
                        + '%s,16384,8192,47.6,-122.3,180.0,0.0,gsv,True\n' % GSV_BUDGET_PANO_IDS[0]
                        + '%s,16384,8192,47.7,-122.4,90.0,0.0,gsv,True\n' % GSV_BUDGET_PANO_IDS[1])
    return str(csv_path)


FAKE_NETWORK_DRIVER = '''\
"""Test-only driver: run the real DownloadRunner.py with the per-pano image download stubbed.

Records each pano "downloaded" to $FAKE_DOWNLOAD_LOG instead of touching the network, then executes
DownloadRunner.py itself (argparse, phase orchestration, budget arithmetic, log.csv) unmodified via runpy.
"""
import os
import runpy
import sys

sys.path.insert(0, %(repo_root)r)

import downloaders
from downloaders import DownloadResult


def _fake_download_pano(storage_path, pano_info):
    with open(os.environ['FAKE_DOWNLOAD_LOG'], 'a') as f:
        f.write(pano_info['pano_id'] + '\\n')
    # Defaults to success, so every existing caller is unchanged; FAKE_VERDICT lets a test drive a real
    # process all the way to its exit status, which is the only thing the #113 breaker signals with.
    return getattr(DownloadResult, os.environ.get('FAKE_VERDICT', 'success'))


downloaders.download_pano = _fake_download_pano
sys.argv = ['DownloadRunner.py'] + sys.argv[1:]
# run_name='__main__' so the script's `if __name__ == '__main__'` guard fires - this driver exists to
# exercise true script-style execution.
runpy.run_path(%(runner)r, run_name='__main__')
''' % {'repo_root': REPO_ROOT, 'runner': RUNNER}


def run_downloader_with_fake_network(tmp_path, *extra_args):
    """Drive the real DownloadRunner.py against the gsv-source CSV, counting image downloads.

    The unsupported-source CSV never reaches the budget guard (every pano is filtered out before the image
    loop), which is how announcement-only tests could pass while the budget split itself was mutated away.
    These runs use supported panos with download_pano stubbed by FAKE_NETWORK_DRIVER, and --max-depth-requests 0
    so the depth phase issues no requests either — the download counts reflect the real budget arithmetic, with
    zero network I/O.
    """
    driver = tmp_path / 'fake_network_driver.py'
    driver.write_text(FAKE_NETWORK_DRIVER)
    downloads_log = tmp_path / 'downloads.txt'
    downloads_log.write_text('')
    storage = tmp_path / 'storage'
    env = dict(os.environ, FAKE_DOWNLOAD_LOG=str(downloads_log))
    result = subprocess.run(
        [sys.executable, str(driver), 'sidewalk-test.invalid', str(storage), '-c', write_gsv_csv(tmp_path),
         '--max-depth-requests', '0', *extra_args],
        cwd=str(tmp_path), capture_output=True, text=True, timeout=120, env=env)
    downloaded = downloads_log.read_text().split()
    return storage, result, downloaded


class TestImageBudgetBehaviour:
    """What the image phase actually downloads under a --min-depth-runtime reservation (#43).

    The review demonstrated that pinning only the budget announcement lets feature-deleting mutations pass the
    whole suite; these tests assert on the downloads themselves.
    """

    def test_reservation_that_consumes_the_budget_downloads_no_images(self, tmp_path):
        storage, result, downloaded = run_downloader_with_fake_network(
            tmp_path, '--max-runtime', '5', '--min-depth-runtime', '5')
        assert result.returncode == 0, result.stderr
        assert downloaded == []
        # A zero-image run must be unmistakable in cron mail, not read like ordinary budget exhaustion.
        assert ('WARNING: --min-depth-runtime (5) >= --max-runtime (5); NO images will be downloaded this run'
                in result.stdout)

    def test_zero_reservation_downloads_every_pano(self, tmp_path):
        storage, result, downloaded = run_downloader_with_fake_network(
            tmp_path, '--max-runtime', '5', '--min-depth-runtime', '0')
        assert result.returncode == 0, result.stderr
        assert sorted(downloaded) == sorted(GSV_BUDGET_PANO_IDS)

    def test_default_reserves_nothing(self, tmp_path):
        # Same run as above but with --min-depth-runtime left at its default, which must be 0: the fleet plans
        # to drastically lower --max-runtime, and a default reservation would zero the image phase fleet-wide.
        storage, result, downloaded = run_downloader_with_fake_network(tmp_path, '--max-runtime', '5')
        assert result.returncode == 0, result.stderr
        assert sorted(downloaded) == sorted(GSV_BUDGET_PANO_IDS)

    def test_fully_resolved_depth_ledger_frees_the_whole_budget_for_images(self, tmp_path):
        # The reservation exists to protect a depth *backlog*. Once every pano is resolved in the ledger the
        # depth phase returns in milliseconds, so reserving would burn image throughput for nothing — the image
        # phase must get the full budget even with --min-depth-runtime set.
        storage = tmp_path / 'storage'
        storage.mkdir()
        (storage / 'depth_log.csv').write_text(
            'pano_id,status\n%s,saved\n%s,unavailable\n' % (GSV_BUDGET_PANO_IDS[0], GSV_BUDGET_PANO_IDS[1]))

        storage, result, downloaded = run_downloader_with_fake_network(
            tmp_path, '--max-runtime', '5', '--min-depth-runtime', '5')

        assert result.returncode == 0, result.stderr
        assert sorted(downloaded) == sorted(GSV_BUDGET_PANO_IDS)
        assert 'no unresolved depth work' in result.stdout
        assert 'NO images' not in result.stdout

    def test_backlog_applies_the_reservation_and_announces_it(self, tmp_path):
        # Nothing in the ledger, so both gsv panos are a depth backlog: the reservation must be taken.
        storage, result, downloaded = run_downloader_with_fake_network(
            tmp_path, '--max-runtime', '120', '--min-depth-runtime', '45')
        assert result.returncode == 0, result.stderr
        # The image phase still has 75 minutes — plenty for two stubbed panos.
        assert sorted(downloaded) == sorted(GSV_BUDGET_PANO_IDS)
        assert 'image phase capped at 75.0 min' in result.stdout


def write_mixed_label_csv(tmp_path):
    """Two GSV panos, only one of which carries labels."""
    csv_path = tmp_path / 'mixed.csv'
    csv_path.write_text(CSV_HEADER
                        + 'testPanoIdLabeledAAAAA,16384,8192,47.6,-122.3,180.0,0.0,gsv,True\n'
                        + 'testPanoIdUnlabeledBBB,16384,8192,47.7,-122.4,90.0,0.0,gsv,False\n')
    return str(csv_path)


def run_selection_only(tmp_path, *extra_args):
    """Run far enough to print the phase selection, without downloading anything.

    --max-runtime 0 makes the image loop break on its first iteration and --skip-depth keeps the depth phase out,
    so this stays network-free while still exercising the real selection logic.
    """
    storage = tmp_path / 'storage'
    result = subprocess.run(
        [sys.executable, RUNNER, 'sidewalk-test.invalid', str(storage), '-c', write_mixed_label_csv(tmp_path),
         '--max-runtime', '0', '--skip-depth', *extra_args],
        cwd=str(tmp_path), capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr
    return result.stdout


def panos_line(stdout):
    """The whole `Panos:` line. Matched whole, not by substring: store mode appends
    ' (not pulled: no --with-depth)' to it, and a substring match passes with that suffix leaking into a
    plain scrape run with --skip-depth, which this helper's every caller is (#155 final review, M25)."""
    return next(line for line in stdout.splitlines() if line.startswith('Panos: '))


def test_depth_covers_unlabeled_panos_that_the_image_phase_skips(tmp_path):
    """--all-panos gates images only; depth is wanted for the whole corpus (ProjectSidewalk#39)."""
    stdout = run_selection_only(tmp_path)
    assert panos_line(stdout) == 'Panos: 2 supported, 1 eligible for image download, 2 GSV panos eligible for depth'


def test_all_panos_widens_the_image_phase_only(tmp_path):
    stdout = run_selection_only(tmp_path, '--all-panos')
    assert panos_line(stdout) == 'Panos: 2 supported, 2 eligible for image download, 2 GSV panos eligible for depth'


# The in-process main() calls below mutate process-wide state - root logger handlers, urllib3's level, the
# SIGTERM handler. conftest.py's autouse _isolate_process_state fixture snapshots and restores it around
# every test in the suite; it started life here and moved when refetch_panos.py grew the same tests.


# --- Image-phase runtime budget -------------------------------------------------------------------------------
#
# Every subprocess test above filters its panos out before the image loop, so none of them would notice if the
# --max-runtime budget stopped working. These tests feed SUPPORTED (gsv) panos through the real code with the
# per-pano downloader stubbed, so the budget guard and its call-site plumbing are what's under test.

GSV_PANO_IDS = ['gsvPanoIdAAAAAAAAAAAAA', 'gsvPanoIdBBBBBBBBBBBBB', 'gsvPanoIdCCCCCCCCCCCCC']
GSV_CSV_ROWS = ''.join('%s,16384,8192,47.6,-122.3,180.0,0.0,gsv,True\n' % p for p in GSV_PANO_IDS)


def recording_download_pano(calls):
    """A download_pano stand-in that records each pano_id and reports success without touching the network."""
    def fake_download_pano(storage_path, pano_info):
        calls.append(pano_info['pano_id'])
        return downloaders.DownloadResult.success
    return fake_download_pano


def scripted_download_pano(verdicts, calls=None):
    """A download_pano stand-in that answers by pano_id, with no network and no disk.

    `calls` records attempt order, which the breaker tests in
    TestASourceThatFailsPermanentlyInARowStopsBeingLedgered need: what they assert is that panos AFTER the
    trip are never attempted at all, and a verdict-only stand-in cannot see the difference between a pano
    that was skipped and one that was attempted and left out of the ledger.
    """
    def fake(storage_path, pano_info):
        if calls is not None:
            calls.append(pano_info['pano_id'])
        verdict = verdicts[pano_info['pano_id']]
        if isinstance(verdict, Exception):
            raise verdict
        return verdict
    return fake


def call_main(monkeypatch, tmp_path, csv_rows, *extra_args):
    """Run DownloadRunner.main() in-process and return (storage path, per-pano call log).

    DownloadRunner.download_pano - the name its image loop calls, bound at its import by
    `from downloaders import ...` - is replaced with a recording stub first, so the real
    fetch -> filter -> run_scraper_and_log_results orchestration runs with zero network I/O.
    """
    csv_path = tmp_path / 'panos.csv'
    csv_path.write_text(CSV_HEADER + csv_rows)
    storage = tmp_path / 'storage'
    calls = []
    monkeypatch.setattr(DownloadRunner, 'download_pano', recording_download_pano(calls))
    monkeypatch.chdir(tmp_path)  # keep any stray relative paths inside this test's tmp dir
    DownloadRunner.main(['sidewalk-test.invalid', str(storage), '-c', str(csv_path), '--skip-depth',
                         *extra_args])
    return storage, calls


def gsv_pano_infos():
    return [{'pano_id': p, 'source': 'gsv'} for p in GSV_PANO_IDS]


def test_exhausted_budget_stops_download_panorama_images_before_the_first_pano(monkeypatch, tmp_path):
    image_storage = tmp_path / 'image_storage'
    image_storage.mkdir()
    calls = []
    monkeypatch.setattr(DownloadRunner, 'download_pano', recording_download_pano(calls))

    result = DownloadRunner.download_panorama_images(str(image_storage), gsv_pano_infos(),
                                                     run_start_monotonic=time.monotonic() - 600,
                                                     max_runtime_minutes=5.0)

    assert calls == [], "an exhausted budget must break the loop before any download"
    assert result == (0, 0, 0, 0, 0)


def test_no_budget_lets_download_panorama_images_process_every_pano(monkeypatch, tmp_path):
    """max_runtime_minutes=None means unlimited, however stale the start time is."""
    image_storage = tmp_path / 'image_storage'
    image_storage.mkdir()
    calls = []
    monkeypatch.setattr(DownloadRunner, 'download_pano', recording_download_pano(calls))

    result = DownloadRunner.download_panorama_images(str(image_storage), gsv_pano_infos(),
                                                     run_start_monotonic=time.monotonic() - 600,
                                                     max_runtime_minutes=None)

    # Set comparison: the loop shuffles what it attempts, so only coverage is deterministic (see
    # TestFailedPanosDoNotMonopoliseTheQueue for why).
    assert sorted(calls) == sorted(GSV_PANO_IDS)
    assert result == (3, 0, 0, 0, 3)


def test_max_runtime_flag_reaches_the_image_download_loop(monkeypatch, tmp_path, capsys):
    """--max-runtime 0 must stop the image phase before any pano downloads.

    This drives the real call site in run_scraper_and_log_results: a conflict resolution that drops
    max_runtime_minutes there (e.g. passes None) downloads all three panos and fails here.
    """
    storage, calls = call_main(monkeypatch, tmp_path, GSV_CSV_ROWS, '--max-runtime', '0')

    assert calls == []
    assert 'IMAGEDOWNLOAD: Max runtime' in capsys.readouterr().out
    with open(storage / 'pano_id_log.csv') as f:
        assert f.read().strip() == 'pano_id,downloaded,fetched_at', "no pano may be attempted or logged"


def test_without_max_runtime_every_supported_pano_is_downloaded(monkeypatch, tmp_path):
    storage, calls = call_main(monkeypatch, tmp_path, GSV_CSV_ROWS)

    assert sorted(calls) == sorted(GSV_PANO_IDS)
    with open(storage / 'pano_id_log.csv') as f:
        lines = f.read().strip().splitlines()
    # The ledger is written in attempt order, which the loop shuffles; the header's position is not.
    assert lines[0] == 'pano_id,downloaded,fetched_at'
    assert ledger_verdict_rows(storage) == sorted('%s,1' % p for p in GSV_PANO_IDS)


def test_broken_scrape_log_falls_back_to_stderr_and_the_run_survives(tmp_path):
    """An unopenable scrape.log must not kill the whole scrape (#49): the log file is evidence, not cargo."""
    storage = tmp_path / 'storage'
    storage.mkdir()
    (storage / 'scrape.log').mkdir()  # a directory is unopenable as a file on every OS

    storage, result = run_downloader(tmp_path)

    assert result.returncode == 0, result.stderr
    assert 'logging to stderr' in result.stderr  # one loud warning, then the run proceeds
    assert len(last_log_fields(storage)) == DownloadRunner.LOG_CSV_FIELD_COUNT


# ---------------------------------------------------------------------------------------------------------
# In-process tests. Since #52.1 the module imports inertly, so these call the extracted functions directly
# with plain arguments; _isolate_process_state (autouse) undoes the process-wide state that calling main()
# or configure_logging() configures.
# ---------------------------------------------------------------------------------------------------------

def test_depth_crash_keeps_the_image_phases_real_counts(tmp_path, monkeypatch):
    """misaugstad's review concern on #49: a depth-phase crash must not discard what the image phase downloaded.

    The subprocess crash tests can't cover this - their filtered-out panos make every completed count 0, which
    is indistinguishable from fabricated zeros. Here the image phase reports real nonzero counts.
    """
    storage = tmp_path / 'crash_storage'
    storage.mkdir()
    monkeypatch.setattr(DownloadRunner, 'download_panorama_images', lambda *a, **k: (3, 1, 2, 4, 10))

    def depth_boom(*args, **kwargs):
        raise RuntimeError('depth phase exploded')
    monkeypatch.setattr(DownloadRunner.gsv, 'download_depth_maps', depth_boom)

    panos = [{'pano_id': 'testPanoIdAAAAAAAAAAAA', 'source': 'gsv'}]
    with pytest.raises(RuntimeError, match='depth phase exploded'):
        DownloadRunner.run_scraper_and_log_results(str(storage), panos, panos, skip_depth=False)

    fields = last_log_fields(storage)
    assert len(fields) == DownloadRunner.LOG_CSV_FIELD_COUNT
    assert fields[6:11] == ['3', '1', '2', '4', '10'], "the image phase's real counts must survive"
    assert fields[11] != ''  # image duration was recorded too
    assert fields[12:18] == [''] * 6  # depth and total never finished - blank, not fabricated
    assert fields[18] == '1'  # the one GSV pano the depth phase was given: known before it exploded (#43)
    assert fields[19] == ''  # the stub image phase reported no raised count, so field 20 has none (#182)


def test_an_overwide_log_row_errors_instead_of_silently_widening(tmp_path):
    """Blank-padding computes LOG_CSV_FIELD_COUNT - len(fields); a row one wider than the analyzer's column
    list must fail loudly, not no-op the padding."""
    with pytest.raises(AssertionError):
        DownloadRunner.write_log_csv_row(str(tmp_path), ['x'] * (DownloadRunner.LOG_CSV_FIELD_COUNT + 1))


def test_log_row_write_failure_dumps_the_row_to_stderr(tmp_path, capsys):
    """If appending to log.csv itself fails (unmounted store), the counts must survive somewhere cron can mail."""
    with pytest.raises(OSError):
        DownloadRunner.write_log_csv_row(str(tmp_path / 'gone' / 'unmounted'), ['2026-08-06 01:00:00', 1, 2])
    assert '2026-08-06 01:00:00,1,2' in capsys.readouterr().err


def test_urllib3_is_quieted_and_scrape_log_rotates(tmp_path):
    """DEBUG-level urllib3 chatter means one synchronous sshfs write per HTTP request and unbounded growth."""
    DownloadRunner.configure_logging(str(tmp_path / 'scrape.log'))

    assert logging.getLogger('urllib3').getEffectiveLevel() == logging.WARNING
    rotating = [h for h in logging.getLogger().handlers
                if isinstance(h, logging.handlers.RotatingFileHandler)]
    assert len(rotating) == 1
    assert rotating[0].maxBytes == 10 * 1024 * 1024
    assert rotating[0].backupCount == 3


def test_configure_logging_redacts_the_token_from_scrape_log(tmp_path, monkeypatch):
    """The wiring half of TokenRedactionFilter (tests/test_image_downloaders.py covers the filter's own
    behaviour): the filter has to be attached to the REAL handler configure_logging builds, not just
    exist somewhere, or it protects nothing. Reads scrape.log back off disk rather than using caplog -
    caplog captures through its own handler, so it would never see a filter attached only to this one
    (2026-09 PR #100 review, finding 2).
    """
    monkeypatch.setenv(downloaders.mapillary.TOKEN_ENV_VAR, 'test-token-xyz')
    log_path = tmp_path / 'scrape.log'
    DownloadRunner.configure_logging(str(log_path))

    logging.error("IMAGEDOWNLOAD: Failed to download pano %s due to error %s",
                  '123456789012345', "InvalidHeader: ...'OAuth test-token-xyz\\n'")
    for handler in logging.getLogger().handlers:
        handler.flush()

    contents = log_path.read_text()
    assert 'test-token-xyz' not in contents
    assert '<redacted>' in contents
    assert '123456789012345' in contents  # redaction must not eat the rest of the line


def test_main_raises_the_decompression_bomb_ceiling(tmp_path, monkeypatch):
    """#115 put an Image.open on the Mapillary download path: it re-opens the panorama to cut the display
    copy. Pillow warns above 89 MP and hard-fails above 2x that, and _write_display_copy swallows the
    failure - so without this the widest Mapillary images would be the ones that silently never get a copy.

    Process-level, so main() sets it and no library function does; the same shared policy CropRunner sets.
    """
    monkeypatch.setattr(Image, 'MAX_IMAGE_PIXELS', 89478485)
    monkeypatch.chdir(tmp_path)

    DownloadRunner.main(['sidewalk-test.invalid', str(tmp_path / 'storage'), '-c', write_pano_csv(tmp_path),
                         '--skip-depth'])

    assert Image.MAX_IMAGE_PIXELS == downloaders.common.MAX_PANO_PIXELS == 16384 * 8192


def test_importing_the_module_does_not_touch_the_ceiling(monkeypatch):
    """The other half of the #52.1 seam: importing DownloadRunner must not rewrite a PIL global belonging to
    whoever imported it."""
    monkeypatch.setattr(Image, 'MAX_IMAGE_PIXELS', 12345)
    import importlib

    importlib.reload(DownloadRunner)

    assert Image.MAX_IMAGE_PIXELS == 12345


def test_sigterm_is_translated_to_systemexit_so_the_evidence_row_still_lands(tmp_path, monkeypatch):
    """A stop sends SIGTERM; CPython's default dies without running finally blocks, losing the row (#49).

    The handler is installed by main() - not by importing the module (test_import_is_side_effect_free pins
    the other side of that seam) - so run a harmless all-filtered mini-scrape to get it installed.
    """
    monkeypatch.chdir(tmp_path)
    DownloadRunner.main(['sidewalk-test.invalid', str(tmp_path / 'storage'), '-c', write_pano_csv(tmp_path),
                         '--skip-depth'])

    handler = signal.getsignal(signal.SIGTERM)
    assert callable(handler), "DownloadRunner.main() must install a SIGTERM handler"
    with pytest.raises(SystemExit) as excinfo:
        handler(signal.SIGTERM, None)
    assert excinfo.value.code == 143  # the conventional 128+15, what a signal death reports anyway


# ---------------------------------------------------------------------------------------------------------
# The #52 seams: importing the module is inert; argv handling lives in main(); the fetch-and-scrape
# orchestration lives in run(), callable with plain arguments.
# ---------------------------------------------------------------------------------------------------------

def _fresh_import(monkeypatch, argv):
    """Import DownloadRunner from scratch under a controlled argv and return the module."""
    monkeypatch.setattr(sys, 'argv', argv)
    monkeypatch.delitem(sys.modules, 'DownloadRunner', raising=False)
    import DownloadRunner as module
    return module


def test_import_is_side_effect_free(tmp_path, monkeypatch):
    """Importing DownloadRunner must not read argv, touch the filesystem, or mutate process-wide state -
    all of that belongs to main() (#52.1). On the pre-#52 script this fails at the import itself: argparse
    runs at module scope, sees pytest's argv, and exits 2."""
    monkeypatch.chdir(tmp_path)
    root = logging.getLogger()
    handlers_before = list(root.handlers)
    urllib3_before = logging.getLogger('urllib3').level
    sigterm_before = signal.getsignal(signal.SIGTERM)

    _fresh_import(monkeypatch, ['pytest'])

    assert list(root.handlers) == handlers_before, "import must not add root-logger handlers"
    assert logging.getLogger('urllib3').level == urllib3_before
    assert signal.getsignal(signal.SIGTERM) is sigterm_before, "import must not install signal handlers"
    assert list(tmp_path.iterdir()) == [], "import must not create directories or log files"


def test_main_with_bad_argv_exits_2(tmp_path, monkeypatch):
    """argparse's error contract survives the main() extraction, exercised in-process."""
    monkeypatch.chdir(tmp_path)
    module = _fresh_import(monkeypatch, ['pytest'])

    for argv in ([], ['host-only']):
        with pytest.raises(SystemExit) as excinfo:
            module.main(argv)
        assert excinfo.value.code == 2


def test_run_writes_evidence_row_when_fetch_raises(tmp_path, monkeypatch):
    """The #49 evidence path at the new run() seam: a pano-list fetch crash must leave a blank-padded
    20-field log.csv row whose real timestamp shows a run started and produced nothing. In-process and
    deterministic - unlike the subprocess variant, which relies on .invalid DNS failing through the whole
    retry stack."""
    monkeypatch.chdir(tmp_path)
    module = _fresh_import(monkeypatch, ['pytest'])
    storage = tmp_path / 'storage'
    storage.mkdir()

    def fetch_boom(sidewalk_server_fqdn, conditions=None):
        raise RuntimeError('webserver down')

    monkeypatch.setattr(module, 'fetch_pano_ids_from_webserver', fetch_boom)

    with pytest.raises(RuntimeError, match='webserver down'):
        module.run('sidewalk-test.invalid', str(storage))

    fields = last_log_fields(storage)
    assert len(fields) == DownloadRunner.LOG_CSV_FIELD_COUNT
    assert fields[0] != ''  # a real timestamp: evidence the run started
    assert fields[1:] == [''] * 19  # no phase ran - all blank, not fake zeros


# --- Retry semantics and source ordering (#41, #40) -----------------------------------------------------------


def failing_download_pano(calls, error):
    def fake_download_pano(storage_path, pano_info):
        calls.append(pano_info['pano_id'])
        raise error
    return fake_download_pano


class TestRetrySemantics:
    """#41: transient failures (exceptions) must not be ledgered - the depth ledger's semantics - while
    permanent verdicts (DownloadResult.failure: the source has nothing for this pano) stay terminal."""

    def test_transient_failure_is_not_ledgered_and_retries_next_run(self, monkeypatch, tmp_path):
        storage = tmp_path / 'storage'
        storage.mkdir()
        attempts = []
        monkeypatch.setattr(DownloadRunner, 'download_pano',
                            failing_download_pano(attempts, requests.ConnectionError('mid-download blip')))

        result = DownloadRunner.download_panorama_images(str(storage), gsv_pano_infos()[:1])

        assert result == (0, 0, 1, 0, 1), "the failure still counts in THIS run's totals"
        with open(storage / 'pano_id_log.csv') as f:
            assert f.read().strip() == 'pano_id,downloaded,fetched_at', "a transient failure must leave no ledger row"

        monkeypatch.setattr(DownloadRunner, 'download_pano', recording_download_pano(attempts))
        DownloadRunner.download_panorama_images(str(storage), gsv_pano_infos()[:1])

        assert attempts == [GSV_PANO_IDS[0], GSV_PANO_IDS[0]], "the next run must re-attempt it"
        assert ledger_verdict_rows(storage, sort=False) == ['%s,1' % GSV_PANO_IDS[0]]

    def test_permanent_failure_writes_zero_row_and_is_never_reattempted(self, monkeypatch, tmp_path):
        """DownloadResult.failure is the downloader's verdict on the PANO itself (no imagery at either zoom,
        undeterminable dims) - permanent, ledgered, terminal, exactly as today. This pin keeps the transient
        carve-out from widening."""
        storage = tmp_path / 'storage'
        storage.mkdir()
        attempts = []

        def no_imagery(storage_path, pano_info):
            attempts.append(pano_info['pano_id'])
            return downloaders.DownloadResult.failure

        monkeypatch.setattr(DownloadRunner, 'download_pano', no_imagery)
        DownloadRunner.download_panorama_images(str(storage), gsv_pano_infos()[:1])

        assert ledger_verdict_rows(storage, sort=False) == ['%s,0' % GSV_PANO_IDS[0]]

        monkeypatch.setattr(DownloadRunner, 'download_pano', recording_download_pano(attempts))
        DownloadRunner.download_panorama_images(str(storage), gsv_pano_infos()[:1])

        assert attempts == [GSV_PANO_IDS[0]], "a ledgered 0-row is terminal"

    def test_preexisting_downloaded_zero_rows_stay_terminal(self, monkeypatch, tmp_path):
        """THE back-compat constraint: production stores hold years of downloaded=0 rows (permanent
        no-imagery mixed with old transient failures). Nothing may make that backlog retryable - it would
        be re-attempted against --max-runtime on every nightly run, fleet-wide. Deleting the 0-rows stays
        the manual force-retry lever."""
        storage = tmp_path / 'storage'
        storage.mkdir()
        (storage / 'pano_id_log.csv').write_text('pano_id,downloaded\n%s,0\n' % GSV_PANO_IDS[0])
        attempts = []
        monkeypatch.setattr(DownloadRunner, 'download_pano', recording_download_pano(attempts))

        DownloadRunner.download_panorama_images(str(storage), gsv_pano_infos()[:1])

        assert attempts == []


class TestMapillaryTokenNeverReachesScrapeLog:
    """The regression test for the incident #100 fixed: download_panorama_images catches every pano's
    exception and logs str(e) (DownloadRunner.py:376) straight into scrape.log, which lives on the shared
    pano store. Every Mapillary test in tests/test_image_downloaders.py drives FakeResponse, whose
    raise_for_status() raises requests.HTTPError('400') - the bare string '400', never a URL - so none of
    them can exhibit the incident either way (2026-09 PR #100 review, finding 4).

    This one builds the failing response's .url the same way requests itself would - Request(...).prepare()
    - fed the SAME kwargs download_single_pano actually passed, so a revert to
    params={'access_token': token} puts the token in a real HTTPError's message here too, and it goes
    through DownloadRunner's real error-logging call site rather than asserting on mapillary.py's exception
    directly.
    """

    class _WireFaithfulSession:
        """get() returns a real requests.Response whose .url reflects the real request that would go on
        the wire - built from the call's own kwargs, not a canned string - so this test cannot pass by
        construction the way a fixed error message would."""

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            resp = requests.Response()
            resp.status_code = 400
            resp.reason = 'Bad Request'
            resp.url = requests.Request('GET', url, params=kwargs.get('params')).prepare().url
            return resp

    def test_a_400_never_puts_the_token_in_scrape_log(self, monkeypatch, tmp_path, caplog):
        monkeypatch.setenv(downloaders.mapillary.TOKEN_ENV_VAR, 'test-token-xyz')
        monkeypatch.setattr(downloaders.mapillary, '_session', lambda: self._WireFaithfulSession())
        storage = tmp_path / 'storage'
        storage.mkdir()
        pano = {'pano_id': '123456789012345', 'source': 'mapillary'}

        with caplog.at_level(logging.ERROR):
            DownloadRunner.download_panorama_images(str(storage), [pano])

        assert 'test-token-xyz' not in caplog.text
        # The error really was logged - a test that passed because nothing ran would prove nothing.
        assert 'Failed to download pano 123456789012345' in caplog.text


class TestFallbackResolutionReachesTheLog:
    """log.csv column 8, which README documents as "downloaded, but at a fallback resolution".

    `fallback_success` was defined in the enum and threaded through this loop's counters, but no downloader
    ever returned it - so the column has been a hard 0 for every run ever recorded, and
    log_analyzer/analyze.py sums that zero into daily_success. gsv.download_single_pano now returns it when
    the stitch had to be upscaled to reach the pano's reported dims; these pin the loop's half of that.
    """

    def fallback_download_pano(self, attempts):
        def fake(storage_path, pano_info):
            attempts.append(pano_info['pano_id'])
            return downloaders.DownloadResult.fallback_success
        return fake

    def test_a_fallback_is_counted_in_its_own_column_not_as_a_plain_success(self, monkeypatch, tmp_path):
        storage = tmp_path / 'storage'
        storage.mkdir()
        monkeypatch.setattr(DownloadRunner, 'download_pano', self.fallback_download_pano([]))

        success, fallback, fail, skipped, total = DownloadRunner.download_panorama_images(
            str(storage), gsv_pano_infos()[:1])

        assert (success, fallback, fail, skipped, total) == (0, 1, 0, 0, 1)

    def test_a_fallback_is_ledgered_downloaded_1_and_never_reattempted(self, monkeypatch, tmp_path):
        """It is real imagery on disk, just less of it - so it is terminal like any other success. Ledgering
        it 0 would re-download it against --max-runtime every night, forever."""
        storage = tmp_path / 'storage'
        storage.mkdir()
        attempts = []
        monkeypatch.setattr(DownloadRunner, 'download_pano', self.fallback_download_pano(attempts))
        DownloadRunner.download_panorama_images(str(storage), gsv_pano_infos()[:1])

        assert ledger_verdict_rows(storage, sort=False) == ['%s,1' % GSV_PANO_IDS[0]]

        monkeypatch.setattr(DownloadRunner, 'download_pano', recording_download_pano(attempts))
        DownloadRunner.download_panorama_images(str(storage), gsv_pano_infos()[:1])

        assert attempts == [GSV_PANO_IDS[0]], "a ledgered fallback must not be re-attempted"


class TestSourceOrdering:
    """#40: grouping by source put every GSV pano ahead of every Mapillary one, so a city whose GSV backlog
    exceeds --max-runtime starved Mapillary indefinitely - zero progress, and invisibly, since unattempted
    panos leave no ledger trace."""

    def mixed_panos(self):
        return [{'pano_id': 'gsvPanoIdAAAAAAAAAAAAA', 'source': 'gsv'},
                {'pano_id': '111111111111111', 'source': 'mapillary'},
                {'pano_id': 'gsvPanoIdBBBBBBBBBBBBB', 'source': 'gsv'},
                {'pano_id': '222222222222222', 'source': 'mapillary'}]

    def test_filter_preserves_server_order(self, monkeypatch):
        monkeypatch.setenv(downloaders.mapillary.TOKEN_ENV_VAR, 'test-token')
        panos = self.mixed_panos() + [{'pano_id': 'testPanoIdOtherAAAAAAA', 'source': 'bing'}]

        kept = DownloadRunner.filter_supported_sources(panos)

        assert kept == self.mixed_panos()

    def test_filter_without_token_still_drops_mapillary_with_one_warning(self, monkeypatch, capsys, caplog):
        monkeypatch.delenv(downloaders.mapillary.TOKEN_ENV_VAR, raising=False)

        with caplog.at_level(logging.WARNING):
            kept = DownloadRunner.filter_supported_sources(self.mixed_panos())

        assert [p['pano_id'] for p in kept] == ['gsvPanoIdAAAAAAAAAAAAA', 'gsvPanoIdBBBBBBBBBBBBB']
        out = capsys.readouterr().out
        assert out.count('WARNING') == 1
        assert '2 Mapillary panos skipped' in out
        # And durably, in scrape.log: stdout is cron mail, which nobody has after the fact (#52 item 6).
        assert '2 Mapillary panos skipped' in caplog.text

    def test_unsupported_source_warning_still_prints_a_count(self, monkeypatch, capsys, caplog):
        monkeypatch.setenv(downloaders.mapillary.TOKEN_ENV_VAR, 'test-token')
        panos = self.mixed_panos() + [{'pano_id': 'testPanoIdOtherAAAAAAA', 'source': 'bing'},
                                      {'pano_id': 'testPanoIdOtherBBBBBBB', 'source': 'bing'}]

        with caplog.at_level(logging.WARNING):
            DownloadRunner.filter_supported_sources(panos)

        assert "2 panos with unsupported source 'bing' skipped" in capsys.readouterr().out
        assert "2 panos with unsupported source 'bing' skipped" in caplog.text

    def test_budget_exhaustion_does_not_starve_mapillary(self, monkeypatch, tmp_path):
        """End to end with a fake monotonic clock: 4 interleaved panos, one simulated minute each, and a
        1.5-minute budget that admits exactly 2 attempts - one of them must be Mapillary. Pre-#40 the
        grouped list attempted [gsv, gsv] and Mapillary made zero progress.

        The download loop's shuffle is neutralised here so what's under test is the FILTER's ordering, which
        is what #40 is about; the shuffle has its own tests in TestFailedPanosDoNotMonopoliseTheQueue.
        """
        monkeypatch.setenv(downloaders.mapillary.TOKEN_ENV_VAR, 'test-token')
        monkeypatch.setattr(DownloadRunner.random, 'shuffle', lambda seq: None)
        storage = tmp_path / 'storage'
        storage.mkdir()
        clock = [0.0]
        monkeypatch.setattr(DownloadRunner.time, 'monotonic', lambda: clock[0])
        attempted = []

        def minute_per_pano(storage_path, pano_info):
            attempted.append((pano_info['pano_id'], pano_info['source']))
            clock[0] += 60.0
            return downloaders.DownloadResult.success

        monkeypatch.setattr(DownloadRunner, 'download_pano', minute_per_pano)

        panos = DownloadRunner.filter_supported_sources(self.mixed_panos())
        DownloadRunner.download_panorama_images(str(storage), panos, run_start_monotonic=0.0,
                                               max_runtime_minutes=1.5)

        assert len(attempted) == 2
        assert 'mapillary' in {source for _, source in attempted}, \
            "an interleaved corpus must make Mapillary progress under a budget"


class TestFailedPanosDoNotMonopoliseTheQueue:
    """Ledgering every attempt used to guarantee the frontier advanced. Since #41 a transient failure leaves
    no row, so it keeps its place in the server's ordering forever - and a stable iteration order would
    re-attempt the same failing head block first every night, spending --max-runtime before reaching new
    work. That is #40's starvation bug through a different door, so the loop shuffles what it attempts (the
    depth phase's fix, gsv.download_depth_maps)."""

    def test_only_unledgered_candidates_are_shuffled(self, monkeypatch, tmp_path):
        """The shuffle must see exactly the panos this run could attempt - not the ledgered ones, which
        would put the cost of shuffling on a fully-backfilled multi-million-pano corpus."""
        storage = tmp_path / 'storage'
        storage.mkdir()
        (storage / 'pano_id_log.csv').write_text('pano_id,downloaded\n%s,1\n' % GSV_PANO_IDS[0])
        shuffled = []
        monkeypatch.setattr(DownloadRunner.random, 'shuffle', lambda seq: shuffled.append(list(seq)))
        monkeypatch.setattr(DownloadRunner, 'download_pano', recording_download_pano([]))

        DownloadRunner.download_panorama_images(str(storage), gsv_pano_infos())

        assert len(shuffled) == 1
        assert [p['pano_id'] for p in shuffled[0]] == GSV_PANO_IDS[1:]

    def test_an_always_failing_head_block_cannot_stall_the_backlog(self, monkeypatch, tmp_path):
        """Three panos that always fail transiently sit ahead of five healthy ones, and --max-runtime admits
        three attempts a night. Without the shuffle the same three are retried first every run and the
        healthy five are never reached - verified: four runs, zero progress. A rotating stand-in for
        random.shuffle keeps this deterministic; any order-varying shuffle has the same effect."""
        storage = tmp_path / 'storage'
        storage.mkdir()
        panos = ([{'pano_id': 'BAD%019d' % i, 'source': 'gsv'} for i in range(3)]
                 + [{'pano_id': 'OK%020d' % i, 'source': 'gsv'} for i in range(5)])
        run = [0]

        def rotate(seq):
            seq[:] = seq[run[0] % len(seq):] + seq[:run[0] % len(seq)]

        monkeypatch.setattr(DownloadRunner.random, 'shuffle', rotate)
        clock = [0.0]
        monkeypatch.setattr(DownloadRunner.time, 'monotonic', lambda: clock[0])

        def minute_per_pano(storage_path, pano_info):
            clock[0] += 60.0
            if pano_info['pano_id'].startswith('BAD'):
                raise requests.ConnectionError('transient blip')
            return downloaders.DownloadResult.success

        monkeypatch.setattr(DownloadRunner, 'download_pano', minute_per_pano)

        for run[0] in range(6):
            clock[0] = 0.0
            DownloadRunner.download_panorama_images(str(storage), panos, run_start_monotonic=0.0,
                                                    max_runtime_minutes=3.0)

        ledgered, _, _, _ = DownloadRunner.progress_check(str(storage / 'pano_id_log.csv'))
        assert len([p for p in ledgered if p.startswith('OK')]) == 5, \
            "every healthy pano must eventually be reached past a permanently failing head block"
        assert not [p for p in ledgered if p.startswith('BAD')], \
            "the failing panos still must not be ledgered - they stay retryable (#41)"


# --- Numeric pano ids and ledger hygiene (#46, #55) -----------------------------------------------------------

NUMERIC_PANO_IDS = ['123456789012345', '987654321098765']
NUMERIC_CSV_ROWS = ''.join('%s,16384,8192,47.6,-122.3,180.0,0.0,gsv,True\n' % p for p in NUMERIC_PANO_IDS)


class TestNumericPanoIds:
    """#46: all-digit (Mapillary-style) pano ids. pandas infers int64 for an all-numeric column, so without a
    dtype pin the ids arrive as ints - crashing every pano_id[:2] shard slice - and the ledger's two reads
    (one dtype=str, one not) disagree on membership, so the whole corpus is re-attempted every run while the
    ledger file is fully rewritten once per pano (#55's real-world trigger). source=gsv on purpose: the dtype
    path is identical for every source, and gsv avoids Mapillary token plumbing."""

    def test_fetch_pano_ids_csv_returns_string_ids(self, tmp_path):
        csv_path = tmp_path / 'panos.csv'
        csv_path.write_text(CSV_HEADER + NUMERIC_CSV_ROWS)

        records = DownloadRunner.fetch_pano_ids_csv(str(csv_path))

        assert [record['pano_id'] for record in records] == NUMERIC_PANO_IDS
        assert all(isinstance(record['pano_id'], str) for record in records)

    def test_fetch_pano_ids_csv_drops_tutorial_and_empty_rows(self, tmp_path):
        """Parity with the webserver path's filter - hand-made CSVs are exactly where junk rows appear."""
        csv_path = tmp_path / 'panos.csv'
        csv_path.write_text(CSV_HEADER
                            + 'tutorial,16384,8192,47.6,-122.3,180.0,0.0,gsv,True\n'
                            + ',16384,8192,47.6,-122.3,180.0,0.0,gsv,True\n'
                            + 'testPanoIdRealAAAAAAAA,16384,8192,47.6,-122.3,180.0,0.0,gsv,True\n')

        records = DownloadRunner.fetch_pano_ids_csv(str(csv_path))

        assert [record['pano_id'] for record in records] == ['testPanoIdRealAAAAAAAA']

    def test_metadata_csv_without_a_pano_id_column_fails_loudly(self, tmp_path):
        """drop_duplicates(subset=['pano_id']) used to raise KeyError on a header typo. Normalising by
        .get('pano_id') would instead read every row as blank and filter the file away - a run that
        downloads nothing and exits 0. -c exists for hand-made CSVs, so this has to stay loud."""
        csv_path = tmp_path / 'panos.csv'
        csv_path.write_text('panoid,source\ntestPanoIdRealAAAAAAAA,gsv\n')

        with pytest.raises(ValueError, match='no .pano_id. column'):
            DownloadRunner.fetch_pano_ids_csv(str(csv_path))

    def test_normalize_pano_records_coerces_filters_and_dedupes(self):
        records = [{'pano_id': 123, 'source': 'mapillary'},
                   {'pano_id': 'abc', 'source': 'gsv'},
                   {'pano_id': '123', 'source': 'mapillary'},   # duplicate once coerced
                   {'pano_id': 'tutorial'},
                   {'pano_id': ''},
                   {'pano_id': None},
                   {'pano_id': float('nan')}]

        kept = DownloadRunner._normalize_pano_records(records)

        assert [record['pano_id'] for record in kept] == ['123', 'abc']
        assert all(isinstance(record['pano_id'], str) for record in kept)

    @pytest.mark.parametrize('bad', ['../1234567890', 'ab/../../1234567890', '..', '.hidden', 'a/b', 'a\\b',
                                     '1234567890?x=1', 'abc def', 'abc\ndef', 'abc.def'])
    def test_normalize_pano_records_drops_ids_that_are_not_a_provider_id(self, bad, capsys, caplog):
        """'../<real id>' fetched the real image and wrote it above the city's folder. Dropped, on both channels."""
        with caplog.at_level(logging.WARNING):
            kept = DownloadRunner._normalize_pano_records([{'pano_id': bad}, {'pano_id': bad}, {'pano_id': 'ok-_1'}])

        assert [record['pano_id'] for record in kept] == ['ok-_1']
        assert 'dropped 1 pano id(s)' in capsys.readouterr().out
        assert 'dropped 1 pano id(s)' in caplog.text

    def test_a_dropped_id_is_a_run_condition_with_no_floor(self):
        """The night's message is sent only on failure, so a warning alone would skip a new id form unseen."""
        summary = {}
        DownloadRunner._normalize_pano_records([{'pano_id': '../x'}, {'pano_id': 'ok'}], summary)
        assert [c['code'] for c in summary['conditions']] == [DownloadRunner.CONDITION_PANO_ID_UNSAFE]
        assert "'../x'" in summary['conditions'][0]['detail']

        clean = {}
        DownloadRunner._normalize_pano_records([{'pano_id': 'ok'}], clean)
        assert 'conditions' not in clean

    @pytest.mark.parametrize('good', ['-0BIbaGbb6Ao2ctRBhyX9w', '1234567890', '0a1b2c3d-0000-4000-8000-00000000abcd',
                                      'CAoSLEFGMVFpcE5fabc..'])
    def test_normalize_pano_records_keeps_every_source_alphabet(self, good, capsys):
        assert DownloadRunner._normalize_pano_records([{'pano_id': good}]) == [{'pano_id': good}]
        assert capsys.readouterr().out == ''

    def test_numeric_ids_reach_the_downloader_as_strings(self, monkeypatch, tmp_path):
        """The network-free stand-in for the production crash: the shard slice pano_id[:2] in every
        downloader raises TypeError on an int. The recording stub replaces the code that would slice, so the
        pin here is the boundary type itself."""
        _, calls = call_main(monkeypatch, tmp_path, NUMERIC_CSV_ROWS)

        assert sorted(calls) == sorted(NUMERIC_PANO_IDS)
        assert all(isinstance(pano_id, str) for pano_id in calls)

    def test_numeric_id_ledger_round_trip_skips_on_second_run(self, monkeypatch, tmp_path):
        """The core #46 discriminator: a second run over the same numeric-ID corpus must skip every ledgered
        pano and leave the ledger file byte-for-byte alone. Pre-fix, the str-set/int mismatch re-attempted
        every pano AND took the whole-file rewrite branch - O(n) per pano, and a truncate-in-place of the
        only image ledger (#55)."""
        storage, _ = call_main(monkeypatch, tmp_path, NUMERIC_CSV_ROWS)
        ledger_path = storage / 'pano_id_log.csv'
        ledger_before = ledger_path.read_bytes()
        calls = []
        monkeypatch.setattr(DownloadRunner, 'download_pano', recording_download_pano(calls))

        DownloadRunner.download_panorama_images(
            str(storage), DownloadRunner.fetch_pano_ids_csv(str(tmp_path / 'panos.csv')))

        assert calls == [], "the second run must skip every ledgered pano"
        assert ledger_path.read_bytes() == ledger_before


class TestLedgerHygiene:
    def test_damaged_ledger_rows_are_skipped_not_fatal(self, monkeypatch, tmp_path):
        """A ledger line torn by a crash mid-append (or stray garbage) must degrade to re-attempting that
        pano - the depth ledger's semantics (gsv._load_depth_log) - not crash every future run with a
        ParserError (#55)."""
        storage = tmp_path / 'storage'
        storage.mkdir()
        # `a,b,c` used to be the wrong-width row here. Three fields became LEGAL in #114, so it now tests
        # the value guard instead of the width guard - it is still rejected, because 'b' is not a verdict,
        # but the test would have silently stopped covering what its name claims. `a,b,c,d` restores the
        # width case, and both are kept because the reader has both guards.
        (storage / 'pano_id_log.csv').write_text(
            'pano_id,downloaded\n%s,1\ntrunc\na,b,c\na,b,c,d\n' % GSV_PANO_IDS[0])
        calls = []
        monkeypatch.setattr(DownloadRunner, 'download_pano', recording_download_pano(calls))

        result = DownloadRunner.download_panorama_images(str(storage), gsv_pano_infos())

        assert sorted(calls) == GSV_PANO_IDS[1:], "the intact row skips; the torn rows are not fatal"
        assert result == (2, 0, 0, 1, 3)

    @posix_only
    def test_ledger_is_created_group_writable(self, monkeypatch, tmp_path):
        """The depth ledger is chmod'd 0o664 on creation so other lab users can append on the shared store;
        the image ledger must match (#55)."""
        storage, _ = call_main(monkeypatch, tmp_path, GSV_CSV_ROWS)

        assert os.stat(storage / 'pano_id_log.csv').st_mode & 0o777 == 0o664

    @posix_only
    def test_a_new_city_folder_and_its_run_logs_get_group_write(self, monkeypatch, tmp_path, umask_077):
        """A city this run creates is open to the rest of the lab (#247), and is never chmod'ed: on the store
        that would clear its setgid."""
        real_chmod, folders = os.chmod, []

        def recording_chmod(path, mode, *args, **kwargs):
            if os.path.isdir(path):
                folders.append(path)
            return real_chmod(path, mode, *args, **kwargs)

        monkeypatch.setattr(os, 'chmod', recording_chmod)
        storage, _ = call_main(monkeypatch, tmp_path, GSV_CSV_ROWS)

        assert folders == []
        assert os.stat(storage).st_mode & 0o777 == 0o775
        assert os.stat(storage / 'log.csv').st_mode & 0o777 == 0o660
        assert os.stat(storage / 'scrape.log').st_mode & 0o777 == 0o660

    @posix_only
    def test_an_existing_city_folder_keeps_its_modes_and_its_new_log_stays_private(self, monkeypatch, tmp_path,
                                                                                    umask_077):
        """An operator's pre-made folder is theirs. The group cannot rotate a log inside it, so the log is
        not opened up to them either (#247)."""
        (tmp_path / 'storage').mkdir()
        os.chmod(tmp_path / 'storage', 0o750)

        storage, _ = call_main(monkeypatch, tmp_path, GSV_CSV_ROWS)

        assert os.stat(storage).st_mode & 0o7777 == 0o750
        assert os.stat(storage / 'scrape.log').st_mode & 0o777 == 0o600

    @posix_only
    def test_an_existing_log_csv_keeps_its_modes(self, tmp_path, umask_077):
        (tmp_path / 'log.csv').write_text('\nan earlier run')
        os.chmod(tmp_path / 'log.csv', 0o600)

        DownloadRunner.write_log_csv_row(str(tmp_path), ['2026-08-06 01:00:00', 1, 2])

        assert os.stat(tmp_path / 'log.csv').st_mode & 0o777 == 0o600

    def test_refused_chmods_do_not_take_the_run_down(self, monkeypatch, tmp_path):
        """Every mode this run sets is a courtesy to the next account; none may cost the night (#247)."""
        def denied(*args, **kwargs):
            raise PermissionError(1, 'Operation not permitted')
        monkeypatch.setattr(os, 'chmod', denied)

        storage, calls = call_main(monkeypatch, tmp_path, GSV_CSV_ROWS)

        assert calls
        assert (storage / 'log.csv').read_text().strip()
        assert (storage / 'scrape.log').exists()

    def test_a_failed_chmod_does_not_take_the_phase_down(self, monkeypatch, tmp_path):
        """Losing the exists()/open() race to another user's run means chmod'ing a file we don't own. The
        ledger is open and writable either way, so a PermissionError there must not end the image phase."""
        storage = tmp_path / 'storage'
        storage.mkdir()

        def denied(*args, **kwargs):
            raise PermissionError(1, 'Operation not permitted')

        monkeypatch.setattr(DownloadRunner.os, 'chmod', denied)
        calls = []
        monkeypatch.setattr(DownloadRunner, 'download_pano', recording_download_pano(calls))

        result = DownloadRunner.download_panorama_images(str(storage), gsv_pano_infos())

        assert sorted(calls) == sorted(GSV_PANO_IDS)
        assert result == (3, 0, 0, 0, 3)

    def test_ledger_rows_are_lf_terminated_like_the_pandas_writer_they_replace(self, monkeypatch, tmp_path):
        """Every existing image ledger was written by pandas to_csv, whose lineterminator defaults to
        os.linesep - '\\n' on the Linux scraper boxes. csv.writer's excel default is '\\r\\n', which would mix
        line endings inside one long-lived production file and put a trailing '\\r' on the downloaded column
        for anything grepping it."""
        storage, _ = call_main(monkeypatch, tmp_path, GSV_CSV_ROWS)

        raw = (storage / 'pano_id_log.csv').read_bytes()
        assert b'\r' not in raw
        assert raw.startswith(b'pano_id,downloaded,fetched_at\n')


class TestTheFetchTimestamp:
    """`pano_id_log.csv` gained a third field, `fetched_at`, in #114.

    The store is an archive (docs/ops.md) and mtime was the only record of when a panorama was fetched -
    which `refetch_panos`'s `already_clean` gate already leans on, and which any copy without `rsync -t`
    destroys. This is that record, written where it survives a copy.

    The whole change is two lines in the writer and one token in the reader, and the reader's token is the
    dangerous one: `len(row) != 2` silently skips a three-field row, so a timestamped ledger would parse as
    EMPTY with nothing raising. `test_a_mixed_width_ledger_reads_as_the_union` is the test that catches a
    revert of it.
    """

    def ledger_lines(self, storage):
        return (storage / 'pano_id_log.csv').read_text().strip().splitlines()

    def test_a_row_carries_a_timestamp_that_says_which_clock_it_is_on(self, monkeypatch, tmp_path):
        """log_timestamp, not a bare datetime.now(): a stamp with no offset is silently 7-8 hours out the
        moment a scraper host is not on UTC, which is the #101 defect in log.csv's column 1. Asserting
        tzinfo rather than a shape is what makes a naive stamp impossible to ship."""
        storage, _ = call_main(monkeypatch, tmp_path, GSV_CSV_ROWS)

        rows = self.ledger_lines(storage)[1:]
        assert rows, 'the run ledgered nothing'
        for row in rows:
            fields = row.split(',')
            assert len(fields) == 3, row
            assert datetime.fromisoformat(fields[2]).tzinfo is not None, row

    def test_the_stamp_is_last_so_ops_greps_keep_working(self, monkeypatch, tmp_path):
        """Every recovery procedure in docs/ops.md reads the ledger by column position - `cut -d, -f1` for
        the id, `cut -d, -f2` / `awk -F, '$2 == 0'` for the verdict. Inserting the stamp anywhere but last
        would move the column those read, silently. (An end-anchored `grep ',0$'` is the one form that does
        NOT survive, because the row now ends in the stamp - the docs say so rather than suggest it.)"""
        storage, _ = call_main(monkeypatch, tmp_path, GSV_CSV_ROWS)

        for row in self.ledger_lines(storage)[1:]:
            fields = row.split(',')
            assert fields[0] in GSV_PANO_IDS
            assert fields[1] in ('0', '1')

    def test_a_mixed_width_ledger_reads_as_the_union(self):
        """THE discrimination test for the reader change, and the ordinary state of every existing store:
        a two-column header, a million two-field rows written before #114, three-field rows after it.

        Against the old `len(row) != 2` the three-field rows vanish, so this returns only the old ids and
        the counters under-report. Nothing raises - which is the whole problem, because in production that
        reads as 'the corpus was never scraped'.
        """
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'pano_id_log.csv')
            with open(path, 'w', newline='') as f:
                f.write('pano_id,downloaded\n'
                        'old-success,1\n'
                        'old-failure,0\n'
                        'new-success,1,2026-09-10 11:04:05.123456-07:00\n'
                        'new-failure,0,2026-09-10 11:04:06.123456-07:00\n')

            ledgered, total, success, failure = DownloadRunner.progress_check(path)

        assert ledgered == {'old-success', 'old-failure', 'new-success', 'new-failure'}
        assert (total, success, failure) == (4, 2, 2)

    def test_a_timestamped_permanent_failure_is_still_terminal(self, monkeypatch, tmp_path):
        """The back-compat constraint that matters most: a `0` row means the source has nothing for this
        pano and it is never re-attempted. If a three-field row were invisible to the reader, every
        permanent failure would go back to Google every night - real request load, on exactly the panos
        that fail."""
        storage = tmp_path / 'storage'
        storage.mkdir()
        (storage / 'pano_id_log.csv').write_text(
            'pano_id,downloaded,fetched_at\n%s,0,2026-09-10 11:04:05.123456-07:00\n' % GSV_PANO_IDS[0])
        attempts = []
        monkeypatch.setattr(DownloadRunner, 'download_pano', recording_download_pano(attempts))

        DownloadRunner.download_panorama_images(str(storage), gsv_pano_infos()[:1])

        assert attempts == [], 'a ledgered 0-row is terminal whether or not it carries a timestamp'

    def test_an_existing_two_column_header_is_left_alone(self, monkeypatch, tmp_path):
        """A store created before #114 keeps its two-column header above three-field rows. Rewriting it
        would mean rewriting a production ledger in place - the O(n^2) truncate-on-crash path #55 removed -
        over the only record of what has been scraped. The reader skips the header by value, so a stale one
        costs nothing but a surprising `head -1`."""
        storage = tmp_path / 'storage'
        storage.mkdir()
        (storage / 'pano_id_log.csv').write_text('pano_id,downloaded\nalready-done,1\n')
        monkeypatch.setattr(DownloadRunner, 'download_pano', recording_download_pano([]))

        DownloadRunner.download_panorama_images(str(storage), gsv_pano_infos()[:1])

        lines = self.ledger_lines(storage)
        assert lines[0] == 'pano_id,downloaded', 'the old header must not be rewritten'
        assert len(lines[-1].split(',')) == 3, 'but new rows still carry the stamp'

    def test_a_skip_writes_a_blank_stamp_not_now(self, monkeypatch, tmp_path):
        """A skip is os.path.isfile() returning true: the pixels were fetched by an earlier run whose row is
        missing - killed between the save and the append, a ledger deleted as the force-retry lever, a store
        assembled by copy. Stamping NOW there relabels a 2019 fetch as today's, on a row that is never
        rewritten, and the next `rsync` without -t then destroys the mtime that contradicted it. Blank means
        unknown, the same thing a two-field row from before #114 means. Written against the first version,
        which stamped every verdict alike."""
        storage = tmp_path / 'storage'
        storage.mkdir()
        verdicts = {'on-disk-since-2019': downloaders.DownloadResult.skipped,
                    'fetched-tonight': downloaders.DownloadResult.success,
                    'fallback-tonight': downloaders.DownloadResult.fallback_success,
                    'nothing-there': downloaders.DownloadResult.failure}
        panos = [{'pano_id': p, 'source': 'gsv'} for p in verdicts]
        monkeypatch.setattr(DownloadRunner, 'download_pano', scripted_download_pano(verdicts))

        DownloadRunner.download_panorama_images(str(storage), panos)

        stamps = {}
        for row in self.ledger_lines(storage)[1:]:
            fields = row.split(',')
            assert len(fields) == 3, 'every row is three fields, a skip included: %r' % row
            stamps[fields[0]] = fields[2]
        assert stamps['on-disk-since-2019'] == '', 'a skip must not claim a fetch time it has no evidence for'
        for pano in ('fetched-tonight', 'fallback-tonight', 'nothing-there'):
            assert datetime.fromisoformat(stamps[pano]).tzinfo is not None, (pano, stamps[pano])

    def test_a_blank_stamp_still_reads_as_a_ledgered_verdict(self):
        """The reader must keep the row it now writes: `<id>,1,` is three fields with an empty third, and it
        gates the pano exactly as a stamped row does. Pairs with the writer test above - a reader that
        demanded a non-empty stamp would turn every re-registered pano into a nightly re-attempt."""
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'pano_id_log.csv')
            with open(path, 'w', newline='') as f:
                f.write('pano_id,downloaded,fetched_at\nre-registered,1,\nrefused,0,\n')

            ledgered, total, success, failure = DownloadRunner.progress_check(path)

        assert ledgered == {'re-registered', 'refused'}
        assert (total, success, failure) == (2, 1, 1)

    def test_a_four_field_row_is_still_damage(self):
        """Two widths are legal; a third is not. Written as a membership test rather than `>= 2` so a torn
        append with a surplus field stays damage instead of being trusted."""
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'pano_id_log.csv')
            with open(path, 'w', newline='') as f:
                f.write('pano_id,downloaded\ngood,1,2026-09-10 11:04:05.123456-07:00\ntorn,1,stamp,extra\n')

            ledgered, total, _, _ = DownloadRunner.progress_check(path)

        assert ledgered == {'good'} and total == 1


def test_pano_list_fetch_session_configuration(monkeypatch):
    """Pin the pano-list fetch's HTTP config (#51 review), in-process at the #52.1 seam - the fqdn is now a
    parameter, so no subprocess/runpy probe is needed.

    - timeout (30, 600): the read timeout applies per socket op INCLUDING the wait for the status line, and
      /adminapi/panos plausibly buffers the whole JSON server-side before its first byte on the largest
      cities — a tight read timeout would kill exactly the fetch it is meant to protect.
    - Retry read=0: a time-to-first-byte/read timeout must fail once, not hammer the admin endpoint six
      times; connect failures keep retrying.
    - trust_env off: parity with the http.client path this replaced (no env-proxy routing, no env CA
      overrides) on a fleet cron whose environment we don't control.
    - The retry adapter is mounted on http:// as well, so a redirect hop can't silently lose the policy.
    """
    captured = {}

    class _ProbeStop(Exception):
        """Raised by the stub before anything touches a socket."""

    def capturing_get(self, url, **kwargs):
        retries = {}
        for scheme in ('https', 'http'):
            retry = self.get_adapter(scheme + '://example.com').max_retries
            retries[scheme] = {'total': retry.total, 'connect': retry.connect, 'read': retry.read}
        captured.update(url=url, timeout=kwargs.get('timeout'), trust_env=self.trust_env, retries=retries)
        raise _ProbeStop()

    monkeypatch.setattr(requests.Session, 'get', capturing_get)

    with pytest.raises(_ProbeStop):
        DownloadRunner.fetch_pano_ids_from_webserver('sidewalk-test.invalid')

    assert captured['url'] == 'https://sidewalk-test.invalid/adminapi/panos'
    assert captured['timeout'] == (30, 600)
    assert captured['trust_env'] is False
    for scheme in ('https', 'http'):
        retry = captured['retries'][scheme]
        assert retry['total'] == 5, scheme
        assert retry['connect'] == 5, scheme
        assert retry['read'] == 0, scheme


def test_runtime_budget_arguments_are_passed_by_keyword():
    """#62 and #63 rewrite the same budget-threading call sites. Keywords turn that known merge collision
    into a loud conflict/NameError instead of silently slotting a datetime into the monotonic slot, where it
    only detonates when --max-runtime is set — i.e. in the nightly cron, never in this suite (#51 review)."""
    with open(RUNNER, encoding='utf-8') as f:
        tree = ast.parse(f.read())

    budget_calls = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = getattr(node.func, 'id', None) or getattr(node.func, 'attr', None)
            if name in ('download_panorama_images', 'download_depth_maps'):
                budget_calls[name] = node
    assert sorted(budget_calls) == ['download_depth_maps', 'download_panorama_images']

    for name, call in budget_calls.items():
        assert len(call.args) == 2, '%s: only storage and the pano list may be positional' % name
        keywords = {kw.arg for kw in call.keywords}
        assert 'run_start_monotonic' in keywords, name
        assert 'max_runtime_minutes' in keywords, name


class TestEveryDownloadResultLandsInItsOwnCounter:
    """The five-tuple download_panorama_images returns, and which verdicts get a terminal ledger row.

    That tuple is written straight into log.csv fields 7-11, which log_analyzer reads *positionally* - its
    failure-growth check reads image_fail and its zero-progress check sums image_success and
    image_fallback_success. So a transposition here is invisible in the scraper (the totals still add up)
    and silently corrupts the ops signal for every city. The trap is real: the counters are initialised in
    one order and returned in another.
    """

    def test_each_verdict_is_counted_in_its_own_slot(self, monkeypatch, tmp_path):
        storage = tmp_path / 'storage'
        storage.mkdir()
        # A DIFFERENT number of each verdict, deliberately. One of each would make every transposition
        # invisible - all four counters would read 1 and the tuple would be (1, 1, 1, 1, 4) whichever way
        # they were wired. These multiplicities make the returned tuple unique to the correct wiring.
        verdicts, panos = {}, []
        for verdict, count in ((downloaders.DownloadResult.success, 1),
                               (downloaders.DownloadResult.fallback_success, 2),
                               (downloaders.DownloadResult.skipped, 3),
                               (downloaders.DownloadResult.failure, 4)):
            for n in range(count):
                pano_id = 'pano-%s-%d' % (verdict, n)
                verdicts[pano_id] = verdict
                panos.append({'pano_id': pano_id, 'source': 'gsv'})
        monkeypatch.setattr(DownloadRunner, 'download_pano', scripted_download_pano(verdicts))

        result = DownloadRunner.download_panorama_images(str(storage), panos)

        assert result == (1, 2, 4, 3, 10), \
            'expected (success, fallback_success, fail, skipped, total)'

    def test_a_transient_error_is_counted_but_left_out_of_the_ledger(self, monkeypatch, tmp_path):
        """The #41 split. A permanent failure writes a terminal downloaded=0 row and is never retried; a
        raised exception writes no row at all, so the pano comes back next run."""
        storage = tmp_path / 'storage'
        storage.mkdir()
        monkeypatch.setattr(DownloadRunner, 'download_pano', scripted_download_pano({
            'pano-permanent': downloaders.DownloadResult.failure,
            'pano-transient': ConnectionError('connection reset'),
        }))

        result = DownloadRunner.download_panorama_images(
            str(storage), [{'pano_id': p, 'source': 'gsv'} for p in ('pano-permanent', 'pano-transient')])

        assert result == (0, 0, 2, 0, 2), 'both are this run’s failures'
        ledger = (storage / 'pano_id_log.csv').read_text()
        assert 'pano-permanent,0' in ledger
        assert 'pano-transient' not in ledger, 'a transient failure must not be ledgered'

    def test_a_duplicate_id_is_attempted_and_ledgered_once(self, monkeypatch, tmp_path):
        """candidates is already filtered against the ledger, so this guard only catches a duplicate that
        survived intake - which would otherwise be downloaded twice and written to the ledger twice, making
        the ledger's own counts disagree with the store."""
        storage = tmp_path / 'storage'
        storage.mkdir()
        calls = []
        monkeypatch.setattr(DownloadRunner, 'download_pano', recording_download_pano(calls))

        result = DownloadRunner.download_panorama_images(
            str(storage), [{'pano_id': 'pano-twice', 'source': 'gsv'}] * 2)

        assert calls == ['pano-twice']
        assert result == (1, 0, 0, 0, 1)
        assert (storage / 'pano_id_log.csv').read_text().count('pano-twice') == 1


class TestAServerFetchIsCheckedAndNormalised:
    """fetch_pano_ids_from_webserver's two failure-shaped responses.

    test_pano_list_fetch_session_configuration above stops the request before it returns, so nothing
    exercised what happens to a response that actually arrives.
    """

    @staticmethod
    def respond(monkeypatch, status_code, payload=None):
        class _Response:
            def __init__(self):
                self.status_code = status_code

            def raise_for_status(self):
                if self.status_code >= 400:
                    raise requests.HTTPError('%s' % self.status_code, response=self)

            def json(self):
                return payload

        monkeypatch.setattr(requests.Session, 'get', lambda self, url, **kwargs: _Response())

    def test_a_server_error_raises_rather_than_returning_an_empty_corpus(self, monkeypatch):
        """A 500 or a proxy error page must not read as "this city has no panos". The run would report a
        clean night with zero work, and the log.csv row would be indistinguishable from a finished city.
        """
        self.respond(monkeypatch, 500)

        with pytest.raises(requests.HTTPError):
            DownloadRunner.fetch_pano_ids_from_webserver('sidewalk-test.invalid')

    def test_numeric_and_duplicate_ids_are_normalised_on_the_server_path_too(self, monkeypatch):
        """The #46 bug class. Mapillary ids are all-numeric, and JSON has no string/number distinction to
        lean on - an int id here would be compared against the ledger's strings and never match, so the
        pano would be re-downloaded every night forever.
        """
        self.respond(monkeypatch, 200, payload=[
            {'pano_id': 123456789012345, 'source': 'mapillary'},
            {'pano_id': '123456789012345', 'source': 'mapillary'},
            {'pano_id': 'gsvPanoIdAAAAAAAAAAAAA', 'source': 'gsv'},
            {'pano_id': '', 'source': 'gsv'},
            {'pano_id': 'tutorial', 'source': 'gsv'},
        ])

        records = DownloadRunner.fetch_pano_ids_from_webserver('sidewalk-test.invalid')

        ids = [r['pano_id'] for r in records]
        assert all(isinstance(i, str) for i in ids), ids
        assert ids == ['123456789012345', 'gsvPanoIdAAAAAAAAAAAAA'], \
            'the numeric duplicate, the empty id and the tutorial pano should all be gone'


# --- log.csv's clock (#101) -------------------------------------------------------------------------------
#
# start_time was `str(datetime.now())`: the scraper host's local wall reading with nothing to say which clock
# that is. Harmless only while every host runs UTC, which is precisely the assumption #101 removes by pinning
# the schedule to America/Los_Angeles. The durations beside it were wall-clock differences, which a DST
# transition inside the new night window would move by an hour.

class TestTheLogTimestampSaysWhichClockItIsOn:

    def test_a_real_runs_row_carries_a_utc_offset(self, tmp_path):
        """The end-to-end claim, through the real script: field 0 parses as an AWARE datetime.

        This is the assertion `str(datetime.now())` cannot pass, so it is the one that pins the change.
        """
        storage, result = run_downloader(tmp_path, '--skip-depth')
        assert result.returncode == 0, result.stderr

        parsed = datetime.fromisoformat(last_log_fields(storage)[0])
        assert parsed.tzinfo is not None, \
            'log.csv start_time must carry an offset; a bare local reading is only unambiguous on a UTC host'
        assert parsed.utcoffset() is not None

    def test_the_crash_path_timestamp_carries_one_too(self, tmp_path, monkeypatch):
        """A run that dies before the scrape starts writes its own timestamp down a separate code path (#49).

        Two call sites, one contract - and this is the row that matters most, since a crashed run is exactly
        when someone reads the log to work out *when* it happened.
        """
        storage = tmp_path / 'storage'
        storage.mkdir()

        def explode(_fqdn, conditions=None):
            raise requests.exceptions.ConnectionError('no network')

        monkeypatch.setattr(DownloadRunner, 'fetch_pano_ids_from_webserver', explode)
        with pytest.raises(requests.exceptions.ConnectionError):
            DownloadRunner.run('sidewalk-test.invalid', str(storage))

        parsed = datetime.fromisoformat(last_log_fields(storage)[0])
        assert parsed.tzinfo is not None

    def test_it_names_an_instant_rather_than_a_wall_reading(self):
        """Given an aware time, the string must denote the same INSTANT when read back.

        An implementation that formats the wall part and drops the offset passes every "does it look like a
        date" check and fails this one, which is the whole difference the column is being changed for.
        """
        moment = datetime(2026, 3, 8, 1, 30, 0, tzinfo=timezone(timedelta(hours=5, minutes=30)))
        assert datetime.fromisoformat(DownloadRunner.log_timestamp(moment)) == moment

    def test_a_naive_argument_is_stamped_with_the_hosts_own_offset(self):
        """The production call passes the naive datetime.now() the run already took. Rendering that without
        an offset is the defect; rendering it with the host's offset is the fix, and it must denote the same
        instant the host meant."""
        naive = datetime(2026, 9, 5, 20, 30, 4, 277106)
        stamped = datetime.fromisoformat(DownloadRunner.log_timestamp(naive))
        assert stamped.tzinfo is not None
        assert stamped == naive.astimezone()

    def test_every_row_is_the_same_width(self):
        """str(datetime) omits ".ffffff" when the microsecond lands on exactly 0, so a long-lived log grew
        two timestamp widths and read_log had to pin format="ISO8601" to survive them. Nothing forced that
        variability - it was free to remove while replacing the call."""
        on_the_second = DownloadRunner.log_timestamp(datetime(2026, 9, 5, 20, 30, 4, 0))
        with_micros = DownloadRunner.log_timestamp(datetime(2026, 9, 5, 20, 30, 4, 277106))
        assert '.000000' in on_the_second
        assert len(on_the_second) == len(with_micros)

    def test_the_timestamp_is_one_csv_field(self):
        """log.csv is positional and comma-joined by hand (write_log_csv_row). A separator that introduced a
        comma would shift all 17 columns after it and the analyzer would parse silently-wrong counts."""
        assert ',' not in DownloadRunner.log_timestamp(datetime(2026, 9, 5, 20, 30, 4, 277106))


class _WallClockThatJumpsAnHour:
    """A stand-in for DownloadRunner's `datetime` whose now() moves an hour forward on every call.

    That is the shape of a DST transition (or an NTP step) landing mid-run. It is not hypothetical under
    #101: the queue's Pacific night window contains 02:00 local, which is exactly when the transition fires.
    """

    def __init__(self, first):
        self._next = first

    def now(self):
        value = self._next
        self._next = value + timedelta(hours=1)
        return value


class TestDurationsAreMeasuredOnAClockThatCannotJump:

    def test_a_wall_clock_jump_does_not_invent_an_hour_of_runtime(self, monkeypatch, tmp_path):
        """Every duration column must stay 0 for a run that took no time, however far the wall clock moves.

        With durations computed as differences of datetime.now() readings, this run records 60 in each of the
        four duration columns. log_analyzer's rule 4 warns at 3x the median runtime, so a DST transition
        inside the night window produced a fleet-wide burst of "abnormally long run" warnings with nothing
        actually wrong - and, worse, one real long run per city that nobody would look at twice afterwards.
        """
        monkeypatch.setattr(DownloadRunner, 'datetime', _WallClockThatJumpsAnHour(datetime(2026, 11, 1, 1, 30)))

        storage, calls = call_main(monkeypatch, tmp_path, GSV_CSV_ROWS)

        fields = last_log_fields(storage)
        assert len(calls) == len(GSV_PANO_IDS), 'the run itself should be unaffected'
        # Columns 5 (xml), 11 (image), 16 (depth) and 17 (total) are the durations; see docs/ops.md.
        assert [fields[5], fields[11], fields[16], fields[17]] == ['0', '0', '0', '0'], \
            'a wall-clock jump reached the duration columns: %r' % (fields,)

    def test_the_timestamp_still_comes_from_the_wall_clock(self, monkeypatch, tmp_path):
        """The other half of the same split, so nobody "fixes" this by putting a monotonic reading in
        column 0. time.monotonic()'s zero is arbitrary - it says nothing about when the run happened."""
        monkeypatch.setattr(DownloadRunner, 'datetime', _WallClockThatJumpsAnHour(datetime(2026, 11, 1, 1, 30)))

        storage, _ = call_main(monkeypatch, tmp_path, GSV_CSV_ROWS)

        parsed = datetime.fromisoformat(last_log_fields(storage)[0])
        assert parsed.replace(tzinfo=None) == datetime(2026, 11, 1, 1, 30)
        assert parsed.tzinfo is not None


def _small_jpeg():
    buf = io.BytesIO()
    Image.new('RGB', (8, 8), (120, 120, 120)).save(buf, 'jpeg')
    return buf.getvalue()


class TestAMapillaryVerdictReachesTheLedgerThroughTheRealDispatcher:
    """#99's second half: the composition nothing else drives.

    Every other ledger test in this file replaces download_pano wholesale, and test_image_downloaders.py pins
    what mapillary.download_single_pano RETURNS - so each half of the #41 contract is pinned and their
    composition was inferred. The 2026-09-01 harm was the ledger row itself (161 false downloaded=0 rows,
    hand-edited out on the store), so these drive real Mapillary response shapes through the real dispatcher
    into pano_id_log.csv and assert what the file gained. Only the HTTP session is faked.
    """

    class _Response:
        def __init__(self, status_code=200, payload=None, chunks=()):
            self.status_code = status_code
            self._payload = payload
            self._chunks = chunks

        def json(self):
            return self._payload

        def raise_for_status(self):
            if self.status_code >= 400:
                raise requests.HTTPError('%s' % self.status_code, response=self)

        def iter_content(self, chunk_size=None):
            yield from self._chunks

    class _Wire:
        """Answers by URL and records what was asked, so the loop's shuffling of unattempted panos cannot
        change what any pano sees."""

        def __init__(self, routes, asked):
            self.routes, self.asked = routes, asked

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            self.asked.append(url)
            return self.routes[url]

    IMAGE_URL = 'https://cdn.example/rendition.jpg'
    # A real JPEG: the downloader checks the SOF header before the rename, so a placeholder would be refused.
    IMAGE_BYTES = _small_jpeg()
    # The #99 shape: a 200 that carries Meta's error envelope rather than the record asked for.
    ENVELOPE = {'error': {'message': 'Invalid OAuth 2.0 Access Token', 'type': 'MLYApiException', 'code': 190}}

    def _wire_up(self, monkeypatch, metadata_by_pano):
        monkeypatch.setenv(downloaders.mapillary.TOKEN_ENV_VAR, 'test-token')
        routes = {'%s/%s' % (downloaders.mapillary.GRAPH_API_BASE, pano_id): response
                  for pano_id, response in metadata_by_pano.items()}
        routes[self.IMAGE_URL] = self._Response(chunks=[self.IMAGE_BYTES])
        asked = []
        monkeypatch.setattr(downloaders.mapillary, '_session', lambda: self._Wire(routes, asked))
        return asked

    def _shapes(self):
        return {
            '100000000000001': self._Response(payload={'id': '100000000000001',
                                                       'thumb_original_url': self.IMAGE_URL}),
            '100000000000002': self._Response(status_code=404),
            '100000000000003': self._Response(payload={'id': '100000000000003'}),
            '100000000000004': self._Response(payload=self.ENVELOPE),
            '100000000000005': self._Response(status_code=401),
            # The envelope at the one status whose body used to be trusted without being read.
            '100000000000006': self._Response(status_code=404, payload=self.ENVELOPE),
        }

    @staticmethod
    def _ledger_rows(storage):
        return ledger_verdict_rows(storage)

    def test_only_a_verdict_on_the_pano_writes_a_row(self, monkeypatch, tmp_path):
        storage = tmp_path / 'storage'
        storage.mkdir()
        shapes = self._shapes()
        self._wire_up(monkeypatch, shapes)

        result = DownloadRunner.download_panorama_images(
            str(storage), [{'pano_id': pano_id, 'source': 'mapillary'} for pano_id in shapes])

        assert result == (1, 0, 5, 0, 6), '(success, fallback_success, fail, skipped, total)'
        assert self._ledger_rows(storage) == ['100000000000001,1', '100000000000002,0', '100000000000003,0'], \
            'the two envelopes and the 401 are conditions of the RUN and must leave no row'
        assert os.listdir(storage / '10') == ['100000000000001.jpg']
        assert (storage / '10' / '100000000000001.jpg').read_bytes() == self.IMAGE_BYTES

    def test_three_real_no_rendition_verdicts_trip_the_breaker(self, monkeypatch, tmp_path):
        """The #113 breaker driven by the real downloader, not by a stubbed download_pano.

        Every test in TestASourceThatFailsPermanentlyInARowStopsBeingLedgered replaces download_pano
        wholesale, so "an omitted thumb_original_url is a permanent verdict" and "the breaker counts
        permanent verdicts" were pinned as two halves with the composition inferred - which is precisely
        what this class's docstring says #99 taught. The scope-less token this breaker exists for produces
        exactly this shape: an otherwise-healthy 200 that names the image and omits the URL.
        """
        storage = tmp_path / 'storage'
        storage.mkdir()
        shapes = {'10000000000000%d' % n: self._Response(payload={'id': '10000000000000%d' % n})
                  for n in (1, 2, 3)}
        self._wire_up(monkeypatch, shapes)
        monkeypatch.setattr(DownloadRunner.random, 'shuffle', lambda seq: None)

        result = DownloadRunner.download_panorama_images(
            str(storage), [{'pano_id': pano_id, 'source': 'mapillary'} for pano_id in shapes])

        assert result == (0, 0, 3, 0, 3)
        assert self._ledger_rows(storage) == ['100000000000001,0', '100000000000002,0'], \
            'the third verdict trips the breaker and is withheld'
        assert os.listdir(storage / '10') == [], 'the shard dir is made before the verdict, and stays empty'

    def test_the_next_run_re_attempts_exactly_the_unledgered_panos(self, monkeypatch, tmp_path):
        """The other half of "no row": the pano comes back. A run with the token fixed picks up precisely the
        three that were written off by the run's condition, and touches none of the three that were decided."""
        storage = tmp_path / 'storage'
        storage.mkdir()
        shapes = self._shapes()
        panos = [{'pano_id': pano_id, 'source': 'mapillary'} for pano_id in shapes]
        self._wire_up(monkeypatch, shapes)
        DownloadRunner.download_panorama_images(str(storage), panos)

        healed = {pano_id: self._Response(payload={'id': pano_id, 'thumb_original_url': self.IMAGE_URL})
                  for pano_id in ('100000000000004', '100000000000005', '100000000000006')}
        asked = self._wire_up(monkeypatch, healed)
        result = DownloadRunner.download_panorama_images(str(storage), panos)

        # Counters are seeded from the ledger (progress_check): the two 0-rows are prior failures and the
        # 1-row a prior success reported as skipped. The three downloads are the whole of tonight's work.
        assert result == (3, 0, 2, 1, 6), '(success, fallback_success, fail, skipped, total)'
        metadata_asked = sorted(url.rsplit('/', 1)[1] for url in asked if url != self.IMAGE_URL)
        assert metadata_asked == ['100000000000004', '100000000000005', '100000000000006']
        assert self._ledger_rows(storage) == ['100000000000001,1', '100000000000002,0', '100000000000003,0',
                                              '100000000000004,1', '100000000000005,1', '100000000000006,1']


class TestAPanoramaxVerdictReachesTheLedgerThroughTheRealDispatcher:
    """The same composition as the Mapillary class above, for the source added by #110.

    Worth driving separately rather than trusting the parallel: Panoramax reaches the ledger through a
    different verdict table (a real 404 instead of Mapillary's 400, plus two verdicts Mapillary has no
    analogue for - a flat photograph and a picture with no hd asset), and Bayonne opens 2026-09-18 with no
    opportunity to discover a wrong row on a staging city first. Only the HTTP session is faked.

    The response/wire doubles are the Mapillary class's, reused deliberately: two copies would drift, and
    what they model - "answer by URL, record what was asked" - is not source-specific.
    """

    _Response = TestAMapillaryVerdictReachesTheLedgerThroughTheRealDispatcher._Response
    _Wire = TestAMapillaryVerdictReachesTheLedgerThroughTheRealDispatcher._Wire

    IMAGE_URL = 'https://panoramax.ign.fr/api/pictures/x/hd.jpg'
    IMAGE_BYTES = _small_jpeg()

    # Four ids chosen for four DIFFERENT two-character shards, because UUID sharding is the one storage
    # property this source does not share with the other two (16 million ids over 256 hex prefixes, against
    # GSV's base64-ish alphabet) and nothing else in the suite would notice it breaking.
    HEALTHY = '4ebd63bc-9b6f-4ea8-94d4-6eec2b6ce6a6'
    # Two more healthy pictures, so that a success sits between each pair of permanent verdicts and this
    # class measures the verdict TABLE rather than #113's breaker. Panoramax took a breaker entry when the
    # two branches met, and three permanent verdicts adjacent - which is what this corpus was before, since
    # a raise does not forgive the count - trips it, withholds the third row and leaves the tail
    # unattempted. That is correct behaviour and belongs in the breaker's own class; here it would mean
    # this class silently stopped exercising two of the three shapes it exists for.
    HEALTHY_2 = 'e51a0d94-5555-4666-8777-888899990000'
    HEALTHY_3 = 'f62b1ea5-6666-4777-8888-99990000aaaa'
    ABSENT = 'de0d8e2f-6063-4811-8bfd-c39af3256aa3'
    FLAT = 'a2800cba-1111-4222-8333-444455556666'
    NO_HD = 'b17c9f01-2222-4333-8444-555566667777'
    ENVELOPE_200 = 'c93d1e55-3333-4444-8555-666677778888'
    UNREACHABLE = 'd05f2a77-4444-4555-8666-777788889999'

    def _item(self, pano_id, field_of_view=360, assets=None):
        return {
            'id': pano_id,
            'type': 'Feature',
            'assets': {'hd': {'type': 'image/jpeg', 'href': self.IMAGE_URL}} if assets is None else assets,
            'properties': {'pers:interior_orientation': {'field_of_view': field_of_view},
                           'license': 'etalab-2.0', 'geovisio:producer': 'sig_bayonne'},
        }

    def _shapes(self):
        return {
            self.HEALTHY: self._Response(payload=self._item(self.HEALTHY)),
            self.HEALTHY_2: self._Response(payload=self._item(self.HEALTHY_2)),
            # Measured 2026-09-08: a well-formed uuid the catalog does not have.
            self.ABSENT: self._Response(status_code=404,
                                        payload={'status': 404, 'message': 'Feature not found'}),
            self.HEALTHY_3: self._Response(payload=self._item(self.HEALTHY_3)),
            self.FLAT: self._Response(payload=self._item(self.FLAT, field_of_view=92)),
            self.NO_HD: self._Response(payload=self._item(self.NO_HD, assets={
                'sd': {'href': 'https://panoramax.ign.fr/api/pictures/x/sd.jpg'}})),
            self.ENVELOPE_200: self._Response(payload={'status': 404, 'message': 'Feature not found'}),
            self.UNREACHABLE: self._Response(status_code=503),
        }

    def _wire_up(self, monkeypatch, metadata_by_pano):
        routes = {'%s/pictures/%s' % (downloaders.panoramax.CATALOG_API_BASE, pano_id): response
                  for pano_id, response in metadata_by_pano.items()}
        routes[self.IMAGE_URL] = self._Response(chunks=[self.IMAGE_BYTES])
        asked = []
        monkeypatch.setattr(downloaders.panoramax, 'retrying_session',
                            lambda: self._Wire(routes, asked))
        return asked

    @staticmethod
    def _ledger_rows(storage):
        return ledger_verdict_rows(storage)

    def test_only_a_verdict_on_the_picture_writes_a_row(self, monkeypatch, tmp_path):
        storage = tmp_path / 'storage'
        storage.mkdir()
        shapes = self._shapes()
        self._wire_up(monkeypatch, shapes)
        # The loop shuffles (#40/#41), which would make the breaker's view of this corpus differ run
        # to run and this test flaky rather than wrong. _shapes()' order already keeps three verdicts
        # from being adjacent; pinning it makes that true of the run as well as of the dict.
        monkeypatch.setattr(DownloadRunner.random, 'shuffle', lambda seq: None)

        result = DownloadRunner.download_panorama_images(
            str(storage), [{'pano_id': pano_id, 'source': 'panoramax'} for pano_id in shapes])

        assert result == (3, 0, 5, 0, 8), '(success, fallback_success, fail, skipped, total)'
        assert self._ledger_rows(storage) == sorted(['%s,1' % self.HEALTHY, '%s,1' % self.HEALTHY_2,
                                                     '%s,1' % self.HEALTHY_3, '%s,0' % self.ABSENT,
                                                     '%s,0' % self.FLAT, '%s,0' % self.NO_HD]), \
            'the rewritten envelope and the 503 are conditions of the RUN and must leave no row'
        assert os.listdir(storage / self.HEALTHY[:2]) == ['%s.jpg' % self.HEALTHY]
        assert (storage / self.HEALTHY[:2] / ('%s.jpg' % self.HEALTHY)).read_bytes() == self.IMAGE_BYTES

    def test_the_flat_picture_is_written_off_once_rather_than_re_fetched_nightly(self, monkeypatch, tmp_path):
        """A third of the pictures in the Bayonne bbox are flat (measured 2026-09-08). The ledger row is what
        stops the whole of that third from being requested, decoded and discarded every night - and, more to
        the point, what proves the refusal reached the ledger rather than only the return value."""
        storage = tmp_path / 'storage'
        storage.mkdir()
        shapes = self._shapes()
        panos = [{'pano_id': pano_id, 'source': 'panoramax'} for pano_id in shapes]
        monkeypatch.setattr(DownloadRunner.random, 'shuffle', lambda seq: None)
        self._wire_up(monkeypatch, shapes)
        DownloadRunner.download_panorama_images(str(storage), panos)

        asked = self._wire_up(monkeypatch, shapes)
        DownloadRunner.download_panorama_images(str(storage), panos)

        requested = sorted(url.rsplit('/', 1)[1] for url in asked if url != self.IMAGE_URL)
        assert requested == sorted([self.ENVELOPE_200, self.UNREACHABLE]), \
            'only the two unledgered conditions come back; the six decided panos cost nothing'
        assert os.listdir(storage / self.FLAT[:2]) == [], 'and no flat photograph was ever stored'


class TestAGsvProbeRefusedWithABlackBodyReachesNoLedgerRow:
    """#166 option (b), composed through the real image loop: the GSV counterpart of the two classes above.

    test_gsv_stitcher pins that a non-200 probe RAISES, and the loop's except block pins that a raise leaves
    no row - two halves, composition inferred, which is the shape this file's dispatcher classes exist to
    close. Without this class, a loop that ledgered an HTTPError from gsv as downloaded=0 survived the whole
    suite. Driven through the real dispatcher, gsv.download_single_pano and a real requests.Session; only the
    socket is canned (test_gsv_stitcher.canned_cbk).
    """

    PANO = 'gsvRefusedAAAAAAAAAAAA'

    def panos(self):
        return [{'pano_id': self.PANO, 'source': 'gsv', 'width': 1024, 'height': 512}]

    def test_a_403_black_probe_is_counted_unledgered_and_asked_again(self, monkeypatch, tmp_path):
        storage = tmp_path / 'storage'
        storage.mkdir()
        adapter = canned_cbk(monkeypatch, lambda url: (403, CBK_BLACK_BODY))

        result = DownloadRunner.download_panorama_images(str(storage), self.panos())

        assert result == (0, 0, 1, 0, 1), '(success, fallback_success, fail, skipped, total)'
        assert ledger_verdict_rows(storage) == [], 'a refused probe is a condition of the run, not a verdict'
        first_run_requests = len(adapter.served)
        assert first_run_requests > 0

        result = DownloadRunner.download_panorama_images(str(storage), self.panos())

        assert result == (0, 0, 1, 0, 1)
        assert len(adapter.served) > first_run_requests, 'the unledgered pano must be asked again next run'
        assert ledger_verdict_rows(storage) == []

    def test_control_two_200_black_probes_are_the_permanent_verdict(self, monkeypatch, tmp_path):
        """The same bytes under a 200 are Google's answer for a retired id, and must still write the 0-row -
        so the test above measures the status, not the body."""
        storage = tmp_path / 'storage'
        storage.mkdir()
        adapter = canned_cbk(monkeypatch, lambda url: (200, CBK_BLACK_BODY))

        result = DownloadRunner.download_panorama_images(str(storage), self.panos())

        assert result == (0, 0, 1, 0, 1)
        assert ledger_verdict_rows(storage) == ['%s,0' % self.PANO]
        first_run_requests = len(adapter.served)

        DownloadRunner.download_panorama_images(str(storage), self.panos())

        assert len(adapter.served) == first_run_requests, 'a ledgered verdict is never re-asked'

    def test_a_pure_403_block_at_the_probe_trips_the_pushback_breaker(self, monkeypatch, tmp_path):
        """#162 composed with #166: every GSV pano meets the probe first, so this is where a host-wide 403
        block arrives - as the HTTPError #166 raises. It used to be an ordinary failure per pano, so the
        breaker never counted it and the city tried every GSV pano and exited 0."""
        storage = tmp_path / 'storage'
        storage.mkdir()
        latch = tmp_path / 'latch'
        adapter = canned_cbk(monkeypatch, lambda url: (403, CBK_BLACK_BODY))
        monkeypatch.setattr(DownloadRunner.random, 'shuffle', lambda seq: None)
        panos = [{'pano_id': 'gsvRefused%dAAAAAAAAAAA' % n, 'source': 'gsv', 'width': 1024, 'height': 512}
                 for n in range(5)]
        tripped, stop_reasons = set(), {'image_stop': None, 'depth_stop': None}

        result = DownloadRunner.download_panorama_images(
            str(storage), panos, tripped_sources=tripped, stop_reasons=stop_reasons,
            block_latch_path=str(latch), pace_state_path=str(tmp_path / 'pace'))

        assert tripped == {'gsv'}
        assert stop_reasons['image_stop'] == 'blocked'
        assert result == (0, 0, 3, 0, 3), 'three refused panos, then the rest left unattempted'
        assert len(adapter.served) == 3, 'one refused zoom-3 probe per pano, and nothing after the trip'
        assert latch.exists()
        assert ledger_verdict_rows(storage) == []


class TestADimensionlessGsvPanoThroughTheImageLoop:
    """#184 composed through the real dispatcher and the real ledger: a GSV record with no width/height.

    Before #184 every such pano was ledgered downloaded=0 at zero requests - 1,349 washington-dc panos on
    2026-09-24/25, never re-asked. Photometa and the tiles are stubbed; the loop, gsv.download_single_pano and
    ImageLedger are real.
    """

    PANO = 'gsvDimlessAAAAAAAAAAAA'

    def panos(self):
        return [{'pano_id': self.PANO, 'source': 'gsv', 'has_labels': True}]

    def tiles(self, monkeypatch):
        from test_gsv_stitcher import RED, jpeg_bytes, stub_tiles
        body = jpeg_bytes(RED)
        return stub_tiles(monkeypatch, lambda tile: (tile[0], tile[1], body))

    def test_a_live_one_is_saved_at_googles_frame_and_ledgered_1(self, monkeypatch, tmp_path, capsys, caplog):
        from test_gsv_stitcher import deny_probe, stub_photometa
        storage = tmp_path / 'storage'
        storage.mkdir()
        stub_photometa(monkeypatch, [(512, 256), (1024, 512)])
        deny_probe(monkeypatch)
        self.tiles(monkeypatch)

        with caplog.at_level(logging.INFO):
            result = DownloadRunner.download_panorama_images(str(storage), self.panos())

        assert result == (1, 0, 0, 0, 1)
        assert ledger_verdict_rows(storage) == ['%s,1' % self.PANO]
        saved = storage / self.PANO[:2] / (self.PANO + '.jpg')
        assert downloaders.common.jpeg_dimensions(str(saved)) == (1024, 512)
        # The run says how many, on both channels (#184 acceptance criterion).
        out = capsys.readouterr().out
        assert '1 GSV pano(s) took their frame from photometa' in out
        assert any('1 GSV pano(s) took their frame from photometa' in r.getMessage() for r in caplog.records)

    def test_a_retired_one_is_ledgered_0_on_two_black_probe_tiles(self, monkeypatch, tmp_path):
        from test_gsv_stitcher import stub_photometa, stub_probe
        storage = tmp_path / 'storage'
        storage.mkdir()
        probes = stub_probe(monkeypatch, pick_zoom=-1)
        asked = stub_photometa(monkeypatch, gone=True)
        self.tiles(monkeypatch)

        result = DownloadRunner.download_panorama_images(str(storage), self.panos())

        assert result == (0, 0, 1, 0, 1)
        assert ledger_verdict_rows(storage) == ['%s,0' % self.PANO]
        assert (len(asked), len(probes)) == (1, 2), 'never again a verdict without asking Google'

    def test_under_a_fresh_latch_it_is_counted_unledgered_and_asked_again(self, monkeypatch, tmp_path, capsys):
        from downloaders import gsv
        from test_gsv_stitcher import deny_probe, stub_photometa
        storage = tmp_path / 'storage'
        storage.mkdir()
        latch = tmp_path / 'latch'
        gsv._write_block_latch(str(latch))
        asked = stub_photometa(monkeypatch, [(512, 256), (1024, 512)])
        deny_probe(monkeypatch)
        self.tiles(monkeypatch)

        result = DownloadRunner.download_panorama_images(str(storage), self.panos(), block_latch_path=str(latch),
                                                         pace_state_path=str(tmp_path / 'pace'))

        assert result == (0, 0, 1, 0, 1)
        assert ledger_verdict_rows(storage) == [], 'no frame tonight is not a verdict about the pano'
        assert asked == []
        assert '1 GSV pano(s) had no frame tonight' in capsys.readouterr().out

        latch.unlink()
        result = DownloadRunner.download_panorama_images(str(storage), self.panos(), block_latch_path=str(latch),
                                                         pace_state_path=str(tmp_path / 'pace'))

        assert result == (1, 0, 0, 0, 1)
        assert ledger_verdict_rows(storage) == ['%s,1' % self.PANO]

    def test_a_city_with_no_dimensionless_pano_prints_no_count(self, monkeypatch, tmp_path, capsys):
        from test_gsv_stitcher import deny_probe, stub_photometa
        storage = tmp_path / 'storage'
        storage.mkdir()
        stub_photometa(monkeypatch, [(512, 256), (1024, 512)])
        deny_probe(monkeypatch)
        self.tiles(monkeypatch)

        DownloadRunner.download_panorama_images(
            str(storage), [{'pano_id': self.PANO, 'source': 'gsv', 'width': 1024, 'height': 512}])

        assert 'frame from photometa' not in capsys.readouterr().out


class TestPanoramaxNeedsNoCredentialToBeSupported:
    """#110: the word `panoramax` in filter_supported_sources is the whole of what stands between Bayonne
    opening and a city that silently downloads nothing every night (#101's failure shape)."""

    def panos(self):
        return [{'pano_id': 'gsvPanoIdAAAAAAAAAAAAA', 'source': 'gsv'},
                {'pano_id': '4ebd63bc-9b6f-4ea8-94d4-6eec2b6ce6a6', 'source': 'panoramax'},
                {'pano_id': '111111111111111', 'source': 'mapillary'},
                {'pano_id': 'de0d8e2f-6063-4811-8bfd-c39af3256aa3', 'source': 'panoramax'}]

    def test_panoramax_survives_the_filter_with_no_token_set(self, monkeypatch, capsys, caplog):
        """The catalog is keyless, so unlike Mapillary there is no environment variable whose absence can
        drop a city - and nothing to warn about. This is also the regression test for the shape the issue
        describes: before #110 both Panoramax panos left here as "unsupported source"."""
        monkeypatch.delenv(downloaders.mapillary.TOKEN_ENV_VAR, raising=False)

        with caplog.at_level(logging.WARNING):
            kept = DownloadRunner.filter_supported_sources(self.panos())

        assert [p['pano_id'] for p in kept] == ['gsvPanoIdAAAAAAAAAAAAA',
                                                '4ebd63bc-9b6f-4ea8-94d4-6eec2b6ce6a6',
                                                'de0d8e2f-6063-4811-8bfd-c39af3256aa3']
        out = capsys.readouterr().out
        assert 'panoramax' not in out.lower() and 'panoramax' not in caplog.text.lower()
        # The Mapillary warning still fires; what must not appear is an unsupported-source warning.
        assert 'unsupported source' not in out

    def test_the_dispatcher_routes_panoramax_to_its_own_module(self, monkeypatch, tmp_path):
        """downloaders.download_pano raises ValueError for an unknown source, so this is what fails if the
        filter learns the word and the dispatcher does not."""
        seen = []
        monkeypatch.setattr(downloaders.panoramax, 'download_single_pano',
                            lambda storage, info: seen.append(info) or downloaders.common.DownloadResult.success)

        result = downloaders.download_pano(str(tmp_path), {'pano_id': 'u', 'source': 'panoramax'})

        assert result == downloaders.common.DownloadResult.success
        assert [info['source'] for info in seen] == ['panoramax']


class TestASourceThatFailsPermanentlyInARowStopsBeingLedgered:
    """#113: the image loop's run-level breaker.

    A permanent verdict writes a downloaded=0 row that is never revisited, and undoing one means hand-editing
    pano_id_log.csv on the shared store - which is what the 2026-09-01 incident cost (161 false rows on
    richmond-va). The condition that produces false verdicts wholesale is not a property of any pano: a token
    that has lost the needed scope, answered the way Meta's Graph family commonly answers a permission-denied
    field, by OMITTING it from an otherwise-healthy 200 record. That is byte-for-byte the shape
    mapillary.original_rendition_url is required to read as permanent (#99), so no body check can tell the
    two apart. A breaker does not have to.

    Why it is keyed on SOURCE rather than on the no-rendition verdict specifically: measured over the
    production ledgers on 2026-09-06, the permanent-failure rate is 0 of 9,229 on richmond-va (the only
    Mapillary city, whole corpus, after the 2026-09-05 catch-up) and 7.9-8.4% on the large GSV cities
    (seattle-wa 14,603/183,682; chicago-il 22,985/272,755). At 8.4% a source-blind breaker would trip about
    every 1,700 panos on ordinary retired-imagery verdicts. GSV therefore carries its own, much larger
    threshold (#166), and test_gsv_verdicts_one_short_of_its_threshold_are_all_ledgered is that measurement
    as a test.

    Two tests hold the keying apart, and they catch different mutants (a 2026-09-09 review corrected a claim
    that one of them did it alone): the GSV test catches a breaker that TRIPS source-blind, while
    test_another_sources_verdicts_neither_count_nor_reset catches one that merely COUNTS source-blind and
    trips per source - which the GSV test passes, because its verdicts stay under GSV's own threshold.
    """

    @staticmethod
    def ledger_rows(storage):
        return ledger_verdict_rows(storage, sort=False)

    @staticmethod
    def mapillary_panos(count):
        return [{'pano_id': 'mly-%d' % n, 'source': 'mapillary'} for n in range(count)]

    @staticmethod
    def gsv_panos(count):
        return [{'pano_id': 'gsv-%d' % n, 'source': 'gsv'} for n in range(count)]

    def drive(self, monkeypatch, storage, panos, verdicts, **phase_kwargs):
        """Run the image phase over `panos` in list order, returning (result tuple, attempt order).

        The loop shuffles what it attempts (#40/#41), which is right in production and useless here: a
        breaker counts CONSECUTIVE outcomes, so a test that cannot fix the order cannot state what it is
        testing. Neutralised the same way TestSourceOrdering does it. `phase_kwargs` go straight through to
        download_panorama_images (the out-parameters, the latch paths).
        """
        calls = []
        monkeypatch.setattr(DownloadRunner.random, 'shuffle', lambda seq: None)
        monkeypatch.setattr(DownloadRunner, 'download_pano', scripted_download_pano(verdicts, calls))
        result = DownloadRunner.download_panorama_images(str(storage), panos, **phase_kwargs)
        return result, calls

    def test_the_verdict_that_trips_the_breaker_is_not_ledgered_and_the_rest_are_not_attempted(
            self, monkeypatch, tmp_path):
        """Threshold 3 therefore costs 2 false rows, not 3: the first two are written before anything could
        know, and the third - the evidence that the run is broken - is withheld."""
        storage = tmp_path / 'storage'
        storage.mkdir()
        panos = self.mapillary_panos(6)
        verdicts = {p['pano_id']: downloaders.DownloadResult.failure for p in panos}

        result, calls = self.drive(monkeypatch, storage, panos, verdicts)

        assert calls == ['mly-0', 'mly-1', 'mly-2'], 'panos after the trip must not be attempted at all'
        assert self.ledger_rows(storage) == ['mly-0,0', 'mly-1,0'], \
            'the third verdict is what proves the run is broken, so it must not be written off'
        assert result == (0, 0, 3, 0, 3), '(success, fallback_success, fail, skipped, total)'

    def test_two_in_a_row_are_ledgered_normally(self, monkeypatch, tmp_path):
        """The discrimination for the test above: one short of the threshold is ordinary business and every
        row is written. A breaker that tripped at 2 would fail here; one that never tripped would fail there.
        """
        storage = tmp_path / 'storage'
        storage.mkdir()
        panos = self.mapillary_panos(2)
        verdicts = {p['pano_id']: downloaders.DownloadResult.failure for p in panos}

        result, calls = self.drive(monkeypatch, storage, panos, verdicts)

        assert calls == ['mly-0', 'mly-1']
        assert self.ledger_rows(storage) == ['mly-0,0', 'mly-1,0']
        assert result == (0, 0, 2, 0, 2)

    def test_a_success_between_them_resets_the_count(self, monkeypatch, tmp_path):
        """Consecutive, not cumulative. Five permanent verdicts here trip nothing until three of them are
        adjacent - a cumulative counter would have stopped at mly-3."""
        storage = tmp_path / 'storage'
        storage.mkdir()
        panos = self.mapillary_panos(7)
        verdicts = {p['pano_id']: downloaders.DownloadResult.failure for p in panos}
        verdicts['mly-2'] = downloaders.DownloadResult.success

        result, calls = self.drive(monkeypatch, storage, panos, verdicts)

        assert calls == ['mly-0', 'mly-1', 'mly-2', 'mly-3', 'mly-4', 'mly-5']
        assert self.ledger_rows(storage) == ['mly-0,0', 'mly-1,0', 'mly-2,1', 'mly-3,0', 'mly-4,0']
        assert result == (1, 0, 5, 0, 6)

    def test_a_transient_failure_does_NOT_reset_the_count(self, monkeypatch, tmp_path):
        """The bound has to be a bound per RUN, and a raise is no evidence about the source at all.

        This is the finding that made the breaker useless on the exact fault it was built for (2026-09-09
        review). Mapillary answers "does not exist OR missing permissions" with 400/100/33, which raises -
        and every retired image answers that way on EVERY run, forever, because a transient is never
        ledgered and so is a candidate again the next night. The scope-less token produces the OTHER shape,
        the omitted-field 200 that is the permanent verdict. So the real candidate set is live panos
        shuffled uniformly among retired ones, and if a raise forgave the count the breaker would reset
        constantly, write false permanent rows for most of the live panos, and might never trip.

        Under the old rule this exact input wrote FOUR false rows and never tripped. It now trips at mly-3,
        having written two.
        """
        storage = tmp_path / 'storage'
        storage.mkdir()
        panos = self.mapillary_panos(5)
        verdicts = {p['pano_id']: downloaders.DownloadResult.failure for p in panos}
        verdicts['mly-2'] = ConnectionError('connection reset')

        result, calls = self.drive(monkeypatch, storage, panos, verdicts)

        assert calls == ['mly-0', 'mly-1', 'mly-2', 'mly-3'], 'trips on the third verdict, transient ignored'
        assert self.ledger_rows(storage) == ['mly-0,0', 'mly-1,0'], 'two false rows, not four'
        assert result == (0, 0, 4, 0, 4)

    def test_a_skip_does_not_reset_the_count_either(self, monkeypatch, tmp_path):
        """A skip is os.path.isfile() returning true, so the source was never contacted - even less
        evidence than a raise. Only a real success forgives the count."""
        storage = tmp_path / 'storage'
        storage.mkdir()
        panos = self.mapillary_panos(5)
        verdicts = {p['pano_id']: downloaders.DownloadResult.failure for p in panos}
        verdicts['mly-1'] = downloaders.DownloadResult.skipped

        result, calls = self.drive(monkeypatch, storage, panos, verdicts)

        assert calls == ['mly-0', 'mly-1', 'mly-2', 'mly-3']
        assert self.ledger_rows(storage) == ['mly-0,0', 'mly-1,1', 'mly-2,0']
        assert result == (0, 0, 3, 1, 4)

    def test_a_fallback_success_forgives_the_count_like_a_plain_one(self, monkeypatch, tmp_path):
        """fallback_success is real imagery, materially less of it (#52) - the source answered
        honestly, which is the whole question the counter asks. Pins that the reset is not narrowed to
        DownloadResult.success alone, which would trip a Mapillary city mid-backfill on nothing."""
        storage = tmp_path / 'storage'
        storage.mkdir()
        panos = self.mapillary_panos(7)
        verdicts = {p['pano_id']: downloaders.DownloadResult.failure for p in panos}
        verdicts['mly-2'] = downloaders.DownloadResult.fallback_success

        result, calls = self.drive(monkeypatch, storage, panos, verdicts)

        assert calls == ['mly-0', 'mly-1', 'mly-2', 'mly-3', 'mly-4', 'mly-5']
        assert self.ledger_rows(storage) == ['mly-0,0', 'mly-1,0', 'mly-2,1', 'mly-3,0', 'mly-4,0']
        assert result == (0, 1, 5, 0, 6)

    def test_another_sources_verdicts_neither_count_nor_reset(self, monkeypatch, tmp_path):
        """The counter is keyed on source, not merely the trip.

        Without this, a single shared counter with a per-source trip passes every other test in the class -
        the all-Mapillary tests are identical, the GSV test still passes because its verdicts stay under
        GSV's own threshold, and the mixed test's GSV panos are successes placed after the trip. In production that
        mutant trips Mapillary after two ordinary GSV retired-imagery verdicts plus one Mapillary verdict,
        in exactly the shuffled mixed-source city this design is for.
        """
        storage = tmp_path / 'storage'
        storage.mkdir()
        panos = [{'pano_id': 'gsv-0', 'source': 'gsv'}, {'pano_id': 'gsv-1', 'source': 'gsv'},
                 {'pano_id': 'mly-0', 'source': 'mapillary'}]
        verdicts = {p['pano_id']: downloaders.DownloadResult.failure for p in panos}

        result, calls = self.drive(monkeypatch, storage, panos, verdicts)

        assert calls == ['gsv-0', 'gsv-1', 'mly-0'], 'nothing trips'
        assert self.ledger_rows(storage) == ['gsv-0,0', 'gsv-1,0', 'mly-0,0'], 'the Mapillary verdict lands'
        assert result == (0, 0, 3, 0, 3)

    def test_gsv_verdicts_one_short_of_its_threshold_are_all_ledgered(self, monkeypatch, tmp_path):
        """The measurement in this class's docstring, as a test: 8.4% of chicago-il's ledger is a permanent
        verdict, so three GSV verdicts in a row are routine rather than evidence, and GSV's threshold is far
        above the other sources' (#166). One short of it is ordinary business and every row is written.
        A breaker that trips source-blind fails this one; one that only COUNTS source-blind passes it, and
        is caught by test_another_sources_verdicts_neither_count_nor_reset instead."""
        limit = DownloadRunner.MAX_CONSECUTIVE_PERMANENT_FAILURES['gsv']
        assert limit > DownloadRunner.MAX_CONSECUTIVE_PERMANENT_FAILURES['mapillary'], \
            'a GSV threshold of 3 trips a healthy city every ~1,700 panos'
        storage = tmp_path / 'storage'
        storage.mkdir()
        panos = self.gsv_panos(limit - 1)
        verdicts = {p['pano_id']: downloaders.DownloadResult.failure for p in panos}

        result, calls = self.drive(monkeypatch, storage, panos, verdicts)

        assert calls == [p['pano_id'] for p in panos], 'every GSV pano is still attempted'
        assert self.ledger_rows(storage) == ['gsv-%d,0' % n for n in range(limit - 1)]
        assert result == (0, 0, limit - 1, 0, limit - 1)

    def test_the_gsv_verdict_that_reaches_the_threshold_trips_the_breaker(self, monkeypatch, tmp_path, capsys,
                                                                            caplog):
        """#166: the cbk endpoint answering black 200s across the board would otherwise write off a city's
        whole unattempted GSV backlog as permanent downloaded=0, exit 0, and send no mail. The trip is #113's,
        exactly as for Mapillary and Panoramax - the Nth verdict withheld, the rest unattempted, #113's repair
        summary - and NOT the push-back breaker's: no 'blocked' stop for scrape_queue to read, and no block
        latch, because a black 200 is Google answering, not Google refusing this host."""
        limit = DownloadRunner.MAX_CONSECUTIVE_PERMANENT_FAILURES['gsv']
        storage = tmp_path / 'storage'
        storage.mkdir()
        latch = tmp_path / 'latch'
        panos = self.gsv_panos(limit + 5)
        verdicts = {p['pano_id']: downloaders.DownloadResult.failure for p in panos}
        tripped, stop_reasons = set(), {}

        with caplog.at_level(logging.ERROR):
            result, calls = self.drive(monkeypatch, storage, panos, verdicts, tripped_sources=tripped,
                                       stop_reasons=stop_reasons, block_latch_path=str(latch),
                                       pace_state_path=str(tmp_path / 'pace.json'))

        assert calls == ['gsv-%d' % n for n in range(limit)], 'panos after the trip must not be attempted'
        assert self.ledger_rows(storage) == ['gsv-%d,0' % n for n in range(limit - 1)], \
            'the verdict that proves the run is broken must not be written off'
        assert result == (0, 0, limit, 0, limit)
        assert tripped == {'gsv'}, 'main() turns this into exit 1'
        assert stop_reasons.get('image_stop') is None, "not 'blocked': the queue must not read it as push-back"
        assert not latch.exists(), 'a permanent-verdict trip is not Google refusing this host'
        stdout = capsys.readouterr().out
        logged = '\n'.join(record.getMessage() for record in caplog.records)
        for channel in (stdout, logged):
            assert '%d consecutive permanent failures from source gsv' % limit in channel
            assert 'breaker tripped for gsv; 5 pano(s) were left unattempted' in channel
            assert 'false downloaded=0 rows in pano_id_log.csv' in channel
            assert 'pushed back' not in channel
        # The advice is GSV's, not #113's credentials line: cbk tiles carry no credentials (#215 review).
        assert 'cbk endpoint is answering black tiles' in stdout and 'docs/ops.md' in stdout
        assert 'credentials' not in stdout

    def test_a_summary_for_gsv_and_mapillary_carries_both_checks(self, monkeypatch, tmp_path, capsys):
        """Both #113 trips in one mixed city: one summary line, GSV's cbk check AND Mapillary's credentials
        check - neither source's advice may swallow the other's."""
        limit = DownloadRunner.MAX_CONSECUTIVE_PERMANENT_FAILURES['gsv']
        storage = tmp_path / 'storage'
        storage.mkdir()
        panos = self.mapillary_panos(3) + self.gsv_panos(limit)
        verdicts = {p['pano_id']: downloaders.DownloadResult.failure for p in panos}

        self.drive(monkeypatch, storage, panos, verdicts, block_latch_path=str(tmp_path / 'latch'),
                   pace_state_path=str(tmp_path / 'pace.json'))

        stdout = capsys.readouterr().out
        assert 'breaker tripped for gsv, mapillary' in stdout
        assert 'cbk endpoint is answering black tiles' in stdout
        assert "check mapillary's credentials" in stdout

    def test_gsv_raises_and_skips_neither_count_nor_reset_the_gsv_streak(self, monkeypatch, tmp_path):
        """The outcomes GSV actually produces between verdicts on a real night: a push-back raise (one, under
        the push-back limit), a frame disagreement, and a skip. None is a verdict and none is a success, so
        the streak runs straight through them and the trip lands on the 50th VERDICT. A reset on any of them
        lets a cbk outage interleaved with the nightly raisers (#208's photospheres) never trip."""
        limit = DownloadRunner.MAX_CONSECUTIVE_PERMANENT_FAILURES['gsv']
        storage = tmp_path / 'storage'
        storage.mkdir()
        failure = downloaders.DownloadResult.failure
        head = ['gsv-%d' % n for n in range(limit - 2)]
        between = ['gsv-pushback', 'gsv-frame', 'gsv-skip']
        tail = ['gsv-%d' % n for n in range(limit - 2, limit + 1)]     # the 49th, 50th, and one never reached
        order = head + between + tail
        verdicts = {i: failure for i in order}
        verdicts['gsv-pushback'] = downloaders.gsv.TilePushbackError(429, 0, 0)
        verdicts['gsv-frame'] = downloaders.gsv.FrameDisagreementError('frame disagreement')
        verdicts['gsv-skip'] = downloaders.DownloadResult.skipped
        tripped = set()

        result, calls = self.drive(monkeypatch, storage, [{'pano_id': i, 'source': 'gsv'} for i in order],
                                   verdicts, tripped_sources=tripped, block_latch_path=str(tmp_path / 'latch'),
                                   pace_state_path=str(tmp_path / 'pace.json'))

        assert calls == order[:-1], 'trips on the 50th verdict; the pano after it is never attempted'
        assert tripped == {'gsv'}, 'tripped by #113, not by the single push-back'
        assert self.ledger_rows(storage) == ['%s,0' % i for i in head] + ['gsv-skip,1', '%s,0' % tail[0]]

    def test_another_sources_outcomes_neither_count_toward_nor_reset_the_gsv_streak(self, monkeypatch,
                                                                                      tmp_path):
        """GSV direction of the source keying, in a shuffled mixed city: a Mapillary success must not clear
        the GSV streak, and a Mapillary verdict must not add to it. After 48 GSV verdicts and one of each
        from Mapillary, the next GSV verdict is the 49th (ledgered) and the one after it the 50th (trips)."""
        limit = DownloadRunner.MAX_CONSECUTIVE_PERMANENT_FAILURES['gsv']
        storage = tmp_path / 'storage'
        storage.mkdir()
        failure = downloaders.DownloadResult.failure
        head = ['gsv-%d' % n for n in range(limit - 2)]
        order = head + ['mly-ok', 'mly-0'] + ['gsv-%d' % n for n in range(limit - 2, limit + 1)]
        panos = [{'pano_id': i, 'source': 'mapillary' if i.startswith('mly') else 'gsv'} for i in order]
        verdicts = {i: failure for i in order}
        verdicts['mly-ok'] = downloaders.DownloadResult.success
        tripped = set()

        result, calls = self.drive(monkeypatch, storage, panos, verdicts, tripped_sources=tripped,
                                   block_latch_path=str(tmp_path / 'latch'),
                                   pace_state_path=str(tmp_path / 'pace.json'))

        assert calls == order[:-1], 'the 49th GSV verdict is not a trip; the 50th is, and nothing follows it'
        assert tripped == {'gsv'}
        assert self.ledger_rows(storage) == (['%s,0' % i for i in head] + ['mly-ok,1', 'mly-0,0']
                                             + ['gsv-%d,0' % (limit - 2)])

    def test_the_breaker_stops_one_source_and_not_the_run(self, monkeypatch, tmp_path):
        """A city can carry two sources, and a Mapillary scope failure says nothing about Google. The GSV
        panos after the trip are still downloaded and ledgered; only the Mapillary tail is dropped."""
        storage = tmp_path / 'storage'
        storage.mkdir()
        panos = self.mapillary_panos(4) + [{'pano_id': 'gsv-%d' % n, 'source': 'gsv'} for n in range(2)]
        verdicts = {p['pano_id']: downloaders.DownloadResult.failure for p in panos}
        for n in range(2):
            verdicts['gsv-%d' % n] = downloaders.DownloadResult.success

        result, calls = self.drive(monkeypatch, storage, panos, verdicts)

        assert calls == ['mly-0', 'mly-1', 'mly-2', 'gsv-0', 'gsv-1'], 'mly-3 is dropped, the GSV tail is not'
        assert self.ledger_rows(storage) == ['mly-0,0', 'mly-1,0', 'gsv-0,1', 'gsv-1,1']
        assert result == (2, 0, 3, 0, 5)

    def test_panoramax_carries_its_own_entry(self, monkeypatch, tmp_path):
        """#110's source declares a threshold rather than inheriting one, and dropping it from the table is
        the mutant this catches - `{'mapillary': 3}` alone leaves Panoramax unlimited and every test above
        still passes, because none of them attempts a Panoramax pano.

        It is wanted here more than on Mapillary. Two of Panoramax's three permanent verdicts are wholesale
        failures wearing a per-pano face: 323 of the 1,000 pictures in the Bayonne bbox affirm a 92-degree
        field of view, and the only thing keeping them out of the corpus is that the app filters its own
        search to 360 - a property of the layer above that this scraper cannot check. A missing `hd` asset
        is the same shape one federated instance wide.
        """
        storage = tmp_path / 'storage'
        storage.mkdir()
        panos = [{'pano_id': 'pnx-%d' % n, 'source': 'panoramax'} for n in range(6)]
        verdicts = {p['pano_id']: downloaders.DownloadResult.failure for p in panos}

        result, calls = self.drive(monkeypatch, storage, panos, verdicts)

        assert calls == ['pnx-0', 'pnx-1', 'pnx-2'], 'panos after the trip must not be attempted at all'
        assert self.ledger_rows(storage) == ['pnx-0,0', 'pnx-1,0'], 'two false rows, not six'
        assert result == (0, 0, 3, 0, 3)

    def test_panoramax_and_mapillary_count_separately(self, monkeypatch, tmp_path):
        """Two breakered sources in one table is a new state the Mapillary-only tests could not reach: a
        single counter shared BETWEEN the two entries trips on three verdicts split across them, and every
        other test in this class still passes. Bayonne is single-source today, so this is the guard for the
        mixed city that keying on source is for.
        """
        storage = tmp_path / 'storage'
        storage.mkdir()
        panos = [{'pano_id': 'pnx-0', 'source': 'panoramax'}, {'pano_id': 'mly-0', 'source': 'mapillary'},
                 {'pano_id': 'pnx-1', 'source': 'panoramax'}, {'pano_id': 'mly-1', 'source': 'mapillary'}]
        verdicts = {p['pano_id']: downloaders.DownloadResult.failure for p in panos}

        result, calls = self.drive(monkeypatch, storage, panos, verdicts)

        assert calls == ['pnx-0', 'mly-0', 'pnx-1', 'mly-1'], 'two apiece is under both thresholds'
        assert self.ledger_rows(storage) == ['pnx-0,0', 'mly-0,0', 'pnx-1,0', 'mly-1,0']
        assert result == (0, 0, 4, 0, 4)

    def test_the_stop_reaches_both_stdout_and_the_log(self, monkeypatch, tmp_path, capsys, caplog):
        """The two-channels rule: stdout is what cron mails, so someone hears about it tonight; scrape.log is
        what is still there next week when the ledger is being repaired."""
        storage = tmp_path / 'storage'
        storage.mkdir()
        panos = self.mapillary_panos(4)
        verdicts = {p['pano_id']: downloaders.DownloadResult.failure for p in panos}

        with caplog.at_level(logging.ERROR):
            self.drive(monkeypatch, storage, panos, verdicts)

        stdout = capsys.readouterr().out
        assert 'WARNING' in stdout and 'mapillary' in stdout and '3 consecutive' in stdout
        logged = '\n'.join(record.getMessage() for record in caplog.records)
        assert 'mapillary' in logged and '3 consecutive' in logged

        # The end-of-phase summary is the OTHER message, and until the 2026-09-09 review every assertion
        # above was satisfied by the per-trip one alone - so deleting the summary block, or dropping its
        # logging call, went unnoticed. It carries the two things a repair actually needs.
        for channel in (stdout, logged):
            assert 'left unattempted' in channel
            assert 'false downloaded=0 rows in pano_id_log.csv' in channel

    def test_the_summary_counts_the_panos_the_breaker_actually_dropped(self, monkeypatch, tmp_path, capsys):
        """Without this, deleting `unattempted[source] += 1` leaves the operator line reading a constant
        "0 pano(s) were left unattempted" - which is the number they would use to decide whether the next
        run has anything to pick up."""
        storage = tmp_path / 'storage'
        storage.mkdir()
        panos = self.mapillary_panos(10)
        verdicts = {p['pano_id']: downloaders.DownloadResult.failure for p in panos}

        self.drive(monkeypatch, storage, panos, verdicts)

        # Trips on mly-2; mly-3..mly-9 are never attempted.
        assert '7 pano(s) were left unattempted' in capsys.readouterr().out

    def test_a_tripped_run_exits_nonzero(self, monkeypatch, tmp_path):
        """log.csv's fields are counts of work, not alarms, so the alarm is the exit code: scrape_queue.py
        books a nonzero city as `failed` and exits nonzero itself, which is what cron mails on."""
        assert self.run_main(monkeypatch, tmp_path, downloaders.DownloadResult.failure) == 1

    def test_a_tripped_run_exits_nonzero_as_a_PROCESS(self, tmp_path):
        """The whole alarm rests on the process exit status, and main()'s return value is not it.

        `sys.exit(main())` sits under the `if __name__ == '__main__'` guard, which .coveragerc excludes, and
        no other test drives a trip through a real interpreter - so mutating it to a bare `main()` left the
        suite green and coverage at gate while producing exit 0. scrape_queue then books the city `ok` and
        cron never mails: the breaker fires, says so on stdout nobody reads, and raises no alarm at all.
        Found by the 2026-09-09 review.
        """
        driver = tmp_path / 'fake_network_driver.py'
        driver.write_text(FAKE_NETWORK_DRIVER)
        csv_path = tmp_path / 'panos.csv'
        csv_path.write_text(CSV_HEADER + ''.join(
            'mly-%d,4096,2048,47.6,-122.3,180.0,0.0,mapillary,True\n' % n for n in range(4)))
        storage = tmp_path / 'storage'
        env = dict(os.environ, FAKE_DOWNLOAD_LOG=str(tmp_path / 'downloads.txt'),
                   FAKE_VERDICT='failure', MAPILLARY_ACCESS_TOKEN='test-token')
        result = subprocess.run(
            [sys.executable, str(driver), 'sidewalk-test.invalid', str(storage), '-c', str(csv_path),
             '--max-depth-requests', '0'],
            cwd=str(tmp_path), capture_output=True, text=True, timeout=120, env=env)

        assert result.returncode == 1, result.stdout[-2000:] + result.stderr[-2000:]
        assert 'breaker tripped for mapillary' in result.stdout

    def test_an_ordinary_run_still_exits_zero(self, monkeypatch, tmp_path):
        """The discrimination for the test above - an unconditional `return 1` would otherwise pass it."""
        assert self.run_main(monkeypatch, tmp_path, downloaders.DownloadResult.success) == 0

    def test_a_gsv_trip_exits_nonzero_through_main(self, monkeypatch, tmp_path, capsys):
        """#166 rides the same alarm as #113: `tripped` -> main() returns 1 -> scrape_queue books the city
        `failed` -> the queue exits nonzero -> cron_notify --only-on-failure mails. No `main` edit, no run
        condition: the exit code is the channel, as it is for Mapillary and Panoramax. GSV threshold-many
        verdicts in a row exit 1; one fewer exits 0, so an unconditional `return 1` fails here too."""
        limit = DownloadRunner.MAX_CONSECUTIVE_PERMANENT_FAILURES['gsv']
        failure = downloaders.DownloadResult.failure
        assert self.run_main(monkeypatch, tmp_path / 'short', failure, count=limit - 1, source='gsv') == 0
        assert self.run_main(monkeypatch, tmp_path / 'trip', failure, count=limit, source='gsv') == 1
        assert 'breaker tripped for gsv' in capsys.readouterr().out

    @staticmethod
    def run_main(monkeypatch, tmp_path, verdict, count=4, source='mapillary'):
        """Drive the whole of main() over `count` panos from `source` that all answer with `verdict`."""
        tmp_path.mkdir(parents=True, exist_ok=True)
        ids = ['%s-%d' % (source[:3], n) for n in range(count)]
        csv_path = tmp_path / 'panos.csv'
        csv_path.write_text(CSV_HEADER + ''.join(
            '%s,4096,2048,47.6,-122.3,180.0,0.0,%s,True\n' % (i, source) for i in ids))
        monkeypatch.setenv(downloaders.mapillary.TOKEN_ENV_VAR, 'test-token')
        monkeypatch.setattr(DownloadRunner.random, 'shuffle', lambda seq: None)
        monkeypatch.setattr(DownloadRunner, 'download_pano',
                            scripted_download_pano({i: verdict for i in ids}))
        monkeypatch.chdir(tmp_path)
        return DownloadRunner.main(['sidewalk-test.invalid', str(tmp_path / 'storage'),
                                    '-c', str(csv_path), '--skip-depth'])


class _PushbackHarness:
    """Shared paths and drive() for the two #162 classes below; not collected (no Test prefix)."""

    @pytest.fixture(autouse=True)
    def _paths(self, tmp_path):
        from downloaders import gsv
        self.gsv = gsv
        self.P = gsv.TilePushbackError(429, 0, 0)
        self.latch = tmp_path / 'latch'
        self.pace = tmp_path / 'pace'
        self.storage = tmp_path / 'storage'
        self.storage.mkdir()

    @staticmethod
    def gsv_panos(count):
        return [{'pano_id': 'gsv-%d' % n, 'source': 'gsv'} for n in range(count)]

    def drive(self, monkeypatch, panos, verdicts):
        """Run the image phase over `panos` in list order; return (result, calls, tripped, stop_reasons)."""
        calls, tripped, stop_reasons = [], set(), {'image_stop': None, 'depth_stop': None}
        monkeypatch.setattr(DownloadRunner.random, 'shuffle', lambda seq: None)
        monkeypatch.setattr(DownloadRunner, 'download_pano', scripted_download_pano(verdicts, calls))
        result = DownloadRunner.download_panorama_images(
            str(self.storage), panos, tripped_sources=tripped, stop_reasons=stop_reasons,
            block_latch_path=str(self.latch), pace_state_path=str(self.pace))
        return result, calls, tripped, stop_reasons

    def ledger(self):
        return ledger_verdict_rows(self.storage, sort=False)


class TestAPushbackTripAndImagesNoSuccess(_PushbackHarness):
    """Cross-PR note 4 (#174 final review), now that #172 is on master. A push-back is counted as RAISED for
    images-no-success - it is Google refusing this host, not an answer about any pano. The BUDGET arm never
    fires on a trip: a trip records `blocked`, and that arm reads only `max-runtime`. The COUNT arm can: a
    transient does not reset the push-back count, so enough network raises between refusals reach the
    minimum before the trip, and then both are reported. That is kept on purpose - those raises were real,
    and the city is booked failed through tripped_sources either way (verifier, 674bde9)."""

    def slow(self, monkeypatch, verdicts, minutes_per_attempt):
        """drive()'s download_pano, but each attempt costs `minutes_per_attempt` on a fake monotonic clock, so
        the budget arm's duration gate is met and only the stop keying can hold the condition back."""
        clock = [1000.0]
        monkeypatch.setattr(DownloadRunner.time, 'monotonic', lambda: clock[0])
        answer = scripted_download_pano(verdicts)

        def fake(storage_path, pano_info):
            clock[0] += minutes_per_attempt * 60.0
            return answer(storage_path, pano_info)
        return fake

    def test_a_real_trip_does_not_fire_the_budget_arm(self, monkeypatch):
        panos = self.gsv_panos(5)
        verdicts = {p['pano_id']: self.P for p in panos}
        fake = self.slow(monkeypatch, verdicts, 5.0)
        monkeypatch.setattr(DownloadRunner.random, 'shuffle', lambda seq: None)
        monkeypatch.setattr(DownloadRunner, 'download_pano', fake)
        tripped, stop_reasons = set(), {'image_stop': None, 'depth_stop': None}

        DownloadRunner.download_panorama_images(
            str(self.storage), panos, tripped_sources=tripped, stop_reasons=stop_reasons,
            block_latch_path=str(self.latch), pace_state_path=str(self.pace))

        assert stop_reasons['image_stop'] == DownloadRunner.STOP_BLOCKED, 'the case under test: a real trip'
        assert tripped == {'gsv'}
        assert stop_reasons.get('conditions', []) == []

    def test_a_trip_after_enough_raises_also_reports_it_through_the_count_arm(self, monkeypatch):
        """The verifier's sequence at the shipped constants: refusal, refusal, 8 network errors, refusal. The
        third refusal trips GSV; the eleven raises with nothing answered are the count arm's condition too."""
        panos = self.gsv_panos(11)
        order = [self.P, self.P] + [RuntimeError('network')] * 8 + [self.P]
        verdicts = {p['pano_id']: v for p, v in zip(panos, order)}

        _, calls, tripped, stop_reasons = self.drive(monkeypatch, panos, verdicts)

        assert len(calls) == 11 and tripped == {'gsv'} and stop_reasons['image_stop'] == 'blocked'
        assert stop_reasons['conditions'] == [{'code': DownloadRunner.CONDITION_IMAGES_NO_SUCCESS,
                                               'detail': '11 attempts raised, 0 answered, 0 s per raise'}]

    def test_pushbacks_below_a_trip_count_as_raises(self, monkeypatch):
        """Pins the decision: two refusals (no trip) beside eight network raises, nothing answered, are ten
        raises at the real minimum. Counted as answers they would hide the outage."""
        monkeypatch.setattr(DownloadRunner, 'IMAGE_NO_SUCCESS_MIN_RAISED', 10)
        panos = self.gsv_panos(10)
        verdicts = {p['pano_id']: (self.P if n < 2 else RuntimeError('network')) for n, p in enumerate(panos)}

        _, _, tripped, stop_reasons = self.drive(monkeypatch, panos, verdicts)

        assert tripped == set() and stop_reasons['image_stop'] is None, 'the case under test: no trip'
        assert [c['code'] for c in stop_reasons['conditions']] == [DownloadRunner.CONDITION_IMAGES_NO_SUCCESS]


class TestGoogleRefusingGsvImagesStopsThePhase(_PushbackHarness):
    """#162: the image phase's push-back breaker - a DIFFERENT breaker from #113's, on purpose.

    #113 counts permanent verdicts and must stay off GSV, where 8.4% of a mature ledger is a retired pano.
    This one counts only Google's own refusal (gsv.pushback_reason: a tile 429/403, an interstitial, or a
    zoom-probe RetryError carrying 429/403), resets only on a GSV success, and costs no ledger rows at all -
    a push-back is never a verdict, so there is nothing to withhold. On a trip it stops GSV for the run,
    books the city failed (tripped_sources), reports 'blocked' to the queue, and writes the block latch and
    forfeits the depth pace, because tiles and photometa leave the same IP.
    """

    def test_three_refused_panos_in_a_row_stop_gsv_and_latch_the_host(self, monkeypatch):
        gsv = self.gsv
        # A pace file holding EARNED standing, so the forfeit is observable: the conftest zeroes the opening
        # interval, which would make a forfeited file and an untouched one read the same.
        monkeypatch.setattr(gsv, 'depth_start_interval', 1.0)
        monkeypatch.setattr(gsv, 'depth_min_request_interval', 0.25)
        gsv._write_pace_state(str(self.pace), 0.25, 50)
        panos = self.gsv_panos(5)
        verdicts = {p['pano_id']: self.P for p in panos}
        verdicts['gsv-4'] = downloaders.DownloadResult.success

        result, calls, tripped, stop_reasons = self.drive(monkeypatch, panos, verdicts)

        assert calls == ['gsv-0', 'gsv-1', 'gsv-2'], 'panos after the trip must not be attempted at all'
        assert self.ledger() == [], 'a push-back is never a verdict, so nothing is ledgered - and nothing withheld'
        assert result == (0, 0, 3, 0, 3)
        assert tripped == {'gsv'}, 'tripped_sources is what makes main() exit 1'
        assert stop_reasons['image_stop'] == 'blocked'
        age = gsv._block_latch_age_hours(str(self.latch))
        assert age is not None and age < 0.01, 'the latch must be written, and fresh'
        with open(self.pace) as f:
            pace = json.load(f)
        assert (pace['interval'], pace['clean_streak']) == (1.0, 0), 'the earned pace must be forfeited'

    def test_two_are_not_a_trip(self, monkeypatch):
        panos = self.gsv_panos(2)
        result, calls, tripped, stop_reasons = self.drive(monkeypatch, panos, {p['pano_id']: self.P for p in panos})

        assert calls == ['gsv-0', 'gsv-1']
        assert tripped == set()
        assert stop_reasons['image_stop'] is None
        assert not self.latch.exists() and not self.pace.exists()

    def test_a_transient_failure_neither_counts_nor_resets(self, monkeypatch):
        panos = self.gsv_panos(5)
        verdicts = {p['pano_id']: self.P for p in panos}
        verdicts['gsv-1'] = ConnectionError('connection reset')

        result, calls, tripped, _ = self.drive(monkeypatch, panos, verdicts)

        assert calls == ['gsv-0', 'gsv-1', 'gsv-2', 'gsv-3'], 'trips on the third push-back'
        assert tripped == {'gsv'}

    def test_only_a_success_resets_the_count(self, monkeypatch):
        panos = self.gsv_panos(7)
        verdicts = {p['pano_id']: self.P for p in panos}
        verdicts['gsv-2'] = downloaders.DownloadResult.success

        result, calls, tripped, _ = self.drive(monkeypatch, panos, verdicts)

        assert calls == ['gsv-%d' % n for n in range(6)], 'the success resets, so the trip is at gsv-5'
        assert self.ledger() == ['gsv-2,1']
        assert tripped == {'gsv'}

    def test_a_fallback_success_resets_too(self, monkeypatch):
        panos = self.gsv_panos(5)
        verdicts = {p['pano_id']: self.P for p in panos}
        verdicts['gsv-2'] = downloaders.DownloadResult.fallback_success

        _, calls, tripped, _ = self.drive(monkeypatch, panos, verdicts)

        assert calls == ['gsv-%d' % n for n in range(5)]
        assert tripped == set()

    def test_a_permanent_verdict_neither_counts_nor_resets(self, monkeypatch):
        """DownloadResult.failure comes from the zoom probe's black tiles, which proves nothing about being
        answered honestly - but it is still an ordinary verdict and still ledgered."""
        panos = self.gsv_panos(5)
        verdicts = {p['pano_id']: self.P for p in panos}
        verdicts['gsv-1'] = downloaders.DownloadResult.failure

        _, calls, tripped, _ = self.drive(monkeypatch, panos, verdicts)

        assert calls == ['gsv-0', 'gsv-1', 'gsv-2', 'gsv-3']
        assert self.ledger() == ['gsv-1,0']
        assert tripped == {'gsv'}

    def test_a_skip_neither_counts_nor_resets(self, monkeypatch):
        panos = self.gsv_panos(5)
        verdicts = {p['pano_id']: self.P for p in panos}
        verdicts['gsv-1'] = downloaders.DownloadResult.skipped

        _, calls, tripped, _ = self.drive(monkeypatch, panos, verdicts)

        assert calls == ['gsv-0', 'gsv-1', 'gsv-2', 'gsv-3']
        assert tripped == {'gsv'}

    def test_it_is_keyed_on_gsv_and_stops_only_gsv(self, monkeypatch):
        panos = [{'pano_id': 'gsv-0', 'source': 'gsv'}, {'pano_id': 'mly-0', 'source': 'mapillary'},
                 {'pano_id': 'gsv-1', 'source': 'gsv'}, {'pano_id': 'gsv-2', 'source': 'gsv'},
                 {'pano_id': 'mly-1', 'source': 'mapillary'}, {'pano_id': 'gsv-3', 'source': 'gsv'}]
        verdicts = {'gsv-0': self.P, 'mly-0': downloaders.DownloadResult.success, 'gsv-1': self.P,
                    'gsv-2': self.P, 'mly-1': downloaders.DownloadResult.success,
                    'gsv-3': downloaders.DownloadResult.success}

        _, calls, tripped, _ = self.drive(monkeypatch, panos, verdicts)

        assert calls == ['gsv-0', 'mly-0', 'gsv-1', 'gsv-2', 'mly-1'], \
            'a Mapillary success does not reset GSV, and Mapillary keeps downloading after the trip'
        assert self.ledger() == ['mly-0,1', 'mly-1,1']
        assert tripped == {'gsv'}

    def test_another_sources_push_back_shaped_errors_are_not_googles(self, monkeypatch, caplog):
        """A Mapillary 429 is Mapillary's business: it is never logged as Google's refusal and never latches.
        Since #239 it trips Mapillary's own stop (TestMapillaryRefusingStopsMapillary) - not GSV's, and with
        image_stop left alone."""
        panos = [{'pano_id': 'mly-%d' % n, 'source': 'mapillary'} for n in range(5)]
        verdicts = {p['pano_id']: probe_retry_error(429) for p in panos}

        with caplog.at_level(logging.ERROR):
            _, calls, tripped, stop_reasons = self.drive(monkeypatch, panos, verdicts)

        assert len(calls) == DownloadRunner.MAPILLARY_MAX_CONSECUTIVE_PUSHBACK and tripped == {'mapillary'}
        assert stop_reasons['image_stop'] is None
        assert not self.latch.exists()
        logged = [r.getMessage() for r in caplog.records]
        assert len([m for m in logged if 'due to error' in m]) == DownloadRunner.MAPILLARY_MAX_CONSECUTIVE_PUSHBACK
        assert not any('refused by Google' in m or 'Google pushed back' in m for m in logged)

    def test_a_probe_shaped_refusal_counts_and_names_itself(self, monkeypatch, caplog):
        panos = self.gsv_panos(4)
        verdicts = {p['pano_id']: probe_retry_error(429) for p in panos}

        with caplog.at_level(logging.ERROR):
            _, calls, tripped, _ = self.drive(monkeypatch, panos, verdicts)

        assert calls == ['gsv-0', 'gsv-1', 'gsv-2'] and tripped == {'gsv'}
        per_pano = [r.getMessage() for r in caplog.records if 'refused by Google' in r.getMessage()]
        assert len(per_pano) == 3
        assert all('(HTTP 429)' in line for line in per_pano)

    def test_a_probe_5xx_storm_is_weather_not_a_refusal(self, monkeypatch):
        """The Fable amendment to D2, end to end: urllib3 exhausting its policy on 503s is Google being
        ill. Latching would stand the whole fleet's depth down for six hours over an outage."""
        panos = self.gsv_panos(5)
        _, calls, tripped, _ = self.drive(monkeypatch, panos, {p['pano_id']: probe_retry_error(503) for p in panos})

        assert len(calls) == 5 and tripped == set()
        assert not self.latch.exists()

    def test_both_channels_carry_it_and_neither_carries_113s_advice(self, monkeypatch, capsys, caplog):
        panos = self.gsv_panos(6)

        with caplog.at_level(logging.DEBUG):
            self.drive(monkeypatch, panos, {p['pano_id']: self.P for p in panos})

        logged = [r.getMessage() for r in caplog.records]
        assert len([m for m in logged if 'refused by Google: ' in m and '(HTTP 429)' in m]) == 3
        assert len([m for m in logged if 'consecutive GSV panos' in m]) == 1
        assert len([m for m in logged if 'Google pushed back on GSV imagery' in m]) == 1
        assert any('3 pano(s) were left unattempted' in m for m in logged)
        stdout = capsys.readouterr().out
        assert 'WARNING' in stdout and str(self.latch) in stdout
        assert '3 pano(s) were left unattempted' in stdout
        # The per-trip line itself, which docs/ops.md quotes: the end-of-phase summary shares every token
        # above, so without this a deleted trip print went unnoticed (#172 tests review, mutant D14).
        assert 'WARNING - Google refused 3 GSV panos in a row (HTTP 429)' in stdout
        for channel in (stdout, '\n'.join(logged)):
            assert 'false downloaded=0 rows' not in channel, 'a push-back trip writes no rows to repair'

    def test_two_breakers_in_one_run_each_count_only_their_own_unattempted(self, monkeypatch, capsys):
        """A mixed-source city whose Mapillary token dies the night Google pushes back: #113 trips on
        Mapillary and the push-back breaker on GSV. Each summary must count only its own source's unattempted
        panos - #113's tells the operator how many to repair, and must not inflate it with GSV's."""
        mly = downloaders.DownloadResult.failure
        order = (['mly-0', 'mly-1', 'mly-2', 'gsv-0', 'gsv-1', 'gsv-2']
                 + ['mly-3', 'gsv-3', 'mly-4', 'gsv-4', 'gsv-5', 'gsv-6'])
        panos = [{'pano_id': i, 'source': 'mapillary' if i.startswith('mly') else 'gsv'} for i in order]
        verdicts = {i: (mly if i.startswith('mly') else self.P) for i in order}

        _, calls, tripped, _ = self.drive(monkeypatch, panos, verdicts)

        assert calls == order[:6]
        assert tripped == {'mapillary', 'gsv'}
        stdout = capsys.readouterr().out
        assert 'breaker tripped for mapillary; 2 pano(s) were left unattempted' in stdout
        assert 'Google pushed back on GSV imagery (HTTP 429); 4 pano(s) were left unattempted' in stdout

    def test_a_budget_stop_after_the_trip_does_not_overwrite_blocked(self, monkeypatch):
        """#172 review (ops 6): after a GSV trip, a Mapillary pano later in the same list can reach the
        budget check. 'blocked' is the stop that happened first and the one scrape_queue must read."""
        clock = {'t': 0.0}
        monkeypatch.setattr(DownloadRunner.time, 'monotonic', lambda: clock['t'])
        monkeypatch.setattr(DownloadRunner.random, 'shuffle', lambda seq: None)
        panos = self.gsv_panos(3) + [{'pano_id': 'mly-0', 'source': 'mapillary'}]
        verdicts = {p['pano_id']: self.P for p in panos[:3]}
        verdicts['mly-0'] = downloaders.DownloadResult.success
        scripted = scripted_download_pano(verdicts)

        def download_pano(storage_path, pano_info):
            if pano_info['pano_id'] == 'gsv-2':
                clock['t'] = 3600.0     # the budget runs out while the tripping pano is in flight
            return scripted(storage_path, pano_info)

        monkeypatch.setattr(DownloadRunner, 'download_pano', download_pano)
        tripped, stop_reasons = set(), {'image_stop': None, 'depth_stop': None}

        DownloadRunner.download_panorama_images(
            str(self.storage), panos, run_start_monotonic=0.0, max_runtime_minutes=1,
            tripped_sources=tripped, stop_reasons=stop_reasons,
            block_latch_path=str(self.latch), pace_state_path=str(self.pace))

        assert tripped == {'gsv'}
        assert stop_reasons['image_stop'] == 'blocked'

    def test_an_unwritable_latch_is_said_on_both_channels_not_claimed_written(self, monkeypatch, capsys,
                                                                               caplog):
        """#172 tests review 7. record_google_refusal never raises, by design - but the loop then announced
        'block latch ... written' and 'the depth phase stands down', neither of which was true: the same run's
        depth phase and every later city go ahead. The trip itself is unaffected."""
        latch = self.storage / 'no-such-dir' / 'latch'
        panos = self.gsv_panos(4)
        calls, tripped, stop_reasons = [], set(), {'image_stop': None, 'depth_stop': None}
        monkeypatch.setattr(DownloadRunner.random, 'shuffle', lambda seq: None)
        monkeypatch.setattr(DownloadRunner, 'download_pano',
                            scripted_download_pano({p['pano_id']: self.P for p in panos}, calls))

        with caplog.at_level(logging.INFO):
            DownloadRunner.download_panorama_images(
                str(self.storage), panos, tripped_sources=tripped, stop_reasons=stop_reasons,
                block_latch_path=str(latch), pace_state_path=str(self.pace))

        assert calls == ['gsv-0', 'gsv-1', 'gsv-2'] and tripped == {'gsv'}
        assert stop_reasons['image_stop'] == 'blocked'
        assert not latch.exists()
        stdout = capsys.readouterr().out
        logged = '\n'.join(r.getMessage() for r in caplog.records if r.name != 'asyncio')
        for channel in (stdout, logged):
            assert 'written' not in channel.replace('could not be written', ''), channel
            assert 'stands down' not in channel, 'nothing will stand down on a latch that is not there'
            assert 'could not be written' in channel

    def test_the_real_fan_out_spends_at_most_one_slot_of_requests_per_refused_pano(self, monkeypatch, caplog):
        """The whole issue in one number, through the REAL gsv.fetch_pano_image under a 429 on every tile:
        master spent 5,120 requests per pano and never stopped; this spends 8 per pano and stops at three."""
        from test_gsv_stitcher import _StatusSession
        gsv = self.gsv
        session = _StatusSession(429, await_first=True)

        class FakeClientSession:
            def __init__(self, raise_for_status=None, connector=None):
                pass

            async def __aenter__(self):
                return session

            async def __aexit__(self, *args):
                return False

        monkeypatch.setattr(gsv_tiles.aiohttp, 'TCPConnector', lambda limit=None: None)
        monkeypatch.setattr(gsv_tiles.aiohttp, 'ClientSession', FakeClientSession)
        monkeypatch.setattr(gsv_tiles, 'CONCURRENCY', 8)
        monkeypatch.setattr(DownloadRunner.random, 'shuffle', lambda seq: None)
        calls = []

        def download_pano(storage_path, pano_info):
            calls.append(pano_info['pano_id'])
            gsv.fetch_pano_image(pano_info['pano_id'], 16384, 8192, 5)
            return downloaders.DownloadResult.success

        monkeypatch.setattr(DownloadRunner, 'download_pano', download_pano)
        tripped = set()
        with caplog.at_level(logging.DEBUG, logger='backoff'):
            DownloadRunner.download_panorama_images(
                str(self.storage), self.gsv_panos(5), tripped_sources=tripped,
                block_latch_path=str(self.latch), pace_state_path=str(self.pace))

        assert calls == ['gsv-0', 'gsv-1', 'gsv-2']
        assert session.requests == 24
        assert tripped == {'gsv'}
        assert [r for r in caplog.records if r.name == 'backoff'] == []

    def test_the_blocked_stop_string_is_the_depth_phases(self):
        """scrape_queue reads 'blocked' as "do not re-run"; one spelling across both phases."""
        assert DownloadRunner.STOP_BLOCKED == self.gsv.DEPTH_STOP_BLOCKED


class TestARaisesDurationIsOnItsScrapeLogLine(_PushbackHarness):
    """#178 step 1: each raised attempt's ERROR line ends `(after S s)`, on the same monotonic clock as the
    budget arm's raise_seconds, because scrape.log is the one durable per-raise record (the `--- N seconds
    ---` line is a print). Only raises carry it: a frame disagreement is an answer and a skip logs nothing."""

    AFTER = re.compile(r' \(after (\d+\.\d) s\)$')

    def drive_on_a_clock(self, monkeypatch, panos, verdicts, seconds_per_attempt):
        """drive() with time.monotonic advanced by `seconds_per_attempt[pano_id]` inside each attempt."""
        clock = [1000.0]
        monkeypatch.setattr(DownloadRunner.time, 'monotonic', lambda: clock[0])
        scripted = scripted_download_pano(verdicts)

        def timed(storage_path, pano_info):
            clock[0] += seconds_per_attempt.get(pano_info['pano_id'], 0.0)
            return scripted(storage_path, pano_info)
        calls, tripped, stop_reasons = [], set(), {'image_stop': None, 'depth_stop': None}
        monkeypatch.setattr(DownloadRunner.random, 'shuffle', lambda seq: None)
        monkeypatch.setattr(DownloadRunner, 'download_pano', timed)
        DownloadRunner.download_panorama_images(
            str(self.storage), panos, tripped_sources=tripped, stop_reasons=stop_reasons,
            block_latch_path=str(self.latch), pace_state_path=str(self.pace))

    def test_a_raise_and_a_refusal_carry_their_own_duration_and_nothing_else_does(self, monkeypatch, caplog):
        panos = [{'pano_id': pid, 'source': 'gsv'} for pid in ('raised', 'refused', 'frame', 'skip', 'ok')]
        verdicts = {'raised': RuntimeError('cbk probe answered 400, not 200'),
                    'refused': self.P,
                    'frame': self.gsv.FrameDisagreementError('frame disagreement'),
                    'skip': downloaders.DownloadResult.skipped,
                    'ok': downloaders.DownloadResult.success}
        seconds = {'raised': 12.34, 'refused': 3.0, 'frame': 5.0, 'skip': 1.0, 'ok': 2.0}

        with caplog.at_level(logging.DEBUG):
            self.drive_on_a_clock(monkeypatch, panos, verdicts, seconds)

        errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        raised = [m for m in errors if 'pano raised due to error' in m]
        refused = [m for m in errors if 'pano refused (' in m]
        frame = [m for m in errors if 'pano frame due to error' in m]
        assert len(raised) == len(refused) == len(frame) == 1
        assert raised[0].endswith('due to error cbk probe answered 400, not 200 (after 12.3 s)')
        assert self.AFTER.search(refused[0]).group(1) == '3.0'
        assert '(HTTP 429): refused by Google: ' in refused[0], 'the ops grep keys on the text before the suffix'
        assert self.AFTER.search(frame[0]) is None, 'a frame disagreement is an answer, not a raise'
        assert not any('pano skip' in m or 'pano ok' in m for m in errors)
        assert sum(1 for m in errors if self.AFTER.search(m)) == 2


    def test_the_logged_duration_is_the_one_the_budget_arm_sums(self, monkeypatch, caplog):
        """#229 review: the duration was read from the clock twice, once for the line and again for
        raise_seconds, so the two disagreed by the logging call. A clock that moves 7 s on EVERY read makes a
        second read visible: the condition's mean must equal the mean of the logged suffixes."""
        clock = [1000.0]

        def ticking():
            clock[0] += 7.0
            return clock[0]
        monkeypatch.setattr(DownloadRunner.time, 'monotonic', ticking)
        scripted = scripted_download_pano({'gsv-%d' % n: RuntimeError('boom') for n in range(10)})

        def slow(storage_path, pano_info):
            clock[0] += 100.0
            return scripted(storage_path, pano_info)
        monkeypatch.setattr(DownloadRunner.random, 'shuffle', lambda seq: None)
        monkeypatch.setattr(DownloadRunner, 'download_pano', slow)
        stop_reasons = {'image_stop': None, 'depth_stop': None}

        with caplog.at_level(logging.ERROR):
            DownloadRunner.download_panorama_images(
                str(self.storage), self.gsv_panos(10), tripped_sources=set(), stop_reasons=stop_reasons,
                block_latch_path=str(self.latch), pace_state_path=str(self.pace))

        logged = [float(self.AFTER.search(r.getMessage()).group(1)) for r in caplog.records
                  if self.AFTER.search(r.getMessage())]
        # The property, not the number of clock reads (#231): every logged duration covers at least the stub's
        # own 100 s, and the mean check below is what would catch a second read.
        assert len(logged) == 10 and all(value >= 100.0 for value in logged)
        detail = [c['detail'] for c in stop_reasons['conditions']
                  if c['code'] == DownloadRunner.CONDITION_IMAGES_NO_SUCCESS][0]
        assert detail.endswith('%.0f s per raise' % (sum(logged) / len(logged)))


class TestAFreshLatchPutsGsvImagesOnProbation(_PushbackHarness):
    """#162 D5: a fresh block latch drops the push-back threshold to 1 - it does NOT stand the image phase down.

    The depth phase latches after a SINGLE photometa refusal, from a different endpoint. A full stand-down
    on read would let one interstitial stop fifty cities' images for six hours; ignoring the latch would let
    each city spend three refused panos rediscovering it. Probation is the middle: images run, and the first
    refusal is believed.
    """

    def write_latch(self, hours_ago):
        self.latch.write_text(repr(time.time() - hours_ago * 3600.0))

    def test_under_a_fresh_latch_one_refusal_trips(self, monkeypatch, capsys):
        self.write_latch(0.5)
        panos = self.gsv_panos(4)
        verdicts = {p['pano_id']: downloaders.DownloadResult.success for p in panos}
        verdicts['gsv-0'] = self.P

        _, calls, tripped, stop_reasons = self.drive(monkeypatch, panos, verdicts)

        assert calls == ['gsv-0']
        assert tripped == {'gsv'} and stop_reasons['image_stop'] == 'blocked'
        assert 'WARNING' not in capsys.readouterr().out.split('IMAGEDOWNLOAD: Processing')[0], \
            "the probation notice is information, not the night's alarm"

    def test_a_stale_latch_is_ignored(self, monkeypatch):
        self.write_latch(7)
        panos = self.gsv_panos(3)
        verdicts = {'gsv-0': self.P, 'gsv-1': self.P, 'gsv-2': downloaders.DownloadResult.success}

        _, calls, tripped, _ = self.drive(monkeypatch, panos, verdicts)

        assert calls == ['gsv-0', 'gsv-1', 'gsv-2'] and tripped == set()

    def test_a_fresh_latch_alone_stops_nothing(self, monkeypatch, capsys, caplog):
        """The discrimination against reading the latch as a stand-down: nothing refuses, every pano runs."""
        self.write_latch(0.5)
        panos = self.gsv_panos(4)

        with caplog.at_level(logging.INFO):
            _, calls, tripped, stop_reasons = self.drive(
                monkeypatch, panos, {p['pano_id']: downloaders.DownloadResult.success for p in panos})

        assert calls == [p['pano_id'] for p in panos]
        assert tripped == set() and stop_reasons['image_stop'] is None
        notice = [r.getMessage() for r in caplog.records if 'probation' in r.getMessage()]
        assert len(notice) == 1 and str(self.latch) in notice[0]
        assert 'probation' in capsys.readouterr().out

    def test_a_city_with_no_gsv_panos_announces_no_probation(self, monkeypatch, capsys, caplog):
        """D9: a Mapillary- or Panoramax-only city has nothing of Google's to put on probation, so a fresh
        latch (written by some other city's run) must not produce a notice about it."""
        self.write_latch(0.5)
        panos = [{'pano_id': 'mly-%d' % n, 'source': 'mapillary'} for n in range(3)]

        with caplog.at_level(logging.DEBUG):
            _, calls, tripped, _ = self.drive(
                monkeypatch, panos, {p['pano_id']: downloaders.DownloadResult.success for p in panos})

        assert len(calls) == 3 and tripped == set()
        assert 'probation' not in capsys.readouterr().out
        assert not any('probation' in r.getMessage() for r in caplog.records)

    def test_main_end_to_end_exits_1_and_both_phases_report_blocked(self, monkeypatch, tmp_path,
                                                                   fake_streetview):
        """The whole contract in one process: the image phase's trip writes the latch, the SAME run's depth
        phase reads it and stands down at zero requests (the stub would raise on any), main() exits 1, and
        the queue's summary says 'blocked' for both phases."""
        csv_path = tmp_path / 'panos.csv'
        csv_path.write_text(CSV_HEADER + ''.join(
            'gsv-%d,16384,8192,47.6,-122.3,180.0,0.0,gsv,True\n' % n for n in range(4)))
        summary = tmp_path / 'summary.json'
        # Earned standing in --depth-pace-state, so the forfeit's destination is observable (the conftest
        # zeroes the opening interval, which would make a forfeited file and an untouched one read the same).
        monkeypatch.setattr(self.gsv, 'depth_start_interval', 1.0)
        monkeypatch.setattr(self.gsv, 'depth_min_request_interval', 0.25)
        self.gsv._write_pace_state(str(self.pace), 0.25, 50)
        monkeypatch.setattr(DownloadRunner.random, 'shuffle', lambda seq: None)
        monkeypatch.setattr(DownloadRunner, 'download_pano',
                            scripted_download_pano({'gsv-%d' % n: self.P for n in range(4)}))
        monkeypatch.chdir(tmp_path)

        code = DownloadRunner.main(['sidewalk-test.invalid', str(self.storage), '-c', str(csv_path),
                                    '--depth-block-latch', str(self.latch),
                                    '--depth-pace-state', str(self.pace),
                                    '--run-summary-file', str(summary)])

        assert code == 1
        with open(summary) as f:
            reported = json.load(f)
        assert (reported['image_stop'], reported['depth_stop']) == ('blocked', 'blocked')
        # #161 merged over #162: the same run's stand-down is the one condition; the trip itself is NOT also
        # reported as images-no-success (cross-PR note 4) - it is the exit 1 above.
        assert [c['code'] for c in reported['conditions']] == [self.gsv.DEPTH_CONDITION_STOOD_DOWN]
        with open(self.pace) as f:
            pace = json.load(f)
        assert (pace['interval'], pace['clean_streak']) == (1.0, 0), \
            'the forfeit must land in the --depth-pace-state file, not the host default'


class TestTheRunSummaryTellsTheQueueWhyEachPhaseStopped:
    """--run-summary-file is the channel scrape_queue's extra passes read (#43, #126 review).

    The queue used to infer "this city still has work" from how long it watched the subprocess for, which
    is wrong in both directions: the queue times the whole process while the budget clock below starts only
    after the pano-list fetch. So a COMPLETE city with a slow prologue read as "has work" forever, and a
    city whose image phase stopped on its --min-depth-runtime share while depth finished early read as
    "finished" with a live backlog. The runner is the only thing that actually knows, so it says so.
    """

    def summary(self, tmp_path):
        with open(tmp_path / 'summary.json') as f:
            return json.load(f)

    def test_an_image_phase_stopped_on_its_budget_says_so(self, monkeypatch, tmp_path):
        storage, calls = call_main(monkeypatch, tmp_path, GSV_CSV_ROWS, '--max-runtime', '0',
                                   '--run-summary-file', str(tmp_path / 'summary.json'))

        assert calls == [], 'the budget must have stopped the phase for this to be the case under test'
        assert self.summary(tmp_path)['image_stop'] == 'max-runtime'

    def test_a_phase_that_worked_through_its_whole_list_reports_no_stop(self, monkeypatch, tmp_path):
        """The false-positive half. Nothing stopped this run, so nothing may be reported - however long the
        process took, which is exactly what the queue can no longer see."""
        storage, calls = call_main(monkeypatch, tmp_path, GSV_CSV_ROWS,
                                   '--run-summary-file', str(tmp_path / 'summary.json'))

        assert sorted(calls) == sorted(GSV_PANO_IDS), 'every pano must have been downloaded'
        assert self.summary(tmp_path) == {'image_stop': None, 'depth_stop': None, 'conditions': []}

    def test_a_budget_that_was_not_reached_reports_no_stop(self, monkeypatch, tmp_path):
        """Discrimination against reporting 'max-runtime' whenever --max-runtime is merely PRESENT."""
        storage, calls = call_main(monkeypatch, tmp_path, GSV_CSV_ROWS, '--max-runtime', '600',
                                   '--run-summary-file', str(tmp_path / 'summary.json'))

        assert sorted(calls) == sorted(GSV_PANO_IDS)
        assert self.summary(tmp_path)['image_stop'] is None

    def test_the_depth_phase_reports_its_own_stop_reason(self, tmp_path):
        """A stood-down depth phase must be distinguishable from a budget stop: the queue re-runs one and
        deliberately does not re-run the other."""
        storage = tmp_path / 'storage'
        storage.mkdir()
        latch = tmp_path / 'latch'
        latch.write_text(str(time.time()))
        stop_reasons = {}

        DownloadRunner.run_scraper_and_log_results(
            str(storage), [], [{'pano_id': 'p1', 'source': 'gsv'}], skip_depth=False,
            depth_block_latch=str(latch), stop_reasons=stop_reasons)

        assert stop_reasons['depth_stop'] == 'blocked'
        assert stop_reasons['image_stop'] is None

    def test_no_flag_means_no_file_and_no_complaint(self, monkeypatch, tmp_path):
        """The by-hand cron line does not pass it, and must be unaffected - in particular the flag must not
        acquire a default path, which would write a summary into whatever CWD cron happened to use."""
        storage, calls = call_main(monkeypatch, tmp_path, GSV_CSV_ROWS)

        assert sorted(calls) == sorted(GSV_PANO_IDS), 'the scrape must have completed normally'
        written = [p for p in os.listdir(tmp_path) if p.endswith('.json')]
        assert written == [], 'no summary may be written without the flag, got %r' % (written,)

    def test_the_budget_stop_string_is_one_value_across_the_three_modules(self):
        """scrape_queue compares against a literal, so a rename anywhere silently stops every extra pass."""
        from downloaders import gsv
        assert DownloadRunner.STOP_MAX_RUNTIME == gsv.DEPTH_STOP_MAX_RUNTIME

    def test_a_crash_before_the_phases_still_leaves_a_summary(self, monkeypatch, tmp_path):
        """Same discipline as the log.csv evidence row (#49): the summary is written in a finally, so a run
        that died in its pano-list fetch does not leave the queue guessing from elapsed time."""
        csv_path = tmp_path / 'panos.csv'
        csv_path.write_text(CSV_HEADER + GSV_CSV_ROWS)
        summary_path = tmp_path / 'summary.json'
        storage = tmp_path / 'storage'
        storage.mkdir()  # main() makes this; run() is being driven directly

        def boom(*a, **k):
            raise RuntimeError('the webserver is down')

        monkeypatch.setattr(DownloadRunner, 'fetch_pano_ids_csv', boom)
        monkeypatch.chdir(tmp_path)
        with pytest.raises(RuntimeError):
            DownloadRunner.run('sidewalk-test.invalid', str(storage),
                               pano_metadata_csv=str(csv_path), skip_depth=True,
                               run_summary_path=str(summary_path))

        assert self.summary(tmp_path) == {'image_stop': None, 'depth_stop': None, 'conditions': []}

    def test_an_unwritable_summary_path_does_not_fail_the_run(self, monkeypatch, tmp_path):
        """The summary is evidence, not cargo - the same rule configure_logging follows. Losing a night's
        scrape because a temp file could not be written would be a far worse trade."""
        storage, calls = call_main(monkeypatch, tmp_path, GSV_CSV_ROWS,
                                   '--run-summary-file', str(tmp_path / 'no-such-dir' / 'summary.json'))

        assert sorted(calls) == sorted(GSV_PANO_IDS), 'the scrape must have completed normally'


# --- Conditions: a city can finish ok and still fail the night (#161) ---------------------------------------
#
# The run summary carries a `conditions` list - {code, detail} - for every shape the runner itself calls a
# failure but that does not change its exit code: a refused or stood-down depth phase, a missing Mapillary
# token, an image phase in which nothing succeeded, an empty or schema-drifted pano list. scrape_queue books
# each one against the night, so the only unattended alarm (cron_notify --only-on-failure) actually fires.

class TestNoteCondition:
    """The one helper every condition goes through, so the dedupe and the length cap live in one place."""

    def test_a_condition_is_recorded_with_its_detail(self):
        sink = {}
        downloaders.common.note_condition(sink, 'depth-refused', 'HTTP 429')
        assert sink == {'conditions': [{'code': 'depth-refused', 'detail': 'HTTP 429'}]}

    def test_a_detail_is_one_line(self):
        """An exception's str can carry newlines (depth-breaker's last_error), and the queue's summary line
        would split on them - dropping both halves out of `grep ERROR scrape_queue.log` (#174 review)."""
        sink = {}
        downloaders.common.note_condition(sink, 'depth-breaker', 'line one\n  line two\r\n\tthree')
        assert sink['conditions'][0]['detail'] == 'line one line two three'

    def test_no_sink_is_a_no_op(self):
        """Callers that pass no stop_reasons (every direct test of a phase) must not need a dict."""
        downloaders.common.note_condition(None, 'depth-refused', 'x')

    def test_a_code_is_recorded_once_and_the_first_detail_wins(self):
        """The summary's line names the FIRST occurrence; a phase that trips twice is still one condition."""
        sink = {}
        downloaders.common.note_condition(sink, 'depth-breaker', 'first')
        downloaders.common.note_condition(sink, 'depth-breaker', 'second')
        downloaders.common.note_condition(sink, 'depth-refused', 'other')
        assert sink['conditions'] == [{'code': 'depth-breaker', 'detail': 'first'},
                                      {'code': 'depth-refused', 'detail': 'other'}]

    def test_a_long_detail_is_cut(self):
        """The detail rides into a cron message once per condition kind; an exception's str can be a page."""
        sink = {}
        downloaders.common.note_condition(sink, 'depth-refused', 'x' * 5000)
        detail = sink['conditions'][0]['detail']
        assert len(detail) <= downloaders.common.CONDITION_DETAIL_MAX
        assert detail.startswith('xxx')

    def test_it_adds_to_a_summary_that_already_carries_stop_reasons(self):
        sink = {'image_stop': None, 'depth_stop': 'blocked'}
        downloaders.common.note_condition(sink, 'depth-stood-down', 'latch')
        assert sink['depth_stop'] == 'blocked' and len(sink['conditions']) == 1


class TestTheRunSummaryAlwaysCarriesConditions:

    def test_a_clean_run_writes_an_empty_list(self, monkeypatch, tmp_path):
        """Present and empty, not absent: the queue reads an absent key as "no conditions" too, but only a
        present one proves the runner was new enough to have checked."""
        call_main(monkeypatch, tmp_path, GSV_CSV_ROWS, '--run-summary-file', str(tmp_path / 'summary.json'))
        with open(tmp_path / 'summary.json') as f:
            assert json.load(f)['conditions'] == []

    def test_a_noted_condition_reaches_the_file(self, tmp_path):
        path = tmp_path / 'summary.json'
        stop_reasons = {'image_stop': None, 'depth_stop': None}
        downloaders.common.note_condition(stop_reasons, 'pano-list-empty', 'nothing served')

        DownloadRunner._write_run_summary(str(path), stop_reasons)

        with open(path) as f:
            assert json.load(f)['conditions'] == [{'code': 'pano-list-empty', 'detail': 'nothing served'}]


def summary_codes(tmp_path):
    with open(tmp_path / 'summary.json') as f:
        return [c['code'] for c in json.load(f)['conditions']]


def summary_conditions(tmp_path):
    with open(tmp_path / 'summary.json') as f:
        return {c['code']: c['detail'] for c in json.load(f)['conditions']}


class TestPanosTheRunCannotDownloadFailTheNight:
    """A pano dropped before the image phase is not ledgered (a later run can pick it up), which is right -
    and was also silent: 9,229 Richmond panos skipped every night for want of a token would have exited 0."""

    MAPILLARY_ROW = 'mapillaryPanoId0000001,4096,2048,47.6,-122.3,180.0,0.0,mapillary,True\n'

    def test_a_missing_mapillary_token_is_a_condition_naming_the_count(self, monkeypatch, tmp_path):
        monkeypatch.delenv('MAPILLARY_ACCESS_TOKEN', raising=False)
        call_main(monkeypatch, tmp_path, GSV_CSV_ROWS + self.MAPILLARY_ROW,
                  '--run-summary-file', str(tmp_path / 'summary.json'))

        conditions = summary_conditions(tmp_path)
        assert list(conditions) == [DownloadRunner.CONDITION_MAPILLARY_TOKEN]
        assert conditions[DownloadRunner.CONDITION_MAPILLARY_TOKEN].startswith('1 ')

    def test_with_the_token_set_there_is_no_condition(self, monkeypatch, tmp_path):
        monkeypatch.setenv('MAPILLARY_ACCESS_TOKEN', 'MLY|test|token')
        call_main(monkeypatch, tmp_path, GSV_CSV_ROWS + self.MAPILLARY_ROW,
                  '--run-summary-file', str(tmp_path / 'summary.json'))

        assert summary_codes(tmp_path) == []

    def test_an_unsupported_source_is_a_condition(self, monkeypatch, tmp_path):
        """The shape Bayonne would have taken before #110 taught the runner the word `panoramax`."""
        call_main(monkeypatch, tmp_path, GSV_CSV_ROWS + 'fooPanoId,4096,2048,47.6,-122.3,180.0,0.0,foo,True\n',
                  '--run-summary-file', str(tmp_path / 'summary.json'))

        conditions = summary_conditions(tmp_path)
        assert list(conditions) == [DownloadRunner.CONDITION_UNSUPPORTED_SOURCE]
        assert "'foo'" in conditions[DownloadRunner.CONDITION_UNSUPPORTED_SOURCE]


class TestAnEmptyPanoListForACityWithHistoryFailsTheNight:
    """An empty /adminapi/panos answer ran both phases over nothing and exited 0. For a city that has
    scraped before, that is the server (or a proxy) failing, not the city being empty."""

    def seed(self, tmp_path, name, rows):
        storage = tmp_path / 'storage'
        storage.mkdir(exist_ok=True)
        (storage / name).write_text(rows)

    def test_an_empty_list_over_an_image_ledger_is_a_condition(self, monkeypatch, tmp_path, capsys, caplog):
        self.seed(tmp_path, 'pano_id_log.csv', 'pano_id,downloaded\nsomePano,1\n')

        with caplog.at_level(logging.ERROR):
            call_main(monkeypatch, tmp_path, '', '--run-summary-file', str(tmp_path / 'summary.json'))

        assert summary_codes(tmp_path) == [DownloadRunner.CONDITION_PANO_LIST_EMPTY]
        assert 'WARNING' in capsys.readouterr().out
        assert any(r.levelno == logging.ERROR and 'pano list is empty' in r.getMessage() for r in caplog.records)

    def test_a_list_the_filter_emptied_is_the_filters_condition_only(self, monkeypatch, tmp_path, capsys):
        """A Mapillary-only city whose token did not reach cron: the server served its panos, the runner
        dropped them. `pano-list-empty` would send the operator to a server that is fine - one fact, one
        condition, and the filter already names it (#174 review)."""
        self.seed(tmp_path, 'pano_id_log.csv', 'pano_id,downloaded\nsomePano,1\n')
        monkeypatch.delenv('MAPILLARY_ACCESS_TOKEN', raising=False)

        call_main(monkeypatch, tmp_path, TestPanosTheRunCannotDownloadFailTheNight.MAPILLARY_ROW,
                  '--run-summary-file', str(tmp_path / 'summary.json'))

        assert summary_codes(tmp_path) == [DownloadRunner.CONDITION_MAPILLARY_TOKEN]
        assert '/adminapi/panos' not in capsys.readouterr().out

    def test_a_list_intake_emptied_of_unsafe_ids_is_that_condition_only(self, monkeypatch, tmp_path, capsys):
        """The server served panos and intake dropped them: `pano-list-empty` would blame a server that is fine."""
        self.seed(tmp_path, 'pano_id_log.csv', 'pano_id,downloaded\nsomePano,1\n')

        call_main(monkeypatch, tmp_path, '../somePano,16384,8192,47.6,-122.3,180.0,0.0,gsv,True\n',
                  '--run-summary-file', str(tmp_path / 'summary.json'))

        assert summary_codes(tmp_path) == [DownloadRunner.CONDITION_PANO_ID_UNSAFE]
        assert '/adminapi/panos' not in capsys.readouterr().out

    def test_a_list_with_no_labelled_pano_is_not_empty(self, monkeypatch, tmp_path):
        """Without --all-panos the image list is the labelled panos only, and a hand run over a city with
        none left has an empty image list over a served one. The server served panos; nothing is wrong."""
        self.seed(tmp_path, 'pano_id_log.csv', 'pano_id,downloaded\nsomePano,1\n')

        storage, calls = call_main(monkeypatch, tmp_path,
                                   'unlabelledPano,16384,8192,47.6,-122.3,180.0,0.0,gsv,False\n',
                                   '--run-summary-file', str(tmp_path / 'summary.json'))

        assert calls == [], 'the case under test: nothing eligible for the image phase'
        assert summary_codes(tmp_path) == []

    def test_a_depth_ledger_alone_is_history_too(self, monkeypatch, tmp_path):
        self.seed(tmp_path, 'depth_log.csv', 'pano_id,status\nsomePano,saved\n')

        call_main(monkeypatch, tmp_path, '', '--run-summary-file', str(tmp_path / 'summary.json'))

        assert summary_codes(tmp_path) == [DownloadRunner.CONDITION_PANO_LIST_EMPTY]

    def test_a_header_only_ledger_is_not_history(self, monkeypatch, tmp_path):
        """What any empty run leaves behind: the image phase creates the ledger with its header."""
        self.seed(tmp_path, 'pano_id_log.csv', 'pano_id,downloaded,fetched_at\n')

        call_main(monkeypatch, tmp_path, '', '--run-summary-file', str(tmp_path / 'summary.json'))

        assert summary_codes(tmp_path) == []

    def test_a_fresh_store_is_not_a_condition(self, monkeypatch, tmp_path):
        """A city being set up has nothing yet; alarming on it would be crying wolf at every launch."""
        call_main(monkeypatch, tmp_path, '', '--run-summary-file', str(tmp_path / 'summary.json'))

        assert summary_codes(tmp_path) == []


def call_main_scripted(monkeypatch, tmp_path, verdicts, *extra_args):
    """call_main, but every pano answers with its scripted verdict (or raises it)."""
    rows = ''.join('%s,16384,8192,47.6,-122.3,180.0,0.0,gsv,True\n' % p for p in verdicts)
    csv_path = tmp_path / 'panos.csv'
    csv_path.write_text(CSV_HEADER + rows)
    storage = tmp_path / 'storage'
    monkeypatch.setattr(DownloadRunner, 'download_pano', scripted_download_pano(verdicts))
    monkeypatch.chdir(tmp_path)
    code = DownloadRunner.main(['sidewalk-test.invalid', str(storage), '-c', str(csv_path), '--skip-depth',
                                '--run-summary-file', str(tmp_path / 'summary.json'), *extra_args])
    return storage, code


def scripted_verdicts(raised=0, success=0, failure=0, skipped=0):
    """A call_main_scripted verdict map: `raised` panos raise a transient, the rest answer with a verdict."""
    out = {}
    for i in range(raised):
        out['raisedPano%03d' % i] = RuntimeError('store went away')
    for i in range(success):
        out['successPano%03d' % i] = downloaders.DownloadResult.success
    for i in range(failure):
        out['failurePano%03d' % i] = downloaders.DownloadResult.failure
    for i in range(skipped):
        out['skippedPano%03d' % i] = downloaders.DownloadResult.skipped
    return out


class TestAnImagePhaseWithNoSuccessFailsTheNight:
    """Every attempted pano raising is a condition of the run (the network, the store, a bug), not of the
    panos - and a transient is never ledgered, so nothing on disk says it happened. A permanent verdict is
    the source ANSWERING, so a night of those is not this."""

    @pytest.fixture(autouse=True)
    def small_minimum(self, monkeypatch):
        monkeypatch.setattr(DownloadRunner, 'IMAGE_NO_SUCCESS_MIN_RAISED', 3)

    def verdicts(self, raised=0, success=0, failure=0, skipped=0):
        return scripted_verdicts(raised=raised, success=success, failure=failure, skipped=skipped)

    def test_the_minimum_number_of_raises_and_nothing_answered_is_a_condition(self, monkeypatch, tmp_path,
                                                                              capsys):
        _, code = call_main_scripted(monkeypatch, tmp_path, self.verdicts(raised=3))

        assert summary_codes(tmp_path) == [DownloadRunner.CONDITION_IMAGES_NO_SUCCESS]
        assert 'IMAGEDOWNLOAD: WARNING' in capsys.readouterr().out
        assert code == 0, 'a condition fails the NIGHT through the queue; the runner exit code is unchanged'

    def test_fewer_raises_than_the_minimum_are_not(self, monkeypatch, tmp_path):
        call_main_scripted(monkeypatch, tmp_path, self.verdicts(raised=2))

        assert summary_codes(tmp_path) == []

    def test_one_success_among_them_is_not(self, monkeypatch, tmp_path):
        call_main_scripted(monkeypatch, tmp_path, self.verdicts(raised=3, success=1))

        assert summary_codes(tmp_path) == []

    def test_permanent_verdicts_are_answers_not_raises(self, monkeypatch, tmp_path):
        """fail_count includes both; only the raises count here."""
        call_main_scripted(monkeypatch, tmp_path, self.verdicts(failure=3))

        assert summary_codes(tmp_path) == []

    def test_a_permanent_verdict_among_the_raises_is_an_answer(self, monkeypatch, tmp_path):
        call_main_scripted(monkeypatch, tmp_path, self.verdicts(raised=3, failure=1))

        assert summary_codes(tmp_path) == []

    def test_skips_are_neither(self, monkeypatch, tmp_path):
        """A skip is os.path.isfile() returning true: the source was never contacted, so it says nothing
        about whether this run could download anything."""
        call_main_scripted(monkeypatch, tmp_path, self.verdicts(raised=3, skipped=4))

        assert summary_codes(tmp_path) == [DownloadRunner.CONDITION_IMAGES_NO_SUCCESS]

    # The photo host answering about one photosphere (gsv.is_photo_host_answer): seattle-wa's 13 AF1Qip ids
    # 404 every night and were its only work, so from 2026-11-07 they failed the whole night through this
    # condition (reports/2026-11-09-photosphere-404s-and-trailers.md). They are set aside like skips - NOT
    # counted as answers, or a perennial 404 would mask an outage of the city's other panos.
    @staticmethod
    def photo_host(n, status=404):
        return {'photoPano%03d' % i: downloaders.gsv.PhotosphereHostError('photo host answered %d' % status, status)
                for i in range(n)}

    @pytest.mark.parametrize('status', [400, 403, 404])
    def test_photo_host_4xx_answers_alone_are_not_a_condition(self, monkeypatch, tmp_path, status):
        storage, _ = call_main_scripted(monkeypatch, tmp_path, self.photo_host(5, status))

        assert summary_codes(tmp_path) == []
        assert last_log_fields(storage)[DownloadRunner.IMAGE_RAISED_FIELD - 1] == '5', \
            'still unledgered and retried, so field 20 counts them'

    def test_bad_photo_host_bodies_alone_are_not_a_condition(self, monkeypatch, tmp_path):
        verdicts = {'bodyPano%03d' % i: downloaders.gsv.PhotosphereBodyError('not a complete JPEG')
                    for i in range(5)}
        call_main_scripted(monkeypatch, tmp_path, verdicts)

        assert summary_codes(tmp_path) == []

    def test_a_photo_host_5xx_is_still_a_raise(self, monkeypatch, tmp_path):
        """A 5xx can be the host's outage, which is what this condition is for."""
        call_main_scripted(monkeypatch, tmp_path, self.photo_host(3, 503))

        assert summary_codes(tmp_path) == [DownloadRunner.CONDITION_IMAGES_NO_SUCCESS]

    def test_photo_host_answers_do_not_mask_the_other_raises(self, monkeypatch, tmp_path, capsys):
        """The mutant this kills: counting them as ANSWERS, which would silence a real outage on any night a
        perennially 404ing photosphere is attempted alongside."""
        call_main_scripted(monkeypatch, tmp_path, {**self.photo_host(5), **self.verdicts(raised=3)})

        assert summary_conditions(tmp_path)[DownloadRunner.CONDITION_IMAGES_NO_SUCCESS] == \
            '3 attempts raised, 0 answered, 0 s per raise (5 photo-host answer(s) set aside)'
        assert 'all 3 attempted panos raised and none was answered (5 photo-host' in capsys.readouterr().out

    def test_it_goes_to_scrape_log_as_well_as_stdout(self, monkeypatch, tmp_path, caplog):
        """Two channels (CLAUDE.md): stdout is what cron mails tonight, scrape.log is what is still there
        next week - and the per-pano ERRORs it points at are only in the second."""
        with caplog.at_level(logging.ERROR):
            call_main_scripted(monkeypatch, tmp_path, self.verdicts(raised=3))

        assert any(r.levelno == logging.ERROR and 'none was answered' in r.getMessage() for r in caplog.records)

    def seed_failed_ledger(self, tmp_path, count):
        storage = tmp_path / 'storage'
        storage.mkdir(exist_ok=True)
        ids = ['retiredPano%03d' % i for i in range(count)]
        (storage / 'pano_id_log.csv').write_text(
            'pano_id,downloaded,fetched_at\n' + ''.join('%s,0,\n' % p for p in ids))
        return ids

    def test_permanent_verdicts_already_in_the_ledger_are_not_this_run(self, monkeypatch, tmp_path):
        """The production shape: a mature city is served nothing new, and its Final result line reads
        "0 success ... N failed" because fail_count is SEEDED from the ledger's downloaded=0 rows (seattle,
        2026-09: 14,603 failed, 0 answered, every night). Those are old answers counted at zero requests; a
        condition keyed on fail_count would alarm every mature city every night."""
        ids = self.seed_failed_ledger(tmp_path, DownloadRunner.IMAGE_NO_SUCCESS_MIN_RAISED)

        call_main_scripted(monkeypatch, tmp_path, {p: downloaders.DownloadResult.failure for p in ids})

        assert summary_codes(tmp_path) == []

    def test_a_raise_on_top_of_a_failed_ledger_is_still_below_the_minimum(self, monkeypatch, tmp_path):
        ids = self.seed_failed_ledger(tmp_path, DownloadRunner.IMAGE_NO_SUCCESS_MIN_RAISED)
        verdicts = {p: downloaders.DownloadResult.failure for p in ids}
        verdicts['newPano'] = RuntimeError('one transient')

        call_main_scripted(monkeypatch, tmp_path, verdicts)

        assert summary_codes(tmp_path) == []

    def run_on_a_clock(self, monkeypatch, tmp_path, verdicts, minutes_per_attempt, max_runtime):
        """call_main_scripted with a fake monotonic clock that each attempt advances - the shape of a
        blackholed network, where one pano takes minutes to raise."""
        clock = [1000.0]
        answer = scripted_download_pano(verdicts)

        def slow(storage_path, pano_info):
            # A dict gives each pano its own duration, for the tests that tell a mean from a max.
            minutes = (minutes_per_attempt[pano_info['pano_id']] if isinstance(minutes_per_attempt, dict)
                       else minutes_per_attempt)
            clock[0] += minutes * 60.0
            return answer(storage_path, pano_info)

        monkeypatch.setattr(DownloadRunner.time, 'monotonic', lambda: clock[0])
        monkeypatch.setattr(DownloadRunner.random, 'shuffle', lambda seq: None)
        rows = ''.join('%s,16384,8192,47.6,-122.3,180.0,0.0,gsv,True\n' % p for p in verdicts)
        csv_path = tmp_path / 'panos.csv'
        csv_path.write_text(CSV_HEADER + rows)
        monkeypatch.setattr(DownloadRunner, 'download_pano', slow)
        monkeypatch.chdir(tmp_path)
        DownloadRunner.main(['sidewalk-test.invalid', str(tmp_path / 'storage'), '-c', str(csv_path),
                             '--skip-depth', '--max-runtime', str(max_runtime),
                             '--run-summary-file', str(tmp_path / 'summary.json')])
        with open(tmp_path / 'summary.json') as f:
            return json.load(f)

    def test_a_budget_spent_entirely_on_raises_is_a_condition_below_the_minimum(self, monkeypatch, tmp_path):
        """A dropped-packet outage: each pano's first request rides the session's 5 retries at a 30 s
        timeout, ~3.5 min per raise, so a 6-minute image share ends on max-runtime after two or three raises
        - never the minimum. The whole budget going on raises is the same fact the minimum is a proxy for."""
        summary = self.run_on_a_clock(monkeypatch, tmp_path, self.verdicts(raised=5), 3.5, 6)

        assert summary['image_stop'] == DownloadRunner.STOP_MAX_RUNTIME, 'the case under test'
        assert [c['code'] for c in summary['conditions']] == [DownloadRunner.CONDITION_IMAGES_NO_SUCCESS]

    def test_a_budget_stop_with_an_answer_is_not(self, monkeypatch, tmp_path):
        verdicts = dict(self.verdicts(success=1), **self.verdicts(raised=5))
        summary = self.run_on_a_clock(monkeypatch, tmp_path, verdicts, 3.5, 6)

        assert summary['image_stop'] == DownloadRunner.STOP_MAX_RUNTIME
        assert summary['conditions'] == []

    def test_a_budget_stop_before_any_attempt_is_not(self, monkeypatch, tmp_path):
        """A zero image share (the depth reservation took it all) attempted nothing, so says nothing."""
        summary = self.run_on_a_clock(monkeypatch, tmp_path, self.verdicts(raised=5), 3.5, 0)

        assert summary['image_stop'] == DownloadRunner.STOP_MAX_RUNTIME
        assert summary['conditions'] == []

    def test_raises_below_the_minimum_that_finish_the_list_are_not(self, monkeypatch, tmp_path):
        """A mature city's handful of perennial raisers finishes in seconds and never hits the budget."""
        summary = self.run_on_a_clock(monkeypatch, tmp_path, self.verdicts(raised=2), 0.01, 6)

        assert summary['image_stop'] is None
        assert summary['conditions'] == []

    def test_a_frame_disagreement_is_an_answer_not_a_raise(self, monkeypatch, tmp_path):
        """Cross-PR note 3 (#174 final review), live since #156 merged: a pano whose app frame is not one
        Google serves raises FrameDisagreementError every night, unledgered. Google DID answer - the pano has
        its own WARNING and its remedy is an app-side gsv_data refresh - so a mature city with ten of them
        and nothing new must not report images-no-success, which points at the network, the store or a bug."""
        monkeypatch.setattr(DownloadRunner, 'IMAGE_NO_SUCCESS_MIN_RAISED', 10)
        verdicts = {'framePano%03d' % i: downloaders.gsv.FrameDisagreementError('frame disagreement')
                    for i in range(10)}

        call_main_scripted(monkeypatch, tmp_path, verdicts)

        # It is a condition of its own since #185 (TestFrameRefusalsAreCountedAndFailTheNight), never this one.
        assert summary_codes(tmp_path) == [DownloadRunner.CONDITION_FRAME_DISAGREEMENT]

    def test_a_frame_disagreement_among_real_raises_is_an_answer(self, monkeypatch, tmp_path):
        """It is an ANSWER, not merely "not a raise": the rule is "none was answered", so one frame refusal
        beside ten transient raises blocks the condition. A frame refusal excluded from both counters would
        leave those ten raises firing it (the verifier's M12 on 674bde9)."""
        monkeypatch.setattr(DownloadRunner, 'IMAGE_NO_SUCCESS_MIN_RAISED', 10)
        verdicts = self.verdicts(raised=10)
        verdicts['framePano'] = downloaders.gsv.FrameDisagreementError('frame disagreement')

        call_main_scripted(monkeypatch, tmp_path, verdicts)

        assert summary_codes(tmp_path) == [DownloadRunner.CONDITION_FRAME_DISAGREEMENT]

    def test_slow_perennial_raisers_that_fill_the_budget_are_not(self, monkeypatch, tmp_path):
        """The #174 final review's false alarm: a mature city served nothing new, whose never-ledgered
        candidates are a few panos that each spend most of a minute in tile retries before raising. At the
        real minimum they fill a 6-minute share on max-runtime every night with fewer than ten raises; one
        slow raise is not a blackhole, so the budget arm must need the blackhole's minutes-per-raise too."""
        monkeypatch.setattr(DownloadRunner, 'IMAGE_NO_SUCCESS_MIN_RAISED', 10)
        summary = self.run_on_a_clock(monkeypatch, tmp_path, self.verdicts(raised=9), 0.75, 6)

        assert summary['image_stop'] == DownloadRunner.STOP_MAX_RUNTIME, 'the case under test'
        assert summary['conditions'] == []

    def test_a_blackhole_at_the_real_minimum_is_still_a_condition(self, monkeypatch, tmp_path):
        """The same city with packets dropped: ~3.5 min per raise, two raises, and the budget is gone."""
        monkeypatch.setattr(DownloadRunner, 'IMAGE_NO_SUCCESS_MIN_RAISED', 10)
        summary = self.run_on_a_clock(monkeypatch, tmp_path, self.verdicts(raised=9), 3.5, 6)

        assert summary['image_stop'] == DownloadRunner.STOP_MAX_RUNTIME
        assert [c['code'] for c in summary['conditions']] == [DownloadRunner.CONDITION_IMAGES_NO_SUCCESS]

    def test_the_gate_is_the_mean_so_one_slow_raise_among_fast_ones_is_not(self, monkeypatch, tmp_path):
        """One 100 s raise and eight 33 s ones fill the 6-minute share: mean 40 s, max 100 s. "One slow raise
        is not an outage" is exactly what a max-based gate would break (the verifier's M3 on 674bde9)."""
        monkeypatch.setattr(DownloadRunner, 'IMAGE_NO_SUCCESS_MIN_RAISED', 10)
        verdicts = self.verdicts(raised=10)     # the tenth is never reached: the share ends after nine
        minutes = {p: 33.0 / 60 for p in verdicts}
        minutes['raisedPano000'] = 100.0 / 60

        summary = self.run_on_a_clock(monkeypatch, tmp_path, verdicts, minutes, 6)

        assert summary['image_stop'] == DownloadRunner.STOP_MAX_RUNTIME, 'the case under test'
        assert summary['conditions'] == []

    def test_the_gate_sits_at_the_mean_raise_duration(self, monkeypatch, tmp_path):
        """Pins the boundary rather than two points far either side of it: a mean exactly at
        IMAGE_NO_SUCCESS_MIN_MEAN_RAISE_SECONDS fires, one just under it does not."""
        monkeypatch.setattr(DownloadRunner, 'IMAGE_NO_SUCCESS_MIN_RAISED', 10)
        floor_minutes = DownloadRunner.IMAGE_NO_SUCCESS_MIN_MEAN_RAISE_SECONDS / 60.0
        (tmp_path / 'at').mkdir()
        (tmp_path / 'under').mkdir()
        at = self.run_on_a_clock(monkeypatch, tmp_path / 'at', self.verdicts(raised=9), floor_minutes, 6)
        under = self.run_on_a_clock(monkeypatch, tmp_path / 'under', self.verdicts(raised=9),
                                    floor_minutes * 0.99, 6)

        assert [c['code'] for c in at['conditions']] == [DownloadRunner.CONDITION_IMAGES_NO_SUCCESS]
        assert under['image_stop'] == DownloadRunner.STOP_MAX_RUNTIME and under['conditions'] == []

    @pytest.mark.parametrize('minutes_per_attempt, max_runtime, raised', [(3.5, 6, 5), (0.01, 6, 3)])
    def test_the_detail_carries_the_seconds_per_raise(self, monkeypatch, tmp_path, minutes_per_attempt,
                                                      max_runtime, raised):
        """Both arms: the floor measurement (the TODO at IMAGE_NO_SUCCESS_MIN_RAISED) needs the duration of
        the raises as well as their count, and the queue's summary line is where it is read."""
        summary = self.run_on_a_clock(monkeypatch, tmp_path, self.verdicts(raised=raised), minutes_per_attempt,
                                      max_runtime)

        [condition] = summary['conditions']
        expected = '%.0f s per raise' % (minutes_per_attempt * 60.0)
        assert expected in condition['detail'], condition['detail']


class TestAPanoListWhoseSchemaMovedIsNotScraped:
    """D8 (#161): the one condition that also stops work - for `pano_id` and `source` since #184.

    When D8 shipped, a renamed `width`/`height` made gsv.resolve_zoom_and_dims return None before any request,
    download_single_pano turned that into a permanent failure verdict, and every not-yet-downloaded GSV pano
    would have been ledgered downloaded=0 in one night, fleet-wide. Since #184 a GSV pano with no dims takes its
    frame from photometa, so missing dims write nothing off and are REPORTED instead of stopping the run - the
    other half of this class. washington-dc serves 78,300 of 78,301 records without them (2026-10-06), which a
    stop kept from being scraped at all. A missing KEY is a schema; a blank value is a per-pano fact.
    """

    def run_with(self, monkeypatch, tmp_path, records):
        monkeypatch.setattr(DownloadRunner, 'fetch_pano_ids_csv', lambda path, conditions=None: [dict(r) for r in records])
        return call_main(monkeypatch, tmp_path, GSV_CSV_ROWS, '--run-summary-file', str(tmp_path / 'summary.json'))

    def records(self, count, lacking=0, drop='source'):
        out = []
        for i in range(count):
            record = {'pano_id': 'gsvPano%04d' % i, 'source': 'gsv', 'width': '16384', 'height': '8192',
                      'has_labels': True}
            if i < lacking:
                del record[drop]
            out.append(record)
        return out

    def test_a_list_that_lost_source_is_not_scraped_and_nothing_is_ledgered(self, monkeypatch, tmp_path, capsys,
                                                                          caplog):
        with caplog.at_level(logging.ERROR):
            storage, calls = self.run_with(monkeypatch, tmp_path, self.records(20, lacking=20))

        assert summary_codes(tmp_path) == [DownloadRunner.CONDITION_PANO_SCHEMA_DRIFT]
        # Both channels: the stdout line is the one in the night's mail that says neither phase ran.
        assert "WARNING: the pano list's schema has moved" in capsys.readouterr().out
        assert any(r.levelno == logging.ERROR and 'schema drift' in r.getMessage() for r in caplog.records)
        assert calls == [], 'no pano may be attempted from a list whose schema moved'
        assert not (storage / 'pano_id_log.csv').exists(), 'nothing may be ledgered'
        rows = log_rows(storage)
        assert len(rows) == 1, 'one evidence row: the drift stop writes it once, after the fetch handler'
        fields = rows[0]
        assert len(fields) == DownloadRunner.LOG_CSV_FIELD_COUNT
        assert fields[1:] == [''] * (DownloadRunner.LOG_CSV_FIELD_COUNT - 1), 'the phases stay blank'

    @pytest.mark.parametrize('key', ['width', 'height'])
    def test_a_list_that_lost_its_dims_is_scraped_and_reported(self, monkeypatch, tmp_path, capsys, caplog,
                                                               key):
        """#184: the dims half of D8 is a report, not a stop - on both channels, and not a run condition,
        because a city whose app serves no dims (washington-dc) would otherwise fail every night."""
        with caplog.at_level(logging.WARNING):
            storage, calls = self.run_with(monkeypatch, tmp_path, self.records(20, lacking=20, drop=key))

        assert summary_codes(tmp_path) == []
        assert len(calls) == 20
        out = capsys.readouterr().out
        assert '20 of 20 records carry no width/height' in out and 'photometa' in out
        assert any(r.levelno == logging.WARNING and '20 of 20 records carry no width/height' in r.getMessage()
                   for r in caplog.records)

    def test_a_few_dimensionless_records_say_nothing_here(self, monkeypatch, tmp_path, capsys):
        """Seattle's 106 of 183,927: per-pano facts, counted by the image phase, not a list-level report."""
        self.run_with(monkeypatch, tmp_path, self.records(20, lacking=1, drop='width'))

        assert 'carry no width/height' not in capsys.readouterr().out

    def test_a_renamed_source_is_drift_and_nothing_else(self, monkeypatch, tmp_path, capsys):
        """Read before the filter: a list that lost `source` must not also be reported pano by pano as an
        unsupported source - one fact, one condition."""
        self.run_with(monkeypatch, tmp_path, self.records(20, lacking=20, drop='source'))

        assert summary_codes(tmp_path) == [DownloadRunner.CONDITION_PANO_SCHEMA_DRIFT]
        assert 'unsupported source' not in capsys.readouterr().out

    def test_the_threshold_is_inclusive(self, monkeypatch, tmp_path):
        lacking = int(round(DownloadRunner.INTAKE_SCHEMA_MIN_FRACTION * 20))
        storage, calls = self.run_with(monkeypatch, tmp_path, self.records(20, lacking=lacking))

        assert summary_codes(tmp_path) == [DownloadRunner.CONDITION_PANO_SCHEMA_DRIFT]
        assert calls == []

    def test_just_under_the_threshold_runs_normally(self, monkeypatch, tmp_path):
        lacking = int(round(DownloadRunner.INTAKE_SCHEMA_MIN_FRACTION * 20)) - 1
        storage, calls = self.run_with(monkeypatch, tmp_path, self.records(20, lacking=lacking))

        # A record without `source` is then the filter's business: dropped, unledgered, and its own condition.
        assert summary_codes(tmp_path) == [DownloadRunner.CONDITION_UNSUPPORTED_SOURCE]
        assert len(calls) == 20 - lacking

    def test_one_record_lacking_a_key_runs_normally(self, monkeypatch, tmp_path):
        storage, calls = self.run_with(monkeypatch, tmp_path, self.records(20, lacking=1))

        assert DownloadRunner.CONDITION_PANO_SCHEMA_DRIFT not in summary_codes(tmp_path)
        assert len(calls) == 19

    def test_the_fraction_counts_records_not_missing_keys(self, monkeypatch, tmp_path):
        """Half the records lacking BOTH dims is half the records, not all of them. This is the shape the
        server really sends for a pano with no dims (it omits the keys - seattle had 106 such records in
        2026-09), so a loop that counted keys would refuse a city at half the threshold."""
        records = self.records(20)
        for record in records[:10]:
            del record['width']
            del record['height']

        storage, calls = self.run_with(monkeypatch, tmp_path, records)

        assert DownloadRunner.CONDITION_PANO_SCHEMA_DRIFT not in summary_codes(tmp_path)
        assert len(calls) == 20

    def test_a_hand_csv_without_the_dims_columns_is_scraped_end_to_end(self, monkeypatch, tmp_path):
        """D10 through the real -c intake rather than a patched fetch: a CSV missing the column is a list
        missing the key. Before #184 it would have written every GSV pano in it off permanently, so D8 stopped
        it; now each pano asks photometa for its frame, so it is scraped."""
        header = 'pano_id,height,lat,lng,camera_heading,camera_pitch,source,has_labels\n'
        rows = ''.join('%s,8192,47.6,-122.3,180.0,0.0,gsv,True\n' % p for p in GSV_PANO_IDS)
        csv_path = tmp_path / 'panos.csv'
        csv_path.write_text(header + rows)
        calls = []
        monkeypatch.setattr(DownloadRunner, 'download_pano', recording_download_pano(calls))
        monkeypatch.chdir(tmp_path)
        DownloadRunner.main(['sidewalk-test.invalid', str(tmp_path / 'storage'), '-c', str(csv_path),
                             '--skip-depth', '--run-summary-file', str(tmp_path / 'summary.json')])

        assert summary_codes(tmp_path) == []
        assert len(calls) == len(GSV_PANO_IDS)

    def test_blank_values_are_not_a_schema(self, monkeypatch, tmp_path):
        """A blank cell is one pano the list knows nothing about; the key is still there. This is the -c
        intake's shape (csv.DictReader gives every row every column). The webserver does NOT send it - its
        writeNullable omits the key for a null - so over /adminapi/panos only the fraction separates a
        per-pano null from a renamed field."""
        records = self.records(20)
        for record in records:
            record['width'] = None

        storage, calls = self.run_with(monkeypatch, tmp_path, records)

        assert summary_codes(tmp_path) == []
        assert len(calls) == 20

    def test_an_empty_list_is_not_schema_drift(self, monkeypatch, tmp_path):
        self.run_with(monkeypatch, tmp_path, [])

        assert DownloadRunner.CONDITION_PANO_SCHEMA_DRIFT not in summary_codes(tmp_path)

    def test_the_run_codes_are_one_vocabulary(self):
        from downloaders import gsv
        assert gsv.DEPTH_CONDITIONS < DownloadRunner.RUN_CONDITIONS
        assert {DownloadRunner.CONDITION_MAPILLARY_TOKEN, DownloadRunner.CONDITION_UNSUPPORTED_SOURCE,
                DownloadRunner.CONDITION_PANO_LIST_EMPTY, DownloadRunner.CONDITION_IMAGES_NO_SUCCESS,
                DownloadRunner.CONDITION_PANO_SCHEMA_DRIFT,
                DownloadRunner.CONDITION_FRAME_DISAGREEMENT,
                DownloadRunner.CONDITION_EDGE_BAND, DownloadRunner.CONDITION_IMAGE_LEDGER,
                DownloadRunner.CONDITION_INCOMPLETE_ON_DISK,
                DownloadRunner.CONDITION_SERVED_LARGER_KEPT,
                DownloadRunner.CONDITION_PANO_ID_UNSAFE} < DownloadRunner.RUN_CONDITIONS
        assert len(DownloadRunner.RUN_CONDITIONS) == 16


class TestFrameRefusalsAreCountedAndFailTheNight:
    """#185 Part 1. A pano refused for a frame disagreement (#74) was visible only as one per-pano WARNING and
    a `grep "frame disagreement" scrape.log`: it is not ledgered, its failure hides in log.csv field 9 among
    every ledger-seeded downloaded=0 row, and the night exited 0. At the measured rate (0 of 651), one refusal
    is news, so a nonzero count is a run condition (Jon, 2026-10-06, Q2) and the count rides in the run
    summary - not in log.csv (Q1). Counted at the image loop's catch site, so every arm that raises
    FrameDisagreementError (photometa, the probe, #181's in-grid check) is counted by the same line."""

    # Deliberately NOT the phrase "frame disagreement": `grep "frame disagreement" scrape.log` counts
    # refusals (docs/ops.md), so only the per-pano lines may carry it (#207 review, finding 1).
    LINE = 'refused (frame-disagreement condition)'
    PHRASE = 'frame disagreement'

    def refused(self, n):
        return {'refusedPano%03d' % i: downloaders.gsv.FrameDisagreementError(
            'pano refusedPano%03d: frame disagreement: test' % i) for i in range(n)}

    def summary(self, tmp_path):
        with open(tmp_path / 'summary.json') as f:
            return json.load(f)

    def test_two_refusals_and_a_success_are_counted_on_every_channel(self, monkeypatch, tmp_path, capsys,
                                                                     caplog):
        """The issue's acceptance test: the phase line on stdout AND in scrape.log's channel, the count in the
        run summary, the condition, and neither refused pano in the ledger."""
        verdicts = dict(self.refused(2), okPano=downloaders.DownloadResult.success)

        with caplog.at_level(logging.DEBUG):
            storage, code = call_main_scripted(monkeypatch, tmp_path, verdicts)

        assert code == 0, 'a condition fails the night through the queue, never through the runner exit code'
        summary = self.summary(tmp_path)
        assert summary['frame_refusals'] == 2
        conditions = summary_conditions(tmp_path)
        assert list(conditions) == [DownloadRunner.CONDITION_FRAME_DISAGREEMENT]
        # The whole detail: the count, then the FIRST refusal's own text, which names its pano and its arm.
        # The loop shuffles, so either refused pano may be first - but it must be one whole exception text.
        detail = conditions[DownloadRunner.CONDITION_FRAME_DISAGREEMENT]
        assert detail in {'2 pano(s) refused; first: %s' % e for e in self.refused(2).values()}, detail
        # Pinned to the order the loop actually attempted them, so a "last refusal wins" detail fails too.
        first_attempted = next(r.getMessage().split()[5] for r in caplog.records
                               if r.getMessage().startswith('IMAGEDOWNLOAD: Failed to download pano refusedPano'))
        assert first_attempted.startswith("refusedPano") and first_attempted in detail
        out_lines = [l for l in capsys.readouterr().out.splitlines() if self.LINE in l]
        assert len(out_lines) == 1 and 'WARNING - 2 pano(s)' in out_lines[0]
        log_lines = [r.getMessage() for r in caplog.records if self.LINE in r.getMessage()]
        assert len(log_lines) == 1 and '2 pano(s)' in log_lines[0]
        # The documented ops grep counts exactly the refused panos, end-of-phase line included.
        assert sum(self.PHRASE in r.getMessage() for r in caplog.records) == 2
        ledger = (storage / 'pano_id_log.csv').read_text()
        assert 'okPano,1,' in ledger
        assert 'refusedPano' not in ledger

    def test_one_refusal_is_enough(self, monkeypatch, tmp_path):
        """The boundary: at a measured rate of zero there is no floor to clear."""
        call_main_scripted(monkeypatch, tmp_path,
                           dict(self.refused(1), okPano=downloaders.DownloadResult.success))

        assert self.summary(tmp_path)['frame_refusals'] == 1
        assert summary_codes(tmp_path) == [DownloadRunner.CONDITION_FRAME_DISAGREEMENT]

    def test_zero_refusals_is_no_condition_no_key_and_no_line(self, monkeypatch, tmp_path, capsys):
        """Every other outcome at once - success, permanent verdict, skip, transient raise - and nothing
        about frames anywhere."""
        verdicts = {'okPano': downloaders.DownloadResult.success,
                    'failPano': downloaders.DownloadResult.failure,
                    'skipPano': downloaders.DownloadResult.skipped,
                    'raisePano': RuntimeError('store went away')}

        call_main_scripted(monkeypatch, tmp_path, verdicts)

        summary = self.summary(tmp_path)
        assert 'frame_refusals' not in summary
        assert summary['conditions'] == []
        assert self.LINE not in capsys.readouterr().out

    def test_a_subclass_of_the_refusal_is_counted(self, monkeypatch, tmp_path):
        """isinstance, not an exact type check: a refusal arm may raise a subclass, and a "tidy-up" to
        `type(e) is FrameDisagreementError` would silently stop counting it (#207 review, finding 2)."""
        class NarrowerRefusal(downloaders.gsv.FrameDisagreementError):
            pass

        call_main_scripted(monkeypatch, tmp_path, {
            'okPano': downloaders.DownloadResult.success,
            'subPano': NarrowerRefusal('pano subPano: frame disagreement: a narrower arm')})

        assert self.summary(tmp_path)['frame_refusals'] == 1
        assert summary_codes(tmp_path) == [DownloadRunner.CONDITION_FRAME_DISAGREEMENT]

    def test_a_refusal_is_not_counted_as_a_raise(self, monkeypatch, tmp_path):
        """With the minimum at one, a lone refusal counted as a raise would also report images-no-success,
        which points at the network, the store or a bug (#207 review, finding 4)."""
        monkeypatch.setattr(DownloadRunner, 'IMAGE_NO_SUCCESS_MIN_RAISED', 1)

        call_main_scripted(monkeypatch, tmp_path, self.refused(1))

        assert summary_codes(tmp_path) == [DownloadRunner.CONDITION_FRAME_DISAGREEMENT]

    def test_the_count_keys_on_the_exception_type_not_its_text(self, monkeypatch, tmp_path):
        """A transient whose message happens to mention a frame disagreement is not a refusal: the ops grep
        keys on text, the counter must not."""
        call_main_scripted(monkeypatch, tmp_path, {
            'okPano': downloaders.DownloadResult.success,
            'raisePano': RuntimeError('frame disagreement mentioned in an unrelated error')})

        assert summary_codes(tmp_path) == []


class TestAKeptLargerPanoIsReportedOnce:
    """#185 Part 2, with gsv.KEEP_SERVED_LARGER_ORIGINALS on: a pano Google serves larger than the app's frame no
    longer raises a frame disagreement, so without its own condition the wrong app record would reach nobody.
    The real image loop over the real gsv path (photometa and tiles stubbed, tests/test_gsv_served_larger.py's
    fixture), mixed with scripted panos where the order or a breaker matters."""

    LINE = "kept at Google's larger frame beside an app-frame copy (served-larger-kept condition)"

    @pytest.fixture(autouse=True)
    def served_larger(self, monkeypatch):
        from test_gsv_served_larger import served_larger
        served_larger(monkeypatch)

    def run_phase(self, monkeypatch, tmp_path, pano_ids, scripted=None, keep=True, dims=None, image_stats=None):
        """The image phase over `pano_ids` in that order: scripted ids answer as scripted, the rest go through the
        real downloaders.download_pano at the fixture's app frame, or at `dims[pano_id]` when given. Returns
        (counts, summary, tripped); `image_stats` is passed through (log.csv field 20's `raised`)."""
        from downloaders import gsv
        from test_gsv_served_larger import APP
        if keep:
            monkeypatch.setattr(gsv, 'KEEP_SERVED_LARGER_ORIGINALS', True)
        scripted = scripted or {}
        dims = dims or {}
        script = scripted_download_pano(scripted)
        real = downloaders.download_pano
        monkeypatch.setattr(DownloadRunner, 'download_pano',
                            lambda storage, info: (script if info['pano_id'] in scripted else real)(storage, info))
        monkeypatch.setattr(DownloadRunner.random, 'shuffle', lambda seq: None)
        summary = {'image_stop': None, 'depth_stop': None}
        tripped = set()
        infos = [{'pano_id': p, 'source': 'gsv', 'width': dims.get(p, APP)[0], 'height': dims.get(p, APP)[1]}
                 for p in pano_ids]
        counts = DownloadRunner.download_panorama_images(str(tmp_path), infos, stop_reasons=summary,
                                                         tripped_sources=tripped, image_stats=image_stats)
        return counts, summary, tripped

    # #243 review N1: with the switch on, a pano Google answers "no imagery" for while an original it cannot copy
    # from sits beside it raises KeptOriginalRetiredError every run. Before the fix that raise was silent (no
    # condition, so the night exited 0) and, ten or more of them, mislabelled as `images-no-success`.
    RETIRED_LINE = 'retired GSV pano(s) beside a kept original no copy can be made from (served-larger-kept condition)'

    def retire(self, monkeypatch, live=()):
        """Google answers "no imagery" for every pano (photometa unavailable, every probe tile black), except the
        ids in `live`, for which photometa reports the fixture's SERVED levels."""
        from downloaders import gsv
        from test_gsv_served_larger import SERVED
        from test_gsv_stitcher import stub_probe
        stub_probe(monkeypatch, -1)
        unavailable = gsv._fetch_image_levels       # stub_probe's own "photometa unavailable" stand-in
        monkeypatch.setattr(gsv, '_fetch_image_levels', lambda pano_id, session: (
            gsv.ImageLevels([tuple(s) for s in SERVED], (512, 512)) if pano_id in live
            else unavailable(pano_id, session)))

    def place_original(self, tmp_path, pano_id):
        """A `<pano_id>.native` at the fixture's NATIVE frame, with no copy; returns its path."""
        from test_gsv_served_larger import stitched_native
        shard_dir = tmp_path / pano_id[:2]
        shard_dir.mkdir(parents=True, exist_ok=True)
        path = shard_dir / (pano_id + '.native')
        stitched_native().save(str(path), 'jpeg')
        return str(path)

    def test_a_retired_pano_beside_an_unusable_original_is_heard_every_run(self, monkeypatch, tmp_path, capsys,
                                                                           caplog):
        """The reviewer's probe: one such pano (the app's record corrected to the original's frame, so no copy
        can be made, and Google has retired the pano), three runs. Each run fails the night through
        `served-larger-kept`, naming the file; it is an answer, not a raise, so field 20 does not count it;
        field 9 does (not ledgered); and nothing is ledgered, so the next run says it again."""
        from test_gsv_served_larger import NATIVE, PANO
        caplog.set_level(logging.WARNING)
        original = self.place_original(tmp_path, PANO)
        self.retire(monkeypatch)

        for night in range(3):
            image_stats = {}
            counts, summary, _ = self.run_phase(monkeypatch, tmp_path, [PANO], dims={PANO: NATIVE},
                                                image_stats=image_stats)

            assert [c['code'] for c in summary['conditions']] == [DownloadRunner.CONDITION_SERVED_LARGER_KEPT], night
            detail = summary['conditions'][0]['detail']
            assert detail == ('1 retired pano(s) beside a kept original no copy can be made from; first: %s.native'
                              % PANO)
            assert image_stats['raised'] == 0, 'log.csv field 20: Google answered, so not a raise'
            assert counts[2] == 1, 'log.csv field 9: not ledgered, so a failure of this run'
            assert 'served_larger_kept' not in summary, 'that count is of kept panos, and none was kept'
            assert not (tmp_path / 'pano_id_log.csv').exists() or PANO not in self.ledger_rows(tmp_path)
            out = capsys.readouterr().out
            assert out.count(self.RETIRED_LINE) == 1
            assert original in out, "the pano's own lines carry the full path"
        assert len([r for r in caplog.records if self.RETIRED_LINE in r.getMessage()]) == 3
        assert not [r for r in caplog.records if 'frame disagreement' in r.getMessage()]

    def test_retired_panos_beside_originals_are_answers_not_images_no_success(self, monkeypatch, tmp_path):
        """Twelve of them and nothing else: before the fix, `images-no-success` ('12 attempts raised, 0
        answered'), whose text points at the network, the store or a bug."""
        from test_gsv_served_larger import NATIVE
        ids = ['retiredPano%02dAAAAAAAAA' % i for i in range(12)]
        for pano_id in ids:
            self.place_original(tmp_path, pano_id)
        self.retire(monkeypatch)
        image_stats = {}

        _, summary, _ = self.run_phase(monkeypatch, tmp_path, ids, dims={p: NATIVE for p in ids},
                                       image_stats=image_stats)

        assert [c['code'] for c in summary['conditions']] == [DownloadRunner.CONDITION_SERVED_LARGER_KEPT]
        assert summary['conditions'][0]['detail'].startswith('12 retired pano(s)')
        assert image_stats['raised'] == 0

    def test_one_retired_answer_clears_images_no_success_like_a_frame_refusal(self, monkeypatch, tmp_path):
        """Counted as an ANSWER, not set aside: the error exists only when Google answered tonight (200s with no
        imagery), so ten network raises beside it are not 'nothing was answered'."""
        from test_gsv_served_larger import NATIVE, PANO
        self.place_original(tmp_path, PANO)
        self.retire(monkeypatch)
        raising = {'raise%02d' % i: RuntimeError('connection reset') for i in range(10)}

        _, summary, _ = self.run_phase(monkeypatch, tmp_path, list(raising) + [PANO], scripted=raising,
                                       dims={PANO: NATIVE})

        assert [c['code'] for c in summary['conditions']] == [DownloadRunner.CONDITION_SERVED_LARGER_KEPT]

    def test_a_kept_pano_and_a_retired_one_share_the_condition_and_both_are_named(self, monkeypatch, tmp_path):
        """One code, recorded once per run with the first detail winning (common.note_condition), so the two
        facts go into ONE detail: noting them separately would drop whichever came second."""
        from test_gsv_served_larger import NATIVE, PANO
        retired = 'retiredPanoBBBBBBBBBBB'
        self.place_original(tmp_path, retired)
        self.retire(monkeypatch, live={PANO})

        _, summary, _ = self.run_phase(monkeypatch, tmp_path, [PANO, retired], dims={retired: NATIVE})

        assert [c['code'] for c in summary['conditions']] == [DownloadRunner.CONDITION_SERVED_LARGER_KEPT]
        detail = summary['conditions'][0]['detail']
        assert detail.startswith('1 pano(s) kept') and PANO in detail
        assert detail.endswith('; 1 retired pano(s) beside a kept original no copy can be made from; first: '
                               '%s.native' % retired), 'whole, under CONDITION_DETAIL_MAX'
        assert summary['served_larger_kept'] == 1

    def test_an_original_that_reads_back_wrong_is_still_a_raise(self, monkeypatch, tmp_path):
        """The OTHER KeptOriginalError - the original just written reads back at another size - is the mount or a
        bug, not Google answering, so it stays an ordinary raise: counted in field 20, no condition of its own."""
        from downloaders import gsv
        image_stats = {}

        _, summary, _ = self.run_phase(
            monkeypatch, tmp_path, ['readBack'],
            {'readBack': gsv.KeptOriginalError('pano readBack: x.native reads back at 1x1, not the 2x1 just written')},
            image_stats=image_stats)

        assert image_stats['raised'] == 1
        assert summary.get('conditions', []) == []

    def ledger_rows(self, tmp_path):
        with open(str(tmp_path / 'pano_id_log.csv'), newline='') as f:
            return {row[0]: row[1:] for row in csv.reader(f) if row and row[0] != 'pano_id'}

    def test_one_kept_pano_is_a_success_a_ledger_row_and_a_condition(self, monkeypatch, tmp_path, capsys, caplog):
        from test_gsv_served_larger import PANO
        caplog.set_level(logging.WARNING)

        counts, summary, _ = self.run_phase(monkeypatch, tmp_path, [PANO, 'okPano'],
                                            {'okPano': downloaders.DownloadResult.success})

        rows = self.ledger_rows(tmp_path)
        assert rows[PANO][0] == '1' and rows[PANO][1], 'a fan-out happened tonight: stamped'
        assert rows['okPano'][0] == '1'
        assert counts[0] == 2, 'log.csv field 7: both are successes'
        assert summary['served_larger_kept'] == 1
        assert [c['code'] for c in summary['conditions']] == [DownloadRunner.CONDITION_SERVED_LARGER_KEPT]
        assert PANO in summary['conditions'][0]['detail']
        assert summary['conditions'][0]['detail'].startswith('1 pano(s) kept')
        assert 'frame_refusals' not in summary
        assert capsys.readouterr().out.count(self.LINE) == 1
        assert len([r for r in caplog.records if self.LINE in r.getMessage()]) == 1
        assert not [r for r in caplog.records if 'frame disagreement' in r.getMessage()]

    def test_a_rebuilt_copy_is_a_skip_with_a_blank_stamp_and_moves_no_breaker(self, monkeypatch, tmp_path):
        """Seeded with a GSV permanent verdict before it and one after, at a limit of two: a skip neither counts
        nor resets #113's streak, so the second verdict trips the breaker - a success would have reset it."""
        from test_gsv_served_larger import PANO, place_native
        monkeypatch.setitem(DownloadRunner.MAX_CONSECUTIVE_PERMANENT_FAILURES, 'gsv', 2)
        place_native(tmp_path)
        failure = downloaders.DownloadResult.failure

        counts, summary, tripped = self.run_phase(
            monkeypatch, tmp_path, ['goneA', PANO, 'goneB', 'lastOk'],
            {'goneA': failure, 'goneB': failure, 'lastOk': downloaders.DownloadResult.success})

        rows = self.ledger_rows(tmp_path)
        assert rows[PANO] == ['1', ''], 'a skip: ledgered 1 with a BLANK fetched_at (no fetch happened)'
        assert counts[0] == 0 and counts[3] == 1, 'field 10 counts it, field 7 does not'
        assert 'gsv' in tripped, "the skip did not reset #113's streak"
        assert 'goneB' not in rows and 'lastOk' not in rows
        assert [c['code'] for c in summary['conditions']] == [DownloadRunner.CONDITION_SERVED_LARGER_KEPT]
        assert summary['served_larger_kept'] == 1

    def test_a_rebuilt_copy_does_not_reset_the_pushback_count(self, monkeypatch, tmp_path):
        """#162's breaker, the same way: two refusals around a rebuild make three in a row and trip it."""
        from test_gsv_served_larger import PANO, place_native
        place_native(tmp_path)
        refused = lambda i: downloaders.gsv.TilePushbackError(429, 0, i)    # noqa: E731

        _, summary, tripped = self.run_phase(
            monkeypatch, tmp_path, ['pushA', PANO, 'pushB', 'pushC', 'lastOk'],
            {'pushA': refused(0), 'pushB': refused(1), 'pushC': refused(2),
             'lastOk': downloaders.DownloadResult.success})

        assert DownloadRunner.GSV_MAX_CONSECUTIVE_PUSHBACK == 3
        assert 'gsv' in tripped and summary['image_stop'] == DownloadRunner.STOP_BLOCKED
        assert 'lastOk' not in self.ledger_rows(tmp_path)

    def test_no_kept_pano_means_no_line_no_key_no_condition(self, monkeypatch, tmp_path, capsys):
        _, summary, _ = self.run_phase(monkeypatch, tmp_path, ['okPano'],
                                       {'okPano': downloaders.DownloadResult.success})

        assert 'served_larger_kept' not in summary
        assert summary.get('conditions', []) == []
        assert self.LINE not in capsys.readouterr().out

    def test_the_count_is_this_phases_own(self, monkeypatch, tmp_path):
        from downloaders import gsv
        from test_gsv_served_larger import PANO
        gsv._served_larger_run.kept = 3
        gsv._served_larger_run.details.extend(['pano earlierA', 'pano earlierB', 'pano earlierC'])

        _, summary, _ = self.run_phase(monkeypatch, tmp_path, [PANO])

        assert summary['served_larger_kept'] == 1
        detail = summary['conditions'][0]['detail']
        assert detail.startswith('1 pano(s) kept') and PANO in detail and 'earlier' not in detail

    def test_run_resets_the_memory(self, monkeypatch):
        from downloaders import gsv
        gsv._served_larger_run.kept = 7
        gsv._served_larger_run.details.append('pano x')
        monkeypatch.setattr(DownloadRunner, '_run_phases', lambda *a, **k: None)

        DownloadRunner.run('sidewalk-test.invalid', '/nowhere', skip_depth=True)

        assert gsv._served_larger_run.kept == 0 and gsv._served_larger_run.details == []

    def test_switch_off_the_same_pano_is_a_frame_refusal_as_before(self, monkeypatch, tmp_path):
        from test_gsv_served_larger import PANO

        _, summary, _ = self.run_phase(monkeypatch, tmp_path, [PANO], keep=False)

        assert summary['frame_refusals'] == 1
        assert [c['code'] for c in summary['conditions']] == [DownloadRunner.CONDITION_FRAME_DISAGREEMENT]
        assert 'served_larger_kept' not in summary
        assert not (tmp_path / 'pano_id_log.csv').exists() or PANO not in self.ledger_rows(tmp_path)


# --- log.csv field 19: the depth corpus size (#43) ---------------------------------------------------------
#
# Field 16 says how many panos the depth phase has resolved and nothing in the row said out of how many, so a
# backfill's progress - and whether a city that reports zero requests still has work - could not be read from
# log.csv at all. The GSV corpus size is known before either phase runs, so it lands on every row that gets
# past the pano-list fetch, crashed or not, and on --skip-depth runs, where it is exactly the number an
# operator needs to see next to five zeros.

class TestTheDepthCorpusSizeReachesLogCsv:

    def test_it_is_the_gsv_pano_count_and_survives_skip_depth(self, monkeypatch, tmp_path):
        """call_main passes --skip-depth: the field is a fact about the input, not a result of the phase."""
        storage, _ = call_main(monkeypatch, tmp_path, GSV_CSV_ROWS)

        fields = last_log_fields(storage)
        assert len(fields) == DownloadRunner.LOG_CSV_FIELD_COUNT
        assert fields[DownloadRunner.DEPTH_ELIGIBLE_FIELD - 1] == str(len(GSV_PANO_IDS))

    def test_only_gsv_panos_count(self, monkeypatch, tmp_path):
        """Depth is GSV-only, so a Mapillary pano in the list is not part of the corpus the field describes."""
        rows = GSV_CSV_ROWS + 'mapillaryPanoId0000001,4096,2048,47.6,-122.3,180.0,0.0,mapillary,True\n'
        monkeypatch.setenv('MAPILLARY_ACCESS_TOKEN', 'MLY|test|token')
        storage, _ = call_main(monkeypatch, tmp_path, rows)

        assert last_log_fields(storage)[DownloadRunner.DEPTH_ELIGIBLE_FIELD - 1] == str(len(GSV_PANO_IDS))

    def test_a_crash_in_the_image_phase_still_records_it(self, monkeypatch, tmp_path):
        """The field is written from the finally, so the row a crash leaves behind keeps the denominator:
        an analyzer reading a crashed night can still tell how much work the city has."""
        storage = tmp_path / 'storage'
        storage.mkdir()
        unappendable_ledger(storage)  # the image phase's append open raises

        with pytest.raises(OSError):
            call_main(monkeypatch, tmp_path, GSV_CSV_ROWS)

        fields = last_log_fields(storage)
        assert len(fields) == DownloadRunner.LOG_CSV_FIELD_COUNT
        assert fields[6:18] == [''] * 12, 'the unfinished phases stay blank'
        assert fields[DownloadRunner.DEPTH_ELIGIBLE_FIELD - 1] == str(len(GSV_PANO_IDS))

    def test_the_field_is_the_last_one(self):
        """Appending is what keeps every existing position - and every existing reader - unmoved. It was the
        last field until #182 appended field 20 after it."""
        assert DownloadRunner.DEPTH_ELIGIBLE_FIELD == DownloadRunner.LOG_CSV_FIELD_COUNT - 1


# --- log.csv field 20: tonight's raised image attempts (#182) ------------------------------------------------
#
# Field 9 is cumulative - seeded from the ledger's downloaded=0 rows - and mixes tonight's permanent verdicts with
# tonight's transient raises, so a steady set of panos failing transiently every night adds the same number every
# night and nothing in the row separates it out (#169 D13). The runner already counts exactly that number for
# `images-no-success` (`raised`); field 20 writes it down. Blank, never 0, when the image phase did not finish.

class TestField20IsTonightsRaisedAttempts:

    def field_20(self, storage):
        fields = last_log_fields(storage)
        assert len(fields) == DownloadRunner.LOG_CSV_FIELD_COUNT
        return fields[DownloadRunner.IMAGE_RAISED_FIELD - 1]

    def test_it_counts_raises_and_not_verdicts_or_skips(self, monkeypatch, tmp_path):
        """The mixture the field exists to separate: field 9 is 2 permanent + 3 transient, field 20 the 3."""
        storage, _ = call_main_scripted(monkeypatch, tmp_path,
                                        scripted_verdicts(raised=3, success=1, failure=2, skipped=1))

        assert last_log_fields(storage)[8] == '5', 'field 9 mixes both kinds - the case under test'
        assert self.field_20(storage) == '3'

    def test_a_frame_disagreement_is_not_a_raise(self, monkeypatch, tmp_path):
        """Unledgered and counted in field 9 like a raise, but it is Google ANSWERING (#74) - the same split
        `images-no-success` makes. The two counts differ in one place only: a photo-host answer about one
        photosphere is a raise here and set aside there (gsv.is_photo_host_answer)."""
        verdicts = {'framePano%03d' % i: downloaders.gsv.FrameDisagreementError('frame disagreement')
                    for i in range(2)}

        storage, _ = call_main_scripted(monkeypatch, tmp_path, verdicts)

        assert last_log_fields(storage)[8] == '2'
        assert self.field_20(storage) == '0'

    def test_a_gsv_push_back_is_a_raise(self, monkeypatch, tmp_path):
        """Google refusing this host (#162) is not an answer about the pano; one refusal does not trip."""
        verdicts = {'refusedPano000': downloaders.gsv.TilePushbackError(429, 0, 0)}

        storage, _ = call_main_scripted(monkeypatch, tmp_path, verdicts)

        assert self.field_20(storage) == '1'

    def test_a_quiet_night_writes_zero_not_blank(self, monkeypatch, tmp_path):
        """The image phase finished and nothing raised: a count, 0 - blank is reserved for "did not finish"."""
        storage, _ = call_main_scripted(monkeypatch, tmp_path, scripted_verdicts(success=2, failure=1))

        assert self.field_20(storage) == '0'

    def test_a_crash_in_the_image_phase_leaves_it_blank(self, monkeypatch, tmp_path):
        """The phase never reached its end, so the count is unknown: blank, while field 19 - known before any
        phase ran - is still written."""
        storage = tmp_path / 'storage'
        storage.mkdir()
        unappendable_ledger(storage)  # the image phase's append open raises

        with pytest.raises(OSError):
            call_main_scripted(monkeypatch, tmp_path, scripted_verdicts(raised=3))

        fields = last_log_fields(storage)
        assert fields[DownloadRunner.DEPTH_ELIGIBLE_FIELD - 1] == '3'
        assert self.field_20(storage) == ''

    def test_a_depth_crash_keeps_it(self, tmp_path, monkeypatch):
        """Like fields 7-12, the image phase's count survives a crash in the phase after it."""
        def image_phase(*args, **kwargs):
            kwargs['image_stats']['raised'] = 7
            return 3, 1, 9, 4, 17

        def depth_boom(*args, **kwargs):
            raise RuntimeError('depth phase exploded')

        monkeypatch.setattr(DownloadRunner, 'download_panorama_images', image_phase)
        monkeypatch.setattr(DownloadRunner.gsv, 'download_depth_maps', depth_boom)
        panos = [{'pano_id': 'testPanoIdAAAAAAAAAAAA', 'source': 'gsv'}]
        with pytest.raises(RuntimeError, match='depth phase exploded'):
            DownloadRunner.run_scraper_and_log_results(str(tmp_path), panos, panos, skip_depth=False)

        assert self.field_20(tmp_path) == '7'

    def test_an_image_phase_that_reported_nothing_leaves_it_blank(self, tmp_path, monkeypatch):
        """The finally writes what the phase reported, never a default: no report, no number."""
        monkeypatch.setattr(DownloadRunner, 'download_panorama_images', lambda *a, **k: (3, 1, 2, 4, 10))
        panos = [{'pano_id': 'testPanoIdAAAAAAAAAAAA', 'source': 'gsv'}]

        DownloadRunner.run_scraper_and_log_results(str(tmp_path), panos, panos, skip_depth=True)

        assert self.field_20(tmp_path) == ''

    def run_stopped(self, monkeypatch, tmp_path, verdicts, minutes_per_attempt=0.0, max_runtime=None):
        """The image phase over `verdicts` in list order, through run_scraper_and_log_results (so the row is the
        real one), each attempt costing `minutes_per_attempt` on a fake monotonic clock. The latch and pace
        files are this test's own, so a trip here cannot put a later test on probation."""
        clock = [1000.0]
        answer = scripted_download_pano(verdicts)

        def slow(storage_path, pano_info):
            clock[0] += minutes_per_attempt * 60.0
            return answer(storage_path, pano_info)

        monkeypatch.setattr(DownloadRunner.time, 'monotonic', lambda: clock[0])
        monkeypatch.setattr(DownloadRunner.random, 'shuffle', lambda seq: None)
        monkeypatch.setattr(DownloadRunner, 'download_pano', slow)
        panos = [{'pano_id': p, 'source': 'gsv'} for p in verdicts]
        stop_reasons = {'image_stop': None, 'depth_stop': None}
        DownloadRunner.run_scraper_and_log_results(
            str(tmp_path), panos, panos, skip_depth=True, max_runtime_minutes=max_runtime,
            depth_block_latch=str(tmp_path / 'latch'), depth_pace_state=str(tmp_path / 'pace'),
            stop_reasons=stop_reasons)
        return stop_reasons

    @staticmethod
    def answered_then(verdicts):
        """One success and one permanent failure ahead of `verdicts`, so on a stopped phase field 20 differs from
        field 9 (which adds the failure) and from the attempt count (which adds both)."""
        out = {'successPano000': downloaders.DownloadResult.success,
               'failurePano000': downloaders.DownloadResult.failure}
        out.update(verdicts)
        return out

    def test_an_image_phase_stopped_on_its_budget_still_writes_it(self, monkeypatch, tmp_path):
        """Slow raises (timeouts) are what fill the image budget, so a budget-stopped phase is where a blank
        field 20 would hide the most. One minute per attempt in a 4-minute budget: a success, a permanent
        failure, two raises, then the stop with three panos left."""
        stop_reasons = self.run_stopped(monkeypatch, tmp_path, self.answered_then(scripted_verdicts(raised=5)),
                                        minutes_per_attempt=1.0, max_runtime=4)

        assert stop_reasons['image_stop'] == DownloadRunner.STOP_MAX_RUNTIME, 'the case under test'
        fields = last_log_fields(tmp_path)
        assert (fields[8], fields[10]) == ('3', '4'), 'field 9 and the attempt count must differ from field 20'
        assert self.field_20(tmp_path) == '2'

    def test_an_image_phase_stopped_by_the_push_back_breaker_still_writes_it(self, monkeypatch, tmp_path):
        """A success, a permanent failure and two network raises, then GSV_MAX_CONSECUTIVE_PUSHBACK refusals trip
        GSV; the panos after the trip are never attempted, so they are not raises. Field 20 is the two network
        raises plus the refusals."""
        refused = downloaders.gsv.TilePushbackError(429, 0, 0)
        limit = DownloadRunner.GSV_MAX_CONSECUTIVE_PUSHBACK
        verdicts = scripted_verdicts(raised=2)
        verdicts.update({'refusedPano%03d' % i: refused for i in range(limit + 2)})

        stop_reasons = self.run_stopped(monkeypatch, tmp_path, self.answered_then(verdicts))

        assert stop_reasons['image_stop'] == DownloadRunner.STOP_BLOCKED, 'the case under test'
        fields = last_log_fields(tmp_path)
        assert (fields[8], fields[10]) == (str(3 + limit), str(4 + limit)), \
            'field 9 and the attempt count must differ from field 20'
        assert self.field_20(tmp_path) == str(2 + limit)

    def test_field_20_is_the_last_one(self):
        """Appended, so no existing position - and no existing reader - moves."""
        assert DownloadRunner.IMAGE_RAISED_FIELD == DownloadRunner.LOG_CSV_FIELD_COUNT
        assert DownloadRunner.DEPTH_ELIGIBLE_FIELD == DownloadRunner.IMAGE_RAISED_FIELD - 1


# --- The evidence row covers the whole run, not just the phases (#49) ------------------------------------------
#
# The row is written from a finally, and a stop only leaves one if it lands inside that finally's try. The
# budget split used to sit in front of it - and it is not instant: count_unresolved_depth reads the city's whole
# depth_log.csv off the store, 1.4M rows on a network mount, which made it the longest window in the run where a
# queue kill (--city-max-runtime) or an operator's stop exited 143 and left no row at all (#187 review, MINOR 2).

def log_rows(storage):
    with open(storage / 'log.csv') as f:
        return [line.split(',') for line in f.read().strip().splitlines()]


class TestAStopBeforeThePhasesStillWritesTheRow:

    def _reserving_main(self, tmp_path, *extra_args):
        """main() with a depth reservation configured, which is the only configuration that reads the ledger
        before the phases. Depth is not skipped, but nothing below lets the run get as far as the depth phase."""
        csv_path = tmp_path / 'panos.csv'
        csv_path.write_text(CSV_HEADER + GSV_CSV_ROWS)
        storage = tmp_path / 'storage'
        DownloadRunner.main(['sidewalk-test.invalid', str(storage), '-c', str(csv_path),
                             '--max-runtime', '10', '--min-depth-runtime', '5', *extra_args])
        return storage

    def test_a_sigterm_while_the_depth_ledger_is_read_writes_one_row(self, monkeypatch, tmp_path):
        """Delivered through the handler main() really installs, so this is the stop an operator sends and not
        a SystemExit the test chose. Every phase field is blank - none of them started, the xml stub included -
        and field 19 is filled, because the corpus size was known before the ledger read began."""
        def stopped_mid_read(storage_location, gsv_panos):
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)

        monkeypatch.setattr(DownloadRunner.gsv, 'count_unresolved_depth', stopped_mid_read)
        monkeypatch.chdir(tmp_path)

        with pytest.raises(SystemExit) as excinfo:
            self._reserving_main(tmp_path)

        assert excinfo.value.code == 143
        rows = log_rows(tmp_path / 'storage')
        assert len(rows) == 1, 'exactly one evidence row, not none and not one per handler'
        fields = rows[0]
        assert len(fields) == DownloadRunner.LOG_CSV_FIELD_COUNT
        assert fields[0] != ''
        assert fields[1:DownloadRunner.DEPTH_ELIGIBLE_FIELD - 1] == [''] * 17, 'blank, not fabricated zeros'
        assert fields[DownloadRunner.DEPTH_ELIGIBLE_FIELD - 1] == str(len(GSV_PANO_IDS))

    def test_a_crash_in_the_budget_split_writes_the_row_and_still_raises(self, monkeypatch, tmp_path):
        """The ordinary-exception twin. This used to go through the REAL count_unresolved_depth with a field past
        csv's field_size_limit, which raised csv.Error; since #189 that ledger reads as no backlog (the depth
        phase sits the run out), so no known ledger damage crashes the split any more and the crash here is a
        stand-in. Before the try moved, a crash there exited 1 with no row. It must fail the run loudly AND leave
        the row - the two halves of #49 that a stop and a crash share - and a direct caller's stop reasons must
        already be seeded when it does."""
        class SplitCrash(Exception):
            pass

        def crashed(storage_location, gsv_panos):
            raise SplitCrash('a bug in the budget split')

        monkeypatch.setattr(DownloadRunner.gsv, 'count_unresolved_depth', crashed)
        storage = tmp_path / 'storage'
        storage.mkdir()
        stop_reasons = {}

        with pytest.raises(SplitCrash):
            DownloadRunner.run_scraper_and_log_results(str(storage), gsv_pano_infos(), gsv_pano_infos(), False,
                                                       max_runtime_minutes=10, min_depth_runtime=5,
                                                       stop_reasons=stop_reasons)

        rows = log_rows(storage)
        assert len(rows) == 1
        assert rows[0][1:DownloadRunner.DEPTH_ELIGIBLE_FIELD - 1] == [''] * 17
        assert rows[0][DownloadRunner.DEPTH_ELIGIBLE_FIELD - 1] == str(len(GSV_PANO_IDS))
        assert stop_reasons == {'image_stop': None, 'depth_stop': None}, 'seeded before the split can stop'

    def test_a_stop_as_the_drift_row_lands_does_not_write_a_second(self, monkeypatch, tmp_path):
        """The drift stop writes its row AFTER the fetch handler's try, and that placement is the whole guard: a
        stop landing once the row is appended (closing the file on a slow mount, say) must propagate, not reach
        the fetch handler, which would append a second timestamp-only row for the same run."""
        real_write = DownloadRunner.write_log_csv_row
        calls = []

        def stopped_after_appending(storage_location, fields):
            real_write(storage_location, fields)
            calls.append(fields)
            if len(calls) == 1:
                raise SystemExit(143)

        monkeypatch.setattr(DownloadRunner, 'write_log_csv_row', stopped_after_appending)
        # The records carry no frame, so each asks photometa (#184) and then the probe: answer both "gone" here,
        # not from Google (#222 step 2: found by conftest._no_network).
        from test_gsv_stitcher import stub_photometa, stub_probe
        stub_probe(monkeypatch, pick_zoom=-1)
        stub_photometa(monkeypatch, gone=True)
        records = [{'pano_id': 'gsvPano%04d' % i, 'source': 'gsv', 'has_labels': True} for i in range(5)]
        monkeypatch.setattr(DownloadRunner, 'fetch_pano_ids_csv', lambda path, conditions=None: [dict(r) for r in records])
        csv_path = tmp_path / 'panos.csv'
        csv_path.write_text(CSV_HEADER)
        storage = tmp_path / 'storage'
        monkeypatch.chdir(tmp_path)

        with pytest.raises(SystemExit):
            DownloadRunner.main(['sidewalk-test.invalid', str(storage), '-c', str(csv_path), '--skip-depth'])

        assert len(log_rows(storage)) == 1, 'one row for one run, however the stop lands'

    def test_a_stop_before_the_corpus_is_counted_leaves_field_19_blank(self, tmp_path):
        """Field 19 is a count, so a row that never learned it must say so with a blank - a 0 would read as
        "this city has no GSV panos", which is a claim about the city, not about the stop."""
        class StoppedWhileCounted:
            def __iter__(self):
                raise SystemExit(143)

        storage = tmp_path / 'storage'
        storage.mkdir()

        with pytest.raises(SystemExit):
            DownloadRunner.run_scraper_and_log_results(str(storage), [], StoppedWhileCounted(), False)

        rows = log_rows(storage)
        assert len(rows) == 1
        assert len(rows[0]) == DownloadRunner.LOG_CSV_FIELD_COUNT
        assert rows[0][0] != ''
        assert rows[0][1:] == [''] * 19

    def test_a_stop_after_the_fetch_but_before_the_scrape_writes_a_timestamp_row(self, monkeypatch, tmp_path):
        """The same gap one function up: between the pano-list fetch's own crash handler and the call into
        run_scraper_and_log_results, _run_phases reads the store's ledgers to judge an empty list. That read
        is on the store too, so a stop inside it must leave the fetch-failure row, not nothing."""
        def stopped(storage_location):
            raise SystemExit(143)

        monkeypatch.setattr(DownloadRunner, '_store_has_history', stopped)
        csv_path = tmp_path / 'panos.csv'
        csv_path.write_text(CSV_HEADER)  # an empty list is what sends _run_phases to the ledgers
        storage = tmp_path / 'storage'
        monkeypatch.chdir(tmp_path)

        with pytest.raises(SystemExit):
            DownloadRunner.main(['sidewalk-test.invalid', str(storage), '-c', str(csv_path), '--skip-depth'])

        rows = log_rows(storage)
        assert len(rows) == 1
        assert len(rows[0]) == DownloadRunner.LOG_CSV_FIELD_COUNT
        assert rows[0][0] != ''
        assert rows[0][1:] == [''] * 19


class TestADamagedDepthLedgerDoesNotCostTheImagePhase:
    """#189: a depth_log.csv field past csv.field_size_limit() raised csv.Error out of count_unresolved_depth -
    the budget split, before either phase - so one bad line cost the whole night, images included, every night
    until someone edited the file. The depth phase now sits the run out under depth-ledger-unusable and the
    image phase runs as if the ledger were healthy."""

    def test_the_night_runs_images_and_writes_one_full_row(self, monkeypatch, tmp_path, fake_streetview):
        csv_path = tmp_path / 'panos.csv'
        csv_path.write_text(CSV_HEADER + GSV_CSV_ROWS)
        storage = tmp_path / 'storage'
        storage.mkdir()
        (storage / DownloadRunner.gsv.DEPTH_LOG_FILENAME).write_bytes(
            b'pano_id,status\n' + b'x' * (csv.field_size_limit() + 1) + b',saved\n')
        calls = []
        monkeypatch.setattr(DownloadRunner, 'download_pano', recording_download_pano(calls))

        def no_request(*args, **kwargs):
            raise AssertionError('an unusable ledger must sit the depth phase out at zero requests')

        fake_streetview.find_panorama_by_id = no_request
        monkeypatch.chdir(tmp_path)

        code = DownloadRunner.main(['sidewalk-test.invalid', str(storage), '-c', str(csv_path),
                                    '--max-runtime', '10', '--min-depth-runtime', '1',
                                    '--run-summary-file', str(tmp_path / 'summary.json')])

        assert sorted(calls) == sorted(GSV_PANO_IDS)
        rows = log_rows(storage)
        assert len(rows) == 1
        fields = rows[0]
        assert len(fields) == DownloadRunner.LOG_CSV_FIELD_COUNT
        assert all(f != '' for f in fields[6:11]), 'the image phase finished and filled its fields'
        assert fields[6] == str(len(GSV_PANO_IDS))
        assert fields[12:16] == ['0'] * 4
        assert summary_codes(tmp_path) == [DownloadRunner.gsv.DEPTH_CONDITION_LEDGER]
        # The condition is what fails the night (the queue reads the summary); the exit code itself is the
        # image phase's, which had nothing to complain about.
        assert code == 0

    def test_an_empty_list_over_a_ledger_with_a_bad_byte_still_judges_history(self, tmp_path):
        """_store_has_history reads both ledgers' first two lines on the empty-list path. UnicodeDecodeError is a
        ValueError, so with the platform default encoding one bad byte there raised out of _run_phases - exit 1,
        no image phase - instead of answering the question."""
        storage = tmp_path / 'storage'
        storage.mkdir()
        (storage / DownloadRunner.gsv.DEPTH_LOG_FILENAME).write_bytes(b'pano_id,status\r\naa\x81a,saved\r\n')

        assert DownloadRunner._store_has_history(str(storage)) is True

    def test_a_bad_byte_in_the_image_ledger_is_history_too(self, tmp_path):
        storage = tmp_path / 'storage'
        storage.mkdir()
        (storage / 'pano_id_log.csv').write_bytes(b'pano_id,downloaded,fetched_at\r\naa\x81a,1,\r\n')

        assert DownloadRunner._store_has_history(str(storage)) is True


class TestADamagedImageLedger:
    """#203, the image-ledger twin of #189. progress_check read pano_id_log.csv with the platform encoding, csv's
    default quoting and no NUL handling, and ImageLedger called it with no guard before the image loop - so one
    undecodable byte, one NUL (on Python 3.10), a stray quote grown past the field limit or an
    over-long field ended the night, every night until someone hand-edited the file. The first four now cost one
    row each; the fifth sits the image phase out under `image-ledger-unusable`, leaving the file untouched.

    `\\x81` is the bad byte because it is undefined in cp1252 AND invalid UTF-8, so the tests discriminate on a
    Windows box as well as on CI."""

    HEADER = b'pano_id,downloaded,fetched_at\n'
    STAMP = b'2026-09-10 11:04:05.123456-07:00'

    def ledger(self, tmp_path, body):
        path = tmp_path / 'pano_id_log.csv'
        path.write_bytes(self.HEADER + body)
        return str(path)

    def overlong(self, tmp_path):
        """A ledger csv cannot parse: a run of junk longer than the field-size limit, with no line break."""
        storage = tmp_path / 'storage'
        storage.mkdir(exist_ok=True)
        (storage / 'pano_id_log.csv').write_bytes(
            self.HEADER + b'gsvPanoIdZZZZZZZZZZZZZ,0,\n' + b'x' * (csv.field_size_limit() + 1) + b',1,\n')
        return storage

    def test_a_healthy_mixed_width_ledger_reads_unchanged(self, tmp_path):
        """Both legal widths (docs/ops.md#fetched_at-and-the-two-row-widths), both headers, a blank stamp (the
        skipped verdict) and the three id shapes: what the reader returned before #203 it still returns."""
        path = tmp_path / 'pano_id_log.csv'
        path.write_bytes(b'pano_id,downloaded\n'
                         b'old-gsv_Id,1\n'
                         b'123456789012,0\n'
                         b'pano_id,downloaded,fetched_at\n'
                         b'0b5ad5a2-6d5c-4b7a-9a3e-2f1c0d9e8b7a,1,' + self.STAMP + b'\n'
                         b'skippedOne,1,\n'
                         b'newFailure,0,' + self.STAMP + b'\n')

        ledgered, total, success, failure = DownloadRunner.progress_check(str(path))

        assert ledgered == {'old-gsv_Id', '123456789012', '0b5ad5a2-6d5c-4b7a-9a3e-2f1c0d9e8b7a', 'skippedOne',
                            'newFailure'}
        assert (total, success, failure) == (5, 3, 2)

    def test_an_undecodable_byte_costs_its_row_only(self, tmp_path):
        path = self.ledger(tmp_path, b'aa0001,1,\naa\x81002,0,\naa0003,0,' + self.STAMP + b'\n')

        ledgered, total, success, failure = DownloadRunner.progress_check(path)

        assert {'aa0001', 'aa0003'} <= ledgered
        assert 'aa�002' in ledgered, 'the damaged id matches no pano, so that one pano is re-attempted'
        assert (total, success, failure) == (3, 1, 2)

    def test_a_nul_costs_its_row_only_under_python_3_10_csv(self, tmp_path, csv_refuses_nul):
        """A zero-filled tail and a NUL-tailed torn row. On 3.10 csv raises `line contains NUL`, which was the
        crash; csv_refuses_nul gives every interpreter that answer, so this fails off CI too without the strip."""
        path = self.ledger(tmp_path, b'aa0001,1,\naa0002\0\0\0\n\0\0\0\0\naa0003,0,\n')

        ledgered, total, success, failure = DownloadRunner.progress_check(path)

        assert ledgered == {'aa0001', 'aa0003'}
        assert (total, success, failure) == (2, 1, 1)

    def test_a_nul_costs_its_row_only_on_this_interpreter(self, tmp_path):
        """No emulation: discriminates on Python 3.10 only, where the NUL is real."""
        path = self.ledger(tmp_path, b'aa0001,1,\n\0\0\0\0\naa0003,0,\n')

        assert DownloadRunner.progress_check(path)[0] == {'aa0001', 'aa0003'}

    def test_a_stray_quote_is_literal_and_the_rows_after_it_are_read(self, tmp_path):
        """Under csv's default quoting `"aa0001` opened a field that swallowed every later row: the read returned
        {} here, so every pano after the quote - permanent 0 verdicts included - went back to the provider."""
        path = self.ledger(tmp_path, b'"aa0001,1,\naa0002,1,\naa0003,0,' + self.STAMP + b'\naa0004,0\n')

        ledgered, total, success, failure = DownloadRunner.progress_check(path)

        assert ledgered == {'"aa0001', 'aa0002', 'aa0003', 'aa0004'}
        assert (total, success, failure) == (4, 2, 2)

    def test_an_overlong_field_still_raises(self, tmp_path):
        """The degradation lives in the callers (_read_image_ledger): a partial set from the reader would make
        every pano after the bad line look unattempted."""
        storage = self.overlong(tmp_path)

        with pytest.raises(csv.Error):
            DownloadRunner.progress_check(str(storage / 'pano_id_log.csv'))

    @pytest.mark.parametrize('damage', ['overlong', 'unreadable'])
    def test_the_image_phase_sits_the_run_out_at_zero_attempts(self, monkeypatch, tmp_path, capsys, caplog,
                                                                damage):
        """Both arms of IMAGE_LEDGER_UNUSABLE_ERRORS: csv.Error, and an OSError (a directory where the file
        should be - IsADirectoryError on Linux, PermissionError on Windows)."""
        if damage == 'overlong':
            storage = self.overlong(tmp_path)
        else:
            storage = tmp_path / 'storage'
            (storage / 'pano_id_log.csv').mkdir(parents=True)
        calls = []
        monkeypatch.setattr(DownloadRunner, 'download_pano', recording_download_pano(calls))
        stop_reasons, image_stats = {'image_stop': None, 'depth_stop': None}, {}

        with caplog.at_level(logging.ERROR):
            result = DownloadRunner.download_panorama_images(str(storage), gsv_pano_infos(),
                                                             stop_reasons=stop_reasons, image_stats=image_stats)

        assert result is None
        assert calls == []
        assert stop_reasons['image_stop'] is None, 'D3: the depth phase leaves depth_stop alone on its twin exit'
        assert [c['code'] for c in stop_reasons['conditions']] == [DownloadRunner.CONDITION_IMAGE_LEDGER]
        assert stop_reasons['conditions'][0]['detail'].startswith('cannot read ')
        assert image_stats == {}, 'field 20 stays blank: the phase never finished'
        assert 'IMAGEDOWNLOAD: WARNING - cannot read the image ledger' in capsys.readouterr().out
        assert any('Cannot read' in r.getMessage() and 'skipping the image phase' in r.getMessage()
                   for r in caplog.records if r.levelno == logging.ERROR)

    def test_the_unusable_ledger_is_never_touched(self, monkeypatch, tmp_path):
        storage = self.overlong(tmp_path)
        before = (storage / 'pano_id_log.csv').read_bytes()
        monkeypatch.setattr(DownloadRunner, 'download_pano', recording_download_pano([]))

        DownloadRunner.download_panorama_images(str(storage), gsv_pano_infos())

        assert (storage / 'pano_id_log.csv').read_bytes() == before
        assert sorted(os.listdir(storage)) == ['pano_id_log.csv']

    def test_through_main_the_night_writes_blank_image_fields_and_still_runs_depth(self, monkeypatch, tmp_path,
                                                                                    fake_streetview, capsys):
        """The whole run: exit 0 (the condition is what fails the night, through scrape_queue), one full-width
        row with fields 7-11 BLANK - never zeros, which would read as an image corpus of 0 and a drop in prior
        failures - the timestamp and field 19 present, field 20 blank, the depth phase run over its own ledger,
        the condition in the run summary, both channels carrying the warning, and the store as it was."""
        storage = self.overlong(tmp_path)
        # A fully resolved depth ledger: the depth phase runs, skips all three, and makes no request.
        (storage / DownloadRunner.gsv.DEPTH_LOG_FILENAME).write_bytes(
            b'pano_id,status\r\n' + b''.join(b'%s,unavailable\r\n' % p.encode() for p in GSV_PANO_IDS))
        snapshot = {name: (storage / name).read_bytes() for name in os.listdir(storage)}
        csv_path = tmp_path / 'panos.csv'
        csv_path.write_text(CSV_HEADER + GSV_CSV_ROWS)
        calls = []
        monkeypatch.setattr(DownloadRunner, 'download_pano', recording_download_pano(calls))

        def no_request(*args, **kwargs):
            raise AssertionError('every pano is resolved in the depth ledger')

        fake_streetview.find_panorama_by_id = no_request
        monkeypatch.chdir(tmp_path)

        code = DownloadRunner.main(['sidewalk-test.invalid', str(storage), '-c', str(csv_path),
                                    '--run-summary-file', str(tmp_path / 'summary.json')])

        assert code == 0
        assert calls == []
        rows = log_rows(storage)
        assert len(rows) == 1
        fields = rows[0]
        assert len(fields) == DownloadRunner.LOG_CSV_FIELD_COUNT
        assert datetime.fromisoformat(fields[0]).tzinfo is not None
        assert fields[4] == str(len(GSV_PANO_IDS)), 'the XML stub is written before the image phase'
        assert fields[6:11] == [''] * 5
        assert fields[11] != '', 'field 12, the phase duration: it did end, at once'
        assert fields[12:16] == ['0', '0', str(len(GSV_PANO_IDS)), str(len(GSV_PANO_IDS))], 'the depth phase ran'
        assert fields[DownloadRunner.DEPTH_ELIGIBLE_FIELD - 1] == str(len(GSV_PANO_IDS))
        assert fields[DownloadRunner.IMAGE_RAISED_FIELD - 1] == ''
        with open(tmp_path / 'summary.json') as f:
            summary = json.load(f)
        assert [c['code'] for c in summary['conditions']] == ['image-ledger-unusable']
        assert 'field larger than field limit' in summary['conditions'][0]['detail']
        assert summary['image_stop'] is None
        assert 'IMAGEDOWNLOAD: WARNING - cannot read the image ledger' in capsys.readouterr().out
        assert 'skipping the image phase' in (storage / 'scrape.log').read_text(encoding='utf-8')
        after = {name: (storage / name).read_bytes() for name in os.listdir(storage)
                 if name != 'log.csv' and not name.startswith('scrape.log')}
        assert after == snapshot


class TestField5IsTheImageListsLength:
    """Fields 2-5 are the stub of an XML-metadata endpoint that died in 2022, which makes "write zeros" look like
    a harmless cleanup. It is not: field 5 is len(image_pano_infos), and log_analyzer's rule 3 (#163) reads it
    as the image-eligible corpus - its growth, and field 5 minus field 11, are the rule's only evidence that
    there was work. Zeros there would make a starved image phase silent for ever. The subprocess tests above
    only ever see it as 0, with every pano filtered out."""

    def test_it_counts_the_panos_the_image_phase_was_given(self, monkeypatch, tmp_path):
        """One unlabelled GSV pano beside three labelled ones: without --all-panos the image list is 3 and the
        depth corpus (field 19) is 4, so the field cannot be either the whole list or a constant."""
        rows = GSV_CSV_ROWS + 'gsvPanoIdUnlabelledDDDD,16384,8192,47.6,-122.3,180.0,0.0,gsv,False\n'
        storage, _ = call_main(monkeypatch, tmp_path, rows)

        fields = last_log_fields(storage)
        assert fields[3] == fields[4] == str(len(GSV_PANO_IDS))
        assert fields[DownloadRunner.DEPTH_ELIGIBLE_FIELD - 1] == str(len(GSV_PANO_IDS) + 1)

    def test_all_panos_widens_it(self, monkeypatch, tmp_path):
        rows = GSV_CSV_ROWS + 'gsvPanoIdUnlabelledDDDD,16384,8192,47.6,-122.3,180.0,0.0,gsv,False\n'
        storage, _ = call_main(monkeypatch, tmp_path, rows, '--all-panos')

        assert last_log_fields(storage)[4] == str(len(GSV_PANO_IDS) + 1)


# --- Store mode: --from-store CITY_ID (#30) -------------------------------------------------------------------
#
# Driven in-process through main() against the fake `sftp -b -` in tests/test_store_sftp.py, which reads a local
# directory tree as the "remote" store. download_pano and the depth phase are replaced with stand-ins that FAIL
# the test if called: store mode must never contact Google, Mapillary or Panoramax, so a routing mistake shows up
# as an AssertionError here rather than as a request nobody sees.

from test_store_sftp import (  # noqa: E402  (a sibling test module: the fake and its fixtures have one home)
    CITY as STORE_CITY, HOST as STORE_HOST, USER as STORE_USER, FAKE_SFTP_SCRIPT, make_remote, sessions,
    small_jpeg as store_jpeg, small_npz as store_npz, write_fake_sftp)
from downloaders import store_sftp  # noqa: E402
import re  # noqa: E402

STORE_IDS = ['storePanoAAAAAAAAAAAAA', 'storePanoBBBBBBBBBBBBB', 'storePanoCCCCCCCCCCCCC']


def store_csv_rows(ids=STORE_IDS, source='gsv'):
    return ''.join('%s,16384,8192,47.6,-122.3,180.0,0.0,%s,True\n' % (p, source) for p in ids)


def contacted_a_provider(*args, **kwargs):
    raise AssertionError('store mode contacted an imagery provider')


class StoreRun:
    """One in-process main() in store mode, against a fake store under tmp_path/remote."""

    def __init__(self, monkeypatch, tmp_path, remote_files):
        self.monkeypatch, self.tmp_path = monkeypatch, tmp_path
        self.record = write_fake_sftp(tmp_path, monkeypatch)
        self.base = make_remote(tmp_path, remote_files)
        self.storage = tmp_path / 'storage'
        self.key = str(tmp_path / 'keys' / 'id_ed25519')
        monkeypatch.setenv('PS_SFTP_HOST', STORE_HOST)
        monkeypatch.setenv('PS_SFTP_BASE', self.base)
        monkeypatch.setenv('PS_SFTP_USER', STORE_USER)
        monkeypatch.setenv('PS_SFTP_KEY', self.key)
        monkeypatch.delenv('PS_SFTP_PORT', raising=False)
        monkeypatch.setattr(DownloadRunner, 'download_pano', contacted_a_provider)
        monkeypatch.setattr(DownloadRunner.gsv, 'download_depth_maps', contacted_a_provider)
        monkeypatch.setattr(DownloadRunner.gsv, 'count_unresolved_depth', contacted_a_provider)
        monkeypatch.chdir(tmp_path)

    def add_remote(self, name, data):
        path = os.path.join(self.base, STORE_CITY, name[:2], name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'wb') as f:
            f.write(data)

    def main(self, csv_rows, *extra):
        csv_path = self.tmp_path / 'panos.csv'
        csv_path.write_text(CSV_HEADER + csv_rows)
        return DownloadRunner.main(['sidewalk-test.invalid', str(self.storage), '-c', str(csv_path),
                                    '--from-store', STORE_CITY, *extra])

    def fields(self):
        return last_log_fields(self.storage)

    def get_lines(self):
        return [line for s in sessions(self.record) for line in s['batch'].splitlines() if 'get ' in line]


def jpgs(ids=STORE_IDS):
    return {p + '.jpg': store_jpeg() for p in ids}


class TestStoreMode:
    def test_pulls_from_the_store_and_never_calls_a_downloader(self, monkeypatch, tmp_path):
        run = StoreRun(monkeypatch, tmp_path, jpgs())
        assert run.main(store_csv_rows()) == 0
        for p in STORE_IDS:
            assert (run.storage / p[:2] / (p + '.jpg')).read_bytes() == (tmp_path / 'remote' / 'panos' / STORE_CITY
                                                                        / p[:2] / (p + '.jpg')).read_bytes()
        assert ledger_verdict_rows(run.storage) == sorted('%s,1' % p for p in STORE_IDS)

    def test_a_pulled_row_has_a_blank_fetched_at(self, monkeypatch, tmp_path):
        """The provider was not contacted tonight and the pull does not know when it was: blank = unknown,
        the rule docs/ops.md gives a store assembled by copy."""
        run = StoreRun(monkeypatch, tmp_path, jpgs(STORE_IDS[:1]))
        run.main(store_csv_rows(STORE_IDS[:1]))
        rows = (run.storage / 'pano_id_log.csv').read_text().splitlines()
        assert rows == ['pano_id,downloaded,fetched_at', '%s,1,' % STORE_IDS[0]]

    def test_absent_on_the_store_is_counted_failed_and_not_ledgered(self, monkeypatch, tmp_path):
        run = StoreRun(monkeypatch, tmp_path, jpgs([STORE_IDS[0], STORE_IDS[2]]))
        assert run.main(store_csv_rows()) == 0
        fields = run.fields()
        assert fields[6:11] == ['2', '0', '1', '0', '3']
        assert ledger_verdict_rows(run.storage) == sorted('%s,1' % p for p in (STORE_IDS[0], STORE_IDS[2]))

        # The scrape adds it tomorrow; the next pull picks it up, because nothing wrote it off.
        run.add_remote(STORE_IDS[1] + '.jpg', store_jpeg())
        assert run.main(store_csv_rows()) == 0
        assert ledger_verdict_rows(run.storage) == sorted('%s,1' % p for p in STORE_IDS)
        assert (run.storage / STORE_IDS[1][:2] / (STORE_IDS[1] + '.jpg')).exists()

    def test_a_truncated_pull_leaves_no_resume_marker_and_retries_next_run(self, monkeypatch, tmp_path):
        run = StoreRun(monkeypatch, tmp_path, jpgs(STORE_IDS[:1]))
        monkeypatch.setenv('FAKE_SFTP_TRUNCATE', STORE_IDS[0] + '.jpg')
        run.main(store_csv_rows(STORE_IDS[:1]))
        final = run.storage / STORE_IDS[0][:2] / (STORE_IDS[0] + '.jpg')
        assert not final.exists() and not (run.storage / STORE_IDS[0][:2] / (STORE_IDS[0] + '.jpg.part')).exists()
        assert ledger_verdict_rows(run.storage) == []
        assert run.fields()[8] == '1'

        monkeypatch.delenv('FAKE_SFTP_TRUNCATE')
        run.main(store_csv_rows(STORE_IDS[:1]))
        assert final.exists()
        assert ledger_verdict_rows(run.storage) == ['%s,1' % STORE_IDS[0]]

    def test_a_local_pano_is_skipped_and_ledgered_like_the_scrape(self, monkeypatch, tmp_path):
        run = StoreRun(monkeypatch, tmp_path, jpgs())
        for p in STORE_IDS:
            (run.storage / p[:2]).mkdir(parents=True, exist_ok=True)
            (run.storage / p[:2] / (p + '.jpg')).write_bytes(store_jpeg())
        assert run.main(store_csv_rows()) == 0
        assert run.fields()[6:11] == ['0', '0', '0', '3', '3']
        assert ledger_verdict_rows(run.storage) == sorted('%s,1' % p for p in STORE_IDS)
        assert sessions(run.record) == [], 'an already-complete store must cost zero sessions'

    def test_the_local_ledger_gates_the_next_run(self, monkeypatch, tmp_path):
        run = StoreRun(monkeypatch, tmp_path, jpgs())
        run.main(store_csv_rows())
        opened = len(sessions(run.record))
        run.main(store_csv_rows())
        assert len(sessions(run.record)) == opened
        # prior counters are seeded exactly as the image loop seeds them
        assert run.fields()[6:11] == ['0', '0', '0', '3', '3']

    def test_candidates_are_shuffled_before_chunking(self, monkeypatch, tmp_path):
        run = StoreRun(monkeypatch, tmp_path, jpgs())
        monkeypatch.setattr(store_sftp, 'BATCH_SIZE', 1)
        monkeypatch.setattr(DownloadRunner.random, 'shuffle', lambda seq: seq.reverse())
        run.main(store_csv_rows())
        order = [re.search(r'/(\w+)\.jpg"', line).group(1) for line in run.get_lines()]
        assert order == list(reversed(STORE_IDS))

    def test_batches_are_bounded_by_batch_size(self, monkeypatch, tmp_path):
        ids = ['storePano%sAAAAAAAAAAAA' % c for c in 'VWXYZ']
        run = StoreRun(monkeypatch, tmp_path, jpgs(ids))
        monkeypatch.setattr(store_sftp, 'BATCH_SIZE', 2)
        run.main(store_csv_rows(ids))
        assert [len(s['batch'].splitlines()) - 1 for s in sessions(run.record)] == [2, 2, 1]
        assert run.fields()[6] == '5'

    def test_max_runtime_is_checked_between_batches(self, monkeypatch, tmp_path, capsys):
        run = StoreRun(monkeypatch, tmp_path, jpgs())
        monkeypatch.setattr(store_sftp, 'BATCH_SIZE', 1)
        # One simulated minute per session the fake has recorded.
        monkeypatch.setattr(DownloadRunner.time, 'monotonic', lambda: 60.0 * len(sessions(run.record)))
        summary = tmp_path / 'summary.json'
        run.main(store_csv_rows(), '--max-runtime', '1.5', '--run-summary-file', str(summary))
        assert len(sessions(run.record)) == 2
        assert run.fields()[6] == '2'
        assert 'STOREPULL: Max runtime of 1.5 minutes reached' in capsys.readouterr().out
        assert json.loads(summary.read_text())['image_stop'] == DownloadRunner.STOP_MAX_RUNTIME

    def test_a_pull_that_finishes_inside_the_budget_reports_no_stop(self, monkeypatch, tmp_path):
        run = StoreRun(monkeypatch, tmp_path, jpgs())
        summary = tmp_path / 'summary.json'
        run.main(store_csv_rows(), '--max-runtime', '600', '--run-summary-file', str(summary))
        assert json.loads(summary.read_text()) == {'image_stop': None, 'depth_stop': None, 'conditions': []}

    def test_the_depth_phase_is_skipped(self, monkeypatch, tmp_path):
        run = StoreRun(monkeypatch, tmp_path, jpgs())
        assert run.main(store_csv_rows()) == 0
        assert run.fields()[12:16] == ['0', '0', '0', '0']
        assert not (run.storage / 'depth_log.csv').exists()
        assert not any('.depth.npz' in line for line in run.get_lines())

    def test_with_depth_pulls_npz_and_writes_no_depth_ledger_row(self, monkeypatch, tmp_path):
        gsv_id, mly_id = STORE_IDS[0], '123456789012345'
        files = {gsv_id + '.jpg': store_jpeg(), gsv_id + '.depth.npz': store_npz(), mly_id + '.jpg': store_jpeg()}
        run = StoreRun(monkeypatch, tmp_path, files)
        monkeypatch.delenv(downloaders.mapillary.TOKEN_ENV_VAR, raising=False)
        rows = store_csv_rows([gsv_id]) + store_csv_rows([mly_id], source='mapillary')
        assert run.main(rows, '--with-depth') == 0
        assert (run.storage / gsv_id[:2] / (gsv_id + '.depth.npz')).exists()
        assert not (run.storage / 'depth_log.csv').exists()
        assert run.fields()[12:16] == ['1', '0', '0', '1']
        assert not any(mly_id + '.depth.npz' in line for line in run.get_lines())
        # the corpus-size field still counts the GSV panos, as it does in every run
        assert run.fields()[DownloadRunner.DEPTH_ELIGIBLE_FIELD - 1] == '1'

    def test_with_depth_covers_panos_already_local(self, monkeypatch, tmp_path):
        """Depth is the full GSV corpus, not tonight's image candidates: a re-run with --with-depth after an
        image-only pull must still fetch the artifacts."""
        pano = STORE_IDS[0]
        run = StoreRun(monkeypatch, tmp_path, {pano + '.jpg': store_jpeg(), pano + '.depth.npz': store_npz()})
        run.main(store_csv_rows([pano]))
        assert not (run.storage / pano[:2] / (pano + '.depth.npz')).exists()
        run.main(store_csv_rows([pano]), '--with-depth')
        assert (run.storage / pano[:2] / (pano + '.depth.npz')).exists()
        assert run.fields()[6:11] == ['0', '0', '0', '1', '1']

    def test_with_depth_skips_an_artifact_already_local(self, monkeypatch, tmp_path):
        pano = STORE_IDS[0]
        run = StoreRun(monkeypatch, tmp_path, {pano + '.jpg': store_jpeg(), pano + '.depth.npz': store_npz()})
        run.main(store_csv_rows([pano]), '--with-depth')
        opened = len(sessions(run.record))
        run.main(store_csv_rows([pano]), '--with-depth')
        assert len(sessions(run.record)) == opened
        assert run.fields()[12:16] == ['0', '0', '1', '1']

    def test_with_depth_absent_artifact_is_counted_in_field_14_and_unledgered(self, monkeypatch, tmp_path):
        run = StoreRun(monkeypatch, tmp_path, jpgs(STORE_IDS[:1]))
        run.main(store_csv_rows(STORE_IDS[:1]), '--with-depth')
        assert run.fields()[12:16] == ['0', '1', '0', '1']
        assert not (run.storage / 'depth_log.csv').exists()

    def test_with_depth_is_not_narrowed_by_the_image_selection(self, monkeypatch, tmp_path):
        """An unlabelled pano gets no image without --all-panos, but its depth artifact is still pulled -
        the depth phase's own view of the corpus."""
        pano = STORE_IDS[0]
        run = StoreRun(monkeypatch, tmp_path, {pano + '.jpg': store_jpeg(), pano + '.depth.npz': store_npz()})
        run.main(store_csv_rows([pano]).replace(',True', ',False'), '--with-depth')
        assert not (run.storage / pano[:2] / (pano + '.jpg')).exists()
        assert (run.storage / pano[:2] / (pano + '.depth.npz')).exists()

    def test_mapillary_panos_are_pulled_without_a_token_and_without_the_token_warning(self, monkeypatch, tmp_path,
                                                                                      capsys, caplog):
        mly_id = '123456789012345'
        run = StoreRun(monkeypatch, tmp_path, jpgs([mly_id]))
        monkeypatch.delenv(downloaders.mapillary.TOKEN_ENV_VAR, raising=False)
        with caplog.at_level(logging.WARNING):
            assert run.main(store_csv_rows([mly_id], source='mapillary')) == 0
        assert (run.storage / mly_id[:2] / (mly_id + '.jpg')).exists()
        assert 'Mapillary panos skipped' not in capsys.readouterr().out
        assert 'Mapillary panos skipped' not in caplog.text

    def test_unknown_sources_are_still_dropped_with_the_warning(self, monkeypatch, tmp_path, capsys):
        run = StoreRun(monkeypatch, tmp_path, jpgs())
        run.main(store_csv_rows(STORE_IDS[:1], source='infra3d'))
        assert "unsupported source 'infra3d' skipped" in capsys.readouterr().out
        assert sessions(run.record) == []

    def test_an_id_the_batch_cannot_carry_is_counted_failed_and_never_sent(self, monkeypatch, tmp_path, caplog):
        bad = 'bad*panoAAAAAAAAAAAAAA'
        # Intake drops this id first; widened here so the batch's own refusal is what runs.
        monkeypatch.setattr(DownloadRunner, '_PANO_ID_SHAPE', re.compile('.+'))
        run = StoreRun(monkeypatch, tmp_path, jpgs(STORE_IDS[:1]))
        with caplog.at_level(logging.WARNING):
            run.main(store_csv_rows([STORE_IDS[0], bad]))
        assert run.fields()[6:11] == ['1', '0', '1', '0', '2']
        assert not any(bad in line for line in run.get_lines())
        assert ledger_verdict_rows(run.storage) == ['%s,1' % STORE_IDS[0]]
        assert bad in caplog.text

    def test_the_log_csv_row_keeps_its_width_and_a_zero_fallback_column(self, monkeypatch, tmp_path):
        run = StoreRun(monkeypatch, tmp_path, jpgs())
        run.main(store_csv_rows())
        fields = run.fields()
        assert len(fields) == DownloadRunner.LOG_CSV_FIELD_COUNT == 20
        assert fields[7] == '0'
        assert all(f != '' for f in fields), 'a completed store run leaves no blank field'

    def test_field_20_counts_tonights_unpulled_panos(self, monkeypatch, tmp_path):
        """Store mode ledgers no permanent verdict, so every pano it failed to place tonight - absent,
        truncated, an id the batch cannot carry - is transient and retried next run: its field 20 (#182)."""
        bad = 'bad*panoAAAAAAAAAAAAAA'
        # Intake drops this id first; widened here so the batch's own refusal is what runs.
        monkeypatch.setattr(DownloadRunner, '_PANO_ID_SHAPE', re.compile('.+'))
        run = StoreRun(monkeypatch, tmp_path, jpgs([STORE_IDS[0], STORE_IDS[2]]))
        monkeypatch.setenv('FAKE_SFTP_TRUNCATE', STORE_IDS[2] + '.jpg')
        run.main(store_csv_rows(STORE_IDS + [bad]))
        fields = run.fields()
        assert fields[6] == '1' and fields[8] == '3', 'one pulled; one absent, one truncated, one unsafe'
        assert fields[DownloadRunner.IMAGE_RAISED_FIELD - 1] == '3'

    def test_field_20_is_zero_on_a_clean_pull(self, monkeypatch, tmp_path):
        run = StoreRun(monkeypatch, tmp_path, jpgs())
        run.main(store_csv_rows())
        assert run.fields()[DownloadRunner.IMAGE_RAISED_FIELD - 1] == '0'

    def test_the_run_summary_reaches_stdout(self, monkeypatch, tmp_path, capsys):
        run = StoreRun(monkeypatch, tmp_path, jpgs(STORE_IDS[:2]))
        run.main(store_csv_rows())
        out = capsys.readouterr().out
        assert 'Store mode: pulling already-scraped panoramas for %s' % STORE_CITY in out
        assert 'STOREPULL: Completed 3 of 3 (2 pulled, 1 failed, 0 skipped)' in out
        assert 'STOREPULL: 1 pano(s) not on the store tonight' in out
        for secret in (STORE_HOST, STORE_USER, run.key):
            assert secret not in out

    def test_a_pulled_pano_is_logged_per_pano_and_an_absent_one_warned(self, monkeypatch, tmp_path):
        run = StoreRun(monkeypatch, tmp_path, jpgs(STORE_IDS[:1]))
        run.main(store_csv_rows(STORE_IDS[:2]))
        text = (run.storage / 'scrape.log').read_text()
        assert 'STOREPULL: pano %s pulled' % STORE_IDS[0] in text
        assert 'WARNING' in text and 'STOREPULL: pano %s absent' % STORE_IDS[1] in text

    def test_a_session_failure_stops_the_phase_writes_the_row_and_exits_1(self, monkeypatch, tmp_path, capsys,
                                                                            caplog):
        run = StoreRun(monkeypatch, tmp_path, jpgs())
        monkeypatch.setattr(store_sftp, 'BATCH_SIZE', 1)
        monkeypatch.setenv('FAKE_SFTP_FAIL_AUTH', '1')
        with caplog.at_level(logging.WARNING):
            rc = run.main(store_csv_rows())
        assert rc == 1
        assert len(sessions(run.record)) == 1, 'the phase stops at the first failed session'
        fields = run.fields()
        assert len(fields) == DownloadRunner.LOG_CSV_FIELD_COUNT
        assert fields[6:11] == ['0', '0', '0', '0', '0'], 'unattempted panos are not counted'
        assert all(f != '' for f in fields), 'a session failure is a stop, not a crash'
        assert ledger_verdict_rows(run.storage) == []
        out = capsys.readouterr().out
        assert 'STOREPULL: WARNING' in out and 'Permission denied' in out
        assert 'STOREPULL: WARNING' in caplog.text and 'Permission denied' in caplog.text
        scrape_log = (run.storage / 'scrape.log').read_text()
        for secret in (STORE_HOST, STORE_USER, run.key):
            assert secret not in out
            assert secret not in caplog.text
            assert secret not in scrape_log

    def test_a_session_failure_exits_nonzero_as_a_PROCESS(self, tmp_path):
        """`sys.exit(main())` sits under the excluded __main__ guard, so only a real interpreter can see a
        mutant that drops the exit status - the 2026-09-09 review's reason for the breaker's twin test."""
        script = tmp_path / 'fake_sftp.py'
        script.write_text(FAKE_SFTP_SCRIPT)
        driver = tmp_path / 'store_driver.py'
        driver.write_text(STORE_PROCESS_DRIVER % {'repo_root': REPO_ROOT, 'runner': RUNNER,
                                                  'command': [sys.executable, str(script)]})
        base = make_remote(tmp_path, jpgs(STORE_IDS[:1]))
        csv_path = tmp_path / 'panos.csv'
        csv_path.write_text(CSV_HEADER + store_csv_rows(STORE_IDS[:1]))
        env = dict(os.environ, PS_SFTP_HOST=STORE_HOST, PS_SFTP_BASE=base, PS_SFTP_USER=STORE_USER,
                   FAKE_SFTP_FAIL_AUTH='1', FAKE_SFTP_RECORD=str(tmp_path / 'sessions.jsonl'))
        result = subprocess.run(
            [sys.executable, str(driver), 'sidewalk-test.invalid', str(tmp_path / 'storage'), '-c', str(csv_path),
             '--from-store', STORE_CITY],
            cwd=str(tmp_path), capture_output=True, text=True, timeout=120, env=env)
        assert result.returncode == 1, result.stdout[-2000:] + result.stderr[-2000:]
        assert 'STOREPULL: WARNING' in result.stdout
        assert STORE_HOST not in result.stdout + result.stderr

    def test_a_depth_session_failure_exits_1_and_leaves_the_image_counts(self, monkeypatch, tmp_path):
        """Every image already local, so the only session is the depth pass's - and it fails."""
        run = StoreRun(monkeypatch, tmp_path, jpgs())
        for p in STORE_IDS:
            (run.storage / p[:2]).mkdir(parents=True, exist_ok=True)
            (run.storage / p[:2] / (p + '.jpg')).write_bytes(store_jpeg())
        monkeypatch.setenv('FAKE_SFTP_FAIL_AUTH', '1')
        assert run.main(store_csv_rows(), '--with-depth') == 1
        assert len(sessions(run.record)) == 1
        assert run.fields()[6:11] == ['0', '0', '0', '3', '3']
        assert run.fields()[12:16] == ['0', '0', '0', '0']

    def test_an_image_session_failure_does_not_go_on_to_the_depth_pass(self, monkeypatch, tmp_path):
        run = StoreRun(monkeypatch, tmp_path, jpgs())
        monkeypatch.setenv('FAKE_SFTP_FAIL_AUTH', '1')
        assert run.main(store_csv_rows(), '--with-depth') == 1
        assert len(sessions(run.record)) == 1
        assert not any('.depth.npz' in s['batch'] for s in sessions(run.record))

    def test_the_depth_pass_stops_on_the_budget_and_says_so(self, monkeypatch, tmp_path, capsys):
        pano = STORE_IDS[0]
        run = StoreRun(monkeypatch, tmp_path, {pano + '.jpg': store_jpeg(), pano + '.depth.npz': store_npz()})
        # One simulated minute per session: the image pass spends it, the depth pass finds it gone.
        monkeypatch.setattr(DownloadRunner.time, 'monotonic', lambda: 60.0 * len(sessions(run.record)))
        summary = tmp_path / 'summary.json'
        run.main(store_csv_rows([pano]), '--with-depth', '--max-runtime', '0.5', '--run-summary-file',
                 str(summary))
        assert json.loads(summary.read_text()) == {'image_stop': None,
                                                   'depth_stop': DownloadRunner.STOP_MAX_RUNTIME,
                                                   'conditions': []}
        assert 'STOREDEPTH: Max runtime of 0.5 minutes reached' in capsys.readouterr().out
        assert run.fields()[12:16] == ['0', '0', '0', '0']

    def test_the_phase_functions_run_without_the_out_parameters(self, monkeypatch, tmp_path):
        """Both out-parameters are optional, as they are for download_panorama_images."""
        base = make_remote(tmp_path, {})
        write_fake_sftp(tmp_path, monkeypatch)
        settings = store_sftp.StoreSettings(STORE_HOST, base, None, None, None, STORE_CITY)
        (tmp_path / 's').mkdir()
        infos = [{'pano_id': p, 'source': 'gsv'} for p in STORE_IDS]
        spent = time.monotonic() - 600
        assert DownloadRunner.pull_panos_from_store(str(tmp_path / 's'), infos, settings, run_start_monotonic=spent,
                                                    max_runtime_minutes=1) == (0, 0, 0, 0, 0)
        assert DownloadRunner.pull_depth_from_store(str(tmp_path / 's'), infos, settings, run_start_monotonic=spent,
                                                    max_runtime_minutes=1) == (0, 0, 0, 0)
        monkeypatch.setenv('FAKE_SFTP_FAIL_AUTH', '1')
        assert DownloadRunner.pull_depth_from_store(str(tmp_path / 's'), infos, settings) == (0, 0, 0, 0)

    def test_a_depth_id_the_batch_cannot_carry_is_counted_not_sent(self, monkeypatch, tmp_path):
        bad = 'bad*panoAAAAAAAAAAAAAA'
        # Intake drops this id first; widened here so the batch's own refusal is what runs.
        monkeypatch.setattr(DownloadRunner, '_PANO_ID_SHAPE', re.compile('.+'))
        run = StoreRun(monkeypatch, tmp_path, jpgs(STORE_IDS[:1]))
        run.main(store_csv_rows([STORE_IDS[0], bad]), '--with-depth')
        assert run.fields()[12:16] == ['0', '2', '0', '2']
        assert not any(bad in line for line in run.get_lines())

    def test_an_unplaced_pull_is_counted_failed_not_ledgered_and_retried(self, monkeypatch, tmp_path, capsys):
        """`unplaced` (verified, but the rename failed - a full disk, a dropped mount) must never become a
        downloaded=1 row: that row is a permanent resume marker, and there is no file behind it."""
        pano = STORE_IDS[0]
        run = StoreRun(monkeypatch, tmp_path, jpgs([pano]))
        real_replace = os.replace

        def full_disk(src, dst, *a, **k):
            if str(dst).endswith(pano + '.jpg'):
                raise OSError(28, 'No space left on device')
            return real_replace(src, dst, *a, **k)

        monkeypatch.setattr(downloaders.common.os, 'replace', full_disk)
        assert run.main(store_csv_rows([pano])) == 0
        final = run.storage / pano[:2] / (pano + '.jpg')
        assert not final.exists()
        assert ledger_verdict_rows(run.storage) == []
        assert run.fields()[6:11] == ['0', '0', '1', '0', '1']
        # Local storage trouble is the operator's to fix and a retry will not; stdout (the night's message)
        # and scrape.log both say so in a closing line, not only per pano in the log (#155 review item 14).
        line = ('STOREPULL: WARNING - 1 pano(s) verified but could not be placed on local storage; not ledgered, '
                'and a retry will not fix it: check local disk space and the mount; see scrape.log')
        assert line in capsys.readouterr().out
        log = (run.storage / 'scrape.log').read_text()
        assert line in log
        # The per-pano line says the same, not the "retried next run" every other outcome gets.
        assert 'pano %s unplaced; not ledgered, a retry will not fix it' % pano in log
        assert 'unplaced; not ledgered, retried next run' not in log

        monkeypatch.setattr(downloaders.common.os, 'replace', real_replace)
        run.main(store_csv_rows([pano]))
        assert final.exists()
        assert ledger_verdict_rows(run.storage) == ['%s,1' % pano]

    def test_a_truncated_pull_gets_a_closing_line_on_both_channels(self, monkeypatch, tmp_path, capsys):
        run = StoreRun(monkeypatch, tmp_path, jpgs(STORE_IDS[:1]))
        monkeypatch.setenv('FAKE_SFTP_TRUNCATE', STORE_IDS[0] + '.jpg')
        run.main(store_csv_rows(STORE_IDS[:1]))
        line = 'STOREPULL: WARNING - 1 pano(s) arrived incomplete or unreadable and were discarded'
        assert line in capsys.readouterr().out
        assert line in (run.storage / 'scrape.log').read_text()

    def test_a_clean_pull_prints_no_closing_warning(self, monkeypatch, tmp_path, capsys):
        run = StoreRun(monkeypatch, tmp_path, jpgs())
        run.main(store_csv_rows())
        assert 'WARNING' not in capsys.readouterr().out

    def test_the_depth_pass_reports_an_unplaced_artifact(self, monkeypatch, tmp_path, capsys):
        pano = STORE_IDS[0]
        run = StoreRun(monkeypatch, tmp_path, {pano + '.jpg': store_jpeg(), pano + '.depth.npz': store_npz()})
        (run.storage / pano[:2]).mkdir(parents=True)
        (run.storage / pano[:2] / (pano + '.jpg')).write_bytes(store_jpeg())
        real_replace = os.replace

        def full_disk(src, dst, *a, **k):
            if str(dst).endswith('.depth.npz'):
                raise OSError(28, 'No space left on device')
            return real_replace(src, dst, *a, **k)

        monkeypatch.setattr(downloaders.common.os, 'replace', full_disk)
        run.main(store_csv_rows([pano]), '--with-depth')
        assert ('STOREDEPTH: WARNING - 1 artifact(s) verified but could not be placed on local storage; not '
                'ledgered, and a retry will not fix it') in capsys.readouterr().out

    def test_the_store_banner_names_the_city_in_scrape_log_too(self, monkeypatch, tmp_path, capsys):
        """A row is not distinguishable from a scrape's; the banner is the record of which store city a run
        pulled, and scrape.log is the channel still there next week (#155 review item 15). Never the host."""
        run = StoreRun(monkeypatch, tmp_path, jpgs())
        run.main(store_csv_rows())
        log = (run.storage / 'scrape.log').read_text()
        assert 'Store mode: pulling already-scraped panoramas for %s' % STORE_CITY in log
        assert STORE_HOST not in log and STORE_USER not in log

    def test_the_panos_line_says_depth_is_not_pulled_without_with_depth(self, monkeypatch, tmp_path, capsys):
        run = StoreRun(monkeypatch, tmp_path, jpgs())
        run.main(store_csv_rows())
        out = capsys.readouterr().out
        assert '3 GSV panos eligible for depth (not pulled: no --with-depth)' in out
        run.main(store_csv_rows(), '--with-depth')
        assert 'not pulled: no --with-depth' not in capsys.readouterr().out

    def test_a_stop_mid_session_is_143_not_a_session_failure(self, monkeypatch, tmp_path, capsys):
        """SIGTERM's SystemExit(143) must pass through the session-failure handler untouched - reported as a
        stop, not as "check your PS_SFTP_* settings" with exit 1 - and the finally must still write the row."""
        run = StoreRun(monkeypatch, tmp_path, jpgs())

        def sigterm(settings, batch_text):
            raise SystemExit(143)

        monkeypatch.setattr(store_sftp, 'run_sftp_batch', sigterm)
        with pytest.raises(SystemExit) as e:
            run.main(store_csv_rows())
        assert e.value.code == 143
        assert len(run.fields()) == DownloadRunner.LOG_CSV_FIELD_COUNT
        assert ledger_verdict_rows(run.storage) == []
        assert 'session failed' not in capsys.readouterr().out

    def test_prior_failures_are_seeded_into_field_9_like_the_image_loop(self, monkeypatch, tmp_path):
        """log.csv field 9 carries the ledger's prior downloaded=0 rows in every mode; a store once scraped
        from Google carries such rows, and the log analyzer's failure-growth rule reads field 9 across runs."""
        run = StoreRun(monkeypatch, tmp_path, jpgs(STORE_IDS[:1]))
        run.storage.mkdir()
        (run.storage / 'pano_id_log.csv').write_text(
            'pano_id,downloaded,fetched_at\nretiredPanoAAAAAAAAAAAA,0,2026-01-01T00:00:00+00:00\n')
        run.main(store_csv_rows(STORE_IDS[:1]))
        assert run.fields()[6:11] == ['1', '0', '1', '0', '2']

    def test_a_local_pano_row_carries_a_blank_fetched_at(self, monkeypatch, tmp_path):
        """ledger_verdict_rows strips fetched_at, so only a raw read can see a stamp on a file merely FOUND on
        disk - the #114 false-provenance case."""
        run = StoreRun(monkeypatch, tmp_path, jpgs(STORE_IDS[:1]))
        (run.storage / STORE_IDS[0][:2]).mkdir(parents=True)
        (run.storage / STORE_IDS[0][:2] / (STORE_IDS[0] + '.jpg')).write_bytes(store_jpeg())
        run.main(store_csv_rows(STORE_IDS[:1]))
        assert (run.storage / 'pano_id_log.csv').read_text().splitlines() == \
            ['pano_id,downloaded,fetched_at', '%s,1,' % STORE_IDS[0]]

    def test_no_depth_reservation_is_carved_in_store_mode(self, monkeypatch, tmp_path):
        """--min-depth-runtime with --max-runtime must neither reach count_unresolved_depth (StoreRun's stand-in
        raises) nor shrink the image budget: store mode has no Google depth phase to reserve for. Two guards
        make this so (the reservation's own `store_settings is None`, and _resolve_store_mode setting
        skip_depth); this pins the behaviour both exist for."""
        run = StoreRun(monkeypatch, tmp_path, jpgs())
        assert run.main(store_csv_rows(), '--max-runtime', '60', '--min-depth-runtime', '20') == 0
        assert run.fields()[6] == '3'

    def test_store_mode_is_not_in_the_breaker_table(self):
        assert store_sftp.STORE_SOURCE_NAME not in DownloadRunner.MAX_CONSECUTIVE_PERMANENT_FAILURES
        assert DownloadRunner.MAX_CONSECUTIVE_PERMANENT_FAILURES == {
            'mapillary': 3, 'panoramax': 3, 'gsv': DownloadRunner.GSV_MAX_CONSECUTIVE_PERMANENT}
        assert DownloadRunner.GSV_MAX_CONSECUTIVE_PERMANENT == 50, 'provisional (#166); move with the docs'


class TestTheImageLedgerHoldsWhatTheInlineCodeHeld:
    """ImageLedger replaced a `with open(...)` block in the Google image loop (#30), and now wraps both loops.
    `with open` could neither swallow an exception nor defer a row; a hand-written context manager can do
    both, so each property is pinned here, through the Google loop, where the refactor could regress it."""

    def gsv_main(self, monkeypatch, tmp_path, download_pano):
        csv_path = tmp_path / 'panos.csv'
        csv_path.write_text(CSV_HEADER + GSV_CSV_ROWS)
        monkeypatch.setattr(DownloadRunner, 'download_pano', download_pano)
        monkeypatch.chdir(tmp_path)
        return DownloadRunner.main(['sidewalk-test.invalid', str(tmp_path / 'storage'), '-c', str(csv_path),
                                    '--skip-depth'])

    def test_a_stop_inside_the_image_loop_is_not_swallowed(self, monkeypatch, tmp_path):
        """A truthy __exit__ would turn SIGTERM's SystemExit(143) into a run that carries on to the depth phase
        and exits 0 - #49's contract and the queue's kill path, both broken silently."""
        def stopped(storage_path, pano_info):
            raise SystemExit(143)

        with pytest.raises(SystemExit) as e:
            self.gsv_main(monkeypatch, tmp_path, stopped)
        assert e.value.code == 143

    def test_each_row_is_on_disk_before_the_next_pano_is_attempted(self, monkeypatch, tmp_path):
        """record() flushes per row (#55): a hard kill between panos loses at most the pano in flight."""
        seen = []

        def peeking(storage_path, pano_info):
            with open(os.path.join(storage_path, 'pano_id_log.csv')) as f:
                seen.append(len(f.read().splitlines()))
            return downloaders.DownloadResult.success

        assert self.gsv_main(monkeypatch, tmp_path, peeking) == 0
        assert len(seen) == len(GSV_PANO_IDS)
        assert seen == [1 + i for i in range(len(seen))]


class TestStoreModeOverAnUnusableImageLedger:
    """#203 in store mode: pull_panos_from_store builds the same ImageLedger, so it read the same damaged file
    the same way. It sits the run out as the image loop does - no sftp session, nothing pulled, nothing
    registered - rather than re-pull every pano after the bad line."""

    def test_the_pull_sits_the_run_out_and_the_night_still_writes_its_row(self, monkeypatch, tmp_path, capsys):
        run = StoreRun(monkeypatch, tmp_path, jpgs())
        run.storage.mkdir()
        ledger = run.storage / 'pano_id_log.csv'
        ledger.write_bytes(b'pano_id,downloaded,fetched_at\n' + b'x' * (csv.field_size_limit() + 1) + b',1,\n')
        before = ledger.read_bytes()

        code = run.main(store_csv_rows(), '--run-summary-file', str(tmp_path / 'summary.json'))

        assert code == 0, 'no session ran, so none failed: the condition is what fails the night'
        assert sessions(run.record) == []
        assert ledger.read_bytes() == before
        assert not any(name.endswith('.jpg') for _, _, names in os.walk(run.storage) for name in names)
        fields = run.fields()
        assert len(fields) == DownloadRunner.LOG_CSV_FIELD_COUNT
        assert fields[6:11] == [''] * 5
        assert fields[12:16] == ['0'] * 4, 'store mode without --with-depth: the depth phase is (0, 0, 0, 0)'
        assert fields[DownloadRunner.DEPTH_ELIGIBLE_FIELD - 1] == str(len(STORE_IDS))
        assert fields[DownloadRunner.IMAGE_RAISED_FIELD - 1] == ''
        assert summary_codes(tmp_path) == [DownloadRunner.CONDITION_IMAGE_LEDGER]
        assert 'STOREPULL: WARNING - cannot read the image ledger' in capsys.readouterr().out
        assert 'STOREPULL: Cannot read' in (run.storage / 'scrape.log').read_text(encoding='utf-8')

    def test_the_pull_returns_none_at_zero_sessions(self, monkeypatch, tmp_path):
        run = StoreRun(monkeypatch, tmp_path, jpgs())
        run.storage.mkdir()
        (run.storage / 'pano_id_log.csv').mkdir()  # unreadable: the OSError arm
        stop_reasons = {'image_stop': None}

        result = DownloadRunner.pull_panos_from_store(
            str(run.storage), [{'pano_id': p, 'source': 'gsv'} for p in STORE_IDS],
            store_sftp.StoreSettings(host=STORE_HOST, base=run.base, user=STORE_USER, port=None, key=run.key,
                                     remote_city=STORE_CITY),
            stop_reasons=stop_reasons)

        assert result is None
        assert sessions(run.record) == []
        assert stop_reasons['image_stop'] is None
        assert [c['code'] for c in stop_reasons['conditions']] == [DownloadRunner.CONDITION_IMAGE_LEDGER]


STORE_PROCESS_DRIVER = '''\
"""Test-only driver: run the real DownloadRunner.py as a script with store_sftp pointed at the fake sftp."""
import runpy
import sys

sys.path.insert(0, %(repo_root)r)

from downloaders import store_sftp

store_sftp.SFTP_COMMAND = %(command)r
sys.argv = ['DownloadRunner.py'] + sys.argv[1:]
runpy.run_path(%(runner)r, run_name='__main__')
'''


class TestStoreModeCli:
    def csv(self, tmp_path):
        csv_path = tmp_path / 'panos.csv'
        csv_path.write_text(CSV_HEADER + store_csv_rows())
        return str(csv_path)

    def test_from_store_without_connection_settings_exits_2_naming_the_variables(self, monkeypatch, tmp_path,
                                                                                 capsys):
        for name in store_sftp.SFTP_ENV_VARS:
            monkeypatch.delenv(name, raising=False)
        storage = tmp_path / 'storage'
        with pytest.raises(SystemExit) as e:
            DownloadRunner.main(['sidewalk-test.invalid', str(storage), '-c', self.csv(tmp_path),
                                 '--from-store', STORE_CITY])
        assert e.value.code == 2
        err = capsys.readouterr().err
        assert 'PS_SFTP_HOST' in err and 'PS_SFTP_BASE' in err
        assert not storage.exists(), 'settings are resolved before the storage dir or scrape.log is created'

    @pytest.mark.parametrize('city', ['a/b', '..', ''])
    def test_from_store_rejects_a_bad_city_id_at_parse_time(self, monkeypatch, tmp_path, capsys, city):
        """Host and base are SET, so the missing-settings error cannot be what exits 2: the city check is."""
        monkeypatch.setenv('PS_SFTP_HOST', STORE_HOST)
        monkeypatch.setenv('PS_SFTP_BASE', '/panos')
        with pytest.raises(SystemExit) as e:
            DownloadRunner.main(['sidewalk-test.invalid', str(tmp_path / 'storage'), '--from-store', city])
        assert e.value.code == 2
        err = capsys.readouterr().err
        assert '--from-store' in err and 'not a store city id' in err
        assert not (tmp_path / 'storage').exists()

    def test_a_storage_path_the_batch_cannot_quote_is_a_usage_error(self, monkeypatch, tmp_path, capsys):
        """Refused at parse time, before the storage dir or scrape.log exists - not as a traceback from inside
        the phase, which is where build_batch would otherwise raise (#155 review item 20)."""
        monkeypatch.setenv('PS_SFTP_HOST', STORE_HOST)
        monkeypatch.setenv('PS_SFTP_BASE', '/panos')
        storage = str(tmp_path / 'bad') + '"store'
        with pytest.raises(SystemExit) as e:
            DownloadRunner.main(['sidewalk-test.invalid', storage, '-c', self.csv(tmp_path),
                                 '--from-store', STORE_CITY])
        assert e.value.code == 2
        assert 'storage path' in capsys.readouterr().err
        assert not os.path.exists(storage) and not (tmp_path / 'bad').exists()

    def test_a_bad_port_is_a_usage_error(self, monkeypatch, tmp_path, capsys):
        monkeypatch.setenv('PS_SFTP_HOST', STORE_HOST)
        monkeypatch.setenv('PS_SFTP_BASE', '/panos')
        with pytest.raises(SystemExit) as e:
            DownloadRunner.main(['sidewalk-test.invalid', str(tmp_path / 'storage'), '--from-store', STORE_CITY,
                                 '--sftp-port', 'twenty-two'])
        assert e.value.code == 2
        assert 'PS_SFTP_PORT' in capsys.readouterr().err

    def test_with_depth_without_from_store_is_a_usage_error(self, tmp_path):
        with pytest.raises(SystemExit) as e:
            DownloadRunner.main(['sidewalk-test.invalid', str(tmp_path / 'storage'), '--with-depth'])
        assert e.value.code == 2

    @pytest.mark.parametrize('flag', [['--skip-depth'], ['--min-depth-runtime', '5'], ['--max-depth-requests', '1'],
                                      ['--depth-block-latch', 'x'], ['--depth-pace-state', 'x']])
    def test_depth_flags_warn_they_have_no_effect_in_store_mode(self, monkeypatch, tmp_path, capsys, flag):
        run = StoreRun(monkeypatch, tmp_path, jpgs())
        assert run.main(store_csv_rows(), *flag) == 0
        assert 'WARNING: %s has no effect in store mode' % flag[0] in capsys.readouterr().out

    def test_a_store_run_with_no_depth_flags_prints_no_depth_warning(self, monkeypatch, tmp_path, capsys):
        run = StoreRun(monkeypatch, tmp_path, jpgs())
        run.main(store_csv_rows())
        assert 'has no effect' not in capsys.readouterr().out

    def test_sftp_flags_without_from_store_warn(self, monkeypatch, tmp_path, capsys):
        call_main(monkeypatch, tmp_path, GSV_CSV_ROWS, '--sftp-host', 'other.example')
        out = capsys.readouterr().out
        assert 'WARNING: --sftp-host has no effect without --from-store' in out
        assert 'other.example' not in out

    def test_sftp_flags_beat_the_environment_end_to_end(self, monkeypatch, tmp_path):
        run = StoreRun(monkeypatch, tmp_path, jpgs())
        run.main(store_csv_rows(), '--sftp-host', 'other.example', '--sftp-port', '2222')
        argv = sessions(run.record)[0]['argv']
        assert argv[-1] == '%s@other.example' % STORE_USER
        assert argv[argv.index('-P') + 1] == '2222'
        assert argv[argv.index('-i') + 1] == run.key

    def test_the_help_text_says_the_default_is_to_scrape_yourself(self):
        text = ' '.join(DownloadRunner.build_parser().format_help().split())
        assert 'The default, without this flag, is to download from the provider yourself' in text
        assert 'collaborators' in text
        assert 'PS_SFTP_HOST' in text


OPS_MD = os.path.join(REPO_ROOT, 'docs', 'ops.md')


def _recipe_tools_present():
    import shutil
    return all(shutil.which(t) for t in ('bash', 'tr', 'grep', 'cut', 'sed', 'cp', 'mv'))


@pytest.mark.skipif(os.name != 'posix' or not _recipe_tools_present(),
                    reason="the recipe is a POSIX pipeline; on Windows 'bash' may be WSL's. CI runs it")
@pytest.mark.parametrize('header', ['pre-#129', 'current'])
def test_the_unusable_image_ledger_repair_recipe_finds_and_removes_exactly_the_junk(tmp_path, header):
    """docs/ops.md's "Repairing an image ledger the phase cannot read" (#203), steps 2 and 3 verbatim from the
    page, against a ledger ImageLedger appended to - both row widths, a stamped row and a blank-stamp one, every
    id shape (GSV, Mapillary digits, a Panoramax UUID) - with three kinds of junk spliced in: an over-long run of
    binary (the case that makes the ledger unusable), a stray quote and an undecodable byte. The last two cost
    only their own rows, but they are not ledger rows either, and a hand repair should take them out with the
    line that matters. Step 2 must name exactly those lines - neither header, no good row of either width - and
    after step 3 progress_check must read every good row and the file must keep its group-writable mode."""
    with open(OPS_MD, encoding='utf-8') as f:
        page = f.read()
    finders = re.findall(r"`(LC_ALL=C tr -d '\\r' < pano_id_log\.csv [^`]*)`", page)
    deleters = re.findall(r"`(cp -p pano_id_log\.csv pano_id_log\.csv\.new && LC_ALL=C sed '<N>d;<M>d' [^`]*)`", page)
    assert len(finders) == 1 and len(deleters) == 1, (finders, deleters)

    storage = str(tmp_path)
    path = os.path.join(storage, 'pano_id_log.csv')
    old = ['oldGsvId_-A1', '123456789012']   # two-field rows, as a pre-#129 build wrote them
    if header == 'pre-#129':
        with open(path, 'w', newline='') as f:
            f.write('pano_id,downloaded\n%s,1\n%s,0\n' % tuple(old))
        os.chmod(path, 0o664)
    with DownloadRunner.ImageLedger(storage) as ledger:
        ledger.record('newGsvId-B2', 1, DownloadRunner.log_timestamp())
        ledger.record('0b5ad5a2-6d5c-4b7a-9a3e-2f1c0d9e8b7a', 0, DownloadRunner.log_timestamp())
        ledger.record('skippedGsvId_C3', 1, '')
    good = {'newGsvId-B2', '0b5ad5a2-6d5c-4b7a-9a3e-2f1c0d9e8b7a', 'skippedGsvId_C3'}
    if header == 'pre-#129':
        good |= set(old)
    with open(path, 'rb') as f:
        lines = f.read().split(b'\n')
    assert lines[-1] == b'' and len(lines) == len(good) + 2, lines  # the premise: header + rows, LF
    assert os.stat(path).st_mode & 0o777 == 0o664
    junk = {3: b'\x9f\x80' * (csv.field_size_limit() // 2 + 1) + b',1,',
            5: b'"quotedGsvId,1,',
            6: b'bad\x81GsvId,0,'}
    for number in sorted(junk):  # 1-based line numbers in the final file
        lines.insert(number - 1, junk[number])
    with open(path, 'wb') as f:
        f.write(b'\n'.join(lines))
    with pytest.raises(csv.Error):
        DownloadRunner.progress_check(path)  # the premise: the phase would sit this ledger out

    found = subprocess.run(['bash', '-c', finders[0]], cwd=storage, capture_output=True, check=True)
    numbers = [int(line.split(b':', 1)[0]) for line in found.stdout.splitlines()]
    assert numbers == sorted(junk), found.stdout[:400]

    deleter = deleters[0].replace('<N>d;<M>d', ';'.join('%dd' % n for n in numbers))
    subprocess.run(['bash', '-c', deleter], cwd=storage, check=True)

    assert subprocess.run(['bash', '-c', finders[0]], cwd=storage, capture_output=True).stdout == b''
    assert DownloadRunner.progress_check(path)[0] == good
    assert os.stat(path).st_mode & 0o777 == 0o664, 'the next lab user must still be able to append'
    assert not os.path.exists(path + '.new')


class TestMapillaryRefusingStopsMapillary(_PushbackHarness):
    """#239: Mapillary's own push-back stop, beside #162's and independent of it.

    Counts only mapillary.pushback_reason (a 429 past the retry adapter, or the token refused), resets only on a
    Mapillary success, ledgers nothing, never touches Google's latch or pace file, leaves image_stop alone, and
    prints its own summary - never #162's (worded for Google) and never #113's (false downloaded=0 rows).
    """

    @staticmethod
    def mly_panos(count):
        return [{'pano_id': 'mly-%d' % n, 'source': 'mapillary'} for n in range(count)]

    @pytest.fixture(autouse=True)
    def _refusal(self):
        self.R = probe_retry_error(429)
        self.T = downloaders.mapillary.MapillaryTokenRefused('Mapillary refused the token for mly-x (code=190)')

    def test_three_refusals_in_a_row_stop_mapillary_and_nothing_else(self, monkeypatch, capsys):
        panos = self.mly_panos(5)
        result, calls, tripped, stop_reasons = self.drive(monkeypatch, panos, {p['pano_id']: self.R for p in panos})

        assert calls == ['mly-0', 'mly-1', 'mly-2'], 'panos after the trip must not be attempted'
        assert self.ledger() == [], 'a refusal is never a verdict'
        assert result == (0, 0, 3, 0, 3)
        assert tripped == {'mapillary'}, 'tripped_sources is what makes main() exit 1'
        assert stop_reasons['image_stop'] is None, 'image_stop is left alone (#239 plan, D6)'
        assert not self.latch.exists() and not self.pace.exists(), "Mapillary's refusal is not Google's"
        out = capsys.readouterr().out
        assert 'Mapillary refused 3 panos in a row (HTTP 429)' in out
        assert 'Mapillary refused this run (HTTP 429); 2 pano(s) were left unattempted' in out
        assert 'false downloaded=0' not in out, "#113's repair advice must not be printed for a refusal"
        assert 'Google' not in out

    def test_a_refused_token_says_to_replace_it(self, monkeypatch, capsys):
        panos = self.mly_panos(4)
        _, calls, tripped, _ = self.drive(monkeypatch, panos, {p['pano_id']: self.T for p in panos})

        assert len(calls) == 3 and tripped == {'mapillary'}
        out = capsys.readouterr().out
        assert 'Mapillary refused this run (token refused)' in out
        assert 'Replace MAPILLARY_ACCESS_TOKEN' in out

    def test_two_are_not_a_trip(self, monkeypatch):
        panos = self.mly_panos(2)
        _, calls, tripped, _ = self.drive(monkeypatch, panos, {p['pano_id']: self.R for p in panos})

        assert calls == ['mly-0', 'mly-1'] and tripped == set()

    def test_only_a_success_resets_the_count(self, monkeypatch):
        panos = self.mly_panos(7)
        verdicts = {p['pano_id']: self.R for p in panos}
        verdicts['mly-2'] = downloaders.DownloadResult.success

        _, calls, tripped, _ = self.drive(monkeypatch, panos, verdicts)

        assert calls == ['mly-%d' % n for n in range(6)], 'the success resets, so the trip is at mly-5'
        assert self.ledger() == ['mly-2,1'] and tripped == {'mapillary'}

    def test_a_skip_does_not_reset_the_count(self, monkeypatch):
        """A skip never contacted Mapillary, so it is no evidence that Mapillary is answering."""
        panos = self.mly_panos(5)
        verdicts = {p['pano_id']: self.R for p in panos}
        verdicts['mly-1'] = downloaders.DownloadResult.skipped

        _, calls, tripped, _ = self.drive(monkeypatch, panos, verdicts)

        assert calls == ['mly-0', 'mly-1', 'mly-2', 'mly-3'] and tripped == {'mapillary'}

    def test_a_trip_leaves_images_no_success_budget_arm_live(self, monkeypatch):
        """image_stop is left alone, so a later max-runtime stop is still recorded - which is what the
        images-no-success budget arm keys on for a mixed city's GSV half."""
        panos = self.mly_panos(3) + [{'pano_id': 'gsv-0', 'source': 'gsv'}, {'pano_id': 'gsv-1', 'source': 'gsv'}]
        verdicts = {p['pano_id']: self.R for p in panos if p['source'] == 'mapillary'}
        verdicts.update({'gsv-0': downloaders.DownloadResult.success, 'gsv-1': downloaders.DownloadResult.success})
        clock = [0.0]
        monkeypatch.setattr(DownloadRunner.time, 'monotonic', lambda: clock[0])
        answer = scripted_download_pano(verdicts)

        def slow(storage_path, pano_info):
            clock[0] += 60.0
            return answer(storage_path, pano_info)
        monkeypatch.setattr(DownloadRunner, 'download_pano', slow)
        monkeypatch.setattr(DownloadRunner.random, 'shuffle', lambda seq: None)
        tripped, stop_reasons = set(), {'image_stop': None, 'depth_stop': None}

        DownloadRunner.download_panorama_images(str(self.storage), panos, run_start_monotonic=0.0,
                                                max_runtime_minutes=3.5, tripped_sources=tripped,
                                                stop_reasons=stop_reasons, block_latch_path=str(self.latch),
                                                pace_state_path=str(self.pace))

        assert tripped == {'mapillary'}
        assert stop_reasons['image_stop'] == DownloadRunner.STOP_MAX_RUNTIME

    def test_a_transient_neither_counts_nor_resets(self, monkeypatch):
        """A 5xx storm, a timeout or a retired image's 400 is no evidence either way."""
        panos = self.mly_panos(5)
        verdicts = {p['pano_id']: self.R for p in panos}
        verdicts['mly-1'] = probe_retry_error(503)

        _, calls, tripped, _ = self.drive(monkeypatch, panos, verdicts)

        assert calls == ['mly-0', 'mly-1', 'mly-2', 'mly-3'] and tripped == {'mapillary'}

    def test_a_permanent_verdict_neither_counts_nor_resets(self, monkeypatch):
        """#113 counts verdicts and this counts refusals; neither touches the other."""
        panos = self.mly_panos(5)
        verdicts = {p['pano_id']: self.R for p in panos}
        verdicts['mly-1'] = downloaders.DownloadResult.failure

        _, calls, tripped, _ = self.drive(monkeypatch, panos, verdicts)

        assert calls == ['mly-0', 'mly-1', 'mly-2', 'mly-3'] and tripped == {'mapillary'}
        assert self.ledger() == ['mly-1,0']

    def test_a_mixed_city_keeps_each_source_to_itself(self, monkeypatch):
        """A Mapillary trip leaves GSV running, and GSV's refusals never count towards Mapillary's stop."""
        panos = []
        for n in range(4):
            panos += [{'pano_id': 'mly-%d' % n, 'source': 'mapillary'}, {'pano_id': 'gsv-%d' % n, 'source': 'gsv'}]
        verdicts = {p['pano_id']: self.R for p in panos if p['source'] == 'mapillary'}
        verdicts.update({p['pano_id']: downloaders.DownloadResult.success for p in panos if p['source'] == 'gsv'})

        _, calls, tripped, stop_reasons = self.drive(monkeypatch, panos, verdicts)

        assert tripped == {'mapillary'}
        assert [c for c in calls if c.startswith('gsv')] == ['gsv-%d' % n for n in range(4)]
        assert stop_reasons['image_stop'] is None

    def test_googles_refusals_do_not_count_towards_mapillarys_stop(self, monkeypatch):
        panos = []
        for n in range(3):
            panos += [{'pano_id': 'gsv-%d' % n, 'source': 'gsv'}, {'pano_id': 'mly-%d' % n, 'source': 'mapillary'}]
        verdicts = {p['pano_id']: self.P for p in panos if p['source'] == 'gsv'}
        verdicts.update({p['pano_id']: downloaders.DownloadResult.success for p in panos
                         if p['source'] == 'mapillary'})

        _, calls, tripped, _ = self.drive(monkeypatch, panos, verdicts)

        assert tripped == {'gsv'}
        assert [c for c in calls if c.startswith('mly')] == ['mly-0', 'mly-1', 'mly-2']


class TestAFileFoundOnDiskIsCheckedBeforeItIsLedgered:
    """#239: a .jpg an image phase finds on disk with no ledger row was not written by this run, so it is
    checked (common.stored_jpeg_verdict) before it is ledgered `1`. One that is not whole is not ledgered, not
    touched, counted in field 9, and reported once as `incomplete-on-disk`; it is neither a raise nor an answer.
    A file already in the ledger is never reached (candidates exclude ledgered ids), deliberately."""

    @staticmethod
    def jpeg(cut=False, trailer=0):
        import io as _io
        from PIL import Image as _Image
        buf = _io.BytesIO()
        _Image.new('RGB', (64, 32), (90, 120, 150)).save(buf, 'JPEG', quality=90)
        data = buf.getvalue()
        if cut:
            return data[:len(data) // 2]
        return data + b'\x00' * trailer

    @staticmethod
    def put(storage, pano_id, data):
        shard = storage / pano_id[:2]
        shard.mkdir(parents=True, exist_ok=True)
        (shard / (pano_id + '.jpg')).write_bytes(data)
        return shard / (pano_id + '.jpg')

    def scrape(self, storage, panos):
        stop_reasons, image_stats = {'image_stop': None, 'depth_stop': None}, {}
        result = DownloadRunner.download_panorama_images(str(storage), panos, stop_reasons=stop_reasons,
                                                         image_stats=image_stats)
        return result, stop_reasons, image_stats

    def test_a_cut_file_is_not_ledgered_and_is_left_byte_for_byte(self, tmp_path, capsys):
        cut = self.jpeg(cut=True)
        path = self.put(tmp_path, 'mlyCUT', cut)
        self.put(tmp_path, 'mlyOK', self.jpeg())
        panos = [{'pano_id': 'mlyCUT', 'source': 'mapillary'}, {'pano_id': 'mlyOK', 'source': 'mapillary'}]

        result, stop_reasons, image_stats = self.scrape(tmp_path, panos)

        assert path.read_bytes() == cut
        assert ledger_verdict_rows(tmp_path) == ['mlyOK,1']
        assert result == (0, 0, 1, 1, 2), 'field 9 (failed) holds it; field 10 (skipped) holds the whole one'
        assert image_stats['raised'] == 0, 'not a raise, so field 20 and images-no-success are unchanged'
        codes = [c['code'] for c in stop_reasons['conditions']]
        assert codes == [DownloadRunner.CONDITION_INCOMPLETE_ON_DISK]
        assert '1 file(s), first ' in stop_reasons['conditions'][0]['detail']
        assert 'mlyCUT.jpg' in stop_reasons['conditions'][0]['detail']
        assert 'found on disk are not whole JPEGs' in capsys.readouterr().out

    def test_a_long_trailer_that_decodes_is_ledgered(self, tmp_path, caplog):
        self.put(tmp_path, 'mlyTR', self.jpeg(trailer=downloaders.common.TRAILING_BYTES_WINDOW + 1024))
        with caplog.at_level(logging.INFO):
            _, stop_reasons, _ = self.scrape(tmp_path, [{'pano_id': 'mlyTR', 'source': 'mapillary'}])

        assert ledger_verdict_rows(tmp_path) == ['mlyTR,1']
        assert not stop_reasons.get('conditions')
        assert any('decodes in full' in r.getMessage() for r in caplog.records)

    def test_a_cut_file_already_ledgered_is_not_reached(self, tmp_path):
        self.put(tmp_path, 'mlyCUT', self.jpeg(cut=True))
        (tmp_path / 'pano_id_log.csv').write_text('pano_id,downloaded,fetched_at\nmlyCUT,1,\n', newline='')

        _, stop_reasons, _ = self.scrape(tmp_path, [{'pano_id': 'mlyCUT', 'source': 'mapillary'}])

        assert not stop_reasons.get('conditions'), 'verify_store.py is the tool for ledgered files'

    def test_a_cut_file_neither_counts_toward_nor_resets_a_breaker(self, tmp_path, monkeypatch):
        """Between two permanent verdicts and a third, an unledgered cut file must not reset #113's count."""
        self.put(tmp_path, 'mly-1', self.jpeg(cut=True))
        calls = []

        def fake(storage_path, pano_info):
            calls.append(pano_info['pano_id'])
            if pano_info['pano_id'] == 'mly-1':
                return downloaders.DownloadResult.skipped
            return downloaders.DownloadResult.failure
        monkeypatch.setattr(DownloadRunner, 'download_pano', fake)
        monkeypatch.setattr(DownloadRunner.random, 'shuffle', lambda seq: None)
        tripped = set()
        panos = [{'pano_id': 'mly-%d' % n, 'source': 'mapillary'} for n in range(5)]

        DownloadRunner.download_panorama_images(str(tmp_path), panos, tripped_sources=tripped)

        assert calls == ['mly-0', 'mly-1', 'mly-2', 'mly-3'] and tripped == {'mapillary'}

    def test_store_mode_checks_its_local_files_too(self, tmp_path, capsys):
        cut = self.jpeg(cut=True)
        path = self.put(tmp_path, 'gsvCUT', cut)
        self.put(tmp_path, 'gsvOK', self.jpeg())
        stop_reasons = {'image_stop': None, 'depth_stop': None}
        panos = [{'pano_id': 'gsvCUT', 'source': 'gsv'}, {'pano_id': 'gsvOK', 'source': 'gsv'}]

        result = DownloadRunner.pull_panos_from_store(str(tmp_path), panos, settings=None,
                                                      stop_reasons=stop_reasons)

        assert path.read_bytes() == cut
        assert ledger_verdict_rows(tmp_path) == ['gsvOK,1']
        assert result == (0, 0, 1, 1, 2)
        assert [c['code'] for c in stop_reasons['conditions']] == [DownloadRunner.CONDITION_INCOMPLETE_ON_DISK]
        assert 'STOREPULL: WARNING - 1 file(s) found on disk' in capsys.readouterr().out

    def test_the_depth_pull_does_not_judge_npz_files_as_jpegs(self, tmp_path):
        """_partition_for_pull is shared with the depth pull; the check lives outside it."""
        shard = tmp_path / 'gs'
        shard.mkdir()
        (shard / 'gsvA.depth.npz').write_bytes(b'not a jpeg')
        to_pull, local, unsafe = DownloadRunner._partition_for_pull(
            str(tmp_path), ['gsvA'], downloaders.store_sftp.DEPTH_SUFFIX, 'STOREDEPTH')
        assert local == ['gsvA']
