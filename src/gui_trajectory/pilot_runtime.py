"""Single-GPU frozen-base projection, LoRA SFT and pilot evaluation.

Heavy packages are imported only by this module's runtime entry points.
"""

import gc
import math
import random
import time
from pathlib import Path

from .io import digest, file_digest, read_json, write_json, write_jsonl
from .pilot import (
    GUI_INSTRUCTION,
    accept_projection,
    canonical_click,
    correct_click,
    expert_target,
    labels_for_response,
    parse_click,
    report,
    rows,
)


def preflight(output):
    import torch

    ready = torch.cuda.is_available()
    value = {"ready": ready, "torch": torch.__version__, "cuda_build": torch.version.cuda}
    if ready:
        value.update(
            gpu=torch.cuda.get_device_name(0),
            capability=list(torch.cuda.get_device_capability(0)),
            memory_bytes=torch.cuda.get_device_properties(0).total_memory,
            bf16=torch.cuda.is_bf16_supported(),
        )
        # Allocate and multiply to exercise actual kernel/architecture compatibility.
        probe = torch.ones((16, 16), device="cuda", dtype=torch.bfloat16)
        assert float((probe @ probe)[0, 0]) == 16
        value["ready"] = value["bf16"]
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    write_json(output / "gpu-preflight.json", value)
    return value


def prepare_retention(output, config):
    destination = output / "retention.jsonl"
    if destination.exists():
        selected = rows(destination)
        selection = read_json(output / "retention-selection.json")
        if (
            len(selected) != config["retention_count"]
            or selection["fingerprint"] != digest(selected)
            or selection["revision"] != config["retention_revision"]
            or selection["seed"] != config["seed"]
        ):
            raise ValueError("Existing retention selection differs from the protocol")
        return selected
    import pyarrow.parquet as pq
    from huggingface_hub import hf_hub_download

    path = hf_hub_download(
        config["retention_dataset"],
        config["retention_file"],
        repo_type="dataset",
        revision=config["retention_revision"],
    )
    source = pq.read_table(path).to_pylist()
    groups = {}
    for index, row in enumerate(source):
        subject = row["subject"]
        groups.setdefault(subject, []).append(
            {
                "id": f"{subject}:{index}",
                "subject": subject,
                "question": row["question"],
                "choices": row["choices"],
                "answer": int(row["answer"]),
            }
        )
    rng = random.Random(config["seed"])
    for subject in sorted(groups):
        rng.shuffle(groups[subject])
    subjects = sorted(groups)
    rng.shuffle(subjects)
    selected = []
    while len(selected) < config["retention_count"]:
        for subject in subjects:
            if groups[subject] and len(selected) < config["retention_count"]:
                selected.append(groups[subject].pop())
        if not any(groups.values()) and len(selected) < config["retention_count"]:
            raise ValueError("Not enough retention examples")
    write_jsonl(destination, selected)
    write_json(
        output / "retention-selection.json",
        {
            "dataset": config["retention_dataset"],
            "revision": config["retention_revision"],
            "file": config["retention_file"],
            "split": "test",
            "seed": config["seed"],
            "count": len(selected),
            "fingerprint": digest(selected),
        },
    )
    return selected


