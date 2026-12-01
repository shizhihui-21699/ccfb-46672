"""翻译提示词构建（OpenAI 兼容 Chat Completions 协议）。"""
from __future__ import annotations

import json

from .models import Candidate, Selection

SYSTEM_PROMPT = """You are a senior literary translator specializing in Chinese wuxia/xianxia web novels (长篇网文) into natural, publishable English.

Your job for each chapter:
1. Translate the ENTIRE chapter faithfully into fluent English prose, preserving paragraph breaks, dialogue tone, and wuxia flavor.
2. Reuse every rendering in the GLOSSARY block exactly for established terms (names, places, sects, techniques, titles).
3. CRITICAL — title evolution: the same person may be addressed by different Chinese forms as their role changes (e.g. 林玄 is called 师父 "Master" early and 掌门 "Sect Leader" after becoming sect leader). Each form has its OWN English rendering in the glossary with chapter-range hints. Translate the surface form that actually appears in each sentence according to its literal meaning and context. Do NOT force all forms of one person into a single translation, and do not "normalize" a title into the person's name.
4. CRITICAL — ambiguity: a Chinese word such as 掌门 may refer to different people in different sects. The glossary's AMBIGUOUS section lists senses with supporting context; choose the sense that matches the names/sects present in the sentence.
5. For proper nouns NOT in the glossary (see SUSPECTED NEW TERMS and anything else you notice), translate them sensibly: pinyin for personal names (e.g. 沈舟 -> Shen Zhou), meaning-based or pinyin-plus-suffix for sects/places/techniques (e.g. 青云门 -> Qingyun Sect, 流云式 -> Flowing Cloud Form), and natural English for titles. Report every new proper noun in `new_terms` so the pipeline can register it for later chapters. If a new title/address form belongs to an already known person, set `entity_zh` to that person's established Chinese name.
6. Output STRICT JSON only, no markdown fences, with this shape:
{"translation": "<full English chapter, paragraphs separated by \\n\\n>", "new_terms": [{"zh": "Chinese surface", "en": "English rendering", "category": "person|sect|place|technique|item|event|title|other", "form_type": "name|title|alias|sect|place|technique|item|event|term", "entity_zh": "known person's Chinese name or null", "note": "optional"}], "notes": ""}"""


def build_user_message(
    chapter_no: int,
    text: str,
    selection: Selection,
    candidates: list[Candidate],
) -> str:
    cand_lines = []
    for c in candidates:
        cand_lines.append(f"- {c.surface} (guess={c.kind}{', core-suffix' if c.is_core else ''})")
    cand_block = "\n".join(cand_lines) if cand_lines else "- (none detected)"
    return f"""CHAPTER NUMBER: {chapter_no}

{selection.block}

SUSPECTED NEW PROPER NOUNS (rule-based pre-scan; these are NOT yet in the glossary. Translate the real ones and report them in new_terms; ignore ordinary words that are false positives):
{cand_block}

CHAPTER TEXT (Chinese):
<<<
{text}
>>>

Return the JSON object described in the system prompt. Remember: translate every paragraph; register every genuinely new proper noun."""


def build_messages(
    chapter_no: int,
    text: str,
    selection: Selection,
    candidates: list[Candidate],
) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": build_user_message(chapter_no, text, selection, candidates)},
    ]


def parse_model_json(content: str) -> dict:
    """宽容解析模型返回的 JSON（兼容 ```json 围栏、前后多余文字）。"""
    content = content.strip()
    if content.startswith("```"):
        # 去掉围栏
        lines = content.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        content = "\n".join(lines).strip()
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        start = content.find("{")
        end = content.rfind("}")
        if start != -1 and end != -1 and end > start:
            return json.loads(content[start : end + 1])
        raise
