"""轻量 QA：用术语库校验译文里关键译法是否落地、是否残留大量中文。

只产出警告，不阻断流水线（模型可能合法地用代词/意译处理个别称呼）。
"""
from __future__ import annotations

import re

from .models import Selection


def check_translation(
    english_text: str,
    selection: Selection,
    provider_name: str = "",
    covered_surfaces: set[str] | None = None,
) -> list[str]:
    warnings: list[str] = []
    lowered = english_text.lower()
    covered_surfaces = covered_surfaces or set()
    # 本章命中的全部表面（含本轮新候选），用于判断某通用词是否被更长专名包含
    all_surfaces = set(selection.matched_surfaces) | covered_surfaces

    for sf in selection.selected:
        if sf.tier != "matched":
            continue
        f = sf.form
        if not f.en or len(f.en.strip()) < 2:
            continue
        # 若该表面是另一个更长专名表面的子串（如「大典」⊂「入门大典」），
        # 译文采用更长专名的译法是正确行为，不按本词告警。
        if any(
            s != f.surface_zh and f.surface_zh in s
            for s in all_surfaces
        ):
            continue
        en = f.en.strip()
        # 全串出现检查（大小写不敏感）。单个通用词（Master/Elder）在 Mock 中必现，
        # 真实模型若用同义词会被记为警告，供人工抽查。
        if en.lower() not in lowered:
            warnings.append(
                f"术语译法未在译文中检出：{f.surface_zh} →「{en}」"
                f"（第 {selection.chapter_no} 章）"
            )

    cjk_count = len(re.findall(r"[一-鿿]", english_text))
    if provider_name != "mock" and cjk_count > 30:
        warnings.append(
            f"译文仍含 {cjk_count} 个汉字，可能存在未翻译片段"
        )

    if len(english_text.strip()) < 100:
        warnings.append("译文长度异常短（<100 字符），请检查模型输出")

    # 引号/段落完整性粗检
    if english_text.count('"') % 2 == 1:
        warnings.append("译文英文双引号数量为奇数，可能有引号未闭合")

    return warnings
