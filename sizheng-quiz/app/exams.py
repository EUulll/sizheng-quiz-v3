"""Mock exam (模考) domain logic: paper generation, DTOs, grading and persistence."""

from __future__ import annotations

import json
import secrets
import sqlite3
import time

from app import db, wrongbook
from app.errors import ApiError

SCORE_SCALE = 100
MIN_DURATION_MINUTES = 1
MAX_DURATION_MINUTES = 300
MIN_QUESTION_COUNT = 1
MAX_QUESTION_COUNT = 500

_EXAM_QUESTIONS_SQL = """
SELECT eq.position, q.id, q.type, q.chapter_code, q.chapter_title, q.chapter_order,
       q.section_order, q.number, q.global_order, q.stem, q.options_json, q.answer_keys
FROM exam_questions eq
JOIN questions q ON q.id = eq.qid
WHERE eq.exam_id = ?
ORDER BY eq.position ASC
"""


def _rollback(conn: sqlite3.Connection) -> None:
    try:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
    except sqlite3.Error:
        pass


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


# ---- quota -----------------------------------------------------------------

def allocate_quota(question_count: int, single_ratio: int, multi_ratio: int) -> tuple[int, int]:
    """Largest-remainder allocation of single/multi questions.

    Ties on the fractional remainder are awarded to single-choice questions.
    """
    single_raw = question_count * single_ratio
    multi_raw = question_count * multi_ratio
    single_count, single_rem = divmod(single_raw, 100)
    multi_count, multi_rem = divmod(multi_raw, 100)
    remaining = question_count - single_count - multi_count
    while remaining > 0:
        if single_rem >= multi_rem:
            single_count += 1
            single_rem = -1
        else:
            multi_count += 1
            multi_rem = -1
        remaining -= 1
    return single_count, multi_count


# ---- grading / score -------------------------------------------------------

def grade_answer(qtype: str, answer_keys: str, selected: str) -> bool:
    if qtype == "single":
        return selected == (answer_keys or "")
    return set(selected or "") == set(answer_keys or "")


def _score_hundredths(correct_count: int, question_count: int, scale: int = SCORE_SCALE) -> int:
    """round_half_up(correct * scale * 100 / question_count) using integers."""
    if question_count <= 0:
        return 0
    numerator = correct_count * scale * 100
    return (2 * numerator + question_count) // (2 * question_count)


