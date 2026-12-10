# Compute job queue (`cloudwork start --where`, `cloudwork run`, watchdog)

The job queue runs commands and headless agent tasks on this PC and on SSH
machines, inside a CPU and memory budget per machine, with priorities and
backfill. It extends `cloudwork`: `cloudwork start` without `--where` (or with
`--where cloud`) still starts a Claude or Codex cloud worker exactly as before.

## Machines

Defined in `machines.json` in the cloudwork folder
(`%APPDATA%\ai-sessions\cloudwork` on Windows; `AI_SESSIONS_CLOUDWORK_DIR`
overrides it). The file is written with these defaults the first time it is
needed and is the only source after that: edit it to add, remove or retune a
machine, no code change needed.

| Name | Reached by | OS | CPUs | RAM | GPU | Budget |
|---|---|---|---|---|---|---|
| `local` | this PC | Windows | 32 | 64G | RTX 2080 Ti, 11G | 0.5 |
| `elite` | `ssh elite` | Ubuntu 24.04 | 6 | 15G | none | 0.75 |
| `pro` | `ssh pro` | Windows | 6 | 32G | none | 0.75 |
| `hetzner-2` | `ssh hetzner-2` (root) | Ubuntu 24.04 | 8 | 15G | none | 0.75 |
| `hetzner-1` | `ssh elite`, then `ssh hetzner-1` (root) | Ubuntu 24.04 | 2 | 3.7G | none | 0.75 |

