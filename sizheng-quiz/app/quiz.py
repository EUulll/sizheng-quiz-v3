"""Quiz domain logic: grading, answer records, wrong book, progress, queries."""

from __future__ import annotations

import json
import re
import sqlite3
import time

from app import db, exams, wrongbook
from app.errors import ApiError

QID_RE = re.compile(r"^[0-9a-f]{16}(?:-[0-9]+)?$")
VALID_MODES = ("sequential", "review")
VALID_LETTERS = frozenset("ABCDE")


def normalize_qid(raw) -> str | None:
    if not isinstance(raw, str):
        return None
    value = raw.strip().lower()
    if not QID_RE.match(value):
        return None
    return value


def _question_row(conn: sqlite3.Connection, qid: str):
    return conn.execute(
        "SELECT * FROM questions WHERE id = ? AND active = 1", (qid,)
    ).fetchone()


def _options(row) -> list:
    return json.loads(row["options_json"])


def _answer_keys(row) -> list:
    return list(row["answer_keys"] or "")


def _stats_row(conn: sqlite3.Connection, qid: str):
    return conn.execute("SELECT * FROM question_stats WHERE qid = ?", (qid,)).fetchone()


def _in_wrong_book(conn: sqlite3.Connection, qid: str) -> bool:
    row = conn.execute("SELECT status FROM wrong_items WHERE qid = ?", (qid,)).fetchone()
    return row is not None and row["status"] == "active"


def _canonical_selected(raw) -> list:
    """Validate/normalize a selected answer list to sorted unique uppercase letters."""
    if not isinstance(raw, list) or not raw:
        raise ApiError(400, "invalid_selected", "selected 必须是非空的选项字母数组")
    letters = set()
    for item in raw:
        if not isinstance(item, str):
            raise ApiError(400, "invalid_selected", "selected 只能包含选项字母")
        if len(item) != 1:
            raise ApiError(400, "invalid_selected", "selected 只能包含单个选项字母")
        ch = item.upper()
        if ch not in VALID_LETTERS:
            raise ApiError(400, "invalid_selected", "非法选项字母：%s" % item)
        letters.add(ch)
    if not letters:
        raise ApiError(400, "invalid_selected", "selected 不能为空")
    return sorted(letters)


def _validate_mode(raw, *, allow_missing: bool = False):
    if raw is None and allow_missing:
        return "sequential"
    if not isinstance(raw, str) or raw not in VALID_MODES:
        raise ApiError(400, "invalid_mode", "mode 只能是 sequential 或 review")
    return raw


def _validate_attempt_id(raw) -> str:
    if not isinstance(raw, str):
        raise ApiError(400, "invalid_attempt_id", "attempt_id 必须是非空字符串")
    value = raw.strip()
    if not value or len(value) > 128:
        raise ApiError(400, "invalid_attempt_id", "attempt_id 必须是非空字符串")
    return value


def _result_payload(qid, mode, is_correct, selected, answer_keys, stats, wrong_state, idempotent):
    attempts = int(stats["attempts"]) if stats is not None else 0
    correct_count = int(stats["correct_count"]) if stats is not None else 0
    wrong_count = int(stats["wrong_count"]) if stats is not None else 0
    flag = bool(wrong_state is not None and wrong_state.get("status") == "active")
    return {
        "qid": qid,
        "mode": mode,
        "is_correct": bool(is_correct),
        "selected": list(selected),
        "answer_keys": list(answer_keys),
        "attempts": attempts,
        "wrong_book": flag,
        "idempotent": bool(idempotent),
        "in_wrong_book": flag,
        "correct_count": correct_count,
        "wrong_count": wrong_count,
        "wrong_state": wrong_state,
    }


