import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
import zipfile
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from gui_trajectory import coordination
from gui_trajectory.bundles import bundle_run
from gui_trajectory.campaign import groundcua_campaign
from gui_trajectory.groundcua import INSTRUCTION_FILES
from gui_trajectory.groundcua_distribution import (
    bundle_groundcua_batch,
    load_plan,
    partition_groundcua,
    prepare_groundcua_batch,
    setup_groundcua,
)
from gui_trajectory.io import file_digest, read_json, read_jsonl, write_json, write_jsonl
from gui_trajectory.review import results, review
from gui_trajectory.runner import generate
from gui_trajectory.sampling import generation_settings
from gui_trajectory.validation import validate_output


class GroundCUADistributionTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.images = self.root / "originals"
        self.images.mkdir()
        index = []
        for i in range(25):
            image = self.images / f"{i:064x}.png"
            Image.new("RGB", (20, 10), (i % 24, 100, 200)).save(image)
            index.append(
                {
                    "path": f"images/App/{image.name}",
                    "size": image.stat().st_size,
                    "lfs": {"oid": file_digest(image)},
                }
            )
        self.index = self.root / "index.jsonl"
        write_jsonl(self.index, index)
        self.archive = self.root / "instructions.tar.gz"
        with tarfile.open(self.archive, "w:gz") as tar:
            for name, category in INSTRUCTION_FILES.items():
                rows = []
                for i in range(25):
                    row = {
                        "platform": "App",
                        "id": f"{i:064x}",
                        "instruction": f"Locate target {i} ({category})",
                    }
                    if category in ("functional_extra", "spatial"):
                        row["cordinate"] = [2, 3]
                    else:
                        row["bbox"] = [1, 1, 5, 5]
                    # Invalid source remains traceable and is excluded by prepare.
                    if category == "spatial" and i == 0:
                        row["cordinate"] = [2000, 3]
                    rows.append(row)
                raw = json.dumps(rows).encode()
                member = tarfile.TarInfo(f"groundcua_data/{name}")
                member.size = len(raw)
                tar.addfile(member, io.BytesIO(raw))
        self.addCleanup(patch.stopall)
        patch(
            "gui_trajectory.groundcua_distribution.ARCHIVE_SHA256", file_digest(self.archive)
        ).start()

    def test_twenty_partitions_cover_every_record_once_and_keep_duplicate_images_together(self):
        output = self.root / "partition"
        result = partition_groundcua(self.archive, self.index, output)
        self.assertEqual(result["records"], 200)
        self.assertEqual(len(result["sizes"]), 20)
        self.assertTrue(all(result["sizes"]))
        owners, keys = {}, set()
        for batch in load_plan(output / "plan.json")["batches"]:
            directory = output / f"batch-{batch['batch_id']}"
            rows = read_jsonl(directory / "annotations.jsonl")
            self.assertEqual(len(rows), batch["records"])
            self.assertEqual(Counter(r["instruction_category"] for r in rows), batch["categories"])
            for row in rows:
                self.assertNotIn(row["record_key"], keys)
                keys.add(row["record_key"])
                owner = owners.setdefault(row["id"], batch["batch_id"])
                self.assertEqual(owner, batch["batch_id"])
        self.assertEqual(len(keys), 200)
        self.assertEqual(owners[f"{0:064x}"], owners[f"{24:064x}"])
        copy = self.root / "repeat"
        partition_groundcua(self.archive, self.index, copy)
        self.assertEqual(read_json(output / "plan.json"), read_json(copy / "plan.json"))
        with self.assertRaisesRegex(ValueError, "already exists"):
            partition_groundcua(self.archive, self.index, output)

    def test_portable_delivery_resume_fixed_job_and_invalid_annotation_report(self):
        plan_root = self.root / "partition"
        partition_groundcua(self.archive, self.index, plan_root)
        plan = load_plan(plan_root / "plan.json")
        batch = next(
            b
            for b in plan["batches"]
            if any(
                r["id"] == f"{0:064x}"
                for r in read_jsonl(plan_root / f"batch-{b['batch_id']}" / "annotations.jsonl")
            )
        )
        zipped = self.root / "assignment.zip"
        bundle_groundcua_batch(plan_root / "plan.json", batch["batch_id"], zipped)
        moved = self.root / "new worker"
        with zipfile.ZipFile(zipped) as archive:
            self.assertFalse(any(".png" in name for name in archive.namelist()))
            archive.extractall(moved)
        portable = moved / "assignment" / "plan.json"
        output = moved / "prepared"
        downloaded = []

        def fake_download(url, path, expected):
            downloaded.append(path.name)
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(self.images / path.name, path)
            self.assertEqual(file_digest(path), expected)
            return expected

        with patch("gui_trajectory.groundcua_distribution.download", side_effect=fake_download):
            summary = prepare_groundcua_batch(portable, batch["batch_id"], output)
        self.assertEqual(len(downloaded), batch["images"])
        self.assertEqual(summary["invalid"], 1)
        self.assertEqual(summary["valid"], batch["records"] - 1)
        self.assertTrue((output / "manifest.prepare.json").is_file())
        job = read_json(output / "job.json")
        self.assertEqual(job["model"], "gpt-6.1-sol")
        self.assertEqual(job["reasoning_effort"], "medium")
        for row in read_jsonl(output / "manifest.jsonl"):
            point = row["answer"]["point"]
            response = {
                "status": "ok",
                "visual_steps": ["Locate the target.", "Check the label."],
                "final_click": dict(zip(("x", "y"), point, strict=True)),
                "review_reason": "",
            }
            self.assertTrue(validate_output(response, row)["valid"])
        # Actual downloader must reuse every already verified image, without HTTP.
        with patch("urllib.request.urlopen", side_effect=AssertionError("unexpected network")):
            repeat = prepare_groundcua_batch(portable, batch["batch_id"], output)
        self.assertEqual(repeat, summary)
        annotations = portable.parent / f"batch-{batch['batch_id']}" / "annotations.jsonl"
        annotations.write_text(annotations.read_text() + "{}\n")
        with self.assertRaisesRegex(ValueError, "checksum"):
            prepare_groundcua_batch(portable, batch["batch_id"], output)

    def test_wrong_archive_and_corrupt_plan_are_rejected_before_download(self):
        with patch("gui_trajectory.groundcua_distribution.ARCHIVE_SHA256", "0" * 64):
            with self.assertRaisesRegex(ValueError, "pinned"):
                partition_groundcua(self.archive, self.index, self.root / "bad")
        output = self.root / "partition"
        partition_groundcua(self.archive, self.index, output)
        plan = read_json(output / "plan.json")
        plan["teacher"]["model"] = "another-model"
        (output / "plan.json").write_text(json.dumps(plan))
        with self.assertRaisesRegex(ValueError, "plan"):
            prepare_groundcua_batch(output / "plan.json", "0000", self.root / "worker")

    def test_checkout_setup_reproduces_plan_without_images_and_resumes_offline(self):
        cache = self.root / "cache"
        cache.mkdir()
        shutil.copyfile(self.archive, cache / "instruction_tuning.tar.gz")
        shutil.copyfile(self.index, cache / "image-index.jsonl")
        output = self.root / "checkout-plan"
        with patch("urllib.request.urlopen", side_effect=AssertionError("unexpected network")):
            ready = setup_groundcua(output, cache)
            repeated = setup_groundcua(output, cache, ready["fingerprint"])
        self.assertEqual(ready, repeated)
        self.assertFalse(ready["images_downloaded"])
        with self.assertRaisesRegex(ValueError, "branch"):
            setup_groundcua(output, cache, "wrong-plan")

    def test_github_checkout_defaults_join_acquire_run_submit_and_next_batch(self):
        self.exercise_github_checkout(1)

    def test_lazy_multitrajectory_assignment_scales_excluded_source_slots(self):
        self.exercise_github_checkout(3)

    def exercise_github_checkout(self, trajectories):
        root = self.root
        project = Path(__file__).resolve().parents[1]
        shutil.copytree(project / "src", root / "src")
        for name in ("team", "pipeline"):
            shutil.copy2(project / name, root / name)
        plan_root = root / "data/groundcua-team20-v1"
        partition_groundcua(self.archive, self.index, plan_root)
        catalog = groundcua_campaign(
            plan_root / "plan.json",
            generation=generation_settings(trajectories_per_sample=trajectories),
        )
        write_json(root / "configs/groundcua-team20-campaign.json", catalog)
        # Seed verified image bytes only. acquire must prepare just the claimed batch.
        plan = load_plan(plan_root / "plan.json")
        for batch in plan["batches"]:
            prepared = plan_root / "prepared" / batch["batch_id"]
            write_json(
                prepared / "batch-source.json",
                {"fingerprint": plan["fingerprint"], "batch_id": batch["batch_id"]},
            )
            for image in read_json(plan_root / f"batch-{batch['batch_id']}" / "images.json"):
                target = prepared / image["path"]
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(self.images / target.name, target)
        binary = root / "bin/codex"
        binary.parent.mkdir()
        binary.write_text(f"#!{sys.executable}\n" + (project / "tests/fake_teacher.py").read_text())
        binary.chmod(0o755)
        local_python = root / ".venv/bin/python"
        local_python.parent.mkdir(parents=True)
        local_python.symlink_to(sys.executable)
        (root / ".pipeline-backend").write_text("local\n")
        environment = {
            **os.environ,
            "PATH": str(binary.parent) + ":" + os.environ["PATH"],
            "GUI_TEST_COUNTER": str(root / "calls"),
            "GUI_TEST_SCENARIO": "fixed_reference",
        }
        for key in ("GUI_TEAM_KEY", "GUI_TEAM_URL"):
            environment.pop(key, None)
        tasks, updates = {}, []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                response = {"ok": payload["key"] == "fixture-key"}
                if payload["action"] == "register":
                    for task in payload["tasks"]:
                        tasks.setdefault(task["batch_id"], {**task, "phase": "available"})
                elif payload["action"] == "acquire":
                    task = next((t for t in tasks.values() if t["phase"] == "reserved"), None)
                    task = task or next(
                        (t for t in tasks.values() if t["phase"] == "available"), None
                    )
                    if task:
                        task["phase"] = "reserved"
                    response["assignment"] = (
                        {"batch_id": task["batch_id"], "claim": "fixture-claim-" + task["batch_id"]}
                        if task
                        else None
                    )
                elif payload["action"] == "update":
                    updates.append(payload)
                    task = tasks[payload["batch_id"]]
                    if payload["status"] == "submitted":
                        response["ok"] = response["ok"] and payload["completed"] == task["total"]
                        task["phase"] = "submitted"
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(response).encode())

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        (root / ".env").write_text(
            f"GUI_TEAM_KEY=fixture-key\nGUI_TEAM_URL=http://127.0.0.1:{server.server_port}/exec\n"
        )

        def command(*args):
            response = subprocess.run(
                [str(root / "team"), "--config", "jobs/groundcua.json", *args],
                cwd=root,
                env=environment,
                capture_output=True,
                text=True,
            )
            self.assertEqual(response.returncode, 0, response.stdout + response.stderr)
            return response.stdout

        command("register", "--campaign", "configs/groundcua-team20-campaign.json")
        self.assertEqual(len(tasks), 20)
        self.assertEqual(sum(t["total"] for t in tasks.values()), 200 * trajectories)
        command("join", "--worker", "member-a", "--provider", "codex")
        with patch(
            "gui_trajectory.coordination.prepare_groundcua_assignment",
            side_effect=ValueError("fixture preparation interrupted"),
        ):
            with self.assertRaisesRegex(ValueError, "interrupted"):
                coordination.acquire(root, root / "jobs/groundcua.json")
        state = coordination.load_state(root, root / "jobs/groundcua.json")
        self.assertFalse(state["assignment"]["ready"])
        command("acquire")
        job = read_json(root / "jobs/groundcua.json")
        self.assertEqual(job["model"], "gpt-6.1-sol")
        self.assertEqual(job["reasoning_effort"], "medium")
        self.assertTrue((plan_root / "prepared/0000/manifest.jsonl").is_file())
        self.assertFalse((plan_root / "prepared/0001/manifest.jsonl").exists())
        self.assertIn('"resumed": true', command("acquire"))
        command("doctor")
        self.assertIn('"medium"', command("plan"))
        command("run", "--limit", "1")
        command("submit", "--output", "dist/partial.zip")
        self.assertNotEqual(tasks["0000"]["phase"], "submitted")
        self.assertIn('"resumed": true', command("acquire"))
        command("run")
        command("submit", "--output", "dist/complete.zip")
        self.assertEqual(tasks["0000"]["phase"], "submitted")
        final = next(p for p in reversed(updates) if p["status"] == "submitted")
        self.assertEqual(final["source_excluded"], trajectories)
        self.assertEqual(final["generated"] + final["source_excluded"], tasks["0000"]["total"])
        command("acquire")
        next_job = read_json(root / "jobs/groundcua.json")
        self.assertNotEqual(job["output"], next_job["output"])
        self.assertTrue((plan_root / "prepared/0001/manifest.jsonl").is_file())

    def test_all_twenty_worker_batches_generate_resume_review_and_submit_with_fake_teacher(self):
        plan_root = self.root / "partition"
        partition_groundcua(self.archive, self.index, plan_root)
        binary = self.root / "fake-codex"
        binary.write_text(
            f"#!{sys.executable}\n" + Path(__file__).with_name("fake_teacher.py").read_text()
        )
        binary.chmod(0o755)
        counter = self.root / "calls"

        def fake_download(url, path, expected):
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(self.images / path.name, path)
            return expected

        generated, invalid = 0, 0
        with patch.dict(
            os.environ, {"GUI_TEST_COUNTER": str(counter), "GUI_TEST_SCENARIO": "fixed_reference"}
        ):
            for batch in load_plan(plan_root / "plan.json")["batches"]:
                output = self.root / f"worker-{batch['batch_id']}"
                with patch(
                    "gui_trajectory.groundcua_distribution.download", side_effect=fake_download
                ):
                    prepared = prepare_groundcua_batch(
                        plan_root / "plan.json", batch["batch_id"], output
                    )
                job = read_json(output / "job.json")
                summary = generate(
                    output / job["manifest"],
                    job["provider"],
                    job["model"],
                    output / job["output"],
                    binary=str(binary),
                    retries=0,
                    reasoning_effort=job["reasoning_effort"],
                )
                self.assertEqual(summary["generated"], prepared["valid"])
                self.assertEqual(summary["failed"], 0)
                self.assertTrue(all(r["validation"]["valid"] for r in results(output / "run")))
                generated += summary["generated"]
                invalid += prepared["invalid"]
                before = counter.read_text()
                generate(
                    output / job["manifest"],
                    job["provider"],
                    job["model"],
                    output / job["output"],
                    binary=str(binary),
                    retries=0,
                    reasoning_effort=job["reasoning_effort"],
                )
                self.assertEqual(counter.read_text(), before)
                review(output / "run", output / "run/review")
                zipped = self.root / f"result-{batch['batch_id']}.zip"
                bundle_run(output / "run", zipped)
                with zipfile.ZipFile(zipped) as archive:
                    prefix = zipped.stem
                    stored = json.loads(archive.read(f"{prefix}/preparation/manifest.prepare.json"))
                    self.assertEqual(stored["invalid"], prepared["invalid"])
                    raw = archive.read(f"{prefix}/preparation/annotations.jsonl").splitlines()
                    self.assertEqual(len(raw), batch["records"])
        self.assertEqual((generated, invalid), (199, 1))
        self.assertEqual(int(counter.read_text()), 199)
