# 技术细节

这份文档记录实现层面的设计，普通使用不需要读。项目的整体介绍见 [README](../README.md)，决策过程见 [DECISIONS](../DECISIONS.md)。

## 流水线总览

```
素材 → 抽取层（probe / metadata / asr / scene / frames / ocr）
     → 工具层（反向图搜 / 名人 / BGM / logo / 商标 / 政策）
     → Verifier（低置信二次复核）
     → 元素拆分（产品 / 背景 / 人物 / logo / 水印 / 装饰）→ 逐元素反查
     → 授权台账校准（过期 / 超范围 → 升级等级）
     → Finding + Evidence → 飞书卡片 / 复核页 / 元素页
```

主干是确定性 DAG，LLM 不参与工具选择；唯一由 LLM 参与的是可选的授权书字段抽取。

## 抽取层

流程：`probe`（时长 / 分辨率 / 音轨）→ `asr`（抽 16k 单声道 + faster-whisper）→
`scene`（PySceneDetect，失败退均匀分段）→ `frames`（每镜 ≤3 帧、全片 ≤12 帧、pHash 去重、
Laplacian 清晰度优先）→ `ocr`（逐帧）。

产物落盘为 `data/extracted/<sha256>/extraction.json`，含关键帧 JPEG，通过
`GET /api/jobs/{id}/extraction` 读取。

- **ffmpeg**：优先系统安装，其次 `imageio-ffmpeg` 自带二进制。
- **OCR**：`OCR_ENGINE=auto` 依次尝试 PaddleOCR、rapidocr-onnxruntime（同一套 PP-OCR 模型），
  都不可用时该信号降级为 `unavailable`，不阻塞任务。OCR 走引擎池：`OCR_CONCURRENCY`
  （默认 4）个独立实例并发，每个实例 `OCR_INTRA_THREADS=2` 个 ONNX 线程；池满时排队，
  实例用完归还复用。`OCR_CONCURRENCY=1` 回到串行。
- **ASR**：faster-whisper `small` / `int8` / CPU。首次运行会下载权重到 `ASR_MODEL_DIR`
  （默认 `./data/models`），模型端点默认 `https://hf-mirror.com`，可改 `HF_ENDPOINT`。
- **帧预算**：`MAX_FRAMES=12`；场景阈值 `SCENE_THRESHOLD=27`、`SCENE_MIN_LEN=15`。
- **元信息**：`pipeline/metadata.py` 用 Pillow 读取 EXIF（相机 / 软件 / 作者 / 版权 /
  UserComment 等）、XMP（dc:rights、dc:creator、xmp:CreatorTool、xmpRights）、PNG 文本块与
  JPEG 注释，解析在本机完成、不外传。结果写入 `extraction.json.metadata`；图库 / 版权声明与
  AI 生成关键词生成 P2 中风险信号（`metadata:copyright` / `metadata:ai`），相机型号等只作展示
  线索。复核页显示「元信息线索」卡片，元素页显示摘要，CSV 增加「元信息线索」列。
- 抽取层本身不产生 Finding（元信息线索由 queue 在抽取后单独转成 P2 信号）；
  `EXTRACT_ENABLED=false` 可跳过抽取（骨架验收与单测使用）。

## 工具层

`pipeline/detect.py` 是确定性 DAG：按分镜轮流选帧 → 图搜 → 名人 → BGM，单工具失败只丢该信号。

- **整图反查与抽取并行**：`pipeline/prefetch.py` 在图片抽取（OCR/拆帧）开始前
  提交一次后台整图图搜（`PREFETCH_IMAGE_SEARCH=true`，仅图片且生效模式为 live），
  抽取结束后 join；检测阶段用同一 `input_hash` 命中 ToolCache，不再重复上传/搜索。
  视频、local、mock 自动跳过。

- **版权图像**：默认 `IMAGE_SEARCH_PROVIDER=local_library` 离线用本地 pHash 图库
  （`fixtures/library/index.json`）匹配，图库来源 → P0，未知来源 → P1，仅相似 → P2；
  证据含本地快照或来源 URL、标题、匹配类型、帧时间戳。联网时显式改 `auto`（有 key
  走 SerpAPI）或 `serpapi`；切 `google` 时走 Vision `WEB_DETECTION`。
- **SerpAPI Google Lens**：`IMAGE_SEARCH_PROVIDER=serpapi`（或 auto + key），
  `pipeline` 上传本地图拿 `image_id` 后查 `type=all`；`exact_matches` 映射 full，
  `visual_matches` / `products` 映射 similar。默认 `SERPAPI_CACHE_ONLY=true` 只读
  `fixtures/cache/serpapi/<图片 sha256>.json`，未录制返回 unavailable；设为 `false`
  才实时调用；录制用 `python scripts/record_serpapi_sample.py <图片> --live`
  （每张 1 次额度），`--check` 只查剩余额度。上传图自动压到 ≤500KB、最长边 1024。
  首条样例：digitaling_01 整图，0 exact / 59 visual → 归一化 51 条来源，6.68s；
  digitaling_20 的产品/人物/logo 三个元素裁剪各录一条（58/60/42 条 visual，0 exact），
  裁剪图由同一套 `split_frame` + `_crop` 复现后字节一致、缓存可命中；累计前 4 次额度。
  2026-12-01 公开图盲测（`app/eval/serpapi_blind.py` + `scripts/eval_serpapi_blind.py`）：
  china_public_ads 15 张全部录成（首轮 10 + 补录 5），**Top-10 严格主机命中
  8/15（53.3%）**、页面 5/15（33.3%）、**品牌官网域名族命中 11/15（73.3%）**；
  命中名次 1–7，exact 0 / visual 899，p50 8.4s / p90 10.69s；首轮 5 张因 8s
  客户端超时失败（仍计费），把超时独立为 `SERPAPI_TIMEOUT=20` 后补录成功。
  项目累计消耗 39 次、剩余 211（含 exact 15 次）。回放不联网；
  元素级未录制裁剪图返回不可用。
- **网页端图搜 provider 与 key 记忆**：右上角「图搜」面板调用
  `GET/PUT /api/settings/image-search`，设置写在 `data/image_search_settings.json`
  （`IMAGE_SEARCH_SETTINGS_FILE`，不入库）；GET 只返回 `configured` 与末四位掩码。
  可选 `auto / local_library / serpapi / google / baidu_qianfan / baidu_image_search`；
  网页设置优先于 `.env` 的 `IMAGE_SEARCH_PROVIDER`，对新任务生效。`base.image_search_provider()`
  统一读取；SerpAPI / Google Vision 的 key 读取顺序为网页设置 → `.env`。
  `baidu_qianfan` 走 `qianfan.baidubce.com/v2/tools/image_general`（全网，按次计费）；
  `baidu_image_search` 走百度智能云 OAuth + `image-search/v1/search`，检索的是自建图库，
  没有入库图片时结果为空，结果必须带 URL 才会成为证据。Yandex 官方 Cloud Search API
  只提供文本搜索，没有以图搜图端点，面板中保留但禁用。
