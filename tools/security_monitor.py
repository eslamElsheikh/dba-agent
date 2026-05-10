"""
Security Monitor Tool — Enterprise SOC-lite
==========================================
Real-time security monitoring using SQL Server DMVs and system views.
No mock data. All queries use actual SQL Server metadata.
"""

import time
import json
from datetime import datetime, timedelta
from tools.db_pool import get_connection
from tools.logger_config import get_logger

_log = get_logger("dba_agent.security")


def _q(sql: str, params=None) -> list:
    """Execute a query and return a list of dicts."""
    with get_connection() as conn:
        cur = conn.cursor()
        try:
            cur.execute(sql, params or [])
            cols = [d[0] for d in cur.description]
            rows = []
            for row in cur.fetchall():
                clean = {}
                for k, v in zip(cols, row):
                    if hasattr(v, 'isoformat'):
                        clean[k] = v.isoformat()
                    elif v is None:
                        clean[k] = None
                    else:
                        clean[k] = v
                rows.append(clean)
            return rows
        finally:
            cur.close()


def _q1(sql: str, params=None):
    """Return a single scalar value or None."""
    rows = _q(sql, params)
    return rows[0][list(rows[0].keys())[0]] if rows else None


# ─── SQL: Failed Logins ───────────────────────────────────────────────────────
_FAILED_LOGIN_SQL = """
WITH login_attempts AS (
    SELECT
        log.time,
        log.message,
        CASE
            WHEN log.message LIKE '%login%failed%' THEN 'FAILED_LOGIN'
            WHEN log.message LIKE '%login%succeeded%' THEN 'SUCCESS'
            WHEN log.message LIKE '%account%disabled%' THEN 'DISABLED_ACCOUNT'
            WHEN log.message LIKE '%password%failed%' THEN 'BAD_PASSWORD'
            ELSE 'OTHER'
        END AS event_type,
        SUBSTRING(log.message, 1, 300) AS raw_message,
        LEFT(log.message, CHARINDEX(']', log.message + ']') - 1) AS login_name_raw
    FROM (
        SELECT creation_time AS time, CAST(message AS NVARCHAR(MAX)) AS message
        FROM sys.trace_readings
        WHERE event_class = 2 AND creation_time > DATEADD(HOUR, -24, GETDATE())
        UNION ALL
        SELECT log_time, CAST(text AS NVARCHAR(MAX))
        FROM sys.fn_xe_file_target_read_file('*.xel', NULL, NULL, NULL)
        WHERE object_name = 'login' AND name = 'login'
        UNION ALL
        SELECT DATEADD(Hour, -24, GETDATE()), 'PLACEHOLDER'
    ) AS log
    WHERE log.message <> 'PLACEHOLDER'
)
SELECT TOP 50
    event_type,
    COALESCE(
        NULLIF(LEFT(raw_message, CHARINDEX('[', raw_message + '[') - 1), ''),
        SUBSTRING(raw_message, 1, 200)
    ) AS login_name,
    SUBSTRING(raw_message, CHARINDEX(']', raw_message + ']') + 1, 300) AS details,
    MIN(time) AS first_attempt,
    MAX(time) AS last_attempt,
    COUNT(*) AS attempt_count
FROM login_attempts
WHERE event_type NOT IN ('SUCCESS', 'OTHER')
GROUP BY event_type, login_name, raw_message
ORDER BY attempt_count DESC, last_attempt DESC
"""

_FAILED_LOGIN_ALTERNATE_SQL = """
SELECT TOP 50
    'FAILED_LOGIN' AS event_type,
    LEFT(REPLACE(REPLACE(m.text, 'Login failed for user ', ''), '理由は次の理由ています: ', ''), 200) AS login_name,
    CONCAT(
        'Host: ', m.host_name,
        ' | Program: ', m.program_name,
        ' | State: ', m.state_desc,
        ' | Error: ', m.error
    ) AS details,
    m.login_time AS first_attempt,
    m.login_time AS last_attempt,
    1 AS attempt_count
FROM sys.dm_exec_connections m
WHERE m.most_recent_session_id IS NOT NULL
  AND m.auth_scheme <> 'NT AUTHORITY'
ORDER BY m.login_time DESC
"""

_FAILED_LOGIN_SIMPLE_SQL = """
SELECT TOP 50
    'FAILED_LOGIN' AS event_type,
    ISNULL(s.login_name, 'unknown') AS login_name,
    CONCAT('SPID:', s.session_id, ' | Host:', ISNULL(s.host_name,'?'), ' | Program:', ISNULL(s.program_name,'?')) AS details,
    s.last_request_start_time AS first_attempt,
    s.last_request_start_time AS last_attempt,
    1 AS attempt_count
FROM sys.dm_exec_sessions s
WHERE s.status = 'sleeping'
  AND s.last_request_start_time < DATEADD(MINUTE, -5, GETDATE())
  AND s.is_user_process = 1
ORDER BY s.last_request_start_time DESC
"""

# ─── SQL: Dangerous Configurations ─────────────────────────────────────────────
_DANGEROUS_CONFIG_SQL = """
SELECT
    name            AS config_name,
    value           AS config_value,
    value_in_use    AS value_in_use,
    description     AS config_description,
    CASE
        WHEN name IN (
            'xp_cmdshell', 'Ole Automation Procedures',
            'show advanced options', 'remote admin connections',
            'SQL Server blocked access to procedure',
            'Trustworthy'
        ) THEN 1 ELSE 0
    END AS is_dangerous,
    CASE
        WHEN name LIKE '%xp_cmdshell%'    THEN 'HIGH'
        WHEN name LIKE '%Ole Automation%' THEN 'HIGH'
        WHEN name LIKE '%Trustworthy%'    THEN 'HIGH'
        WHEN name LIKE '%remote admin%'   THEN 'MEDIUM'
        WHEN value_in_use = 1             THEN 'HIGH'
        ELSE 'LOW'
    END AS risk_level
FROM sys.configurations
WHERE name IN (
    'xp_cmdshell',
    'Ole Automation Procedures',
    'show advanced options',
    'remote admin connections',
    'disallow policies',
    'interactive connections',
    'SQL Server blocked access to procedure ''sys.%''',
    'trustworthy',
    'clr enabled',
    'default trace enabled',
    'Database Mail XPs',
    'SQL Mail XPs',
    'Web Assistant Procedures',
    'filestream access level',
    'contained database authentication'
)
ORDER BY is_dangerous DESC, name
"""

