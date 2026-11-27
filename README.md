# 随堂测错题补答 API（FastAPI + SQLite + Docker Compose）

随堂测收卷后发现一道单选题有误，老师让全班只补这一题。本服务覆盖：
老师录入逐题原分 → 同一题位反复发布新版本补题（各设题分/截止时间）→
学生领题（每次重新打乱选项、发领题号、顺序落库）→ 凭领题号交答并按当次顺序判分 →
查分（其余题保留原分，补题按现版计分；截止前“待补”，超时计零）。

- Swagger 文档：<http://localhost:8000/docs>
- 健康检查：<http://localhost:8000/health>

---

## 一、最快开始

### 方式 A：Docker Compose（推荐）

```bash
docker compose up --build
# 启动后打开 http://localhost:8000/docs
```

`docker-compose.yml` 把 SQLite 文件放在命名卷 `makeup-data`（容器内 `/data/makeup.db`），
容器重启/重建数据不丢；并通过 `MAKEUP_SEED_DEMO=1` 在首次启动时写入一个示例班：

- 学生 `S001 张三`、`S002 李四`、`S003 王五`、`S004 赵六`
- 5 道题，每题原满分 2 分，以及四人的逐题原分
- 第 3 题（`slot=3`）补题 **v1**：`list/dict/set/tuple`，正确项 tuple，题分 5，截止时间为启动后 3 小时

> 正式使用请把 compose 里的 `MAKEUP_SEED_DEMO` 改为 `"0"`。

### 方式 B：本地 Python 虚拟环境

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt

# 可选：带示例数据
export MAKEUP_SEED_DEMO=1
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

环境变量：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `MAKEUP_DB_PATH` | `./data/makeup.db` | SQLite 文件路径；Compose 中为 `/data/makeup.db` |
| `MAKEUP_SEED_DEMO` | `0` | 为 `1` 且库为空时写入示例班 |

---

## 二、在 /docs 上演示补答与查分（约 3 分钟）

示例数据已随 Compose/种子启动。打开 <http://localhost:8000/docs>，所有请求体都带示例，
点 **Try it out → Execute** 即可。

1. **看全班待补**：`GET /api/teacher/scores?slot=3`
   → `summary.pending_makeup = 4`，每个学生补题状态都是“待补”。

2. **学生领题**：`POST /api/makeup/claims`

   ```json
   { "student_id": "S001", "slot": 3 }
   ```

   返回新的 `claim_no`（如 `CLM-43809CF4C853`）和**本次**打乱后的 `A/B/C/D` 选项。
   多领几次会看到选项顺序变化。

3. **（老师核查当次正确字母）**：`GET /api/teacher/claims/{claim_no}`
   → 返回该领题号持久化的 `issued_options` 与 `correct_letter`。
   判分只认这个领题号对应的顺序，而不是选项文本的固定字母。

4. **交答**：`POST /api/makeup/submissions`

   ```json
   { "claim_no": "CLM-43809CF4C853", "letter": "B" }
   ```

   → `201`，返回对错、得分，以及 `correct_letter_for_that_claim`。
   - 同一学生同一版本再交：`409 ALREADY_SUBMITTED`，只保留首份；
   - 字母超出本次范围（如 4 个选项交 `E`）：`400 INVALID_LETTER`，**不写入、不占用**首份资格；
   - 换一个领题号再交同样 `409`（唯一性按 `(version_id, student_id)`，与领题号无关）。

5. **个人查分**：`GET /api/students/S001/score?slot=3`
   - `items[]`：第 1/2/4/5 题保留录入的原分并计入总分；
   - 第 3 题保留原始得分痕迹（`counted_in_total=false`），由 `makeup` 现版结果替换；
   - `other_questions_score` + 补题得分 = `total_score`。

6. **老师换题（发新版本）**：`POST /api/teacher/makeup-versions`

   ```json
   {
     "slot": 3,
     "stem": "哪个是内存数据库？",
     "options": ["Redis", "MySQL", "SQLite", "MongoDB"],
     "correct_index": 2,
     "score": 8.0,
     "deadline": "2026-11-27T18:00:00+08:00"
   }
   ```

   → 返回 `version: 2`。同一 `slot` 每 POST 一次就递增一个版本，题分、截止时间各自独立。

7. **旧版交答被退回**：仍用第 4 步的旧 `claim_no` 调 `POST /api/makeup/submissions`
   → `409 VERSION_SUPERSEDED`，并在 `detail.archived_answer` 里带回该生已留档的旧答。
   `GET /api/teacher/answers?slot=3` 仍可查到全部旧版作答。

