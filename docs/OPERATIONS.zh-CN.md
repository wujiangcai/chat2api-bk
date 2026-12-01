# 部署与运维手册

本手册面向单机生产部署。完整 Compose 模板位于 [`deploy/production`](../deploy/production/README.md)，包含 PostgreSQL、Redis、MinIO、API 与 Caddy。

## 1. 上线架构

```text
客户端 / 管理后台
       │ HTTPS
     Caddy
       │
  FastAPI + 静态 Web
   ├─ PostgreSQL：账号、用户、订单、任务、审计
   ├─ Redis：图片任务队列、分布式锁、集中限流
   ├─ MinIO/S3/R2：生成图片和工单附件
   └─ ChatGPT Web：图片生成上游（按全局代理出站）
```

生产环境不要使用 JSON 存储、内存队列或内存限流。Compose 模板已固定 PostgreSQL 与 Redis，并提供健康检查、迁移、备份和上线预检。

## 2. 最短上线流程

```bash
git clone https://github.com/wujiangcai/chat2api-bk.git
cd chat2api-bk/deploy/production
cp .env.production.example .env.production
# 编辑 .env.production，替换所有密码、域名、密钥和对象存储参数
docker compose --env-file .env.production config >/dev/null
docker compose --env-file .env.production up -d --build
docker compose --env-file .env.production exec api sh -lc \
  'python scripts/migrate_database.py --database-url "$DATABASE_URL"'
docker compose --env-file .env.production exec api sh -lc \
  'python scripts/check_production_ready.py'
```

正式开放前执行严格远程验收：

```bash
python ../../scripts/verify_production_deployment.py \
  --base-url https://img.example.com \
  --admin-key '<admin-key>' \
  --image-job \
  --strict-launch \
  --output launch-evidence.json \
  --upload-evidence
```

## 3. 上游账号和代理

1. 登录管理后台。
2. 在设置页配置全局代理，支持 HTTP、HTTPS、SOCKS5、SOCKS5H。
3. 在账号池导入 `access_token`、本地 CPA JSON、远程 CPA 或 `sub2api` 账号。
4. 批量刷新账号，确认状态、账号类型和图片额度正常。
5. 先以单张 `gpt-image-2` 请求做真实冒烟，再开放异步任务。

容器中的 `127.0.0.1` 指向容器自身。如果代理运行在宿主机，应使用 Docker 网桥可达地址、`host.docker.internal`（平台支持时），或把代理放进同一 Compose 网络。代理出口应能同时访问 `chatgpt.com`、OpenAI 静态资源和图片资产地址。

检查代理连通性：

```bash
curl -x http://proxy-host:7897 -I https://chatgpt.com/
docker compose --env-file deploy/production/.env.production exec api \
  python -c "import socket; print(socket.getaddrinfo('chatgpt.com', 443))"
```

## 4. 图片任务关键参数

| 参数 | 建议值 | 说明 |
|---|---:|---|
| `IMAGE_JOB_QUEUE_BACKEND` | `redis` | 多实例共享队列 |
| `IMAGE_JOB_MAX_ATTEMPTS` | `3` | Worker 最大尝试次数 |
| `IMAGE_JOB_RETRY_DELAY_SECONDS` | `10` | 重试间隔 |
| `IMAGE_JOB_STALE_RUNNING_SECONDS` | `900` | 回收卡死任务 |
| `IMAGE_SSE_TIMEOUT_SECONDS` | `180` | ChatGPT Web SSE 总等待上限 |
| `image_job_worker_count`（设置页） | `3` | 同时画几张图，1–8，保存立即生效。1GB 内存建议 2–3；2 核 4GB 建议 3–4 |

**并发怎么定**：这是**队列级**并发，决定同时有多少个生图任务在跑。客户端一次提交的张数超过它，多出来的就在 `queued` 等待（`GET /v1/tasks/{id}` 可看到排队状态），不是卡死。

判断依据：

- 账号池规模：可用账号数应 ≥ 并发数 × 2，否则容易出现"无可用账号"等待；
- 上游限流：并发拉高后若 `限流` 状态账号变多，就该回调；
- 机器规格：2 核 3.6GB 实测 3 路稳定（单请求内存峰值约 120–200MB）。

