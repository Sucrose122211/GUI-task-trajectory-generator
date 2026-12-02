import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from gui_trajectory.pilot import (
    accept_projection,
    canonical_click,
    cap_groups,
    correct_click,
    expert_target,
    labels_for_response,
    native_diagnostics,
    parse_click,
    parse_native_point,
    processed_canvas,
    report,
    rows,
    split_groups,
    transitions,
)
from gui_trajectory.pilot_runtime import evaluate, project_row, validate_projected_target


class PilotTest(unittest.TestCase):
    def sample(self):
        return {
            "id": "sample",
            "instruction": "Find Save",
            "visual_steps": ["Read Save."],
            "reference_answer": {"point": [0.25, 0.5], "bbox": [0.2, 0.4, 0.3, 0.6]},
            "teacher_final_click": {"x": 0.28, "y": 0.55},
        }

    def test_unicode_jsonl_preserves_original_text_and_canonical_answer(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "rows.jsonl"
            path.write_text(json.dumps({"text": "a\u2028b"}, ensure_ascii=False) + "\n")
            self.assertEqual(rows(path), [{"text": "a\u2028b"}])
        sample = self.sample()
        self.assertEqual(canonical_click(sample), "click(0.25000000,0.50000000)")
        self.assertTrue(expert_target(sample).endswith(canonical_click(sample)))
        self.assertEqual(sample["teacher_final_click"]["x"], 0.28)

    def test_connected_screen_groups_never_cross_splits_and_caps(self):
        records = [
            {
                "id": str(index),
                "group_id": f"g{index}",
                "image_sha256": f"i{index}",
                "stratum": "text" if index % 2 else "icon",
            }
            for index in range(40)
        ]
        # A bridge joins three rows even though they have neither one shared group nor hash.
        records[1]["group_id"] = records[0]["group_id"]
        records[2]["image_sha256"] = records[1]["image_sha256"]
        result = split_groups(records)
        self.assertEqual(result, split_groups(list(reversed(records))))
        assignment = {row["id"]: name for name, part in result.items() for row in part}
        self.assertEqual(len(assignment), 40)
        self.assertEqual(assignment["0"], assignment["1"])
        self.assertEqual(assignment["1"], assignment["2"])
        capped = cap_groups(records, 17)
        self.assertLessEqual(len(capped), 17)
        ids = {row["id"] for row in capped}
        self.assertTrue({"0", "1", "2"}.issubset(ids) or not {"0", "1", "2"} & ids)
        self.assertEqual({r["stratum"] for r in capped}, {"text", "icon"})

    def test_masking_strict_parser_and_fake_acceptance(self):
        self.assertEqual(labels_for_response([10, 20, 30, 40], 2), [-100, -100, 30, 40])
        with self.assertRaises(ValueError):
            labels_for_response([10], 1)
        self.assertEqual(parse_click("Read Save.\nclick(0.25,0.5)"), [0.25, 0.5])
        for text in (
            "click(1.2,0)",
            "click(nan,0)",
            "click(0,0) trailing",
            "click(0,0)\nclick(0.25,0.5)",
        ):
            self.assertIsNone(parse_click(text))
        self.assertTrue(correct_click([0.25, 0.5], self.sample()["reference_answer"]))
        self.assertFalse(correct_click(None, self.sample()["reference_answer"]))
        self.assertTrue(accept_projection(-3, -2))
        self.assertFalse(accept_projection(-2, -3))
        self.assertFalse(accept_projection(-2, float("nan")))

    def test_retention_gains_do_not_hide_lost_answers_and_duplicates_fail(self):
        before = [{"id": "a", "correct": True}, {"id": "b", "correct": False}]
        after = [{"id": "a", "correct": False}, {"id": "b", "correct": True}]
        value = transitions(before, after)
        self.assertEqual((value["lost"], value["gained"], value["delta_accuracy"]), (1, 1, 0))
        self.assertEqual(value["forget_rate"], 1)
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            transitions(before + before, after)

    def test_projection_uses_privileged_proposal_but_clean_scoring_prompt(self):
        sample = self.sample()
        observed = []
        tokenizer = SimpleNamespace(
            encode=lambda text, **_: list(text.encode()),
            decode=lambda ids, **_: bytes(ids).decode(),
        )

        def score(prompt, response, row):
            self.assertNotIn("Expert observations", prompt)
            self.assertNotIn("0.25000000", prompt)
            observed.append(response)
            return -len(response) / 100

        def generate(prompt, row, **kwargs):
            self.assertIn("Expert observations", prompt)
            self.assertIn("Read Save.", prompt)
            return "Read Save."[: kwargs["limit"]]

        student = SimpleNamespace(tokenizer=tokenizer, score=score, generate=generate)
        config = {
            "seed": 42,
            "projection_block_size": 32,
            "max_new_tokens": 256,
            "projection_mutations": 4,
            "projection_method": "greedy approximation",
        }
        result = project_row(student, sample, config)
        self.assertTrue(result["target"].endswith(canonical_click(sample)))
        self.assertTrue(all(text.endswith(canonical_click(sample)) for text in observed))
        self.assertLessEqual(len(result["history"]), 4)
        with self.assertRaisesRegex(ValueError, "canonical"):
            validate_projected_target(student, sample, "Read Save.\nclick(0.1,0.2)", config)

    def test_evaluation_resume_refuses_changed_protocol(self):
        sample = self.sample()
        student = SimpleNamespace(
            config={"model_revision": "test"},
            model=SimpleNamespace(eval=lambda: None),
            generate=lambda *_: "click(0.25,0.5)",
            choice_scores=lambda _: [2, 1, 0, -1],
        )
        retention = [
            {"id": "qa", "question": "Which?", "choices": ["a", "b", "c", "d"], "answer": 0}
        ]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = evaluate(student, root, "base", 0, [sample], [sample], retention)
            self.assertEqual(first["retention_accuracy"], 1)
            self.assertEqual(
                evaluate(student, root, "base", 0, [sample], [sample], retention), first
            )
            student.config["model_revision"] = "changed"
            with self.assertRaisesRegex(ValueError, "different protocol"):
                evaluate(student, root, "base", 0, [sample], [sample], retention)

    def test_native_pixel_xml_and_tuple_parser_uses_processed_canvas(self):
        self.assertEqual(processed_canvas(2560, 1440, 1024 * 1024), (1344, 756))
        self.assertEqual(processed_canvas(839, 638, 1024 * 1024), (840, 644))
        text = '<points x1="1092" y1="389" alt="quantity">quantity</points>'
        parsed = parse_native_point(text, 2560, 1440, 1024 * 1024)
        self.assertEqual(parsed["coordinate_system"], "processed_canvas_pixels")
        self.assertEqual(parsed["point"], [1092 / 1344, 389 / 756])
        for text in ("click(1092,389)", "The target is at (1092,389)."):
            self.assertEqual(
                parse_native_point(text, 2560, 1440, 1024 * 1024)["point"], parsed["point"]
            )
        self.assertEqual(
            parse_native_point("click(0.25,0.5)", 2560, 1440, 1024 * 1024)["point"], [0.25, 0.5]
        )
        for text in (
            '<points x1="100" y1="200" x2="300" y2="400">two</points>',
            '<point x="100" y="200" x="300">duplicate</point>',
            "(100,200) or (300,400)",
            "click(2000,1000)",
            "click(nan,200)",
        ):
            self.assertIsNone(parse_native_point(text, 2560, 1440, 1024 * 1024))

    def test_native_parsing_is_independent_of_ground_truth_and_strict_metric(self):
        prediction = {"id": "a", "response": "click(1092,389)", "point": None, "correct": False}
        example = {
            "id": "a",
            "image_width": 2560,
            "image_height": 1440,
            "reference_answer": {"bbox": [0.79, 0.49, 0.84, 0.54]},
        }
        first = native_diagnostics([prediction], [example], 1024 * 1024)[0]
        self.assertTrue(first["native_correct"])
        example["reference_answer"] = {"bbox": [0.1, 0.1, 0.2, 0.2]}
        second = native_diagnostics([prediction], [example], 1024 * 1024)[0]
        self.assertFalse(second["native_correct"])
        self.assertEqual(first["native_parse"], second["native_parse"])
        self.assertFalse(prediction["correct"])
        self.assertIsNone(prediction["point"])

    def test_native_parser_preserves_authoritative_strict_final_action(self):
        text = (
            'A visible element is near (0.1,0.2), <point x="10" y="20">label</point>.\n'
            "click(0.25,0.5)"
        )
        strict = parse_click(text)
        self.assertEqual(strict, [0.25, 0.5])
        parsed = parse_native_point(text, 2560, 1440, 1024 * 1024)
        self.assertEqual(parsed["point"], strict)
        self.assertEqual(parsed["format"], "strict_normalized_click")
        self.assertIsNone(
            parse_native_point("click(0.1,0.2)\nclick(0.25,0.5)", 2560, 1440, 1024 * 1024)
        )

    def test_report_native_diagnostics_do_not_modify_primary_artifacts(self):
        from gui_trajectory.io import read_json, write_json, write_jsonl

        sample = self.sample()
        sample.update(image_width=100, image_height=100)
        student = SimpleNamespace(
            config={"model_revision": "test"},
            model=SimpleNamespace(eval=lambda: None),
            generate=lambda *_: '<point x="28" y="56">Save</point>',
            choice_scores=lambda _: [2, 1, 0, -1],
        )
        retention = [
            {"id": "qa", "question": "Which?", "choices": ["a", "b", "c", "d"], "answer": 0}
        ]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            write_json(root / "protocol.json", {"max_pixels": 1024 * 1024})
            write_jsonl(root / "dev.jsonl", [sample])
            write_jsonl(root / "test.jsonl", [sample])
            evaluate(student, root, "base", 0, [sample], [sample], retention)
            metric_path = root / "evaluations/base/metrics.json"
            original_bytes = metric_path.read_bytes()
            report(root)
            self.assertEqual(metric_path.read_bytes(), original_bytes)
            value = read_json(root / "report.json")[0]
            self.assertEqual(value["gui_dev_accuracy"], 0)
            # The fake image upscales to 280x280, so this native prediction is not at the GT.
            self.assertEqual(value["gui_dev_native_grounding_accuracy"], 0)
            self.assertIn("post-hoc diagnostic", (root / "REPORT.md").read_text())
