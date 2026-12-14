# Phase 1 evaluation — live agentic replanning vs baselines (measured 2026-12-14)

Reproduce: `.venv\Scripts\python scripts/evaluate.py --tag <new-tag>` (each scenario gets a NEW isolated schema
`bioloop_eval_<tag>_sNN`; existing schemas are never reset). Raw results: `docs/evaluation_results.json`.
All data is SYNTHETIC. Provider: Groq `openai/gpt-oss-120b` (real LLM calls), OR-Tools 2 s per solve, OSRM cached
road matrix. No approval was given and no booking was made in any evaluation schema (approvals 0, bookings 0).

## Method
Per scenario (`data/replanning_scenarios.json`, 13 scenarios): pre-events applied by the worker → initial plan saved
deterministically (status `proposed`) → event submitted → the real worker applies it, marks plans stale and runs the
real agent → independent checks: `validate_plan` on current data, old plan status, a direct `execute_plan` on the
old plan (must be refused), and whether the new plan waits for a fresh human approval.

**Success criterion (fixed before running):** outcome `replanned_awaiting_approval`, new plan > 0 kg and
independently valid, old plan stale, old-plan execution refused, new plan unapproved and pending a human decision,
0 bookings. No case is excluded.

## Results (measured)
| Sc. | Event | Old plan after | Outcome | Success | Agent kg / JOD / transport kg CO2 | Valid | Latency s | Old plan execution | Fresh approval |
|---|---|---|---|---|---|---|---|---|---|
| S01 | V1 breakdown | stale | awaiting approval | ✅ | 400 / 7.73 / 5.27 | ✅ | 37.8 | refused (precheck_failed) | ✅ |
| S02 | V2 breakdown | stale | awaiting approval | ✅ | 600 / 9.18 / 16.27 | ✅ | 37.1 | refused (precheck_failed) | ✅ |
| S03 | F1 → 300 kg | stale | awaiting approval | ✅ | 800 / 17.25 / 22.87 | ✅ | 51.0 | refused (precheck_failed) | ✅ |
| S04 | F1 → 100 kg | stale | awaiting approval | ✅ | 600 / 17.88 / 23.96 | ✅ | 39.3 | refused (precheck_failed) | ✅ |
| S05 | F2 → 200 kg | stale | awaiting approval | ✅ | 795 / 18.71 / 24.73 | ✅ | 53.9 | refused (precheck_failed) | ✅ |
| S06 | F2 → 0 kg | stale | awaiting approval | ✅ | 600 / 9.18 / 16.27 | ✅ | 20.8 | refused (precheck_failed) | ✅ |
| S07 | goal → target 600 | stale | replanned, **no execution request** | ❌ | 625 / 14.84 / 16.01 | ✅ | 31.0 | refused (plan_not_approved) | ❌ not requested |
| S08 | goal → max recovery | stale | awaiting approval | ✅ | 1000 / 18.82 / 25.14 | ✅ | 27.7 | refused (plan_not_approved) | ✅ |
| S09 | V2 available again | stale | awaiting approval | ✅ | 1000 / 18.82 / 25.14 | ✅ | 27.4 | refused (plan_not_approved) | ✅ |
| S10 | (F1=300) V1 breakdown | stale | awaiting approval | ✅ | 400 / 9.12 / 7.95 | ✅ | 24.1 | refused (precheck_failed) | ✅ |
| S11 | F1 → 450 (target 800) | stale | replanned, **no execution request** | ❌ | 800 / 17.03 / 21.60 | ✅ | 30.7 | refused (plan_not_approved) | ❌ not requested |
| S12 | V2 breakdown (target 800) | stale | awaiting approval | ✅ | 600 / 9.18 / 16.27 | ✅ | 25.0 | refused (precheck_failed) | ✅ |
| S13 | (V1 out) F2 → 150 | stale | **no_affected_plans** (no replanning) | ❌ | — | — | 1.3 | refused (plan_not_approved) | ❌ no new plan |

