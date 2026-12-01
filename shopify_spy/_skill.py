"""Install the bundled agent skill into ``.agents/skills`` and ``.claude/skills``.

CLI layer: only ``cli.py`` imports this module.
"""

from __future__ import annotations

import os
import shutil
import stat
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

SKILL_NAME = "shopify-spy"
# A dot prefix keeps staging directories out of tools that list <skills dir>/*
STAGING_PREFIX = f".{SKILL_NAME}-"


class SkillInstallError(Exception):
    """The skill couldn't be installed; the message names the path and what it holds."""


@dataclass(frozen=True)
class Installed:
    """What ``install`` wrote.

    ``paths`` are the directories written. ``aliases`` maps a requested target to the
    written path it resolves to, when both targets are one directory. ``leftovers`` are
    staging directories that clean-up couldn't remove.
    """

    paths: list[Path]
    aliases: dict[Path, Path]
    leftovers: list[Path]


@dataclass
class _Slot:
    target: Path
    had_old: bool
    tmp: Path | None = None
    old_moved: bool = False
    swapped: bool = False
    undo_error: OSError | None = None


class _Failed(Exception):
    def __init__(self, slot: _Slot, error: OSError) -> None:
        super().__init__(str(error))
        self.slot = slot
        self.error = error


def bundled_skill_dir(package_dir: Path | None = None) -> Path:
    """The skill shipped with this package.

    A wheel carries it at ``shopify_spy/_skill/``; a dev checkout (and the Nix build's
    test run, where the wheel's copy isn't on the import path) has it at the repo's
    ``skills/``.
    """
    package_dir = package_dir or Path(__file__).parent
    candidates = [package_dir / "_skill" / SKILL_NAME, package_dir.parent / "skills" / SKILL_NAME]
    for candidate in candidates:
        if (candidate / "SKILL.md").is_file():
            return candidate
    raise FileNotFoundError(
        f"The bundled skill is missing: no SKILL.md in {' or '.join(map(str, candidates))}"
    )


def _skill_name(path: Path) -> str | None:
    """The frontmatter ``name`` of ``path/SKILL.md``, or None if it can't be read."""
    try:
        lines = (path / "SKILL.md").read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    fences = [i for i, line in enumerate(lines) if line.strip() == "---"]
    if len(fences) < 2 or fences[0] != 0:
        return None
    try:
        meta = yaml.safe_load("\n".join(lines[1 : fences[1]]))
    except yaml.YAMLError:
        return None
    name = meta.get("name") if isinstance(meta, dict) else None
    return name if isinstance(name, str) else None


def _real_location(target: Path) -> Path:
    # Resolving only the parent keeps the skill directory's own name, so a target
    # that doesn't exist yet still compares equal through a parent-level link
    return target.resolve() if target.is_symlink() else target.parent.resolve() / SKILL_NAME


def _check_symlink(link: Path, other: Path) -> None:
    """Accept a link to the other target, the layout ``npx skills add`` makes."""
    if not other.is_symlink() and link.resolve() == _real_location(other):
        return
    raise SkillInstallError(
        f"{link} is a symlink to {os.readlink(link)}, not a shopify-spy install; another "
        "installer may have left it. Remove it to let spy skill install manage this path."
    )


def _check_target(target: Path) -> bool:
    """Whether ``target`` holds a previous install; raise if it holds something else."""
    if not target.exists():
        return False
    if not target.is_dir():
        raise SkillInstallError(
            f"{target} exists and is not a directory; move it away to install the skill there."
        )
    if _skill_name(target) != SKILL_NAME:
        raise SkillInstallError(
            f"{target} exists and is not a shopify-spy skill install (no SKILL.md named "
            f"{SKILL_NAME}); move it away to install the skill there."
        )
    return True


def _plan(base: Path) -> tuple[list[_Slot], dict[Path, Path]]:
    """Check both targets under ``base`` before anything is written."""
    agents = base / ".agents" / "skills" / SKILL_NAME
    claude = base / ".claude" / "skills" / SKILL_NAME
    slots: list[_Slot] = []
    aliases: dict[Path, Path] = {}
    requested: dict[Path, Path] = {}
    # base itself may sit behind a link ($HOME on macOS), which both targets share
    real_base = base.resolve()
    for target, other in ((agents, claude), (claude, agents)):
        if target.is_symlink():
            _check_symlink(target, other)
        real = _real_location(target)
        if real in requested:
            # Report the path that goes through a link, whichever pass found it first
            linked = real != real_base / target.relative_to(base)
            aliases[target if linked else requested[real]] = real
            continue
        requested[real] = target
        slots.append(_Slot(real, had_old=_check_target(real)))
    return slots, aliases


def _add_user_write(root: Path) -> None:
    """Make every directory and file under ``root`` writable by its owner.

    ``copytree`` keeps directory modes, so a copy of a read-only source (the Nix store)
    couldn't be replaced or removed by the next install without this.
    """
    paths = [root]
    for dirpath, dirnames, filenames in os.walk(root):
        paths += [Path(dirpath, name) for name in dirnames + filenames]
    for path in paths:
        if not path.is_symlink():
            path.chmod(path.stat().st_mode | stat.S_IWUSR)