def _score_display_from_value(value) -> str | None:
    if value is None:
        return None
    hundredths = int(float(value) * 100 + 0.5 + 1e-7)
    return "%d.%02d" % (hundredths // 100, hundredths % 100)


def _format_title(now: int) -> str:
    tm = time.localtime(now)
    return "模考 · %d月%d日 %02d:%02d" % (tm.tm_mon, tm.tm_mday, tm.tm_hour, tm.tm_min)


def _canonical_exam_selected(raw, option_keys: set, qtype: str) -> list:
    if not isinstance(raw, list):
        raise ApiError(400, "invalid_selected", "selected 必须是选项字母数组")
    letters = set()
    for item in raw:
        if not isinstance(item, str) or len(item) != 1:
            raise ApiError(400, "invalid_selected", "selected 只能包含单个选项字母")
        ch = item.upper()
        if ch not in option_keys:
            raise ApiError(400, "invalid_selected", "所选选项不在本题选项范围内")
        letters.add(ch)
    if qtype == "single" and len(letters) > 1:
        raise ApiError(400, "invalid_selected", "单选题最多选择一个选项")
    return sorted(letters)


# ---- DTO builders ----------------------------------------------------------

def _chapter_titles(conn: sqlite3.Connection, chapter_codes: list, bank: str = db.DEFAULT_BANK) -> list:
    if not chapter_codes:
        return []
    placeholders = ",".join("?" for _ in chapter_codes)
    rows = conn.execute(
        "SELECT chapter_code, chapter_title FROM questions "
        "WHERE bank = ? AND chapter_code IN (%s) GROUP BY chapter_code" % placeholders,
        [db.normalize_bank(bank)] + list(chapter_codes),
    ).fetchall()
    titles = {row["chapter_code"]: row["chapter_title"] for row in rows}
    return [titles.get(code, code) for code in chapter_codes]


def _question_dto(row, selected: list, *, include_answer: bool) -> dict:
    qtype = row["type"]
    item = {
        "position": int(row["position"]),
        "id": row["id"],
        "type": qtype,
        "chapter": {
            "code": row["chapter_code"],
            "title": row["chapter_title"],
            "order": int(row["chapter_order"]),
        },
        "section": {
            "order": int(row["section_order"]),
            "label": "单选" if qtype == "single" else "多选",
        },
        "number": int(row["number"]),
        "global_order": int(row["global_order"]),
        "stem": row["stem"],
        "options": json.loads(row["options_json"]),
        "selected": list(selected),
    }
    if include_answer:
        answer_keys = list(row["answer_keys"] or "")
        answered = bool(selected)
        is_correct = bool(answered and grade_answer(qtype, row["answer_keys"], "".join(selected)))
        if not answered:
            result = "unanswered"
        elif is_correct:
            result = "correct"
        else:
            result = "wrong"
        item["answer_keys"] = answer_keys
        item["answered"] = answered
        item["is_correct"] = is_correct
        item["result"] = result
    return item


def _answer_map(conn: sqlite3.Connection, exam_id: str) -> dict:
    result = {}
    for row in conn.execute(
        "SELECT qid, selected FROM exam_answers WHERE exam_id = ?", (exam_id,)
    ):
        selected = row["selected"] or ""
        if selected:
            result[row["qid"]] = selected
    return result


def _build_exam_dto(conn: sqlite3.Connection, exam_row, now: int) -> dict:
    exam_id = exam_row["id"]
    status = exam_row["status"]
    bank = db.normalize_bank(exam_row["bank"] if "bank" in exam_row.keys() else db.DEFAULT_BANK)
    chapter_codes = json.loads(exam_row["chapter_codes"] or "[]")
    config = {
        "bank": bank,
        "chapters": chapter_codes,
        "chapter_titles": _chapter_titles(conn, chapter_codes, bank),
        "duration_minutes": int(exam_row["duration_sec"]) // 60,
        "question_count": int(exam_row["question_count"]),
        "single_ratio": int(exam_row["single_ratio"]),
        "multi_ratio": int(exam_row["multi_ratio"]),
        "single_count": int(exam_row["single_count"]),
        "multi_count": int(exam_row["multi_count"]),
    }
    qrows = conn.execute(_EXAM_QUESTIONS_SQL, (exam_id,)).fetchall()
    answers = _answer_map(conn, exam_id)
    scale = int(exam_row["score_scale"] or SCORE_SCALE)
    started_at = int(exam_row["started_at"])
    deadline_at = int(exam_row["deadline_at"])

    if status == "submitted":
        question_items = []
        for row in qrows:
            selected_str = answers.get(row["id"], "")
            question_items.append(
                _question_dto(row, sorted(list(selected_str)), include_answer=True)
            )
        submitted_at = int(exam_row["submitted_at"]) if exam_row["submitted_at"] is not None else now
        score_value = exam_row["score"]
        if score_value is None:
            score_value = _score_hundredths(
                int(exam_row["correct_count"]), int(exam_row["question_count"]) or 1, scale
            ) / 100.0
        score = float(score_value)
        score_display = _score_display_from_value(score)
        answered_count = int(exam_row["answered_count"])
        unanswered_count = int(exam_row["unanswered_count"])
        correct_count = int(exam_row["correct_count"])
        wrong_count = int(exam_row["wrong_count"])
        submit_reason = exam_row["submit_reason"]
        duration_sec = int(exam_row["duration_sec"])
        elapsed_seconds = max(0, submitted_at - started_at)
        if submit_reason == "timeout":
            # 超时后可能很久才被访问/结算，展示的用时不应超过考试时长。
            elapsed_seconds = min(elapsed_seconds, duration_sec)
        result = {
            "score": score,
            "score_scale": scale,
            "score_display": score_display,
            "correct_count": correct_count,
            "wrong_count": wrong_count,
            "unanswered_count": unanswered_count,
            "answered_count": answered_count,
            "question_count": int(exam_row["question_count"]),
            "submit_reason": submit_reason,
        }
        return {
            "id": exam_id,
            "title": exam_row["title"],
            "status": "submitted",
            "config": config,
            "started_at": started_at,
            "deadline_at": deadline_at,
            "server_time": now,
            "remaining_seconds": 0,
            "duration_sec": duration_sec,
            "question_count": int(exam_row["question_count"]),
            "answered_count": answered_count,
            "unanswered_count": unanswered_count,
            "correct_count": correct_count,
            "wrong_count": wrong_count,
            "submitted_at": submitted_at,
            "submit_reason": submit_reason,
            "elapsed_seconds": elapsed_seconds,
            "score": score,
            "score_scale": scale,
            "score_display": score_display,
            "result": result,
            "questions": question_items,
        }

    # In-progress DTO: never expose answer_keys / is_correct / historical results.
    question_items = []
    for row in qrows:
        selected_str = answers.get(row["id"], "")
        question_items.append(
            _question_dto(row, sorted(list(selected_str)), include_answer=False)
        )
    return {
        "id": exam_id,
        "title": exam_row["title"],
        "status": "in_progress",
        "config": config,
        "started_at": started_at,
        "deadline_at": deadline_at,
        "server_time": now,
        "remaining_seconds": max(0, deadline_at - now),
        "duration_sec": int(exam_row["duration_sec"]),
        "question_count": int(exam_row["question_count"]),
        "answered_count": len(answers),
        "questions": question_items,
        "score": None,
        "score_scale": scale,
        "score_display": None,
        "result": None,
    }


def _summary_dto(row) -> dict:
    score = row["score"]
    score_value = float(score) if score is not None else 0.0
    duration_sec = int(row["duration_sec"])
    elapsed_seconds = max(
        0,
        (int(row["submitted_at"]) if row["submitted_at"] is not None else int(row["started_at"]))
        - int(row["started_at"]),
    )
    if row["submit_reason"] == "timeout":
        elapsed_seconds = min(elapsed_seconds, duration_sec)
    return {
        "id": row["id"],
        "bank": db.normalize_bank(row["bank"] if "bank" in row.keys() else db.DEFAULT_BANK),
        "title": row["title"],
        "status": row["status"],
        "started_at": int(row["started_at"]),
        "submitted_at": int(row["submitted_at"]) if row["submitted_at"] is not None else None,
        "duration_sec": duration_sec,
        "elapsed_seconds": elapsed_seconds,
        "question_count": int(row["question_count"]),
        "score": score_value if score is not None else None,
        "score_scale": int(row["score_scale"] or SCORE_SCALE),
        "score_display": _score_display_from_value(score),
        "correct_count": int(row["correct_count"]),
        "wrong_count": int(row["wrong_count"]),
        "unanswered_count": int(row["unanswered_count"]),
        "submit_reason": row["submit_reason"],
        "chapter_codes": json.loads(row["chapter_codes"] or "[]"),
    }


# ---- finalize --------------------------------------------------------------

def _finalize_exam(conn: sqlite3.Connection, exam_row, now: int, reason: str) -> None:
    """Grade and persist an in-progress exam. Caller owns the transaction."""
    exam_id = exam_row["id"]
    qrows = conn.execute(_EXAM_QUESTIONS_SQL, (exam_id,)).fetchall()
    answers = _answer_map(conn, exam_id)
    submitted_at = now
    correct_count = 0
    wrong_answered = 0
    unanswered_count = 0

    for row in qrows:
        qid = row["id"]
        selected_str = answers.get(qid, "")
        if selected_str:
            is_correct = 1 if grade_answer(row["type"], row["answer_keys"], selected_str) else 0
        else:
            is_correct = 0
        if not selected_str:
            unanswered_count += 1
        elif is_correct:
            correct_count += 1
        else:
            wrong_answered += 1

        conn.execute(
            "INSERT INTO answer_records(qid, mode, selected, is_correct, answered_at, attempt_id) "
            "VALUES (?, 'exam', ?, ?, ?, ?)",
            (qid, selected_str, is_correct, submitted_at, "exam:%s:%s" % (exam_id, qid)),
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
            (qid, is_correct, 0 if is_correct else 1, is_correct, selected_str, submitted_at),
        )
        if selected_str:
            conn.execute(
                "UPDATE exam_answers SET is_correct = ? WHERE exam_id = ? AND qid = ?",
                (is_correct, exam_id, qid),
            )
        if not is_correct:
            wrongbook.apply_exam_wrong(conn, qid, selected_str, submitted_at)

    answered_count = correct_count + wrong_answered
    wrong_count = wrong_answered + unanswered_count
    question_count = int(exam_row["question_count"]) or len(qrows)
    scale = int(exam_row["score_scale"] or SCORE_SCALE)
    hundredths = _score_hundredths(correct_count, question_count, scale)
    score = hundredths / 100.0
    conn.execute(
        """
        UPDATE exams
        SET status = 'submitted', submitted_at = ?, submit_reason = ?, score = ?,
            correct_count = ?, wrong_count = ?, unanswered_count = ?, answered_count = ?
        WHERE id = ? AND status = 'in_progress'
        """,
        (submitted_at, reason, score, correct_count, wrong_count,
         unanswered_count, answered_count, exam_id),
    )
    conn.execute(
        "INSERT INTO events(ts, kind, qid, mode) VALUES (?, 'exam_submit', NULL, 'exam')",
        (submitted_at,),
    )


def finalize_expired(conn: sqlite3.Connection, now: int) -> list:
    """Auto-submit any expired in-progress exams (timeout). Returns their ids."""
    own_tx = not conn.in_transaction
    if own_tx:
        conn.execute("BEGIN IMMEDIATE")
    try:
        rows = conn.execute(
            "SELECT * FROM exams WHERE status = 'in_progress' AND deadline_at <= ? "
            "ORDER BY started_at ASC, id ASC",
            (now,),
        ).fetchall()
        finalized = []
        for row in rows:
            _finalize_exam(conn, row, now, "timeout")
            finalized.append(row["id"])
        if own_tx:
            conn.execute("COMMIT")
        return finalized
    except BaseException:
        if own_tx:
            _rollback(conn)
        raise


# ---- public operations -----------------------------------------------------

def create_exam(conn: sqlite3.Connection, chapters, duration_minutes, question_count,
                single_ratio, multi_ratio, now: int | None = None, rng=None,
                bank: str = db.DEFAULT_BANK, single_count=None, multi_count=None) -> dict:
    """Create a mock exam for one bank.

    Either pass ``single_count``/``multi_count`` to pin the exact number of
    questions of each type (a type may legitimately be 0), or pass
    ``question_count`` plus ``single_ratio``/``multi_ratio`` to derive them.
    """
    if now is None:
        now = int(time.time())
    if rng is None:
        rng = secrets.SystemRandom()
    bank = db.normalize_bank(bank)

    if not isinstance(chapters, list) or not chapters:
        raise ApiError(400, "invalid_chapters", "chapters 必须是非空章节代码数组")
    raw_codes = []
    for item in chapters:
        if not isinstance(item, str) or not item.strip():
            raise ApiError(400, "invalid_chapters", "chapters 必须是非空章节代码数组")
        raw_codes.append(item.strip())
    if not _is_int(duration_minutes) or not (MIN_DURATION_MINUTES <= duration_minutes <= MAX_DURATION_MINUTES):
        raise ApiError(400, "invalid_duration_minutes", "duration_minutes 必须是 1–300 的整数")

    explicit = single_count is not None or multi_count is not None
    if explicit:
        if single_count is None or multi_count is None:
            raise ApiError(
                400, "invalid_question_count",
                "single_count 与 multi_count 必须同时提供",
            )
        if not _is_int(single_count) or not _is_int(multi_count):
            raise ApiError(
                400, "invalid_question_count",
                "single_count 与 multi_count 必须是 0–500 的整数",
            )
        if not (0 <= single_count <= MAX_QUESTION_COUNT) or not (0 <= multi_count <= MAX_QUESTION_COUNT):
            raise ApiError(
                400, "invalid_question_count",
                "single_count 与 multi_count 必须是 0–500 的整数",
            )
        total_count = single_count + multi_count
        if not (MIN_QUESTION_COUNT <= total_count <= MAX_QUESTION_COUNT):
            raise ApiError(
                400, "invalid_question_count",
                "题目总数必须是 1–500 的整数",
            )
        question_count = total_count
        # Ratios become informational only; keep them consistent with the counts.
        single_ratio = int(round(single_count * 100 / total_count))
        multi_ratio = 100 - single_ratio
    else:
        if not _is_int(question_count) or not (MIN_QUESTION_COUNT <= question_count <= MAX_QUESTION_COUNT):
            raise ApiError(400, "invalid_question_count", "question_count 必须是 1–500 的整数")
        if not _is_int(single_ratio) or not _is_int(multi_ratio):
            raise ApiError(400, "invalid_ratio", "single_ratio 与 multi_ratio 必须是整数")
        if not (0 <= single_ratio <= 100) or not (0 <= multi_ratio <= 100) or single_ratio + multi_ratio != 100:
            raise ApiError(400, "invalid_ratio", "single_ratio 与 multi_ratio 必须在 0–100 之间且和为 100")
        single_count, multi_count = allocate_quota(question_count, single_ratio, multi_ratio)

    conn.execute("BEGIN IMMEDIATE")
    try:
        chapter_rows = conn.execute(
            "SELECT chapter_code, chapter_title, MIN(chapter_order) AS chapter_order "
            "FROM questions WHERE active = 1 AND bank = ? GROUP BY chapter_code",
            (bank,),
        ).fetchall()
        chapter_map = {
            row["chapter_code"]: (row["chapter_title"], int(row["chapter_order"]))
            for row in chapter_rows
        }
        for code in raw_codes:
            if code not in chapter_map:
                raise ApiError(400, "invalid_chapters", "未知章节代码：%s" % code)
        ordered_codes = sorted(
            set(raw_codes), key=lambda c: (chapter_map[c][1], c)
        )

        placeholders = ",".join("?" for _ in ordered_codes)
        available = {"single": 0, "multi": 0}
        for row in conn.execute(
            "SELECT type, COUNT(*) AS n FROM questions "
            "WHERE active = 1 AND bank = ? AND chapter_code IN (%s) GROUP BY type" % placeholders,
            [bank] + ordered_codes,
        ):
            available[row["type"]] = int(row["n"])
        if available["single"] < single_count:
            raise ApiError(
                400, "insufficient_questions",
                "所选章节范围内单选题只有 %d 道，不足 %d 道" % (available["single"], single_count),
            )
        if available["multi"] < multi_count:
            raise ApiError(
                400, "insufficient_questions",
                "所选章节范围内多选题只有 %d 道，不足 %d 道" % (available["multi"], multi_count),
            )

        # Auto-finalize expired in-progress exams first; reject if one is active.
        in_progress = conn.execute(
            "SELECT * FROM exams WHERE status = 'in_progress' AND bank = ? "
            "ORDER BY started_at DESC, id DESC",
            (bank,),
        ).fetchall()
        has_active = False
        for row in in_progress:
            if now >= int(row["deadline_at"]):
                _finalize_exam(conn, row, now, "timeout")
            else:
                has_active = True
        if has_active:
            conn.execute("COMMIT")
            raise ApiError(409, "exam_in_progress", "已有进行中的模考，请先继续作答或放弃")

        def _pool(qtype: str) -> list:
            return [
                row["id"]
                for row in conn.execute(
                    "SELECT id FROM questions WHERE active = 1 AND bank = ? AND type = ? "
                    "AND chapter_code IN (%s) ORDER BY global_order, id" % placeholders,
                    [bank, qtype] + ordered_codes,
                )
            ]

        def _draw(pool: list, count: int) -> list:
            remaining = list(pool)
            chosen = []
            for _ in range(count):
                if hasattr(rng, "choice"):
                    pick = rng.choice(remaining)
                elif hasattr(rng, "sample"):
                    pick = remaining[remaining.index(rng.sample(remaining, 1)[0])]
                else:
                    idx = int(float(rng.random()) * len(remaining))
                    if idx >= len(remaining):
                        idx = len(remaining) - 1
                    pick = remaining[idx]
                remaining.remove(pick)
                chosen.append(pick)
            return chosen

        chosen = _draw(_pool("single"), single_count) + _draw(_pool("multi"), multi_count)
        if hasattr(rng, "shuffle"):
            rng.shuffle(chosen)
        else:
            for i in range(len(chosen) - 1, 0, -1):
                j = int(float(rng.random()) * (i + 1))
                if j > i:
                    j = i
                chosen[i], chosen[j] = chosen[j], chosen[i]

        exam_id = "e_" + secrets.token_hex(6)
        title = _format_title(now)
        duration_sec = duration_minutes * 60
        deadline_at = now + duration_sec
        conn.execute(
            """
            INSERT INTO exams (
                id, bank, title, chapter_codes, duration_sec, question_count,
                single_ratio, multi_ratio, single_count, multi_count, score_scale,
                status, started_at, deadline_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'in_progress', ?, ?)
            """,
            (
                exam_id, bank, title,
                json.dumps(ordered_codes, ensure_ascii=False, separators=(",", ":")),
                duration_sec, question_count, single_ratio, multi_ratio,
                single_count, multi_count, SCORE_SCALE, now, deadline_at,
            ),
        )
        conn.executemany(
            "INSERT INTO exam_questions(exam_id, qid, position) VALUES (?, ?, ?)",
            [(exam_id, qid, pos) for pos, qid in enumerate(chosen)],
        )
        row = conn.execute("SELECT * FROM exams WHERE id = ?", (exam_id,)).fetchone()
        dto = _build_exam_dto(conn, row, now)
        conn.execute("COMMIT")
        return dto
    except BaseException:
        _rollback(conn)
        raise


def get_active_exam(conn: sqlite3.Connection, now: int | None = None,
                    bank: str = db.DEFAULT_BANK) -> dict:
    if now is None:
        now = int(time.time())
    bank = db.normalize_bank(bank)
    conn.execute("BEGIN IMMEDIATE")
    try:
        rows = conn.execute(
            "SELECT * FROM exams WHERE status = 'in_progress' AND bank = ? "
            "ORDER BY started_at DESC, id DESC",
            (bank,),
        ).fetchall()
        active_row = None
        finalized_id = None
        for row in rows:
            if now >= int(row["deadline_at"]):
                _finalize_exam(conn, row, now, "timeout")
                finalized_id = row["id"]
            elif active_row is None:
                active_row = row
        if active_row is not None:
            dto = _build_exam_dto(conn, active_row, now)
            conn.execute("COMMIT")
            return {"exam": dto}
        conn.execute("COMMIT")
        if finalized_id is not None:
            return {"exam": None, "finalized_exam_id": finalized_id}
        return {"exam": None}
    except BaseException:
        _rollback(conn)
        raise


def get_exam(conn: sqlite3.Connection, exam_id, now: int | None = None) -> dict:
    if now is None:
        now = int(time.time())
    if not isinstance(exam_id, str) or not exam_id:
        raise ApiError(404, "not_found", "考试不存在")
    row = conn.execute("SELECT * FROM exams WHERE id = ?", (exam_id,)).fetchone()
    if row is None:
        raise ApiError(404, "not_found", "考试不存在")
    if row["status"] == "in_progress" and now >= int(row["deadline_at"]):
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT * FROM exams WHERE id = ?", (exam_id,)).fetchone()
            if row is None:
                _rollback(conn)
                raise ApiError(404, "not_found", "考试不存在")
            if row["status"] == "in_progress" and now >= int(row["deadline_at"]):
                _finalize_exam(conn, row, now, "timeout")
                row = conn.execute("SELECT * FROM exams WHERE id = ?", (exam_id,)).fetchone()
            conn.execute("COMMIT")
        except BaseException:
            _rollback(conn)
            raise
    return _build_exam_dto(conn, row, now)


def list_exams(conn: sqlite3.Connection, limit=20, now: int | None = None,
               bank: str = db.DEFAULT_BANK) -> dict:
    if now is None:
        now = int(time.time())
    bank = db.normalize_bank(bank)
    if limit is None:
        limit = 20
    if isinstance(limit, bool):
        raise ApiError(400, "invalid_limit", "limit 必须是 1–100 的整数")
    if isinstance(limit, str):
        text = limit.strip()
        try:
            limit = int(text)
        except ValueError:
            raise ApiError(400, "invalid_limit", "limit 必须是 1–100 的整数")
    if not isinstance(limit, int):
        raise ApiError(400, "invalid_limit", "limit 必须是 1–100 的整数")
    if limit < 1 or limit > 100:
        raise ApiError(400, "invalid_limit", "limit 必须是 1–100 的整数")
    finalize_expired(conn, now)
    rows = conn.execute(
        "SELECT * FROM exams WHERE status = 'submitted' AND bank = ? "
        "ORDER BY submitted_at DESC, started_at DESC, id DESC LIMIT ?",
        (bank, limit),
    ).fetchall()
    return {"items": [_summary_dto(row) for row in rows]}


def save_exam_answer(conn: sqlite3.Connection, exam_id, qid, selected, now: int | None = None) -> dict:
    if now is None:
        now = int(time.time())
    if not isinstance(exam_id, str) or not exam_id:
        raise ApiError(404, "not_found", "考试不存在")
    conn.execute("BEGIN IMMEDIATE")
    try:
        exam_row = conn.execute("SELECT * FROM exams WHERE id = ?", (exam_id,)).fetchone()
        if exam_row is None:
            raise ApiError(404, "not_found", "考试不存在")
        if exam_row["status"] != "in_progress":
            raise ApiError(409, "exam_submitted", "考试已交卷")
        if now >= int(exam_row["deadline_at"]):
            _finalize_exam(conn, exam_row, now, "timeout")
            conn.execute("COMMIT")
            raise ApiError(409, "exam_expired", "考试时间已到，已自动交卷")

        if not isinstance(qid, str) or not qid:
            raise ApiError(400, "invalid_question", "题目不在本卷中")
        qrow = conn.execute(
            "SELECT q.id, q.type, q.options_json FROM exam_questions eq "
            "JOIN questions q ON q.id = eq.qid WHERE eq.exam_id = ? AND eq.qid = ?",
            (exam_id, qid),
        ).fetchone()
        if qrow is None:
            raise ApiError(400, "invalid_question", "题目不在本卷中")
        option_keys = {opt["key"] for opt in json.loads(qrow["options_json"])}
        canonical = _canonical_exam_selected(selected, option_keys, qrow["type"])
        if canonical:
            selected_str = "".join(canonical)
            conn.execute(
                """
                INSERT INTO exam_answers(exam_id, qid, selected, answered_at, is_correct)
                VALUES (?, ?, ?, ?, NULL)
                ON CONFLICT(exam_id, qid) DO UPDATE SET
                    selected = excluded.selected,
                    answered_at = excluded.answered_at,
                    is_correct = NULL
                """,
                (exam_id, qid, selected_str, now),
            )
        else:
            conn.execute(
                "DELETE FROM exam_answers WHERE exam_id = ? AND qid = ?", (exam_id, qid)
            )
        answered_count = conn.execute(
            "SELECT COUNT(*) AS n FROM exam_answers WHERE exam_id = ?", (exam_id,)
        ).fetchone()["n"]
        conn.execute("COMMIT")
        return {
            "exam_id": exam_id,
            "qid": qid,
            "selected": canonical,
            "answered_count": int(answered_count),
            "question_count": int(exam_row["question_count"]),
            "remaining_seconds": max(0, int(exam_row["deadline_at"]) - now),
            "server_time": now,
            "saved_at": now,
        }
    except BaseException:
        _rollback(conn)
        raise


def submit_exam(conn: sqlite3.Connection, exam_id, now: int | None = None) -> dict:
    if now is None:
        now = int(time.time())
    if not isinstance(exam_id, str) or not exam_id:
        raise ApiError(404, "not_found", "考试不存在")
    conn.execute("BEGIN IMMEDIATE")
    try:
        exam_row = conn.execute("SELECT * FROM exams WHERE id = ?", (exam_id,)).fetchone()
        if exam_row is None:
            raise ApiError(404, "not_found", "考试不存在")
        if exam_row["status"] == "submitted":
            dto = _build_exam_dto(conn, exam_row, now)
            conn.execute("COMMIT")
            return dto
        if exam_row["status"] != "in_progress":
            raise ApiError(404, "not_found", "考试不存在")
        reason = "timeout" if now >= int(exam_row["deadline_at"]) else "manual"
        _finalize_exam(conn, exam_row, now, reason)
        fresh = conn.execute("SELECT * FROM exams WHERE id = ?", (exam_id,)).fetchone()
        dto = _build_exam_dto(conn, fresh, now)
        conn.execute("COMMIT")
        return dto
    except BaseException:
        _rollback(conn)
        raise


def abandon_exam(conn: sqlite3.Connection, exam_id, now: int | None = None) -> dict:
    if now is None:
        now = int(time.time())
    if not isinstance(exam_id, str) or not exam_id:
        raise ApiError(404, "not_found", "考试不存在")
    conn.execute("BEGIN IMMEDIATE")
    try:
        exam_row = conn.execute("SELECT * FROM exams WHERE id = ?", (exam_id,)).fetchone()
        if exam_row is None:
            raise ApiError(404, "not_found", "考试不存在")
        if exam_row["status"] != "in_progress":
            raise ApiError(409, "exam_submitted", "考试已交卷")
        if now >= int(exam_row["deadline_at"]):
            _finalize_exam(conn, exam_row, now, "timeout")
            conn.execute("COMMIT")
            raise ApiError(409, "exam_expired", "考试时间已到，已自动交卷")
        # Explicit child deletes (also covered by ON DELETE CASCADE).
        conn.execute("DELETE FROM exam_answers WHERE exam_id = ?", (exam_id,))
        conn.execute("DELETE FROM exam_questions WHERE exam_id = ?", (exam_id,))
        conn.execute("DELETE FROM exams WHERE id = ?", (exam_id,))
        conn.execute("COMMIT")
        return {"ok": True, "abandoned_id": exam_id}
    except BaseException:
        _rollback(conn)
        raise
