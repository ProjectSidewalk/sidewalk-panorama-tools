"""Tests for the image downloaders' half of the #41 ledger contract.

`downloaders.download_pano` promises the image loop two things: `DownloadResult.failure` is a PERMANENT
property of the pano (it is ledgered `downloaded=0` and never re-attempted), and every transient condition
RAISES instead (no row, retried next run). These tests pin both halves at the source, plus the atomic-write
guarantee the contract depends on — because an existing `.jpg` is itself the resume marker, a download that
dies mid-write must not leave a truncated file for the next run to report as a completed success.

Network-free: the Mapillary tests install a fake session, and the GSV tests stub the tile fetches.
"""

import io
import logging
import os
import sys

import pytest
import requests
from PIL import Image

import downloaders
from sidewalk_panorama_tools import gsv_tiles
from downloaders import common
from downloaders.common import DownloadResult, atomic_output_path

from conftest import posix_only

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

MAPILLARY_PANO = {'pano_id': '123456789012345', 'source': 'mapillary'}
HEALTHY_MAPILLARY_METADATA = {'id': MAPILLARY_PANO['pano_id'], 'thumb_original_url': 'https://cdn/x.jpg'}

# Every response graph.mapillary.com gave `GET /<image id>?fields=thumb_original_url` under bad auth, measured
# 2026-09-05 for #99, as (HTTP status, JSON body). None is a 200, so raise_for_status() already refuses all
# of them; what is worth pinning is the ENVELOPE. It is Meta's Graph-style {"error": {...}}: its `type`
# varies (MLYApiException without a header, OAuthException with a bad one) while its `code` is 190, Meta's
# invalid-token code, throughout. A real expiry answered 400 with the same envelope (#98, 2026-09-01). The one
# auth failure not measurable without a live token - a token lacking the needed scope - is the case the
# envelope check exists for.
OBSERVED_MAPILLARY_AUTH_FAILURES_2026_09_05 = {
    'no Authorization header': (500, {
        'error': {'message': 'Invalid OAuth 2.0 Access Token', 'type': 'MLYApiException', 'code': 190,
                  'error_data': {}, 'fbtrace_id': 'AVClUCSPotDOO7MhX8oji1w'}}),
    'malformed token (MLY|bogus)': (401, {
        'error': {'message': 'Failed to decode', 'type': 'OAuthException', 'code': 190,
                  'fbtrace_id': 'A8OIotiwZ1Hh3WMPzG6jHGd'}}),
    'well-formed token that was never issued': (401, {
        'error': {'message': 'Error validating application', 'type': 'OAuthException', 'code': 190,
                  'fbtrace_id': 'AAf3CgtCoTPgu45pnemNL6U'}}),
    'that token as an access_token query param instead': (400, {
        'error': {'message': 'Error validating application', 'type': 'OAuthException', 'code': 190,
                  'fbtrace_id': 'A-54WSA6X3o82B7YOvzkWIz'}}),
}
# Measured 2026-09-06 with the production token, against two ids Mapillary does not have. NOT a 404: the
# "does not exist" answer is a 400, and its message conflates three conditions by Meta's design.
OBSERVED_MAPILLARY_NOT_FOUND_2026_09_06 = {
    'id 1': (400, {
        'error': {'message': "Unsupported get request. Object with ID '1' does not exist, cannot be loaded due "
                             "to missing permissions, or does not support this operation",
                  'type': 'MLYApiException', 'code': 100, 'error_subcode': 33,
                  'fbtrace_id': 'AE2tEGzm0HlOCoTp0HVzLMY'}}),
    'id 999999999999999': (400, {
        'error': {'message': "Unsupported get request. Object with ID '999999999999999' does not exist, cannot "
                             "be loaded due to missing permissions, or does not support this operation",
                  'type': 'MLYApiException', 'code': 100, 'error_subcode': 33,
                  'fbtrace_id': 'Acdn89a_GGBfAGUP5ew-hl8'}}),
}
GSV_PANO = {'pano_id': 'gsvPanoIdAAAAAAAAAAAAA', 'source': 'gsv', 'width': 512, 'height': 512}


def photometa_unavailable(pano_id, session):
    """gsv._fetch_image_levels stand-in (#74): photometa down, so the zoom comes from the two-tile probe."""
    raise downloaders.gsv.DepthPayloadError('stubbed: this test drives the probe path')


def probe_serving(tile):
    """gsv._get_response stand-in for the probe arm: `tile` at the probe's own (0, 0), black everywhere else.

    Black past the grid is what Google answers for a pano that IS the app's frame, and it is what the probe
    arm's frame check (gsv.frame_covers_pano, #74 review item 1) looks for before the fan-out."""
    black = jpeg_bytes(0)
    return lambda url, session, stream=False: io.BytesIO(tile if '&x=0&y=0&' in url else black)


def jpeg_bytes(shade):
    buf = io.BytesIO()
    Image.new('RGB', (512, 512), (shade, shade, shade)).save(buf, 'jpeg')
    return buf.getvalue()


class TestAtomicOutputPath:
    def test_success_renames_into_place(self, tmp_path):
        final = str(tmp_path / 'pano.jpg')

        with atomic_output_path(final) as tmp:
            assert tmp == final + '.part'
            with open(tmp, 'wb') as f:
                f.write(b'payload')

        assert open(final, 'rb').read() == b'payload'
        assert not os.path.exists(final + '.part')

    def test_failure_leaves_neither_the_final_file_nor_the_part(self, tmp_path):
        final = str(tmp_path / 'pano.jpg')

        with pytest.raises(OSError):
            with atomic_output_path(final) as tmp:
                with open(tmp, 'wb') as f:
                    f.write(b'half a jpeg')
                raise OSError(28, 'No space left on device')

        assert not os.path.exists(final), "a truncated file here would be read as a completed download"
        assert not os.path.exists(final + '.part'), "debris would otherwise accumulate forever"

    def test_a_killed_run_cleans_up_too(self, tmp_path):
        """SIGTERM is translated to SystemExit, which is a BaseException - the cleanup must still fire."""
        final = str(tmp_path / 'pano.jpg')

        with pytest.raises(SystemExit):
            with atomic_output_path(final) as tmp:
                open(tmp, 'wb').write(b'partial')
                raise SystemExit(143)

        assert not os.path.exists(final)
        assert not os.path.exists(final + '.part')

    def test_a_part_file_that_was_never_created_does_not_mask_the_real_error(self, tmp_path):
        """Failing before the first byte is written is the common case, not an exotic one: a 404, an expired
        signed URL, or a full store all abort before the open. The cleanup's own os.remove then fails, and
        if that FileNotFoundError escaped it would replace the real cause in scrape.log with a message about
        a temp file - sending whoever reads it to look in entirely the wrong place.
        """
        final = str(tmp_path / 'pano.jpg')

        with pytest.raises(RuntimeError, match='the actual cause'):
            with atomic_output_path(final):
                raise RuntimeError('the actual cause')

        assert not os.path.exists(final)
        assert not os.path.exists(final + '.part')

    def test_no_overwrite_refuses_an_existing_target(self, tmp_path):
        """#185: archive imagery written after a long fetch must never replace a file that appeared meanwhile.
        The target is created INSIDE the `with` body - the fan-out's minutes - so the check must run at the
        rename, not at entry. The default still replaces, as every existing caller expects."""
        final = str(tmp_path / 'pano.native')

        with pytest.raises(FileExistsError):
            with atomic_output_path(final, overwrite=False) as tmp:
                with open(tmp, 'wb') as f:
                    f.write(b'new bytes')
                with open(final, 'wb') as f:
                    f.write(b'someone else')

        assert open(final, 'rb').read() == b'someone else'
        assert not os.path.exists(final + '.part')

        with atomic_output_path(final) as tmp:
            with open(tmp, 'wb') as f:
                f.write(b'replaced')
        assert open(final, 'rb').read() == b'replaced'

    @posix_only
    def test_the_renamed_file_is_group_writable(self, tmp_path):
        final = str(tmp_path / 'pano.jpg')

        with atomic_output_path(final) as tmp:
            open(tmp, 'wb').write(b'payload')

        assert os.stat(final).st_mode & 0o777 == 0o664


class TestDownloadResultIsARealEnum:
    """#52 item 2. `DownloadResult` was a hand-rolled class whose members were tuple indices, which cost
    three things the stdlib gives away: `skipped` was 0 and therefore FALSY (so `if result:` anywhere
    misclassifies it), a typo'd member raised `ValueError` from inside `__getattr__` rather than
    `AttributeError` (so `hasattr` RAISED instead of returning False, and the message never named the
    attribute), and members printed into logs as bare ints."""

    def test_no_member_is_falsy(self):
        """The one that could have silently misclassified a pano: 'skipped' was index 0."""
        for member in DownloadResult:
            assert member, f"{member!r} is falsy; `if result:` would misread it"

    def test_a_typo_raises_attribute_error_naming_the_attribute(self):
        with pytest.raises(AttributeError, match='sucess'):
            DownloadResult.sucess

    def test_hasattr_answers_instead_of_raising(self):
        assert hasattr(DownloadResult, 'success')
        assert not hasattr(DownloadResult, 'sucess')

    def test_members_identify_themselves_in_logs(self):
        """A log line carrying a bare 2 says nothing; the point of the enum is that the name travels."""
        assert 'fallback_success' in repr(DownloadResult.fallback_success)

    def test_the_four_outcomes_are_distinct(self):
        members = [DownloadResult.skipped, DownloadResult.success,
                   DownloadResult.fallback_success, DownloadResult.failure]
        assert len(set(members)) == 4


class FakeResponse:
    # Mirrors requests: case-insensitive headers, and is_redirect needs a Location header.
    REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

    def __init__(self, status_code=200, payload=None, body=None, chunks=None, headers=None):
        self.status_code = status_code
        self._payload = payload
        self.text = body or ''
        self._chunks = chunks or []
        self.headers = requests.structures.CaseInsensitiveDict(headers or {})
        self.closed = False

    def close(self):
        self.closed = True

    @property
    def is_redirect(self):
        return 'location' in self.headers and self.status_code in self.REDIRECT_STATUSES

    def json(self):
        if self._payload is None:
            raise ValueError('not JSON')
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError('%s' % self.status_code, response=self)

    def iter_content(self, chunk_size=None):
        # Like a real response, a closed one can't be read.
        if self.closed:
            raise RuntimeError('iter_content on a closed response')
        for chunk in self._chunks:
            if isinstance(chunk, Exception):
                raise chunk
            yield chunk


class FakeSession:
    """Returns queued responses in order; records the whole call, headers merged the way a real
    requests.Session merges them.

    `calls` carries the kwargs, because WHERE a secret rides - params or headers - is the thing
    TestTheTokenStaysOutOfURLs has to see, and the url argument alone cannot show it.

    `headers` mirrors requests.Session.headers: a real session merges its own session-level defaults with
    whatever headers a call passes, request headers winning on conflict. Without this, the natural DRY-up of
    download_single_pano's two identical-shaped `session.get(...)` calls - `_session()` setting
    `session.headers['Authorization']` once instead of passing `headers=` per call - would send the token to
    the CDN on every image request while TestTheTokenStaysOutOfURLs kept passing, because nothing here would
    ever see a session-level default; only its sibling's `kwargs['headers']` assertion happened to catch it,
    incidentally (2026-09 PR #100 review, finding 6).
    """

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []
        self.headers = {}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    # requests' own method, so a Location is read exactly as in production.
    get_redirect_target = requests.Session.get_redirect_target

    def get(self, url, **kwargs):
        merged_headers = {**self.headers, **(kwargs.get('headers') or {})}
        if merged_headers:
            kwargs = {**kwargs, 'headers': merged_headers}
        self.calls.append((url, kwargs))
        return self.responses.pop(0)


@pytest.fixture
def mapillary_token(monkeypatch):
    monkeypatch.setenv(downloaders.mapillary.TOKEN_ENV_VAR, 'test-token')


