"""CAS helpers (ADR-0004 'Compare-and-swap' and 'Verification')."""

import pytest

from app.cas import (
    CAS_UPDATE_SQL,
    CurrentRow,
    cas_miss_error,
    format_etag,
    parse_if_match,
    precheck,
)
from app.errors import (
    InvalidIfMatchError,
    InvalidTransitionError,
    PreconditionRequiredError,
    RequestNotFoundError,
    RequestStateConflictError,
)
from app.transitions import RequestState


def test_update_checks_id_tenant_state_and_version_in_one_statement() -> None:
    sql = " ".join(CAS_UPDATE_SQL.split())
    assert sql.startswith("UPDATE requests.spf_requests")
    for condition in (
        "id = :request_id",
        "tenant_id = :tenant_id",
        "state = :from_state",
        "version = :expected_version",
    ):
        assert condition in sql
    assert "version = version + 1" in sql
    assert sql.endswith("RETURNING *")


def test_update_keeps_provider_and_reason_unless_given() -> None:
    sql = " ".join(CAS_UPDATE_SQL.split())
    assert "provider_id = COALESCE(:provider_id, provider_id)" in sql
    assert "reason = COALESCE(:reason, reason)" in sql


@pytest.mark.parametrize("version", [1, 2, 42])
def test_etag_round_trips_through_if_match(version: int) -> None:
    assert parse_if_match(format_etag(version)) == version


def test_etag_is_strong_and_quoted() -> None:
    assert format_etag(1) == '"1"'


def test_version_below_one_is_refused() -> None:
    with pytest.raises(ValueError):
        format_etag(0)


@pytest.mark.parametrize("header", [None, "", "   "])
def test_missing_if_match_is_428(header: str | None) -> None:
    with pytest.raises(PreconditionRequiredError) as exc:
        parse_if_match(header)
    assert exc.value.status_code == 428


@pytest.mark.parametrize("header", ['W/"1"', "*", "1", '"0"', '"-1"', '"1", "2"', '"abc"', '"01"'])
def test_malformed_if_match_is_422(header: str) -> None:
    with pytest.raises(InvalidIfMatchError) as exc:
        parse_if_match(header)
    assert exc.value.status_code == 422
    assert exc.value.code == "VALIDATION_ERROR"


def test_if_match_tolerates_surrounding_spaces() -> None:
    assert parse_if_match('  "7" ') == 7


def test_miss_outside_tenant_is_404() -> None:
    err = cas_miss_error("abc-123", None)
    assert isinstance(err, RequestNotFoundError)
    assert err.status_code == 404


def test_stale_version_is_409_with_current_state_and_version() -> None:
    err = cas_miss_error("abc-123", CurrentRow(state=RequestState.ASSIGNED, version=2))
    assert isinstance(err, RequestStateConflictError)
    assert err.status_code == 409
    assert err.code == "REQUEST_STATE_CONFLICT"
    assert err.extra() == {"current": {"state": "ASSIGNED", "version": 2}}
    assert "ASSIGNED" in err.message


# ADR-0004 "Transition (CAS)" steps 3-4 and the "Stale / missing / malformed
# If-Match" row of the Verification table.
REQ = "5b1f0c2e-8a4d-4c55-9d43-2f0e7d6b1a90"


def test_precheck_returns_from_state_when_current_and_allowed() -> None:
    row = CurrentRow(state=RequestState.REQUESTED, version=1)
    assert precheck(REQ, row, 1, RequestState.ASSIGNED) is RequestState.REQUESTED


def test_precheck_unknown_request_is_404() -> None:
    with pytest.raises(RequestNotFoundError):
        precheck(REQ, None, 1, RequestState.ASSIGNED)


def test_precheck_stale_version_wins_over_invalid_action() -> None:
    # Operator read v1 (REQUESTED); someone cancelled it (v2). Assign is now
    # invalid too, but the client must first learn that the request changed.
    row = CurrentRow(state=RequestState.CANCELLED, version=2)
    with pytest.raises(RequestStateConflictError) as exc:
        precheck(REQ, row, 1, RequestState.ASSIGNED)
    assert exc.value.extra() == {"current": {"state": "CANCELLED", "version": 2}}


def test_precheck_current_version_but_invalid_action_is_409_invalid_transition() -> None:
    row = CurrentRow(state=RequestState.COLLECTED, version=4)
    with pytest.raises(InvalidTransitionError) as exc:
        precheck(REQ, row, 4, RequestState.ASSIGNED)
    assert exc.value.status_code == 409
    assert exc.value.code == "INVALID_TRANSITION"
