# DocMind 本地演示环境（DEMO）

本文档对应 `scripts/demo-up.ps1`（Windows）与 `scripts/demo-up.sh`（Linux/macOS/WSL），
用于从干净 clone 一键起可重复的本地演示栈，并跑真实浏览器 E2E。

## 1. 一键启动

```powershell
# Windows（PowerShell 5.1+）
powershell -ExecutionPolicy Bypass -File scripts/demo-up.ps1
# 可选：-Reset 重建演示库/索引；-SkipSeed 跳过 seed；-ForceSeed 重新 seed；-NoBrowser
```

```bash
# Linux / macOS / WSL
./scripts/demo-up.sh
# 可选：--reset / --skip-seed / --force-seed / --no-browser
```

脚本按顺序执行并**在失败处停止**，打印失败步骤、原因和修复命令：

1. 检查 Docker 引擎；Windows 上若 Docker Desktop 不可用，会尝试 WSL 内的 `dockerd`（仓库 runbook 路径）。
2. 检查 Python 依赖与 Node.js。
3. 生成/复用 `.scratch/demo-local/demo.env`（本机密钥，不提交）；若 `backend/.env.docker` 不存在则生成（gitignored），已存在则**不覆盖**。
4. `docker compose up -d mysql redis elasticsearch minio kafka zookeeper`。
5. 创建 `docmind_demo` 库并 `alembic upgrade head`。
6. 启动模型提供方：默认启动确定性 OpenAI 兼容 stub（离线可用）；`DEMO_USE_REAL_LLM=1` 且提供 `DEEPSEEK_API_KEY` / `EMBEDDING_API_KEY` 时改用真实模型。
7. 启动后端 `127.0.0.1:8010` 与 worker。
8. 用真实 API seed：注册演示账号 → 上传 3 份合成采购文档 → 等 worker 索引 → 建合同核验案件。
9. 启动前端 `127.0.0.1:5180`（`--mode demo`，仅生成 `frontend/.env.demo.local`，不覆盖用户 `.env.local`）。
10. 运行 `scripts/demo_health_check.py`：`/health`、DB/Redis/ES/MinIO、迁移 head、演示登录、知识库列表、一次流式问答 + 引用。

## 2. 端口与地址

> 演示栈固定使用 **后端 8010 / 前端 5180**（以及 MySQL 3308 / Redis 6390 等），
> 与 README 中标准开发的 8000 / 5173 是两套独立端口，不要混用。

| 组件 | 地址 | 说明 |
|---|---|---|
| 前端 | http://127.0.0.1:5180 | Vite dev server（`--mode demo`） |
| 后端 | http://127.0.0.1:8010 | `/health`、`/readyz`、`/docs` |
| MySQL | 127.0.0.1:3308 | 库 `docmind_demo`（compose 用户 `docmind`） |
| Redis | 127.0.0.1:6390 | 无密码（compose 默认） |
| Elasticsearch | http://127.0.0.1:9200 | 索引 `docmind_knowledge_demo` |
| MinIO | http://127.0.0.1:9000 / 控制台 :9001 | bucket `docmind-demo` |
| Kafka | 127.0.0.1:9092 | worker 消费 `file-processing` |
| 确定性模型 stub | http://127.0.0.1:8011 | 仅离线模式，OpenAI 兼容 |

## 3. 演示账号

- 用户名：`docmind_demo`
- 密码：**不在仓库中**。查看 `.scratch/demo-local/demo.env` 的 `DEMO_PASSWORD`；脚本生成后不会回显。
- 登录页会显示「演示账号」一键登录按钮（前端 `VITE_DEMO_ACCOUNTS` 由本地 `.env.demo.local` 注入）。
- 需要重置账号密码：编辑 `demo.env` 后 `-Reset -ForceSeed` 重建（或删除该 env 文件让脚本重新生成）。

## 4. 重置数据

```powershell
powershell -ExecutionPolicy Bypass -File scripts/demo-up.ps1 -Reset -ForceSeed
```

`-Reset` 会显式：
- `DROP DATABASE docmind_demo` 并重新迁移；
- 删除 ES 索引 `docmind_knowledge_demo`；
- 重新 seed（旧 MinIO 对象可能残留，但新文档使用新对象名；如需彻底清空可重建 `minio-data` volume）。

不传 `-Reset` 时脚本不会删除任何数据；再次运行会复用已有演示数据（seed 标记 `.scratch/demo-local/seeded.ok`，`-ForceSeed` 可强制重建）。

