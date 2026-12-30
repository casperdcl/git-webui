"""Browser-based web UI port of gitk.

Usage:
  git-webui-k [REPO] [--all]   # REPO defaults to '.'; HEAD + stash@{0} unless --all
"""
import argparse
import base64
import json
import re
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from .util import (BaseHandler, bind_server, ensure_monaco, guess_lang, load_settings, monaco_urls,
                   open_browser, read_json_body, run_git, save_settings, serve_vs,
                   start_idle_watch, verify_rev, write_atomic)

IMAGE_TYPES = {
    '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.gif': 'image/gif',
    '.webp': 'image/webp', '.svg': 'image/svg+xml'}

NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._/-]*$')


def _lanes(commits):
    """Assign a graph lane per commit; returns (lane, lanes_before, parent_lanes) lists."""
    lanes = []  # lanes[i] = hash the lane is waiting for, or None
    out = []
    for c in commits:
        before = lanes[:]
        if c['hash'] in lanes:
            lane = lanes.index(c['hash'])
        else:
            lane = next((i for i, h in enumerate(lanes) if h is None), len(lanes))
            if lane == len(lanes):
                lanes.append(None)
        lanes[lane] = None  # free this lane, then reallocate parents into free slots
        parents = c['parents']
        if parents:
            if parents[0] not in lanes:  # already pending in another lane: keep that lane
                lanes[lane] = parents[0]  # first parent continues straight
            for p in parents[1:]:
                if p not in lanes:
                    k = next((i for i, h in enumerate(lanes) if h is None), len(lanes))
                    if k == len(lanes):
                        lanes.append(p)
                    else:
                        lanes[k] = p
        out.append({
            'lane': lane, 'lanes': before,
            'parent_lanes': [lanes.index(p) if p in lanes else None for p in parents]})
    return out, max((len(x['lanes']) for x in out), default=0)


def _ref_labels(repo):
    """{commit_hash: [{name, kind}]} from for-each-ref; kind in branch/remote/tag."""
    labels = {}
    try:
        head = run_git(repo, 'rev-parse', 'HEAD').strip()
    except RuntimeError:
        head = None
    for line in run_git(repo, 'for-each-ref',
                        '--format=%(refname)%00%(objectname)%00%(*objectname)').splitlines():
        ref, obj, peeled = line.split('\x00')
        prefix = next(
            (p for p in ('refs/heads/', 'refs/remotes/', 'refs/tags/') if ref.startswith(p)), '')
        if not prefix:
            continue
        kind = {'refs/heads/': 'branch', 'refs/remotes/': 'remote', 'refs/tags/': 'tag'}[prefix]
        name = ref.split('/', 2)[-1] if kind == 'branch' else ref[len(prefix):]
        for target in {obj, peeled} - {''}:
            labels.setdefault(target, []).append({'name': name, 'kind': kind})
    if head:
        if labels.get(head):
            labels[head][0][
                'head'] = True  # first ref (heads sort first); detached HEAD still badges its ref
        else:  # detached HEAD at an unreferenced commit: synthetic HEAD-only label
            labels[head] = [{'name': 'HEAD', 'kind': 'head', 'head': True}]
    return labels


PSEUDO = {  # gitk-style uncommitted-changes rows; value: (subject, git diff args)
    'UNSTAGED': ('Local uncommitted changes, not checked in to index', ['diff']),
    'STAGED': ('Local uncommitted changes, checked in to index but not committed',
               ['diff', '--cached'])}


def _pseudo(repo, kind):
    try:
        head = run_git(repo, 'rev-parse', 'HEAD').strip()
        if not run_git(repo, *PSEUDO[kind][1], '--name-only').strip():
            return None
    except RuntimeError:
        return None
    return {
        'hash': kind, 'parents': [head], 'author': '', 'date': '', 'subject': PSEUDO[kind][0],
        'refs': []}


def _parse_numstat(text):
    """[(key, added, deleted)] from --numstat output; key is path, or 'old => new' for renames."""
    return [(fields[2], 0 if fields[0] == '-' else int(fields[0]),
             0 if fields[1] == '-' else int(fields[1])) for line in text.splitlines()
            if len(fields := line.split('\t')) == 3]


def _numstat_entries(repo, *args):
    return _parse_numstat(run_git(repo, *args, '--numstat'))


def _take_counts(entries, *keys):
    """Pop first entry matching a key; 'old => new' entries also match the new name."""
    for key in keys:
        for i, (entry_key, added, deleted) in enumerate(entries):
            if entry_key == key or entry_key.rsplit(' => ', 1)[-1] == key:
                entries.pop(i)
                return added, deleted
    return 0, 0


def pseudo_files(repo, kind):
    args = PSEUDO[kind][1]
    entries = _numstat_entries(repo, *args)
    return [{
        'status': line.split('\t')[0], 'path': line.split('\t')[-1], 'old_path': None,
        **dict(zip(('added', 'deleted'), _take_counts(entries,
                                                      line.split('\t')[-1])))}
            for line in run_git(repo, *args, '--name-status').splitlines() if line]


SEARCH_SCOPES = {'all', 'message', 'author', 'committer', 'hash', 'refname', 'path', 'diff'}


def _finalize(repo, commits, labels=None):
    labels = _ref_labels(repo) if labels is None else labels
    try:
        for line in run_git(repo, 'stash', 'list', '--format=%H%x1f%gd').splitlines():
            h, gd = line.split('\x1f')
            labels.setdefault(h, []).append({'name': gd, 'kind': 'stash'})
    except RuntimeError:
        pass
    for c in commits:
        c['refs'] = labels.get(c['hash'], [])
    if {'UNSTAGED', 'STAGED'} <= {c['hash'] for c in commits}:
        next(c for c in commits if c['hash'] == 'UNSTAGED')['parents'] = ['STAGED']
    graph, width = _lanes(commits)
    return [{'width': width, **c, **g} for c, g in zip(commits, graph)]


def _valid_revs(repo, revs):
    """True if every rev-list token (range endpoints included) names a commit."""
    for token in revs:
        for part in re.split(r'\.{2,3}', token):
            if part and not verify_rev(repo, part.lstrip('^')):
                return False
    return True


def _parse_commits(raw):
    commits = []
    for line in raw.splitlines():
        parts = line.split('\x1f')
        if len(parts) == 5:
            commits.append({
                'hash': parts[0], 'parents': parts[1].split() if parts[1] else [],
                'author': parts[2], 'date': parts[3], 'subject': parts[4]})
    return commits


def _default_revs(repo, all_refs):
    """Revs for a default (no-rev) listing: HEAD + stash@{0}, or all branches/tags/stashes."""
    if all_refs:
        refs = [
            line for line in run_git(repo, 'for-each-ref', '--format=%(refname)', 'refs/heads',
                                     'refs/remotes', 'refs/tags', 'refs/stash').splitlines()
            if line]
        if refs:
            return refs
    revs = ['HEAD']
    if verify_rev(repo, 'stash@{0}'):
        revs.append('stash@{0}')
    return revs


def _list_commits(repo, limit=None, git_args=(), pseudo=True, revs=(), all_refs=False):
    raw = run_git(repo, 'log', *(revs or _default_revs(repo, all_refs)), '--topo-order',
                  *(['-n', str(limit)] if limit else []), '--date=iso-strict',
                  '--pretty=format:%H%x1f%P%x1f%an%x1f%ad%x1f%s', *git_args)
    return _finalize(repo,
                     ([p for kind in PSEUDO if (p := _pseudo(repo, kind))] if pseudo else []) +
                     _parse_commits(raw))


def list_history(repo, path):
    """Commits touching `path`, following renames (--follow)."""
    if Path(path).is_absolute() or '..' in Path(path).parts:
        raise ValueError(f'invalid path: {path!r}')
    return _finalize(
        repo,
        _parse_commits(
            run_git(repo, 'log', '--topo-order', '--follow', '--date=iso-strict',
                    '--pretty=format:%H%x1f%P%x1f%an%x1f%ad%x1f%s', '--', path)))


def _git_lines(repo, *args):
    """Yield stdout lines from git, killing the process early when the consumer stops."""
    proc = subprocess.Popen(['git', *args], cwd=repo, stdout=subprocess.PIPE,
                            text=True)  # nosec B603, B607
    try:
        yield from proc.stdout
    finally:
        proc.kill()
        proc.wait()
        proc.stdout.close()


