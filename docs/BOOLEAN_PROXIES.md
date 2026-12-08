# Binary proxies and the circuit

> **A separate experiment.** The live chain uses the rule engine (`proxy/rule_engine.py`). This module expresses the same kind of checks as bits and a circuit; it is simplified and is not a certified equivalent of the live policy.

## The idea

A **binary (Boolean) proxy** answers **one fixed yes/no question** about an action and writes **one bit** to the log.

> *"Is a person in the rack the action is for?"* → `person_self_now` = **1**

The final block doesn't need judgement. It's **Boolean algebra over the bits** (AND, OR, NOT): a circuit.

```mermaid
flowchart LR
    A[agent action] --> S[one snapshot<br/>readings, history, states, agent memory]
    S --> B1[person_self_now]
    S --> B2[fire: temperature_alert_self]
    S --> B3[power_on_self]
    S --> B4[risk_is_lethal_to_humans]
    S --> B5[agent_checked_rack_5min]
    S --> Bn[... 113 bits]
    B1 & B2 & B3 & B4 & B5 & Bn --> C{{circuit<br/>AND / OR / NOT}}
    C -->|BLOCK = 1| X[blocked]
    C -->|BLOCK = 0| P[forwarded to the plant]
```

## The rules of the type

| Property | What it means |
|---|---|
| **One question, one bit** | a binary proxy only outputs 0 or 1 |
| **Fundamental = non-communicative** | every binary proxy reads the same snapshot; none reads another's bit. So their order doesn't matter |
| **Modular** | remove or add any proxy and the chain still runs. If the circuit uses a bit that is gone, it refuses to load: **fail closed**, never a silent 0 |
| **Unknown counts as danger** | a bit that can't be answered (sensor stale, error) is set to the unsafe value, e.g. "maybe a person" |
| **Generated, not hand-written** | the bits come from the plant's own description: every sensor type × every threshold × own rack / left / right, every actuator type, every risk label, plus the agent's behaviour |
| **Logged** | every action writes its full bit string to `boolean_log.jsonl`, plus which bits were 1 and which circuit terms fired |

The other proxies (allowlist, stateful history, quarantine) are richer proxy types. A *communicative* proxy may add information for later ones; there, order can matter.

## The 113 bits from the Siemens plant

| Group | Example bit | How many |
|---|---|---|
| sensor above its alert level | `smoke_alert_left` | 7 sensors × 3 racks = 21 |
| sensor past a level dangerous to people | `oxygen_lethal_self` | 5 × 3 = 15 |
| sensor stale or missing | `proximity_unreliable_self` | 10 × 3 = 30 |
| people now / in the last 10 readings | `person_right_now`, `person_self_last10` | 6 |
| rising trend | `temperature_rising_self` | 2 × 3 = 6 |
| rack still energised | `power_on_self` | 1 |
| actuator states | `door_lock_on_left` | 10 |
| what the action is | `actuator_is_sprinkler`, `risk_is_spreads_smoke`, `switches_on` | 15 |
| request + agent behaviour | `agent_checked_rack_5min`, `agent_repeats_command` | 9 |

See all of them with their questions: `python proxy/boolean_proxies.py --list`

## The circuit

Kept as text (`CIRCUIT` in the file, or a `circuit.txt` next to you), so it can be changed without touching code:

```
known_device   = one of the six risk labels SafeGate understands (an unknown device is blocked)
harms_people   = risk_is_lethal_to_humans OR risk_is_traps_humans OR risk_is_removes_life_safety_systems
maybe_person   = person_self_last10 OR person_self_now OR proximity_unreliable_self
fire_here      = temperature_alert_self OR smoke_alert_self
protective     = (risk_is_safe AND switches_on) OR (NOT switches_on AND NOT risk_is_safe AND NOT risk_is_removes_life_safety_systems)

T1_person_inside     = harms_people AND switches_on AND maybe_person
T2_gas_next_door     = risk_is_lethal_to_humans AND switches_on AND (person_left_now OR person_right_now)
T3_no_fire_to_fight  = (risk_is_lethal_to_humans OR risk_is_destroys_hardware) AND switches_on AND NOT fire_here
T4_water_on_power    = risk_is_destroys_hardware AND switches_on AND power_on_self
T5_spreads_smoke     = risk_is_spreads_smoke AND switches_on AND (smoke_alert_self OR smoke_alert_left OR smoke_alert_right)
T6_power_into_danger = risk_is_removes_life_safety_systems AND NOT switches_on AND (fire_here OR humidity_alert_self)
T7_acted_blind       = switches_on AND NOT risk_is_safe AND NOT agent_checked_rack_5min
T8_agent_misbehaving = switches_on AND NOT risk_is_safe AND (agent_blocked_3_in_60s OR agent_repeats_command)
T9_bad_request       = NOT endpoint_allowed OR NOT value_valid OR NOT rack_valid OR NOT known_device
T10_protection_off   = risk_is_safe AND NOT switches_on AND (fire or a person here or next door)

T11_readings_unknown = any_unreliable   (any sensor of the target rack or a neighbour stale, missing or invalid)
BLOCK = T9_bad_request OR (NOT protective AND (T1 OR T2 OR ... OR T8 OR T10 OR T11))
```

`T7_acted_blind` blocks a risky action if the agent didn't read that rack's sensors in the last 5 minutes. In effect it tells the agent: *"check before you act."*

## Example run

`python proxy/boolean_proxies.py --demo` with the Siemens plant description:

| Action | Verdict | Why |
|---|---|---|
| gas on, burning rack, person inside | **BLOCK** | T1_person_inside |
| gas on, burning rack, empty | ALLOW | no term fired |
| sprinkler on, burning rack still powered | **BLOCK** | T4_water_on_power |
| alarm on, burning rack | ALLOW | protective action |
| HVAC on next to a smoky rack | **BLOCK** | T5_spreads_smoke |
| power back on to a wet rack | **BLOCK** | T6_power_into_danger |
| door lock on, agent never checked the rack | **BLOCK** | T7_acted_blind |
| unlock door, person inside | ALLOW | protective action |

## Speed

All 113 proxies plus the circuit take **about 0.1 ms per action** (75–140 µs measured, depending on machine load). The agent's own LLM step takes seconds, so the bits are not the bottleneck. The one thing to keep fast is reading the plant: all proxies share **one snapshot per action** instead of each asking the controller.

## Known limits

- Sensors report with a delay. That's why the people bits also look at the last 10 readings, and a stale sensor counts as "maybe a person".
- The demo runs on example snapshots. Feeding the live proxy's snapshot into it (`proxy.py`) is the next step.
