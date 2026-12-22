"""Wrong-book 2.0 domain logic.

Wrong items carry two independent source flags (practice_wrong / exam_wrong),
an active/mastered state machine, ERP/Ebbinghaus-inspired risk scoring and a
weighted random redo queue. Internal helpers accept ``now`` and ``rng`` so
tests can be deterministic.
"""

from __future__ import annotations

import json
import math
import random
import secrets
import sqlite3
import time

from app import db
from app.errors import ApiError

AUTO_MASTER_STREAK = 3
REVIEW_INTERVALS = [0, 20 * 60, 12 * 3600, 24 * 3600, 2 * 86400, 4 * 86400, 7 * 86400, 15 * 86400]
STAGE_FACTORS = {0: 1.25, 1: 1.05, 2: 0.85}
DEFAULT_STAGE_FACTOR = 0.8
VALID_SCOPES = ("all", "exam", "practice")

TAG_ERROR_PRONE = "易错"
TAG_FORGOTTEN = "可能遗忘"

ITEM_SELECT = """
SELECT wi.qid AS qid,
       wi.practice_wrong, wi.exam_wrong, wi.status, wi.added_at, wi.last_wrong_at,
       wi.last_wrong_selected, wi.wrong_count, wi.practice_wrong_count,
       wi.exam_wrong_count, wi.correct_streak, wi.review_count, wi.lapse_count,
       wi.mastery_stage, wi.last_review_at, wi.due_at, wi.mastered_at,
       wi.mastered_by, wi.updated_at,
       q.chapter_code, q.chapter_title, q.section_order, q.number, q.type,
       q.global_order, q.stem, q.answer_keys AS answer_keys_str, q.active AS q_active,
       COALESCE(s.attempts, 0) AS s_attempts,
       COALESCE(s.correct_count, 0) AS s_correct_count,
       COALESCE(s.wrong_count, 0) AS s_wrong_count
FROM wrong_items wi
JOIN questions q ON q.id = wi.qid
LEFT JOIN question_stats s ON s.qid = wi.qid
"""


def _field(item, key, default=None):
    """Read a field from either a dict or a sqlite3.Row, tolerating absence."""
    if item is None:
        return default
    try:
        return item[key]
    except (KeyError, IndexError, TypeError):
        return default


