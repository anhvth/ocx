"""Read-only browser landing page for the local router.

Self-contained HTML with escaped router data and live usage updates.
"""

from __future__ import annotations

import html
import json
import time
from typing import Any

USAGE_URL = "https://chatgpt.com/codex/settings/usage"


def _context_label(value: Any) -> str:
    try:
        context = int(value)
    except (TypeError, ValueError):
        return "—"
    if context <= 0:
        return "—"
    if context >= 1_000_000 and context % 1_000_000 == 0:
        return f"{context // 1_000_000}M"
    if context >= 1_000:
        return f"{context // 1_000}K" if context % 1_000 == 0 else f"{context / 1_000:.1f}K"
    return str(context)


def _reset_label(reset_at: Any, seconds: int) -> str:
    if not reset_at:
        return ""
    try:
        t = time.localtime(float(reset_at))
    except (TypeError, ValueError, OSError, OverflowError):
        return ""
    return time.strftime("%I:%M %p" if seconds <= 18000 else "%b %d", t).lstrip("0")


def _esc(x: Any) -> str:
    return html.escape(str(x), quote=True)


def _usage_head() -> str:
    return ('<div class="usage-head"><h2 id="usage-title">Codex usage</h2>'
            f'<a class="btn" href="{USAGE_URL}" target="_blank" rel="noopener noreferrer">'
            '<span>Reset / manage usage</span>'
            '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
            'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
            '<path d="M7 17L17 7M7 7h10v10"/></svg></a></div>')


def _usage_inner(usage: dict | None) -> str:
    if not usage:
        return '<p class="note">Codex usage unavailable (not signed in or endpoint unreachable).</p>'
    plan = _esc((usage.get("plan") or "unknown").capitalize())
    out = [f'<div class="usage-source">Your {plan} plan</div>']
    for w in usage.get("windows", []):
        left = int(w.get("left", 0))
        reset = _reset_label(w.get("reset_at"), int(w.get("seconds", 0)))
        tone = "ok" if left > 40 else ("warn" if left > 15 else "low")
        out.append(
            '<div class="usage-row"><div class="usage-top"><span>' + _esc(w.get("label", "Limit"))
            + f'</span><span class="pct">{left}% left</span></div>'
            + f'<div class="bar {tone}"><span style="width:{left}%"></span></div>'
            + (f'<div class="usage-reset">Resets {_esc(reset)}</div>' if reset else "") + "</div>")
    if usage.get("credits"):
        out.append(f'<div class="usage-kv"><span>Credits</span><strong>{_esc(usage["credits"])}</strong></div>')
    if usage.get("resets"):
        out.append(f'<div class="usage-kv"><span>Full reset</span><strong>{int(usage["resets"])} remaining</strong></div>')
    return "".join(out)


def _usage_section(usage: dict | None) -> str:
    return ('<section class="card usage" aria-labelledby="usage-title">' + _usage_head()
            + f'<div id="usage-body">{_usage_inner(usage)}</div>'
            + '<div class="usage-foot">Auto-refreshes every 30s · <span id="updated-ago">just now</span></div></section>')


def _models_section(groups: list[dict]) -> str:
    cards = []
    for g in groups:
        provider = _esc(g.get("provider", "Unknown"))
        models = g.get("models", [])
        rows = []
        for m in models:
            rows.append(
                "<tr>"
                f'<td><code>{_esc(m.get("slug", ""))}</code></td>'
                f'<td class="num">{_context_label(m.get("context", 0))}</td>'
                f'<td><span class="pill {"yes" if m.get("images") else "no"}">{"✓" if m.get("images") else "—"}</span></td>'
                f'<td><span class="pill {"yes" if m.get("reasoning") else "no"}">{"✓" if m.get("reasoning") else "—"}</span></td>'
                "</tr>")
        if not rows:
            rows.append('<tr><td class="empty" colspan="4">No models available.</td></tr>')
        details = ""
        if g.get("endpoint") or g.get("note"):
            details = (f'<div class="provider-note"><code>{_esc(g.get("endpoint", ""))}</code>'
                       f' {_esc(g.get("note", ""))}</div>')
        cards.append(
            '<section class="card provider"><header class="provider-head">'
            f'<h3>{provider}</h3><span class="badge">{len(models)} models</span></header>'
            f'{details}'
            '<div class="table-scroll"><table><caption>Models served by ' + provider + '</caption>'
            '<thead><tr><th scope="col">Model</th><th scope="col">Context</th>'
            '<th scope="col">Images</th><th scope="col">Reasoning</th></tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table></div></section>')
    return "".join(cards)


