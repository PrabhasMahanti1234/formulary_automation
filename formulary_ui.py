#!/usr/bin/env python3
"""FormularyOne web UI -- a local page instead of the terminal.

    python formulary_ui.py            then open http://127.0.0.1:8765

Fill in the payer and ZIP, press Run, and watch the live log. When it finishes,
the plans and drug rows appear as sortable, searchable tables you can download
as CSV or Excel.

Implementation notes: this is deliberately stdlib-only (http.server + a single
inlined HTML page), so it needs nothing beyond what the pipeline already
requires -- no Flask, no node, no build step. The run itself is the same
formulary_scraper.py you would call from the terminal, executed as a
subprocess so its output and behaviour are identical.
"""
from __future__ import annotations

import csv
import json
import os
import subprocess
import sys
import threading
import uuid
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
OUT_ROOT = HERE / "output" / "ui"
JOBS: Dict[str, Dict[str, Any]] = {}
JOBS_LOCK = threading.Lock()


def known_payers() -> List[str]:
    """Every payer name worth offering in the picker.

    Three sources, merged: the 55 curated recipes (config/payers.yaml); every
    Medicare organisation CMS lists in the local plan database (marketing
    names, e.g. "Zing Health", "Blue Cross and Blue Shield of Minnesota");
    and the names in config/payer_master_list_raw.txt that are not
    structurally formulary-less (dental, vision, Medigap, TPA and "-BO" EDI
    aliases are left out -- searching them can only ever find nothing). Any
    other name can still be typed in; the run resolves it against CMS first.
    """
    names = set()
    try:
        sys.path.insert(0, str(HERE))
        from formularyone.discovery.registry import get_registry
        names |= {r.name for r in get_registry()}
    except Exception:
        names |= {"Humana", "HealthPartners", "Aetna", "UnitedHealthcare", "Cigna"}
    try:
        from formularyone.config import get_settings
        from formularyone.db import Store
        rows = Store(get_settings().dsn).query(
            "SELECT DISTINCT payer_name FROM plans WHERE lob LIKE 'medicare%' "
            "AND COALESCE(contract_id,'') <> '' AND COALESCE(payer_name,'') <> ''")
        names |= {r["payer_name"] for r in rows}
    except Exception:
        pass
    master = HERE / "config" / "payer_master_list_raw.txt"
    if master.exists():
        try:
            from formularyone.lob_classifier import classify_payer_name
            for line in master.read_text(encoding="utf-8", errors="replace").splitlines():
                name = line.strip().strip('"').strip()
                if not name or name.isdigit():
                    continue
                if classify_payer_name(name).category != "no_formulary":
                    names.add(name)
        except Exception:
            pass
    return sorted(names, key=str.lower)


def adapter_payers() -> List[str]:
    try:
        from formularyone.adapters.base import available_adapters
        return available_adapters()
    except Exception:
        return []


# ---------------------------------------------------------------------------
# running a job
# ---------------------------------------------------------------------------
def start_job(params: Dict[str, str]) -> str:
    job_id = uuid.uuid4().hex[:12]
    out_dir = OUT_ROOT / job_id
    out_dir.mkdir(parents=True, exist_ok=True)

    cmd = [sys.executable, "-u", str(HERE / "formulary_scraper.py"),
           "--payer", params.get("payer", "").strip(), "--yes",
           "--out", str(out_dir)]
    if params.get("zip"):
        cmd += ["--zip", params["zip"].strip()]
    if params.get("year"):
        cmd += ["--year", params["year"].strip()]
    if params.get("website"):
        cmd += ["--website", params["website"].strip()]
    if params.get("url"):
        cmd += ["--url", params["url"].strip()]
    if params.get("max_docs"):
        cmd += ["--max-docs", params["max_docs"].strip()]
    if params.get("deadline"):
        cmd += ["--deadline", params["deadline"].strip()]
    if params.get("drugs") != "yes":
        cmd.append("--no-drugs")
    if params.get("agent") == "force":
        cmd.append("--agent")
    elif params.get("agent") == "off":
        cmd.append("--no-agent")
    if params.get("all_docs") == "yes":
        cmd.append("--all-docs")

    job = {"id": job_id, "cmd": cmd, "state": "running", "log": [],
           "out_dir": str(out_dir), "started": datetime.now().isoformat(timespec="seconds"),
           "plans": [], "drugs": [], "files": {}, "returncode": None,
           "outcome": None}
    with JOBS_LOCK:
        JOBS[job_id] = job

    threading.Thread(target=_run, args=(job,), daemon=True).start()
    return job_id


