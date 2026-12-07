"""Which branches tickets start from, and which one each ticket uses (GH-168).

``branch_base`` is the default integration branch: tickets are cut from it
and merge back into it. Some repos have more branches that work the same
way, such as gitflow's ``release/*`` branches or a long-lived branch per
release. ``.dmx/config.md`` lists them under ``branch_base_alternates``, as
names or glob patterns::

    branch_base:             develop
    branch_base_alternates:  ["release/*"]

A ticket's base is the branch it was started from: ``branch_base`` or an
alternate. ``create-ticket`` records it as ``base`` in the spec's
frontmatter, and everything that works out what a ticket changed, where it
is cut from or where its PR goes reads it from there. A spec without
``base`` uses ``branch_base``, so older tickets, and repos without
alternates, are unchanged.

Every base is protected the way ``branch_base`` always was: work reaches it
through a reviewed PR, never a direct commit by dmx.
"""

from __future__ import annotations

import fnmatch
import re
from typing import TYPE_CHECKING

from dmx.loop_state import current_branch, read_spec_field
from dmx.ticket_routing import read_config_list

if TYPE_CHECKING:
    from pathlib import Path

__all__ = [
    "BASE_ALTERNATES_KEY",
    "allowed_bases_text",
    "base_alternates",
    "base_alternates_unreadable",
    "is_allowed_base",
    "is_protected_branch",
    "spec_base",
    "ticket_base",
]

BASE_ALTERNATES_KEY = "branch_base_alternates"


def _config_value(root: Path, key: str) -> str | None:
    # Imported here: loop_tools imports modules that import this one.
    from dmx.loop_tools import _read_config_value  # noqa: PLC0415, PLC2701

    return _read_config_value(root, key)


def base_alternates(root: Path) -> list[str]:
    """``branch_base_alternates`` in ``.dmx/config.md``: names or glob patterns, or ``[]``."""
    return read_config_list(root, BASE_ALTERNATES_KEY) or []


def base_alternates_unreadable(root: Path) -> bool:
    """True when ``branch_base_alternates`` is set but isn't a readable list.

    An unquoted pattern that starts with ``*`` is a YAML alias, so the whole
    line fails to parse and no alternate would be allowed.
    """
    try:
        text = (root / ".dmx" / "config.md").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    line = re.search(rf"^{BASE_ALTERNATES_KEY}[ \t]*:[ \t]*(\S.*)$", text, re.MULTILINE)
    return line is not None and not base_alternates(root)


def is_allowed_base(root: Path, branch: str | None) -> bool:
    """True when a ticket may start from *branch*: ``branch_base`` or an alternate."""
    if not branch:
        return False
    if branch == _config_value(root, "branch_base"):
        return True
    return any(fnmatch.fnmatchcase(branch, pattern) for pattern in base_alternates(root))


def is_protected_branch(root: Path, branch: str | None) -> bool:
    """True for every allowed base and for ``production_branch``.

    Those branches get work through a merged PR. dmx never commits to them
    directly: no loop state, layout migration, job pruning or shared-source
    update lands there without review.
    """
    if not branch:
        return False
    return is_allowed_base(root, branch) or branch == _config_value(root, "production_branch")


def allowed_bases_text(root: Path) -> str:
    """The allowed bases for a message, such as ```develop` or a branch matching `release/*```."""
    base = _config_value(root, "branch_base")
    patterns = [p for p in base_alternates(root) if p != base]
    names = [f"`{base}`"] if base else []
    if patterns:
        listed = ", ".join(f"`{p}`" for p in patterns)
        names.append(f"a branch matching {listed}")
    return " or ".join(names)


def spec_base(root: Path, job_id: str | None) -> str | None:
    """``base`` from that job's ``spec.md`` frontmatter, or None."""
    return read_spec_field(root, job_id, "base") if job_id else None


def ticket_base(root: Path, job_id: str | None = None) -> str | None:
    """The branch a ticket started from and merges into.

    *job_id* defaults to the current ticket: the current branch's job, or a
    spec loop's pending one. Its spec's ``base`` wins. Without one, on an
    integration branch itself (no ticket yet, or a spec loop that hasn't
    written its spec), it is that branch, so nothing counts as changed.
    Otherwise (a spec without ``base``, or no ticket at all) it is
    ``branch_base``.
    """
    if job_id is None:
        # Imported here: ticket_components imports this module.
        from dmx.ticket_components import current_job  # noqa: PLC0415

        job_id = current_job(root)
    base = spec_base(root, job_id)
    if base:
        return base
    branch = current_branch(root)
    if is_allowed_base(root, branch):
        return branch
    return _config_value(root, "branch_base")