def _message_rows(messages: list[dict]) -> str:
    rows = []
    for m in messages:
        counts = "".join(f'<td class="num">{m[key]:,}</td>' if m.get(key) is not None
                         else '<td class="num" title="Not reported by upstream">—</td>'
                         for key in ("input_tokens", "cached_tokens", "output_tokens"))
        stamp = time.strftime("%H:%M:%S", time.localtime(m["at"]))
        response_id = m.get("response_id") or "—"
        rows.append(f'<tr><td>{stamp}</td><td><code>{_esc(m["model"])}</code></td>'
                    f'<td><code title="{_esc(response_id)}">#{m["sequence"]} · {_esc(response_id)}</code></td>'
                    f'{counts}<td>{_esc(m["http_status"])} · {_esc(m["status"])}</td></tr>')
    return "".join(rows) or '<tr><td class="empty" colspan="7">No responses recorded since router startup.</td></tr>'


def _token_chart(messages: list[dict]) -> str:
    totals = [0, 0, 0]
    included = 0
    for m in messages:
        inp, cached, output = (m.get(k) for k in ("input_tokens", "cached_tokens", "output_tokens"))
        if inp is None or cached is None or output is None or cached > inp:
            continue
        included += 1
        totals = [a + b for a, b in zip(totals, (inp - cached, cached, output))]
    total = sum(totals)
    if not total:
        return '<p class="note">No complete token usage reported yet.</p>'
    labels = ("Uncached input", "Cached input", "Output")
    colors = ("blue", "green", "amber")
    stops, legend = [], []
    start = 0.0
    for label, color, count in zip(labels, colors, totals):
        end = start + count / total * 100
        stops.append(f'var(--{color}) {start:.6f}% {end:.6f}%')
        legend.append(f'<li><span class="token-key" style="background:var(--{color})" aria-hidden="true"></span>'
                      f'{label}: <strong>{count:,}</strong> ({count / total:.1%})</li>')
        start = end
    return ('<div class="token-breakdown"><div class="token-pie" aria-hidden="true" '
            f'style="background:conic-gradient({", ".join(stops)})"></div>'
            f'<ul class="token-legend">{"".join(legend)}</ul></div>'
            f'<p class="note">{total:,} tokens · {included} of {len(messages)} recent responses. '
            'Includes only responses with complete counts.</p>')


