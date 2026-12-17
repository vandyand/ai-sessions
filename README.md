# ai-sessions

The terminal interaction contract is documented in [DESIGN.md](DESIGN.md).

`ai-sessions` is a searchable terminal browser for local
[Codex CLI](https://developers.openai.com/codex/cli/), Claude Code,
[OpenCode](https://opencode.ai/), and Grok conversations. It indexes each harness's existing native history.
Browsing is read-only; explicit rename and bridge actions use the provider-specific operations
described below.

It runs as `sessions` on Linux and native Windows PowerShell.

## New here: `ses onboard`

```powershell
ses onboard                              # the two-screen primer: machines, rules, sessions, queue, tasks
ses onboard --role wrk --type build      # add a role's loop and a project type's workflow
ses onboard --project lego               # the team's handles, its desk and finish-line doc
ses onboard rules                        # one topic: env, rules, sessions, roles, messaging,
                                         #   desk, queue, ledger, types, commands
ses onboard commands                     # every ses and cloudwork command, one line each
```

The primer points to `~/AGENTS.md` and the agent-docs files rather than copying them;
a referenced file or skill that is not there is shown as "(missing)" or "(not installed)".
`commands` is generated from the installed parsers, so it never goes stale. The text is in
`src/ai_sessions/onboard/*.md`. Sessions that ses launches with rules get one line
pointing here.

## Start a session in a project

A project has a short handle such as `lego` and one or more folders (normally Git
repositories). Sessions started in one of its folders belong to the project.

```powershell
ses project list                                   # handles, session counts, folders
ses project add lego --directory C:\projects\lego   # add a folder (creates lego if new)
ses project add lego --directory C:\notes\lego      # a second folder for the same project
ses project folders lego                           # list its folders
ses project remove-folder lego C:\notes\lego        # stop matching that folder
ses project dissolve lego --yes                    # move its sessions to Unfiled, remove it
ses new claude --project lego                      # new Claude session: lego-ses-N
ses new codex -p lego --role wrk                   # new Codex worker: lego-wrk-N
ses new opencode -p lego --role wrk --model openrouter/qwen/qwen4-35b-a3b
ses new grok -p lego -- --permission-mode bypassPermissions   # native options after --
ses new claude-deepseek -p lego --role wrk        # Claude Code worker on DeepSeek (OpenRouter)
ses new claude-glm -p lego --role wrk             # Claude Code worker on the Z.ai GLM plan
ses list lego                                      # the project's sessions
ses project find starcraft                         # which project is that session in?
ses project add sc2 --directory \\wsl.localhost\Ubuntu-24.04\home\me\sc2   # WSL folders work
ses project move vand-sup-3 vand-ses-1 --to sc2    # refile sessions (handles follow)
ses project rename star flower                     # rename a project; its handles follow
```

`--project` starts the session in the project's folder from any directory: the folder
holding the current one if there is one, else the folder added first. Without it,
`ses new` uses the current folder. A new session joins the one project that owns its
folder (its Git repository, or the nearest registered folder above it). If several
projects own the folder, or none does and it is not a Git repository, or it is your home
folder with no project, the session is **Unfiled** (handle `unf`, such as `unf-ses-3`);
`ses project move SESSION --to HANDLE` files it. A Git repository nobody owns still gets
a project of its own. `--role` is `sup`, `mgr`, `wrk` or `ses` (the default).

### Cheap workers (`claude-deepseek`, `claude-glm`)

`ses new claude-deepseek` starts Claude Code with every model tier (main, Haiku, Sonnet,
Opus, subagents) on `deepseek/deepseek-v4.1-flash-1017` through OpenRouter. It tied for
the top score in the December 14, 2026 agentic-coding benchmark at about $0.0035 a task.
`claude-glm` uses the Z.ai GLM Coding Plan (`glm-5.3-flash`); `--model` picks another
model on the chosen backend. Use these for workers and helpers; main sessions stay on the
subscriptions. The names work wherever a harness is chosen:
`ses team up --harness claude-deepseek`, `ses layout lego:wrk --harness claude-deepseek`.

Inside a managed session, `! sesres --claude-deepseek` continues its conversation on
DeepSeek; `! sesres --claude-glm` selects GLM. The backend is remembered for later
resumes. Client repository restrictions still apply.
The sessions themselves are Claude sessions and list as such, with the tag below.

- The key (`OPENROUTER_API_KEY` or `ZAI_GLM_API_KEY`) is read from DevSecrets into the
  launched process's environment only. The subscription login is bypassed for that
  process alone.
- The backend is remembered per session (no secret stored), so `ses open`, `sesres` and
  workspace restores reopen it on the same backend.
- Before launch, the pinned model must still be listed by OpenRouter; if it was retired,
  the launch is refused rather than switched to another build. A balance under $5 prints
  a warning.
- Client repositories (any folder under `contracting`) are refused unless you pass
  `--allow-client-repo`.
- Lists show a `[deepseek-1017]` or `[glm-5.3-flash]` tag in the description.
- Claude Code's own cost figures price these runs as Anthropic models and are wrong; use
  OpenRouter's activity page.

### Qwen4 file-only pilot (`claude-qwen4`)

On Windows, point `AI_SESSIONS_QWEN4_RELAY` at an absolute `endpoint-v2` directory
with the `endpoint2.py` API from relay revision `ba967e3`. Set
`AI_SESSIONS_QWEN4_ROOT` to the absolute, approved parent directory. From a
worktree strictly beneath that parent, run `ses new claude-qwen4`.
The relay must already be ready and allow that same worktree. If the pinned API
is separate from the running relay checkout, set `ENDPOINT2_HOME` to the
existing, approved relay state directory.

Each client gets one generation-pinned lease. The launcher renews it while the
client is running and releases it when that client exits. It only attaches to an
existing endpoint. If a lease cannot be acquired or renewed, the launcher fails
closed and the client cannot use another provider.

The pilot exposes Read, Write, Edit, Glob, and Grep, with Claude Code's default
permission prompts. It uses a dedicated native profile and disables shell tools,
hooks, and MCP. This also disables native Sessions messaging and the in-session
`! sesres` command. To restart the live client in its existing pane, run
`ses --restart --resume <printed-native-ID>` from another shell. The launcher
releases the old lease and acquires a new one for the original worktree.
Ordinary resume, workspace restore, and harness switching are outside this pilot.
Native transcripts stay in the dedicated profile under the ai-sessions config
directory.

### Sandboxed Qwen4 project workers

On Windows, set `AI_SESSIONS_QWEN4_WORKER_RELAY` to the absolute `endpoint-v2`
directory from the trusted relay revision `bf59ebc`. If that checkout is
separate from the ready relay, point `ENDPOINT2_HOME` to its state directory.

```powershell
ses new claude-qwen4 --project aise --role wrk
```

The project needs one registered local Git checkout root and a live supervisor.
Use `--supervisor HANDLE` if the project has more than one registered supervisor.
The relay creates an isolated worktree from the local `origin/main` commit by
default. You can choose a different locally available commit ref with
`--base-ref REF`. AISE uses the `aisessions` sandbox environment by default.
Other projects use no venv unless you specify `--sandbox-env NAME`.

The default launch only attaches to a ready relay. `--ensure` explicitly permits
the relay to provision one Colab window of up to 180 minutes, subject to account
budgets. The launcher prints the worker's native address, reports observed
endpoint startup phases and refusals, and prints periodic
wait notices while startup is pending.

Run `ses --restart --resume <printed-native-ID>` from another shell to restart
a live worker. The relay checks the original lease in the pool ledger and keeps
the same worktree and session ID. It reuses the original generation while it is
alive. If that generation is gone, the relay can attach to a ready generation
with capacity, and the launcher checks that the relay proves the exact lease
transition. Restart never provisions capacity. An explicit restart can let
the relay arbitrate an old lease release that failed with `not_ready` or
`generation_mismatch` after the child exited. Other release failures stop the
restart.

The worker can send to its selected supervisor through the relay's messaging
passthrough. Ordinary resume and workspace restore require separate support.

Managed OpenCode sessions require OpenCode 2. The `--model` selection is saved
on the new conversation. See [OpenCode in ai-sessions](docs/OPENCODE_PARITY.md).

`ses project list` is sorted by last use and shows each project's newest session and its
folders. It counts human-facing sessions (ones a person typed into) and shows agent
sessions (subagents, SDK and non-interactive runs) beside them, as `12 (+340 agent)`.
Projects whose sessions are all agents, and temporary or internal folders, are hidden;
`--all` shows them. `ses list lego` likewise hides agent sessions unless you add `--all`;
they keep their handles, and `ses open` and messaging still find them. `ses --help` opens
with these commands. In the `sessions` browser, `P` shows the same projects; `n`, `r`,
`a`, `m` and `A` there start, rename, add folders, move and show agent sessions without
typing these commands.

## Project and session handles

`ses` is a shorter name for `sessions`. Use `ses list elev` to list a project's
sessions, `ses open elev-mgr` to resume its first manager, or `ses desk elev-sup`
to open the quiet project conversation using the supervisor's current harness.
`elev-mgr` and `elev-mgr-1` mean the same session. The menu includes a Handle column.

To find recently launched sessions by title or directory, run `ses recent top-lego`
or `ses recent top-lego --tool codex`. Each result shows a command such as
`ses -o codex:session-slug` to open that exact copy. This searches only the last
200 recorded launches, not every session or the layout of a previous Terminal tab.

Inside an agent session, run `! ses whoami` or `! ses handle` to print that
session's handle and title. Add `--short` for just the handle, or `--json` for
structured output. Lookup uses native thread or verified harness ancestry.
If a new session is not indexed yet, open the sessions menu and let it refresh.

See [Project and session handles](docs/SESSION_HANDLES.md) for defaults, editing,
project assignment, messaging, and cross-harness behavior. Native IDs and existing
slugs remain supported.

In the menu, press `m` to read the selected conversation's full messages before
opening it. Use `p`/`n` for older/newer messages, `u`/`a` for the latest user or
assistant message, and arrows/Page Up/Page Down to scroll. Press `q` to return.
Compressed histories can be previewed without restoring them permanently.
Help (`?`) wraps and scrolls in narrow panes; expanded children have indented titles.

## Permanently delete a session

Run from an ordinary interactive shell:

```powershell
ses delete mine-ses-2 --dry-run
ses delete mine-ses-2
ses delete mine-ses-2 --all-copies
```

The default scope is the selected native copy; `--all-copies` selects its explicitly
linked copies. The command lists the exact resources, then requires typing the
displayed handle. There is no `--yes` bypass. Running sessions, uncertain ownership,
changed storage, unsupported schemas, and dependent children cause refusal.
See [Deletion details](docs/SESSION_DELETION.md) for supported storage and limits.

## Session slugs

Every native session copy has a unique, persistent slug, independent of its display
name. Names can repeat; IDs and slugs both work in session commands:

```powershell
sessions --resume elevate-futures
sessions --rename elevate-futures "Elevate futures research"
sessions --set-slug elevate-futures futures-research
sessions --supervise futures-research
sessions --target-log futures-research
sessions send futures-research --message "The build passed."
```

The same references work with `--hide`, `--unhide`, `--compress`, `--decompress`,
and messaging `--from`. Message IDs for `reply` and receipts stay unchanged.
Existing unique display names remain accepted for compatibility; ambiguous names
fail without selecting a session.

New slugs default to the full session title, preserving capitalization. Characters
outside ASCII letters/digits become hyphens; repeated separators are collapsed and
leading/trailing separators removed. If the title yields no valid characters, the
base is `session`. Conflicts append `-v2`, then `-v3`, and so on. The first assigned
slug stays unchanged; each later allocation gets the next available version.

Renaming a session leaves its slug unchanged; `--set-slug ID_OR_SLUG NEW_SLUG`
changes it explicitly. Custom slugs use ASCII letters/digits separated by single
hyphens. Lookups and uniqueness checks ignore case. Slugs assigned by older versions
remain unchanged. Retired slugs stay reserved, preventing old commands from
silently targeting a different session.

Find slugs with `sessions --list`, `--json`, the browser's selected-session details
or `i` view, and `sessions messaging status`. Linked copies and forks have separate
slugs, including copies in different harness homes. Qualified `tool:ID` and
`tool:slug` references also work; ambiguous references fail without acting.

Assignments live beside `state.json` in `state.slugs.sqlite3` (following
`AI_SESSIONS_STATE_FILE` when overridden). They survive catalog rebuilds and older
launchers saving their state. The registry is updated during loading, never during
table rendering or navigation. Messaging resolves only reachable sessions; a slug
does not wake an offline session.

## Features

- One conversation-centered list for Codex, Claude Code, OpenCode, and Grok sessions
- Expandable project/thread groups and collapsed cross-harness lineage copies
- Search and filters for provider, directory, origin, open state, and visibility
- Human, cross-provider, and subagent/automation origin labels
- Started/updated timestamps plus compact `turns / compactions / prompts` activity
- Rename that carries through to all four harnesses, plus utility-local hiding
- Nickname labels that tell sibling subagent threads apart without exposing native IDs
- Detection of currently open sessions on Linux and Windows
- tmux pane and desktop-terminal focus on Linux when the environment exposes it
- Cross-harness resume: continue any session in any of the four harnesses
- Safe, dangerous, and custom launch profiles
- Native paths and argument handling on both operating systems

Windows Terminal does not expose a stable session-ID-to-tab interface. On Windows, open sessions are identified, but exact tab focusing is intentionally not attempted. Pressing Enter on an open session instead offers to stop the running copy and resume it in the current terminal, so two processes never write to one session.

On Windows `sessions` stays running underneath the harness it launches. Claude Code now runs in a job tied to that launcher, so if `sessions` is killed the harness stops with it instead of lingering in the tab and fighting the shell for keystrokes; the conversation is already saved and resumes normally. A harness left in that state by an older version — "detached" — is stopped automatically when `sessions` next starts, unless it is in the middle of a turn, in which case it is left to finish. Each Windows Terminal tab also remembers the session `sessions` launched in it, so after an interruption run:

```powershell
sessions --reattach
```

It resumes whatever that tab lost (stopping a detached copy still sitting in it first), or, in a fresh tab, lists the sessions that lost their terminal to pick from.

Neither Codex nor Claude Code can reload its settings, its login or a new session name while it runs. To pick them up, quit the session and, in the same tab, run:

```powershell
sessions --reopen
```

It resumes the exact native session that tab last ran, and reopens a supervisor as a supervisor. In a fresh tab it asks which recently closed session to use. Terminal history updates are serialized, with a separate seven-day recovery record for each terminal so older launchers cannot erase its close marker by overwriting the shared index. Direct native launches may have no recorded identity: open the exact name or handle instead, and use `sessions new codex` for tracked future launches. After a managed session closes, `sessions` prints this reminder.

To do both in one step, type this inside the session, in Claude Code or Codex:

```text
! sessions --restart
```

The session closes and `sessions` reopens it in the same tab, reading its settings, names and login afresh. Run it between turns, as the `!` prefix does: it stops the harness at once, so a reply still being written would be cut off. A Codex app-server another window depends on is left running.

To carry the conversation into another harness as it restarts, name that harness:

```text
! sessions --restart --claude
! sessions --restart --codex
! sessions --restart --opencode
! sessions --restart --grok
```

`sesres` is the same command. `sesres --grok` carries the session you are in
into Grok, whether that session is Claude Code, Codex, OpenCode, or Grok.

The session is copied across first, as when you pick another harness in the list, and reopens there in the same tab. If the conversation already has a copy there that is just as far along, that copy is opened instead of making a new one. `--launch-tool NAME` does the same thing. Naming the harness the session is already in is a plain restart.

## Requirements

- Python 3.11 or newer
- Codex CLI, Claude Code, OpenCode, Grok, or any combination
- Linux or native Windows PowerShell

The Windows-only `windows-curses` dependency is installed automatically. `psutil` is used for portable process inspection.

## Install

From a checkout:

```bash
python -m pip install .
sessions
```

With `pipx`:

```bash
pipx install .
sessions
```

From PyPI:

```bash
pipx install ai-sessions
```

On Windows, `py -m pip` can be used in place of `python -m pip`.

## Everyday use

Run `sessions`, navigate with the arrow keys or `j`/`k`, and press Enter to resume the selected conversation.
Tracked cross-harness copies collapse to their logical conversation. Same-title independent
threads in one project collapse to a presentation-only container; press Enter, Space, or Right to
expand it and then choose the exact thread. No title or directory grouping creates lineage.

| Key | Action |
| --- | --- |
| `Ctrl-F` or `/` | Start search mode |
| `Tab` | Cycle single-tool filter presets |
| `t` | Choose any combination of tools to show |
| `o` | Cycle Human, Cross, Agent, Supervisor, and All origins |
| `z` | Cycle Uncompressed, Compressed, and both |
| `Z` | Compress the selected session, or decompress it |
| `v` | Cycle visible, hidden, and all sessions |
| `d` | Choose a directory |
| `Space` / `Right` | Expand the selected conversation or thread group |
| `Left` | Collapse the selected conversation or thread group |
| `i` | Show full session, lineage, related-thread, storage, and native-ID details |
| `f` | Focus the selected project; press again to show all projects |
| `s` | Cycle sort order |
| `x` | Cycle launch harness for selected session (bridges a copy when needed) |
| `p` | Cycle Safe, Dangerous, and Custom launch modes |
| `r` | Rename in the utility and provider |
| `h` | Hide or restore locally |
| `S` | Open or create the supervisor of the selected session; on a supervisor, go to its target |
| `P` | Switch between the Sessions view and the Projects view |
| `Ctrl-R` | Refresh |
| `?` | Show complete help |

The Projects view (`P`) has one row per project, newest first, with its session count (human-facing
sessions, then `+N` agent sessions), last-used date and newest session title; its folders are in the
details below the list. An **Unfiled** row comes last. Agent sessions, agent-only projects and
temporary or internal folders are hidden as in `ses project list`; `A` shows them. Search (`/`)
matches project handles, folders and session titles, so `starcraft` finds the project whose
sessions mention it.

| Key (Projects view) | Action |
| --- | --- |
| `Enter`, `Space` / `Right` | Show the project's sessions (handle, harness, open state, title); `Left` collapses |
| `Enter` on a session | Resume it, exactly as in the Sessions view |
| `n` | Start a new session in the project: choose a harness and a role (same as `ses new TOOL -p HANDLE --role ROLE`, in the current launch mode) |
| `r` | Rename the project handle (`ses project rename`); on a session row, rename the session |
| `a` | Add a folder (the current one is prefilled) to the selected project, or type a new handle to create one (`ses project add`) |
| `m` | Move the selected session to another project, optionally with a new role (`ses project move`); this files an Unfiled session |
| `A` | Also show agent sessions and agent-only, temporary and internal projects; press again to hide them |

Useful noninteractive forms include:

```bash
sessions --list --tool codex
sessions --list --query "is:open dir:my-project"
sessions --list --visibility hidden
sessions --resume SESSION_ID
sessions --resume SESSION_ID --launch-tool claude
sessions --resume SESSION_ID --launch-tool codex
sessions --resume SESSION_ID --launch-tool opencode
sessions --resume SESSION_ID --dry-run
sessions --launch-log
```

For startup or listing delays, set `AI_SESSIONS_TRACE=1` for the command. It writes
flushed stage timings to stderr, including process token flags and fingerprints of path
overrides; session contents and override values are not printed.
If the trace stops at `liveness.process_snapshot`, also set
`AI_SESSIONS_TRACE_PROCESSES=1` to trace individual process queries.

Each resume records the exact id and command handed to the harness. If a harness ever opens a
different conversation than the row you picked, `sessions --launch-log` shows what was actually
requested, which separates a wrong id from a harness resolving the right id to the wrong session.

Updated ages include days, hours, and minutes (for example, `4d 7h 23m`); the detail pane
retains exact timestamps. Activity counts are transcript messages (`t`), compactions (`c`),
and user prompts (`p`). One agent response can generate several transcript messages.

If linked-history validation blocks an exact native row, choose the desired harness with `x`
and press Enter. Recovery asks before using that selected copy as a new tracked starting point.
Other copies remain separate; the previous relationship and utility state are backed up.
Malformed or actively changing transcripts cannot be recovered this way. Recovery never rewrites
native transcript content or silently merges competing histories.

## Keeping sessions

Nothing is deleted by age. Sessions idle for 30 days are compressed instead, and stay in `sessions`.

- **What counts as idle:** nothing written to the transcript and not opened from `sessions` for 30
  days. Hidden sessions, agents and supervisors count like any other. Open sessions are left alone.
  A session and its subagents count as one: while any of them is active, none is compressed.
- **When it runs:** in the background when `sessions` starts, at most every six hours, one run at a
  time. `sessions --compress-idle` runs it now, and adding `--dry-run` previews it. Each run is
  recorded in `retention.log` in the ai-sessions cache folder.
- **The setting:** `[retention] compress_after_days` in `config.toml`. The default is 30; 0 turns it
  off.
- **Finding them:** the default view includes compressed and uncompressed sessions. `z` cycles
  both → uncompressed → compressed; `--compression` selects the same filters.
- **By hand:** `Z`, or `sessions --compress ID` and `sessions --decompress ID`.
- **Opening one:** Enter asks, decompresses it, then opens it. It then has a fresh 30 days.
  Decompressing gives back the exact original bytes.
- **Safety:** a transcript any program has open is left plain and tried again later. A compressed
  copy that does not match its plain file is never replaced: both are kept and the message says so.
- **Bridging and supervising:** only uncompressed sessions can be bridged or get a new supervisor.
  A supervisor whose target is compressed says so and resumes once it is decompressed.
- **Outside `sessions`:** Claude Code cannot read a compressed session, so `claude --resume` reports it
  missing; decompress it first. Codex restores a compressed rollout itself when resuming.
- **Claude Code's own cleanup:** Claude Code deletes transcripts after `cleanupPeriodDays`, default
  30. Set it high in `~/.claude/settings.json`, for example `"cleanupPeriodDays": 36500`. Do not use
  0, which it rejects. This is what stops the deletion; compression alone cannot.

## Supervisor sessions

A supervisor is a second agent session that watches one of your sessions (the target) and answers
your questions about it. It never writes to the target and never sends it messages; you read its
answers and decide what to do.

- **Start or resume one:** press `S` on a session. The first time, you pick the supervisor's
  harness (the other harness than the target's, unless `[supervisor] default_tool` is set in
  `config.toml`); after that, `S` resumes the same supervisor. The supervisor opens in the
  current terminal, like Enter. Keep the target in one terminal tab and `sessions` in another,
  and switch between them with Ctrl+Tab on Windows Terminal.
- **From the command line:** `sessions --supervise ID [--launch-tool claude|codex]` does the
  same as `S`.
- **On a supervisor row:** `S` moves the selection to the target. If the target is open in
  another tab it says so and does nothing else; it never offers to stop that session. If the
  target is closed, `S` resumes it as Enter would.
- **How they look:** there are three states.
  - `◉ <title>`: this session has a supervisor.
  - No mark: this session has no supervisor.
  - `◎ Supervisor: <title>`: this row is the supervisor. It sits directly under its main session
    in every view that shows that session, in its own colour, with `Super` in the ORIGIN column.

  The details pane names the selected row as `MAIN SESSION` or `SUPERVISOR of '<title>'`, and `o`
  still cycles to a view of supervisors alone. The title does not follow later renames of the
  target, and `r` renames it freely.
- **Reset:** in `i` on either row, `R` then `y` archives the supervisor and hides its session.
  The next `S` starts a fresh one. The old ledger stays on disk.
- **What the supervisor sees:** on your first question it is sent a brief (a digest of the
  target's conversation, with long pastes shortened, tool calls cleaned to one line each, and the
  most recent exchanges in full). On each later question it is sent only what the target did
  since. It can read more with `sessions --target-log SUPERVISOR_OR_TARGET_ID [--tail N]`, which
  prints the target's cleaned exchanges without moving the supervisor's place.
- **The ledger:** each supervisor keeps a notes file, `supervisors/<record id>/ledger.md` inside
  the ai-sessions config folder, next to its other working files. The supervisor edits it, and it
  is sent again with every brief, so it survives the supervisor's own compaction.
- **Hooks:** supervisors need hooks in Claude Code and Codex. `sessions --install-hooks` adds
  them (keeping any hooks you already have) and `sessions --uninstall-hooks` removes them. Codex
  asks you to trust a changed hook, so the first Codex session after an install asks once.
- Supervisors run with your current launch mode (`p`). Nothing makes them read-only.

## What is written, and when

Same-harness resume opens the original native ID. Explicit actions can change
provider storage.

- **Rename** (`r`) appends a `custom-title` record for Claude or a `thread_name` record for Codex.
  OpenCode 2 updates the exact title through its local session API and verifies
  it in SQLite. The title is separate from the transcript checkpoint.
- **Upgrading stored sessions** lets the recording harness modernize its own storage before a
  native resume, and only when that harness asks for it. Codex rejects rewind and prompt editing
  on a session recorded before its paginated thread history, so resuming one first runs Codex's
  own `migrate-rollouts --apply` for that single session and reports what happened. A session
  still held by the shared server is retried for up to 70 seconds while the server releases it.
  A session another process continues writing is reported and left alone, never forced; a failed
  upgrade still permits resume but rewind remains unavailable until migration succeeds.
- **Bridging** creates a *new* native target session. Claude and Codex receive new session files;
  OpenCode receives export JSON through its official `import` command. The source remains read-only.
- **Compression, restore and deletion** change the selected native session or
  archive. The available actions depend on the harness and storage format.

Hiding, sort order, and per-session harness preference stay in `state.json`.

## Cross-harness resume

The three harnesses store sessions differently and do not recognise one another's native IDs, so a
conversation cannot simply be handed across by reference. Press
`x` (or pass `--launch-tool`) and `ai-sessions` bridges it instead: it reads the source
transcript, converts the conversation into the target harness's own on-disk format, and
writes it there as a new native session. That copy is an ordinary session — the target CLI
resumes it, appends to it, and lists it like any other.

```bash
sessions --resume CODEX_SESSION_ID --launch-tool claude
sessions --resume CLAUDE_SESSION_ID --launch-tool codex
sessions --resume OPENCODE_SESSION_ID --launch-tool claude
sessions --resume CLAUDE_SESSION_ID --launch-tool opencode
```

The user/assistant conversation crosses over as messages. Tool calls cross over
*summarised*, folded into the turn that made them:

```text
⟦Bash⟧ python -m unittest discover -s tests
   → Ran 75 tests in 0.066s
     OK
```

They are deliberately not replayed as live tool calls: a `tool_use` block would name tools
the target harness does not have, and would need a matching result to stay a valid
conversation. Summarising keeps what was run and what it returned — usually the part worth
having — without inventing structure the target cannot honour. Arguments and output are
clipped, Codex's fixed result preamble is stripped, and a Codex `exec` snippet is reduced
to the shell command it actually ran. Reasoning and attachments are dropped entirely.

Because a summary is a record and not a result, the copy opens with a note saying where it
came from and warning that the filesystem state is unverified. The source transcript is
never modified, and the copy is named `<title> (from Codex)`, `<title> (from Claude)`, or
`<title> (from OpenCode)` so
the two are never confused in the list.

### Sessions that have been compacted

A long session is not one conversation but a chain of context windows. When a harness runs
out of room it summarises everything so far and carries on from the summary, so the
transcript on disk holds every superseded window *and* a summary of each.

Replaying all of that is both wasteful and untrue to where the session actually stands, so
a bridged copy starts at the most recent summary — exactly where the source session itself
picks up. On a real 7-compaction session here that is the difference between 949,000
characters with 739 messages silently dropped to fit, and 147,000 characters with nothing
dropped at all. Set `latest_window = false` to replay the whole transcript instead.

The harnesses record this differently, and all three are usable. Claude Code writes a
plain-text summary. Codex seals its summary as `encrypted_content` — unreadable to anyone
but the provider, including Codex itself — but records the messages it carries forward
beside it, so the copy resumes from those. What crosses is the conversation the source
kept, not a paraphrase of it; what cannot cross is the sealed summary of the assistant's
own work in that window. Only a compaction with no carried context falls back to replaying
the pre-compaction history. The handoff note says which happened, so an over-large copy is
always explainable.

OpenCode stores a readable summary, compaction request, and retained-tail boundary in its shared
SQLite database. The adapter follows the newest *completed* summary. A failed-only attempt retains
full history, and a successful retry keeps the retained tail after its completed summary; this is a
deliberate safety correction to OpenCode 1.18.21's failed-attempt reorder behavior.

### Budget

Whatever survives the above is fitted to a target-owned token policy. Claude Code and Codex use
the 1M-context models configured for this deployment, reserving 5% for target scaffolding: about
950,000 tokens / 1,900,000 projected characters. OpenCode target preparation queries installed
models and uses the selected model's effective input limit; when verbose metadata is unavailable it
warns and falls back to a 128,000-token compatibility floor. Selection happens at source-message
boundaries before same-role messages are assembled for the target. The first message of the
selected context and one contiguous newest suffix survive; oversized anchors carry an
explicit truncation marker, and the note reports dropped, truncated, source, and assembled
counts. These target defaults intentionally replace the previous global 950,000-character
ceiling; they are smaller so an unknown target model is less likely to compact immediately
on resume.

The bridge refuses before calling the target writer if the selected context would drop messages or
truncate an anchor. `max_tokens` and `max_chars` choose capacity; they do not authorize omission.
The error reports projected source cost, the current budget, loss counts, and the minimum setting
needed to fit. Set `allow_lossy = true` under `[bridge]` only to deliberately restore the old
first-message-plus-newest-suffix behavior; this is dangerous and exact losses remain reported.
Starting at the source's latest native compaction summary under `latest_window` is not budget loss,
because that summary replaces earlier windows in the source context.

Set `max_tokens` in `config.toml` for an explicit token-denominated ceiling, or
`tool_calls = false` for a conversation-only copy. The deprecated `max_chars` remains an
exact override. Version-1 files automatically written with `max_chars = 950000` migrate to
the target default; add `version = 2` or use `max_tokens` to make an override explicit.

Every first bridge creates a utility-owned conversation id. The original and each native
copy are materializations of that conversation. Equivalent copies share a frontier; byte
bookmarks on their transcripts reveal which copy received real work after that frontier.
New bookmarks retain ordered fingerprints of conversation records as well as a byte position.
Formatting and instruction-metadata rewrites can therefore relocate the position without
losing its meaning; edits or missing conversation records still block automatic routing.
Timestamps choose the default copy to continue; they do not merge histories or
claim that different branches contain equivalent work.

A conversation row continues its most recently updated current copy. If two copies
advance independently, both remain labeled `diverged`, but the latest one opens
without a head-selection blocker. Expand a conversation and select a native copy
to open exactly that copy in its own harness, including an older branch. Requesting
a different harness continues to use validated conversation routing and can create
a new copy of the newest branch. Other histories are preserved. Same-title sessions
without recorded lineage remain `independent thread` or `standalone`; their visual
grouping never creates lineage or merges histories.

The CONNECTION column shows `standalone` or `linked`. STATUS separately shows
`latest`, `superseded`, `diverged`, or a validation problem. Standalone sessions have no copy status.

The conversation id is stored in `state.json` and included in new copies as a structured
`[ai-sessions-provenance v1]` marker. State is authoritative today; the marker makes copies
auditable and provides a future recovery path, but state reconstruction from transcripts is
not implemented yet. Version 5 bridge records migrate conservatively: a possibly edited
copy wins over its ancestor so old state cannot silently discard work.

### Adding a harness

Conversions run through a harness-neutral conversation rather than pairwise. OpenCode is the first
production proof: all six ordered cross-harness directions and all three same-harness identities use
one core, with no pairwise converter. Support for another CLI costs one adapter rather than a
converter per existing harness. The registry requires a name and label, a conservative budget
policy, plus operations to read a `NativeRef` into `Turn` objects with an opaque checkpoint, write
turns as a resumable native session, resolve a native ID, test exact availability, and compare
meaningful native state against that checkpoint. The same adapter also owns native
discovery, resume arguments, title publication, liveness evidence, native-id patterns, labels,
ordering, home-directory semantics, and its launch/budget policy. Bridging and head tracking in
both directions then work without pairwise logic.

The registry is dynamic: CLI choices, keyed schema-3 provider profiles, list/browser rendering,
discovery, liveness, naming, and conversion all query it at runtime. Unsupported capabilities
and unknown harnesses fail explicitly instead of borrowing built-in behavior. An independent
fourth-format fixture exercises the whole contract without reusing a built-in adapter. The
complete target contract is specified in
[`specs/conversation-log/HARNESS_CONTRACT.md`](specs/conversation-log/HARNESS_CONTRACT.md).

A Codex writer has one non-obvious obligation. Codex records the model's context
(`response_item`) separately from what its TUI redraws (`user_message` and `agent_message`
events), and groups both into turns delimited by `task_started`/`task_complete`. A rollout
carrying only the first kind resumes with the full conversation in context but a blank
screen, which looks exactly like a failed bridge. Writers for other harnesses should expect
a similar split and check the resumed session visually, not just by asking the model what
it remembers.

One more wrinkle: Codex enumerates its sessions from a local state database rather than
from the rollout files, so a copy bridged into Codex is resumable immediately but only
appears in the `sessions` list after Codex itself has opened it once. Copies bridged into
Claude Code and OpenCode are listed straight away.

## Launch safety

The package defaults to `safe`. This leaves approval and sandbox behavior to each provider's normal configuration:

```text
claude --resume SESSION_ID
codex resume SESSION_ID
opencode --session SESSION_ID
```

Dangerous mode adds the providers' explicit bypass flags:

```text
claude --dangerously-skip-permissions --resume SESSION_ID
codex --dangerously-bypass-approvals-and-sandbox resume SESSION_ID
opencode --auto --session SESSION_ID
```

These options disable important protections. Use them only where you have consciously accepted that risk.

Set a persistent mode from the command line:

```bash
sessions --set-launch-mode safe
sessions --set-launch-mode dangerous
```

Use `--launch-mode` for a one-time override. The active mode is always displayed in the interface header.

## Configuration

Configuration is stored in:

- Linux: `~/.config/ai-sessions/config.toml`
- Windows: `%APPDATA%\ai-sessions\config.toml`

The optional custom profile uses structured argument arrays, avoiding shell interpolation:

```toml
version = 3

[launch]
mode = "custom"
claude_command = ["claude"]
codex_command = ["codex"]

[launch.providers.opencode]
command = ["opencode"]
bridge_model = "provider/model" # optional; must appear in `opencode models`

[launch.custom]
claude_args = ["--permission-mode", "acceptEdits"]
codex_args = ["--sandbox", "workspace-write", "--ask-for-approval", "on-request"]

[terminal]
# Opens a terminal on a tmux session whose own terminal died.
# {session}, {window}, {pane} and {script} are substituted.
# Empty means auto-detect: $TERMINAL, then kitty, wezterm, ghostty,
# alacritty, gnome-terminal, konsole, xterm.
command = []

[bridge]
max_tokens = 150000
allow_lossy = false
tool_calls = true
latest_window = true
```

By default, a bridge refuses before writing if its selected context would drop or truncate content;
increase `max_tokens`/`max_chars` to fit it. Set `allow_lossy = true` only as an explicit,
dangerous authorization for those losses; exact dropped and truncated counts are still shown.

Rename/hide state is kept alongside the configuration as `state.json`. Per-session
launch-harness preferences, conversation ids, native members, equivalence frontiers, and
opaque native checkpoints are stored there too. A checkpoint on a long transcript keeps its
per-record fingerprints in `checkpoint-records\` beside `state.json`, one file per list named
by its SHA-256, so the state file stays small; lists nothing has used for a week and no
checkpoint names are swept at startup. Unset sessions default to the harness where they were
started. Caches use `~/.cache/ai-sessions` on
Linux and `%LOCALAPPDATA%\ai-sessions` on Windows. Environment overrides are available
through `AI_SESSIONS_CONFIG_FILE`, `AI_SESSIONS_STATE_FILE`, `AI_SESSIONS_CACHE_DIR`, `CODEX_HOME`,
`CLAUDE_CONFIG_DIR`, and `OPENCODE_DB`. Prefer the configured OpenCode command's authoritative
`db path`; `OPENCODE_DB` is the explicit fallback override when that command cannot report one.

## Recovering a session whose terminal died

A tmux session outlives its terminal. When a window manager restart or a crash takes the
terminal window but leaves the tmux server, the pane shells, and the harness process running,
the session is still there — `sessions` just had no way back to it.

Pressing Enter on such a session now opens a terminal attached to it, on the exact window and
pane. This happens only when tmux reports **no client** on the session. A session that already
has a client but whose window cannot be raised — different display, Wayland, remote — is not
given a second one, because two clients share a session and tmux sizes both to the smaller
window; the message explains that instead.

The terminal is resolved from `[terminal] command`, then `$TERMINAL`, then the first of kitty,
wezterm, ghostty, alacritty, gnome-terminal, konsole, xterm that is installed. With no display
at all, nothing is spawned and the message carries the exact `tmux attach-session` command.

## How open-session detection works

- Claude Code publishes a live PID/session registry.
- Codex on Linux holds per-thread writer locks.
- Codex on Windows records thread IDs alongside process IDs in its local log database.
- OpenCode is marked open only when a process command line names its exact `--session`/`-s` ID;
  a bare OpenCode process is never guessed to own a particular session.
- Linux focus support follows the process into tmux and then uses `wmctrl`/`xdotool` when available.

Detection is best-effort and read-only. See [What is written, and when](#what-is-written-and-when) for the complete list of operations that touch provider storage.

## Privacy

No transcripts, caches, credentials, local names, or hidden-session state belong in this repository. The defensive `.gitignore` excludes common provider and local data paths.

## Development

```bash
python -m unittest discover -s tests -v
python -m build
```

CI exercises Python 3.11–3.13 on Ubuntu and Windows.

## Messages between running sessions

Run `sessions messaging install`, then reopen the sessions you want to receive
messages (`! sesres` is shorthand for `! sessions --restart`). Find receivers with
`sessions messaging status` and send with
`sessions send <harness:session-id> --message "Migration finished"`.
Agents can reply with `sessions reply <message-id> --message "Received"`.

Codex steering reaches an active turn without canceling its tools; idle threads
start a turn. Claude uses its native authenticated inbox and Windows DevSecrets.
A successful send reports runtime acceptance or pipe submission, not completion.
Shared threads retain an append-only conversation for a group of sessions:
`sessions thread create review --members planner worker reviewer`, then
`sessions thread post review --from worker --message "Ready for review"`.
Use `sessions thread list` / `sessions thread read review` to read history,
`members add review another-worker` to add someone, or
`members leave review --from worker` to leave (both under `sessions thread`).
Offline messages stay available for explicit reading; sessions are never woken or
sent a backlog automatically. Membership survives restarting the same native
session/home. Posts report delivery separately for each recipient; optional
`--post-id UUID` prevents duplicate posts and notification resends on repeated calls.

See [the messaging guide](docs/SESSION_MESSAGING.md) for setup, replies, delivery
states, home selection, and current Windows/desktop/private-server limits.

## Saved pane workspaces (Windows Terminal)

Run this **inside a pane of the tab you want to save**:

```powershell
sessions workspace save elevate
```

It captures that tab's current layout, automatically assigns tracked sessions,
and saves without prompting. Unidentified panes cause an error before saving;
use `--interactive` explicitly for manual assignment. `--yes` also never prompts.
After a PC restart, `sessions workspace restore elevate` opens that workspace.
For native named-window persistence in Terminal 1.26+, select its executable once
with `sessions workspace terminal PATH_TO_WindowsTerminal.exe`, then use
`sessions workspace open elevate`. Close normally once; later opens also work
from Terminal's workspace menu. Portable mode is detected automatically; packaged
installs need `--state-file PATH_TO_TERMINAL_STATE_JSON` when selecting Terminal.

Running sessions are skipped rather than stopped.

For geometry only, with no session matching or prompts:

```powershell
sessions workspace save elevate-layout --layout-only
sessions workspace restore elevate-layout --empty --window -1
```

The new window contains ordinary shells, with no agents or pickers. Large new
windows open maximized so their splits fit. `save NAME --check` checks the current
capture without saving or requesting input.

For another project:

```powershell
sessions workspace clone elevate another-project
sessions workspace restore another-project
```

The same layout opens with a session picker in each pane. Choose the project's
sessions directly in place; successful launches save those assignments.
See [the workspace guide](docs/WORKSPACES.md) for setup, automation limits,
empty shells, storage, and explicit saved-state import.

## Start an ordinary native session

```powershell
sessions new codex
sessions new claude
sessions new codex -- --model MODEL "Initial task"
```

These use the genuine native CLI in your terminal, with inherited keyboard,
color and console behavior. Run `! sesres` inside the session to restart the
current conversation. Native flags follow `--`; the original prompt is sent only
on initial launch. Settings and permission flags are retained on restart.

On Andrew's Windows PC, `cdba` and `cdsp` use this shared path and retain their
existing native permission-bypass flags. Reload the shared PowerShell profile
with `sb` in already-open shells after installing the updated aliases. New shells
load them automatically. Raw `codex` and `claude` launchers remain available.

The updater for an existing profile with those aliases is:

```powershell
pwsh -NoProfile -File tools/Set-ManagedSessionAliases.ps1 -ProfilePath "$HOME/.config/powershell/profile.ps1"
```

An already-running direct native session needs one normal exit and relaunch to
acquire the waiting launcher. New Codex conversations are created with a known
native identity before launch; native resume picker requests go through the
shared selector when needed. Nonlocal `--remote` endpoints require a remote-aware
launcher and are not given locally created conversation IDs. In-session Codex UI
switches without verifiable client identity are refused for restart rather than
resuming a different conversation. Native subcommands such as help/version are
forwarded without creating an empty conversation.

## Quiet project conversations

[Project Desk](docs/PROJECT_DESK.md) pairs a human-facing native Claude/Codex conversation with a live terminal Overview / Review / Needs you / Next action view, while an observer watches explicitly selected operational sessions. Start with `sessions desk --help`.

`ses reset` and `sessions --reset` are aliases for restart (`ses restart` /
`sessions --restart`). Harness flags, including `--grok`, work identically.
`sessions identity` is an alias for `sessions identify`, including `--json` and
the same no-session exit status.
