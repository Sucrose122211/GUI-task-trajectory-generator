"""Portable, seeded work catalogs. No per-worker dataset packaging is required."""

import re
from pathlib import Path

from .data import screen_groups
from .io import digest, file_digest, image_path, load_manifest, read_json, write_json
from .providers import REASONING_EFFORTS, RESOURCE, SCHEMA
from .sampling import generation_kwargs, generation_settings, validate_generation


def manifest_identity(rows):
    return digest(
        [
            {**row, "image": {k: v for k, v in row["image"].items() if k != "path"}}
            for row in sorted(rows, key=lambda row: row["sample_id"])
        ]
    )


def build_campaign(
    manifest,
    name,
    seed=42,
    batch_size=30,
    providers=("codex", "claude"),
    *,
    batch_count=None,
    model=None,
    reasoning_effort=None,
    trajectories_per_sample=1,
    diversity="none",
    diversity_strength="medium",
    generation_seed=42,
):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", name):
        raise ValueError("Campaign name must use 1-64 letters, digits, underscores or hyphens")
    if type(seed) is not int or (
        batch_count is None and (type(batch_size) is not int or batch_size < 1)
    ):
        raise ValueError("Invalid campaign seed or batch size")
    if batch_count is not None and (type(batch_count) is not int or batch_count < 1):
        raise ValueError("Batch count must be positive")
    if (
        not providers
        or len(set(providers)) != len(providers)
        or set(providers) - {"codex", "claude"}
    ):
        raise ValueError("Select unique codex/claude providers")
    generation = generation_settings(
        trajectories_per_sample, diversity, diversity_strength, generation_seed
    )
    teacher = teacher_settings(providers, model, reasoning_effort)
    rows = load_manifest(manifest)
    if not rows:
        raise ValueError("Cannot distribute an empty manifest")
    for row in rows:
        if file_digest(image_path(manifest, row)) != row["image"]["sha256"]:
            raise ValueError("Campaign image hash mismatch")
    keys = screen_groups(rows)
    groups = {}
    for row in rows:
        groups.setdefault(keys[row["sample_id"]], []).append(row["sample_id"])
    # Hash ordering avoids dependence on input order, machine paths or Python RNG versions.
    ordered = sorted(groups, key=lambda key: (digest([seed, key]), str(key)))
    if batch_count is not None:
        if batch_count > len(groups):
            raise ValueError("Batch count exceeds the number of screen groups")
        batches = [[] for _ in range(batch_count)]
        # Largest groups first; seeded order breaks ties, preserving whole screens.
        for key in sorted(ordered, key=lambda key: -len(groups[key])):
            target = min(range(batch_count), key=lambda i: (len(batches[i]), i))
            batches[target].extend(sorted(groups[key]))
    else:
        batches, part = [], []
        for key in ordered:
            group = sorted(groups[key])
            if part and len(part) + len(group) > batch_size:
                batches.append(part)
                part = []
            part.extend(group)
        if part:
            batches.append(part)
    result = {
        "schema_version": 1,
        "partition_version": 2 if batch_count is not None else 1,
        "campaign_id": name,
        "seed": seed,
        "batch_size": None if batch_count is not None else batch_size,
        "providers": list(providers),
        "manifest_identity": manifest_identity(rows),
        "prompt_sha256": digest((RESOURCE / "teacher-v1.txt").read_text(encoding="utf-8")),
        "schema_sha256": digest(SCHEMA),
        "batches": [{"batch_id": f"{i:04d}", "sample_ids": part} for i, part in enumerate(batches)],
    }
    if batch_count is not None:
        result["batch_count"] = batch_count
    if teacher:
        result["teacher_config"] = teacher
    if generation:
        result["generation"] = generation
    result["fingerprint"] = digest(result)
    return result