- **品牌官网域名族**：`app/tools/brand_domains.py` 复用 `logo_text.SEED_BRANDS`
  的别名（OCR / 元素标签 / Lens guess 都能命中），再补常见品牌的官网根域；
  `chagee.us`、`vn.chagee.com`、`global.chagee.com` 与真值 `chagee.com` 视为同族。
  命中官方域名的来源 `domain_kind=official`（界面显示「品牌官网」、note 标注），
  元素检索保留 Top-10 且官方命中置顶。盲测同时报告严格主机与域名族两个口径；
  未收录根域的中文品牌仍只能严格比对，地区站匹配未做图片同一性核验。
  Top-10 下：严格 8/15、域名族 11/15；安踏 2 张在 60 条 Google Lens 结果里
  没有 anta/fishfay 任何域名，属于索引缺口，需要换文本检索通道。
- **品牌官网文本通道（研究/可选）**：`app/tools/official_site.py` 用文本索引兜底：
  品牌+活动词 → Google（`site:` 或自然查询）/百度 → 结果按品牌官网域名族过滤 →
  `fetch.fetch_text` 抓页面（SSRF 安全、≤6MB、浏览器 UA）→ 抽 og:image / `<img>` / srcset（最多 48 张）→
  ORB 核验（阈值复用 `features`：≥30 内点且 ≥30% 同图，≥12 且 ≥15% 部分）。
  文本查询缓存 `fixtures/cache/serpapi_text`，页面 HTML 缓存 `data/official_site_cache`，
  图片复用 ORB 缓存；默认只回放，`--live` 每次检索 1 次 SerpAPI 额度。
  5 张失败图试点：茶姬 hero 自然查询找到 chagee.com.sg 产品页 **600/600 同图**、
  小米 visual 在 mi.com/tw **16/30 部分**，安踏 4 组查询无官网页（真值页直抓 600/600）。
  自然查询普遍优于 `site:`；小米产品页是 SPA，页面抽图失效。
  2026-12-02 留出集补测：SerpAPI 漏检 10 张中补回 2 张（蒙牛 25/32、伊利山海 19/26，
  均部分同图），花 11 次文本额度；浏览器 UA、48 张抽图、6MB 页面体积已设为产品默认。
  元素页已接入手动入口「官网复核」：`POST /api/elements/{id}/official-check`
  接收 `brand`/`terms`（品牌可留空，从元素与同素材标签推断），默认
  `OFFICIAL_SITE_ALLOW_LIVE=false` 只回放文本查询。2026-12-02 新增整图入口
  `POST /api/assets/{id}/official-check`：用源图而不是元素裁剪，品牌留空从元素
  标签推断，`max_images=48`、`scope=asset`；离线回放时词留空会自动用该品牌
  已缓存的文本查询。元素页对应「整图官网复核」面板。
  命中 same/partial 时写入
  `ElementMatch`（`provider=official_site`、`domain_kind=official`、full 0.90 /
  partial 0.80，note 含 ORB 内点与命中图片），重跑先删旧行；风险链对 official
  单独定为**中风险**（「来源为品牌官网，确认是否为本品牌授权素材」），来源进入
  CSV。浏览器实测茶姬元素中风险 + 600/600 同图链接。
- **精确匹配第二遍（可选）**：`SERPAPI_EXACT_PASS=off|whole|all`（默认 off）。
  `whole` 只对整图 `live_search(scope="whole")` 追加 `type=exact_matches`，`all`
  连元素检索一起（每个元素 +1 次额度）。精确结果写独立缓存
  `<sha256>.exact.json`，不覆盖 visual 样例；命中映射 `exact → full`，带 note
  「Google Lens 精确匹配（像素级重复）」，元素风险链和整图证据文案都会展示；
  ToolCache 的 input_hash 带 `exact=0/1`，成本按两次搜索记账。15 张 exact
  盲测：**主机 6/15（40%）、页面 3/15（20%）**，与 visual 40%/27% 基本持平；
  exact 共 2614 条、anta 2 张 0 条；p50 7.55s / p90 11.32s。合并上限
  `EXACT_MERGE_LIMIT=10`，避免单图几百条 exact 挤出 visual。限制：不少精确结果
  的 link 是 `google.com/goto` 跳转，域名分类只能算 unknown，需要后续解析或
  本地特征复核；品牌官方图被精确命中会标高风险，属于「同一张图在公开网络出现，
  需人工核对授权」的信号，不是侵权结论。
- **ORB 局部特征复核（可选）**：`app/tools/features.py` 对 Top-N 命中
  （`ORB_VERIFY_MAX_MATCHES=3`）抓原图/缩略图，ORB 关键点 + BFMatcher ratio test
  （0.75）+ RANSAC 单应性，内点 ≥30 且内点率 ≥30% → `full`（相似度 ≥0.90），
  内点 ≥12 且 ≥15% → `partial`（≥0.80），只升级不下调，note 写内点/内点率；
  `app/tools/fetch.py` 做 SSRF 防护（仅公网 http/https、5MB、单次 4s 总超时、
  重定向逐跳校验），缩略图按 URL 哈希缓存在 `ORB_CACHE_DIR`（默认
  `./data/orb_cache`）。`SERPAPI_EXACT_PASS` 的 exact 结果同样可被复核。
  实测数英原图 URL：同图 600 内点 / 1.0，异图 0；限制是本机 gstatic 缩略图
  连接超时、SerpAPI 代理缩略图 404，现有 SerpAPI 缓存无法复核。默认 off，
  输入哈希带 `orb=0/1`，开关切换不会读到旧结果。
- **BGM**：头 / 中 / 尾各 10s 窗口送 ACRCloud；识别到曲目 → P2「请核对授权」；全窗口无匹配 →
  P2「未知音乐」；未配置凭证时不产出。
- **人脸提示**：默认 `CELEBRITY_PROVIDER=local`，OpenCV 检测人脸 → P2「画面出现人脸，
  请确认肖像授权 / AI 标注」，只落 bbox / 时间戳，不识别身份、不裁剪外发；切 `aws` 时走
  Rekognition 名人库，命中 ≥0.80 → P1。
- **运行时**：每素材预算 `BUDGET_PER_ASSET_USD=0.25`；同工具 60s 内 3 次失败熔断 60s；
  live 结果写 `ToolCache`；每次调用写 `ToolCall`。
- **mock**：`TOOLS_MODE=mock` 读 `fixtures/cache/*.json`，按素材 sha256 + 分镜 / 窗口
  键控；`TOOLS_MODE=auto` 在 provider 为 local 时走本地实现，否则凭证齐全时走 live。
  本地图库/人脸 demo 见 `make local-demo`，演示素材见
  [fixtures/README.md](../fixtures/README.md)。

## 元素拆分与逐元素反查

`pipeline/elements.py` 在工具层之后运行，把单帧拆成独立元素并逐个反查：

- **拆分**：多 seed GrabCut（人脸 / logo 信号作确定前景，边框作确定背景；OCR 文字不参与种子）
  粗分前景，失败时回退居中矩形；前景 mask 做连通域，最大非人脸组件作为产品主体，其余显著组件
  分配为装饰 / 其他元素；GrabCut 失败时用 Otsu + 距离变换 + 分水岭兜底；inpaint 背景；
  本地 Haar 人脸 / 全身级联补人物；工具层 logo 信号的 bbox 转成 logo 元素；OCR 行按水印
  关键词（含 `@账号`、`.com/.cn/.net/.org`）或商标词表分成水印 / logo / 文字。结果写
  `Element`，裁剪图落 `data/elements/<sha256>/`。
