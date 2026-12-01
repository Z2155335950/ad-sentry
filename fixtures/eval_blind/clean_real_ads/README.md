# 真实干净广告代理集（官方品牌 campaign，非客户素材）

2026-12-01 收集。共 **30 张**：

- **15 张新抓**：一加 7、小鹏 P7 5、Apple iPhone 2、DJI Pocket 3 1，来自品牌官网首页/产品页的 campaign 或产品主视觉；
- **15 张复用**：`../china_public_ads/` 的华为/小米/霸王茶姬/安踏/OPPO 官方公开宣传图，不重复下载。

用途是测“**干净广告被误报**”，不是侵权正例，也不是客户投放原图。

## 干净口径（重要）

- **干净 = 品牌自有官方 campaign/产品视觉，未发现第三方 IP 或真人代言。**
- 这**不是法律 clearance**，也不代表图片可以再分发、商用或上传第三方图搜。
- 已排除：
  - 一加 × 宝可梦联名 banner（第三方 IP）；
  - 理想 L9 人物模特图（真人出镜，无法确认肖像授权）；
  - Nike / 李宁 / Apple 的 og:image logo 图（不是广告）；
  - DJI Mavic 风景样张、Honor 空白产品图等非 campaign 图。
- 仍含人物/手/路人的图已用 `no_person_visual=false` 标出：
  - `xiaomi17_visual`、`xiaomi17_detail`：官网 README 注明模特为 AI 生成，不是真人肖像；
  - `oneplus_ace6_handheld`：手持手柄；
  - `xiaopeng_p7_storefront`：街景中的路人；
  - `apple_iphone_duo`：手持折叠机；
  - `oneplus_os16_hero`：Haar 人脸候选，肉眼未见人物。

严格误报测试建议先用 `no_person_visual=true` 的 **24 张**，避免人物/名人检测混淆结论；再跑全量 30 张。

## 文件

| 文件 | 说明 |
| --- | --- |
| `sources.json` | 30 条：name/brand/title/path/source_page/image_url/尺寸/格式/SHA-256/content_flags/no_person_visual/origin |
| `manifest.csv` | 同上的扁平表，UTF-8 BOM，方便 Excel 打开 |
| `contact_sheet.jpg` | 30 张缩略图，人工快速核对 |
| `images/` | 15 张新图；复用的 15 张仍指向 `../china_public_ads/images/` |

> `images/` 与 `contact_sheet.jpg` 不入库；按 `sources.json` 的 `image_url` 重新抓取即可重建本机数据集。

每条记录的 `origin`：
- `new_official_campaign`：本次新抓；
- `reused_official_brand`：复用已有官方品牌代理集。

## 怎么用

### 1. 只测图搜命中（现成脚本）

```bash
python scripts/eval_serpapi_blind.py --sources fixtures/eval_blind/clean_real_ads/sources.json --report-prefix clean_real_ads_report
```

默认只回放缓存；这些图尚未录制，回放会显示 not_recorded。要真实调用：

```bash
python scripts/eval_serpapi_blind.py --sources fixtures/eval_blind/clean_real_ads/sources.json --report-prefix clean_real_ads_report --record
```

**成本**：每张 1 次 SerpAPI 额度，30 张 = 30 次；开 exact 再 +30 次。先查账户余额。

### 2. 测“干净广告被抬成中风险”（建议下一步）

`eval_serpapi_blind.py` 只统计 Top-N 来源命中，不输出风险等级。要验证整图 P2 → `_finding_level(P2)="medium"` 的误报路径，需要：

1. 对每张图取整图 SerpAPI 响应；
2. 调 `app.tools.websearch.assess` 得到 P0/P1/P2；
3. 按产品规则映射（P0/P1→高，P2→中）；
4. 统计 `no_person_visual=true` 子集里 P2→中的比例。

已实现 `scripts/eval_clean_risk.py`：

```bash
python scripts/eval_clean_risk.py --live --report-prefix live_30
```

默认只回放缓存；`--live` 为缺失图片上传搜索，每张 1 次额度。报告写 `data/clean_real_ads/`。

**本轮结果（2026-12-01）**：修复前 30/30 全部 P2→中风险（高 0 / 中 30 / 低 0，实际 16 次额度）；把整图 weak-visual P2 改为 P3/待确认后，同一批缓存 0 额度回放为 **30/30 待确认、中 0**。50 条风险集仍 23/23、干净 0/29。没有这一步，不能把“干净 0/29”直接外推到真实广告。

## 权利与边界

- 图片均公开显示在品牌第一方页面；**官网可见不等于允许下载再分发或上传第三方图搜**。是否允许放入 SerpAPI / 其他外部服务，由使用方确认。
- 仅作封闭环境内部评估；不要放入 `customer/images/`，不要当客户素材，不要当已知侵权正例。
- 没有人工 bbox、授权状态、风险等级真值；`clean` 只是“未发现第三方权利问题”的人工判断，不是法律结论。
