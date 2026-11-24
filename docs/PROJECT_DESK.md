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

The default summarizer is `claude -p --model haiku` using the CLI's existing authentication. It has no tools, MCP servers, custom hooks, skills or session persistence. It does not log in, read credentials itself, send operational messages, approve actions or edit source transcripts. It consumes the active Claude account's plan/API allowance; it is not free. Override the model for the current process with `AI_SESSIONS_DESK_MODEL`, for example `sonnet`. This initial implementation does not automatically escalate models or use Luna.

The observer reads bounded windows of plain Claude/Codex JSONL: at most 256 KiB per source, then at most 12,000 characters of user/assistant text, plus previous synthesis. It records cursors and source coverage. Tool output is excluded; compressed/non-JSONL storage is unsupported. Initial/omitted history is marked partial. Thus the review is a useful running synthesis, not a full overnight audit or independent evidence of completion. A large initial replay/backfill is a later improvement.

Observer-inferred questions are preserved if omitted from model output and remain
background only. Explicit coordinator requests are stored independently; observer
refreshes do not resolve them. Their revisioned history is retained in the Desk
database. The underlying native conversations remain untouched.

Pending state is limited to 80 requests and 64,000 serialized characters so it stays within the next synthesis budget. An oversized model result is refused before publication, preserving the last usable briefing and source cursor. The failure is visible; it never silently drops an unresolved request.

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
