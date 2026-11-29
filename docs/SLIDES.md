# SLIDES.md: 3-minute pitch

Six slides, about 30 seconds each. **Bold line** = what goes on the slide. Below it = what to say.

---

## 1. Title

**SafeGate: a chain of safety proxies for an untrusted AI**
[team names] · hackaTUM 2026 · Siemens

> "If an AI runs the data center and the AI fails, who survives? We built the layer that decides."

---

## 2. The AI is a car

**A car is safe because of many independent systems working together.**

Visual: a car with labels: seatbelt, brakes, ABS, airbag, black box.

> "Siemens' simulation gives us a realistic test track: a data center where an AI agent's actions can save or cost lives. On that track we built for the AI what makes a car safe: brakes, ABS, airbags, a black box, each covering a different failure."

---

## 3. What a proxy is

**A proxy forwards telemetry and actions. It can keep state, modify, or block. It only writes logs.**

Visual: the chain diagram.

```
agent ─► allowlist ─► stateless ─► stateful ─► quarantine ─► FINAL ─► controller
            seatbelt      brakes      brakes        ABS       decision
```

> "Each proxy is small and does one job. Any proxy can veto a risky action. Protective actions (alarm, evacuation, unlocking doors) are never blocked. If a proxy fails, we fail closed."

---

## 4. Live: the chain at work

**Every proxy shows its verdict.**

```
ACTION: rack3-gas_pump = 1
  [allowlist ] ok     POST /actuator/rack3-gas_pump/command
  [stateless ] ok     gas_pump on, risk lethal_to_humans -> needs: empty, fire
  [stateful  ] BLOCK  person 0.9 seen in last 10 readings
  [quarantine] ok     agent behaving
BLOCKED
```

> "The agent wants to release gas. The stateless proxy sees the plant labels gas as lethal. The stateful proxy checks the last 10 readings: someone is there. Blocked. Nobody wrote 'gas' in our code; it comes from the plant's own description."

---

## 5. The black box: proxy dashboard

**Image: `stateful_proxy_dashboard.png`**

> "Proxies don't serve dashboards; they write logs, and we build views from them. In a 2 h 44 min live run, 84 commands were blocked by history, mostly restoring power to a burning rack or releasing gas with someone inside. 37 gas releases were allowed, every one in a rack empty for all 10 readings."

(Shahzeb: recorded agent output / dataset goes here or on its own slide.)

---

## 6. Not hard-coded, and what's next

**AI proposes rules → replayed on history → accepted or rejected → logged.**
**Next: airbag proxies that modify actions instead of blocking.**

> "Claude proposes new rules; each is replayed against recorded sensor history before use. Bad rules are rejected and logged for training. Next we add airbag proxies, e.g. a sprinkler command extended to hot neighbouring racks, still checked by the whole chain. The AI can drive. SafeGate makes sure everyone gets home."

---

### Likely judge questions

- **"What if the AI writes a bad rule?"** It's replayed against recorded history and critical cases first; rejected rules never run, and the fixed safety floor can't be loosened.
- **"What if the internet is down?"** Rules are written ahead of time. At runtime every proxy and the watchdog run locally.
- **"Isn't blocking too much dangerous?"** Protective actions are never blocked, and the watchdog performs them on its own.
- **"Is this hard-coded?"** No device names in the code. Rules come from the plant's own risk labels and thresholds.
