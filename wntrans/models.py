"""数据结构定义。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

# 词条/实体类别
CATEGORIES = (
    "person",      # 人物
    "sect",        # 门派 / 组织
    "place",       # 地名
    "technique",    # 功法 / 招式 / 秘籍
    "item",        # 物品 / 法宝
    "event",       # 事件 / 典礼
    "title",       # 称谓（独立成条时；通常作为人物实体的 Form）
    "other",
)

# Form 表面形式的类型
FORM_TYPES = (
    "name",    # 正式姓名 / 专名
    "title",   # 身份称呼：师父、掌门、师姐……
    "alias",   # 别名 / 外号 / 号
    "sect",
    "place",
    "technique",
    "item",
    "event",
    "term",
)

# 入库状态
STATUS_AUTO = "auto"          # 流水线自动登记，待人工审核
STATUS_CONFIRMED = "confirmed"  # 人工确认 / 种子词
STATUS_CANDIDATE = "candidate"  # 规则发现但尚无译法
STATUS_REJECTED = "rejected"   # 人工驳回（不再参与检索）

VALID_STATUSES = (STATUS_AUTO, STATUS_CONFIRMED, STATUS_CANDIDATE, STATUS_REJECTED)

CATEGORY_ORDER = {
    "person": 0,
    "title": 1,
    "sect": 2,
    "place": 3,
    "technique": 4,
    "item": 5,
    "event": 6,
    "other": 9,
}

# 规则候选类型 -> 入库 category / form_type
KIND_TO_CATEGORY = {
    "person": "person",
    "daoist": "person",
    "title": "title",
    "sect": "sect",
    "place": "place",
    "technique": "technique",
    "event": "event",
    "other": "other",
}
KIND_TO_FORM_TYPE = {
    "person": "name",
    "daoist": "alias",
    "title": "title",
    "sect": "sect",
    "place": "place",
    "technique": "technique",
    "event": "event",
    "other": "term",
}


@dataclass
class Entity:
    """一个概念实体：一个人、一个门派、一个地方、一部功法……

    人物的称呼演变体现在该实体下的多个 Form 上，而不是改 canonical 译法。
    """

    id: str
    canonical_zh: str
    canonical_en: Optional[str]
    category: str = "other"
    first_chapter: Optional[int] = None
    status: str = STATUS_AUTO
    notes: Optional[str] = None


@dataclass
class Form:
    """一个中文表面形式及其在本形式下的英文译法。

    例：entity=林玄，surface_zh=掌门，en=Sect Leader，
    chapter_from=6（第 6 章接任掌门后适用）。
    同一个 surface_zh=掌门 可以挂在不同 entity 下（青云门林玄 / 血煞门血魔老祖），
    构成需要按上下文消歧的多义 sense。
    """

    id: Optional[int]
    entity_id: str
    surface_zh: str
    en: Optional[str] = None
    form_type: str = "name"
    chapter_from: Optional[int] = None
    chapter_to: Optional[int] = None
    context_hint: Optional[str] = None
    priority: int = 100
    status: str = STATUS_AUTO
    source_chapter: Optional[int] = None
    occurrences: int = 0
    last_chapter: Optional[int] = None


@dataclass
class Relation:
    id: Optional[int]
    from_entity: str
    to_entity: str
    rel: str
    chapter_from: Optional[int] = None
    chapter_to: Optional[int] = None
    note: Optional[str] = None


@dataclass
class Candidate:
    """规则预扫描发现的疑似新专名（尚未入术语库）。"""

    surface: str
    kind: str
    start: int
    end: int
    raw: str = ""
    is_core: bool = False  # 仅后缀本身（如「掌门」），区别于带前缀的完整词（如「老掌门」）
    head: str = ""  # 完整词裁掉停用首字后的前缀部分（如「青云门」的「青云」）


@dataclass
class ProposedTerm:
    """翻译模型返回的新词条建议。"""

    zh: str
    en: Optional[str] = None
    category: str = "other"
    form_type: str = "term"
    entity_zh: Optional[str] = None  # 若这是某已知实体的新称呼，给其实体中文名
    entity_id: Optional[str] = None
    note: str = ""


@dataclass
class TranslationResult:
    translation: str
    new_terms: list[ProposedTerm] = field(default_factory=list)
    notes: str = ""
    provider: str = ""


@dataclass
class SelectedForm:
    form: Form
    score: float
    tier: str  # matched | entity | relation
    reasons: list[str] = field(default_factory=list)


@dataclass
class Selection:
    chapter_no: int
    selected: list[SelectedForm]
    block: str
    matched_surfaces: dict[str, int]
    omitted: int = 0
    token_estimate: int = 0
    # surface -> 该词在本章被选中的全部 sense（用于多义消歧与 Mock 造句）
    senses: dict[str, list[SelectedForm]] = field(default_factory=dict)
    # entity_id -> 该实体所有已知中文表面（用于上下文支持度计算）
    entity_surfaces: dict[str, list[str]] = field(default_factory=dict)


@dataclass
class ChapterReport:
    chapter_no: int
    path: str
    status: str  # done | skipped | failed
    output_path: Optional[str] = None
    selected_forms: int = 0
    token_estimate: int = 0
    new_forms: int = 0
    linked_forms: int = 0
    conflicts: int = 0
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    registration: dict = field(default_factory=dict)
