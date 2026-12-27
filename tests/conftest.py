from collections.abc import Iterator

import pytest

from scraper.boards.workday import reset_data_centre_gates


@pytest.fixture(autouse=True)
def _fresh_workday_gates() -> Iterator[None]:
    # Workday's per-data-centre pause is process-wide state: one test's
    # security check must not fail the next test's company.
    reset_data_centre_gates()
    yield
    reset_data_centre_gates()
