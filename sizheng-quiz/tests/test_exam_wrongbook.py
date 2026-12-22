"""Tests for mock exams (模考), wrong-book 2.0, schema v2 migration and the
frontend static contract (stdlib unittest only).

Run from the repository root::

    py -m unittest tests.test_exam_wrongbook -v
    py -m unittest discover -s tests -v

The file mixes direct module-level tests (fast, deterministic: quota maths,
risk/weight formulas, weighted redo queue, migration) with HTTP black-box
tests against a real server subprocess (flows, DTO shapes, persistence).
"""

from __future__ import annotations

import json
import math
import os
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.parse
import uuid
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app import db, errors  # noqa: E402
from tests.test_acceptance import HtmlAudit, EXTERNAL_URL_RE, ALLOWED_NAMESPACE_URLS  # noqa: E402
from tests.test_http import BackendTestBase, write_fixture  # noqa: E402

BANK_VERSION = "exam-wrong-test-v1"
EXAM_ID_RE = re.compile(r"^e_[0-9a-f]{12}$")
ROUND_ID_RE = re.compile(r"^r_[0-9a-f]{12}$")
IN_PROGRESS_TITLE_RE = re.compile(r"^模考 · \d{1,2}月\d{1,2}日 \d{2}:\d{2}$")

ZERO_COUNTS = {"exam": 0, "practice": 0, "mastered": 0, "active": 0, "all": 0, "both": 0}
IN_PROGRESS_FORBIDDEN_KEYS = {
    "answer_keys", "is_correct", "last_correct", "last_selected", "last_attempt",
    "correct_count", "wrong_count", "unanswered_count",
}


# ---------------------------------------------------------------------------
# Fixture bank (51 questions, 4 chapters)
#   intro: 5 single (A) + 2 multi (AC)
#   ch1:   4 single (B) + 3 multi (AC)
#   ch2:   34 single (C) + 1 multi (BD)
#   ch3:   1 single (D) + 1 multi (ABCD)
# ---------------------------------------------------------------------------


def _build_bank():
    questions = []
    ids = {}

    def add(qtype, ch_code, ch_title, ch_order, number, section_order, stem, answer_keys):
        global_order = len(questions)
        qid = "%016x" % (0xA000 + global_order)
        keys = ["A", "B", "C", "D"]
        questions.append({
            "id": qid,
            "type": qtype,
            "chapter_code": ch_code,
            "chapter_title": ch_title,
            "chapter_order": ch_order,
            "section_order": section_order,
            "number": number,
            "global_order": global_order,
            "stem": stem,
            "options": [{"key": k, "text": "%s选项%s" % (stem, k)} for k in keys],
            "answer_keys": list(answer_keys),
            "source_ref": "%s/%s/%d" % (ch_title, "单选" if qtype == "single" else "多选", number),
        })
        return qid

    ids["intro_single"] = [
        add("single", "intro", "绪论", 0, i + 1, 0, "绪论单选%d" % (i + 1), ["A"])
        for i in range(5)
    ]
    ids["intro_multi"] = [
        add("multi", "intro", "绪论", 0, i + 1, 1, "绪论多选%d" % (i + 1), ["A", "C"])
        for i in range(2)
    ]
    ids["ch1_single"] = [
        add("single", "ch1", "第一章", 1, i + 1, 0, "第一章单选%d" % (i + 1), ["B"])
        for i in range(4)
    ]
    ids["ch1_multi"] = [
        add("multi", "ch1", "第一章", 1, i + 1, 1, "第一章多选%d" % (i + 1), ["A", "C"])
        for i in range(3)
    ]
    ids["ch2_single"] = [
        add("single", "ch2", "第二章", 2, i + 1, 0, "第二章单选%d" % (i + 1), ["C"])
        for i in range(34)
    ]
    ids["ch2_multi"] = [
        add("multi", "ch2", "第二章", 2, 1, 1, "第二章多选1", ["B", "D"])
    ]
    ids["ch3_single"] = [add("single", "ch3", "第三章", 3, 1, 0, "第三章单选1", ["D"])]
    ids["ch3_multi"] = [add("multi", "ch3", "第三章", 3, 1, 1, "第三章多选1", ["A", "B", "C", "D"])]
    return questions, ids


BANK_QUESTIONS, BANK_IDS = _build_bank()
BANK_CHAPTERS = [
    {"code": "intro", "title": "绪论", "order": 0, "count": 7},
    {"code": "ch1", "title": "第一章", "order": 1, "count": 7},
    {"code": "ch2", "title": "第二章", "order": 2, "count": 35},
    {"code": "ch3", "title": "第三章", "order": 3, "count": 2},
]
ANSWER_BY_QID = {q["id"]: list(q["answer_keys"]) for q in BANK_QUESTIONS}
TYPE_BY_QID = {q["id"]: q["type"] for q in BANK_QUESTIONS}
CHAPTER_BY_QID = {q["id"]: q["chapter_code"] for q in BANK_QUESTIONS}
OPTIONS_BY_QID = {q["id"]: [o["key"] for o in q["options"]] for q in BANK_QUESTIONS}


def iter_keys(value):
    if isinstance(value, dict):
        for key, child in value.items():
            yield key
            yield from iter_keys(child)
    elif isinstance(value, list):
        for child in value:
            yield from iter_keys(child)


def wrong_answer_for(qid):
    """Return a selection that is definitely wrong for the fixture question."""
    keys = OPTIONS_BY_QID[qid]
    answers = ANSWER_BY_QID[qid]
    if TYPE_BY_QID[qid] == "single":
        return [next(k for k in keys if k not in answers)]
    return [answers[0]]  # partial subset for multi-choice


class FakeRng:
    """Deterministic rng compatible with exams._draw/create_exam."""

    def __init__(self):
        self.choice_calls = 0
        self.shuffle_calls = 0

    def choice(self, seq):
        self.choice_calls += 1
        return seq[0]

    def shuffle(self, seq):
        self.shuffle_calls += 1
        seq.reverse()


class DirectDbCase(unittest.TestCase):
    NOW = 1_700_000_000

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="sz-exam-direct-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.fixture = self.tmp / "questions.json"
        write_fixture(
            self.fixture,
            bank_version=BANK_VERSION,
            questions=BANK_QUESTIONS,
            chapters=BANK_CHAPTERS,
        )
        self.db_path = self.tmp / "quiz.db"
        db.init_db(self.db_path, questions_path=self.fixture, now=self.NOW)
        self.conn = db.connect(self.db_path)
        self.addCleanup(self.conn.close)

    def rows(self, sql, params=()):
        return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def insert_wrong_item(self, qid, **overrides):
        now = self.NOW
        values = {
            "qid": qid,
            "practice_wrong": 1,
            "exam_wrong": 0,
            "status": "active",
            "added_at": now - 100,
            "last_wrong_at": now - 10,
            "last_wrong_selected": "B",
            "wrong_count": 1,
            "practice_wrong_count": 1,
            "exam_wrong_count": 0,
            "correct_streak": 0,
            "review_count": 0,
            "lapse_count": 0,
            "mastery_stage": 0,
            "last_review_at": None,
            "due_at": None,
            "mastered_at": None,
            "mastered_by": None,
            "updated_at": now - 10,
        }
        values.update(overrides)
        cols = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        self.conn.execute(
            "INSERT INTO wrong_items(%s) VALUES (%s)" % (cols, marks),
            tuple(values.values()),
        )
        return qid


def _exams():
    from app import exams
    return exams


def _wrongbook():
    from app import wrongbook
    return wrongbook


# ---------------------------------------------------------------------------
# Quota allocation
# ---------------------------------------------------------------------------


class QuotaTests(unittest.TestCase):
    def test_largest_remainder_examples(self):
        allocate = _exams().allocate_quota
        self.assertEqual(allocate(10, 33, 67), (3, 7))
        self.assertEqual(allocate(10, 67, 33), (7, 3))
        self.assertEqual(allocate(10, 50, 50), (5, 5))
        self.assertEqual(allocate(30, 60, 40), (18, 12))
        self.assertEqual(allocate(100, 60, 40), (60, 40))
        self.assertEqual(allocate(5, 0, 100), (0, 5))
        self.assertEqual(allocate(5, 100, 0), (5, 0))
        # Remainder tie -> single-choice wins.
        self.assertEqual(allocate(3, 50, 50), (2, 1))
        self.assertEqual(allocate(1, 50, 50), (1, 0))
        self.assertEqual(allocate(10, 45, 55), (5, 5))
        # Tiny ratio may legally allocate 0 questions.
        self.assertEqual(allocate(2, 1, 99), (0, 2))
        self.assertEqual(allocate(1, 1, 99), (0, 1))
        self.assertEqual(allocate(1, 99, 1), (1, 0))
        self.assertEqual(allocate(7, 30, 70), (2, 5))

    def test_quota_invariants(self):
        allocate = _exams().allocate_quota
        for count in range(1, 61):
            for single_ratio in range(0, 101):
                multi_ratio = 100 - single_ratio
                single, multi = allocate(count, single_ratio, multi_ratio)
                self.assertEqual(single + multi, count, (count, single_ratio))
                self.assertGreaterEqual(single, 0)
                self.assertGreaterEqual(multi, 0)
                if single_ratio == 0:
                    self.assertEqual(single, 0, (count, single_ratio))
                if multi_ratio == 0:
                    self.assertEqual(multi, 0, (count, single_ratio))
                if count >= 100 and single_ratio > 0:
                    self.assertGreaterEqual(single, 1)
                if count >= 100 and multi_ratio > 0:
                    self.assertGreaterEqual(multi, 1)


# ---------------------------------------------------------------------------
# Exam direct module tests
# ---------------------------------------------------------------------------