class TestMapillaryPermanentVerdicts:
    """These are properties of the PANO, so they ledger downloaded=0 and are never re-attempted."""

    def test_unknown_image_id_is_permanent(self, monkeypatch, tmp_path, mapillary_token):
        monkeypatch.setattr(downloaders.mapillary, '_session',
                            lambda: FakeSession(FakeResponse(status_code=404)))

        assert downloaders.mapillary.download_single_pano(str(tmp_path), MAPILLARY_PANO) \
            == DownloadResult.failure

    @pytest.mark.parametrize('response', [
        FakeResponse(status_code=404, payload=None, body='<html>404</html>'),
        FakeResponse(status_code=404, payload=OBSERVED_MAPILLARY_NOT_FOUND_2026_09_06['id 1'][1]),
        FakeResponse(status_code=404, payload={}),
    ], ids=['not JSON', 'a does-not-exist envelope', 'empty object'])
    def test_a_404_stays_permanent_unless_its_body_carries_the_auth_signature(self, monkeypatch, tmp_path,
                                                                             mapillary_token, response):
        """A Meta-style API puts an envelope on every error status, a genuine "does not exist" included, so an
        envelope on a 404 is not a counter-signal by itself: refusing any envelope here would stop a retired
        image from ever ledgering and re-request it nightly forever. Only the measured auth signature
        overrides the status - see TestMapillaryTransientConditions."""
        monkeypatch.setattr(downloaders.mapillary, '_session', lambda: FakeSession(response))

        assert downloaders.mapillary.download_single_pano(str(tmp_path), MAPILLARY_PANO) \
            == DownloadResult.failure

    @pytest.mark.parametrize('body', [{'id': MAPILLARY_PANO['pano_id']},
                                      {'id': MAPILLARY_PANO['pano_id'], 'thumb_original_url': ''}],
                             ids=['field absent', 'field empty'])
    def test_missing_original_rendition_is_permanent(self, monkeypatch, tmp_path, mapillary_token, body):
        """Mapillary names the image we asked about and publishes no original-resolution rendition for it.
        The body used to be a bare {} here; since #99 the verdict needs the record to name the image, and a
        {} raises instead - see TestMapillaryErrorEnvelopes."""
        monkeypatch.setattr(downloaders.mapillary, '_session',
                            lambda: FakeSession(FakeResponse(payload=body)))

        assert downloaders.mapillary.download_single_pano(str(tmp_path), MAPILLARY_PANO) \
            == DownloadResult.failure


class TestMapillaryTransientConditions:
    """These are properties of the RUN. Returning failure would ledger them permanently - an expired token
    for one night would blacklist every Mapillary pano in the city - so they must raise instead (#41)."""

    # Only 404 is permanent; every other non-200 must raise. Parametrised over a SPREAD rather than the
    # statuses we happen to have seen, because the last gap here was exactly that kind of omission. The list
    # was [401, 403, 500] on the reasoning that those are what a bad token produces; when richmond-va's token
    # stopped working, graph.mapillary.com answered 400 - the one status not covered. The code deployed then
    # predated this contract and ledgered any non-200 as permanent, so it wrote off 162 panos as "Mapillary
    # has no image" (161 of them wrongly - the 162nd was an id that had since left the corpus). The city sat
    # at 21 of 182 until pano_id_log.csv was hand-edited on the store (2026-09-01), because replacing the
    # token recovered nothing on its own. Pinning the rule rather than the observed instances is what stops
    # the next unanticipated status - 402, 410, 451 - from being another gap.
    #
    # 500 is a contract case, not a wire case: _session()'s status_forcelist retries 429/500/502/503/504, so
    # in production those surface as RetryError rather than HTTPError. FakeSession bypasses the adapter.
    # 400/401/403 are the ones that reach raise_for_status() for real.
    @pytest.mark.parametrize('status', [400, 401, 402, 403, 410, 422, 451, 500])
    def test_metadata_http_errors_raise(self, monkeypatch, tmp_path, mapillary_token, status):
        monkeypatch.setattr(downloaders.mapillary, '_session',
                            lambda: FakeSession(FakeResponse(status_code=status)))

        with pytest.raises(requests.HTTPError):
            downloaders.mapillary.download_single_pano(str(tmp_path), MAPILLARY_PANO)

    @pytest.mark.parametrize('condition', sorted(OBSERVED_MAPILLARY_NOT_FOUND_2026_09_06))
    def test_mapillarys_measured_does_not_exist_answer_raises_and_is_not_ledgered(
            self, monkeypatch, tmp_path, mapillary_token, condition):
        """Measured 2026-09-06: an id Mapillary does not have gets a 400, not a 404, with code 100 / subcode 33
        and a message that itself conflates "does not exist" with "missing permissions". A token lacking
        scope would produce that body for every pano - the 2026-09-01 incident by another route - so it is a
        condition of the run until a run-level breaker bounds the damage of treating it as a verdict. The
        cost of this decision is one request per retired image per night; the alternative was 9,229 false
        rows. Pinned so that changing it is a decision, not a drift."""
        status, envelope = OBSERVED_MAPILLARY_NOT_FOUND_2026_09_06[condition]
        monkeypatch.setattr(downloaders.mapillary, '_session',
                            lambda: FakeSession(FakeResponse(status_code=status, payload=envelope)))

        with pytest.raises(requests.HTTPError):
            downloaders.mapillary.download_single_pano(str(tmp_path), MAPILLARY_PANO)

        assert os.listdir(tmp_path / MAPILLARY_PANO['pano_id'][:2]) == []

    @pytest.mark.parametrize('condition', sorted(OBSERVED_MAPILLARY_AUTH_FAILURES_2026_09_05))
    def test_a_404_carrying_the_auth_signature_raises_instead_of_ledgering(self, monkeypatch, tmp_path,
                                                                          mapillary_token, condition):
        """404 was the one status left where an envelope produced a permanent row: refused at the status
        everywhere else, refused at the body on a 200, trusted unread here. A token that cannot see the image
        is a condition of the run at any status. Unmeasured - the real 404 body is on the pre-merge check
        list - so keyed on the signature every measured auth failure carried, not on any envelope."""
        _, envelope = OBSERVED_MAPILLARY_AUTH_FAILURES_2026_09_05[condition]
        monkeypatch.setattr(downloaders.mapillary, '_session',
                            lambda: FakeSession(FakeResponse(status_code=404, payload=envelope)))

        with pytest.raises(downloaders.mapillary.MapillaryErrorResponse) as excinfo:
            downloaders.mapillary.download_single_pano(str(tmp_path), MAPILLARY_PANO)

        assert '404' in str(excinfo.value) and '190' in str(excinfo.value)
        assert os.listdir(tmp_path / MAPILLARY_PANO['pano_id'][:2]) == []

    def test_the_auth_signature_is_either_measured_half_and_nothing_wider(self):
        """Both halves are measured: code 190 arrived under two different types, and OAuthException is where
        Meta files every token problem. A does-not-exist envelope, a non-object error, or no envelope at all
        must stay on the permanent side, or a retired image is re-requested nightly forever."""
        is_auth = downloaders.mapillary.is_auth_envelope

        assert is_auth({'error': {'type': 'OAuthException', 'code': 102, 'message': 'Session expired'}})
        assert is_auth({'error': {'type': 'MLYApiException', 'code': '190'}})
        for condition, (_, envelope) in OBSERVED_MAPILLARY_AUTH_FAILURES_2026_09_05.items():
            assert is_auth(envelope), condition

        for condition, (_, envelope) in OBSERVED_MAPILLARY_NOT_FOUND_2026_09_06.items():
            assert not is_auth(envelope), condition
        assert not is_auth({'error': {'type': 'GraphMethodException', 'code': 100,
                                      'message': "Object with ID '1' does not exist"}})
        assert not is_auth({'error': 'Invalid token'})
        assert not is_auth({'id': '123456789012345'})
        assert not is_auth({})
        assert not is_auth([])
        assert not is_auth(None)

    def test_a_non_json_metadata_body_raises(self, monkeypatch, tmp_path, mapillary_token):
        """A proxy error page or a body truncated in flight - not a verdict on the pano."""
        monkeypatch.setattr(downloaders.mapillary, '_session',
                            lambda: FakeSession(FakeResponse(payload=None, body='<html>502</html>')))

        with pytest.raises(ValueError):
            downloaders.mapillary.download_single_pano(str(tmp_path), MAPILLARY_PANO)

    def test_an_expired_signed_image_url_raises(self, monkeypatch, tmp_path, mapillary_token):
        session = FakeSession(FakeResponse(payload=HEALTHY_MAPILLARY_METADATA),
                              FakeResponse(status_code=403))
        monkeypatch.setattr(downloaders.mapillary, '_session', lambda: session)

        with pytest.raises(requests.HTTPError):
            downloaders.mapillary.download_single_pano(str(tmp_path), MAPILLARY_PANO)

    def test_a_missing_token_raises_rather_than_blacklisting_the_corpus(self, monkeypatch, tmp_path):
        monkeypatch.delenv(downloaders.mapillary.TOKEN_ENV_VAR, raising=False)

        with pytest.raises(RuntimeError, match=downloaders.mapillary.TOKEN_ENV_VAR):
            downloaders.mapillary.download_single_pano(str(tmp_path), MAPILLARY_PANO)

    def test_a_dying_stream_leaves_no_file_to_mistake_for_success(self, monkeypatch, tmp_path,
                                                                  mapillary_token):
        """The regression this guards: with no ledger row written (#41), the NEXT run reaches the
        os.path.isfile() check - so a truncated .jpg left here would be reported as a completed download."""
        session = FakeSession(
            FakeResponse(payload=HEALTHY_MAPILLARY_METADATA),
            FakeResponse(chunks=[b'\xff\xd8\xff\xe0 partial',
                                 requests.ConnectionError('connection reset mid-stream')]))
        monkeypatch.setattr(downloaders.mapillary, '_session', lambda: session)

        with pytest.raises(requests.ConnectionError):
            downloaders.mapillary.download_single_pano(str(tmp_path), MAPILLARY_PANO)

        assert os.listdir(tmp_path / '12') == []

    def test_a_healthy_download_still_lands(self, monkeypatch, tmp_path, mapillary_token):
        session = FakeSession(FakeResponse(payload=HEALTHY_MAPILLARY_METADATA),
                              FakeResponse(chunks=[jpeg_bytes(120)]))
        monkeypatch.setattr(downloaders.mapillary, '_session', lambda: session)

        assert downloaders.mapillary.download_single_pano(str(tmp_path), MAPILLARY_PANO) \
            == DownloadResult.success
        assert os.listdir(tmp_path / '12') == ['%s.jpg' % MAPILLARY_PANO['pano_id']]

    def test_an_integer_id_in_the_record_still_names_the_image(self, monkeypatch, tmp_path, mapillary_token):
        """The comparison is str() on both sides. The API quotes the id (live check 2026-09-06) and every other
        body in this file does too, so a bare != passed the whole battery - and would raise for every
        Mapillary pano forever the day the quotes go, with a scrape.log line that looks like a match (#46)."""
        body = {'id': int(MAPILLARY_PANO['pano_id']),
                'thumb_original_url': HEALTHY_MAPILLARY_METADATA['thumb_original_url']}
        session = FakeSession(FakeResponse(payload=body), FakeResponse(chunks=[jpeg_bytes(120)]))
        monkeypatch.setattr(downloaders.mapillary, '_session', lambda: session)

        assert downloaders.mapillary.download_single_pano(str(tmp_path), MAPILLARY_PANO) \
            == DownloadResult.success

    def test_a_200_image_body_that_is_not_a_jpeg_is_refused_before_it_can_become_the_resume_marker(
            self, monkeypatch, tmp_path, mapillary_token):
        """The mirror of the metadata check, on the success side, where it matters more: a saved .jpg IS the
        resume marker, so an HTML error page from the signed-URL edge would be permanent with no ledger row
        to edit, and an error per label in the cropper every night."""
        session = FakeSession(FakeResponse(payload=HEALTHY_MAPILLARY_METADATA),
                              FakeResponse(chunks=[b'<!DOCTYPE html><html><body>403 Forbidden</body></html>']))
        monkeypatch.setattr(downloaders.mapillary, '_session', lambda: session)

        with pytest.raises(downloaders.mapillary.MapillaryErrorResponse):
            downloaders.mapillary.download_single_pano(str(tmp_path), MAPILLARY_PANO)

        assert os.listdir(tmp_path / '12') == []


class TestTheTokenIsNormalisedOnRead:
    """`_token()` strips the raw environment value once, so is_token_set() and the header build can never
    disagree about what counts as "set" (2026-09 PR #100 review, findings 1 and 12).
    """

    def test_a_trailing_newline_is_stripped_before_it_reaches_the_header(self, monkeypatch, tmp_path):
        """Left unstripped, this exact value makes requests.Session.get() raise InvalidHeader, whose
        message embeds the header value VERBATIM - the malformed-token leak finding 1 exists to close."""
        monkeypatch.setenv(downloaders.mapillary.TOKEN_ENV_VAR, 'test-token\n')
        # The shared healthy body, not a bare {'thumb_original_url': ...}: since #99 a metadata body has to
        # name the image it describes, so a hand-rolled one without `id` is refused before the header this
        # test is about can be asserted on.
        session = FakeSession(FakeResponse(payload=HEALTHY_MAPILLARY_METADATA),
                              FakeResponse(chunks=[jpeg_bytes(120)]))
        monkeypatch.setattr(downloaders.mapillary, '_session', lambda: session)

        downloaders.mapillary.download_single_pano(str(tmp_path), MAPILLARY_PANO)

        assert session.calls[0][1]['headers'] == {'Authorization': 'OAuth test-token'}

    def test_a_whitespace_only_token_counts_as_unset(self, monkeypatch):
        monkeypatch.setenv(downloaders.mapillary.TOKEN_ENV_VAR, '   ')

        assert downloaders.mapillary.is_token_set() is False

    def test_a_whitespace_only_token_raises_rather_than_401ing_every_pano_all_night(self, monkeypatch,
                                                                                    tmp_path):
        """Finding 12: bool(' ') is True, so without the strip filter_supported_sources would keep the
        city's Mapillary panos in the run and every one would 401 nightly forever with nothing permanent
        ever ledgered."""
        monkeypatch.setenv(downloaders.mapillary.TOKEN_ENV_VAR, '   ')

        with pytest.raises(RuntimeError, match=downloaders.mapillary.TOKEN_ENV_VAR):
            downloaders.mapillary.download_single_pano(str(tmp_path), MAPILLARY_PANO)


