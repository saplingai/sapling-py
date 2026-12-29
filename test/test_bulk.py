"""Exercise the asynchronous detector without live submissions."""

import json

import pytest
import responses

from sapling import SaplingClient, SaplingError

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


@responses.activate
def test_bounded_poll_uses_remaining_budget_and_resumes_without_submit(client, monkeypatch):
    now = [0]
    monkeypatch.setattr('sapling.client.time.monotonic', lambda: now[0])
    monkeypatch.setattr('sapling.client.time.sleep', lambda n: now.__setitem__(0, now[0] + n))
    responses.add(responses.GET, STATUS, json=QUEUED)
    responses.add(responses.GET, STATUS, json=dict(QUEUED, status='running'))
    responses.add(responses.GET, STATUS, json=PARTIAL)
    with pytest.raises(TimeoutError):
        client.wait_for_aidetect_bulk(JOB, timeout=7, poll_interval=5)
    assert now[0] == 7 and [c.request.req_kwargs['timeout'] for c in responses.calls] == [7, 2]
    assert client.wait_for_aidetect_bulk(JOB) == PARTIAL
    assert all(c.request.method == 'GET' for c in responses.calls)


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
