# Project and session handles

`ses` and `sessions` run the same application. A project handle is a short unique
project name such as `elev`. A session handle identifies a logical conversation,
such as `elev-sup-1`, `elev-mgr-2`, or `elev-wrk-11`.

```powershell
ses project list
ses new claude --project elev
ses new codex --project elev --role wrk
ses list elev
ses open elev-mgr
ses desk elev-sup
ses desk elev-sup --codex
ses desk elev-sup --claude
```

`ses new TOOL --project HANDLE` starts a new session in that project's folder from
any directory and files it under the project; `--role` picks its handle's role
(`elev-wrk-3`), with the next free number.

An omitted number means **1**: `elev-mgr` and `elev-mgr-1` identify the same
session. `ses open` resumes that operational session. `ses desk` creates or reuses
its quiet human-facing Project Desk conversation, using the target's harness by
default. The harness override changes the human-facing conversation. The command
prints how to open the adjacent live briefing view.

## Identify the current session

Inside Claude Code or Codex, run `! ses whoami` or `! ses handle`. Both print
this session's handle, title, project handle, and harness. Use `--short` to print
only the handle, or `--json` for structured output.

Identity comes from the native thread or a verified running harness ancestor;
it is never inferred from the working directory. If the session has not been
indexed, open the sessions menu and let it refresh, then retry. An ordinary
separate shell has no current agent identity; use `ses -q "session title"` there.

## Projects, folders and Unfiled

A project owns one or more folders, and a folder may belong to several projects.
Each session belongs to exactly one project. A new session is filed from its Git
repository root (or its folder outside Git):

- the projects owning that folder, or, outside Git, the nearest registered folder
  above it (the home folder never adopts subfolders);
- exactly one match: the session joins it;
- several matches: the session is **Unfiled**;
- no match: a Git repository root gets a new project of its own; any other folder,
  and the home folder itself, is Unfiled.

Unfiled is a built-in project with the handle `unf` (displayed as "Unfiled"; it
takes `unfiled` if `unf` was already taken). It has no folders and cannot be renamed,
given folders or dissolved. `ses project move SESSION --to HANDLE` files a session out
of it, and its handle changes as any move does (`unf-ses-3` becomes `lego-ses-2`).

```powershell
ses project add lego                          # the current folder; creates lego if new
ses project add lego --directory C:\notes\lego # another folder for lego
ses project folders lego                       # oldest first; new sessions start in the first
ses project remove-folder lego C:\notes\lego   # sessions already filed stay in lego
ses project dissolve lego                      # dry run: what would move
ses project dissolve lego --yes                # sessions to Unfiled, then remove lego
```

`ses new TOOL --project lego` starts in the folder of lego's that holds the current
folder, if any, else in its first folder; a WSL or network folder still starts in the
current folder. Dissolving keeps custom session handles and gives generated ones the
next free `unf-ROLE-N`; the old names stay reserved and report the new ones, and the
project handle becomes free to reuse.

## Agent sessions are hidden from listings

Subagents, SDK and non-interactive runs are agent sessions; a human-facing session is
interactive with no parent session. `ses project list`, `ses list PROJECT` and the
browser's Projects view count and show human-facing sessions, with agent counts beside
them (`12 (+340 agent)`), and hide projects whose sessions are all agents. `--all` (or
`A` in the Projects view) shows everything. Only listing changes: agent sessions keep
their handles, and `ses open`, messaging and every other session reference still
resolve them.

## Defaults and editing

Project handles default to the first four alphanumeric characters of the Git
repository name. Conflicts get a numeric suffix. Git worktrees share their
repository's project. Session roles are inferred
from supervisor metadata or explicitly named supervisor/manager/worker/helper
titles; other sessions use `ses` (an ordinary session with no team role assigned). These labels confer no permissions. Explicit
worker numbers such as 11 and 12 are preserved when available; collisions advance
to the next available number.

```powershell
ses project rename ste vtran
ses project add lego --directory C:\projects\lego
ses handle assign NATIVE_ID --project elev --role wrk --number 11
ses handle set NATIVE_ID my-review
```

Choose project handles with 1–12 ASCII letters or digits.

## Projects view in the browser

Press `P` in `sessions` to switch to the Projects view, and `P` again to return.
It lists the same projects as `ses project list` (newest first; agent-only,
temporary and internal projects hidden; Unfiled last) with each project's
human-facing session count (`12+340` adds its agent sessions), last-used date and
newest session title; the details below the list show its folders. `/` searches
project handles, folders and session titles. `A` also shows agent sessions and the
hidden projects; press it again to hide them.

- `Enter`, `Space` or `Right` shows a project's sessions, one per handle, with
  harness, open state (`●`) and title, like `ses list HANDLE`. `Left` collapses.
  `Enter` on a session resumes it exactly as the Sessions view does.
