# Heavy work: cloudwork and the job queue

Rule: anything heavy (long tests, training, sweeps, research runs, builds over a few minutes) runs through the queue. It shares machines fairly and keeps this PC from overloading.

    cloudwork run --cpu 4 --mem 8G --minutes 60 -- python job.py     run it as if direct: waits, streams, keeps the exit code
    cloudwork run --where auto --cpu 4 --mem 8G -- python3 sweep.py  the machine that can start soonest
    cloudwork queue                                                  jobs, owners, state, ETA
    cloudwork machines                                               capacity, load, free CPU
    cloudwork log ID / cloudwork cancel ID

## Progress

Jobs longer than ~10 minutes should print `PROGRESS 12/40 step name` (or `PROGRESS 35% ...`) lines as they go, flushed. `cloudwork queue` shows the newest one with an ETA, CPU use and output age, so anyone can see whether the job is moving, hung or hogging CPU.

## Where

- `--where auto` by default.
- Stay local (the default with no --where) when the data, the GPU or a Windows-only program is on this PC.
- A local job that waits 10 minutes while another machine is free gets you one message; resubmit it with `--where auto` if it does not need this PC.
- Paid GPUs are opt-in: `--where colab`, `--where modal`, or `--allow-paid`. They have spend caps. Spending money still needs Andrew's yes.

## Machines

{gen:machines}

## Cloud workers

`cloudwork start --harness codex|claude ...` hands a coding task to an agent in a free cloud VM. It pushes branch cloudwork/NAME. Never give it secrets.
Use one when the task is in a GitHub repo, checkable by tests alone, and the result is a branch.

Docs: {gen:queue_doc}. Skill: {skill:cloudwork}.
