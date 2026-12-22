# 04 · 模考与错题本 2.0 设计契约（团队共同遵循）

> 版本：v3.0（2026-12-22）。本文件是后端、前端、测试、打包共同的接口契约。
> v3 相对 v2 的变化：① 多题库（bank）隔离；② 组卷改为直接指定单选/多选**数量**；③ 新端口 8766 与新数据目录 `sizheng-quiz-v3`。
> 原有约定（CSP、安全头、JSON 写入校验、zipapp 资源读取、标准库零依赖）继续有效。

## 0. 多题库（bank）

- 题库代码：`sizheng`（思想道德与法治，默认）、`history`（中国近现代史纲要）。定义见 `app/db.py` 的 `BANK_DEFS` / `BANK_CODES`。
- 两套题库**分开存放**为两个 JSON：`app/data/questions.json`（764 题）、`app/data/questions_history.json`（868 题）。
- 题目 id 为内容哈希，跨题库唯一（导入时预检冲突，冲突即报错）。
- `questions` / `exams` / `redo_rounds` 增加 `bank TEXT NOT NULL DEFAULT 'sizheng'`；`progress` 主键由 `id INTEGER CHECK(id=1)` 改为 `bank TEXT PRIMARY KEY`（每题库独立进度）。
- 索引（须在 `_migrate_schema` 末尾的 `_ensure_bank_indexes()` 中创建，**不能**写在 `SCHEMA_SQL` 里）：
  `idx_questions_bank_active_order(bank,active,global_order)`、`idx_questions_bank_chapter(bank,chapter_code,section_order,number)`、`idx_exams_bank(bank,status,started_at)`。
- settings 采用 per-bank 键 `"<key>:<bank>"`（如 `bank_version:sizheng`）；`sizheng` 额外回写旧的无后缀键以兼容既有读取方。
- **GET `/api/banks`** → `{"items":[{"code","title","order","total","single","multi","available"}],"default":"sizheng"}`。
- 其余接口的 bank 来源：GET 类取查询参数 `bank`、POST/PUT 类取请求体 `bank`；非法值 → 400 `invalid_bank`；缺省回退 `sizheng`。
  `/api/questions/{qid}`、`/api/answers`、`/api/exams/{id}/...` 不带 bank（qid / exam_id 全局唯一）。
- `GET /api/bootstrap` 顶层返回 `bank`（含 `code/title/version/total/single/multi/chapters`）、`banks`、`progress`、`wrong_count`、`wrong_counts`、`active_exam`、`attempt_total`、`server_time`。
- 前端在顶栏提供题库下拉框（`#bank-switch`），所选题库记入 `localStorage['sz_quiz_bank_v1']`；切换时清空进行中的页面状态并重载。

## 1. 功能范围

### 1.1 模考
- 自动组卷：用户自定义**章节范围**（可多选章节）、**考试时间**（分钟），并**直接指定单选题数量与多选题数量**（各 0–500 的整数，合计 1–500；某一类允许为 0）。
- 服务端校验范围内各题型可用题数是否足够，在范围内按题型随机抽题并打乱顺序；不足则 400 `insufficient_questions` 并提示实际可用数与需求数。
- 答题过程中接口与页面**绝不返回/显示正误、正确答案、历史作答对错**；只显示作答进度（已答/总数、当前题位置）与剩余时间。
- 剩余时间以服务端 `deadline_at` 为准；到点自动交卷（`submit_reason = "timeout"`），用户也可手动交卷。
- 交卷后显示百分制成绩（默认满分 100，保留两位小数）、正确/错误/未答数、用时、逐题“你的答案 / 正确答案 / 正误”。未作答按错误计。
- 交卷时错误题（含未答）进入错题本的**考试错题**分类。
- 最多同时存在一场进行中的模考；可放弃进行中的模考（不产生任何统计/错题）；支持刷新/重登后继续作答。

