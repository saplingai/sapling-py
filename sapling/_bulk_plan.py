"""Offline JSONL planning. This module never creates a client or reads API credentials."""

import json
import os
import tempfile
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path

from . import _bulk


@contextmanager
def _output_directory(path):
    if path is None:
        yield None
        return
    if os.name != 'posix':
        raise _bulk.BulkError('saving files requires POSIX permissions. Omit --output-dir '
                              'to see counts only')
    target = Path(path)
    exists = 'output path already exists. Reuse the saved plan for retries'
    if os.path.lexists(target):
        raise _bulk.BulkError(exists)

    # Keep unvalidated copies private. Reserve the destination exclusively
    # after the last write, then publish all files in one same-filesystem rename.
    with tempfile.TemporaryDirectory(dir=str(target.parent), prefix='.sapling-plan-') as tmp:
        staged = Path(tmp) / 'jobs'
        staged.mkdir(mode=0o700)
        yield staged
        try:
            target.mkdir(mode=0o700)
        except FileExistsError:
            raise _bulk.BulkError(exists) from None
        try:
            os.replace(staged, target)
        except BaseException:
            target.rmdir()
            raise


def _private_file(path):
    def opener(name, flags):
        return os.open(name, flags, 0o600)

    return open(path, 'x', encoding='utf-8', newline='\n', opener=opener)


def plan(records, output_dir=None):
    """Stream one row at a time. Keep IDs for duplicate checks and optional job metadata."""
    summary = dict(total_items=0, total_chars=0, total_jobs=0)
    jobs = []
    keys = set()
    job = None
    output = None
    with _output_directory(output_dir) as directory:
        with ExitStack() as files:
            for row in _bulk.checked_items(records, single_job=False):
                size = len(row['text'])
                if (job is None or job['total_items'] == _bulk.MAX_ITEMS
                        or job['total_chars'] + size > _bulk.MAX_TOTAL_CHARS):
                    files.close()
                    summary['total_jobs'] += 1
                    job = dict(start_index=summary['total_items'], total_items=0, total_chars=0)
                    if directory is not None:
                        key = str(uuid.uuid4())
                        if key in keys:
                            raise _bulk.BulkError('could not generate distinct submission keys')
                        keys.add(key)
                        name = f'job-{len(jobs) + 1:06d}.jsonl'
                        job.update(file=name, idempotency_key=key)
                        jobs.append(job)
                        output = files.enter_context(_private_file(directory / name))
                if output is not None:
                    output.write(json.dumps(row, ensure_ascii=False) + '\n')
                job['total_items'] += 1
                job['total_chars'] += size
                summary['total_items'] += 1
                summary['total_chars'] += size
        if directory is not None:
            with _private_file(directory / 'manifest.json') as handle:
                json.dump(dict(summary, jobs=jobs), handle, indent=2)
                handle.write('\n')
    return summary