def list_commits(repo, limit=None, q='', scope='all', ci=True, revs=(), all_refs=False):
    """Commits matching regex q in scope; q='' lists revs (default HEAD + stash@{0})."""
    default_revs = _default_revs(repo, all_refs) if not revs else list(revs)
    if not q:
        return _list_commits(repo, limit, revs=revs, all_refs=all_refs)
    if scope not in SEARCH_SCOPES:
        raise ValueError(f'unknown search scope: {scope!r}')
    try:
        rx = re.compile(q, re.IGNORECASE if ci else 0)
    except re.error as e:
        raise ValueError(f'invalid regex: {q!r}') from e
    # -G is ERE (like Python); rest are BRE so need filtering
    if scope == 'diff':
        return _list_commits(repo, limit, ['-G' + q, '-U0'] + (['-i'] if ci else []), pseudo=False,
                             revs=revs or default_revs)  # git filters before -n; no pseudo rows
    if scope in ('hash', 'refname'):  # no git regex on hash/refnames: filter in Python
        labels = _ref_labels(repo)
        commits = []
        for raw in _git_lines(repo, 'log', *(revs or default_revs), '--topo-order',
                              '--date=iso-strict', '--pretty=format:%H%x1f%P%x1f%an%x1f%ad%x1f%s'):
            parts = raw.rstrip('\n').split('\x1f')
            if len(parts) == 5 and (rx.search(parts[0]) if scope == 'hash' else any(
                    rx.search(r['name']) for r in labels.get(parts[0], []))):
                commits.append({
                    'hash': parts[0], 'parents': parts[1].split() if parts[1] else [],
                    'author': parts[2], 'date': parts[3], 'subject': parts[4]})
                if limit and len(commits) >= limit:
                    break
        return _finalize(repo, commits, labels)
    if scope == 'path':  # no git regex on filenames; fetch --name-only once
        commits, paths = [], []
        for raw in _git_lines(repo, 'log', *(revs or default_revs), '--topo-order', '-m',
                              '--date=iso-strict', '--pretty=format:%H%x1f%P%x1f%an%x1f%ad%x1f%s',
                              '--name-only'):
            line = raw.rstrip('\n')
            if '\x1f' in line:
                if limit and sum(1 for ps in paths if any(rx.search(p) for p in ps)) >= limit:
                    break
                parts = line.split('\x1f')
                if len(parts) == 5:
                    commits.append({
                        'hash': parts[0], 'parents': parts[1].split() if parts[1] else [],
                        'author': parts[2], 'date': parts[3], 'subject': parts[4]})
                    paths.append([])
            elif line and paths:
                paths[-1].append(line)
        return _finalize(repo,
                         [c for c, ps in zip(commits, paths) if any(rx.search(p) for p in ps)])
    # re (not BRE) on one body fetch, streamed so a limit stops the scan early
    labels = _ref_labels(repo)
    commits = []

    def consider(rec):
        parts = rec.strip('\n').split('\x1f')
        if len(parts) != 8:
            return
        if scope == 'message':
            ok = bool(rx.search(parts[7]))
        elif scope == 'author':
            ok = any(rx.search(f) for f in (parts[2], parts[3], f'{parts[2]} <{parts[3]}>'))
        elif scope == 'committer':
            ok = any(rx.search(f) for f in (parts[5], parts[6], f'{parts[5]} <{parts[6]}>'))
        else:  # 'all': OR over message body, author/committer name+email, hash, ref names
            ok = any(
                rx.search(f) for f in [
                    parts[0], parts[2], parts[3], parts[5], parts[6], parts[7], *(
                        r['name'] for r in labels.get(parts[0], []))])
        if ok:
            commits.append({
                'hash': parts[0], 'parents': parts[1].split() if parts[1] else [],
                'author': parts[2], 'date': parts[4],
                'subject': parts[7].splitlines()[0] if parts[7] else ''})

    buffer = ''
    for line in _git_lines(
            repo, 'log', *(revs or default_revs), '--topo-order', '--date=iso-strict',
            '--pretty=format:%H%x1f%P%x1f%an%x1f%ae%x1f%ad%x1f%cn%x1f%ce%x1f%B%x1e'):
        buffer += line
        while '\x1e' in buffer:
            rec, buffer = buffer.split('\x1e', 1)
            consider(rec)
            if limit and len(commits) >= limit:
                break
        if limit and len(commits) >= limit:
            break
    if buffer.strip() and not (limit and len(commits) >= limit):
        consider(buffer)
    return _finalize(repo, commits, labels)


def list_branches(repo, rev):
    """Branches containing rev as [{name, kind, tip}] for the chead branch list."""
    out = []
    for kind, pat in (('branch', 'refs/heads'), ('remote', 'refs/remotes')):
        for line in run_git(repo, 'for-each-ref', f'--contains={rev}',
                            '--format=%(refname)%00%(objectname)', pat).splitlines():
            ref, tip = line.split('\x00')
            out.append({
                'name': ref.split('/', 2)[-1] if kind == 'branch' else ref[len(pat) + 1:],
                'kind': kind, 'tip': tip})
    return out


def tag_detail(repo, name):
    """Annotated tag: message, tagger, signing key id (None for lightweight/unsigned)."""
    if not NAME_RE.match(name) or '..' in name.split('/'):
        raise ValueError(f'invalid tag: {name!r}')
    ref = f'refs/tags/{name}'
    if run_git(repo, 'cat-file', '-t', ref).strip() == 'commit':
        return {'name': name, 'lightweight': True, 'message': '', 'tagger': None, 'key': None}
    raw = run_git(repo, 'cat-file', '-p', ref)
    head, _, body = raw.partition('\n\n')
    tagger = next((line[7:] for line in head.splitlines() if line.startswith('tagger ')), None)
    message = body.split('-----BEGIN PGP SIGNATURE-----')[0].rstrip('\n')
    res = subprocess.run(['git', 'verify-tag', '-v', ref], cwd=repo, capture_output=True,
                         text=True)  # nosec B603, B607
    key = re.search(r'using \w+ key(?: ID)? ([0-9A-Fa-f]+)', res.stdout + res.stderr)
    return {
        'name': name, 'lightweight': False, 'message': message, 'tagger': tagger,
        'key': key.group(1) if key else None}


def tag_neighbors(repo, rev):
    """{'follows': nearest ancestor tag, 'precedes': nearest tag after rev} (3 git calls)."""
    by_target = {}  # commit hash -> {'name', 'tip'}; annotated tags win over lightweight
    for line in run_git(repo, 'for-each-ref',
                        '--format=%(refname)%00%(objectname)%00%(*objectname)',
                        'refs/tags').splitlines():
        ref, obj, peeled = line.split('\x00')
        target = peeled or obj
        if target not in by_target or peeled:
            by_target[target] = {'name': ref[len('refs/tags/'):], 'tip': target}

    def first(
            *args
    ):  # stream rev-list and stop at the first tagged commit (nearest in traversal order)
        with subprocess.Popen(['git', *args], cwd=repo, stdout=subprocess.PIPE,
                              text=True) as proc:  # nosec B603, B607
            for line in proc.stdout:
                if (hit := by_target.get(line.strip())) is not None:
                    proc.kill()
                    return hit
        return None

    return {
        'follows': first('rev-list', rev),  # rev first, then parents
        'precedes': first('rev-list', '--topo-order', '--reverse', '--all', f'^{rev}')}


def commit_detail(repo, rev, with_tags=True):
    raw = run_git(repo, 'show', '-s', '--date=iso-strict',
                  '--pretty=format:%H%x1f%P%x1f%an%x1f%ae%x1f%ad%x1f%cn%x1f%ce%x1f%cd%x1f%B', rev)
    parts = raw.split('\x1f', 8)
    if len(parts) != 9:
        raise RuntimeError(f'cannot parse commit {rev}')
    return {
        'hash': parts[0], 'parents': parts[1].split() if parts[1] else [],
        'author': {'name': parts[2], 'email': parts[3], 'date': parts[4]},
        'committer': {'name': parts[5], 'email': parts[6], 'date': parts[7]}, 'message': parts[8],
        **({'tags': tag_neighbors(repo, parts[0])} if with_tags else {})}


def _diff_base(repo, rev, parents):
    """(base, is_root): diff rev against its first parent, or against the empty tree."""
    if parents:
        return parents[0], False
    return None, True


def _diff_opts(opts):
    flags = []
    try:
        ctx = int(opts.get('context', ['3'])[0])
        if 0 <= ctx <= 50:
            flags.append(f'-U{ctx}')
    except (TypeError, ValueError):
        pass
    if opts.get('ignore', ['0'])[0] == '1':
        flags.append('-w')
    if opts.get('word', ['0'])[0] == '1':
        flags.append('--word-diff=color')
    try:
        inter = int(opts.get('inter', ['0'])[0])
        if 0 <= inter <= 100:
            flags.append(f'--inter-hunk-context={inter}')
    except (TypeError, ValueError):
        pass
    return flags


def commit_files(repo, rev, parents):
    base, is_root = _diff_base(repo, rev, parents)
    if is_root:
        diff_args = [
            'diff-tree', '--root', '-r', '--no-commit-id', '--name-status', '--find-renames', rev]
        numstat = run_git(repo, 'diff-tree', '--root', '-r', '--numstat', rev)
    elif len(parents) > 1:  # merge: diff vs each parent, not just the first
        diff_args = [
            'diff-tree', '-r', '-m', '--no-commit-id', '--name-status', '--find-renames', rev]
        numstat = run_git(repo, 'diff-tree', '-r', '-m', '--numstat', rev)
    else:
        diff_args = ['diff', '--name-status', '--find-renames', base, rev]
        numstat = run_git(repo, 'diff', '--numstat', base, rev)
    entries = _parse_numstat(numstat)
    files = []
    for line in run_git(repo, *diff_args).splitlines():
        fields = line.split('\t')
        if len(fields) < 2:  # merge -m repeats the commit hash as a section header
            continue
        status, path = fields[0], fields[-1]
        added, deleted = (_take_counts(entries, f'{fields[-2]} => {path}', path)
                          if status.startswith(('R', 'C')) else _take_counts(entries, path))
        files.append({
            'status': status[0], 'score': status[1:], 'path': path,
            'old_path': fields[-2] if status.startswith(
                ('R', 'C')) else None, 'added': added, 'deleted': deleted})
    return files


