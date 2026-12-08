"""Pytest guard for isolated trusted tests, not an OS security sandbox."""

import ipaddress
import os
import socket
from pathlib import Path

import pytest


def require_loopback(address):
    host = address[0] if isinstance(address, tuple) else address
    if host == "localhost":
        return
    try:
        if ipaddress.ip_address(host).is_loopback:
            return
    except (TypeError, ValueError):
        pass
    raise AssertionError("External network is forbidden in the isolated harness")


def pytest_configure(config):
    root = Path(os.environ["AUTOAPPLY_TEST_ROOT"]).resolve(strict=True)
    if Path.cwd().resolve() != root or (root / ".env").exists():
        raise pytest.UsageError("Harness must run inside its fresh isolated workspace")
    if any(
        k.upper().startswith("HIRINGCAFE_")
        for k in os.environ
        if k.upper() not in {"HIRINGCAFE_DRY_RUN", "HIRINGCAFE_ENVIRONMENT"}
    ):
        raise pytest.UsageError("Production configuration is forbidden in harness")
    if os.environ.get("HIRINGCAFE_DRY_RUN") != "true":
        raise pytest.UsageError("Harness requires dry-run")
    # Windows asyncio uses local socket pairs. Permit loopback IPC, deny external
    # addresses and DNS. Existing browser fixture is offline and aborts all routes.
    originals = (
        socket.socket.connect,
        socket.socket.connect_ex,
        socket.getaddrinfo,
        socket.create_connection,
        socket.socket.sendto,
    )
    config._autoapply_original_network = originals

    def connect(sock, address):
        require_loopback(address)
        return originals[0](sock, address)

    def connect_ex(sock, address):
        require_loopback(address)
        return originals[1](sock, address)

    def getaddrinfo(host, *args, **kwargs):
        require_loopback(host)
        return originals[2](host, *args, **kwargs)

    def create_connection(address, *args, **kwargs):
        require_loopback(address)
        return originals[3](address, *args, **kwargs)

    def sendto(sock, *args):
        require_loopback(args[-1])
        return originals[4](sock, *args)

    socket.socket.connect = connect
    socket.socket.connect_ex = connect_ex
    socket.getaddrinfo = getaddrinfo
    socket.create_connection = create_connection
    socket.socket.sendto = sendto


def pytest_unconfigure(config):
    if original := getattr(config, "_autoapply_original_network", None):
        (
            socket.socket.connect,
            socket.socket.connect_ex,
            socket.getaddrinfo,
            socket.create_connection,
            socket.socket.sendto,
        ) = original