### 1.2 错题本 2.0
- 错题按来源分为：**考试错题**（`exam_wrong`）、**练习错题**（`practice_wrong`）；两者可同时命中同一道题（分别出现在两个分类中，去重统计待重刷总数）。
- 另有 **已掌握** 分类（`status = mastered`）：可查看，但**不再进入智能重刷**。
- 自动掌握：在错题重刷（`mode = "review"`）中**连续答对 3 次**（`AUTO_MASTER_STREAK = 3`）即自动归入已掌握（`mastered_by = "auto"`）。重刷中答错则连对清零。
  - 同一轮重刷（同一 `round_id`）内同一题只计一次掌握进度（防止“再做一次”刷连对）；幂等重放不重复计。
  - 顺序刷题答对**不再**直接把题移出错题本（旧行为废弃）；顺序刷题答错仍会写入/重新激活练习错题。
  - 已掌握题若之后在顺序刷题、重刷或模考中答错，会重新激活为未掌握（保留原有来源标记并更新）。
- 手动掌握：用户可在错题本任意未掌握错题上点“标记已掌握”（`mastered_by = "manual"`）。已掌握分类里可“移回重练”（恢复为 active，连对清零、到期时间为当前）。
- 智能重刷队列（加权随机排序）：
  - 艾宾浩斯复习间隔（秒）：`REVIEW_INTERVALS = [0, 20*60, 12*3600, 24*3600, 2*86400, 4*86400, 7*86400, 15*86400]`。
  - 遗忘风险 `risk ∈ [0,1]`：阶段 0（新错/刚答错未复习）为 `1.0`；阶段 `s>=1` 时
    `risk = 1 - exp(-elapsed / REVIEW_INTERVALS[min(s, 7)])`，其中 `elapsed = max(0, now - (last_review_at or last_wrong_at))`。
  - `forgetting`（标签“可能遗忘”）= 阶段 0 或 `risk >= 0.5` 或 `due_at <= now`。
  - `error_prone`（标签“易错”）= `wrong_count >= 2` 或 `lapse_count >= 1` 或（题目统计 `attempts >= 2` 且 `stats.wrong_count / stats.attempts >= 0.5`）。
  - 权重：`weight = (1 + 2.5*risk) * (1 + 0.45*min(max(wrong_count-1,0),5)) * (1 + 0.35*min(lapse_count,4)) * stage_factor`，
    `stage_factor = {0: 1.25, 1: 1.05, 2: 0.85}.get(stage, 0.8)`。
  - 加权随机排序（不放回）：每一步按剩余题目的权重占比随机抽取下一题；取前 `limit` 题组成本轮队列（`limit=0` 表示全部）。因此易错、可能遗忘的题更容易入选且更靠前。
  - 可指定 `first_qid`（必须在候选池中）把某题固定到队首（用于“重刷此题”）。
  - 重刷范围 `scope`：`all`（全部未掌握）/ `exam`（未掌握的考试错题）/ `practice`（未掌握的练习错题）。

## 2. 数据库（schema v3）

新表（完整列名以本契约为准；`SCHEMA_SQL` 使用 `CREATE TABLE IF NOT EXISTS`）：

