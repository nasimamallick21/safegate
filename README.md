<p align="center"><img src="docs/images/banner.png" alt="SafeGate: a chain of safety proxies for an untrusted AI" width="100%"></p>

<h1 align="center">SafeGate</h1>

<p align="center">
<b>A chain of safety proxies between an untrusted AI agent and a data center.</b><br>
Built at <b>hackaTUM 2026</b> for the Siemens challenge <i>"Who Survives When the AI Fails?"</i>
</p>

<p align="center">
<img alt="Python 3.10+" src="https://img.shields.io/badge/python-3.10%2B-3776AB">
<img alt="core: standard library only" src="https://img.shields.io/badge/core-stdlib%20only-2ea44f">
<img alt="hackaTUM 2026" src="https://img.shields.io/badge/hackaTUM-2026-FFB547">
</p>

---

An AI agent controls a simulated data center: fans, HVAC, door locks, power breakers, sprinklers and a fire-suppression gas pump. Used at the wrong moment, some of these kill people: gas into a rack with someone inside, a locked door during a fire, power back on in a rack that is still wet.

> **Research prototype.** SafeGate was built and tested against a plant *simulation*. It is not certified and must not be used to control real equipment.

**SafeGate sits between the agent and the plant.** Every command passes a chain of small, separate checks (proxies), meant to stop unsafe commands in the simulation. Any one of them can block a command; valid protective actions (alarm, unlocking a door, stopping gas, …) always pass.

<p align="center"><img src="docs/images/demo_chain.png" alt="Terminal output of the demo: gas into a burning rack with a person inside is blocked by the stateful proxy and the model; the alarm and unlocking the door are allowed" width="85%"></p>

## Highlights

| Feature | What it means |
|---|---|
| 🧱 **5 proxies + 1 final decision** | allowlist → stateless → stateful → quarantine → model. Any proxy can veto. |
| 🏭 **Rules from the plant itself** | "gas is lethal" comes from the plant's own risk labels, not from our code. |
| 🤖 **AI-written rules, tested first** | Claude proposes rules; each one is replayed on recorded history and rejected if it could risk a person. |
| 📈 **Learned check** | logistic regression on 266 inputs: blocks **84.2 %** of harmful commands, **1 of 290** deadly ones let through (cross-validated). |
| 🔢 **113 binary proxies** | a separate experiment: one yes/no question each, combined in one Boolean circuit (AND / OR / NOT). Not part of the live chain. |
| 📒 **Every verdict logged** | one log line per proxy and command; dashboards are built from the logs. |
| 🚦 **Tested live (earlier version)** | **209** real agent commands at the hackathon, **95** blocked before they reached the plant. That run used the chain before quarantine and the model were added. |

---

## Try it in 30 seconds

No simulator, no VM, no API key. The core uses only the Python standard library.

```bash
git clone https://github.com/nasimamallick21/safegate.git
cd safegate
python proxy/demo.py chain             # the full chain on a test plant (the screenshot above)
python proxy/boolean_proxies.py --demo # 113 binary proxies + the circuit on 8 example actions
python proxy/rule_ai.py --test         # rule checker: 1 good rule accepted, 3 bad ones rejected
python -m unittest discover tests      # 97 regression tests for the safety logic
```

---

## How it works

<p align="center"><img src="docs/images/architecture.png" alt="SafeGate architecture: agent VM, tunnel, chain of proxies, controller, plant" width="100%"></p>

```mermaid
flowchart LR
    A[AI agent] -->|HTTP via tunnel| G
    subgraph G[SafeGate]
        direction LR
        P1[allowlist] --> P2[stateless] --> P3[stateful] --> P4[quarantine] --> P5[model] --> F{final decision}
    end
    F -->|allowed| C[plant controller]
    F -.->|blocked| A
    G -.-> L[(proxy_log.jsonl)] --> D[dashboards]
```

| Proxy | Looks at | Blocks when |
|---|---|---|
| **allowlist** | method + endpoint | the agent calls an API it doesn't need (403) |
| **stateless** | the command + the plant's risk label | the device is unknown; otherwise decides which checks are needed |
| **stateful** | last 10 sensor readings of the rack and its neighbours | a person may be there, or the rack is still burning or wet |
| **quarantine** | the agent's behaviour over time | 3 blocks in 60 s → no risky device switched on for 60 s |
| **model** | harm score from 266 inputs (logistic regression) | score ≥ 0.28 |
| **final decision** | all verdicts | any proxy said block |

