import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

from PIL import Image

from gui_trajectory.bundles import archive
from gui_trajectory.io import file_digest, read_jsonl
from gui_trajectory.training_dataset import build_training_dataset


class TrainingDatasetTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        buffer = io.BytesIO()
        Image.new("RGB", (20, 10), "red").save(buffer, format="PNG")
        self.content = buffer.getvalue()
        sha = hashlib.sha256(self.content).hexdigest()
        self.sample = {
            "sample_id": "sample",
            "role": "pilot_dev",
            "group_id": "screen",
            "instruction": "Find Save",
            "source": {"dataset": "fixture"},
            "image": {"path": "images/screen.png", "sha256": sha, "width": 20, "height": 10},
            "answer": {
                "bbox": [0.1, 0.1, 0.8, 0.8],
                "point": [0.45, 0.45],
                "original": {"bbox": [2, 1, 14, 7]},
                "coordinate_system": "normalized_original_xy",
            },
        }
        self.result = {
            "job_id": "a" * 32,
            "sample_id": "sample",
            "state": "completed",
            "config": {"provider": "codex", "model": "cli_default"},
            "validation": {"valid": True, "flags": []},
            "response": {
                "status": "ok",
                "visual_steps": ["Find the toolbar.", "Read Save."],
                "final_click": {"x": 0.4, "y": 0.5},
                "review_reason": "",
            },
        }

    def bundle(self, name, result=None, content=None):
        files = {
            "manifest.jsonl": (json.dumps(self.sample) + "\n").encode(),
            "images/screen.png": self.content if content is None else content,
            f"jobs/{self.result['job_id']}/result.json": json.dumps(result or self.result).encode(),
            "auth.json": b"PRIVATE_SENTINEL",
        }
        path = self.root / f"{name}.zip"
        archive(path, files, {"kind": "run"})
        return path

    def test_deduplication_exact_answers_portability_and_no_private_files(self):
        output = self.root / "dataset"
        summary = build_training_dataset([self.bundle("one"), self.bundle("two")], output)
        self.assertEqual((summary["train"], summary["images"]), (1, 1))
        row = read_jsonl(output / "train/metadata.jsonl")[0]
        self.assertEqual(row["reference_answer"], self.sample["answer"])
        self.assertEqual(row["teacher_final_click"], self.result["response"]["final_click"])
        self.assertEqual(row["messages"][0]["content"], "<image>\nFind Save")
        self.assertFalse(row["human_reviewed"])
        self.assertEqual((output / "train" / row["file_name"]).read_bytes(), self.content)
        audit = read_jsonl(output / "records/all.jsonl")[0]
        self.assertEqual(audit["source_archives"], ["one.zip", "two.zip"])
        for path in output.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"PRIVATE_SENTINEL", path.read_bytes())
        for line in (output / "SHA256SUMS.txt").read_text().splitlines():
            sha, name = line.split("  ", 1)
            self.assertEqual(sha, file_digest(output / name))
        with self.assertRaisesRegex(ValueError, "already exists"):
            build_training_dataset([], output)

    def test_needs_review_retained_and_false_validity_rechecked(self):
        self.result["response"] = {
            "status": "needs_review",
            "visual_steps": [],
            "final_click": None,
            "review_reason": "Ambiguous target",
        }
        first = self.bundle("review")
        self.result["job_id"] = "b" * 32
        self.result["response"] = {
            "status": "ok",
            "visual_steps": ["Find Save."],
            "final_click": {"x": 0.99, "y": 0.99},
            "review_reason": "",
        }
        summary = build_training_dataset([first, self.bundle("invalid")], self.root / "dataset")
        self.assertEqual((summary["train"], summary["excluded"]), (0, 2))
        self.assertEqual(summary["exclusion_reasons"]["invalid_response"], 1)
        self.assertEqual(len(read_jsonl(self.root / "dataset/records/all.jsonl")), 2)

    def test_corruption_conflict_and_unsafe_path_leave_no_output(self):
        first = self.bundle("first")
        self.result["response"]["visual_steps"] = ["Changed result."]
        with self.assertRaisesRegex(ValueError, "Conflicting job"):
            build_training_dataset([first, self.bundle("second")], self.root / "conflict")
        self.assertFalse((self.root / "conflict").exists())
        with self.assertRaisesRegex(ValueError, "hash mismatch"):
            build_training_dataset([self.bundle("corrupt", content=b"bad")], self.root / "bad")
        self.assertFalse((self.root / "bad").exists())
        unsafe = self.root / "unsafe.zip"
        with ZipFile(first) as original, ZipFile(unsafe, "w") as zipped:
            for name in original.namelist():
                value = original.read(name)
                if name.endswith("manifest.jsonl"):
                    row = json.loads(value)
                    row["image"]["path"] = "../../private.png"
                    value = json.dumps(row).encode()
                zipped.writestr(name, value)
        with self.assertRaisesRegex(ValueError, "Unsafe image"):
            build_training_dataset([unsafe], self.root / "unsafe")

    def test_human_rejection_and_evaluation_role_cannot_enter_training(self):
        self.sample["role"] = "test"
        path = self.bundle("rejected")
        with ZipFile(path, "a") as zipped:
            zipped.writestr(
                "rejected/review/scores.csv",
                f"job_id,decision,reviewer\n{self.result['job_id']},reject,reviewer-a\n",
            )
        summary = build_training_dataset([path], self.root / "dataset")
        self.assertEqual(summary["train"], 0)
        excluded = read_jsonl(self.root / "dataset/records/excluded.jsonl")[0]
        self.assertEqual(excluded["exclusion_reasons"], ["human_rejected", "evaluation_role"])
        self.assertEqual(excluded["human_review"]["decision"], "reject")