```sql
CREATE TABLE IF NOT EXISTS exams (
    id TEXT PRIMARY KEY,
    bank TEXT NOT NULL DEFAULT 'sizheng',
    title TEXT NOT NULL,
    chapter_codes TEXT NOT NULL,          -- JSON 数组
    duration_sec INTEGER NOT NULL,
    question_count INTEGER NOT NULL,
    single_ratio INTEGER NOT NULL,        -- 展示用（由数量反算），组卷不再依赖占比
    multi_ratio INTEGER NOT NULL,
    single_count INTEGER NOT NULL,
    multi_count INTEGER NOT NULL,
    score_scale INTEGER NOT NULL DEFAULT 100,
    status TEXT NOT NULL CHECK (status IN ('in_progress','submitted','abandoned')),
    started_at INTEGER NOT NULL,
    deadline_at INTEGER NOT NULL,
    submitted_at INTEGER,
    submit_reason TEXT,                   -- manual | timeout
    score REAL,
    correct_count INTEGER NOT NULL DEFAULT 0,
    wrong_count INTEGER NOT NULL DEFAULT 0,
    unanswered_count INTEGER NOT NULL DEFAULT 0,
    answered_count INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS exam_questions (
    exam_id TEXT NOT NULL REFERENCES exams(id) ON DELETE CASCADE,
    qid TEXT NOT NULL REFERENCES questions(id),
    position INTEGER NOT NULL,
    PRIMARY KEY (exam_id, qid),
    UNIQUE (exam_id, position)
);
CREATE TABLE IF NOT EXISTS exam_answers (
    exam_id TEXT NOT NULL REFERENCES exams(id) ON DELETE CASCADE,
    qid TEXT NOT NULL REFERENCES questions(id),
    selected TEXT NOT NULL,               -- 如 'AC'；清空则删除该行
    answered_at INTEGER NOT NULL,
    is_correct INTEGER,                   -- 交卷前 NULL
    PRIMARY KEY (exam_id, qid)
);
CREATE TABLE IF NOT EXISTS wrong_items (
    qid TEXT PRIMARY KEY REFERENCES questions(id),
    practice_wrong INTEGER NOT NULL DEFAULT 0,
    exam_wrong INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','mastered')),
    added_at INTEGER NOT NULL,
    last_wrong_at INTEGER NOT NULL,
    last_wrong_selected TEXT,
    wrong_count INTEGER NOT NULL DEFAULT 0,
    practice_wrong_count INTEGER NOT NULL DEFAULT 0,
    exam_wrong_count INTEGER NOT NULL DEFAULT 0,
    correct_streak INTEGER NOT NULL DEFAULT 0,
    review_count INTEGER NOT NULL DEFAULT 0,
    lapse_count INTEGER NOT NULL DEFAULT 0,
    mastery_stage INTEGER NOT NULL DEFAULT 0,
    last_review_at INTEGER,
    due_at INTEGER,
    mastered_at INTEGER,
    mastered_by TEXT,                     -- auto | manual
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS redo_rounds (
    id TEXT PRIMARY KEY,
    bank TEXT NOT NULL DEFAULT 'sizheng',
    created_at INTEGER NOT NULL,
    scope TEXT NOT NULL,
    limit_count INTEGER NOT NULL,
    qids_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS redo_round_answers (
    round_id TEXT NOT NULL REFERENCES redo_rounds(id) ON DELETE CASCADE,
    qid TEXT NOT NULL,
    answered_at INTEGER NOT NULL,
    PRIMARY KEY (round_id, qid)
);
```

迁移（`init_db` 内自动执行，幂等）：
1. `answer_records` 的 `mode CHECK` 扩展为 `('sequential','review','exam')`。旧库检测到约束缺少 `'exam'` 时重建表并复制数据（保留自增 id、attempt_id 等；重建 `idx_answer_records_qid`）。
2. 旧 `wrong_book` 表中尚未在 `wrong_items` 的数据迁移为 `practice_wrong=1, status='active', wrong_count=旧 wrong_count, practice_wrong_count=旧 wrong_count, last_wrong_selected=question_stats.last_selected`；迁移完成后删除旧表 `wrong_book`，此后只使用 `wrong_items`。
3. `_ensure_bank_columns`：`questions` / `exams` / `redo_rounds` 缺 `bank` 列时 `ALTER TABLE ... ADD COLUMN bank TEXT NOT NULL DEFAULT 'sizheng'`（旧行全部归入 `sizheng`）。
4. `_ensure_progress_table`：若 `progress` 仍带 `id` 列，则改名为 `progress_v2`，新建 `progress(bank TEXT PRIMARY KEY, last_qid, last_mode, updated_at)`，`INSERT OR IGNORE` 复制 `id=1` 的旧行到 `sizheng`，随后 drop 旧表。
5. `_ensure_bank_indexes`：创建三个依赖 `bank` 的索引（必须在此处创建，`SCHEMA_SQL` 中不得包含）。
6. 记录 schema_version 3（`SCHEMA_VERSION = 3`）。
7. 数据目录：`XDG_DATA_HOME` 存在时保持原逻辑；否则 Windows 使用 `%LOCALAPPDATA%\sizheng-quiz-v3`（`db.APP_DIR_NAME`），其他平台仍为 `~/.local/share/sizheng-quiz-v3`。默认端口 `8766`（`server.DEFAULT_PORT`），与旧版（8765 / `sizheng-quiz`）互不冲突。
8. `init_db(db_path, questions_path=None, now=None, banks=None)`：未给 `banks` 且未给 override 时导入全部 `BANK_CODES`；给了 `questions_path`/环境变量时**只导入默认题库**（其他 bank 完全不导入，便于测试夹具隔离）；`banks` 可显式指定范围。
9. `import_questions(conn, data, bank, now)` 内部自行 `BEGIN IMMEDIATE`/`COMMIT`，**调用方不得再包外层事务**。