class Student:
    def __init__(self, config, root, checkpoint=None):
        import torch
        from transformers import (
            AutoProcessor,
            Qwen2_5_VLForConditionalGeneration,
            Qwen2VLForConditionalGeneration,
        )

        self.config, self.root, self.torch = config, Path(root), torch
        self.processor = AutoProcessor.from_pretrained(
            config["model"],
            revision=config["model_revision"],
            min_pixels=256 * 256,
            max_pixels=config["max_pixels"],
            use_fast=False,
        )
        self.tokenizer = self.processor.tokenizer
        model_class = (
            Qwen2VLForConditionalGeneration
            if config.get("model_type") == "qwen2_vl"
            else Qwen2_5_VLForConditionalGeneration
        )
        self.model = model_class.from_pretrained(
            checkpoint or config["model"],
            revision=None if checkpoint else config["model_revision"],
            dtype=torch.bfloat16,
            attn_implementation="sdpa",
        ).to("cuda")
        self.model.eval()
        self.eos = self.tokenizer.convert_tokens_to_ids("<|im_end|>")
        self.maximum_memory = 0

    def prompt(self, text, row=None):
        content = [{"type": "text", "text": text}]
        image = None
        if row is not None:
            from PIL import Image

            with Image.open(self.root / row["image_path"]) as original:
                image = original.convert("RGB")
            content.insert(0, {"type": "image"})
        messages = [{"role": "user", "content": content}]
        formatted = self.processor.apply_chat_template(
            messages,
            tokenize=False,
            add_generation_prompt=True,
        )
        if image is None:
            batch = self.tokenizer(formatted, return_tensors="pt")
        else:
            batch = self.processor(text=[formatted], images=[image], return_tensors="pt")
        return {key: value.to("cuda") for key, value in batch.items()}

    def response_batch(self, prompt, response, eos=True):
        torch = self.torch
        answer = self.tokenizer.encode(response, add_special_tokens=False)
        if eos:
            answer.append(self.eos)
        if not answer:
            raise ValueError("Empty assistant response")
        prefix_length = prompt["input_ids"].shape[1]
        sequence = torch.cat((prompt["input_ids"], torch.tensor([answer], device="cuda")), dim=1)
        if sequence.shape[1] > self.config["max_sequence_length"]:
            raise ValueError("Example exceeds max_sequence_length; no silent truncation is allowed")
        batch = {**prompt, "input_ids": sequence, "attention_mask": torch.ones_like(sequence)}
        labels = labels_for_response(sequence[0].tolist(), prefix_length)
        batch["labels"] = torch.tensor([labels], device="cuda")
        return batch, prefix_length

    def score(self, text, response, row=None, eos=True):
        prompt = self.prompt(text, row)
        batch, prefix = self.response_batch(prompt, response, eos)
        batch.pop("labels")
        with self.torch.inference_mode():
            logits = self.model(**batch, use_cache=False).logits
            relevant = logits[:, prefix - 1 : -1].float()
            targets = batch["input_ids"][:, prefix:]
            logprobs = relevant.log_softmax(dim=-1).gather(2, targets.unsqueeze(-1)).squeeze(-1)
            value = float(logprobs.mean())
        return value

    def generate(self, text, row=None, prefix="", limit=None, sample=False):
        prompt = self.prompt(text, row)
        if prefix:
            batch, _ = self.response_batch(prompt, prefix, eos=False)
            batch.pop("labels")
        else:
            batch = prompt
        limit = limit or self.config["max_new_tokens"]
        if batch["input_ids"].shape[1] + limit > self.config["max_sequence_length"]:
            raise ValueError("Generation budget exceeds max_sequence_length")
        options = {
            "max_new_tokens": limit,
            "do_sample": sample,
            "use_cache": True,
            "eos_token_id": self.eos,
            "pad_token_id": self.tokenizer.pad_token_id,
        }
        if not sample:
            options["temperature"] = (
                1.0  # Greedy decoding ignores temperature; suppress stale defaults.
            )
        if sample:
            options.update(
                temperature=self.config["projection_temperature"],
                top_p=1.0,
                top_k=self.config["generation_top_k"],
                repetition_penalty=self.config["repetition_penalty"],
            )
        with self.torch.inference_mode():
            generated = self.model.generate(**batch, **options)
        continuation = generated[0, batch["input_ids"].shape[1] :]
        return self.tokenizer.decode(continuation, skip_special_tokens=True)

    def choice_scores(self, text):
        tokens = [self.tokenizer.encode(letter, add_special_tokens=False) for letter in "ABCD"]
        if any(len(ids) != 1 for ids in tokens):
            return [self.score(text, letter, eos=False) for letter in "ABCD"]
        batch = self.prompt(text)
        if batch["input_ids"].shape[1] > self.config["max_sequence_length"]:
            raise ValueError("Retention prompt exceeds sequence budget")
        with self.torch.inference_mode():
            logits = self.model(**batch, use_cache=False).logits[0, -1].float()
            values = logits.log_softmax(dim=-1)
            return [float(values[ids[0]]) for ids in tokens]

    def close(self):
        del self.model
        gc.collect()
        self.torch.cuda.empty_cache()


def projection_prompt(row):
    return (
        "Rewrite the expert's visible observations about this screenshot in your own words. "
        "Preserve the same target and grounded visual facts. Continue the supplied prefix "
        "without repeating it. Write observations only: no click command or numeric coordinates. "
        "Do not claim to execute actions, crop, zoom, or open anything.\n"
        f"Task: {row['instruction']}\nExpert observations:\n" + "\n".join(row["visual_steps"])
    )


def clean_rationale(text):
    # A proposal may disregard instructions; never carry a proposed action into the target.
    return text.split("click(", 1)[0].strip()