- **文字粒度（2026-12-03）**：`_merge_text_blocks` 同时处理横排相邻行与竖排文案列——
  竖长条（高 > 宽 ×1.5）、高度比 ≥0.6、纵向重叠 ≥0.5、横向间距 ≤0.6×较窄宽度的列并成
  一个文案块；合并后 IoU ≥0.70 的重复框只留面积更大的一个。17 条代理集：文字召回
  73%→82%、精确 48%→58%，整体 66.0%/48.6%→73.8%/54.7%，水印 0/4→4/4，p50 5.26→4.81s。
  竖排合并对横排文案和包装文字不生效，但可能把本应分开的竖排文案并块，真实客户图需抽查。
- **误报抑制（2026-12-03）**：`_suppress_false_elements` 在 `_dedupe` 前只做减法：
  HOG 人物框被更大同类框包含 ≥0.8、无脸/HOG/VLM 支撑的方形大身体组件（>0.25）、
  VLM 产品 <0.15 且 ≥60% 落在人物框内、VLM 产品/人物前景 mask 覆盖率 <0.08、
  >0.40 的产品框包住人物 ≥50%、<0.05 的产品框与 logo/文字 IoU ≥0.5，均不保留。
  17 条代理集：召回 73.8%→72.8%、精确 54.7%→59.1%、F1 62.8%→65.1%，产品精确
  43%→60%、人物精确 53%→69%；代价是产品少 1 个命中。
- **精度优先收口（2026-12-03）**：`_precision_filter` 在 `split_frame` 出口、`_dedupe` 前
  执行：自动 OCR 文字块 bbox 面积 < `ELEMENT_TEXT_MIN_AREA`（默认 0.004，即 0.4%）不输出；
  `ELEMENT_EMIT_DECORATION=false`（默认）时自动装饰不输出。人工添加的文字/装饰不受影响。
  17 条代理集：召回 68.0%→**58.3%**、精确 57.9%→**69.8%**、误报 3.00→**1.53 个/图**。
- **输出清理（2026-12-02，2026-12-03 更新）**：`cleanup_auto_elements` 在落库后、检索前清理自动元素：
  品牌锁定区 >25% 的 logo 用 OCR 行框修正（无对应行则删除）、装饰 >60% 面积删除
  （`ELEMENT_EMIT_DECORATION=false` 时自动装饰全部删除）、文字 < `ELEMENT_TEXT_MIN_AREA`
  （默认 0.4%）面积删除、同类型 IoU >0.80 去重、类型上限沿用 `KIND_LIMITS`
  （product2 / background1 / person4 / logo3 / watermark4 / text6 / decoration4）；
  `ensure_for_asset` /
  `build_for_job` 用 per-asset 锁避免元素页与 worker 双拆。元素页默认精简视图，
  只展示产品/人物/logo/背景/水印，文字/装饰折叠并可一键展开。
- **HOG 行人提案**：`element_person_hog`（2026-12-03 起默认关闭）在人物候选之外跑 OpenCV HOG 行人检测
  （无模型、离线）。门控：SVM 权重 ≥`ELEMENT_PERSON_HOG_MIN_WEIGHT`（0.5）、框内至少
  50% 落在前景 mask、与已有人物框 IoU ≤0.3，单帧最多 4 个。17 条代理集：person 命中
  5→9（共 15）、整体 50%/47%→54%/47%，单图约 +0.5 个误检框、+0.06s；默认档 logo 仍为
  10/12（与规则基线一致）。关闭原因：车图前轮会被判成行人（SVM 权重 0.84，无 CLIP
  复核），演示口径优先精确；需要侧背影召回时显式打开并接受误检。
- **人脸二次验证（2026-12-02）**：Haar 没有置信度，水花、纹理和边缘图案会产生误报。
  `celebrity.detect_faces` 在 Haar 之后做肤色占比 / 双眼 / 贴边验证：贴边框直接丢弃，
  低肤色框要求双眼齐全才保留（`CELEBRITY_FACE_VERIFY`，默认开；阈值
  `CELEBRITY_FACE_MIN_SKIN=0.02`、`CELEBRITY_FACE_MIN_EYES=2`、
  `CELEBRITY_FACE_EDGE_MARGIN=0.004`）。未通过的框不生成人物元素，也不出肖像权信号。
  30 张留出集：52→42 个框，HONOR 水花图的假人脸被过滤；代价是强色偏/黑白人像可能漏检，
  可调低阈值或关闭；后续可换 YuNet/DNN 人脸模型。
- **产品最小面积 / 未识别前景（2026-12-02）**：前景 mask 面积低于
  `ELEMENT_PRODUCT_MIN_AREA=0.01` 时不再输出产品主体；剩余的大块未分类前景或小碎片
  标「未识别前景」（other），不再冒充装饰。元素页没有产品元素时显示「未识别出产品主体，
  建议人工框选或重新拆分」。水花/透明图仍可能给出过大的产品框，语义分割/目标检测是后续方案。
- **CLIP 类型纠正（可选）**：`element_clip_kind_mode=candidates` 复用 logo 视觉模型，对
  自动产出的产品/装饰/其他组件只在 {logo, product, decoration} 三个 prompt 里取最高分
  （≥`ELEMENT_CLIP_KIND_THRESHOLD`=0.5），只改类型、不改框，`source` 追加 `:clip`。
  17 条代理集：整体 54%/47%→56%/49%、logo 10→12 命中，p50 +约 0.3s；默认 off，
  需先 `make fetch-logo-clip`。真值裁剪上的零样本准确率：product 85%、logo 78%、
  decoration 67%、person 33%，所以 person 不交给 CLIP 归类。
- **千问 VL 语义提案（可选）**：`element_vlm_mode=supplement` 时调用 DashScope 兼容接口
  （默认 `qwen-vl-max`），让大模型看图输出 `{type, label, bbox}` JSON；supplement 只收
  与现有元素（背景除外）IoU < `ELEMENT_VLM_SUPPLEMENT_IOU`(0.3) 且不被同类框包含的新框，
  primary 全收后交给 `_dedupe`。默认只采纳 `person,product,logo` 三类
  （`ELEMENT_VLM_KINDS`；逐条分析：文字/水印/其他 0 命中，装饰 1 命中但 6 个误报），
  新增框默认只给面积最大的 2 个做 GrabCut 贴边（`ELEMENT_VLM_REFINE_MAX=2`，每个约
  0.3s；全部贴边会让 17 条集 p50 到 20.5s）。CLIP 类型纠正跳过 `auto:vlm` 候选。
  提示词按千问 VL 原生习惯要求 0–1000 归一化
  坐标（实测 1024×576 图会给出 y=986 这类网格值），解析器 ≤1000 按网格、>1000 按像素、
  ≤1.5 按 0–1 浮点收敛；缓存保留原始响应，解析规则升级后旧样例可重算。退化框、整图框与
  模型内重复按面积和 IoU 过滤。默认 off，且默认
  `ELEMENT_VLM_CACHE_ONLY=true` 只回放 `fixtures/cache/qwen_vl/<图片 sha256>.json`，
  未录制返回不可用、不联网、不耗 token；录制用
  `python scripts/record_qwen_vl_sample.py <图片> --live`（按 token 计费）。调用失败只丢
  该信号，不影响启发式拆分。17 条代理集（全部录制后回放，`qwen3-vl-plus`）：前景召回
  54.4%→**64.1%**、精确 47.1%→46.8%、非文字召回 39.7%→**56.9%**；product 4→7、
  person 9→10、logo 10→16；回放 p50 7.4s / p90 11.5s，真实调用单图 4.5–11.6s。
