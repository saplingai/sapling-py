"""Exercise the asynchronous detector without live submissions."""

import io
import json
from threading import Event

import pytest
import requests
import responses

from sapling import SaplingClient, SaplingError
from sapling.cli import EXIT_CHECK_FAILED, EXIT_ERROR, EXIT_OK, main

KEY = 'a' * 32
RETRY = 'private-retry-key'
JOB = 'ef9d8797-3e6f-4a73-b250-fb03ace57769'
BASE = 'https://api.sapling.ai/api/v1/aidetect'
MODEL = BASE + '/models'
BULK = BASE + '/bulk'
STATUS = BULK + '/' + JOB
RESULTS = STATUS + '/results'
CAPABILITIES = {'supports_strict_version': True, 'supports_bulk_idempotency': True}
INPUT = [{'text': ' private document ', 'id': 'private-id'}, {'text': '二'}, {'text': 'Third'}]
QUEUED = dict(bulk_id=JOB, status='queued', total_items=3, total_chars=24,
              succeeded=0, failed=0, pending=3)
PARTIAL = dict(QUEUED, status='partial', succeeded=2, failed=1, pending=0)
PIN = {'version': 'v1', 'strict_version': True}
GOOD = dict(version='v1', language={'code': 'en'}, language_supported=True,
            low_confidence=False, score=0.65, verdict='mixed', text='private text')
ROWS = [
    {'index': 0, 'id': 'private-id', 'status': 'succeeded', 'result': GOOD},
    {'index': 1, 'status': 'failed', 'error': 'private reason', 'result': None},
    {'index': 2, 'status': 'succeeded', 'result': dict(GOOD, low_confidence=True)},
]


@pytest.fixture
def client():
    return SaplingClient(KEY)


def page(offset=0, limit=2, **extra):
    data = dict(PARTIAL, offset=offset, limit=limit, items=ROWS[offset:offset + limit], **PIN)
    data.update(extra)
    return data


def register(data):
    query = f"?offset={data['offset']}&limit={data['limit']}"
    responses.add(responses.GET, RESULTS + query, json=data)


@responses.activate
def test_keyed_envelope_combines_preflights_and_rechecks_before_replay(client):
    # A replay can recover an existing job even after the model disappears.
    for repeat in (False, True):
        responses.add(responses.GET, MODEL, json=dict(CAPABILITIES, models=[]))
        job = dict(PARTIAL if repeat else QUEUED, idempotency_replayed=repeat, **PIN)
        if not repeat:
            job['callback'] = {'secret': 'private'}
        responses.add(responses.POST, BULK, json=job, status=202)
        params = dict(PIN, callback_url='https://example.org/complete', sent_scores=False)
        assert client.aidetect_bulk(iter(INPUT), idempotency_key=RETRY, **params) == job
        req = responses.calls[-1].request
        assert req.headers['Authorization'] == 'Bearer ' + KEY and req.url == BULK
        assert json.loads(req.body) == dict(
            params, submission={'items': INPUT, 'idempotency_key': RETRY})
    responses.add(responses.GET, MODEL, json={'supports_strict_version': True})
    with pytest.raises(ValueError, match='supports_bulk_idempotency'):
        client.aidetect_bulk(INPUT, idempotency_key=RETRY, **PIN)
    assert [c.request.method for c in responses.calls] == ['GET', 'POST'] * 2 + ['GET']
    for call in list(responses.calls)[::2]:
        assert 'Authorization' not in call.request.headers and not call.request.body


@pytest.mark.parametrize('field,value', [
    ('supports_bulk_idempotency', 1), ('supports_bulk_idempotency', 'true'),
    ('supports_strict_version', False), ('supports_strict_version', None),
])
@responses.activate
def test_unsupported_server_never_receives_items(client, field, value):
    responses.add(responses.GET, MODEL, json={**CAPABILITIES, field: value})
    with pytest.raises(ValueError, match=field):
        client.aidetect_bulk(INPUT, idempotency_key=RETRY, **PIN)
    assert len(responses.calls) == 1


