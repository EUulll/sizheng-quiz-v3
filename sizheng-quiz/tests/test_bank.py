"""题库构建模块测试（标准库 unittest）。

运行：python3 -m unittest tests.test_bank -v
不会修改正式 app/data/questions.json；所有构建都在临时目录进行。
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import normalize  # noqa: E402

SOURCE = ROOT / "docs" / "source" / "sizheng_review.txt"
EXPECTED_INPUT_SHA = "5ab1fb44ba8a8064ab95881b247013436c5ffe788a69a6e969c02e923b445564"


def _load_script(name: str):
    path = ROOT / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_bank_test_{name}", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


build_questions = _load_script("build_questions")


def _base_question() -> dict:
    return {
        "type": "single",
        "stem": "我们所处的新时代，是中国特色社会主义( )，也是大学生成长成才、成就事业的好时代。",
        "options": [
            {"key": "A", "text": "新时代"},
            {"key": "B", "text": "新时期"},
            {"key": "C", "text": "新阶段"},
            {"key": "D", "text": "新征程"},
        ],
        "answer_keys": ["A"],
    }


class NormalizeAndHashTests(unittest.TestCase):
    def test_norm_rules(self):
        # NFKC：全角字母/数字/逗号/括号
        self.assertEqual(normalize.norm("ＡＢＣ１２３，（）"), "abc123,()")
        # 删除全部 Unicode 空白（空格、全角空格、制表、换行、NBSP）
        self.assertEqual(normalize.norm("A \u3000B\tC\nD\u00a0E\rF"), "abcdef")
        # ASCII 字母转小写，标点保留
        self.assertEqual(normalize.norm("Hello, World! (OK)"), "hello,world!(ok)")
        # 中文标点与中文不被破坏
        self.assertEqual(
            normalize.norm("我们所处的新时代，是中国特色社会主义（  ）"),
            "我们所处的新时代,是中国特色社会主义()",
        )

    def test_fixed_vector_intro_single_1(self):
        q = _base_question()
        payload = normalize.canonical_payload(
            q["type"], q["stem"], q["options"], q["answer_keys"]
        )
        expected_payload = (
            '{"v":1,"t":"single","s":"我们所处的新时代,是中国特色社会主义(),'
            '也是大学生成长成才、成就事业的好时代。","o":["新时代","新时期",'
            '"新阶段","新征程"],"a":"A"}'
        )
        self.assertEqual(payload, expected_payload)
        digest = normalize.question_hash(
            q["type"], q["stem"], q["options"], q["answer_keys"]
        )
        self.assertEqual(
            digest,
            "b6aa660f43fccc8fcd1db9096d2e260940f76309d6c71f1bbd31f343102db0d0",
        )
        self.assertEqual(
            normalize.question_id(
                q["type"], q["stem"], q["options"], q["answer_keys"]
            ),
            "b6aa660f43fccc8f",
        )
        # 也接受纯字符串选项
        self.assertEqual(
            normalize.question_id(
                q["type"], q["stem"], ["新时代", "新时期", "新阶段", "新征程"], ["A"]
            ),
            "b6aa660f43fccc8f",
        )

    def test_whitespace_and_fullwidth_variants_stable(self):
        q = _base_question()
        base = normalize.question_hash(
            q["type"], q["stem"], q["options"], q["answer_keys"]
        )
        variant_stem = (
            "我们所处的新时代，是中国特色社会主义（  ）\n，"
            "也是大学生成长成才、成就事业 的\n好时代。"
        )
        variant_opts = [
            {"key": "A", "text": " 新 时代 "},
            {"key": "B", "text": "新时期\n"},
            {"key": "C", "text": "新　阶段"},
            {"key": "D", "text": "新征程  "},
        ]
        self.assertEqual(
            normalize.question_hash("single", variant_stem, variant_opts, ["A"]),
            base,
        )

    def test_content_changes_alter_hash(self):
        q = _base_question()
        base = normalize.question_hash(
            q["type"], q["stem"], q["options"], q["answer_keys"]
        )
        # 改题干
        self.assertNotEqual(
            normalize.question_hash(
                "single", q["stem"] + "！", q["options"], q["answer_keys"]
            ),
            base,
        )
        # 改任一选项（含选项顺序）
        for idx in range(4):
            opts = [dict(o) for o in q["options"]]
            opts[idx]["text"] += "改"
            self.assertNotEqual(
                normalize.question_hash("single", q["stem"], opts, ["A"]), base
            )
        self.assertNotEqual(
            normalize.question_hash(
                "single", q["stem"], list(reversed(q["options"])), ["A"]
            ),
            base,
        )
        # 改答案
        self.assertNotEqual(
            normalize.question_hash("single", q["stem"], q["options"], ["B"]),
            base,
        )
        # 改题型
        self.assertNotEqual(
            normalize.question_hash("multi", q["stem"], q["options"], ["A"]),
            base,
        )

    def test_page_number_and_formfeed_removed_by_preprocessing(self):
        lines, stats = build_questions.preprocess_text(
            "第一行\r\n\fA 选项\n103\nB 选项\n12\n尾巴"
        )
        self.assertEqual(stats["form_feeds_removed"], 1)
        self.assertEqual(stats["page_number_lines_removed"], 2)
        self.assertEqual(lines, ["第一行", "A 选项", "B 选项", "尾巴"])
        # 页码插入真实文本后解析结果与哈希不变
        raw = SOURCE.read_text(encoding="utf-8")
        modified = raw.replace("A 新时代\n", "A 新时代\n\n999\n", 1)
        self.assertNotEqual(raw, modified)
        q_orig, _ = build_questions.parse_source(raw)
        q_mod, _ = build_questions.parse_source(modified)
        self.assertEqual(len(q_orig), len(q_mod))
        hashes_orig = [
            normalize.question_hash(
                q["type"], q["stem"], q["options"], q["answer_keys"]
            )
            for q in q_orig
        ]
        hashes_mod = [
            normalize.question_hash(
                q["type"], q["stem"], q["options"], q["answer_keys"]
            )
            for q in q_mod
        ]
        self.assertEqual(hashes_orig, hashes_mod)

    def test_display_cleanup_rules(self):
        self.assertEqual(
            build_questions.clean_display_text(
                ["我们所处的新时代，是中国特色社会主义( )，也是大学生成长成才、成就事业 的", "好时代。"]
            ),
            "我们所处的新时代，是中国特色社会主义( )，也是大学生成长成才、成就事业的好时代。",
        )
        # 前尾与后首同为 ASCII 字母数字时用单空格
        self.assertEqual(build_questions.join_physical_lines(["abc", "def"]), "abc def")
        self.assertEqual(build_questions.join_physical_lines(["2020", "年"]), "2020年")
        # 中文标点与括号内空格保留
        self.assertEqual(
            build_questions.clean_display_text(["具体表现在：  （ ）"]),
            "具体表现在：  （ ）",
        )

    def test_shuffled_order_does_not_change_content_ids(self):
        recs = []
        for i in range(6):
            recs.append(
                {
                    "type": "single" if i % 2 == 0 else "multi",
                    "stem": f"题干 {i}",
                    "options": [
                        {"key": "A", "text": f"甲{i}"},
                        {"key": "B", "text": f"乙{i}"},
                        {"key": "C", "text": f"丙{i}"},
                        {"key": "D", "text": f"丁{i}"},
                    ],
                    "answer_keys": ["A"] if i % 2 == 0 else ["A", "B"],
                }
            )
        ids_orig, collisions, _ = build_questions.assign_question_ids(recs)
        self.assertEqual(collisions, [])
        ids_rev, collisions2, _ = build_questions.assign_question_ids(
            list(reversed(recs))
        )
        self.assertEqual(collisions2, [])
        self.assertEqual(set(ids_orig), set(ids_rev))
        # 同一题在乱序后按内容重算 id 不变
        id_by_stem_orig = {q["stem"]: i for q, i in zip(recs, ids_orig)}
        id_by_stem_rev = {
            q["stem"]: i for q, i in zip(reversed(recs), ids_rev)
        }
        self.assertEqual(id_by_stem_orig, id_by_stem_rev)

    def test_duplicate_suffix_rule_and_collision_detection(self):
        a = _base_question()
        b = dict(_base_question())
        b["stem"] = "另一道题"
        records = [a, b, dict(a), dict(a)]
        ids, collisions, groups = build_questions.assign_question_ids(records)
        base = "b6aa660f43fccc8f"
        self.assertEqual(collisions, [])
        self.assertEqual(ids[0], base)
        self.assertEqual(ids[2], base + "-2")
        self.assertEqual(ids[3], base + "-3")
        self.assertNotEqual(ids[1], base)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["count"], 3)
        self.assertEqual(groups[0]["indices"], [0, 2, 3])
        self.assertEqual(groups[0]["base_id"], base)

        # 不同内容前 16 位碰撞必须被检测到
        h1 = "0123456789abcdef" + "0" * 48
        h2 = "0123456789abcdef" + "1" * 48
        _ids, collisions2, _groups2 = build_questions.resolve_question_ids([h1, h2])
        self.assertEqual(len(collisions2), 1)
        self.assertEqual(collisions2[0]["id_prefix"], "0123456789abcdef")


class BuildAndVerifyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        tmp_path = Path(cls.tmp.name)
        cls.out1 = tmp_path / "questions1.json"
        cls.rep1 = tmp_path / "report1.json"
        cls.out2 = tmp_path / "questions2.json"
        cls.rep2 = tmp_path / "report2.json"
        cls.build1 = cls._run_build(cls.out1, cls.rep1)
        cls.build2 = cls._run_build(cls.out2, cls.rep2)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    @staticmethod
    def _run_build(out_path: Path, rep_path: Path) -> subprocess.CompletedProcess:
        cmd = [
            sys.executable,
            str(ROOT / "scripts" / "build_questions.py"),
            "--input",
            str(SOURCE),
            "--output",
            str(out_path),
            "--report",
            str(rep_path),
        ]
        return subprocess.run(
            cmd,
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )

    def test_build_cli_counts_and_deterministic_bytes(self):
        self.assertEqual(self.build1.returncode, 0, self.build1.stderr)
        self.assertEqual(self.build2.returncode, 0, self.build2.stderr)
        bytes1 = self.out1.read_bytes()
        bytes2 = self.out2.read_bytes()
        self.assertEqual(bytes1, bytes2, "同输入两次构建 questions.json 字节必须一致")

        dataset = json.loads(bytes1.decode("utf-8"))
        self.assertEqual(dataset["schema"], 1)
        self.assertEqual(
            dataset["source"],
            {
                "input_sha256": EXPECTED_INPUT_SHA,
                "expected_total": 764,
                "expected_single": 445,
                "expected_multi": 319,
            },
        )
        self.assertEqual(
            dataset["bank_version"], normalize.compute_bank_version(dataset["questions"])
        )
        self.assertRegex(dataset["bank_version"], r"^[0-9a-f]{64}$")

        report = json.loads(self.rep1.read_text(encoding="utf-8"))
        self.assertEqual(report["input_sha256"], EXPECTED_INPUT_SHA)
        self.assertEqual(
            report["output_sha256"], hashlib.sha256(bytes1).hexdigest()
        )
        self.assertEqual(report["bank_version"], dataset["bank_version"])
        self.assertTrue(report["built_at"])
        self.assertEqual(report["counts"]["total"], 764)
        self.assertEqual(report["counts"]["single"], 445)
        self.assertEqual(report["counts"]["multi"], 319)
        self.assertIsInstance(report["duplicate_candidates"], list)
        self.assertIsInstance(report["unclassified_lines"], list)
        self.assertIsInstance(report["anomalies"], dict)
        self.assertEqual(len(report["chapters"]), 7)
        self.assertEqual(len(report["sections"]), 14)

    def test_question_counts_chapters_and_fields(self):
        dataset = json.loads(self.out1.read_text(encoding="utf-8"))
        questions = dataset["questions"]
        self.assertEqual(len(questions), 764)
        self.assertEqual(sum(1 for q in questions if q["type"] == "single"), 445)
        self.assertEqual(sum(1 for q in questions if q["type"] == "multi"), 319)

        expected_chapters = [
            ("intro", "绪论", 0, 40, 25, 15),
            ("ch1", "第一章 领悟人生真谛 把握人生方向", 1, 80, 40, 40),
            ("ch2", "第二章 追求远大理想 坚定崇高信念", 2, 100, 60, 40),
            ("ch3", "第三章 继承优良传统 弘扬中国精神", 3, 100, 60, 40),
            ("ch4", "第四章 明确价值要求 践行价值准则", 4, 94, 60, 34),
            ("ch5", "第五章 遵守道德规范 锤炼道德品格", 5, 170, 100, 70),
            ("ch6", "第六章 学习法治思想 提升法治素养", 6, 180, 100, 80),
        ]
        self.assertEqual(len(dataset["chapters"]), len(expected_chapters))
        for chapter, (code, title, order, total, single, multi) in zip(
            dataset["chapters"], expected_chapters
        ):
            self.assertEqual(
                chapter,
                {"code": code, "title": title, "order": order, "count": total},
            )
            ch_qs = [q for q in questions if q["chapter_code"] == code]
            self.assertEqual(len(ch_qs), total)
            self.assertEqual(sum(1 for q in ch_qs if q["type"] == "single"), single)
            self.assertEqual(sum(1 for q in ch_qs if q["type"] == "multi"), multi)
            for sec_order, stype, expected_n in ((0, "single", single), (1, "multi", multi)):
                sec_qs = [q for q in ch_qs if q["section_order"] == sec_order]
                self.assertEqual(len(sec_qs), expected_n)
                self.assertEqual([q["number"] for q in sec_qs], list(range(1, expected_n + 1)))
                self.assertTrue(all(q["type"] == stype for q in sec_qs))

        # global_order 连续、id 唯一
        self.assertEqual(
            [q["global_order"] for q in questions], list(range(764))
        )
        ids = [q["id"] for q in questions]
        self.assertEqual(len(ids), len(set(ids)))

        # 固定示例：绪论/单选/1
        q0 = questions[0]
        self.assertEqual(q0["id"], "b6aa660f43fccc8f")
        self.assertEqual(q0["type"], "single")
        self.assertEqual(q0["chapter_code"], "intro")
        self.assertEqual(q0["chapter_title"], "绪论")
        self.assertEqual(q0["chapter_order"], 0)
        self.assertEqual(q0["section_order"], 0)
        self.assertEqual(q0["number"], 1)
        self.assertEqual(q0["global_order"], 0)
        self.assertEqual(
            q0["stem"],
            "我们所处的新时代，是中国特色社会主义( )，也是大学生成长成才、成就事业的好时代。",
        )
        self.assertEqual(
            q0["options"],
            [
                {"key": "A", "text": "新时代"},
                {"key": "B", "text": "新时期"},
                {"key": "C", "text": "新阶段"},
                {"key": "D", "text": "新征程"},
            ],
        )
        self.assertEqual(q0["answer_keys"], ["A"])
        self.assertEqual(q0["source_ref"], "绪论/单选/1")

        # 全库逐题字段与哈希复核
        expected_ids, collisions, _ = build_questions.assign_question_ids(questions)
        self.assertEqual(collisions, [])
        self.assertEqual(ids, expected_ids)
        for q in questions:
            self.assertTrue(q["stem"].strip())
            self.assertIn(len(q["options"]), (4, 5))
            keys = [o["key"] for o in q["options"]]
            self.assertEqual(keys, [chr(ord("A") + i) for i in range(len(keys))])
            self.assertTrue(all(o["text"].strip() for o in q["options"]))
            norm_opts = [normalize.norm(o["text"]) for o in q["options"]]
            self.assertEqual(len(norm_opts), len(set(norm_opts)))
            self.assertEqual(q["answer_keys"], sorted(set(q["answer_keys"])))
            self.assertTrue(set(q["answer_keys"]).issubset(set(keys)))
            if q["type"] == "single":
                self.assertEqual(len(q["answer_keys"]), 1)
            else:
                self.assertGreaterEqual(len(q["answer_keys"]), 2)
            self.assertEqual(
                q["id"],
                normalize.question_id(
                    q["type"], q["stem"], q["options"], q["answer_keys"]
                ),
            )

    def test_eight_five_option_questions(self):
        dataset = json.loads(self.out1.read_text(encoding="utf-8"))
        questions = dataset["questions"]
        five = [q for q in questions if len(q["options"]) == 5]
        self.assertEqual(len(five), 8)
        expected = [
            ("ch5", 1, 29),
            ("ch5", 1, 60),
            ("ch6", 1, 16),
            ("ch6", 1, 19),
            ("ch6", 1, 24),
            ("ch6", 1, 36),
            ("ch6", 1, 43),
            ("ch6", 1, 74),
        ]
        self.assertEqual(
            [(q["chapter_code"], q["section_order"], q["number"]) for q in five],
            expected,
        )
        for q in five:
            self.assertEqual([o["key"] for o in q["options"]], ["A", "B", "C", "D", "E"])
            self.assertEqual(q["answer_keys"], ["A", "B", "C", "D", "E"])
        five_ids = {q["id"] for q in five}
        self.assertTrue(
            all(len(q["options"]) == 4 for q in questions if q["id"] not in five_ids)
        )
        report = json.loads(self.rep1.read_text(encoding="utf-8"))
        self.assertEqual(
            [item["source_ref"] for item in report["five_option_questions"]],
            [q["source_ref"] for q in five],
        )

    def test_verify_bank_cli_success_and_failure(self):
        ok = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts" / "verify_bank.py"),
                "--questions",
                str(self.out1),
                "--input",
                str(SOURCE),
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn("764", ok.stdout)
        self.assertIn("445", ok.stdout)
        self.assertIn("319", ok.stdout)
        self.assertIn("5 选项题：8 道", ok.stdout)
        self.assertIn(
            "b6aa660f43fccc8f",
            json.loads(self.out1.read_text(encoding="utf-8"))["questions"][0]["id"],
        )

        # 篡改后 verify 必须失败退出非 0
        tampered = Path(self.tmp.name) / "tampered.json"
        dataset = json.loads(self.out1.read_text(encoding="utf-8"))
        dataset["questions"][0]["answer_keys"] = ["A", "B"]
        tampered.write_text(
            json.dumps(dataset, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        bad = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts" / "verify_bank.py"),
                "--questions",
                str(tampered),
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        self.assertNotEqual(bad.returncode, 0)
        self.assertTrue(bad.stderr.strip())

    def test_verify_bank_cli_input_sha_mismatch_fails(self):
        wrong_input = Path(self.tmp.name) / "wrong_input.txt"
        wrong_input.write_text("not the source", encoding="utf-8")
        res = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts" / "verify_bank.py"),
                "--questions",
                str(self.out1),
                "--input",
                str(wrong_input),
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("input_sha256", res.stderr)


if __name__ == "__main__":
    unittest.main()
