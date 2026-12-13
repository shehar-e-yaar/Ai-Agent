"""Optional grounded narrative generation through the OpenAI Responses API."""

import json
import os
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class OpenAINarrator:
    def __init__(self, model=None):
        self.api_key = os.environ.get("OPENAI_API_KEY")
        self.model = model or os.environ.get("OPENAI_MODEL")
        if not self.api_key:
            raise ValueError("Set OPENAI_API_KEY to use --llm.")
        if not self.model:
            raise ValueError("Set OPENAI_MODEL to the model enabled for your API account.")
        self.input_rate = float(os.environ["OPENAI_INPUT_USD_PER_MILLION"]) if os.environ.get("OPENAI_INPUT_USD_PER_MILLION") else None
        self.output_rate = float(os.environ["OPENAI_OUTPUT_USD_PER_MILLION"]) if os.environ.get("OPENAI_OUTPUT_USD_PER_MILLION") else None

    def enrich(self, request, case, plan):
        facts = {
            "question": request.question,
            "as_of": request.as_of.isoformat(),
            "campaign_brief": case.brief,
            "deterministic_plan": {
                "allocations": plan["allocations_json"],
                "metrics": plan["decision_metrics_json"],
                "comparisons": plan["comparisons_json"],
                "creative_recommendations": plan["creative_recommendations_json"],
                "evidence_refs": plan["evidence_refs_json"],
                "existing_rationale": plan["rationale"],
            },
        }
        instructions = (
            "You are the language and reasoning layer of a marketing allocation agent. "
            "Use only the supplied request, brief, plan, and cited evidence. The plan's allocations, "
            "metrics, and limits were computed deterministically and must not be changed. Do not invent "
            "facts, IDs, results, citations, or creative observations. Explain what the client asked, "
            "why the plan follows from the supplied evidence, and what uncertainty remains. If the data "
            "does not support a claim, say so. Return JSON with exactly one string field named summary."
        )
        payload = {
            "model": self.model,
            "instructions": instructions,
            "input": "CASE DOSSIER:\n" + json.dumps(facts, ensure_ascii=False),
            "text": {"format": {"type": "json_object"}},
        }
        req = Request(
            "https://api.openai.com/v1/responses",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urlopen(req, timeout=90) as response:
                result = json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:1000]
            raise RuntimeError(f"OpenAI API returned HTTP {exc.code}: {detail}") from exc
        except (URLError, TimeoutError) as exc:
            raise RuntimeError(f"Could not reach the OpenAI Responses API: {exc}") from exc

        texts = [part["text"] for item in result.get("output", []) if item.get("type") == "message"
                 for part in item.get("content", []) if part.get("type") == "output_text"]
        if not texts:
            raise RuntimeError("The model returned no text summary.")
        summary = json.loads("".join(texts)).get("summary")
        if not isinstance(summary, str) or not summary.strip():
            raise RuntimeError("The model response did not contain a non-empty summary.")

        usage = result.get("usage", {})
        input_tokens, output_tokens = usage.get("input_tokens"), usage.get("output_tokens")
        cost = None
        if input_tokens is not None and output_tokens is not None and self.input_rate is not None and self.output_rate is not None:
            cost = (input_tokens * self.input_rate + output_tokens * self.output_rate) / 1_000_000
        call = {
            "provider": "OpenAI", "model": self.model,
            "input_tokens": input_tokens, "output_tokens": output_tokens,
            "estimated_cost_usd": cost,
        }
        return summary.strip(), call
