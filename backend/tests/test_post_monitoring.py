import asyncio
from datetime import UTC, datetime, timedelta

from app.adapters.errors import AdapterError
from app.adapters.publication import PublicationVerification
from app.services.post_monitoring import (
    AdapterMonitoringProvider,
    SupabaseMonitoringRepository,
    monitor_workspace_posts,
)

SNAPSHOT_AT = datetime.now(UTC).replace(microsecond=0)
PUBLISHED_AT = (SNAPSHOT_AT - timedelta(days=1)).isoformat()


def candidate(post_id="post-1", account_id="account-1", provider_id="video-1", **changes):
    return {
        "id": post_id,
        "social_account_id": account_id,
        "platform_post_id": provider_id,
        "status": "published",
        "published_at": PUBLISHED_AT,
        "platform": "youtube",
        **changes,
    }


class FakeRepository:
    def __init__(self, candidates, fail_post_ids=()):
        self.candidates = candidates
        self.workspace_requests = []
        self.rows = {}
        self.fail_post_ids = set(fail_post_ids)
        self.owners = {
            row["id"]: row.get("workspace_id", "workspace-1") for row in candidates
        }

    def list_candidates(self, workspace_id):
        self.workspace_requests.append(workspace_id)
        return [row for row in self.candidates if self.owners.get(row["id"]) == workspace_id]

    def persist_snapshots(self, workspace_id, rows):
        outcomes = []
        for row in rows:
            post_id = row["post_id"]
            if self.owners.get(post_id) != workspace_id:
                outcomes.append({"post_id": post_id, "status": "skipped", "reason": "workspace_ownership_changed"})
            elif post_id in self.fail_post_ids:
                outcomes.append({"post_id": post_id, "status": "failed", "reason": "database_error"})
            else:
                key = (post_id, row["recorded_at"])
                existing = self.rows.get(key)
                if existing is None:
                    self.rows[key] = dict(row)
                    status = "persisted"
                else:
                    status = "persisted" if existing == dict(row) else "conflict"
                outcomes.append({"post_id": post_id, "status": status})
        return outcomes


class FakeProvider:
    def __init__(self, verification=None, metrics=None, verify_error=None, metrics_error=None):
        self.verification = verification or {}
        self.metrics = metrics or {}
        self.verify_error = verify_error
        self.metrics_error = metrics_error
        self.verify_calls = []
        self.metric_calls = []

    async def verify_publication(self, platform, access_token, post_ids):
        self.verify_calls.append((platform, access_token, list(post_ids)))
        if self.verify_error:
            raise self.verify_error
        return {post_id: self.verification.get(post_id) for post_id in post_ids}

    async def fetch_metrics(self, platform, access_token, post_ids):
        self.metric_calls.append((platform, access_token, list(post_ids)))
        if self.metrics_error:
            raise self.metrics_error
        return {post_id: self.metrics[post_id] for post_id in post_ids if post_id in self.metrics}


async def fake_token_getter(_account_id):
    return {"access": "test-token"}


def test_workspace_selection_and_current_verification_gate_writes():
    repo = FakeRepository([candidate(), candidate("private-post", provider_id="private-video")])
    provider = FakeProvider(
        verification={
            "video-1": PublicationVerification(True, "verified_public", PUBLISHED_AT),
            "private-video": PublicationVerification(False, "private"),
        },
        metrics={"video-1": {"views": 0, "likes": None, "comments": 3}},
    )

    result = asyncio.run(
        monitor_workspace_posts(
            "workspace-1",
            repository=repo,
            provider=provider,
            token_getter=fake_token_getter,
            snapshot_at=SNAPSHOT_AT,
        )
    )

    assert repo.workspace_requests == ["workspace-1"]
    assert len(repo.rows) == 1
    row = next(iter(repo.rows.values()))
    assert row["metric_snapshot"]["availability"]["views"] == "available"
    assert row["metric_snapshot"]["values"]["views"] == 0
    assert row["metric_snapshot"]["availability"]["likes"] == "unavailable"
    assert result["verified_eligible"] == 1
    assert any(outcome["reason"] == "private" for outcome in result["outcomes"])


def test_unsupported_platform_and_invalid_historical_record_are_not_written():
    repo = FakeRepository(
        [
            candidate("linkedin-post", provider_id="mock-id", platform="linkedin"),
            candidate("bad-time", published_at="not-a-time"),
        ]
    )
    repo.candidates[0]["platform"] = "linkedin"
    repo.candidates[1]["platform"] = "youtube"
    provider = FakeProvider()

    result = asyncio.run(
        monitor_workspace_posts(
            "workspace-1", repository=repo, provider=provider, token_getter=fake_token_getter
        )
    )

    assert not repo.rows
    assert not provider.verify_calls
    assert {outcome["status"] for outcome in result["outcomes"]} == {"unsupported", "ineligible"}


