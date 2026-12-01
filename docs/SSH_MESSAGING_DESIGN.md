# Cross-machine session messaging: implementation draft

Goal: discover and message live Claude Code and Codex sessions across explicitly
configured SSH hosts, with independently initiated replies. Preserve local
behavior, native permissions, receiver ownership and conservative delivery
status. This draft is not an implemented or verified protocol.

## Evidence and limitations

- On November 30, 2026, SSH from Kingjames to `pro` and `elite` succeeded with
  batch mode and strict host-key checking. Prodesk did not find `sessions` via
  noninteractive `where`; EliteDesk has Python 3.12.3. These checks did not send
  a message or modify a remote machine.
- An earlier peer reported a Codex request via SSH and a subsequent response read
  on Prodesk. That is not an independently initiated return message, active-turn
  test, or Claude test; this draft does not treat it as independent verification.
- Local Claude delivery uses Windows DevSecrets and a process-owned named pipe;
  the current adapter explicitly reports unavailable on Linux. Installing the
  current package on Linux therefore does not establish Claude messaging there.
- Receiver identity and receipts currently assume a local machine. Reply reads
  the locally saved incoming record; acknowledging a remote original requires
  authenticated correlation across hosts, not just forwarding text.

## Proposed boundaries

1. Configure stable local machine identifiers and explicit SSH aliases. Represent
   a receiver by machine, harness, native session ID, native home and runtime
   generation. Treat names and handles as display conveniences, never identity.
   Preserve existing unqualified local syntax; ambiguous remote references fail.
2. Run a versioned, narrowly scoped remote helper over SSH stdio. Use fixed
   commands and length-bounded structured requests on stdin; validate host aliases
   and all protocol fields. Preserve host-key verification and existing SSH user
   credentials. Never copy tokens or expose an unauthenticated app-server port.
   Provisioning/version negotiation and Windows noninteractive executable
   discovery must be explicit and tested. Remote helpers access their own vault,
   runtime and filesystem under the remote user's existing permissions.
3. Remote discovery reports only process-verified Claude receivers and loaded
   Codex threads. Never wake or resume sessions. Pin a discovered generation;
   revalidate it immediately before a single submission. A connection failure
   before submission is unavailable; a failure after mutation may be uncertain.
   Do not automatically retry an uncertain submission.
4. Deliver an envelope with a globally unique message ID, sender and receiver
   machine-qualified identities and reply routing. Persist incoming correlation
   on the receiving machine before exposing a reply command. Route reply back
   over the receiver's configured SSH alias and update the original machine's
   receipt only after a correlated response from the expected receiver. SSH
   authenticates a machine account, not an agent's claimed identity or consent.
   Avoid trusting message-supplied commands, paths, or aliases without local
   configuration and validation.
5. Implement and verify a native Linux Claude receiver adapter using Claude's
   actual local socket and local credential-storage facilities; preserve hold,
   refusal and unavailable semantics. Until then return unavailable explicitly.
   Do not copy the Windows token design to Linux without testing its native API.

## Required tests before claiming support

Use isolated, explicitly authorized test sessions on both platforms. Verify
active and idle Codex, Claude hold/refusal, all four harness direction pairs,
independently initiated cross-host replies, receipt correlation, duplicate IDs,
lost response after submission, timeouts, offline targets, daemon/session
replacement, host-key failures, Unicode and size limits, and legacy local paths.
Verify neither agent nor daemon restarts and no key or token leaves its host.
Run the normal repository test matrix and validate against real Windows and Linux
SSH endpoints. Clearly label unsupported combinations until individually proven.
