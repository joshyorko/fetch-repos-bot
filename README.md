# Fetch Repos Bot: RCC shared-queue workers

Reference implementation of **RCC shared-queue workers** on
[`actions-work-items`](https://pypi.org/project/actions-work-items/): a producer
records the expected repositories of a GitHub org, a bounded pool of RCC
consumers *dynamically reserves* them from one shared queue, and a reporter
reconciles every expected identity before the run may be called done.

There is no sharding. Workers never get records by index; a worker id only names
its log and scratch directories. A slow repository delays one worker, not a
precomputed slice.

```text
Producer ─▶ fetch_repos_<run>_repos ─┬─▶ Consumer worker-1 ─┐
                                     ├─▶ Consumer worker-2 ─┼─▶ fetch_repos_<run>_results ─▶ Reporter
                                     └─▶ Consumer worker-N ─┘
```

## Quick start

Needs RCC **v18.20.1+** (`conda.yaml` uses the schema-v1 `uv-runtime` + `uv`
shorthand), `git`, and `bash`. Export `GITHUB_TOKEN` for private repos, higher API
limits and for RCC's verified uv download on the first environment build.

```bash
FRB_ORG=robocorp FRB_MAX_WORKERS=4 scripts/run_pipeline.sh
# -> Report:    .fetch-repos/runs/<run>/final/report.json
# -> Dashboard: .fetch-repos/runs/<run>/dashboard.html
```

For planning alone, `FRB_ORG=robocorp rcc run -t Producer` prints a new run ID.
Producer uses queued inputs first. With a fresh queue it creates the inputs
from `FRB_INPUT_FILE`, `FRB_ORG` or `ORG_NAME`, in that order. The optional
`rcc run --dev -t Seed` helper can preload a named run for testing.

To run each stage separately, share one `FRB_RUN_ID` across processes.

```bash
export FRB_RUN_ID=demo-1 FRB_ORG=robocorp
rcc run -t Producer --silent
rcc run -t QueueStatus --silent                     # writes .fetch-repos/runs/demo-1/pending-repos.txt
for i in 1 2 3; do FRB_WORKER_ID=worker-$i rcc run -t Consumer --silent & done; wait
rcc run -t Reporter --silent                        # non-zero unless the run reconciles complete
```

Other entry points:

| Command | What it does |
|---|---|
| `rcc run -t Runner` | Browse local robots, run one RCC task or start a parallel Fetch Repos archive |
| `rcc run -t AssistantOrg` | Guided UI: setup + preflight, live per-worker progress with cancel, results with recover/resume |
| `FRB_ORG=<org> rcc run -t JATT --silent` | Fetch (or reuse `FRB_RUN_ID`) and pack the run into a [Josh's All the Things](https://github.com/joshyorko/josh-all-the-things) capsule |
| `rcc run -t Dashboard --silent` | Re-render the dashboard from `final/report.json` |
| `rcc run --dev -t InspectQueue --silent` | Counts + recent items for the run's three queues |
| `rcc run --dev -t RecoverOrphanedItems --silent` | Return stale reservations to the queue (see [recovery limits](#recovery-limits)) |
| `rcc run --dev -t UnitTests --silent` | Reconciliation, artifact and dashboard unit tests |
| `scripts/acceptance.sh` | Offline end-to-end acceptance with real RCC workers (below) |

### Local Robot Runner preview

Run `rcc run -t Runner` from this checkout. The browser opens on this machine.
If it doesn't open automatically, use the private file link printed in the terminal.
Keep the terminal open and press Ctrl+C there to stop the runner. Closing the tab
leaves the current job running.

Under a directory named `robots`, Runner lists sibling robots by default.
Elsewhere it starts in this checkout. Set `ROBOT_FOLDER` or use **Load folder**
to select a directory. This checkout stays at the top.

- **Run pipeline** uses this checkout's Fetch Repos pipeline and shared queue. Choose
  a GitHub account and worker limit. For recovery and JATT options use `AssistantOrg`.
- **Producer** uses the same account field to plan without cloning. QueueStatus,
  Consumer, Reporter, Dashboard and InspectQueue use the latest run ID in this
  Runner session. Set `FRB_RUN_ID` before starting Runner to target an existing
  queue with Producer.
- Task rows and **Developer** run a selected entry from `tasks` or `devTasks`
  once. Tests appear wherever the robot lists them. Supply required environment
  variables before launching the runner.

The read-only console follows stdout and stderr as complete lines arrive.
Fetch Repos pipelines open in **Activity**. Choose **Full log** for RCC
startup details, queue JSON and file paths. Ordinary tasks show full output.
Select a worker or source, filter text, pause scrolling, expand the console,
or save the visible lines. Pause leaves the job running. Refreshing the page
replays up to 512 lines from the latest run while the runner is open. Longer
lines (over 2 KiB) are omitted. Output buffered by a robot appears when it
flushes. Fetch Repos keeps its separate run logs on disk.

The console masks common credentials before buffering. Review output before
sharing it because a robot can print other sensitive data.

Only load trusted local projects. Browsing reads manifests. Starting a task
executes its code in place with your permissions and inherited environment.
Stopping a process cannot undo external actions. One launch is active at a time.

**Private repositories.** With a token, the producer lists everything the token
can see. For *your own* account (the token's login) it uses `/user/repos`, so
private repos you own are included; `/users/<name>/repos` is public-only by
GitHub's design. For organizations it uses `type=all`. The token comes from
`GITHUB_TOKEN`/`GH_TOKEN`, or else from your GitHub CLI login (`gh auth token`,
needs the `repo` scope); set `FRB_USE_GH_AUTH=0` to disable that fallback.

`FRB_INPUT_FILE=<payload.json>` replaces `FRB_ORG` with an explicit list:
`{"org": "x", "repos": [{"Name": "...", "URL": "..."}]}`. The acceptance
fixtures use it to run without GitHub.

## What a run leaves behind

Everything lives under `FRB_STATE_DIR` (default `.fetch-repos/`), **outside**
`output/`. RCC owns `output/` as its artifacts dir, so several RCC processes
share it and it may be cleaned.

```text
.fetch-repos/runs/<run_id>/
├── workitems.db              # the one shared SQLite queue DB for this run (all workers)
├── work_item_files/          # SDK attachment root
├── manifest.json             # expected identities + rejected input rows (producer)
├── artifacts/repos/<repo>/<attempt>.zip   # per-attempt archive, digest recorded in the result
├── logs/<worker|role>/launch-<n>/
│   ├── log.html, output.robolog           # Robocorp log per process launch
│   └── items/<attempt_id>.log              # sanitized per-attempt log (header written first)
├── logs/console/*.log        # rcc console per process
├── stages.log                # pipeline progress (used by the Assistant + CI summary)
├── final/report.json         # reconciliation (source of truth)
├── final/results.csv
├── final/all-repos.zip       # verified successful archives; independent of worker count
├── final/jatt/               # optional JATT capsule + receipt
└── dashboard.html            # links are relative to the run dir
```

## Accounting: complete vs. success

The Reporter never trusts exit codes. It joins the producer's manifest, every
repo-queue item state, every result and each artifact's re-computed SHA-256:

| Identity status | Meaning |
|---|---|
| `succeeded` | item DONE, final result success, archive present with matching digest and size, zip readable |
| `failed` | item FAILED (`BUSINESS` = don't retry, `APPLICATION` = retryable), with or without a result; or the archive did not verify |
| `rejected` | the producer refused the input row (`MALFORMED_ROW`, `MISSING_NAME`, `MISSING_URL`, `INVALID_URL`, `DUPLICATE_IDENTITY`) |
| `unfinished` | still `PENDING`, still reserved (interrupted worker), or released DONE without a durable result |
| `missing` | expected but never enqueued |
| `unexpected` | queue item/result outside the manifest, e.g. a malformed item that failed with no output |

* **complete**: manifest final, nothing missing, pending, still reserved, duplicated or unexpected.
* **success**: complete, every accepted identity succeeded, and nothing was rejected.
* Verdict `success` / `completed_with_failures` / `incomplete`. The Reporter exits
  non-zero on `incomplete`, and with `FRB_REQUIRE_SUCCESS=1` also on failures.

Ordinary queues publish a result *before* releasing the input. If a worker dies
in between, recovery lets another worker redo the item. Results that share a
source item are **attempts**: the latest is final and earlier ones are counted as
`superseded`. Results for one identity from *different* items are **duplicates**
and make the run incomplete. Attempts that left an item log but no result (e.g.
SIGKILL mid-clone) are kept as `abandoned` evidence.

**Credentials.** Clones of `https://github.com/...` authenticate through an
ephemeral `GIT_CONFIG_*` header (`fetchbot/secrets.py`). The token is never in
the clone URL, argv, or the cloned `.git/config`, which is archived; other hosts
and schemes never get it. The consumer refuses to archive a clone whose config
contains the token, and the acceptance suite scans every decompressed archive.
Messages and item logs go through `actions-robot-utils` redaction, and every task
(the Assistant included) registers the token with `robocorp.log.hide_from_output`.

**Names.** Org and repository names must be GitHub-style (`[A-Za-z0-9._-]`).
Anything else is rejected as `INVALID_ORG_NAME` / `INVALID_NAME`, because names
become archive and capsule path components.

## Adapter boundaries

| Backend | Status here |
|---|---|
| **SQLite (default)** | Qualified by `scripts/acceptance.sh`: one host or one CI job, one absolute DB per run outside `output/`, concurrent RCC consumers (`BEGIN IMMEDIATE` reservation). **Never copy the DB to other pods**: each copy becomes an independent queue. |
| Redis / DocumentDB (`devdata/env-redis.json`, `devdata/env-docdb-local.json`) | Supported by the SDK adapters and honored by `fetchbot/config.py`, but **not exercised** here, and their clients are not in `conda.yaml` (add `redis`, or `pymongo` + `dnspython`). Workers on multiple hosts need a qualified shared service *and* `FRB_STATE_DIR` on storage every worker and the reporter can read (archives, logs, manifest). Live jobs set connection env in the job, never via committed devdata files. |
| FileAdapter | Refused: it cannot be shared by concurrent consumers. |
| Native recovery (`actions.work_items.recovery`) | Not enrolled. Use it when you need fenced claims, reviewed retry/replay or delivery receipts. |

Queue names always derive from `FRB_RUN_ID`. An explicit `RC_WORKITEM_QUEUE_NAME`
that disagrees with the ladder is an error, so roles cannot drift into
`queue_output_output`.

## Recovery limits

`RecoverOrphanedItems` (or the Assistant's *Recover + resume*) returns
reservations older than `FRB_ORPHAN_MINUTES` (default 30) to `PENDING` in **this
run's** DB, then you resume by re-running the pipeline with the same
`FRB_RUN_ID`. A *finished* Producer skips input creation, so only pending
work is consumed. An *interrupted* production is never resumed: some seeds may
already be released with items published, so the Producer refuses, the run stays
`incomplete`, and you start a new `FRB_RUN_ID`.

```bash
FRB_RUN_ID=demo-1 FRB_CONFIRM_WORKERS_STOPPED=1 FRB_ORPHAN_MINUTES=0 rcc run --dev -t RecoverOrphanedItems --silent
FRB_RUN_ID=demo-1 scripts/run_pipeline.sh
```

* Ordinary claims have no fencing. A worker that is slow but alive can still
  finish after takeover; its late result shows up as a superseded attempt and its
  archive is not undone. Recover only after **every** worker of the run has
  exited (hence `FRB_CONFIRM_WORKERS_STOPPED=1`).
* Failed items are not retried automatically. `APPLICATION` failures are marked
  `retryable` in the report for an operator or a future fenced recovery queue.
* Recoveries are recorded in `recoveries.jsonl` and shown in the report and dashboard.
* The per-run DB (`RC_WORKITEM_DB_PATH`) and attachment root are enforced from
  `FRB_STATE_DIR` + `FRB_RUN_ID`; a conflicting inherited value is an error. The
  SDK's SQLite recovery is not queue-scoped, so this is what keeps recovery to one run.

## Acceptance suite

`scripts/acceptance.sh` builds local fixture git repos of uneven size (some
carry several MB of random data) and runs real `rcc run` processes. No GitHub
or network access is needed. Each scenario is checked independently of the
Reporter's own verdict (`tests/acceptance_checks.py`):

| Scenario | Proves |
|---|---|
| `mixed` | 14 rows (9 valid, 2 failing, 3 malformed/duplicate) across 3 workers: overlapping attempts, uneven work, more items than workers, business vs. application failures, rejections, re-hashed readable archives after the workers exited, final archive contents, no fake-token leak |
| `empty` | zero work: consumers skipped, still reconciled as complete |
| `interrupted` | one worker SIGKILLed mid-clone, another crashes after publishing a result: reported `incomplete` with still-reserved claims; after recovery + resume, `success` with one superseded and one abandoned attempt, no lost or duplicate results |
| `malformed` | an item without identity fails with no output and is still accounted (`unexpected`), so the run stays incomplete |
| `assistant` | the Assistant run headless through RCC: pipeline succeeds and neither its Robocorp log nor any archive contains the token |

Fault hooks (`fetchbot/faults.py`) only work with `FRB_ALLOW_FAULT_INJECTION=1`,
which only the acceptance script sets.

## CI

* `.github/workflows/ci.yaml`: every push and PR builds the RCC environment, runs
  the unit tests and the acceptance suite in one job, and uploads reports,
  dashboards and logs.
* `.github/workflows/fetch-repos.yaml`: manual run for a real org. One job, local
  workers, optional JATT capsule, report summary and run artifacts. There is no
  ARC matrix: it would need a qualified shared queue service and shared artifact
  storage.

Both pin and checksum-verify RCC v18.20.2. No Docker image or compose stack is involved: the ARC runner option only needs `rcc`, `git` and `bash` on the runner.

## JATT capsules

`rcc run -t JATT` packs a *complete* run into a
[Josh's All the Things](https://github.com/joshyorko/josh-all-the-things) haul:
verified repositories under `repos/<org>/<repo>/`, the reconciliation evidence,
and this robot's source. JAT runs from a commit-pinned checkout in **its own**
RCC environment (`rcc task script -r <jat>/robot.yaml -- ./jat build … --json`)
and the haul is verified with `jat inspect`. The receipt is in
`final/jatt/receipt.json` and the dashboard links the capsule.

`FRB_JATT_RCC_ENVIRONMENT=auto|required` would also embed this robot's RCC
Environment Artifact (`.rcca`). JAT currently requires RCC exactly v18.20.0,
while this `conda.yaml` uses `rcc.uv-version` (v18.20.1+), so that option fails
fast with an explanation until the pins line up.

## Assistant

`rcc run -t AssistantOrg` opens a Material 3 app built directly on
[flet](https://flet.dev) 0.82, with all backend logic in `fetchbot/control.py`:

1. **Setup:** org field with Enter-to-start, a worker slider, options (fail on any
   failure, JATT capsule), preflight chips (RCC version, token, state dir) and
   recent runs with dashboard links.
2. **Live run:** Plan → Clone → Reconcile stepper, a progress bar, queue
   tiles, one card per worker showing what it is cloning right now, an activity
   feed, and a Cancel button that stops every process in the run.
3. **Results:** a verdict hero, accounting tiles, a needs-attention list, archived
   repositories with commit and size, and buttons for the dashboard, the archive
   and *Recover + resume* when a run is incomplete.

The window uses `flet-desktop-light`, which needs only GTK3, not `libmpv.so.2`
(the full flet client failed on hosts without it). Without a display it serves
the same UI in your browser on `127.0.0.1` and a free port. Force a mode with
`FRB_ASSISTANT_VIEW=web|desktop`. `ASSISTANT_HEADLESS=1` (or `CI=true`) runs the
pipeline with no UI. `conda.yaml` pins the Linux client; macOS and Windows hosts
would use `flet-desktop==0.82.2` instead, because RCC layers accept no
environment markers.

## Layout

```text
tasks.py                 producer / consumer / reporter / dashboard tasks
fetchbot/config.py       run dir, queue ladder, per-role adapter env
fetchbot/reconcile.py    pure accounting (unit-tested)
fetchbot/artifacts.py    deterministic archives, digests, verification
fetchbot/launch.py       per-launch Robocorp log dirs
fetchbot/seed.py, queues.py, github.py, faults.py, jatt.py
dashboard/               report -> self-contained HTML dashboard
assistant.py             flet UI (fetchbot/control.py drives runs)
scripts/run_pipeline.sh  the orchestrator (local, CI, Assistant)
scripts/acceptance.sh, scripts/make_fixtures.sh, tests/
```