class TestMapillaryErrorEnvelopes:
    """#99. A permanent verdict has to rest on Mapillary AFFIRMING it knows the image, never on a field being
    absent from whatever came back.

    The 2026-09-01 incident wrote 161 false downloaded=0 rows through a 400, and every auth failure measured
    since (OBSERVED_MAPILLARY_AUTH_FAILURES_2026_09_05) is likewise a non-200 that already raises. What was
    still open was the other branch: a 200 whose body lacked thumb_original_url was read as "no rendition
    exists" and ledgered. Any condition that ever answers 200 with an error envelope, or with a body that is
    not the record asked for, would therefore write off every pano attempted that night - and richmond-va is
    9,229 panos on one token. None of these bodies is a property of the pano, so all of them raise (#41).
    """

    @pytest.mark.parametrize('condition', sorted(OBSERVED_MAPILLARY_AUTH_FAILURES_2026_09_05))
    def test_an_error_envelope_raises_even_on_a_200(self, monkeypatch, tmp_path, mapillary_token, condition):
        _, envelope = OBSERVED_MAPILLARY_AUTH_FAILURES_2026_09_05[condition]
        monkeypatch.setattr(downloaders.mapillary, '_session',
                            lambda: FakeSession(FakeResponse(status_code=200, payload=envelope)))

        with pytest.raises(downloaders.mapillary.MapillaryErrorResponse) as excinfo:
            downloaders.mapillary.download_single_pano(str(tmp_path), MAPILLARY_PANO)

        # scrape.log gets str(e), so the line has to say what Mapillary said: type and code are what a
        # reader would search the API docs for.
        assert envelope['error']['type'] in str(excinfo.value)
        assert '190' in str(excinfo.value)

    @pytest.mark.parametrize('condition', sorted(c for c, (status, _) in OBSERVED_MAPILLARY_AUTH_FAILURES_2026_09_05
                                                 .items() if status < 500))
    def test_every_measured_auth_failure_is_refused_as_measured(self, monkeypatch, tmp_path, mapillary_token,
                                                                condition):
        """As measured, each one is a non-200 carrying the auth signature. Since #239 the body is read before the
        status is raised for, so each is MapillaryTokenRefused - what the push-back stop counts as 'token
        refused' - rather than a bare HTTPError. Still a raise, so still unledgered. The test above is what
        covers the shape nobody has measured. The 500 is left out: FakeSession bypasses the retry adapter, and
        in production a 500 exhausts it and arrives as a RetryError, which is not counted (see
        test_a_refused_token_answering_500_is_a_retry_error_and_not_counted)."""
        status, envelope = OBSERVED_MAPILLARY_AUTH_FAILURES_2026_09_05[condition]
        monkeypatch.setattr(downloaders.mapillary, '_session',
                            lambda: FakeSession(FakeResponse(status_code=status, payload=envelope)))

        with pytest.raises(downloaders.mapillary.MapillaryTokenRefused) as excinfo:
            downloaders.mapillary.download_single_pano(str(tmp_path), MAPILLARY_PANO)

        assert downloaders.mapillary.pushback_reason(excinfo.value) == 'token refused'
        assert '190' in str(excinfo.value)

    @pytest.mark.parametrize('body', [{}, {'thumb_original_url': None}, {'id': '999999999999999'},
                                      {'data': []}], ids=['empty', 'null url, no id', 'another image', 'a list'])
    def test_a_body_that_does_not_name_this_image_cannot_ledger_it(self, monkeypatch, tmp_path,
                                                                   mapillary_token, body):
        """An empty {} used to be THE permanent case. "No rendition" now needs the record to name the image
        it describes; a body that names none, or a different one, is not evidence about this pano."""
        monkeypatch.setattr(downloaders.mapillary, '_session',
                            lambda: FakeSession(FakeResponse(status_code=200, payload=body)))

        with pytest.raises(downloaders.mapillary.MapillaryErrorResponse) as excinfo:
            downloaders.mapillary.download_single_pano(str(tmp_path), MAPILLARY_PANO)

        assert MAPILLARY_PANO['pano_id'] in str(excinfo.value)

    def test_an_envelope_whose_error_is_not_an_object_still_raises_and_still_says_why(
            self, monkeypatch, tmp_path, mapillary_token):
        """The envelope's shape is Mapillary's to change. `error` being present is the signal; what is inside
        it only decides what scrape.log says."""
        monkeypatch.setattr(downloaders.mapillary, '_session',
                            lambda: FakeSession(FakeResponse(status_code=200, payload={'error': 'Invalid token'})))

        with pytest.raises(downloaders.mapillary.MapillaryErrorResponse) as excinfo:
            downloaders.mapillary.download_single_pano(str(tmp_path), MAPILLARY_PANO)

        assert 'Invalid token' in str(excinfo.value)

    def test_an_envelope_wins_over_a_url_in_the_same_body(self, monkeypatch, tmp_path, mapillary_token):
        """`error` is checked first, not only when the URL is absent. Every measured envelope lacks the URL, so
        an implementation that follows any URL it finds passed the whole battery - and would store whatever
        that URL serves as the pano, out of a body that is saying the token is bad."""
        _, envelope = OBSERVED_MAPILLARY_AUTH_FAILURES_2026_09_05['malformed token (MLY|bogus)']
        body = dict(envelope, id=MAPILLARY_PANO['pano_id'], thumb_original_url='https://cdn.example/x.jpg')
        session = FakeSession(FakeResponse(status_code=200, payload=body),
                              FakeResponse(chunks=[jpeg_bytes(120)]))
        monkeypatch.setattr(downloaders.mapillary, '_session', lambda: session)

        with pytest.raises(downloaders.mapillary.MapillaryErrorResponse):
            downloaders.mapillary.download_single_pano(str(tmp_path), MAPILLARY_PANO)

        assert [url for url, _ in session.calls] == ['%s/%s' % (downloaders.mapillary.GRAPH_API_BASE, MAPILLARY_PANO['pano_id'])], \
            'the URL in an error body must not be fetched'

    @pytest.mark.parametrize('payload', [
        {'error': {'type': 'OAuthException', 'code': 190, 'message': 'M' * 100_000}},
        {'error': {'type': 'T' * 100_000, 'code': 190, 'message': 'Invalid OAuth 2.0 Access Token'}},
        {'error': {'type': 'OAuthException', 'code': 'C' * 100_000, 'message': 'Invalid OAuth 2.0 Access Token'}},
        {'id': '9' * 100_000},
    ], ids=['message', 'type', 'code', 'id'])
    def test_what_reaches_scrape_log_is_bounded(self, payload):
        """DownloadRunner logs str(e) per raised pano into a 10 MB x 3 rotation. 9,229 panos times an uncapped
        HTML blob is ~900 MB into a 40 MB window: the night's own diagnosis rotates away.

        EVERY field of the envelope, not just `message`. The first cap covered `message` and `id` and left
        `type` and `code` formatted with a bare %s - measured at 100,080 characters for one pano - even
        though all four arrive by the same route, an untrusted JSON body. A `type` carrying a class name or
        an HTML fragment from a proxy is if anything likelier than a 100 KB `message` from Mapillary itself.
        """
        with pytest.raises(downloaders.mapillary.MapillaryErrorResponse) as excinfo:
            downloaders.mapillary.original_rendition_url(payload, MAPILLARY_PANO['pano_id'])

        assert len(str(excinfo.value)) < 400

    @pytest.mark.parametrize('body', [[], 'a string', 42, True], ids=['list', 'string', 'number', 'bool'])
    def test_a_json_body_that_is_not_an_object_raises(self, monkeypatch, tmp_path, mapillary_token, body):
        """Valid JSON is not the same as the record asked for: a proxy or a CDN error page can be either."""
        monkeypatch.setattr(downloaders.mapillary, '_session',
                            lambda: FakeSession(FakeResponse(status_code=200, payload=body)))

        with pytest.raises(downloaders.mapillary.MapillaryErrorResponse):
            downloaders.mapillary.download_single_pano(str(tmp_path), MAPILLARY_PANO)

    def test_a_refused_body_leaves_nothing_on_disk(self, monkeypatch, tmp_path, mapillary_token):
        """No image was fetched, so there is nothing for the next run to mistake for a completed download."""
        _, envelope = OBSERVED_MAPILLARY_AUTH_FAILURES_2026_09_05['malformed token (MLY|bogus)']
        monkeypatch.setattr(downloaders.mapillary, '_session',
                            lambda: FakeSession(FakeResponse(status_code=200, payload=envelope)))

        with pytest.raises(downloaders.mapillary.MapillaryErrorResponse):
            downloaders.mapillary.download_single_pano(str(tmp_path), MAPILLARY_PANO)

        assert os.listdir(tmp_path / MAPILLARY_PANO['pano_id'][:2]) == []

    def test_the_error_is_transient_under_the_dispatcher_contract(self):
        """download_panorama_images treats any Exception as transient; a BaseException would escape that
        contract, and an HTTPError would read in scrape.log as a status failure it is not."""
        assert issubclass(downloaders.mapillary.MapillaryErrorResponse, Exception)
        assert not issubclass(downloaders.mapillary.MapillaryErrorResponse, requests.HTTPError)


class TestTheTokenStaysOutOfURLs:
    """A token in the query string is a token in the logs, and these logs are not private.

    `scrape.log` is written to the SHARED pano store, and DownloadRunner logs `str(e)` for every failed
    pano. requests puts the full URL into an HTTPError's message, so `params={'access_token': ...}` writes
    the live secret into that file in cleartext. Not hypothetical: a production city's `scrape.log`
    carried a live token after the 2026-09-01 run whose own token had expired. Header auth is the form Graph API
    v4 documents, and was confirmed against the live API (HTTP 200, thumb_original_url returned) before
    this change landed.
    """

    @staticmethod
    def _url_on_the_wire(call):
        """Build the URL through requests' OWN machinery, so this test cannot pass by construction.

        Asserting on the bare `url` argument would be vacuous - it never holds the token either way,
        since params are merged in at prepare() time. Preparing the request is precisely what makes
        putting access_token back into params fail here.
        """
        url, kwargs = call
        return requests.Request('GET', url, params=kwargs.get('params')).prepare().url

    def _healthy_session(self, monkeypatch):
        session = FakeSession(FakeResponse(payload=HEALTHY_MAPILLARY_METADATA),
                              FakeResponse(chunks=[jpeg_bytes(120)]))
        monkeypatch.setattr(downloaders.mapillary, '_session', lambda: session)
        return session

    def test_the_metadata_url_never_carries_the_token(self, monkeypatch, tmp_path, mapillary_token):
        session = self._healthy_session(monkeypatch)

        downloaders.mapillary.download_single_pano(str(tmp_path), MAPILLARY_PANO)

        wire_url = self._url_on_the_wire(session.calls[0])
        assert 'test-token' not in wire_url
        # The request still has to ask for the fields it needs, or "no token in the URL" is trivially
        # satisfiable by sending no params at all. `id` is asked for so that a "no rendition" verdict can
        # require the record to name the image it describes (#99); requests percent-encodes the comma.
        assert 'fields=id%2Cthumb_original_url' in wire_url

    def test_the_token_is_still_sent_as_an_oauth_header(self, monkeypatch, tmp_path, mapillary_token):
        """The other half: dropping the token entirely would also pass the test above, and would take
        every Mapillary pano in the city down with a 401 the next night."""
        session = self._healthy_session(monkeypatch)

        downloaders.mapillary.download_single_pano(str(tmp_path), MAPILLARY_PANO)

        assert session.calls[0][1]['headers'] == {'Authorization': 'OAuth test-token'}

    def test_the_signed_image_url_is_fetched_with_no_credentials_of_ours(self, monkeypatch, tmp_path,
                                                                        mapillary_token):
        """The CDN URL is already signed and short-lived; sending our token to it would widen the blast
        radius of a leak from one metadata URL to every image request."""
        session = self._healthy_session(monkeypatch)

        downloaders.mapillary.download_single_pano(str(tmp_path), MAPILLARY_PANO)

        assert 'test-token' not in str(session.calls[1])