@pytest.mark.parametrize('options', [
    {'idempotency_key': ''}, {'idempotency_key': 'a' * 129}, {'idempotency_key': 'private\n'},
    {'strict_version': 'false'}, {'strict_version': True}, {'sent_scores': 1},
    {'version': 'bad path'}, {'lang': 'bad path'}, {'callback_url': 'http://example.org'},
    {'callback_url': 'https://user:private@example.org/path'},
])
@responses.activate
def test_bad_options_fail_before_lookup(client, options):
    with pytest.raises(ValueError) as exc:
        client.aidetect_bulk(INPUT, **options)
    assert not responses.calls and 'private' not in str(exc.value)


@responses.activate
def test_item_count_size_identity_and_unknown_options_checked_before_lookup(client):
    full = {'text': 'x' * 200000}
    for items in (None, [], ['text'], [{}], [{'text': '\u200b'}], [{'text': 'a\x00b'}],
                  [dict(full, zero_retention=True)], [dict(full, id='a' * 129)],
                  [dict(full, id='a\x00')], [INPUT[0]] * 2, [INPUT[-1]] * 1001,
                  [{'text': 'z' * 200001}], [full] * 5 + [INPUT[-1]]):
        with pytest.raises(ValueError) as exc:
            client.aidetect_bulk(items, idempotency_key=RETRY, **PIN)
        assert 'private' not in str(exc.value)
    assert not responses.calls


@pytest.mark.parametrize('data', [
    {}, dict(QUEUED), dict(QUEUED, idempotency_replayed='yes', **PIN),
    dict(QUEUED, idempotency_replayed=True), dict(QUEUED, idempotency_replayed=True,
                                                 strict_version=True, version='v2'),
])
@responses.activate
def test_malformed_paid_receipt_is_never_retried(client, data):
    responses.add(responses.GET, MODEL, json=CAPABILITIES)
    responses.add(responses.POST, BULK, status=202, json=data)
    with pytest.raises(ValueError) as exc:
        client.aidetect_bulk(INPUT, idempotency_key=RETRY, **PIN)
    if data:
        assert JOB in str(exc.value)
    assert [c.request.method for c in responses.calls] == ['GET', 'POST']


@pytest.mark.parametrize('status', [307, 308, 402, 409, 429, 503])
@responses.activate
def test_no_redirect_or_automatic_rebill_and_error_text_is_private(client, status):
    responses.add(responses.POST, BULK, status=status,
                  headers={'Location': 'https://example.org', 'Retry-After': '99'},
                  json={'msg': 'private data', 'code': 'example'})
    with pytest.raises(SaplingError) as exc:
        client.aidetect_bulk(INPUT)
    assert exc.value.status_code == status and exc.value.code == 'example'
    assert 'private' not in str(exc.value) and len(responses.calls) == 1


@pytest.mark.parametrize('configured,expected', [
    (120, [7, 2]), (None, [7, 2]), ((3, 120), [(3, 7), (2, 2)]),
    ((None, 4), [(7, 4), (2, 2)]), ((1.5, None), [(1.5, 7), (1.5, 2)]),
])
@responses.activate
def test_poll_caps_each_timeout_and_resumes_without_submit(configured, expected, monkeypatch):
    client = SaplingClient(KEY, timeout=configured)
    now = [0]
    monkeypatch.setattr('sapling.client.time.monotonic', lambda: now[0])
    monkeypatch.setattr('sapling.client.time.sleep', lambda n: now.__setitem__(0, now[0] + n))
    responses.add(responses.GET, STATUS, json=QUEUED)
    responses.add(responses.GET, STATUS, json=dict(QUEUED, status='running'))
    responses.add(responses.GET, STATUS, json=PARTIAL)
    with pytest.raises(TimeoutError):
        client.wait_for_aidetect_bulk(JOB, timeout=7, poll_interval=5)
    assert now[0] == 7 and [c.request.req_kwargs['timeout'] for c in responses.calls] == expected
    assert client.wait_for_aidetect_bulk(JOB) == PARTIAL
    assert all(c.request.method == 'GET' for c in responses.calls)


