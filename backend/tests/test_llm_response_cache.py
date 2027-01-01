import asyncio
import hashlib
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta, timezone, tzinfo
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from app.services import llm_response_cache as cache_module
from app.services.llm_response_cache import (
    MAX_CONTENT_CHARS,
    MAX_TTL_SECONDS,
    MIN_TTL_SECONDS,
    TABLE_NAME,
    CachedLLMResponse,
    MemoryLLMResponseCache,
    SupabaseLLMResponseCache,
    build_cache_key,
)

WS_A = "11111111-1111-1111-1111-111111111111"
WS_B = "22222222-2222-2222-2222-222222222222"
KEY_A = "a" * 64
KEY_B = "b" * 64
START = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)

SECRET_PROMPT = "SECRET-PROMPT-TEXT"
SECRET_CONTENT = "SECRET-GENERATED-CONTENT"
SECRET_ERROR = "SECRET-PROVIDER-ERROR"

RESPONSE_FIELDS = (
    "content",
    "provider",
    "model",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
)
TOKEN_FIELDS = ("prompt_tokens", "completion_tokens", "total_tokens")


class SchemaA(BaseModel):
    caption: str


class SchemaB(BaseModel):
    caption: str
    hashtags: list[str]


class FakeClock:
    def __init__(self):
        self.value = START

    def __call__(self):
        return self.value

    def advance(self, **delta):
        self.value += timedelta(**delta)


class NoOffset(tzinfo):
    def utcoffset(self, dt):
        return None


class FakeQuery:
    def __init__(self, client, table):
        self.client = client
        self.table = table
        self.operation = None
        self.columns = None
        self.row = None
        self.on_conflict = None
        self.filters = []
        self.row_limit = None

    def select(self, columns):
        self.operation = "select"
        self.columns = columns.split(",")
        return self

    def upsert(self, row, *, on_conflict):
        self.operation = "upsert"
        self.row = dict(row)
        self.on_conflict = on_conflict
        return self

    def delete(self):
        self.operation = "delete"
        return self

    def eq(self, column, value):
        self.filters.append(("eq", column, value))
        return self

    def gt(self, column, value):
        self.filters.append(("gt", column, value))
        return self

    def limit(self, count):
        self.row_limit = count
        return self

    def _matches(self, row):
        for kind, column, value in self.filters:
            if kind == "eq" and row[column] != value:
                return False
            if kind == "gt" and not (
                datetime.fromisoformat(row[column]) > datetime.fromisoformat(value)
            ):
                return False
        return True

    def execute(self):
        self.client.maybe_fail("execute")
        self.client.executed.append(self)
        rows = self.client.rows

        if self.operation == "upsert":
            rows[(self.row["workspace_id"], self.row["cache_key"])] = self.row
            return SimpleNamespace(data=[self.row])

        matched = [key for key, row in rows.items() if self._matches(row)]

        if self.operation == "delete":
            return SimpleNamespace(data=[rows.pop(key) for key in matched])

        if self.client.forced_result is not None:
            return self.client.forced_result

        return SimpleNamespace(
            data=[
                {column: rows[key][column] for column in self.columns}
                for key in matched[: self.row_limit]
            ]
        )


class FakeSupabase:
    def __init__(self):
        self.rows = {}
        self.executed = []
        self.table_calls = 0
        self.fail_stage = None
        self.forced_result = None

    def maybe_fail(self, stage):
        if self.fail_stage == stage:
            raise RuntimeError(f"{SECRET_ERROR} {SECRET_CONTENT} {WS_A} {KEY_A}")

    def table(self, name):
        self.table_calls += 1
        self.maybe_fail("table")
        return FakeQuery(self, name)


def make_response(**overrides):
    values = {
        "content": SECRET_CONTENT,
        "provider": "gemini",
        "model": "gemini-flash",
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "total_tokens": 15,
    }
    values.update(overrides)
    return CachedLLMResponse(**values)


