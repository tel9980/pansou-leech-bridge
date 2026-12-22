import sys
from pathlib import Path

# Make `import bridge` work regardless of how pytest is invoked.
ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
