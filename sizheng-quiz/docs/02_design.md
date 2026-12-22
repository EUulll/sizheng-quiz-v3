# 《思想道德与法治》刷题 webapp · 功能设计文档（阶段二定稿 v1）

> 2026-12-21。依据 `docs/01_revised_prompt.md`；Lead 合并 `prompt-pm`（产品/交互）与 `prompt-eng`（工程/架构）两份设计稿。
> 状态：**待用户指导**（阶段二交付点，未开始写实现代码）。
> 覆盖：页面与交互、题库数据、哈希规则、数据结构与存储、HTTP API、口令与 cookie 安全、边界情况、验收清单、待确认问题。

---

## 1. 概览与 v1 范围

### 1.1 技术栈与运行方式（定稿）
- **后端**：Python 3.14 标准库 `ThreadingHTTPServer` + `sqlite3`（WAL），零第三方依赖、免联网安装。
- **前端**：原生 HTML/CSS/JS 静态文件（无框架、无构建步骤、无外部资源）。
- **运行**：单进程多线程；`./run.sh` 启动；默认 `--host 0.0.0.0 --port 8765`（手机同 Wi-Fi 直接访问 `http://<本机局域网IP>:8765/`；`--host 127.0.0.1` 或 `SZ_QUIZ_HOST=10.156.37.80` 可收紧暴露面）。启动横幅打印本机可用 URL 与数据目录，**不打印口令**。端口被占时 stderr 明确报错并退出 1（提示改 `--port`），不自动漂移。
- **数据**：题库构建产物 `data/questions.json`（随应用发布，764 题），启动时导入 SQLite；运行期只查询 SQLite，不读 PDF/提取文本。用户数据在 `$DATA_DIR/quiz.db`，默认 `~/.local/share/sizheng-quiz/`（`--data-dir` / `SZ_QUIZ_DATA_DIR` 覆盖，目录 0700）。代码与数据分离。
- **目录结构（拟定）**：
  ```
  app/{server.py,api.py,auth.py,db.py,quiz.py,normalize.py}
  app/static/{login.html,index.html,login.js,app.js,app.css}
  scripts/{build_questions.py,verify_bank.py}
  data/questions.json, data/build_report.json
  docs/source/sizheng_review.txt   # 构建输入（提取文本，已归档，sha256 5ab1fb44…）
  tests/test_*.py; run.sh; README.md; .gitignore
  ```
- **手机访问（默认建议）**：同 Wi-Fi 浏览器打开 `http://<本机IP>:8765/`（当前笔记本 `lc3124-xiaoxinair` 的 WLAN IP 为 `10.156.37.80`，属 DHCP 会变；README 给 `hostname -I` / `ip -4 addr show scope global` 查法）；防火墙示例 `sudo ufw allow from 10.156.37.0/24 to any port 8765 proto tcp`。限制：明文 HTTP 仅限可信家庭/个人热点局域网，勿暴露公网或经 ofalias 暴露；确需 HTTPS 时前置反代并设 `SZ_QUIZ_COOKIE_SECURE=1`。
- **后台运行**：README 给 nohup 方式 + 可选 systemd 用户单元样例（EnvironmentFile 权限 600、无需 root）。

### 1.2 v1 范围
- **做**：单用户口令登录/退出/会话；顺序刷题 764 题（单选+多选，选项 A–E）；每题内容哈希；服务端判分；错题本 + 错题重做 + 自动移除；进度/最近位置/次数持久化；按章节题号或哈希跳转；手机优先响应式界面 + 桌面适配；空态与异常；断网可运行（局域网内无外网即可）。
- **不做**：注册/多用户；收藏、笔记、搜索、排行、计时、模考、随机组卷、只刷未做；多选部分分；解析/答案出处；暗色模式/多语言；手动移出/清空错题；后台与导入界面；PWA 离线缓存；外链资源。
- 注：「断网可用」指不依赖外网；手机与服务器仍需在同一局域网通信。

## 2. 页面与交互（手机优先）

