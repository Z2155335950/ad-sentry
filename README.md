<img src="docs/banner.png" alt="素材哨兵 AdSentry：素材上线前，先过一遍证据" width="100%">

<h1 align="center">素材哨兵 AdSentry</h1>

<p align="center"><b>把广告素材丢进飞书，60 秒内拿回一张「上线前风险提示」卡片。</b></p>

<p align="center">
  <img alt="Python 3.11+" src="https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white">
  <img alt="FastAPI" src="https://img.shields.io/badge/FastAPI-Web-009688?logo=fastapi&logoColor=white">
  <img alt="飞书机器人" src="https://img.shields.io/badge/%E9%A3%9E%E4%B9%A6-%E9%95%BF%E8%BF%9E%E6%8E%A5-00B578">
  <img alt="默认 mock" src="https://img.shields.io/badge/%E9%BB%98%E8%AE%A4-mock%20%E5%8F%AF%E7%A6%BB%E7%BA%BF%E8%BF%90%E8%A1%8C-0F5C46">
  <img alt="证据链" src="https://img.shields.io/badge/%E8%AF%81%E6%8D%AE-%E5%8F%AF%E7%82%B9%E5%BC%80-B25A0A">
</p>

<p align="center">
  <a href="#一分钟看懂">一分钟看懂</a> ·
  <a href="#怎么用">怎么用</a> ·
  <a href="#主要能力">主要能力</a> ·
  <a href="#技术栈">技术栈</a> ·
  <a href="#快速开始">快速开始</a> ·
  <a href="#接入飞书机器人">接入飞书</a> ·
  <a href="#已知限制">已知限制</a>
</p>

> **重要**：这是一个可运行的原型，不是法律意见。它只给出**风险信号和技术证据**，不做「是否侵权」的判定；所有 P0/P1 结论都必须带上可点开的参照物（原图页面、政策条款、授权文件），最终由人工确认。

---

## 一分钟看懂

```
一张图 / 一段视频
        │
        ▼
抽帧 · 语音转写 · OCR           ← 媒体理解
        │
        ▼
版权图 · 名人 · BGM · 商标 · 政策  ← 五类工具并行取证
        │
        ▼
授权台账校准                     ← 过期 / 超范围 → 风险升级
        │
        ▼
P0–P3 分级卡片 + 可点开的证据链
```

**给谁用**：出海投放的设计师、投放同学，以及要审核素材的法务。
**怎么用**：素材发进飞书群，机器人回卡片；点「查看证据链」进网页复核。
**为什么要它**：人工排查查不全、说不清；这条流水线每次结论都可复现、可对账。

## 怎么用

1. **发给机器人**：在飞书群里发一张图或一段视频（也可以直接用 Web 页面上传）
2. **收到回执**：机器人回复「已接收，预计 15 秒内返回风险卡片」
3. **拿到卡片**：按 P0（高）到 P3（提示）分级列出信号，每条附证据
4. **进复核页**：点「查看证据链」打开网页，看关键帧、原文、匹配来源，做人工确认
5. **人工定级**：元素页「人工复核」把系统标出的待确认项逐条标「已核实 / 不适用」，再选高风险 / 中风险 / 低风险 / 待确认并留下审核人与备注；批次页按「待人工复核 / 已人工定级」筛选，顶部队列会随处理进度逐张出现，勾选「保存后进入下一张」可连续审核，CSV 带复核记录

## 主要能力