## 3. REST API 契约

所有 `/api/*`（除 `/api/login`）需登录；写请求需 `Content-Type: application/json` + 同源校验 + ≤8KB。错误体 `{error:{code,message}}`。时间均为 Unix 秒。

### 3.1 模考

**POST `/api/exams`** 请求（`bank` 可选，缺省 `sizheng`）：
```json
{"bank":"sizheng","chapters":["intro","ch1"],"duration_minutes":30,"single_count":18,"multi_count":12}
```
- `chapters`：非空、去重、均为**该题库**中存在的章节代码，顺序按 `chapter_order` 归一化。
- `duration_minutes`：整数 1–300。
- **按数量组卷（v3 主路径）**：`single_count` 与 `multi_count` 必须**同时提供**，各为 0–500 的整数，合计须在 1–500。合计即 `question_count`；`single_ratio = round(single_count*100/total)`、`multi_ratio = 100 - single_ratio` 仅用于展示。某一类可为 0（解决旧版“题量少时总有一类无法满足最低数量”的问题）。
  - 任一不合法（只给一个、类型非 int、为负、超 500、合计为 0 或超 500）→ 400 `invalid_question_count`。
- 兼容旧请求：未提供 `single_count`/`multi_count` 时仍按 `question_count` + `single_ratio`/`multi_ratio`（0–100 且和为 100）用最大余数法换算配额。
- 范围内可用题数不足 → 400 `insufficient_questions`，中文提示具体缺口（如“所选章节范围内单选题只有 25 道，不足 30 道”）。
- 已存在未过期进行中模考 → 409 `exam_in_progress`（`message`: “已有进行中的模考，请先继续作答或放弃”）。已过期的进行中模考先自动交卷为 timeout，再创建新模考。
- 抽题：在范围内按题型随机抽 `single_count` / `multi_count` 道（`secrets.SystemRandom`；内部函数允许注入 `rng` 便于测试），合并后打乱顺序。
- 成功 201 返回 `exam` DTO（见下，`status="in_progress"`）。`id` 形如 `e_` + 12 位十六进制；`title` 形如 `模考 · 12月21日 15:40`（本地时间）。

**GET `/api/exams/active`** → `{"exam": <in_progress DTO> | null}`。
若进行中模考已过期：先自动交卷（timeout），返回 `{"exam": null, "finalized_exam_id": "<id>"}`。

**GET `/api/exams?limit=20`** → `{"items": [<summary>...]}`，仅已交卷（`submitted`），按 `submitted_at DESC, started_at DESC`，`limit` 1–100 默认 20。
summary：
```json
{"id":"e_...","title":"...","status":"submitted","started_at":0,"submitted_at":0,"duration_sec":1800,
 "elapsed_seconds":900,"question_count":30,"score":86.67,"score_scale":100,"score_display":"86.67",
 "correct_count":26,"wrong_count":3,"unanswered_count":1,"submit_reason":"manual","chapter_codes":["intro","ch1"]}
```

**GET `/api/exams/{id}`** → exam DTO。不存在 404 `not_found`。若 `in_progress` 且已过期：自动交卷为 timeout 后返回已交卷 DTO。

**PUT `/api/exams/{id}/answers`** 请求 `{"qid":"...","selected":["A","C"]}`：
- `selected` 可为 `[]`（清空该题）；去重、大写、排序；必须属于题目选项键；单选最多 1 项。
- 不存在 404；已交卷 409 `exam_submitted`；已超时（先自动交卷）409 `exam_expired`（message “考试时间已到，已自动交卷”）；qid 不在本卷 400 `invalid_question`。
- 仅保存答案，**响应不含正误/答案**：`{"exam_id","qid","selected":[...],"answered_count","question_count","remaining_seconds","server_time","saved_at"}`。

**POST `/api/exams/{id}/submit`**（body `{}` 或空对象）：
- 已交卷 → 幂等返回已交卷 DTO（200）。进行中 → 判分并持久化；`now >= deadline_at` 时 `submit_reason="timeout"`，否则 `"manual"`。返回已交卷 DTO。