_CSS = """
:root{
  --ink:#192423;--muted:#596967;--line:#dfe6e3;--paper:#f5f7f6;--accent:#00765d;
  --blue:#93baff;--green:#56dcaf;--amber:#ffc474;
  --mono:ui-monospace,'SF Mono',Menlo,Consolas,monospace
}
*{box-sizing:border-box}
body{margin:0;background:var(--paper);color:var(--ink);font:14px/1.5 system-ui,sans-serif;font-variant-numeric:tabular-nums}
main,.header-inner,footer{width:min(1152px,94%);margin:auto}
.site-header{background:white;border-bottom:1px solid var(--line)}
.header-inner,.brand,.head-right,.status,.hero,.provider-head,.usage-head,.usage-top,.usage-kv,.command,.token-breakdown{
  display:flex;align-items:center;gap:12px
}
.header-inner,.hero,.provider-head,.usage-head,.usage-top,.usage-kv,.command{justify-content:space-between}
.header-inner{height:68px}
.logo,.icon-btn{display:grid;place-items:center;width:34px;height:34px}
.logo{color:white;background:var(--accent);border-radius:10px}
.brand-name{font-size:23px;font-weight:750;letter-spacing:-1px}
.version,code,.num{font:13px var(--mono)}
.version,.note,.usage-foot,.usage-source,.usage-reset,.provider-note,footer,.no,.empty{color:var(--muted)}
.status,.badge{font-size:12px;font-weight:600;padding:4px 10px;border-radius:20px}
.status{background:#e3f7ee;color:#066748;gap:7px}
.dot,.token-key{width:8px;height:8px;border-radius:50%;background:currentColor}
.status.stale{background:#ffedda;color:#8e4000}
button,.btn{font:600 13px system-ui;cursor:pointer;color:var(--accent)}
button{border:1px solid var(--line);background:white;border-radius:8px;padding:8px 12px}
button:hover{border-color:var(--accent);background:#effaf6}
.btn{display:inline-flex;gap:4px;align-items:center;text-decoration:none}
.btn:hover{text-decoration:underline}
:focus-visible{outline:3px solid #4586ef;outline-offset:2px}
@media(prefers-reduced-motion:no-preference){.spinning svg{animation:spin .6s linear infinite}}
@keyframes spin{to{transform:rotate(360deg)}}
.hero{margin:32px 0 24px;flex-wrap:wrap}
h1,h2,h3,p{margin:0}
h1{font-size:clamp(26px,3vw,34px);letter-spacing:-.045em}
h2,h3{font-size:17px;letter-spacing:-.025em}
.summary,.usage-reset,.usage-source,.usage-foot,.note,.provider-note,footer{font-size:13px}
.summary{color:var(--muted);margin-top:3px}
.endpoint{display:flex;align-items:center;gap:14px;background:white;padding:5px 5px 5px 15px;border:1px solid var(--line);border-radius:11px}
.endpoint code,.provider-note,td code{overflow-wrap:anywhere}
.endpoint button{background:var(--ink);color:white;white-space:nowrap}
.endpoint button:hover{background:var(--accent)}
#update-status:not(:empty){margin-bottom:18px;color:#8e4000}
.layout,.col{display:grid;gap:18px;align-content:start;min-width:0}
.layout{grid-template-columns:minmax(0,1.65fr) minmax(370px,1fr)}
.card{min-width:0;background:white;border:1px solid var(--line);border-radius:16px;overflow:hidden;box-shadow:0 2px 4px #18352c04}
.provider-head{padding:17px 22px}
.badge{color:var(--muted);background:var(--paper)}
.provider-note{padding:0 22px 12px}
.table-scroll{overflow:auto}
table{width:100%;border-spacing:0;text-align:left}
caption{position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%)}
th,td{padding:12px 14px;border-top:1px solid #e9eeeb}
th{font-size:12px;font-weight:550;color:var(--muted);background:#f8faf9}
:is(th,td):first-child{padding-left:22px}
:is(th,td):last-child{padding-right:22px}
.provider :is(th,td):not(:first-child){text-align:center;width:14%}
tbody tr:hover{background:#f4faf7}
.yes{font-weight:700;color:var(--accent)}
.empty{text-align:center;padding:24px}
.usage,.panel,.token-summary{padding:20px 22px}
.usage-head{flex-wrap:wrap;gap:6px}
.usage-source{margin:3px 0 18px}
.usage-row{margin:16px 0}
.pct{font-weight:650}
.bar{margin:8px 0 6px;height:8px;border-radius:6px;overflow:hidden;background:#e6eeea}
.bar span{display:block;height:100%;background:#079777;border-radius:6px}
.warn span{background:#da8700}
.low span{background:#cf4747}
.usage-kv,.command{border-top:1px solid var(--line);padding:10px 0}
.usage-foot{margin-top:6px}
.token-summary{background:#162e2b;color:white;border:none;--muted:#b6ccc6}
.token-breakdown{margin:20px 0;gap:20px}
.token-pie{width:24%;aspect-ratio:1;border-radius:50%;mask:radial-gradient(circle,transparent 48%,black 49%)}
.token-legend{list-style:none;padding:0;margin:0;font-size:13px;display:grid;gap:9px}
.token-key{display:inline-block;margin-right:8px}
.note{margin-top:12px}
.panel h2{margin-bottom:10px}
.command{padding:6px 0}
.command:last-child{padding-bottom:0}
.command button{border-color:transparent;padding:7px}
.message-usage{margin-top:18px}
.message-usage .table-scroll{max-height:420px}
.message-usage th{position:sticky;top:0}
.message-usage :is(th,td){white-space:nowrap;font-size:13px}
.message-usage :is(th,td):nth-child(n+4):nth-child(-n+6){text-align:right}
.message-usage td:nth-child(3) code{display:block;max-width:22ch;overflow:hidden;text-overflow:ellipsis}
.message-usage .note{margin:0;padding:14px 22px;border-top:1px solid var(--line)}
footer{padding:20px 0 36px}
@media(max-width:960px){
  .layout{grid-template-columns:1fr}
  .side{grid-template-columns:1fr 1fr}
  .panel{grid-column:1/-1}
}
@media(max-width:760px){
  .side{grid-template-columns:1fr}
  .hero{margin:20px 0}
  .header-inner{height:58px}
  .provider-head,.usage,.panel,.token-summary{padding:16px}
  .provider :is(th,td){padding:10px 5px;font-size:11px}
  .provider :is(th,td):first-child{padding-left:12px}
  .provider :is(th,td):last-child{padding-right:12px}
  .provider code,.provider td.num,.endpoint code{font-size:12px}
  .token-breakdown{gap:12px}
  .token-legend{font-size:12px}
}
"""