### 2.1 路由与信息架构
- `/login` 登录页（公开；已登录访问 → 302 `/`）：口令换会话。
- `/` 顺序刷题主页（需会话；未登录 302 `/login?next=…`）：单题作答/判分/次数与错题标记/断点续刷；内嵌弹层：跳题面板、退出确认、顺序完成小结。
- `/wrong` 错题本（需会话）：按章分组浏览错题摘要，进入重做。
- `/wrong/redo` 错题重做（需会话）：复用做题页；进入时对当前错题做队列快照，顶栏「错题重做 i/n」；结束小结。
- 前端用 History API 在 `/`、`/wrong`、`/wrong/redo` 间切换视图（支持刷新直达、popstate）；未知路径回 `/`。
- 全局顶栏：做题页第一行左为页面名/「错题重做 i/n」，右「错题本 n」（跳 `/wrong`）+「退出」（二次确认）；第二行「章节 · 题型」+ 进度条 +「已答 x/764」+「跳题」。错题本页顶栏右为「刷题」+「退出」。
- 入口：登录成功默认 `/`；「错题本」在顶栏；错题本「错题重做」→ `/wrong/redo`。

### 2.2 手机竖屏布局（360–430px 宽）
通用：顶栏 sticky；主体纵向滚动、左右 16px；底栏 sticky + safe-area；选项高 56px、其余按钮 ≥48px；桌面端主体/底栏限宽 720px 居中，弹层居中，支持 Tab/Enter、数字键选择。
- **登录页**：无顶栏底栏。单列居中偏上（max 380px）：标题「思想道德与法治」、副标「复习题 · 764 题」、口令框（type=password，16px）、全宽主按钮「进入刷题」、框下错误行。
- **顺序刷题页**：白卡片（圆角 14）：题头行「单选/多选」徽标 +「第五章 第 12 题」+「顺位 332/764」，右侧「已作答 2 次」与可能的「错题」标签；题干 18px/1.7；选项 A–E 整行卡片（字母圆标；多选方形勾选态、单选圆形；上方「已选 n 项」）；判分后选项锁定着色（正确项绿边 ✓、用户错选红边 ✗、未选置灰）+ 反馈卡（首行结论，次行「你的答案 A ／ 正确答案 AC」，错题变化提示）。底部固定三按钮：未提交「上一题｜下一题｜提交」（首题禁上一题、未选禁提交）；已提交「上一题｜再做一次｜下一题」（主按钮在右；末题变「完成」→ 顺序完成小结）。
- **错题本页**：顶栏下第二行「共 n 题 · 按章节分组」+ 主按钮「错题重做」（无错题禁用）。按章分组卡片：首行「多选 · 原题号 12」+「已答 2 次」；次行题干两行省略；末行「你的答案 A · 正确答案 AC」；整卡可点进 `/wrong/redo` 并定位该题；无底栏。空态：「还没有错题／答错的题会自动收进这里」+「去顺序刷题」。
- **错题重做页**：顶栏「错题重做 2/12」+「返回错题本」；主体同做题页；底栏「上一错题｜再做一次｜提交/下一错题」；结束小结「本轮 n 题：答对 a 题已移出，剩余 b 题」+「返回错题本」「继续顺序刷题」。
- **跳题面板**（手机底部上滑 / 桌面弹窗）：标题「跳转题目」；分段「按章节题号」（章节选择 + 题型[单选/多选] + 数字题号 + 提示「本章单选共 40 题（1–40）」+「跳转」）与「按哈希」（输入 16 位哈希或唯一前缀 +「跳转」）；下方折叠「进度概览」列各章已答/总数。错误行内提示、不关面板：「请输入题号」／「本章单选共 40 题，请输入 1–40」／「未找到对应题目，请检查哈希是否完整」／「该前缀匹配多道题，请粘贴完整哈希」。

