# Rooms, External Worktrees, and Inbox Memory

## 1. `/orch-review` (Default Workflow) vs. `/orch-room` (Multi-Vendor Debate)

- **`agentmaxxing review`** computes `git diff` externally (filtered by `.orchignore`), runs `T1`/`T2` read-only reviewers without shell access, stages outputs off-repo, and invokes a synthesizer where **security and correctness override minimalism**. (Sandboxed test output is only supported via `run_review(..., test_command=...)` in Python, not as an `agentmaxxing review` CLI flag.)
- **`agentmaxxing room`** refuses to run with fewer than 2 distinct vendors (unless `--allow-single-vendor` is passed), holds Round 1 blind drafts outside the repo (`~/.orchestrator/runs/`), reveals rounds atomically to `.orchestrator/rooms/<id>/board.jsonl`, enforces `max_rounds` and `max_cost_usd` caps, and saves `.orchestrator/decisions/<id>.md`.

## 2. External Worktrees (`agentmaxxing worktree`)

Worktrees live **outside** the target repo at `~/.orchestrator/worktrees/<repo-slug>/<room>/<agent>` so IDE indexers, linters, and test globs never scan duplicate checkouts. Each seat declares disjoint file ownership globs in `ownership.json`, verified before merging in manifest order. Agents must commit in their worktree first: merge refuses uncommitted work, and cleanup refuses to discard unmerged work unless you pass `--force`.

## 3. Inbox-Promoted Memory (`agentmaxxing memory`)

Agents write only to `.orchestrator/memory/inbox/entries.jsonl` (backed by immutable `.orchestrator/memory/logs/raw.jsonl`). Curated truth in `.orchestrator/memory/shared/project-context.md` changes **only** via explicit `agentmaxxing memory promote <id>`.
