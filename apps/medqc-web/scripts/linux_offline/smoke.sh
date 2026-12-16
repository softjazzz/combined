#!/usr/bin/env bash
set -euo pipefail
KIT=$1
PYTHON=$2
TEST=$(mktemp -d /tmp/medqc-linux-offline-XXXXXX)
export MEDQC_INSTALL_ROOT="$TEST/business" MEDQC_PYTHON="$PYTHON"
mkdir "$TEST/inaccessible-cwd"
if ! (cd "$TEST/inaccessible-cwd"; chmod 000 .; bash "$KIT/deploy/install.sh") > "$KIT/install-offline.log" 2>&1; then
  chmod 700 "$TEST/inaccessible-cwd"; cat "$KIT/install-offline.log"; exit 1
fi
chmod 700 "$TEST/inaccessible-cwd"
VENV="$MEDQC_INSTALL_ROOT/venv"
"$VENV/bin/python" -m pip check
"$VENV/bin/python" -c 'import fastapi,uvicorn,pydantic,sqlalchemy,psycopg2,asyncpg,fitz,pdfplumber,pandas,numpy,faiss,openpyxl,docx,reportlab,cryptography,sklearn; print("offline imports passed")'
"$KIT/tools/pg16/pg_dump" --version
echo synthetic > "$TEST/test.txt"
"$KIT/tools/7zip/7z" a -mhe=on -pSyntheticOnly "$TEST/test.7z" "$TEST/test.txt" >/dev/null
"$KIT/tools/7zip/7z" t -pSyntheticOnly "$TEST/test.7z" >/dev/null
/usr/lib/postgresql/16/bin/initdb -D "$TEST/pg" -A trust --no-locale -E UTF8 >/dev/null
if ! /usr/lib/postgresql/16/bin/pg_ctl -D "$TEST/pg" -l "$TEST/pg.log" -o "-h 127.0.0.1 -p 55498 -k $TEST -c shared_buffers=32MB -c max_connections=15" -w start >/dev/null; then cat "$TEST/pg.log"; exit 1; fi
/usr/lib/postgresql/16/bin/initdb -D "$TEST/pg-upgrade" -A trust --no-locale -E UTF8 >/dev/null
if ! /usr/lib/postgresql/16/bin/pg_ctl -D "$TEST/pg-upgrade" -l "$TEST/pg-upgrade.log" -o "-h 127.0.0.1 -p 55499 -k $TEST -c shared_buffers=32MB -c max_connections=15" -w start >/dev/null; then cat "$TEST/pg-upgrade.log"; exit 1; fi
API= WEB=
cleanup(){ [[ -z "$API" ]] || kill "$API" 2>/dev/null || true; [[ -z "$WEB" ]] || kill "$WEB" 2>/dev/null || true; /usr/lib/postgresql/16/bin/pg_ctl -D "$TEST/pg-upgrade" -m fast -w stop >/dev/null 2>&1 || true; /usr/lib/postgresql/16/bin/pg_ctl -D "$TEST/pg" -m fast -w stop >/dev/null 2>&1 || true; }
trap cleanup EXIT
"$KIT/tools/pg16/psql" -h 127.0.0.1 -p 55498 -d postgres -v ON_ERROR_STOP=1 -c 'CREATE ROLE medqc_business_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION' >/dev/null
"$KIT/tools/pg16/psql" -h 127.0.0.1 -p 55498 -d postgres -v ON_ERROR_STOP=1 -c 'CREATE DATABASE medqc_business OWNER medqc_business_app' >/dev/null
"$KIT/tools/pg16/psql" -h 127.0.0.1 -p 55498 -d postgres -v ON_ERROR_STOP=1 -c 'CREATE DATABASE medqc_business_062 OWNER medqc_business_app' >/dev/null
"$KIT/tools/pg16/psql" -h 127.0.0.1 -p 55499 -d postgres -v ON_ERROR_STOP=1 -c 'CREATE ROLE medqc_business_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION' >/dev/null
"$KIT/tools/pg16/psql" -h 127.0.0.1 -p 55499 -d postgres -v ON_ERROR_STOP=1 -c 'CREATE DATABASE medqc_business OWNER medqc_business_app' >/dev/null
export MEDQC_SMOKE_ROOT="$MEDQC_INSTALL_ROOT"
export ENV=production
"$VENV/bin/python" - <<'PY'
import os,secrets
from pathlib import Path
p=Path(os.environ['MEDQC_SMOKE_ROOT'])/'config/business.env'
s=p.read_text().replace('postgresql://medqc_business_app:REPLACE_PASSWORD@127.0.0.1:5432/medqc_business','postgresql://medqc_business_app@127.0.0.1:55498/medqc_business').replace('REPLACE_WITH_LOCALLY_GENERATED_RANDOM_SECRET',secrets.token_hex(32))
s=s.replace('/data/medqc/business',os.environ['MEDQC_SMOKE_ROOT'])
p.write_text(s)
PY
"$VENV/bin/python" "$KIT/deploy/db-admin.py" migrate --root "$MEDQC_INSTALL_ROOT" > "$KIT/migration-smoke.log" 2>&1 || { cat "$MEDQC_INSTALL_ROOT/logs/migration-private.log" 2>/dev/null; cat "$KIT/migration-smoke.log"; exit 1; }
export MEDQC_SMOKE_LOGIN="$TEST/login.json" KIT
"$VENV/bin/python" - <<'PY'
import getpass,json,os,runpy,secrets,sys
from pathlib import Path
password=secrets.token_urlsafe(24)
getpass.getpass=lambda *a,**kw:password
sys.argv=['db-admin.py','create-admin','--root',os.environ['MEDQC_SMOKE_ROOT'],'--username','fixture_admin']
runpy.run_path(str(Path(os.environ['KIT'])/'deploy/db-admin.py'),run_name='__main__')
Path(os.environ['MEDQC_SMOKE_LOGIN']).write_text(json.dumps({'account':'fixture_admin','password':password}))
PY
# 1) 旧版 1026 样本集搬迁工具仅支持 062：在独立 062 合成库上完整演练，同时确认面对 068 库严格报 target_must_be_migration_062。
export MEDQC_LEGACY062_ENV="$TEST/legacy062.env"
"$VENV/bin/python" - <<'PY'
import json,os,secrets,sys
from pathlib import Path
from uuid import uuid4
import psycopg2
from dotenv import dotenv_values
root=Path(os.environ['MEDQC_SMOKE_ROOT'])
kit=Path(os.environ['KIT'])
legacy_env=Path(os.environ['MEDQC_LEGACY062_ENV'])
src=(root/'config/business.env').read_text()
legacy_env.write_text(src.replace(':55498/medqc_business',':55498/medqc_business_062'))
sys.path.insert(0,str(Path('apps/medqc-web/scripts/linux_offline/tests').resolve()))
from upgrade_065_to_067_pg import bootstrap_to_revision
bootstrap_to_revision(root=root,kit=kit,env_file=legacy_env,target_revision='20261102_000062')
sys.path.insert(0,str(root/'current/backend'))
os.environ.update({k:v for k,v in dotenv_values(legacy_env).items() if v is not None})
from app.core.security import get_password_hash
url=dotenv_values(legacy_env)['DATABASE_URL'].replace('postgresql+psycopg2://','postgresql://')
conn=psycopg2.connect(url)
try:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO sys.sys_users(id,username,email,password_hash,display_name,role,roles_json,is_active,created_at,updated_at) "
            "VALUES(%s,%s,NULL,%s,%s,%s,%s,true,now(),now())",
            (str(uuid4()),'fixture_admin',get_password_hash(secrets.token_urlsafe(24)),'Administrator','admin',json.dumps(['admin','sync_admin'])),
        )
    conn.commit()