8. **新版补答与查分**：重新 `POST /api/makeup/claims` → 交答 → 查分，补题按 v2 的 8 分计分。

9. **截止与计零**：再发一个 `deadline` 为当前时间 +10 秒的新版本，等待 10 秒后：
   - 截止前未答：`makeup.status = pending_makeup`、`status_label = 待补`、`earned_score = null`、`score_final = false`；
   - 截止后：`status = zero_after_deadline`、`earned_score = 0`、`final_score` 落定；
   - 截止后交答/领题：`409 DEADLINE_PASSED`。

---

## 三、API 一览

| 方法 & 路径 | 角色 | 说明 |
| --- | --- | --- |
| `GET /health` | 系统 | 健康检查 + SQLite 路径 |
| `PUT /api/teacher/original-scores` | 老师 | 一次录入题面满分与全班逐题原分（upsert） |
| `GET /api/teacher/original-scores` | 老师 | 查看逐题原分 |
| `POST /api/teacher/students` / `GET /api/teacher/students` | 老师 | 名册批量 upsert / 列表（领题也会自动建档） |
| `POST /api/teacher/makeup-versions` | 老师 | 发布补题新版本（同 slot 反复换题，单设题分/截止） |
| `GET /api/teacher/makeup-versions?slot=` | 老师 | 版本列表（含 `is_current`、`answer_count`） |
| `GET /api/teacher/makeup-versions/{id}` | 老师 | 版本详情（含规范选项 id、正确项） |
| `GET /api/teacher/claims/{claim_no}` | 老师 | 核查某次领题的持久化顺序与当次正确字母 |
| `GET /api/teacher/answers?slot=&version_id=` | 老师 | 全部作答留档（含已下线旧版） |
| `GET /api/teacher/scores?slot=` | 老师 | 全班查分表 + 待补/答对/答错/计零统计 |
| `POST /api/makeup/claims` | 学生 | 领题：打乱选项、生成领题号、顺序落库 |
| `POST /api/makeup/submissions` | 学生 | 凭领题号 + 字母交答，按当次顺序判分 |
| `GET /api/students/{sid}/score?slot=` | 学生 | 个人查分（原分保留 + 现版补题 + 状态） |
| `GET /api/students/{sid}/makeup-archive?slot=` | 学生 | 各版本领题/作答档案（含旧版） |

统一错误结构：`{"detail": {"code": "...", "message": "..."}}`，主要错误码：

- `CLAIM_NOT_FOUND` (404)：领题号不存在
- `INVALID_LETTER` (400)：字母不在当次发出的 A–X 范围内
- `ALREADY_SUBMITTED` (409)：本版已有首份有效答案
- `VERSION_SUPERSEDED` (409)：该版本已被新版替换，旧版提交退回
- `DEADLINE_PASSED` (409)：已过本版截止时间
- `STUDENT_NOT_FOUND` / `NO_MAKEUP_QUESTION` / `SLOT_REQUIRED` 等

---

## 四、需求 → 实现对照

