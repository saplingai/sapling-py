"""Offline job planning never calls the API, even with credentials configured."""

import io
import json
import os
import stat
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from sapling import _bulk_plan, cli

POSIX = pytest.mark.skipif(os.name != 'posix', reason='Private output uses POSIX permissions')


@pytest.fixture
def plan(tmp_path, monkeypatch):
    def offline(*args, **kwargs):
        pytest.fail('offline planning must not construct an API client or use the network')

    monkeypatch.setattr('sapling.cli.SaplingClient', offline)
    monkeypatch.setattr('requests.Session.request', offline)
    monkeypatch.setenv('SAPLING_API_KEY', 'a' * 32)
    monkeypatch.setenv('SAPLING_IDEMPOTENCY_KEY', 'private-saved-key')
    source = tmp_path / 'private-source.jsonl'
    target = tmp_path / 'private-output'

    def run(*flags, expected=cli.EXIT_OK):
        out, err = io.StringIO(), io.StringIO()
        code = cli.main(['bulk-detect', 'plan', str(source), *flags], stdout=out, stderr=err)
        assert code == expected
        assert not (err.getvalue() if expected == cli.EXIT_OK else out.getvalue())
        message = out.getvalue() or err.getvalue()
        assert message and 'private' not in message and 'a' * 32 not in message
        return message

    return source, target, run


def write(source, records):
    with source.open('w', encoding='utf-8-sig') as handle:
        for row in records:
            handle.write(json.dumps(row, ensure_ascii=False) + '\n')


def test_summary_never_writes_or_generates_keys(plan, monkeypatch):
    source, target, run = plan
    monkeypatch.setattr(uuid, 'uuid4', lambda: pytest.fail('no key needed for counts'))
    write(source, ({'id': f'private{i}', 'text': 'private 🙂'} for i in range(1001)))
    before = source.read_bytes()
    assert json.loads(run('--json')) == dict(total_items=1001, total_chars=9009, total_jobs=2)
    assert 'total_jobs=2' in run()
    assert list(source.parent.iterdir()) == [source] and before == source.read_bytes()


def test_counts_without_keys_and_refuse_live_or_abbreviated_output(plan, monkeypatch):
    source, target, run = plan
    monkeypatch.delenv('SAPLING_IDEMPOTENCY_KEY')
    monkeypatch.delenv('SAPLING_API_KEY')
    write(source, [{'text': 'private'}])
    assert 'total_items=1' in run()
    for flags in (['--live'], ['--out', str(target)]):
        with pytest.raises(SystemExit):
            run(*flags)
    assert not target.exists()


def test_counts_available_when_private_output_cannot_be_guaranteed(plan, monkeypatch):
    source, target, run = plan
    monkeypatch.setattr(_bulk_plan, 'os', SimpleNamespace(name='nt'))
    write(source, [{'text': 'private'}])
    assert 'total_items=1' in run()
    assert 'POSIX' in run('--output-dir', str(target), expected=cli.EXIT_ERROR)
    assert not target.exists()


@POSIX
def test_split_thousand_articles_and_validate_each_for_submission(plan):
    source, target, run = plan
    text = 'private' + '🙂' * 5993
    write(source, ({'id': f'private{i}', 'text': text} for i in range(1000)))
    summary = dict(total_items=1000, total_chars=6000000, total_jobs=7)
    assert json.loads(run('--json')) == summary
    report = run('--output-dir', str(target), '--json')
    assert json.loads(report) == summary
    assert stat.S_IMODE(target.stat().st_mode) == 0o700
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in target.iterdir())
    manifest = (target / 'manifest.json').read_text(encoding='utf-8')
    assert 'private' not in manifest and 'a' * 32 not in manifest
    data = json.loads(manifest)
    jobs = data.pop('jobs')
    assert data == summary and len(jobs) == 7 and len(list(target.iterdir())) == 8
    keys = set()
    for number, job in enumerate(jobs):
        size = 166 if number < 6 else 4
        key = job['idempotency_key']
        assert uuid.UUID(key).version == 4 and key not in keys and key not in report
        keys.add(key)
        assert job == dict(file=f'job-{number + 1:06d}.jsonl', start_index=166 * number,
                           total_items=size, total_chars=size * 6000, idempotency_key=key)
        chunk = target / job['file']
        with chunk.open(encoding='utf-8') as handle:
            assert [json.loads(line) for line in handle] == [
                {'id': f'private{i}', 'text': text}
                for i in range(job['start_index'], job['start_index'] + size)]
        out = io.StringIO()
        assert cli.main(['bulk-detect', 'submit', str(chunk), '--dry-run', '--json',
                         '--idempotency-key', key], stdout=out) == cli.EXIT_OK
        assert json.loads(out.getvalue()) == dict(
            dry_run=True, total_items=size, total_chars=size * 6000, items_with_id=size)
    assert 'exist' in run('--output-dir', str(target), expected=cli.EXIT_ERROR)
    assert (target / 'manifest.json').read_text(encoding='utf-8') == manifest