**回传原图重试的代价**：命中回传保护时，同一张图会多跑一次生成，耗时约翻倍。这属于上游行为，不是配置问题；调低并发并不能减少它，只能通过换提示词（要求明确改动）降低触发概率。

`IMAGE_SSE_TIMEOUT_SECONDS` 防止上游建立连接后一直不返回 SSE 事件。弱网络可提高至 `240` 或 `300`；不建议设得无限大。超时会中止流并让任务进入既有失败/重试路径。

域名走 Cloudflare 时，**不要**让客户端同步等待 `/v1/images/edits` 出图。免费套餐 origin 超时约 100 秒，超时返回 524，但 worker 仍可能把图画完并写入资产库。下游应使用 `async=true` 或 `Prefer: respond-async` 立即拿到 `task_id`，再轮询 `GET /v1/tasks/{task_id}`。协议见 [`ASYNC-IMAGE-TASKS.md`](ASYNC-IMAGE-TASKS.md)。

图生图结果里不要把参考图 `file_id` 当成生成图；`openai_backend_api` 会过滤上传垫图的 file id，避免把原图当结果返回。

账号连续失败达到 `auto_disable_consecutive_fail`（默认 5）会把该号标为调度禁用，**不会改 `status`**。号池页用「禁用账户」卡片、行内解锁按钮和「一键恢复禁用账号」管理。自动禁用不会关掉最后一个仍可用的号，避免网关抖动把整池打挂。

生成图缓存在 `data/images` 与 `data/assets`。设置里的「图片自动清理」天数对两处都生效；图片管理页可看占用、单张/批量删除、按保留天数清理或清空缓存。

## 5. 测试门禁

后端：

```bash
python -m unittest discover -v
```

不要使用 `-s test`，否则 Python 可能把 `test/utils.py` 当作顶层 `utils`，遮蔽项目的 `utils` 包。

前端：

```bash
cd web
npm ci
npx eslint .
npx tsc --noEmit
npm run build
```

Compose 配置：

```bash
docker compose --env-file deploy/production/.env.production config >/dev/null
```

## 6. 监控与告警

至少监控：

- `/health/live`、`/health/ready`
- 图片任务成功率、队列积压、dead-letter、运行超时
- 上游账号可用数、失败次数、剩余额度
- PostgreSQL/Redis/对象存储连通性
- 磁盘剩余、备份年龄、对象存储容量
- 邮件投递失败、支付 webhook 失败、客服 SLA 逾期

Prometheus 格式指标：

```bash
curl -H 'Authorization: Bearer <admin-key>' \
  'https://img.example.com/api/admin/metrics?format=prometheus'
```

## 7. 备份与恢复演练

```bash
docker compose --env-file .env.production exec api sh -lc \
  'python scripts/backup_data.py create --database-url "$DATABASE_URL" --json'
docker compose --env-file .env.production exec api sh -lc \
  'python scripts/backup_data.py verify /app/data/backups/<backup>.zip --json'
```

每日备份，复制到异机或独立存储桶；每月至少做一次临时环境恢复演练。备份需覆盖数据库、对象存储清单、关键配置和迁移版本，但不要把明文管理员密钥写进日志或 Git。

## 8. 升级与回滚

升级前：

```bash
git fetch --all --prune
git log --oneline HEAD..origin/main
# 先完成备份和 verify
git pull --ff-only
docker compose --env-file .env.production build --pull api
docker compose --env-file .env.production run --rm api \
  python scripts/migrate_database.py --database-url "$DATABASE_URL"
docker compose --env-file .env.production up -d
```

随后检查健康、迁移状态、管理端和一笔真实图片任务。回滚应用时 checkout 到已知稳定提交并重新构建；数据库发生不兼容迁移时按备份恢复，不要只回滚容器镜像。

### 8.1 当前生产机（裸机 + systemd，非 Docker）

`47.85.43.14` 上的 `/opt/chatgpt2api-bk` 是**裸机部署**，不是 git 仓库，也没有跑 Docker：

- 进程：`/opt/chatgpt2api-bk/.venv/bin/uvicorn main:app --host 0.0.0.0 --port 8001`
- 服务：`systemctl restart chatgpt2api`
- 不纳入版本控制的运行时资产：`data/`（账号池、任务、图片）、`config.json`（含 `auth-key`）、`.venv/`