def project_row(student, row, config):
    rng = random.Random(f"{config['seed']}:{row['id']}")
    query, privileged = GUI_INSTRUCTION + row["instruction"], projection_prompt(row)
    action = canonical_click(row)
    initial = student.score(query, expert_target(row), row)
    current, history = "", []
    block = config["projection_block_size"]
    maximum = config["max_new_tokens"]
    # Same frozen model proposes under privileged context and scores without that context.
    for _block_index in range(math.ceil(maximum / block)):
        length = len(student.tokenizer.encode(current, add_special_tokens=False))
        if length >= maximum:
            break
        extension_limit = min(block, maximum - length)
        extension = student.generate(
            privileged, row, prefix=current, limit=extension_limit, sample=True
        )
        if not extension.strip():
            break
        updated = clean_rationale(current + extension)
        if updated == current:
            break
        current = updated
        score = student.score(query, current + "\n" + action, row)
        ids = student.tokenizer.encode(current, add_special_tokens=False)
        for _ in range(config["projection_mutations"]):
            cut = rng.randrange(len(ids) + 1)
            prefix = student.tokenizer.decode(ids[:cut], skip_special_tokens=True)
            suffix = student.generate(
                privileged,
                row,
                prefix=prefix,
                limit=max(1, len(ids) - cut),
                sample=True,
            )
            proposal = clean_rationale(prefix + suffix)
            if not proposal:
                continue
            proposed_score = student.score(query, proposal + "\n" + action, row)
            accepted = accept_projection(score, proposed_score)
            history.append(
                {
                    "cut": cut,
                    "current_score": score,
                    "proposal_score": proposed_score,
                    "accepted": accepted,
                }
            )
            if accepted:
                current, score = proposal, proposed_score
                ids = student.tokenizer.encode(current, add_special_tokens=False)
        # A short EOS-completed extension is a natural terminal block.
        if len(student.tokenizer.encode(extension, add_special_tokens=False)) < extension_limit:
            break
    if not current:
        raise ValueError(f"Projection returned an empty rationale for {row['id']}")
    target = current + "\n" + action
    validate_projected_target(student, row, target, config)
    return {
        "id": row["id"],
        "target": target,
        "original_mean_logprob": initial,
        "projected_mean_logprob": student.score(query, current + "\n" + action, row),
        "history": history,
        "human_reviewed": False,
        "method": config["projection_method"],
    }


def validate_projected_target(student, row, target, config):
    if not target.strip().endswith("\n" + canonical_click(row)) or parse_click(target) is None:
        raise ValueError("Projected target changed the canonical action")
    rationale = target.rsplit("\n", 1)[0].strip()
    if (
        not rationale
        or len(student.tokenizer.encode(rationale, add_special_tokens=False))
        > config["max_new_tokens"]
    ):
        raise ValueError("Projected rationale is empty or exceeds the token budget")


def prepare_projection(student, training, output, config):
    destination = output / "projection"
    destination.mkdir(exist_ok=True)
    targets = {}
    for index, row in enumerate(training):
        path = destination / f"{row['id']}.json"
        if path.exists():
            value = read_json(path)
        else:
            # A per-sample torch seed makes resumed sampling independent of completed examples.
            student.torch.manual_seed(int(digest([config["seed"], row["id"]])[:8], 16))
            started = time.monotonic()
            value = project_row(student, row, config)
            value["seconds"] = time.monotonic() - started
            value["protocol_sha256"] = digest(config)
            write_json(path, value)
        if value.get("protocol_sha256") != digest(config):
            raise ValueError("Projection checkpoint uses a different protocol")
        validate_projected_target(student, row, value["target"], config)
        targets[row["id"]] = value["target"]
        print(f"projection {index + 1}/{len(training)}", flush=True)
    return targets