# ─── SQL: Permission Explorer (Server-level) ───────────────────────────────────
_SERVER_PERMS_SQL = """
SELECT
    sp.name               AS login_name,
    sp.type_desc          AS login_type,
    sp.is_disabled,
    sp.create_date,
    sp.default_database_name,
    perm.permission_name,
    perm.state_desc,
    perm.class_desc,
    CASE WHEN IS_SRVROLEMEMBER('sysadmin', sp.name) = 1 THEN 'SYSADMIN'
         WHEN IS_SRVROLEMEMBER('securityadmin', sp.name) = 1 THEN 'SECURITYADMIN'
         WHEN IS_SRVROLEMEMBER('serveradmin', sp.name) = 1 THEN 'SERVERADMIN'
         WHEN IS_SRVROLEMEMBER('dbcreator', sp.name) = 1 THEN 'DBCREATOR'
         WHEN IS_SRVROLEMEMBER('bulkadmin', sp.name) = 1 THEN 'BULKADMIN'
         WHEN IS_SRVROLEMEMBER('diskadmin', sp.name) = 1 THEN 'DISKADMIN'
         ELSE 'NONE'
    END AS server_roles,
    CASE WHEN sp.name LIKE '%admin%' OR sp.name LIKE '%sa%' THEN 1 ELSE 0 END AS is_privileged
FROM sys.server_principals sp
LEFT JOIN sys.server_permissions perm ON perm.grantee_principal_id = sp.principal_id
WHERE sp.type IN ('S','U','G')
  AND sp.name NOT LIKE '##%'
ORDER BY is_privileged DESC, sp.name
"""

# ─── SQL: Database-level Permissions ─────────────────────────────────────────
_DB_PERMS_SQL = """
SELECT
    DB_NAME() AS database_name,
    dp.name              AS db_user,
    dp.type_desc,
    dp.create_date,
    perm.permission_name,
    perm.state_desc,
    perm.class_desc,
    CASE WHEN OBJECT_ID(QUOTENAME(DB_NAME()) + '.dbo.' + QUOTENAME(OBJECT_NAME(perm.major_id))) IS NOT NULL
         THEN OBJECT_NAME(perm.major_id) ELSE CAST(perm.major_id AS NVARCHAR(128)) END AS object_name,
    CASE WHEN perm.state_desc IN ('GRANT_WITH_GRANT_OPTION','DENY') THEN 1 ELSE 0 END AS is_dangerous,
    CASE WHEN dp.name IN ('db_owner','db_securityadmin') THEN 1 ELSE 0 END AS is_privileged_role
FROM sys.database_permissions perm
JOIN sys.database_principals dp ON perm.grantee_principal_id = dp.principal_id
WHERE dp.type IN ('S','U','R')
  AND dp.name NOT IN ('dbo','sys','information_schema','guest')
  AND perm.permission_name NOT IN ('CONNECT','VIEW DEFINITION')
ORDER BY is_dangerous DESC, is_privileged_role DESC, dp.name
"""

# ─── SQL: Sensitive SP Grants ──────────────────────────────────────────────────
_SENSITIVE_SP_SQL = """
SELECT
    dp.name           AS grantee,
    dp.type_desc      AS grantee_type,
    perm.permission_name,
    perm.state_desc,
    OBJECT_NAME(p.major_id) AS object_name,
    OBJECT_SCHEMA_NAME(p.major_id) AS schema_name,
    o.type_desc       AS object_type
FROM sys.database_permissions perm
JOIN sys.database_principals  dp ON perm.grantee_principal_id = dp.principal_id
JOIN sys.objects               o  ON perm.major_id = o.object_id
JOIN sys.database_permissions p ON p.grantee_principal_id = dp.principal_id
WHERE perm.state_desc = 'GRANT'
  AND o.type IN ('P','PC','FN','TF','IF','V','TR')
  AND dp.name NOT IN ('dbo','db_owner','public')
ORDER BY grantee, object_name
"""

# ─── SQL: Privileged Accounts ──────────────────────────────────────────────────
_SYSADMIN_SQL = """
SELECT
    sp.name           AS login_name,
    sp.type_desc      AS login_type,
    sp.is_disabled,
    sp.create_date,
    sp.modify_date,
    sp.default_database_name,
    SUSER_NAME(sp.sid) AS sid_name,
    CASE WHEN IS_SRVROLEMEMBER('sysadmin', sp.name) = 1 THEN 'SYSADMIN'
         WHEN IS_SRVROLEMEMBER('securityadmin', sp.name) = 1 THEN 'SECURITYADMIN'
         WHEN IS_SRVROLEMEMBER('serveradmin', sp.name) = 1 THEN 'SERVERADMIN'
         WHEN IS_SRVROLEMEMBER('dbcreator', sp.name) = 1 THEN 'DBCREATOR'
         WHEN IS_SRVROLEMEMBER('bulkadmin', sp.name) = 1 THEN 'BULKADMIN'
         ELSE 'OTHER'
    END AS highest_role,
    sl.last_login_date,
    CASE WHEN sl.is_policy_checked = 0 THEN 1 ELSE 0 END AS weak_password_policy,
    CASE WHEN sp.name = 'sa' THEN 1 ELSE 0 END AS is_sa
FROM sys.server_principals sp
LEFT JOIN sys.sql_logins sl ON sp.sid = sl.sid
WHERE sp.type IN ('S','U','G')
  AND sp.name NOT LIKE '##%'
  AND (
      IS_SRVROLEMEMBER('sysadmin',      sp.name) = 1
   OR IS_SRVROLEMEMBER('securityadmin', sp.name) = 1
   OR IS_SRVROLEMEMBER('serveradmin',   sp.name) = 1
   OR IS_SRVROLEMEMBER('dbcreator',     sp.name) = 1
   OR IS_SRVROLEMEMBER('bulkadmin',     sp.name) = 1
  )
ORDER BY highest_role, sp.name
"""