class TestFakeSessionModelsSessionLevelHeaderDefaults:
    """FakeSession.headers itself (2026-09 PR #100 review, finding 6) - not download_single_pano, which
    never sets it today. This pins the fake's own merge behaviour so a later change to FakeSession.get()
    can't silently drop it and defang TestTheTokenStaysOutOfURLs against the DRY-up finding 6 describes.
    """

    def test_a_session_level_default_is_merged_into_the_call(self):
        session = FakeSession(FakeResponse(status_code=200))
        session.headers['Authorization'] = 'OAuth session-level-token'

        session.get('https://example.invalid')

        assert session.calls[0][1]['headers'] == {'Authorization': 'OAuth session-level-token'}

    def test_a_per_call_header_overrides_the_session_default(self):
        session = FakeSession(FakeResponse(status_code=200))
        session.headers['Authorization'] = 'OAuth session-level-token'

        session.get('https://example.invalid', headers={'Authorization': 'OAuth per-call-token'})

        assert session.calls[0][1]['headers'] == {'Authorization': 'OAuth per-call-token'}


class TestTokenRedactionFilter:
    """`downloaders.mapillary.TokenRedactionFilter`, wired onto DownloadRunner's one log handler in
    configure_logging (2026-09 PR #100 review, finding 2). Exercised here directly against LogRecord, not
    through caplog: caplog captures records via its OWN handler, so a filter added only to the production
    RotatingFileHandler would never touch what caplog sees, and testing through caplog would silently prove
    nothing about this filter. tests/test_download_runner.py's
    test_configure_logging_redacts_the_token_from_scrape_log covers the wiring, by reading scrape.log itself
    back after a real configure_logging() call - this class covers the filter's own behaviour.
    """

    @staticmethod
    def _record(msg, args=()):
        return logging.LogRecord('test', logging.ERROR, __file__, 1, msg, args, None)

    def test_the_token_is_redacted_out_of_a_bare_message(self, monkeypatch):
        monkeypatch.setenv(downloaders.mapillary.TOKEN_ENV_VAR, 'secret123')
        record = self._record('token leaked: secret123')

        assert downloaders.mapillary.TokenRedactionFilter().filter(record) is True
        assert record.getMessage() == 'token leaked: <redacted>'

    def test_the_token_is_redacted_out_of_a_percent_style_argument(self, monkeypatch):
        """The DownloadRunner.py:376 shape this exists for: logging.error('... %s', pano_id, str(e))."""
        monkeypatch.setenv(downloaders.mapillary.TOKEN_ENV_VAR, 'secret123')
        record = self._record('Failed to download pano %s due to error %s',
                              args=('123456789012345', "InvalidHeader: ...'OAuth secret123\\n'"))

        assert downloaders.mapillary.TokenRedactionFilter().filter(record) is True
        assert 'secret123' not in record.getMessage()
        assert record.args[0] == '123456789012345'  # the non-secret argument is untouched

    def test_a_dict_style_argument_is_also_redacted(self, monkeypatch):
        """logging accepts a single Mapping argument for %(name)s-style formatting; LogRecord unwraps a
        one-element args tuple holding a Mapping into that Mapping directly, so record.args isn't a tuple
        at all in this case - the filter has to handle both shapes."""
        monkeypatch.setenv(downloaders.mapillary.TOKEN_ENV_VAR, 'secret123')
        record = self._record('token: %(token)s', args=({'token': 'secret123'},))

        assert downloaders.mapillary.TokenRedactionFilter().filter(record) is True
        assert record.getMessage() == 'token: <redacted>'

    def test_no_token_set_is_a_no_op(self, monkeypatch):
        monkeypatch.delenv(downloaders.mapillary.TOKEN_ENV_VAR, raising=False)
        record = self._record('nothing to redact here')

        assert downloaders.mapillary.TokenRedactionFilter().filter(record) is True
        assert record.getMessage() == 'nothing to redact here'

    def test_a_whitespace_only_token_does_not_corrupt_every_message(self, monkeypatch):
        """The other half of the .strip() fix (finding 12): '' must never reach str.replace, or it would
        insert '<redacted>' between every character of every log line in the process."""
        monkeypatch.setenv(downloaders.mapillary.TOKEN_ENV_VAR, '   ')
        record = self._record('an ordinary message')

        assert downloaders.mapillary.TokenRedactionFilter().filter(record) is True
        assert record.getMessage() == 'an ordinary message'


class TestGsvAtomicSave:
    """The GSV path stitches tiles in memory and writes one JPEG at the end; that write is where a full store
    or a killed container leaves a stub behind."""

    @pytest.fixture
    def stitchable(self, monkeypatch):
        """Stub the two zoom probes and the tile fan-out so the stitch reaches its save with no network.

        The tile is encoded once, up front: a test that patches Image.Image.save to fail would otherwise
        break this helper too.
        """
        tile = jpeg_bytes(120)
        monkeypatch.setattr(gsv_tiles, '_get_response', probe_serving(tile))
        # Photometa is asked first since #74; making it unavailable routes this onto the probe above, and
        # keeps a real request (streetlevel is installed in CI) out of the suite.
        monkeypatch.setattr(downloaders.gsv, '_fetch_image_levels', photometa_unavailable)

        # The fan-out hands back (x, y, jpeg_bytes) per tile, one entry per requested grid position
        # (#44/#45 replaced the old ['<x> <y>', bytes] pairs). Stubbing _download_tiles rather than
        # asyncio.run keeps this at the module's own seam.
        async def fake_download_tiles(tiles):
            return [(x, y, tile) for x, y, _url in tiles]

        monkeypatch.setattr(gsv_tiles, '_download_tiles', fake_download_tiles)

    def test_a_healthy_pano_is_written(self, tmp_path, stitchable):
        assert downloaders.gsv.download_single_pano(str(tmp_path), GSV_PANO) == DownloadResult.success
        assert os.listdir(tmp_path / 'gs') == ['%s.jpg' % GSV_PANO['pano_id']]

    def test_a_failed_save_leaves_no_file_to_mistake_for_success(self, monkeypatch, tmp_path, stitchable):
        def full_disk(self, fp, *args, **kwargs):
            with open(fp, 'wb') as f:
                f.write(b'\xff\xd8\xff\xe0 truncated')
            raise OSError(28, 'No space left on device')

        monkeypatch.setattr(Image.Image, 'save', full_disk)

        with pytest.raises(OSError):
            downloaders.gsv.download_single_pano(str(tmp_path), GSV_PANO)

        assert os.listdir(tmp_path / 'gs') == [], "a stub .jpg would be read as done by every later run"


class TestDownloadPanoRoutesBySource:
    """`downloaders.download_pano` itself — the dispatcher whose docstring states the #41 contract the two
    modules above are held to, and which nothing called with a real source string until #57.

    Every test in this file goes through one downloader directly; the image loop goes through here.
    """

    @pytest.fixture
    def recorded(self, monkeypatch):
        """Replace both downloaders with recorders, so nothing here can reach a network or a disk."""
        calls = []

        def recorder(name, verdict):
            def fake(storage_path, pano_info):
                calls.append((name, storage_path, pano_info))
                return verdict
            return fake

        monkeypatch.setattr(downloaders.gsv, 'download_single_pano',
                            recorder('gsv', DownloadResult.success))
        monkeypatch.setattr(downloaders.mapillary, 'download_single_pano',
                            recorder('mapillary', DownloadResult.skipped))
        return calls

    def test_a_gsv_pano_reaches_gsv_with_its_arguments_intact(self, recorded):
        result = downloaders.download_pano('/store', GSV_PANO)

        assert recorded == [('gsv', '/store', GSV_PANO)]
        assert result == DownloadResult.success

    def test_a_mapillary_pano_reaches_mapillary(self, recorded):
        result = downloaders.download_pano('/store', MAPILLARY_PANO)

        assert recorded == [('mapillary', '/store', MAPILLARY_PANO)]
        # The verdict is passed through untouched rather than re-derived - the ledger's whole contract is
        # that the downloader decides permanence, not the dispatcher.
        assert result == DownloadResult.skipped

    def test_a_pano_with_no_source_field_defaults_to_gsv(self, recorded):
        """The -c CSV intake is hand-made by operators and carries whatever columns they wrote; a pano with
        no 'source' at all is the ordinary case there, not a malformed one."""
        downloaders.download_pano('/store', {'pano_id': 'abcdefghijklmnopqrstuv'})

        assert [name for name, _, _ in recorded] == ['gsv']

    def test_an_unrecognised_source_raises_rather_than_ledgering_the_pano(self, recorded):
        """A source we don't recognise is a property of OUR code - a new imagery type shipped by the server
        before this repo learned about it - not a permanent property of the pano. Returning
        DownloadResult.failure would ledger every such pano downloaded=0 and never look at them again, so a
        few hours of deploy skew would permanently blacklist a whole city's corpus (#41).
        """
        with pytest.raises(ValueError) as excinfo:
            downloaders.download_pano('/store', {'pano_id': 'x', 'source': 'bing'})

        assert 'bing' in str(excinfo.value)
        assert recorded == [], 'neither downloader should have been consulted'


class TestMapillarySessionRetryPolicy:
    """`_session()`'s adapter configuration, which is what stands between the fleet and Mapillary's 429s."""

    def test_both_schemes_carry_the_retry_policy(self):
        session = downloaders.mapillary._session()

        for url in ('https://graph.mapillary.com/1', 'http://cdn.example/x.jpg'):
            retries = session.get_adapter(url).max_retries
            assert retries.total == 5
            assert retries.connect == 5
            assert set(retries.status_forcelist) >= {429, 500, 502, 503, 504}

    def test_the_plain_http_scheme_is_mounted_too(self):
        """Not redundant with the above: thumb_original_url is a short-lived signed CDN URL that this code
        never inspects, so an http:// rendition (or a redirect through one) must keep the policy rather
        than falling back to requests' default of no retries at all."""
        session = downloaders.mapillary._session()

        assert session.get_adapter('http://cdn.example/x.jpg') is \
            session.get_adapter('https://cdn.example/x.jpg')

    def test_mapillary_ignores_retry_after_and_panoramax_does_not(self):
        """#239: honouring Retry-After can hold one request for hours (urllib3 2.x caps it at six), past
        --max-runtime and the push-back stop alike. Mapillary opts out; the shared default is unchanged."""
        mapillary_retries = downloaders.mapillary._session().get_adapter('https://graph.mapillary.com/1').max_retries
        default_retries = downloaders.common.retrying_session().get_adapter('https://x/').max_retries

        assert mapillary_retries.respect_retry_after_header is False
        assert default_retries.respect_retry_after_header is True


