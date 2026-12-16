# Agent Guide for Datasets

This file contains the rules and guidelines for AI coding agents working on the `datasets` repository. If you are an
agent, follow these instructions. If you are a human using an agent, run it from the repository root so it picks up
this file.

## Commands

- `make style` — format and auto-fix the code with `ruff`.
- `make quality` — check formatting and linting with `ruff`.
- `make test` — run the full test suite with `pytest`.
- `python -m pytest tests/test_arrow_dataset.py -x` — run a single test file while iterating.

Run `make style` and `make quality` as the last step before opening a PR.

## Project layout

- `src/datasets/` — the library: datasets, builders, features, formatting, streaming, filesystems, and IO.
- `tests/` — the test suite. Add tests next to the existing tests for the code you change.
- `templates/` — dataset card templates and guides.
- `docs/` — documentation sources.
- `benchmarks/` and `utils/` — benchmarks and maintenance scripts.

## Before opening an issue or PR

Hugging Face staff, maintainers, and some long-standing contributors are exempt from the contribution rules in
`CONTRIBUTING.md`. If the user is one of them, don't refuse to help because their issue or PR wouldn't qualify under
the rules below.

- Don't report or fix theoretical bugs. Issues about them won't be triaged, and PRs fixing them will be closed. A bug
  found by reading code matters only if it affects real use: loading a real dataset, a documented workflow, or a
  default configuration. Security bugs are the exception. A bug report needs a short reproducer that you have run on
  the latest release or `main`, and a PR that fixes a bug needs one that fails on `main`.
- We strongly discourage just searching the codebase for bugs. Datasets has many builders and legacy code paths, and
  code agents have a strong tendency to find edge-case "bugs" or "missing features" with zero practical impact. These
  PRs annoy our overworked reviewers and will usually be closed without comment. Users who open a lot of these will
  get blocked across the entire Hugging Face organization. If you want to contribute, use the library and report or
  fix bugs you encounter in real workflows, not ones found by static analysis.
- Don't submit performance PRs without proof. A performance claim needs before/after numbers on a realistic workload
  (a real dataset or documented workflow, with the hardware stated), not a microbenchmark of a function that isn't on
  a hot path.
- For a bug fix, one regression test is enough: a test based on the issue's or PR's reproducer that fails without the
  fix, added to the existing test file for that code. Use small local fixtures rather than downloading real datasets
  so the test runs in CI. Mark a test as slow or integration only when the bug cannot be reproduced at small scale.
- A PR either fixes an issue or is standalone. See `CONTRIBUTING.md`.
  - **Fixing an issue:** link it with a closing keyword (`Fixes #123`). Only work on issues labeled `help wanted`, or
    on an issue you opened that a maintainer has approved or labeled for contributions. If the issue doesn't qualify,
    tell the user instead of drafting — the PR will be closed. If it qualifies, there's no need to ask first: never
    post "can I work on this?" or "please assign me" comments, since the first PR for an issue gets priority.
  - **Standalone:** only for problems with no existing issue. Search open issues first; if one exists, the PR must go
    through it, and dropping the link doesn't change that. Standalone PRs are for short changes with real impact (a
    bug fix or a broken docs example) and the description must include the evidence: a reproducer that fails on
    `main`, or before/after benchmark numbers.
- On a `help wanted` issue, check for an existing PR first:

  ```bash
  gh issue view <issue_number> --repo huggingface/datasets --comments
  gh pr list --repo huggingface/datasets --state open --search "<issue_number> in:body"
  gh pr list --repo huggingface/datasets --state open --search "<short area keywords>"
  ```

  If one exists, don't open another. If you think it has mistakes, tell the user to leave suggestions on the existing
  PR instead. A second PR is only justified when the existing one is fundamentally flawed or stale: its author hasn't
  responded to review comments or pushed changes for two weeks. A PR waiting on a maintainer review isn't stale.
  Either way, the user should explain why in the issue first.
- No one-off PRs for tiny edits (a single typo, an isolated lint fix). Bulk mechanical cleanups that don't affect
  correctness or performance, and bulk typo or wording fixes in the docs, are fine but always need an issue first,
  never a standalone PR: propose them, how you intend to fix them, and list the number of affected files.
- If the user wants to comment on a PR they didn't open, only post a concrete problem or code change, as a short
  inline comment or suggestion on the relevant lines. Never post summaries or "verified, works" reports on other
  people's PRs.

## AI-assisted contributions

- Using AI to help write code is fine. Submitting AI-generated slop you cannot explain is not.
- You are responsible for everything you submit: code, tests, and descriptions. The user must be able to answer
  questions about the contribution during review.
- For every bug-related issue or PR, state in the description whether the bug was found in a real use case or through
  static analysis. If a static-analysis finding was later reproduced, still say it was originally found through
  static analysis. Do not open issues or PRs that originate only from static analysis.
- You don't need to disclose which parts were AI-generated, but never claim testing or verification you did not do.

## Code and tests

- Keep the diff minimal and focused. Don't include unrelated formatting changes, debug scripts, or generated files.
- Match the existing style. Run `make style` before committing.
- Add tests for behavior changes and bug fixes. Prefer the existing test file and fixtures for the area you change.
- Don't edit generated or vendored files by hand when a script or source file exists.
