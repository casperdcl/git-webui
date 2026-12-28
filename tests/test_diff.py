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


@contextmanager
def serve(*args):
    proc = subprocess.Popen([sys.executable, '-m', 'gitwebui.diff', *map(str, args)],
                            stdout=subprocess.PIPE, text=True,
                            env={**os.environ, 'GITWEBUI_NO_BROWSER': '1'})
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


def post(url, path, data=b'', token='bad'):
    if token == 'auto':
        token = re.search(r"const TOKEN = '([^']+)'", get(url, '/')).group(1)
    req = urllib.request.Request(url + path, data=data, method='POST',
                                 headers={'X-Gitwebui-Token': token})
    return urllib.request.urlopen(req, timeout=5).read().decode()


def make_files(tmp_path, **texts):
    paths = {}
    for name, text in texts.items():
        paths[name] = tmp_path / f'{name}.txt'
        paths[name].write_text(text, newline='')
    return paths


def test_usage():
    assert subprocess.run([sys.executable, '-m', 'gitwebui.diff'],
                          capture_output=True).returncode == 2
    assert subprocess.run([sys.executable, '-m', 'gitwebui.diff', 'only-one'],
                          capture_output=True).returncode == 2
    assert subprocess.run([sys.executable, '-m', 'gitwebui.diff', 'a', 'b', 'c', 'd'],
                          capture_output=True).returncode == 2


def test_diff_mode(tmp_path):
    paths = make_files(tmp_path, old='old\n', new='new\n')
    with serve(paths['old'], paths['new']) as (proc, url):
        assert get(url, '/file/local') == 'old\n'
        assert get(url, '/file/remote') == 'new\n'
        assert get(url, '/lang') == 'plaintext'
        assert post(url, '/exit', token='auto') == 'ok'
    assert proc.wait(timeout=10) == 0  # plain exit is not a failure (difftool)
    assert paths['old'].read_text() == 'old\n'


def test_diff_save_both_sides(tmp_path):
    paths = make_files(tmp_path, old='old\n', new='new\n')
    with serve(paths['old'], paths['new']) as (proc, url):
        assert post(url, '/save',
                    json.dumps({'local': 'LEFT\n', 'remote': 'RIGHT\n'}).encode(),
                    token='auto') == 'ok'
    assert proc.wait(timeout=10) == 0
    assert paths['old'].read_text() == 'LEFT\n'
    assert paths['new'].read_text() == 'RIGHT\n'


def test_diff_save_bad_token(tmp_path):
    paths = make_files(tmp_path, old='old\n', new='new\n')
    with serve(paths['old'], paths['new']) as (proc, url):
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            post(url, '/save', json.dumps({'local': 'x', 'remote': 'y'}).encode(), token='bad')
        assert excinfo.value.code == 403
        excinfo.value.close()
        assert post(url, '/exit', token='auto') == 'ok'
    assert paths['new'].read_text() == 'new\n'


def test_missing_remote_is_empty(tmp_path):
    left = tmp_path / 'left.txt'
    left.write_text('left\n', newline='')
    with serve(left, tmp_path / 'absent.txt') as (proc, url):
        assert get(url, '/file/local') == 'left\n'
        assert get(url, '/file/remote') == ''
        assert post(url, '/exit', token='auto') == 'ok'


def make_dirs(tmp_path):
    left, right = tmp_path / 'left', tmp_path / 'right'
    (left / 'sub').mkdir(parents=True)
    (right / 'sub').mkdir(parents=True)
    (left / 'changed.txt').write_text('old\n', newline='')
    (right / 'changed.txt').write_text('new\n', newline='')
    (left / 'same.txt').write_text('same\n', newline='')
    (right / 'same.txt').write_text('same\n', newline='')
    (right / 'added.txt').write_text('added\n', newline='')
    (left / 'sub' / 'gone.txt').write_text('gone\n', newline='')
    (right / 'sub' / 'bin.dat').write_bytes(b'\x00\x01')  # binary: skipped
    (left / 'sub' / 'bin.dat').write_bytes(b'\x00\x02')
    return left, right


