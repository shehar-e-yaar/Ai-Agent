"""Review each CSV plan and retrieval trace against the released records."""

import argparse
from collections import defaultdict
from contextlib import closing
import csv
from decimal import Decimal
from fractions import Fraction
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from evidence import decimal, read_requests
from main import OUTPUT_COLUMNS, atomic_write


TABLES = {
    "ads": "ad_id", "case_scopes": "scope_id", "delivery_report": "delivery_id",
    "outcome_reports": "report_id", "secondary_reports": "report_id", "ad_limits": "limit_id",
    "ab_tests": "comparison_id", "video_segment_metrics": "segment_report_id",
}
TOLERANCE = Fraction(1, 10**5)


def read_csv(path):
    data = path.read_bytes()
    if b"\r" in data:
        raise ValueError("Output must use LF line endings")
    with path.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames != list(OUTPUT_COLUMNS):
            raise ValueError("Output header differs from the contract")
        rows = {}
        for row in reader:
            if None in row or any(value is None for value in row.values()):
                raise ValueError("Output record has the wrong number of fields")
            case_id = row["case_id"]
            if case_id in rows:
                raise ValueError(f"Duplicate output case {case_id}")
            for key, value in row.items():
                if key.endswith("_json"):
                    values = json.loads(value)
                    if "\n" in value or not isinstance(values, list) or not all(isinstance(item, dict) for item in values):
                        raise ValueError(f"{case_id} {key} must be a single-line array of objects")
                    row[key] = values
            rows[case_id] = row
    return rows


def index(items):
    indexed = {}
    for item in items:
        case_id = item["case_id"]
        if case_id in indexed:
            raise ValueError(f"Duplicate case {case_id}")
        indexed[case_id] = item
    return indexed


class Records:
    def __init__(self, dataset):
        self.dataset = dataset
        self.sources = defaultdict(list)
        self.outcomes = defaultdict(list)
        self.secondary = defaultdict(list)
        self.limits = defaultdict(list)
        self.scope_ads = defaultdict(set)
        self.case_ads = defaultdict(set)
        self.creative_observations = json.loads(
            (Path(__file__).resolve().parents[1] / "creative_observations.json").read_text(encoding="utf-8"),
        )
        self.verified_media = {}
        for table, identifier in TABLES.items():
            path = dataset.resolve() / f"{table}.sqlite"
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as connection:
                connection.row_factory = sqlite3.Row
                for row in connection.execute(f"SELECT * FROM {table}"):
                    entry = dict(row)
                    self.sources[entry[identifier]].append(entry)
                    if table == "outcome_reports":
                        self.outcomes[row["delivery_id"], row["event"], row["stage"]].append(entry)
                    elif table == "secondary_reports":
                        self.secondary[row["delivery_id"], row["metric"]].append(entry)
                    elif table == "ad_limits":
                        self.limits[row["scope_id"], row["ad_id"]].append(entry)
                    elif table == "delivery_report":
                        scope = self.sources[row["scope_id"]][0]
                        self.scope_ads[row["scope_id"]].add(row["ad_id"])
                        self.case_ads[scope["case_id"]].add(row["ad_id"])

    def get(self, identifier):
        return next(iter(self.sources.get(identifier, ())), None)

    def serves_creative_fact(self, source, cue, timestamp):
        observation = self.creative_observations.get(source)
        if observation is None:
            return False
        if source not in self.verified_media:
            path = (self.dataset / source).resolve()
            self.verified_media[source] = (path.is_relative_to(self.dataset.resolve() / "media") and path.is_file()
                                           and sha256(path.read_bytes()).hexdigest() == observation["sha256"])
        return self.verified_media[source] and any(
            fact["cue"] == cue and fact.get("at_ms") == timestamp for fact in observation["facts"]
        )

    def latest_ids(self, cutoff, delivery_ids, request):
        expected = (set(), set())
        for delivery in delivery_ids:
            for choices, target in (
                (self.outcomes[delivery, request.success_event, "outcome"], expected[0]),
                (self.secondary[delivery, request.secondary_metric], expected[1]),
            ):
                visible = [record for record in choices if record["reported_on"] <= cutoff]
                if visible:
                    latest = max(visible, key=lambda r: (r["reported_on"], int(r["report_id"].split("_")[-1])))
                    target.add(latest["report_id"])
        return expected

    def check_ref(self, identifier, request):
        cutoff = request.as_of.isoformat()
        allowed = self.sources.get(identifier, [])
        if not allowed:
            if isinstance(identifier, str) and identifier.startswith("media/"):
                path = (self.dataset / identifier).resolve()
                return path.is_relative_to(self.dataset.resolve() / "media") and path.is_file()
            return False
        for record in allowed:
            if any(record.get(field) and record[field] > cutoff
                   for field in ("delivery_date", "reported_on", "effective_on")):
                continue
            delivery_id = record.get("delivery_id")
            if delivery_id:
                delivery = self.get(delivery_id)
                if not delivery or delivery["delivery_date"] > cutoff:
                    continue
                scope = self.get(delivery["scope_id"])
                if scope and (scope["case_id"] == request.case_id or delivery_id in request.question.split()):
                    return True
                if scope and re.search(rf"\b{re.escape(delivery_id)}\b", request.question):
                    return True
            elif record.get("scope_id"):
                scope = self.get(record["scope_id"])
                if scope and scope["case_id"] == request.case_id:
                    return True
            elif identifier in self.case_ads[request.case_id]:
                return True
        return False