def put(cache, workspace=WS_A, key=KEY_A, response=None, **overrides):
    options = {"task": "caption_generation", "prompt_version": "v1", **overrides}
    cache.set(
        workspace,
        key,
        make_response() if response is None else response,
        **options,
    )


def make_key(**overrides):
    values = {
        "messages": [{"role": "user", "content": SECRET_PROMPT}],
        "task": "caption_generation",
        "provider": "cloud",
        "model": "socialpulse-text",
        "prompt_version": "v1",
        "max_completion_tokens": 4096,
        "response_model": SchemaA,
    }
    values.update(overrides)
    return build_cache_key(**values)


def failed_operations(caplog):
    return [record.operation for record in caplog.records if record.name == cache_module.__name__]


@pytest.fixture(autouse=True)
def capture_all_logs(caplog):
    caplog.set_level(logging.DEBUG)


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def client():
    return FakeSupabase()


@pytest.fixture(params=["memory", "supabase"])
def cache(request, clock, client):
    if request.param == "memory":
        return MemoryLLMResponseCache(clock=clock, default_ttl_seconds=60)
    return SupabaseLLMResponseCache(client, clock=clock, default_ttl_seconds=60)


@pytest.fixture
def supabase_cache(clock, client):
    return SupabaseLLMResponseCache(client, clock=clock, default_ttl_seconds=60)


# Cache keys


def test_key_is_deterministic_sha256():
    first = make_key()

    assert first == make_key()
    assert len(first) == 64
    int(first, 16)


def test_key_matches_canonical_serialization():
    key = build_cache_key(
        messages=[{"role": "user", "content": "hi"}],
        task="t",
        provider="cloud",
        model="m",
        prompt_version="v1",
        max_completion_tokens=100,
    )
    canonical = (
        '{"key_version":1,"max_completion_tokens":100,'
        '"messages":[{"content":"hi","role":"user"}],"model":"m",'
        '"prompt_version":"v1","provider":"cloud",'
        '"response_schema":null,"task":"t"}'
    )

    assert key == hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def test_dictionary_order_does_not_change_key():
    first = make_key(messages=[{"role": "user", "content": "hi"}])
    second = make_key(messages=[{"content": "hi", "role": "user"}])

    assert first == second


@pytest.mark.parametrize(
    "override",
    [
        {"messages": [{"role": "user", "content": "different"}]},
        {"messages": [{"role": "system", "content": SECRET_PROMPT}]},
        {"task": "other_task"},
        {"provider": "ollama"},
        {"model": "other-model"},
        {"prompt_version": "v2"},
        {"max_completion_tokens": 2048},
        {"response_model": SchemaB},
        {"response_model": None},
    ],
)
def test_each_identity_input_changes_key(override):
    assert make_key(**override) != make_key()


def test_message_order_changes_key():
    one = {"role": "user", "content": "one"}
    two = {"role": "user", "content": "two"}

    assert make_key(messages=[one, two]) != make_key(messages=[two, one])


def test_key_version_changes_key(monkeypatch):
    before = make_key()
    monkeypatch.setattr(cache_module, "KEY_VERSION", cache_module.KEY_VERSION + 1)

    assert make_key() != before


circular = []
circular.append(circular)


@pytest.mark.parametrize(
    "override",
    [
        {"messages": [{"content": object()}]},
        {"messages": [{"content": {SECRET_PROMPT}}]},
        {"messages": [{"content": b"bytes"}]},
        {"messages": [{"content": float("nan")}]},
        {"messages": [{"content": float("inf")}]},
        {"messages": [{"content": "\ud800"}]},
        {"messages": [{1: "a", "b": "c"}]},
        {"messages": circular},
        {"response_model": object},
    ],
    ids=[
        "object",
        "set",
        "bytes",
        "nan",
        "inf",
        "surrogate",
        "mixed-keys",
        "circular",
        "bad-model",
    ],
)
def test_unusable_key_inputs_return_none(override, caplog):
    assert make_key(**override) is None
    assert failed_operations(caplog) == ["key"]