def test_provider_failure_persists_explicit_error_snapshot_without_fake_values():
    repo = FakeRepository([candidate()])
    provider = FakeProvider(
        verification={"video-1": PublicationVerification(True, "verified_public", PUBLISHED_AT)},
        metrics_error=AdapterError("sensitive provider body"),
    )

    asyncio.run(
        monitor_workspace_posts(
            "workspace-1",
            repository=repo,
            provider=provider,
            token_getter=fake_token_getter,
            snapshot_at=SNAPSHOT_AT,
        )
    )

    snapshot = next(iter(repo.rows.values()))["metric_snapshot"]
    assert snapshot["status"] == "provider_error"
    assert snapshot["error_code"] == "provider_request_failed"
    assert all(value is None for value in snapshot["values"].values())
    assert "sensitive provider body" not in str(snapshot)


def test_failed_publication_verification_writes_no_metrics():
    repo = FakeRepository([candidate()])
    provider = FakeProvider(verify_error=AdapterError("provider unavailable"))

    result = asyncio.run(
        monitor_workspace_posts(
            "workspace-1", repository=repo, provider=provider, token_getter=fake_token_getter
        )
    )

    assert not repo.rows
    assert result["outcomes"][0]["status"] == "verification_failed"
    assert result["provider_failures"] == 1
    assert result["outcome_counts"] == {"verification_failed": 1}


def test_stable_snapshot_timestamp_makes_replay_idempotent():
    repo = FakeRepository([candidate()])
    provider = FakeProvider(
        verification={"video-1": PublicationVerification(True, "verified_public", PUBLISHED_AT)},
        metrics={"video-1": {"views": 1}},
    )
    kwargs = {
        "repository": repo,
        "provider": provider,
        "token_getter": fake_token_getter,
        "snapshot_at": SNAPSHOT_AT,
    }

    first = asyncio.run(monitor_workspace_posts("workspace-1", **kwargs))
    second = asyncio.run(monitor_workspace_posts("workspace-1", **kwargs))

    assert len(repo.rows) == 1
    assert next(iter(repo.rows))[1] == SNAPSHOT_AT.isoformat()
    assert first["snapshots_persisted"] == second["snapshots_persisted"] == 1
    assert first["recorded_at"] == second["recorded_at"] == SNAPSHOT_AT.isoformat()


def test_supabase_repository_scopes_accounts_and_continues_after_short_pages():
    class Result:
        def __init__(self, data):
            self.data = data

    class Query:
        def __init__(self, db, table):
            self.db, self.table_name = db, table
            self.filters, self.cursor, self.limit_value = {}, None, None

        def select(self, _columns):
            return self

        def eq(self, key, value):
            self.filters[key] = value
            return self

        def gt(self, key, value):
            assert key == "id"
            self.cursor = value
            return self

        def order(self, _key):
            return self

        def limit(self, value):
            self.limit_value = value
            return self

        def execute(self):
            rows = [
                row
                for row in self.db.tables[self.table_name]
                if all(row.get(key) == value for key, value in self.filters.items())
            ]
            if self.cursor is not None:
                rows = [row for row in rows if row["id"] > self.cursor]
            rows.sort(key=lambda row: row["id"])
            rows = rows[: min(self.limit_value or len(rows), self.db.server_cap)]
            return Result(rows)

    class Client:
        def __init__(self):
            self.server_cap = 1
            self.tables = {
                "social_accounts": [
                    {"id": "a1", "workspace_id": "w1", "platform": "youtube"},
                    {"id": "a2", "workspace_id": "w2", "platform": "youtube"},
                    {"id": "a3", "workspace_id": "w1", "platform": "instagram"},
                ],
                "posts": [
                    candidate("p1", "a1", "v1"),
                    candidate("p2", "a1", "v2"),
                    candidate("p3", "a2", "v3"),
                    candidate("p4", "a3", "v4"),
                ],
                "post_metrics": [],
            }

        def table(self, name):
            return Query(self, name)

    rows = SupabaseMonitoringRepository(Client(), page_size=2).list_candidates("w1")

    assert [row["id"] for row in rows] == ["p1", "p2", "p4"]
    assert [row["platform"] for row in rows] == ["youtube", "youtube", "instagram"]


def test_real_provider_dispatch_returns_explicit_unsupported_for_non_youtube():
    results = asyncio.run(
        AdapterMonitoringProvider().verify_publication("linkedin", "unused", ["mock-id"])
    )
    assert results["mock-id"] == PublicationVerification(False, "unsupported_platform")


