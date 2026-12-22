# 阶段三实现约定（Lead 契约，2026-12-21）

> 用户指示：开始制作；**成品为单个文件** `~/Executable/App/sizheng-quiz.app`；可以派更多子代理（≤50）协作各模块。
> 本文档是阶段三的团队协作契约，与 `docs/02_design.md` 一起构成实现依据；如有冲突以本文档为准。

## 0. 最终交付形态
- 成品：**单个可执行文件** `/home/lc3124/Executable/App/sizheng-quiz.app`（所有者当前用户，权限 755）。
  - 形态：Python **zipapp** 单文件（zip 内容 + `#!/usr/bin/env python3` shebang），内含 `app/` 包（后端代码、`app/static/` 前端资源、`app/data/questions.json` 题库）与自动生成的 `__main__.py`（调 `app.server.main()`）。
  - 直接运行：`~/Executable/App/sizheng-quiz.app`（可带 `--host/--port/--data-dir/--session-days` 等参数）；`--help` 打印用法；`--version` 可选。
  - 仓库仍保留可读源码、脚本与测试；**交付的成品只有那一个 `.app` 文件**（README 留在仓库中作说明）。
- 应用必须**能从 zipapp 内部运行**：
  - 读取随包资源（静态静态页、questions.json）一律用 `importlib.resources.files("app")`（或 `pkgutil.get_data("app", ...)`），**禁止依赖 `__file__` 相对路径去 `open()` 项目文件**；`app/data/questions.json` 是唯一运行时题库产物。
  - 用户运行数据只写 `$DATA_DIR/quiz.db`（磁盘，不在 zip 内）。
  - 用户数据默认目录：`${XDG_DATA_HOME:-$HOME/.local/share}/sizheng-quiz/`，可 `--data-dir` / `SZ_QUIZ_DATA_DIR` 覆盖，目录 0700。
- 打包脚本：`scripts/build_app.py`（仅标准库）把 `app/` 打包为 zipapp；默认输出 `~/Executable/App/sizheng-quiz.app`，可 `--output` 改；打包前检查 `app/data/questions.json` 存在。开发模式：仓库根 `./run.sh` = `exec python3 -m app.server "$@"`。

## 1. 目录与文件所有权（互不越界；不要跑 git 命令，Lead 负责提交）
- **bank-dev**：`app/normalize.py`、`scripts/build_questions.py`、`scripts/verify_bank.py`、`app/data/questions.json`、`data/build_report.json`、`tests/test_bank.py`
- **backend-dev**：`app/server.py`、`app/api.py`、`app/auth.py`、`app/db.py`、`app/quiz.py`、`run.sh`、`tests/test_http.py`
- **frontend-dev**：`app/static/login.html`、`app/static/index.html`、`app/static/login.js`、`app/static/app.js`、`app/static/app.css`（可加 app/static/ 下自有静态资源；不引外链）
- **pack-dev**：`scripts/build_app.py`、`tests/test_pack.py`、最终产出 `~/Executable/App/sizheng-quiz.app`
- **qa-dev**：`tests/test_acceptance.py`、`scripts/verify_packed_app.py`（黑盒验收；不修改业务文件，只报告问题给 Lead）
- Lead 已创建：`app/__init__.py`（空）、`tests/__init__.py`（空）、`.gitignore`、`docs/03_implementation_notes.md`。其余文件由上述所有者创建；若确需改动他人文件，先报 Lead。
- 各 dev 的验证命令与输出请写入最终汇报；发现需要偏离契约的地方先告知 Lead。

## 2. 关键补充约定（相对 docs/02_design.md，以本节为准）
1. 运行时题库路径 = `app/data/questions.json`（不再是 `data/questions.json`）；构建命令：`python3 scripts/build_questions.py --input docs/source/sizheng_review.txt --output app/data/questions.json --report data/build_report.json`。`data/build_report.json` 可入库。
2. 服务入口：`app/server.py` 定义 `def main(argv=None) -> int` 与 `if __name__ == "__main__": raise SystemExit(main())`；`main()` 解析命令行并处理 `--help/--version/--host/--port/--data-dir/--session-days`。zipapp 的 `__main__.py` 调 `app.server.main()`。
3. 启动横幅（stdout，立即 flush）：必须包含一行可直接解析的 `Listening on http://<host>:<actual-port>` 以及数据目录；不打印口令。`--port 0` 时打印实际端口（测试需要）。默认 `--host 0.0.0.0 --port 8765`。
4. 测试可调开关（环境变量，仅测试用）：`SZ_QUIZ_LOGIN_DELAY=0`（关闭限速失败延迟）、`SZ_QUIZ_SESSION_DAYS` 支持浮点（如 0.0001 天用短会话测试过期）、`SZ_QUIZ_COOKIE_SECURE=1` 仅在 HTTPS 反代时加 Secure。口令配置优先级：`SZ_QUIZ_PASSCODE` > `SZ_QUIZ_CONFIG`（默认 `~/.config/sizheng-quiz/config.json`）> 默认 `1145141919810`。
5. 所有写接口按 design §6 校验 JSON Content-Type/Origin/Sec-Fetch-Site、请求体上限、`attempt_id` 幂等；读/写 API 未登录 401 JSON；页面 `GET /`、`/wrong`、`/wrong/redo` 未登录 302 `/login?next=...`；`GET /login` 公开。
6. 静态资源从包内读取（`importlib.resources`），服务不能依赖 cwd；Content-Type 正确设置（html/css/js/json/svg）。资源路径白名单映射。
7. 前端为原生 HTML/CSS/JS；路由用 History API（`/`、`/wrong`、`/wrong/redo`），刷新直达与 popstate 可用；接口字段严格按 design §6 与 backend 实现对齐（有疑问直接给 backend-dev / Lead 发消息）。
8. 哈希固定向量：绪论/单选/1 → `b6aa660f43fccc8f`（payload 见 design §4）。题库校验硬错误规则见 design §3.3；8 道 5 选项题（A–E，答案 ABCDE）见 design §3.2。
9. 交付时 Lead 最终会：跑 `tests/` 全量 + `scripts/verify_packed_app.py` 黑盒验收 + 用 `~/Executable/App/sizheng-quiz.app --port 0` 起服务做冒烟，再在默认端口 8765 启动供用户访问。