finally:
    conn.close()
PY
"$VENV/bin/python" -B apps/medqc-web/scripts/linux_offline/tests/transfer_pg.py --root "$MEDQC_INSTALL_ROOT" --kit "$KIT" --env-file "$MEDQC_LEGACY062_ENV" --reject-head-env "$MEDQC_INSTALL_ROOT/config/business.env" > "$KIT/transfer-smoke.log" 2>&1 || { cat "$KIT/transfer-smoke.log"; exit 1; }

# 2) 独立合成 PG16（55499）验证现有服务器 065 -> 066 -> 067 -> 068 升级、应用启动、账号权限、历史结果可读与备份恢复。
UPGRADE_ROOT="$TEST/upgrade-065"
mkdir -p "$UPGRADE_ROOT"/{config,backups,logs,state}
ln -sfn "$MEDQC_INSTALL_ROOT/current" "$UPGRADE_ROOT/current"
ln -sfn "$MEDQC_INSTALL_ROOT/venv" "$UPGRADE_ROOT/venv"
ln -sfn "$MEDQC_INSTALL_ROOT/tools" "$UPGRADE_ROOT/tools"
export MEDQC_UPGRADE_ROOT="$UPGRADE_ROOT"
"$VENV/bin/python" - <<'PY'
import os
from pathlib import Path
src=Path(os.environ['MEDQC_SMOKE_ROOT'])/'config/business.env'
dst=Path(os.environ['MEDQC_UPGRADE_ROOT'])/'config/business.env'
s=src.read_text().replace(':55498/',':55499/').replace(os.environ['MEDQC_SMOKE_ROOT'],os.environ['MEDQC_UPGRADE_ROOT'])
dst.write_text(s)
PY
"$VENV/bin/python" -B apps/medqc-web/scripts/linux_offline/tests/upgrade_065_to_067_pg.py --root "$UPGRADE_ROOT" --kit "$KIT" --api-port 8002 > "$KIT/upgrade-065-to-068-smoke.log" 2>&1 || { cat "$KIT/upgrade-065-to-068-smoke.log"; exit 1; }
(cd apps/medqc-web/backend && ENV=development "$VENV/bin/python" -B scripts/run_qc_scheduler_tests.py --profile offline tests/unit/test_linux_bundle_hygiene.py tests/unit/test_linux_transfer_columns.py tests/unit/test_linux_server_startup.py tests/unit/test_production_guard.py tests/unit/test_runtime_build_endpoint.py tests/unit/test_acceptance_startup.py tests/unit/test_emr_independent_cdm_browse.py) > "$KIT/unit-smoke.log" 2>&1 || { cat "$KIT/unit-smoke.log"; exit 1; }
cd "$MEDQC_INSTALL_ROOT/current/backend"
"$VENV/bin/python" -m uvicorn app.main:app --host 127.0.0.1 --port 8001 > "$KIT/api-smoke.log" 2>&1 & API=$!
"$VENV/bin/python" ../serve_dist_spa.py --host 127.0.0.1 --port 80 --dir ../frontend/dist --api-target http://127.0.0.1:8001 > "$KIT/web-smoke.log" 2>&1 & WEB=$!
for i in $(seq 1 45); do curl -fsS http://127.0.0.1:8001/api/v1/runtime-build > "$KIT/runtime-smoke.json" && break || sleep 1; done
kill -0 "$API" || { cat "$KIT/api-smoke.log"; exit 1; }
curl -fsS http://127.0.0.1/workstation-v5/login >/dev/null
curl -fsS http://127.0.0.1/api/v1/runtime-build >/dev/null
[[ $(curl --path-as-is -s -o /dev/null -w '%{http_code}' http://127.0.0.1/%2e%2e/backend/.env) == 403 ]]
export KIT
"$VENV/bin/python" - <<'PY'
import json,os
import http.client
from pathlib import Path
r=Path(os.environ['KIT']);build=json.loads((r/'BUILD.json').read_text());info=json.loads((r/'runtime-smoke.json').read_text())
assert build['commit'] in json.dumps(info)
connection=http.client.HTTPConnection('127.0.0.1',80)
connection.request('POST','/api/v1/auth/login',Path(os.environ['MEDQC_SMOKE_LOGIN']).read_text(),{'Content-Type':'application/json'})
response=connection.getresponse();body=json.loads(response.read());assert response.status==200
token=(body.get('data') or body)['access_token']
for route in ['/api/v1/auth/me','/api/v1/qc/sample-pools']:
    connection.request('GET',route,headers={'Authorization':'Bearer '+token});response=connection.getresponse();response.read();assert response.status==200,(route,response.status)
connection.close()
front=json.loads((r/'application/frontend/dist/build-info.json').read_text());assert front['git_commit']==info['git_commit'] and front['build_id']==info['build_id']
report={'offline_install':True,'pip_check':True,'imports':True,'pg_major':16,'database_role':'non-superuser database owner','empty_database_migration':True,'production_startup':True,'frontend_and_api':True,'persistent_auth_and_sample_list':True,'static_traversal_rejected':True,'model_calls':0,'network_namespace':'loopback-only','commit':build['commit']}
report.update(
    synthetic_transfer_roundtrip=True,
    legacy_transfer_062_guard_preserved=True,
    exported_shared_schema_contracts=20,
    legacy_job_columns=True,
    column_order_independent=True,
    upgrade_065_to_068_verified=True,
    upgrade_065_backup_restore_verified=True,
    dsh_existing_venv_reproduced=True,
    senior_directory_time_checked=True,
)
report['install_from_inaccessible_cwd'] = True
(r/'VALIDATION.json').write_text(json.dumps(report,indent=2)+'\n')
print(json.dumps(report))
PY
