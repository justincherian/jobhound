"""Shared test setup.

Network guard (SPEC §2, §0 rule 5): no test may reach the network or the LLM.
Every socket connect to a non-loopback address raises. HTTP is mocked with
respx, which intercepts before any socket is opened.
"""

from __future__ import annotations

import socket
from pathlib import Path

import pytest

_LOOPBACK = {"127.0.0.1", "::1", "localhost"}
_real_connect = socket.socket.connect
_real_connect_ex = socket.socket.connect_ex
_real_getaddrinfo = socket.getaddrinfo
_real_sendto = socket.socket.sendto


def _allowed(address) -> bool:
    if isinstance(address, tuple) and address:
        return str(address[0]) in _LOOPBACK
    # AF_UNIX paths are local
    return isinstance(address, (str, bytes))


class NetworkBlocked(RuntimeError):
    pass


def _guard_connect(self, address):
    if not _allowed(address):
        raise NetworkBlocked(f"tests must not use the network: connect to {address!r}")
    return _real_connect(self, address)


def _guard_connect_ex(self, address):
    if not _allowed(address):
        raise NetworkBlocked(f"tests must not use the network: connect to {address!r}")
    return _real_connect_ex(self, address)


def _guard_getaddrinfo(host, *a, **kw):
    if host is not None and str(host if not isinstance(host, bytes) else host.decode()) not in _LOOPBACK:
        raise NetworkBlocked(f"tests must not resolve hostnames: {host!r}")
    return _real_getaddrinfo(host, *a, **kw)


def _guard_sendto(self, data, *args):
    address = args[-1] if args else None
    if not _allowed(address):
        raise NetworkBlocked(f"tests must not use the network: sendto {address!r}")
    return _real_sendto(self, data, *args)


@pytest.fixture(autouse=True)
def _fixed_dictionary(monkeypatch):
    """Letters' dictionary check uses a small fixed word list, so tests don't depend on the host."""
    monkeypatch.setenv("JOBHOUND_DICT", str(Path(__file__).resolve().parent / "fixtures" / "dict_small.txt"))


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    monkeypatch.setattr(socket.socket, "connect", _guard_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", _guard_connect_ex)
    monkeypatch.setattr(socket.socket, "sendto", _guard_sendto)
    monkeypatch.setattr(socket, "getaddrinfo", _guard_getaddrinfo)
    yield


@pytest.fixture
def settings(tmp_path, monkeypatch):
    """Settings isolated from any developer .env, with a temp data dir."""
    from app.config import Settings

    monkeypatch.chdir(tmp_path)  # no .env here
    return Settings(
        _env_file=None,
        jobhound_data_dir=tmp_path / "data",
        contact_email="test@example.invalid",
        current_employer="ExampleCorp",
    )


@pytest.fixture
def migrated(settings):
    from app.db import migrate

    migrate(settings)
    return settings


@pytest.fixture
def sm(migrated):
    from app.db import make_engine, make_sessionmaker

    engine = make_engine(migrated)
    yield make_sessionmaker(engine)
    engine.dispose()


# ---------------------------------------------------------------- fetch fixtures
@pytest.fixture
def clock():
    from app.fetch.clock import FakeClock

    return FakeClock()


@pytest.fixture
def mock():
    """respx router; robots.txt answers 404 (allow all) unless a test overrides it."""
    import httpx
    import respx

    with respx.mock(assert_all_called=False) as m:
        m.get(url__regex=r".*/robots\.txt$", name="robots").mock(return_value=httpx.Response(404))
        yield m


@pytest.fixture
async def fetcher(migrated, sm, clock, mock):
    import random

    from app.fetch.fetcher import Fetcher

    f = Fetcher(migrated, sm, clock=clock, rng=random.Random(7))
    yield f
    await f.aclose()


FIXTURES = Path(__file__).resolve().parent / "fixtures"


def fixture_json(rel: str):
    import json

    return json.loads((FIXTURES / rel).read_text())


def wait_task(client, location: str, timeout: float = 15.0) -> dict:
    """Follow a redirect that carries ?task=<id> and wait until the background task finishes."""
    import time
    from urllib.parse import parse_qs, urlsplit

    tid = parse_qs(urlsplit(location).query)["task"][0]
    deadline = time.time() + timeout
    while time.time() < deadline:
        d = client.get(f"/tasks/{tid}.json").json()
        if not d.get("running", False):
            return d
        time.sleep(0.05)
    raise AssertionError(f"task {tid} still running after {timeout}s")
