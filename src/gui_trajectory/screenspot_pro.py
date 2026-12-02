"""Official ScreenSpot-Pro sampling, preserving evaluation roles and original pixels."""

import hashlib
import json
import re
import sys
import urllib.parse
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .groundcua import download
from .io import digest, file_digest, read_json, write_json, write_jsonl

REPOSITORY = "likaixin/ScreenSpot-Pro"
REVISION = "210e78d3844251110bff86c95835ebd37a6930fa"
MAPPING = {
    "image": "img_filename",
    "instruction": "instruction",
    "bbox": "bbox",
    "bbox_format": "xyxy",
    "units": "pixels",
    "id": "record_key",
    "platform": "platform",
    "element_type": "ui_type",
    "group": "img_filename",
    "image_size": "img_size",
}


def hub_tree(revision):
    url = (
        f"https://huggingface.co/api/datasets/{REPOSITORY}/tree/{revision}"
        "?recursive=true&limit=1000"
    )
    entries = []
    while url:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != "https" or parsed.netloc != "huggingface.co":
            raise ValueError("Unexpected dataset pagination URL")
        with urllib.request.urlopen(url, timeout=60) as response:
            entries.extend(json.load(response))
            link = response.headers.get("Link", "")
        match = re.search(r'<([^>]+)>; rel="next"', link)
        url = match.group(1) if match else None
    return entries


def select_records(records, count=6, seed=42):
    if type(count) is not int or not 1 <= count <= 100:
        raise ValueError("ScreenSpot-Pro sample count must be between 1 and 100")
    buckets = {}
    for record in records:
        if not isinstance(record.get("instruction"), str) or not record["instruction"].strip():
            raise ValueError("Missing original English instruction")
        key = (record["platform"], record["ui_type"])
        buckets.setdefault(key, []).append(record)
    for key in buckets:
        buckets[key].sort(key=lambda row: digest([seed, row["record_key"]]))
    chosen, screens, apps = [], set(), set()
    while len(chosen) < count:
        advanced = False
        for key in sorted(buckets):
            available = [row for row in buckets[key] if row["img_filename"] not in screens]
            if not available:
                continue
            row = next((r for r in available if r["application"] not in apps), available[0])
            chosen.append(row)
            screens.add(row["img_filename"])
            apps.add(row["application"])
            advanced = True
            if len(chosen) == count:
                break
        if not advanced:
            raise ValueError("Not enough distinct ScreenSpot-Pro screenshots")
    return chosen


