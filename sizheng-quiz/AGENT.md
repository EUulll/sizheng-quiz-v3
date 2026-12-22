# AGENT.md — sizheng-quiz 项目交接说明书（v3.0）

> 给接手这个项目的 agent 看的说明书。读完这一篇就能继续干活。
> 最后更新：2026-12-22。v3.0 新增多题库（bank）隔离与“按题型数量组卷”。

## 0. 一句话

刷题 webapp（v3.0）：**两套独立题库**——《思想道德与法治》764 题、《中国近现代史纲要》868 题；手机优先答题页、口令登录、服务端持久化；顺序刷题 / **模考（自动组卷、计时、隐藏正误、交卷判分与逐题回顾）** / **错题本 2.0（考试错题 / 练习错题 / 已掌握、艾宾浩斯遗忘风险加权重刷、自动与手动掌握）**。**成品是单个 Windows 可执行文件** `C:\Users\songyihao\Desktop\quiz_lssz_merged\sizheng-quiz-v3-dist\sizheng-quiz.exe`（PyInstaller onefile，零第三方运行依赖）；同时保留 POSIX 单文件 Python zipapp 构建方式。旧版（端口 8765、数据目录 `sizheng-quiz`）与新版（端口 8766、数据目录 `sizheng-quiz-v3`）互不冲突。

## 1. 背景与用户要求

- 题库来源：① 用户的 PDF《思想道德与法治》复习题（111 页），已提取并归档为 `docs/source/sizheng_review.txt`；② 工作目录下的 `(2023版HE)中国近现代史纲要机考题库(1).doc`（OLE .doc，经 `.work/cfb.py` + `.work/extract.py` 提取为 `.work/history_raw.txt`，再由 `scripts/build_history_questions.py` 解析）。题目/选项/答案严格照录原文，不增删不改写（只做换行/页码/排版空格清理）。
- 用户要求（按时间顺序，后者覆盖或补充前者）：
  1. 优先 webapp，**数据在服务端保存**；身份口令登录（**当前默认口令：`1145141919810`**）；已登录设备在客户端保存 cookie；
  2. **静态、无引用**：不依赖原 PDF；无外链资源/CDN，断网（局域网无外网）可用；
  3. 顺序刷题、每题独立哈希、错题标记、错题重做、进度保持、显示作答次数、指定跳转、手机优先页面；
  4. **v2.0 新增**：
     - **模考**：自动组卷；章节范围、考试时间、题目数量可由用户自定义；作答中只显示作答进度和剩余时间，不显示正误；交卷后可查看成绩（默认百分制）、错题、答案。
     - **错题本 2.0**：错题分为考试错题与平时练习错题两大类；按艾宾浩斯遗忘曲线等理论并结合实际作答，提高随机重刷时“易错题、可能遗忘的题”的出现概率；新增“已掌握”分类（自动归入、可查看、不再进入重刷），同时用户可自行将题目归入“已掌握”。
  5. **成品为单个可直接执行的 web 程序**，并与源代码分开存放。
  6. 工作流程：要求使用多 agent 团队协作（v2.0 已使用 backend-dev / frontend-dev / qa-engineer / release-engineer 并行完成，团队已收尾）。
  7. **v3.0 新增**：
     - 加入《中国近现代史纲要》题库，与《思想道德与法治》**分开存放**（两个 JSON）、运行时按 bank 隔离（进度/错题/模考各自独立）。
     - 修复组卷 bug（题量少时无论怎么调占比，总有一类无法满足最低数量）：改为让用户**直接指定单选/多选各自的具体数量**（某一类可为 0）。
     - 将旧软件数据迁移到新软件，**严禁改动原有数据**；新旧软件互不冲突。
     - 旧软件打包归档到 `old-sizheng-quiz/`。

## 2. 当前交付物与运行状态（2026-12-22，v3.0）

