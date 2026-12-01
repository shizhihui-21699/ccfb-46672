"""流水线编排：章节发现 -> 本章检索 -> 预扫描 -> 模型翻译 -> 登记/消歧 -> QA -> 落盘。

顺序处理章节是有意为之：第 N 章新登记的专名必须立即进入 Trie/术语库，
第 N+1 章才能带上并沿用。章节状态记在 SQLite ``chapters`` 表，重跑时
源文件哈希未变且已完成的章节自动跳过（``--force`` 可强制重译）。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .extractor import discover_candidates, high_precision_candidates
from .matcher import TrieMatcher, parse_chapter_no
from .models import ChapterReport, ProposedTerm
from .qa import check_translation
from .register import reconcile_title_senses, register_proposals
from .select import select_for_chapter, selection_to_dict
from .storage import GlossaryStore
from .translators import Translator


@dataclass
class PipelineConfig:
    chapters_dir: Path
    db_path: Path
    out_dir: Path
    translator: Translator
    budget_tokens: int = 1500
    max_entries: int = 80
    force: bool = False
    only: Optional[set[int]] = None
    write_selection: bool = True


class Pipeline:
    def __init__(self, config: PipelineConfig) -> None:
        self.cfg = config
        self.chapters_dir = Path(config.chapters_dir)
        self.out_dir = Path(config.out_dir)
        self.chapters_out = self.out_dir / "chapters"
        self.selection_out = self.out_dir / "selection"
        self.reports_out = self.out_dir / "reports"
        for d in (self.chapters_out, self.selection_out, self.reports_out):
            d.mkdir(parents=True, exist_ok=True)
        self.store = GlossaryStore(config.db_path)
        self.matcher = TrieMatcher()
        self._sync_matcher()

    def _sync_matcher(self) -> None:
        self.matcher.add_many(f.surface_zh for f in self.store.usable_forms())

    def close(self) -> None:
        self.store.close()

    def __enter__(self) -> "Pipeline":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def discover_chapter_files(self) -> list[tuple[int, Path]]:
        files = sorted(
            self.chapters_dir.glob("*.txt"),
            key=lambda p: p.name,
        )
        out: list[tuple[int, Path]] = []
        for i, p in enumerate(files):
            no = parse_chapter_no(p.name, fallback_index=i)
            out.append((no, p))
        out.sort(key=lambda x: x[0])
        return out

    def run(self) -> list[ChapterReport]:
        reports: list[ChapterReport] = []
        for no, path in self.discover_chapter_files():
            if self.cfg.only is not None and no not in self.cfg.only:
                continue
            reports.append(self.process_chapter(path, no))
        return reports

    def process_chapter(self, path: Path, chapter_no: int) -> ChapterReport:
        text = path.read_text(encoding="utf-8")
        sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
        prev = self.store.get_chapter(chapter_no)
        if (
            not self.cfg.force
            and prev is not None
            and prev["status"] == "done"
            and prev["source_sha"] == sha
        ):
            return ChapterReport(
                chapter_no=chapter_no,
                path=str(path),
                status="skipped",
                output_path=prev["output_path"],
            )

        report = ChapterReport(chapter_no=chapter_no, path=str(path), status="done")
        try:
            # 1) 本章相关条目检索（翻译前的术语库状态）
            selection = select_for_chapter(
                self.store,
                chapter_no,
                text,
                self.matcher,
                budget_tokens=self.cfg.budget_tokens,
                max_entries=self.cfg.max_entries,
            )

            # 2) 疑似新专名预扫描 + 高精度闸门
            raw_candidates = discover_candidates(text, self.matcher)
            candidates = high_precision_candidates(text, raw_candidates)

            # 3) 模型翻译（真实模型或 Mock）
            result = self.cfg.translator.translate(
                chapter_no=chapter_no,
                text=text,
                selection=selection,
                candidates=candidates,
            )

            # 4) 登记模型回传的新词条
            reg = register_proposals(self.store, chapter_no, result.new_terms)

            # 5) 模型未回报但闸门采信的候选 -> 无译法候选行，进审核队列
            endorsed = {p.zh.strip() for p in result.new_terms if p.zh}
            extra = [c for c in candidates if c.surface not in endorsed]
            extra_reg = None
            if extra:
                from .models import KIND_TO_CATEGORY, KIND_TO_FORM_TYPE

                extra_props = [
                    ProposedTerm(
                        zh=c.surface,
                        en=None,
                        category=KIND_TO_CATEGORY.get(c.kind, "other"),
                        form_type=KIND_TO_FORM_TYPE.get(c.kind, "term"),
                    )
                    for c in extra
                ]
                extra_reg = register_proposals(self.store, chapter_no, extra_props)
                reg.added_forms += extra_reg.added_forms
                reg.new_form_ids.extend(extra_reg.new_form_ids)
                reg.conflicts.extend(extra_reg.conflicts)

            # 6) 同步 Trie，做称呼共现链接 / 多义义项补全
            self._sync_matcher()
            recon = reconcile_title_senses(
                self.store, chapter_no, text, reg.new_form_ids, self.matcher
            )
            self._sync_matcher()

            # 7) 复现计数与本章词频
            self.store.upsert_chapter_terms(chapter_no, selection.matched_surfaces)
            for surf, cnt in selection.matched_surfaces.items():
                for f in self.store.forms_for_surface(surf):
                    self.store.bump_occurrence(f.id, chapter_no, cnt)

            # 8) QA
            warnings = check_translation(
                result.translation,
                selection,
                getattr(self.cfg.translator, "name", ""),
                covered_surfaces={c.surface for c in candidates},
            )

            # 9) 落盘译文与检索明细
            out_path = self.chapters_out / f"ch{chapter_no:03d}.en.txt"
            out_path.write_text(result.translation, encoding="utf-8")
            if self.cfg.write_selection:
                sel_path = self.selection_out / f"ch{chapter_no:03d}.json"
                sel_path.write_text(
                    json.dumps(
                        {
                            **selection_to_dict(selection),
                            "raw_candidate_count": len(raw_candidates),
                            "high_precision_candidates": [
                                {"surface": c.surface, "kind": c.kind,
                                 "is_core": c.is_core}
                                for c in candidates
                            ],
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                    encoding="utf-8",
                )
            report_path = self.reports_out / f"ch{chapter_no:03d}.json"
            report_data = {
                "chapter_no": chapter_no,
                "provider": result.provider,
                "sha256": sha,
                "chars": len(text),
                "selected_forms": len(selection.selected),
                "token_estimate": selection.token_estimate,
                "omitted": selection.omitted,
                "raw_candidates": len(raw_candidates),
                "hp_candidates": len(candidates),
                "model_new_terms": len(result.new_terms),
                "registered_forms": reg.added_forms,
                "bumped": reg.bumped,
                "conflicts": len(reg.conflicts),
                "sense_added": recon["senses_added"],
                "title_linked": recon["linked"],
                "warnings": warnings,
                "notes": result.notes,
            }
            report_path.write_text(
                json.dumps(report_data, ensure_ascii=False, indent=2), encoding="utf-8"
            )

            report.status = "done"
            report.output_path = str(out_path)
            report.selected_forms = len(selection.selected)
            report.token_estimate = selection.token_estimate
            report.new_forms = reg.added_forms + recon["senses_added"]
            report.linked_forms = recon["linked"]
            report.conflicts = len(reg.conflicts)
            report.warnings = warnings
            report.registration = report_data

            self.store.mark_chapter(
                no=chapter_no,
                path=str(path),
                sha=sha,
                chars=len(text),
                status="done",
                output_path=str(out_path),
                selected_forms=len(selection.selected),
                token_estimate=selection.token_estimate,
                new_forms=report.new_forms,
                warnings=warnings,
            )
            self.store.record_event(
                "chapter_done", chapter_no,
                {k: report_data[k] for k in (
                    "selected_forms", "registered_forms", "sense_added",
                    "title_linked", "conflicts")},
            )
        except Exception as exc:  # 单章失败不拖垮几百章的批次
            report.status = "failed"
            report.errors.append(repr(exc))
            self.store.mark_chapter(
                no=chapter_no,
                path=str(path),
                sha=sha,
                chars=len(text),
                status="failed",
                error=repr(exc),
            )
            self.store.record_event("chapter_failed", chapter_no, {"error": repr(exc)})
        return report
