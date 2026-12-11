#Requires -Version 5.1
<#
.SYNOPSIS
  One-click DocMind local demo stack (Windows).

.DESCRIPTION
  Checks Docker/WSL, starts MySQL/Redis/ES/MinIO/Kafka, runs migrations,
  seeds a demo org/account/contract case through the real API, starts the
  backend on 8010 and the frontend on 5180, then runs end-to-end health checks.

  Secrets and generated passwords live in .scratch/demo-local/demo.env only.
  Existing backend/.env.docker and frontend/.env.local are never overwritten.

.PARAMETER Reset
  Drop/recreate the demo database and clear the demo ES index before starting.
  This is destructive and must be passed explicitly.

.PARAMETER SkipSeed
  Start the stack without running the (slow) demo seed.

.PARAMETER ForceSeed
  Re-run the seed even if a previous successful seed marker exists.

.PARAMETER NoBrowser
  Do not open the browser at the end.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts/demo-up.ps1
#>
[CmdletBinding()]
param(
  [int]$BackendPort = 8010,
  [int]$FrontendPort = 5180,
  [int]$LlmPort = 8011,
  [switch]$Reset,
  [switch]$SkipSeed,
  [switch]$ForceSeed,
  [switch]$SkipInfra,
  [switch]$NoBrowser
)

# Native tools (docker/wsl/python) intentionally write to stderr on expected
# failure paths; their exit codes are checked explicitly below, so do not turn
# a NativeCommandError into a terminating error.
$ErrorActionPreference = 'Continue'
$RepoRoot = Split-Path -Parent $PSScriptRoot
$BackendDir = Join-Path $RepoRoot 'backend'
$FrontendDir = Join-Path $RepoRoot 'frontend'
$Scratch = Join-Path $RepoRoot '.scratch\demo-local'
$EnvFile = Join-Path $Scratch 'demo.env'
$StateFile = Join-Path $Scratch 'state.json'
$script:UseWslDocker = $false
$env:PYTHONIOENCODING = 'utf-8'
New-Item -ItemType Directory -Force -Path $Scratch | Out-Null

function Write-Step([string]$Message) {
  Write-Host ""
  Write-Host "==> $Message" -ForegroundColor Cyan
}

function Fail([string]$Step, [string]$Detail, [string]$Fix) {
  Write-Host ""
  Write-Host "[FAIL] $Step" -ForegroundColor Red
  Write-Host "       $Detail" -ForegroundColor Red
  Write-Host "       fix: $Fix" -ForegroundColor Yellow
  exit 1
}