**POST `/api/exams/{id}/abandon`**（body `{}`）：仅 `in_progress` 可放弃（删除考试及其题目/答案，不写答题记录、不影响错题本），返回 `{"ok":true,"abandoned_id":"..."}`；已交卷 409 `exam_submitted`；不存在 404；已过期则先自动交卷并返回 409 `exam_expired`。

**exam DTO（in_progress）**：
```json
{
 "id":"e_...","title":"模考 · 12月21日 15:40","status":"in_progress",
 "config":{"bank":"sizheng","chapters":["intro","ch1"],"chapter_titles":["绪论","第一章 · ..."],"duration_minutes":30,
           "question_count":30,"single_ratio":60,"multi_ratio":40,"single_count":18,"multi_count":12},
 "started_at":0,"deadline_at":1800,"server_time":60,"remaining_seconds":1740,
 "duration_sec":1800,"question_count":30,"answered_count":3,
 "questions":[
   {"position":0,"id":"qid","type":"single","chapter":{"code":"intro","title":"绪论","order":0},
    "section":{"order":0,"label":"单选"},"number":1,"global_order":0,"stem":"...",
    "options":[{"key":"A","text":"..."}],"selected":["A"]}
 ],
 "score":null,"score_scale":100,"score_display":null,"result":null
}
```
进行中 DTO 绝不包含 `answer_keys` / `is_correct` / 历史作答结果。`selected` 为已保存答案（无则 `[]`）。

**exam DTO（submitted）**：同上基础字段，另含
```json
{
 "status":"submitted","submitted_at":960,"submit_reason":"manual","remaining_seconds":0,
 "elapsed_seconds":930,"answered_count":29,"unanswered_count":1,"correct_count":26,"wrong_count":3,
 "score":86.67,"score_scale":100,"score_display":"86.67",
 "result":{"score":86.67,"score_scale":100,"score_display":"86.67","correct_count":26,"wrong_count":3,
           "unanswered_count":1,"answered_count":29,"question_count":30,"submit_reason":"manual"},
 "questions":[{ ...同上..., "selected":["A"],"answer_keys":["B"],"answered":true,"is_correct":false,
               "result":"wrong"}]   // result: correct | wrong | unanswered
}
```
`wrong_count` 含未作答；`score = round_half_up(correct_count * 100 / question_count, 2)`，以整数百分位计算后 /100。超时自动交卷的 `submitted_at` 取触发结算时刻（可能晚于 `deadline_at`），但 DTO 与历史列表展示的 `elapsed_seconds` 对 `submit_reason="timeout"` 做上限约束，不超过 `duration_sec`。
判分落库（同一事务）：
- 每道题（含未答）写 `answer_records`：`mode='exam'`，`selected` 为答案串或 `''`，`attempt_id='exam:<exam_id>:<qid>'`；
- 更新 `question_stats`（attempts/ correct_count / wrong_count / last_correct / last_selected / last_answered_at=submitted_at）；
- 错误或未答 → upsert `wrong_items`：`exam_wrong=1, exam_wrong_count+1, wrong_count+1`，`last_wrong_at=submitted_at`，`last_wrong_selected=答案串或''`；若原为 mastered 则重新激活为 active，`correct_streak=0, mastery_stage=0, mastered_at=NULL, mastered_by=NULL`；`added_at` 仅在首次插入时设置。未答也算一次考试错题（由用户自行掌握/重练）。
- 正确作答不改变已有 `wrong_items`。

### 3.2 错题本