| 能力 | 说明 |
| --- | --- |
| 图片 / 视频分析 | 视频自动抽帧、切片、语音转写，逐帧过检测 |
| 批量上传与批量 CSV | 一次多选（默认最多 100 个文件），批次页逐条显示素材缩略图、进度与汇总结论计数（高/中/待确认/低/未检查），按结论筛选、失败重试，导出批量 CSV；顶部「待复核队列」完成一张出现一张，按完成时间倒序，新完成的素材高亮「刚完成 · 可复核」，可连续审核；worker 默认 4 并发 + OCR 引擎池（4 槽），30 张真实留出集 87.6s、53 张 162.3s（目标 ≤180s） |
| 元素拆分与逐元素反查 | 把合成广告拆成产品主体、背景、人物、logo、水印、装饰元素；产品/人物/装饰自动贴合轮廓并输出透明抠图，每个元素单独反查来源，并按图搜、关联 Finding、水印与授权多链路给出高/中/低风险；元素列表可按类型/等级筛选，卡片逐张展开/收起，右侧列表独立滚动；支持人工框选、画笔蒙版新增与「画笔修边」（预填现有轮廓，涂抹/擦除后更新同一元素的 bbox、透明抠图与来源检索）、合并、拆分与坐标修正 |
| 调度决策日志 | 元素检索前跑一遍规则版 planner：识别图搜是离线、样例回放还是按次计费，结合整图反查等级和最近一小时额度，决定这张素材最多自动补搜几个元素；整图已命中图库同图时跳过自动付费补搜，后台仍做本地 ORB 归属。计划落库，元素页「调度决策」逐条列出决策理由；人工补搜不受限制 |
| 汇总结论 | 元素证据按来源去重后给素材级结论（高/中/待确认/低 + 未检查），飞书卡片、元素页顶部、批次页与 CSV 口径一致；关键权利没查时结论至少「待确认」，不把“没查完”报成低风险；主要依据逐条展示，每条带权利/等级和可点来源域名，无 URL 的如实标本地证据 |
| 人工复核与定级 | 「待确认」不是死胡同：元素页「人工复核」把待核实项转成确认清单，逐项标已核实/不适用，再给高风险/中风险/低风险/待确认；审核规则强制签名、降级写备注；批次页新增「待人工复核 / 已人工定级」筛选与计数，CSV 带复核人、复核时间与备注 |
| 版权图像 | 默认本地 pHash 演示图库命中；可切 Google Vision 反向图搜，附来源页面 |
| 元信息线索 | 本机读取 EXIF / XMP / PNG 文本中的相机型号、软件、作者、版权与图库声明、GPS 提示；命中图库/版权或 AI 线索时生成 P2 中风险信号，复核页、元素页与 CSV 均展示，不上传外部服务 |
| 人脸提示 | 默认本地 OpenCV 检测：出现人脸即 P2，并做肤色/双眼/贴边二次验证，过滤水花/纹理误报；提示确认肖像授权 / AI 标注；不识别身份、不外传人脸 |
| 背景音乐 | 音频指纹识别曲目，提示核对 BGM 授权 |
| 商标与 logo | 视觉、向量、文字三路投票，减少误报 |
| 平台政策 | 检索 TikTok / Meta 条款原文，提示需要标注或整改的点 |
| 授权台账 | 上传授权书自动识别有效期、地域、媒介，过期或超范围自动升级风险 |
| 双层复核 | 置信度中等的结论会自动放大裁剪后复查一次 |

## 技术栈

| 层 | 用了什么 |
| --- | --- |
| 语言 / 运行时 | Python 3.11+ |
| Web 后端 | FastAPI、Uvicorn、Jinja2 服务端渲染 |
| 数据 | SQLModel + SQLite（WAL）+ Pydantic Settings |
| 前端 | 服务端渲染 HTML + 原生 CSS/JS，无前端框架 |
| 音视频 | FFmpeg、OpenCV、PySceneDetect（分镜）、Pillow |
| 语音转写 | faster-whisper（本地 CPU 推理） |
| OCR | PaddleOCR / RapidOCR（ONNX，同一套 PP-OCR 模型） |
| 检索与匹配 | rank-bm25（政策条款检索）、rapidfuzz（商标模糊匹配）、imagehash（pHash 去重） |
| 文档解析 | PyMuPDF（授权书 PDF 文本层） |
| 视觉与音频模型 | 本地 OpenCV 人脸检测 + imagehash 图库（默认）、Google Cloud Vision（图搜 / logo，可选）、AWS Rekognition（名人库，可选）、ACRCloud（BGM 指纹）、open_clip（logo 向量，可选）、千问 VL（元素语义提案，可选）、FastSAM-s ONNX（元素实例提案，可选） |
| LLM | Anthropic Claude（可选，仅用于授权书字段补全） |
| 机器人 | lark-oapi（飞书长连接 WebSocket） |
| 工程 | pytest、ruff、Docker / Docker Compose、Make |

外部 AI 服务都是**可替换、可 mock** 的：默认 `IMAGE_SEARCH_PROVIDER=local_library` 离线跑本地 pHash 图库；需要联网时改 `auto`（有 `SERPAPI_API_KEY` 走 SerpAPI 实时）或 `serpapi`，并把 `SERPAPI_CACHE_ONLY=false`。默认 `SERPAPI_CACHE_ONLY=true` 只回放录制样例、不耗额度；`mock` 仍用于 fixture replay。

## 快速开始

