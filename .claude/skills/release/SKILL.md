---
name: release
description: Publish a shopify-spy release from master to PyPI and GitHub (version check, tag, CI build, smoke test, trusted publishing, GitHub release, nixpkgs follow-up). Use when asked to release, publish or cut a version, after the PRs going into it are merged.
---

# Release shopify-spy

A release ships what is already on master. It never starts from an open PR.

Confirm with the user before each step marked **(ask)**: they are public and can't
be undone.

## 1. Check master

- `git fetch origin`, then work on an up-to-date, clean `master` checkout.
- The latest CI run on master passed: `gh run list --branch master --limit 1`.
- The live-store tests pass from this machine: `uv run pytest -m integration`.
  CI doesn't run them, because Shopify rate-limits GitHub's runner IPs (429 on
  every run from 2026-11-14), whatever the code does. A `rate_limited` failure
  here means wait a few minutes and retry, not a bad build.
- The version is X.Y.Z everywhere it's written by hand. Set it with
  `uv run python scripts/set_version.py X.Y.Z`, which rewrites
  `pyproject.toml`, the project's line in `uv.lock`, the `blob/vX.Y.Z` docs links
  (README, `docs/`, the agent skill), the skill's `metadata.version`, the install
  refs (`npx skills add ...@vX.Y.Z`, `gh skill install ... --pin`), the plugin
  marketplace's `ref`, and the `shopify-spy>=X.Y` minimums (`LIBRARY_EPILOG` in
  `shopify_spy/cli.py` too). The links matter because the PyPI page and the
  installed skill open this release's docs; the minimum, so the
  `uv run --with` example installs a version with every platform and option the
  help describes. Between releases they name the latest published version, so
  the examples on master still resolve. `tests/test_docs.py` fails until they
  all match `pyproject.toml`.
- `CHANGELOG.md` starts with a `## X.Y.Z` section describing what's on master.
- X.Y.Z has no tag yet (`git tag -l vX.Y.Z`) and isn't on PyPI
  (`curl -s https://pypi.org/pypi/shopify-spy/X.Y.Z/json` is a 404).

If the version, the docs links or the CHANGELOG need updating, do it in a PR (master is protected):
the last commit of the release's PR, or a small PR of its own. Release once it's
merged and master's CI has passed.

## 2. Tag