def load_campaign(path, manifest=None):
    catalog = read_json(path)
    if catalog.get("fingerprint") != digest(
        {key: value for key, value in catalog.items() if key != "fingerprint"}
    ):
        raise ValueError("Campaign catalog fingerprint mismatch")
    if catalog.get("schema_version") != 1 or catalog.get("partition_version") not in (1, 2, 3):
        raise ValueError("Unsupported campaign format")
    generation = validate_generation(catalog.get("generation", {}))
    specified = catalog.get("teacher_config", {}).get("codex", {})
    expected_teacher = teacher_settings(
        catalog["providers"], specified.get("model"), specified.get("reasoning_effort")
    )
    if catalog.get("teacher_config", {}) != expected_teacher:
        raise ValueError("Unsupported campaign teacher settings")
    if catalog["prompt_sha256"] != digest(
        (RESOURCE / "teacher-v1.txt").read_text(encoding="utf-8")
    ) or catalog["schema_sha256"] != digest(SCHEMA):
        raise ValueError("Prompt or response schema changed; use the campaign's code version")
    if catalog["partition_version"] == 3:
        if catalog.get("kind") != "groundcua-lazy" or catalog["providers"] != ["codex"]:
            raise ValueError("Unsupported lazy campaign")
        if (
            manifest is not None
            and groundcua_campaign(manifest, catalog["campaign_id"], generation=generation)
            != catalog
        ):
            raise ValueError("GroundCUA plan differs from this campaign")
        return catalog
    if manifest is not None:
        rebuilt = build_campaign(
            manifest,
            catalog["campaign_id"],
            catalog["seed"],
            catalog["batch_size"],
            catalog["providers"],
            batch_count=catalog.get("batch_count"),
            model=specified.get("model"),
            reasoning_effort=specified.get("reasoning_effort"),
            **generation_kwargs(generation),
        )
        if rebuilt != catalog:
            raise ValueError("Dataset, partition or prompt differs from this campaign")
    return catalog


def groundcua_campaign(plan_path, name="groundcua-team20-v1", *, generation=None):
    from .groundcua_distribution import load_plan

    plan = load_plan(plan_path)
    catalog = {
        "schema_version": 1,
        "partition_version": 3,
        "kind": "groundcua-lazy",
        "campaign_id": name,
        "seed": plan["seed"],
        "providers": ["codex"],
        "plan_fingerprint": plan["fingerprint"],
        "teacher_config": {"codex": {k: plan["teacher"][k] for k in ("model", "reasoning_effort")}},
        "prompt_sha256": digest((RESOURCE / "teacher-v1.txt").read_text(encoding="utf-8")),
        "schema_sha256": digest(SCHEMA),
        "batches": [{"batch_id": b["batch_id"], "total": b["records"]} for b in plan["batches"]],
    }
    if generation:
        catalog["generation"] = validate_generation(generation)
    catalog["fingerprint"] = digest(catalog)
    return catalog


def batch_total(batch):
    return batch["total"] if "total" in batch else len(batch["sample_ids"])


def create_campaign(
    manifest,
    output,
    name,
    seed=42,
    batch_size=30,
    providers=("codex", "claude"),
    *,
    batch_count=None,
    model=None,
    reasoning_effort=None,
    trajectories_per_sample=1,
    diversity="none",
    diversity_strength="medium",
    generation_seed=42,
):
    if Path(output).exists():
        raise ValueError("Campaign already exists; use a new filename")
    catalog = build_campaign(
        manifest,
        name,
        seed,
        batch_size,
        providers,
        batch_count=batch_count,
        model=model,
        reasoning_effort=reasoning_effort,
        trajectories_per_sample=trajectories_per_sample,
        diversity=diversity,
        diversity_strength=diversity_strength,
        generation_seed=generation_seed,
    )
    write_json(output, catalog)
    return {
        "campaign": str(output),
        "batches": len(catalog["batches"]),
        "sizes": [len(batch["sample_ids"]) for batch in catalog["batches"]],
        "tasks": len(catalog["batches"]) * len(catalog["providers"]),
        "fingerprint": catalog["fingerprint"],
    }


def teacher_settings(providers, model=None, reasoning_effort=None):
    if model is None and reasoning_effort is None:
        return {}
    if set(providers) != {"codex"}:
        raise ValueError("Explicit campaign model/effort currently requires codex only")
    if model is not None and (not isinstance(model, str) or not model or model.startswith("-")):
        raise ValueError("Invalid campaign model")
    if reasoning_effort is not None and reasoning_effort not in REASONING_EFFORTS:
        raise ValueError("Invalid campaign reasoning effort")
    values = {}
    if model is not None:
        values["model"] = model
    if reasoning_effort is not None:
        values["reasoning_effort"] = reasoning_effort
    return {"codex": values}


def campaign_variants(source, output, name, **options):
    """Reuse frozen partitions, changing only campaign identity and generation recipe."""
    original = load_campaign(source)
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", name) or name == original["campaign_id"]:
        raise ValueError("Choose a new campaign name using 1-64 letters, digits, _ or -")
    if Path(output).exists():
        raise ValueError("Campaign already exists; use a new filename")
    catalog = {k: v for k, v in original.items() if k not in ("fingerprint", "generation")}
    catalog["campaign_id"] = name
    generation = generation_settings(**options)
    if generation:
        catalog["generation"] = generation
    catalog["fingerprint"] = digest(catalog)
    write_json(output, catalog)
    return {
        "campaign": str(output),
        "batches": len(catalog["batches"]),
        "trajectories_per_sample": generation.get("trajectories_per_sample", 1),
        "fingerprint": catalog["fingerprint"],
    }