class ExamDirectTests(DirectDbCase):
    def create(self, chapters=("intro",), duration_minutes=30, question_count=1,
               single_ratio=100, multi_ratio=0, now=None, rng=None):
        return _exams().create_exam(
            self.conn, chapters, duration_minutes, question_count,
            single_ratio, multi_ratio, now=self.NOW if now is None else now, rng=rng,
        )

    def assert_api_error(self, status, code, fn):
        with self.assertRaises(errors.ApiError) as ctx:
            fn()
        exc = ctx.exception
        self.assertEqual(exc.status, status, exc.message)
        if code is not None:
            self.assertEqual(exc.code, code, exc.message)
        return exc

    def test_create_exam_dto_sampling_and_no_leak(self):
        rng = FakeRng()
        exam = self.create(chapters=["ch1", "intro"], duration_minutes=30,
                           question_count=10, single_ratio=60, multi_ratio=40, rng=rng)
        self.assertRegex(exam["id"], EXAM_ID_RE)
        self.assertRegex(exam["title"], IN_PROGRESS_TITLE_RE)
        self.assertEqual(exam["status"], "in_progress")
        cfg = exam["config"]
        # Chapters are de-duplicated and normalised by chapter_order.
        self.assertEqual(cfg["chapters"], ["intro", "ch1"])
        self.assertEqual(cfg["chapter_titles"], ["绪论", "第一章"])
        self.assertEqual(cfg["duration_minutes"], 30)
        self.assertEqual(cfg["question_count"], 10)
        self.assertEqual(cfg["single_ratio"], 60)
        self.assertEqual(cfg["multi_ratio"], 40)
        self.assertEqual(cfg["single_count"], 6)
        self.assertEqual(cfg["multi_count"], 4)
        self.assertEqual(exam["started_at"], self.NOW)
        self.assertEqual(exam["deadline_at"], self.NOW + 1800)
        self.assertEqual(exam["duration_sec"], 1800)
        self.assertEqual(exam["server_time"], self.NOW)
        self.assertEqual(exam["remaining_seconds"], 1800)
        self.assertEqual(exam["question_count"], 10)
        self.assertEqual(exam["answered_count"], 0)
        self.assertIsNone(exam["score"])
        self.assertEqual(exam["score_scale"], 100)
        self.assertIsNone(exam["score_display"])
        self.assertIsNone(exam["result"])

        questions = exam["questions"]
        self.assertEqual(len(questions), 10)
        self.assertEqual([q["position"] for q in questions], list(range(10)))
        qids = [q["id"] for q in questions]
        self.assertEqual(len(set(qids)), 10)
        self.assertEqual(
            sum(1 for q in questions if q["type"] == "single"), 6
        )
        self.assertEqual(sum(1 for q in questions if q["type"] == "multi"), 4)
        for q in questions:
            self.assertIn(q["id"], ANSWER_BY_QID)
            self.assertIn(CHAPTER_BY_QID[q["id"]], ("intro", "ch1"))
            self.assertEqual(q["type"], TYPE_BY_QID[q["id"]])
            self.assertIn("chapter", q)
            self.assertIn("section", q)
            self.assertEqual(q["selected"], [])
            for key in ("position", "id", "type", "chapter", "section",
                        "number", "global_order", "stem", "options", "selected"):
                self.assertIn(key, q)
            for forbidden in ("answer_keys", "is_correct", "answered", "result"):
                self.assertNotIn(forbidden, q)

        # Recursive scan: the in-progress DTO must never expose answers.
        keys = {str(k).lower() for k in iter_keys(exam)}
        self.assertFalse(keys & IN_PROGRESS_FORBIDDEN_KEYS, sorted(keys & IN_PROGRESS_FORBIDDEN_KEYS))
        raw = json.dumps(exam, ensure_ascii=False)
        for needle in ('"answer_keys"', '"is_correct"', '"last_attempt"'):
            self.assertNotIn(needle, raw)

        # No answer records / stats / wrong items were created by paper generation.
        self.assertEqual(self.rows("SELECT COUNT(*) AS n FROM answer_records")[0]["n"], 0)
        self.assertEqual(self.rows("SELECT COUNT(*) AS n FROM question_stats")[0]["n"], 0)
        self.assertEqual(self.rows("SELECT COUNT(*) AS n FROM wrong_items")[0]["n"], 0)

    def test_create_exam_random_variation(self):
        combos = set()
        orders = set()
        for _ in range(8):
            exam = self.create(chapters=["intro", "ch1"], question_count=10,
                               single_ratio=60, multi_ratio=40)
            qids = tuple(q["id"] for q in exam["questions"])
            combos.add(frozenset(qids))
            orders.add(qids)
            _exams().abandon_exam(self.conn, exam["id"], now=self.NOW)
        self.assertGreater(len(combos), 1, "random sampling produced identical papers")
        self.assertGreater(len(orders), 1, "paper order is never shuffled")

    def test_create_exam_zero_quota_and_tiny_ratio(self):
        exam = self.create(chapters=["intro", "ch1"], question_count=3,
                           single_ratio=0, multi_ratio=100)
        self.assertEqual(exam["config"]["single_count"], 0)
        self.assertEqual(exam["config"]["multi_count"], 3)
        self.assertEqual([q["type"] for q in exam["questions"]], ["multi"] * 3)
        self.assertEqual(len({q["id"] for q in exam["questions"]}), 3)
        _exams().abandon_exam(self.conn, exam["id"], now=self.NOW)

        # Ratio > 0 but too tiny for the question count -> quota 0 is allowed.
        exam = self.create(chapters=["intro"], question_count=1,
                           single_ratio=1, multi_ratio=99)
        self.assertEqual(exam["config"]["single_count"], 0)
        self.assertEqual(exam["config"]["multi_count"], 1)
        self.assertEqual(exam["questions"][0]["type"], "multi")
        _exams().abandon_exam(self.conn, exam["id"], now=self.NOW)

        # 50/50 tie on one question allocates the single slot to single-choice.
        exam = self.create(chapters=["intro"], question_count=1,
                           single_ratio=50, multi_ratio=50)
        self.assertEqual(exam["config"]["single_count"], 1)
        self.assertEqual(exam["config"]["multi_count"], 0)
        self.assertEqual(exam["questions"][0]["type"], "single")

    def test_create_exam_by_explicit_counts(self):
        """single_count/multi_count pin the exact type counts (a type may be 0)."""
        exams = _exams()

        # The regression: a small paper where one type simply gets zero
        # questions, instead of failing a minimum-quota rule.
        exam = exams.create_exam(
            self.conn, ["intro"], 30, None, None, None,
            now=self.NOW, single_count=1, multi_count=0,
        )
        cfg = exam["config"]
        self.assertEqual(cfg["question_count"], 1)
        self.assertEqual(cfg["single_count"], 1)
        self.assertEqual(cfg["multi_count"], 0)
        self.assertEqual(cfg["single_ratio"], 100)
        self.assertEqual(cfg["multi_ratio"], 0)
        self.assertEqual([q["type"] for q in exam["questions"]], ["single"])
        exams.abandon_exam(self.conn, exam["id"], now=self.NOW)

        exam = exams.create_exam(
            self.conn, ["intro"], 30, None, None, None,
            now=self.NOW, single_count=0, multi_count=2,
        )
        self.assertEqual(exam["config"]["single_count"], 0)
        self.assertEqual(exam["config"]["multi_count"], 2)
        self.assertEqual([q["type"] for q in exam["questions"]], ["multi"] * 2)
        exams.abandon_exam(self.conn, exam["id"], now=self.NOW)

        # Explicit counts win over whatever question_count/ratios say.
        exam = exams.create_exam(
            self.conn, ["intro", "ch1"], 30, 40, 50, 50,
            now=self.NOW, single_count=2, multi_count=1,
        )
        cfg = exam["config"]
        self.assertEqual(cfg["question_count"], 3)
        self.assertEqual(cfg["single_count"], 2)
        self.assertEqual(cfg["multi_count"], 1)
        self.assertEqual(cfg["single_ratio"] + cfg["multi_ratio"], 100)
        self.assertEqual(len(exam["questions"]), 3)
        self.assertEqual(sum(1 for q in exam["questions"] if q["type"] == "single"), 2)
        self.assertEqual(sum(1 for q in exam["questions"] if q["type"] == "multi"), 1)

        # Not enough questions of the requested type -> explicit error.
        exc = self.assert_api_error(
            400, "insufficient_questions",
            lambda: exams.create_exam(
                self.conn, ["intro"], 30, None, None, None,
                now=self.NOW, single_count=9, multi_count=0,
            ),
        )
        self.assertIn("单选题", exc.message)

        # Validation: both counts required, integers, 0-500, total 1-500.
        for kwargs in (
            {"single_count": 3},
            {"multi_count": 3},
            {"single_count": 3, "multi_count": None},
            {"single_count": "3", "multi_count": 1},
            {"single_count": 1, "multi_count": 1.5},
            {"single_count": -1, "multi_count": 2},
            {"single_count": 501, "multi_count": 0},
            {"single_count": 0, "multi_count": 0},
            {"single_count": 300, "multi_count": 300},
        ):
            with self.subTest(kwargs=kwargs):
                self.assert_api_error(
                    400, "invalid_question_count",
                    lambda kw=kwargs: exams.create_exam(
                        self.conn, ["intro"], 30, None, None, None, now=self.NOW, **kw
                    ),
                )

    def test_create_exam_insufficient_questions_message(self):
        exc = self.assert_api_error(
            400, "insufficient_questions",
            lambda: self.create(chapters=["intro"], question_count=10,
                                single_ratio=60, multi_ratio=40),
        )
        self.assertIn("单选题", exc.message)
        self.assertIn("5", exc.message)
        self.assertIn("6", exc.message)

        exc = self.assert_api_error(
            400, "insufficient_questions",
            lambda: self.create(chapters=["intro"], question_count=10,
                                single_ratio=0, multi_ratio=100),
        )
        self.assertIn("多选题", exc.message)
        self.assertIn("2", exc.message)
        self.assertIn("10", exc.message)

        exc = self.assert_api_error(
            400, "insufficient_questions",
            lambda: self.create(chapters=["ch3"], question_count=3,
                                single_ratio=100, multi_ratio=0),
        )
        self.assertIn("单选题", exc.message)
        self.assertIn("1", exc.message)
        self.assertIn("3", exc.message)

        self.assertEqual(self.rows("SELECT COUNT(*) AS n FROM exams")[0]["n"], 0)

    def test_create_exam_validation_errors(self):
        valid = dict(chapters=["ch2"], duration_minutes=30, question_count=10,
                     single_ratio=60, multi_ratio=40)
        cases = [
            dict(valid, chapters=[]),
            dict(valid, chapters=["nope"]),
            dict(valid, chapters="intro"),
            dict(valid, chapters=None),
            dict(valid, duration_minutes=0),
            dict(valid, duration_minutes=301),
            dict(valid, duration_minutes=-1),
            dict(valid, duration_minutes="30"),
            dict(valid, duration_minutes=1.5),
            dict(valid, duration_minutes=None),
            dict(valid, question_count=0),
            dict(valid, question_count=501),
            dict(valid, question_count=-2),
            dict(valid, question_count="10"),
            dict(valid, question_count=2.5),
            dict(valid, question_count=None),
            dict(valid, single_ratio=50, multi_ratio=40),
            dict(valid, single_ratio=60, multi_ratio=50),
            dict(valid, single_ratio=-10, multi_ratio=110),
            dict(valid, single_ratio=110, multi_ratio=-10),
            dict(valid, single_ratio=101, multi_ratio=-1),
            dict(valid, single_ratio=33.3, multi_ratio=66.7),
            dict(valid, single_ratio="60", multi_ratio=40),
            dict(valid, single_ratio=None, multi_ratio=100),
            dict(valid, single_ratio=60, multi_ratio=None),
        ]
        for kwargs in cases:
            with self.subTest(kwargs=kwargs):
                exc = self.assert_api_error(400, None, lambda kw=kwargs: self.create(**kw))
                self.assertTrue(exc.message)
                self.assertTrue(exc.code.startswith("invalid_"), exc.code)
        self.assertEqual(self.rows("SELECT COUNT(*) AS n FROM exams")[0]["n"], 0)

    def test_active_conflict_and_abandon_no_side_effects(self):
        exams = _exams()
        exam = self.create(chapters=["intro"], question_count=3, single_ratio=100, multi_ratio=0)
        qid = exam["questions"][0]["id"]
        exams.save_exam_answer(self.conn, exam["id"], qid, ["A"], now=self.NOW + 5)

        exc = self.assert_api_error(
            409, "exam_in_progress",
            lambda: self.create(chapters=["intro"], question_count=1),
        )
        self.assertEqual(exc.message, "已有进行中的模考，请先继续作答或放弃")

        active = exams.get_active_exam(self.conn, now=self.NOW + 10)
        self.assertEqual(active["exam"]["id"], exam["id"])
        self.assertEqual(active["exam"]["answered_count"], 1)
        self.assertEqual(active["exam"]["questions"][0]["selected"], ["A"])

        result = exams.abandon_exam(self.conn, exam["id"], now=self.NOW + 20)
        self.assertEqual(result, {"ok": True, "abandoned_id": exam["id"]})
        for table in ("exams", "exam_questions", "exam_answers",
                      "answer_records", "question_stats", "wrong_items"):
            self.assertEqual(
                self.rows("SELECT COUNT(*) AS n FROM %s" % table)[0]["n"], 0, table
            )
        self.assert_api_error(404, "not_found",
                              lambda: exams.get_exam(self.conn, exam["id"], now=self.NOW + 30))
        self.assert_api_error(404, "not_found",
                              lambda: exams.abandon_exam(self.conn, exam["id"], now=self.NOW + 30))
        self.assertIsNone(exams.get_active_exam(self.conn, now=self.NOW + 30)["exam"])

    def test_expired_exam_auto_finalized_before_new_create(self):
        exams = _exams()
        first = self.create(chapters=["ch3"], question_count=1, single_ratio=100, multi_ratio=0)
        qid = first["questions"][0]["id"]
        exams.save_exam_answer(self.conn, first["id"], qid, ["A"], now=self.NOW + 5)
        self.conn.execute(
            "UPDATE exams SET deadline_at = ? WHERE id = ?", (self.NOW + 60, first["id"])
        )
        second = self.create(chapters=["ch3"], question_count=1,
                             single_ratio=0, multi_ratio=100, now=self.NOW + 120)
        self.assertEqual(second["status"], "in_progress")
        self.assertNotEqual(second["id"], first["id"])
        old = exams.get_exam(self.conn, first["id"], now=self.NOW + 120)
        self.assertEqual(old["status"], "submitted")
        self.assertEqual(old["submit_reason"], "timeout")
        self.assertEqual(old["score"], 0.0)
        self.assertEqual(old["wrong_count"], 1)
        self.assertEqual(old["unanswered_count"], 0)
        self.assertEqual(old["submitted_at"], self.NOW + 120)
        rows = self.rows("SELECT * FROM wrong_items WHERE qid = ?", (qid,))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["exam_wrong"], 1)
        self.assertEqual(rows[0]["last_wrong_selected"], "A")

    def test_save_and_clear_answer_validation(self):
        exams = _exams()
        single = self.create(chapters=["intro"], question_count=1,
                             single_ratio=100, multi_ratio=0)
        sq = single["questions"][0]["id"]
        out = exams.save_exam_answer(self.conn, single["id"], sq, ["a"], now=self.NOW + 1)
        self.assertEqual(out["selected"], ["A"])
        self.assertEqual(out["answered_count"], 1)
        self.assertEqual(out["question_count"], 1)
        self.assertEqual(out["server_time"], self.NOW + 1)
        self.assertEqual(out["saved_at"], self.NOW + 1)
        self.assertEqual(out["remaining_seconds"], 1800 - 1)
        self.assertEqual(out["exam_id"], single["id"])
        self.assertEqual(out["qid"], sq)
        for key in ("is_correct", "answer_keys", "result"):
            self.assertNotIn(key, out)

        # Single-choice question rejects two options.
        self.assert_api_error(
            400, "invalid_selected",
            lambda: exams.save_exam_answer(self.conn, single["id"], sq, ["A", "B"], now=self.NOW + 2),
        )
        # Invalid selections.
        for bad in (["Z"], ["E"], "A", [1], ["AB"], None, 5):
            with self.subTest(bad=bad):
                self.assert_api_error(
                    400, "invalid_selected",
                    lambda b=bad: exams.save_exam_answer(
                        self.conn, single["id"], sq, b, now=self.NOW + 3),
                )
        # qid not in this paper -> 400 invalid_question (even though it exists).
        other = BANK_IDS["intro_single"][1]
        self.assert_api_error(
            400, "invalid_question",
            lambda: exams.save_exam_answer(self.conn, single["id"], other, ["A"], now=self.NOW + 4),
        )
        self.assert_api_error(
            400, "invalid_question",
            lambda: exams.save_exam_answer(self.conn, single["id"], None, ["A"], now=self.NOW + 4),
        )
        # Unknown exam -> 404.
        self.assert_api_error(
            404, "not_found",
            lambda: exams.save_exam_answer(self.conn, "e_000000000000", sq, ["A"], now=self.NOW + 4),
        )
        # Clearing removes the saved row and decrements answered_count.
        cleared = exams.save_exam_answer(self.conn, single["id"], sq, [], now=self.NOW + 5)
        self.assertEqual(cleared["selected"], [])
        self.assertEqual(cleared["answered_count"], 0)
        self.assertEqual(self.rows("SELECT COUNT(*) AS n FROM exam_answers")[0]["n"], 0)
        exams.abandon_exam(self.conn, single["id"], now=self.NOW + 6)

        # Multi-choice normalises (dedupe, uppercase, sort).
        multi = self.create(chapters=["intro"], question_count=1,
                            single_ratio=0, multi_ratio=100)
        mq = multi["questions"][0]["id"]
        out = exams.save_exam_answer(self.conn, multi["id"], mq, ["c", "A", "C"], now=self.NOW + 7)
        self.assertEqual(out["selected"], ["A", "C"])
        self.assertEqual(self.rows("SELECT selected FROM exam_answers")[0]["selected"], "AC")
        # Saving answers never writes graded records or stats.
        self.assertEqual(self.rows("SELECT COUNT(*) AS n FROM answer_records")[0]["n"], 0)
        self.assertEqual(self.rows("SELECT COUNT(*) AS n FROM question_stats")[0]["n"], 0)
        self.assertEqual(self.rows("SELECT COUNT(*) AS n FROM wrong_items")[0]["n"], 0)

    def test_submit_after_submit_and_expired_errors(self):
        exams = _exams()
        exam = self.create(chapters=["ch3"], question_count=1,
                           single_ratio=100, multi_ratio=0)
        qid = exam["questions"][0]["id"]
        exams.save_exam_answer(self.conn, exam["id"], qid, ["A"], now=self.NOW + 5)
        submitted = exams.submit_exam(self.conn, exam["id"], now=self.NOW + 10)
        self.assertEqual(submitted["status"], "submitted")

        self.assert_api_error(
            409, "exam_submitted",
            lambda: exams.save_exam_answer(self.conn, exam["id"], qid, ["D"], now=self.NOW + 11),
        )
        self.assert_api_error(
            409, "exam_submitted",
            lambda: exams.abandon_exam(self.conn, exam["id"], now=self.NOW + 11),
        )
        # Idempotent submit.
        again = exams.submit_exam(self.conn, exam["id"], now=self.NOW + 12)
        self.assertEqual(again["submitted_at"], submitted["submitted_at"])
        self.assertEqual(again["score"], submitted["score"])
        self.assertEqual(again["status"], "submitted")

        # Expired exam: save/abandon auto-submit and raise exam_expired.
        exp = self.create(chapters=["ch3"], question_count=1,
                          single_ratio=0, multi_ratio=100, now=self.NOW + 20)
        eqid = exp["questions"][0]["id"]
        self.conn.execute(
            "UPDATE exams SET deadline_at = ? WHERE id = ?", (self.NOW + 30, exp["id"])
        )
        exc = self.assert_api_error(
            409, "exam_expired",
            lambda: exams.save_exam_answer(self.conn, exp["id"], eqid, ["A"], now=self.NOW + 40),
        )
        self.assertEqual(exc.message, "考试时间已到，已自动交卷")
        expired_dto = exams.get_exam(self.conn, exp["id"], now=self.NOW + 41)
        self.assertEqual(expired_dto["status"], "submitted")
        self.assertEqual(expired_dto["submit_reason"], "timeout")
        self.assertEqual(expired_dto["unanswered_count"], 1)
        self.assertEqual(expired_dto["wrong_count"], 1)
        self.assertEqual(expired_dto["score"], 0.0)
        # Already auto-submitted -> abandon now reports exam_submitted.
        self.assert_api_error(
            409, "exam_submitted",
            lambda: exams.abandon_exam(self.conn, exp["id"], now=self.NOW + 42),
        )
        # The exam was finalized, not abandoned.
        self.assertEqual(exams.get_exam(self.conn, exp["id"], now=self.NOW + 43)["status"],
                         "submitted")

        # Abandoning a still-in_progress but expired exam finalizes it and
        # answers 409 exam_expired.
        exp2 = self.create(chapters=["ch3"], question_count=1,
                           single_ratio=100, multi_ratio=0, now=self.NOW + 50)
        self.conn.execute(
            "UPDATE exams SET deadline_at = ? WHERE id = ?", (self.NOW + 55, exp2["id"])
        )
        exc = self.assert_api_error(
            409, "exam_expired",
            lambda: exams.abandon_exam(self.conn, exp2["id"], now=self.NOW + 60),
        )
        self.assertEqual(exc.message, "考试时间已到，已自动交卷")
        dto2 = exams.get_exam(self.conn, exp2["id"], now=self.NOW + 61)
        self.assertEqual(dto2["status"], "submitted")
        self.assertEqual(dto2["submit_reason"], "timeout")

    def test_submit_grading_scoring_and_wrong_items(self):
        exams = _exams()
        exam = self.create(chapters=["intro"], question_count=3,
                           single_ratio=100, multi_ratio=0, rng=FakeRng())
        qs = exam["questions"]
        q0, q1, q2 = qs[0]["id"], qs[1]["id"], qs[2]["id"]
        for qid in (q0, q1):
            exams.save_exam_answer(self.conn, exam["id"], qid, ["A"], now=self.NOW + 10)

        # In-progress DTO after saving answers still leaks nothing.
        in_progress = exams.get_exam(self.conn, exam["id"], now=self.NOW + 20)
        keys = {str(k).lower() for k in iter_keys(in_progress)}
        self.assertFalse(keys & IN_PROGRESS_FORBIDDEN_KEYS)
        self.assertNotIn('"answer_keys"', json.dumps(in_progress, ensure_ascii=False))

        submitted = exams.submit_exam(self.conn, exam["id"], now=self.NOW + 50)
        self.assertEqual(submitted["status"], "submitted")
        self.assertEqual(submitted["submitted_at"], self.NOW + 50)
        self.assertEqual(submitted["submit_reason"], "manual")
        self.assertEqual(submitted["remaining_seconds"], 0)
        self.assertEqual(submitted["elapsed_seconds"], 50)
        self.assertEqual(submitted["answered_count"], 2)
        self.assertEqual(submitted["unanswered_count"], 1)
        self.assertEqual(submitted["correct_count"], 2)
        self.assertEqual(submitted["wrong_count"], 1)
        self.assertEqual(submitted["score"], 66.67)
        self.assertEqual(submitted["score_display"], "66.67")
        self.assertEqual(submitted["score_scale"], 100)
        self.assertEqual(submitted["result"], {
            "score": 66.67, "score_scale": 100, "score_display": "66.67",
            "correct_count": 2, "wrong_count": 1, "unanswered_count": 1,
            "answered_count": 2, "question_count": 3, "submit_reason": "manual",
        })
        by_id = {q["id"]: q for q in submitted["questions"]}
        for qid in (q0, q1):
            q = by_id[qid]
            self.assertEqual(q["selected"], ["A"])
            self.assertEqual(q["answer_keys"], ["A"])
            self.assertIs(q["answered"], True)
            self.assertIs(q["is_correct"], True)
            self.assertEqual(q["result"], "correct")
        q = by_id[q2]
        self.assertEqual(q["selected"], [])
        self.assertEqual(q["answer_keys"], ["A"])
        self.assertIs(q["answered"], False)
        self.assertIs(q["is_correct"], False)
        self.assertEqual(q["result"], "unanswered")

        # answer_records: one exam-mode row per question (incl. unanswered).
        records = self.rows(
            "SELECT qid, mode, selected, is_correct, answered_at, attempt_id "
            "FROM answer_records ORDER BY qid"
        )
        self.assertEqual(len(records), 3)
        rec_by_qid = {r["qid"]: r for r in records}
        for qid, expected_ok, selected in ((q0, 1, "A"), (q1, 1, "A"), (q2, 0, "")):
            rec = rec_by_qid[qid]
            self.assertEqual(rec["mode"], "exam")
            self.assertEqual(rec["selected"], selected)
            self.assertEqual(rec["is_correct"], expected_ok)
            self.assertEqual(rec["answered_at"], self.NOW + 50)
            self.assertEqual(rec["attempt_id"], "exam:%s:%s" % (exam["id"], qid))
        # question_stats matches the records.
        stats = {r["qid"]: r for r in self.rows("SELECT * FROM question_stats")}
        for qid in (q0, q1):
            self.assertEqual(stats[qid]["attempts"], 1)
            self.assertEqual(stats[qid]["correct_count"], 1)
            self.assertEqual(stats[qid]["wrong_count"], 0)
            self.assertEqual(stats[qid]["last_correct"], 1)
            self.assertEqual(stats[qid]["last_selected"], "A")
            self.assertEqual(stats[qid]["last_answered_at"], self.NOW + 50)
        self.assertEqual(stats[q2]["attempts"], 1)
        self.assertEqual(stats[q2]["correct_count"], 0)
        self.assertEqual(stats[q2]["wrong_count"], 1)
        self.assertEqual(stats[q2]["last_correct"], 0)
        self.assertEqual(stats[q2]["last_selected"], "")
        # Only the unanswered question enters wrong_items (as exam wrong).
        wrong = self.rows("SELECT * FROM wrong_items")
        self.assertEqual([w["qid"] for w in wrong], [q2])
        w = wrong[0]
        self.assertEqual(w["exam_wrong"], 1)
        self.assertEqual(w["practice_wrong"], 0)
        self.assertEqual(w["status"], "active")
        self.assertEqual(w["exam_wrong_count"], 1)
        self.assertEqual(w["wrong_count"], 1)
        self.assertEqual(w["last_wrong_selected"], "")
        self.assertEqual(w["last_wrong_at"], self.NOW + 50)
        self.assertEqual(w["added_at"], self.NOW + 50)
        self.assertIsNone(w["due_at"])
        self.assertIsNone(w["mastered_at"])
        self.assertIsNone(w["mastered_by"])

        # 1/3 -> 33.33 (half-up), selected kept for wrong answer.
        exam2 = self.create(chapters=["intro"], question_count=3,
                            single_ratio=100, multi_ratio=0)
        qs2 = [q["id"] for q in exam2["questions"]]
        exams.save_exam_answer(self.conn, exam2["id"], qs2[0], ["A"], now=self.NOW + 60)
        exams.save_exam_answer(self.conn, exam2["id"], qs2[1],
                               wrong_answer_for(qs2[1]), now=self.NOW + 60)
        sub2 = exams.submit_exam(self.conn, exam2["id"], now=self.NOW + 70)
        self.assertEqual(sub2["correct_count"], 1)
        self.assertEqual(sub2["wrong_count"], 2)
        self.assertEqual(sub2["unanswered_count"], 1)
        self.assertEqual(sub2["answered_count"], 2)
        self.assertEqual(sub2["score"], 33.33)
        self.assertEqual(sub2["score_display"], "33.33")
        wrong_map = {r["qid"]: r for r in self.rows("SELECT * FROM wrong_items")}
        self.assertEqual(wrong_map[qs2[1]]["last_wrong_selected"], "B")
        self.assertEqual(wrong_map[qs2[1]]["exam_wrong"], 1)
        self.assertEqual(wrong_map[qs2[2]]["last_wrong_selected"], "")

    def test_submit_half_up_rounding(self):
        exams = _exams()
        # 32 single questions, 1 correct: 100/32 = 3.125 -> half-up 3.13
        # (banker's rounding would give 3.12).
        exam = self.create(chapters=["ch2"], question_count=32,
                           single_ratio=100, multi_ratio=0)
        self.assertEqual(len(exam["questions"]), 32)
        self.assertEqual(exam["questions"][0]["type"], "single")
        q0 = exam["questions"][0]["id"]
        exams.save_exam_answer(self.conn, exam["id"], q0, ["C"], now=self.NOW + 5)
        submitted = exams.submit_exam(self.conn, exam["id"], now=self.NOW + 10)
        self.assertEqual(submitted["correct_count"], 1)
        self.assertEqual(submitted["wrong_count"], 31)
        self.assertEqual(submitted["unanswered_count"], 31)
        self.assertEqual(submitted["score"], 3.13)
        self.assertEqual(submitted["score_display"], "3.13")
        self.assertEqual(len(self.rows("SELECT 1 FROM answer_records")), 32)
        self.assertEqual(len(self.rows("SELECT 1 FROM wrong_items")), 31)

    def test_submit_multi_grading(self):
        exams = _exams()
        # Multi-choice: all four options correct on ch3.
        full = self.create(chapters=["ch3"], question_count=1,
                           single_ratio=0, multi_ratio=100)
        fq = full["questions"][0]["id"]
        self.assertEqual(ANSWER_BY_QID[fq], ["A", "B", "C", "D"])
        exams.save_exam_answer(self.conn, full["id"], fq, ["d", "B", "a", "C"], now=self.NOW + 1)
        sub = exams.submit_exam(self.conn, full["id"], now=self.NOW + 2)
        self.assertEqual(sub["correct_count"], 1)
        self.assertEqual(sub["score"], 100.0)
        self.assertEqual(sub["score_display"], "100.00")
        self.assertIs(sub["questions"][0]["is_correct"], True)
        self.assertEqual(self.rows("SELECT COUNT(*) AS n FROM wrong_items")[0]["n"], 0)

        # Exact match correct; subset wrong; superset wrong.
        exam = self.create(chapters=["intro", "ch1"], question_count=3,
                           single_ratio=0, multi_ratio=100, rng=FakeRng())
        qs = [q["id"] for q in exam["questions"]]
        exams.save_exam_answer(self.conn, exam["id"], qs[0], ["C", "A"], now=self.NOW + 5)
        exams.save_exam_answer(self.conn, exam["id"], qs[1], ["A"], now=self.NOW + 5)
        exams.save_exam_answer(self.conn, exam["id"], qs[2], ["A", "C", "D"], now=self.NOW + 5)
        sub = exams.submit_exam(self.conn, exam["id"], now=self.NOW + 10)
        self.assertEqual(sub["correct_count"], 1)
        self.assertEqual(sub["wrong_count"], 2)
        self.assertEqual(sub["unanswered_count"], 0)
        self.assertEqual(sub["answered_count"], 3)
        self.assertEqual(sub["score"], 33.33)
        by_id = {q["id"]: q for q in sub["questions"]}
        self.assertEqual(by_id[qs[0]]["result"], "correct")
        self.assertEqual(by_id[qs[0]]["selected"], ["A", "C"])
        self.assertEqual(by_id[qs[1]]["result"], "wrong")
        self.assertIs(by_id[qs[1]]["is_correct"], False)
        self.assertEqual(by_id[qs[2]]["result"], "wrong")
        wrong = {r["qid"]: r for r in self.rows("SELECT * FROM wrong_items")}
        self.assertEqual(set(wrong), {qs[1], qs[2]})
        self.assertEqual(wrong[qs[1]]["last_wrong_selected"], "A")
        self.assertEqual(wrong[qs[2]]["last_wrong_selected"], "ACD")

    def test_submit_idempotent_records_and_timeout(self):
        exams = _exams()
        exam = self.create(chapters=["intro"], question_count=2,
                           single_ratio=100, multi_ratio=0)
        q0 = exam["questions"][0]["id"]
        exams.save_exam_answer(self.conn, exam["id"], q0, ["A"], now=self.NOW + 5)
        first = exams.submit_exam(self.conn, exam["id"], now=self.NOW + 10)
        second = exams.submit_exam(self.conn, exam["id"], now=self.NOW + 999)
        self.assertEqual(second["id"], first["id"])
        self.assertEqual(second["submitted_at"], first["submitted_at"])
        self.assertEqual(second["score"], first["score"])
        self.assertEqual(second["correct_count"], first["correct_count"])
        self.assertEqual(second["wrong_count"], first["wrong_count"])
        self.assertEqual(self.rows("SELECT COUNT(*) AS n FROM answer_records")[0]["n"], 2)
        item = self.rows("SELECT * FROM wrong_items")
        self.assertEqual(len(item), 1)
        self.assertEqual(item[0]["wrong_count"], 1)

        # Automatic timeout via now >= deadline_at (no DB edits needed).
        exp = self.create(chapters=["ch3"], question_count=1,
                          single_ratio=100, multi_ratio=0, now=self.NOW + 1000,
                          duration_minutes=1)
        deadline = self.NOW + 1060
        dto = exams.get_exam(self.conn, exp["id"], now=deadline)
        self.assertEqual(dto["status"], "submitted")
        self.assertEqual(dto["submit_reason"], "timeout")
        self.assertGreaterEqual(dto["submitted_at"], dto["deadline_at"])
        self.assertEqual(dto["unanswered_count"], 1)
        self.assertEqual(dto["score"], 0.0)
        self.assertEqual(dto["remaining_seconds"], 0)
        # get_active_exam finalizes expired and reports finalized_exam_id once.
        exp2 = self.create(chapters=["ch3"], question_count=1,
                           single_ratio=0, multi_ratio=100, now=self.NOW + 2000)
        self.conn.execute(
            "UPDATE exams SET deadline_at = ? WHERE id = ?", (self.NOW + 2010, exp2["id"])
        )
        active = exams.get_active_exam(self.conn, now=self.NOW + 2020)
        self.assertIsNone(active["exam"])
        self.assertEqual(active.get("finalized_exam_id"), exp2["id"])
        finalized = exams.get_exam(self.conn, exp2["id"], now=self.NOW + 2021)
        self.assertEqual(finalized["status"], "submitted")
        self.assertEqual(finalized["submit_reason"], "timeout")
        self.assertEqual(finalized["unanswered_count"], 1)
        row = self.rows("SELECT * FROM wrong_items WHERE qid = ?",
                        (exp2["questions"][0]["id"],))
        self.assertEqual(len(row), 1)
        self.assertEqual(row[0]["last_wrong_selected"], "")
        self.assertEqual(row[0]["exam_wrong"], 1)

    def test_list_exams_history(self):
        exams = _exams()
        e1 = self.create(chapters=["ch3"], question_count=1,
                         single_ratio=100, multi_ratio=0, now=self.NOW)
        s1 = exams.submit_exam(self.conn, e1["id"], now=self.NOW + 10)
        e2 = self.create(chapters=["ch3"], question_count=1,
                         single_ratio=0, multi_ratio=100, now=self.NOW + 20)
        s2 = exams.submit_exam(self.conn, e2["id"], now=self.NOW + 25)
        e3 = self.create(chapters=["intro"], question_count=1, now=self.NOW + 30)
        exams.abandon_exam(self.conn, e3["id"], now=self.NOW + 35)

        listing = exams.list_exams(self.conn, limit=20, now=self.NOW + 40)
        items = listing["items"]
        self.assertEqual([it["id"] for it in items], [e2["id"], e1["id"]])
        required = {
            "id", "title", "status", "started_at", "submitted_at", "duration_sec",
            "elapsed_seconds", "question_count", "score", "score_scale",
            "score_display", "correct_count", "wrong_count", "unanswered_count",
            "submit_reason", "chapter_codes",
        }
        for it in items:
            self.assertFalse(required - set(it), sorted(required - set(it)))
            self.assertEqual(it["status"], "submitted")
        self.assertEqual(items[1]["id"], s1["id"])
        self.assertEqual(items[1]["elapsed_seconds"], 10)
        self.assertEqual(items[1]["score"], 0.0)
        self.assertEqual(items[1]["score_display"], "0.00")
        self.assertEqual(items[1]["chapter_codes"], ["ch3"])
        self.assertEqual(items[1]["submit_reason"], "manual")
        self.assertEqual(items[0]["id"], s2["id"])
        self.assertEqual(items[0]["elapsed_seconds"], 5)
        limited = exams.list_exams(self.conn, limit=1, now=self.NOW + 40)
        self.assertEqual([it["id"] for it in limited["items"]], [e2["id"]])
        self.assert_api_error(
            400, "invalid_limit",
            lambda: exams.list_exams(self.conn, limit=0, now=self.NOW + 40),
        )
        self.assert_api_error(
            400, "invalid_limit",
            lambda: exams.list_exams(self.conn, limit=101, now=self.NOW + 40),
        )


