"""Per-attempt git worktrees and the run's integration branch (Part 4 of the roadmap).

Layout for run N in a repository:

    branch orch/run-N/integration   starts at the base commit, receives one --no-ff merge
                                    per accepted task, and holds the result
    branch orch/run-N/<task>        one per task, reset for every attempt
    .orch/worktrees/N/integration   checkout of the integration branch (merges, final
                                    checks, the read-only reviewer)
    .orch/worktrees/N/<task>-<k>    the worktree of attempt k of a task

orch never touches the user's checked-out branch here. `.orch/` and orch's installed
skills are listed in .git/info/exclude so they never show up in `git status`."""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path

from . import gitutil
from .gitutil import git

ORCH_IDENTITY = ["-c", "user.name=orch", "-c", "user.email=orch@localhost"]
EXCLUDES = (".orch/", ".claude/skills/orch-review/")
SKILLS_DIR = Path(__file__).parent / "skills"


@dataclass
class MergeResult:
    status: str  # merged | conflict | skipped (nothing to merge)
    conflicts: list[str]


def repo_root(cwd: Path) -> Path | None:
    try:
        return Path(git(cwd, "rev-parse", "--show-toplevel").strip())
    except (RuntimeError, FileNotFoundError):
        return None


class Workspace:
    def __init__(self, cwd: Path, run_id: int, base_commit: str, keep: bool = False):
        root = repo_root(cwd)
        if root is None:
            raise ValueError(f"{cwd} is not inside a git repository")
        self.root = root
        self.rel = Path(cwd).resolve().relative_to(root.resolve())
        self.run_id = run_id
        self.base = base_commit
        self.keep = keep
        self.dir = root / ".orch" / "worktrees" / str(run_id)
        self.branch = f"orch/run-{run_id}/integration"
        self.integration = self.dir / "integration"
        self._starts: dict[Path, str] = {}  # attempt worktree -> the commit it started from
        self._task_branches: set[str] = set()

    # setup and teardown
    def setup(self) -> None:
        exclude = Path(git(self.root, "rev-parse", "--git-common-dir").strip())
        if not exclude.is_absolute():
            exclude = self.root / exclude
        exclude = exclude / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        lines = exclude.read_text().splitlines() if exclude.exists() else []
        missing = [e for e in EXCLUDES if e not in lines]
        if missing:
            with exclude.open("a") as f:
                f.write("".join(f"{e}\n" for e in missing))
        self.dir.mkdir(parents=True, exist_ok=True)
        git(self.root, "worktree", "add", "-q", "-b", self.branch, str(self.integration), self.base)

    def cleanup(self) -> None:
        """Remove the worktrees and task branches; the integration branch is the result."""
        if self.keep:
            return
        for wt in sorted(self.dir.glob("*")):
            git(self.root, "worktree", "remove", "--force", str(wt), check=False)
        shutil.rmtree(self.dir, ignore_errors=True)
        git(self.root, "worktree", "prune", check=False)
        for b in self._task_branches:
            git(self.root, "branch", "-D", b, check=False)

    def cwd_in(self, worktree: Path) -> Path:
        """The agent's working directory inside a worktree (same subdirectory as cwd)."""
        return worktree / self.rel

    # attempts
    def task_branch(self, key: str) -> str:
        return f"orch/run-{self.run_id}/{key}"

    def new_attempt(self, key: str, attempt_no: int) -> Path:
        """A clean worktree for one attempt, from the current integration tip, so it
        holds every dependency already merged."""
        path = self.dir / f"{key}-{attempt_no}"
        branch = self.task_branch(key)
        self._task_branches.add(branch)
        git(self.root, "worktree", "add", "-q", "-B", branch, str(path), self.branch)
        self._starts[path] = git(path, "rev-parse", "HEAD").strip()
        return path

    def attempt_size(self, worktree: Path) -> tuple[int, int, int]:
        """(lines added, lines removed, files changed) by the attempt since its worktree was
        made: committed, staged, unstaged and untracked (not ignored) changes, lockfiles
        and other generated files left out (gitutil.diff_size)."""
        git(worktree, "add", "-A")
        return gitutil.diff_size(worktree, "--cached", self._starts[worktree])

    def commit(self, worktree: Path, message: str) -> list[str]:
        """Commit attempt edits except newly added Python bytecode. Already tracked
        bytecode and agent-created commits are preserved; returns committed paths."""
        git(worktree, "add", "-A")
        added = git(worktree, "diff", "--cached", "--name-only", "--diff-filter=A", "-z")
        bytecode = [p for p in added.split("\0") if Path(p).suffix in (".pyc", ".pyo")]
        if bytecode:
            # Unstage only: leave agent output on disk and never rewrite its commits.
            git(worktree, "restore", "--staged", "--", *bytecode)
        files = git(worktree, "diff", "--cached", "--name-only").splitlines()
        if files:
            git(worktree, *ORCH_IDENTITY, "commit", "-q", "--no-verify", "-m", message)
        return files

    def merge(self, key: str, message: str) -> MergeResult:
        branch = self.task_branch(key)
        if not git(self.integration, "rev-list", f"{self.branch}..{branch}").strip():
            return MergeResult("skipped", [])
        out = self._run_merge(branch, message)
        if out is None:
            return MergeResult("merged", [])
        git(self.integration, "merge", "--abort", check=False)
        return MergeResult("conflict", out)

    def _run_merge(self, branch: str, message: str) -> list[str] | None:
        try:
            git(self.integration, *ORCH_IDENTITY, "merge", "--no-ff", "--no-verify", "-q",
                "-m", message, branch)
            return None
        except RuntimeError:
            conflicts = git(self.integration, "diff", "--name-only", "--diff-filter=U",
                            check=False).splitlines()
            return conflicts or ["(merge failed)"]

    def release(self, worktree: Path) -> None:
        """Free the task branch for the next attempt; remove the worktree unless kept."""
        if self.keep:
            git(worktree, "checkout", "-q", "--detach", check=False)
        else:
            git(self.root, "worktree", "remove", "--force", str(worktree), check=False)

    # result
    def diff_stat(self) -> str:
        return git(self.integration, "diff", "--stat", self.base, "HEAD", check=False).strip()

    def install_skills(self, worktree: Path) -> None:
        """orch's own skills, for the reviewer; excluded from git by setup()."""
        for skill in SKILLS_DIR.glob("*/SKILL.md"):
            dest = worktree / ".claude" / "skills" / skill.parent.name / "SKILL.md"
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(skill, dest)


def apply_result(cwd: Path, branch: str, run_id: int) -> None:
    """Merge a run's result branch into the user's current branch."""
    git(cwd, "merge", "--no-ff", "-q", "-m", f"orch: apply run #{run_id}", branch)