def _stage(source: Path, slots: list[_Slot]) -> None:
    for slot in slots:
        try:
            slot.target.parent.mkdir(parents=True, exist_ok=True)
            slot.tmp = Path(tempfile.mkdtemp(prefix=STAGING_PREFIX, dir=slot.target.parent))
            shutil.copytree(source, slot.tmp / "new", copy_function=shutil.copyfile)
            _add_user_write(slot.tmp / "new")
        except OSError as exc:
            raise _Failed(slot, exc) from exc


def _swap_one(slot: _Slot) -> None:
    assert slot.tmp is not None
    if slot.had_old:
        # Moving a directory to another parent needs it writable (to update ..), and
        # it was checked to be a shopify-spy install, so its modes are ours to change
        _add_user_write(slot.target)
        os.rename(slot.target, slot.tmp / "old")
        slot.old_moved = True
    os.rename(slot.tmp / "new", slot.target)
    slot.swapped = True


def _undo(slots: list[_Slot]) -> None:
    """Put back every target touched so far; record, don't raise, a step that fails."""
    for slot in reversed(slots):
        if slot.tmp is None:
            continue
        try:
            if slot.swapped:
                os.rename(slot.target, slot.tmp / "new")
                slot.swapped = False
            if slot.old_moved:
                os.rename(slot.tmp / "old", slot.target)
                slot.old_moved = False
        except OSError as exc:
            slot.undo_error = exc


def _swap(slots: list[_Slot]) -> None:
    # BaseException: a KeyboardInterrupt between the two renames must not leave a
    # target empty while clean-up deletes the previous copy
    try:
        for slot in slots:
            try:
                _swap_one(slot)
            except OSError as exc:
                raise _Failed(slot, exc) from exc
    except BaseException:
        _undo(slots)
        raise


def _retry_writable(func: Callable[..., Any], path: str, error: Any) -> None:
    """Make ``path`` and its parent owner-writable and retry once: removing an entry
    needs its parent writable."""
    exc = error if isinstance(error, BaseException) else error[1]
    if func not in (os.rmdir, os.unlink, os.remove):
        raise exc
    for writable in (path, os.path.dirname(path)):
        os.chmod(writable, os.stat(writable).st_mode | stat.S_IWUSR)
    func(path)


def _remove_tree(path: Path) -> None:
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_retry_writable)
    else:
        shutil.rmtree(path, onerror=_retry_writable)


def _clean_up(slots: list[_Slot], succeeded: bool) -> list[Path]:
    """Remove the staging directories; return the ones that couldn't be removed.

    After a failure, one still holding a previous copy that wasn't restored is kept,
    since it is the only copy left.
    """
    leftovers = []
    for slot in slots:
        if slot.tmp is None or (slot.old_moved and not succeeded):
            continue
        try:
            _remove_tree(slot.tmp)
        except OSError:
            leftovers.append(slot.tmp)
    return leftovers


def _holds(slot: _Slot) -> str:
    if slot.swapped:
        return "the new copy"
    if slot.had_old and not slot.old_moved:
        return "the previous copy"
    return "nothing"


def _failure_message(failure: _Failed, slots: list[_Slot], leftovers: list[Path]) -> str:
    lines = [f"Could not install the skill to {failure.slot.target}: {failure}."]
    undo_failed = [slot for slot in slots if slot.undo_error is not None]
    if undo_failed:
        lines += [
            f"Undoing the install at {s.target} also failed: {s.undo_error}." for s in undo_failed
        ]
        lines += [f"{slot.target} now holds {_holds(slot)}." for slot in slots]
        lines += [
            f"The previous copy of {slot.target} is in {slot.tmp / 'old'}; move it back by hand."
            for slot in slots
            if slot.old_moved and slot.tmp is not None
        ]
    else:
        lines.append("No install was changed.")
    lines += [f"Could not remove the staging directory {path}." for path in leftovers]
    return " ".join(lines)


def install(base: Path, source: Path | None = None) -> Installed:
    """Install the skill to ``base/.agents/skills`` and ``base/.claude/skills``.

    Both targets are checked, then staged, then swapped in; a failure undoes every
    swapped target, so each holds its previous install (or none) afterwards.
    """
    source = source or bundled_skill_dir()
    slots, aliases = _plan(base)
    try:
        _stage(source, slots)
        _swap(slots)
    except _Failed as failure:
        message = _failure_message(failure, slots, _clean_up(slots, succeeded=False))
        raise SkillInstallError(message) from failure.error
    except BaseException:
        _clean_up(slots, succeeded=False)
        raise
    leftovers = _clean_up(slots, succeeded=True)
    return Installed([slot.target for slot in slots], aliases, leftovers)
