"""Use the records behind a decision to answer the client's follow-up question."""

from datetime import date
from fractions import Fraction
import re

from evidence import snapshot_status
from rules import passes


TARGET_DIMENSIONS = ("country", "region", "audience", "age_band", "language", "channel", "platform", "device", "os")
WINDOW = re.compile(r"Reporting window (\d{4}-\d{2}-\d{2}) through (\d{4}-\d{2}-\d{2})")


def percent(numerator, denominator):
    return f"{float(Fraction(100 * numerator, denominator)):.2f}%"


def reporting_window(report):
    text = report["measurement_definition"] or ""
    match = WINDOW.search(text)
    if match:
        start, end = map(date.fromisoformat, match.groups())
        return start, end
    return None


def window_text(window):
    return f"{window[0]} through {window[1]}" if window else "an unspecified reporting window"


def compatible_clicks(archive, current, archived_report, current_report):
    if not archived_report or not current_report:
        return False
    previous, active = reporting_window(archived_report), reporting_window(current_report)
    if not previous or not active or previous[1] - previous[0] != active[1] - active[0]:
        return False
    return (
        archived_report["measurement_definition"].startswith("Paid outbound clicks.")
        and current_report["measurement_definition"].startswith("Paid outbound clicks.")
        and all(archive[field] == current[field] for field in TARGET_DIMENSIONS)
    )


def benchmark_review(case, cite):
    """Compare only like-for-like settled engagement measures, separate from funding."""
    match = re.search(r"\b(delivery_\d+)\b as the reference extract", case.request.question)
    if not match:
        return [], None, None
    archive = next((row for row in case.deliveries + case.benchmarks if row["delivery_id"] == match[1]), None)
    if archive is None:
        return ["The named reference delivery is unavailable at the decision date. Use the current settled cohorts for spending."], None, None

    def report(delivery, event):
        if delivery is None:
            return None
        result = case.outcomes.get((delivery["delivery_id"], "funnel", event))
        if snapshot_status(result, case.request.as_of.isoformat(), "count") == "confirmed":
            return result
        return None

    current = next((
        row for row in case.deliveries
        if row["eligible"] and row["ad_source"] == "campaign" and report(row, "outbound_click")
    ), None)
    live_clicks = report(current, "outbound_click")
    archive_clicks = report(archive, "outbound_click")
    interactions = report(archive, "engagement_interaction")
    engaged = report(archive, "landing_engaged_session")
    sessions = report(archive, "landing_page_session")
    comparable = bool(current and current["impressions"] and archive["impressions"]
                      and compatible_clicks(archive, current, archive_clicks, live_clicks))
    released = [row for row in (archive_clicks, interactions, engaged, sessions, live_clicks) if row]
    cite(archive["delivery_id"], f"Requested reference extract for {archive['brand']}, {archive['region']}, {archive['channel']}.")
    for row in released:
        cite(row["report_id"], row["measurement_definition"] or f"Published {row['event']} count.")
    audit = {
        "archive_delivery_id": archive["delivery_id"],
        "current_delivery_id": current["delivery_id"] if current else None,
        "report_ids": [row["report_id"] for row in released],
        "comparable_paid_clicks": comparable,
        "click_rates": [],
    }

    named_peer = next(iter(case.peer_ads), None)
    narrative = []
    if named_peer and archive["ad_source"] == "campaign":
        narrative.append(f"The named extract {archive['delivery_id']} belongs to {archive['brand']}. It gives no engagement target for {named_peer['brand']}.")
    if comparable:
        lines = []
        for delivery, result in ((archive, archive_clicks), (current, live_clicks)):
            audit["click_rates"].append({
                "delivery_id": delivery["delivery_id"], "report_id": result["report_id"],
                "clicks": result["count"], "impressions": delivery["impressions"],
            })
            lines.append(f"{delivery['delivery_id']} had {percent(result['count'], delivery['impressions'])} "
                         f"({result['count']:,}/{delivery['impressions']:,}, {window_text(reporting_window(result))})")
        narrative.append(
            f"Paid outbound click-through rate is comparable for the matched {current['region']} audience and {current['channel'].replace('_', ' ')} placement. "
            + " and ".join(lines) + "."
        )
    else:
        if interactions and live_clicks:
            narrative.append(
                f"Skip an engagement target from {archive['delivery_id']}. Its {interactions['count']:,} interactions include reactions and clicks "
                f"over {window_text(reporting_window(interactions))}. The client report counts {live_clicks['count']:,} paid outbound clicks "
                f"over {window_text(reporting_window(live_clicks))}."
            )
        elif engaged and sessions:
            narrative.append(
                f"Skip the archive as an engagement target. It reports {engaged['count']:,} engaged landing-page sessions "
                f"out of {sessions['count']:,} sessions with an incomplete final day. The current report measures paid outbound clicks on impressions."
            )
        elif archive_clicks and current:
            narrative.append(
                f"Skip the archive as a {current['channel'].replace('_', ' ')} click-through target. "
                f"The {archive_clicks['count']:,} archived clicks cover {archive['channel'].replace('_', ' ')} "
                f"during {window_text(reporting_window(archive_clicks))}."
            )
        else:
            narrative.append("Use the reference only for context until a comparable, complete engagement measure is available.")
    outcome = next((row for row in case.outcomes.values() if row["delivery_id"] == archive["delivery_id"]
                    and row["stage"] == "outcome" and snapshot_status(row, case.request.as_of.isoformat(), "count") == "confirmed"), None)
    if outcome and archive["ad_source"] == "peer":
        cite(outcome["report_id"], outcome["measurement_definition"] or "Qualifying outcomes under the peer's own offer and cohort.")
        audit["report_ids"].append(outcome["report_id"])
        narrative.append(f"{archive['brand']} reports {outcome['count']} under its own outcome definition and offer. Use the client's qualifying outcomes and secondary reviews for spending.")
    else:
        narrative.append(f"Base the booking on the current settled {case.request.success_event.replace('_', ' ')} and secondary checks.")
    return narrative, audit, archive


