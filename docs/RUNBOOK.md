# RUNBOOK: running SafeGate end to end

Every command needed for a full run, in order. Replace `<…>` with real values. **Never paste tokens or API keys into files or chats**; set them in the terminal only.

## 0. The machines and ports

| What | Where | Port |
|---|---|---|
| Controller API (the simulated plant) | controller VM | `6060` |
| Plant dashboard (Siemens) | controller VM | `8000` |
| Tunnel (agent side) | agent VM | `5000` |
| Ollama (agent's LLM) | agent VM | `11434` |
| SafeGate | your laptop | **none**: it only connects outward |

```
agent ──► localhost:5000 (tunnel) ◄── SafeGate ──► controller:6060
```

The agent believes `localhost:5000` is the plant. The tunnel pairs the agent's connection with SafeGate's, so every request passes through SafeGate.

After a Wi-Fi change, the IPs change: update `TUNNEL_ADDR`, `CONTROLLER_ADDR` and `PROXY_IP`. If the event Wi-Fi isolates devices, use a hotspot.

## 1. Agent VM

**Tunnel** (start it before the agent):

```bash
PROXY_IP=<SafeGate laptop ip> python3 tunnel/tunnel_5000.py
```

It pairs connections by role (one agent + one SafeGate), so answers never get swapped.

**Agent settings** (in the agent's `.env`):

```
AGENT_BASE_URL=http://localhost:5000
AGENT_TOKEN=<the controller token>
```

Use the official model `hermes3:8b`. Smaller models (3b and below) connected fine but sent no commands at all.

**Check the agent:**

```bash
cd ~/Desktop/hackatum_agent/agent_hermes/local-deploy
./status.sh
ls logs/
tail -50 logs/$(ls -t logs | head -1)/agent.out.log
tail -30 logs/$(ls -t logs | head -1)/agent.err.log
```

A healthy start says `connected: 10 racks`. `connected: 0 racks` means the agent got the wrong answer to its `/capabilities` request; see Troubleshooting.

## 2. Start a scenario

```bash
curl -sS -H "Authorization: Bearer $CONTROLLER_TOKEN" -H "Content-Type: application/json" \
  -X POST http://<controller ip>:6060/simulate/scenario \
  -d '{"name":"occupied_fire","seed":42}'
```

Use the **same seed** for a run without SafeGate and a run with it, so the two are comparable.

## 3. SafeGate laptop

PowerShell, one window per tool, all from the repository root:

```powershell
$env:TUNNEL_ADDR="<agent VM ip>:5000"
$env:CONTROLLER_ADDR="<controller ip>:6060"
$env:CONTROLLER_TOKEN="<controller token>"

python watchdog/safety_watchdog.py   # window 1: start first
python proxy/proxy.py                # window 2: the proxy chain
```

Optional:

```powershell
$env:ANTHROPIC_API_KEY="<key>"       # only in the terminal
python proxy/rule_ai.py              # Claude proposes rules once, they're replayed, saved to rules.json
python proxy/rule_ai.py --every 300  # repeat every 5 minutes
```

The proxy reloads `rules.json` by itself and prints `rules: loaded …`.

**Check the controller connection first:**

```powershell
curl.exe -H "Authorization: Bearer $env:CONTROLLER_TOKEN" http://<controller ip>:6060/health
python proxy/testcontroller.py
```

## 4. Dashboards

```powershell
python dashboard/proxy_dashboard.py                        # picture from proxy_log.jsonl
python dashboard/proxy_dashboard.py --log safegate_log.jsonl --out run.png
streamlit run dashboard/dashboard.py                       # live view of all logs
```

## 5. Test modes

| Command | What it does |
|---|---|
| `$env:SAFEGATE_ENFORCE="0"; python proxy/proxy.py` | checks and prints, blocks nothing |
| `python proxy/monitor.py` | prints all traffic, no checks |
| `python proxy/random_drop.py` | drops 50 % of commands at random (`$env:DROP_RATE`) to see blocking clearly |
| `$env:SAFEGATE_RAW="1"` | also prints the full HTTP messages (token shortened) |
| `$env:SAFEGATE_LOG="action"` | clean output: only commands and verdicts |
| `$env:SAFEGATE_QUARANTINE_AFTER="3"` | blocked commands before quarantine (also `_WINDOW`, `_SECONDS`) |
| `python proxy/rule_ai.py --test` | offline AI-rule demo, no simulator needed |
| `python watchdog/safety_watchdog.py --test` / `--test-fire` | offline watchdog tests |

## 6. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `401 UNAUTHORIZED` | token missing or wrong | set `$env:CONTROLLER_TOKEN` in this window |
| empty reply from the controller | wrong port | the controller API is on **6060** |
| agent log says `connected: 0 racks` | tunnel paired the wrong connections, so answers were swapped | use `tunnel/tunnel_5000.py` with `PROXY_IP` set; restart the agent |
| tunnel serves one request, then stops | old tunnel without a loop | use `tunnel/tunnel_5000.py` |
| agent runs but never sends a command | model too small | use `hermes3:8b` |
| `ImportError` when starting Streamlit | a file named `watchdog.py` shadows a library | ours is `safety_watchdog.py`; delete any old `watchdog.py` |
| `connection refused` on 5000 | tunnel not running or wrong IP | start the tunnel; check `TUNNEL_ADDR` |
| nothing changes after editing code | old process still running | `Ctrl+C` and start again |