需要 Python 3.11+。

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -e ".[dev]"
.venv/Scripts/python -m pip install -e ".[feishu]"   # 可选：接飞书机器人
```

生成演示素材（一次性）：

```bash
python scripts/make_fixture_image.py
python scripts/make_fixture_video.py
python scripts/make_p2_fixtures.py
```

启动服务：

```bash
python -m uvicorn app.main:app --reload --port 8000
```

演示回放需要 `DEMO_MODE=true`：

```bash
make demo-real   # 真实检测服务：/demo/replay30 放 30 张走完整链路（离线、不耗额度）
make demo-feishu # 同上 + 飞书机器人长连接：群里发图，任务完成后回风险卡片
make demo-run    # 只回放预置场景：/demo、/demo/holdout
```

飞书端演示：机器人已在测试群、`.env` 里 `FEISHU_ENABLED=true`，且 `PUBLIC_BASE_URL` 与服务端口一致（默认 `http://127.0.0.1:8000`）；运行 `make demo-feishu` 后往群里发一张图，机器人回「已接收」，任务完成后推风险卡片——「查看证据链」进复核页（可确认/驳回），「进网站复核」直达元素页（补搜、框选、人工定级）。用手机看演示时，把 `PUBLIC_BASE_URL` 改成局域网地址（如 `http://192.168.31.113:8000`），并让 uvicorn 绑 `0.0.0.0`，否则手机打不开卡片链接。

### 联网演示 profile（可选，显式开启）

默认启动是离线的（`local_library` + `SERPAPI_CACHE_ONLY=true`）。现场要演示真实反查时用 `.env.demo`：

```bash
make demo-live-check   # 只读 .env.demo/.env，不发网络请求
make demo-live         # 预检通过后启动；Ctrl-C 停止
```

`.env.demo` 显式设置 `TOOLS_MODE=live`、`IMAGE_SEARCH_PROVIDER=serpapi`、`SERPAPI_CACHE_ONLY=false`、`ELEMENT_SEARCH_STRATEGY=manual`；密钥仍从 `.env` 读取，`.env.demo` 不含密钥。省额度模式每张未录制图默认只花 **1 次** SerpAPI 调用（整图反查），元素补搜由人在页面按建议/勾选确认，预计次数会先提示；`SERPAPI_EXACT_PASS` 默认 off，需要更强证据再改 `whole`（每图 +1）。演示结束回到 `make run` 即恢复离线。

打开 <http://127.0.0.1:8000/>，上传 `fixtures/media/risk_ad_10s.mp4`，就能看到 P0/P1/P2 三类信号。

### 一键验收（离线）

```bash
make acceptance
# 等价于：.venv/Scripts/python scripts/acceptance_check.py --images 3
```

脚本用 `fixtures/eval_blind/holdout_public_ads/images/` 的真实公开品牌图，在临时数据库上跑单张与批量全流程：上传 → 抽取 → 元素 → 人工复核 → CSV → 批量 → 批量 CSV，并检查首页、演示页、`/demo/holdout` 回放页与 `/demo/replay30` 真实检测入口。全程离线、不调用外部服务、不消耗额度；逐项打印 PASS/FAIL。

浏览器手动验收路径：`/` 单张上传 → 结果卡片 → 元素拆分 → 人工复核 → 导出 CSV；`/batch` 批量上传 → 批次待复核队列 → 导出批量 CSV；`/demo` 预置回放；`/demo/holdout` 是 30 张留出集的批量回放，可按等级筛选、搜索品牌、逐张展开依据。

自己录演示视频时用 `make demo-real` 启动，打开 `/demo/replay30`，把 33 张图一次拖入 →「开始批量检测」；完成后批次页每行「元素 N ↗」进元素卡。这个 profile 是真实 OCR/元素拆分 + 本地图库 + 缓存回放，不联网、不耗额度；只设 `DEMO_MODE` 的启动会沿用 `.env`（可能是 mock 或联网 VLM）。素材包用 `make demo-pack` 生成到 `data/deliverables/adsentry_demo_33.zip`（30 张留出集 + 3 张真实高风险素材（Alamy 图库预览 + Pexels 实拍，登记在本地图库）+ 清单 + 录屏说明；`data/` 不入库）。

想先看效果、不想跑流水线的话，用 `make demo` 离线回放五个预置场景。

想验证本地平替链路（不需要任何外部 API），用 `make local-demo`：上传 `lib_001.jpg` 命中本地图库 P0，上传 `clean_ai.png` 得到人脸 P2 提示。

想验证元素拆分与逐元素反查，先运行 `python scripts/make_composite_fixture.py` 生成 `fixtures/media/composite_ad.jpg`，上传后打开结果页的「元素拆分」：产品主体会命中本地图库，背景 / 水印 / 文字分别检索，页面顶部给出高/中/低/待确认汇总，元素卡片展示多链路依据，可导出 CSV。

批量场景：打开 <http://127.0.0.1:8000/batch> 一次选择多张图，上传后进入批次页看逐条进度、按等级筛选、失败重试并导出批量 CSV。压测用 `make batch-check`（临时服务 + 独立库）：50 张总时长目标 ≤180s；历史 2 并发小图压测 **135.86s**（p50 4.98s / p90 7.5s），默认 4 worker + 4 槽 OCR 池后，真实 30 张留出集 **87.6s**、53 张 **162.3s**（均 0 失败）。

