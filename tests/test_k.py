import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager

import pytest

from gitwebui import k as wk

PNG = bytes.fromhex('89504e470d0a1a0a') + b'\x00\x00\x00\rIHDR'  # enough for /blob plumbing


@contextmanager
def serve(repo, *args):
    proc = subprocess.Popen(
        [sys.executable, '-m', 'gitwebui.k', str(repo), *args], stdout=subprocess.PIPE, text=True,
        env={
            **os.environ, 'GITWEBUI_NO_BROWSER': '1', 'GIT_AUTHOR_NAME': 'A U Thor',
            'GIT_AUTHOR_EMAIL': 'a@x', 'GIT_COMMITTER_NAME': 'C O Mitter',
            'GIT_COMMITTER_EMAIL': 'c@x'})
    lines = queue.Queue()
    threading.Thread(target=lambda: [lines.put(line) for line in proc.stdout], daemon=True).start()
    url = lines.get(timeout=60).split()[-1]
    assert url.startswith('http://127.0.0.1:'), url
    try:
        yield proc, url
    finally:
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        proc.stdout.close()


def get(url, path):
    return urllib.request.urlopen(url + path, timeout=5).read().decode()


def post_action(url, body, token='bad'):
    if token == 'auto':
        token = re.search(r"const TOKEN = '([^']+)'", get(url, '/')).group(1)
    req = urllib.request.Request(
        url + '/action', data=json.dumps(body).encode(), method='POST',
        headers={'X-Gitwebui-Token': token, 'Content-Type': 'application/json'})
    return urllib.request.urlopen(req, timeout=5).read().decode()


def git(repo, *args, env=None):
    subprocess.run(
        ['git', '-c', 'commit.gpgsign=false', '-c', 'tag.gpgsign=false', *args], cwd=repo,
        check=True, capture_output=True, env={
            **os.environ, 'GIT_AUTHOR_NAME': 'A U Thor', 'GIT_AUTHOR_EMAIL': 'a@x',
            'GIT_COMMITTER_NAME': 'C O Mitter', 'GIT_COMMITTER_EMAIL': 'c@x',
            'GIT_AUTHOR_DATE': '2024-01-01T00:00:00+00:00',
            'GIT_COMMITTER_DATE': '2024-01-01T00:00:00+00:00', **(env or {})})


def make_repo(tmp_path):
    repo = tmp_path / 'repo'
    repo.mkdir()
    git(repo, 'init', '-q', '-b', 'main')
    (repo / 'a.txt').write_text('one\ntwo\nthree\n', newline='')
    git(repo, 'add', '.')
    git(repo, 'commit', '-q', '-m', 'root\n\nbody line')
    git(repo, 'checkout', '-q', '-b', 'side')
    (repo / 'b.txt').write_text('side\n', newline='')
    git(repo, 'add', '.')
    git(repo, 'commit', '-q', '-m', 'side commit')
    git(repo, 'checkout', '-q', 'main')
    (repo / 'a.txt').write_text('one\nTWO\nthree\n', newline='')
    git(repo, 'commit', '-q', '-am', 'main commit')
    git(repo, 'merge', '-q', '--no-ff', 'side', '-m', 'merge side')
    (repo / 'pic.png').write_bytes(PNG)
    git(repo, 'add', '.')
    git(repo, 'commit', '-q', '-m', 'add pic')
    return repo


def test_lanes_merge(tmp_path):
    repo = make_repo(tmp_path)
    commits = wk.list_commits(repo)
    assert len(commits) == 5
    merge = next(c for c in commits if c['subject'] == 'merge side')
    assert len(merge['parents']) == 2
    assert merge['parent_lanes'] == [merge['lane'], 1]  # second parent opens a new lane
    main = next(c for c in commits if c['subject'] == 'main commit')
    root = commits[-1]
    assert main['parent_lanes'] == [root['lane']]  # root already pending via 'side commit'
    assert root['parents'] == [] and root['parent_lanes'] == []


