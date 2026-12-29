# 3-Arm Deterministic Evals and Safe Upstream Imports

## 1. Importing Upstream Skills (`agentmaxxing import`)

`agentmaxxing import` clones or reads an upstream repository at a pinned commit hash, records its license and body SHA-256, strips executable `hooks/`, `scripts/`, and always-on editor rule directories, and sets `disable_model_invocation: true`.

```bash
agentmaxxing import https://github.com/DietrichGebert/ponytail --skill ponytail-review --category discipline
```

Re-running on an existing item prints a unified diff without overwriting unless `--update` is passed.

## 2. 3-Arm Deterministic Eval Gate

Every candidate agent or skill should prove value over baselines across `n >= 5` runs per case using deterministic `file`, `line`, and `category` ground truth (no LLM judge):

1. `bare_vanilla` (isolated settings)
2. `vanilla_generic` (+ one-line generic review instruction)
3. `candidate` (profile/agent/skill under evaluation)

```bash
agentmaxxing eval my-reviewer --category seeded_bugs --runs 5
agentmaxxing promote my-reviewer --profile sprint --engine claude --eval-report evals/reports/my-reviewer-claude.json
```

Promotions are recorded **per engine** (`engine_status`). Unscorable roles (UX, design, docs) can be promoted via `agentmaxxing promote <item> --profile <p> --engine <e> --manual-accept`.
