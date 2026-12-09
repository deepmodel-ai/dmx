"""Merged PRs from git history, with details from GitHub (GH-174).

Each first-parent commit on an integration branch is one merge: a merge
commit, a squash commit, or a direct push. A merge carries a PR number in
its subject (``Merge pull request #12 from …`` or ``Title (#12)``); one
without is a direct commit and isn't counted as a PR.

With ``gh``, the PRs GitHub lists as merged into each integration branch
are added too, from their own merge commits. That finds PRs the
first-parent line doesn't show, such as when the integration branch is
fast-forwarded to the production branch after each release.

For each PR this reads:

- **size:** lines and files changed against the first parent, without
  ``.dmx/``, lock files (:data:`LOCK_FILES`) or files marked
  ``linguist-generated`` in ``.gitattributes`` (GH-184);
- **uses dmx:** whether it added or changed a ``.dmx/jobs/`` folder that has
  a ``spec.md``, or ``.dmx/spec.md``, where dmx kept a ticket's spec before
  0.6. A PR that only deletes job folders (pruning) doesn't count;
- **components:** in a repo with components, the ones whose ``paths``
  match a file the merge changed, using the ``component.yaml`` files as of
  that merge (GH-191);
- **reverted:** whether a later commit on an integration branch says
  ``This reverts commit <sha>`` for its merge;
- **excluded:** bot authors, and merges between integration, release and
  production branches.

``gh`` (signed in, or with ``GH_TOKEN``) adds each PR's open time, merge
time, head branch and author type in batched GraphQL calls. Without it, the
report keeps what git alone can tell.
"""

from __future__ import annotations

import fnmatch
import json
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from dmx.branch_roles import base_alternates
from dmx.components import COMPONENT_FILE, ComponentSet, components_from_texts
from dmx.report.stats import size_bucket

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

__all__ = [
    "LOCK_FILES",
    "GitHubPull",
    "History",
    "Merge",
    "fetch_changes_after",
    "fetch_github_pulls",
    "list_merged_pulls",
    "read_history",
]

_GIT_TIMEOUT_SECONDS = 60
_GH_TIMEOUT_SECONDS = 120
_GRAPHQL_BATCH = 50

_SQUASH_RE = re.compile(r"\(#(\d+)\)\s*$")
_MERGE_PR_RE = re.compile(r"^Merge pull request #(\d+)\b")
_REVERT_RE = re.compile(r"This reverts commit ([0-9a-f]{7,40})")
_GITHUB_RE = re.compile(r"github\.com[:/]+([^/\s]+)/([^/\s]+?)(?:\.git)?/?$")

EXCLUDED_BOT = "bot author"
EXCLUDED_BRANCH_MERGE = "merge between integration branches"
EXCLUDED_NO_PR = "direct commit, not a PR"
EXCLUDED_NOT_FOUND = "PR number not found in this repository"


@dataclass(frozen=True)
class GitHubPull:
    """What GitHub knows about one PR."""

    number: int
    created_at: datetime
    merged_at: datetime | None
    head_ref: str
    author_is_bot: bool
    head_oid: str = ""
    base_ref: str = ""


@dataclass(frozen=True)
class MergedPull:
    """A PR GitHub lists as merged into a branch, with its merge commit."""

    pull: GitHubPull
    merge_oid: str


@dataclass
class Merge:
    """One first-parent commit on an integration branch."""

    base: str
    sha: str
    committed_at: datetime
    author: str
    subject: str
    pr_number: int | None
    lines: int
    files: int
    uses_dmx: bool
    second_parent: str | None
    dmx_folders: list[str] = field(default_factory=list)
    # Used dmx through ``.dmx/spec.md``, from before job folders: no ticket link.
    old_layout: bool = False
    # The commit the merge is measured against: its first parent.
    parent: str = ""
    components: list[str] = field(default_factory=list)
    head_oid: str = ""
    opened_at: datetime | None = None
    merged_at: datetime | None = None
    reverted: bool = False
    excluded: str | None = None

    @property
    def size(self) -> str:
        return size_bucket(self.lines)

    @property
    def when(self) -> datetime:
        """When it merged: GitHub's merge time, or the commit time."""
        return self.merged_at or self.committed_at

    @property
    def review_hours(self) -> float | None:
        if self.opened_at is None or self.merged_at is None:
            return None
        return max(0.0, (self.merged_at - self.opened_at).total_seconds() / 3600)