### 2.3 核心流程与状态
- **作答**：点选项切换选中（单选互斥、多选可多选）；点「提交」→ `POST /api/answers` 服务端判分 → 选项锁定着色 + 反馈卡 + 次数/错题/顶栏计数即时刷新。不自动翻页。「再做一次」清空选择与反馈进入可重选状态，再次提交才计数（会再 +1）。
- **翻页/跳过**：「上一题/下一题」随时可用（首末边界禁用）；未提交离开不保存选择、不计数、不改进度；回看已答题显示最近一次提交结果与反馈（锁定）。提交/上一题/下一题/跳题都会 `PUT /api/progress` 保存最近位置。
- **断点续刷**：打开 `/` 以服务端最近位置渲染该题并恢复最近一次已提交结果；无记录 → 绪论单选第 1 题。
- **次数**：题头右侧与错题本展示；0 次显示「未作答」灰字，否则「已作答 n 次」；顺序与错题重做合并计数；每次提交判定 +1（含重复作答/再做一次）。
- **错题即时反馈**：以最近一次作答结果为准。答错 →「✗ 回答错误 · 已加入错题本」（已在则「仍在错题本」）、题头「错题」标签、顶栏计数 +1；答对 →「✓ 回答正确」，若该题已在错题本（无论顺序还是重做答对）→「已移出错题本」，标签消失，顶栏 −1；之后再答错重新入本。重做答对后本轮队列保留并标「已移出」。
- **跳转**：成功后关面板落到目标题并更新最近位置；不改次数与作答记录；丢弃未提交选择。哈希不区分大小写，支持完整 16 位或唯一前缀（在 catalog 中匹配，多匹配报错）。
- **视觉**：主色蓝 #2457C5 / 浅底 #EEF3FF；背景 #F6F8FB；卡片白；正文 #111827；对绿 #15803D/#ECFDF5（✓ 回答正确）；错红 #B91C1C/#FEF2F2（✗ 回答错误）；错题橙 #B45309/#FFFBEB；不单靠颜色表意（图标+文字），对比度 ≥4.5:1；系统字体栈、内联 SVG/字符图标；150–200ms 过渡并尊重 reduced-motion；不禁缩放、输入 16px；语义 button/aria-pressed、aria-live 播报判分。
- **未登录/失效**：未登录访问受保护页面 → 302 `/login?next=…`，登录成功回原页；已登录访问 `/login` → `/`；操作中 401 → 提示「登录已过期，请重新输入口令」，保留未提交选择，重新登录后仍在当前题。登录失败「口令不正确，请重试」；限速「尝试次数过多，请稍后再试」。
- **首次进入无进度**：轻提示「从绪论第 1 题开始 · 答错自动进入错题本」，首次提交或关闭后消失。
- **顺序完成**：末题「完成」→ 小结「已答 764/764 · 错题 n 题」+「查看错题本」「回到第 1 题」。
- **提交失败**：「提交失败，答案未保存，请稍后重试」，保留选择、不计数、不锁定；提交中禁用按钮防双击。
- 其他：长题干/选项自然换行不截断，内容底部留 80px 防底栏遮挡；未知路由回 `/`；重复题按各自哈希独立记录。

## 3. 题库整理与静态数据规格

### 3.1 来源与构建
- **构建输入**：`docs/source/sizheng_review.txt`（由用户 PDF 提取的文本，111 页；sha256 `5ab1fb44ba8a8064ab95881b247013436c5ffe788a69a6e969c02e923b445564`，已归档进仓库）；构建报告记录 input_sha256。
- **命令**：`python3 scripts/build_questions.py --input docs/source/sizheng_review.txt --output data/questions.json --report data/build_report.json`（仅标准库，复用 `app/normalize.py`）；`scripts/verify_bank.py` 读 `data/questions.json` 复核。
- **预处理**：去换页符 0x0C；删纯页码行（1–3 位数字独占一行；实测第六章多选 71–80 答案表被页码 110 与换页打断、36 题选项 C/D 间有页码 103，须先删）；统一换行。
- **切块**：按章标题（绪论（40）…第六章…（180））分题目区与含「（答案）」的答案区；区内按「一、单项选择题（N 题）」「二、多项选择题（M 题）」切节。
- **题目块解析**：题首「数字、」；选项行「A–E + 空白 + 文本」；其余行为上一题干/选项续行。显示文本只做必要清理：合并物理换行（前一行尾与后行首同为 ASCII 字母数字时以单空格连接，否则直接拼接）；去页码；去紧邻中文字符之间的排版空格（「成就事业 的」→「成就事业的」）；保留「( )」内空格与中文标点。
- **答案块解析**：题号行取整数序列，紧随答案行取 token 序列配对（先删页码/换页，兼容分页打断）；答案字母去重升序。

