# webmerge

Browser-based `git mergetool` & `difftool`.

A single Python script serves a [Monaco editor](https://microsoft.github.io/monaco-editor/) in the browser on `127.0.0.1` (no server, no build step). Monaco is downloaded once from npm into the user cache directory (`platformdirs.user_cache_dir`, e.g. `~/.cache/webmerge` on Linux) and served locally; the CDN is only used if that download fails.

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
