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
2. **收到回执**：机器人回复「已接收，预计 45 秒内返回风险卡片」
3. **拿到卡片**：按 P0（高）到 P3（提示）分级列出信号，每条附证据
4. **进复核页**：点「查看证据链」打开网页，看关键帧、原文、匹配来源，做人工确认

## 主要能力

| 能力 | 说明 |
| --- | --- |
| 图片 / 视频分析 | 视频自动抽帧、切片、语音转写，逐帧过检测 |
| 版权图像 | 默认本地 pHash 演示图库命中；可切 Google Vision 反向图搜，附来源页面 |
| 人脸提示 | 默认本地 OpenCV 检测：出现人脸即 P2，提示确认肖像授权 / AI 标注；不识别身份、不外传人脸 |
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
| 视觉与音频模型 | 本地 OpenCV 人脸检测 + imagehash 图库（默认）、Google Cloud Vision（图搜 / logo，可选）、AWS Rekognition（名人库，可选）、ACRCloud（BGM 指纹）、open_clip（logo 向量，可选） |
| LLM | Anthropic Claude（可选，仅用于授权书字段补全） |
| 机器人 | lark-oapi（飞书长连接 WebSocket） |
| 工程 | pytest、ruff、Docker / Docker Compose、Make |

外部 AI 服务都是**可替换、可 mock** 的：默认 provider 是 `CELEBRITY_PROVIDER=local`、`IMAGE_SEARCH_PROVIDER=local_library`；当 `TOOLS_MODE=auto/live` 时不需要任何 API key 就能跑真实本地检测，`TOOLS_MODE=mock` 仍读本地缓存用于 fixture replay。有凭证后可切 Google Vision / AWS Rekognition。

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

打开 <http://127.0.0.1:8000/>，上传 `fixtures/media/risk_ad_10s.mp4`，就能看到 P0/P1/P2 三类信号。

想先看效果、不想跑流水线的话，用 `make demo` 离线回放五个预置场景。

想验证本地平替链路（不需要任何外部 API），用 `make local-demo`：上传 `lib_001.jpg` 命中本地图库 P0，上传 `clean_ai.png` 得到人脸 P2 提示。

没有外部凭证时，可以先跑 `make eval-live-offline` 验证本地图库、本地人脸、OCR、商标词与政策链路；有凭证后再跑 `make eval-live` 验证真实外部工具。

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

- **默认真实链路是本地平替**：`CELEBRITY_PROVIDER=local` 只检测“有人脸”，不识别身份；`IMAGE_SEARCH_PROVIDER=local_library` 只匹配 `fixtures/library/index.json` 里登记过的图，不是全网反查。`TOOLS_MODE=mock` 仍用于 fixture replay。
- **Google Vision / AWS Rekognition 仍未用真实凭证验证**：需要时把 provider 切回 `google` / `aws`，并按 `make eval-live` 跑真实对照。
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

本工具输出为基于公开信息的风险提示与技术证据，不构成法律意见；上线前请结合授权文件与法务意见自行判断。
