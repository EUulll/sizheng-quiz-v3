---
name: quiz-bank-import
description: 把新的选择题题库（doc/docx/pdf/txt/md/json）导入 sizheng-quiz 刷题软件——提取正文、解析成题库 JSON、注册新题库、跑测试并重新编译单文件 exe。当用户说"导入新题库""把这份题库加进刷题软件""再加一套XX题库""题库怎么加到软件里"时使用。
---

# 导入新题库到 sizheng-quiz

把一份选择题题库变成软件里的一个新题库，并重新编译成品。全程自己动手完成，不要只给方案。

## 0. 先确认三件事

1. **源码根**：找到含 `app/db.py` 与 `app/normalize.py` 的目录（本项目为 `sizheng-quiz-src/sizheng-quiz`）。找不到就问用户。
2. **题库代码与显示名**：代码用小写英文（如 `history`、`marx`），显示名用课程全称。若用户没说，按文件名/文档标题拟定后告知用户，不要反复追问。
3. **题库源文件**路径。已存在同名代码的题库时，改用新代码或先确认是否覆盖——覆盖会让旧题库中消失的题目被标记 `active=0`。

## 1. 提取正文

按文件类型自行选择方式，目标是得到一份 UTF-8 纯文本：

- `.txt` / `.md`：直接读。注意源文件可能是 GB18030 或 UTF-16。
- `.doc`（Word 97-2003，OLE 二进制）：pip 无网络、Word COM 常不可用，需自己解析。读取 `WordDocument` 流与 `0Table`/`1Table` 流，按 FIB 的 `ccpText`(0x004C) 取正文长度、`fcClx`(0x01A2)/`lcbClx`(0x01A6) 定位 Clx，跳过 `clxt==1` 的 Prc 找到 `clxt==2` 的 Pcdt，按 piece table 逐段解码（`fc & 0x40000000` 为压缩段用 cp1252，否则 utf-16-le）。
- `.docx`：解 zip 读 `word/document.xml`，按 `w:p` 分段、`w:t` 取文本，`w:br`/`w:cr` 换行。
- `.pdf`：用 file-read 技能提取正文。
- `.json`：若已是本软件题库格式（顶层有 `questions` 数组），跳到第 3 步校验即可。

## 2. 解析成题库 JSON

**铁律：题库照录原文，只做排版清理，不增删改写题意。**

### 结构识别
- 章：`第X章 标题`（中文数字或阿拉伯数字）→ `chapter_code` 用 `ch<N>`。
- 题型小节：`（一）单项选择题` / `(二)多项选择题` → `single` / `multi`，`section_order` 为小节序号。
- 题号：行首数字 + `.．、`。**原文常把 `1`/`l`/`I`、`0`/`O`/`o` 混淆**（如 `1O．`），需还原。
- 答案两种排版都要支持：题干内联 `（  C  ）`；或独立成行 `答案：ABCD` / `【答案】C`。
- 选项：`A．`/`B.`/`C、` 全角半角混用，且常同行并列。

### 本项目已踩过的坑（务必处理）
1. **选项标记不能要求行首**：用 `(?:^|\s)([A-H])[.．、]`，并对漏写分隔符的（`B著书立说`、`D《马关条约》`）用宽松规则 `(?:^|\s)([A-H])(?![A-Za-z0-9．.、])` 兜底。
2. **题干里的字母会被误判成选项**：不要取"第一个答案括号"，而是**遍历答案括号候选取首个使后续 A-D（或 A-E）选项序列完整者**。
3. **选项序列按连续字母取**：从 A 起取位置递增的连续字母，4 选项题得 A-D、5 选项题得 A-E，互不污染。
4. **原文可能漏写题号**：某行含答案括号、行首不是题号、且该行加下一行能凑出完整选项序列 → 视为新题，按"上一题号 + 1"补号。
5. **题干以答案括号开头**时 stem 会变空：stem 取 `答案括号前文本 + "( )" + 答案括号后到第一个选项标记之间的文本`。
6. **选项文本残留分隔符**：提取后再 `re.sub(r"^[.．、\s]+", "", text)`。
7. **控制字符**：`\xa0`、`\u3000`、`\x0b` 要先归一化（`\x0b` 当换行）。
8. **答案与题型不符不要丢题**：例如多选题原文只标了一个答案，或题干里有两个答案括号。保留题目并记为待人工复核，**静默丢题最危险**。

