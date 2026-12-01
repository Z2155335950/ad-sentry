"""测试环境：独立 SQLite 与独立 DATA_DIR，避免污染开发库。必须在导入 app 之前设置环境变量。"""

import os
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEST_DB = ROOT / "data" / "test_adsentry.db"
TEST_DATA = ROOT / "data" / "test_data"

for suffix in ("", "-wal", "-shm"):
    Path(str(TEST_DB) + suffix).unlink(missing_ok=True)
shutil.rmtree(TEST_DATA, ignore_errors=True)
TEST_DATA.mkdir(parents=True, exist_ok=True)

os.environ["DATABASE_URL"] = f"sqlite:///{TEST_DB.as_posix()}"
os.environ["DATA_DIR"] = str(TEST_DATA)
os.environ["APP_HMAC_SECRET"] = "test-secret"
os.environ["FIXTURES_DIR"] = str(ROOT / "fixtures")
os.environ["WATCHLISTS_DIR"] = str(ROOT / "data" / "watchlists")
# 单测不跑真实 OCR/ASR/ffmpeg；抽取层有独立单测与 p1 端到端验收
os.environ["EXTRACT_ENABLED"] = "false"
# 单测不加载 224MB 抠图模型（开发机可能已下载）；抠图路径由 test_matting 注入假会话覆盖
os.environ["ELEMENT_MATTER_MODE"] = "off"
# 单测不加载 351MB CLIP 视觉模型；logo 复核由 test_logo_clip 注入假打分器覆盖
os.environ["LOGO_CLIP_MODE"] = "off"
os.environ["ELEMENT_CLIP_KIND_MODE"] = "off"
# HOG 行人检测在空白/合成测试图上结果不稳定，单测默认关闭，由 test_elements 注入假检测器
os.environ["ELEMENT_PERSON_HOG"] = "false"
# 千问 VL 语义提案默认关闭；单测由 test_qwen_vl / test_elements 注入假客户端
os.environ["ELEMENT_VLM_MODE"] = "off"
# 产品框精修会加载 FastSAM + CLIP 模型；单测关闭，选择逻辑由假提案覆盖
os.environ["ELEMENT_PRODUCT_REFINE"] = "false"
# 骨架测试依赖 fixtures/fake_findings.json；工具层有独立单测与 p2 端到端验收
os.environ["TOOLS_ENABLED"] = "false"
os.environ["TOOLS_MODE"] = "mock"
# 单测默认关闭 SerpAPI exact 第二遍；相关用例在 test_serpapi 中显式开启
os.environ["SERPAPI_EXACT_PASS"] = "off"
# ORB 复核会抓外部缩略图；单测默认关闭，相关用例注入本地图片
os.environ["ORB_VERIFY"] = "false"
# 屏蔽本机 .env 里的真实凭证，保证单测结果与开发机状态无关
for _key in (
    "ANTHROPIC_API_KEY",
    "GOOGLE_VISION_API_KEY",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "SERPAPI_API_KEY",
    "ACRCLOUD_HOST",
    "ACRCLOUD_ACCESS_KEY",
    "ACRCLOUD_ACCESS_SECRET",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "DASHSCOPE_API_KEY",
    "FEISHU_APP_ID",
    "FEISHU_APP_SECRET",
    "FEISHU_ENCRYPT_KEY",
    "FEISHU_BITABLE_APP_TOKEN",
    "FEISHU_BITABLE_TABLE_ID",
):
    os.environ[_key] = ""
# 飞书入口只验证事件处理与 mock outbox，不连真实开放平台
os.environ["FEISHU_ENABLED"] = "true"
os.environ["FEISHU_MODE"] = "mock"
os.environ["FEISHU_VERIFICATION_TOKEN"] = "test-token"
Path(TEST_DATA / "feishu_outbox.jsonl").unlink(missing_ok=True)


def sample_image_bytes() -> bytes:
    return (ROOT / "fixtures" / "media" / "sample_image.png").read_bytes()
