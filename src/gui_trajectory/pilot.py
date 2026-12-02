"""Reproducible three-condition pilot protocol and dependency-free scoring."""

import csv
import io
import math
import os
import random
import re
from collections import Counter, defaultdict
from pathlib import Path

from .io import digest, file_digest, read_json, write_json, write_jsonl

MODEL = "Qwen/Qwen2.5-VL-3B-Instruct"
MODEL_REVISION = "66285546d2b821cf421d4f5eb2576359d3770cd3"
MMLU_REVISION = "c30699e8356da336a370243923dbaf21066bb9fe"
GUI_INSTRUCTION = (
    "Locate the element requested in this original screenshot. You may briefly describe "
    "visible evidence. End with exactly one final line click(x,y), where x and y are "
    "normalized original-image coordinates between 0 and 1.\nTask: "
)


def rows(path):
    import json

    with Path(path).open(encoding="utf-8") as stream:
        return [json.loads(line) for line in stream if line.strip()]


def canonical_click(row):
    point = row["reference_answer"]["point"]
    if len(point) != 2 or not all(
        isinstance(n, (int, float)) and not isinstance(n, bool) and math.isfinite(n) and 0 <= n <= 1
        for n in point
    ):
        raise ValueError("Invalid canonical reference point")
    return f"click({point[0]:.8f},{point[1]:.8f})"


def expert_target(row):
    return "\n".join(row["visual_steps"]) + "\n" + canonical_click(row)


def parse_click(text):
    matches = re.findall(r"click\(([^()]*)\)", text)
    if len(matches) != 1 or not text.rstrip().endswith(f"click({matches[0]})"):
        return None
    try:
        point = [float(value.strip()) for value in matches[0].split(",")]
    except ValueError:
        return None
    if len(point) != 2 or not all(math.isfinite(n) and 0 <= n <= 1 for n in point):
        return None
    return point


def processed_canvas(width, height, max_pixels, min_pixels=256 * 256, factor=28):
    """Match Qwen2VLImageProcessor smart_resize in transformers 4.57.1."""
    if width <= 0 or height <= 0 or max(width, height) / min(width, height) > 200:
        raise ValueError("Unsupported image dimensions for Qwen smart_resize")
    h_bar, w_bar = round(height / factor) * factor, round(width / factor) * factor
    if h_bar * w_bar > max_pixels:
        beta = math.sqrt(height * width / max_pixels)
        h_bar = max(factor, math.floor(height / beta / factor) * factor)
        w_bar = max(factor, math.floor(width / beta / factor) * factor)
    elif h_bar * w_bar < min_pixels:
        beta = math.sqrt(min_pixels / (height * width))
        h_bar = math.ceil(height * beta / factor) * factor
        w_bar = math.ceil(width * beta / factor) * factor
    return w_bar, h_bar


