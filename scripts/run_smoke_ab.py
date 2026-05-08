import argparse
import subprocess
import sys
from pathlib import Path


def run_cmd(command, workdir):
    print(f"\n[run] {' '.join(command)}")
    result = subprocess.run(command, cwd=workdir, check=False)
    if result.returncode != 0:
        raise RuntimeError(f"Command failed with code {result.returncode}: {' '.join(command)}")


def main():
    parser = argparse.ArgumentParser(
        description="Run A/B smoke test (baseline vs phase2) on tiny subset."
    )
    parser.add_argument(
        "--project-root",
        default=".",
        help="SheetCopilot repo root",
    )
    parser.add_argument(
        "--skip-generate-subset",
        action="store_true",
        help="Skip making smoke subset xlsx",
    )
    args = parser.parse_args()

    root = Path(args.project_root).resolve()
    agent_dir = root / "agent"
    py = sys.executable
    print(f"[info] Using interpreter: {py}")

    if not args.skip_generate_subset:
        run_cmd([py, "scripts/make_smoke_subset.py"], root)

    run_cmd([py, "main.py", "-c", "config/config_smoke_baseline.yaml"], agent_dir)
    run_cmd([py, "evaluation.py", "-c", "config/config_smoke_baseline.yaml"], agent_dir)
    run_cmd([py, "main.py", "-c", "config/config_smoke_phase2.yaml"], agent_dir)
    run_cmd([py, "evaluation.py", "-c", "config/config_smoke_phase2.yaml"], agent_dir)

    run_cmd(
        [
            py,
            "scripts/compare_eval.py",
            "--baseline",
            "agent/results_smoke_baseline/eval_result.yaml",
            "--phase2",
            "agent/results_smoke_phase2/eval_result.yaml",
        ],
        root,
    )


if __name__ == "__main__":
    main()