# ---------------------------------------------------------------------------
# Wrong-book 2.0 direct module tests
# ---------------------------------------------------------------------------


class WrongBookDirectTests(DirectDbCase):
    def test_constants(self):
        wb = _wrongbook()
        self.assertEqual(wb.AUTO_MASTER_STREAK, 3)
        self.assertEqual(
            wb.REVIEW_INTERVALS,
            [0, 20 * 60, 12 * 3600, 24 * 3600, 2 * 86400, 4 * 86400, 7 * 86400, 15 * 86400],
        )

    def test_compute_risk_formula(self):
        wb = _wrongbook()
        active0 = {"status": "active", "mastery_stage": 0, "last_review_at": None,
                   "last_wrong_at": 1000, "due_at": None}
        self.assertEqual(wb.compute_risk(active0, 5000), 1.0)
        mastered = {"status": "mastered", "mastery_stage": 3, "last_review_at": 1000,
                    "last_wrong_at": 1000, "due_at": None}
        self.assertEqual(wb.compute_risk(mastered, 5000), 0.0)

        stage2 = {"status": "active", "mastery_stage": 2, "last_review_at": 1000,
                  "last_wrong_at": 500, "due_at": None}
        expected = 1 - math.exp(-86400 / 43200.0)
        self.assertAlmostEqual(wb.compute_risk(stage2, 1000 + 86400), expected, places=9)
        # elapsed uses last_review_at, falling back to last_wrong_at.
        stage1_last_review = {"status": "active", "mastery_stage": 1,
                              "last_review_at": 1000, "last_wrong_at": 0, "due_at": None}
        self.assertAlmostEqual(
            wb.compute_risk(stage1_last_review, 1600),
            1 - math.exp(-600 / 1200.0), places=9,
        )
        stage1_no_review = {"status": "active", "mastery_stage": 1,
                            "last_review_at": None, "last_wrong_at": 1000, "due_at": None}
        self.assertAlmostEqual(
            wb.compute_risk(stage1_no_review, 1600),
            1 - math.exp(-600 / 1200.0), places=9,
        )
        # Negative elapsed is clamped to 0 -> risk 0.
        self.assertAlmostEqual(wb.compute_risk(stage1_no_review, 500), 0.0, places=12)
        # Stage is capped at interval index 7 (15 days).
        s7 = {"status": "active", "mastery_stage": 7, "last_review_at": 0,
              "last_wrong_at": 0, "due_at": None}
        s9 = dict(s7, mastery_stage=9)
        expected7 = 1 - math.exp(-86400 / float(15 * 86400))
        self.assertAlmostEqual(wb.compute_risk(s7, 86400), expected7, places=9)
        self.assertAlmostEqual(wb.compute_risk(s9, 86400), expected7, places=9)
        # Accepts sqlite3.Row too.
        row = self.conn.execute(
            "SELECT * FROM wrong_items WHERE qid = ?", ("none",)
        ).fetchone()
        self.assertIsNone(row)
        qid = self.insert_wrong_item(BANK_IDS["intro_single"][0], mastery_stage=2,
                                     last_review_at=1000, last_wrong_at=500)
        row = self.conn.execute("SELECT * FROM wrong_items WHERE qid = ?", (qid,)).fetchone()
        self.assertAlmostEqual(wb.compute_risk(row, 1000 + 86400), expected, places=9)

    def test_is_forgetting_rules(self):
        wb = _wrongbook()
        now = 10000
        stage0 = {"status": "active", "mastery_stage": 0, "due_at": None}
        self.assertIs(wb.is_forgetting(stage0, 1.0, now), True)
        stage2 = {"status": "active", "mastery_stage": 2}
        self.assertIs(wb.is_forgetting(dict(stage2, due_at=now + 1000), 0.6, now), True)
        self.assertIs(wb.is_forgetting(dict(stage2, due_at=now + 1000), 0.5, now), True)
        self.assertIs(wb.is_forgetting(dict(stage2, due_at=now), 0.1, now), True)
        self.assertIs(wb.is_forgetting(dict(stage2, due_at=now - 1), 0.1, now), True)
        self.assertIs(wb.is_forgetting(dict(stage2, due_at=now + 1000), 0.1, now), False)
        self.assertIs(wb.is_forgetting(dict(stage2, due_at=None), 0.1, now), False)
        self.assertIs(wb.is_forgetting(dict(stage2, due_at=None), 0.49, now), False)
        mastered = {"status": "mastered", "mastery_stage": 0, "due_at": now}
        self.assertIs(wb.is_forgetting(mastered, 1.0, now), False)

    def test_is_error_prone_rules(self):
        wb = _wrongbook()
        self.assertIs(wb.is_error_prone({"wrong_count": 1, "lapse_count": 0}, None), False)
        self.assertIs(wb.is_error_prone({"wrong_count": 2, "lapse_count": 0}, None), True)
        self.assertIs(wb.is_error_prone({"wrong_count": 1, "lapse_count": 1}, None), True)
        self.assertIs(
            wb.is_error_prone({"wrong_count": 1, "lapse_count": 0},
                              {"attempts": 2, "wrong_count": 1}), True)
        self.assertIs(
            wb.is_error_prone({"wrong_count": 0, "lapse_count": 0},
                              {"attempts": 4, "wrong_count": 2}), True)
        self.assertIs(
            wb.is_error_prone({"wrong_count": 0, "lapse_count": 0},
                              {"attempts": 3, "wrong_count": 1}), False)
        self.assertIs(
            wb.is_error_prone({"wrong_count": 1, "lapse_count": 0},
                              {"attempts": 1, "wrong_count": 1}), False)
        self.assertIs(
            wb.is_error_prone({"wrong_count": 1, "lapse_count": 0},
                              {"attempts": 10, "wrong_count": 1}), False)
        self.assertIs(
            wb.is_error_prone({"wrong_count": 1, "lapse_count": 0},
                              {"attempts": 4, "wrong_count": 3}), True)
        self.assertIs(
            wb.is_error_prone({"wrong_count": 0, "lapse_count": 0},
                              {"attempts": 2, "wrong_count": 0}), False)

    def test_compute_weight_formula(self):
        wb = _wrongbook()
        now = 100000
        item0 = {"status": "active", "mastery_stage": 0, "wrong_count": 1,
                 "lapse_count": 0, "last_wrong_at": now, "due_at": now}
        self.assertAlmostEqual(wb.compute_weight(item0, None, now), 4.375, places=9)

        item1 = {
            "status": "active", "mastery_stage": 1, "last_review_at": now - 1200,
            "last_wrong_at": now - 5000, "due_at": now + 100,
            "wrong_count": 3, "lapse_count": 2,
        }
        risk = wb.compute_risk(item1, now)
        expected1 = (1 + 2.5 * risk) * (1 + 0.45 * 2) * (1 + 0.35 * 2) * 1.05
        self.assertAlmostEqual(wb.compute_weight(item1, None, now), expected1, places=9)

        def weight_for(stage, wrong_count=1, lapse=0):
            item = {"status": "active", "mastery_stage": stage,
                    "last_review_at": 0, "last_wrong_at": 0, "due_at": None,
                    "wrong_count": wrong_count, "lapse_count": lapse}
            return wb.compute_weight(item, None, now)

        # Stage factors: 0 -> 1.25, 1 -> 1.05, 2 -> 0.85, >=3 -> 0.8.
        base_stage_risk = 1 - math.exp(-now / 43200.0)
        self.assertAlmostEqual(weight_for(2), (1 + 2.5 * base_stage_risk) * 0.85, places=9)
        base3 = 1 - math.exp(-now / 86400.0)
        self.assertAlmostEqual(weight_for(3), (1 + 2.5 * base3) * 0.8, places=9)
        base7 = 1 - math.exp(-now / 1296000.0)
        self.assertAlmostEqual(weight_for(7), (1 + 2.5 * base7) * 0.8, places=9)
        # Caps: wrong_count contributes up to 5, lapse_count up to 4.
        self.assertAlmostEqual(
            wb.compute_weight(item0, None, now) / 4.375, 1.0, places=9)
        capped_wrong = dict(item0, wrong_count=10)
        expected_cap = 3.5 * (1 + 0.45 * 5) * 1.0 * 1.25
        self.assertAlmostEqual(wb.compute_weight(capped_wrong, None, now), expected_cap, places=9)
        capped_lapse = dict(item0, lapse_count=10)
        expected_lapse = 3.5 * 1.0 * (1 + 0.35 * 4) * 1.25
        self.assertAlmostEqual(wb.compute_weight(capped_lapse, None, now), expected_lapse, places=9)
        zero_wrong = dict(item0, wrong_count=0)
        self.assertAlmostEqual(wb.compute_weight(zero_wrong, None, now), 4.375, places=9)

    def test_redo_queue_weighting_and_order(self):
        wb = _wrongbook()
        now = self.NOW
        high = self.insert_wrong_item(
            BANK_IDS["ch1_single"][0], wrong_count=5, practice_wrong_count=5,
            lapse_count=3, mastery_stage=0, last_wrong_at=now, due_at=now,
        )
        low = self.insert_wrong_item(
            BANK_IDS["ch1_single"][1], wrong_count=1, practice_wrong_count=1,
            lapse_count=0, mastery_stage=2, last_review_at=now - 1,
            last_wrong_at=now - 1000, due_at=now + 10 ** 6,
        )
        high_weight = 3.5 * (1 + 0.45 * 4) * (1 + 0.35 * 3) * 1.25  # 25.1125
        low_row = self.conn.execute(
            "SELECT * FROM wrong_items WHERE qid = ?", (low,)
        ).fetchone()
        expected_low = wb.compute_weight(low_row, None, now)
        self.assertLess(expected_low, 1.0)
        self.assertGreater(high_weight, expected_low * 10)

        # Weight field matches the formula.
        result = wb.build_redo_queue(self.conn, scope="all", limit=2, now=now,
                                     rng=random.Random(1))
        by_id = {it["id"]: it for it in result["items"]}
        self.assertEqual(set(by_id), {high, low})
        self.assertAlmostEqual(by_id[high]["weight"], high_weight, places=3)
        self.assertAlmostEqual(by_id[low]["weight"], expected_low, places=6)
        self.assertRegex(result["round_id"], ROUND_ID_RE)
        self.assertEqual(result["queue"], [it["id"] for it in result["items"]])
        self.assertEqual(result["selected_count"], 2)

        # Frequency test: the high-weight item is first far more often.
        trials = 120
        high_first = 0
        for seed in range(trials):
            res = wb.build_redo_queue(self.conn, scope="all", limit=2, now=now,
                                      rng=random.Random(seed + 100))
            if res["queue"][0] == high:
                high_first += 1
        theoretical = high_weight / (high_weight + expected_low)
        self.assertGreater(high_first / trials, theoretical - 0.15, (high_first, trials))
        self.assertGreater(high_first, trials * 0.8)

    def test_redo_queue_scope_limit_first_qid(self):
        wb = _wrongbook()
        now = self.NOW
        both = self.insert_wrong_item(BANK_IDS["intro_single"][0],
                                      practice_wrong=1, exam_wrong=1)
        exam1 = self.insert_wrong_item(BANK_IDS["intro_single"][1],
                                       practice_wrong=0, exam_wrong=1)
        exam2 = self.insert_wrong_item(BANK_IDS["ch1_single"][0],
                                       practice_wrong=0, exam_wrong=1)
        prac1 = self.insert_wrong_item(BANK_IDS["ch1_single"][1],
                                       practice_wrong=1, exam_wrong=0)
        prac2 = self.insert_wrong_item(BANK_IDS["ch1_single"][2],
                                       practice_wrong=1, exam_wrong=0)
        mastered = self.insert_wrong_item(
            BANK_IDS["ch1_single"][3], practice_wrong=1, exam_wrong=1,
            status="mastered", mastered_by="manual", mastered_at=now - 5,
        )

        def queue(**kwargs):
            return wb.build_redo_queue(self.conn, now=now, rng=random.Random(7),
                                       **kwargs)

        res = queue(scope="all", limit=0)
        self.assertEqual(res["eligible_count"], 5)
        self.assertEqual(res["total_active"], 5)
        self.assertEqual(res["selected_count"], 5)
        self.assertEqual(set(res["queue"]), {both, exam1, exam2, prac1, prac2})
        self.assertNotIn(mastered, res["queue"])
        self.assertEqual(res["queue"], [it["id"] for it in res["items"]])
        self.assertRegex(res["round_id"], ROUND_ID_RE)
        item_keys = {
            "id", "chapter_code", "section_order", "number", "type", "global_order",
            "risk", "risk_percent", "forgetting", "error_prone", "tags",
            "correct_streak", "required_streak", "weight",
        }
        for it in res["items"]:
            self.assertFalse(item_keys - set(it), sorted(item_keys - set(it)))
            self.assertEqual(it["required_streak"], 3)
        row = self.rows("SELECT * FROM redo_rounds WHERE id = ?", (res["round_id"],))[0]
        self.assertEqual(row["scope"], "all")
        self.assertEqual(row["limit_count"], 0)
        self.assertEqual(json.loads(row["qids_json"]), res["queue"])
        self.assertEqual(row["created_at"], now)

        res = queue(scope="exam", limit=0)
        self.assertEqual(res["eligible_count"], 3)
        self.assertEqual(set(res["queue"]), {both, exam1, exam2})
        res = queue(scope="practice", limit=0)
        self.assertEqual(res["eligible_count"], 3)
        self.assertEqual(set(res["queue"]), {both, prac1, prac2})
        res = queue(scope="all", limit=1)
        self.assertEqual(res["selected_count"], 1)
        res = queue(scope="all", limit=2)
        self.assertEqual(res["selected_count"], 2)
        res = queue(scope="all", limit=100)
        self.assertEqual(res["selected_count"], 5)
        res = queue(scope="all", limit=None)
        self.assertEqual(res["limit"], 20)
        self.assertEqual(res["selected_count"], 5)

        # first_qid is pinned to the head of the queue.
        res = queue(scope="all", limit=2, first_qid=prac2)
        self.assertEqual(res["queue"][0], prac2)
        self.assertEqual(len(res["queue"]), 2)
        self.assertEqual(res["items"][0]["id"], prac2)
        res = queue(scope="all", limit=1, first_qid=prac2)
        self.assertEqual(res["queue"], [prac2])
        res = queue(scope="all", limit=0, first_qid=prac2)
        self.assertEqual(res["queue"][0], prac2)
        self.assertEqual(len(res["queue"]), 5)
        self.assertEqual(set(res["queue"]), {both, exam1, exam2, prac1, prac2})

        # first_qid must be in the candidate pool.
        for bad_first, scope in (
            (mastered, "all"),
            (exam1, "practice"),
            (prac1, "exam"),
            ("0000000000000000", "all"),
        ):
            with self.subTest(first_qid=bad_first, scope=scope):
                with self.assertRaises(errors.ApiError) as ctx:
                    queue(scope=scope, limit=5, first_qid=bad_first)
                self.assertEqual(ctx.exception.status, 400)
                self.assertEqual(ctx.exception.code, "invalid_first_qid")

    def test_redo_queue_invalid_params_and_empty_pool(self):
        wb = _wrongbook()
        res = wb.build_redo_queue(self.conn, scope="all", limit=20, now=self.NOW,
                                  rng=random.Random(1))
        self.assertIsNone(res["round_id"])
        self.assertEqual(res["scope"], "all")
        self.assertEqual(res["limit"], 20)
        self.assertEqual(res["total_active"], 0)
        self.assertEqual(res["eligible_count"], 0)
        self.assertEqual(res["selected_count"], 0)
        self.assertEqual(res["created_at"], self.NOW)
        self.assertEqual(res["queue"], [])
        self.assertEqual(res["items"], [])
        self.assertEqual(self.rows("SELECT COUNT(*) AS n FROM redo_rounds")[0]["n"], 0)

        # Mastered-only pool also yields an empty result.
        self.insert_wrong_item(BANK_IDS["intro_single"][0], status="mastered",
                               mastered_by="manual", mastered_at=self.NOW)
        for scope in ("all", "exam", "practice"):
            res = wb.build_redo_queue(self.conn, scope=scope, limit=20, now=self.NOW,
                                      rng=random.Random(1))
            self.assertIsNone(res["round_id"], scope)
            self.assertEqual(res["eligible_count"], 0, scope)
            self.assertEqual(res["queue"], [], scope)
            self.assertEqual(self.rows("SELECT COUNT(*) AS n FROM redo_rounds")[0]["n"], 0)

        bad_cases = [
            dict(scope="bogus", limit=20),
            dict(scope=123, limit=20),
            dict(scope="all", limit=-1),
            dict(scope="all", limit=101),
            dict(scope="all", limit="5"),
            dict(scope="all", limit=1.5),
            dict(scope="all", limit=True),
        ]
        for kwargs in bad_cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(errors.ApiError) as ctx:
                    wb.build_redo_queue(self.conn, now=self.NOW, rng=random.Random(1), **kwargs)
                self.assertEqual(ctx.exception.status, 400)

    def test_manual_master_unmaster_direct(self):
        wb = _wrongbook()
        qid = self.insert_wrong_item(BANK_IDS["intro_single"][0], wrong_count=2,
                                     practice_wrong_count=2, last_wrong_selected="B")
        res = wb.master(self.conn, qid, now=self.NOW + 10)
        self.assertIs(res["ok"], True)
        self.assertEqual(res["qid"], qid)
        row = self.rows("SELECT * FROM wrong_items WHERE qid = ?", (qid,))[0]
        self.assertEqual(row["status"], "mastered")
        self.assertEqual(row["mastered_by"], "manual")
        self.assertEqual(row["mastered_at"], self.NOW + 10)
        self.assertEqual(row["correct_streak"], 0)
        self.assertEqual(row["mastery_stage"], 0)
        self.assertIsNone(row["due_at"])
        self.assertEqual(row["wrong_count"], 2)
        self.assertEqual(res["item"]["status"], "mastered")
        self.assertEqual(res["item"]["risk"], 0)
        self.assertEqual(res["item"]["tags"], [])
        self.assertEqual(res["counts"]["mastered"], 1)
        self.assertEqual(res["counts"]["active"], 0)

        # Idempotent: mastered_by / mastered_at unchanged.
        wb.master(self.conn, qid, now=self.NOW + 20)
        row = self.rows("SELECT * FROM wrong_items WHERE qid = ?", (qid,))[0]
        self.assertEqual(row["mastered_by"], "manual")
        self.assertEqual(row["mastered_at"], self.NOW + 10)

        res = wb.unmaster(self.conn, qid, now=self.NOW + 30)
        row = self.rows("SELECT * FROM wrong_items WHERE qid = ?", (qid,))[0]
        self.assertEqual(row["status"], "active")
        self.assertIsNone(row["mastered_at"])
        self.assertIsNone(row["mastered_by"])
        self.assertEqual(row["correct_streak"], 0)
        self.assertEqual(row["mastery_stage"], 0)
        self.assertEqual(row["due_at"], self.NOW + 30)
        self.assertIsNone(row["last_review_at"])
        self.assertEqual(res["counts"]["active"], 1)
        self.assertEqual(res["counts"]["mastered"], 0)

        # Idempotent when already active.
        wb.unmaster(self.conn, qid, now=self.NOW + 40)
        row = self.rows("SELECT * FROM wrong_items WHERE qid = ?", (qid,))[0]
        self.assertEqual(row["status"], "active")
        self.assertEqual(row["due_at"], self.NOW + 30)

        # Not in wrong_items -> 404.
        for target in (BANK_IDS["intro_single"][3], "0000000000000000", None, 123):
            with self.subTest(target=target):
                with self.assertRaises(errors.ApiError) as ctx:
                    wb.master(self.conn, target, now=self.NOW + 50)
                self.assertEqual(ctx.exception.status, 404)
                self.assertEqual(ctx.exception.code, "not_found")
                with self.assertRaises(errors.ApiError) as ctx:
                    wb.unmaster(self.conn, target, now=self.NOW + 50)
                self.assertEqual(ctx.exception.status, 404)
                self.assertEqual(ctx.exception.code, "not_found")


