# 刷题 app（sizheng-quiz v3.0）

手机优先的刷题网页应用，内置**两套彼此独立的题库**：《思想道德与法治》764 题、《中国近现代史纲要》868 题。包含 **顺序刷题、模考（自动组卷 + 计时 + 交卷判分）、错题本 2.0（考试错题 / 练习错题 / 已掌握 + 智能重刷）**。不依赖原 PDF、不依赖外网、无需安装第三方 Python 依赖。进度、错题本、模考成绩按题库分别保存。

## 交付物（打包程序与源代码分开存放）

| 项 | 位置 | 说明 |
|---|---|---|
| Windows 可执行程序（成品，v3） | `<工作目录>\sizheng-quiz-v3-dist\sizheng-quiz.exe` | 单文件（PyInstaller onefile，约 10.8 MiB），内置服务端、前端与两套题库；双击即可运行 |
| 成品使用说明（v3） | `<工作目录>\sizheng-quiz-v3-dist\README.txt` | 面向最终用户的中文使用说明 |
| 源代码目录 | `<工作目录>\sizheng-quiz-src\sizheng-quiz\` | 完整源码、测试、构建脚本与交接文档 |
| 旧软件归档（只读备份） | `<工作目录>\old-sizheng-quiz\` | `dist/sizheng-quiz.exe`（11,231,061 字节，sha256 `66618f9b…5912`）、`dist/README.txt`、`sizheng-quiz-src.zip`、`README.txt` |
| 旧版成品（保持原样） | `C:\Users\songyihao\Desktop\sizheng-quiz-dist\sizheng-quiz.exe` | 端口 8765、数据目录 `sizheng-quiz`；与新版互不冲突，勿覆盖 |
| 兼容单文件（Linux/macOS） | `scripts/build_app.py` 生成 `sizheng-quiz.app`（Python zipapp） | 需要本机 Python 3；`py scripts/build_app.py` 默认输出 `~/Executable/App/sizheng-quiz.app` |

## 快速开始（Windows 可执行程序）

1. 双击 `sizheng-quiz-v3-dist\sizheng-quiz.exe`（首次运行若出现 SmartScreen 提示，选择“更多信息 → 仍要运行”）。
2. 程序会启动本地服务并自动用默认浏览器打开 `http://127.0.0.1:8766/`（黑色控制台窗口是服务窗口，关闭即停止服务，或按 `Ctrl+C` 退出）。
3. 首次打开跳到登录页，输入默认口令：**`1145141919810`**。登录成功后浏览器保存 cookie，默认 7 天滑动有效。
4. 页面顶部中间的**题库下拉框**可切换“思想道德与法治 / 中国近现代史纲要”，程序会记住上次选择。
5. 手机访问（同一 Wi-Fi）：查看电脑局域网 IP（`ipconfig` 的 IPv4 地址），手机浏览器打开 `http://<电脑IP>:8766/`。若 Windows 防火墙弹窗，请允许“专用网络”。
6. 运行数据保存在 `%LOCALAPPDATA%\sizheng-quiz-v3\quiz.db`（与旧版 `%LOCALAPPDATA%\sizheng-quiz` 完全隔离）。

常用命令行参数（`sizheng-quiz.exe --help`）：

| 选项 | 默认值 | 说明 |
|---|---|---|
| `--host` | `0.0.0.0` | 监听地址；仅本机使用可设 `127.0.0.1`（手机不可达） |
| `--port` | `8766` | 监听端口；`0` 表示由系统随机选端口（启动横幅打印实际端口）；端口被占用时退出码 1 |
| `--data-dir` | Windows：`%LOCALAPPDATA%\sizheng-quiz-v3`；macOS/Linux：`${XDG_DATA_HOME:-~/.local/share}/sizheng-quiz-v3` | 运行数据目录（`quiz.db`） |
| `--session-days` | `7` | 登录会话有效期（天，支持小数） |
| `--open-browser` / `--no-browser` | Windows 成品默认自动打开浏览器 | 启动后自动打开本机页面 / 禁止自动打开；环境变量 `SZ_QUIZ_OPEN_BROWSER=1` 也可开启 |
| `--help` / `--version` | — | 用法 / 版本（当前 `sizheng-quiz 3.0.0`） |

其他环境变量：`SZ_QUIZ_PASSCODE`（覆盖口令）、`SZ_QUIZ_CONFIG`（默认 `~/.config/sizheng-quiz/config.json`，内容 `{"passcode":"..."}`）、`SZ_QUIZ_DATA_DIR`、`SZ_QUIZ_HOST`、`SZ_QUIZ_PORT`、`SZ_QUIZ_SESSION_DAYS`、`SZ_QUIZ_COOKIE_SECURE=1`（HTTPS 反代时加 Secure）。

