# Project Desk

Updated November 22, 2026.

Project Desk gives a busy project's human a quiet native Claude Code or Codex conversation, alongside a live terminal briefing. The operational supervisor continues coordinating workers and managers. The human-facing project agent discusses ideas, explains questions and conveys settled direction when asked; it does not receive a stream of team chat notifications.

## Quick start with session handles

Use the same supervisor handle in both panes:

```powershell
ses desk elev-sup
```

In the adjacent pane:

```powershell
ses desk view elev-sup
```

Either command can be first: each initializes the Desk and starts or attaches to
one background observer. An existing Desk resumes its most recently updated saved
conversation, regardless of the supervisor's harness. A new Desk uses the target's
harness. Use `--claude`, `--codex`, or `--grok` to choose a different conversation;
if recency cannot be determined, specify one explicitly. The briefing uses Haiku
independently. The first briefing prepares in parallel, so opening the
conversation does not wait for a model response. Closing either pane leaves the
observer running. Add `--no-watch` to read an existing saved briefing without
starting observation. Existing saved names such as `elevate` also work.
`show`, `refresh`, `watch`, `open`, `status`, and `stop` also accept the session
handle, native ID, or slug.

## Start

Choose the exact supervisor session ID or unique slug. Add other sessions only when their activity should contribute to the briefing. No project-name matching or automatic team membership is inferred.

```powershell
sessions desk create my-project --supervisor SUPERVISOR_SLUG --source MANAGER_SLUG
sessions desk open my-project --tool codex
```

In an adjacent terminal pane:

```powershell
sessions desk view my-project
```

`open` uses the current pane and preserves a native conversation per harness. Repeat the same command to resume it. Each open supplies the project-agent instructions again, including after an interrupted first startup. Claude and Codex have separate conversation histories; switching `--tool` starts/resumes the other history, while both read the same briefing. This first version does not automatically transpile the human conversation between harnesses. `sesres` uses the existing managed native-launch mechanism.

The project conversation runs in the desk folder so it can read the briefing. Its instructions identify the actual project directory and operational supervisor. Native permission settings remain in force. No bypass flags are added.

## Read the briefing

- `1`: Overview — background, current position, direction and goal (the opening view).
- `2`: Review — recent progress and outcomes.
- `3`: Decisions — each ask, its context, options and recommendation together.
- Left/Right and Tab/Shift+Tab switch views, wrapping at the ends.
- `n` / `p` opens the first/last pending decision from Overview or Review, or cycles
  pending decisions in Decisions. The shortcut appears only when useful.
- `d` shows or hides deeper background/source excerpts inline. The whole decision
  uses the same Up/Down/Page/Home/End scroll; there is no separate source reader.
- Up/Down and Page Up/Page Down scroll when content exceeds the pane. A line range
  appears at bottom right; no scroll hint is shown when everything fits.
- `h` or `?` opens help, including the exact watched sessions and status meanings.
  `h`, `?` or Esc returns. `q` closes the briefing.

Overview and Review include a short **Your decisions** section with the pending
count and at most two summaries from the same canonical decision records. `n` / `p`
opens Decisions. These teasers do not generate separate versions of the questions.

Only explicit coordinator-authored requests appear in Decisions. Observer-inferred
questions remain background, not actionable requests. Each card shows the ask,
context, rationale, options and recommendation where supplied, and work that can
continue. Press `d` to show evidence, `a` to answer, `c` to ask for clarification,
or `v` to switch between current requests and history. Clarification remains
unresolved until the coordinator replies; a changed request has a new revision.
Answers and clarifications are queued for the designated coordinator. A submitted
notification is not proof the coordinator has read or acted on it.
If the designated coordinator changes, its predecessor's open requests remain
available in history but cannot be answered until the current coordinator reviews
and revises them, even if the original coordinator returns. Stale queued alerts and
answer notifications are canceled; check `ses desk request delivery HANDLE` and ask
the coordinator to review the request before answering again.
The observer delivers the queue; if it is stopped, responses remain saved until it
is started again. `ses desk request delivery HANDLE` shows the current delivery state.
Delivery is checked independently of briefing refreshes, so a slow summarizer does
not hold up a saved response. Confirmed unavailable recipients remain queued;
uncertain submissions require review rather than an automatic retry.
The `explicit-decisions.md` projection includes the affected task, options and consequences,
recommendation, deadline, deferral impact, evidence and clarification history when
provided, so the Desk conversation can discuss the same information as the pane.

