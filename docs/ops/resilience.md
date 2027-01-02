# When a server is slow, failing or gone (item 16a)

The agents depend on five servers. Until this item, a server that stopped in the middle of a job took the job down with it, and an event whose server was down for six minutes was given up. Now:

- an outage of a second or two goes unnoticed: the agent waits a moment and carries on;
- a longer one costs nothing: calls to that server are refused at once, and the work waits in the queue until it's back;
- after ten minutes your phone says so.

Lessons: MCP Client Configuration and Connection Management, and Performance Optimization and Monitoring (graceful degradation). Design: [section 8](design.md#8-events-and-coordination), decisions D98 to D103. Code: `ops/agents/resilience.py`, `ops/agents/mcp.py`, `ops/agents/health.py`. The servers' side of item 16 (rate limits, conditional requests, latency figures and the load test) is in [`performance.md`](performance.md).

## What an agent does

| What goes wrong | A read | A write |
|---|---|---|
| The connection is refused: nothing was sent | Repeated | Repeated |
| The connection breaks, or an HTTP 5xx comes back | Repeated, on a new connection | **Not repeated.** The error says it may have run, and the next look at the real state decides |
| No answer in time | Repeated while time is left | Not repeated, the same way |
| GitHub or Prometheus failed behind the server | Repeated, unless GitHub asks for a wait of more than 30 seconds | Not repeated |
| Over its calls a minute (`RATE_LIMITED`, item 16b): it never ran | Repeated after the wait the server names | Repeated, the same way |
| Refused: no permission, no approval, frozen, a rejected key | Not repeated: the same call would be refused again | Not repeated |

- **Repeating:** up to 4 tries. The wait before each is random, up to 0.5, 1 and 2 seconds, so agents that failed together don't come back together.
- **Time limits:** a read gets 60 seconds, or 120 for the slow ones and as long as needed for a drift check (`SLOW_READS_S`). A write gets the whole setting (`LM_OPS_CICD_TIMEOUT_S` and the others), which is also the ceiling for reads.
- **The model** keeps working when one of its tools' servers is gone: it's told so, and answers with what it has.

## The circuit breaker

One per server, shared by every agent, the poller, the exporter and the dispatcher, because each job is a new process and would otherwise learn about the outage from scratch.

| State | Calls | It changes when |
|---|---|---|
| `closed` | Go out | 4 failures in a row, less than 10 minutes apart, open it |
| `open` | Are refused at once (`SERVER_UNAVAILABLE`) | The pause is over: the next call first checks `/healthz`. Healthy: half-open. Not healthy: another pause, twice as long (30 seconds at first, 2 minutes at most) |
| `half-open` | Go out | One answer closes it, one failure opens it again |

A refusal is an answer: a server that says no is working.

The state is a small file per server in `~/.local/state/lm-ops/connections`, readable only by `lmops`. It holds addresses, times and error messages, never keys. Deleting it is harmless.

## Events wait for their server

An agent that failed because a server was unavailable exits with code 75. The dispatcher then holds the event without counting the attempt: it tries again after 30 seconds, and later after a quarter of the event's age, up to 2 minutes. So the work runs at most 4 minutes after the server is back. After a day it becomes an ordinary failure (three tries, then parked).

The 5-minute monitoring run, the poller and the metrics exporter aren't held: the next run covers what one missed.

## Who notices

Every 5 minutes the monitoring agent checks all five servers, also those nobody has called. A server that hasn't worked for 10 minutes gets one push, and another when it works again. The daily digest has a line.

If the monitoring server itself is down, the agent can't send anything. Its run fails, and Healthchecks.io emails you ([`monitoring-agent.md`](monitoring-agent.md)).

## Look at it

As `lmops`, in `~/loan-manager`:

```bash
~/.local/share/lm-ops/venv/bin/python -m ops.agents.health            # one look
~/.local/share/lm-ops/venv/bin/python -m ops.agents.health --watch    # every 2 seconds
~/.local/share/lm-ops/venv/bin/python -m ops.agents.health --reset containers
```

`--reset` closes a circuit without waiting for the next check. Looking changes nothing.

## By hand, while a server is down

Starting the server again is nearly always the faster fix. If it can't wait:

| Server down | What stops | What you can do by hand |
|---|---|---|
| `cicd` | Failure analysis, reruns, new approval requests, deploys | Rerun failed jobs on [GitHub's Actions page](https://github.com/cmalili/loan-manager/actions). Approving a waiting request works there too; the agent acts on it later |
| `git` | Reviews of pull requests, release tags, the branch cleanup | Read the `Security scanners` check yourself before you merge: the merge gate doesn't depend on this server |
| `monitoring` | Pushes, incidents, the digest | Look at [Prometheus's alerts](http://localhost:19090/alerts) and [Grafana](http://localhost:13001) |
| `containers` | Deploys, rollbacks, restarts, health checks | `docker restart lmops-staging-backend` (or `-frontend`). Don't deploy by hand: only the server backs up first, tests the result and goes back if it fails |
| `iac` | Drift checks, platform applies | Plan and apply with Terraform yourself ([`platform.md`](platform.md)) |

The freeze switch needs no server: `python -m ops.events freeze on --reason "..."`.

Then write down what you did, so the audit trail has no hole:

```bash
~/.local/share/lm-ops/venv/bin/python -m ops.events --env-file ~/.config/lm-ops/events.env manual \
  --server containers --did "docker restart lmops-staging-backend" --why "backend hung, server wouldn't start"
```

It adds a line to `~/.local/state/lm-ops/audit/manual.jsonl` with the time and your user name. Secrets in the text are blanked out.

## Set it up

There are no new settings, and no server code changed: only the dispatcher restarts. The agents are started fresh for each job, so they use the new code after the pull.

1. **Stop the dispatcher** (Ctrl+C in its tab), then merge, and wait until CI is green on `master`.
2. **Update**, as `lmops` (`sudo machinectl shell lmops@`, pasted on its own, then `cd ~/loan-manager`):
   ```bash
   git pull --ff-only
   ```
3. **Look at the servers:**
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.agents.health
   ```
   Five times `yes` and `closed`.

Stopping the dispatcher first keeps the merge's own deploy for the demo.

## Demo (screenshot 2 for item 16a)

The merge itself is the work that waits: `master` is green, and the deployment agent needs the `containers` server to deploy it.

1. **Watch the servers** in a new `lmops` tab, and leave it running:
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.agents.health --watch
   ```
2. **Stop the containers server** (Ctrl+C in its tab). The watch says `NO: nothing is listening`; the circuit is still `closed`, because nobody has called it.
3. **Start the dispatcher:**
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.events --env-file ~/.config/lm-ops/events.env dispatcher
   ```
   Within about 2 minutes: `master_green ... -> deployment-agent: queued (waiting for a server: SERVER_DOWN: ...)`. The watch says `OPEN` and `calls are refused at once`. A later try fails at once with `SERVER_UNAVAILABLE`.
4. **For the push too,** leave it down for 10 to 15 minutes: `The containers server isn't working`.
5. **Start the containers server again:**
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.servers.containers --env-file ~/.config/lm-ops/containers.env
   ```
   Nothing else to do. Within 4 minutes the event runs, and the dispatcher logs `deployed ...: deployment #N succeeded; tagged staging-...`. The watch shows `closed` and `back at ..., after N min`.
6. **Screenshot 2, one image:** the dispatcher's lines (waiting, then deployed) beside the watch.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `SERVER_DOWN: Nothing is answering at ...` | That server isn't running: start it in its tab |
| `SERVER_UNAVAILABLE: The ... server keeps failing` | Its circuit is open. Start the server; calls go out after the next check, or at once after `--reset` |
| `SERVER_TIMEOUT` although the server runs | It's stuck or very slow: its terminal and audit log (`~/.local/state/lm-ops/audit/<server>.jsonl`) show the last call |
| `CONNECTION_LOST ... may have run` | The server stopped while it was writing. The agent's next run looks at the real state first |
| The server runs, but the circuit is still open | Normal until the next check; `next check` says when |
| An event shows `waiting for a server`, and every server answers | It runs at its next try, at most 4 minutes after the server came back |
| `Circuit for ...: memory only` in an agent's output | It can't write `~/.local/state/lm-ops/connections`: check the folder's owner. The agents still work, each job on its own |

## How this maps to the lessons

| Lesson point | Where |
|---|---|
| Timeouts per operation | `answer_limit`, `SLOW_READS_S` |
| Exponential backoff with jitter, for idempotent operations only | `RetryPolicy`; the server's `read_only_hint` decides what may be repeated |
| Circuit breaker per server | `CircuitBreaker`, shared between processes |
| Connection health checks | `/healthz` before a circuit half-opens, and every 5 minutes for every server |
| Tool discovery and caching | Listed once per session, and again on a new connection. Not kept between jobs: it takes 8 ms, and a stale list would hide new tools (D103) |
| Graceful degradation | The queue holds events; the model answers without the missing server; alerts go out while `cicd` is down |
| Manual fallback with an audit trail | The table above, and `ops.events manual` |
