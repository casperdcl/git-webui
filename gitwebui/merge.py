"""Browser-based git mergetool.

Usage:
  git-webui-merge LOCAL BASE REMOTE MERGED  # git mergetool
"""
import difflib
import html
import secrets
import sys
from pathlib import Path
from urllib.parse import urlparse

from .util import (EDITOR_OPTS_JS, EXIT_JS, HIDE_UNCHANGED_JS, MONACO_HEAD_JS, SETTINGS_CORE_JS,
                   THEME_JS, VIEW_CONTROLS_HTML, BaseHandler, ensure_monaco, guess_lang,
                   monaco_urls, read, read_body, run_server, serve_vs, write_atomic)

HTML = '''<!doctype html><title>git-webui-merge</title><!-- # noqa: E501 -->
<meta charset=utf-8>
<style>[hidden]{display:none!important}:root{color-scheme:light dark}body{margin:0;font:14px Ubuntu,system-ui;background:var(--bg,#fff);color:var(--fg,#111)}@media(prefers-color-scheme:dark){:root{--bg:#1e1e1e;--fg:#d4d4d4}}header{display:flex;gap:8px;padding:8px;align-items:center}
main{display:flex;flex-direction:column;height:calc(100vh - 52px)}
main>div{display:flex;flex-direction:column;border:1px solid #999;min-height:0}
main h2{margin:0;padding:4px 8px;font-size:12px;background:var(--pane,#eee)}@media(prefers-color-scheme:dark){:root{--pane:#2d2d2d}}
.ed{flex:1;min-height:0}.row{display:flex;flex-direction:column;flex:1;min-height:0}.row>div{display:flex;flex-direction:column;flex:1;min-height:0}
</style>
<header><b>git-webui-merge</b>
<button id=save>Save &amp; Exit</button><button id=exit>Exit without Saving</button>
__VIEW_CONTROLS_HTML__
<span id=status></span></header>
<main>
<div class=row id=merge-panes>
<div><h2>LOCAL ↔ __FILENAME__</h2><div class=ed id=local-diff></div></div>
<div><h2>REMOTE ↔ __FILENAME__</h2><div class=ed id=remote-diff></div></div>
</div>
</main>
<script src="__MONACO_SRC__"></script>
__MONACO_HEAD_JS__
require(['vs/editor/editor.main'], async () => {
__THEME_JS__
const opts = {view: 'side', hide: false, context: 3, wrap: false, minimap: false,
    sticky: false, fold: true, brackets: true, lines: true, resize: true};
  const allEditors = [], diffEditors = [];
__EDITOR_OPTS_JS__
  const saveSettings = async () => { await fetch('/settings', {method: 'POST', headers: {'X-Gitwebui-Token': TOKEN,
    'Content-Type': 'application/json'}, body: JSON.stringify(opts)}); };
__SETTINGS_CORE_JS__
  bind('opt-view', 'view'); bind('opt-hide', 'hide'); bind('opt-context', 'context', Number);
  bind('opt-wrap', 'wrap'); bind('opt-minimap', 'minimap'); bind('opt-sticky', 'sticky');
  bind('opt-fold', 'fold'); bind('opt-brackets', 'brackets'); bind('opt-lines', 'lines');
  bind('opt-resize', 'resize');
    document.getElementById('save-settings').onclick = saveSettings;
  const [b, l, r, m] = await Promise.all([get('/file/base'), get('/file/local'), get('/file/remote'), get('/file/merged')]);
  const NL = String.fromCharCode(10);
  // One shared worktree model: both DiffEditors edit the same text, so the two worktree panes are in sync by construction.
  const worktreeModel = monaco.editor.createModel(m, lang);
  const mkDiff = (id, orig) => {
    const e = monaco.editor.createDiffEditor(document.getElementById(id),
      {originalEditable: false, modifiedEditable: true, ...editorOpts(),
       renderSideBySide: opts.view === 'side', useInlineViewWhenSpaceIsLimited: opts.view === 'inline',
       __HIDE_UNCHANGED_JS__});
    e.setModel({original: monaco.editor.createModel(orig, lang), modified: worktreeModel});
    for (const sub of [e.getOriginalEditor(), e.getModifiedEditor()])
      sub.updateOptions({minimap: {enabled: opts.minimap}, scrollbar: {vertical: opts.minimap ? 'hidden' : 'auto'}, folding: opts.fold,
        bracketPairColorization: {enabled: opts.brackets},
        stickyScroll: {enabled: opts.sticky && !opts.hide}});
    allEditors.push(e); diffEditors.push(e); return e; };
  const localDiff = mkDiff('local-diff', l), remoteDiff = mkDiff('remote-diff', r);
  const applyOptions = () => {
    for (const e of allEditors) e.updateOptions(editorOpts());
    for (const e of diffEditors) e.updateOptions({renderSideBySide: opts.view === 'side',
      useInlineViewWhenSpaceIsLimited: opts.view === 'inline', __HIDE_UNCHANGED_JS__}); };
  // Sync scroll across all four sub-editors (each DiffEditor already syncs its own pair).
  let syncing = false;
  const subs = [localDiff, remoteDiff].flatMap(e => [e.getOriginalEditor(), e.getModifiedEditor()]);
  for (const from of subs) from.onDidScrollChange(() => {
    if (syncing) return; syncing = true;
    for (const to of subs) if (to !== from) to.setScrollTop(from.getScrollTop());
    syncing = false; });
  document.getElementById('save').onclick = async e => {
    e.target.disabled = true;
    const res = await fetch('/save', {method: 'POST', headers: {'X-Gitwebui-Token': TOKEN}, body: worktreeModel.getValue()});
    document.getElementById('status').textContent = res.ok ? 'Saved — closing…'
      : res.status === 409 ? 'Conflict markers remain — fix and save again' : 'Save failed';
    if (res.ok) setTimeout(() => window.close(), 300); else e.target.disabled = false;
  };
__EXIT_JS__
  setInterval(() => fetch('/ping'), 2000); // server exits once the tab closes
});</script>'''


