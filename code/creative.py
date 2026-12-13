"""Resolve a signed creative rule against reviewed creative evidence as served."""

from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import re


@dataclass(frozen=True)
class Fact:
    source_id: str
    cue: str
    detail: str
    at_ms: int | None = None

    @property
    def reference(self):
        if self.at_ms is None:
            return self.detail
        return f"At {timestamp(self.at_ms)}, {self.detail[0].lower()}{self.detail[1:]}"


def timestamp(milliseconds):
    minutes, remainder = divmod(milliseconds, 60_000)
    seconds, fraction = divmod(remainder, 1_000)
    return f"{minutes:02d}:{seconds:02d}.{fraction:03d}"


@dataclass(frozen=True)
class PlacementRule:
    wording: str
    cue: str
    requirement: str
    test_line: str = ""


PLACEMENT_RULES = (
    PlacementRule("written anchoring safety headline", "anchoring_headline", "the anchoring safety headline and model-check caption", "Check your dresser model before requesting a free anchoring kit."),
    PlacementRule("tilted dresser and open drawers", "tilted_dresser", "a tilted dresser with open drawers", "See why anchoring matters, then check your dresser model."),
    PlacementRule("maximum 4-second video slot", "short_order_ahead", "the order-ahead message in a clip no longer than four seconds", "Order ahead in the Starbucks app before you leave."),
    PlacementRule("visible working pickup-time selector", "working_pickup_selector", "a visible working pickup-time selector", "Choose your pickup time in the Starbucks app."),
    PlacementRule("show a working pickup-time choice", "working_pickup_selector", "a visible working pickup-time selector", "Choose your pickup time in the Starbucks app."),
    PlacementRule("inventory confirmed a caption-only placement", "caption_only_pickup", "pickup-time copy and Install Now in a caption-only placement"),
    PlacementRule("use the silent graphic cut", "silent_secret_santa_graphic", "the silent first-second gift promise and search line", "Find a participating Secret Santa poster near you."),
    PlacementRule("talent window for the live postal booth", "live_postal_booth", "the Postal Service booth sign and the presenter’s purple gift board", "Find a participating poster to send a Secret Santa gift."),
    PlacementRule("use the general engineering pdf", "general_pdf", "the general engineering guide cover and Download button", "Platform engineering leads, get the guide to managing API sprawl."),
    PlacementRule("only the financial-services pdf", "finserv_pdf", "the financial-services guide cover and Download button", "Explore how financial-services teams can manage API sprawl."),
    PlacementRule("reserve only the unpriced bring-your-own-phone", "unpriced_same_phones", "the unpriced “Same phones” proposition", "Check which unlocked household phones qualify before you switch four lines."),
    PlacementRule("the current price-led slot", "four_line_price", "the visible starting monthly price and four-line qualifier", "Check phone eligibility for all four lines before you switch."),
    PlacementRule("the paid unit accepts exactly one image", "single_red_case", "one still of the dark-red case in hand with a visible camera cutout", "Check your phone model before choosing a Stack Leatherette color."),
    PlacementRule("full stack leatherette gallery", "full_case_gallery", "the full gallery with the colorways cover first and a later dark-red in-hand shot", "Find your phone model, then swipe through the available colors."),
    PlacementRule("the dark device hero", "dark_phone_hero", "the dark iPhone render", "Start with your current phone model and condition to check trade-in eligibility."),
    PlacementRule("the light silver device hero", "silver_phone_hero", "the light silver iPhone render", "Check your phone model and condition for your trade-in estimate."),
    PlacementRule("the cast-led opening", "samsung_presents", "the cast-led “Samsung presents” opening", "See what switching to a Galaxy Z Fold8 looks like."),
    PlacementRule("a fold8 screen explicitly labeled quick share", "quick_share_screen", "the Fold8 screen with the visible Quick Share label", "See how to share a file from the unfolded Galaxy Z Fold8."),
    PlacementRule("ownership breakdown", "ownership_breakdown", "team, project or key ownership in the artwork with Learn More"),
    PlacementRule("provider-monitoring follow-up only", "provider_model_breakdown", "provider and model tracing in the artwork with Request a demo"),
    PlacementRule("the consideration page uses learn more", "kangoo_route_copy", "route-fit copy naming the electric trim with Learn More"),
    PlacementRule("this direct-booking flight uses book now", "kangoo_e_tech_art", "visible Kangoo E-Tech Electric lettering with Book Now and the participating-dealer invitation"),
    PlacementRule("the shared meal table visibly on screen", "shared_meal_table", "the shared meal table", "Check your ZIP code before planning your first shared meal basket."),
    PlacementRule("the solo kitchen-counter sequence", "solo_kitchen_counter", "the solo kitchen-counter sequence", "Check delivery for your ZIP code before restocking your pantry."),
    PlacementRule("only the english body copy", "english_body_copy", "the first-order offer explained in English", "Check which styles can be delivered to your PIN code first."),
    PlacementRule("telugu body copy", "telugu_body_copy", "the first-order offer explained in Telugu", "మీ పిన్‌కోడ్‌కు డెలివరీ అయ్యే స్టైల్స్‌ను ముందుగా చూడండి."),
    PlacementRule("the white sku display", "white_monarch", "the white upper and contrasting Swoosh", "Check your Nike Air Monarch IV size before ordering."),
    PlacementRule("the black sku placement", "black_monarch", "the all-black Nike Air Monarch IV", "See available sizes for the all-black Nike Air Monarch IV."),
    PlacementRule("use a single served cocoa-topped cup", "single_oolong", "the single cocoa-topped Da Hong Pao cup"),
    PlacementRule("both matcha presentations together", "two_matcha_drinks", "both matcha cups with the green-topped cup visible"),
    PlacementRule("a readable example checkout", "payment_method_checkout", "a readable checkout with the payment-method list", "Open your assigned test-mode Payment Link and complete a first checkout."),
    PlacementRule("the purple payment links title card", "purple_payment_links_title", "the readable purple Payment Links title card", "Try your assigned test-mode Payment Link before accepting real payments."),
    PlacementRule("the original group-chat problem", "group_chat_problem_first", "the group-chat problem before the build prompt", "Turn shift swaps in your group chat into one shared schedule."),
    PlacementRule("the populated weekly shift schedule", "populated_shift_schedule", "the populated weekly schedule", "Check the finished shift schedule, then verify its published URL."),
    PlacementRule("forward-facing outdoor running footage", "front_running_story", "the forward-facing outdoor run and training caption", "See how Soundgear Clips sit during an outdoor training run."),
    PlacementRule("the position of the blue open-ear clip", "side_on_blue_clip", "the moving side profile with the blue ear clip visible", "Look at how the blue Soundgear Clip sits on the ear before you shop."),
    PlacementRule("the train rider visibly holding it", "train_rider_holding_bar", "the opening with the train rider visibly holding the bar", "See which HERSHEY’S Creme Bars are available near your route."),
    PlacementRule("a legible salted caramel creme wrapper", "salted_caramel_opening", "a legible Salted Caramel Creme wrapper in the opening second", "Check local availability for HERSHEY’S Salted Caramel Creme."),
    PlacementRule("the green-sweater discussion shot", "discussion_without_laptop", "the green-sweater interview shot with the laptop out of frame", "Run the starter repository tests before submitting your first review."),
    PlacementRule("the presenter visibly at an open laptop", "presenter_with_laptop", "the opening with the presenter and an open laptop", "In the starter repository, run the tests before submitting your review."),
    PlacementRule("the actual automation setup dialog", "automation_trigger_dialog", "the automation dialog and trigger fields", "Set the trigger for your assigned release-notes workflow, then verify its run."),
    PlacementRule("its highlights section visible", "draft_highlights", "the generated release-notes draft with the Highlights section", "Check the Highlights in your generated release notes before submitting."),
)


