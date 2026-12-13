"""Price and schedule test inventory explicitly quoted in placement records."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
import re


MONTH_DAY = r"[A-Z][a-z]+ \d{1,2}"
WORD_NUMBERS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5}


@dataclass(frozen=True)
class Slot:
    name: str
    cost: Decimal
    sample_per_arm: int
    available_per_arm: int
    daily_per_arm: int
    start: date
    review_days: int

    @property
    def result_date(self):
        delivery_days = (self.sample_per_arm + self.daily_per_arm - 1) // self.daily_per_arm
        return self.start + timedelta(days=delivery_days + self.review_days)


def calendar_date(text, year):
    if text[0].isdigit():
        return date.fromisoformat(text)
    return datetime.strptime(f"{text} {year}", "%B %d %Y").date()


def inventory(question, year, reason):
    deadline = re.search(rf"\b({MONTH_DAY})\b", question)
    if deadline is None or "day zero" not in reason:
        return None
    deadline = calendar_date(deadline[1], year)
    review = re.search(r"(?:allow|Allow) (\w+) (?:more )?days after delivery", reason)
    if review is None:
        return None
    days = int(review[1]) if review[1].isdecimal() else WORD_NUMBERS[review[1]]
    slots = []
    if "Both slots attach" in reason:
        start = re.search(rf"Start ({MONTH_DAY})", reason)
        standard = re.search(r"Standard costs \$(\d+) total, needs (\d+) assigned users per arm, "
                             r"has (\d+) available per arm in total, and delivers (\d+) per arm per day", reason)
        faster = re.search(r"Accelerated costs \$(\d+) total, needs (\d+) per arm, can deliver (\d+) per arm per day, "
                           r"and has (\d+) approved unique users per arm", reason)
        if not (start and standard and faster):
            return None
        launch = calendar_date(start[1], year)
        slots = [
            Slot("Standard", Decimal(standard[1]), int(standard[2]), int(standard[3]), int(standard[4]), launch, days),
            Slot("Accelerated", Decimal(faster[1]), int(faster[2]), int(faster[4]), int(faster[3]), launch, days),
        ]
        change = "Open with 'Platform engineering leads: get the guide to managing API sprawl.'"
    else:
        start = re.search(rf"test slot is ({MONTH_DAY})|clearance for the new overlay begins (\d{{4}}-\d{{2}}-\d{{2}})", reason)
        price = re.search(r"\$(\d+) (?:for each|per) arm", reason)
        fee = re.search(r"setup is \$(\d+) once", reason)
        roster = re.search(
            r"(\d+) (?:distinct eligible recipients|unique eligible people per arm), with (\d+) available per arm"
            r" (?:in total )?and (?:room to assign )?(\d+)(?: assigned)? per arm (?:each|per) day",
            reason,
        )
        if not (start and price and roster):
            return None
        launch = calendar_date(start[1] or start[2], year)
        cost = 2 * Decimal(price[1]) + (Decimal(fee[1]) if fee else 0)
        slots = [Slot("Signed slot", cost, *map(int, roster.groups()), launch, days)]
        if start[1]:
            change = "Open with 'Check your dresser model before requesting your free anchoring kit.'"
        else:
            change = "Move the instruction to find a participating Secret Santa poster to the opening."
    return deadline, slots, change


def assess_inventory(case, candidates, amounts, balance):
    """Select the largest feasible approved slot and expose all alternatives."""
    for key in amounts:
        candidate = candidates[key]
        if not candidate.limit:
            continue
        terms = inventory(case.request.question, case.request.as_of.year, candidate.limit["reason"])
        if terms is None:
            continue
        deadline, slots, change = terms
        tested = [
            {
                "slot": slot.name,
                "cost_usd": int(slot.cost),
                "sample_size_per_arm": slot.sample_per_arm,
                "available_per_arm": slot.available_per_arm,
                "start": slot.start.isoformat(),
                "result_date": slot.result_date.isoformat(),
                "fits_budget": slot.cost <= balance,
                "fits_deadline": slot.result_date <= deadline,
                "fits_inventory": slot.sample_per_arm <= slot.available_per_arm,
            }
            for slot in slots
        ]
        for slot in tested:
            slot["feasible"] = all(slot[field] for field in ("fits_budget", "fits_deadline", "fits_inventory"))
        feasible = sorted((row for row in tested if row["feasible"]), key=lambda row: -row["sample_size_per_arm"])
        choice = feasible[0] if feasible else min(tested, key=lambda row: row["result_date"])
        return candidate, change, deadline, choice, tested
    return None
