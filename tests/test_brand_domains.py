"""品牌官网域名族：别名识别、子域/地区站匹配与来源标注。"""

from __future__ import annotations

from app.tools import brand_domains as bd


def test_find_brands_from_aliases_and_chinese():
    assert "霸王茶姬" in bd.find_brands("CHAGEE 霸王茶姬 新品海报")
    assert "安踏" in bd.find_brands("ANTA 跑鞋系列")
    assert "华为" in bd.find_brands("HUAWEI Mate 80 发布会")
    assert bd.find_brands("日常促销海报") == frozenset()


def test_official_labels_cover_roots_and_latin_aliases():
    labels = bd.official_labels(bd.find_brands("霸王茶姬"))
    assert {"chagee"} <= labels
    mi_labels = bd.official_labels(bd.find_brands("小米"))
    assert {"mi", "xiaomi"} <= mi_labels


def test_host_in_family_matches_subdomains_and_regions():
    labels = bd.official_labels(bd.find_brands("霸王茶姬"))
    for host in ("chagee.com", "vn.chagee.com", "global.chagee.com", "chagee.us"):
        assert bd.host_in_family(host, labels), host
    assert not bd.host_in_family("chageesen.com", labels)
    assert not bd.host_in_family("baijiahao.baidu.com", labels)


def test_annotate_matches_marks_official_idempotently():
    matches = [
        {"url": "https://baijiahao.baidu.com/s?id=1", "domain_kind": "unknown"},
        {"url": "https://vn.chagee.com/menu", "domain_kind": "unknown"},
    ]
    bd.annotate_matches(matches, "霸王茶姬 新品")
    assert [m["domain_kind"] for m in matches] == ["unknown", "official"]
    assert "品牌官网域名" in matches[1]["note"]
    # 幂等：再标注一次不重复追加 note
    bd.annotate_matches(matches, "霸王茶姬 新品")
    assert matches[1]["note"].count("品牌官网域名") == 1


def test_family_for_hosts_known_brand_and_generic_fallback():
    chagee = bd.family_for_hosts({"https://www.chagee.com/zh-cn/product/x"})
    assert "chagee" in chagee
    generic = bd.family_for_hosts({"https://brand.com/a"})
    assert "brand" in generic
    assert "com" not in generic