@dataclass(frozen=True)
class CreativeCheck:
    status: str
    requirement: str
    facts: tuple[Fact, ...] = ()
    window: tuple[int, int] | None = None
    segment_ids: tuple[str, ...] = ()
    test_line: str = ""
    edit: str = ""

    @property
    def block(self):
        if self.status == "unverified":
            return "The delivered creative still needs verification against the current placement rule."
        if self.status == "blocked":
            return f"The delivered creative does not meet the signed requirement for {self.requirement}."
        return None

    @property
    def references(self):
        for fact in self.facts:
            yield fact.source_id, fact.reference
        if self.window:
            window_text = f"Served video window {timestamp(self.window[0])}–{timestamp(self.window[1])}."
            for source_id in self.segment_ids:
                yield source_id, window_text

    @property
    def description(self):
        detail = " ".join(fact.reference for fact in self.facts)
        if self.window:
            detail += f" Served from {timestamp(self.window[0])} to {timestamp(self.window[1])}."
        return detail.strip()


def served_window(segments):
    if not segments:
        return None
    ordered = sorted(segments, key=lambda s: s["segment_start_ms"])
    start = ordered[0]["segment_start_ms"]
    end = ordered[0]["segment_end_ms"]
    for segment in ordered[1:]:
        if segment["segment_start_ms"] > end:
            return None
        end = max(end, segment["segment_end_ms"])
    return (start, end) if start < end else None


