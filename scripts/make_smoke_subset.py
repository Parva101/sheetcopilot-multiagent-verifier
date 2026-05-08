import argparse
from pathlib import Path

import pandas as pd


DEFAULT_TASKS = [
    "2_BoomerangSales",
    "25_EasyGDPBreakdown",
]


def parse_task(task_name: str):
    order_id, sheet_name = task_name.split("_", 1)
    return int(order_id), sheet_name


def main():
    parser = argparse.ArgumentParser(
        description="Create a tiny smoke-test subset for fast A/B architecture checks."
    )
    parser.add_argument(
        "--input",
        default="dataset/dataset.xlsx",
        help="Path to original dataset.xlsx",
    )
    parser.add_argument(
        "--output",
        default="dataset/dataset_phase2_smoke.xlsx",
        help="Output path for smoke subset",
    )
    parser.add_argument(
        "--tasks",
        nargs="+",
        default=DEFAULT_TASKS,
        help="Task ids in [Order]_[SheetName] format",
    )
    args = parser.parse_args()

    source_path = Path(args.input)
    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    df = pd.read_excel(source_path, header=0)
    subset_rows = []

    for task_name in args.tasks:
        order_id, expected_sheet_name = parse_task(task_name)
        row = df.iloc[order_id - 1]
        actual_sheet_name = row["Sheet Name"]
        if actual_sheet_name != expected_sheet_name:
            raise ValueError(
                f"Task {task_name} mismatch at row {order_id}: expected '{expected_sheet_name}', got '{actual_sheet_name}'"
            )
        subset_rows.append(row)

    subset_df = pd.DataFrame(subset_rows)
    subset_df.to_excel(output_path, index=False)
    print(f"Saved {len(subset_df)} smoke tasks to {output_path}")


if __name__ == "__main__":
    main()
