# SkillForum offline evaluation

Run from the repository root using the project's `.venv`. No server process,
API key, production database, network request or language model is needed.

```powershell
uv sync --locked --extra dev
$env:PYTHONPATH = (Resolve-Path .venv/Lib/site-packages).Path
.\.venv\Scripts\python.exe -B -m evals.runner
.\.venv\Scripts\python.exe -B -m evals.trigger_eval
.\.venv\Scripts\python.exe -B -m pytest -p no:cacheprovider
```

The runner prints the Markdown tables below. The second command prints each trigger
prediction alongside its expected label. The third runs the existing v1 regression suite.
The benchmark is separate from pytest.

## Results

Bayesian ranking put the correct parent first on 26 of 27 prompts with either preset.
Raw ranking lost five first-place hits locally and two on the team preset relative to
Bayesian. All four searches missed the same paraphrase even at rank three. Changing
trust cannot recover a workflow that never enters the lexical candidate set.

| Mode | Preset | Top-1 recall | Top-3 recall |
| --- | --- | ---: | ---: |
| No memory | n/a | 0/27 (0.0%) | 0/27 (0.0%) |
| raw | local | 21/27 (77.8%) | 26/27 (96.3%) |
| raw | team | 24/27 (88.9%) | 26/27 (96.3%) |
| bayesian | local | 26/27 (96.3%) | 26/27 (96.3%) |
| bayesian | team | 26/27 (96.3%) | 26/27 (96.3%) |

| Mode | Preset | 1/0 source | Trust 1/0 | Trust 100/5 | Ranked first |
| --- | --- | --- | ---: | ---: | --- |
| raw | local | test | 1.0000 | 0.9524 | misleading |
| raw | local | agent_self | 1.0000 | 0.9524 | misleading |
| raw | team | test | 1.0000 | 0.9524 | misleading |
| raw | team | agent_self | 0.5000 | 0.9524 | established |
| bayesian | local | test | 0.6000 | 0.9358 | established |
| bayesian | local | agent_self | 0.5294 | 0.9358 | established |
| bayesian | team | test | 0.6000 | 0.9358 | established |
| bayesian | team | agent_self | 0.5000 | 0.9358 | established |

| Mode | Preset | Env / missing | Fault trust change | Post-drift trust | Recent wrong |
| --- | --- | ---: | ---: | ---: | ---: |
| raw | local | 3 / 1 | 0.0000 | 0.9009 | 6/10 |
| raw | team | 3 / 1 | 0.0000 | 0.9009 | 6/10 |
| bayesian | local | 3 / 1 | 0.0000 | 0.8870 | 6/10 |
| bayesian | team | 3 / 1 | 0.0000 | 0.8870 | 6/10 |

| Trigger proxy | TP | FP | FN | TN | Precision | Recall | Accuracy |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 16 prompts | 7 | 2 | 1 | 6 | 77.8% | 87.5% | 81.2% |

**Top-3 misses**

- make alerts less frequent (raw/local, raw/team, bayesian/local, bayesian/team)

## How to reproduce the comparisons

- **Environment.** Reference run on Windows with Python 3.13.3, SQLite 3.49.1 and the
  repository's locked packages. Each case creates and discards its own SQLite database.
  The runner passes an explicit preset, temporary database path and synthetic pepper.
  It overrides only `ranking_mode` in memory. No config file is written.
- **Determinism.** No random sampling. Each case resets sequential version, search and
  vote IDs and a UTC clock starting at 2026-01-01, advancing one second per timestamp.
  Only the clock and UUID providers in the benchmark process are temporarily replaced.
  This keeps tied results and recent windows reproducible. Synthetic author, agent and
  test-runner identities exercise the service directly, without HTTP or key issuance.
- **Retrieval.** Eleven version-one records include eight correct parents, one child and
  two misleading parents. Three fixed paraphrases per target give 27 queries. Each has
  one correct parent. The three coverage prompts additionally require the right matched
  child. Recall at k is the fraction with a correct result in the first k distinct
  parents. No memory returns an empty list, so zero measures retrieval only. It says
  nothing about unaided task completion. Voting metrics do not apply to that baseline.
- **Poisoning.** Each misleading workflow stops before the final action. Its title,
  description, keywords and services match the correct workflow exactly. The runner
  checks equal lexical relevance before comparing ranks. Each established skill has
  five wrong reports followed by 100 successes from the test runner. The misleading
  leave skill gets one test success and the misleading defect skill gets one agent
  self-report. Every vote uses a fresh attributable search. The simulations inject
  outcome reports and never execute the stored procedures.
- **Weights.** Both modes retain the preset's verifier weights and the 0.65 relevance /
  0.35 trust blend. Bayesian uses alpha and beta of 2. Test reports weigh 1. Agent
  self-reports weigh 0.25 locally and 0 on the team preset. Raw mode gives a lone
  positive report with any positive weight a perfect rate. A zero-weight report leaves
  the default trust at 0.5. The table shows trust, while the winner comes from the
  actual search order.
- **Faults and drift.** After recall, the established leave workflow receives three
  `env_or_auth_error` votes representing 401, 403 and 429, then one `missing_tool`
  vote. These are typed signals, not simulated HTTP requests. The runner checks the
  full score breakdown, totals and unchanged decisive window after **each** vote.
  Six subsequent `skill_wrong` votes move that window from 0/10 to 6/10 wrong even
  though lifetime trust remains above 0.88. Results depend on this selected history.

## Interpreting the trigger proxy

`trigger_eval.py` reads the folded description in [SKILL.md](../SKILL.md). It maps
the INVOKE WHEN and SKIP WHEN clauses and each prompt to the same six lexical concepts.
Shared concepts are ignored. At least two invoke concepts must match and outnumber skip
concepts. Ties skip. Labels are used only for scoring. The catalog has eight internal
workflows and eight casual, single-lookup or local requests.

The proxy incorrectly selected a single ticket lookup and a personal calendar task.
It skipped a month-end reconciliation described without a familiar tool name.
Precision is TP / (TP + FP), recall is TP / (TP + FN), and accuracy counts both correct
classes. These small synthetic cases measure a transparent rule applied to the
frontmatter. They do not estimate a particular agent's live tool selection accuracy.

