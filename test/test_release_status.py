"""Tests for .github/scripts/release_status.py (the weekly release-PR workflow)."""
import importlib.util
import io
import subprocess
import urllib.error
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parent.parent / '.github' / 'scripts' / 'release_status.py'
_spec = importlib.util.spec_from_file_location('release_status', str(_SCRIPT))
rs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rs)

CLIENT = '''class SaplingClient:
    def edits(self, text):
        return text
'''


def _git(repo, *args):
    subprocess.run(['git', *args], cwd=str(repo), check=True,
                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def _commit(repo, files, message):
    for name, content in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    _git(repo, 'add', '-A')
    _git(repo, 'commit', '-q', '-m', message)


def _version(v):
    return {'sapling/version.py': "__version__ = '{}'\n".format(v)}


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, 'init', '-q', '-b', 'master')
    _git(tmp_path, 'config', 'user.email', 'test@example.com')
    _git(tmp_path, 'config', 'user.name', 'test')
    _git(tmp_path, 'config', 'commit.gpgsign', 'false')
    files = {'sapling/client.py': CLIENT, 'README.md': 'readme\n', 'test/test_x.py': ''}
    files.update(_version('1.2.3'))
    _commit(tmp_path, files, 'initial')
    return tmp_path


def test_nothing_due_right_after_a_release(repo):
    s = rs.release_status(str(repo), pypi=False)
    assert s['version'] == '1.2.3'
    assert s['unreleased_count'] == 0
    assert s['next_version'] == '1.2.4'


def test_non_shipped_changes_do_not_make_a_release_due(repo):
    _commit(repo, {'test/test_x.py': 'x = 1\n', 'uv.lock': 'lock\n',
                   '.github/workflows/ci.yml': 'on: push\n', 'docs/index.md': 'docs\n'},
            'tests, lockfile, ci and docs')
    assert rs.release_status(str(repo), pypi=False)['unreleased_count'] == 0


def test_fix_is_a_patch_release(repo):
    _commit(repo, {'sapling/client.py': CLIENT.replace('return text', 'return text.strip()')},
            'strip text')
    _commit(repo, {'README.md': 'better readme\n'}, 'readme tweak')
    s = rs.release_status(str(repo), pypi=False)
    assert s['unreleased_count'] == 2
    assert [c['subject'] for c in s['unreleased']] == ['readme tweak', 'strip text']
    assert s['bump'] == 'patch'
    assert s['next_version'] == '1.2.4'


def test_new_public_method_is_a_minor_release(repo):
    _commit(repo, {'sapling/client.py': CLIENT + '''
    def aidetect(self, text):
        return text

    def _helper(self):
        return None
'''}, 'add aidetect')
    s = rs.release_status(str(repo), pypi=False)
    assert s['bump'] == 'minor'
    assert s['new_methods'] == ['aidetect']
    assert s['next_version'] == '1.3.0'


def test_renamed_or_private_methods_stay_patch(repo):
    _commit(repo, {'sapling/client.py': CLIENT.replace('    def edits(self, text):',
                                                       '    def _private(self):\n'
                                                       '        pass\n\n'
                                                       '    def edits(self, text, x=None):')},
            'private helper + new arg')
    s = rs.release_status(str(repo), pypi=False)
    assert s['new_methods'] == []
    assert s['bump'] == 'patch'


def test_nested_helper_is_not_a_public_method(repo):
    _commit(repo, {'sapling/client.py': CLIENT.replace(
        '        return text\n',
        '        def strip(x):\n            return x.strip()\n        return strip(text)\n')},
            'nested helper')
    s = rs.release_status(str(repo), pypi=False)
    assert s['new_methods'] == []
    assert s['bump'] == 'patch'


def test_base_is_the_version_bump_without_a_tag(repo):
    _commit(repo, {'sapling/client.py': CLIENT + '# a\n'}, 'released change')
    _commit(repo, _version('1.2.4'), 'bump version to 1.2.4')
    _commit(repo, {'sapling/client.py': CLIENT + '# b\n'}, 'new change')
    s = rs.release_status(str(repo), pypi=False)
    assert s['version'] == '1.2.4'
    assert [c['subject'] for c in s['unreleased']] == ['new change']


def test_base_is_the_tag_when_it_is_in_history(repo):
    _commit(repo, _version('1.2.4'), 'bump version to 1.2.4')
    _commit(repo, {'sapling/client.py': CLIENT + '# merged while the bump was open\n'},
            'landed before publish')
    _git(repo, 'tag', 'v1.2.4')
    _commit(repo, {'sapling/client.py': CLIENT + '# after\n'}, 'after release')
    s = rs.release_status(str(repo), pypi=False)
    assert [c['subject'] for c in s['unreleased']] == ['after release']


def test_tag_off_history_is_ignored(repo):
    _commit(repo, _version('1.2.4'), 'bump version to 1.2.4')
    _git(repo, 'switch', '-q', '-c', 'side')
    _commit(repo, {'README.md': 'side\n'}, 'side commit')
    _git(repo, 'tag', 'v1.2.4')
    _git(repo, 'switch', '-q', 'master')
    _commit(repo, {'sapling/client.py': CLIENT + '# x\n'}, 'master change')
    s = rs.release_status(str(repo), pypi=False)
    assert [c['subject'] for c in s['unreleased']] == ['master change']


def test_bump_version():
    assert rs.bump_version('4.12.0', 'patch') == '4.12.1'
    assert rs.bump_version('4.12.3', 'minor') == '4.13.0'
    with pytest.raises(ValueError):
        rs.bump_version('4.12.0rc1', 'patch')


class _Resp(io.BytesIO):
    status = 200


def test_is_published():
    assert rs.is_published('1.0.0', opener=lambda url, timeout: _Resp(b'{}')) is True

    def not_found(url, timeout):
        raise urllib.error.HTTPError(url, 404, 'Not Found', None, None)
    assert rs.is_published('1.0.0', opener=not_found) is False

    def outage(url, timeout):
        raise urllib.error.HTTPError(url, 503, 'Unavailable', None, None)
    with pytest.raises(urllib.error.HTTPError):
        rs.is_published('1.0.0', opener=outage)


def test_writes_github_outputs(repo, tmp_path_factory, monkeypatch):
    _commit(repo, {'sapling/client.py': CLIENT + '# c\n'}, 'change')
    out_dir = tmp_path_factory.mktemp('out')
    monkeypatch.chdir(str(repo))
    monkeypatch.setenv('GITHUB_OUTPUT', str(out_dir / 'out'))
    monkeypatch.setenv('RELEASE_NOTES_FILE', str(out_dir / 'notes'))
    rs.main(['--no-pypi'])
    outputs = dict(line.split('=', 1) for line in (out_dir / 'out').read_text().splitlines())
    assert outputs['unreleased_count'] == '1'
    assert outputs['next_version'] == '1.2.4'
    assert outputs['published'] == 'unknown'
    assert 'unreleased' not in outputs
    assert (out_dir / 'notes').read_text().endswith(' change\n')
