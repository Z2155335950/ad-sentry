# 技术决策记录

按时间倒序，「决策 / 原因 / 影响」。与 PROMPT.md 冲突时以 PROMPT 为准。

## D069 接入 FastSAM-s 实例提案，但默认 off（实测无净增益）

- 决策：新增 `app/pipeline/fastsam.py`，用 FastSAM-s ONNX（47MB，权重来自
  Ultralytics FastSAM，AGPL-3.0，仅比赛演示/研究用；`make fetch-fastsam`
  下载到 `data/models/`，不进仓库）产出类别无关实例框与 256×256 实例 mask，
  类型交给现有 CLIP（`logo_clip.score`）。`ELEMENT_FASTSAM_MODE=off|refine|supplement`
  默认 `off`；refine 用同类实例框替换现有粗框并补空槽，supplement 只补空槽；
  `ELEMENT_FASTSAM_MAX_ELEMENTS=4` 限制每帧采纳量，避免逐个重算全尺寸
  轮廓/抠图。同一张图在一次拆分里只推理一次；人工框选以实例框 IoU 匹配
  近似 SAM box prompt，失败回退 BiRefNet / GrabCut。
- 原因：元素拆分 30% 权重，手写 GrabCut/HOG 启发式是自造轮子；FastSAM 的
  「先提案、后分类」是成熟做法，单图 0.3–0.75s、CPU 可跑。但 17 条代理集
  实测（VLM supplement 基线 66/103、64.1%/46.8%）：类别无关提案覆盖 31–40/58，
  接入 CLIP 后 supplement 68/103（66.0%）/ 精确 43.0% / p50 6.43s，refine
  68/103（66.0%）/ 42.8% / p50 7.14s；召回 +2 但精确 −4。因此不做默认路径，
  保留为可选的实例 mask / 人工框选贴边 / 演示能力。
- 影响：默认链路与指标不变；开启后单图增加 FastSAM 推理与一次 CLIP 批次；
  模型缺失、CLIP 缺失或推理失败一律静默回退，不阻塞拆分。

## D068 ORB 匹配连线图：把「相似」变成可看的证据

- 决策：新增 `GET /api/elements/{id}/match-visual?url=`。来源列表存的是页面
  URL，后端先抓页面、抽 og:image/`<img>`（复用 `fetch.fetch_text` 与
  `official_site.extract_image_urls`），再逐张与元素裁剪做 ORB + RANSAC，
  取内点最多的一张用 `cv2.drawMatches` 画并排连线图返回 PNG；元素页每条
  http(s) 来源旁新增「匹配连线图」链接。
- 原因：证据链目前只有来源 URL 与映射/计算相似度，评委与法务无法快速判断
  「相似是否可信」；ORB 内点连线是最直观的局部特征证据，且完全复用现有
  `features.py`（ORB + 单应性）与 SSRF 安全抓取，不新增依赖。
- 影响：按需实时抓取（1 个页面 + 最多 5 张图，结果缓存 1 小时），失败或
  特征不足返回 404；不改数据库结构；本地 `/evidence` 演示来源不显示入口。

## D067 官网复核命中写入 ElementMatch，official 定为中风险

- 决策：`official-check` 命中 same/partial 时写一条 `ElementMatch`
  （`provider=official_site`、`domain_kind=official`、full 0.90 / partial 0.80，
  note 含 ORB 内点、命中图片与查询），重跑先删该元素旧的 official_site 行；
  无命中或检索报错时清理旧行（报错不动）。`element_risk._match_chain` 对
  `official` 单独定级：full/partial/page/similar 且相似度达中风险阈值 → 中风险，
  文案提示确认是否本品牌授权素材；元素页写入后自动刷新。
- 原因：官网复核需要成为可追溯证据（风险链与 CSV），而不是一次性面板；
  品牌官网是本品牌自己发布的来源，按「公开网络同图」判高风险会把品牌自己的
  素材标成高风险，属于误报。
- 影响：官网页 URL 与 ORB note 进入 CSV「来源链接/判定依据」；partial 0.80
  也按中风险展示；重复复核会覆盖旧行，不会累积；仍需要品牌/关键词输入。

## D066 官网复核进元素页：手动入口、默认回放、不写库

- 决策：元素卡片提供「官网复核（文本检索 + ORB）」面板，调用
  `POST /api/elements/{id}/official-check`（`brand`/`terms`）。品牌留空时用
  元素与同素材标签经 `brand_domains.find_brands` 推断；品牌没有官网根域时
  返回 400。后端固定自然查询 + 域名族过滤 + 页面 ORB，
  `OFFICIAL_SITE_ALLOW_LIVE` 默认 false，只回放已录制查询，结果不写
  `ElementMatch`、不自动改风险与 CSV。
- 原因：文本通道已证明能给出同图级证据（茶姬 600/600），但需要品牌与
  活动词输入，且自动识别/自动触发会引入额度和误报；先以人工复核入口验证
  UX 与证据展示，再决定是否持久化。
- 影响：手动通道不计入自动盲测口径；实时检索每查询 1 次额度，需显式打开
  `OFFICIAL_SITE_ALLOW_LIVE=true`；下一步可把同图/部分同图结果写成
  `ElementMatch` 并进入风险链与 CSV。

## D065 品牌官网文本通道：自然查询 + 域名族过滤 + ORB 同图核验

- 决策：新增 `app/tools/official_site.py`。用品牌+活动词做文本检索（Google
  `site:` 或自然查询、百度），结果按 `brand_domains` 官网域名族过滤，抓页面
  并用 `features` 的 ORB 阈值核验图片；文本查询、页面 HTML、图片三级缓存，
  默认只回放、`--live` 每次 1 次 SerpAPI 额度。`fetch.fetch_text` 增加 SSRF
  安全的 HTML 抓取（2MB 上限）。`scripts/eval_official_site.py` 为盲测入口。
- 原因：中文品牌官网在图片索引里缺口明显（安踏 Lens 0/15、文本 site: 也 0），
  但直接抓真值页 ORB 可达 600/600，说明「核验」不是瓶颈、「发现」才是；
  Google `site:`+中文词会异常收窄，自然查询再按域名族过滤更稳。
- 影响：通道需要品牌与活动词输入（OCR/Lens 常为空）；SPA 官网（小米）页面
  抽图失效；尚未接入产品 pipeline，下一步在元素页提供「官网复核」或自动触发。

## D064 品牌官网域名族：子域/地区站算官方，Top-10 保留、官方置顶

- 决策：新增 `app/tools/brand_domains.py`，用 `logo_text.SEED_BRANDS` 的别名认品牌
  （OCR、元素标签、Lens guess 都可作输入），内置常见品牌的官网根域（含地区站），
  子域按域名标签自动覆盖。SerpAPI 归一化与元素入库时把命中品牌官网的条目
  `domain_kind=official`（界面「品牌官网」，note 标注）；`ELEMENT_SEARCH_TOP_K`
  默认 5→10，排序改为「官方优先、再按相似度」，元素页同口径。盲测
  `app/eval/serpapi_blind.py` 增加 `family_hit/family_rank/family_hits`，
  默认 Top-10 并同时报告严格主机与域名族两个口径。
