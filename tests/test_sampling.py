import csv
import os
import re
import unittest
from unittest.mock import patch

import test_pipeline as fixtures

from gui_trajectory.bundles import bundle_run
from gui_trajectory.campaign import build_campaign, campaign_variants, load_campaign
from gui_trajectory.cli import parser
from gui_trajectory.io import digest, load_manifest, read_jsonl, write_json
from gui_trajectory.operations import merge
from gui_trajectory.review import export, results, review
from gui_trajectory.sampling import generation_settings, trajectory_statistics
from gui_trajectory.training_dataset import build_training_dataset


class SamplingTest(unittest.TestCase):
    setUp = fixtures.PipelineTest.setUp
    prepare_samples = fixtures.PipelineTest.prepare_samples
    run_teacher = fixtures.PipelineTest.run_teacher
    accept_sheet = fixtures.PipelineTest.accept_sheet

    def test_slots_partial_resume_and_legacy_identity(self):
        self.prepare_samples(2)
        self.run_teacher(directory="legacy")
        original = results(self.root / "legacy")
        for r in original:
            self.assertNotIn("generation", r["config"])
            self.assertEqual(r["job_id"], digest([r["sample_id"], r["config"], 0])[:32])
        self.assertEqual(
            self.run_teacher(directory="legacy", trajectories_per_sample=1)["skipped"], 2
        )
        first = self.run_teacher(trajectories_per_sample=3, limit=2)
        self.assertEqual(first["generated"], 2)
        self.assertEqual(first["expected_trajectories"], 6)
        resumed = self.run_teacher(trajectories_per_sample=3)
        self.assertEqual((resumed["generated"], resumed["skipped"]), (4, 2))
        saved = results(self.root / "run")
        self.assertEqual(len({r["job_id"] for r in saved}), 6)
        for sample in load_manifest(self.manifest):
            self.assertEqual(
                {r["generation_index"] for r in saved if r["sample_id"] == sample["sample_id"]},
                {0, 1, 2},
            )
        self.assertEqual(resumed["unique_trajectories"], 6)
        self.assertEqual(resumed["duplicate_trajectories"], 0)
        before = self.counter.read_text()
        for options in (
            {"trajectories_per_sample": 4},
            {"trajectories_per_sample": 3, "diversity": "prompted"},
        ):
            with self.assertRaisesRegex(ValueError, "settings"):
                self.run_teacher(**options)
        self.assertEqual(self.counter.read_text(), before)

    def test_exact_duplicate_retry(self):
        self.prepare_samples(1)
        with patch.dict(os.environ, {"GUI_TEST_SCENARIO": "duplicate_once"}):
            report = self.run_teacher(trajectories_per_sample=2)
        self.assertEqual(report["duplicates_rejected"], 1)
        self.assertEqual(report["generated"], 2)
        self.assertEqual(self.counter.read_text(), "3")
        self.assertEqual(
            len({r["generation_prompt_sha256"] for r in results(self.root / "run")}), 1
        )

    def test_duplicate_exhaustion_resume_and_scope(self):
        self.prepare_samples(2)
        with patch.dict(os.environ, {"GUI_TEST_SCENARIO": "constant"}):
            self.run_teacher(trajectories_per_sample=2, limit=1)
            report = self.run_teacher(trajectories_per_sample=2)
        self.assertEqual(report["failed"], 2)
        self.assertEqual(report["duplicates_rejected"], 6)
        self.assertEqual(self.counter.read_text(), "8")
        self.assertEqual(report["completed_trajectories"], 2)
        resumed = self.run_teacher(trajectories_per_sample=2)
        self.assertEqual((resumed["generated"], resumed["skipped"]), (2, 2))

    def test_prompted_variants_and_retry_keep_recipe_and_reference(self):
        self.prepare_samples(1)
        folder = self.root / "prompts"
        kwargs = dict(
            trajectories_per_sample=3,
            diversity="prompted",
            diversity_strength="high",
            generation_seed=7,
        )
        with patch.dict(
            os.environ, {"GUI_TEST_SCENARIO": "first_failure", "GUI_TEST_PROMPTS": str(folder)}
        ):
            first = self.run_teacher(**kwargs)
        self.assertEqual((first["failed"], first["generated"]), (1, 2))
        with patch.dict(os.environ, {"GUI_TEST_PROMPTS": str(folder)}):
            resumed = self.run_teacher(**kwargs)
        self.assertEqual((resumed["generated"], resumed["skipped"]), (1, 2))
        # Retrying a failed slot reproduces its exact rendered prompt.
        self.assertEqual((folder / "1.txt").read_text(), (folder / "4.txt").read_text())
        saved = results(self.root / "run")
        self.assertEqual(len({r["generation_prompt_sha256"] for r in saved}), 3)
        self.assertEqual(len({r["diversity_focus"] for r in saved}), 3)
        for r in saved:
            self.assertFalse(r["config"]["generation"]["temperature_applied"])
            self.assertTrue(r["validation"]["valid"])
            self.assertEqual(r["response"]["final_click"], {"x": 0.5, "y": 0.5})
        for options in ({**kwargs, "generation_seed": 8}, {**kwargs, "diversity_strength": "low"}):
            with self.assertRaisesRegex(ValueError, "settings"):
                self.run_teacher(**options)

    def test_nonce_only_changes_fixed_prefix_and_resumes_identically(self):
        self.prepare_samples(1)
        folder = self.root / "nonce-prompts"
        kwargs = dict(trajectories_per_sample=3, diversity="nonce", generation_seed=17)
        with patch.dict(os.environ, {"GUI_TEST_PROMPTS": str(folder)}):
            self.assertEqual(self.run_teacher(limit=1, **kwargs)["generated"], 1)
            self.assertEqual(self.run_teacher(**kwargs)["generated"], 2)
            self.assertEqual(self.run_teacher(**kwargs)["skipped"], 3)
        prompts = [(folder / f"{i}.txt").read_text() for i in (1, 2, 3)]
        identifiers = [
            re.match(r"Sample identifier: ([0-9a-f]{32})\n", p).group(1) for p in prompts
        ]
        self.assertEqual(len(set(identifiers)), 3)
        bodies = [p.split("\n\n", 1)[1] for p in prompts]
        self.assertEqual(len(set(bodies)), 1)
        self.assertTrue(bodies[0].startswith("You are writing an expert demonstration"))
        self.assertNotIn("Independent demonstration variant", prompts[0])
        self.assertNotIn("evidence focus", prompts[0])
        for result in results(self.root / "run"):
            self.assertEqual(result["diversity_focus"], "nonce-only")
            self.assertEqual(
                result["generation_prompt_sha256"], digest(prompts[result["generation_index"]])
            )
            self.assertTrue(result["validation"]["valid"])
        with self.assertRaisesRegex(ValueError, "settings"):
            self.run_teacher(**{**kwargs, "generation_seed": 18})
        with self.assertRaisesRegex(ValueError, "strength"):
            generation_settings(diversity="nonce", diversity_strength="high")
        # Adding a nonce mode must not change the already published recipe identities.
        self.assertEqual(
            generation_settings(10, "prompted")["recipe_sha256"],
            "f1c26616d5b5fca8e7d54fa309320566b11a34341284607af26c25ecd29172ac",
        )

    def test_both_providers_and_portable_multitrajectory_exports(self):
        self.prepare_samples(1)
        runs = []
        for provider in ("codex", "claude"):
            self.run_teacher(provider=provider, directory=provider, trajectories_per_sample=3)
            run = self.root / provider
            scores = self.accept_sheet(provider)
            exported = self.root / f"{provider}.jsonl"
            self.assertEqual(export(run, scores, exported, allow_pilot=True)["exported"], 3)
            self.assertEqual({r["generation_index"] for r in results(run)}, {0, 1, 2})
            with scores.open() as stream:
                self.assertEqual(len(list(csv.DictReader(stream))), 3)
            review(run, run / "review")
            self.assertIn("Generation index", (run / "review/review.html").read_text())
            runs.append(run)
        merged = self.root / "merged"
        self.assertEqual(merge(runs, merged), {"samples": 1, "jobs": 6})
        # Scores are separate; package each original run to retain their human review.
        archives = []
        for i, run in enumerate(runs):
            archive = self.root / f"results-{i}.zip"
            bundle_run(run, archive)
            archives.append(archive)
        output = self.root / "sft"
        summary = build_training_dataset(archives, output)
        self.assertEqual(summary["train"], 6)
        metadata = read_jsonl(output / "train/metadata.jsonl")
        self.assertEqual({r["generation_index"] for r in metadata}, {0, 1, 2})
        self.assertEqual(len(list((output / "train/images").glob("*"))), 1)

    def test_duplicate_summary_preserves_malformed_completed_responses(self):
        saved = [
            {"sample_id": "same", "state": "completed", "response": value}
            for value in (None, None, {"visual_steps": [1], "status": "ok"})
        ]
        summary = trajectory_statistics(saved)
        self.assertEqual(summary["completed_trajectories"], 3)
        self.assertEqual(summary["unique_trajectories"], 2)
        self.assertEqual(summary["duplicate_trajectories"], 1)

    def test_validation_dry_run_and_campaign_identity(self):
        self.prepare_samples(1)
        for value in (0, -1, 1.5, True, 1001):
            with self.assertRaises(ValueError):
                generation_settings(trajectories_per_sample=value)
        for value in (0, 0.7, float("nan")):
            with self.assertRaisesRegex(ValueError, "temperature"):
                self.run_teacher(temperature=value, dry_run=True)
        planned = self.run_teacher(trajectories_per_sample=3, limit=2, dry_run=True)
        self.assertEqual(planned["total_trajectories"], 3)
        self.assertEqual(planned["planned_calls"], 2)
        self.assertFalse(self.counter.exists())
        args = parser().parse_args(
            [
                "generate",
                "--manifest",
                str(self.manifest),
                "--provider",
                "codex",
                "--output",
                str(self.root / "run"),
                "--trajectories-per-sample",
                "3",
                "--diversity",
                "prompted",
            ]
        )
        self.assertEqual(args.trajectories_per_sample, 3)
        legacy = build_campaign(self.manifest, "single")
        self.assertNotIn("generation", legacy)
        catalog = build_campaign(
            self.manifest, "multi", trajectories_per_sample=3, diversity="prompted"
        )
        path = self.root / "campaign.json"
        write_json(path, catalog)
        self.assertEqual(load_campaign(path, self.manifest), catalog)
        forked = self.root / "campaign-variants.json"
        campaign_variants(path, forked, "multi-v2", trajectories_per_sample=4, diversity="prompted")
        clone = load_campaign(forked, self.manifest)
        self.assertEqual(clone["batches"], catalog["batches"])
        self.assertEqual(clone["generation"]["trajectories_per_sample"], 4)
        with self.assertRaisesRegex(ValueError, "new campaign name"):
            campaign_variants(path, self.root / "invalid.json", "multi")
        catalog["generation"]["diversity_strength"] = "low"
        write_json(path, catalog)
        with self.assertRaisesRegex(ValueError, "fingerprint"):
            load_campaign(path)

    def test_exact_only(self):
        from gui_trajectory.sampling import explanation_key

        def key(*steps):
            return explanation_key(
                {
                    "sample_id": "one",
                    "state": "completed",
                    "validation": {"valid": True},
                    "response": {"status": "ok", "visual_steps": list(steps)},
                }
            )

        for steps in [("A ", "B"), ("a", "B"), ("B", "A"), ("A B",), ("A", "B.")]:
            self.assertNotEqual(key("A", "B"), key(*steps))
