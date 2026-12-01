"""翻译提供商适配层。

- :class:`MockTranslator`：离线确定性替身，用 mocklang 的词表/短语表产出伪译文，
  并把本章高精度候选作为 new_terms 返回；demo 与测试用它端到端验证流水线。
- :class:`OpenAICompatibleTranslator`：任何 OpenAI 兼容 Chat Completions 端点
  （OpenAI、DeepSeek、通义、Kimi、本地 vLLM/Ollama 等），仅用标准库 urllib。
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from typing import Optional, Protocol

from .extractor import Candidate
from .matcher import TrieMatcher, split_sentences
from .models import (
    CATEGORIES,
    FORM_TYPES,
    KIND_TO_CATEGORY,
    KIND_TO_FORM_TYPE,
    ProposedTerm,
    Selection,
    TranslationResult,
)
from .mocklang import DEFAULT_PHRASES, TERM_OVERRIDES, render_mock_term
from .prompt import build_messages, parse_model_json


class TranslationError(RuntimeError):
    pass


class Translator(Protocol):
    name: str

    def translate(
        self,
        *,
        chapter_no: int,
        text: str,
        selection: Selection,
        candidates: list[Candidate],
    ) -> TranslationResult: ...


# ---------------------------------------------------------------------------
# Mock
# ---------------------------------------------------------------------------

_PUNCT_MAP = {
    "，": ", ", "。": ". ", "！": "! ", "？": "? ", "；": "; ",
    "：": ": ", "、": ", ", "…": "...", "—": "--",
    "“": '"', "”": '"', "‘": "'", "’": "'",
    "《": "", "》": "", "〈": "", "〉": "",
    "（": " (", "）": ") ",
}


def _normalize_mock_english(s: str) -> str:
    for zh, en in _PUNCT_MAP.items():
        s = s.replace(zh, en)
    # 每行内压缩空白；保留换行分段
    lines = []
    for line in s.split("\n"):
        line = re.sub(r"[ \t]+", " ", line).strip()
        line = re.sub(r"\s+([,./!?:;)&\"'])", r"\1", line)
        line = re.sub(r"([(\"'])\s+", r"\1", line)
        # 残留汉字与英文之间补空格（Mock 允许少量未替换汉字，仅保证可读）
        line = re.sub(r"([一-鿿])([A-Za-z])", r"\1 \2", line)
        line = re.sub(r"([A-Za-z])([一-鿿])", r"\1 \2", line)
        lines.append(line)
    return "\n".join(lines)


class MockTranslator:
    """确定性伪模型：验证检索/登记/消歧机制，不追求译文质量。"""

    name = "mock"

    def __init__(
        self,
        phrases: Optional[dict[str, str]] = None,
        overrides: Optional[dict[str, str]] = None,
    ) -> None:
        self.phrases = dict(DEFAULT_PHRASES)
        if phrases:
            self.phrases.update(phrases)
        self.overrides = dict(TERM_OVERRIDES)
        if overrides:
            self.overrides.update(overrides)

    def _render_term(self, surface: str, kind: str) -> str:
        if surface in self.overrides:
            return self.overrides[surface]
        return render_mock_term(surface, kind)

    def _resolve_sense(
        self, surface: str, sentence: str, selection: Selection
    ) -> Optional[str]:
        sfs = selection.senses.get(surface)
        if not sfs:
            # 可能是被扩展带入、未列入 senses 的表面
            matches = [sf for sf in selection.selected if sf.form.surface_zh == surface]
            sfs = matches
        if not sfs:
            return None
        unique_en = {sf.form.en for sf in sfs if sf.form.en}
        if len(unique_en) == 1:
            return next(iter(unique_en))
        # 多义：按句子中各义项实体的其他表面支持度打分
        best_en = sfs[0].form.en
        best_score = -1e9
        for sf in sfs:
            eid = sf.form.entity_id
            supports = selection.entity_surfaces.get(eid, [])
            support = sum(sentence.count(s) for s in supports if s != surface)
            score = support * 100 + sf.score
            if score > best_score:
                best_score = score
                best_en = sf.form.en
        return best_en

    def _transform_segment(
        self,
        segment: str,
        selection: Selection,
        candidate_map: dict[str, str],
    ) -> str:
        mapping: dict[str, str] = {}
        mapping.update(self.phrases)
        mapping.update(candidate_map)
        # 术语库已选形式；按句消歧
        seen_surfaces: set[str] = set()
        for sf in selection.selected:
            surf = sf.form.surface_zh
            if surf in seen_surfaces:
                continue
            seen_surfaces.add(surf)
            en = self._resolve_sense(surf, segment, selection)
            if en:
                mapping[surf] = en
        matcher = TrieMatcher()
        matcher.add_many(mapping.keys())
        matches = matcher.scan(segment)
        # 按命中区间做 token 装配：每个英文替换两侧补空格，
        # 最后由 _normalize_mock_english 统一折叠/清理，避免相邻替换黏连。
        parts: list[str] = []
        pos = 0
        for m in matches:
            if m.start > pos:
                parts.append(segment[pos : m.start])
            replacement = mapping.get(m.surface, m.surface)
            parts.append(f" {replacement} ")
            pos = m.end
        if pos < len(segment):
            parts.append(segment[pos:])
        return "".join(parts)

    def translate(
        self,
        *,
        chapter_no: int,
        text: str,
        selection: Selection,
        candidates: list[Candidate],
    ) -> TranslationResult:
        proposals: list[ProposedTerm] = []
        candidate_map: dict[str, str] = {}
        for c in candidates:
            en = self._render_term(c.surface, c.kind)
            candidate_map[c.surface] = en
            proposals.append(
                ProposedTerm(
                    zh=c.surface,
                    en=en,
                    category=KIND_TO_CATEGORY.get(c.kind, "other"),
                    form_type=KIND_TO_FORM_TYPE.get(c.kind, "term"),
                    note="mock deterministic model",
                )
            )

        parts: list[str] = []
        for start, end, seg in split_sentences(text):
            parts.append(self._transform_segment(seg, selection, candidate_map))
        translated = _normalize_mock_english("".join(parts))
        return TranslationResult(
            translation=translated,
            new_terms=proposals,
            notes="mock provider: deterministic phrase/term substitution",
            provider=self.name,
        )


# ---------------------------------------------------------------------------
# OpenAI 兼容端点
# ---------------------------------------------------------------------------

class OpenAICompatibleTranslator:
    """通过 Chat Completions JSON 模式调用任意兼容端点（仅标准库）。"""

    name = "openai-compatible"

    def __init__(
        self,
        model: Optional[str] = None,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        timeout: int = 180,
        temperature: float = 0.2,
    ) -> None:
        self.model = model or os.environ.get("WN_LLM_MODEL") or os.environ.get(
            "OPENAI_MODEL"
        ) or "gpt-4o-mini"
        self.base_url = (
            base_url
            or os.environ.get("WN_LLM_BASE_URL")
            or os.environ.get("OPENAI_BASE_URL")
            or "https://api.openai.com/v1"
        ).rstrip("/")
        self.api_key = api_key or os.environ.get("WN_LLM_API_KEY") or os.environ.get(
            "OPENAI_API_KEY"
        )
        self.timeout = timeout
        self.temperature = temperature

    def _post(self, payload: dict, use_json_mode: bool = True) -> dict:
        if not self.api_key:
            raise TranslationError(
                "未找到 API 密钥：请设置环境变量 WN_LLM_API_KEY（或 OPENAI_API_KEY），"
                "或使用 --provider mock 离线运行。"
            )
        # 用副本构造请求体：重试时传入的原始 payload 不能被污染，
        # 否则去掉 response_format 的重试仍会带上它。
        request_payload = dict(payload)
        if use_json_mode:
            request_payload["response_format"] = {"type": "json_object"}
        body = json.dumps(request_payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
                "User-Agent": "wntrans/0.1",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace")
            # 部分兼容端点不支持 response_format：去掉后重试一次
            if use_json_mode and e.code == 400 and "response_format" in err_body:
                return self._post(payload, use_json_mode=False)
            raise TranslationError(
                f"模型接口返回 HTTP {e.code}: {err_body[:500]}"
            ) from e
        except urllib.error.URLError as e:
            raise TranslationError(f"无法连接模型端点 {self.base_url}: {e}") from e

    def translate(
        self,
        *,
        chapter_no: int,
        text: str,
        selection: Selection,
        candidates: list[Candidate],
    ) -> TranslationResult:
        messages = build_messages(chapter_no, text, selection, candidates)
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
        }
        data = self._post(payload)
        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError) as e:
            raise TranslationError(f"模型响应结构异常: {json.dumps(data)[:500]}") from e
        parsed = parse_model_json(content)
        translation = parsed.get("translation")
        if not translation or not isinstance(translation, str):
            raise TranslationError("模型返回 JSON 中缺少 translation 字段")
        terms: list[ProposedTerm] = []
        for t in parsed.get("new_terms", []) or []:
            if not isinstance(t, dict) or not t.get("zh"):
                continue
            cat = t.get("category", "other")
            ftype = t.get("form_type", "term")
            terms.append(
                ProposedTerm(
                    zh=str(t["zh"]).strip(),
                    en=(str(t["en"]).strip() if t.get("en") else None),
                    category=cat if cat in CATEGORIES else "other",
                    form_type=ftype if ftype in FORM_TYPES else "term",
                    entity_zh=(str(t["entity_zh"]).strip()
                               if t.get("entity_zh") else None),
                    note=str(t.get("note", "") or ""),
                )
            )
        return TranslationResult(
            translation=translation,
            new_terms=terms,
            notes=str(parsed.get("notes", "") or ""),
            provider=self.name,
        )


def build_translator(name: str = "auto", **kwargs) -> Translator:
    name = (name or "auto").lower()
    if name == "mock":
        return MockTranslator(**{k: v for k, v in kwargs.items()
                                 if k in ("phrases", "overrides")})
    if name in ("openai", "openai-compatible", "llm"):
        return OpenAICompatibleTranslator(**kwargs)
    if name == "auto":
        if os.environ.get("WN_LLM_API_KEY") or os.environ.get("OPENAI_API_KEY"):
            return OpenAICompatibleTranslator(**kwargs)
        return MockTranslator()
    raise ValueError(f"未知 provider: {name}（可选 mock / openai / auto）")
