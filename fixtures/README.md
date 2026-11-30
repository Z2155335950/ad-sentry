# 演示与测试素材

| 文件 | 来源 | 规格 | 用途 |
| --- | --- | --- | --- |
| `sample_image.png` | 合成：`scripts/make_fixture_image.py` | 640×360 PNG | Phase 0 验收：上传 → fixture 卡片 |
| `sample_15s.mp4` | 合成：`scripts/make_fixture_video.py`（Pillow 画面 + Windows SAPI 口播） | 15s、1280×720、H.264/AAC、3 个分镜、中英文画面文字、英文口播 | Phase 1 验收：分镜 / 关键帧 / OCR / ASR |
| `clean_ai.png` | 用户提供；豆包 AI 生成 | 384×384 PNG，右下角含水印「豆包AI生成」 | 干净 AI 人像负例（P0/P1 误报=0 的评测样本）；OCR 可读出水印，后续可作为 AI 标注义务线索 |
| `risk_ad_10s.mp4` | 合成：`scripts/make_p2_fixtures.py`（Pillow 画面 + numpy 合成旋律） | 10s、960×540、H.264/AAC、3 个分镜 | Phase 2 验收：植入「图库照片 / 合成人像 / 示例曲目」，命中版权图像 P0、公众人物 P1、BGM P2 |
| `composite_ad.jpg` | 合成：`scripts/make_composite_fixture.py`（本地图库海报 + 背景 + 水印文字） | 960×640 JPEG | 元素拆分演示：产品主体命中本地图库 `lib_001`，背景 / 水印元素分别检索；用于 `local-demo` 与人工框选演示 |

## Mock fixture（`fixtures/cache/`）

Phase 2 的外部工具默认走 mock，按**素材 sha256 + 分镜/窗口序号**键控（避免抽帧编码差异
导致内容哈希漂移），由 `scripts/make_p2_fixtures.py` 生成并提交：

| 文件 | 工具 | 内容 |
| --- | --- | --- |
| `image_search.json` | Google Vision WEB_DETECTION | 分镜 0：图库 full match + 博客 visually similar |
| `celebrity.json` | AWS Rekognition | 分镜 1：示例公众人物（合成人像，不指向真人） |
| `music.json` | ACRCloud | 窗口 0：示例曲目；窗口 1–2：无匹配 |
| `logo.json` | Google Vision LOGO_DETECTION + CLIP | `sample_15s.mp4` 分镜 1：NIKE 文字（Vision + CLIP 两路 mock，OCR 为真实命中） |

Phase 3 的 `logo.json` 由 `scripts/make_p3_fixtures.py` 生成（`make p3` 会自动补齐）。
商标词表与政策条款是静态数据，位于 `data/watchlists/`，不按素材键控。

## 证据快照（`fixtures/evidence/`）

演示 / mock 链路里的 `ref_url` 不指向不可达的示例域名，而是指向应用自托管的本地快照
`/evidence/...`。快照页显式标注「演示数据」，只用于展示「证据可点开」的交互，
不代表真实匹配，也不指向任何真实作品。

新增演示证据时：把快照页放进 `fixtures/evidence/`，URL 写成 `/evidence/<page>.html`。
`tests/test_demo_evidence.py` 会校验所有 fixture URL 要么是存在的本地快照，要么在
真实官方来源允许列表里。

## fixture 评测集（`fixtures/eval/`）

`fixtures/eval.jsonl` 共 20 条（6 条植入 + 14 条干净），由 `scripts/make_eval_set.py`
生成。`eval_*.png` 是植入图片，`clean_*.png` 是干净负例；植入图片的工具结果来自
`fixtures/cache/{image_search,logo,celebrity}.json` 的 mock 或真实 OCR（商标词），
只用于 `make eval` 的 fixture replay，不代表真实 API 能力。真实能力看 `make eval-live`
与 `fixtures/eval/live_manifest.jsonl`。

## live 评测素材（`fixtures/eval/live/`）

