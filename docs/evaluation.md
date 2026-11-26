# Evaluation

The harness measures how often the job scorer agrees with your own judgment, so rubric and
model changes can be compared with numbers instead of impressions.

1. Seed candidate rows from the database, about 70% filter-passing and 30% deliberate bad
   fits. This also snapshots each posting's text into `eval/snapshots/`, so the set keeps
   working after postings close:

   ```bash
   uv run jobscan eval --seed 50
   ```

2. Open `eval/labels.csv` and fill in `label` (`strong`, `possible`, `weak`, `reject`) and
   optional `notes`. You can also add your own rows by URL; any URL that is in the database
   gets snapshotted on first use. Unlabeled rows are skipped.
3. Run the harness:

   ```bash
   uv run jobscan eval                       # configured model; scores the set twice
   uv run jobscan eval --scorer anthropic    # Claude, for comparison
   uv run jobscan eval --no-stability        # one pass only
   ```

It prints:

- precision and recall of the `strong` decision, with 95% bootstrap confidence intervals
  (1,000 resamples)
- a label-by-verdict confusion matrix
- the Spearman correlation between score and label
- cost and median latency
- the share of verdicts that change between two runs (stability)

Full results go to `eval/results/<date>-<model>-<rubric_version>.json`, plus a one-line
summary for comparing runs. The target is strong precision of at least 0.8: a digest you can
trust beats one that misses nothing.

Use it to compare models too: set `JOBSCAN_MODEL` (and `JOBSCAN_LLM_BASE_URL` for a model
served elsewhere) and run `jobscan eval` once per model. See [models.md](models.md).

## Recruiter mode

Recruiter mode has no labelled set in the repo, because real resumes can't be published. To
check it on your own data, see
[recruiter-mode.md](recruiter-mode.md#checking-quality-and-bias).
