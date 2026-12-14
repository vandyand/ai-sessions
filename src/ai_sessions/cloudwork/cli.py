"""cloudwork: hand work to cloud workers or to the compute job queue, then track it."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
import time
from dataclasses import asdict

from ..jobqueue.scheduler import DEFAULT_PRIORITY
from . import claude_cloud, codex_cloud, routines, store
from .brief import wrap_task
from .logstate import classify, parse_log

NAME = re.compile(r"^[a-z0-9][a-z0-9\-]{0,40}$")
NOTIFY_STATES = {"done", "question", "blocked", "error", "idle", "permission"}


def _text_arg(value: str | None, path: str | None) -> str:
    if path:
        with open(path, encoding="utf-8") as handle:
            return handle.read()
    if not value:
        raise SystemExit("give the text or a file")
    return value


def github_remote(cwd: str, run=subprocess.run) -> str:
    """The checkout's origin as an https GitHub URL, or "" when it is not on GitHub."""
    try:
        result = run(
            ["git", "remote", "get-url", "origin"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    url = (result.stdout or "").strip()
    match = re.match(
        r"^(?:git@github\.com:|https://github\.com/|ssh://git@github\.com/)([\w.\-]+/[\w.\-]+?)(?:\.git)?/?$",
        url,
    )
    return f"https://github.com/{match.group(1)}.git" if match else ""


def cmd_start(args) -> int:
    if args.task_opt and args.task:
        raise SystemExit("give the task once: either --task or the positional TASK")
    args.task = args.task_opt or args.task
    if args.where and args.where != "cloud":
        from ..jobqueue import commands as queue

        if args.name and not NAME.match(args.name):
            raise SystemExit("name must be lowercase letters, digits and dashes (max 41)")
        task = _text_arg(args.task, args.task_file) if (args.task or args.task_file) else ""
        return queue.submit(args, task, github_remote, set(store.load()))
    if args.command:
        raise SystemExit("--command runs only in the job queue; add --where auto (or a machine)")
    if args.harness == "opencode":
        raise SystemExit("OpenCode tasks use the job queue. Add --where local or a machine.")
    if args.model:
        raise SystemExit("--model selects the model for a queued OpenCode task; add --where")
    if not args.harness:
        raise SystemExit(
            "cloud workers need --harness claude or codex (or use --where for the queue)"
        )
    if not args.name:
        raise SystemExit("cloud workers need --name")
    if not NAME.match(args.name):
        raise SystemExit("name must be lowercase letters, digits and dashes (max 41)")
    if args.name in store.load() and not args.replace:
        raise SystemExit(f"worker {args.name!r} exists; pass --replace")
    task = _text_arg(args.task, args.task_file)
    branch = f"cloudwork/{args.name}"
    cwd = os.path.abspath(args.cwd)
    remote = github_remote(cwd)
    brief = wrap_task(task, args.name, branch, remote=remote)
    url = ""
    if args.harness == "claude":
        if args.session:
            # Adopt a run the supervisor started itself with RemoteTrigger run (the official routines API;
            # creating/running routines needs an interactive session's approval, so a headless relay can't).
            if not claude_cloud.SESSION.fullmatch(args.session):
                raise SystemExit(f"not a cloud session id: {args.session!r}")
            claude_cloud.steer(args.session, brief, cwd)
            remote_id, url = args.session, f"https://claude.ai/code/{args.session}"
        elif args.via == "routine":
            if not remote:
                raise SystemExit("--via routine needs a GitHub origin remote")
            remote_id, url = routines.start(brief, remote, cwd)
        else:
            remote_id, url = claude_cloud.start(brief, cwd)
    else:
        if not args.env:
            raise SystemExit("--env is required for codex (`cloudwork envs` lists them)")
        # Best-of-N = N independent threads, each its own worker and branch (name-1, name-2, ...).
        names = (
            [args.name]
            if args.attempts <= 1
            else [f"{args.name}-{i}" for i in range(1, args.attempts + 1)]
        )
        for name in names:
            if name in store.load() and not args.replace:
                raise SystemExit(f"worker {name!r} exists; pass --replace")
        started = []
        for name in names:
            branch = f"cloudwork/{name}"
            thread_id = codex_cloud.start(wrap_task(task, name, branch, remote=remote), args.env)
            worker = store.Worker(
                name=name,
                harness="codex",
                remote_id=thread_id,
                cwd=cwd,
                branch=branch,
                task=task,
                owner=args.owner,
                created=time.time(),
                env=args.env,
                url=f"https://chatgpt.com/codex/cloud/{thread_id}",
            )
            store.save(worker, replace=args.replace)
            started.append(worker)
        for worker in started:
            print(
                json.dumps(asdict(worker))
                if args.json
                else f"started {worker.name}: {worker.remote_id}"
            )
        return 0
    worker = store.Worker(
        name=args.name,
        harness=args.harness,
        remote_id=remote_id,
        cwd=cwd,
        branch=branch,
        task=task,
        owner=args.owner,
        created=time.time(),
        env=args.env,
        url=url,
    )
    store.save(worker, replace=args.replace)
    print(json.dumps(asdict(worker)) if args.json else f"started {args.name}: {remote_id}\n{url}")
    return 0


def refresh(worker: store.Worker) -> store.Worker:
    if worker.harness == "claude":
        state, detail = classify(parse_log(claude_cloud.fetch_log(worker.remote_id, worker.cwd)))
    else:
        state, detail = codex_cloud.status(worker.remote_id)
    return store.update(worker.name, state=state, summary=detail)


def _pick(args) -> list[store.Worker]:
    workers = store.load()
    if getattr(args, "name", None):
        if args.name not in workers:
            raise SystemExit(f"no worker {args.name!r}")
        return [workers[args.name]]
    owner = getattr(args, "owner", None)
    return [w for w in workers.values() if not owner or w.owner == owner]


def _show(workers, as_json: bool) -> None:
    if as_json:
        print(json.dumps([asdict(w) for w in workers], indent=2))
        return
    for w in workers:
        print(f"{w.name:24} {w.harness:6} {w.state:9} {w.branch:28} {w.summary[:80]}")


def cmd_list(args) -> int:
    _show(_pick(args), args.json)
    return 0


def _queue_job(args) -> bool:
    name = getattr(args, "name", None)
    if not name or name in store.load():
        return False
    from ..jobqueue import store as job_store

    return name in job_store.load()


def cmd_status(args) -> int:
    if _queue_job(args):
        from ..jobqueue import commands as queue

        return queue.show_status(args.name, args.json)
    out = []
    for worker in _pick(args):
        try:
            out.append(refresh(worker))
        except Exception as exc:  # keep going across workers
            print(f"{worker.name}: status failed: {exc}", file=sys.stderr)
            out.append(worker)
    _show(out, args.json)
    return 0


def cmd_log(args) -> int:
    if _queue_job(args):
        from ..jobqueue import commands as queue

        return queue.show_log(args.name)
    worker = _pick(args)[0]
    if worker.harness == "claude":
        print(claude_cloud.fetch_log(worker.remote_id, worker.cwd))
    else:
        print(codex_cloud.log(worker.remote_id))
    return 0


def cmd_steer(args) -> int:
    worker = _pick(args)[0]
    message = _text_arg(args.message, args.message_file)
    if worker.harness == "codex":
        codex_cloud.send(worker.remote_id, message)
    else:
        claude_cloud.steer(worker.remote_id, message, worker.cwd)
    store.update(worker.name, state="running", notified_state="")
    print(f"sent to {worker.name}")
    return 0


def cmd_pull(args) -> int:
    if _queue_job(args):
        from ..jobqueue import commands as queue

        return queue.pull(args.name)
    worker = _pick(args)[0]  # both harnesses push cloudwork/<name>; fetch it
    git = shutil.which("git") or "git"
    result = subprocess.run(
        [git, "fetch", "origin", f"{worker.branch}:{worker.branch}"],
        cwd=worker.cwd,
        capture_output=True,
        text=True,
    )
    print((result.stdout + result.stderr).strip() or f"fetched {worker.branch}")
    return result.returncode


def _notify(worker: store.Worker, sender: str) -> None:
    text = (
        f"cloudwork: worker {worker.name} ({worker.harness}) is now {worker.state.upper()}. "
        f"{worker.summary} | branch {worker.branch} | {worker.url} | "
        f"next: cloudwork log {worker.name} / steer / pull"
    )
    sessions = shutil.which("sessions") or "sessions"
    subprocess.run(
        [sessions, "send", worker.owner, "--from", sender, "--message", text],
        capture_output=True,
        text=True,
        timeout=60,
    )


def watch_once(args, refresh_fn=refresh, notify_fn=_notify) -> list[store.Worker]:
    changed = []
    for worker in _pick(args):
        if worker.state in ("done", "error") and worker.notified_state == worker.state:
            continue  # settled; skip the slow fetch
        try:
            worker = refresh_fn(worker)
        except Exception as exc:
            print(f"{worker.name}: status failed: {exc}", file=sys.stderr)
            continue
        if worker.state in NOTIFY_STATES and worker.notified_state != worker.state:
            if worker.owner and not args.no_send:
                notify_fn(worker, args.sender or worker.owner)
            worker = store.update(worker.name, notified_state=worker.state)
            changed.append(worker)
    return changed


def cmd_watch(args) -> int:
    while True:
        changed = watch_once(args)
        if changed:
            _show(changed, args.json)
        if args.once:
            return 0
        time.sleep(args.interval)


def cmd_env_create(args) -> int:
    cwd = os.path.abspath(args.cwd)
    remote = github_remote(cwd)
    if not remote:
        raise SystemExit("this checkout's origin is not on GitHub")
    repo = remote.removeprefix("https://github.com/").removesuffix(".git")
    name = args.name or repo.split("/")[1]
    if any(env.get("name") == name for env in codex_cloud.environments()):
        raise SystemExit(f"an environment named {name!r} already exists (`cloudwork envs`)")
    ref = (
        args.ref
        or subprocess.run(
            ["gh", "api", f"repos/{repo}", "--jq", ".default_branch"],
            capture_output=True,
            text=True,
            timeout=60,
        ).stdout.strip()
    )
    if not ref:
        raise SystemExit("could not read the default branch; pass --ref")
    script = (
        _text_arg(None, args.install_script_file)
        if args.install_script_file
        else codex_cloud.default_install_script(cwd, repo.split("/")[1])
    )
    print(
        json.dumps(
            codex_cloud.create_environment(name, repo, ref, script, args.github_link), indent=2
        )
    )
    return 0


TOP_EPILOG = """\
Two ways to hand off work:
  cloud workers   a Claude or Codex agent in a free cloud VM (start --harness ...);
                  it pushes branch cloudwork/NAME. Never give it secrets.
  job queue       a command or agent task on this PC (local), the EliteDesk (elite),
                  the ProDesk (pro) or the Hetzner VPSs (hetzner-1, hetzner-2),
                  inside a CPU/memory budget per machine (start --where ...), or
                  on Colab or Modal (paid GPUs, opt-in: --where colab|modal or
                  --allow-paid).

Commands by use:
  run              run a command through the queue as if run directly (waits, streams,
                   exits with its code): the way to run heavy work on these machines
  start            start a cloud worker, or queue a job with --where
  queue            the job queue: who, where, state, time used vs estimate, ETA
  machines         queue machines: capacity, load; --check capabilities; setup harnesses
  cancel           cancel a queued or running job
  watchdog         heavy work outside the queue: status, compliance, exemptions
  status/log/pull  state, output and branch of a cloud worker or a queue job
  list             cloud workers from the local store
  steer            follow-up message to a cloud worker
  watch            message owners when cloud workers finish or ask
  envs/env-create  Codex cloud environments

Examples:
  cloudwork run --cpu 8 --mem 16G --minutes 90 -- python research.py --full
  cloudwork start --harness codex --env ENV_ID --name fix-login --task-file brief.md
  cloudwork start --where auto --cpu 2 --mem 4G --minutes 30 --command "python train.py"
  cloudwork queue
  cloudwork machines

`cloudwork COMMAND --help` explains each command. Docs: docs/JOB_QUEUE.md.
"""

START_DESCRIPTION = """\
Start a cloud worker, or queue a job on one of the queue machines.

CLOUD WORKER (no --where, or --where cloud): needs --harness and --name. The task
is wrapped in a standard brief (work on branch cloudwork/NAME from the latest
origin, run tests, end with a CLOUDWORK: DONE/QUESTION/BLOCKED line).

QUEUE JOB (--where auto or a machine name): give an estimate (--cpu, --mem,
--minutes, optional --gpu/--vram) and one of:
  --command "..."   a shell command (cmd.exe on Windows, bash -l on Linux).
                    On this PC it runs in --cwd. Elsewhere it runs in its own
                    job folder, in --remote-cwd, or in a fresh clone (--clone).
  --task "..."      an agent task: on the target, clone this repo's GitHub
                    origin, run Claude headless by default, then commit and
                    push job/ID. Use --harness opencode to run OpenCode and
                    --model PROVIDER/MODEL to choose its model. The selected
                    harness needs configured credentials on the target, and
                    git must be able to fetch and push there.
                    `cloudwork pull ID` fetches the branch.

Scheduling: higher --priority first (1-10, 10 highest), first come first served
among equals. A job that cannot start reserves the earliest time enough budget
frees up (running jobs' start + estimated minutes); later jobs start now only if
they fit and either finish before that reservation (by estimate) or leave the
reserved resources untouched. Every 30 minutes of waiting adds 1 to a job's
priority, up to 10. A job also waits while the machine is busy: everything in
use there (other people's work included) plus queue reservations plus the job
must stay under the machine's ceiling (e.g. 0.9 x 32 = 28.8 CPUs on this PC).
`cloudwork queue` then names the load: "local busy: 25.6/32 CPUs in use (ceiling
27.2, job needs 2); top: WSL 3.5, System 3.3, ...; queue jobs 0". A job pinned
with --where NAME is told when another machine could start it now.

PAID GPUS (Colab, Modal): only when you opt in with --where colab, --where modal or
--allow-paid, or when the job needs a GPU no free machine has (--vram over 11G, or a
--gpu-type local does not have). A busy local GPU never sends work there. When both
could take a job, Colab goes first: its compute units are prepaid and expire.

Colab (--gpu-type T4, L4, A100, H100) runs the command in a fresh Colab VM through
`colab run`; the VM is released when it ends and stopped at 1.5x --minutes. The code
comes from --clone/--ref (cloned in the VM); --input files (20M in all) land in
$AISQ_INPUTS and what the command writes to $AISQ_OUTPUTS (20M) comes back into the
job folder's results. A start waits while the balance minus running jobs' and this
job's worst case (units per hour x the hard stop) would fall below floor_units (50).
The units each job used (balance before - after) go into the ledger.

Modal --gpu-type picks the GPU (T4, L4,
A10G, L40S, A100-40GB, A100-80GB, H100; default: the cheapest with --vram). The job
is priced before it starts: rates x --cpu/--mem/GPU x the hard stop at 1.5x
--minutes, plus a small image-build allowance; --max-usd caps one job, and every
paid start waits while month-to-date spend + running jobs + this one would pass the
provider's stop_at_usd (25 by default; `cloudwork queue` says why). The code comes
from --clone/--ref (cloned on this PC and uploaded; the repo's
.cloudwork/modal_image.py, defining `image`, replaces the default debian_slim + uv
sync image), --input files land in $AISQ_INPUTS and whatever the command writes to
$AISQ_OUTPUTS comes back into the job folder's results. Output streams into the job
log as usual. At the end the Modal app is stopped; the dispatcher also stops any app
of ours that should be dead.

Limits: the OS stops a job that uses more than 1.5x its --mem ("stopped:
exceeded memory"). CPU is capped at --cpu cores. Jobs past their time estimate
are not stopped. Everything runs headless: no windows on any machine.

The queue dispatcher (a hidden background loop on this PC) starts on its own;
the owner (this session) gets a message when the job ends, when its log goes
silent for --stall-min minutes (default 15), every --heartbeat-min minutes if
set, and once when it runs past 1.5x its --minutes estimate. So start long work,
take your next task, and let the messages call you back."""

MACHINES_DESCRIPTION = """\
Show each queue machine: OS, how it is reached, capacity, budget, ceiling, what
running queue jobs hold, and a live load measurement over SSH with the top CPU
consumers.

Two limits per machine (shares of CPUs and RAM, 0-1):
  budget    what queue jobs may hold together (the sum of their --cpu/--mem).
  ceiling   the most of the machine in use, by anyone, after a job starts:
            load outside the queue + queue reservations + the job <= ceiling.
            Defaults: local 0.9, elite and pro 0.75 (someone works at them),
            hetzner-1/2 0.85, others 0.85.
A job starts only within both, so a machine busy with other work still takes queue
jobs while it has idle cores under its ceiling. Each machine shows e.g. '25.6/32 CPUs
in use, 34.0/63.9G memory (ceiling 0.9 = 28.8 CPUs); 3.2 CPU free for queue jobs now
;
top: WSL 3.5, System 3.3, python sc2 collector 2.6, codex x2 2.0'. "background (not
visible)" is CPU this user cannot attribute: session-0 services, other users'
processes and kernel time.

--check gathers capabilities in one SSH round trip per machine, all machines in
parallel: OS, CPUs, RAM, free disk on the job volume, GPU and VRAM, the harnesses
(claude, codex, grok, ai-sessions: installed, version against the latest release,
signed in), git (reads GitHub? can push?) and python/uv versions. It prints a table and
a problems list with the fix for each. Nothing secret is read: sign-in comes from the
harness's own status command or whether its auth file exists; push access from a
dry-run push that changes nothing. Results are cached with the time in
capabilities.json (the dispatcher refreshes entries older than 24 hours); latest
versions are looked up at most once a day.

Scheduling uses the cache: `start --needs claude,git-push` (agent tasks need claude,
git and git-push on their own) keeps a job off machines that lack a need; `--where
auto` skips them (`cloudwork queue` says which and why) and a pinned `--where NAME`
fails at once with the reason. A machine never checked is not held back.

setup NAME installs or updates the harnesses on one machine, headless, with each
harness's standard method (claude: its native installer or `claude update`, npm -g
where it was installed with npm; codex: npm -g or `codex update`; grok: x.ai's
installer or `grok update`; ai-sessions: pip in its venv, or uv tool). Up-to-date
harnesses are skipped. It never signs in: at the end it prints what you must do by
hand on that machine (sign in, `gh auth login`). Use --dry-run first.

Paid providers ("kind": "colab" or "modal") show their rates, the date they were
checked, how many jobs may run at once and this month's use. Colab: the compute-unit
balance (`colab usage`), units the queue used, running jobs' worst case and the floor.
Modal: the spend cap (stop_at_usd), its billing report (read at most every 10
minutes), our own ledger and running jobs' worst case. Both show use per project.
Each colab entry is one pool (one Google account, chosen by its "profile"), with its
own balance, floor and sweep. The top-level "project_caps" key caps a project's
monthly paid use: {"sc2": {"colab_units": 200, "usd": 10}}; the project is the owner
session's project handle (sc2 for sc2-wrk-1). A capped job waits with the reason.
Entries with "mode": "manual" are listed and never scheduled.

Machines are defined in machines.json in the cloudwork folder (written with the
defaults on first use): os, cpus, mem, gpus, vram, budget, ceiling, hops (ssh aliases
to chain; [] = this PC), python, base. Edit it to add or retune a machine."""

MACHINES_EPILOG = """\
Examples:
  cloudwork machines
  cloudwork machines --check
  cloudwork machines --check pro elite --json
  cloudwork machines setup pro --dry-run
  cloudwork machines setup elite --harness claude,ai-sessions
"""

START_EPILOG = """\
Examples:
  # Cloud worker (Codex), three attempts on separate branches
  cloudwork start --harness codex --env ENV_ID --name ui-variant --attempts 3 --task-file brief.md

  # Tiny command anywhere it fits soonest
  cloudwork start --where auto --cpu 1 --mem 256M --minutes 1 --command "python -c \\"print(1)\\""

  # GPU training on this PC, high priority (user or sup/mgr/desk sessions only)
  cloudwork start --where local --gpu 1 --vram 8G --cpu 4 --mem 16G --minutes 90 \\
      --priority 9 --name train-v2 --command "python train.py --epochs 5"

  # Long training: heartbeat every 20 minutes, stall alert after 10 silent minutes
  cloudwork start --where local --cpu 4 --mem 8G --minutes 120 --heartbeat-min 20 \
      --stall-min 10 --name ft-v3 --command "python finetune.py --log-every 50"

  # Agent task on a Linux machine, in a fresh clone of this repo
  cloudwork start --where auto --os linux --cpu 2 --mem 4G --minutes 45 \\
      --task "Fix the flaky test in tests/test_sync.py and run the suite"

  # A command that pushes with git: only machines whose check shows git push access
  cloudwork start --where auto --needs git-push --clone --command "make release-notes"

  # Paid GPU on Modal: an A100 for about 30 minutes, never more than $3
  cloudwork start --where modal --gpu-type A100-40GB --cpu 4 --mem 16G --minutes 30 \
      --max-usd 3 --clone --ref my-branch --command "python train.py --out $AISQ_OUTPUTS"

  # A T4 on Colab (prepaid compute units), outputs back in the job folder's results
  cloudwork start --where colab --gpu-type T4 --minutes 20 --clone       --command "python eval.py --out $AISQ_OUTPUTS"

  # The same, pinned to the second Colab account's pool
  cloudwork start --where colab-b --gpu-type T4 --minutes 5 --command "nvidia-smi"

  # Local GPU, but allowed to use a paid GPU (Colab first) when local cannot take it
  cloudwork start --where auto --gpu 1 --vram 8G --minutes 20 --allow-paid --command "..."
"""


RUN_DESCRIPTION = """\
Run a command through the job queue as if you ran it directly: it waits for room if
needed (one line says why and the ETA), then runs with your output streamed live
and exits with the command's exit code. Ctrl+C cancels it cleanly: only the job's
own processes are ended.

This is the way to run anything heavy (more than a couple of CPUs or several GB, or
long) on these machines. Work started outside the queue is noticed by the watchdog
and reported to the session that started it.

ON THIS PC (--where local, the default) the command runs exactly as given, with no
shell in between, in your current folder and with your exact environment: PATH,
VIRTUAL_ENV, CONDA_*, PYTHONPATH and every other variable. So `cloudwork run --
.venv\\Scripts\\python x.py`, or `python x.py` in an activated venv, behaves the same as
running it directly. Your environment is passed to the job process and is never
written to disk. A single quoted argument with spaces is run as a shell command line
(cmd.exe on Windows, bash on Linux), for pipes and redirection.

ON ANOTHER MACHINE (--where NAME or auto) it runs in that machine's own environment
(its PATH and Python, not yours), in the job's folder there or --remote-cwd, through
its shell. The output streams back over one SSH connection.

ON COLAB OR MODAL (--where colab|modal, paid) it runs in a fresh Linux VM or
container with the GPU from --gpu-type, in its own folder (--input files under
$AISQ_INPUTS, $AISQ_OUTPUTS comes back into the job folder). It is priced first and
held by the provider's budget like `start` (see `cloudwork start --help`), and it is
stopped at 1.5x --minutes.

Limits: the command is capped at --cpu cores and stopped above 1.5x --mem ("stopped:
exceeded memory"). --minutes is an estimate for scheduling, never a time limit
(except on Colab and Modal, where 1.5x --minutes is a hard stop).
stdout and stderr arrive merged, on stdout. Exit codes: the command's own; 130 after
Ctrl+C; 1 when it was stopped or could not start.

Progress messages: the session that runs it also gets a message if the output goes
silent for --stall-min minutes (default 15), every --heartbeat-min minutes if set, and
once past 1.5x --minutes, because an agent's turn may end while it waits."""

RUN_EPILOG = """\
Examples:
  # A research run on this PC, 8 cores and 16G, in the active venv
  cloudwork run --cpu 8 --mem 16G --minutes 120 -- python liq100_resume.py --all

  # A venv's Python by path, from the repo folder
  cloudwork run -- .venv\\Scripts\\python -m pytest -x

  # Wherever it can start soonest, in that machine's environment
  cloudwork run --where auto --cpu 4 --mem 8G -- python3 sweep.py

  # A 45-minute gate: stall alert after 5 silent minutes, a heartbeat every 15
  cloudwork run --cpu 4 --mem 8G --minutes 45 --stall-min 5 --heartbeat-min 15 -- python gate.py

  # A shell command line with a pipe: one quoted argument
  cloudwork run --cpu 1 --mem 1G -- "python report.py | findstr ERROR"

  # A paid T4 on Modal for a minute (worst case under $0.05), streamed like the rest
  cloudwork run --where modal --gpu-type T4 --cpu 1 --mem 1G --minutes 2 --max-usd 0.10       -- nvidia-smi
"""

WATCHDOG_DESCRIPTION = """\
The watchdog notices heavy work that bypasses the job queue. Every ~30 seconds it
takes one pass over the process table and finds process trees not started by the
queue that average more than 4 CPUs over 5 minutes or hold more than 8G of memory.
For each, it finds the agent session that started it, sends that session one message
asking it to use `cloudwork run`, records it, and counts it in the machine's load so
the scheduler sees it. By default it only reports: it never stops, pauses or slows
anything.

Exempt: work the user started outside any agent session, queue jobs, ai-sessions'
own background loops, the agent harnesses, other users' and system processes, and
patterns added with `exempt`.

status shows the tracked trees, then "not flagged (exempt) right now": what else
uses 0.5 CPU or more (user and no-session work, the harnesses, WSL, System, and
background this user cannot see), from one load probe, so a busy machine with
nothing flagged still shows where its CPUs went. Then a compliance summary:
CPU-minutes over the last --hours (24) run through the queue versus outside it, per
session and project.

Settings live in each machine's machines.json entry as "watchdog": true/false or an
object: enabled, cpu (4), minutes (5), mem ("8G"), mem_minutes (1), exempt (a list of
patterns), exempt_user (true), notify (true). Unset means on for this PC only.
EXPERIMENTAL: "cap": true also caps each tree at cap_cpu (2) CPUs without killing it
(Windows Job Object; Linux systemd scope or renice); `release PID` lifts a cap.

The loop starts by itself with `cloudwork start` and `cloudwork run`, runs hidden,
one per machine; its files are in .watchdog in the machine's job folder."""

WATCHDOG_EPILOG = """\
Examples:
  cloudwork watchdog status
  cloudwork watchdog status --hours 72 --json
  cloudwork watchdog exempt "render_video.py"
  cloudwork watchdog unexempt "render_video.py"
  cloudwork watchdog start --machine pro
  cloudwork watchdog release 38572
"""


NEEDS_HELP = (
    "comma-separated capabilities the machine must have, from its last `cloudwork machines "
    "--check`: claude, codex, grok, ai-sessions, opencode (installed), git (reads "
    "GitHub), git-push, gpu, uv, node (default: none). "
    "A task adds its selected harness, git, and git-push. "
    "auto skips machines without them; a pinned --where fails at once"
)


def _wrap(text: str, width: int = 88) -> str:
    """Fill each plain paragraph; leave indented lines (lists, examples) as written."""
    out = []
    for block in text.split("\n\n"):
        if any(line.startswith(" ") for line in block.splitlines()):
            out.append(block)
        else:
            out.append(textwrap.fill(" ".join(block.split()), width))
    return "\n\n".join(out)


def _alert_flags(group) -> None:
    group.add_argument(
        "--stall-min",
        type=float,
        default=15.0,
        metavar="MIN",
        help="message the owner once if the job's log gets no new output for this many "
        "minutes (default 15; 0 = off). The message gives minutes silent, run time vs "
        "estimate, CPU use while silent (silent but busy vs silent and idle), the last 5 log "
        "lines and the next commands; it re-arms when output resumes",
    )
    group.add_argument(
        "--heartbeat-min",
        type=float,
        default=0.0,
        metavar="MIN",
        help="also message the owner every this many minutes with run time vs estimate, CPU "
        "use and the last log line (default 0 = off). Print sanity numbers early (loss for "
        "the first steps, rows read) so a heartbeat shows a bad run",
    )


def _paid_flags(group) -> None:
    group.add_argument(
        "--gpu-type",
        metavar="TYPE",
        help="the GPU type a paid provider should give the job. Colab: T4, L4, A100, H100; "
        "Modal: T4, L4, A10G, L40S, A100-40GB, A100-80GB, H100 (implies --gpu 1; default: "
        "the cheapest with --vram). A list such as T4,L4 is an order of preference: when "
        "Colab cannot allocate one, the job tries the other Colab pool, then the next type",
    )
    group.add_argument(
        "--allow-paid",
        action="store_true",
        help="with --where auto, a paid provider (Colab first, then Modal) may run the job when "
        "no free machine "
        "can start it now. Without it paid providers are used only when pinned with --where "
        "or when no free machine has the GPU the job needs",
    )
    group.add_argument(
        "--max-usd",
        type=float,
        metavar="USD",
        help="refuse a paid start whose worst case (rates x resources x the hard stop at 1.5x "
        "--minutes, plus the image build) costs more than this many dollars on Modal (default: "
        "only its monthly stop_at_usd). Colab is held by its compute-unit floor instead",
    )
    group.add_argument(
        "--input",
        action="append",
        metavar="PATH",
        help="paid providers: a small file or folder (Modal: 512M in all, on the job's "
        "Volume; Colab: 20M, carried in the job's script); the command finds it under "
        "$AISQ_INPUTS. Repeat for more",
    )


def build_parser() -> argparse.ArgumentParser:
    raw = argparse.RawDescriptionHelpFormatter
    parser = argparse.ArgumentParser(
        prog="cloudwork", description=__doc__, epilog=TOP_EPILOG, formatter_class=raw
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def command(name, summary, description, epilog):
        return sub.add_parser(
            name, help=summary, description=_wrap(description), epilog=epilog, formatter_class=raw
        )

    p = command(
        "start",
        "start a cloud worker, or queue a job with --where",
        START_DESCRIPTION,
        START_EPILOG,
    )
    common = p.add_argument_group("both kinds")
    common.add_argument(
        "--name",
        help="worker or job name: lowercase letters, digits and dashes, max 41. Required for "
        "cloud workers (branch cloudwork/NAME); queue jobs default to j-XXXXXX",
    )
    common.add_argument(
        "--cwd",
        default=".",
        help="the repo folder (default: current folder). Cloud workers and agent tasks use its "
        "GitHub origin; a --command job that runs on local runs in it",
    )
    common.add_argument(
        "--owner",
        help="address (harness:session-id) to notify; default for queue jobs: the session "
        "running this command, detected automatically",
    )
    common.add_argument(
        "--replace",
        action="store_true",
        help="overwrite a worker with this name (queue: only a job that already ended)",
    )
    common.add_argument("--json", action="store_true", help="print the new record as JSON")
    common.add_argument(
        "task",
        nargs="?",
        help="the task text (same as --task); for long briefs use --task-file",
    )
    common.add_argument(
        "--task", dest="task_opt", metavar="TEXT", help="the task text for the agent"
    )
    common.add_argument("--task-file", help="read the task text from this file (UTF-8)")

    common.add_argument(
        "--harness",
        choices=("claude", "codex", "opencode"),
        help="cloud worker: claude or codex; queued task: claude (default) or opencode",
    )
    cloud = p.add_argument_group("cloud workers (no --where, or --where cloud)")
    cloud.add_argument(
        "--session",
        help="Claude: adopt a cse_/session_ id from RemoteTrigger run and send it the brief",
    )
    cloud.add_argument(
        "--via",
        choices=("pty", "routine"),
        default="pty",
        help="Claude launch when no --session: pty = pseudo-console (default); routine = "
        "headless routine relay (works only where routine runs are pre-approved)",
    )
    cloud.add_argument("--env", help="Codex cloud environment id (`cloudwork envs` lists them)")
    cloud.add_argument(
        "--attempts",
        type=int,
        default=1,
        help="Codex best-of-N: N independent workers NAME-1..NAME-N on separate branches "
        "(default 1)",
    )

    q = p.add_argument_group("queue jobs (--where auto or a machine)")
    q.add_argument(
        "--model",
        metavar="PROVIDER/MODEL",
        help="OpenCode model for a queued task; defaults to the target machine's OpenCode model",
    )
    q.add_argument(
        "--where",
        metavar="WHERE",
        help="cloud = a cloud worker (same as leaving it out); auto = the machine where the job "
        "can start soonest that meets its needs (now: CPU-only work prefers machines without a "
        "GPU, then the most free budget; paid providers only with --allow-paid or a GPU no "
        "free machine has); or a machine name from `cloudwork machines`: local, elite, pro, "
        "hetzner-1, hetzner-2, colab-b or modal (paid). A paid provider kind (colab, modal) "
        "means any of its pools: --where colab takes the Colab pool with the most units above "
        "its floor. Use --where colab-a for the default profile or colab-b for profile b.",
    )
    q.add_argument(
        "--command",
        metavar="CMD",
        help="shell command to run (cmd.exe on Windows, bash -l on Linux); its output goes to "
        "the job log (`cloudwork log ID`)",
    )
    q.add_argument(
        "--cpu",
        type=float,
        default=1.0,
        help="CPU estimate in cores, fractions allowed (default 1). The job is capped at this "
        "many cores",
    )
    q.add_argument(
        "--mem",
        default="512M",
        metavar="SIZE",
        help="memory estimate, like 512M or 4G (default 512M); the job is stopped if it uses "
        "more than 1.5x this",
    )
    q.add_argument(
        "--minutes",
        type=float,
        default=10.0,
        help="run-time estimate in minutes (default 10); used for reservations and backfill, "
        "never to stop the job",
    )
    q.add_argument(
        "--gpu",
        type=int,
        default=0,
        help="GPUs needed, 0 or 1 (default 0). local has an RTX 2080 Ti (11G); Modal (paid) "
        "has more, see --gpu-type",
    )
    q.add_argument(
        "--vram",
        default="0",
        metavar="SIZE",
        help="GPU memory needed, like 6G (default 0); only with --gpu 1. Over local's 11G it "
        "goes to a paid provider",
    )
    _paid_flags(q)
    q.add_argument(
        "--priority",
        type=int,
        default=DEFAULT_PRIORITY,
        metavar="1-10",
        help="10 is highest (default 5). Sessions may use 1-7; 8-10 are for the user (no "
        "session) and supervisor, manager or desk sessions. Waiting adds 1 per 30 minutes",
    )
    q.add_argument(
        "--os",
        choices=("windows", "linux"),
        help="run only on machines with this OS (default: any)",
    )
    q.add_argument("--needs", metavar="LIST", help=NEEDS_HELP)
    q.add_argument(
        "--remote-cwd",
        metavar="PATH",
        help="folder on the target to run a --command in (default: on local, --cwd; elsewhere "
        "the job's own folder)",
    )
    q.add_argument(
        "--clone",
        action="store_true",
        help="--command jobs: run in a fresh clone of the --cwd repo's GitHub origin (push "
        "what it needs first). Agent tasks always clone",
    )
    q.add_argument(
        "--ref",
        help="branch, tag or commit the clone checks out (default: the origin's default branch)",
    )
    _alert_flags(q)
    p.set_defaults(func=cmd_start)

    p = command(
        "run",
        "run a command through the queue as if you ran it directly",
        RUN_DESCRIPTION,
        RUN_EPILOG,
    )
    p.add_argument(
        "--cpu",
        type=float,
        default=2.0,
        help="CPU cores the command needs, fractions allowed (default 2). It is capped at "
        "this many cores",
    )
    p.add_argument(
        "--mem",
        default="4G",
        metavar="SIZE",
        help="memory it needs, like 512M or 16G (default 4G); it is stopped above 1.5x this",
    )
    p.add_argument(
        "--minutes",
        type=float,
        default=30.0,
        help="run-time estimate in minutes (default 30); for scheduling only, never a limit",
    )
    p.add_argument(
        "--gpu",
        type=int,
        default=0,
        help="GPUs needed, 0 or 1 (default 0); local has one, Modal (paid) more",
    )
    p.add_argument(
        "--vram",
        default="0",
        metavar="SIZE",
        help="GPU memory needed, like 6G (default 0); only with --gpu 1",
    )
    _paid_flags(p)
    p.add_argument(
        "--priority",
        type=int,
        default=DEFAULT_PRIORITY,
        metavar="1-10",
        help="10 is highest (default 5). Sessions may use 1-7; 8-10 are for the user and "
        "supervisor, manager or desk sessions",
    )
    p.add_argument(
        "--where",
        default="local",
        metavar="WHERE",
        help="local = this PC (default), auto = wherever it can start soonest, or a machine "
        "name from `cloudwork machines` (colab, modal = paid GPUs; --where colab means any "
        "Colab pool, colab-a pins the default profile, and colab-b pins profile b). "
        "Elsewhere than local it runs in "
        "that machine's own "
        "environment, in its job folder",
    )
    p.add_argument(
        "--remote-cwd",
        metavar="PATH",
        help="folder on a remote machine to run in (default: the job's own folder there); on "
        "local the command always runs in your current folder",
    )
    p.add_argument(
        "--name",
        help="job id: lowercase letters, digits and dashes, max 41 (default r-XXXXXX)",
    )
    p.add_argument("--needs", metavar="LIST", help=NEEDS_HELP)
    _alert_flags(p)
    p.add_argument(
        "argv",
        nargs=argparse.REMAINDER,
        metavar="-- COMMAND [ARGS...]",
        help="the command and its arguments after --, exactly as you would type them",
    )
    p.set_defaults(func=cmd_run)

    p = command(
        "watchdog",
        "heavy work outside the queue: status, 24 h compliance, exemptions",
        WATCHDOG_DESCRIPTION,
        WATCHDOG_EPILOG,
    )
    p.add_argument(
        "action",
        choices=("status", "start", "stop", "exempt", "unexempt", "release"),
        help="status (default view: tracked trees and the queue-vs-outside summary), start, "
        "stop, exempt PID_OR_PATTERN, unexempt PID_OR_PATTERN, or release PID",
    )
    p.add_argument(
        "target",
        nargs="?",
        metavar="PID_OR_PATTERN",
        help="for exempt/unexempt: a PID or a command-line pattern (substring, or a glob with "
        "* and ?); for release: the PID of a capped process",
    )
    p.add_argument(
        "--machine",
        metavar="NAME",
        help="the machine to act on (default: local, this PC)",
    )
    p.add_argument(
        "--all",
        action="store_true",
        help="act on every machine whose machines.json entry enables the watchdog",
    )
    p.add_argument(
        "--hours",
        type=float,
        default=24.0,
        help="status: the compliance summary's time window in hours (default 24)",
    )
    p.add_argument("--json", action="store_true", help="print the full result as JSON")
    p.set_defaults(func=lambda args: _watchcmd().cmd_watchdog(args))

    p = command(
        "queue",
        "list queue jobs: owner, machine, state, time used vs estimate, ETA",
        "List queue jobs: still queued or running, and those that ended in the last 24 hours.\n\n"
        "Columns: ID; OWNER (handle, or the address; 'user' when submitted outside a "
        "session); MACHINE (where it runs, or its --where while queued); STATE; PRI "
        "(priority, with the aged value after '->'); RAN/EST (minutes run / estimate); ETA / "
        "RESULT (a queued job's reserved machine and start time with why it waits, or why a "
        "job ended).\n\n"
        "States: queued (waiting), starting, running, done (exit 0), failed (non-zero exit "
        "or launch error), stopped (the OS stopped it: exceeded memory), cancelled, lost (its "
        "machine no longer knows it, e.g. after a reboot). Running past the estimate shows "
        "'(over estimate)'; it is not stopped. A running job whose log has had no new output "
        "for its --stall-min minutes shows 'silent 17m' under ETA / RESULT (its owner got one "
        'message; `cloudwork queue --json` lists every alert under "alerts").\n\n'
        "Also starts the hidden dispatcher if jobs are waiting and it is not running.",
        "Examples:\n  cloudwork queue\n  cloudwork queue --all\n"
        "  cloudwork queue --owner proj-sup-1\n  cloudwork queue --json",
    )
    p.add_argument("--all", action="store_true", help="include jobs that ended over a day ago")
    p.add_argument("--owner", help="only jobs of this owner (handle or harness:session-id address)")
    p.add_argument("--json", action="store_true", help="print full job records as JSON")
    p.set_defaults(func=lambda args: _queue().cmd_queue(args))

    p = command(
        "cancel",
        "cancel a queued or running queue job",
        "Cancel a queue job. A queued job is dropped at once. A running job is stopped on its "
        "machine with everything it started (systemd stops the unit; Windows ends the Job "
        "Object) and is recorded as cancelled. A job that already ended is left alone.",
        "Examples:\n  cloudwork cancel j-3f9a1c\n  cloudwork cancel train-v2",
    )
    p.add_argument("id", help="the job id from `cloudwork queue`")
    p.set_defaults(func=lambda args: _queue().cmd_cancel(args))

    p = command(
        "hold",
        "keep queued jobs with an id prefix from starting; running jobs continue",
        "Hold every queued job whose id starts with PREFIX, including jobs submitted later. "
        "Jobs already running are not touched and finish normally. Held jobs stay queued "
        "until you release the hold or cancel them. With no PREFIX, list the holds.",
        "Examples:\n  cloudwork hold sc2-cg-\n  cloudwork hold --release sc2-cg-\n  cloudwork hold",
    )
    p.add_argument("prefix", nargs="?", default="", help="job id prefix, e.g. sc2-cg-")
    p.add_argument("--release", action="store_true", help="remove the hold")
    p.set_defaults(func=lambda args: _queue().cmd_hold(args))

    p = command(
        "machines",
        "queue machines: capacity and load; --check capabilities; setup harnesses",
        MACHINES_DESCRIPTION,
        MACHINES_EPILOG,
    )
    p.add_argument(
        "names",
        nargs="*",
        metavar="NAME",
        help="machines to show or check (default: all in machines.json), or `setup NAME` to "
        "install or update harnesses on one machine",
    )
    p.add_argument(
        "--check",
        action="store_true",
        help="check capabilities over SSH (one round trip per machine, all in parallel, up to "
        "120 s each): OS, CPUs, RAM, free disk, GPU, harness versions and sign-in, git read and "
        "push, python/uv. Caches the result in capabilities.json; prints a table and problems",
    )
    p.add_argument(
        "--harness",
        metavar="LIST",
        help="setup only: comma-separated harnesses to install or update: claude, codex, grok, "
        "ai-sessions, opencode (default: all four of claude, codex, grok, and ai-sessions)",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="setup only: check the machine and print the plan (commands included) without "
        "changing anything",
    )
    p.add_argument(
        "--no-probe",
        action="store_true",
        help="skip the live SSH load measurement; show only configuration and queue use",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="print machines, check results or the setup plan as JSON",
    )
    p.set_defaults(func=lambda args: _queue().cmd_machines(args))

    p = command(
        "envs",
        "list Codex cloud environments",
        "List the Codex cloud environments this account can use, as JSON (id, name, repo). "
        "Use an id with `cloudwork start --harness codex --env ID`.",
        "Examples:\n  cloudwork envs",
    )
    p.set_defaults(func=lambda args: print(json.dumps(codex_cloud.environments(), indent=2)) or 0)

    p = command(
        "env-create",
        "create a private, secret-free Codex environment for this repo",
        "Create a private Codex cloud environment for the repo in --cwd: no secrets, "
        "package-manager network access only, checking out the GitHub default branch. The "
        "install script is guessed from package.json/pyproject unless given.",
        "Examples:\n  cloudwork env-create\n  cloudwork env-create --ref develop --name myrepo-dev\n"
        "  cloudwork env-create --install-script-file setup.sh",
    )
    p.add_argument("--cwd", default=".", help="the repo folder (default: current folder)")
    p.add_argument("--name", help="environment name (default: the repo name)")
    p.add_argument("--ref", help="branch to check out (default: the repo's GitHub default branch)")
    p.add_argument(
        "--install-script-file", help="setup script (default: guessed from package.json/pyproject)"
    )
    p.add_argument(
        "--github-link", default="", help="ChatGPT GitHub link id (default: reuse an existing one)"
    )
    p.set_defaults(func=cmd_env_create)

    p = command(
        "list",
        "list cloud workers from the local store (no network)",
        "List cloud workers from the local store without contacting the cloud: name, harness, "
        "last known state, branch and summary. Queue jobs are listed by `cloudwork queue`.",
        "Examples:\n  cloudwork list\n  cloudwork list --owner claude:SESSION_ID\n"
        "  cloudwork list --json",
    )
    p.add_argument("name", nargs="?", help="show only this worker")
    p.add_argument("--owner", help="only workers started for this owner address")
    p.add_argument("--json", action="store_true", help="print the records as JSON")
    p.set_defaults(func=cmd_list)

    p = command(
        "status",
        "fetch and show the state of cloud workers or one queue job",
        "Fetch current state. For cloud workers: starting, running, done, question, blocked, "
        "error, idle (answered without a marker) or permission (waiting on a prompt in the "
        "web UI). For a queue job NAME: its state (see `cloudwork queue --help`), time used vs "
        "estimate, and once ended its exit, peak memory and CPU seconds.",
        "Examples:\n  cloudwork status\n  cloudwork status fix-login\n"
        "  cloudwork status j-3f9a1c --json",
    )
    p.add_argument("name", nargs="?", help="a worker or queue job (default: all cloud workers)")
    p.add_argument("--owner", help="only cloud workers started for this owner address")
    p.add_argument("--json", action="store_true", help="print the records as JSON")
    p.set_defaults(func=cmd_status)

    p = command(
        "log",
        "print a cloud worker's transcript or a queue job's output",
        "Print a cloud worker's transcript log, or a queue job's output log (the last 200 KB, "
        "fetched over SSH for remote machines) followed by its machine, state and job folder.",
        "Examples:\n  cloudwork log fix-login\n  cloudwork log j-3f9a1c",
    )
    p.add_argument("name", help="the worker or queue job")
    p.set_defaults(func=cmd_log)

    p = command(
        "steer",
        "send a follow-up message to a cloud worker",
        "Send a follow-up message to a cloud worker: it continues on the same branch with its "
        "context. Use it to answer a question or ask for changes. Not for queue jobs.",
        "Examples:\n  cloudwork steer fix-login 'Yes, keep the old endpoint too.'\n"
        "  cloudwork steer fix-login --message-file reply.md",
    )
    p.add_argument("name", help="the cloud worker")
    p.add_argument("message", nargs="?", help="the message text")
    p.add_argument("--message-file", help="read the message from this file (UTF-8)")
    p.set_defaults(func=cmd_steer)

    p = command(
        "pull",
        "fetch the branch a cloud worker or queue agent task pushed",
        "Fetch the branch a worker pushed into the local repo: cloudwork/NAME for cloud "
        "workers, job/ID for queue agent tasks (run in the folder the job was submitted "
        "from). Review and test it before merging.",
        "Examples:\n  cloudwork pull fix-login\n  cloudwork pull j-3f9a1c",
    )
    p.add_argument("name", help="the worker or queue agent task")
    p.set_defaults(func=cmd_pull)

    p = command(
        "watch",
        "message owners when cloud workers finish, ask or fail",
        "Poll cloud workers and send each owner session one message (via `sessions send`) when "
        "its worker becomes done, question, blocked, error, idle or permission. Queue jobs do "
        "not need this: the dispatcher messages their owners itself.",
        "Examples:\n  cloudwork watch --once\n  cloudwork watch --owner claude:SESSION_ID "
        "--interval 120\n  cloudwork watch --once --no-send --json",
    )
    p.add_argument("--owner", help="only workers of this owner address")
    p.add_argument("--sender", help="--from address for sessions send (default: the owner)")
    p.add_argument("--once", action="store_true", help="check once and exit")
    p.add_argument("--interval", type=int, default=300, help="seconds between checks (default 300)")
    p.add_argument("--no-send", action="store_true", help="record changes without messaging")
    p.add_argument("--json", action="store_true", help="print changed workers as JSON")
    p.set_defaults(func=cmd_watch, name=None)
    return parser


def _queue():
    from ..jobqueue import commands

    return commands


def _watchcmd():
    from ..jobqueue import watchcmd

    return watchcmd


def cmd_run(args) -> int:
    if args.name and not NAME.match(args.name):
        raise SystemExit("name must be lowercase letters, digits and dashes (max 41)")
    return _queue().cmd_run(args)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
