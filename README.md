# 社区车队车圈校正工位排程

梭湾社区车队四席自修车坊的纯后端工作流。进站时记录车圈横摆、跳动和张力离散度。旧工位表统一预留半小时，深圈换夹具时常超时，夹死的调辐帽又会拉高后续工单的平均估时。交给工位管理员一份按交车倒计时排序的台架分派和保守时长，单列超出历史测量范围的工单。

## 本机启动

```bash
cp .env.example .env
python3 -c 'import pathlib,secrets; p=pathlib.Path(".env"); s=p.read_text(); p.write_text(s.replace("replace-with-a-random-string-of-32-or-more-characters",secrets.token_hex(32))); p.chmod(0o600)'
docker compose up -d --build --wait
curl --fail http://127.0.0.1:18293/healthz
curl --fail http://127.0.0.1:18293/api/workflow
```

直接访问 API 使用端口 19293，通过网关使用 18293，PostgreSQL 映射至 17793。所有对外端口绑定到回环地址。`/openapi.json` 提供请求与响应结构。Redis、PostgreSQL、API、后台作业和 Nginx 网关各自带健康检查。

首次启动会按 `SEED_DEMO=true` 准备 `suowan-wheel-bench-W6.csv` 的合成观测及三种角色。可在容器里执行 `docker compose exec -T backend python -m scripts.seed_demo` 重跑装载。密码 `Local-bicycle-2026!` 仅供本地演示。非演示部署应设置独立的 `JWT_SECRET` 和 `POSTGRES_PASSWORD`，禁用 `SEED_DEMO`，并按部署环境配置 TLS。手工清理使用 `docker compose down`。只有明确要清除本地数据时才加 `-v`。

| 用户 | 角色权限 |
|---|---|
| analyst | 导入观测、提交计算、浏览并下载已发布产物 |
| reviewer | 审核门槛、记录最终结论、读取审计、下载已发布产物 |
| reader | 查看观测、运行摘要和已发布产物 |

## 按班次交接

1. 分析员在 08:30 从 `POST /api/auth/login` 获得令牌。
2. 值班员通过 `GET /api/wheel-truing-tickets` 定位 `suowan-wheel-bench-W6.csv`。自有批次通过 `POST /api/wheel-truing-tickets` 以名称和 JSON 行导入。
3. 通过 `POST /api/runs` 提交 `dataset_id` 及可选 `parameters`。重复请求复用 `Idempotency-Key`。
4. 运行从 `queued` 进入 `running`，最终保存 `succeeded` 或 `failed`。使用 `GET /api/runs/{id}` 获取结果。该结果的 `handoff.review_ids` 列出待复核项。
5. 审核员检查 多元 Theil–Sen 稳健回归 指标 `holdout_bench_mae_min`。门槛为 ≤ 8，低质量输出只能拒绝。
6. 审核员向 `PUT /api/runs/{id}/review` 写入 `approve` 或 `reject` 及说明。
7. 下游从 `GET /api/runs/{id}/release` 取带输入 SHA-256 的发布清单，并从同前缀的 `release.csv` 获取观测级或特征级交付。

登录请求样例

```bash
curl --fail http://127.0.0.1:18293/api/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"analyst","password":"Local-bicycle-2026!"}'
```

后续请求需提供 `Authorization: Bearer <access_token>`。读接口使用 `limit`、`offset` 分页。数据名称在同一工程内唯一，重复上传相同内容返回同一批次 ID。

## 容量约束交接

审批通过后，`GET /api/runs/{id}/release/wheel-bench-reservations?capacity=5` 生成本班次计划。
容量接受 0–500 的整数。容量为 0 时交接项为空，同时保留本批的需求摘要。下游可用返回的输入 SHA-256 定位源批次。

### 校正台架排程

分析员在开门前用 `suowan-wheel-bench-W6.csv` 汇总已完工车圈工时和候排工单。横摆、跳动以毫米记录，张力变异记录为百分比，深圈由入站员标记。候排工单的 `observed=0`，工时填零。少于 30 个正工时完工样本、用于拟合的测量中不足两项有变化或者候排工时非零时，作业返回相应的输入错误。

Theil–Sen 在训练集标准化测量后，从至多 1,500 个确定性子样本拟合线性回归，取系数空间中位数。冻结 25% 的完工记录评估平均绝对误差。全部完工数据用于候排估时。台架预留按留出组有符号残差（实绩减估计）的设定分位数加上工时余量，再按 5 分钟向上取整。测量落在训练范围外的工单移交实测，并保留它的估时供对照。

审批发布后，工位管理员输入可预约的车圈件数 `capacity`，按交车倒计时、预留分钟数、工单 ID 依次切分候排工单，返回每种台架的预约量、累计台架分钟、溢出数量和进站复测编号。默认演示包含 150 个实绩和 30 个候排工单，候排横摆大于既有范围的两项应进复测清单。用 `capacity=0` 检查清单为空且保留复测编号。

## 观测与算法

每行均需提供批次内唯一的 `id`。范围、参数默认值和错误由 `/api/workflow` 与 API 共同约束。

| 字段 | 输入范围 |
|---|---|
| `lateral_mm` | 0–12 |
| `radial_mm` | 0–12 |
| `tension_cv_pct` | 0–100 |
| `deep_rim` | 0–1 |
| `due_hours` | 0–96 |
| `bench_minutes` | 0–180 |
| `observed` | 0–1 |

调优字段为 `prediction_quantile`。可查阅 `backend/src/domain/algorithm.py` 中的拟合、指标和导出字段。`fixture.py` 固定模拟数据随机种子，作业保存输入哈希及算法参数。演示数据用于验证代码和交接流程，门槛为该模拟团队的验收设置。

## 源码

- `backend/src/domain/` 定义观测、算法、复核门槛和样本。
- `backend/src/routes/`、`schemas/`、`services/`、`models/` 分别处理 HTTP、数据结构、业务和查询。
- `backend/src/worker.py` 执行后台任务。PostgreSQL 保存队列和领取租约，Redis 加速唤醒并执行请求配额。
- `backend/migrations/` 保存数据库约束。角色、作业状态及审核枚举同时见 `backend/src/enums.py`。

本地开发可在宿主机运行 Python 3.11。安装 `backend/requirements.txt` 并设置 `DATABASE_URL`、`REDIS_URL`、`JWT_SECRET` 后，在 `backend/` 执行 `uvicorn src.app:app` 及 `python -m src.worker`。也可以直接通过 Compose 验证完整工作流。

License: MIT
