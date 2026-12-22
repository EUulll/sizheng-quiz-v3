#!/usr/bin/env python3
"""从 PDF 提取文本构建《思想道德与法治》静态题库 questions.json。

仅使用 Python 标准库；复用 app/normalize.py 的规范化与哈希算法。
硬校验失败时打印错误、退出非 0，且不写出无效的 questions.json。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.normalize import (  # noqa: E402
    compute_bank_version,
    norm,
    question_hash,
)

SCHEMA_VERSION = 1
EXPECTED_TOTAL = 764
EXPECTED_SINGLE = 445
EXPECTED_MULTI = 319

# 题库章节规范（顺序与 design §3.2/§3.3 一致）
CHAPTER_SPECS: tuple[dict[str, Any], ...] = (
    {
        "code": "intro",
        "prefix": "绪论",
        "title": "绪论",
        "order": 0,
        "total": 40,
        "single": 25,
        "multi": 15,
    },
    {
        "code": "ch1",
        "prefix": "第一章",
        "title": "第一章 领悟人生真谛 把握人生方向",
        "order": 1,
        "total": 80,
        "single": 40,
        "multi": 40,
    },
    {
        "code": "ch2",
        "prefix": "第二章",
        "title": "第二章 追求远大理想 坚定崇高信念",
        "order": 2,
        "total": 100,
        "single": 60,
        "multi": 40,
    },
    {
        "code": "ch3",
        "prefix": "第三章",
        "title": "第三章 继承优良传统 弘扬中国精神",
        "order": 3,
        "total": 100,
        "single": 60,
        "multi": 40,
    },
    {
        "code": "ch4",
        "prefix": "第四章",
        "title": "第四章 明确价值要求 践行价值准则",
        "order": 4,
        "total": 94,
        "single": 60,
        "multi": 34,
    },
    {
        "code": "ch5",
        "prefix": "第五章",
        "title": "第五章 遵守道德规范 锤炼道德品格",
        "order": 5,
        "total": 170,
        "single": 100,
        "multi": 70,
    },
    {
        "code": "ch6",
        "prefix": "第六章",
        "title": "第六章 学习法治思想 提升法治素养",
        "order": 6,
        "total": 180,
        "single": 100,
        "multi": 80,
    },
)

CHAPTER_BY_PREFIX = {spec["prefix"]: spec for spec in CHAPTER_SPECS}
CHAPTER_BY_CODE = {spec["code"]: spec for spec in CHAPTER_SPECS}

PAGE_NUMBER_RE = re.compile(r"^\s*\d{1,3}\s*$")
CHAPTER_HEADER_RE = re.compile(
    r"^(绪论|第[一二三四五六]章)\s*(.*?)\s*（\s*(答案|\d+)\s*）\s*$"
)
SECTION_HEADER_RE = re.compile(
    r"^\s*[一二、]+\s*(单项选择题|多项选择题)\s*（\s*(\d+)\s*题\s*）\s*$"
)
QUESTION_START_RE = re.compile(r"^(\d+)、(.*)$")
# 选项行：A–E + 空白；兼容 PDF 中 A.xxx / A“xxx” / A《xxx》 等紧贴写法
OPTION_LINE_RE = re.compile(
    r"^([A-E])(?:(?:\s*[.．、]\s*)|\s+|(?=[^\sA-Za-z0-9\u4e00-\u9fff]))(.*)$"
)
OPTION_LIKE_RE = re.compile(
    r"^([A-E])(?:(?:\s*[.．、]\s*)|\s+|(?=[^\sA-Za-z0-9\u4e00-\u9fff]))"
)
HAN_SPACE_RE = re.compile(r"(?<=[\u3400-\u4dbf\u4e00-\u9fff])\s+(?=[\u3400-\u4dbf\u4e00-\u9fff])")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
ID_RE = re.compile(r"^[0-9a-f]{16}(?:-[1-9][0-9]*)?$")
ANSWER_TOKEN_RE = re.compile(r"^[A-Ea-e]+$")
SECTION_TYPES = (("single", 0, "单选"), ("multi", 1, "多选"))


class BuildError(Exception):
    """构建失败，携带全部硬错误信息。"""

    def __init__(self, errors: Iterable[str]):
        self.errors = [str(e) for e in errors]
        super().__init__("; ".join(self.errors))


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


# ---------------------------------------------------------------------------
# 文本预处理与显示清理
# ---------------------------------------------------------------------------


def preprocess_text(raw_text: str) -> tuple[list[str], dict[str, Any]]:
    """统一换行、去换页符 0x0C、删纯页码行（1–3 位数字独占一行）。"""
    text = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    form_feeds_removed = text.count("\x0c")
    text = text.replace("\x0c", "")
    lines = text.split("\n")
    kept: list[str] = []
    page_lines_removed = 0
    for line in lines:
        if PAGE_NUMBER_RE.match(line):
            page_lines_removed += 1
            continue
        kept.append(line)
    stats = {
        "form_feeds_removed": form_feeds_removed,
        "page_number_lines_removed": page_lines_removed,
    }
    return kept, stats


def join_physical_lines(parts: Iterable[str]) -> str:
    """合并物理换行：前一行尾与后一行首同为 ASCII 字母数字时用单空格，否则直接拼接。"""
    out = ""
    for raw in parts:
        piece = raw.strip()
        if not piece:
            continue
        if (
            out
            and out[-1].isascii()
            and out[-1].isalnum()
            and piece[0].isascii()
            and piece[0].isalnum()
        ):
            out += " "
        out += piece
    return out


def clean_display_text(parts: Iterable[str]) -> str:
    """合并续行，仅去除紧邻中文字符之间的排版空格；保留 ( ) 内空格与中文标点。"""
    text = join_physical_lines(parts)
    text = HAN_SPACE_RE.sub("", text)
    return text.strip()


# ---------------------------------------------------------------------------
# 题目/答案区解析
# ---------------------------------------------------------------------------


def _canonical_title(prefix: str, title_tail: str) -> str:
    raw = f"{prefix} {title_tail}".strip()
    return re.sub(r"\s+", " ", raw)


def _find_body_start(lines: list[str]) -> int | None:
    for i, line in enumerate(lines):
        s = line.strip()
        if not s or "...." in s:
            continue
        if CHAPTER_HEADER_RE.match(s):
            return i
    return None


def _split_chapters(
    lines: list[str], body_start: int, errors: list[str]
) -> tuple[dict[tuple[str, str], dict[str, Any]], list[tuple[str, str]]]:
    segments: dict[tuple[str, str], dict[str, Any]] = {}
    sequence: list[tuple[str, str]] = []
    current_key: tuple[str, str] | None = None
    header_re = CHAPTER_HEADER_RE
    for line in lines[body_start:]:
        s = line.strip()
        m = header_re.match(s) if s else None
        if m and "...." not in s:
            prefix, title_tail, third = m.group(1), m.group(2), m.group(3).strip()
            spec = CHAPTER_BY_PREFIX.get(prefix)
            if spec is None:
                errors.append(f"未知章节标题: {s!r}")
                current_key = None
                continue
            title = _canonical_title(prefix, title_tail)
            if title != spec["title"]:
                errors.append(f"章节标题不一致: {title!r}（期望 {spec['title']!r}）")
            kind = "answers" if third == "答案" else "questions"
            declared: int | None = None
            if kind == "questions":
                try:
                    declared = int(third)
                except ValueError:
                    errors.append(f"章节标题题量非法: {s!r}")
                if declared is not None and declared != spec["total"]:
                    errors.append(
                        f"章节标题题量不符: {spec['title']} 标称 {declared}，期望 {spec['total']}"
                    )
            key = (prefix, kind)
            if key in segments:
                errors.append(f"重复章节区: {prefix}（{'答案' if kind == 'answers' else '题目'}）")
                current_key = None
                continue
            segments[key] = {
                "spec": spec,
                "title": title,
                "kind": kind,
                "declared": declared,
                "lines": [],
            }
            sequence.append(key)
            current_key = key
        else:
            if current_key is not None:
                segments[current_key]["lines"].append(line)
    expected_sequence = []
    for spec in CHAPTER_SPECS:
        expected_sequence.append((spec["prefix"], "questions"))
        expected_sequence.append((spec["prefix"], "answers"))
    for key in expected_sequence:
        if key not in segments:
            errors.append(
                f"缺少章节区: {key[0]}（{'答案' if key[1] == 'answers' else '题目'}）"
            )
    if not errors and sequence != expected_sequence:
        # 结构顺序也应与目录一致
        errors.append("章节区顺序与规范不一致")
    return segments, sequence


def _split_sections(
    chunk_lines: list[str],
    *,
    spec: dict[str, Any],
    kind: str,
    errors: list[str],
    unclassified: list[dict[str, str]],
) -> dict[str, dict[str, Any]]:
    headers: list[tuple[int, str, int]] = []
    for idx, line in enumerate(chunk_lines):
        s = line.strip()
        if not s:
            continue
        m = SECTION_HEADER_RE.match(s)
        if m:
            headers.append((idx, m.group(1), int(m.group(2))))
    area_name = "题目区" if kind == "questions" else "答案区"
    for line in chunk_lines[: headers[0][0]] if headers else chunk_lines:
        if line.strip():
            unclassified.append(
                {
                    "context": f"{spec['title']} {area_name}（节标题前）",
                    "line": line.strip(),
                }
            )
    if not headers:
        errors.append(f"缺少节标题: {spec['title']} {area_name}")
        return {}
    blocks: list[dict[str, Any]] = []
    for hi, (idx, label, declared) in enumerate(headers):
        end = headers[hi + 1][0] if hi + 1 < len(headers) else len(chunk_lines)
        stype = "single" if "单项" in label else "multi"
        blocks.append(
            {
                "label": label,
                "type": stype,
                "declared": declared,
                "lines": chunk_lines[idx + 1 : end],
            }
        )
    types = [b["type"] for b in blocks]
    if types != ["single", "multi"]:
        errors.append(f"节标题数量/顺序异常（{spec['title']} {area_name}）: {types}")
    by_type: dict[str, dict[str, Any]] = {}
    for block in blocks:
        if block["type"] in by_type:
            errors.append(f"重复节标题（{spec['title']} {area_name}）: {block['label']}")
            continue
        by_type[block["type"]] = block
    for stype, _order, _label in SECTION_TYPES:
        block = by_type.get(stype)
        if block is None:
            errors.append(
                f"缺少节: {spec['title']} {area_name} "
                f"{'单项选择题' if stype == 'single' else '多项选择题'}"
            )
            continue
        expected_n = spec[stype]
        if block["declared"] != expected_n:
            errors.append(
                f"节标题题量不符（{spec['title']} {area_name} "
                f"{'单选' if stype == 'single' else '多选'}）: "
                f"标称 {block['declared']}，期望 {expected_n}"
            )
    return by_type


def _parse_question_block(
    lines: list[str],
    *,
    spec: dict[str, Any],
    label: str,
    errors: list[str],
    unclassified: list[dict[str, str]],
    marker_notes: list[dict[str, str]],
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None

    def push_current() -> None:
        nonlocal current
        if current is not None:
            records.append(current)
            current = None

    for line in lines:
        s = line.strip()
        if not s:
            continue
        mq = QUESTION_START_RE.match(s)
        if mq:
            push_current()
            current = {
                "number": int(mq.group(1)),
                "stem_parts": [mq.group(2)],
                "options": [],
            }
            continue
        if current is None:
            unclassified.append(
                {
                    "context": f"{spec['title']}/{label}/题首前",
                    "line": s,
                }
            )
            continue
        mo = OPTION_LINE_RE.match(s)
        if mo:
            key = mo.group(1)
            expected_key = chr(ord("A") + len(current["options"]))
            if key != expected_key:
                errors.append(
                    f"选项字母异常（{spec['title']}/{label}/{current['number']}）: "
                    f"期望 {expected_key}，实际 {key}，行 {s!r}"
                )
                if current["options"]:
                    current["options"][-1]["parts"].append(s)
                else:
                    current["stem_parts"].append(s)
                continue
            after_key = s[1:]
            if after_key and not after_key[0].isspace():
                kind = (
                    "dot_separator"
                    if after_key[0] in ".．、"
                    else "no_space_after_key"
                )
                marker_notes.append(
                    {
                        "source_ref": f"{spec['title']}/{label}/{current['number']}",
                        "kind": kind,
                        "line": s,
                    }
                )
            current["options"].append({"key": key, "parts": [mo.group(2)]})
            continue
        # 其他行均视为上一题干/选项续行
        if current["options"]:
            current["options"][-1]["parts"].append(s)
        else:
            current["stem_parts"].append(s)
    push_current()

    parsed: list[dict[str, Any]] = []
    for rec in records:
        options = [
            {"key": opt["key"], "text": clean_display_text(opt["parts"])}
            for opt in rec["options"]
        ]
        parsed.append(
            {
                "number": rec["number"],
                "stem": clean_display_text(rec["stem_parts"]),
                "options": options,
            }
        )
    return parsed


def _parse_answer_block(
    lines: list[str],
    *,
    spec: dict[str, Any],
    label: str,
    errors: list[str],
    unclassified: list[dict[str, str]],
) -> dict[int, list[str]]:
    answer_map: dict[int, list[str]] = {}
    pending_nums: list[int] | None = None
    for line in lines:
        s = line.strip()
        if not s:
            continue
        if s.startswith("题号"):
            if pending_nums is not None:
                errors.append(
                    f"题号行后缺少答案行（{spec['title']}/{label}）: {s!r}"
                )
            tokens = s[2:].strip().split()
            nums: list[int] = []
            for tok in tokens:
                try:
                    nums.append(int(tok))
                except ValueError:
                    errors.append(
                        f"题号行含非整数 token（{spec['title']}/{label}）: {tok!r}"
                    )
            if not nums:
                errors.append(f"题号行为空（{spec['title']}/{label}）")
            pending_nums = nums
        elif s.startswith("答案"):
            if pending_nums is None:
                errors.append(f"答案行前缺少题号行（{spec['title']}/{label}）: {s!r}")
                continue
            tokens = s[2:].strip().split()
            if len(tokens) != len(pending_nums):
                errors.append(
                    f"答案 token 数与题号数不一致（{spec['title']}/{label}）: "
                    f"{len(pending_nums)} != {len(tokens)}"
                )
            for idx, tok in enumerate(tokens):
                if idx >= len(pending_nums):
                    break
                num = pending_nums[idx]
                if not ANSWER_TOKEN_RE.match(tok):
                    errors.append(
                        f"答案 token 非法（{spec['title']}/{label}/{num}）: {tok!r}"
                    )
                    continue
                keys = sorted({ch.upper() for ch in tok})
                if num in answer_map and answer_map[num] != keys:
                    errors.append(
                        f"题号 {num} 答案重复且不一致（{spec['title']}/{label}）"
                    )
                answer_map[num] = keys
            pending_nums = None
        else:
            unclassified.append(
                {
                    "context": f"{spec['title']}/{label}（答案区）",
                    "line": s,
                }
            )
    if pending_nums is not None:
        errors.append(
            f"题号行缺少紧随的答案行（{spec['title']}/{label}）: {pending_nums}"
        )
    return answer_map


def parse_source(raw_text: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """解析输入文本，返回题目记录列表与解析元数据；硬错误抛出 BuildError。"""
    errors: list[str] = []
    unclassified: list[dict[str, str]] = []
    marker_notes: list[dict[str, str]] = []

    lines, pre_stats = preprocess_text(raw_text)
    body_start = _find_body_start(lines)
    if body_start is None:
        raise BuildError(["未找到题库正文起始章节标题（绪论/第一章…）"])

    toc_lines_skipped = sum(1 for line in lines[:body_start] if line.strip())
    segments, _sequence = _split_chapters(lines, body_start, errors)
    if errors:
        raise BuildError(errors)

    parsed_questions: list[dict[str, Any]] = []

    for spec in CHAPTER_SPECS:
        q_seg = segments.get((spec["prefix"], "questions"))
        a_seg = segments.get((spec["prefix"], "answers"))
        if q_seg is None or a_seg is None:
            # 缺失章节区已在 _split_chapters 记录
            continue
        q_blocks = _split_sections(
            q_seg["lines"],
            spec=spec,
            kind="questions",
            errors=errors,
            unclassified=unclassified,
        )
        a_blocks = _split_sections(
            a_seg["lines"],
            spec=spec,
            kind="answers",
            errors=errors,
            unclassified=unclassified,
        )
        for stype, section_order, label in SECTION_TYPES:
            q_block = q_blocks.get(stype)
            a_block = a_blocks.get(stype)
            if q_block is None or a_block is None:
                continue
            q_records = _parse_question_block(
                q_block["lines"],
                spec=spec,
                label=label,
                errors=errors,
                unclassified=unclassified,
                marker_notes=marker_notes,
            )
            answer_map = _parse_answer_block(
                a_block["lines"],
                spec=spec,
                label=label,
                errors=errors,
                unclassified=unclassified,
            )
            declared = q_block["declared"]
            if a_block["declared"] != declared:
                errors.append(
                    f"题目区与答案区标称题量不一致（{spec['title']}/{label}）: "
                    f"{declared} != {a_block['declared']}"
                )
            nums = [rec["number"] for rec in q_records]
            expected_nums = list(range(1, declared + 1))
            if nums != expected_nums:
                missing = sorted(set(expected_nums) - set(nums))
                extra = sorted(set(nums) - set(expected_nums))
                dup = sorted({n for n in nums if nums.count(n) > 1})
                errors.append(
                    f"题目编号不连续/缺重（{spec['title']}/{label}）: "
                    f"实际 {len(nums)} 题，标称 {declared}；缺 {missing[:20]} "
                    f"多 {extra[:20]} 重 {dup[:20]}"
                )
            ans_nums = sorted(answer_map)
            if ans_nums != expected_nums:
                missing = sorted(set(expected_nums) - set(ans_nums))
                extra = sorted(set(ans_nums) - set(expected_nums))
                errors.append(
                    f"答案编号集合与题目不一致（{spec['title']}/{label}）: "
                    f"答案 {len(ans_nums)} 个，应为 {declared}；缺 {missing[:20]} "
                    f"多 {extra[:20]}"
                )
            for rec in q_records:
                num = rec["number"]
                answer_keys = answer_map.get(num)
                if answer_keys is None:
                    errors.append(
                        f"题目缺少答案（{spec['title']}/{label}/{num}）"
                    )
                    continue
                parsed_questions.append(
                    {
                        "type": stype,
                        "chapter_code": spec["code"],
                        "chapter_title": spec["title"],
                        "chapter_order": spec["order"],
                        "section_order": section_order,
                        "number": num,
                        "stem": rec["stem"],
                        "options": rec["options"],
                        "answer_keys": answer_keys,
                        "source_ref": f"{spec['title']}/{label}/{num}",
                    }
                )

    if errors:
        raise BuildError(errors)
    meta = {
        "preprocessing": {
            **pre_stats,
            "toc_lines_skipped": toc_lines_skipped,
        },
        "unclassified_lines": unclassified,
        "nonstandard_option_markers": marker_notes,
    }
    return parsed_questions, meta


# ---------------------------------------------------------------------------
# ID 分配（重复后缀 / 碰撞检测）
# ---------------------------------------------------------------------------


def resolve_question_ids(
    full_hashes: list[str] | tuple[str, ...],
) -> tuple[list[str], list[dict[str, Any]], list[dict[str, Any]]]:
    """按原始顺序给内容哈希分配 id。

    - 相同内容（完整哈希相同）后续出现依次加 -2、-3… 后缀；
    - 不同内容前 16 位碰撞时记录 collisions。
    返回 (ids, collisions, duplicate_groups)。
    """
    seen_base: dict[str, str] = {}
    counts: dict[str, int] = {}
    ids: list[str] = []
    collisions: list[dict[str, Any]] = []
    for h in full_hashes:
        base = h[:16]
        if base in seen_base:
            if seen_base[base] != h:
                collisions.append(
                    {
                        "id_prefix": base,
                        "hashes": [seen_base[base], h],
                        "message": f"不同内容前 16 位哈希碰撞: {base}",
                    }
                )
        else:
            seen_base[base] = h
        n = counts.get(h, 0) + 1
        counts[h] = n
        ids.append(base if n == 1 else f"{base}-{n}")
    order: list[str] = []
    indices_by_hash: dict[str, list[int]] = {}
    for idx, h in enumerate(full_hashes):
        if h not in indices_by_hash:
            indices_by_hash[h] = []
            order.append(h)
        indices_by_hash[h].append(idx)
    duplicate_groups: list[dict[str, Any]] = []
    for h in order:
        indices = indices_by_hash[h]
        if len(indices) > 1:
            duplicate_groups.append(
                {
                    "content_sha256": h,
                    "base_id": h[:16],
                    "count": len(indices),
                    "indices": indices,
                }
            )
    return ids, collisions, duplicate_groups


def assign_question_ids(
    questions: list[dict[str, Any]] | tuple[dict[str, Any], ...],
) -> tuple[list[str], list[dict[str, Any]], list[dict[str, Any]]]:
    """为题目记录列表按当前顺序计算内容哈希并分配 id。"""
    hashes = [
        question_hash(q["type"], q["stem"], q["options"], q["answer_keys"])
        for q in questions
    ]
    return resolve_question_ids(hashes)


# ---------------------------------------------------------------------------
# 数据集校验
# ---------------------------------------------------------------------------


def validate_dataset(dataset: Any) -> list[str]:
    """复核 questions.json 的全部硬校验；返回错误列表（空表示通过）。"""
    errors: list[str] = []

    def err(msg: str) -> None:
        errors.append(msg)

    if not isinstance(dataset, dict):
        return ["顶层必须是 JSON 对象"]

    required_top = ["schema", "bank_version", "source", "chapters", "questions"]
    for key in required_top:
        if key not in dataset:
            err(f"顶层缺少字段: {key}")
    if dataset.get("schema") != SCHEMA_VERSION:
        err(f"schema 必须为 {SCHEMA_VERSION}，实际 {dataset.get('schema')!r}")

    source = dataset.get("source")
    if not isinstance(source, dict):
        err("source 必须是对象")
        source = {}
    else:
        input_sha = source.get("input_sha256")
        if not isinstance(input_sha, str) or not HEX64_RE.match(input_sha):
            err("source.input_sha256 必须是 64 位小写十六进制")
        for field, expected in (
            ("expected_total", EXPECTED_TOTAL),
            ("expected_single", EXPECTED_SINGLE),
            ("expected_multi", EXPECTED_MULTI),
        ):
            if source.get(field) != expected:
                err(f"source.{field} 必须为 {expected}，实际 {source.get(field)!r}")

    chapters = dataset.get("chapters")
    if not isinstance(chapters, list):
        err("chapters 必须是数组")
        chapters = []
    if len(chapters) != len(CHAPTER_SPECS):
        err(f"chapters 数量应为 {len(CHAPTER_SPECS)}，实际 {len(chapters)}")
    for i, spec in enumerate(CHAPTER_SPECS):
        if i >= len(chapters):
            break
        ch = chapters[i]
        if not isinstance(ch, dict):
            err(f"chapters[{i}] 必须是对象")
            continue
        for key, expected in (
            ("code", spec["code"]),
            ("title", spec["title"]),
            ("order", spec["order"]),
            ("count", spec["total"]),
        ):
            if ch.get(key) != expected:
                err(f"chapters[{i}].{key} 应为 {expected!r}，实际 {ch.get(key)!r}")

    questions = dataset.get("questions")
    if not isinstance(questions, list):
        err("questions 必须是数组")
        questions = []

    if len(questions) != EXPECTED_TOTAL:
        err(f"题目总数应为 {EXPECTED_TOTAL}，实际 {len(questions)}")

    chapter_type_counts: dict[str, dict[str, int]] = {
        spec["code"]: {"single": 0, "multi": 0} for spec in CHAPTER_SPECS
    }
    section_numbers: dict[tuple[str, int], list[int]] = {}
    seen_ids: dict[str, int] = {}
    hash_records: list[tuple[int, str, str, str]] = []

    for idx, q in enumerate(questions):
        label = f"questions[{idx}]"
        if not isinstance(q, dict):
            err(f"{label} 必须是对象")
            continue
        ref = q.get("source_ref") if isinstance(q.get("source_ref"), str) else label
        label = f"{label}({ref})"

        if q.get("global_order") != idx:
            err(f"{label}: global_order 应为 {idx}，实际 {q.get('global_order')!r}")
        qtype = q.get("type")
        if qtype not in ("single", "multi"):
            err(f"{label}: type 非法 {qtype!r}")
        chapter_code = q.get("chapter_code")
        chapter_spec = CHAPTER_BY_CODE.get(chapter_code)
        if chapter_spec is None:
            err(f"{label}: chapter_code 非法 {chapter_code!r}")
        else:
            if q.get("chapter_title") != chapter_spec["title"]:
                err(
                    f"{label}: chapter_title 应为 {chapter_spec['title']!r}，"
                    f"实际 {q.get('chapter_title')!r}"
                )
            if q.get("chapter_order") != chapter_spec["order"]:
                err(
                    f"{label}: chapter_order 应为 {chapter_spec['order']}，"
                    f"实际 {q.get('chapter_order')!r}"
                )
        section_order = q.get("section_order")
        if section_order not in (0, 1):
            err(f"{label}: section_order 必须为 0 或 1，实际 {section_order!r}")
        elif qtype in ("single", "multi"):
            expected_so = 0 if qtype == "single" else 1
            if section_order != expected_so:
                err(
                    f"{label}: section_order 与题型不一致（{qtype} 应为 {expected_so}）"
                )
        number = q.get("number")
        if not _is_int(number) or number < 1:
            err(f"{label}: number 必须是正整数，实际 {number!r}")
        source_ref = q.get("source_ref")
        if isinstance(chapter_spec, dict):
            if qtype in ("single", "multi"):
                sec_label = "单选" if qtype == "single" else "多选"
                expected_ref = f"{chapter_spec['title']}/{sec_label}/{number}"
                if source_ref != expected_ref:
                    err(f"{label}: source_ref 应为 {expected_ref!r}，实际 {source_ref!r}")
        if (
            chapter_spec is not None
            and qtype in ("single", "multi")
            and _is_int(number)
            and number >= 1
        ):
            chapter_type_counts[chapter_spec["code"]][qtype] += 1
            section_numbers.setdefault(
                (chapter_spec["code"], 0 if qtype == "single" else 1), []
            ).append(number)

        # 题干
        stem = q.get("stem")
        stem_ok = isinstance(stem, str) and stem.strip() != ""
        if not stem_ok:
            err(f"{label}: 题干为空或类型非法")

        # 选项
        options = q.get("options")
        option_texts: list[str] = []
        option_keys: list[str] = []
        options_ok = False
        if not isinstance(options, list):
            err(f"{label}: options 必须是数组")
        else:
            if len(options) not in (4, 5):
                err(f"{label}: 选项数必须为 4 或 5，实际 {len(options)}")
            expected_keys = [chr(ord("A") + i) for i in range(len(options))]
            ok = True
            for oi, opt in enumerate(options):
                if not isinstance(opt, dict):
                    err(f"{label}: options[{oi}] 必须是对象")
                    ok = False
                    continue
                key = opt.get("key")
                text = opt.get("text")
                if key != expected_keys[oi]:
                    err(
                        f"{label}: options[{oi}].key 应为 {expected_keys[oi]!r}，"
                        f"实际 {key!r}"
                    )
                    ok = False
                if not isinstance(text, str) or text.strip() == "":
                    err(f"{label}: options[{oi}].text 为空或类型非法")
                    ok = False
                    text = "" if not isinstance(text, str) else text
                option_keys.append(key if isinstance(key, str) else "")
                option_texts.append(text)
            if ok and len(options) in (4, 5):
                options_ok = True
                norm_opts = [norm(t) for t in option_texts]
                if len(set(norm_opts)) != len(norm_opts):
                    err(f"{label}: 同题选项规范化后存在重复")

        # 答案键
        answer_keys = q.get("answer_keys")
        answers_ok = False
        if not isinstance(answer_keys, list) or not answer_keys:
            err(f"{label}: answer_keys 必须是非空数组")
        elif not all(isinstance(k, str) for k in answer_keys):
            err(f"{label}: answer_keys 必须全部是字符串")
        else:
            if answer_keys != sorted(set(answer_keys)):
                err(f"{label}: answer_keys 必须去重升序")
            if options_ok and not set(answer_keys).issubset(set(option_keys)):
                err(f"{label}: answer_keys 含不在选项中的键: {answer_keys}")
            if options_ok:
                if qtype == "single" and len(answer_keys) != 1:
                    err(f"{label}: 单选题答案必须恰有 1 个")
                elif qtype == "multi" and len(answer_keys) < 2:
                    err(f"{label}: 多选题答案至少 2 个")
                answers_ok = True

        # id
        qid = q.get("id")
        if not isinstance(qid, str) or not ID_RE.match(qid):
            err(f"{label}: id 格式非法 {qid!r}")
        else:
            if qid in seen_ids:
                err(f"{label}: id 重复 {qid}（与 questions[{seen_ids[qid]}] 相同）")
            else:
                seen_ids[qid] = idx

        # 记录内容哈希（用于复核 id 与重复后缀）
        if (
            stem_ok
            and options_ok
            and answers_ok
            and qtype in ("single", "multi")
        ):
            try:
                h = question_hash(qtype, stem, options, answer_keys)
            except Exception as exc:  # pragma: no cover - 防御
                err(f"{label}: 计算内容哈希失败: {exc}")
            else:
                hash_records.append(
                    (idx, qid if isinstance(qid, str) else "", h, ref)
                )

    # 各章各节计数与题号连续性
    actual_total = len(questions)
    actual_single = sum(v["single"] for v in chapter_type_counts.values())
    actual_multi = sum(v["multi"] for v in chapter_type_counts.values())
    if actual_single != EXPECTED_SINGLE:
        err(f"单选题总数应为 {EXPECTED_SINGLE}，实际 {actual_single}")
    if actual_multi != EXPECTED_MULTI:
        err(f"多选题总数应为 {EXPECTED_MULTI}，实际 {actual_multi}")
    if actual_single + actual_multi != actual_total and actual_total == EXPECTED_TOTAL:
        err("题型计数与题目总数不一致")

    for spec in CHAPTER_SPECS:
        counts = chapter_type_counts[spec["code"]]
        total_ch = counts["single"] + counts["multi"]
        if total_ch != spec["total"]:
            err(f"{spec['title']} 题数应为 {spec['total']}，实际 {total_ch}")
        if counts["single"] != spec["single"]:
            err(
                f"{spec['title']} 单选应为 {spec['single']}，实际 {counts['single']}"
            )
        if counts["multi"] != spec["multi"]:
            err(
                f"{spec['title']} 多选应为 {spec['multi']}，实际 {counts['multi']}"
            )
        for stype, order, label in SECTION_TYPES:
            nums = section_numbers.get((spec["code"], order), [])
            expected = list(range(1, spec[stype] + 1))
            if nums != expected:
                err(
                    f"{spec['title']}/{label} 题号应连续 1..{spec[stype]} 且无缺重；"
                    f"实际数量 {len(nums)}"
                )

    # 内容哈希 id 与重复题后缀规则复核
    if len(hash_records) == len(questions):
        full_hashes = [rec[2] for rec in hash_records]
        expected_ids, collisions, _groups = resolve_question_ids(full_hashes)
        for collision in collisions:
            err(collision["message"])
        for (idx, qid, h, ref), expected_id in zip(hash_records, expected_ids):
            if qid != expected_id:
                err(
                    f"questions[{idx}]({ref}): id 应为 {expected_id}"
                    f"（内容哈希 {h[:16]} 按原始顺序及重复后缀规则），实际 {qid!r}"
                )

    # bank_version
    declared_version = dataset.get("bank_version")
    if not isinstance(declared_version, str) or not HEX64_RE.match(declared_version):
        err("bank_version 必须是 64 位小写十六进制")
    elif isinstance(questions, list):
        try:
            expected_version = compute_bank_version(questions)
        except Exception as exc:  # pragma: no cover - 防御
            err(f"无法计算 bank_version: {exc}")
        else:
            if declared_version != expected_version:
                err(
                    f"bank_version 与题目列表不一致: 声明 {declared_version}，"
                    f"实际 {expected_version}"
                )
    return errors


# ---------------------------------------------------------------------------
# 数据集组装与落盘
# ---------------------------------------------------------------------------


def build_dataset(
    raw_text: str, input_sha256: str
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """解析文本并组装完整题库数据集。

    返回 (dataset, meta, duplicate_groups, questions_with_meta)；
    questions_with_meta 含用于报告定位的额外字段（不写入 questions.json）。
    """
    parsed_questions, meta = parse_source(raw_text)
    hashes = [
        question_hash(q["type"], q["stem"], q["options"], q["answer_keys"])
        for q in parsed_questions
    ]
    ids, collisions, duplicate_groups = resolve_question_ids(hashes)
    if collisions:
        raise BuildError(c["message"] for c in collisions)

    final_questions: list[dict[str, Any]] = []
    for idx, (q, qid) in enumerate(zip(parsed_questions, ids)):
        final_questions.append(
            {
                "id": qid,
                "type": q["type"],
                "chapter_code": q["chapter_code"],
                "chapter_title": q["chapter_title"],
                "chapter_order": q["chapter_order"],
                "section_order": q["section_order"],
                "number": q["number"],
                "global_order": idx,
                "stem": q["stem"],
                "options": [{"key": o["key"], "text": o["text"]} for o in q["options"]],
                "answer_keys": list(q["answer_keys"]),
                "source_ref": q["source_ref"],
            }
        )

    # chapters 计数用实际题目统计（与规范相等已由 validate_dataset 校验）
    chapters: list[dict[str, Any]] = []
    for spec in CHAPTER_SPECS:
        count = sum(
            1 for q in final_questions if q["chapter_code"] == spec["code"]
        )
        chapters.append(
            {
                "code": spec["code"],
                "title": spec["title"],
                "order": spec["order"],
                "count": count,
            }
        )

    dataset = {
        "schema": SCHEMA_VERSION,
        "bank_version": compute_bank_version(final_questions),
        "source": {
            "input_sha256": input_sha256,
            "expected_total": EXPECTED_TOTAL,
            "expected_single": EXPECTED_SINGLE,
            "expected_multi": EXPECTED_MULTI,
        },
        "chapters": chapters,
        "questions": final_questions,
    }
    errors = validate_dataset(dataset)
    if errors:
        raise BuildError(errors)

    # 重复题报告明细
    duplicate_details: list[dict[str, Any]] = []
    for group in duplicate_groups:
        items = []
        for idx in group["indices"]:
            q = final_questions[idx]
            items.append(
                {
                    "id": q["id"],
                    "source_ref": q["source_ref"],
                    "chapter_code": q["chapter_code"],
                    "section_order": q["section_order"],
                    "number": q["number"],
                    "global_order": q["global_order"],
                }
            )
        duplicate_details.append(
            {
                "content_sha256": group["content_sha256"],
                "base_id": group["base_id"],
                "count": group["count"],
                "items": items,
            }
        )
    return dataset, meta, duplicate_details, final_questions


def serialize_bank(dataset: dict[str, Any]) -> str:
    """确定性序列化 questions.json（无时间戳等易变字段）。"""
    return json.dumps(dataset, ensure_ascii=False, indent=2) + "\n"


def _build_report(
    dataset: dict[str, Any],
    meta: dict[str, Any],
    duplicate_details: list[dict[str, Any]],
    *,
    input_path: str,
    output_path: str,
    input_sha256: str,
    output_sha256: str,
    built_at: str,
) -> dict[str, Any]:
    questions = dataset["questions"]
    five_option = [
        {
            "id": q["id"],
            "chapter_code": q["chapter_code"],
            "chapter_title": q["chapter_title"],
            "section_order": q["section_order"],
            "number": q["number"],
            "source_ref": q["source_ref"],
            "option_keys": [o["key"] for o in q["options"]],
            "answer_keys": q["answer_keys"],
        }
        for q in questions
        if len(q["options"]) == 5
    ]

    chapters_report: list[dict[str, Any]] = []
    sections_report: list[dict[str, Any]] = []
    for spec in CHAPTER_SPECS:
        chapter_qs = [q for q in questions if q["chapter_code"] == spec["code"]]
        single_qs = [q for q in chapter_qs if q["type"] == "single"]
        multi_qs = [q for q in chapter_qs if q["type"] == "multi"]
        chapters_report.append(
            {
                "code": spec["code"],
                "title": spec["title"],
                "order": spec["order"],
                "count": len(chapter_qs),
                "single": len(single_qs),
                "multi": len(multi_qs),
                "expected_count": spec["total"],
                "expected_single": spec["single"],
                "expected_multi": spec["multi"],
            }
        )
        for stype, order, label in SECTION_TYPES:
            sec_qs = [q for q in chapter_qs if q["section_order"] == order]
            nums = [q["number"] for q in sec_qs]
            sections_report.append(
                {
                    "chapter_code": spec["code"],
                    "chapter_title": spec["title"],
                    "section_order": order,
                    "type": stype,
                    "label": label,
                    "count": len(sec_qs),
                    "expected_count": spec[stype],
                    "number_min": min(nums) if nums else None,
                    "number_max": max(nums) if nums else None,
                    "numbers_continuous": nums == list(range(1, len(sec_qs) + 1)),
                }
            )

    # 同题干但选项/答案不同的疑似重复题（提示，不失败）
    same_stem_groups: list[dict[str, Any]] = []
    stem_index: dict[tuple[str, str], list[int]] = {}
    stem_order: list[tuple[str, str]] = []
    for idx, q in enumerate(questions):
        key = (q["type"], norm(q["stem"]))
        if key not in stem_index:
            stem_index[key] = []
            stem_order.append(key)
        stem_index[key].append(idx)
    for key in stem_order:
        indices = stem_index[key]
        if len(indices) > 1:
            same_stem_groups.append(
                {
                    "type": key[0],
                    "stem": questions[indices[0]]["stem"],
                    "items": [
                        {
                            "id": questions[i]["id"],
                            "source_ref": questions[i]["source_ref"],
                            "option_count": len(questions[i]["options"]),
                            "answer_keys": questions[i]["answer_keys"],
                        }
                        for i in indices
                    ],
                }
            )

    counts = {
        "total": len(questions),
        "single": sum(1 for q in questions if q["type"] == "single"),
        "multi": sum(1 for q in questions if q["type"] == "multi"),
        "chapters": len(chapters_report),
        "sections": len(sections_report),
    }
    marker_notes = meta.get("nonstandard_option_markers", [])
    return {
        "schema": SCHEMA_VERSION,
        "bank_version": dataset["bank_version"],
        "built_at": built_at,
        "input_path": input_path,
        "output_path": output_path,
        "input_sha256": input_sha256,
        "output_sha256": output_sha256,
        "counts": counts,
        "chapters": chapters_report,
        "sections": sections_report,
        "five_option_questions": five_option,
        "duplicate_candidates": duplicate_details,
        "unclassified_lines": meta.get("unclassified_lines", []),
        "anomalies": {
            "nonstandard_option_markers_count": len(marker_notes),
            "nonstandard_option_markers": marker_notes,
            "same_stem_groups_count": len(same_stem_groups),
            "same_stem_groups": same_stem_groups,
            "warnings": [],
        },
        "preprocessing": meta.get("preprocessing", {}),
    }


def _atomic_write_text(path: Path, text: str) -> bytes:
    data = text.encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(path.name + f".tmp.{os.getpid()}")
    try:
        tmp_path.write_bytes(data)
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
    return data


def build_questions_files(
    input_path: str | os.PathLike[str],
    output_path: str | os.PathLike[str],
    report_path: str | os.PathLike[str],
) -> dict[str, Any]:
    """完整构建流程：读输入 → 解析校验 → 写 questions.json 与报告。"""
    input_p = Path(input_path)
    output_p = Path(output_path)
    report_p = Path(report_path)

    try:
        raw_bytes = input_p.read_bytes()
    except OSError as exc:
        raise BuildError([f"无法读取输入文件 {input_p}: {exc}"]) from exc
    input_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    try:
        raw_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BuildError([f"输入文件不是合法 UTF-8: {exc}"]) from exc
    if raw_text.startswith("\ufeff"):
        raw_text = raw_text[1:]

    dataset, meta, duplicate_details, _final_questions = build_dataset(
        raw_text, input_sha256
    )
    output_text = serialize_bank(dataset)
    output_bytes = output_text.encode("utf-8")
    output_sha256 = hashlib.sha256(output_bytes).hexdigest()
    built_at = (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    report = _build_report(
        dataset,
        meta,
        duplicate_details,
        input_path=str(input_path),
        output_path=str(output_path),
        input_sha256=input_sha256,
        output_sha256=output_sha256,
        built_at=built_at,
    )

    try:
        _atomic_write_text(output_p, output_text)
        _atomic_write_text(
            report_p, json.dumps(report, ensure_ascii=False, indent=2) + "\n"
        )
    except OSError as exc:
        raise BuildError([f"写出构建产物失败: {exc}"]) from exc
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="构建《思想道德与法治》静态题库 questions.json（仅标准库）"
    )
    parser.add_argument(
        "--input",
        default="docs/source/sizheng_review.txt",
        help="输入提取文本（默认 docs/source/sizheng_review.txt）",
    )
    parser.add_argument(
        "--output",
        default="app/data/questions.json",
        help="输出题库 JSON（默认 app/data/questions.json）",
    )
    parser.add_argument(
        "--report",
        default="data/build_report.json",
        help="输出构建报告（默认 data/build_report.json）",
    )
    args = parser.parse_args(argv)
    try:
        report = build_questions_files(args.input, args.output, args.report)
    except BuildError as exc:
        print(f"构建失败（{len(exc.errors)} 项错误）：", file=sys.stderr)
        for item in exc.errors:
            print(f"  - {item}", file=sys.stderr)
        return 1
    counts = report["counts"]
    print(
        f"构建完成：{counts['total']} 题"
        f"（单选 {counts['single']} / 多选 {counts['multi']}）"
    )
    print(f"输出：{args.output}  sha256={report['output_sha256']}")
    print(f"报告：{args.report}")
    print(f"bank_version={report['bank_version']}")
    if report["duplicate_candidates"]:
        print(
            f"重复题候选：{len(report['duplicate_candidates'])} 组"
            "（已按规则追加 -2、-3… 后缀）"
        )
    if report["five_option_questions"]:
        refs = ", ".join(
            item["source_ref"] for item in report["five_option_questions"]
        )
        print(f"5 选项题：{len(report['five_option_questions'])} 道（{refs}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
