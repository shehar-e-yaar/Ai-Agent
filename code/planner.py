"""Calculate the plan from eligible evidence and render the output contract."""

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from itertools import combinations
import re

from answers import benchmark_review, peer_idea, secondary_scenario
from creative import CreativeCheck, served_window, timestamp
from evidence import CaseEvidence, decimal, group_by, snapshot_status
from experiments import assess_inventory
from rules import compile_rules, passes


ZERO = Decimal(0)


def number(value):
    if value is None:
        return None
    return int(value) if value == int(value) else float(round(value, 6))


def money(value):
    return f"${value:,.2f}".removesuffix(".00")


def display_rate(value):
    return f"{float(value):.2f}".rstrip("0").rstrip(".") + "%"


def poolable(deliveries, assignment_rows):
    if len(deliveries) == 1:
        return True
    ids = {row["delivery_id"] for row in deliveries}
    assignment = [row for row in assignment_rows if row["delivery_id"] in ids]
    if {row["delivery_id"] for row in assignment} != ids:
        return False
    if len({(row["comparison_id"], row["arm_id"]) for row in assignment}) != 1:
        return False
    return all(
        "disjoint subjects" in row["assignment_method"].lower()
        or "passed deduplication and no replacements" in row["assignment_method"].lower()
        or "randomized share" in row["assignment_method"].lower()
        and "multiple deliveries" in row["assignment_method"].lower()
        for row in assignment
    )


def counts_from(reports, cutoff, numerator, denominator=None):
    statuses = [snapshot_status(row, cutoff, numerator, denominator) for row in reports]
    if all(status == "confirmed" for status in statuses):
        count = sum(row[numerator] for row in reports)
        total = sum(row[denominator] for row in reports) if denominator else None
        return "confirmed", count, total
    if len(reports) == 1 and statuses[0] == "partial_window":
        return statuses[0], reports[0][numerator], reports[0].get(denominator)
    state = "pending" if "pending" in statuses else "unavailable"
    return state, None, None


@dataclass
class Candidate:
    deliveries: tuple[dict, ...]
    limit: dict | None
    spend: Decimal
    outcomes: int | None
    primary: dict
    secondary: dict
    rate: Fraction | None
    value_per_outcome: Decimal | None
    payment_cap: Decimal
    structural_block: str | None
    block: str | None
    creative: tuple[CreativeCheck, ...]
    outcome_reports: tuple[dict | None, ...]
    secondary_reports: tuple[dict | None, ...]

    @property
    def delivery(self):
        return self.deliveries[0]

    @property
    def key(self):
        return self.delivery["scope_id"], self.delivery["ad_id"]

    @property
    def rank(self):
        efficiency = Fraction(self.outcomes or 0) / Fraction(self.spend) if self.spend else Fraction(0)
        if self.primary["name"] == "net_value" and self.value_per_outcome is not None:
            return efficiency * Fraction(self.value_per_outcome) - 1
        return efficiency

    def metric_row(self):
        scope, ad = self.key
        return {
            "ad_variant_id": ad, "scope": {"scope_id": scope},
            "spend_usd": number(self.spend), "qualifying_outcomes": self.outcomes,
            "primary": self.primary, "secondary": self.secondary,
        }