**Ground rules**

- **Valid protective actions are never blocked:** alarm, evacuation lights, unlocking doors, switching a dangerous device off, as long as the request itself is valid (a known rack and device, value 0 or 1).
- **Fail closed:** if a proxy crashes or the history can't be read, the risky action is blocked. Missing or bad-quality readings count as *unknown*: they never prove "no fire", and never prove "fire" either.
- **Only 0 or 1:** a command value like `0.5` is refused before any proxy has to interpret it. Unknown racks and devices with an unknown risk label are blocked.
- **The model never guesses:** if any reading it needs is missing or not good, the model blocks instead of scoring incomplete data.
- **The AI can't loosen the floors:** a proposed rule that would add conditions to a protective action, or restore power to a burning, wet or unknown rack, is rejected; the fixed floors apply whatever the rules say.
- **Off is not automatically safe:** switching an alarm off, or turning a rack's power back on, needs a rule; without one it is blocked. Power only comes back to a rack confirmed not burning **and** not wet; this is a fixed floor no rule can loosen.
- **No repeated commands:** if the controller doesn't answer a command in time, SafeGate does not send it again. It answers the agent with `504` and `"outcome": "unknown"`, so the agent knows to read the actuator state before retrying.
- **No water on live power:** a sprinkler only switches on in a rack whose power is known to be off. Like the other floors, no rule can loosen this.
- **Rules can't invent checks:** a rule file is validated when it is loaded, and a check SafeGate doesn't know never counts as passed.
- **Logs hide credentials:** SafeGate's own prints and `traffic_log.jsonl` hide tokens, cookies and every URL query value, the same way the tunnel does.
- **Safety floor:** anything the plant marks dangerous to people needs a rack that was empty in all of the last 10 readings. A stale or missing sensor counts as "maybe someone is there". The AI rule writer cannot loosen this.
- **Opens no port:** SafeGate connects outward to the agent's tunnel and to the controller.

More: [safety concept](docs/SAFETY.md) · [binary proxies](docs/BOOLEAN_PROXIES.md) · [model proxy](docs/MODEL_PROXY.md)

---

## Results

### Live run with the agent

<p align="center"><img src="docs/images/stateful_proxy_dashboard.png" alt="Stateful proxy dashboard: 209 agent commands, 130 checked against history, 84 blocked by history, 37 gas releases allowed" width="100%"></p>

- **209** agent commands, **95** blocked. This run used an earlier version of the chain (without quarantine and model).
- **84** blocked by the sensor history, mostly restoring power to a rack that was still burning or wet, or releasing gas with someone possibly inside.
- **All 37 gas releases the stateful proxy allowed** went into racks that were empty in all of the last 10 readings.

### Learned check (logistic regression)

| Metric | Result |
|---|---|
| Training data | 8,994 commands from the plant simulation, 36 episodes in 9 scenarios. Each command was tried on two copies of the plant, with and without it, and labelled by whether it added harm to people within ~20 s. |
| Harmful commands blocked | **84.2 %** (cross-validated by episode, threshold 0.28) |
| Deadly commands let through | **1 of 290** |
| ROC AUC | **0.860** |
| Trade-off | 32.4 % of harmless commands are blocked too. We accept false alarms; a missed deadly command is worse. |

These are **simulation results**, and somewhat optimistic: the 0.28 threshold was chosen on the same cross-validated predictions the numbers are reported on. They come from our training pipeline (on the [`dev` branch](../../tree/dev)). The training data and out-of-fold predictions are not in this repository, so the numbers can't be reproduced from `main` alone, and they say nothing about a real data center. Details and limits: [docs/MODEL_PROXY.md](docs/MODEL_PROXY.md).

---

## Running it against the simulator

The simulator and agent are Siemens challenge material and are **not** in this repository.

