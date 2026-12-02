"""联网演示 profile：显式在线、无密钥、预检逻辑。"""

from __future__ import annotations

from scripts import check_demo_profile as demo_profile


def test_demo_profile_is_explicit_online_and_has_no_key():
    profile = demo_profile.parse_env_file(demo_profile.DEMO_ENV)
    assert profile["TOOLS_MODE"] == "live"
    assert profile["IMAGE_SEARCH_PROVIDER"] == "serpapi"
    assert profile["SERPAPI_CACHE_ONLY"] == "false"
    assert profile["ELEMENT_SEARCH_STRATEGY"] == "manual"
    assert "SERPAPI_API_KEY" not in profile
    assert demo_profile.check(profile, {"SERPAPI_API_KEY": "x"}, {}) == []


def test_demo_profile_requires_key():
    profile = demo_profile.parse_env_file(demo_profile.DEMO_ENV)
    errors = demo_profile.check(profile, {}, {})
    assert any("SERPAPI_API_KEY" in error for error in errors)


def test_demo_profile_rejects_offline_or_embedded_key():
    profile = demo_profile.parse_env_file(demo_profile.DEMO_ENV)
    profile = {
        **profile,
        "SERPAPI_CACHE_ONLY": "true",
        "SERPAPI_API_KEY": "secret",
    }
    errors = demo_profile.check(profile, {"SERPAPI_API_KEY": "x"}, {})
    assert any("SERPAPI_CACHE_ONLY" in error for error in errors)
    assert any("不能写进 .env.demo" in error for error in errors)
