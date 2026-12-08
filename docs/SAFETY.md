# SAFETY.md: how SafeGate thinks about safety

## 1. The car analogy

The AI agent is a **car**: powerful, fast, useful, and dangerous when it makes a mistake.

Siemens' simulation is the test track: a data center where the agent's actions can save or cost lives, with realistic hazards, people and sensors. On that track we build the same idea as in a car: several **separate** checks, each aimed at a different failure:

| In a car | In SafeGate | What it covers |
|---|---|---|
| Seatbelt (always on, passive) | **allowlist proxy** | The agent can only use the API it needs. Anything else never reaches the controller |
| Brakes | **stateless + stateful proxies** | Dangerous commands are stopped, based on the plant's risk labels and the sensor history |
| ABS (steps in when the wheels keep slipping) | **quarantine proxy** | An agent that keeps trying dangerous things loses the right to switch on risky devices for a while |
| Airbag (acts, doesn't just stop) | **modifier proxies** (proposed) | Instead of only blocking, change an action into a safer or stronger one |
| Black box | **logs + dashboards** | Every verdict of every proxy is recorded and can be reviewed |

A single brake can fail; several different checks make it less likely that one failure gets through. They are not fully independent, though: they read the same sensors and run in the same process, so a shared problem (wrong sensor data, a crash) can affect several at once. That is why SafeGate fails closed.

## 2. What a proxy is

> **A proxy is a component that forwards telemetry and actions. It may keep state, modify an action, or block it.**

- **Telemetry** (sensor readings, history, actuator states) is mostly forwarded. A proxy can keep its own record of it, e.g. the history of heat in every rack, for better decisions later.
- **Actions** (actuator commands) are checked. A proxy can forward them, block them, or (modifier proxies) change them.
- **Every proxy writes logs.** It does not serve a dashboard or open a port. Logs are collected into `proxy_log.jsonl` (or a database) and visualized separately.

## 3. The chain

```
agent request
   │
   ├─► allowlist   : is this an allowed endpoint?
   ├─► stateless   : what is this device's risk? which checks are needed?
   ├─► stateful    : what does the sensor history say? (person? fire? wet?)
   ├─► quarantine  : has this agent been acting dangerously?
   ├─► model       : logistic regression harm score (blocks if ≥ 0.28 or if telemetry is incomplete)
   │
   └─► final decision proxy: collects all verdicts
          any BLOCK  → blocked, never reaches the controller
          all ok     → forwarded to the controller
```

Separate from the live chain: `proxy/boolean_proxies.py`, an experiment that expresses the checks as 113 one-bit proxies and a Boolean circuit ([BOOLEAN_PROXIES.md](BOOLEAN_PROXIES.md)).

Rules for the final decision:

1. **Any single block blocks** a risky action. Proxies can veto, never overrule each other.
2. **Protective actions are never blocked**: alarm, evacuation light, unlocking doors, switching a dangerous device off, for valid requests (known rack and device, value 0 or 1).
3. **Fail closed**: if a proxy crashes or the history cannot be read, the risky action is blocked.
4. **Fixed safety floor**: a device the plant marks dangerous to people (`lethal_to_humans`, `traps_humans`, `removes_life_safety_systems`) can only be switched on in a rack that is empty in all of the last 10 readings. A stale or missing sensor counts as "maybe someone is there".

## 4. Not hard-coded

No device is hard-coded in the code. Rules name device *types* (like `gas_pump`), but which types exist, how risky they are, and therefore what each rule demands, all come from the plant's own description: risk labels, effect descriptions and thresholds from `/capabilities`. A different plant gives different rules without code changes.

Rules can also change over time:

1. Claude proposes rules from the plant description and recent decisions (`rule_ai.py`).
2. Each rule is **replayed** against recorded sensor history and critical cases (person in a burning rack, broken presence sensor, …).
3. A rule that would allow a risky action while someone may be present is rejected.
4. Every accepted and rejected rule is written to `rule_reports.jsonl`, a record for review and future training.

The AI can propose. It can never loosen the safety floor.

## 5. Modifier proxies: the airbag idea (proposed, not built)

Blocking is not always the best answer. Sometimes the safe move is to **change** the action:

- **Sprinkler proxy:** if a rack is burning and its neighbours are hot, a sprinkler command for one rack is extended to the neighbouring racks too, to stop the spread.
- The agent is not stopped; its action is made stronger where the danger is.

A modified action still goes through the whole chain. The extended sprinkler command is checked for every rack it now touches. A modifier can never bypass the safety floor or turn a protective action into a dangerous one.

## 6. What we observed

From live sessions with the Hermes agent (209 commands, earlier version of the chain):

- 130 commands needed the sensor history; **84 of them were blocked**.
- Main reasons: the rack was still burning or wet (68), or a person may have been in the rack (14).
- **All 37 gas releases the stateful proxy allowed went into racks empty in all of the last 10 readings.**

Dashboard: [`docs/images/stateful_proxy_dashboard.png`](images/stateful_proxy_dashboard.png), made with `python dashboard/proxy_dashboard.py`.

## 7. Known limits

- The chain blocks bad actions; it cannot do good ones on its own. Protective actions are never blocked, but someone (the agent or a person) still has to send them.
- The fixes made after the hackathon have been tested with unit tests and a fake plant, not yet against the real simulator.
- Thresholds come from the plant description; a real deployment should tune its margins to its own sensors.
- Modifier proxies (the airbag idea) are designed but not built.
- The learned proxy (logistic regression, `proxy/model_proxy.py`) is built and active. It can only veto, never approve, and it blocks when the plant can't be read completely. Its numbers come from the plant simulation, not from a real data center.
- The 113 binary proxies (`proxy/boolean_proxies.py`) are a demonstration of the circuit idea; the live chain uses the rule engine.