- 原因：15 张公开图盲测里官方来源常在结果里但排名 6–36，且霸王茶姬 3 张的官方页
  是 `chagee.us` / `vn.chagee.com` / `global.chagee.com`，严格主机比对误判为 0。
  离线回放：严格 Top-5 6/15，品牌族 Top-5 9/15，品牌族 Top-10 11/15。
- 影响：产品只改来源分类与排序，不改风险相似度阈值；域名族命中未做 ORB
  图片同一性核验，只能算高置信线索。未收录根域的中文品牌仍靠严格比对；
  安踏 2 张是索引缺口（结果里没有任何官方域名），需文本检索通道补。

## D063 ORB 局部特征复核：只升级不下调，缩略图缓存 + SSRF 防护

- 决策：新增 `app/tools/features.py` 与 `app/tools/fetch.py`，`ORB_VERIFY=true` 时
  `websearch.live_search` 对 Top-3 命中抓原图/缩略图，做 ORB + BFMatcher ratio test
  + RANSAC 单应性；内点 ≥30 且内点率 ≥30% 升 `full`（相似度 ≥0.90），内点 ≥12 且
  ≥15% 升 `partial`（≥0.80），只升级不下调，note 写内点/内点率；缩略图按 URL 哈希
  缓存在 `ORB_CACHE_DIR`。抓取只允许公网 http/https，5MB、重定向逐跳校验，
  getaddrinfo 与 httpx 都加守护线程总超时（httpx 多 IP 重试实测可拖到 48s）。
  `websearch.search_image` 与 `elements.search_element` 的 input_hash 带 `orb=0/1`。
- 原因：visual 通道只能定 P2、相似度是映射值；exact 的 `google.com/goto` 无法
  恢复真实域名。ORB 能给出计算相似度与「同一张图」证据，是赛题点名的局部特征
  匹配，且只用 OpenCV、不耗额度。
- 影响：真实数据验证（数英原图 URL）：同图 600 内点 / 内点率 1.0，异图 0 命中。
  默认 off；本机 gstatic 缩略图连接超时、SerpAPI exact 代理缩略图 404，现有
  SerpAPI 缓存无法复核，需要可直达的原图/缩略图源；开启后每个搜索调用最多抓
  3 张图，单张 4s 总超时，元素多时要注意 15s 预算。技术创新自评 6.5→**6.8**，
  总分 66.2→**66.5**。

## D062 Google Lens 精确匹配第二遍：exact→full、独立缓存、默认只对整图

- 决策：新增 `SERPAPI_EXACT_PASS=off|whole|all`（默认 off）。开启后
  `websearch.live_search(scope="whole")` 在 visual 搜索之外，用同一个 `image_id`
  再查一次 `type=exact_matches`；结果写独立缓存 `<sha256>.exact.json`，与现有
  visual 样例互不覆盖。精确命中映射为 `full`，并带 note「Google Lens 精确匹配
  （像素级重复）」，元素风险链与整图证据文案都会展示这条 note。
  `whole` 只对整图开（每图 +1 次额度），`all` 连元素检索一起开（每元素 +1 次）；
  `search_cost_usd(exact=True)` 按两次搜索记账，ToolCache 的 input_hash 带
  `exact=0/1`，避免开关切换读到旧结果。
- 原因：15 张公开图盲测显示 visual 通道的官方来源命中只有 40%、全部只能定 P2；
  而 exact_matches 返回像素级重复，是「已知侵权测试图」最直接的来源证据。先做
  exact 能用现有 SerpAPI key 和额度，不需要新凭证，也不改变 visual 链路。
- 影响：华为 Mate90 主视觉冒烟（1 次额度，剩 225）返回 **12 条精确匹配、官方
  发布页第 1、5.75s**；报告见本文件变更记录。限制：不少 exact 结果给的是
  `google.com/goto` 跳转链接，域名分类只能算 unknown，需要后续解析或本地特征
  复核；品牌官方图被精确命中时会标高风险，属于「同一张图出现在公开网络，需人工
  核对授权」的信号，不是侵权结论。默认 off、默认只对整图，避免 12 元素×2 次额度
  的批量开销。
- 追加实测（2026-12-01）：15 张 exact 盲测（共 15 次额度）Top-5 主机命中
  **6/15（40%）**、页面 3/15（20%），与 visual 的 40%/27% 基本持平；exact 共
  2614 条、anta 2 张 0 条；单图最多几百条，因此 `merge_exact` 只取前 10 条
  （`EXACT_MERGE_LIMIT`），避免挤占 visual。结论：exact 的价值是 full 证据，
  不是覆盖提升，默认保持 off。

## D061 批量上传用独立 Batch/BatchItem 表，worker 并发靠条件更新认领

- 决策：新增 `app/api/batch.py` 与 `templates/batch.html` / `batch_status.html`。
  `POST /api/upload/batch` 一次收多文件（默认上限 100），每个文件一行 `BatchItem`
  （原始文件名、job/asset、文件级错误）；`GET /api/batch/{id}` 按素材汇总状态与 P0–P3
  计数；失败项可 `POST /retry` 重新排队；`GET /api/batch/{id}/export.csv` 导出批量 CSV。
  `Batch`/`BatchItem` 建独立新表，不改既有表（SQLite `create_all` 不会 ALTER）。
  `claim_next_job` 改为 `UPDATE ... WHERE id=? AND status='queued'` 条件更新，
  新增 `WORKER_CONCURRENCY=2` 在 app 内起多个 worker 循环，SQLite 连接加 `busy_timeout`。
- 原因：赛题明确要求批量上传与批量 CSV，原实现只有 `demo_batch` 预置回放；离线压测显示
  串行 50 张 205s 超时、2 进程 155s 通过，所以必须做真并发；但 OCR 引擎有全局锁
  （paddle 非线程安全），完全并行不现实，2 个 worker 让拆分/检索与另一张图的 OCR 重叠即可。
- 影响：`make batch-check`（临时服务 + 独立库，真实 OCR/拆分，工具层 mock）实测 50 张
  **135.86s**（目标 ≤180s）、单张 p50 4.98s / p90 7.5s、0 失败、批量 CSV 307 行；
  新增 6 条单测，全量 242 passed、ruff 全绿。浏览器验证批次页进度/筛选/元素入口，
  无失败时重试按钮隐藏。素材被 TTL 清理后失败项只能重新上传；批次记录不随 TTL 清理。

## D060 千问 VL 元素提案：只出框、只补空、录制回放

- 决策：新增 `app/tools/qwen_vl.py` 与 `scripts/record_qwen_vl_sample.py`，
  `ELEMENT_VLM_MODE=supplement|primary`（默认 off）时让 DashScope 的千问 VL 看图输出
  `{type,label,bbox}`。supplement 只收与现有元素（背景除外）IoU <0.3 且不被同类框包含的
  新框；primary 全收后交给 `_dedupe`。默认只采纳 person/product/logo
  （`ELEMENT_VLM_KINDS`），文字/水印留给 OCR；VLM 新增框默认只给面积最大的 2 个做
  GrabCut 贴边（`ELEMENT_VLM_REFINE_MAX=2`）；CLIP 类型纠正跳过 `auto:vlm` 候选。默认
  `ELEMENT_VLM_CACHE_ONLY=true` 只回放 `fixtures/cache/qwen_vl/<sha256>.json`，未录制
  返回不可用、不联网、不耗 token；录制必须显式 `--live`。提示词按千问 VL 原生习惯要求
  0–1000 归一化坐标，解析器 ≤1000 按网格、>1000 按像素、≤1.5 按 0–1；缓存保留原始
  响应，解析规则升级后可重算。