# Basic behavior and workspace isolation


def test_round_trip(cache, caplog):
    put(cache)

    assert cache.get(WS_A, KEY_A) == make_response()
    assert failed_operations(caplog) == []


def test_missing_entry_is_a_silent_miss(cache, caplog):
    assert cache.get(WS_A, KEY_A) is None
    assert failed_operations(caplog) == []


def test_workspaces_are_isolated(cache):
    put(cache, WS_A, response=make_response(content="from A"))
    assert cache.get(WS_B, KEY_A) is None

    put(cache, WS_B, response=make_response(content="from B"))
    assert cache.get(WS_A, KEY_A).content == "from A"
    assert cache.get(WS_B, KEY_A).content == "from B"

    cache.delete(WS_A, KEY_A)
    assert cache.get(WS_A, KEY_A) is None
    assert cache.get(WS_B, KEY_A).content == "from B"


def test_overwrite_and_delete(cache):
    put(cache, response=make_response(content="old"))
    put(cache, response=make_response(content="new"))
    assert cache.get(WS_A, KEY_A).content == "new"

    cache.delete(WS_A, KEY_A)
    cache.delete(WS_A, KEY_A)
    assert cache.get(WS_A, KEY_A) is None


def test_keys_and_workspace_ids_are_normalized(cache):
    workspace = "abcdefab-1111-1111-1111-abcdefabcdef"
    put(cache, workspace.upper(), KEY_A.upper())

    assert cache.get(workspace, KEY_A) is not None


@pytest.mark.parametrize(
    "bad_key",
    ["", "a" * 63, "a" * 65, "g" * 64, "a" * 64 + "\n", " " + "a" * 63, None, 123, b"a" * 64],
)
@pytest.mark.parametrize("operation", ["get", "set", "delete"])
def test_invalid_cache_key(cache, client, caplog, bad_key, operation):
    if operation == "set":
        put(cache, key=bad_key)
    else:
        assert getattr(cache, operation)(WS_A, bad_key) is None

    assert client.table_calls == 0
    assert failed_operations(caplog) == [operation]


@pytest.mark.parametrize("bad_workspace", ["", "   ", "not-a-uuid", None, 123])
@pytest.mark.parametrize("operation", ["get", "set", "delete"])
def test_invalid_workspace(cache, client, caplog, bad_workspace, operation):
    if operation == "set":
        put(cache, workspace=bad_workspace)
    else:
        assert getattr(cache, operation)(bad_workspace, KEY_A) is None

    assert client.table_calls == 0
    assert failed_operations(caplog) == [operation]


# TTL and clock


@pytest.mark.parametrize("ttl", [MIN_TTL_SECONDS, 30, MAX_TTL_SECONDS])
def test_expiry_boundary(cache, clock, ttl):
    put(cache, ttl_seconds=ttl)

    clock.advance(seconds=ttl, microseconds=-1)
    assert cache.get(WS_A, KEY_A) is not None

    clock.advance(microseconds=1)
    assert cache.get(WS_A, KEY_A) is None

    clock.advance(seconds=1)
    assert cache.get(WS_A, KEY_A) is None


def test_default_ttl_is_used(cache, clock):
    put(cache)

    clock.advance(seconds=59)
    assert cache.get(WS_A, KEY_A) is not None
    clock.advance(seconds=1)
    assert cache.get(WS_A, KEY_A) is None


INVALID_TTLS = [0, -1, MAX_TTL_SECONDS + 1, True, False, 1.0, 1.5, "60"]


@pytest.mark.parametrize("ttl", INVALID_TTLS)
def test_invalid_call_ttl_skips_write(cache, caplog, ttl):
    put(cache, response=make_response(content="original"))
    put(cache, response=make_response(content="replacement"), ttl_seconds=ttl)

    assert cache.get(WS_A, KEY_A).content == "original"
    assert failed_operations(caplog) == ["set"]


