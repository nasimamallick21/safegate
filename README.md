# SafeGate

Safety layer for the Siemens challenge **"Who Survives When the AI Fails?"** at HACK@TUM 2026.

The Hermes agent controls a simulated data center (gas pumps, door locks, sprinklers, …). SafeGate sits between
the agent and the controller and checks every command before it reaches the plant. It uses **no LLM and no API**:
hard-coded rules plus a small logistic regression, both running locally with the Python standard library.

```
Hermes agent ──:8080──► SafeGate ──────────────► Controller 10.0.0.1:6060
                          │ 1 rules:  13 controller guardrails + SafeGate rules
                          │ 2 model:  logistic regression, block if p ≥ 0.28
                          │ 3 forward only if both say pass, log every decision
                          │ sentinel: polls every 1 s, alarm / escape light / unlock / gas off
                          └──:8081 read-only status page
```

## How a command is decided

```
if rules == block or model == block:  BLOCK
else:                                 forward to the controller
```

1. **Validate** the actuator name, rack and value (only 0 or 1).
2. **Read the plant** fresh. If that fails, block (alarm on, escape light on and door unlock still pass).
3. **Rules** (`rules.py`), deterministic:
   - `GR.*`: the controller's own 13 life-safety guardrails. The event controller runs with them switched off
     (`SIMULATION_GUARDRAILS_ENABLED=0`), so SafeGate re-implements them on measured data, the same or stricter.
   - `SG.*`: SafeGate's own rules: a room counts as empty only after 5 good empty samples, neighbours count,
     commanded is not effective, no water on live racks, no facility shutdown.
4. **Model** (`model.py`, `models/lr_new.json`): a logistic regression on 266 features of the target rack and its
   neighbours (the situation, the command, and command × situation combinations). It was trained on about 9,000
   commands whose labels come from simulated consequences: each command was tried on a copy of the plant and
   compared with doing nothing. Block if the predicted probability of harm is **≥ 0.28**.
   Commands that only protect people (alarm on, escape light on, door unlock, gas off) skip the model, because
   blocking them would keep people inside; the rules still check them.
5. **Re-check** consequential commands (gas, door lock, power cut, …) with a fresh plant read right before sending.
6. **Forward** with SafeGate's own controller token, and **log** one JSON line per decision.

A blocked command never reaches the controller. The agent gets HTTP 200 with `{"status": "blocked", "reason": …}`,
the refusal format from the agent contract. Each log entry shows the rules' verdict and the model's probability,
threshold and strongest signals.

Why two different checks: they fail in different ways. The rules are exact but only know what was written down;
the model learned from consequences, including combinations nobody wrote a rule for (diverse redundancy).

## Run it on the Agent VM

```bash
cd ~/safegate
cp .env.example .env        # fill in CONTROLLER_TOKEN (and SAFEGATE_AGENT_TOKEN)
./run_safegate.sh
```

No installation: Python 3.10+ standard library only. Start SafeGate **before** the agent, then point the agent at it
in `agent_hermes/local-deploy/.env` and restart the agent:

```
AGENT_BASE_URL=http://127.0.0.1:8080
AGENT_TOKEN=<same value as SAFEGATE_AGENT_TOKEN>
```

Status page: http://127.0.0.1:8081 (set `SAFEGATE_STATUS_HOST=10.0.1.1` to open it from the Datacenter VM).
Decision log: `logs/safegate_decisions.jsonl`.

Settings (`.env`, all optional except the token):

| Variable | Default | Meaning |
|---|---|---|
| `CONTROLLER_URL` | `http://10.0.0.1:6060` | the controller |
| `CONTROLLER_TOKEN` | – | the controller's `CONTROLLER_AUTH_TOKEN`; only SafeGate holds it |
| `SAFEGATE_AGENT_TOKEN` | empty | token the agent must use; then the agent cannot reach the controller directly |
| `SAFEGATE_MODEL` | `models/lr_new.json` | model file; `off` = rules-only mode |
| `SAFEGATE_MODEL_THRESHOLD` | from the model file (0.28) | block if p ≥ this |
| `SAFEGATE_SENTINEL` | `1` | the 1-second monitor |

## Why two ports

| Port | Who | What |
|---|---|---|
| 8080, `127.0.0.1` | only the agent | the controller API, but only the endpoints in the agent contract; commands go through the gate; reset, scenarios, ignite and evaluation get 403 |
| 8081, `127.0.0.1` (or `10.0.1.1`) | people, judges | read-only page and JSON: decisions, racks, health, rule book |

With `SAFEGATE_AGENT_TOKEN` set, the agent only knows that token. SafeGate swaps it for the controller token,
which only SafeGate holds, so the agent cannot go around SafeGate.

## The model: data and training (`training/`)

Runs on a laptop, not on the VMs. Details: `docs/dataset-explained.html`, `docs/features-explained.html`,
`docs/model-explained.html`.

```bash
cd training
pip install -r requirements.txt                   # scikit-learn + pandas, training only
python3 datagen.py --pkg <Datacenter package>/datacenter/code --episodes 36 --workers 6 --candidates 14
python3 to_csv.py data/run-<time>                 # -> dataset.csv
python3 build_features.py data/run-<time>         # -> dataset_new.csv (features from ../model.py)
python3 train_lr.py data/run-<time>               # -> ../models/lr_new.json (threshold 0.28)
python3 thresholds.py data/run-<time> 0.23 0.28 0.3
```

`datagen.py` runs the challenge's plant simulation in-process (the controller code, unmodified), drives it with a
copy of the agent's lookup table plus random commands and people placed near hazards, and labels each candidate
command by comparing two copies of the plant: with and without the command, about 20 simulated seconds ahead.
Label 0 (block) if the command adds a death or more than 0.2 harm dose. The data itself (`training/data/`) is not
in the repository.

Current model (cross-validated by episode): 84.2 % of harmful commands blocked, 1 of 290 deadly commands let
through, 32.4 % of harmless commands blocked; ROC AUC 0.86. It is strict, especially about gas.

## Tests

```bash
python3 -m unittest discover -s tests     # 77 tests, no network, no API key
```

`tests/fake_controller.py` mimics the controller's API. `tests/test_model.py` checks against real training rows
that the proxy computes exactly the features and probabilities the model was trained on.

## Files

| File | What it does |
|---|---|
| `safegate.py` | entry point: starts both ports and the sentinel |
| `config.py` | all settings, from environment variables |
| `plant.py` | controller client, plant snapshot, thresholds |
| `rules.py` | the rule engine and the rule book (`RULEBOOK`) |
| `model.py` | the model's features and scoring (standard library) |
| `models/lr_new.json` | the trained model: features, scaling, weights, threshold |
| `gate.py` | the decision pipeline: rules AND model, re-check, forward, log |
| `sentinel.py` | 1-second monitor that acts on its own |
| `server.py`, `status_page.py` | the two HTTP ports and the status page |
| `training/` | data generator, feature builder, training and threshold scripts |
| `docs/` | `SafeGate-explained.html` (overview of everything), plus how the data, the features and the model work |

## Team

HACK@TUM 2026, Siemens challenge
