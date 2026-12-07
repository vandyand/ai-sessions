# Shared session messaging threads

Approved scope: named, uniquely addressable shared threads; create with existing session references; append-only posts; fan out once to every other current member through existing transports; explicit list/read; add and leave. Offline posts remain available for explicit reading. No daemon, wakeup, backlog replay, edits, deletes, or automatic uncertain resend. Direct send/reply stays unchanged.

## Design

Use a separate `messaging/threads.sqlite3` database under the existing messaging override. SQLite transactions serialize name claims, membership events, and post creation. Names use ASCII letters/digits and single hyphens, unique ignoring case; immutable UUIDs also address threads. Reject names that look like UUIDs so names cannot shadow IDs.

Membership is the existing canonical (harness, native session ID, home) identity, deliberately excluding runtime generation. A restart of that exact session/home retains membership; another home, harness, or linked native copy does not. Resolve live and indexed offline members through existing slug/native-ID ambiguity and retired-slug guards. Capture current receiver generation immediately before notifying and pass it through the existing transport safety checks. `--from` is required for posting and leaving, resolved from live receivers; membership is checked transactionally. Creation/addition and reads are local administrative operations, like existing local configuration: identity labels are not authentication.

Store immutable posts once with ordered sequence, UUID, body, sender snapshot and timestamp, plus immutable join/leave events and a current-members projection. Snapshot recipients in the same transaction as the post. Delivery outcomes live separately and can be updated; never mutate a post. Optional UUID `--post-id` provides idempotency: same thread/sender/body returns the existing post and never sends again; conflicting reuse fails. A concurrent duplicate also never sends. Initial recipient outcomes are uncertain (not confirmed), so a process crash cannot imply safe resend. There is no atomic transaction with an external transport and no exactly-once delivery promise.

Notify recipients independently with a bounded thread pool, no database transaction held across transport I/O. Offline/ambiguous recipients become unavailable; transport exceptions become uncertain and do not stop others. Persist outcomes independently. Read/list never discover or contact runtimes. Envelopes identify thread, post and sender, explicitly direct replies back to `sessions thread post`, and retain the peer-input/not-consent warning. Accepted/submitted never means read/processed/acknowledged. No direct-message receipts or automatic acknowledgments are fabricated for shared posts.

CLI: `sessions thread create NAME --members REF...`; `post NAME_OR_ID --from REF (--message TEXT|--message-file PATH) [--post-id UUID]`; `list`; `read NAME_OR_ID [--after SEQUENCE] [--limit N]`; `members add NAME_OR_ID REF...`; `members leave NAME_OR_ID --from REF`. All accept `--json`. Read returns members plus paginated posts and per-recipient outcomes. Exit 3 if any uncertain delivery, otherwise 2 if any unavailable/rejected, otherwise 0; post may already be durable with exit 2/3.

## Implementation plan

- [x] Add real SQLite tests first for names, append ordering, membership, transactional recipient snapshots, concurrent/idempotent posts, and immutability. Run red; implement focused thread store; run green.
- [x] Add service/CLI tests first with isolated stores and fake external discovery/transports: offline history, generation restart, home isolation, slug guards, independent outcomes, envelopes, duplicate no-resend, file input, early app dispatch. Run red; implement service and CLI wiring; run green.
- [x] Document commands, identity and crash/retention semantics in project messaging guide and README. Run messaging tests, full suite, and Ruff; review diff and commit with requested footer. Leave branch/worktree intact for parent review; no merge/release/install.

Review focus: transaction versus external-send crash windows, sender/member concurrency, duplicate post IDs, same native ID across homes, retired slug fallback, database failure after delivery, transport response metadata must not overwrite authoritative identities, and avoiding runtime discovery on read/list.

## Execution record

Baseline: 26 messaging tests plus 21 subtests passed on origin/main 3d83a38. Parent's dirty main files untouched. Worktree C:/Users/vandy/ai-sessions-thread-messaging, branch feature/shared-session-threads.

Execution: followed the approved design inline, using the writing-plans, executing-plans, test-driven-development and verification-before-completion skills. Initial store and CLI tests failed because the feature was absent, then passed. Converted the tests to unittest so the existing CI command actually runs them (no new test dependency or CI changes). Added crash-after-commit, failed outcome persistence, concurrent duplicate fan-out, transaction rollback and concurrent name-claim coverage.

Final review: self-review (no subagent tool). Reviewed the boundaries listed above, the complete source/test additions, native adapter envelopes and the narrow existing-file diffs. Found and fixed stale unconfirmed wording on accepted/submitted outcomes, missing audit metadata, and explicit empty post-ID handling. Regression tests demonstrated the failures before fixes; all 26 focused tests now pass. No deferred findings. The parent should still perform independent integration review.

Decisions within delegated scope: use local administrative create/add/read/list operations (not authenticated access control); require a live explicit sender for post/leave; allow indexed offline members; reserve case-insensitive ASCII thread names and reject UUID names; retain history indefinitely; keep uncertain attempts without recovery/resend. Preserve this worktree and branch for the parent, as explicitly requested.

Validation so far: full unittest suite passed with 1,325 tests, then 1,331 tests (two skips in each), repository Ruff 0.16.3 check/format passed, isolated CLI help/list smoke passed. Final full-suite rerun includes the empty-post-ID regression. No real peer sends, auth-file reads, daemon setup, project installation, push, merge or release were performed.

Final validation: `python -m unittest discover -s tests -q` passed all 1,332 tests (two platform-specific skips) in 181.695s on Windows/Python 3.12; all 26 new thread tests run under the existing CI discovery command. `ruff check .` and `ruff format --check .` passed with CI-pinned Ruff 0.16.3 (203 Python files). Diff whitespace check passed with CR-at-EOL handling for the existing app.py format. Final CLI help and isolated empty-list smoke passed. Original checkout still has only the three pre-existing dirty files. Parent handles cross-platform CI, independent review, integration, release and installation.
