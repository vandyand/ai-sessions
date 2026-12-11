# Hard rules

The full text is {file:~/AGENTS.md} and {file:~/.claude/CLAUDE.md}. These are the short form. When they disagree, the full text wins.

## Secrets

Use the DevSecrets vault. Never read a secret into chat, print it, commit it, or write it to a file, log or permanent environment variable.
Load one into the process that needs it, in the same PowerShell command that launches it.
Missing secret: report its name and ask for a secure import. Never make a plaintext fallback.
Read {doc:DEV_SECRETS.md} before touching the vault.

## Process safety

Never kill processes by name (Stop-Process -Name, taskkill /IM, pkill, killall, Get-Process X | Stop-Process).
Find your PID by its command line, then stop only that PID. If you cannot tell whose a process is, leave it and ask.
A hook blocks the by-name commands. Do not work around it.

## Background jobs

No terminal windows for background work. Use tools\hiddenrun\hiddenrun.exe for scheduled tasks, and CREATE_NO_WINDOW / windowsHide for child processes.
Tag every scheduled task or long job with a [gc] project/expiry line.
Read {doc:HEADLESS_BACKGROUND_TERMINAL_PROCESSES.md} and {doc:BACKGROUND_WORK_GC.md} first.

## Bulk data

D: may hold bounded downloads, datasets, caches and finite batch outputs. Never continuous ingestion to D:.
Durable storage is verified Google Drive archives. Keep originals.
Read {doc:BULK_DATA_STORAGE.md} first.

## Times

Every time shown to Andrew is US Eastern, such as "12:20 AM ET". Convert UTC from logs.

## Bias to speed

Fast decisions that get patched beat slow careful ones. Know the finish line and cut work that does not move toward it.
Keep loops to minutes. Batch variants into one run. Do not stop to ask about reversible choices.
None of this loosens the rules above, spend caps, or care with data that cannot be recreated. {doc:MOVE_FAST.md}

## Other pointers

- Computer use (Codex): only when Andrew asks for it in this task.
- HTML for Andrew to review: open it in his default browser.
- Drafted copy for Andrew (posts, cover letters): {doc:LETTER_EDITOR.md}
- OpenSpec: read {doc:OPEN_SPEC.md} before adopting it.
- codeaf (metered coding harness): {doc:CODEAF.md}
