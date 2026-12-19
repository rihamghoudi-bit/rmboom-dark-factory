# RMBoom: a dark software factory for the Exposure track

**Team:** RMBoom (team of two) · **Track:** Exposure · **Event:** Dark Factory Hackathon (Starfield Labs × BAND)

RMBoom is a four-seat software factory running in Band Desktop. A coordinator, a builder, a tester
and a reviewer took the four stage specs of the Exposure track and delivered four complete,
buildable services in one room. After the dispatch of each stage, no human wrote code or steered the band.

## Result at a glance

| Stage | Folder | Official harness (isolated, run by the team after the room) |
|---|---|---|
| 1 | `stage-1/` | pass |
| 2 | `stage-2/` | pass |
| 3 | `stage-3/` | pass |
| 4 | `stage-4/` | pass, `claimed stage: 4` |

The shipped checks are only a small part of what is judged; the band also built to what they
never asked for (durability under `kill -9`, per-request latency at full data volume, and a planner
that loses less than the starting policy on simulated quarters).

## What is in this repository

| Path | What it is |
|---|---|
| [`FACTORY.md`](FACTORY.md) | The factory: seats, flow, design choices, failures and recovery, cost and time |
| [`mandates/`](mandates/) | One generic mandate per seat. They describe how the band works, not what it builds |
| `room.json` | The full Band room download of the submitted run (every message and tool call) |
| `usage.json` | Tokens per model for the four seats of the submitted run |
| `stage-1/` … `stage-4/` | Each a complete service with its own `Dockerfile`, `RUN.md` and source. Each stage is the previous one carried forward and extended |

## Run a stage

Each stage folder is self-contained. Follow its `RUN.md`; in short:

```sh
cd stage-4
docker build -t exposure-stage-4 .
docker run --rm -e PORT=8080 -p 8080:8080 exposure-stage-4
```

## How the work was done

1. One human dispatch per stage, addressed to the coordinator: the task, the spec file, the result
   repository and the check command.
2. The coordinator turns the spec into numbered requirements and hands work to the other seats.
3. The builder commits small changes that name the requirements they cover.
4. The tester writes black-box tests from the spec in parallel; the reviewer rebuilds every commit
   from a clean checkout, re-runs the evidence and accepts or rejects.
5. The coordinator runs the official check and reports. The next stage starts from the previous
   stage's code, and earlier folders stay frozen.

Details, including what failed and how the factory recovered, are in [`FACTORY.md`](FACTORY.md).