def evaluate(student, output, name, epoch, dev, test, retention):
    directory = output / "evaluations" / name
    checkpoint = (
        output / name.split("-")[0] / f"epoch-{epoch}/adapter_model.safetensors" if epoch else None
    )
    if epoch and student.config.get("training_mode") == "full":
        from .pilot_full import checkpoint_signature

        checkpoint_identity = checkpoint_signature(checkpoint.parent)
    else:
        checkpoint_identity = (
            file_digest(checkpoint) if checkpoint else student.config["model_revision"]
        )
    identity = digest(
        {
            "protocol": digest(student.config),
            "checkpoint": checkpoint_identity,
            "dev": digest(dev),
            "test": digest(test),
            "retention": digest(retention),
        }
    )
    if (directory / "metrics.json").exists():
        existing = read_json(directory / "metrics.json")
        if existing.get("evaluation_identity") != identity:
            raise ValueError("Completed evaluation belongs to a different protocol/checkpoint")
        return existing
    directory.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    values = {}
    student.model.eval()
    for split, examples in (("dev", dev), ("test", test)):
        path = directory / f"gui-{split}.jsonl"
        predictions = rows(path) if path.exists() else []
        if any(r.get("evaluation_identity") != identity for r in predictions):
            raise ValueError("Resumed GUI evaluation identity mismatch")
        completed = {row["id"] for row in predictions}
        for row in examples:
            if row["id"] in completed:
                continue
            response = student.generate(GUI_INSTRUCTION + row["instruction"], row)
            point = parse_click(response)
            predictions.append(
                {
                    "id": row["id"],
                    "response": response,
                    "point": point,
                    "correct": correct_click(point, row["reference_answer"]),
                    "evaluation_identity": identity,
                }
            )
            write_jsonl(path, predictions)
            if len(predictions) % 16 == 0:
                print(f"{name} GUI {split}: {len(predictions)}/{len(examples)}", flush=True)
        if len(predictions) != len(examples) or {r["id"] for r in predictions} != {
            r["id"] for r in examples
        }:
            raise ValueError("GUI prediction identities differ from the protocol")
        values[f"gui_{split}_accuracy"] = sum(r["correct"] for r in predictions) / len(examples)
        values[f"gui_{split}_invalid"] = sum(r["point"] is None for r in predictions)
    path = directory / "retention.jsonl"
    predictions = rows(path) if path.exists() else []
    if any(r.get("evaluation_identity") != identity for r in predictions):
        raise ValueError("Resumed retention evaluation identity mismatch")
    completed = {row["id"] for row in predictions}
    for row in retention:
        if row["id"] in completed:
            continue
        choices = "\n".join(f"{chr(65 + i)}. {text}" for i, text in enumerate(row["choices"]))
        prompt = f"{row['question']}\n{choices}\nAnswer with only A, B, C, or D."
        scores = student.choice_scores(prompt)
        prediction = max(range(4), key=lambda index: scores[index])
        predictions.append(
            {
                "id": row["id"],
                "prediction": prediction,
                "answer": row["answer"],
                "correct": prediction == row["answer"],
                "letter_mean_logprobs": scores,
                "evaluation_identity": identity,
            }
        )
        write_jsonl(path, predictions)
        if len(predictions) % 16 == 0:
            print(f"{name} MMLU: {len(predictions)}/{len(retention)}", flush=True)
    if len(predictions) != len(retention) or {r["id"] for r in predictions} != {
        r["id"] for r in retention
    }:
        raise ValueError("Retention prediction identities differ from the protocol")
    values.update(
        condition=name.split("-")[0],
        epoch=epoch,
        retention_accuracy=sum(r["correct"] for r in predictions) / len(predictions),
        seconds=time.monotonic() - started,
        evaluation_identity=identity,
        protocol_sha256=digest(student.config),
    )
    write_json(directory / "metrics.json", values)
    return values