Existing coordinators are not automatically taught this workflow. Ask the coordinator
to run `ses desk request guide` and publish any decisions it needs from you. Until it
does, an empty Decisions view does not establish that no human input is needed.

The designated coordinator opens a request with `ses desk request open DESK ID
--file request.json`. The JSON describes one approval, choice, or guidance request,
with its affected task, question, context, rationale, evidence, recommendation if
supported, and work that can continue. Approval requests also state scope and limit;
choice requests include options and their consequences. The full field examples and
revision, clarification-reply and close commands are in [the request guide](DESK_REQUESTS_DRAFT.md).
Only the configured coordinator identity can create or revise a request. Identity is
local attribution, not cryptographic proof; a record or notification never overrides
the session's permissions or substitutes for the user's approval.

The top-right indicator separates summary age from source freshness:
`Up to date · 2h` means the summary last changed two hours ago and the current
session files still match it. `Supervisor has new content` means that source has
changed; `Updating briefing` appears while the local reviewer is working on it.
With multiple sources the label says `Watched sessions have new content` instead.
`Saved` means current sources have not been verified. Read/update failures remain
visible and preserve the saved briefing. Exact Eastern timestamps and history
limitations are available in help rather than a permanent metadata row.

Only the supervisor is watched by default. Managers and workers contribute only
when explicitly added with `--source`; team membership is not inferred.

The viewer polls saved state once a second and shows the detached observer's busy
state as `Updating briefing` (or `Preparing` before the first briefing). The
observer checks selected sources every 60 seconds by default. Model calls happen
only when conversation evidence needs a new synthesis; unchanged sources do not
cause unconditional model reruns. `--interval 120` (5–3600 seconds) selects the
interval when starting a worker; attaching preserves its existing interval.
Failed observations retain retry/backoff, up to 15 minutes. Closing the view does
not stop the observer, supervisor, or workers. The saved briefing stays available.

Manage only this Desk's observer with:

```powershell
ses desk status elev-sup
ses desk stop elev-sup
```

`status` reports running/stopped state, busy state, exact Desk root/name, PID and
process start identity when running. `stop` cooperatively cancels that observer
and its owned model process; it never stops the operational sessions. Reopening a
live view or conversation starts it again. No scheduled task, reboot autostart,
or global watcher is installed. Each worker belongs to this Desk until explicitly
stopped or its process exits. After reboot, open either pane to start it again.
Cross-process OS locks prevent duplicate workers even with simultaneous opens;
process exit releases ownership. Stale PID metadata alone cannot claim ownership.
The worker and model child start without a console window on Windows. Session
sender/parent identity is removed from the worker environment; configured provider
homes and login remain unchanged. Diagnostics are bounded lifecycle messages in
`DESK_ROOT/.observers/<desk-key>/observer.log`, alongside `status.json` and scoped
`stop.json`. They contain no prompts, transcripts, model output, or credentials.
The exact directory is included by `ses desk status`.

You can also discuss questions in the project conversation. The two panes do not share
selection or drafts, so identify the question when discussing it there. A new or
revised explicit request queues one compact notice for each bound Desk conversation.
Offline notices wait; obsolete queued notices are skipped and uncertain submissions
are not automatically retried. Ordinary review refreshes stay silent.

```powershell
sessions desk list
sessions desk show my-project --json
sessions desk refresh my-project
sessions desk watch my-project --interval 120
sessions desk open my-project --tool claude --dry-run
```

`view --no-watch` and `open --dry-run` never start a worker or call a model. A previously running worker continues independently. Legacy `--watch` remains accepted. `watch` now ensures the same background worker and returns. `refresh` explicitly performs one observation; avoid invoking it concurrently with background work because it may duplicate a model call.

## Briefing format and recovery

The summarizer uses native structured output constrained to the briefing schema
and currently supplied citation IDs. Semantic evidence validation still runs before
publication. An unreadable reply preserves the previous review, pending requests,
and source cursor; the live observer retries with backoff. A complete legacy JSON
code fence is accepted, but surrounding commentary and malformed JSON are refused.

Review leads with progress, outcomes, and the next human action. Source citation
details remain in saved records rather than terminal prose. Partial-history details
are available in help. Desk display and Markdown timestamps use US Eastern Time (EST/EDT).

