"""Evaluate a saved v006 or baseline run with the shared PearlRCA protocol.

Example: python evaluate_unified.py --run-dir <run-directory>
No model calls and no changes to diagnosis artifacts are made.
"""
from pathlib import Path
import runpy
import sys

common = Path(__file__).resolve().parents[2] / 'baselines' / '_build' / 'agent_common'
if not (common / 'evaluate.py').is_file():
    raise FileNotFoundError(f'Shared scorer is missing: {common}')
sys.path.insert(0, str(common))
runpy.run_path(str(common / 'evaluate.py'), run_name='__main__')