- 原因：17 条代理集 50 个非背景漏检里 38 个没有框，恰好是语义模型强、几何启发式弱的区域；
  纯图形 logo 靠 OCR 词表只能到 43%。但 VLM 只给粗框、不出 mask，且结果不完全稳定，
  直接替代拆分会把「可复现」和 15s/图 的约束打穿，因此定位为可选补充信号。逐条分析还显示
  VLM 的文字/水印/其他类 0 命中、装饰 1 命中但 6 个误报，所以默认只收人物/产品/logo。
- 影响：17 条代理集全部录制后回放（`qwen3-vl-plus` 专属端点）：前景召回 54.4%→**64.1%**、
  精确 47.1%→46.8%、非文字召回 39.7%→**56.9%**；product 4→7、person 9→10、logo 10→16，
  text 33 不变、watermark 0/4 仍缺、decoration 预测从 7 降到 3。回放 p50 7.4s / p90 11.5s；
  真实调用单图 4.5–11.6s，17 条录制累计约 2.7 分钟。默认 `CACHE_ONLY=true` 时未录制图片
  不联网、降级为启发式。元素拆分自评 5.5→**6.3**，总分 61.9→**64.3**。上传原图到阿里云
  需在文档明示；专属工作空间没有 `qwen-vl-max`，实际使用 `qwen3-vl-plus`（以 `/models`
  返回为准），也可换 `qwen3-vl-flash` 等更快型号。

## D059 SerpAPI Google Lens 采用「录制一次、默认回放」，额度只花在录制

- 决策：新增 `app/tools/serpapi.py` 与 `scripts/record_serpapi_sample.py`；
  `IMAGE_SEARCH_PROVIDER=serpapi` 时走 Google Lens（上传本地图拿 `image_id` → `type=all` 搜索）。
  默认 `SERPAPI_CACHE_ONLY=true`：只读 `fixtures/cache/serpapi/<sha256>.json`，没有录制结果
  返回 `unavailable`，绝不静默联网；录制必须显式 `--live`（每张 1 次额度）。上传图统一
  压到 ≤500KB、最长边 1024；`exact_matches` → full，`visual_matches`/`products` → similar。
  元素级 `ToolCache` 键加入 provider + 裁剪图 sha256，避免切换 provider 读到旧缓存。
- 原因：免费额度 250 次/月，开发和演示不能反复消耗；录制一次可无限回放，离线评测与现场
  演示可复现。Google Lens 的 visual match 只是「看起来像」，按 similar 定级为 P2，不能
  伪造 P0/P1。
- 影响：首条样例 `digitaling_01.jpg` 消耗 1 次；随后按元素裁剪录制 `digitaling_20` 的产品/人物/logo
  三条（各 1 次），合计 4 次、剩余 246：整图 0 exact / 59 visual → 51 条来源（6.68s），
  三个元素分别为 58 / 60 / 42 条 visual（0 exact，5.1–7.8s）。元素裁剪用同一套
  `split_frame` + `_crop` 复现，重跑后字节一致、缓存可命中。visual 只能定 P2，不伪造 P0/P1。
  未做 10–20 张盲测，检索覆盖率评分暂不提高。

## D058 拆分补两条「提案 + 归类」逻辑：HOG 行人提案、CLIP 类型纠正

- 决策：把 GitHub 元素拆分程序的通用做法（类别无关候选 → 语义归类）落进
  `pipeline/elements.py`。人物候选在 Haar 人脸/全身之外增加 OpenCV HOG 行人检测：
  SVM 权重 ≥0.5、框内 ≥50% 落在前景 mask、与已有人物框 IoU ≤0.3 才收，单帧最多 4 个，
  默认开启。类型归类新增可选 `element_clip_kind_mode=candidates`：复用
  `logo_clip` 的 int8 视觉模型，对自动产出的产品/装饰/其他组件只在
  {logo, product, decoration} 三个 prompt 里取最高分（≥0.5），只改类型、不改框，
  `source` 追加 `:clip` 便于对账；默认 off，需先 `make fetch-logo-clip`。
- 原因：17 条代理集逐条分析显示 50 个非背景漏检里只有 12 个「框在类型错」，38 个没有框；
  人物真值 15 个中 8 个没有脸，且前景连通域把并排两个人合成一块（digitaling_03/17）。
  HOG 直接给人体框，实测 4 个新命中、约 0.06s/图；CLIP 在真值裁剪上 product 85%、
  logo 78%、decoration 67%，受限标签后净 +2 命中且不新增预测框。
- 影响：17 条代理集默认档（HOG）召回/精确 50%/47%→**54%/47%**、person 5→9（共 15）、
  p50 4.24→4.44s；叠加 CLIP 类型纠正后 **56%/49%**、logo 11→12、decoration 预测 5、
  p50 4.69s。HOG 会多出约 0.5 个误检框/图；CLIP 归类把组件改判为 logo，补回部分纯图形标。
  脸→身体框估算实测只多 1 个命中却多 13 个框，不采用。顺带把 `_dedupe` 的截断保护从
  背景扩展到 logo（按对象身份比较），避免新增元素挤掉高价值 logo；本轮指标未变。
  `pytest -q` 217 passed、ruff 全绿。

## D057 可选 CLIP 视觉复核默认关闭，候选靠梯度而不是前景连通域

- 决策：新增 `pipeline/logo_clip.py`。logo 候选不从 GrabCut 前景取（实测前景连通域只覆盖
  2/23 个 logo 真值），改用 Sobel 梯度 → 水平膨胀合并字块 → 连通域，只保留顶部/底部带的
  紧凑区域；用 CLIP 视觉编码器 + 固定 prompt 做零样本分类，logo 概率 ≥0.6 才升级；与已有
  元素 IoU>0.25 或包含度 ≥0.6 的候选跳过。默认 int8 视觉模型（89MB），fp32（351MB）可选，
  但 prompt 嵌入由 int8 文本编码器生成，配 fp32 视觉实测误报明显增多。默认 `off`。
- 原因：纯图形 logo（狗标、图形 MINISO、迪桑特标识）OCR 读不到字，第一步规则拿不到；
  但 CLIP 零样本在代理集上的上限有限（真值裁剪 top-1 70%，候选级净增仅 +1 命中），
  默认开启会增加 0.1–0.2s/图与若干误报，收益不稳定。
- 影响：17 条代理集规则版 50%/47% → CLIP 版 51%/47%，logo 43%→48%（精确 73%）、
  p50 +0.1s；元素拆分评分维持 5.4。顺带修复 `_dedupe`：新增元素不再挤掉必输出的背景元素。
  后续若换更强检测器（Grounding DINO / SAM 3，需 GPU）或训练专用 logo 检测，再评估默认开关。

## D056 OCR 品牌行按「锁定区」生成 logo，内置词表 + 可选扩展