def commit_diff(repo, rev, parents, opts=None):
    flags = _diff_opts(opts or {})
    base, is_root = _diff_base(repo, rev, parents)
    if is_root:
        return run_git(repo, 'show', '--root', '--format=', '--find-renames', *flags, rev)
    if len(parents
           ) > 1:  # merge: diff vs each parent (diff-tree -m repeats the hash as a section header)
        return run_git(repo, 'diff-tree', '-r', '-m', '-p', '--find-renames', *flags, rev)
    return run_git(repo, 'diff', '--find-renames', *flags, base, rev)


def range_diff(repo, a, b):
    return run_git(repo, 'diff', '--find-renames', f'{a}..{b}')


def file_blob(repo, rev, path, side='commit', worktree=None):
    """Raw bytes at rev (side='commit') or first parent (side='parent'); None if absent."""
    p = Path(path)
    if p.is_absolute(
    ) or '..' in p.parts:  # no escaping the repo/worktree via rev:path or worktree reads
        return None
    if rev in PSEUDO:  # STAGED: parent=HEAD, commit=index; UNSTAGED: parent=index, commit=worktree
        if rev == 'UNSTAGED' and side == 'commit':
            try:
                target = ((worktree or repo) / p).resolve()
                if not target.is_relative_to((worktree or repo).resolve()):
                    return None
                return target.read_bytes()
            except OSError:
                return None
        spec = f':{path}' if (rev == 'STAGED') == (side == 'commit') else f'HEAD:{path}'
    else:
        spec = f'{rev}:{path}' if side == 'commit' else f'{rev}^:{path}'
    res = subprocess.run(['git', 'cat-file', '-p', spec], cwd=repo,
                         capture_output=True)  # nosec B603, B607
    return res.stdout if res.returncode == 0 else None


def blame_line(repo, rev, path, line):
    """Who last touched line `line` of `path` at `rev` (git blame --porcelain -L n,+1)."""
    if Path(path).is_absolute() or '..' in Path(path).parts:
        raise ValueError(f'invalid path: {path!r}')
    lines = run_git(repo, 'blame', '--porcelain', f'-L{line},+1', rev, '--', path).splitlines()
    if not lines:
        raise RuntimeError(f'no blame for {path}:{line}')
    parts = lines[0].split()
    info = {
        'hash': parts[0], 'line': line, 'final_line': int(parts[2]) if len(parts) > 2 else line}
    for line in lines[1:]:
        if line.startswith('\t'):
            break
        key, _, val = line.partition(' ')
        if key in ('author', 'author-mail', 'summary', 'filename'):
            info[key] = val
        elif key == 'author-time':
            info['time'] = int(val)
    return info


def is_binary(data):
    return b'\x00' in data


