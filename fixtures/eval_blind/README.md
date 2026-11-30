# 元素拆分盲测集

> 用途：验证 `app/pipeline/elements.py` 的元素拆分效果（类型 + bbox），不跑图搜、不跑风险分级。

## 文件

- `images/`：12 张可复现的合成种子图，由 `scripts/make_blind_eval.py` 生成。
- `manifest.jsonl`：每条一行，真值元素列表。
- `manifest.jsonl.bak`：重新生成时自动备份的上一版 manifest。
- `real/images/`：8 张 real-photo 合成图（真实照片素材 + 合成广告布局），由 `scripts/make_blind_real.py` 生成。
- `real_manifest.jsonl`：real-photo 集的真值；同样格式。
- `digitaling_public_ads/`：20 张数英公开项目页广告图（人物海报 / 电商海报 / 户外广告 / 静物 / 文字海报 + 1 张森林负例），2026-11-30 采集；`sources.json` 逐张记录来源、标题、尺寸与 SHA-256。**这是公开代理集，不是客户素材**；图片默认被 `.gitignore` 忽略。

## 生成 / 运行

```bash
make blind-set       # 重新生成 12 张合成种子图和 manifest（会备份旧 manifest）
make eval-blind      # 跑合成种子集，输出 eval_blind_report.md / .json
make blind-real      # 生成 8 张 real-photo 合成图与 real_manifest.jsonl
make eval-blind-real # 跑 real-photo 集，输出 eval_blind_real_report.md / .json
make digitaling-import      # 数英公开代理集：生成 manifest / 预标注 / 标注表
make eval-blind-digitaling  # 人工填完 elements 后跑代理集，输出 eval_blind_digitaling_report.*
```

real-photo 集使用的是仓库内真实照片素材（运动鞋、精华海报、人像、产品海报），
比纯色图形更接近真实素材，但**仍不是客户广告**；真实客户广告请放进
`real/images/`，按下面格式追加到 `real_manifest.jsonl`，`truth_source` 写 `human`。
客户图专用流程见 [customer/README.md](customer/README.md)。

## manifest 字段

```json
{
  "id": "blind_01_single_product",
  "path": "fixtures/eval_blind/images/blind_01_single_product.jpg",
  "source": "synthetic:lib_001+clean_ai",
  "license": "internal-demo",
  "truth_source": "generated",
  "clean": false,
  "elements": [
    {"kind": "product", "bbox": [0.18, 0.17, 0.49, 0.92], "label": "产品"},
    {"kind": "text", "bbox": [0.62, 0.29, 0.93, 0.37], "label": "NEW SERUM"},
    {"kind": "background", "bbox": [0.0, 0.0, 1.0, 1.0], "label": "背景"}
  ]
}
```

- `kind`：`product` / `background` / `person` / `logo` / `watermark` / `text` / `decoration` / `other`。
- `bbox`：归一化 `[x1, y1, x2, y2]`，0–1。
- `clean`：`true` 表示干净负例；盲测会统计它上面出现的非背景预测元素数量。
- `truth_source`：`generated`（脚本生成）或 `human`（人工标注真实图）。
- 真实合成广告：把图片放进 `images/`，按上面格式追加一行，`source` / `license` 写清来源，`truth_source` 写 `human`。

## 指标口径

- 同类型 + bbox IoU ≥ 0.3，一对一贪心匹配。
- 主指标是**前景召回/精确**，背景单独统计，避免全图背景把分数抬高。
- 当前是合成种子集，不代表真实客户广告；边界贴合质量需要真实图 + 多边形真值再测。

## 注意

- 重新运行 `make blind-set` 会覆盖 `manifest.jsonl`；手动追加真实图前先备份，或把真实条目放到单独的 manifest 文件并用 `python -m app.eval.blind --manifest <path>`。
- 种子图只使用仓库内已有素材（`lib_001.jpg`、`clean_ai.png`），全部 `internal-demo`，不要外传。
