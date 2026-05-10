import sys
sys.stdout.reconfigure(encoding='utf-8')

with open(r'D:\try\حم\dba-agent\dashboard\index.html', 'r', encoding='utf-8') as f:
    lines = f.readlines()

# ── 1. Inject SOC CSS before </style> at line ~2045 (first style block) ───────
css_block_end = None
for i, l in enumerate(lines):
    if l.strip() == '</style>' and i < 300:
        css_block_end = i
        break

soc_css = """
/* ── SOC-lite / Security Operations Center ───────────────────────────────── */
.soc-header-bar {
  display: flex; align-items: center; gap: 12px;
  background: rgba(255,51,85,.04); border: 1px solid rgba(255,51,85,.15);
  border-radius: 10px; padding: 10px 16px; margin-bottom: 12px; flex-wrap: wrap;
}
.soc-header-title { font-size: 15px; font-weight: 700; color: var(--red); letter-spacing: .5px; flex: 1; }
.soc-header-meta { display: flex; gap: 16px; align-items: center; }
.soc-meta-label { font-size: 10px; font-family: var(--mono); color: var(--text3); white-space: nowrap; }
.soc-header-actions { display: flex; gap: 8px; align-items: center; }
.soc-kpi-row {
  display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; margin-bottom: 14px;
}
.soc-kpi-card {
  background: rgba(255,255,255,.03); border: 1px solid rgba(255,255,255,.08);
  border-radius: 10px; padding: 14px 16px; display: flex; align-items: center;
  gap: 14px; transition: border-color .3s;
}
.soc-kpi-card:hover { border-color: rgba(255,255,255,.15); }
.soc-kpi-icon { font-size: 26px; flex-shrink: 0; }
.soc-kpi-body { flex: 1; min-width: 0; }
.soc-kpi-value { font-size: 22px; font-weight: 800; color: var(--text); line-height: 1; font-family: var(--mono); }
.soc-kpi-label { font-size: 10px; font-weight: 600; color: var(--text3); text-transform: uppercase; letter-spacing: .5px; margin-top: 4px; }
.soc-kpi-sub { font-size: 9px; color: var(--text3); margin-top: 2px; font-family: var(--mono); }
.soc-kpi-card.kpi-critical { border-color: rgba(255,51,85,.4); }
.soc-kpi-card.kpi-critical .soc-kpi-value { color: var(--red); }
.soc-kpi-card.kpi-warning { border-color: rgba(255,183,0,.3); }
.soc-kpi-card.kpi-warning .soc-kpi-value { color: var(--amber); }
.soc-kpi-card.kpi-ok { border-color: rgba(0,255,136,.2); }
.soc-kpi-card.kpi-ok .soc-kpi-value { color: var(--green); }
.rec-card {
  background: rgba(255,255,255,.03); border: 1px solid rgba(255,255,255,.08);
  border-radius: 8px; padding: 12px 14px; border-left: 3px solid;
}
.rec-card.rec-critical { border-left-color: var(--red); background: rgba(255,51,85,.04); }
.rec-card.rec-high { border-left-color: var(--amber); background: rgba(255,183,0,.04); }
.rec-card.rec-medium { border-left-color: var(--amber); border-color: rgba(255,183,0,.15); }
.rec-card.rec-low { border-left-color: var(--green); }
.rec-header { display: flex; align-items: center; gap: 8px; margin-bottom: 6px; flex-wrap: wrap; }
.rec-id { font-size: 10px; font-family: var(--mono); color: var(--text3); }
.rec-category { font-size: 10px; color: var(--text3); margin-left: auto; }
.rec-title { font-size: 12px; font-weight: 700; color: var(--text); margin-bottom: 4px; }
.rec-impact { font-size: 11px; color: var(--text2); margin-bottom: 6px; }
.rec-steps { font-size: 10px; color: var(--text2); margin-bottom: 4px; }
.rec-steps > div { margin-top: 2px; }
.rec-ref { font-size: 9px; color: var(--blue); font-family: var(--mono); margin-top: 4px; }
.mini-filter {
  background: rgba(255,255,255,.05); border: 1px solid rgba(255,255,255,.1);
  border-radius: 4px; color: var(--text); font-size: 10px; padding: 2px 8px;
  outline: none; font-family: var(--font); min-width: 80px;
}
.mini-filter:focus { border-color: rgba(255,51,85,.4); }
.mini-filter option { background: var(--bg); }
"""