# ---------------------------------------------------------------------------
# Schema v1 -> v2 migration
# ---------------------------------------------------------------------------

V1_SCHEMA_SQL = """
CREATE TABLE schema_version (version INTEGER PRIMARY KEY, applied_at INTEGER NOT NULL);
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE auth (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    kdf TEXT NOT NULL, params_json TEXT NOT NULL, salt BLOB NOT NULL,
    dk BLOB NOT NULL, updated_at INTEGER NOT NULL
);
CREATE TABLE sessions (
    token_hash TEXT PRIMARY KEY, created_at INTEGER NOT NULL,
    last_seen_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
    ip TEXT, user_agent TEXT
);
CREATE TABLE login_failures (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ip TEXT NOT NULL, attempted_at INTEGER NOT NULL
);
CREATE TABLE questions (
    id TEXT PRIMARY KEY,
    type TEXT NOT NULL CHECK (type IN ('single', 'multi')),
    chapter_code TEXT NOT NULL, chapter_title TEXT NOT NULL,
    chapter_order INTEGER NOT NULL, section_order INTEGER NOT NULL,
    number INTEGER NOT NULL, global_order INTEGER NOT NULL,
    stem TEXT NOT NULL, options_json TEXT NOT NULL, answer_keys TEXT NOT NULL,
    source_ref TEXT, active INTEGER NOT NULL DEFAULT 1, imported_at INTEGER NOT NULL
);
CREATE TABLE answer_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    qid TEXT NOT NULL REFERENCES questions(id),
    mode TEXT NOT NULL CHECK (mode IN ('sequential', 'review')),
    selected TEXT NOT NULL,
    is_correct INTEGER NOT NULL CHECK (is_correct IN (0, 1)),
    answered_at INTEGER NOT NULL,
    attempt_id TEXT UNIQUE
);
CREATE INDEX idx_answer_records_qid ON answer_records(qid);
CREATE TABLE question_stats (
    qid TEXT PRIMARY KEY REFERENCES questions(id),
    attempts INTEGER NOT NULL DEFAULT 0, correct_count INTEGER NOT NULL DEFAULT 0,
    wrong_count INTEGER NOT NULL DEFAULT 0, last_correct INTEGER,
    last_selected TEXT, last_answered_at INTEGER
);
CREATE TABLE wrong_book (
    qid TEXT PRIMARY KEY REFERENCES questions(id),
    added_at INTEGER NOT NULL, last_wrong_at INTEGER NOT NULL,
    wrong_count INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE progress (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    last_qid TEXT REFERENCES questions(id),
    last_mode TEXT NOT NULL DEFAULT 'sequential', updated_at INTEGER
);
CREATE TABLE events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL,
    kind TEXT NOT NULL, qid TEXT, mode TEXT
);
"""


class MigrationTests(unittest.TestCase):
    NOW = 1_700_000_000

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="sz-migrate-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.fixture = self.tmp / "questions.json"
        write_fixture(
            self.fixture,
            bank_version=BANK_VERSION,
            questions=BANK_QUESTIONS,
            chapters=BANK_CHAPTERS,
        )
        self.db_path = self.tmp / "quiz.db"

    def _make_v1_db(self):
        q = BANK_QUESTIONS[0]
        qid = q["id"]
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.executescript(V1_SCHEMA_SQL)
            conn.execute(
                "INSERT INTO schema_version(version, applied_at) VALUES (1, ?)",
                (self.NOW - 1000,),
            )
            conn.execute(
                "INSERT INTO questions(id, type, chapter_code, chapter_title, chapter_order, "
                "section_order, number, global_order, stem, options_json, answer_keys, "
                "source_ref, active, imported_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1,?)",
                (
                    qid, q["type"], q["chapter_code"], q["chapter_title"], q["chapter_order"],
                    q["section_order"], q["number"], q["global_order"], q["stem"],
                    json.dumps(q["options"], ensure_ascii=False), "".join(q["answer_keys"]),
                    q["source_ref"], self.NOW - 1000,
                ),
            )
            conn.executemany(
                "INSERT INTO answer_records(id, qid, mode, selected, is_correct, answered_at, attempt_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (5, qid, "sequential", "B", 0, self.NOW - 500, "old-attempt-1"),
                    (9, qid, "review", "A", 1, self.NOW - 400, "old-attempt-2"),
                ],
            )
            conn.execute(
                "INSERT INTO question_stats(qid, attempts, correct_count, wrong_count, "
                "last_correct, last_selected, last_answered_at) VALUES (?, 2, 1, 1, 1, 'B', ?)",
                (qid, self.NOW - 400),
            )
            conn.execute(
                "INSERT INTO wrong_book(qid, added_at, last_wrong_at, wrong_count) "
                "VALUES (?, ?, ?, 2)",
                (qid, self.NOW - 600, self.NOW - 500),
            )
            conn.execute(
                "INSERT INTO progress(id, last_qid, last_mode, updated_at) VALUES (1, ?, 'sequential', ?)",
                (qid, self.NOW - 400),
            )
            conn.commit()
        finally:
            conn.close()
        return qid

    def test_v1_database_migrates_to_current_schema(self):
        qid = self._make_v1_db()
        db.init_db(self.db_path, questions_path=self.fixture, now=self.NOW)

        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        try:
            tables = {
                r["name"] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            # New tables exist; old wrong_book is dropped.
            for table in ("exams", "exam_questions", "exam_answers", "wrong_items",
                          "redo_rounds", "redo_round_answers"):
                self.assertIn(table, tables)
            self.assertNotIn("wrong_book", tables)

            # Old rows migrated to wrong_items (practice active, stats selected).
            rows = conn.execute("SELECT * FROM wrong_items").fetchall()
            self.assertEqual(len(rows), 1)
            item = rows[0]
            self.assertEqual(item["qid"], qid)
            self.assertEqual(item["practice_wrong"], 1)
            self.assertEqual(item["exam_wrong"], 0)
            self.assertEqual(item["status"], "active")
            self.assertEqual(item["wrong_count"], 2)
            self.assertEqual(item["practice_wrong_count"], 2)
            self.assertEqual(item["exam_wrong_count"], 0)
            self.assertEqual(item["last_wrong_selected"], "B")
            self.assertEqual(item["added_at"], self.NOW - 600)
            self.assertEqual(item["last_wrong_at"], self.NOW - 500)
            self.assertEqual(item["correct_streak"], 0)
            self.assertEqual(item["mastery_stage"], 0)
            self.assertIsNone(item["mastered_at"])
            self.assertIsNone(item["mastered_by"])

            # answer_records rows preserved with ids/attempt_ids intact.
            records = conn.execute(
                "SELECT id, mode, attempt_id, selected, is_correct FROM answer_records ORDER BY id"
            ).fetchall()
            self.assertEqual(
                [(r["id"], r["mode"], r["attempt_id"]) for r in records],
                [(5, "sequential", "old-attempt-1"), (9, "review", "old-attempt-2")],
            )
            self.assertEqual(records[0]["selected"], "B")
            self.assertEqual(records[0]["is_correct"], 0)
            # Index restored.
            indexes = {
                r["name"] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'answer_records'"
                )
            }
            self.assertIn("idx_answer_records_qid", indexes)
            # mode now accepts 'exam'.
            conn.execute(
                "INSERT INTO answer_records(qid, mode, selected, is_correct, answered_at, attempt_id) "
                "VALUES (?, 'exam', 'A', 1, ?, 'exam-row-1')",
                (qid, self.NOW),
            )
            conn.commit()
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO answer_records(qid, mode, selected, is_correct, answered_at, attempt_id) "
                    "VALUES (?, 'bogus', 'A', 1, ?, 'bogus-row')",
                    (qid, self.NOW),
                )
            conn.rollback()

            versions = {r["version"] for r in conn.execute("SELECT version FROM schema_version")}
            self.assertIn(db.SCHEMA_VERSION, versions)
            # Progress preserved, now stored as one row per bank.
            prog = conn.execute(
                "SELECT * FROM progress WHERE bank = ?", (db.DEFAULT_BANK,)
            ).fetchone()
            self.assertEqual(prog["last_qid"], qid)
            self.assertEqual(prog["last_mode"], "sequential")
        finally:
            conn.close()

    def test_migration_is_idempotent(self):
        qid = self._make_v1_db()
        db.init_db(self.db_path, questions_path=self.fixture, now=self.NOW)
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute(
                "INSERT INTO answer_records(qid, mode, selected, is_correct, answered_at, attempt_id) "
                "VALUES (?, 'exam', 'A', 1, ?, 'exam-row-1')",
                (qid, self.NOW),
            )
            conn.commit()
        finally:
            conn.close()

        # Run init_db twice more: must not duplicate rows or fail.
        db.init_db(self.db_path, questions_path=self.fixture, now=self.NOW + 1)
        db.init_db(self.db_path, questions_path=self.fixture, now=self.NOW + 2)
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        try:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) AS n FROM wrong_items").fetchone()["n"], 1
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) AS n FROM answer_records").fetchone()["n"], 3
            )
            tables = {
                r["name"] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            self.assertIn("wrong_items", tables)
            self.assertNotIn("wrong_book", tables)
            versions = [r["version"] for r in conn.execute("SELECT version FROM schema_version")]
            self.assertEqual(versions.count(db.SCHEMA_VERSION), 1)
            item = conn.execute("SELECT * FROM wrong_items WHERE qid = ?", (qid,)).fetchone()
            self.assertEqual(item["status"], "active")
            self.assertEqual(item["wrong_count"], 2)
        finally:
            conn.close()

    def test_fresh_database_is_current_schema(self):
        db.init_db(self.db_path, questions_path=self.fixture, now=self.NOW)
        conn = sqlite3.connect(str(self.db_path))
        try:
            tables = {
                r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            for table in ("exams", "exam_questions", "exam_answers", "wrong_items",
                          "redo_rounds", "redo_round_answers"):
                self.assertIn(table, tables)
            self.assertNotIn("wrong_book", tables)
            versions = [r[0] for r in conn.execute("SELECT version FROM schema_version")]
            self.assertIn(db.SCHEMA_VERSION, versions)
            # v3: bank column on the shared tables, per-bank progress rows.
            for table in ("questions", "exams", "redo_rounds"):
                cols = {r[1] for r in conn.execute("PRAGMA table_info(%s)" % table)}
                self.assertIn("bank", cols, table)
            prog_cols = {r[1] for r in conn.execute("PRAGMA table_info(progress)")}
            self.assertIn("bank", prog_cols)
            self.assertNotIn("id", prog_cols)
            indexes = {
                r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index'"
                )
            }
            for index in ("idx_questions_bank_active_order",
                          "idx_questions_bank_chapter", "idx_exams_bank"):
                self.assertIn(index, indexes)
            sql = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'answer_records'"
            ).fetchone()[0]
            self.assertIn("exam", sql.lower())
        finally:
            conn.close()

    def test_default_data_dir_platform_rules(self):
        from unittest import mock
        with mock.patch.dict(os.environ, {"XDG_DATA_HOME": "/xdg-test-home"}, clear=False):
            self.assertEqual(db.default_data_dir(), Path("/xdg-test-home") / db.APP_DIR_NAME)
        base_env = {
            k: v for k, v in os.environ.items()
            if k not in ("XDG_DATA_HOME", "LOCALAPPDATA")
        }
        if os.name == "nt":
            base_env["LOCALAPPDATA"] = r"C:\FakeLocalAppData"
        with mock.patch.dict(os.environ, base_env, clear=True):
            result = db.default_data_dir()
            if os.name == "nt":
                self.assertEqual(result, Path(r"C:\FakeLocalAppData") / db.APP_DIR_NAME)
            else:
                self.assertEqual(
                    result, Path.home() / ".local" / "share" / db.APP_DIR_NAME
                )
        # The legacy single-bank data directory must stay untouched.
        self.assertNotEqual(db.APP_DIR_NAME, "sizheng-quiz")

    def test_v2_database_migrates_to_v3(self):
        """A v2 database (no bank column, single-row progress) upgrades in place."""
        q = BANK_QUESTIONS[0]
        qid = q["id"]
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.executescript(db.SCHEMA_SQL.replace("bank TEXT NOT NULL DEFAULT 'sizheng',", "")
                               .replace("bank TEXT PRIMARY KEY", "id INTEGER PRIMARY KEY CHECK (id = 1)"))
            # Drop the v3-only indexes so the shape matches a real v2 database.
            for index in ("idx_questions_bank_active_order",
                          "idx_questions_bank_chapter", "idx_exams_bank"):
                conn.execute("DROP INDEX IF EXISTS %s" % index)
            conn.execute("DELETE FROM schema_version")
            conn.execute(
                "INSERT INTO schema_version(version, applied_at) VALUES (2, ?)",
                (self.NOW - 1000,),
            )
            conn.execute(
                "INSERT INTO questions(id, type, chapter_code, chapter_title, chapter_order, "
                "section_order, number, global_order, stem, options_json, answer_keys, "
                "source_ref, active, imported_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1,?)",
                (
                    qid, q["type"], q["chapter_code"], q["chapter_title"], q["chapter_order"],
                    q["section_order"], q["number"], q["global_order"], q["stem"],
                    json.dumps(q["options"], ensure_ascii=False), "".join(q["answer_keys"]),
                    q["source_ref"], self.NOW - 1000,
                ),
            )
            conn.execute(
                "INSERT INTO exams(id, title, chapter_codes, duration_sec, question_count, "
                "single_ratio, multi_ratio, single_count, multi_count, status, started_at, "
                "deadline_at) VALUES ('e_111111111111', '旧卷', '[\"intro\"]', 1800, 1, 100, 0, "
                "1, 0, 'submitted', ?, ?)",
                (self.NOW - 900, self.NOW - 100),
            )
            conn.execute(
                "INSERT INTO redo_rounds(id, created_at, scope, limit_count, qids_json) "
                "VALUES ('r_111111111111', ?, 'all', 5, '[]')",
                (self.NOW - 800,),
            )
            conn.execute(
                "INSERT INTO progress(id, last_qid, last_mode, updated_at) "
                "VALUES (1, ?, 'review', ?)",
                (qid, self.NOW - 400),
            )
            conn.commit()
        finally:
            conn.close()

        db.init_db(self.db_path, questions_path=self.fixture, now=self.NOW)

        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        try:
            self.assertIn(
                db.SCHEMA_VERSION,
                {r["version"] for r in conn.execute("SELECT version FROM schema_version")},
            )
            # bank columns added and backfilled with the default bank.
            for table in ("questions", "exams", "redo_rounds"):
                cols = {r["name"] for r in conn.execute("PRAGMA table_info(%s)" % table)}
                self.assertIn("bank", cols, table)
            self.assertEqual(
                conn.execute("SELECT bank FROM exams WHERE id = 'e_111111111111'")
                .fetchone()["bank"],
                db.DEFAULT_BANK,
            )
            self.assertEqual(
                conn.execute("SELECT bank FROM redo_rounds WHERE id = 'r_111111111111'")
                .fetchone()["bank"],
                db.DEFAULT_BANK,
            )
            # progress rebuilt as one row per bank, legacy row preserved.
            prog_cols = {r["name"] for r in conn.execute("PRAGMA table_info(progress)")}
            self.assertIn("bank", prog_cols)
            self.assertNotIn("id", prog_cols)
            prog = conn.execute(
                "SELECT * FROM progress WHERE bank = ?", (db.DEFAULT_BANK,)
            ).fetchone()
            self.assertEqual(prog["last_qid"], qid)
            self.assertEqual(prog["last_mode"], "review")
            # Legacy rows survive the migration.
            self.assertEqual(
                conn.execute("SELECT COUNT(*) AS n FROM exams").fetchone()["n"], 1
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) AS n FROM redo_rounds").fetchone()["n"], 1
            )
            # The default bank was refreshed from the fixture.
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) AS n FROM questions WHERE bank = ? AND active = 1",
                    (db.DEFAULT_BANK,),
                ).fetchone()["n"],
                len(BANK_QUESTIONS),
            )
        finally:
            conn.close()

    def test_banks_are_isolated(self):
        """Two banks with overlapping chapter codes never leak into each other."""
        other_questions = []
        for index in range(4):
            other_questions.append({
                "id": "%016x" % (0xB000 + index),
                "type": "single" if index < 2 else "multi",
                "chapter_code": "ch1",
                "chapter_title": "历史第一章",
                "chapter_order": 1,
                "section_order": 0 if index < 2 else 1,
                "number": index + 1,
                "global_order": index,
                "stem": "历史题%d" % (index + 1),
                "options": [{"key": k, "text": "选项%s" % k} for k in "ABCD"],
                "answer_keys": ["A"] if index < 2 else ["A", "B"],
                "source_ref": "历史/单选/%d" % (index + 1),
            })
        other_fixture = self.tmp / "questions_history.json"
        write_fixture(
            other_fixture,
            bank_version="history-test-v1",
            questions=other_questions,
            chapters=[{"code": "ch1", "title": "历史第一章", "order": 1, "count": 4}],
        )
        db.init_db(self.db_path, questions_path=self.fixture, now=self.NOW, banks=[])
        conn = db.connect(self.db_path)
        try:
            db.import_questions(
                conn,
                json.loads(other_fixture.read_text(encoding="utf-8")),
                bank=db.BANK_HISTORY,
                now=self.NOW,
            )
        finally:
            conn.close()

        conn = db.connect(self.db_path)
        try:
            from app import exams as exams_mod, quiz as quiz_mod

            # Same chapter_code, different banks -> different question sets.
            sizheng_ch1 = conn.execute(
                "SELECT id FROM questions WHERE bank = ? AND chapter_code = 'ch1' "
                "AND active = 1 ORDER BY global_order",
                (db.BANK_SIZHENG,),
            ).fetchall()
            history_ch1 = conn.execute(
                "SELECT id FROM questions WHERE bank = ? AND chapter_code = 'ch1' "
                "AND active = 1 ORDER BY global_order",
                (db.BANK_HISTORY,),
            ).fetchall()
            self.assertTrue(sizheng_ch1)
            self.assertEqual(len(history_ch1), 4)
            self.assertFalse({r["id"] for r in sizheng_ch1} & {r["id"] for r in history_ch1})

            # Catalog / bootstrap stay inside the requested bank.
            catalog = quiz_mod.get_catalog(conn, now=self.NOW, bank=db.BANK_HISTORY)
            self.assertEqual(len(catalog["items"]), 4)
            self.assertTrue(all(it["chapter_code"] == "ch1" for it in catalog["items"]))

            boot = quiz_mod.get_bootstrap(conn, now=self.NOW, bank=db.BANK_HISTORY)
            self.assertEqual(boot["bank"]["code"], db.BANK_HISTORY)
            self.assertEqual(boot["bank"]["total"], 4)
            self.assertEqual([c["code"] for c in boot["bank"]["chapters"]], ["ch1"])
            self.assertEqual(boot["bank"]["single"], 2)
            self.assertEqual(boot["bank"]["multi"], 2)

            # An exam in one bank does not block or leak into the other.
            exam = exams_mod.create_exam(
                conn, ["ch1"], 30, 1, 100, 0, now=self.NOW, bank=db.BANK_HISTORY,
            )
            self.assertEqual(exam["config"]["bank"], db.BANK_HISTORY)
            self.assertTrue(
                all(q["id"] in {r["id"] for r in history_ch1} for q in exam["questions"])
            )
            self.assertIsNotNone(
                exams_mod.get_active_exam(conn, now=self.NOW, bank=db.BANK_HISTORY)["exam"]
            )
            self.assertIsNone(
                exams_mod.get_active_exam(conn, now=self.NOW, bank=db.BANK_SIZHENG)["exam"]
            )

            # Progress rows are independent.
            history_qid = history_ch1[0]["id"]
            quiz_mod.update_progress(
                conn, history_qid, "sequential", now=self.NOW + 1, bank=db.BANK_HISTORY
            )
            self.assertEqual(
                quiz_mod.get_progress(conn, bank=db.BANK_HISTORY)["last_qid"], history_qid
            )
            self.assertIsNone(
                quiz_mod.get_progress(conn, bank=db.BANK_SIZHENG)["last_qid"]
            )
            # A question from another bank cannot be used as this bank's progress.
            with self.assertRaises(errors.ApiError) as ctx:
                quiz_mod.update_progress(
                    conn, sizheng_ch1[0]["id"], "sequential", now=self.NOW + 2,
                    bank=db.BANK_HISTORY,
                )
            self.assertEqual(ctx.exception.status, 404)

            banks = {b["code"]: b for b in quiz_mod.get_banks(conn)}
            self.assertEqual(banks[db.BANK_SIZHENG]["total"], len(BANK_QUESTIONS))
            self.assertEqual(banks[db.BANK_HISTORY]["total"], 4)
            self.assertTrue(banks[db.BANK_SIZHENG]["available"])
            self.assertTrue(banks[db.BANK_HISTORY]["available"])
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# HTTP black-box tests
# ---------------------------------------------------------------------------


