"""Checks that the README, docs/ and the agent skill stay linked up and in step with the code."""

import ast
import inspect
import json
import re
import tomllib
from pathlib import Path

import pytest
import typer
import yaml

import shopify_spy as spy
from shopify_spy import ScrapeOptions, StoreStatus, cli
from shopify_spy._config import Platform
from shopify_spy._flatten import COLUMNS
from tests import test_e2e_diagnosis as e2e

ROOT = Path(__file__).resolve().parent.parent
README = ROOT / "README.md"
DOCS = ROOT / "docs"
SKILL = ROOT / "skills" / "shopify-spy"
SKILL_PAGES = sorted(SKILL.rglob("*.md"))
PAGES = [README, *sorted(DOCS.glob("*.md")), *SKILL_PAGES]

# The README is the PyPI page, where relative links break, so it links to docs/ by URL,
# pinned to the release whose PyPI page shows it.
DOCS_URL = re.compile(
    r"https://github\.com/ndgigliotti/shopify-spy/blob/([^/]+)/docs/([^)#\s]+)(#[^)\s]*)?"
)
MD_LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
FENCE = re.compile(r"^```.*?^```", re.M | re.S)


def _version() -> str:
    return tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]


def _slug(heading: str) -> str:
    """GitHub's anchor for a heading."""
    text = re.sub(r"[^\w\- ]", "", heading.strip().lower())
    return text.replace(" ", "-")


def _anchors(page: Path) -> set[str]:
    text = FENCE.sub("", page.read_text(encoding="utf-8"))
    return {_slug(m) for m in re.findall(r"^#+ (.+)$", text, re.M)}


def _links(page: Path) -> list[str]:
    return MD_LINK.findall(FENCE.sub("", page.read_text(encoding="utf-8")))


def test_readme_docs_links_name_the_current_version():
    tags = {m.group(1) for m in DOCS_URL.finditer(README.read_text(encoding="utf-8"))}
    assert tags == {f"v{_version()}"}


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.relative_to(ROOT).as_posix())
def test_links_resolve(page):
    assert not [link for link in _links(page) if _link_broken(page, link)]


def _link_broken(page: Path, link: str) -> bool:
    if m := DOCS_URL.fullmatch(link):
        target, anchor = DOCS / m.group(2), (m.group(3) or "")[1:]
    elif link.startswith(("http://", "https://", "mailto:")):
        return False
    else:
        path, _, anchor = link.partition("#")
        target = (page.parent / path) if path else page
        # The installed skill is this directory alone, so it can't link outside it
        if page.is_relative_to(SKILL) and not target.resolve().is_relative_to(SKILL):
            return True
    return not target.is_file() or bool(anchor and anchor not in _anchors(target))


@pytest.mark.parametrize(
    "text",
    [cli.DOCS_EPILOG, spy.scrape.__doc__, spy.scrape_async.__doc__],
    ids=["cli", "scrape", "scrape_async"],
)
def test_help_links_name_installed_docs(text):
    links = list(DOCS_URL.finditer(text))
    assert links
    for m in links:
        assert m.group(1) == f"v{_version()}"
        assert (DOCS / m.group(2)).is_file()


def test_scrape_doc_names_every_platform():
    # Lowercase quoted platform lists, which a case-sensitive grep for stale
    # three-platform text misses
    doc = spy.scrape.__doc__
    assert doc.count('"generic"') >= 2
    assert "GenericProductItem" in doc
    assert doc.count('"squarespace"') >= 2
    assert "SquarespaceProductItem" in doc
    assert doc.count('"prestashop"') >= 2
    assert "PrestaShopProductItem" in doc
    assert doc.count('"wix"') >= 2
    assert "WixProductItem" in doc
    assert '"woocommerce" or "magento"' not in doc


def test_platforms_page_covers_every_platform():
    text = (DOCS / "platforms.md").read_text(encoding="utf-8")
    sections = {_slug(h) for h in re.findall(r"^## (.+)$", text, re.M)}
    rows = set(re.findall(r"^\| `(\w+)` \|", text, re.M))
    for platform in Platform:
        assert platform.value in sections, f"no section for {platform.value}"
        assert platform.value in rows, f"no table row for {platform.value}"


def test_troubleshooting_covers_every_status():
    text = (DOCS / "troubleshooting.md").read_text(encoding="utf-8")
    missing = [s for s in [*StoreStatus, "invalid_url"] if f"| `{s}` |" not in text]
    assert not missing


def test_site_owner_examples_match_the_e2e_tests():
    """Each robots.txt example on the site-owners page is one the e2e tests serve."""
    blocks = re.findall(r"^```\n(.*?)^```", (DOCS / "site-owners.md").read_text(), re.M | re.S)
    examples = [
        e2e.SITE_OWNER_BLOCK_ALL,
        e2e.SITE_OWNER_BLOCK_PATH,
        e2e.SITE_OWNER_CRAWL_DELAY.format(10),
    ]
    assert blocks == examples


