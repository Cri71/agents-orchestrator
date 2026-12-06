"""Call-free worker and reviewer probes for the offline execution boundary."""

from __future__ import annotations

import subprocess

from .isolation import IsolationUnavailable, OfflineIsolation, workspace_manifest

PROFILE = "offline-development-v1"
GIT = ("/usr/bin/git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
       "-c", "core.excludesFile=/dev/null")


def _run(sandbox, stage, command, expected=b"", *, read_only=False):
    try:
        with sandbox.command(command, sandbox.workspace, read_only=read_only) as (argv, descriptors):
            result = subprocess.run(argv, pass_fds=descriptors, env={}, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise IsolationUnavailable(f"isolation_{stage}_failed") from exc
    if result.returncode or result.stdout != expected:
        raise IsolationUnavailable(f"isolation_{stage}_failed")


def check() -> dict:
    """Run fixed probes using fresh canaries and no credentials or model dispatch."""
    with OfflineIsolation.create(b"", development_tools=True) as sandbox:
        ws = sandbox.workspace
        (ws / "module.py").write_text("value = 1\n")
        _run(sandbox, "git_initialization", (*GIT, "init", "-q", "."))
        _run(sandbox, "git_index", (*GIT, "add", "--", "module.py"))
        before = workspace_manifest(ws)
        _run(sandbox, "worker_python", ("/usr/bin/python3", "-c",
                  ("import module, py_compile, pathlib; assert module.value == 1; "
                  "assert py_compile.compile('module.py', doraise=True).startswith('/tmp/orch-pycache/'); "
                  "pathlib.Path('module.py').write_text('value = 2\\n')")))
        after = workspace_manifest(ws)
        changed = {p for p in before.keys() | after.keys() if before.get(p) != after.get(p)}
        if changed != {"module.py"}:
            raise IsolationUnavailable("isolation_worker_scope_mismatch")
        _run(sandbox, "reviewer_git_status", (*GIT, "status", "--porcelain", "--untracked-files=all"),
                  b"AM module.py\n", read_only=True)
        _run(sandbox, "reviewer_git_diff", (*GIT, "diff", "--no-ext-diff", "--no-textconv", "--name-only", "--"),
                  b"module.py\n", read_only=True)
        _run(sandbox, "reviewer_python", ("/usr/bin/python3", "-B", "-c",
                  "import module; assert module.value == 2"), read_only=True)
        _run(sandbox, "reviewer_write_denied", ("/bin/sh", "-c",
                  "if echo changed > module.py; then exit 1; fi"), read_only=True)
        _run(sandbox, "utility_targets", ("/bin/sh", "-c", "/usr/bin/printf ready | /usr/bin/cat"), b"ready",
                  read_only=True)
        if workspace_manifest(ws) != after:
            raise IsolationUnavailable("isolation_reviewer_scope_mismatch")
    return {"profile": PROFILE, "offline_boundary": "passed", "worker": "python_edit",
            "reviewer": "git_status_diff_and_python_read_only", "incidental_workspace_writes": 0,
            "hardened_subscription": "unqualified"}
