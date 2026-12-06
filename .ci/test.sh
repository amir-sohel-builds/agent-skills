#!/usr/bin/env bash
# Run by the org PR Gate on ubuntu-latest. Same steps as evals.yml.
set -euo pipefail
python3 -m pip install --disable-pip-version-check pyyaml==6.0.2
python3 evals/run_evals.py
