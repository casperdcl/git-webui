import json
import os
import queue
import re
import subprocess
import sys
import threading
import urllib.request
from contextlib import contextmanager

import pytest

GIT_ENV = {
    'GIT_AUTHOR_NAME': 'A U Thor', 'GIT_AUTHOR_EMAIL': 'a@x', 'GIT_COMMITTER_NAME': 'C O Mitter',
    'GIT_COMMITTER_EMAIL': 'c@x'}


@contextmanager
def _serve(module, args, env=None):
    proc = subprocess.Popen([sys.executable, '-m', module, *map(str, args)],
                            stdout=subprocess.PIPE, text=True,
                            env={**os.environ, 'GITWEBUI_NO_BROWSER': '1', **(env or {})})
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


def _token(url):
    return re.search(r"const TOKEN = '([^']+)'", _get(url, '/')).group(1)


def _get(url, path):
    return urllib.request.urlopen(url + path, timeout=5).read().decode()


@pytest.fixture
def serve_diff():
    def serve(*args):
        return _serve('gitwebui.diff', args)

    yield serve


@pytest.fixture
def serve_merge():
    def serve(*args):
        return _serve('gitwebui.merge', args)

    yield serve


@pytest.fixture
def serve_k():
    def serve(repo, *args):
        return _serve('gitwebui.k', [repo, *args], env=GIT_ENV)

    yield serve


@pytest.fixture
def make_files(tmp_path):
    def make(**texts):
        paths = {}
        for name, text in texts.items():
            paths[name] = tmp_path / f'{name}.txt'
            paths[name].write_text(text, newline='')
        return paths

    yield make


@pytest.fixture
def get():
    yield _get


@pytest.fixture
def post():
    def post(url, path, data=b'', token='bad'):
        if token == 'auto':
            token = _token(url)
        req = urllib.request.Request(url + path, data=data, method='POST',
                                     headers={'X-Gitwebui-Token': token})
        return urllib.request.urlopen(req, timeout=5).read().decode()

    yield post


@pytest.fixture
def post_action():
    def post_action(url, body, token='bad'):
        if token == 'auto':
            token = _token(url)
        req = urllib.request.Request(
            url + '/action', data=json.dumps(body).encode(), method='POST',
            headers={'X-Gitwebui-Token': token, 'Content-Type': 'application/json'})
        return urllib.request.urlopen(req, timeout=5).read().decode()

    yield post_action