class BankHttpCase(BackendTestBase):
    @classmethod
    def setUpClass(cls):
        cls._repo_tmp = tempfile.TemporaryDirectory(prefix="sz-quiz-bank-tests-")
        cls._fixture_default = Path(cls._repo_tmp.name) / "default_questions.json"
        write_fixture(
            cls._fixture_default,
            bank_version=BANK_VERSION,
            questions=BANK_QUESTIONS,
            chapters=BANK_CHAPTERS,
        )

    def answer(self, client, qid, selected, mode="sequential", round_id=None,
               attempt_id=None):
        body = {
            "qid": qid,
            "mode": mode,
            "selected": list(selected),
            "attempt_id": attempt_id or str(uuid.uuid4()),
        }
        if round_id is not None:
            body["round_id"] = round_id
        return client.request("POST", "/api/answers", body)

    def create_exam(self, client, chapters, duration_minutes=30, question_count=1,
                    single_ratio=100, multi_ratio=0):
        return client.request("POST", "/api/exams", {
            "chapters": list(chapters),
            "duration_minutes": duration_minutes,
            "question_count": question_count,
            "single_ratio": single_ratio,
            "multi_ratio": multi_ratio,
        })

    def create_exam_ok(self, client, **kwargs):
        resp = self.create_exam(client, **kwargs)
        self.assertEqual(resp.status, 201, resp.text)
        return resp.json

    def get_wb(self, client):
        resp = client.request("GET", "/api/wrong-book")
        self.assertEqual(resp.status, 200, resp.text)
        return resp.json

    def assert_no_leak(self, resp_or_data, context):
        data = resp_or_data
        if hasattr(resp_or_data, "json"):
            data = resp_or_data.json
        keys = {str(k).lower() for k in iter_keys(data)}
        leaked = keys & IN_PROGRESS_FORBIDDEN_KEYS
        self.assertFalse(leaked, "%s leaks keys %s" % (context, sorted(leaked)))
        raw = json.dumps(data, ensure_ascii=False)
        for needle in ('"answer_keys"', '"is_correct"', '"last_attempt"'):
            self.assertNotIn(needle, raw, "%s leaks %s" % (context, needle))

    def redo_queue(self, client, body=None):
        return client.request("POST", "/api/wrong-book/redo-queue", {} if body is None else body)


