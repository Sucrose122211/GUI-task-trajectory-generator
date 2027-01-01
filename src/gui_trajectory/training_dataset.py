"""Portable ImageFolder SFT datasets from allowlisted result ZIP members."""

import csv
import hashlib
import io
import json
import re
import shutil
import tempfile
from collections import Counter
from pathlib import Path, PurePosixPath
from zipfile import ZipFile

from PIL import Image

from .io import file_digest, write_json, write_jsonl
from .validation import validate_output


def json_text(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def build_training_dataset(archives, output):
    """Keep every result for audit, export only valid, non-rejected ok responses."""
    output = Path(output).resolve()
    if output.exists():
        raise ValueError("Dataset output already exists; choose a new directory")
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=".training-", dir=output.parent))
    try:
        summary = collect(archives, temporary)
        temporary.rename(output)
        return {**summary, "output": str(output)}
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)


def collect(archives, output):
    samples, jobs, origins, reviews, included_archives = {}, {}, {}, {}, []
    skipped = []
    for path in sorted(map(Path, archives)):
        with ZipFile(path) as zipped:
            names = zipped.namelist()
            if len(names) != len(set(names)):
                raise ValueError("Duplicate archive members")
            bundles = [n for n in names if n.endswith("/BUNDLE.json")]
            if len(bundles) != 1:
                raise ValueError(f"Expected one bundle descriptor: {path.name}")
            bundle = json.loads(zipped.read(bundles[0]))
            if bundle.get("kind") != "run":
                skipped.append(path.name)
                continue
            prefix = bundles[0].removesuffix("BUNDLE.json")
            rows = [
                json.loads(line)
                for line in zipped.read(prefix + "manifest.jsonl").splitlines()
                if line.strip()
            ]
            included_archives.append({"name": path.name, "sha256": file_digest(path)})
            local_ids = set()
            for row in rows:
                key = row["sample_id"]
                local_ids.add(key)
                portable = PurePosixPath(row["image"]["path"])
                if portable.is_absolute() or ".." in portable.parts:
                    raise ValueError("Unsafe image member path")
                content = zipped.read(prefix + str(portable))
                sha = hashlib.sha256(content).hexdigest()
                if sha != row["image"]["sha256"]:
                    raise ValueError(f"Image hash mismatch: {key}")
                with Image.open(io.BytesIO(content)) as image:
                    if image.size != (row["image"]["width"], row["image"]["height"]):
                        raise ValueError(f"Image dimensions mismatch: {key}")
                    image.verify()
                name = f"images/{sha}{portable.suffix.lower()}"
                row = {**row, "image": {**row["image"], "path": name}}
                if key in samples and samples[key] != row:
                    raise ValueError(f"Conflicting sample: {key}")
                samples[key] = row
                destination = output / "train" / name
                destination.parent.mkdir(parents=True, exist_ok=True)
                if not destination.exists():
                    destination.write_bytes(content)
            score_path = prefix + "review/scores.csv"
            score_rows = []
            if score_path in names:
                score_rows = list(csv.DictReader(io.StringIO(zipped.read(score_path).decode())))
            local_jobs = set()
            for name in names:
                if not re.fullmatch(re.escape(prefix) + r"jobs/[0-9a-f]{32}/result.json", name):
                    continue
                result = json.loads(zipped.read(name))
                key = result["job_id"]
                if name != f"{prefix}jobs/{key}/result.json":
                    raise ValueError("Job ID differs from archive path")
                if result["sample_id"] not in local_ids:
                    raise ValueError("Result refers to a missing sample")
                if key in jobs and jobs[key] != result:
                    raise ValueError(f"Conflicting job: {key}")
                jobs[key] = result
                origins.setdefault(key, []).append(path.name)
                local_jobs.add(key)
            for score in score_rows:
                key = score["job_id"]
                if key not in local_jobs:
                    raise ValueError("Review refers to an unknown job")
                if key in reviews and reviews[key] != score:
                    raise ValueError("Conflicting human review")
                reviews[key] = score
    if not jobs:
        raise ValueError("No result bundles found")
    records, training, excluded = [], [], []
    for key, result in sorted(jobs.items()):
        sample = samples[result["sample_id"]]
        response = result.get("response")
        checked = validate_output(response, sample, result["config"].get("point_tolerance", 0.002))
        reasons = []
        if result["state"] != "completed":
            reasons.append("generation_not_completed")
        if not result.get("validation", {}).get("valid") or not checked["valid"]:
            reasons.append("invalid_response")
        if not response or response.get("status") != "ok":
            reasons.append("teacher_needs_review")
        if reviews.get(key, {}).get("decision") == "reject":
            reasons.append("human_rejected")
        if sample["role"] in ("validation", "test"):
            reasons.append("evaluation_role")
        record = {
            "id": key,
            "sample": sample,
            "response": response,
            "teacher_config": result["config"],
            "generation_index": result.get("generation_index", 0),
            "generation_prompt_sha256": result.get("generation_prompt_sha256"),
            "diversity_focus": result.get("diversity_focus"),
            "state": result["state"],
            "validation": result.get("validation"),
            "revalidation": checked,
            "human_review": reviews.get(key),
            "source_archives": sorted(set(origins[key])),
            "eligible_for_sft": not reasons,
            "exclusion_reasons": reasons,
        }
        records.append(record)
        if reasons:
            excluded.append(record)
            continue
        click = response["final_click"]
        trajectory = "\n".join(response["visual_steps"]) + (
            f"\nclick({click['x']:.8f},{click['y']:.8f})"
        )
        training.append(
            {
                "file_name": sample["image"]["path"],
                "id": key,
                "sample_id": sample["sample_id"],
                "generation_index": result.get("generation_index", 0),
                "generation_prompt_sha256": result.get("generation_prompt_sha256"),
                "diversity_focus": result.get("diversity_focus"),
                "group_id": sample["group_id"],
                "image_sha256": sample["image"]["sha256"],
                "image_width": sample["image"]["width"],
                "image_height": sample["image"]["height"],
                "instruction": sample["instruction"],
                "messages": [
                    {"role": "user", "content": "<image>\n" + sample["instruction"]},
                    {"role": "assistant", "content": trajectory},
                ],
                "visual_steps": response["visual_steps"],
                "reference_answer": sample["answer"],
                "teacher_final_click": click,
                "original_role": sample["role"],
                "training_use_authorized": True,
                "human_reviewed": bool(reviews.get(key, {}).get("reviewer", "").strip())
                and reviews.get(key, {}).get("decision") in ("accept", "reject"),
                "human_review_json": json_text(reviews.get(key)),
                "teacher_config_json": json_text(result["config"]),
                "source_json": json_text(sample["source"]),
                "validation_flags": sorted(
                    set(checked["flags"] + result["validation"].get("flags", []))
                ),
            }
        )
    write_jsonl(output / "train/metadata.jsonl", training)
    write_jsonl(output / "records/all.jsonl", records)
    write_jsonl(output / "records/excluded.jsonl", excluded)
    summary = {
        "result_archives": included_archives,
        "skipped_archives": skipped,
        "samples": len(samples),
        "results": len(records),
        "train": len(training),
        "excluded": len(excluded),
        "images": len(list((output / "train/images").iterdir())),
        "human_reviewed_train": sum(row["human_reviewed"] for row in training),
        "exclusion_reasons": dict(Counter(r for row in excluded for r in row["exclusion_reasons"])),
    }
    write_json(output / "summary.json", summary)
    (output / "README.md").write_text(dataset_card(summary), encoding="utf-8")
    files = sorted(p for p in output.rglob("*") if p.is_file())
    with (output / "SHA256SUMS.txt").open("w") as stream:
        for path in files:
            sha = file_digest(path)
            stream.write(f"{sha}  {path.relative_to(output).as_posix()}\n")
    return summary