def submit_answer(conn: sqlite3.Connection, qid_raw, mode_raw, selected_raw, attempt_id_raw,
                  now: int | None = None, round_id=None) -> dict:
    """Grade and persist one answer submission inside a BEGIN IMMEDIATE transaction."""
    if now is None:
        now = int(time.time())
    round_id_raw = round_id
    mode = _validate_mode(mode_raw)
    selected = _canonical_selected(selected_raw)
    attempt_id = _validate_attempt_id(attempt_id_raw)
    qid = normalize_qid(qid_raw)
    if qid is None:
        raise ApiError(404, "not_found", "题目不存在")

    # Any expired exam is auto-submitted (timeout) before handling this write.
    try:
        exams.finalize_expired(conn, now)
    except sqlite3.Error:
        pass

    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = conn.execute(
            "SELECT qid, mode, selected, is_correct FROM answer_records WHERE attempt_id = ?",
            (attempt_id,),
        ).fetchone()
        if existing is not None:
            original_qid = existing["qid"]
            qrow = conn.execute("SELECT answer_keys FROM questions WHERE id = ?", (original_qid,)).fetchone()
            answer_keys = list(qrow["answer_keys"] or "") if qrow is not None else []
            stats = _stats_row(conn, original_qid)
            wrong_state = wrongbook.wrong_state_for(conn, original_qid)
            conn.execute("COMMIT")
            return _result_payload(
                original_qid, existing["mode"], bool(existing["is_correct"]),
                list(existing["selected"]), answer_keys, stats, wrong_state, True,
            )

        qrow = _question_row(conn, qid)
        if qrow is None:
            raise ApiError(404, "not_found", "题目不存在")

        option_keys = {opt["key"] for opt in _options(qrow)}
        if any(ch not in option_keys for ch in selected):
            raise ApiError(400, "invalid_selected", "所选选项不在本题选项范围内")

        # Validate the redo round (review mode only) before writing anything.
        round_first = False
        if mode == "review":
            if round_id_raw is not None:
                if not isinstance(round_id_raw, str) or not round_id_raw.strip():
                    raise ApiError(404, "round_not_found", "重刷轮次不存在")
                round_id = round_id_raw.strip()
                round_row = conn.execute(
                    "SELECT qids_json FROM redo_rounds WHERE id = ?", (round_id,)
                ).fetchone()
                if round_row is None:
                    raise ApiError(404, "round_not_found", "重刷轮次不存在")
                try:
                    round_qids = json.loads(round_row["qids_json"])
                except (ValueError, TypeError):
                    round_qids = []
                if qid not in round_qids:
                    raise ApiError(400, "invalid_question", "题目不在本轮重刷队列中")
                seen = conn.execute(
                    "SELECT 1 FROM redo_round_answers WHERE round_id = ? AND qid = ?",
                    (round_id, qid),
                ).fetchone()
                if seen is None:
                    conn.execute(
                        "INSERT INTO redo_round_answers(round_id, qid, answered_at) VALUES (?, ?, ?)",
                        (round_id, qid, now),
                    )
                    round_first = True
                else:
                    round_first = False
            else:
                round_first = True

        answer_keys = _answer_keys(qrow)
        selected_str = "".join(selected)
        if qrow["type"] == "single":
            is_correct = 1 if selected_str == qrow["answer_keys"] else 0
        else:
            is_correct = 1 if set(selected) == set(answer_keys) else 0

        conn.execute(
            "INSERT INTO answer_records(qid, mode, selected, is_correct, answered_at, attempt_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (qid, mode, selected_str, is_correct, now, attempt_id),
        )
        conn.execute(
            """
            INSERT INTO question_stats(
                qid, attempts, correct_count, wrong_count, last_correct, last_selected, last_answered_at
            ) VALUES (?, 1, ?, ?, ?, ?, ?)
            ON CONFLICT(qid) DO UPDATE SET
                attempts = attempts + 1,
                correct_count = correct_count + excluded.correct_count,
                wrong_count = wrong_count + excluded.wrong_count,
                last_correct = excluded.last_correct,
                last_selected = excluded.last_selected,
                last_answered_at = excluded.last_answered_at
            """,
            (qid, 1 if is_correct else 0, 0 if is_correct else 1, is_correct, selected_str, now),
        )

        streak_counted = False
        auto_mastered_now = False
        if mode == "sequential":
            if not is_correct:
                wrongbook.apply_sequential_wrong(conn, qid, selected_str, now)
        else:
            before = conn.execute(
                "SELECT status FROM wrong_items WHERE qid = ?", (qid,)
            ).fetchone()
            wrongbook.apply_review_answer(
                conn, qid, selected_str, bool(is_correct), round_first, now
            )
            if round_first and is_correct and before is not None and before["status"] == "active":
                streak_counted = True
                after = conn.execute(
                    "SELECT status, mastered_by, mastered_at FROM wrong_items WHERE qid = ?",
                    (qid,),
                ).fetchone()
                if (
                    after is not None
                    and after["status"] == "mastered"
                    and after["mastered_by"] == "auto"
                    and after["mastered_at"] == now
                ):
                    auto_mastered_now = True

        conn.execute(
            "INSERT INTO events(ts, kind, qid, mode) VALUES (?, 'submit', ?, ?)",
            (now, qid, mode),
        )
        stats = _stats_row(conn, qid)
        wrong_state = wrongbook.wrong_state_for(
            conn, qid,
            auto_mastered_now=auto_mastered_now,
            streak_counted=streak_counted,
            round_first=bool(mode == "review" and round_first),
        )
        conn.execute("COMMIT")
        return _result_payload(qid, mode, is_correct, selected, answer_keys, stats, wrong_state, False)
    except BaseException:
        try:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def get_progress(conn: sqlite3.Connection, bank: str = db.DEFAULT_BANK) -> dict:
    bank = db.normalize_bank(bank)
    row = conn.execute(
        "SELECT last_qid, last_mode, updated_at FROM progress WHERE bank = ?", (bank,)
    ).fetchone()
    if row is None:
        return {"last_qid": None, "last_mode": "sequential", "updated_at": None}
    return {
        "last_qid": row["last_qid"],
        "last_mode": row["last_mode"] or "sequential",
        "updated_at": row["updated_at"],
    }


