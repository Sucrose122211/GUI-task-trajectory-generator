import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from gui_trajectory.io import digest, read_json, write_json, write_jsonl
from gui_trajectory.pilot import parse_native_point, rows
from gui_trajectory.pilot_full import (
    FULL_MODEL,
    FULL_REVISION,
    checkpoint_signature,
    disk_budget,
    enable_full_training,
    parameter_scope,
    prepare,
    save_checkpoint,
    validate_protocol,
    verify_checkpoint,
)


class FakeParameter:
    def __init__(self, count):
        self.count, self.requires_grad = count, False

    def requires_grad_(self, value):
        self.requires_grad = value

    def numel(self):
        return self.count


class FullPilotTest(unittest.TestCase):
    def source(self, root):
        source = root / "lora"
        source.mkdir()
        partitions = {
            name: [
                {
                    "id": name,
                    "image_path": f"../../images/{name}.png",
                    "reference_answer": {"point": [0.5, 0.5]},
                }
            ]
            for name in ("train", "dev", "test")
        }
        config = {
            "seed": 42,
            "epochs": 2,
            "limits": {"train": None},
            "learning_rate": 5e-5,
            "split_content_fingerprint": digest(partitions),
            "split_fingerprint": digest({name: [name] for name in partitions}),
            "max_pixels": 1024 * 1024,
            "model": "old-3B",
        }
        for name, partition in partitions.items():
            write_jsonl(source / f"{name}.jsonl", partition)
        write_json(source / "protocol.json", config)
        write_json(source / "protocol-identity.json", {"sha256": digest(config)})
        return source

    def test_full_protocol_preserves_frozen_ids_and_changes_model_scope_only(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = self.source(root)
            original = (source / "protocol.json").read_bytes()
            target = root / "new" / "full"
            prepare(source, target)
            config, partitions = validate_protocol(target)
            self.assertEqual(config["model"], FULL_MODEL)
            self.assertEqual(config["model_revision"], FULL_REVISION)
            self.assertEqual(config["training_mode"], "full")
            self.assertEqual(config["learning_rate"], 5e-6)
            for name in partitions:
                source_row = rows(source / f"{name}.jsonl")[0]
                row = partitions[name][0]
                self.assertEqual(row["id"], source_row["id"])
                self.assertEqual(
                    (source / source_row["image_path"]).resolve(),
                    (target / row["image_path"]).resolve(),
                )
            self.assertEqual((source / "protocol.json").read_bytes(), original)
            partitions["train"][0]["id"] = "changed"
            write_jsonl(target / "train.jsonl", partitions["train"])
            with self.assertRaisesRegex(ValueError, "splits changed"):
                validate_protocol(target)

    def test_full_scope_includes_language_vision_and_projector(self):
        parameters = [
            ("model.language_model.layers.0.weight", FakeParameter(10)),
            ("model.visual.blocks.0.weight", FakeParameter(20)),
            ("model.visual.merger.mlp.0.weight", FakeParameter(30)),
        ]
        seen = []
        model = SimpleNamespace(
            named_parameters=lambda: parameters,
            gradient_checkpointing_enable=lambda **kwargs: seen.append(kwargs),
            enable_input_require_grads=lambda: None,
            config=SimpleNamespace(use_cache=True),
        )
        counts = enable_full_training(SimpleNamespace(model=model))
        self.assertEqual(counts, {"language": 10, "vision": 20, "projector": 30})
        self.assertTrue(all(parameter.requires_grad for _, parameter in parameters))
        self.assertEqual(parameter_scope("visual.merger.weight"), "projector")
        self.assertFalse(model.config.use_cache)
        self.assertEqual(seen, [{"gradient_checkpointing_kwargs": {"use_reentrant": False}}])

    def test_disk_budget_counts_only_remaining_committed_checkpoints(self):
        config = {"model_parameters": 1000, "epochs": 2}
        empty = disk_budget(config, 10 * 1024**3)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            checkpoint = root / "expert/epoch-1"
            checkpoint.mkdir(parents=True)
            write_json(checkpoint / "complete.json", {"epoch": 1})
            (checkpoint / "model.safetensors").write_bytes(b"weight")
            (checkpoint / "training-state.pt").write_bytes(b"optimizer")
            resumed = disk_budget(config, 10 * 1024**3, root)
            self.assertEqual(resumed["existing_model_checkpoints"], 1)
            self.assertEqual(resumed["remaining_model_checkpoints"], 3)
            self.assertLess(resumed["estimated_future_bytes"], empty["estimated_future_bytes"])

    def test_checkpoint_commit_keeps_models_and_retires_only_own_old_optimizer(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def save_model(destination, **kwargs):
                (destination / "model.safetensors").write_bytes(b"weights")
                write_json(destination / "config.json", {"architecture": "fixture"})

            student = SimpleNamespace(
                config={"training_mode": "full"},
                model=SimpleNamespace(save_pretrained=save_model),
                torch=SimpleNamespace(save=lambda state, path: path.write_bytes(b"optimizer")),
            )
            optimizer = SimpleNamespace(state_dict=lambda: {})
            scheduler = SimpleNamespace(state_dict=lambda: {})
            first = save_checkpoint(student, optimizer, scheduler, root, "expert", 1, {})
            signature = checkpoint_signature(first)
            second = save_checkpoint(student, optimizer, scheduler, root, "expert", 2, {})
            self.assertTrue((first / "model.safetensors").exists())
            self.assertFalse((first / "training-state.pt").exists())
            self.assertTrue((second / "training-state.pt").exists())
            self.assertEqual(checkpoint_signature(first), signature)
            self.assertEqual(read_json(second / "complete.json")["model_signature"], signature)
            verify_checkpoint(second, student.config)
            write_json(second / "config.json", {"architecture": "changed"})
            with self.assertRaisesRegex(ValueError, "integrity"):
                verify_checkpoint(second, student.config)
            with self.assertRaisesRegex(ValueError, "overwrite"):
                save_checkpoint(student, optimizer, scheduler, root, "expert", 2, {})

    def test_native_coordinate_modes_are_declared_not_selected_from_ground_truth(self):
        text = "click(500,250)"
        full = parse_native_point(text, 2560, 1440, 1024 * 1024, "qwen2_vl_1000")
        lora = parse_native_point(text, 2560, 1440, 1024 * 1024)
        self.assertEqual(full["point"], [0.5, 0.25])
        self.assertNotEqual(full["point"], lora["point"])
        bbox = parse_native_point(
            "<|box_start|>(400,200),(600,300)<|box_end|>", 2560, 1440, 1024 * 1024, "qwen2_vl_1000"
        )
        self.assertEqual(bbox["point"], [0.5, 0.25])
        strict = parse_native_point("click(0.5,0.25)", 2560, 1440, 1024 * 1024, "qwen2_vl_1000")
        self.assertEqual(strict["point"], [0.5, 0.25])
        self.assertIsNone(
            parse_native_point(
                "click(500,250) or click(600,300)", 2560, 1440, 1024 * 1024, "qwen2_vl_1000"
            )
        )
