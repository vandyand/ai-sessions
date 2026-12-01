# SSH messaging

This experimental transport requires the same protocol-capable ai-sessions build
on each machine, an existing SSH alias with batch authentication and verified host
keys, and an independently configured reverse alias for replies. It does not start
or restart daemons, install hooks, alter permissions, or wake unloaded sessions.
Native receiver availability still depends on each host's existing setup.

Create `ssh.json` in the local messaging directory (`AI_SESSIONS_MESSAGING_DIR`,
or the platform's ai-sessions config directory under `messaging`). Example for
Kingjames; replace the helper path with the actual absolute `sessions` executable
on each remote host:

```json
{
  "machine": "kingjames",
  "hosts": {
    "pro": {"alias": "pro", "helper": "C:/absolute/path/to/sessions.exe"},
    "elite": {"alias": "elite", "helper": "/absolute/path/to/sessions"}
  }
}
```

On Pro, define `machine` as `pro`, map `kingjames` to the local
`kingjames-sessions` alias, and configure `elite` separately. Elite likewise
needs its own `pro-sessions` and `kingjames` aliases. The alias selects the
existing SSH config and key; never put keys or credentials in this file. Machine
IDs must agree between machines, but SSH aliases need not. Helper paths must be
absolute, contain no shell metacharacters, and point to the actual
protocol-capable executable. Windows OpenSSH must be configured with a remote
shell that can run that path. If the remote shell is PowerShell and the helper
path contains spaces, set `"shell": "powershell"` on that host entry. No PATH
discovery is assumed for the helper.

If Codex is absent from PATH, the helper also checks compatible managed daemon
releases in the active Codex home. For the Codex RPC executable, a host may add its own
`"codex_rpc_executable": "C:/absolute/path/to/codex.exe"` to its local
configuration. Cross-host commands set `AI_SESSIONS_CODEX_RPC_EXECUTABLE` for
their own process only. No executable path is supplied by a remote request.

If the system SSH client cannot handle redirected input, set the local
`"ssh_executable"` to an absolute path to another OpenSSH client. For example,
Prodesk uses `C:/Program Files/Git/usr/bin/ssh.exe`. The configured client still
uses the machine's existing SSH aliases, keys, and host-key verification.

```text
sessions messaging status
sessions messaging status --local
sessions messaging status --host pro --json
sessions send pro::codex:SESSION_ID --from codex:LOCAL_SESSION_ID --message "hello" --json
sessions reply INCOMING_MESSAGE_ID --from codex:LOCAL_SESSION_ID --message "received" --json
sessions messaging receipt MESSAGE_ID --json
```

By default, status checks this machine and all configured SSH machines in
parallel. Each remote machine is shown separately, including when it cannot be
reached. `--local` limits status to this machine; `--host pro` selects one
configured remote machine. With `--json`, local sessions remain in `receivers`
and remote machine results appear under `hosts`.

Use the remote `endpoint` from discovery after the `pro::` prefix when native
IDs are ambiguous. Discovery includes only receivers the remote native adapters
report as reachable and pins native home and generation. Sending and replying
require a live local sender and a matching remote generation. Messages are
limited to 65,536 UTF-8 bytes. Receipt metadata excludes message text. Incoming
IDs are reserved before delivery, duplicate IDs do not resubmit, and failed or
ambiguous SSH submission returns `uncertain`; inspect the receiver and receipt
before any manual resend. An acknowledgment records a correlated delivered
reply, not proof that either agent completed its work.

SSH authenticates an account, not the claimed session identity or user consent.
Only configure hosts whose account can be trusted to send peer messages. The
protocol does not bind a claimed machine identifier to a particular SSH key.
Cross-host delivery and Linux Claude support require separate live verification.
