# 客户广告图盲测

> 目录默认被 `.gitignore` 忽略：客户素材可能含未公开品牌/人物/未授权内容，不要直接提交。

## 1. 放图

把 10–20 张客户广告图（JPG/PNG/WebP）放进：

```
fixtures/eval_blind/customer/images/
```

建议覆盖：单产品、双产品、产品+人物、logo、水印、文字、满版、干净负例。

> 从公开平台抓来的他人广告**不要**放这里：它们不是客户素材，应放
> `fixtures/eval_blind/digitaling_public_ads/` 这类代理集，不冒称客户图。

## 2. 导入 + 预标注

```bash
make customer-import
```

会生成：

- `fixtures/eval_blind/customer_manifest.jsonl`：每条图一行，`elements` **留空**，等人工填真值；
- `fixtures/eval_blind/customer_preannotation.json`：`split_frame` 的预测，只作起点，不是真值；
- `fixtures/eval_blind/customer_annotation.md`：逐图标注表。

## 3. 人工填真值

在 `customer_manifest.jsonl` 的 `elements` 里按下面格式填写：

```json
{"kind": "product", "bbox": [0.12, 0.18, 0.48, 0.92], "label": "产品主体"}
```

- `kind`：`product` / `background` / `person` / `logo` / `watermark` / `text` / `decoration` / `other`
- `bbox`：归一化 `[x1, y1, x2, y2]`，0–1
- 每张图至少有一条 `background`（`[0,0,1,1]`），前景元素按实际标注
- 干净负例把 `clean` 设为 `true`，`elements` 只保留背景或空

> 预标注只用来省时间；不要把 `customer_preannotation.json` 直接当 manifest 真值，
> 否则就是拿模型预测给自己打分。

## 4. 跑盲测

```bash
make eval-blind-customer
```

输出 `eval_blind_customer_report.md/json`。当前报告只统计前景召回/精确、分类型、
干净误报与延迟；边界贴合质量需要多边形真值再测。

## 5. 不想放仓库

`customer/images/`、`customer_manifest.jsonl`、`customer_preannotation.json`、
`customer_annotation.md` 默认都在 `.gitignore` 里；需要提交前先确认客户授权。
