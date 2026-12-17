"""Unit tests for ``app.nlp.opportunity_service.sync_opportunities``.

The service is exercised through its public entry point against a small
in-memory fake Supabase client defined below. The fake records every read
(table, columns, filters, ordering, range) and every upsert (payload, conflict
key) and applies upserts like PostgREST does: an existing row keeps every
column that is not in the payload, a new row gets the column defaults.

The fake deliberately has no ``insert``/``update``/``delete`` methods and
rejects upserts to any table but ``opportunities``, so any other write path
fails a test.
"""

from __future__ import annotations

import copy
import dataclasses
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
from postgrest.exceptions import APIError

from app.nlp import opportunity_service as service
from app.nlp.opportunity_service import (
    OpportunityServiceError,
    OpportunitySyncResult,
    OpportunityValidationError,
    sync_opportunities,
)

# --------------------------------------------------------------------------
# Constants and builders
# --------------------------------------------------------------------------

PAGE_SIZE = service.PAGE_SIZE
WRITE_CHUNK_SIZE = service.WRITE_CHUNK_SIZE

MATCHES = "trend_product_matches"
OPPORTUNITIES = "opportunities"
READ_COLUMNS = "workspace_id,trend_id,product_id,match_score,match_reason"
CONFLICT_KEY = "workspace_id,product_id,trend_id"
PAYLOAD_KEYS = {
    "workspace_id",
    "product_id",
    "trend_id",
    "match_score",
    "match_reason",
    "updated_at",
}


def uid(kind: int, n: int = 1) -> str:
    """Deterministic UUID: ``kind`` selects the entity family, ``n`` the instance."""
    return f"{kind:08d}-0000-4000-8000-{n:012d}"


WS_A, WS_B = uid(5, 1), uid(5, 2)
P1, P2 = uid(1, 1), uid(1, 2)


def trend(n: int) -> str:
    return uid(2, n)


T1, T2, T3, T4 = trend(1), trend(2), trend(3), trend(4)

# Hex-letter identifiers, used to check case normalisation.
HEX_WS = "abcdef01-2345-4678-89ab-cdef01234567"
HEX_PRODUCT = "fedcba98-7654-4321-8fed-cba987654321"
HEX_TREND = "0a1b2c3d-4e5f-4a6b-8c7d-8e9f0a1b2c3d"


def match_row(
    workspace: str = WS_A,
    product: str = P1,
    trend_id: str = T1,
    score: Any = 0.5,
    reason: Any = "reason",
) -> dict[str, Any]:
    return {
        "workspace_id": workspace,
        "product_id": product,
        "trend_id": trend_id,
        "match_score": score,
        "match_reason": reason,
    }


def opportunity_row(
    workspace: str = WS_A,
    product: str = P1,
    trend_id: str = T1,
    score: Any = 0.5,
    reason: Any = "reason",
    status: str = "pending",
    n: int = 1,
) -> dict[str, Any]:
    return {
        "id": uid(3, n),
        "workspace_id": workspace,
        "product_id": product,
        "trend_id": trend_id,
        "match_score": score,
        "match_reason": reason,
        "status": status,
        "created_at": "2026-12-01T10:00:00+00:00",
        "updated_at": "2026-12-01T10:00:00+00:00",
    }


def bulk_matches(count: int, workspace: str = WS_A, product: str = P1) -> list[dict[str, Any]]:
    return [
        match_row(workspace, product, trend(i), 0.5, f"reason {i}") for i in range(1, count + 1)
    ]


def bulk_opportunities(count: int) -> list[dict[str, Any]]:
    return [
        opportunity_row(trend_id=trend(i), reason=f"reason {i}", n=i) for i in range(1, count + 1)
    ]


def chunk_sizes(count: int) -> list[int]:
    """Expected sizes of the upsert chunks for ``count`` payload rows."""
    return [WRITE_CHUNK_SIZE] * (count // WRITE_CHUNK_SIZE) + (
        [count % WRITE_CHUNK_SIZE] if count % WRITE_CHUNK_SIZE else []
    )