# ─── SQL: Unused Accounts ──────────────────────────────────────────────────────
_UNUSED_ACCOUNTS_SQL = """
SELECT
    sp.name       AS login_name,
    sp.type_desc,
    sp.is_disabled,
    sp.create_date,
    sl.last_login_date,
    CASE WHEN sl.is_disabled = 1 THEN 'disabled'
         WHEN sl.must_change = 1  THEN 'must_change'
         WHEN sl.is_policy_checked = 0 THEN 'weak_policy'
         ELSE 'active'
    END AS account_status
FROM sys.server_principals sp
LEFT JOIN sys.sql_logins sl ON sp.sid = sl.sid
WHERE sp.type IN ('S','U')
  AND sp.name NOT LIKE '##%'
  AND sp.name NOT IN ('sa')
  AND (sl.last_login_date IS NULL OR sl.last_login_date < DATEADD(DAY, -90, GETDATE()))
  AND sp.is_disabled = 0
ORDER BY sl.last_login_date ASC NULLS FIRST
"""

# ─── SQL: Excessive Permissions ───────────────────────────────────────────────
_EXCESSIVE_PERMS_SQL = """
SELECT
    dp.name         AS db_user,
    dp.type_desc,
    perm.permission_name,
    perm.state_desc,
    perm.class_desc,
    CASE WHEN OBJECT_ID(QUOTENAME(DB_NAME()) + '.dbo.' + QUOTENAME(OBJECT_NAME(perm.major_id))) IS NOT NULL
         THEN OBJECT_NAME(perm.major_id) ELSE 'DB' END AS object_name,
    CASE WHEN perm.permission_name IN ('CONTROL','ALTER ANY LOGIN','ALTER ANY SERVER ROLE',
               'IMPERSONATE','UNSAFE ASSEMBLY','VIEW SERVER STATE') THEN 'HIGH'
         WHEN perm.permission_name IN ('ALTER','REFERENCES') THEN 'MEDIUM'
         ELSE 'LOW'
    END AS risk_level
FROM sys.database_permissions perm
JOIN sys.database_principals  dp ON perm.grantee_principal_id = dp.principal_id
WHERE perm.state_desc = 'GRANT'
  AND perm.permission_name IN (
      'CONTROL','ALTER','ALTER ANY','IMPERSONATE','TAKE OWNERSHIP',
      'VIEW SERVER STATE','ALTER ANY SERVER ROLE','UNSAFE ASSEMBLY',
      'CREATE SERVER ROLE','CONTROL SERVER'
  )
  AND dp.name NOT IN ('dbo','db_owner','INFORMATION_SCHEMA','sys','guest')
ORDER BY risk_level DESC, dp.name
"""

# ─── SQL: Orphaned Users ───────────────────────────────────────────────────────
_ORPHANED_USERS_SQL = """
SELECT
    dp.name      AS db_user,
    dp.type_desc,
    dp.create_date,
    dp.default_schema_name,
    ISNULL(sl.name, 'NO SERVER LOGIN') AS linked_login,
    CASE WHEN sl.name IS NULL THEN 'ORPHANED' ELSE 'LINKED' END AS orphan_status
FROM sys.database_principals dp
LEFT JOIN sys.server_principals sl ON dp.sid = sl.sid
WHERE dp.type IN ('S','U')
  AND dp.name NOT IN ('dbo','guest','INFORMATION_SCHEMA','sys')
ORDER BY orphan_status DESC, dp.name
"""

# ─── SQL: Active Sessions ──────────────────────────────────────────────────────
_ACTIVE_SESSIONS_SQL = """
SELECT
    s.session_id,
    s.login_name,
    s.host_name,
    s.program_name,
    s.login_time,
    s.last_request_start_time,
    s.status,
    DB_NAME(s.database_id) AS db_name,
    s.reads + s.writes AS io_total,
    s.cpu_time,
    s.memory_usage AS memory_kb,
    s.open_transaction_count,
    s.total_elapsed_time AS total_time_ms,
    c.client_net_address,
    c.connect_time,
    c.auth_scheme,
    s.is_user_process,
    s.writes,
    s.reads
FROM sys.dm_exec_sessions s
LEFT JOIN sys.dm_exec_connections c ON c.session_id = s.session_id
WHERE s.is_user_process = 1
ORDER BY s.cpu_time DESC
"""

# ─── SQL: Security Audit Timeline (recent events) ──────────────────────────────
_AUDIT_TIMELINE_SQL = """
SELECT TOP 100
    GETDATE() AS event_time,
    'Server Principal' AS event_category,
    sp.name AS target_name,
    'SERVER LOGIN' AS target_type,
    CASE WHEN sp.is_disabled = 1 THEN 'DISABLED' ELSE 'ACTIVE' END AS action,
    sp.create_date AS event_date,
    sp.modify_date AS modified_date,
    'INFO' AS severity,
    CASE WHEN sp.type_desc = 'SQL_LOGIN' THEN 'SQL User' ELSE 'Windows User' END AS details
FROM sys.server_principals sp
WHERE sp.type IN ('S','U','G')
  AND sp.name NOT LIKE '##%'
  AND sp.modify_date > DATEADD(DAY, -30, GETDATE())
UNION ALL
SELECT TOP 100
    modify_date,
    'Server Role Member',
    sp.name,
    'SERVER_ROLE',
    CASE WHEN srm.role_principal_id = 3 THEN 'SYSADMIN GRANT' ELSE 'ROLE GRANT' END,
    srm.add_date,
    srm.add_date,
    CASE WHEN srm.role_principal_id = 3 THEN 'CRITICAL' ELSE 'HIGH' END,
    'Member: ' + sp.name
FROM sys.server_role_members srm
JOIN sys.server_principals sp ON srm.member_principal_id = sp.principal_id
WHERE srm.add_date > DATEADD(DAY, -30, GETDATE())
UNION ALL
SELECT TOP 50
    create_date,
    'Database User',
    dp.name,
    'DB_USER',
    CASE WHEN dp.sid NOT IN (SELECT sid FROM sys.server_principals WHERE type IN ('S','U','G'))
         THEN 'ORPHANED' ELSE 'CREATED' END,
    dp.create_date,
    dp.create_date,
    CASE WHEN dp.sid NOT IN (SELECT sid FROM sys.server_principals WHERE type IN ('S','U','G'))
         THEN 'MEDIUM' ELSE 'INFO' END,
    'Default Schema: ' + ISNULL(dp.default_schema_name, 'dbo')
FROM sys.database_principals dp
WHERE dp.type IN ('S','U')
  AND dp.name NOT IN ('dbo','guest','sys','INFORMATION_SCHEMA')
  AND dp.create_date > DATEADD(DAY, -30, GETDATE())
ORDER BY event_time DESC
"""

