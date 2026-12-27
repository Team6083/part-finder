import pytest

import throttle
from parsers import set_allowed_hosts


@pytest.fixture(autouse=True)
def _reset_server_globals():
    """create_app turns these on for the whole process; don't let one test's server affect the next."""
    yield
    throttle.configure(None)
    set_allowed_hosts(None)