def update_progress(conn: sqlite3.Connection, qid_raw, mode_raw, now: int | None = None,
                    bank: str = db.DEFAULT_BANK) -> dict:
    if now is None:
        now = int(time.time())
    bank = db.normalize_bank(bank)
    qid = normalize_qid(qid_raw)
    if qid is None:
        raise ApiError(404, "not_found", "题目不存在")
    mode = _validate_mode(mode_raw, allow_missing=True)
    qrow = _question_row(conn, qid)
    if qrow is None or qrow["bank"] != bank:
        raise ApiError(404, "not_found", "题目不存在")
    try:
        exams.finalize_expired(conn, now)
    except sqlite3.Error:
        pass

    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "INSERT INTO progress(bank, last_qid, last_mode, updated_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(bank) DO UPDATE SET "
            "last_qid = excluded.last_qid, last_mode = excluded.last_mode, "
            "updated_at = excluded.updated_at",
            (bank, qid, mode, now),
        )
        db.record_event(conn, "jump", qid=qid, mode=mode, ts=now)
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    return {"last_qid": qid, "last_mode": mode, "updated_at": now}


def get_banks(conn: sqlite3.Connection) -> list:
    """Return every bank with its active question counts."""
    rows = {}
    for row in conn.execute(
        "SELECT bank, type, COUNT(*) AS n FROM questions WHERE active = 1 GROUP BY bank, type"
    ):
        entry = rows.setdefault(str(row["bank"]), {"single": 0, "multi": 0})
        entry[row["type"]] = int(row["n"])
    out = []
    for code in db.BANK_CODES:
        counts = rows.get(code, {"single": 0, "multi": 0})
        total = counts["single"] + counts["multi"]
        out.append({
            "code": code,
            "title": db.BANK_DEFS[code]["title"],
            "order": int(db.BANK_DEFS[code]["order"]),
            "total": total,
            "single": counts["single"],
            "multi": counts["multi"],
            "available": total > 0,
        })
    return out


def get_bootstrap(conn: sqlite3.Connection, now: int | None = None,
                  bank: str = db.DEFAULT_BANK) -> dict:
    if now is None:
        now = int(time.time())
    bank = db.normalize_bank(bank)
    counts = {"single": 0, "multi": 0}
    for row in conn.execute(
        "SELECT type, COUNT(*) AS n FROM questions WHERE active = 1 AND bank = ? GROUP BY type",
        (bank,),
    ):
        counts[row["type"]] = int(row["n"])
    total = counts["single"] + counts["multi"]

    chapters = []
    for row in conn.execute(
        "SELECT chapter_code, chapter_title, chapter_order, COUNT(*) AS n "
        "FROM questions WHERE active = 1 AND bank = ? "
        "GROUP BY chapter_code, chapter_title, chapter_order "
        "ORDER BY chapter_order, chapter_code",
        (bank,),
    ):
        chapters.append({
            "code": row["chapter_code"],
            "title": row["chapter_title"],
            "order": int(row["chapter_order"]),
            "count": int(row["n"]),
        })

    wrong_counts = wrongbook.get_counts(conn, bank=bank)
    wrong_count = wrong_counts["active"]
    attempt_total = conn.execute(
        "SELECT COUNT(*) AS n FROM answer_records r "
        "JOIN questions q ON q.id = r.qid WHERE q.bank = ?",
        (bank,),
    ).fetchone()["n"]

    active_exam = None
    exam_row = conn.execute(
        "SELECT * FROM exams WHERE status = 'in_progress' AND bank = ? "
        "ORDER BY started_at DESC, id DESC LIMIT 1",
        (bank,),
    ).fetchone()
    if exam_row is not None:
        answered = conn.execute(
            "SELECT COUNT(*) AS n FROM exam_answers WHERE exam_id = ?", (exam_row["id"],)
        ).fetchone()["n"]
        deadline_at = int(exam_row["deadline_at"])
        active_exam = {
            "id": exam_row["id"],
            "title": exam_row["title"],
            "started_at": int(exam_row["started_at"]),
            "deadline_at": deadline_at,
            "remaining_seconds": max(0, deadline_at - now),
            "expired": now >= deadline_at,
            "answered_count": int(answered),
            "question_count": int(exam_row["question_count"]),
        }

    return {
        "bank": {
            "code": bank,
            "title": db.BANK_DEFS[bank]["title"],
            "version": db.get_bank_setting(conn, "bank_version", bank) or "",
            "total": total,
            "single": counts["single"],
            "multi": counts["multi"],
            "chapters": chapters,
        },
        "banks": get_banks(conn),
        "progress": get_progress(conn, bank),
        "wrong_count": int(wrong_count),
        "wrong_counts": wrong_counts,
        "active_exam": active_exam,
        "attempt_total": int(attempt_total),
        "server_time": now,
    }