def _int(value, default=0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# ---- risk / flags / weights ------------------------------------------------

def compute_risk(item, now: int) -> float:
    """Forgetting risk in [0, 1] for a wrong item at time ``now``."""
    status = _field(item, "status", "active") or "active"
    if status == "mastered":
        return 0.0
    stage = _int(_field(item, "mastery_stage", 0), 0)
    if stage <= 0:
        return 1.0
    base = _field(item, "last_review_at")
    if base is None:
        base = _field(item, "last_wrong_at", 0) or 0
    elapsed = max(0, int(now) - _int(base, 0))
    interval = REVIEW_INTERVALS[min(stage, 7)]
    if interval <= 0:
        return 1.0
    risk = 1.0 - math.exp(-elapsed / float(interval))
    return max(0.0, min(1.0, risk))


def is_forgetting(item, risk: float, now: int) -> bool:
    status = _field(item, "status", "active") or "active"
    if status == "mastered":
        return False
    stage = _int(_field(item, "mastery_stage", 0), 0)
    if stage <= 0:
        return True
    if risk >= 0.5:
        return True
    due = _field(item, "due_at")
    return due is not None and _int(due, 0) <= int(now)


def is_error_prone(item, stats) -> bool:
    wrong_count = _int(_field(item, "wrong_count", 0), 0)
    lapse_count = _int(_field(item, "lapse_count", 0), 0)
    if wrong_count >= 2 or lapse_count >= 1:
        return True
    if stats is not None:
        attempts = _int(_field(stats, "attempts", 0), 0)
        stats_wrong = _int(_field(stats, "wrong_count", 0), 0)
        if attempts >= 2 and (stats_wrong / attempts) >= 0.5:
            return True
    return False


def compute_weight(item, stats, now: int) -> float:
    risk = compute_risk(item, now)
    wrong_count = _int(_field(item, "wrong_count", 0), 0)
    lapse_count = _int(_field(item, "lapse_count", 0), 0)
    stage = _int(_field(item, "mastery_stage", 0), 0)
    stage_factor = STAGE_FACTORS.get(stage, DEFAULT_STAGE_FACTOR)
    return (
        (1.0 + 2.5 * risk)
        * (1.0 + 0.45 * min(max(wrong_count - 1, 0), 5))
        * (1.0 + 0.35 * min(lapse_count, 4))
        * stage_factor
    )


# Convenience alias matching the alternate name used in design discussions.
item_weights = compute_weight


def _stats_from_row(row) -> dict:
    return {
        "attempts": _int(row["s_attempts"], 0),
        "correct_count": _int(row["s_correct_count"], 0),
        "wrong_count": _int(row["s_wrong_count"], 0),
    }


def item_to_dto(row, now: int, stats: dict | None = None) -> dict:
    """Convert a joined wrong_items+questions row into the public wrong item DTO."""
    if stats is None:
        stats = _stats_from_row(row)
    status = row["status"]
    mastered = status == "mastered"
    risk = 0.0 if mastered else compute_risk(row, now)
    risk_percent = 0 if mastered else int(round(risk * 100))
    error_prone = is_error_prone(row, stats)
    forgetting = False if mastered else is_forgetting(row, risk, now)
    if mastered:
        tags = []
    else:
        tags = []
        if error_prone:
            tags.append(TAG_ERROR_PRONE)
        if forgetting:
            tags.append(TAG_FORGOTTEN)
    selected = sorted(list(row["last_wrong_selected"] or ""))
    answer_keys = list(row["answer_keys_str"] or "")
    exam_wrong = bool(row["exam_wrong"])
    practice_wrong = bool(row["practice_wrong"])
    return {
        "id": row["qid"],
        "chapter_code": row["chapter_code"],
        "chapter_title": row["chapter_title"],
        "section_order": int(row["section_order"]),
        "number": int(row["number"]),
        "type": row["type"],
        "global_order": int(row["global_order"]),
        "stem": row["stem"],
        "selected": selected,
        "answer_keys": answer_keys,
        "attempts": stats["attempts"],
        "stats": {
            "attempts": stats["attempts"],
            "correct_count": stats["correct_count"],
            "wrong_count": stats["wrong_count"],
        },
        "added_at": int(row["added_at"]),
        "last_wrong_at": int(row["last_wrong_at"]),
        "wrong_count": int(row["wrong_count"]),
        "practice_wrong_count": int(row["practice_wrong_count"]),
        "exam_wrong_count": int(row["exam_wrong_count"]),
        "in_exam_wrong": exam_wrong,
        "in_practice_wrong": practice_wrong,
        "status": status,
        "correct_streak": int(row["correct_streak"]),
        "required_streak": AUTO_MASTER_STREAK,
        "mastery_stage": int(row["mastery_stage"]),
        "review_count": int(row["review_count"]),
        "lapse_count": int(row["lapse_count"]),
        "last_review_at": row["last_review_at"],
        "due_at": row["due_at"],
        "mastered_at": row["mastered_at"],
        "mastered_by": row["mastered_by"],
        "risk": risk,
        "risk_percent": risk_percent,
        "forgetting": forgetting,
        "error_prone": error_prone,
        "tags": tags,
    }


def _counts_from_rows(rows) -> dict:
    counts = {"exam": 0, "practice": 0, "mastered": 0, "active": 0, "all": 0, "both": 0}
    for row in rows:
        counts["all"] += 1
        if row["status"] == "mastered":
            counts["mastered"] += 1
            continue
        counts["active"] += 1
        exam_wrong = bool(row["exam_wrong"])
        practice_wrong = bool(row["practice_wrong"])
        if exam_wrong:
            counts["exam"] += 1
        if practice_wrong:
            counts["practice"] += 1
        if exam_wrong and practice_wrong:
            counts["both"] += 1
    return counts


def get_counts(conn: sqlite3.Connection, bank: str = db.DEFAULT_BANK) -> dict:
    rows = conn.execute(
        ITEM_SELECT + " WHERE q.active = 1 AND q.bank = ? ORDER BY q.global_order, q.id",
        (db.normalize_bank(bank),),
    ).fetchall()
    return _counts_from_rows(rows)


def get_wrong_book(conn: sqlite3.Connection, now: int | None = None,
                   bank: str = db.DEFAULT_BANK) -> dict:
    if now is None:
        now = int(time.time())
    rows = conn.execute(
        ITEM_SELECT + " WHERE q.active = 1 AND q.bank = ? ORDER BY q.global_order, q.id",
        (db.normalize_bank(bank),),
    ).fetchall()
    dtos = [item_to_dto(row, now) for row in rows]
    counts = _counts_from_rows(rows)
    items = [d for d in dtos if d["status"] == "active"]
    categories = {
        "exam": [d for d in items if d["in_exam_wrong"]],
        "practice": [d for d in items if d["in_practice_wrong"]],
        "mastered": [d for d in dtos if d["status"] == "mastered"],
    }
    return {
        "count": counts["active"],
        "counts": counts,
        "items": items,
        "categories": categories,
    }


def get_item_dto(conn: sqlite3.Connection, qid: str, now: int) -> dict | None:
    row = conn.execute(ITEM_SELECT + " WHERE wi.qid = ?", (qid,)).fetchone()
    if row is None:
        return None
    return item_to_dto(row, now)


# ---- redo queue ------------------------------------------------------------

def _pick_weighted(pool: list, rng) -> dict:
    """Pick one candidate (dict with 'weight') proportionally to weight."""
    total = sum(max(0.0, float(p["weight"])) for p in pool)
    if total <= 0:
        idx = rng.randrange(len(pool)) if hasattr(rng, "randrange") else int(rng.random() * len(pool))
        if idx >= len(pool):
            idx = len(pool) - 1
        return pool.pop(idx)
    if hasattr(rng, "random"):
        r = float(rng.random()) * total
    elif hasattr(rng, "uniform"):
        r = float(rng.uniform(0, total))
    else:
        r = random.random() * total
    acc = 0.0
    chosen = len(pool) - 1
    for i, p in enumerate(pool):
        acc += max(0.0, float(p["weight"]))
        if r < acc:
            chosen = i
            break
    return pool.pop(chosen)


def weighted_order(candidates: list, rng, limit: int, first_qid: str | None = None) -> list:
    """Weighted random sampling without replacement; returns ordered ids."""
    pool = [dict(c) for c in candidates]
    ordered = []
    if first_qid is not None:
        for i, item in enumerate(pool):
            if item["id"] == first_qid:
                ordered.append(pool.pop(i)["id"])
                break
    while pool:
        if limit > 0 and len(ordered) >= limit:
            break
        ordered.append(_pick_weighted(pool, rng)["id"])
    return ordered


def _validate_scope(raw) -> str:
    if raw is None:
        return "all"
    if not isinstance(raw, str) or raw not in VALID_SCOPES:
        raise ApiError(400, "invalid_scope", "scope 只能是 all、exam 或 practice")
    return raw


def _validate_limit(raw) -> int:
    if raw is None:
        return 20
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ApiError(400, "invalid_limit", "limit 必须是 0–100 的整数")
    if raw < 0 or raw > 100:
        raise ApiError(400, "invalid_limit", "limit 必须是 0–100 的整数")
    return raw


def _row_weight(row, now: int) -> float:
    stats = _stats_from_row(row)
    return compute_weight(row, stats, now)


def build_redo_queue(conn: sqlite3.Connection, scope="all", limit=20, first_qid=None,
                     now: int | None = None, rng=None, bank: str = db.DEFAULT_BANK) -> dict:
    """Create a weighted-random redo round snapshot (or an empty result)."""
    if now is None:
        now = int(time.time())
    bank = db.normalize_bank(bank)
    scope = _validate_scope(scope)
    limit = _validate_limit(limit)
    if first_qid is not None and not isinstance(first_qid, str):
        raise ApiError(400, "invalid_first_qid", "first_qid 必须是题目 ID")
    if rng is None:
        rng = secrets.SystemRandom()

    conn.execute("BEGIN IMMEDIATE")
    try:
        rows = conn.execute(
            ITEM_SELECT + " WHERE q.active = 1 AND q.bank = ? ORDER BY q.global_order, q.id",
            (bank,),
        ).fetchall()
        counts = _counts_from_rows(rows)
        active_rows = [r for r in rows if r["status"] == "active"]
        if scope == "exam":
            candidates = [r for r in active_rows if r["exam_wrong"]]
        elif scope == "practice":
            candidates = [r for r in active_rows if r["practice_wrong"]]
        else:
            candidates = active_rows

        candidate_ids = {r["qid"] for r in candidates}
        if first_qid is not None and first_qid not in candidate_ids:
            raise ApiError(400, "invalid_first_qid", "first_qid 不在本轮重刷候选池中")

        total_active = counts["active"]
        eligible_count = len(candidates)
        if eligible_count == 0:
            conn.execute("COMMIT")
            return {
                "round_id": None,
                "scope": scope,
                "limit": limit,
                "total_active": total_active,
                "eligible_count": 0,
                "selected_count": 0,
                "created_at": now,
                "queue": [],
                "items": [],
            }

        by_id = {}
        computed = []
        for row in candidates:
            weight = _row_weight(row, now)
            risk = compute_risk(row, now)
            stats = _stats_from_row(row)
            error_prone = is_error_prone(row, stats)
            forgetting = is_forgetting(row, risk, now)
            tags = []
            if error_prone:
                tags.append(TAG_ERROR_PRONE)
            if forgetting:
                tags.append(TAG_FORGOTTEN)
            by_id[row["qid"]] = {
                "id": row["qid"],
                "chapter_code": row["chapter_code"],
                "section_order": int(row["section_order"]),
                "number": int(row["number"]),
                "type": row["type"],
                "global_order": int(row["global_order"]),
                "risk": risk,
                "risk_percent": int(round(risk * 100)),
                "forgetting": forgetting,
                "error_prone": error_prone,
                "tags": tags,
                "correct_streak": int(row["correct_streak"]),
                "required_streak": AUTO_MASTER_STREAK,
                "weight": weight,
            }
            computed.append({"id": row["qid"], "weight": weight})

        queue = weighted_order(computed, rng, limit, first_qid=first_qid)
        round_id = "r_" + secrets.token_hex(6)
        conn.execute(
            "INSERT INTO redo_rounds(id, bank, created_at, scope, limit_count, qids_json) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (round_id, bank, now, scope, limit,
             json.dumps(queue, ensure_ascii=False, separators=(",", ":"))),
        )
        conn.execute("COMMIT")
        return {
            "round_id": round_id,
            "scope": scope,
            "limit": limit,
            "total_active": total_active,
            "eligible_count": eligible_count,
            "selected_count": len(queue),
            "created_at": now,
            "queue": queue,
            "items": [by_id[qid] for qid in queue],
        }
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


