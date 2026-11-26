"""Run the evaluation harness. Same as `jobscan eval`; extra arguments are passed through.

uv run python eval/run_eval.py --scorer anthropic --no-stability
"""

import sys

from jobscan.cli import app

if __name__ == "__main__":
    app(["eval", *sys.argv[1:]])