def _run(job: Dict[str, Any]) -> None:
    try:
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        proc = subprocess.Popen(job["cmd"], stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True,
                                encoding="utf-8", errors="replace",
                                cwd=str(HERE), env=env, bufsize=1)
        for line in proc.stdout:  # type: ignore[union-attr]
            line = line.rstrip("\n")
            with JOBS_LOCK:
                job["log"].append(line)
                if len(job["log"]) > 4000:
                    del job["log"][:1000]
        proc.wait()
        job["returncode"] = proc.returncode
    except Exception as exc:  # noqa: BLE001
        with JOBS_LOCK:
            job["log"].append(f"UI error: {type(exc).__name__}: {exc}")
        job["returncode"] = -1
    finally:
        _collect(job)
        job["state"] = "done"


def _collect(job: Dict[str, Any]) -> None:
    out_dir = Path(job["out_dir"])
    for csv_path in sorted(out_dir.glob("*_plans.csv")):
        job["plans"] = _read_csv(csv_path)
        job["files"]["plans_csv"] = csv_path.name
    for csv_path in sorted(out_dir.glob("*_drugs.csv")):
        job["drugs"] = _read_csv(csv_path, limit=20000)
        job["files"]["drugs_csv"] = csv_path.name
    for xlsx in sorted(out_dir.glob("*.xlsx")):
        job["files"]["xlsx"] = xlsx.name
    # The run's own verdict. "finished with warnings" told the operator
    # nothing; BLOCKED / NOT_IN_AREA / NO_DOCUMENT tells them what to do next.
    status_file = out_dir / "run_status.json"
    if status_file.exists():
        try:
            job["outcome"] = json.loads(status_file.read_text(encoding="utf-8"))
        except Exception:
            pass


def _read_csv(path: Path, limit: int = 5000) -> List[Dict[str, str]]:
    rows: List[Dict[str, str]] = []
    try:
        with open(path, "r", encoding="utf-8-sig", newline="") as fh:
            for i, row in enumerate(csv.DictReader(fh)):
                if i >= limit:
                    break
                rows.append(row)
    except Exception:
        pass
    return rows


