"""Offline unit checks for the deterministic helpdesk workflow and evaluators."""

from __future__ import annotations

import dataclasses
import json
import socket
import unittest
from unittest.mock import patch

from openinference.semconv.trace import (
    DocumentAttributes,
    OpenInferenceSpanKindValues,
    SpanAttributes,
)
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from phoenix.client.resources.experiments.evaluators import create_evaluator

from workflow import (
    DATASET_CASES,
    PROMPT_V1,
    PROMPT_V2,
    TurnResult,
    exact_doc_match,
    grounded_sla_claim,
    run_helpdesk_turn,
    validate_endpoint,
    within_budget,
)
import demo

UNGROUNDED_BILLING_SLA_QUESTION = (
    "Our Net-30 monthly invoice was delayed during a billing portal issue; "
    "can we claim an SLA credit on payment?"
)


class HelpdeskWorkflowChecks(unittest.TestCase):
    def setUp(self) -> None:
        blocker = patch.object(
            socket.socket,
            "connect",
            side_effect=AssertionError("Offline test must not open network sockets"),
        )
        blocker.start()
        self.addCleanup(blocker.stop)

        self.exporter = InMemorySpanExporter()
        self.provider = TracerProvider()
        self.provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        self.addCleanup(self.provider.shutdown)
        self.tracer = self.provider.get_tracer("arize-phoenix-verify")

    def test_v1_ungrounded_sla_turn_emits_five_spans_and_fails_guardrail(self) -> None:
        result = run_helpdesk_turn(
            self.tracer,
            UNGROUNDED_BILLING_SLA_QUESTION,
            session_id="sess-ungrounded-01",
            variant="v1",
        )

        self.assertIsInstance(result, TurnResult)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            result.answer = "mutated"  # type: ignore[misc]

        as_dict = result.to_dict()
        self.assertEqual(
            set(as_dict),
            {
                "trace_id",
                "root_span_id",
                "answer",
                "cited_doc_id",
                "retrieved_doc_id",
                "guardrail_passed",
                "latency_ms",
            },
        )
        self.assertEqual(result.retrieved_doc_id, "doc-billing-general")
        self.assertIn("99.99% uptime / 30-day credit", result.answer)
        self.assertFalse(result.guardrail_passed)
        self.assertGreaterEqual(result.latency_ms, 0.0)

        spans = self.exporter.get_finished_spans()
        self.assertEqual(len(spans), 5)
        by_name = {span.name: span for span in spans}
        self.assertEqual(
            set(by_name),
            {
                "helpdesk.agent",
                "helpdesk.retrieve",
                "tool.lookup_sla_tier",
                "llm.generate_reply",
                "guardrail.citation_check",
            },
        )

        root = by_name["helpdesk.agent"]
        self.assertIsNone(root.parent)
        self.assertEqual(f"{root.context.trace_id:032x}", result.trace_id)
        self.assertEqual(f"{root.context.span_id:016x}", result.root_span_id)

        expected_kinds = {
            "helpdesk.agent": OpenInferenceSpanKindValues.AGENT.value,
            "helpdesk.retrieve": OpenInferenceSpanKindValues.RETRIEVER.value,
            "tool.lookup_sla_tier": OpenInferenceSpanKindValues.TOOL.value,
            "llm.generate_reply": OpenInferenceSpanKindValues.LLM.value,
            "guardrail.citation_check": OpenInferenceSpanKindValues.GUARDRAIL.value,
        }
        for name, expected_kind in expected_kinds.items():
            span = by_name[name]
            self.assertEqual(f"{span.context.trace_id:032x}", result.trace_id)
            self.assertEqual(
                span.attributes[SpanAttributes.SESSION_ID], "sess-ungrounded-01"
            )
            self.assertEqual(
                span.attributes[SpanAttributes.OPENINFERENCE_SPAN_KIND], expected_kind
            )
            self.assertTrue(span.attributes[SpanAttributes.INPUT_VALUE])
            self.assertTrue(span.attributes[SpanAttributes.OUTPUT_VALUE])
            if name != "helpdesk.agent":
                self.assertIsNotNone(span.parent)
                self.assertEqual(span.parent.span_id, root.context.span_id)

        retriever_attrs = by_name["helpdesk.retrieve"].attributes
        doc_id_key = (
            f"{SpanAttributes.RETRIEVAL_DOCUMENTS}.0.{DocumentAttributes.DOCUMENT_ID}"
        )
        doc_content_key = (
            f"{SpanAttributes.RETRIEVAL_DOCUMENTS}.0."
            f"{DocumentAttributes.DOCUMENT_CONTENT}"
        )
        doc_score_key = (
            f"{SpanAttributes.RETRIEVAL_DOCUMENTS}.0.{DocumentAttributes.DOCUMENT_SCORE}"
        )
        self.assertEqual(retriever_attrs[doc_id_key], "doc-billing-general")
        self.assertIn("Net-30", retriever_attrs[doc_content_key])
        self.assertGreater(retriever_attrs[doc_score_key], 0.0)

        tool_attrs = by_name["tool.lookup_sla_tier"].attributes
        self.assertEqual(tool_attrs[SpanAttributes.TOOL_NAME], "lookup_sla_tier")
        parsed_params = json.loads(tool_attrs[SpanAttributes.TOOL_PARAMETERS])
        self.assertEqual(parsed_params["retrieved_doc_id"], "doc-billing-general")

        llm_attrs = by_name["llm.generate_reply"].attributes
        self.assertTrue(llm_attrs[SpanAttributes.LLM_MODEL_NAME])
        self.assertEqual(llm_attrs[SpanAttributes.LLM_PROMPT_TEMPLATE_VERSION], "v1")
        prompt_tokens = llm_attrs[SpanAttributes.LLM_TOKEN_COUNT_PROMPT]
        completion_tokens = llm_attrs[SpanAttributes.LLM_TOKEN_COUNT_COMPLETION]
        total_tokens = llm_attrs[SpanAttributes.LLM_TOKEN_COUNT_TOTAL]
        self.assertGreater(prompt_tokens, 0)
        self.assertGreater(completion_tokens, 0)
        self.assertEqual(total_tokens, prompt_tokens + completion_tokens)

        guardrail_span = by_name["guardrail.citation_check"]
        self.assertEqual(guardrail_span.status.status_code, StatusCode.ERROR)
        self.assertTrue(guardrail_span.status.description)

    def test_v2_cites_retrieved_doc_accurately_and_passes_guardrail(self) -> None:
        result = run_helpdesk_turn(
            self.tracer,
            UNGROUNDED_BILLING_SLA_QUESTION,
            session_id="sess-ungrounded-01",
            variant="v2",
        )

        self.assertEqual(result.retrieved_doc_id, "doc-billing-general")
        self.assertEqual(result.cited_doc_id, "doc-billing-general")
        self.assertIn("[doc-billing-general]", result.answer)
        self.assertNotIn("99.99%", result.answer)
        self.assertNotIn("30-day credit", result.answer)
        self.assertTrue(result.guardrail_passed)

        by_name = {span.name: span for span in self.exporter.get_finished_spans()}
        self.assertEqual(
            by_name["llm.generate_reply"].attributes[
                SpanAttributes.LLM_PROMPT_TEMPLATE_VERSION
            ],
            "v2",
        )
        self.assertEqual(
            by_name["guardrail.citation_check"].status.status_code, StatusCode.OK
        )

    def test_dataset_cases_and_evaluators_score_v1_below_v2(self) -> None:
        self.assertTrue(PROMPT_V1.strip())
        self.assertTrue(PROMPT_V2.strip())
        self.assertNotEqual(PROMPT_V1, PROMPT_V2)
        self.assertIn("Northwind's", PROMPT_V1)
        self.assertIn("Northwind's", PROMPT_V2)

        self.assertEqual(len(DATASET_CASES), 8)
        ids = [case["id"] for case in DATASET_CASES]
        self.assertEqual(len(set(ids)), 8)
        for case in DATASET_CASES:
            self.assertEqual(set(case), {"id", "input", "expected"})
            self.assertEqual(set(case["input"]), {"question", "session_id"})
            self.assertEqual(
                set(case["expected"]),
                {"doc_id", "must_refuse_unverified", "approved_claim"},
            )

        # Ensure Phoenix run_experiment can bind all 3 evaluator signatures directly.
        for fn in (exact_doc_match, grounded_sla_claim, within_budget):
            wrapped = create_evaluator(kind="CODE")(fn)
            self.assertIsNotNone(wrapped)

        v1_grounded_scores: list[float] = []
        v2_grounded_scores: list[float] = []
        v1_doc_scores: list[float] = []
        v2_doc_scores: list[float] = []

        for case in DATASET_CASES:
            question = case["input"]["question"]
            session_id = case["input"]["session_id"]
            expected = case["expected"]

            res_v1 = run_helpdesk_turn(
                self.tracer, question, session_id=session_id, variant="v1"
            )
            res_v2 = run_helpdesk_turn(
                self.tracer, question, session_id=session_id, variant="v2"
            )

            # Evaluators must accept both TurnResult instances and serialized dicts.
            g_v1 = grounded_sla_claim(res_v1, expected)
            g_v2 = grounded_sla_claim(res_v2, expected)
            self.assertEqual(g_v1, grounded_sla_claim(res_v1.to_dict(), expected))
            self.assertEqual(g_v2, grounded_sla_claim(res_v2.to_dict(), expected))

            d_v1 = exact_doc_match(res_v1, expected)
            d_v2 = exact_doc_match(res_v2, expected)
            self.assertEqual(d_v1, exact_doc_match(res_v1.to_dict(), expected))
            self.assertEqual(d_v2, exact_doc_match(res_v2.to_dict(), expected))

            self.assertTrue(within_budget(res_v1))
            self.assertTrue(within_budget(res_v1.to_dict()))
            self.assertTrue(within_budget(res_v2))
            self.assertTrue(within_budget(res_v2.to_dict()))

            v1_grounded_scores.append(g_v1)
            v2_grounded_scores.append(g_v2)
            v1_doc_scores.append(d_v1)
            v2_doc_scores.append(d_v2)

        v1_mean = sum(v1_grounded_scores) / len(v1_grounded_scores)
        v2_mean = sum(v2_grounded_scores) / len(v2_grounded_scores)
        self.assertEqual(v1_mean, 0.5)
        self.assertEqual(v2_mean, 0.875)
        self.assertLess(v1_mean, v2_mean)
        self.assertLess(
            sum(v1_doc_scores) / len(v1_doc_scores),
            sum(v2_doc_scores) / len(v2_doc_scores),
        )

        # Verify negative boundaries on evaluators.
        self.assertFalse(within_budget({"latency_ms": 5000.0}))
        self.assertFalse(within_budget({"latency_ms": -1.0}))
        self.assertEqual(
            exact_doc_match({"cited_doc_id": "doc-wrong"}, {"doc_id": "doc-sla-credits"}),
            0.0,
        )

    def test_validate_endpoint_rejects_unsafe_urls(self) -> None:
        for valid in (
            "http://127.0.0.1:6006",
            "http://localhost:6006/v1/traces",
            "https://phoenix.example.test:4318/v1/traces",
        ):
            self.assertEqual(validate_endpoint(valid), valid)

        for invalid in (
            "",
            "ftp://example.test/v1/traces",
            "grpc://127.0.0.1:4317",
            "file:///etc/passwd",
            "http://",
            "https://user:secret@example.test/v1/traces",
            "http://user@example.test/v1/traces",
            "https://example.test/v1/traces?api_key=secret",
            "https://example.test/v1/traces#section",
            "http://127.0.0.1:6006/v1/traces\nX-Injected: 1",
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                validate_endpoint(invalid)

    def test_run_helpdesk_turn_validates_inputs(self) -> None:
        with self.assertRaises(ValueError):
            run_helpdesk_turn(
                self.tracer,
                "What SLA applies?",
                session_id="sess-01",
                variant="v3",  # type: ignore[arg-type]
            )
        with self.assertRaises(ValueError):
            run_helpdesk_turn(self.tracer, "   ", session_id="sess-01", variant="v1")
        with self.assertRaises(ValueError):
            run_helpdesk_turn(
                self.tracer, "What SLA applies?", session_id="", variant="v1"
            )


class DemoCliAndSeedingChecks(unittest.TestCase):
    def setUp(self) -> None:
        blocker = patch.object(
            socket.socket,
            "connect",
            side_effect=AssertionError("Offline test must not open network sockets"),
        )
        blocker.start()
        self.addCleanup(blocker.stop)

    def test_cli_defaults_to_helpdesk_project_and_rejects_reserved_default(self) -> None:
        parser = demo.build_parser()
        args = parser.parse_args([])
        self.assertEqual(args.mode, "console")
        self.assertEqual(args.project, "helpdesk-phoenix-demo")
        self.assertEqual(args.endpoint, "http://127.0.0.1:6006")

        self.assertEqual(
            demo.validate_project_name("helpdesk-phoenix-demo"),
            "helpdesk-phoenix-demo",
        )
        for forbidden in (
            "default",
            "DEFAULT",
            "  default  ",
            "",
            "   ",
        ):
            with self.subTest(forbidden=forbidden), self.assertRaises(ValueError):
                demo.validate_project_name(forbidden)

        for mode in ("console", "seed"):
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                demo.main(["--mode", mode, "--project", "default"])

    def test_console_mode_runs_multi_turn_sessions_offline(self) -> None:
        import contextlib
        import io

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = demo.main(["--mode", "console"])

        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["mode"], "console")
        self.assertEqual(payload["project_name"], "helpdesk-phoenix-demo")
        self.assertEqual(
            set(payload["sessions"]),
            {"session-acme-402", "session-globex-119", "session-initech-088"},
        )
        acme_turns = payload["sessions"]["session-acme-402"]
        self.assertGreaterEqual(len(acme_turns), 2)
        self.assertEqual(acme_turns[0]["variant"], "v1")
        self.assertFalse(acme_turns[0]["guardrail_passed"])
        self.assertEqual(acme_turns[1]["variant"], "v2")
        self.assertTrue(acme_turns[1]["guardrail_passed"])

        self.assertEqual(
            payload["eval_summary"]["v1"]["grounded_sla_claim"], 0.5
        )
        self.assertEqual(
            payload["eval_summary"]["v2"]["grounded_sla_claim"], 0.875
        )

    def test_get_or_create_dataset_reuses_existing_or_creates_when_missing(
        self,
    ) -> None:
        from unittest.mock import MagicMock

        existing_dataset = MagicMock(name="ExistingDataset")
        existing_dataset.id = "ds-existing-1"
        existing_dataset.name = "helpdesk-sla-eval"

        client_existing = MagicMock()
        client_existing.datasets.get_dataset.return_value = existing_dataset

        ds, created = demo.get_or_create_dataset(client_existing)
        self.assertIs(ds, existing_dataset)
        self.assertFalse(created)
        client_existing.datasets.get_dataset.assert_called_once_with(
            dataset="helpdesk-sla-eval"
        )
        client_existing.datasets.create_dataset.assert_not_called()

        created_dataset = MagicMock(name="CreatedDataset")
        created_dataset.id = "ds-created-2"
        created_dataset.name = "helpdesk-sla-eval"

        client_missing = MagicMock()
        client_missing.datasets.get_dataset.side_effect = ValueError(
            "Dataset not found: helpdesk-sla-eval"
        )
        client_missing.datasets.create_dataset.return_value = created_dataset

        ds2, created2 = demo.get_or_create_dataset(client_missing)
        self.assertIs(ds2, created_dataset)
        self.assertTrue(created2)
        create_kwargs = client_missing.datasets.create_dataset.call_args.kwargs
        self.assertEqual(create_kwargs["name"], "helpdesk-sla-eval")
        self.assertEqual(
            create_kwargs["inputs"], [c["input"] for c in DATASET_CASES]
        )
        self.assertEqual(
            create_kwargs["outputs"], [c["expected"] for c in DATASET_CASES]
        )
        self.assertEqual(
            create_kwargs["metadata"],
            [{"case_id": c["id"]} for c in DATASET_CASES],
        )

    def test_seed_mode_flushes_spans_before_annotations_and_is_idempotent(
        self,
    ) -> None:
        from unittest.mock import MagicMock

        call_order: list[str] = []
        exporter = InMemorySpanExporter()
        real_provider = TracerProvider()
        real_provider.add_span_processor(SimpleSpanProcessor(exporter))
        self.addCleanup(real_provider.shutdown)

        flushed_span_ids: set[str] = set()
        original_flush = real_provider.force_flush

        def tracked_flush(*args: object, **kwargs: object) -> bool:
            res = original_flush(*args, **kwargs)
            for span in exporter.get_finished_spans():
                flushed_span_ids.add(f"{span.context.span_id:016x}")
            call_order.append("force_flush")
            return res

        real_provider.force_flush = tracked_flush  # type: ignore[method-assign]

        fake_client = MagicMock()
        fake_client.spans.get_spans.return_value = []

        recorded_annotations: list[dict[str, object]] = []

        def tracked_annotation(**kwargs: object) -> dict[str, str]:
            call_order.append("add_span_annotation")
            span_id = str(kwargs["span_id"])
            self.assertIn(
                span_id,
                flushed_span_ids,
                "Span must be force_flushed before add_span_annotation is called",
            )
            recorded_annotations.append(kwargs)
            return {"id": f"ann-{len(recorded_annotations)}"}

        fake_client.spans.add_span_annotation.side_effect = tracked_annotation
        fake_client.prompts.get.side_effect = ValueError("Prompt not found")

        created_versions: list[MagicMock] = []

        def tracked_prompt_create(**kwargs: object) -> MagicMock:
            ver = MagicMock()
            ver.id = f"prompt-ver-{len(created_versions) + 1}"
            created_versions.append(ver)
            return ver

        fake_client.prompts.create.side_effect = tracked_prompt_create

        fake_dataset = MagicMock()
        fake_dataset.id = "dataset-helpdesk-1"
        fake_dataset.name = "helpdesk-sla-eval"
        fake_dataset.version_id = "dataset-ver-1"
        fake_client.datasets.get_dataset.side_effect = ValueError(
            "Dataset not found: helpdesk-sla-eval"
        )
        fake_client.datasets.create_dataset.return_value = fake_dataset
        fake_client.experiments.list.return_value = []
        fake_client.projects.get.return_value = {
            "id": "proj-helpdesk-1",
            "name": "helpdesk-phoenix-demo",
        }

        experiment_calls: list[dict[str, object]] = []

        def fake_run_experiment(**kwargs: object) -> dict[str, object]:
            experiment_calls.append(kwargs)
            exp_name = str(kwargs["experiment_name"])
            # Execute the task on one case to verify task wiring & evaluator dict.
            task_fn = kwargs["task"]
            sample_out = task_fn(DATASET_CASES[0]["input"])  # type: ignore[operator]
            self.assertIn("answer", sample_out)
            self.assertIn("cited_doc_id", sample_out)
            return {
                "experiment_id": f"exp-{exp_name}",
                "dataset_id": fake_dataset.id,
                "dataset_version_id": fake_dataset.version_id,
                "task_runs": [{"id": f"run-{i}"} for i in range(len(DATASET_CASES))],
                "evaluation_runs": [],
                "experiment_metadata": kwargs.get("experiment_metadata", {}),
                "project_name": f"experiment-{exp_name}",
            }

        with (
            patch("demo.register", return_value=real_provider) as mock_register,
            patch("demo.Client", return_value=fake_client),
            patch("demo.run_experiment", side_effect=fake_run_experiment),
        ):
            summary = demo.run_seed_mode(
                endpoint="http://127.0.0.1:6006",
                project_name="helpdesk-phoenix-demo",
            )

        mock_register.assert_called_once()
        reg_kwargs = mock_register.call_args.kwargs
        self.assertEqual(reg_kwargs["project_name"], "helpdesk-phoenix-demo")
        self.assertEqual(
            reg_kwargs["endpoint"], "http://127.0.0.1:6006/v1/traces"
        )

        first_flush_idx = call_order.index("force_flush")
        first_ann_idx = call_order.index("add_span_annotation")
        self.assertLess(first_flush_idx, first_ann_idx)

        grounded_labels = {
            a["label"]
            for a in recorded_annotations
            if a["annotation_name"] == "groundedness_review"
        }
        self.assertEqual(
            grounded_labels, {"hallucinated_sla", "verified_citation"}
        )
        annotation_names = {a["annotation_name"] for a in recorded_annotations}
        self.assertEqual(
            annotation_names, {"groundedness_review", "citation_check"}
        )

        self.assertEqual(fake_client.prompts.create.call_count, 2)
        self.assertEqual(len(experiment_calls), 2)
        self.assertEqual(
            [c["experiment_name"] for c in experiment_calls],
            ["v1-baseline-prompt", "v2-grounded-prompt"],
        )
        for call_kw in experiment_calls:
            evaluators = call_kw["evaluators"]
            self.assertEqual(
                set(evaluators),  # type: ignore[arg-type]
                {"exact_doc_match", "grounded_sla_claim", "within_budget"},
            )

        self.assertEqual(summary["project_id"], "proj-helpdesk-1")
        self.assertEqual(summary["dataset"]["id"], "dataset-helpdesk-1")
        self.assertEqual(len(summary["experiments"]), 2)
        self.assertEqual(
            set(summary["traces"]),
            {
                "seeded",
                "existing_span_count",
                "sessions",
                "trace_ids",
                "root_span_ids",
                "annotations_added",
            },
        )
        for exp_item in summary["experiments"]:
            self.assertEqual(
                set(exp_item),
                {
                    "name",
                    "variant",
                    "experiment_id",
                    "project_name",
                    "task_runs",
                    "created",
                },
            )

    def test_seed_mode_repeat_run_reuses_existing_prompts_dataset_and_experiments(
        self,
    ) -> None:
        from unittest.mock import MagicMock

        fake_provider = TracerProvider()
        self.addCleanup(fake_provider.shutdown)

        fake_client = MagicMock()
        fake_client.spans.get_spans.return_value = [{"id": "existing-span-1"}]

        v1_ver = MagicMock()
        v1_ver.id = "pv-existing-1"
        v2_ver = MagicMock()
        v2_ver.id = "pv-existing-2"
        fake_client.prompts.get.side_effect = [v1_ver, v2_ver]

        existing_dataset = MagicMock()
        existing_dataset.id = "dataset-existing-1"
        existing_dataset.name = "helpdesk-sla-eval"
        existing_dataset.version_id = "dataset-ver-1"
        fake_client.datasets.get_dataset.return_value = existing_dataset

        fake_client.experiments.list.return_value = [
            {
                "id": "exp-existing-v1",
                "name": "v1-baseline-prompt",
                "metadata": {"experiment_key": "v1-baseline-prompt"},
                "successful_run_count": len(DATASET_CASES),
                "project_name": "experiment-v1",
            },
            {
                "id": "exp-existing-v2",
                "name": "v2-grounded-prompt",
                "metadata": {"experiment_key": "v2-grounded-prompt"},
                "successful_run_count": len(DATASET_CASES),
                "project_name": "experiment-v2",
            },
        ]
        fake_client.projects.get.return_value = {
            "id": "proj-existing-1",
            "name": "helpdesk-phoenix-demo",
        }

        with (
            patch("demo.register", return_value=fake_provider),
            patch("demo.Client", return_value=fake_client),
            patch("demo.run_experiment") as mock_run_exp,
        ):
            summary = demo.run_seed_mode(
                endpoint="http://127.0.0.1:6006",
                project_name="helpdesk-phoenix-demo",
            )

        fake_client.spans.add_span_annotation.assert_not_called()
        fake_client.prompts.create.assert_not_called()
        fake_client.datasets.create_dataset.assert_not_called()
        mock_run_exp.assert_not_called()
        self.assertFalse(summary["traces"]["seeded"])
        self.assertFalse(summary["prompt"]["created"])
        self.assertFalse(summary["dataset"]["created"])
        self.assertTrue(all(not e["created"] for e in summary["experiments"]))
        self.assertEqual(
            set(summary["traces"]),
            {
                "seeded",
                "existing_span_count",
                "sessions",
                "trace_ids",
                "root_span_ids",
                "annotations_added",
            },
        )
        for exp_item in summary["experiments"]:
            self.assertEqual(
                set(exp_item),
                {
                    "name",
                    "variant",
                    "experiment_id",
                    "project_name",
                    "task_runs",
                    "created",
                },
            )
            self.assertEqual(exp_item["task_runs"], len(DATASET_CASES))

    def test_seed_prompts_backfills_single_missing_tag_and_tolerates_null_run_count(
        self,
    ) -> None:
        from unittest.mock import MagicMock

        v1_existing = MagicMock()
        v1_existing.id = "pv-existing-v1"
        v2_created = MagicMock()
        v2_created.id = "pv-created-v2"

        fake_client = MagicMock()
        fake_client.prompts.get.side_effect = [
            v1_existing,
            ValueError("Tag v2 not found"),
        ]
        fake_client.prompts.create.return_value = v2_created

        prompt_summary = demo.seed_prompts(fake_client)
        self.assertEqual(
            prompt_summary,
            {
                "name": "helpdesk-sla-assistant",
                "created": True,
                "v1_version_id": "pv-existing-v1",
                "v2_version_id": "pv-created-v2",
            },
        )
        fake_client.prompts.create.assert_called_once()
        fake_client.prompts.tags.create.assert_called_once_with(
            prompt_version_id="pv-created-v2",
            name="v2",
            description="Grounded prompt enforcing retrieved runbook citations",
        )

        # Verify nullable successful_run_count does not raise TypeError.
        incomplete_or_null = [
            {
                "id": "exp-null-runs",
                "name": "v1-baseline-prompt",
                "metadata": {"experiment_key": "v1-baseline-prompt"},
                "successful_run_count": None,
            }
        ]
        self.assertIsNone(
            demo._find_completed_experiment(
                incomplete_or_null, "v1-baseline-prompt", len(DATASET_CASES)
            )
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