**GET `/api/wrong-book`** →
```json
{
 "count": 5,
 "counts":{"exam":3,"practice":4,"mastered":2,"active":5,"all":7,"both":2},
 "items":[ /* 全部未掌握错题（考试∪练习，每 qid 一条），按 global_order */ ],
 "categories":{
   "exam":[ /* status=active 且 exam_wrong=1 */ ],
   "practice":[ /* status=active 且 practice_wrong=1 */ ],
   "mastered":[ /* status=mastered */ ]
 }
}
```
各分类列表按 `global_order, id` 升序；同一 qid 可同时在 exam 与 practice 列表。
**wrong item DTO**：
```json
{
 "id":"qid","chapter_code":"intro","chapter_title":"绪论","section_order":0,"number":1,"type":"single",
 "global_order":0,"stem":"题干","selected":["A"],"answer_keys":["B"],
 "attempts":3,"stats":{"attempts":3,"correct_count":1,"wrong_count":2},
 "added_at":0,"last_wrong_at":0,
 "wrong_count":2,"practice_wrong_count":2,"exam_wrong_count":0,
 "in_exam_wrong":false,"in_practice_wrong":true,
 "status":"active","correct_streak":1,"required_streak":3,"mastery_stage":1,
 "review_count":1,"lapse_count":0,"last_review_at":null,"due_at":null,
 "mastered_at":null,"mastered_by":null,
 "risk":0.72,"risk_percent":72,"forgetting":true,"error_prone":true,"tags":["易错","可能遗忘"]
}
```
`selected` 来自 `last_wrong_selected`（按字母排序的数组；空串→`[]`）。mastered 项 `risk=0, risk_percent=0, forgetting=false, tags=[]`（仍保留 `error_prone` 字段按历史计算）。

**POST `/api/wrong-book/redo-queue`** 请求 `{"scope":"all","limit":20,"first_qid":null}`（全部可选，缺省 `scope="all", limit=20`）：
- `scope ∈ {"all","exam","practice"}`；`limit` 整数 0–100（0=全部，默认 20）；`first_qid` 可选字符串，若给出必须在候选池中，否则 400 `invalid_first_qid`。
- 候选池为空 → 200 `{"round_id":null,"scope":...,"limit":...,"total_active":0,"eligible_count":0,"selected_count":0,"created_at":now,"queue":[],"items":[]}`。
- 否则创建 `redo_rounds` 行（id `r_` + 12 位十六进制），加权随机排序取前 k 题：
```json
{"round_id":"r_...","scope":"all","limit":20,"total_active":5,"eligible_count":5,"selected_count":5,
 "created_at":0,"queue":["qid1","qid2"],
 "items":[{"id":"qid1","chapter_code":"intro","section_order":0,"number":1,"type":"single","global_order":0,
           "risk":0.9,"risk_percent":90,"forgetting":true,"error_prone":true,"tags":["易错","可能遗忘"],
           "correct_streak":0,"required_streak":3,"weight":12.3456}]}
```
`queue` 顺序与 `items[].id` 一致。

**POST `/api/wrong-book/master`** `{"qid":"..."}`：错题不存在 404 `not_found`；active → mastered（manual，`mastered_at=now`，`correct_streak=0`，`mastery_stage=0`，`due_at=NULL`）；已 mastered 幂等不改 `mastered_by`。返回 `{"ok":true,"qid":"...","item":<DTO>,"counts":{...同 GET counts}}`。
**POST `/api/wrong-book/unmaster`** `{"qid":"..."}`：不存在 404；mastered → active（清空 mastered_*，`correct_streak=0`，`mastery_stage=0`，`due_at=now`，`last_review_at=NULL`）；active 幂等。返回结构同上。

### 3.3 既有接口扩展

**GET `/api/bootstrap`** 在原字段上新增：
```json
"wrong_count": 5,                       // = wrong_counts.active
"wrong_counts":{"exam":3,"practice":4,"mastered":2,"active":5,"all":7,"both":2},
"active_exam": null | {"id":"e_...","title":"...","started_at":0,"deadline_at":1800,
                       "remaining_seconds":1200,"expired":false,"answered_count":3,"question_count":30}
```
`active_exam` 取最近一场 in_progress（即使 expired=true 也返回，由前端提示去处理）。

**GET `/api/catalog`**：`in_wrong_book` 语义改为“当前在 `wrong_items` 且 status='active'”。

**GET `/api/questions/{qid}`**：`stats.in_wrong_book` 同上；新增 `stats.wrong_state`（`null` 或 `{status, in_exam_wrong, in_practice_wrong, correct_streak, required_streak, mastery_stage, lapse_count, mastered_at, mastered_by}`）。其余不变（考试页面不得调用此接口）。

