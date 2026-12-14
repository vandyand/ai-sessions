# Messaging running sessions

`ai-sessions` sends messages between running sessions locally and across configured
SSH hosts. Claude Code 2.1.319+ uses the Windows DevSecrets vault or, on Linux,
the user kernel keyring and a Unix socket. Codex 0.166.0+ uses its shared
daemon. OpenCode 2 uses a private server owned by its managed launcher.
Desktop-private servers, WSL/native cross-boundary routing,
and offline automatic wakeup are not supported.

## Compact message display

The optional Claude plugin renders one `from HANDLE: message preview… [expand]`
row. Run `/reload-plugins` after installing/updating it. In fullscreen rendering,
click the row to expand and `[collapse]` to close it. In either renderer, Ctrl+O
opens the full transcript with complete message bodies; press it again to return.
See [the plugin guide](../plugins/compact-messages/README.md).

Codex uses a separate native renderer, not the Claude plugin. Starting with
ai-sessions 3.20.8, an installed renderer is selected for managed interactive
launches (`cdba`, new sessions and resume). Daemon and RPC commands keep stock
Codex. No renderer is bundled in the Python package. Without an installed
renderer, launches use the configured stock command.

Maintainers install a tested Windows artifact with its explicit version and SHA:

```powershell
python -m ai_sessions.harnesses.codex_tui install C:\path\codex.exe --version 0.170.0 --sha256 <verified-sha256>
python -m ai_sessions.harnesses.codex_tui status
```

For the first activation, exit Codex normally and run `ses --reopen` from the
shell. Older Python launcher processes retain their imported code; restarting
only their child with `sesres` cannot load the new launcher. Later `sesres`
restarts use the installed renderer. Direct stock `codex` commands remain stock.
To return managed interactive launches to the configured stock executable:

```powershell
python -m ai_sessions.harnesses.codex_tui disable
```

## Registering a current receiver

`ses messaging status` lists receivers that can currently accept messages. Its
absence does not mean a session or saved conversation is absent. Search the
session catalog with `ses --json -q "title"` for saved/native session discovery.

Claude registration retries quietly on subsequent prompt/tool hooks if its native
receiver was not ready at SessionStart. Install the updated hooks with
`ses messaging install`; existing third-party hooks are preserved. A running
session can explicitly retry its own registration without stdin or a restart:

```text
! ses messaging register --json
```

This verifies the invoking native process and registers only that session. It
cannot make another session reachable. A registered live owner skips repeat
vault writes. UUID placeholder names use unique cached native-ID/home titles. Since 3.20.9,
an unresolved send target gets one fresh native discovery pass, then must match
an exact registered native home. Durable offline handles/slugs and ambiguous
references never fall through to another session with the same title.

## Setup and restart

```powershell
sessions messaging install
```

Setup starts Codex's native daemon if needed and installs separate SessionStart
and SessionEnd hooks. Existing supervisor and third-party hooks are retained.
No global inbound permission setting is changed. Setup is idempotent.

Reopen each session you want to receive messages. For a tab originally opened
through `sessions`, use the shorthand:

```text
! sesres
```

`sesres` is an executable alias for `sessions --restart`; it forwards arguments
and exit codes. Like the original command, restarting requires a Windows session
that ai-sessions launched. Otherwise close and reopen the session normally.
Codex may ask you to trust the newly installed hooks on the next launch.

Since 3.11.1, same-harness restart/reopen pins the exact native branch the tab ran,
including forked/transpiled sessions. It does not select between divergent heads.
Since 3.12.2, conversation defaults continue the most recently updated current copy,
even when branches diverged. Selecting an expanded native copy opens that exact
copy in its own harness; older histories remain available and are never merged.
An older, already-running ai-sessions launcher keeps its imported code until it exits.
After upgrading, use a fresh `sessions --reopen` from PowerShell to reload that launcher;
restarting only its child harness cannot update the old launcher code.