def has_markers(text):
    # require a real marker block (open, separator, close) in order, not a lone '=======' line
    state = 0  # 0: none, 1: open seen, 2: separator seen
    for line in text.splitlines():
        if line[:7] not in ('<<<<<<<', '=======', '>>>>>>>',
                            '|||||||') or (len(line) != 7 and line[7] not in ' \t'):
            continue
        if line[:7] == '<<<<<<<':
            state = 1
        elif line[:7] in ('=======', '|||||||') and state == 1:
            state = 2
        elif line[:7] == '>>>>>>>':
            if state == 2:
                return True
            state = 0
    return False


def auto_merge(base, local, remote):
    """3-way merge; conflicts fallback to base"""
    bl, ll, rl = (t.splitlines(keepends=True) for t in (base, local, remote))
    ops = [
        difflib.SequenceMatcher(a=bl, b=other, autojunk=False).get_opcodes() for other in (ll, rl)]
    sides = [ll, rl]
    cur = [0, 0]  # opcode index per side; both sides stay aligned on the same base position
    pos = [0, 0]  # other-side line index per side
    out, i = [], 0
    while i < len(bl) or any(cur[s] < len(ops[s]) and ops[s][cur[s]][0] != 'equal'
                             for s in (0, 1)):
        cur_ops = [ops[s][cur[s]] if cur[s] < len(ops[s]) else None for s in (0, 1)]
        edits = [s for s in (0, 1) if cur_ops[s] and cur_ops[s][0] != 'equal']
        if not edits:  # both sides equal here: emit one unchanged base line
            out.append(bl[i])
            i += 1
            for s in (0, 1):
                pos[s] += 1
                if pos[s] == cur_ops[s][4]:
                    cur[s] += 1
            continue
        if len(edits) == 1:  # only one side changed this base range: take its replacement
            s, other = edits[0], 1 - edits[0]
            _, lo, hi, olo, ohi = cur_ops[s]
            out.extend(sides[s][olo:ohi])
            i, pos[s] = hi, ohi
            cur[s] += 1
            if cur_ops[other]:  # other side is equal over the same base range: skip it too
                pos[other] += hi - lo
                if pos[other] == cur_ops[other][4]:
                    cur[other] += 1
            continue
        # both sides changed at i: take it only if identical; otherwise fall back to base
        _, lo, hi, olo, ohi = cur_ops[0]
        _, lo2, hi2, olo2, ohi2 = cur_ops[1]
        if lo == lo2 and hi == hi2 and sides[0][olo:ohi] == sides[1][olo2:ohi2]:
            out.extend(sides[0][olo:ohi])
            i = hi
        elif (hi == lo) != (
                hi2 == lo2):  # one side only inserts at i: emit it, then the other's edit
            ins, rep = (0, 1) if hi == lo else (1, 0)
            ranges = [(olo, ohi), (olo2, ohi2)]
            out.extend(sides[ins][slice(*ranges[ins])])
            out.extend(sides[rep][slice(*ranges[rep])])
            i = max(hi, hi2)
        else:
            out.extend(bl[i:max(hi, hi2)])
            i = max(hi, hi2)
        pos[0], pos[1] = ohi, ohi2
        cur[0] += 1
        cur[1] += 1
    return ''.join(out)


