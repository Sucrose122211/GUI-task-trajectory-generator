import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from gui_trajectory.data import prepare
from gui_trajectory.io import read_jsonl, write_jsonl
from gui_trajectory.screenspot_pro import (
    MAPPING,
    REPOSITORY,
    REVISION,
    fetch_screenspot_pro,
    select_records,
    setup_screenspot_pro,
)


class ScreenSpotProTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.rows = []
        self.payloads = {}
        entries = []
        for platform in ("linux", "macos", "windows"):
            rows = []
            for index, kind in enumerate(("icon", "text")):
                key = f"{platform}-{kind}"
                row = {
                    "id": key,
                    "instruction": f"Locate {key}",
                    "instruction_cn": "原始指令",
                    "img_filename": f"{platform}/{key}.png",
                    "bbox": [20, 10, 80, 50],
                    "img_size": [200, 100],
                    "platform": platform,
                    "ui_type": kind,
                    "application": platform,
                    "group": "fixture",
                }
                rows.append(row)
                encoded = io.BytesIO()
                Image.new("RGB", (200, 100), (index * 50, 80, 120)).save(encoded, format="PNG")
                raw = encoded.getvalue()
                name = "images/" + row["img_filename"]
                self.payloads[name] = raw
                entries.append(
                    {"type": "file", "path": name, "lfs": {"oid": hashlib.sha256(raw).hexdigest()}}
                )
            name = f"annotations/{platform}.json"
            raw = json.dumps(rows, ensure_ascii=False).encode()
            self.payloads[name] = raw
            entries.append(
                {
                    "type": "file",
                    "path": name,
                    "oid": hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest(),
                }
            )
            self.rows.extend({**row, "record_key": f"{name}:{row['id']}"} for row in rows)
        self.entries = entries

    def response(self, url, timeout):
        if "/revision/" in url:
            data = json.dumps({"sha": REVISION}).encode()
        elif "/tree/" in url:
            data = json.dumps(self.entries).encode()
        else:
            data = self.payloads[url.split(f"/resolve/{REVISION}/", 1)[1]]
        response = io.BytesIO(data)
        response.headers = {}
        return response

    def test_official_fetch_to_evaluation_manifest_preserves_xyxy_and_original_text(self):
        source = self.root / "source"
        with patch("urllib.request.urlopen", side_effect=self.response):
            summary = fetch_screenspot_pro(source)
        self.assertEqual(summary["original_records"], 6)
        rows = read_jsonl(source / "selected.jsonl")
        self.assertEqual(
            {(r["platform"], r["ui_type"]) for r in rows},
            {(p, k) for p in ("linux", "macos", "windows") for k in ("icon", "text")},
        )
        manifest = self.root / "manifest.jsonl"
        report = prepare(
            source / "selected.jsonl",
            source / "images",
            manifest,
            "mapped",
            REPOSITORY,
            REVISION,
            "test",
            MAPPING,
        )
        self.assertEqual((report["valid"], report["invalid"]), (6, 0))
        for row in read_jsonl(manifest):
            self.assertEqual(row["role"], "test")
            self.assertEqual(row["answer"]["original"]["bbox"], [20, 10, 80, 50])
            self.assertEqual(row["answer"]["original"]["bbox_format"], "xyxy")
            self.assertEqual(row["answer"]["bbox"], [0.1, 0.1, 0.4, 0.5])
            self.assertTrue(row["instruction"].startswith("Locate "))
        for role in ("train", "pilot_dev"):
            with self.assertRaisesRegex(ValueError, "reserved for evaluation"):
                prepare(
                    source / "selected.jsonl",
                    source / "images",
                    manifest,
                    "mapped",
                    REPOSITORY,
                    REVISION,
                    role,
                    MAPPING,
                )
        with self.assertRaisesRegex(ValueError, "already exists"):
            fetch_screenspot_pro(source)

    def test_sampling_reproducibility_and_invalid_geometry_is_reported(self):
        first = select_records(self.rows)
        self.assertEqual(first, select_records(list(reversed(self.rows))))
        with self.assertRaisesRegex(ValueError, "distinct"):
            select_records(self.rows, count=7)
        source = self.root / "source"
        with patch("urllib.request.urlopen", side_effect=self.response):
            fetch_screenspot_pro(source)
        rows = read_jsonl(source / "selected.jsonl")
        rows[0]["img_size"] = [100, 200]
        rows[1]["bbox"] = [20, 10, 201, 50]
        write_jsonl(source / "selected.jsonl", rows)
        report = prepare(
            source / "selected.jsonl",
            source / "images",
            self.root / "manifest.jsonl",
            "mapped",
            REPOSITORY,
            REVISION,
            "test",
            MAPPING,
        )
        self.assertEqual((report["valid"], report["invalid"]), (4, 2))
        self.assertTrue(any("image size" in r["error"] for r in report["errors"]))

    def test_annotation_integrity_is_checked_before_using_records(self):
        for entry in self.entries:
            if entry["path"].startswith("annotations/"):
                entry["oid"] = "0" * 40
        with patch("urllib.request.urlopen", side_effect=self.response):
            with self.assertRaisesRegex(ValueError, "checksum"):
                fetch_screenspot_pro(self.root / "source")

    def test_full_setup_reproducible_without_network_after_download_and_keeps_test_role(self):
        source = self.root / "full"
        with patch("urllib.request.urlopen", side_effect=self.response):
            first = setup_screenspot_pro(source, batch_count=2)
        self.assertEqual((first["raw_records"], first["valid"], first["invalid"]), (6, 6, 0))
        self.assertEqual(first["batches"], 2)
        with patch("urllib.request.urlopen", side_effect=AssertionError("unexpected network")):
            second = setup_screenspot_pro(source, first["fingerprint"], batch_count=2)
        self.assertEqual(first, second)
        self.assertTrue(all(row["role"] == "test" for row in read_jsonl(source / "manifest.jsonl")))
        with self.assertRaisesRegex(ValueError, "branch"):
            setup_screenspot_pro(source, "wrong-fingerprint", batch_count=2)
        with patch("urllib.request.urlopen", side_effect=self.response):
            fetch_screenspot_pro(self.root / "sample")
        with self.assertRaisesRegex(ValueError, "full"):
            setup_screenspot_pro(self.root / "sample", batch_count=2)