| 题目要求 | 实现方式 |
| --- | --- |
| 老师录入逐题原分 | `PUT /api/teacher/original-scores`：`quiz_questions.full_score`（题面原满分）+ `original_scores.score`（每生每题原得分） |
| SQLite 保存原分、补题和作答 | 同一个 SQLite 文件，表 `quiz_questions / original_scores / makeup_versions / claims / answers / students` |
| 同一题位反复换题，每次新版本 | `makeup_versions(slot, version UNIQUE(slot,version))`，版本号自增，“现版”=`MAX(version)` |
| 单设题分和截止时间 | 每个版本行独立 `score`、`deadline` |
| 每次领题打乱选项、返回领题号 | `POST /api/makeup/claims` 用 `SystemRandom.shuffle`，生成 `CLM-xxxx` 领题号 |
| 按当次发出顺序判分，重启也一样 | 打乱后的选项 id 顺序存入 `claims.order_json`；交答时用它把字母映射回选项 id 再比对正确项。顺序在 SQLite，不在内存 |
| 每人每版只记截止前首份有效答案 | `answers` 上 `UNIQUE(version_id, student_id)` 兜底；仅“领题号有效 + 字母在当次范围内 + 未超截止”的提交才 INSERT；并发冲突也会转成 `ALREADY_SUBMITTED` |
| 新版生效后退回旧版提交 | 交答时校验该领题号的 `version_id` 是否仍是该 slot 的现版，否则 `409 VERSION_SUPERSEDED` |
| 换版与交答竞争时不漏退、不误收 | 交答的最终落库是一条带 `WHERE` 守卫的原子 `INSERT ... SELECT`：同语句内校验“该版本仍是现版 + 未过截止 + 本生本版无答案”。SQLite 单语句在写锁内原子求值，新版先提交则守卫失败、插入 0 行并返回 `409 VERSION_SUPERSEDED`（不新增记录）；旧答先落库则属换题前收下，正常留档。发版用 `BEGIN IMMEDIATE` 串行化版本号 |
| 全班/个人查分不串版、同一时刻判截止 | 整份查分在同一个 `BEGIN DEFERRED` 只读快照事务内完成（原分/现版/作答/旧答同源），且全程只取一次 `utcnow()` 透传给每个学生；WAL 下读不阻塞，查分期间换题/交答/录原分照常落库 |
| 高并发下连接不跨线程报错 | `get_conn()` 使用 `check_same_thread=False`（每请求独占连接、阶段串行，无并发共用），适配 FastAPI/AnyIO 在线程池不同工作线程执行依赖进入/端点/清理 |
| 已收旧答留档 | 换版不 UPDATE/DELETE 任何 `answers`；老师 `GET /api/teacher/answers`、师生档案接口均可查，退回响应也带回 `archived_answer` |
| 换题写入量与学生人数无关 | 换题只有一条 `INSERT INTO makeup_versions`（现版由最大版本号得出，无需批量改学生行）。E2E 用 46 名学生实测换版前后全表行数：仅 `makeup_versions +1` |
| 查分保留其余题原分 | 非补题位直接取 `original_scores.score` 并计入 `other_questions_score`；补题位原分仅留痕、不重复计入 |
| 补题按现版计分 | 查分只取当前 `MAX(version)` 对应的答案与该版 `score`；旧版答案进 `archived_makeup_answers`，不计入现版总分 |
| 截止前未答显示“待补” | `status=pending_makeup`、`status_label="待补"`、`earned_score=null`、`score_final=false` |
| 到点仍未答计零 | 按服务器当前时间与现版 `deadline` 动态判定 `zero_after_deadline`、`earned_score=0`，无需定时任务 |
| Docker Compose 启动 + /docs 演示 | `Dockerfile` + `docker-compose.yml`（命名卷持久化 `/data`、健康检查、8000 端口）；FastAPI 自带 `/docs` |

### 一个需要说明的语义取舍

规格同时要求“每人每**版**一份答案”“旧答留档”“补题按**现版**计分”。本实现据此把每个新版本视为
新一轮补答：查分只认真正的当前版本答案；只答过已下线旧版的学生，在新版下状态仍是“待补/计零”，
但其旧答完整保留在档案与老师留档接口中。如果业务上希望“旧版已答对就直接沿用、无需重做新版”，
只需调整 `build_score()` 中补题块的取数来源（改为该 slot 最新一份历史答案），存储层无需改动。

---

## 五、自动化实测

`scripts/run_e2e.py` 会启动**真实 uvicorn 子进程 + 临时 SQLite 文件**，跑完整业务闭环，
期间两次让进程真实退出并以同一个库文件重启，最后输出逐条 PASS/FAIL：

```bash
/home/node/venv-makeup/bin/python scripts/run_e2e.py
# 或任意已安装 fastapi/uvicorn 的 python：
python scripts/run_e2e.py
```

最近一次实测结果：**52 项检查全部通过**，覆盖：

- 原分批量录入与回查；
- 发版、领题打乱、顺序落库且多次领题出现不同排列/不同正确字母；
- 对/错判分、重复交答（同领题号 & 不同领题号）被拒且仅 1 行、越界字母不占首份资格；
- **第一次真实重启**后用重启前领题号交答，判分与落库顺序完全一致；
- 换 v2 后旧版提交 `VERSION_SUPERSEDED`（含旧答回带）、v1 的 4 份旧答留档、v2 按 8 分判分；
- 加到 46 名学生后换 v3，全表行数增量仅 `makeup_versions +1`；
- 截止前“待补”、截止后迟交/领题被拒、状态转计零、全班统计 `46 / 答对1 / 计零45`；
- **第二次真实重启**后分数、各版作答数（v1=4、v2=1、v3=1）、表行数、健康检查全部不变；
- `/docs` 与 `/openapi.json` 可访问且包含关键路径。

