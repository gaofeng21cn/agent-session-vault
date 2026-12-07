# Operations Guide

This guide owns supported command procedures, operational checks, receipts,
and destructive-operation boundaries. Configuration fields are defined in
[Configuration](CONFIGURATION.md); ownership and data flow are defined in
[Architecture](ARCHITECTURE.md).

## Prerequisites

- installation completed as described in the root README
- a readable local configuration
- OPL Fleet for cross-machine projection jobs
- `npm` and `npx` for Tokscale
- `restic` for deduplicated, encrypted stable storage and full-fidelity archives
- `bsdtar` and `zstd` for auxiliary cold-batch packages and `.jsonl.zst` inspection
- a mounted, writable archive root before archive operations

Use `--config <path>` before the top-level command when a non-default file is
required.

## Read-Only Inspection

Start every diagnosis with the narrowest relevant readback:

```bash
agent-session-vault config --json
agent-session-vault storage summary --json
agent-session-vault tokscale env --json
agent-session-vault archive list --json
```

`tokscale env` reports the managed projection environment. It does not refresh
any projection and does not run Tokscale.

## Refresh Projections

The routine cross-machine command refreshes the controller projection, asks
OPL Fleet to run the projection job on every approved candidate node, imports
returned artifacts, and reports one result per node:

```bash
agent-session-vault sync fleet --json
```

Read the per-node `results[].status` values. A node that Fleet cannot admit or
complete remains visible with its Fleet payload; it does not acquire a second
machine configuration in this repository.

Refresh only the current machine when diagnosing local inputs:

```bash
agent-session-vault sync local-home-projection --json
```

For a volatile Codex home that is outside the normal live roots, ingest it
explicitly into managed, append-only extras:

```bash
agent-session-vault sync local-codex --source /path/to/runtime-root --json
```

Use repeated `--source` or `--source-glob` options for multiple explicit
sources. Missing sources are returned in `missing_sources`; they are not
silently discovered from old runtime or cold-archive layouts.

## Run Tokscale

Inspect the effective projection-only environment first:

```bash
agent-session-vault tokscale env --json
```

Run the official Tokscale preview against that view:

```bash
agent-session-vault tokscale exec -- submit -c codex,gemini,openclaw,antigravity,zcode --dry-run
```

Everything after `--` is passed to Tokscale. By contrast, placing Vault's
`--dry-run` before the separator only prints the `npx` invocation:

```bash
agent-session-vault tokscale exec --dry-run -- submit -c codex,gemini,openclaw,antigravity,zcode
```

Except for Vault's command-printing dry run, `tokscale exec` refreshes the
current HOME projection before invoking Tokscale. Do not run a naked
`tokscale` command because that bypasses the managed HOME and extra roots.

When a manual run requires a specific package, pin it for that invocation:

```bash
AGENT_SESSION_VAULT_TOKSCALE_PACKAGE=tokscale@<version> \
  agent-session-vault tokscale exec -- submit -c codex,gemini,openclaw,antigravity,zcode --dry-run
```

## Daily Aggregate Submit

The scheduled job runs a NAS preflight before any write. It verifies the
`Personal-Drive` mount, archive identity, and configured `archive/stable/staging`
paths. SMB path checks run in an isolated worker with a 45-second hard timeout;
`status: blocked` or a timeout stops the job before submission and reports the
failing `phase` for file-access recovery. The real submit command is allowed
only after the preflight returns `status: ready`.

The operational entrypoint refreshes local and Fleet projections, validates
the resulting view, resolves the current Tokscale package, checks a new submit
contract with official help and preview, and submits once from the controller:

```bash
agent-session-vault ops daily-tokscale --mirror-stable --json
```

This is a real external submission. Run it only when submission is intended.
Before projection, the runner uses that current package to refresh Antigravity
IDE's official RPC cache on each available node. An unavailable Antigravity
language server is reported as `skipped_unavailable` and does not discard the
previous cache. When the official log explicitly reports `trajectory not found`,
the runner moves confirmed stale local candidates into a recoverable quarantine
with a manifest and retries the official sync once; recent or unproven sessions
are left in place. The receipt records the repair and retry evidence under
`source_sync.antigravity.repair` and `attempts`. ZCode SQLite is snapshotted and converted to usage-only JSONL;
conversation content is not copied from the database.
If an OpenClaw `transcript_events` row has neither event text nor a compressed payload, the projection skips that payload-less row and continues with decodable events. A projection-version change rebuilds the OpenClaw cache.
It uses a process lock and writes `current.json`, per-run logs, and a terminal
`receipt.json` below the configured file's `ops/daily-tokscale` directory unless
`--run-root` overrides it.

