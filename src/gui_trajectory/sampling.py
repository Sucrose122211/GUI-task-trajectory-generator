"""Versioned prompt diversity for subscription CLIs without sampling controls."""

from .io import digest

VIEWS = (
    ("region-first", "Start from the relevant screen region, then identify the target."),
    ("appearance-first", "Start from the visible target label or icon and its appearance."),
    (
        "relation-first",
        "Use visible neighboring controls and spatial relationships to locate the target.",
    ),
    (
        "target-first",
        "Identify the intended target first, then give the supporting visual evidence.",
    ),
    (
        "disambiguation",
        "Use visible distinguishing evidence to separate the target from nearby controls.",
    ),
    (
        "concise-evidence",
        "Use the smallest sufficient set of visible observations to identify the target.",
    ),
)
STRENGTHS = {
    "low": "Keep the usual concise observation order; vary wording only where natural.",
    "medium": (
        "Use the assigned evidence focus when supported, varying wording and observation order."
    ),
    "high": (
        "Vary the supported evidence focus, wording, and ordering; "
        "prefer a distinct explanation structure."
    ),
}
DIVERSITY_TEMPLATE = (
    "\nIndependent demonstration variant.\n"
    "Variant identifier: {identifier}\n{strength}\n{focus}"
    "This changes presentation only. Keep the same reference target, English JSON schema, "
    "and screenshot-grounded facts. Do not invent details or actions to force diversity. "
    "If this focus is unsupported, use the clearest supported evidence instead. "
    "Do not mention the variant identifier or these presentation instructions in your output.\n"
)
NONCE_TEMPLATE = (
    "Sample identifier: {identifier}\n"
    "This identifier is for recordkeeping only; do not include it in your answer.\n\n"
)
KEYS = ("trajectories_per_sample", "diversity", "diversity_strength", "generation_seed")


def generation_settings(
    trajectories_per_sample=1,
    diversity="none",
    diversity_strength="medium",
    generation_seed=42,
    temperature=None,
):
    if temperature is not None:
        raise ValueError(
            "temperature is not supported by the subscription CLI adapters; "
            "use --diversity prompted --diversity-strength low|medium|high instead. "
            "Prompt diversity is not decoding temperature."
        )
    if type(trajectories_per_sample) is not int or not 1 <= trajectories_per_sample <= 1000:
        raise ValueError("trajectories_per_sample must be an integer between 1 and 1000")
    if diversity not in ("none", "nonce", "prompted") or diversity_strength not in STRENGTHS:
        raise ValueError("Invalid prompt diversity mode or strength")
    if type(generation_seed) is not int:
        raise ValueError("generation_seed must be an integer")
    if diversity != "prompted" and diversity_strength != "medium":
        raise ValueError("Diversity strength requires --diversity prompted")
    if diversity == "none" and generation_seed != 42:
        raise ValueError("Generation seed requires --diversity nonce or prompted")
    if trajectories_per_sample == 1 and diversity == "none":
        return {}  # Preserve existing cohort fingerprints and index-zero job IDs.
    return {
        "trajectories_per_sample": trajectories_per_sample,
        "diversity": diversity,
        "diversity_strength": diversity_strength,
        "generation_seed": generation_seed,
        "recipe_sha256": (
            digest(["nonce-v1", NONCE_TEMPLATE, "sha256(seed,sample_id,index)[:32]"])
            if diversity == "nonce"
            else digest([VIEWS, STRENGTHS, DIVERSITY_TEMPLATE])
        ),
        "version": 2 if diversity == "none" else 1,
        **({"exact_duplicate_retries": 2} if diversity == "none" else {}),
        "temperature_applied": False,
    }


def generation_kwargs(settings):
    return {k: settings[k] for k in KEYS if k in settings}


def validate_generation(settings):
    if (
        not isinstance(settings, dict)
        or generation_settings(**generation_kwargs(settings)) != settings
    ):
        raise ValueError("Unsupported or changed generation settings")
    return settings


def count(settings):
    return settings.get("trajectories_per_sample", 1)


def variant_prompt(prompt, sample_id, index, settings):
    if settings.get("diversity") == "nonce":
        # Seeded pseudorandom text, not a model RNG seed or a diversity instruction.
        identifier = digest([settings["generation_seed"], sample_id, index])[:32]
        return NONCE_TEMPLATE.format(identifier=identifier) + prompt, "nonce-only"
    if settings.get("diversity") != "prompted":
        return prompt, None
    strength = settings["diversity_strength"]
    offset = int(digest([settings["generation_seed"], sample_id]), 16) % len(VIEWS)
    name, focus = VIEWS[(offset + index) % len(VIEWS)]
    # No previous answers are fed back: every slot is a separate, ephemeral CLI call.
    addition = DIVERSITY_TEMPLATE.format(
        identifier=digest([settings["generation_seed"], sample_id, index])[:16],
        strength=STRENGTHS[strength],
        focus=focus + "\n" if strength != "low" else "",
    )
    return prompt + addition, name if strength != "low" else "wording"


def add_generation_arguments(parser, *, temperature=False):
    parser.add_argument("--trajectories-per-sample", type=int, default=1)
    parser.add_argument("--diversity", choices=("none", "nonce", "prompted"), default="none")
    parser.add_argument("--diversity-strength", choices=tuple(STRENGTHS), default="medium")
    parser.add_argument("--generation-seed", type=int, default=42)
    if temperature:
        parser.add_argument(
            "--temperature", type=float, help="Unsupported for subscription CLIs; fails explicitly"
        )


def trajectory_statistics(saved):
    """Exact normalized response duplicates, scoped to the same original input."""
    groups = {}
    completed = 0
    for result in saved:
        if result.get("state") != "completed":
            continue
        completed += 1
        response = result["response"]
        normalized = response
        if isinstance(response, dict):
            steps = response.get("visual_steps")
            if isinstance(steps, list) and all(isinstance(step, str) for step in steps):
                normalized = {
                    **response,
                    "visual_steps": [" ".join(step.split()) for step in steps],
                }
        signature = digest(normalized)
        groups.setdefault(result["sample_id"], set()).add(signature)
    unique = sum(map(len, groups.values()))
    return {
        "completed_trajectories": completed,
        "unique_trajectories": unique,
        "duplicate_trajectories": completed - unique,
    }


def explanation_key(result):
    """Compare only validated, ordered observation strings, without normalization."""
    if (
        result["state"] == "completed"
        and result["validation"]["valid"]
        and result["response"]["status"] == "ok"
    ):
        return digest([result["sample_id"], result["response"]["visual_steps"]])
    return None
