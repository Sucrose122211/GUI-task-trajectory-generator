"""Public command-line entry point. Host generation uses only the standard library."""

import argparse
import json
import sys
from pathlib import Path

from .bundles import bundle_data, bundle_run
from .campaign import create_campaign
from .data import prepare, relocate, select_pilot
from .fetch import fetch_screenspot
from .io import load_manifest, read_json, write_json, write_jsonl
from .operations import merge, shard
from .providers import REASONING_EFFORTS, ProviderError, doctor
from .review import export, report_summary, review
from .runner import generate


def parser():
    root = argparse.ArgumentParser(prog="gui-trajectory")
    sub = root.add_subparsers(dest="command", required=True)
    sub.add_parser("help")
    fetch = sub.add_parser("fetch-screenspot", help="Download the official dataset (about 1.3 GB)")
    fetch.add_argument("--output", type=Path, required=True)
    fetch.add_argument("--revision", default="main")
    pro = sub.add_parser("fetch-screenspot-pro", help="Fetch a balanced official evaluation sample")
    pro.add_argument("--output", type=Path, required=True)
    pro_scope = pro.add_mutually_exclusive_group()
    pro_scope.add_argument("--count", type=int, default=6)
    pro_scope.add_argument("--all", action="store_true", dest="all_records")
    pro.add_argument("--seed", type=int, default=42)
    pro.add_argument("--revision", default="210e78d3844251110bff86c95835ebd37a6930fa")
    pro_setup = sub.add_parser("screenspot-pro-setup", help="Prepare full evaluation team campaign")
    pro_setup.add_argument("--output", type=Path, default=Path("data/screenspot-pro"))
    ground = sub.add_parser("fetch-groundcua", help="Fetch a small official GroundCUA sample")
    ground.add_argument("--output", type=Path, required=True)
    ground.add_argument("--count", type=int, default=8)
    ground.add_argument(
        "--categories",
        nargs="+",
        choices=(
            "direct_text",
            "direct_icon",
            "functional",
            "direct_general_templates",
            "direct_miscellaneous",
            "direct_description",
            "functional_extra",
            "spatial",
        ),
        help="Instruction categories (default: all eight supported categories)",
    )
    ground.add_argument("--seed", type=int, default=42)
    ground.add_argument("--revision", default="5d6845b0116029d46ec762e734701c5b8ce207c3")
    ground_setup = sub.add_parser(
        "groundcua-setup", help="Prepare this branch's full campaign without images"
    )
    ground_setup.add_argument("--output", type=Path, default=Path("data/groundcua-team20-v1"))
    ground_setup.add_argument("--cache", type=Path, default=Path("data/groundcua-source"))
    ground_setup.add_argument(
        "--campaign", type=Path, default=Path("configs/groundcua-team20-campaign.json")
    )
    partition = sub.add_parser(
        "groundcua-partition", help="Partition all eight instruction types without images"
    )
    partition.add_argument("--archive", type=Path, required=True)
    partition.add_argument("--image-index", type=Path, required=True)
    partition.add_argument("--output", type=Path, required=True)
    partition.add_argument("--batch-count", type=int, default=20)
    partition.add_argument("--seed", type=int, default=42)
    for name, help_text in (
        ("groundcua-batch", "Download and prepare only one GroundCUA batch; no inference"),
        ("groundcua-bundle", "Package one batch's metadata for delivery; images downloaded later"),
    ):
        batch = sub.add_parser(name, help=help_text)
        batch.add_argument("--plan", type=Path, required=True)
        batch.add_argument("--batch", required=True, help="Four-digit batch id, e.g. 0000")
        batch.add_argument("--output", type=Path, required=True)
    prep = sub.add_parser("prepare", help="Convert source annotations into a common manifest")
    prep.add_argument("--adapter", choices=("screenspot_v2", "os_atlas", "mapped"), required=True)
    prep.add_argument("--annotations", type=Path, required=True)
    prep.add_argument("--image-root", type=Path, required=True)
    prep.add_argument("--dataset", required=True)
    revision = prep.add_mutually_exclusive_group(required=True)
    revision.add_argument("--revision")
    revision.add_argument("--source-info", type=Path)
    prep.add_argument("--role", choices=("pilot_dev", "train", "validation", "test"), required=True)
    prep.add_argument("--mapping", type=Path)
    prep.add_argument("--output", type=Path, required=True)
    pilot = sub.add_parser("pilot", help="Select deterministic, balanced distinct screens")
    pilot.add_argument("--manifest", type=Path, required=True)
    pilot.add_argument("--count", type=int, default=30)
    pilot.add_argument("--seed", type=int, default=42)
    pilot.add_argument("--output", type=Path, required=True)
    doc = sub.add_parser("doctor", help="Check subscription login without inference")
    doc.add_argument("--provider", choices=("codex", "claude", "both"), default="both")
    gen = sub.add_parser("generate", help="Run a subscription teacher on the host")
    gen.add_argument("--manifest", type=Path, required=True)
    gen.add_argument("--provider", choices=("codex", "claude"), required=True)
    gen.add_argument("--model", help="Optional model override; otherwise use CLI default")
    gen.add_argument(
        "--reasoning-effort",
        choices=REASONING_EFFORTS,
        help="Explicit Codex reasoning effort, recorded with each result",
    )
    gen.add_argument("--output", type=Path, required=True)
    gen.add_argument("--limit", type=int)
    gen.add_argument("--timeout", type=int, default=300)
    gen.add_argument("--retries", type=int, default=1)
    gen.add_argument("--dry-run", action="store_true")
    rev = sub.add_parser("review", help="Create local HTML review and an editable scores CSV")
    rev.add_argument("--run", type=Path, required=True)
    rev.add_argument("--output", type=Path, required=True)
    exp = sub.add_parser("export", help="Export only manually accepted, valid demonstrations")
    exp.add_argument("--run", type=Path, required=True)
    exp.add_argument("--scores", type=Path, required=True)
    exp.add_argument("--output", type=Path, required=True)
    exp.add_argument("--allow-pilot", action="store_true")
    sha = sub.add_parser("shard", help="Assign whole screen groups to workers")
    sha.add_argument("--manifest", type=Path, required=True)
    sha.add_argument("--count", type=int, required=True)
    sha.add_argument("--output", type=Path, required=True)
    mer = sub.add_parser("merge", help="Merge runs while rejecting conflicting job results")
    mer.add_argument("--runs", type=Path, nargs="+", required=True)
    mer.add_argument("--output", type=Path, required=True)
    summary = sub.add_parser("summary")
    summary.add_argument("--run", type=Path, required=True)
    data_bundle = sub.add_parser("bundle-data", help="Pack a manifest with its original images")
    data_bundle.add_argument("--manifest", type=Path, required=True)
    data_bundle.add_argument("--output", type=Path, required=True)
    run_bundle = sub.add_parser("bundle-run", help="Pack portable results for team submission")
    run_bundle.add_argument("--run", type=Path, required=True)
    run_bundle.add_argument("--output", type=Path, required=True)
    sft = sub.add_parser(
        "build-sft", help="Combine result ZIPs into a portable synthetic SFT dataset"
    )
    sft.add_argument("--archives", type=Path, nargs="+", required=True)
    sft.add_argument("--output", type=Path, required=True)
    sft.add_argument("--allow-pilot-training", action="store_true", required=True)
    pilot_prep = sub.add_parser(
        "pilot-prepare", help="Freeze the three-condition SFT pilot protocol"
    )
    pilot_prep.add_argument("--dataset", type=Path, required=True)
    pilot_prep.add_argument("--output", type=Path, required=True)
    pilot_prep.add_argument("--seed", type=int, default=42)
    pilot_prep.add_argument("--train-limit", type=int)
    pilot_prep.add_argument("--dev-limit", type=int)
    pilot_prep.add_argument("--test-limit", type=int)
    pilot_prep.add_argument("--max-pixels", type=int, default=1024 * 1024)
    pilot_prep.add_argument("--retention-count", type=int, default=128)
    pilot_run = sub.add_parser(
        "pilot-run", help="Run frozen-base sampling, LoRA SFT and evaluations"
    )
    pilot_run.add_argument("--output", type=Path, required=True)
    pilot_run.add_argument(
        "--stage", choices=("all", "base", "projection", "expert", "projected-train"), default="all"
    )
    pilot_run.add_argument("--preflight-only", action="store_true")
    pilot_run.add_argument("--projection-limit", type=int)
    pilot_report = sub.add_parser("pilot-report", help="Summarize completed pilot evaluations")
    pilot_report.add_argument("--output", type=Path, required=True)
    full_prep = sub.add_parser(
        "pilot-full-prepare", help="Freeze a separate 2B all-parameter protocol"
    )
    full_prep.add_argument("--source", type=Path, required=True)
    full_prep.add_argument("--output", type=Path, required=True)
    full_probe = sub.add_parser(
        "pilot-full-probe", help="Test worst-case all-parameter update memory"
    )
    full_probe.add_argument("--output", type=Path, required=True)
    full_probe.add_argument("--samples", type=int, default=2)
    full_probe.add_argument("--steps", type=int, default=2)
    full_run = sub.add_parser(
        "pilot-full-run", help="Run the separately gated 2B full-SFT experiment"
    )
    full_run.add_argument("--output", type=Path, required=True)
    full_run.add_argument(
        "--stage", choices=("all", "base", "projection", "expert", "projected-train"), default="all"
    )
    full_run.add_argument("--preflight-only", action="store_true")
    full_run.add_argument("--projection-limit", type=int)
    campaign = sub.add_parser("campaign", help="Create a seeded, portable work catalog")
    campaign.add_argument("--manifest", type=Path, required=True)
    campaign.add_argument("--name", required=True)
    campaign.add_argument("--seed", type=int, default=42)
    partition = campaign.add_mutually_exclusive_group()
    partition.add_argument("--batch-size", type=int, default=30)
    partition.add_argument(
        "--batch-count", type=int, help="Exact number of balanced, nonempty batches"
    )
    campaign.add_argument(
        "--providers", nargs="+", choices=("codex", "claude"), default=["codex", "claude"]
    )
    campaign.add_argument("--output", type=Path, required=True)
    campaign.add_argument("--model", help="Fixed Codex model for all campaign workers")
    campaign.add_argument("--reasoning-effort", choices=REASONING_EFFORTS)
    return root