- **OCR 品牌锁定区**：`pipeline/logo_text.py` 用内置品牌别名（可用 `LOGO_BRAND_LEXICON` 扩展
  JSON）判定品牌行：品牌 token 占正文 ≥`LOGO_TEXT_MIN_SHARE`（默认 0.25）且（占比 ≥50% 或
  位于行首 / 行尾）；`@` 句柄与「代言人 / 官网 / 详情」等引流文案不升级。命中后从该行出发
  吸收同带相邻 OCR 行（水平间距 ≤`LOGO_LOCKUP_GROW_RATIO`×行高），再向上扩 1 倍、向下 0.5 倍
  行高，得到整块品牌锁定区。17 条代理集：logo 召回 0→43%（10/23，预测 12、精确 83%），
  纯图形标仍需视觉模型（第二步 CLIP 候选复核）。
- **可选 CLIP 视觉复核**：`pipeline/logo_clip.py` 默认 `LOGO_CLIP_MODE=off`。开启后对顶部 /
  底部带的强梯度连通域候选（Sobel → 水平膨胀合并字块）用 CLIP 视觉编码器做开放词汇分类：
  logo 概率 ≥`LOGO_CLIP_THRESHOLD`(0.6) 才升级；与已有元素 IoU>0.25 或包含度 ≥0.6 的候选跳过，
  避免套内重复框。固定 prompt 嵌入随仓库（`app/resources/clip_logo_prompts.json`，约 80KB，
  由 int8 文本编码器生成），运行时只加载 int8 视觉编码器（约 89MB，`make fetch-logo-clip`，
  `--fp32` 可选），不需要 torch / open_clip / 外部凭证。17 条代理集：logo 召回 43%→48%
  （10→11 命中，预测 15、精确 73%）、整体 50%/47%→51%/47%、p50 +约 0.1s；fp32 视觉模型
  因与 int8 prompt 嵌入标定不一致，实测误报明显增多，默认用 int8。
- **粒度与可复现**：人脸所在前景连通块整体判人物（不再落成装饰），身体框覆盖人脸时不再重复
  输出人脸框；OCR 行按同列 / 字号 / 间距合并成文案块；大面积平坦的退化产品框优先用分水岭
  紧凑区域兜底；`ELEMENT_GRABCUT_SEED` 固定 GrabCut 随机种子，同一张图结果可复现。
- **自动边界**：GrabCut / 连通域 mask 取最大外轮廓，简化后写 `ElementOutline.points`（归一化
  多边形），同时把 mask 写进 alpha 通道存 `*_cut.png`；alpha 做 Gaussian 软边，边缘不再硬锯齿。
  产品、人物、装饰显示多边形轮廓与透明抠图；背景用前景反选 alpha。人工框选会以所画框为种子
  再跑一次 GrabCut，自动贴边；logo / 水印 / 文字通常仍是矩形。
- **可选 BiRefNet 抠图**：`pipeline/matting.py` 在 `ELEMENT_MATTER_MODE` 非 off 且模型文件
  存在时启用（`make fetch-matter` 下载约 224MB 到 `data/models/`，不进仓库）。`cutout` 只把
  前景概率乘进已发现元素的 alpha（bbox 不变、软边更贴）；`split` 直接用 BiRefNet 前景替换
  GrabCut 粗分。ONNX 会话进程级复用、概率图按图片内容做 4 张 LRU（同图人工框选贴边命中缓存
  <0.05s），worker 启动预热；模型缺失、加载/推理失败、前景占比异常一律回退 GrabCut。
  实测（17 条代理集）：GrabCut 基线 p50 4.13s / p90 6.07s、召回/精确 40%/41%；split 模式
  p50 8.78s / p90 12.40s、41%/40%。指标按 bbox IoU 计，抠图提升的是 mask 边缘而非 bbox，
  因此默认 `off`，批量与 15s 验收保持原链路。
- **可选 FastSAM-s 实例提案**：`pipeline/fastsam.py` 在 `ELEMENT_FASTSAM_MODE` 非 off 时用
  47MB ONNX 模型（`make fetch-fastsam`；AGPL-3.0 权重，仅比赛演示/研究用）产出类别无关实例框
  与 256×256 实例 mask，单图约 0.35s；类型交给现有 CLIP 零样本分类（需先 `make fetch-logo-clip`）。
  `refine` 用同类实例框替换现有粗框并补空槽，`supplement` 只补空槽；人工框选以实例框 IoU
  匹配近似 SAM 的 box prompt，贴边失败回退 BiRefNet / GrabCut；同一张图在一次拆分里只推理
  一次。17 条代理集实测（VLM supplement 基线 66/103、64.1%/46.8%）：supplement
  **68/103、66.0%/43.0%**、p50 6.43s；refine 68/103、66.0%/42.8%、p50 7.14s；
  类别无关提案覆盖 31–40/58，召回 +2 但精确 −4，默认 off；保留它用于实例 mask、
  人工框选贴边与「先提案、后分类」演示。`decode` 按真实 ONNX 布局 `(1, 4+1+32, N)`
  读取：第 5 行是置信度、第 6–37 行是 32 个 mask 系数；mask 先裁到实例框再出轮廓/
  抠图，避免远处背景响应把轮廓拉到画面另一端（2026-12-03 修正）。
- **产品框精修**：产品候选面积 >0.40 时，用 FastSAM 实例提案 + CLIP 分类，在退化
  产品框内找最大的 `product` 实例替换（`_product_refine`，只替换不新增）；模型缺失
  自动跳过。精修框除「实例大部分在原框内」外，还必须覆盖原产品框 ≥
  `ELEMENT_PRODUCT_REFINE_MIN_COVERAGE`（默认 0.70），否则保留原框，防止用半辆车
  替换整辆车（2026-12-03）。17 条代理集：产品命中 4→6、整体召回 54.4%→56.3%、
  精确 47.1%→48.3%，p50 +1.5s。CLIP 打分对预处理失败的框保留占位，保证分数与框
  一一对应。
- **调度计划（planner）**：`pipeline/planner.py` 在拆分后、元素检索前生成确定性计划，
  输入为元素检索模式（off / local / live）、provider、整图反查等级（P0/P2/P3）、元素列表
  与 SerpAPI 最近一小时计数；输出 `strategy`、`skip_paid_elements`、`max_element_searches`、
  `paid_calls_estimate`、`quota`、`exact_pass` 和逐条 `reasons`。规则：整图 P0 且按次计费 →
  跳过自动元素付费补搜（后台仍做本地 ORB 归属）；`manual` → 自动补搜 0；`fast` → 取
  `ELEMENT_FAST_TARGETED` 与小时余额较小值；`element` → 按余额截断并优先关键元素；
  离线/样例回放 → 全量但不计费。计划按素材 upsert 到 `AssetPlan`，元素页「调度决策」展示；
  人工补搜和「检索全部」是显式操作，不受计划限制。计划是生成时快照，后台执行时额度变化
  不回写。
