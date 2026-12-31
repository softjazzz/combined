# 仅新建独立 Windows 实验实例，已有目录一律拒绝覆盖
param([Parameter(Mandatory=$true)][string]$PgRoot)
$ErrorActionPreference = 'Stop'
$lab = Join-Path $env:LOCALAPPDATA 'MedqcInpatientLab03'
if (Test-Path -LiteralPath $lab) { throw 'lab_exists' }
$version = & (Join-Path $PgRoot 'bin/pg_ctl.exe') --version
if ($version -notmatch 'PostgreSQL\) 16\.') { throw 'PG16 only' }
New-Item -ItemType Directory -Path $lab | Out-Null
icacls $lab /inheritance:r /grant:r "$([Security.Principal.WindowsIdentity]::GetCurrent().Name):(OI)(CI)F"
if ($LASTEXITCODE) { throw 'ACL' }
Copy-Item -LiteralPath $PgRoot -Destination "$lab/pg16" -Recurse
$bytes = New-Object byte[] 32
[Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
[IO.File]::WriteAllText("$lab/local.secret",[Convert]::ToBase64String($bytes))
& "$lab/pg16/bin/initdb.exe" -D "$lab/data" -U roster_lab -A scram-sha-256 "--pwfile=$lab/local.secret" -E UTF8 --locale=C
if ($LASTEXITCODE) { throw 'initdb' }
Add-Content -Path "$lab/data/postgresql.conf" -Encoding ascii -Value @"

listen_addresses='127.0.0.1'
port=63483
cluster_name='inpatient_synthetic_v3'
shared_buffers='32MB'
"@
& "$lab/pg16/bin/pg_ctl.exe" -D "$lab/data" -l "$lab/pg.log" -w start
if ($LASTEXITCODE) { throw 'start' }
