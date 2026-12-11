#!/usr/bin/env bash
# One-click DocMind local demo stack (Linux / macOS / WSL bash).
#
# Mirrors scripts/demo-up.ps1: checks Docker, starts infra, migrates, seeds a
# demo org/account/contract case through the real API, starts backend 8010 and
# frontend 5180, then runs end-to-end health checks.
#
# Secrets stay in .scratch/demo-local/demo.env (never committed).
# Usage:
#   ./scripts/demo-up.sh [--reset] [--skip-seed] [--force-seed] [--no-browser]
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BACKEND_DIR="$REPO_ROOT/backend"
FRONTEND_DIR="$REPO_ROOT/frontend"
SCRATCH="$REPO_ROOT/.scratch/demo-local"
ENV_FILE="$SCRATCH/demo.env"
STATE_FILE="$SCRATCH/state.json"
BACKEND_PORT="${BACKEND_PORT:-8010}"
FRONTEND_PORT="${FRONTEND_PORT:-5180}"
LLM_PORT="${LLM_PORT:-8011}"
RESET=0
SKIP_SEED=0
FORCE_SEED=0
SKIP_INFRA=0
NO_BROWSER=0
for arg in "$@"; do
  case "$arg" in
    --reset) RESET=1 ;;
    --skip-seed) SKIP_SEED=1 ;;
    --force-seed) FORCE_SEED=1 ;;
    --skip-infra) SKIP_INFRA=1 ;;
    --no-browser) NO_BROWSER=1 ;;
    *) echo "Unknown argument: $arg" >&2; exit 2 ;;
  esac
done

mkdir -p "$SCRATCH"
export PYTHONIOENCODING=utf-8

step() { printf '\n==> %s\n' "$1"; }
fail() {
  printf '\n[FAIL] %s\n       %s\n       fix: %s\n' "$1" "$2" "$3" >&2
  exit 1
}
rand_hex() {
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex "$1"
  else
    python3 -c "import secrets;print(secrets.token_hex($1))"
  fi
}

step "0/8 checking Docker engine"
docker info --format '{{.ServerVersion}}' >/dev/null 2>&1 || fail \
  "Docker engine" "docker info failed." "Start Docker Desktop/dockerd and re-run."
echo "Docker engine ready: $(docker info --format '{{.ServerVersion}}')"

step "1/8 checking Python and Node"
PYTHON="${DEMO_PYTHON:-}"
if [[ -z "$PYTHON" ]]; then
  if command -v python3 >/dev/null 2>&1; then PYTHON=python3
  elif command -v python >/dev/null 2>&1; then PYTHON=python
  else fail "Python" "python is not on PATH." "Install Python 3.11/3.12 or set DEMO_PYTHON."
  fi
fi
"$PYTHON" -c 'import fastapi, uvicorn, sqlalchemy, aiomysql, pymysql, redis, minio, requests' 2>/dev/null || fail \
  "Python dependencies" "backend runtime packages are missing." \
  "cd \"$BACKEND_DIR\" && \"$PYTHON\" -m pip install -r requirements.txt -r requirements-dev.txt"
command -v node >/dev/null 2>&1 || fail "Node.js" "node is not on PATH." "Install Node.js >= 22.22."
echo "Python: $PYTHON"
echo "Node:   $(node --version)"

step "2/8 preparing local demo environment (.scratch/demo-local/demo.env)"
if [[ ! -f "$ENV_FILE" ]]; then
  {
    echo "# DocMind demo local environment (generated; never commit)"
    echo "SECRET_KEY=$(rand_hex 32)"
    echo "JWT_SECRET_KEY=$(rand_hex 32)"
    echo "MYSQL_ROOT_PASSWORD=$(rand_hex 24)"
    echo "MYSQL_PASSWORD=$(rand_hex 24)"
    echo "MYSQL_DATABASE=docmind_demo"
    echo "MYSQL_USER=docmind"
    echo "REDIS_PASSWORD="
    echo "MINIO_ACCESS_KEY=docmind-demo-access"
    echo "MINIO_SECRET_KEY=$(rand_hex 24)"
    echo "MINIO_BUCKET_NAME=docmind-demo"
    echo "ELASTICSEARCH_INDEX_NAME=docmind_knowledge_demo"
    echo "GRAFANA_PASSWORD=$(rand_hex 12)"
    echo "DEMO_USERNAME=docmind_demo"
    echo "DEMO_PASSWORD=$(rand_hex 12)"
  } > "$ENV_FILE"
  chmod 600 "$ENV_FILE"
fi
set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a
echo "Demo env: $ENV_FILE"
echo "Demo account: $DEMO_USERNAME (password in the env file, not printed)"