def dataset_card(summary):
    return f"""---
language:
- en
task_categories:
- image-text-to-text
configs:
- config_name: default
  data_files:
  - split: train
    path: train/**
---
# ScreenSpot-v2 text trajectory SFT

{summary["train"]} automatically selected training examples from {summary["results"]} teacher
results, {summary["images"]} original screenshots, {summary["excluded"]} excluded results.
Human-reviewed training examples: {summary["human_reviewed_train"]}.
This is synthetic supervision, not a human-approved dataset.

## Loading

```python
from datasets import load_dataset
ds = load_dataset("imagefolder", data_dir="/path/to/this/folder", split="train")
# After uploading this folder's contents to a Hugging Face Dataset repository:
# ds = load_dataset("OWNER/REPOSITORY", split="train")
print(ds[0]["image"], ds[0]["messages"], ds[0]["reference_answer"])
```

ImageFolder metadata contains one row per teacher result. Repeated screenshots
are intentional; image bytes are deduplicated. `messages` uses a generic `<image>`
placeholder: adapt it to the target processor/chat template, and mask user tokens
for assistant-only SFT. Coordinates are normalized to the original image in [0,1].
Assistant targets contain the unchanged visual steps and `click(x,y)` rounded to
8 decimal places. Full-precision teacher clicks remain in `teacher_final_click`.

## Ground truth and provenance

`reference_answer` preserves the ENTIRE original answer object: normalized bbox
(xyxy), reference point, coordinate system, answer origin, and original pixel
annotations including their units and bbox format. `teacher_final_click` is a
separate teacher prediction. Neither reference field is inserted into user text.
Width, height, image SHA256, sample/group/job IDs, original role, source revision,
teacher configuration, validation flags and existing review data are preserved.
`cli_default` is an unknown actual model, not an inferred model identity.

`records/all.jsonl` retains all results, original sample annotations, teacher
responses and validation/review metadata. Its image paths resolve under `train/`.
`records/excluded.jsonl` retains excluded results with reasons. These audit files
are not training splits. Raw logs, runtime paths and authentication are omitted.
`summary.json` lists source ZIP checksums; `SHA256SUMS.txt` covers output files.

## Selection and intended use

Completed, originally valid and freshly revalidated `ok` responses are selected.
Teacher `needs_review`, failed/invalid outputs, explicit human rejections, and
validation/test roles are excluded. Flags are retained without silently removing
examples. Blank score sheets are not treated as human approval.
The user explicitly authorized training on these former `pilot_dev` samples;
`original_role` is retained and original ZIPs are unchanged. This export is
independent of the existing human-reviewed `pipeline export` command.
All eligible data is in train; no validation split is invented. If splitting,
keep matching image hashes AND screen groups in the same split. ScreenSpot-v2
must not be treated as an independent evaluation benchmark after this training.
ScreenSpot-Pro remains reserved for evaluation.

## Source and license attribution

Source: https://huggingface.co/datasets/OS-Copilot/ScreenSpot-v2
Revision: 5efbb1f1b5463a575f2eb7bc30fe29e49c15f93c
The upstream dataset card declares Apache-2.0. Original screenshots and annotations
are retained with source provenance. This card does not assign a new blanket
license to generated teacher responses or third-party screenshot contents.

## Upload

Create a Dataset repository, then upload the CONTENTS of this folder:

```bash
hf upload OWNER/REPOSITORY /path/to/this/folder . --repo-type dataset
```

Do not upload the enclosing software ZIP, credentials, or the project directory.
"""
