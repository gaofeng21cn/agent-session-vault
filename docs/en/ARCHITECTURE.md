# Architecture

This file owns system responsibilities, data flow, storage domains, and
invariants. It does not define configuration fields or operating procedures.

## Ownership

| Component | Owns | Does not own |
| --- | --- | --- |
| OPL Fleet | Approved node inventory, controller identity, routes, admission, job dispatch, artifact return | Projection semantics, Tokscale submission, archive contents |
| Agent Session Vault | Projection format and state, imported analytics history, managed Tokscale environment, stable recovery copies, multi-client archive lifecycle | Fleet inventory, live client state, provider billing truth |
| Tokscale | Usage calculation, official preview, external submission | Cross-machine discovery, source collection, archive lifecycle |
| Codex, Gemini CLI, OpenClaw, Antigravity IDE, ZCode | Authoritative live session roots and APIs | Analytics projection and Vault archive state |

Each responsibility has one owner. Session Vault consumes Fleet and client
interfaces without copying their control state.

## Application management

`opl-package.json` (`opl.package.v2`) owns the stable Package identity, display metadata, version,
skills, contribution handler (`app_contribution.py`), and declarative UI views.
Framework pins a reviewed owner commit or release package source and projects readback into
the shared application catalog. The
`development_only` publication status remains separate from software-management
compatibility and does not claim a stable artifact release.

The plugin runs `vault.py`, which dispatches directly to the shipped CLI owner.
It does not depend on a different version from the user's PATH. The review view
uses the existing `app_contribution.py` adapter. Install, update, and removal
belong to the native plugin manager; archive, prune, restore, and submission
remain explicit Vault operations. Removing software preserves all external data.
The runtime status view checks Python, Fleet, and npx availability without
reading user configuration or executing those tools. Per-feature prerequisites
remain separate from node access, archive coverage, and submission acceptance.

## Runtime Data Flow

```text
live client roots on controller
             |
             v
       local projection ----+
                            |
approved Fleet nodes        |       managed projection HOME
       |                     |               +
       v                     v               |
Fleet projection jobs -> imported projections + managed local extras
                                            |
                                            v
                                      one Tokscale run
                                      on controller
```

`sync fleet` is the only cross-machine path. Fleet selects approved candidates,
performs fresh admission, runs a self-contained projection job, and returns the
artifact. Session Vault verifies and imports that artifact below `import_root`
under the stable Fleet node identity.

The local controller projection and imported Fleet projections are kept in
per-machine `.raw/<client>` trees. The name `.raw` is a storage layout detail,
not a selectable view: the product exposes one managed Tokscale projection.

## Projection Contract

- Supported clients are Codex, Gemini CLI, OpenClaw, Antigravity IDE, and
  ZCode. Gemini history remains a separate client after the Antigravity rename.
- Antigravity IDE usage is refreshed through the official Tokscale
  `antigravity sync` RPC path using the same current package as submit. Vault
  projects the resulting usage-only cache and retains the previous cache when
  the IDE language server is unavailable. When the official RPC explicitly
  reports `trajectory not found`, Vault only handles the same confirmed stale
  local brain, conversation, and index candidates: it moves them into a
  recoverable quarantine with a manifest and retries the official sync once;
  recent or unproven sessions remain untouched.
- OpenClaw projection supports current per-agent SQLite (including WAL,
  zstd transcript rows, and database-held deleted/cold archives), legacy JSONL,
  compressed `.zst`/`.gz` history, and agent-owned Codex rollouts. SQLite is
  snapshotted read-only and reduced to model metadata and usage events; auth,
  conversation text, and tool output are excluded. The analytics cache retains
  past events when the client deletes them. Local and Fleet collectors share
  the same implementation. Extra roots preserve the exact agent-directory
  depth required by Tokscale's native SQLite discovery.
- Native Tokscale owns event/fork deduplication and reconciliation of Codex
  rollouts with transcript mirrors. The Codex projection preserves token
  counters from `token_count` and `token_usage_record`, response and thread
  IDs for attribution, and the model and service tier fields Tokscale reads.
  This lets Tokscale count a recorded response when its `token_count` is missing.
- ZCode's live SQLite database is read through SQLite backup. Vault exports
  only model, timestamp, session identity, and token counters as JSONL, then
  combines it with any legacy `.zcode/projects` JSONL history.
- Tokscale analytics preview and submission receive `projection_home` as
  `HOME`, with `CODEX_HOME` removed. The separate official Antigravity RPC
  cache refresh uses the real user HOME to reach the IDE and writes to a
  dedicated `TOKSCALE_CONFIG_DIR`; it does not perform analytics submission.
- `TOKSCALE_EXTRA_DIRS` contains the local projection, imported Fleet
  projections, and explicit local Codex namespaces carrying `sync-state.json`.
- Workspace `.codex` roots and client live roots never enter Tokscale directly.
- Projection imports are history-preserving. A source deletion does not delete
  an already imported usage record.
- Fleet projection state supports full initialization followed by validated
  deltas. A base-snapshot mismatch is rejected instead of guessed.
- The controller performs the only aggregate submit. Remote nodes project and
  return artifacts; they do not submit.

Projection data is derived and rebuildable from available sources. It is not a
full conversation backup.

## Storage Domains