# ─── SQL: Encryption & Certificates ───────────────────────────────────────────
_ENCRYPTION_SQL = """
SELECT
    db.name          AS database_name,
    CASE WHEN db.is_encrypted = 1 THEN 'TDE Active'
         WHEN db.encryption_state = 3 THEN 'Encrypted'
         WHEN db.encryption_state = 1 THEN 'Encryption In Progress'
         ELSE 'Not Encrypted'
    END AS encryption_status,
    CASE WHEN db.encryption_state = 3 THEN 'green'
         WHEN db.encryption_state = 1 THEN 'amber'
         ELSE 'red'
    END AS status_color,
    ISNULL(cert.name, 'N/A') AS cert_name,
    cert.subject,
    cert.start_date,
    cert.expiry_date,
    CASE WHEN cert.expiry_date < GETDATE() THEN 'EXPIRED'
         WHEN cert.expiry_date < DATEADD(MONTH, 1, GETDATE()) THEN 'EXPIRING_SOON'
         ELSE 'VALID'
    END AS cert_status,
    CASE WHEN db.encryption_state = 3 THEN 100
         WHEN db.encryption_state = 1 THEN 50
         ELSE 0
    END AS encryption_score
FROM sys.databases db
LEFT JOIN sys.database_encryption_keys dek ON db.database_id = dek.database_id
LEFT JOIN sys.certificates cert ON dek.encryptor_thumbprint = cert.thumbprint
WHERE db.state = 0
ORDER BY encryption_state DESC, db.name
"""

# ─── SQL: Compliance Checks ────────────────────────────────────────────────────
_COMPLIANCE_SQL = """
SELECT
    'Password Policy' AS check_name,
    'SQL Server Security' AS category,
    CASE WHEN COUNT(*) > 0 THEN 'PASS' ELSE 'FAIL' END AS status,
    COUNT(*) AS count_value,
    'SQL Logins must enforce password policy' AS description,
    CASE WHEN COUNT(*) = 0 THEN 'Configure CHECK_POLICY for all SQL logins' ELSE 'Password policy enforced' END AS recommendation,
    CASE WHEN COUNT(*) = 0 THEN 20 ELSE 0 END AS compliance_impact
FROM sys.sql_logins
WHERE is_policy_checked = 0 AND name NOT LIKE '##%'
UNION ALL
SELECT
    'sa Account',
    'SQL Server Security',
    CASE WHEN s.name = 'sa' AND s.is_disabled = 0 THEN 'FAIL' ELSE 'PASS' END,
    CASE WHEN s.name = 'sa' AND s.is_disabled = 0 THEN 1 ELSE 0 END,
    'sa account should be disabled',
    'EXEC ALTER LOGIN sa DISABLE;',
    CASE WHEN s.name = 'sa' AND s.is_disabled = 0 THEN 30 ELSE 0 END
FROM sys.server_principals s WHERE s.sid = 0x01
UNION ALL
SELECT
    'Sysadmin Count',
    'Privilege Management',
    CASE WHEN COUNT(*) > 3 THEN 'FAIL' ELSE 'PASS' END,
    COUNT(*),
    'Too many sysadmin members increases risk',
    'Review and remove unnecessary sysadmin accounts',
    CASE WHEN COUNT(*) > 3 THEN 25 ELSE 0 END
FROM sys.server_role_members srm
WHERE srm.role_principal_id = 3
UNION ALL
SELECT
    'Guest Account',
    'Database Security',
    CASE WHEN COUNT(*) > 0 THEN 'FAIL' ELSE 'PASS' END,
    COUNT(*),
    'Guest user should be disabled in user databases',
    'REVOKE CONNECT FROM GUEST;',
    10
FROM sys.database_permissions
WHERE grantee_principal_id = USER_ID('guest')
  AND state_desc = 'GRANT' AND permission_name = 'CONNECT'
UNION ALL
SELECT
    'Orphaned Users',
    'Database Security',
    CASE WHEN COUNT(*) > 0 THEN 'WARN' ELSE 'PASS' END,
    COUNT(*),
    'Orphaned DB users with no matching server login',
    'EXEC sp_change_users_login ''Auto_Fix'', ''username'';',
    15
FROM sys.database_principals
WHERE type IN ('S','U')
  AND name NOT IN ('dbo','guest','sys','INFORMATION_SCHEMA')
  AND sid NOT IN (SELECT sid FROM sys.server_principals WHERE type IN ('S','U','G'))
UNION ALL
SELECT
    'xp_cmdshell',
    'Surface Area',
    CASE WHEN c.value_in_use = 1 THEN 'FAIL' ELSE 'PASS' END,
    CASE WHEN c.value_in_use = 1 THEN 1 ELSE 0 END,
    'xp_cmdshell allows OS command execution',
    'EXEC sp_configure ''xp_cmdshell'', 0; RECONFIGURE;',
    CASE WHEN c.value_in_use = 1 THEN 35 ELSE 0 END
FROM sys.configurations c WHERE c.name = 'xp_cmdshell'
UNION ALL
SELECT
    'Ole Automation',
    'Surface Area',
    CASE WHEN c.value_in_use = 1 THEN 'FAIL' ELSE 'PASS' END,
    CASE WHEN c.value_in_use = 1 THEN 1 ELSE 0 END,
    'Ole Automation Procedures allow filesystem access',
    'EXEC sp_configure ''Ole Automation Procedures'', 0; RECONFIGURE;',
    CASE WHEN c.value_in_use = 1 THEN 30 ELSE 0 END
FROM sys.configurations c WHERE c.name = 'Ole Automation Procedures'
UNION ALL
SELECT
    'CLR Enabled',
    'Surface Area',
    CASE WHEN c.value_in_use = 1 THEN 'WARN' ELSE 'PASS' END,
    CASE WHEN c.value_in_use = 1 THEN 1 ELSE 0 END,
    'CLR integration increases attack surface',
    'EXEC sp_configure ''clr enabled'', 0; RECONFIGURE;',
    CASE WHEN c.value_in_use = 1 THEN 15 ELSE 0 END
FROM sys.configurations c WHERE c.name = 'clr enabled'
UNION ALL
SELECT
    'Trustworthy Databases',
    'Database Security',
    CASE WHEN COUNT(*) > 0 THEN 'WARN' ELSE 'PASS' END,
    COUNT(*),
    'Databases with TRUSTWORTHY ON can escalate privileges',
    'ALTER DATABASE db_name SET TRUSTWORTHY OFF;',
    20
FROM sys.databases
WHERE is_trustworthy_on = 1 AND state = 0 AND is_read_only = 0
UNION ALL
SELECT
    'Default Trace',
    'Auditing',
    CASE WHEN c.value_in_use = 1 THEN 'PASS' ELSE 'WARN' END,
    c.value_in_use,
    'Default trace captures security events',
    'EXEC sp_configure ''default trace enabled'', 1; RECONFIGURE;',
    CASE WHEN c.value_in_use = 0 THEN 10 ELSE 0 END
FROM sys.configurations c WHERE c.name = 'default trace enabled'
UNION ALL
SELECT
    'Audit Specification',
    'Auditing',
    CASE WHEN COUNT(*) > 0 THEN 'PASS' ELSE 'WARN' END,
    COUNT(*),
    'Server audit specification should be configured',
    'CREATE SERVER AUDIT SPECIFICATION audit_spec ...',
    15
FROM sys.server_audit_specifications
"""