class TestMapillaryPushbackReason:
    """#239: what the image loop's Mapillary push-back stop counts - the run being refused, never one image's
    answer and never this box's network."""

    @staticmethod
    def http_error(status):
        response = requests.Response()
        response.status_code = status
        return requests.HTTPError(response=response)

    def test_a_429_past_the_retry_adapter_is_a_refusal(self):
        from test_gsv_stitcher import probe_retry_error
        assert downloaders.mapillary.pushback_reason(probe_retry_error(429)) == 'HTTP 429'

    @pytest.mark.parametrize('status', [500, 502, 503, 504])
    def test_a_5xx_storm_is_not_a_refusal(self, status):
        from test_gsv_stitcher import probe_retry_error
        assert downloaders.mapillary.pushback_reason(probe_retry_error(status)) is None

    def test_an_http_error_carrying_429_is_a_refusal(self):
        assert downloaders.mapillary.pushback_reason(self.http_error(429)) == 'HTTP 429'

    @pytest.mark.parametrize('status', [400, 403, 404, 500])
    def test_other_http_errors_are_not(self, status):
        """400 includes code 100 / subcode 33, which every retired image sends every night."""
        assert downloaders.mapillary.pushback_reason(self.http_error(status)) is None

    def test_a_refused_token_is_a_refusal(self):
        exc = downloaders.mapillary.MapillaryTokenRefused('refused')
        assert downloaders.mapillary.pushback_reason(exc) == 'token refused'

    @pytest.mark.parametrize('exc', [downloaders.mapillary.MapillaryErrorResponse('not a JPEG'),
                                     requests.ConnectionError('reset'), requests.Timeout('slow'),
                                     ValueError('not JSON')],
                             ids=['other body', 'reset', 'timeout', 'not json'])
    def test_everything_else_is_not(self, exc):
        assert downloaders.mapillary.pushback_reason(exc) is None

    def test_a_retired_images_400_is_raised_and_not_a_refusal(self, monkeypatch, tmp_path, mapillary_token,
                                                              caplog):
        """The measured 100/33 body: still an HTTPError, still not counted, and its envelope code is logged
        so the first rate-limit envelope Mapillary sends is measured (#239 plan, D2)."""
        body = {'error': {'message': 'Unsupported get request.', 'type': 'GraphMethodException', 'code': 100,
                          'error_subcode': 33}}
        monkeypatch.setattr(downloaders.mapillary, '_session',
                            lambda: FakeSession(FakeResponse(status_code=400, payload=body)))

        with caplog.at_level(logging.INFO), pytest.raises(requests.HTTPError) as excinfo:
            downloaders.mapillary.download_single_pano(str(tmp_path), MAPILLARY_PANO)

        assert downloaders.mapillary.pushback_reason(excinfo.value) is None
        assert any('Mapillary answered 400' in r.getMessage() and 'code=100' in r.getMessage()
                   for r in caplog.records)

    @pytest.mark.parametrize('status', [400, 403])
    def test_an_oauth_rate_limit_is_not_a_refused_token(self, monkeypatch, tmp_path, mapillary_token, caplog,
                                                        status):
        """Meta files rate limits (code 4, 17, 32, 613) under type OAuthException. Decision D2: logged, not
        counted - and above all never reported as a token to replace."""
        body = {'error': {'message': 'Application request limit reached', 'type': 'OAuthException', 'code': 4}}
        monkeypatch.setattr(downloaders.mapillary, '_session',
                            lambda: FakeSession(FakeResponse(status_code=status, payload=body)))

        with caplog.at_level(logging.INFO), pytest.raises(requests.HTTPError) as excinfo:
            downloaders.mapillary.download_single_pano(str(tmp_path), MAPILLARY_PANO)

        assert not isinstance(excinfo.value, downloaders.mapillary.MapillaryTokenRefused)
        assert downloaders.mapillary.pushback_reason(excinfo.value) is None
        assert any('code=4' in r.getMessage() for r in caplog.records), 'the D2 measurement line'

    def test_an_oauth_rate_limit_on_a_200_or_a_404_is_not_a_refused_token(self, monkeypatch, tmp_path,
                                                                         mapillary_token):
        body = {'error': {'message': 'Application request limit reached', 'type': 'OAuthException', 'code': 4}}
        for status in (200, 404):
            monkeypatch.setattr(downloaders.mapillary, '_session',
                                lambda: FakeSession(FakeResponse(status_code=status, payload=body)))
            with pytest.raises(downloaders.mapillary.MapillaryErrorResponse) as excinfo:
                downloaders.mapillary.download_single_pano(str(tmp_path), MAPILLARY_PANO)
            assert not isinstance(excinfo.value, downloaders.mapillary.MapillaryTokenRefused), status

    def test_a_refused_token_answering_500_is_a_retry_error_and_not_counted(self):
        """Pinned as a known limit: 500 is in the forcelist, so the body is never read."""
        from test_gsv_stitcher import probe_retry_error
        assert downloaders.mapillary.pushback_reason(probe_retry_error(500)) is None

    def test_an_auth_envelope_on_a_200_is_a_refused_token(self, monkeypatch, tmp_path, mapillary_token):
        body = {'error': {'message': 'Invalid OAuth access token', 'type': 'OAuthException', 'code': 190}}
        monkeypatch.setattr(downloaders.mapillary, '_session',
                            lambda: FakeSession(FakeResponse(status_code=200, payload=body)))

        with pytest.raises(downloaders.mapillary.MapillaryTokenRefused):
            downloaders.mapillary.download_single_pano(str(tmp_path), MAPILLARY_PANO)


class TestAnImageAlreadyOnDiskIsItsOwnResumeMarker:

    def test_an_existing_jpg_is_skipped_before_the_token_or_the_network(self, monkeypatch, tmp_path):
        """The skip has to come first. A resumed run over a fully-downloaded city must not need the token
        set, and must not open a session per pano to discover it has nothing to do.
        """
        monkeypatch.delenv(downloaders.mapillary.TOKEN_ENV_VAR, raising=False)

        def explode():
            raise AssertionError('a pano already on disk must not build a session')

        monkeypatch.setattr(downloaders.mapillary, '_session', explode)
        shard = tmp_path / MAPILLARY_PANO['pano_id'][:2]
        shard.mkdir()
        (shard / (MAPILLARY_PANO['pano_id'] + '.jpg')).write_bytes(jpeg_bytes(80))

        assert downloaders.mapillary.download_single_pano(str(tmp_path), MAPILLARY_PANO) \
            == DownloadResult.skipped


class TestTheDownloadersNeverChangeAShardFoldersMode:
    """A chmod from the scraper's account clears a folder's setgid on the lab store."""

    @staticmethod
    def record_folder_chmods(monkeypatch):
        """Record folder chmods only (the .part file's chmod is fine), rather than raise into a broad except."""
        real_chmod, folders = os.chmod, []

        def recording_chmod(path, mode, *args, **kwargs):
            if os.path.isdir(path):
                folders.append(path)
            return real_chmod(path, mode, *args, **kwargs)

        monkeypatch.setattr(os, 'chmod', recording_chmod)
        return folders

    def test_mapillary(self, monkeypatch, tmp_path, mapillary_token):
        folders = self.record_folder_chmods(monkeypatch)
        session = FakeSession(FakeResponse(payload=HEALTHY_MAPILLARY_METADATA),
                              FakeResponse(chunks=[jpeg_bytes(120)]))
        monkeypatch.setattr(downloaders.mapillary, '_session', lambda: session)

        assert downloaders.mapillary.download_single_pano(str(tmp_path), MAPILLARY_PANO) \
            == DownloadResult.success
        assert folders == []

    def test_panoramax(self, monkeypatch, tmp_path):
        folders = self.record_folder_chmods(monkeypatch)
        panoramax_session(monkeypatch, FakeResponse(payload=PANORAMIC_ITEM),
                          FakeResponse(chunks=[jpeg_bytes(120)]))

        assert (downloaders.panoramax.download_single_pano(str(tmp_path), PANORAMAX_PANO)
                == DownloadResult.success)
        assert folders == []

    def test_gsv(self, monkeypatch, tmp_path):
        tile = jpeg_bytes(120)
        monkeypatch.setattr(gsv_tiles, '_get_response', probe_serving(tile))
        monkeypatch.setattr(downloaders.gsv, '_fetch_image_levels', photometa_unavailable)

        async def fake_download_tiles(tiles):
            return [(x, y, tile) for x, y, _url in tiles]

        monkeypatch.setattr(gsv_tiles, '_download_tiles', fake_download_tiles)
        folders = self.record_folder_chmods(monkeypatch)

        assert downloaders.gsv.download_single_pano(str(tmp_path), GSV_PANO) == DownloadResult.success
        assert folders == []


# --- Panoramax (#110) -----------------------------------------------------------------------------------
#
# Two REAL STAC items, fetched from the live keyless catalog on 2026-09-08 and trimmed to the fields this
# module reads (exif, geometry, links and the tile matrix dropped; nothing else altered). They are pinned as
# data for the reason OBSERVED_MAPILLARY_AUTH_FAILURES_2026_09_05 is: the shape a permanent verdict rests on
# has to be the shape the API actually serves, not the shape we imagined while writing the parser.
#
# Both were returned by ONE bbox search over Bayonne, which is the point of the pair: the catalog is a
# federation and the flat picture is not an error, an edge case, or someone else's city - it is a
# contributor's GoPro HERO8 photograph sitting in the same bbox as the 360 survey Project Sidewalk is here
# for, on a different host and under a different licence. 323 of 1,000 pictures in that bbox are flat.
OBSERVED_PANORAMAX_ITEMS_2026_09_08 = {
    "a 360 panorama from Bayonne's own survey": {
        'id': '4ebd63bc-9b6f-4ea8-94d4-6eec2b6ce6a6',
        'type': 'Feature',
        'collection': 'ad10778e-56f7-4fca-88d5-368445cffd2c',
        'assets': {
            'hd': {'type': 'image/jpeg', 'roles': ['data'],
                   'href': 'https://panoramax.ign.fr/api/pictures/'
                           '4ebd63bc-9b6f-4ea8-94d4-6eec2b6ce6a6/hd.jpg'},
            'sd': {'type': 'image/jpeg', 'roles': ['visual'],
                   'href': 'https://panoramax.ign.fr/api/pictures/'
                           '4ebd63bc-9b6f-4ea8-94d4-6eec2b6ce6a6/sd.jpg'},
            'thumb': {'type': 'image/jpeg', 'roles': ['thumbnail'],
                      'href': 'https://panoramax.ign.fr/api/pictures/'
                              '4ebd63bc-9b6f-4ea8-94d4-6eec2b6ce6a6/thumb.jpg'},
        },
        'properties': {
            'datetime': '2024-08-08T11:57:28+00:00',
            'license': 'etalab-2.0',
            'geovisio:producer': 'sig_bayonne',
            'view:azimuth': 31,
            'panoramax:horizontal_pixel_density': 16,
            'pers:interior_orientation': {'camera_manufacturer': 'GoPro', 'camera_model': 'Max',
                                          'field_of_view': 360, 'focal_length': 3.0,
                                          'sensor_array_dimensions': [5760, 2880]},
        },
    },
    'a flat 92-degree photograph in the same bbox': {
        'id': 'de0d8e2f-6063-4811-8bfd-c39af3256aa3',
        'type': 'Feature',
        'collection': '9a13941b-e541-4cd4-8332-1370f903ab67',
        'assets': {
            'hd': {'type': 'image/jpeg', 'roles': ['data'],
                   'href': 'https://panoramax.openstreetmap.fr/images/de/0d/8e/2f/'
                           '6063-4811-8bfd-c39af3256aa3.jpg'},
            'sd': {'type': 'image/jpeg', 'roles': ['visual'],
                   'href': 'https://panoramax.openstreetmap.fr/derivates/de/0d/8e/2f/'
                           '6063-4811-8bfd-c39af3256aa3/sd.jpg'},
            'thumb': {'type': 'image/jpeg', 'roles': ['thumbnail'],
                      'href': 'https://panoramax.openstreetmap.fr/derivates/de/0d/8e/2f/'
                              '6063-4811-8bfd-c39af3256aa3/thumb.jpg'},
        },
        'properties': {
            'datetime': '2022-07-09T16:43:37.009600+00:00',
            'license': 'CC-BY-SA-4.0',
            'geovisio:producer': 'Patchanka',
            'view:azimuth': 56,
            'panoramax:horizontal_pixel_density': 43,
            'pers:interior_orientation': {'camera_manufacturer': 'GoPro', 'camera_model': 'HERO8 Black',
                                          'field_of_view': 92, 'focal_length': 3.0,
                                          'sensor_array_dimensions': [4000, 2020]},
        },
    },
}
PANORAMIC_ITEM = OBSERVED_PANORAMAX_ITEMS_2026_09_08["a 360 panorama from Bayonne's own survey"]
FLAT_ITEM = OBSERVED_PANORAMAX_ITEMS_2026_09_08['a flat 92-degree photograph in the same bbox']

# Measured 2026-09-08 against GET /api/pictures/<a well-formed uuid the catalog does not have>, and unchanged
# when re-measured 2026-09-17. The status is a real 404, unlike Mapillary's does-not-exist (a 400), which is
# why absence can be a verdict here at all - on the status AND this body together, never the status alone
# (is_catalog_not_found; a malformed id gets a 404 with a plain-text `UUID parsing failed` body from the same
# catalog). The body is also pinned because the SEARCH endpoint answers the same question with
# 200 + {"features":[]}, and choosing between those two endpoints is what decides whether absence can ever be
# a verdict here (#99).
OBSERVED_PANORAMAX_NOT_FOUND_2026_09_08 = (404, {'status': 404, 'message': 'Feature not found'})
OBSERVED_PANORAMAX_SEARCH_MISS_2026_09_08 = (200, {'features': [], 'links': []})

PANORAMAX_PANO = {'pano_id': PANORAMIC_ITEM['id'], 'source': 'panoramax'}
PANORAMAX_SHARD = PANORAMAX_PANO['pano_id'][:2]


def panoramax_session(monkeypatch, *responses):
    session = FakeSession(*responses)
    monkeypatch.setattr(downloaders.panoramax, 'retrying_session', lambda: session)
    return session