@POSIX
def test_both_boundaries_are_inclusive_and_preserve_unicode_and_whitespace(plan):
    source, target, run = plan
    first = [{'text': 'x' * 200000}] * 5
    second = [{'text': ' β\n🙂 '}] * 1000
    last = [{'text': 'ok'}]
    write(source, first + second + last)
    run('--output-dir', str(target))
    jobs = json.loads((target / 'manifest.json').read_text(encoding='utf-8'))['jobs']
    assert [j['start_index'] for j in jobs] == [0, 5, 1005]
    assert [j['total_chars'] for j in jobs] == [1000000, 5000, 2]
    for job, expected in zip(jobs, (first, second, last)):
        with (target / job['file']).open(encoding='utf-8') as handle:
            assert [json.loads(line) for line in handle] == expected


@POSIX
@pytest.mark.parametrize('suffix', [
    b'{"id":"private-zero","text":"duplicate across jobs"}\n',
    b'{"text":"private","text":"bad"}\n', b'invalid-private-json\n',
    b'{"text":"\\ud800"}\n', b'{"text":"\\u200b"}\n', b'{"text":"private","extra":2}\n',
    b'{"text":"private","id":null}\n', b'\xff\n', b'\n{"text":"private"}\n',
    b'{"text":"' + b'x' * 200001 + b'"}\n',
], ids=['id', 'duplicate-field', 'json', 'surrogate', 'blank-text', 'extra-field',
        'null-id', 'encoding', 'blank-line', 'length'])
def test_late_invalid_record_discards_complete_earlier_jobs(plan, suffix):
    source, target, run = plan
    write(source, [{'text': 'ok', 'id': 'private-zero'}] + [{'text': 'ok'}] * 1001)
    with source.open('ab') as handle:
        handle.write(suffix)
    run(expected=cli.EXIT_ERROR)
    run('--output-dir', str(target), '--json', expected=cli.EXIT_ERROR)
    assert list(source.parent.iterdir()) == [source]


@POSIX
def test_never_overwrite_files_directories_or_symlinks(plan):
    source, target, run = plan
    write(source, [{'text': 'private'}])
    before = source.read_bytes()
    target.mkdir()
    link = source.parent / 'private-link'
    link.symlink_to(target)
    dangling = source.parent / 'private-dangling'
    dangling.symlink_to(source.parent / 'absent')
    for path in (source, target, link, dangling):
        assert 'exist' in run('--output-dir', str(path), expected=cli.EXIT_ERROR)
    assert target.is_dir() and not list(target.iterdir())
    assert source.read_bytes() == before and link.is_symlink() and dangling.is_symlink()


@POSIX
def test_missing_input_empty_input_and_failed_publish_leave_no_output(plan, monkeypatch):
    source, target, run = plan
    assert 'not found' in run('--output-dir', str(target), expected=cli.EXIT_ERROR)
    source.touch()
    assert 'at least one' in run('--output-dir', str(target), expected=cli.EXIT_ERROR)

    def fail(*args, **kwargs):
        raise OSError('private cause, private filename')

    write(source, [{'text': 'private'}])
    monkeypatch.setattr(os, 'replace', fail)
    run('--output-dir', str(target), expected=cli.EXIT_ERROR)
    assert list(source.parent.iterdir()) == [source]


@POSIX
def test_concurrent_directory_creation_cannot_overwrite_another_plan(plan, monkeypatch):
    source, target, run = plan
    write(source, [{'text': 'private'}])
    original = Path.mkdir

    def create_first(path, *args, **kwargs):
        if path == target:
            original(path)
            (path / 'manifest.json').write_text('another plan', encoding='utf-8')
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'mkdir', create_first)
    assert 'exist' in run('--output-dir', str(target), expected=cli.EXIT_ERROR)
    assert list(target.iterdir()) == [target / 'manifest.json']
    assert (target / 'manifest.json').read_text(encoding='utf-8') == 'another plan'


@POSIX
def test_duplicate_generated_keys_and_manifest_failure_discard_staging(plan, monkeypatch):
    source, target, run = plan
    write(source, [{'text': 'private'}] * 1001)
    key = uuid.uuid4()
    with monkeypatch.context() as patch:
        patch.setattr(uuid, 'uuid4', lambda: key)
        err = run('--output-dir', str(target), expected=cli.EXIT_ERROR)
    assert 'distinct' in err and str(key) not in err
    assert list(source.parent.iterdir()) == [source]

    def fail(*args, **kwargs):
        raise OSError('private write failure')

    monkeypatch.setattr(json, 'dump', fail)
    err = run('--output-dir', str(target), expected=cli.EXIT_ERROR)
    assert 'disk space' in err and list(source.parent.iterdir()) == [source]
