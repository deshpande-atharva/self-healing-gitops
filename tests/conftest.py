import sys
from pathlib import Path

# Make the src/ package and the demo app importable for tests.
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).parent.parent / "demo-app"))