def test_commit_files_merge_and_pseudo_rename_counts(tmp_path):
    repo = tmp_path / 'repo'
    repo.mkdir()
    git(repo, 'init', '-q', '-b', 'main')
    (repo / 'f').write_text('1\n2\n3\n', newline='')
    git(repo, 'add', '.')
    git(repo, 'commit', '-q', '-m', 'base')
    git(repo, 'checkout', '-q', '-b', 'side')
    (repo / 'f').write_text('1\nSIDE\n3\n', newline='')
    git(repo, 'commit', '-q', '-am', 'side')
    git(repo, 'checkout', '-q', 'main')
    (repo / 'f').write_text('1\nMAIN\n3\n', newline='')
    git(repo, 'commit', '-q', '-am', 'main')
    git(repo, 'merge', '-q', '-X', 'ours', '--no-ff', '-m', 'merge', 'side')
    merge = wk.run_git(repo, 'rev-parse', 'HEAD').strip()
    parents = wk.run_git(repo, 'rev-list', '--parents', '-n', '1', merge).split()[1:]
    files = wk.commit_files(repo, merge, parents)
    assert files == [{
        'status': 'M', 'score': '', 'path': 'f', 'old_path': None, 'added': 1,
        'deleted': 1}]  # diff vs side parent only; empty diff vs main omitted
    git(repo, 'mv', 'f', 'g')  # staged rename: numstat key is 'f => g'
    assert wk.pseudo_files(repo, 'STAGED') == [{
        'status': 'R100', 'path': 'g', 'old_path': None, 'added': 0, 'deleted': 0}]


def test_default_head_plus_stash_all_refs(tmp_path):
    repo = make_repo(tmp_path)
    git(repo, 'checkout', '-q', '-b', 'tmp')
    (repo / 'tmp.txt').write_text('tmp\n', newline='')
    git(repo, 'add', '.')
    git(repo, 'commit', '-q', '-m', 'dangling commit')
    dangling = wk.run_git(repo, 'rev-parse', 'HEAD').strip()
    git(repo, 'checkout', '-q', 'main')
    git(repo, 'branch', '-q', '-D', 'tmp')  # now reachable only via a non-branch ref
    git(repo, 'update-ref', 'refs/backup/tmp', dangling)
    assert dangling not in {c['hash'] for c in wk.list_commits(repo)}
    assert dangling not in {c['hash']
                            for c in wk.list_commits(repo, all_refs=True)
                            }  # branches/tags/stashes only
    assert dangling not in {
        c['hash']
        for c in wk.list_commits(repo, q='dangling', scope='message')}
    # an unmerged branch commit: hidden by default, shown with all_refs
    git(repo, 'checkout', '-q', '-b', 'feature')
    (repo / 'feat.txt').write_text('feat\n', newline='')
    git(repo, 'add', '.')
    git(repo, 'commit', '-q', '-m', 'feature commit')
    feature = wk.run_git(repo, 'rev-parse', 'HEAD').strip()
    git(repo, 'checkout', '-q', 'main')
    assert feature not in {c['hash'] for c in wk.list_commits(repo)}
    assert feature in {c['hash'] for c in wk.list_commits(repo, all_refs=True)}
    # stash@{0} is shown by default
    (repo / 'a.txt').write_text('stashed\n', newline='')
    git(repo, 'stash', 'push', '-q', '-m', 'wip')
    stash = wk.run_git(repo, 'rev-parse', 'stash@{0}').strip()
    assert stash in {c['hash'] for c in wk.list_commits(repo)}
    assert stash in {c['hash'] for c in wk.list_commits(repo, all_refs=True)}


def test_lanes_shared_parent_not_stolen():
    # Two children of P listed before P: second child must not steal lane 0
    # (the first child's) for P, or P would appear under the second child's branch.
    commits = [{'hash': h, 'parents': p} for h, p in [('a', ['p']), ('b', ['p']), ('p', [])]]
    out, width = wk._lanes(commits)
    assert [c['lane'] for c in out] == [0, 1, 0]
    assert out[1]['parent_lanes'] == [0]
    assert out[2]['lanes'] == ['p', None]