由 `scripts/make_live_eval_set.py` 生成的合成文字卡（NIKE 文案、AI 标注）和
`lib_001.jpg` 的 1/2 缩放副本（`live_lib_resized.jpg`），只用于 `make eval-live`，
不参与任何 mock 缓存。真实图库图、公众人物照和 BGM 片段涉及版权，脚本不生成也不下载；
需要时按 `fixtures/eval/live_manifest.jsonl` 的字段手动追加，并填写
`source` / `license` / `truth_source`。

## 授权书样本（`fixtures/licenses/`）

三份**合成**授权书（PDF，含中文字体子集），由 `scripts/make_p4_fixtures.py` 生成，
不对应任何真实授权关系：

| 文件 | 覆盖场景 | 关键字段 |
| --- | --- | --- |
| `license_expired.pdf` | 授权已过期 | 到期 2025-06-30；地域 美国、欧盟；媒介 TikTok、Meta |
| `license_sea_excluded.pdf` | 地域不含东南亚 | 到期 2027-12-31；地域 美国、欧盟、英国 |
| `license_valid.pdf` | 授权有效 | 到期 2027-12-31；地域 东南亚、美国 |

`make p4` 会上传三份文件、登记 TikTok / SEA 投放上下文、挂接素材，断言状态分别为
`expired` / `out_of_territory` / `effective`。

凭证齐全后用 `TOOLS_MODE=auto` 切换真实调用；mock 文件缺失时工具返回空，不编造信号。

## 本地 pHash 图库（`fixtures/library/`）

`lib_001.jpg` 是默认的本地演示图库条目；`index.json` 保存 `phash / source_url /
title / license / domain_kind`。`IMAGE_SEARCH_PROVIDER=local_library` 时只在这个索引里
做相似图匹配，**不是全网反查**。

新增图片：

1. 把原图放进 `fixtures/library/images/`；
2. 在 `fixtures/library/index.json` 加一条：`id`、`path`、`title`、`source_url`（真实来源页
   或本地 `/evidence/...` 快照）、`license`、`domain_kind`（`stock` 才会出 P0）；
3. 运行 `python scripts/make_local_library.py` 重算 `phash`。

没有来源页/许可的图请把 `domain_kind` 写成 `unknown`，按规则最高 P1，不要冒充图库来源。

## 用户提供的演示素材（Phase 8）

| 文件 | 用途 | 说明 |
| --- | --- | --- |
| `media/v1.jpg` | 干净占位素材（`recheck_pass` 场景） | AURA 海报，仅作占位，不对外声称品牌归属；离线链路零信号 |
| `media/v2.jpg` / `v3.jpg` | 备选占位图 | 同一组海报的变体，当前未接入场景 |
| `library/images/lib_001.jpg` | 本地 pHash 图库演示素材（`make local-demo`） | 作为图库条目被 `fixtures/library/index.json` 引用；上传后命中 P0 |
| `library/images/干扰1.png` | AI 球鞋风险样例（`clean_ai` 场景） | 带「豆包AI生成」水印；OCR 真实触发 P3 AI 标注义务；Nike logo 为 **单路 mock**（`fixtures/cache/logo.json` 已标注），按规则最高 P2 |

这些图片用于路演演示占位；其中 Nike 标识的 Vision 命中是演示数据，不是真实 API 结果。

## 演示回放（Phase 7）

`fixtures/demo/scenarios.json` 保存五个路演场景的完整结果（findings / 证据 / Campaign /
授权记录）：风险视频全链路、授权到期、替换后复检、干净 AI 人像、历史批量巡检。
`/demo/replay/{id}` 按素材 sha256 幂等写入，不调用外部工具。

`fixtures/cache/<tool>/<sha256>.json` 是 `DEMO_MODE=true` 的按素材缓存
（`image_search` / `celebrity` / `music` / `logo`），由 `scripts/make_demo_cache.py`
从 flat mock 生成；演示缓存缺失时才回落 `TOOLS_MODE`。新增演示素材后需重跑该脚本。

## 未入库素材

`hero.mp4`（用户提供，13.1s 竖版视频，540×960，HEVC/AAC）画面为真实普通人的自拍
（非广告素材），音轨为一句中文，OCR 未识别到品牌文字。含真实个人面部，按用户决定
**仅本地使用**，已在 `.gitignore` 中排除；仅作为本地「普通人像零误报」负例。
