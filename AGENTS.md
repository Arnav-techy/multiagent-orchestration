# Rules for agents working in this repo

## Tests are required for new code
- Anything built from scratch (a project, feature, module, command or agent capability) needs both **unit tests** and **integration tests**.
- Unit tests cover the logic: normal cases, limits and bad input.
- Integration tests run the real parts together. Mocking every part is not an integration test.
- The work is not done until both exist, run and pass. If you cannot run one, say the work is incomplete and what is missing.
- A bug fix needs a test that fails without the fix.

## This project
- Run the tests with `python3 -m unittest discover -s tests` (requires `PyYAML`; `pytest` is not installed in the default system Python).
- Agents live in `library/agents/<category>/<name>.md`, imported skills in `library/skills/`, typed commands in `skills/`.
- After changing anything in `library/`, run `agentmaxxing antigravity install`. Never edit the generated files in `~/.gemini`.
- A new agent also needs a row in `skills/orch-squad/SKILL.md` and `library/agents/README.md`.
- `skills/security-audit/` is copied from Cloudflare. Do not edit it; see its `UPSTREAM.md`.
- Commit, push or delete only when the user asks.
