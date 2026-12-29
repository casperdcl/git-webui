"""Browser-based git mergetool.

Usage:
  git-webui-merge LOCAL BASE REMOTE MERGED  # git mergetool
"""
import difflib
import html
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import unquote

from .util import (MONACO_VERSION, bind_server, ensure_monaco, guess_lang, load_settings, read,
                   save_settings)

HTML = '''<!doctype html><title>git-webui-merge</title><!-- # noqa: E501 -->
<meta charset=utf-8>
<style>[hidden]{display:none!important}:root{color-scheme:light dark}body{margin:0;font:14px system-ui;background:var(--bg,#fff);color:var(--fg,#111)}@media(prefers-color-scheme:dark){:root{--bg:#1e1e1e;--fg:#d4d4d4}}header{display:flex;gap:8px;padding:8px;align-items:center}
main{display:flex;flex-direction:column;height:calc(100vh - 52px)}
main>div{display:flex;flex-direction:column;border:1px solid #999;min-height:0}
main h2{margin:0;padding:4px 8px;font-size:12px;background:var(--pane,#eee)}@media(prefers-color-scheme:dark){:root{--pane:#2d2d2d}}
.ed{flex:1;min-height:0}.row{display:flex;flex-direction:column;flex:1;min-height:0}.row>div{display:flex;flex-direction:column;flex:1;min-height:0}
</style>
<header><b>git-webui-merge</b>
<button id=save>Save &amp; Exit</button><button id=exit>Exit without Saving</button>
<label>View <select id=opt-view><option value=side>Side by side</option><option value=inline>Inline</option></select></label>
<label><input type=checkbox id=opt-hide> Hide unchanged</label><label>Context <input type=number id=opt-context min=0 max=50 value=3></label>
<label><input type=checkbox id=opt-wrap> Wrap</label><label><input type=checkbox id=opt-minimap> Minimap</label>
<label><input type=checkbox id=opt-sticky> Sticky headers</label><label><input type=checkbox id=opt-fold checked> Folding</label>
<label><input type=checkbox id=opt-brackets checked> Brackets</label>
<label><input type=checkbox id=opt-lines checked> Linenums</label>
<label><input type=checkbox id=opt-resize checked> Resize panes</label><button id=save-settings>Save settings</button>
<span id=status></span></header>
<main>
<div class=row id=merge-panes>
<div><h2>LOCAL ↔ __FILENAME__</h2><div class=ed id=local-diff></div></div>
<div><h2>REMOTE ↔ __FILENAME__</h2><div class=ed id=remote-diff></div></div>
</div>
</main>
<script src="__MONACO_SRC__"></script>
<script>require.config({paths:{vs:'__MONACO_PATH__'}});
const TOKEN = '__TOKEN__';
require(['vs/editor/editor.main'], async () => {
  const scheme = window.matchMedia('(prefers-color-scheme: dark)');
  const applyTheme = () => monaco.editor.setTheme(scheme.matches ? 'vs-dark' : 'vs');
  applyTheme(); scheme.addEventListener('change', applyTheme);
  const lang = await (await fetch('/lang')).text();
  const get = async p => await (await fetch(p)).text();
const opts = {view: 'side', hide: false, context: 3, wrap: false, minimap: false,
    sticky: false, fold: true, brackets: true, lines: true, resize: true};
  const allEditors = [], diffEditors = [];
  const editorOpts = () => ({automaticLayout: true, wordWrap: opts.wrap ? 'on' : 'off',
    diffWordWrap: opts.wrap ? 'on' : 'inherit', minimap: {enabled: opts.minimap}, scrollbar: {vertical: opts.minimap ? 'hidden' : 'auto'},
    stickyScroll: {enabled: opts.sticky}, folding: opts.fold,
    bracketPairColorization: {enabled: opts.brackets}, lineNumbers: opts.lines ? 'on' : 'off',
    enableSplitViewResizing: opts.resize, quickSuggestions: {other: false, comments: false, strings: false},
    suggestions: {showStatusBar: false}});
  const saveSettings = async () => { await fetch('/settings', {method: 'POST', headers: {'X-Gitwebui-Token': TOKEN,
    'Content-Type': 'application/json'}, body: JSON.stringify(opts)}); };
  const BINDINGS = [];
  const bind = (id, key, parse = v => v) => { const el = document.getElementById(id); BINDINGS.push([el, key]);
    el.value = opts[key]; if (el.type === 'checkbox') el.checked = !!opts[key];
    el.onchange = () => { opts[key] = parse(el.type === 'checkbox' ? el.checked : el.value);
      applyOptions(); }; };
  const syncControls = () => { for (const [el, key] of BINDINGS) {
      el.value = opts[key]; if (el.type === 'checkbox') el.checked = !!opts[key]; }
    applyOptions(); };
  fetch('/settings').then(r => r.json()).then(s => { Object.assign(opts, s); syncControls(); }).catch(() => {});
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
       hideUnchangedRegions: {enabled: opts.hide, contextLineCount: opts.context,
         minimumLineCount: 10, revealLineCount: 10}});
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
      useInlineViewWhenSpaceIsLimited: opts.view === 'inline', hideUnchangedRegions: {enabled: opts.hide,
      contextLineCount: opts.context, minimumLineCount: 10, revealLineCount: 10}}); };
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
  document.getElementById('exit').onclick = async () => {
    await fetch('/exit', {method: 'POST', headers: {'X-Gitwebui-Token': TOKEN}}); window.close(); };
  setInterval(() => fetch('/ping'), 2000); // server exits once the tab closes
});</script>'''


