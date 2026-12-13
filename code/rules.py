"""Translate the published booking and account-note formats into decision rules."""

from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction
import re


MONEY = r"\$(\d+(?:\.\d{1,2})?)"
DATE = r"(\d{4}-\d{2}-\d{2})"


@dataclass(frozen=True)
class Booking:
    ad_id: str
    region: str
    spend: Decimal
    outcomes: int
    numerator: int
    denominator: int


@dataclass(frozen=True)
class FixedOption:
    name: str
    bookings: tuple[Booking, ...]


@dataclass(frozen=True)
class Rules:
    minimum_outcomes: int = 1
    full_budget_booking: bool = False
    indivisible_quote: bool = False
    shared_ads: tuple[str, ...] = ()
    shared_cap: Decimal | None = None
    unit_values: dict[str, Decimal] = field(default_factory=dict)
    options: tuple[FixedOption, ...] = ()
    market_limit: Decimal | None = None
    audit_bounds: tuple[int, int, int] | None = None
    live_mode_limit: Decimal | None = None
    review: tuple[str, ...] = ()


def parse_fixed_options(question):
    # A signed standalone lists the placement and the exact forecast counts.
    standalone = re.findall(
        r"([\w –-]+): spend " + MONEY
        + r" on (ad_\d+) in (.+?) for (\d+) qualifying orders from (\d+) installs with (\d+) expected uninstall",
        question,
    )
    if not standalone:
        return ()
    options = []
    by_region = {}
    for name, spend, ad, region, outcomes, installs, uninstalls in standalone:
        by_region[region] = ad
        options.append(FixedOption(name.strip(), (
            Booking(ad, region, Decimal(spend), int(outcomes), int(uninstalls), int(installs)),
        )))
    bundle = re.search(
        r"Two-market bundle: spend " + MONEY + r" on (.+?) (ad_\d+) for (\d+) qualifying orders and "
        + MONEY + r" on (.+?) (ad_\d+) for (\d+)\. The bundle projects "
        r"(\d+) uninstall\w* from (\d+) (.+?) installs and (\d+) from (\d+) (.+?) installs",
        question,
    )
    if bundle:
        a_spend, a_region, a_ad, a_outcomes, b_spend, b_region, b_ad, b_outcomes, *counts = bundle.groups()
        audit = {counts[2]: (int(counts[0]), int(counts[1])), counts[5]: (int(counts[3]), int(counts[4]))}
        if by_region != {a_region: a_ad, b_region: b_ad} or set(audit) != {a_region, b_region}:
            return ()
        options.append(FixedOption("Two-market bundle", (
            Booking(a_ad, a_region, Decimal(a_spend), int(a_outcomes), *audit[a_region]),
            Booking(b_ad, b_region, Decimal(b_spend), int(b_outcomes), *audit[b_region]),
        )))
    return tuple(options)


def compile_rules(request):
    question = request.question
    lowered = question.lower()
    cutoff = request.as_of.isoformat()
    minimum = re.search(r"at least (\d+) confirmed outcomes", question, re.I)
    shared = re.search(r"shared cap covers (ad_\d+) and (ad_\d+) together", question, re.I)
    cap_terms = re.findall(r"shared cap published and effective on " + DATE + r" (?:was|is) " + MONEY, question)
    visible_caps = [(published, Decimal(spend)) for published, spend in cap_terms if published <= cutoff]
    values = {}
    terms = re.search(r"contribution terms published and effective on " + DATE + r" are ([^.]+(?:\.\d{1,2}[^.]*)*)", question)
    if terms and terms[1] <= cutoff:
        values = {
            ad: Decimal(amount)
            for amount, ad in re.findall(MONEY + r"(?: per qualifying unit)? for (ad_\d+)", terms[2])
        }
    options = parse_fixed_options(question) if "fixed booking options" in lowered else ()
    market_limit = re.search(r"(\d+(?:\.\d+)?)% uninstall cap in every funded market", question, re.I)
    bounds = re.search(
        r"fixed (\d+)-checkout cohort: (\d+) have been adjudicated.*?records (\d+) misroutes?", question,
    )
    live_mode = re.search(r"(?:live-mode|live mode)[^.!?]+?(\d+(?:\.\d+)?)%", question, re.I)
    if "both safety checks" in lowered and live_mode is None:
        live_mode = re.search(r"(\d+(?:\.\d+)?)%[^.!?]+?(?:live-mode|live mode)", question, re.I)
    review = []
    if shared and not visible_caps:
        review.append("No signed shared-cap amount is visible at the cutoff.")
    if "fixed booking options" in lowered and len(options) != 3:
        review.append("The signed booking options need structured review.")
    return Rules(
        minimum_outcomes=int(minimum[1]) if minimum else 1,
        full_budget_booking="full-budget alternatives" in lowered or terms is not None,
        indivisible_quote="no partial blocks" in lowered,
        shared_ads=shared.groups() if shared else (),
        shared_cap=max(visible_caps)[1] if visible_caps else None,
        unit_values=values,
        options=options,
        market_limit=Decimal(market_limit[1]) if market_limit else None,
        audit_bounds=tuple(map(int, bounds.groups())) if bounds else None,
        live_mode_limit=(Decimal(0) if "require zero live-mode misroutes" in lowered
                         else Decimal(live_mode[1]) if live_mode else None),
        review=tuple(review),
    )


def passes(value: Fraction, operator: str, limit: Decimal):
    boundary = Fraction(limit)
    return value <= boundary if operator == "<=" else value >= boundary

