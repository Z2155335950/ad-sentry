# 数英公开案例广告图：外部代理集（20 张，非客户素材）

采集于 2026-11-30。`images/` 的 20 张图来自数英网（digitaling.com）公开项目页正文，
按画面内容挑选，覆盖人物海报、电商产品海报、户外广告、产品静物和文字海报；本组没有干净负例（原候选 `digitaling_09` 实为人物剧照，见下）。
逐张来源页、标题、原图 URL、尺寸与 SHA-256 见 `sources.json`。

> **边界**：这些是他人品牌的公开广告案例，不是客户授权的投放原图，也不是已知侵权样本；
> 仅用于封闭环境内的元素拆分功能评估，不提交仓库、不对外传播、不默认外发第三方图搜。
> 真值必须人工标注，`manifest.jsonl` 里 `elements` 目前全部为空。

| 文件 | 尺寸 | 画面类别 | 来源项目 |
|---|---|---|---|
| `digitaling_01.jpg` | 2000×2667 | 品牌 campaign 海报（人物 + 标题） | [迪桑特雪季新故事：追雪山的人](https://www.digitaling.com/projects/383053.html) |
| `digitaling_02.jpg` | 2000×2667 | 品牌 campaign 海报（人物 + 标题） | [迪桑特雪季新故事：追雪山的人](https://www.digitaling.com/projects/383053.html) |
| `digitaling_03.jpg` | 2000×2667 | 品牌 campaign 海报（双人物） | [迪桑特雪季新故事：追雪山的人](https://www.digitaling.com/projects/383053.html) |
| `digitaling_04.jpg` | 1500×2000 | 品牌 campaign 海报（人物 + 山景） | [迪桑特雪季新故事：追雪山的人](https://www.digitaling.com/projects/383053.html) |
| `digitaling_05.png` | 1135×2385 | 宠物电商 campaign（产品网格 + 文字） | [金典公益：一张猫咪证件照， 帮小流浪真正落户](https://www.digitaling.com/projects/379294.html) |
| `digitaling_06.png` | 1132×2388 | 宠物电商 campaign（产品 + 文字） | [金典公益：一张猫咪证件照， 帮小流浪真正落户](https://www.digitaling.com/projects/379294.html) |
| `digitaling_07.png` | 1118×2321 | 宠物电商 campaign（主视觉 + 二维码） | [金典公益：一张猫咪证件照， 帮小流浪真正落户](https://www.digitaling.com/projects/379294.html) |
| `digitaling_08.png` | 1080×1920 | 奢侈品产品静物（产品 + 品牌） | [LV，为老广拍了一支小片](https://www.digitaling.com/projects/382997.html) |
| `digitaling_09.png` | 1080×1920 | 品牌片剧照（森林 + 人物 + 文字「大把时间」） | [LV，为老广拍了一支小片](https://www.digitaling.com/projects/382997.html) |
| `digitaling_10.jpg` | 1080×1600 | 卫浴电商海报（产品 + 长文案 + logo） | [京东重阳节：家，会为爱改变2次](https://www.digitaling.com/projects/380680.html) |
| `digitaling_11.jpg` | 1080×1600 | 卫浴电商海报（产品 + 长文案 + logo） | [京东重阳节：家，会为爱改变2次](https://www.digitaling.com/projects/380680.html) |
| `digitaling_12.jpg` | 1080×1600 | 卫浴电商海报（产品 + 长文案 + logo） | [京东重阳节：家，会为爱改变2次](https://www.digitaling.com/projects/380680.html) |
| `digitaling_13.jpg` | 1080×1600 | 卫浴电商海报（产品 + 长文案 + logo） | [京东重阳节：家，会为爱改变2次](https://www.digitaling.com/projects/380680.html) |
| `digitaling_14.jpg` | 1080×1600 | 卫浴电商海报（人物 + 产品 + 文案） | [京东重阳节：家，会为爱改变2次](https://www.digitaling.com/projects/380680.html) |
| `digitaling_15.jpg` | 1400×1050 | 户外广告实拍（地铁扶梯，产品 + 文案） | [CeraVe香港户外广告，靠讲废话出圈了](https://www.digitaling.com/projects/381128.html) |
| `digitaling_16.jpg` | 1206×1217 | 户外广告实拍（公交候车亭） | [CeraVe香港户外广告，靠讲废话出圈了](https://www.digitaling.com/projects/381128.html) |
| `digitaling_17.png` | 1400×929 | 户外广告实拍（埃菲尔铁塔移动广告车） | [巴黎时装周，名创优品YOYO为中国设计举个例子](https://www.digitaling.com/projects/381247.html) |
| `digitaling_18.png` | 1334×886 | 品牌活动现场（人物 + 玩偶产品） | [巴黎时装周，名创优品YOYO为中国设计举个例子](https://www.digitaling.com/projects/381247.html) |
| `digitaling_19.png` | 1400×789 | 品牌广告剧照（人物，无大标题） | [支付宝阿宝：一个会过日子的AI](https://www.digitaling.com/projects/382906.html) |
| `digitaling_20.jpeg` | 1400×788 | 文字海报（品牌文案 + 山景） | [Columbia×蒋奇明：计划不如现挂](https://www.digitaling.com/projects/379511.html) |

## 标注与评测

> 草稿文件：`manifest_draft.jsonl`（20 条，含 3 条截图排除）、`manifest_draft_scored.jsonl`
> （17 条可评分）与 `draft_annotation.md`，由 AI 目检起草，**必须人工复核**后才能当
> `manifest.jsonl` 使用。带框预览在 `data/draft_overlay/`（本地，不入库）。

1. 在 `manifest.jsonl` 每条 `elements` 里人工填 `{kind, bbox, label}`，每张至少一条 `background`；
   干净负例（`digitaling_09`）把 `clean` 设为 `true`。
2. 运行 `make eval-blind-digitaling`，等价于 `python -m app.eval.blind --manifest`
   `fixtures/eval_blind/digitaling_public_ads/manifest.jsonl --report-prefix eval_blind_digitaling_report`。

## 注意

- 图片与预标注、标注表默认被 `.gitignore` 忽略；`sources.json`、`manifest.jsonl`、本 README 可入库。
- 预标注只是 `split_frame` 的预测，不是真值，不能直接当 manifest 使用。
- 公开案例图不等于客户投放文件：分辨率、版式和内容都与现场客户图有差距，结果只能作代理观察。