def test_conflicting_replay_reports_conflict_and_preserves_original_row():
    repo = FakeRepository([candidate()])
    provider = FakeProvider(
        verification={"video-1": PublicationVerification(True, "verified_public", PUBLISHED_AT)},
        metrics={"video-1": {"views": 10, "likes": 2}},
    )
    kwargs = {
        "repository": repo,
        "provider": provider,
        "token_getter": fake_token_getter,
        "snapshot_at": SNAPSHOT_AT,
    }

    asyncio.run(monitor_workspace_posts("workspace-1", **kwargs))
    original = dict(next(iter(repo.rows.values())))
    provider.metrics["video-1"] = {"views": 99, "likes": 8}
    replay = asyncio.run(monitor_workspace_posts("workspace-1", **kwargs))

    assert replay["snapshots_persisted"] == 0
    assert replay["snapshot_conflicts"] == 1
    conflict = next(item for item in replay["outcomes"] if item["post_id"] == "post-1")
    assert conflict["status"] == "conflict"
    assert conflict["collection_status"] == "success"
    assert next(iter(repo.rows.values())) == original


class SnapshotRPC:
    """Simulate the RPC contract only; this does not test PostgreSQL locks."""

    def __init__(self, client, params):
        self.client, self.params = client, params

    def execute(self):
        c, p = self.client, self.params
        post = next((r for r in c.tables["posts"] if r["id"] == p["p_post_id"]), None)
        if not post or post["social_account_id"] != p["p_social_account_id"]:
            result = {"status": "skipped", "reason": "post_account_changed"}
        else:
            account = next((r for r in c.tables["social_accounts"]
                            if r["id"] == post["social_account_id"]), None)
            if not account or account["workspace_id"] != p["p_workspace_id"]:
                result = {"status": "skipped", "reason": "workspace_ownership_changed"}
            elif post.get("platform_post_id") != p["p_platform_post_id"]:
                result = {"status": "skipped", "reason": "provider_post_id_changed"}
            elif (post.get("status") != "published" or account.get("platform") != "youtube"):
                result = {"status": "skipped", "reason": "post_ineligible"}
            elif p["p_post_id"] in c.fail_upsert_post_ids:
                raise RuntimeError("test database failure with private details")
            else:
                row = {k[2:]: v for k, v in p.items()
                       if k not in ("p_workspace_id", "p_social_account_id", "p_platform_post_id")}
                key = (row["post_id"], row["recorded_at"])
                if key not in c.rows:
                    c.rows[key] = dict(row)
                    result = {"status": "persisted", "reason": "verified_write"}
                elif c.rows[key] == row:
                    result = {"status": "persisted", "reason": "identical_replay"}
                else:
                    result = {"status": "conflict", "reason": "snapshot_identity_conflict"}
        return type("Result", (), {"data": result})()


class SnapshotClient:
    def __init__(self, workspace_id="workspace-a", account_id="account-a", post_id="post-a"):
        self.rows = {}
        self.fail_upsert_post_ids = set()
        self.tables = {
            "social_accounts": [{"id": account_id, "workspace_id": workspace_id, "platform": "youtube"}],
            "posts": [{"id": post_id, "social_account_id": account_id, "platform_post_id": "video-a", "status": "published"}],
        }

    def rpc(self, name, params):
        assert name == "persist_post_metric_snapshot"
        return SnapshotRPC(self, params)


def test_supabase_repository_identical_and_conflicting_replays_preserve_stored_content():
    client = SnapshotClient()
    repository = SupabaseMonitoringRepository(client)
    first = {
        "post_id": "post-a",
        "social_account_id": "account-a", "platform_post_id": "video-a",
        "recorded_at": SNAPSHOT_AT.isoformat(),
        "views": 0,
        "likes": 2,
        "comments": 1,
        "shares": 0,
        "reach": 0,
        "impressions": 0,
        "metric_snapshot": {
            "status": "success",
            "values": {"views": 0, "likes": 2},
            "availability": {"views": "available", "likes": "available"},
        },
    }

    assert repository.persist_snapshots("workspace-a", [first]) == [
        {"post_id": "post-a", "status": "persisted", "reason": "verified_write"}
    ]
    original = dict(client.rows[("post-a", first["recorded_at"])])
    assert "social_account_id" not in original
    assert repository.persist_snapshots("workspace-a", [dict(first)]) == [
        {"post_id": "post-a", "status": "persisted", "reason": "identical_replay"}
    ]
    assert client.rows[("post-a", first["recorded_at"])] == original

    conflict = {**first, "views": 12, "metric_snapshot": {**first["metric_snapshot"], "values": {"views": 12, "likes": 2}}}
    assert repository.persist_snapshots("workspace-a", [conflict]) == [
        {"post_id": "post-a", "status": "conflict", "reason": "snapshot_identity_conflict"}
    ]
    assert client.rows[("post-a", first["recorded_at"])] == original