- **(ask)** `git tag -a vX.Y.Z -m vX.Y.Z` on master's head, then
  `git push origin vX.Y.Z`. The tag starts the Publish workflow
  (`.github/workflows/publish.yml`): its build job checks the tag matches
  `pyproject.toml` and the tagged commit is on master, builds once and uploads the
  files as the `dist` artifact (their `sha256sum` is in the Build step's log); its
  publish job waits for approval in the `pypi` environment. Nothing is on PyPI
  until step 4, and the tag exists before anything is.

## 3. Test the artifacts

Test the files the workflow built; they are the ones it will publish, so never
rebuild them.

- Wait for the build job, then download its files outside the repo:
  `gh run download <run-id> -n dist -D <dir>` (`gh run list --workflow Publish
  --limit 1` gives the run). Record `sha256sum <dir>/*` and check it matches the
  build log.
- Install the wheel into a fresh venv, **with the working directory outside the
  repo** (0.1.0–0.2.2 shipped broken because a file in the checkout hid a packaging
  bug), and install the previous release from PyPI into another. Then, still outside
  the repo:
  - `shopify-spy --version` prints X.Y.Z, and
    `python -c "import importlib.metadata as m; print(m.version('shopify-spy'))"` does too.
  - `python scripts/contract_test.py OLD/bin/shopify-spy NEW/bin/shopify-spy REPORT`
    (path to the script in the checkout) runs both CLIs against loopback stores. It
    exits 1 when the new CLI misses an expected outcome, or on a difference no
    `--allow-diff REGEX` approves. Approve only the changes the CHANGELOG lists,
    and read the report's --help diff.
- No live store is involved in this step, so a failure here is a bad build: reject
  the pending deployment, delete the tag (`git push origin :vX.Y.Z` and
  `git tag -d vX.Y.Z`), fix master and start again. If the build job itself failed
  (a version mismatch, a commit not on master), there is no deployment to reject:
  delete the tag, fix it and tag again.

## 4. Publish

- **(ask)** Approve the publish job's deployment to `pypi`, on the run's page or with
  `gh api -X POST repos/ndgigliotti/shopify-spy/actions/runs/<run-id>/pending_deployments -F 'environment_ids[]=<id>' -f state=approved -f comment=<why>`
  (the id from `gh api repos/ndgigliotti/shopify-spy/environments --jq '.environments[] | select(.name=="pypi") | .id'`).
  It publishes through PyPI trusted publishing; there is no token to set.
- If the publish job fails, use **Re-run failed jobs** (`gh run rerun <run-id> --failed`),
  which reuses the tested artifact. **Re-run all jobs** rebuilds it, and would
  publish files step 3 never tested.
- Check PyPI has exactly these files: the `digests.sha256` of each file in
  `https://pypi.org/pypi/shopify-spy/X.Y.Z/json` matches step 3's `sha256sum`.
  Use the version-specific URL; `/pypi/shopify-spy/json` is cached and can lag
  a minute.
- **(ask)** GitHub release, no assets attached:
  `gh release create vX.Y.Z --verify-tag --title "vX.Y.Z - <short summary>" --notes-file <file>`,
  with the CHANGELOG's `## X.Y.Z` section as the notes. Titles follow earlier
  releases (`gh release list`).

## 5. Verify

- Install the release from PyPI in an empty directory outside the repo. The
  user's global uv config has a 7-day cooldown (`exclude-newer = "7 days"` in
  `~/.config/uv/uv.toml`), so exempt this package:
  `uvx --exclude-newer-package shopify-spy=false --refresh-package shopify-spy shopify-spy@X.Y.Z --version`
- `gh release view vX.Y.Z` shows the notes.
- Separately, check that the published release reaches a live store:
  `shopify-spy scrape --peek <a Shopify store>` prints one item. This tests store
  reachability, not the build (step 3 did that): a 429 or other store failure
  means retry later or pick another store.

Report the PyPI and GitHub release links now; step 6 can take days.

## 6. Nixpkgs

The nixpkgs package (`pkgs/development/python-modules/shopify-spy/default.nix`,
with a CLI wrapper in `pkgs/by-name/sh/shopify-spy/package.nix`) lists its
dependencies by hand. The nixpkgs update bot (r-ryantm) runs the default
`nix-update` script: it bumps only the version and hash, builds the package with
our tests, and opens a PR only if that build passes. A failed build leaves
nothing but its log. Bump PRs touch `python-modules`, so the maintainer merge bot
can't merge them; a nixpkgs committer has to.

- Diff the dependencies since the last release:
  `git diff vPREV vX.Y.Z -- pyproject.toml` (`dependencies`, optional
  dependencies, the test group, `[build-system]`, and extras on a dependency like
  `pkg[extra]`). A new top-level dependency or a raised bound fails nixpkgs'
  runtime-deps check; a new extra on an existing dependency isn't checked, so
  only our tests catch it.
- No changes: wait for the bot's PR
  (`gh pr list -R NixOS/nixpkgs --search shopify-spy`) and **(ask)** approve it
  as maintainer. If none appears within a few days, read the newest log under
  https://nixpkgs-update-logs.nixos.org/python3Packages.shopify-spy/
- Changes: open the bump PR yourself, following [nixpkgs.md](nixpkgs.md), which
  has the steps and every nixpkgs rule that applies. Under nixpkgs'
  automation/AI policy the user writes every sentence nixpkgs reads, so read it
  before starting. The PR merges when a committer reviews it. If the bot's PR for
  the same version is already open (an extra-only change can pass its build),
  don't approve it; **(ask)** the user to comment there, in their own words,
  linking yours so a committer closes it.
- Close any shopify-spy issue tracking a nixpkgs change (like #71) once its PR
  merges.

Report the nixpkgs PR link once there is one.
