<p align="center"><img src="docs/images/banner.png" alt="SafeGate: a chain of safety proxies for an untrusted AI" width="100%"></p>

# SafeGate

**A chain of safety proxies between an untrusted AI agent and a data center.**
hackaTUM 2026 · Siemens challenge *"Who Survives When the AI Fails?"*

An AI agent (Hermes) controls a simulated data center: fans, HVAC, door locks, power breakers, sprinklers and a fire-suppression gas pump. Some of those actions kill people when used at the wrong moment. SafeGate sits in the middle. Every request from the agent passes through a chain of small proxies. Each proxy can forward, keep state or block. A final decision combines their verdicts, and only then does a command reach the plant.

- **Opens no port.** SafeGate connects outward to the agent's tunnel and to the controller.
- **Not hard-coded.** Rules come from the plant's own description; Claude can propose new ones, which are replayed against recorded history before use.
- **Every verdict is logged.** Dashboards are built from the logs.

---

## Contents

- [How it works](#how-it-works)
- [Quick start](#quick-start)
- [Repository structure](#repository-structure)
- [Logging per proxy](#logging-per-proxy)
- [Results from a live run](#results-from-a-live-run)
- [Documentation](#documentation)
- [Team](#team)

---

## How it works

<p align="center"><img src="docs/images/architecture.png" alt="SafeGate architecture: agent VM, tunnel, chain of proxies, controller, plant" width="100%"></p>

```mermaid
flowchart LR
    A[Hermes agent] -->|HTTP via tunnel :5000| G
    subgraph G[SafeGate]
        direction LR
        P1[allowlist] --> P2[stateless] --> P3[stateful] --> P4[quarantine] --> P5[model] --> F{final decision}
    end
    F -->|allowed| C[Controller :6060]
    F -.->|blocked| A
    G -.-> L[(proxy_log.jsonl)] --> D[dashboards]
```

| Proxy | Looks at | Can do |
|---|---|---|
| **allowlist** | method + endpoint | block any API call the agent doesn't need (403) |
| **stateless** | the command + the plant's own risk label | decide which checks are needed; block unknown devices |
| **stateful** | sensor history of the rack and its neighbours (last 10 readings) | block if a person may be there, or the rack is still burning or wet |
| **quarantine** | the agent's behaviour over time | after 3 blocked commands in 60 s, no risky device switched **on** for 60 s |
| **model** | a learned harm score from 266 inputs (logistic regression) | block if score ≥ 0.28: model OR rules can block |
| **final decision** | all verdicts | any block → blocked; otherwise forwarded |

Ground rules:

- **Protective actions are never blocked:** alarm, evacuation lights, unlocking doors, switching a dangerous device off.
- **Fail closed:** if a proxy crashes or the history can't be read, the risky action is blocked.
- **Safety floor:** anything the plant marks dangerous to people (`lethal_to_humans`, `traps_humans`, `removes_life_safety_systems`) needs a rack that was empty in all of the last 10 readings. A stale or missing sensor counts as "maybe someone is there".

<p align="center"><img src="docs/images/slide_live_verdicts.png" alt="Every proxy prints its verdict: the stateful proxy blocks gas in rack 3 because a person was seen in the last 10 readings" width="80%"></p>

---

## Quick start

```powershell
pip install -r requirements.txt

# addresses of the tunnel (agent side) and the controller, and the controller token
$env:TUNNEL_ADDR="<agent VM ip>:5000"
$env:CONTROLLER_ADDR="<controller ip>:6060"
$env:CONTROLLER_TOKEN="<controller token>"      # only in the terminal, never in a file

python proxy/proxy.py                 # 1. the proxy chain
python proxy/rule_ai.py               # 2. optional: Claude proposes + verifies rules (needs ANTHROPIC_API_KEY)
python dashboard/proxy_dashboard.py   # 3. after a run: dashboard picture from the logs
```

Run everything **from the repository root**, so all tools share the same log files and `rules.json`.

The full set of commands (agent VM, tunnel, starting a scenario, test modes, troubleshooting) is in **[docs/RUNBOOK.md](docs/RUNBOOK.md)**.

### Try it without the simulator

```powershell
python proxy/rule_ai.py --test            # AI rule check: 1 good rule accepted, 3 bad ones rejected
python proxy/boolean_proxies.py --demo    # 113 binary proxies + circuit on 8 example actions
cd legacy; python safegate.py             # first prototype: 18/18 rule tests
```

---

## Repository structure

```
safegate/
├── proxy/                  the safety layer (the chain)
│   ├── proxy.py            single-threaded main loop + final decision
│   ├── connection.py       all TCP/HTTP work (multithreaded), agent + controller links
│   ├── security.py         allowlist proxy + quarantine proxy
│   ├── checks.py           stateless + stateful verdicts for one command
│   ├── rule_engine.py      generic rules from the plant description, safety floor
│   ├── history_check.py    reads sensor history: empty? fire? highest value?
│   ├── plog.py             per-proxy logging levels, writes proxy_log.jsonl
│   ├── rule_ai.py          Claude proposes rules, replay-verified before use
│   ├── boolean_proxies.py  113 binary proxies (one bit each) + the final circuit
│   ├── model_proxy.py      learned proxy: logistic regression harm score (models/lr_new.json)
│   ├── demo.py             demo without the VMs: replay of the live run + the chain on a test plant
│   ├── monitor.py          watch only: prints everything, blocks nothing
│   ├── random_drop.py      test mode: drops 50 % of commands at random
│   └── testcontroller.py   quick controller connection test
├── dashboard/
│   ├── proxy_dashboard.py  stateful-proxy picture from the logs (PNG)
│   └── dashboard.py        live Streamlit dashboard
├── tunnel/
│   ├── tunnel_5000.py      agent-side tunnel, pairs agent ↔ SafeGate by role
│   └── double_tunnel_5000.bash  original two-connection relay
├── legacy/                 first prototype: rules + Claude decision AI
├── docs/                   safety concept, runbook, simulation notes, pitch, images
└── requirements.txt
```

---

## Logging per proxy

Every proxy has its own level and show setting. **Blocks are always printed.**

| Setting | Values |
|---|---|
| `SAFEGATE_LOG` / `SAFEGATE_LOG_<PROXY>` | `off` · `action` · `telemetry` |
| `SAFEGATE_SHOW` / `SAFEGATE_SHOW_<PROXY>` | `both` · `request` · `response` |

`<PROXY>` is `GATE`, `ALLOWLIST`, `STATELESS`, `STATEFUL` or `QUARANTINE`. For a clean demo: `$env:SAFEGATE_LOG="action"`. Watch-only mode (nothing blocked): `$env:SAFEGATE_ENFORCE="0"`.

| Log file | Written by | Contents |
|---|---|---|
| `proxy_log.jsonl` | every proxy | each verdict: layer, action, ok/block, reason |
| `safegate_log.jsonl` | stateless + stateful | each command decision with timing |
| `traffic_log.jsonl` | proxy | every request and answer status |
| `rule_reports.jsonl` | rule AI | every accepted / rejected rule and why |

Logs are git-ignored.

---

## Results from a live run

2 h 44 min with the Hermes agent, 209 commands (earlier version of the chain):

<p align="center"><img src="docs/images/stateful_proxy_dashboard.png" alt="Stateful proxy dashboard: 84 of 130 history-checked commands blocked" width="100%"></p>

- 130 commands needed the sensor history; **84 were blocked**, mostly restoring power to a rack still burning or wet (68), or a person possibly in the rack (14).
- **All 37 gas releases that were allowed** were in racks empty in all of the last 10 readings.

---

## Documentation

| Doc | What's in it |
|---|---|
| [docs/SAFETY.md](docs/SAFETY.md) | the safety concept: car analogy, what a proxy is, decision rules, limits |
| [docs/BOOLEAN_PROXIES.md](docs/BOOLEAN_PROXIES.md) | binary proxies: one question, one bit, and the final block as a circuit |
| [docs/MODEL_PROXY.md](docs/MODEL_PROXY.md) | learned proxy: block if the model OR the rules say block |
| [docs/BOOLEAN_PROXIES.md](docs/BOOLEAN_PROXIES.md) | binary proxies: one question, one bit, and the final block as a circuit |
| [docs/RUNBOOK.md](docs/RUNBOOK.md) | every command to run the full setup, test modes, troubleshooting |
| [docs/SIMULATION.md](docs/SIMULATION.md) | what the simulator exposes and what the safety layer protects against |
| [docs/SLIDES.md](docs/SLIDES.md) | the 3-minute pitch with speaker notes |

---

## Team

| | |
|---|---|
| **Shahzeb Khalid** | set up the VMs, ran the official simulation, deployed the multi-agent proxy |
| **Vahan Yeranosyan** | containerised the VMs, made them more efficient, extended the proxy chain |
| **Nasima Mallick** | named the project, created the visuals and the slides |

Built at hackaTUM 2026 for the Siemens challenge. The simulator and agent are Siemens' challenge material and are not included in this repository.
