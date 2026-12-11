# The sessions framework

`ses` and `sessions` are the same program (ai-sessions). It browses, starts, resumes and connects Claude Code, Codex, OpenCode and Grok sessions.

## Handles

Each session gets a handle: PROJECT-ROLE-N, such as lego-wrk-2. A project is a short handle with one or more folders.

    ses whoami                     your handle, project, folder and terminal
    ses project list               projects and their folders
    ses list PROJECT               the project's sessions and handles
    ses open HANDLE                resume a session by handle
    ses new claude -p PROJECT --role wrk    start a worker (codex, grok work too)

## Restarting

`sesres` (or `! ses restart` inside a session) closes and reopens your session in the same tab. It picks up new settings, names and logins. `sesres --codex` carries it into another harness.

## Layout

`ses layout PROJECT` opens a Windows Terminal tab with the Desk, supervisor and workers of a project.

## More

- Roles: `ses onboard roles`. Messaging: `ses onboard messaging`. The Desk: `ses onboard desk`.
- Every command: `ses onboard commands`, then `ses COMMAND --help`.
- Handles in depth: {doc:SESSION_HANDLES.md}. Workspaces: {doc:SESSION_WORKSPACES.md}