class ExamHttpTests(BankHttpCase):
    def test_exam_routes_auth_pages_and_write_guards(self):
        from tests.test_http import ApiClient
        anon = ApiClient(self.srv.base_url)
        for page in ("/exam", "/exam/take", "/exam/result/e_0123456789ab"):
            resp = anon.request("GET", page)
            self.assertEqual(resp.status, 302, page)
            location = resp.header("Location")
            self.assertTrue(location.startswith("/login?next="), location)
            self.assertEqual(
                urllib.parse.unquote(location[len("/login?next="):]), page
            )
        self.assertEqual(anon.request("GET", "/exam/result/bad").status, 404)
        for method, path, body in (
            ("GET", "/api/exams", None),
            ("POST", "/api/exams", {"chapters": ["intro"], "duration_minutes": 10,
                                    "question_count": 1, "single_ratio": 100, "multi_ratio": 0}),
            ("GET", "/api/exams/active", None),
            ("GET", "/api/exams/e_0123456789ab", None),
            ("PUT", "/api/exams/e_0123456789ab/answers", {"qid": BANK_IDS["intro_single"][0], "selected": ["A"]}),
            ("POST", "/api/exams/e_0123456789ab/submit", {}),
            ("POST", "/api/exams/e_0123456789ab/abandon", {}),
            ("POST", "/api/wrong-book/redo-queue", {"scope": "all", "limit": 20}),
            ("POST", "/api/wrong-book/master", {"qid": BANK_IDS["intro_single"][0]}),
            ("POST", "/api/wrong-book/unmaster", {"qid": BANK_IDS["intro_single"][0]}),
        ):
            resp = anon.request(method, path, body)
            self.assert_error(resp, 401, "unauthorized")

        client = self.logged_in_client()
        for page in ("/exam", "/exam/take", "/exam/result/e_0123456789ab"):
            resp = client.request("GET", page)
            self.assertEqual(resp.status, 200, page)
            self.assertTrue(resp.header("Content-Type").startswith("text/html"), page)
            self.assertEqual(resp.header("Cache-Control"), "no-store", page)
        for bad in ("/exam/result/bad", "/exam/result/e_1234567890a",
                    "/exam/result/e_0123456789AB", "/exam/result/0123456789ab",
                    "/exam/result/e_0123456789abcdef"):
            self.assertEqual(client.request("GET", bad).status, 404, bad)

        # Write guards on the new endpoints.
        valid_body = {"chapters": ["intro"], "duration_minutes": 10,
                      "question_count": 1, "single_ratio": 100, "multi_ratio": 0}
        raw = json.dumps(valid_body).encode("utf-8")
        resp = client.request("POST", "/api/exams", raw,
                              headers={"Content-Type": "text/plain"})
        self.assert_error(resp, 415, "unsupported_media_type")
        resp = client.request("POST", "/api/exams", valid_body,
                              headers={"Origin": "http://evil.example"})
        self.assert_error(resp, 403, "forbidden")
        resp = client.request("POST", "/api/wrong-book/redo-queue", {},
                              headers={"Sec-Fetch-Site": "cross-site"})
        self.assert_error(resp, 403, "forbidden")
        resp = client.request("POST", "/api/wrong-book/master",
                              {"qid": BANK_IDS["intro_single"][0]},
                              headers={"Origin": "http://evil.example"})
        self.assert_error(resp, 403, "forbidden")
        # Oversized body -> 413.
        big = json.dumps({"x": "a" * 9000}).encode("utf-8")
        resp = client.request("POST", "/api/exams", big,
                              headers={"Content-Type": "application/json"})
        self.assert_error(resp, 413, "payload_too_large")
        # Malformed JSON body -> 400.
        resp = client.request("POST", "/api/exams", b"{not-json",
                              headers={"Content-Type": "application/json"})
        self.assert_error(resp, 400, "bad_request")
        # Nothing was created.
        self.assertEqual(client.request("GET", "/api/exams/active").json.get("exam"), None)

        # 405s.
        cases = [
            ("PUT", "/api/exams", {}, "GET, POST"),
            ("POST", "/api/exams/active", {}, "GET"),
            ("POST", "/api/exams/e_0123456789ab", {}, "GET"),
            ("POST", "/api/exams/e_0123456789ab/answers", {}, "PUT"),
            ("GET", "/api/exams/e_0123456789ab/submit", None, "POST"),
            ("GET", "/api/exams/e_0123456789ab/abandon", None, "POST"),
        ]
        for method, path, body, allow in cases:
            resp = client.request(method, path, body)
            self.assert_error(resp, 405, "method_not_allowed")
            self.assertEqual(resp.header("Allow"), allow, (method, path))

        # Security headers on the new JSON endpoints.
        resp = client.request("GET", "/api/exams")
        self.assertEqual(resp.status, 200, resp.text)
        self.assert_security_headers(resp)
        self.assertEqual(resp.json, {"items": []})

    def test_exam_validation_and_insufficient_http(self):
        client = self.logged_in_client()
        base = {
            "chapters": ["intro"], "duration_minutes": 30,
            "question_count": 1, "single_ratio": 100, "multi_ratio": 0,
        }
        cases = [
            (dict(base, chapters=[]), "invalid_chapters"),
            (dict(base, chapters=["nope"]), "invalid_chapters"),
            (dict(base, chapters="intro"), "invalid_chapters"),
            ({k: v for k, v in base.items() if k != "chapters"}, "invalid_chapters"),
            (dict(base, duration_minutes=0), "invalid_duration_minutes"),
            (dict(base, duration_minutes=301), "invalid_duration_minutes"),
            (dict(base, duration_minutes="30"), "invalid_duration_minutes"),
            (dict(base, duration_minutes=2.5), "invalid_duration_minutes"),
            (dict(base, question_count=0), "invalid_question_count"),
            (dict(base, question_count=501), "invalid_question_count"),
            (dict(base, question_count="1"), "invalid_question_count"),
            (dict(base, single_ratio=60, multi_ratio=50), "invalid_ratio"),
            (dict(base, single_ratio=60, multi_ratio=30), "invalid_ratio"),
            (dict(base, single_ratio=-1, multi_ratio=101), "invalid_ratio"),
            (dict(base, single_ratio=33.3, multi_ratio=66.7), "invalid_ratio"),
            (dict(base, single_ratio="100"), "invalid_ratio"),
        ]
        for body, code in cases:
            with self.subTest(body=body):
                resp = client.request("POST", "/api/exams", body)
                self.assert_error(resp, 400, code)
        # Insufficient questions with concrete gap in message.
        resp = client.request("POST", "/api/exams", {
            "chapters": ["ch3"], "duration_minutes": 30,
            "question_count": 3, "single_ratio": 100, "multi_ratio": 0,
        })
        self.assert_error(resp, 400, "insufficient_questions")
        msg = resp.json["error"]["message"]
        self.assertIn("单选题", msg)
        self.assertIn("1", msg)
        self.assertIn("3", msg)

        resp = client.request("POST", "/api/exams", {
            "chapters": ["intro"], "duration_minutes": 30,
            "question_count": 10, "single_ratio": 0, "multi_ratio": 100,
        })
        self.assert_error(resp, 400, "insufficient_questions")
        msg = resp.json["error"]["message"]
        self.assertIn("多选题", msg)
        self.assertIn("2", msg)
        self.assertIn("10", msg)

        self.assertIsNone(client.request("GET", "/api/exams/active").json.get("exam"))

        # Chapters are de-duplicated + normalised by chapter_order.
        resp = self.create_exam(client, chapters=["ch1", "intro", "ch1"],
                                duration_minutes=5, question_count=2,
                                single_ratio=50, multi_ratio=50)
        self.assertEqual(resp.status, 201, resp.text)
        exam = resp.json
        self.assertEqual(exam["config"]["chapters"], ["intro", "ch1"])
        self.assertEqual(exam["config"]["chapter_titles"], ["绪论", "第一章"])
        self.assertEqual(exam["config"]["single_count"], 1)
        self.assertEqual(exam["config"]["multi_count"], 1)
        # 409 while a non-expired exam is in progress.
        resp = self.create_exam(client, chapters=["intro"], duration_minutes=5,
                                question_count=1)
        self.assert_error(resp, 409, "exam_in_progress")
        self.assertEqual(resp.json["error"]["message"], "已有进行中的模考，请先继续作答或放弃")
        # Abandon clears the conflict.
        resp = client.request("POST", "/api/exams/%s/abandon" % exam["id"], {})
        self.assertEqual(resp.status, 200, resp.text)
        self.assertEqual(resp.json, {"ok": True, "abandoned_id": exam["id"]})
        resp = client.request("POST", "/api/exams/%s/abandon" % exam["id"], {})
        self.assert_error(resp, 404, "not_found")
        resp = self.create_exam(client, chapters=["intro"], duration_minutes=5,
                                question_count=1)
        self.assertEqual(resp.status, 201, resp.text)

    def test_exam_create_active_save_submit_and_history_http(self):
        client = self.logged_in_client()
        exam = self.create_exam_ok(
            client, chapters=["intro"], duration_minutes=10,
            question_count=3, single_ratio=100, multi_ratio=0,
        )
        self.assertRegex(exam["id"], EXAM_ID_RE)
        self.assertRegex(exam["title"], IN_PROGRESS_TITLE_RE)
        self.assertEqual(exam["status"], "in_progress")
        self.assertEqual(exam["config"]["single_count"], 3)
        self.assertEqual(exam["config"]["multi_count"], 0)
        self.assertEqual(exam["duration_sec"], 600)
        self.assertEqual(exam["remaining_seconds"], 600)
        self.assertEqual(exam["question_count"], 3)
        self.assertEqual(exam["answered_count"], 0)
        self.assert_no_leak(exam, "POST /api/exams")
        qids = [q["id"] for q in exam["questions"]]
        self.assertEqual(len(set(qids)), 3)
        for q in exam["questions"]:
            self.assertEqual(q["type"], "single")
            self.assertEqual(q["chapter"]["code"], "intro")
            self.assertEqual(q["selected"], [])

        # Active endpoint wraps in {"exam": ...}.
        resp = client.request("GET", "/api/exams/active")
        self.assertEqual(resp.status, 200, resp.text)
        active = resp.json
        self.assertEqual(active["exam"]["id"], exam["id"])
        self.assert_no_leak(resp, "GET /api/exams/active")

        # GET /api/exams/{id} in progress leaks nothing.
        resp = client.request("GET", "/api/exams/%s" % exam["id"])
        self.assertEqual(resp.status, 200, resp.text)
        self.assertEqual(resp.json["status"], "in_progress")
        self.assert_no_leak(resp, "GET /api/exams/{id} in_progress")

        # Bootstrap carries active_exam summary.
        boot = client.request("GET", "/api/bootstrap").json
        self.assertEqual(boot["active_exam"], {
            "id": exam["id"],
            "title": exam["title"],
            "started_at": exam["started_at"],
            "deadline_at": exam["deadline_at"],
            "remaining_seconds": exam["deadline_at"] - boot["server_time"],
            "expired": False,
            "answered_count": 0,
            "question_count": 3,
        })
        self.assertEqual(boot["wrong_counts"], ZERO_COUNTS)
        boot_raw = json.dumps(boot, ensure_ascii=False)
        for needle in ('"answer_keys"', '"is_correct"', '"last_attempt"'):
            self.assertNotIn(needle, boot_raw)
        self.assertEqual(boot["wrong_count"], 0)

        # --- save answer validation ---
        q0, q1, q2 = qids
        url = "/api/exams/%s/answers" % exam["id"]
        resp = client.request("PUT", url, {"qid": "0000000000000000", "selected": ["A"]})
        self.assert_error(resp, 400, "invalid_question")
        # A valid fixture qid that is not in this paper.
        outsider = next(q for q in BANK_QUESTIONS
                        if q["chapter_code"] == "intro" and q["id"] not in qids)["id"]
        resp = client.request("PUT", url, {"qid": outsider, "selected": ["A"]})
        self.assert_error(resp, 400, "invalid_question")
        for bad in (["A", "B"], ["Z"], "A", [1], None, ["AB"]):
            with self.subTest(bad=bad):
                resp = client.request("PUT", url, {"qid": q0, "selected": bad})
                self.assert_error(resp, 400, "invalid_selected")
        resp = client.request("PUT", url, {"selected": ["A"]})
        self.assert_error(resp, 400, "invalid_question")

        # Valid save (lowercase normalised, no correctness leaked).
        resp = client.request("PUT", url, {"qid": q0, "selected": ["a"]})
        self.assertEqual(resp.status, 200, resp.text)
        saved = resp.json
        self.assertEqual(saved["exam_id"], exam["id"])
        self.assertEqual(saved["qid"], q0)
        self.assertEqual(saved["selected"], ["A"])
        self.assertEqual(saved["answered_count"], 1)
        self.assertEqual(saved["question_count"], 3)
        self.assertIsInstance(saved["server_time"], int)
        self.assertEqual(saved["saved_at"], saved["server_time"])
        self.assertEqual(
            saved["remaining_seconds"],
            max(0, exam["deadline_at"] - saved["server_time"]),
        )
        for forbidden in ("is_correct", "answer_keys", "result", "answered"):
            self.assertNotIn(forbidden, saved)
        resp = client.request("GET", "/api/exams/%s" % exam["id"])
        self.assert_no_leak(resp, "GET exam after save")
        qdto = {q["id"]: q for q in resp.json["questions"]}
        self.assertEqual(qdto[q0]["selected"], ["A"])
        self.assertEqual(qdto[q1]["selected"], [])
        self.assertEqual(resp.json["answered_count"], 1)

        # Clear then re-save.
        resp = client.request("PUT", url, {"qid": q0, "selected": []})
        self.assertEqual(resp.status, 200, resp.text)
        self.assertEqual(resp.json["selected"], [])
        self.assertEqual(resp.json["answered_count"], 0)
        resp = client.request("PUT", url, {"qid": q0, "selected": ["A"]})
        self.assertEqual(resp.json["answered_count"], 1)
        resp = client.request("PUT", url, {"qid": q1, "selected": ["A"]})
        self.assertEqual(resp.json["answered_count"], 2)
        # q2 intentionally left unanswered.

        boot = client.request("GET", "/api/bootstrap").json
        self.assertEqual(boot["active_exam"]["answered_count"], 2)

        # --- submit ---
        resp = client.request("POST", "/api/exams/%s/submit" % exam["id"], {})
        self.assertEqual(resp.status, 200, resp.text)
        submitted = resp.json
        self.assertEqual(submitted["status"], "submitted")
        self.assertEqual(submitted["submit_reason"], "manual")
        self.assertEqual(submitted["correct_count"], 2)
        self.assertEqual(submitted["wrong_count"], 1)
        self.assertEqual(submitted["unanswered_count"], 1)
        self.assertEqual(submitted["answered_count"], 2)
        self.assertEqual(submitted["score"], 66.67)
        self.assertEqual(submitted["score_display"], "66.67")
        self.assertEqual(submitted["score_scale"], 100)
        self.assertEqual(
            submitted["elapsed_seconds"],
            submitted["submitted_at"] - submitted["started_at"],
        )
        self.assertEqual(submitted["remaining_seconds"], 0)
        self.assertEqual(submitted["result"], {
            "score": 66.67, "score_scale": 100, "score_display": "66.67",
            "correct_count": 2, "wrong_count": 1, "unanswered_count": 1,
            "answered_count": 2, "question_count": 3, "submit_reason": "manual",
        })
        by_id = {q["id"]: q for q in submitted["questions"]}
        self.assertEqual(by_id[q0]["result"], "correct")
        self.assertTrue(by_id[q0]["is_correct"])
        self.assertEqual(by_id[q0]["answer_keys"], ["A"])
        self.assertEqual(by_id[q1]["result"], "correct")
        self.assertEqual(by_id[q2]["result"], "unanswered")
        self.assertFalse(by_id[q2]["is_correct"])
        self.assertEqual(by_id[q2]["selected"], [])
        self.assertEqual(by_id[q2]["answer_keys"], ["A"])

        # Submitted DTO persisted identically (server_time aside).
        again = client.request("GET", "/api/exams/%s" % exam["id"]).json
        submitted_cmp = dict(submitted)
        submitted_cmp.pop("server_time")
        again_cmp = dict(again)
        again_cmp.pop("server_time")
        self.assertEqual(again_cmp, submitted_cmp)

        # Idempotent submit + save/abandon rejected.
        resp = client.request("POST", "/api/exams/%s/submit" % exam["id"], {})
        self.assertEqual(resp.status, 200, resp.text)
        self.assertEqual(resp.json["submitted_at"], submitted["submitted_at"])
        self.assertEqual(resp.json["score"], 66.67)
        resp = client.request("PUT", url, {"qid": q0, "selected": ["A"]})
        self.assert_error(resp, 409, "exam_submitted")
        resp = client.request("POST", "/api/exams/%s/abandon" % exam["id"], {})
        self.assert_error(resp, 409, "exam_submitted")
        records = self.db_rows(
            "SELECT qid, mode, selected, is_correct, attempt_id FROM answer_records ORDER BY qid"
        )
        self.assertEqual(len(records), 3)
        self.assertEqual({r["mode"] for r in records}, {"exam"})
        for r in records:
            self.assertEqual(r["attempt_id"], "exam:%s:%s" % (exam["id"], r["qid"]))

        # Active is now null; bootstrap.active_exam null.
        resp = client.request("GET", "/api/exams/active")
        self.assertEqual(resp.status, 200)
        self.assertIsNone(resp.json["exam"])
        boot = client.request("GET", "/api/bootstrap").json
        self.assertIsNone(boot["active_exam"])

        # History list.
        resp = client.request("GET", "/api/exams")
        self.assertEqual(resp.status, 200, resp.text)
        items = resp.json["items"]
        self.assertEqual([it["id"] for it in items], [exam["id"]])
        item = items[0]
        self.assertEqual(item["status"], "submitted")
        self.assertEqual(item["score"], 66.67)
        self.assertEqual(item["score_display"], "66.67")
        self.assertEqual(item["score_scale"], 100)
        self.assertEqual(item["question_count"], 3)
        self.assertEqual(item["correct_count"], 2)
        self.assertEqual(item["wrong_count"], 1)
        self.assertEqual(item["unanswered_count"], 1)
        self.assertEqual(item["submit_reason"], "manual")
        self.assertEqual(item["chapter_codes"], ["intro"])
        self.assertEqual(item["submitted_at"], submitted["submitted_at"])
        self.assertEqual(item["elapsed_seconds"], submitted["elapsed_seconds"])
        self.assertEqual(item["title"], exam["title"])
        resp = client.request("GET", "/api/exams?limit=1")
        self.assertEqual(resp.status, 200)
        self.assertEqual(len(resp.json["items"]), 1)
        for bad in ("0", "101", "abc", "-1", "1.5"):
            resp = client.request("GET", "/api/exams?limit=%s" % bad)
            self.assert_error(resp, 400, "invalid_limit")

        # Wrong book: the unanswered question (only) is an exam wrong item.
        wb = self.get_wb(client)
        self.assertEqual(wb["count"], 1)
        self.assertEqual(wb["counts"], {
            "exam": 1, "practice": 0, "mastered": 0, "active": 1, "all": 1, "both": 0,
        })
        self.assertEqual([it["id"] for it in wb["items"]], [q2])
        self.assertEqual([it["id"] for it in wb["categories"]["exam"]], [q2])
        self.assertEqual(wb["categories"]["practice"], [])
        self.assertEqual(wb["categories"]["mastered"], [])
        witem = wb["items"][0]
        self.assertEqual(witem["selected"], [])
        self.assertEqual(witem["answer_keys"], ["A"])
        self.assertIs(witem["in_exam_wrong"], True)
        self.assertIs(witem["in_practice_wrong"], False)
        self.assertEqual(witem["exam_wrong_count"], 1)
        self.assertEqual(witem["practice_wrong_count"], 0)
        self.assertEqual(witem["wrong_count"], 1)
        self.assertEqual(witem["status"], "active")

        boot = client.request("GET", "/api/bootstrap").json
        self.assertEqual(boot["wrong_count"], 1)
        self.assertEqual(boot["wrong_counts"], wb["counts"])
        catalog = {it["id"]: it for it in client.request("GET", "/api/catalog").json["items"]}
        self.assertIs(catalog[q2]["in_wrong_book"], True)
        self.assertIs(catalog[q0]["in_wrong_book"], False)
        self.assertIs(catalog[q2]["last_correct"], False)
        self.assertEqual(catalog[q2]["attempts"], 1)
        detail = client.request("GET", "/api/questions/%s" % q2).json
        self.assertIs(detail["stats"]["in_wrong_book"], True)
        self.assertEqual(detail["stats"]["wrong_state"]["status"], "active")
        self.assertIs(detail["stats"]["wrong_state"]["in_exam_wrong"], True)
        self.assertIs(detail["stats"]["wrong_state"]["in_practice_wrong"], False)

        # answer_records(mode='exam') and question_stats agree.
        for qid in qids:
            recs = self.db_rows(
                "SELECT is_correct, selected FROM answer_records WHERE qid = ?", (qid,)
            )
            st = self.db_rows("SELECT * FROM question_stats WHERE qid = ?", (qid,))[0]
            self.assertEqual(st["attempts"], len(recs))
            self.assertEqual(
                st["correct_count"], sum(r["is_correct"] for r in recs), qid
            )
            self.assertEqual(
                st["wrong_count"], sum(1 - r["is_correct"] for r in recs), qid
            )
            self.assertEqual(st["last_selected"], recs[-1]["selected"], qid)

    def test_exam_timeout_expired_abandon_http(self):
        client = self.logged_in_client()
        # --- Expired active exam is finalized by GET /active ---
        e1 = self.create_exam_ok(client, chapters=["ch3"], duration_minutes=5,
                                 question_count=1, single_ratio=100, multi_ratio=0)
        q1 = e1["questions"][0]["id"]
        self.assertEqual(ANSWER_BY_QID[q1], ["D"])
        resp = client.request("PUT", "/api/exams/%s/answers" % e1["id"],
                              {"qid": q1, "selected": ["A"]})
        self.assertEqual(resp.status, 200, resp.text)
        self.db_execute("UPDATE exams SET deadline_at = ? WHERE id = ?",
                        (int(time.time()) - 10, e1["id"]))
        # bootstrap reports the expired active exam without finalizing it.
        boot = client.request("GET", "/api/bootstrap").json
        self.assertIsNotNone(boot["active_exam"])
        self.assertEqual(boot["active_exam"]["id"], e1["id"])
        self.assertIs(boot["active_exam"]["expired"], True)
        self.assertEqual(boot["active_exam"]["remaining_seconds"], 0)
        self.assertEqual(boot["active_exam"]["answered_count"], 1)

        resp = client.request("GET", "/api/exams/active")
        self.assertEqual(resp.status, 200, resp.text)
        self.assertEqual(resp.json, {"exam": None, "finalized_exam_id": e1["id"]})
        detail = client.request("GET", "/api/exams/%s" % e1["id"]).json
        self.assertEqual(detail["status"], "submitted")
        self.assertEqual(detail["submit_reason"], "timeout")
        self.assertGreaterEqual(detail["submitted_at"], detail["deadline_at"])
        self.assertEqual(detail["score"], 0.0)
        self.assertEqual(detail["score_display"], "0.00")
        self.assertEqual(detail["answered_count"], 1)
        self.assertEqual(detail["unanswered_count"], 0)
        self.assertEqual(detail["wrong_count"], 1)
        self.assertEqual(detail["questions"][0]["selected"], ["A"])
        self.assertEqual(detail["questions"][0]["result"], "wrong")
        self.assertEqual(detail["questions"][0]["answer_keys"], ["D"])

        # --- Expired exam: PUT answers -> 409 exam_expired, auto-submits ---
        e2 = self.create_exam_ok(client, chapters=["ch3"], duration_minutes=5,
                                 question_count=1, single_ratio=100, multi_ratio=0)
        q2 = e2["questions"][0]["id"]
        self.db_execute("UPDATE exams SET deadline_at = ? WHERE id = ?",
                        (int(time.time()) - 5, e2["id"]))
        resp = client.request("PUT", "/api/exams/%s/answers" % e2["id"],
                              {"qid": q2, "selected": ["D"]})
        self.assert_error(resp, 409, "exam_expired")
        self.assertEqual(resp.json["error"]["message"], "考试时间已到，已自动交卷")
        detail = client.request("GET", "/api/exams/%s" % e2["id"]).json
        self.assertEqual(detail["status"], "submitted")
        self.assertEqual(detail["submit_reason"], "timeout")
        self.assertEqual(detail["unanswered_count"], 1)
        self.assertEqual(detail["wrong_count"], 1)
        wb = self.get_wb(client)
        wmap = {it["id"]: it for it in wb["items"]}
        self.assertIn(q2, wmap)
        self.assertEqual(wmap[q2]["selected"], [])
        self.assertEqual(wmap[q2]["status"], "active")

        # --- Expired exam: abandon -> 409 exam_expired, auto-submits ---
        e3 = self.create_exam_ok(client, chapters=["ch3"], duration_minutes=5,
                                 question_count=1, single_ratio=0, multi_ratio=100)
        self.db_execute("UPDATE exams SET deadline_at = ? WHERE id = ?",
                        (int(time.time()) - 5, e3["id"]))
        resp = client.request("POST", "/api/exams/%s/abandon" % e3["id"], {})
        self.assert_error(resp, 409, "exam_expired")
        detail = client.request("GET", "/api/exams/%s" % e3["id"]).json
        self.assertEqual(detail["status"], "submitted")
        self.assertEqual(detail["submit_reason"], "timeout")
        self.assertEqual(detail["unanswered_count"], 1)
        self.assertEqual(detail["score"], 0.0)
        self.assertEqual(detail["score_display"], "0.00")

        # --- Abandon an in-progress exam: zero side effects ---
        before_records = self.db_rows("SELECT COUNT(*) AS n FROM answer_records")[0]["n"]
        before_stats = self.db_rows("SELECT * FROM question_stats ORDER BY qid")
        before_wrong = self.db_rows("SELECT * FROM wrong_items ORDER BY qid")
        e4 = self.create_exam_ok(client, chapters=["intro"], duration_minutes=5,
                                 question_count=1, single_ratio=100, multi_ratio=0)
        q4 = e4["questions"][0]["id"]
        resp = client.request("PUT", "/api/exams/%s/answers" % e4["id"],
                              {"qid": q4, "selected": ["B"]})
        self.assertEqual(resp.status, 200)
        resp = client.request("POST", "/api/exams/%s/abandon" % e4["id"], {})
        self.assertEqual(resp.status, 200, resp.text)
        self.assertEqual(resp.json, {"ok": True, "abandoned_id": e4["id"]})
        self.assert_error(client.request("GET", "/api/exams/%s" % e4["id"]), 404, "not_found")
        self.assert_error(client.request("POST", "/api/exams/%s/abandon" % e4["id"], {}),
                          404, "not_found")
        self.assertIsNone(client.request("GET", "/api/exams/active").json.get("exam"))
        self.assertEqual(self.db_rows("SELECT COUNT(*) AS n FROM exams WHERE id = ?", (e4["id"],))[0]["n"], 0)
        self.assertEqual(self.db_rows("SELECT COUNT(*) AS n FROM exam_questions WHERE exam_id = ?", (e4["id"],))[0]["n"], 0)
        self.assertEqual(self.db_rows("SELECT COUNT(*) AS n FROM exam_answers WHERE exam_id = ?", (e4["id"],))[0]["n"], 0)
        self.assertEqual(
            self.db_rows("SELECT COUNT(*) AS n FROM answer_records")[0]["n"], before_records
        )
        self.assertEqual(self.db_rows("SELECT * FROM question_stats ORDER BY qid"), before_stats)
        self.assertEqual(self.db_rows("SELECT * FROM wrong_items ORDER BY qid"), before_wrong)

        # Unknown exam -> 404 across endpoints.
        fake = "e_000000000000"
        self.assert_error(client.request("GET", "/api/exams/%s" % fake), 404, "not_found")
        self.assert_error(client.request("POST", "/api/exams/%s/submit" % fake, {}), 404, "not_found")
        self.assert_error(client.request("POST", "/api/exams/%s/abandon" % fake, {}), 404, "not_found")
        self.assert_error(client.request("PUT", "/api/exams/%s/answers" % fake,
                                         {"qid": q4, "selected": ["A"]}), 404, "not_found")

        # History excludes abandoned exams and has 3 submitted entries.
        items = client.request("GET", "/api/exams?limit=20").json["items"]
        self.assertEqual({it["id"] for it in items}, {e1["id"], e2["id"], e3["id"]})
        submitted_ats = [it["submitted_at"] for it in items]
        self.assertEqual(submitted_ats, sorted(submitted_ats, reverse=True))

    def test_exam_both_sources_and_reactivation_http(self):
        client = self.logged_in_client()
        qid = BANK_IDS["ch3_single"][0]  # single, answer D
        # 1) Practice wrong via sequential.
        resp = self.answer(client, qid, ["A"], mode="sequential")
        self.assertEqual(resp.status, 200, resp.text)
        self.assertIs(resp.json["wrong_book"], True)
        self.assertIs(resp.json["wrong_state"]["in_practice_wrong"], True)
        wb = self.get_wb(client)
        self.assertEqual(wb["counts"], {
            "exam": 0, "practice": 1, "mastered": 0, "active": 1, "all": 1, "both": 0,
        })

        # 2) Exam wrong on the same question -> both sources, de-duplicated.
        exam = self.create_exam_ok(client, chapters=["ch3"], duration_minutes=5,
                                   question_count=1, single_ratio=100, multi_ratio=0)
        self.assertEqual(exam["questions"][0]["id"], qid)
        resp = client.request("PUT", "/api/exams/%s/answers" % exam["id"],
                              {"qid": qid, "selected": ["A"]})
        self.assertEqual(resp.status, 200)
        resp = client.request("POST", "/api/exams/%s/submit" % exam["id"], {})
        self.assertEqual(resp.status, 200, resp.text)

        wb = self.get_wb(client)
        self.assertEqual(wb["count"], 1)
        self.assertEqual(len(wb["items"]), 1)
        self.assertEqual(wb["counts"], {
            "exam": 1, "practice": 1, "mastered": 0, "active": 1, "all": 1, "both": 1,
        })
        item = wb["items"][0]
        self.assertEqual(item["id"], qid)
        self.assertIs(item["in_exam_wrong"], True)
        self.assertIs(item["in_practice_wrong"], True)
        self.assertEqual(item["exam_wrong_count"], 1)
        self.assertEqual(item["practice_wrong_count"], 1)
        self.assertEqual(item["wrong_count"], 2)
        self.assertEqual(item["selected"], ["A"])
        self.assertEqual(item["answer_keys"], ["D"])
        self.assertEqual([it["id"] for it in wb["categories"]["exam"]], [qid])
        self.assertEqual([it["id"] for it in wb["categories"]["practice"]], [qid])
        self.assertEqual(wb["categories"]["mastered"], [])
        # Redo queue: same qid appears once regardless of scope.
        for scope in ("all", "exam", "practice"):
            q = self.redo_queue(client, {"scope": scope, "limit": 20}).json
            self.assertEqual(q["queue"], [qid], scope)
            self.assertEqual(q["eligible_count"], 1, scope)

        # 3) Three review-corrects master it; source flags remain on the item.
        for streak in (1, 2, 3):
            resp = self.answer(client, qid, ["D"], mode="review")
            self.assertEqual(resp.status, 200, resp.text)
            self.assertEqual(resp.json["wrong_state"]["correct_streak"], streak)
            if streak == 3:
                self.assertIs(resp.json["wrong_state"]["auto_mastered_now"], True)
                self.assertIs(resp.json["wrong_book"], False)
        wb = self.get_wb(client)
        self.assertEqual(wb["count"], 0)
        self.assertEqual(wb["items"], [])
        self.assertEqual(wb["categories"]["exam"], [])
        self.assertEqual(wb["categories"]["practice"], [])
        self.assertEqual(wb["counts"], {
            "exam": 0, "practice": 0, "mastered": 1, "active": 0, "all": 1, "both": 0,
        })
        mastered = wb["categories"]["mastered"][0]
        self.assertEqual(mastered["status"], "mastered")
        self.assertEqual(mastered["mastered_by"], "auto")
        self.assertIs(mastered["in_exam_wrong"], True)
        self.assertIs(mastered["in_practice_wrong"], True)
        boot = client.request("GET", "/api/bootstrap").json
        self.assertEqual(boot["wrong_count"], 0)
        self.assertEqual(boot["wrong_counts"], wb["counts"])
        q = self.redo_queue(client, {"scope": "all", "limit": 20}).json
        self.assertIsNone(q["round_id"])
        self.assertEqual(q["queue"], [])

        # 4) A later exam wrong re-activates the mastered item.
        exam2 = self.create_exam_ok(client, chapters=["ch3"], duration_minutes=5,
                                    question_count=1, single_ratio=100, multi_ratio=0)
        resp = client.request("PUT", "/api/exams/%s/answers" % exam2["id"],
                              {"qid": qid, "selected": ["A"]})
        self.assertEqual(resp.status, 200)
        resp = client.request("POST", "/api/exams/%s/submit" % exam2["id"], {})
        self.assertEqual(resp.status, 200, resp.text)
        wb = self.get_wb(client)
        self.assertEqual(wb["count"], 1)
        self.assertEqual(wb["counts"], {
            "exam": 1, "practice": 1, "mastered": 0, "active": 1, "all": 1, "both": 1,
        })
        item = wb["items"][0]
        self.assertEqual(item["status"], "active")
        self.assertIsNone(item["mastered_at"])
        self.assertIsNone(item["mastered_by"])
        self.assertEqual(item["correct_streak"], 0)
        self.assertEqual(item["mastery_stage"], 0)
        self.assertEqual(item["exam_wrong_count"], 2)
        self.assertEqual(item["wrong_count"], 3)
        self.assertEqual(item["selected"], ["A"])

        # 5) Manual mastery, then a wrong review answer re-activates it.
        resp = client.request("POST", "/api/wrong-book/master", {"qid": qid})
        self.assertEqual(resp.status, 200, resp.text)
        self.assertEqual(resp.json["item"]["mastered_by"], "manual")
        resp = self.answer(client, qid, ["A"], mode="review")
        self.assertEqual(resp.status, 200, resp.text)
        self.assertIs(resp.json["wrong_book"], True)
        ws = resp.json["wrong_state"]
        self.assertEqual(ws["status"], "active")
        self.assertEqual(ws["mastered_by"], None)
        self.assertEqual(ws["correct_streak"], 0)
        self.assertEqual(ws["mastery_stage"], 0)
        self.assertEqual(ws["lapse_count"], 1)
        wb = self.get_wb(client)
        self.assertEqual(wb["items"][0]["status"], "active")

    def test_exam_restart_persistence_http(self):
        client = self.logged_in_client()
        e1 = self.create_exam_ok(client, chapters=["ch3"], duration_minutes=10,
                                 question_count=1, single_ratio=100, multi_ratio=0)
        q1 = e1["questions"][0]["id"]
        client.request("PUT", "/api/exams/%s/answers" % e1["id"],
                       {"qid": q1, "selected": ["A"]})
        submitted = client.request("POST", "/api/exams/%s/submit" % e1["id"], {}).json
        self.assertEqual(submitted["status"], "submitted")

        e2 = self.create_exam_ok(client, chapters=["ch3"], duration_minutes=10,
                                 question_count=1, single_ratio=0, multi_ratio=100)
        q2 = e2["questions"][0]["id"]
        resp = client.request("PUT", "/api/exams/%s/answers" % e2["id"],
                              {"qid": q2, "selected": ["B", "a"]})
        self.assertEqual(resp.status, 200, resp.text)
        self.assertEqual(resp.json["selected"], ["A", "B"])

        boot_before = client.request("GET", "/api/bootstrap").json
        wb_before = self.get_wb(client)
        active_before = client.request("GET", "/api/exams/active").json["exam"]
        history_before = client.request("GET", "/api/exams").json

        self.restart()
        client.set_base_url(self.srv.base_url)

        # Old cookie still works; bootstrap sees the in-progress exam.
        boot_after = client.request("GET", "/api/bootstrap")
        self.assertEqual(boot_after.status, 200, boot_after.text)
        after = boot_after.json
        for key in ("bank", "progress", "wrong_count", "wrong_counts", "attempt_total"):
            self.assertEqual(after[key], boot_before[key], key)
        self.assertIsNotNone(after["active_exam"])
        self.assertEqual(after["active_exam"]["id"], e2["id"])
        self.assertEqual(after["active_exam"]["answered_count"], 1)
        self.assertIs(after["active_exam"]["expired"], False)

        active_after = client.request("GET", "/api/exams/active").json["exam"]
        for key in ("id", "title", "status", "config", "started_at", "deadline_at",
                    "duration_sec", "question_count", "answered_count"):
            self.assertEqual(active_after[key], active_before[key], key)
        self.assertLessEqual(active_after["remaining_seconds"],
                             active_before["remaining_seconds"])
        self.assertEqual(active_after["questions"][0]["selected"], ["A", "B"])
        self.assert_no_leak(active_after, "active after restart")

        # Submitted exam detail + history preserved.
        detail_after = client.request("GET", "/api/exams/%s" % e1["id"]).json
        a = dict(detail_after)
        b = dict(submitted)
        a.pop("server_time")
        b.pop("server_time")
        self.assertEqual(a, b)
        history_after = client.request("GET", "/api/exams").json
        self.assertEqual(history_after, history_before)

        # Wrong-book (exam category) preserved.
        wb_after = self.get_wb(client)
        self.assertEqual(wb_after["counts"], wb_before["counts"])
        self.assertEqual([it["id"] for it in wb_after["items"]],
                         [it["id"] for it in wb_before["items"]])
        self.assertEqual([it["id"] for it in wb_after["categories"]["exam"]],
                         [it["id"] for it in wb_before["categories"]["exam"]])
        item_after = wb_after["items"][0]
        item_before = wb_before["items"][0]
        for key in ("id", "selected", "answer_keys", "wrong_count",
                    "exam_wrong_count", "in_exam_wrong", "in_practice_wrong", "status"):
            self.assertEqual(item_after[key], item_before[key], key)

        # The in-progress exam can still be answered and submitted after restart.
        resp = client.request("PUT", "/api/exams/%s/answers" % e2["id"],
                              {"qid": q2, "selected": ["A", "B", "C", "D"]})
        self.assertEqual(resp.status, 200, resp.text)
        self.assertEqual(resp.json["selected"], ["A", "B", "C", "D"])
        resp = client.request("POST", "/api/exams/%s/submit" % e2["id"], {})
        self.assertEqual(resp.status, 200, resp.text)
        self.assertEqual(resp.json["score"], 100.0)
        self.assertEqual(resp.json["score_display"], "100.00")