### 3.2 静态数据 questions.json
- 顶层：`{schema:1, bank_version(题目列表规范化后的 sha256), source:{input_sha256, expected_total:764, expected_single:445, expected_multi:319}, chapters:[{code:"intro",title:"绪论",order:0,count:40},…], questions:[…]}`。
- 单题：`id`（§4）、`type`（single|multi）、`chapter_code`、`chapter_title`、`chapter_order`(0–6)、`section_order`(0 单选/1 多选)、`number`（原题号）、`global_order`(0–763)、`stem`、`options`（`[{key:"A",text:"…"}]`，长度 4 或 5）、`answer_keys`（升序，如 `["A"]` / `["A","C","D"]`）、`source_ref`（如 "绪论/单选/1"）。
- 示例（绪论/单选/1）：id=`b6aa660f43fccc8f`，type=single，chapter_code=intro，chapter_order=0，section_order=0，number=1，global_order=0，stem="我们所处的新时代，是中国特色社会主义( )，也是大学生成长成才、成就事业的好时代。"，options=[A 新时代, B 新时期, C 新阶段, D 新征程]，answer_keys=["A"]，source_ref="绪论/单选/1"。
- **5 选项题**：题库有 8 道多选题为 A–E 5 个选项（答案均 ABCDE）：第五章多选 29、60；第六章多选 16、19、24、36、43、74（提取文本 8 处 E 选项、8 处 ABCDE 一一吻合）。逐题校验按「4 或 5 个选项」，界面选项控件支持 A–E。

### 3.3 逐题校验（硬错误 → 退出非 0、不产出；提示类 → 只写报告）
- 题量 764（单选 445 / 多选 319）；各章 40/80/100/100/94/170/180；各节题号连续 1..N 无缺重；答案编号集合 == 题目编号集合；选项数 ∈{4,5} 且字母自 A 连续；题干与各选项非空；同题选项规范化后两两不同；答案键 ⊆ 选项键，单选恰 1 个、多选 ≥2 个（8 道全选 ABCDE 属正常）；id 唯一、global_order 连续。
- 报告输出：输入/输出 sha256、各项计数、5 选项题清单、完全重复题候选、无法归类行等异常。

### 3.4 重复题与碰撞
- 不删题、不改题（严格照录原 PDF）。若多题规范化内容完全相同 → 按原始顺序：首个 base id，其后 base+"-2"、"-3"…（qid 形如 16 位十六进制，可选 `-数字` 后缀）；次序锚定原始顺序，重建/改展示顺序后缀不变；报告显式列出。
- 若不同内容发生前 16 位碰撞（概率 ~1.6e-14）→ 构建报错，提示加长前缀。
- 疑似错答案/重复题：照录 + 报告内部标注，不擅自改题。

