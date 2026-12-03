"""应用配置。所有密钥只从环境变量 / .env 读取，键名见 .env.example。"""

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # LLM
    anthropic_api_key: str = ""

    # 飞书
    feishu_enabled: bool = False
    feishu_app_id: str = ""
    feishu_app_secret: str = ""
    feishu_verification_token: str = ""
    feishu_encrypt_key: str = ""
    feishu_bitable_app_token: str = ""
    feishu_bitable_table_id: str = ""
    # live | mock：mock 写 DATA_DIR/feishu_outbox.jsonl，用于离线验收
    feishu_mode: str = "live"
    feishu_domain: str = "https://open.feishu.cn"
    # 长连接（WebSocket）模式；关闭后走公网回调 /api/feishu/event
    feishu_long_connection: bool = True
    # 卡片里复核链接的前缀；长连接模式下没有请求头可推导，必须显式配置
    public_base_url: str = "http://127.0.0.1:8000"

    # Google Cloud Vision
    google_application_credentials: str = ""
    google_cloud_project: str = ""
    # API key 与 service account 二选一；都没有时图搜降级，不阻塞
    google_vision_api_key: str = ""

    # ACRCloud
    acrcloud_host: str = ""
    acrcloud_access_key: str = ""
    acrcloud_access_secret: str = ""

    # AWS Rekognition
    aws_access_key_id: str = ""
    aws_secret_access_key: str = ""
    aws_region: str = "us-east-1"

    # 可选服务（P1/P2）
    sightengine_api_user: str = ""
    sightengine_api_secret: str = ""
    hive_api_key: str = ""
    whatfontis_api_key: str = ""
    ngrok_authtoken: str = ""

    # 应用
    app_hmac_secret: str = "dev-only-change-me"
    demo_mode: bool = False
    database_url: str = "sqlite:///./data/adsentry.db"
    data_dir: Path = Path("./data")
    fixtures_dir: Path = Path("./fixtures")
    max_upload_mb: int = 200
    budget_per_asset_usd: float = 0.25
    review_token_ttl_hours: int = 24
    # 素材 TTL 与清理任务（PROMPT §14）
    asset_ttl_hours: float = 24.0
    cleanup_interval_seconds: float = 3600.0
    # 单进程开发时 app 内自带 worker；docker-compose 拆进程时 app 关闭它
    worker_in_app: bool = True
    # app 内并行 worker 数。OCR 按 OCR_CONCURRENCY 起引擎池（每槽独立实例），
    # 拆分 / 检索 / 写库也并行；4 路 worker 才能喂满 4 个 OCR 槽。
    worker_concurrency: int = 4
    # 单次批量上传的文件数上限
    batch_max_files: int = 100

    # 外部工具超时（秒），PROMPT.md §7
    timeout_image_search: float = 8.0
    timeout_music: float = 10.0
    timeout_celebrity: float = 8.0

    # 抽取层（Phase 1）。extract_enabled=false 时流水线跳过抽帧/OCR/ASR，
    # 用于 Phase 0 验收与不需要抽取的测试。
    extract_enabled: bool = True
    ffmpeg_bin: str = ""
    ffprobe_bin: str = ""
    ocr_engine: str = "auto"  # auto | paddle | rapidocr | none
    ocr_lang: str = "ch"
    # OCR 引擎池：池大小决定同时识别几张图，每实例线程数控制单张占用。
    # 10 核机器实测 4 槽 × 2 线程吞吐约为串行 2 倍；槽位之间不共享引擎实例。
    ocr_concurrency: int = 4
    ocr_intra_threads: int = 2
    asr_enabled: bool = True
    asr_model_size: str = "small"
    asr_compute_type: str = "int8"
    asr_model_dir: Path = Path("./data/models")
    # 为空用官方端点；国内网络默认走 hf-mirror（只影响 whisper 权重下载）
    hf_endpoint: str = "https://hf-mirror.com"
    scene_threshold: float = 27.0
    scene_min_len: int = 15
    max_frames: int = 12

    # 工具层（Phase 2）。mock 读 fixtures/cache/<tool>.json；live 走真实 API；
    # auto 在凭证齐全时走 live，否则回本地/mock（PROMPT §18：先 mock 再接真）。
    tools_enabled: bool = True
    tools_mode: str = "mock"
    # 整图反查与抽取并行：图片且图搜为 live 时，在 OCR/拆帧期间预取整图结果
    prefetch_image_search: bool = True
    # 本地平替：不依赖外部凭证/网络；auto/live 时优先走本地实现
    celebrity_provider: str = "local"  # local | aws | off
    # 默认离线 local_library；联网时显式改 auto（有 key 走 SerpAPI）或 serpapi
    # auto|local_library|google|serpapi|baidu_qianfan|baidu_image_search|off
    image_search_provider: str = "local_library"
    # 网页端图搜设置（provider + 各 provider 的 key）；默认放在 data/ 下，不入库
    image_search_settings_file: Path = Path("./data/image_search_settings.json")
    local_library_index: Path = Path("./fixtures/library/index.json")
    local_library_max_distance: int = 8
    # SerpAPI Google Lens：上传本地图 → image_id → 搜索。
    # 默认只回放录制样例（不联网、不耗额度）；SERPAPI_CACHE_ONLY=false 才实时调用。
    serpapi_api_key: str = ""
    serpapi_cache_dir: Path = Path("./fixtures/cache/serpapi")
    serpapi_text_cache_dir: Path = Path("./fixtures/cache/serpapi_text")
    official_site_allow_live: bool = False
    official_site_auto_check: bool = True
    official_site_auto_max_pages: int = 3
    official_site_auto_max_images: int = 12
    serpapi_cache_only: bool = True
    serpapi_hl: str = "zh-cn"
    # Google Lens 实测单图上传+搜索 6–9s；8s 的通用超时会误杀（盲测 15 张失败 5 张）
    serpapi_timeout: float = 20.0
    # 仅用于元素页提示「最近一小时已发起 N 次」，不做硬限流
    serpapi_hourly_limit: int = 50
    # Google Lens exact_matches 第二遍：off|whole|all；每次多耗 1 次搜索额度。
    # whole=只对整图检索开启；all=整图与元素检索都开启。
    serpapi_exact_pass: str = "off"
    # 百度千帆智能识图（全网反查）；key 形如 bce-v3/ALTAK-…
    qianfan_api_key: str = ""
    qianfan_secret_key: str = ""
    qianfan_timeout: float = 20.0
    # 百度智能云「图像搜索」AK/SK（自建图库检索，不是全网反查）
    baidu_image_search_ak: str = ""
    baidu_image_search_sk: str = ""
    baidu_image_search_timeout: float = 20.0
    # ORB 局部特征复核（默认 off）：抓 Top-N 命中缩略图做同图验证，只升级不下调。
    # 缩略图缓存在 ORB_CACHE_DIR，重复演示不再联网。
    orb_verify: bool = False
    orb_verify_max_matches: int = 3
    orb_verify_fetch_timeout: float = 4.0
    orb_cache_dir: Path = Path("./data/orb_cache")
    tool_image_frames: int = 6
    tool_celebrity_frames: int = 3
    tool_music_windows: int = 3
    music_window_seconds: float = 10.0
    celebrity_min_confidence: float = 0.80
    # 本地 Haar 人脸误报验证：肤色占比 / 双眼 / 贴边三者至少一项通过才保留。
    # Haar 本身没有置信度，水花、纹理、边缘图案会被误判成人脸；30 张留出集
    # 实测 52 个框里 8 个肤色≈0（HONOR 水花图已肉眼确认是假脸）。
    celebrity_face_verify: bool = True
    celebrity_face_min_skin: float = 0.02
    celebrity_face_min_eyes: int = 2
    celebrity_face_edge_margin: float = 0.004

    # 词表与政策 RAG（Phase 3）
    watchlists_dir: Path = Path("./data/watchlists")
    tool_logo_frames: int = 3
    logo_clip_top_k: int = 5
    logo_clip_min_score: float = 0.80
    # OCR 品牌行 → logo 锁定区（app/pipeline/logo_text.py）。规则用 17 条代理集标定：
    # 命中 12/23 个 logo 真值、误报 1；纯图形标 OCR 读不到字，需要视觉模型才能补。
    logo_brand_lexicon: str = ""  # 额外品牌词表 JSON；为空只用内置常见品牌
    logo_text_min_share: float = 0.25  # 品牌 token 占行内正文比例下限
    logo_lockup_grow_ratio: float = 5.0  # 同带相邻 OCR 行并入锁定区的最大间距（行高倍数）
    logo_lockup_min_height_ratio: float = 0.70  # 相邻行高度下限（种子行高倍数），挡住小字号 Slogan
    logo_text_expand_up: float = 1.0  # 锁定区向上扩行高倍数（纳入 11.11 等图形）
    logo_text_expand_down: float = 0.5
    # 可选 CLIP 视觉复核：强梯度候选 + 固定 prompt 零样本分类，补 OCR 读不到字的图形 logo。
    # 默认 int8 视觉模型（约 89MB，make fetch-logo-clip），不进仓库；默认 off，失败自动跳过。
    # prompt 嵌入由 int8 文本编码器生成，配 int8 视觉模型打分更稳（fp32 视觉会明显多报）。
    # 17 条代理集标定：阈值 0.6 + 边缘带候选 → 净新增 4 个 logo 真值、2 个误报。
    logo_clip_mode: str = "off"  # off | candidates
    logo_clip_model: Path = Path("./data/models/clip_vit_b32_vision_quantized.onnx")
    logo_clip_threshold: float = 0.6
    logo_clip_max_candidates: int = 10
    logo_clip_threads: int = 0
    # 拉丁词模糊匹配的最小长度：短词（bike/nike）只允许精确匹配，避免误报
    trademark_fuzzy_min_len: int = 6
    # 广告合规离线词表：内置绝对化用语/医疗功效/平台禁词；可用 JSON 追加，
    # 格式 [{"term": "...", "severity": "hard|soft", "note": "..."}]。
    claims_lexicon: str = ""
    policy_top_k: int = 3
    # 自动产出提示的 BM25 阈值；直接检索（评测/演示查询）可显式放宽
    policy_min_score: float = 8.0

    # 授权台账（Phase 4）。默认走规则解析；开启后用 LLM 补空字段，失败自动回退。
    ledger_llm_enabled: bool = False
    ledger_llm_model: str = "claude-opus-5-5"

    # 元素拆分与逐元素反查（FDE-01）
    elements_enabled: bool = True
    # 视频每个素材只拆前 N 个关键帧；图片固定 1 帧
    element_max_frames: int = 1
    element_max_per_frame: int = 12
    element_search_enabled: bool = True
    element_search_top_k: int = 10
    # 快速模式的元素级来源在 job 完成后后台执行；这里控制并发资产数
    postprocess_workers: int = 2
    # live 元素检索并发数；local/mock 仍串行（pHash 已足够快）。并发时每个元素
    # 使用独立 Session，避免跨线程共享 SQLAlchemy Session。
    element_search_concurrency: int = 4
    # 快速模式（附录 C）：整图反查 1 次 → 本地 ORB 把来源归属到元素 → 只对
    # 没归属上的产品/人物/logo 补搜最多 N 个。element=每个元素独立外部检索。
    # manual（默认）：整图反查和本地 ORB 归属仍自动，外部元素补搜全部人工确认。
    element_search_strategy: str = "manual"  # manual | fast | element
    element_fast_candidates: int = 8
    element_fast_attribute_top: int = 3
    element_fast_targeted: int = 2
    element_fast_target_kinds: str = "product,person,logo"
    element_suggest_max: int = 8  # 人工补搜建议最多列几个
    element_fast_fetch_timeout: float = 4.0
    # 候选图 URL 不可达（gstatic 等）时，从来源页抽 og:image/<img> 兜底；
    # 只对前 N 条候选做，避免把快速模式拖成官网文本通道。
    element_fast_page_fallback: int = 4
    element_fast_page_images: int = 2
    # 元素框占画面比例超过阈值时不再独立检索：裁剪已接近整图，结果会和整图重复。
    element_person_max_search_area: float = 0.50
    element_product_max_search_area: float = 0.70
    # 产品组件最小前景面积：低于该值不输出产品主体，避免把水花/碎片当产品；
    # 元素页会提示「未识别出产品主体」。按 mask 面积计，不是 bbox 面积。
    element_product_min_area: float = 0.01
    # 精度优先：自动 OCR 文字块最小 bbox 面积（占画面）。低于该值多为长句
    # 拆开的碎片/包装小字，17 条代理集上砍掉可显著提精确；人工文字不受影响。
    element_text_min_area: float = 0.004
    # 精度优先：自动装饰元素默认不输出（17 条代理集 3 个预测 0 命中）；
    # 人工添加的装饰元素不受影响，需要召回时可显式打开。
    element_emit_decoration: bool = False
    # GrabCut 工作分辨率上限；只影响拆分速度，不改变落盘原图
    element_cutout_max_side: int = 640
    element_grabcut_side: int = 512
    element_grabcut_iterations: int = 2
    element_grabcut_seed: int = 12345
    # 可选 BiRefNet 抠图（模型文件存在时生效，缺失/失败自动回退 GrabCut）。
    # off=不用；cutout=仅优化已发现元素的软边 alpha（bbox 不变）；split=替换整图前景分割。
    # 实测 split 在 17 条代理集上 bbox 指标无提升、p50 4.1s→8.8s，故默认 off。
    # 下载：make fetch-matter（约 224MB，不进仓库）
    element_matter_mode: str = "off"  # off | cutout | split
    element_matter_model: Path = Path("./data/models/birefnet_lite.onnx")
    element_matter_input_side: int = 1024
    element_matter_threads: int = 0  # 0=onnxruntime 自动
    # 前景占比超出范围视为抠图失败，回退 GrabCut
    element_matter_min_ratio: float = 0.003
    element_matter_max_ratio: float = 0.92
    element_matter_warmup: bool = True
    # 人物补检：OpenCV HOG 行人检测（无模型、离线）。前景连通域常把并排人物并成一块，
    # HOG 直接给人体框。17 条代理集标定：权重 ≥0.5 且 50% 落在前景 → person 命中 5→9，
    # 单图约 +0.5 个误检、耗时约 0.06s，故默认开启。
    element_person_hog: bool = False
    element_person_hog_min_weight: float = 0.5
    element_person_hog_min_coverage: float = 0.5
    element_person_hog_max: int = 4
    # 可选 CLIP 类型纠正：复用 logo 视觉模型的零样本能力，把 product/decoration/other
    # 组件按 {logo, product, decoration} 重新归类（需 make fetch-logo-clip 的模型）。
    # 17 条代理集：+2 命中、不新增预测框；默认 off。
    element_clip_kind_mode: str = "off"  # off | candidates
    element_clip_kind_threshold: float = 0.5
    # 可选千问 VL 元素提案（DashScope OpenAI 兼容接口）：大模型看图输出语义框，
    # 只补启发式没覆盖的人物/产品/纯图形 logo；框仍由 GrabCut 出轮廓，不替代拆分。
    # supplement=只收与现有元素 IoU < ELEMENT_VLM_SUPPLEMENT_IOU 的新框；primary=全收。
    # 额度保护：默认只回放 fixtures/cache/qwen_vl/ 里已录制的样例，不联网、不耗 token；
    # 录制用 scripts/record_qwen_vl_sample.py --live（需要 DASHSCOPE_API_KEY）。
    element_vlm_mode: str = "off"  # off | supplement | primary
    element_vlm_model: str = "qwen-vl-max"
    element_vlm_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    dashscope_api_key: str = ""
    element_vlm_cache_dir: Path = Path("./fixtures/cache/qwen_vl")
    element_vlm_cache_only: bool = True
    element_vlm_timeout: float = 30.0
    element_vlm_max_elements: int = 10
    element_vlm_supplement_iou: float = 0.3
    element_vlm_max_side: int = 1024
    # 只采纳这几类 VLM 框：17 条代理集逐条分析，文字/水印/其他类 0 命中、装饰 1 命中
    # 但 6 个误报，故默认只收人物/产品/logo；改为空字符串表示不限制。
    element_vlm_kinds: str = "person,product,logo"
    # 对 VLM 新增框做 GrabCut 贴边的上限（按面积从大到小）；0=只保留矩形。
    # 每个贴边约 0.3s，实测贴边 2 个让 17 条集 p50 6.8→7.4s；全部贴边会到 20.5s。
    element_vlm_refine_max: int = 2
    # 可选 FastSAM-s 实例提案（ONNX，约 47MB，AGPL-3.0，仅比赛演示/研究用）。
    # 吸收「先提案、后分类」思路：FastSAM 只给类别无关实例框，类型交给 CLIP。
    # refine=用同类别实例框替换现有粗框并补空槽；supplement=只补空槽。默认 off。
    # 下载：make fetch-fastsam
    element_fastsam_mode: str = "off"  # off | refine | supplement
    element_fastsam_model: Path = Path("./data/models/fastsam_s.onnx")
    element_fastsam_conf: float = 0.3
    element_fastsam_iou: float = 0.6
    element_fastsam_max_props: int = 40
    element_fastsam_min_ratio: float = 0.002
    element_fastsam_max_ratio: float = 0.85
    element_fastsam_clip_threshold: float = 0.4
    element_fastsam_kinds: str = "person,product,logo,decoration"
    element_fastsam_supplement_iou: float = 0.3
    element_fastsam_max_elements: int = 4
    element_fastsam_threads: int = 0
    # 产品框精修：产品候选框退化（面积 > 0.40）时，用 FastSAM 实例 + CLIP 分类
    # 找框内最大的 product 候选替换。只替换一个框、不新增元素；模型缺失跳过。
    # 17 条代理集实测：10/15/16/18 由漏检变命中，11/13/14 保持。
    element_product_refine: bool = True
    element_product_refine_area: float = 0.40
    element_product_refine_very_large: float = 0.60
    element_product_refine_contain: float = 0.60
    element_product_refine_contain_large: float = 0.80
    element_product_refine_min_area: float = 0.03
    element_product_refine_max_area: float = 0.60
    element_product_refine_min_prob: float = 0.40
    # 精修框必须覆盖原产品框的比例：只允许「把粗框收细」，不允许换成半辆车
    element_product_refine_min_coverage: float = 0.70
    # 元素风险阈值：图库来源 / 其他来源的高风险相似度，以及中风险下限
    element_high_stock_similarity: float = 0.80
    element_medium_similarity: float = 0.60

    # 消融与评测（Phase 6，PROMPT §10）
    ablation_verifier: bool = True
    ablation_planner: bool = True
    verifier_max_calls: int = 3


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
