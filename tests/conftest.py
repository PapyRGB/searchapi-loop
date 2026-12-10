"""Fixtures are generated (deterministic, seed 42) rather than committed: see make_fixtures.py."""
import runpy
from pathlib import Path

if not (Path(__file__).parent / "fixtures" / "broken").exists():
    runpy.run_path(str(Path(__file__).parent / "make_fixtures.py"))