def test_supabase_repository_rechecks_workspace_ownership_before_write():
    client = SnapshotClient(workspace_id="workspace-b")
    repository = SupabaseMonitoringRepository(client)
    row = {
        "post_id": "post-a",
        "social_account_id": "account-a", "platform_post_id": "video-a",
        "recorded_at": SNAPSHOT_AT.isoformat(),
        "views": 1,
        "likes": 0,
        "comments": 0,
        "shares": 0,
        "reach": 0,
        "impressions": 0,
        "metric_snapshot": {"status": "success", "values": {"views": 1}},
    }

    result = repository.persist_snapshots("workspace-a", [row])

    assert result == [{"post_id": "post-a", "status": "skipped", "reason": "workspace_ownership_changed"}]
    assert client.rows == {}

    reparented = SnapshotClient()
    reparented.tables["social_accounts"].append({"id": "account-b", "workspace_id": "workspace-b"})
    reparented.tables["posts"][0]["social_account_id"] = "account-b"
    result = SupabaseMonitoringRepository(reparented).persist_snapshots("workspace-a", [row])
    assert result == [{"post_id": "post-a", "status": "skipped", "reason": "post_account_changed"}]
    assert reparented.rows == {}


def test_supabase_repository_continues_after_one_post_persistence_failure():
    client = SnapshotClient()
    client.tables["posts"] = [
        {"id": post_id, "social_account_id": "account-a", "platform_post_id": "video-a", "status": "published"}
        for post_id in ("post-a", "post-b", "post-c")
    ]
    client.fail_upsert_post_ids.add("post-b")
    repository = SupabaseMonitoringRepository(client)
    rows = [
        {
            "post_id": post_id,
            "social_account_id": "account-a", "platform_post_id": "video-a",
            "recorded_at": SNAPSHOT_AT.isoformat(),
            "views": 5,
            "likes": 1,
            "comments": 0,
            "shares": 0,
            "reach": 0,
            "impressions": 0,
            "metric_snapshot": {"status": "success", "values": {"views": 5}},
        }
        for post_id in ("post-a", "post-b", "post-c")
    ]

    outcomes = repository.persist_snapshots("workspace-a", rows)

    assert [item["status"] for item in outcomes] == ["persisted", "failed", "persisted"]
    assert outcomes[1]["reason"] == "database_error"
    assert len(client.rows) == 2
    assert "private details" not in str(outcomes)


def test_monitor_summary_reports_mixed_post_outcomes_accurately():
    repo = FakeRepository([candidate(), candidate("post-2", provider_id="video-2")], fail_post_ids={"post-2"})
    provider = FakeProvider(
        verification={
            "video-1": PublicationVerification(True, "verified_public", PUBLISHED_AT),
            "video-2": PublicationVerification(True, "verified_public", PUBLISHED_AT),
        },
        metrics={"video-1": {"views": 3}, "video-2": {"views": 4}},
    )

    result = asyncio.run(monitor_workspace_posts(
        "workspace-1", repository=repo, provider=provider,
        token_getter=fake_token_getter, snapshot_at=SNAPSHOT_AT,
    ))

    by_post = {item["post_id"]: item for item in result["outcomes"]}
    assert by_post["post-1"]["status"] == "persisted"
    assert by_post["post-2"]["status"] == "failed"
    assert result["snapshots_persisted"] == 1
    assert result["snapshots_failed"] == 1
    assert result["snapshots_submitted"] == 2


def test_unconfirmed_batch_persistence_is_reported_for_each_post():
    class BrokenRepository(FakeRepository):
        def persist_snapshots(self, workspace_id, rows):
            raise RuntimeError("sensitive database details")

    repo = BrokenRepository([candidate(), candidate("post-2", provider_id="video-2")])
    provider = FakeProvider(
        verification={v: PublicationVerification(True, "verified_public", PUBLISHED_AT)
                      for v in ("video-1", "video-2")},
        metrics={"video-1": {"views": 1}, "video-2": {"views": 2}},
    )
    result = asyncio.run(monitor_workspace_posts(
        "workspace-1", repository=repo, provider=provider, token_getter=fake_token_getter,
        snapshot_at=SNAPSHOT_AT,
    ))
    assert result["snapshots_failed"] == 2
    assert result["snapshots_persisted"] == 0
    assert {o["post_id"] for o in result["outcomes"]} == {"post-1", "post-2"}
    assert "sensitive" not in str(result)