def test_endpoints(tmp_path):
    repo = make_repo(tmp_path)
    with serve(repo) as (proc, url):
        commits = json.loads(get(url, '/commits'))
        assert commits[0]['subject'] == 'add pic'
        by_subj = {c['subject']: c for c in commits}
        merge = by_subj['merge side']
        detail = json.loads(get(url, f"/commit/{merge['hash']}"))
        assert detail['author']['name'] == 'A U Thor'
        assert detail['committer']['name'] == 'C O Mitter'
        assert len(detail['parents']) == 2
        assert {f['path'] for f in detail['files']} == {'b.txt', 'a.txt'}  # merge: vs each parent
        assert 'a/a.txt' in get(url, f"/diff/{merge['hash']}") and 'b/b.txt' in get(
            url, f"/diff/{merge['hash']}")
        diff = get(url, f"/diff/{by_subj['main commit']['hash']}")
        assert 'diff --git a/a.txt b/a.txt' in diff
        assert get(url, f"/diff/{by_subj['main commit']['hash']}?ignore=1") == diff
        # context 0 drops the unchanged lines from the hunk (hunk header may still name one)
        assert '\n one\n' not in get(url, f"/diff/{by_subj['main commit']['hash']}?context=0")
        # word diff emits ANSI colour for changed words (converted to HTML client-side)
        assert '\x1b[3' in get(url, f"/diff/{by_subj['main commit']['hash']}?word=1")
        assert get(
            url,
            f"/file/{by_subj['main commit']['hash']}/a.txt?side=parent") == 'one\ntwo\nthree\n'
        assert get(
            url,
            f"/file/{by_subj['main commit']['hash']}/a.txt?side=commit") == 'one\nTWO\nthree\n'
        assert get(
            url,
            f"/blob/{by_subj['add pic']['hash']}/pic.png").startswith('data:image/png;base64,')
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            get(url, '/commit/deadbeef')
        assert excinfo.value.code == 400
        excinfo.value.close()
        assert post_action(url, {'action': 'tag', 'rev': merge['hash'], 'name': 'v1'},
                           token='auto') == json.dumps({'ok': True, 'message': 'tag done'})
        assert any(r['name'] == 'v1' and r['kind'] == 'tag'
                   for c in json.loads(get(url, '/commits')) for r in c['refs'])
        assert any(r['name'] == 'main' and r.get('head') for c in json.loads(get(url, '/commits'))
                   for r in c['refs'])
        with pytest.raises(urllib.error.HTTPError) as excinfo:  # invalid rev -> 400
            post_action(url, {'action': 'tag', 'rev': 'deadbeef', 'name': 'v2'}, token='auto')
        assert excinfo.value.code == 400
        excinfo.value.close()
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            post_action(url, {'action': 'tag', 'rev': merge['hash'], 'name': 'v3'}, token='bad')
        assert excinfo.value.code == 403
        excinfo.value.close()
        # cherry-pick the main commit onto a scratch branch from root, then reset
        git(repo, 'checkout', '-q', '-b', 'scratch', commits[-1]['hash'])
        assert json.loads(
            post_action(url, {'action': 'cherry-pick', 'rev': by_subj['main commit']['hash']},
                        token='auto'))['ok'] is True
        head = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=repo, capture_output=True,
                              text=True).stdout.strip()
        assert json.loads(
            post_action(url, {'action': 'reset', 'rev': head, 'mode': 'hard'},
                        token='auto'))['ok'] is True
        assert subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=repo, capture_output=True,
                              text=True).stdout.strip() == head
        git(repo, 'checkout', '-q', 'main')
        assert json.loads(
            post_action(url, {'action': 'revert', 'rev': by_subj['main commit']['hash']},
                        token='auto'))['ok'] is True
        assert json.loads(
            post_action(
                url, {
                    'action': 'patch',
                    'rev': by_subj['root']['hash'] if 'root' in by_subj else commits[-1]['hash']},
                token='auto'))['patch'].startswith('From ')
        with pytest.raises(urllib.error.HTTPError) as excinfo:  # bad reset mode -> 400
            post_action(url, {'action': 'reset', 'rev': merge['hash'], 'mode': 'bogus'},
                        token='auto')
        assert excinfo.value.code == 400
        excinfo.value.close()
        urllib.request.urlopen(
            urllib.request.Request(
                url + '/exit', data=b'', method='POST', headers={
                    'X-Gitwebui-Token': re.search(r"const TOKEN = '([^']+)'",
                                                  get(url, '/')).group(1)}), timeout=5)


@pytest.mark.skipif(not shutil.which('node'), reason='node not available')
def test_renderdiff_line_numbers(tmp_path):
    repo = make_repo(tmp_path)
    with serve(repo) as (proc, url):
        html = get(url, '/')
        script = re.findall(r'<script>(.*?)</script>', html, re.S)[-1]
        js = tmp_path / 'renderdiff.js'
        js.write_text(
            "const _el = {innerHTML: ''}; const $ = id => _el;"
            " const esc = s => s; const ansiToHtml = s => s;\n" +
            script[script.index('function renderDiff'):script.index('const PALETTE')] +
            "renderDiff('diff --git a/a.txt b/a.txt\\nindex 0000000..1111111 100644\\n"
            "--- a/a.txt\\n+++ b/a.txt\\n@@ -1,3 +1,3 @@\\n one\\n-two\\n+TWO\\n three');" +
            "console.log($('diff').innerHTML);", newline='')
        out = subprocess.run(['node', str(js)], capture_output=True, text=True)
        assert out.returncode == 0, out.stderr
        assert 'data-old="1" data-new="1"' in out.stdout  # context line
        assert 'data-old="2"' in out.stdout and 'data-new="2"' in out.stdout  # -two / +TWO
        assert 'data-path="a.txt"' in out.stdout
        urllib.request.urlopen(
            urllib.request.Request(
                url + '/exit', data=b'', method='POST',
                headers={'X-Gitwebui-Token': re.search(r"const TOKEN = '([^']+)'",
                                                       html).group(1)}), timeout=5)


