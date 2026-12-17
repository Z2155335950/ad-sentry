ifeq ($(wildcard .venv/Scripts/python.exe),)
PYTHON ?= python
else
PYTHON ?= .venv/Scripts/python.exe
endif

.PHONY: p0 p1 p2 p3 p4 p5 p7 p8 eval eval-live eval-live-offline eval-blind eval-blind-real eval-blind-customer eval-blind-digitaling eval-holdout eval-holdout-record blind-set blind-real customer-import digitaling-import verify-0 verify-1 verify-2 verify-3 verify-4 verify-5 verify-6 verify-7 verify-8 demo local-demo demo-live demo-live-check demo-run demo-real demo-feishu demo-pack cleanup test lint acceptance run fetch-matter fetch-logo-clip fetch-fastsam batch-check

# 下载可选 BiRefNet 抠图模型（约 224MB，不进仓库；缺失时自动回退 GrabCut）
fetch-matter:
	$(PYTHON) scripts/fetch_matter_model.py

# 下载可选 FastSAM-s 实例提案模型（约 47MB，AGPL-3.0，仅比赛演示用；缺失时自动回退）
fetch-fastsam:
	$(PYTHON) scripts/fetch_fastsam_model.py

# 下载可选 CLIP 视觉复核模型（默认 int8 约 89MB；--fp32 约 351MB，不进仓库）
fetch-logo-clip:
	$(PYTHON) scripts/fetch_logo_clip_model.py

# Phase 0 验收：上传样例图，5 秒内产出 fixture 卡片
p0:
	$(PYTHON) scripts/p0_check.py

# Phase 1 验收：15 秒视频输出关键帧、OCR 文本、ASR 转写 JSON
p1:
	$(PYTHON) scripts/p1_check.py

# Phase 2 验收：植入素材命中图搜 / 名人 / BGM，干净素材零 P0/P1
p2:
	$(PYTHON) scripts/p2_check.py

# Phase 3 验收：logo / 商标词 / 政策 RAG 单测 + 端到端植入命中
p3:
	$(PYTHON) -m pytest tests/test_trademark.py tests/test_policy.py tests/test_tools_logo.py -q
	$(PYTHON) scripts/p3_check.py

# 阶段验收入口：make verify-N（N 对应 Phase N）
verify-0: p0
verify-1: p1
verify-2: p2
verify-3: p3

# Phase 4 验收：授权书状态（有效/过期/地域不符）+ 复核动作落库
p4:
	$(PYTHON) -m pytest tests/test_ledger_status.py tests/test_ledger_extract.py \
		tests/test_ledger_gate.py tests/test_ledger_api.py -q
	$(PYTHON) scripts/p4_check.py

verify-4: p4

# Phase 5 验收：飞书事件 → 建任务 → 回执 + 卡片（mock 回环）
p5:
	$(PYTHON) -m pytest tests/test_feishu_events.py tests/test_feishu_client.py \
		tests/test_feishu_api.py -q
	$(PYTHON) scripts/p5_check.py

verify-5: p5

# Phase 6 验收：Verifier / 指标单测 + 评测报告与消融表
eval:
	$(PYTHON) -m pytest tests/test_agent_verifier.py tests/test_eval_metrics.py \
		tests/test_eval_report.py tests/test_eval_live.py tests/test_eval_set.py -q
	$(PYTHON) -m app.eval.run_eval

verify-6: eval

# 真实工具评测：需要 Google Vision / AWS Rekognition / ACRCloud 凭证；
# 缺凭证时只写一份 BLOCKED 报告，不伪造指标
eval-live:
	$(PYTHON) -m app.eval.live --split all

# 只跑不需要外部凭证的 live 用例（本地图库 / 本地人脸 / OCR / 商标词 / 政策）
eval-live-offline:
	$(PYTHON) -m app.eval.live --offline-only

# 元素拆分盲测：先生成合成种子集，再跑 split_frame 并输出 IoU/召回/延迟报告
blind-set:
	$(PYTHON) scripts/make_blind_eval.py

eval-blind: blind-set
	$(PYTHON) -m app.eval.blind

# real-photo 盲测：真实照片素材合成的广告布局（非客户广告）
blind-real:
	$(PYTHON) scripts/make_blind_real.py

eval-blind-real: blind-real
	$(PYTHON) -m app.eval.blind --manifest fixtures/eval_blind/real_manifest.jsonl --report-prefix eval_blind_real_report