DOCKER_ENV_FILE="$BACKEND_DIR/.env.docker"
if [[ ! -f "$DOCKER_ENV_FILE" ]]; then
  {
    echo "SECRET_KEY=$SECRET_KEY"
    echo "JWT_SECRET_KEY=$JWT_SECRET_KEY"
    echo "MYSQL_ROOT_PASSWORD=$MYSQL_ROOT_PASSWORD"
    echo "MYSQL_DATABASE=$MYSQL_DATABASE"
    echo "MYSQL_USER=$MYSQL_USER"
    echo "MYSQL_PASSWORD=$MYSQL_PASSWORD"
    echo "REDIS_PASSWORD=$REDIS_PASSWORD"
    echo "MINIO_ACCESS_KEY=$MINIO_ACCESS_KEY"
    echo "MINIO_SECRET_KEY=$MINIO_SECRET_KEY"
    echo "MINIO_BUCKET_NAME=$MINIO_BUCKET_NAME"
    echo "GRAFANA_PASSWORD=$GRAFANA_PASSWORD"
    echo "ENABLE_DEMO_ACCOUNT=false"
    echo "ENABLE_ENSURE_DEMO_ENDPOINT=false"
  } > "$DOCKER_ENV_FILE"
  chmod 600 "$DOCKER_ENV_FILE"
  echo "Created $DOCKER_ENV_FILE (gitignored; contains local secrets)"
else
  echo "Using existing $DOCKER_ENV_FILE (not modified)"
fi

DATABASE_URL="mysql+aiomysql://$MYSQL_USER:$MYSQL_PASSWORD@127.0.0.1:3308/$MYSQL_DATABASE"

step "3/8 starting MySQL / Redis / Elasticsearch / MinIO / Kafka"
if [[ "$SKIP_INFRA" == "1" ]]; then
  echo "Infrastructure start skipped (--skip-infra); assuming containers are already healthy."
else
  (cd "$BACKEND_DIR" && docker compose --env-file "$ENV_FILE" up -d mysql redis elasticsearch minio kafka zookeeper) || fail \
    "docker compose up" "compose failed." "Check ports 3308/6390/9200/9000/9092 and compose logs."
fi
echo "Waiting for MySQL / Redis / Elasticsearch health..."
for _ in $(seq 1 60); do
  states="$(docker inspect --format '{{.Name}}={{.State.Health.Status}}' docmind-mysql docmind-redis docmind-elasticsearch 2>/dev/null || true)"
  if grep -q 'docmind-mysql=healthy' <<<"$states" \
     && grep -q 'docmind-redis=healthy' <<<"$states" \
     && grep -q 'docmind-elasticsearch=healthy' <<<"$states"; then
    break
  fi
  sleep 3
done
if ! grep -q 'docmind-elasticsearch=healthy' <<<"${states:-}"; then
  fail "infrastructure health" "mysql/redis/elasticsearch did not become healthy." \
    "docker compose ps; docker compose logs mysql redis elasticsearch"
fi

step "4/8 creating demo database and applying migrations"
if [[ "$RESET" == "1" ]]; then
  echo "Reset requested: dropping the demo database and clearing the demo ES index."
  MYSQL_ROOT_PASSWORD="$MYSQL_ROOT_PASSWORD" MYSQL_DATABASE="$MYSQL_DATABASE" "$PYTHON" - <<'PY'
import os, pymysql
c = pymysql.connect(host="127.0.0.1", port=3308, user="root", password=os.environ["MYSQL_ROOT_PASSWORD"])
with c.cursor() as cur:
    cur.execute("DROP DATABASE IF EXISTS `" + os.environ["MYSQL_DATABASE"] + "`")
c.close()
PY
  curl -fsS -X DELETE "http://127.0.0.1:9200/$ELASTICSEARCH_INDEX_NAME" >/dev/null 2>&1 || true
fi
DB_HOST=127.0.0.1 DB_PORT=3308 DB_USER=root DB_PASSWORD="$MYSQL_ROOT_PASSWORD" DB_NAME="$MYSQL_DATABASE" "$PYTHON" "$BACKEND_DIR/create_db.py" \
  || fail "create database" "create_db.py failed." "Check MySQL root password and port 3308."
MYSQL_ROOT_PASSWORD="$MYSQL_ROOT_PASSWORD" MYSQL_DATABASE="$MYSQL_DATABASE" MYSQL_USER="$MYSQL_USER" "$PYTHON" - <<'PY' \
  || fail "grant demo database" "GRANT failed." "Check MySQL root credentials in demo.env."