def test_stash_actions(tmp_path):
    repo = make_repo(tmp_path)
    (repo / 'a.txt').write_text('stashed\n', newline='')
    git(repo, 'stash', 'push', '-q', '-m', 'wip')
    assert (repo / 'a.txt').read_text() == 'one\nTWO\nthree\n'
    with serve(repo) as (proc, url):
        assert 'Apply this stash' in get(url, '/')
        assert json.loads(
            post_action(url, {'action': 'stash-apply', 'name': 'stash@{0}'},
                        token='auto'))['ok'] is True
        assert (repo / 'a.txt').read_text() == 'stashed\n'  # apply keeps the stash
        git(repo, 'restore', '.')
        assert json.loads(
            post_action(url, {'action': 'stash-pop', 'name': 'stash@{0}'},
                        token='auto'))['ok'] is True
        assert (repo / 'a.txt').read_text() == 'stashed\n'  # pop applied and dropped it
        assert subprocess.run(['git', 'stash', 'list'], cwd=repo, capture_output=True,
                              text=True).stdout == ''
        with pytest.raises(urllib.error.HTTPError) as excinfo:  # not a stash ref
            post_action(url, {'action': 'stash-drop', 'name': 'main'}, token='auto')
        assert excinfo.value.code == 400
        excinfo.value.close()
        urllib.request.urlopen(
            urllib.request.Request(
                url + '/exit', data=b'', method='POST', headers={
                    'X-Gitwebui-Token': re.search(r"const TOKEN = '([^']+)'",
                                                  get(url, '/')).group(1)}), timeout=5)


def test_history(tmp_path):
    repo = make_repo(tmp_path)
    git(repo, 'mv', 'a.txt', 'renamed.txt')
    git(repo, 'commit', '-q', '-m', 'rename a.txt')
    assert {c['subject']
            for c in wk.list_history(repo, 'renamed.txt')
            } >= {'root', 'main commit', 'rename a.txt'}
    assert 'side commit' not in {c['subject'] for c in wk.list_history(repo, 'renamed.txt')}
    with pytest.raises(ValueError):
        wk.list_history(repo, '../a.txt')
    with serve(repo) as (proc, url):
        assert 'Show history of this file' in get(url, '/')
        assert {c['subject']
                for c in json.loads(get(url, '/commits?path=a.txt'))
                } == {'root', 'main commit', 'rename a.txt'}
        urllib.request.urlopen(
            urllib.request.Request(
                url + '/exit', data=b'', method='POST', headers={
                    'X-Gitwebui-Token': re.search(r"const TOKEN = '([^']+)'",
                                                  get(url, '/')).group(1)}), timeout=5)


def test_blame(tmp_path):
    repo = make_repo(tmp_path)
    root = subprocess.run(['git', 'rev-parse', 'HEAD~3'], cwd=repo, capture_output=True,
                          text=True).stdout.strip()
    main = subprocess.run(['git', 'rev-parse', 'HEAD~2'], cwd=repo, capture_output=True,
                          text=True).stdout.strip()
    info = wk.blame_line(repo, main, 'a.txt', 2)  # 'TWO' line, touched by main commit
    assert info['hash'] == main and info['author'] == 'A U Thor' and info[
        'summary'] == 'main commit'
    assert info[
        'final_line'] == 2 and info['filename'] == 'a.txt'  # line as it sits in the blamed commit
    assert wk.blame_line(repo, main, 'a.txt', 1)['hash'] == root  # untouched line blames root
    with pytest.raises(RuntimeError):
        wk.blame_line(repo, main, 'a.txt', 999)
    with pytest.raises(ValueError):
        wk.blame_line(repo, main, '../a.txt', 1)
    with serve(repo) as (proc, url):
        page = get(url, '/')
        assert 'Show source' in page and '/blame/' in page and 'getLineChanges' in page
        assert 'blame-line' not in page and 'blame-parent' not in page
        assert 'blame-removed' not in page
        assert 'data-old' in page and 'data-new' in page  # unified diff carries line numbers
        assert "'old' in span.dataset" in page  # dataset keys drop the data- prefix
        assert "contextMenuGroupId: 'navigation'" in page and '_sourceBound' not in page
        assert "scrollIntoView({block: 'center'})" in page  # scrolls to the blamed line
        assert 'revealLineInCenter' not in page  # no Monaco open on 'Show source'
        assert json.loads(get(url, f'/blame/{main}/a.txt?line=2'))['hash'] == main
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            get(url, f'/blame/{main}/a.txt?line=0')
        assert excinfo.value.code == 400
        excinfo.value.close()
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            get(url, '/blame/deadbeef/a.txt?line=1')
        assert excinfo.value.code == 400
        excinfo.value.close()
        urllib.request.urlopen(
            urllib.request.Request(
                url + '/exit', data=b'', method='POST', headers={
                    'X-Gitwebui-Token': re.search(r"const TOKEN = '([^']+)'",
                                                  get(url, '/')).group(1)}), timeout=5)