def test_poll_deadline_limits_blocked_transport_without_late_callbacks(monkeypatch):
    release, closed = Event(), Event()
    seen, events = [], []
    client = SaplingClient(KEY, on_rate_limit=events.append)
    response = requests.Response()
    response.status_code = 200
    response.headers.update({'X-RateLimit-Limit': '1', 'X-RateLimit-Remaining': '0',
                             'X-RateLimit-Reset': '4'})
    response.close = closed.set

    def blocked(method, url, **options):
        seen.append((method, url))
        release.wait(2)
        return response

    monkeypatch.setattr(client.session, 'request', blocked)
    try:
        with pytest.raises(TimeoutError, match='same bulk_id'):
            client.wait_for_aidetect_bulk(JOB, timeout=0.1)
        assert not closed.is_set()
    finally:
        release.set()
    assert closed.wait(1)
    assert seen == [('GET', STATUS)] and not events


@responses.activate
def test_poll_closes_trickling_status_and_rejects_late_terminal_result(client, monkeypatch):
    now = [0]
    chunks = []

    def trickle(self, *args, **kwargs):
        for piece in [b' ', json.dumps(PARTIAL).encode(), b' ']:
            now[0] += 1
            chunks.append(piece)
            yield piece

    monkeypatch.setattr('sapling.client.time.monotonic', lambda: now[0])
    monkeypatch.setattr(requests.Response, 'iter_content', trickle)
    responses.add(responses.GET, STATUS, json=PARTIAL)
    with pytest.raises(TimeoutError, match='same bulk_id'):
        client.wait_for_aidetect_bulk(JOB, timeout=2)
    assert len(chunks) == 2 and len(responses.calls) == 1


@responses.activate
def test_poll_preserves_shorter_network_and_api_errors(client):
    responses.add(responses.GET, STATUS, body=requests.ReadTimeout('interrupted'))
    with pytest.raises(requests.ReadTimeout):
        client.wait_for_aidetect_bulk(JOB, timeout=5)
    responses.add(responses.GET, STATUS, status=429,
                  json={'code': 'rate_limited', 'msg': 'private'})
    with pytest.raises(SaplingError) as exc:
        client.wait_for_aidetect_bulk(JOB, timeout=5)
    assert exc.value.code == 'rate_limited' and 'private' not in str(exc.value)
    assert len(responses.calls) == 2


@responses.activate
def test_invalid_read_args_fail_locally(client):
    for bulk_id in ('', '../private', JOB + '?key=private', JOB + '/results', None):
        with pytest.raises(ValueError):
            client.aidetect_bulk_status(bulk_id)
    for value in (True, 0, -1, float('nan'), float('inf')):
        with pytest.raises(ValueError):
            client.wait_for_aidetect_bulk(JOB, timeout=value)
        with pytest.raises(ValueError):
            client.wait_for_aidetect_bulk(JOB, poll_interval=value)
    for request_timeout in ((1,), (2, 3, 4), (0, None), (None, False)):
        with pytest.raises(ValueError):
            SaplingClient(KEY, timeout=request_timeout).wait_for_aidetect_bulk(JOB)
    for options in ({'offset': -1}, {'offset': False}, {'limit': True},
                    {'limit': 1001}, {'expected_version': ' '}):
        with pytest.raises(ValueError):
            client.aidetect_bulk_results(JOB, **options)
    assert not responses.calls


@responses.activate
def test_stream_is_lazy_and_resumable_after_page_error(client):
    register(page())
    responses.add(responses.GET, RESULTS + '?offset=2&limit=2', status=429)
    stream = client.iter_aidetect_bulk_results(JOB, page_size=2)
    assert not responses.calls
    assert next(stream) == ROWS[0] and next(stream) == ROWS[1]
    assert len(responses.calls) == 1
    with pytest.raises(SaplingError) as exc:
        next(stream)
    assert exc.value.status_code == 429 and len(responses.calls) == 2
    register(page(offset=2))
    assert list(client.iter_aidetect_bulk_results(JOB, page_size=2, offset=2)) == ROWS[2:]