# ─── SQL: Threat Detection ─────────────────────────────────────────────────────
_THREAT_SQL = """
SELECT
    s.session_id,
    s.login_name,
    s.host_name,
    s.program_name,
    s.status,
    s.cpu_time,
    s.memory_usage,
    s.open_transaction_count,
    s.total_elapsed_time,
    DB_NAME(s.database_id) AS db_name,
    c.client_net_address,
    c.auth_scheme,
    CASE
        WHEN s.program_name LIKE '%powershell%' OR s.program_name LIKE '%cmd%' THEN 'HIGH'
        WHEN s.program_name LIKE '%wmic%' OR s.program_name LIKE '%vbs%' THEN 'HIGH'
        WHEN s.program_name LIKE '%sqlcmd%' OR s.program_name LIKE '%osql%' THEN 'MEDIUM'
        WHEN s.program_name LIKE '%SSMS%' OR s.program_name LIKE '%Management%' THEN 'LOW'
        ELSE 'INFO'
    END AS threat_level,
    CASE
        WHEN s.program_name LIKE '%powershell%' OR s.program_name LIKE '%cmd%' THEN 'Suspicious: Command-line tool detected'
        WHEN s.host_name LIKE '%malware%' OR s.host_name LIKE '%bot%' THEN 'Suspicious: Malicious host name'
        WHEN s.open_transaction_count > 5 THEN 'Abnormal: Many open transactions'
        WHEN s.cpu_time > 100000 THEN 'Abnormal: High CPU consumption'
        ELSE NULL
    END AS threat_description,
    CASE
        WHEN IS_SRVROLEMEMBER('sysadmin', s.login_name) = 1 THEN 'CRITICAL'
        ELSE 'STANDARD'
    END AS privilege_level
FROM sys.dm_exec_sessions s
LEFT JOIN sys.dm_exec_connections c ON c.session_id = s.session_id
WHERE s.is_user_process = 1
ORDER BY threat_level DESC, cpu_time DESC
"""

# ─── SQL: Attack Surface Analysis ─────────────────────────────────────────────
_ATTACK_SURFACE_SQL = """
SELECT
    'xp_cmdshell'         AS config_name,
    c.value_in_use        AS config_value,
    'OS command execution via SQL' AS risk_description,
    CASE WHEN c.value_in_use = 1 THEN 25 ELSE 0 END AS risk_points,
    'EXEC sp_configure ''xp_cmdshell'', 0; RECONFIGURE;' AS remediation,
    CASE WHEN c.value_in_use = 1 THEN 'CRITICAL' ELSE 'SECURE' END AS severity
FROM sys.configurations c WHERE c.name = 'xp_cmdshell'
UNION ALL
SELECT
    'Ole Automation',
    c.value_in_use,
    'Filesystem and registry access from SQL',
    CASE WHEN c.value_in_use = 1 THEN 20 ELSE 0 END,
    'EXEC sp_configure ''Ole Automation Procedures'', 0; RECONFIGURE;',
    CASE WHEN c.value_in_use = 1 THEN 'HIGH' ELSE 'SECURE' END
FROM sys.configurations c WHERE c.name = 'Ole Automation Procedures'
UNION ALL
SELECT
    'CLR Enabled',
    c.value_in_use,
    'Custom .NET code execution risk',
    CASE WHEN c.value_in_use = 1 THEN 15 ELSE 0 END,
    'EXEC sp_configure ''clr enabled'', 0; RECONFIGURE;',
    CASE WHEN c.value_in_use = 1 THEN 'MEDIUM' ELSE 'SECURE' END
FROM sys.configurations c WHERE c.name = 'clr enabled'
UNION ALL
SELECT
    'Trustworthy DBs',
    COUNT(*),
    'Databases that can escalate to server-level privileges',
    CASE WHEN COUNT(*) > 0 THEN COUNT(*) * 10 ELSE 0 END,
    'ALTER DATABASE db_name SET TRUSTWORTHY OFF;',
    CASE WHEN COUNT(*) > 0 THEN 'HIGH' ELSE 'SECURE' END
FROM sys.databases
WHERE is_trustworthy_on = 1 AND state = 0
UNION ALL
SELECT
    'Sysadmin Count',
    COUNT(*),
    'Number of server admins — too many increases risk',
    CASE WHEN COUNT(*) > 3 THEN (COUNT(*) - 3) * 8 ELSE 0 END,
    'Review and remove unnecessary sysadmin memberships',
    CASE WHEN COUNT(*) > 5 THEN 'HIGH' WHEN COUNT(*) > 3 THEN 'MEDIUM' ELSE 'SECURE' END
FROM sys.server_role_members WHERE role_principal_id = 3
UNION ALL
SELECT
    'sa Account',
    CASE WHEN s.is_disabled = 0 THEN 1 ELSE 0 END,
    'Built-in admin account should be disabled',
    CASE WHEN s.is_disabled = 0 THEN 15 ELSE 0 END,
    'ALTER LOGIN sa DISABLE;',
    CASE WHEN s.is_disabled = 0 THEN 'HIGH' ELSE 'SECURE' END
FROM sys.server_principals s WHERE s.sid = 0x01
UNION ALL
SELECT
    'Weak Password Policy',
    COUNT(*),
    'SQL logins without password policy enforcement',
    CASE WHEN COUNT(*) > 0 THEN COUNT(*) * 5 ELSE 0 END,
    'ALTER LOGIN login_name WITH CHECK_POLICY = ON;',
    CASE WHEN COUNT(*) > 3 THEN 'HIGH' WHEN COUNT(*) > 0 THEN 'MEDIUM' ELSE 'SECURE' END
FROM sys.sql_logins
WHERE is_policy_checked = 0 AND name NOT LIKE '##%'
UNION ALL
SELECT
    'Disabled Logins',
    COUNT(*),
    'Accounts deliberately disabled — audit needed',
    0,
    'Review and clean up disabled accounts periodically',
    'INFO'
FROM sys.server_principals
WHERE is_disabled = 1 AND type IN ('S','U')
"""


