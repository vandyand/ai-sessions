# Environment

## Machines (from the job queue's machines.json)

{gen:machines}

The queue file: {gen:machines_path}. `cloudwork machines` shows live load and free capacity.
This PC loses power when overloaded. Keep heavy local work to one job at a time, through the queue.

## Access

- SSH aliases, keys and the two Tailscale profiles: {doc:SSH_TAILSCALE.md}. Never switch Tailscale profiles.
- AI subscriptions and which account each harness uses: {doc:AI_SUBSCRIPTIONS.md}
- GitHub CLI login: {doc:GITHUB_CLI_AUTH.md}
- Browsers: {doc:BROWSER_CDP.md} before any agent-controlled browser.
- Cloud VMs for coding agents: {doc:CLOUD_AGENT_SESSIONS.md}

## Shared folders

- Reference docs for agents: {file:~/agent-docs/README.md} (the index).
- Task files for work out of scope: {file:~/agent-tasks/README.md}
- Skills: ~/.claude/skills (Claude Code) and ~/.codex/skills (Codex). Start with {skill:session-setup}.
- New projects: {doc:CLOJURE_STANDARD/STANDARD.md} (default stack).
