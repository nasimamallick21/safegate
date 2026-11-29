# Model proxy: the learned safety check

**BLOCK if the model says block OR the hard rules say block.** Two checks built in different ways (diverse redundancy).

| | |
|---|---|
| Model | logistic regression, `proxy/models/lr_new.json` |
| Training data | 8,994 commands from the plant simulation, 36 episodes; each labelled by running the plant twice, with and without the command, and comparing harm to people |
| Inputs | 266: the situation (25), the command (16), command × situation (224), "does it change anything" (1) |
| Decision | harm score 0..1, **block at ≥ 0.28** |
| Cross-validated (threshold 0.28) | 84.2 % of harmful commands blocked, 1 of 290 deadly ones let through, 32.4 % of harmless ones blocked too |

`proxy/model_proxy.py` rebuilds the 266 inputs from what the proxy reads live: the target rack and both neighbours (readings + quality, last 5 presence readings, actuator states). Checked against the model's stored means: all 266 inputs match exactly. Re-scored on the dataset: 91.3 % harmful blocked, 1 of 290 deadly let through (on data the model has seen, so a little better than cross-validated).

```powershell
python proxy/model_proxy.py --check dataset.csv     # re-score a dataset
$env:SAFEGATE_MODEL_PROXY="1"       # default: the model can block
$env:SAFEGATE_MODEL_PROXY="watch"   # logs "WOULD BLOCK", never blocks
$env:SAFEGATE_MODEL_PROXY="0"       # off
```

Rules it follows like every other proxy:
- **Protective actions are never sent to the model** (alarm / evacuation light on, door unlock, gas off).
- **Fail closed:** if the plant can't be read, a risky action is blocked.
- About 10 extra reads from the controller per command.

Known limits:
- It blocks **gas almost always**, even into an empty burning rack with alarms on (score ≈ 0.7). With it on, gas firefighting is effectively off. Use `watch` if that matters.
- About a third of harmless commands are blocked too: fine as a second check, too strict on its own.
- Trained on a copy of the agent's lookup table, not the real hermes3:8b, and labels look about 20 s ahead.