def test_search(tmp_path):
    repo = make_repo(tmp_path)
    assert [c['subject']
            for c in wk.list_commits(repo, q='main', scope='message')] == ['main commit']
    assert [c['subject']
            for c in wk.list_commits(repo, q='^side', scope='message')] == ['side commit']
    assert len(wk.list_commits(repo, q='A U Thor', scope='author')) == 5  # all authors
    assert wk.list_commits(repo, q='nobody', scope='author') == []
    assert {c['subject']
            for c in wk.list_commits(repo, q='b\\.txt', scope='path')
            } == {'side commit', 'merge side'}  # -m: merge diffs vs each parent
    assert [c['subject']
            for c in wk.list_commits(repo, q='TWO', scope='diff', ci=False)] == ['main commit']
    assert [c['subject'] for c in wk.list_commits(repo, q='two', scope='diff', ci=False)
            ] == ['main commit', 'root']  # removed line counts
    assert [c['subject'] for c in wk.list_commits(repo, q='one', scope='diff', ci=False)
            ] == ['root']  # context-only in main commit
    assert {c['subject']
            for c in wk.list_commits(repo, q='main|side', scope='message')
            } == {'merge side', 'main commit', 'side commit'}  # Python re, not git BRE
    assert {c['subject']
            for c in wk.list_commits(repo, q='(side|merge)', scope='message')
            } == {'merge side', 'side commit'}
    assert len(wk.list_commits(repo, q='Thor|Mitter', scope='author')) == 5
    assert len(wk.list_commits(repo, q='C O Mitter', scope='committer')) == 5
    assert len(wk.list_commits(repo, q='MAIN', scope='message', ci=True)) == 1
    assert wk.list_commits(repo, q='MAIN', scope='message', ci=False) == []
    assert [c['subject'] for c in wk.list_commits(repo, q='pic', scope='all')] == ['add pic']
    pic = next(c for c in wk.list_commits(repo) if c['subject'] == 'add pic')
    assert [c['subject']
            for c in wk.list_commits(repo, q=pic['hash'][:7], scope='hash')] == ['add pic']
    assert wk.list_commits(repo, q='^main$', scope='hash') == []
    assert [c['subject']
            for c in wk.list_commits(repo, q='^side$', scope='refname')] == ['side commit']
    assert [c['subject']
            for c in wk.list_commits(repo, q='^main$', scope='refname')] == ['add pic']
    assert len(wk.list_commits(repo, limit=2, q='Thor', scope='author')) == 2  # early stop
    assert len(wk.list_commits(repo, limit=1, q='a', scope='all')) == 1
    with pytest.raises(ValueError):
        wk.list_commits(repo, q='(')
    with pytest.raises(ValueError):
        wk.list_commits(repo, q='x', scope='bogus')
    with serve(repo) as (proc, url):
        page = get(url, '/')
        assert 'id=search-q' in page and 'id=search-up' not in page
        assert 'id=search-down' not in page  # next/prev land in step 3
        assert 'ArrowDown' in page and 'moveSelection' in page  # ↑/↓ commit navigation
        assert 'id=search-btn' in page and 'searchTimer' not in page  # no per-keystroke debounce
        assert [c['subject']
                for c in json.loads(get(url, '/commits?q=merge&scope=message'))] == ['merge side']
        assert [c['subject'] for c in json.loads(get(url, '/commits?q=main&scope=message&ci=0'))
                ] == ['main commit']
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            get(url, '/commits?q=%28')
        assert excinfo.value.code == 400
        excinfo.value.close()
        with pytest.raises(urllib.error.HTTPError) as excinfo:  # Python-valid, git -G rejects
            get(url, '/commits?q=%28%3Fi%29hello&scope=diff')
        assert excinfo.value.code == 400
        excinfo.value.close()
        urllib.request.urlopen(
            urllib.request.Request(
                url + '/exit', data=b'', method='POST', headers={
                    'X-Gitwebui-Token': re.search(r"const TOKEN = '([^']+)'",
                                                  get(url, '/')).group(1)}), timeout=5)


