"""Separate all-parameter Qwen2-VL experiment, memory gate and full checkpoints."""

import gc
import math
import os
import random
import shutil
import tempfile
import time
from pathlib import Path

from .io import digest, file_digest, read_json, write_json, write_jsonl
from .pilot import GUI_INSTRUCTION, canonical_click, expert_target, report, rows
from .pilot_runtime import (
    Student,
    evaluate,
    preflight,
    prepare_projection,
    prepare_retention,
    validate_projected_target,
)

FULL_MODEL = "Qwen/Qwen2-VL-2B-Instruct"
FULL_REVISION = "1860c46f12b7449d0f5b426a7474ab715342bc65"
FULL_PARAMETERS = 2208985600


def parameter_scope(name):
    if "visual" not in name.split("."):
        return "language"
    return "projector" if "merger" in name.split(".") else "vision"


def checkpoint_signature(directory):
    directory = Path(directory)
    weights = sorted(directory.glob("model*.safetensors"))
    if not weights:
        raise ValueError("Full checkpoint has no model safetensors")
    metadata = [
        directory / name
        for name in ("config.json", "generation_config.json", "model.safetensors.index.json")
    ]
    return digest(
        {path.name: file_digest(path) for path in weights + [p for p in metadata if p.exists()]}
    )


def verify_checkpoint(checkpoint, config, require_optimizer=True):
    checkpoint = Path(checkpoint)
    complete = read_json(checkpoint / "complete.json")
    if complete["protocol_sha256"] != digest(config) or complete[
        "model_signature"
    ] != checkpoint_signature(checkpoint):
        raise ValueError("Full model checkpoint integrity differs from its committed metadata")
    if require_optimizer:
        state = checkpoint / "training-state.pt"
        if not state.exists() or complete["optimizer_sha256"] != file_digest(state):
            raise ValueError("Latest full optimizer state is missing or changed")
    return complete


def disk_budget(config, free_bytes, output=None):
    parameters = config.get("model_parameters", FULL_PARAMETERS)
    model_bytes = parameters * 2
    optimizer_bytes = math.ceil(parameters * 2.2)  # 8-bit moments, maps and small FP32 states.
    # Keep every model epoch, latest optimizer per condition, one transactional next optimizer.
    existing_models, existing_optimizer_conditions = 0, 0
    if output is not None:
        for condition in ("expert", "projection"):
            has_optimizer = False
            for epoch in range(1, config["epochs"] + 1):
                checkpoint = Path(output) / condition / f"epoch-{epoch}"
                if (checkpoint / "complete.json").exists() and list(
                    checkpoint.glob("model*.safetensors")
                ):
                    existing_models += 1
                    has_optimizer |= (checkpoint / "training-state.pt").exists()
            existing_optimizer_conditions += int(has_optimizer)
    remaining_models = max(0, config["epochs"] * 2 - existing_models)
    future_bytes = (
        model_bytes * remaining_models
        + optimizer_bytes * (2 - existing_optimizer_conditions)
        + (optimizer_bytes if remaining_models else 0)
    )
    reserve_bytes = 4 * 1024**3
    return {
        "free_bytes": free_bytes,
        "estimated_model_bytes": model_bytes,
        "estimated_optimizer_bytes": optimizer_bytes,
        "estimated_future_bytes": future_bytes,
        "existing_model_checkpoints": existing_models,
        "remaining_model_checkpoints": remaining_models,
        "existing_optimizer_conditions": existing_optimizer_conditions,
        "reserve_bytes": reserve_bytes,
        "ready": free_bytes >= future_bytes + reserve_bytes,
    }


def validate_protocol(output):
    output = Path(output)
    config = read_json(output / "protocol.json")
    if config.get("training_mode") != "full" or config.get("model_type") != "qwen2_vl":
        raise ValueError("This command requires a full-SFT Qwen2-VL protocol")
    if digest(config) != read_json(output / "protocol-identity.json")["sha256"]:
        raise ValueError("Full-SFT protocol was modified after preparation")
    partitions = {name: rows(output / f"{name}.jsonl") for name in ("train", "dev", "test")}
    if digest(partitions) != config["split_content_fingerprint"]:
        raise ValueError("Full-SFT splits changed after preparation")
    return config, partitions


