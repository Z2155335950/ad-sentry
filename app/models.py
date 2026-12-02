"""领域模型，字段与 PROMPT.md §6 保持一致；改字段须同步更新 PROMPT。"""

from __future__ import annotations

from datetime import UTC, date, datetime
from enum import StrEnum

from sqlalchemy import JSON, Column, Text
from sqlmodel import Field, SQLModel


def utcnow() -> datetime:
    return datetime.now(UTC)


class MediaType(StrEnum):
    image = "image"
    video = "video"


class Category(StrEnum):
    logo = "logo"
    copyright_image = "copyright_image"
    # celebrity 同时承载「肖像/人脸」与「识别出的公众人物」：前者 P2，后者 P1。
    # 保持历史键名，是为了复用已有评测真值与缓存；展示层统一叫「肖像权」。
    celebrity = "celebrity"
    bgm = "bgm"
    trademark_text = "trademark_text"
    # 广告合规：绝对化用语、医疗功效等离线词表命中，不是侵权判定。
    ad_claim = "ad_claim"
    policy = "policy"
    ai_generated = "ai_generated"
    font = "font"
    license = "license"


CATEGORY_LABELS: dict[str, str] = {
    Category.logo.value: "商标标识",
    Category.copyright_image.value: "版权图像",
    Category.celebrity.value: "肖像权",
    Category.bgm.value: "背景音乐",
    Category.trademark_text.value: "商标词与文案",
    Category.ad_claim.value: "广告合规",
    Category.policy.value: "平台政策",
    Category.ai_generated.value: "AI 生成",
    Category.font.value: "字体",
    Category.license.value: "授权",
}


class Level(StrEnum):
    P0 = "P0"
    P1 = "P1"
    P2 = "P2"
    P3 = "P3"


LEVEL_ORDER: dict[str, int] = {
    Level.P0.value: 0,
    Level.P1.value: 1,
    Level.P2.value: 2,
    Level.P3.value: 3,
}


class JobStatus(StrEnum):
    queued = "queued"
    running = "running"
    done = "done"
    failed = "failed"


class ReviewStatus(StrEnum):
    pending = "pending"
    confirmed = "confirmed"
    rejected = "rejected"


class ElementKind(StrEnum):
    product = "product"
    background = "background"
    person = "person"
    logo = "logo"
    watermark = "watermark"
    decoration = "decoration"
    text = "text"
    other = "other"


ELEMENT_KIND_LABELS: dict[str, str] = {
    ElementKind.product.value: "产品主体",
    ElementKind.background.value: "背景",
    ElementKind.person.value: "人物",
    ElementKind.logo.value: "logo / 标识",
    ElementKind.watermark.value: "水印",
    ElementKind.decoration.value: "装饰元素",
    ElementKind.text.value: "文字",
    ElementKind.other.value: "其他",
}


class ReviewActionType(StrEnum):
    confirm = "confirm"
    reject = "reject"


class LicenseStatus(StrEnum):
    effective = "effective"
    expiring_soon = "expiring_soon"
    expired = "expired"
    out_of_territory = "out_of_territory"
    out_of_media = "out_of_media"
    out_of_scope = "out_of_scope"
    needs_review = "needs_review"


