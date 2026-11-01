"""Small read-mostly git helpers. orch never changes the user's checkout from here;
`reset_hard` is only used on throwaway clones (bench runs)."""

from __future__ import annotations

import subprocess
from pathlib import Path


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
    """orch's own commit, so bench results can be traced to the code that produced them."""
    return head_commit(Path(__file__).resolve().parent)
