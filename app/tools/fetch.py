"""SSRF 安全的图片抓取：只允许 http/https、公网地址、图片 Content-Type、≤5MB。

图搜命中的缩略图来自任意第三方站点，抓取前必须挡住内网/回环/保留地址，
并限制体积与重定向次数。DNS 解析与真正连接之间仍有重绑定窗口，这是本项目的
已知限制；生产环境应把解析到的 IP 固定到连接上。
"""

from __future__ import annotations

import ipaddress
import socket
import threading
from urllib.parse import urljoin, urlsplit

import httpx

MAX_BYTES = 5 * 1024 * 1024
MAX_TEXT_BYTES = 6 * 1024 * 1024
MAX_REDIRECTS = 3
DNS_TIMEOUT = 3.0
# 部分品牌官网会拦截非浏览器 UA（如 yili.com 对自定义 UA 返回 403）；
# 抓取的是公开页面，用常见浏览器 UA 提高可达性，SSRF 防护不变。
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


class FetchError(ValueError):
    pass


def _resolve(host: str, port: int, timeout: float | None = None) -> list:
    """getaddrinfo 没有超时参数，放进守护线程等待，避免网络不通时卡死。"""
    wait = DNS_TIMEOUT if timeout is None else timeout
    outcome: dict = {}

    def worker() -> None:
        try:
            outcome["infos"] = socket.getaddrinfo(
                host, port, type=socket.SOCK_STREAM
            )
        except Exception as exc:  # noqa: BLE001 - 原样带回给主线程
            outcome["error"] = exc

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    thread.join(wait)
    if thread.is_alive():
        raise FetchError(f"域名解析超时：{host}")
    if "error" in outcome:
        raise FetchError(f"域名解析失败：{host}") from outcome["error"]
    return outcome.get("infos") or []


def _assert_public(url: str) -> None:
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"}:
        raise FetchError(f"只允许 http/https：{url[:80]}")
    host = parsed.hostname
    if not host:
        raise FetchError("URL 缺少主机名")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    infos = _resolve(host, port)
    for info in infos:
        address = info[4][0]
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            raise FetchError(f"无法识别的地址：{address}") from None
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            raise FetchError(f"拒绝内网/保留地址：{ip}")


def _http_get(url: str, timeout: float) -> httpx.Response:
    """httpx 会逐个尝试解析到的 IP，最坏能拖到几十秒；用守护线程加总超时。"""
    outcome: dict = {}

    def worker() -> None:
        try:
            outcome["response"] = httpx.get(
                url,
                timeout=timeout,
                follow_redirects=False,
                headers={"User-Agent": USER_AGENT},
            )
        except Exception as exc:  # noqa: BLE001 - 原样带回给主线程
            outcome["error"] = exc

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    thread.join(timeout + 1.0)
    if thread.is_alive():
        raise FetchError(f"抓取超时：{url[:80]}")
    if "error" in outcome:
        raise FetchError(f"抓取失败：{type(outcome['error']).__name__}") from outcome[
            "error"
        ]
    return outcome["response"]


def fetch_image_bytes(
    url: str, *, timeout: float = 4.0, max_bytes: int = MAX_BYTES
) -> bytes:
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        _assert_public(current)
        response = _http_get(current, timeout)
        if response.status_code in {301, 302, 303, 307, 308}:
            location = response.headers.get("location")
            if not location:
                raise FetchError("重定向缺少 Location")
            current = urljoin(current, location)
            continue
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise FetchError(f"HTTP {response.status_code}：{current[:80]}") from exc
        content_type = (
            (response.headers.get("content-type") or "").split(";")[0].strip().lower()
        )
        if not content_type.startswith("image/"):
            raise FetchError(f"非图片 Content-Type：{content_type or 'unknown'}")
        data = response.content
        if not data:
            raise FetchError("空图片")
        if len(data) > max_bytes:
            raise FetchError("图片超过体积上限")
        return data
    raise FetchError("重定向次数过多")


def fetch_text(
    url: str, *, timeout: float = 8.0, max_bytes: int = MAX_TEXT_BYTES
) -> tuple[str, str]:
    """抓 HTML/文本页面，返回 ``(text, final_url)``；SSRF 规则与图片抓取一致。"""
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        _assert_public(current)
        response = _http_get(current, timeout)
        if response.status_code in {301, 302, 303, 307, 308}:
            location = response.headers.get("location")
            if not location:
                raise FetchError("重定向缺少 Location")
            current = urljoin(current, location)
            continue
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise FetchError(f"HTTP {response.status_code}：{current[:80]}") from exc
        content_type = (
            (response.headers.get("content-type") or "").split(";")[0].strip().lower()
        )
        if content_type and not (
            content_type.startswith("text/")
            or content_type in {"application/xhtml+xml", "application/xml"}
        ):
            raise FetchError(f"非文本 Content-Type：{content_type}")
        data = response.content
        if len(data) > max_bytes:
            raise FetchError("页面超过体积上限")
        encoding = response.charset_encoding or "utf-8"
        try:
            text = data.decode(encoding, errors="replace")
        except LookupError:
            text = data.decode("utf-8", errors="replace")
        return text, current
    raise FetchError("重定向次数过多")
