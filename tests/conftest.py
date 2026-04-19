import sys
import os

# Ensure project root and veil-test are importable
_root = os.path.dirname(os.path.dirname(__file__))
for _p in [_root, os.path.join(_root, "veil-test")]:
    if _p not in sys.path:
        sys.path.insert(0, _p)