## 功能

### 题库与切换
- **两套独立题库**：`sizheng`（思想道德与法治，764 题：绪论 + 第一至六章，单选 445 / 多选 319）与 `history`（中国近现代史纲要，868 题：ch1–ch10，单选 489 / 多选 379）。题库静态数据分开存放为 `app/data/questions.json` 与 `app/data/questions_history.json`，题目 id 为内容哈希、跨题库唯一。
- 顶栏题库下拉框即时切换；**进度、错题本、模考成绩与历史均按题库隔离**，切换不会互相影响。

### 顺序刷题
- 按题库原始顺序逐题作答；显示章节、题型、位置（`顺位 n/总数`）、`已答 x/总数` 与进度条。
- 每题内容哈希（SHA-256 前 16 位，如思政绪论单选第 1 题 = `b6aa660f43fccc8f`），进度、次数、错题本均以哈希为键；跳题面板支持“章节 + 题型 + 题号”或“哈希（完整或唯一前缀）”。
- 服务端判分：单选精确匹配；多选所选与标准答案集合完全一致才算对（漏选、多选算错；思政题库含 8 道 A–E 5 选项题）。提交后展示正误与正确答案，每次提交计 1 次；「再做一次」可重选重答。
- 答错 → 进入 **练习错题**；答对不会立刻移出错题本（旧规则“答对即移出”已被错题本 2.0 取代），而是提示去“智能重刷”连续答对 3 次以自动掌握。

### 模考
- **自动组卷**：用户自定义 **章节范围**（可多选章节）、**考试时间**（1–300 分钟），并**直接指定单选题数量与多选题数量**（各 0–500，合计 1–500；某一类可填 0，例如只考单选）。页面实时预览“本卷共 N 题 = 单选 X 题 + 多选 Y 题”并与范围内可用题量对比；服务端按数量校验题量是否足够，在范围内随机抽题并打乱顺序；不足时提示具体缺口。
  - 修复了旧版的问题：题量较少时无论怎么调题型占比，总有一类无法满足最低数量要求。
  - 服务端仍兼容旧请求（仅给题目总数 + 占比），但界面已统一为按数量组卷。
- **作答页面**：只显示作答进度（已答 x/n、当前题号、进度条、可展开题号面板，仅区分已答/未答/当前）与剩余倒计时（按服务端时间校准，最后 60 秒警示），**不显示正误、正确答案或历史对错**。选项自动保存（可修改、清空），刷新页面或重新登录后恢复进行中的考试和已保存答案；可“暂离”返回模考首页（时间照走）。
- **交卷**：可手动交卷（确认弹窗提示未答题数）；倒计时归零自动交卷（标记“超时自动交卷”）；未作答按错误计并进入考试错题。最多同时保留一场进行中的模考，可放弃（不产生统计与错题）。
- **成绩与回顾**：交卷后显示百分制成绩（满分 100，保留两位小数）、正确/错误/未答数、用时、逐题“你的答案 / 正确答案 / 正误”回顾；默认筛选“错题（含未答）”，可切换“全部 / 正确”；历史成绩可随时回看。
- 模考错误题进入错题本的 **考试错题** 分类；历史成绩与进行中模考均持久化在服务端。

### 错题本 2.0（新增与重构）
- **分类**：页面分为 **考试错题**（模考交卷后的错误/未答题）、**练习错题**（顺序刷题、智能重刷中答错的题）与 **已掌握** 三个页签并显示数量；同一题可同时属于考试错题与练习错题（待重刷总数按题目去重）。
- **自动掌握**：在“智能重刷”中 **连续答对 3 次**（跨轮累计，同一轮内重复作答只计一次）自动归入“已掌握”（标记“自动掌握”）；重刷答错则连对清零。已掌握题不再出现在智能重刷队列中，但仍可在“已掌握”页签查看题干与答案；若之后在顺序刷题、重刷或模考中再次答错，会自动重新激活为未掌握错题。
- **手动掌握**：任意未掌握错题可点击“标记已掌握”（标记“手动掌握”）；在“已掌握”页签可点击“移回重练”恢复为待重刷。
- **智能重刷（加权随机 + 艾宾浩斯遗忘曲线）**：
  - 遗忘风险：阶段 0（新错/刚答错）风险最高（1.0）；之后随复习阶段按 `1 - exp(-距上次复习时间 / 间隔)` 递增，间隔依次为 20 分钟、12 小时、1 天、2 天、4 天、7 天、15 天。
  - 权重同时叠加历史错误次数、重刷答错次数（失误次数）与复习阶段；**易错题、可能遗忘的题权重更高**，在随机队列中更容易入选且更靠前。卡片上以“易错”“可能遗忘”标签提示。
  - 每轮可按“全部 / 仅考试错题 / 仅练习错题”范围和“10 / 20 / 50 / 全部”题数生成队列；可在卡片上“重刷此题”把指定题目固定在队首；每轮队列快照保存在服务端（`round_id`）。
  - 重刷提交后即时反馈正误、连对进度（`x/3`）、自动掌握提示或“连对清零”提示；轮次结束显示本轮答对、自动掌握与剩余数量。