- **逐元素检索**：默认 `manual`（live）——job 同步链路做整图反查 + 拆分并标 `pending`；
  `workers/postprocess.py` 后台只做 ORB 归属，不再自动发起元素外部搜索；未归属的关键元素
  标 `manual`（待人工补搜），文字/水印/背景标 `not_searched`。元素页显示「建议补搜 N 个」
  （product → person → logo、未归属、面积限制，`ELEMENT_SUGGEST_MAX`）和最近一小时已发起
  搜索次数（`SERPAPI_HOURLY_LIMIT` 仅提示）；补搜建议/勾选元素走带 `element_ids` 的
  `POST /api/assets/{id}/elements/search`，执行前由前端确认预计次数，搜索后重算汇总结论。
  `fast` 策略保留自动补搜未归属关键元素最多 `ELEMENT_FAST_TARGETED=2` 个；`element` 策略
  对每个裁剪图单独调用生效 provider。`local_library` 用 pHash 匹配本地图库，汉明距离换算成
  相似度（`1 - distance / 64`）；`google` 走 Vision `WEB_DETECTION`，按 full / partial /
  page / similar 映射相似度。命中写 `ElementMatch`，含来源 URL、域名类型、匹配类型、相似度。
  mock 模式没有元素级 fixture，如实返回 `unavailable`，不伪造命中。
- **人工修正**：`/assets/{id}/elements` 支持拖框新增、卡片内改类型 / 坐标 / 标签、删除；
  勾选两个以上元素可合并（union bbox + GrabCut 贴边 + 重搜），卡片「拆分」可拖框从现有
  元素拆出新元素；`source=manual` / `manual:merge` / `manual:split` 的元素不会被「重新拆分」
  覆盖。删除与重新拆分都是两段确认，不依赖浏览器 `confirm` 弹窗。
- **接口**：`GET /api/assets/{id}/elements`、`GET /api/assets/{id}/plan`、
  `POST /api/assets/{id}/elements`、
  `POST /api/assets/{id}/elements/merge`、`POST /api/assets/{id}/elements/rebuild`、
  `POST /api/assets/{id}/elements/search`（manual 模式需 body `{"element_ids": [...]}`）、
  `PATCH /api/elements/{id}`、`DELETE /api/elements/{id}`、`POST /api/elements/{id}/split`、
  `POST /api/elements/{id}/search`；裁剪图、透明抠图、所在帧与 ORB 匹配连线图分别走
  `GET /api/elements/{id}/crop`、`GET /api/elements/{id}/cutout`、
  `GET /api/elements/{id}/frame`、`GET /api/elements/{id}/match-visual?url=...`。
- **性能**：GrabCut 在 `ELEMENT_CUTOUT_MAX_SIDE=640` 上跑；复合图拆分实测 0.79s；
  本地检索不联网。live 元素检索每个元素一次 Vision 调用，单图默认最多 12 个元素，
  成本仍在单素材预算内。
- **风险评级（按权利类型）**：`pipeline/element_risk.py` 不再给元素拍一个总分，而是逐权利
  输出 `{right, state, level, detail, sources}`：肖像权、著作权、商标权、广告合规、外观设计、
  字体。元素类型只决定适用哪些权利（产品→著作权/外观；人物→肖像/著作权；logo→商标/著作权；
  文字→商标/合规/字体）；人脸框落在哪个元素里，哪个元素就生成肖像链，不要求先拆成人物。
  每个权利独立定级：图库 full/partial ≥0.80、非图库 full/partial ≥0.85 → 高；图库 page 或
  相似度 ≥0.60、非图库 page/similar ≥0.60 → 中；仅视觉相似 → 待确认。高/中必须带可点 URL
  （肖像、广告合规、授权这类本地证据除外）。授权过期/超范围按元素类别升级对应权利。
  没有 bbox 的资产级 Finding 不再挂到元素，统一交给汇总层。元素总级取已检查权利的最高级；
  全部未检查时显示「未检查」而不是低风险。外观设计/字体当前没有检测能力，如实标未检查。
- **CSV**：`GET /api/assets/{id}/export.csv` 输出文件名、风险等级、可疑元素、来源链接、
  相似度、判定依据、元信息线索、bbox、元素ID，以及汇总结论、主要依据、未检查项、结论完整、
  人工定级、复核人、复核时间、复核备注；无来源时写“未找到公开来源”。
- **元素列表交互**：右栏支持按类型（产品/人物/文字/背景/其他…）和等级（高/中/待确认/低/未检查）
  筛选，筛选同时作用于图上框和卡片；卡片默认折叠，只显示缩略图、类型、等级、检索状态和
  首条依据，点击「展开」查看 bbox、权利矩阵、来源、多链路与编辑面板；「展开全部/收起全部」
  批量操作；右栏在桌面端 sticky 且列表独立滚动，筛选条始终可见。
- **画笔蒙版新增与修边**：源图工具条「画笔新增」进入画布模式，支持笔刷大小、橡皮擦、撤销、清空；
  画布按最长边 1600 落成透明底 PNG data URL，`POST /api/assets/{id}/elements/brush` 接收
  `{kind, mask, frame_index, label}`（≤8MB）。后端把蒙版缩到原图尺寸、阈值化后取 bbox 和
  最大外轮廓，以蒙版 alpha 生成透明抠图，`ElementOutline.method='brush'`，跳过 GrabCut；
  空蒙版/过小区域返回 400。画笔元素与框选元素一样进入逐元素检索。
  「画笔修边」（卡片操作）会加载该元素的透明抠图并预填到画布，用户擦掉多余/补上缺失后
  `POST /api/elements/{id}/brush`，后端更新同一元素（不新建）的 bbox、裁剪与抠图、轮廓，
  清空旧来源并重检；元素类型、标签与来源标记保持不变。
- **限制**：拆分是启发式组合，不是语义分割；多对象能拆成独立连通域，但类别分配（产品/装饰/其他）
  仍是规则，复杂合成图会漏拆或框偏，需要人工框选/合并/拆分。真实合成广告的 mask IoU 与召回
  尚未盲测；本地图库只匹配已登记条目，现场未知图片必须切真实图搜。千问 VL 提案只给粗框，
  不保证坐标精度与跨次稳定性，上线前需按代理集录制样例核验召回/精确，不能把模型返回的
  类型直接当作最终结论。

## 汇总风险与覆盖状态

`pipeline/asset_risk.py` 在元素证据之上给素材级结论（高/中/待确认/低 + 未检查），
飞书卡片、元素页顶部、批次页与 CSV 都以它为准；元素页的逐元素权利矩阵只作为证据。

- **证据去重**：同一来源 URL 只算一次，元素再多也不放大；同一 URL 若已由图搜 Finding
  覆盖，元素命中不再重复计入。Finding 按 `review_status` 跳过已驳回项。
- **依据结构化**：`reason_items` 把证据按文字去重（同段文字只出现一次，来源合并），
  每项带 `level` / `right` / `right_label` / `sources[{url, domain, ref}]`，最多 5 条；
  `source_links` 是按域名去重的可点来源；`reasons` 仍保留去重后的纯文本，供飞书卡片、
  批次页与 CSV 使用。元素页逐条渲染「等级 + 权利 + 依据 + 域名链接」，无 URL 的标
  「本地证据 / 未提供可点 URL」。
- **硬规则定级**：高 = 图库同图/识别出公众人物/带注册号的商标词/授权明确过期；
  中 = 公开网络同图/普通人脸/广告合规硬词/BGM；待确认 = 仅视觉相似、无 URL 的水印线索、
  或结论不完整；低 = 所有已检查权利均无证据且覆盖完整。
