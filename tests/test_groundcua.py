import hashlib
import io
import json
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from gui_trajectory.data import prepare
from gui_trajectory.groundcua import MAPPING, array_records, download, select_records
from gui_trajectory.io import read_jsonl, write_jsonl


class TinyChunks(io.StringIO):
    def read(self, size=-1):
        return super().read(min(size, 7) if size > 0 else size)


class GroundCUATest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_streaming_array_handles_boundaries_unicode_and_rejects_malformed(self):
        rows = [{"text": "保存, ] [ café", "bbox": [0.2, 2, 3, 4]}, {"instruction": "Click"}]
        self.assertEqual(list(array_records(TinyChunks(json.dumps(rows)))), rows)
        self.assertEqual(list(array_records(io.StringIO("[]  \n"))), [])
        for text in ('[{"a": 1}', '[{"a":1},]', "[{} {}]", "[]{}", "{}"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                list(array_records(TinyChunks(text)))

    def test_category_sampling_reproducible_and_separates_apps_and_screens(self):
        archive = self.root / "instructions.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            for category in ("direct_text", "direct_icon", "functional"):
                rows = [
                    {
                        "id": f"{i:064x}",
                        "platform": f"app-{i}",
                        "bbox": [1, 2, 3, 4],
                        "instruction": f"Click {i}",
                        "text": "source label",
                    }
                    for i in range(40)
                ]
                raw = json.dumps(rows).encode()
                member = tarfile.TarInfo(f"groundcua_data/{category}_instructions.json")
                member.size = len(raw)
                tar.addfile(member, io.BytesIO(raw))
        first, counts = select_records(
            archive, count=6, categories=["direct_text", "direct_icon", "functional"]
        )
        self.assertEqual(
            first,
            select_records(
                archive, count=6, categories=["direct_text", "direct_icon", "functional"]
            )[0],
        )
        self.assertEqual(set(counts.values()), {40})
        self.assertEqual(len({r["platform"] for r in first}), 6)
        self.assertEqual(len({r["instruction_category"] for r in first}), 3)
        self.assertNotEqual(
            first,
            select_records(
                archive, count=6, seed=1, categories=["direct_text", "direct_icon", "functional"]
            )[0],
        )
        with self.assertRaises(ValueError):
            select_records(archive, count=0)

    def test_original_pixel_xyxy_and_record_provenance_preserved(self):
        images = self.root / "images/App"
        images.mkdir(parents=True)
        Image.new("RGB", (200, 100)).save(images / "screen.png")
        rows = [
            {
                "image_path": "App/screen.png",
                "instruction": "Click Save",
                "bbox": box,
                "record_key": f"groundcua_data/direct_text_instructions.json:{i}",
                "category": "Button",
            }
            for i, box in enumerate(([20, 10, 80, 50], [20, 10, 210, 50]))
        ]
        annotations = self.root / "annotations.jsonl"
        write_jsonl(annotations, rows)
        output = self.root / "manifest.jsonl"
        summary = prepare(
            annotations,
            self.root / "images",
            output,
            "mapped",
            "ServiceNow/GroundCUA",
            "fixture-revision",
            "pilot_dev",
            MAPPING,
        )
        self.assertEqual((summary["valid"], summary["invalid"]), (1, 1))
        row = read_jsonl(output)[0]
        self.assertEqual(row["instruction"], rows[0]["instruction"])
        self.assertEqual(row["answer"]["original"]["bbox"], [20, 10, 80, 50])
        self.assertEqual(row["answer"]["bbox"], [0.1, 0.1, 0.4, 0.5])
        self.assertEqual(row["source"]["record_id"], rows[0]["record_key"])
        self.assertEqual(row["role"], "pilot_dev")

    def test_point_categories_selected_and_normalized_without_fabricated_bbox(self):
        archive = self.root / "point.tar.gz"
        originals = {}
        with tarfile.open(archive, "w:gz") as tar:
            for index, (name, category) in enumerate(
                (
                    ("functional_instructions_extra.json", "functional_extra"),
                    ("spatial_data.json", "spatial"),
                )
            ):
                row = {
                    "id": f"{index:064x}",
                    "platform": f"app-{index}",
                    "cordinate": [40, 30],
                    "instruction": f"Find target {index}",
                }
                originals[category] = row
                raw = json.dumps([row]).encode()
                member = tarfile.TarInfo(f"groundcua_data/{name}")
                member.size = len(raw)
                tar.addfile(member, io.BytesIO(raw))
        categories = ["functional_extra", "spatial"]
        rows, counts = select_records(archive, count=2, categories=categories)
        self.assertEqual(counts, dict.fromkeys(categories, 1))
        for row in rows:
            image = self.root / "images" / row["platform"] / "screen.png"
            image.parent.mkdir(parents=True)
            Image.new("RGB", (200, 100)).save(image)
            row["image_path"] = f"{row['platform']}/screen.png"
            row["record_key"] = f"{row['instruction_file']}:{row['record_index']}"
        annotations = self.root / "points.jsonl"
        write_jsonl(annotations, rows)
        output = self.root / "manifest.jsonl"
        summary = prepare(
            annotations,
            self.root / "images",
            output,
            "mapped",
            "ServiceNow/GroundCUA",
            "fixture",
            "pilot_dev",
            MAPPING,
        )
        self.assertEqual((summary["valid"], summary["invalid"]), (2, 0))
        from gui_trajectory.validation import validate_output

        for row in read_jsonl(output):
            answer = row["answer"]
            self.assertEqual(answer["original"]["point"], [40, 30])
            self.assertEqual(answer["point"], [0.2, 0.3])
            self.assertIsNone(answer["bbox"])
            self.assertEqual(answer["answer_origin"], "source_point")
            payload = {
                "status": "ok",
                "visual_steps": ["Find the toolbar.", "Locate the target."],
                "final_click": {"x": 0.2, "y": 0.3},
                "review_reason": "",
            }
            self.assertTrue(validate_output(payload, row)["valid"])
            payload["final_click"] = {"x": 0.8, "y": 0.3}
            self.assertFalse(validate_output(payload, row)["valid"])
        with self.assertRaisesRegex(ValueError, "missing"):
            select_records(archive, count=2)
        for unsupported in ([], ["remaining"], ["unknown"]):
            with self.assertRaisesRegex(ValueError, "categories"):
                select_records(archive, categories=unsupported)

    def test_download_verifies_checksum_and_reuses_verified_archive(self):
        target = self.root / "archive.tar.gz"
        data = b"fixture"
        sha = hashlib.sha256(data).hexdigest()
        with patch("urllib.request.urlopen", return_value=io.BytesIO(data)) as request:
            self.assertEqual(download("https://example.test/file", target, sha), sha)
            download("https://example.test/file", target, sha)
            self.assertEqual(request.call_count, 1)
        with patch("urllib.request.urlopen", return_value=io.BytesIO(b"corrupt")):
            with self.assertRaisesRegex(ValueError, "checksum mismatch"):
                download("https://example.test/file", target, "0" * 64)
        self.assertEqual(target.read_bytes(), data)
        self.assertFalse(target.with_suffix(".gz.part").exists())