| 项 | 位置 / 值 |
|---|---|
| Windows 可执行成品（v3） | `C:\Users\songyihao\Desktop\quiz_lssz_merged\sizheng-quiz-v3-dist\sizheng-quiz.exe`（11,338,776 字节，sha256 `a5beb1d336bf6c2fab9446d93fcbc60ae7d3486d9550aba6f8be43156d32d9d2`） |
| 成品使用说明（v3） | `C:\Users\songyihao\Desktop\quiz_lssz_merged\sizheng-quiz-v3-dist\README.txt`（面向最终用户，UTF-8 BOM/CRLF） |
| 源代码目录（与成品分开） | `C:\Users\songyihao\Desktop\quiz_lssz_merged\sizheng-quiz-src\sizheng-quiz\` |
| 旧软件归档（只读备份） | `C:\Users\songyihao\Desktop\quiz_lssz_merged\old-sizheng-quiz\`（`dist/sizheng-quiz.exe` 11,231,061 字节 sha256 `66618f9b…5912`、`dist/README.txt`、`sizheng-quiz-src.zip` 430,748 字节、`README.txt`） |
| 旧版成品（保持原样，勿覆盖） | `C:\Users\songyihao\Desktop\sizheng-quiz-dist\sizheng-quiz.exe`（端口 8765 / 数据目录 `sizheng-quiz`） |
| 兼容单文件（POSIX zipapp） | `scripts/build_app.py` 生成 `~/Executable/App/sizheng-quiz.app`（需要本机 Python 3；Windows 上自检改用 `sys.executable` 运行） |
| 默认监听 | `0.0.0.0:8766`（`server.DEFAULT_PORT`）；启动横幅打印 `Listening on http://<host>:<port>` 与 `Data directory: ...` |
| 访问地址 | 本机 `http://127.0.0.1:8766/`；手机同 Wi-Fi `http://<本机局域网IP>:8766/` |
| 登录口令（默认） | `1145141919810` |
| 数据目录 | Windows：`%LOCALAPPDATA%\sizheng-quiz-v3\`（`db.APP_DIR_NAME`）；macOS/Linux：`~/.local/share/sizheng-quiz-v3/`（可用 `--data-dir` / `SZ_QUIZ_DATA_DIR` 覆盖）；其中 `quiz.db` 为 SQLite 数据 |
| 自动打开浏览器 | Windows exe 通过 `scripts/windows_entry.py` 默认追加 `--open-browser`（除非传 `--no-browser` 或 `--help/--version`）；直接 `py -m app.server` 默认不自动打开，可用 `--open-browser` 或 `SZ_QUIZ_OPEN_BROWSER=1` 开启 |

常用运维命令（Windows Git Bash / PowerShell，Python 用 `py`）：

```powershell
# 启动成品（默认 0.0.0.0:8766，自动打开浏览器）
C:\Users\songyihao\Desktop\quiz_lssz_merged\sizheng-quiz-v3-dist\sizheng-quiz.exe

# 关闭自动打开、指定端口/数据目录
sizheng-quiz.exe --no-browser --host 127.0.0.1 --port 8766 --data-dir D:\quiz-data

# 开发模式前台运行
py -m app.server --host 127.0.0.1 --port 8766 --data-dir <临时目录>

