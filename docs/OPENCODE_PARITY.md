# OpenCode in ai-sessions

The live checks used OpenCode 2.4.1 and 2.5.1 on Windows with OpenRouter's Qwen 4 35B A3B. The regression suite also covers OpenCode 1.18.21 discovery, transcripts, and bridge imports.

From the project folder, run `ses new opencode -p PROJECT --role wrk`. Use `ses open PROJECT-wrk-1` to resume that exact project worker. Run `ses messaging install` to enable managed peer messaging and recurring prompts.

Pass `--model` to select the model for a new conversation. OpenCode saves the
selection in that session, so reopening the same worker uses the saved model.
Append `#VARIANT` to select one of that model's native variants.

OpenRouter reads `OPENROUTER_API_KEY` from the launch process. When the key is
in Windows DevSecrets, start a worker from PowerShell with the key scoped to
that invocation:

```powershell
Unlock-DevSecrets
$previousKey = $env:OPENROUTER_API_KEY
try {
    $env:OPENROUTER_API_KEY = Get-Secret -Name OPENROUTER_API_KEY -Vault DevSecrets -AsPlainText -ErrorAction Stop
    ses new opencode --project inference --role wrk --model openrouter/qwen/qwen4-35b-a3b
} finally {
    $env:OPENROUTER_API_KEY = $previousKey
}
```

Use `/models` within an existing OpenCode session. Queued tasks accept
`cloudwork start --where local --harness opencode --model PROVIDER/MODEL --task ...`.

For a scripted model change in OpenCode 2.5.1, close the managed worker
and run the native OpenCode executable used by ai-sessions from its project
folder. Set `$native` to that executable, `$sid` to the existing session ID,
and `$provider` and `$model` to the new model's IDs.

```powershell
$body = @{ model = @{ providerID = $provider; id = $model } } | ConvertTo-Json -Compress
& $native api --standalone POST "/api/session/$sid/model" --data $body
if ($LASTEXITCODE) { throw 'OpenCode model change failed.' }
(& $native api --standalone GET "/api/session/$sid" | ConvertFrom-Json).data | Select-Object id,model
ses new opencode -- --session $sid
```

The POST updates one conversation without submitting a prompt. For a local
gateway, supply its provider configuration in `OPENCODE_CONFIG_CONTENT` for
both commands and the managed relaunch. Set `enabled_providers` to a list
containing only the gateway provider ID. Poll the same OpenCode server's
`GET /api/model` response until it lists the intended model and only that
provider. The initial catalog can still list hosted defaults while OpenCode
loads its configuration. The model change can succeed before the provider is
ready.

For a new team, select the model for the workers, supervisor, and Desk conversation in one layout.

```powershell
ses layout 'inference:desk / sup view / w1 w2' --harness opencode --model openrouter/qwen/qwen4-35b-a3b
```