# Backwards/alias-friendly name used by some callers/tests.
create_redo_queue = build_redo_queue


# ---- manual master / unmaster ----------------------------------------------

def _require_wrong_item(conn: sqlite3.Connection, qid_raw, bank: str | None = None) -> str:
    if not isinstance(qid_raw, str) or not qid_raw.strip():
        raise ApiError(404, "not_found", "错题不存在")
    qid = qid_raw.strip()
    if bank is None:
        row = conn.execute("SELECT 1 FROM wrong_items WHERE qid = ?", (qid,)).fetchone()
    else:
        row = conn.execute(
            "SELECT 1 FROM wrong_items w JOIN questions q ON q.id = w.qid "
            "WHERE w.qid = ? AND q.bank = ?",
            (qid, bank),
        ).fetchone()
    if row is None:
        raise ApiError(404, "not_found", "错题不存在")
    return qid


def master(conn: sqlite3.Connection, qid_raw, now: int | None = None,
           bank: str = db.DEFAULT_BANK) -> dict:
    if now is None:
        now = int(time.time())
    bank = db.normalize_bank(bank)
    conn.execute("BEGIN IMMEDIATE")
    try:
        qid = _require_wrong_item(conn, qid_raw, bank)
        row = conn.execute("SELECT status FROM wrong_items WHERE qid = ?", (qid,)).fetchone()
        if row["status"] != "mastered":
            conn.execute(
                """
                UPDATE wrong_items
                SET status = 'mastered', mastered_by = 'manual', mastered_at = ?,
                    correct_streak = 0, mastery_stage = 0, due_at = NULL, updated_at = ?
                WHERE qid = ?
                """,
                (now, now, qid),
            )
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    item = get_item_dto(conn, qid, now)
    return {"ok": True, "qid": qid, "item": item, "counts": get_counts(conn, bank=bank)}