@pytest.mark.parametrize('changes', [
    {'bulk_id': '00000000-1111-2222-3333-444444444444'}, {'items': []}, {'offset': True},
    {'items': [ROWS[1], ROWS[0]]}, {'items': [ROWS[0]]}, {'status': 'running'},
    {'items': [ROWS[0], dict(ROWS[1], index=True)]}, {'status': 'succeeded'},
    {'version': 'v2'}, {'items': [ROWS[0], dict(ROWS[1], status='queued')]},
])
@responses.activate
def test_stream_rejects_invalid_page_before_emitting_any_row(client, changes):
    responses.add(responses.GET, RESULTS, json=page(**changes))
    with pytest.raises(ValueError):
        next(client.iter_aidetect_bulk_results(JOB, page_size=2))


@responses.activate
def test_resumed_stream_validates_manual_pin_and_consistency_between_pages(client):
    legacy = page()
    for name in PIN:
        legacy.pop(name)
    register(legacy)
    with pytest.raises(ValueError, match='version'):
        client.aidetect_bulk_results(JOB, limit=2, expected_version='v2')
    register(page(offset=2))
    stream = client.iter_aidetect_bulk_results(JOB, page_size=2)
    assert next(stream) == ROWS[0] and next(stream) == ROWS[1]
    with pytest.raises(ValueError, match='changed'):
        next(stream)


@pytest.fixture
def documents(tmp_path):
    path = tmp_path / 'private-documents.jsonl'
    path.write_text('\n'.join(map(json.dumps, INPUT)), encoding='utf-8-sig')
    return str(path)


@pytest.fixture
def run(monkeypatch):
    monkeypatch.setenv('SAPLING_API_KEY', KEY)
    monkeypatch.setenv('SAPLING_IDEMPOTENCY_KEY', RETRY)

    def invoke(*args, expected=EXIT_OK):
        out, err = io.StringIO(), io.StringIO()
        code = main(['bulk-detect', *args], stdout=out, stderr=err)
        text = out.getvalue() + err.getvalue()
        assert all(value not in text for value in (KEY, 'private', RETRY, 'evil.invalid'))
        assert code == expected
        if expected == EXIT_ERROR:
            assert err.getvalue()
        else:
            assert not err.getvalue()
        return out.getvalue(), err.getvalue()
    return invoke


@responses.activate
def test_cli_offline_is_default_even_with_keys_and_live_needs_both(run, documents, monkeypatch):
    out, _ = run('submit', documents)
    assert 'temporarily store' in out and 'no API calls' in out
    monkeypatch.delenv('SAPLING_IDEMPOTENCY_KEY')
    _, error = run('submit', documents, '--live', expected=EXIT_ERROR)
    assert 'SAPLING_IDEMPOTENCY_KEY' in error
    monkeypatch.delenv('SAPLING_API_KEY')
    _, error = run('submit', documents, '--live', '--idempotency-key', RETRY, expected=EXIT_ERROR)
    assert 'SAPLING_API_KEY' in error and 'https://sapling.ai/api_settings' in error
    _, custom = run('status', JOB, '--hostname', 'https://example.org', expected=EXIT_ERROR)
    assert 'SAPLING_API_KEY' in custom and 'sapling.ai' not in custom
    out, _ = run('submit', documents, '--dry-run', '--model-version', 'v1', '--strict-version',
                 '--json')
    assert json.loads(out) == dict(dry_run=True, total_items=3, total_chars=24, items_with_id=1)
    assert not responses.calls


@responses.activate
def test_cli_bulk_input_errors_include_safe_diagnostics(run, tmp_path, monkeypatch):
    path = tmp_path / 'private.jsonl'
    _, error = run('submit', str(path), expected=EXIT_ERROR)
    assert 'not found' in error
    path.write_bytes(b'\xff')
    _, error = run('submit', str(path), expected=EXIT_ERROR)
    assert 'UTF-8' in error

    def deny(*args, **kwargs):
        raise PermissionError(f'cannot read private document at {path}')

    monkeypatch.setattr('sapling.cli.open', deny, raising=False)
    _, error = run('submit', str(path), expected=EXIT_ERROR)
    assert 'permission' in error and not responses.calls


@pytest.mark.parametrize('raw', [
    b'{"text":"private"}\n{"text":"private","text":"two"}',
    b'{"text":"private"}\n\n{"text":"two"}', b'{"text":"private"}\n\xff', b'[]', b'',
])
@responses.activate
def test_cli_malformed_late_input_never_starts_a_job(run, tmp_path, raw):
    path = tmp_path / 'private.jsonl'
    path.write_bytes(raw)
    for mode in ('--dry-run', '--live'):
        out, _ = run('submit', str(path), mode, expected=EXIT_ERROR)
        assert not out and not responses.calls


