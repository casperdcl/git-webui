# git-webui

## merge

Browser-based `git mergetool` & `difftool`.

Serves a [Monaco editor](https://microsoft.github.io/monaco-editor/) in the browser on `127.0.0.1` (no server, no build step). Monaco is downloaded once from npm into the user cache directory (`platformdirs.user_cache_dir`, e.g. `~/.cache/gitwebui/monaco` on Linux) and served locally; the CDN is only used if that download fails.

- **Features**:
  - diff highlighting
  - scroll sync
  - editable result
  - syntax highlighting
  - merge: BASE↔LOCAL & BASE↔REMOTE diff editors
  - diff: similar to [webdiff](https://pypi.org/project/webdiff/)

### Configuration

```sh
git config --global merge.tool git-webui-merge
git config --global mergetool.git-webui-merge.cmd 'git-webui-merge "$LOCAL" "$BASE" "$REMOTE" "$MERGED"'
git config --global mergetool.git-webui-merge.trustExitCode true

git config --global difftool.git-webui-merge.cmd 'git-webui-merge "$LOCAL" "$REMOTE"'
git config --global difftool.git-webui-merge.trustExitCode true
```

## Install

```sh
pip install git-webui
```

## Development

```sh
pre-commit install
pip install -e .
pytest
pre-commit run --all-files
```