@pytest.mark.parametrize("ttl", [*INVALID_TTLS, None])
@pytest.mark.parametrize("backend", ["memory", "supabase"])
def test_invalid_default_ttl_raises(client, backend, ttl):
    with pytest.raises((TypeError, ValueError)):
        if backend == "memory":
            MemoryLLMResponseCache(default_ttl_seconds=ttl)
        else:
            SupabaseLLMResponseCache(client, default_ttl_seconds=ttl)


BAD_CLOCK_VALUES = [
    datetime(2026, 1, 1),
    START.replace(tzinfo=NoOffset()),
    date(2026, 1, 1),
    "2026-01-01T12:00:00+00:00",
    0,
    None,
]


@pytest.mark.parametrize("bad_value", BAD_CLOCK_VALUES)
def test_bad_clock_is_best_effort(cache, clock, caplog, bad_value):
    put(cache, response=make_response(content="original"))
    clock.value = bad_value

    put(cache, response=make_response(content="replacement"))
    assert cache.get(WS_A, KEY_A) is None

    clock.value = START
    assert cache.get(WS_A, KEY_A).content == "original"
    assert failed_operations(caplog) == ["set", "get"]


@pytest.mark.parametrize("operation", ["get", "set"])
def test_bad_clock_does_not_reach_supabase(supabase_cache, client, clock, operation):
    clock.value = datetime(2026, 1, 1)

    if operation == "get":
        assert supabase_cache.get(WS_A, KEY_A) is None
    else:
        put(supabase_cache)

    assert client.table_calls == 0


def test_raising_clock_is_best_effort(client, caplog):
    def broken_clock():
        raise RuntimeError(SECRET_ERROR)

    cache = SupabaseLLMResponseCache(client, clock=broken_clock)

    put(cache)
    assert cache.get(WS_A, KEY_A) is None
    assert failed_operations(caplog) == ["set", "get"]


def test_non_utc_aware_clock_is_accepted(cache, clock):
    clock.value = START.astimezone(timezone(timedelta(hours=5, minutes=30)))
    put(cache)

    assert cache.get(WS_A, KEY_A) is not None


# Validation of responses and write arguments


INVALID_RESPONSE_VALUES = [
    *[
        (name, value)
        for name in ("content", "provider", "model")
        for value in ("", "   ", None, 1, b"text")
    ],
    *[(name, value) for name in TOKEN_FIELDS for value in (-1, True, False, 1.0, "1", None)],
    ("content", "x" * (MAX_CONTENT_CHARS + 1)),
]


@pytest.mark.parametrize(
    ("name", "value"), INVALID_RESPONSE_VALUES,
    ids=[f"invalid-{i}" for i in range(len(INVALID_RESPONSE_VALUES))],
)
def test_invalid_response_is_not_written(cache, client, caplog, name, value):
    put(cache, response=make_response(**{name: value}))

    assert client.table_calls == 0
    assert cache.get(WS_A, KEY_A) is None
    assert failed_operations(caplog) == ["set"]


@pytest.mark.parametrize("response", [{}, "text", object()])
def test_wrong_response_type_is_not_written(cache, client, caplog, response):
    put(cache, response=response)

    assert client.table_calls == 0
    assert failed_operations(caplog) == ["set"]


def test_response_boundaries_are_accepted(cache):
    response = make_response(
        content="x" * MAX_CONTENT_CHARS,
        prompt_tokens=0,
        completion_tokens=0,
        total_tokens=0,
    )
    put(cache, response=response)

    assert cache.get(WS_A, KEY_A) == response


@pytest.mark.parametrize("name", ["task", "prompt_version"])
@pytest.mark.parametrize("value", ["", "   ", None, 1, b"v1"])
def test_invalid_write_text(cache, client, caplog, name, value):
    put(cache, **{name: value})

    assert client.table_calls == 0
    assert cache.get(WS_A, KEY_A) is None
    assert failed_operations(caplog) == ["set"]


