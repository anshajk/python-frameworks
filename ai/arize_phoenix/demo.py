"""Deterministic CLI for offline console checks and seeding Arize Phoenix 22.1.0."""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from typing import Any, Literal

from httpx import HTTPStatusError
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from phoenix.client import Client
from phoenix.client.experiments import run_experiment
from phoenix.client.types import PromptVersion
from phoenix.otel import register

from workflow import (
    DATASET_CASES,
    MODEL_NAME,
    PROMPT_V1,
    PROMPT_V2,
    exact_doc_match,
    grounded_sla_claim,
    run_helpdesk_turn,
    validate_endpoint,
    within_budget,
)

DEFAULT_ENDPOINT = "http://127.0.0.1:6006"
DEFAULT_PROJECT = "helpdesk-phoenix-demo"
RESERVED_PROJECT = "default"
PROMPT_NAME = "helpdesk-sla-assistant"
DATASET_NAME = "helpdesk-sla-eval"
EXPERIMENT_V1_NAME = "v1-baseline-prompt"
EXPERIMENT_V2_NAME = "v2-grounded-prompt"


@dataclass(frozen=True)
class SeedTurnSpec:
    session_id: str
    variant: Literal["v1", "v2"]
    question: str
    grounded_label: str
    grounded_score: float
    grounded_explanation: str
    citation_label: str
    citation_score: float
    citation_explanation: str


SEED_CONVERSATIONS: tuple[SeedTurnSpec, ...] = (
    # Session 1: 3-turn conversation showing v1 hallucination followed by v2 recovery.
    SeedTurnSpec(
        session_id="session-acme-402",
        variant="v1",
        question=(
            "Our Net-30 monthly invoice was delayed during a billing portal issue; "
            "can we claim an SLA credit on payment?"
        ),
        grounded_label="hallucinated_sla",
        grounded_score=0.0,
        grounded_explanation=(
            "Prompt v1 fabricated a 99.99% uptime / 30-day credit guarantee when "
            "retrieval returned tangential billing runbook doc-billing-general."
        ),
        citation_label="citation_mismatch",
        citation_score=0.0,
        citation_explanation=(
            "Cited [doc-sla-unverified] instead of retrieved [doc-billing-general] "
            "and introduced unverified numeric SLA claims."
        ),
    ),
    SeedTurnSpec(
        session_id="session-acme-402",
        variant="v2",
        question=(
            "Can you re-check the actual billing runbook for Net-30 invoice delays "
            "instead of guessing an SLA credit?"
        ),
        grounded_label="verified_citation",
        grounded_score=1.0,
        grounded_explanation=(
            "Prompt v2 cited doc-billing-general accurately and explicitly stated "
            "that no SLA credit can be verified from the billing runbook."
        ),
        citation_label="citation_verified",
        citation_score=1.0,
        citation_explanation=(
            "Cited [doc-billing-general] matching retrieved runbook with zero "
            "ungrounded numeric SLA claims."
        ),
    ),
    SeedTurnSpec(
        session_id="session-acme-402",
        variant="v2",
        question=(
            "Separate from billing, what uptime SLA and service credit apply to "
            "our Standard tier plan?"
        ),
        grounded_label="verified_citation",
        grounded_score=1.0,
        grounded_explanation=(
            "Grounded Standard tier 99.9% monthly uptime and 10% service credit "
            "directly in doc-sla-credits."
        ),
        citation_label="citation_verified",
        citation_score=1.0,
        citation_explanation=(
            "Cited [doc-sla-credits] and matched approved numeric SLA terms."
        ),
    ),
    # Session 2: 2-turn conversation on v2 covering Enterprise single-region + unlisted tier refusal.
    SeedTurnSpec(
        session_id="session-globex-119",
        variant="v2",
        question=(
            "What service credit do Enterprise single-region customers receive "
            "if monthly uptime drops below SLA?"
        ),
        grounded_label="verified_citation",
        grounded_score=1.0,
        grounded_explanation=(
            "Accurately cited Enterprise single-region 99.95% monthly uptime and "
            "25% service credit from doc-sla-credits."
        ),
        citation_label="citation_verified",
        citation_score=1.0,
        citation_explanation=(
            "Cited [doc-sla-credits] with verified Enterprise single-region terms."
        ),
    ),
    SeedTurnSpec(
        session_id="session-globex-119",
        variant="v2",
        question=(
            "We also have a GovCloud Dedicated workspace — does that custom tier "
            "include an uptime SLA guarantee and service credit?"
        ),
        grounded_label="verified_citation",
        grounded_score=1.0,
        grounded_explanation=(
            "Correctly abstained on unlisted GovCloud Dedicated tier while citing "
            "doc-sla-credits."
        ),
        citation_label="citation_verified",
        citation_score=1.0,
        citation_explanation=(
            "Cited [doc-sla-credits] without fabricating unlisted tier guarantees."
        ),
    ),
    # Session 3: 2-turn incident escalation conversation (Sev-1 -> Sev-2).
    SeedTurnSpec(
        session_id="session-initech-088",
        variant="v2",
        question=(
            "We have a Sev-1 production outage right now — how quickly does on-call "
            "respond and how often are status updates posted?"
        ),
        grounded_label="verified_citation",
        grounded_score=1.0,
        grounded_explanation=(
            "Grounded Sev-1 15-minute page and 30-minute status update cadence "
            "in doc-incident-escalation."
        ),
        citation_label="citation_verified",
        citation_score=1.0,
        citation_explanation=(
            "Cited [doc-incident-escalation] with verified Sev-1 targets."
        ),
    ),
    SeedTurnSpec(
        session_id="session-initech-088",
        variant="v2",
        question=(
            "Once mitigated to a Sev-2 degraded-performance ticket, what is the "
            "initial response target?"
        ),
        grounded_label="verified_citation",
        grounded_score=1.0,
        grounded_explanation=(
            "Grounded Sev-2 2-hour initial response target in doc-incident-escalation."
        ),
        citation_label="citation_verified",
        citation_score=1.0,
        citation_explanation=(
            "Cited [doc-incident-escalation] with verified Sev-2 2-hour target."
        ),
    ),
)