After upgrading, close an old view with `q` and rerun `ses desk view HANDLE`, or
open a new Desk entry with `ses desk HANDLE`. The new launcher checks the verified
observer version, gracefully stops an older worker through its scoped stop
protocol, and starts the updated observer. The refreshed view loads the new UI.
Neither the operational agent nor the native Desk conversation needs a restart;
there is no required manual observer-stop step.

## Observation and costs

The default summarizer is Claude Haiku using the CLI's existing authentication.
Set `AI_SESSIONS_DESK_MODEL` to override it for the current process.

Set `AI_SESSIONS_DESK_BACKEND=opencode` with a process-scoped
`OPENROUTER_API_KEY` before starting a Desk worker to use OpenCode 2 for
review synthesis, decision details, answer hints, and clarification. Its default
model is `openrouter/qwen/qwen4-35b-a3b`. It sends the selected excerpts to
OpenRouter through OpenCode's stateless generation API. For file-backed
clarification, the model plans bounded reads, the Desk's read-only project
reader gathers the excerpts, and a second call answers from that evidence.
The Desk's existing citation and decision-status checks apply to both backends.

Start the Decision Inbox with the same environment to use OpenCode for **Ask**.
`AI_SESSIONS_ASK_BACKEND=codex` selects Codex for Ask independently of the Desk
observer. `AI_SESSIONS_ASK_MODEL` overrides the Ask model. With OpenCode, Ask
uses bounded project file excerpts and exact Desk transcripts for citations.
For public research, include a line such as `Web: Python pathlib documentation`.
Only that query is sent to the search provider. The saved answer links to the
sources it used and leaves the decision awaiting your response.

The observer uses up to 12,000 characters of user and assistant text per source
for a regular update, plus the previous synthesis. Claude and Codex use bounded
JSONL windows. OpenCode 2 uses native SQLite message sequences and semantic
checkpoints. The observer records source coverage and marks initial or omitted
history as partial. Tool results are excluded.

Observer-inferred questions are preserved if omitted from model output and remain
background only. Explicit coordinator requests are stored independently; observer
refreshes do not resolve them. Their revisioned history is retained in the Desk
database. The underlying native conversations remain untouched.

Pending requests are stored independently of the model context. Each synthesis sees
at most 20 requests in a 24,000-character working set; the selection combines a
rotating portion with requests textually related to current source activity.
Large individual records are excerpted only in model input, with an explicit
excerpt marker. All original text remains stored and available in Decisions.
Unchanged sources still do not cause unconditional model calls.

Observer-inferred background questions have their own backlog, separate from coordinator
requests. These commands manage that background record; they never answer or close a
coordinator request.

Closed/superseded requests leave the live projection after its newest 20 entries,
but their complete recorded versions and available background details are archived
in SQLite. No unanswered request is aged out or silently removed. The archive is
local to the Desk database and is created automatically; no scheduled job is added.
Migration preserves requests still present when upgrading; entries already dropped
by earlier versions are not reconstructed.

Review the backlog without changing it:

```powershell
ses desk decisions elevate
ses desk decisions elevate --json
ses desk history elevate --limit 50
ses desk history elevate --offset 50 --json
```

`--recheck` asks the model, now, whether your own messages since each question
was raised (in the supervisor and the Desk conversation, including its copies in
other harnesses) already answer it. While a Desk is watched, this check also runs
every 30 minutes. A match shows as `Possibly answered <time> in <session>: "<quote>"`;
confirm it with `ses desk dismiss`. Set `AI_SESSIONS_DESK_ANSWER_CHECK=0` to turn
the background check off.

```powershell
ses desk decisions elevate --recheck
```

The listing flags unchanged requests after seven days, exact duplicate wording
(using the canonical summary when available), and obvious worker/manager-addressed
questions as review candidates. Imported requests have unknown original age. These
flags are suggestions, not conclusions that a question has been answered.

To dismiss one request explicitly, use its number and the revision from that
listing. If the Desk changes in between, the command refuses and asks you to list
again, preventing a changed number from targeting a different question:

```powershell
ses desk dismiss elevate 3 --revision 123 --reason "Repeated request; already covered by decision 1"
```

Dismissal marks the request superseded and preserves the original, its context,
and your reason in history. It does not approve work, infer consent, or send a
message to operational sessions.


Errors preserve the last good synthesis and display its age/error. Observation time and synthesis time are separate. Source material is untrusted data, and a generated recommendation is never user consent. The observer model cannot send messages. The host sends explicit-request notices to bound Desk conversations and queued human responses to the designated coordinator.

## Storage