@dataclass
class History:
    """Every merge in the window, and what could and couldn't be read."""

    repo: str | None
    branches: list[str]
    merges: list[Merge] = field(default_factory=list)
    refs: list[str] = field(default_factory=list)
    jobs_path: str = ".dmx/jobs"
    github: str | None = None
    notes: list[str] = field(default_factory=list)
    # Whether any merge in the window had ``.dmx/components/`` (GH-191).
    has_components: bool = False


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        timeout=_GIT_TIMEOUT_SECONDS,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {proc.stderr.strip()}")
    return proc.stdout


def _config_value(root: Path, key: str) -> str | None:
    from dmx.loop_tools import _read_config_value  # noqa: PLC0415, PLC2701

    return _read_config_value(root, key)


def _remote_branches(root: Path) -> list[str]:
    out = _git(root, "for-each-ref", "--format=%(refname:short)", "refs/remotes/origin")
    return [line.removeprefix("origin/") for line in out.splitlines() if "/" in line]


def _ref(root: Path, branch: str, remote: set[str]) -> str | None:
    """``origin/<branch>`` when it exists, else the local branch, else ``None``."""
    if branch in remote:
        return f"origin/{branch}"
    proc = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"],
        capture_output=True,
        text=True,
        timeout=_GIT_TIMEOUT_SECONDS,
        check=False,
    )
    return branch if proc.returncode == 0 else None


def _local_branches(root: Path) -> list[str]:
    out = _git(root, "for-each-ref", "--format=%(refname:short)", "refs/heads")
    return out.splitlines()


def integration_branches(root: Path) -> tuple[list[str], set[str]]:
    """The integration branches to read, and every branch a back-merge can come from."""
    base = _config_value(root, "branch_base")
    known = set(_remote_branches(root)) | set(_local_branches(root))
    patterns = base_alternates(root)
    branches = [base] if base else []
    for name in sorted(known):
        if name not in branches and any(fnmatch.fnmatchcase(name, p) for p in patterns):
            branches.append(name)
    others = set(branches)
    production = _config_value(root, "production_branch")
    if production:
        others.add(production)
    return branches, others


def _repo_from_origin(root: Path) -> tuple[str, str] | None:
    try:
        url = _git(root, "remote", "get-url", "origin").strip()
    except RuntimeError:
        return None
    match = _GITHUB_RE.search(url)
    return (match.group(1), match.group(2)) if match else None


def _pr_number(subject: str) -> int | None:
    for pattern in (_MERGE_PR_RE, _SQUASH_RE):
        match = pattern.search(subject)
        if match:
            return int(match.group(1))
    return None


# Files a package manager writes. They're left out of a PR's size, like
# generated files, so regenerating one doesn't make a small PR look big.
LOCK_FILES = frozenset(
    {
        "Cargo.lock",
        "Gemfile.lock",
        "Package.resolved",
        "Pipfile.lock",
        "Podfile.lock",
        "bun.lock",
        "bun.lockb",
        "composer.lock",
        "conan.lock",
        "deno.lock",
        "flake.lock",
        "go.sum",
        "gradle.lockfile",
        "mix.lock",
        "npm-shrinkwrap.json",
        "package-lock.json",
        "packages.lock.json",
        "pdm.lock",
        "pnpm-lock.yaml",
        "poetry.lock",
        "pubspec.lock",
        "uv.lock",
        "yarn.lock",
    }
)
_GENERATED_VALUES = frozenset({"set", "true"})


