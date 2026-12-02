"""Bounded GroundCUA instruction sampling with original screenshots and provenance."""

import codecs
import json
import random
import re
import shutil
import tarfile
import urllib.parse
import urllib.request
from pathlib import Path

from .io import file_digest, write_json, write_jsonl

REPOSITORY = "ServiceNow/GroundCUA"
REVISION = "5d6845b0116029d46ec762e734701c5b8ce207c3"
ARCHIVE = "instruction_tuning.tar.gz"
PREFERRED = (
    "direct_text",
    "direct_icon",
    "functional",
    "direct_general_templates",
    "direct_miscellaneous",
    "direct_description",
    "functional_extra",
    "spatial",
)
INSTRUCTION_FILES = {
    **{f"{category}_instructions.json": category for category in PREFERRED[:6]},
    "functional_instructions_extra.json": "functional_extra",
    "spatial_data.json": "spatial",
}
MAPPING = {
    "image": "image_path",
    "instruction": "instruction",
    "bbox": "bbox",
    "point": "cordinate",
    "bbox_format": "xyxy",
    "units": "pixels",
    "id": "record_key",
    "platform_value": "desktop",
    "element_type": "category",
    "group": "image_path",
}


def array_records(stream):
    """Read a JSON array incrementally, including non-ASCII and multiline text."""
    decoder, buffer, ended = json.JSONDecoder(), "", False

    def fill():
        nonlocal buffer, ended
        chunk = stream.read(65536)
        buffer += chunk
        ended = not chunk

    fill()
    buffer = buffer.lstrip()
    if not buffer.startswith("["):
        raise ValueError("GroundCUA instruction file must be a JSON array")
    buffer = buffer[1:]
    expect_value, allow_end = True, True
    while True:
        buffer = buffer.lstrip()
        while not buffer and not ended:
            fill()
            buffer = buffer.lstrip()
        if buffer.startswith("]"):
            if not allow_end:
                raise ValueError("Trailing comma in instruction array")
            if buffer[1:].strip() or stream.read().strip():
                raise ValueError("Unexpected text after instruction array")
            return
        if not expect_value:
            if not buffer.startswith(","):
                raise ValueError("Missing instruction array delimiter")
            buffer = buffer[1:].lstrip()
            expect_value, allow_end = True, False
            continue
        while True:
            try:
                record, end = decoder.raw_decode(buffer)
                break
            except json.JSONDecodeError as exc:
                if ended:
                    raise ValueError("Truncated or invalid instruction JSON") from exc
                fill()
                buffer = buffer.lstrip()
        buffer = buffer[end:]
        yield record
        expect_value, allow_end = False, True


def select_records(archive, count=8, seed=42, categories=None):
    if not 1 <= count <= 100:
        raise ValueError("GroundCUA sample count must be between 1 and 100")
    requested = set(PREFERRED if categories is None else categories)
    if not requested or requested - set(PREFERRED):
        raise ValueError("Unsupported or empty GroundCUA categories")
    buckets, counts = {}, {}
    with tarfile.open(archive, mode="r|gz") as tar:
        for member in tar:
            category = INSTRUCTION_FILES.get(Path(member.name).name)
            if not member.isfile() or category not in requested:
                continue
            if category in buckets:
                raise ValueError("Repeated instruction category")
            rng = random.Random(f"{seed}:{member.name}")
            pool, seen = [], 0
            with codecs.getreader("utf-8")(tar.extractfile(member)) as stream:
                for index, record in enumerate(array_records(stream)):
                    if not isinstance(record, dict):
                        raise ValueError("Instruction record is not an object")
                    if not isinstance(record.get("instruction"), str):
                        raise ValueError("Missing GroundCUA instruction")
                    candidate = {
                        **record,
                        "instruction_file": member.name,
                        "instruction_category": category,
                        "record_index": index,
                    }
                    seen += 1
                    if len(pool) < count * 4:
                        pool.append(candidate)
                    else:
                        replacement = rng.randrange(seen)
                        if replacement < len(pool):
                            pool[replacement] = candidate
            rng.shuffle(pool)
            buckets[category], counts[category] = pool, seen
    if requested - set(buckets):
        raise ValueError("Requested GroundCUA instruction files missing from archive")
    categories = [c for c in PREFERRED if c in buckets]
    chosen, screens, platforms = [], set(), set()
    for require_new_platform in (True, False):
        while len(chosen) < count:
            advanced = False
            for category in categories:
                for record in buckets[category]:
                    screen = (record.get("platform"), record.get("id"))
                    if screen in screens or (require_new_platform and screen[0] in platforms):
                        continue
                    chosen.append(record)
                    screens.add(screen)
                    platforms.add(screen[0])
                    advanced = True
                    break
                if len(chosen) == count:
                    break
            if not advanced:
                break
    if len(chosen) != count:
        raise ValueError("Not enough distinct GroundCUA screens in sampled candidates")
    return chosen, counts