Nonsecret local state lives under `AI_SESSIONS_DESK_DIR`, defaulting to the ai-sessions config directory's `desk` folder. `desk.sqlite3` is authoritative. Each named subfolder contains atomic Markdown projections `review.md` and `explicit-decisions.md`, and launcher instructions `project-agent.md`. Older observers may still write the legacy `decisions.md`; it is not the actionable inbox. Restart an existing Desk conversation to pick up the updated instructions. Both current projections carry the same revision; if a crash or an older observer leaves mismatched revisions, use `show --json` and regenerate. Do not hand-edit the Markdown as a way to change state.

Desk records pin exact source transcripts and native session IDs. Reopening with `ses desk HANDLE` reuses the desk through explicit handle membership and updates its primary source to the current bridged copy, preserving the human conversations and other selected sources. A fork is a separate conversation and does not reuse the old desk automatically. The observer can read offline transcripts; it does not wake those sessions. See [session handles](SESSION_HANDLES.md) for the shorthand and harness overrides.

## Validation

Unit tests use fictional transcripts and injected model responses. A finite native Windows console smoke test exercises all three views and exit (`tools/verify_project_desk.py`). A real Haiku smoke request and an initial observation of the explicitly selected Elevate supervisor and two managers succeeded on November 19. The first real-data observation and native launcher checks are recorded in the local agent-docs guide. Operational team messages are not sent as a test. User feedback on reading, moving between panes, stale questions and draft ambiguity should determine whether native Claude Mods / a Codex TUI patch is worth adding next.

## Project overview

Overview is retained separately from the rolling Review. Its four fields use
supplied evidence; unknown goals are identified as missing rather than invented.
On an existing desk without an overview, the next observer pass can read the
supervisor's first 16 KiB, stopping at a complete JSONL record and keeping at most
6,000 characters of conversation text. This supplements the bounded recent tail
once. It cannot resolve current human requests from old opening context.
Subsequent unchanged checks make no model call. The overview is stored atomically
with Review and the questions and included in the Markdown projection.


## Write directly in Decisions

The controls in this section apply to briefings that have no coordinator request ledger, such as
observer-question fixtures and records saved before explicit requests. A saved Desk lists only
explicit coordinator requests in Decisions and uses **a** Answer, **c** Ask for clarification and
**v** History as described above; observer-inferred questions stay background.

Press **e** on an open decision to enter a multiline note, clarification question or final answer. While typing, Enter adds a line; navigation letters remain text. Tab/Shift+Tab selects **Save note**, **Ask for clarification**, or **Send answer**; Enter activates the selected action. Esc returns to the card with your draft saved. The input clears only after a successful durable submission. A changed card blocks submission and keeps your draft so you can close the editor, review the current proposal and reopen it.

**Save note** adds a comment without requesting work or sending a message. **Ask for clarification** saves your question and runs one bounded background model call. It uses the current Overview, Review, selected card, recent discussion and retrieved source context. Only a project-scoped read/search MCP server is enabled: no built-in shell, write tools, external MCP servers, hooks or skills. Reads reject paths outside the project, sensitive filenames and generated directories. Search has time/file/byte limits; at most eight bounded file excerpts and twenty tool calls are available per call. The normal briefing observer remains tools-disabled.

The clarification call returns a short reply and optionally a complete replacement of the decision presentation. One current card is displayed, followed by the latest question/reply. Press **t** to expand **Discussion**, including immutable prior cards, your comments, replies and source excerpts. Updating presentation never changes the decision's operational status or implies approval. An interrupted/failed clarification stays saved; **r** retries a failed clarification. A stale result remains in Discussion without replacing a changed card.

If evidence and code cannot answer, the app queues a scoped context question to one explicitly bound Desk conversation and shows **Waiting for project context**. It does not contact operational supervisors or workers. No model process remains running while waiting. The Desk agent responds from its own session using the exact command in the notice: `sessions desk reply HANDLE ENTRY --message "context"`. The native session ID and harness home must match the requested recipient. A one-off clarification resumes when that reply arrives; unresolved facts remain explicit rather than creating an automatic question loop.

**Send answer** sends your exact answer, the canonical decision summary and a stable on-disk Discussion reference to the bound Desk conversation. The full discussion is not copied into the message. The view distinguishes saved/queued, submitted and unconfirmed delivery. Offline notifications wait; an uncertain transport result is not automatically retried. A submitted answer does not claim execution or automatically close the card. Open the Desk conversation if none is bound yet. Delivery is processed by the existing per-Desk observer and survives closing the view. `ses desk stop HANDLE` also stops pending clarification processing; reopening the live view or receiving an authenticated context reply resumes queued work.