- 决策：新增 `pipeline/logo_text.py`。品牌行判定三条件：品牌 token 占正文 ≥
  `LOGO_TEXT_MIN_SHARE`（0.25）、占比 <50% 时必须位于行首/行尾、且不是 `@` 句柄或
  「代言人/官网/详情/搜索」等引流文案；命中后从该行吸收同带相邻 OCR 行（间距 ≤5×行高）
  并上下扩行高，生成整块品牌锁定区。内置 57 个常见品牌别名，可用 `LOGO_BRAND_LEXICON`
  指向额外 JSON 扩展。商标词表（`brands.json`）命中走同一闸门。
- 原因：17 条代理集 23 个 logo 真值中 17 个 OCR 能读到字，但演示商标词表只覆盖 Nike 等、
  命中 0；直接「短文本即 logo」会误报（206 条 OCR 行里 103 条是代言人/口号）。人工标注把
  「品牌字 + 11.11 图形 + 联名」整块锁定区算一个 logo，OCR 只框到字行，需同带扩张才对得上。
- 影响：logo 召回 0→43%（10/23，预测 12、精确 83%），整体召回/精确 40%/41%→50%/47%，
  非文字 16%/31%→33%/46%，p50 仅 +0.1s。纯图形标（无文字）仍漏检，`@` 排除词可能挡住
  真实品牌活动名，需按业务调整词表；额外品牌可通过 JSON 扩展，不必改代码。

## D055 接入可选 BiRefNet 抠图，默认关闭（off / cutout / split 三档）

- 决策：新增 `pipeline/matting.py`：ONNX 会话懒加载、同一张图的概率图 4 张 LRU、worker
  启动预热，模型缺失/加载或推理失败/前景占比异常一律回退 GrabCut。新增
  `scripts/fetch_matter_model.py` 与 `make fetch-matter` 把约 224MB 模型下载到
  `data/models/`（不进仓库）；`ELEMENT_MATTER_MODE` 三档：`off`（默认）、`cutout`
  （只优化已发现元素的软边 alpha，bbox 不变）、`split`（替换整图前景分割）。
- 原因：BiRefNet（MIT）是当前最强的开源显著性抠图，但本机 CPU 实测 1024 输入稳定态
  6–8s、冷启动 10–17s；17 条代理集对比显示 split 与 GrabCut 基线的 bbox 召回/精确
  基本持平（41%/40% vs 40%/41%），p50 却从 4.13s 涨到 8.78s、p90 6.07s→12.40s。
  盲测指标按 bbox IoU 计，抠图收益在 mask 边缘与透明剪裁质量，默认开启会挤掉 15s 单图
  与 50 张/3 分钟批量预算。
- 影响：默认链路、评测数字与验收耗时不变；演示高质量抠图可临时设 `cutout`；单测通过
  `ELEMENT_MATTER_MODE=off` 保证不加载模型。D052 的「仍不引入外部分割模型」由本决策
  修订为「默认不引入、可选择性接入」。若要凭抠图拿分，先补多边形真值与 mask IoU
  评测，再决定是否调默认。

## D054 免责声明放进公共骨架，三页首屏共享同一文案

- 决策：在 `base_instrument.html` 顶栏下方渲染共享横幅，上传页 / 元素页 / 复核页不再各自维护；
  文案统一放 `app/api/review.py::DISCLAIMER`，页脚保留完整说明。
- 原因：赛题要求「显著位置」免责声明；三页各写一份容易漏改、措辞漂移。公共骨架能保证新页面
  默认带上，且自动化测试只需断言横幅位于 `<main>` 之前。
- 影响：横幅随骨架出现在所有继承页；文案改动会同时影响页面与复用该常量的演示/飞书输出。

## D053 元信息线索写 extraction.json，只作 P2 辅助信号

- 决策：新增 `pipeline/metadata.py`，用 Pillow 读取 EXIF / XMP / PNG 文本块 / JPEG 注释，
  结果写入 `extraction.json.metadata`，不新增数据库表；图库 / 版权声明与 AI 生成关键词由
  `queue.process_job` 在抽取后转成 P2 中风险 Finding（`metadata:copyright` / `metadata:ai`），
  相机型号等中性字段只展示、不定级。复核页、元素页与 CSV 直接读抽取产物。
- 原因：赛题工具能力要求元信息线索，但元信息可被编辑或继承自模板，单独不足以定高风险；
  存 JSON 避免 SQLite `create_all` 不能 ALTER 旧表；Pillow 已是必装依赖，零新依赖、零外部调用。
- 影响：图片抽取慢 <0.1s；视频容器标签暂未解析；高/中风险证据链仍以 URL/条款/授权为准，
  元信息只补一条辅助证据。

## D052 元素拆分升级为多 seed + 连通域 + 软边，并支持合并/拆分

- 决策：`pipeline/elements.py` 改为人脸/logo 信号作 GrabCut 前景种子、边框作确定背景；
  OCR 文字框不参与种子（文字是独立元素，作种子会把产品/海报切碎）；前景 mask 做连通域，
  最大非人脸组件为产品主体，其余显著组件分配为装饰/其他；GrabCut 失败时用 Otsu + 距离变换 +
  分水岭兜底；alpha 通道做 Gaussian 软边；新增 `merge_elements` / `split_element` 与
  `POST /api/assets/{id}/elements/merge`、`POST /api/elements/{id}/split`，页面加勾选合并
  与拖框拆分。仍不引入外部分割模型。
- 原因：原 GrabCut 只取一个前景且用居中矩形初始化，多对象广告会把产品、人物、装饰合并；
  OCR 文字作种子会切碎产品；硬 alpha 边缘锯齿明显。合并/拆分让现场能快速修掉过分割/欠分割。
- 影响：双对象合成图可拆出产品+装饰；复合图拆分 0.79s；类别分配仍是启发式（最大组件当产品），
  需要 10–20 张真实合成图盲测 mask IoU/召回；语义模型（FastSAM + CLIP）留作 P1。

## D051 元素风险按多链路实时合成，高/中必须有可点来源

- 决策：新增 `pipeline/element_risk.py`，在读取元素时把图搜 `ElementMatch`、关联
  logo/人物/商标 Finding、水印 OCR 文本与授权台账合成风险；不新增 `Element` 列，
  避免 SQLite `create_all` 不能 ALTER 旧表。高/中风险必须至少一条可点 URL，否则降为
  “待确认”；授权过期/超范围升一级，有效授权只加证据不降级。
- 原因：赛题要求每一级附来源 URL 和相似度；元素类型（产品/背景/文字）不能直接决定等级，
  背景里的图库图同样是高风险。实时计算也便于现场调阈值，不用迁移数据库。
- 影响：阈值放在 `ELEMENT_HIGH_*_SIMILARITY` / `ELEMENT_MEDIUM_SIMILARITY`；风险规则是
  启发式的，需要 10–20 张外部图盲测校准；人工覆盖等级与元素级复核动作尚未落库。

## D050 元素边界用 GrabCut/连通域轮廓，透明抠图单独存表

- 决策：新增 `ElementOutline` 表保存归一化多边形与透明底 `*_cut.png`；产品/人物/装饰
  显示轮廓，背景存反选 alpha；人工框选以框为种子再跑一次 GrabCut 自动贴边。元素检索仍用
  原来的矩形裁剪图，不换成透明图。