def test_credential_request_failure_does_not_abort_other_accounts():
    import httpx

    async def tokens(account_id):
        if account_id == "bad-account":
            raise httpx.ConnectError("sensitive details")
        return {"access": "test-token"}

    repo = FakeRepository([candidate(account_id="bad-account"),
                           candidate("post-2", account_id="good-account", provider_id="video-2")])
    provider = FakeProvider(
        verification={"video-2": PublicationVerification(True, "verified_public", PUBLISHED_AT)},
        metrics={"video-2": {"views": 0}},
    )
    result = asyncio.run(monitor_workspace_posts(
        "workspace-1", repository=repo, provider=provider, token_getter=tokens, snapshot_at=SNAPSHOT_AT,
    ))
    assert result["outcome_counts"] == {"verification_failed": 1, "persisted": 1}
    assert result["provider_failures"] == 1
    assert "sensitive" not in str(result)


def test_missing_ownership_relationships_do_not_persist():
    row = {"post_id": "post-a", "social_account_id": "account-a", "platform_post_id": "video-a",
           "recorded_at": SNAPSHOT_AT.isoformat()}
    for table, reason in (("posts", "post_account_changed"),
                          ("social_accounts", "workspace_ownership_changed")):
        client = SnapshotClient()
        client.tables[table].clear()
        assert SupabaseMonitoringRepository(client).persist_snapshots("workspace-a", [row]) == [
            {"post_id": "post-a", "status": "skipped", "reason": reason}
        ]
        assert not client.rows


def test_unrecognized_rpc_response_never_confirms_persistence():
    class InvalidClient:
        def rpc(self, _name, _params):
            return self

        def execute(self):
            return type("Result", (), {"data": {"status": [], "reason": {}}})()

    row = {"post_id": "post-a", "social_account_id": "account-a", "platform_post_id": "video-a",
           "recorded_at": SNAPSHOT_AT.isoformat()}
    assert SupabaseMonitoringRepository(InvalidClient()).persist_snapshots("workspace-a", [row]) == [
        {"post_id": "post-a", "status": "failed", "reason": "persistence_unconfirmed"}
    ]

def test_changed_provider_id_rejects_collected_metrics_and_replay():
    client = SnapshotClient()
    repository = SupabaseMonitoringRepository(client)
    row = {
        "post_id": "post-a", "social_account_id": "account-a", "platform_post_id": "video-a",
        "recorded_at": SNAPSHOT_AT.isoformat(), "views": 1, "likes": 0, "comments": 0,
        "shares": 0, "reach": 0, "impressions": 0,
        "metric_snapshot": {"status": "success", "values": {"views": 1}},
    }
    assert repository.persist_snapshots("workspace-a", [row])[0]["status"] == "persisted"
    original = dict(client.rows)
    client.tables["posts"][0]["platform_post_id"] = "replacement"
    assert repository.persist_snapshots("workspace-a", [row]) == [
        {"post_id": "post-a", "status": "skipped", "reason": "provider_post_id_changed"}
    ]
    assert client.rows == original
    assert repository.persist_snapshots("workspace-a", [{**row, "recorded_at": "2026-01-01T00:00:00Z"}])[0]["status"] == "skipped"
    assert client.rows == original

def test_provider_reassignment_during_collection_does_not_store_old_metrics():
    client = SnapshotClient()

    class SelectedRepository(SupabaseMonitoringRepository):
        def list_candidates(self, workspace_id):
            assert workspace_id == "workspace-a"
            return [candidate("post-a", "account-a", "video-a")]

    class ReassigningProvider(FakeProvider):
        async def fetch_metrics(self, platform, access_token, post_ids):
            result = await super().fetch_metrics(platform, access_token, post_ids)
            client.tables["posts"][0]["platform_post_id"] = "replacement"
            return result

    provider = ReassigningProvider(
        verification={"video-a": PublicationVerification(True, "verified_public", PUBLISHED_AT)},
        metrics={"video-a": {"views": 7}},
    )
    result = asyncio.run(monitor_workspace_posts(
        "workspace-a", repository=SelectedRepository(client), provider=provider,
        token_getter=fake_token_getter, snapshot_at=SNAPSHOT_AT,
    ))
    assert provider.metric_calls[0][2] == ["video-a"]
    assert not client.rows
    assert result["snapshots_persisted"] == 0
    assert result["outcomes"][0]["reason"] == "provider_post_id_changed"