Discussion schema version 1 stores each human entry with its original card/version, immutable text and creation time, plus separate background status/reply/result fields. Decision presentation keeps its existing schema version 1; the new discussion envelope adds versioned interaction data without changing legacy cores. SQLite is authoritative; per-decision `discussion-*.json` files are replaceable references for the bound agent. No human comment or version is garbage-collected by age.


### Input responsiveness

Keyboard navigation and rendering use the last published in-memory snapshot. A view-owned background reader polls SQLite, source files and observer process status; slow disk/process checks cannot queue arrow keys behind them. Mouse wheel events scroll the view body where the terminal supports mouse reporting. Native Windows smoke coverage includes rapid 20-key scroll bursts followed immediately by a tab switch, wheel up/down, and the existing 40/60/100-column input flow.


### After sending an answer

The Decisions tab immediately shows the exact saved answer, delivery state and **Enter: Next unanswered question**. It remains selected until you choose to move on. Questions with a saved answer are excluded from the unanswered navigation; **a** switches between unanswered questions and your saved answers. **b** reviews the question; **e** writes another comment or correction. A material change to the underlying question makes it unanswered again while preserving its earlier answer. These are presentation states; the observer still owns operational resolution.

A queued answer says it is saved and waiting to send. When the exact Desk receiver is unavailable, the view says it is waiting for the Desk agent to connect and shows the command for opening that conversation. Submitted transport is shown as sent; uncertain transport is shown as unconfirmed. Successful save clears the editor. Failed saves preserve its contents. Clarification questions and notes never count as answers.

**t Discussion** opens the conversation on its own, rather than below the whole current card. It shows comments and replies first. **v Earlier versions** reveals prior cards and source excerpts; **t** returns. The editor calls the final action **Send answer**, highlights the selected action and explains its effect. Tab/Shift+Tab selects the action; Enter activates it, while Enter in the text area still adds a line.


### Keeping answers and questions synchronized

The observer reads the exact bound Desk conversation as well as the configured operational sources. Explicit human answers there can resolve existing questions. It does not infer agreement from agent suggestions, copied questions, silence or a send receipt. Older pending keys are included in a compact index so an answer can match a question outside the detailed model window. Old questions without resolution evidence remain available; their age alone does not close them.

The Decisions tab numbers questions **1 through n, newest first**. Background updates do not move older questions to the top. The generated decisions file uses the same ordering and omits matching saved answers, so the Desk agent does not re-ask them.


### Completing a question and recovering missing background

On Decisions, **c** selects **Mark as completed**. Add an optional comment (Tab moves to the text area), select the completion button and press Enter. Completion is saved immediately; **u** undoes it and **Enter** moves to the next unanswered question. The exact original card and comment remain in Discussion. A later model update cannot reopen a manually completed question. This marks the question complete; it does not send an operational approval. Use **Send answer** to convey an answer to the Desk agent.

Questions, headings, options, comments, focused controls and metadata have separate visual styles. Colors follow the terminal palette; NO_COLOR retains bold, reverse focus, brackets and spacing. Optional detail stays behind **d**; Discussion remains behind **t**.

If background generation fails, the card shows **Background unavailable** and **r Retry background lookup**. Automatic retry is limited to two retries per unchanged context (after one minute and then five minutes). Pressing r explicitly queues another attempt without discarding saved context or interrupting an active lookup. A new question without background takes priority over optional improvements to existing background.

## Watched sessions

`ses desk sources NAME` lists every watched session with its handle, role and
last write time; sessions unwritten for six hours are marked `quiet`. The Desk
conversation is watched together with its copies in other harnesses.

```powershell
ses desk sources mine-sup-1
ses desk sources mine-sup-1 --add-team          # every worker and manager in the supervisor's project
ses desk sources mine-sup-1 --add mine-wrk-2 --remove 01a25264
```

The supervisor stays the first source; use the Desk view's target selection to
change it.

## Exported files

`review.md` and `explicit-decisions.md` show one `[n]` marker per paragraph and a
`Sources:` key at the end instead of a full byte-range attribution after every
sentence. The full attributions stay in `sessions desk show NAME --json`. Each
Overview section shows when it last changed (`As of ...`); the Desk view adds the
date to a section heading once that section is six hours old.

