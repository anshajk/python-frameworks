# Tracing, prompt versioning, and dataset experiments with Arize Phoenix

A support assistant can pass basic uptime checks while inventing a `99.99%`
guarantee whenever retrieval lands on a tangential billing runbook. This
companion reproduces that failure and its fix end to end in **Arize Phoenix
22.1.0** — connecting OpenInference traces, multi-turn sessions, span
annotations, Prompt Hub versions, and dataset experiments in one deterministic
Python workflow.

**Zero provider API keys are required.** Retrieval, tier lookup, prompt
rendering, citation guardrails, and evaluators run deterministically in local
Python (`workflow.py`), so every span attribute and experiment score is
reproducible offline (`--mode console`) or against a local Phoenix instance
(`--mode seed`).

## Files and requirements

All commands below run from the **nested `python-frameworks` repository root**.

| File | Purpose |
| --- | --- |
| `ai/arize_phoenix/workflow.py` | Bundled runbook corpus, 5-span OpenInference turn runner, prompts, 8-case dataset, and code evaluators |
| `ai/arize_phoenix/demo.py` | CLI supporting offline `--mode console` and idempotent `--mode seed` against Phoenix |
| `ai/arize_phoenix/verify_demo.py` | Standalone `unittest` suite with network sockets blocked |
| `ai/arize_phoenix/requirements.txt` | Pinned SDK dependencies (`arize-phoenix-otel==0.17.3`, `arize-phoenix-client==3.8.0`, `openinference-semantic-conventions==0.1.48`) |
| `ai/arize_phoenix/.gitignore` | Ignores local `.venv` and bytecode |
| `ai/arize_phoenix/README.md` | This guide |

## Install and run offline (no server required)

Create an isolated virtual environment and run the offline unit suite and
console workflow:

```bash
# From the python-frameworks repository root:
python3 -m venv ai/arize_phoenix/.venv
ai/arize_phoenix/.venv/bin/python -m pip install -r ai/arize_phoenix/requirements.txt
ai/arize_phoenix/.venv/bin/python -m pip check

# Run standalone offline unit checks (network sockets blocked):
ai/arize_phoenix/.venv/bin/python ai/arize_phoenix/verify_demo.py

# Run multi-turn sessions + dataset evaluation summary in memory:
ai/arize_phoenix/.venv/bin/python ai/arize_phoenix/demo.py --mode console
ai/arize_phoenix/.venv/bin/python ai/arize_phoenix/workflow.py
```

## Five-span OpenInference trace shape

Each call to `run_helpdesk_turn(...)` emits one root `AGENT` span and four
child spans sharing `session.id`:

```mermaid
flowchart TD
    A["helpdesk.agent (AGENT)"] --> R["helpdesk.retrieve (RETRIEVER)"]
    A --> T["tool.lookup_sla_tier (TOOL)"]
    A --> L["llm.generate_reply (LLM)"]
    A --> G["guardrail.citation_check (GUARDRAIL)"]
```

- **`helpdesk.retrieve`** attaches `retrieval.documents.0.document.{id,content,score,metadata}` from the 3-document runbook corpus (`doc-sla-credits`, `doc-incident-escalation`, `doc-billing-general`).
- **`tool.lookup_sla_tier`** records `tool.name`, `tool.parameters`, and structured tier verification JSON.
- **`llm.generate_reply`** records `llm.model_name`, `llm.prompt_template.template`, `llm.prompt_template.version` (`v1` or `v2`), `llm.prompt_template.variables`, and illustrative word-based token counts.
- **`guardrail.citation_check`** marks `StatusCode.ERROR` whenever the cited runbook tag disagrees with the retrieved document ID or introduces numeric SLA claims absent from the retrieved text.

## Seed a local Phoenix `22.1.0` server

If you do not already have Phoenix `22.1.0` listening on `127.0.0.1:6006`,
start a local loopback container:

```bash
docker run -d --name phoenix-local \
  -p 127.0.0.1:6006:6006 \
  arizephoenix/phoenix:version-22.1.0
curl --fail --silent http://127.0.0.1:6006/healthz
```

Then seed traces, span annotations, prompt versions, the evaluation dataset,
and both prompt experiments into project `helpdesk-phoenix-demo`:

```bash
ai/arize_phoenix/.venv/bin/python ai/arize_phoenix/demo.py \
  --mode seed \
  --endpoint http://127.0.0.1:6006 \
  --project helpdesk-phoenix-demo
```

`--mode seed` is idempotent by default: re-running the command reuses existing
project traces, tagged prompt versions (`v1`, `v2`), the `helpdesk-sla-eval`
dataset, and completed `v1-baseline-prompt` / `v2-grounded-prompt` experiments
without `409 Conflict` errors or duplicate rows. Pass `--rerun-experiments` or
`--reseed-traces` when you intentionally want fresh runs appended.

### What `--mode seed` populates in Phoenix

1. **Project `helpdesk-phoenix-demo` (Traces & Sessions):**
   - `session-acme-402` (3 turns): `v1` hallucinates a `99.99% uptime / 30-day credit` on a Net-30 billing question and trips `guardrail.citation_check`, followed by `v2` grounded recovery and a Standard-tier SLA lookup.
   - `session-globex-119` (2 turns): `v2` answers an Enterprise single-region SLA question and abstains cleanly on an unlisted GovCloud Dedicated tier.
   - `session-initech-088` (2 turns): `v2` handles Sev-1 production outage paging and Sev-2 degraded-performance response targets.
2. **Span Annotations (`groundedness_review` and `citation_check`):**
   - Flushes the OpenTelemetry `TracerProvider` before posting synchronous annotations via `Client.spans.add_span_annotation(...)`, labeling the `v1` failure `hallucinated_sla` (`0.0`) / `citation_mismatch` (`0.0`) and verified `v2` turns `verified_citation` (`1.0`) / `citation_verified` (`1.0`).
3. **Prompt Hub (`helpdesk-sla-assistant`):**
   - Version 1 tagged `v1` (confident baseline prompt without citation gating).
   - Version 2 tagged `v2` (strict retrieved-document citation + abstention on unverified tiers).
4. **Dataset `helpdesk-sla-eval` & Experiments:**
   - 8 structured cases spanning Standard/Enterprise SLAs, Sev-1/Sev-2 incidents, tangential billing questions, unlisted tiers, and an ambiguous multi-region failover question.
   - Runs `v1-baseline-prompt` and `v2-grounded-prompt` via `phoenix.client.experiments.run_experiment(...)` with three code evaluators:

| Experiment | `exact_doc_match` | `grounded_sla_claim` | `within_budget` | Takeaway |
| --- | ---: | ---: | ---: | --- |
| `v1-baseline-prompt` | `0.500` | `0.500` | `1.000` | Over-promises `99.99% / 30-day credit [doc-sla-unverified]` on all 4 unverified/ambiguous cases |
| `v2-grounded-prompt` | `1.000` | `0.875` | `1.000` | Fixes citation IDs (8/8) and unverified billing/GovCloud refusals, while exposing 1 remaining multi-region scope gap (`sla-enterprise-multi-region-ambiguous`) |

## Scope and safety notes

- `validate_endpoint(...)` rejects non-HTTP(S) schemes, embedded credentials,
  query strings, fragments, and whitespace in OTLP/base URLs.
- Local Phoenix containers run without authentication or TLS by default; bind
  ports to `127.0.0.1` and do not send real customer data or secrets to an
  unauthenticated local instance.
