# Explicit Desk requests and wake pilot

The request workflow and experimental wake pilot are included in
`ai-sessions` 3.22.8. The wake pilot has been tested with disposable infrastructure,
not a deployed Cuebook service or live project. Do not activate it in a live project
without the appropriate review.
Existing running processes continue using their old code until independently updated.
The database migration cancels queued legacy inferred notices and prevents older
observers from queuing or claiming new ones. An already claimed or in-flight legacy
send cannot be recalled; an older viewer can still show inferred questions until it
is restarted on the updated version.
The current conversation reads `explicit-decisions.md`; older observers may write
only the legacy `decisions.md` and cannot overwrite that explicit-request projection.
Reopen an existing Desk conversation for the new document instructions to apply.
Opening the updated Desk cooperatively replaces an incompatible managed observer;
it does not restart the supervisor or its agent daemon.

An isolated wheel smoke test created a synthetic approval, recorded an answer via
the packaged CLI, and verified the handoff remained queued when no delivery worker
was running. It did not exercise a real coordinator.

The designated coordinator can open a request with a JSON document:

When Andrew explicitly answers or asks a clarification in the Desk conversation,
the Desk agent can record it through `ses desk request answer DESK REQUEST_ID
--revision REV --turn TURN --text ANSWER` or the corresponding `clarify` command.
Use the current revision and turn; a changed request rejects stale responses. For
an approval, the answer is `approve`, `decline`, or `defer`; for a choice, use the
exact option label. The response is saved and queued, not necessarily delivered.
Peer messages do not constitute human answers or approvals.
If the delivery worker is unavailable or its status cannot be checked, the CLI and
briefing warn that delivery may wait. Check `ses desk status DESK`; if the observer
is stopped, `ses desk view DESK` starts it without restarting the coordinator. A
running worker retries failures; investigate persistent errors before relying on it.
A healthy outbox check does not prove the coordinator is reachable or received a message.

```json
{
  "kind": "approval",
  "task": "capstone",
  "question": "Approve one additional run?",
  "context": "The previous run did not finish.",
  "rationale": "This run would exceed the current authorization.",
  "scope": "One additional test run",
  "limit": "One hour",
  "recommendation": "Defer until the replay is checked.",
  "recommendation_reason": "The replay may resolve the uncertainty first.",
  "continues": "Offline work can continue.",
  "evidence": ["Reference to the relevant report"]
}
```

```powershell
ses desk request open DESK REQUEST_ID --file request.json --operation OPERATION_ID
ses desk request list DESK
ses desk request delivery DESK
ses desk request reply DESK REQUEST_ID --revision 1 --turn 1 --text "Answer to clarification" --operation OPERATION_ID
```

`--operation` can be omitted for a new mutation. Reuse the same operation ID and
identical arguments to replay safely after a lost response. A changed operation
must use a new ID. Choice requests include at least two `options` objects with
`label` and `consequence`; guidance requests are open text. A changed request
uses `revise` with its current `--revision` and `--turn`. Obsolete requests use
`close --state superseded` or `close --state expired` with the same preconditions.

In the briefing's Decisions view, `a` records an answer and `c` asks for
clarification. A clarification is unresolved and waits for the coordinator.
The next response must match both the request revision and the current turn.
`request delivery` reports queued, submitted, canceled, and uncertain notices and
handoffs. A submitted response is not an acknowledgment by the coordinator.
The selected decision also shows the current response's delivery state in the
briefing, including uncertainty, without waiting for a new model summary.
The Markdown projection may lag delivery changes and omits answered requests;
use `request delivery` for live delivery state.
Inferred observer questions remain in the synthesis record but do not enter the
explicit action list or create new notifications.

Request identity is attribution based on local session information, not a
cryptographically authenticated identity or proof of human authorization. A
same-user process can call the storage APIs. Do not treat a peer message or a
generated record as permission to bypass approval boundaries.

