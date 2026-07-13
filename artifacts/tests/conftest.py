"""Pytest configuration for the artifact deployer test suite.

Adds the ``artifacts`` root to ``sys.path`` so the ``common`` package is importable
regardless of the directory pytest is invoked from.
"""

from __future__ import annotations

import sys
from pathlib import Path

_ARTIFACTS_ROOT = Path(__file__).resolve().parent.parent

if str(_ARTIFACTS_ROOT) not in sys.path:
    sys.path.insert(0, str(_ARTIFACTS_ROOT))