def fetch_screenspot_pro(output, count=6, seed=42, revision=REVISION, all_records=False):
    output = Path(output)
    if (output / "source.json").exists():
        raise ValueError("ScreenSpot-Pro source already exists; use a new directory")
    if type(count) is not int or not 1 <= count <= 100:
        raise ValueError("ScreenSpot-Pro sample count must be between 1 and 100")
    api = f"https://huggingface.co/api/datasets/{REPOSITORY}/revision/"
    with urllib.request.urlopen(
        api + urllib.parse.quote(revision, safe=""), timeout=60
    ) as response:
        resolved = json.load(response)["sha"]
    entries = hub_tree(resolved)
    files = {row["path"]: row for row in entries if row["type"] == "file"}
    annotations = sorted(
        name for name in files if name.startswith("annotations/") and name.endswith(".json")
    )
    if not annotations:
        raise ValueError("No official ScreenSpot-Pro annotations found")
    records, hashes, inventory = [], {}, {}
    base = f"https://huggingface.co/datasets/{REPOSITORY}/resolve/{resolved}/"
    for name in annotations:
        target = (output / name).resolve()
        if not target.is_relative_to(output.resolve() / "annotations"):
            raise ValueError("Unsafe annotation path")
        # Annotations are small Git blobs, whose bytes can be verified without LFS.
        expected = files[name]["oid"]
        if not target.exists() or git_blob_digest(target) != expected:
            download(base + urllib.parse.quote(name), target)
        if git_blob_digest(target) != expected:
            raise ValueError("Official annotation Git blob checksum mismatch")
        hashes[name] = file_digest(target)
        rows = json.loads(target.read_text(encoding="utf-8"))
        inventory[name] = len(rows)
        records.extend(
            {**row, "annotation_file": name, "record_index": i, "record_key": f"{name}:{row['id']}"}
            for i, row in enumerate(rows)
        )
    selected = records if all_records else select_records(records, count, seed)

    def fetch_image(filename):
        name = "images/" + filename
        target = (output / name).resolve()
        if not target.is_relative_to(output.resolve() / "images") or name not in files:
            raise ValueError("Unsafe or missing screenshot path")
        entry = files[name]
        expected = entry.get("lfs", {}).get("oid")
        sha = download(base + urllib.parse.quote(name), target, expected)
        if expected is None and git_blob_digest(target) != entry["oid"]:
            raise ValueError("Screenshot Git blob checksum mismatch")
        return name, sha

    filenames = sorted({row["img_filename"] for row in selected})
    with ThreadPoolExecutor(max_workers=4) as pool:
        for index, (name, sha) in enumerate(pool.map(fetch_image, filenames), 1):
            hashes[name] = sha
            if index == 1 or index % 25 == 0 or index == len(filenames):
                print(
                    f"ScreenSpot-Pro 이미지 준비 {index}/{len(filenames)}",
                    file=sys.stderr,
                    flush=True,
                )
    write_jsonl(output / "selected.jsonl", selected)
    write_json(output / "mapping.json", MAPPING)
    hashes["selected.jsonl"] = file_digest(output / "selected.jsonl")
    hashes["mapping.json"] = file_digest(output / "mapping.json")
    source = {
        "dataset": REPOSITORY,
        "revision": resolved,
        "count": len(selected),
        "seed": seed,
        "role": "test",
        "scope": "all" if all_records else "sample",
        "sampling": "all original records"
        if all_records
        else "platform/ui_type round robin, distinct screens, app diversity",
        "original_records": len(records),
        "annotation_counts": inventory,
        "platform_counts": dict(Counter(row["platform"] for row in records)),
        "ui_type_counts": dict(Counter(row["ui_type"] for row in records)),
        "sha256": hashes,
    }
    write_json(output / "source.json", source)
    return source


def setup_screenspot_pro(output, expected_fingerprint=None, batch_count=20):
    """Prepare the evaluation-only team manifest and fixed, reproducible campaign."""
    from .campaign import create_campaign, load_campaign
    from .data import prepare

    output = Path(output)
    source_path = output / "source.json"
    if source_path.exists():
        source = read_json(source_path)
        if (
            source.get("dataset") != REPOSITORY
            or source.get("revision") != REVISION
            or source.get("scope") != "all"
            or source.get("role") != "test"
        ):
            raise ValueError("Source is not the pinned full ScreenSpot-Pro dataset")
        for name, sha in source["sha256"].items():
            path = (output / name).resolve()
            if not path.is_relative_to(output.resolve()) or file_digest(path) != sha:
                raise ValueError("ScreenSpot-Pro source checksum mismatch")
    else:
        source = fetch_screenspot_pro(output, all_records=True)
    manifest = output / "manifest.jsonl"
    report = prepare(
        output / "selected.jsonl",
        output / "images",
        manifest,
        "mapped",
        REPOSITORY,
        REVISION,
        "test",
        MAPPING,
    )
    campaign = output / "campaign-team20.json"
    if not campaign.exists():
        create_campaign(
            manifest,
            campaign,
            "screenspot-pro-team20-v1",
            seed=42,
            batch_count=batch_count,
            providers=("codex",),
            model="gpt-6.1-sol",
            reasoning_effort="medium",
        )
    catalog = load_campaign(campaign, manifest)
    if expected_fingerprint and catalog["fingerprint"] != expected_fingerprint:
        raise ValueError("ScreenSpot-Pro campaign differs from this branch's settings")
    return {
        "ready": True,
        "raw_records": source["original_records"],
        **report,
        "batches": len(catalog["batches"]),
        "sizes": [len(b["sample_ids"]) for b in catalog["batches"]],
        "fingerprint": catalog["fingerprint"],
        "campaign": str(campaign),
    }


def git_blob_digest(path):
    raw = Path(path).read_bytes()
    return hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()