def has_markers(text):
    # require a real marker block (open, separator, close), not a lone '=======' line
    kinds = [
        line[:7] for line in text.splitlines()
        if line[:7] in ('<<<<<<<', '=======', '>>>>>>>',
                        '|||||||') and (len(line) == 7 or line[7] in ' \t')]
    return any(
        kinds.index(open_) < kinds.index(sep) < kinds.index('>>>>>>>')
        for open_, sep in (('<<<<<<<', '======='), ('<<<<<<<', '|||||||'))
        if open_ in kinds and sep in kinds and '>>>>>>>' in kinds)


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
    last_ping = None  # idle-exit only after the page has pinged once
    saved = False
    token = secrets.token_urlsafe(16)
    vs_dir = ensure_monaco()
    if vs_dir:  # serve Monaco from the local cache; CDN only if the download failed
        monaco_src, monaco_path = '/vs/loader.js', '/vs'
    else:
        monaco_src = (f'https://cdn.jsdelivr.net/npm/monaco-editor@{MONACO_VERSION}'
                      '/min/vs/loader.js')
        monaco_path = f'https://cdn.jsdelivr.net/npm/monaco-editor@{MONACO_VERSION}/min/vs'

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send_bytes(self, data, content_type, status=200):
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def send_text(self, body, status=200):
            data = body.encode() if isinstance(body, str) else body
            self.send_bytes(data, 'text/plain; charset=utf-8', status)

        def do_GET(self):
            nonlocal last_ping
            if self.path == '/settings':
                self.send_text(json.dumps(load_settings('gitwebui-merge')))
            elif self.path == '/':
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.end_headers()
                self.wfile.write(
                    HTML.replace('__TOKEN__', token).replace('__MONACO_SRC__', monaco_src).replace(
                        '__MONACO_PATH__',
                        monaco_path).replace('__FILENAME__',
                                             html.escape(paths['merged'].name)).encode())
            elif self.path.startswith('/file/') and self.path[6:] in texts:
                self.send_text(texts[self.path[6:]])
            elif vs_dir and self.path.startswith('/vs/'):
                target = (vs_dir / unquote(self.path[4:])).resolve()
                if target.is_relative_to(vs_dir) and target.is_file():
                    types = {
                        '.js': 'text/javascript', '.css': 'text/css', '.ttf': 'font/ttf',
                        '.wasm': 'application/wasm'}
                    self.send_bytes(target.read_bytes(),
                                    types.get(target.suffix, 'application/octet-stream'))
                else:
                    self.send_text('not found', 404)
            elif self.path == '/lang':
                self.send_text(lang)
            elif self.path == '/ping':
                last_ping = time.time()
                self.send_text('ok')
            else:
                self.send_text('not found', 404)

        def do_POST(self):
            nonlocal saved
            if self.headers.get('X-Gitwebui-Token') != token:
                self.send_text('forbidden', 403)
                return
            if self.path == '/settings':
                try:
                    save_settings('gitwebui-merge',
                                  json.loads(self.rfile.read(int(self.headers['Content-Length']))))
                except (KeyError, ValueError, TypeError):
                    self.send_text('bad request', 400)
                    return
                self.send_text('ok')
                return
            if self.path == '/save':
                try:
                    length = int(self.headers['Content-Length'])
                    if length < 0:
                        raise ValueError
                except (KeyError, TypeError, ValueError):
                    self.send_text('bad request', 400)
                    return
                body = self.rfile.read(length)
                if len(body) != length:
                    self.send_text('bad request', 400)
                    return
                if has_markers(body.decode('utf-8', errors='replace')):
                    self.send_text('conflict markers remain', 409)  # keep server up for a fix
                    return
                target = paths['merged']
                tmp = None
                try:  # atomic: never leave a half-written merged file
                    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=target.name + '.',
                                               suffix='.tmp')
                    with os.fdopen(fd, 'wb') as fh:
                        fh.write(body)
                    os.replace(tmp, target)
                    tmp = None
                except OSError:
                    if tmp:
                        os.unlink(tmp)
                    self.send_text('save failed', 500)
                    return
                saved = True
                self.send_text('ok')
                threading.Thread(target=self.server.shutdown, daemon=True).start()
            elif self.path == '/exit':
                self.send_text('ok')
                threading.Thread(target=self.server.shutdown, daemon=True).start()
            else:
                self.send_text('not found', 404)

    server = bind_server(Handler)
    url = f'http://127.0.0.1:{server.server_address[1]}/'
    print(f'git-webui-merge: {anchor} — merge at {url}', flush=True)
    opener = next((w for n in ('termux-open', 'xdg-open', 'open') if (w := shutil.which(n))), None)
    if opener and not os.environ.get('GITWEBUI_NO_BROWSER'):
        subprocess.Popen([opener, url], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)  # nosec B603

    def idle_watch():
        started = time.time()
        while True:
            if last_ping is None and time.time() - started > 10:
                break  # page never loaded (browser fail/CDN offline?)
            if last_ping is not None and time.time() - last_ping >= 6:
                break  # tab closed
            time.sleep(1)
        server.shutdown()

    threading.Thread(target=idle_watch, daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Ctrl+C")
    return 0 if saved else 1


if __name__ == '__main__':
    sys.exit(main())
