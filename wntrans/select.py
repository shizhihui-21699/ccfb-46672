"""按本章内容从术语库挑选要带给模型的条目（上下文预算管理）。

选择层级（优先级从高到低）：
0. ``matched``  —— 本章文本中实际命中的已知表面形式（含同一表面的全部义项）；
1. ``entity``   —— 命中实体的其他「在本章章节区间内生效」的称呼形式
                  （例如本章只出现「掌门」，也要带上该人物的「林玄」「师父」）；
2. ``relation`` —— 关系图一跳关联实体（人物所属门派等）。

随后在 token / 条数预算内按层级与得分贪心装入；超预算时丢弃低优先级条目并计数。
"""
from __future__ import annotations

import re
from collections import Counter
from typing import Optional

from .matcher import TrieMatcher
from .models import (
    CATEGORY_ORDER,
    Entity,
    Form,
    Selection,
    SelectedForm,
    STATUS_CONFIRMED,
    STATUS_REJECTED,
)
from .storage import GlossaryStore


def estimate_tokens(text: str) -> int:
    """粗略 token 估算：CJK 字≈1，英文单词≈1.3，数字串≈1。"""
    cjk = len(re.findall(r"[一-鿿]", text))
    words = len(re.findall(r"[A-Za-z]+", text))
    nums = len(re.findall(r"\d+", text))
    return int(cjk * 1.0 + words * 1.3 + nums) + max(0, len(text) - cjk) // 40


def form_active(form: Form, chapter_no: int) -> bool:
    if form.chapter_from is not None and chapter_no < form.chapter_from:
        return False
    if form.chapter_to is not None and chapter_no > form.chapter_to:
        return False
    return True


def format_range(form: Form) -> str:
    if form.chapter_from is None and form.chapter_to is None:
        return ""
    if form.chapter_from is not None and form.chapter_to is not None:
        return f"[Ch.{form.chapter_from}-{form.chapter_to}]"
    if form.chapter_from is not None:
        return f"[Ch.{form.chapter_from}+]"
    return f"[≤Ch.{form.chapter_to}]"


def _form_cost(sf: SelectedForm) -> int:
    f = sf.form
    return int(
        (estimate_tokens(f.surface_zh)
         + estimate_tokens(f.en or "")
         + estimate_tokens(f.context_hint or "")
         + 8)
        * 1.2
    )


def _entity_header_cost(ent: Optional[Entity]) -> int:
    if ent is None:
        return 12
    return estimate_tokens(ent.canonical_zh) + estimate_tokens(ent.canonical_en or "") + 12


def select_for_chapter(
    store: GlossaryStore,
    chapter_no: int,
    text: str,
    matcher: TrieMatcher,
    budget_tokens: int = 1500,
    max_entries: int = 80,
) -> Selection:
    matches = matcher.scan(text)
    counts = Counter(m.surface for m in matches)

    chosen: dict[int, SelectedForm] = {}

    # 层级 0：本章命中的所有形式（同一 surface 的多个 sense 全部保留）
    for surf, cnt in counts.items():
        for f in store.forms_for_surface(surf, usable_only=True):
            score = (
                100.0
                + cnt * 5.0
                + (50.0 if f.status == STATUS_CONFIRMED else 10.0)
                + f.priority * 0.1
            )
            chosen[f.id] = SelectedForm(
                form=f,
                score=score,
                tier="matched",
                reasons=[f"本章出现「{surf}」×{cnt}"],
            )

    entity_ids = {sf.form.entity_id for sf in chosen.values()}

    # 层级 1：同实体在本章生效的其他称呼
    tier1: list[SelectedForm] = []
    for eid in sorted(entity_ids):
        ent = store.get_entity(eid)
        ent_zh = ent.canonical_zh if ent else eid
        for f in store.forms_of_entity(eid):
            if f.id in chosen or not f.en or f.status == STATUS_REJECTED:
                continue
            if not form_active(f, chapter_no):
                continue
            tier1.append(
                SelectedForm(
                    form=f,
                    score=40.0 + f.priority * 0.1,
                    tier="entity",
                    reasons=[f"与本章命中的「{ent_zh}」属于同一实体的生效称呼"],
                )
            )

    # 层级 2：关系一跳
    tier2: list[SelectedForm] = []
    for rel in store.relations_from(entity_ids):
        other_id = rel.to_entity if rel.from_entity in entity_ids else rel.from_entity
        for f in store.forms_of_entity(other_id):
            if f.id in chosen or not f.en or f.status == STATUS_REJECTED:
                continue
            if not form_active(f, chapter_no):
                continue
            tier2.append(
                SelectedForm(
                    form=f,
                    score=25.0 + f.priority * 0.05,
                    tier="relation",
                    reasons=[f"关系「{rel.rel}」关联实体"],
                )
            )

    tier0_ordered = sorted(chosen.values(), key=lambda s: (-s.score, s.form.id or 0))
    tier1_ordered = sorted(tier1, key=lambda s: (-s.score, s.form.id or 0))
    tier2_ordered = sorted(tier2, key=lambda s: (-s.score, s.form.id or 0))
    ordered = tier0_ordered + tier1_ordered + tier2_ordered

    # 预算贪心：tier 顺序即优先级；已包含实体的头部成本只计一次
    selected: list[SelectedForm] = []
    included_entities: set[str] = set()
    cost = 0
    omitted = 0
    for sf in ordered:
        eid = sf.form.entity_id
        header_cost = 0 if eid in included_entities else _entity_header_cost(
            store.get_entity(eid)
        )
        fc = _form_cost(sf)
        if len(selected) >= max_entries:
            omitted += 1
            continue
        if cost + header_cost + fc > budget_tokens:
            if sf.tier == "matched" and not selected:
                # 极端情况：第一条命中就超预算，仍保留（不能丢掉本章核心词）
                pass
            else:
                omitted += 1
                continue
        selected.append(sf)
        included_entities.add(eid)
        cost += header_cost + fc

    senses: dict[str, list[SelectedForm]] = {}
    for sf in selected:
        if sf.tier == "matched":
            senses.setdefault(sf.form.surface_zh, []).append(sf)
    for v in senses.values():
        v.sort(key=lambda s: -s.score)

    entity_surfaces: dict[str, list[str]] = {}
    for eid in included_entities:
        entity_surfaces[eid] = [
            f.surface_zh
            for f in store.forms_of_entity(eid)
            if f.en and f.status != STATUS_REJECTED
        ]

    block = render_glossary_block(chapter_no, selected, store, senses)
    return Selection(
        chapter_no=chapter_no,
        selected=selected,
        block=block,
        matched_surfaces=dict(counts),
        omitted=omitted,
        token_estimate=estimate_tokens(block),
        senses=senses,
        entity_surfaces=entity_surfaces,
    )