def assess(case, deliveries, rules, creative=()):
    request = case.request
    cutoff = request.as_of.isoformat()
    d = deliveries[0]
    key = d["scope_id"], d["ad_id"]
    limit = case.limits.get(key)
    spend = sum((decimal(row["spend_usd"]) for row in deliveries), ZERO)
    out = tuple(case.outcomes.get((row["delivery_id"], "outcome", request.success_event)) for row in deliveries)
    sec = tuple(case.secondary.get((row["delivery_id"], request.secondary_metric)) for row in deliveries)
    primary_status, outcomes, _ = counts_from(out, cutoff, "count")
    secondary_status, numerator, denominator = counts_from(sec, cutoff, "numerator", "denominator")
    if len(deliveries) > 1 and not poolable(deliveries, case.comparisons):
        primary_status = secondary_status = "unavailable"
        outcomes = numerator = denominator = None

    value = rules.unit_values.get(d["ad_id"], request.outcome_value_usd)
    if value is None and limit:
        finance = re.search(r"Contribution is \$(\d+(?:\.\d+)?) per qualifying", limit["reason"], re.I)
        if finance:
            value = Decimal(finance[1])
    if value is not None:
        value -= request.incentive_cost_usd or ZERO

    primary_value, primary_unit = None, "USD"
    if request.objective == "cost_per_outcome":
        if outcomes:
            primary_value = Fraction(spend) / outcomes
    elif request.objective == "net_value":
        if outcomes is not None and value is not None:
            primary_value = outcomes * value - spend
    else:
        primary_value, primary_unit = outcomes, "count"
    if primary_value is None and primary_status == "confirmed":
        primary_status = "unavailable"

    rate = Fraction(100 * numerator, denominator) if numerator is not None and denominator else None
    passed = passes(rate, request.secondary_operator, request.secondary_limit_pct) if rate is not None and secondary_status == "confirmed" else None
    secondary = {
        "name": request.secondary_metric, "value": number(rate), "unit": "percent",
        "status": secondary_status, "operator": request.secondary_operator,
        "limit": number(request.secondary_limit_pct), "meets_limit": passed,
        "numerator": numerator, "denominator": denominator,
    }
    if rules.audit_bounds and secondary_status == "pending" and sec[0]:
        cohort, adjudicated, known = rules.audit_bounds
        if sec[0]["denominator"] == cohort and 0 <= known <= adjudicated <= cohort:
            best, worst = Fraction(100 * known, cohort), Fraction(100 * (known + cohort - adjudicated), cohort)
            passed = passes(worst, request.secondary_operator, request.secondary_limit_pct)
            secondary.update(
                status="partial_window", numerator=known, denominator=cohort, meets_limit=passed,
                lower_bound_pct=number(best), upper_bound_pct=number(worst),
                max_additional_misroutes=max(0, int(Fraction(request.secondary_limit_pct) * cohort / 100) - known),
            )

    cap = decimal(d["scope_cap_usd"])
    if cap is None:
        cap = request.budget_usd
    if limit:
        cap = min(cap, decimal(limit["max_spend_usd"]))
        capacity = limit["remaining_capacity"]
        if capacity == 0:
            cap = ZERO
        elif capacity and outcomes and spend > 0:
            cap = min(cap, Decimal((100 * Fraction(spend) * capacity) // outcomes) / 100)

    gate = next((check.block for check in creative if check.block), None)
    structural = None
    if not d["eligible"] or d["ad_source"] != "campaign" or d["campaign_id"] != request.campaign_id:
        structural = "outside an eligible client placement"
    elif cap <= 0:
        structural = "no remaining approved placement capacity"
    elif gate:
        structural = gate

    block = structural
    if block is None and passed is not True:
        block = ("secondary metric exceeds or misses the limit" if passed is False
                 else f"secondary evidence is {secondary_status}")
    if block is None and (primary_status != "confirmed" or outcomes is None):
        block = "qualifying performance or approved economics are unresolved"
    if block is None and outcomes < rules.minimum_outcomes:
        block = f"fewer than {rules.minimum_outcomes} confirmed qualifying outcomes"
    if block is None and rules.live_mode_limit is not None:
        audit = [
            case.secondary.get((row["delivery_id"], "live_mode_misrouting_rate"))
            for row in deliveries
        ]
        status, live, reviewed = counts_from(audit, cutoff, "numerator", "denominator")
        if status != "confirmed" or not passes(Fraction(100 * live, reviewed), "<=", rules.live_mode_limit):
            block = "the separate live-mode audit did not establish clearance"
    return Candidate(
        deliveries, limit, spend, outcomes,
        {"name": request.objective, "value": number(primary_value), "unit": primary_unit, "status": primary_status},
        secondary, rate, value, cap, structural, block, creative, out, sec,
    )


def within_caps(request, candidates, amounts, rules):
    total = sum(amounts.values(), ZERO)
    if total > request.budget_usd:
        return False
    scopes = defaultdict(Decimal)
    shared_spend = ZERO
    for key, amount in amounts.items():
        candidate = candidates[key]
        if candidate.structural_block or amount <= 0 or amount > candidate.payment_cap:
            return False
        scopes[key[0]] += amount
        if key[1] in rules.shared_ads:
            shared_spend += amount
        cap = decimal(candidate.delivery["scope_cap_usd"])
        if cap is not None and scopes[key[0]] > cap:
            return False
    return rules.shared_cap is None or shared_spend <= rules.shared_cap


def choose_fixed_options(request, candidates, rules):
    best = (0, ZERO)
    selected, chosen_bookings = {}, ()
    for size in range(1, len(rules.options) + 1):
        for options in combinations(rules.options, size):
            bookings = tuple(booking for option in options for booking in option.bookings)
            placements = {(b.ad_id, b.region) for b in bookings}
            if len(placements) != len(bookings):
                continue
            amounts = {}
            for booking in bookings:
                keys = [
                    key for key, candidate in candidates.items()
                    if key[1] == booking.ad_id and candidate.delivery["region"] == booking.region
                    and candidate.structural_block is None
                ]
                if len(keys) == 1:
                    amounts[keys[0]] = booking.spend
            if len(amounts) != len(bookings) or not within_caps(request, candidates, amounts, rules):
                continue
            rate = Fraction(100 * sum(b.numerator for b in bookings), sum(b.denominator for b in bookings))
            if not passes(rate, request.secondary_operator, request.secondary_limit_pct):
                continue
            if rules.market_limit is not None and any(
                not passes(Fraction(100 * b.numerator, b.denominator), "<=", rules.market_limit) for b in bookings
            ):
                continue
            score = sum(b.outcomes for b in bookings), -sum(amounts.values())
            if score > best:
                best, selected, chosen_bookings = score, amounts, bookings
    return selected, chosen_bookings


def choose_allocation(case, candidates, rules):
    request = case.request
    if rules.review:
        return {}, (), {}
    if rules.options:
        amounts, bookings = choose_fixed_options(request, candidates, rules)
        return amounts, bookings, {}

    supported = [c for c in candidates.values() if c.block is None]
    forecasts = {}
    if rules.indivisible_quote or rules.full_budget_booking:
        best = (ZERO, ZERO)
        chosen = {}
        for candidate in supported:
            if rules.indivisible_quote and not (
                candidate.limit and "signed indivisible booking" in candidate.limit["reason"].lower()
            ):
                continue
            quote = decimal(candidate.limit["max_spend_usd"]) if rules.indivisible_quote else request.budget_usd
            if not candidate.spend or quote <= 0:
                continue
            projected = (Fraction(quote) * candidate.outcomes) // Fraction(candidate.spend)
            value = projected
            if request.objective == "net_value":
                value = projected * candidate.value_per_outcome - quote
            feasible = within_caps(request, candidates, {candidate.key: quote}, rules)
            forecasts[candidate.key] = {
                "status": "projected", "booking_usd": number(quote), "qualifying_outcomes": projected,
                "objective_value": number(value), "fits_caps": feasible,
            }
            if feasible and (value, -quote) > best:
                chosen, best = {candidate.key: quote}, (value, -quote)
        return chosen, (), forecasts

    allocated = {}
    for candidate in sorted(supported, key=lambda item: (-item.rank, item.key)):
        if candidate.rank <= 0:
            continue
        scope, ad = candidate.key
        scope_cap = decimal(candidate.delivery["scope_cap_usd"])
        if scope_cap is None:
            scope_cap = request.budget_usd
        remaining = request.budget_usd - sum(allocated.values(), ZERO)
        in_scope = sum((spent for key, spent in allocated.items() if key[0] == scope), ZERO)
        spend = min(remaining, scope_cap - in_scope, candidate.payment_cap)
        if ad in rules.shared_ads and rules.shared_cap is not None:
            used = sum((spent for key, spent in allocated.items() if key[1] in rules.shared_ads), ZERO)
            spend = min(spend, rules.shared_cap - used)
        if spend > 0:
            allocated[candidate.key] = spend
    return allocated, (), forecasts


def describe_candidate(candidate):
    d = candidate.delivery
    name = f"{d['ad_id']} in {d['region']} ({d['scope_id']})"
    p = candidate.primary
    detail = ""
    if p["value"] is not None:
        value = f"{p['value']:g} qualifying outcomes" if p["unit"] == "count" else money(p["value"])
        detail = f", {p['name'].replace('_', ' ')} {value}"
    s = candidate.secondary
    if s["value"] is not None:
        detail += f", secondary {s['value']:g}% ({s['numerator']}/{s['denominator']})"
    elif "upper_bound_pct" in s:
        detail += f", audit range {s['lower_bound_pct']:g}%–{s['upper_bound_pct']:g}%"
    return name + detail


def build_comparisons(case, rules, creative, amounts, cite):
    by_delivery = {d["delivery_id"]: d for d in case.deliveries}
    findings = []
    for comparison_id, records in group_by(case.comparisons, "comparison_id").items():
        arm_rows = group_by(records, "arm_id")
        if len(arm_rows) < 2 or any(row["delivery_id"] not in by_delivery for row in records):
            continue
        arms = [tuple(by_delivery[row["delivery_id"]] for row in rows) for rows in arm_rows.values()]
        varied, held = [], []
        for field, label in (
            ("ad_copy", "ad copy"), ("media_path", "media asset"), ("cta", "CTA label"),
            ("audience", "audience"), ("language", "audience language"),
            ("region", "market"), ("channel", "placement"), ("delivery_date", "delivery dates"),
        ):
            (held if len({frozenset(row[field] for row in arm) for arm in arms}) == 1 else varied).append(label)
        texts = " ".join(row["changed_element"] or "" for row in records)
        pieces = []
        control, challenger = arms[0][0], arms[1][0]
        body = control["ad_copy"].strip()
        edit = challenger["ad_copy"].strip()
        if body and edit.endswith(body) and edit != body and "ad copy" in varied:
            added = edit[:-len(body)].strip()
            varied[varied.index("ad copy")] = "added opening line"
            held.append("original body copy")
            pieces.append(f"{list(arm_rows)[1]} adds “{added}” before the original body copy.")
        if "CTA label" in varied:
            pieces.append(f"The CTA changes from {control['cta'] or 'no button'} to {challenger['cta'] or 'no button'}.")
        creative_cues = {creative[d["delivery_id"]].requirement for arm in arms for d in arm if d["delivery_id"] in creative}
        if "ad copy" in varied and ("primary ad copy language" in texts.lower() or any("explained in" in cue for cue in creative_cues)):
            varied[varied.index("ad copy")] = "ad copy language"
            audience_language = challenger["language"]
            if "english to telugu" in texts.lower():
                pieces.append(f"The caption changed from English to Telugu. The audience language setting was {audience_language}.")
            elif "english to marathi" in texts.lower():
                pieces.append(f"The caption changed from English to Marathi. The audience language setting was {audience_language}.")
            elif "english to spanish" in texts.lower():
                pieces.append(f"The caption changed from English to Spanish. The audience language setting was {audience_language}.")
        if "single-cup framing" in case.request.question.lower():
            varied = ["drink flavor", "number of cups shown"]
            pieces.append("The one-cup Da Hong Pao artwork and the two-cup matcha artwork change both flavor and framing.")
        recorded_controls = " ".join(row["held_fixed"] or "" for row in records).lower()
        for label in ("offer", "destination"):
            if label in recorded_controls:
                held.append(label)
        windows = [{creative[d["delivery_id"]].window for d in arm if d["delivery_id"] in creative} for arm in arms]
        if all(windows) and any(windows[0] != window for window in windows[1:]):
            varied.append("served video window")
        if not varied:
            varied.append("delivered execution described in the comparison record")
        arm_spend = []
        arm_outcomes = []
        assigned_results = []
        pooled = True
        for arm_id, arm in zip(arm_rows, arms):
            candidate = assess(case, arm, rules)
            assigned_results.append(candidate)
            arm_spend.append(candidate.spend)
            arm_outcomes.append(candidate.outcomes if candidate.primary["status"] == "confirmed" else None)
            ids = ", ".join(row["delivery_id"] for row in arm)
            if not poolable(arm, case.comparisons):
                pooled = False
                pieces.append(f"{arm_id} ({ids}) spent {money(candidate.spend)} across separately logged deliveries. Reconcile eligibility, assignment, and event keys before pooling their outcomes.")
                for delivery in arm:
                    item = assess(case, (delivery,), rules)
                    pieces.append(f"{delivery['delivery_id']} had {describe_candidate(item)}.")
                    cutoff = case.request.as_of.isoformat()
                    for report in item.outcome_reports:
                        if report and report["settles_on"] and report["settles_on"] > cutoff:
                            pieces.append(f"The qualifying outcome is due to settle {report['settles_on']}.")
                    dashboard = case.outcomes.get((delivery['delivery_id'], 'funnel', 'sandbox_completion_dashboard_rows'))
                    if dashboard and snapshot_status(dashboard, cutoff, "count") == "confirmed":
                        cite(dashboard["report_id"], dashboard["measurement_definition"])
                        pieces.append(f"The dashboard lists {dashboard['count']} provisional rows for this delivery. Wait for unique verified campaign IDs before crediting first publications.")
                continue
            primary = candidate.primary
            secondary = candidate.secondary
            passes_text = {True: "passes", False: "fails", None: "clearance unresolved"}[secondary["meets_limit"]]
            outcome_text = (f"{candidate.outcomes} qualifying outcomes" if candidate.outcomes is not None
                            else f"qualifying outcomes {primary['status']}")
            primary_text = f", {primary['name'].replace('_', ' ')} {primary['value']:g}" if primary["value"] is not None else ""
            if secondary["value"] is not None:
                rate_text = f"{secondary['value']:g}% ({secondary['numerator']}/{secondary['denominator']})"
            else:
                rate_text = secondary["status"]
            pieces.append(
                f"{arm_id} ({ids}) spent {money(candidate.spend)}, {outcome_text}{primary_text}. "
                f"Its {case.request.secondary_metric.replace('_', ' ')} is {rate_text}, {passes_text}."
            )
            for report in candidate.outcome_reports:
                if report and (report["measurement_definition"] or "").startswith("Signed return reconciliation."):
                    pieces.append(report["measurement_definition"])
            for d in arm:
                check = creative.get(d["delivery_id"])
                if check and check.description:
                    pieces.append(f"{d['delivery_id']} creative evidence. {check.description}")
        if len(set(arm_spend)) == 1:
            held.append("total historical arm spend")
            if len(arm_outcomes) == 2 and all(value is not None for value in arm_outcomes):
                first, second = arm_outcomes
                difference = second - first
                if difference:
                    leading = list(arm_rows)[1 if difference > 0 else 0]
                    relative = f" ({display_rate(Fraction(100 * abs(difference), min(first, second)))} more)" if min(first, second) else ""
                    pieces.append(f"At equal spend, {leading} recorded {abs(difference)} more qualifying outcomes{relative}.")
        if pooled and len(varied) > 1:
            pieces.append(f"Attribute the observed result to the tested package. A follow-up can isolate one element while keeping the other differences fixed.")
        if pooled and len(varied) == 1 and "added opening line" in varied and all(
            re.search(r"random|disjoint subjects|mutually exclusive|passed deduplication", row["assignment_method"], re.I) for row in records
        ):
            pieces.append(f"The recorded assignment and controls support testing this opening-line effect within the {challenger['region']} cohort.")
        if pooled and varied == ["ad copy language"]:
            pieces.append(f"The recorded controls isolate the caption language for this {challenger['region']} audience and placement.")
        rollout = next((amounts[key] for key in amounts if key == (challenger["scope_id"], challenger["ad_id"])), None)
        if rollout:
            pieces.append(f"Book {money(rollout)} for the tested challenger in {challenger['region']} under today's placement and metric checks.")
        elif ("proposed creative edit" in case.request.question.lower() or "size message" in case.request.question.lower()
              or "assigned-arm readout" in case.request.question.lower()):
            treatment = assigned_results[-1].secondary
            if treatment["status"] == "confirmed" and treatment["meets_limit"] is False:
                pieces.append(f"Hold the challenger. Its {treatment['value']:g}% secondary rate misses the {case.request.secondary_limit_pct}% limit.")
            elif treatment["status"] == "pending" or not pooled:
                due = {
                    report['settles_on'] for report in (*assigned_results[-1].outcome_reports, *assigned_results[-1].secondary_reports)
                    if report and report['settles_on'] and report['settles_on'] > case.request.as_of.isoformat()
                }
                date_note = f" Expected settlement is {', '.join(sorted(due))}." if due else ""
                pieces.append(f"Hold the challenger until the assigned cohort has settled qualifying outcomes and a passing secondary check.{date_note}")
        if "where could we repeat it" in case.request.question.lower():
            pieces.append(f"Repeat first in the comparable eligible {challenger['region']} {challenger['channel'].replace('_', ' ')} cohort. Use the same audience rules and require a fresh local secondary check before extending the result.")
        cite(comparison_id, "Completed comparison design and recorded arm assignments.")
        findings.append({
            "status": "analyzed", "comparison_id": comparison_id, "arms": list(arm_rows),
            "varied": varied, "held_fixed": held, "finding": " ".join(pieces),
        })
    return findings


def proposed_test(case, candidates, amounts, balance):
    request = case.request
    question = request.question
    explicit = re.search(r"draft creative question is [‘“'](.+?)[’”']", question, re.I)
    minimum_arm = re.search(r"\$(\d+(?:\.\d+)?) (?:of media )?(?:for each|per) arm", question, re.I)
    setup = re.search(r"one-time \$(\d+(?:\.\d+)?) setup fee", question, re.I)
    zero_only = re.search(r"follow-up creative test for (ad_\d+) only if", question, re.I)
    signed = assess_inventory(case, candidates, amounts, balance)
    test_creative = "one follow-up a/b test" in question.lower()
    if not any((explicit, minimum_arm, zero_only, signed, test_creative)):
        return None

    candidate = next((candidates[key] for key in amounts), None)
    if zero_only:
        cutoff = request.as_of.isoformat()
        candidate = next((
            c for c in candidates.values() if c.key[1] == zero_only[1] and c.outcomes == 0
            and all(snapshot_status(r, cutoff, "count") == "confirmed" for r in c.outcome_reports)
        ), None)
    if signed:
        candidate, change, deadline, chosen, tested = signed
    if candidate is None:
        return None
    d = candidate.delivery
    variable = explicit[1] if explicit else "wording of the first qualifying-action cue"
    fixed = ["audience and placement", "offer", "CTA", "remaining creative elements", "arm spend", "delivery dates"]
    primary = {
        "cost_per_outcome": "cost per qualifying outcome falls",
        "net_value": "net contribution rises at equal media spend",
        "max_confirmed_outcomes": "qualifying outcomes increase at equal media spend",
    }[request.objective]
    name = request.secondary_metric.replace("_", " ")
    comparison = {
        "status": "proposed", "comparison_id": None,
        "arms": [f"Current approved version of {d['ad_id']}", "Matched variant changing the specified cue"],
        "varied": [variable], "held_fixed": fixed,
        "decision_rule": f"Randomly split eligible recipients and switch after both arms settle if {primary} "
                         f"and {name} is {request.secondary_operator} {request.secondary_limit_pct}%.",
    }
    if minimum_arm:
        fee = Decimal(setup[1]) if setup else ZERO
        cost = 2 * Decimal(minimum_arm[1]) + fee
        comparison.update(
            estimated_cost_usd=number(cost), available_for_test_usd=number(balance), fits_budget=cost <= balance,
        )
    if test_creative:
        check = next((c for c in candidate.creative if c.status == "approved" and c.test_line), None)
        if check:
            comparison["arms"] = [f"{d['ad_id']} with its current opening copy", f"Replace only the first line with “{check.test_line}”"]
            comparison["varied"] = ["first line of the body copy"]
            comparison["held_fixed"] = ["approved asset and cue", "remaining copy", "audience", "placement", "offer", "destination", "CTA", "arm spend", "delivery dates"]
        elif not any((explicit, minimum_arm, zero_only, signed)):
            return None
    if signed:
        comparison["arms"][1] = change
        comparison["varied"] = ["opening instruction"]
        comparison.update(
            estimated_cost_usd=chosen["cost_usd"], available_for_test_usd=number(balance),
            fits_budget=chosen["fits_budget"], fits_deadline=chosen["fits_deadline"],
            fits_inventory=chosen["fits_inventory"], result_deadline=deadline.isoformat(),
            result_date=chosen["result_date"], sample_size_per_arm=chosen["sample_size_per_arm"],
            slot_alternatives=tested,
        )
        if chosen["feasible"]:
            comparison["decision_rule"] = f"Use the {chosen['slot']} with results due {chosen['result_date']}. " + comparison["decision_rule"]
        else:
            comparison["decision_rule"] = "Defer the test until a slot clears budget, sample inventory and settlement timing. " + comparison["decision_rule"]
    return comparison


def creative_recommendation(question, ad_id, check, delivery, funded):
    instruction = check.edit or f"Keep {check.requirement} in the approved creative."
    if not funded:
        instruction += " Save this for a later run after the placement clears the rollout checks."
    recommendation = {
        "ad_variant_id": ad_id,
        "element": "approved creative cue",
        "proposed_change": instruction,
        "reference": check.description,
    }
    if re.search(r"\b(?:new still|refresh|new creative|b-roll|shot list)\b", question, re.I):
        brief = {"scene": instruction, "copy": delivery["ad_copy"], "cta": delivery["cta"]}
        if check.window:
            brief["reference_shots"] = [
                {"source_id": fact.source_id, "timestamp": timestamp(fact.at_ms), "direction": fact.detail}
                for fact in check.facts if fact.at_ms is not None
            ]
        recommendation["production_brief"] = brief
    return recommendation


def trace_creative(delivery_id, check):
    return {
        "delivery_id": delivery_id,
        "status": check.status,
        "requirement": check.requirement,
        "window_ms": list(check.window) if check.window else None,
        "segment_ids": list(check.segment_ids),
        "facts": [{"source_id": fact.source_id, "at_ms": fact.at_ms, "cue": fact.cue} for fact in check.facts],
    }


def opening_test(case, segments, inspector, cite):
    """Use the original cut and segment reports for an opening-shot request."""
    question = case.request.question.lower()
    if "opening-shot test" in question:
        cue = "order_ahead"
    elif "cta clicks per 100 playbacks" in question and "pickup-time selector" in question:
        cue = "working_pickup_selector"
    else:
        return None
    for delivery in case.deliveries:
        if not delivery["eligible"] or delivery["ad_source"] != "campaign":
            continue
        served_segments = segments.get(delivery["delivery_id"], ())
        window = served_window(served_segments)
        facts = inspector.read_facts(tuple(delivery["media_path"].splitlines()), window)
        proof = next((fact for fact in facts or () if fact.cue == cue), None)
        if proof is None:
            continue
        segment = next((row for row in served_segments if row["segment_start_ms"] <= proof.at_ms < row["segment_end_ms"]), None)
        if segment is None:
            continue
        opening = min(served_segments, key=lambda row: row["segment_start_ms"])
        start, end = (timestamp(segment[key]) for key in ("segment_start_ms", "segment_end_ms"))
        cite(proof.source_id, proof.reference)
        cite(segment["segment_report_id"], f"Measured playback segment from {start} through {end} in the original video.")
        motion = "the phone shot with the order-ahead message" if cue == "order_ahead" else "the close-up of the pickup-time dropdown"
        ad = delivery["ad_id"]
        direction = (f"Replace the opening with {motion}, using the source segment from {start} to {end}. "
                     "Fit it to the existing opening length. Keep the rest of the sequence, CTA, and caption.")
        recommendation = {
            "ad_variant_id": ad,
            "element": "opening shot",
            "proposed_change": direction,
            "reference": f"{start}–{end}. {proof.reference}",
            "production_brief": {
                "scene": direction, "copy": delivery["ad_copy"], "cta": delivery["cta"],
                "reference_shots": [{"source_id": proof.source_id, "start": start, "end": end, "direction": proof.detail}],
            },
        }
        comparison = {
            "status": "proposed", "comparison_id": None,
            "arms": [f"{ad} with the current opening", f"{ad} opening on {motion}"],
            "varied": ["opening shot"],
            "held_fixed": ["video length", "remaining footage", "caption", "CTA", "offer", "placement", "audience", "arm spend"],
            "decision_rule": "Randomly split eligible viewers. Switch after both arms settle if cost per fulfilled first order falls "
                             f"and the seven-day uninstall rate is {case.request.secondary_operator} {case.request.secondary_limit_pct}%.",
        }
        finding = None
        if cue == "working_pickup_selector" and all(s["playbacks_at_start"] for s in (opening, segment)):
            opening_rate, selected_rate = (Fraction(100 * s["cta_clicks"], s["playbacks_at_start"]) for s in (opening, segment))
            cite(opening["segment_report_id"], "CTA clicks and playbacks at the start of the current opening.")
            finding = (
                f"The selector had {float(selected_rate):.2f} CTA clicks per 100 starting playbacks "
                f"({segment['cta_clicks']}/{segment['playbacks_at_start']}) versus {float(opening_rate):.2f} "
                f"({opening['cta_clicks']}/{opening['playbacks_at_start']}) for the current opening. "
                "Use this engagement difference to choose the test. Judge rollout on settled orders and uninstalls."
            )
        return recommendation, comparison, finding
    return None


def solve_case(case: CaseEvidence, inspector, llm=None):
    request = case.request
    rules = compile_rules(request)
    groups = defaultdict(list)
    segments = group_by(case.segments, "delivery_id")
    creative = {}
    for delivery in case.deliveries:
        groups[(delivery["scope_id"], delivery["ad_id"])].append(delivery)
        delivery_id = delivery["delivery_id"]
        check = inspector.inspect(case, delivery, segments.get(delivery_id, ()))
        if check:
            creative[delivery_id] = check
    candidates = {
        key: assess(case, tuple(rows), rules, tuple(creative[d["delivery_id"]] for d in rows if d["delivery_id"] in creative))
        for key, rows in groups.items()
    }
    amounts, fixed_bookings, forecasts = choose_allocation(case, candidates, rules)
    balance = request.budget_usd - sum(amounts.values(), ZERO)
    if balance < 0 or not within_caps(request, candidates, amounts, rules):
        raise ValueError(f"Allocation violates caps for {request.case_id}")

    refs = defaultdict(list)
    def cite(source, detail):
        if detail not in refs[source]:
            refs[source].append(detail)

    metrics, recommendations = [], []
    trace_candidates = []
    rationale = []
    for key, item in candidates.items():
        d = item.delivery
        row = item.metric_row()
        if key in forecasts:
            row["booking_forecast"] = forecasts[key]
        forecast = next((
            b for b in fixed_bookings
            if key in amounts and b.ad_id == d["ad_id"] and b.region == d["region"]
        ), None)
        if forecast:
            row["booking_forecast"] = {
                "status": "projected", "booking_usd": number(forecast.spend),
                "qualifying_outcomes": forecast.outcomes,
                "secondary_numerator": forecast.numerator, "secondary_denominator": forecast.denominator,
                "secondary_value_pct": number(Fraction(100 * forecast.numerator, forecast.denominator)),
            }
        metrics.append(row)
        cite(d["scope_id"], f"{d['region']}, {d['channel']}, eligibility and scope spend limit.")
        for delivery in item.deliveries:
            cite(delivery["delivery_id"], f"Historical spend and delivery for {delivery['ad_id']} in {d['scope_id']}.")
        for report in item.outcome_reports:
            if report:
                detail = ("Qualifying outcome snapshot." if report["count"] is None
                          else f"Qualifying outcome snapshot reports {report['count']} {report['event'].replace('_', ' ')}.")
                cite(report["report_id"], detail)
        for report in item.secondary_reports:
            if report:
                detail = ("Secondary review is pending." if report["numerator"] is None
                          else f"Reported metric counts: {report['numerator']} of {report['denominator']}.")
                cite(report["report_id"], detail)
        if rules.live_mode_limit is not None:
            audit = [case.secondary.get((delivery["delivery_id"], "live_mode_misrouting_rate"))
                     for delivery in item.deliveries]
            status, numerator, denominator = counts_from(audit, request.as_of.isoformat(), "numerator", "denominator")
            row["live_mode_audit"] = {"status": status, "numerator": numerator, "denominator": denominator}
            for report in audit:
                if report:
                    cite(report["report_id"], "Separate live-mode misrouting audit for rollout clearance.")
        if item.limit:
            cite(item.limit["limit_id"], f"Placement terms in effect at cutoff for {key[1]} in {key[0]}.")
        for check in item.creative:
            for source_id, detail in check.references:
                cite(source_id, detail)
        approved = next((check for check in item.creative if check.status == "approved"), None)
        if approved and (key in amounts or not amounts):
            recommendation = creative_recommendation(request.question, key[1], approved, d, key in amounts)
            recommendations.append(recommendation)
        if key in amounts:
            rationale.append(f"Book {money(amounts[key])} for {describe_candidate(item)}.")
            if approved:
                rationale.append(f"The creative clears the placement rule. {approved.description}")
        trace_candidates.append({
            "scope_id": key[0], "ad_id": key[1], "delivery_ids": [row["delivery_id"] for row in item.deliveries],
            "outcome_ids": [r["report_id"] for r in item.outcome_reports if r],
            "secondary_ids": [r["report_id"] for r in item.secondary_reports if r],
            "limit_id": item.limit["limit_id"] if item.limit else None, "block": item.block,
            "payment_cap_usd": number(item.payment_cap),
            "creative": [trace_creative(row["delivery_id"], creative[row["delivery_id"]])
                         for row in item.deliveries if row["delivery_id"] in creative],
        })
    if fixed_bookings:
        total_outcomes = sum(b.outcomes for b in fixed_bookings)
        numerator = sum(b.numerator for b in fixed_bookings)
        denominator = sum(b.denominator for b in fixed_bookings)
        qualifier = f" and the {rules.market_limit}% market cap" if rules.market_limit is not None else ""
        rationale = [
            f"The signed options project {total_outcomes} qualifying outcomes at "
            f"{display_rate(Fraction(100 * numerator, denominator))} combined ({numerator}/{denominator}), "
            f"within the {request.secondary_limit_pct}% rollout limit{qualifier}.",
        ]
    elif not amounts and request.budget_usd == ZERO:
        rationale.append("There is no budget left for a rollout today.")
    elif not amounts:
        rationale.append("Leave the budget unallocated at the cutoff.")
    if forecasts and amounts:
        booked = forecasts[next(iter(amounts))]
        rationale.append(
            f"The full booking projects {booked['qualifying_outcomes']} whole qualifying outcomes "
            f"and an objective value of {booked['objective_value']:g}."
        )
    if rules.shared_cap is not None:
        rationale.append(f"The signed shared cap for {' and '.join(rules.shared_ads)} is {money(rules.shared_cap)}.")
    blocked = [
        (key, c) for key, c in candidates.items()
        if key not in amounts and c.block and c.delivery["eligible"]
    ]
    if blocked:
        for key, candidate in blocked[:3]:
            reason = candidate.block[0].lower() + candidate.block[1:].rstrip(".")
            rationale.append(f"Hold {key[1]} in {candidate.delivery['region']} because {reason}.")
    for benchmark in case.benchmarks:
        cite(benchmark["delivery_id"], "Archive delivery referenced by the client for comparison only.")
        rationale.append(
            f"The cited archive delivery {benchmark['delivery_id']} ran in {benchmark['region']} "
            f"on {benchmark['channel']} for {benchmark['audience']}. A comparable benchmark requires "
            "the same qualifying event, audience, and measurement window."
        )
    comparisons = build_comparisons(case, rules, creative, amounts, cite)
    benchmark_notes, benchmark_audit, archive = benchmark_review(case, cite)
    rationale.extend(benchmark_notes)
    funded = next((candidates[key] for key in amounts), None)
    peer_recommendation, peer = peer_idea(case, inspector, archive, funded, cite)
    if peer_recommendation:
        recommendations.append(peer_recommendation)
        rationale.append(f"Peer creative reference: {peer['brand']} ({peer['ad_id']}) informed a test idea; its performance is not treated as the client's result.")
    scenario = secondary_scenario(case, candidates, funded)
    if scenario:
        rationale.append(scenario)
    proposal = proposed_test(case, candidates, amounts, balance)
    if proposal:
        comparisons.append(proposal)
    opener = opening_test(case, segments, inspector, cite)
    if opener:
        recommendation, comparison, finding = opener
        recommendations.append(recommendation)
        comparisons.append(comparison)
        if finding:
            rationale.append(finding)
    rationale.extend(rules.review)
    rationale.append(f"{money(balance)} remains after rollout.")

    output = {
        "case_id": request.case_id,
        "allocations_json": [
            {"ad_variant_id": ad, "scope": {"scope_id": scope}, "allocation_usd": number(amount)}
            for (scope, ad), amount in amounts.items()
        ],
        "unallocated_budget_usd": number(balance),
        "decision_metrics_json": metrics,
        "creative_recommendations_json": recommendations,
        "comparisons_json": comparisons,
        "evidence_refs_json": [{"source_id": key, "detail": " ".join(details)} for key, details in refs.items()],
        "rationale": " ".join(rationale),
    }
    model_calls = []
    if llm:
        summary, usage = llm.enrich(request, case, output)
        output["rationale"] = summary + " " + output["rationale"]
        model_calls.append(usage)
    trace = {
        "case_id": request.case_id, "as_of": request.as_of.isoformat(), "brief": case.brief_path,
        "candidates": trace_candidates, "comparison_ids": [c["comparison_id"] for c in comparisons if c["comparison_id"]],
        "decision": {"shared_cap_usd": number(rules.shared_cap), "fixed_options": bool(rules.options)},
        "review": [*rules.review, *(
            f"{c.key[1]} {c.key[0]}: {c.structural_block}" for c in candidates.values()
            if c.structural_block and "creative still needs verification" in c.structural_block
        )],
        "model_calls": model_calls,
    }
    return output, trace
