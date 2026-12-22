"""题库内容规范化与稳定哈希（设计文档 §4）。

本模块仅依赖标准库，供构建脚本、校验脚本、测试与后端复用。
"""

from __future__ import annotations

import hashlib
import json
import unicodedata
from typing import Iterable, Mapping, Sequence

HASH_VERSION = 1


def norm(x: str) -> str:
    """按 v1 规范规范化文本。

    ① Unicode NFKC；② 删除全部 Unicode 空白；③ ASCII 字母转小写；④ 保留标点。
    """
    if not isinstance(x, str):
        raise TypeError("norm() 需要 str")
    text = unicodedata.normalize("NFKC", x)
    text = "".join(ch for ch in text if not ch.isspace())
    return "".join(chr(ord(ch) + 32) if "A" <= ch <= "Z" else ch for ch in text)


def _option_texts(options: Sequence[object]) -> list[str]:
    """接受字符串列表或 [{"key": ..., "text": ...}] 形式的选项列表。"""
    texts: list[str] = []
    for opt in options:
        if isinstance(opt, str):
            texts.append(opt)
        elif isinstance(opt, Mapping):
            texts.append(str(opt["text"]))
        else:
            raise TypeError("选项必须是 str 或含 text 字段的映射")
    return texts


def canonical_payload(
    qtype: str,
    stem: str,
    options: Sequence[object],
    answer_keys: Iterable[str],
) -> str:
    """生成参与哈希的稳定 JSON 载荷（键顺序固定：v,t,s,o,a）。"""
    if qtype not in ("single", "multi"):
        raise ValueError(f"未知题型: {qtype!r}")
    obj = {
        "v": HASH_VERSION,
        "t": qtype,
        "s": norm(stem),
        "o": [norm(t) for t in _option_texts(options)],
        "a": "".join(sorted(answer_keys)),
    }
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def question_hash(
    qtype: str,
    stem: str,
    options: Sequence[object],
    answer_keys: Iterable[str],
) -> str:
    """返回完整 SHA-256 十六进制摘要（64 位小写）。"""
    payload = canonical_payload(qtype, stem, options, answer_keys)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def question_id(
    qtype: str,
    stem: str,
    options: Sequence[object],
    answer_keys: Iterable[str],
) -> str:
    """返回题目内容哈希 id（完整摘要前 16 位十六进制）。"""
    return question_hash(qtype, stem, options, answer_keys)[:16]


def compute_bank_version(questions: Sequence[object]) -> str:
    """题目列表规范化后的稳定 SHA-256（用于 questions.json 的 bank_version）。"""
    normalized = json.dumps(
        questions, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


__all__ = [
    "HASH_VERSION",
    "norm",
    "canonical_payload",
    "question_hash",
    "question_id",
    "compute_bank_version",
]
