"""Tests verifying offline AWS isolation and outbound network blocking."""

from __future__ import annotations

import os
import socket

import boto3
import pytest
from botocore.exceptions import HTTPClientError

from utils.isolation import NetworkBlockedError


def test_dummy_credentials_and_metadata_disabled() -> None:
    assert os.environ["AWS_ACCESS_KEY_ID"] == "testing"
    assert os.environ["AWS_SECRET_ACCESS_KEY"] == "testing"
    assert os.environ["AWS_EC2_METADATA_DISABLED"] == "true"
    assert os.environ["AWS_CONFIG_FILE"] == os.devnull
    assert os.environ["AWS_SHARED_CREDENTIALS_FILE"] == os.devnull
    assert "AWS_PROFILE" not in os.environ
    assert "AWS_DEFAULT_PROFILE" not in os.environ


def test_outbound_socket_connect_is_blocked() -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        with pytest.raises(NetworkBlockedError):
            sock.connect(("sts.amazonaws.com", 443))
    finally:
        sock.close()


def test_outbound_create_connection_is_blocked() -> None:
    with pytest.raises(NetworkBlockedError):
        socket.create_connection(("ec2.us-east-1.amazonaws.com", 443), timeout=1)


def test_outbound_dns_resolution_is_blocked() -> None:
    with pytest.raises(NetworkBlockedError):
        socket.getaddrinfo("sts.us-east-1.amazonaws.com", 443)


def test_unmocked_boto3_call_cannot_reach_real_aws() -> None:
    """Without Moto active, any real AWS call must be blocked by the isolation guard."""
    client = boto3.client("sts", region_name="us-east-1")
    with pytest.raises(HTTPClientError, match="blocked by local isolation guard") as exc_info:
        client.get_caller_identity()
    assert isinstance(exc_info.value.__context__, NetworkBlockedError)