def page_ranges(count: int) -> list[tuple[int, int]]:
    """Expected ``range`` calls when reading ``count`` rows page by page."""
    return [(i * PAGE_SIZE, i * PAGE_SIZE + PAGE_SIZE - 1) for i in range(count // PAGE_SIZE + 1)]


# --------------------------------------------------------------------------
# Fake Supabase client
# --------------------------------------------------------------------------


@dataclass
class ReadCall:
    table: str
    columns: str
    filters: list[tuple[str, Any]]
    orders: list[str]
    range: tuple[int, int] | None


@dataclass
class UpsertCall:
    index: int
    payload: list[dict[str, Any]]
    on_conflict: str | None


@dataclass
class _Response:
    data: Any


class FakeQuery:
    def __init__(self, client: FakeSupabase, table: str) -> None:
        self._client = client
        self._table = table
        self._columns = "*"
        self._filters: list[tuple[str, Any]] = []
        self._orders: list[str] = []
        self._range: tuple[int, int] | None = None
        self._upsert_payload: list[dict[str, Any]] | None = None
        self._on_conflict: str | None = None

    def select(self, columns: str) -> FakeQuery:
        self._columns = columns
        return self

    def eq(self, column: str, value: Any) -> FakeQuery:
        self._filters.append((column, value))
        return self

    def order(self, column: str) -> FakeQuery:
        self._orders.append(column)
        return self

    def range(self, start: int, end: int) -> FakeQuery:
        self._range = (start, end)
        return self

    def upsert(self, payload: list[dict[str, Any]], on_conflict: str | None = None) -> FakeQuery:
        self._upsert_payload = payload
        self._on_conflict = on_conflict
        return self

    def execute(self) -> _Response:
        if self._upsert_payload is not None:
            return self._client.run_upsert(self._table, self._upsert_payload, self._on_conflict)
        return self._client.run_select(self._table, self)


class FakeSupabase:
    def __init__(
        self,
        matches: list[dict[str, Any]] | None = None,
        opportunities: list[dict[str, Any]] | None = None,
        *,
        leaky_columns: set[str] | None = None,
        read_errors: dict[tuple[str, int], Exception] | None = None,
        upsert_errors: dict[int, Exception] | None = None,
        data_overrides: dict[str, Any] | None = None,
    ) -> None:
        self.tables: dict[str, list[dict[str, Any]]] = {
            MATCHES: copy.deepcopy(matches or []),
            OPPORTUNITIES: copy.deepcopy(opportunities or []),
        }
        # Columns whose ``eq`` filter the fake ignores, to model rows that slip
        # past the database filter so the service's own checks can be tested.
        self.leaky_columns = leaky_columns or set()
        self.read_errors = read_errors or {}  # (table, nth read of that table) -> error
        self.upsert_errors = upsert_errors or {}  # nth upsert call -> error
        self.data_overrides = data_overrides or {}  # table -> raw response data
        self.reads: list[ReadCall] = []
        self.upserts: list[UpsertCall] = []
        self._read_counts: dict[str, int] = {}
        self._next_id = 1000

    def table(self, name: str) -> FakeQuery:
        return FakeQuery(self, name)

    # reads
    def run_select(self, table: str, query: FakeQuery) -> _Response:
        self.reads.append(
            ReadCall(table, query._columns, list(query._filters), list(query._orders), query._range)
        )
        self._read_counts[table] = self._read_counts.get(table, 0) + 1

        error = self.read_errors.get((table, self._read_counts[table]))
        if error is not None:
            raise error
        if table in self.data_overrides:
            return _Response(copy.deepcopy(self.data_overrides[table]))

        rows = [
            r
            for r in self.tables[table]
            if all(col in self.leaky_columns or r.get(col) == val for col, val in query._filters)
        ]
        rows.sort(key=lambda r: tuple(str(r.get(col, "")) for col in query._orders))
        if query._range is not None:
            rows = rows[query._range[0] : query._range[1] + 1]
        return _Response(copy.deepcopy(rows))

    # writes
    def run_upsert(
        self, table: str, payload: list[dict[str, Any]], on_conflict: str | None
    ) -> _Response:
        assert table == OPPORTUNITIES, f"unexpected write to {table}"
        call = UpsertCall(len(self.upserts) + 1, copy.deepcopy(payload), on_conflict)
        self.upserts.append(call)

        error = self.upsert_errors.get(call.index)
        if error is not None:
            raise error  # The failing chunk is not applied.

        keys = (on_conflict or "id").split(",")
        index = {tuple(r.get(k) for k in keys): r for r in self.tables[table]}
        for item in payload:
            existing = index.get(tuple(item.get(k) for k in keys))
            if existing is not None:
                existing.update(copy.deepcopy(item))  # Only payload columns change.
                continue
            self._next_id += 1
            row = {
                "id": uid(9, self._next_id),
                "status": "pending",  # Column default.
                "created_at": "2026-12-18T00:00:00+00:00",
            }
            row.update(copy.deepcopy(item))
            self.tables[table].append(row)
            index[tuple(row.get(k) for k in keys)] = row
        return _Response(copy.deepcopy(payload))

    # inspection helpers
    def opportunities(self, **where: Any) -> list[dict[str, Any]]:
        return [
            copy.deepcopy(r)
            for r in self.tables[OPPORTUNITIES]
            if all(r.get(k) == v for k, v in where.items())
        ]

    def opportunity(self, workspace: str, product: str, trend_id: str) -> dict[str, Any]:
        (row,) = self.opportunities(workspace_id=workspace, product_id=product, trend_id=trend_id)
        return row

    def reads_of(self, table: str) -> list[ReadCall]:
        return [r for r in self.reads if r.table == table]

    def payload_rows(self) -> list[dict[str, Any]]:
        return [item for call in self.upserts for item in call.payload]


def sync(db: FakeSupabase, workspace: Any = WS_A, product: Any = None) -> OpportunitySyncResult:
    return sync_opportunities(db, workspace, product)


def counts(result: OpportunitySyncResult) -> tuple[int, int, int, int]:
    return result.matches_read, result.created, result.updated, result.unchanged


# --------------------------------------------------------------------------
# 1. Identifier validation
# --------------------------------------------------------------------------


class TestIdentifierValidation:
    @pytest.mark.parametrize(
        "bad",
        ["not-a-uuid", "", "1234", "zzzzzzzz-0000-4000-8000-000000000001", None, 12345, object()],
    )
    def test_malformed_workspace_id_is_rejected_before_any_database_call(self, bad):
        db = FakeSupabase(matches=[match_row()])

        with pytest.raises(OpportunityValidationError, match="workspace_id must be a valid UUID."):
            sync_opportunities(db, bad)

        assert db.reads == [] and db.upserts == []

    @pytest.mark.parametrize("bad", ["not-a-uuid", "", "1234", 12345, object()])
    def test_malformed_product_id_is_rejected_before_any_database_call(self, bad):
        db = FakeSupabase(matches=[match_row()])

        with pytest.raises(OpportunityValidationError, match="product_id must be a valid UUID."):
            sync_opportunities(db, WS_A, bad)

        assert db.reads == [] and db.upserts == []

    def test_validation_error_is_a_value_error_not_a_service_error(self):
        with pytest.raises(ValueError) as caught:
            sync_opportunities(FakeSupabase(), "bad")

        assert not isinstance(caught.value, OpportunityServiceError)

    def test_workspace_is_validated_before_product(self):
        with pytest.raises(OpportunityValidationError, match="workspace_id"):
            sync_opportunities(FakeSupabase(), "bad", "also-bad")

    @pytest.mark.parametrize(
        "workspace",
        [HEX_WS, HEX_WS.upper(), UUID(HEX_WS), "{" + HEX_WS + "}", HEX_WS.replace("-", "")],
        ids=["lower", "upper", "uuid-object", "braces", "no-hyphens"],
    )
    def test_valid_workspace_forms_are_normalised_to_canonical_lowercase(self, workspace):
        db = FakeSupabase()

        result = sync_opportunities(db, workspace)

        assert result.workspace_id == HEX_WS
        assert result.product_id is None
        assert db.reads_of(MATCHES)[0].filters == [("workspace_id", HEX_WS)]

    @pytest.mark.parametrize("product", [HEX_PRODUCT, HEX_PRODUCT.upper(), UUID(HEX_PRODUCT)])
    def test_valid_product_forms_are_normalised_and_used_as_filter(self, product):
        db = FakeSupabase()

        result = sync_opportunities(db, WS_A, product)

        assert result.product_id == HEX_PRODUCT
        expected = [("workspace_id", WS_A), ("product_id", HEX_PRODUCT)]
        assert db.reads_of(MATCHES)[0].filters == expected
        assert db.reads_of(OPPORTUNITIES)[0].filters == expected


# --------------------------------------------------------------------------
# 2. Creating opportunities
# --------------------------------------------------------------------------


class TestCreation:
    def test_new_matches_become_pending_opportunities_with_one_upsert(self):
        db = FakeSupabase(
            matches=[
                match_row(trend_id=T1, score=0.9, reason="first"),
                match_row(trend_id=T2, score=0.4, reason="second"),
                match_row(product=P2, trend_id=T1, score=0.7, reason="third"),
            ]
        )

        result = sync(db)

        assert counts(result) == (3, 3, 0, 0)
        assert len(db.upserts) == 1
        assert db.upserts[0].on_conflict == CONFLICT_KEY
        rows = db.opportunities()
        assert len(rows) == 3 and all(r["status"] == "pending" for r in rows)
        assert db.opportunity(WS_A, P1, T1)["match_score"] == 0.9
        assert db.opportunity(WS_A, P1, T2)["match_reason"] == "second"
        assert db.opportunity(WS_A, P2, T1)["match_score"] == 0.7

    def test_payload_contains_exactly_the_synchronized_columns(self):
        db = FakeSupabase(matches=[match_row(score=0.25, reason="why")])

        sync(db)

        (item,) = db.payload_rows()
        assert set(item) == PAYLOAD_KEYS
        assert item["workspace_id"] == WS_A and item["product_id"] == P1 and item["trend_id"] == T1
        assert item["match_score"] == 0.25 and item["match_reason"] == "why"
        stamp = datetime.fromisoformat(item["updated_at"])
        assert stamp.utcoffset() == timedelta(0)  # Timezone-aware UTC.

    def test_every_payload_row_of_one_run_shares_one_timestamp(self):
        db = FakeSupabase(matches=bulk_matches(WRITE_CHUNK_SIZE * 2 + 5))

        sync(db)

        assert len({item["updated_at"] for item in db.payload_rows()}) == 1

    def test_none_score_and_reason_are_stored_as_none(self):
        db = FakeSupabase(matches=[match_row(score=None, reason=None)])

        result = sync(db)

        assert counts(result) == (1, 1, 0, 0)
        row = db.opportunity(WS_A, P1, T1)
        assert row["match_score"] is None and row["match_reason"] is None

    def test_reads_are_scoped_ordered_and_start_at_the_first_page(self):
        db = FakeSupabase()

        sync(db)

        for table in (MATCHES, OPPORTUNITIES):
            (read,) = db.reads_of(table)
            assert read.columns == READ_COLUMNS
            assert read.filters == [("workspace_id", WS_A)]
            assert read.orders == ["trend_id", "product_id"]
            assert read.range == (0, PAGE_SIZE - 1)

    def test_duplicate_match_rows_collapse_into_one_opportunity_last_row_wins(self):
        db = FakeSupabase(
            matches=[match_row(score=0.1, reason="old"), match_row(score=0.9, reason="new")]
        )

        result = sync(db)

        assert counts(result) == (1, 1, 0, 0)
        (row,) = db.opportunities()
        assert (row["match_score"], row["match_reason"]) == (0.9, "new")

    def test_identifiers_from_match_rows_are_normalised_to_canonical_form(self):
        upper = match_row(HEX_WS.upper(), HEX_PRODUCT.upper(), HEX_TREND.upper())
        db = FakeSupabase(matches=[upper], leaky_columns={"workspace_id", "product_id"})

        sync(db, HEX_WS)

        (item,) = db.payload_rows()
        assert (item["workspace_id"], item["product_id"], item["trend_id"]) == (
            HEX_WS,
            HEX_PRODUCT,
            HEX_TREND,
        )


# --------------------------------------------------------------------------
# 3 & 4. Updating changed rows, skipping unchanged ones
# --------------------------------------------------------------------------


class TestUpdatesAndUnchanged:
    @pytest.mark.parametrize(
        ("old", "new"),
        [
            ((0.5, "same"), (0.8, "same")),  # Score only.
            ((0.5, "old"), (0.5, "new")),  # Reason only.
            ((0.5, "old"), (0.8, "new")),  # Both.
            ((None, "same"), (0.5, "same")),  # None -> value.
            ((0.5, "same"), (None, "same")),  # Value -> None.
            ((0.5, None), (0.5, "now explained")),
            ((0.5, "now removed"), (0.5, None)),
            ((0.5, "reason"), (0.5, "reason ")),  # Whitespace is a change.
        ],
        ids=[
            "score",
            "reason",
            "both",
            "score-from-none",
            "score-to-none",
            "reason-from-none",
            "reason-to-none",
            "whitespace",
        ],
    )
    def test_changed_score_or_reason_is_updated_in_place(self, old, new):
        existing = opportunity_row(score=old[0], reason=old[1], status="accepted")
        db = FakeSupabase(
            matches=[match_row(score=new[0], reason=new[1])], opportunities=[existing]
        )

        result = sync(db)

        assert counts(result) == (1, 0, 1, 0)
        (row,) = db.opportunities()  # Updated in place, no duplicate.
        assert (row["match_score"], row["match_reason"]) == new
        assert row["id"] == existing["id"] and row["status"] == "accepted"
        assert row["created_at"] == existing["created_at"]
        assert row["updated_at"] != existing["updated_at"]

    def test_unchanged_matches_cause_no_upsert_and_no_row_change(self):
        existing = [opportunity_row(trend_id=T1, n=1), opportunity_row(trend_id=T2, n=2)]
        db = FakeSupabase(
            matches=[match_row(trend_id=T1), match_row(trend_id=T2)], opportunities=existing
        )

        result = sync(db)

        assert counts(result) == (2, 0, 0, 2)
        assert db.upserts == []
        assert db.opportunities() == existing

    def test_only_created_and_updated_rows_are_written_in_a_mixed_run(self):
        db = FakeSupabase(
            matches=[
                match_row(trend_id=T1),  # Unchanged.
                match_row(trend_id=T2, score=0.9),  # Updated.
                match_row(trend_id=T3),  # Created.
            ],
            opportunities=[
                opportunity_row(trend_id=T1, n=1),
                opportunity_row(trend_id=T2, n=2),
            ],
        )

        sync(db)

        assert sorted(item["trend_id"] for item in db.payload_rows()) == [T2, T3]

    @pytest.mark.parametrize(
        ("stored", "incoming"),
        [
            (0.5, 0.50),
            (1, 1.0),
            (1.0, 1),
            (0, 0.0),
            ("0.50", 0.5),  # Numeric columns can come back as strings.
            (Decimal("0.500"), 0.5),
            (None, None),
        ],
        ids=[
            "0.5-vs-0.50",
            "int-vs-float-one",
            "float-vs-int-one",
            "int-vs-float-zero",
            "string-numeric",
            "decimal",
            "both-none",
        ],
    )
    def test_numerically_equal_scores_are_treated_as_unchanged(self, stored, incoming):
        db = FakeSupabase(
            matches=[match_row(score=incoming)], opportunities=[opportunity_row(score=stored)]
        )

        result = sync(db)

        assert counts(result) == (1, 0, 0, 1)
        assert db.upserts == []

    def test_unparseable_stored_score_counts_as_changed_instead_of_failing(self):
        db = FakeSupabase(
            matches=[match_row(score=0.5)], opportunities=[opportunity_row(score="n/a")]
        )

        result = sync(db)

        assert counts(result) == (1, 0, 1, 0)
        assert db.opportunity(WS_A, P1, T1)["match_score"] == 0.5

    def test_existing_identifiers_in_other_case_still_match_the_same_opportunity(self):
        existing = opportunity_row(HEX_WS, HEX_PRODUCT, HEX_TREND)
        db = FakeSupabase(
            matches=[match_row(HEX_WS.upper(), HEX_PRODUCT.upper(), HEX_TREND.upper())],
            opportunities=[existing],
            leaky_columns={"workspace_id", "product_id"},
        )

        result = sync(db, HEX_WS)

        assert counts(result) == (1, 0, 0, 1)
        assert db.upserts == [] and len(db.opportunities()) == 1


# --------------------------------------------------------------------------
# 5. Status is never written
# --------------------------------------------------------------------------


class TestDecisionPreservation:
    def test_status_is_never_in_any_payload_and_decisions_survive(self):
        existing = [
            opportunity_row(trend_id=T1, score=0.1, status="accepted", n=1),
            opportunity_row(trend_id=T2, score=0.1, status="rejected", n=2),
            opportunity_row(trend_id=T3, score=0.1, status="pending", n=3),
        ]
        db = FakeSupabase(
            matches=[
                match_row(trend_id=t, score=0.9, reason="refreshed") for t in (T1, T2, T3, T4)
            ],
            opportunities=existing,
        )

        result = sync(db)

        assert counts(result) == (4, 1, 3, 0)
        for item in db.payload_rows():
            assert "status" not in item
            assert "id" not in item and "created_at" not in item
        assert db.opportunity(WS_A, P1, T1)["status"] == "accepted"
        assert db.opportunity(WS_A, P1, T2)["status"] == "rejected"
        assert db.opportunity(WS_A, P1, T3)["status"] == "pending"
        assert db.opportunity(WS_A, P1, T4)["status"] == "pending"  # New row: column default.
        assert all(r["match_score"] == 0.9 for r in db.opportunities())

    def test_status_column_is_not_even_read(self):
        db = FakeSupabase(opportunities=[opportunity_row(status="accepted")])

        sync(db)

        assert "status" not in db.reads_of(OPPORTUNITIES)[0].columns


# --------------------------------------------------------------------------
# 6 & 13. Disappeared matches and empty inputs
# --------------------------------------------------------------------------


class TestDisappearedMatchesAndEmptySets:
    def test_opportunities_without_a_source_match_are_kept_untouched(self):
        orphaned = [
            opportunity_row(trend_id=T1, score=0.7, status="accepted", n=1),
            opportunity_row(trend_id=T2, score=0.2, status="rejected", n=2),
            opportunity_row(trend_id=T3, status="pending", n=3),
        ]
        db = FakeSupabase(matches=[match_row(trend_id=T4)], opportunities=orphaned)

        result = sync(db)

        assert counts(result) == (1, 1, 0, 0)
        assert db.opportunities()[:3] == orphaned  # Same score, reason, status, timestamps.
        assert {item["trend_id"] for item in db.payload_rows()} == {T4}

    def test_no_matches_and_existing_opportunities_writes_nothing(self):
        existing = [opportunity_row(status="accepted")]
        db = FakeSupabase(opportunities=existing)

        result = sync(db)

        assert counts(result) == (0, 0, 0, 0)
        assert db.upserts == [] and db.opportunities() == existing

    def test_no_matches_and_no_opportunities_is_a_clean_noop(self):
        db = FakeSupabase()

        result = sync(db)

        assert counts(result) == (0, 0, 0, 0)
        assert db.upserts == []
        assert len(db.reads_of(MATCHES)) == 1 and len(db.reads_of(OPPORTUNITIES)) == 1

    def test_matches_without_existing_opportunities_are_all_created(self):
        db = FakeSupabase(matches=bulk_matches(3))

        result = sync(db)

        assert counts(result) == (3, 3, 0, 0)

    @pytest.mark.parametrize("table", [MATCHES, OPPORTUNITIES])
    def test_a_none_response_is_treated_as_no_rows(self, table):
        db = FakeSupabase(data_overrides={table: None})

        result = sync(db)

        assert counts(result) == (0, 0, 0, 0)
        assert db.upserts == []


# --------------------------------------------------------------------------
# 7. Product-specific synchronization and workspace isolation
# --------------------------------------------------------------------------


class TestScopeAndIsolation:
    @staticmethod
    def _db() -> FakeSupabase:
        return FakeSupabase(
            matches=[
                match_row(WS_A, P1, T1, 0.9),
                match_row(WS_A, P1, T2, 0.8),
                match_row(WS_A, P2, T1, 0.7),
                match_row(WS_B, P1, T1, 0.6),
            ],
            opportunities=[
                opportunity_row(WS_A, P2, T1, score=0.1, n=1),
                opportunity_row(WS_B, P1, T1, score=0.1, status="accepted", n=2),
            ],
        )

    def test_product_sync_filters_both_reads_and_leaves_other_products_alone(self):
        db = self._db()
        other_product_before = db.opportunity(WS_A, P2, T1)

        result = sync(db, product=P1)

        assert result.product_id == P1
        assert counts(result) == (2, 2, 0, 0)
        expected = [("workspace_id", WS_A), ("product_id", P1)]
        assert db.reads_of(MATCHES)[0].filters == expected
        assert db.reads_of(OPPORTUNITIES)[0].filters == expected
        assert {item["product_id"] for item in db.payload_rows()} == {P1}
        assert db.opportunity(WS_A, P2, T1) == other_product_before

    def test_workspace_sync_without_product_covers_every_product_of_that_workspace(self):
        db = self._db()

        result = sync(db)

        assert counts(result) == (3, 2, 1, 0)
        assert result.product_id is None
        assert "product_id" not in {col for col, _ in db.reads_of(MATCHES)[0].filters}
        assert {item["workspace_id"] for item in db.payload_rows()} == {WS_A}
        assert db.opportunity(WS_A, P2, T1)["match_score"] == 0.7

    def test_other_workspace_rows_are_never_read_written_or_changed(self):
        db = self._db()
        foreign_before = db.opportunity(WS_B, P1, T1)

        sync(db, WS_A)

        assert db.opportunity(WS_B, P1, T1) == foreign_before
        for table in (MATCHES, OPPORTUNITIES):
            assert db.reads_of(table)[0].filters[0] == ("workspace_id", WS_A)

    def test_same_pair_in_two_workspaces_is_synchronized_independently(self):
        db = self._db()

        sync(db, WS_B)

        assert db.opportunity(WS_B, P1, T1)["match_score"] == 0.6
        assert db.opportunity(WS_B, P1, T1)["status"] == "accepted"
        assert not db.opportunities(workspace_id=WS_A, product_id=P1)

    def test_rows_of_other_products_that_slip_past_the_filter_are_ignored(self, caplog):
        caplog.set_level(logging.WARNING, logger=service.logger.name)
        db = FakeSupabase(
            matches=[match_row(product=P1, trend_id=T1), match_row(product=P2, trend_id=T2)],
            leaky_columns={"product_id"},
        )

        result = sync(db, product=P1)

        assert counts(result) == (1, 1, 0, 0)
        assert {r["product_id"] for r in db.opportunities()} == {P1}
        (warning,) = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert warning.skipped == 1


# --------------------------------------------------------------------------
# 8 & 9. Malformed rows and score validation
# --------------------------------------------------------------------------


def _without(row: dict[str, Any], key: str) -> dict[str, Any]:
    return {k: v for k, v in row.items() if k != key}


def _with(row: dict[str, Any], **changes: Any) -> dict[str, Any]:
    return {**row, **changes}


_BASE = match_row(trend_id=T1)

INVALID_MATCH_ROWS = {
    "foreign-workspace": match_row(WS_B, P1, T1),
    "workspace-not-uuid": _with(_BASE, workspace_id="not-a-uuid"),
    "workspace-none": _with(_BASE, workspace_id=None),
    "workspace-missing": _without(_BASE, "workspace_id"),
    "product-not-uuid": _with(_BASE, product_id="not-a-uuid"),
    "product-missing": _without(_BASE, "product_id"),
    "trend-not-uuid": _with(_BASE, trend_id="not-a-uuid"),
    "trend-none": _with(_BASE, trend_id=None),
    "trend-missing": _without(_BASE, "trend_id"),
    "reason-int": _with(_BASE, match_reason=123),
    "reason-list": _with(_BASE, match_reason=["x"]),
    "score-string": _with(_BASE, match_score="0.5"),
    "score-decimal": _with(_BASE, match_score=Decimal("0.5")),
    "score-list": _with(_BASE, match_score=[0.5]),
}

INVALID_SCORES = {
    "negative": -0.1,
    "tiny-negative": -0.0001,
    "above-one": 1.0001,
    "two": 2,
    "true": True,
    "false": False,
    "nan": float("nan"),
    "positive-infinity": float("inf"),
    "negative-infinity": float("-inf"),
}

VALID_SCORES = {
    "none": None,
    "zero-float": 0.0,
    "zero-int": 0,
    "negative-zero": -0.0,
    "one-float": 1.0,
    "one-int": 1,
    "half": 0.5,
    "just-below-one": 0.9999999,
    "just-above-zero": 0.0000001,
}


class TestMalformedRowsAndScores:
    CONTROL = match_row(trend_id=T4, score=0.3, reason="valid control row")

    @pytest.mark.parametrize("name", list(INVALID_MATCH_ROWS))
    def test_invalid_match_row_is_ignored_and_valid_rows_still_sync(self, name):
        db = FakeSupabase(
            matches=[INVALID_MATCH_ROWS[name], self.CONTROL],
            leaky_columns={"workspace_id", "product_id"},  # Let bad rows reach the service.
        )

        result = sync(db)

        assert counts(result) == (1, 1, 0, 0)
        (row,) = db.opportunities()
        assert row["trend_id"] == T4

    @pytest.mark.parametrize("name", list(INVALID_SCORES))
    def test_out_of_range_or_non_finite_scores_are_ignored(self, name):
        db = FakeSupabase(
            matches=[match_row(trend_id=T1, score=INVALID_SCORES[name]), self.CONTROL]
        )

        result = sync(db)

        assert counts(result) == (1, 1, 0, 0)
        assert [r["trend_id"] for r in db.opportunities()] == [T4]

    @pytest.mark.parametrize("name", list(VALID_SCORES))
    def test_valid_scores_including_boundaries_are_accepted_and_stored_as_given(self, name):
        score = VALID_SCORES[name]
        db = FakeSupabase(matches=[match_row(score=score)])

        result = sync(db)

        assert counts(result) == (1, 1, 0, 0)
        (item,) = db.payload_rows()
        assert item["match_score"] == score and type(item["match_score"]) is type(score)

    @pytest.mark.parametrize("reason", [None, "", "plain text", "unicode ✓ ünïcode"])
    def test_none_empty_and_text_reasons_are_valid(self, reason):
        db = FakeSupabase(matches=[match_row(reason=reason)])

        result = sync(db)

        assert counts(result) == (1, 1, 0, 0)
        assert db.opportunity(WS_A, P1, T1)["match_reason"] == reason

    def test_skipped_rows_are_counted_in_one_warning_without_row_details(self, caplog):
        caplog.set_level(logging.WARNING, logger=service.logger.name)
        invalid = list(INVALID_MATCH_ROWS.values()) + [
            match_row(score=value) for value in INVALID_SCORES.values()
        ]
        db = FakeSupabase(
            matches=[*invalid, self.CONTROL], leaky_columns={"workspace_id", "product_id"}
        )

        result = sync(db)

        assert counts(result) == (1, 1, 0, 0)
        (warning,) = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert warning.getMessage() == "Ignored invalid trend-product match rows"
        assert warning.workspace_id == WS_A and warning.skipped == len(invalid)

    def test_no_warning_is_logged_when_every_row_is_valid(self, caplog):
        caplog.set_level(logging.WARNING, logger=service.logger.name)
        db = FakeSupabase(matches=bulk_matches(3))

        sync(db)

        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []

    def test_non_dict_entries_in_a_response_are_dropped_silently(self, caplog):
        caplog.set_level(logging.WARNING, logger=service.logger.name)
        db = FakeSupabase(
            data_overrides={MATCHES: [self.CONTROL, "junk", None, 42, ["x"]]},
        )

        result = sync(db)

        assert counts(result) == (1, 1, 0, 0)
        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []

    @pytest.mark.parametrize(
        "bad_existing",
        [
            opportunity_row(WS_B),
            _with(opportunity_row(), workspace_id="not-a-uuid"),
            _without(opportunity_row(), "workspace_id"),
            _with(opportunity_row(), product_id="not-a-uuid"),
            _without(opportunity_row(), "product_id"),
            _with(opportunity_row(), trend_id=None),
            _without(opportunity_row(), "trend_id"),
        ],
        ids=[
            "foreign-workspace",
            "workspace-not-uuid",
            "workspace-missing",
            "product-not-uuid",
            "product-missing",
            "trend-none",
            "trend-missing",
        ],
    )
    def test_invalid_existing_rows_are_not_treated_as_existing_opportunities(self, bad_existing):
        db = FakeSupabase(
            matches=[match_row()],
            opportunities=[bad_existing],
            leaky_columns={"workspace_id", "product_id"},
        )
        bad_before = db.tables[OPPORTUNITIES][0]

        result = sync(db)

        assert counts(result) == (1, 1, 0, 0)
        assert db.tables[OPPORTUNITIES][0] == bad_before  # The bad row is left alone.
        assert len(db.tables[OPPORTUNITIES]) == 2  # The new row was added beside it.


# --------------------------------------------------------------------------
# 10. Pagination
# --------------------------------------------------------------------------


class TestPagination:
    def test_page_size_and_chunk_size_constants(self):
        assert PAGE_SIZE == 500 and WRITE_CHUNK_SIZE == 100

    @pytest.mark.parametrize(
        "count", [0, 1, PAGE_SIZE - 1, PAGE_SIZE, PAGE_SIZE + 1, PAGE_SIZE * 2, PAGE_SIZE * 2 + 200]
    )
    def test_matches_are_read_in_consecutive_pages_until_a_short_page(self, count):
        db = FakeSupabase(matches=bulk_matches(count))

        result = sync(db)

        assert result.matches_read == result.created == count
        assert [r.range for r in db.reads_of(MATCHES)] == page_ranges(count)
        assert all(r.orders == ["trend_id", "product_id"] for r in db.reads_of(MATCHES))
        assert len(db.opportunities()) == count  # No match was dropped between pages.

    @pytest.mark.parametrize(
        "count", [PAGE_SIZE - 1, PAGE_SIZE, PAGE_SIZE + 1, PAGE_SIZE * 2 + 100]
    )
    def test_existing_opportunities_are_read_in_consecutive_pages(self, count):
        db = FakeSupabase(matches=bulk_matches(count), opportunities=bulk_opportunities(count))

        result = sync(db)

        # If existing rows were truncated at one page the rest would look new and be written.
        assert counts(result) == (count, 0, 0, count)
        assert db.upserts == []
        assert [r.range for r in db.reads_of(OPPORTUNITIES)] == page_ranges(count)
        assert [r.range for r in db.reads_of(MATCHES)] == page_ranges(count)

    def test_existing_rows_beyond_the_first_page_are_updated_not_duplicated(self):
        count = PAGE_SIZE + 50
        matches = bulk_matches(count)
        matches[-1]["match_score"] = 0.99  # Sorts last, so it lives on page two.
        db = FakeSupabase(matches=matches, opportunities=bulk_opportunities(count))

        result = sync(db)

        assert counts(result) == (count, 0, 1, count - 1)
        assert len(db.opportunities()) == count
        assert db.opportunity(WS_A, P1, trend(count))["match_score"] == 0.99


# --------------------------------------------------------------------------
# 11. Write chunking
# --------------------------------------------------------------------------


class TestWriteChunking:
    @pytest.mark.parametrize(
        "count",
        [
            1,
            WRITE_CHUNK_SIZE - 1,
            WRITE_CHUNK_SIZE,
            WRITE_CHUNK_SIZE + 1,
            WRITE_CHUNK_SIZE * 2 + WRITE_CHUNK_SIZE // 2,
            WRITE_CHUNK_SIZE * 3,
        ],
    )
    def test_payload_is_upserted_in_chunks_with_a_final_partial_chunk(self, count):
        db = FakeSupabase(matches=bulk_matches(count))

        sync(db)

        assert [len(call.payload) for call in db.upserts] == chunk_sizes(count)
        assert all(call.on_conflict == CONFLICT_KEY for call in db.upserts)
        # Every row is written exactly once, in match order.
        assert [item["trend_id"] for item in db.payload_rows()] == [
            trend(i) for i in range(1, count + 1)
        ]
        assert len(db.opportunities()) == count

    def test_chunking_applies_to_updates_as_well(self):
        count = WRITE_CHUNK_SIZE + 30
        matches = bulk_matches(count)
        for m in matches:
            m["match_score"] = 0.8
        db = FakeSupabase(matches=matches, opportunities=bulk_opportunities(count))

        result = sync(db)

        assert counts(result) == (count, 0, count, 0)
        assert [len(call.payload) for call in db.upserts] == chunk_sizes(count)


# --------------------------------------------------------------------------
# 12. Result counts
# --------------------------------------------------------------------------


class TestResultCounts:
    def test_counts_for_a_mixed_run(self):
        db = FakeSupabase(
            matches=[
                match_row(trend_id=T1),  # Unchanged.
                match_row(trend_id=T2, score=0.9),  # Updated.
                match_row(trend_id=T3),  # Created.
                match_row(product=P2, trend_id=T1),  # Created.
            ],
            opportunities=[
                opportunity_row(trend_id=T1, n=1),
                opportunity_row(trend_id=T2, n=2),
                opportunity_row(trend_id=T4, n=3),  # Source match disappeared.
            ],
        )

        result = sync(db)

        assert result == OpportunitySyncResult(
            workspace_id=WS_A, product_id=None, matches_read=4, created=2, updated=1, unchanged=1
        )

    def test_matches_read_excludes_skipped_rows(self):
        db = FakeSupabase(matches=[match_row(), match_row(trend_id=T2, score=5)])

        assert sync(db).matches_read == 1

    def test_second_run_reports_everything_as_unchanged(self):
        db = FakeSupabase(matches=bulk_matches(5))

        first = sync(db)
        second = sync(db)

        assert counts(first) == (5, 5, 0, 0)
        assert counts(second) == (5, 0, 0, 5)
        assert len(db.upserts) == 1 and len(db.opportunities()) == 5

    def test_result_is_immutable(self):
        result = sync(FakeSupabase())

        with pytest.raises(dataclasses.FrozenInstanceError):
            result.created = 99  # type: ignore[misc]


# --------------------------------------------------------------------------
# 14. Database failures and logging
# --------------------------------------------------------------------------

DATABASE_ERRORS = [
    pytest.param(lambda: RuntimeError("secret-token"), id="runtime-error"),
    pytest.param(
        lambda: APIError(
            {"message": "secret-token", "code": "XX000", "hint": None, "details": None}
        ),
        id="api-error",
    ),
    pytest.param(lambda: httpx.ConnectError("secret-token"), id="http-error"),
]


class TestFailures:
    @pytest.mark.parametrize("make_error", DATABASE_ERRORS)
    @pytest.mark.parametrize(
        "stage", ["read-matches", "read-matches-second-page", "read-opportunities", "write"]
    )
    def test_database_errors_become_a_service_error_with_the_original_as_cause(
        self, make_error, stage
    ):
        error = make_error()
        matches = bulk_matches(PAGE_SIZE + 1 if stage == "read-matches-second-page" else 1)
        db = FakeSupabase(
            matches=matches,
            read_errors={
                "read-matches": {(MATCHES, 1): error},
                "read-matches-second-page": {(MATCHES, 2): error},
                "read-opportunities": {(OPPORTUNITIES, 1): error},
                "write": {},
            }[stage],
            upsert_errors={1: error} if stage == "write" else {},
        )

        with pytest.raises(OpportunityServiceError) as caught:
            sync(db)

        assert str(caught.value) == "Opportunities could not be synchronized."
        assert caught.value.__cause__ is error
        if stage != "write":
            assert db.upserts == []  # Nothing is written when reading fails.
        assert db.opportunities() == []

    @pytest.mark.parametrize("table", [MATCHES, OPPORTUNITIES])
    @pytest.mark.parametrize("bad_data", [{"rows": []}, "text", 5], ids=["dict", "str", "int"])
    def test_unexpected_response_shape_raises_a_service_error_unchanged(self, table, bad_data):
        db = FakeSupabase(data_overrides={table: bad_data})

        with pytest.raises(OpportunityServiceError, match="^Unexpected database response.$"):
            sync(db)

        assert db.upserts == []

    def test_non_database_exceptions_are_not_swallowed_or_wrapped(self):
        db = FakeSupabase(read_errors={(MATCHES, 1): TypeError("bug")})

        with pytest.raises(TypeError, match="bug"):
            sync(db)

    def test_failure_log_names_the_exception_type_but_not_its_message(self, caplog):
        caplog.set_level(logging.INFO, logger=service.logger.name)
        db = FakeSupabase(read_errors={(MATCHES, 1): RuntimeError("secret-token")})

        with pytest.raises(OpportunityServiceError):
            sync(db)

        assert (
            f"Opportunity synchronization failed (RuntimeError) for workspace {WS_A}" in caplog.text
        )
        assert "secret-token" not in caplog.text
        assert "Opportunity synchronization completed" not in caplog.text

    def test_success_is_logged_with_counts(self, caplog):
        caplog.set_level(logging.INFO, logger=service.logger.name)
        db = FakeSupabase(
            matches=[match_row(trend_id=T1), match_row(trend_id=T2, score=0.9)],
            opportunities=[opportunity_row(trend_id=T2, n=1)],
        )

        sync(db)

        (record,) = [
            r for r in caplog.records if r.getMessage() == "Opportunity synchronization completed"
        ]
        assert (
            record.workspace_id,
            record.matches,
            record.opportunities_created,
            record.updated,
        ) == (WS_A, 2, 1, 1)


# --------------------------------------------------------------------------
# 15. Partial chunk failure and retry
# --------------------------------------------------------------------------


class TestPartialFailureAndRetry:
    TOTAL = WRITE_CHUNK_SIZE * 2 + 50  # Chunks of 100, 100 and 50.

    @pytest.mark.parametrize("failing_call", [1, 2, 3])
    def test_earlier_chunks_stay_written_and_retry_completes_without_duplicates(self, failing_call):
        db = FakeSupabase(
            matches=bulk_matches(self.TOTAL),
            upsert_errors={failing_call: httpx.HTTPError("write failed")},
        )
        written = min((failing_call - 1) * WRITE_CHUNK_SIZE, self.TOTAL)

        with pytest.raises(OpportunityServiceError, match="could not be synchronized"):
            sync(db)

        # Chunks before the failing one are stored; the failing chunk and later ones are not.
        assert len(db.upserts) == failing_call
        assert {r["trend_id"] for r in db.opportunities()} == {
            trend(i) for i in range(1, written + 1)
        }

        # A user decision made between the failure and the retry must survive.
        for row in db.tables[OPPORTUNITIES]:
            row["status"] = "accepted"
        db.upsert_errors.clear()
        db.upserts.clear()

        result = sync(db)

        remaining = self.TOTAL - written
        assert counts(result) == (self.TOTAL, remaining, 0, written)
        assert [len(call.payload) for call in db.upserts] == chunk_sizes(remaining)
        assert {item["trend_id"] for item in db.payload_rows()} == {
            trend(i) for i in range(written + 1, self.TOTAL + 1)
        }
        rows = db.opportunities()
        assert len(rows) == self.TOTAL
        assert (
            len({(r["workspace_id"], r["product_id"], r["trend_id"]) for r in rows}) == self.TOTAL
        )
        assert sum(r["status"] == "accepted" for r in rows) == written
        assert all(
            r["status"] == "pending"
            for r in rows
            if r["trend_id"] not in {trend(i) for i in range(1, written + 1)}
        )

        # Once complete, the next run has nothing to write.
        db.upserts.clear()
        assert counts(sync(db)) == (self.TOTAL, 0, 0, self.TOTAL)
        assert db.upserts == []

    def test_sync_stops_at_the_first_failing_chunk(self):
        db = FakeSupabase(
            matches=bulk_matches(self.TOTAL),
            upsert_errors={1: RuntimeError("down")},
        )

        with pytest.raises(OpportunityServiceError):
            sync(db)

        assert len(db.upserts) == 1
        assert db.opportunities() == []