def get_catalog(conn: sqlite3.Connection, now: int | None = None,
                bank: str = db.DEFAULT_BANK) -> dict:
    if now is None:
        now = int(time.time())
    bank = db.normalize_bank(bank)
    try:
        exams.finalize_expired(conn, now)
    except sqlite3.Error:
        pass
    items = []
    for row in conn.execute(
        """
        SELECT q.id, q.chapter_code, q.section_order, q.number, q.type, q.global_order,
               COALESCE(s.attempts, 0) AS attempts, s.last_correct AS last_correct,
               CASE WHEN w.qid IS NOT NULL THEN 1 ELSE 0 END AS in_wrong_book
        FROM questions q
        LEFT JOIN question_stats s ON s.qid = q.id
        LEFT JOIN wrong_items w ON w.qid = q.id AND w.status = 'active'
        WHERE q.active = 1 AND q.bank = ?
        ORDER BY q.global_order, q.id
        """,
        (bank,),
    ):
        last_correct = row["last_correct"]
        items.append({
            "id": row["id"],
            "chapter_code": row["chapter_code"],
            "section_order": int(row["section_order"]),
            "number": int(row["number"]),
            "type": row["type"],
            "global_order": int(row["global_order"]),
            "active": True,
            "attempts": int(row["attempts"]),
            "last_correct": None if last_correct is None else bool(last_correct),
            "in_wrong_book": bool(row["in_wrong_book"]),
        })
    return {"items": items}


def get_question_detail(conn: sqlite3.Connection, qid_raw, now: int | None = None) -> dict:
    if now is None:
        now = int(time.time())
    qid = normalize_qid(qid_raw)
    if qid is None:
        raise ApiError(404, "not_found", "题目不存在")
    row = _question_row(conn, qid)
    if row is None:
        raise ApiError(404, "not_found", "题目不存在")
    try:
        exams.finalize_expired(conn, now)
    except sqlite3.Error:
        pass

    stats = _stats_row(conn, qid)
    in_wrong = _in_wrong_book(conn, qid)
    last_row = conn.execute(
        "SELECT selected, is_correct, answered_at FROM answer_records "
        "WHERE qid = ? ORDER BY answered_at DESC, id DESC LIMIT 1",
        (qid,),
    ).fetchone()

    last_attempt = None
    if last_row is not None:
        last_attempt = {
            "selected": list(last_row["selected"]),
            "is_correct": bool(last_row["is_correct"]),
            "answer_keys": _answer_keys(row),
            "answered_at": int(last_row["answered_at"]),
        }

    return {
        "question": {
            "id": row["id"],
            "type": row["type"],
            "chapter": {
                "code": row["chapter_code"],
                "title": row["chapter_title"],
                "order": int(row["chapter_order"]),
            },
            "section": {
                "order": int(row["section_order"]),
                "label": "单选" if row["type"] == "single" else "多选",
            },
            "number": int(row["number"]),
            "global_order": int(row["global_order"]),
            "stem": row["stem"],
            "options": _options(row),
        },
        "stats": {
            "attempts": int(stats["attempts"]) if stats is not None else 0,
            "correct_count": int(stats["correct_count"]) if stats is not None else 0,
            "wrong_count": int(stats["wrong_count"]) if stats is not None else 0,
            "in_wrong_book": bool(in_wrong),
            "wrong_state": wrongbook.detail_wrong_state(conn, qid),
        },
        "last_attempt": last_attempt,
    }


def get_wrong_book(conn: sqlite3.Connection, now: int | None = None,
                   bank: str = db.DEFAULT_BANK) -> dict:
    if now is None:
        now = int(time.time())
    try:
        exams.finalize_expired(conn, now)
    except sqlite3.Error:
        pass
    return wrongbook.get_wrong_book(conn, now, bank=bank)
