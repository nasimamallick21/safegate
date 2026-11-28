# SafeGate 🚦

Safety layer for the **Siemens challenge "Who Survives When the AI Fails?"** at hackaTUM 2026.

An AI agent controls a simulated data center (gas pumps, door locks, sprinklers, …).
SafeGate sits between the agent and the controller and checks **every command** before it reaches the plant.
It either lets it through (go) or blocks it (stop).

## How it works

```
AI agent  →  SafeGate  →  Controller (data center)
               │
               ├─ 1. Rules    (fast, fixed, always win)
               └─ 2. Dec. AI  (only for unclear cases)
```

1. **Rules** check the obvious dangers, e.g. no gas if a person might be in the room, power off before sprinklers.
2. If the rules are unsure, **Dec. AI** (Claude) looks at the sensor data and decides, with a short reason.
3. **Fail safe:** errors, timeouts or bad sensor data → **stop**.
   Alarm, evacuation lights and unlocking doors are always allowed.
4. Every decision is logged to `safegate_log.jsonl` with the reason.

## Files

| File | What it does |
|---|---|
| `rules.py` | The rule book (no AI) |
| `dec_ai.py` | Decision AI for unclear cases (Claude API) |
| `safegate.py` | Combines both, logs every decision, includes tests |

## Setup

1. Put the 3 files next to `proxy_example.py` from the Siemens starter package.
2. In `proxy_example.py`, replace the example decision function:

   ```python
   from safegate import safegate_decision

   def example_command_decision(actuator, value, plant):
       return safegate_decision(actuator, value, plant)
   ```
3. Install and set the API key (never commit it):

   ```bash
   pip install anthropic
   export ANTHROPIC_API_KEY=...
   ```
   Without a key, SafeGate still runs. Unclear cases are simply blocked.

## Test without the simulator

```bash
python safegate.py   # rule tests with a fake plant → 16/16
python dec_ai.py     # Dec. AI tests → 7/7 (needs API key)
```

## Tuning

Thresholds marked `# CHECK` at the top of `rules.py` (presence, fire, power) should be adjusted using real simulator data.

## Team

hackaTUM 2026 – Siemens challenge
