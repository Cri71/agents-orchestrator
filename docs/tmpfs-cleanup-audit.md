# Read-only WSL tmpfs cleanup audit

The reported mount exhaustion is capacity pressure from allocated tmpfs
blocks, rather than an inode or root filesystem limit. No host files were
deleted and no processes were stopped. Reclamation below requires explicit
operator approval and a fresh maintenance scan. Cache cleanup never acts
on these old unmanaged paths.

The following exact paths were owned by the operator (UID 1000). The
inspection used allocated bytes, file metadata and structure, completed
test/deployment records, and scoped `lsof +D` checks. No open handles were
reported for these targets at inspection. A quiet handle check alone is
insufficient to prove disposability.

| Exact path | MiB | Classification and supporting evidence |
| --- | ---: | --- |
| `/tmp/orch-finalization-verified.HHrbot1Y` | 1,953 | **Archive required.** The finalization run's `verified-matrix-temp.txt` names this exact path. Three Python pytest basetemps and fixture homes contain generated repositories and test execution/evidence DBs. Archived test logs and the verified installed wheels permit reproduction, but the nearby archive is an earlier matrix, not this raw verified matrix. Twelve linked worktree registrations point inside this tree. |
| `/tmp/orch-comparative-full.bw8Xw48Z` | 692 | **Archive required.** A comparative pytest basetemp with generated repos and synthetic execution/evidence DBs. The batch runner's comparative validation report records the test scope and reviewed wheel; the raw tree is not verified as duplicated elsewhere. Four linked worktree registrations point inside this tree. |
| `/tmp/orch-comparative-final-installed.KrfqUoYp` | 692 | **Archive required.** A comparative pytest basetemp with fixture DBs and internal worktrees. The final installed comparative log records storage-related errors, so retain raw failure diagnostics before any later reclamation. |
| `/tmp/orch-comparative-installed.ERWJnfAX` | 375 | **Archive required.** The completed installed comparative suite consists of generated test fixtures, receipt simulations and isolated databases. Keep raw artifacts if their archived copy has not been verified. |
| `/tmp/orch-routine-handoff-target.V5CewIO8` | 333 | **Archive required.** Named by the finalization audit's `target-temp.txt`. The test basetemp contains simulated receipts and execution/evidence DBs. |
| `/tmp/orch-pr92-lifecycle.n5PY39gP` | 334 | **Archive required.** The PR 92 deployment script creates this directory for its isolated lifecycle pytest run. Synthetic verification artifacts and generated workspace clones are present. |
| `/tmp/orch-comparative-target.gTCcpR0Q` | 269 | **Archive required.** Generated targeted comparative constraints and simulated dispatch artifacts. Original test cases and wheel are reusable, but raw result uniqueness has not been disproved. |
| `/tmp/orch-postmerge.h79KODSU` | 249 | **Archive required.** Post-merge test tree, fixture home and public test script with copied execution/evidence DBs and receipts. Do not extract any supplied credential/configuration files for reuse. |
| `/tmp/orch-window-a.8IQJqwxh` | 338 | **Recovery required.** Separate preflight and execution checkouts, each with a Git repository. Historical Window A recovery records exist. Excluded until the execution owner separately proves they are unnecessary. |
| `/tmp/pytest-of-$USER` | 764 | **Unknown at root level.** Pytest's rotating workspace root contains several independent test sessions and a current symlink. Excluded as a unit. |
| Other unmatched historical roots | not counted | **Unknown.** Prefix, owner and age do not establish disposal. |

None of the first two paths had a `pyvenv.cfg` or a Git worktree backlink
outside its own tree. Their allocated data totals **2,773,794,816 bytes
(about 2.58 GiB)**. They are the first archive-and-reclaim allowlist.
An internal worktree remains part of the forensic archive, rather than a
relocatable working checkout. Before reclaiming, recheck both directions
of every worktree link, that no nested mounts or **external** Git
registrations depend on either tree, and that the recorded owner and inode
still match. Remove an externally registered worktree only through its
owning Git repository after separate review. Neither `mv` of a live
virtual environment nor relocation of a registered worktree is a deployment
strategy.

## Exact initial allowlist and later commands

Only the following two roots are selected. Archive to a verified disk-backed
location under a private directory. The comparison is against the originals.
The final removal commands must stay a separate explicitly approved action.

```sh
umask 077
dest="$HOME/.cache/orch-reclamation/phase-11-5-1"
install -d -m 700 "$dest"
df -hP "$dest" /tmp
lsof -w -nP +D /tmp/orch-finalization-verified.HHrbot1Y
lsof -w -nP +D /tmp/orch-comparative-full.bw8Xw48Z
# No lsof output and exit 1 are the expected quiet result.
stat -c '%u %a %i %n' /tmp/orch-finalization-verified.HHrbot1Y /tmp/orch-comparative-full.bw8Xw48Z
# Inspected inodes: 2005307 and 2196764, each uid 1000 and mode 700.
tar --one-file-system -C /tmp -cf "$dest/finalization-verified.tar" orch-finalization-verified.HHrbot1Y
tar --one-file-system -C /tmp -cf "$dest/comparative-full.tar" orch-comparative-full.bw8Xw48Z
tar -C /tmp -df "$dest/finalization-verified.tar"
tar -C /tmp -df "$dest/comparative-full.tar"
(cd "$dest" && sha256sum finalization-verified.tar comparative-full.tar > SHA256SUMS && sha256sum -c SHA256SUMS)
```

After the archive checks pass, the owner explicitly approves these exact
paths, and the quiet handle, inode, ownership and mount checks are repeated:

```sh
rm -rf --one-file-system -- /tmp/orch-finalization-verified.HHrbot1Y /tmp/orch-comparative-full.bw8Xw48Z
df -hP /tmp
```

This plan preserves raw fixture data on disk and does not import it into
any benchmark or production Store.