| Domain | Role | Routine Tokscale input | Destructive authority |
| --- | --- | --- | --- |
| Live client roots | Authoritative client state | Never | Client owner only |
| Projection imports | Compact, history-preserving analytics input | Yes | Rebuildable; never used to delete live sources by itself |
| Managed local extras | Explicit append-only Codex ingestion | Yes | Vault-managed namespace only |
| Stable analytics | Packed, verified recovery copy of analytics and control files | No | Restore to a separate destination |
| Optional stable migration profile | Explicit copy of live session roots for machine migration | No | Requires quiescent clients; no live merge |
| Full-fidelity archive | Immutable objects, snapshots, catalog, verification, and receipts | No | Can authorize plan-driven pruning only with all other evidence |

Cloud-synced or NAS directories may host stable or archive data, but storage
location does not make them a live client root.

## Stable Analytics

The stable layer backs up projection imports, managed extras, Vault
configuration, and Tokscale custom pricing into an encrypted, deduplicated
`restic` repository (`<stable_root>/repo`). Every successful mirror writes a
verified manifest binding each item's `source_manifest_fingerprint` and
`restic_snapshot_id`. Restore refuses missing, unverified, or legacy
`tar-zstd-shards-v1` manifests and writes only below a separate destination.

This layer protects analytics continuity. Its optional live-session profile is
an explicit migration copy and remains separate from both routine Tokscale
inputs and the searchable archive.

## Full-Fidelity Archive

The archive scans the session and index files of Codex sources, the conversation
and brain files of explicitly configured Antigravity roots, Claude Code JSONL
files, explicitly configured OpenClaw roots, and explicitly configured file trees. It identifies a source by stable
machine identity and source root, stores all payloads inside a single `restic`
repository (`<archive.root>/repo`) with content-defined chunk deduplication,
zstd compression, authenticated encryption, and native repository locking,
publishes authenticated snapshot manifests binding each `restic_snapshot_id`,
and builds catalog segments for fast offline query and staging restore.

Antigravity stores regular non-symlink `.pb`, `.db`, `.db-wal`, and
`.db-shm` files directly under `conversations/` and regular non-symlink
files under `brain/`, excluding `brain/tempmediaStorage`. Conversation
filenames and `brain/<session-id>/` identify the session. Standalone regular
files directly under `brain/` are opaque archive records retained locally.
Antigravity derives times from `created_at` at the edges of the transcript
logs, reading the first line and up to 64 KiB at the end. Claude Code scans
regular non-symlink `.jsonl` files recursively, deriving the session ID from
the filename stem and times from JSONL edges. Both fall back to file mtime
for missing times.

OpenClaw (`openclaw_root`) scans regular non-symlink files under the root while
excluding runtime/tool/transient directories (`tools`, `deployment`, `tmp`,
`models`, `browser`, `npm`, `cache`, `locks`, `logs`, and nested `node_modules`,
`.tmp`, `tmp`, `thread-writer-locks`, `__pycache__`, `.venv`, `.git`), `.DS_Store`,
SQLite sidecars (`-wal`, `-shm`, `-journal`), and lock/seal/socket files.
Live SQLite databases (`.sqlite`, `.sqlite3`, `.db`, `.db3`) are captured via
read-only online `sqlite3.backup()`, normalized to `PRAGMA journal_mode=DELETE`,
and fail-closed verified with `PRAGMA quick_check(1)` so restored `.sqlite`
files are self-contained and immediately readable without `-wal`/`-shm` sidecars.
OpenClaw records are indexed by unit (`agent:<name>` under `agents/`, `openclaw:root`
for root files, or `openclaw:<top-dir>` otherwise), deriving event bounds from
`openclaw-agent.sqlite` `transcript_events` when present and falling back to
effective filesystem mtime.

Ordinary archive cycles do not rewrite or delete existing history. Deep
verification checks committed manifest checksums, `restic ls` member presence
and byte lengths, and `restic check --read-data` packfile integrity. Cycle
receipts report logical file reuse alongside `restic` data blob growth.

Explicit repository compaction and retention belong to `archive compact`, which
delegates to `restic prune` (or `restic forget --prune` when retention flags
are provided) followed by `restic check --read-data` and writes an immutable
owner receipt.

Existing NAS repositories created in the retired `agent-session-vault-archive-v1`
format are detected read-only via `archive legacy-status --json`. All write,
init, verify, restore, compact, and prune commands fail closed without mutating
or locking a legacy `archive-v1` directory so operators can initialize a fresh
`restic-v2` root and retain legacy v1 archives read-only until coverage is
verified.

The local archive-cycle lock and a persistent maintenance fence outside the root
prevent concurrent maintenance. Archive writes, pruning, compaction, and
restore refuse to run with a fence present.

Restore plans are digest-protected and always use staging mode. Local pruning
is a separate digest-protected plan that requires all of the following at plan
and apply time:

- current source identity, metadata, and checksums;
- deep verification of the referenced archive snapshots;
- current projection coverage for ordinary Codex JSONL candidates;
- a verified stable mirror covering projection imports;
- no live-session or external hard-link sharing;
- unchanged official Tokscale preview before and after deletion.

Antigravity pruning admits complete sessions per source and rechecks group
membership before deleting. Claude Code, OpenClaw, and file trees support
archive and staging restore only.

No snapshot, stable mirror, projection, or successful test alone authorizes
deletion.

## Non-Goals

- Maintaining machine inventory, routes, or artifact transport
- Offering multiple selectable Tokscale views
- Patching Tokscale or client upstreams
- Adding Antigravity CLI or DeepSeek Harness to Tokscale projections before the
  current official Tokscale package supports the source format and Vault approves it
- Treating provider billing as a Vault calculation
- Restoring directly into live client roots
- Keeping compatibility commands for retired workflows