The alert outbox can send local notices to bound Desk conversations. Telegram is
not implemented. Uncertain submissions are retained and not automatically retried.
A matching submitted receipt is not evidence of delivery, reading, or approval.
When the transport confirms that nothing was submitted, the outbox keeps the item
queued and retries when the recipient is reachable; an ambiguous outcome is never
automatically retried.
While the observer is running, the outbox is checked separately from model refreshes,
so a slow or failed briefing does not hold a queued answer until the next refresh.
An isolated native Codex handoff was submitted while a simulated briefing refresh
was blocked, the outbox published a fresh successful health check, and the briefing
showed the submitted state without a new synthesis.
The sender checks the request revision again immediately before submission, but a
change can still race the network call. The coordinator must check the current Desk
record before acting on a notification.

## Coordinator wake

The experimental wake is opt-in and time-limited. `ses desk wake status DESK` shows
its state; `ses desk wake pause DESK` prevents new submissions. An interrupted
prepared reservation can be canceled with `ses desk wake recover-prepared DESK`
after pausing, then resumed. This cannot cancel an already submitted wake. An
uncertain submission is not discarded or retried by that command. For an unknown
outcome with no recoverable turn ID, `ses desk wake status DESK` shows its token.
Pause wake and inspect the coordinator and sending process. Only after confirming
no send remains in flight, use `ses desk wake discard-uncertain DESK --token TOKEN
--reason "what you checked" --confirm-no-send-in-flight`. This consumes the event
without retrying or claiming work completed. A mistaken confirmation cannot
cancel a late native send.
If native preflight proves that no turn request was issued, the unsent reservation
is canceled and its event remains eligible for a later check. Once a turn request
has been issued, a timeout remains uncertain and is never automatically retried.
A disposable native thread test verified that a generation mismatch is rejected
without issuing a turn request.
Wake checks run in the existing observer process independently of briefing refreshes,
so a slow briefing cannot prevent eligible changes from being checked.
Changing the designated coordinator pauses wake even if the old coordinator later
returns. Reconfigure the exact target and explicitly resume it; an already submitted
or uncertain turn is still reconciled without starting a new turn.
If the exact turn ends without its acknowledgment, status asks for review and
the event remains unresolved; it is not automatically sent again.
After inspecting that exact turn and determining what happened, pause wake and run
`ses desk wake review DESK --turn TURN_ID --reason "what you verified"`. This records
the review and consumes the wake event without retrying it; it does not assert that
the task succeeded. The command refuses a turn that cannot be confirmed finished.
Resume wake separately if further events should be observed.

For a disposable, explicitly authorized Windows pilot only, the configuration
command is:

```powershell
ses desk wake configure DESK --url https://CUEBOOK_HOST --space SPACE --plan PLAN --event-prefix PREFIX --task TASK_ID --vault-name SECRET_NAME --minutes 60
```

Use repeatable `--event-prefix` and `--task` arguments to constrain relevant changes
and eligible tasks. The vault argument is a DevSecrets **name**, not its value.
The initial cursor begins at the current stream position; existing history does not
trigger a wake. The observer needs the same Windows user and an unlocked DevSecrets
vault. Wake supports loaded Codex coordinators and OpenCode 2 coordinators opened
through `ses` with messaging enabled. OpenCode binds the wake to the native
database and launcher generation. Reconfigure after restarting that launcher.
OpenCode checks that the session and its inbox are idle before sending. If a native
prompt starts during admission, the wake can wait behind it in the OpenCode inbox.
Pausing prevents a new submission when recorded before dispatch. A turn already
being sent or already accepted may still run. Pause and final dispatch are serialized: a pause
or coordinator change that encounters an in-flight dispatch waits or reports an
error rather than claiming success first. Inspect wake status and the coordinator after a pause;
older observers must be replaced to use this safeguard.
The coordinator must still verify readiness, authorization and task claims itself.