## 4. 每题哈希规范化算法（v1）
- **参与字段与顺序（固定）**：`v=1`、`t`（single|multi）、`s`、`o`（按原字母顺序的规范化选项文本数组）、`a`（答案键升序拼接如 "ACD"）。不含题号、章节、section_order、global_order、source_ref、页码、显示空白。
- **`norm(x)`**：① Unicode NFKC；② 删除全部 Unicode 空白（U+0020、U+3000、换行、制表、U+00A0 等）；③ ASCII 字母转小写；④ 保留所有标点。
- **载荷**：`json.dumps({"v":1,"t":t,"s":norm(stem),"o":[norm(x) for x in opts],"a":"".join(sorted(ans))}, ensure_ascii=False, separators=(",",":"))`，键按 v,t,s,o,a 插入顺序，UTF-8 无 BOM。
- **哈希**：`h = sha256(payload).hexdigest()`；`id = h[:16]`（64 bit；764 题碰撞概率 ~1.6e-14，构建时校验唯一）；完整 h 只用于排障，不出现在 API。
- **固定测试向量（绪论/单选/1）**——按本规范计算（NFKC 会把全角逗号 `，` 转半角 `,`）：
  - payload = `{"v":1,"t":"single","s":"我们所处的新时代,是中国特色社会主义(),也是大学生成长成才、成就事业的好时代。","o":["新时代","新时期","新阶段","新征程"],"a":"A"}`
  - sha256 = `b6aa660f43fccc8fcd1db9096d2e260940f76309d6c71f1bbd31f343102db0d0` → id = `b6aa660f43fccc8f`
  - 合并说明：prompt-eng 草稿示例 id `ccd6a1f21a9072df` 未对全角逗号做 NFKC，与规范不一致；以本核定向量为准（实现时用单测钉死）。
- **稳定性验证**：单测钉死上例；同输入两次构建输出字节一致；题干/选项加换行、多空格、全角括号、页码后哈希不变；改题干、任一选项、答案、题型、选项顺序 → 哈希必变；打乱题序重建后全部 id 集合不变。

## 5. 数据结构与 SQLite 存储
- 时间一律 INTEGER Unix 秒；连接 PRAGMA：`journal_mode=WAL`、`foreign_keys=ON`、`synchronous=NORMAL`、`busy_timeout=5000`。
- 表（概要）：
  - `schema_version(version PK, applied_at)`
  - `settings(key PK, value)`：bank_version、question_count、imported_at
  - `auth(id PK CHECK(id=1), kdf, params_json, salt BLOB, dk BLOB, updated_at)`
  - `sessions(token_hash PK, created_at, last_seen_at, expires_at, ip, user_agent)`，索引 expires_at
  - `login_failures(id PK AUTOINCREMENT, ip, attempted_at)`，索引 (ip, attempted_at)、(attempted_at)
  - `questions(id PK, type CHECK(single|multi), chapter_code, chapter_title, chapter_order, section_order, number, global_order, stem, options_json, answer_keys, source_ref, active DEFAULT 1, imported_at)`；索引 (active, global_order)、(chapter_code, section_order, number)
  - `answer_records(id PK AUTOINCREMENT, qid REFERENCES questions, mode CHECK(sequential|review), selected, is_correct CHECK(0|1), answered_at, attempt_id UNIQUE)`；索引 qid
  - `question_stats(qid PK, attempts DEFAULT 0, correct_count DEFAULT 0, wrong_count DEFAULT 0, last_correct, last_selected, last_answered_at)`：提交事务内增量维护，可由 answer_records 聚合重建/校验
  - `wrong_book(qid PK, added_at, last_wrong_at, wrong_count DEFAULT 0)`：行存在 = 在错题本
  - `progress(id PK CHECK(id=1), last_qid REFERENCES questions, last_mode DEFAULT 'sequential', updated_at)`：单行最近位置
  - `events(id PK AUTOINCREMENT, ts, kind, qid, mode)`：kind ∈ login_ok/login_fail/logout/submit/jump/bank_import/startup；不存口令/cookie/请求头
- **首次启动**：建数据目录(0700) → 建库建表（按 schema_version 幂等）→ 事务内导入 questions.json（按 id upsert；JSON 不存在的旧题 active=0 保留历史；bank_version 变化记事件）→ 按配置口令派生/更新 auth（口令变更则删全部会话）→ 确保 progress 单例行。
- **数据文件** `$DATA_DIR/quiz.db`。备份 = 停服后复制 quiz.db（含 -wal/-shm，或先 `PRAGMA wal_checkpoint(TRUNCATE)`）；回滚 = 停服 → 换回文件 → 启动；重置 = 停服 → 移走/删除 db → 启动（自动重建题库、空进度）。README 写命令。
- **一致性**：question_stats.attempts == 该 qid 的 answer_records 条数；wrong_book 行存在 ⇔ question_stats.last_correct=0 且 attempts>0（按最近一次结果）。