def _generated(root: Path, sha: str, paths: list[str]) -> set[str]:
    """Which *paths* ``.gitattributes`` marks ``linguist-generated`` at commit *sha*.

    Paths go in and out NUL-separated, as bytes: on Windows a text-mode pipe
    would turn each newline into CRLF, and no path would match.
    """
    if not paths:
        return set()
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "check-attr", f"--source={sha}", "-z", "--stdin"]
            + ["linguist-generated"],
            input=b"\0".join(path.encode() for path in paths) + b"\0",
            capture_output=True,
            timeout=_GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return set()
    if proc.returncode != 0:
        return set()
    fields = proc.stdout.decode("utf-8", errors="replace").split("\0")
    # Each record is path, attribute, value.
    return {fields[i] for i in range(0, len(fields) - 2, 3) if fields[i + 2] in _GENERATED_VALUES}


def _size(root: Path, parent: str, sha: str, dmx_path: str) -> tuple[int, int]:
    """Lines and files changed, without ``.dmx/``, lock files or generated files."""
    out = _git(
        root,
        "diff",
        "--numstat",
        "--no-renames",
        parent,
        sha,
        "--",
        ":(top)",
        f":(top,exclude){dmx_path}",
    )
    rows = []
    for row in out.splitlines():
        added, deleted, path = (row.split("\t", 2) + ["", ""])[:3]
        if path.rsplit("/", 1)[-1] not in LOCK_FILES:
            rows.append((added, deleted, path))
    generated = _generated(root, sha, [path for _a, _d, path in rows])
    lines = files = 0
    for added, deleted, path in rows:
        if path in generated:
            continue
        files += 1
        lines += int(added) if added.isdigit() else 0
        lines += int(deleted) if deleted.isdigit() else 0
    return lines, files


def _dmx_folders(root: Path, parent: str, sha: str, jobs_path: str) -> list[str]:
    """Job folders with a ``spec.md`` that the merge added or changed, relative to jobs."""
    changed = _git(
        root, "diff", "--name-status", "--no-renames", parent, sha, "--", f":(top){jobs_path}"
    )
    touched = [
        row.split("\t", 1)[1]
        for row in changed.splitlines()
        if "\t" in row and row.split("\t", 1)[0][:1] in {"A", "M"}
    ]
    if not touched:
        return []
    tree = _git(root, "ls-tree", "-r", "--name-only", sha, "--", f":(top){jobs_path}")
    folders = [
        path.removesuffix("spec.md") for path in tree.splitlines() if path.endswith("/spec.md")
    ]
    prefix = f"{jobs_path}/"
    return sorted(
        {
            folder.removeprefix(prefix).rstrip("/")
            for folder in folders
            if any(path.startswith(folder) for path in touched)
        }
    )


def _changed_old_spec(root: Path, parent: str, sha: str, dmx_path: str) -> bool:
    """Whether the merge added or changed ``.dmx/spec.md``, the layout before dmx 0.6."""
    out = _git(
        root,
        "diff",
        "--name-status",
        "--no-renames",
        parent,
        sha,
        "--",
        f":(top){dmx_path}/spec.md",
    )
    return any(row[:1] in {"A", "M"} for row in out.splitlines())


def _dmx_use(
    root: Path, parent: str, sha: str, dmx_path: str, jobs_path: str
) -> tuple[list[str], bool]:
    """The job folders a merge worked on, and whether it used dmx only through the old layout."""
    folders = _dmx_folders(root, parent, sha, jobs_path)
    if folders:
        return folders, False
    return [], _changed_old_spec(root, parent, sha, dmx_path)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _first_parent_log(
    root: Path, ref: str, since: datetime, until: datetime
) -> Iterable[list[str]]:
    out = _git(
        root,
        "log",
        "--first-parent",
        "--format=%H%x1f%P%x1f%ct%x1f%an%x1f%s%x1e",
        f"--since={_iso(since)}",
        f"--until={_iso(until)}",
        ref,
    )
    for record in out.split("\x1e"):
        record = record.strip("\n")
        if record:
            yield record.split("\x1f")


def _reverted_shas(root: Path, refs: list[str], until: datetime) -> list[str]:
    found: list[str] = []
    for ref in refs:
        out = _git(
            root,
            "log",
            "--grep=This reverts commit",
            "--format=%B%x1e",
            f"--until={_iso(until)}",
            ref,
        )
        found.extend(_REVERT_RE.findall(out))
    return found