Treat only `status: confirmed` plus the current receipt's statistics as a
confirmed run. `already_running`, `failed`, `unconfirmed`, and
`incomplete_receipt` are not equivalent to submission success. A stable mirror
warning does not invalidate an already confirmed submit; inspect
`stable_mirror.status` separately.

When Tokscale reports Codex rollouts with activity but missing counters, the
receipt includes `local_usage_estimate`. Vault estimates their tokens from
comparable metered rollouts in the same projection and includes the combined
total for local reporting. It checks the reported scan size and reuses per-file
summaries while the files remain the same. If there is a scope mismatch or
insufficient evidence, the estimate is marked unavailable. Tokscale receives
the recorded counters and calculates costs with the configured pricing
overrides. Local estimates appear only in the Vault receipt.

When `--mirror-stable` is requested and the local projection succeeds, the
runner attempts the stable mirror on every terminal path, including Fleet
discovery or submit failure. The mirror covers projections available before the
failure. Mirror success does not confirm delivery to Tokscale, and mirror
failure does not replace the primary run result. A transport interruption after
sending a request leaves delivery unknown; the runner never retries a real
submit automatically.
For an unconfirmed submit, `tokscale.submit_error` retains the CLI's error and
transport detail (when present), also included in `error.message`. Pricing
warnings are not submission failures. The full `submit_log` remains the source
for further diagnosis; a server error does not establish whether data was stored.

The local scheduler should call one fixed launcher script rather than assemble
the business command in its prompt. That script owns the required working
directory, read-only HTTPS probe, unchanged NAS preflight, exact Python detached
launcher invocation, launch lock, and durable launch record. Only read-only
connection probes may retry. It reattaches to a live or unresolved original
launch and exposes a read-only status operation bound to that runner's receipt
and actual exit code. GET response 405 from the submit endpoint proves only that
the HTTPS connection works; it does not prove POST delivery. Deployment paths,
machine identities, logs, and scheduler configuration stay outside the repository.

## Stable Analytics Recovery

Preview and then create a packed, verified restore copy of imports, managed
extras, configuration, and Tokscale custom pricing:

```bash
agent-session-vault storage mirror-stable --dry-run --json
agent-session-vault storage mirror-stable --json
agent-session-vault storage migration-plan --json
```

Restore only from a verified stable manifest and always into a separate
destination. Existing target item paths are rejected:

```bash
agent-session-vault storage restore-stable \
  --dest-root /path/to/restore-staging \
  --json
```

Use repeated `--label` options to restore selected items. The default stable
profile is analytics continuity. `--include-live-sessions` is an explicit
migration copy, not a routine Tokscale input and not a substitute for the
archive catalog. Stop client writers before using that option.

## Full-Fidelity Archive

Initialize the configured archive root once, then run the cadence-aware cycle:

```bash
agent-session-vault archive init --json
agent-session-vault ops archive-cycle --due-only --deep --json
```

`--due-only` starts a cycle early when a Codex `archived_sessions` file
is new or changed, when a nonempty Antigravity or OpenClaw source has no
deep-verified snapshot, or when an existing OpenClaw source's latest snapshot
fails deep verification. Once the Antigravity source has a snapshot, a new or changed file
triggers a cycle when both its mtime and session end meet the source's cold
threshold. Subsequent OpenClaw runs follow `cadence_days`. Coverage is measured
against the source's latest deep-verified snapshot. Other runs follow `cadence_days`.

The cycle scans configured archive sources, backs up captured files into the
`restic` repository (`<archive.root>/repo`), commits authenticated snapshot
manifests, writes catalog segments, performs deep verification (`restic ls` +
`restic check --read-data`), and writes receipts. It never prunes local
sources. `not_due` means no early trigger applied and the fallback cadence
has not elapsed. It is a successful no-op. `partial` requires
inspection and returns a non-zero exit.

`restic` provides content-defined chunk deduplication, zstd compression,
authenticated encryption, and native repository locking. Moving a conversation
from `sessions` to `archived_sessions`, or repeating fixed sources, adds zero
new data blobs; cycle receipts report both logical file reuse (`reused_files`,
`reused_logical_bytes`, `historical_reused_files`, `same_cycle_reused_files`)
and `restic` blob telemetry (`restic_data_blobs`, `restic_data_added_packed`).
Scheduled maintenance checks that the reuse counters are present, nonnegative
and consistent before creating any prune plan.

### Repository compaction and retention