## 6. HTTP API
- 约定：JSON UTF-8；成功 200；错误 `{"error":{"code","message"}}`；除 `POST /api/login`、`GET /healthz` 外均需有效会话，否则 401（浏览器导航 HTML 时 302→`/login?next=…`）。写接口须 `Content-Type: application/json`（否则 415），并校验 Origin（若存在须同源）/`Sec-Fetch-Site` 非 cross-site（否则 403，作为 SameSite=Lax 外的 CSRF 纵深）；请求体上限 8KB（413）；提交带 `attempt_id`（UUID）幂等。

| 方法 | 路径 | 鉴权 | 请求 | 响应 |
|---|---|---|---|---|
| POST | `/api/login` | 公开 | `{"passcode"}` | 200 `{"ok":true,"expires_at"}` + Set-Cookie sz_session；401 口令错误；429 限速（Retry-After） |
| POST | `/api/logout` | 需登录 | — | 200 `{"ok":true}` + 清 cookie，删当前会话 |
| GET | `/api/bootstrap` | 需登录 | — | 200 `{"bank":{version,total:764,single:445,multi:319,chapters:[{code,title,order,count}]},"progress":{last_qid,last_mode,updated_at},"wrong_count","attempt_total","server_time"}`（不含答案） |
| GET | `/api/catalog` | 需登录 | — | 200 `{"items":[{id,chapter_code,section_order,number,type,global_order,active,attempts,last_correct,in_wrong_book}]}`（按 global_order；无题干无答案；供跳题、错题列表、进度、已答统计） |
| GET | `/api/questions/{qid}` | 需登录 | — | 200 `{"question":{id,type,chapter:{code,title,order},section:{order,label},number,global_order,stem,options:[{key,text}]},"stats":{attempts,correct_count,wrong_count,in_wrong_book},"last_attempt":{selected,is_correct,answer_keys,answered_at}\|null}`；未作答不返回 answer_keys，已作答回显最近结果与正确答案；未知/未激活→404 |
| POST | `/api/answers` | 需登录 | `{"qid","mode":"sequential"\|"review","selected":["A",…],"attempt_id":"uuid"}` | 200 `{qid,mode,is_correct,selected,answer_keys,attempts,wrong_book,idempotent}`；400 非法 mode/selected（空、非选项键、非 A–E）；404 未知 qid；同 attempt_id 重放返回首次结果不重复计数（`idempotent=true`） |
| PUT | `/api/progress` | 需登录 | `{"qid","mode"}` | 200 `{last_qid,last_mode,updated_at}`；404 未知 qid；不改次数/作答记录 |
| GET | `/api/wrong-book` | 需登录 | — | 200 `{"items":[{id,chapter_code,section_order,number,type,added_at,last_wrong_at}],"count"}` |
| GET | `/healthz` | 公开 | — | 200 `{"ok":true}`（无业务数据） |

- **判分在服务端**：单选 selected == 唯一答案键；多选 `set(selected) == set(answer_keys)`（漏选、多选均错）；selected 先转大写、去重、升序并校验属于该题选项键；答案键只存服务端，未作答前不暴露。
- **静态页面/资源**：`GET /login` 与登录页资源公开；`GET /`、`/wrong`、`/wrong/redo` 与 app 资源需会话（无会话 302→`/login?next=…`）；静态资源白名单映射（不拼路径、无目录列表）；未匹配 404、方法不符 405+Allow。
- **响应头**：`X-Content-Type-Options: nosniff`、`Referrer-Policy: no-referrer`、`Cache-Control: no-store`（/api 与受保护资源）、CSP `default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'`（无内联脚本、无外链）。

