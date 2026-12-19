# FACTORY.md: how team RMBoom's factory works

This document is meant to be enough, together with `mandates/`, for another team to stand the
factory up on a different problem.

**Contents:** [Seats](#seats) · [Flow](#flow) · [Design choices](#design-choices-and-what-they-cost) ·
[What failed and how it recovered](#what-failed-and-how-the-factory-recovered) ·
[Cost and time](#cost-and-time) · [Honest gaps](#honest-gaps) · [Stand it up](#stand-it-up)

## Seats

Four seats in Band Desktop 0.6.3 (host-native, WSL2), all on Claude Code, model
`claude-sonnet-5-5`, effort medium. Each mandate in `mandates/` starts with its harness, model and effort.

| Seat | Owns | Does not |
|---|---|---|
| **coordinator** | Turns the spec into numbered requirements, splits and hands out work items with the full spec text, guards stage boundaries, runs the official check one at a time, writes the final report | Write service code |
| **builder** | Implements one scoped work item at a time, with small commits that name the requirement numbers; never special-cases tests | Review its own work, edit tests to fit |
| **tester** | Black-box tests per requirement number, written in parallel with the builder; scripts that play the simulator against two builds and print both scores | Edit a test to match behaviour |
| **reviewer** | Checks out the exact commit, builds from a clean tree, re-runs the evidence (including a `kill -9` durability check and latency with 50 clients), reads the diff for special-casing and credentials, accepts or rejects with the command and its output | Implement |

## Flow

```
human dispatch ─► coordinator ─► builder ──commit──► reviewer ──accept/reject──► coordinator ─► final report
                      │                                  ▲
                      └──► tester ──suite + evidence─────┘
```

1. The dispatch names the task, the spec file, the result repository and the check command. It is the only human input of a stage.
2. The coordinator adds every seat, writes a numbered requirement list (the shipped checks are only part of what is judged) and pastes the whole text into each handoff.
3. Builder and tester work in parallel. The builder posts a commit; the tester posts its suite and coverage.
4. The reviewer reproduces everything on that exact commit. A rejection names the failing command and the requirement; the fix comes back through the room.
5. The coordinator runs the official check (normal, then isolated) and reports. The next stage copies the previous folder forward, earlier folders are frozen.

## Design choices and what they cost

| Choice | Why | Cost |
|---|---|---|
| Tester is a separate seat from the builder | Tests come from the spec, not from the code | One more seat's tokens and a few more handoffs |
| Reviewer rebuilds from a clean checkout | Catches "works in my tree" and missing files | Slower acceptance |
| Mandates are generic | The spec arrives in the dispatch, so the same mandates fit another problem | Dispatches are longer |
| Requirement numbers in every commit and handoff | The room log traces each line of code to a requirement | Small overhead per message |
| How a stage is scored is stated in the dispatch | The band must know a baseline policy scores nothing, and where the simulator is | One long paragraph in each dispatch |
| One check at a time | Parallel checks overload the machine and cause false timeouts | Longer wall-clock time |
| One dispatch per stage | Fits the usage window of the subscription plan | Longer wall-clock time |

## What failed and how the factory recovered

1. **A baseline-only planner scores nothing.** In a practice run the band followed the starting policy exactly, which earns zero on that part of the grade. We added a generic mandate line (beat any baseline the spec offers and measure it) and a scoring note in the dispatch. In the submitted run the measured planner scores were about 57 on a full-size quarter in stage 2 and a mean of 75.5 on small quarters in stage 3.
2. **Seats reused code from an earlier practice repository.** A second practice attempt copied stage 1 from a previous run. We archived all practice material, added a mandate line that forbids reusing code from outside the result repository, and ran the submitted run again from a repository that held only the mandates.
3. **Stage 3 latency.** The tester's full-volume test failed: reads of a past day took up to 4.8 s with 50 concurrent clients. The coordinator held the stage and ordered per-day snapshots, reads outside the write lock and a plan time budget. The slowest request afterwards was 0.37 s.
4. **Stage 1 report corrected.** The reviewer pointed out that a test count in the coordinator's final report came from the builder's own run, and the coordinator posted a correction.
5. **Docker unreachable for the seats.** The final report of stage 1 listed the container build as open. The team ran the official isolated check afterwards (pass), without sending anything to the room.

## Cost and time

- Plan: Claude Pro. All seats on Sonnet, medium effort.
- `usage.json`: four seat sessions, about 864 thousand output tokens, all `claude-sonnet-5-5`.
- Band shows roughly 48 USD of API-equivalent cost for the whole room.
- Wall-clock time per stage is in the timestamps of `room.json`. It includes pauses at the subscription's 5-hour usage limit; a stage took between about one and a half and three hours of working time.

## Honest gaps

- The usage limit stopped seats several times. They were restarted from the Band interface (a restart sends no message to the room). After the stage 2 pause, one dispatch named stages 3 and 4, with stage 2 closed first by its own final report. Every human message in the room is visible in `room.json`.
- A Band service outage and a seat ending its turn while waiting for another seat each left the band idle for a while.
- Stage 4 was verified by the official isolated check run by the team afterwards (`claimed stage: 4`); the room may not contain a reviewer acceptance for stage 4.
- Planner quality was measured on small quarters. At very large slot counts the plan time budget can fire.
- A disk stall on the development machine could delay a durable write by about 2 s.
- The tester's suites live outside this repository, in the tester's working folder.

## Stand it up

1. Install Band Desktop and create four Claude Code seats named after the files in `mandates/` (set the model and effort named at the top of each file).
2. Create an empty result repository, commit `mandates/`, and create a fresh room with the four seats.
3. Paste one dispatch per stage addressed to the coordinator: the task, the spec path, the result repository and the check command. Send nothing else until its final report.
4. Check each stage with the official harness (normal, then isolated). Keep the machine quiet while it runs.
5. Download the room as `room.json` and run `python -m harness usage` to produce `usage.json`.