Fields per entry: `os` (`linux`/`windows`), `cpus`, `mem` and `vram` (SIZE:
`512M`, `15G`, or a number of MB), `gpus`, `budget` (the share of CPU and RAM
queue jobs may use together), `hops` (ssh aliases chained in order; `[]` = this
PC), `ssh` (instead of `hops`, a full command prefix such as
`["ssh", "-J", "elite", "root@hetzner-1"]`), `python` (interpreter on the
target, default `python3`; this PC uses the running Python), `base` (job
folder; default `%LOCALAPPDATA%\ai-sessions-jobs` on Windows,
`~/.local/share/ai-sessions-jobs` on Linux, and `jobs` in the cloudwork folder
for this PC), `watchdog` (see [Watchdog](#watchdog)) and `note`.

Targets need only SSH and Python 3.11+: the runner (`jobqueue/runner.py`,
standard library only) is sent over stdin on every call and copied into each
job folder, so ai-sessions versions on the targets do not matter.

## Submitting

```
cloudwork start --where WHERE [--name NAME] [--cpu N] [--mem SIZE] [--minutes M]
                [--gpu 1 --vram SIZE] [--priority 1-10] [--os windows|linux]
                (--command CMD | --task TEXT | --task-file FILE | TASK)
                [--cwd DIR] [--remote-cwd PATH] [--clone] [--ref REF]
                [--owner ADDRESS] [--replace] [--json]
```

| Flag | Meaning | Default |
|---|---|---|
| `--where` | `cloud` = cloud worker (same as leaving it out); `auto` = the machine where the job can start soonest that meets its needs; or a machine name | (cloud) |
| `--name` | job id: lowercase letters, digits, dashes, max 41 | `j-XXXXXX` |
| `--cpu` | CPU estimate in cores (fractions allowed); the job is capped at this | 1 |
| `--mem` | memory estimate, like `512M` or `4G`; the job is stopped above 1.5x this | 512M |
| `--minutes` | run-time estimate; for reservations and backfill only, never a kill | 10 |
| `--gpu` | GPUs needed (0 or 1); only `local` has one | 0 |
| `--vram` | GPU memory needed, like `6G` | 0 |
| `--priority` | 1-10, 10 highest. Sessions may use 1-7; 8-10 are for the user (no session) and supervisor, manager or desk sessions | 5 |
| `--os` | only machines with this OS | any |
| `--command` | shell command (cmd.exe on Windows, `bash -l` on Linux) | |
| `--task`, `--task-file`, `TASK` | agent task (see below) | |
| `--cwd` | the repo folder; a `--command` on `local` runs in it; tasks and `--clone` use its GitHub origin | `.` |
| `--remote-cwd` | folder on the target for a `--command` | job folder |
| `--clone` | `--command` jobs: run in a fresh clone of the origin | off |
| `--ref` | branch, tag or commit the clone checks out | origin default |
| `--owner` | session address to notify | the submitting session |
| `--replace` | reuse the name of a job that already ended | off |
| `--json` | print the job record as JSON | off |

The cloud-worker flags (`--harness`, `--session`, `--via`, `--env`,
`--attempts`) apply only without `--where`. `cloudwork start --help` shows all
of them with examples.

**Where a `--command` runs:** on `local`, in `--cwd`. Elsewhere, in its job
folder, in `--remote-cwd`, or with `--clone` in a fresh clone of the repo's
GitHub origin (push what it needs first).

**Agent tasks (`--task`):** on the target the runner clones the repo's GitHub
origin into the job folder, creates branch `job/ID` (from `--ref` if given),
runs `claude -p --dangerously-skip-permissions "<brief + task>"` headless,
commits any changes (with the submitter's git name and email) and pushes
`job/ID`. The summary is the tail of Claude's reply. `cloudwork pull ID`
fetches the branch into `--cwd`. Claude must be signed in and git must be able
to push on the target (see "Machine readiness").

## Running a command: `cloudwork run`

```
cloudwork run [--cpu N] [--mem SIZE] [--minutes M] [--gpu 1 --vram SIZE]
              [--priority 1-10] [--where local|auto|NAME] [--remote-cwd PATH]
              [--name NAME] [--stall-min MIN] [--heartbeat-min MIN]
              -- COMMAND ARGS...
```

`cloudwork run` behaves like running the command directly, but inside the
queue's limits. It queues the job (owner: the calling session), prints one line
with the reason and ETA if it has to wait, then runs it, streams stdout and
stderr (merged) live, and exits with the command's exit code. Ctrl+C cancels
only the job's own process tree and exits 130. Defaults: `--cpu 2`, `--mem 4G`,
`--minutes 30`, `--where local`.

- **On this PC** the command runs exactly as given, without a shell, in the
  current folder and with the caller's exact environment (PATH, VIRTUAL_ENV,
  CONDA_*, PYTHONPATH, everything). The waiting `cloudwork run` process
  launches the job itself when the dispatcher gives it its turn (the job is
  marked `starting`, and the dispatcher never launches it), so the environment
  passes by process inheritance and is never written to disk. A program given
  as a relative path (`.venv\Scripts\python`) is resolved against the
  current folder, and a bare name against the caller's PATH. A single quoted
  argument containing spaces is run as a shell command line, for pipes.
- **Elsewhere** (`--where auto` or a machine name) it runs in that machine's
  own environment and shell, in the job folder or `--remote-cwd`; the `follow`
  runner op streams the log back over one SSH connection.
- If the waiting `cloudwork run` dies before launching, the dispatcher marks
  the job `lost` after 120 seconds.
- Progress alerts ([below](#progress-alerts-stall-heartbeat-overdue)) apply to
  `cloudwork run` too: the caller is attached, but it is usually an agent whose
  turn may end while the command runs.

## Scheduling

Each pass (every ~30 s, or at once after `start`/`cancel`):

1. Waiting jobs are ordered by effective priority (higher first), then by
   submit time. Effective priority = priority + 1 per 30 minutes waited
   (`AI_SESSIONS_QUEUE_AGING_MINUTES`), capped at 10.
2. A job starts now on a machine when it meets `--where`/`--os`/GPU, fits in
   the machine's free budget (budget minus running queue jobs' estimates),
   fits in the **measured headroom**, and does not break a reservation.
   Measured headroom: CPU = cpus x budget - current load; memory = available -
   total x (1 - budget). Other people's work therefore counts: a busy machine
   starts nothing until its load drops.
3. `auto` picks among machines that can start the job now: CPU-only jobs try
   machines without a GPU first, then the one with the most free budget. GPU
   jobs only ever run on `local`.
4. EASY backfill: the first job that cannot start reserves the machine (where
   it can start soonest) at the earliest time enough budget frees up, from the
   running jobs' start plus estimated minutes; a machine blocked only by load
   is reserved "next". Later jobs may start now only if they finish (by
   estimate) before the reservation, or use only resources the reservation
   leaves spare. Each machine holds one reservation at a time.
5. Jobs past their estimate are not stopped. Reservations treat them as ending
   soon: 25% past the estimate, or a minute from now once that has passed too.

A job that fits no machine at all (too big for every budget, GPU off `local`,
OS mismatch) stays queued with the reason; cancel it and resubmit.

## Enforcement (what protects the machines)

- **Linux:** each job is a transient systemd unit `aisq-ID` with
  `CPUQuota=<cpu x 100>%`, `MemoryMax=<1.5 x mem>`, `MemorySwapMax=0`,
  `OOMPolicy=stop`, `Nice=10`, output appended to `output.log`. A normal user
  gets a `systemd-run --user` unit, which outlives the SSH login only with user
  linger on (`loginctl enable-linger $USER`; elite has it on). Root (the Hetzner
  VPSs) gets a system unit, which needs no linger. Nothing touches other units,
  containers or processes. A unit stopped for memory has `Result=oom-kill` and
  is reported `stopped: exceeded memory`.
- **Windows:** a detached supervisor (`runner.py supervise`, started with
  `CREATE_NO_WINDOW | CREATE_BREAKAWAY_FROM_JOB` so it outlives the SSH
  session) creates a Job Object with a hard CPU rate cap (cpu / cpus of the
  machine), a job memory limit of 1.5 x mem, below-normal priority,
  kill-on-close and no crash dialogs, then starts the job suspended inside it
  with no window. When the job reaches the memory limit the supervisor ends
  the Job Object and records `stopped: exceeded memory`.
- Nothing opens a window anywhere: every child process on Windows gets
  `CREATE_NO_WINDOW`; Linux jobs never touch a desktop session.
- Every finished job records peak memory, CPU seconds and run time. They are
  appended to `history.jsonl` in the cloudwork folder with the estimates, for
  learning better estimates later.

## Watching and controlling

| Command | Does |
|---|---|
| `cloudwork queue [--all] [--owner X] [--json]` | id, owner handle, machine, state, priority (aged), run time vs estimate, ETA or result ("silent 17m" for a stalled job) |
| `cloudwork machines [--no-probe] [--json]` | capacity, budget, what queue jobs hold, measured load and headroom, unreachable machines, linger warnings |
| `cloudwork status ID [--json]` | refreshes one job: state, time, peak memory, CPU seconds, summary |
| `cloudwork log ID` | the job's output log (last 200 KB) and its folder |
| `cloudwork pull ID` | fetches `job/ID` for an agent task |
| `cloudwork cancel ID` | drops a queued job, or stops a running one with everything it started |

States: `queued`, `starting`, `running`, `done` (exit 0), `failed` (non-zero
exit or launch error), `stopped` (exceeded memory), `cancelled`, `lost` (the
machine no longer knows the job, for example after a reboot).

## Progress alerts: stall, heartbeat, overdue

Agents start long jobs and end their turn, so the dispatcher messages the
owner while a job runs, not only when it ends. Run anything longer than about
2 minutes through `cloudwork start` or `cloudwork run`, then take your next
task: you are messaged when it ends, stalls, or at heartbeats.

| Alert | When | Flag (per job, `start` and `run`) |
|---|---|---|
| stall | the job's output log has had no new output for MIN minutes. One message; it re-arms when output resumes | `--stall-min MIN` (default 15; 0 = off) |
| heartbeat | every MIN minutes of run time | `--heartbeat-min MIN` (default 0 = off) |
| overdue | once, when run time passes 1.5x `--minutes` (`scheduler.OVERDUE_ALERT`) | always on |

A stall message gives the job id, machine, minutes silent, run time against
the estimate, CPU use over the silent window ("silent but BUSY: 3.8 CPUs avg"
versus "silent and IDLE: 0.00 CPUs avg"; "unknown" when the machine did not
report it), the last 5 log lines and the next commands (`cloudwork log ID`,
`cloudwork cancel ID`). A heartbeat gives run time against the estimate, CPU
use since the last beat and the last log line. **Print sanity numbers early**
(loss for the first steps, rows read, the first score) so a heartbeat shows a
bad run in minutes rather than after hours.

```
cloudwork start --where local --cpu 4 --mem 8G --minutes 120 --heartbeat-min 20     --stall-min 10 --name ft-v3 --command "python finetune.py --log-every 50"
cloudwork run --cpu 4 --mem 8G --minutes 45 --stall-min 5 --heartbeat-min 15 -- python gate.py
```

How it works, and what it costs: the dispatcher already reads every running
job's status once per pass (about every 30 seconds), with one call per machine.
The runner adds the output log's size and its last 5 lines (one read of at most
4 KB per running job) to that reply, so alerts need no extra SSH call. The
dispatcher notes when the size last changed by its own clock (no clock skew
between machines). CPU use comes from the same status: systemd's
`CPUUsageNSec` on Linux; on Windows the job's supervisor records the Job
Object's CPU time in `status.json` every 5 seconds (jobs launched before 3.41.0
report it only at the end, so their CPU shows as unknown). Silence is measured
at the pass interval, so an alert may come up to one pass late.

`cloudwork queue` and `cloudwork status` show "silent 17m" under ETA / RESULT
for a running job that has been quiet for its stall threshold. Every alert is
kept on the job record (`alerts` in `cloudwork queue --json`, the last 50) and
appended to `history.jsonl` as a line with `"event": "alert"` and `kind`
`stall`, `heartbeat`, `overdue` or `resumed` (output came back after a stall;
recorded, not messaged). Finished-job lines have no `event` field.

Messages go through the same path as the end-of-job notice: `sessions send`
to the owner, hidden, with a 60-second timeout, best effort. Environment
switches: `AI_SESSIONS_QUEUE_NOTIFY=0` sends nothing;
`AI_SESSIONS_QUEUE_NOTIFY_FILE=PATH` is a dry run that appends each message to
PATH as a JSON line instead of sending it; `AI_SESSIONS_QUEUE_ALERT_MINUTE_SECONDS=N`
makes an alert "minute" N seconds (default 60; for tests only).

## Watchdog

The watchdog notices heavy work that bypasses the queue. One hidden,
single-instance loop runs per machine (`.watchdog` in the machine's job
folder: `state.json`, `heavy.jsonl`, `watchdog.log`, `exempt.json`). `cloudwork
start` and `cloudwork run` start it on this PC, and the dispatcher starts it on
remote machines that enable it, at most once every 10 minutes. The loop is a
single standard-library file copied over SSH like the runner (psutil is used
when present; otherwise it reads the Windows process list with one
`NtQuerySystemInformation` call, or `/proc` on Linux).

Every 30 seconds it takes one pass over the process table, groups processes
into trees (an agent session's tree is the harness's child and everything
below it; other trees stop at the desktop, terminal or ssh/systemd boundary),
and flags a tree outside the queue when it averages more than `cpu` CPUs over
`minutes` minutes or holds more than `mem` for `mem_minutes`. For each flagged
tree it:

1. attributes it to a session: allowlisted environment keys of the process
   (`AI_SESSIONS_MESSAGE_FROM`, `CLAUDE_CODE_SESSION_ID`, `CODEX_THREAD_ID`,
   `GROK_SESSION_ID`; no other variable is read or logged), else the harness
   process's current session, then the session's handle. Trees it cannot
   attribute are recorded as "unattributed";
2. sends that session one message (once per tree): "Your process `python
   liq100_resume.py` (PID 38572) has used 8 CPUs for 10 min outside the job
   queue. Heavy work should go through the queue: `cloudwork run --cpu N
   --mem SIZE -- <command>` (see `cloudwork run --help`).";
3. records it (`state.json`, and CPU-minutes per pass in `heavy.jsonl`);
4. counts it in the machine's load: the scheduler holds back the tree's
   sustained CPU above what it uses right now, so a bursty tree does not get
   its idle moments handed to queue jobs.

**Exempt:** work the user started outside any agent session (`exempt_user`,
default true), queue jobs, ai-sessions' own background loops, the agent
harnesses, other users' processes, system services, and patterns
(`cloudwork watchdog exempt PATTERN`: a PID, a substring, or a glob over the
whole command line).

**Settings** (`machines.json`, per machine): `"watchdog": true|false` or an
object with `enabled`, `cpu` (4), `minutes` (5), `mem` ("8G"), `mem_minutes`
(1), `interval` (30 seconds), `exempt` (list), `exempt_user` (true), `notify`
(true). Unset means on for `local` only; the default entry for `local` is
`{"enabled": true, "cap": false}`. Testing overrides:
`AI_SESSIONS_WATCHDOG_{CPU,MINUTES,MEM,MEM_MINUTES,INTERVAL,CAP,CAP_CPU,NOTIFY,EXEMPT_USER}`,
`AI_SESSIONS_WATCHDOG_NO_SEND=1` (dry run: the message is recorded, not
sent) and `AI_SESSIONS_WATCHDOG_ONLY_PIDS=1,2,3` (look only at trees
containing these PIDs).

**EXPERIMENTAL capping** (`"cap": true`, off by default): each flagged tree
is also capped at `cap_cpu` (2) CPUs at below-normal priority. On Windows the
processes join a named Job Object with a hard CPU rate and BREAKAWAY_OK, never
KILL_ON_JOB_CLOSE; on Linux they move into a systemd scope with a CPU quota
(renice as a fallback). Processes the tree starts later join the cap on the
next pass. Nothing is ever killed or paused. `cloudwork watchdog release PID`
lifts the cap and restores normal priority; a released tree is not capped
again.

| Command | Does |
|---|---|
| `cloudwork watchdog status [--machine NAME \| --all] [--hours 24] [--json]` | loop state and its own CPU use, tracked trees, exempt patterns, and a compliance summary: heavy CPU-minutes run through the queue versus outside it over the last `--hours`, per session and project |
| `cloudwork watchdog start` / `stop` | start (or restart on a version change) / stop the loop |
| `cloudwork watchdog exempt PATTERN` / `unexempt PATTERN` | add / remove an exemption; matching tracked trees become exempt |
| `cloudwork watchdog release PID` | lift a cap, or mark a flagged tree released (no longer counted in the load) |

`cloudwork machines` shows each machine's watchdog line and flagged trees.
Cost: about 0.07 CPU-seconds per pass for ~700 processes on this PC, about
0.25% of one core at the 30-second interval.

## Dispatcher

A hidden background loop on this PC (`python -m ai_sessions.jobqueue.dispatcher
--loop`, `CREATE_NO_WINDOW`, single instance by file lock), started by
`cloudwork start --where` and by `cloudwork queue` when jobs wait. It refreshes
running jobs over SSH, measures machines, applies the scheduler's plan, and
messages the owner session (`sessions send`) once when its job ends and with
the [progress alerts](#progress-alerts-stall-heartbeat-overdue)
(`AI_SESSIONS_QUEUE_NOTIFY=0` turns all messages off). It exits after 15 idle minutes
and restarts itself on a version change. Log: `dispatcher.log`; state:
`jobs.json` (file-locked) in the cloudwork folder.

The owner is the submitting session's `harness:session-id` address, so the
Desk's team activity lists queue jobs next to cloud workers, as
"ID (queue job on MACHINE): state".

## Machine readiness (checked December 10, 2026)

| Machine | Runs jobs | `--task` needs |
|---|---|---|
| `local` | yes | ready |
| `elite` | yes; user linger on | claude signed in (credentials present), git pushes over SSH and `gh` as vandyand: ready |
| `pro` | yes | claude installed with credentials present; **no git push access** (no `gh`, no credential helper, no GitHub SSH key or `known_hosts` entry, no git `user.name`). The runner passes the submitter's name and email; push access needs Andrew to set up a credential. |
| `hetzner-2` | yes (system units as root) | claude not installed |
| `hetzner-1` | yes, but usually too busy: about 1.2 of 2 CPUs in use leaves about 0.3 CPU within budget, so only tiny jobs fit | claude not installed |
