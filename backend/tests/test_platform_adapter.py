"""Tests for the PlatformAdapter abstract interface."""

import pytest

from app.adapters.base import PlatformAdapter


class _CompleteAdapter(PlatformAdapter):
    platform = "dummy"

    async def fetch_posts(self, access_token, *, limit=25, cursor=None, since=None):
        return []

    async def fetch_metrics(self, access_token, post_ids):
        return {}

    async def fetch_comments(self, access_token, post_id, *, limit=50, cursor=None):
        return []

    async def publish(self, access_token, content):
        return {"id": "1"}


class _MissingPublishAdapter(PlatformAdapter):
    platform = "incomplete"

    async def fetch_posts(self, access_token, *, limit=25, cursor=None, since=None):
        return []

    async def fetch_metrics(self, access_token, post_ids):
        return {}

    async def fetch_comments(self, access_token, post_id, *, limit=50, cursor=None):
        return []


def test_platform_adapter_cannot_be_instantiated_directly():
    with pytest.raises(TypeError):
        PlatformAdapter()


def test_complete_subclass_can_be_instantiated():
    adapter = _CompleteAdapter()

    assert isinstance(adapter, PlatformAdapter)


def test_subclass_missing_abstract_method_cannot_be_instantiated():
    with pytest.raises(TypeError, match="publish"):
        _MissingPublishAdapter()