class WrongBookHttpTests(BankHttpCase):
    def test_sequential_flow_shape_and_detail(self):
        client = self.logged_in_client()
        empty = self.get_wb(client)
        self.assertEqual(empty, {
            "count": 0,
            "counts": ZERO_COUNTS,
            "items": [],
            "categories": {"exam": [], "practice": [], "mastered": []},
        })

        qid = BANK_IDS["intro_single"][0]
        resp = self.answer(client, qid, ["B"], mode="sequential")
        self.assertEqual(resp.status, 200, resp.text)
        data = resp.json
        self.assertIs(data["is_correct"], False)
        self.assertIs(data["wrong_book"], True)
        self.assertIs(data["in_wrong_book"], True)
        self.assertIs(data["idempotent"], False)
        self.assertEqual(data["attempts"], 1)
        self.assertEqual(data["selected"], ["B"])
        self.assertEqual(data["answer_keys"], ["A"])
        self.assertEqual(data["correct_count"], 0)
        self.assertEqual(data["wrong_count"], 1)
        ws = data["wrong_state"]
        self.assertEqual(ws["status"], "active")
        self.assertIs(ws["in_practice_wrong"], True)
        self.assertIs(ws["in_exam_wrong"], False)
        self.assertIs(ws["mastered"], False)
        self.assertIsNone(ws["mastered_by"])
        self.assertEqual(ws["correct_streak"], 0)
        self.assertEqual(ws["required_streak"], 3)
        self.assertEqual(ws["mastery_stage"], 0)
        self.assertEqual(ws["review_count"], 0)
        self.assertEqual(ws["lapse_count"], 0)
        self.assertIsInstance(ws["due_at"], int)
        self.assertIsNone(ws["last_review_at"])
        self.assertIs(ws["auto_mastered_now"], False)
        self.assertIs(ws["mastered_now"], False)
        self.assertIs(ws["streak_counted"], False)
        self.assertIs(ws["round_first"], False)

        wb = self.get_wb(client)
        self.assertEqual(wb["count"], 1)
        self.assertEqual(wb["counts"], {
            "exam": 0, "practice": 1, "mastered": 0, "active": 1, "all": 1, "both": 0,
        })
        self.assertEqual([it["id"] for it in wb["items"]], [qid])
        self.assertEqual([it["id"] for it in wb["categories"]["practice"]], [qid])
        self.assertEqual(wb["categories"]["exam"], [])
        self.assertEqual(wb["categories"]["mastered"], [])
        item = wb["items"][0]
        self.assertEqual(item["stem"], "绪论单选1")
        self.assertEqual(item["chapter_code"], "intro")
        self.assertEqual(item["chapter_title"], "绪论")
        self.assertEqual(item["section_order"], 0)
        self.assertEqual(item["number"], 1)
        self.assertEqual(item["type"], "single")
        self.assertEqual(item["global_order"], 0)
        self.assertEqual(item["selected"], ["B"])
        self.assertEqual(item["answer_keys"], ["A"])
        self.assertEqual(item["attempts"], 1)
        self.assertEqual(item["stats"], {"attempts": 1, "correct_count": 0, "wrong_count": 1})
        self.assertEqual(item["wrong_count"], 1)
        self.assertEqual(item["practice_wrong_count"], 1)
        self.assertEqual(item["exam_wrong_count"], 0)
        self.assertIs(item["in_practice_wrong"], True)
        self.assertIs(item["in_exam_wrong"], False)
        self.assertEqual(item["status"], "active")
        self.assertEqual(item["correct_streak"], 0)
        self.assertEqual(item["required_streak"], 3)
        self.assertEqual(item["mastery_stage"], 0)
        self.assertEqual(item["review_count"], 0)
        self.assertEqual(item["lapse_count"], 0)
        self.assertIsNone(item["last_review_at"])
        self.assertIsInstance(item["due_at"], int)
        self.assertIsNone(item["mastered_at"])
        self.assertIsNone(item["mastered_by"])
        self.assertEqual(item["risk"], 1.0)
        self.assertEqual(item["risk_percent"], 100)
        self.assertIs(item["forgetting"], True)
        self.assertIs(item["error_prone"], False)
        self.assertEqual(item["tags"], ["可能遗忘"])
        self.assertIsInstance(item["added_at"], int)
        self.assertIsInstance(item["last_wrong_at"], int)

        # Sequential correct: does NOT remove the item; does not touch wrong state.
        resp = self.answer(client, qid, ["A"], mode="sequential")
        self.assertEqual(resp.status, 200, resp.text)
        data = resp.json
        self.assertIs(data["is_correct"], True)
        self.assertIs(data["wrong_book"], True)
        self.assertEqual(data["attempts"], 2)
        self.assertEqual(data["wrong_state"]["status"], "active")
        self.assertEqual(data["wrong_state"]["correct_streak"], 0)
        self.assertEqual(data["wrong_state"]["in_practice_wrong"], True)
        wb = self.get_wb(client)
        self.assertEqual(wb["count"], 1)
        item2 = wb["items"][0]
        self.assertEqual(item2["wrong_count"], 1)
        self.assertEqual(item2["practice_wrong_count"], 1)
        self.assertEqual(item2["selected"], ["B"])
        self.assertEqual(item2["added_at"], item["added_at"])
        self.assertEqual(item2["last_wrong_at"], item["last_wrong_at"])
        self.assertEqual(item2["stats"], {"attempts": 2, "correct_count": 1, "wrong_count": 1})
        # stats.wrong_count / attempts = 1/2 >= 0.5 -> error_prone now true.
        self.assertIs(item2["error_prone"], True)
        self.assertIn("易错", item2["tags"])
        self.assertIn("可能遗忘", item2["tags"])

        # Wrong again increments counters.
        resp = self.answer(client, qid, ["B"], mode="sequential")
        self.assertEqual(resp.status, 200, resp.text)
        self.assertEqual(resp.json["attempts"], 3)
        self.assertEqual(resp.json["correct_count"], 1)
        self.assertEqual(resp.json["wrong_count"], 2)
        wb = self.get_wb(client)
        item3 = wb["items"][0]
        self.assertEqual(item3["wrong_count"], 2)
        self.assertEqual(item3["practice_wrong_count"], 2)
        self.assertEqual(item3["attempts"], 3)
        self.assertEqual(item3["stats"], {"attempts": 3, "correct_count": 1, "wrong_count": 2})
        self.assertEqual(item3["selected"], ["B"])

        # Ordering by global_order across chapters.
        qid2 = BANK_IDS["intro_single"][1]
        qid3 = BANK_IDS["ch1_single"][0]
        self.assertEqual(self.answer(client, qid2, ["B"]).status, 200)
        self.assertEqual(self.answer(client, qid3, ["A"]).status, 200)
        wb = self.get_wb(client)
        self.assertEqual([it["id"] for it in wb["items"]], [qid, qid2, qid3])
        self.assertEqual([it["id"] for it in wb["categories"]["practice"]],
                         [qid, qid2, qid3])
        self.assertEqual(wb["count"], 3)
        self.assertEqual(wb["counts"], {
            "exam": 0, "practice": 3, "mastered": 0, "active": 3, "all": 3, "both": 0,
        })

        # Catalog + detail.
        catalog = {it["id"]: it for it in client.request("GET", "/api/catalog").json["items"]}
        self.assertIs(catalog[qid]["in_wrong_book"], True)
        self.assertEqual(catalog[qid]["attempts"], 3)
        self.assertIs(catalog[qid]["last_correct"], False)
        detail = client.request("GET", "/api/questions/%s" % qid).json
        self.assertEqual(detail["stats"]["attempts"], 3)
        self.assertEqual(detail["stats"]["correct_count"], 1)
        self.assertEqual(detail["stats"]["wrong_count"], 2)
        self.assertIs(detail["stats"]["in_wrong_book"], True)
        self.assertEqual(detail["stats"]["wrong_state"], {
            "status": "active",
            "in_exam_wrong": False,
            "in_practice_wrong": True,
            "correct_streak": 0,
            "required_streak": 3,
            "mastery_stage": 0,
            "lapse_count": 0,
            "mastered_at": None,
            "mastered_by": None,
        })

        boot = client.request("GET", "/api/bootstrap").json
        self.assertEqual(boot["wrong_count"], 3)
        self.assertEqual(boot["wrong_counts"], wb["counts"])
        self.assertIsNone(boot["active_exam"])

    def test_review_streak_lapse_and_auto_mastery_no_round(self):
        client = self.logged_in_client()
        qid = BANK_IDS["ch1_multi"][0]  # answer AC
        wrong = ["A"]  # partial subset -> wrong
        right = ["A", "C"]

        resp = self.answer(client, qid, wrong, mode="sequential")
        self.assertEqual(resp.status, 200, resp.text)
        self.assertEqual(resp.json["wrong_state"]["lapse_count"], 0)

        resp = self.answer(client, qid, right, mode="review")
        self.assertEqual(resp.status, 200, resp.text)
        ws = resp.json["wrong_state"]
        self.assertIs(resp.json["is_correct"], True)
        self.assertIs(resp.json["wrong_book"], True)
        self.assertEqual(ws["correct_streak"], 1)
        self.assertEqual(ws["mastery_stage"], 1)
        self.assertEqual(ws["review_count"], 1)
        self.assertIs(ws["streak_counted"], True)
        self.assertIs(ws["round_first"], True)
        self.assertIs(ws["auto_mastered_now"], False)
        self.assertIs(ws["mastered_now"], False)
        self.assertEqual(ws["due_at"], ws["last_review_at"] + 20 * 60)
        self.assertEqual(resp.json["attempts"], 2)

        resp = self.answer(client, qid, ["C", "A"], mode="review")
        self.assertEqual(resp.status, 200, resp.text)
        ws = resp.json["wrong_state"]
        self.assertIs(resp.json["is_correct"], True)
        self.assertEqual(ws["correct_streak"], 2)
        self.assertEqual(ws["mastery_stage"], 2)
        self.assertEqual(ws["review_count"], 2)
        self.assertIs(ws["auto_mastered_now"], False)
        self.assertEqual(ws["due_at"], ws["last_review_at"] + 12 * 3600)
        self.assertIs(resp.json["wrong_book"], True)

        # A wrong review answer resets the streak and increments lapse/wrong.
        resp = self.answer(client, qid, wrong, mode="review")
        self.assertEqual(resp.status, 200, resp.text)
        ws = resp.json["wrong_state"]
        self.assertIs(resp.json["is_correct"], False)
        self.assertIs(resp.json["wrong_book"], True)
        self.assertEqual(ws["status"], "active")
        self.assertEqual(ws["correct_streak"], 0)
        self.assertEqual(ws["mastery_stage"], 0)
        self.assertEqual(ws["lapse_count"], 1)
        self.assertEqual(ws["review_count"], 2)
        self.assertIs(ws["streak_counted"], False)
        self.assertIs(ws["round_first"], True)
        self.assertEqual(ws["due_at"], ws["last_review_at"])
        wb = self.get_wb(client)
        item = wb["items"][0]
        self.assertEqual(item["wrong_count"], 2)
        self.assertEqual(item["practice_wrong_count"], 2)
        self.assertEqual(item["selected"], ["A"])
        self.assertEqual(item["correct_streak"], 0)

        # Three consecutive review-corrects -> auto mastered.
        for streak in (1, 2, 3):
            resp = self.answer(client, qid, right, mode="review")
            self.assertEqual(resp.status, 200, resp.text)
            ws = resp.json["wrong_state"]
            self.assertIs(resp.json["is_correct"], True)
            self.assertEqual(ws["correct_streak"], streak)
            self.assertEqual(ws["mastery_stage"], streak)
            self.assertEqual(ws["review_count"], 2 + streak)
            self.assertIs(ws["auto_mastered_now"], streak == 3)
            self.assertEqual(resp.json["wrong_book"], streak < 3)
        self.assertEqual(resp.json["attempts"], 7)
        ws = resp.json["wrong_state"]
        self.assertEqual(ws["status"], "mastered")
        self.assertEqual(ws["mastered_by"], "auto")
        self.assertIs(ws["mastered"], True)
        self.assertIs(ws["mastered_now"], True)
        self.assertIs(ws["streak_counted"], True)
        self.assertIsNone(ws["due_at"])

        wb = self.get_wb(client)
        self.assertEqual(wb["count"], 0)
        self.assertEqual(wb["items"], [])
        self.assertEqual(wb["counts"], {
            "exam": 0, "practice": 0, "mastered": 1, "active": 0, "all": 1, "both": 0,
        })
        self.assertEqual(wb["categories"]["exam"], [])
        self.assertEqual(wb["categories"]["practice"], [])
        mastered = wb["categories"]["mastered"][0]
        self.assertEqual(mastered["status"], "mastered")
        self.assertEqual(mastered["mastered_by"], "auto")
        self.assertIsInstance(mastered["mastered_at"], int)
        self.assertEqual(mastered["correct_streak"], 3)
        self.assertEqual(mastered["review_count"], 5)
        self.assertIsNone(mastered["due_at"])
        self.assertEqual(mastered["risk"], 0)
        self.assertEqual(mastered["risk_percent"], 0)
        self.assertIs(mastered["forgetting"], False)
        self.assertEqual(mastered["tags"], [])
        self.assertIs(mastered["error_prone"], True)
        self.assertEqual(mastered["stats"]["attempts"], 7)

        # Review-correct on an already mastered item only bumps review_count.
        resp = self.answer(client, qid, right, mode="review")
        self.assertEqual(resp.status, 200, resp.text)
        self.assertIs(resp.json["is_correct"], True)
        self.assertIs(resp.json["wrong_book"], False)
        ws = resp.json["wrong_state"]
        self.assertEqual(ws["status"], "mastered")
        self.assertEqual(ws["mastered_by"], "auto")
        self.assertEqual(ws["correct_streak"], 3)
        self.assertEqual(ws["review_count"], 6)
        self.assertIs(ws["streak_counted"], False)
        self.assertIs(ws["auto_mastered_now"], False)
        self.assertIs(ws["mastered_now"], False)
        self.assertIs(ws["round_first"], True)
        self.assertEqual(resp.json["attempts"], 8)

        # Sequential correct does not touch a mastered item.
        resp = self.answer(client, qid, right, mode="sequential")
        self.assertEqual(resp.status, 200, resp.text)
        self.assertIs(resp.json["wrong_book"], False)
        self.assertEqual(resp.json["wrong_state"]["status"], "mastered")
        self.assertEqual(resp.json["wrong_state"]["correct_streak"], 3)
        self.assertEqual(resp.json["attempts"], 9)

        # A sequential wrong reactivates the mastered item.
        resp = self.answer(client, qid, wrong, mode="sequential")
        self.assertEqual(resp.status, 200, resp.text)
        self.assertIs(resp.json["wrong_book"], True)
        ws = resp.json["wrong_state"]
        self.assertEqual(ws["status"], "active")
        self.assertIsNone(ws["mastered_by"])
        self.assertEqual(ws["correct_streak"], 0)
        self.assertEqual(ws["mastery_stage"], 0)
        self.assertEqual(ws["lapse_count"], 1)
        self.assertEqual(ws["in_practice_wrong"], True)
        wb = self.get_wb(client)
        item = wb["items"][0]
        self.assertEqual(item["practice_wrong_count"], 3)
        self.assertEqual(item["wrong_count"], 3)
        self.assertIsNone(item["mastered_at"])
        self.assertIsNone(item["mastered_by"])
        self.assertEqual(wb["counts"]["mastered"], 0)

    def test_redo_round_rules_and_streak_across_rounds(self):
        client = self.logged_in_client()
        qid1 = BANK_IDS["intro_single"][0]  # A
        qid2 = BANK_IDS["intro_multi"][0]  # AC
        self.assertEqual(self.answer(client, qid1, ["B"]).status, 200)
        self.assertEqual(self.answer(client, qid2, ["A"]).status, 200)

        resp = self.redo_queue(client, {"scope": "all", "limit": 10})
        self.assertEqual(resp.status, 200, resp.text)
        q1 = resp.json
        self.assertRegex(q1["round_id"], ROUND_ID_RE)
        self.assertEqual(q1["scope"], "all")
        self.assertEqual(q1["limit"], 10)
        self.assertEqual(q1["total_active"], 2)
        self.assertEqual(q1["eligible_count"], 2)
        self.assertEqual(q1["selected_count"], 2)
        self.assertEqual(set(q1["queue"]), {qid1, qid2})
        self.assertEqual(q1["queue"], [it["id"] for it in q1["items"]])
        self.assertIsInstance(q1["created_at"], int)
        item_keys = {
            "id", "chapter_code", "section_order", "number", "type", "global_order",
            "risk", "risk_percent", "forgetting", "error_prone", "tags",
            "correct_streak", "required_streak", "weight",
        }
        for it in q1["items"]:
            self.assertFalse(item_keys - set(it), sorted(item_keys - set(it)))
            self.assertEqual(it["required_streak"], 3)
            self.assertGreater(it["weight"], 0)
        round1 = q1["round_id"]

        # First answer in the round: counted.
        resp = self.answer(client, qid1, ["A"], mode="review", round_id=round1)
        self.assertEqual(resp.status, 200, resp.text)
        ws = resp.json["wrong_state"]
        self.assertIs(resp.json["is_correct"], True)
        self.assertIs(ws["round_first"], True)
        self.assertIs(ws["streak_counted"], True)
        self.assertEqual(ws["correct_streak"], 1)
        self.assertEqual(ws["mastery_stage"], 1)
        self.assertEqual(ws["review_count"], 1)
        self.assertEqual(resp.json["attempts"], 2)
        self.assertEqual(ws["due_at"], ws["last_review_at"] + 20 * 60)

        # Same round, same question again ("再做一次"): graded, but no streak.
        resp = self.answer(client, qid1, ["A"], mode="review", round_id=round1)
        self.assertEqual(resp.status, 200, resp.text)
        ws = resp.json["wrong_state"]
        self.assertIs(resp.json["is_correct"], True)
        self.assertIs(ws["round_first"], False)
        self.assertIs(ws["streak_counted"], False)
        self.assertEqual(ws["correct_streak"], 1)
        self.assertEqual(ws["mastery_stage"], 1)
        self.assertEqual(ws["review_count"], 1)
        self.assertIs(ws["auto_mastered_now"], False)
        self.assertIs(ws["mastered_now"], False)
        self.assertIs(resp.json["wrong_book"], True)
        self.assertEqual(resp.json["attempts"], 3)

        # Same round wrong: resets streak, no extra lapse/wrong_count.
        resp = self.answer(client, qid1, ["B"], mode="review", round_id=round1)
        self.assertEqual(resp.status, 200, resp.text)
        ws = resp.json["wrong_state"]
        self.assertIs(resp.json["is_correct"], False)
        self.assertIs(ws["round_first"], False)
        self.assertIs(ws["streak_counted"], False)
        self.assertEqual(ws["status"], "active")
        self.assertEqual(ws["correct_streak"], 0)
        self.assertEqual(ws["mastery_stage"], 0)
        self.assertEqual(ws["lapse_count"], 0)
        self.assertEqual(resp.json["attempts"], 4)
        resp = self.answer(client, qid1, ["B"], mode="review", round_id=round1)
        self.assertEqual(resp.status, 200, resp.text)
        wb = self.get_wb(client)
        wmap = {it["id"]: it for it in wb["items"]}
        self.assertEqual(wmap[qid1]["wrong_count"], 1)
        self.assertEqual(wmap[qid1]["practice_wrong_count"], 1)
        self.assertEqual(wmap[qid1]["lapse_count"], 0)
        self.assertEqual(wmap[qid1]["selected"], ["B"])
        self.assertEqual(wmap[qid1]["review_count"], 1)

        # Across rounds: each new round has its own first-answer credit.
        round2 = self.redo_queue(client, {"scope": "all", "limit": 5}).json["round_id"]
        resp = self.answer(client, qid1, ["A"], mode="review", round_id=round2)
        ws = resp.json["wrong_state"]
        self.assertIs(ws["round_first"], True)
        self.assertIs(ws["streak_counted"], True)
        self.assertEqual(ws["correct_streak"], 1)
        self.assertEqual(ws["review_count"], 2)
        self.assertEqual(ws["lapse_count"], 0)
        # Repeat in round2 -> not counted.
        resp = self.answer(client, qid1, ["A"], mode="review", round_id=round2)
        self.assertEqual(resp.json["wrong_state"]["correct_streak"], 1)
        self.assertIs(resp.json["wrong_state"]["streak_counted"], False)

        round3 = self.redo_queue(client, {"scope": "all", "limit": 5}).json["round_id"]
        resp = self.answer(client, qid1, ["A"], mode="review", round_id=round3)
        self.assertEqual(resp.json["wrong_state"]["correct_streak"], 2)
        self.assertEqual(resp.json["wrong_state"]["review_count"], 3)
        self.assertIs(resp.json["wrong_state"]["auto_mastered_now"], False)

        round4 = self.redo_queue(client, {"scope": "all", "limit": 5}).json["round_id"]
        resp = self.answer(client, qid1, ["A"], mode="review", round_id=round4)
        ws = resp.json["wrong_state"]
        self.assertIs(resp.json["is_correct"], True)
        self.assertEqual(ws["correct_streak"], 3)
        self.assertEqual(ws["mastery_stage"], 3)
        self.assertEqual(ws["review_count"], 4)
        self.assertIs(ws["auto_mastered_now"], True)
        self.assertIs(ws["mastered_now"], True)
        self.assertIs(ws["streak_counted"], True)
        self.assertEqual(ws["status"], "mastered")
        self.assertEqual(ws["mastered_by"], "auto")
        self.assertIsNone(ws["due_at"])
        self.assertIs(resp.json["wrong_book"], False)

        # Mastered item is excluded from the next redo queue.
        q5 = self.redo_queue(client, {"scope": "all", "limit": 5}).json
        self.assertEqual(q5["queue"], [qid2])
        self.assertEqual(q5["eligible_count"], 1)

        # Idempotent replay in a round: no double streak/attempts.
        round_a = self.redo_queue(client, {"scope": "all", "limit": 5}).json["round_id"]
        resp = self.answer(client, qid2, ["A", "C"], mode="review",
                           round_id=round_a, attempt_id="idem-round-attempt")
        self.assertEqual(resp.status, 200, resp.text)
        self.assertIs(resp.json["idempotent"], False)
        self.assertIs(resp.json["wrong_state"]["round_first"], True)
        self.assertEqual(resp.json["wrong_state"]["correct_streak"], 1)
        attempts_after_first = resp.json["attempts"]

        replay = self.answer(client, qid2, ["A", "C"], mode="review",
                             round_id=round_a, attempt_id="idem-round-attempt")
        self.assertEqual(replay.status, 200, replay.text)
        self.assertIs(replay.json["idempotent"], True)
        self.assertEqual(replay.json["attempts"], attempts_after_first)
        self.assertIs(replay.json["wrong_state"]["auto_mastered_now"], False)
        self.assertIs(replay.json["wrong_state"]["round_first"], False)
        self.assertIs(replay.json["wrong_state"]["streak_counted"], False)
        self.assertEqual(replay.json["wrong_state"]["correct_streak"], 1)
        wmap = {it["id"]: it for it in self.get_wb(client)["items"]}
        self.assertEqual(wmap[qid2]["correct_streak"], 1)
        self.assertEqual(wmap[qid2]["review_count"], 1)

        # Another attempt in the same round still does not count.
        again = self.answer(client, qid2, ["A", "C"], mode="review", round_id=round_a)
        self.assertIs(again.json["idempotent"], False)
        self.assertIs(again.json["wrong_state"]["round_first"], False)
        self.assertEqual(again.json["wrong_state"]["correct_streak"], 1)
        self.assertGreater(again.json["attempts"], attempts_after_first)

        # Unknown round -> 404 round_not_found.
        for bad_round in ("r_0000000000000000", "", "not-a-round"):
            resp = self.answer(client, qid2, ["A", "C"], mode="review", round_id=bad_round)
            self.assert_error(resp, 404, "round_not_found")

        # qid not in the round queue -> 400 invalid_question.
        round_b = self.redo_queue(client, {"scope": "all", "limit": 1,
                                           "first_qid": qid2}).json["round_id"]
        resp = self.answer(client, qid1, ["A"], mode="review", round_id=round_b)
        self.assert_error(resp, 400, "invalid_question")

        # round_id is ignored for sequential mode.
        resp = self.answer(client, qid1, ["A"], mode="sequential",
                           round_id="r_0000000000000000")
        self.assertEqual(resp.status, 200, resp.text)
        self.assertIs(resp.json["is_correct"], True)

    def test_manual_master_unmaster_http(self):
        client = self.logged_in_client()
        qid = BANK_IDS["ch1_single"][0]  # answer B
        self.assertEqual(self.answer(client, qid, ["A"]).status, 200)

        resp = client.request("POST", "/api/wrong-book/master", {"qid": qid})
        self.assertEqual(resp.status, 200, resp.text)
        data = resp.json
        self.assertIs(data["ok"], True)
        self.assertEqual(data["qid"], qid)
        item = data["item"]
        self.assertEqual(item["status"], "mastered")
        self.assertEqual(item["mastered_by"], "manual")
        self.assertIsInstance(item["mastered_at"], int)
        self.assertEqual(item["correct_streak"], 0)
        self.assertEqual(item["mastery_stage"], 0)
        self.assertIsNone(item["due_at"])
        self.assertEqual(item["risk"], 0)
        self.assertEqual(item["risk_percent"], 0)
        self.assertIs(item["forgetting"], False)
        self.assertEqual(item["tags"], [])
        self.assertIn("error_prone", item)
        self.assertEqual(data["counts"], {
            "exam": 0, "practice": 0, "mastered": 1, "active": 0, "all": 1, "both": 0,
        })
        mastered_at = item["mastered_at"]

        wb = self.get_wb(client)
        self.assertEqual(wb["count"], 0)
        self.assertEqual(wb["items"], [])
        self.assertEqual(wb["counts"], data["counts"])
        self.assertEqual([it["id"] for it in wb["categories"]["mastered"]], [qid])
        self.assertEqual(wb["categories"]["practice"], [])
        boot = client.request("GET", "/api/bootstrap").json
        self.assertEqual(boot["wrong_count"], 0)
        self.assertEqual(boot["wrong_counts"], data["counts"])
        catalog = {it["id"]: it for it in client.request("GET", "/api/catalog").json["items"]}
        self.assertIs(catalog[qid]["in_wrong_book"], False)
        detail = client.request("GET", "/api/questions/%s" % qid).json
        self.assertIs(detail["stats"]["in_wrong_book"], False)
        self.assertEqual(detail["stats"]["wrong_state"]["status"], "mastered")
        self.assertEqual(detail["stats"]["wrong_state"]["mastered_by"], "manual")
        self.assertIsNone(client.request("GET", "/api/exams/active").json["exam"])
        q = self.redo_queue(client, {"scope": "all", "limit": 20}).json
        self.assertIsNone(q["round_id"])
        self.assertEqual(q["queue"], [])

        # Idempotent re-master keeps mastered_by/mastered_at.
        resp = client.request("POST", "/api/wrong-book/master", {"qid": qid})
        self.assertEqual(resp.status, 200, resp.text)
        self.assertEqual(resp.json["item"]["mastered_by"], "manual")
        self.assertEqual(resp.json["item"]["mastered_at"], mastered_at)

        # Unmaster restores active state with streak cleared and due_at=now.
        before = int(time.time())
        resp = client.request("POST", "/api/wrong-book/unmaster", {"qid": qid})
        after = int(time.time())
        self.assertEqual(resp.status, 200, resp.text)
        data = resp.json
        self.assertIs(data["ok"], True)
        item = data["item"]
        self.assertEqual(item["status"], "active")
        self.assertIsNone(item["mastered_at"])
        self.assertIsNone(item["mastered_by"])
        self.assertEqual(item["correct_streak"], 0)
        self.assertEqual(item["mastery_stage"], 0)
        self.assertIsNone(item["last_review_at"])
        self.assertIsInstance(item["due_at"], int)
        self.assertGreaterEqual(item["due_at"], before - 1)
        self.assertLessEqual(item["due_at"], after + 1)
        self.assertEqual(data["counts"], {
            "exam": 0, "practice": 1, "mastered": 0, "active": 1, "all": 1, "both": 0,
        })
        wb = self.get_wb(client)
        self.assertEqual(wb["count"], 1)
        self.assertEqual([it["id"] for it in wb["items"]], [qid])
        self.assertEqual([it["id"] for it in wb["categories"]["practice"]], [qid])
        self.assertEqual(wb["categories"]["mastered"], [])

        # Idempotent when already active (due_at unchanged).
        due = item["due_at"]
        resp = client.request("POST", "/api/wrong-book/unmaster", {"qid": qid})
        self.assertEqual(resp.status, 200, resp.text)
        self.assertEqual(resp.json["item"]["status"], "active")
        self.assertEqual(resp.json["item"]["due_at"], due)

        # Unknown / non-wrong questions -> 404.
        for target in (BANK_IDS["ch2_single"][0], "0000000000000000"):
            for action in ("master", "unmaster"):
                with self.subTest(action=action, qid=target):
                    resp = client.request("POST", "/api/wrong-book/%s" % action,
                                          {"qid": target})
                    self.assert_error(resp, 404, "not_found")
        for action in ("master", "unmaster"):
            resp = client.request("POST", "/api/wrong-book/%s" % action, {})
            self.assert_error(resp, 404, "not_found")

    def test_redo_queue_http_scopes_first_qid_and_validation(self):
        client = self.logged_in_client()
        p1 = BANK_IDS["intro_single"][0]
        p2 = BANK_IDS["intro_single"][1]
        self.assertEqual(self.answer(client, p1, ["B"]).status, 200)
        self.assertEqual(self.answer(client, p2, ["B"]).status, 200)

        # Exam-only wrong items from ch3 (guaranteed single-question papers).
        e1 = self.create_exam_ok(client, chapters=["ch3"], duration_minutes=5,
                                 question_count=1, single_ratio=100, multi_ratio=0)
        q_e1 = e1["questions"][0]["id"]
        client.request("PUT", "/api/exams/%s/answers" % e1["id"],
                       {"qid": q_e1, "selected": ["A"]})
        self.assertEqual(client.request("POST", "/api/exams/%s/submit" % e1["id"], {}).status, 200)

        e2 = self.create_exam_ok(client, chapters=["ch3"], duration_minutes=5,
                                 question_count=1, single_ratio=0, multi_ratio=100)
        q_e2 = e2["questions"][0]["id"]
        client.request("PUT", "/api/exams/%s/answers" % e2["id"],
                       {"qid": q_e2, "selected": ["A"]})
        self.assertEqual(client.request("POST", "/api/exams/%s/submit" % e2["id"], {}).status, 200)

        # Master p1 so it is excluded from the active pool.
        self.assertEqual(
            client.request("POST", "/api/wrong-book/master", {"qid": p1}).status, 200
        )

        wb = self.get_wb(client)
        self.assertEqual(wb["counts"], {
            "exam": 2, "practice": 1, "mastered": 1, "active": 3, "all": 4, "both": 0,
        })
        self.assertEqual({it["id"] for it in wb["items"]}, {p2, q_e1, q_e2})

        resp = self.redo_queue(client, {"scope": "all", "limit": 0})
        self.assertEqual(resp.status, 200, resp.text)
        q = resp.json
        self.assertEqual(q["scope"], "all")
        self.assertEqual(q["limit"], 0)
        self.assertEqual(q["total_active"], 3)
        self.assertEqual(q["eligible_count"], 3)
        self.assertEqual(q["selected_count"], 3)
        self.assertEqual(set(q["queue"]), {p2, q_e1, q_e2})
        self.assertNotIn(p1, q["queue"])
        self.assertEqual(q["queue"], [it["id"] for it in q["items"]])
        self.assertRegex(q["round_id"], ROUND_ID_RE)
        row = self.db_rows("SELECT * FROM redo_rounds WHERE id = ?", (q["round_id"],))
        self.assertEqual(len(row), 1)
        self.assertEqual(row[0]["scope"], "all")
        self.assertEqual(row[0]["limit_count"], 0)
        self.assertEqual(json.loads(row[0]["qids_json"]), q["queue"])

        q = self.redo_queue(client, {"scope": "exam", "limit": 0}).json
        self.assertEqual(q["eligible_count"], 2)
        self.assertEqual(set(q["queue"]), {q_e1, q_e2})
        q = self.redo_queue(client, {"scope": "practice", "limit": 0}).json
        self.assertEqual(q["eligible_count"], 1)
        self.assertEqual(q["queue"], [p2])

        # Defaults (empty body) -> scope all, limit 20.
        q = self.redo_queue(client, {}).json
        self.assertEqual(q["scope"], "all")
        self.assertEqual(q["limit"], 20)
        self.assertEqual(q["selected_count"], 3)
        self.assertEqual(self.redo_queue(client, {"scope": "all", "limit": 1}).json["selected_count"], 1)
        self.assertEqual(self.redo_queue(client, {"scope": "all", "limit": 2}).json["selected_count"], 2)
        self.assertEqual(self.redo_queue(client, {"scope": "all", "limit": 100}).json["selected_count"], 3)

        # first_qid pinned to head (even a low-weight item).
        q = self.redo_queue(client, {"scope": "all", "limit": 2, "first_qid": p2}).json
        self.assertEqual(q["queue"][0], p2)
        self.assertEqual(len(q["queue"]), 2)
        self.assertEqual(q["items"][0]["id"], p2)
        q = self.redo_queue(client, {"scope": "exam", "limit": 1, "first_qid": q_e2}).json
        self.assertEqual(q["queue"], [q_e2])

        # first_qid must be in the candidate pool.
        for body in (
            {"scope": "all", "limit": 5, "first_qid": p1},  # mastered
            {"scope": "exam", "limit": 5, "first_qid": p2},  # practice-only
            {"scope": "practice", "limit": 5, "first_qid": q_e1},  # exam-only
            {"scope": "all", "limit": 5, "first_qid": "0000000000000000"},
        ):
            with self.subTest(body=body):
                resp = self.redo_queue(client, body)
                self.assert_error(resp, 400, "invalid_first_qid")

        # Invalid scope / limit.
        resp = self.redo_queue(client, {"scope": "bogus", "limit": 20})
        self.assert_error(resp, 400, "invalid_scope")
        resp = self.redo_queue(client, {"scope": 123, "limit": 20})
        self.assert_error(resp, 400, "invalid_scope")
        for bad_limit in (-1, 101, "5", 1.5, True):
            with self.subTest(limit=bad_limit):
                resp = self.redo_queue(client, {"scope": "all", "limit": bad_limit})
                self.assert_error(resp, 400, "invalid_limit")

    def test_redo_queue_empty_pool_http(self):
        client = self.logged_in_client()
        for body in ({}, {"scope": "all", "limit": 0}, {"scope": "exam", "limit": 20},
                     {"scope": "practice", "limit": 20}):
            with self.subTest(body=body):
                resp = self.redo_queue(client, body)
                self.assertEqual(resp.status, 200, resp.text)
                data = resp.json
                self.assertIsNone(data["round_id"])
                self.assertEqual(data["total_active"], 0)
                self.assertEqual(data["eligible_count"], 0)
                self.assertEqual(data["selected_count"], 0)
                self.assertEqual(data["queue"], [])
                self.assertEqual(data["items"], [])
                self.assertIsInstance(data["created_at"], int)
        self.assertEqual(
            self.db_rows("SELECT COUNT(*) AS n FROM redo_rounds")[0]["n"], 0
        )
        resp = self.redo_queue(client, {"scope": "all", "limit": 20,
                                        "first_qid": BANK_IDS["intro_single"][0]})
        self.assert_error(resp, 400, "invalid_first_qid")