_JS = """
(function(){
  function fallback(text){var a=document.createElement('textarea');a.value=text;a.setAttribute('readonly','');a.style.position='fixed';a.style.opacity='0';document.body.appendChild(a);a.select();try{document.execCommand('copy');}finally{document.body.removeChild(a);}}
  document.querySelectorAll('.copy').forEach(function(b){b.addEventListener('click',function(){var t=b.getAttribute('data-copy')||'';var p=(navigator.clipboard&&navigator.clipboard.writeText)?navigator.clipboard.writeText(t):Promise.reject();p.catch(function(){fallback(t);}).finally(function(){var o=b.textContent;b.textContent='Copied';setTimeout(function(){b.textContent=o;},1400);});});});
  var ts=Date.now();
  function ago(){var e=document.getElementById('updated-ago');if(!e)return;var s=Math.max(0,Math.round((Date.now()-ts)/1000));e.textContent=s<5?'just now':s+'s ago';}
  setInterval(ago,1000);ago();
  function esc(x){return String(x).replace(/[&<>"']/g,function(c){return{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];});}
  function resetLabel(at,secs){if(!at)return'';var d=new Date(at*1000);if(secs<=18000){var h=d.getHours(),m=d.getMinutes(),ap=h>=12?'PM':'AM';h=h%12||12;return h+':' +(m<10?'0':'')+m+' '+ap;}var mo=['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];return mo[d.getMonth()]+' '+d.getDate();}
  function usageInner(u){if(!u)return'<p class="note">Codex usage unavailable (not signed in or endpoint unreachable).</p>';var plan=(u.plan||'unknown');plan=plan.charAt(0).toUpperCase()+plan.slice(1);var out='<div class="usage-source">Your '+esc(plan)+' plan</div>';(u.windows||[]).forEach(function(w){var left=w.left|0;var r=resetLabel(w.reset_at,w.seconds|0);var tone=left>40?'ok':(left>15?'warn':'low');out+='<div class="usage-row"><div class="usage-top"><span>'+esc(w.label||'Limit')+'</span><span class="pct">'+left+'% left</span></div><div class="bar '+tone+'"><span style="width:'+left+'%"></span></div>'+(r?'<div class="usage-reset">Resets '+esc(r)+'</div>':'')+'</div>';});if(u.credits)out+='<div class="usage-kv"><span>Credits</span><strong>'+esc(u.credits)+'</strong></div>';if(u.resets)out+='<div class="usage-kv"><span>Full reset</span><strong>'+(u.resets|0)+' remaining</strong></div>';return out;}
  function set(id,v){var e=document.getElementById(id);if(e&&v!=null)e.textContent=v;}
  function messageRows(ms){if(!ms.length)return'<tr><td class="empty" colspan="7">No responses recorded since router startup.</td></tr>';return ms.map(function(m){var id=m.response_id||'—';var out='<tr><td>'+esc(new Date(m.at*1000).toLocaleTimeString())+'</td><td><code>'+esc(m.model)+'</code></td><td><code title="'+esc(id)+'">#'+esc(m.sequence)+' · '+esc(id)+'</code></td>';['input_tokens','cached_tokens','output_tokens'].forEach(function(k){out+=m[k]==null?'<td class="num" title="Not reported by upstream">—</td>':'<td class="num">'+esc(m[k].toLocaleString())+'</td>';});return out+'<td>'+esc(m.http_status)+' · '+esc(m.status)+'</td></tr>';}).join('');}
  function tokenChart(ms){
    var totals=[0,0,0],included=0;
    ms.forEach(function(m){var i=m.input_tokens,c=m.cached_tokens,o=m.output_tokens;if(i==null||c==null||o==null||c>i)return;included++;totals[0]+=i-c;totals[1]+=c;totals[2]+=o;});
    var total=totals.reduce(function(a,b){return a+b;},0);
    if(!total)return '<p class="note">No complete token usage reported yet.</p>';
    var labels=['Uncached input','Cached input','Output'],colors=['blue','green','amber'],start=0,stops=[],legend=[];
    totals.forEach(function(n,k){var end=start+n/total*100;stops.push('var(--'+colors[k]+') '+start.toFixed(6)+'% '+end.toFixed(6)+'%');legend.push('<li><span class="token-key" style="background:var(--'+colors[k]+')" aria-hidden="true"></span>'+labels[k]+': <strong>'+n.toLocaleString()+'</strong> ('+(n/total*100).toFixed(1)+'%)</li>');start=end;});
    return '<div class="token-breakdown"><div class="token-pie" aria-hidden="true" style="background:conic-gradient('+stops.join(', ')+')"></div><ul class="token-legend">'+legend.join('')+'</ul></div><p class="note">'+total.toLocaleString()+' tokens · '+included+' of '+ms.length+' recent responses. Includes only responses with complete counts.</p>';
  }
  function apply(d){
    var notice=document.getElementById('update-status');
    var text=d.update_available?'OCX '+d.update_available+' is available. Run ocx update.':'';
    if(notice&&notice.textContent!==text)notice.textContent=text;
    // Re-render changed catalogs on the server to keep one model table template.
    if(d.groups && JSON.stringify(d.groups)!==document.getElementById('models').dataset.groups){
      window.location.reload();
      return;
    }
    connection(true);
    ts=Date.now();
    ago();
    if(d.messages){
      document.getElementById('token-chart').innerHTML=tokenChart(d.messages);
      var rows=document.getElementById('message-rows');
      if(rows)rows.innerHTML=messageRows(d.messages);
    }
    if('usage' in d)document.getElementById('usage-body').innerHTML=usageInner(d.usage);
  }
  function connection(ok){
    set('state',ok?'Running':'Refresh failed');
    var status=document.getElementById('connection');
    if(status)status.classList.toggle('stale',!ok);
  }
  async function refresh(){
    if(rb.disabled)return;
    rb.disabled=true;
    rb.classList.add('spinning');
    try{
      var response=await fetch('/api/overview');
      if(!response.ok)throw Error();
      apply(await response.json());
    }catch(e){
      connection(false);
    }finally{
      rb.disabled=false;
      setTimeout(function(){rb.classList.remove('spinning');},400);
    }
  }
  var rb=document.getElementById('refresh');if(rb)rb.addEventListener('click',refresh);
  setInterval(refresh,30000);
})();
"""