- **覆盖状态**：整图反查、人脸检测、OCR 词表分别记录是否真实运行。关键权利没查时结论
  至少「待确认」，不允许“没查完就报低”。`TOOLS_MODE=mock` 与 `DEMO_MODE=true` 属于
  fixture 回放，不计为已检查；本地 pHash 图库 / demo-live 等真实运行才算。
- **未识别品牌**：logo 元素没有对应商标 Finding、也不来自 OCR 品牌行时，如实标
  「未识别出品牌」并把汇总结论抬到至少「待确认」，不静默当低风险。
- **结果落库**：job 完成与后台元素来源完成后各写一条 `Detection(tool='asset_risk')`；
  卡片、批次页、CSV 读取最新一条，元素页现场重算。批次页按汇总结论统计素材数，
  不再按 Finding 条数。
- **广告合规**：`tools/claims.py` 离线词表（绝对化用语、医疗功效、平台禁词，可用
  `CLAIMS_LEXICON` 追加 JSON）按 OCR 行匹配，命中词带 bbox 挂到文字元素；hard→P2、
  soft→P3，不出现「侵权」措辞。
- **肖像权**：任何人脸固定 P2，识别出具体公众人物升级 P1；两者都归到 celebrity 类别
  （展示名「肖像权」），元素按人脸框包含关系挂载，不要求先拆成人物。

## 人工复核与人工定级

汇总结论是机器结论；审核员需要的是「哪些项要我看、看完怎么定级」。
`pipeline/asset_review.py` 把结论转成确认清单并把人工定级落 `AssetReview` 表。

- **确认清单**：从汇总结论生成，逐项状态为待确认 / 已核实 / 不适用。
  来源包括：有证据且级别到待确认/中/高的权利项（确认授权或同一素材）、未检查的权利项
  （确认是否接受检查范围）、其余未检查项（未识别 logo、元素级未检查）、能力边界
  （外观设计/字体）。权利级未检查与能力边界会去重，同一项不重复出现。
- **人工定级**：高风险 / 中风险 / 低风险 / 待确认，展示在元素页顶部与批次页「人工定级」列；
  人工定级覆盖展示对外的最终结论，系统结论仍保留在「系统汇总结论」里。
- **审核规则（后端强制）**：必须填审核人；仍有待确认项却选「低风险/可投放」时必须写备注；
  人工定级低于系统结论时必须写备注。备注最长 2000 字，复核记录保留审核人、时间与清单状态。
  系统结论在复核后变化时，页面提示 `stale`，建议重新确认。
- **接口**：`GET /api/assets/{id}/review` 返回当前清单与定级；
  `PUT /api/assets/{id}/review` 保存（body：decision / reviewer / note / items）；
  `DELETE /api/assets/{id}/review` 撤销复核。
- **入口**：批次页「汇总结论」徽标与「人工定级」列都链接到元素页 `#review`；
  批次页新增「待人工复核 / 已人工定级」筛选与计数，CSV 增加人工定级、复核人、复核时间、复核备注。
- **过期清理**：`workers/cleanup.py` 删除过期素材时同步删除 `AssetReview` 与引用该素材/任务的
  `BatchItem`，避免外键挡住父表删除。


## 词表、logo 与政策 RAG

- **商标词**：`data/watchlists/brands.json`（56 条演示子集，含别名 / 注册号 / tier）。
  OCR 逐行与 ASR 转写按词边界匹配；短词（<6 字符）只精确匹配，`bike` 不会命中 `Nike`。
  Nike 命中附 USPTO 注册号 6124779；无注册信息的品牌最高 P2，通用词只给 P3。
- **logo**：Vision `LOGO_DETECTION` + open_clip 向量库 + OCR 文本三路投票。
  ≥2 路且库内有注册信息 → P0；≥2 路无注册 → P1；单路或词表外品牌 → P2。
  CLIP 为可选依赖（`pip install -e ".[clip]"`），未安装时该路自动跳过。
- **政策 RAG**：`data/watchlists/policy_clauses.yaml`（24 条 TikTok / Meta 条款），
  rank_bm25 检索 top-k，命中只输出 P3，并附 `clause_id`、原文摘录与生效日期；
  无达标条款不产出。阈值 `POLICY_MIN_SCORE` 可调。

## 授权台账与复核页

- **授权书抽取**：PDF（PyMuPDF 文本层）、DOCX（解包 `word/document.xml`）、图片（OCR）。
  扫描版 PDF 文本层为空时渲染成图片再 OCR。标签行解析 `授权方 / 授权类型 / 地域范围 /
  媒介范围 / 生效日期 / 到期日期` 等字段；图片 OCR 置信低于阈值时关键字段进
  `needs_review`（待人工录入）。
- **LLM 可选**：`LEDGER_LLM_ENABLED=true` 且装了 `pip install -e ".[llm]"` 时用
  `claude-opus-5-5` 的 `messages.parse` 补空字段；失败自动回退规则解析。
- **状态机**：`effective | expiring_soon(≤30 天) | expired | out_of_territory |
  out_of_media | out_of_scope | needs_review`。关键字段缺失或置信 < 0.7 → `needs_review`，
  不参与判定。
- **投放上下文**：`POST /api/assets/{id}/campaign` 登记 platform / market / 起止日期。
  没有 Campaign 时地域与媒介无法核验，只按日期给状态并在界面提示补充。
- **人工挂接**：`POST /api/licenses/{id}/link` 把授权记录挂到素材；挂接后按 Campaign
  重算状态，并给授权类型覆盖到的风险类别补一条 `license` 证据。授权过期 / 地域不符 /
  媒介不符 / 范围不符时把等级抬到 P1，**只升不降**。
- **复核页**：`/review/{finding_id}?token=` 含「授权台账」面板。
- **免责声明**：`base_instrument.html` 在顶栏下方渲染共享横幅，上传页 / 元素页 / 复核页
  首屏均可见；文案由 `app/api/review.py::DISCLAIMER` 统一提供，页脚保留完整说明。

## 批量上传与批量 CSV

`app/api/batch.py` 提供真实批量入口（不是演示回放）：

- **数据模型**：`Batch` / `BatchItem` 是独立新表，不改既有表结构（SQLite `create_all`
  不会 ALTER 旧表）。每个文件一行 `BatchItem`，记录原始文件名、job/asset 与文件级错误；
  类型不支持、空文件、超过 `MAX_UPLOAD_MB` 的文件也会保留一行并写「失败」，不中断整批。
- **接口**：`POST /api/upload/batch`（多文件字段 `files`，单次上限 `BATCH_MAX_FILES=100`）
  → `batch_id`；`GET /api/batch/{id}` 一次查询 jobs/findings/elements/reviews 后按素材分组，
  返回逐项状态、汇总结论计数（高/中/待确认/低/未检查）、人工复核状态与计数
  （reviewed/todo）、元素数、缩略图地址与进度；
  `POST /api/batch/{id}/retry` 把失败任务重新排队
  （素材文件已被 TTL 清理时跳过并写明原因）；`GET /api/batch/{id}/export.csv` 导出批量 CSV。
  `GET /api/assets/{id}/thumb` 返回 160px JPEG 缩略图（图片缩放、视频取首帧，缓存 1 小时），
  只给批次表用，不返回原图。
