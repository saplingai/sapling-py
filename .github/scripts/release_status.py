#!/usr/bin/env python3
"""Release status of the sapling-py package, for the weekly release-PR workflow.

    python .github/scripts/release_status.py [--no-pypi]

Prints JSON and, under GitHub Actions, writes the scalar fields to $GITHUB_OUTPUT:

    version            sapling/version.py's __version__
    tag                its git tag, v<version>
    published          'true' when that version is on PyPI ('unknown' with --no-pypi)
    unreleased_count   commits touching shipped files since the version was last released
    bump               'minor' when one of them adds a public method, else 'patch'
    next_version       version with that bump applied

The commit list is written to $RELEASE_NOTES_FILE when set. "Shipped files" are the
package and its build metadata (SHIPPED_PATHS): a commit that only touches tests, docs,
CI or uv.lock does not make a release due. Standard library only; Python 3.7+.
"""
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request

PACKAGE = 'sapling-py'
VERSION_FILE = 'sapling/version.py'
SHIPPED_PATHS = ['sapling', 'pyproject.toml', 'setup.py', 'README.md', 'LICENSE']
# A new public method on a class in the package (`    def name(`, one indent level, so
# helpers nested inside a method don't count), which the repo's convention releases as
# a minor version.
PUBLIC_DEF = re.compile(r'^    def ([a-z][A-Za-z0-9_]*)\(')
VERSION_RE = re.compile(r'''^__version__\s*=\s*['"]([^'"]+)['"]''', re.M)


def git(repo, *args):
    return subprocess.run(
        ['git', *args], cwd=repo, check=True, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, universal_newlines=True,
    ).stdout.strip()


def read_version(repo):
    with open(os.path.join(repo, VERSION_FILE), encoding='utf-8') as f:
        m = VERSION_RE.search(f.read())
    if not m:
        raise RuntimeError('no __version__ in {}'.format(VERSION_FILE))
    return m.group(1)


def bump_version(version, part):
    m = re.match(r'^(\d+)\.(\d+)\.(\d+)$', version)
    if not m:
        raise ValueError('not a plain X.Y.Z version: {}'.format(version))
    major, minor, patch = (int(x) for x in m.groups())
    if part == 'minor':
        return '{}.{}.0'.format(major, minor + 1)
    if part == 'patch':
        return '{}.{}.{}'.format(major, minor, patch + 1)
    raise ValueError('unknown bump {}'.format(part))


def version_commit(repo):
    """The commit on HEAD's first-parent line that last changed __version__."""
    sha = git(repo, 'log', '-1', '--first-parent', '--diff-merges=first-parent',
              '--no-patch', '--format=%H', '-G', r'^__version__\s*=', '--', VERSION_FILE)
    if not sha:
        raise RuntimeError('no commit sets __version__ in {} (shallow clone? use '
                           'fetch-depth: 0)'.format(VERSION_FILE))
    return sha


def release_base(repo, version):
    """The current version's tag when it is in HEAD's history, else the commit that set
    the version. A tag cut from another branch would make tag..HEAD count released work
    again, so it is ignored."""
    try:
        sha = git(repo, 'rev-parse', '-q', '--verify', 'refs/tags/v{}^{{commit}}'.format(version))
        git(repo, 'merge-base', '--is-ancestor', sha, 'HEAD')
        return sha
    except subprocess.CalledProcessError:
        return version_commit(repo)


def unreleased_commits(repo, base):
    out = git(repo, 'log', '--no-merges', '--format=%h%x09%s', '{}..HEAD'.format(base),
              '--', *SHIPPED_PATHS)
    commits = []
    for line in out.splitlines():
        sha, _, subject = line.partition('\t')
        commits.append({'sha': sha, 'subject': subject})
    return commits


def added_public_methods(repo, base):
    """Public method names defined in the package at HEAD but not at base."""
    diff = git(repo, 'diff', '--unified=0', '{}..HEAD'.format(base), '--', 'sapling')
    added, removed = set(), set()
    for line in diff.splitlines():
        if line.startswith(('+++', '---')):
            continue
        if line[:1] in '+-':
            m = PUBLIC_DEF.match(line[1:])
            if m:
                (added if line[0] == '+' else removed).add(m.group(1))
    return sorted(added - removed)


def is_published(version, opener=urllib.request.urlopen):
    """True / False. Anything but a clean 200 or 404 raises, so a PyPI outage never
    looks like 'unpublished'."""
    url = 'https://pypi.org/pypi/{}/{}/json'.format(PACKAGE, version)
    try:
        with opener(url, timeout=30) as resp:
            return resp.status == 200
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return False
        raise


def release_status(repo, pypi=True):
    version = read_version(repo)
    base = release_base(repo, version)
    commits = unreleased_commits(repo, base)
    new_methods = added_public_methods(repo, base) if commits else []
    bump = 'minor' if new_methods else 'patch'
    return {
        'version': version,
        'tag': 'v{}'.format(version),
        'published': str(is_published(version)).lower() if pypi else 'unknown',
        'unreleased_count': len(commits),
        'bump': bump,
        'next_version': bump_version(version, bump),
        'new_methods': new_methods,
        'unreleased': commits,
    }


def main(argv):
    status = release_status(os.getcwd(), pypi='--no-pypi' not in argv)
    print(json.dumps(status, indent=2))
    if os.environ.get('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as f:
            for key, value in status.items():
                if not isinstance(value, list):
                    f.write('{}={}\n'.format(key, value))
    if os.environ.get('RELEASE_NOTES_FILE'):
        with open(os.environ['RELEASE_NOTES_FILE'], 'w', encoding='utf-8') as f:
            for c in status['unreleased']:
                f.write('- {} {}\n'.format(c['sha'], c['subject']))
            if status['new_methods']:
                f.write('\nNew public methods (so this is a minor release): {}\n'.format(
                    ', '.join('`{}`'.format(m) for m in status['new_methods'])))


if __name__ == '__main__':
    main(sys.argv[1:])