def render_landing(version: str, base_url: str, groups: list[dict], usage: dict | None = None,
                   messages: list[dict] | None = None, *, update_available: str | None = None) -> str:
    update_text = f"OCX {update_available} is available. Run ocx update." if update_available else ""
    total = sum(len(g.get("models", [])) for g in groups)
    catalog = json.dumps(groups, ensure_ascii=False, separators=(",", ":"))
    models_html = _models_section(groups) or '<p class="note">No models available.</p>'
    usage_html = _usage_section(usage)
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>OCX · Router overview</title>
<style>{_CSS}</style>
</head>
<body>
<header class="site-header"><div class="header-inner">
  <div class="brand"><span class="logo" aria-hidden="true"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="5" cy="12" r="2.4"/><circle cx="19" cy="5" r="2.4"/><circle cx="19" cy="19" r="2.4"/><path d="M7.2 10.8 16.8 6.2M7.2 13.2 16.8 17.8"/></svg></span>
    <span class="brand-name">OCX</span><span class="version">v{_esc(version)}</span></div>
  <div class="head-right">
    <span class="status" id="connection"><span class="dot" id="status-dot" aria-hidden="true"></span><span id="state">Running</span></span>
    <button class="icon-btn" id="refresh" type="button" aria-label="Refresh usage and model stats" title="Refresh">
      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a9 9 0 1 1-2.64-6.36M21 3v6h-6"/></svg>
    </button>
  </div>
