"""Pytest bootstrap: make the project root importable (`import main`)."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_rate_limits():
    # The limiter is a process-wide singleton: without a reset, earlier tests
    # spend the 5/minute /api/recommend budget and later ones get 429.
    # main is imported first because limiter storage only exists after init_app.
    import main  # noqa: F401
    from limiter import limiter
    limiter.reset()