- 原因：矩形框不能覆盖不规则物体；直接给 `Element` 加列在已有 SQLite 上会因
  `create_all` 不 ALTER 而失败；透明图用于展示，矩形图保留上下文更利于 pHash / 图搜召回。
- 影响：轮廓质量取决于 GrabCut / 连通域，复杂背景可能贴不准；logo/水印/文字仍以矩形为主。
  删除元素时要同时删 `ElementOutline` 与抠图文件；TTL 清理按 `element_id` 级联删除。

## D049 元素拆分用启发式组合，元素级检索独立于整帧 mock

- 决策：新增 `Element` / `ElementMatch` 表与 `pipeline/elements.py`；产品主体用 GrabCut、
  背景用 inpaint、人物用 Haar 人脸/全身、logo 用工具层 bbox、水印/文字用 OCR、装饰用高饱和
  连通区域。每个元素裁剪后单独检索，检索 provider 跟随 `IMAGE_SEARCH_PROVIDER`；
  mock 模式没有元素级 fixture，如实返回不可用。
- 原因：赛题要求「元素拆分 + 逐元素反查」，但 10 小时冲刺窗口不适合引入 SAM/分割模型和
  额外权重下载；现有 OpenCV / PIL 已能覆盖演示素材，且人工框选可以兜住拆分误差。
- 影响：拆分不是语义分割，复杂合成图会漏拆或框偏；元素级 live 检索每个元素一次 Vision
  调用，成本和延迟随元素数增长；本地图库只匹配已登记条目。人工元素 `source=manual`
  在「重新拆分」时保留，避免覆盖人工修正。

## D048 延迟验收口径：预热后采样

- 决策：`scripts/p8_check.py` 启动真实服务，先各跑一次图片/视频预热 OCR 与 ASR，
  再采样图片 5 次、15s 视频 3 次，报 p50/p90 并断言 PROMPT §7 的目标。
- 原因：模型加载是进程级一次性成本，混入采样会让 p50 失真；现场演示也是在预热后的
  进程里连续上传。冷启动时间单独记录在 PROGRESS。
- 影响：当前结果（图片 1.07s、视频 10.29s）是 warm 口径，不等同首次请求；
  评测报告里的延迟包含抽取缓存，也不等同线上 SLA。

## D047 用户演示素材只做占位，Nike logo 限单路 mock P2

- 决策：用户提供的 AURA 海报（v1–v3、lib_001）仅作占位素材，不声称品牌归属；
  `干扰1.png` 接入 `clean_ai` 场景，OCR 真实触发 P3 AI 标注义务，Nike logo 使用
  单路 Vision mock，按三路投票规则最高 P2；高风险视频场景继续用合成 `sample_15s.mp4`。
- 原因：离线没有 Google Vision，图上也没有 Nike 文字，双路/三路证据无法成立；
  单路 mock 能演示「疑似商标」而不用编造 P0/P1。
- 影响：演示时必须说明 logo 命中为 mock；用户素材目前是未跟踪文件，提交前需确认；
  若后续拿到 Vision 凭证，可把 mock 替换为真实检测再评估等级。

## D046 用户素材删除后先恢复再接入

- 决策：发现 `fixtures/media` 三个跟踪文件被删除时，先 `git restore` 恢复，再按用户
  要求接入新素材；新增的 `v1–v3.jpg` 与 `fixtures/library/` 不动。
- 原因：五场景与 p8 延迟验收依赖 `sample_15s.mp4` / `risk_ad_10s.mp4` /
  `sample_image.png`；直接重做会同时影响 mock 键、评测集与历史验收。
- 影响：旧合成素材保留为回归基线；用户素材作为增量接入，不改已有 mock 的 sha 键。

## D045 演示回放用静态 scenarios.json 幂等写入

- 决策：`fixtures/demo/scenarios.json` 保存五个场景的完整结果；`/demo/replay/{id}`
  按素材 sha256、`Job.stage=demo:<id>`、Finding `dedupe_key` 幂等落库，重复打开不新增记录。
- 原因：现场演示要求断网、可复现、可反复点开；实时跑工具会引入网络、模型加载与成本不确定性。
- 影响：回放结果与真实上传写同一套表，复核页、授权面板、卡片逻辑完全复用；演示素材
  `expires_at=None`，不会被 TTL 清理。修改演示内容只改 JSON 与 `scripts/demo_check.py`。

## D044 演示缓存按素材键控，flat mock 保留

- 决策：`DEMO_MODE=true` 时 `base.effective_mode` 优先命中
  `fixtures/cache/<tool>/<sha256>.json`（单文件内含 `scenes` / `windows`），缺失才回落到
  `TOOLS_MODE` 的 mock / live；flat 的 `fixtures/cache/<tool>.json` 继续服务单测与 `make pN`。
- 原因：PROMPT §16 指定按 `{tool}/{hash}` 组织演示缓存；保留 flat mock 可以避免重写已有测试
  与 Phase 2/3 验收脚本。
- 影响：`scripts/make_demo_cache.py` 从 flat mock 生成按素材文件；新增演示素材时两步都要更新。

## D043 TTL 清理使用显式 DELETE 顺序

- 决策：`cleanup_expired` 不依赖 ORM relationship，按 ReviewAction → Evidence → Finding →
  Detection → ToolCall → FeishuEvent → Job → AssetLicense → Campaign → Asset 的顺序
  执行 `DELETE`，每个素材提交一次。
- 原因：模型只有外键、没有 relationship，SQLAlchemy 工作单元不保证删除顺序；开启
  `PRAGMA foreign_keys=ON` 后先删 asset 会触发 FOREIGN KEY constraint failed（本次验收实际踩到）。
- 影响：新增引用 Asset / Finding / Job 的表时，必须把 DELETE 加到对应顺序之前，并补
  `tests/test_cleanup.py` 的级联断言。

## D042 双进程部署用 WORKER_IN_APP 控制

- 决策：默认 `WORKER_IN_APP=true`，`uvicorn app.main:app` 在 lifespan 内同时跑 worker 与清理；
  `docker-compose.yml` 的 app 服务设 `WORKER_IN_APP=false`，由 `python -m app.workers.run`
  单独跑 worker，避免两个进程同时认领任务。
- 原因：PROMPT §4 要求 compose 拆 app + worker；单机开发又需要 `make run` 一条命令可用。
- 影响：换多 worker 前需把 `claim_next_job` 改为条件更新；清理循环与 worker 同生命周期。

## D041 素材 TTL 改为配置项

- 决策：`ASSET_TTL_HOURS`（默认 24）决定上传素材的 `expires_at`；
  `CLEANUP_INTERVAL_SECONDS`（默认 3600）决定清理频率。
- 原因：演示与测试需要缩短 TTL 验证删除；生产默认保持 PROMPT §14 的 24 小时。
- 影响：`ingest.asset_ttl()` 是唯一计算点；清理只处理 `DATA_DIR` 下的文件，
  `fixtures/` 演示素材永不删除。

## D040 评测集控制在 12 条以内

- 决策：`fixtures/eval.jsonl` 交付 11 条（2 条植入 + 9 条干净），不再扩充到 PROMPT §15
  的 40–60 条；报告只给计数与 Wilson 区间，不给稳定的 precision/recall 小数。