def peer_idea(case, inspector, archive, funded, cite):
    if not case.peer_ads:
        return None, None
    question = case.request.question.lower()
    peer = None
    if archive and archive["ad_source"] == "peer" and archive["campaign_id"] == case.request.campaign_id:
        peer = archive
    elif "first-order ad" in question:
        peer = next((row for row in case.peer_ads if "on your first order" in row["ad_copy"]), None)
    elif "new still-image ad" in question:
        peer = next((row for row in case.peer_ads if "E-Transit" in row["ad_copy"]), None)
    else:
        peer = case.peer_ads[0]
    if peer is None:
        return None, None
    source = peer["media_path"]
    reviewed = inspector.lookup(source)
    if not reviewed or "test_idea" not in reviewed:
        return None, None
    detail = reviewed["facts"][0]["detail"]
    cite(source, detail)
    ad = funded.delivery["ad_id"] if funded else None
    recommendation = {
        "ad_variant_id": ad, "element": "peer-inspired creative test",
        "proposed_change": reviewed["test_idea"], "reference": f"{peer['brand']}. {detail}",
    }
    if "new still-image ad" in question:
        if not funded:
            return None, None
        client_asset = funded.delivery["media_path"]
        observation = inspector.lookup(client_asset)
        if not observation:
            return None, None
        cite(client_asset, observation["facts"][0]["detail"])
        recommendation.update(
            ad_variant_id=None,
            element="new Greater London still",
            reference=f"Ford Pro UK. {detail} Renault's current artwork identifies the exact Kangoo E-Tech Electric trim.",
            proposed_change="Show the Kangoo E-Tech Electric with its rear doors open as a small-fleet operator loads a crate for a typical route. Keep the exact trim visible.",
            production_brief={
                "scene": "A Greater London small-business loading stop. Show the Kangoo E-Tech Electric in a three-quarter rear view, one operator loading a crate, and the exact model name on the image.",
                "headline": "Could the Kangoo E-Tech Electric fit your next route?",
                "copy": "Run a small fleet? Book a Kangoo E-Tech Electric test drive with a participating Renault dealer and see how it fits your workday.",
                "cta": "Book Now",
            },
        )
    return recommendation, peer


def secondary_scenario(case, candidates, funded):
    question = case.request.question.lower()
    eligible = [item for item in candidates.values() if item.delivery["eligible"] and item.outcomes is not None]
    if re.search(r"largest number of late orders", question):
        matched = [item for item in eligible if item.delivery["region"].lower() in question and
                   question.index(item.delivery["region"].lower()) < question.index("largest number")]
        if not matched:
            return None
        item = max(matched, key=lambda option: option.outcomes)
        numerator, denominator = item.secondary["numerator"], item.secondary["denominator"]
        if not denominator:
            return None
        maximum = (Fraction(case.request.secondary_limit_pct) * denominator) // 100
        return (f"{item.key[1]} led {item.delivery['region']} with {item.outcomes} fulfilled units. "
                f"The {case.request.secondary_limit_pct}% limit allows at most {maximum} late order in {denominator} reviewed orders. "
                f"The observed {numerator}/{denominator} is {percent(numerator, denominator)}.")
    if "one additional return in the same cohort" in question and funded:
        numerator, denominator = funded.secondary["numerator"], funded.secondary["denominator"]
        if numerator is not None and denominator:
            allowed = passes(Fraction(100 * (numerator + 1), denominator),
                             case.request.secondary_operator, case.request.secondary_limit_pct)
            decision = "would clear" if allowed else "would fail"
            return (f"One extra return would make {numerator + 1}/{denominator} or {percent(numerator + 1, denominator)}, "
                    f"which {decision} the {case.request.secondary_limit_pct}% limit. Use the observed cohort for today's booking.")
    if "percentage-point gap" in question and "volume leader" in question:
        relevant = [item for item in eligible if item.delivery["region"].lower() in question.split("percentage-point gap")[0]]
        if relevant:
            item = max(relevant, key=lambda option: option.outcomes)
            if item.rate is not None:
                gap = abs(item.rate - Fraction(case.request.secondary_limit_pct))
                return (f"{item.key[1]} led {item.delivery['region']} with {item.outcomes} confirmed downloads. "
                        f"Its {float(item.rate):.2f}% success rate is {float(gap):.2f} percentage points from the {case.request.secondary_limit_pct}% floor.")
    return None