### 题目 id 必须用 app.normalize
`id` 与 `bank_version` 必须由源码里的 `app.normalize.question_id()` / `compute_bank_version()` 生成，**不要自己算哈希**，否则导入后 id 对不上、旧记录全部失效。payload 规范：NFKC → 删全部 Unicode 空白 → ASCII 小写 → 保留标点，`sha256` 前 16 位。

本题库内内容完全相同的重复题，第二次起加 `-2`、`-3`… 后缀（与 `scripts/build_questions.resolve_question_ids` 一致）。

### 输出 JSON 契约
顶层：`schema`(固定 1) / `bank_version` / `source{input_sha256, expected_total, expected_single, expected_multi}` / `chapters[]` / `questions[]`。

- `chapters[i]`：`{code, title, order, count}`，`title` 形如 `第一章 标题`。
- `questions[i]` 字段：
  `id, type, chapter_code, chapter_title, chapter_order, section_order, number, global_order, stem, options[{key,text}], answer_keys[], source_ref`
- `chapter_order` 从 0 起；`section_order` 从 0 起；`global_order` 全库从 0 连续递增。
- `answer_keys` 是**大写字母数组**（如 `["A","C"]`），不是字符串。
- `source_ref` 形如 `章标题/单选/12`。
- 写入 `app/data/questions_<code>.json`，`ensure_ascii=False`。

### 自检（必须过）
- 题目 id 全库唯一；各章各小节题号连续无缺。
- 答案键都在该题选项中；单选答案 1 个、多选答案 ≥2（不符者已单独列出待复核）。
- `global_order` 等于数组下标；选项 key 与 text 均非空。
- 用 `py scripts/verify_bank.py --questions <新 json>` 复核结构（注意该脚本的章节/题量常量是思政题库的，只作格式参考）。

## 3. 注册题库（4 处，缺一不可）

1. **`app/db.py`**：加常量 `BANK_<CODE> = "<code>"`，在 `BANK_DEFS` 里加一项 `{"title": ..., "resource": "data/questions_<code>.json", "order": <现有最大 order + 1>}`。`BANK_CODES` 会自动按 order 排序，无需手改。
2. **`scripts/build_windows.py`**：`REQUIRED_FILES` 加 `app/data/questions_<code>.json`；`BANK_SOURCES` 加 `("<code>", "questions_<code>.json")`。
3. **`scripts/build_app.py`**：`REQUIRED_FILES` 加同名条目。
4. **`scripts/pack_source.py`**：`REQUIRED` 加同名条目。

前端题库下拉、bootstrap、目录、模考、错题本都已按 bank 参数化，**不需要改前端**；只有 `DEFAULT_BANK` 保持 `sizheng` 不变。

## 4. 验证与编译

```bash
cd <源码根>
py -m unittest discover -s tests -q          # 必须全绿
py scripts/build_windows.py                  # 构建 + 自检（会校验 /api/banks 与各题库题量）
```

- 测试若因题库数量变化而失败，多半是断言写死了思政题库数字，按新题库实际情况修正断言。
- 构建自检会用测试口令启动服务、逐个 `/api/bootstrap?bank=<code>` 比对题量，自检通过才算编译成功。
- 成品与源码必须分开存放；不要覆盖旧版成品目录（v3 成品在 `sizheng-quiz-v3-dist`）。
- 编译完成后建议跑一次黑盒验收：`py scripts/verify_packed_app.py --app <新 exe>`。

## 5. 收尾

同步文档：`README.md`、`AGENT.md`、`docs/04_exam_and_wrongbook_design.md`（题库列表、题量、端口、数据目录）。然后向用户报告：新题库代码、显示名、题量（单选/多选）、各章题量、解析中发现的待人工复核条目、新 exe 路径与 sha256。

## 硬约束

- **绝不修改用户原有数据目录**（`%LOCALAPPDATA%\sizheng-quiz`）。数据迁移只在用户明确要求时做，且只读复制。
- 零第三方运行依赖：解析脚本只用标准库，不要 `pip install`。
- 子进程捕获文本输出统一加 `encoding="utf-8", errors="replace"`（本机控制台为 cp936，否则中文输出会解码崩溃）。
- 有解析问题时如实报告并列出条目，**不要静默丢题或猜答案**。