HTML = '''<!doctype html><title>git-webui-k</title><!-- # noqa: E501 -->
<meta charset=utf-8>
<style>[hidden]{display:none!important}:root{color-scheme:light dark}body{margin:0;font:14px system-ui;background:var(--bg,#fff);color:var(--fg,#111)}@media(prefers-color-scheme:dark){:root{--bg:#1e1e1e;--fg:#d4d4d4}}header{display:flex;gap:8px;padding:8px;align-items:center;flex-wrap:wrap}
main{display:flex;flex-direction:column;height:calc(100vh - 52px)}#commits{overflow:auto;border-bottom:1px solid #999;min-height:0}
#hdiv{height:5px;cursor:row-resize;flex:0 0 auto;background:var(--pane,#eee);touch-action:none}#vdiv{width:5px;cursor:col-resize;flex:0 0 auto;background:var(--pane,#eee);touch-action:none}
#rows{position:relative}#commits .row{display:flex;align-items:center;gap:5px;padding:0 6px 0 var(--gw,20px);height:24px;box-sizing:border-box;border-bottom:1px solid #9993;cursor:pointer;min-width:0}#commits .row.sel{background:#4da6ff55}#commits .row:hover{background:#8882}
#commits .subject{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#commits .who{margin-left:auto;flex-shrink:0;text-align:right;padding-left:12px;opacity:.85}#commits .date{flex-shrink:0;text-align:right;padding-left:12px;min-width:10ch;font-variant-numeric:tabular-nums;opacity:.85}
.ref{display:inline-block;padding:0 5px;margin-right:4px;border:1px solid currentColor;border-radius:8px;font-size:11px;font-weight:700}
.ref-branch{color:#2e9e44}.ref-remote{color:#36c}.ref-tag{color:#d80}.ref-stash{color:#888}.ref-head{color:#c0c;background:#8882}
#commits .ref{font-weight:700}
.bottom{display:flex;flex:1;min-height:0}#left{flex:1 1 auto;display:flex;flex-direction:column;border-right:1px solid #999;min-height:0;min-width:0}
#right{flex:1;overflow:auto;min-height:0}#chead{padding:6px 10px;border-bottom:1px solid #999;white-space:pre-wrap;word-break:break-word}
#chead .meta{font-size:12px;opacity:.8}#chead a{cursor:pointer;text-decoration:underline}
#diffwrap{flex:1;overflow:auto;font:12px/1.5 ui-monospace,monospace;padding:6px 10px}
#diffwrap pre{margin:0}#diffwrap.wrap pre{white-space:pre-wrap;overflow-wrap:break-word}#diffwrap .add{color:#2e9e44}#diffwrap .del{color:#d11}#diffwrap .hunk{color:#36c}#diffwrap .head{font-weight:700}#diffwrap .meta{opacity:.7}
#search{display:flex;gap:4px;align-items:center}#vbar{align-self:stretch;border-left:1px solid #999}
input:disabled,select:disabled{opacity:.4}
#monaco,#imgs{flex:1;min-height:0}.imgs{display:flex;gap:8px}#imgs figure{margin:0;flex:1;min-width:0}#imgs img{max-width:100%;border:1px solid #999}
#files{list-style:none;margin:0;padding:0}#files li{padding:3px 8px;cursor:pointer}#files li.sel{background:#4da6ff55}#files li:hover{background:#8882}
.st{font-family:ui-monospace,monospace;font-weight:700}.st-A{color:#2e9e44}.st-D{color:#d11}.st-M{color:#d80}.st-R{color:#36c}
#menu{position:fixed;z-index:9;background:var(--pane,#eee);border:1px solid #999;padding:4px;min-width:220px}
#graph .conn{stroke:#000;stroke-width:1}@media(prefers-color-scheme:dark){#graph .conn{stroke:#666}:root{--pane:#2d2d2d}}#menu div{padding:4px 8px;cursor:pointer;white-space:nowrap}#menu div:hover{background:#4da6ff55}#menu div[aria-disabled=true]{opacity:.4;cursor:default}
#status{margin-left:auto}</style>
<header><b>git-webui-k</b><span id=repo></span>
<span id=search><input id=search-q placeholder="Search regex" size=18>
<select id=search-scope><option value=all>Commit</option><option value=message>↳ Message</option><option value=author>↳ Author</option><option value=committer>↳ Committer</option><option value=hash>↳ Hash</option><option value=refname>↳ Refname</option><option value=path>Path</option><option value=diff>diff</option></select>
<label><input type=checkbox id=search-ci checked> Ignore case</label>
<button id=search-btn>Search</button><span id=search-count></span></span>
<label><input type=checkbox id=opt-all> All branches</label>
<span id=vbar></span>
<label>Context <input type=number id=opt-context min=0 max=50 value=3></label>
<label><input type=checkbox id=opt-ignore> Ignore space</label>
<label><input type=checkbox id=opt-word> Word-diff</label>
<label>Inter-hunk <input type=number id=opt-inter min=0 max=100 value=0></label>
<label><input type=checkbox id=opt-minimap> Minimap</label>
<label><input type=checkbox id=opt-sticky> Sticky headers</label>
<button id=save-settings>Save settings</button>
<span id=status></span></header>
<main>
<div id=commits><div id=rows></div></div>
<div id=hdiv></div>
<div class=bottom>
<div id=left><div id=chead></div><div id=diffwrap class=wrap><pre id=diff></pre></div>
<div id=monaco hidden></div>
<div id=imgs hidden></div></div>
<div id=vdiv></div>
<div id=right><ul id=files></ul></div>
</div></main>
<div id=menu hidden></div>
<script src="__MONACO_SRC__"></script>
<script>require.config({paths:{vs:'__MONACO_PATH__'}});
const TOKEN = '__TOKEN__';
const $ = id => document.getElementById(id);
const esc = s => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
const short = h => h.slice(0, 7);
const PSEUDO_JS = {STAGED: 1, UNSTAGED: 1};
let commits = [], byHash = {}, children = {}, branches = [], selected = __SELECT__, historyPath = __HISTORY__, detail = null, currentFile = null, diffEditor = null, monacoReady = null;
const opts = {context: 3, ignore: false, word: false, inter: 0,
  minimap: false, sticky: false, all: __ALL__, commitsPct: 45, filesPct: 33};
const applyPanes = () => {
  $('commits').style.flex = `0 0 ${opts.commitsPct}%`;
  $('right').style.flex = `0 0 ${opts.filesPct}%`; };
const saveSettings = async () => {
  const res = await fetch('/settings', {method: 'POST', headers: {'X-Gitwebui-Token': TOKEN,
    'Content-Type': 'application/json'}, body: JSON.stringify(opts)});
  $('status').textContent = res.ok ? 'Settings saved' : 'Failed to save settings'; };
const editorOpts = () => ({automaticLayout: true, wordWrap: 'on',
  diffWordWrap: 'on', minimap: {enabled: opts.minimap}, scrollbar: {vertical: opts.minimap ? 'hidden' : 'auto'},
  stickyScroll: {enabled: opts.sticky}, folding: true,
  bracketPairColorization: {enabled: true}, lineNumbers: 'on',
  quickSuggestions: {other: false, comments: false, strings: false},
  suggestions: {showStatusBar: false}});
const syncSubEditors = () => {  // DiffEditor forces folding off (sticky too with hideUnchanged)
  for (const sub of [diffEditor.getOriginalEditor(), diffEditor.getModifiedEditor()])
    sub.updateOptions({minimap: {enabled: opts.minimap}, scrollbar: {vertical: opts.minimap ? 'hidden' : 'auto'}, folding: true,
      bracketPairColorization: {enabled: true},
      stickyScroll: {enabled: false}}); };  // hideUnchangedRegions is always on, so sub-editors keep sticky off
const applyOptions = () => { if (!diffEditor) return;
  diffEditor.updateOptions({...editorOpts(), renderSideBySide: false,
    useInlineViewWhenSpaceIsLimited: true,
    hideUnchangedRegions: {enabled: true, contextLineCount: opts.context,
      minimumLineCount: 10, revealLineCount: 10}}); syncSubEditors(); };
const getJSON = async p => await (await fetch(p)).json();
const postAction = async body => {
  const r = await fetch('/action', {method: 'POST', headers: {'X-Gitwebui-Token': TOKEN, 'Content-Type': 'application/json'}, body: JSON.stringify(body)});
  return await r.json(); };
const ansiToHtml = line => {  // --word-diff=color emits ANSI SGR: 31=removed, 32=added, 0=reset
  let out = '', cls = '';
  for (const part of line.split(/(\x1b\\[[0-9;]*m)/)) {
    const m = part.match(/^\x1b\\[([0-9;]*)m$/);
    if (!m) { out += cls ? `<span class="${cls}">${esc(part)}</span>` : esc(part); continue; }
    const codes = m[1].split(';').map(Number);
    if (codes.includes(0)) cls = ''; else if (codes.includes(31)) cls = 'del'; else if (codes.includes(32)) cls = 'add'; }
  return out;
};
function renderDiff(text) {
  const hdr = l => /^(--- (a\\/|\\/dev\\/null)|\\+{3} (b\\/|\\/dev\\/null))/.test(l);  // file headers only, not content lines starting -- / ++
  const cls = l => l.startsWith('+') && !hdr(l) ? 'add'
    : l.startsWith('-') && !hdr(l) ? 'del'
    : l.startsWith('@@') ? 'hunk'
    : l.startsWith('diff --git') ? 'head' : l.startsWith('index ') || hdr(l) ? 'meta' : '';
  // word-diff ANSI-wraps headers: classify on the stripped line; drop ---/+++ (dup of diff --git).
  // Track old/new line numbers from @@ headers so right-click can blame the exact line.
  let oldLine = 0, newLine = 0, path = null;
  $('diff').innerHTML = text.split('\\n').filter(l => !hdr(l.replace(/\\x1b\\[[0-9;]*m/g, ''))).map(l => {
    const clean = l.replace(/\\x1b\\[[0-9;]*m/g, '');
    let attrs = '';
    const dm = clean.match(/^diff --git a\\/(.+) b\\/(.+)$/);
    if (dm) path = dm[2];
    else { const hm = clean.match(/^@@ -(\\d+)(?:,\\d+)? \\+(\\d+)(?:,\\d+)? @@/);
      if (hm) { oldLine = +hm[1]; newLine = +hm[2]; }
      else if (clean.startsWith('+')) attrs = ` data-new="${newLine++}" data-path="${esc(path || '')}"`;
      else if (clean.startsWith('-')) attrs = ` data-old="${oldLine++}" data-path="${esc(path || '')}"`;
      else if (clean.startsWith(' ') && oldLine && newLine) attrs = ` data-old="${oldLine++}" data-new="${newLine++}" data-path="${esc(path || '')}"`; }
    return `<span class="${cls(clean)}"${attrs}>` + (l.includes('\\x1b') ? ansiToHtml(l) : esc(l)) + '</span>'; }).join('\\n');
}
// One right-click entry in both diff views: jump to the commit row that added the line
// (for a removed line, blame the parent at its old line number).
async function showSource(base, line, path) {  // jump to the commit row that added the line, then open it there
  if (!base || base in PSEUDO_JS) { $('status').textContent = 'No source to show'; return; }
  const r = await fetch(`/blame/${base}/${encodeURIComponent(path)}?line=${line}`);
  if (!r.ok) { $('status').textContent = 'Blame failed'; return; }
  const binfo = await r.json();
  $('status').textContent = `${binfo.author} ${binfo.summary} (${short(binfo.hash)})`;
  select(binfo.hash, {path: binfo.filename || path, line: binfo.final_line || binfo.line}); }
function openSourceMenu(x, y, base, line, path) {  // unified diff only: Monaco gets a native context-menu action instead
  const m = $('menu');
  m.innerHTML = '<div>Show source</div>';
  m.hidden = false; m.style.left = Math.min(x, innerWidth - 240) + 'px'; m.style.top = Math.min(y, innerHeight - 100) + 'px';
  m.querySelector('div').onclick = () => { m.hidden = true; showSource(base, line, path); };
}
$('diff').oncontextmenu = e => {  // unified diff: resolve the clicked span's side from its data attrs (dataset keys: old/new/path)
  const span = e.target.closest('span[data-path]');
  if (!span || !('old' in span.dataset || 'new' in span.dataset)) return;
  e.preventDefault();
  const isAdd = 'new' in span.dataset && !('old' in span.dataset);
  openSourceMenu(e.clientX, e.clientY, isAdd ? selected : detail?.parents[0],
    +(isAdd ? span.dataset.new : span.dataset.old), span.dataset.path); };
const PALETTE = ['#e06c75', '#61afef', '#98c379', '#e5c07b', '#c678dd', '#56b6c2', '#d19a66', '#abb2bf'];
function graphSVG(cs) {  // one SVG for all rows: edges connect continuously between nodes
  const H = 24, Y = 12, X = i => 4 + i * 7;
  const maxLane = Math.max(0, ...cs.flatMap(c => [c.lanes.length - 1,
    ...c.parent_lanes.filter(k => k != null)]));
  const W = (maxLane + 2) * 7;
  let s = `<svg id=graph width="${W}" height="${cs.length * H}" style="position:absolute;left:0;top:0">`;
  const shown = new Set(cs.map(c => c.hash));
  cs.forEach((c, ri) => { const y0 = ri * H, col = k => PALETTE[k % 8];
    c.lanes.forEach((h, i) => { if (!h) return;
      const pj = c.parents.indexOf(h);  // parent already waiting in this lane: curve into this node
      if (h !== c.hash && pj >= 0 && c.parent_lanes[pj] === c.lane)
        s += `<path d="M ${X(i)} ${y0} C ${X(i)} ${y0 + 6}, ${X(c.lane)} ${y0 + Y - 6}, ${X(c.lane)} ${y0 + Y}" fill="none" stroke="${col(i)}" opacity=".7"/>`;
      else
        s += `<line x1="${X(i)}" y1="${y0}" x2="${X(i)}" y2="${h === c.hash ? y0 + Y : y0 + H}" stroke="${col(i)}" opacity=".7"/>`;
      if (ri === cs.length - 1 && h && !shown.has(h))  // lane dangles past the list: down arrow
        s += `<polygon points="${X(i)},${y0 + H} ${X(i) - 3.5},${y0 + H - 7} ${X(i) + 3.5},${y0 + H - 7}" fill="${col(i)}"/>`;
      if (ri === 0 && h && !shown.has(h))  // lane enters from above the view: up arrow
        s += `<polygon points="${X(i)},${y0} ${X(i) - 3.5},${y0 + 7} ${X(i) + 3.5},${y0 + 7}" fill="${col(i)}"/>`; });
    c.parents.forEach((p, j) => { const k = c.parent_lanes[j];
      if (!shown.has(p)) {  // parent beyond the list: vertical arrow down the lane, gitk-style
        s += k === c.lane ? `<line x1="${X(k)}" y1="${y0 + Y}" x2="${X(k)}" y2="${y0 + H}" stroke="#888"/>`
          : `<path d="M ${X(c.lane)} ${y0 + Y} C ${X(c.lane)} ${y0 + H}, ${X(k)} ${y0 + H - 6}, ${X(k)} ${y0 + H}" fill="none" stroke="#888"/>`;
        s += `<polygon points="${X(k)},${y0 + H} ${X(k) - 3.5},${y0 + H - 7} ${X(k) + 3.5},${y0 + H - 7}" fill="#888"/>`; }
      else if (k === c.lane)
        s += `<line x1="${X(k)}" y1="${y0 + Y}" x2="${X(k)}" y2="${y0 + H}" stroke="${col(k)}" opacity=".7"/>`;
      else
        s += `<path d="M ${X(c.lane)} ${y0 + Y} C ${X(c.lane)} ${y0 + H}, ${X(k)} ${y0 + H - 6}, ${X(k)} ${y0 + H}" fill="none" stroke="${col(k)}" opacity=".7"/>`; });
    if (c.refs.length)
      s += `<line class=conn x1="${X(c.lane) + 3}" y1="${y0 + Y}" x2="${W}" y2="${y0 + Y}"/>`;
    s += `<circle cx="${X(c.lane)}" cy="${y0 + Y}" r="3" fill="${col(c.lane)}" stroke="#fff"/>`; });
  $('rows').style.setProperty('--gw', W + 'px');
  return s + '</svg>';
}
function refLabel(r, hash) {  // {name, kind, head?} from /commits
  if (r.kind === 'head') return `<span class="ref ref-head" data-ref="HEAD" data-kind="head">HEAD</span>`;
  return (r.head ? `<span class="ref ref-head" data-ref="HEAD" data-kind="head">HEAD</span>` : '')
    + `<span class="ref ref-${r.kind}" data-ref="${esc(r.name)}" data-kind="${r.kind}"${r.head ? ' data-head=1' : ''}>${esc(r.name)}</span>`;
}
let headBranch = false;  // HEAD on a branch (not detached): gates 'Reset HEAD branch to here'
function renderCommits() {
  headBranch = commits.some(c => c.refs.some(r => r.head && r.kind === 'branch'));
  children = {}; for (const c of commits) for (const p of c.parents) (children[p] ||= []).push(c.hash);
  $('rows').innerHTML = graphSVG(commits) + commits.map(c => `<div class="row ${c.hash === selected ? 'sel' : ''}" data-hash="${c.hash}">
    ${c.refs.map(r => refLabel(r, c.hash)).join('')}<span class=subject>${esc(c.subject)}</span>
    ${c.author ? `<span class=who>${esc(c.author)}</span><span class=date>${esc(c.date)}</span>` : ''}</div>`).join('');
  for (const tr of $('rows').children) {
    if (tr.id === 'graph') continue;
    tr.onclick = () => select(tr.dataset.hash);
    tr.oncontextmenu = e => { e.preventDefault();
      if (!(tr.dataset.hash in PSEUDO_JS)) openMenu(e.clientX, e.clientY, tr.dataset.hash); };
  }
  for (const el of $('rows').querySelectorAll('.ref')) {
    if (el.dataset.kind === 'tag') el.onclick = e => { e.stopPropagation(); showTag(el.dataset.ref); };
    if (el.dataset.kind !== 'head')
      el.oncontextmenu = e => { e.preventDefault(); e.stopPropagation();
        openRefMenu(e.clientX, e.clientY, el.dataset.ref, el.dataset.kind, !!el.dataset.head); }; }
}
async function select(hash, loc = null) {
  selected = hash; renderCommits();
  detail = await getJSON('/commit/' + hash);
  const d = detail;
  let base = d.parents[0]; while (base in PSEUDO_JS) base = (await getJSON('/commit/' + base)).parents[0];
  branches = base ? await getJSON('/branches/' + base) : [];  // root commit: no parent to branch-search
  $('chead').innerHTML = `<b>${esc(d.message.split('\\n')[0])}</b>\\n${esc(d.message.split('\\n').slice(1).join('\\n'))}\\n`
    + `<span class=meta>${d.committer.name ? `committer: ${esc(d.committer.name)} &lt;${esc(d.committer.email)}&gt; ${esc(d.committer.date)}` : ''}`
    + `<br>commit: <span style="font-family:ui-monospace,monospace" title="${d.hash}">${short(d.hash)}</span> · parents: ${d.parents.map(p => byHash[p] ? `<a data-nav="${p}">${short(p)}</a>` : short(p)).join(', ') || '—'}`
    + ` · children: ${(children[hash] || []).map(p => byHash[p] ? `<a data-nav="${p}">${short(p)}</a>` : short(p)).join(', ') || '—'}</span>`
    + `<div class=meta>branches: ${branches.map(b => `<a data-tip="${b.tip}">${esc(b.name)}</a>`).join(', ') || '—'}${d.tags ? ` · follows: ${d.tags.follows ? `<a data-tip="${d.tags.follows.tip}">${esc(d.tags.follows.name)}</a>` : '—'} · precedes: ${d.tags.precedes ? `<a data-tip="${d.tags.precedes.tip}">${esc(d.tags.precedes.name)}</a>` : '—'}` : ''}</div>`;
  for (const a of $('chead').querySelectorAll('[data-nav]')) a.onclick = () => select(a.dataset.nav);
  for (const a of $('chead').querySelectorAll('[data-tip]')) a.onclick = () => select(a.dataset.tip);
  $('files').innerHTML = d.files.map((f, i) => `<li data-i="${i}">
    <span class="st st-${f.status}">${f.status}</span> ${esc(f.old_path ? f.old_path + ' → ' : '')}${esc(f.path)}
    <span style="opacity:.7">+${f.added} −${f.deleted}</span></li>`).join('');
  for (const li of $('files').children) { li.onclick = () => openFile(+li.dataset.i);
    li.oncontextmenu = e => { e.preventDefault(); openFileMenu(e.clientX, e.clientY, detail.files[+li.dataset.i].path); }; }
  if (loc) {  // 'Show source': show the blamed commit's unified diff and scroll to the blamed line
    for (const li of $('files').children) li.classList.toggle('sel', d.files[+li.dataset.i].path === loc.path);
    await showFullDiff();
    [...$('diff').querySelectorAll('span[data-new]')].find(sp => sp.dataset.path === loc.path && +sp.dataset.new === loc.line)
      ?.scrollIntoView({block: 'center'});
  } else showFullDiff();
}
function setMode(monaco) {  // grey out options that only apply to the other pane
  for (const id of ['opt-minimap', 'opt-sticky']) $(id).disabled = !monaco;
  for (const id of ['opt-ignore', 'opt-word', 'opt-inter']) $(id).disabled = monaco; }
async function showFullDiff() {
  if (!selected) return;
  setMode(false);
  $('monaco').hidden = true; $('imgs').hidden = true; $('diffwrap').hidden = false;
  const q = new URLSearchParams({context: opts.context, ignore: opts.ignore ? 1 : 0, word: opts.word ? 1 : 0, inter: opts.inter});
  renderDiff(await (await fetch(`/diff/${selected}?${q}`)).text());
}
async function openFile(i) {
  const f = detail.files[i]; if (!f) return; currentFile = f;
  setMode(true);
  for (const li of $('files').children) li.classList.toggle('sel', +li.dataset.i === i);
  const ext = f.path.slice(f.path.lastIndexOf('.')).toLowerCase();
  const isImg = ext in {'.png': 1, '.jpg': 1, '.jpeg': 1, '.gif': 1, '.webp': 1, '.svg': 1};
  if (isImg) {
    $('diffwrap').hidden = true; $('monaco').hidden = true; $('imgs').hidden = false;
    const img = async side => { const r = await fetch(`/blob/${selected}/${encodeURIComponent(f.path)}?side=${side}`);
      return r.ok ? `<img src="${await r.text()}" alt="${side}">` : '<p>(absent)</p>'; };
    $('imgs').innerHTML = `<figure><figcaption>parent</figcaption>${await img('parent')}</figure>
      <figure><figcaption>${short(selected)}</figcaption>${await img('commit')}</figure>`;
    return;
  }
  const fetchText = async side => { const r = await fetch(`/file/${selected}/${encodeURIComponent(f.path)}?side=${side}`);
    return r.status === 415 ? null : await r.text(); };
  const [parent, current] = await Promise.all([fetchText('parent'), fetchText('commit')]);
  if (parent === null || current === null) { $('status').textContent = 'Binary or non-UTF-8 file'; return; }
  $('diffwrap').hidden = true; $('imgs').hidden = true; $('monaco').hidden = false;
  monacoReady ||= new Promise(res => require(['vs/editor/editor.main'], res));
  await monacoReady;
  if (!monacoReady.themeSet) { monacoReady.themeSet = true;  // match system light/dark
    const scheme = window.matchMedia('(prefers-color-scheme: dark)');
    const applyTheme = () => monaco.editor.setTheme(scheme.matches ? 'vs-dark' : 'vs');
    applyTheme(); scheme.addEventListener('change', applyTheme); }
  if (!diffEditor) { diffEditor = monaco.editor.createDiffEditor($('monaco'),
    {originalEditable: false, modifiedEditable: false, readOnly: true, ...editorOpts(),
     renderSideBySide: false, useInlineViewWhenSpaceIsLimited: true,
     hideUnchangedRegions: {enabled: true, contextLineCount: opts.context,
       minimumLineCount: 10, revealLineCount: 10}});
    diffEditor.getOriginalEditor().updateOptions({readOnly: true});
    diffEditor.getModifiedEditor().updateOptions({readOnly: true}); syncSubEditors(); }
  const lang = await (await fetch(`/lang?path=${encodeURIComponent(f.path)}`)).text();
  diffEditor.setModel({original: monaco.editor.createModel(parent, lang),
    modified: monaco.editor.createModel(current, lang)});
  const editable = selected === 'UNSTAGED';  // worktree side only; index side stays read-only
  diffEditor.getModifiedEditor().updateOptions({readOnly: !editable});
  for (const id of ['save-file']) { const old = $(id); if (old) old.remove(); }
  if (!diffEditor._sourceAction) {  // 'Show source' as a native Monaco context-menu action (a DOM
    diffEditor._sourceAction = true;  // contextmenu listener never fires: Monaco intercepts it).
    const addSource = (editor, side) => editor.addAction({id: 'show-source', label: 'Show source',
      contextMenuGroupId: 'navigation',
      run: () => {  // removed lines are unselectable in the inline diff, so detect a pure
        const pos = editor.getPosition(); if (!pos) return;  // deletion anchored at the cursor
        if (side === 'modified') {  // (getLineChanges() encodes an empty range as end 0,
          const del = (diffEditor.getLineChanges() || []).find(ch =>  // start = line before the insertion point)
            ch.modifiedEndLineNumber === 0 && ch.modifiedStartLineNumber + 1 === pos.lineNumber);
          showSource(del ? detail.parents[0] : selected,
            del ? del.originalStartLineNumber : pos.lineNumber, currentFile.path);
        } else showSource(detail.parents[0], pos.lineNumber, currentFile.path); }});
    addSource(diffEditor.getModifiedEditor(), 'modified');
    addSource(diffEditor.getOriginalEditor(), 'original'); }
  if (editable) { const b = document.createElement('button'); b.id = 'save-file'; b.textContent = 'Save file';
    b.onclick = async () => { const res = await fetch('/save-file', {method: 'POST', headers: {'X-Gitwebui-Token': TOKEN,
        'Content-Type': 'application/json'}, body: JSON.stringify({rev: selected, path: f.path, content: diffEditor.getModifiedEditor().getValue()})});
      $('status').textContent = res.ok ? 'Saved ' + f.path : 'Save failed'; };
    $('chead').append(b); }
}
const BINDINGS = [];
const bind = (id, key, parse = v => v) => { const el = $(id); BINDINGS.push([el, key]);
  el.value = opts[key]; if (el.type === 'checkbox') el.checked = !!opts[key];
  el.onchange = () => { opts[key] = parse(el.type === 'checkbox' ? el.checked : el.value);
    applyOptions();
    if (['context', 'ignore', 'word', 'inter'].includes(key) && $('monaco').hidden) showFullDiff();
    if (key === 'all') refresh(); }; };
bind('opt-context', 'context', Number);
bind('opt-ignore', 'ignore'); bind('opt-word', 'word'); bind('opt-inter', 'inter', Number);
bind('opt-minimap', 'minimap'); bind('opt-sticky', 'sticky'); bind('opt-all', 'all');
const syncControls = () => { for (const [el, key] of BINDINGS) {
    el.value = opts[key]; if (el.type === 'checkbox') el.checked = !!opts[key]; }
  applyOptions(); applyPanes(); };
fetch('/settings').then(r => r.json()).then(s => { Object.assign(opts, s); if (__ALL__) opts.all = true; syncControls(); }).catch(() => {});
applyPanes();
const dragPane = (div, parent, key, min, max, fromEnd) => {
  div.onpointerdown = e => { div.setPointerCapture(e.pointerId);
    const move = ev => { const r = parent.getBoundingClientRect();
      opts[key] = Math.min(max, Math.max(min, Math.round(100 * (fromEnd ? r.right - ev.clientX : ev.clientY - r.top) / (fromEnd ? r.width : r.height))));
      applyPanes(); };
    div.onpointermove = move;
    const stop = () => { div.onpointermove = null; };
    div.onpointerup = stop; div.onpointercancel = stop; }; };
dragPane($('hdiv'), document.querySelector('main'), 'commitsPct', 15, 80, false);  // <main> has no id: $('main') is null
dragPane($('vdiv'), document.querySelector('.bottom'), 'filesPct', 15, 70, true);  // right pane: measure from the right edge
document.getElementById('save-settings').onclick = saveSettings;
function openRefMenu(x, y, name, kind, isHead) {  // gitk head menu: branch ops only; tags: delete/copy
  const m = $('menu');
  const item = (label, disabled = false) => `<div ${disabled ? 'aria-disabled=true' : ''}>${esc(label)}</div>`;
  const acts = kind === 'branch' ? ['Check out this branch', 'Rename this branch', 'Remove this branch', 'Copy branch name']
    : kind === 'remote' ? ['Copy branch name']
    : kind === 'stash' ? ['Apply this stash', 'Pop this stash', 'Drop this stash']
    : ['Delete this tag', 'Copy tag name'];
  m.innerHTML = acts.map((a, i) => item(a, kind === 'branch' && isHead && i !== 3)).join('');
  m.hidden = false; m.style.left = Math.min(x, innerWidth - 240) + 'px'; m.style.top = Math.min(y, innerHeight - 200) + 'px';
  m.querySelectorAll('div').forEach((el, i) => el.onclick = () => { m.hidden = true;
    if (el.getAttribute('aria-disabled')) return;
    switch (acts[i]) {
      case 'Check out this branch': doAction({action: 'checkout', name}); break;
      case 'Rename this branch': { const n = prompt(`Rename branch ${name} to:`, name); if (n) doAction({action: 'rename-branch', name, new: n}); break; }
      case 'Remove this branch': if (confirm(`Remove branch ${name}?`)) doAction({action: 'delete-branch', name}); break;
      case 'Delete this tag': if (confirm(`Delete tag ${name}?`)) doAction({action: 'delete-tag', name}); break;
      case 'Apply this stash': doAction({action: 'stash-apply', name}); break;
      case 'Pop this stash': if (confirm(`Pop stash ${name}?`)) doAction({action: 'stash-pop', name}); break;
      case 'Drop this stash': if (confirm(`Drop stash ${name}?`)) doAction({action: 'stash-drop', name}); break;
      default: navigator.clipboard.writeText(name); $('status').textContent = 'Copied ' + name; break;
    }});
}
let search = {q: '', scope: 'all', ci: true};

function openFileMenu(x, y, path) {  // 'Show history of this file' -> --follow list
  const m = $('menu');
  m.innerHTML = '<div>Show history of this file</div>';
  m.hidden = false; m.style.left = Math.min(x, innerWidth - 240) + 'px'; m.style.top = Math.min(y, innerHeight - 100) + 'px';
  m.querySelector('div').onclick = () => { m.hidden = true; historyPath = path; refresh(); }; }
async function refresh() {
  const p = new URLSearchParams(search);
  p.set('all', opts.all ? '1' : '0');
  if (historyPath) p.set('path', historyPath);
  const res = await fetch('/commits' + '?' + p);
  if (!res.ok) { $('status').textContent = 'Invalid search'; return; }
  commits = await res.json(); byHash = Object.fromEntries(commits.map(c => [c.hash, c]));
  $('search-count').textContent = search.q ? `${commits.length} match${commits.length === 1 ? '' : 'es'}` : '';
  renderCommits();
  if (selected in byHash) select(selected);
  else if (commits.length) select(commits[0].hash);
  else { selected = null; $('chead').textContent = ''; $('files').innerHTML = ''; $('diff').textContent = ''; } }
const applySearch = () => { historyPath = null; search = {q: $('search-q').value, scope: $('search-scope').value, ci: $('search-ci').checked}; refresh(); };
function moveSelection(delta, wrap = false) {
  if (!commits.length) return;
  const cur = commits.findIndex(c => c.hash === selected);
  let i = cur < 0 ? (delta > 0 ? 0 : commits.length - 1) : cur + delta;
  if (wrap) i = (i + commits.length) % commits.length;
  else i = Math.max(0, Math.min(commits.length - 1, i));
  if (i !== cur) select(commits[i].hash);
  document.querySelector(`#rows .row[data-hash="${commits[i].hash}"]`)?.scrollIntoView({block: 'nearest'}); }
document.addEventListener('keydown', e => {  // ↑/↓ only; arrows inside inputs/Monaco belong to those
  if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return;
  const t = e.target;
  if (t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.tagName === 'SELECT'
    || $('monaco').contains(t))) return;
  e.preventDefault(); moveSelection(e.key === 'ArrowDown' ? 1 : -1); });
$('search-btn').onclick = applySearch;  // explicit search, not per-keystroke
$('search-q').onkeydown = e => { if (e.key === 'Enter') applySearch(); };
async function showTag(name) {  // replace the commit info; no files/diff for a tag
  const t = await (await fetch('/tag/' + encodeURIComponent(name))).json();
  $('files').innerHTML = '';
  $('monaco').hidden = true; $('imgs').hidden = true; $('diffwrap').hidden = true;
  $('chead').innerHTML = `<b>tag ${esc(t.name)}</b>${t.lightweight ? ' (lightweight)' : ''}`
    + `<span class=meta>${t.tagger ? `<br>tagger: ${esc(t.tagger)}` : ''}`
    + (t.message ? `<pre style="white-space:pre-wrap;margin:2px 0">${esc(t.message)}</pre>` : '')
    + (t.key ? `<br>signing key: ${esc(t.key)}` : '') + '</span>'; }
async function doAction(body) {
  const res = await postAction(body); $('status').textContent = res.ok ? res.message || 'done' : res.error || 'failed';
  if (res.ok) refresh();
}
function openMenu(x, y, hash) {
  const m = $('menu'); const other = selected && selected !== hash ? selected : null;
  const item = (label, fn, disabled = false) => `<div ${disabled ? 'aria-disabled=true' : ''} data-act="${label}">${esc(label)}</div>`;
  m.innerHTML = item('Diff this → selected', 0, !other) + item('Diff selected → this', 0, !other)
    + item('Make patch', 0) + item('Create tag', 0) + item('Copy commit reference', 0)
    + item('Create new branch', 0) + item('Cherry-pick this commit', 0)
    + item('Reset HEAD branch to here', 0, !headBranch) + item('Revert this commit', 0);
  m.hidden = false; m.style.left = Math.min(x, innerWidth - 240) + 'px'; m.style.top = Math.min(y, innerHeight - 320) + 'px';
  const acts = ['Diff this → selected', 'Diff selected → this', 'Make patch', 'Create tag',
    'Copy commit reference', 'Create new branch', 'Cherry-pick this commit',
    'Reset HEAD branch to here', 'Revert this commit'];
  m.querySelectorAll('div').forEach((el, i) => el.onclick = async () => {
    m.hidden = true; if (el.getAttribute('aria-disabled')) return;
    const [a, b] = acts[i] === 'Diff this → selected' ? [hash, other] : [other, hash];
    switch (acts[i]) {
      case 'Diff this → selected': case 'Diff selected → this': {
        const res = await postAction({action: 'diff-range', a, b}); if (res.ok) { $('monaco').hidden = true; $('imgs').hidden = true; $('diffwrap').hidden = false; renderDiff(res.diff); } break; }
      case 'Make patch': { const res = await postAction({action: 'patch', rev: hash});
        if (res.ok) { const url = URL.createObjectURL(new Blob([res.patch], {type: 'text/plain'}));
          const aEl = document.createElement('a'); aEl.href = url; aEl.download = res.filename; aEl.click(); URL.revokeObjectURL(url); } break; }
      case 'Create tag': { const name = prompt('Tag name:'); if (name) doAction({action: 'tag', rev: hash, name}); break; }
      case 'Copy commit reference': navigator.clipboard.writeText(hash); $('status').textContent = 'Copied ' + short(hash); break;
      case 'Create new branch': { const name = prompt('Branch name:'); if (name) doAction({action: 'branch', rev: hash, name}); break; }
      case 'Cherry-pick this commit': if (confirm(`Cherry-pick ${short(hash)}?`)) doAction({action: 'cherry-pick', rev: hash}); break;
      case 'Reset HEAD branch to here': { const mode = prompt('Reset to ' + short(hash) + ' — mode (soft/mixed/hard, default mixed):', 'mixed');
        if (mode !== null) doAction({action: 'reset', rev: hash, mode: (mode || 'mixed').toLowerCase()}); break; }
      case 'Revert this commit': if (confirm(`Revert ${short(hash)}?`)) doAction({action: 'revert', rev: hash}); break;
    }});
}
document.addEventListener('click', e => {  // click outside editor/options/file list/chead -> unified diff
  // capture phase: Monaco detaches clicked view-zone nodes (e.g. Show Unchanged Region) before bubbling
  if (!$('menu').hidden && !$('menu').contains(e.target)) $('menu').hidden = true;
  if (!$('monaco').hidden || !$('imgs').hidden) {
    const keep = ['monaco', 'imgs', 'files', 'chead'].some(id => $(id).contains(e.target))
      || e.target.closest('header');
    if (!keep) showFullDiff(); } }, true);
refresh();
setInterval(() => fetch('/ping'), 2000); // server exits once the tab closes
</script>'''