def test_save_file_unstaged(tmp_path):
    repo = make_repo(tmp_path)
    (repo / 'a.txt').write_text('edited\n', newline='')  # unstaged change
    with serve(repo) as (proc, url):
        token = re.search(r"const TOKEN = '([^']+)'", get(url, '/')).group(1)
        req = urllib.request.Request(
            url + '/save-file',
            data=json.dumps({'rev': 'UNSTAGED', 'path': 'a.txt', 'content': 'saved\n'}).encode(),
            method='POST', headers={'X-Gitwebui-Token': token, 'Content-Type': 'application/json'})
        assert json.loads(urllib.request.urlopen(req, timeout=5).read()) == {'ok': True}
        assert (repo / 'a.txt').read_text() == 'saved\n'
        bad = urllib.request.Request(
            url + '/save-file',
            data=json.dumps({'rev': 'STAGED', 'path': 'a.txt', 'content': 'no\n'}).encode(),
            method='POST', headers={'X-Gitwebui-Token': token, 'Content-Type': 'application/json'})
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(bad, timeout=5)
        assert excinfo.value.code == 400
        excinfo.value.close()
        assert (repo / 'a.txt').read_text() == 'saved\n'
        urllib.request.urlopen(
            urllib.request.Request(url + '/exit', data=b'', method='POST',
                                   headers={'X-Gitwebui-Token': token}), timeout=5)


def test_file_blob_traversal(tmp_path):
    repo = make_repo(tmp_path)
    assert wk.file_blob(repo, 'UNSTAGED', '../a.txt', side='commit') is None
    assert wk.file_blob(repo, 'UNSTAGED', '../../etc/passwd', side='commit') is None
    assert wk.file_blob(repo, 'UNSTAGED', '/etc/passwd', side='commit') is None
    assert wk.file_blob(repo, commits_hash(repo), '../a.txt', side='commit') is None
    assert wk.file_blob(repo, 'UNSTAGED', 'a.txt', side='commit') == (repo / 'a.txt').read_bytes()


def commits_hash(repo):
    return subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=repo, capture_output=True,
                          text=True).stdout.strip()


def test_worktree_elsewhere(tmp_path):
    # .git dir with core.worktree elsewhere (e.g. ~/gits/dotfiles): UNSTAGED reads/saves
    # must hit the worktree, not <git-dir>/<path>.
    env = {
        **os.environ, 'GIT_AUTHOR_NAME': 'A U Thor', 'GIT_AUTHOR_EMAIL': 'a@x',
        'GIT_COMMITTER_NAME': 'C O Mitter', 'GIT_COMMITTER_EMAIL': 'c@x'}
    gitdir, worktree = tmp_path / 'dotfiles.git', tmp_path / 'home'
    gitdir.mkdir()
    worktree.mkdir()
    git(gitdir, 'init', '-q', '-b', 'main')
    gitdir = gitdir / '.git'  # pass the .git dir, as with ~/gits/dotfiles
    git(gitdir, 'config', 'core.worktree', str(worktree))
    (worktree / 'a.txt').write_text('one\n', newline='')
    for cmd in (['add', '.'], ['commit', '-q', '-m', 'root']):
        subprocess.run([
            'git', '-c', 'commit.gpgsign=false', f'--git-dir={gitdir}', f'--work-tree={worktree}',
            *cmd], cwd=worktree, check=True, capture_output=True, env=env)
    (worktree / 'a.txt').write_text('edited\n', newline='')
    with serve(gitdir) as (proc, url):
        assert get(url, '/file/UNSTAGED/a.txt?side=commit') == 'edited\n'
        token = re.search(r"const TOKEN = '([^']+)'", get(url, '/')).group(1)
        req = urllib.request.Request(
            url + '/save-file',
            data=json.dumps({'rev': 'UNSTAGED', 'path': 'a.txt', 'content': 'saved\n'}).encode(),
            method='POST', headers={'X-Gitwebui-Token': token, 'Content-Type': 'application/json'})
        assert json.loads(urllib.request.urlopen(req, timeout=5).read()) == {'ok': True}
        assert (worktree / 'a.txt').read_text() == 'saved\n'
        assert not (gitdir / 'a.txt').exists()
        urllib.request.urlopen(
            urllib.request.Request(
                url + '/exit', data=b'', method='POST', headers={
                    'X-Gitwebui-Token': re.search(r"const TOKEN = '([^']+)'",
                                                  get(url, '/')).group(1)}), timeout=5)