## 7. 身份口令与 cookie 会话安全
- **配置优先级**：环境变量 `SZ_QUIZ_PASSCODE` > 本地配置文件 `SZ_QUIZ_CONFIG`（默认 `~/.config/sizheng-quiz/config.json`，权限 600，不入仓库）> 默认口令 `1145141919810`（保证开箱可用）。源码、前端、data/、README 均不出现明文；日志不打印口令。
- **口令存储**：16 字节随机盐；`hashlib.scrypt(passcode, salt, n=16384, r=8, p=1, dklen=32, maxmem=64MiB)`；若 OpenSSL 不支持则回退 `pbkdf2_hmac("sha256", 600000)`；auth.kdf/params_json 记录算法，校验用 `hmac.compare_digest`。启动时用配置口令校验已有 auth 行，不一致则重算更新并删除全部会话。
- **登录限速**：失败写 login_failures；同 IP 15 分钟 ≥5 次或全局 15 分钟 ≥30 次 → 429 + Retry-After（窗口剩余秒）；限速期间响应前延迟 0.5s→1s→2s（按窗口失败数，测试可配 0）；错误口令也执行一次 KDF 以避免时序差异；成功登录清除该 IP 失败记录。
- **会话**：token = `secrets.token_urlsafe(32)`（256 bit）；DB 仅存 `sha256(token)` hex 作 token_hash；有效期默认 7 天（`SZ_QUIZ_SESSION_DAYS`/`--session-days` 可配）；**滑动续期**——已认证请求若距上次使用 ≥3600 秒则更新 last_seen_at、expires_at=now+7d 并重发 Set-Cookie；now ≥ expires_at 即失效并删行。退出：删当前会话行 + Set-Cookie 置空 Max-Age=0（其他设备会话不受影响）。定期清理过期会话与 30 天前失败记录。
- **Cookie**：`sz_session=<token>; HttpOnly; SameSite=Lax; Path=/; Max-Age=604800`；默认不加 Secure（本机/局域网 HTTP），仅 `SZ_QUIZ_COOKIE_SECURE=1`（HTTPS 反代）时加；不设 Domain。
- **日志与错误**：仅记 时间/方法/路径（无查询串）/状态/耗时，不记请求头、Cookie、Body；登录与异常不打印口令；500 统一 `{"error":{"code":"internal"}}`，堆栈只进 stderr。

## 8. 并发、错误处理、备份与测试验收
- **并发**：每请求新连接；提交事务 `BEGIN IMMEDIATE` 包住「attempt_id 幂等查询 → 插 answer_records → 更新 question_stats → 按对错 upsert/delete wrong_book → 写 event」；多设备并发写进度后写覆盖（接受）；WAL 下读不阻塞写。
- **错误处理**：JSON 解析失败 400；qid 白名单（16 位十六进制，可选 `-数字` 后缀）；BrokenPipe/ConnectionReset 静默；SIGINT/SIGTERM 触发 `server.shutdown()` 并关连接；SQLite 异常→500+日志；端口冲突 stderr 提示并退出 1。
- **自动化测试**（`python3 -m unittest discover -s tests -v`，全标准库）：
  1. 哈希/规范化：固定向量 绪论/单选/1 → `b6aa660f43fccc8f`；换行、多空格、全角括号、页码不影响；改内容、选项顺序、答案、题型必变；打乱题序重建不变。
  2. 构建脚本：对归档文本断言 764/445/319、各章计数、恰 8 道 5 选项且答案均 ABCDE、答案键属于选项、单选 1 项/多选 ≥2 项、id 唯一、两次构建字节一致；重复题后缀规则单测。
  3. HTTP 集成（临时数据目录 + `--port 0` 起真实服务 + urllib+CookieJar）：未登录 `/`→302、`/api/*`→401；错口令 401 累计 5 次→429，成功后清零；Set-Cookie 含 HttpOnly/SameSite=Lax/Path=/；单选多选判分（漏选、多选、乱序 "CA" 视同 "AC" 正确）、非法字母 400；每次提交 attempts+1（含 review）、未提交不计；答错入错题本、review 答对移除、再答错重新入本、顺序答对旧错题也移除；同 attempt_id 重放不重复计数；PUT progress 不改次数；重启服务（新实例同数据目录）后旧 cookie 仍有效，进度/次数/错题一致；过期（短有效期配置）与退出后旧 cookie 均 401；question_stats 与 answer_records 聚合一致。
  4. 离线：扫描 app/ 与 data/questions.json 无 http(s) 或协议相对外链（测试内 localhost 除外）、无第三方 import。
  5. 手工验收清单（README）：默认启动 → 登录 → 手机同 Wi-Fi 访问 → 刷题 → 错题重做 → 重启服务与浏览器核对；交付附命令与输出。
