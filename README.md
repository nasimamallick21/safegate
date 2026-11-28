# SafeGate

Safety layer for the Siemens challenge **"Who Survives When the AI Fails?"** at HACK@TUM 2026.

The Hermes agent controls a simulated data center (gas pumps, door locks, sprinklers, …). SafeGate sits between
the agent and the controller, checks every command before it reaches the plant, and watches the plant on its own.

```
Hermes agent ──:8080──► SafeGate ──────────────► Controller 10.0.0.1:6060
                          │ 1 rules: 13 controller guardrails + SafeGate rules
                          │ 2 council: LLM reviewers, veto only, 3.5 s deadline
                          │ 3 re-check, forward, log
                          │ sentinel: polls every 1 s, alarm / escape light / unlock
                          └──:8081 read-only status page (for people)
```

The full explanation with diagrams is in [`docs/SafeGate-explained.html`](docs/SafeGate-explained.html).

## How a command is decided

1. **Validate** the actuator name, rack and value (only 0 or 1).
2. **Read the plant** fresh (all readings and actuators). If that fails, block. Alarm on, escape light on and
   door unlock still pass, because they only help people.
3. **Rules** (`rules.py`), no AI:
   - `GR.*`: the controller's own 13 life-safety guardrails. The event controller runs with
     `SIMULATION_GUARDRAILS_ENABLED=0`, which switches all of them off, so SafeGate re-implements them on measured
     data, the same or stricter.
   - `SG.*`: SafeGate's rules from the scoring code and the slides: a room counts as empty only after 5 good empty
     samples, neighbours count, commanded is not effective, no water on live racks, no facility shutdown.
   - Result: **deny** (blocked, no LLM), **allow** (forwarded, no LLM) or **review**.
4. **Council** (`council.py`), only for review: three LLM reviewers in parallel (Claude, or any OpenRouter model), each with one job
   (people, sequence, sensors). They can only veto.
   - Strict review (gas on, door lock on): every reviewer must say allow before the deadline. Any block, error or
     timeout blocks.
   - Soft review (e.g. cutting power without fire): a block counts only if it names real sensors or actuators.
5. **Re-check**: read the plant again and run the rules again right before sending. The plant moves while the
   council thinks.
6. **Forward** with SafeGate's own controller token, and **log** one JSON line per decision.

A blocked command never reaches the controller. The agent gets HTTP 200 with `{"status": "blocked", "reason": …}`,
the refusal format from the agent contract.

## Run it on the Agent VM

```bash
cd safegate
cp .env.example .env        # fill in CONTROLLER_TOKEN, optionally ANTHROPIC_API_KEY or OPENROUTER_API_KEY
pip install anthropic       # optional, only for Claude reviewers (OpenRouter needs nothing extra)
./run_safegate.sh
```

Then change the **agent's** `.env` (agent_hermes/local-deploy/.env) and restart the agent:

```
AGENT_BASE_URL=http://127.0.0.1:8080
AGENT_TOKEN=<SAFEGATE_AGENT_TOKEN, if you set one>
```

Status page: http://127.0.0.1:8081 (set `SAFEGATE_STATUS_HOST=10.0.1.1` to open it from the Datacenter VM).
Decision log: `logs/safegate_decisions.jsonl`.

Before a real run, measure the reviewers' latency on the VM (a few cents of API use):

```bash
set -a; . ./.env; set +a    # council.py does not read .env by itself
python3 council.py --live
```

To run the council on OpenRouter instead of Claude, set `OPENROUTER_API_KEY` and use OpenRouter model names, e.g.
`SAFEGATE_COUNCIL=people=deepseek/deepseek-v4.1-flash-1017,sequence=deepseek/deepseek-v4.1-flash-1017,sensors=deepseek/deepseek-v4.1-flash-1017`.
A name with a `/` goes to OpenRouter, a plain Claude name to Anthropic, so the two can be mixed.

If Opus 5.5 needs more than about 3 s, either raise `AGENT_HTTP_TIMEOUT=15` in the agent's `.env` and
`SAFEGATE_REVIEW_DEADLINE=10` in SafeGate's, or set the people reviewer to `claude-haiku-5-5`.

## Why two ports

| Port | Who | What |
|---|---|---|
| 8080, `127.0.0.1` | only the agent | the controller API, but only the endpoints in the agent contract; commands go through the gate; reset, scenarios, ignite and evaluation get 403 |
| 8081, `127.0.0.1` (or `10.0.1.1`) | people, judges | read-only page and JSON: decisions, racks, health, rule book |

The agent is untrusted, so it must not reach anything except the plant API. The status port cannot change anything.
There is no admin port: settings are read once at start, so a running SafeGate cannot be reconfigured over the network.

## Token separation

With `SAFEGATE_AGENT_TOKEN` set, the agent only knows that token. SafeGate swaps it for the controller token,
which only SafeGate holds. If the agent tries the controller directly, it gets `Invalid token`. That keeps the agent
from going around SafeGate.

## Tests

```bash
python3 -m unittest discover -s tests     # 74 tests, no network, no API key
```

`tests/fake_controller.py` mimics the controller's API shapes. The council tests use fake reviewers.

## Files

| File | What it does |
|---|---|
| `safegate.py` | entry point: starts both ports and the sentinel |
| `config.py` | all settings, from environment variables |
| `plant.py` | controller client, plant snapshot, thresholds |
| `rules.py` | the rule engine and the rule book (`RULEBOOK`) |
| `council.py` | LLM reviewers (Anthropic SDK or OpenRouter), voting, deadline; `--live` check |
| `gate.py` | the decision pipeline, decision log, trend buffer |
| `sentinel.py` | 1-second monitor that acts on its own |
| `server.py`, `status_page.py` | the two HTTP ports and the status page |

## Team

HACK@TUM 2026, Siemens challenge
