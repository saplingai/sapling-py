"""Polling and validation for the asynchronous detector client and CLI."""

import re
import time
from collections.abc import Iterable
from concurrent.futures import Future, TimeoutError as FutureTimeout
from threading import Thread, TIMEOUT_MAX
from urllib.parse import urlsplit

MAX_ITEMS = 1000
MAX_TOTAL_CHARS = 1000000
TERMINAL = ('succeeded', 'partial', 'failed')
_STATES = ('queued', 'running') + TERMINAL
_UUID = re.compile(r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}', re.I)
_VERSION = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,15}')
_INVALID_TEXT = re.compile(r'[\x00\ud800-\udfff]')
_VISIBLE = re.compile(r'[^\s\u200b\u2060\ufeff\u00ad]')
_TIMED_OUT = 'bulk polling timed out. Resume with the same bulk_id'


class BulkError(ValueError):
    """Safe diagnostics without document contents, caller-supplied item IDs or keys."""


def _integer(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def check_seconds(value, field):
    if (not isinstance(value, (int, float)) or isinstance(value, bool)
            or not 0 < value <= TIMEOUT_MAX):
        raise BulkError(f'{field} must be a positive finite number of seconds')


def poll_timeout(configured, remaining):
    """Preserve separate Requests connect/read limits while bounding each poll."""
    def cap(seconds):
        if seconds is None:
            return remaining
        check_seconds(seconds, 'request timeout')
        return min(seconds, remaining)

    if isinstance(configured, tuple):
        if len(configured) != 2:
            raise BulkError('expected a pair of connect and read timeouts')
        return cap(configured[0]), cap(configured[1])
    return cap(configured)


def remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError(_TIMED_OUT) from None
    return seconds


def read_poll(deadline, send):
    """Bound a single read-only status GET, including DNS, headers and a slow body."""
    result = Future()

    def read():
        try:
            with send() as response:
                remaining(deadline)
                body = bytearray()
                # Status JSON is small. Stop a trickling response at the next byte.
                for chunk in response.iter_content(chunk_size=1):
                    remaining(deadline)
                    body.extend(chunk)
            result.set_result((response, body))
        except BaseException as exc:
            result.set_exception(exc)

    # Requests limits socket inactivity. A blocked resolver or a steady trickle
    # can outlast that limit. Never wait on a stuck transport during shutdown.
    remaining(deadline)
    Thread(target=read, daemon=True).start()
    try:
        reply = result.result(timeout=remaining(deadline))
    except FutureTimeout:
        raise TimeoutError(_TIMED_OUT) from None
    except Exception:
        # A socket timeout can fire just as the polling deadline elapses.
        remaining(deadline)
        raise
    remaining(deadline)
    return reply


def job_id(value):
    if not isinstance(value, str) or not _UUID.fullmatch(value):
        raise BulkError('expected a bulk_id in UUID format')
    return value.lower()


def check_page(offset, limit, expected_version):
    if not _integer(offset) or not _integer(limit) or not 1 <= limit <= 1000:
        raise BulkError('offset must be a nonnegative integer and limit an integer from 1 to 1000')
    if expected_version is not None:
        _check_version(expected_version)


def _check_version(version):
    if not isinstance(version, str) or not _VERSION.fullmatch(version):
        raise BulkError('invalid detector version')


def checked_items(rows, *, single_job):
    """Validate in order and enforce unique IDs across the whole input."""
    if not isinstance(rows, Iterable) or isinstance(rows, (str, bytes, dict, set, frozenset)):
        raise BulkError('items must be an ordered iterable of documents')
    seen = set()
    total = 0
    for index, item in enumerate(rows):
        if single_job and index >= MAX_ITEMS:
            raise BulkError('a bulk job accepts at most 1,000 items')
        if not isinstance(item, dict) or item.keys() - {'text', 'id'}:
            raise BulkError(f'item {index} must contain text and optionally id only')
        text = item.get('text')
        if (not isinstance(text, str) or len(text) > 200000 or not _VISIBLE.search(text)
                or _INVALID_TEXT.search(text)):
            raise BulkError(f'item {index} needs nonblank text up to 200,000 characters')
        total += len(text)
        if single_job and total > MAX_TOTAL_CHARS:
            raise BulkError('a bulk job accepts up to 1,000,000 characters in total')
        row = {'text': text}
        if 'id' in item:
            identity = item['id']
            if (not isinstance(identity, str) or not identity.strip() or len(identity) > 128
                    or _INVALID_TEXT.search(identity) or identity in seen):
                raise BulkError(f'item {index} needs a unique id of 1 to 128 characters')
            row['id'] = identity
            seen.add(identity)
        yield row
    if not total:
        raise BulkError('a bulk job requires at least one item')


def _items(rows):
    return list(checked_items(rows, single_job=True))


def submission(items, *, idempotency_key=None, version=None, strict_version=None, lang=None,
               sent_scores=None, callback_url=None):
    """Copy only documented fields, in order. Validate before even the public catalog GET."""
    data = {}
    for name, flag in (('strict_version', strict_version), ('sent_scores', sent_scores)):
        if flag is not None:
            if not isinstance(flag, bool):
                raise BulkError(f'{name} must be a boolean')
            data[name] = flag
    if strict_version and version is None:
        raise BulkError('strict_version requires a detector version')
    if version is not None:
        _check_version(version)
        data['version'] = version
    if lang is not None:
        if not isinstance(lang, str) or not re.fullmatch(
                r'auto|[a-z]{2,3}(?:[-_][a-z0-9]{2,8})*', lang, flags=re.I | re.ASCII):
            raise BulkError('invalid detector language code')
        data['lang'] = lang
    if callback_url is not None:
        try:
            url = urlsplit(callback_url) if isinstance(callback_url, str) else None
            if (not url or url.scheme != 'https' or not url.hostname or url.username is not None
                    or len(callback_url) > 2048 or not callback_url.isprintable()
                    or ' ' in callback_url or url.port == 0):
                raise ValueError
        except ValueError:
            raise BulkError('callback_url must be a public HTTPS URL without credentials') from None
        data['callback_url'] = callback_url

    if idempotency_key is not None:
        if not isinstance(idempotency_key, str) or not re.fullmatch(
                r'[A-Za-z0-9._:-]{1,128}', idempotency_key):
            raise BulkError('idempotency_key requires 1-128 ASCII letters, digits or . _ : -')
        # A legacy server must reject this shape instead of queuing an unprotected job.
        data['submission'] = {'idempotency_key': idempotency_key, 'items': _items(items)}
    else:
        data['items'] = _items(items)
    return data


def check_capabilities(catalog, data):
    for option, flag in (('submission', 'supports_bulk_idempotency'),
                         ('strict_version', 'supports_strict_version')):
        if data.get(option) and (not isinstance(catalog, dict) or catalog.get(flag) is not True):
            raise BulkError(f'server does not advertise {flag}. No job submitted')


def _check_identity(data, bulk_id):
    if (not isinstance(data, dict) or job_id(data.get('bulk_id')) != bulk_id
            or data.get('status') not in _STATES or not _integer(data.get('total_items'))
            or not 1 <= data['total_items'] <= MAX_ITEMS):
        raise BulkError('invalid bulk job identity, state or size')
    if 'strict_version' in data:
        if data['strict_version'] is not True:
            raise BulkError('invalid strict_version marker')
        _check_version(data.get('version'))


def check_status(data, bulk_id):
    _check_identity(data, bulk_id)
    counts = [data.get(key) for key in ('succeeded', 'failed', 'pending')]
    if (not all(_integer(n) for n in counts) or sum(counts) != data['total_items']
            or not _integer(data.get('total_chars'))):
        raise BulkError('invalid bulk job counts')
    if data['status'] in TERMINAL:
        succeeded, failed, pending = counts
        expected = 'partial' if succeeded and failed else 'succeeded' if succeeded else 'failed'
        if pending or expected != data['status']:
            raise BulkError('inconsistent final bulk job counts')


def check_receipt(data, request):
    try:
        identifier = job_id(data.get('bulk_id') if isinstance(data, dict) else None)
    except BulkError:
        raise BulkError('unverified bulk submission. A paid job may exist') from None
    try:
        check_status(data, identifier)
        if data['total_items'] != len(request.get('submission', request)['items']):
            raise BulkError('unexpected item count')
        if 'submission' in request and not isinstance(data.get('idempotency_replayed'), bool):
            raise BulkError('missing idempotency acknowledgment')
        if request.get('strict_version') and (
                not data.get('strict_version') or data.get('version') != request['version']):
            raise BulkError('unverified strict_version')
    except BulkError as exc:
        # A paid job could already exist. Preserve its validated ID for status recovery.
        raise BulkError(f'{exc}. Check bulk_id={identifier} before resubmitting') from None


def check_results(data, bulk_id, offset, limit, expected_version):
    _check_identity(data, bulk_id)
    rows = data.get('items')
    count = min(limit, max(0, data['total_items'] - offset))
    if (not _integer(data.get('offset')) or data['offset'] != offset
            or not _integer(data.get('limit')) or data['limit'] != limit
            or not isinstance(rows, list) or len(rows) != count):
        raise BulkError('incomplete or unexpected bulk results page')
    if data.get('strict_version'):
        if expected_version is not None and expected_version != data['version']:
            raise BulkError('unexpected strict_version for this bulk job')
        expected_version = data['version']
    for index, row in enumerate(rows, start=offset):
        if (not isinstance(row, dict) or not _integer(row.get('index')) or row['index'] != index
                or row.get('status') not in ('queued', 'succeeded', 'failed')):
            raise BulkError('missing or out-of-order bulk result')
        state = row['status']
        if ((data['status'] in TERMINAL and state == 'queued')
                or (data['status'] in ('succeeded', 'failed') and state != data['status'])):
            raise BulkError('inconsistent bulk result status')
        if state == 'succeeded':
            result = row.get('result')
            if not isinstance(result, dict):
                raise BulkError('missing successful bulk result')
            if expected_version is not None and result.get('version') != expected_version:
                raise BulkError('could not verify the expected detector version')
        elif row.get('result') is not None:
            raise BulkError('unexpected result for unfinished or failed item')
