"""Full instruction partitioning and resumable per-batch image preparation."""

import codecs
import json
import re
import shutil
import sys
import tarfile
import tempfile
import urllib.parse
import urllib.request
from collections import Counter
from contextlib import ExitStack
from pathlib import Path

from .bundles import archive as bundle_archive
from .data import prepare
from .groundcua import (
    INSTRUCTION_FILES,
    MAPPING,
    PREFERRED,
    REPOSITORY,
    REVISION,
    array_records,
    download,
)
from .io import digest, file_digest, read_json, read_jsonl, write_json

ARCHIVE_SHA256 = "bdb2d8a4fced1bc39ca56f72f3c8d0b746567c801e3b6c78e00b105a209ea02a"
TEACHER = {"provider": "codex", "model": "gpt-6.1-sol", "reasoning_effort": "medium"}


def fetch_image_index(output):
    """Canonical public Hub index; download no image bodies or credentials."""
    output = Path(output)
    if output.exists():
        return output
    url = (
        f"https://huggingface.co/api/datasets/{REPOSITORY}/tree/{REVISION}/images"
        "?recursive=true&limit=1000"
    )
    rows = []
    while url:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != "https" or parsed.netloc != "huggingface.co":
            raise ValueError("Unexpected GroundCUA pagination host")
        with urllib.request.urlopen(url, timeout=60) as response:
            page = json.load(response)
            link = response.headers.get("Link", "")
        rows.extend(
            {k: row[k] for k in ("path", "size", "oid", "lfs") if k in row}
            for row in page
            if row["type"] == "file"
        )
        match = re.search(r'<([^>]+)>; rel="next"', link)
        url = match.group(1) if match else None
        print(
            f"이미지 목록 확인: {len(rows)}개 (이미지 본문 다운로드 없음)",
            file=sys.stderr,
            flush=True,
        )
    from .io import write_jsonl

    write_jsonl(output, sorted(rows, key=lambda row: row["path"]))
    return output


def setup_groundcua(output, cache, expected_plan=None):
    """Reproduce the full input plan from this checkout, with no dataset ZIP transfer."""
    output, cache = Path(output), Path(cache)
    if (output / "plan.json").exists():
        plan = load_plan(output / "plan.json")
    else:
        cache.mkdir(parents=True, exist_ok=True)
        archive = cache / "instruction_tuning.tar.gz"
        base = f"https://huggingface.co/datasets/{REPOSITORY}/resolve/{REVISION}/"
        download(base + archive.name, archive, ARCHIVE_SHA256)
        index = fetch_image_index(cache / "image-index.jsonl")
        partition_groundcua(archive, index, output)
        plan = load_plan(output / "plan.json")
    if expected_plan and plan["fingerprint"] != expected_plan:
        raise ValueError("GroundCUA plan differs from this branch's campaign")
    for batch in plan["batches"]:
        batch_files(output / "plan.json", batch["batch_id"])
    return {
        "ready": True,
        "plan": str(output / "plan.json"),
        "records": plan["records"],
        "batches": plan["batch_count"],
        "fingerprint": plan["fingerprint"],
        "images_downloaded": False,
    }


def instruction_records(path):
    with tarfile.open(path, "r|gz") as tar:
        for member in tar:
            category = INSTRUCTION_FILES.get(Path(member.name).name)
            if not member.isfile() or category is None:
                continue
            with codecs.getreader("utf-8")(tar.extractfile(member)) as stream:
                for index, record in enumerate(array_records(stream)):
                    platform, screen = record.get("platform"), record.get("id")
                    if (
                        not isinstance(platform, str)
                        or platform in ("", ".", "..")
                        or any(c in platform for c in ("/", "\\"))
                        or not isinstance(screen, str)
                        or not re.fullmatch(r"[0-9a-f]{64}", screen)
                        or not isinstance(record.get("instruction"), str)
                        or not record["instruction"].strip()
                    ):
                        raise ValueError(f"Invalid GroundCUA record: {member.name}:{index}")
                    yield {
                        **record,
                        "instruction_file": member.name,
                        "instruction_category": category,
                        "record_index": index,
                        "record_key": f"{member.name}:{index}",
                        "image_path": f"{platform}/{screen}.png",
                    }