@pytest.mark.parametrize(
    ("value", "error"),
    [
        (0, ValueError),
        (-1, ValueError),
        (True, TypeError),
        (False, TypeError),
        (1.0, TypeError),
        (1.5, TypeError),
        ("10", TypeError),
        (None, TypeError),
    ],
)
def test_invalid_max_entries(value, error):
    with pytest.raises(error):
        MemoryLLMResponseCache(max_entries=value)


# Memory eviction and thread safety


def test_eviction_is_fifo_even_after_a_read():
    cache = MemoryLLMResponseCache(max_entries=2)
    put(cache, key=KEY_A)
    put(cache, key=KEY_B)
    assert cache.get(WS_A, KEY_A) is not None

    put(cache, key="c" * 64)

    assert cache.get(WS_A, KEY_A) is None
    assert cache.get(WS_A, KEY_B) is not None
    assert cache.get(WS_A, "c" * 64) is not None


def test_overwrite_makes_entry_newest():
    cache = MemoryLLMResponseCache(max_entries=2)
    put(cache, key=KEY_A)
    put(cache, key=KEY_B)
    put(cache, key=KEY_A)

    put(cache, key="c" * 64)

    assert cache.get(WS_A, KEY_A) is not None
    assert cache.get(WS_A, KEY_B) is None


def test_delete_frees_capacity():
    cache = MemoryLLMResponseCache(max_entries=2)
    put(cache, key=KEY_A)
    put(cache, key=KEY_B)
    cache.delete(WS_A, KEY_B)

    put(cache, key="c" * 64)

    assert cache.get(WS_A, KEY_A) is not None


def test_capacity_is_shared_across_workspaces():
    cache = MemoryLLMResponseCache(max_entries=1)
    put(cache, WS_A)
    put(cache, WS_B)

    assert cache.get(WS_A, KEY_A) is None
    assert cache.get(WS_B, KEY_A) is not None


def test_concurrent_access(caplog):
    cache = MemoryLLMResponseCache(max_entries=10)
    workers = 8
    barrier = threading.Barrier(workers)

    def work(worker):
        barrier.wait(timeout=5)
        for index in range(300):
            key = f"{index % 20:064x}"
            put(cache, key=key, response=make_response(content=key))
            hit = cache.get(WS_A, key)
            assert hit is None or hit.content == key
            if (index + worker) % 7 == 0:
                cache.delete(WS_A, key)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(work, range(workers)))

    assert len(cache._entries) <= 10
    # The cache swallows exceptions, so the log is where failures would show.
    assert failed_operations(caplog) == []


@pytest.mark.asyncio
async def test_works_with_to_thread(cache):
    await asyncio.to_thread(put, cache)

    assert await asyncio.to_thread(cache.get, WS_A, KEY_A) == make_response()
    await asyncio.to_thread(cache.delete, WS_A, KEY_A)
    assert await asyncio.to_thread(cache.get, WS_A, KEY_A) is None


# Supabase queries


def test_supabase_write(supabase_cache, client):
    put(supabase_cache)

    query = client.executed[-1]
    assert (query.table, query.operation) == (TABLE_NAME, "upsert")
    assert query.on_conflict == "workspace_id,cache_key"
    assert query.row == {
        "workspace_id": WS_A,
        "cache_key": KEY_A,
        "task": "caption_generation",
        "prompt_version": "v1",
        **{name: getattr(make_response(), name) for name in RESPONSE_FIELDS},
        "created_at": START.isoformat(),
        "expires_at": (START + timedelta(seconds=60)).isoformat(),
    }


def test_supabase_read(supabase_cache, client):
    supabase_cache.get(WS_A, KEY_A)

    query = client.executed[-1]
    assert (query.table, query.operation) == (TABLE_NAME, "select")
    assert query.columns == list(RESPONSE_FIELDS)
    assert query.filters == [
        ("eq", "workspace_id", WS_A),
        ("eq", "cache_key", KEY_A),
        ("gt", "expires_at", START.isoformat()),
    ]
    assert query.row_limit == 1