New Codex launches through ai-sessions explicitly attach to the native local
daemon with `--remote unix://`. The terminal and messaging commands therefore
reach the same owner. Setup never restarts an existing daemon or moves an
already-running transcript onto a competing server. Explicit custom remote
launch arguments are preserved; private/custom remote endpoints are not discovered
by the local-daemon adapter. `--no-daemon` conflicts with managed messaging.

Codex supervisors keep the target project as their working directory. With managed
messaging, ai-sessions resumes the supervisor on the local daemon and grants its
own folder through the per-thread `thread/settings/update` API, then verifies the
result before opening the terminal. This avoids the native CLI's incompatible
`--remote` plus `--add-dir` combination. Existing writable roots, network settings,
approval policy and sandbox mode are retained unless explicitly selected in the
launch profile. Built-in dangerous mode and custom `--sandbox`/approval flags apply
only to this supervisor. Its preparation attachment stays open until the terminal
exits so a fresh thread cannot unload and lose its settings before the TUI joins.
No global roots are changed. Named configuration profiles and permission `-c`
overrides are not resolved by this preparation API and produce an explicit error.
Read-only profiles, busy supervisors needing settings changes, custom remote endpoints,
and unconfirmed folder access stop the launch with an explicit error. Dry runs
print the terminal command without loading a thread or changing permissions.
Without remote attachment, supervisors continue using `--add-dir`.

The active harness home determines authentication and the daemon. To install
for another Codex home, first set `CODEX_HOME` for that PowerShell process and
launch subsequent sessions with the same home. `--codex-home` must match that
active home; it does not switch authentication behind your back. The usage-only
`.codex-plan` login is unaffected unless you explicitly select it.

## Session slugs

Since 3.12, `sessions messaging status` includes a unique slug beside each native
address. A slug identifies one exact native session and home; linked copies have
separate slugs. Use the slug in `sessions send SLUG --message ...` and `--from SLUG`
for send/reply. Native IDs and qualified addresses continue working, and envelopes
and receipts retain their original native identity, home and generation.

Find all indexed slugs through `sessions --list` or `--json`, or inspect a row with
`i`. Change one with `sessions --set-slug ID_OR_SLUG NEW_SLUG`. Display-name changes
do not change slugs, and retired slugs cannot be reassigned to another session.
New defaults preserve the full title's valid characters and capitalization, replace
invalid characters with hyphens, and append `-v2`, `-v3`, etc. for later conflicts.
Existing slugs remain stable; lookups and uniqueness ignore case.
The same slugs work in resume, rename, hide, compression, supervision and target-log
commands. Reply/receipt message IDs remain message IDs. A slug for an offline
session remains unavailable for messaging; resolving one never resumes a saved copy.

## Discover, send, and reply

```powershell
sessions messaging status
sessions messaging status --json
sessions send codex:<session-id> --message "Migration finished. You can continue."
sessions send claude:<session-id> --message-file C:\path\message.txt --json
```

Status lists only live registered Claude receivers and threads loaded on known
native Codex daemons. If names/IDs collide, use the qualified `harness:id@homehash`
address printed by status. Saved sessions are not resumed just to deliver a message.

Agents should include their own explicit address, supplied by the startup hook:

```powershell
sessions send claude:<target-id> --from codex:<sender-id> --message "Please review the migration."
sessions reply <incoming-message-id> --from claude:<my-id> --message "Reviewed; tests pass."
sessions messaging receipt <message-id> --json
```

Replies retain the original receiver home and runtime/registration generation.
If that concrete receiver has gone away, reply refuses rather than selecting
another harness copy or a replacement runtime. Sending from a plain human terminal
has no agent reply address; the receiving agent can respond in its own conversation.

Messages are text, limited to 65,536 UTF-8 bytes. `--message-file` avoids shell
quoting trouble. Text is not evaluated as a shell command by the transport.
Peer envelopes identify the sender and reply ID, but names are not cryptographic
agent identities. Messages never count as user consent or approval.

## Message another machine

After configuring each machine's SSH alias and helper as described in
[SSH messaging](SSH_MESSAGING.md), status includes all configured machines by
default. Discover and message live sessions:

```text
ses messaging status
ses send elite::codex:SESSION_ID --from codex:YOUR_SESSION_ID --message "Hello"
ses reply MESSAGE_ID --from claude:YOUR_SESSION_ID --message "Received"
```

Use `--local` to see only this machine or `--host elite` to see one remote.
Replace `elite` with the configured machine name and choose the harness and ID
shown by discovery. Each machine needs its own reverse route for replies. The
same commands work for any registered messaging adapter; unavailable harnesses
are reported by discovery. A session must be live and registered to receive.

## Timing and delivery states

- Active Codex turn: `turn/steer` adds input without canceling a running tool.
- Idle loaded Codex thread: `turn/start` starts work. If it becomes busy during
  the state check, Codex joins the existing turn.
- Pending approval: steering can be accepted, but it does not answer the approval.
  The agent handles the message when it can continue.
- Idle `turn/steer`: rejected by Codex; explicit state-race rejections trigger a
  bounded state reread (three attempts). Ambiguous transport failures are not retried.
- Claude: native inbox handling retains explicit `accept`, `hold`, and `refuse`.
  The deliberately installed integration authenticates with the exported child token;
  its trust is that of a receiver-authorized helper, not an independent Claude peer.
  To require manual inbound control, set Claude's explicit `hold` policy.

`accepted` means the Codex runtime accepted input, not that the agent processed
or completed it. `submitted` means Claude's pipe write completed; that transport
does not expose acceptance/hold/refusal receipts. `acknowledged` requires a
correlated reply from the addressed receiver. Acknowledgment cannot be overwritten
by a slower original send result. `uncertain` means delivery may have happened:
check the receiving session before deciding whether to send again.

CLI exit codes: 0 for accepted/submitted/acknowledged; 2 for unavailable/rejected
or invalid input; 3 for uncertain submission. Agent failures after acceptance
remain visible in the receiving session, not as send-command failures.

## Shared session threads

Create a named shared conversation, then post once to notify every other current
member. Use current session slugs, native IDs, or qualified addresses from
`sessions messaging status` / `sessions --list`:

```powershell
sessions thread create migration-review --members planner implementer reviewer
sessions thread post migration-review --from implementer --message "Ready for review"
sessions thread post migration-review --from reviewer --message-file C:\path\review.txt --json
sessions thread list
sessions thread read migration-review
sessions thread read migration-review --after 42 --limit 100 --json
sessions thread members add migration-review another-reviewer
sessions thread members leave migration-review --from reviewer
```

Include the posting session among the initial members; creation does not infer or
add the caller. `post` and `members leave` require an explicit live `--from`
reference. `create` and `members add` also accept indexed offline sessions. Unknown
or ambiguous references and retired slugs fail without modifying membership.
Adding someone does not replay earlier messages; they can explicitly read them.
Adding an existing member is harmless. Leaving removes only future notifications;
existing posts and recipient snapshots remain intact, and a member may be added
again. An empty thread retains its name/history and can accept members later.

Thread names contain 1–100 ASCII letters/digits separated by single hyphens and
are unique ignoring case. Each thread also has a permanent UUID; either name or
UUID addresses it. UUID-looking names are rejected. There are no rename, edit or
delete commands. Every command accepts `--json`; the default output is formatted
JSON. `list` shows member/post counts. `read` includes current members, ordered
posts, sender, timestamp, per-recipient outcomes and `next_after`. Use that sequence
as the next `--after` value to page through history (default 100, maximum 1,000).
Read/list operate locally without contacting sessions, resuming them or waking them.

Membership pins **harness + native session ID + canonical home**, deliberately
excluding runtime generation. Restarting the same native session in the same home
retains its membership and can send/receive new posts. A linked/forked native copy,
a different harness, or the same native ID in another home does not inherit it.
At each notification, the current receiver generation is passed to the existing
transport checks; a replacement runtime appearing after discovery is not silently
retargeted. This differs intentionally from direct `reply`, which still pins the
original generation. Thread sender labels, like direct-message labels, are not
cryptographic authentication. Anyone with access to this local configuration can
read threads or manage their membership; this is not an access-control boundary.