def _first_parent_shas(root: Path, ref: str) -> set[str]:
    """Every commit on *ref*'s first-parent line: the commits that are that branch."""
    return set(_git(root, "rev-list", "--first-parent", ref).split())


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    return datetime.fromisoformat(value)


def fetch_github_pulls(
    owner: str, name: str, numbers: list[int]
) -> tuple[dict[int, GitHubPull], str | None]:
    """PR details from GitHub through ``gh``, in batches. Returns the pulls and any problem."""
    if not numbers:
        return {}, None
    if shutil.which("gh") is None:
        return {}, "`gh` isn't installed"
    pulls: dict[int, GitHubPull] = {}
    for start in range(0, len(numbers), _GRAPHQL_BATCH):
        batch = numbers[start : start + _GRAPHQL_BATCH]
        fields = (
            "number createdAt mergedAt baseRefName headRefName headRefOid author { __typename }"
        )
        aliases = " ".join(f"p{n}: pullRequest(number: {n}) {{ {fields} }}" for n in batch)
        query = (
            "query($owner: String!, $name: String!) "
            f"{{ repository(owner: $owner, name: $name) {{ {aliases} }} }}"
        )
        try:
            proc = subprocess.run(
                [
                    "gh",
                    "api",
                    "graphql",
                    "-f",
                    f"query={query}",
                    "-F",
                    f"owner={owner}",
                    "-F",
                    f"name={name}",
                ],
                capture_output=True,
                text=True,
                timeout=_GH_TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return pulls, f"`gh` failed: {exc}"
        try:
            payload = json.loads(proc.stdout or "{}")
        except json.JSONDecodeError:
            payload = {}
        repository = (payload.get("data") or {}).get("repository") or {}
        if proc.returncode != 0 and not repository:
            detail = proc.stderr.strip().splitlines()[-1] if proc.stderr.strip() else "no output"
            return pulls, f"`gh api graphql` failed: {detail}"
        for node in repository.values():
            if not isinstance(node, dict) or not isinstance(node.get("number"), int):
                continue
            created = _parse_time(node.get("createdAt"))
            if created is None:
                continue
            author = node.get("author") or {}
            pulls[node["number"]] = GitHubPull(
                number=node["number"],
                created_at=created,
                merged_at=_parse_time(node.get("mergedAt")),
                head_ref=str(node.get("headRefName") or ""),
                author_is_bot=author.get("__typename") == "Bot",
                head_oid=str(node.get("headRefOid") or ""),
                base_ref=str(node.get("baseRefName") or ""),
            )
    return pulls, None


_PULLS_QUERY = """
query($owner: String!, $name: String!, $base: String!, $after: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(baseRefName: $base, states: MERGED, first: 100, after: $after,
                 orderBy: {field: UPDATED_AT, direction: DESC}) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number createdAt mergedAt updatedAt headRefName headRefOid
        author { __typename }
        mergeCommit { oid }
      }
    }
  }
}
"""


def list_merged_pulls(
    owner: str, name: str, base: str, since: datetime
) -> tuple[list[MergedPull], str | None]:
    """PRs GitHub lists as merged into *base* since *since*. Returns them and any problem."""
    if shutil.which("gh") is None:
        return [], "`gh` isn't installed"
    found: list[MergedPull] = []
    after: str | None = None
    while True:
        args = ["gh", "api", "graphql", "-f", f"query={_PULLS_QUERY}"]
        args += ["-F", f"owner={owner}", "-F", f"name={name}", "-F", f"base={base}"]
        if after:
            args += ["-F", f"after={after}"]
        try:
            proc = subprocess.run(
                args, capture_output=True, text=True, timeout=_GH_TIMEOUT_SECONDS, check=False
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return found, f"`gh` failed: {exc}"
        try:
            payload = json.loads(proc.stdout or "{}")
        except json.JSONDecodeError:
            payload = {}
        repository = (payload.get("data") or {}).get("repository") or {}
        page = repository.get("pullRequests") or {}
        if proc.returncode != 0 and not page:
            detail = proc.stderr.strip().splitlines()[-1] if proc.stderr.strip() else "no output"
            return found, f"`gh api graphql` failed: {detail}"
        older = False
        for node in page.get("nodes") or []:
            if not isinstance(node, dict) or not isinstance(node.get("number"), int):
                continue
            updated = _parse_time(node.get("updatedAt"))
            # Newest updates first: once updates predate the window, so do merges.
            if updated is not None and updated < since:
                older = True
                break
            created = _parse_time(node.get("createdAt"))
            merged = _parse_time(node.get("mergedAt"))
            oid = (node.get("mergeCommit") or {}).get("oid")
            if created is None or merged is None or not isinstance(oid, str):
                continue
            author = node.get("author") or {}
            pull = GitHubPull(
                number=node["number"],
                created_at=created,
                merged_at=merged,
                head_ref=str(node.get("headRefName") or ""),
                author_is_bot=author.get("__typename") == "Bot",
                head_oid=str(node.get("headRefOid") or ""),
            )
            found.append(MergedPull(pull, oid))
        info = page.get("pageInfo") or {}
        if older or not info.get("hasNextPage"):
            return found, None
        after = str(info.get("endCursor") or "")


def fetch_changes_after(owner: str, name: str, base: str, head: str) -> int | None:
    """Lines changed outside ``.dmx/`` between *base* and *head*, from GitHub's compare."""
    if shutil.which("gh") is None:
        return None
    try:
        proc = subprocess.run(
            [
                "gh",
                "api",
                f"repos/{owner}/{name}/compare/{base}...{head}",
                "--jq",
                '[.files[] | select(.filename | startswith(".dmx/") | not) | .changes] | add // 0',
            ],
            capture_output=True,
            text=True,
            timeout=_GH_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    text = proc.stdout.strip()
    return int(text) if proc.returncode == 0 and text.isdigit() else None


def read_history(
    root: Path,
    since: datetime,
    until: datetime,
    *,
    fetch_pulls: Callable[[str, str, list[int]], tuple[dict[int, GitHubPull], str | None]]
    | None = fetch_github_pulls,
    list_pulls: Callable[[str, str, str, datetime], tuple[list[MergedPull], str | None]]
    | None = list_merged_pulls,
) -> History:
    """Read every merge into the integration branches between *since* and *until*.

    *root* is the folder that holds ``.dmx/``. *fetch_pulls* reads PR details
    from GitHub, and *list_pulls* lists the PRs merged into a branch; ``None``
    skips GitHub.
    """
    top = Path(_git(root, "rev-parse", "--show-toplevel").strip())
    rel = root.resolve().relative_to(top.resolve()).as_posix()
    prefix = "" if rel == "." else f"{rel}/"
    dmx_path = f"{prefix}.dmx"
    jobs_path = f"{prefix}.dmx/jobs"

    branches, others = integration_branches(root)
    remote = set(_remote_branches(root))
    origin = _repo_from_origin(root)
    history = History(repo="/".join(origin) if origin else None, branches=[], jobs_path=jobs_path)
    refs: dict[str, str] = {}
    for branch in branches:
        ref = _ref(root, branch, remote)
        if ref is None:
            history.notes.append(f"`{branch}` has no local or `origin` branch, so it was skipped.")
            continue
        refs[branch] = ref
        history.branches.append(branch)
        history.refs.append(ref)
    if not refs:
        history.notes.append("No integration branch found. Set `branch_base` in `.dmx/config.md`.")
        return history
    if remote:
        history.notes.append(
            "Read from `origin/*` as of the last `git fetch`. Fetch first for the latest merges."
        )

    # A merge from another integration or production branch brings in a
    # commit on that branch's own first-parent line. A feature branch merged
    # earlier is only reachable from it, so it isn't mistaken for one.
    other_lines = {
        name: _first_parent_shas(root, ref)
        for name in others
        if (ref := _ref(root, name, remote)) is not None
    }
    patterns = base_alternates(root)

    def is_branch_line(name: str) -> bool:
        return name in others or any(fnmatch.fnmatchcase(name, p) for p in patterns)

    seen: set[str] = set()
    for branch, ref in refs.items():
        for sha, parents_text, ctime, author, subject in _first_parent_log(root, ref, since, until):
            if sha in seen:
                continue
            seen.add(sha)
            parents = parents_text.split()
            if not parents:
                continue
            lines, files = _size(root, parents[0], sha, dmx_path)
            folders, old_layout = _dmx_use(root, parents[0], sha, dmx_path, jobs_path)
            merge = Merge(
                base=branch,
                sha=sha,
                committed_at=datetime.fromtimestamp(int(ctime), UTC),
                author=author,
                subject=subject,
                pr_number=_pr_number(subject),
                lines=lines,
                files=files,
                uses_dmx=bool(folders) or old_layout,
                second_parent=parents[1] if len(parents) > 1 else None,
                dmx_folders=folders,
                old_layout=old_layout,
                parent=parents[0],
            )
            if merge.pr_number is None:
                merge.excluded = EXCLUDED_NO_PR
            elif author.endswith("[bot]"):
                merge.excluded = EXCLUDED_BOT
            elif merge.second_parent and any(
                name != branch and merge.second_parent in line for name, line in other_lines.items()
            ):
                merge.excluded = EXCLUDED_BRANCH_MERGE
            history.merges.append(merge)

    if fetch_pulls is not None and list_pulls is not None and origin is not None:
        _add_listed_pulls(
            root, history, refs, origin, since, until, seen, dmx_path, jobs_path, list_pulls
        )

    at = ComponentsAt(root, dmx_path)
    for merge in history.merges:
        merge.components = at.touched(merge.parent, merge.sha, prefix, dmx_path)
    history.has_components = at.seen_any

    reverted = _reverted_shas(root, list(refs.values()), until)
    for merge in history.merges:
        merge.reverted = any(merge.sha.startswith(short) for short in reverted)

    _add_github(history, origin, is_branch_line, fetch_pulls)
    history.merges.sort(key=lambda m: (m.when, m.sha))
    return history


class ComponentsAt:
    """The repo's components as of a commit, read from git (GH-191).

    Parsed once for each distinct ``.dmx/components`` tree, so a long history
    with a handful of component changes reads only a handful of trees.
    """

    def __init__(self, root: Path, dmx_path: str) -> None:
        self.root = root
        self.dmx_path = dmx_path
        self.seen_any = False
        self._by_tree: dict[str, ComponentSet] = {}

    def at(self, sha: str) -> ComponentSet:
        try:
            tree = _git(
                self.root, "rev-parse", "--verify", "--quiet", f"{sha}:{self.dmx_path}/components"
            )
        except RuntimeError:
            return ComponentSet()
        tree = tree.strip()
        if not tree:
            return ComponentSet()
        cached = self._by_tree.get(tree)
        if cached is not None:
            return cached
        texts: list[tuple[str, str | Exception]] = []
        for line in _git(self.root, "ls-tree", tree).splitlines():
            meta, _, name = line.partition("\t")
            if meta.split()[1:2] != ["tree"]:
                continue
            try:
                texts.append(
                    (name, _git(self.root, "cat-file", "-p", f"{tree}:{name}/{COMPONENT_FILE}"))
                )
            except RuntimeError:
                continue  # a folder without component.yaml isn't a component
        found = components_from_texts(texts)
        self._by_tree[tree] = found
        return found

    def touched(self, parent: str, sha: str, prefix: str, dmx_path: str) -> list[str]:
        """Ids of the components whose ``paths`` match a file the merge changed."""
        if not parent:
            return []
        components = self.at(sha)
        if not components.components:
            return []
        self.seen_any = True
        out = _git(
            self.root, "diff", "--name-only", "--no-renames", parent, sha, "--", f":(top){prefix}"
        )
        paths = [
            line.removeprefix(prefix)
            for line in out.splitlines()
            if line and not line.startswith(f"{dmx_path}/")
        ]
        owners, _repo_wide = components.components_for(paths)
        return [owner.id for owner in owners]


def _commit_parents(root: Path, sha: str) -> tuple[list[str], int, str] | None:
    """The parents, commit time and author of *sha*, or ``None`` when it isn't here."""
    try:
        out = _git(root, "log", "-1", "--format=%P%x1f%ct%x1f%an", sha)
    except RuntimeError:
        return None
    parts = out.strip().split("\x1f")
    if len(parts) != 3 or not parts[1].isdigit():
        return None
    return parts[0].split(), int(parts[1]), parts[2]


def _add_listed_pulls(
    root: Path,
    history: History,
    refs: dict[str, str],
    origin: tuple[str, str],
    since: datetime,
    until: datetime,
    seen: set[str],
    dmx_path: str,
    jobs_path: str,
    list_pulls: Callable[[str, str, str, datetime], tuple[list[MergedPull], str | None]],
) -> None:
    """Add PRs merged into each integration branch that its first-parent line didn't show."""
    missing = 0
    for branch in refs:
        listed, problem = list_pulls(origin[0], origin[1], branch, since)
        # Without gh, the GitHub note already says so.
        if problem and "isn't installed" not in problem:
            history.notes.append(f"Couldn't list PRs merged into `{branch}`: {problem}.")
        for item in listed:
            pull = item.pull
            if item.merge_oid in seen or pull.merged_at is None:
                continue
            if not since <= pull.merged_at <= until:
                continue
            commit = _commit_parents(root, item.merge_oid)
            if commit is None or not commit[0]:
                missing += 1
                continue
            parents, ctime, author = commit
            seen.add(item.merge_oid)
            folders, old_layout = _dmx_use(root, parents[0], item.merge_oid, dmx_path, jobs_path)
            lines, files = _size(root, parents[0], item.merge_oid, dmx_path)
            history.merges.append(
                Merge(
                    base=branch,
                    sha=item.merge_oid,
                    committed_at=datetime.fromtimestamp(ctime, UTC),
                    author=author,
                    subject="",
                    pr_number=pull.number,
                    lines=lines,
                    files=files,
                    uses_dmx=bool(folders) or old_layout,
                    second_parent=parents[1] if len(parents) > 1 else None,
                    dmx_folders=folders,
                    old_layout=old_layout,
                    parent=parents[0],
                )
            )
    if missing:
        history.notes.append(
            f"{missing} merged PR{'' if missing == 1 else 's'} aren't in local history; "
            "fetch first."
        )


def _add_github(
    history: History,
    origin: tuple[str, str] | None,
    is_branch_line: Callable[[str], bool],
    fetch_pulls: Callable[[str, str, list[int]], tuple[dict[int, GitHubPull], str | None]] | None,
) -> None:
    numbers = sorted({m.pr_number for m in history.merges if m.pr_number is not None})
    if fetch_pulls is None:
        history.github = "skipped"
        return
    if origin is None:
        history.github = "`origin` isn't a GitHub repository"
        return
    pulls, problem = fetch_pulls(origin[0], origin[1], numbers)
    history.github = problem
    for merge in history.merges:
        pull = pulls.get(merge.pr_number) if merge.pr_number is not None else None
        if pull is None:
            # Merged before a fork, say, so the number belongs to another repo.
            if problem is None and merge.excluded is None and merge.pr_number is not None:
                merge.excluded = EXCLUDED_NOT_FOUND
            continue
        merge.opened_at = pull.created_at
        merge.merged_at = pull.merged_at
        merge.head_oid = pull.head_oid
        if pull.base_ref:
            # A hotfix into production shows on an integration branch that
            # was fast-forwarded to it; GitHub knows where it really merged.
            merge.base = pull.base_ref
        if merge.excluded is None and pull.author_is_bot:
            merge.excluded = EXCLUDED_BOT
        if merge.excluded is None and is_branch_line(pull.head_ref):
            merge.excluded = EXCLUDED_BRANCH_MERGE