def main():
    if len(sys.argv) != 5:
        print(__doc__, file=sys.stderr)
        return 2
    paths = dict(zip(('local', 'base', 'remote', 'merged'), map(Path, sys.argv[1:])))
    try:
        texts = {name: read(p) for name, p in paths.items()}
    except ValueError as e:
        print(f'git-webui-merge: {e}', file=sys.stderr)
        return 2
    texts['merged'] = auto_merge(texts['base'], texts['local'], texts['remote'])
    lang = guess_lang(paths['merged'], texts['merged'])
    anchor = paths['merged']
    saved = False
    token = secrets.token_urlsafe(16)
    vs_dir = ensure_monaco()
    monaco_src, monaco_path = monaco_urls(vs_dir)

    class Handler(BaseHandler):
        def do_GET(self):
            if self.path == '/settings':
                self.handle_settings_get('gitwebui-merge')
            elif self.path == '/':
                self.send_page(
                    HTML, {
                        '__VIEW_CONTROLS_HTML__': VIEW_CONTROLS_HTML,
                        '__MONACO_HEAD_JS__': MONACO_HEAD_JS, '__THEME_JS__': THEME_JS,
                        '__EDITOR_OPTS_JS__': EDITOR_OPTS_JS,
                        '__SETTINGS_CORE_JS__': SETTINGS_CORE_JS,
                        '__HIDE_UNCHANGED_JS__': HIDE_UNCHANGED_JS, '__EXIT_JS__': EXIT_JS,
                        '__TOKEN__': token, '__MONACO_SRC__': monaco_src,
                        '__MONACO_PATH__': monaco_path, '__FILENAME__': html.escape(
                            paths['merged'].name), '__WORD_WRAP__': "opts.wrap ? 'on' : 'off'",
                        '__DIFF_WORD_WRAP__': "opts.wrap ? 'on' : 'inherit'",
                        '__FOLDING__': 'opts.fold', '__BRACKETS__': 'opts.brackets',
                        '__LINE_NUMBERS__': "opts.lines ? 'on' : 'off'",
                        '__HIDE_ENABLED__': 'opts.hide', '__EL__': 'document.getElementById(id)',
                        '__BIND_EXTRA__': '', '__SYNC_EXTRA__': '', '__FETCH_EXTRA__': ''})
            elif self.path.startswith('/file/') and self.path[6:] in texts:
                self.send_text(texts[self.path[6:]])
            elif (vs := serve_vs(vs_dir, urlparse(self.path).path)):
                self.send_bytes(*vs)
            elif self.path == '/lang':
                self.send_text(lang)
            elif self.path == '/ping':
                self.handle_ping()
            else:
                self.send_text('not found', 404)

        def do_POST(self):
            nonlocal saved
            if not self.require_token(token):
                return
            if self.path == '/settings':
                if self.handle_settings_post('gitwebui-merge'):
                    self.send_text('ok')
                return
            if self.path == '/save':
                try:
                    body = read_body(self)
                except (KeyError, TypeError, ValueError):
                    self.send_text('bad request', 400)
                    return
                if has_markers(body.decode('utf-8', errors='replace')):
                    self.send_text('conflict markers remain', 409)  # keep server up for a fix
                    return
                try:  # atomic: never leave a half-written merged file
                    write_atomic(paths['merged'], body)
                except OSError:
                    self.send_text('save failed', 500)
                    return
                saved = True
                self.send_text('ok')
                self.shutdown_server()
            elif self.path == '/exit':
                self.handle_exit()
            else:
                self.send_text('not found', 404)

    run_server(Handler, 'git-webui-merge: {anchor} — merge at {url}', anchor=anchor)
    return 0 if saved else 1


if __name__ == '__main__':
    sys.exit(main())