@responses.activate
def test_cli_receipt_and_resume_emit_only_safe_fields(run, documents):
    job = dict(QUEUED, idempotency_replayed=False, callback={'secret': 'private'}, **PIN)
    responses.add(responses.GET, MODEL, json=CAPABILITIES)
    responses.add(responses.POST, BULK, status=202, json=job)
    out, _ = run('submit', documents, '--live', '--json', '--model-version', 'v1',
                 '--strict-version')
    assert json.loads(out) == dict(QUEUED, idempotency_replayed=False)
    assert json.loads(responses.calls[1].request.body) == dict(
        PIN, submission=dict(items=INPUT, idempotency_key=RETRY))
    responses.add(responses.GET, STATUS, json=dict(PARTIAL, callback={'url': 'private'}))
    out, _ = run('status', JOB, '--wait', '3', '--json', expected=EXIT_CHECK_FAILED)
    assert json.loads(out) == PARTIAL
    register(page())
    register(page(offset=2))
    out, _ = run('results', JOB, '--page-size', '2', expected=EXIT_CHECK_FAILED)
    rows = list(map(json.loads, out.splitlines()))
    assert rows[0] == dict(index=0, status='succeeded', review_status='eligible',
                           verdict='mixed', score=0.65, version='v1')
    assert rows[1] == dict(index=1, status='failed')
    assert rows[2] == dict(index=2, status='succeeded', review_status='low_confidence',
                           version='v1')
    out, _ = run('results', JOB, '--page-size', '2', '--offset', '2', '--expected-version', 'v1')
    assert json.loads(out) == rows[2]
    assert [c.request.method for c in responses.calls].count('POST') == 1


@responses.activate
def test_cli_interrupted_page_preserves_completed_rows_without_requeuing(run):
    register(page())
    responses.add(responses.GET, RESULTS + '?offset=2&limit=2',
                  body=requests.ConnectionError('private'))
    out, err = run('results', JOB, '--page-size', '2', expected=EXIT_ERROR)
    assert [json.loads(r)['index'] for r in out.splitlines()] == [0, 1]
    assert 'Resume' in err and 'bulk_id' in err
    assert [c.request.method for c in responses.calls] == ['GET', 'GET']


@responses.activate
def test_cli_poll_timeout_is_resumable_and_private(run):
    responses.add(responses.GET, STATUS, body=TimeoutError('private ' + KEY))
    out, error = run('status', JOB, '--wait', '3', expected=EXIT_ERROR)
    assert not out and 'timed out' in error and 'same bulk_id' in error
    assert [c.request.method for c in responses.calls] == ['GET']


@pytest.mark.parametrize('status,code,expected', [
    (402, 'payment_required', 'tab=billing'), (409, 'idempotency_conflict', 'original items'),
    (429, 'rate_limited', 'rate_limited'), (503, 'private', '503'),
])
@responses.activate
def test_cli_no_key_or_document_in_payment_conflict_and_retry_errors(
        run, documents, status, code, expected):
    responses.add(responses.GET, MODEL, json=CAPABILITIES)
    payload = {'code': code, 'msg': KEY + 'private', 'billing_url': 'https://evil.invalid'}
    responses.add(responses.POST, BULK, status=status, headers={'Retry-After': '300'}, json=payload)
    out, err = run('submit', documents, '--live', expected=EXIT_ERROR)
    assert not out and expected in err
    if status == 503:
        assert 'same key' in err
    assert [c.request.method for c in responses.calls] == ['GET', 'POST']


@responses.activate
def test_cli_ambiguous_submit_has_no_automatic_retry(run, documents):
    responses.add(responses.GET, MODEL, json=CAPABILITIES)
    responses.add(responses.POST, BULK, body=requests.ReadTimeout('private ' + KEY))
    out, err = run('submit', documents, '--live', expected=EXIT_ERROR)
    assert not out and 'same key' in err and 'paid job may exist' in err
    assert [c.request.method for c in responses.calls] == ['GET', 'POST']