function New-HexSecret([int]$Bytes = 32) {
  $buffer = New-Object byte[] $Bytes
  [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($buffer)
  return -join ($buffer | ForEach-Object { $_.ToString('x2') })
}

function Read-EnvFile([string]$Path) {
  $map = @{}
  if (Test-Path $Path) {
    foreach ($line in Get-Content -Path $Path -Encoding UTF8) {
      if ($line -match '^\s*#' -or $line -notmatch '=') { continue }
      $idx = $line.IndexOf('=')
      $map[$line.Substring(0, $idx)] = $line.Substring($idx + 1)
    }
  }
  return $map
}

function Save-EnvFile([string]$Path, [hashtable]$Map) {
  $lines = @('# DocMind demo local environment (generated; never commit)')
  foreach ($key in ($Map.Keys | Sort-Object)) {
    $lines += "$key=$($Map[$key])"
  }
  Set-Content -Path $Path -Value $lines -Encoding UTF8
}

# ── 1. Docker / WSL ─────────────────────────────────────────────────────────
Write-Step '0/8 checking Docker engine'
$dockerVersion = ''
docker info --format '{{.ServerVersion}}' *> $null
if ($LASTEXITCODE -eq 0) {
  $dockerVersion = (docker info --format '{{.ServerVersion}}').Trim()
}
elseif ($env:OS -eq 'Windows_NT') {
  Write-Host 'Windows Docker CLI cannot reach a daemon; trying WSL Ubuntu dockerd (runbook path)...'
  wsl -d Ubuntu -u root -e bash -c "nohup dockerd > /var/log/dockerd.log 2>&1 & sleep 8" 2>$null | Out-Null
  Start-Sleep -Seconds 8
  $wslVersion = (wsl -d Ubuntu -u root -e docker info --format '{{.ServerVersion}}' 2>$null)
  if ($LASTEXITCODE -eq 0 -and $wslVersion) {
    $script:UseWslDocker = $true
    $dockerVersion = "$wslVersion (WSL Ubuntu)"
  }
}
if (-not $dockerVersion) {
  Fail 'Docker engine' 'docker info failed (Docker Desktop and WSL dockerd both unreachable).' 'Start Docker Desktop, or run: wsl -d Ubuntu -u root -e bash -c "nohup dockerd >/var/log/dockerd.log 2>&1 &"'
}
Write-Host "Docker engine ready: $dockerVersion"

# ── 2. Python / Node ────────────────────────────────────────────────────────
Write-Step '1/8 checking Python and Node'
$Python = $env:DEMO_PYTHON
if (-not $Python) {
  $cmd = Get-Command python -ErrorAction SilentlyContinue
  if ($cmd) { $Python = $cmd.Source }
}
if (-not $Python) {
  Fail 'Python' 'python is not on PATH.' 'Install Python 3.11/3.12 and re-run, or set DEMO_PYTHON to python.exe.'
}
& $Python -c "import fastapi, uvicorn, sqlalchemy, aiomysql, pymysql, redis, minio, requests" *> $null
if ($LASTEXITCODE -ne 0) {
  Fail 'Python dependencies' 'backend runtime packages are missing.' "cd `"$BackendDir`"; `"$Python`" -m pip install -r requirements.txt -r requirements-dev.txt"
}
$NodeCmd = Get-Command node -ErrorAction SilentlyContinue
if (-not $NodeCmd) {
  Fail 'Node.js' 'node is not on PATH.' 'Install Node.js >= 22.22 (or a working 22.x with the zlib shim) and re-run.'
}
$nodeVersion = (& node --version).TrimStart('v')
Write-Host "Python: $Python"
Write-Host "Node:   v$nodeVersion"

# ── 3. Demo env (local only) ────────────────────────────────────────────────
Write-Step '2/8 preparing local demo environment (.scratch/demo-local/demo.env)'
$envMap = Read-EnvFile $EnvFile
$generated = $false
foreach ($key in @('SECRET_KEY', 'JWT_SECRET_KEY', 'MYSQL_ROOT_PASSWORD', 'MYSQL_PASSWORD', 'MINIO_ACCESS_KEY', 'MINIO_SECRET_KEY', 'DEMO_PASSWORD')) {
  if (-not $envMap.ContainsKey($key) -or [string]::IsNullOrWhiteSpace($envMap[$key])) {
    switch ($key) {
      'MINIO_ACCESS_KEY' { $envMap[$key] = 'docmind-demo-access' }
      'MINIO_SECRET_KEY' { $envMap[$key] = New-HexSecret 24 }
      'DEMO_PASSWORD' { $envMap[$key] = New-HexSecret 12 }
      default { $envMap[$key] = New-HexSecret 32 }
    }
    $generated = $true
  }
}
$defaults = @{
  MYSQL_DATABASE = 'docmind_demo'
  MYSQL_USER = 'docmind'
  REDIS_PASSWORD = ''
  GRAFANA_PASSWORD = (New-HexSecret 12)
  DEMO_USERNAME = 'docmind_demo'
  MINIO_BUCKET_NAME = 'docmind-demo'
  ELASTICSEARCH_INDEX_NAME = 'docmind_knowledge_demo'
}
foreach ($key in $defaults.Keys) {
  if (-not $envMap.ContainsKey($key) -or [string]::IsNullOrWhiteSpace($envMap[$key])) {
    $envMap[$key] = $defaults[$key]
    $generated = $true
  }
}
if ($generated) { Save-EnvFile $EnvFile $envMap }
Write-Host "Demo env: $EnvFile"
Write-Host "Demo account: $($envMap['DEMO_USERNAME']) (password in the env file, not printed)"

# Compose requires backend/.env.docker (env_file) and --env-file interpolation.
$DockerEnvFile = Join-Path $BackendDir '.env.docker'
if (-not (Test-Path $DockerEnvFile)) {
  $composeEnv = @{
    SECRET_KEY = $envMap['SECRET_KEY']
    JWT_SECRET_KEY = $envMap['JWT_SECRET_KEY']
    MYSQL_ROOT_PASSWORD = $envMap['MYSQL_ROOT_PASSWORD']
    MYSQL_DATABASE = $envMap['MYSQL_DATABASE']
    MYSQL_USER = $envMap['MYSQL_USER']
    MYSQL_PASSWORD = $envMap['MYSQL_PASSWORD']
    REDIS_PASSWORD = $envMap['REDIS_PASSWORD']
    MINIO_ACCESS_KEY = $envMap['MINIO_ACCESS_KEY']
    MINIO_SECRET_KEY = $envMap['MINIO_SECRET_KEY']
    MINIO_BUCKET_NAME = $envMap['MINIO_BUCKET_NAME']
    GRAFANA_PASSWORD = $envMap['GRAFANA_PASSWORD']
    ENABLE_DEMO_ACCOUNT = 'false'
    ENABLE_ENSURE_DEMO_ENDPOINT = 'false'
  }
  Save-EnvFile $DockerEnvFile $composeEnv
  Write-Host "Created $DockerEnvFile (gitignored; contains local secrets)"
}
else {
  Write-Host "Using existing $DockerEnvFile (not modified)"
}

$DatabaseUrl = "mysql+aiomysql://$($envMap['MYSQL_USER']):$($envMap['MYSQL_PASSWORD'])@127.0.0.1:3308/$($envMap['MYSQL_DATABASE'])"

# ── 4. Infrastructure ───────────────────────────────────────────────────────
Write-Step '3/8 starting MySQL / Redis / Elasticsearch / MinIO / Kafka'
if ($SkipInfra) {
  Write-Host 'Infrastructure start skipped (-SkipInfra); assuming containers are already healthy.'
}
elseif ($script:UseWslDocker) {
  $wslBackend = (wsl -d Ubuntu -u root -e wslpath -a $BackendDir).Trim()
  $wslEnv = (wsl -d Ubuntu -u root -e wslpath -a $EnvFile).Trim()
  wsl -d Ubuntu -u root -e bash -c "cd '$wslBackend' && docker compose --env-file '$wslEnv' up -d mysql redis elasticsearch minio kafka zookeeper"
  if ($LASTEXITCODE -ne 0) {
    Fail 'docker compose up' 'compose failed inside WSL.' 'Check docker compose logs; ensure ports 3308/6390/9200/9000/9092 are free.'
  }
}
else {
  Push-Location $BackendDir
  try {
    docker compose --env-file $EnvFile up -d mysql redis elasticsearch minio kafka zookeeper
    if ($LASTEXITCODE -ne 0) {
      Fail 'docker compose up' 'compose failed.' 'Check docker compose logs; ensure ports 3308/6390/9200/9000/9092 are free.'
    }
  }
  finally { Pop-Location }
}

Write-Host 'Waiting for MySQL / Redis / Elasticsearch to report healthy...'
$deadline = (Get-Date).AddMinutes(3)
do {
  if ($script:UseWslDocker) {
    $states = wsl -d Ubuntu -u root -e docker inspect --format '{{.Name}}={{.State.Health.Status}}' docmind-mysql docmind-redis docmind-elasticsearch 2>$null
  }
  else {
    $states = docker inspect --format '{{.Name}}={{.State.Health.Status}}' docmind-mysql docmind-redis docmind-elasticsearch 2>$null
  }
  $stateText = ($states -join "`n")
  $healthy = $stateText -match 'docmind-mysql=healthy' -and $stateText -match 'docmind-redis=healthy' -and $stateText -match 'docmind-elasticsearch=healthy'
  if (-not $healthy) { Start-Sleep -Seconds 3 }
} while (-not $healthy -and (Get-Date) -lt $deadline)
if (-not $healthy) {
  Write-Host $stateText
  Fail 'infrastructure health' 'mysql/redis/elasticsearch did not become healthy.' 'docker compose ps; docker compose logs mysql redis elasticsearch'
}

# ── 5. Database + migrations ────────────────────────────────────────────────
Write-Step '4/8 creating demo database and applying migrations'
$env:MYSQL_ROOT_PASSWORD = $envMap['MYSQL_ROOT_PASSWORD']
$env:MYSQL_DATABASE = $envMap['MYSQL_DATABASE']
$env:MYSQL_USER = $envMap['MYSQL_USER']
$env:SECRET_KEY = $envMap['SECRET_KEY']
$env:JWT_SECRET_KEY = $envMap['JWT_SECRET_KEY']
# Write helper scripts to files: passing multi-line Python through `python -c`
# loses quotes in Windows PowerShell native argument handling.
$dropScriptPath = Join-Path $Scratch 'drop_demo_db.py'
Set-Content -Path $dropScriptPath -Encoding ASCII -Value @'
import os, pymysql
c = pymysql.connect(host="127.0.0.1", port=3308, user="root", password=os.environ["MYSQL_ROOT_PASSWORD"])
with c.cursor() as cur:
    cur.execute("DROP DATABASE IF EXISTS `" + os.environ["MYSQL_DATABASE"] + "`")
c.commit()
c.close()
'@
$createScriptPath = Join-Path $Scratch 'create_demo_db.py'
Set-Content -Path $createScriptPath -Encoding ASCII -Value @'
import os, pymysql
db = os.environ["MYSQL_DATABASE"]
user = os.environ["MYSQL_USER"]
c = pymysql.connect(host="127.0.0.1", port=3308, user="root", password=os.environ["MYSQL_ROOT_PASSWORD"])
with c.cursor() as cur:
    cur.execute("CREATE DATABASE IF NOT EXISTS `" + db + "` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
    cur.execute("GRANT ALL PRIVILEGES ON `" + db + "`.* TO %s@'%%'", (user,))
    cur.execute("FLUSH PRIVILEGES")
c.commit()
c.close()
print("demo database ready:", db)
'@

if ($Reset) {
  Write-Host 'Reset requested: dropping the demo database and clearing the demo ES index.' -ForegroundColor Yellow
  & $Python $dropScriptPath
  if ($LASTEXITCODE -ne 0) { Fail 'reset database' 'drop failed.' 'Check MySQL root credentials in demo.env.' }
  try { Invoke-RestMethod -Method Delete -Uri "http://127.0.0.1:9200/$($envMap['ELASTICSEARCH_INDEX_NAME'])" -ErrorAction SilentlyContinue | Out-Null } catch {}
}

& $Python $createScriptPath
if ($LASTEXITCODE -ne 0) { Fail 'create/grant demo database' 'database create or GRANT failed.' 'Check MySQL root credentials and port 3308 in demo.env.' }

$env:DATABASE_URL = $DatabaseUrl
Push-Location $BackendDir
try {
  & $Python -m alembic upgrade head
  if ($LASTEXITCODE -ne 0) { Fail 'alembic upgrade head' 'migration failed.' "cd `"$BackendDir`"; `"$Python`" -m alembic upgrade head" }
}
finally { Pop-Location }

# ── 6. Providers (deterministic stub by default) ────────────────────────────
Write-Step '5/8 starting model providers'
$useReal = $env:DEMO_USE_REAL_LLM -eq '1'
if ($useReal) {
  if ([string]::IsNullOrWhiteSpace($env:DEEPSEEK_API_KEY) -or [string]::IsNullOrWhiteSpace($env:EMBEDDING_API_KEY)) {
    Fail 'real LLM mode' 'DEMO_USE_REAL_LLM=1 requires DEEPSEEK_API_KEY and EMBEDDING_API_KEY.' 'Unset DEMO_USE_REAL_LLM to use the offline deterministic stub.'
  }
  $env:DEEPSEEK_API_URL = if ($env:DEEPSEEK_API_URL) { $env:DEEPSEEK_API_URL } else { 'https://api.deepseek.com' }
  $env:EMBEDDING_API_URL = $env:EMBEDDING_API_URL
  $env:EMBEDDING_MODEL = if ($env:EMBEDDING_MODEL) { $env:EMBEDDING_MODEL } else { 'text-embedding-v3' }
  $env:VECTOR_DIMENSION = if ($env:VECTOR_DIMENSION) { $env:VECTOR_DIMENSION } else { '1024' }
}
else {
  $stubLog = Join-Path $Scratch 'fake-llm.log'
  $stub = Start-Process -FilePath $Python -ArgumentList @('-u', (Join-Path $RepoRoot 'scripts\e2e\fake_llm_server.py'), '--port', "$LlmPort") -RedirectStandardOutput $stubLog -RedirectStandardError (Join-Path $Scratch 'fake-llm.err.log') -PassThru -WindowStyle Hidden
  if (-not $stub) { Fail 'provider stub' 'failed to start the deterministic provider stub.' 'Check Python path and scripts/e2e/fake_llm_server.py.' }
  $env:DEEPSEEK_API_KEY = 'demo-fake-key'
  $env:DEEPSEEK_API_URL = "http://127.0.0.1:$LlmPort/v1"
  $env:DEEPSEEK_MODEL = 'fake-chat'
  $env:EMBEDDING_API_KEY = 'demo-fake-key'
  $env:EMBEDDING_API_URL = "http://127.0.0.1:$LlmPort/v1"
  $env:EMBEDDING_MODEL = 'hash-embed-v1'
  $env:VECTOR_DIMENSION = '64'
  Write-Host "Deterministic provider stub started on 127.0.0.1:$LlmPort (offline-safe)"
}

# ── 7. Backend + worker ─────────────────────────────────────────────────────
Write-Step '6/8 starting backend and worker'
$env:SECRET_KEY = $envMap['SECRET_KEY']
$env:JWT_SECRET_KEY = $envMap['JWT_SECRET_KEY']
$env:REDIS_HOST = '127.0.0.1'
$env:REDIS_PORT = '6390'
$env:REDIS_PASSWORD = $envMap['REDIS_PASSWORD']
$env:ELASTICSEARCH_HOSTS = "[`"http://127.0.0.1:9200`"]"
$env:ELASTICSEARCH_INDEX_NAME = $envMap['ELASTICSEARCH_INDEX_NAME']
$env:MINIO_ENDPOINT = '127.0.0.1:9000'
$env:MINIO_ACCESS_KEY = $envMap['MINIO_ACCESS_KEY']
$env:MINIO_SECRET_KEY = $envMap['MINIO_SECRET_KEY']
$env:MINIO_BUCKET_NAME = $envMap['MINIO_BUCKET_NAME']
$env:MINIO_SECURE = 'false'
$env:KAFKA_BOOTSTRAP_SERVERS = '127.0.0.1:9092'
$env:ENABLE_RATE_LIMIT = 'false'
$env:ENABLE_MONITORING = 'false'
$env:ENABLE_SCHEDULER = 'false'
$env:ENABLE_DEMO_ACCOUNT = 'false'
$env:SCHEMA_GUARD = 'true'
$env:AUTO_MIGRATE = 'false'
$env:SANDBOX_MODE = 'ast'
$env:CHAT_DEEP_ANALYSIS_GUARD = 'false'
$env:LLM_CALL_LOG_ENABLED = 'true'
$env:LLM_CALL_LOG_FILE = Join-Path $Scratch 'llm_calls.jsonl'
$env:DEMO_PASSWORD = $envMap['DEMO_PASSWORD']
$env:DEMO_USERNAME = $envMap['DEMO_USERNAME']
$env:USE_TORCH = '0'
$env:USE_TF = '0'

$backendOut = Join-Path $Scratch 'backend.log'
$backendErr = Join-Path $Scratch 'backend.err.log'
$backend = Start-Process -FilePath $Python -ArgumentList @('-u', '-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', "$BackendPort") -WorkingDirectory $BackendDir -RedirectStandardOutput $backendOut -RedirectStandardError $backendErr -PassThru -WindowStyle Hidden
if (-not $backend) { Fail 'backend' 'failed to start uvicorn.' "Check Python path and run manually from $BackendDir." }
Write-Host "Backend PID $($backend.Id); log: $backendOut"

$deadline = (Get-Date).AddMinutes(3)
$health = $null
do {
  try { $health = Invoke-RestMethod -Uri "http://127.0.0.1:$BackendPort/health" -TimeoutSec 5 } catch { $health = $null }
  if (-not $health) { Start-Sleep -Seconds 3 }
} while (-not $health -and (Get-Date) -lt $deadline)
if (-not $health) {
  Fail 'backend /health' "backend did not become ready; see $backendErr" 'Check DB/Redis/ES/MinIO settings and the backend log.'
}

$workerOut = Join-Path $Scratch 'worker.log'
$workerErr = Join-Path $Scratch 'worker.err.log'
$worker = Start-Process -FilePath $Python -ArgumentList @('-u', 'start_worker.py') -WorkingDirectory $BackendDir -RedirectStandardOutput $workerOut -RedirectStandardError $workerErr -PassThru -WindowStyle Hidden
if (-not $worker) { Fail 'worker' 'failed to start start_worker.py.' "Check Kafka/Broker settings and $workerErr." }
Write-Host "Worker PID $($worker.Id); log: $workerOut"

# ── 8. Seed ─────────────────────────────────────────────────────────────────
$seedMarker = Join-Path $Scratch 'seeded.ok'
if (-not $SkipSeed -and ((-not (Test-Path $seedMarker)) -or $Reset -or $ForceSeed)) {
  Write-Step '7/8 seeding demo org/account/contract case (real API + worker)'
  Push-Location $BackendDir
  try {
    & $Python (Join-Path $RepoRoot 'deploy\demo\seed_demo.py') --base-url "http://127.0.0.1:$BackendPort"
    if ($LASTEXITCODE -ne 0) {
      Fail 'demo seed' 'seed_demo.py failed (see output above).' "Check worker.log, /health knowledge_base, and rerun with -ForceSeed."
    }
  }
  finally { Pop-Location }
  # Mark seed success before health checks: a later health failure should not
  # cause the next run to duplicate demo documents/case.
  Set-Content -Path $seedMarker -Value (Get-Date).ToString('o') -Encoding UTF8
}
elseif ($SkipSeed) {
  Write-Host 'Seed skipped (-SkipSeed).'
}
else {
  Write-Host 'Seed marker present; skipping seed (use -ForceSeed to re-run).'
}

# ── 9. Frontend ─────────────────────────────────────────────────────────────
Write-Step '8/8 starting frontend'
if (-not (Test-Path (Join-Path $FrontendDir 'node_modules'))) {
  Write-Host 'frontend/node_modules missing; running npm ci (first run only)...'
  Push-Location $FrontendDir
  try {
    & npm.cmd ci
    if ($LASTEXITCODE -ne 0) { Fail 'npm ci' 'frontend dependency install failed.' "cd `"$FrontendDir`"; npm ci" }
  }
  finally { Pop-Location }
}
$demoAccounts = @(@{ label = '演示账号'; username = $envMap['DEMO_USERNAME']; password = $envMap['DEMO_PASSWORD']; description = '离线演示账号（本地生成）' }) | ConvertTo-Json -Compress
# Use a dedicated generated mode file instead of touching a user's .env.local.
$demoFrontendEnv = Join-Path $FrontendDir '.env.demo.local'
$frontendEnvLines = @(
  '# Generated by scripts/demo-up.ps1; local only, never commit',
  'VITE_DEMO_MODE=true',
  "VITE_DEMO_ACCOUNTS=$demoAccounts"
)
Set-Content -Path $demoFrontendEnv -Value $frontendEnvLines -Encoding UTF8
$frontendOut = Join-Path $Scratch 'frontend.log'
$frontendErr = Join-Path $Scratch 'frontend.err.log'
$frontend = Start-Process -FilePath 'cmd.exe' -ArgumentList @('/c', "npm run dev -- --mode demo --host 127.0.0.1 --port $FrontendPort --strictPort") -WorkingDirectory $FrontendDir -RedirectStandardOutput $frontendOut -RedirectStandardError $frontendErr -PassThru -WindowStyle Hidden
if (-not $frontend) { Fail 'frontend' 'failed to start npm dev server.' "Check Node/npm and $frontendErr." }
Write-Host "Frontend PID $($frontend.Id); log: $frontendOut"

$deadline = (Get-Date).AddMinutes(3)
$frontReady = $false
do {
  try {
    $resp = Invoke-WebRequest -Uri "http://127.0.0.1:$FrontendPort/" -TimeoutSec 5 -UseBasicParsing
    if ($resp.StatusCode -eq 200) { $frontReady = $true }
  } catch { Start-Sleep -Seconds 2 }
} while (-not $frontReady -and (Get-Date) -lt $deadline)
if (-not $frontReady) {
  Fail 'frontend dev server' "frontend did not respond on $FrontendPort; see $frontendErr" 'Check Node version and vite output; free port 5180.'
}

# ── 10. Health checks ───────────────────────────────────────────────────────
Write-Step 'running end-to-end health checks'
$healthArgs = @(
  '--base-url', "http://127.0.0.1:$BackendPort",
  '--database-url', $DatabaseUrl,
  '--redis-host', '127.0.0.1',
  '--redis-port', '6390',
  '--es-url', 'http://127.0.0.1:9200',
  '--minio-endpoint', '127.0.0.1:9000',
  '--minio-access-key', $envMap['MINIO_ACCESS_KEY'],
  '--minio-secret-key', $envMap['MINIO_SECRET_KEY'],
  '--minio-bucket', $envMap['MINIO_BUCKET_NAME'],
  '--demo-username', $envMap['DEMO_USERNAME'],
  '--demo-password', $envMap['DEMO_PASSWORD'],
  '--alembic-dir', (Join-Path $BackendDir 'alembic\versions')
)
if ($envMap['REDIS_PASSWORD']) {
  $healthArgs += @('--redis-password', $envMap['REDIS_PASSWORD'])
}
& $Python (Join-Path $RepoRoot 'scripts\demo_health_check.py') @healthArgs
if ($LASTEXITCODE -ne 0) {
  Fail 'demo health checks' 'one or more checks failed (see [FAIL] above).' 'Fix the reported step and re-run scripts/demo-up.ps1.'
}

$state = @{
  backend_pid = $backend.Id
  worker_pid = $worker.Id
  frontend_pid = $frontend.Id
  stub_pid = if ($stub) { $stub.Id } else { $null }
  frontend_port = $FrontendPort
  backend_port = $BackendPort
  demo_username = $envMap['DEMO_USERNAME']
  env_file = $EnvFile
  started_at = (Get-Date).ToString('o')
}
$state | ConvertTo-Json | Set-Content -Path $StateFile -Encoding UTF8

Write-Host ""
Write-Host "DocMind demo is ready." -ForegroundColor Green
Write-Host "  Frontend: http://127.0.0.1:$FrontendPort"
Write-Host "  Backend:  http://127.0.0.1:$BackendPort/health"
Write-Host "  Account:  $($envMap['DEMO_USERNAME'])  (password in $EnvFile)"
Write-Host "  Stop:     powershell -ExecutionPolicy Bypass -File scripts/demo-down.ps1"
Write-Host "  Reset:    run demo-up.ps1 -Reset (drops the demo DB and clears the demo index)"
if (-not $NoBrowser) { Start-Process "http://127.0.0.1:$FrontendPort" | Out-Null }
exit 0