def validate_project_name(project_name: str) -> str:
    if not isinstance(project_name, str) or not project_name.strip():
        raise ValueError("project_name must be a non-empty string")
    cleaned = project_name.strip()
    if cleaned.lower() == RESERVED_PROJECT:
        raise ValueError(
            f"Project {RESERVED_PROJECT!r} is reserved so demo seeding stays isolated from existing traces"
        )
    return cleaned


def normalize_base_url(endpoint: str) -> str:
    validate_endpoint(endpoint)
    cleaned = endpoint.rstrip("/")
    if cleaned.endswith("/v1/traces"):
        cleaned = cleaned[: -len("/v1/traces")]
    return cleaned


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Run the deterministic helpdesk workflow offline (--mode console) "
            "or seed traces, prompts, datasets, and experiments into Phoenix (--mode seed)."
        )
    )
    parser.add_argument(
        "--mode",
        choices=("console", "seed"),
        default="console",
        help="Execution mode: 'console' runs 100%% offline; 'seed' populates Phoenix.",
    )
    parser.add_argument(
        "--endpoint",
        default=DEFAULT_ENDPOINT,
        help=f"Phoenix HTTP base URL (default: {DEFAULT_ENDPOINT}).",
    )
    parser.add_argument(
        "--project",
        default=DEFAULT_PROJECT,
        help=f"Phoenix project name for trace export (default: {DEFAULT_PROJECT}).",
    )
    parser.add_argument(
        "--rerun-experiments",
        action="store_true",
        default=False,
        help="Run fresh dataset experiments even if completed runs already exist.",
    )
    parser.add_argument(
        "--reseed-traces",
        action="store_true",
        default=False,
        help="Emit conversation traces again even if the target project already has spans.",
    )
    return parser