想试千问 VL 元素提案但不想每次都调 API：把 `DASHSCOPE_API_KEY` 写进 `.env`，运行 `python scripts/record_qwen_vl_sample.py <图片> --live` 录制一次（按 token 计费），之后设 `ELEMENT_VLM_MODE=supplement` 即只回放该样例；默认 `ELEMENT_VLM_CACHE_ONLY=true`，未录制的图片直接降级为启发式拆分，不联网、不耗 token。如果用的是百炼专属工作空间端点，把 `ELEMENT_VLM_BASE_URL` 设为 `https://<workspace>.cn-beijing.maas.aliyuncs.com/compatible-mode/v1`（`/api/v1` 是原生接口，本项目不用），模型名填 `/models` 返回的视觉模型（实测为 `qwen3-vl-plus`）。千问 VL 是云端 API，**不需要下载模型文件**，与 CLIP / BiRefNet 的可选下载不同。

没有外部凭证时，可以先跑 `make eval-live-offline` 验证本地图库、本地人脸、OCR、商标词与政策链路；有凭证后再跑 `make eval-live` 验证真实外部工具。

想验证真实图搜但不消耗额度：把 `SERPAPI_API_KEY` 写进 `.env`，运行 `python scripts/record_serpapi_sample.py fixtures/eval_blind/digitaling_public_ads/images/digitaling_01.jpg --live` 录制一次（1 次额度），之后设 `IMAGE_SEARCH_PROVIDER=serpapi` 即只回放该样例；`--check` 可查剩余额度。公开图批量盲测用 `python scripts/eval_serpapi_blind.py --record`（默认 china_public_ads 15 张，每张 1 次额度），报告写 `serpapi_blind_report.md`。

想单独验证元素拆分的边界/粒度，运行 `make eval-blind`：生成 12 条合成广告种子集，输出前景召回/精确与延迟报告 `eval_blind_report.md`。`make eval-blind-real` 会再跑 8 条 real-photo 合成图（运动鞋/精华/人像/海报），输出 `eval_blind_real_report.md`。这两组都不是客户广告；真实广告按 [fixtures/eval_blind/README.md](fixtures/eval_blind/README.md) 的格式追加 manifest 后重跑。

客户广告图的流程：把 10–20 张图放进 `fixtures/eval_blind/customer/images/` → `make customer-import` 生成预标注和 manifest → 人工确认 `customer_manifest.jsonl` 里的 `elements` → `make eval-blind-customer`。客户素材默认被 `.gitignore` 忽略。公开平台抓来的他人广告不放这里：它们在 `fixtures/eval_blind/digitaling_public_ads/` 作代理集，人工标注后运行 `make eval-blind-digitaling`。

功能与批量验证优先用 `fixtures/eval_blind/holdout_public_ads/images/` 的 30 张公开品牌广告图（图片本身不入库）：它们未参与调参，能暴露真实 OCR/拆分/耗时问题；临时合成图只用单测或故障复现。2026-12-02 用这 30 张跑独立批次：首条 39.0s、整批 239.7s、单张 p50 11.2s / p90 27.8s，说明流式队列能提前约 200s 开始审核，但 50 张 ≤180s 的目标在真实图上仍未达标。

## 接入飞书机器人

飞书侧需要一次性配置（缺一项都收不到消息）：

1. 权限：`im:resource`、`im:message`、`im:message:send_as_bot`
2. 事件订阅方式选「长连接」，订阅 `im.message.receive_v1`
3. 开启机器人能力，创建版本并发布
4. 把机器人拉进测试群

本地 `.env` 里填好 `FEISHU_APP_ID` / `FEISHU_APP_SECRET`，并把 `FEISHU_ENABLED=true`。

长连接模式**不需要公网地址**；如果改用公网回调（`FEISHU_LONG_CONNECTION=false`），则需要 ngrok 之类的隧道。

## 配置

所有配置项见 [.env.example](.env.example)，复制成 `.env` 后按需填写。密钥只放 `.env`，不会进仓库。

几个关键开关：

| 变量 | 作用 |
| --- | --- |
| `TOOLS_MODE` | `mock`（默认，离线可跑）/ `auto`（有凭证就走真实接口）/ `live` / `off` |
| `DEMO_MODE` | 打开后工具优先读演示缓存，适合现场演示 |
| `ASR_MODEL_SIZE` | 语音识别模型大小，默认 `small`，首次运行会下载 |
| `BUDGET_PER_ASSET_USD` | 单素材外部调用预算上限，默认 0.25 美元 |

## 部署

```bash
docker compose up --build
```

