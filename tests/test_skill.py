"""Tests for spy skill install and spy skill show (#77)."""

import os
import shutil
import stat
import tomllib
from pathlib import Path

import pytest

from shopify_spy import _skill
from shopify_spy.cli import app

from .conftest import runner
from .test_cli_help import _assert_plain, _piped

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "skills" / "shopify-spy"

needs_symlinks = pytest.mark.skipif(
    not hasattr(os, "symlink") or os.name == "nt",
    reason="creating symlinks needs privileges on Windows",
)


def _tree(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _set_modes(root: Path, dir_mode: int, file_mode: int) -> None:
    for path in [root, *root.rglob("*")]:
        path.chmod(dir_mode if path.is_dir() else file_mode)


@pytest.fixture
def base(tmp_path, monkeypatch):
    """A project directory as the cwd, and an empty home directory beside it."""
    project = tmp_path.resolve() / "project"
    home = tmp_path.resolve() / "home"
    project.mkdir()
    home.mkdir()
    monkeypatch.chdir(project)
    monkeypatch.setattr(Path, "home", lambda: home)
    return project


@pytest.fixture
def read_only(request):
    """Make trees read-only (dirs 0555, files 0444); restore them so tmp_path can go."""
    roots: list[Path] = []

    def make(root: Path) -> Path:
        roots.append(root)
        _set_modes(root, 0o555, 0o444)
        return root

    yield make
    for root in roots:
        if root.exists():
            _set_modes(root, 0o755, 0o644)


def _targets(base: Path) -> list[Path]:
    return [
        base / ".agents" / "skills" / "shopify-spy",
        base / ".claude" / "skills" / "shopify-spy",
    ]


def _listings(base: Path) -> list[list[str]]:
    return [sorted(os.listdir(t.parent)) if t.parent.exists() else [] for t in _targets(base)]


def _staging(base: Path) -> list[Path]:
    return [p for t in _targets(base) if t.parent.exists() for p in t.parent.glob(".shopify-spy-*")]


def _install(*args: str):
    return runner.invoke(app, ["skill", "install", *args])


def _older_install(base: Path) -> list[dict[str, bytes]]:
    """Install, then mark each copy so a wrongly kept new copy is detectable."""
    assert _install().exit_code == 0
    for target in _targets(base):
        (target / "older.md").write_text("from an older install\n")
    return [_tree(t) for t in _targets(base)]


def test_install_writes_both_targets(base):
    result = _install()
    assert result.exit_code == 0, result.output
    for target in _targets(base):
        assert _tree(target) == _tree(SOURCE)
        assert str(target) in result.stdout
    assert _listings(base) == [["shopify-spy"], ["shopify-spy"]]


def test_install_global_writes_under_home(base):
    result = _install("--global")
    assert result.exit_code == 0, result.output
    for target in _targets(Path.home()):
        assert _tree(target) == _tree(SOURCE)
        assert str(target) in result.stdout
    assert os.listdir(base) == []


def test_reinstall_replaces_previous_install(base):
    _older_install(base)
    result = _install()
    assert result.exit_code == 0, result.output
    for target in _targets(base):
        assert _tree(target) == _tree(SOURCE)
    assert _listings(base) == [["shopify-spy"], ["shopify-spy"]]


def test_reinstall_from_read_only_source(base, tmp_path, monkeypatch, read_only):
    source = read_only(Path(shutil.copytree(SOURCE, tmp_path / "store" / "shopify-spy")))
    monkeypatch.setattr(_skill, "bundled_skill_dir", lambda: source)
    for _ in range(2):
        result = _install()
        assert result.exit_code == 0, result.output
    for target in _targets(base):
        assert _tree(target) == _tree(SOURCE)
        assert all(p.stat().st_mode & stat.S_IWUSR for p in [target, *target.rglob("*")])
    assert _listings(base) == [["shopify-spy"], ["shopify-spy"]]


def test_replaces_read_only_previous_install(base, read_only):
    _older_install(base)
    for target in _targets(base):
        read_only(target)
    result = _install()
    assert result.exit_code == 0, result.output
    for target in _targets(base):
        assert _tree(target) == _tree(SOURCE)
    assert _staging(base) == []


def _plain_file(target: Path) -> None:
    target.write_text("mine\n")


def _own_directory(target: Path) -> None:
    target.mkdir()
    (target / "notes.txt").write_text("mine\n")


def _other_skill(target: Path) -> None:
    target.mkdir()
    (target / "SKILL.md").write_text("---\nname: other-skill\ndescription: x\n---\n")


def _unreadable_frontmatter(target: Path) -> None:
    target.mkdir()
    (target / "SKILL.md").write_text("---\nname: [shopify-spy\n---\n")


@pytest.mark.parametrize("index", [0, 1], ids=["agents", "claude"])
@pytest.mark.parametrize(
    "make", [_plain_file, _own_directory, _other_skill, _unreadable_frontmatter]
)
def test_refuses_a_target_that_is_not_an_install(base, index, make):
    refused = _targets(base)[index]
    refused.parent.mkdir(parents=True)
    make(refused)
    before = _tree(refused) if refused.is_dir() else refused.read_bytes()
    result = _install()
    assert result.exit_code == 1
    assert str(refused) in result.stderr
    after = _tree(refused) if refused.is_dir() else refused.read_bytes()
    assert after == before
    other = _targets(base)[1 - index]
    assert not other.exists()
    assert _staging(base) == []


@needs_symlinks
def test_refuses_a_symlink_to_another_shopify_spy_directory(base, tmp_path):
    checkout = Path(shutil.copytree(SOURCE, tmp_path / "checkout" / "shopify-spy"))
    before = _tree(checkout)
    link = _targets(base)[1]
    link.parent.mkdir(parents=True)
    link.symlink_to(checkout, target_is_directory=True)
    result = _install()
    assert result.exit_code == 1
    assert str(link) in result.stderr
    assert "another installer may have left it" in result.stderr
    assert "Remove it" in result.stderr
    assert link.is_symlink() and _tree(checkout) == before
    assert not _targets(base)[0].exists()


@needs_symlinks
def test_parent_level_link_is_written_once(base):
    agents, claude = _targets(base)
    agents.parent.mkdir(parents=True)
    claude.parent.parent.mkdir()
    claude.parent.symlink_to(Path("..") / ".agents" / "skills", target_is_directory=True)
    result = _install()
    assert result.exit_code == 0, result.output
    assert result.stdout.count("Installed the shopify-spy skill") == 1
    assert "same directory" in result.stdout
    assert claude.parent.is_symlink()
    assert _tree(agents) == _tree(SOURCE)
    assert os.listdir(agents.parent) == ["shopify-spy"]


@needs_symlinks
def test_agents_link_to_claude_is_reported_as_the_alias(base):
    agents, claude = _targets(base)
    _older_install(base)
    shutil.rmtree(agents)
    agents.symlink_to(Path("..") / ".." / ".claude" / "skills" / "shopify-spy", True)
    result = _install()
    assert result.exit_code == 0, result.output
    stdout = " ".join(result.stdout.split())
    assert f"{agents} is the same directory as {claude}" in stdout
    assert agents.is_symlink()
    assert _tree(claude) == _tree(SOURCE)


@needs_symlinks
def test_agents_link_is_the_alias_when_home_is_a_link(tmp_path, monkeypatch):
    real_home = tmp_path.resolve() / "data-home"
    home = tmp_path.resolve() / "home"
    real_home.mkdir()
    home.symlink_to(real_home, target_is_directory=True)
    monkeypatch.setattr(Path, "home", lambda: home)
    agents, claude = _targets(home)
    claude.parent.mkdir(parents=True)
    agents.parent.parent.mkdir()
    agents.parent.symlink_to(Path("..") / ".claude" / "skills", target_is_directory=True)
    result = _install("--global")
    assert result.exit_code == 0, result.output
    stdout = " ".join(result.stdout.split())
    assert f"{agents} is the same directory as" in stdout
    assert _tree(claude) == _tree(SOURCE)


@needs_symlinks
def test_per_skill_link_is_refreshed_and_kept(base):
    agents, claude = _targets(base)
    _older_install(base)
    shutil.rmtree(claude)
    claude.symlink_to(Path("..") / ".." / ".agents" / "skills" / "shopify-spy", True)
    result = _install()
    assert result.exit_code == 0, result.output
    assert result.stdout.count("Installed the shopify-spy skill") == 1
    assert "same directory" in result.stdout
    assert claude.is_symlink()
    assert _tree(agents) == _tree(SOURCE)
    assert _listings(base) == [["shopify-spy"], ["shopify-spy"]]


def test_show_prints_skill_md_byte_for_byte():
    result = runner.invoke(app, ["skill", "show"])
    assert result.exit_code == 0
    assert result.stdout_bytes == (_skill.bundled_skill_dir() / "SKILL.md").read_bytes()


def test_skill_without_subcommand_prints_help():
    result = runner.invoke(app, ["skill"])
    assert "Usage:" in result.output
    assert "install" in result.output and "show" in result.output


@pytest.mark.parametrize("args", [["skill", "--help"], ["skill", "install", "--help"]])
def test_piped_skill_help_is_plain(args):
    result = _piped(*args)
    assert result.returncode == 0, result.stderr
    _assert_plain(result.stdout)


def test_top_level_help_lists_skill():
    assert "skill" in _piped("--help").stdout


def test_bundled_skill_dir_prefers_the_wheel_copy(tmp_path):
    package = tmp_path / "site-packages" / "shopify_spy"
    wheel_copy = package / "_skill" / "shopify-spy"
    wheel_copy.mkdir(parents=True)
    (wheel_copy / "SKILL.md").write_text("---\nname: shopify-spy\n---\n")
    assert _skill.bundled_skill_dir(package) == wheel_copy


def test_bundled_skill_dir_falls_back_to_the_checkout():
    assert _skill.bundled_skill_dir() == SOURCE


def test_wheel_carries_the_skill_where_bundled_skill_dir_looks():
    # The other tests resolve the checkout fallback, so a broken mapping would pass
    # them all and ship a wheel without the skill; the destination is the first
    # candidate test_bundled_skill_dir_prefers_the_wheel_copy checks
    build = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["hatch"]["build"]
    force_include = build["targets"]["wheel"]["force-include"]
    package = ROOT / "shopify_spy"
    assert {(ROOT / src).resolve(): ROOT / dest for src, dest in force_include.items()} == {
        SOURCE: package / "_skill" / "shopify-spy"
    }


def test_bundled_skill_dir_missing(tmp_path):
    with pytest.raises(FileNotFoundError, match="SKILL.md"):
        _skill.bundled_skill_dir(tmp_path / "shopify_spy")


# Failure paths: os.rename, shutil.copytree and shutil.rmtree fail on a chosen call


def _fail_rename(monkeypatch, *failing, error: BaseException | None = None):
    """Make ``os.rename(src, dst)`` raise for each ``(src, dst)`` pair, where a pair's
    ``None`` matches any path and a str matches the path's name."""
    real_rename = os.rename

    def matches(want, path) -> bool:
        return (
            want is None
            or Path(path) == want
            or (isinstance(want, str) and Path(path).name == want)
        )

    def rename(src, dst):
        if any(matches(s, src) and matches(d, dst) for s, d in failing):
            raise error or OSError(13, "Permission denied (test)", str(dst))
        real_rename(src, dst)

    monkeypatch.setattr(os, "rename", rename)


def _first_old_move(base):
    return (_targets(base)[0], "old")


def _first_new_rename(base):
    return ("new", _targets(base)[0])


def _second_new_rename(base):
    return ("new", _targets(base)[1])


@pytest.mark.parametrize("older", [True, False], ids=["older-install", "fresh"])
@pytest.mark.parametrize("step", [_first_old_move, _first_new_rename, _second_new_rename])
def test_rename_failure_leaves_every_target_as_it_was(base, monkeypatch, older, step):
    if step is _first_old_move and not older:
        pytest.skip("a fresh project has no old install to move")
    if older:
        before = _older_install(base)
    else:
        before = [{}, {}]
        for target in _targets(base):
            target.parent.mkdir(parents=True)
    listings = _listings(base)
    _fail_rename(monkeypatch, step(base))
    result = _install()
    assert result.exit_code == 1
    failed = _targets(base)[1 if step is _second_new_rename else 0]
    assert f"Could not install the skill to {failed}" in result.stderr
    assert "No install was changed" in result.stderr
    assert [_tree(t) if t.exists() else {} for t in _targets(base)] == before
    assert _listings(base) == listings


def test_failed_undo_names_what_each_target_holds(base, monkeypatch):
    _older_install(base)
    agents, claude = _targets(base)
    _fail_rename(monkeypatch, _second_new_rename(base), (agents, "new"))
    result = _install()
    assert result.exit_code == 1
    message = " ".join(result.stderr.split())
    assert f"Undoing the install at {agents} also failed" in message
    assert f"{agents} now holds the new copy" in message
    assert f"{claude} now holds the previous copy" in message
    [tmp] = agents.parent.glob(".shopify-spy-*")
    assert (tmp / "old" / "older.md").exists()
    assert f"is in {tmp / 'old'}" in message
    assert _tree(agents) == _tree(SOURCE)


def test_interrupt_between_renames_restores_the_previous_install(base, monkeypatch):
    before = _older_install(base)
    _fail_rename(monkeypatch, _first_new_rename(base), error=KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        _skill.install(base)
    assert [_tree(t) for t in _targets(base)] == before
    assert _staging(base) == []


@pytest.mark.parametrize("older", [True, False], ids=["older-install", "fresh"])
def test_staging_failure_changes_nothing(base, monkeypatch, older):
    before = _older_install(base) if older else [{}, {}]
    listings = _listings(base)
    claude_parent = _targets(base)[1].parent
    real_copytree = shutil.copytree

    def copytree(src, dst, *args, **kwargs):
        if Path(dst).parent.parent == claude_parent:
            raise OSError(28, "No space left on device (test)", str(dst))
        return real_copytree(src, dst, *args, **kwargs)

    monkeypatch.setattr(shutil, "copytree", copytree)
    result = _install()
    assert result.exit_code == 1
    assert str(_targets(base)[1]) in result.stderr
    assert [_tree(t) if t.exists() else {} for t in _targets(base)] == before
    assert _staging(base) == []
    if older:
        assert _listings(base) == listings
    else:
        left = sorted(p.relative_to(base).as_posix() for p in base.rglob("*"))
        assert left == [".agents", ".agents/skills", ".claude", ".claude/skills"]


def test_cleanup_failure_warns_and_succeeds(base, monkeypatch):
    _older_install(base)

    def rmtree(path, *args, **kwargs):
        raise OSError(16, "Device or resource busy (test)", str(path))

    monkeypatch.setattr(shutil, "rmtree", rmtree)
    result = _install()
    assert result.exit_code == 0, result.output
    for target in _targets(base):
        assert _tree(target) == _tree(SOURCE)
    leftovers = _staging(base)
    assert len(leftovers) == 2
    stderr = " ".join(result.stderr.split())
    for leftover in leftovers:
        assert str(leftover) in stderr


def test_cleanup_retries_a_read_only_entry(tmp_path, read_only):
    tree = tmp_path / ".shopify-spy-x"
    (tree / "old" / "references").mkdir(parents=True)
    (tree / "old" / "references" / "cli.md").write_text("x")
    read_only(tree)
    _skill._remove_tree(tree)
    assert not tree.exists()


def test_skill_name_reads_frontmatter(tmp_path):
    assert _skill._skill_name(SOURCE) == "shopify-spy"
    (tmp_path / "SKILL.md").write_text("no frontmatter\n")
    assert _skill._skill_name(tmp_path) is None
    assert _skill._skill_name(tmp_path / "missing") is None
