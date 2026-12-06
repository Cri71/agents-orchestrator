# Secure execution preflight

Phase 10B adds a verified offline development boundary and role probes. Hardened subscription dispatch remains unqualified. The offline probe and existing ordinary shared-edit receipts confer no authority to run a hardened model invocation.

## Trust boundary

The trusted host runs the reviewed installed Orch, reads the reviewed Registry and verification receipts, and owns the recorder, evidence signing and ingestion. Treat the candidate checkout, repository configuration, dependency scripts and anything the candidate runs as untrusted. Stage only reviewed source in a fresh, private, operator-owned directory. Keep the trusted installation, receipts, login, evaluator, Stores, archive, other checkouts and Windows mounts outside that directory.

The ordinary subscription path runs Orch on the host, launches a credential-bearing Codex parent with a read-write root bind and a read-only login bind, and then relies on the Codex native tool sandbox. The tool configuration grants workspace writes and minimal filesystem reads while denying the private runtime, original login and host process view. The parent still has the host filesystem and ordinary network. The account probe mounts the login read-only and requests no refresh. Existing CLI and qualified-invocation checks bind the executable and scope. This path is suitable only under the existing ordinary execution trust policy.

The offline path uses the existing Bubblewrap launcher with separate mount, process and network namespaces and a seccomp filter that denies socket creation and io_uring setup. It clears inherited environment variables and passes only stdio and the filter descriptor. The child sees private temporary storage and the explicitly mounted system tools and workspace. The host retains the recorder and evaluator. The Worker probe receives a writable staged copy. The Reviewer receives the workspace read-only and runs Git status, diff and Python in that copy. The trusted probe disables external diff, textconv, filesystem monitors and Git hooks, and reads neither host Git configuration nor host credentials. Arbitrary Git commands in a candidate checkout still obey the sandbox and should not be used as the trusted scope oracle. Validate the workspace from the operator side after all candidate processes exit.

On the audited WSL host, `/usr/bin/cat` and `/usr/bin/printf` resolve into Ubuntu's coreutils directory under `/usr/lib/cargo/bin`. The opt-in offline profile checks ownership and executable type, then binds each resolved target read-only. It leaves the existing prospective-fixture launcher defaults intact. A credential-free Codex 0.174.0 sandbox probe with the reviewed native read grant executed Git 2.53.0, Python 3.14.4, cat and printf. That local probe does not explain the Phase 10A Reviewers' tool-availability reports.

## Run the call-free check

On unprivileged x86-64 Linux or ordinary WSL with Bubblewrap, usable user namespaces and libseccomp:

```sh
orch routing isolation-check
```

This command uses fresh, disposable staged files and opens no Store. It verifies launch and role behavior by executing the actual tools. It reports fixed stage categories and never opens the saved login. A success reports `hardened_subscription: unqualified` until the production parent and provider transport are qualified. Continue to use `orch routing capabilities --json` for ordinary Codex runtime inspection. The ordinary execution, routing and evidence CLI paths need no configuration changes.

The opt-in offline environment redirects explicit bytecode compilation to a private cache, inhibits incidental Python bytecode, and defaults pytest's cache to the private temporary namespace. Use `python -B` when a trusted check also uses isolated Python mode. Those controls are hygiene, and a process can deliberately override them inside its writable workspace. The host inventory covers ignored files, untracked files, link identities and modes. It rejects hardlink aliases, submounts, special files and oversized or unreadable snapshots. Verification requires an exclusive quiesced workspace. Retain unexpected artifacts and record integrity failures before any cleanup. The Stage 4 and Phase 7A bytecode failures remain historical failures. Available evidence does not identify the responsible process with certainty.

The existing lifecycle logic still uses bounded cleanup and process-group termination for isolated subprocesses. Bubblewrap also ties the sandbox to its parent. The Phase 10B stderr regression reproduces a stalled subprocess when a single line overflows the stream reader. Chunked drainage retains only a bounded tail and lets the child complete. This does not establish the cause or resolution of the earlier Python 3.10 destructor warning.

## Local timing

In 25 credential-free ordinary WSL samples, median/p90 was 9.377/10.430 ms for a direct Python process and 14.058/15.217 ms through the offline launcher, including mount and namespace setup and teardown. Creating and probing a fresh launcher took 14.786/15.621 ms. The complete role preflight took 198.861/207.144 ms. The run used fixed local fixtures. Provider transport, model execution and evidence ingestion are outside these measurements.

## Qualification and recovery gates

Before implementing or authorising a credential-bearing hardened invocation, qualify the actual pinned Codex in a closed parent filesystem, with a separate native nested sandbox and private runtime. The candidate must be unable to see the parent's login, inherited descriptors, provider relay or host services. A fail-closed provider transport must restrict destinations, validate DNS and dialed addresses, and cover HTTPS and secure WebSocket behavior with disposable fixtures. Phase 8C demonstrated a disposable private namespace and restricted CONNECT path for an older runtime. Its real edit verification failed and the retained diagnostics do not establish the cause. A successful offline probe cannot qualify the transport, and sharing the host network would violate the intended boundary.

After an independently reviewed parent and transport integration is available, bind launcher identity, mounts, network and tools to a new receipt scope alongside the existing executable, Registry and account binding. Repeat call-free checks for the exact binary and scope. With fresh operator approval, use one High shared-edit verification and stop on failure. Only after a scoped receipt is applicable, authorise one reversible ordinary Rules run with a mandatory High Reviewer and live exploration disabled. Independently verify function and workspace integrity, then verify sealed publication, ingestion and label attachment. At the previously qualified USD 0.065 quote this expects four launches total, with a ceiling of five including one possible Planner retry. The indicative estimates are USD 0.260 and USD 0.325. There is currently no supported command that launches a genuine hardened verification. The ordinary verification command produces an ordinary receipt only.

For rollback, omit the call-free development probe and use the pre-existing ordinary path in its qualified scope. Retain evidence and the compatible reader. The phase does not require a schema or evidence change. Namespace isolation assumes a trustworthy kernel, Bubblewrap, system libraries, interpreter and reviewed host executor, and an exclusive workspace without hostile concurrent host writers. It does not eliminate trusted-runtime and supply-chain risks.

Phase 10C should start only after the credentialed parent, transport and new receipt are qualified. Stage a separate candidate checkout and a small reversible change, with explicit file ownership, bounded launches, a required Reviewer, and independently frozen evaluation. Genuine Low Worker dispatch and scope-clean controlled exploration remain separate outstanding acceptance criteria.