def test_cli_config_example_is_the_init_template(tmp_path):
    from shopify_spy._config import DEFAULT_CONFIG_YAML, load_config_from_file

    text = (DOCS / "cli.md").read_text(encoding="utf-8")
    example = re.search(r"```yaml\n# shopify-spy\.yaml\n(.*?)```", text, re.S).group(1)
    assert example == DEFAULT_CONFIG_YAML.split("\n\n", 1)[1]
    # And with every commented-out setting turned on, it still validates
    path = tmp_path / "config.yaml"
    path.write_text(re.sub(r"^(\s*)# (\w+:)", r"\1\2", example, flags=re.M), encoding="utf-8")
    load_config_from_file(path)


# Flags of other tools that skill pages show: uv run --with, uvx --from,
# gh skill install --agent/--scope/--pin, npx skills add --skill
FOREIGN_FLAGS = {"--with", "--from", "--agent", "--scope", "--pin", "--skill"}
SKILL_FILES = [
    "SKILL.md",
    "references/cli.md",
    "references/failures.md",
    "references/items.md",
    "references/library.md",
]
PYTHON_BLOCK = re.compile(r"^```python\n(.*?)^```", re.M | re.S)
# An inline `name=...` code span in prose, as in `max_items_per_store=N`
INLINE_KWARG = re.compile(r"`([a-z_][a-z0-9_]*)=[^`]*`")
OPTION_NAMES = set(ScrapeOptions.model_fields) - {"fetcher_factory"}


def _skill_text(name: str = "SKILL.md") -> str:
    return (SKILL / name).read_text(encoding="utf-8")


def _skill_frontmatter() -> tuple[dict, str]:
    _, front, body = _skill_text().split("---\n", 2)
    return yaml.safe_load(front), body


def _sections(text: str) -> dict[str, str]:
    """Each `## ` heading's slug, mapped to the text under it."""
    parts = re.split(r"^## (.+)$", FENCE.sub("", text), flags=re.M)
    return {_slug(h): body for h, body in zip(parts[1::2], parts[2::2], strict=True)}


def _cli_flags() -> set[str]:
    flags = set(cli.CONTEXT_SETTINGS["help_option_names"])
    commands = [typer.main.get_command(cli.app)]
    while commands:
        command = commands.pop()
        for param in command.params:
            flags.update(param.opts, param.secondary_opts)
        # Not isinstance(click.Group): Typer 0.27 vendors Click as typer._click
        commands.extend(getattr(command, "commands", {}).values())
    return {f for f in flags if f.startswith("--")}


def test_skill_frontmatter():
    files = sorted(p.relative_to(SKILL).as_posix() for p in SKILL.rglob("*") if p.is_file())
    assert files == SKILL_FILES
    meta, body = _skill_frontmatter()
    # The fields https://agentskills.io/specification allows
    assert set(meta) <= {
        "name",
        "description",
        "license",
        "compatibility",
        "metadata",
        "allowed-tools",
    }
    assert re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", meta["name"])
    assert len(meta["name"]) <= 64
    assert meta["name"] == SKILL.name
    assert 1 <= len(meta["description"]) <= 1024
    assert len(meta.get("compatibility", "")) <= 500
    assert all(isinstance(v, str) for v in meta["metadata"].values())
    assert meta["metadata"]["version"] == _version()
    assert len(body.splitlines()) < 500


def test_skill_docs_links_name_the_current_version():
    tags = {m.group(1) for page in SKILL_PAGES for m in DOCS_URL.finditer(page.read_text())}
    assert tags == {f"v{_version()}"}


def test_install_pins_match():
    texts = [p.read_text(encoding="utf-8") for p in [README, *DOCS.glob("*.md"), *SKILL_PAGES]]
    pins = {
        pin
        for text in [*texts, cli.LIBRARY_EPILOG]
        for pin in re.findall(r"shopify-spy>=(\d+\.\d+)", text)
    }
    assert len(pins) == 1, pins


def test_plugin_marketplace():
    # Pinned to the release tag, like the README's links, so the plugin serves the released
    # skill rather than master's.
    market = json.loads((ROOT / ".claude-plugin" / "marketplace.json").read_text())
    assert market["name"] == "shopify-spy"
    assert "email" not in market["owner"]
    [plugin] = market["plugins"]
    assert plugin["name"] == "shopify-spy"
    assert plugin["source"] == {
        "source": "github",
        "repo": "ndgigliotti/shopify-spy",
        "ref": f"v{_version()}",
    }


