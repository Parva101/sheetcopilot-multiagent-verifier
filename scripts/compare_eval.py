import argparse
from pathlib import Path

import yaml


def load_metrics(eval_path: Path, repeat_id: int):
    with eval_path.open("r", encoding="utf-8") as f:
        data = yaml.load(f, Loader=yaml.Loader)

    metrics = data["check_result_each_repeat"][repeat_id]["eval_results"]
    return metrics


def main():
    parser = argparse.ArgumentParser(description="Compare two SheetCopilot eval_result.yaml files.")
    parser.add_argument("--baseline", required=True, help="Path to baseline eval_result.yaml")
    parser.add_argument("--improved", required=True, help="Path to improved-system eval_result.yaml")
    parser.add_argument("--repeat-id", type=int, default=1, help="Repeat id to compare (default: 1)")
    args = parser.parse_args()

    baseline_metrics = load_metrics(Path(args.baseline), args.repeat_id)
    improved_metrics = load_metrics(Path(args.improved), args.repeat_id)

    baseline_exec = baseline_metrics["Exec@1"]
    baseline_pass = baseline_metrics["Pass@1"]
    improved_exec = improved_metrics["Exec@1"]
    improved_pass = improved_metrics["Pass@1"]

    print("Metric Comparison")
    print(f"Baseline Exec@1: {baseline_exec:.4f}")
    print(f"Improved Exec@1: {improved_exec:.4f}")
    print(f"Delta    Exec@1: {improved_exec - baseline_exec:+.4f}")
    print("")
    print(f"Baseline Pass@1: {baseline_pass:.4f}")
    print(f"Improved Pass@1: {improved_pass:.4f}")
    print(f"Delta    Pass@1: {improved_pass - baseline_pass:+.4f}")


if __name__ == "__main__":
    main()