def test_branches_and_tags(tmp_path):
    env = {
        **os.environ, 'GIT_AUTHOR_NAME': 'A U Thor', 'GIT_AUTHOR_EMAIL': 'a@x',
        'GIT_COMMITTER_NAME': 'C O Mitter', 'GIT_COMMITTER_EMAIL': 'c@x'}
    repo = tmp_path / 'repo'
    repo.mkdir()
    git(repo, 'init', '-q', '-b', 'main')
    (repo / 'a.txt').write_text('one\n', newline='')
    for cmd in (['add', '.'], ['commit', '-q', '-m', 'root']):
        subprocess.run(['git', '-c', 'commit.gpgsign=false', *cmd], cwd=repo, check=True,
                       capture_output=True, env=env)
    subprocess.run(['git', 'branch', 'side'], cwd=repo, check=True, capture_output=True)  # at root
    subprocess.run(['git', '-c', 'tag.gpgsign=false', 'tag', 'root-tag'], cwd=repo, check=True,
                   capture_output=True)
    (repo / 'a.txt').write_text('two\n', newline='')
    subprocess.run(['git', '-c', 'commit.gpgsign=false', 'commit', '-q', '-am', 'second'],
                   cwd=repo, check=True, capture_output=True, env=env)
    subprocess.run(
        ['git', '-c', 'tag.gpgsign=false', 'tag', '-a', '-m', 'release notes\nsecond line', 'v1'],
        cwd=repo, check=True, capture_output=True, env=env)
    subprocess.run(['git', '-c', 'tag.gpgsign=false', 'tag', 'lw'], cwd=repo, check=True,
                   capture_output=True)
    tip = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=repo, capture_output=True, text=True,
                         check=True).stdout.strip()
    root = subprocess.run(['git', 'rev-parse', 'HEAD~1'], cwd=repo, capture_output=True, text=True,
                          check=True).stdout.strip()
    assert {b['name'] for b in wk.list_branches(repo, root)} == {'main', 'side'}
    assert {b['name']: b['tip']
            for b in wk.list_branches(repo, tip)} == {'main': tip}  # side diverged
    assert wk.tag_neighbors(repo, root) == {
        'follows': {'name': 'root-tag', 'tip': root}, 'precedes': {'name': 'v1', 'tip': tip}}
    assert wk.tag_neighbors(repo, tip)['precedes'] is None
    v1 = wk.tag_detail(repo, 'v1')
    assert (v1['lightweight'] is False and v1['message'] == 'release notes\nsecond line'
            and v1['key'] is None and v1['tagger'].startswith('C O Mitter <c@x>'))
    assert wk.tag_detail(repo, 'lw') == {
        'name': 'lw', 'lightweight': True, 'message': '', 'tagger': None, 'key': None}
    with pytest.raises((RuntimeError, ValueError)):
        wk.tag_detail(repo, 'nope')


def test_detached_head_label(tmp_path):
    repo = make_repo(tmp_path)
    git(repo, 'checkout', '-q', '--detach', 'HEAD~1')  # commit no branch points at
    labels = wk._ref_labels(repo)
    head = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=repo, capture_output=True,
                          text=True).stdout.strip()
    assert any(r.get('head') for r in labels[head])  # badge survives detachment
    assert not any(r.get('head') and r['kind'] == 'branch' for r in labels[head])


def test_pseudo_order_and_parent(tmp_path):
    repo = make_repo(tmp_path)
    (repo / 'b.txt').write_text('staged\n', newline='')
    git(repo, 'add', 'b.txt')
    (repo / 'a.txt').write_text('unstaged\n', newline='')
    commits = wk.list_commits(repo)
    assert [c['hash'] for c in commits[:2]] == ['UNSTAGED', 'STAGED']
    assert commits[0]['parents'] == ['STAGED'] and commits[0]['lane'] == commits[1]['lane']
    assert commits[1]['parents'] == [commits[2]['hash']]  # STAGED sits on HEAD
    (repo / 'a.txt').write_text('only unstaged\n', newline='')  # drop the staged change
    git(repo, 'restore', '--staged', 'b.txt')
    commits = wk.list_commits(repo)
    assert commits[0]['hash'] == 'UNSTAGED' and commits[0]['parents'] == [commits[1]['hash']]