def prepare(source, output):
    source, output = Path(source).resolve(), Path(output).resolve()
    if output.exists():
        raise ValueError("Full-SFT output already exists; choose a new directory")
    original = read_json(source / "protocol.json")
    if digest(original) != read_json(source / "protocol-identity.json")["sha256"]:
        raise ValueError("Source pilot protocol changed")
    if original.get("limits", {}).get("train") is not None:
        raise ValueError("The full-SFT source must use the entire frozen train split")
    partitions = {name: rows(source / f"{name}.jsonl") for name in ("train", "dev", "test")}
    if digest(partitions) != original["split_content_fingerprint"]:
        raise ValueError("Source pilot split content changed")
    for partition in partitions.values():
        for row in partition:
            row["image_path"] = os.path.relpath(source / row["image_path"], output)
    config = {
        **original,
        "protocol_version": 2,
        "training_mode": "full",
        "model": FULL_MODEL,
        "model_revision": FULL_REVISION,
        "model_type": "qwen2_vl",
        "model_license": "apache-2.0",
        "model_parameters": FULL_PARAMETERS,
        "learning_rate": 5e-6,
        "optimizer": "bitsandbytes.AdamW8bit",
        "optimizer_version": "0.48.2",
        "optimizer_state_retention": (
            "latest committed epoch per condition; older model weights retained"
        ),
        "trainable_scope": "all model parameters, including vision encoder and projector",
        "native_coordinate_mode": "qwen2_vl_1000",
        "source_protocol_sha256": digest(original),
        "source_pilot": os.path.relpath(source, output),
        "split_content_fingerprint": digest(partitions),
        "scope": "single-seed all-parameter BF16 SFT; same frozen complete train/dev/test IDs",
    }
    output.mkdir(parents=True)
    for name, part in partitions.items():
        write_jsonl(output / f"{name}.jsonl", part)
    write_json(output / "protocol.json", config)
    write_json(output / "protocol-identity.json", {"sha256": digest(config)})
    if (source / "retention.jsonl").exists():
        selected = prepare_retention(source, original)
        write_jsonl(output / "retention.jsonl", selected)
        shutil.copyfile(source / "retention-selection.json", output / "retention-selection.json")
    budget = disk_budget(config, shutil.disk_usage(output).free, output)
    write_json(output / "disk-preflight.json", budget)
    return {"output": str(output), "ready": budget["ready"], "disk": budget, **config}


def enable_full_training(student):
    parameters = list(student.model.named_parameters())
    for _, parameter in parameters:
        parameter.requires_grad_(True)
    counts = {
        scope: sum(p.numel() for name, p in parameters if parameter_scope(name) == scope)
        for scope in ("language", "vision", "projector")
    }
    if any(count == 0 for count in counts.values()):
        raise ValueError("Full-SFT must expose language, vision and projector parameters")
    if not all(parameter.requires_grad for _, parameter in parameters):
        raise ValueError("Full-SFT contains frozen parameters")
    student.model.gradient_checkpointing_enable(
        gradient_checkpointing_kwargs={"use_reentrant": False}
    )
    student.model.enable_input_require_grads()
    student.model.config.use_cache = False
    return counts


def optimizer_for(student, config):
    import bitsandbytes as bnb

    if bnb.__version__ != config["optimizer_version"]:
        raise ValueError("bitsandbytes version differs from the frozen full-SFT protocol")
    return bnb.optim.AdamW8bit(
        student.model.parameters(), lr=config["learning_rate"], weight_decay=0, min_8bit_size=4096
    )


def cpu_prompt(processor, root, row):
    from PIL import Image

    with Image.open(root / row["image_path"]) as original:
        image = original.convert("RGB")
    message = [
        {
            "role": "user",
            "content": [
                {"type": "image"},
                {"type": "text", "text": GUI_INSTRUCTION + row["instruction"]},
            ],
        }
    ]
    text = processor.apply_chat_template(message, tokenize=False, add_generation_prompt=True)
    return processor(text=[text], images=[image], return_tensors="pt")


