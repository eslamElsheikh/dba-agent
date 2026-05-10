import sys
sys.stdout.reconfigure(encoding='utf-8')

with open('dashboard/index.html', 'r', encoding='utf-8') as f:
    content = f.read()

last_script = content.rfind('</script>')
print('Last </script> at:', last_script)

js_functions = r"""
var _CURRENT_ENV = '';
var _ORIGINAL_SWITCHTAB = switchTab;
switchTab = function(name, btn) {
  _ORIGINAL_SWITCHTAB(name, btn);
  if (name === 'dbconfig') { loadDbList(); }
};

// ═══════════════════════════════════════════════════════════════════
// DATABASE MANAGER
// ═══════════════════════════════════════════════════════════════════

async function loadDbList() {
  var container = document.getElementById('db-list-container');
  if (!container) return;
  container.innerHTML = '<div class="empty" style="padding:20px">Loading...</div>';

  try {
    var r = await fetch(API + '/api/databases', {headers: _adminHeaders()});
    var d = await r.json();
    _CURRENT_ENV = d.current_env || '';

    // Update stats bar
    var countEl = document.getElementById('db-count');
    var activeNameEl = document.getElementById('db-active-name');
    var activeEnvEl = document.getElementById('db-active-env');
    if (countEl) countEl.textContent = d.databases ? d.databases.length : 0;
    if (activeNameEl) activeNameEl.textContent = (d.current_name || d.current || '-').replace('🗄️ ', '');
    if (activeEnvEl) activeEnvEl.textContent = _CURRENT_ENV;

    if (!d.databases || d.databases.length === 0) {
      container.innerHTML = '<div class="empty">No databases configured. Click "+ Add" to add one.</div>';
      return;
    }

    var html = '<table style="width:100%;border-collapse:collapse;font-size:13px">' +
      '<thead><tr style="border-bottom:2px solid var(--border2)">' +
      '<th style="text-align:left;padding:8px 10px;color:var(--text3);font-size:11px">DATABASE</th>' +
      '<th style="text-align:left;padding:8px 10px;color:var(--text3);font-size:11px">HOST</th>' +
      '<th style="text-align:left;padding:8px 10px;color:var(--text3);font-size:11px">ENV</th>' +
      '<th style="text-align:center;padding:8px 10px;color:var(--text3);font-size:11px">ACTIONS</th>' +
      '</tr></thead><tbody>';
    d.databases.forEach(function(db) {
      var isActive = db.environment === _CURRENT_ENV;
      html += '<tr style="border-bottom:1px solid var(--border2);background:' + (isActive ? 'rgba(0,200,100,0.05)' : 'transparent') + '">' +
        '<td style="padding:8px 10px;font-weight:500">' +
          (isActive ? '<span style="color:var(--green);margin-right:6px">&#9679;</span>' : '<span style="color:var(--border2);margin-right:6px">&#9675;</span>') +
          db.name.replace('🗄️ ', '') + '</td>' +
        '<td style="padding:8px 10px;color:var(--text2);font-family:var(--mono);font-size:12px">' + (db.host || '-') + '</td>' +
        '<td style="padding:8px 10px;font-family:var(--mono);font-size:12px;color:var(--cyan)">' + db.environment + '</td>' +
        '<td style="padding:8px 10px;text-align:center;white-space:nowrap">' +
          (isActive ? '<span class="btn btn-sm" style="background:rgba(0,200,100,0.15);color:var(--green);cursor:default">&#10003; Active</span>' :
            '<button class="btn btn-sm btn-amber" onclick="switchToDb(\'' + db.environment + '\')" style="margin:2px">Switch</button>') +
          '<button class="btn btn-sm btn-blue" onclick="editDbConfig(\'' + db.environment + '\')" style="margin:2px">Edit</button>' +
          (!isActive ? '<button class="btn btn-sm btn-red" onclick="deleteDbConfig(\'' + db.environment + '\')" style="margin:2px">Delete</button>' : '') +
        '</td>' +
      '</tr>';
    });
    html += '</tbody></table>';
    container.innerHTML = html;
  } catch (e) {
    container.innerHTML = '<div class="empty" style="color:var(--red)">Error loading: ' + e.message + '</div>';
  }
}

function showAddDbModal() {
  var modal = document.getElementById('add-db-modal');
  if (!modal) { alert('Modal not found'); return; }
  modal.style.display = 'flex';
  var fields = ['add-db-env','add-db-host','add-db-port','add-db-name','add-db-user','add-db-pass','add-db-driver'];
  fields.forEach(function(id) {
    var el = document.getElementById(id);
    if (el) el.value = id === 'add-db-port' ? '1433' : id === 'add-db-driver' ? 'ODBC Driver 17 for SQL Server' : '';
  });
  var msg = document.getElementById('add-db-msg');
  if (msg) { msg.textContent = ''; msg.style.color = ''; }
}

async function editDbConfig(env) {
  // Scroll to edit panel
  var panel = document.getElementById('edit-db-panel');
  if (panel) panel.scrollIntoView({behavior: 'smooth', block: 'start'});

  document.getElementById('edit-panel-title').textContent = '⚙ Edit: ' + env;
  document.getElementById('edit-panel-env').textContent = env;
  document.getElementById('cfg-ctype').value = 'sqlserver';
  document.getElementById('cfg-host').value = '';
  document.getElementById('cfg-port').value = '1433';
  document.getElementById('cfg-db').value = '';
  document.getElementById('cfg-user').value = '';
  document.getElementById('cfg-pass').value = '';
  document.getElementById('cfg-driver').value = 'ODBC Driver 17 for SQL Server';
  document.getElementById('cfg-reason').value = '';
  document.getElementById('cfg-msg').textContent = '';
  document.getElementById('cfg-meta').textContent = '';

  var deleteBtn = document.getElementById('delete-db-btn');
  deleteBtn.style.display = env !== _CURRENT_ENV ? 'inline-block' : 'none';

  _cfgActiveEnv = env;
  _cfgActiveIsNew = false;

  try {
    var r = await fetch(API + '/api/settings/db?environment=' + encodeURIComponent(env), {headers: _adminHeaders()});
    var d = await r.json();
    if (!d.success || !d.data) {
      _setCfgMsg(d.error || 'Config not found for ' + env);
      return;
    }
    var c = d.data;
    document.getElementById('cfg-ctype').value = c.connection_type || 'sqlserver';
    document.getElementById('cfg-host').value = c.host || '';
    document.getElementById('cfg-port').value = c.port || 1433;
    document.getElementById('cfg-db').value = c.database_name || '';
    document.getElementById('cfg-user').value = c.username || '';
    document.getElementById('cfg-pass').value = '';
    document.getElementById('cfg-driver').value = c.driver || 'ODBC Driver 17 for SQL Server';
    document.getElementById('cfg-meta').textContent = 'v' + (c.version_no || '-') + ' | ' + (c.updated_by || '-') + ' | ' + (c.updated_at || '-').substring(0, 19);
    _setCfgMsg('Loaded: ' + (c.database_name || env), true);
  } catch (e) {
    _setCfgMsg('Error: ' + e.message);
  }
}

async function deleteDbConfig(env) {
  if (!confirm('⚠ Delete all configs for [' + env + ']?\n\nThis cannot be undone.')) return;
  try {
    var r = await fetch(API + '/api/settings/db/' + encodeURIComponent(env), {
      method: 'DELETE',
      headers: _adminHeaders()
    });
    var d = await r.json();
    if (d.success) {
      toast('✓ Deleted ' + env, 'success');
      loadDbList();
    } else {
      toast(d.error || 'Delete failed', 'error');
    }
  } catch (e) {
    toast('Error: ' + e.message, 'error');
  }
}

async function deleteCurrentDb() {
  if (!_cfgActiveEnv || _cfgActiveEnv === _CURRENT_ENV) {
    toast('Cannot delete active database', 'error');
    return;
  }
  await deleteDbConfig(_cfgActiveEnv);
}

async function switchToDb(env) {
  toast('Switching to ' + env + '...', 'info');
  try {
    var r = await fetch(API + '/api/switch-db', {
      method: 'POST',
      headers: {'Content-Type':'application/json', ..._adminHeaders()},
      body: JSON.stringify({env: env})
    });
    var d = await r.json();
    if (d.success) {
      toast('Switched to ' + (d.database || env), 'success');
      setTimeout(function() { location.reload(); }, 600);
    } else {
      toast(d.error || 'Switch failed', 'error');
    }
  } catch (e) {
    toast('Error: ' + e.message, 'error');
  }
}

async function testDbConfig() {
  var msg = document.getElementById('cfg-msg');
  msg.textContent = 'Testing connection...';
  msg.style.color = '';
  _setCfgMsg = function(t, ok) { msg.textContent = t; msg.style.color = ok ? 'var(--green)' : 'var(--red)'; };

  var payload = {
    environment: _cfgActiveEnv,
    connection_type: document.getElementById('cfg-ctype').value,
    host: document.getElementById('cfg-host').value,
    port: parseInt(document.getElementById('cfg-port').value) || 1433,
    database_name: document.getElementById('cfg-db').value,
    username: document.getElementById('cfg-user').value,
    password: document.getElementById('cfg-pass').value,
    driver: document.getElementById('cfg-driver').value,
    updated_by: 'admin',
    keep_existing_password: !document.getElementById('cfg-pass').value,
  };
  if (!payload.environment) { _setCfgMsg('Environment is required', false); return; }
  if (!payload.database_name) { _setCfgMsg('Database name is required', false); return; }

  try {
    var r = await fetch(API + '/api/settings/db/test', {
      method: 'POST',
      headers: {'Content-Type':'application/json', ..._adminHeaders()},
      body: JSON.stringify(payload)
    });
    var d = await r.json();
    if (d.success) {
      _setCfgMsg('✓ Connection OK: ' + (d.server_info ? d.server_info.database : 'OK'), true);
    } else {
      _setCfgMsg('✗ ' + (d.error || 'Connection failed'), false);
    }
  } catch (e) {
    _setCfgMsg('✗ ' + e.message, false);
  }
}

async function saveDbConfig() {
  var msg = document.getElementById('cfg-msg');
  msg.textContent = 'Saving...';
  msg.style.color = '';

  var payload = {
    environment: _cfgActiveEnv,
    connection_type: document.getElementById('cfg-ctype').value,
    host: document.getElementById('cfg-host').value,
    port: parseInt(document.getElementById('cfg-port').value) || 1433,
    database_name: document.getElementById('cfg-db').value,
    username: document.getElementById('cfg-user').value,
    password: document.getElementById('cfg-pass').value,
    driver: document.getElementById('cfg-driver').value,
    change_reason: document.getElementById('cfg-reason').value || 'UI update',
    updated_by: 'admin',
    keep_existing_password: !document.getElementById('cfg-pass').value,
  };
  if (!payload.environment) { msg.textContent = 'Environment is required'; msg.style.color='var(--red)'; return; }
  if (!payload.database_name) { msg.textContent = 'Database name is required'; msg.style.color='var(--red)'; return; }

  try {
    var r = await fetch(API + '/api/settings/db', {
      method: 'PUT',
      headers: {'Content-Type':'application/json', ..._adminHeaders()},
      body: JSON.stringify(payload)
    });
    var d = await r.json();
    if (d.success) {
      msg.textContent = '✓ Saved! v' + d.data.version_no;
      msg.style.color = 'var(--green)';
      loadDbList();
    } else {
      msg.textContent = d.error || 'Save failed';
      msg.style.color = 'var(--red)';
    }
  } catch (e) {
    msg.textContent = e.message;
    msg.style.color = 'var(--red)';
  }
}

async function testNewDbConfig() {
  var msg = document.getElementById('add-db-msg');
  msg.textContent = 'Testing...';
  msg.style.color = '';
  var payload = {
    environment: document.getElementById('add-db-env').value,
    connection_type: document.getElementById('add-db-ctype').value,
    host: document.getElementById('add-db-host').value,
    port: parseInt(document.getElementById('add-db-port').value) || 1433,
    database_name: document.getElementById('add-db-name').value,
    username: document.getElementById('add-db-user').value,
    password: document.getElementById('add-db-pass').value,
    driver: document.getElementById('add-db-driver').value,
    updated_by: 'admin',
    keep_existing_password: false,
  };
  if (!payload.environment) { msg.textContent = 'Environment key required'; msg.style.color='var(--red)'; return; }
  if (!payload.database_name) { msg.textContent = 'Database name required'; msg.style.color='var(--red)'; return; }
  try {
    var r = await fetch(API + '/api/settings/db/test', {
      method: 'POST',
      headers: {'Content-Type':'application/json', ..._adminHeaders()},
      body: JSON.stringify(payload)
    });
    var d = await r.json();
    if (d.success) {
      msg.textContent = '✓ Connection OK: ' + (d.server_info ? d.server_info.database : 'OK');
      msg.style.color = 'var(--green)';
    } else {
      msg.textContent = '✗ ' + d.error;
      msg.style.color = 'var(--red)';
    }
  } catch (e) {
    msg.textContent = '✗ ' + e.message;
    msg.style.color = 'var(--red)';
  }
}

async function saveNewDbConfig() {
  var msg = document.getElementById('add-db-msg');
  msg.textContent = 'Saving...';
  msg.style.color = '';
  var payload = {
    environment: document.getElementById('add-db-env').value,
    connection_type: document.getElementById('add-db-ctype').value,
    host: document.getElementById('add-db-host').value,
    port: parseInt(document.getElementById('add-db-port').value) || 1433,
    database_name: document.getElementById('add-db-name').value,
    username: document.getElementById('add-db-user').value,
    password: document.getElementById('add-db-pass').value,
    driver: document.getElementById('add-db-driver').value,
    updated_by: 'admin',
    keep_existing_password: !document.getElementById('add-db-pass').value,
  };
  if (!payload.environment) { msg.textContent = 'Environment key required'; msg.style.color='var(--red)'; return; }
  if (!payload.database_name) { msg.textContent = 'Database name required'; msg.style.color='var(--red)'; return; }
  try {
    var r = await fetch(API + '/api/settings/db', {
      method: 'PUT',
      headers: {'Content-Type':'application/json', ..._adminHeaders()},
      body: JSON.stringify(payload)
    });
    var d = await r.json();
    if (d.success) {
      toast('Saved: ' + payload.environment, 'success');
      document.getElementById('add-db-modal').style.display = 'none';
      loadDbList();
      editDbConfig(payload.environment);
    } else {
      msg.textContent = d.error || 'Save failed';
      msg.style.color = 'var(--red)';
    }
  } catch (e) {
    msg.textContent = e.message;
    msg.style.color = 'var(--red)';
  }
}

var _cfgActiveEnv = 'db1';
var _cfgActiveIsNew = false;
var _setCfgMsg = function(t, ok) {
  var msg = document.getElementById('cfg-msg');
  if (msg) { msg.textContent = t; msg.style.color = ok ? 'var(--green)' : 'var(--red)'; }
};
"""

new_content = content[:last_script] + '\n' + js_functions + '\n' + content[last_script:]

with open('dashboard/index.html', 'w', encoding='utf-8') as f:
    f.write(new_content)

print('Done! New functions applied.')