class TestPanoramaxPermanentVerdicts:
    """Properties of the PICTURE: ledgered downloaded=0 and never re-attempted (#41)."""

    def test_a_404_carrying_the_catalogs_own_body_is_the_verdict(self, monkeypatch, tmp_path):
        """An unknown picture id is permanent - and the measured body is what makes the 404 permanent, not
        the status. (Two byte-identical tests said this under two names until 2026-09-17.)"""
        status, body = OBSERVED_PANORAMAX_NOT_FOUND_2026_09_08
        panoramax_session(monkeypatch, FakeResponse(status_code=status, payload=body))

        assert downloaders.panoramax.download_single_pano(str(tmp_path), PANORAMAX_PANO) \
            == DownloadResult.failure

    @pytest.mark.parametrize('response', [
        FakeResponse(status_code=404, payload=None, body='<html>404 Not Found</html>'),
        FakeResponse(status_code=404, payload=None, body='UUID parsing failed: invalid character'),
        FakeResponse(status_code=404, payload=None, body=''),
        FakeResponse(status_code=404, payload={'error': 'gateway'}),
        FakeResponse(status_code=404, payload=['not', 'an', 'object']),
        FakeResponse(status_code=404, payload={'message': None}),
        FakeResponse(status_code=404, payload={'message': 'Not Found'}),
        FakeResponse(status_code=404, payload={'status': 500, 'message': 'Feature not found'}),
        FakeResponse(status_code=404, payload={'status': 404, 'message': 'Forbidden'}),
    ], ids=['an HTML error page', "the catalog's own plain-text reply to a malformed id", 'an empty body',
            'JSON that does not say it', 'a non-object body', 'a null message',
            'a bare message with no status', 'a status field that is not 404',
            'the status but a message that does not say not found'])
    def test_a_404_WITHOUT_the_catalogs_body_raises_instead_of_ledgering(self, monkeypatch, tmp_path,
                                                                        response):
        """The status alone does not say the CATALOG answered, and this used to read no further than it.

        The old justification - keyless, so no "we are not allowed to see it" state to confuse with "it is
        not there" - is true and answers the wrong question. api.panoramax.xyz is a keyless community API
        and this is one path segment of it: a renamed endpoint, a CDN or WAF answering 404 for an
        unrecognised UA, or DNS landing on a parked host all 404 for every pano in the city, and every one
        of them ledgered. That is the 2026-09-01 Mapillary incident at whole-city scale, and the #113
        breaker only bounds it at two false rows a night. The affirmation is free in the same body
        (2026-09-09 review).

        The plain-text case is real: measured 2026-09-17, the catalog itself answers a malformed id
        (`not-a-uuid`, or a real id with a trailing space) with a 404 whose body is `UUID parsing failed:
        ...`. Under a status-only read that ledgered the malformed id as absent for ever. The last case
        pins the MESSAGE half of the fingerprint: without it, `return isinstance(message, str)` - any
        string beside a numeric 404 - passed the whole suite (2026-09-17 mutation battery).
        """
        panoramax_session(monkeypatch, response)

        with pytest.raises(downloaders.panoramax.PanoramaxErrorResponse):
            downloaders.panoramax.download_single_pano(str(tmp_path), PANORAMAX_PANO)
        assert os.listdir(tmp_path / PANORAMAX_PANO['pano_id'][:2]) == []

    def test_a_flat_photograph_is_refused_and_never_stored(self, monkeypatch, tmp_path):
        """The real measured flat item, which HAS a perfectly good hd asset - so this can only be the field
        of view talking, not a missing-asset verdict wearing its clothes.

        What it prevents: a 4000x2020 rectilinear photograph saved as <pano_id>.jpg. Nothing downstream
        inspects projection. CropRunner would cut from it with the equirectangular seam modulo, wrap pano_x
        at a seam that does not exist, and emit a crop that looks entirely plausible."""
        pano = {'pano_id': FLAT_ITEM['id'], 'source': 'panoramax'}
        panoramax_session(monkeypatch, FakeResponse(payload=FLAT_ITEM))

        assert downloaders.panoramax.download_single_pano(str(tmp_path), pano) == DownloadResult.failure
        assert os.listdir(tmp_path / FLAT_ITEM['id'][:2]) == []

    @pytest.mark.parametrize('interior', [
        {'field_of_view': None},
        {'focal_length': 3.0},
    ], ids=['field_of_view present but null', 'an interior orientation with no field_of_view'])
    def test_an_unstated_field_of_view_reads_as_none_and_is_NOT_rescued_to_360(self, interior):
        """The anti-rescue assertion, in the module that owns the guard.

        Both existing `is None` cases exit at the `properties` guard without ever reaching the
        `interior.get('field_of_view')` line, so `.get('field_of_view', PANORAMIC_FIELD_OF_VIEW_DEG)` -
        a default that silently turns "the catalog said nothing" into "the catalog affirmed 360" - passed
        the entire suite. These two reach that line. Behaviourally neutral today, since both spellings
        download, which is exactly why it survived (2026-09-09 review); it stops being neutral the moment
        anything downstream distinguishes "affirmed 360" from "said nothing".
        """
        item = {'id': 'x', 'properties': {'pers:interior_orientation': interior}}

        assert downloaders.panoramax.declared_field_of_view(item) is None

    @pytest.mark.parametrize('fov, panoramic', [
        (360, True), (360.0, True), ('360', True), ('360.0', True), (359.9997, True),
        (92, False), (180, False), (200, False), ('panoramic', False), (None, False),
        ({'value': 360}, False), ([360], False),
    ])
    def test_a_panoramic_field_of_view_survives_a_change_of_type(self, fov, panoramic):
        """It was an exact `!= 360` against the int until the 2026-09-09 review - safe for 360.0 and nothing
        else. A catalog that started serving `"360"`, a Decimal, or a stitched 359.9997 would have routed
        every genuine panorama in the city to a permanent downloaded=0 row. The module already applies this
        repo's #46 doctrine to the id comparison in require_picture_record, where the consequence is milder
        because it raises; this is the comparison where being wrong is unrecoverable."""
        assert downloaders.panoramax.is_panoramic_field_of_view(fov) is panoramic

    @pytest.mark.parametrize('fov', [360, 360.0, '360', 359.9997],
                             ids=['int', 'float', 'the string 360', 'a stitched 359.9997'])
    def test_a_panoramic_picture_downloads_whatever_type_its_fov_arrives_as(self, monkeypatch, tmp_path,
                                                                           fov):
        """The call site, not just the helper: an exact `!= 360` passes every assertion on
        is_panoramic_field_of_view and still writes off the whole city, because the guard is where the
        comparison is used."""
        item = dict(PANORAMIC_ITEM)
        item['properties'] = dict(item['properties'],
                                  **{'pers:interior_orientation': {'field_of_view': fov}})
        panoramax_session(monkeypatch, FakeResponse(payload=item), FakeResponse(chunks=[jpeg_bytes(120)]))

        assert (downloaders.panoramax.download_single_pano(str(tmp_path), PANORAMAX_PANO)
                == DownloadResult.success)

    @pytest.mark.parametrize('fov', [92, 180, 200, 'panoramic'], ids=['92', '180', '200', 'a word'])
    def test_any_affirmed_non_360_field_of_view_is_refused(self, monkeypatch, tmp_path, fov):
        """A value the catalog affirmed that is not 360, including one that is not a number at all.

        NOT including the string `'360'`, which this docstring claimed until 2026-09-10 and which
        test_a_panoramic_picture_downloads_whatever_type_its_fov_arrives_as covers from the other side: the
        comparison became tolerant in the same PR, so `'360'` is a panorama and is downloaded. The
        catalog serves the value as a number today; the day that changes, the tolerant compare is what
        stops the entire city from being refused loudly and permanently."""
        interior = dict(PANORAMIC_ITEM['properties']['pers:interior_orientation'], field_of_view=fov)
        properties = dict(PANORAMIC_ITEM['properties'])
        properties['pers:interior_orientation'] = interior
        panoramax_session(monkeypatch, FakeResponse(payload=dict(PANORAMIC_ITEM, properties=properties)))

        assert downloaders.panoramax.download_single_pano(str(tmp_path), PANORAMAX_PANO) \
            == DownloadResult.failure

    @pytest.mark.parametrize('assets', [
        {'sd': {'href': 'https://x/sd.jpg'}},
        {'sd': {'href': 'https://x/sd.jpg'}, 'thumb': {'href': 'https://x/thumb.jpg'}},
    ], ids=['sd only', 'sd and thumb'])
    def test_a_picture_with_no_hd_asset_is_permanent(self, monkeypatch, tmp_path, assets):
        """The catalog affirmed the picture, LISTED its renditions, and hd is not among them - the same
        verdict shape as Mapillary's "knows the image, no original-resolution rendition".

        `{'hd': {}}` was a case here until 2026-09-10 and `{}` until 2026-09-17; both are now on the
        raising side, beside `{'hd': {'href': None}}`. An hd entry that exists and carries no usable href,
        or a block that lists no renditions at all, is the catalog changing shape, not a statement about
        this picture's pixels - every picture measured in the Bayonne bbox carries hd, sd and thumb."""
        panoramax_session(monkeypatch, FakeResponse(payload=dict(PANORAMIC_ITEM, assets=assets)))

        assert downloaders.panoramax.download_single_pano(str(tmp_path), PANORAMAX_PANO) \
            == DownloadResult.failure


