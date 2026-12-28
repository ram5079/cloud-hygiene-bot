"""Local AWS isolation and outbound network blocking utilities.

Ensures tests and local demonstration scripts:
- Use dummy AWS credentials only.
- Disable EC2 instance metadata credential discovery.
- Ignore any existing AWS profile/config/credentials files on the developer machine.
- Block outbound network socket connections so real AWS APIs cannot be reached.
"""

from __future__ import annotations

import os
import socket
from contextlib import contextmanager
from typing import Iterator

DUMMY_AWS_ENV: dict[str, str] = {
    "AWS_ACCESS_KEY_ID": "testing",
    "AWS_SECRET_ACCESS_KEY": "testing",
    "AWS_SECURITY_TOKEN": "testing",
    "AWS_SESSION_TOKEN": "testing",
    "AWS_DEFAULT_REGION": "us-east-1",
    "AWS_REGION": "us-east-1",
    "AWS_EC2_METADATA_DISABLED": "true",
    # Redirect config/credentials paths away from user's home directory
    "AWS_CONFIG_FILE": os.devnull,
    "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
}

CLEARED_AWS_ENV_KEYS: tuple[str, ...] = (
    "AWS_PROFILE",
    "AWS_DEFAULT_PROFILE",
    "AWS_WEB_IDENTITY_TOKEN_FILE",
    "AWS_ROLE_ARN",
    "AWS_ROLE_SESSION_NAME",
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
    "AWS_CONTAINER_CREDENTIALS_FULL_URI",
    "AWS_CONTAINER_AUTHORIZATION_TOKEN",
    "AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE",
)


class NetworkBlockedError(RuntimeError):
    """Raised when code attempts an outbound network connection inside isolation."""


@contextmanager
def isolated_aws_env() -> Iterator[dict[str, str]]:
    """Temporarily replace AWS env vars with isolated dummy values."""
    saved: dict[str, str | None] = {}
    keys = set(DUMMY_AWS_ENV.keys()) | set(CLEARED_AWS_ENV_KEYS)
    for key in keys:
        saved[key] = os.environ.get(key)

    try:
        for key in CLEARED_AWS_ENV_KEYS:
            os.environ.pop(key, None)
        for key, value in DUMMY_AWS_ENV.items():
            os.environ[key] = value
        yield dict(DUMMY_AWS_ENV)
    finally:
        for key, prev in saved.items():
            if prev is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = prev


@contextmanager
def block_outbound_network() -> Iterator[None]:
    """Block all outbound TCP/UDP socket connects within the context.

    Moto intercepts botocore HTTP requests in-process without opening sockets,
    so any call reaching ``socket.connect`` or ``socket.create_connection``
    indicates an unintended external network attempt.
    """
    orig_connect = socket.socket.connect
    orig_connect_ex = socket.socket.connect_ex
    orig_create_connection = socket.create_connection
    orig_getaddrinfo = socket.getaddrinfo

    def _blocked_connect(self, address):  # type: ignore[no-untyped-def]
        raise NetworkBlockedError(
            f"Outbound network connection blocked by local isolation guard: {address!r}"
        )

    def _blocked_connect_ex(self, address):  # type: ignore[no-untyped-def]
        raise NetworkBlockedError(
            f"Outbound network connection (connect_ex) blocked by local isolation guard: {address!r}"
        )

    def _blocked_create_connection(address, *args, **kwargs):  # type: ignore[no-untyped-def]
        raise NetworkBlockedError(
            f"Outbound network connection (create_connection) blocked by local isolation guard: {address!r}"
        )

    def _blocked_getaddrinfo(host, port, *args, **kwargs):  # type: ignore[no-untyped-def]
        raise NetworkBlockedError(
            f"Outbound DNS resolution blocked by local isolation guard: {host!r}:{port!r}"
        )

    socket.socket.connect = _blocked_connect  # type: ignore[method-assign]
    socket.socket.connect_ex = _blocked_connect_ex  # type: ignore[method-assign]
    socket.create_connection = _blocked_create_connection  # type: ignore[assignment]
    socket.getaddrinfo = _blocked_getaddrinfo  # type: ignore[assignment]
    try:
        yield
    finally:
        socket.socket.connect = orig_connect  # type: ignore[method-assign]
        socket.socket.connect_ex = orig_connect_ex  # type: ignore[method-assign]
        socket.create_connection = orig_create_connection  # type: ignore[assignment]
        socket.getaddrinfo = orig_getaddrinfo  # type: ignore[assignment]