def download(url, path, expected=None):
    if path.exists() and expected and file_digest(path) == expected:
        return expected
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".part")
    try:
        with urllib.request.urlopen(url, timeout=120) as source, temporary.open("wb") as stream:
            shutil.copyfileobj(source, stream)
        sha = file_digest(temporary)
        if expected and sha != expected:
            raise ValueError("GroundCUA download checksum mismatch")
        temporary.replace(path)
        return sha
    finally:
        temporary.unlink(missing_ok=True)


def fetch_groundcua(output, count=8, seed=42, revision=REVISION, categories=None):
    """Download the instruction archive (~202MB) and only selected PNG/JSON pairs."""
    if not 1 <= count <= 100:
        raise ValueError("GroundCUA sample count must be between 1 and 100")
    output = Path(output)
    if (output / "source.json").exists():
        raise ValueError("GroundCUA source already exists; choose a new directory")
    api = f"https://huggingface.co/api/datasets/{REPOSITORY}"
    encoded = urllib.parse.quote(revision, safe="")
    with urllib.request.urlopen(f"{api}/revision/{encoded}", timeout=60) as response:
        resolved = json.load(response)["sha"]
    with urllib.request.urlopen(f"{api}/tree/{resolved}?limit=100", timeout=60) as response:
        entries = json.load(response)
    expected = next(row["lfs"]["oid"] for row in entries if row["path"] == ARCHIVE)
    base = f"https://huggingface.co/datasets/{REPOSITORY}/resolve/{resolved}/"
    hashes = {ARCHIVE: download(base + ARCHIVE, output / ARCHIVE, expected)}
    records, counts = select_records(output / ARCHIVE, count, seed, categories)
    for record in records:
        platform, screen = record["platform"], record["id"]
        if (
            not isinstance(platform, str)
            or platform in ("", ".", "..")
            or any(c in platform for c in ("/", "\\"))
        ):
            raise ValueError("Unsafe GroundCUA platform")
        if not isinstance(screen, str) or not re.fullmatch(r"[0-9a-f]{64}", screen):
            raise ValueError("GroundCUA screenshot id must be a SHA256 name")
        for folder, suffix in (("images", ".png"), ("data", ".json")):
            name = f"{folder}/{platform}/{screen}{suffix}"
            hashes[name] = download(base + urllib.parse.quote(name), output / name)
        record["image_path"] = f"{platform}/{screen}.png"
        record["record_key"] = f"{record['instruction_file']}:{record['record_index']}"
    write_jsonl(output / "annotations.jsonl", records)
    write_json(output / "mapping.json", MAPPING)
    hashes["annotations.jsonl"] = file_digest(output / "annotations.jsonl")
    hashes["mapping.json"] = file_digest(output / "mapping.json")
    source = {
        "dataset": REPOSITORY,
        "revision": resolved,
        "seed": seed,
        "count": count,
        "sampling": "category reservoir, distinct screenshots and apps when available",
        "scope": "selected bbox-backed and pixel-point instruction categories; remaining omitted",
        "categories": list(counts),
        "instruction_file_counts": counts,
        "sha256": hashes,
    }
    write_json(output / "source.json", source)
    return source
