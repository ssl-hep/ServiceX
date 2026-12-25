import pytest

from servicex_orchestrator.activities.datasets import lookup_error_text
from servicex_orchestrator.models import (
    LOOKUP_BAD_NAME,
    LOOKUP_DOES_NOT_EXIST,
    LOOKUP_INTERNAL_FAILURE,
)


@pytest.mark.parametrize(
    "status, message, expected",
    [
        (
            LOOKUP_DOES_NOT_EXIST,
            "DatasetNotFound: NoSuchDatasetException: mc23:foo not found",
            "mc23:foo not found",
        ),
        (
            LOOKUP_BAD_NAME,
            "BadDID: BadDatasetNameException: Scope is not found: foo",
            "Scope is not found: foo",
        ),
        # A finder that raises the ApplicationError itself adds no exception name.
        (
            LOOKUP_DOES_NOT_EXIST,
            "DatasetNotFound: mc23:foo is gone",
            "mc23:foo is gone",
        ),
        # Nothing to strip, however much the text looks like it.
        (LOOKUP_DOES_NOT_EXIST, "mc23:foo not found", "mc23:foo not found"),
        (LOOKUP_DOES_NOT_EXIST, "Invalid release: 2020", "Invalid release: 2020"),
        (LOOKUP_DOES_NOT_EXIST, "DatasetNotFound: NoSuchDatasetException: ", None),
        (LOOKUP_DOES_NOT_EXIST, "", None),
        (LOOKUP_BAD_NAME, "BadDID: a\x00b", "ab"),
        # Operators need the type: the status doesn't give it.
        (
            LOOKUP_INTERNAL_FAILURE,
            "AuthFailed: AuthFailedException: no proxy",
            "AuthFailed: AuthFailedException: no proxy",
        ),
    ],
)
def test_lookup_error_text(status, message, expected):
    assert lookup_error_text(status, message) == expected