import os, pymysql
c = pymysql.connect(host="127.0.0.1", port=3308, user="root", password=os.environ["MYSQL_ROOT_PASSWORD"])
with c.cursor() as cur:
    db = os.environ["MYSQL_DATABASE"]
    user = os.environ["MYSQL_USER"]
    cur.execute("GRANT ALL PRIVILEGES ON `" + db + "`.* TO %s@'%%'", (user,))
    cur.execute("FLUSH PRIVILEGES")
c.close()
PY
export DATABASE_URL
(cd "$BACKEND_DIR" && "$PYTHON" -m alembic upgrade head) || fail \
  "alembic upgrade head" "migration failed." "cd \"$BACKEND_DIR\" && alembic upgrade head"

step "5/8 starting model providers"
export USE_TORCH=0 USE_TF=0
STUB_PID=""
if [[ "${DEMO_USE_REAL_LLM:-0}" == "1" ]]; then
  [[ -n "${DEEPSEEK_API_KEY:-}" && -n "${EMBEDDING_API_KEY:-}" ]] || fail \
    "real LLM mode" "DEMO_USE_REAL_LLM=1 requires DEEPSEEK_API_KEY and EMBEDDING_API_KEY." \
    "Unset DEMO_USE_REAL_LLM to use the offline stub."
else
  nohup "$PYTHON" -u "$REPO_ROOT/scripts/e2e/fake_llm_server.py" --port "$LLM_PORT" \
    > "$SCRATCH/fake-llm.log" 2>&1 &
  STUB_PID=$!
  export DEEPSEEK_API_KEY=demo-fake-key
  export DEEPSEEK_API_URL="http://127.0.0.1:$LLM_PORT/v1"
  export DEEPSEEK_MODEL=fake-chat
  export EMBEDDING_API_KEY=demo-fake-key
  export EMBEDDING_API_URL="http://127.0.0.1:$LLM_PORT/v1"
  export EMBEDDING_MODEL=hash-embed-v1
  export VECTOR_DIMENSION=64
  echo "Deterministic provider stub started on 127.0.0.1:$LLM_PORT (offline-safe)"
fi

step "6/8 starting backend and worker"
export REDIS_HOST=127.0.0.1 REDIS_PORT=6390 REDIS_PASSWORD="${REDIS_PASSWORD:-}"
export ELASTICSEARCH_HOSTS='["http://127.0.0.1:9200"]'
export ELASTICSEARCH_INDEX_NAME
export MINIO_ENDPOINT=127.0.0.1:9000 MINIO_ACCESS_KEY MINIO_SECRET_KEY MINIO_BUCKET_NAME MINIO_SECURE=false
export KAFKA_BOOTSTRAP_SERVERS=127.0.0.1:9092
export ENABLE_RATE_LIMIT=false ENABLE_MONITORING=false ENABLE_SCHEDULER=false
export ENABLE_DEMO_ACCOUNT=false SCHEMA_GUARD=true AUTO_MIGRATE=false SANDBOX_MODE=ast
export CHAT_DEEP_ANALYSIS_GUARD=false LLM_CALL_LOG_ENABLED=true
export LLM_CALL_LOG_FILE="$SCRATCH/llm_calls.jsonl"
export DEMO_USERNAME DEMO_PASSWORD
cd "$BACKEND_DIR"
nohup "$PYTHON" -u -m uvicorn app.main:app --host 127.0.0.1 --port "$BACKEND_PORT" \
  > "$SCRATCH/backend.log" 2> "$SCRATCH/backend.err.log" &
BACKEND_PID=$!
echo "Backend PID $BACKEND_PID; log: $SCRATCH/backend.log"
ready=0
for _ in $(seq 1 90); do
  if curl -fsS -m 3 "http://127.0.0.1:$BACKEND_PORT/health" >/dev/null 2>&1; then ready=1; break; fi
  sleep 2
done
[[ "$ready" == "1" ]] || fail "backend /health" "backend did not become ready; see $SCRATCH/backend.err.log" \
  "Check DB/Redis/ES/MinIO settings and the backend log."

nohup "$PYTHON" -u start_worker.py > "$SCRATCH/worker.log" 2> "$SCRATCH/worker.err.log" &
WORKER_PID=$!
echo "Worker PID $WORKER_PID; log: $SCRATCH/worker.log"
cd "$REPO_ROOT"

step "7/8 seeding demo org/account/contract case (real API + worker)"
SEED_MARKER="$SCRATCH/seeded.ok"
if [[ "$SKIP_SEED" == "1" ]]; then
  echo "Seed skipped (--skip-seed)."
