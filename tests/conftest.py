"""Shared test setup.

Network guard (SPEC §2, §0 rule 5): no test may reach the network or the LLM.
Every socket connect to a non-loopback address raises. HTTP is mocked with
respx, which intercepts before any socket is opened.
"""

from __future__ import annotations

import socket

import pytest

_LOOPBACK = {"127.0.0.1", "::1", "localhost"}
_real_connect = socket.socket.connect
_real_connect_ex = socket.socket.connect_ex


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


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    monkeypatch.setattr(socket.socket, "connect", _guard_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", _guard_connect_ex)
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