def compare_rate(value, request):
    limit = Fraction(request.secondary_limit_pct)
    return value <= limit if request.secondary_operator == "<=" else value >= limit


def audit_creative(check, delivery, citations, request, records):
    errors = []
    source_ids = check["segment_ids"]
    visible = []
    for source in source_ids:
        record = records.get(source)
        if source not in citations or not records.check_ref(source, request) or (
            not record or record.get("delivery_id") != delivery["delivery_id"] or "segment_start_ms" not in record
        ):
            errors.append(f"Creative window has invalid segment evidence {source}.")
        else:
            visible.append(record)
    intervals = sorted((s["segment_start_ms"], s["segment_end_ms"]) for s in visible)
    inferred = None
    if intervals:
        left, right = intervals[0]
        for start, end in intervals[1:]:
            if start > right:
                errors.append(f"Creative window for {delivery['delivery_id']} has a gap.")
            right = max(right, end)
        inferred = [left, right]
    if inferred != check["window_ms"]:
        errors.append(f"Creative window does not match the served segment reports for {delivery['delivery_id']}.")

    ad = records.get(delivery["ad_id"])
    for fact in check["facts"]:
        source, position = fact["source_id"], fact["at_ms"]
        if source not in citations:
            errors.append(f"Missing citation for creative evidence {source}.")
        if source == delivery["ad_id"] and fact["cue"] == "served_copy" and position is None:
            continue
        if source not in ad["media_path"].splitlines() or not records.serves_creative_fact(source, fact["cue"], position):
            errors.append(f"Creative evidence differs from the reviewed asset for {delivery['delivery_id']}.")
        if position is not None and not any(start <= position < end for start, end in intervals):
            errors.append(f"Creative timestamp is outside the served footage for {delivery['delivery_id']}.")
    return errors


