"""Fixtures of the integration tests."""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from urllib.parse import urlsplit

import asyncpg
import pytest

DATABASE_URL = os.environ.get("ARB_TEST_DATABASE_URL", "")


@pytest.fixture
async def dsn() -> AsyncIterator[str]:
    """A fresh, empty database on ``ARB_TEST_DATABASE_URL``; dropped afterwards."""
    name = f"arb_test_{uuid.uuid4().hex[:12]}"
    admin = await asyncpg.connect(DATABASE_URL)
    try:
        await admin.execute(f"CREATE DATABASE {name}")
        try:
            yield urlsplit(DATABASE_URL)._replace(path=f"/{name}").geturl()
        finally:
            await admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
    finally:
        await admin.close()