def unmaster(conn: sqlite3.Connection, qid_raw, now: int | None = None,
             bank: str = db.DEFAULT_BANK) -> dict:
    if now is None:
        now = int(time.time())
    bank = db.normalize_bank(bank)
    conn.execute("BEGIN IMMEDIATE")
    try:
        qid = _require_wrong_item(conn, qid_raw, bank)
        row = conn.execute("SELECT status FROM wrong_items WHERE qid = ?", (qid,)).fetchone()
        if row["status"] == "mastered":
            conn.execute(
                """
                UPDATE wrong_items
                SET status = 'active', mastered_at = NULL, mastered_by = NULL,
                    correct_streak = 0, mastery_stage = 0, due_at = ?,
                    last_review_at = NULL, updated_at = ?
                WHERE qid = ?
                """,
                (now, now, qid),
            )
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    item = get_item_dto(conn, qid, now)
    return {"ok": True, "qid": qid, "item": item, "counts": get_counts(conn, bank=bank)}


# ---- wrong_items updates called from quiz.py / exams.py --------------------

# SQL fragments used to reactivate a mastered item (or keep an active item's
# current streak/stage) while updating its last-wrong fields.
_REACTIVATE_SET = """
    status = 'active',
    correct_streak = CASE WHEN wrong_items.status = 'mastered' THEN 0 ELSE wrong_items.correct_streak END,
    mastery_stage = CASE WHEN wrong_items.status = 'mastered' THEN 0 ELSE wrong_items.mastery_stage END,
    mastered_at = NULL,
    mastered_by = NULL
"""