def partition_groundcua(archive, image_index, output, batch_count=20, seed=42):
    """Two archive passes keep memory proportional to screens, not instructions."""
    output = Path(output)
    if output.exists():
        raise ValueError("Partition output already exists; choose a new directory")
    if type(batch_count) is not int or batch_count < 1 or type(seed) is not int:
        raise ValueError("Invalid batch count or seed")
    if file_digest(archive) != ARCHIVE_SHA256:
        raise ValueError("GroundCUA archive differs from pinned revision")
    images = {}
    for row in read_jsonl(image_index):
        name, sha, size = row["path"], row.get("lfs", {}).get("oid"), row["size"]
        if (
            not isinstance(name, str)
            or not name.startswith("images/")
            or Path(name).is_absolute()
            or ".." in Path(name).parts
            or not isinstance(sha, str)
            or not re.fullmatch(r"[0-9a-f]{64}", sha)
            or type(size) is not int
            or size < 1
            or name in images
        ):
            raise ValueError("Invalid or duplicate GroundCUA image index entry")
        images[name] = {"path": name, "sha256": sha, "bytes": size}
    parents, counts, category_counts, used_images = {}, Counter(), Counter(), {}

    def find(key):
        parents.setdefault(key, key)
        while parents[key] != key:
            parents[key] = parents[parents[key]]
            key = parents[key]
        return key

    for record in instruction_records(archive):
        name = "images/" + record["image_path"]
        if name not in images:
            raise ValueError(f"Image missing from pinned index: {name}")
        screen, sha = "screen:" + record["id"], "sha:" + images[name]["sha256"]
        left, right = find(screen), find(sha)
        parents[max(left, right)] = min(left, right)
        counts[screen] += 1
        category_counts[record["instruction_category"]] += 1
        used_images[name] = screen
    if set(category_counts) != set(PREFERRED):
        raise ValueError("Archive does not contain all eight supported instruction types")
    groups = Counter()
    for screen, count in counts.items():
        groups[find(screen)] += count
    if batch_count > len(groups):
        raise ValueError("Batch count exceeds original-screen groups")
    sizes, assignment = [0] * batch_count, {}
    for key in sorted(groups, key=lambda k: (-groups[k], digest([seed, k]), k)):
        target = min(range(batch_count), key=lambda i: (sizes[i], i))
        assignment[key] = target
        sizes[target] += groups[key]
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".groundcua-plan-", dir=output.parent) as temp:
        staging = Path(temp)
        directories = [staging / f"batch-{i:04d}" for i in range(batch_count)]
        for directory in directories:
            directory.mkdir()
        type_counts = [Counter() for _ in directories]
        with ExitStack() as stack:
            streams = [
                stack.enter_context((directory / "annotations.jsonl").open("w", encoding="utf-8"))
                for directory in directories
            ]
            for record in instruction_records(archive):
                target = assignment[find("screen:" + record["id"])]
                streams[target].write(
                    json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n"
                )
                type_counts[target][record["instruction_category"]] += 1
        image_batches = [[] for _ in directories]
        for name, screen in sorted(used_images.items()):
            image_batches[assignment[find(screen)]].append(images[name])
        batches = []
        for i, directory in enumerate(directories):
            write_json(directory / "images.json", image_batches[i])
            batches.append(
                {
                    "batch_id": f"{i:04d}",
                    "records": sizes[i],
                    "categories": dict(type_counts[i]),
                    "images": len(image_batches[i]),
                    "image_bytes": sum(row["bytes"] for row in image_batches[i]),
                    "files": {
                        f"batch-{i:04d}/{name}": file_digest(directory / name)
                        for name in ("annotations.jsonl", "images.json")
                    },
                }
            )
        plan = {
            "schema_version": 1,
            "kind": "groundcua-input-plan",
            "dataset": REPOSITORY,
            "revision": REVISION,
            "archive_sha256": ARCHIVE_SHA256,
            "image_index_sha256": file_digest(image_index),
            "seed": seed,
            "grouping": "source screenshot id and identical original image SHA256",
            "teacher": TEACHER,
            "role": "pilot_dev",
            "categories": dict(category_counts),
            "records": sum(sizes),
            "batch_count": batch_count,
            "batches": batches,
        }
        plan["fingerprint"] = digest(plan)
        write_json(staging / "plan.json", plan)
        Path(temp).rename(output)
    return {
        "plan": str(output / "plan.json"),
        "records": sum(sizes),
        "sizes": sizes,
        "images": len(used_images),
        "fingerprint": plan["fingerprint"],
    }


