"""The Chinese scenarios in setup.feature (step code: conftest.py)."""

import pytest
from pytest_bdd import scenarios

# `votype setup` suggests fixed local ports (8040, 8050, 8317, 8060) and the scenarios start their fake
# services on those and on 8041/8051: one pytest-xdist worker runs them all, one after another.
pytestmark = pytest.mark.xdist_group("suggested-ports")

scenarios("setup.feature")