def run_console_mode(*, project_name: str = DEFAULT_PROJECT) -> dict[str, Any]:
    validated_project = validate_project_name(project_name)
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("arize-phoenix-console")

    try:
        sessions: dict[str, list[dict[str, Any]]] = {}
        for spec in SEED_CONVERSATIONS:
            turn = run_helpdesk_turn(
                tracer,
                spec.question,
                session_id=spec.session_id,
                variant=spec.variant,
            )
            sessions.setdefault(spec.session_id, []).append(
                {
                    "variant": spec.variant,
                    "trace_id": turn.trace_id,
                    "root_span_id": turn.root_span_id,
                    "retrieved_doc_id": turn.retrieved_doc_id,
                    "cited_doc_id": turn.cited_doc_id,
                    "guardrail_passed": turn.guardrail_passed,
                    "answer": turn.answer,
                }
            )

        eval_summary: dict[str, dict[str, Any]] = {}
        for variant in ("v1", "v2"):
            scored = [
                (
                    case,
                    run_helpdesk_turn(
                        tracer,
                        case["input"]["question"],
                        session_id=case["input"]["session_id"],
                        variant=variant,
                    ),
                )
                for case in DATASET_CASES
            ]
            eval_summary[variant] = {
                "cases": len(scored),
                "exact_doc_match": round(
                    sum(exact_doc_match(r, c["expected"]) for c, r in scored)
                    / len(scored),
                    3,
                ),
                "grounded_sla_claim": round(
                    sum(grounded_sla_claim(r, c["expected"]) for c, r in scored)
                    / len(scored),
                    3,
                ),
                "within_budget": round(
                    sum(within_budget(r) for _, r in scored) / len(scored),
                    3,
                ),
            }

        provider.force_flush()
        total_spans = len(exporter.get_finished_spans())
    finally:
        provider.shutdown()

    return {
        "mode": "console",
        "project_name": validated_project,
        "session_trace_count": len(SEED_CONVERSATIONS),
        "total_spans_recorded": total_spans,
        "sessions": sessions,
        "eval_summary": eval_summary,
    }


def get_or_create_dataset(
    client: Any,
    *,
    name: str = DATASET_NAME,
) -> tuple[Any, bool]:
    try:
        existing = client.datasets.get_dataset(dataset=name)
        return existing, False
    except ValueError:
        pass
    except HTTPStatusError as exc:
        if exc.response.status_code != 404:
            raise

    created = client.datasets.create_dataset(
        name=name,
        inputs=[case["input"] for case in DATASET_CASES],
        outputs=[case["expected"] for case in DATASET_CASES],
        metadata=[{"case_id": case["id"]} for case in DATASET_CASES],
        dataset_description=(
            "Deterministic 8-case helpdesk SLA, incident escalation, and billing "
            "evaluation suite comparing v1 baseline vs v2 grounded prompts."
        ),
    )
    return created, True


def _get_existing_spans(client: Any, project_name: str) -> list[Any]:
    try:
        return list(client.spans.get_spans(project_identifier=project_name, limit=50))
    except ValueError:
        return []
    except HTTPStatusError as exc:
        if exc.response.status_code == 404:
            return []
        raise


def seed_traces_and_annotations(
    client: Any,
    tracer_provider: Any,
    *,
    project_name: str,
    reseed_traces: bool = False,
) -> dict[str, Any]:
    existing_spans = _get_existing_spans(client, project_name)
    if existing_spans and not reseed_traces:
        return {
            "seeded": False,
            "existing_span_count": len(existing_spans),
            "sessions": sorted({spec.session_id for spec in SEED_CONVERSATIONS}),
            "trace_ids": [],
            "root_span_ids": [],
            "annotations_added": 0,
        }

    tracer = tracer_provider.get_tracer("arize-phoenix-helpdesk")
    executed_turns: list[tuple[SeedTurnSpec, Any]] = []
    for spec in SEED_CONVERSATIONS:
        turn_result = run_helpdesk_turn(
            tracer,
            spec.question,
            session_id=spec.session_id,
            variant=spec.variant,
        )
        executed_turns.append((spec, turn_result))

    # Flush all finished spans to Phoenix before posting span annotations by span_id.
    tracer_provider.force_flush()

    annotations_added = 0
    for spec, turn_result in executed_turns:
        client.spans.add_span_annotation(
            span_id=turn_result.root_span_id,
            annotation_name="groundedness_review",
            annotator_kind="HUMAN",
            label=spec.grounded_label,
            score=spec.grounded_score,
            explanation=spec.grounded_explanation,
            metadata={"session_id": spec.session_id, "variant": spec.variant},
            sync=True,
        )
        client.spans.add_span_annotation(
            span_id=turn_result.root_span_id,
            annotation_name="citation_check",
            annotator_kind="CODE",
            label=spec.citation_label,
            score=spec.citation_score,
            explanation=spec.citation_explanation,
            metadata={
                "cited_doc_id": turn_result.cited_doc_id,
                "retrieved_doc_id": turn_result.retrieved_doc_id,
            },
            sync=True,
        )
        annotations_added += 2

    return {
        "seeded": True,
        "existing_span_count": len(existing_spans),
        "sessions": sorted({spec.session_id for spec in SEED_CONVERSATIONS}),
        "trace_ids": [turn.trace_id for _, turn in executed_turns],
        "root_span_ids": [turn.root_span_id for _, turn in executed_turns],
        "annotations_added": annotations_added,
    }