- 原因：PROMPT 顶部冲刺模式明确「评测集 >12 条」属禁止项，且正文的样本量纪律要求
  n<15 时只报计数；造 40 条没有标注质量的样本反而会削弱可信度。
- 影响：以后扩充评测集时同步改 `scripts/make_eval_set.py` 的天花板与报告口径。

## D039 Verifier 无 bbox 时退化为整帧重搜

- 决策：copyright_image 信号通常没有 bbox（图搜结果只有参照物 URL），Verifier 用
  `0,0,1,1` 作为裁剪框，即整帧 2× 放大重搜。
- 原因：PROMPT §10 的二次检索核心是「放大重搜」，bbox 只是定位手段；退化为整帧
  仍能触发一次独立检索，且不会因为缺 bbox 直接跳过这条低置信信号。
- 影响：新增工具若返回 bbox，Verifier 自动走局部裁剪；没有 bbox 时调用量不变。

## D038 纯 VLM 基线只由评测脚本消费

- 决策：`BASELINE_VLM_ONLY` 与 `app/agent/vlm_baseline.py` 只被 `app/eval/run_eval.py`
  使用；生产流水线（worker / detect）不 import 该模块。
- 原因：PROMPT §10 要求「纯 VLM 基线仅用于评测对比，绝不进生产路径」。把开关放在
  detect 里等于给生产留了一个误开的入口。
- 影响：基线数据来自 `fixtures/cache/vlm_baseline.json`，报告必须标注为缓存基线。

## D037 mock 与线上统一用 `similar`

- 决策：`websearch.assess` 把 `similar` 与 `visually_similar` 都按弱命中处理；
  新写的 mock fixture 统一用 `similar`。
- 原因：`normalize_vision_response` 输出 `similar`，而 Phase 2 的 mock 手写成了
  `visually_similar`；`assess` 只判断 `!= "similar"`，导致「仅视觉相似」被当成
  强命中出 P1，Phase 6 评测里表现为干净样本误报。
- 影响：只影响弱命中判定；full/partial/stock 的定级路径不变，Phase 2/3 验收回归通过。



## D036 单测屏蔽 .env 真实凭证

- 决策：`tests/conftest.py` 在导入 `app` 之前把所有第三方凭证环境变量置空，并固定
  `TOOLS_MODE=mock`、`FEISHU_MODE=mock`。
- 原因：ACRCloud / 飞书凭证写进 `.env` 后，单测读到真实 `FEISHU_ENCRYPT_KEY` 会触发签名校验，
  出现本机第一次跑就 403 的现象；测试结果不能依赖开发机的 `.env`。
- 影响：新增外部服务时，把它的凭证键加进 conftest 的屏蔽列表；端到端脚本（`scripts/pN_check.py`）
  自己显式设置所需 env，不受影响。

## D035 FeishuEvent 承担幂等与回推

- 决策：新增 `FeishuEvent(event_id, message_id 唯一, chat_id, job_id, status)`，
  **不**给 `Job` 加来源字段。
- 原因：PROMPT §6 锁定了 Job 结构；而幂等去重必须落库（进程重启后仍有效），
  回推卡片也需要知道任务来自哪个会话。
- 影响：状态机 `received → queued → processed | ignored | failed | notify_failed`；
  清理任务（Phase 7）可与素材一起按 TTL 删除。

## D034 `FEISHU_MODE=mock` 写本地 outbox

- 决策：mock 模式下发送消息、写多维表格都追加到 `DATA_DIR/feishu_outbox.jsonl`，
  下载资源返回 `fixtures/media/sample_image.png`。
- 原因：`make p5` 必须离线可跑；把「发出去的东西」落成文件，验收脚本可以断言回执、
  卡片标题、复核链接，而不用连测试租户。
- 影响：outbox 是验收产物不是业务数据，随 `data/*` 被 gitignore；真实模式不写该文件。

## D033 长连接与公网回调共用一条处理路径

- 决策：`longconn.py` 把 SDK 事件对象转成 v2.0 JSON，交给 `events.handle_event`；
  `/api/feishu/event` 也调用同一个函数。
- 原因：两种接入方式的业务行为必须一致，否则演示用长连接、线上用回调会漂移。
- 影响：新增事件类型时只改 `events.parse_event` / `handle_event`，两个入口自动生效。

## D032 复核链接必须显式配置 `PUBLIC_BASE_URL`

- 决策：卡片里的复核链接用 `PUBLIC_BASE_URL` 拼接，不再从请求头推导。
- 原因：长连接模式没有 HTTP 请求，拿不到 `request.base_url`；跨进程推送也需要固定域名。
- 影响：演示前把 `PUBLIC_BASE_URL` 改成评委可访问的地址，否则卡片按钮会指向本机。

## D031 ACRCloud 请求必须带 sample_bytes

- 决策：`_live_identify` 把窗口文件读进内存，同时提交 `sample` 文件与 `sample_bytes`（文件字节数），
  再做 HMAC-SHA1 签名。
- 原因：2026-11-25 用真实凭证首次调用返回 `3006 invalid arguments`——ACRCloud Identify 的
  multipart 表单要求 `sample_bytes`，缺了它签名校验通过但参数校验失败。
- 影响：签名串不包含 `sample_bytes`（仍是 `POST /v1/identify <key> audio 1 <ts>`），
  新增参数不要误加进签名；回归测试 `test_live_request_sends_sample_bytes` 锁定请求形状。

## D030 授权挂接只升不降

- 决策：挂接授权记录后，若状态为 expired / out_of_territory / out_of_media / out_of_scope，
  把 P2/P3 的信号抬到 P1；状态为 effective / expiring_soon 时只补 `license` 证据，不降级。
- 原因：反向图搜、BGM、名人识别各自的参照物证据独立成立；授权有效只说明「这一路不再构成
  授权问题」，不能抹掉其他工具已经发现的信号。自动降级会让 P0 证据链静默消失。
- 影响：要降低等级只能人工在复核页驳回；`license` 证据按 `ref_record_id=license:{id}` 幂等。

## D029 无 Campaign 不判地域与媒介

- 决策：没有 Campaign 时状态只按日期给出，并在结果里带 `campaign_missing=True` 和
  「缺少投放信息，地域与媒介无法核验」；复核页显式提示补充 platform / market。
- 原因：PROMPT §9 要求缺投放上下文时输出「无法核验」，不得默认通过或拒绝。地域列表可以
  离线归一（SEA ≈ 东南亚 / 新加坡），但市场本身必须由投放方给出。
- 影响：登记 Campaign 后 `apply_to_asset` 立即重算并回写状态；市场无法识别时保守记为
  「需人工核验」，不当作不符。

## D028 授权书抽取默认走规则，LLM 只补空字段

- 决策：`app/ledger/extract.py` 用标签行正则解析固定模板，PDF 文本层置信 0.95、OCR 0.6；
  `LEDGER_LLM_ENABLED=true` 且装了 `.[llm]` 时用 `messages.parse` 补空字段，失败静默回退。
- 原因：演示与验收必须离线可复现；扫描件的 OCR 置信不足以判定状态，正好触发
  `needs_review` 的人工录入路径，比让模型编字段更可信。