- **页面**：`/batch` 多选上传，`/batch/{id}` 轮询进度（素材列带样图缩略图）、按
  「需处理（高）/中风险/待确认/未检查/待人工复核/已人工定级/通过/低/失败」筛选、
  跳元素页 `#review`、导出 CSV、重试失败项；上传页保留「批量上传」入口。
  - **待复核队列**：顶部只列「已完成且未人工定级」的素材，按 `finished_at` 倒序；
    轮询对比上一轮，新完成的行/卡片高亮「刚完成 · 可复核」6 秒；队列最多展示 12 个，
    其余可一键切到「待人工复核」筛选。
  - **流式出结果**：后端每个 job 完成即落汇总结论，`GET /api/batch/{id}` 返回当前快照，
    页面每 700ms 重绘；审核动作与批次进度互不阻塞，第一张完成即可开始复核。
    `ready_for_review` 标记可直接用于其他客户端。
  - **连续审核**：批次页给复核链接带上 `?next=<id,id,...>` 队列链；元素页出现
    「保存后进入下一张」开关（localStorage 记忆），保存后进入链上的下一张，
    队列链耗尽后停止。
- **批量 CSV**：17 列（文件名/风险等级/可疑元素/来源链接/相似度/判定依据/元信息线索/bbox/
  元素ID/汇总结论/主要依据/未检查项/结论完整/人工定级/复核人/复核时间/复核备注）。
  有元素时逐元素导出风险；没有元素时用汇总结论或 Finding 摘要；失败项给一行「失败」。
  CSV 只导出已有结果，不在请求里重新拆分。
- **并发**：`WORKER_CONCURRENCY=4`（默认）在 app 内起 4 个 worker 循环；
  `claim_next_job` 改为带 `WHERE status='queued'` 的条件更新，多 worker 不会抢到同一任务；
  OCR 按 `OCR_CONCURRENCY=4` 起引擎池（每实例 2 线程），4 路 worker 可以喂满 4 个 OCR 槽。
  SQLite 连接 `busy_timeout=15000`；`process_job` 用 `expire_on_commit=False`，避免抽取期间
  读事务在写回时升级撞上 `database is locked`。拆进程部署可把
  `WORKER_IN_APP=false` 后起多个 `python -m app.workers.run`，认领逻辑同样安全。
- **实测**：`make batch-check` 启动临时 uvicorn（独立 SQLite，真实 OCR/拆分，工具层 mock），
  一次提交 50 张仓库素材：**总时长 135.86s**（目标 ≤180s）、单张 p50 4.98s / p90 7.5s、
  50 完成 0 失败、批量 CSV 307 行；报告写 `batch_report.md` / `batch_report.json`（本地产物）。
  2026-12-02 并发复测（SerpAPI 缓存回放 + 真实 OCR/拆分，`ELEMENT_SEARCH_STRATEGY=element`）：
  30 张留出集 **87.6s**（改前 239.7s）、p50 9.6s / p90 22.7s、0 失败；53 张 **162.3s**、
  p50 10.3s / p90 17.3s、0 失败。live 反查仍受 SerpAPI 额度限制。
- **限制**：批量只做「上传—检测—汇总—导出」，不做跨批次去重；批次记录本身不随 TTL
  清理（体积很小，保留用于对账）；素材被 TTL 清理后失败项只能重新上传。

## 飞书接入

- **接入方式**：默认长连接（WebSocket），本地无需公网地址；`FEISHU_LONG_CONNECTION=false`
  时改走公网回调 `POST /api/feishu/event`。两种方式共用 `app/feishu/events.py` 的同一条
  处理路径。
- **链路**：`im.message.receive_v1` → 验 Token / 签名 → `message_id` 幂等 →
  回执 → 下载资源 → 建 Job → worker 完成后推送卡片。
- **资源下载**：图片消息用 `type=image`，文件与视频消息统一用 `type=file`
  （飞书接口不接受 `media`，传了会返回 400）。
- **卡片**：复用 `pipeline/report.build_card`，链接由 `PUBLIC_BASE_URL` + HMAC 签名 token
  生成，默认 24h 有效。
- **多维表格（可选）**：配置 `FEISHU_BITABLE_APP_TOKEN` / `FEISHU_BITABLE_TABLE_ID`
  且应用有 `bitable:app` 权限时，任务完成后追加一条记录。
- **离线验收**：`FEISHU_MODE=mock` 把外发内容写到 `data/feishu_outbox.jsonl`。

## Verifier 与评测

- **Verifier**：只对 `0.4 ≤ confidence < 0.7` 的版权图像 / logo 信号做一次二次检索——
  bbox 外扩 20%（无 bbox 退化为整帧）→ 裁剪 → 2× 放大 → 同工具重搜。置信提升才合并，
  并把这一步写进证据。单素材最多 `VERIFIER_MAX_CALLS` 次。
- **消融开关**：`ABLATION_VERIFIER`、`ABLATION_PLANNER`（关闭后不做帧预算裁剪）。
  VLM 基线由 `app/eval/run_eval.py` 直接调用 `app/agent/vlm_baseline.py`，不受环境变量控制。
- **评测集**：`fixtures/eval.jsonl`，20 条（6 条植入 + 14 条干净，含对抗样本 `clean_bike`）。
  植入用例覆盖 logo、商标词、版权图像、公众人物四类；clean 用例覆盖通用文案与 AI 人像。
  它只服务 fixture replay：与 mock 同源，用来验证管线接线，不是模型质量基准。
- **两套报告**：
  - `make eval` → `eval_report.md`（**fixture replay**，`TOOLS_MODE=mock`，只验接线）；
  - `make eval-live` → `eval_live_report.md`（**live**，真实外部工具或本地 provider；
    外部 provider 缺凭证时写 BLOCKED，退出码 2，不生成任何指标）；
  - `make eval-live-offline` → 只跑不需要外部凭证的用例（本地图库 / 本地人脸 / OCR /
    商标词 / 政策），适合无凭证环境验证默认本地 provider 与离线规则。
- **live manifest**：`fixtures/eval/live_manifest.jsonl`，每条含 `split` / `clean` / `truth` /
  `required_tools` / `source` / `license` / `truth_source`。`truth_source=fixture` 明示真值来自
  mock 场景；合成文字卡与本地图库缩放副本由 `scripts/make_live_eval_set.py` 生成，
  不参与 mock 缓存。
- **元素拆分盲测**：`fixtures/eval_blind/manifest.jsonl` + `app/eval/blind.py`，
  本地 OCR + `split_frame`，同类型 + bbox IoU ≥ 0.3 一对一匹配；背景单独统计，
  主指标看前景召回/精确。两组代理集：
  - `make eval-blind`：12 条合成种子集，前景召回 100%、精确 76%，非文字前景 100%/100%，
    p50 ~1.8s；
  - `make eval-blind-real`：8 条 real-photo 合成布局（真实照片素材），前景 100%/69%，
    非文字前景 100%/100%，p50 ~2.2s。
  两组都**不是客户广告**；真实图按 `fixtures/eval_blind/README.md` 追加 manifest 后重跑。