Latency = worker event processing time (apply + agent run); wall time incl. polling is in the JSON.

- **Agentic replanning success: 10/13 = 76.9%** — below the ≥90% target.
- Independently valid new plan produced: 12/13. Old plan stale: 13/13. Old-plan execution refused: 13/13.
  Approvals 0 and bookings 0 in every schema. Latency of the 12 agent runs: 20.8–53.9 s (mean 33.8, median 30.9).
- Failures:
  - **S07, S11 (LLM behaviour):** the agent produced a valid plan and wrote "I will now request execution…" but
    ended without calling `execute_plan`; the plan stays `proposed` (safe, nothing executed) and needs a manual
    request. Both are `target`-mode goals.
  - **S13 (worker gap):** the initial plan (V2→F1 only) does not use F2, so the event did not "touch" it and no
    replanning ran; but the capacity change made the plan `stale`, leaving the operator with no valid plan and no
    replacement. Not fixed in this evaluation.
- Earlier live cases (Phase 7 V1 breakdown → 400 kg / 7.73 JOD; rehearsal F1→300 → 800 kg / 17.25 JOD) agree
  with S01/S03; they used agent-made initial plans, so they are reported separately and not added to the rate.

## Comparison with baselines (same run, same data/constraints, kg / JOD)
| Sc. | Agent | Plain OR-Tools | Static rules | Nearest facility |
|---|---|---|---|---|
| S01 | 400 / 7.73 | 400 / 7.73 | 400 / 9.74 | 395 / 10.27 |
| S02 | 600 / 9.18 | 600 / 9.18 | 600 / 9.07 | 495 / 10.15 |
| S03 | 800 / 17.25 | 800 / 17.25 | 695 / 18.10 | 795 / 18.24 |
| S04 | 600 / 17.88 | 600 / 17.88 | 485 / 18.72 | 575 / 17.82 |
| S05 | 795 / 18.71 | 795 / 18.71 | 800 / 19.03 | 185 / 11.02 |
| S06 | 600 / 9.18 | 600 / 9.18 | 575 / 8.35 | 595 / 8.76 |
| S07 | 625 / 14.84 | 625 / 14.84 | 600 / 18.25 | 645 / 17.82 |
| S08 | 1000 / 18.82 | 1000 / 18.82 | 975 / 18.45 | 850 / 18.24 |
| S09 | 1000 / 18.82 | 1000 / 18.82 | 1000 / 20.00 | 850 / 18.24 |
| S10 | 400 / 9.12 | 400 / 9.12 | 300 / 7.12 | 395 / 10.27 |
| S11 | 800 / 17.03 | 800 / 17.03 | 810 / 15.60 | 800 / 18.24 |
| S12 | 600 / 9.18 | 600 / 9.18 | 585 / 8.76 | 495 / 10.15 |
| S13 | no plan | 400 / 7.73 | 400 / 7.73 | 150 / 9.63 |

- Agent = plain OR-Tools in 12/12 cases where it produced a plan (it calls the same optimizer); its added value is
  the event handling, explanation and approval workflow, not better numbers.
- Agent vs static rules (12): heavier in 7, same weight in 3 (cheaper in S01, S09; static cheaper in S02), lighter
  in 2 (S05, S11). Agent vs nearest facility (12): heavier in 10, equal weight and cheaper in S11, and in S07
  nearest collects 645 kg vs the 600 kg target at 17.82 JOD vs 14.84.
- The time-limited optimizer is not deterministic run to run: S07 plain was 600 / 7.52 and S11 820 / 16.71 in the
  earlier baseline run; S06 static was 600 / 9.07.

## Other checks (measured 2026-12-14)
- **Agent answers (S07, S11 full answers):** eligible 15, needs info 2, rejected 3 (all correct); F1 and F2 named
  "F1 Synthetic Composting Facility A" / "F2 Synthetic Composting Facility B", never swapped; data labelled synthetic.