# 客户图导入：把图放进 fixtures/eval_blind/customer/images/ 后运行
customer-import:
	$(PYTHON) scripts/import_blind_customer.py

eval-blind-customer:
	$(PYTHON) -m app.eval.blind --manifest fixtures/eval_blind/customer_manifest.jsonl --report-prefix eval_blind_customer_report

# 公开案例代理集（数英）：不是客户素材，图片默认 gitignore
digitaling-import:
	$(PYTHON) scripts/import_blind_customer.py --images-dir fixtures/eval_blind/digitaling_public_ads/images --manifest fixtures/eval_blind/digitaling_public_ads/manifest.jsonl --preannotation fixtures/eval_blind/digitaling_public_ads/preannotation.json --sheet fixtures/eval_blind/digitaling_public_ads/annotation.md --id-prefix digitaling --source "digitaling public case page" --license "public case page; internal evaluation only" --sheet-title "公开案例图标注表"

eval-blind-digitaling:
	$(PYTHON) -m app.eval.blind --manifest fixtures/eval_blind/digitaling_public_ads/manifest_reviewed.jsonl --report-prefix eval_blind_digitaling_report

# 留出集检索覆盖评测（30 张公开品牌官网图；--record 会消耗 30 次 SerpAPI 额度）
eval-holdout:
	$(PYTHON) scripts/eval_serpapi_blind.py --sources fixtures/eval_blind/holdout_public_ads/sources.json --report-prefix holdout_serpapi_report

# 首次录制留出集（每张 1 次 SerpAPI 额度，共 30 次；录制后 eval-holdout 免费回放）
eval-holdout-record:
	$(PYTHON) scripts/eval_serpapi_blind.py --record --sources fixtures/eval_blind/holdout_public_ads/sources.json --report-prefix holdout_serpapi_report

# Phase 7 验收：TTL 清理（记录 + 文件）+ 部署产物 + 五场景离线回放
p7:
	$(PYTHON) -m pytest tests/test_cleanup.py tests/test_demo_api.py -q
	$(PYTHON) scripts/p7_check.py

verify-7: p7 demo

# 演示入口：离线回放五个场景并打印现场 URL
demo:
	$(PYTHON) scripts/demo_check.py

# 本地平替 demo：本地 pHash 图库 + OpenCV 人脸检测，不调用 Google/AWS
local-demo:
	$(PYTHON) scripts/local_demo_check.py

# Phase 8 验收：全量单测 + 延迟达标 + 干净集误报 + 五场景彩排
p8:
	$(PYTHON) -m pytest -q
	$(PYTHON) scripts/p8_check.py

verify-8: p8

# 批量 50 张压测：临时服务 + 独立库，输出总时长与 p50/p90（目标 ≤180s）
batch-check:
	$(PYTHON) scripts/batch_check.py

# 手动清理一次过期素材
cleanup:
	$(PYTHON) -m app.workers.cleanup --once

test:
	$(PYTHON) -m pytest

lint:
	$(PYTHON) -m ruff check .

# 端到端验收：真实留出集图片，离线跑单张 + 批量全流程（不耗外部额度）
acceptance:
	$(PYTHON) scripts/acceptance_check.py

run:
	$(PYTHON) -m uvicorn app.main:app --reload --port 8000

# 离线演示回放：/demo 五个预置场景 + /demo/holdout 30 张；不联网
demo-run:
	DEMO_MODE=true $(PYTHON) -m uvicorn app.main:app --reload --port 8000

# 离线真实检测：真实 OCR/拆分 + 本地图库 + 缓存回放；给 /batch 与 /demo/replay30 用
demo-real:
	$(PYTHON) -m uvicorn app.main:app --reload --port 8000 --env-file .env.offline-real

# 飞书演示：离线真实检测 + 打开飞书长连接；卡片按钮回链 PUBLIC_BASE_URL
demo-feishu:
	$(PYTHON) scripts/run_demo_feishu.py

# 打包演示素材（30 留出集 + 3 真实高风险素材 + 清单 + 录屏说明）到 data/deliverables/
demo-pack:
	$(PYTHON) scripts/package_holdout_zip.py

# 联网演示 profile 预检：只读 .env.demo/.env，不发网络请求
demo-live-check:
	$(PYTHON) scripts/check_demo_profile.py

# 联网演示服务：预检通过后启动；Ctrl-C 停止；日常离线仍用 make run
demo-live: demo-live-check
	$(PYTHON) -m uvicorn app.main:app --env-file .env.demo --port 8000
