# Partizan project continuity

Read [docs/context/README.md](docs/context/README.md) before continuing project work.
It links current decisions, the human feedback corpus, quality evidence and unresolved
pipeline findings. Read the relevant linked source before relying on a chat summary.

- The user requires the explicit word `мержи` for each presented PR before merge.
  Prepare code, tests and review evidence first; agreement with the plan or an older
  PR does not authorize merging this one. Never enable auto-merge.
- Record a changed product decision, implementation state, experiment or newly verified
  runtime result in the same PR as the work. Update the context index and affected open
  issues; do not leave the only explanation in a conversation or expiring Actions artifact.
- `docs/context/PIPELINE.md` is the canonical pipeline diagram bundle. Root README.md
  must contain the exact same block between `PARTIZAN_PIPELINE_START` and
  `PARTIZAN_PIPELINE_END`, including detailed diagrams and status notes. Update
  both copies in the same PR and verify their contents match byte for byte.
- Distinguish requested behavior, merged code, verified runtime behavior and historical
  observations. Date runtime evidence and identify its release commit.
- v18.6 is the selected production Telegram writer. Its rendered prompts and the original
  10-post / 30-comment human review are frozen in `benchmarks/telegram_comments/2026-11-04`.
  Add a new version/snapshot for later changes; preserve originals, human edits and ratings.
- Keep human feedback, model-judge ratings and editorial judgments separate. These ten
  known cases are calibration data, not an unseen holdout or evidence of actual clicks.
- Generator selection does not authorize channel activation or publication. Follow the
  user's current channel and sending instructions; do not infer permission from a benchmark.
- Product understanding updates belong in the customer product card and its optional source-refresh flow. Do not repair a
  project's facts by inventing fields or directly editing production database records.
- Repository visibility can change (verified private on 2026-11-29). Never commit credentials, sessions, private invite tokens,
  customer access tokens or raw production database dumps. Preserve scoped, redacted
  evidence and reproducible synthetic fixtures instead.

Useful checks: `python tools/validate_telegram_benchmark.py`,
`python tools/reproduce_pipeline_handoffs.py`, and the relevant tests/CI.