- **验收操作路径（390×844 或真机）**：
  1. 按 README 启动访问 `/`：被带到登录页；直接访问 `/wrong` 也被拦截。
  2. 输错口令见「口令不正确，请重试」；输 `1145141919810` 进入「绪论 · 单选 第 1 题」，进度 0/764、次数「未作答」，上一题/提交禁用。
  3. 选一项提交：红色「✗ 回答错误」+正确答案，题头「错题」标签，次数「已作答 1 次」，顶栏「错题本 1」；点「下一题」。
  4. 第 2 题选对提交：绿色「✓ 回答正确」，次数 1；点「上一题」回第 1 题仍是上次结果且选项锁定；点「再做一次」可重选。
  5. 点「跳题」：题号 999、乱填哈希分别报范围错误与未找到；跳到「第一章 · 多选 · 第 1 题」不改次数/进度。
  6. 多选只选部分提交：判错并进错题本；「再做一次」选齐提交：判对并提示「已移出错题本」，顶栏计数 −1。
  7. 刷新、关开浏览器（cookie 未过期）免登录回到最近位置；重启服务后进度、次数、错题一致。
  8. 进错题本：按章分组显示摘要/你的答案/正确答案/次数；「错题重做」答对一题见「已移出」提示、顶栏 −1；返回少一题；全部答对至空见「还没有错题」空态。
  9. 顶栏「退出」并确认 → 回登录页，再访问 `/` 被拦截；重新登录后进度不变。
- **对应 prompt 验收**：全新环境按 README 启动即可访问；断网可运行（局域网无外网）；未登录无法访问数据；重启服务与浏览器后状态一致；重新生成题库后同题哈希不变；题量/选项/答案与原 PDF 核对无误（764/445/319，8 道 5 选项）。

## 9. 待用户确认（可随「继续」一并回复；不回复按括号默认）
1. **手机访问方式**：默认同 Wi-Fi 局域网直连（服务默认监听 `0.0.0.0:8765`，手机开 `http://<本机IP>:8765/`；可 `SZ_QUIZ_HOST=127.0.0.1` 收紧或只绑 WLAN 卡 `10.156.37.80`）。这是明文 HTTP，仅限可信局域网；不要暴露公网/ofalias。（默认接受）如要公网访问请另说。
2. **会话有效期**：滑动续期（用着就一直有效；闲置 7 天过期）vs 固定 7 天到期重登。（默认滑动续期 7 天）
3. **端口 8765** 冲突时快速失败并提示 `--port`，不自动换端口。（默认）
4. **交互口径**：单选/多选都点「提交」统一判分（不点选项即判）；未提交允许「下一题」跳过；顺序和错题重做答对旧错题都会自动移出错题本；错题重做队列进入时快照；不提供手动移出/清空错题；「再做一次」可重答且再次提交计次；哈希跳转支持完整 16 位或唯一前缀（不区分大小写）；顺序刷题可用上一题/下一题回看。（默认如上）
5. **口令**：应用默认用 `1145141919810` 开箱可用，但源码/前端/README 不出现明文，可用环境变量或 `~/.config/sizheng-quiz/config.json` 覆盖。（默认）原 prompt 中的明文保留在 docs 中作为需求记录。
6. **备份/数据位置**：数据在 `~/.local/share/sizheng-quiz/quiz.db`，备份=停服复制文件，重置=删文件重启。（默认）
7. 自动选端口与 systemd 常驻：默认**否**（端口冲突失败提示；README 只给样例，不自动安装）。