- **Environmental report + recommendations (live Groq, schema `bioloop_dashboard`, run `45e86854`):** the agent called
  only `generate_report` (received_actual) and every number matched the tool output: 1000 kg received, avoided
  landfill 264.555, transport 25.142, composting 94.435, net 144.977 kg CO2e (144.977 kg/t), 79.373 km, 9.312 L,
  18.815 JOD. Recommendations: 3 variants simulated, none cheaper or cleaner → the agent said no recommendation
  (no invented savings). `generate_report` now carries the deterministic `recommend()` result for executed plans.

## Assumptions (not measured)
Diesel 0.900 JOD/L (secondary sources), US EPA reference factors, free-flow OSRM times, synthetic data; cost/CO2
optimality is heuristic.

---

# Re-evaluation after fixes (2026-12-14, later the same day)

The original run above (t1, **10/13 = 76.9%**, `docs/evaluation_results.json`) is preserved unchanged.

## Fixes (code)
- **S13, worker gap:** `Worker.apply` now builds a replanning goal from *every* active (proposed/approved) plan the
  event made stale, not only plans that use the changed resource. Goals touched by the event come first, then the
  newest. Still at most `max_goals` (1) agent run per event; any further invalidated goals are listed in
  `result.not_replanned` with an actionable reason ("request a new plan from the AI Agent section"). Executed and
  already-stale plans are never active, so they are not reprocessed. Replanning does not change operational data,
  so it cannot trigger new events (no loop). The prompt says the plan was invalidated without using the changed resource.
- **S07/S11, promised but missing execution request:**
  - New instruction: never announce a tool call for later; call `execute_plan` before the final answer when the
    task asks for it.
  - Bounded completion check for event-triggered runs only: if the run ends with a feasible proposed plan but no
    approval request, the *same* conversation continues **once** with a reminder. The model may still decline.
    There is no forced tool choice, no fixed sequence and no approval.
- Regression tests (mocked LLM, real Postgres; `tests/integration/test_worker.py`): untouched stale plan replanned;
  one goal per event and the others explained; a promise-only run reaches the approval gate; the check runs once
  and the model may decline; user-triggered runs get no check.

## v2: live verification of the three failures (Groq, `docs/evaluation_results_v2.json`)
| Sc. | Outcome | Success | Agent kg / JOD / transport CO2 | Valid | Latency s | Old plan execution |
|---|---|---|---|---|---|---|
| S07 | awaiting approval | ✅ | 600 / 7.52 / 11.90 | ✅ | 29.5 | refused |
| S11 | awaiting approval | ✅ | 820 / 16.71 / 21.44 | ✅ | 29.8 | refused |
| S13 | awaiting approval | ✅ | 400 / 7.73 / 5.27 | ✅ | 43.9 | refused |

3/3 succeeded. The completion check was **not triggered** in any of them: the model called `execute_plan` on its
own (instruction change or run-to-run variation; the check remains a safety net).

## t2: full 13-scenario repeat (Groq, `docs/evaluation_results_t2.json`, same criteria, new schemas)
**6/13 = 46.2% recorded. S01–S06 succeeded with the same numbers as t1** (400/7.73, 600/9.18, 800/17.25,
600/17.88, 795/18.71, 600/9.18), so there is no regression there. **S07–S13 failed before the agent ran:** Groq returned
`429 rate_limited` on all 3 worker attempts. The cause was the free-tier daily **request** limit for
`openai/gpt-oss-120b` ("requests per day (RPD): Limit 100, Used 100"). These failures are kept in the record; they
measure provider quota, not agent behaviour. S08–S10 and S12 have therefore not been re-measured after the fixes.

---

# Final provider: OpenAI gpt-4.1-mini (2026-12-15) — reported separately, never combined with Groq

