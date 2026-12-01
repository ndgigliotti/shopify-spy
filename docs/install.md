# Installation

Shopify Spy needs Python 3.11 or later. Install it as a command-line tool, as a library in the environment your scripts run in, or both.

## As a command-line tool

[uv tool](https://docs.astral.sh/uv/) installs CLI tools in isolated environments, so they won't conflict with other Python projects:

```bash
uv tool install shopify-spy

# Or run it once without installing
uvx shopify-spy scrape --peek https://www.example.com
```

[pipx](https://pipx.pypa.io/) works the same way: `pipx install shopify-spy`.

Installing provides two identical commands, `spy` and `shopify-spy`; the docs use `spy`. With `uvx`, name the package: `uvx shopify-spy ...` or `uvx --from shopify-spy spy ...`. `uvx spy` would fetch an unrelated package named `spy`.

## As a library

To use it as a Python library (`import shopify_spy`), the package has to be in the environment the script runs in. A `pipx` or `uv tool` install only provides the command.

```bash
# In a project (this also installs the CLI)
uv add shopify-spy

# A one-off script, no project or virtual environment needed
uv run --with 'shopify-spy>=0.7' python script.py
```

A script can also declare the dependency itself ([inline script metadata](https://packaging.python.org/en/latest/specifications/inline-script-metadata/)), so `uv run script.py` works from any directory:

```python
# /// script
# dependencies = ["shopify-spy>=0.7"]
# ///
import shopify_spy as spy
```

### With pip

Without uv, install it into a virtual environment. While the environment is active, scripts can import it and the `spy` command works too.

```bash
python -m venv .venv
source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install shopify-spy
```

## Excel support

Excel output (`--format xlsx`, or an `.xlsx` path in the library) needs the `excel` extra:

```bash
uv tool install 'shopify-spy[excel]'
uv add 'shopify-spy[excel]'
pipx install 'shopify-spy[excel]'
pip install 'shopify-spy[excel]'
```

## Browser profiles

[Browser profiles](cli.md#browser-profiles) come from [curl_cffi](https://github.com/lexiforest/curl_cffi), a dependency that every install includes; no extra is needed. It bundles a compiled libcurl, built by its maintainers, that sends browsers' TLS handshakes. Its wheels cover Linux (glibc and musl), macOS and Windows on x86-64 and ARM64, among others. Where no wheel fits, the installer builds it from source, and if that fails, Shopify Spy can't be installed there: `--user-agent` also goes through curl_cffi.

## Nix

The repository is a flake. Its build runs the test suite.

```bash
# Run the CLI once
nix run github:ndgigliotti/shopify-spy -- scrape --peek https://www.example.com

# Install it into your profile, which adds spy and shopify-spy
nix profile add github:ndgigliotti/shopify-spy
spy scrape --peek https://www.example.com

# A shell whose Python can import shopify_spy
nix develop github:ndgigliotti/shopify-spy
```

The CLI and the dev shell include Excel support, so `--format xlsx` works without the `excel` extra. In your own flake, `overlays.default` adds `python3Packages.shopify-spy` (for every Python version) and a top-level `shopify-spy`. As in nixpkgs, the library package leaves Excel support out; add it with `python3.withPackages (ps: [ ps.shopify-spy ] ++ ps.shopify-spy.optional-dependencies.excel)`.

## Agent Skill

Shopify Spy has an [Agent Skill](https://agentskills.io/specification) that teaches coding agents how to use it: when to peek, write a script or dump a catalog, how to read each store's status, and how to stay polite. The skill ships from 0.7.0, the first release that carries it. Agents that read `.agents/skills/` (such as Codex, Cursor and GitHub Copilot) or `.claude/skills/` (Claude Code) load it when a task calls for it. There are four ways to install it; use one per project.

With [gh](https://cli.github.com/) 2.90 or later, where `gh skill` is a preview. `--agent` picks the agent whose directory it writes (non-interactively the default is `github-copilot`, which uses `.agents/skills/`), `--scope user` installs under the home directory, and `gh skill update` updates it later:

```bash
gh skill install ndgigliotti/shopify-spy shopify-spy@v0.7.0 --agent claude-code
```

With Node, through the [skills](https://github.com/vercel-labs/skills) CLI, which asks which agents to install for. `--skill shopify-spy` names the skill, so it doesn't also offer the repository's own release skill:

```bash
npx skills add ndgigliotti/shopify-spy@v0.7.0 --skill shopify-spy
```

In Claude Code, as a plugin. The marketplace pins the plugin to the release tag:

```text
/plugin marketplace add ndgigliotti/shopify-spy
/plugin install shopify-spy@shopify-spy
```

From the package, with no Node or gh needed. `spy skill install` copies the skill that matches the installed version to `./.agents/skills/shopify-spy/` and `./.claude/skills/shopify-spy/`, and `--global` writes them under the home directory instead (see [`skill`](cli.md#skill)):

```bash
spy skill install
uvx shopify-spy skill install    # without installing shopify-spy
```

The gh and npx lines are pinned to a release tag because the skill on `master` may describe behavior that no release has yet. An unpinned `npx skills add` clones `master`, and an unpinned `gh skill install` may fall back to it. When the package is upgraded, re-run the install so the skill matches.

Keep to one installer per project. `spy skill install` over an `npx skills add` install refreshes that copy in place (the skills CLI's link is kept), but the files then no longer match its `skills-lock.json`, so `npx skills check` reports local changes and exits 1 unless the versions match. `spy skill install` refuses any other symlink, file or directory at its targets; remove it to switch installers.