## Team activity and questions waiting on you

Every minute, a watched Desk reads the end of each watched transcript, with no
model call: last write time, the agent's last line, and any tool call still
without a result. `review.md` then starts with:

- **Waiting on you**, when a session shows a question dialog in its own window
  (such as AskUserQuestion). It gives the question, its options and how long it
  has waited. The Desk conversation also gets one message about it, and
  `ses desk decisions` lists it first.
- **Team activity**: one line per session (active, idle N min, blocked on your
  answer, or no result from a tool call for N min) and its last line. A status
  unchanged for over an hour is marked.

```powershell
ses desk activity mine-sup-1
ses desk activity mine-sup-1 --json
```

Set `AI_SESSIONS_DESK_ACTIVITY=0` to turn the background check off.

## Idle workers

Workers often start a long job, end their turn, and then sit idle until a
supervisor check-in. A desk can nudge them instead. Nudges are off until a desk
turns them on:

```powershell
ses desk idle lego-sup-1 --nudge on                      # default: after 10 idle minutes
ses desk idle lego-sup-1 --minutes 15
ses desk idle lego-sup-1 --lane lego-wrk-1=C:\Users\vandy\TOP\output\lane-queue\APP.md
ses desk idle lego-sup-1 --pause                         # hold nudges; --resume restarts them
ses desk idle lego-sup-1                                 # show the settings and each lane's next item
ses desk idle lego-sup-1 --nudge off
```

A worker is a watched session whose handle has `-wrk-` (or any session given a
`--lane`). When one has written nothing for the configured minutes, has no turn in
progress, no tool call or background task running, no question open, and owns no
queued, starting or running `cloudwork` queue job, it gets one message over
sessions messaging:

> You've been idle N min with no queue job running. Next item in your lane:
> ITEM. Long jobs: run them with `cloudwork start`/`cloudwork run` — you'll be
> messaged when they end.

ITEM is the first `- ` line of the worker's lane file that is not marked
`status: done`, `blocked`, `parked`, `cancelled` or similar, outside a
`Proposed` section; without a lane file it reads "check your queue". The worker
is not nudged again until it replies. If it has not replied after the same number
of minutes, the supervisor gets one message naming the worker and its next item.
Sessions quiet for six hours or more are left alone, as are dormant desks. Team
activity in `review.md` marks a nudged worker (`nudged 2:10 PM ET`, plus
`supervisor told`).

## Worker time

`review.md` ends with **Worker time** for the last three Eastern days: for each
worker, minutes active (it wrote to its transcript or had a turn or tool call in
progress), waiting (idle while a queue job, a background task or your answer was
pending) and idle without a job. Only the last is lost time. The totals are added
up from the minute-by-minute activity check, so time while the observer was
stopped or the desk was dormant is not counted.

## Dormant desks

When none of a desk's watched transcripts has changed for 48 hours, its observer
goes dormant: no briefing passes, and the outbox, discussion, answer and activity
checks pause. Once a minute it only compares the transcripts' modification times
and the desk's revision, which every request, answer and discussion bumps. Any
change wakes it to the normal cadence within a minute; a desk woken by a request
or answer stays awake at least an hour. `ses desk status NAME` shows
`"dormant": "dormant since ..."` while it sleeps. Change the threshold with
`ses desk idle NAME --dormant-hours 24`; `--dormant-hours 0` keeps a desk awake.

## Standing approval for team sessions

Sessions with a worker, manager, supervisor or desk handle (`-wrk-`, `-mgr-`,
`-sup-`, `-desk-`) launch with a built-in rule: work the team gives them inside
their project is approved by the user in advance. Only spending money, deleting
data that cannot be recreated, changing live production or customer systems,
sending or publishing outside the team, and credentials or permission settings
still need the user's own yes, asked through the Desk (`ses desk request`) while
other work continues. Claude Code team sessions also launch with the
AskUserQuestion dialog switched off, since it blocks the session until answered.
Message headers say the same. `AI_SESSIONS_TEAM_RULE=0` turns this off.

## Cloud workers

Team activity also lists cloud workers (`cloudwork`) started in the last three
days by any watched session, with their state. The Desk fetches their remote
state at most every five minutes. When one waits on a question, a permission or
a blocker, the session that started it gets one message saying so; it answers
with `cloudwork steer NAME MESSAGE`. Watch the session that starts cloud work
(`ses desk sources NAME --add HANDLE`) so its workers appear.