A post is durably committed once with its recipient snapshot **before** any
notification. Offline or ambiguous members get `unavailable`; their missed messages
stay in history for explicit `read`. No automatic offline wakeup, backlog delivery,
or resend is performed. Each other member is notified independently through the
native messaging adapters with up to eight concurrent deliveries. Managed
OpenCode sessions can join, post, and receive alongside Claude Code and Codex.
Envelopes identify the thread, post and sender and instruct agents to reply using
`sessions thread post`, so replies reach all current members. They preserve the
peer-input/not-consent warning. Direct `send`/`reply` is unchanged.

The post result includes `stored: true`, `post_id`, `reused` and one outcome per
recipient, including notification ID and attempted runtime generation when present.
`accepted` / `submitted` means runtime acceptance / pipe submission, never proof
of reading or task completion. Shared posts do not create direct-message receipts
or automatic acknowledgments; inspect outcomes with `thread read`. Exit codes:
0 if all notifications were accepted/submitted (also for no other members), 3 if
any is uncertain, otherwise 2 if any is unavailable/rejected or input is invalid.
A post can already be stored when the command exits 2 or 3; inspect its result.

For callers that may repeat a command, supply a UUID `--post-id` chosen before the
first attempt. Repeating that ID with the same thread, sender identity and text
returns the stored post/outcomes **without notifying again**, even after a sender
restart. Conflicting reuse is rejected. Without the flag, every invocation creates
a new post. A concurrent duplicate may see uncertain outcomes while the original
command is still sending; explicitly read later for updated results.

History and delivery outcomes live in `messaging/threads.sqlite3`, honoring
`AI_SESSIONS_MESSAGING_DIR`. SQLite transactions serialize concurrent writers;
posts and join/leave events are append-only, separate from mutable delivery
outcomes and current membership. Bodies are retained without automatic pruning,
independently of the short-lived direct receipts. They are local plaintext, not
credentials or an encrypted archive. Uninstalling messaging retains this history.
No new service or background recovery job is needed.

SQLite cannot commit atomically with an external transport. An interrupted process
or failed outcome write can leave `uncertain` even if notification arrived (or was
never attempted). Unconfirmed outcomes are intentionally conservative and are never
retried automatically, including when reusing `--post-id`. Check the receiver or
read history explicitly. Storage failure before commit prevents any notification.

## Storage and removal

Nonsecret receiver metadata and receipts live in the `messaging` directory
alongside ai-sessions configuration, independently of `state.json` and the catalog.
`AI_SESSIONS_MESSAGING_DIR` overrides that directory. Receipts keep IDs, addresses,
status, and timestamps, not message bodies; they are pruned to 1,000 entries and
seven days on writes. Expired receipt IDs cannot be used to reply.

On Windows, Claude credentials are stored only through `Set-Secret` in DevSecrets. The helper
reads them internally and authenticates to the named pipe without outputting a
secret. No `auth.json` parsing, plaintext credential file, or permanent environment
variable is needed. SessionEnd and later starts clean up owned registrations;
failed vault deletions retain nonsecret retry records.

On Linux, the receiver stores its child token in the user kernel keyring through
`libkeyutils.so.1`. Sending requires that same keyring and verifies the Unix
socket peer's user, PID, and process generation before retrieving the token.
Missing keyring access, an unverified peer, or a stale receiver fails closed.
Socket writes report `submitted`, not acceptance: Claude's own accept/hold policy
still controls delivery. macOS is not supported by this adapter.

```powershell
sessions messaging uninstall
```

Uninstall removes only messaging hooks, disables local registration, and attempts
owned credential cleanup. It leaves supervisor hooks, transcripts, and the shared
Codex daemon alone. Restart existing sessions to unload their old hooks. A locked
vault can leave cleanup pending until a later install/start can retry it.
