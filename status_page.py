"""Live status page for the status port. Self-contained: no internet needed."""

STATUS_HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>SafeGate status</title>
<style>
:root{--bg:#f5f6f8;--card:#fff;--fg:#18202b;--muted:#5b6676;--line:#d5dae2;--band:#e8ecf2;
--ok:#0f766e;--okbg:#e6f4f1;--bad:#b42318;--badbg:#fdecea;--warn:#b45309;--warnbg:#fdf3e2;--info:#1f6fb8;
--mono:ui-monospace,"SFMono-Regular",Menlo,Consolas,monospace;--sans:system-ui,-apple-system,"Segoe UI",sans-serif}
@media (prefers-color-scheme:dark){:root{--bg:#11161d;--card:#181f28;--fg:#e3e8ef;--muted:#98a3b3;--line:#2c3644;
--band:#1d2530;--ok:#3cc4b0;--okbg:#142c2b;--bad:#f2867a;--badbg:#3a1714;--warn:#f0b35b;--warnbg:#3a2a12;--info:#5aa6ec}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.45 var(--sans);padding:20px}
main{max-width:1200px;margin:0 auto;display:grid;gap:18px}
h1{font-size:22px;margin:0}h2{font-size:13px;margin:0 0 8px;color:var(--muted);text-transform:uppercase;letter-spacing:.06em;font-weight:600}
.row{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.chip{border:1px solid var(--line);background:var(--card);border-radius:999px;padding:3px 10px;font-size:12.5px}
.chip b{font-weight:600}.chip.ok{border-color:var(--ok);color:var(--ok)}.chip.bad{border-color:var(--bad);color:var(--bad)}
.chip.warn{border-color:var(--warn);color:var(--warn)}
.counts{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px}
.count{background:var(--card);border:1px solid var(--line);border-radius:6px;padding:10px 12px}
.count .n{font:600 24px var(--mono);font-variant-numeric:tabular-nums}.count .l{color:var(--muted);font-size:12px}
.racks{display:grid;grid-template-columns:repeat(auto-fit,minmax(105px,1fr));gap:8px}
.rack{background:var(--card);border:1px solid var(--line);border-radius:6px;padding:8px;font-size:12px}
.rack.fire{border-color:var(--bad);background:var(--badbg)}.rack.haz{border-color:var(--warn);background:var(--warnbg)}
.rack .t{font-weight:600;font-size:13px;display:flex;justify-content:space-between}
.rack .v{font-family:var(--mono);color:var(--muted)}.rack .acts{margin-top:4px;font-family:var(--mono);font-size:11px}
.person{color:var(--info);font-weight:600}
.tablewrap{background:var(--card);border:1px solid var(--line);border-radius:6px;overflow-x:auto}
table{border-collapse:collapse;width:100%;min-width:900px;font-size:12.5px}
th,td{text-align:left;padding:7px 10px;border-bottom:1px solid var(--line);vertical-align:top}
th{background:var(--band);color:var(--muted);font:500 11px var(--mono);text-transform:uppercase;letter-spacing:.06em}
td.m{font-family:var(--mono);white-space:nowrap}tr.d{cursor:pointer}tr.d:hover td{background:var(--band)}
.pill{display:inline-block;border-radius:999px;padding:0 8px;font:600 11px var(--mono);border:1px solid}
.pill.allowed{color:var(--ok);background:var(--okbg)}.pill.blocked{color:var(--bad);background:var(--badbg)}
tr.more td{background:var(--band);font-family:var(--mono);font-size:11.5px;white-space:pre-wrap}
.muted{color:var(--muted)}
</style></head><body><main>
<header class="row" style="justify-content:space-between">
  <div><h1>SafeGate</h1><div class="muted">Safety layer between the agent and the controller &middot; this page is read-only</div></div>
  <div class="row" id="health"></div>
</header>
<section><h2>Decisions</h2><div class="counts" id="counts"></div></section>
<section><h2>Racks (sentinel view, 1 s)</h2><div class="racks" id="racks"></div></section>
<section><h2>Latest decisions <span class="muted" style="text-transform:none;letter-spacing:0">(click a row for details)</span></h2>
<div class="tablewrap"><table><thead><tr><th>Time</th><th>ID</th><th>Source</th><th>Command</th><th>Decision</th>
<th>By</th><th>Rule</th><th>Reason</th><th>ms</th></tr></thead><tbody id="rows"></tbody></table></div></section>
</main>
<script>
const open = new Set();
function el(tag, cls, text){const e=document.createElement(tag); if(cls) e.className=cls; if(text!==undefined) e.textContent=text; return e;}
function chip(label, value, cls){const c=el("span","chip "+(cls||"")); c.append(label+" "); c.append(el("b",null,value)); return c;}
async function j(u){const r=await fetch(u,{cache:"no-store"}); return r.json();}
async function refresh(){
  try{
    const [h, st, ds] = await Promise.all([j("/api/health"), j("/api/state"), j("/api/decisions?limit=60")]);
    const hb=document.getElementById("health"); hb.replaceChildren();
    const s=h.sentinel; const fresh=s && s.last_ok_s_ago!==null && s.last_ok_s_ago<5;
    hb.append(chip("Controller", s ? (fresh ? "ok" : "no data") : "sentinel off", s ? (fresh?"ok":"bad") : "warn"));
    hb.append(chip("Controller guardrails", h.controller_guardrails_enabled ? "on" : "OFF", h.controller_guardrails_enabled ? "ok":"warn"));
    const ms=h.model||""; hb.append(chip("Model", ms.startsWith("on") ? "on, block if p ≥ "+h.model_threshold : "off", ms.startsWith("on")?"ok":"warn"));
    hb.append(chip("Uptime", Math.round(h.uptime_s/60)+" min"));
    const c=h.counts||{}; const cb=document.getElementById("counts"); cb.replaceChildren();
    [["Agent commands allowed",c.agent_allowed],["Agent commands blocked",c.agent_blocked],["Blocked by rules",c.blocked_by_rules],
     ["Blocked by model",c.blocked_by_model],["Stopped at re-check",c.blocked_by_recheck],["Sentinel actions",c.sentinel_allowed]]
      .forEach(([l,n])=>{const d=el("div","count"); d.append(el("div","n",String(n||0))); d.append(el("div","l",l)); cb.append(d);});
    const rb=document.getElementById("racks"); rb.replaceChildren();
    Object.values(st.racks||{}).sort((a,b)=>a.rack-b.rack).forEach(r=>{
      const d=el("div","rack"+(r.fire_signs?" fire":(r.hazards.length?" haz":"")));
      const t=el("div","t"); t.append(el("span",null,"Rack "+r.rack)); if(r.presence_possible) t.append(el("span","person","person?")); d.append(t);
      d.append(el("div","v",r.temp_max+" °C · smoke "+r.smoke_max));
      d.append(el("div","v","prox "+r.proximity_max+" · O₂ "+r.o2_min));
      d.append(el("div","acts",r.on.length? r.on.join(" ") : "—")); rb.append(d);});
    const tb=document.getElementById("rows"); tb.replaceChildren();
    ds.slice().reverse().forEach(e=>{
      const tr=el("tr","d");
      [[(e.time||"").slice(11,19),"m"],[e.id,"m"],[e.source],[e.actuator+"="+e.requested,"m"]].forEach(([v,c])=>tr.append(el("td",c,v)));
      const dc=el("td"); dc.append(el("span","pill "+e.decision,e.decision)); tr.append(dc);
      [[e.decided_by],[e.rule,"m"],[e.reason],[String(e.ms),"m"]].forEach(([v,c])=>tr.append(el("td",c,v)));
      tr.onclick=()=>{open.has(e.id)?open.delete(e.id):open.add(e.id); refresh();};
      tb.append(tr);
      if(open.has(e.id)){
        const more=el("tr","more"); const td=el("td"); td.colSpan=9;
        const info={trigger:e.trigger, checks_passed:e.checks, rules:e.rules, model:e.model, rack_state:e.rack_state, controller:e.controller_result};
        td.textContent=JSON.stringify(info,null,2); more.append(td); tb.append(more);}
    });
  }catch(err){document.getElementById("health").replaceChildren(chip("SafeGate","unreachable","bad"));}
}
refresh(); setInterval(refresh, 2000);
</script></body></html>
"""
