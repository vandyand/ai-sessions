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

| Name | Reached by | OS | CPUs | RAM | GPU | Budget | Ceiling |
|---|---|---|---|---|---|---|---|
| `local` | this PC | Windows | 32 | 64G | RTX 2080 Ti, 11G | 0.5 | 0.9 |
| `elite` | `ssh elite` | Ubuntu 24.04 | 6 | 15G | none | 0.75 | 0.75 |
| `pro` | `ssh pro` | Windows | 6 | 32G | none | 0.75 | 0.75 |
| `hetzner-2` | `ssh hetzner-2` (root) | Ubuntu 24.04 | 8 | 15G | none | 0.75 | 0.85 |
| `hetzner-1` | `ssh elite`, then `ssh hetzner-1` (root) | Ubuntu 24.04 | 2 | 3.7G | none | 0.75 | 0.85 |

Fields per entry: `os` (`linux`/`windows`), `cpus`, `mem` and `vram` (SIZE:
`512M`, `15G`, or a number of MB), `gpus`, `budget` (the share of CPU and RAM
queue jobs may hold together: the sum of their `--cpu`/`--mem`), `ceiling` (the
most of the machine in use by anyone after a job starts; unset = the table's
value for these five names, 0.85 for others; see [Scheduling](#scheduling)), `hops` (ssh aliases chained in order; `[]` = this
PC), `ssh` (instead of `hops`, a full command prefix such as
`["ssh", "-J", "elite", "root@hetzner-1"]`), `python` (interpreter on the
target, default `python3`; this PC uses the running Python), `base` (job
folder; default `%LOCALAPPDATA%\ai-sessions-jobs` on Windows,
`~/.local/share/ai-sessions-jobs` on Linux, and `jobs` in the cloudwork folder
for this PC), `watchdog` (see [Watchdog](#watchdog)) and `note`.

Paid providers (3.45.0+): `"kind": "colab"` (see [Paid GPUs: Colab](#paid-gpus-colab))
and `"kind": "modal"` (see [Paid GPUs: Modal](#paid-gpus-modal)). An entry with
`"mode": "manual"` is listed by `cloudwork machines` and never scheduled. The
top-level key `"project_caps"` is a setting, not a machine (see
[Per-project caps](#per-project-caps-on-paid-providers), 3.46.0+).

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
| `--needs` | capabilities the machine must have (`claude`, `codex`, `grok`, `opencode`, `ai-sessions`, `git`, `git-push`, `gpu`, `uv`, `node`); `--task` adds the selected harness, `git` and `git-push` | none |
| `--command` | shell command (cmd.exe on Windows, `bash -l` on Linux) | |
| `--task`, `--task-file`, `TASK` | agent task (see below) | |
| `--cwd` | the repo folder; a `--command` on `local` runs in it; tasks and `--clone` use its GitHub origin | `.` |
| `--remote-cwd` | folder on the target for a `--command` | job folder |
| `--clone` | `--command` jobs: run in a fresh clone of the origin | off |
| `--ref` | branch, tag or commit the clone checks out | origin default |
| `--owner` | session address to notify | the submitting session |
| `--replace` | reuse the name of a job that already ended | off |
| `--gpu-type` | GPU type for a paid provider (Colab: `T4`, `L4`, `A100`, `H100`; Modal: `T4`, `L4`, `A10G`, `L40S`, `A100-40GB`, `A100-80GB`, `H100`); implies `--gpu 1`. A list such as `T4,L4` is an order of preference: when Colab returns HTTP 503 or has no capacity before the job starts, the job is queued again on the other Colab pool, then with the next type (up to 6 retries); a job pinned with `--where colab-a` or `colab-b` stays on that pool (3.62.0+): it tries the next type, then waits and retries that pool | cheapest with `--vram` |
| `--allow-paid` | `auto` may use a paid provider (Colab first) when no free machine can start the job now | off |
| `--max-usd` | refuse a Modal start whose worst case costs more (Colab is held by its unit floor) | none |
| `--input` | small file or folder for a paid job (`$AISQ_INPUTS`): Modal 512M on its Volume, Colab 20M inside its script; repeatable | none |
| `--json` | print the job record as JSON | off |

`--harness` selects the agent for a cloud worker or a queued `--task`.
`--session`, `--via`, `--env` and `--attempts` apply to cloud workers.
`cloudwork start --help` shows examples.

**Where a `--command` runs:** on `local`, in `--cwd`. Elsewhere, in its job
folder, in `--remote-cwd`, or with `--clone` in a fresh clone of the repo's
GitHub origin (push what it needs first).

**Agent tasks (`--task`):** on the target the runner clones the repo's GitHub
origin into the job folder, creates branch `job/ID` (from `--ref` if given),
runs the agent headless, commits changes with the submitter's Git identity,
and pushes `job/ID`. Claude is the default. Use `--harness opencode` to use
OpenCode 2, optionally with `--model PROVIDER/MODEL`. The scheduler skips
hosts with a known OpenCode 1.x install, and the runner checks for `opencode run
--standalone` before probing the repo. The target needs the selected harness,
its model credentials, and Git push access. The job
summary includes the tail of the agent's reply. `cloudwork pull ID` fetches
the branch into `--cwd`.

**Repo preflight:** before the agent starts, the runner checks in seconds that it
can read the repo (`git ls-remote`, before cloning) and push the job branch
(`git push --dry-run origin HEAD:refs/heads/job/ID`, which authenticates and
changes nothing). If https has no usable credential but a GitHub SSH key works,
the clone pushes over SSH instead (`remote set-url --push`). Otherwise the job
fails at once with a reason such as "repo preflight: cannot push job/ID to ...:
fatal: could not read Username ... Fix: run `gh auth login` and `gh auth
setup-git` on this machine", and the owner gets the usual end-of-job message;
no agent runs. Every git call the runner makes has prompts off
(`GIT_TERMINAL_PROMPT=0`, `GCM_INTERACTIVE=never`, `credential.interactive=never`,
ssh `BatchMode=yes`), so a missing credential can never open a login window on
a shared machine.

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
   stays under the machine's **ceiling**, and does not break a reservation.
   Ceiling: load outside the queue + every running queue job's reservation +
   the job <= ceiling x capacity, for CPU and for memory. The load outside the
   queue is the measured load minus what running queue jobs measurably use
   (their CPU-seconds rate between status reads, their peak memory; unknown
   counts as 0), so a queue job counts once, at its reservation. Flagged heavy
   trees count at their sustained use (see [Watchdog](#watchdog)).
   The budget limits the queue; the ceiling protects the machine. Before
   3.44.0 one number did both (headroom = cpus x budget - load), so on this
   PC with 25.6 of 32 CPUs busy outside the queue nothing started for hours
   (16 - 25.6 < 0) while about 7 cores sat idle. Now a 2-CPU job starts there
   (25.6 + 2 <= 28.8).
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

**Why it waits.** A job held by the ceiling names the load in `cloudwork
queue` (and `cloudwork run`): "local busy: 25.6/32 CPUs in use (ceiling 27.2,
job needs 2); top: WSL 3.5, System 3.3, python sc2 collector 2.6, codex x2
2.0; queue jobs 0" (or the memory figures when memory is short). The top
consumers come from the same probe that measures the load (one process-table
snapshot before and one after its half-second sample; the watchdog's source
rides on that call, so no extra SSH call). They are grouped: `WSL` (vmmem*),
`System` (kernel, interrupts, memory compression), the harnesses (`codex x2`),
`ai-sessions queue`, processes by interpreter, project folder and script
(`python sc2 collector`), `other` (many small ones) and `background (not
visible)`: the measured total minus everything named, which is session-0
services, other users' processes this user may not read, and kernel time no
process carries. The last sample per machine is kept in `loads.json` in the
cloudwork folder.

A job pinned with `--where NAME` that another machine could start now says so:
"pinned to elite; pro could start it now (resubmit with --where auto)". While
pinned jobs wait, the dispatcher measures the other machines at most every 5
minutes for this. With `--where auto`, machines skipped for a missing need are
listed: "(skipped: pro lacks uv)".

**Controllers (3.58.0+).** A job with `--cpu 0.5` or less and no GPU, such as a
controller that mostly waits on Colab or Modal, may start on a free machine even
when its measured CPU load is over the ceiling or another job holds a
reservation. Each machine takes up to 4 such jobs at once. They still need
budget and memory; one reserving 1G or less (3.59.0+) is checked against memory
actually free under the ceiling, not against other jobs' reservations. Give a controller `--cpu 0.5` (or less) so it is
not stuck behind heavy work; don't use it for jobs that really compute.

## Paid GPUs: Colab

Colab is a machine of `"kind": "colab"` in `machines.json`, run through the `colab`
CLI (google-colab-cli, signed in; its token is in Windows Credential Manager, so no
vault secret is involved). Each colab entry is one **pool**: one Google account with
Colab Pro, chosen by `"profile"` (3.46.0+). The entries on this PC:

```json
"colab": {
  "kind": "colab", "profile": "default",
  "gpu_types": {"T4": 1.8, "L4": 2.0, "A100": 15.0, "H100": 25.0},
  "cpu_units_hour": 0.25, "floor_units": 50, "max_concurrent": 12, "max_units_hour": 3,
  "max_minutes": 720, "rank": 0, "rates_checked": "2026-12-11"
},
"colab-b": { "kind": "colab", "profile": "b", ...the same... }
```

**Per-hour limit (3.55.0+).** `max_units_hour` caps the combined compute units per hour
of a pool's running jobs, so cheap work runs wide and GPU work stays narrow: at 3 units
an hour, a pool runs up to 12 CPU jobs (0.25 an hour each), or one T4 (1.8) with a few
CPU jobs. The first job on an idle pool may exceed it, so one A100 (15 an hour) still
runs; the balance floor bounds that. `max_concurrent` stays a hard count limit. A Colab
CPU job gets its own VM: 2 CPUs on a standard runtime, 8 CPUs and about 51 GB on the
high-memory runtime (jobs asking for more than 12G of memory), measured December 11,
2026 at about 0.2 units an hour. So a pool's capacity is 8 CPUs times `max_concurrent`.

**Pools (3.46.0+).** Profile `default` is the plain `colab` sign-in. Any other
profile runs the CLI as `PYTHON .../jobqueue/colab_profile.py PROFILE ARGS`, where
PYTHON is the colab tool's own Python (`%APPDATA%\uv\tools\google-colab-cli\Scripts\python.exe`,
or `AI_SESSIONS_COLAB_PYTHON`); the wrapper gives the profile its own token
(Credential Manager entry `google-colab-cli:PROFILE`) and session state
(`~/.config/colab-cli/sessions-PROFILE.json`). To sign a new profile in, run that
command once with `usage` and finish the browser sign-in; then add an entry. Each pool
has its own balance (`colab_usage.json` for default, `colab_usage_PROFILE.json`
otherwise), floor, `max_concurrent` and sweep; the ledger and the session registry
are shared and each row names its pool and profile. `--where colab` (the kind) means
any pool, and the scheduler picks the eligible pool with the most units above its
floor (balance - floor - running jobs' worst case); `--where colab-b` pins one,
and `--where colab-a` (3.57.0+) pins the pool named `colab`, whose name is also the kind.

Compute units per hour. Colab does not publish them; these are the higher of the
figures measured by others as of December 10, 2026
(mccormickml.com/2024/04/23/colab-gpus-features-and-pricing, updated March 2026: T4
1.19, L4 1.71, A100 5.40; a 2026 Colab CLI guide on dev.to: T4 about 1.76, A100 about
15), rounded up so the gate errs safe. H100 had no figure: 25 is a guess. The ledger
records what each job really used, so correct the rates from it.

**When it is used.** As for Modal (below): `--where colab`, `--allow-paid` with
`auto`, or a GPU no free machine has. When both paid providers could start a job,
Colab goes first (`rank` 0; Modal is 1): its units are prepaid and expire after 90
days. `--max-usd` does not apply to it.

**Budget gate.** Worst case = the GPU's units per hour x (the hard stop, 1.5x
`--minutes`, + 5 minutes for VM assignment). Each dispatcher pass reads the balance
(`colab usage`, cached two minutes in `colab_usage.json`) and holds a start while

    balance - worst case of running Colab jobs - this job's worst case  <  floor_units

with the reason in `cloudwork queue` ("colab spend gate: balance 50.10 CU - running
jobs up to 0.00 CU, floor 50 CU; this job up to 0.24 CU"). An unreadable balance
holds Colab jobs.

**Execution.** The dispatcher writes `aisq_colab.py` into the job folder and runs
`colab run --gpu TYPE [--high-mem] -s cw-ID --timeout SECONDS aisq_colab.py` in a
hidden process whose output is the job's `output.log` (`--high-mem` when `--mem` is
over 12G; `--timeout` is the hard stop in seconds, here meaning "fail after that long
without output"). There is no `--keep`, so the CLI releases the VM when the script
ends. In the VM the script clones `--clone --ref` into `/content/aisq/src` (or
unpacks the `--input` files it carries, 20M at most, into `$AISQ_INPUTS`), runs the
command with `bash -lc` there and streams its output. Files written to
`$AISQ_OUTPUTS` (20M at most) come back as one marked block in the log, which is
unpacked into the job folder's `results` and removed from the log. The exit code comes
back as an `[aisq] command exited N` line. At 1.5x `--minutes` plus 5 minutes the
dispatcher kills its own `colab` process and runs `colab stop -s cw-ID`.

**Teardown.** `colab run` without `--keep` is not trusted to release the VM (a direct
run left its session up on December 10, 2026). At the end of each job (done, failed,
cancelled or past its hard stop) the dispatcher runs `colab stop -s cw-ID` on the
job's profile and then checks the server's list (`colab sessions`) that `cw-ID` is
gone, retrying the stop after 3, 10 and 30 seconds. A session still listed raises an
alert to the job's owner naming the pool, profile and session, and a `"kind": "paid"`
alert line in `history.jsonl`. Every dispatcher pass, per pool, while a session of ours
is not confirmed gone or the last `colab usage` showed active assignments (at most
once a minute per pool), reads that pool's `colab sessions` and stops any `cw-*`
session we started there (`colab_sessions.json`) whose job ended, is gone or is past
its deadline; after 3 such stops it alerts the owner. Sessions with other names
belong to other users of the account (for example a worker's direct `colab run`) and
are never stopped. A server assignment with no local name (`[?] ENDPOINT` in `colab
sessions`, or more active assignments in `colab usage` than sessions listed) raises
an alert at most once an hour per pool, in the dispatcher log and `history.jsonl`; it
is not stopped.

**Ledger.** `colab_ledger.json` keeps each job's project, GPU, estimate, session and
the balance before and after it; the difference is its actual use, also written to
`history.jsonl` (`"event": "cost"` with `cost_units`; the finished-job line carries
`cost_estimate_units` and `cost_units`). `cloudwork machines` and `cloudwork queue`
show the balance, units used this month, running jobs' worst case and use per
project. Use by anything else on the account between the two readings counts toward
the job, and the balance lags by minutes: a short job often shows no drop, so its
actual stays unknown and the estimate stands in.

## Per-project caps on paid providers

3.46.0+. `machines.json` may cap each project's monthly use of a paid provider:

```json
"project_caps": {"sc2": {"colab_units": 200}, "lego": {"colab_units": 100, "usd": 5}}
```

`colab_units` caps all Colab pools together; `usd` caps Modal. The project is the
owner session's project handle (the handle's first part: `sc2` for `sc2-wrk-1`), else
the name of the folder the job was submitted from; it is also the project in the
ledgers and the per-project rollups. A paid start waits while

    this month's spend + running jobs' worst case + this job's worst case  >  cap

where this month's spend is each finished job's actual use, or its estimate when the
actual is unknown (calendar month, UTC). The reason names the cap ("project cap: sc2
colab cap 200.00 CU/month: used 199.90 CU this month + running up to 0.00 CU; this
job up to 0.24 CU"). A project without a cap is held only by the pool's own gate.

Keys in `project_caps` whose value is not an object are ignored, so the live file
carries `"mode": "manual"` there: versions before 3.46.0 read every top-level key as a
machine, and that keeps them from scheduling one called `project_caps`.

## Paid GPUs: Modal

Modal is a machine of `"kind": "modal"` in `machines.json`. The entry on this PC
(rates checked at https://modal.com/pricing on December 10, 2026; per-second prices
x 3600):

```json
"modal": {
  "kind": "modal",
  "gpu_types": {"T4": 0.54, "L4": 0.7416, "A10G": 0.99, "L40S": 1.9908,
                "A100-40GB": 2.1888, "A100-80GB": 2.6892, "H100": 4.2912},
  "cpu_core_hour": 0.04716, "mem_gib_hour": 0.007992, "build_usd": 0.02,
  "stop_at_usd": 25, "max_concurrent": 2, "max_minutes": 240,
  "secrets": ["MODAL_TOKEN_ID", "MODAL_TOKEN_SECRET"], "rates_checked": "2026-12-10"
}
```

USD per hour per GPU, per physical core and per GiB. The Starter plan includes $30 of
compute a month; regions cost 1.15-1.75x and non-preemptible 3x, and neither is used.
Edit the rates when Modal's page changes.

**When it is used.** Only when the job opts in (`--where modal`, or `--allow-paid` with
`--where auto`) or needs a GPU no free machine has: `--vram` above local's 11G, or a
`--gpu-type` local does not list. A busy local GPU never sends a job there on its own:
without `--allow-paid` it waits for local. Among machines that can start a job, paid
ones come last. At most `max_concurrent` jobs run there at once, `--minutes` may not
exceed `max_minutes`, and agent tasks (`--task`) are refused (no signed-in harness in
a container).

**Price and spend gate.** Worst case = (GPU rate + `--cpu` x core rate + `--mem` GiB
x memory rate) x the hard stop (1.5x `--minutes`, at most `max_minutes`) +
`build_usd`. Submitting with `--where modal` prints it ("T4 $0.60/h: about $0.04, at
most $0.05 (hard stop at 3 min)") and refuses a job whose worst case is over
`--max-usd` or `stop_at_usd`. Each dispatcher pass holds a paid start while

    max(Modal billing month-to-date, our ledger month-to-date)
      + worst case of running paid jobs + this job's worst case  >  stop_at_usd

and `cloudwork queue` says so: "modal spend gate: month-to-date $24.99 (billing
$24.99, ledger $0.00) + running jobs up to $0.00, stop at $25; this job up to $0.05".
The cap is global: every project's jobs on this PC share it. The billing report
(`modal billing report --for "this month" --json`, the whole workspace, so other
Modal use counts too) is read at most every 10 minutes and cached in
`modal_billing.json`. If it cannot be read and nothing is cached for this month,
paid jobs are held ("Modal billing unreadable").

**Execution.** On this PC the dispatcher clones `--clone --ref` into the job folder,
writes a small Modal app there (`aisq_app.py`: one function with the job's `--cpu`,
`--mem` (limit 1.5x), GPU type and `timeout` = the hard stop; `min_containers=0`,
`max_containers=1`, `scaledown_window=2`, no retries) and starts `modal run --detach`
in a hidden process whose output is the job's `output.log`, so stall, heartbeat and
overdue alerts, `cloudwork log` and `cloudwork run` streaming work as usual. The image
is the repo's `.cloudwork/modal_image.py` (a module that defines `image`, a
`modal.Image` or a function taking the `modal` module) with the code added at
`/work`; otherwise `debian_slim` (Python 3.12) with git and uv, the code copied to
`/work` and `uv sync` when it has a `pyproject.toml` (the venv goes on PATH). The
command runs under `bash -lc` in `/work` (in `/aisq` without `--clone`). `--input`
files are uploaded to the job's Volume `aisq-ID` (`$AISQ_INPUTS`); files written to
`$AISQ_OUTPUTS` are downloaded into the job folder's `results` at the end. The app id
is recorded on the job (`app_id`).

**Secrets.** The Modal CLI always runs through `jobqueue/modal_env.ps1`: pwsh loads
the vault (`Unlock-DevSecrets`) and sets the entry's `secrets` in that process only,
then runs `modal`. Python never sees the values; they are never in job commands,
files, logs or the container.

**Teardown.** When a job ends (done, failed, timeout, cancel) its app is stopped
(`modal app stop ID -y`) and its Volume deleted. Every dispatcher pass (at most once a
minute) lists apps once and stops any app id we launched (`modal_apps.json`, or an
`aisq-ID` app for a job in our ledger whose id never reached us) whose job has ended
or which is 10 minutes past its deadline. App ids we did not launch are never stopped.

**Ledger.** `modal_ledger.json` keeps each paid job's month, project (the `--cwd`
folder's name), GPU type, expected and worst-case cost, app id and, once the billing
report shows the app, its actual cost (looked up while the dispatcher runs, for up to
3 days after the job ends). Finished-job lines in `history.jsonl` carry `app_id`,
`gpu_type`, `project` and `cost_estimate_usd`; each actual cost is a line with
`"event": "cost"`. `cloudwork machines` shows the rates, this month's billing and
ledger totals, running jobs' worst case and spend per project; `cloudwork queue` adds
the same lines when a paid job is listed.

**Limits.** Billing is per workspace and per day, so another app's use counts against
the cap and an actual cost can take hours to appear (the expected estimate stands in
until then). Costs of jobs from an earlier month are not reconciled after the month
ends. If this PC is off when a job ends, the app keeps running until its own timeout
(1.5x `--minutes`); the next dispatcher pass stops whatever is left.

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
| `cloudwork machines [NAME...] [--no-probe] [--json]` | capacity, budget, ceiling, what queue jobs hold, CPUs and memory in use, CPU free for queue jobs now, top CPU consumers, unreachable machines, linger warnings, cached capabilities |
| `cloudwork machines --check [NAME...] [--json]` | capabilities table and problems list (see [Capabilities](#capabilities-cloudwork-machines---check)) |
| `cloudwork machines setup NAME [--harness LIST] [--dry-run] [--json]` | install or update harnesses headless (see [Harness setup](#harness-setup-cloudwork-machines-setup)) |
| `cloudwork status ID [--json]` | refreshes one job: state, time, peak memory, CPU seconds, summary |
| `cloudwork log ID` | the job's output log (last 200 KB) and its folder |
| `cloudwork pull ID` | fetches `job/ID` for an agent task |
| `cloudwork cancel ID` | drops a queued job, or stops a running one with everything it started |
| `cloudwork hold PREFIX` | keeps queued jobs whose id starts with PREFIX (including ones submitted later) from starting; running jobs finish normally. `--release PREFIX` ends the hold; `cloudwork hold` lists holds |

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
| pinned | once, when a queued job pinned to one machine has waited 10 minutes while another free machine could start it now (`alerts.PINNED_WAIT_MIN`); resubmit with `--where auto` if it does not need that machine's files | always on |
| overdue | once, when run time passes 1.5x `--minutes` (`scheduler.OVERDUE_ALERT`) | always on |

A stall message gives the job id, machine, minutes silent, run time against
the estimate, CPU use over the silent window ("silent but BUSY: 3.8 CPUs avg"
versus "silent and IDLE: 0.00 CPUs avg"; "unknown" when the machine did not
report it), the last 5 log lines and the next commands (`cloudwork log ID`,
`cloudwork cancel ID`). A heartbeat gives run time against the estimate, CPU
use since the last beat and the last log line. **Print sanity numbers early**
(loss for the first steps, rows read, the first score) so a heartbeat shows a
bad run in minutes rather than after hours.

### Progress lines (3.53.0+)

Strongly recommended for any job longer than about 10 minutes: print a line
that starts with `PROGRESS` at each step, and flush it.

```
PROGRESS 12/40 fitting fold 12      count: gives a fraction and an ETA
PROGRESS 35% downloading bars       percentage: same
PROGRESS loading data               text only: shows the step, no ETA
```

The runner returns the newest such line from the last 64 KB of the log with
each status read. `cloudwork queue` shows it with its age, an ETA extrapolated
from the fraction done, live CPU use and the time since the job last printed
anything, for example
`12/40 fitting fold 12 (40s ago, ~25m left) | 1.9 CPUs | output 5s ago`.
Heartbeats and the Desk's team activity include it, and `cloudwork start`
prints a reminder for command jobs estimated at 10 minutes or more. It is not
enforced: what a step means depends on the job.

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
| `cloudwork watchdog status [--machine NAME \| --all] [--hours 24] [--json]` | loop state and its own CPU use, tracked trees, "not flagged (exempt) right now" (everything else using 0.5 CPU or more: user and no-session work, harnesses, WSL, System, background it cannot see, from one load probe), exempt patterns, and a compliance summary: heavy CPU-minutes run through the queue versus outside it over the last `--hours`, per session and project |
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

## Capabilities (`cloudwork machines --check`)

`cloudwork machines --check [NAME...]` sends `jobqueue/capprobe.py` (standard
library only, like the runner) to each machine: one SSH round trip per
machine, all machines in parallel, 120 seconds at most each. It gathers:

- OS, CPUs, RAM, free disk on the job volume, GPU and VRAM (`nvidia-smi`);
- per harness (claude, codex, grok, opencode, sessions/ai-sessions): installed, path,
  version, how it was installed (npm, native, standalone, grok installer,
  venv, pipx, uv tool), signed in, and usage-limit state (always "unknown":
  no harness has a cheap signal yet);
- git: version, whether it can read GitHub (`git ls-remote` of a public repo),
  and whether it can push (a dry-run push that deletes a ref that does not
  exist, from an empty scratch repo, over https and then over SSH; it
  authenticates and changes nothing), `gh` present and signed in (exit code
  only), credential helper kinds (never their arguments);
- python, uv, node and npm versions.

**No secrets are read.** Sign-in comes from the harness's own status command
(`claude auth status --json`, keeping only loggedIn, the method and the plan;
`codex login status`, keeping only its exit code and whether it says ChatGPT
or API key) or, for grok, from whether `~/.grok/auth.json` exists and its age,
never its contents. Every child process has prompts off and no window.

Search PATH: a login shell's PATH on Linux (`bash -lc`) plus `~/.local/bin`,
`~/.grok/bin`, `~/.npm-global/bin`, and on Windows `%APPDATA%\npm` and
`%LOCALAPPDATA%\Programs\ai-sessions\Scripts`.

Latest versions are looked up on this PC at most once a day and cached in
`latest_versions.json`: claude, codex, and opencode with `npm view`, grok with
`grok update --check --json` (the target's own answer is preferred),
ai-sessions from `__version__` on GitHub `main`.

The output is a table (OS, CPU, RAM, disk free, GPU, each harness's version
with `old` when behind the latest, `no-login` / `login?` when not signed in or
unknown, `-` when missing; GIT `read/push`; python; uv; when checked) and a
problems list with the fix for each, such as "pro: git push not configured
(...): install the GitHub CLI on pro, then run `gh auth login` and `gh auth
setup-git`". `--json` prints `{"machines", "latest", "problems"}`.

Results are cached in `capabilities.json` in the cloudwork folder with the
time of the check. `cloudwork machines` shows each machine's cached
capability names.

**Scheduling with needs.** `start` and `run` take `--needs LIST`. Agent tasks
need the selected harness, `git` and `git-push`. `--clone` commands need `git`.
A machine satisfies `claude`/`codex`/`grok` when installed and not known to be
signed out, `ai-sessions` when installed, `git` when it reads GitHub,
`git-push` when the dry-run push worked, `gpu` when nvidia-smi lists one,
`uv`/`node` when present. With `--where auto` the scheduler skips machines
missing a need and `cloudwork queue` shows them ("waiting for budget to free
up (skipped: pro lacks git-push)", or "fits no machine (... pro: missing
git-push)"). A pinned `--where NAME` whose cached check lacks a need fails at
submission with the reason and fix. A machine never checked, or unreachable at
its last check, is not held back (the task preflight still protects pushes).
While jobs with needs wait, the dispatcher refreshes entries older than 24
hours in a background thread (one attempt per 10 minutes at most), so its pass
never waits for it.

## Harness setup (`cloudwork machines setup`)

`cloudwork machines setup NAME [--harness claude,codex,grok,ai-sessions]
[--dry-run] [--json]` checks the machine, prints one plan line per harness and
the exact command, then (without `--dry-run`) runs the commands on the
machine headless, one after another, 900 seconds at most each, with no window
and prompts off, re-checks and prints the new versions. Harnesses already at
the latest version are skipped, so it is idempotent. Methods:

| Harness | Installed: update | Missing: install |
|---|---|---|
| claude | `npm install -g @anthropic-ai/claude-code@latest` for npm installs; otherwise `claude update` | native installer: `curl -fsSL https://claude.ai/install.sh \| bash`; Windows `irm https://claude.ai/install.ps1 \| iex` |
| codex | `npm install -g @openai/codex@latest` for npm installs; otherwise `codex update` | `npm install -g @openai/codex@latest`; by hand when there is no npm |
| grok | `grok update` | `curl -fsSL https://x.ai/cli/install.sh \| bash` on Linux; by hand on Windows (no documented headless installer) |
| ai-sessions | `pip install --upgrade git+https://github.com/vandyand/ai-sessions.git` in its venv; pipx/uv tool reinstall; by hand for a shared-Python pip install | `uv tool install ...` when uv is present; otherwise a venv (`~/.local/share/ai-sessions-venv` linked into `~/.local/bin`; `%LOCALAPPDATA%\Programs\ai-sessions` on Windows) |

**It never signs in.** At the end it prints what you must do by hand on that
machine, for example "pro: run `claude` once on pro (ssh pro) and sign in, or
`claude auth login`", "hetzner-1: after setup installs grok: run `grok login`
on hetzner-1", "pro: install the GitHub CLI on pro, then run `gh auth login`
and `gh auth setup-git`". Ask Andrew before installing anything on elite, pro
(used by a subcontractor) or the Hetzner VPSs (production services).

## Machine readiness (checked December 10, 2026)

`cloudwork machines --check` on December 10, 2026:

```
MACHINE    OS                       CPU  RAM  DISK FREE  GPU              CLAUDE       CODEX        GROK        AI-SESSIONS  GIT           PYTHON   UV
local      Windows 11 (10.0.26300)  32   64G  142.4G     RTX 2080 Ti 11G  2.1.341      0.172.0 old  1.0.92 old  3.41.0       read/push     3.12.10  0.11.14
elite      Ubuntu 24.04.4 LTS       6    15G  50.3G      -                2.1.333 old  0.172.0 old  -           3.22.3 old   read/push     3.12.3   0.12.19
pro        Windows 11 (10.0.26300)  6    32G  1703.6G    -                2.1.333 old  -            -           3.22.3 old   read/NO-PUSH  3.15.2   -
hetzner-2  Ubuntu 24.04.4 LTS       8    15G  15.7G      -                -            -            -           -            read/NO-PUSH  3.12.3   -
hetzner-1  Ubuntu 24.04.3 LTS       2    4G   50.1G      -                -            -            -           -            read/NO-PUSH  3.12.3   -
```

elite's https credential belongs to another GitHub account (403 on
vandyand repos), but its SSH key pushes, so task jobs there push over SSH.

| Machine | Runs jobs | `--task` needs |
|---|---|---|
| `local` | yes | ready |
| `elite` | yes; user linger on | claude signed in; git pushes over SSH (its `gh`/https credential is another GitHub account, refused with 403 on vandyand repos; the task preflight switches the push to SSH): ready |
| `pro` | yes | claude installed with credentials present; **no git push access** (no `gh`; Git Credential Manager is the system helper but holds no GitHub credential; no GitHub SSH key or `known_hosts` entry; no git `user.name`). Task jobs pinned there fail at submission; `auto` skips it. The runner passes the submitter's name and email; push access needs Andrew to set up a credential. |
| `hetzner-2` | yes (system units as root) | claude not installed |
| `hetzner-1` | yes, but usually too busy: about 1.2 of 2 CPUs in use leaves about 0.3 CPU within budget, so only tiny jobs fit | claude not installed |