> 说明：运行脚本的沙箱环境禁止向子进程发送 kill 信号，因此测试专用 ASGI 包装
> `tests/support_app.py`（仅在 `MAKEUP_E2E_SHUTDOWN=1` 时多一个隐藏自退出钩子，
> 不进 `/docs`、不属于 `app.main:app` 生产入口）用“进程自退出”完成真实重启。

### 并发修复专项自测（37 项）

```bash
python3 scripts/run_concurrency_checks.py
```

该脚本分两部分：

- **A. 确定性 service 层交错**：用连接钩子精确制造“旧答的 `INSERT` 执行前一刻
  另一连接先把新版提交落库”（断言 `409 VERSION_SUPERSEDED` 且 `answers` 0 新增，
  且注入期间不持写锁、发版不被阻塞）、“旧答先持锁未提交时换版事务被阻塞、提交后
  换版才完成”（断言旧答 201 留档、新版随后正常）、
  “全班查分处理到一半时换版并改原分”（断言整份结果仍是同一快照、看不到中途提交）、
  全班/个人查分 `utcnow()` 均只调用 1 次、注入逐人延迟让墙钟跨过截止后整份结果
  仍统一为 `pending_makeup`、长快照期间另一连接换版可立即提交（WAL 不互阻）。
- **B. 真实 uvicorn + 临时 SQLite 的 HTTP 压测**：5 轮“12 人旧版交答 vs 老师同时
  发新版”屏障混战（60 次交答全部为 `201` 或 `409/VERSION_SUPERSEDED`，且响应与
  落库逐人严格一致、无 5xx）；30+ 人全班查分每 0.12s 一轮连续打过截止点（每份结果
  要么整班待补、要么整班计零，summary 与逐行一致，并确实观察到截止前/后两种结果）；
  6 个读线程 + 换版/录原分线程并发 5s（无串版、无 `database is locked`、无 Traceback）。

最近一次实测：原有 **52 项 E2E 全部通过**，并发专项 **37 项全部通过**（并连续多轮稳定）；
另用 `fastapi.testclient.TestClient` 20 线程屏障混战 + 30 并发查分验证通过。

---

## 六、目录结构

```
.
├── app/
│   ├── main.py        # FastAPI 路由 / OpenAPI 分组与说明 / lifespan 建表+种子
│   ├── service.py     # 全部领域逻辑与 SQL（版本、领题、判分、首份唯一、查分）
│   ├── schemas.py     # 请求模型与 /docs 示例
│   ├── db.py          # SQLite 连接、schema、时间工具
│   ├── seed.py        # MAKEUP_SEED_DEMO=1 的示例班
│   └── config.py      # 环境变量配置
├── scripts/
│   ├── run_e2e.py                  # 52 项端到端核验（含两次真实重启）
│   └── run_concurrency_checks.py   # 37 项换题交答竞争 / 查分快照专项
├── tests/
│   └ support_app.py   # 仅 E2E 使用的自退出 ASGI 包装
├── Dockerfile
├── docker-compose.yml
├── requirements.txt   # 实测版本完整锁定
└── README.md
```

## 七、尚未完成 / 已知限制

- **本开发沙箱内没有 Docker daemon 也没有 root/sudo**（无 `/var/run/docker.sock`、
  无 `newuidmap/rootlesskit`），因此 `docker compose up --build` 没能在这台机器上
  实际执行；已做的验证是：Compose YAML 通过解析/字段校验、Dockerfile 采用标准
  `python:3.11-slim` + 锁定依赖，并用等价的本地 uvicorn 进程（含真实重启）、
  `fastapi.testclient.TestClient` 多线程混战与新增的
  `scripts/run_concurrency_checks.py`（真实 uvicorn HTTP 并发）完成全部业务与
  并发实测。在装有 Docker 的机器上应可直接 `docker compose up --build`，随后打开
  <http://localhost:8000/docs>。
- 老师端接口没有鉴权（随堂测内网工具定位）；如需公网使用，应加登录/Token 与 CORS 策略。
- 列表接口未加分页；SQLite 单文件适合一个班/年级规模，更高并发可换 Postgres（SQL 基本通用）。
- 截止判定依赖服务器时钟；未做“宽限提交秒数”等策略，当前语义为截止时刻（含）前可交。