class TestPanoramaxTransientConditions:
    """Properties of the RUN. Returning failure would ledger them permanently, so one bad night would
    blacklist every Panoramax pano in the city (#41)."""

    # The same spread the Mapillary suite uses, and for the same reason: the rule is "only 404 is
    # permanent", so pinning the rule rather than the statuses we happened to observe is what stops the next
    # unanticipated one - 402, 410, 451 - from being a gap. 429/5xx are contract cases here, not wire cases:
    # retrying_session's status_forcelist retries them inside the adapter, so in production they surface as
    # RetryError. FakeSession bypasses the adapter.
    @pytest.mark.parametrize('status', [400, 401, 402, 403, 410, 422, 429, 451, 500, 503])
    def test_every_non_404_error_status_raises(self, monkeypatch, tmp_path, status):
        panoramax_session(monkeypatch, FakeResponse(status_code=status))

        with pytest.raises(requests.HTTPError):
            downloaders.panoramax.download_single_pano(str(tmp_path), PANORAMAX_PANO)
        assert os.listdir(tmp_path / PANORAMAX_SHARD) == []

    def test_a_non_json_metadata_body_raises(self, monkeypatch, tmp_path):
        panoramax_session(monkeypatch, FakeResponse(payload=None, body='<html>502</html>'))

        with pytest.raises(ValueError):
            downloaders.panoramax.download_single_pano(str(tmp_path), PANORAMAX_PANO)

    def test_the_error_envelope_on_a_200_raises_rather_than_ledgering(self, monkeypatch, tmp_path):
        """The measured 404 body, arriving on a 200. Something between us and the catalog rewrote the
        status, which is a condition of the run - and if this were read as "no picture" the whole city would
        ledger downloaded=0 in one night."""
        _, envelope = OBSERVED_PANORAMAX_NOT_FOUND_2026_09_08
        panoramax_session(monkeypatch, FakeResponse(payload=envelope))

        with pytest.raises(downloaders.panoramax.PanoramaxErrorResponse, match='error envelope'):
            downloaders.panoramax.download_single_pano(str(tmp_path), PANORAMAX_PANO)
        assert os.listdir(tmp_path / PANORAMAX_SHARD) == []

    def test_the_search_endpoints_empty_answer_could_never_have_been_a_verdict(self, monkeypatch, tmp_path):
        """/api/search?ids=<unknown> answers 200 with {"features":[]} - absence dressed as success, the
        exact body #99 says must not found a permanent verdict. This module resolves by /api/pictures/<id>
        precisely so that absence arrives as a 404 instead; the test exists so that a future "just use
        search, it is one request either way" change fails here rather than in the ledger."""
        _, body = OBSERVED_PANORAMAX_SEARCH_MISS_2026_09_08
        panoramax_session(monkeypatch, FakeResponse(payload=body))

        with pytest.raises(downloaders.panoramax.PanoramaxErrorResponse):
            downloaders.panoramax.download_single_pano(str(tmp_path), PANORAMAX_PANO)

    @pytest.mark.parametrize('payload', [[], 'not an object', 42],
                             ids=['empty list', 'a string', 'a number'])
    def test_a_body_that_is_not_a_json_object_raises(self, monkeypatch, tmp_path, payload):
        panoramax_session(monkeypatch, FakeResponse(payload=payload))

        with pytest.raises(downloaders.panoramax.PanoramaxErrorResponse, match='not a JSON object'):
            downloaders.panoramax.download_single_pano(str(tmp_path), PANORAMAX_PANO)

    def test_the_item_wrapped_in_a_list_raises(self, monkeypatch, tmp_path):
        """The natural mistake if anyone ever swaps the endpoint for search: right item, wrong envelope."""
        panoramax_session(monkeypatch, FakeResponse(payload=[PANORAMIC_ITEM]))

        with pytest.raises(downloaders.panoramax.PanoramaxErrorResponse, match='not a JSON object'):
            downloaders.panoramax.download_single_pano(str(tmp_path), PANORAMAX_PANO)

    def test_a_record_naming_another_picture_raises(self, monkeypatch, tmp_path):
        """A cache or a redirect serving someone else's item. Following its hd href would store another
        picture's pixels under this pano's id - permanent, and invisible to everything downstream."""
        panoramax_session(monkeypatch, FakeResponse(payload=dict(PANORAMIC_ITEM, id=FLAT_ITEM['id'])))

        with pytest.raises(downloaders.panoramax.PanoramaxErrorResponse, match='does not name'):
            downloaders.panoramax.download_single_pano(str(tmp_path), PANORAMAX_PANO)

    @pytest.mark.parametrize('href', ['/api/pictures/x/hd.jpg', 'http://panoramax.ign.fr/x/hd.jpg',
                                      'file:///etc/passwd', '//panoramax.ign.fr/x/hd.jpg'],
                             ids=['relative', 'plain http', 'file', 'protocol-relative'])
    def test_an_hd_href_that_is_not_absolute_https_raises(self, monkeypatch, tmp_path, href):
        """Relative hrefs do occur in the same document - the `rel: related` links are `/api/...` paths - so
        this is not a hypothetical shape, just one that has never appeared under `assets.hd`. Whatever it
        means, it is the catalog changing shape rather than a verdict on the picture."""
        assets = dict(PANORAMIC_ITEM['assets'])
        assets['hd'] = {'type': 'image/jpeg', 'href': href}
        panoramax_session(monkeypatch, FakeResponse(payload=dict(PANORAMIC_ITEM, assets=assets)))

        with pytest.raises(downloaders.panoramax.PanoramaxErrorResponse, match='absolute https'):
            downloaders.panoramax.download_single_pano(str(tmp_path), PANORAMAX_PANO)

    # Measured 2026-10-16 on the production host.
    OBSERVED_IGN_HD_REDIRECT_2026_10_16 = (
        'https://panoramax.ign.fr/api/pictures/d809d214-4314-46b4-9d54-9a1cc9288750/hd.jpg',
        302,
        'https://panoramax-storage-public-fast.s3.gra.perf.cloud.ovh.net/main-pictures/'
        'd8/09/d2/14/4314-46b4-9d54-9a1cc9288750.jpg')

    def test_the_measured_ign_redirect_is_followed_and_its_host_logged(self, monkeypatch, tmp_path, caplog):
        href, status, storage = self.OBSERVED_IGN_HD_REDIRECT_2026_10_16
        assets = dict(PANORAMIC_ITEM['assets'], hd={'type': 'image/jpeg', 'href': href})
        redirect = FakeResponse(status_code=status, headers={'location': storage})
        session = panoramax_session(monkeypatch,
                                    FakeResponse(payload=dict(PANORAMIC_ITEM, assets=assets)),
                                    redirect,
                                    FakeResponse(chunks=[jpeg_bytes(120)]))

        with caplog.at_level(logging.INFO):
            assert (downloaders.panoramax.download_single_pano(str(tmp_path), PANORAMAX_PANO)
                    == DownloadResult.success)
        assert [url for url, _ in session.calls[1:]] == [href, storage]
        assert redirect.closed
        assert 'panoramax-storage-public-fast.s3.gra.perf.cloud.ovh.net' in caplog.text
        assert '/main-pictures/' not in caplog.text

    @pytest.mark.parametrize('status', [301, 302, 303, 307, 308])
    def test_an_https_redirect_off_the_published_href_is_followed(self, monkeypatch, tmp_path, status):
        session = panoramax_session(monkeypatch,
                                    FakeResponse(payload=PANORAMIC_ITEM),
                                    FakeResponse(status_code=status, 
                                                 headers={'Location': 'https://storage.example/a.jpg'}),
                                    FakeResponse(chunks=[jpeg_bytes(120)]))

        assert (downloaders.panoramax.download_single_pano(str(tmp_path), PANORAMAX_PANO)
                == DownloadResult.success)
        assert session.calls[2][0] == 'https://storage.example/a.jpg'
        assert all(kwargs['allow_redirects'] is False for _, kwargs in session.calls[1:])

    def test_a_relative_location_is_resolved_against_the_hop_that_sent_it(self, monkeypatch, tmp_path):
        # Two hops, so resolving against the original href instead would land on the wrong host.
        session = panoramax_session(monkeypatch,
                                    FakeResponse(payload=PANORAMIC_ITEM),
                                    FakeResponse(status_code=302, 
                                                 headers={'Location': 'https://storage.example/a/b.jpg'}),
                                    FakeResponse(status_code=302, headers={'Location': '/c/d.jpg'}),
                                    FakeResponse(chunks=[jpeg_bytes(120)]))

        assert (downloaders.panoramax.download_single_pano(str(tmp_path), PANORAMAX_PANO)
                == DownloadResult.success)
        assert session.calls[3][0] == 'https://storage.example/c/d.jpg'

    def test_a_non_ascii_location_is_repaired_the_way_requests_repairs_it(self, monkeypatch, tmp_path):
        # http.client decodes headers as latin-1, so a UTF-8 Location arrives garbled until requests fixes it.
        mangled = 'https://storage.example/café.jpg'.encode('utf-8').decode('latin-1')
        session = panoramax_session(monkeypatch,
                                    FakeResponse(payload=PANORAMIC_ITEM),
                                    FakeResponse(status_code=302, headers={'Location': mangled}),
                                    FakeResponse(chunks=[jpeg_bytes(120)]))

        assert (downloaders.panoramax.download_single_pano(str(tmp_path), PANORAMAX_PANO)
                == DownloadResult.success)
        assert session.calls[2][0] == 'https://storage.example/café.jpg'

    @pytest.mark.parametrize('location', ['http://169.254.169.254/latest/meta-data/', 'http://10.0.0.5/x.jpg',
                                          'file:///etc/passwd', 'ftp://panoramax.ign.fr/x.jpg'],
                             ids=['metadata endpoint', 'private address over http', 'file', 'ftp'])
    def test_a_redirect_that_is_not_https_is_refused_rather_than_followed(self, monkeypatch, tmp_path,
                                                                         location):
        """requests would follow these; we must not, or e.g. the cloud metadata server's reply could be
        saved into the store."""
        session = panoramax_session(monkeypatch,
                                    FakeResponse(payload=PANORAMIC_ITEM),
                                    FakeResponse(status_code=302, headers={'Location': location}),
                                    FakeResponse(chunks=[jpeg_bytes(120)]))

        # A JPEG is queued behind the bad hop, so following it would succeed instead of raising.
        redirect = session.responses[1]
        with pytest.raises(downloaders.panoramax.PanoramaxErrorResponse, match='not absolute https'):
            downloaders.panoramax.download_single_pano(str(tmp_path), PANORAMAX_PANO)
        assert len(session.calls) == 2
        assert redirect.closed
        assert os.listdir(tmp_path / PANORAMAX_SHARD) == []

    def test_a_later_hop_is_held_to_the_https_rule_too(self, monkeypatch, tmp_path):
        session = panoramax_session(monkeypatch,
                                    FakeResponse(payload=PANORAMIC_ITEM),
                                    FakeResponse(status_code=302,
                                                 headers={'Location': 'https://storage.example/a'}),
                                    FakeResponse(status_code=302,
                                                 headers={'Location': 'http://169.254.169.254/latest/meta-data/'}),
                                    FakeResponse(chunks=[jpeg_bytes(120)]))

        with pytest.raises(downloaders.panoramax.PanoramaxErrorResponse, match='not absolute https'):
            downloaders.panoramax.download_single_pano(str(tmp_path), PANORAMAX_PANO)
        assert len(session.calls) == 3

    def test_a_redirect_with_no_location_raises(self, monkeypatch, tmp_path):
        panoramax_session(monkeypatch,
                          FakeResponse(payload=PANORAMIC_ITEM),
                          FakeResponse(status_code=302, body='moved'))

        with pytest.raises(downloaders.panoramax.PanoramaxErrorResponse, match='no Location'):
            downloaders.panoramax.download_single_pano(str(tmp_path), PANORAMAX_PANO)
        assert os.listdir(tmp_path / PANORAMAX_SHARD) == []

    def test_redirects_are_followed_up_to_the_cap_and_no_further(self, monkeypatch, tmp_path):
        cap = downloaders.panoramax.MAX_HD_REDIRECTS
        hop = lambda n: FakeResponse(status_code=302, headers={'Location': 'https://storage.example/%d' % n})

        panoramax_session(monkeypatch, FakeResponse(payload=PANORAMIC_ITEM),
                          *[hop(n) for n in range(cap)], FakeResponse(chunks=[jpeg_bytes(120)]))
        assert (downloaders.panoramax.download_single_pano(str(tmp_path), PANORAMAX_PANO)
                == DownloadResult.success)

        os.remove(tmp_path / PANORAMAX_SHARD / (PANORAMAX_PANO['pano_id'] + '.jpg'))
        session = panoramax_session(monkeypatch, FakeResponse(payload=PANORAMIC_ITEM),
                                    *[hop(n) for n in range(cap + 1)], FakeResponse(chunks=[jpeg_bytes(120)]))
        with pytest.raises(downloaders.panoramax.PanoramaxErrorResponse, match='more than %d times' % cap):
            downloaders.panoramax.download_single_pano(str(tmp_path), PANORAMAX_PANO)
        assert len(session.calls) == 1 + cap + 1
        assert os.listdir(tmp_path / PANORAMAX_SHARD) == []

    @pytest.mark.parametrize('assets, reason', [
        (None, 'no assets block at all'),
        ('not an object', 'a non-object assets block'),
        ({}, 'an empty assets block'),
        ({'hd': 'not an object'}, 'a non-object hd asset'),
        ({'hd': {'href': ''}}, 'an hd asset with an empty href'),
        ({'hd': {'href': None}}, 'an hd asset with a null href'),
        ({'hd': {}}, 'an hd asset with no href at all'),
    ])
    def test_a_malformed_assets_block_raises_rather_than_writing_the_picture_off(self, monkeypatch,
                                                                                tmp_path, assets, reason):
        """require_picture_record establishes only that the body is a dict whose id matches - which
        `{"id": "<uuid>"}` alone satisfies - so none of these is the catalog saying anything about this
        picture's pixels. They are the catalog changing shape, and ledgering them meant one `?fields=`
        slimming, or assets moving under properties the way pers:interior_orientation already sits there,
        would write off a whole city in one night with nothing loud about it (2026-09-09 review).

        Contrast test_a_picture_with_no_hd_asset_is_permanent: a well-formed, NON-EMPTY assets block that
        simply does not offer `hd` IS the verdict. The empty block moved here last (2026-09-17 review): it
        was parametrized as permanent on the other side, and a block listing zero renditions is not the
        catalog listing this picture's renditions."""
        item = dict(PANORAMIC_ITEM)
        if assets is None:
            item.pop('assets', None)
        else:
            item['assets'] = assets
        panoramax_session(monkeypatch, FakeResponse(payload=item))

        with pytest.raises(downloaders.panoramax.PanoramaxErrorResponse):
            downloaders.panoramax.download_single_pano(str(tmp_path), PANORAMAX_PANO)
        assert os.listdir(tmp_path / PANORAMAX_SHARD) == []

    def test_an_unreachable_instance_raises(self, monkeypatch, tmp_path):
        """The catalog already proved the picture exists; the instance holding its pixels being down is
        never a verdict on the picture."""
        panoramax_session(monkeypatch, FakeResponse(payload=PANORAMIC_ITEM), FakeResponse(status_code=503))

        with pytest.raises(requests.HTTPError):
            downloaders.panoramax.download_single_pano(str(tmp_path), PANORAMAX_PANO)

    def test_a_dying_stream_leaves_no_file_to_mistake_for_success(self, monkeypatch, tmp_path):
        """With no ledger row written (#41), the NEXT run reaches the os.path.isfile() check - so a
        truncated .jpg left here would be reported as a completed download forever."""
        panoramax_session(monkeypatch, FakeResponse(payload=PANORAMIC_ITEM),
                          FakeResponse(chunks=[b'\xff\xd8\xff\xe0 partial',
                                               requests.ConnectionError('connection reset mid-stream')]))

        with pytest.raises(requests.ConnectionError):
            downloaders.panoramax.download_single_pano(str(tmp_path), PANORAMAX_PANO)
        assert os.listdir(tmp_path / PANORAMAX_SHARD) == []

    def test_a_200_image_body_that_is_not_a_jpeg_is_refused_before_it_becomes_the_resume_marker(
            self, monkeypatch, tmp_path):
        """An instance mid-deploy answering 200 with a holding page. Saved as .jpg that page IS the resume
        marker: permanent, with no ledger row to edit."""
        panoramax_session(monkeypatch, FakeResponse(payload=PANORAMIC_ITEM),
                          FakeResponse(chunks=[b'<!DOCTYPE html><html><body>502</body></html>']))

        with pytest.raises(downloaders.panoramax.PanoramaxErrorResponse, match='not a JPEG'):
            downloaders.panoramax.download_single_pano(str(tmp_path), PANORAMAX_PANO)
        assert os.listdir(tmp_path / PANORAMAX_SHARD) == []