After user authorization for storage optimization, run `archive compact` to
delegate compaction or retention directly to `restic prune` /
`restic forget --prune` followed by `restic check --read-data`:

```bash
agent-session-vault archive compact --dry-run --json
agent-session-vault archive compact --json
agent-session-vault archive compact --keep-last 8 --json
```

When retention flags (`--keep-last`, `--keep-daily`, `--keep-weekly`,
`--keep-monthly`) are provided, retention is evaluated per host and per
`source:<source_id>` tag, then pruned and deep-verified (`restic check --read-data`)
before writing an immutable owner receipt.

### Legacy `archive-v1` detection

Existing NAS repositories created with the retired `agent-session-vault-archive-v1`
layout are detected read-only without mutating or locking the directory:

```bash
agent-session-vault archive legacy-status --json
```

All write, init, verify, restore, compact, and prune commands refuse to touch a
legacy `archive-v1` root. Configure a fresh `[archive].root` for `restic-v2`,
run `archive init` and `ops archive-cycle --no-due-only --deep`, and retain the
legacy v1 directory read-only until coverage is verified.

Inspect repository-wide deduplication and storage statistics read-only:

```bash
agent-session-vault archive content-status --json
```

This authenticates committed snapshot metadata and queries `restic snapshots`
and `restic stats` (`raw-data` and `restore-size`) without modifying repository
state.

`archived_sessions` Codex `.jsonl.zst` files are included as opaque
full-fidelity members and are not added to the Tokscale projection. They can be
pruned after the same deep archive and restore checks when they are cold; the
Tokscale dry-run must remain unchanged before and after the operation.

During snapshot construction, the cycle copies each Codex file into a private
capture from an open descriptor, bounded by the size observed at open. Hashing,
parsing and staging all use that same copy. A change detected during copying
is recorded as an `unstable` warning. Codex can move a captured session from
`sessions` to `archived_sessions` while the cycle continues. A move immediately
before capture is resolved only to the exact archived filename and recorded as
a `relocated-during-capture` warning.

Antigravity capture copies SQLite files and their sidecars, as well as files
modified in the last 24 hours. Older non-SQLite files use same-volume
hard links when available and fall back to copies on link failure. OpenClaw
capture creates consistent standalone copies of live SQLite databases via
read-only `sqlite3.backup()` normalized with `PRAGMA journal_mode=DELETE` and
verified by `PRAGMA quick_check(1)`, copies recent non-SQLite files within 24 hours,
and hardlinks older static non-SQLite files when available. A linked
member shares its inode with the live file until staging is removed. Publication
checks Antigravity and OpenClaw staged checksums before committing the manifest.

Snapshot construction or publish failures return terminal JSON with
`status: "failed"`, failing phase `reason`, `error`, and the exact
`staging_root`, with a non-zero exit. Existing cycle staging is never
overwritten. `receipt_path` identifies the successfully written cycle receipt;
only the detached runner records the real process exit code.

A `verified` cycle removes the exact cycle staging directory it created before
writing verified state and its receipt. The terminal JSON reports
`staging_cleanup: "removed"`. A cleanup failure returns `partial` with
`reason: "staging_cleanup_failed"`; any remaining staging is left for diagnosis.
Cycles that do not verify all sources do not attempt cleanup. If writing state
or receipts fails after cleanup succeeds, staging has already been removed;
inspect the published snapshots. Manual `archive publish` does not remove a
caller-provided staging root.

The equivalent manual stages are available for recovery and diagnosis:

```bash
agent-session-vault archive snapshot --json
agent-session-vault archive publish --staging-root /path/from/snapshot-output --verify-staged --json
agent-session-vault archive verify --snapshot <snapshot-id> --deep --json
agent-session-vault archive catalog-rebuild --json
```

Query by time, machine, session, or source as needed:

```bash
agent-session-vault archive list --client antigravity --session-id <session-id> --json
```

Both `archive list` and `archive plan-restore` default to `--client codex`.
Choose `antigravity`, `claude`, `openclaw`, or `files` to filter by client, or use
`--client all` to query or plan across clients.

For a one-time historical import, use a separate configuration with explicit
source roots, then the same snapshot, publish, deep-verify, and staging-restore
commands. A `file_tree` source stores supporting files in the same archive as
`client = "files"`; query or plan their restore with `--client files`. Keep the
recurring configuration pointed at live session sources. Retire old containers
only after their contents are covered and a restore succeeds; imported
analytics projections must not be described as complete conversations.

## Staging Restore

Build a digest-protected plan from the archive catalog, review it, then restore
to a staging directory:

```bash
agent-session-vault archive plan-restore \
  --destination /path/to/restore-staging \
  --client antigravity \
  --session-id <session-id> \
  --plan-path /path/to/restore-plan.json \
  --json
agent-session-vault archive restore --plan /path/to/restore-plan.json --json
```

Restore verifies archive membership, file checksums, and OpenClaw non-empty SQLite
integrity (`PRAGMA quick_check(1)`), and writes to a separate staging directory.

For fast recall, `archive pull` combines planning and verified restore into one command:

```bash
# 1-command staging recall (all clients, including OpenClaw SQLite)
agent-session-vault archive pull \
  --destination /path/to/restore-staging \
  --client openclaw \
  --session-id openclaw:state \
  --json

# Strict non-clobbering single-session in-place recall (Codex archived_sessions, Antigravity, or Claude Code)
agent-session-vault archive pull \
  --in-place \
  --client antigravity \
  --session-id <session-id> \
  --json
```

`--in-place` rejects OpenClaw, `all`, `files`, missing `--session-id`, `--collision-policy overwrite`,
existing local targets, symlinks, and cross-machine snapshots. For Codex it recalls only
`archived_sessions` members and never modifies `sessions/` or `session_index.jsonl`.

## Local Pruning

Session pruning and the cold-data cleanup below are destructive workflows. Ensure
candidate files have no active writers, create and review a plan, then apply that exact plan:

```bash
agent-session-vault archive prune-plan \
  --plan-path ~/.config/agent-session-vault/prune-plans/current.json \
  --json
agent-session-vault archive prune-apply \
  --plan ~/.config/agent-session-vault/prune-plans/current.json \
  --json
```

Pruning requires coverage by a current, deeply verified archive snapshot,
a verified stable imports mirror, and an official Tokscale dry-run. A failed
deep check on the latest committed snapshot blocks pruning. Codex
candidates are cold `archived_sessions` files. Ordinary JSONL also requires
its current projection file. Opaque `.jsonl.zst` members are eligible without
one. Codex candidates with hard links shared with live sessions or external
paths are excluded.

Antigravity candidates enter the plan as complete sessions within each source.
The archive must match every member's bytes and SHA-256. Every member's mtime,
the session end and the `brain/<session-id>` directory mtime must meet the
cold threshold. An unstable warning for that session, a symlink, or a file
with more than one hard link excludes the whole session. The stable imports
mirror and Tokscale dry-run provide analytics evidence for Antigravity.
Claude Code, OpenClaw, and file trees are archive and restore sources.

Apply rechecks the digest, source metadata and checksums, archive snapshots,
stable coverage, Tokscale dry-run and Antigravity group membership before
deleting. It removes empty directories below the pruned Antigravity
`brain/<session-id>` trees, including each empty session directory, and
preserves `brain/` and `conversations/`. It then checks Tokscale parity and
writes a receipt. If any prerequisite changes, generate a new plan through
the CLI.

## Biweekly Maintenance And Cold Archives

Authorized local schedules use one entrypoint instead of reconstructing session stages:

```bash
agent-session-vault ops archive-maintenance --json
agent-session-vault ops archive-maintenance --status --json
```

The first command checks NAS readiness and launches the maintenance runner through
local `~/.config/agent-session-vault/run-detached.py`, maintained in
[`scripts/run_detached.py`](../../scripts/run_detached.py). Every stage reserves one
launch and records its own PID, stdout, stderr and actual `exit_code`. Startup and
supervisor errors have separate evidence and never fabricate a business exit code.
`--status`, optionally with `--run-dir <run-directory>`, is read-only; it does not
resume, relaunch or delete. An unknown outcome, live runner or unfinished cold stage
blocks a new maintenance run until the original evidence is reconciled.

The runner invokes `archive-cycle --no-due-only --deep` once, then prune-plan only
after verification. It exclusively captures the newly generated plan as the run's
`prune-plan.json`, checks creation time, ID and digest, and applies that exact copy
once. An empty plan skips only prune-apply. NAS preflight runs before each stage;
any failure or unverified outcome stops the workflow. It never submits Tokscale,
refreshes stable to bypass a guard, or replaces the external biweekly scheduler.

After the session runner exits `0/session_verified`, launch each following stage
once through the same detached launcher:

```bash
agent-session-vault ops cold-inventory --run-dir <run-directory> --json
agent-session-vault ops cold-plan --run-dir <run-directory> --decisions <run-directory>/decisions.json --json
agent-session-vault ops cold-pack --run-dir <run-directory> --json
agent-session-vault ops cold-cleanup --run-dir <run-directory> --json
```

