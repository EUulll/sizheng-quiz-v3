#!/usr/bin/env python3
"""复核静态题库 questions.json 的全部硬校验并打印摘要。

用法：
  python3 scripts/verify_bank.py
  python3 scripts/verify_bank.py --questions app/data/questions.json
  python3 scripts/verify_bank.py --input docs/source/sizheng_review.txt
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = Path(__file__).resolve().parent
for _p in (str(ROOT), str(SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import build_questions  # noqa: E402

DEFAULT_QUESTIONS = "app/data/questions.json"


def verify_bank(
    questions_path: str | Path, input_path: str | Path | None = None
) -> tuple[dict[str, Any] | None, list[str]]:
    """读取并校验 questions.json；返回 (dataset, errors)。"""
    path = Path(questions_path)
    errors: list[str] = []
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return None, [f"无法读取题库文件 {path}: {exc}"]
    try:
        dataset = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        return None, [f"题库 JSON 解析失败: {exc}"]

    errors.extend(build_questions.validate_dataset(dataset))

    if input_path is not None:
        input_p = Path(input_path)
        try:
            actual_sha = hashlib.sha256(input_p.read_bytes()).hexdigest()
        except OSError as exc:
            errors.append(f"无法读取输入文件 {input_p}: {exc}")
        else:
            source = dataset.get("source") if isinstance(dataset, dict) else None
            declared_sha = (
                source.get("input_sha256") if isinstance(source, dict) else None
            )
            if actual_sha != declared_sha:
                errors.append(
                    "input_sha256 不一致: "
                    f"输入文件 {actual_sha} != source.input_sha256 {declared_sha!r}"
                )
            else:
                # 供摘要输出使用
                if isinstance(dataset, dict):
                    dataset.setdefault("_verified_input_sha256", actual_sha)
    return dataset, errors


def _summary_lines(dataset: dict[str, Any]) -> list[str]:
    questions = dataset["questions"]
    total = len(questions)
    single = sum(1 for q in questions if q["type"] == "single")
    multi = sum(1 for q in questions if q["type"] == "multi")
    lines = [
        f"题库校验通过：schema={dataset['schema']} bank_version={dataset['bank_version']}",
        f"题量：{total}（单选 {single} / 多选 {multi}）",
    ]
    for chapter in dataset["chapters"]:
        code = chapter["code"]
        ch_qs = [q for q in questions if q["chapter_code"] == code]
        ch_single = sum(1 for q in ch_qs if q["type"] == "single")
        ch_multi = sum(1 for q in ch_qs if q["type"] == "multi")
        lines.append(
            f"  - {chapter['title']} [{code}]: {len(ch_qs)}"
            f"（单选 {ch_single} / 多选 {ch_multi}）"
        )
    # 5 选项题与重复题（按内容哈希分组）
    five = [q for q in questions if len(q["options"]) == 5]
    lines.append(
        f"5 选项题：{len(five)} 道"
        + (
            "（"
            + "；".join(
                f"{q['source_ref']} -> {''.join(q['answer_keys'])}" for q in five
            )
            + "）"
            if five
            else ""
        )
    )
    hash_counts: dict[str, int] = {}
    for q in questions:
        h = build_questions.question_hash(
            q["type"], q["stem"], q["options"], q["answer_keys"]
        )
        hash_counts[h] = hash_counts.get(h, 0) + 1
    dup_groups = sum(1 for n in hash_counts.values() if n > 1)
    lines.append(
        f"重复题候选：{dup_groups} 组；id 唯一性与内容哈希/后缀规则：通过；"
        "题号连续、答案键合法、选项规范化去重：通过"
    )
    if "_verified_input_sha256" in dataset:
        lines.append(f"输入文件 sha256 一致：{dataset['_verified_input_sha256']}")
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="复核静态题库 questions.json 的硬校验")
    parser.add_argument(
        "questions_pos",
        nargs="?",
        default=None,
        metavar="QUESTIONS",
        help=f"题库 JSON 路径（默认 {DEFAULT_QUESTIONS}）",
    )
    parser.add_argument(
        "--questions",
        dest="questions_opt",
        default=None,
        help=f"题库 JSON 路径（默认 {DEFAULT_QUESTIONS}）",
    )
    parser.add_argument(
        "--input",
        default=None,
        help="可选：输入提取文本路径，用于校验 source.input_sha256",
    )
    args = parser.parse_args(argv)
    questions_path = args.questions_opt or args.questions_pos or DEFAULT_QUESTIONS
    dataset, errors = verify_bank(questions_path, args.input)
    if errors:
        print(f"题库校验失败（{len(errors)} 项错误）：{questions_path}", file=sys.stderr)
        for item in errors:
            print(f"  - {item}", file=sys.stderr)
        return 1
    assert dataset is not None
    print(f"校验文件：{questions_path}")
    for line in _summary_lines(dataset):
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