- 影响：自由格式 / 手写 / 印章授权书需要 LLM 或人工补录；新增模板只需扩 `LABEL_MAP`。

## D027 状态机优先级固定

- 决策：needs_review > out_of_scope > expired > out_of_territory > out_of_media >
  expiring_soon > effective；关键字段 = 授权类型 / 地域 / 起止日期，置信阈值 0.7。
- 原因：不可判定优先于可判定；已过期比地域不符更根本；范围不符说明记录与素材类别无关，
  应先于日期判断，避免把不适用的授权拿来挡风险。
- 影响：新增状态需要同时更新 `StatusResult.is_risk` 与优先级测试
  （`tests/test_ledger_status.py`）。

## D026 授权文件落盘位置与大小上限

- 决策：上传的授权文件写 `DATA_DIR/licenses/<sha256><ext>`，单文件上限 20MB，扩展名白名单
  `.pdf/.docx/.png/.jpg/.jpeg/.webp/.bmp`；原始文件不随仓库分发。
- 原因：授权书含商业条款，属于客户数据；素材 TTL 清理（Phase 7）要一并覆盖该目录。
- 影响：演示素材 `fixtures/licenses/` 是脚本生成的合成文件，可以入库；真实授权书走
  `DATA_DIR`，不入库。



## D025 政策 RAG 只做提示级，阈值可调

- 决策：BM25Plus 检索 + `POLICY_MIN_SCORE=8.0`；命中只产出 P3，并强制附 `clause_id`、
  原文摘录与 `effective_date`；无达标条款不产出。
- 原因：没有 Campaign（平台 / 地域 / 品类）时无法判断政策后果严重度，
  PROMPT §11 要求缺投放上下文不得猜；P3 只做「请对照条款」的提示。
- 影响：Campaign 接入（Phase 4）后可把政策信号升级为 P2/P1；阈值与 top-k 通过 env 调整，
  修改语料后需重跑 `pytest tests/test_policy.py` 校准。

## D024 logo 三路投票：OCR 只作佐证

- 决策：logo 信号至少需要 Vision / CLIP / VLM 中一路命中；OCR 文本命中只累加票数，
  单独命中交给商标词模块（`trademark_text`）。≥2 路且有注册信息 → P0；
  ≥2 路无注册 → P1；单路或词表外品牌 → P2。
- 原因：PROMPT §8.3 要求「至少两路一致才 ≥P1」「库内必须有注册信息才允许 P0」；
  把 OCR 当 logo 会与商标词重复计分。
- 影响：open_clip 未安装时，demo 用 mock 提供 CLIP 路线；真实环境需品牌 logo 图与
  `logo_vectors.npz` 才能启用向量路。

## D023 商标词短词只精确匹配

- 决策：拉丁词按词边界精确匹配；只有长度 ≥ `TRADEMARK_FUZZY_MIN_LEN`（默认 6）才允许
  1 字符差异；中文别名 ≥2 字精确包含。
- 原因：PROMPT §8.6 允许模糊匹配，同时验收要求「bike 不能命中 Nike」——
  四字母短词做 1-edit 模糊必然误报，所以对短词收紧。
- 影响：调低该阈值会直接引入 Nike/bike 类误报；新增短品牌名列时默认只做精确匹配。

## D022 词表先交付可解释的演示子集

- 决策：`data/watchlists/brands.json` 先交付 56 条（含 4 个通用词），字段与 PROMPT §8.6
  一致；仅 Nike 的 `reg_no` 经公开聚合站核对，其余留空（只能 P2）。
- 原因：10 天窗口内无法逐条核验 ≥500 条注册信息；编造注册号会破坏证据链的可信度。
- 影响：正式导入核验词表后逻辑不变；`reg_no=null` 的品牌会在卡片上注明「无注册信息」。

## D021 Evidence.bbox 统一存字符串

- 决策：OCR / Vision 产生的列表型 bbox 在写证据前统一转成 `x1,y1,x2,y2` 字符串；
  归一化坐标保留 4 位小数。
- 原因：`Evidence.bbox` 在数据模型里是字符串列，Phase 2 的名人 bbox 已是字符串；
  混用列表会让写入 SQLite 时报 `type 'list' is not supported`（本次验收实际踩到）。
- 影响：新增工具一律调用 `trademark.format_bbox`；复核页按逗号解析。

## D020 未识别 BGM 只在有明确 no_match 时产出

- 决策：live 模式下 ACRCloud `code=1001` 记为 `no_match`；只有所有窗口都明确 no_match
  且没有任何识别结果时，才产出「未知音乐」P2。mock fixture 缺失时工具返回 empty，不编造。
- 原因：§8.2 把「未知音乐」当作高价值信号，但必须与「mock 没数据」区分开，否则任何素材
  都会被塞一条 P2。
- 影响：新增 mock 素材时要么给窗口结果，要么保持空；不要用默认 no_match 兜底。

## D019 `fixtures/cache/` 入库

- 决策：移除 `.gitignore` 里的 `fixtures/cache/`；Phase 2 mock JSON 由脚本生成并提交。
- 原因：§16/§18 要求演示缓存可离线复现且不含密钥；忽略该目录会让 `make p2` 在新环境失效。
- 影响：重新生成 `risk_ad_10s.mp4` 会改变 sha256，需重跑 `make_p2_fixtures.py` 同步 mock。

## D018 名人信号的参照物与隐私边界

- 决策：celebrity P1 的锚点证据是 `kind=reference, ref_record_id=rekognition:<name>`
  （识别服务记录），同时附 bbox 与时间戳；live 只上传 Haar 检测到的人脸裁剪（外扩 20%），
  库内只落姓名 / 置信度 / bbox / 时间戳。
- 原因：§2 要求 P0/P1 至少一条参照物证据，§8.4 要求先裁人脸再外发且不落人脸数据。
- 影响：live 未检测到人脸时不调用、不计费；mock 不做人脸门控（合成人像无法保证被级联检出）。

## D017 工具层统一运行时

- 决策：`app/tools/base.py::ToolRuntime` 统一处理每 Job 预算（默认 `$0.25`）、熔断
  （60s 内 3 次失败 → 打开 60s）、live 结果 `ToolCache`、每次调用写 `ToolCall`；
  mock 模式不计费、不写缓存。
- 原因：§2/§7/§14 要求超时、熔断、成本记账与可 mock；收敛在一个入口避免各适配器重复实现。
- 影响：新增工具只实现「输入 → 归一化 dict」，预算/记账由 runtime 负责。

## D016 mock 按「资产 sha256 + 分镜/窗口序号」键控

- 决策：mock fixture 以素材 sha256 和分镜/窗口序号为键；live 路径仍按输入内容与时间戳生成
  `input_hash` 用于缓存。
- 原因：抽帧 JPEG 编码随 ffmpeg 版本变化，按帧内容哈希做 mock 会在换机器后全部 miss。
- 影响：mock 只对已生成 fixture 的素材生效；新素材需要重新生成或走真实工具。

## D015 工具层是确定性 DAG，不用 LLM 选工具

- 决策：`app/pipeline/detect.py::run` 固定执行 图搜 → 名人 → BGM，按媒体类型与预算跳过；
  工具选择不交给 LLM。
