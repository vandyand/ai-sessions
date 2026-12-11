## build: a fixed finish line

Skills: {skill:long-running-build} for many milestones, {skill:feature} for one feature (dream, plan, start, polish, retro), {skill:goal} to run it end to end.

1. Find the finish line: north star, spec or mission doc. None written? Say so and get one agreed.
2. Split it into phases, each with a check that proves it done.
3. One branch and PR per change. Small PRs. CI must be green.
4. Run related tests locally. CI runs the full suite.
5. Release only when asked: merge, check the version on main, then tag. Update the CHANGELOG and docs in the same PR.