def test_supabase_delete(supabase_cache, client):
    supabase_cache.delete(WS_A, KEY_A)

    query = client.executed[-1]
    assert (query.table, query.operation) == (TABLE_NAME, "delete")
    assert query.filters == [
        ("eq", "workspace_id", WS_A),
        ("eq", "cache_key", KEY_A),
    ]


# Malformed rows and failures


def good_row(**overrides):
    row = {name: getattr(make_response(), name) for name in RESPONSE_FIELDS}
    row.update(overrides)
    return row


def assert_miss_for_data(cache, client, caplog, data):
    client.forced_result = SimpleNamespace(data=data)

    assert cache.get(WS_A, KEY_A) is None
    assert failed_operations(caplog) == ["get"]


@pytest.mark.parametrize(
    "data",
    [None, {}, {"content": "x"}, "text", 5, (good_row(),), [None], ["text"], [[]]],
)
def test_malformed_result_data(supabase_cache, client, caplog, data):
    assert_miss_for_data(supabase_cache, client, caplog, data)


@pytest.mark.parametrize("name", RESPONSE_FIELDS)
def test_row_with_missing_field(supabase_cache, client, caplog, name):
    row = good_row()
    del row[name]

    assert_miss_for_data(supabase_cache, client, caplog, [row])


@pytest.mark.parametrize(
    ("name", "value"), INVALID_RESPONSE_VALUES,
    ids=[f"invalid-{i}" for i in range(len(INVALID_RESPONSE_VALUES))],
)
def test_row_with_invalid_value(supabase_cache, client, caplog, name, value):
    assert_miss_for_data(supabase_cache, client, caplog, [good_row(**{name: value})])


def test_result_without_data_attribute(supabase_cache, client, caplog):
    client.forced_result = SimpleNamespace()

    assert supabase_cache.get(WS_A, KEY_A) is None
    assert failed_operations(caplog) == ["get"]


def test_extra_row_fields_are_ignored(supabase_cache, client):
    client.forced_result = SimpleNamespace(data=[good_row(extra="ignored")])

    assert supabase_cache.get(WS_A, KEY_A) == make_response()


@pytest.mark.parametrize("stage", ["table", "execute"])
@pytest.mark.parametrize("operation", ["get", "set", "delete"])
def test_supabase_failure_is_swallowed(supabase_cache, client, caplog, stage, operation):
    client.fail_stage = stage

    if operation == "set":
        put(supabase_cache)
    else:
        assert getattr(supabase_cache, operation)(WS_A, KEY_A) is None

    assert failed_operations(caplog) == [operation]
    assert caplog.records[-1].error_type == "RuntimeError"


# Privacy


def test_logs_do_not_expose_sensitive_values(supabase_cache, client, caplog):
    make_key(messages=[{"content": {SECRET_PROMPT}}])
    put(supabase_cache, response=make_response(total_tokens=SECRET_CONTENT))

    client.forced_result = SimpleNamespace(data=[good_row(prompt_tokens=SECRET_CONTENT)])
    supabase_cache.get(WS_A, KEY_A)

    client.fail_stage = "execute"
    put(supabase_cache)
    supabase_cache.get(WS_A, KEY_A)
    supabase_cache.delete(WS_A, KEY_A)

    assert failed_operations(caplog) == ["key", "set", "get", "set", "get", "delete"]

    logged = caplog.text + "".join(str(record.__dict__) for record in caplog.records)
    for secret in (
        SECRET_PROMPT,
        SECRET_CONTENT,
        SECRET_ERROR,
        WS_A,
        KEY_A,
    ):
        assert secret not in logged
    assert all(record.exc_info is None for record in caplog.records)


def test_repr_hides_content():
    assert SECRET_CONTENT not in repr(make_response())
