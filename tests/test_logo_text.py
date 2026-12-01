"""OCR 品牌行 → logo 锁定区：别名匹配、行级闸门与同带扩张。"""

from __future__ import annotations

from app.pipeline import logo_text


def test_match_brand_longest_alias():
    assert logo_text.match_brand("京东全球好物节")[0] == "京东"
    assert logo_text.match_brand("HUAWEI Mate 90")[0] == "华为"
    assert logo_text.match_brand("陈伟霆")[0] is None
    assert logo_text.match_brand("")[0] is None


def test_brand_line_requires_share_or_edge_position():
    # 纯品牌行与「品牌+活动名」锁定区 → logo
    assert logo_text.brand_line("京东", 0.25)[0] == "京东"
    assert logo_text.brand_line("京东全球好物节", 0.25)[0] == "京东"
    # 联合品牌锁定区：命中任一并通过闸门即可（取最长别名作为标签）
    assert logo_text.brand_line("京东 Panasonic", 0.25)[0] == "Panasonic"
    # 广告语中间顺带提到品牌 → 文字
    assert logo_text.brand_line("上京东搜「搭把手」", 0.25)[0] is None
    # 句柄与引流文案即使含品牌也不升级
    assert logo_text.brand_line("@迪桑特DESCENTE", 0.25)[0] is None
    assert logo_text.brand_line("详情见京东官网", 0.25)[0] is None
    # 占比过低
    assert logo_text.brand_line("第七届孝老爱老购物节上京东看看", 0.25)[0] is None


def test_grow_lockup_absorbs_adjacent_band_only():
    seed = (0.30, 0.30, 0.40, 0.34)
    neighbor = (0.15, 0.28, 0.29, 0.36)
    far = (0.30, 0.80, 0.40, 0.84)
    grown = logo_text.grow_lockup(seed, [seed, neighbor, far], 5.0)
    assert grown[0] <= 0.151
    assert grown[1] <= 0.281
    assert grown[3] < 0.4


def test_grow_lockup_rejects_smaller_slogan_line():
    # blind_04：NIKE 与「JUST DO IT」同带，但 Slogan 行高只有种子的 69%。
    seed = (0.0615, 0.0922, 0.224, 0.1781)
    slogan = (0.4385, 0.1328, 0.6896, 0.1922)
    assert logo_text.grow_lockup(seed, [seed, slogan], 5.0) == seed


def test_grow_lockup_keeps_similar_height_wide_lockup():
    # digitaling_13：京东 + 头等舱文字同属一个宽 lockup，行高比例 0.93。
    seed = (0.6352, 0.0344, 0.7194, 0.0619)
    neighbor = (0.8537, 0.0431, 0.9685, 0.0688)
    grown = logo_text.grow_lockup(seed, [seed, neighbor], 5.0)
    assert grown[2] >= 0.9684


def test_expand_lockup_extends_and_clamps():
    expanded = logo_text.expand_lockup((0.10, 0.00, 0.20, 0.05), 2.0, 1.0)
    assert expanded[1] == 0.0
    assert expanded[3] > 0.05
    expanded = logo_text.expand_lockup((0.10, 0.90, 0.20, 0.99), 1.0, 1.0)
    assert expanded[3] <= 1.0