`ops cold-*` (`session_gate`) accepts either a same-run `archive-maintenance` stage OR
a recent verified standalone `archive-cycle` state (`archive-cycle-state.v1`) backed by
verified NAS snapshot metadata and a matching `archive-cycle` NAS receipt with valid dedup counters.

Inventory measures whole deliverables, session directories and run batches using
the run time minus 30 days and the latest batch mtime, ctime or creation time. A
recent root is retained without traversing old dependencies inside it. Scope is
limited to visualizations, generated_images, independent recovery/backup history,
RedCube workspaces, automation history batches, old standalone releases and
marketplace `.staging` sub-batches. Databases, live sessions, analytics inputs and
current controls are excluded. Every category has a summary, including empty ones.
Scanning does not follow symlinks. A linked RedCube workspace root is listed as
retained while the other categories continue. Cross-volume trees, special files and active-lock
material are retained.

AI reviews purpose, whole-batch completion, current pointers, processes and current
work, then writes decisions in the persistent run directory. See
[`config/codex-cold-decisions.example.json`](../../config/codex-cold-decisions.example.json).
Each selected batch requires completion and reference explanations plus persistent
evidence paths. Runtime batches additionally require `retired_runtime: true`.
Unselected or uncertain material stays local; an empty `archive` list is normal.
Code enforces actual scope, current control references (including extensionless
IDs), processes and open files. Asset search hits or input errors retain the asset
group. The actual CLI/current release and the two most recent other releases stay
local, together with any other referenced release.

The plan binds the run's inventory/decisions SHA-256 and records absolute sources,
whole-batch boundaries, coldness, counts, logical bytes, per-file hashes and metadata.
Pack and cleanup require the plan SHA-256 from this run's original runner output;
old plans are not reused. Sources and references are rechecked before/after packing
and before moving. TAR uses an explicit file list and `--no-recursion --no-xattrs
--no-mac-metadata --no-acls --no-fflags`, writing to an exclusive per-run named file
to avoid macOS compressed-stdout padding. One decode verifies paths, structural
members, content hashes and logical hardlink contents, followed by an actual sample
restore into independent run staging.

Immutable packages go beside the configured archive root under
`auxiliary/codex-home-archives/<run-id>/`; manifests and receipts go under
`operations/space-optimization/<run-id>/`. Empty categories produce no packages.
Cleanup checks NAS packages, source bytes, evidence and references again, moves to
the same-volume exclusive `.Trash/codex-cold-<run-id>/`, verifies all moved content,
then purges only the exact set. File deletion uses no-follow directory descriptors;
directories use `rmdir`, never arbitrary recursive removal. Changes, permission
errors or unknown outcomes stop immediately, retaining sources, packages, Trash and
per-item progress. Deletion is not retried and other user Trash is untouched.

`space-before.json` and the cleanup receipt record directory allocation, volume
available bytes and read-only database sizes separately. Logical purged bytes are
not physical SSD recovery: APFS snapshots and concurrent writes affect volume
changes. This workflow does not maintain databases or remove system snapshots.
Restore the relevant TAR into a separate directory and verify relative paths, bytes
and hashes against `cold-plan.json` before deciding how to retrieve the material.

## Read-only archive review

Use the same owner data in an Agent response or the shared OPL view:

```bash
agent-session-vault archive review --json
agent-session-vault archive review --plan /path/to/prune-plan.json --expected-revision <plan_digest> --json
agent-session-vault archive review --plan /path/to/prune-plan.json --receipt /path/to/receipt.json --json
```

`review` reads current stable coverage and an existing restore or prune plan. It
validates the plan digest and rejects a different requested revision. Prune
review checks current local source identity, stable imports coverage, and archive
object checksums; it shows the exact snapshot IDs. Deep member verification and
Tokscale parity still run in `prune-apply`. A review is not execution approval.

The shared `vault.archive.review` view uses `agent.session.vault.v1#review` with
optional absolute `config_path`, `plan_path`, `receipt_path` and
`expected_revision`. Its adapter calls the same Python owner, exposes no actions,
and does not create plans, receipts or runtime state. The descriptor is a
`development_only` source integration; it does not claim a published or installed
carrier. The source tree must contain its `src/` package alongside the adapter.

When a prune plan is selected, matching owner receipts are read automatically.
A partial/failed/unknown receipt stays distinct from the current source checks;
a missing file alone does not prove deletion by that operation. Compare the
receipt with the displayed remaining sources and recorded archive snapshots
before creating a new plan through the existing CLI. Refresh and reopen never
retry an operation. Restore plans remain bound to their staging destination and
collision policy.
