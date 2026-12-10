"""tests package — install offline Gemini guard only under unittest/pytest.

Production must never bootstrap this on incidental import. The sales extractor
previously did ``from tests.gemini_offline import …`` which loaded this module
and patched live Vertex calls inside the uvicorn worker.
"""

from __future__ import annotations

import os
import sys


def _running_under_unit_tests() -> bool:
    if os.getenv("PYTEST_CURRENT_TEST"):
        return True
    joined = " ".join(sys.argv).lower()
    if "unittest" in joined or "pytest" in joined:
        return True
    # pytest may already be imported by the runner before collection.
    if "pytest" in sys.modules or "_pytest" in sys.modules:
        return True
    return False


if _running_under_unit_tests():
    try:
        from tests.gemini_offline import bootstrap_gemini_offline_guard

        bootstrap_gemini_offline_guard()
    except Exception:
        # Never block collection if the guard fails to import.
        pass