- **公开案例代理集**：`fixtures/eval_blind/digitaling_public_ads/` 20 张数英公开项目页广告图
  （人物 / 电商 / 户外 / 静物 / 文字 + 1 张干净负例），`sources.json` 记录逐张来源；
  图片、预标注与标注表默认 `.gitignore`。人工填完 `manifest.jsonl` 的 `elements` 后运行
  `make eval-blind-digitaling`。它是他人品牌的公开广告，**不是客户授权素材**。
- **客户图流程**：图片放 `fixtures/eval_blind/customer/images/` → `make customer-import`
  生成 `customer_manifest.jsonl`（`elements` 留空）和预标注 → 人工填真值 →
  `make eval-blind-customer`。客户素材默认被 `.gitignore` 忽略，避免未授权内容入库。
- **GrabCut 速度**：`ELEMENT_GRABCUT_SIDE=512`、`ELEMENT_GRABCUT_ITERATIONS=2`；
  无种子 2 次迭代、有种子 3 次。real-photo p90 从 6.66s 降到 2.52s，指标不变。
- **匹配规则**：类别一致，且 ref 相同 / bbox IoU ≥ 0.3 / 时间重叠 ≥ 50% 之一。
- **报告**：`make eval` 输出三组对照（无 Verifier / 完整 / 关闭 Planner），
  含召回、精确、干净集误报、调用次数、成本、p50/p90，以及 Wilson 区间与局限说明。
  纯 VLM 基线是手工缓存、没有可定位证据，只放附录，不参与能力对比。

## 演示模式与 TTL 清理

- **演示缓存**：`DEMO_MODE=true` 时工具优先读 `fixtures/cache/<tool>/<sha256>.json`，
  缓存缺失才回落 `TOOLS_MODE` 的 mock / live。`scripts/make_demo_cache.py` 从 flat mock 生成。
- **回放**：`GET /demo` 列出六个场景（含 `stock_alamy` 与 `license_expiry` 两个高风险样本），`GET /demo/replay/{id}` 打开结果页。
  场景：高风险视频全链路、证据链与授权到期、干净占位素材、AI 球鞋素材、历史素材批量巡检。
- **证据快照**：演示 / mock 的 `ref_url` 指向 `fixtures/evidence/` 下的本地页面，
  由 `/evidence` 静态路由提供；页面显式标注「演示数据」，不使用不可达的示例域名。
  复核页与演示页把这类链接显示为「查看演示快照 / 演示快照」。
- **TTL**：上传素材默认保留 24h（`ASSET_TTL_HOURS`），清理任务每小时跑一次
  （`CLEANUP_INTERVAL_SECONDS`），删除素材记录、关联 Finding/Evidence/Detection/Job、
  素材文件、`extracted/<sha256>/` 与未被引用的旧授权文件；`fixtures/` 演示素材不删。
- **部署**：`docker compose up --build`。app 服务设 `WORKER_IN_APP=false`，worker 服务
  运行 `python -m app.workers.run`，两者共用 `./data`。

## 延迟与彩排

`make verify-8` 会启动真实服务，预热 OCR/ASR 后采样：图片 5 次、15s 视频 3 次，
再跑评测与五场景回放。参考结果（mock 工具层）：

- 图片 p50 **1.04s** / p90 1.17s（目标 <20s）
- 15s 视频 p50 **9.71s** / p90 9.88s（目标 <60s）
- 干净集 P0/P1 误报 **0/9**；植入集 P0/P1 命中 4/4（Phase 8 验收时评测集为 11 条）

## 验收命令

| 命令 | 说明 |
| --- | --- |
| `make verify-0` … `make verify-8` | 按阶段验收，等价于对应的 `make pN` / `make eval` |
| `make p0` | 上传样例图，断言 5 秒内产出卡片 |
| `make p1` | 上传 15s 视频，断言关键帧、OCR 文本、ASR 转写 |
| `make p2` | 断言图搜 P0 / 名人 P1 / BGM P2；干净素材零 P0/P1 |
| `make p3` | 商标词 / 政策 / logo 单测 + 端到端植入命中 |
| `make p4` | 三份授权书状态 + 挂接素材 + 复核动作落库 |
| `make p5` | 飞书事件 mock 回环：验签、幂等、回执、卡片、复核链接 |
| `make eval` | 跑评测集，生成 `eval_report.md` / `eval_report.json` |
| `make demo` | 离线回放六个演示场景 |
| `make p8` | 全量单测 + 延迟 / 误报 / 彩排 |
| `make cleanup` | 手动执行一次 TTL 清理 |
| `make test` / `make lint` / `make run` | 单测 / ruff / 开发服务器 |

Windows 上 make 通过 winget 安装（`ezwinports.make` 4.4.1）；PATH 未刷新时用
`.venv` 内的 python 执行等价命令。

## 已知限制

- 工具层默认离线：`IMAGE_SEARCH_PROVIDER=local_library` + `SERPAPI_CACHE_ONLY=true`
  不联网、不耗额度；联网时显式改 `auto`/`serpapi` 并设 `SERPAPI_CACHE_ONLY=false`。
  `CELEBRITY_PROVIDER=local` 只检测人脸不识别身份。
  Google Vision / AWS Rekognition 仍待真实凭证验证。
- 本地图库依赖用户提供图片：只命中 `fixtures/library/index.json` 登记过的图；
  新增图片后需运行 `scripts/make_local_library.py` 重算 pHash。
- 品牌词表是 56 条演示子集（目标 ≥500）；仅 Nike 注册号经核对，其余无注册信息、最高 P2。
  政策条款为演示摘录，对外引用前须逐条核对官方原文与生效日期。
- logo 的 CLIP 向量库未随仓库分发（需品牌 logo 图片与 `.[clip]` 依赖）；VLM 候选品牌
  复核尚未接入。
- 商标词 P0 需要「high-tier 品牌 + 注册信息 + 同品类上下文」，而 Campaign 目前没有品类
  字段，所以商标词仍最高 P1；政策信号统一 P3。
- 干净素材 `clean_ai.png` 当前只有 1 条 P3（水印触发的 AI 标注义务提示），无 P0/P1。
- 名人 live 只送第一张人脸。BGM / 版权图像的升降级依赖人工挂接授权记录；未挂接时按原
  工具规则定级。
- 授权书字段抽取针对固定标签行模板；自由格式 / 手写 / 印章文件需要 `LEDGER_LLM_ENABLED`
  或人工补录。
- 卡片为 card 1.0 结构；多维表格未配置时静默跳过。
- 复核链接指向 `PUBLIC_BASE_URL`，演示前需改成可访问的地址。
- 评测集 20 条（P0 下限），仍低于 PROMPT §15 的 40–60 条目标；分类别多数 n≤2，
  precision/recall 只作计数参考。
- live 评测集 14 条，其中 5 条覆盖本地图库 / 本地人脸；样本仍小，只说明这些用例跑通，
  不是稳定指标。本地图库只匹配已登记条目，本地人脸不识别身份。
- Verifier 在 mock 下不会提升置信（同一分镜命中同一缓存），真实收益需 live 凭证。
- ASR 首次运行需要网络下载模型；离线环境需提前准备 `ASR_MODEL_DIR`。
- `Dockerfile` / `docker-compose.yml` 未在本机实际构建运行，只做了静态校验。
- `batch_scan` 是预置结果的汇总回放，不是对历史素材库重跑流水线。
- app 与 worker 共用 SQLite（WAL），仅支持单机；多 worker 需把任务认领改为条件更新。
