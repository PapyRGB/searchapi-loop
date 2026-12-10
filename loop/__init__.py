"""SearchApi daily integrity loop."""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCHEMAS_DIR = Path(__file__).resolve().parent / "schemas"
STATE_DIR = ROOT / "state"