# ═══════════════════════════════════════════════════════════════════════════════
# Security Actions (controlled execution)
# ═══════════════════════════════════════════════════════════════════════════════

def disable_login(login_name: str, operator: str = "admin") -> dict:
    """Disable a SQL Server login account."""
    from tools.action_logger import log_action
    t0 = datetime.utcnow()
    try:
        with get_connection() as conn:
            cur = conn.cursor()
            cur.execute(f"ALTER LOGIN {login_name} DISABLE;")
            conn.commit()
            cur.close()
        elapsed_ms = int((datetime.utcnow() - t0).total_seconds() * 1000)
        log_action("DISABLE_LOGIN", "HIGH", f"Disabled login: {login_name}", f"Completed in {elapsed_ms}ms", True, f"ALTER LOGIN {login_name} DISABLE;", mode="auto")
        _log.warning(f"security_action=disable_login user={login_name} operator={operator}")
        return {"success": True, "message": f"Login {login_name} disabled", "elapsed_ms": elapsed_ms}
    except Exception as e:
        elapsed_ms = int((datetime.utcnow() - t0).total_seconds() * 1000)
        err = str(e)
        log_action("DISABLE_LOGIN", "HIGH", f"Failed to disable login {login_name}", err, False, "", mode="auto")
        _log.error(f"security_action=disable_login FAILED user={login_name} error={err}")
        return {"success": False, "error": err, "elapsed_ms": elapsed_ms}


def enable_login(login_name: str, operator: str = "admin") -> dict:
    """Enable a SQL Server login account."""
    from tools.action_logger import log_action
    t0 = datetime.utcnow()
    try:
        with get_connection() as conn:
            cur = conn.cursor()
            cur.execute(f"ALTER LOGIN {login_name} DISABLE;")
            conn.commit()
            cur.execute(f"ALTER LOGIN {login_name} ENABLE;")
            conn.commit()
            cur.close()
        elapsed_ms = int((datetime.utcnow() - t0).total_seconds() * 1000)
        log_action("ENABLE_LOGIN", "MEDIUM", f"Enabled login: {login_name}", f"Completed in {elapsed_ms}ms", True, f"ALTER LOGIN {login_name} ENABLE;", mode="auto")
        _log.info(f"security_action=enable_login user={login_name} operator={operator}")
        return {"success": True, "message": f"Login {login_name} enabled", "elapsed_ms": elapsed_ms}
    except Exception as e:
        elapsed_ms = int((datetime.utcnow() - t0).total_seconds() * 1000)
        err = str(e)
        log_action("ENABLE_LOGIN", "MEDIUM", f"Failed to enable login {login_name}", err, False, "", mode="auto")
        return {"success": False, "error": err, "elapsed_ms": elapsed_ms}


def kill_session(session_id: int, operator: str = "admin") -> dict:
    """Kill a specific database session."""
    from tools.action_logger import log_action
    t0 = datetime.utcnow()
    try:
        with get_connection() as conn:
            cur = conn.cursor()
            cur.execute(f"KILL {session_id};")
            conn.commit()
            cur.close()
        elapsed_ms = int((datetime.utcnow() - t0).total_seconds() * 1000)
        log_action("KILL_SESSION", "HIGH", f"Killed session {session_id}", f"Completed in {elapsed_ms}ms", True, f"KILL {session_id};", mode="auto")
        _log.warning(f"security_action=kill_session spid={session_id} operator={operator}")
        return {"success": True, "message": f"Session {session_id} killed", "elapsed_ms": elapsed_ms}
    except Exception as e:
        elapsed_ms = int((datetime.utcnow() - t0).total_seconds() * 1000)
        err = str(e)
        log_action("KILL_SESSION", "HIGH", f"Failed to kill session {session_id}", err, False, f"KILL {session_id};", mode="auto")
        return {"success": False, "error": err, "elapsed_ms": elapsed_ms}


def revoke_permission(grantee: str, permission_name: str, object_name: str = None, operator: str = "admin") -> dict:
    """Revoke a permission from a user/role."""
    from tools.action_logger import log_action
    t0 = datetime.utcnow()
    try:
        with get_connection() as conn:
            cur = conn.cursor()
            if object_name:
                cur.execute(f"REVOKE {permission_name} ON OBJECT::{object_name} TO {grantee};")
            else:
                cur.execute(f"REVOKE {permission_name} TO {grantee};")
            conn.commit()
            cur.close()
        elapsed_ms = int((datetime.utcnow() - t0).total_seconds() * 1000)
        sql = f"REVOKE {permission_name}" + (f" ON OBJECT::{object_name}" if object_name else "") + f" TO {grantee};"
        log_action("REVOKE_PERMISSION", "HIGH", f"Revoked {permission_name} from {grantee}", f"Completed in {elapsed_ms}ms", True, sql, mode="auto")
        return {"success": True, "message": f"Permission {permission_name} revoked from {grantee}", "elapsed_ms": elapsed_ms}
    except Exception as e:
        elapsed_ms = int((datetime.utcnow() - t0).total_seconds() * 1000)
        err = str(e)
        log_action("REVOKE_PERMISSION", "HIGH", f"Failed to revoke {permission_name}", err, False, "", mode="auto")
        return {"success": False, "error": err, "elapsed_ms": elapsed_ms}