- 原错题数据自动迁移为“练习错题”（待重刷、未掌握），不丢失历史。

### 登录与安全
- 口令校验在服务端；默认口令不写死在源码/前端（服务端存 scrypt 加盐哈希；可环境变量/本地配置覆盖）；登录失败限速（同 IP 15 分钟 ≥5 次或全局 ≥30 次 → 429）；会话 token 仅存 sha256，cookie `sz_session` 为 HttpOnly + SameSite=Lax + Path=/，7 天滑动续期，退出即失效。
- 未登录页面跳 `/login?next=…`（含 `/exam`、`/exam/take`、`/exam/result/<id>`），API 返回 401；写接口要求 JSON + 同源校验 + ≤8KB；严格 CSP（`script-src 'self'; style-src 'self'`，无内联脚本/样式/事件/外链）。
- 服务端判分与计时：作答中的模考接口不返回任何答案/正误字段，成绩与回顾仅在交卷后返回。
- **不做**：注册/多用户、主观题、题目解析、收藏、排行榜、错题手动删除、PWA 离线缓存、暗色模式。

## 数据、备份与重置

- 运行数据文件：Windows 为 `%LOCALAPPDATA%\sizheng-quiz-v3\quiz.db`，macOS/Linux 为 `~/.local/share/sizheng-quiz-v3/quiz.db`（SQLite WAL）。题库静态数据随程序内置（`app/data/questions.json` 与 `app/data/questions_history.json`），运行期不读 PDF/提取文本。
- 数据库 schema v3：`questions` / `exams` / `redo_rounds` 增加 `bank` 列，`progress` 改为按题库一行（`bank` 为主键）；另有 `exams`、`exam_questions`、`exam_answers`、`wrong_items`、`redo_rounds`、`redo_round_answers`；`answer_records.mode` 支持 `exam`。启动时自动、幂等地完成 v2→v3 迁移（旧数据全部归入 `sizheng`）。
- 与旧版的关系：旧版使用端口 8765 与数据目录 `%LOCALAPPDATA%\sizheng-quiz`，与新版**完全隔离、可同时安装运行**。旧数据迁移到新版时**只读取旧库，不修改旧目录中的任何文件**。
- **备份**：停服后复制 `quiz.db`（如存在 `-wal`/`-shm` 一并复制，或先执行 `sqlite3 quiz.db 'PRAGMA wal_checkpoint(TRUNCATE);'`）。
- **恢复/回滚**：停服 → 用备份文件替换 `quiz.db`（及 `-wal`/`-shm`）→ 重新启动。
- **重置**：停服 → 移走/删除 `quiz.db` → 重新启动（自动重建空数据库；题库内置，不受影响）。

## 仓库结构（源代码）

```
app/server.py, api.py, auth.py, db.py, quiz.py, exams.py, wrongbook.py, errors.py, normalize.py  # 后端（Python 标准库）
app/static/{login.html, index.html, login.js, app.js, app.css, favicon.svg}                      # 前端（原生 HTML/CSS/JS）
app/data/questions.json        # 思想道德与法治 764 题（构建产物，随应用发布）
app/data/questions_history.json # 中国近现代史纲要 868 题（构建产物，随应用发布）
data/build_report.json         # 题库构建报告
scripts/build_questions.py     # 从 docs/source/sizheng_review.txt 生成思政题库并校验
scripts/build_history_questions.py  # 从 .work/history_raw.txt 生成历史题库（868 题）
scripts/verify_bank.py         # 题库复核
scripts/build_app.py           # 打单文件 zipapp（sizheng-quiz.app，跨平台；Windows 自检兼容）
scripts/build_windows.py       # Windows PyInstaller 单文件 exe 构建 + 双题库自检 + 生成 README.txt
scripts/windows_entry.py       # Windows exe 入口包装器（自动打开浏览器、默认数据目录兜底）
scripts/verify_packed_app.py   # 对 .app / .exe 成品的黑盒验收（15 项检查）
scripts/pack_source.py         # 源代码 + AGENT.md 打包为单个 zip
tests/test_{bank,http,pack,acceptance,exam_wrongbook}.py   # 114 项标准库 unittest
docs/04_exam_and_wrongbook_design.md   # 模考与错题本 v3 设计契约（多题库/API/数据模型/算法规则）
docs/                          # 历史任务 prompt、设计文档、题库提取文本
run.sh                         # 开发模式启动：exec python3 -m app.server "$@"
```