elif [[ ! -f "$SEED_MARKER" || "$RESET" == "1" || "$FORCE_SEED" == "1" ]]; then
  "$PYTHON" "$REPO_ROOT/deploy/demo/seed_demo.py" --base-url "http://127.0.0.1:$BACKEND_PORT" \
    || fail "demo seed" "seed_demo.py failed (see output above)." \
       "Check worker.log and /health knowledge_base; re-run with --force-seed."
  # Mark seed success before health checks: a later health failure should not
  # cause the next run to duplicate demo documents/case.
  date -u +"%Y-%m-%dT%H:%M:%SZ" > "$SEED_MARKER"
else
  echo "Seed marker present; skipping seed (use --force-seed to re-run)."
fi

step "8/8 starting frontend"
if [[ ! -d "$FRONTEND_DIR/node_modules" ]]; then
  echo "frontend/node_modules missing; running npm ci (first run only)..."
  (cd "$FRONTEND_DIR" && npm ci) || fail "npm ci" "frontend dependency install failed." \
    "cd \"$FRONTEND_DIR\" && npm ci"
fi
DEMO_ACCOUNTS="$(printf '[{"label":"演示账号","username":"%s","password":"%s","description":"离线演示账号（本地生成）"}]' "$DEMO_USERNAME" "$DEMO_PASSWORD")"
cat > "$FRONTEND_DIR/.env.demo.local" <<EOF
# Generated by scripts/demo-up.sh; local only, never commit
VITE_DEMO_MODE=true
VITE_DEMO_ACCOUNTS=$DEMO_ACCOUNTS
EOF
nohup npm --prefix "$FRONTEND_DIR" run dev -- --mode demo --host 127.0.0.1 --port "$FRONTEND_PORT" --strictPort \
  > "$SCRATCH/frontend.log" 2> "$SCRATCH/frontend.err.log" &
FRONTEND_PID=$!
echo "Frontend PID $FRONTEND_PID; log: $SCRATCH/frontend.log"
ready=0
for _ in $(seq 1 90); do
  if curl -fsS -m 3 "http://127.0.0.1:$FRONTEND_PORT/" >/dev/null 2>&1; then ready=1; break; fi
  sleep 2
done
[[ "$ready" == "1" ]] || fail "frontend dev server" "frontend did not respond on $FRONTEND_PORT." \
  "Check Node version and $SCRATCH/frontend.err.log; free port $FRONTEND_PORT."

step "running end-to-end health checks"
"$PYTHON" "$REPO_ROOT/scripts/demo_health_check.py" \
  --base-url "http://127.0.0.1:$BACKEND_PORT" \
  --database-url "$DATABASE_URL" \
  --redis-host 127.0.0.1 --redis-port 6390 --redis-password "${REDIS_PASSWORD:-}" \
  --es-url http://127.0.0.1:9200 \
  --minio-endpoint 127.0.0.1:9000 \
  --minio-access-key "$MINIO_ACCESS_KEY" \
  --minio-secret-key "$MINIO_SECRET_KEY" \
  --minio-bucket "$MINIO_BUCKET_NAME" \
  --demo-username "$DEMO_USERNAME" \
  --demo-password "$DEMO_PASSWORD" \
  --alembic-dir "$BACKEND_DIR/alembic/versions" \
  || fail "demo health checks" "one or more checks failed (see [FAIL] above)." \
     "Fix the reported step and re-run scripts/demo-up.sh."

cat > "$STATE_FILE" <<EOF
{
  "backend_pid": $BACKEND_PID,
  "worker_pid": $WORKER_PID,
  "frontend_pid": $FRONTEND_PID,
  "stub_pid": "${STUB_PID:-}",
  "frontend_port": $FRONTEND_PORT,
  "backend_port": $BACKEND_PORT,
  "demo_username": "$DEMO_USERNAME",
  "env_file": "$ENV_FILE",
  "started_at": "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
}
EOF

printf '\nDocMind demo is ready.\n'
printf '  Frontend: http://127.0.0.1:%s\n' "$FRONTEND_PORT"
printf '  Backend:  http://127.0.0.1:%s/health\n' "$BACKEND_PORT"
printf '  Account:  %s  (password in %s)\n' "$DEMO_USERNAME" "$ENV_FILE"
printf '  Stop:     ./scripts/demo-down.sh\n'
printf '  Reset:    ./scripts/demo-up.sh --reset (drops the demo DB and clears the demo index)\n'
if [[ "$NO_BROWSER" != "1" ]]; then
  (command -v xdg-open >/dev/null 2>&1 && xdg-open "http://127.0.0.1:$FRONTEND_PORT" >/dev/null 2>&1 &) || true
fi