def test_monaco_options(tmp_path):
    repo = make_repo(tmp_path)
    with serve(repo) as (proc, url):
        page = get(url, '/')
        for opt in ('opt-context', 'opt-ignore', 'opt-word', 'opt-inter', 'opt-minimap',
                    'opt-sticky'):
            assert f'id={opt}' in page
        for opt in ('opt-hide', 'opt-wrap', 'opt-fold', 'opt-brackets', 'opt-lines', 'opt-resize'):
            assert f'id={opt}' not in page  # hardcoded on, not in UI/settings
        assert "wordWrap: 'on'" in page and "folding: true" in page and "lineNumbers: 'on'" in page
        assert "scrollbar: {vertical: opts.minimap ? 'hidden' : 'auto'}" in page
        assert 'id=save-settings' in page  # one-off save, per-app key
        assert 'persist' not in page
        assert 'id=opt-view' not in page  # inline-only
        assert 'readOnly: true' in page and 'hideUnchangedRegions' in page
        assert 'syncSubEditors' in page  # minimap/folding must reach sub-editors
        assert "base ? await getJSON('/branches/' + base) : []" in page  # root has no parent
        assert "const hdr = l =>" in page  # drops only a//b//dev/null headers, not -- / ++ lines
        assert "fetch('/settings')" in page  # settings persisted server-side, not localStorage
        assert 'localStorage' not in page
        assert "id=opt-all" in page and "bind('opt-all', 'all')" in page  # persisted via opts
        assert 'id=hdiv' in page and 'id=vdiv' in page  # resizable commits/files panes
        assert 'commitsPct: 45' in page and 'filesPct: 33' in page  # sizes in opts
        assert 'applyPanes()' in page and 'dragPane(' in page
        assert 'touch-action:none' in page  # else touch drags scroll instead of resizing
        assert "dragPane($('vdiv'), document.querySelector('.bottom'), 'filesPct', 15, 70, true)" in page  # noqa: E501
        assert "dragPane($('hdiv'), document.querySelector('main'), 'commitsPct', 15, 80, false)" in page  # noqa: E501
        token = re.search(r"const TOKEN = '([^']+)'", page).group(1)
        before = json.loads(get(url, '/settings'))

        def post_settings(data):
            req = urllib.request.Request(url + '/settings', data=json.dumps(data).encode(),
                                         method='POST', headers={'X-Gitwebui-Token': token})
            return urllib.request.urlopen(req, timeout=5)

        post_settings({'all': True})
        assert json.loads(get(url, '/settings'))['all'] is True
        post_settings(before)  # restore the real user settings
        urllib.request.urlopen(
            urllib.request.Request(
                url + '/exit', data=b'', method='POST', headers={
                    'X-Gitwebui-Token': re.search(r"const TOKEN = '([^']+)'",
                                                  get(url, '/')).group(1)}), timeout=5)


@pytest.mark.skipif(not shutil.which('node'), reason='node not available')
def test_inline_js_parses(tmp_path):
    repo = make_repo(tmp_path)
    with serve(repo) as (proc, url):
        html = get(url, '/')
        script = re.findall(r'<script>(.*?)</script>', html, re.S)[-1]
        js = tmp_path / 'page.js'
        js.write_text(script, newline='')
        assert subprocess.run(['node', '--check', str(js)], capture_output=True).returncode == 0
        urllib.request.urlopen(
            urllib.request.Request(
                url + '/exit', data=b'', method='POST', headers={
                    'X-Gitwebui-Token': re.search(r"const TOKEN = '([^']+)'",
                                                  get(url, '/')).group(1)}), timeout=5)


def test_cli_revs_and_select(tmp_path):
    repo = make_repo(tmp_path)
    assert {c['subject']
            for c in wk.list_commits(repo, revs=['HEAD~2..HEAD'])
            } == {'add pic', 'merge side', 'side commit'}
    assert wk._valid_revs(repo, ['HEAD~1..HEAD', '^main']) is True
    assert wk._valid_revs(repo, ['deadbeef']) is False
    assert wk._valid_revs(repo, ['HEAD..deadbeef']) is False
    tip = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=repo, capture_output=True,
                         text=True).stdout.strip()
    with serve(repo, '--select-commit', tip) as (proc, url):
        page = get(url, '/')
        expected = (f'let commits = [], byHash = {{}}, children = {{}}, '
                    f'branches = [], selected = "{tip}"')
        assert expected in page
        assert [c['hash'] for c in json.loads(get(url, '/commits'))][:1] == [tip]
        urllib.request.urlopen(
            urllib.request.Request(
                url + '/exit', data=b'', method='POST', headers={
                    'X-Gitwebui-Token': re.search(r"const TOKEN = '([^']+)'",
                                                  get(url, '/')).group(1)}), timeout=5)
    assert subprocess.run(
        [sys.executable, '-m', 'gitwebui.k',
         str(repo), '--select-commit', 'deadbeef'], capture_output=True).returncode == 2


def test_usage(tmp_path):
    assert subprocess.run(
        [sys.executable, '-m', 'gitwebui.k', str(tmp_path)], capture_output=True).returncode == 2