def load_plan(path):
    plan = read_json(path)
    if (
        plan.get("kind") != "groundcua-input-plan"
        or plan.get("schema_version") != 1
        or plan.get("dataset") != REPOSITORY
        or plan.get("revision") != REVISION
        or plan.get("teacher") != TEACHER
        or plan.get("role") != "pilot_dev"
        or plan.get("fingerprint") != digest({k: v for k, v in plan.items() if k != "fingerprint"})
    ):
        raise ValueError("Invalid GroundCUA plan or changed teacher settings")
    return plan


def batch_files(plan_path, batch_id):
    plan_path = Path(plan_path)
    plan = load_plan(plan_path)
    batch = next((b for b in plan["batches"] if b["batch_id"] == batch_id), None)
    if batch is None:
        raise ValueError("Unknown GroundCUA batch id")
    for name, expected in batch["files"].items():
        path = (plan_path.parent / name).resolve()
        if not path.is_relative_to(plan_path.parent.resolve()) or file_digest(path) != expected:
            raise ValueError("GroundCUA batch metadata checksum mismatch")
    return plan, batch, plan_path.parent / f"batch-{batch_id}"


def bundle_groundcua_batch(plan_path, batch_id, output):
    plan, batch, directory = batch_files(plan_path, batch_id)
    return bundle_archive(
        output,
        {
            "plan.json": Path(plan_path),
            **{
                f"batch-{batch_id}/{name}": directory / name
                for name in ("annotations.jsonl", "images.json")
            },
        },
        {
            "kind": "groundcua-input-plan",
            "batch_id": batch_id,
            "records": batch["records"],
            "fingerprint": plan["fingerprint"],
            "images_included": False,
        },
    )


def prepare_groundcua_batch(plan_path, batch_id, output):
    """No inference; downloads are individually hash-checked and restartable."""
    plan, batch, directory = batch_files(plan_path, batch_id)
    output = Path(output)
    expected_job = {
        "schema_version": 1,
        **plan["teacher"],
        "manifest": "manifest.jsonl",
        "output": "run",
        "timeout": 300,
        "retries": 1,
    }
    state = {"fingerprint": plan["fingerprint"], "batch_id": batch_id}
    state_path = output / "batch-source.json"
    if state_path.exists():
        if read_json(state_path) != state:
            raise ValueError("Output belongs to another GroundCUA batch")
    elif output.exists() and any(output.iterdir()):
        raise ValueError("Nonempty output has no matching batch provenance")
    if (output / "job.json").exists() and read_json(output / "job.json") != expected_job:
        raise ValueError("Existing job settings differ; use a new output")
    output.mkdir(parents=True, exist_ok=True)
    write_json(state_path, state)
    images = read_json(directory / "images.json")
    remaining = sum(row["bytes"] for row in images if not (output / row["path"]).exists())
    if shutil.disk_usage(output).free < remaining + 256 * 1024 * 1024:
        raise ValueError("Not enough free space for this batch and preparation files")
    base = f"https://huggingface.co/datasets/{REPOSITORY}/resolve/{REVISION}/"
    for index, row in enumerate(images, 1):
        path = (output / row["path"]).resolve()
        if not path.is_relative_to(output.resolve() / "images"):
            raise ValueError("Unsafe GroundCUA image path")
        download(base + urllib.parse.quote(row["path"]), path, row["sha256"])
        if index == 1 or index % 25 == 0 or index == len(images):
            print(
                f"이미지 준비 {index}/{len(images)} (검증 및 재사용 포함)",
                file=sys.stderr,
                flush=True,
            )
    shutil.copyfile(directory / "annotations.jsonl", output / "annotations.jsonl")
    summary = prepare(
        output / "annotations.jsonl",
        output / "images",
        output / "manifest.jsonl",
        "mapped",
        REPOSITORY,
        REVISION,
        plan["role"],
        MAPPING,
    )
    if not summary["valid"]:
        raise ValueError("No valid records; inspect manifest.prepare.json")
    write_json(output / "job.json", expected_job)
    return {
        "batch_id": batch_id,
        "raw_records": batch["records"],
        **summary,
        "job": str(output / "job.json"),
        "teacher": plan["teacher"],
        "next": f"./team --config {output / 'job.json'} plan",
    }