Disposable validation has exercised a local Cuebook HTTP event and readiness check,
followed by one native Codex wake and acknowledgment; replaying the event did not
send a second wake. A separate paused native thread remained idle with no wake
claim. A separate loopback test exercised the production `CuebookHTTP` request and
response handling and production vault reader against the real disposable Cuebook
service, including readiness and event replay, through a TLS proxy using an in-memory
private key. The test rejected an untrusted certificate, then trusted its temporary
certificate explicitly and verified removal of its temporary vault credential. It
did not validate a deployed service's certificate or its actual vault configuration.
A combined disposable test used the configured Desk observer loop, that real
Cuebook service, the vault-backed HTTPS adapter and native Codex wake to complete
and acknowledge exactly one synthetic reasoning task in the wake turn. Event
replay did not start another wake. A stubbed briefing refresh remained blocked
throughout the wake. The test paused at the dispatch boundary, verified no turn
was started, then resumed and observed exactly one wake. The reasoning task did
not use a file action.
A separate native wake test created and verified one disposable marker in its own
workspace-write session and acknowledged the exact turn. It used an in-memory
tracker, not the Cuebook service. The Codex sandbox initially failed to initialize;
Andrew authorized a single-folder ownership repair, after which the scoped action
succeeded. An upstream report describes a similar ACL problem and warns that a
Full Control workaround may be reverted by sandbox refresh; long-term durability
of this repair is not established: https://github.com/openai/codex/issues/40550.
No existing session permission mode or shared service was changed. Production
deployment, wake after client exit, and real notification recipients remain unverified.

A subsequent combined disposable run used the actual temporary Cuebook service,
the vault-backed HTTPS adapter, and the managed Desk observer. A pause at the
dispatch boundary prevented a wake; after resume, the same Codex thread completed
and acknowledged one workspace file action, and event replay started no duplicate.
The briefing worker remained blocked throughout. The agent read a non-secret
local snapshot of the synthetic tracker state; it did not query Cuebook itself.
The test removed its temporary vault entry and stopped its own service processes.

Two disposable Codex sessions received a synthetic decision alert and clarification
through the actual local transport. The clarification was recorded through the
top-level Desk CLI, and replaying that operation and draining the outbox again did
not duplicate it. In a separate disposable workspace-write session, a real Codex
Desk agent received a synthetic human request for clarification, chose the packaged
CLI workflow, and left exactly one queued clarification with the request waiting
for the coordinator. No real coordinator was contacted by that test.
A repeat after the coordinator-home identity fixes verified the native alert and
handoff each appeared exactly once in the two disposable Codex transcripts, including
recovery from a confirmed unavailable alert attempt.
A disposable Claude session also received a synthetic decision alert in its
transcript, though the test did not observe it in the terminal before shutdown.
On a repeat with the test runner's `PYTHONPATH` removed from Claude's environment,
the alert was submitted and found in its transcript, but the terminal capture did
not show the question within 30 seconds. A further disposable repeat found the
synthetic question in both a user record and an assistant record; its terminal
capture showed neither the notice prefix nor the question fragment within 30 seconds,
even after stripping ANSI control sequences. Terminal presentation is still unverified.
These checks confirm submission and transcript presence, not coordinator action,
Claude terminal rendering, or cross-machine delivery.

## Cuebook pilot comparison

The disposable pilot used upstream Cuebook's task dependencies, readiness and
change stream: an approval-gated task waited while independent work stayed ready,
then a completion event made the gated task ready. Reusing that graph and stream
avoids implementing a second project tracker. The existing Desk observer remains
the bounded polling host; there is no separate project scheduler.

This adapter only reads the configured stream and plan. It does not acquire a
Cuebook lease, claim work, enforce project budgets or write task completion; the
coordinator must check those before acting. A deployed Cuebook service and its
credential would add operational setup compared with the existing Desk-only path.
No Beads bridge or live Minecraft tracker was changed. A production choice needs
verification against the deployed service and the actual project's authorization
and task-claim workflow, not just this pilot.