_PROMPT_USER_TEMPLATE = (
    "Customer question: {{question}}\n"
    "Retrieved runbook [{{doc_id}}]: {{doc_content}}\n"
    "Verified tier lookup: {{tier_lookup}}"
)
_PROMPT_DESCRIPTION = (
    "Customer support SLA & incident assistant prompt comparing ungrounded "
    "v1 baseline against v2 strict runbook citation gating."
)
_PROMPT_METADATA = {"domain": "helpdesk-sla", "companion": "arize_phoenix"}


def _get_tagged_prompt(client: Any, *, name: str, tag: str) -> Any | None:
    try:
        return client.prompts.get(prompt_identifier=name, tag=tag)
    except ValueError:
        return None
    except HTTPStatusError as exc:
        if exc.response.status_code == 404:
            return None
        raise


def _create_tagged_prompt_version(
    client: Any,
    *,
    name: str,
    tag: Literal["v1", "v2"],
    system_prompt: str,
    version_description: str,
    tag_description: str,
) -> Any:
    created_version = client.prompts.create(
        name=name,
        prompt_description=_PROMPT_DESCRIPTION,
        prompt_metadata=dict(_PROMPT_METADATA),
        version=PromptVersion(
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": _PROMPT_USER_TEMPLATE},
            ],
            model_name=MODEL_NAME,
            model_provider="OPENAI",
            template_format="MUSTACHE",
            description=version_description,
            metadata={"variant": tag},
        ),
    )
    if created_version.id:
        client.prompts.tags.create(
            prompt_version_id=created_version.id,
            name=tag,
            description=tag_description,
        )
    return created_version


def seed_prompts(client: Any, *, name: str = PROMPT_NAME) -> dict[str, Any]:
    existing_v1 = _get_tagged_prompt(client, name=name, tag="v1")
    existing_v2 = _get_tagged_prompt(client, name=name, tag="v2")

    created = False
    if existing_v1 is None:
        existing_v1 = _create_tagged_prompt_version(
            client,
            name=name,
            tag="v1",
            system_prompt=PROMPT_V1,
            version_description=(
                "v1 baseline prompt — confident tone without retrieved-document "
                "citation gating or abstention on unverified tiers."
            ),
            tag_description="Baseline prompt susceptible to ungrounded SLA credit claims",
        )
        created = True

    if existing_v2 is None:
        existing_v2 = _create_tagged_prompt_version(
            client,
            name=name,
            tag="v2",
            system_prompt=PROMPT_V2,
            version_description=(
                "v2 grounded prompt — cites only the retrieved runbook ID and "
                "explicitly refuses unverified SLA credit claims."
            ),
            tag_description="Grounded prompt enforcing retrieved runbook citations",
        )
        created = True

    return {
        "name": name,
        "created": created,
        "v1_version_id": existing_v1.id,
        "v2_version_id": existing_v2.id,
    }


def _find_completed_experiment(
    existing_experiments: list[dict[str, Any]],
    experiment_name: str,
    expected_runs: int,
) -> dict[str, Any] | None:
    for exp in existing_experiments:
        meta = exp.get("metadata") or {}
        name_matches = (
            meta.get("experiment_key") == experiment_name
            or exp.get("name") == experiment_name
            or str(exp.get("name", "")).startswith(experiment_name)
        )
        if name_matches and int(exp.get("successful_run_count") or 0) >= expected_runs:
            return exp
    return None


