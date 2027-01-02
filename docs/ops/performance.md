# The servers under load (item 16b)

Item 16a made the agents cope with a server that fails ([`resilience.md`](resilience.md)). This item makes the servers faster, easier on GitHub, and safe from an agent that loops. It started with measurements, and only what the measurements asked for was built.

Lesson: Performance Optimization and Monitoring. Design: [section 8](design.md#8-events-and-coordination), decisions D104 to D111.

## Before and after

`python -m ops.bench` runs the same scenarios on two versions: `master` before this item (`a84d6bf`) and this one. A stand-in for GitHub takes 150 ms for every request, so the numbers don't depend on the network.

| | Before | After |
|---|---|---|
| CI status, asked for the first time | 938 ms | 325 ms |
| 10 agents ask the same at once: the last answer | 950 ms | 343 ms |
| ... requests to GitHub for it | 60 | 6 |
| Asked again a minute later, nothing new: requests counted against GitHub's limit | 1 | 0 |
| Repository health | 1,546 ms | 321 ms |
| ... requests counted against GitHub's limit, on average | 10.8 | 2.8 |
| A write through the guard | 15 ms | 6.4 ms |
| A short job: connect, one cached call, close | 56 ms | 51 ms |
| 8 agents that never pause: calls a second | 328 | 298 |
| ... p50 / p95 | 17 / 28 ms | 21 / 35 ms |
| An agent in a loop, 300 calls in a row: how many ran | 300 | 61 |
| GitHub says stop, 20 more calls: sent anyway | 20 | 1 |

Against the real GitHub, the first CI status went from 3.6 to 1.4 seconds, and repository health from 3.4 to 1.0.

**One thing got slower.** At full load the servers answer about 9% fewer cached calls, because every call now takes a token from a bucket in the ops store. That's the price of a limit that all copies of a server share (item 17 adds a second `cicd`). Eight agents that never pause aren't a real load: on a normal day the servers get a few calls a minute.

## What changed

| Found | Now |
|---|---|
| Six GitHub requests, one after another, for one answer | Requests that don't depend on each other go out together, at most 10 at a time (D105) |
| Agents woken by the same event each fetched the same data | Callers that ask for the same thing at the same moment share one fetch. A write in the meantime still wins: an older answer is never kept as the newer state (D106) |
| Unchanged answers were fetched and counted again | Conditional requests: GitHub's ETag goes back with the next request, and "not modified" is free (D104) |
| After GitHub's "rate limit exceeded", requests kept going out | Nothing is sent until the time GitHub named. Callers get the cached answer, marked stale, or `UPSTREAM_RATE_LIMITED` with the seconds to wait (D107) |
| A new database connection for each operation, 7 ms each with the password check | The servers, the receiver and the dispatcher keep a few open. A restarted database goes unnoticed (D108) |
| Nothing stopped an agent that read in a loop | 60 calls a minute per identity and server (D109) |
| Opening a session read all certificate authorities, for a server on the same machine | It doesn't any more: 0.2 ms instead of 6 to 11 |
| Nobody knew how long the tools take | `python -m ops.metrics.latency` (D110) |

## The call limit

`calls_per_minute` under `limits` in `ops/policy.yaml`: 60 for everyone, and a role may have its own number. It counts tool calls, resource reads and prompts, per identity and server.

It's a bucket that holds a minute's worth and fills up evenly. So a job may start with a burst of 60, and a loop is slowed down to one call a second. A call over the limit is refused with `RATE_LIMITED` and `retry_after_s`, and never runs. An agent waits as told and goes on, with writes too, since a refused write didn't happen.

Five refusals within five minutes raise a security alert, and your phone says `Security: Too many calls: incident-agent-staging on cicd`. Agents at work stay far below the limit, so that means one is looping.

If the ops store is down, each server counts in its own memory and reads go on. Writes are refused then, as before.

## Look at it

As `lmops`, in `~/loan-manager`:

```bash
~/.local/share/lm-ops/venv/bin/python -m ops.metrics.latency                          # the last 24 hours
~/.local/share/lm-ops/venv/bin/python -m ops.metrics.latency --since 7d --until 1d    # the days before
~/.local/share/lm-ops/venv/bin/python -m ops.metrics.latency --server cicd --by identity
~/.local/share/lm-ops/venv/bin/python -m ops.agents.health
```

- **Latency** comes from the audit logs: calls, errors, refusals, p50, p95, p99 and the slowest, per tool. It covers the time before this item too. With fewer than 20 calls, p95 is just the slowest one.
- **Health** has a new column, `GitHub left`: how many requests GitHub still allows that server this hour (`-` until its first request after a start).

## The load test

```bash
~/.local/share/lm-ops/venv/bin/python -m ops.bench
```

It takes about two minutes, and it's safe next to the real servers: it starts its own on free ports, with made-up keys, against the stand-in GitHub, and uses a scratch database (`lmops_bench_...`) in the ops store that it drops at the end. Nothing reaches GitHub, staging, or the real budgets and audit logs. `--no-store` leaves the ops store alone, and then the write scenario is missing. `--before` and `--after` take any two commits since item 16a.

Cached answers expire 10 times sooner in the test, so that "a minute later" takes a few seconds.

## Set it up

The database gets one new table, and all five servers and the dispatcher restart.

1. **Update**, as `lmops` (`sudo machinectl shell lmops@`, pasted on its own, then `cd ~/loan-manager`):
   ```bash
   git pull --ff-only
   ```
   Servers that are still running refuse the new `ops/policy.yaml`, because they don't know `calls_per_minute`, and keep the one they have. That's fine until step 3.
2. **Upgrade the store:**
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.events init
   ```
   `applied step(s) [9]`.
3. **Restart** the five servers and the dispatcher: Ctrl+C in each tab, then the same command again.
4. **Look:**
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.agents.health
   ```
   Five times `yes` and `closed`.

The merge changes `ops/policy.yaml`, so the deployment agent asks for an approval before it deploys. The app itself doesn't change.

## Demo (screenshot 2 for item 16b)

1. **The load test:**
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.bench
   ```
   After about two minutes it prints the table, `a84d6bf` beside `now`.
2. **The real servers:**
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.metrics.latency --since 7d
   ```
3. **Screenshot 2, one image:** both tables.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `RATE_LIMITED` | That identity made its calls for this minute. An agent waits by itself. If it keeps coming, `latency --by identity` and the audit log show who repeats what |
| `Call limits are kept in memory for now` in a server's terminal | The ops store doesn't answer, or step 2 is missing. The server tries again every 30 seconds |
| `GitHub said stop` in a server's terminal | GitHub's limit is used up, or too many requests came at once. The health table says for how long it's paused |
| `policy_reload_rejected` in an audit log after the pull | That server still runs the old code: restart it |
| `ops.bench`: `Can't read commit a84d6bf` | The clone is too shallow: `git fetch --unshallow` |
| `ops.bench`: `No scratch database` | The ops store doesn't answer. The rest of the test still runs |

## How this maps to the lesson

| Lesson point | Where |
|---|---|
| Measure first, and again afterwards | `ops.bench`, with both versions in one run |
| Percentiles instead of averages | `ops.metrics.latency`, and the p50, p95 and p99 in the load test |
| Caching with the right lifetime | The caches of item 3, now with shared fetches and ETags |
| Connection pooling | Kept store connections; GitHub connections stay open for a minute |
| Parallel requests, with a ceiling | At most 10 to GitHub per server |
| Rate limiting, and respect for other services' limits | `calls_per_minute`; the pause GitHub asks for |
| Fault injection | The stand-in GitHub that says stop; killed servers in item 16a |