def audit(request, plan, trace, records):
    errors, review = [], list(trace.get("review", ()))
    cutoff = request.as_of.isoformat()
    if trace.get("as_of") != cutoff:
        errors.append("Trace cutoff differs from the request.")
    brief = (records.dataset / trace.get("brief", "")).resolve()
    if not brief.is_relative_to(records.dataset.resolve() / "campaign_briefs") or (
        not brief.is_file() or f"`{request.campaign_id}`" not in brief.read_text(encoding="utf-8")
    ):
        errors.append("Trace does not identify the request's brief.")

    candidates = {(c["scope_id"], c["ad_id"]): c for c in trace["candidates"]}
    metrics = {(m["scope"]["scope_id"], m["ad_variant_id"]): m for m in plan["decision_metrics_json"]}
    if metrics.keys() != candidates.keys() or len(metrics) != len(plan["decision_metrics_json"]):
        errors.append("Metrics and traced candidates differ.")
    refs = {ref["source_id"] for ref in plan["evidence_refs_json"]}
    for identifier in sorted(refs):
        if not records.check_ref(identifier, request):
            errors.append(f"Invalid, out-of-scope or late reference {identifier}.")

    for key, candidate in candidates.items():
        ids = candidate["delivery_ids"]
        if any(not records.check_ref(identifier, request) or (
            records.get(identifier)["scope_id"], records.get(identifier)["ad_id"]
        ) != key for identifier in ids):
            errors.append(f"Delivery joins are inconsistent for {key}.")
            continue
        expected_outcomes, expected_secondary = records.latest_ids(cutoff, ids, request)
        if set(candidate["outcome_ids"]) != expected_outcomes or set(candidate["secondary_ids"]) != expected_secondary:
            errors.append(f"Trace cites the wrong report snapshot for {key}.")
        cited = {*ids, *expected_outcomes, *expected_secondary}
        if candidate["limit_id"]:
            cited.add(candidate["limit_id"])
        if not cited.issubset(refs):
            errors.append(f"Missing citations behind {key}.")
        for check in candidate.get("creative", ()):
            delivery_id = check["delivery_id"]
            if delivery_id not in ids:
                errors.append(f"Creative evidence is linked to the wrong delivery for {key}.")
                continue
            errors.extend(audit_creative(check, records.get(delivery_id), refs, request, records))

        metric = metrics.get(key, {})
        secondary, primary = metric.get("secondary", {}), metric.get("primary", {})
        if secondary.get("status") == "confirmed":
            selections = [records.get(rid) for rid in expected_secondary]
            complete = all(s["numerator"] is not None and (not s["settles_on"] or s["settles_on"] <= cutoff) for s in selections)
            denominator = sum(s["denominator"] or 0 for s in selections)
            if not complete or not denominator or len(selections) != len(ids):
                errors.append(f"Unsettled or incomplete secondary counts marked confirmed for {key}.")
            else:
                value = Fraction(100 * sum(s["numerator"] for s in selections), denominator)
                if secondary.get("value") is None or abs(value - Fraction(str(secondary["value"]))) > TOLERANCE:
                    errors.append(f"Secondary arithmetic differs from the reports for {key}.")
                if secondary.get("meets_limit") is not compare_rate(value, request):
                    errors.append(f"Secondary limit check differs from the reports for {key}.")
        if primary.get("status") == "confirmed":
            selections = [records.get(rid) for rid in expected_outcomes]
            if len(selections) != len(ids) or any(
                s["count"] is None or s["settles_on"] and s["settles_on"] > cutoff for s in selections
            ):
                errors.append(f"Unsettled or incomplete qualifying counts marked confirmed for {key}.")
            else:
                expected_count = sum(s["count"] for s in selections)
                spend = sum(decimal(records.get(identifier)["spend_usd"]) for identifier in ids)
                if metric.get("qualifying_outcomes") != expected_count or decimal(metric.get("spend_usd")) != spend:
                    errors.append(f"Qualifying count or historical spend differs for {key}.")
                if request.objective == "cost_per_outcome" and expected_count:
                    actual = primary.get("value")
                    if actual is None or abs(Fraction(spend) / expected_count - Fraction(str(actual))) > TOLERANCE:
                        errors.append(f"Cost per outcome differs from the reports for {key}.")
                if request.objective == "max_confirmed_outcomes" and primary.get("value") != expected_count:
                    errors.append(f"Primary count differs from the reports for {key}.")
        if secondary.get("status") == "pending" and (
            secondary.get("value") is not None or secondary.get("meets_limit") is not None
        ):
            errors.append(f"Pending secondary status exposes a rate or decision for {key}.")

    total_spend = Decimal(0)
    scope_totals = defaultdict(Decimal)
    funded = set()
    forecasts = []
    for allocation in plan["allocations_json"]:
        scope = allocation["scope"]["scope_id"]
        ad = allocation["ad_variant_id"]
        key = scope, ad
        amount = decimal(allocation["allocation_usd"])
        if amount is None or amount <= 0 or key in funded:
            errors.append(f"Invalid or duplicate allocation for {key}.")
            continue
        total_spend += amount
        scope_totals[scope] += amount
        funded.add(key)
        placement, variant = records.get(scope), records.get(ad)
        if (
            not placement or placement["case_id"] != request.case_id or not placement["eligible"]
            or not variant or variant["campaign_id"] != request.campaign_id or variant["ad_source"] != "campaign"
            or ad not in records.scope_ads[scope] or not candidates.get(key)
        ):
            errors.append(f"Ineligible or unsupported allocation for {key}.")
        if any(check["status"] != "approved" for check in candidates.get(key, {}).get("creative", ())):
            errors.append(f"Creative clearance is unresolved or failed for {key}.")
        quotes = [
            row for row in records.limits[key] if row["reported_on"] <= cutoff and row["effective_on"] <= cutoff
        ]
        if quotes:
            latest = max(quotes, key=lambda r: (r["reported_on"], r["effective_on"], int(r["limit_id"].split("_")[-1])))
            if amount > decimal(latest["max_spend_usd"]) or latest["remaining_capacity"] == 0:
                errors.append(f"Current ad cap exceeded for {key}.")
        metric = metrics.get(key, {})
        forecast = metric.get("booking_forecast", {})
        if forecast.get("status") == "projected" and "secondary_numerator" in forecast:
            forecasts.append(forecast)
            if decimal(forecast["booking_usd"]) != amount:
                errors.append(f"Fixed partial booking for {key}.")
        elif metric.get("secondary", {}).get("meets_limit") is not True:
            errors.append(f"No established secondary clearance for {key}.")

    if forecasts:
        if len(forecasts) != len(funded):
            errors.append("The signed rollout mixes forecast and regular bookings.")
        numerator = sum(row["secondary_numerator"] for row in forecasts)
        denominator = sum(row["secondary_denominator"] for row in forecasts)
        if not denominator or not compare_rate(Fraction(100 * numerator, denominator), request):
            errors.append("The signed rollout exceeds the aggregate secondary limit.")
        market_cap = re.search(r"(\d+(?:\.\d+)?)% uninstall cap in every funded market", request.question)
        if market_cap and any(
            Fraction(100 * row["secondary_numerator"], row["secondary_denominator"]) > Fraction(market_cap[1])
            for row in forecasts
        ):
            errors.append("A funded market exceeds its separate cap.")

    for scope, total in scope_totals.items():
        placement = records.get(scope)
        if placement and placement["max_spend_usd"] is not None and total > decimal(placement["max_spend_usd"]):
            errors.append(f"Scope cap exceeded for {scope}.")
    balance = decimal(plan["unallocated_budget_usd"])
    if balance is None or balance < 0 or total_spend + balance != request.budget_usd:
        errors.append("Allocations plus unallocated budget do not equal the request budget.")
    shared = re.search(r"shared cap covers (ad_\d+) and (ad_\d+) together", request.question)
    if shared:
        terms = re.findall(r"shared cap published and effective on (\d{4}-\d{2}-\d{2}) (?:was|is) \$(\d+(?:\.\d+)?)", request.question)
        active = sorted((published, Decimal(amount)) for published, amount in terms if published <= cutoff)
        if active:
            shared_total = sum(decimal(row["allocation_usd"]) for row in plan["allocations_json"]
                               if row["ad_variant_id"] in shared.groups())
            if shared_total > active[-1][1]:
                errors.append("Signed shared cap exceeded.")

    for comparison in plan["comparisons_json"]:
        if comparison.get("status") == "analyzed":
            comparison_id = comparison.get("comparison_id")
            known_arms = {
                r["arm_id"] for r in records.sources.get(comparison_id, ())
                if r["reported_on"] <= cutoff and records.check_ref(r["delivery_id"], request)
            }
            if comparison_id not in refs or set(comparison["arms"]) != known_arms or len(known_arms) < 2:
                errors.append(f"Completed comparison {comparison_id} does not cover its recorded arms.")
        elif comparison.get("status") == "proposed":
            if "estimated_cost_usd" in comparison:
                cost = decimal(comparison["estimated_cost_usd"])
                if decimal(comparison.get("available_for_test_usd")) != balance or comparison.get("fits_budget") is not (cost <= balance):
                    errors.append("Test budget is inconsistent with the rollout balance.")
            if "result_date" in comparison and comparison.get("fits_deadline") is not (
                comparison["result_date"] <= comparison["result_deadline"]
            ):
                errors.append("Test deadline check disagrees with the quoted result date.")
        else:
            errors.append("Invalid comparison status.")

    semantic = (
        r"\b(?:benchmark|peer creative|largest number|stress-test|counterfactual|new creative|timestamp|"
        r"creative edit|what to test|signed test inventory|signed production note|signed New York placement quote)\b"
    )
    if re.search(semantic, request.question, re.IGNORECASE):
        review.append("Review the requested qualitative claim or scenario against the brief and cited evidence.")
    if re.search(r"\brecommend|\bpropose|\bdesign", request.question, re.I) and "test" in request.question.lower():
        if not any(x["status"] == "proposed" for x in plan["comparisons_json"]):
            review.append("The requested test needs a design or a case-specific reason to defer it.")
    if not plan["rationale"].strip():
        errors.append("Missing decision rationale.")
    if errors:
        return "FAIL", errors
    if review:
        return "REVIEW", list(dict.fromkeys(review))
    return "PASS", [f"Checked {len(candidates)} candidate traces, {len(refs)} citations, and {len(funded)} funded placements."]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=Path("dataset"))
    parser.add_argument("--requests", type=Path)
    parser.add_argument("--output", type=Path, default=Path("output.csv"))
    parser.add_argument("--traces", type=Path, required=True)
    parser.add_argument("--report", type=Path, default=Path("evaluation/evaluation.md"))
    parser.add_argument("--usage", type=Path, default=Path("evaluation/usage_report.md"))
    args = parser.parse_args()

    requests = read_requests(args.requests or args.dataset / "marketing_requests.csv")
    plans = read_csv(args.output)
    with args.traces.open(encoding="utf-8") as handle:
        traces = index(json.loads(line) for line in handle)
    expected = {request.case_id for request in requests}
    if plans.keys() != expected or traces.keys() != expected:
        raise ValueError("CSV and trace case IDs must each match the request set")
    records = Records(args.dataset)
    results = [(r.case_id, *audit(r, plans[r.case_id], traces[r.case_id], records)) for r in requests]
    totals = {key: sum(status == key for _, status, _ in results) for key in ("PASS", "REVIEW", "FAIL")}
    lines = [
        "# Evaluation", "",
        "PASS covers the implemented deterministic checks. REVIEW marks a case needing qualitative review.",
        "", f"{len(results)} cases. {totals['PASS']} pass, {totals['REVIEW']} review, {totals['FAIL']} fail.", "",
    ]
    lines.extend(f"- `{case_id}` **{status}**. {' '.join(reasons)}" for case_id, status, reasons in results)
    atomic_write(args.report, lambda handle: handle.write("\n".join(lines) + "\n"))

    model_calls = [call for trace in traces.values() for call in trace["model_calls"]]
    usage_groups = defaultdict(list)
    for call in model_calls:
        usage_groups[(call.get("provider", "unknown"), call.get("model", "unknown"))].append(call)
    input_total = sum(call.get("input_tokens") or 0 for call in model_calls)
    output_total = sum(call.get("output_tokens") or 0 for call in model_calls)
    known_costs = [call["estimated_cost_usd"] for call in model_calls if call.get("estimated_cost_usd") is not None]
    complete_cost = len(known_costs) == len(model_calls)
    total_cost = sum(known_costs) if complete_cost else None
    table = ["| Provider | Model | Calls | Input tokens | Output tokens |", "| --- | --- | ---: | ---: | ---: |"]
    table.extend(f"| {provider} | {model} | {len(calls)} | {sum(c.get('input_tokens') or 0 for c in calls)} | {sum(c.get('output_tokens') or 0 for c in calls)} |"
                 for (provider, model), calls in sorted(usage_groups.items()))
    if not model_calls:
        table.append("| — | — | 0 | 0 | 0 |")
    cost_total_text = f"${total_cost:.6f}" if total_cost is not None else "unavailable; configure token rates"
    cost_average_text = f"${total_cost / len(requests):.6f}" if total_cost is not None and requests else "unavailable; configure token rates"
    usage = (
        "# Token usage and cost\n\n"
        f"The run processed {len(requests)} requests and made {len(model_calls)} model calls.\n\n"
        + "\n".join(table) + "\n\n"
        f"Total tokens {input_total + output_total}. Average tokens per request {(input_total + output_total) / len(requests) if requests else 0:.2f}. "
        f"Estimated total cost USD {cost_total_text}. Estimated cost per request USD {cost_average_text}.\n"
    )
    atomic_write(args.usage, lambda handle: handle.write(usage))
    print(f"Reviewed {len(results)} cases. {totals}")
    return 1 if totals["FAIL"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
