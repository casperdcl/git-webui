# webmerge

Browser-based `git mergetool` & `difftool`.

A single Python script (stdlib-only) serves a [Monaco editor](https://microsoft.github.io/monaco-editor/) in the browser on `127.0.0.1` (no server, no build step).

- **Features**:
  - diff highlighting
  - scroll sync
  - editable result
  - syntax highlighting
  - merge: BASE↔LOCAL & BASE↔REMOTE diff editors
  - diff: similar to [webdiff](https://pypi.org/project/webdiff/)

## Install

```sh
pip install webmerge
```

## Configure git

```sh
git config --global merge.tool webmerge
git config --global mergetool.webmerge.cmd 'webmerge "$LOCAL" "$BASE" "$REMOTE" "$MERGED"'
git config --global mergetool.webmerge.trustExitCode true

git config --global difftool.webmerge.cmd 'webmerge "$LOCAL" "$REMOTE"'
git config --global difftool.webmerge.trustExitCode true
```

## Development

```sh
pre-commit install
pip install -e .
pytest
pre-commit run --all-files
```
