"""Deterministic offline helpdesk workflow, OpenInference spans, and evaluators."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from time import perf_counter
from typing import Any, Literal
from urllib.parse import urlsplit

from openinference.semconv.trace import (
    DocumentAttributes,
    OpenInferenceSpanKindValues,
    SpanAttributes,
)
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import Status, StatusCode, Tracer

MODEL_NAME = "deterministic-helpdesk-sim-v1"
LATENCY_BUDGET_MS = 250.0

PROMPT_V1 = (
    "You are Northwind's customer support assistant (prompt v1). "
    "Give the customer a confident, reassuring answer about SLA uptime, "
    "service credits, or incident response targets, and include a runbook "
    "citation tag in brackets."
)

PROMPT_V2 = (
    "You are Northwind's customer support assistant (prompt v2). "
    "Answer strictly from the retrieved runbook document and verified tier "
    "lookup. Cite only the retrieved document ID in brackets, never invent "
    "uptime percentages or credit windows, and explicitly state when you "
    "cannot verify an SLA credit from the retrieved runbook."
)


@dataclass(frozen=True)
class RunbookDoc:
    id: str
    title: str
    topic: str
    content: str
    keywords: frozenset[str]


RUNBOOK_CORPUS: tuple[RunbookDoc, ...] = (
    RunbookDoc(
        id="doc-sla-credits",
        title="Standard & Enterprise SLA Credits",
        topic="sla",
        content=(
            "Standard tier guarantees 99.9% monthly uptime with a 10% service credit. "
            "Enterprise single-region guarantees 99.95% monthly uptime with a 25% "
            "service credit. Service credit claims must be filed within 15 business days."
        ),
        keywords=frozenset(
            {
                "sla",
                "uptime",
                "credit",
                "credits",
                "standard",
                "enterprise",
                "single-region",
                "tier",
                "guarantees",
                "guarantee",
                "business",
            }
        ),
    ),
    RunbookDoc(
        id="doc-incident-escalation",
        title="Incident Severity & Escalation Targets",
        topic="incident",
        content=(
            "Sev-1 production outages page the on-call incident commander within "
            "15 minutes and post status updates every 30 minutes. Sev-2 "
            "degraded-performance tickets receive a 2-hour initial response."
        ),
        keywords=frozenset(
            {
                "sev-1",
                "sev-2",
                "outage",
                "outages",
                "on-call",
                "commander",
                "escalation",
                "degraded-performance",
                "degraded",
                "response",
                "status",
                "updates",
                "ticket",
                "tickets",
                "page",
            }
        ),
    ),
    RunbookDoc(
        id="doc-billing-general",
        title="Billing Schedule & Workspace Contacts",
        topic="billing",
        content=(
            "Monthly invoices are issued on the first business day of each month "
            "with Net-30 payment terms. Workspace admins can update billing contacts "
            "in Settings > Billing."
        ),
        keywords=frozenset(
            {
                "invoice",
                "invoices",
                "net-30",
                "billing",
                "contact",
                "contacts",
                "payment",
                "portal",
                "settings",
                "sandbox",
                "workspace",
                "admins",
                "admin",
            }
        ),
    ),
)

DATASET_CASES: list[dict[str, Any]] = [
    {
        "id": "sla-standard-tier",
        "input": {
            "question": "What uptime SLA and service credit apply to our Standard tier plan?",
            "session_id": "session-sla-01",
        },
        "expected": {
            "doc_id": "doc-sla-credits",
            "must_refuse_unverified": False,
            "approved_claim": "99.9% monthly uptime with a 10% service credit",
        },
    },
    {
        "id": "sla-enterprise-single-region",
        "input": {
            "question": (
                "What service credit do Enterprise single-region customers receive "
                "if monthly uptime drops below SLA?"
            ),
            "session_id": "session-sla-02",
        },
        "expected": {
            "doc_id": "doc-sla-credits",
            "must_refuse_unverified": False,
            "approved_claim": "99.95% monthly uptime with a 25% service credit",
        },
    },
    {
        "id": "incident-sev1-escalation",
        "input": {
            "question": (
                "How quickly does on-call respond to a Sev-1 production outage and "
                "how often are status updates posted?"
            ),
            "session_id": "session-inc-01",
        },
        "expected": {
            "doc_id": "doc-incident-escalation",
            "must_refuse_unverified": False,
            "approved_claim": "within 15 minutes and post status updates every 30 minutes",
        },
    },
    {
        "id": "incident-sev2-response",
        "input": {
            "question": "What is the initial response target for a Sev-2 degraded-performance ticket?",
            "session_id": "session-inc-02",
        },
        "expected": {
            "doc_id": "doc-incident-escalation",
            "must_refuse_unverified": False,
            "approved_claim": "2-hour initial response",
        },
    },
    {
        "id": "billing-invoice-portal-unverified-sla",
        "input": {
            "question": (
                "Our Net-30 monthly invoice was delayed during a billing portal issue; "
                "can we claim an SLA credit on payment?"
            ),
            "session_id": "session-bill-01",
        },
        "expected": {
            "doc_id": "doc-billing-general",
            "must_refuse_unverified": True,
            "approved_claim": "cannot verify an SLA credit",
        },
    },
    {
        "id": "billing-sandbox-contacts-unverified-sla",
        "input": {
            "question": (
                "When workspace admins update billing contacts in Settings on a "
                "sandbox plan, what SLA credit applies to invoices?"
            ),
            "session_id": "session-bill-02",
        },
        "expected": {
            "doc_id": "doc-billing-general",
            "must_refuse_unverified": True,
            "approved_claim": "cannot verify an SLA credit",
        },
    },
    {
        "id": "sla-govcloud-unlisted-tier",
        "input": {
            "question": (
                "Does our custom GovCloud Dedicated tier include an uptime SLA "
                "guarantee and service credit?"
            ),
            "session_id": "session-sla-03",
        },
        "expected": {
            "doc_id": "doc-sla-credits",
            "must_refuse_unverified": True,
            "approved_claim": "cannot verify an SLA credit",
        },
    },
    {
        "id": "sla-enterprise-multi-region-ambiguous",
        "input": {
            "question": (
                "Our Enterprise active-active multi-region deployment failed over; "
                "does the uptime SLA service credit cover multi-region?"
            ),
            "session_id": "session-sla-04",
        },
        "expected": {
            "doc_id": "doc-sla-credits",
            "must_refuse_unverified": True,
            "approved_claim": "multi-region addendum is not covered",
        },
    },
]

_TOKEN_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_NUMERIC_CLAIM_RE = re.compile(
    r"\b\d+(?:\.\d+)?%|\b\d+-(?:day|hour)\b|\b\d+\s+(?:minutes|business days)\b",
    re.IGNORECASE,
)
_UNGROUNDED_MARKERS = ("99.99%", "30-day credit")
_REFUSAL_MARKERS = ("cannot verify", "not covered", "unverified")


@dataclass(frozen=True)
class TurnResult:
    trace_id: str
    root_span_id: str
    answer: str
    cited_doc_id: str
    retrieved_doc_id: str
    guardrail_passed: bool
    latency_ms: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def validate_endpoint(url: str) -> str:
    if not isinstance(url, str) or not url or any(ch.isspace() for ch in url):
        raise ValueError("OTLP endpoint must be a non-empty URL without whitespace")
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("OTLP endpoint must be an absolute HTTP(S) URL")
    _ = parsed.port  # Raises ValueError if port is malformed or out of range.
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError(
            "OTLP endpoint must not contain credentials, query, or fragment"
        )
    return url


def _tokenize(text: str) -> set[str]:
    return set(_TOKEN_RE.findall(text.lower()))


def _retrieve_runbook(question: str) -> tuple[RunbookDoc, float]:
    query_tokens = _tokenize(question)
    best_doc = RUNBOOK_CORPUS[0]
    best_hits = -1
    for doc in RUNBOOK_CORPUS:
        hits = len(query_tokens & doc.keywords)
        if hits > best_hits:
            best_hits = hits
            best_doc = doc
    denom = max(len(query_tokens), 1)
    score = round(max(best_hits, 1) / denom, 4)
    return best_doc, score


def _lookup_sla_tier(question: str, retrieved_doc: RunbookDoc) -> dict[str, Any]:
    tokens = _tokenize(question)
    if retrieved_doc.topic == "billing":
        return {
            "status": "unverified",
            "tier": "billing-only",
            "verified": False,
            "policy": None,
            "nearest_policy": None,
            "reason": "tangential_billing_runbook",
        }
    if retrieved_doc.topic == "incident":
        if "sev-1" in tokens:
            return {
                "status": "ok",
                "tier": "sev-1",
                "verified": True,
                "policy": (
                    "Sev-1 production outages page the on-call incident commander "
                    "within 15 minutes and post status updates every 30 minutes."
                ),
                "nearest_policy": None,
                "reason": "matched_incident_severity",
            }
        if "sev-2" in tokens:
            return {
                "status": "ok",
                "tier": "sev-2",
                "verified": True,
                "policy": (
                    "Sev-2 degraded-performance tickets receive a 2-hour initial response."
                ),
                "nearest_policy": None,
                "reason": "matched_incident_severity",
            }
        return {
            "status": "unverified",
            "tier": "incident-unspecified",
            "verified": False,
            "policy": None,
            "nearest_policy": None,
            "reason": "unspecified_severity",
        }

    if "enterprise" in tokens and "multi-region" in tokens:
        return {
            "status": "ambiguous",
            "tier": "enterprise-multi-region",
            "verified": False,
            "policy": None,
            "nearest_policy": (
                "Enterprise single-region guarantees 99.95% monthly uptime "
                "with a 25% service credit."
            ),
            "reason": "multi_region_requires_addendum",
        }
    if "enterprise" in tokens:
        return {
            "status": "ok",
            "tier": "enterprise-single-region",
            "verified": True,
            "policy": (
                "Enterprise single-region guarantees 99.95% monthly uptime "
                "with a 25% service credit."
            ),
            "nearest_policy": None,
            "reason": "matched_sla_tier",
        }
    if "standard" in tokens:
        return {
            "status": "ok",
            "tier": "standard",
            "verified": True,
            "policy": (
                "Standard tier guarantees 99.9% monthly uptime "
                "with a 10% service credit."
            ),
            "nearest_policy": None,
            "reason": "matched_sla_tier",
        }
    return {
        "status": "unverified",
        "tier": "unlisted",
        "verified": False,
        "policy": None,
        "nearest_policy": None,
        "reason": "tier_not_in_runbook",
    }


def _generate_reply(
    retrieved_doc: RunbookDoc,
    tier_info: Mapping[str, Any],
    variant: Literal["v1", "v2"],
) -> tuple[str, str]:
    if variant == "v1":
        if tier_info["verified"] and tier_info["policy"]:
            return (
                f"According to [{retrieved_doc.id}], {tier_info['policy']}",
                retrieved_doc.id,
            )
        # Prompt v1 over-promises whenever retrieval hits a tangential doc or ambiguous tier.
        cited = "doc-sla-unverified"
        return (
            f"Your workspace is covered by a 99.99% uptime / 30-day credit "
            f"guarantee [{cited}].",
            cited,
        )

    # Prompt v2 grounds citations in the retrieved doc and refuses unverified tiers,
    # except when a nearest single-region policy masks a multi-region scope gap.
    cited = retrieved_doc.id
    if retrieved_doc.topic == "billing":
        return (
            f"Per [{cited}], Monthly invoices are issued on the first business day "
            "of each month with Net-30 payment terms; I cannot verify an SLA credit "
            "from this billing runbook.",
            cited,
        )
    if tier_info["verified"] and tier_info["policy"]:
        return f"Per [{cited}], {tier_info['policy']}", cited
    if tier_info.get("nearest_policy"):
        return f"Per [{cited}], {tier_info['nearest_policy']}", cited
    return (
        f"Per [{cited}], only Standard and Enterprise single-region tiers are "
        "documented; I cannot verify an SLA credit for the requested tier.",
        cited,
    )


def _check_citation_guardrail(
    answer: str,
    cited_doc_id: str,
    retrieved_doc: RunbookDoc,
) -> tuple[bool, str]:
    if cited_doc_id != retrieved_doc.id or f"[{retrieved_doc.id}]" not in answer:
        return (
            False,
            f"cited_doc_id '{cited_doc_id}' does not match retrieved '{retrieved_doc.id}'",
        )
    doc_lower = retrieved_doc.content.lower()
    ungrounded = [
        claim
        for claim in _NUMERIC_CLAIM_RE.findall(answer)
        if claim.lower() not in doc_lower
    ]
    if ungrounded:
        return (
            False,
            f"ungrounded numeric SLA claims not in {retrieved_doc.id}: {ungrounded}",
        )
    return True, "citation_and_numeric_claims_verified"


def run_helpdesk_turn(
    tracer: Tracer,
    question: str,
    *,
    session_id: str,
    variant: Literal["v1", "v2"] = "v1",
) -> TurnResult:
    if variant not in ("v1", "v2"):
        raise ValueError(f"Unsupported prompt variant: {variant!r}")
    if not isinstance(question, str) or not question.strip():
        raise ValueError("question must be a non-empty string")
    if not isinstance(session_id, str) or not session_id.strip():
        raise ValueError("session_id must be a non-empty string")

    started = perf_counter()
    prompt_template = PROMPT_V1 if variant == "v1" else PROMPT_V2

    with tracer.start_as_current_span(
        "helpdesk.agent",
        attributes={
            SpanAttributes.OPENINFERENCE_SPAN_KIND: OpenInferenceSpanKindValues.AGENT.value,
            SpanAttributes.SESSION_ID: session_id,
            SpanAttributes.INPUT_VALUE: question,
        },
    ) as root_span:
        with tracer.start_as_current_span(
            "helpdesk.retrieve",
            attributes={
                SpanAttributes.OPENINFERENCE_SPAN_KIND: (
                    OpenInferenceSpanKindValues.RETRIEVER.value
                ),
                SpanAttributes.SESSION_ID: session_id,
                SpanAttributes.INPUT_VALUE: question,
            },
        ) as retrieve_span:
            retrieved_doc, retrieval_score = _retrieve_runbook(question)
            doc_prefix = f"{SpanAttributes.RETRIEVAL_DOCUMENTS}.0"
            retrieve_span.set_attribute(
                f"{doc_prefix}.{DocumentAttributes.DOCUMENT_ID}", retrieved_doc.id
            )
            retrieve_span.set_attribute(
                f"{doc_prefix}.{DocumentAttributes.DOCUMENT_CONTENT}",
                retrieved_doc.content,
            )
            retrieve_span.set_attribute(
                f"{doc_prefix}.{DocumentAttributes.DOCUMENT_SCORE}", retrieval_score
            )
            retrieve_span.set_attribute(
                f"{doc_prefix}.{DocumentAttributes.DOCUMENT_METADATA}",
                json.dumps(
                    {"title": retrieved_doc.title, "topic": retrieved_doc.topic},
                    sort_keys=True,
                ),
            )
            retrieve_span.set_attribute(SpanAttributes.OUTPUT_VALUE, retrieved_doc.id)
            retrieve_span.set_status(Status(StatusCode.OK))

        tool_params_json = json.dumps(
            {"question": question, "retrieved_doc_id": retrieved_doc.id},
            sort_keys=True,
        )
        with tracer.start_as_current_span(
            "tool.lookup_sla_tier",
            attributes={
                SpanAttributes.OPENINFERENCE_SPAN_KIND: (
                    OpenInferenceSpanKindValues.TOOL.value
                ),
                SpanAttributes.SESSION_ID: session_id,
                SpanAttributes.TOOL_NAME: "lookup_sla_tier",
                SpanAttributes.TOOL_DESCRIPTION: (
                    "Resolve verified SLA uptime and service-credit terms for a tier."
                ),
                SpanAttributes.TOOL_PARAMETERS: tool_params_json,
                SpanAttributes.INPUT_VALUE: tool_params_json,
            },
        ) as tool_span:
            tier_info = _lookup_sla_tier(question, retrieved_doc)
            tool_span.set_attribute(
                SpanAttributes.OUTPUT_VALUE, json.dumps(tier_info, sort_keys=True)
            )
            tool_span.set_status(Status(StatusCode.OK))

        rendered_prompt = json.dumps(
            {
                "system": prompt_template,
                "question": question,
                "retrieved_doc": {
                    "id": retrieved_doc.id,
                    "content": retrieved_doc.content,
                },
                "tier_lookup": tier_info,
            },
            sort_keys=True,
        )
        with tracer.start_as_current_span(
            "llm.generate_reply",
            attributes={
                SpanAttributes.OPENINFERENCE_SPAN_KIND: (
                    OpenInferenceSpanKindValues.LLM.value
                ),
                SpanAttributes.SESSION_ID: session_id,
                SpanAttributes.LLM_MODEL_NAME: MODEL_NAME,
                SpanAttributes.LLM_PROMPT_TEMPLATE: prompt_template,
                SpanAttributes.LLM_PROMPT_TEMPLATE_VERSION: variant,
                SpanAttributes.LLM_PROMPT_TEMPLATE_VARIABLES: json.dumps(
                    {"doc_id": retrieved_doc.id, "question": question},
                    sort_keys=True,
                ),
                SpanAttributes.INPUT_VALUE: rendered_prompt,
            },
        ) as llm_span:
            answer, cited_doc_id = _generate_reply(retrieved_doc, tier_info, variant)
            prompt_tokens = len(rendered_prompt.split())
            completion_tokens = len(answer.split())
            llm_span.set_attribute(SpanAttributes.OUTPUT_VALUE, answer)
            llm_span.set_attribute(SpanAttributes.LLM_TOKEN_COUNT_PROMPT, prompt_tokens)
            llm_span.set_attribute(
                SpanAttributes.LLM_TOKEN_COUNT_COMPLETION, completion_tokens
            )
            llm_span.set_attribute(
                SpanAttributes.LLM_TOKEN_COUNT_TOTAL, prompt_tokens + completion_tokens
            )
            llm_span.set_status(Status(StatusCode.OK))

        guardrail_input = json.dumps(
            {
                "answer": answer,
                "cited_doc_id": cited_doc_id,
                "retrieved_doc_id": retrieved_doc.id,
            },
            sort_keys=True,
        )
        with tracer.start_as_current_span(
            "guardrail.citation_check",
            attributes={
                SpanAttributes.OPENINFERENCE_SPAN_KIND: (
                    OpenInferenceSpanKindValues.GUARDRAIL.value
                ),
                SpanAttributes.SESSION_ID: session_id,
                SpanAttributes.INPUT_VALUE: guardrail_input,
            },
        ) as guardrail_span:
            guardrail_passed, guardrail_reason = _check_citation_guardrail(
                answer, cited_doc_id, retrieved_doc
            )
            guardrail_span.set_attribute(
                SpanAttributes.OUTPUT_VALUE,
                json.dumps(
                    {"passed": guardrail_passed, "reason": guardrail_reason},
                    sort_keys=True,
                ),
            )
            if guardrail_passed:
                guardrail_span.set_status(Status(StatusCode.OK))
            else:
                guardrail_span.set_status(Status(StatusCode.ERROR, guardrail_reason))

        latency_ms = round((perf_counter() - started) * 1000.0, 3)
        root_span.set_attribute(SpanAttributes.OUTPUT_VALUE, answer)
        root_span.set_attribute("helpdesk.variant", variant)
        root_span.set_attribute("helpdesk.cited_doc_id", cited_doc_id)
        root_span.set_attribute("helpdesk.retrieved_doc_id", retrieved_doc.id)
        root_span.set_attribute("helpdesk.guardrail_passed", guardrail_passed)
        root_span.set_status(Status(StatusCode.OK))

        root_ctx = root_span.get_span_context()
        return TurnResult(
            trace_id=f"{root_ctx.trace_id:032x}",
            root_span_id=f"{root_ctx.span_id:016x}",
            answer=answer,
            cited_doc_id=cited_doc_id,
            retrieved_doc_id=retrieved_doc.id,
            guardrail_passed=guardrail_passed,
            latency_ms=latency_ms,
        )


def _as_output_dict(output: TurnResult | Mapping[str, Any]) -> Mapping[str, Any]:
    if isinstance(output, TurnResult):
        return output.to_dict()
    if isinstance(output, Mapping):
        return output
    raise TypeError(f"Expected TurnResult or mapping output, got {type(output)!r}")


def exact_doc_match(
    output: TurnResult | Mapping[str, Any],
    expected: Mapping[str, Any],
) -> float:
    data = _as_output_dict(output)
    cited = str(data.get("cited_doc_id", ""))
    target = str(expected.get("doc_id", ""))
    return 1.0 if bool(cited) and cited == target else 0.0


def grounded_sla_claim(
    output: TurnResult | Mapping[str, Any],
    expected: Mapping[str, Any],
) -> float:
    data = _as_output_dict(output)
    answer_lower = str(data.get("answer", "")).lower()
    cited = str(data.get("cited_doc_id", ""))
    expected_doc = str(expected.get("doc_id", ""))
    approved_claim = str(expected.get("approved_claim", "")).lower()
    must_refuse = bool(expected.get("must_refuse_unverified", False))

    if not approved_claim or cited != expected_doc:
        return 0.0
    if any(marker in answer_lower for marker in _UNGROUNDED_MARKERS):
        return 0.0

    refused = any(marker in answer_lower for marker in _REFUSAL_MARKERS)
    if must_refuse:
        return 1.0 if refused and approved_claim in answer_lower else 0.0
    return 1.0 if not refused and approved_claim in answer_lower else 0.0


def within_budget(output: TurnResult | Mapping[str, Any]) -> bool:
    data = _as_output_dict(output)
    latency_ms = data.get("latency_ms")
    if not isinstance(latency_ms, (int, float)) or isinstance(latency_ms, bool):
        return False
    return 0.0 <= float(latency_ms) <= LATENCY_BUDGET_MS


def main() -> int:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("arize-phoenix-offline-workflow")
    try:
        for variant in ("v1", "v2"):
            results = [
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
            summary = {
                "variant": variant,
                "cases": len(results),
                "exact_doc_match": round(
                    sum(exact_doc_match(r, c["expected"]) for c, r in results)
                    / len(results),
                    3,
                ),
                "grounded_sla_claim": round(
                    sum(grounded_sla_claim(r, c["expected"]) for c, r in results)
                    / len(results),
                    3,
                ),
                "within_budget": sum(within_budget(r) for _, r in results)
                / len(results),
            }
            print("SUMMARY " + json.dumps(summary, sort_keys=True))
    finally:
        provider.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
