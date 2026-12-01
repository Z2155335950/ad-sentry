"""SSRF 安全抓图：协议/内网/Content-Type/体积与重定向。"""

from __future__ import annotations

import socket

import pytest
from app.tools import fetch

PUBLIC = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
LOOPBACK = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0))]
PRIVATE = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 0))]


class FakeResponse:
    def __init__(self, status=200, headers=None, content=b"image-bytes"):
        self.status_code = status
        self.headers = headers or {"content-type": "image/jpeg"}
        self.content = content

    def raise_for_status(self):
        return None


def test_rejects_non_http_scheme():
    with pytest.raises(fetch.FetchError):
        fetch.fetch_image_bytes("file:///etc/passwd")


@pytest.mark.parametrize("resolved", [LOOPBACK, PRIVATE])
def test_rejects_private_addresses(monkeypatch, resolved):
    monkeypatch.setattr(fetch.socket, "getaddrinfo", lambda *_a, **_k: resolved)
    with pytest.raises(fetch.FetchError):
        fetch.fetch_image_bytes("http://internal.example/a.jpg")


def test_rejects_dns_timeout(monkeypatch):
    import time

    monkeypatch.setattr(fetch, "DNS_TIMEOUT", 0.05)
    monkeypatch.setattr(
        fetch.socket,
        "getaddrinfo",
        lambda *_a, **_k: time.sleep(0.5) or PUBLIC,
    )
    with pytest.raises(fetch.FetchError):
        fetch.fetch_image_bytes("https://slow.example/a.jpg")


def test_rejects_hanging_connection(monkeypatch):
    import time

    monkeypatch.setattr(fetch.socket, "getaddrinfo", lambda *_a, **_k: PUBLIC)
    monkeypatch.setattr(fetch.httpx, "get", lambda *_a, **_k: time.sleep(5))
    with pytest.raises(fetch.FetchError):
        fetch.fetch_image_bytes("https://slow.example/a.jpg", timeout=0.1)


def test_fetches_public_image(monkeypatch):
    monkeypatch.setattr(fetch.socket, "getaddrinfo", lambda *_a, **_k: PUBLIC)
    calls = {}

    def fake_get(url, **kwargs):
        calls["url"] = url
        calls["timeout"] = kwargs.get("timeout")
        return FakeResponse()

    monkeypatch.setattr(fetch.httpx, "get", fake_get)
    data = fetch.fetch_image_bytes("https://cdn.example/a.jpg", timeout=3.0)
    assert data == b"image-bytes"
    assert calls["url"] == "https://cdn.example/a.jpg"
    assert calls["timeout"] == 3.0


def test_rejects_non_image_content_type(monkeypatch):
    monkeypatch.setattr(fetch.socket, "getaddrinfo", lambda *_a, **_k: PUBLIC)
    monkeypatch.setattr(
        fetch.httpx,
        "get",
        lambda *_a, **_k: FakeResponse(headers={"content-type": "text/html"}),
    )
    with pytest.raises(fetch.FetchError):
        fetch.fetch_image_bytes("https://example.com/page")


def test_rejects_oversized_payload(monkeypatch):
    monkeypatch.setattr(fetch.socket, "getaddrinfo", lambda *_a, **_k: PUBLIC)
    monkeypatch.setattr(
        fetch.httpx, "get", lambda *_a, **_k: FakeResponse(content=b"x" * 32)
    )
    with pytest.raises(fetch.FetchError):
        fetch.fetch_image_bytes("https://example.com/a.jpg", max_bytes=16)


def test_follows_redirect_after_revalidating_host(monkeypatch):
    hosts = []
    monkeypatch.setattr(
        fetch.socket,
        "getaddrinfo",
        lambda host, *_a, **_k: hosts.append(host) or PUBLIC,
    )
    calls = []

    def fake_get(url, **_kwargs):
        calls.append(url)
        if len(calls) == 1:
            return FakeResponse(
                status=302, headers={"location": "https://cdn.example/b.jpg"}
            )
        return FakeResponse()

    monkeypatch.setattr(fetch.httpx, "get", fake_get)
    data = fetch.fetch_image_bytes("https://example.com/a.jpg")
    assert data == b"image-bytes"
    assert calls == [
        "https://example.com/a.jpg",
        "https://cdn.example/b.jpg",
    ]
    assert hosts == ["example.com", "cdn.example"]