# The skill's repo-route install refs: npx's OWNER/REPO@REF, and gh's two pin forms from
# `gh skill install --help` (<skill>@<version> and --pin), neither of which names the repo
# with an @.
NPX_REF = re.compile(r"ndgigliotti/shopify-spy@(v[\w.]+)")
GH_REFS = [
    re.compile(r"gh skill install ndgigliotti/shopify-spy shopify-spy@(v[\w.]+)"),
    re.compile(r"gh skill install [^\n]*--pin (v[\w.]+)"),
]


def test_skill_install_refs_name_the_current_version():
    # Pinned like the README's links: an unpinned npx clones master, whose skill may
    # describe unreleased behavior.
    pages = [README, *DOCS.glob("*.md"), *SKILL_PAGES]
    texts = {p: p.read_text(encoding="utf-8") for p in pages}
    refs = {ref for text in texts.values() for ref in NPX_REF.findall(text)}
    refs |= {ref for text in texts.values() for gh in GH_REFS for ref in gh.findall(text)}
    assert refs == {f"v{_version()}"}
    install = texts[DOCS / "install.md"]
    assert NPX_REF.search(install)
    assert any(gh.search(install) for gh in GH_REFS)
    # Without --skill, the skills CLI also offers the repo's own .claude/skills/release
    npx_lines = [
        line
        for text in texts.values()
        for block in FENCE.findall(text)
        for line in block.splitlines()
        if "npx skills add" in line
    ]
    assert npx_lines
    assert all("--skill shopify-spy" in line for line in npx_lines), npx_lines


@pytest.mark.parametrize("name", SKILL_FILES)
def test_skill_flags_exist(name):
    unknown = (
        set(re.findall(r"--[a-z][a-z0-9-]*", _skill_text(name))) - _cli_flags() - FOREIGN_FLAGS
    )
    assert not unknown


@pytest.mark.parametrize("name", SKILL_FILES)
def test_skill_python_examples(name):
    text = _skill_text(name)
    problems = [
        problem
        for block in PYTHON_BLOCK.findall(text)
        for node in ast.walk(ast.parse(block))
        for problem in _example_problems(node)
    ]
    params = OPTION_NAMES | {
        param
        for attr in spy.__all__
        if inspect.isfunction(obj := getattr(spy, attr))
        for param in inspect.signature(obj).parameters
    }
    params.discard("fetcher_factory")
    problems += [m for m in INLINE_KWARG.findall(FENCE.sub("", text)) if m not in params]
    assert not problems


def _example_problems(node: ast.AST) -> list[str]:
    """A spy.<name> outside __all__, an unknown scrape() option or an unknown status."""
    match node:
        case ast.Attribute(value=ast.Name(id="spy"), attr=attr) if attr not in spy.__all__:
            return [f"spy.{attr}"]
        case ast.Call(func=ast.Attribute(attr="scrape" | "scrape_async"), keywords=keywords):
            return [k.arg for k in keywords if k.arg and k.arg not in OPTION_NAMES]
        case ast.Compare(left=ast.Attribute(attr="status"), comparators=comparators):
            return [v for v in _string_constants(comparators) if v not in set(StoreStatus)]
    return []


def _string_constants(nodes: list[ast.expr]) -> list[str]:
    """The strings compared against: `x == "a"` or `x in ("a", "b")`."""
    values = []
    for node in nodes:
        values += node.elts if isinstance(node, ast.Tuple | ast.List | ast.Set) else [node]
    return [v.value for v in values if isinstance(v, ast.Constant) and isinstance(v.value, str)]


def test_skill_failures_cover_every_status():
    text = _skill_text("references/failures.md")
    table = re.search(r"^\| `code` \|.*\n\|[-|]+\|\n((?:\|.*\n)+)", text, re.M).group(1)
    codes = re.findall(r"^\| `(\w+)` \|", table, re.M)
    assert len(codes) == len(set(codes))
    assert set(codes) == {*StoreStatus, "invalid_url"}


def test_skill_unified_columns_exist():
    section = _sections(_skill_text("references/items.md"))["unified-schema"]
    names = {m for m in re.findall(r"`([^`]+)`", section) if re.fullmatch(r"[a-z_][a-z0-9_]*", m)}
    assert names
    assert names <= set(COLUMNS), names - set(COLUMNS)


def test_skill_names_every_platform():
    text = _skill_text()
    missing = [p.value for p in Platform if f"`{p.value}`" not in text]
    assert not missing
    # And says that leaving the platform out detects it, while naming one skips detection
    platforms = _sections(text)["platforms"]
    assert re.search(r"Leave `--platform` out", platforms)
    assert re.search(r"Naming one skips detection", platforms)
    sections = _sections(_skill_text("references/items.md"))
    for platform in Platform:
        if platform.value != "auto":
            assert platform.value in sections, f"no section for {platform.value}"
    assert "unified-schema" in sections