if css_block_end is not None:
    lines.insert(css_block_end, soc_css)
    print(f'CSS injected at line {css_block_end+1}')
else:
    print('ERROR: Could not find </style> for CSS injection')

# ── 2. Replace old loadSecurity JS function (lines 6233-6304) ────────────────
# Find the exact line indices
async_start = None
capacity_comment = None
for i, l in enumerate(lines):
    if 'async function loadSecurity() {' in l and async_start is None:
        async_start = i
    if capacity_comment is None and '// ─── Capacity' in l and 'Page' in lines[i] and i > 6300:
        capacity_comment = i

print(f'async_start={async_start}, capacity_comment={capacity_comment}, total={len(lines)}')

if async_start is None:
    print('ERROR: Could not find async function loadSecurity')
    sys.exit(1)

if capacity_comment is None:
    # fallback: search from async_start to async_start+100
    for i in range(async_start, min(async_start+100, len(lines))):
        if '// ─── Capacity' in lines[i]:
            capacity_comment = i
            break

if capacity_comment is None:
    capacity_comment = async_start + 73  # approximate

# Replace lines [async_start, capacity_comment) with new function
new_func = """var _secAutoRefresh = null;
var _secData = null;

function toggleSecAutoRefresh() {
  var cb = document.getElementById('sec-auto-refresh');
  if (cb && cb.checked) { _secAutoRefresh = setInterval(loadSecurity, 60000); }
  else { clearInterval(_secAutoRefresh); _secAutoRefresh = null; }
}

function fmtTs(v) { if (!v) return '-'; try { return v.slice(0,16).replace('T',' '); } catch(e) { return v; } }
function fmtDt(v) { if (!v) return '-'; try { return v.slice(0,10); } catch(e) { return v; } }
function riskBadge(v) { var s=String(v||'INFO').toUpperCase(); if(s==='CRITICAL'||s==='HIGH'||s==='HIGH_EXPOSURE')return 'badge-red'; if(s==='MEDIUM'||s==='MODERATE_EXPOSURE'||s==='WARN')return 'badge-amber'; if(s==='LOW'||s==='PASS'||s==='SECURE'||s==='INFO'||s==='LOW_EXPOSURE')return 'badge-green'; return 'badge-gray'; }
function actionBtn(label,cls,onclick,title) { return '<button class="btn '+cls+' btn-sm" onclick="'+onclick+'" title="'+(title||label)+'">'+label+'</button>'; }
function confirmAction(msg,fn) { if(confirm(msg)) fn(); }
function escHtml(s) { if(!s)return ''; return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;'); }
async function secApi(method,url,body) { var r=await fetch(url,{method:method,headers:{'Content-Type':'application/json','X-Admin-Token':TOKEN},body:body?JSON.stringify(body):undefined}); return r.json(); }

async function loadSecurity() {
  ['sec-failed-tbody','sec-threat-tbody','sec-config-tbody','sec-surface-tbody',
   'sec-priv-tbody','sec-unused-tbody','sec-perm-tbody','sec-orphan-tbody',
   'sec-sessions-tbody','sec-perm-explorer-tbody','sec-compliance-tbody',
   'sec-encryption-tbody','sec-timeline-tbody'].forEach(function(id){showLoading(id,3);});
  try {
    var r = await fetch(API+'/api/security');
    var d = await r.json();
    if (d.error) { toast(d.error,'error'); return; }
    _secData = d;
    document.getElementById('sec-gen-time').textContent = 'Generated: '+(d.generated_at?d.generated_at.slice(0,16).replace('T',' '):'-');
    document.getElementById('sec-col-time').textContent = 'Collection: '+(d.collection_time_ms||0)+'ms';
    var rs=d.risk_score||0, rl=d.risk_level||'LOW';
    document.getElementById('soc-risk-value').textContent=rs+'/100';
    document.getElementById('soc-risk-level').textContent=rl;
    document.getElementById('soc-risk-value').parentElement.parentElement.className='soc-kpi-card '+(rs>=60?'kpi-critical':rs>=30?'kpi-warning':'kpi-ok');
    var sp=d.attack_surface_score||0, sl=d.attack_surface_level||'LOW_EXPOSURE';
    document.getElementById('soc-surface-value').textContent=sp+'/100';
    document.getElementById('soc-surface-level').textContent=sl;
    document.getElementById('soc-surface-value').parentElement.parentElement.className='soc-kpi-card '+(sp>=60?'kpi-critical':sp>=30?'kpi-warning':'kpi-ok');
    var comp=d.compliance_score||100, compF=d.compliance_failures||0, compW=d.compliance_warnings||0;
    document.getElementById('soc-compliance-value').textContent=comp+'%';
    document.getElementById('soc-compliance-sub').textContent=compF+' fail, '+compW+' warn';
    document.getElementById('soc-compliance-value').parentElement.parentElement.className='soc-kpi-card '+(comp<70?'kpi-critical':comp<85?'kpi-warning':'kpi-ok');
    var alerts=d.alerts||[];
    var critN=alerts.filter(function(a){return a.severity==='CRITICAL';}).length;
    var highN=alerts.filter(function(a){return a.severity==='HIGH';}).length;
    document.getElementById('soc-alerts-count').textContent=alerts.length;
    document.getElementById('soc-alerts-breakdown').textContent=critN?critN+' critical, '+highN+' high':highN+' high';
    document.getElementById('soc-alerts-count').parentElement.parentElement.className='soc-kpi-card '+(critN>0?'kpi-critical':highN>0?'kpi-warning':'kpi-ok');
    renderAlertBanner('sec-alerts-container',alerts);
    document.getElementById('sec-failed-count').textContent=d.failed_logins?d.failed_logins.length:0;
    document.getElementById('sec-failed-tbody').innerHTML=(d.failed_logins||[]).map(function(f){var sev=(f.attempt_count||1)>=5?'CRITICAL':(f.attempt_count||1)>=3?'HIGH':'MEDIUM';return '<tr><td style="font-family:var(--mono);font-weight:600;color:var(--amber)">'+escHtml(f.login_name||'?')+'</td><td style="font-size:10px;color:var(--text2)">'+truncate(escHtml(f.details||''),60)+'</td><td><span class="badge '+(sev==='CRITICAL'?'badge-red':sev==='HIGH'?'badge-amber':'badge-gray')+'">'+f.attempt_count+'</span></td><td style="font-family:var(--mono);font-size:10px">'+fmtTs(f.first_attempt)+'</td><td style="font-family:var(--mono);font-size:10px">'+fmtTs(f.last_attempt)+'</td><td><span class="badge '+riskBadge(sev)+'">'+sev+'</span></td></tr>';}).join('')||'<tr><td colspan="6"><div class="empty">No failed logins detected</div></td></tr>';
    document.getElementById('sec-threat-count').textContent=d.threat_detection?d.threat_detection.length:0;
    document.getElementById('sec-threat-tbody').innerHTML=(d.threat_detection||[]).map(function(t){var sev=t.threat_level||'INFO',priv=t.privilege_level||'STANDARD';return '<tr><td style="font-family:var(--mono)">'+t.session_id+'</td><td style="font-family:var(--mono)">'+(t.login_name||'—')+'</td><td style="font-size:10px"><span style="color:var(--text3)">'+(t.host_name||'?')+'</span><br><span style="color:var(--blue)">'+truncate(t.program_name||'—',25)+'</span></td><td><span class="badge badge-blue">'+(t.db_name||'—')+'</span></td><td><span class="badge '+riskBadge(sev)+'">'+sev+'</span></td><td style="font-size:10px;color:var(--amber)">'+(truncate(t.threat_description||'',40)||'—')+'</td><td><span class="badge '+(priv==='CRITICAL'?'badge-red':'badge-green')+'">'+priv+'</span></td><td>'+actionBtn('Kill','btn-red',"confirmAction('Kill session "+t.session_id+"?','()=>secKillSession("+t.session_id+")')",'Kill session')+'</td></tr>';}).join('')||'<tr><td colspan="8"><div class="empty">No threats detected</div></td></tr>';
    var cfgAll=d.dangerous_configs||[], cfgActive=cfgAll.filter(function(c){return c.value_in_use==1;});
    document.getElementById('sec-config-count').textContent=cfgActive.length+' active';
    document.getElementById('sec-config-tbody').innerHTML=cfgAll.map(function(c){var active=c.value_in_use==1,rl=c.risk_level||'LOW';return '<tr><td style="font-family:var(--mono);font-weight:600;'+(active?'color:var(--red)':'')+'">'+escHtml(c.config_name)+'</td><td><span class="badge '+(active?'badge-red':'badge-green')+'">'+(c.value_in_use==null?'?':c.value_in_use==1?'ON':'OFF')+'</span></td><td><span class="badge '+riskBadge(rl)+'">'+rl+'</span></td><td style="font-size:10px;color:var(--text2)">'+truncate(escHtml(c.config_description||c.description||''),50)+'</td><td>'+(active?'<span style="font-size:10px;color:var(--amber)">Needs remediation</span>':'<span style="color:var(--green)">OK</span>')+'</td></tr>';}).join('')||'<tr><td colspan="5"><div class="empty">No dangerous configs</div></td></tr>';
    document.getElementById('sec-surface-count').textContent=d.attack_surface?d.attack_surface.length:0;
    document.getElementById('sec-surface-tbody').innerHTML=(d.attack_surface||[]).map(function(a){var rl=a.severity||'SECURE';return '<tr><td style="font-family:var(--mono);font-weight:600">'+escHtml(a.config_name)+'</td><td><span class="badge '+riskBadge(rl)+'">'+a.config_value+'</span></td><td><span class="badge '+riskBadge(rl)+'">'+rl+'</span></td><td style="font-size:10px">'+truncate(escHtml(a.risk_description||''),50)+'</td><td style="font-size:10px;color:var(--green)">'+truncate(escHtml(a.remediation||''),50)+'</td></tr>';}).join('')||'<tr><td colspan="5"><div class="empty">Attack surface is clean</div></td></tr>';
    document.getElementById('sec-priv-count').textContent=d.privileged_accounts?d.privileged_accounts.length:0;
    document.getElementById('sec-priv-tbody').innerHTML=(d.privileged_accounts||[]).map(function(a){var isSa=a.is_sa||(a.login_name&&a.login_name.toLowerCase()==='sa'),dis=a.is_disabled;return '<tr><td style="font-family:var(--mono);font-weight:700;color:'+(isSa?'var(--red)':dis?'var(--text3)':'var(--amber)')+'">'+escHtml(a.login_name)+'</td><td><span class="badge badge-gray">'+(a.login_type||'')+'</span></td><td><span class="badge '+(a.highest_role==='SYSADMIN'?'badge-red':'badge-amber')+'">'+(a.highest_role||'')+'</span></td><td>'+(isSa?'<span class="badge badge-red">SA</span>':'')+'</td><td style="font-family:var(--mono);font-size:10px">'+fmtDt(a.last_login_date)+'</td><td>'+(dis?'<span class="badge badge-gray">disabled</span>':'<span class="badge badge-green">active</span>')+'</td><td style="font-family:var(--mono);font-size:10px">'+fmtDt(a.modify_date)+'</td><td>'+(!dis?actionBtn('Disable','btn-amber',"confirmAction('Disable login '+escHtml(a.login_name)+'?','()=>secDisableLogin("+JSON.stringify(a.login_name)+")')",'Disable this login'):'')+'</td></tr>';}).join('')||'<tr><td colspan="8"><div class="empty">No privileged accounts</div></td></tr>';
    document.getElementById('sec-unused-count').textContent=d.unused_accounts?d.unused_accounts.length:0;
    document.getElementById('sec-unused-tbody').innerHTML=(d.unused_accounts||[]).map(function(a){var st=a.account_status||a.type_desc||'',st_cls=st==='disabled'?'badge-gray':st==='weak_policy'?'badge-amber':'badge-green';return '<tr><td style="font-family:var(--mono)">'+escHtml(a.login_name)+'</td><td><span class="badge badge-gray">'+(a.type_desc||'')+'</span></td><td style="color:var(--amber)">'+(fmtDt(a.last_login_date)||'Never')+'</td><td style="font-family:var(--mono);font-size:10px">'+fmtDt(a.create_date)+'</td><td><span class="badge '+st_cls+'">'+st+'</span></td><td>'+actionBtn('Disable','btn-amber',"confirmAction('Disable unused login '+escHtml(a.login_name)+'?','()=>secDisableLogin("+JSON.stringify(a.login_name)+")')",'Disable')+'</td></tr>';}).join('')||'<tr><td colspan="6"><div class="empty">No unused accounts</div></td></tr>';
    document.getElementById('sec-perm-count').textContent=d.excessive_perms?d.excessive_perms.length:0;
    document.getElementById('sec-perm-tbody').innerHTML=(d.excessive_perms||[]).map(function(p){var rl=p.risk_level||'LOW';return '<tr><td style="font-family:var(--mono)">'+escHtml(p.db_user)+'</td><td><span class="badge '+riskBadge(rl)+'">'+p.permission_name+'</span></td><td><span class="badge '+riskBadge(rl)+'">'+rl+'</span></td><td>'+(p.state_desc||'')+'</td><td style="color:var(--text2)">'+(p.object_name||p.class_desc||'DB')+'</td><td>'+actionBtn('Revoke','btn-red',"confirmAction('Revoke '+p.permission_name+' from '+escHtml(p.db_user)+'?','()=>secRevokePerm("+JSON.stringify(p.db_user)+","+JSON.stringify(p.permission_name)+","+JSON.stringify(p.object_name||'')+")')",'Revoke permission')+'</td></tr>';}).join('')||'<tr><td colspan="6"><div class="empty">No excessive permissions</div></td></tr>';
    document.getElementById('sec-orphan-count').textContent=d.orphaned_users?d.orphaned_users.length:0;
    document.getElementById('sec-orphan-tbody').innerHTML=(d.orphaned_users||[]).map(function(u){var st=u.orphan_status||'ORPHANED';return '<tr><td style="font-family:var(--mono)">'+escHtml(u.db_user)+'</td><td>'+(u.type_desc||'')+'</td><td>'+(u.default_schema_name||'—')+'</td><td><span class="badge '+(st==='ORPHANED'?'badge-amber':'badge-green')+'">'+st+'</span></td><td style="font-family:var(--mono);font-size:10px">'+fmtDt(u.create_date)+'</td></tr>';}).join('')||'<tr><td colspan="5"><div class="empty">No orphaned users</div></td></tr>';
    document.getElementById('sec-sessions-count').textContent=d.active_sessions?d.active_sessions.length:0;
    document.getElementById('sec-sessions-tbody').innerHTML=(d.active_sessions||[]).map(function(s){var thrLv=(d.threat_detection||[]).find(function(t){return String(t.session_id)===String(s.session_id);});thrLv=(thrLv?thrLv.threat_level:'INFO');var isHigh=thrLv==='HIGH'||thrLv==='CRITICAL';return '<tr style="'+(isHigh?'background:rgba(255,51,85,.05)':'')+'"><td style="font-family:var(--mono)">'+s.session_id+'</td><td style="font-family:var(--mono)">'+(s.login_name||'—')+'</td><td style="font-size:10px">'+(s.host_name||'—')+'</td><td style="font-size:10px;color:var(--text2)">'+truncate(s.program_name||'—',28)+'</td><td><span class="badge badge-blue">'+(s.db_name||'—')+'</span></td><td><span class="badge '+(s.status==='running'?'badge-green':'badge-gray')+'">'+(s.status||'—')+'</span></td><td>'+(s.open_transaction_count||0)+'</td><td>'+fmt(s.cpu_time,0)+'</td><td>'+(isHigh?'<span class="badge badge-red">'+thrLv+'</span>':'')+'</td><td>'+actionBtn('Kill','btn-red btn-sm',"confirmAction('Kill session '+s.session_id+'?','()=>secKillSession("+s.session_id+")')",'Kill session')+'</td></tr>';}).join('')||'<tr><td colspan="10"><div class="empty">No active sessions</div></td></tr>';
    var peAll=d.permission_explorer||[];
    document.getElementById('sec-perm-explorer-count').textContent=peAll.length+' logins';
    document.getElementById('sec-perm-explorer-tbody').innerHTML=peAll.map(function(p){return '<tr><td style="font-family:var(--mono);font-weight:700;color:'+(p.is_privileged?'var(--red)':'var(--text2)')+'">'+escHtml(p.login_name)+'</td><td><span class="badge badge-gray">'+(p.login_type||'')+'</span></td><td><span class="badge '+(p.server_roles==='SYSADMIN'?'badge-red':'badge-amber')+'">'+(p.server_roles||'NONE')+'</span></td><td style="font-size:10px">'+(p.permission_name||'—')+' '+(p.state_desc||'')+'</td><td>'+(p.is_disabled?'<span class="badge badge-gray">disabled</span>':'<span class="badge badge-green">active</span>')+'</td></tr>';}).join('')||'<tr><td colspan="5"><div class="empty">No server logins</div></td></tr>';
    var compAll=d.compliance_checks||[];
    document.getElementById('sec-compliance-fail').textContent=compAll.filter(function(c){return c.status==='FAIL';}).length+' fail';
    document.getElementById('sec-compliance-warn').textContent=compAll.filter(function(c){return c.status==='WARN';}).length+' warn';
    document.getElementById('sec-compliance-tbody').innerHTML=compAll.map(function(c){return '<tr><td style="font-weight:600">'+escHtml(c.check_name||'')+'</td><td style="font-size:10px;color:var(--text3)">'+escHtml(c.category||'')+'</td><td><span class="badge '+riskBadge(c.status||'INFO')+'">'+(c.status||'?')+'</span></td><td style="font-size:10px">'+truncate(escHtml(c.recommendation||''),70)+'</td></tr>';}).join('')||'<tr><td colspan="4"><div class="empty">No compliance checks</div></td></tr>';
    document.getElementById('sec-encryption-count').textContent=d.encryption?d.encryption.length:0;
    document.getElementById('sec-encryption-tbody').innerHTML=(d.encryption||[]).map(function(e){var cs=e.cert_status||'VALID';return '<tr><td style="font-weight:600">'+escHtml(e.database_name||'?')+'</td><td><span class="badge '+riskBadge(e.status_color==='red'?'FAIL':e.status_color==='amber'?'WARN':'PASS')+'">'+(e.encryption_status||'?')+'</span></td><td style="font-size:10px">'+(e.cert_name||'N/A')+'</td><td style="font-family:var(--mono);font-size:10px">'+fmtDt(e.expiry_date)+'</td><td><span class="badge '+riskBadge(cs==='EXPIRED'?'FAIL':cs==='EXPIRING_SOON'?'WARN':'PASS')+'">'+cs+'</span></td></tr>';}).join('')||'<tr><td colspan="5"><div class="empty">No encryption info</div></td></tr>';
    document.getElementById('sec-timeline-count').textContent=d.audit_timeline?d.audit_timeline.length:0;
    document.getElementById('sec-timeline-tbody').innerHTML=(d.audit_timeline||[]).map(function(t){return '<tr><td style="font-family:var(--mono);font-size:10px">'+fmtTs(t.event_time||t.event_date)+'</td><td><span class="badge badge-gray">'+(t.event_category||'')+'</span></td><td style="font-family:var(--mono)">'+escHtml(t.target_name||'')+'</td><td><span class="badge badge-blue">'+(t.target_type||'')+'</span></td><td><span class="badge '+riskBadge(t.severity||'INFO')+'">'+(t.action||'')+'</span></td><td><span class="badge '+riskBadge(t.severity||'INFO')+'">'+(t.severity||'INFO')+'</span></td><td style="font-size:10px;color:var(--text2)">'+truncate(escHtml(t.details||''),50)+'</td></tr>';}).join('')||'<tr><td colspan="7"><div class="empty">No audit history</div></td></tr>';
    document.getElementById('sec-recs-count').textContent=d.security_recommendations?d.security_recommendations.length:0;
    document.getElementById('sec-recs-container').innerHTML=(d.security_recommendations||[]).map(function(r){var sev=r.severity||'MEDIUM';return '<div class="rec-card rec-'+sev.toLowerCase()+'"><div class="rec-header"><span class="rec-id">'+(r.id||'')+'</span><span class="badge '+riskBadge(sev)+'">'+sev+'</span><span class="rec-category">'+(r.category||'')+'</span></div><div class="rec-title">'+escHtml(r.recommendation||'')+'</div><div class="rec-impact">'+escHtml(r.impact||'')+'</div><div class="rec-steps"><strong>Steps:</strong> '+(r.steps||[]).map(function(s){return '<div>* '+escHtml(s)+'</div>';}).join('')+'</div>'+(r.compliance_ref?'<div class="rec-ref">'+escHtml(r.compliance_ref)+'</div>':'')+'</div>';}).join('')||'<div class="empty" style="grid-column:1/-1">No recommendations</div>';
    document.getElementById('sec-sens-sp-count').textContent=d.sensitive_sp_grants?d.sensitive_sp_grants.length:0;
    document.getElementById('sec-sens-sp-tbody').innerHTML=(d.sensitive_sp_grants||[]).map(function(s){return '<tr><td style="font-family:var(--mono)">'+escHtml(s.grantee||'')+'</td><td><span class="badge badge-red">'+(s.permission_name||'')+'</span></td><td>'+(s.state_desc||'')+'</td><td>'+(s.schema_name||'dbo')+'</td><td style="font-family:var(--mono);font-size:11px">'+escHtml(s.object_name||'')+'</td><td><span class="badge badge-gray">'+(s.object_type||s.grantee_type||'')+'</span></td></tr>';}).join('')||'<tr><td colspan="6"><div class="empty">No sensitive SP grants</div></td></tr>';
    toast('Security snapshot loaded');
  } catch(e) { toast('Security load failed: '+e.message,'error'); }
}

async function secDisableLogin(login) { toast('Disabling...','info'); var r=await secApi('POST',API+'/api/security/disable-login',{login_name:login}); if(r.success){toast('Done: '+r.message,'success');loadSecurity();}else{toast('Failed: '+r.error,'error');} }
async function secKillSession(spid) { toast('Killing session...','info'); var r=await secApi('POST',API+'/api/security/kill-session',{session_id:spid}); if(r.success){toast('Done: '+r.message,'success');loadSecurity();}else{toast('Failed: '+r.error,'error');} }
async function secRevokePerm(grantee,perm,obj) { toast('Revoking...','info'); var r=await secApi('POST',API+'/api/security/revoke-permission',{grantee:grantee,permission:perm,object:obj}); if(r.success){toast('Done: '+r.message,'success');loadSecurity();}else{toast('Failed: '+r.error,'error');} }

function filterTable(tbodyId,val) { var tbody=document.getElementById(tbodyId); if(!tbody)return; var v=(val||'').toLowerCase(); tbody.querySelectorAll('tr').forEach(function(row){row.style.display=!v||row.textContent.toLowerCase().includes(v)?'':'none';}); }
function filterFailedLogins() { filterTable('sec-failed-tbody',(document.getElementById('sec-failed-filter')||{}).value||''); }
function filterThreats() { var f=(document.getElementById('sec-threat-filter')||{}).value||'',tbody=document.getElementById('sec-threat-tbody'); if(!tbody)return; tbody.querySelectorAll('tr').forEach(function(r){var sev=(r.querySelector('.badge')||{}).textContent||'';r.style.display=!f||sev===f?'':'none';}); }
function filterCompliance() { var f=(document.getElementById('sec-compliance-filter')||{}).value||'',tbody=document.getElementById('sec-compliance-tbody'); if(!tbody)return; tbody.querySelectorAll('tr').forEach(function(r){var badges=r.querySelectorAll('.badge'),sev=(badges[1]||{}).textContent||'';r.style.display=!f||sev===f?'':'none';}); }
function filterTimelineSeverity() { var f=(document.getElementById('sec-timeline-severity')||{}).value||'',tbody=document.getElementById('sec-timeline-tbody'); if(!tbody)return; tbody.querySelectorAll('tr').forEach(function(r){var badges=r.querySelectorAll('.badge'),sev=(badges[1]||{}).textContent||'';r.style.display=!f||sev===f?'':'none';}); }
function exportSecurity() { if(!_secData){toast('No data to export','error');return;} var blob=new Blob([JSON.stringify(_secData,null,2)],{type:'application/json'}); var a=document.createElement('a'); a.href=URL.createObjectURL(blob); a.download='security-snapshot-'+new Date().toISOString().slice(0,19).replace(/:/g,'-')+'.json'; a.click(); }
"""

new_func_lines = new_func.split('\n')
new_all = lines[:async_start] + new_func_lines + lines[capacity_comment:]
with open(r'D:\try\حم\dba-agent\dashboard\index.html', 'w', encoding='utf-8') as f:
    f.write('\n'.join(new_all))

print('Done. Old lines:', len(lines), 'New lines:', len(new_all))