- `n` starts a new session in the project: choose a harness (the project's most
  recent one is the default) and a role. It runs `ses new TOOL --project HANDLE
  [--role ROLE]`, adding the harness's dangerous or custom options when the
  browser's launch mode (`p`) says so.
- `r` renames the project handle (`ses project rename`); on a session row it
  renames the session as `r` does in the Sessions view.
- `a` adds a folder: the selected project's handle and the current folder are
  prefilled; type another handle to create a new project for the folder.
- `m` on a session row moves it to another project (`ses project move`), keeping
  its role unless you choose another. This is how an Unfiled session is filed.

`ses project list` shows projects by last use, each with its newest session title and its folders. `ses project find TEXT` shows which project and handle a session has, by title or folder. Sessions started in your home folder are Unfiled unless a project owns the home folder; move them with `ses project move SESSION... --to HANDLE [--role ROLE]`. A project may point at a WSL folder such as `\\wsl.localhost\Ubuntu\home\me\repo`; `ses new -p` then starts in the current folder and files the session under the project.

Session handles allow
ASCII letters and digits separated by single hyphens. They are case-insensitive.
Session handles cannot reuse a native ID or slug, even for the same copy, because a bridge would make those two addresses mean different things. Existing assignments remain stable when a title or directory changes. Use
`project set`, `handle assign`, or `handle set` to change them explicitly.
Old names remain reserved and report the current handle; they are never silently
given to another conversation.

## Identity and compatibility

Native IDs and existing per-copy slugs continue to work. Handles also work in
commands that accept session references, including messaging, workspace assignment,
supervision, and session editing. The menu and `--list` include a Handle column;
search includes project and session handles. `ses list PROJECT --json` includes
current harness, native ID, open status, update timestamp, compression, and copy count.

Only explicit bridge/conversation records link native copies. A fork gets its own
handle even when its title matches. An unqualified logical handle selects the most
recent nonsuperseded copy, with the explicit bridge target breaking a timestamp tie.
Use a native ID or `tool:HANDLE` when you deliberately need a particular harness.
Messaging refuses if the selected copy is unavailable; it does not send to an older
reachable copy. Run `ses messaging status --json` to inspect reachable addresses.

Assignments live alongside `state.json` in `state.slugs.sqlite3`. SQLite transactions
serialize concurrent allocation and reserve session handles against slug conflicts.
Older processes can continue reading their existing state/catalog formats; restart
them to use handles and the new commands.

Project folders live in `handle_project_folders (project_id, directory)`. The first
writer of 3.28.0 or later copies each existing `handle_projects.directory` into it,
and every writer repeats that copy idempotently, so projects an older release creates
are picked up too. `handle_projects.directory` (UNIQUE) keeps each project's first
folder for older releases; when another project already holds that folder there, or
for Unfiled and projects without folders, it holds a placeholder such as `<id>` that
is never a real path. Releases before 3.28.0 only see that first folder: until they
are restarted, a session they file in another folder of a project may get a project
of its own.

## Menu inspection and project defaults

Press `m` on a highlighted row to read its native messages without opening an agent.
`u` and `a` jump to the latest user/assistant messages; `p` and `n` select older/newer
messages. Arrows, page keys and Home/End scroll the full selected message. `q` or
Esc returns. The view retains at most 200 complete messages, keeping the latest
user/assistant even when older than that tail. Native adapters can still read a
whole transcript internally. Compressed input uses bounded temporary extraction
(up to 128 MiB), leaves original storage compressed, and cleans up on exit.

`?` shows Key / Action / Description with scrolling and wrapped descriptions.
Confirmation keys appear before long names so narrow panes still show what to press.
Expanded thread/copy rows have indented titles; handles and other columns stay aligned.
The default footer shows handles; legacy slugs remain in Details and command support.

Supervisors inherit the project assigned to their recorded target conversation,
falling back to the target's saved working directory when it is missing. Their
internal ledger directory is not a project name. Generated legacy supervisor and
`-session-N` defaults are corrected; custom/manual choices are preserved. Generated
generic handles use `-ses-N`; this does not assign a worker role.

Working directory is only a fallback project hint. Generic names such as `output`,
`saves`, and user home are often poor project names. Use `ses project set OLD NEW`
and `ses handle assign SESSION --project PROJECT` for explicit persistent choices.
Model-assisted classification can suggest among known projects, but is not enabled
in this release; opening the menu makes no classification/model requests.


## New-session lookup

`! ses whoami` (or `! ses handle`) assigns a missing handle by rereading the
current process-verified transcript and merging that session into the catalog.
Opening the menu is unnecessary. Unknown or ambiguous native identities are
refused. Project defaults follow the working directory; `/rename` alone does not
change a persistent handle or move a home-directory session into another project.
Use `ses handle assign SESSION_ID --project lego --role wrk --number 2` to assign
explicit project/role metadata. Reserved numbers move to the next available one.
