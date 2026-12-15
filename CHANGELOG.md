# Changelog

## 3.64.28 — 2026-12-15

- Give inference Colab work priority over new SC2 starts and permit inference to use up to 30 CU/hour per account. The scheduler retains balance floors and project caps, accounts conservatively for observed use and queue reservations, and holds inference when the account rate is unknown.

## 3.64.27 — 2026-12-15

- Delete selected sessions from the browser, including OpenCode sessions held in both database generations, with review and dependency checks.
- Reduce launch CPU use with bounded identity discovery and resolve message recipients without full transcript scans.
- Route Desk Cuebook access using the Desk's project folder, failing closed when its project is unavailable.
- Document Claude account switching, support backend changes on restart, retain supervisor titles, and continue sessions across Claude account switches.

## 3.64.25 — 2026-12-14

- Cheap workers are chosen by harness name: `claude-deepseek` and `claude-glm` replace `ses new claude --cheap` / `--backend`, and work wherever a harness is chosen (`ses new`, `ses team up --harness`, `ses layout --harness`, layout tokens). The sessions are still Claude sessions, tagged with their backend.

## 3.64.24 — 2026-12-14

- The queue dispatcher is never downgraded: `cloudwork` run from an older install (a leftover candidate environment or a session started before an upgrade) leaves a newer running dispatcher alone instead of stopping it and starting its own. On December 14 a 3.64.15 candidate replaced 3.64.23 this way, and queue jobs started under it could not complete WMI/CIM queries.

## 3.64.23 — 2026-12-14

- `ses new claude --cheap` starts a Claude Code worker with every model tier on DeepSeek V4.1 Flash 1017 through OpenRouter; `--backend glm` uses the Z.ai GLM Coding Plan and `--model` picks another model there. The provider key comes from DevSecrets into that process only. The backend is remembered per session so resumes and restarts keep it. A retired pinned model refuses the launch instead of switching builds, a low balance warns, and client repositories need `--allow-client-repo`. Lists tag these sessions, for example `[deepseek-1017]`.

## 3.64.22 — 2026-12-14

- `ses team up [SESSION]` makes a session its project's supervisor and opens its team. Typed inside the session (`! ses team up`), the session keeps its pane and the Desk, Desk view and workers open beside it; named from a shell, the team opens as a layout column. `--workers N`, `--no-desk`, `--harness`, `--project` and `--dry-run` adjust it.
- `ses new --description TEXT` (`-d`) records what a session is for; lists show it beside the handle, and later retitles do not replace it.
- A Claude account copy ("copy to … and continue") keeps the original session's handle instead of taking a new one, and Desks follow each watched handle to its newest session on every refresh, so a Desk no longer watches a transcript that stopped changing.

## 3.64.21 — 2026-12-14

- Usage, balance and other Colab/Modal state files now use the retrying atomic writer, so a controller reading usage no longer crashes with WinError 32 while another process writes the same file.
- Cloudwork status checks preserve Colab allocation retries, and concurrent ledger updates preserve each job's CU record.
- Cloudwork help lists `colab-a` for the default profile and `colab-b` for profile b.

## 3.64.20 — 2026-12-13

- Projects can assign the researcher role (`rch`). Researcher handles have their own numbering, onboarding guidance, and Desk team coverage.

## 3.64.19 — 2026-12-13

- `ses claude-auth ACCOUNT` opens Claude Code's subscription sign-in with the supplied Gmail name or email address.
- Layout cells such as `sup2` select the exact numbered supervisor and create that slot when it is missing.

## 3.64.18 — 2026-12-13

- From a pane with one recorded closed session, `ses --restart --codex` reopens that conversation in Codex. `ses open HANDLE --codex` selects the session by handle from any pane. Both commands also accept the other harness flags.

## 3.64.15 — 2026-12-13

- Workspace capture binds managed OpenCode panes by their verified launcher identity. `ses --reopen` and `ses --reattach` use that pane's Windows Terminal ID when it identifies one launch.

## 3.64.14 — 2026-12-13

- Managed Claude resumes check recorded transcript ownership before launching, preventing account-switch copies when reopening a saved session.
- Layout panes retain their assigned terminal titles, and supervisor launches use their short handles as session names.

## 3.64.13 — 2026-12-13

- Switching harnesses with `sesres` resumes the conversation verified by the launcher, including in terminals without a saved pane identity.

## 3.64.12 — 2026-12-13

- Restored team panes wait for native launch registration before another pane can open the same session. Saved worker panes follow later handle renames.
- An OpenCode supervisor's folder prompt is resolved only for the same filesystem directory.

## 3.64.11 — 2026-12-13

- A layout pane that creates a numbered worker or supervisor resumes the same team session when Windows Terminal restores the pane.

## 3.64.10 — 2026-12-13

- Managed OpenCode supervisors can reach their own ledger folder using native tools. OpenCode still checks read and edit permissions and honors explicit denials.
- The OpenCode 2.5.1 source patch adds expandable peer-message previews in the terminal.

## 3.64.9 — 2026-12-12

- Cloudwork routes managed OpenCode jobs to compatible hosts and checks for `opencode run --standalone` before probing the Git remote.

## 3.64.8 — 2026-12-12

- Layouts can fill a registered spare pane while carrying `--harness`, `--model`, and `--workers` across all requested columns. Spares accept requests from their own installation.

## 3.64.7 — 2026-12-12

- Windows Terminal layout panes use the same ai-sessions installation as the layout launcher. Use `ses layout --harness opencode --model PROVIDER/MODEL` to select the model for newly created team conversations.

## 3.64.6 — 2026-12-12

- OpenCode's `ses new --model` accepts the native `PROVIDER/MODEL#VARIANT` format and verifies that OpenCode saved the variant.

## 3.64.5 — 2026-12-12

- Select the model for a new OpenCode worker with `ses new opencode --model PROVIDER/MODEL`. The native session retains the selection when reopened.

## 3.64.4 — 2026-12-12

- Cloudwork waits for the replacement dispatcher's version and PID before reporting readiness during an upgrade.

## 3.64.3 — 2026-12-12

- Decision Inbox Ask supports native OpenCode and Qwen with citations to exact Desk transcripts, bounded project file excerpts, and public search results. OpenCode decision evidence excludes staged reverts.

## 3.64.2 — 2026-12-12

- Desk wake can notify an opted-in managed OpenCode coordinator. It verifies acknowledgment in the exact native turn and preserves uncertain submissions for reconciliation.
- Cloudwork applies the SSH timeout while writing the runner to the child's input. A stuck Pro load probe no longer holds the queue indefinitely.

## 3.64.1 — 2026-12-12

- Desk answer hints read typed replies from OpenCode supervisor and Desk sessions. Peer messages, recurring prompts, and reverted turns are excluded.
- Desk review synthesis, decision details, answer hints, and clarification can use OpenCode with Qwen through OpenRouter. File-backed clarification uses the Desk's audited read-only project reader.

## 3.64.0 — 2026-12-12

- OpenCode 2 joins managed sessions. Use it for project workers, supervisors, Desk conversations, peer messaging, and recurring prompts. Discovery, bridge imports, and resume use the native session ID.
- Cloudwork runs tasks with `--harness opencode --model PROVIDER/MODEL` and provisions Cuebook for enabled projects. Machine checks now report OpenCode availability.
- Closed OpenCode 2 sessions can be compressed and restored. Deletion protects native and archived conversations that depend on the selected session.

## 3.63.1 — 2026-12-11

- Queue: a machine call that times out now ends the whole ssh process tree and gives up waiting within seconds. Before, Python waited on the killed process's pipes with no limit, and one stuck ssh to pro froze the dispatcher for 30 minutes (no starts, stale "held" labels).

## 3.62.1 — 2026-12-11