def parse_native_point(text, width, height, max_pixels, coordinate_mode="processed_pixels"):
    """GT-free secondary parser: unit-square points, otherwise processed pixels.

    No original-pixel/1000-scale alternatives or bbox-dependent scale selection.
    Multiple point commands/pairs are ambiguous and are rejected.
    """
    canvas = processed_canvas(width, height, max_pixels)
    strict = parse_click(text)
    if strict is not None:
        return {
            "point": strict,
            "format": "strict_normalized_click",
            "coordinate_system": "normalized_unit_square",
            "processed_canvas": list(canvas),
        }
    if coordinate_mode == "qwen2_vl_1000":
        return parse_qwen2_point(text, canvas)
    if coordinate_mode != "processed_pixels":
        raise ValueError("Unsupported native coordinate mode")
    number = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
    pair = rf"\(\s*({number})\s*,\s*({number})\s*\)"
    xml = re.findall(r"<(?:point|points)\b([^>]*)>", text, flags=re.I)
    clicks = re.findall(rf"\bclick\s*{pair}", text, flags=re.I)
    pairs = re.findall(pair, text)
    kind, raw = None, None
    if xml:
        if len(xml) != 1 or clicks or pairs:
            return None
        attributes_list = re.findall(r"\b([a-zA-Z]\w*)\s*=\s*['\"]([^'\"]*)['\"]", xml[0])
        coordinates = [
            (key, value) for key, value in attributes_list if re.fullmatch(r"[xy]\d*", key)
        ]
        attributes = dict(coordinates)
        if len(attributes) != len(coordinates) or set(attributes) not in ({"x1", "y1"}, {"x", "y"}):
            return None
        if "x1" in attributes and "y1" in attributes:
            raw = [attributes["x1"], attributes["y1"]]
        elif "x" in attributes and "y" in attributes:
            raw = [attributes["x"], attributes["y"]]
        else:
            return None
        kind = "qwen_xml_point"
    elif clicks:
        if len(clicks) != 1 or len(pairs) != 1:
            return None
        raw, kind = clicks[0], "click"
    elif len(pairs) == 1:
        raw, kind = pairs[0], "coordinate_tuple"
    if raw is None:
        return None
    try:
        x, y = map(float, raw)
    except ValueError:
        return None
    if not all(math.isfinite(value) for value in (x, y)):
        return None
    if 0 <= x <= 1 and 0 <= y <= 1:
        normalized, system = [x, y], "normalized_unit_square"
    elif 0 <= x <= canvas[0] and 0 <= y <= canvas[1]:
        normalized, system = [x / canvas[0], y / canvas[1]], "processed_canvas_pixels"
    else:
        return None
    return {
        "point": normalized,
        "format": kind,
        "coordinate_system": system,
        "processed_canvas": list(canvas),
    }


def parse_qwen2_point(text, canvas):
    """Qwen2-VL official 0-1000 native convention; never try pixel alternatives."""
    number = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
    pair = rf"\(\s*({number})\s*,\s*({number})\s*\)"
    pairs = re.findall(pair, text)
    bbox = re.findall(rf"{pair}\s*,\s*{pair}", text)
    if len(bbox) == 1 and len(pairs) == 2:
        values = list(map(float, bbox[0]))
        if not all(math.isfinite(value) and 0 <= value <= 1000 for value in values):
            return None
        if values[0] > values[2] or values[1] > values[3]:
            return None
        point = [(values[0] + values[2]) / 2000, (values[1] + values[3]) / 2000]
        return {
            "point": point,
            "format": "qwen2_native_bbox",
            "coordinate_system": "normalized_1000",
            "processed_canvas": list(canvas),
        }
    if len(pairs) != 1:
        return None
    x, y = map(float, pairs[0])
    if not all(math.isfinite(value) and 0 <= value <= 1000 for value in (x, y)):
        return None
    unit = x <= 1 and y <= 1
    point = [x, y] if unit else [x / 1000, y / 1000]
    return {
        "point": point,
        "format": "qwen2_native_point",
        "coordinate_system": "normalized_unit_square" if unit else "normalized_1000",
        "processed_canvas": list(canvas),
    }


def native_diagnostics(predictions, examples, max_pixels, coordinate_mode="processed_pixels"):
    by_id = {row["id"]: row for row in examples}
    if (
        len({row["id"] for row in predictions}) != len(predictions)
        or {row["id"] for row in predictions} != by_id.keys()
    ):
        raise ValueError("Native diagnostics require the frozen evaluation identities")
    result = []
    for prediction in predictions:
        example = by_id[prediction["id"]]
        parsed = parse_native_point(
            prediction["response"],
            example["image_width"],
            example["image_height"],
            max_pixels,
            coordinate_mode,
        )
        point = parsed["point"] if parsed else None
        result.append(
            {
                "id": prediction["id"],
                "native_point": point,
                "native_correct": correct_click(point, example["reference_answer"]),
                "native_parse": parsed,
            }
        )
    return result


def correct_click(point, answer):
    if point is None:
        return False
    box = answer.get("bbox")
    if box:
        return box[0] <= point[0] <= box[2] and box[1] <= point[1] <= box[3]
    return math.dist(point, answer["point"]) <= 0.002


def labels_for_response(input_ids, prompt_length):
    if not 0 < prompt_length < len(input_ids):
        raise ValueError("Empty prompt or assistant target")
    return [-100] * prompt_length + list(input_ids[prompt_length:])


