"""Small read-mostly git helpers. orch never changes the user's checkout from here;
`reset_hard` is only used on throwaway clones (bench runs)."""

from __future__ import annotations

import fnmatch
import re
import subprocess
from pathlib import Path

# generated files, left out of a diff's measured size: package-manager lockfiles and
# Python bytecode (agents running tests commit __pycache__ when there is no .gitignore)
GENERATED_FILES = ("package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock",
                   "uv.lock", "Cargo.lock", "Gemfile.lock", "go.sum", "composer.lock",
                   "Pipfile.lock", "*.pyc", "*.pyo")


def git(cwd: Path, *args: str, check: bool = True) -> str:
    out = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True)
    if check and out.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {out.stderr.strip()}")
    return out.stdout


def git_ok(cwd: Path, *args: str) -> bool:
    """Whether a git command succeeds, e.g. `cat-file -e <commit>`."""
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True).returncode == 0


def head_commit(cwd: Path) -> str | None:
    """HEAD of the repository containing `cwd`, or None if it is not a git repo."""
    try:
        return git(cwd, "rev-parse", "HEAD").strip() or None
    except (RuntimeError, FileNotFoundError):
        return None


def changed_paths(cwd: Path, base: str) -> list[tuple[str, str]]:
    """(status, path) for every path that differs from `base`, untracked files as 'A'.
    Reads only; the index is not touched."""
    lines = git(cwd, "diff", "--no-renames", "--name-status", base).splitlines()
    out = [(ln.split("\t", 1)[0][0], ln.split("\t", 1)[1]) for ln in lines if "\t" in ln]
    for path in git(cwd, "ls-files", "--others", "--exclude-standard").splitlines():
        out.append(("A", path))
    return out


def diff_size(cwd: Path, *args: str) -> tuple[int, int, int]:
    """(lines added, lines removed, files changed) of `git diff --numstat <args>`, without
    GENERATED_FILES. A binary file counts as a changed file with no lines."""
    added = removed = files = 0
    out = git(cwd, "diff", "--numstat", "--no-renames", "-z", *args)
    for entry in filter(None, out.split("\0")):
        plus, minus, path = entry.split("\t", 2)
        if any(fnmatch.fnmatch(Path(path).name, pat) for pat in GENERATED_FILES):
            continue
        files += 1
        if plus != "-":
            added, removed = added + int(plus), removed + int(minus)
    return added, removed, files


def diff_text(cwd: Path, base: str, limit: int = 30000) -> str:
    """`git diff base` plus the contents of untracked files, cut to `limit` characters."""
    text = git(cwd, "diff", base)
    untracked = git(cwd, "ls-files", "--others", "--exclude-standard").splitlines()
    for path in untracked:
        try:
            body = (Path(cwd) / path).read_text(errors="replace")
        except OSError:
            continue
        text += f"\n--- new file: {path}\n{body}"
    if len(text) > limit:
        text = text[:limit] + f"\n...[diff truncated, {len(text) - limit} more chars]"
    return text


def reset_hard(cwd: Path, base: str) -> None:
    """Throw away every change since `base`. Only for throwaway clones."""
    git(cwd, "reset", "--quiet", "--hard", base)
    git(cwd, "clean", "-fdq")


def orch_commit() -> str | None:
    """Source revision for execution and evidence, including archived-source wheels."""
    package = Path(__file__).resolve().parent
    root = package.parent.parent
    if package.parent.name == "src" and (root / ".git").exists():
        try:
            status = git(root, "status", "--porcelain", "--untracked-files=normal",
                         "--", "src/orch", "pyproject.toml", ".gitattributes")
        except (RuntimeError, OSError):
            return None
        return head_commit(root) if not status else None
    try:
        revision = (package / "data" / "source-revision.txt").read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return None
    return revision if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", revision) else None