def worst_examples(student, records, sample_count):
    ranked = []
    for index, row in enumerate(records):
        prompt = cpu_prompt(student.processor, student.root, row)
        prefix = prompt["input_ids"].shape[1]
        expert_tokens = (
            len(student.tokenizer.encode(expert_target(row), add_special_tokens=False)) + 1
        )
        projected_tokens = (
            student.config["max_new_tokens"]
            + len(student.tokenizer.encode("\n" + canonical_click(row), add_special_tokens=False))
            + 1
        )
        total = prefix + max(expert_tokens, projected_tokens)
        grid = prompt["image_grid_thw"].tolist()
        ranked.append(
            {
                "id": row["id"],
                "prompt_tokens": prefix,
                "expert_target_tokens": expert_tokens,
                "projected_stress_target_tokens": projected_tokens,
                "worst_total_tokens": total,
                "image_grid_thw": grid,
                "vision_patch_count": sum(math.prod(dimensions) for dimensions in grid),
                "row": row,
            }
        )
        if (index + 1) % 128 == 0:
            print(f"memory probe rank: {index + 1}/{len(records)}", flush=True)
    ranked.sort(key=lambda item: (-item["worst_total_tokens"], item["id"]))
    selected = [ranked[0]]
    visual_max = min(ranked, key=lambda item: (-item["vision_patch_count"], item["id"]))
    if visual_max["id"] != selected[0]["id"]:
        selected.append(visual_max)
    for item in ranked:
        if len(selected) >= sample_count:
            break
        if item["id"] not in {chosen["id"] for chosen in selected}:
            selected.append(item)
    return selected, ranked


def stress_target(student, row):
    tokens = student.tokenizer.encode(
        "The requested element is visible in this screenshot. " * student.config["max_new_tokens"],
        add_special_tokens=False,
    )[: student.config["max_new_tokens"]]
    return student.tokenizer.decode(tokens, skip_special_tokens=True) + "\n" + canonical_click(row)


def gradient_and_snapshots(student):
    torch = student.torch
    scopes = {
        name: {
            "gradient_norm_squared": 0.0,
            "parameters_with_gradient": 0,
            "parameters_with_nonzero_gradient": 0,
        }
        for name in ("language", "vision", "projector")
    }
    snapshots = []
    for name, parameter in student.model.named_parameters():
        scope = parameter_scope(name)
        snapshots.append((scope, parameter, parameter.detach().to("cpu", copy=True)))
        if parameter.grad is None:
            continue
        norm = float(torch.linalg.vector_norm(parameter.grad, dtype=torch.float32))
        if not math.isfinite(norm):
            raise ValueError("Full-SFT probe has non-finite gradients")
        scopes[scope]["parameters_with_gradient"] += 1
        scopes[scope]["parameters_with_nonzero_gradient"] += int(norm > 0)
        scopes[scope]["gradient_norm_squared"] += norm**2
    return scopes, snapshots


def changed_parameters(student, snapshots):
    changed = {
        scope: {
            "parameter_tensors_changed": 0,
            "parameter_values_changed": 0,
            "compared_values": 0,
            "max_abs_delta": 0.0,
        }
        for scope in ("language", "vision", "projector")
    }
    for scope, parameter, before in snapshots:
        after = parameter.detach().view(-1)
        before = before.view(-1)
        count, maximum = 0, 0.0
        for offset in range(0, parameter.numel(), 1024 * 1024):
            difference = (
                after[offset : offset + 1024 * 1024].to("cpu").float()
                - before[offset : offset + 1024 * 1024].float()
            )
            if not student.torch.isfinite(difference).all():
                raise ValueError("Full-SFT optimizer produced a non-finite parameter update")
            count += int(student.torch.count_nonzero(difference))
            maximum = max(maximum, float(difference.abs().max()))
        changed[scope]["parameter_tensors_changed"] += int(count > 0)
        changed[scope]["parameter_values_changed"] += count
        changed[scope]["compared_values"] += parameter.numel()
        changed[scope]["max_abs_delta"] = max(changed[scope]["max_abs_delta"], maximum)
    return changed


def optimizer_state_summary(optimizer):
    import torch

    counts, sizes, devices, seen = {}, {}, {}, set()
    for state in optimizer.state.values():
        for value in state.values():
            if not isinstance(value, torch.Tensor):
                continue
            identity = (str(value.device), value.untyped_storage().data_ptr())
            if identity in seen:
                continue
            seen.add(identity)
            dtype = str(value.dtype)
            counts[dtype] = counts.get(dtype, 0) + 1
            size = value.untyped_storage().nbytes()
            sizes[dtype] = sizes.get(dtype, 0) + size
            devices[str(value.device)] = devices.get(str(value.device), 0) + size
    return {
        "unique_state_tensors_by_dtype": counts,
        "state_bytes_by_dtype": sizes,
        "state_bytes_by_device": devices,
        "total_state_bytes": sum(sizes.values()),
    }