```powershell
pip install -r requirements.txt

$env:TUNNEL_ADDR="<agent VM ip>:5000"
$env:CONTROLLER_ADDR="<controller ip>:6060"
$env:CONTROLLER_TOKEN="<controller token>"      # set in the terminal only, never in a file

python proxy/proxy.py                 # the proxy chain
python proxy/rule_ai.py               # optional: Claude proposes + verifies rules (needs ANTHROPIC_API_KEY)
python dashboard/proxy_dashboard.py   # after a run: dashboard picture from the logs
streamlit run dashboard/dashboard.py  # live view
```

On the agent side, `tunnel/tunnel_5000.py` prints only HTTP request and status lines (`TUNNEL_DEBUG=1` prints every line; credentials are hidden either way: authorization and cookie headers, Bearer/Basic values, token/password JSON fields and **every** URL query value or form value, also when a line is split across network reads) and listens on `TUNNEL_BIND` (default `0.0.0.0`; set it to one interface on a shared network). It accepts only two peers: SafeGate from `PROXY_IP` (required) and the agent from `AGENT_IPS` (default: this machine); every other connection is refused. This is address-based only, not authentication: on an untrusted network, put the link behind a VPN or TLS with client certificates.

Run everything from the repository root: `rules.json` and the logs are read from the folder you start in (override the rules file with `SAFEGATE_RULES`). Every command, test mode and troubleshooting tip is in **[docs/RUNBOOK.md](docs/RUNBOOK.md)**.

### Logging per proxy

Every proxy has its own level; **blocks are always printed**.

| Setting | Values |
|---|---|
| `SAFEGATE_LOG` / `SAFEGATE_LOG_<PROXY>` | `off` · `action` · `telemetry` |
| `SAFEGATE_SHOW` / `SAFEGATE_SHOW_<PROXY>` | `both` · `request` · `response` |
| `SAFEGATE_MODEL_PROXY` | `1` (block) · `watch` (log only) · `0` (off) |

`<PROXY>` is `GATE`, `ALLOWLIST`, `STATELESS`, `STATEFUL`, `QUARANTINE` or `MODEL`. Watch-only mode (nothing blocked): `SAFEGATE_ENFORCE=0`.

| Log file | Contents |
|---|---|
| `proxy_log.jsonl` | every verdict of every proxy: layer, action, ok/block, reason |
| `safegate_log.jsonl` | each command decision with timing |
| `traffic_log.jsonl` | every request and answer status |
| `rule_reports.jsonl` | every accepted / rejected AI rule and why |

Logs are git-ignored.

---

## Repository structure

```
safegate/
├── proxy/                    the safety layer
│   ├── proxy.py              main loop + final decision
│   ├── connection.py         TCP/HTTP links to the agent tunnel and the controller
│   ├── security.py           allowlist proxy + quarantine proxy
│   ├── checks.py             stateless + stateful verdicts for one command
│   ├── rule_engine.py        generic rules from the plant description + safety floor
│   ├── history_check.py      sensor history: empty? fire? highest value?
│   ├── model_proxy.py        logistic regression harm score (models/lr_new.json)
│   ├── boolean_proxies.py    113 binary proxies + the Boolean circuit
│   ├── rule_ai.py            Claude proposes rules, replay-verified before use
│   ├── plog.py               per-proxy logging
│   ├── demo.py               runs without the simulator
│   └── monitor.py · random_drop.py · testcontroller.py   test tools
├── dashboard/                dashboards built from the logs
├── tunnel/                   agent-side tunnel
├── legacy/                   first prototype (rules + an LLM decision step), kept for reference
├── tests/                    97 regression tests (standard library only)
├── docs/                     safety concept, runbook, model, binary proxies, slides, images
└── requirements.txt
```

---

## Team

| Member | Contribution |
|---|---|
| **Shahzeb Khalid** | VMs and the official simulation, multi-agent proxy deployment, dataset and logistic regression model |
| **Vahan Yeranosyan** | containerised VMs, the proxy chain, binary proxies, demo |
| **Nasima Mallick** | project name, per-proxy logging, model proxy integration, docs and visuals |

Pitch slides: [docs/SafeGate_slides.pdf](docs/SafeGate_slides.pdf)

Built at hackaTUM 2026 (TUM Garching, 27–29 Nov 2026) for the Siemens challenge. The exact version we submitted is tagged [`hackatum-submission`](../../tree/hackatum-submission).