- Queue: a status read (such as `cloudwork status` or a controller's poll) made while the dispatcher is still starting a job no longer marks it lost because its folder does not exist yet. One SC2 job was marked lost this way and then ran anyway.

## 3.62.0 — 2026-12-11

- Colab: a job pinned to one pool (`--where colab-a` or `--where colab-b`) stays on that pool when allocation fails: it tries its next `--gpu-type`, then waits and retries the same pool. Before, it widened to any Colab pool, which moved work onto an account its project meant to keep free. `--where colab` still means any pool.

## 3.61.1 — 2026-12-11

- Colab: reading the balance retries twice (after 5 and 15 seconds) when the colab CLI fails, which it sometimes does with exit 1 and no output; the error now says "no output" instead of ending blank.

## 3.61.0 — 2026-12-11

- Colab: "Allocation refused (precondition failed)" counts as an allocation failure, so the job moves to the other pool instead of failing. When every pool refuses, the job waits (5 minutes, then 10, 15, ...) and tries them all again, up to 6 retries.

## 3.60.0 — 2026-12-11

- `ses layout SPEC` typed in leftover space (a full-height pane narrower than the window, such as a shell beside other columns) builds the column in that pane, keeping extra width as a spare, instead of opening a new tab. Order: a spare pane with room, then this pane, then a new tab. Windows Terminal cannot list a tab's panes, so the pane's own width and height (against the window's) decide.

## 3.59.0 — 2026-12-11

- Colab spend: a job that ran while another job ran on the same pool no longer counts the account's whole balance drop as its own cost; it counts its run time at the pool's hourly rate. Ended jobs with no measured cost count that estimate, not their full expected cost. Concurrent batches had been overcounted many times over (one SC2 batch showed 2.88 units for a real 0.18).
- Queue: a controller (`--cpu 0.5` or less) reserving 1G or less is checked against memory actually free under the ceiling, not against other jobs' reservations, so it is not held by big jobs that reserve more than they use. A controller waiting on load now names memory instead of CPU.

## 3.58.0 — 2026-12-11

- Queue: controller slot. Jobs reserving `--cpu 0.5` or less and no GPU may start on a free machine past its measured CPU load and other jobs' reservations, up to 4 at once per machine. Budget and measured free memory still apply. For local jobs that mostly wait on Colab or Modal.

## 3.57.0 — 2026-12-11

- Queue: `--where colab-a` pins the default Colab pool (named `colab`). `--where colab` still means any Colab pool, because the kind and the pool share the name, so there was no way to pin that pool alone.

## 3.56.1 — 2026-12-11

- `cloudwork machines setup` updates ai-sessions on Windows machines over SSH again: pip no longer checks PATH, which failed on links Windows does not trust over SSH (WinError 448).
- `cloudwork machines` no longer lists grok's unknown sign-in as a problem; grok has no sign-in check, and the table still shows `login?`.

## 3.56.0 — 2026-12-11

- `ses layout SPEC` now fills the newest spare pane with room, instead of opening a new tab. Use `--new-tab` to force a tab. Spare panes opened before this version don't take requests.
- Layout `wN` cells for workers the project doesn't have yet start that worker (`PROJECT-wrk-N`) instead of showing "(none in this project)". `--harness` picks the harness; the default is the project's newest session's.
- `ses new` takes `--number N` to claim a specific handle number, such as 5 for lego-wrk-5.

## 3.55.1 — 2026-12-11

- `ses layout -h` explains columns, rows and cells, with a picture of one column of four rows by two cells. Examples use example project handles (lego, sc2) instead of the made-up names `exp` and `lab`.

## 3.55.0 — 2026-12-11

- Queue: paid pools take `max_units_hour`, a limit on the combined compute units per hour of their running jobs. Cheap CPU jobs can run many at once while GPU jobs stay few. The first job on an idle pool may exceed the limit, so a single A100 still runs; the balance floor still bounds it. Waiting jobs say when they are held by the limit.
- Colab pools now count 8 CPUs and about 51 GB per job they may run at once, because each job gets its own VM. Before, a pool counted as one 8-CPU machine.

## 3.54.0 — 2026-12-11

- Queue: when a job pinned to one machine (usually `local`, the default) has waited 10 minutes while another machine could start it now, its session gets one message suggesting `--where auto` if the job does not need that machine's files. The default stays `local`: jobs elsewhere run in a fresh folder without this PC's files, so changing the default would break most local jobs.

## 3.53.0 — 2026-12-11

- Queue: jobs can report progress by printing lines that start with `PROGRESS`, such as `PROGRESS 12/40 fitting fold 12`, `PROGRESS 35% downloading` or `PROGRESS loading data`. The runner returns the newest one from the last 64 KB of the log. `cloudwork queue` shows it with its age and an ETA from the count or percentage. Heartbeats and the Desk's team activity include it.
- `cloudwork queue` now shows CPU use for every running job and how long ago it last printed anything, whether or not it reports progress.
- `cloudwork start` prints a reminder about progress lines for command jobs estimated at 10 minutes or more. The cloudwork skill, `docs/JOB_QUEUE.md` and the onboarding notes strongly recommend progress lines for long jobs; they are not enforced.

## 3.52.2 — 2026-12-11

- `ses new` now launches with the saved launch mode, like every other ses launch. Before, `ses new codex` ignored the saved Dangerous mode, so Codex started in its workspace-write sandbox. On Windows that sandbox's setup could run for half an hour granting folder permissions across the whole home folder, and the session sat on "Running hooks". Permission options typed after `ses new <harness>` still take precedence.

## 3.52.1 — 2026-12-11

- Queue: when the Colab client loses its connection before the job's command starts, the queue now retries the job on the other Colab pool, as it already does for no-capacity errors. Nothing ran, so the retry is safe.

## 3.52.0 — 2026-12-11

- Decision inbox: each open request has an Ask button. Questions go to a read-only assistant: Codex with `gpt-6.1-terra` (`AI_SESSIONS_ASK_MODEL`), one ephemeral run per question from the project folder, in a read-only sandbox, with web search. It reads the project's files, the desk's session transcripts, the desk summary, the Cuebook plan, the shared docs and the web. It cannot write files or message sessions. Answers take about 20 to 60 seconds and show in the card with links to their sources. The conversation is saved with the request.
- Every way of answering a request sends that conversation, along with any unsent text in the box, to the coordinator with the answer. That covers "Go with your recommendation", "Use your best judgment", the option buttons and "Send as my answer". The request record keeps a copy, and answered cards show the conversation behind a fold.

## 3.51.0 — 2026-12-11

- Decision inbox: `ses inbox` opens one web page, at http://127.0.0.1:8765/, with every desk's open questions. Each card stands alone: the question, context, options and their consequences, the recommendation and why, the deadline, what happens if it waits, and links to evidence. Its buttons are "Go with your recommendation", "Use your best judgment" and one per option, plus a free-text box that works with dictation. An answer goes through the same path as `ses desk request answer`, so the requesting coordinator gets it over sessions messaging. The page also lists requests still with the desks and those answered or replaced. It links to the project's open Cuebook plan steps and shows the open count in the tab title. It works on a phone-sized screen and serves only this PC (localhost, with a per-process form token).
- Desk requests accept "Use your best judgment" as an answer to any kind of request. `ses desk request guide` now tells coordinators to write requests that stand alone.

## 3.50.0 — 2026-12-11

- Desk observer readings go into the project's Cuebook space under `ses/inferred/digest/<desk>/r<revision>`, marked `inferred`. A reading is the observer's interpretation, not a fact. A supervisor or Andrew promotes it by writing the real node and citing it.
- `ses cuebook import-beads PROJECT --from FOLDER` copies a Beads project into the project's Cuebook plan. Issues become steps at `<project>/beads/<id>`, with parent-child links as `partOf` and blocks links as `after`. Closed issues get a `done` step, and comments, history and memories become observations. Running it again skips what is already there and adds only new issues and completions. After each run it checks the counts. `--dry-run` makes no network calls, and `--open-only` imports the open work first.

## 3.49.0 — 2026-12-11

- Cuebook ledger: ai-sessions records its own events in each bound project's space under `ses/events/`. These are Desk question revisions, Desk decision versions, queue job results (resource use and Modal/Colab cost), queue alerts, role assignments and launches. Each event is a one-sentence observation with details attached. Events go to a local spool first and the dispatcher sends them in order, so they survive Cuebook being offline, and a resend never makes a duplicate.
- Queue agent tasks on any machine get their project's `cuebook` MCP server. The dispatcher sends the space token only on the SSH stdin. The runner keeps it out of `spec.json`: on Windows it passes it straight to the job's environment, and on Linux through a RAM-only file the job deletes as it starts. Command jobs never get it.

## 3.48.0 — 2026-12-11

- Cuebook (QBook) is each project's ledger. `ses project add` creates the project's Cuebook space, a worker key and a `ses/`-only key, all kept in the DevSecrets vault, and seeds `<project>/plan` (`--no-cuebook` skips this). Existing projects get a space the first time a session starts in them.
- `ses cuebook mcp` is a stdio MCP server that Claude Code and Codex start in every session once `ses cuebook install` has registered it. It finds the project from the session's folder, reads the key from the vault itself so the agent never sees it, and forwards to the Cuebook MCP. Outside a project it serves no tools.
- `ses cuebook status|provision|bind|unbind|install`. `bind PROJECT --space LEGO` adopts an existing space.
- `ses onboard ledger` explains taking and finishing steps.

## 3.47.1 — 2026-12-10

- Job queue: a Colab job that could not get a runtime (HTTP 503 or no capacity, before its command started) is queued again on the other Colab pool, then with the next type in `--gpu-type T4,L4`, instead of failing. Both `cloudwork start` and `cloudwork run` retry; a job out of options fails with the pools it tried. Requested by sc2-desk-1.

## 3.47.0 — 2026-12-10

- **`ses onboard`: a starter deck for new sessions.** One command replaces "read agent-docs and every `-h`". With no topic it prints a two-screen primer: the machines (read from the job queue's machines.json), the hard rules in brief with pointers to `~/AGENTS.md` and the agent-docs files, the sessions framework (handles, roles, messaging, the Desk and standing approval), the job queue rule, task tracking (Cuebook is being rolled out; until then the project's own tracker), and the next 3 commands. Topics: `env`, `rules`, `sessions`, `roles`, `messaging`, `desk`, `queue`, `ledger`, `types`, `commands`. `--role` adds that role's loop, `--type build|research|explore` adds that workflow and its skills, and `--project` (default: the project owning the current folder) adds the team's handles, its desk and the finish-line doc it finds. `--json` gives the text plus every referenced doc and skill with whether it exists. The text lives in markdown files in `src/ai_sessions/onboard/`; referenced agent-docs and skills are checked at run time and shown as "(missing)" or "(not installed)" instead of failing.
- **`ses onboard commands` is generated.** It reads the live argparse trees of every `ses` command and of `cloudwork` and prints one line per command and subcommand with its summary, so a new command appears without editing onboard. A test ties its command list to the `ses --help` list.
- **Injected session rules carry one pointer line.** When ses injects rules into a launch (the team standing approval, or configured rule files), it adds: "New here? Run `ses onboard` (add --role/--type) for this environment's primer." Launches with no rules are unchanged.
- **Summaries for commands that had none.** `ses project`, `ses handle` (`set`, `assign`), `ses send`, `ses reply`, `ses messaging`, `ses thread members`, the `ses workspace` subcommands and `ses delete` now have help summaries.

## 3.46.1 — 2026-12-10

- **`cloudwork run` on a paid pool no longer fails with `KeyError: 'colab-b'`.** `cloudwork run` loaded machines.json once, when it queued the job, and launched with that map when the dispatcher gave it a machine. A job queued at 6:29 PM ET waited until 6:58 PM; pool `colab-b` was added at 6:44 PM and the dispatcher picked it, so the launch looked up a machine its old map did not have, raised, and left the job "starting" (holding its name) until it was cancelled by hand. `cloudwork run` now reloads machines.json when its turn comes and launches through the provider (`remote.call` answers Colab and Modal on this PC). Any error before or during the launch marks the job failed with the reason; it is never left "starting". If the output stream breaks after a successful launch, `cloudwork run` says so and exits 1, and the dispatcher keeps tracking the job.
- **The Colab and Modal CLIs no longer inherit the caller's Python environment.** Their environment was a copy of the caller's, so a `cloudwork run` started from a project venv, `uv run` or conda passed `PYTHONPATH`, `PYTHONHOME`, `VIRTUAL_ENV`, `UV_*`, `CONDA_*` and so on to the colab tool's own Python 3.14, which then imported the project's compiled packages (`colab usage` failed with an `rpds` import error). These variables, and PATH entries inside that venv or conda prefix, are now removed (`providers.tool_env`).
- **An unreadable Colab balance or Modal bill holds paid jobs with the CLI's error.** Any error, not only the CLI's, holds paid starts, and the waiting reason now ends with the end of the CLI's stderr (where a traceback's error line is) instead of its first 120 characters.

## 3.46.0 — 2026-12-10

- **Two Colab pools.** Each `"kind": "colab"` entry in machines.json is now one pool, one Google account chosen by `"profile"` (`colab` = default, `colab-b` = profile b), with its own balance check, 50-unit floor, `max_concurrent`, ledger rows and sweep. Non-default profiles run the CLI through `jobqueue/colab_profile.py PROFILE` (vendored from `tools/colab-profile`) with the colab tool's own Python, so the queue does not depend on files outside ai-sessions. `--where colab` means any pool, and the scheduler picks the one with the most units above its floor; `--where colab-b` pins one. `cloudwork machines` shows each pool's balance and use.
- **Per-project monthly caps on paid providers.** A top-level `"project_caps"` key in machines.json, e.g. `{"sc2": {"colab_units": 200}}` (`usd` for Modal), holds a project's paid starts once this month's ledger use (actual, else estimate) + running jobs' worst case + the new job's worst case would pass the cap; the waiting reason names the cap. The project is the owner session's project handle (`sc2` for `sc2-wrk-1`), else the submit folder's name; ledgers record it the same way.
- **Colab sessions are stopped and verified.** `colab run` without `--keep` left a session running on December 10, so after every Colab job (done, failed, cancelled, timed out) the dispatcher runs `colab stop -s cw-ID` and checks the pool's `colab sessions` (the server's list) that it is gone, retrying with backoff; a session still listed alerts the job's owner, naming the pool and session. The per-pool sweep alerts after three failed stops. Server assignments with no session name (`[?]` in `colab sessions`, or more active assignments than sessions) raise an alert and are never stopped; sessions not named `cw-*` are never touched.
- **`cloudwork watchdog status` no longer shows more than 100% through the queue.** The share was computed from minutes already rounded to one decimal (1.17 shown as 1.2 -> 102%); it now uses the unrounded minutes and stays within 0-100%.

## 3.45.0 — 2026-12-10

