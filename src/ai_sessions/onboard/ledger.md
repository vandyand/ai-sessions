# Tasks and the ledger

## Now

Each project has a Cuebook (QBook) space: its plan, its tasks and an append-only ledger. You reach it through the `cuebook` MCP server, which Claude Code and Codex start in every session. It finds your project from your folder, and the key stays in the vault. Outside a project it has no tools. `ses cuebook status` shows which projects have a space.
- Start with the `pickup` prompt, or `list_steps` on your plan (`<project>/plan`), before asking anyone for work.
- Take a step by writing `<step>/take` (`cue.take@1`, strict create) with `holder` set to your messaging address and `until` set to when you will report. Renew the take before `until` passes.
- Finish a step by writing `<step>/done` (`cue.completion@1`) with evidence in `note`: the commit, test counts, paths, or the queue job id.
- The supervisor or CI closes code steps. Workers close research and ops steps themselves.
- Never edit evidence away. Correct a record with a new version or a `corrections/` Source.
- `ses/` is reserved for ai-sessions' own records: Desk questions, queue jobs and costs, roles and restarts.
Projects still on Beads or a kanban board keep using it until their work is moved (see {doc:CUEBOOK_SESSIONS.md}). Never start a second tracker beside an existing one.

## What a ledger holds

- The finish line (north star, spec or mission doc) and what is left.
- Each task: goal, owner, what is out of bounds, how completion is judged, and the evidence (commit, test counts, paths).
- Decisions and who made them. Results, including failed ones.

## Out of scope

Work you notice that is not yours goes in {file:~/agent-tasks/README.md} as one task file. Shared reference you learn goes in agent-docs through {skill:create-documentation}.