def apply_sequential_wrong(conn: sqlite3.Connection, qid: str, selected_str: str, now: int) -> None:
    """Sequential practice wrong answer: enter/reactivate the practice wrong book."""
    conn.execute(
        """
        INSERT INTO wrong_items (
            qid, practice_wrong, exam_wrong, status, added_at, last_wrong_at,
            last_wrong_selected, wrong_count, practice_wrong_count, exam_wrong_count,
            correct_streak, review_count, lapse_count, mastery_stage,
            last_review_at, due_at, mastered_at, mastered_by, updated_at
        ) VALUES (?, 1, 0, 'active', ?, ?, ?, 1, 1, 0, 0, 0, 0, 0, NULL, ?, NULL, NULL, ?)
        ON CONFLICT(qid) DO UPDATE SET
            practice_wrong = 1,
            practice_wrong_count = wrong_items.practice_wrong_count + 1,
            wrong_count = wrong_items.wrong_count + 1,
            last_wrong_at = excluded.last_wrong_at,
            last_wrong_selected = excluded.last_wrong_selected,
            due_at = excluded.due_at,
            updated_at = excluded.updated_at,
        """ + _REACTIVATE_SET,
        (qid, now, now, selected_str, now, now),
    )


def apply_review_answer(conn: sqlite3.Connection, qid: str, selected_str: str,
                        is_correct: bool, round_first: bool, now: int) -> None:
    """Update wrong_items for a review-mode submission.

    Non-first answers within the same redo round are graded normally, but do
    not advance mastery progress and do not increment mistake counters.
    """
    item = conn.execute("SELECT * FROM wrong_items WHERE qid = ?", (qid,)).fetchone()
    if is_correct:
        if not round_first:
            return
        if item is None:
            return
        if item["status"] == "mastered":
            conn.execute(
                "UPDATE wrong_items SET review_count = review_count + 1, updated_at = ? WHERE qid = ?",
                (now, qid),
            )
            return
        new_streak = int(item["correct_streak"]) + 1
        new_stage = min(new_streak, 7)
        if new_streak >= AUTO_MASTER_STREAK:
            conn.execute(
                """
                UPDATE wrong_items
                SET correct_streak = ?, mastery_stage = ?, review_count = review_count + 1,
                    last_review_at = ?, due_at = NULL, status = 'mastered',
                    mastered_at = ?, mastered_by = 'auto', updated_at = ?
                WHERE qid = ?
                """,
                (new_streak, new_stage, now, now, now, qid),
            )
        else:
            due_at = now + REVIEW_INTERVALS[min(new_stage, 7)]
            conn.execute(
                """
                UPDATE wrong_items
                SET correct_streak = ?, mastery_stage = ?, review_count = review_count + 1,
                    last_review_at = ?, due_at = ?, updated_at = ?
                WHERE qid = ?
                """,
                (new_streak, new_stage, now, due_at, now, qid),
            )
        return

    # Wrong answer in review mode.
    if round_first:
        conn.execute(
            """
            INSERT INTO wrong_items (
                qid, practice_wrong, exam_wrong, status, added_at, last_wrong_at,
                last_wrong_selected, wrong_count, practice_wrong_count, exam_wrong_count,
                correct_streak, review_count, lapse_count, mastery_stage,
                last_review_at, due_at, mastered_at, mastered_by, updated_at
            ) VALUES (?, 1, 0, 'active', ?, ?, ?, 1, 1, 0, 0, 0, 1, 0, ?, ?, NULL, NULL, ?)
            ON CONFLICT(qid) DO UPDATE SET
                practice_wrong = 1,
                practice_wrong_count = wrong_items.practice_wrong_count + 1,
                wrong_count = wrong_items.wrong_count + 1,
                lapse_count = wrong_items.lapse_count + 1,
                correct_streak = 0,
                mastery_stage = 0,
                last_wrong_at = excluded.last_wrong_at,
                last_wrong_selected = excluded.last_wrong_selected,
                last_review_at = excluded.last_review_at,
                due_at = excluded.due_at,
                status = 'active',
                mastered_at = NULL,
                mastered_by = NULL,
                updated_at = excluded.updated_at
            """,
            (qid, now, now, selected_str, now, now, now),
        )
        return

    # Non-first wrong answer in the same round: reactivate + reset streak/stage
    # and refresh last_wrong_* without incrementing counters.
    if item is None:
        conn.execute(
            """
            INSERT INTO wrong_items (
                qid, practice_wrong, exam_wrong, status, added_at, last_wrong_at,
                last_wrong_selected, wrong_count, practice_wrong_count, exam_wrong_count,
                correct_streak, review_count, lapse_count, mastery_stage,
                last_review_at, due_at, mastered_at, mastered_by, updated_at
            ) VALUES (?, 1, 0, 'active', ?, ?, ?, 0, 0, 0, 0, 0, 0, 0, ?, ?, NULL, NULL, ?)
            """,
            (qid, now, now, selected_str, now, now, now),
        )
        return
    conn.execute(
        """
        UPDATE wrong_items
        SET last_wrong_at = ?, last_wrong_selected = ?, status = 'active',
            correct_streak = 0, mastery_stage = 0, mastered_at = NULL,
            mastered_by = NULL, due_at = ?, updated_at = ?
        WHERE qid = ?
        """,
        (now, selected_str, now, now, qid),
    )