> 该目录的 `web/` 源码与仓库主分支存在历史漂移，**不要**用整仓覆盖的方式部署，只同步后端目录。

手工应急部署（只拷贝改动文件）：

```bash
# 本地
git show HEAD:services/chatgpt_service.py > /tmp/svc.py
scp /tmp/svc.py root@47.85.43.14:/tmp/svc.py
# 服务器
ssh root@47.85.43.14 '
  cd /opt/chatgpt2api-bk &&
  cp services/chatgpt_service.py services/chatgpt_service.py.bak_$(date +%Y%m%d_%H%M%S) &&
  install -m 644 /tmp/svc.py services/chatgpt_service.py &&
  systemctl restart chatgpt2api'
```

### 8.2 GitHub Actions 自动部署

流水线：`.github/workflows/deploy.yml`（只同步 `services/ api/ utils/ main.py requirements.txt`，不碰 `web/` 与运行时数据）。

启用步骤：

1. 仓库 **Settings → Secrets and variables → Actions → Secrets** 添加：

   | Secret | 说明 |
   |---|---|
   | `DEPLOY_SSH_HOST` | 服务器地址，如 `47.85.43.14` |
   | `DEPLOY_SSH_USER` | 部署用户，如 `root` |
   | `DEPLOY_SSH_PRIVATE_KEY` | 对应私钥全文（含 `BEGIN/END` 行） |
   | `DEPLOY_SSH_PORT` | 可选，默认 22 |

2. 同页 **Variables** 添加：

   | Variable | 默认 | 说明 |
   |---|---|---|
   | `ENABLE_AUTO_DEPLOY` | 未设置 | 设为 `true` 才允许 push 自动部署 |
   | `DEPLOY_TARGET_DIR` | `/opt/chatgpt2api-bk` | 部署目录 |
   | `DEPLOY_SERVICE_NAME` | `chatgpt2api` | systemd 服务名 |

3. 首次建议手动触发一次（Actions → Deploy Backend to Production → Run workflow），观察 `Sync backend files` 与 `Restart service and verify` 两步。

`ENABLE_AUTO_DEPLOY` 未设置时，push 触发的任务会直接跳过，不会产生失败记录；手动触发始终可用。

### 8.3 现有 Docker 发布流水线

`.github/workflows/docker-publish.yml` 在打 `v*` tag 时构建多架构镜像推送到 GHCR，**与当前裸机生产无关**，保留给容器化部署场景使用。

### 8.4 前端冻结策略（重要）

线上后台界面由 `/opt/chatgpt2api-bk/web_dist/` 提供（`api/support.py` 的 `WEB_DIST_DIR`），**不是** `web/out`、更不是 `web/`。

- `web_dist/` 被 `.gitignore` 忽略，**不在版本控制里**，是最容易被误删的资产
- 仓库 `web/` 与线上产物存在 100+ 文件差异，直接重新构建可能得到不一样的界面
- 因此当前策略是**前端冻结、只维护后端**；`deploy.yml` 也只同步后端目录

已做的保护（2026-12-01）：

- 服务器 `backups/web_dist_20261201_132943.tar.gz`（产物）与 `backups/web_src_20261201_132943.tar.gz`（源码）
- 本机 `Desktop/项目/归档/02-沉睡项目/_backups/chatgpt2api-web/` 同一份副本，SHA256 已校验一致

恢复步骤、已知反斜杠文件瑕疵、以及确实需要改前端时的完整流程，见 [`WEB-FROZEN.md`](WEB-FROZEN.md)。

## 9. 常见故障

- 图片请求一直运行：检查代理、上游账号和 `IMAGE_SSE_TIMEOUT_SECONDS`；查看 Worker 日志和 dead-letter。
- 全部账号不可用：批量刷新，检查 AT 是否过期、账号是否被自动禁用、代理出口是否变化。
- 资产 URL 404：检查 `OBJECT_STORAGE_PUBLIC_BASE_URL`、bucket 读权限、Caddy/对象存储域名。
- `/health/ready` unhealthy：按响应中的 PostgreSQL、Redis、对象存储或迁移项逐个修复。
- 多副本限流不一致：确认 `RATE_LIMIT_BACKEND=redis` 且所有实例使用同一 Redis。
- 容器连不上宿主机代理：不要使用容器内 `127.0.0.1`，改为宿主机可达地址。