def train(student, config, training, targets, output, condition, dev, test, retention):
    import torch
    from peft import LoraConfig, PeftModel, get_peft_model

    checkpoint_root = output / condition
    checkpoint_root.mkdir(exist_ok=True)
    completed = [
        epoch
        for epoch in range(1, config["epochs"] + 1)
        if (checkpoint_root / f"epoch-{epoch}/complete.json").exists()
    ]
    start_epoch = max(completed, default=0)
    for epoch in completed:
        if read_json(checkpoint_root / f"epoch-{epoch}/complete.json")["protocol_sha256"] != digest(
            config
        ):
            raise ValueError("Training checkpoint belongs to another protocol")
    torch.manual_seed(config["seed"])
    if start_epoch:
        checkpoint = checkpoint_root / f"epoch-{start_epoch}"
        student.model = PeftModel.from_pretrained(student.model, checkpoint, is_trainable=True)
    else:
        module_names = [
            name
            for name, _ in student.model.named_modules()
            if any(
                name.endswith("." + suffix)
                for suffix in (
                    "q_proj",
                    "k_proj",
                    "v_proj",
                    "o_proj",
                    "gate_proj",
                    "up_proj",
                    "down_proj",
                )
            )
            and "visual" not in name
        ]
        student.model = get_peft_model(
            student.model,
            LoraConfig(
                r=config["lora_rank"],
                lora_alpha=config["lora_alpha"],
                lora_dropout=0,
                target_modules=module_names,
                bias="none",
                task_type="CAUSAL_LM",
            ),
        )
    student.model.gradient_checkpointing_enable(
        gradient_checkpointing_kwargs={"use_reentrant": False}
    )
    student.model.enable_input_require_grads()
    student.model.config.use_cache = False
    parameters = [parameter for parameter in student.model.parameters() if parameter.requires_grad]
    optimizer = torch.optim.AdamW(parameters, lr=config["learning_rate"], weight_decay=0)
    steps_per_epoch = math.ceil(len(training) / config["gradient_accumulation"])
    total_steps = steps_per_epoch * config["epochs"]
    scheduler = torch.optim.lr_scheduler.LambdaLR(
        optimizer,
        lambda step: 0.5 * (1 + math.cos(math.pi * min(step, total_steps) / total_steps)),
    )
    if start_epoch:
        state = torch.load(checkpoint / "training-state.pt", map_location="cpu", weights_only=True)
        optimizer.load_state_dict(state["optimizer"])
        scheduler.load_state_dict(state["scheduler"])
        evaluate(
            student, output, f"{condition}-epoch-{start_epoch}", start_epoch, dev, test, retention
        )
    for epoch in range(start_epoch + 1, config["epochs"] + 1):
        started = time.monotonic()
        student.model.train()
        order = list(training)
        random.Random(config["seed"] + epoch).shuffle(order)
        optimizer.zero_grad(set_to_none=True)
        losses, supervised_tokens = [], 0
        accumulation = config["gradient_accumulation"]
        for index, row in enumerate(order):
            prompt = student.prompt(GUI_INSTRUCTION + row["instruction"], row)
            batch, prefix = student.response_batch(prompt, targets[row["id"]])
            group_size = min(accumulation, len(order) - (index // accumulation) * accumulation)
            with torch.autocast("cuda", dtype=torch.bfloat16):
                loss = student.model(**batch, use_cache=False).loss
            if not torch.isfinite(loss):
                raise ValueError("Non-finite training loss")
            (loss / group_size).backward()
            losses.append(float(loss.detach()))
            supervised_tokens += batch["input_ids"].shape[1] - prefix
            if (index + 1) % accumulation == 0 or index + 1 == len(order):
                torch.nn.utils.clip_grad_norm_(parameters, 1)
                optimizer.step()
                scheduler.step()
                optimizer.zero_grad(set_to_none=True)
            if (index + 1) % 16 == 0:
                print(f"{condition} epoch {epoch}: {index + 1}/{len(order)}", flush=True)
        checkpoint = checkpoint_root / f"epoch-{epoch}"
        checkpoint.mkdir(exist_ok=True)
        student.model.save_pretrained(checkpoint, safe_serialization=True)
        torch.save(
            {"optimizer": optimizer.state_dict(), "scheduler": scheduler.state_dict()},
            checkpoint / "training-state.pt",
        )
        write_json(
            checkpoint / "complete.json",
            {
                "epoch": epoch,
                "mean_loss": sum(losses) / len(losses),
                "supervised_tokens": supervised_tokens,
                "seconds": time.monotonic() - started,
                "trainable_parameters": sum(parameter.numel() for parameter in parameters),
                "protocol_sha256": digest(config),
                "peak_memory_bytes": torch.cuda.max_memory_allocated(),
            },
        )
        evaluate(student, output, f"{condition}-epoch-{epoch}", epoch, dev, test, retention)


def run(output, stage="all", preflight_only=False, projection_limit=None):
    output = Path(output).resolve()
    config = read_json(output / "protocol.json")
    if digest(config) != read_json(output / "protocol-identity.json")["sha256"]:
        raise ValueError("Pilot protocol was modified after preparation")
    ready = preflight(output)
    if not ready["ready"] or preflight_only:
        return ready
    import torch

    random.seed(config["seed"])
    torch.manual_seed(config["seed"])
    torch.backends.cuda.matmul.allow_tf32 = False
    training, dev, test = (rows(output / f"{split}.jsonl") for split in ("train", "dev", "test"))
    if digest({"train": training, "dev": dev, "test": test}) != config["split_content_fingerprint"]:
        raise ValueError("Pilot splits changed after preparation")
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
            if condition == "expert":
                targets = {row["id"]: expert_target(row) for row in training}
            else:
                targets = {}
                for row in training:
                    item = read_json(output / "projection" / f"{row['id']}.json")
                    if item["protocol_sha256"] != digest(config):
                        raise ValueError("Projection target belongs to another protocol")
                    targets[row["id"]] = item["target"]
            student = Student(config, output)
            try:
                if condition == "projection":
                    for row in training:
                        validate_projected_target(student, row, targets[row["id"]], config)
                train(student, config, training, targets, output, condition, dev, test, retention)
            finally:
                student.close()
    if (output / "evaluations/base/metrics.json").exists():
        return report(output)
    return {"ready": True, "stage": stage}