## 5. 停止

```powershell
powershell -ExecutionPolicy Bypass -File scripts/demo-down.ps1   # 停后端/worker/前端/stub
```
```bash
./scripts/demo-down.sh
```
容器不会自动停止；需要时执行 `cd backend && docker compose stop`。**不要**在不了解后果时执行 `docker compose down -v`（会删除数据卷）。

## 6. 常见故障

| 现象 | 原因 / 修复 |
|---|---|
| `[FAIL] Docker engine` | Docker Desktop 未启动，或 WSL 内 dockerd 未运行。`wsl -d Ubuntu -u root -e bash -c "nohup dockerd >/var/log/dockerd.log 2>&1 &"`，再重跑。 |
| 端口被占用（3308/6390/9200/9000/9092/8010/5180） | 先停旧栈（`demo-down` + `docker compose stop`），或修改 compose/脚本端口并同步 env。 |
| `Python dependencies` 失败 | `cd backend && python -m pip install -r requirements.txt -r requirements-dev.txt`。 |
| `frontend/node_modules missing` / npm ci 失败 | 确认 Node >= 22.22；Node 22.13 需要 zlib shim（见 `frontend/playwright.config.ts` 与 E2E 文档）。 |
| `/health` 中 MySQL/Redis/ES/MinIO 不 healthy | `docker compose ps` 看容器；MySQL 首次初始化约 30–60s；ES 需要 yellow/green。 |
| 迁移 head 不一致 | `cd backend && alembic upgrade head`；`SCHEMA_GUARD=true` 时后端会拒绝带病启动。 |
| seed 超时/文档一直 pending | 确认 worker 进程在跑（`.scratch/demo-local/worker.log`）与 Kafka healthy；`KAFKA_BOOTSTRAP_SERVERS` 必须指向 9092。 |
| 聊天返回“LLM 未配置”/无引用 | 离线 stub 是否在 8011；`.scratch/demo-local/fake-llm.log`；worker 是否完成索引（`/health.knowledge_base`）。 |
| 429 配额 | 演示组织默认不限额；若手动设置过 `monthly_token_quota=0`，在组织设置中恢复。 |
| 前端页面样式不完整 | 确认 `npm ci` 完成且使用仓库内 Node 依赖；UnoCSS 配置缺失只影响开发期样式告警。 |

## 7. 真实浏览器 E2E（不是 mock）

```bash
# 需先有真实后端 8010 + 确定性 stub 8011 + MySQL/Redis/ES/MinIO
cd frontend
E2E_REAL_BASE_URL=http://127.0.0.1:5180 \
E2E_API_URL=http://127.0.0.1:8010 \
npm run e2e                     # 真实栈；调试用 npm run e2e:real:headed
# 纯前端 mock 冒烟：npm run e2e:smoke（或 npm run test:e2e）
```

- 用例位于 `frontend/e2e-real/`，覆盖：登录/自动恢复、知识库列表→文档详情/预览、聊天 SSE→引用→停止/中断、工作流模板→不重叠→保存/发布/回滚→执行版本、Agent Runs trace/成本/时间线、审批收件箱批准/拒绝、会话工作区上传/预览/删除、IM/MCP 设置可达、后端不可用/429/超大/坏文件等失败路径。
- 测试数据通过 `scripts/e2e/seed_e2e.py` 用真实 API 创建；独立 org/user/文档前缀；结束时 `--cleanup` 只在库名以 `_e2e` 结尾时清理，并清空专用 ES 索引。
- CI 的 `frontend-e2e-real` job 使用 MySQL/Redis/ES/MinIO service 容器；失败上传截图/video/trace，并计入 `CI Pass`（阻塞合并）。
- 现有 `frontend/playwright.config.ts` 的纯前端 mock 冒烟测试保持不变（`npm run test:e2e`）。

## 8. 本地密钥纪律

- 生成物只落在 `.scratch/demo-local/`、`backend/.env.docker`、`frontend/.env.demo.local`，均被 `.gitignore` 覆盖。
- 不要把 `demo.env`、`.env.docker`、`.env.demo.local` 或任何 `DEMO_PASSWORD` 粘进 issue/PR/截图。
- 真实模型密钥通过环境变量传入，不写入仓库；`DEMO_USE_REAL_LLM=1` 时脚本只读取当前 shell 的环境变量。