def _group_key(ent: Optional[Entity]) -> tuple[int, str]:
    if ent is None:
        return (9, "zzz")
    return (CATEGORY_ORDER.get(ent.category, 9), ent.canonical_zh)


def render_glossary_block(
    chapter_no: int,
    selected: list[SelectedForm],
    store: GlossaryStore,
    senses: dict[str, list[SelectedForm]],
) -> str:
    by_entity: dict[str, list[SelectedForm]] = {}
    for sf in selected:
        by_entity.setdefault(sf.form.entity_id, []).append(sf)

    lines: list[str] = []
    lines.append(
        f"GLOSSARY — entries selected for Chapter {chapter_no} "
        f"({len(selected)} forms). These are the ONLY established renderings "
        "you must reuse."
    )
    lines.append(
        "Rules: (1) Translate each Chinese surface with its own English rendering; "
        "different forms of the same person (e.g. 林玄 / 师父 / 掌门) are different "
        "address forms with different meanings and validity periods — render the form "
        "that actually appears, NEVER normalize them into one title or name. "
        "(2) For a surface with several senses (see AMBIGUOUS), choose the sense "
        "supported by co-occurring names/sects in this chapter."
    )

    sections: list[tuple[str, list[str]]] = [
        ("PEOPLE & TITLES", []),
        ("SECTS & PLACES", []),
        ("TECHNIQUES / ITEMS / EVENTS", []),
    ]
    section_map = {"person": 0, "title": 0, "sect": 1, "place": 1}

    for eid, sfs in by_entity.items():
        ent = store.get_entity(eid)
        cat = ent.category if ent else "other"
        sec_idx = section_map.get(cat, 2)
        header_zh = ent.canonical_zh if ent else eid
        header_en = ent.canonical_en or ""
        sfs_sorted = sorted(
            sfs,
            key=lambda s: (
                0 if s.form.form_type == "name" else 1 if s.form.form_type == "title" else 2,
                s.form.chapter_from or 0,
                s.form.id or 0,
            ),
        )
        head = f"- {header_zh}"
        if header_en:
            head += f" = {header_en}"
        head += f"  [{cat}]"
        sections[sec_idx][1].append(head)
        for sf in sfs_sorted:
            f = sf.form
            rng = format_range(f)
            hint = f" — {f.context_hint}" if f.context_hint else ""
            sections[sec_idx][1].append(
                f"    · {f.surface_zh} → {f.en}{(' ' + rng) if rng else ''}{hint}"
            )

    for title, body in sections:
        if body:
            lines.append("")
            lines.append(f"[{title}]")
            lines.extend(body)

    ambiguous = {s: v for s, v in senses.items() if len(v) > 1}
    if ambiguous:
        lines.append("")
        lines.append("[AMBIGUOUS SURFACES — disambiguate by context]")
        for surf, sfs in sorted(ambiguous.items()):
            lines.append(f"- {surf}:")
            for i, sf in enumerate(sfs, 1):
                ent = store.get_entity(sf.form.entity_id)
                ent_zh = ent.canonical_zh if ent else sf.form.entity_id
                rng = format_range(sf.form)
                hint = f"；{sf.form.context_hint}" if sf.form.context_hint else ""
                lines.append(
                    f"    {i}. {surf} → {sf.form.en} — {ent_zh} "
                    f"({ent.category if ent else '?'}{(' ' + rng) if rng else ''}{hint})"
                )

    return "\n".join(lines)


def selection_to_dict(sel: Selection) -> dict:
    return {
        "chapter_no": sel.chapter_no,
        "token_estimate": sel.token_estimate,
        "omitted": sel.omitted,
        "matched_surfaces": sel.matched_surfaces,
        "selected": [
            {
                "form_id": sf.form.id,
                "entity_id": sf.form.entity_id,
                "surface_zh": sf.form.surface_zh,
                "en": sf.form.en,
                "form_type": sf.form.form_type,
                "chapter_from": sf.form.chapter_from,
                "chapter_to": sf.form.chapter_to,
                "context_hint": sf.form.context_hint,
                "status": sf.form.status,
                "score": round(sf.score, 2),
                "tier": sf.tier,
                "reasons": sf.reasons,
            }
            for sf in sel.selected
        ],
        "candidate_hint_note": "candidates are passed in the model user message",
    }
