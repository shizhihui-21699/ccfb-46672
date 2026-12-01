"""新专名登记与称呼演变维护。

两条自动机制（都只产生 ``auto`` 状态条目，人工可在 CLI 审核）：

1. :func:`register_proposals`：登记模型回传的 new_terms。
   - 全新表面 -> 新建 Entity + Form；
   - 已知表面 + 相同译法 -> 计一次复现；
   - 已知表面 + 不同译法且未指定实体 -> 记 ``conflict`` 事件，不覆盖；
   - 指定 ``entity_zh`` -> 作为该实体的新称呼 Form（身份演变的关键入口）。

2. :func:`reconcile_title_senses`：用本章文本里「称呼词 ↔ 人物名」的邻接共现，
   把新出现的称呼挂到正确人物实体上，并为同一表面（如「掌门」）补全不同人物的
   义项 —— 这正是「师父后来叫掌门」「两派都有掌门」能被建模而不被强行统一的
   兜底机制（模型显式回传 entity_zh 时优先走第 1 条）。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from .matcher import TrieMatcher
from .models import (
    ProposedTerm,
    STATUS_AUTO,
    STATUS_CANDIDATE,
    STATUS_CONFIRMED,
)
from .storage import GlossaryStore

# 这些通用身份词不自动挂靠到某个具体人物（保留为概念级条目）
GENERIC_TITLE_SKIP = {
    "弟子", "徒弟", "徒儿", "门人", "门徒", "众弟子", "弟子们", "徒弟们",
    "执法弟子", "外门弟子", "内门弟子", "记名弟子",
}

# 邻接判定：称呼区间与人物区间的字符间隙上限
ADJACENCY_GAP = 12

# 区间之间若出现句界/小句界/引号字符，说明两者不在同一小句，不做邻接链接。
# 自动邻接只做高精度的同小句绑定；跨小句/对话的指代由模型 entity_zh 与人工审核处理。
# 典型反例：「师父！」沈舟喊道（说话人≠称呼对象）；
# 「师父站在眼前……都是沈舟的道」（句末人物是体验者，不是被称呼者）。
_BOUNDARY_CHARS = set(
    "。！？!?；;\n，,、：:"
    "“”‘’\"'「」『』"
)


def _crosses_boundary(
    a: tuple[int, int], b: tuple[int, int], text: str
) -> bool:
    """两个区间之间的文本是否含句界/引号（不在同一小句）。"""
    if a[1] <= b[0]:  # a 在 b 前
        lo, hi = a[1], b[0]
    elif b[1] <= a[0]:  # b 在 a 前
        lo, hi = b[1], a[0]
    else:
        return False  # 区间重叠
    return any(ch in _BOUNDARY_CHARS for ch in text[lo:hi])


def _is_possessive_de(title_interval: tuple[int, int], person_interval: tuple[int, int],
                      text: str) -> bool:
    """人物与称呼间隔恰好一个「的」：{人物}的{称呼} —— 称呼属于被领有者，
    不能把该称呼挂到这个人物名下（如「林玄的亲传弟子」里弟子是苏晚）。"""
    if person_interval[1] <= title_interval[0]:
        between = text[person_interval[1]:title_interval[0]]
    elif title_interval[1] <= person_interval[0]:
        between = text[title_interval[1]:person_interval[0]]
    else:
        return False
    return between == "的"


@dataclass
class RegistrationResult:
    new_form_ids: list[int] = field(default_factory=list)
    created_entity_ids: list[str] = field(default_factory=list)
    added_forms: int = 0
    bumped: int = 0
    conflicts: list[dict] = field(default_factory=list)


def normalize_en(en: Optional[str]) -> str:
    return re.sub(r"\s+", " ", (en or "").strip().lower())


def register_proposals(
    store: GlossaryStore,
    chapter_no: int,
    proposals: list[ProposedTerm],
) -> RegistrationResult:
    res = RegistrationResult()
    for p in proposals:
        zh = (p.zh or "").strip()
        if not zh:
            continue
        en = (p.en or "").strip() or None
        cat = p.category or "other"
        ftype = p.form_type or "term"
        status = STATUS_AUTO if en else STATUS_CANDIDATE

        eid = p.entity_id
        if not eid and p.entity_zh:
            ent = store.find_entity_by_zh(p.entity_zh.strip())
            if ent is not None:
                eid = ent.id

        existing_all = store.forms_for_surface(zh, usable_only=False)

        if eid is None:
            # 已有同表面条目：译法一致 => 复现；不一致 => 冲突待审，绝不覆盖
            agree = None
            for f in existing_all:
                if en and f.en and normalize_en(f.en) == normalize_en(en):
                    agree = f
                    break
            if agree is not None:
                store.bump_occurrence(agree.id, chapter_no)
                res.bumped += 1
                continue
            if existing_all:
                detail = {
                    "zh": zh,
                    "proposed_en": en,
                    "chapter": chapter_no,
                    "existing": [
                        {"form_id": f.id, "en": f.en, "entity_id": f.entity_id,
                         "status": f.status}
                        for f in existing_all
                    ],
                }
                store.record_event("conflict", chapter_no, detail)
                res.conflicts.append(detail)
                continue

            # 全新专名：建实体 + 首个形式
            ent = store.upsert_entity(
                canonical_zh=zh,
                canonical_en=en,
                category=cat,
                first_chapter=chapter_no,
                status=STATUS_AUTO if en else STATUS_CANDIDATE,
            )
            eid = ent.id
            f = store.add_form(
                entity_id=eid, surface_zh=zh, en=en, form_type=ftype,
                chapter_from=chapter_no, status=status, source_chapter=chapter_no,
            )
            res.new_form_ids.append(f.id)
            res.created_entity_ids.append(eid)
            res.added_forms += 1
        else:
            # 显式归属到已知实体（新称呼/新义项）
            f = store.add_form(
                entity_id=eid, surface_zh=zh, en=en, form_type=ftype,
                chapter_from=chapter_no, status=status, source_chapter=chapter_no,
                context_hint=p.note or None,
            )
            if f.id not in res.new_form_ids:
                res.new_form_ids.append(f.id)
            res.added_forms += 1
            if en and ftype == "name":
                ent = store.get_entity(eid)
                if ent and not ent.canonical_en:
                    store.upsert_entity(
                        canonical_zh=ent.canonical_zh, canonical_en=en,
                        category=ent.category, entity_id=eid,
                    )
    return res


def _gap(a: tuple[int, int], b: tuple[int, int]) -> int:
    a1, a2 = a
    b1, b2 = b
    if a2 <= b1:
        return b1 - a2
    if b2 <= a1:
        return a1 - b2
    return 0


def _person_surface_index(store: GlossaryStore) -> dict[str, set[str]]:
    """person 类实体的**名字/别名**表面 -> 实体 id 集合（同名多实体时一对多）。

    只索引 name/alias：称呼形式（掌门/师父……）不能当作「人物名」参与邻接
    查找，否则称呼命中会匹配到自己挂在人物下的同名 Form，产生 gap=0 的自匹配。
    """
    index: dict[str, set[str]] = {}
    for ent in store.list_entities():
        if ent.category != "person":
            continue
        for f in store.forms_of_entity(ent.id):
            if f.en and f.form_type in ("name", "alias"):
                index.setdefault(f.surface_zh, set()).add(ent.id)
    return index


def _nearest_person(
    title_interval: tuple[int, int],
    matches: list,
    person_index: dict[str, set[str]],
    text: str = "",
) -> Optional[tuple[set[str], str, int]]:
    best = None
    for pm in matches:
        eids = person_index.get(pm.surface)
        if not eids:
            continue
        p_interval = (pm.start, pm.end)
        if p_interval == title_interval:
            continue  # 称呼命中自身
        gap = _gap(title_interval, p_interval)
        if gap > ADJACENCY_GAP:
            continue
        if text and _crosses_boundary(title_interval, p_interval, text):
            continue
        if text and _is_possessive_de(title_interval, p_interval, text):
            continue
        rank = (gap, abs(pm.start - title_interval[0]))
        if best is None or rank < best[0]:
            best = (rank, eids, pm.surface, gap)
    if best is None:
        return None
    return best[1], best[2], best[3]  # type: ignore[return-value]


def reconcile_title_senses(
    store: GlossaryStore,
    chapter_no: int,
    text: str,
    focus_form_ids: list[int],
    matcher: TrieMatcher,
) -> dict[str, int]:
    """补全称呼义项并把新称呼挂到人物实体。返回统计。"""
    matches = matcher.scan(text)
    person_index = _person_surface_index(store)
    title_surfaces = {
        f.surface_zh
        for f in store.usable_forms()
        if f.form_type == "title"
    }

    senses_added = 0
    linked = 0

    # 1) 本章所有「称呼命中」：为邻接人物补缺失义项
    for tm in matches:
        if tm.surface not in title_surfaces or tm.surface in GENERIC_TITLE_SKIP:
            continue
        nearest = _nearest_person((tm.start, tm.end), matches, person_index, text)
        if nearest is None:
            continue
        eids, person_surf, _gap = nearest
        existing_en = next(
            (f.en for f in store.forms_for_surface(tm.surface) if f.en), None
        )
        for eid in eids:
            if any(
                f.surface_zh == tm.surface
                for f in store.forms_of_entity(eid)
            ):
                continue
            store.add_form(
                entity_id=eid,
                surface_zh=tm.surface,
                en=existing_en or tm.surface,
                form_type="title",
                chapter_from=chapter_no,
                context_hint=f"第{chapter_no}章与「{person_surf}」邻接共现，自动补全称呼义项",
                status=STATUS_AUTO,
                source_chapter=chapter_no,
            )
            store.record_event(
                "sense_added", chapter_no,
                {"surface": tm.surface, "entity_id": eid, "near": person_surf},
            )
            senses_added += 1

    # 2) 本章新登记、目前还挂在临时（非 person）实体上的称呼 Form：
    #    按邻接结果移动到人物实体（目标已有同义项时 move_form 会合并）
    focus_set = set(focus_form_ids or [])
    for fid in focus_set:
        f = store.get_form(fid)
        if f is None or f.form_type != "title":
            continue
        if f.surface_zh in GENERIC_TITLE_SKIP:
            continue
        ent = store.get_entity(f.entity_id)
        if ent is not None and ent.category == "person":
            continue
        best_eid: Optional[str] = None
        best_gap = ADJACENCY_GAP + 1
        for tm in (m for m in matches if m.surface == f.surface_zh):
            nearest = _nearest_person((tm.start, tm.end), matches, person_index, text)
            if nearest is None:
                continue
            eids, _person_surf, gap = nearest
            if gap < best_gap:
                best_gap = gap
                best_eid = sorted(eids)[0]
        if best_eid is not None and best_eid != f.entity_id:
            old_eid = f.entity_id
            store.move_form(fid, best_eid)
            store.delete_entity_if_empty(old_eid)
            store.record_event(
                "title_link", chapter_no,
                {"form_id": fid, "surface": f.surface_zh,
                 "from_entity": old_eid, "to_entity": best_eid},
            )
            linked += 1

    return {"senses_added": senses_added, "linked": linked}