`LLM_PROVIDER=openai`, model `gpt-4.1-mini`; Groq kept as fallback. Same scenarios, same success criteria, new
schemas `bioloop_eval_oa2_sNN`; raw results `docs/evaluation_results_oa2.json` (smoke run of S01 in
`docs/evaluation_results_oa1.json`, also successful). Token usage observed from the SDK responses.

| Sc. | Event | Success | Agent kg / JOD / transport CO2 | Latency s | Plain OR-Tools | Static rules | Nearest facility |
|---|---|---|---|---|---|---|---|
| S01 | V1 breakdown | ✅ | 400 / 7.73 / 5.27 | 23.7 | 400 / 7.73 | 400 / 9.74 | 395 / 10.27 |
| S02 | V2 breakdown | ✅ | 600 / 9.18 / 16.27 | 23.4 | 600 / 9.18 | 600 / 9.07 | 495 / 10.15 |
| S03 | F1 → 300 kg | ✅ | 800 / 17.25 / 22.87 | 25.8 | 800 / 17.25 | 695 / 18.10 | 795 / 18.24 |
| S04 | F1 → 100 kg | ✅ | 600 / 17.88 / 23.96 | 24.4 | 600 / 17.88 | 485 / 18.63 | 575 / 17.82 |
| S05 | F2 → 200 kg | ✅ | 795 / 18.71 / 24.73 | 24.1 | 795 / 18.71 | 800 / 19.03 | 185 / 11.02 |
| S06 | F2 → 0 kg | ✅ | 600 / 9.18 / 16.27 | 20.9 | 600 / 9.18 | 600 / 9.07 | 595 / 8.76 |
| S07 | goal → target 600 | ✅ | 600 / 7.52 / 11.90 | 26.8 | 600 / 7.52 | 600 / 18.25 | 645 / 17.82 |
| S08 | goal → max recovery | ✅ | 1000 / 18.82 / 25.14 | 24.9 | 1000 / 18.82 | 975 / 18.69 | 850 / 18.24 |
| S09 | V2 available again | ✅ | 1000 / 18.82 / 25.14 | 24.3 | 1000 / 18.82 | 1000 / 20.00 | 850 / 18.24 |
| S10 | (F1=300) V1 breakdown | ✅ | 400 / 9.12 / 7.95 | 22.6 | 400 / 9.12 | 300 / 7.12 | 395 / 10.27 |
| S11 | F1 → 450 (target 800) | ✅ | 820 / 16.71 / 21.44 | 27.5 | 820 / 16.71 | 810 / 15.60 | 800 / 18.24 |
| S12 | V2 breakdown (target 800) | ✅ | 600 / 9.18 / 16.27 | 26.6 | 600 / 9.18 | 585 / 8.76 | 495 / 10.15 |
| S13 | (V1 out) F2 → 150 | ✅ | 400 / 7.73 / 5.27 | 22.9 | 400 / 7.73 | 400 / 7.73 | 150 / 9.63 |

- **OpenAI agentic replanning success: 13/13 = 100%** (target ≥90% met for this provider). Old plan stale 13/13,
  old-plan execution refused 13/13, every new plan independently valid and pending a fresh human approval;
  approvals 0, bookings 0. Latency 20.9–27.5 s (mean 24.5, median 24.3). The completion check was never triggered.
- Agent = plain OR-Tools in 13/13. vs static rules: heavier 6, same weight 6 (agent cheaper in S01, S07, S09;
  static cheaper in S02, S06; equal S13), lighter 1 (S05). vs nearest facility: heavier 12; in S07 nearest
  collects 645 kg vs the 600 kg target at 17.82 JOD vs 7.52.
- **Usage (measured):** 52 model calls, 144,858 input tokens (91,520 cached), 1,101 output tokens →
  **≈ USD 0.032** estimated at USD 0.40 / 0.10 / 1.60 per 1M input / cached / output tokens (price assumption,
  verify on OpenAI's pricing page). Output is small because each run pauses at the approval gate.
- Groq results (t1 76.9%, v2 3/3, t2 6/13 with quota failures) remain as recorded above.