def dispatch(args):
    if args.command == "campaign":
        return create_campaign(
            args.manifest,
            args.output,
            args.name,
            args.seed,
            args.batch_size,
            args.providers,
            batch_count=args.batch_count,
            model=args.model,
            reasoning_effort=args.reasoning_effort,
        )
    if args.command == "fetch-screenspot":
        return fetch_screenspot(args.output, args.revision)
    if args.command == "fetch-screenspot-pro":
        from .screenspot_pro import fetch_screenspot_pro

        source = fetch_screenspot_pro(
            args.output, args.count, args.seed, args.revision, args.all_records
        )
        if args.all_records:
            return {
                **{k: source[k] for k in ("dataset", "revision", "count", "role", "scope")},
                "source": str(args.output / "source.json"),
            }
        return source
    if args.command == "screenspot-pro-setup":
        from .screenspot_pro import setup_screenspot_pro

        profile = read_json("configs/screenspot-pro-team20.json")
        return setup_screenspot_pro(args.output, profile["fingerprint"])
    if args.command == "fetch-groundcua":
        from .groundcua import fetch_groundcua

        return fetch_groundcua(args.output, args.count, args.seed, args.revision, args.categories)
    if args.command == "groundcua-partition":
        from .groundcua_distribution import partition_groundcua

        return partition_groundcua(
            args.archive, args.image_index, args.output, args.batch_count, args.seed
        )
    if args.command == "groundcua-setup":
        from .groundcua_distribution import setup_groundcua

        catalog = read_json(args.campaign)
        result = setup_groundcua(args.output, args.cache, catalog["plan_fingerprint"])
        from .campaign import load_campaign

        load_campaign(args.campaign, args.output / "plan.json")
        return result
    if args.command in ("groundcua-batch", "groundcua-bundle"):
        from .groundcua_distribution import bundle_groundcua_batch, prepare_groundcua_batch

        operation = (
            prepare_groundcua_batch if args.command == "groundcua-batch" else bundle_groundcua_batch
        )
        return operation(args.plan, args.batch, args.output)
    if args.command == "prepare":
        if args.adapter == "mapped" and not args.mapping:
            raise ValueError("mapped adapter requires --mapping")
        revision = args.revision
        if args.source_info:
            source = read_json(args.source_info)
            if source["dataset"] != args.dataset:
                raise ValueError("source-info dataset does not match --dataset")
            revision = source["revision"]
        return prepare(
            args.annotations,
            args.image_root,
            args.output,
            args.adapter,
            args.dataset,
            revision,
            args.role,
            read_json(args.mapping) if args.mapping else None,
        )
    if args.command == "pilot":
        rows, counts = select_pilot(load_manifest(args.manifest), args.count, args.seed)
        if any(row["role"] != "pilot_dev" for row in rows):
            raise ValueError("pilot requires a pilot_dev manifest")
        write_jsonl(args.output, relocate(rows, args.manifest, args.output))
        result = {"count": len(rows), "seed": args.seed, "strata": counts}
        write_json(args.output.with_suffix(".selection.json"), result)
        return result
    if args.command == "doctor":
        providers = ("codex", "claude") if args.provider == "both" else (args.provider,)
        statuses = [doctor(provider) for provider in providers]
        return {"ready": all(s["ready"] for s in statuses), "teachers": statuses}
    if args.command == "generate":
        return generate(
            args.manifest,
            args.provider,
            args.model,
            args.output,
            limit=args.limit,
            timeout=args.timeout,
            retries=args.retries,
            dry_run=args.dry_run,
            reasoning_effort=args.reasoning_effort,
        )
    if args.command == "review":
        return review(args.run, args.output)
    if args.command == "export":
        return export(args.run, args.scores, args.output, args.allow_pilot)
    if args.command == "shard":
        return shard(args.manifest, args.output, args.count)
    if args.command == "merge":
        return merge(args.runs, args.output)
    if args.command == "summary":
        return report_summary(args.run)
    if args.command == "bundle-data":
        return bundle_data(args.manifest, args.output)
    if args.command == "bundle-run":
        return bundle_run(args.run, args.output)
    if args.command == "build-sft":
        from .training_dataset import build_training_dataset

        return build_training_dataset(args.archives, args.output)
    if args.command == "pilot-prepare":
        from .pilot import prepare as prepare_pilot

        return prepare_pilot(
            args.dataset,
            args.output,
            args.seed,
            args.train_limit,
            args.dev_limit,
            args.test_limit,
            args.max_pixels,
            args.retention_count,
        )
    if args.command == "pilot-report":
        from .pilot import report

        return report(args.output)
    if args.command == "pilot-run":
        from .pilot_runtime import run

        return run(args.output, args.stage, args.preflight_only, args.projection_limit)
    if args.command == "pilot-full-prepare":
        from .pilot_full import prepare as prepare_full

        return prepare_full(args.source, args.output)
    if args.command == "pilot-full-probe":
        from .pilot_full import probe

        return probe(args.output, args.samples, args.steps)
    if args.command == "pilot-full-run":
        from .pilot_full import run as run_full

        return run_full(args.output, args.stage, args.preflight_only, args.projection_limit)
    return None


def main():
    root = parser()
    args = root.parse_args()
    if args.command == "help":
        root.print_help()
        return
    try:
        result = dispatch(args)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        if isinstance(result, dict) and (
            result.get("halted") or result.get("ready") is False or result.get("failed", 0)
        ):
            sys.exit(2)
    except (ValueError, OSError, ProviderError, KeyError) as exc:
        # CLI errors are generated locally; subprocess stdout/auth payloads are never printed.
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(2)