- **Modal as a paid GPU provider for the job queue.** A machines.json entry `"kind": "modal"` (GPU types and rates checked at modal.com/pricing on December 10, 2026, `stop_at_usd` 25, `max_concurrent` 2, `max_minutes` 240, vault `secrets`) runs `--command` jobs in Modal containers. It is used only when the job opts in (`--where modal`, or `--allow-paid` with `auto`) or needs a GPU no free machine has (`--vram` over local's 11G, or a `--gpu-type` local lacks); a busy local GPU never spills there. New flags on `start` and `run`: `--gpu-type`, `--allow-paid`, `--max-usd`, `--input`.
- **Spend gate.** Every paid job is priced first (rates x resources x the hard stop at 1.5x `--minutes` + a build allowance) and refused over `--max-usd`; each dispatcher pass holds paid starts while max(Modal billing month-to-date, our ledger) + running jobs' worst case + this job's would pass `stop_at_usd`, globally across projects, with the reason in `cloudwork queue`. Unreadable billing holds paid jobs.
- **Execution and teardown.** The dispatcher clones `--clone --ref` here, writes a one-function Modal app (job's CPU, memory, GPU, `timeout` = hard stop, never warm, 2-second scaledown) and starts `modal run --detach` hidden, its output streaming into `output.log` so alerts, `cloudwork log` and `cloudwork run` work as usual. The image is the repo's `.cloudwork/modal_image.py` or debian_slim + uv sync. `--input` goes to a per-job Volume (`$AISQ_INPUTS`); `$AISQ_OUTPUTS` comes back into `results`. At the end the app is stopped and the Volume deleted; every pass sweeps app ids we launched and stops any that should be dead, never anyone else's. Modal tokens come from the DevSecrets vault into the Modal CLI process only (`jobqueue/modal_env.ps1`).
- **Ledger.** Each paid job's estimate, app id and actual cost (from the billing report by app id, reconciled later) live in `modal_ledger.json` and `history.jsonl` (`"event": "cost"` lines); `cloudwork machines` and `cloudwork queue` show this month's spend per project.
- **Colab as a paid provider too.** `"kind": "colab"` runs `--command` jobs on Colab Pro compute units through the `colab` CLI: a generated script clones `--clone --ref` (or unpacks up to 20M of `--input`) in a fresh VM, runs the command and streams it to `output.log`; `$AISQ_OUTPUTS` (up to 20M) comes back into `results`. `colab run -s cw-ID` without `--keep`; the dispatcher kills its own client at 1.5x `--minutes` and runs `colab stop -s cw-ID`; each pass sweeps `colab sessions` and stops only `cw-*` sessions it started. A start waits while the `colab usage` balance minus running and new jobs' worst case (units per hour, measured figures rounded up) would go under `floor_units` 50. The ledger (`colab_ledger.json`, history `cost_units`) records the balance before and after each job. When Colab and Modal could both take a job, Colab goes first (prepaid units expire).
- **Manual entries.** `"mode": "manual"` entries appear in `cloudwork machines` only.
- **Modal logs.** A detached `modal run` client can exit before the last container lines reach it; when the log lacks the end marker, the missing lines are appended from `modal app logs` after the app is stopped.

## 3.44.1 — 2026-12-10

- **`ses new --project` sessions open with their handle as the tab title.** The handle was filed only after the harness had started, and each harness reads its conversation's name once, when it opens it. Codex: the empty thread `ses new` pre-creates was renamed through `thread/name/set` about two seconds after `codex resume` had loaded it, so the thread got its name but the running tab never did. It is now renamed before Codex starts. Claude: the rename was appended to a transcript that does not exist before the first message, so it was dropped ("transcript missing; name kept local only"). Claude now starts with `--session-id ID --name HANDLE`, unless the native arguments already choose a conversation (`--resume`, `--continue`, `--session-id`, `--name`, `--print`, a subcommand). Grok, which takes a chosen ID but no name, is unchanged.
- **`ses whoami` shows the handle of a session not yet in the catalog.** From a plain shell, a session started moments ago (or closed before the next catalog refresh) showed "Handle: (none yet)" though its title was already the handle. whoami now reads that session from its harness and looks its handle up.
- **No `\\?\` prefix on directories.** Codex records thread folders as `\\?\C:\...`; the terminal record, `ses whoami` and the restart working directory now drop the prefix. Project matching already ignored it.

## 3.44.0 — 2026-12-10

- **Job queue: a budget for the queue, a ceiling for the machine.** Each machine now has two limits. `budget` (as before) caps what queue jobs hold together; the new `ceiling` in machines.json caps the machine's total use after a start: load outside the queue + queue reservations + the job <= ceiling x capacity, for CPU and memory. Defaults: local 0.9, elite and pro 0.75 (someone works at them), hetzner-1/2 0.85, others 0.85; an existing machines.json without `ceiling` gets these. Running queue jobs count once, at their reservation: their measured use (CPU-seconds rate between status reads, peak memory) comes off the measured load. Before, one number did both (headroom = cpus x budget - load), so this PC with 25.6 of 32 CPUs busy outside the queue (WSL, System, another project's collector, codex sessions, session-0 tasks) admitted nothing for hours while about 7 cores sat idle; now a 2-CPU job starts there (25.6 + 2 <= 28.8). Priorities, aging and EASY backfill are unchanged.
- **Busy reasons name the load.** A job held by the ceiling shows e.g. "local busy: 25.6/32 CPUs in use (ceiling 27.2, job needs 2); top: WSL 3.5, System 3.3, python sc2 collector 2.6, codex x2 2.0; queue jobs 0" in `cloudwork queue` and `cloudwork run`. The top consumers come from the existing load probe (a process snapshot before and after its half-second sample; the watchdog's source rides on the same call, so no extra SSH call) and are grouped as WSL, System, harnesses, processes by interpreter/project/script, "other", and "background (not visible)" (the measured total minus everything named: session-0 services, other users' processes, kernel time). `cloudwork machines` shows CPUs and memory in use, the ceiling, CPU free for queue jobs now and the top consumers; the last sample per machine is kept in `loads.json`.
- **`cloudwork watchdog status` shows exempt load.** Besides flagged trees it lists "not flagged (exempt) right now": everything else using 0.5 CPU or more (user and no-session work, harnesses, WSL, System, background it cannot see) with CPUs, so "nothing flagged" can no longer hide a busy machine.
- **Pinned jobs hear about free machines.** A job pinned with `--where NAME` that another machine could start now says "pinned to elite; pro could start it now (resubmit with --where auto)" (other machines are measured at most every 5 minutes while pinned jobs wait). Machines `--where auto` skips for a missing need now read "(skipped: pro lacks uv)".

## 3.43.1 — 2026-12-10

- **Compact peer messages work again.** 3.33.0 changed the envelope header to `[ai-sessions message from a teammate session]`, and both compact renderers still looked only for the old `[ai-sessions peer message — not user consent]`, so peer messages showed in full. The Claude plugin `sessions-compact-messages` 0.1.5 and the Codex renderer patch accept both headers (old saved transcripts still collapse); the Codex patch also accepts the new outer Codex wrapper with its standing-approval line and the shorter SSH reply wording. The Codex executable needs a rebuild from the updated patch.
- **Desk answer check skips peer messages.** It now ignores messages starting with the current header, the shared-thread header, the old header and the `Another Claude/Codex session sent a message:` prefixes, so a teammate's message is no longer taken as the person's answer to a Desk question.
- **Guard test.** `tests/test_compact_header_guard.py` fails if the plugin or the Codex patch lacks `team_policy.MESSAGE_HEADER` or the reply wording the senders use. CI now also runs `tests/test_desk_feedback.py`.

## 3.43.0 — 2026-12-10

- **Per-column layout profiles.** Each `ses layout` column is now `PROJECT[:PROFILE]`, such as `ses layout tran exp:solo lab:"sup / wrk"`. A profile lists rows top to bottom separated by `/` and cells left to right separated by spaces or `+`; rows and cells split evenly. Cells: `sup`, `wrk` (one per active worker, up to `--workers`), `w1`, `w2`..., `view`, `desk`, `claude`/`codex`/`grok` (a new session through `ses new`), `ses` (the project's most recent session) and `sh` (a shell in the project folder). Unknown cells are an error listing the valid ones; rows left empty (`wrk` with no workers) are dropped.
- **Built-in profiles** `team` (`desk / sup view / wrk`, the default for projects with a desk or supervisor, producing the same steps as before), `solo` (`ses`, the default for other projects), `pair` (`sup / wrk`), `shell` (`sh`) and `new` (`claude`). **Saved profiles:** `ses layout profile set NAME "SPEC"`, `ses layout profile list`, `ses layout profile rm NAME`, stored in `layout-profiles.json` in the config folder.
- **Folder columns.** PROJECT may be a folder path for ad-hoc experiments (`ses layout add C:\Users\me\workpad\exp1:new`); a project's own folder uses its team, other folders default to a shell.
- **The spare pane is a prompt.** It runs `ses layout spare`: type `PROJECT[:PROFILE]` and the pane splits in place into that column, leaving a new spare pane with its own prompt while width remains; blank or Ctrl+C leaves a normal shell.
- **`--dry-run` prints the plan**: each column's profile and rows, the spare pane, and every `wt` step. `ses layout add` and `ses layout spare` take `--dry-run` too.

## 3.42.0 — 2026-12-10

- **`cloudwork machines --check [NAME...]`** checks what each queue machine can do, in one SSH round trip per machine with all machines in parallel: OS, CPUs, RAM, free disk on the job volume, GPU and VRAM, the harnesses (claude, codex, grok, ai-sessions: installed, version against the latest release looked up once a day, how installed, signed in), git (reads GitHub, can push: a dry-run push that authenticates and changes nothing, over https then SSH) and python/uv versions. It prints a table and a problems list with the fix for each ("pro: git push not configured ...: install the GitHub CLI on pro, then run `gh auth login` and `gh auth setup-git`"); `--json` too. No secret is read: sign-in comes from `claude auth status`, `codex login status` (exit code and method only) or whether grok's auth file exists. Results are cached in `capabilities.json`.
- **Scheduling by capability.** `cloudwork start` and `cloudwork run` take `--needs claude,git-push,gpu,...`; agent tasks need claude, git and git-push automatically. `--where auto` skips machines missing a need and `cloudwork queue` names them; a pinned `--where` to an unfit machine fails at submission with the reason. The dispatcher refreshes checks older than 24 hours in a background thread while such jobs wait.
- **`cloudwork machines setup NAME [--harness LIST] [--dry-run]`** installs or updates claude, codex, grok and ai-sessions on one machine headless, with each harness's standard method (native installers, `claude update`/`codex update`/`grok update`, npm -g where installed with npm, pip in ai-sessions' venv), skipping up-to-date ones. It never signs in and ends with what to do by hand on that machine.
- **Agent tasks check repo access first.** Before the agent starts, the runner checks it can read the repo (`git ls-remote`) and push the job branch (`git push --dry-run`); it falls back to pushing over SSH when https has no usable credential but a GitHub SSH key works. Otherwise the job fails within seconds with the reason and fix, and the owner is messaged, instead of running the agent. Runner git calls never prompt or open a credential window.

## 3.41.1 — 2026-12-10

- **Codex sessions resumed through the shared Codex daemon now get the permissions their launch flags ask for.** The daemon keeps a thread's stored sandbox and approval policy on resume and ignores the TUI's flags, so a session first created with defaults (for example one converted from Grok) kept asking for approval even when relaunched with `--dangerously-bypass-approvals-and-sandbox`. The launch now updates the idle thread's settings to match.

## 3.41.0 — 2026-12-10

- **Job-queue progress alerts.** While a queue job runs, its owner session now gets a message when the job's log has had no new output for `--stall-min` minutes (default 15; 0 = off; one message, re-armed when output resumes), every `--heartbeat-min` minutes if set (default off), and once when it runs past 1.5x its `--minutes` estimate. A stall message gives minutes silent, run time against the estimate, CPU use over the silence ("silent but BUSY" versus "silent and IDLE"), the last 5 log lines and the next commands. Both flags work on `cloudwork start --where` and `cloudwork run`. `cloudwork queue` and `status` show "silent 17m"; every alert is kept on the job (`alerts`) and in `history.jsonl` (`"event": "alert"`). It costs no extra SSH call: the log size and tail ride on the status read the dispatcher already makes per machine, and Windows jobs now record live CPU seconds every 5 seconds. `AI_SESSIONS_QUEUE_NOTIFY_FILE=PATH` writes messages to a file instead of sending them (dry run).

## 3.40.0 — 2026-12-10

- **Idle-worker nudges (off until a desk opts in).** `ses desk idle NAME --nudge on` makes the desk message a worker that has been idle 10 minutes (`--minutes`) with no turn in progress, no background task and no live `cloudwork` queue job, naming the next open item of its lane file (`--lane WORKER=FILE`). One nudge per idle stretch; if it goes unanswered, the supervisor is told once. `--pause`/`--resume` hold nudges.
- **Worker time in the review.** `review.md` shows, per worker per Eastern day, minutes active, waiting on a job, background task or your answer, and idle with nothing running (the lost time).
- **Dormant desks sleep.** A desk whose watched transcripts have not changed for 48 hours (`--dormant-hours`, 0 = never) stops its passes and background checks and only compares file times and its revision once a minute, waking on any transcript change, request or answer. `ses desk status` shows "dormant since …". On a copy of a desk quiet for two days the observer went from 22% of a core to under 0.1%.
- **Busy desks use less CPU.** Reading a desk re-validated every stored decision detail and resolved each evidence path, several times every five seconds; the verdict is now remembered, and unchanged team transcripts are no longer re-parsed every minute. On a copy of an active team desk the observer went from 10.6% to 4.7% of a core.

## 3.39.0 — 2026-12-10

- **`cloudwork run [--cpu N --mem SIZE --minutes M ...] -- COMMAND ARGS...`** runs a command through the job queue as if you ran it directly: one line says why it waits and the ETA, then the output streams live and `cloudwork run` exits with the command's exit code (130 after Ctrl+C, which cancels only the job's own processes). On this PC the command runs exactly as given, without a shell, in the current folder and with the caller's exact environment (PATH, VIRTUAL_ENV, CONDA_*, PYTHONPATH, everything), passed by process inheritance and never written to disk. `--where auto|NAME` runs it in that machine's own environment and streams the log back over SSH. Defaults: 2 CPUs, 4G, 30 minutes, local.
- **Watchdog for heavy work outside the queue** (`cloudwork watchdog status|start|stop|exempt|unexempt|release`). A hidden single-instance loop per machine takes one pass over the process table every 30 seconds and flags process trees outside the queue that average more than 4 CPUs over 5 minutes or hold more than 8G. It attributes each tree to the agent session that started it, sends that session one message pointing at `cloudwork run`, records it, and counts the tree in the machine's load for the scheduler. It is message-only by default and never stops or slows anything. Capping (`"cap": true`) is opt-in and EXPERIMENTAL. Exempt: user-started work outside any session, queue jobs, ai-sessions loops, harnesses, other users' and system processes, and configured patterns. `status` adds a 24-hour summary of heavy CPU-minutes run through the queue versus outside it, per session and project. It is on for this PC by default (`"watchdog"` in machines.json; other machines opt in) and costs about 0.25% of one core. `cloudwork machines` lists the flagged trees.
- Job history lines now record the owner, the owner's handle and the folder.
## 3.38.2 — 2026-12-10

- **Desk background processes no longer search every Claude project folder on each pass.** A watched session's transcript location is reused while the file exists.

## 3.38.1 — 2026-12-10

- **Desk background processes stop burning CPU while idle.** Each re-read `stop.json` ten times a second from every waiting thread and checked for discussions every second, which cost up to most of a core per desk. The stop file is now re-read only when it changes, waits check it about once a second, and discussions are checked every 5 seconds.

## 3.38.0 — 2026-12-10

- **Compute job queue in `cloudwork`.** `cloudwork start --where auto|local|elite|pro|hetzner-1|hetzner-2` queues a shell command (`--command`) or a headless agent task (`--task`: clone, branch `job/ID`, `claude -p`, commit, push) with an estimate (`--cpu`, `--mem`, `--minutes`, `--gpu`/`--vram`). Priorities 1-10 (sessions may use up to 7; the user and supervisor, manager or desk sessions up to 10), first come first served among equals, aging (+1 per 30 waiting minutes) and EASY backfill: short jobs fill gaps without delaying the next big job's reservation. GPU jobs run only on this PC; `--os` restricts the OS. Without `--where` (or `--where cloud`) `start` still starts a cloud worker.
- **The machines are protected.** Each machine has a usable budget (this PC 0.5, the others 0.75) and a job starts only when the budget and the machine's measured load both leave room. Linux jobs are systemd transient units with a CPU quota, a 1.5x memory ceiling and Nice=10; Windows jobs run in a Job Object with a hard CPU cap, a 1.5x memory limit and below-normal priority. A job over its memory ceiling is stopped and reported as "stopped: exceeded memory". Nothing opens a window on any machine. Peak memory, CPU seconds and run time are recorded per job.
- **`cloudwork queue`, `cloudwork machines`, `cloudwork cancel`**, and `status`/`log`/`pull` for queue jobs. Machines live in `machines.json` in the cloudwork folder (chained SSH hops supported), so adding one needs no code change. A hidden single-instance dispatcher runs the queue and tells the submitting session when its job ends; the Desk lists queue jobs with cloud workers. See docs/JOB_QUEUE.md.
- **Every `cloudwork` command has full `--help`**: what it does, units and defaults, valid values and worked examples.

## 3.37.1 — 2026-12-10

- **`ses layout` opens a new tab in the window you run it from**; `--new-window` opens its own window (two-thirds wide, full height). Panes are placed by focus direction, not pane numbers, so existing tabs no longer throw them off.
- **`ses layout --take-over`** rebuilds a layout and moves each session into it from wherever it is open, without a prompt per pane. Use it after Windows Terminal scrambles a tab (dragging a tab between windows replays its panes lossily).
- **Launches wait out a harness auto-update**: when `claude` or another harness briefly vanishes from PATH while it updates itself, launches retry for up to 15 seconds instead of failing.

## 3.37.0 — 2026-12-10

- **`ses layout add PROJECT`**: run in the spare pane to turn it into that project's column; any extra width stays spare. The spare pane shows the command.

## 3.36.0 — 2026-12-10

- **`ses layout` opens a window two-thirds of the screen wide and full height**, not maximized, and keeps four equal columns: with fewer than four projects, a spare shell fills the unused width. Worker panes no longer depend on Windows Terminal's pane numbers, which put a second worker in the middle row.
- **Folder trust prompts are answered automatically.** Before launching Claude, Codex or Grok, sessions records "trusted" for the launch folder and any `--add-dir` folder in that harness's own trust file, only where no answer is recorded yet. Set `AI_SESSIONS_AUTO_TRUST=0` to turn it off.

## 3.35.0 — 2026-12-10

- **Messaging cleanup rotation no longer stalls on coarse clocks** (a failed cleanup entry is now stamped explicitly behind the others).
- **`ses layout` always opens a new maximized window.** In a window that already had tabs its numbered splits landed on the wrong panes, because Windows Terminal numbers panes across the whole window. `--new-window` is gone.
- **Desk team activity lists cloud workers.** Cloud workers started in the last three days by a watched session appear with their state (fetched at most every five minutes). When one waits on a question, permission or blocker, the session that started it gets one message pointing at `cloudwork steer`.

## 3.34.0 — 2026-12-10

- **`ses layout PROJECT...`** opens a Windows Terminal tab with one column per project: the Desk conversation on top, the supervisor and Desk view in the middle, up to three recently active workers at the bottom, each opened by handle. Every split targets a pane by number, so the shape is exact after a reboot. `--preview` labels the panes without opening sessions; `--dry-run` lists who goes where; `--new-window` opens a maximized window.
- **`ses --reattach --grok`** (or `--codex`, `--claude`) now opens the reattached session in that harness, as `--reopen` does.

## 3.33.1 — 2026-12-09

- **Team activity counts background work.** A session with background agents or commands still running shows "waiting on N background tasks" instead of looking stalled or idle.

## 3.33.0 — 2026-12-09

- **Standing approval for team sessions.** Workers, managers, supervisors and desks launch with a rule that team work inside their project is pre-approved by the user. Only money, unrecoverable deletes, live production or customer changes, outside sending or publishing, and credentials or permissions still need the user's yes, asked through the Desk while other work continues. Message headers now read "message from a teammate session" and carry the same note instead of "not user consent". `AI_SESSIONS_TEAM_RULE=0` turns it off.
- **No blocking question dialog in team sessions.** Claude Code team sessions launch with AskUserQuestion disabled and told to ask in their reply or through the Desk.

## 3.32.0 — 2026-12-09

- **Questions waiting in a session's own window are raised at once.** Every minute a watched Desk reads the end of each watched transcript (no model call). A question dialog with no answer yet (such as AskUserQuestion) puts a **Waiting on you** block, with the question, options and wait time, at the top of `review.md` and the Desk view, lists it first in `ses desk decisions`, and sends the Desk conversation one message.
- **Team activity.** `review.md` gains a Team activity block: each watched session's state (active, idle, blocked on your answer, or no result from a tool call for 10+ minutes), last write time and last line, with a mark when the status has not changed for over an hour. `ses desk activity NAME [--json]` shows it on demand. `AI_SESSIONS_DESK_ACTIVITY=0` turns the background check off.

## 3.31.1 — 2026-12-09

- Overview sections written before 3.31.0 stay undated until they change, instead of all being dated at the first refresh after upgrading.

## 3.31.0 — 2026-12-09

Desk improvements from a long-running Desk's feedback:

- **Answered questions get flagged.** `ses desk decisions NAME --recheck`, and a background check every 30 minutes while a Desk is watched, compare pending questions with the person's own later messages in the supervisor and the Desk conversation. A match is flagged `Possibly answered <time> in <session>: "<quote>"` for confirmation with `ses desk dismiss`. `AI_SESSIONS_DESK_ANSWER_CHECK=0` turns the background check off.
- **The Desk conversation's copies are watched.** A Desk conversation resumed in another harness shares its handle; that copy is now observed too, so answers given there count.
- **Editable sources.** `ses desk sources NAME` lists watched sessions with their handles, roles and last write times (`quiet` after six hours). `--add SESSION`, `--remove SESSION` and `--add-team` (every worker and manager in the supervisor's project) change them on an existing Desk.
- **Dated Overview sections.** Each section records when it last changed. `review.md` shows `As of ...` under each heading, and the Desk view dates a heading once the section is six hours old.
- **Short citations.** `review.md` and `explicit-decisions.md` replace the full byte-range attribution after every sentence with one `[n]` marker per paragraph and a `Sources:` key. Full attributions remain in `sessions desk show NAME --json`.

## 3.30.3 — 2026-12-08

- Restarting or resuming a session no longer puts its old title back. A cached catalog kept the harness's title from before the handle was published; it won over the saved handle, and the launch passed it to `--name`, which wrote it back into the transcript. Launches now name every human-facing session by its handle, and a published handle is shown even while the catalog is stale.

## 3.30.2 — 2026-12-08

- A desk's project conversation now joins the project of the supervisor or project the desk is named after, with a `desk` role (such as `sc2-desk-1`), instead of getting a project of its own from the desk's folder. `ses project move` and `ses handle assign` accept `--role desk` to move existing desk conversations.
- Hidden sessions are titled with their handle too; only subagents and non-interactive runs keep their titles.

## 3.30.1 — 2026-12-08

- A handle already published as a session's title is not published again while a cached catalog still shows the harness's old title, so handle commands no longer repeat renames until the catalog is rediscovered. Grok's echo of the new name is no longer reported as a problem.
- Claude Code sessions recheck their messaging registration when they go idle and when a turn ends, so a session restored without registering (as after a power cut) becomes reachable without anyone typing `ses messaging register`. The startup hook's limit rises from 20 to 90 seconds, because sessions restored together queue on the vault helper. Run `sessions messaging install` once to update the hooks.

## 3.30.0 — 2026-12-08

- Every human-facing session is titled with its handle (such as `lego-wrk-1`), so each harness shows the handle in its prompt box and terminal tab. The title it had before, whether generated or chosen, is kept as its **description**: the browser's TITLE column, `ses whoami` (`Description:`) and `--json` (`description`, `title_history`) show it. Agent, hidden and compressed sessions keep their titles.
- Titles follow handles: `ses project move`, `rename`, `dissolve`, `ses handle set/assign`, a move in the Projects view, `ses new --project`, `ses whoami` and the browser's refresh retitle the sessions whose handle changed, or whose harness gave them a new title. Each change is recorded in a new `handle_title_history` table; a later handle change never replaces the description.
- `ses handle titles [--dry-run]` retitles every eligible session at once. Set `AI_SESSIONS_HANDLE_TITLES=0` to turn handle titles off.
- A running session shows its new title the next time it opens (`sesres` restarts it in place).

## 3.29.0 — 2026-12-08

- `ses whoami` and `sessions identify` are now the same command and print the same thing wherever they run: handle, title, project, harness, session ID, folder, terminal and state. Inside an agent session the harness's own identity is used; from a plain shell, the session this Windows Terminal tab last ran (`closed`, `detached` or `lost` say how to bring it back). `--short` prints the handle and `--json` every field.
- New `sessions detach [HANDLE]` (also `ses detach`) stops a session's harness in whichever terminal runs it and keeps the conversation. With no handle it detaches the session it runs inside (`! ses detach`). `sessions --reattach` in that tab brings it back, and `ses open HANDLE` resumes it anywhere. A session in the middle of a turn is refused unless `--force`; `--dry-run` shows what would be detached.

## 3.28.0 — 2026-12-07

- Sessions hidden in the browser (`h`) count with agent sessions: project lists leave them out unless `--all` or `A`.
- A project can own several folders, and a folder can belong to several projects. `ses project add HANDLE [--directory D]` adds the folder (default: the current one) to an existing project or creates the project; `ses project folders HANDLE` lists them, `ses project remove-folder HANDLE DIR` removes one, and `ses project dissolve HANDLE --yes` moves a project's sessions to Unfiled and removes it (without `--yes` it shows what would happen).
- New sessions join the one project that owns their Git repository root or folder (or, outside Git, the nearest registered folder above it). When several projects own it, when a non-Git folder has no project, or in the home folder without one, the session goes to the built-in **Unfiled** project (`unf`, such as `unf-ses-3`); `ses project move` files it. A Git repository that no project owns still gets its own project.
- `ses project list`, `ses list PROJECT` and the browser's Projects view hide agent sessions (subagents, SDK and non-interactive runs) by default: counts show human-facing sessions with agents beside them, as `12 (+340 agent)`, and projects with only agent sessions are hidden. `--all`, or `A` in the Projects view, shows everything. Agent sessions keep their handles and still resolve in `ses open` and messaging.
- The Projects view lists a project's folders in its details, shows an Unfiled row last, and `a` adds a folder to the selected project or a new one. `ses new TOOL --project HANDLE` starts in the project's folder that holds the current one, else its first folder.
- The handle registry gains a `handle_project_folders` table, filled from existing projects when 3.28.0 first writes to it; `handle_projects.directory` keeps each project's first folder so older releases keep working.

## 3.27.2 — 2026-12-07

- `ses project add HANDLE` uses the current folder when `--directory` is left out, and prints the folder it registered.

## 3.27.1 — 2026-12-07

- A session started in a folder that is not a Git repository joins the nearest registered project folder above it, instead of becoming a new project of its own. The home folder's project never adopts subfolders, and a Git repository still gets its own project.
- `ses whoami` and `ses list` reread a new session's title from its harness when the cached catalog predates it, so a Grok session no longer shows an empty title after Grok has named it.

## 3.27.0 — 2026-12-07

- The session browser has a Projects view: `P` switches between Sessions and Projects. Each project row shows its handle, session count, last-used date and newest session title, sorted by last use, with temporary and internal folders hidden as in `ses project list`. `/` searches project handles, folders and session titles.
- In the Projects view, `Enter`/`Space`/`Right` shows a project's sessions (handle, harness, open state, title) and `Enter` on one resumes it through the normal resume path; `n` starts a new session in the project (choose a harness and role, as `ses new TOOL -p HANDLE --role ROLE`, honouring the launch mode); `r` renames the project; `a` adds a project for a folder; `m` moves a session to another project.
- `ses project list` fits the terminal width: long titles and folders are clipped instead of wrapping, and folders under your home directory are shown as `~\...`.

## 3.26.0 — 2026-12-07

- `ses project list` is sorted by last use and shows each project's newest session title under its handle, with the folder on the next line; the home folder is labelled.
- `ses project rename OLD NEW` renames a project handle, and its sessions' default handles follow (`ses project set` still works).
- `ses project find TEXT` shows which project and handle a session has, matching its title, folder or handle.
- `ses project move SESSION... --to PROJECT [--role ROLE]` refiles sessions into a project and renames their handles to match.
- Project handles may be 1–12 letters or digits (was 1–5), so names like `sc2` or `starcraft` fit.
- A project can point at a WSL folder (`\\wsl.localhost\...`); `ses new -p` then starts in the current folder and files the session under the project.

## 3.25.0 — 2026-12-07

- `ses new TOOL --project HANDLE` (`-p`) starts a new session in that project's folder from any directory and files it under the project; `--role sup|mgr|wrk|ses` picks its handle (for example `lego-wrk-3`).
- `ses --help` opens with a short "Start here" list and the subcommands; `ses new --help` has project examples, and the README explains starting a session in a project.
- `ses project list` shows each project's session count and hides temporary and internal folders (`--all` shows them).

## 3.24.1 — 2026-12-06

- Grok's dangerous launch mode uses `--permission-mode bypassPermissions` (matching `grbp`) instead of `--always-approve`; restarts still treat `--always-approve` as dangerous.

## 3.24.0 — 2026-12-06

- Keep every unanswered observer-inferred Desk question while bounding the model working set. Archive closed questions in SQLite and add `ses desk decisions`, `ses desk history` and revision-checked `ses desk dismiss` for that background record.
- Add the durable Desk discussion store and bounded read-only clarification worker, with `sessions desk reply` for scoped context requests to the exact bound Desk conversation. Coordinator requests from 3.22.8 remain the only items listed in Decisions; inferred questions stay background and never page the Desk agent.
- Read Desk snapshots off the input thread so arrow keys, wheel scrolling and tab switches never wait for SQLite, file stats or process checks.
- Repair a rejected briefing once with explicit valid citation IDs and skip background enrichment after a failed synthesis. Read the exact bound Desk conversation for explicit answers to inferred questions.
- Give Desk rendering semantic roles (bold questions, accent headings, focused actions, subdued metadata) that honor NO_COLOR.
- Resolve a saved Desk to its running linked supervisor copy after a harness switch.
- Report a growing Grok transcript as changed so the Desk refreshes.
- Raise the pending-question capacity and add `sessions reset`/`ses reset` and `sessions identity` aliases.
- Optional shared rule files for managed Claude, Codex, Grok and OpenCode launches. None are on by default; add them in the browser or config, and they are reloaded on restart.

## 3.23.0 — 2026-12-06

- `sessions new grok` (and the `grbp` shortcut) start managed Grok sessions with `sesres` support; Grok previously reported that managed new sessions were unsupported.
- Add shared session threads: `sessions thread create NAME --members A B C`, `thread post`, `thread read`, `thread list`, and `thread members add/leave`. Threads are append-only; each post notifies every other member once, offline members read history explicitly, and `--post-id` makes reposting idempotent.
- Add `cloudwork`: start, watch, steer and pull Claude Code cloud and Codex cloud worker sessions from a supervisor on this PC.
- Claude workers start from routines API runs; Codex workers use the bundled `codex-cloud-client` (`tools/codex-cloud`).
- Workers start from the latest `origin`, not a cached snapshot, and are told the GitHub remote in their brief.
- Detect workers waiting on a web permission prompt.
- `cloudwork env-create` creates private, secret-free Codex cloud environments by API.

## 3.22.10 — 2026-12-06

- `ses --reset` is an alias for `ses --restart`.
- Resumed and newly converted Claude sessions show their name in Claude's prompt box and tab title.
- `ses whoami` recognizes Claude sessions again (matches Claude's native start-time rounding).
- `ses desk SUPERVISOR` resumes the most recently updated Desk conversation without a harness flag; a new Desk defaults to the supervisor's harness.
- `ses -o` is short for `--resume`, and `ses recent SEARCH` lists recent launches with their open commands.
- Opening a recently closed legacy Codex session waits up to 70 seconds for the shared server to release it, so it can be upgraded and rewound.

## 3.22.9 — 2026-12-06

- Deliver peer messages to running stock Grok 1.0.92 sessions by typing one line into their console; only images matching the pinned 1.0.92 hash are accepted (`grok.exe`, `grok-1.0.92.exe` or `grok-stable-1.0.92.exe`), and there is no automatic retry.
- Send emoji and other characters outside the Basic Multilingual Plane to Grok intact.

## 3.22.8 — 2026-12-03

- Add coordinator-authored Desk decisions, clarification, and durable response handoffs.
- Add an opt-in bounded Cuebook coordinator-wake pilot with safe delivery recovery.
- Preserve locally installed Grok integration when upgrading the sessions package.

## 3.22.7 — 2026-12-01

- Reuse existing discovery and checkpoint caches in Windows app-container shells to speed up session listings.
- Add opt-in startup tracing for diagnosing session discovery delays.

## 3.22.6 — 2026-12-01

- Detect open Codex sessions using verified terminal bindings and native resumes on the same app server.

## 3.22.5 — 2026-12-01

- Avoid repeated Grok scans and unnecessary counterpart lookups during session discovery, speeding up `sessions --list`.

## 3.22.4 — 2026-12-01

- Show reachable local sessions and every configured SSH machine in `sessions messaging status` by default. Check remote hosts in parallel, report unreachable hosts, and use `--local` or `--host` to narrow the view.

## 3.22.3 — 2026-12-01

- Discover live sessions on configured SSH hosts and send messages and correlated replies across machines without waking offline sessions.
- Support native Claude messaging on Linux with a verified local Unix-socket peer and user kernel keyring.
- Preserve uncertain delivery outcomes, support explicit SSH and Codex executables, and guide sessions to configured hosts.

## 3.22.1.post1 — 2026-11-25

- Open an existing Desk by its short name after switching its supervisor to
  another harness. Refresh the catalog when the linked session is missing and
  prefer the uniquely verified running copy.

## 3.22.1 — 2026-11-23

- Deliver a Grok peer message by writing the owner pipe directly. Do not run
  `grok session prompt`, which Grok 1.0.92 parses as a user prompt.
- If that pipe is not open, say this Grok is not listening instead of storing
  the CLI usage error. Time out a stuck pipe instead of waiting forever.
- Skip the session-catalog scan on send, so a known but unregistered Grok
  fails immediately instead of sitting silent for minutes.
- Give a Grok registration a generation from its session, pid, and start time,
  and record the pipe address only when something is listening.

## 3.22.0 — 2026-11-23

- Add Grok as a sessions harness: discover, resume, bridge, rename, hide,
  delete, desk projection, supervisor hooks, and messaging.
- `sessions --restart --grok` and `sesres --grok` carry the current session
  into Grok from any harness. The same `--grok` flag works on `--launch-tool`.
- Deliver a message to an open Grok through its owner pipe, and show the
  sender handle on the one-line peer row.

## 3.21.0 — 2026-11-22

- Combine Needs you and Next action into Decisions, with project background,
  explicit choices, tradeoffs, supported recommendations and missing information.
- Retrieve bounded original conversation context for existing human requests;
  correct lossy question wording from cited evidence without changing its status.
- Expand source excerpts inline, retain the selected decision across updates,
  and show the same canonical question in Overview and Review.
- Cache decision enrichment, preserve details across older writers and failed
  updates, and provide an explicit retry for unavailable background.
- Gracefully replace an older owned Desk observer when opening the updated app.

## 3.20.10 — 2026-11-21

- Start either the Desk conversation or live briefing first; both initialize the
  same Desk and ensure a single background observer is running.
- Keep briefing updates running when the view closes, with explicit per-Desk
  status and stop commands; unchanged sources still make no model call.
- Serialize terminal-history changes and retain exact-terminal recovery records
  so concurrent launchers cannot erase normal-exit reopen history.
- Keep reopen pinned to the recorded native home and session; explain missing
  history and offer a choice instead of silently opening another terminal's session.

## 3.20.9 — 2026-11-20

- Find newly named messaging receivers through one fresh native discovery when
  no receiver reference matches; retain exact native-home and ambiguity guards.
- Explain when a known conversation lacks a registered messaging receiver and
  direct registration to that session instead of treating it as missing.
- Keep Claude peer-message expansion inline and bring the message's beginning
  into view; preserve full-body scrolling and one-row contraction (plugin 0.1.4).

## 3.20.8 — 2026-11-20

- Select a separately verified compact-message Codex renderer for interactive
  launches, while retaining stock executables for shared daemon and RPC work.
- Validate the renderer before restarting a session; stage installations before
  activation and provide an explicit return to stock Codex.
- Retry late Claude receiver registration quietly on prompt/tool hooks and add
  `ses messaging register` for the process-verified current session.
- Show unique cached session titles for UUID-only receivers without changing
  their address, home or generation; avoid repeated vault writes for live owners.
- Clarify Claude message expansion: fullscreen click controls and Ctrl+O in either
  renderer, with the locally installed compact-message plugin 0.1.3.

## 3.20.7 — 2026-11-20

- Register the current process-verified session when whoami misses the catalog;
  preserve cached sessions and refuse ambiguous Claude transcript copies.
- Collapse peer messages in Claude Code with the optional local UI plugin while
  preserving complete agent input; use session handles in the one-line previews.
- Notify bound Desk conversations only when a new human request is added, with
  durable deduplication and offline delivery; ordinary refreshes stay silent.

## 3.20.6 — 2026-11-20

- Add a persistent Overview with project background, current position, direction
  and goal, grounded in bounded opening context and current conversation evidence.
- Replace the timestamp row with a top-right freshness label and summary age;
  unchanged sessions remain up to date without another model call.
- Simplify narrow briefing layouts and request wording; show scroll position and
  only applicable shortcuts. Add h/? help with watched sources and status meanings.
- Switch views with Left/Right or Tab/Shift+Tab. n/p opens questions from Overview
  or Review and cycles them in Needs you / Next action.

## 3.20.5 — 2026-11-20

- Enforce structured observer responses and current evidence IDs; accept a
  complete legacy JSON fence while keeping all briefing/evidence validation.
- Focus Review on progress and human actions; keep source citation metadata out
  of terminal prose and preserve saved briefings on malformed model replies.
- Display desk timestamps in US Eastern Time with daylight-saving support.

## 3.20.4 — 2026-11-20

- Fix current-session handle lookup in Claude sessions launched through a
  command shim: verify the actual native ancestor before the remembered launcher.

## 3.20.3 — 2026-11-19

- Accept session handles, IDs, and slugs when viewing an existing Project Desk,
  alongside saved desk names. Reuse the same logical-session matching as launch.
- Make briefing views live by default; use `--no-watch` to read saved briefings
  without model calls. Existing `--watch` remains supported.

## 3.20.2 — 2026-11-19

- Add `ses whoami` and equivalent `ses handle` to identify the current agent
  session from inside its shell, with `--short` and `--json` output.

## 3.20.1 — 2026-11-19

- Add provider-owned native deletion plans with `ses delete`, exact typed
  confirmation, read-only `--dry-run`, and explicit `--all-copies` scope.
- Revalidate native ownership, liveness, files, and scoped database rows before
  committing; preserve other histories and report rollback/purge failures.
- Use Codex's native hard-delete and writer/reference locks for modern homes,
  including paginated history and its associated native data.

## 3.20.0 — 2026-11-19

- Supervisors inherit their target project's handle instead of a ledger folder code.
- Shorten generated generic handles to `ses`; preserve worker roles and reserved names.
- Refresh externally edited handles in open menus without rescanning sessions.
- Hide redundant slugs in the menu footer; keep Details and existing CLI references.
- Add `m` Messages with full text, user/assistant jumps, scrolling, and read-only
  compressed-history previews.
- Give Help short action names, wrapped descriptions, scrolling, and visible controls.
- Put confirmation keys before long names, and indent expanded child/copy titles.

## 3.19.0 — 2026-11-19

- Add `ses` as a short executable name for `sessions`.
- Add stable project/session handles, editable project and role assignments, and
  `ses list PROJECT`. Missing numeric suffixes mean 1; existing IDs/slugs keep working.
- Show handles alongside titles in the menu and list output, including at 40 columns.
- Resolve handles across explicitly bridged copies while keeping forks separate;
  reserve retired handles and prevent slug collisions transactionally.
- Add `ses open HANDLE` and `ses desk HANDLE [--claude|--codex]`. Desk shorthand
  defaults to the target's harness and preserves existing conversations across bridges.
- Include known handles in messaging status and refuse delivery to an unavailable
  canonical copy rather than silently selecting an older reachable copy.

## 3.18.0 — 2026-11-19

### Added

- Project Desk: a persistent human-facing native Claude/Codex conversation beside
  an operational supervisor, with a live terminal Review / Needs you / Next action
  briefing. Create explicit sources with `sessions desk create`, open the project
  conversation with `desk open`, and observe with `desk view --watch`.
- Bounded incremental Claude Haiku observation through the existing CLI login,
  transactional synthesis and decision records, evidence/coverage timestamps,
  stale-result protection, atomic Markdown projections, and owned cancellation.
  The observer has no tools and sends no team messages. Initial history is partial.
- Project-conversation skill and usage guide. Each harness retains its own native
  human conversation while sharing the same briefing.

## 3.17.0 — 2026-11-14

### Changed

- Default table/list view includes compressed and uncompressed sessions. The `z`
  key cycles both, uncompressed, compressed; explicit filters still work.
- Workspace saves are noninteractive by default. `--yes` never invokes a picker;
  unresolved sessions fail before saving. `--interactive` enables manual setup.

### Added

- `workspace save NAME --layout-only` stores pane geometry without resolving any
  sessions. `--check` inspects the current capture without saving or prompting.
- `workspace restore NAME --empty` opens ordinary shells without agents/pickers.
  New windows with eight or more panes open maximized to fit their splits.

### Fixed

- Live capture retains the verified client console when invoked from a redirected
  agent tool, rather than replacing it with a tool process without that console.

## 3.16.0 — 2026-11-13

### Added

- `sessions workspace terminal EXE` selects Windows Terminal 1.26+ without changing
  the system default. Portable state is detected; packaged state can be explicit.
- `sessions workspace open NAME` creates a native named window with durable pane
  launchers, then reopens its saved layout or focuses it without adding tabs.
- Saved launchers are checked against their workspace/store/state/Python identity.
  Window names are scoped to the workspace database; `--recover` retries an
  unsaved first launch in a separate window. Existing native launch leases guard
  against opening a conversation twice.

## 3.15.0 — 2026-11-13

### Added

- `sessions new codex` and `sessions new claude` launch ordinary native sessions
  with exact conversation tracking and `sesres` support. Native options follow `--`.
- New Codex conversations receive a native ID before CLI launch, so shared-server
  sessions do not depend on missing frontend log identity fields. Resume selection
  can also be resolved before launch. Claude uses its native process registry.
- A profile updater routes `cdba` and `cdsp` through the shared launch path while
  keeping their existing permission flags and forwarding native arguments.

### Fixed

- Managed restart retains native options without replaying the original prompt,
  images, fork/worktree creation, or session-picker selection. Process generations
  are verified before stopping; shared native servers are spared.
- Refreshing launcher metadata no longer loses a pending restart request.

## 3.14.1 — 2026-11-12

### Fixed

- Live pane capture keeps identity markers observable while agents update their
  titles and accumulates exact matches across stable UIA pane identities. The
  former one-shot read could lose known running sessions during capture.
- Unknown panes are labelled unidentified; only an explicit empty choice is
  labelled empty. Large session histories start with search rather than printing
  unrelated old sessions. Search results prioritize running and recent sessions.
- The spatial preview uses short pane numbers and merges thin splitter gaps so
  narrow terminals do not show clipped titles and misleading extra rows.

## 3.14.0 — 2026-11-12

### Added

- `workspace save NAME` now captures the live tab where it runs, automatically
  assigning sessions tracked by ai-sessions. Temporary console identity markers
  identify panes without reading terminal conversations or typing into agents.
- A spatial preview and searchable session picker handle unidentified panes;
  setup saves layout and bindings atomically after confirmation. `--yes` skips
  final confirmation for an already identified layout.
- Restoring a layout-only clone opens a session picker in each unassigned pane.
  Existing captured panes can track later launches through a durable pane map.
- Explicit window/tab indices and `--state-file` retain saved-state import mode.

## 3.13.0 — 2026-11-12

### Added

- Saved Windows Terminal workspaces: import a tab's split layout, explicitly bind
  sessions by slug or ID, and restore it into a new tab after a PC restart.
- Layout-only cloning creates a separate workspace with empty session assignments
  for another project. Managed panes remember their last successful session launch.
- Durable SQLite pane assignments and live-launch leases prevent duplicate managed
  restores. Existing running sessions are skipped; harness home changes are refused.

## 3.12.2 — 2026-11-11

### Fixed

- Conversation rows now continue their most recently updated current copy instead
  of rejecting divergent heads. Other branch histories remain intact.
- Expanded native-copy selection is carried through the browser-to-launcher
  handoff, so Enter opens the selected copy rather than resolving its conversation
  again. This also works when background refresh has not finished.

## 3.12.1 — 2026-11-08

### Fixed

- Newly generated slugs preserve the session title's capitalization and full
  length, coercing invalid characters to hyphens. Conflicts use `-v2`, `-v3`,
  and later versions; later allocations never rename earlier assignments.
- Case-insensitive uniqueness also covers title-derived slugs. Existing assigned
  slugs remain stable, including custom slugs and older numeric-suffix defaults.

## 3.12.0 — 2026-11-08

### Added

- Unique, persistent session slugs independent of display names, accepted wherever
  session IDs are accepted: resume, rename, hide/unhide, compress/decompress,
  supervise, target logs and messaging receiver/sender references.
- `--set-slug ID_OR_SLUG NEW_SLUG` changes a slug without renaming the session.
  Generated slugs survive renaming, catalog rebuilds and older state writers.
- Slugs appear in list/JSON output, browser details and messaging status. Each
  native copy/fork/home has its own slug, with transactional collision handling.
- Retired slugs remain reserved; ambiguous or unavailable references fail without
  falling back to another session's display name. Existing native IDs and unique
  display-name references remain accepted.

## 3.11.2 — 2026-11-08

### Fixed

- Session titles now precede optional metadata and retain at least half of the
  interactive table width. Narrow terminals keep tool, open state, title and
  updated age; other columns return as space allows.
- Compact counts and shortcuts keep launch mode, tools, quit and help visible.
  The browser supports 60-column terminals, and its detail separator no longer
  overwrites session rows at the minimum 12-row height.
- Managed Codex supervisors now prepare their ledger folder through the owning
  thread's settings instead of combining incompatible `--remote` and `--add-dir`
  flags. The project directory and existing roots remain available on reopen.

## 3.11.1 — 2026-11-07

### Fixed

- Same-harness restart (`sesres`) and `--reopen` now resume the exact native branch
  this tab ran, including forked/transpiled conversations with divergent heads.
  They no longer follow conversation-head selection or saved cross-harness preferences.
  Normal resumes and explicit cross-harness requests retain the divergence safeguards.
- Terminal memory matches both the harness and native session ID, avoiding a wrong
  selection when two harnesses share an ID.
- Restart commands run by a shared Codex daemon now find their own verified
  terminal client by native thread ID, while sparing the daemon and unrelated tabs.

## 3.11.0 — 2026-11-07

### Added

- Native same-machine session messaging: `sessions send`, `sessions reply`, and
  `sessions messaging status/install/uninstall`. Codex receives messages through
  its owning daemon, steering active turns and starting idle ones. Claude uses its
  authenticated native inbox, with credentials kept in Windows DevSecrets.
- Managed native Codex launches, qualified receiver addresses, correlated replies,
  bounded delivery records, and explicit unavailable/uncertain outcomes. Sending
  never silently resumes a saved copy of an already-running session.
- `sesres`, an executable shorthand for `sessions --restart`, usable as `! sesres`.

See `docs/SESSION_MESSAGING.md` for setup, timing, permissions, and supported receivers.

## 3.10.0 — 2026-11-04

### Changed

- `state.json` no longer carries the bookmarks' record fingerprints. A bookmark on a long
  transcript lists one fingerprint per record, and these made up 17 of the file's 18 MB,
  rewritten whole on every rename, hide or copy. They now live in `checkpoint-records`
  beside it, one file per list named by its own hash, and are read only when a transcript
  has been rewritten and a bookmark has to be found again. On this machine the state file
  went from 18.3 MB to 0.17 MB; loading it takes 2 ms instead of 29, saving 8 ms instead
  of 48. The first `sessions` start after upgrading moves them, unless another process
  wrote the file since it was read, in which case a later start does. Lists that no
  bookmark names and nothing has used for a week are deleted at startup.
- An older `sessions` still running reads the new bookmarks safely: it can still tell
  whether a copy changed, but cannot find a bookmark again in a transcript that was
  rewritten since, and reports that copy as one it cannot verify until it is restarted.
- Copying a conversation into another harness writes the state file once instead of twice.

## 3.9.1 — 2026-11-04

### Changed

- `sessions -q "..."` brings the rows it found up to date first. As soon as the table is
  drawn, the matching sessions and their copies in other harnesses are reread from their
  own files: titles, times, activity counts, whether they are open, and which copy of a
  conversation is current. That takes about a second; the rest of the list is reread in the
  background as before. Names given in `sessions` are kept. A search matching more than
  300 sessions is left to the full refresh. The status line says "updating matches" while
  it runs.
- Claude Code and Codex can reread a single session. The reread lists it exactly as a full
  scan would, and was checked against one for every session on a machine with 6,300.

## 3.9.0 — 2026-11-04

### Changed

- Enter opens a session straight away instead of waiting several seconds for the session
  refresh. Before launching it checks only what that row depends on: which copy of its
  conversation is current, read from the copies' own transcripts, whether any of them is
  open, and for a supervisor, the session it watches. A copy made since the saved list was
  written still waits for the refresh. The refresh finishes behind the launch and saves
  the list for next time; sessions that lost their terminal are tidied up on the next start.
- `--restart` and `--reopen` find the session this tab last ran in the saved list instead
  of scanning every session first, then make the same check before reopening it. A session
  started since the list was saved is still found by a scan.
- The supervisor hook, which runs on every prompt of a hooked Claude Code or Codex
  session, no longer loads the harness adapters or psutil: about half a second less per
  prompt. The harnesses are now installed the first time anything asks for one.

## 3.8.6 — 2026-11-04

### Fixed

- Keys answer at once in every view. Moving the cursor in the All or Agent view took about
  half a second and each typed search character over a second, because the whole table was
  rebuilt from every session several times per key. Rows are now rebuilt only when something
  that shapes them changes, each session's search text is kept until the session changes,
  and a search that grows filters the previous matches instead of every session.
- The background refresh finishes about a third sooner. The table no longer redraws ten
  times a second while it waits, which slowed the refresh several times over in larger
  views; files are checked from the folder listing instead of one at a time; only the
  command lines of programs that can run a harness are read when looking for open
  sessions; the result is handed to the table before the saved list is written; and the
  saved list, state and caches are read and written with orjson when it is installed.
- A Codex rollout that is missing from Codex's own database is no longer reopened on every
  refresh, and the threads query reads only the columns `sessions` uses.
- The table appears a little sooner: psutil is loaded only when it is needed.
- A cache or state save that cannot finish no longer leaves its temporary file behind, and
  leftovers from processes that have exited are cleared, along with caches from older
  versions. Cached details of files that no longer exist are dropped.
- The warning "could not verify the start time of a live Codex process" no longer appears
  for a shell whose command line merely mentions Codex.
- The background refresh and the table can no longer change the saved state at the same
  moment.

### Added

- `AI_SESSIONS_CACHE_DIR` moves the cache folder, like `AI_SESSIONS_STATE_FILE` does for
  the state.

## 3.8.5 — 2026-11-04

### Fixed

- The session table appears about three times sooner: around 1 second instead of 3 on a
  machine with 6,000 sessions, with or without `-q`. The first draw no longer rereads every
  copied conversation's transcripts to work out which copy is current; it uses the answer
  from the last refresh, which checks again behind it. The saved list stores each title
  once, and is written to a new file, so an older `sessions` still running is unaffected.
- `sessions` is ready to open a session in about half the time. Enter waits for the session
  refresh; that refresh no longer rereads transcripts that have not changed, walks each
  harness's folders once, checks files in parallel, and keeps titles and previews to 1,000
  characters instead of whole pasted prompts, which had grown the saved list to 52 MB.

## 3.8.3 — 2026-11-03

### Added

- `! sessions --restart --claude`, `--codex` or `--opencode` restarts a session in another
  harness: the conversation is copied across and reopens there in the same tab. Without a
  harness flag, `--restart` still reopens it where it was. `--launch-tool NAME` works too,
  and `--reopen` now honours it.

### Fixed

- Choosing another harness for a supervisor (`x`, then Enter) opens it there again. Since
  3.8.2 it reopened in the harness it was made in. The supervisor is copied across and
  keeps its folder, hooks and name; its old copy stays out of the main list.
- A conversation copied into Claude Code opens on your default model. Copies were credited
  to Opus 5, and Claude Code resumes a session on the model of its last reply, so every
  copy opened on Opus 5 until you changed it.
- A timed-out OpenCode import no longer leaves its temporary copy of the conversation behind
  on a busy Windows machine.

## 3.8.2 — 2026-11-03

### Added

- `! sessions --restart`, typed inside a Claude Code or Codex session that `sessions` opened,
  closes the session and reopens it in the same tab, so it picks up new settings, names or a
  new login in one step. A launch mode given on the original command line is kept, and a
  Codex app-server other windows depend on is left running.
- A HISTORY column shows the harnesses each conversation has passed through, such as
  `C→A→C` (C for Codex, A for Anthropic's Claude Code, O for OpenCode). Press `i` for the
  same history with each harness's full name and the date the conversation moved to it.

### Fixed

- The list shows each session's name as its harness shows it, so a rename made inside Claude
  Code or Codex is never overridden. A supervisor's name is published to its harness once and
  then left alone, and a name given in `sessions` gives way once the harness is renamed.
  Only a name the harness could not record is kept in `sessions` alone.
- Enter on a supervisor row, and `--resume` of a supervisor, open it as a supervisor, with its
  folder and its name; they had opened it as an ordinary session.

### Changed

- Copies made in another harness keep the original name, without `(from Codex)` or
  `(from Claude)` added. Opening a session drops any such suffixes it already has; the
  harnesses they named are kept in its history first.

## 3.8.1 — 2026-11-02

### Added

- `sessions --reopen` resumes the session a Windows Terminal tab last ran, after you quit it,
  so the harness picks up new settings, names or a new login without searching for the
  session. It follows the conversation to its current copy and reopens a supervisor as a
  supervisor; in a fresh tab it lists the sessions closed most recently. After a session
  closes, `sessions` prints this reminder.

### Fixed

- `sessions --reattach` reopens a supervisor through its own launch, so it keeps access to its
  brief files and ledger.

## 3.8.0 — 2026-11-02

### Added

- Supervisor sessions. Press `S` on a session to open a second agent session that watches it
  and answers questions about what it is doing, or `sessions --supervise ID` from the command
  line. The first `S` asks which harness to use; later presses resume the same supervisor.
  On a supervisor, `S` jumps to its target and never offers to stop an open one. A session
  with a supervisor shows `◉`, and its supervisor is listed directly under it as
  `◎ Supervisor: <title>` with the `Super` origin. The details pane names each row
  `MAIN SESSION` or `SUPERVISOR`, `i` shows "supervised by" and
  "supervises", and `R` in `i` resets a supervisor so the next `S` starts a fresh one.
- `sessions --target-log ID` prints what a supervisor sees of its target, and
  `sessions --install-hooks` / `--uninstall-hooks` add and remove the Claude Code and Codex
  hooks that feed it. Codex asks to re-trust its hooks after an install.
- Compressed sessions are listed. Codex rollouts stored as `.jsonl.zst` no longer disappear, nor do
  rollouts missing from Codex's database. `z` or `--compression` chooses uncompressed (the
  default), compressed or both, and the header counts matches the filter is excluding.
  The first refresh indexes existing compressed sessions once, in the background.
- Sessions idle for 30 days are compressed automatically, hidden ones included. `Z`, `--compress`,
  `--decompress` and `--compress-idle` do it by hand, `[retention] compress_after_days` sets the
  days, and opening a compressed session decompresses it after asking. Only uncompressed sessions
  can be bridged or get a new supervisor.

### Fixed

- A supervisor's name now reaches its harness, so its terminal tab reads `Supervisor: <title>`
  instead of a title the harness generated from the first question. A new Claude Code
  supervisor starts with `--name`; a new Codex supervisor is stored already named and resumed,
  because Codex cannot name a session it starts. Existing supervisors are named the next time
  they are opened.
- Renaming a Codex session now reaches Codex. Codex reads a paginated thread's name only from
  its database, so renames appended to `session_index.jsonl` were ignored for every session on
  the current format; renames now go through Codex's own `thread/name/set`, and the list shows
  the name Codex shows.
- A rename applies to every copy of a conversation, so whichever harness opens it next shows
  the same name. Claude Code renames now also set the name shown in its prompt box and tab.
- Bridging no longer stacks a `(from …)` suffix on every round trip. A copy names only the
  harness it came from, and a copy that older versions named
  `elevate-futures (from Codex) (from Claude) (from Codex)` is tidied when it is next opened.

## 3.7.5 — 2026-10-30

### Fixed

- Start in about 0.7 s instead of 6 s or more. Checking a linked conversation's bookmarks
  reread every copy from its first record on each launch, a cost that grew with every
  message. Where each bookmark was found is now remembered across launches and trusted
  while the file has only been appended to; a check that failed is not repeated until
  the file changes.
- Bookmarks taken before semantic fingerprints no longer break when Codex 0.165 merges a
  resume's AGENTS.md instructions and environment context into one message and rewrites
  the compactions that embed it. Every message and tool record must still match exactly
  and in order.
- Preserve conversation-record fingerprints alongside new linked-session bookmarks so
  formatting and instruction-metadata rewrites do not strand valid histories. Actual
  conversation edits or missing records still block automatic routing.
- Separate standard Codex instruction envelopes and compaction bookkeeping from conversation
  fingerprints, retaining checks on real messages, tool traffic and summary content.
- Count legacy Codex response-only prompts and paginated user events, deduplicating
  paired representations. Refresh the discovery cache once for corrected metrics.

### Added

- Persistent in-app recovery for an exact native copy in a blocked group. Enter asks
  before making it the continuing history, backs up utility state, and preserves other
  copies separately; `x` remains available to choose the destination harness.

### Changed

- Find a Codex rollout from the creation date in its id instead of walking every session
  folder for each lookup, trimming the background refresh by about 1.5 s.
- Show Updated ages in days, hours, and minutes.
- Explain validation blocks on native rows instead of claiming the session is missing
  or telling the user to expand a row that cannot expand.

## 3.7.4 — 2026-10-24

### Fixed

- Launch-harness choices, renames, and visibility changes made during a background refresh
  now survive its completion. Selecting Claude no longer silently falls back to Codex when
  Enter applies rows loaded before the selection changed.

### Changed

- Session lists show `standalone` or `linked` in a separate CONNECTION column. STATUS shows
  `latest`, `superseded`, `diverged`, or validation problems independently; standalone sessions
  have no copy status and no warning color.

## 3.7.3 — 2026-10-13

### Fixed

- A session refresh on Windows took about 50 seconds because the Claude discovery cache never
  matched: it recorded each transcript's ctime from the open file, which on Windows is the last
  metadata change, but compared it with the path's ctime, which is creation time. Every
  transcript was reread in full on every refresh; a warm refresh now takes about 5 seconds, and
  pressing Enter no longer waits on the slow refresh.
- Startup re-parsed every record after each conversation's checkpoint to decide whether it had
  changed (about 60,000 records here). Validated progress is now remembered on disk, so only
  records appended since the last look are parsed; malformed records and in-place rewrites are
  still reported as unstable. Loading the session list at startup dropped from about 2.5 to 0.3
  seconds.
- Collapsing whitespace in titles and prompts no longer uses a regular expression.

## 3.7.2 — 2026-10-07

### Added

- `sessions --reattach` (Windows) resumes the session the current Windows Terminal tab lost,
  stopping a copy still running detached in that tab first; in a fresh tab it lists every session
  that lost its terminal.

### Fixed

- Opening an open session on Windows no longer stops at "Already open in Windows Terminal …;
  exact tab focusing is not supported." It offers to stop the running copy and resume it in the
  current terminal, and does so without asking when that copy has lost its terminal and is idle.
- Codex's shared app-server daemon is no longer mistaken for a terminal holding the last thread
  it served, which marked unrelated Codex sessions as open.
- Killing `sessions` no longer leaves Claude Code running in the tab, sharing keystrokes with the
  shell: the harness runs in a kill-on-close job tied to the launcher. Codex is excluded because a
  Codex window can start the shared daemon other windows depend on.
- Harnesses already left detached that way are stopped when `sessions` starts, once they are
  between turns, and starting a session in a tab stops one detached there.

## 3.7.1 — 2026-09-28

### Fixed

- Upgrading a Codex session no longer breaks the conversation that tracks it. Migration rewrites
  the rollout in place, which left every tracked byte position pointing into different content,
  so the conversation read as unstable and refused to launch in any harness ("No native session
  is available for this row"). Each tracked position is now anchored to its record before the
  upgrade and relocated after the same record afterwards, keeping its classification. A session
  whose tracking is not settled, or cannot be anchored, is left on the legacy format instead.
- A subagent row resumed through its parent no longer passes the subagent's own file to the
  parent's storage upgrade.

## 3.7.0 — 2026-09-24

### Added

- Harnesses can declare an `upgrade_storage` capability, letting a provider modernize its own
  stored session before a native resume.
- Codex sessions recorded before paginated thread history are migrated on resume, so rewinding
  and prompt editing work instead of failing with `thread/revert only supports paginated
  threads`. A session open in another Codex process is reported and left untouched.

## 3.6.0 — 2026-09-24

### Added

- Every resume records the harness, the selected session, the id actually requested, and the
  command that ran. `sessions --launch-log` prints that history, so a harness that opens a
  different conversation than the row that was picked can be told apart from a wrong id.

## 3.5.1 — 2026-08-28

### Fixed

- Interactive browser columns now have exact widths and guaranteed gutters. Large activity
  counts and full-width labels are ellipsized within their own cells instead of shifting every
  column that follows them.

## 3.5.0 — 2026-08-27

### Added

- A conversation-centered browser collapses cross-harness materializations into one logical row
  and groups same-title project threads into an expandable container without inferring lineage.
- Press `i` for complete session, lineage, related-thread, storage, and native-ID details. Press
  `f` to focus the selected project and again to return to all projects.
- Activity is reported consistently as `xt yc zp`: semantic conversation turns, native
  compactions, and direct user prompts. Claude, Codex, and OpenCode collect these metrics with
  incremental, rewrite-safe caches.

### Changed

- Normal rows use human date/time collision labels and no longer expose native ID/hash fragments.
- Conversation labels now say `lineage head`, `superseded copy`, `diverged branch`, `independent
  thread`, or `untracked` instead of the ambiguous `current` shorthand.
- Plain `--list` output uses the compact activity triple while JSON retains full native identity
  and compatibility fields.

### Fixed

- Equivalent non-diverged cross-harness heads remain launchable, while divergent heads remain
  blocked by authoritative lineage resolution.
- Filtering, refresh, and child disappearance cannot transfer selection or launch intent to a
  sibling session, and hidden/filtered older copies cannot replace an authoritative head.
- Same-inode transcript rewrites invalidate aggregate activity caches; partial records remain
  safely replayable, and pre-3.5 session catalogs migrate their missing activity fields.

## 3.4.3 — 2026-08-27

### Changed

- Duplicate titles are disambiguated only when needed with stable, minimally unique session-ID
  suffixes in the interactive browser and plain list output.

### Fixed

- Tracked conversations now accept launch targets only from their recorded conversation members;
  transcript-derived IDs cannot redirect preparation or the final resume command to an unrelated
  existing session.
- Arbitrary transcript ID mentions no longer cross-link two human or subagent sessions. Legacy
  discovery remains available when at least one side is a writer-created bridge artifact.
- Ambiguous name errors now point to the browser detail and JSON output for the exact session ID.

## 3.4.2 — 2026-08-27

### Fixed

- Claude Code and Codex bridges now use the configured 1M-context operating policy, reserving 5%
  for target scaffolding instead of applying the obsolete 200k/256k compatibility floors. The
  complete latest native compaction window passes through whenever it fits that policy.

## 3.4.1 — 2026-08-27

### Fixed

- Bridges now refuse before the target writer when selection would drop messages or truncate an
  anchor; explicit `allow_lossy = true` preserves the legacy behavior while reporting exact losses.
- Moved legacy sources preserve conservative `advanced` status by removing the current checkpoint
  that shadowed `cursor = 0`, preventing stale ancestor reuse or misclassification.

## 3.4.0 — 2026-08-26

### Added

- Recover a live tmux session whose terminal died. When tmux reports no client on the session,
  `sessions` opens one attached to the exact window and pane instead of reporting a dead end.
  The terminal is resolved from `[terminal] command`, then `$TERMINAL`, then a probe list;
  kitty is a fallback default rather than a dependency.

### Fixed

- Only trust a `tmux:<session>` window title as an exact match on the title field, and only
  while a client really is on that session. Substring matching against the whole `wmctrl` line
  let session `2` focus a window titled `tmux:21`, and the title is fixed at launch, so a client
  that had since switched sessions could silently focus the wrong one.
- Every focus failure now names its recovery, including the literal `tmux attach-session`
  command. A session that is attached but unreachable explains why no second terminal was
  opened, since two clients on one session leave both sized to the smaller window.

## 3.3.0 — 2026-08-25

### Added

- A discoverable `t` tool picker can show any non-empty combination of registered harnesses while
  keeping `Tab` as a fast single-tool preset cycle.
- The interactive browser paints a persisted session catalog immediately and refreshes provider
  discovery and liveness in the background.

### Changed

- Process discovery collects expensive start-time identity only for possible harness processes.
- Codex, Claude Code, and OpenCode discovery extract cross-harness evidence from semantic messages
  instead of regex-scanning every serialized log byte; OpenCode discovery is persisted by exact
  database snapshot identity.
- Native references discovered during a provider scan are reused during reconciliation instead of
  repeatedly searching provider storage.

## 3.2.1 — 2026-08-25

### Fixed

- Resolve duplicate Claude liveness claims by refresh time instead of filename order. A Claude
  process that moves to another session without rewriting its registry entry keeps advertising
  the old one for as long as it runs, so two live processes can claim one session id. The claim
  still being refreshed now wins, and the collision is reported with the losing PID, because a
  stale claim is why focusing a session could open an unrelated terminal.

## 3.2.0 — 2026-08-23

### Added

- OpenCode as a first-class third harness: authoritative SQLite discovery, semantic full/latest
  reading, staged revert and completed-compaction handling, official-import writing, dynamic model
  budgets, exact resume, title publication, liveness, search/list/detail UI, and configuration.
- Storage-neutral `NativeRef` identities, opaque adapter-owned checkpoints, tri-state exact
  availability, and dynamic target preparation for shared mutable native stores.
- Repeatable isolated real-OpenCode Linux and Windows release verifiers.

### Changed

- All six Claude/Codex/OpenCode bridge directions and three same-harness identities now share one
  adapter-neutral conversion and conversation-head routing path.
- Conversation state records opaque checkpoints while preserving legacy integer cursors under
  schema 6 for rollback compatibility.
- Unknown OpenCode semantic part kinds fail conservatively with a user-visible warning rather than
  being silently ignored.

### Fixed

- Child-session details distinguish harnesses that resume a parent from those, including OpenCode,
  that resume the exact child ID.
- Missing or unavailable shared-store rows cannot be mistaken for available sessions merely because
  the database file still exists.
- Concurrent OpenCode writes, unrelated database activity, title-only changes, failed compaction
  attempts, import ID reminting, and timeout-after-commit recovery are classified without losing or
  silently promoting conversation work.