app 与 worker 拆成两个容器，共用 `./data` 目录。目前只支持单机 SQLite。

## 已知限制

- **元素拆分是启发式组合，不是语义分割模型**：多 seed GrabCut（人脸/logo 作种子）分前景/背景，前景连通域拆成多个独立元素，GrabCut 失败时分水岭兜底；OCR 认水印/文字，OCR 品牌行经 `pipeline/logo_text.py` 合并成品牌锁定区（内置常见品牌词表，可用 `LOGO_BRAND_LEXICON` 扩展；17 条代理集 logo 召回 70%，2026-12-03），纯图形 logo 仍会漏；人物在 Haar 人脸/全身之外用 OpenCV HOG 行人提案补漏（`ELEMENT_PERSON_HOG`，2026-12-03 起默认关闭；17 条集 person 命中 5→9/15，但每图约 0.5 个误检，车图前轮会被误判成行人）；产品/人物/装饰有自动边界与软边透明抠图，logo/文字目前多为矩形。复杂合成图仍会漏拆或框偏，页面提供人工框选、合并、拆分与坐标修正。可选 CLIP 视觉复核：`make fetch-logo-clip` 下载 89MB int8 模型（不进仓库）后设 `LOGO_CLIP_MODE=candidates`，对边缘带强梯度候选做零样本 logo 分类（17 条集 logo 43%→48%、p50 +约 0.1s，默认 `off`）；同一模型还可做类型纠正，设 `ELEMENT_CLIP_KIND_MODE=candidates` 把产品/装饰/其他组件重新归类（17 条集整体 54%/47%→56%/49%，默认 `off`）。可选高质量抠图：`make fetch-matter` 下载 224MB BiRefNet 模型（不进仓库）后设 `ELEMENT_MATTER_MODE=cutout`（只优化软边、bbox 不变）或 `split`（整图前景替换）；17 条代理集实测 bbox 指标不提升、p50 +5s 左右，默认 `off`。可选 FastSAM-s 实例提案：`make fetch-fastsam` 下载 47MB ONNX 模型（AGPL-3.0 权重，仅比赛演示/研究用）后设 `ELEMENT_FASTSAM_MODE=refine|supplement`，吸收「先提案、后分类」——FastSAM 只给类别无关实例框（单图约 0.3–0.75s），类型交给现有 CLIP；17 条代理集实测（VLM supplement 基线 64.1%/46.8% 之上）：supplement **66.0%/43.0%**、refine 66.0%/42.8%，召回 +2 但精确 −4，故默认 `off`，开启后用于实例 mask、人工框选贴边（box prompt）与样例演示。2026-12-03 文字块合并与水印重分类：竖排文案列按高度/纵向重叠/横向间距合并，`@账号` 与域名归水印；17 条代理集整体 66.0%/48.6%→**73.8%/54.7%**、水印 4/4、p50 5.26→4.81s。竖排合并可能把本应分开的文案并块，真实客户图需抽查。2026-12-03 产品/人物误报抑制：HOG 重复框、无支撑身体块、VLM 小产品/背景框、大产品包人、小产品叠 logo 只做减法；整体 73.8%/54.7%→**72.8%/59.1%**、F1 62.8%→65.1%，产品精确 60%、人物精确 69%。
- **人脸二次验证（默认开）**：Haar 没有置信度，水花、纹理、边缘图案会误报。检测后加肤色占比 / 双眼 / 贴边验证，未通过的框不生成人物元素，也不出肖像权信号（`CELEBRITY_FACE_VERIFY`，`CELEBRITY_FACE_MIN_SKIN` 默认 0.02，`CELEBRITY_FACE_MIN_EYES` 默认 2）。30 张留出集实测 52→42 个框，HONOR 水花图的假人脸被过滤；代价是强调色/黑白人像可能漏检，可调低阈值或关闭验证。后续可换 YuNet/DNN 人脸模型提升召回。
- **产品主体最小面积**：前景 mask 面积低于 `ELEMENT_PRODUCT_MIN_AREA`（默认 0.01）时不输出产品主体，改标「未识别前景」；元素页没有产品元素时会提示人工框选。水花/透明图仍可能给出过大的产品框，语义分割/目标检测是后续方案。
- **元素风险按权利类型给出，汇总层给最终结论**：每个元素逐项列肖像权、著作权、商标权、广告合规、外观设计、字体，每项标高/中/待确认/低或「未检查」；元素类型只决定该查哪些权利。素材级结论由 `pipeline/asset_risk.py` 计算：同一来源 URL 只算一次，元素再多也不放大；关键权利（整图反查、人脸检测、OCR 词表）没运行时结论至少「待确认」，`TOOLS_MODE=mock` / `DEMO_MODE=true` 属于 fixture 回放，不计为已检查。没有 bbox 的资产级 Finding 不再广播到每个元素。
- **肖像权按人脸定级**：任何人脸固定 P2，识别出具体公众人物升级 P1；人脸框落在哪个元素里，哪个元素就有肖像链，不要求先拆成「人物」。人物元素保留，用于承载服装造型著作权与人物授权台账。
- **广告合规是离线词表提示，不是侵权判定**：绝对化用语、医疗功效、平台禁词按 OCR 行匹配，命中词带 bbox 挂到文字元素（hard→P2、soft→P3），可用 `CLAIMS_LEXICON` 追加 JSON；字体与文案著作权不做自动判定。
- **装饰元素切分但不单独检索**：保留装饰框与整图 ORB 归属，不逐项花额度补搜，状态如实写「未单独检索」；整图归属命中图库/同图时照常升级。
- **批次是逐张出结果，但不缩短整批总时长**：每个 job 完成即落汇总结论，批次页 700ms 轮询逐张显示，顶部「待复核队列」按完成时间倒序；OCR 已改为引擎池并发（默认 4 槽 × 2 线程，10 核机器约串行 2 倍），结果不再被单把全局锁排成一列，第一张可审时间仍在 10s 级。未上 SSE/WebSocket；`ready_for_review` 字段可供其他客户端直接使用。
- **人工定级是本地单用户闭环，不是审批系统**：元素页 `#review` 让审核员逐项确认并落一条 `AssetReview`（定级/审核人/备注/清单状态），批次页与 CSV 读同一条记录；没有登录、角色与多级审批，审核人字段靠填写，适合赛题演示与小组内辅助，不替代飞书审批流。仍有待确认项却选「低风险」、或人工定级低于系统结论时，后端强制要求写备注。
- **认不出的品牌元素如实标注**：纯图形 logo、词表外品牌不会被静默当低风险；logo 元素没有对应商标证据时标「未识别出品牌」，汇总结论至少「待确认」。
- **元素风险规则是启发式**：高/中相似度阈值、域名权重和授权升级规则需要按 10–20 张外部图做盲测校准；高/中强制要求可点来源 URL，没有来源的图库水印只标“待确认”。外观设计/字体暂无自动检测能力，界面明确标为能力边界。
- **元信息线索只作辅助**：EXIF / XMP / PNG 文本可被编辑、清空或继承自模板，命中图库/版权或 AI 关键词只给 P2 供人工核对，不单独定高风险；目前只解析图片，视频容器标签尚未纳入。
- **元素检索跟随生效 provider**：默认 `local_library`（只有 `lib_001`）；联网时改 `auto` / `serpapi` 并设 `SERPAPI_CACHE_ONLY=false`；`mock` 模式没有元素级 fixture，不会伪造命中。
- **live 元素检索已并发、超时按 provider 对齐，但单图 15s 仍需并行调度**：`ELEMENT_SEARCH_CONCURRENCY=4` 时每个元素用独立 Session 并发检索（local/mock 仍串行）；runtime 等待上限改为 `SERPAPI_TIMEOUT + 2`（默认 22s），不再用 10s 误杀 p90 12.4s 的 SerpAPI 请求。12 个元素全量 live 仍约 3 轮，叠加 OCR/拆分后单图会超过 15s；默认 `manual` 省额度模式只自动做整图 1 次 + 本地归属，元素补搜按人确认。
- **整图反查与抽取并行**：图片且图搜为 live 时，worker 在 OCR/拆帧前先提交整图反查（`PREFETCH_IMAGE_SEARCH=true`，默认），抽取结束后 join；检测阶段用同一 input_hash 命中 ToolCache，不再重复上传/搜索。视频、local、mock 自动跳过。串行耗时是「抽取 + 整图搜索」相加，并行后约等于两者较大值；尚未用 live 彩排实测 p90。
- **省额度模式（`ELEMENT_SEARCH_STRATEGY=manual`，默认 live）**：整图反查（每张 1 次）与本地 ORB 归属仍自动，**外部元素补搜全部改为人工确认**。元素页顶部显示「建议补搜 N 个」和「最近一小时已发起 N 次外部搜索」（参考上限 `SERPAPI_HOURLY_LIMIT=50`）；「补搜建议」按 product → person → logo、未归属、面积限制排序，「补搜勾选」只搜审核员勾选的元素，执行前提示预计搜索次数；单元素卡片也有「补搜」。手动补搜后立即重算素材级汇总结论，批次页/CSV 口径同步。未归属的非关键元素（文字/水印/背景）标「未检查」，不冒充已查。
- **调度计划是规则快照，不是模型判定**：`app/pipeline/planner.py` 在拆分后、检索前生成计划，落 `AssetPlan` 表并在元素页「调度决策」展示。规则只看模式、整图等级和小时额度，不调用 LLM、不发网络请求，同一输入得到同一计划；整图 P0 + 按次计费时自动跳过元素付费补搜（本地 ORB 归属仍执行），manual 模式自动补搜为 0，fast/element 按 `ELEMENT_FAST_TARGETED` 与 SerpAPI 小时余额取小。计划是生成时的快照，后台执行时额度变化不会回写；人工补搜始终可用，不受计划限制。
- **快速模式（`ELEMENT_SEARCH_STRATEGY=fast`，可选）**：job 同步链路只负责整图反查 + 拆分，并把元素标为 `pending`；整图 ORB 归属与关键元素补搜在 job 完成后由后台任务执行（`POSTPROCESS_WORKERS=2`），元素页每 3s 轮询。关键元素自动补搜最多 `ELEMENT_FAST_TARGETED=2` 个；live 彩排（5 张真实广告，13 额度）：**卡片 p50 11.6s / p90 12.3s（15s 达标）**，元素页后台完成 p50 29.1s；2.6 次付费调用/图。`ELEMENT_SEARCH_STRATEGY=element` 保留逐元素同步检索。
- **产品框精修（默认开，需本地模型）**：大广告的整图前景常把产品/人物/装饰并成一块，最大连通域做产品框会变成近全图大框。产品框面积 >0.40 时，用 FastSAM 实例 + CLIP 分类在框内找最大的 product 候选替换（只替换、不新增）；需先 `make fetch-fastsam` + `make fetch-logo-clip`，模型缺失时自动跳过。17 条代理集离线实测：产品命中 **4→6**、整体召回 **54.4%→56.3%**、精确 **47.1%→48.3%**，p50 **4.11→5.65s**；这是样本内结果，留出集仍需验证。15s 卡片的 demo profile 默认关闭（`ELEMENT_PRODUCT_REFINE=false`），需要更强拆分时再打开（卡片仍有余量）。
- **图搜 provider 可在网页切换，key 会记住**：右上角「图搜」打开设置面板，可选 `自动 / 本地图库 / SerpAPI / Google Vision / 百度千帆智能识图（全网） / 百度图像搜索（自建图库）`；选中后填入自己的 key，保存即对新任务生效。每个 provider 的 key 存在本机 `data/image_search_settings.json`（不进仓库），页面只显示末四位；已有 `.env` key 作为兜底。百度图像搜索 AK/SK 检索的是你在百度控制台入库过的图片，**不是全网反查**，没有入库就是空结果；Yandex 官方 Cloud Search API 没有以图搜图端点，暂未接入。网页设置优先于 `.env` 的 `IMAGE_SEARCH_PROVIDER`。
- **默认离线、联网需显式开启**：`IMAGE_SEARCH_PROVIDER=local_library` + `SERPAPI_CACHE_ONLY=true` 时不联网、不耗额度；联网时设 `IMAGE_SEARCH_PROVIDER=auto`（有 key 走 SerpAPI）或 `serpapi`，并把 `SERPAPI_CACHE_ONLY=false`（每张未录制图 1–3 次调用，注意额度）。`CELEBRITY_PROVIDER=local` 只检测“有人脸”，不识别身份。
- **Google Vision / AWS Rekognition 仍未用真实凭证验证**：需要时把 provider 切回 `google` / `aws`，并按 `make eval-live` 跑真实对照。SerpAPI Google Lens 已接通并录制 **19 条样例**（digitaling_01 整图 + digitaling_20 产品/人物/logo 元素，共 4 次；china 品牌公开图盲测 15 张，共 20 次；累计消耗 39 次、剩余约 177）：默认 `SERPAPI_CACHE_ONLY=true` 只回放 `fixtures/cache/serpapi/` 里的录制结果，未录制返回不可用、不消耗额度；设为 `false` 才实时反查；录制用 `python scripts/record_serpapi_sample.py <图片> --live`（每张 1 次额度，`--check` 只查余额），盲测用 `python scripts/eval_serpapi_blind.py --record`。盲测 Top-5 官方来源主机命中 **6/15（40%）**、页面 27%，低于 60% 建议线；命中时全部第 1 名；exact 0 / visual 899；p50 8.4s。样例均为 visual → P2，没有伪造 P0/P1；`SERPAPI_TIMEOUT=20`（实测 6–13s，8s 会误杀）。**精确匹配第二遍** `SERPAPI_EXACT_PASS=off|whole|all`（默认 off，整图每图 +1 次额度）：精确命中映射 full 并标注「像素级重复」；整图 Finding 定级与元素风险链同口径——**图库 full/partial 才判高，公开网络同图落中，仅品牌官网 exact 落待确认**（`websearch.finding_level`）；15 张 exact 盲测 **主机 40%、页面 20%**，与 visual 基本持平，价值在 full 证据而非覆盖提升；单图 exact 最多几百条，合并上限 10 条。部分精确结果给的是 `google.com/goto` 跳转链接，域名只能算 unknown。
- **ORB 局部特征复核（可选，默认 off）**：`ORB_VERIFY=true` 时对 Top-3 命中抓缩略图，做 ORB + RANSAC 单应性验证；内点 ≥30 且内点率 ≥30% 升为 full（相似度 ≥0.90），内点 ≥12 且 ≥15% 升为 partial（≥0.80），只升级不下调，note 写入内点/内点率。抓取有 SSRF 防护（只允许公网 http/https、5MB、4s 总超时），缩略图按 URL 哈希缓存在 `data/orb_cache/`。实测数英原图 URL：同图 600 内点 / 内点率 1.0，异图 0 命中；限制是本机 gstatic 缩略图连接超时、SerpAPI exact 代理缩略图 404，现有 SerpAPI 缓存暂时无法复核，需要可直达的原图/缩略图源。元素页每条来源旁的「匹配连线图」调用 `GET /api/elements/{id}/match-visual?url=...`：后端自动抓取来源页、抽取 og:image/`<img>`，逐张与元素裁剪做 ORB + RANSAC，把内点最多的命中图与裁剪并排画出连线，作为「相似是否可信」的可视化证据；抓图失败或特征不足时如实返回 404。
- **千问 VL 元素提案是可选的语义增强，不是分割模型**：`ELEMENT_VLM_MODE=supplement` 时才启用，大模型（默认 `qwen-vl-max`，专属工作空间实测 `qwen3-vl-plus`）看图输出人物/产品/纯图形 logo 等语义框；supplement 模式只收与现有元素 IoU < 0.3 的新框，避免重复。默认只采纳 `person,product,logo` 三类（`ELEMENT_VLM_KINDS`），文字/水印仍交给 OCR；VLM 新增框默认只给面积最大的 2 个做 GrabCut 贴边（`ELEMENT_VLM_REFINE_MAX=2`，设为 0 可再省约 0.6s）。默认 `off`，且默认 `ELEMENT_VLM_CACHE_ONLY=true` 只回放 `fixtures/cache/qwen_vl/` 里已录制的样例，未录制直接降级、不联网、不耗 token；录制用 `scripts/record_qwen_vl_sample.py --live`（按 token 计费）。17 条代理集（17 条全部录制后回放）：前景召回 **54.4%→64.1%**、精确 **47.1%→46.8%**，产品 4→7、人物 9→10、logo 10→16；回放 p50 7.4s，真实调用单图 4.5–11.6s。模型只出粗框，结果仍需人工复核。
- **本地图库需要你提供图片与来源**：把原图放进 `fixtures/library/images/`，在 `fixtures/library/index.json` 写标题/来源页/许可/类型，再运行 `python scripts/make_local_library.py` 重算指纹。
- **离线评测是 fixture replay**：`make eval` 只验证管线接线，报告不代表模型能力；真实评测用 `make eval-live`。默认 local provider 可离线跑；provider 切到 `google` / `aws` 且缺凭证时输出 BLOCKED，而不是伪造指标。
- **fixture 评测集 20 条**（6 条植入 + 14 条干净），达到 `PROMPT` 的 P0 下限，但仍低于 §15 的 40–60 条目标；它只验证管线接线，不代表模型能力，真实质量看 live 评测。
- **live 评测集 14 条**：其中 12 条不需要外部凭证（本地图库、本地人脸、OCR、商标词、政策），本地图库的精确命中、缩放副本、未命中负例和本地人脸的 P2 提示都已进入报告；另 2 条依赖 ACRCloud。独立真实图库、名人、BGM 素材仍需按 `fixtures/eval/live_manifest.jsonl` 自行追加并标注来源/许可。
- **商标词表是演示子集**（56 条），政策条款是摘录，对外引用前需核对官方原文。
- **授权书识别针对固定模板**，自由格式、手写、盖章文件需要人工补录。
- 完整的问题列表和待办见 [PROGRESS.md](PROGRESS.md)。

## 更多文档

- [docs/TECHNICAL.md](docs/TECHNICAL.md) — 抽取层、工具层、评测、演示模式的技术细节
- [PROGRESS.md](PROGRESS.md) — 各阶段进展与未完成项
- [DECISIONS.md](DECISIONS.md) — 关键取舍记录

## 免责声明

本工具为风险筛查辅助，不构成法律意见，最终侵权认定需法务确认。输出为基于公开信息的风险提示与技术证据，上线前请结合授权文件与法务意见自行判断。