# ---------------------------------------------------------------------------
# Frontend static contract (CSP, no innerHTML, routes and UI strings)
# ---------------------------------------------------------------------------

STATIC_DIR = REPO_ROOT / "app" / "static"


class FrontendStaticTests(unittest.TestCase):
    def _read(self, name):
        return (STATIC_DIR / name).read_text(encoding="utf-8")

    def _assert_no_external_urls(self, text, context):
        for raw_url in EXTERNAL_URL_RE.findall(text):
            url = raw_url.rstrip(".,;:")
            if url in ALLOWED_NAMESPACE_URLS:
                continue
            self.fail("%s: external URL referenced: %r" % (context, raw_url))
        lowered = text.lower()
        for marker in (
            "cdnjs.cloudflare.com", "cdn.jsdelivr.net", "unpkg.com",
            "googleapis.com", "gstatic.com",
        ):
            self.assertNotIn(marker, lowered, "%s: CDN marker %s" % (context, marker))

    def test_html_csp_and_assets(self):
        for name in ("index.html", "login.html"):
            html = self._read(name)
            audit = HtmlAudit()
            audit.feed(html)
            audit.close()
            self.assertFalse(audit.issues, "%s: %r" % (name, audit.issues))
            self._assert_no_external_urls(html, name)
            for tag, ref in audit.resource_refs:
                ref = (ref or "").strip()
                self.assertFalse(
                    ref.lower().startswith(("http://", "https://", "//")),
                    "%s: external resource %r" % (name, ref),
                )
                if not ref or ref.startswith(("#", "data:")):
                    continue
                resolved = urllib.parse.urlsplit(urllib.parse.urljoin("/", ref))
                path = resolved.path
                if path.startswith("/assets/"):
                    target = STATIC_DIR / path[len("/assets/"):]
                elif path == "/favicon.ico":
                    continue
                else:
                    target = STATIC_DIR / path.lstrip("/")
                self.assertTrue(
                    target.is_file(),
                    "%s: resource %r maps to missing file %s" % (name, ref, target),
                )
        index = self._read("index.html")
        self.assertRegex(index, r"""<script[^>]+src=["']/?assets/app\.js""")
        self.assertRegex(index, r"""<link[^>]+href=["']/?assets/app\.css""")
        self.assertRegex(index, r"""<link[^>]+href=["']/?assets/favicon\.svg""")

    def test_js_csp_dom_and_external_guards(self):
        for name in ("app.js", "login.js"):
            js = self._read(name)
            for forbidden in (
                "innerHTML", "outerHTML", "insertAdjacentHTML", "document.write",
                "eval(", "new Function(",
            ):
                self.assertNotIn(forbidden, js, "%s uses %s" % (name, forbidden))
            self._assert_no_external_urls(js, name)
            # No inline handler / style assignment through setAttribute.
            self.assertNotRegex(js, r"""setAttribute\(\s*["']on[a-z]+["']""")
            self.assertNotRegex(js, r"""setAttribute\(\s*["']style["']""")
        app_js = self._read("app.js")
        for marker in ("cdnjs", "jsdelivr", "unpkg", "fonts.googleapis",
                       "http://", "https://"):
            self.assertNotIn(marker, app_js, "app.js contains %r" % marker)
        self.assertNotIn("<!--", self._read("index.html") + self._read("login.html"))

    def test_app_js_syntax_with_node(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        for name in ("app.js", "login.js"):
            proc = subprocess.run(
                [node, "--check", str(STATIC_DIR / name)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            self.assertEqual(
                proc.returncode, 0, "%s failed node --check: %s" % (name, proc.stderr)
            )

    def test_css_no_external_resources(self):
        css = self._read("app.css")
        self.assertNotRegex(css, r"@import\s")
        self._assert_no_external_urls(css, "app.css")
        self.assertNotRegex(css, r"url\(\s*['\"]?https?:")

    def test_routes_and_key_ui_strings(self):
        js = self._read("app.js")
        # Route literals.
        for route in ("/exam", "/exam/take", "/exam/result/", "/wrong", "/wrong/redo"):
            self.assertTrue(
                ('"%s"' % route) in js or ("'%s'" % route) in js,
                "app.js missing route literal %r" % route,
            )
        self.assertRegex(js, r"\^\\/exam\\/result\\/\(")
        # API endpoints used by the new views.
        for api in (
            "/api/exams", "/api/exams/active", "/api/exams/", "/answers",
            "/submit", "/abandon", "/api/wrong-book/redo-queue",
            "/api/wrong-book/master", "/api/wrong-book/unmaster",
        ):
            self.assertIn(api, js, "app.js missing API reference %r" % api)
        # Fields consumed from the API.
        for field in ("wrong_counts", "round_id", "auto_mastered_now",
                      "required_streak", "correct_streak", "categories"):
            self.assertIn(field, js, "app.js missing field %r" % field)
        # Key UI copy.
        required_strings = [
            "模考", "开始模考", "继续作答", "放弃本次", "进行中的模考", "历史成绩",
            "模考作答", "剩余", "已答", "题号面板", "交卷", "确认交卷",
            "模考成绩", "超时自动交卷", "再考一次", "查看考试错题", "返回模考首页",
            "考试错题", "练习错题", "已掌握", "重刷范围", "本轮题数", "智能重刷",
            "易错", "可能遗忘", "考试", "练习", "连对", "重刷此题", "标记已掌握",
            "移回重练", "自动掌握", "手动掌握", "连对清零", "本轮完成",
            "返回错题本", "再来一轮",
            "已掌握，移入已掌握分类，不再进入重刷",
            "练习错题", "仍在错题本",
        ]
        for text in required_strings:
            self.assertIn(text, js, "app.js missing UI copy %r" % text)
        # Exam-taking view must not call the normal question-detail endpoint.
        # (The endpoint string only appears in wrong-book / sequential views.)


if __name__ == "__main__":
    unittest.main()
