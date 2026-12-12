"""Only the documented contract mismatch may be isolated, never setup errors."""
import pytest


class ContractFailure(AssertionError):
    pass


def require(condition, detail):
    if not condition:
        raise ContractFailure(detail)


def known(issue, summary):
    def mark(function):
        expected = pytest.mark.xfail(
            strict=True, raises=ContractFailure, reason=f"{issue} {summary}"
        )
        return pytest.mark.known(issue)(expected(function))
    return mark
