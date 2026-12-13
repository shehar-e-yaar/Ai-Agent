"""Read only the records needed to make a point-in-time campaign decision."""

import csv
import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path


DATABASES = (
    "case_scopes", "ads", "delivery_report", "outcome_reports",
    "secondary_reports", "ad_limits", "ab_tests", "video_segment_metrics",
)
REQUEST_COLUMNS = (
    "case_id", "campaign_id", "question", "as_of", "decision_deadline",
    "budget_usd", "objective", "success_event", "outcome_value_usd",
    "incentive_cost_usd", "secondary_metric", "secondary_operator",
    "secondary_limit_pct",
)


def decimal(value):
    return None if value is None or value == "" else Decimal(str(value))


@dataclass(frozen=True)
class Request:
    case_id: str
    campaign_id: str
    question: str
    as_of: date
    decision_deadline: date
    budget_usd: Decimal
    objective: str
    success_event: str
    outcome_value_usd: Decimal | None
    incentive_cost_usd: Decimal | None
    secondary_metric: str
    secondary_operator: str
    secondary_limit_pct: Decimal

    @classmethod
    def from_row(cls, row):
        values = dict(row)
        for key in ("as_of", "decision_deadline"):
            values[key] = date.fromisoformat(values[key])
        for key in ("budget_usd", "outcome_value_usd", "incentive_cost_usd", "secondary_limit_pct"):
            values[key] = decimal(values[key])
        request = cls(**values)
        if request.objective not in {"cost_per_outcome", "net_value", "max_confirmed_outcomes"}:
            raise ValueError(f"{request.case_id} has an unsupported objective")
        if request.secondary_operator not in {"<=", ">="}:
            raise ValueError(f"{request.case_id} has an unsupported secondary operator")
        if request.budget_usd is None or request.budget_usd < 0 or request.secondary_limit_pct is None:
            raise ValueError(f"{request.case_id} has an invalid budget or secondary limit")
        return request


def read_requests(path: Path):
    with path.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames != list(REQUEST_COLUMNS):
            raise ValueError(f"Unexpected request columns in {path}")
        requests = [Request.from_row(row) for row in reader]
    if len({request.case_id for request in requests}) != len(requests):
        raise ValueError(f"Duplicate case IDs in {path}")
    return requests


@dataclass(frozen=True)
class CaseEvidence:
    request: Request
    brief_path: str
    brief: str
    deliveries: tuple[dict, ...]
    outcomes: dict[tuple[str, str, str], dict]
    secondary: dict[tuple[str, str], dict]
    limits: dict[tuple[str, str], dict]
    comparisons: tuple[dict, ...]
    segments: tuple[dict, ...]
    benchmarks: tuple[dict, ...]
    peer_ads: tuple[dict, ...]


def reference_order(identifier):
    _, _, suffix = identifier.rpartition("_")
    return int(suffix) if suffix.isdecimal() else -1


def latest(rows, keys, identifier, dates=("reported_on",)):
    selected = {}
    for row in rows:
        key = tuple(row[field] for field in keys)
        selected[key] = max(
            row, selected.get(key, row),
            key=lambda record: (
                *(record[field] or "" for field in dates),
                reference_order(record[identifier]),
            ),
        )
    return selected


def snapshot_status(report, cutoff, numerator_field, denominator_field=None):
    if report is None:
        return "unavailable"
    if report["settles_on"] and report["settles_on"] > cutoff:
        return "pending" if report[numerator_field] is None else "partial_window"
    if report[numerator_field] is None:
        return "pending" if report["settles_on"] is None else "unavailable"
    if denominator_field and not report[denominator_field]:
        return "unavailable"
    return "confirmed"