def probe(output, sample_count=2, steps=2):
    output = Path(output).resolve()
    config, partitions = validate_protocol(output)
    if sample_count < 2 or steps < 2:
        raise ValueError(
            "Memory probe requires at least two worst examples and two optimizer steps"
        )
    result = {
        "ready": False,
        "protocol_sha256": digest(config),
        "probe_steps_per_case": steps,
        "worst_sample_count": sample_count,
        "probe_weights_discarded": True,
    }
    student = None
    started = time.monotonic()
    try:
        ready = preflight(output)
        result["gpu"] = ready
        if not ready["ready"]:
            result["failure"] = "CUDA/BF16 preflight failed"
            return result
        student = Student(config, output)
        result["trainable_parameters_by_scope"] = enable_full_training(student)
        selected, ranked = worst_examples(student, partitions["train"], sample_count)
        write_json(
            output / "memory-probe-ranking.json",
            [{k: v for k, v in item.items() if k != "row"} for item in ranked],
        )
        result["ranked_train_examples"] = len(ranked)
        if any(item["worst_total_tokens"] > config["max_sequence_length"] for item in ranked):
            result["failure"] = "At least one full-train example exceeds the frozen sequence budget"
            return result
        torch = student.torch
        optimizer = optimizer_for(student, config)
        result["cases"] = []
        result["gradient_accumulation"] = config["gradient_accumulation"]
        result["selection_policy"] = (
            "include max total tokens and max vision patches, then ranked examples"
        )
        torch.cuda.reset_peak_memory_stats()
        for item in selected:
            row = item["row"]
            mode = (
                "expert"
                if item["expert_target_tokens"] > item["projected_stress_target_tokens"]
                else "projected_stress"
            )
            target = expert_target(row) if mode == "expert" else stress_target(student, row)
            case = {
                "id": row["id"],
                "target_mode": mode,
                "steps": [],
                "worst_total_tokens": item["worst_total_tokens"],
                "vision_patch_count": item["vision_patch_count"],
            }
            result["cases"].append(case)
            for step in range(steps):
                student.model.train()
                optimizer.zero_grad(set_to_none=True)
                for _micro in range(config["gradient_accumulation"]):
                    prompt = student.prompt(GUI_INSTRUCTION + row["instruction"], row)
                    batch, _ = student.response_batch(prompt, target)
                    actual_tokens = batch["input_ids"].shape[1]
                    with torch.autocast("cuda", dtype=torch.bfloat16):
                        loss = student.model(**batch, use_cache=False).loss
                    if not torch.isfinite(loss):
                        raise ValueError("Full-SFT memory probe produced non-finite loss")
                    (loss / config["gradient_accumulation"]).backward()
                    loss_value = float(loss.detach())
                    del batch, prompt, loss
                scopes, snapshots = gradient_and_snapshots(student)
                torch.nn.utils.clip_grad_norm_(student.model.parameters(), 1)
                optimizer.step()
                changes = changed_parameters(student, snapshots)
                step_result = {
                    "step": step + 1,
                    "loss": loss_value,
                    "actual_sequence_tokens": actual_tokens,
                    "gradient_scopes": scopes,
                    "actual_parameter_updates": changes,
                    "optimizer_state": optimizer_state_summary(optimizer),
                }
                case["steps"].append(step_result)
                print(
                    f"full memory probe {row['id']} {mode}: optimizer step {step + 1}/{steps}",
                    flush=True,
                )
                if any(
                    scopes[scope]["parameters_with_nonzero_gradient"] == 0
                    or changes[scope]["parameter_values_changed"] == 0
                    for scope in scopes
                ):
                    raise ValueError(
                        "Probe did not observe real gradients and updates in every scope"
                    )
                del snapshots
        torch.cuda.synchronize()
        free, total = torch.cuda.mem_get_info()
        headroom = 1024**3
        enough_room = torch.cuda.max_memory_reserved() <= total - headroom and free >= headroom
        result.update(
            ready=enough_room,
            peak_allocated_bytes=torch.cuda.max_memory_allocated(),
            peak_reserved_bytes=torch.cuda.max_memory_reserved(),
            free_bytes=free,
            total_bytes=total,
            minimum_headroom_bytes=headroom,
            parameter_dtypes=sorted({str(p.dtype) for p in student.model.parameters()}),
            trainable_parameters=sum(result["trainable_parameters_by_scope"].values()),
        )
        if not enough_room:
            result["failure"] = "Less than 1 GiB measured VRAM headroom at the frozen settings"
        del optimizer
    except Exception as exc:
        # Do not print configuration/environment or authentication payloads.
        result["failure"] = f"{type(exc).__name__}: {str(exc)[:500]}"
        import torch

        if torch.cuda.is_initialized():
            result.update(
                peak_allocated_bytes=torch.cuda.max_memory_allocated(),
                peak_reserved_bytes=torch.cuda.max_memory_reserved(),
                free_bytes=torch.cuda.mem_get_info()[0],
                oom=isinstance(exc, torch.OutOfMemoryError),
            )
    finally:
        if student is not None:
            student.close()
        result["seconds"] = time.monotonic() - started
        write_json(output / "memory-probe.json", result)
    return result


