# ses onboard: this environment in two screens

Read this first. Each part points to the full source. Read that source when your task touches it.
`ses onboard TOPIC` gives more on one part. Topics: env, rules, sessions, roles, messaging, desk, queue, ledger, types, commands.

## The machines

{gen:machines}

Heavy work goes through the job queue (see below), not straight onto a machine.

## Hard rules (full text: {file:~/AGENTS.md})

- Secrets live in the DevSecrets vault. Never print, paste, commit or write a secret value. {doc:DEV_SECRETS.md}
- Never kill processes by name. Stop only the PIDs you started.
- Background jobs run with no visible window and carry a [gc] expiry tag. {doc:HEADLESS_BACKGROUND_TERMINAL_PROCESSES.md}
- Bulk data: read {doc:BULK_DATA_STORAGE.md} before any collector, download or cache.
- Times shown to Andrew are US Eastern (ET).
- Bias to speed. Ship, then patch. Tie each task to the project's finish line. The rules above still hold.

More: `ses onboard rules`.

## Sessions

Every session has a handle: PROJECT-ROLE-N, such as lego-wrk-2. Roles: sup (supervisor), mgr (manager), wrk (worker), ses (plain session), desk (the Desk conversation).
`ses whoami` shows yours. `ses list PROJECT` shows your team. `sesres` restarts your session in place.
Message a teammate with `ses send HANDLE --message "..."`. Answer with `ses reply MESSAGE_ID --message "..."`.
Team work is approved in advance. Only spending money, deleting data that cannot be recreated, live production, publishing outside the team and credentials need Andrew's own yes. Ask for those through the Desk (`ses desk request`) and keep working. Never open a question dialog.

More: `ses onboard sessions`, `roles`, `messaging`, `desk`.

## Heavy work: the job queue

Run anything heavy through the queue: `cloudwork run --cpu N --mem SIZE --minutes M -- COMMAND`.
Use `--where auto` unless the data or the GPU is only on this PC. Paid GPUs (Colab, Modal) are opt-in.
`cloudwork queue` shows jobs. `cloudwork machines` shows load.

More: `ses onboard queue`.

## Tasks and the ledger

Cuebook is becoming the default ledger and task system. It is being rolled out: see {doc:CUEBOOK_SESSIONS.md}.
Until then, use the project's existing tracker. Do not start a second one.
Work you notice that is out of scope goes in {file:~/agent-tasks/README.md} as a task file.

More: `ses onboard ledger`, `ses onboard types`.