</div></header>
<main>
  <div class="hero">
    <div>
      <h1>Router overview</h1>
      <p class="summary"><span id="stat-models">{total}</span> models across <span id="stat-providers">{len(groups)}</span> providers</p>
    </div>
    <div class="endpoint">
      <code>{_esc(base_url)}</code>
      <button class="copy" type="button" aria-label="Copy API endpoint" data-copy="{_esc(base_url)}">Copy endpoint</button>
    </div>
  </div>
  <p id="update-status" role="status">{_esc(update_text)}</p>
  <div class="layout">
    <div class="col" id="models" data-groups="{_esc(catalog)}" aria-label="Models">{models_html}</div>
    <div class="col side">
      {usage_html}
      <section class="card token-summary" aria-labelledby="token-chart-title">
        <h2 id="token-chart-title" title="Token breakdown · latest 100 responses">Token breakdown</h2>
        <div id="token-chart">{_token_chart(messages or [])}</div>
      </section>
      <section class="card panel" aria-label="Quick commands"><h2>Quick commands</h2>
        <div class="command"><code>pi --list-models ocx</code><button class="copy" type="button" aria-label="Copy pi list models command" data-copy="pi --list-models ocx">Copy</button></div>
        <div class="command"><code>ocx status</code><button class="copy" type="button" aria-label="Copy status command" data-copy="ocx status">Copy</button></div>
        <div class="command"><code>ocx start</code><button class="copy" type="button" aria-label="Copy start command" data-copy="ocx start">Copy</button></div>
      </section>
    </div>
  </div>
  <section class="card message-usage" aria-labelledby="messages-title">
    <header class="provider-head"><h2 id="messages-title">Token usage per response</h2><span class="badge">Latest 100</span></header>
    <div class="table-scroll" tabindex="0" role="region" aria-label="Per-response token usage, scroll horizontally">
      <table><caption>Token counts reported by upstream for each model response, newest first</caption>
        <thead><tr><th scope="col">Time</th><th scope="col">Model</th><th scope="col">Response</th>
          <th scope="col">Input (total)</th><th scope="col">Cached input</th><th scope="col">Output</th><th scope="col">Status</th></tr></thead>
        <tbody id="message-rows">{_message_rows(messages or [])}</tbody>
      </table>
    </div>
    <p class="note">Cached input is included in total input. — means not reported, not zero. A chat turn can use several responses. Only usage metadata is kept in memory.</p>
  </section>
</main>
<footer>Local router · API requests require the router token. No credentials are shown here.</footer>
<script>{_JS}</script>
</body>
</html>"""