class Asset(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    sha256: str = Field(index=True)
    media_type: str = Field(index=True)
    path: str
    duration: float | None = None
    width: int | None = None
    height: int | None = None
    c2pa: dict | None = Field(default=None, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=utcnow)
    expires_at: datetime | None = None


class AssetPlan(SQLModel, table=True):
    """每张素材的确定性调度决策（规则版 planner 输出，供页面解释与复现）。"""

    id: int | None = Field(default=None, primary_key=True)
    asset_id: int = Field(foreign_key="asset.id", index=True, unique=True)
    job_id: int | None = Field(default=None, foreign_key="job.id", index=True)
    payload: dict = Field(default_factory=dict, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class Job(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    asset_id: int = Field(foreign_key="asset.id", index=True)
    status: str = Field(default=JobStatus.queued.value, index=True)
    stage: str | None = None
    error: str | None = None
    created_at: datetime = Field(default_factory=utcnow)
    started_at: datetime | None = None
    finished_at: datetime | None = None


class Batch(SQLModel, table=True):
    """一次批量上传会话；逐文件的结果挂在 BatchItem 上。"""

    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(default="", sa_column=Column(Text))
    total: int = 0
    created_at: datetime = Field(default_factory=utcnow)


class BatchItem(SQLModel, table=True):
    """批量中的单个文件；文件级失败（类型 / 大小）也保留一行，便于页面如实列出。"""

    id: int | None = Field(default=None, primary_key=True)
    batch_id: int = Field(foreign_key="batch.id", index=True)
    job_id: int | None = Field(default=None, foreign_key="job.id", index=True)
    asset_id: int | None = Field(default=None, foreign_key="asset.id", index=True)
    filename: str = Field(default="", sa_column=Column(Text))
    position: int = Field(default=0, index=True)
    error: str | None = Field(default=None, sa_column=Column(Text))
    created_at: datetime = Field(default_factory=utcnow)


class Detection(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    job_id: int = Field(foreign_key="job.id", index=True)
    asset_id: int = Field(foreign_key="asset.id", index=True)
    tool: str
    raw: dict | None = Field(default=None, sa_column=Column(JSON))
    confidence: float | None = None
    cost_usd: float = 0.0


class Finding(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    asset_id: int = Field(foreign_key="asset.id", index=True)
    category: str = Field(index=True)
    level: str = Field(index=True)
    confidence: float | None = None
    suggestion: str = Field(default="", sa_column=Column(Text))
    review_status: str = Field(default=ReviewStatus.pending.value, index=True)
    dedupe_key: str = Field(default="", index=True)


class Evidence(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    finding_id: int = Field(foreign_key="finding.id", index=True)
    kind: str = Field(index=True)
    ref_url: str | None = None
    ref_record_id: str | None = None
    bbox: str | None = None
    t_start: float | None = None
    t_end: float | None = None
    clause_id: str | None = None
    note: str | None = Field(default=None, sa_column=Column(Text))


class Element(SQLModel, table=True):
    """素材拆分出的独立图像元素；每个元素单独裁剪、单独反查。"""

    id: int | None = Field(default=None, primary_key=True)
    asset_id: int = Field(foreign_key="asset.id", index=True)
    job_id: int | None = Field(default=None, foreign_key="job.id", index=True)
    frame_index: int = Field(default=0, index=True)
    timestamp: float | None = None
    kind: str = Field(index=True)
    label: str = ""
    bbox: str = ""
    crop_path: str = ""
    frame_path: str = ""
    confidence: float | None = None
    # auto:face / auto:logo / auto:ocr / auto:cutout / manual
    source: str = Field(default="auto", index=True)
    # pending | ok | empty | unavailable | off | error
    search_status: str = Field(default="pending", index=True)
    search_note: str = Field(default="", sa_column=Column(Text))
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class ElementMatch(SQLModel, table=True):
    """元素级反向检索命中的来源；相似度是元素裁剪图与来源的匹配分。"""

    id: int | None = Field(default=None, primary_key=True)
    element_id: int = Field(foreign_key="element.id", index=True)
    provider: str = ""
    url: str = Field(default="", sa_column=Column(Text))
    title: str = Field(default="", sa_column=Column(Text))
    domain_kind: str = Field(default="unknown", index=True)
    match_type: str = ""
    similarity: float | None = None
    note: str | None = Field(default=None, sa_column=Column(Text))
    created_at: datetime = Field(default_factory=utcnow)


class ElementOutline(SQLModel, table=True):
    """元素的自动边界：GrabCut / 连通域轮廓 + 透明裁剪图。

    单独建表而不是给 Element 加列，是为了兼容已存在的 SQLite 库
    （``create_all`` 只会建新表，不会 ALTER 旧表）。
    """

    id: int | None = Field(default=None, primary_key=True)
    element_id: int = Field(foreign_key="element.id", index=True, unique=True)
    # 归一化多边形点 [[x, y], ...]；背景这类整幅元素可以没有多边形，只留 alpha 裁剪
    points: list | None = Field(default=None, sa_column=Column(JSON))
    cutout_path: str = ""
    method: str = Field(default="rect", index=True)
    created_at: datetime = Field(default_factory=utcnow)


class AssetReview(SQLModel, table=True):
    """素材级人工复核结论：审核员对系统「待确认」项的最终定级。

    和 Finding 的 ``ReviewAction`` 分开：后者是逐条信号确认，本表是
    「这张素材到底能不能投」的素材级结论，批次页和 CSV 直接读它。
    """

    id: int | None = Field(default=None, primary_key=True)
    asset_id: int = Field(foreign_key="asset.id", index=True, unique=True)
    decision: str = Field(default="", index=True)
    reviewer: str = Field(default="", sa_column=Column(Text))
    note: str = Field(default="", sa_column=Column(Text))
    # [{"key": "right:portrait", "label": "...", "state": "open|ok|na"}]
    items: list | None = Field(default=None, sa_column=Column(JSON))
    # 复核时的系统结论快照；之后系统结论变化时提示「结论已更新」
    system_level: str = ""
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class LicenseRecord(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    licensor: str = ""
    licensee: str = ""
    scope_type: str = ""
    scope_items: list | None = Field(default=None, sa_column=Column(JSON))
    territory: list | None = Field(default=None, sa_column=Column(JSON))
    media: list | None = Field(default=None, sa_column=Column(JSON))
    start: date | None = None
    end: date | None = None
    sublicensable: bool | None = None
    restrictions: list | None = Field(default=None, sa_column=Column(JSON))
    source_doc: str = ""
    field_confidence: dict | None = Field(default=None, sa_column=Column(JSON))
    status: str = Field(default=LicenseStatus.needs_review.value, index=True)


class AssetLicense(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    asset_id: int = Field(foreign_key="asset.id", index=True)
    license_id: int = Field(foreign_key="licenserecord.id", index=True)
    linked_by: str = ""
    linked_at: datetime = Field(default_factory=utcnow)


class Campaign(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    asset_id: int = Field(foreign_key="asset.id", index=True)
    platform: str = ""
    market: str = ""
    start: date | None = None
    end: date | None = None


class ReviewAction(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    finding_id: int = Field(foreign_key="finding.id", index=True)
    reviewer: str = "web"
    action: str
    reason: str = Field(default="", sa_column=Column(Text))
    created_at: datetime = Field(default_factory=utcnow)


class FeishuEvent(SQLModel, table=True):
    """飞书消息事件：message_id 唯一，用来做幂等去重与「任务完成后回推卡片」。"""

    id: int | None = Field(default=None, primary_key=True)
    event_id: str = Field(default="", index=True)
    message_id: str = Field(default="", index=True, unique=True)
    chat_id: str = Field(default="", index=True)
    job_id: int | None = Field(default=None, foreign_key="job.id", index=True)
    status: str = Field(default="received", index=True)
    note: str = Field(default="", sa_column=Column(Text))
    created_at: datetime = Field(default_factory=utcnow)


class ToolCall(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    job_id: int | None = Field(default=None, foreign_key="job.id", index=True)
    tool: str = Field(index=True)
    input_hash: str = ""
    ok: bool = True
    latency_ms: int | None = None
    cost_usd: float = 0.0
    error: str | None = None
    created_at: datetime = Field(default_factory=utcnow)


class ToolCache(SQLModel, table=True):
    key: str = Field(primary_key=True)
    tool: str = Field(index=True)
    result_json: dict | None = Field(default=None, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=utcnow)
