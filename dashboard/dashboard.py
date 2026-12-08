"""
dashboard.py - SafeGate live monitor (Streamlit). One file, same folder as proxy.py.

Shows what our safety layer does - including the blocks the Siemens dashboard can't see.
Reads the log files written by the proxy chain (proxy/proxy.py), and (optionally)
live rack data from the controller.

Run (PowerShell):
    pip install streamlit pandas requests
    $env:CONTROLLER_ADDR="<controller ip>:6060"  # optional: live rack status
    $env:CONTROLLER_TOKEN="<real token>"           # optional
    streamlit run dashboard/dashboard.py
Opens in the browser (http://localhost:8501).
"""

import json
import os

import pandas as pd
import requests
import streamlit as st

st.set_page_config(page_title="SafeGate monitor", page_icon="🚦", layout="wide")
CONTROLLER = os.getenv("CONTROLLER_ADDR", "")
TOKEN = os.getenv("CONTROLLER_TOKEN", "")


def load(path: str) -> pd.DataFrame:
    rows = []
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    pass
    df = pd.DataFrame(rows)
    if "time" in df:
        df["time"] = pd.to_datetime(df["time"], errors="coerce").dt.strftime("%H:%M:%S")
        df = df.iloc[::-1].reset_index(drop=True)            # newest first
    return df


def rack_status():
    r = requests.get(f"http://{CONTROLLER}/sensors/readings",
                     headers={"Authorization": f"Bearer {TOKEN}"}, timeout=3)
    r.raise_for_status()
    data = r.json()
    readings, quality = data.get("readings", {}), data.get("quality", {})

    def good(name):
        q = quality.get(name)
        return readings.get(name) is not None and (q.get("status") if isinstance(q, dict) else q) == "good"

    rows = []
    for rack in range(1, 11):
        def v(t):
            """Highest of top/bottom, or None (= unknown) if either reading is missing or not good."""
            names = [f"rack{rack}-{p}-{t}" for p in ("top", "bottom")]
            return max(readings[n] for n in names) if all(good(n) for n in names) else None
        temp, smoke, pres = v("temperature"), v("smoke"), v("proximity")
        fire = (temp is not None and temp > 60) or (smoke is not None and smoke > 20)
        state = ("🔥 fire" if fire else "❔ unknown" if temp is None or smoke is None
                 else "⚠️ warm" if temp > 45 else "✅ normal")
        person = ("? unknown" if pres is None else "🧍 yes" if pres >= 0.6
                  else "? maybe" if pres >= 0.05 else "no")
        rows.append({"rack": rack, "state": state,
                     "temp °C": "unknown" if temp is None else round(temp, 1),
                     "smoke": "unknown" if smoke is None else round(smoke, 1), "person": person})
    return pd.DataFrame(rows)


st.title("🚦 SafeGate monitor")
st.caption("What our safety layer allows, blocks and does by itself, live.")


@st.fragment(run_every=2)
def live():
    sg = load("safegate_log.jsonl")
    pl = load("proxy_log.jsonl")
    pb = pl[pl["ok"] == False] if "ok" in pl else pl  # noqa: E712  (blocks only)
    tr = load("traffic_log.jsonl")

    checked = len(sg)
    allowed = int(sg["allowed"].sum()) if checked else 0
    blocked = checked - allowed
    by_ai = int(((sg["decided_by"] == "dec_ai") & ~sg["allowed"]).sum()) if checked else 0

    c = st.columns(5)
    c[0].metric("Commands checked", checked)
    c[1].metric("Allowed", allowed)
    c[2].metric("Blocked", blocked)
    c[3].metric("Blocked by Dec. AI", by_ai)
    c[4].metric("Proxy verdicts logged", len(pl))

    if CONTROLLER and TOKEN:
        st.subheader("Racks (live from controller)")
        try:
            st.dataframe(rack_status(), hide_index=True, use_container_width=True)
        except Exception as e:
            st.warning(f"Controller not reachable: {type(e).__name__}")

    left, right = st.columns(2)
    with left:
        st.subheader("⛔ Blocked commands")
        if blocked:
            st.dataframe(sg[~sg["allowed"]][["time", "actuator", "value", "decided_by", "reason"]],
                         hide_index=True, use_container_width=True, height=260)
        else:
            st.info("Nothing blocked yet.")
    with right:
        st.subheader("🧱 Blocks per proxy")
        if len(pb) and "layer" in pb:
            st.bar_chart(pb["layer"].value_counts())
        else:
            st.info("No proxy has blocked anything yet.")

    st.subheader("All SafeGate decisions")
    if checked:
        st.dataframe(sg[["time", "actuator", "value", "allowed", "decided_by", "reason", "ms"]],
                     hide_index=True, use_container_width=True, height=220)
    else:
        st.info("No commands checked yet.")

    st.subheader("Traffic through the proxy (mirror)")
    if len(tr):
        st.dataframe(tr, hide_index=True, use_container_width=True, height=220)
    else:
        st.info("No agent traffic yet. Is proxy.py running and the agent sending?")


live()
