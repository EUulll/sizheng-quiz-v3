"""把历史题库原文解析为 questions_history.json（与 questions.json 同 schema）。

输入：.work/history_raw.txt（由 .work/extract.py 从 .doc 提取）
输出：app/data/questions_history.json

仅依赖标准库。题库照录原文，只做排版清理（去缩进/全角空格、统一选项分隔符）。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.normalize import compute_bank_version, question_id  # noqa: E402

CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
          "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}

CHAPTER_RE = re.compile(r"第([一二三四五六七八九十]+)章[ \u3000]*(.+)")
SECTION_RE = re.compile(r"[（(]([一二三四五六七八九十])[)）][ \u3000]*(单项选择题|多项选择题)")
# 题号：数字或被排版混淆的 l I O o（原文存在 "1O．" 这类写法）
QNUM_RE = re.compile(r"(?:^|\n)[ \u3000]*([0-9lIOo]{1,3})[.．、]")
ANSWER_RE = re.compile(r"[（(]\s*([A-Da-d]{1,4})\s*[)）]")
# 选项标记：行首或空白后跟字母 + 间隔符（原文全角/半角混用，且常同行排列）
OPT_SEP_RE = re.compile(r"(?:^|\s)([A-D])[.．、]")
# 兜底：原文偶有漏掉间隔符的选项（如 "B著书立说"、"D《马关条约》"）
OPT_LOOSE_RE = re.compile(r"(?:^|\s)([A-D])(?![A-Za-z0-9．.、])")

EXPECTED_KEYS = ["A", "B", "C", "D"]

DIGIT_FIX = {"l": "1", "I": "1", "O": "0", "o": "0"}


def fix_number(raw: str) -> str:
    """把被排版混淆的题号字符还原为数字（"1O" → "10"）。"""
    return "".join(DIGIT_FIX.get(ch, ch) for ch in raw)

DIGIT_FIX = {"l": "1", "I": "1", "O": "0", "o": "0"}


def clean(text: str) -> str:
    """清理排版空白，保留题意。"""
    text = text.replace("\u3000", " ")
    text = re.sub(r"[ \t]+", " ", text)
    return text.strip()


def split_chapters(text: str):
    """返回 [(章序号, 章标题, 章正文)]。"""
    marks = list(CHAPTER_RE.finditer(text))
    out = []
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        out.append((CN_NUM[m.group(1)], clean(m.group(2)), text[m.end():end]))
    return out


def split_sections(body: str):
    """返回 [(题型, 小节正文)]。"""
    marks = list(SECTION_RE.finditer(body))
    out = []
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(body)
        qtype = "single" if "单项" in m.group(2) else "multi"
        out.append((qtype, body[m.end():end]))
    return out


def repair_missing_numbers(section: str) -> str:
    """为原文漏写题号的题目补上题号。

    判定：一行含答案括号、行首不是题号，且其前文已出现完整 A-D 选项，
    则视为新题开始，按"上一题号 + 1"补写题号。
    """
    lines = section.split("\n")
    out: list[str] = []
    last_num = 0
    for idx, line in enumerate(lines):
        m = QNUM_RE.match(line)
        if m:
            last_num = int(fix_number(m.group(1)))
            out.append(line)
            continue
        nxt = lines[idx + 1] if idx + 1 < len(lines) else ""
        if (ANSWER_RE.search(line)
                and [x.group(1) for x in _option_marks(line + "\n" + nxt)] == EXPECTED_KEYS
                and last_num > 0):
            last_num += 1
            out.append(f"{last_num}.{line}")
            continue
        out.append(line)
    return "\n".join(out)


def split_questions(section: str):
    """按题号切分，返回 [(题号字符串, 题目正文)]。"""
    section = repair_missing_numbers(section)
    marks = list(QNUM_RE.finditer(section))
    out = []
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(section)
        out.append((m.group(1), section[m.end():end]))
    return out


def _option_marks(raw: str):
    """定位 A/B/C/D 选项标记。

    原文选项分隔符全角/半角混用，且偶有漏写（如 "B著书立说"），
    因此先取带分隔符的标记，再用宽松规则补齐缺失的字母；
    每种字母只保留最靠前的一次出现，避免把题干中的字母误判成选项。
    """
    sep = list(OPT_SEP_RE.finditer(raw))
    loose = list(OPT_LOOSE_RE.finditer(raw))
    by_key: dict[str, re.Match] = {}
    for m in sep:
        by_key.setdefault(m.group(1), m)
    for m in loose:
        if m.group(1) not in by_key:
            by_key[m.group(1)] = m
    merged = sorted(by_key.values(), key=lambda m: m.start())
    return merged


def parse_question(raw: str, qtype: str):
    """解析单题：返回 (stem, options, answer_keys) 或抛 ValueError。"""
    ans_m = None
    opt_marks = None
    for cand in ANSWER_RE.finditer(raw):
        marks = _option_marks(raw[cand.end():])
        if [m.group(1) for m in marks] == EXPECTED_KEYS:
            ans_m, opt_marks = cand, marks
            break
    if ans_m is None:
        raise ValueError("未找到答案括号或 A-D 选项序列")

    tail = raw[ans_m.end():]
    # 题干保留答案括号位置（替换为 ( )），与现有题库约定一致
    stem = clean(raw[: ans_m.start()] + "( )" + tail[: opt_marks[0].start()])
    if not stem.strip():
        raise ValueError("题干为空")
    answer = [c.upper() for c in ans_m.group(1)]

    options = []
    for i, m in enumerate(opt_marks):
        start = m.start(1) + 1
        end = opt_marks[i + 1].start() if i + 1 < len(opt_marks) else len(tail)
        text = clean(tail[start:end])
        text = re.sub(r"^[.．、\s]+", "", text)
        if not text:
            raise ValueError(f"选项 {m.group(1)} 文本为空")
        options.append({"key": m.group(1), "text": text})

    keys = [o["key"] for o in options]
    for k in answer:
        if k not in keys:
            raise ValueError(f"答案 {k} 不在选项 {keys} 中")
    return stem, options, answer


def build(text: str):
    chapters = []
    questions = []
    problems = []
    global_order = 0

    for ch_no, ch_title, body in split_chapters(text):
        code = f"ch{ch_no}"
        sections = split_sections(body)
        ch_count = 0
        for sec_idx, (qtype, sec_body) in enumerate(sections):
            for num_raw, q_raw in split_questions(sec_body):
                num = fix_number(num_raw)
                if not num.isdigit():
                    problems.append(f"{code}/{qtype}/{num_raw}: 题号无法识别")
                    continue
                try:
                    stem, options, answer = parse_question(q_raw, qtype)
                except ValueError as exc:
                    problems.append(
                        f"{code}/{qtype}/{num}: {exc} :: {clean(q_raw)[:60]}"
                    )
                    continue
                qid = question_id(qtype, stem, options, answer)
                questions.append({
                    "id": qid,
                    "type": qtype,
                    "chapter_code": code,
                    "chapter_title": ch_title,
                    "chapter_order": ch_no - 1,
                    "section_order": sec_idx,
                    "number": int(num),
                    "global_order": global_order,
                    "stem": stem,
                    "options": options,
                    "answer_keys": answer,
                    "source_ref": f"{ch_title}/{'单选' if qtype == 'single' else '多选'}/{num}",
                })
                global_order += 1
                ch_count += 1
        chapters.append({
            "code": code,
            "title": f"第{CN_NUM_INV[ch_no]}章 {ch_title}",
            "order": ch_no - 1,
            "count": ch_count,
        })

    seen = {}
    for q in questions:
        if q["id"] in seen:
            problems.append(f"重复 id {q['id']}: {q['source_ref']} 与 {seen[q['id']]}")
        seen[q["id"]] = q["source_ref"]
    return chapters, questions, problems


CN_NUM_INV = {v: k for k, v in CN_NUM.items()}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True)
    ap.add_argument("--output", required=True)
    args = ap.parse_args()

    text = Path(args.input).read_text(encoding="utf-8")
    chapters, questions, problems = build(text)

    single = sum(1 for q in questions if q["type"] == "single")
    multi = sum(1 for q in questions if q["type"] == "multi")
    print(f"章节 {len(chapters)}，题目 {len(questions)}（单选 {single} / 多选 {multi}）")
    for ch in chapters:
        print(f"  {ch['title']}: {ch['count']}")
    if problems:
        print(f"\n问题 {len(problems)} 条：")
        for p in problems:
            print("  -", p)

    data = {
        "schema": 1,
        "bank_version": compute_bank_version(questions),
        "source": {
            "input_sha256": __import__("hashlib").sha256(
                Path(args.input).read_bytes()).hexdigest(),
            "expected_total": len(questions),
            "expected_single": single,
            "expected_multi": multi,
        },
        "chapters": chapters,
        "questions": questions,
    }
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n已写入 {out}  bank_version={data['bank_version']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
