"""Package-qualified runs (`python -m unittest tests.test_x`) import this first; isolate them too."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fleet_test_home  # noqa: E402, F401