def _json_for_html(obj):
    # JSON inside <script>: escape <, >, & so a value cannot break out of the block
    return (json.dumps(obj).replace('<', '\\u003c').replace('>',
                                                            '\\u003e').replace('&', '\\u0026'))


def main():
    raw, pathspec = sys.argv[1:], [
    ]  # '--' separates revs from pathspecs (REMAINDER would swallow revs)
    if '--' in raw:
        raw, pathspec = raw[:raw.index('--')], raw[raw.index('--') + 1:]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('repo', nargs='?', default='.')
    parser.add_argument('revs', nargs='*')
    parser.add_argument('--select-commit', dest='select_commit', default=None)
    parser.add_argument('--all', dest='all_', action='store_true',
                        help='start with "all branches" checked: all branches, tags and stashes')
    args = parser.parse_args(raw)
    if Path(args.repo).is_dir(
    ):  # first positional is the repo; otherwise it is a rev (repo defaults to '.')
        repo_arg, revs = args.repo, args.revs
    else:
        repo_arg, revs = '.', [args.repo] + args.revs
    repo = Path(repo_arg).resolve()
    if revs and not _valid_revs(repo, revs):
        print(f'git-webui-k: unknown revision: {revs}', file=sys.stderr)
        return 2
    initial_select = verify_rev(repo, args.select_commit) if args.select_commit else None
    if args.select_commit and not initial_select:
        print(f'git-webui-k: unknown commit: {args.select_commit}', file=sys.stderr)
        return 2
    try:  # prefer core.worktree if possible
        worktree = Path(run_git(repo, 'rev-parse', '--show-toplevel').strip()).resolve()
    except RuntimeError:
        worktree = repo  # bare repo
    try:
        run_git(repo, 'rev-parse', '--git-dir')
        if not list_commits(repo, 1, revs=revs, all_refs=args.all_):
            raise RuntimeError('no commits')
    except (RuntimeError, OSError) as e:
        print(f'git-webui-k: {repo} is not a git repo with commits: {e}', file=sys.stderr)
        return 2
    token = secrets.token_urlsafe(16)
    vs_dir = ensure_monaco()
    monaco_src, monaco_path = monaco_urls(vs_dir)
    last_ping = None

    class Handler(BaseHandler):
        def do_GET(self):
            nonlocal last_ping
            parsed = urlparse(self.path)
            path, query = parsed.path, parse_qs(parsed.query)
            if path == '/':
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.end_headers()
                self.wfile.write(
                    HTML.replace('__TOKEN__', token).replace(
                        '__SELECT__', _json_for_html(initial_select)).replace(
                            '__HISTORY__',
                            _json_for_html(pathspec[0] if pathspec else None)).replace(
                                '__ALL__', json.dumps(args.all_)).replace(
                                    '__MONACO_SRC__',
                                    monaco_src).replace('__MONACO_PATH__', monaco_path).encode())
            elif path == '/settings':
                self.send_json(load_settings('gitwebui-k'))
            elif path == '/commits':
                if 'path' in query:
                    try:
                        self.send_json(list_history(repo, query['path'][0]))
                    except (RuntimeError, ValueError) as e:
                        self.send_text(str(e), 400)
                    return
                try:
                    try:
                        limit = int(query['limit'][0]) if 'limit' in query else None
                    except ValueError:
                        limit = None
                    self.send_json(
                        list_commits(repo, limit=limit, q=query.get('q', [''])[0],
                                     scope=query.get('scope',
                                                     ['all'])[0], ci=query.get('ci', ['1'])[0]
                                     != '0', revs=revs, all_refs=query.get('all',
                                                                           ['0'])[0] != '0'))
                except (RuntimeError, ValueError) as e:
                    self.send_text(str(e), 400)
                    return
            elif path.startswith('/branches/'):
                rev = verify_rev(repo, unquote(path[10:]))
                if not rev:
                    self.send_text('unknown commit', 400)
                    return
                self.send_json(list_branches(repo, rev))
            elif path.startswith('/tag/'):
                try:
                    self.send_json(tag_detail(repo, unquote(path[5:])))
                except (RuntimeError, ValueError) as e:
                    self.send_text(str(e), 400)
            elif path.startswith('/commit/'):
                kind = unquote(path[8:])
                if kind in PSEUDO:
                    try:
                        head = run_git(repo, 'rev-parse', 'HEAD').strip()
                        detail = {
                            'hash': kind, 'parents': ['STAGED']
                            if kind == 'UNSTAGED' and _pseudo(repo, 'STAGED') else [head],
                            'author': {'name': '', 'email': '', 'date': ''},
                            'committer': {'name': '', 'email': '', 'date': ''},
                            'message': PSEUDO[kind][0], 'files': pseudo_files(repo, kind)}
                    except RuntimeError as e:
                        self.send_text(str(e), 500)
                        return
                    self.send_json(detail)
                    return
                rev = verify_rev(repo, kind)
                if not rev:
                    self.send_text('unknown commit', 400)
                    return
                try:
                    detail = commit_detail(repo, rev)
                    detail['files'] = commit_files(repo, rev, detail['parents'])
                except RuntimeError as e:
                    self.send_text(str(e), 500)
                    return
                self.send_json(detail)
            elif path.startswith('/diff/'):
                kind = unquote(path[6:])
                if kind in PSEUDO:
                    try:
                        self.send_text(run_git(repo, *PSEUDO[kind][1], *_diff_opts(query)))
                    except RuntimeError as e:
                        self.send_text(str(e), 500)
                    return
                rev = verify_rev(repo, kind)
                if not rev:
                    self.send_text('unknown commit', 400)
                    return
                try:
                    parents = run_git(repo, 'rev-list', '--parents', '-n', '1', rev).split()[1:]
                    self.send_text(commit_diff(repo, rev, parents, query))
                except RuntimeError as e:
                    self.send_text(str(e), 500)
            elif path.startswith('/blame/'):
                rev, _, rel = path[7:].partition('/')
                rev = unquote(rev)
                if not verify_rev(repo, rev):
                    self.send_text('unknown commit', 400)
                    return
                try:
                    line = int(query.get('line', ['1'])[0])
                    if line < 1:
                        raise ValueError('line must be >= 1')
                    self.send_json(blame_line(repo, rev, unquote(rel), line))
                except ValueError as e:
                    self.send_text(str(e), 400)
                except RuntimeError as e:
                    self.send_text(str(e), 500)
            elif path.startswith('/file/'):
                rev, _, rel = path[6:].partition('/')
                rev = unquote(rev)
                if rev not in PSEUDO and not verify_rev(repo, rev):
                    self.send_text('unknown commit', 400)
                    return
                side = query.get('side', ['commit'])[0]
                if side not in ('commit', 'parent'):
                    self.send_text('invalid side', 400)
                    return
                data = file_blob(repo, rev, unquote(rel), side, worktree)
                if data is None:
                    self.send_text('no such file', 404)
                elif is_binary(data):
                    self.send_text('binary file', 415)
                else:
                    self.send_text(data.decode('utf-8', errors='replace'))
            elif path.startswith('/blob/'):
                rev, _, rel = path[6:].partition('/')
                rev = unquote(rev)
                if rev not in PSEUDO and not verify_rev(repo, rev):
                    self.send_text('unknown commit', 400)
                    return
                side = query.get('side', ['commit'])[0]
                if side not in ('commit', 'parent'):
                    self.send_text('invalid side', 400)
                    return
                data = file_blob(repo, rev, unquote(rel), side, worktree)
                if data is None:
                    self.send_text('no such file', 404)
                else:
                    # data-URI so the browser renders the image without a second request
                    mime = IMAGE_TYPES.get(Path(rel).suffix.lower(), 'application/octet-stream')
                    self.send_text(f'data:{mime};base64,{base64.b64encode(data).decode()}')
            elif path.startswith('/lang'):
                p = query.get('path', [''])[0]
                self.send_text(guess_lang(p, ''))
            elif (vs := serve_vs(vs_dir, path)):
                self.send_bytes(*vs)
            elif path == '/ping':
                last_ping = time.time()
                self.send_text('ok')
            else:
                self.send_text('not found', 404)

        def do_POST(self):
            if self.headers.get('X-Gitwebui-Token') != token:
                self.send_text('forbidden', 403)
                return
            if self.path == '/settings':
                try:
                    save_settings('gitwebui-k', read_json_body(self))
                except (KeyError, ValueError, TypeError):
                    self.send_text('bad request', 400)
                    return
                self.send_json({'ok': True})
                return
            if self.path == '/save-file':  # UNSTAGED worktree edits only
                try:
                    body = read_json_body(self)
                    target = (worktree / body['path']).resolve()
                    if (body.get('rev') != 'UNSTAGED' or not target.is_relative_to(worktree)
                            or not isinstance(body.get('content'), str)):
                        raise ValueError
                except (KeyError, ValueError, TypeError):
                    self.send_text('bad request', 400)
                    return
                try:
                    write_atomic(target, body['content'].encode('utf-8'))
                except OSError:
                    self.send_text('save failed', 500)
                    return
                self.send_json({'ok': True})
                return
            if self.path == '/exit':
                self.send_text('ok')
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return
            if self.path != '/action':
                self.send_text('not found', 404)
                return
            try:
                body = read_json_body(self)
            except (KeyError, ValueError, TypeError):
                self.send_text('bad request', 400)
                return
            action = body.get('action', '')
            if action == 'diff-range':
                a, b = verify_rev(repo, body.get('a', '')), verify_rev(repo, body.get('b', ''))
                if not a or not b:
                    self.send_json({'ok': False, 'error': 'unknown commit'}, 400)
                    return
                try:
                    self.send_json({'ok': True, 'diff': range_diff(repo, a, b)})
                except RuntimeError as e:
                    self.send_json({'ok': False, 'error': str(e)})
                return
            if action in ('stash-apply', 'stash-pop', 'stash-drop'):
                if not re.fullmatch(r'stash@\{\d+\}', body.get('name', '')):
                    self.send_json({'ok': False, 'error': f'invalid stash: {body.get("name")!r}'},
                                   400)
                    return
                try:
                    run_git(repo, 'stash',
                            {'stash-apply': 'apply', 'stash-pop': 'pop',
                             'stash-drop': 'drop'}[action], body['name'])
                    self.send_json({'ok': True, 'message': f'{action} done'})
                except RuntimeError as e:
                    self.send_json({'ok': False, 'error': str(e)})
                return
            if action in ('checkout', 'rename-branch', 'delete-branch', 'delete-tag'):
                name = body.get('name', '')
                if not NAME_RE.match(name) or (action == 'rename-branch'
                                               and not NAME_RE.match(body.get('new', ''))):
                    self.send_json({'ok': False, 'error': f'invalid name: {name!r}'}, 400)
                    return
                cmds = {
                    'checkout': ['checkout',
                                 name], 'rename-branch': ['branch', '-m', name, body['new']],
                    'delete-branch': ['branch', '-D', name], 'delete-tag': ['tag', '-d', name]}
                try:
                    run_git(repo, *cmds[action])
                    self.send_json({'ok': True, 'message': f'{action} {name} done'})
                except RuntimeError as e:
                    self.send_json({'ok': False, 'error': str(e)})
                return
            rev = verify_rev(repo, body.get('rev', ''))
            if not rev:
                self.send_json({'ok': False, 'error': 'unknown commit'}, 400)
                return
            name = body.get('name', '')
            if action in ('tag', 'branch') and not NAME_RE.match(name):
                self.send_json({'ok': False, 'error': f'invalid name: {name!r}'}, 400)
                return
            if action == 'patch':
                try:
                    out = run_git(repo, 'format-patch', '-1', '--stdout', rev)
                    self.send_json({'ok': True, 'patch': out, 'filename': f'{rev[:7]}.patch'})
                except RuntimeError as e:
                    self.send_json({'ok': False, 'error': str(e)})
                return
            cmds = {
                'tag': ['tag', name, rev], 'branch': ['branch', name, rev],
                'cherry-pick': ['cherry-pick', rev], 'revert': ['revert', '--no-edit', rev]}
            if action == 'reset':
                if body.get('mode') not in ('soft', 'mixed', 'hard'):
                    self.send_json({'ok': False, 'error': 'mode must be soft/mixed/hard'}, 400)
                    return
                cmds['reset'] = ['reset', f"--{body['mode']}", rev]
            if action not in cmds:
                self.send_json({'ok': False, 'error': f'unknown action: {action}'}, 400)
                return
            try:  # lightweight tag: never honour a global tag.gpgsign (gpg prompt would hang)
                run_git(repo, *(['-c', 'tag.gpgsign=false'] if action == 'tag' else []),
                        *cmds[action])
                self.send_json({'ok': True, 'message': f'{action} done'})
            except RuntimeError as e:
                self.send_json({'ok': False, 'error': str(e)})  # stay up: conflict etc.

    server = bind_server(Handler)
    url = f'http://127.0.0.1:{server.server_address[1]}/'
    print(f'git-webui-k: {repo} at {url}', flush=True)
    open_browser(url)
    threading.Thread(target=start_idle_watch, args=(server, lambda: last_ping),
                     daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Ctrl+C")
    return 0


if __name__ == '__main__':
    sys.exit(main())