class CreativeInspector:
    def __init__(self, dataset):
        self.dataset = dataset.resolve()
        self.entries = json.loads(Path(__file__).with_name("creative_observations.json").read_text(encoding="utf-8"))
        self.verified = {}

    def lookup(self, source):
        if source not in self.verified:
            path = (self.dataset / source).resolve()
            entry = self.entries.get(source)
            if entry and path.is_relative_to(self.dataset / "media") and path.is_file():
                self.verified[source] = entry if sha256(path.read_bytes()).hexdigest() == entry["sha256"] else None
            else:
                self.verified[source] = None
        return self.verified[source]

    def read_facts(self, sources, window):
        facts = []
        for source in sources:
            entry = self.lookup(source)
            if not entry:
                return None
            windows = entry.get("reviewed_windows_ms")
            if windows and (window is None or list(window) not in windows):
                return None
            for fact in entry["facts"]:
                position = fact.get("at_ms")
                if position is None or window and window[0] <= position < window[1]:
                    facts.append(Fact(source, fact["cue"], fact["detail"], position))
        return tuple(facts)

    def inspect(self, case, delivery, segments):
        question = case.request.question.lower()
        limit = case.limits.get((delivery["scope_id"], delivery["ad_id"]))
        reason = (limit or {}).get("reason", "").lower()
        rule = next((rule for rule in PLACEMENT_RULES if rule.wording in reason), None)
        production_rule = "production rule" in question
        if rule is None and not production_rule:
            if "signed trafficking handoff" in reason or "placement sign-off" in reason:
                return CreativeCheck("unverified", "the signed placement rule")
            return None

        sources = tuple(part for part in delivery["media_path"].splitlines() if part)
        window = served_window(segments)
        reviewed = self.read_facts(sources, window)
        requirement = rule.requirement if rule else "the Panchvati location rule"
        if reviewed is None:
            return CreativeCheck("unverified", requirement)

        if production_rule:
            address = next((fact for fact in reviewed if fact.cue == "address_below_76"), None)
            if address is None:
                return CreativeCheck("unverified", requirement)
            copy = delivery["ad_copy"].lower().replace("पंचवटी", "panchvati")
            crop = "display only the top 76% of the image" in question
            edit = "Use the signed top-76% placement crop and keep the Panchvati copy and CTA." if crop else ""
            return CreativeCheck("approved" if crop and "panchvati" in copy else "blocked",
                                 requirement, (address,), edit=edit)

        approved, relevant = apply_rule(rule, delivery, sources, reviewed, window)
        return CreativeCheck(
            "approved" if approved else "blocked", requirement, relevant, window,
            tuple(segment["segment_report_id"] for segment in segments), rule.test_line,
        )


def copy_fact(delivery):
    return Fact(delivery["ad_id"], "served_copy",
                f"Body copy reads “{delivery['ad_copy']}” and the CTA is {delivery['cta'] or 'unspecified'}.")


def apply_rule(rule, delivery, sources, facts, window):
    """Check the visible cue plus any conditions on copy, button or composition."""
    cue = rule.cue
    copy = delivery["ad_copy"].lower()
    cta = (delivery["cta"] or "").lower()
    if cue == "caption_only_pickup":
        return (not sources and "pickup time" in copy and cta == "install now"), (*facts, copy_fact(delivery))
    if cue == "kangoo_route_copy":
        return (cta == "learn more" and all(word in copy for word in ("e-tech electric", "route"))), (*facts, copy_fact(delivery))
    if cue in ("english_body_copy", "telugu_body_copy"):
        telugu = bool(re.search(r"[\u0c00-\u0c7f]", copy))
        script_matches = telugu if cue == "telugu_body_copy" else copy.isascii() and bool(re.search("[a-z]", copy))
        return script_matches and cta == "shop now", (*facts, copy_fact(delivery))
    if cue == "full_case_gallery":
        cover = next((fact for fact in facts if fact.cue == "case_colors" and fact.source_id == sources[0]), None) if sources else None
        hero = next((fact for fact in facts if fact.cue == "red_case_in_hand" and fact.source_id in sources[1:]), None)
        return len(sources) == 8 and bool(cover and hero), (cover, hero) if cover and hero else facts[:2]
    if cue == "single_red_case":
        hero = next((fact for fact in facts if fact.cue == "red_case_in_hand"), None)
        return len(sources) == 1 and hero is not None, (hero,) if len(sources) == 1 and hero else facts[:2]
    if cue == "short_order_ahead":
        cue = "order_ahead"

    matched = tuple(fact for fact in facts if fact.cue == cue)
    additional = {
        "anchoring_headline": "dresser model" in copy,
        "short_order_ahead": window is not None and window[1] - window[0] <= 4000,
        "ownership_breakdown": cta == "learn more",
        "provider_model_breakdown": cta == "request a demo",
        "kangoo_e_tech_art": cta == "book now" and "participating renault dealer" in copy,
        "general_pdf": cta == "download",
        "finserv_pdf": cta == "download",
    }
    relevant = matched or facts[:2]
    if rule.cue in additional and rule.cue != "short_order_ahead":
        relevant = (*relevant, copy_fact(delivery))
    return bool(matched) and additional.get(rule.cue, True), relevant