class EvidenceStore:
    def __init__(self, dataset: Path):
        self.dataset = dataset.resolve()
        self.briefs = {}
        for path in sorted((self.dataset / "campaign_briefs").glob("*.md")):
            brief = path.read_text(encoding="utf-8")
            match = re.search(r"\*\*Campaign ID\*\* `(campaign_\d+)`", brief)
            if not match:
                raise ValueError(f"Missing campaign ID in {path}")
            self.briefs[match[1]] = (path.relative_to(self.dataset).as_posix(), brief)
        self.db = sqlite3.connect(":memory:", uri=True)
        self.db.row_factory = sqlite3.Row
        try:
            for name in DATABASES:
                uri = (self.dataset / f"{name}.sqlite").as_uri() + "?mode=ro"
                self.db.execute(f'ATTACH DATABASE ? AS "{name}"', (uri,))
            self.db.execute("PRAGMA query_only = ON")
        except BaseException:
            self.close()
            raise

    def close(self):
        self.db.close()

    def rows(self, sql, parameters=()):
        with closing(self.db.execute(sql, parameters)) as cursor:
            return tuple(dict(row) for row in cursor)

    def retrieve(self, request: Request):
        cutoff = request.as_of.isoformat()
        delivery_sql = """
            SELECT d.*, s.case_id, s.country, s.region, s.audience, s.platform,
                   s.channel, s.device, s.os, s.language, s.age_band, s.eligible,
                   s.max_spend_usd AS scope_cap_usd, a.ad_source, a.campaign_id,
                   a.ad_copy, a.cta, a.media_path, a.brand
            FROM delivery_report AS d
            JOIN case_scopes AS s ON s.scope_id = d.scope_id
            JOIN ads AS a ON a.ad_id = d.ad_id
        """
        deliveries = self.rows(
            delivery_sql + "WHERE s.case_id = ? AND d.delivery_date <= ? ORDER BY d.delivery_id",
            (request.case_id, cutoff),
        )
        references = sorted(set(re.findall(r"\bdelivery_\d+\b", request.question)))
        benchmarks = ()
        if references:
            placeholders = ",".join("?" for _ in references)
            benchmarks = self.rows(
                delivery_sql + f"WHERE d.delivery_id IN ({placeholders}) AND s.case_id IS NOT ? "
                "AND d.delivery_date <= ? ORDER BY d.delivery_id",
                (*references, request.case_id, cutoff),
            )

        # Scope ownership comes from case_id. Explicit archive references are
        # retrieved for comparison and never enter the rollout candidate set.
        ids = [delivery["delivery_id"] for delivery in (*deliveries, *benchmarks)]
        placeholders = ",".join("?" for _ in ids)
        by_delivery = f"delivery_id IN ({placeholders}) AND reported_on <= ?"
        outcomes = latest(
            self.rows(f"SELECT * FROM outcome_reports WHERE {by_delivery}", (*ids, cutoff)),
            ("delivery_id", "stage", "event"), "report_id",
        )
        secondary = latest(
            self.rows(f"SELECT * FROM secondary_reports WHERE {by_delivery}", (*ids, cutoff)),
            ("delivery_id", "metric"), "report_id",
        )
        limits = latest(
            self.rows(
                """SELECT l.* FROM ad_limits AS l JOIN case_scopes AS s USING (scope_id)
                   WHERE s.case_id = ? AND l.reported_on <= ? AND l.effective_on <= ?""",
                (request.case_id, cutoff, cutoff),
            ),
            ("scope_id", "ad_id"), "limit_id", ("reported_on", "effective_on"),
        )
        comparisons = self.rows(
            f"SELECT * FROM ab_tests WHERE {by_delivery} ORDER BY comparison_id, arm_id, delivery_id",
            (*ids, cutoff),
        )
        segments = self.rows(
            f"SELECT * FROM video_segment_metrics WHERE {by_delivery} "
            "ORDER BY delivery_id, segment_start_ms, segment_end_ms, reported_on, segment_report_id",
            (*ids, cutoff),
        )
        segments = tuple(latest(
            segments, ("delivery_id", "segment_start_ms", "segment_end_ms"), "segment_report_id",
        ).values())
        brief_path, brief = self.briefs[request.campaign_id]
        peer_ads = tuple(ad for ad in self.rows(
            "SELECT * FROM ads WHERE campaign_id = ? AND ad_source = 'peer' ORDER BY ad_id",
            (request.campaign_id,),
        ) if ad["brand"].casefold() in request.question.casefold())
        return CaseEvidence(request, brief_path, brief, deliveries, outcomes, secondary, limits,
                            comparisons, segments, benchmarks, peer_ads)


def group_by(records, field):
    groups = defaultdict(list)
    for record in records:
        groups[record[field]].append(record)
    return groups
