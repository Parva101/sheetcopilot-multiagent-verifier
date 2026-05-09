# SheetCopilot Multi-Agent Verifier

Course-project extension of **SheetCopilot** for spreadsheet control from natural-language instructions, shared publicly for reproducibility and reuse. This repository keeps the original custom Excel action interface and adds an improved planner-verifier system that checks each planned action before it is executed.

The main comparison is between a SheetCopilot-style baseline with the verifier disabled and the improved planner-verifier system, both run on the original SheetCopilot benchmark.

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

## Improved System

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

Full 221-task benchmark run with `gpt-5.4-nano`. Both rows use the configs in this repository and the same benchmark split.

| Setting | Total | Exec@1 | Pass@1 | Passed Tasks | Interpretation |
|---|---:|---:|---:|---:|---|
| Baseline | 221 | 91.86% | 23.53% | 52 | SheetCopilot-style planner/executor loop with the verifier disabled; 203 tasks executed successfully. |
| Improved planner + verifier | 221 | 93.21% | 41.63% | 92 | Verifier enabled; 206 tasks executed successfully and 92 passed the ground-truth checks. |
| Improvement | 221 | +1.35 pts | +18.10 pts | +40 | Difference between the two rows above. |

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
  dataset.xlsx           # Original SheetCopilot benchmark task metadata
  task_sheets/           # Original source workbooks
  task_sheet_answers_v2/ # Ground-truth workbooks and check YAMLs
scripts/
  compare_eval.py
```

## Local Setup

This project requires Windows with Microsoft Excel installed because the backend uses Excel COM automation through `pywin32`.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

Set your API key in the shell, or copy `.env.example` to `.env` and set the same variables there:

```powershell
$env:OPENAI_API_KEY = "your_openai_api_key_here"
```

Optional model override:

```powershell
$env:OPENAI_MODEL = "gpt-5.4-nano"
```

## Dataset

The original SheetCopilot benchmark data needed for reproduction is included under `dataset/`:

```text
dataset/
  dataset.xlsx
  task_sheets/
  task_sheet_answers_v2/
```

## Run Full Benchmark

```powershell
cd agent
python main.py -c config/config_baseline.yaml
python evaluation.py -c config/config_baseline.yaml
python main.py -c config/config_improved.yaml
python evaluation.py -c config/config_improved.yaml
cd ..

python scripts/compare_eval.py `
  --baseline agent/results_baseline/eval_result.yaml `
  --improved agent/results_improved/eval_result.yaml
```

## Reproducibility Notes

- The full benchmark dataset is included under `dataset/`.
- LLM calls use stochastic decoding (`temperature: 1.0`), so exact task-level results can vary.
- The sanitized configs default to `gpt-5.4-nano`. Use `OPENAI_MODEL` or edit YAML configs if you want to use another OpenAI-compatible model.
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

This repository preserves the GPL-3.0 license from the SheetCopilot codebase. See `LICENSE` and `NOTICE.md`.
