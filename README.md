# Fetch Repos Bot: Python Work Items on actions-work-items

A producer → consumer → reporter automation that fetches a GitHub org's repositories,
clones them in parallel shards and reports the results, with pluggable work item backends.

## Overview

Work items run on [`actions-work-items`](https://pypi.org/project/actions-work-items/)
(`from actions import workitems`), a Robocorp-compatible SDK with built-in **File**,
**SQLite**, **Redis**, **MongoDB/DocumentDB** and **Yorko Control Room** adapters.
[`actions-robot-utils`](https://pypi.org/project/actions-robot-utils/) adds redacted
logging (the GitHub token is scrubbed from every message and failure record), progress
checkpoints, payload validation and exception → work item failure translation.

Every input is released by the SDK context manager (`with item:`):

| Outcome | Work item state | Examples |
|---------|-----------------|----------|
| clean exit | `DONE` | repo cloned, repo already on disk |
| `BusinessException` | `FAILED` / `BUSINESS` (don't retry) | `MISSING_ORG_NAME`, `NO_DATA`, `MISSING_FIELDS`, `GIT_ERROR` |
| `ApplicationException` | `FAILED` / `APPLICATION` (retryable) | `NETWORK_ERROR`, `FETCH_ERROR`, `UNEXPECTED_ERROR` |

Queue ladder (every env file sets input and output queue explicitly):

```text
seed {"org": ...} -> fetch_repos -> Producer -> fetch_repos_output -> Consumer -> fetch_repos_results -> Reporter
```

## Setup

1. **Install RCC v18.20.1+** from [RCC releases](https://github.com/joshyorko/rcc/releases).
   `conda.yaml` uses the schema-v1 provider shorthand (`uv-runtime` + `uv`, pinned uv
   `0.14.0`). RCC fetches the uv release through the GitHub API, so export `GITHUB_TOKEN`
   if you hit the anonymous rate limit.
2. **Start the backend services** (optional, for Redis/MongoDB):
   ```bash
   docker-compose up -d
   ```
   This starts **Redis** on `6379` (RedisInsight on `5540`) and **MongoDB** on `27017`
   (Mongo Express on `8081`).
3. **Pick an adapter** with one of the env files in `devdata/`.

## Supported Adapters

| Adapter | `RC_WORKITEM_ADAPTER` | Connection | Use Case |
|---------|-----------------------|------------|----------|
| **File** | `FileAdapter` | `RC_WORKITEM_INPUT_PATH`, `RC_WORKITEM_OUTPUT_PATH` | CI shards, Control Room JSON fixtures |
| **SQLite** | `SQLiteAdapter` | `RC_WORKITEM_DB_PATH` | Local development, single machine |
| **Redis** | `RedisAdapter` | `RC_REDIS_URL` | Distributed workers |
| **MongoDB/DocumentDB** | `DocumentDBAdapter` | `DOCDB_URI` (or `DOCDB_HOSTNAME`/`PORT`/`USERNAME`/`PASSWORD`) + `DOCDB_DATABASE` | Document storage, GridFS attachments |
| **Yorko Control Room** | `YorkoAdapter` | `YORKO_API_URL`, `YORKO_API_TOKEN`, `YORKO_WORKSPACE_ID`, `YORKO_WORKER_ID` | Hosted queue |

Queue-backed adapters also read `RC_WORKITEM_QUEUE_NAME`, `RC_WORKITEM_OUTPUT_QUEUE_NAME`,
`RC_WORKITEM_FILES_DIR` and `RC_WORKITEM_ORPHAN_TIMEOUT_MINUTES`.

## Usage

Seed the producer queue, then run each role (swap `sqlite` for `redis` or `docdb-local`):

```bash
rcc run --dev -t SeedQueue -e devdata/env-sqlite-producer.json
rcc run -t Producer -e devdata/env-sqlite-producer.json
rcc run -t Consumer -e devdata/env-sqlite-consumer.json
rcc run -t Reporter -e devdata/env-sqlite-reporter.json
```

File adapter (what CI uses):

```bash
rcc run -t Producer -e devdata/env-for-producer.json
python3 scripts/generate_shards_and_matrix.py 4
```

Queue helpers (work with any adapter env file):

```bash
rcc run --dev -t InspectQueue -e devdata/env-sqlite-consumer.json          # state counts + recent items
rcc run --dev -t RecoverOrphanedItems -e devdata/env-sqlite-consumer.json  # stale reservations -> PENDING
rcc run --dev -t ListWorkItems -e devdata/env-sqlite-consumer.json         # print (redacted) payloads
```

`GITHUB_TOKEN` (or `GH_TOKEN`) is used for GitHub API calls and private HTTPS clones.

Run the interactive assistant:
```bash
rcc run -t AssistantOrg
```

To activate the environment for development:
```bash
rcc ht vars -r robot.yaml
```

## Project Structure

```
├── tasks.py                    # Producer / consumer / reporter tasks
├── assistant.py                # Interactive GUI launcher
├── robot.yaml                  # Task definitions
├── conda.yaml                  # RCC schema-v1 environment (uv-runtime + uv)
├── docker-compose.yml          # Redis & MongoDB services
├── devdata/                    # Env configs & test data
│   ├── env-for-*.json          # File adapter (CI / start.sh)
│   ├── env-sqlite-*.json       # SQLite adapter
│   ├── env-redis-*.json        # Redis adapter
│   ├── env-docdb-local-*.json  # MongoDB adapter (local docker-compose only)
│   └── env-yorko-*.json        # Yorko Control Room adapter (placeholders)
├── scripts/
│   ├── seed_queue.py           # Seed the producer queue (any adapter)
│   ├── inspect_queue.py        # Queue stats and recent items
│   ├── recover_orphaned_items.py
│   └── generate_shards_and_matrix.py
└── dashboard/                  # Dashboard generation
```

## GitHub Actions

`fetch-repos-matrix-.yaml` runs the producer, shards its File adapter output into a
matrix of consumer jobs and merges their results for the reporter. Each job pins and
checksum-verifies RCC `v18.20.2` and exposes `GITHUB_TOKEN` to RCC and the tasks.

## Documentation Resources

* [actions-work-items](https://github.com/joshyorko/actions/tree/actions-work-items-0.6.1/work-items): work item SDK and adapters
* [actions-robot-utils](https://github.com/joshyorko/actions/tree/community/robot-utils): redacted logs, progress, validation
* [RCC package providers](https://github.com/joshyorko/rcc/blob/master/docs/package-providers.md)
* [RCC Documentation](https://github.com/joshyorko/rcc/blob/master/docs/README.md)