# ---------------------------------------------------------------------------
# the page
# ---------------------------------------------------------------------------
PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>FormularyOne</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{--bg:#f7f8fa;--card:#fff;--ink:#16181d;--muted:#6b7280;--line:#e5e7eb;
      --accent:#1f6f4a;--accent-ink:#fff;--warn:#9a6700;--bad:#b42318;--good:#116932;}
@media (prefers-color-scheme:dark){:root{--bg:#0f1115;--card:#161a21;--ink:#e8eaed;
  --muted:#9aa3b2;--line:#262c36;--accent:#2f9e6b;--warn:#d4a017;--bad:#f97066;--good:#4ade80;}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
     font:14px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
header{padding:18px 22px;border-bottom:1px solid var(--line);background:var(--card)}
h1{margin:0;font-size:17px;letter-spacing:-.01em}
h1 span{color:var(--muted);font-weight:400;margin-left:8px;font-size:13px}
main{max-width:1400px;margin:0 auto;padding:20px 22px 60px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;
      padding:16px 18px;margin-bottom:18px}
form{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px 14px;align-items:end}
label{display:block;font-size:12px;color:var(--muted);margin-bottom:4px}
input,select{width:100%;padding:8px 10px;border:1px solid var(--line);border-radius:7px;
             background:var(--bg);color:var(--ink);font-size:14px}
button{padding:9px 18px;border:0;border-radius:7px;background:var(--accent);
       color:var(--accent-ink);font-weight:600;font-size:14px;cursor:pointer}
button[disabled]{opacity:.5;cursor:not-allowed}
button.ghost{background:transparent;color:var(--ink);border:1px solid var(--line);font-weight:500}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.pill{display:inline-block;padding:2px 9px;border-radius:999px;font-size:12px;font-weight:600}
.pill.run{background:#fde68a;color:#7c5a00}.pill.done{background:#bbf7d0;color:#14532d}
.pill.fail{background:#fecaca;color:#7f1d1d}
pre#log{background:#0b0d11;color:#d7dbe3;padding:12px;border-radius:8px;max-height:300px;
        overflow:auto;font:12px/1.55 ui-monospace,SFMono-Regular,Menlo,monospace;margin:0;
        white-space:pre-wrap;word-break:break-word}
.tabs{display:flex;gap:6px;margin-bottom:12px;flex-wrap:wrap}
.tab{padding:6px 14px;border-radius:7px;border:1px solid var(--line);cursor:pointer;font-size:13px}
.tab.on{background:var(--accent);color:var(--accent-ink);border-color:transparent;font-weight:600}
.tablewrap{overflow:auto;max-height:60vh;border:1px solid var(--line);border-radius:8px}
table{border-collapse:collapse;width:100%;font-size:13px}
th,td{padding:7px 10px;border-bottom:1px solid var(--line);text-align:left;
      white-space:nowrap;max-width:420px;overflow:hidden;text-overflow:ellipsis}
th{position:sticky;top:0;background:var(--card);cursor:pointer;font-size:12px;
   text-transform:uppercase;letter-spacing:.03em;color:var(--muted);z-index:1}
th:hover{color:var(--ink)}
tbody tr:hover{background:rgba(127,127,127,.07)}
td a{color:var(--accent);text-decoration:none}td a:hover{text-decoration:underline}
.ok{color:var(--good);font-weight:600}.warn{color:var(--warn)}.bad{color:var(--bad)}
.muted{color:var(--muted)}
.stats{display:flex;gap:20px;flex-wrap:wrap;margin-bottom:12px}
.stat b{display:block;font-size:22px;line-height:1.2}
.stat span{font-size:12px;color:var(--muted)}
.hint{font-size:12px;color:var(--muted);margin-top:8px}
</style></head><body>
<header><h1>FormularyOne <span>payer formulary &amp; drug list extractor</span></h1></header>
<main>
  <div class="card" id="browserbar" style="display:none;border-color:#d4a017">
    <div class="row" style="justify-content:space-between">
      <div><b>Browser not ready.</b> <span id="bmsg" class="muted"></span><br>
        <span class="hint">Most payers (Aetna, UnitedHealthcare, Cigna...) hide their
        drug lists behind JavaScript. Without a browser, a run can only pick up
        whatever is linked in plain HTML &mdash; often the wrong document.</span></div>
      <button type="button" id="binstall" onclick="installBrowser()">Install Chromium</button>
    </div>
  </div>
  <div class="card">
    <form id="f" onsubmit="run(event)">
      <div><label for="payer">Payer</label>
        <input id="payer" list="payers" placeholder="Humana" required></div>
      <datalist id="payers">__PAYERS__</datalist>
      <div><label for="zip">ZIP code</label><input id="zip" placeholder="10001" maxlength="5"></div>
      <div><label for="year">Plan year</label><input id="year" value="__YEAR__"></div>
      <div><label for="max_docs">Max documents</label>
        <input id="max_docs" value="5" title="URLs for all found documents are still saved"></div>
      <div><label for="deadline">Time budget (s)</label>
        <input id="deadline" value="600" title="The run lands and writes what it found rather than hanging. 0 = no limit."></div>
      <div><label for="drugs">Drug rows</label>
        <select id="drugs"><option value="yes">Extract drug lists</option>
          <option value="no">URLs only (fast)</option></select></div>
      <div><label for="agent">Browser agent</label>
        <select id="agent"><option value="auto">Auto (if needed)</option>
          <option value="force">Always use</option><option value="off">Never</option></select></div>
      <div><label for="website">Website (unknown payers)</label>
        <input id="website" placeholder="example.com"></div>
      <div><label for="url">Known formulary URL</label>
        <input id="url" placeholder="https://....pdf"></div>
      <div class="row"><button id="go" type="submit">Run</button>
        <button class="ghost" type="button" onclick="reset_()">Clear</button></div>
    </form>
    <div class="hint">Adapters (fastest, most complete) exist for: <b>__ADAPTERS__</b>.
      Any other payer uses the browser agent and crawler.</div>
  </div>

  <div class="card" id="runcard" style="display:none">
    <div class="row" style="justify-content:space-between;margin-bottom:10px">
      <div class="row"><span id="pill" class="pill run">running</span>
        <span class="muted" id="meta"></span></div>
      <div id="verdict" style="display:none;margin:8px 0;padding:10px 12px;
           border:1px solid var(--line);border-radius:8px;background:var(--bg)"></div>
      <div class="row" id="dl"></div>
    </div>
    <pre id="log"></pre>
  </div>

  <div class="card" id="results" style="display:none">
    <div class="stats" id="stats"></div>
    <div class="tabs">
      <div class="tab on" id="t-plans" onclick="tab('plans')">Plans &amp; formulary URLs</div>
      <div class="tab" id="t-drugs" onclick="tab('drugs')">Drug rows</div>
      <input id="q" placeholder="filter rows..." oninput="render()" style="max-width:280px">
    </div>
    <div class="tablewrap"><table id="tbl"><thead></thead><tbody></tbody></table></div>
    <div class="hint" id="count"></div>
  </div>
</main>
<script>
let JOB=null, DATA={plans:[],drugs:[]}, TAB='plans', SORT={col:null,dir:1}, TIMER=null;
async function checkBrowser(){
  try{
    const r=await fetch('/browser'); const j=await r.json();
    document.getElementById('browserbar').style.display=j.ok?'none':'block';
    document.getElementById('bmsg').textContent=j.message||'';
  }catch(e){}
}
async function installBrowser(){
  const b=document.getElementById('binstall');
  b.disabled=true; b.textContent='Installing... (~150MB, one time)';
  try{
    const r=await fetch('/browser/install',{method:'POST'}); const j=await r.json();
    document.getElementById('bmsg').textContent=j.message||'';
    if(j.ok){document.getElementById('browserbar').style.display='none';}
  }finally{b.disabled=false; b.textContent='Install Chromium';}
}
checkBrowser();
function v(id){return document.getElementById(id).value.trim();}
function reset_(){document.getElementById('f').reset();}
async function run(e){
  e.preventDefault();
  document.getElementById('go').disabled=true;
  document.getElementById('runcard').style.display='block';
  document.getElementById('results').style.display='none';
  document.getElementById('log').textContent='starting...';
  document.getElementById('pill').className='pill run';
  document.getElementById('pill').textContent='running';
  const body={payer:v('payer'),zip:v('zip'),year:v('year'),max_docs:v('max_docs'),
              deadline:v('deadline'),drugs:v('drugs'),agent:v('agent'),
              website:v('website'),url:v('url')};
  const r=await fetch('/run',{method:'POST',headers:{'Content-Type':'application/json'},
                             body:JSON.stringify(body)});
  const j=await r.json(); JOB=j.id;
  if(TIMER) clearInterval(TIMER);
  TIMER=setInterval(poll,1200); poll();
}
async function poll(){
  if(!JOB) return;
  const r=await fetch('/status?id='+JOB); const j=await r.json();
  const log=document.getElementById('log');
  const atBottom = log.scrollTop+log.clientHeight >= log.scrollHeight-40;
  log.textContent=j.log.join('\\n');
  if(atBottom) log.scrollTop=log.scrollHeight;
  document.getElementById('meta').textContent=j.started+'  ·  '+j.log.length+' lines';
  if(j.state==='done'){
    clearInterval(TIMER); TIMER=null;
    document.getElementById('go').disabled=false;
    const ok=j.returncode===0;
    const pill=document.getElementById('pill');
    const oc=j.outcome;
    pill.className='pill '+(ok?'done':'fail');
    // "finished with warnings" is not a diagnosis. Show the cause the run
    // determined for itself, and the suggested next step underneath.
    pill.textContent = oc ? oc.status : (ok?'finished':'finished with warnings');
    pill.title = oc ? (oc.headline+' '+(oc.reason||'')) : '';
    const note=document.getElementById('verdict');
    if(oc){
      note.innerHTML='<b>'+oc.status+'</b> &mdash; '+esc(oc.headline)
        +(oc.reason?' '+esc(oc.reason):'')
        +(oc.exit_code!==0&&oc.status!=='NOT_IN_AREA'
           ?'<br><span class="muted">'+esc(nextStep(oc.status))+'</span>':'');
      note.style.display='block';
    } else { note.style.display='none'; }
    DATA.plans=j.plans; DATA.drugs=j.drugs;
    const dl=document.getElementById('dl'); dl.innerHTML='';
    for(const [k,name] of Object.entries(j.files||{})){
      const a=document.createElement('a'); a.href='/file?id='+JOB+'&name='+encodeURIComponent(name);
      a.textContent='download '+k.replace('_',' '); a.className='pill';
      a.style.cssText='background:var(--bg);border:1px solid var(--line);color:var(--ink);text-decoration:none';
      dl.appendChild(a);
    }
    showResults();
  }
}
function showResults(){
  document.getElementById('results').style.display='block';
  const p=DATA.plans, d=DATA.drugs;
  const withUrl=p.filter(r=>r.formulary_url).length;
  const parsed=p.filter(r=>+(r.drug_record_count||0)>0).length;
  document.getElementById('stats').innerHTML=
    stat(p.length,'rows')+stat(withUrl,'formulary URLs')+
    stat(parsed,'documents parsed')+stat(d.length,'drug rows');
  render();
}
function stat(n,l){return '<div class="stat"><b>'+n.toLocaleString()+'</b><span>'+l+'</span></div>';}
function tab(t){TAB=t;SORT={col:null,dir:1};
  document.getElementById('t-plans').className='tab'+(t==='plans'?' on':'');
  document.getElementById('t-drugs').className='tab'+(t==='drugs'?' on':'');
  render();}
function render(){
  let rows=DATA[TAB]||[]; const q=document.getElementById('q').value.toLowerCase();
  if(q) rows=rows.filter(r=>Object.values(r).some(x=>(x||'').toLowerCase().includes(q)));
  if(SORT.col){rows=rows.slice().sort((a,b)=>{
    const x=(a[SORT.col]||''),y=(b[SORT.col]||'');
    const nx=parseFloat(x),ny=parseFloat(y);
    if(!isNaN(nx)&&!isNaN(ny)) return (nx-ny)*SORT.dir;
    return x.localeCompare(y)*SORT.dir;});}
  const cols=rows.length?Object.keys(rows[0]):[];
  const thead=document.querySelector('#tbl thead'), tb=document.querySelector('#tbl tbody');
  thead.innerHTML='<tr>'+cols.map(c=>'<th onclick="sortBy(\\''+c+'\\')">'+c.replace(/_/g,' ')+
      (SORT.col===c?(SORT.dir>0?' ▲':' ▼'):'')+'</th>').join('')+'</tr>';
  tb.innerHTML=rows.slice(0,2000).map(r=>'<tr>'+cols.map(c=>'<td title="'+esc(r[c])+'">'+
      cell(c,r[c])+'</td>').join('')+'</tr>').join('');
  document.getElementById('count').textContent=
    rows.length.toLocaleString()+' rows'+(rows.length>2000?' (showing first 2,000 — download for all)':'');
}
function sortBy(c){SORT.dir=(SORT.col===c)?-SORT.dir:1;SORT.col=c;render();}
function esc(s){return (s||'').replace(/"/g,'&quot;').replace(/</g,'&lt;');}
// Mirrors formularyone/outcome.py so the UI names the same next step the
// terminal does; a status with no entry here needs no action.
const NEXT={
  NO_DRUG_DATA:'Open the URL in the table to see whether it is really a drug list, or re-run with --diagnose.',
  QA_FAILED:'The rows are in the output with extract_status set; check which QA rule rejected them.',
  NOT_IN_AREA:'Use a ZIP inside this payer\\'s service area.',
  BLOCKED:'This site is behind bot protection. A payer API adapter is the reliable fix.',
  NO_BROWSER:'Install Chromium with the button above, then re-run.',
  NO_DOCUMENT:'Try the Website field with the payer\\'s drug-list page, or paste a known URL.',
  BUDGET_SPENT:'Raise the time budget, or lower Max documents.'};
function nextStep(st){return NEXT[st]||'';}
function cell(c,val){
  const s=esc(val);
  if(c==='formulary_url'&&val) return '<a href="'+s+'" target="_blank" rel="noopener">'+
      s.replace(/^https?:\\/\\//,'').slice(0,60)+'…</a>';
  if(c==='extract_status') return val==='ok'?'<span class="ok">ok</span>':
      (val?'<span class="warn">'+s+'</span>':'');
  if(c==='verified') return val==='True'?'<span class="ok">yes</span>':'<span class="muted">no</span>';
  return s;
}
</script></body></html>
"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:
        return

    def _send(self, code: int, body: bytes, ctype: str = "text/html; charset=utf-8",
              extra: Optional[Dict[str, str]] = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path == "/":
            options = "".join(f"<option value=\"{p}\">" for p in known_payers())
            adapters = ", ".join(adapter_payers()) or "none yet"
            year = str(datetime.now().year + (1 if datetime.now().month >= 10 else 0))
            page = (PAGE.replace("__PAYERS__", options)
                        .replace("__ADAPTERS__", adapters)
                        .replace("__YEAR__", year))
            return self._send(200, page.encode("utf-8"))

        if parsed.path == "/browser":
            try:
                from formularyone.agent.browser_session import chromium_status
                ok, message = chromium_status()
            except Exception as exc:  # noqa: BLE001
                ok, message = False, f"{type(exc).__name__}: {exc}"
            return self._send(200, json.dumps({"ok": ok, "message": message}).encode(),
                              "application/json")

        if parsed.path == "/status":
            job_id = parse_qs(parsed.query).get("id", [""])[0]
            with JOBS_LOCK:
                job = JOBS.get(job_id)
            if not job:
                return self._send(404, b'{"error":"no such job"}', "application/json")
            payload = {k: job[k] for k in ("id", "state", "log", "started",
                                           "returncode", "files", "plans", "drugs",
                                           "outcome")}
            return self._send(200, json.dumps(payload).encode("utf-8"),
                              "application/json")

        if parsed.path == "/file":
            args = parse_qs(parsed.query)
            job_id, name = args.get("id", [""])[0], args.get("name", [""])[0]
            with JOBS_LOCK:
                job = JOBS.get(job_id)
            if not job or "/" in name or "\\" in name:
                return self._send(404, b"not found", "text/plain")
            path = Path(job["out_dir"]) / name
            if not path.exists():
                return self._send(404, b"not found", "text/plain")
            ctype = ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                     if name.endswith(".xlsx") else "text/csv")
            return self._send(200, path.read_bytes(), ctype,
                              {"Content-Disposition": f'attachment; filename="{name}"'})

        self._send(404, b"not found", "text/plain")

    def do_POST(self) -> None:  # noqa: N802
        if urlparse(self.path).path == "/browser/install":
            try:
                from formularyone.agent.browser_session import (chromium_status,
                                                                install_chromium)
                ok, message = install_chromium()
                if ok:
                    ok, message = chromium_status()
            except Exception as exc:  # noqa: BLE001
                ok, message = False, f"{type(exc).__name__}: {exc}"
            return self._send(200, json.dumps({"ok": ok, "message": message}).encode(),
                              "application/json")

        if urlparse(self.path).path != "/run":
            return self._send(404, b"not found", "text/plain")
        length = int(self.headers.get("Content-Length") or 0)
        try:
            params = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            params = {}
        if not params.get("payer"):
            return self._send(400, b'{"error":"payer is required"}', "application/json")
        job_id = start_job(params)
        self._send(200, json.dumps({"id": job_id}).encode("utf-8"), "application/json")


def main(argv: Optional[List[str]] = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Local web UI for FormularyOne.")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args(argv)

    OUT_ROOT.mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    url = f"http://{args.host}:{args.port}"
    print(f"FormularyOne UI running at {url}")
    print("Press Ctrl+C to stop.")
    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
