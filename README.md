# Campaign allocation agent

Run from the repository root with Python 3.10 or later and the supplied `dataset/` directory. The current build uses the Python standard library.

```bash
python3 -B code/main.py --traces /tmp/orchestrate-scored-traces.jsonl
```

This calls the batch planning API, creates `output.csv` at the root, and records the candidate deliveries and report IDs used in each decision. Use `--requests` and `--output` to run the worked sample or a smaller input file. When running the extracted source directory, invoke its `main.py` and pass the location of the supplied inputs with `--dataset`.

The planner resolves delivery cohorts, report snapshots, booking caps, and comparison arms at each request cutoff. It uses exact ratios at limit boundaries and handles divisible spend, signed booking blocks, and supported test quotes. It combines repeated arm deliveries when the assignment records support pooling.

The planner checks signed creative rules against the served copy, button, stills, and playback windows. `creative_observations.json` contains reviewed observations keyed by asset and SHA-256 digest. Video observations include the time within the original asset and the reviewed windows. The run checks the supplied asset digest and joins each delivery to its segment records before using a video observation. The opening-shot examples produce a brief with editing instructions and the source footage to use. FFmpeg was used to inspect the supplied footage during development. The run uses the supplied files and observations directly.

Evaluate the generated CSV and its traces together.

```bash
python3 -B code/evaluation/main.py \
  --traces /tmp/orchestrate-scored-traces.jsonl \
  --report /tmp/orchestrate-evaluation.md \
  --usage /tmp/orchestrate-usage-report.md
python3 -B -m unittest discover -s code -p 'test_*.py'
```

The evaluator reopens the inputs and checks cutoff and record linkage, confirmed metric arithmetic, allocation limits, creative evidence in the served footage, and comparison arm coverage. A `REVIEW` verdict calls for additional qualitative verification. Hard check failures return a nonzero exit status.

This development build uses zero external model calls. Broader interpretation of open-ended requests and qualitative judging require further work before the submission run.
