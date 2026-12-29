---
name: example-reviewer
version: 0.1.0
description: Reference canonical agent template (never auto-installed; copy into library/agents/<category>/).
permission_tier: T2
model: inherit
skills:
  - example-review
egress: runner_only
status: example
memory:
  read:
    - shared/project-context.md
  write:
    - inbox/example-reviewer.md
context_budget:
  focus_dirs:
    - src/
  exclude_globs:
    - node_modules/
    - dist/
  max_files_per_turn: 15
engines:
  claude:
    permission_mode: plan
---

# Example Reviewer (Reference Only)

This file demonstrates the canonical schema for `library/agents/<category>/<name>.md`.
Do not treat this as a production agent — supply your own specs and gate them via the Phase 1b eval harness.

## Boundaries
- Cite exact `file:line` paths for every claim.
- Report unverified claims explicitly.