# 健康检查
curl.exe -s http://127.0.0.1:8766/healthz    # {"ok":true}
```

**口令与历史文档**：`docs/00_original_prompt.md`、`docs/01_revised_prompt.md`、`docs/drafts/*` 是历史需求/草稿，里面出现旧口令 `lc83860702` 属历史记录；当前口令以本文件/README 为准（`1145141919810`）。

## 3. 目录结构

```
sizheng-quiz/                       # 源代码根目录（与成品目录分开）
├── AGENT.md                        # 本文件（源码归档必含）
├── README.md                       # 用户向说明（交付物、用法、功能、数据/安全、验收）
├── run.sh                          # POSIX 开发模式：exec python3 -m app.server "$@"
├── .gitignore
├── app/
│   ├── server.py                   # 入口 main(argv=None)；CLI（--open-browser/--no-browser 等）/横幅/信号/端口冲突；DEFAULT_PORT=8766
│   ├── api.py                      # ThreadingHTTPServer 路由、安全头、静态白名单、写接口校验、bank 参数透传
│   ├── auth.py                     # 口令配置/KDF/默认口令预计算常量/会话/登录限速
│   ├── db.py                       # SQLite schema v3 / 旧库迁移 / 多题库导入 / 平台默认数据目录
│   ├── quiz.py                     # 判分、提交事务、bootstrap/catalog/题目详情/错题本查询入口、get_banks()
│   ├── exams.py                    # 模考：按数量组卷、抽题、DTO、保存答案、超时交卷、判分落库、历史、放弃
│   ├── wrongbook.py                # 错题本 2.0：状态机、风险/权重、加权队列、分类查询、掌握/移回
│   ├── normalize.py                # norm() + 题目哈希
│   ├── errors.py                   # ApiError
│   ├── data/questions.json         # 思想道德与法治 764 题（构建产物，随应用发布）
│   ├── data/questions_history.json # 中国近现代史纲要 868 题（构建产物，随应用发布）
│   └── static/                     # 前端（原生 HTML/CSS/JS，无外链/无内联）
│       ├── login.html, login.js
│       ├── index.html, app.js, app.css
│       └── favicon.svg
├── scripts/
│   ├── build_questions.py          # 解析 docs/source/sizheng_review.txt → app/data/questions.json + data/build_report.json
│   ├── build_history_questions.py  # 解析 .work/history_raw.txt → app/data/questions_history.json（868 题）
│   ├── verify_bank.py              # 题库复核
│   ├── build_app.py                # 打 zipapp 单文件 → ~/Executable/App/sizheng-quiz.app（Windows 自检兼容）
│   ├── build_windows.py            # PyInstaller onefile 构建 sizheng-quiz.exe + 双题库自检 + 生成 README.txt
│   ├── windows_entry.py            # Windows exe 入口包装（自动 --open-browser、默认数据目录兜底）
│   ├── pack_source.py              # 源代码 + AGENT.md 打包 → zip
│   └── verify_packed_app.py        # 对成品 .app / .exe 的黑盒验收（15 项检查）
├── data/build_report.json          # 题库构建报告
├── tests/
│   ├── test_bank.py                # 题库/哈希 13 项
│   ├── test_http.py                # 后端集成 35 项（Windows 适配）
│   ├── test_pack.py                # zipapp 打包 7 项
│   ├── test_acceptance.py          # 黑盒验收 10 项（跨平台启动）
│   └── test_exam_wrongbook.py      # 模考/错题本/迁移/多题库/前端静态契约 49 项
└── docs/
    ├── 00_original_prompt.md, 01_revised_prompt.md
    ├── 02_design.md, 03_implementation_notes.md
    ├── 04_exam_and_wrongbook_design.md   # ★ v3 设计契约（DB/API/算法/页面路由/多题库）
    ├── drafts/                           # 历史草稿
    └── source/sizheng_review.txt         # PDF 提取文本（构建输入）
```

zipapp 内部：`__main__.py` + `app/*.py`（含 `exams.py`、`wrongbook.py`）+ `app/data/questions.json` + `app/data/questions_history.json` + `app/static/*`。源码归档 ZIP 顶层目录为 `sizheng-quiz/`，排除 `__pycache__`、运行期 `quiz.db/log/pid/tmp` 等。

## 4. 常用命令

```bash
cd C:/Users/songyihao/Desktop/quiz_lssz_merged/sizheng-quiz-src/sizheng-quiz

# 全量测试（标准库 unittest，约 45s）：114 项
py -m unittest discover -s tests -v

# 只跑模考/错题本/迁移/多题库测试
py -m unittest tests.test_exam_wrongbook -v

# 题库复核（改题库时才需要重建）
py scripts/verify_bank.py

# 构建 Windows 单文件 exe（PyInstaller 6.22.3；含双题库自检与 README.txt）
py scripts/build_windows.py                        # 默认输出到 <工作目录>/sizheng-quiz-v3-dist
py scripts/build_windows.py --output-dir D:/tmp/out --no-verify

# 构建 POSIX zipapp（默认 ~/Executable/App/sizheng-quiz.app；Windows 上自检用 sys.executable 运行 --help）
py scripts/build_app.py --output <tmp>/sizheng-quiz.app

# 成品黑盒验收（15 项；.app 在 Windows 自动用 sys.executable 启动，.exe 直接运行）
py scripts/verify_packed_app.py --app <成品路径>

# 打包源代码 + AGENT.md
py scripts/pack_source.py --output <工作目录>/sizheng-quiz-src.zip
```

## 5. 关键设计（改动前先读，完整契约见 `docs/04_exam_and_wrongbook_design.md`）

### 5.1 题库与每题哈希

- **sizheng（默认，思想道德与法治）764 题** = 绪论 40（单 25/多 15）+ 第一章 80（40/40）+ 第二章 100（60/40）+ 第三章 100（60/40）+ 第四章 94（60/34）+ 第五章 170（100/70）+ 第六章 180（100/80）；单选 445、多选 319；8 道 A–E 五选项题。`bank_version=b26f668dfad89ae6…`
- **history（中国近现代史纲要）868 题** = ch1 74 / ch2 77 / ch3 80 / ch4 80 / ch5 80 / ch6 79 / ch7 79 / ch8 115 / ch9 79 / ch10 125；单选 489、多选 379。`bank_version=fb67c85049499440…`
- 两套题库**分开存放**为两个 JSON：`app/data/questions.json`、`app/data/questions_history.json`；题目 id 为内容哈希，跨题库唯一（导入时预检冲突）。
- 每题哈希 v1：`norm(x) = NFKC → 删除全部 Unicode 空白 → ASCII 字母小写 → 保留标点`；`sha256(payload)[:16]`，固定向量绪论/单选/1 = `b6aa660f43fccc8f`。重复题 `base-2`…；改题库后跑 `verify_bank.py` + `tests.test_bank`。

### 5.2 数据库 schema v3、多题库与迁移

- 连接：SQLite WAL + `foreign_keys=ON` + `busy_timeout=5000` + 显式 `BEGIN IMMEDIATE` 事务。目录 0700 / db 0600（POSIX）。
- 表：`questions`、`answer_records`（`mode ∈ sequential|review|exam`，`attempt_id UNIQUE`）、`question_stats`、`progress`、`sessions`、`auth`、`login_failures`、`settings`、`events`、`schema_version`、`exams`、`exam_questions`、`exam_answers`、`wrong_items`、`redo_rounds`、`redo_round_answers`。旧 `wrong_book` 迁移后删除。
- **多题库**：`BANK_DEFS` 定义 `sizheng`（默认）与 `history`；`questions` / `exams` / `redo_rounds` 有 `bank TEXT NOT NULL DEFAULT 'sizheng'`；`progress` 主键为 `bank TEXT PRIMARY KEY`（每题库独立进度）。settings 用 per-bank 键 `"<key>:<bank>"`，`sizheng` 额外回写旧无后缀键。
- 迁移在 `init_db` 中自动执行且幂等：answer_records CHECK 缺少 `'exam'` 时重建并保留原 id/attempt_id、重建索引；把旧 `wrong_book` 行导入 `wrong_items` 后 `DROP TABLE wrong_book`；`_ensure_bank_columns` 补 `bank` 列（旧行归入 `sizheng`）；`_ensure_progress_table` 把 `progress(id=1)` 重建为 per-bank 表；`_ensure_bank_indexes` 建三个 bank 索引；写入 schema_version 3。
  - ⚠️ **依赖 bank 的索引不能写在 `SCHEMA_SQL` 里**（`executescript` 先于 ALTER TABLE 执行，旧库会报 `no such column: bank`），必须放在 `_migrate_schema` 末尾。
- `init_db(db_path, questions_path=None, now=None, banks=None)`：未给 `banks` 且未给 override 时导入全部题库；给了 `questions_path`/`SZ_QUIZ_QUESTIONS_JSON` 时**只导入默认题库**（测试夹具隔离）；`import_questions()` 内部自行 `BEGIN IMMEDIATE`/`COMMIT`，**调用方不得再包外层事务**。
- 不变式：`question_stats` 始终等于 `answer_records` 聚合（含考试交卷写入的 `mode='exam'` 行）；`selected` 为空串表示未答（考试未答题）。
- 默认数据目录：`XDG_DATA_HOME` 优先；否则 Windows 用 `%LOCALAPPDATA%\sizheng-quiz-v3`，其他平台 `~/.local/share/sizheng-quiz-v3`。`--data-dir` / `SZ_QUIZ_DATA_DIR` 覆盖。运行数据不入库不打包。

### 5.3 模考（`app/exams.py`）

- 组成（v3）：`POST /api/exams` 请求 `{bank?, chapters, duration_minutes, single_count, multi_count}`；`single_count`/`multi_count` 必须**同时提供**，各 0–500 整数、合计 1–500（某一类可为 0）；合计即 `question_count`，占比由数量反算仅作展示；任一不合法 → 400 `invalid_question_count`。兼容旧请求（仅给 `question_count` + 占比）仍走 `allocate_quota` 最大余数法。范围可用题数不足返回 400 `insufficient_questions` 中文缺口提示；已有未过期进行中模考返回 409 `exam_in_progress`；已过期考试先自动交卷（timeout）再创建。所有查询均限定在指定 `bank`。
- 抽题：范围内按题型随机抽 `single_count`/`multi_count` 道后合并打乱（`secrets.SystemRandom`；内部函数允许注入 `rng`）。考试 id：`e_` + 12 hex；标题 `模考 · MM月DD日 HH:MM`。
- **不泄露**：进行中 DTO（`POST /api/exams`、`GET /api/exams/active`、`GET /api/exams/{id}`、`PUT .../answers`）绝不包含 `answer_keys`、`is_correct`、历史作答；仅返回 `selected` 已保存答案、`answered_count`、`remaining_seconds`、`server_time`。
- 计时：`started_at`、`deadline_at = started_at + duration_sec`；任何访问/写入路径发现过期先自动交卷（`submit_reason='timeout'`）。`GET /api/exams/active` 过期时返回 `{exam:null, finalized_exam_id}`。
- 交卷（`POST /api/exams/{id}/submit`，幂等）：未答按错；单选精确/多选集合相等；分数 `round_half_up(correct*100/question_count, 2)`（整数百分位计算）；在 `_finalize_exam` 同一事务内：写 `answer_records(mode='exam', attempt_id='exam:<eid>:<qid>')`、更新 `question_stats`、更新 `exam_answers.is_correct`、错误/未答 upsert `wrong_items`（`exam_wrong=1`；原 mastered 则重新激活并清零连对/阶段）；更新 `exams` 汇总。`wrong_count` 含未答；`score_scale=100`，`score_display` 两位小数字符串。超时的 `elapsed_seconds` 在 DTO/历史中不超过 `duration_sec`。
- 其他端点：`GET /api/exams?limit=20`（仅 submitted，按交卷时间倒序）、`POST /api/exams/{id}/abandon`（仅进行中，删除本场不产生统计/错题；已过期先交卷并 409 `exam_expired`）。答案保存 `PUT /api/exams/{id}/answers` 支持 `selected: []` 清空，单选最多 1 项。

### 5.4 错题本 2.0（`app/wrongbook.py`）

- `wrong_items` 以 qid 为主键：`practice_wrong`/`exam_wrong` 两个来源标记可同时为 1；`status ∈ active|mastered`；计数 `wrong_count`（总错误次数）、`practice_wrong_count`、`exam_wrong_count`、`lapse_count`（重刷答错次数）；掌握进度 `correct_streak`、`mastery_stage`、`review_count`、`last_review_at`、`due_at`；`mastered_at`、`mastered_by ∈ auto|manual`；`last_wrong_selected` 用于错题卡片“你的答案”。
- 常量：`AUTO_MASTER_STREAK = 3`；`REVIEW_INTERVALS = [0, 1200, 43200, 86400, 172800, 345600, 604800, 1296000]`（0、20 分钟、12 小时、1 天、2 天、4 天、7 天、15 天）；`STAGE_FACTORS = {0:1.25, 1:1.05, 2:0.85}`，其他 0.8。
- 风险：阶段 0 → `1.0`；阶段 `s>=1` → `1 - exp(-elapsed / INTERVALS[min(s,7)])`，`elapsed = now - (last_review_at or last_wrong_at)`。`forgetting`（“可能遗忘”）= 阶段 0 或 `risk>=0.5` 或 `due_at<=now`。`error_prone`（“易错”）= `wrong_count>=2` 或 `lapse_count>=1` 或（stats.attempts>=2 且 stats.wrong_count/attempts>=0.5）。mastered 项 risk=0、tags=[]。
- 权重：`(1+2.5*risk) * (1+0.45*min(max(wrong_count-1,0),5)) * (1+0.35*min(lapse_count,4)) * stage_factor`。`weighted_order` 按权重不放回抽取；`limit=0` 全部；`first_qid` 置顶。`build_redo_queue` 建 `redo_rounds` 行（`r_`+12hex），支持 scope `all|exam|practice` 与 rng 注入。
- 状态机（`POST /api/answers`）：
  - `sequential` 答错 → upsert 练习错题（`practice_wrong=1`、计数+1、`last_wrong_*` 更新、`due_at=now`；原 mastered 重新激活清零）；**答对不修改** `wrong_items`（旧“答对即移出”已废弃）。
  - `review` + 可选 `round_id`：`round_first` 由 `redo_round_answers` 判定并写入。首次答对且 active → `correct_streak+1`、`mastery_stage=min(streak,7)`、`review_count+1`、`last_review_at=now`、`due_at=now+INTERVALS[stage]`；`streak>=3` → mastered（auto，`auto_mastered_now=true`）。已 mastered 答对只加 `review_count`。首次答错 → upsert/更新练习错题、`lapse_count+1`、清零连对/阶段、重新激活。非首次（同轮重复作答）→ 正常判分/计次/记录 attempts，但不推进掌握进度；答错只重新激活清零、不累加计数。
  - 响应新增 `wrong_state`（status、来源标记、连对、阶段、`auto_mastered_now`、`streak_counted`、`round_first` 等）；`wrong_book`/`in_wrong_book` = 当前 active。
- `GET /api/wrong-book` 返回 `{count, counts:{exam,practice,mastered,active,all,both}, items（全部 active，按 global_order）, categories:{exam,practice,mastered}}`；DTO 含 stem/selected/answer_keys/stats/错误计数/连对/标签/risk 等。
- `POST /api/wrong-book/master`（active→mastered manual；幂等）、`POST /api/wrong-book/unmaster`（mastered→active，清零连对、`due_at=now`；幂等）。

### 5.5 API 摘要

- 原有：`POST /api/login`、`POST /api/logout`、`GET /api/bootstrap`（含 `bank`/`banks`/`wrong_counts`/`active_exam`）、`GET /api/catalog`（`in_wrong_book`=active）、`GET /api/questions/{qid}`（`stats.in_wrong_book`、`stats.wrong_state`；未作答不返回答案）、`POST /api/answers`、`PUT /api/progress`、`GET /api/wrong-book`、`GET /healthz`。
- 新增：`GET /api/banks`（`{items:[{code,title,order,total,single,multi,available}], default}`）；`POST /api/wrong-book/redo-queue`、`POST /api/wrong-book/master`、`POST /api/wrong-book/unmaster`；`POST /api/exams`、`GET /api/exams/active`、`GET /api/exams`、`GET /api/exams/{id}`、`PUT /api/exams/{id}/answers`、`POST /api/exams/{id}/submit`、`POST /api/exams/{id}/abandon`。
- **bank 参数**：GET 类接口取查询参数 `bank`、POST/PUT 类取请求体 `bank`；非法值 400 `invalid_bank`、缺省回退 `sizheng`。`/api/questions/{qid}`、`/api/answers`、`/api/exams/{id}/...` 不带 bank（qid / exam_id 全局唯一）。
- 页面路由：`/login` 公开；`/`、`/wrong`、`/wrong/redo`、`/exam`、`/exam/take`、`/exam/result/<id>`（`id` 必须匹配 `^e_[0-9a-f]{12}$`，否则 404）返回 `index.html`，未登录 302 `/login?next=…`。
- 所有写接口要求 `Content-Type: application/json`（415）、同源（403）、body ≤8KB（413）。静态资源白名单不变：`/assets/{app.css,login.js,favicon.svg}` 公开，`/assets/app.js` 需登录。CSP 严格：无内联脚本/样式/事件/外链。

### 5.6 口令、会话与安全（未变）

- 配置优先级：`SZ_QUIZ_PASSCODE` > `SZ_QUIZ_CONFIG`（默认 `~/.config/sizheng-quiz/config.json`）> 内置默认口令（`1145141919810`，源码只存 scrypt/pbkdf2 预计算常量）。换口令后旧会话自动失效。
- 登录限速（同 IP 15 分钟 ≥5 次或全局 ≥30 次 → 429）、失败延迟、会话 token 仅存 sha256、`sz_session` HttpOnly + SameSite=Lax、7 天滑动续期、退出删除会话。默认明文 HTTP 仅限可信局域网。

### 5.7 前端（`app/static/`，单 `app.js` IIFE + `app.css`，严格 CSP）

- 路由（History API）：`/` 顺序刷题、`/wrong` 错题本、`/wrong/redo` 智能重刷、`/exam` 模考首页、`/exam/take` 模考作答、`/exam/result/<id>` 成绩回顾。
- `/` 顶栏含“模考”入口与**题库下拉框 `#bank-switch`**（`buildBankSwitch()`，banks<2 时不显示）；所选题库记入 `localStorage['sz_quiz_bank_v1']`；`api()` 对 GET 自动追加 `?bank=`、对有 body 的请求自动注入 `bank`；`switchBank()` 清空进行中的页面状态并重载（若在 `/exam/take` 或成绩页则回 `/`）；`routeTitle()` 用 `bankTitle()`。答错提示进入练习错题，答对提示仍在错题本需智能重刷连对 3 次；401 时将未提交选择写 sessionStorage，重登恢复。
- `/exam`：章节多选（全选/清空）、时长、**单选题数量 / 多选题数量**两个数字输入框（id `exam-setup-single` / `exam-setup-multi`，各 0–500，附快捷 chips `exam-quick-single` / `exam-quick-multi`；注意与作答页已有的 `#exam-multi-count` 区分）、实时预览“本卷共 N 题 = 单选 X 题 + 多选 Y 题”与可用量校验、开始（409 提示）、进行中卡片（剩余时间、继续、放弃确认）、历史成绩列表。
- `/exam/take`：只显示进度与倒计时（题号面板仅区分已答/未答/当前）；选项自动保存（350ms 防抖 + 串行链，保存中/已保存/保存失败重试），切题/暂离/交卷前强制落库；单选覆盖、多选切换、清空；倒计时按服务端校准、≤60s 警示、到 0 自动交卷；刷新/401 后经 `GET /api/exams/active` 恢复；可“暂离”不放弃；绝不显示正误/答案。
- `/exam/result/<id>`：大号百分制分数、等级、正确/错误/未答、用时、超时标记；逐题标注正确答案与你的错误选择；筛选“错题（含未答）/全部/正确”（有错题默认错题）；“再考一次 / 查看考试错题（切到考试页签）/ 返回模考首页”。
- `/wrong`：三页签（考试/练习/已掌握）+ 重刷范围/本轮题数工具栏 + “智能重刷”；卡片标签（易错/可能遗忘、考试/练习）、连对 x/3、题干、你的答案/正确答案、错误/已答次数；“重刷此题”（`first_qid`）、“标记已掌握”；已掌握卡片显示自动/手动与时间、“移回重练”；操作后刷新数据与顶栏计数。
- `/wrong/redo`：进入时 `POST /api/wrong-book/redo-queue` 建轮（或消费预取队列），`round_id` 随 `POST /api/answers` 提交；反馈连对进度、自动掌握、连对清零；同轮“再做一次”不计连对；小结与“再来一轮”；401 pending 保存轮次状态。
- 移动端优先（360–430px）、触控目标 ≥44px、`aria-live` 播报、`prefers-reduced-motion`；已实测 360/390/1280 无横向溢出。

### 5.8 打包与 zipapp 兼容

- 读取随包资源一律 `importlib.resources.files("app")`（`app/data/questions*.json`、`app/static/*`）；不得依赖 `__file__` 或 cwd。测试用 `SZ_QUIZ_QUESTIONS_JSON` 覆盖**默认题库**（仅对 `sizheng` 生效）。
- `app/server.py` `main(argv=None)`：`--help`、`--version`、`--host`、`--port`（默认 `DEFAULT_PORT=8766`）、`--data-dir`、`--session-days`、`--open-browser`、`--no-browser`；端口占用（含 Windows `WinError 10013/10048/EACCES`）打印含 `--port` 的提示并退出 1；`--port 0` 立即 flush `Listening on http://<host>:<port>` + `Data directory: …`（不打印口令）。
- `scripts/build_windows.py`：仅标准库；调用 `sys.executable -m PyInstaller --onefile --console --noupx --name sizheng-quiz --collect-submodules app --add-data app/data;app/data --add-data app/static;app/static scripts/windows_entry.py`；`REQUIRED_FILES` 含两个题库 JSON；默认输出到 `<工作目录>/sizheng-quiz-v3-dist`（与源码目录、旧成品目录均分开）；构建后自检（`--help`、启动、`/healthz`、302、登录、`/api/banks` + 逐题库 `/api/bootstrap?bank=` 校验 764/868）并写 `README.txt`。PyInstaller 已安装在当前 `py` 环境（6.22.3，Python 3.14.7）。
- `scripts/windows_entry.py`：Windows exe 入口；非 `--help/-h/--version` 且未传 `--no-browser` 时追加 `--open-browser`；未指定数据目录时兜底 `SZ_QUIZ_DATA_DIR=%LOCALAPPDATA%\sizheng-quiz-v3`。
- ⚠️ argparse 的 `help=` 会被再格式化一次，字面百分号须写成 `%%%%`（如 `%LOCALAPPDATA%`）。

## 6. 常见改动指南

### 6.1 换口令

- 不改代码：设环境变量 `SZ_QUIZ_PASSCODE` 或写 `~/.config/sizheng-quiz/config.json`（`{"passcode":"..."}`，600），重启即可；旧会话全部失效。
- 改内置默认口令：按原方法（scrypt n=16384,r=8,p=1,dklen=32 + pbkdf2_sha256 600k）生成 4 个 `_DEFAULT_*` 常量替换 `app/auth.py`，同步 `tests/test_acceptance.py` 的 `DEFAULT_PASSCODE`、`scripts/verify_packed_app.py` 的 `DEFAULT_PASSCODE`、`README.md`/`AGENT.md`/Windows README；跑全量测试 → `build_windows.py` → 验证。

### 6.2 改题目/题库

- 改 `docs/source/sizheng_review.txt` 或 `scripts/build_questions.py` → 重跑 `build_questions.py` + `verify_bank.py` + `tests.test_bank` → 重新构建 exe/zipapp。新旧题库以内容哈希为键；inactive 旧题保留历史。

### 6.3 改前后端

- 后端：`app/*.py`；修改考试/错题规则必须同步 `docs/04_exam_and_wrongbook_design.md`、`tests/test_exam_wrongbook.py` 与旧测试中的相关断言。
- 前端：保持严格 CSP 与 `el()` 构建 DOM（禁止 innerHTML/内联样式/事件/外链）；新增路由需同时更新 `app/api.py` 的 `PROTECTED_PAGES`/结果前缀校验与 `app/static/app.js` 的 `ROUTES`。静态资源白名单在 `app/api.py` 的 `ASSET_FILES`。
- 改完跑全量测试（114 项）并重新构建成品。

### 6.4 重新打包与交付

```bash
py -m unittest discover -s tests -q           # 114 tests OK
py scripts/build_windows.py                   # → <工作目录>/sizheng-quiz-v3-dist/{sizheng-quiz.exe, README.txt}
py scripts/pack_source.py --output <工作目录>/sizheng-quiz-src.zip
py scripts/verify_packed_app.py --app <工作目录>/sizheng-quiz-v3-dist/sizheng-quiz.exe   # 可选：对 exe 做黑盒验收
```

- 成品目录为 `<工作目录>\sizheng-quiz-v3-dist\`，源代码在 `<工作目录>\sizheng-quiz-src\sizheng-quiz\`，**不要混放**；旧成品 `C:\Users\songyihao\Desktop\sizheng-quiz-dist\` 保持原样、勿覆盖。
- 更新 README/AGENT 中的成品大小、sha256 与测试记录。

## 7. 已知限制与注意事项

- 单用户单口令，无注册/多用户；无题目解析/收藏/搜索/暗色模式/PWA；错题不提供“直接删除”，只有“已掌握/移回重练”。
- 明文 HTTP 仅可信局域网；登录限速按 TCP 对端 IP；SQLite 面向单用户低并发，未做高并发/并发创建模考压测。
- 同一轮重刷内重复作答不推进连对，防止刷连对；自动掌握需跨 3 轮（或不同 `round_id`）各答对一次。
- 模考进行中 DTO 不含答案，但已登录用户仍可通过原有的 `/api/questions/{qid}` 查看自己历史作答过的题目的答案（原有功能）；页面层在模考作答流程中不调用该接口。若需更强防作弊需另行调整该接口。
- Windows exe 未签名，可能触发 SmartScreen/杀软提示；onefile 启动需解压到 `%TEMP%\_MEI*`（约 1.3s，冷启动可能 3–5s）；`--console` 双击有黑色控制台窗口，关闭即停止服务；强杀可能残留 `_MEI` 目录。
- 真机（iOS Safari/Android Chrome）触控手感、弹窗动画与 200% 缩放建议人工确认；自动化在 Edge headless 390/360 与 1280 宽度完成。
- 旧库迁移用按旧 schema 构造的合成库验证；真实历史 `quiz.db` 首次启动会按同一逻辑自动迁移，建议迁移前备份。
- 默认口令明文仅出现在 README/AGENT/成品 README 与测试脚本中，`app/auth.py` 只存 KDF 常量；`docs/00_*`、`docs/01_*`、`docs/drafts/*` 中的旧口令属历史记录。

## 8. 验收记录（2026-12-22，v3.0）

- 全量测试：`py -m unittest discover -s tests -q` → **Ran 114 tests in 41.155s — OK**（0 失败 0 错误）。新增 `test_banks_are_isolated`、`test_v2_database_migrates_to_v3`、`test_create_exam_by_explicit_counts` 等多题库/新组卷用例。
- Windows exe（v3）：`sizheng-quiz-v3-dist\sizheng-quiz.exe` 11,338,776 字节，sha256 `a5beb1d336bf6c2fab9446d93fcbc60ae7d3486d9550aba6f8be43156d32d9d2`；`build_windows.py` 自检通过（`--help`、启动 0.5s、`/healthz`、未登录 302、登录、`/api/banks` 与逐题库 bootstrap：**sizheng 764 题、history 868 题**）；dist 目录仅含 exe 与 README.txt。
- 旧软件归档：`old-sizheng-quiz/`（原 `sizheng-quiz-dist` 与 `sizheng-quiz-src.zip` 的只读备份，sha256 `66618f9b39c7f60cea49dcabbff6aca055561c5027505d20c6535b06df4a5912`）；原目录未做任何修改。
- v2 历史验收（模考/错题本/浏览器端到端）仍有效，详见上一版记录与 `docs/04_exam_and_wrongbook_design.md`。
- 数据迁移（`%LOCALAPPDATA%\sizheng-quiz` → `sizheng-quiz-v3`）**放在整个任务的最后一步执行**，只读原库、绝不写回原目录。
