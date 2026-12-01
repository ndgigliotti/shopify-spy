"""Set the release version everywhere it is written by hand.

Usage: uv run --no-config python scripts/set_version.py X.Y.Z

Rewrites the project version in pyproject.toml and uv.lock, the docs links and
install refs that name the release tag (README, docs/, the Agent Skill, the plugin
marketplace), the skill's metadata.version, and the `shopify-spy>=X.Y` minimums
(including cli.LIBRARY_EPILOG). CHANGELOG.md is left alone: its heading is written by
hand. tests/test_docs.py checks every one of these against pyproject.toml.
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TAG = r"v\d+\.\d+\.\d+"


def _sub(text: str, pattern: str, repl: str, flags: int = 0) -> str:
    return re.sub(pattern, repl, text, flags=flags)


def _project(text: str, version: str) -> str:
    # The first version line, which is [project]'s; tool sections come after it
    return re.sub(r'^version = "[^"]*"', f'version = "{version}"', text, count=1, flags=re.M)


def _lock(text: str, version: str) -> str:
    return re.sub(
        r'(\[\[package\]\]\nname = "shopify-spy"\nversion = )"[^"]*"', rf'\1"{version}"', text
    )


def _refs(text: str, version: str) -> str:
    tag, minor = f"v{version}", ".".join(version.split(".")[:2])
    text = _sub(text, rf"(ndgigliotti/shopify-spy/blob/){TAG}/", rf"\g<1>{tag}/")
    text = _sub(text, rf"(shopify-spy@){TAG}\b", rf"\g<1>{tag}")
    text = _sub(text, rf"(--pin ){TAG}\b", rf"\g<1>{tag}")
    text = _sub(text, rf'("ref": "){TAG}"', rf'\g<1>{tag}"')
    text = _sub(text, r"(shopify-spy>=)\d+\.\d+\b", rf"\g<1>{minor}")
    return _sub(text, r'^(  version: )"[^"]*"', rf'\1"{version}"', re.M)


def main() -> None:
    if len(sys.argv) != 2 or not re.fullmatch(r"\d+\.\d+\.\d+", sys.argv[1]):
        sys.exit(__doc__)
    version = sys.argv[1]
    edits = {ROOT / "pyproject.toml": _project, ROOT / "uv.lock": _lock}
    pages = [
        ROOT / "README.md",
        *sorted((ROOT / "docs").glob("*.md")),
        *sorted((ROOT / "skills").rglob("*.md")),
        ROOT / ".claude-plugin" / "marketplace.json",
        ROOT / "shopify_spy" / "cli.py",
    ]
    edits.update(dict.fromkeys(pages, _refs))
    for path, edit in edits.items():
        text = path.read_text(encoding="utf-8")
        new = edit(text, version)
        if new != text:
            path.write_text(new, encoding="utf-8")
            print(path.relative_to(ROOT))


if __name__ == "__main__":
    main()
