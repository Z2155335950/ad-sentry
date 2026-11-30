# 公开广告代理图（非客户素材）

采集日期：2026-11-30。共 19 张 JPG，来源为美国国会图书馆“Free to Use and Reuse”的 [Poster Parade](https://www.loc.gov/free-to-use/poster-parade/) 与 [Advertising Food](https://www.loc.gov/free-to-use/advertising-food/) 专题。原专题说明涉及历史商业广告、海报、招牌及市场照片；逐图标题、专题链接、馆藏条目链接、预览图链接、尺寸与 SHA-256 见 `sources.json`。

**重要边界**：这些是公开历史档案的预览图，不是用户客户的真实投放广告，也不是已知侵权样本。每张宽度仅 268px，不能用它们证明现代客户广告的元素召回、细粒度边界、水印识别或公网反向图搜覆盖率。馆藏条目页在本次核查时出现安全验证，未逐条核实权利声明；专题的“可使用与再利用”也不等于对人物肖像、商标或广告代言的全面授权。仅建议封闭环境内做功能冒烟，勿作为商业广告发布或转传。

| 图片 | 画面类型 / 建议观察点 |
|---|---|
| public_01.jpg | 牛奶营养宣传画；人物、杯子、文字，公共宣传而非明确商业广告 |
| public_02.jpg | Jantzen 滑雪海报；双人、雪地、品牌文字 |
| public_03.jpg | Ferrari 面食海报；群像、法文文案 |
| public_04.jpg | Braniff 航空海报；人物、动物、城市、品牌 |
| public_05.jpg | Patin-bicyclette 商品海报；双人、运动姿态、商品字样 |
| public_06.jpg | Edison Vitascope 海报；观众、设备/放映文案 |
| public_07.jpg | TWA 纽约旅行海报；城市背景、品牌文字 |
| public_08.jpg | Chocolat Klaus 巧克力海报；人物、马、品牌 |
| public_09.jpg | Lloyd J. Harriss Pies 海报；人物、食品、品牌文字 |
| public_10.jpg | Yellowstone 公园服务宣传画；自然背景、文字，非商业广告 |
| public_11.jpg | 口腔卫生宣传画；人脸、文字，非明确商业广告 |
| public_12.jpg | Barnum & Bailey 马戏海报；多元素、密集文字 |
| public_13.jpg | Snider's Catsup 番茄酱海报；瓶身、品牌、文案 |
| public_14.jpg | 冰淇淋咖啡馆招牌实景照片；招牌、建筑 |
| public_15.jpg | Donut Hole 门店实景照片；异形建筑、店名、汽车 |
| public_16.jpg | Cheese Market 店面实景照片；招牌、橱窗、商品 |
| public_17.jpg | 1936 年杂货店室内真实照片；普通场景负例 |
| public_18.jpg | 1942 年农贸市场真实照片；多人、多摊位负例 |
| public_19.jpg | 市场摊位真实照片；普通人物与商品负例 |

建议先按 01–16 检查“元素是否被拆出、是否误把宣传或招牌当高风险”，17–19 检查普通市场场景的错误标记。它们是非广告场景对照，不代表已核准的版权/肖像/商标“干净”真值。**不要**直接把 `sources.json` 当作 `customer_manifest.jsonl` 或把预测当人工真值。真实客户盲测仍需客户/代理明确授权提供 10–20 张现代广告原图，并按 `fixtures/eval_blind/customer/README.md` 人工标注。若使用第三方图搜，先核查服务的数据处理约定，不要把未公开客户素材直接外发。