def apply_exam_wrong(conn: sqlite3.Connection, qid: str, selected_str: str, now: int) -> None:
    """Wrong or unanswered exam question: upsert an exam wrong item."""
    conn.execute(
        """
        INSERT INTO wrong_items (
            qid, practice_wrong, exam_wrong, status, added_at, last_wrong_at,
            last_wrong_selected, wrong_count, practice_wrong_count, exam_wrong_count,
            correct_streak, review_count, lapse_count, mastery_stage,
            last_review_at, due_at, mastered_at, mastered_by, updated_at
        ) VALUES (?, 0, 1, 'active', ?, ?, ?, 1, 0, 1, 0, 0, 0, 0, NULL, NULL, NULL, NULL, ?)
        ON CONFLICT(qid) DO UPDATE SET
            exam_wrong = 1,
            exam_wrong_count = wrong_items.exam_wrong_count + 1,
            wrong_count = wrong_items.wrong_count + 1,
            last_wrong_at = excluded.last_wrong_at,
            last_wrong_selected = excluded.last_wrong_selected,
            updated_at = excluded.updated_at,
        """ + _REACTIVATE_SET,
        (qid, now, now, selected_str, now),
    )


def wrong_state_for(conn: sqlite3.Connection, qid: str, *, auto_mastered_now: bool = False,
                    streak_counted: bool = False, round_first: bool = False) -> dict | None:
    """Build the ``wrong_state`` payload included in POST /api/answers."""
    row = conn.execute("SELECT * FROM wrong_items WHERE qid = ?", (qid,)).fetchone()
    if row is None:
        return None
    mastered_now = bool(auto_mastered_now) or (row["status"] == "mastered" and bool(streak_counted))
    return {
        "status": row["status"],
        "in_exam_wrong": bool(row["exam_wrong"]),
        "in_practice_wrong": bool(row["practice_wrong"]),
        "mastered": row["status"] == "mastered",
        "mastered_by": row["mastered_by"],
        "correct_streak": int(row["correct_streak"]),
        "required_streak": AUTO_MASTER_STREAK,
        "mastery_stage": int(row["mastery_stage"]),
        "review_count": int(row["review_count"]),
        "lapse_count": int(row["lapse_count"]),
        "due_at": row["due_at"],
        "last_review_at": row["last_review_at"],
        "auto_mastered_now": bool(auto_mastered_now),
        "mastered_now": mastered_now,
        "streak_counted": bool(streak_counted),
        "round_first": bool(round_first),
    }


def detail_wrong_state(conn: sqlite3.Connection, qid: str) -> dict | None:
    """Compact wrong state embedded in GET /api/questions/{qid} stats."""
    row = conn.execute("SELECT * FROM wrong_items WHERE qid = ?", (qid,)).fetchone()
    if row is None:
        return None
    return {
        "status": row["status"],
        "in_exam_wrong": bool(row["exam_wrong"]),
        "in_practice_wrong": bool(row["practice_wrong"]),
        "correct_streak": int(row["correct_streak"]),
        "required_streak": AUTO_MASTER_STREAK,
        "mastery_stage": int(row["mastery_stage"]),
        "lapse_count": int(row["lapse_count"]),
        "mastered_at": row["mastered_at"],
        "mastered_by": row["mastered_by"],
    }
