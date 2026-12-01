"""中文表面形式的 Trie 最长匹配。

中文没有空格分词，术语匹配用 Trie 做前向最长匹配：在每个位置沿 Trie 走，
记录该位置最长的终止词。几百章、几千~几万条术语下仍是亚毫秒~毫秒级。
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass


@dataclass(frozen=True)
class Match:
    start: int
    end: int
    surface: str


class TrieMatcher:
    """只负责 surface -> 命中区间；词义/实体消歧由 select 层处理。"""

    def __init__(self) -> None:
        # 节点：dict(char -> node)；终止节点用 None 之外的标记
        self.root: dict[str, object] = {}
        self._surfaces: set[str] = set()

    def add(self, surface: str) -> bool:
        surface = surface.strip()
        if not surface or surface in self._surfaces:
            return False
        node = self.root
        for ch in surface:
            nxt = node.get(ch)
            if nxt is None:
                nxt = {}
                node[ch] = nxt
            node = nxt  # type: ignore[assignment]
        node[""] = True  # type: ignore[index]  # 终止标记
        self._surfaces.add(surface)
        return True

    def add_many(self, surfaces: Iterable[str]) -> int:
        n = 0
        for s in surfaces:
            if self.add(s):
                n += 1
        return n

    def known_surfaces(self) -> set[str]:
        return set(self._surfaces)

    def __len__(self) -> int:
        return len(self._surfaces)

    def scan(self, text: str) -> list[Match]:
        """返回所有「起点处最长匹配」。同一表面在文中多次出现会有多条 Match。"""
        matches: list[Match] = []
        n = len(text)
        i = 0
        while i < n:
            node = self.root
            j = i
            longest_end = -1
            longest_surface = ""
            while j < n:
                ch = text[j]
                nxt = node.get(ch)  # type: ignore[union-attr]
                if nxt is None:
                    break
                node = nxt  # type: ignore[assignment]
                j += 1
                if isinstance(node, dict) and node.get("") is True:
                    longest_end = j
                    longest_surface = text[i:j]
            if longest_end != -1:
                matches.append(Match(i, longest_end, longest_surface))
                i = longest_end  # 跳过整个命中词，避免词内重复切分
            else:
                i += 1
        return matches


_CHAPTER_PATTERNS = [
    re.compile(r"第\s*0*(\d+)\s*[章回节卷]"),
    re.compile(r"chapter[_\s-]*0*(\d+)", re.IGNORECASE),
    re.compile(r"ch[_\s-]*0*(\d+)", re.IGNORECASE),
    re.compile(r"^0*(\d+)"),
    re.compile(r"(\d+)"),
]


def parse_chapter_no(filename: str, fallback_index: int | None = None) -> int:
    """从文件名解析章节号：ch001.txt / 第012章_风云.txt / chapter 3.md。"""
    name = filename
    for pat in _CHAPTER_PATTERNS:
        m = pat.search(name)
        if m:
            return int(m.group(1))
    if fallback_index is not None:
        return fallback_index + 1
    raise ValueError(f"无法从文件名解析章节号: {filename}")


def split_sentences(text: str) -> list[tuple[int, int, str]]:
    """按中文句读/换行切句，返回 (start, end, sentence)，保留分隔符在句内。"""
    out: list[tuple[int, int, str]] = []
    start = 0
    for m in re.finditer(r"[。！？!?；;\n]+", text):
        end = m.end()
        seg = text[start:end]
        if seg.strip():
            out.append((start, end, seg))
        start = end
    if start < len(text):
        seg = text[start:]
        if seg.strip():
            out.append((start, len(text), seg))
    return out