开发命令（Windows 用 `py`，Linux/macOS 用 `python3`）：

```bash
py -m app.server                                     # 开发模式启动（默认 0.0.0.0:8766）
py -m unittest discover -s tests -v                  # 全量测试（114 项，约 45 秒）
py scripts/build_windows.py                          # 构建 Windows 单文件 exe → <工作目录>/sizheng-quiz-v3-dist
py scripts/build_app.py                              # 构建 zipapp 单文件（默认 ~/Executable/App/sizheng-quiz.app）
py scripts/verify_packed_app.py --app <成品路径>      # 成品黑盒验收
py scripts/pack_source.py --output <zip 路径>         # 打包源代码 + AGENT.md
```

## 安全提示（务必阅读）

- 默认服务是**明文 HTTP**，口令与 cookie 可被同一局域网内的设备嗅探。只建议在可信家庭 Wi-Fi / 个人热点使用；**不要**把 8766 端口映射到公网或通过内网穿透暴露。
- 如确需 HTTPS：在前面加 HTTPS 反向代理，并设置 `SZ_QUIZ_COOKIE_SECURE=1`。
- 更换口令：设置 `SZ_QUIZ_PASSCODE` 或写 `~/.config/sizheng-quiz/config.json`（`{"passcode": "..."}`，权限 600）。修改后旧会话自动失效。
- 日志只记时间/方法/路径/状态/耗时，不记口令/cookie/请求体。
- Windows 单文件 exe 未进行代码签名，首次运行可能触发 SmartScreen 或杀毒软件提示；如遇拦截请核对 SHA-256 后放行。关闭控制台窗口或按 `Ctrl+C` 即停止服务。

## 验收记录（2026-12-22，v3.0）

- 全量测试（Windows 11，Python 3.14.7）：`py -m unittest discover -s tests -q` → **Ran 114 tests in 41.155s — OK**（0 失败 / 0 错误 / 0 跳过）。新增覆盖：v2→v3 schema 迁移（bank 列 / progress per-bank / 索引）、两题库隔离（题目 id 无交集、进度/模考互不可见、跨题库 qid 404）、按数量组卷（单选/多选可为 0、显式数量覆盖占比、参数校验）。
- 成品黑盒验收（新 Windows exe）：`py scripts/verify_packed_app.py --app <工作目录>/sizheng-quiz-v3-dist/sizheng-quiz.exe` → **PASS（15 checks, 2.58s, exit 0）**，覆盖启动/登录、bootstrap 字段、错题本三分类、`/exam` 页面与非法 id 404、顺序答错入练习错题→答对仍待重刷→跨轮 3 次自动掌握→队列排除、模考组卷/零答案泄露/保存/交卷/历史/考试错题、重启持久化。
- Windows 可执行程序：`py scripts/build_windows.py` → `<工作目录>\sizheng-quiz-v3-dist\sizheng-quiz.exe`，11,338,776 字节，sha256 `a5beb1d336bf6c2fab9446d93fcbc60ae7d3486d9550aba6f8be43156d32d9d2`；构建脚本自检通过（--help、启动、/healthz、未登录 302、口令登录、`/api/banks` 两题库齐全、sizheng 764 题 / history 868 题与源码一致、内置静态资源与源码逐字节一致）。
- 与旧版 v2.0 互不冲突：默认端口 8765→8766，数据目录 `%LOCALAPPDATA%\sizheng-quiz`→`%LOCALAPPDATA%\sizheng-quiz-v3`；旧软件与旧数据原样保留在 `old-sizheng-quiz/`（旧 exe sha256 `66618f9b39c7f60cea49dcabbff6aca055561c5027505d20c6535b06df4a5912`，11,231,061 字节）。
- 真实浏览器端到端（Microsoft Edge headless，390×844，真实后端，v2.0 阶段验证）：登录 → 顺序刷题 → 模考组卷/作答 → 交卷 → 成绩页 → 错题本三页签 → 智能重刷 → 倒计时到点自动交卷；360/390/1280 宽度无横向溢出、无 console/pageerror。
- 仍建议在真实手机（iOS Safari / Android Chrome）上人工确认触控手感与弹窗动画；题库切换下拉与「按数量组卷」表单亦建议实机点一遍。