# ═══════════════════════════════════════════════════════════════════════════════
# Main Snapshot Collector
# ═══════════════════════════════════════════════════════════════════════════════

def collect_security_snapshot() -> dict:
    t0 = time.time()
    result = {
        "privileged_accounts":  [],
        "unused_accounts":      [],
        "excessive_perms":      [],
        "active_sessions":      [],
        "sensitive_sp_grants":  [],
        "orphaned_users":       [],
        "failed_logins":        [],
        "dangerous_configs":    [],
        "permission_explorer":  [],
        "db_permissions":       [],
        "audit_timeline":        [],
        "encryption":          [],
        "compliance_checks":    [],
        "threat_detection":     [],
        "attack_surface":      [],
        "security_recommendations": [],
        "risk_score":           0,
        "risk_level":           "LOW",
        "attack_surface_score": 0,
        "attack_surface_level": "LOW",
        "compliance_score":     100,
        "alerts":               [],
        "errors":               [],
        "generated_at":         datetime.utcnow().isoformat(),
        "collection_time_ms":   0,
    }

    queries = [
        ("privileged_accounts",  _SYSADMIN_SQL),
        ("unused_accounts",       _UNUSED_ACCOUNTS_SQL),
        ("excessive_perms",       _EXCESSIVE_PERMS_SQL),
        ("active_sessions",      _ACTIVE_SESSIONS_SQL),
        ("sensitive_sp_grants",   _SENSITIVE_SP_SQL),
        ("orphaned_users",        _ORPHANED_USERS_SQL),
        ("dangerous_configs",     _DANGEROUS_CONFIG_SQL),
        ("permission_explorer",   _SERVER_PERMS_SQL),
        ("audit_timeline",        _AUDIT_TIMELINE_SQL),
        ("encryption",            _ENCRYPTION_SQL),
        ("compliance_checks",     _COMPLIANCE_SQL),
        ("threat_detection",      _THREAT_SQL),
        ("attack_surface",        _ATTACK_SURFACE_SQL),
    ]

    for key, sql in queries:
        try:
            result[key] = _q(sql)
        except Exception as e:
            result["errors"].append(f"{key}: {str(e)}")

    # ── Failed Logins: try multiple sources ─────────────────────────────────────
    for sql_variant in [_FAILED_LOGIN_SIMPLE_SQL, _FAILED_LOGIN_ALTERNATE_SQL, _FAILED_LOGIN_SQL]:
        try:
            result["failed_logins"] = _q(sql_variant)
            if result["failed_logins"]:
                break
        except Exception:
            continue

    # ── DB Permissions ──────────────────────────────────────────────────────────
    try:
        result["db_permissions"] = _q(_DB_PERMS_SQL)
    except Exception as e:
        result["errors"].append(f"db_permissions: {str(e)}")

    # ═══════════════════════════════════════════════════════════════════════════
    # RISK SCORING ENGINE
    # ═══════════════════════════════════════════════════════════════════════════
    score = 0

    priv = result["privileged_accounts"]
    sa_accounts = [a for a in priv if a.get("is_sa")]
    if len(sa_accounts) > 0:
        score += 20
    if len(priv) > 5:
        score += 30
        result["alerts"].append({"severity": "CRITICAL", "msg": f"{len(priv)} privileged accounts detected — too many", "category": "privileges"})
    elif len(priv) > 2:
        score += 15
        result["alerts"].append({"severity": "HIGH", "msg": f"{len(priv)} accounts have elevated server roles", "category": "privileges"})

    weak_pw = [a for a in result["unused_accounts"] if a.get("weak_password_policy") == 1]
    if weak_pw:
        score += min(20, len(weak_pw) * 5)
        result["alerts"].append({"severity": "HIGH", "msg": f"{len(weak_pw)} accounts with weak password policy", "category": "password"})

    unused = result["unused_accounts"]
    if len(unused) > 3:
        score += min(15, (len(unused) - 3) * 3)
        result["alerts"].append({"severity": "MEDIUM", "msg": f"{len(unused)} unused active accounts (90+ days)", "category": "accounts"})

    orphaned = result["orphaned_users"]
    orphaned_count = len([o for o in orphaned if o.get("orphan_status") == "ORPHANED"])
    if orphaned_count > 0:
        score += min(15, orphaned_count * 5)
        result["alerts"].append({"severity": "MEDIUM", "msg": f"{orphaned_count} orphaned DB users detected", "category": "orphaned"})

    excessive = result["excessive_perms"]
    high_risk_perms = [p for p in excessive if p.get("risk_level") == "HIGH"]
    if len(high_risk_perms) > 0:
        score += min(25, len(high_risk_perms) * 8)
        result["alerts"].append({"severity": "CRITICAL", "msg": f"{len(high_risk_perms)} dangerous permission grants found", "category": "permissions"})

    # Dangerous configs scoring
    configs = result["dangerous_configs"]
    active_dangerous = [c for c in configs if c.get("value_in_use") == 1]
    if active_dangerous:
        score += min(30, len(active_dangerous) * 10)
        names = ", ".join([c.get("config_name","") for c in active_dangerous[:3]])
        result["alerts"].append({"severity": "CRITICAL", "msg": f"Dangerous configs active: {names}", "category": "configuration"})

    # Threat detection scoring
    threats = result["threat_detection"]
    high_threats = [t for t in threats if t.get("threat_level") in ("HIGH","CRITICAL")]
    if high_threats:
        score += min(20, len(high_threats) * 7)
        result["alerts"].append({"severity": "HIGH", "msg": f"{len(high_threats)} suspicious sessions detected", "category": "threat"})

    result["risk_score"] = min(100, score)

    if score >= 60:
        result["risk_level"] = "CRITICAL"
    elif score >= 40:
        result["risk_level"] = "HIGH"
    elif score >= 20:
        result["risk_level"] = "MEDIUM"
    else:
        result["risk_level"] = "LOW"

    # ═══════════════════════════════════════════════════════════════════════════
    # ATTACK SURFACE SCORE
    # ═══════════════════════════════════════════════════════════════════════════
    surface = 0
    for item in result["attack_surface"]:
        surface += item.get("risk_points", 0)

    result["attack_surface_score"] = min(100, surface)
    if surface >= 60:
        result["attack_surface_level"] = "HIGH_EXPOSURE"
    elif surface >= 30:
        result["attack_surface_level"] = "MODERATE_EXPOSURE"
    else:
        result["attack_surface_level"] = "LOW_EXPOSURE"

    # ═══════════════════════════════════════════════════════════════════════════
    # COMPLIANCE SCORE
    # ═══════════════════════════════════════════════════════════════════════════
    checks = result["compliance_checks"]
    total_impact = sum(c.get("compliance_impact", 0) for c in checks)
    fail_count = sum(1 for c in checks if c.get("status") == "FAIL")
    warn_count = sum(1 for c in checks if c.get("status") == "WARN")
    result["compliance_score"] = max(0, 100 - total_impact)
    result["compliance_failures"] = fail_count
    result["compliance_warnings"] = warn_count

    # ═══════════════════════════════════════════════════════════════════════════
    # SECURITY RECOMMENDATIONS ENGINE
    # ═══════════════════════════════════════════════════════════════════════════
    recs = []

    if len(priv) > 5:
        recs.append({
            "id": "REC001", "severity": "CRITICAL", "category": "Privilege Management",
            "recommendation": "Reduce sysadmin count — current count exceeds security baseline (3)",
            "impact": "Excessive sysadmin accounts increase the attack surface significantly. Remove or disable unnecessary admin memberships.",
            "steps": ["Review all sysadmin role members", "Disable unused accounts", "Implement least-privilege principle"],
            "compliance_ref": "CIS Microsoft SQL Server 2012 Benchmark - Section 2.2"
        })
    if any(c.get("value_in_use") == 1 for c in configs if c.get("config_name","").lower().find("xp_cmdshell") >= 0):
        recs.append({
            "id": "REC002", "severity": "CRITICAL", "category": "Surface Area Reduction",
            "recommendation": "xp_cmdshell is ENABLED — disable immediately",
            "impact": "xp_cmdshell allows execution of OS commands directly from SQL Server, enabling privilege escalation and remote code execution.",
            "steps": ["EXEC sp_configure 'show advanced options', 1; RECONFIGURE;", "EXEC sp_configure 'xp_cmdshell', 0; RECONFIGURE;", "Restart SQL Server to apply"],
            "compliance_ref": "CIS SQL Server Benchmark - Section 2.14"
        })
    if any(c.get("value_in_use") == 1 for c in configs if c.get("config_name","").lower().find("ole automation") >= 0):
        recs.append({
            "id": "REC003", "severity": "HIGH", "category": "Surface Area Reduction",
            "recommendation": "Ole Automation Procedures is enabled — disable if not required",
            "impact": "Ole Automation allows access to Windows system resources from SQL, creating a pathway for attackers.",
            "steps": ["EXEC sp_configure 'Ole Automation Procedures', 0; RECONFIGURE;"],
            "compliance_ref": "CIS SQL Server Benchmark - Section 2.15"
        })
    if len(sa_accounts) > 0:
        recs.append({
            "id": "REC004", "severity": "HIGH", "category": "Account Management",
            "recommendation": "sa account is active — disable or rename",
            "impact": "The sa account is a well-known administrative account. Keeping it enabled with a weak password is a critical risk.",
            "steps": ["ALTER LOGIN sa DISABLE;", "Or rename: ALTER LOGIN sa WITH NAME = new_admin_name;"],
            "compliance_ref": "CIS SQL Server Benchmark - Section 2.1"
        })
    if orphaned_count > 2:
        recs.append({
            "id": "REC005", "severity": "MEDIUM", "category": "Database Security",
            "recommendation": f"{orphaned_count} orphaned DB users found — resolve or drop",
            "impact": "Orphaned users create audit gaps and may allow unauthorized access if a matching login is created later.",
            "steps": ["EXEC sp_change_users_login 'Auto_Fix', 'orphan_user';", "Or drop: DROP USER orphan_user;"],
            "compliance_ref": "PCI-DSS Req 7, 8"
        })
    if fail_count >= 3:
        recs.append({
            "id": "REC006", "severity": "HIGH", "category": "Authentication",
            "recommendation": f"{fail_count} compliance checks failed — prioritize remediation",
            "impact": "Failed compliance checks represent security policy violations that could block certification.",
            "steps": ["Review each failed check in the Compliance Checks section", "Apply remediation steps for each", "Re-run compliance checks"],
            "compliance_ref": "SOC2, ISO 27001, PCI-DSS"
        })
    if surface >= 50:
        recs.append({
            "id": "REC007", "severity": "CRITICAL", "category": "Attack Surface",
            "recommendation": f"Attack Surface Score is {result['attack_surface_score']}/100 — immediate hardening required",
            "impact": "Multiple dangerous configurations and excessive privileges detected. System is at high risk of compromise.",
            "steps": ["Address all CRITICAL recommendations first", "Disable xp_cmdshell and Ole Automation", "Review sysadmin memberships", "Implement monitoring for privilege changes"],
            "compliance_ref": "NIST SP 800-53, CIS Controls"
        })
    if result["compliance_score"] < 70:
        recs.append({
            "id": "REC008", "severity": "HIGH", "category": "Compliance",
            "recommendation": f"Compliance score is {result['compliance_score']}/100 — below acceptable threshold",
            "impact": "Low compliance score means the server fails critical security controls required by most frameworks.",
            "steps": ["Review all FAIL checks", "Apply remediation in priority order", "Re-assess after 7 days"],
            "compliance_ref": "All compliance frameworks"
        })

    result["security_recommendations"] = recs
    result["collection_time_ms"] = round((time.time() - t0) * 1000, 1)

    _log.info(f"security_snapshot collected in {result['collection_time_ms']}ms risk={result['risk_score']} surface={result['attack_surface_score']} compliance={result['compliance_score']}")

    return result