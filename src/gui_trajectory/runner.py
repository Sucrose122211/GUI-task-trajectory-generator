"""Sequential generation, immutable cohort settings, and resumable jobs."""

import fcntl
import json
import shutil
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from . import __version__
from .data import relocate
from .io import digest, file_digest, image_path, load_manifest, read_json, write_json, write_jsonl
from .providers import REASONING_EFFORTS, RESOURCE, SCHEMA, ProviderError, doctor, invoke
from .sampling import (
    count,
    explanation_key,
    generation_settings,
    trajectory_statistics,
    variant_prompt,
)
from .validation import validate_output


def generate(
    manifest,
    provider,
    model,
    output,
    *,
    limit=None,
    timeout=300,
    retries=1,
    dry_run=False,
    binary=None,
    reasoning_effort=None,
    trajectories_per_sample=1,
    diversity="none",
    diversity_strength="medium",
    generation_seed=42,
    temperature=None,
):
    if model and model.startswith("-"):
        raise ValueError("Invalid model name")
    if limit is not None and limit <= 0:
        raise ValueError("limit must be positive")
    if timeout <= 0 or not 0 <= retries <= 5:
        raise ValueError("timeout must be positive; retries must be between 0 and 5")
    if reasoning_effort is not None and (
        provider != "codex" or reasoning_effort not in REASONING_EFFORTS
    ):
        raise ValueError("Supported reasoning effort requires the Codex provider")
    generation = generation_settings(
        trajectories_per_sample, diversity, diversity_strength, generation_seed, temperature
    )
    rows = load_manifest(manifest)
    template = (RESOURCE / "teacher-v1.txt").read_text(encoding="utf-8")
    config = {
        "pipeline_version": __version__,
        "provider": provider,
        "model": model or "cli_default",
        "prompt_sha256": digest(template),
        "schema_sha256": digest(SCHEMA),
        "point_tolerance": 0.002,
    }
    if reasoning_effort is not None:
        config["reasoning_effort"] = reasoning_effort
    if generation:
        config["generation"] = generation
    for row in rows:
        if file_digest(image_path(manifest, row)) != row["image"]["sha256"]:
            raise ValueError(f"Image hash mismatch: {row['sample_id']}")
    manifest_identity = digest(
        [{**row, "image": {k: v for k, v in row["image"].items() if k != "path"}} for row in rows]
    )
    if dry_run:
        return {
            "dry_run": True,
            "provider": provider,
            "model": model,
            "samples": min(len(rows), limit or len(rows)),
            "input_samples": len(rows),
            "trajectories_per_sample": count(generation),
            "total_trajectories": len(rows) * count(generation),
            "planned_calls": min(
                len(rows) * count(generation), limit or len(rows) * count(generation)
            ),
            "temperature_applied": False,
            "config": config,
            "manifest_identity": manifest_identity,
        }
    readiness = doctor(provider, binary)
    if not readiness["ready"]:
        raise ProviderError("auth", readiness["reason"])
    config["cli_version"] = readiness["version"]
    cohort = {"config": config, "manifest_identity": manifest_identity}
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    with (output / ".lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("Another generator is using this run directory") from exc
        config_path = output / "run.json"
        if config_path.exists() and read_json(config_path) != cohort:
            raise ValueError("Run settings or manifest changed; use a new output directory")
        if not config_path.exists():
            write_jsonl(
                output / "manifest.jsonl", relocate(rows, manifest, output / "manifest.jsonl")
            )
            write_json(config_path, cohort)
        source_directory = Path(manifest).resolve().parent
        if (source_directory / "batch-source.json").is_file():
            # Preserve batch provenance and invalid source rows in the submitted run.
            for name in ("batch-source.json", "manifest.prepare.json", "annotations.jsonl"):
                source = source_directory / name
                destination = output / "preparation" / name
                if destination.exists() and file_digest(destination) != file_digest(source):
                    raise ValueError("Batch preparation metadata changed; use a new run directory")
                if not destination.exists():
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source, destination)
        summary = {"generated": 0, "skipped": 0, "failed": 0, "halted": None}
        duplicate_budget = generation.get("exact_duplicate_retries", 0)
        seen = set()
        if duplicate_budget:
            # A failed earlier slot can resume after a later one completed.
            for path in output.glob("jobs/*/result.json"):
                if key := explanation_key(read_json(path)):
                    seen.add(key)
            summary["duplicates_rejected"] = 0
        for row, generation_index in ((row, i) for row in rows for i in range(count(generation))):
            job_id = digest([row["sample_id"], config, generation_index])[:32]
            job_dir = output / "jobs" / job_id
            result_path = job_dir / "result.json"
            if result_path.exists() and read_json(result_path)["state"] == "completed":
                summary["skipped"] += 1
                continue
            if limit is not None and summary["generated"] + summary["failed"] >= limit:
                break
            job_dir.mkdir(parents=True, exist_ok=True)
            existing = list(job_dir.glob("attempt-*.json"))
            start_attempt = max((int(p.stem.split("-")[1]) for p in existing), default=0)
            duplicates = 0
            transient = 0
            for retry in range(retries + duplicate_budget + 1):
                started = time.monotonic()
                result = {
                    "schema_version": 1,
                    "job_id": job_id,
                    "sample_id": row["sample_id"],
                    "role": row["role"],
                    "config": config,
                    "attempt": start_attempt + retry + 1,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "state": "failed",
                }
                if generation:
                    result["generation_index"] = generation_index
                try:
                    with tempfile.TemporaryDirectory(prefix="gui-teacher-") as directory:
                        work = Path(directory)
                        source_image = image_path(manifest, row)
                        suffix = source_image.suffix.lower()
                        if suffix not in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
                            raise ValueError("Unsupported teacher image format")
                        shutil.copyfile(source_image, work / f"screenshot{suffix}")
                        write_json(work / "schema.json", SCHEMA)
                        prompt = template.format(
                            instruction=row["instruction"],
                            answer=json.dumps(
                                {"point": row["answer"]["point"], "bbox": row["answer"]["bbox"]}
                            ),
                        )
                        prompt, focus = variant_prompt(
                            prompt, row["sample_id"], generation_index, generation
                        )
                        if generation:
                            result["generation_prompt_sha256"] = digest(prompt)
                            result["diversity_focus"] = focus
                        payload, usage, audit = invoke(
                            provider,
                            model,
                            work,
                            prompt,
                            timeout=timeout,
                            binary=binary,
                            reasoning_effort=reasoning_effort,
                        )
                    result.update(
                        {
                            "state": "completed",
                            "response": payload,
                            "validation": validate_output(payload, row),
                            "usage": usage,
                            "input_audit": audit,
                        }
                    )
                    if duplicate_budget and (key := explanation_key(result)):
                        if key in seen:
                            duplicates += 1
                            summary["duplicates_rejected"] += 1
                            result["state"] = "failed"
                            result["error"] = {
                                "kind": "duplicate",
                                "message": "Identical visual_steps",
                            }
                        else:
                            seen.add(key)
                except ProviderError as exc:
                    result["error"] = {"kind": exc.kind, "message": str(exc)}
                    if exc.diagnostics is not None:
                        result["error"]["diagnostics"] = exc.diagnostics
                result["duration_seconds"] = round(time.monotonic() - started, 3)
                write_json(job_dir / f"attempt-{result['attempt']:04d}.json", result)
                write_json(result_path, result)
                if result["state"] == "completed":
                    summary["generated"] += 1
                    break
                kind = result["error"]["kind"]
                if kind in ("limit", "auth", "setup"):
                    summary["failed"] += 1
                    summary["halted"] = kind
                    write_json(output / "summary.json", summary)
                    return summary
                if kind == "duplicate" and duplicates <= duplicate_budget:
                    continue
                if kind not in ("execution", "timeout") or transient == retries:
                    summary["failed"] += 1
                    break
                time.sleep(min(2**transient, 5))
                transient += 1
        if generation:
            saved = [read_json(p) for p in output.glob("jobs/*/result.json")]
            summary.update(trajectory_statistics(saved))
            summary["expected_trajectories"] = len(rows) * count(generation)
        write_json(output / "summary.json", summary)
        return summary