def test_dir_mode(tmp_path):
    left, right = make_dirs(tmp_path)
    with serve(left, right) as (proc, url):
        assert json.loads(get(url, '/files')) == [{'name': 'added.txt', 'status': 'added'},
                                                  {'name': 'changed.txt', 'status': 'modified'},
                                                  {'name': 'sub/gone.txt', 'status': 'deleted'}]
        assert get(url, '/file/local/changed.txt') == 'old\n'
        assert get(url, '/file/remote/changed.txt') == 'new\n'
        assert get(url, '/file/remote/added.txt') == 'added\n'
        assert get(url, '/file/local/added.txt') == ''  # missing side serves ''
        assert get(url, '/lang/changed.txt') == 'plaintext'
        assert get(url, '/lang') == 'plaintext'  # page fetches this before switching files
        with pytest.raises(
                urllib.error.HTTPError) as excinfo:  # malformed /file/ must 404, not crash
            get(url, '/file/')
        assert excinfo.value.code == 404
        excinfo.value.close()
        assert post(url, '/exit', token='auto') == 'ok'
    assert proc.wait(timeout=10) == 0


def test_dir_save_both_sides(tmp_path):
    left, right = make_dirs(tmp_path)
    with serve(left, right) as (proc, url):
        assert post(url, '/save',
                    json.dumps({'file': 'changed.txt', 'local': 'L\n', 'remote': 'R\n'}).encode(),
                    token='auto') == 'ok'
    assert proc.wait(timeout=10) == 0
    assert (left / 'changed.txt').read_text() == 'L\n'
    assert (right / 'changed.txt').read_text() == 'R\n'


def test_dir_save_keep_multiple_files(tmp_path):
    left, right = make_dirs(tmp_path)
    with serve(left, right) as (proc, url):
        assert 'id=save-keep' in get(url, '/')
        assert post(url, '/save-keep',
                    json.dumps({'file': 'changed.txt', 'local': 'L\n', 'remote': 'R\n'}).encode(),
                    token='auto') == 'ok'
        assert get(url, '/file/local/changed.txt') == 'L\n'  # server still up, saved text served
        assert post(url, '/save-keep',
                    json.dumps({'file': 'added.txt', 'local': 'A\n', 'remote': 'A2\n'}).encode(),
                    token='auto') == 'ok'
        assert post(url, '/exit', token='auto') == 'ok'
    assert proc.wait(timeout=10) == 0
    assert (left / 'changed.txt').read_text() == 'L\n'
    assert (right / 'changed.txt').read_text() == 'R\n'
    assert (left / 'added.txt').read_text() == 'A\n'  # created by save
    assert (right / 'added.txt').read_text() == 'A2\n'


def test_dir_save_unknown_file_rejected(tmp_path):
    left, right = make_dirs(tmp_path)
    with serve(left, right) as (proc, url):
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            post(url, '/save',
                 json.dumps({'file': 'same.txt', 'local': 'x', 'remote': 'y'}).encode(),
                 token='auto')
        assert excinfo.value.code == 400
        excinfo.value.close()
        assert post(url, '/exit', token='auto') == 'ok'
    assert (left / 'same.txt').read_text() == 'same\n'


def test_dir_no_diffs(tmp_path):
    left, right = tmp_path / 'left', tmp_path / 'right'
    left.mkdir()
    right.mkdir()
    (left / 'a.txt').write_text('x\n', newline='')
    (right / 'a.txt').write_text('x\n', newline='')
    assert subprocess.run([sys.executable, '-m', 'gitwebui.diff',
                           str(left), str(right)], capture_output=True).returncode == 2


def test_mixed_dir_and_file(tmp_path):
    d = tmp_path / 'd'
    d.mkdir()
    assert subprocess.run(
        [sys.executable, '-m', 'gitwebui.diff',
         str(d), str(tmp_path / 'f')], capture_output=True).returncode == 2


@pytest.mark.skipif(not shutil.which('node'), reason='node not available')
def test_inline_js_parses(tmp_path):
    paths = make_files(tmp_path, old='old\n', new='new\n')
    with serve(paths['old'], paths['new']) as (proc, url):
        script = re.findall(r'<script>(.*?)</script>', get(url, '/'), re.S)[-1]
        js = tmp_path / 'page.js'
        js.write_text(script, newline='')
        assert subprocess.run(['node', '--check', str(js)], capture_output=True).returncode == 0
        assert 'syncSubEditors' in get(url, '/')  # minimap/folding must reach sub-editors
        assert post(url, '/exit', token='auto') == 'ok'