**POST `/api/answers`**：请求新增可选 `round_id`（仅 `mode="review"` 时有效）。
- 仍只接受 `mode ∈ {"sequential","review"}`。
- `mode="review"` 且带 `round_id`：round 不存在 404 `round_not_found`；qid 不在该轮队列 400 `invalid_question`。
- 同一 `attempt_id` 重放：返回首次结果（不重复计次数/连对），`idempotent=true`，`auto_mastered_now=false`。
- 判分与 `answer_records`/`question_stats` 更新同旧逻辑（每次提交 attempts+1）。
- `wrong_items` 更新：
  - `sequential` 答错 → upsert：`practice_wrong=1, practice_wrong_count+1, wrong_count+1, last_wrong_at=now, last_wrong_selected=selected`；若原 mastered 则重新激活 active 并清零连对/阶段；`due_at=now`。
  - `sequential` 答对 → **不修改** `wrong_items`。
  - `review`：先判定本轮是否首次（无 `round_id` 或 `redo_round_answers` 无该行则视为首次并写入）。
    - 首次且答对：若 item 存在且 `status='active'`：`correct_streak+1`, `mastery_stage=min(streak, 7)`, `review_count+1`, `last_review_at=now`, `due_at=now+REVIEW_INTERVALS[min(mastery_stage,7)]`；若 `correct_streak >= 3` → `status='mastered', mastered_at=now, mastered_by='auto', due_at=NULL`（`auto_mastered_now=true`）。若 item 已 mastered：仅 `review_count+1`，保持 mastered。若 item 不存在且答对：不创建（`wrong_state=null`）。
    - 首次且答错：upsert item：`practice_wrong=1, practice_wrong_count+1, wrong_count+1, lapse_count+1, correct_streak=0, mastery_stage=0, last_wrong_at=now, last_wrong_selected=selected, last_review_at=now, due_at=now, status='active', mastered_at=NULL, mastered_by=NULL`。
    - 非首次（同一轮重复作答）：仍正常判分/计次/记 answer_record，但**不修改**掌握进度；若答错不增加 `lapse_count`/`wrong_count`？→ 仍按“答错”更新 `last_wrong_at/last_wrong_selected` 与激活逻辑但不重复累加 lapse/wrong_count。**（实现约定：非首次答错只重新激活并重置连对/阶段，不累加计数；非首次答对不改掌握进度。）**
- 响应在原字段上扩展：
```json
{
 "qid":"...","mode":"review","is_correct":true,"selected":["A"],"answer_keys":["A"],
 "attempts":4,"wrong_book":true,"in_wrong_book":true,"idempotent":false,
 "correct_count":2,"wrong_count":2,
 "wrong_state":{
   "status":"active","in_exam_wrong":false,"in_practice_wrong":true,
   "mastered":false,"mastered_by":null,"correct_streak":2,"required_streak":3,
   "mastery_stage":2,"review_count":2,"lapse_count":0,"due_at":900,"last_review_at":100,
   "auto_mastered_now":false,"mastered_now":false,"streak_counted":true,"round_first":true
 }
}
```
`wrong_state` 为 `null` 表示该题不在错题本。`wrong_book`/`in_wrong_book` = `wrong_state.status === "active"`。`auto_mastered_now` 仅在本次提交触发自动掌握时为 true；`mastered_now=true` 当 `auto_mastered_now` 或 item 状态为 mastered 且本次 `streak_counted`；`streak_counted` 仅 review 首次且 active 答对为 true。

## 4. 页面路由与前端约定

服务端受保护页面（未登录 302 `/login?next=...`，均返回 `index.html`）：
- `/`（顺序刷题）、`/wrong`（错题本）、`/wrong/redo`（智能重刷）
- `/exam`（模考首页：组卷 + 进行中 + 历史）
- `/exam/take`（模考作答，仅进行中；无进行中则回 `/exam`）
- `/exam/result/<id>`（`id` 匹配 `^e_[0-9a-f]{12}$`，否则 404；成绩与错题答案）

前端（原生 JS、严格 CSP：禁止内联脚本/样式/`onclick`/外链，禁止 `innerHTML` 拼接用户内容；继续用 `el()` 构建 DOM）：
- 顶栏顺序刷题/错题本增加“模考”入口；错题本 badge 用 `state.wrongCount`（active 去重数）。
- 模考首页：章节多选（显示各章题量）、考试时间、**单选题数量 / 多选题数量**两个数字输入框（各 0–500，附快捷 chips），实时预览“本卷共 N 题 = 单选 X 题 + 多选 Y 题”并与可用题量对比校验，开始按钮；进行中模考卡片（继续/放弃）；历史成绩列表（点击看结果）。
  - 输入框 id：`exam-setup-single` / `exam-setup-multi`（注意与作答页已有的 `#exam-multi-count` 区分）；快捷项 action：`exam-quick-single` / `exam-quick-multi`。
  - 提交体：`{chapters, duration_minutes, single_count, multi_count}`（`bank` 由 `api()` 自动注入）。
