"""Campaign planning API and command-line entry point."""

import argparse
from contextlib import closing
import csv
import json
from pathlib import Path
import tempfile

from creative import CreativeInspector
from evidence import EvidenceStore, read_requests
from llm import OpenAINarrator
from planner import solve_case


OUTPUT_COLUMNS = (
    "case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
    "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale",
)


def run(dataset, requests_file, llm=None):
    """Return plans and retrieval traces in the original request order."""
    requests = read_requests(requests_file)
    plans, traces = [], []
    with closing(EvidenceStore(dataset)) as store:
        inspector = CreativeInspector(store.dataset)
        for request in requests:
            plan, trace = solve_case(store.retrieve(request), inspector, llm)
            plans.append(plan)
            traces.append(trace)
    return plans, traces


def compact_json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def atomic_write(path, write):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="", dir=path.parent, delete=False,
        ) as handle:
            temporary = Path(handle.name)
            write(handle)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def write_csv(path, plans):
    def write(handle):
        writer = csv.DictWriter(handle, fieldnames=OUTPUT_COLUMNS, lineterminator="\n")
        writer.writeheader()
        for plan in plans:
            writer.writerow({
                key: compact_json(value) if key.endswith("_json") else value
                for key, value in plan.items()
            })
    atomic_write(path, write)


def write_traces(path, traces):
    def write(handle):
        for trace in traces:
            handle.write(compact_json(trace) + "\n")
    atomic_write(path, write)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=Path("dataset"))
    parser.add_argument("--requests", type=Path)
    parser.add_argument("--output", type=Path, default=Path("output.csv"))
    parser.add_argument("--traces", type=Path)
    parser.add_argument("--llm", action="store_true", help="Use OpenAI to write a grounded natural-language summary for each request.")
    parser.add_argument("--model", help="OpenAI model name; defaults to OPENAI_MODEL.")
    args = parser.parse_args()
    narrator = OpenAINarrator(args.model) if args.llm else None
    plans, traces = run(args.dataset, args.requests or args.dataset / "marketing_requests.csv", narrator)
    write_csv(args.output, plans)
    if args.traces:
        write_traces(args.traces, traces)
    print(f"Wrote {len(plans)} plans to {args.output}.")


if __name__ == "__main__":
    main()