def accept_projection(current, proposal):
    return math.isfinite(proposal) and proposal > current


def connected_groups(records):
    ordered = sorted(records, key=lambda row: row["id"])
    if len({r["id"] for r in ordered}) != len(ordered):
        raise ValueError("Duplicate training identity")
    parent = list(range(len(ordered)))

    def find(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    seen = {}
    for index, row in enumerate(ordered):
        for key in (("image", row["image_sha256"]), ("group", row.get("group_id"))):
            if key[1] is None:
                continue
            if key in seen:
                parent[find(index)] = find(seen[key])
            else:
                seen[key] = index
    groups = defaultdict(list)
    for index, row in enumerate(ordered):
        groups[find(index)].append(row)
    return list(groups.values())


def split_groups(records, seed=42):
    """Greedy strata balancing, preserving connected image/group components."""
    components = connected_groups(records)
    if len(components) < 3:
        raise ValueError("At least three independent screen groups are needed")
    rng = random.Random(seed)
    rng.shuffle(components)
    components.sort(key=lambda group: -len(group))
    strata = Counter(row.get("stratum", "unknown") for row in records)
    names, fractions = ("train", "dev", "test"), (0.8, 0.1, 0.1)
    partitions = {name: [] for name in names}
    counts = {name: Counter() for name in names}
    for group in components:
        additions = Counter(row.get("stratum", "unknown") for row in group)
        candidates = []
        for name, fraction in zip(names, fractions, strict=True):
            delta = 0.0
            for stratum, count in additions.items():
                target = max(1, strata[stratum] * fraction)
                before = counts[name][stratum] - target
                delta += ((before + count) ** 2 - before**2) / target
            candidates.append((delta, names.index(name), name))
        name = min(candidates)[2]
        partitions[name].extend(group)
        counts[name].update(additions)
    if any(not partition for partition in partitions.values()):
        raise ValueError("Grouped split produced an empty partition")
    return {
        name: sorted(partition, key=lambda row: row["id"]) for name, partition in partitions.items()
    }


def cap_groups(records, limit, seed=42):
    if limit is None or len(records) <= limit:
        return records
    if limit < 1:
        raise ValueError("Pilot limits must be positive")
    groups = connected_groups(records)
    random.Random(seed).shuffle(groups)
    totals = Counter(row.get("stratum", "unknown") for row in records)
    targets = {key: count * limit / len(records) for key, count in totals.items()}
    selected, counts = [], Counter()
    while groups:
        possible = [
            (index, group)
            for index, group in enumerate(groups)
            if len(selected) + len(group) <= limit
        ]
        if not possible:
            break

        def penalty(item):
            additions = Counter(row.get("stratum", "unknown") for row in item[1])
            return sum(
                ((counts[key] + additions[key] - target) ** 2 - (counts[key] - target) ** 2)
                / max(1, target)
                for key, target in targets.items()
            )

        index, group = min(possible, key=penalty)
        selected.extend(group)
        counts.update(row.get("stratum", "unknown") for row in group)
        groups.pop(index)
    if not selected:
        raise ValueError("Pilot limit is smaller than every complete screen group")
    return sorted(selected, key=lambda row: row["id"])


def prepare(
    dataset,
    output,
    seed=42,
    train_limit=None,
    dev_limit=None,
    test_limit=None,
    max_pixels=1024 * 1024,
    retention_count=128,
):
    dataset, output = Path(dataset).resolve(), Path(output).resolve()
    if output.exists():
        raise ValueError("Pilot output already exists; reuse it for run or choose a new directory")
    metadata = dataset / "train/metadata.jsonl"
    audits = {r["id"]: r for r in rows(dataset / "records/all.jsonl")}
    records = rows(metadata)
    verified = set()
    for row in records:
        image = (dataset / "train" / row["file_name"]).resolve()
        if not image.is_relative_to(dataset):
            raise ValueError("Image escapes dataset root")
        if image not in verified:
            if file_digest(image) != row["image_sha256"]:
                raise ValueError("Image hash differs from training metadata")
            verified.add(image)
        canonical_click(row)
        row["image_path"] = os.path.relpath(image, output)
        attrs = audits[row["id"]]["sample"].get("attributes", {})
        row["stratum"] = (
            f"{attrs.get('platform', 'unknown')}/{attrs.get('element_type', 'unknown')}"
        )
    partitions = split_groups(records, seed)
    # Limits select complete groups from the already-frozen split, never reassign them.
    for name in partitions:
        limit = {"train": train_limit, "dev": dev_limit, "test": test_limit}[name]
        partitions[name] = cap_groups(partitions[name], limit, seed)
    config = {
        "protocol_version": 1,
        "seed": seed,
        "conditions": ["base", "expert", "projection"],
        "model": MODEL,
        "model_revision": MODEL_REVISION,
        "model_license": "qwen-research",
        "retention_dataset": "cais/mmlu",
        "retention_revision": MMLU_REVISION,
        "retention_file": "all/test-00000-of-00001.parquet",
        "retention_count": retention_count,
        "epochs": 2,
        "learning_rate": 5e-5,
        "micro_batch": 1,
        "gradient_accumulation": 16,
        "lora_rank": 16,
        "lora_alpha": 32,
        "max_pixels": max_pixels,
        "max_sequence_length": 2048,
        "max_new_tokens": 256,
        "projection_block_size": 32,
        "projection_mutations": 4,
        "projection_temperature": 0.6,
        "generation_top_k": 0,
        "repetition_penalty": 1.0,
        "projection_method": "blockwise greedy mean-logprob approximation; not exact MH",
        "action_policy": "reference point fixed across conditions; rationale-only projection",
        "dataset_metadata_sha256": file_digest(metadata),
        "dataset_audit_sha256": file_digest(dataset / "records/all.jsonl"),
        "split_sizes": {name: len(part) for name, part in partitions.items()},
        "split_fingerprint": digest(
            {name: [r["id"] for r in part] for name, part in partitions.items()}
        ),
        "split_content_fingerprint": digest(partitions),
        "limits": {"train": train_limit, "dev": dev_limit, "test": test_limit},
        "gui_prompt": GUI_INSTRUCTION,
        "scope": "single-seed LoRA pilot; internal v2 evaluation; ScreenSpot-Pro untouched",
    }
    output.mkdir(parents=True)
    for name, part in partitions.items():
        write_jsonl(output / f"{name}.jsonl", part)
    write_json(output / "protocol.json", config)
    write_json(output / "protocol-identity.json", {"sha256": digest(config)})
    return {"output": str(output), **config}


def transitions(base, current):
    base_map = {r["id"]: bool(r["correct"]) for r in base}
    current_map = {r["id"]: bool(r["correct"]) for r in current}
    if len(base_map) != len(base) or len(current_map) != len(current):
        raise ValueError("Duplicate retention prediction identities")
    if base_map.keys() != current_map.keys() or not base_map:
        raise ValueError("Retention comparisons require the same nonempty evaluation identities")
    lost = sum(base_map[key] and not current_map[key] for key in base_map)
    gained = sum(not base_map[key] and current_map[key] for key in base_map)
    denominator = sum(base_map.values())
    return {
        "lost": lost,
        "gained": gained,
        "base_correct": denominator,
        "forget_rate": lost / denominator if denominator else None,
        "delta_accuracy": (gained - lost) / len(base_map),
    }


def report(output):
    output = Path(output)
    base = rows(output / "evaluations/base/retention.jsonl")
    config = read_json(output / "protocol.json")
    frozen = {split: rows(output / f"{split}.jsonl") for split in ("dev", "test")}
    native_policy = {
        "version": 2,
        "added_after_observing_base_dev_output_format": True,
        "role": "secondary post-hoc diagnostic, not used for model selection",
        "coordinate_rule": "unit square unchanged, otherwise processed-canvas pixels",
        "authoritative_action": (
            "valid strict final normalized click takes precedence over narrative coordinates"
        ),
        "resize": "Qwen smart_resize, factor 28, min_pixels 65536",
        "max_pixels": config["max_pixels"],
        "ground_truth_used_for_parsing": False,
        "accepted_formats": ["single XML point", "single click", "single coordinate tuple"],
        "no_alternative_scales_or_best_match_to_bbox": True,
        "model_coordinate_mode": config.get("native_coordinate_mode", "processed_pixels"),
    }
    if config.get("native_coordinate_mode") == "qwen2_vl_1000":
        native_policy.update(
            coordinate_rule="strict unit-square click first, otherwise Qwen2-VL native 0-1000",
            accepted_formats=["single point tuple", "single click", "single native bbox pair"],
            coordinate_mode_declared_before_2b_base_evaluation=True,
            coordinate_source="https://github.com/likaixin2000/ScreenSpot-Pro-GUI-Grounding/blob/main/models/qwen2vl.py",
        )
    write_json(output / "native-parser-policy.json", native_policy)
    summaries = []
    for directory in sorted((output / "evaluations").iterdir()):
        metrics = directory / "metrics.json"
        if not metrics.exists():
            continue
        value = read_json(metrics)
        value.update(transitions(base, rows(directory / "retention.jsonl")))
        native = {}
        for split in ("dev", "test"):
            diagnostics = native_diagnostics(
                rows(directory / f"gui-{split}.jsonl"),
                frozen[split],
                config["max_pixels"],
                config.get("native_coordinate_mode", "processed_pixels"),
            )
            accuracy = sum(row["native_correct"] for row in diagnostics) / len(diagnostics)
            value[f"gui_{split}_strict_format_accuracy"] = value[f"gui_{split}_accuracy"]
            value[f"gui_{split}_native_grounding_accuracy"] = accuracy
            value[f"gui_{split}_native_invalid"] = sum(
                row["native_parse"] is None for row in diagnostics
            )
            write_jsonl(directory / f"gui-{split}-native.jsonl", diagnostics)
            native[split] = {
                "strict_format_accuracy": value[f"gui_{split}_accuracy"],
                "native_grounding_accuracy": accuracy,
                "native_invalid": value[f"gui_{split}_native_invalid"],
            }
        write_json(directory / "native-metrics.json", {"policy": native_policy, "splits": native})
        summaries.append(value)
    write_json(output / "report.json", summaries)
    stream = io.StringIO()
    keys = [
        "condition",
        "epoch",
        "gui_dev_accuracy",
        "gui_test_accuracy",
        "gui_dev_native_grounding_accuracy",
        "gui_test_native_grounding_accuracy",
        "retention_accuracy",
        "lost",
        "gained",
        "forget_rate",
        "delta_accuracy",
    ]
    writer = csv.DictWriter(stream, fieldnames=keys, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(summaries)
    (output / "report.csv").write_text(stream.getvalue(), encoding="utf-8")
    lines = [
        "# GUI trajectory SFT pilot",
        "",
        "Single seed, exploratory results. No significance claim.",
        "Strict-format accuracy is the unchanged primary point-in-bbox metric, counting malformed "
        "outputs as failures. Native grounding is a secondary post-hoc diagnostic added after "
        "observing Base dev formats, applied identically to every condition. It was not used "
        "for checkpoint/configuration selection. The parser uses the fixed model-native coordinate "
        "convention (processor pixels for Qwen2.5-VL, 0-1000 for Qwen2-VL), "
        "never ground-truth boxes to choose a coordinate scale.",
        "",
        "| Condition | Epoch | GUI dev strict | GUI test strict | GUI dev native | "
        "GUI test native | MMLU | Lost | Gained | Forget rate |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in summaries:
        forget = row["forget_rate"]
        values = [
            row["condition"],
            str(row["epoch"]),
            *(
                f"{row[key]:.4f}"
                for key in (
                    "gui_dev_accuracy",
                    "gui_test_accuracy",
                    "gui_dev_native_grounding_accuracy",
                    "gui_test_native_grounding_accuracy",
                    "retention_accuracy",
                )
            ),
            str(row["lost"]),
            str(row["gained"]),
            "n/a" if forget is None else f"{forget:.4f}",
        ]
        lines.append("| " + " | ".join(values) + " |")
    (output / "REPORT.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"evaluations": len(summaries), "report": str(output / "REPORT.md")}