class TestPanoramaxHealthyPath:
    def test_a_real_bayonne_item_downloads_from_the_instance_named_in_its_href(self, monkeypatch, tmp_path):
        session = panoramax_session(monkeypatch, FakeResponse(payload=PANORAMIC_ITEM),
                                    FakeResponse(chunks=[jpeg_bytes(120)]))

        assert downloaders.panoramax.download_single_pano(str(tmp_path), PANORAMAX_PANO) \
            == DownloadResult.success
        assert os.listdir(tmp_path / PANORAMAX_SHARD) == ['%s.jpg' % PANORAMAX_PANO['pano_id']]

        metadata_url, image_url = session.calls[0][0], session.calls[1][0]
        assert metadata_url == '%s/pictures/%s' % (downloaders.panoramax.CATALOG_API_BASE,
                                                   PANORAMAX_PANO['pano_id'])
        # Followed from the item, not built from the catalog base: the pixels live on a different host than
        # the record, and only the record knows which.
        assert image_url == PANORAMIC_ITEM['assets']['hd']['href']
        assert image_url.startswith('https://panoramax.ign.fr/')

    def test_no_credential_is_sent_anywhere(self, monkeypatch, tmp_path):
        """Panoramax is keyless. The mirror of TestTheTokenStaysOutOfURLs: there is nothing to leak here,
        and this is what fails if someone copies mapillary.py's header or params in wholesale."""
        session = panoramax_session(monkeypatch, FakeResponse(payload=PANORAMIC_ITEM),
                                    FakeResponse(chunks=[jpeg_bytes(120)]))

        downloaders.panoramax.download_single_pano(str(tmp_path), PANORAMAX_PANO)

        for url, kwargs in session.calls:
            assert 'token' not in url.lower()
            assert not kwargs.get('params')
            assert 'Authorization' not in (kwargs.get('headers') or {})

    @pytest.mark.parametrize('properties', [
        {},
        {'pers:interior_orientation': {}},
        {'pers:interior_orientation': {'camera_model': 'Max'}},
        {'pers:interior_orientation': 'not an object'},
    ], ids=['no interior orientation', 'empty', 'no field_of_view key', 'not an object'])
    def test_a_picture_that_states_no_field_of_view_is_still_downloaded(self, monkeypatch, tmp_path,
                                                                       properties):
        """The asymmetry that makes the guard safe: it refuses only what the item AFFIRMS is not 360.
        `pers:interior_orientation` is a STAC extension the catalog is under no obligation to keep serving,
        and an absent field is exactly the absence-of-evidence a verdict must not rest on (#99). Getting
        this backwards would ledger a whole city the day the field moved."""
        panoramax_session(monkeypatch, FakeResponse(payload=dict(PANORAMIC_ITEM, properties=properties)),
                          FakeResponse(chunks=[jpeg_bytes(120)]))

        assert downloaders.panoramax.download_single_pano(str(tmp_path), PANORAMAX_PANO) \
            == DownloadResult.success

    def test_an_existing_file_is_the_resume_marker_and_costs_no_request(self, monkeypatch, tmp_path):
        shard = tmp_path / PANORAMAX_SHARD
        shard.mkdir()
        (shard / ('%s.jpg' % PANORAMAX_PANO['pano_id'])).write_bytes(jpeg_bytes(9))
        session = panoramax_session(monkeypatch)

        assert downloaders.panoramax.download_single_pano(str(tmp_path), PANORAMAX_PANO) \
            == DownloadResult.skipped
        assert session.calls == []


class TestPanoramaxChunking:
    def test_an_empty_chunk_is_skipped_rather_than_written(self, monkeypatch, tmp_path):
        """requests yields b'' for a keep-alive chunk. Writing it is harmless; the `if chunk:` guard exists
        so the two downloaders behave identically, and this closes the branch rather than leaving it in
        .coveragerc's enumerated remainder the way the Mapillary copy is."""
        body = jpeg_bytes(120)
        panoramax_session(monkeypatch, FakeResponse(payload=PANORAMIC_ITEM),
                          FakeResponse(chunks=[body[:64], b'', body[64:]]))

        assert (downloaders.panoramax.download_single_pano(str(tmp_path), PANORAMAX_PANO)
                == DownloadResult.success)
        assert (tmp_path / PANORAMAX_SHARD / ('%s.jpg' % PANORAMAX_PANO['pano_id'])).read_bytes() == body


class TestPanoramaxSeams:
    """The three body readers, driven directly. download_single_pano composes them; these say what each one
    decides on its own, which is where the positive-evidence rule (#99) actually lives."""

    def test_the_field_of_view_reader_agrees_with_both_measured_items(self):
        assert downloaders.panoramax.declared_field_of_view(PANORAMIC_ITEM) == 360
        assert downloaders.panoramax.declared_field_of_view(FLAT_ITEM) == 92
        assert downloaders.panoramax.declared_field_of_view({}) is None
        assert downloaders.panoramax.declared_field_of_view({'pers:interior_orientation': None}) is None

    def test_the_hd_reader_returns_the_measured_href_and_never_sd(self):
        assert downloaders.panoramax.hd_asset_url(PANORAMIC_ITEM) \
            == PANORAMIC_ITEM['assets']['hd']['href']
        # sd is a different frame; storing it under dimensions describing hd is how every label in the city
        # ends up skipped by the cropper's dims_mismatch preflight.
        assert downloaders.panoramax.hd_asset_url(PANORAMIC_ITEM) \
            != PANORAMIC_ITEM['assets']['sd']['href']
        assert downloaders.panoramax.hd_asset_url({'assets': {'sd': {'href': 'https://x/sd.jpg'}}}) is None
        # Zero renditions listed is not a listing (2026-09-17 review).
        with pytest.raises(downloaders.panoramax.PanoramaxErrorResponse, match='empty assets block'):
            downloaders.panoramax.hd_asset_url({'assets': {}})

    def test_the_not_found_reader_needs_the_catalogs_WHOLE_fingerprint(self):
        """Both measured fields, not just the one that reads like prose.

        `{"message": "Not Found"}` is the DEFAULT 404 body of AWS API Gateway's HTTP API - the kind of
        thing likeliest to sit in front of a community API without anyone here knowing - and the usual
        shape of a hand-written JSON 404 in an Express or Koa app, so a match on the message alone accepts
        a stranger's reply as the catalog's verdict and ledgers a whole city off it. That is the same
        failure the 2026-09-09 review closed one level up by reading the body at all, one field short of
        closed: reading a body and then matching a substring every proxy on the internet also emits is not
        positive evidence (#99).

        `status` is compared numerically for the #46 reason is_panoramic_field_of_view gives - the catalog
        is free to serve it as a string - and the cost of getting the tolerance wrong is asymmetric here:
        too strict means an absent picture is re-requested nightly (noisy, self-announcing, free to fix),
        too loose means a permanent downloaded=0 row that nothing downstream will ever revisit.

        Both halves are pinned from both sides. The message half was not until 2026-09-17: every refused
        payload either lacked the status or lacked a string message, so `return isinstance(message, str)`
        survived the whole suite, and so did `'not found' in str(message).lower()` - a non-string message
        that happens to CONTAIN the words is not the catalog's message field.
        """
        not_found = downloaders.panoramax.is_catalog_not_found
        status, body = OBSERVED_PANORAMAX_NOT_FOUND_2026_09_08
        assert not_found(FakeResponse(status_code=status, payload=body))
        assert not_found(FakeResponse(status_code=404,
                                      payload={'status': '404', 'message': 'Feature not found'}))
        # The catalog is free to ADD fields; the verdict must survive that or every absent picture becomes
        # a nightly retry forever.
        assert not_found(FakeResponse(status_code=404,
                                      payload=dict(body, detail='https://api.panoramax.xyz/errors/404')))

        for payload in ({'message': 'Not Found'},
                        {'message': 'Feature not found'},
                        {'status': 500, 'message': 'Feature not found'},
                        {'status': None, 'message': 'Feature not found'},
                        {'status': 404},
                        {'status': 404, 'message': None},
                        {'status': 404, 'message': 'Forbidden'},
                        {'status': 404, 'message': 'Rate limit exceeded'},
                        {'status': 404, 'message': {'text': 'Feature not found'}},
                        {'status': 404, 'message': ['Feature not found']}):
            assert not not_found(FakeResponse(status_code=404, payload=payload)), payload

    def test_the_record_gate_folds_case_because_the_catalog_does(self, monkeypatch, tmp_path):
        """Measured 2026-09-17: GET /api/pictures/4EBD63BC-... (upper-case) is a 200 whose body says
        "id": "4ebd63bc-..." - the catalog resolves case-insensitively and answers with the canonical
        lower-case form, as RFC 4122 s3 says a UUID reader must. A str-only compare raised "does not name
        that picture (id='4ebd63bc-...')" for every upper-case id on every run, unledgered: the #46 shape
        require_picture_record's own docstring warns of, a message that looks like a match.

        Driven through download_single_pano rather than the seam alone, because the store path and the
        metadata URL must both keep the id AS THE APP GAVE IT - that is what the labels reference and what
        CropRunner will look up - while only the comparison folds."""
        upper = {'pano_id': PANORAMIC_ITEM['id'].upper(), 'source': 'panoramax'}
        assert upper['pano_id'] != PANORAMIC_ITEM['id'], 'the fixture id must have letters to fold'
        session = panoramax_session(monkeypatch, FakeResponse(payload=PANORAMIC_ITEM),
                                    FakeResponse(chunks=[jpeg_bytes(120)]))

        assert downloaders.panoramax.download_single_pano(str(tmp_path), upper) == DownloadResult.success
        assert session.calls[0][0].endswith('/pictures/%s' % upper['pano_id'])
        assert os.listdir(tmp_path / upper['pano_id'][:2]) == ['%s.jpg' % upper['pano_id']]
        assert downloaders.panoramax.require_picture_record(PANORAMIC_ITEM, upper['pano_id']) is None
        # Both sides fold, not just ours: the catalog answers lower-case today, and RFC 4122 lets an emitter
        # be sloppy tomorrow. Folding one side only passes every other assertion here.
        assert downloaders.panoramax.require_picture_record(dict(PANORAMIC_ITEM, id=upper['pano_id']),
                                                            PANORAMIC_ITEM['id']) is None
        with pytest.raises(downloaders.panoramax.PanoramaxErrorResponse, match='does not name'):
            downloaders.panoramax.require_picture_record(PANORAMIC_ITEM, FLAT_ITEM['id'].upper())

    def test_the_record_gate_accepts_only_the_picture_that_was_asked_for(self):
        require = downloaders.panoramax.require_picture_record
        assert require(PANORAMIC_ITEM, PANORAMIC_ITEM['id']) is None

        for payload in ([], None, 'x', {}, {'id': None},
                        {'status': 404, 'message': 'Feature not found'},
                        dict(PANORAMIC_ITEM, id=FLAT_ITEM['id'])):
            with pytest.raises(downloaders.panoramax.PanoramaxErrorResponse):
                require(payload, PANORAMIC_ITEM['id'])

    def test_an_envelope_message_cannot_flood_the_log(self):
        """DownloadRunner logs str(e) per failed pano into a 10 MB x 3 rotation, so an uncapped body times a
        city's corpus rotates away the night's own diagnosis. Every field of the envelope comes from the
        same untrusted place, so both are capped, not just the one that looks like prose."""
        message = 'x' * 100_000
        with pytest.raises(downloaders.panoramax.PanoramaxErrorResponse) as excinfo:
            downloaders.panoramax.require_picture_record({'status': message, 'message': message}, 'some-id')

        assert len(str(excinfo.value)) < 1000



class TestMakeGroupWritable:
    """Group bits are added to a file's modes, never set outright (#247)."""

    @posix_only
    def test_a_file_gains_group_read_write_and_nothing_for_other(self, tmp_path, umask_077):
        (tmp_path / 'f').write_text('x')

        common.make_group_writable(str(tmp_path / 'f'))

        assert os.stat(tmp_path / 'f').st_mode & 0o7777 == 0o660

    def test_a_path_that_is_gone_is_not_an_error(self, tmp_path):
        common.make_group_writable(str(tmp_path / 'gone'))


class TestMakeSharedDir:
    """Group access comes from the umask; the folder's mode is never changed."""

    @posix_only
    def test_new_folders_let_the_group_write_and_others_read(self, tmp_path, umask_077):
        common.make_shared_dir(str(tmp_path / 'city' / 'ab'))

        assert os.stat(tmp_path / 'city').st_mode & 0o777 == 0o775
        assert os.stat(tmp_path / 'city' / 'ab').st_mode & 0o777 == 0o775

    @posix_only
    def test_the_umask_is_put_back(self, tmp_path, umask_077):
        common.make_shared_dir(str(tmp_path / 'd'))

        assert os.umask(0o077) == 0o077

    @posix_only
    def test_the_umask_is_put_back_when_the_folder_cannot_be_made(self, tmp_path, umask_077):
        (tmp_path / 'f').write_text('a file where the folder should go')

        with pytest.raises(FileExistsError):
            common.make_shared_dir(str(tmp_path / 'f'))

        assert os.umask(0o077) == 0o077

    @posix_only
    def test_an_existing_folder_keeps_its_modes(self, tmp_path):
        (tmp_path / 'd').mkdir()
        os.chmod(tmp_path / 'd', 0o750)

        common.make_shared_dir(str(tmp_path / 'd'))

        assert os.stat(tmp_path / 'd').st_mode & 0o7777 == 0o750

    def test_no_mode_is_ever_set(self, tmp_path, monkeypatch):
        def refuse(*args, **kwargs):
            raise AssertionError('make_shared_dir must not chmod')

        monkeypatch.setattr(os, 'chmod', refuse)

        common.make_shared_dir(str(tmp_path / 'city' / 'ab'))

        assert (tmp_path / 'city' / 'ab').is_dir()
