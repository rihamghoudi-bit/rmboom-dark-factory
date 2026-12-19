PAGE = r'''<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Exposure · Operations dashboard</title>
<style>
:root{--bg:#f4f6fa;--card:#fff;--ink:#16202e;--muted:#5b6778;--line:#dde3ec;--brand:#2459d6;--brand-ink:#fff;
--open:#2f7d4f;--open-bg:#e4f4ea;--over:#b4570d;--over-bg:#fdecd8;--exp:#b3261e;--exp-bg:#fde4e2;--focus:#0b3fa8}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,Helvetica,Arial,sans-serif}
header{background:#101a2b;color:#fff;padding:14px 20px;display:flex;flex-wrap:wrap;align-items:baseline;gap:6px 16px}
header h1{font-size:1.15rem;margin:0;font-weight:650;letter-spacing:.01em}
header p{margin:0;color:#aab7cc;font-size:.9rem}
main{max-width:1100px;margin:0 auto;padding:18px 16px 40px}
.panel{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px;margin-bottom:16px}
.access{display:flex;flex-wrap:wrap;gap:10px;align-items:flex-end}
.access label,.filter label{display:block;font-size:.8rem;font-weight:600;color:var(--muted);margin-bottom:4px;text-transform:uppercase;letter-spacing:.04em}
.field{flex:1 1 260px;min-width:0}
input[type=password],input[type=text],select{width:100%;font:inherit;padding:10px 12px;border:1px solid #b8c2d1;border-radius:8px;background:#fff;color:var(--ink)}
button{font:inherit;font-weight:600;padding:10px 18px;border-radius:8px;border:1px solid var(--brand);background:var(--brand);color:var(--brand-ink);cursor:pointer;min-height:42px}
button.secondary{background:#fff;color:var(--brand)}
button:disabled{opacity:.55;cursor:not-allowed}
:focus-visible{outline:3px solid var(--focus);outline-offset:2px}
.error{margin-top:12px;padding:10px 12px;border-radius:8px;background:var(--exp-bg);color:#7a1610;border:1px solid #f1b5b0;font-weight:600}
.status{margin:12px 0 0;color:var(--muted);font-size:.92rem}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px}
.card .k{font-size:.75rem;text-transform:uppercase;letter-spacing:.05em;color:var(--muted);font-weight:650}
.card .v{font-size:1.7rem;font-weight:700;font-variant-numeric:tabular-nums;margin-top:4px;word-break:break-all}
.filter{display:flex;flex-wrap:wrap;gap:12px;align-items:flex-end;justify-content:space-between;margin-bottom:12px}
.filter .field{flex:0 1 240px}
.filter h2{margin:0;font-size:1.05rem}
.legend{color:var(--muted);font-size:.85rem}
.rows{display:flex;flex-direction:column;gap:8px}
.row{display:grid;grid-template-columns:minmax(130px,1.1fr) minmax(130px,1.2fr) minmax(90px,.8fr) minmax(80px,.6fr) 100px;gap:6px 12px;align-items:center;border:1px solid var(--line);border-radius:10px;padding:10px 12px;background:#fff}
.row .lbl{display:none;font-size:.7rem;text-transform:uppercase;color:var(--muted);letter-spacing:.04em;font-weight:650}
.row .id{font-weight:650;word-break:break-all}
.row .sub{display:block;color:var(--muted);font-size:.8rem;font-weight:400}
.row .num,.row .ver{font-variant-numeric:tabular-nums;word-break:break-all}
.badge{display:inline-block;padding:3px 10px;border-radius:999px;font-size:.8rem;font-weight:700;text-align:center}
.badge.open{background:var(--open-bg);color:var(--open)}
.badge.overdue{background:var(--over-bg);color:var(--over)}
.badge.exploited{background:var(--exp-bg);color:var(--exp)}
.empty,.idle{padding:28px 12px;text-align:center;color:var(--muted)}
.spinner{display:inline-block;width:14px;height:14px;border:2px solid #b8c2d1;border-top-color:var(--brand);border-radius:50%;animation:s .8s linear infinite;vertical-align:-2px;margin-right:8px}
@keyframes s{to{transform:rotate(360deg)}}
@media (prefers-reduced-motion:reduce){.spinner{animation:none}}
@media (max-width:720px){
 .row{grid-template-columns:1fr 1fr}
 .row .lbl{display:block}
 .row>div:first-child{grid-column:1/-1}
 .row>div:last-child{grid-column:1/-1}
}
[hidden]{display:none!important}
</style>
</head>
<body>
<header><h1>Exposure</h1><p>Operations dashboard · what each deployment runs and what it is exposed to</p></header>
<main>
 <section class="panel" aria-labelledby="access-h">
  <h2 id="access-h" style="margin:0 0 10px;font-size:1.05rem">Access</h2>
  <form class="access" id="access" autocomplete="off">
   <div class="field"><label for="token">Ops token</label>
    <input id="token" data-testid="dashboard-token" type="password" autocomplete="off" spellcheck="false" placeholder="Paste the ops token"></div>
   <button type="submit" id="open" data-testid="dashboard-open">Open</button>
   <button type="button" id="refresh" class="secondary" data-testid="dashboard-refresh">Refresh</button>
  </form>
  <div id="error" class="error" role="alert" data-testid="dashboard-error" hidden></div>
  <p id="status" class="status" role="status" aria-live="polite">Enter the ops token and press Open to read the fleet.</p>
 </section>

 <section id="fleet" hidden aria-label="Fleet">
  <div class="cards" aria-label="Summary">
   <div class="card"><div class="k">Day</div><div class="v" id="s-day" data-testid="summary-day">0</div></div>
   <div class="card"><div class="k">Open exposures</div><div class="v" id="s-open" data-testid="summary-open-exposures">0</div></div>
   <div class="card"><div class="k">Overdue</div><div class="v" id="s-over" data-testid="summary-overdue">0</div></div>
   <div class="card"><div class="k">Exploited, open</div><div class="v" id="s-exp" data-testid="summary-exploited-open">0</div></div>
   <div class="card"><div class="k">Risk</div><div class="v" id="s-risk" data-testid="summary-risk">0</div></div>
  </div>

  <section class="panel" style="margin-top:16px" aria-labelledby="exp-h">
   <div class="filter">
    <div><h2 id="exp-h">Open exposures</h2><div class="legend" id="shown">First 50 by deployment, then advisory</div></div>
    <div class="field"><label for="eco">Ecosystem</label>
     <select id="eco" data-testid="exposures-ecosystem">
      <option value="">All ecosystems</option>
      <option value="plain">plain</option>
      <option value="wren">wren</option>
      <option value="heron">heron</option>
      <option value="crane">crane</option>
     </select></div>
   </div>
   <div id="rows" class="rows" data-testid="exposures"></div>
   <div id="empty" class="empty" hidden>No open exposures in this view.</div>
  </section>
 </section>
</main>
<script>
(function(){
 var $=function(id){return document.getElementById(id)};
 var tokenEl=$('token'),openBtn=$('open'),refreshBtn=$('refresh'),errEl=$('error'),statusEl=$('status'),
     fleet=$('fleet'),rows=$('rows'),emptyEl=$('empty'),ecoEl=$('eco'),shown=$('shown');
 var token='',busy=false,loaded=false,serial=0;
 function setStatus(t,spin){statusEl.textContent='';if(spin){var s=document.createElement('span');s.className='spinner';statusEl.appendChild(s)}statusEl.appendChild(document.createTextNode(t))}
 function showError(m){errEl.textContent=m;errEl.hidden=false}
 function clearError(){errEl.textContent='';errEl.hidden=true}
 function hideFleet(){fleet.hidden=true;while(rows.firstChild)rows.removeChild(rows.firstChild);loaded=false}
 function api(path,tok){return fetch(path,{headers:{'Authorization':'Bearer '+tok},cache:'no-store'}).then(function(r){
   return r.text().then(function(t){var j=null;try{j=JSON.parse(t)}catch(e){}return {status:r.status,body:j}})})}
 function el(tag,cls,text){var e=document.createElement(tag);if(cls)e.className=cls;if(text!==undefined)e.textContent=text;return e}
 function cell(label,child,testid){var d=el('div');d.appendChild(el('span','lbl',label));if(testid)child.setAttribute('data-testid',testid);d.appendChild(child);return d}
 function render(summary,list){
  $('s-day').textContent=String(summary.day);$('s-open').textContent=String(summary.open_exposures);
  $('s-over').textContent=String(summary.overdue);$('s-exp').textContent=String(summary.exploited_open);
  $('s-risk').textContent=String(summary.risk);
  while(rows.firstChild)rows.removeChild(rows.firstChild);
  list.forEach(function(x){
   var id=x.deployment_id+'/'+x.advisory_id;
   var state=x.exploited?'exploited':(x.overdue?'overdue':'open');
   var r=el('div','row');r.setAttribute('data-testid','exposure-'+id);
   var a=el('div');a.appendChild(el('span','lbl','Deployment / advisory'));
   var t=el('span','id',x.deployment_id);t.appendChild(el('span','sub','advisory '+x.advisory_id));a.appendChild(t);r.appendChild(a);
   r.appendChild(cell('Package',el('span','id',x.ecosystem+' '+x.package),'exposure-'+id+'-package'));
   r.appendChild(cell('Version',el('span','ver',String(x.version)),'exposure-'+id+'-version'));
   r.appendChild(cell('Fix by day',el('span','num',String(x.fix_by)),'exposure-'+id+'-due'));
   var b=el('span','badge '+state,state);b.setAttribute('data-testid','exposure-'+id+'-state');
   var sc=el('div');sc.appendChild(el('span','lbl','State'));sc.appendChild(b);r.appendChild(sc);
   rows.appendChild(r)});
  emptyEl.hidden=list.length>0;
  shown.textContent=list.length?('Showing '+list.length+(ecoEl.value?'':' of '+summary.open_exposures)+(ecoEl.value?' in '+ecoEl.value:'')+' · by deployment, then advisory'):'First 50 by deployment, then advisory';
  fleet.hidden=false;loaded=true;
 }
 function load(tok,keepFleet){
  if(busy)return;busy=true;var my=++serial;
  openBtn.disabled=refreshBtn.disabled=true;clearError();setStatus('Loading the fleet…',true);
  var eco=ecoEl.value,q='/exposures?limit=50'+(eco?'&ecosystem='+encodeURIComponent(eco):'');
  Promise.all([api('/summary',tok),api(q,tok)]).then(function(res){
   if(my!==serial)return;
   var s=res[0],e=res[1];
   if(s.status===401||s.status===403||e.status===401||e.status===403){
     token='';hideFleet();showError('That token is not the ops token. The fleet is not shown.');setStatus('Enter the ops token and press Open to read the fleet.');return}
   if(s.status!==200||e.status!==200||!s.body||!e.body){
     if(!keepFleet)hideFleet();showError('The service answered '+(s.status!==200?s.status:e.status)+'. Try again.');setStatus('Could not read the fleet.');return}
   token=tok;render(s.body,e.body.exposures);
   setStatus('Updated · day '+s.body.day+' · '+s.body.open_exposures+' open exposure'+(s.body.open_exposures===1?'':'s'));
  }).catch(function(){
   if(my!==serial)return;if(!keepFleet)hideFleet();showError('The service could not be reached. Check the connection and try again.');setStatus('Could not read the fleet.');
  }).then(function(){busy=false;openBtn.disabled=refreshBtn.disabled=false});
 }
 $('access').addEventListener('submit',function(ev){ev.preventDefault();hideFleet();load(tokenEl.value,false)});
 openBtn.addEventListener('click',function(ev){ev.preventDefault();hideFleet();load(tokenEl.value,false)});
 refreshBtn.addEventListener('click',function(){load(loaded?token:tokenEl.value,loaded)});
 ecoEl.addEventListener('change',function(){if(loaded)load(token,true)});
})();
</script>
</body>
</html>
'''