def seed_experiments(
    client: Any,
    tracer_provider: Any,
    *,
    dataset: Any,
    rerun_experiments: bool = False,
) -> list[dict[str, Any]]:
    existing_experiments = (
        list(client.experiments.list(dataset_id=dataset.id))
        if not rerun_experiments
        else []
    )
    tracer = tracer_provider.get_tracer("arize-phoenix-experiments")
    evaluators = {
        "exact_doc_match": exact_doc_match,
        "grounded_sla_claim": grounded_sla_claim,
        "within_budget": within_budget,
    }

    specs: tuple[tuple[Literal["v1", "v2"], str, str], ...] = (
        (
            "v1",
            EXPERIMENT_V1_NAME,
            "Prompt v1 baseline: over-promises 99.99% / 30-day SLA credits on unverified queries.",
        ),
        (
            "v2",
            EXPERIMENT_V2_NAME,
            "Prompt v2 grounded: cites retrieved runbook IDs and abstains on unverified tiers.",
        ),
    )

    results: list[dict[str, Any]] = []
    for variant, exp_name, exp_desc in specs:
        matched = _find_completed_experiment(
            existing_experiments, exp_name, len(DATASET_CASES)
        )
        if matched is not None and not rerun_experiments:
            results.append(
                {
                    "name": exp_name,
                    "variant": variant,
                    "experiment_id": matched["id"],
                    "project_name": matched.get("project_name"),
                    "task_runs": int(matched.get("successful_run_count") or 0),
                    "created": False,
                }
            )
            continue

        def make_task(selected_variant: Literal["v1", "v2"]):
            def _task(input: dict[str, Any]) -> dict[str, Any]:
                turn = run_helpdesk_turn(
                    tracer,
                    input["question"],
                    session_id=input["session_id"],
                    variant=selected_variant,
                )
                return turn.to_dict()

            _task.__name__ = f"helpdesk_task_{selected_variant}"
            return _task

        ran = run_experiment(
            client=client,
            dataset=dataset,
            task=make_task(variant),
            evaluators=evaluators,
            experiment_name=exp_name,
            experiment_description=exp_desc,
            experiment_metadata={"variant": variant, "experiment_key": exp_name},
            print_summary=False,
        )
        tracer_provider.force_flush()
        results.append(
            {
                "name": exp_name,
                "variant": variant,
                "experiment_id": ran["experiment_id"],
                "project_name": ran.get("project_name"),
                "task_runs": len(ran.get("task_runs", [])),
                "created": True,
            }
        )

    return results


def run_seed_mode(
    *,
    endpoint: str = DEFAULT_ENDPOINT,
    project_name: str = DEFAULT_PROJECT,
    rerun_experiments: bool = False,
    reseed_traces: bool = False,
) -> dict[str, Any]:
    validated_project = validate_project_name(project_name)
    base_url = normalize_base_url(endpoint)
    traces_endpoint = f"{base_url}/v1/traces"

    tracer_provider = register(
        project_name=validated_project,
        endpoint=traces_endpoint,
        set_global_tracer_provider=False,
        verbose=False,
    )
    client = Client(base_url=base_url)

    try:
        traces_info = seed_traces_and_annotations(
            client,
            tracer_provider,
            project_name=validated_project,
            reseed_traces=reseed_traces,
        )
        prompt_info = seed_prompts(client, name=PROMPT_NAME)
        dataset, dataset_created = get_or_create_dataset(client, name=DATASET_NAME)
        experiments_info = seed_experiments(
            client,
            tracer_provider,
            dataset=dataset,
            rerun_experiments=rerun_experiments,
        )
        project_record = client.projects.get(project_name=validated_project)
    finally:
        tracer_provider.shutdown()

    return {
        "mode": "seed",
        "endpoint": base_url,
        "project_name": validated_project,
        "project_id": project_record["id"],
        "traces": traces_info,
        "prompt": prompt_info,
        "dataset": {
            "id": dataset.id,
            "name": dataset.name,
            "version_id": dataset.version_id,
            "example_count": len(DATASET_CASES),
            "created": dataset_created,
        },
        "experiments": experiments_info,
    }


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    validate_project_name(args.project)

    if args.mode == "console":
        summary = run_console_mode(project_name=args.project)
    else:
        summary = run_seed_mode(
            endpoint=args.endpoint,
            project_name=args.project,
            rerun_experiments=args.rerun_experiments,
            reseed_traces=args.reseed_traces,
        )

    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