- 模考作答页：只显示进度（已答 x/n、当前题号、进度条、题号面板已答/未答）与倒计时（`剩余 mm:ss`，基于服务端时间校准，≤60s 警示，到 0 自动交卷）；选项可改可清空并自动保存（“保存中/已保存/保存失败”）；上一题/下一题/交卷（确认弹窗提示未答数）；**绝不显示正误或答案**。刷新/重登恢复进行中考试与已保存答案。离开页面（如返回模考首页/错题本）不放弃考试，时间照走。
- 模考成绩页：大号百分制分数、正确/错误/未答、用时、超时自动交卷标记；逐题回顾（题干、选项标注正确答案与你的错误选择、你的答案/正确答案），筛选“错题 / 全部 / 正确”（有错题默认“错题”，否则“全部”）；按钮“再考一次”“查看考试错题”“返回模考首页”。
- 错题本：三大分类页签“考试错题 / 练习错题 / 已掌握”（带数量）；工具栏可设重刷范围（全部/考试/练习）与本轮题数（10/20/50/全部）；“智能重刷”按钮进入 `/wrong/redo`；卡片显示标签（易错/可能遗忘/考试/练习）、连对进度（`连对 x/3`）、题干、你的答案、正确答案、错误次数，按钮“重刷此题”“标记已掌握”；已掌握卡片显示“自动/手动掌握”与时间，按钮“移回重练”。操作后刷新数据与计数。
- 智能重刷页：`POST /api/wrong-book/redo-queue` 取队列快照（`round_id`）；顶栏显示 `i/n`；题卡显示本题标签与连对进度；提交 `/api/answers` 带 `round_id`；反馈显示连对 `x/3`、自动掌握（“已掌握，移入已掌握分类，不再进入重刷”）、答错（“连对清零”）；同轮“再做一次”不计连对（提示已计入本轮）；小结显示答对、自动掌握、剩余待重刷/已掌握数量；结束按钮“返回错题本”“再来一轮”。
- 顺序刷题：答对不再移出错题本，反馈文案改为提示去智能重刷；答错进入练习错题；其他原有功能（跳题、再做一次、进度、401 恢复）保持。
- 所有新视图移动端优先（360–430px），触屏目标 ≥44px，键盘可用，`aria-live` 播报，不破坏现有 CSS 变量与风格。

## 5. 测试与打包

- 标准库 `unittest`。更新旧测试中“答对即移出错题本”的断言为新语义；新增模考/错题本/智能重刷/迁移/前端静态检查测试。
  - 所有捕获子进程文本输出的调用统一加 `encoding="utf-8", errors="replace"`（本机 `locale.getencoding() == cp936`，而子进程按 UTF-8 输出中文）。
  - 覆盖多题库与新组卷的用例：`test_banks_are_isolated`、`test_v2_database_migrates_to_v3`、`test_create_exam_by_explicit_counts`。
- 打包：
  - POSIX 单文件 zipapp `.app` 保持可用；`scripts/build_app.py` 在 Windows 上通过 `sys.executable <zipapp> --help` 自检。
  - Windows 可执行文件构建脚本 `scripts/build_windows.py`（PyInstaller onefile，带 `--open-browser` 启动器）：
    - `REQUIRED_FILES` 含 `app/data/questions.json` 与 `app/data/questions_history.json`（`--add-data` 整目录打入 `app/data`）。
    - 默认产物目录为**工作目录下的 `sizheng-quiz-v3-dist`**（与源码目录、旧成品目录 `sizheng-quiz-dist` 均分开）。
    - 构建后自检：登录后 `GET /api/banks` 校验两套题库存在，再逐个 `GET /api/bootstrap?bank=<code>` 校验题数与源 JSON 一致（764 / 868）。
  - 成品与源代码分目录存放。