def save_checkpoint(student, optimizer, scheduler, output, condition, epoch, stats):
    root = output / condition
    root.mkdir(exist_ok=True)
    destination = root / f"epoch-{epoch}"
    if destination.exists():
        raise ValueError("Refusing to overwrite an existing full checkpoint")
    temporary = Path(tempfile.mkdtemp(prefix=f".epoch-{epoch}-", dir=root))
    try:
        student.model.save_pretrained(temporary, safe_serialization=True, max_shard_size="2GB")
        student.torch.save(
            {"optimizer": optimizer.state_dict(), "scheduler": scheduler.state_dict()},
            temporary / "training-state.pt",
        )
        complete = {
            **stats,
            "epoch": epoch,
            "protocol_sha256": digest(student.config),
            "model_signature": checkpoint_signature(temporary),
            "optimizer_sha256": file_digest(temporary / "training-state.pt"),
        }
        write_json(temporary / "complete.json", complete)
        temporary.rename(destination)
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)
    # Only retire optimizer files created by THIS full run, after the new transaction committed.
    for old_epoch in range(1, epoch):
        previous = root / f"epoch-{old_epoch}"
        marker = previous / "complete.json"
        state = previous / "training-state.pt"
        if marker.exists() and state.exists():
            previous_complete = read_json(marker)
            if previous_complete["protocol_sha256"] != digest(student.config):
                raise ValueError("Refusing to retire optimizer state from another experiment")
            state.unlink()
            write_json(
                previous / "optimizer-retired.json",
                {"superseded_by_epoch": epoch, "model_weights_retained": True},
            )
    return destination