| Operation | Implementation and verification |
| --- | --- |
| Discover, search, identify, and resume | Reads both generations of the native SQLite store. A live Qwen transcript was discovered, and the managed launcher published its native ID and project worker handle. `ses open` and restart reopened that same ID in new processes. |
| Projects, workspaces and layouts | OpenCode uses the existing project handle and workspace machinery. In a Windows pseudoconsole test, the commands generated for a fresh layout opened a supervisor, Desk conversation, Desk view, and two workers on the candidate installation. All four native sessions saved the selected Qwen model, and the Desk answered on Qwen. A second console test handed two columns to a spare and preserved the harness, model variant, and worker count across both plans. Replaying the exact saved command that created a Qwen worker reopened the same native ID and kept its reply. Two simultaneous launches of the same saved worker pane produced one native conversation and one attached client. |
| Save, clone and reopen a workspace | With fixture pane geometry and a running OpenCode client in a Windows pseudoconsole, `ses workspace save` bound the live client's exact native ID. Cloning cleared the new workspace's assignments. `ses --reopen` and the saved workspace slot each brought back the same conversation with its persisted Qwen reply. Capture tests also cover distinguishing managed panes that share a Windows Terminal ID. |
| Team instructions | Managed OpenCode loads the shared standing rules for worker, manager, supervisor, and Desk handles. The context hook filters by native session ID. A live Qwen turn returned a marker from the assigned worker's system instructions, and a separate hook test confirmed that another session received no team context. |
| Peer messaging | A managed launcher owns an authenticated loopback OpenCode server. Live send and reply completed in the Qwen thread. Isolated OpenCode 2.4.1 sessions on KingJames and Pro exchanged a request and correlated reply over the configured SSH routes. Each peer stored the incoming message in its native database. The physical test also rejected duplicate message IDs and stale receiver generations. |
| Shared threads | Two managed OpenCode workers exchanged posts using `ses thread post`. Both recipients completed Qwen replies in their own native conversations, and `ses thread read` returned the ordered posts. Mixed-harness tests cover OpenCode posting and receiving with Codex and Claude Code members. |
| Bridge | All six ordered directions among OpenCode, Claude Code, and Codex passed against native transcript storage. Imports into OpenCode used the installed v2 CLI and verified the written conversation. In a Windows pseudoconsole, `sesres --codex` in OpenCode's shell mode carried a persisted Qwen reply into the Codex session it opened. |
| Detach and reattach | The installed Windows CLI detached a managed OpenCode worker after its Qwen turn, removed its receiver registration, and reattached the same native conversation with the reply intact. |
| Incremental reads and activity | Uses native busy and idle times and semantic checkpoints. Tests cover delta reads, rewritten boundaries, compaction summaries and retained messages, and staged revert. |
| Rename and delete | Native rename persisted the new title. A scoped deletion removed the selected synthetic session and preserved the others. Shared or unreviewed dependencies can prevent deletion. |
| Desk | A live Desk conversation bound its own OpenCode thread and completed its bootstrap prompt with Qwen. The observer reads SQLite message sequences for incremental evidence and citations. Answer hints read typed replies from the selected supervisor and Desk threads, with peer messages, loop ticks, and reverted turns excluded. |
| Desk wake | Opt-in tracker events can wake a managed OpenCode coordinator through `ses desk wake configure`. Wake binds to one launcher generation and uses the native prompt ID to recover delivery and verify a finished acknowledgment. A live Qwen run acknowledged a synthetic tracker event once, ignored its replay, and paused. [Configure and operate Desk wake](DESK_REQUESTS_DRAFT.md#coordinator-wake). |
| Decision Inbox Ask | A live Qwen answer used a project-file excerpt, the exact native supervisor transcript, and an official site returned by public web search. The inbox saved its citations and kept the request open. Reverted and neighboring transcript messages were excluded. [Configure Ask](PROJECT_DESK.md#observation-and-costs). |
| Recurring prompts | Use `/loop 5m PROMPT`, `/loop status`, or `/loop stop` inside the managed OpenCode TUI. From another terminal use `ses loop start 5m --message PROMPT --session HANDLE`, `ses loop status --session HANDLE`, or `ses loop stop --session HANDLE`. One schedule per launcher skips busy ticks and ends when the launcher closes. Live Qwen runs verified repeated delivery and the stop and restart behavior. |
| Supervisor | An OpenCode supervisor can watch a session and load its brief before each prompt. A live Qwen supervisor repeated a marker from the target's brief, then used its native edit tool to update its ledger outside the project. The target transcript rows were identical before and after. Managed launches resolve the external-directory prompt for their own supervisor folder. OpenCode still checks read and edit permissions and honors explicit denials. |
| Compression and restore | `ses --compress ID` and idle retention compress eligible closed OpenCode sessions. `ses --decompress ID` restores the native rows. The SQLite file retains freed pages for reuse. A live Qwen archive and restore round trip matched every scoped row and preserved all other conversations. |
| Cuebook | `ses cuebook install` registers the stdio proxy in OpenCode v2's user configuration. Queued tasks use OpenCode v2's `mcp.servers` configuration and pass the project token through the process environment. Live Qwen turns in both paths called the real proxy against an isolated test endpoint and returned the marker from its tool response. |
| Cloudwork | `--needs opencode` filters by host capability, and the runner checks for OpenCode 2's `run --standalone` option before contacting the repo. A live queued OpenCode task used Qwen to write a fixture, recorded its reply in the native database, and pushed its job branch to a disposable local Git remote. The base branch retained its original commit. An isolated upgrade from dispatcher 3.63.1 to 3.64.8 preserved the PID of a simulated Colab client and collected its output. |

The patched OpenCode 2.5.1 terminal shows the sender and first nonblank line
of each peer message. A Windows pseudoconsole test reopened a conversation
with a completed Qwen reply, expanded and collapsed the saved message, and
confirmed that the full envelope in SQLite was byte-for-byte identical.
[Compact peer messages](../patches/opencode-compact-messages/README.md),
[OpenCode 2.5.1 plugin API](https://www.npmjs.com/package/@opencode/plugin/v/2.5.1).

For background Desk inference through OpenCode, set `AI_SESSIONS_DESK_BACKEND=opencode`
with `OPENROUTER_API_KEY` available to the worker process. The default model for
this backend is Qwen 4 35B A3B. The native API runs without tools. Desk
clarifications use the existing bounded file reader to gather project excerpts
before sending the final prompt.

For the live validation, the model was `openrouter/qwen/qwen4-35b-a3b`. A fresh worker also completed a turn using OpenCode's default output allowance. Earlier probes used isolated output limits of 128 to 768 tokens after OpenRouter returned a 402. Validation checked the provider and model in the persisted native replies and checked response markers or tool effects for the operation under test.

If you compressed a session with an earlier OpenCode candidate, restore that
archive before deleting or compressing other sessions in the same database.
