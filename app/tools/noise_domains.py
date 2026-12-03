"""技术噪声域名表：搜索跳转包装、代理缩略图、缓存页与图片搜索 UI。

这些主机/路径只承载展示或跳转，不是图片的真实来源页；命中后不计入证据，
也不参与整图/元素的风险定级。表在
``data/watchlists/noise_domains.json``，按行维护即可增删：

- ``host_suffixes``：主机或后缀（``gstatic.com`` 覆盖 ``encrypted-tbn0.gstatic.com``）；
- ``host_patterns``：主机正则（百度/Bing 的数字子域）；
- ``path_prefixes``：主机 + 路径前缀（``google.com`` + ``/goto``）。

注意：图库、社交、新闻、电商是真实来源页，不能加进噪声表。表缺失或损坏时
不做过滤并记 warning，避免静默误伤。
"""

from __future__ import annotations

import json
import logging
import re
import threading
from pathlib import Path
from urllib.parse import urlsplit

from app.config import settings

logger = logging.getLogger(__name__)

_LOCK = threading.Lock()
_WARNED: set[str] = set()
_CACHE: dict = {
    "key": None,
    "suffixes": (),
    "patterns": (),
    "paths": (),
}


def _path() -> Path:
    return Path(settings.watchlists_dir) / "noise_domains.json"


def _empty(key=None) -> dict:
    return {"key": key, "suffixes": (), "patterns": (), "paths": ()}


def _load() -> dict:
    path = _path()
    try:
        stat = path.stat()
    except OSError:
        label = str(path)
        if label not in _WARNED:
            _WARNED.add(label)
            logger.warning("噪声域名表缺失：%s，跳过技术噪声过滤", path)
        return _empty(label)
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    with _LOCK:
        if _CACHE["key"] == key:
            return _CACHE
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("噪声域名表读取失败 %s: %s", path, exc)
            return _empty(key)
        suffixes = tuple(
            dict.fromkeys(
                str(item).strip().lower().strip(".")
                for item in (data.get("host_suffixes") or [])
                if str(item).strip()
            )
        )
        patterns = []
        for raw in data.get("host_patterns") or []:
            try:
                patterns.append(re.compile(str(raw), re.IGNORECASE))
            except re.error as exc:
                logger.warning("噪声域名表正则无效 %r: %s", raw, exc)
        paths = tuple(
            (
                str(item.get("host") or "").strip().lower().strip("."),
                str(item.get("prefix") or "").strip(),
            )
            for item in (data.get("path_prefixes") or [])
            if isinstance(item, dict) and item.get("host") and item.get("prefix")
        )
        _CACHE.update(
            {
                "key": key,
                "suffixes": suffixes,
                "patterns": tuple(patterns),
                "paths": paths,
            }
        )
        return _CACHE


def reset_cache() -> None:
    """测试用：清空按 mtime 缓存，切换 watchlists_dir 后立即生效。"""
    with _LOCK:
        _CACHE.update(_empty())


def _host_matches(host: str, rule: str) -> bool:
    return host == rule or host.endswith("." + rule)


def is_noise_host(host: str, path: str = "") -> bool:
    host = (host or "").lower()
    if not host:
        return False
    config = _load()
    if any(_host_matches(host, suffix) for suffix in config["suffixes"]):
        return True
    if any(pattern.match(host) for pattern in config["patterns"]):
        return True
    if path:
        for rule_host, prefix in config["paths"]:
            if path.startswith(prefix) and _host_matches(host, rule_host):
                return True
    return False


def is_noise_url(url: str) -> bool:
    text = (url or "").strip()
    if not text:
        return False
    parsed = urlsplit(text if "://" in text else f"//{text}")
    return is_noise_host((parsed.hostname or ""), parsed.path or "")


def split_matches(matches: list[dict] | None) -> tuple[list[dict], int]:
    """返回 (保留的命中, 被丢弃的技术噪声条数)；保持原有顺序。"""
    kept: list[dict] = []
    dropped = 0
    for match in matches or []:
        if isinstance(match, dict) and is_noise_url(str(match.get("url") or "")):
            dropped += 1
            continue
        kept.append(match)
    return kept, dropped
