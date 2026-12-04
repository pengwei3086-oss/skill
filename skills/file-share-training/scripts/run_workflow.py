"""Locate the repository explicitly and forward structured CLI arguments."""
import argparse
import subprocess
import sys
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--project-root", required=True, type=Path)
    parser.add_argument("--python", default=sys.executable)
    args, remaining = parser.parse_known_args()
    root = args.project_root.expanduser().resolve()
    if not (root / "training/workflow.py").is_file():
        parser.error("project-root must contain training/workflow.py")
    return subprocess.call([args.python, "-m", "training.workflow", *remaining], cwd=root)


if __name__ == "__main__":
    raise SystemExit(main())