- 原因：§10 与 §19 明确禁止演示主路径依赖 LLM 自主调度，防止漏检。
- 影响：Phase 6 的 Verifier 只做低置信二次检索，不改变这里的工具集合。

## D014 抽取产物落盘，不新增数据表

- 决策：抽取结果写 `DATA_DIR/extracted/<sha256>/extraction.json`（关键帧同目录 `frames/`），
  DB 里只写一条 `Detection(tool="extract", raw=摘要)`；通过 `GET /api/jobs/{id}/extraction` 读取。
- 原因：PROMPT §6 锁定了数据模型；帧/OCR/转写是工具的输入而不是 Finding，放 JSON 便于
  工具层与评测复用，也避免大字段进 SQLite。
- 影响：TTL 清理（Phase 7）要同时删 `extracted/<sha256>/`；DEMO_MODE 缓存可复用这些文件。

## D013 `EXTRACT_ENABLED` 开关隔离阶段验收

- 决策：默认 true；`scripts/p0_check.py` 与 `tests/conftest.py` 设为 false。
- 原因：Phase 0 验收度量「上传 → 卡片」5 秒预算，OCR/ASR 首次模型加载会污染它；
  抽取链路由 `make p1` 与抽取层单测单独覆盖。
- 影响：新阶段新增端到端检查时，明确它验证的是哪段链路，不要互相借环境变量。

## D012 媒体/OCR/ASR 依赖的降级路径

- 决策：
  - ffmpeg：系统 PATH → `FFMPEG_BIN` → `imageio-ffmpeg` 自带二进制；ffprobe 缺失时解析
    `ffmpeg -i` 的 stderr 取元数据。
  - OCR：`OCR_ENGINE=auto` 先试 PaddleOCR，未安装则用 rapidocr-onnxruntime（同一套 PP-OCR
    模型），都不可用则 status=unavailable，不抛断流水线。
  - ASR：faster-whisper small / int8 / CPU；权重下载端点默认 `https://hf-mirror.com`
    （本机实测 huggingface.co 不可达），可用 `HF_ENDPOINT=` 清空改回官方。
- 原因：本机无系统 ffmpeg、paddlepaddle 安装体积大；验收必须在当前机器可复现。
  rapidocr 与 PaddleOCR 用的是同一份 PP-OCR 模型，只是推理框架不同。
- 影响：装好 PaddleOCR 后无需改代码，auto 模式自动优先它；OCR 结果结构差异收敛在
  `app/pipeline/ocr.py` 的归一化层，业务代码只消费 OcrLine。

## D011 分镜/关键帧策略

- 决策：PySceneDetect（ContentDetector 27 / min_scene_len 15）不可用时按时长均匀分段；
  每镜最多 3 帧、全片 ≤ `MAX_FRAMES`（默认 12）；镜内按 Laplacian 方差排序，场景间轮流取帧，
  pHash 汉明距离 ≤6 去重；帧图片统一 JPEG 存 `extracted/<sha>/frames/`。
- 原因：PROMPT §8.1 的帧预算与清晰度优先；轮流取帧避免长视频只覆盖开头。
- 影响：后续图搜/logo 检测直接消费 `frames[].path` 与 `phash`，不再重复抽帧。

## D010 阶段验收入口使用 `make verify-N`

- 决策：每个 Phase 增加 `verify-N` 目标（N 从 0 起），`verify-0` 委托给 PROMPT 规定的 `p0`。
- 原因：验收统一按 `make verify-{N}` / `pytest -q` / `git status --short` 三步执行；
  PROMPT 的 `make p0`…`make p8` 保留为底层目标。
- 影响：新增 Phase 时同时加 `pN` 与 `verify-N`；验收标准本身不变。

## D009 本机无 make 时的验收方式

- 决策：Makefile 照常维护；本机（Windows Git Bash，无 make）用等价 Python 命令执行验收。
- 原因：安装 make 是系统级改动，不阻塞开发。
- 影响：`make p0` ⇔ `python scripts/p0_check.py`；`make test` ⇔ `python -m pytest`。
- 更新（2026-11-25）：已安装 `ezwinports.make` 4.4.1；等价命令保留为 PATH 未刷新时的兜底。

## D008 卡片 JSON 采用飞书 card 1.0 结构

- 决策：`app/pipeline/report.py` 输出 `config/header/elements` 结构，与 PROMPT §12 示例一致。
- 原因：演示环境飞书版本兼容性最好；后续如迁移 card 2.0，只改 report.py。
- 影响：`build_card` 的输入是纯 dict，便于单测与演示回放。

## D007 复核链接鉴权：HMAC 签名，不引入用户体系

- 决策：token 形如 `<exp>.<hmac_sha256(secret, "finding_id:exp")>`，默认 24h 过期。
- 原因：PROMPT §13 明确最小鉴权；无用户体系。
- 影响：密钥 `APP_HMAC_SECRET` 只放 `.env`；换密钥会使旧链接失效。

## D006 证据红线在写库时执行

- 决策：`pipeline/fuse.py::cap_level_without_anchor` 在生成 Finding 时调用；无 reference/clause/license 证据的 P0/P1 直接降为 P2 并在建议里注明。
- 原因：让「模型单独判断不出 P0/P1」成为数据层事实，而不是展示层的修饰。
- 影响：后续真实工具接入时，所有 Finding 写入必须经过 fuse。

## D005 Phase 0 占位流水线

- 决策：worker 不调用任何外部工具，把 `fixtures/fake_findings.json` 写入 Detection/Finding/Evidence。
- 原因：先跑通「上传 → 任务 → 卡片 → 复核页」骨架，真实流水线在 Phase 1–4 逐步替换内部实现。
- 影响：`_apply_fixture` 是唯一占位点；替换时保持 Job/Finding/Evidence 接口不变。

## D004 Job 队列用 SQLite 轮询，单 worker

- 决策：`workers/queue.py` 轮询 `Job.status=queued`，`asyncio.to_thread` 执行处理函数。
- 原因：Phase 0 无并发需求；PROMPT §14 要求同一素材串行、跨素材并行，后续再加 `asyncio.Semaphore(4)`。
- 影响：多 worker 前需把认领改为条件更新（`UPDATE ... WHERE status='queued'`），代码中已留注释。

## D003 SQLite + WAL

- 决策：`connect_args={"check_same_thread": False}`，连接时 `journal_mode=WAL`、`foreign_keys=ON`。
- 原因：worker 线程与请求线程共享同一库文件。
- 影响：换 PostgreSQL 只需改 `DATABASE_URL`（SQLModel 层不依赖 SQLite 特性）。

## D002 FastAPI lifespan 内启动 worker

- 决策：`app/main.py` 的 lifespan 启动 `worker_loop`，关闭时取消。
- 原因：Phase 0 单进程跑通；Phase 7 拆成 `app + worker` 两个容器。
- 影响：`TestClient(app)` 也会拉起 worker，端到端测试无需额外进程。

## D001 目录结构与 PROMPT §5 对齐

- 决策：严格按 PROMPT §5 建目录；补充 `pyproject.toml`、`app/workers/run.py`（后续）、`fixtures/eval.jsonl`、`templates/base.html`。
- 原因：提示词声明目录「必须遵循」，补的是正文已引用但树里漏列的文件。
- 影响：新增模块先确认是否已有约定位置。
