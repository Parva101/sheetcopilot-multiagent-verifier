# SheetCopilot Multi-Agent Verifier

Course-project extension of **SheetCopilot** for spreadsheet control from natural-language instructions. The original SheetCopilot agent plans and executes one custom Excel action at a time. This repo adds a second LLM agent that verifies each planned action before it is executed.

This is intentionally framed conservatively: the planner-verifier system improves over the same-subset direct Phase 2 baseline in this repository, but it does **not** beat the imported historical Phase 1 baseline on `Pass@1`.

## Problem

Given:

- an input Excel workbook,
- a natural-language spreadsheet instruction,
- a fixed set of custom spreadsheet action APIs,

the agent must modify the workbook so the final `.xlsx` matches an accepted ground-truth workbook.

Example task:

> Calculate revenue in a new column, create a pivot table in a new sheet, plot a chart from the pivot table, set the chart title, and hide the legend.

## Original SheetCopilot Flow

The original control loop is a state machine:

1. Read workbook state.
2. Ask the planner LLM for the next action.
3. Retrieve detailed documentation for the selected custom API.
4. Ask for the final executable API call.
5. Execute the custom action through the Excel backend.
6. Repeat until the planner says `Done`.

The LLM does not call raw Excel APIs directly. It selects from a fixed custom action space in `agent/config/API_document.yaml`; the Python backend in `agent/Agent/xwAPI.py` executes those actions with Excel COM automation.

## Phase 2 Extension

This repo adds a **planner + verifier** architecture:

```text
Instruction + sheet state
        |
        v
Planner LLM
proposes one custom spreadsheet API call
        |
        v
Verifier LLM
checks candidate action against instruction, current workbook, completed steps, unmet goals, and API list
        |
        +-- APPROVE --> execute original action
        |
        +-- REWRITE --> execute corrected one-action API call
        |
        +-- REJECT  --> send feedback to planner and regenerate
```

The verifier prompt is in `agent/config/prompt.yaml` under `step verification system` and `step verification`.

Additional deterministic guardrails:

- one custom API call per step,
- API name normalization for common hallucinated aliases,
- chart type and boolean literal sanitization,
- execution trace memory,
- simple goal tracking for pivot tables, charts, filters, deletes, chart titles, and legends,
- context-window trimming,
- targeted recovery for common Excel execution failures such as missing destination sheets.

## Results

Metrics are copied from local evaluation artifacts and summarized in `results/metrics_summary.csv`.

| Setting | Total | Exec@1 | Pass@1 | Passed Tasks | Interpretation |
|---|---:|---:|---:|---:|---|
| Imported Phase 1 baseline | 12 | 83.33% | 50.00% | 6 | Historical artifact from Phase 1 logs. Not a same-run Phase 2 comparison. |
| Phase 2 direct baseline | 12 | 100.00% | 25.00% | 3 | Same 12-task subset, verifier disabled. |
| Phase 2 planner + verifier | 12 | 100.00% | 41.67% | 5 | Same 12-task subset, verifier enabled. |
| Smoke direct baseline | 2 | 100.00% | 0.00% | 0 | Two-task smoke subset, verifier disabled. |
| Smoke planner + verifier | 2 | 100.00% | 100.00% | 2 | Two-task smoke subset, verifier enabled. |

The honest claim supported by these artifacts:

- The planner-verifier architecture improved `Pass@1` over the same-subset Phase 2 direct baseline by **+16.67 percentage points**.
- It preserved `Exec@1 = 100%` on that subset.
- It did **not** exceed the imported Phase 1 baseline `Pass@1` of `50.00%`.

## Metrics

- `Exec@1`: the agent completed one attempt and produced an executable output workbook.
- `Pass@1`: the output workbook matched at least one accepted ground-truth workbook under the benchmark check rules.
- `@1`: one attempt per task. The configs use `repeat: 1`.

## Repository Layout

```text
agent/
  Agent/                 # Agent state machine and Excel backend
  config/                # Sanitized configs, prompts, custom API docs
  main.py                # Run agent on a task spreadsheet
  evaluation.py          # Compare generated workbooks to ground truth
dataset/
  dataset_phase2_12tasks.xlsx
  dataset_phase2_smoke.xlsx
  task_sheets/           # Source workbooks needed by the included subset
  task_sheet_answers_v2/ # Ground-truth workbooks and check YAMLs for included subset
results/
  *_eval_result.yaml     # Evaluation artifacts
  metrics_summary.csv
scripts/
  run_smoke_ab.py
  compare_eval.py
  make_phase2_subset.py
```

## Local Setup

This project requires Windows with Microsoft Excel installed because the backend uses Excel COM automation through `pywin32`.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

Set your API key in the shell:

```powershell
$env:OPENAI_API_KEY = "your_openai_api_key_here"
```

Optional model override:

```powershell
$env:OPENAI_MODEL = "gpt-4o-mini"
```

The YAML configs intentionally contain no API keys. Do not commit `.env` files or generated `exp_config.yaml` files.

## Run Smoke A/B

```powershell
python scripts/run_smoke_ab.py
```

This runs:

```powershell
cd agent
python main.py -c config/config_smoke_baseline.yaml
python evaluation.py -c config/config_smoke_baseline.yaml
python main.py -c config/config_smoke_phase2.yaml
python evaluation.py -c config/config_smoke_phase2.yaml
cd ..
```

## Run Full 12-Task Subset

```powershell
cd agent
python main.py -c config/config_baseline_12tasks.yaml
python evaluation.py -c config/config_baseline_12tasks.yaml
python main.py -c config/config_phase2.yaml
python evaluation.py -c config/config_phase2.yaml
cd ..
```

Compare freshly generated eval files:

```powershell
python scripts/compare_eval.py `
  --baseline agent/results_phase2_baseline/eval_result.yaml `
  --phase2 agent/results_phase2_verifier/eval_result.yaml
```

Compare included result artifacts:

```powershell
python scripts/compare_eval.py `
  --baseline results/phase2_direct_baseline_eval_result.yaml `
  --phase2 results/phase2_planner_verifier_eval_result.yaml
```

## Reproducibility Notes

- The included result files are artifacts from a local course experiment.
- LLM calls use stochastic decoding (`temperature: 1.0`), so exact task-level results can vary.
- The sanitized configs default to `gpt-4o-mini` for accessibility. Use `OPENAI_MODEL` or edit YAML configs if you want to use another OpenAI-compatible model.
- Excel COM behavior can vary by local Excel version and Windows environment.

## Citation

Original SheetCopilot paper:

```bibtex
@article{li2023sheetcopilot,
  title={SheetCopilot: Bringing Software Productivity to the Next Level through Large Language Models},
  author={Li, Hongxin and others},
  journal={arXiv preprint arXiv:2305.19308},
  year={2023}
}
```

## License

This repository includes the GPL-3.0 license from the local SheetCopilot codebase. See `LICENSE` and `NOTICE.md`.