def train_full(
    student, config, training, targets, output, condition, dev, test, retention, start_epoch
):
    torch = student.torch
    scope_counts = enable_full_training(student)
    optimizer = optimizer_for(student, config)
    total_steps = math.ceil(len(training) / config["gradient_accumulation"]) * config["epochs"]
    scheduler = torch.optim.lr_scheduler.LambdaLR(
        optimizer, lambda step: 0.5 * (1 + math.cos(math.pi * min(step, total_steps) / total_steps))
    )
    if start_epoch:
        checkpoint = output / condition / f"epoch-{start_epoch}"
        verify_checkpoint(checkpoint, config)
        state = torch.load(checkpoint / "training-state.pt", map_location="cpu", weights_only=True)
        optimizer.load_state_dict(state["optimizer"])
        scheduler.load_state_dict(state["scheduler"])
        del state
        evaluate(
            student, output, f"{condition}-epoch-{start_epoch}", start_epoch, dev, test, retention
        )
    accumulation = config["gradient_accumulation"]
    for epoch in range(start_epoch + 1, config["epochs"] + 1):
        student.model.train()
        order = list(training)
        random.Random(config["seed"] + epoch).shuffle(order)
        optimizer.zero_grad(set_to_none=True)
        started = time.monotonic()
        losses, supervised_tokens = [], 0
        torch.cuda.reset_peak_memory_stats()
        for index, row in enumerate(order):
            prompt = student.prompt(GUI_INSTRUCTION + row["instruction"], row)
            batch, prefix = student.response_batch(prompt, targets[row["id"]])
            group_size = min(accumulation, len(order) - (index // accumulation) * accumulation)
            with torch.autocast("cuda", dtype=torch.bfloat16):
                loss = student.model(**batch, use_cache=False).loss
            if not torch.isfinite(loss):
                raise ValueError("Full-SFT produced non-finite loss")
            (loss / group_size).backward()
            losses.append(float(loss.detach()))
            supervised_tokens += batch["input_ids"].shape[1] - prefix
            if (index + 1) % accumulation == 0 or index + 1 == len(order):
                torch.nn.utils.clip_grad_norm_(student.model.parameters(), 1)
                optimizer.step()
                scheduler.step()
                optimizer.zero_grad(set_to_none=True)
            if (index + 1) % 16 == 0:
                print(f"full {condition} epoch {epoch}: {index + 1}/{len(order)}", flush=True)
        save_checkpoint(
            student,
            optimizer,
            scheduler,
            output,
            condition,
            epoch,
            {
                "mean_loss": sum(losses) / len(losses),
                "supervised_tokens": supervised_tokens,
                "seconds": time.monotonic() - started,
                "trainable_parameters_by_scope": scope_counts,
                "trainable_parameters": sum(scope_counts.values()),
                "peak_memory_bytes": torch.cuda.max_memory_allocated(),
                "peak_reserved_bytes": torch.cuda.max_memory_reserved(),
            },
        )
        evaluate(student, output, f"{condition}-epoch-{epoch}", epoch, dev, test, retention)
    del optimizer, scheduler
    gc.collect()


def run(output, stage="all", preflight_only=False, projection_limit=None):
    output = Path(output).resolve()
    config, partitions = validate_protocol(output)
    training, dev, test = (partitions[name] for name in ("train", "dev", "test"))
    gpu = preflight(output)
    if not gpu["ready"] or preflight_only:
        return gpu
    import torch

    random.seed(config["seed"])
    torch.manual_seed(config["seed"])
    torch.backends.cuda.matmul.allow_tf32 = False
    if stage in ("all", "expert", "projected-train"):
        memory = read_json(output / "memory-probe.json")
        if not memory["ready"] or memory["protocol_sha256"] != digest(config):
            raise ValueError(
                "A successful matching full-SFT memory probe is required before training"
            )
        budget = disk_budget(config, shutil.disk_usage(output).free, output)
        write_json(output / "disk-preflight.json", budget)
        if not budget["ready"]:
            return {
                "ready": False,
                "failure": "Insufficient free disk for full checkpoints",
                "disk": budget,
            }
    retention = prepare_retention(output, config)
    if stage in ("all", "base", "projection"):
        student = Student(config, output)
        try:
            if stage in ("all", "base"):
                evaluate(student, output, "base", 0, dev, test, retention)
            if stage in ("all", "projection"):
                prepare_projection(
                    student,
                    training[:projection_limit] if projection_limit else training,
                    output,
                    config,
                )
        finally:
            student.close()
    if stage in ("all", "expert", "projected-train"):
        conditions = (
            ("expert", "projection")
            if stage == "all"
            else ("projection" if stage == "projected-train" else "expert",)
        )
        for condition in conditions:
            targets = {row["id"]: expert_target(row) for row in training}
            if condition == "projection":
                for row in training:
                    item = read_json(output / "projection" / f"{row['id']}.json")
                    if item["protocol_sha256"] != digest(config):
                        raise ValueError(
                            "2B projection target belongs to a different model/protocol"
                        )
                    targets[row["id"]] = item["target"]
            completed = [
                epoch
                for epoch in range(1, config["epochs"] + 1)
                if (output / condition / f"epoch-{epoch}/complete.json").exists()
            ]
            start_epoch = max(completed, default=0)
            checkpoint = output / condition / f"epoch-{start_epoch}" if start_epoch else None
            if checkpoint is not None:
                verify_checkpoint(checkpoint, config)
            torch.manual_seed(config["seed"])
            student = Student(config, output, checkpoint=checkpoint)
            try:
                if condition == "projection":
                    for row in training:
                        validate_projected_target(student, row, targets[row["id"]], config)
                train_full(
                    student,
                    config,
                    training,
                    targets,
                    output,
                    condition,
                    dev,
                    test,
                    retention,
                    start_epoch,
                )
            finally:
                student.close()
    if (output / "evaluations/base/metrics.json").exists():
        return report(output)
    return {"ready": True, "stage": stage}
