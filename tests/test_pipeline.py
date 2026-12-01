"""wntrans 流水线测试：运行 `python3 -m unittest discover -s tests -v`。

全部离线：翻译层使用 MockTranslator；存储用临时 SQLite。
"""
from __future__ import annotations

import io
import json
import contextlib
import tempfile
import unittest
from pathlib import Path

from wntrans.demo_data import write_demo_chapters
from wntrans.extractor import discover_candidates, high_precision_candidates
from wntrans.matcher import TrieMatcher, parse_chapter_no, split_sentences
from wntrans.models import ProposedTerm
from wntrans.pipeline import Pipeline, PipelineConfig
from wntrans.prompt import build_messages, parse_model_json
from wntrans.register import register_proposals
from wntrans.select import select_for_chapter
from wntrans.storage import GlossaryStore
from wntrans.translators import MockTranslator


class MatcherTests(unittest.TestCase):
    def test_longest_match(self):
        m = TrieMatcher()
        m.add_many(["青云门", "青云", "掌门"])
        matches = m.scan("青云门掌门")
        surfaces = [x.surface for x in matches]
        self.assertIn("青云门", surfaces)
        self.assertIn("掌门", surfaces)
        # 最长匹配：起点「青」处不应切出短词「青云」
        self.assertNotIn("青云", surfaces)

    def test_parse_chapter_no(self):
        self.assertEqual(parse_chapter_no("ch001.txt"), 1)
        self.assertEqual(parse_chapter_no("ch012_风云.txt"), 12)
        self.assertEqual(parse_chapter_no("第007章_传位.md"), 7)
        self.assertEqual(parse_chapter_no("chapter 3.txt"), 3)
        self.assertEqual(parse_chapter_no("notes.txt", fallback_index=4), 5)

    def test_split_sentences(self):
        sents = [s for _, _, s in split_sentences("甲。乙！丙\n丁")]
        self.assertEqual(len(sents), 4)


class ExtractorTests(unittest.TestCase):
    def test_known_surfaces_excluded_and_gate(self):
        text = "少年沈舟来到青云山，青云门长老林玄称他为师父。"
        matcher = TrieMatcher()
        matcher.add_many(["青云山", "青云门", "林玄", "沈舟", "师父", "长老"])
        raw = discover_candidates(text, matcher)
        surfaces = {c.surface for c in raw}
        self.assertNotIn("沈舟", surfaces)
        self.assertNotIn("师父", surfaces)
        # 未知新词仍能被后缀锚定发现
        text2 = "他使出一招惊鸿式。"
        raw2 = discover_candidates(text2, TrieMatcher())
        hp = high_precision_candidates(text2, raw2)
        self.assertIn("惊鸿式", {c.surface for c in hp})

    def test_person_name_needs_evidence(self):
        # 姓氏正则会把常用词「从此」误判为人名；闸门不应采信
        text = "从此他离开了小镇。"
        raw = discover_candidates(text, TrieMatcher())
        hp = high_precision_candidates(text, raw)
        self.assertNotIn("从此", {c.surface for c in hp})

    def test_introducer_and_title_adjacency(self):
        text = "少年沈舟跪在山门。师姐苏晚走来。"
        raw = discover_candidates(text, TrieMatcher())
        hp = high_precision_candidates(text, raw)
        surfaces = {c.surface for c in hp}
        self.assertIn("沈舟", surfaces)   # 少年X 介绍模式
        self.assertIn("苏晚", surfaces)   # 师姐+人名直接相邻


class TitleEvolutionTests(unittest.TestCase):
    """核心需求：身份变化带来的称呼演变必须建模为同一实体下的多个 Form。"""

    def _run_two_chapters(self, tmp: Path):
        chapters = tmp / "chapters"
        chapters.mkdir()
        (chapters / "ch001.txt").write_text(
            "青云门长老林玄剑法高深。少年沈舟磕头行礼，从此称林玄为师父。\n",
            encoding="utf-8",
        )
        (chapters / "ch006.txt").write_text(
            "三日后，林玄接任青云门掌门。自这一天起，门中上下都称他掌门。\n",
            encoding="utf-8",
        )
        cfg = PipelineConfig(
            chapters_dir=chapters,
            db_path=tmp / "glossary.db",
            out_dir=tmp / "out",
            translator=MockTranslator(),
            budget_tokens=2000,
        )
        pipe = Pipeline(cfg)
        reports = pipe.run()
        return reports, pipe

    def test_master_then_sect_leader_are_distinct_forms_one_entity(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            reports, pipe = self._run_two_chapters(tmp)
            store = pipe.store
            try:
                self.assertTrue(all(r.status == "done" for r in reports),
                                [r.errors for r in reports])
                lin = store.find_entity_by_zh("林玄")
                self.assertIsNotNone(lin)
                forms = store.forms_of_entity(lin.id)
                by_surface = {f.surface_zh: f for f in forms}
                self.assertIn("师父", by_surface)
                self.assertIn("掌门", by_surface)
                # 两个称呼各有独立译法，绝不能被统一成一个
                self.assertEqual(by_surface["师父"].en, "Master")
                self.assertEqual(by_surface["掌门"].en, "Sect Leader")
                self.assertEqual(by_surface["掌门"].chapter_from, 6)
                # 译文里两种称呼都按各自表面出现
                ch1 = (tmp / "out" / "chapters" / "ch001.en.txt").read_text()
                ch6 = (tmp / "out" / "chapters" / "ch006.en.txt").read_text()
                self.assertIn("Lin Xuan", ch1)
                self.assertIn("Master", ch1)
                self.assertIn("Sect Leader", ch6)
            finally:
                pipe.close()

    def test_rerun_is_idempotent(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            chapters = tmp / "chapters"
            chapters.mkdir()
            (chapters / "ch001.txt").write_text(
                "少年沈舟拜林玄为师，称他师父。\n", encoding="utf-8")
            cfg = PipelineConfig(chapters_dir=chapters, db_path=tmp / "g.db",
                                 out_dir=tmp / "out", translator=MockTranslator())
            with Pipeline(cfg) as pipe:
                r1 = pipe.run()
                n_forms_1 = pipe.store.stats()["forms"]
            cfg2 = PipelineConfig(chapters_dir=chapters, db_path=tmp / "g.db",
                                  out_dir=tmp / "out", translator=MockTranslator())
            with Pipeline(cfg2) as pipe2:
                r2 = pipe2.run()
                n_forms_2 = pipe2.store.stats()["forms"]
            self.assertEqual(r1[0].status, "done")
            self.assertEqual(r2[0].status, "skipped")
            self.assertEqual(n_forms_1, n_forms_2)


class DemoCorpusTests(unittest.TestCase):
    """内置十章演示语料的端到端回归。"""

    def test_full_arc_and_ambiguous_senses(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            chapters = write_demo_chapters(tmp / "chapters")
            self.assertEqual(len(chapters), 10)
            cfg = PipelineConfig(
                chapters_dir=tmp / "chapters", db_path=tmp / "g.db",
                out_dir=tmp / "out", translator=MockTranslator())
            with Pipeline(cfg) as pipe:
                reports = pipe.run()
                store = pipe.store
                self.assertTrue(all(r.status == "done" for r in reports),
                                [(r.chapter_no, r.errors, r.warnings) for r in reports])
                # 林玄的完整称呼演变链
                lin = store.find_entity_by_zh("林玄")
                surfaces = {f.surface_zh: f for f in store.forms_of_entity(lin.id)}
                self.assertEqual(surfaces["师父"].en, "Master")
                self.assertEqual(surfaces["掌门"].en, "Sect Leader")
                self.assertEqual(surfaces["掌门"].chapter_from, 6)
                # 「掌门」是多义表面：林玄 / 玄真子 / 血魔老祖 三个义项
                zhangmen = store.forms_for_surface("掌门")
                entity_zh = {store.get_entity(f.entity_id).canonical_zh for f in zhangmen}
                self.assertEqual(entity_zh, {"林玄", "玄真子", "血魔老祖"})
                # 第 7 章同章并存 Master 与 Sect Leader
                ch7 = (tmp / "out" / "chapters" / "ch007.en.txt").read_text()
                self.assertIn("Master", ch7)
                self.assertIn("Sect Leader", ch7)
                # 第 8 章两派掌门同场，上下文各自带人名/门派
                ch8 = (tmp / "out" / "chapters" / "ch008.en.txt").read_text()
                self.assertIn("Bloodfiend Sect Sect Leader Bloodfiend Patriarch", ch8)
                self.assertIn("Qingyun Sect Sect Leader Lin Xuan", ch8)
                # 第 10 章结尾两种称呼同句并存
                ch10 = (tmp / "out" / "chapters" / "ch010.en.txt").read_text()
                self.assertIn("Sect Leader sat high above", ch10)
                self.assertIn("Master stood before him", ch10)
                store.close()


class SelectionTests(unittest.TestCase):
    def test_budget_and_relevance(self):
        with tempfile.TemporaryDirectory() as td:
            store = GlossaryStore(Path(td) / "g.db")
            for i in range(100):
                e = store.upsert_entity(f"测词{i:03d}", f"Term {i:03d}",
                                        category="other", status="confirmed")
                store.add_form(e.id, f"测词{i:03d}", f"Term {i:03d}",
                               status="confirmed")
            m = TrieMatcher()
            m.add_many(f"测词{i:03d}" for i in range(100))
            text = "本章只提到测词001和测词002，其余词都不出现。"
            sel = select_for_chapter(store, 5, text, m, budget_tokens=200, max_entries=10)
            self.assertLessEqual(len(sel.selected), 10)
            hit_surfaces = {sf.form.surface_zh for sf in sel.selected}
            self.assertIn("测词001", hit_surfaces)
            self.assertIn("测词002", hit_surfaces)
            self.assertNotIn("测词099", hit_surfaces)
            self.assertIn("GLOSSARY", sel.block)
            store.close()

    def test_ambiguous_sense_sentence_disambiguation(self):
        with tempfile.TemporaryDirectory() as td:
            store = GlossaryStore(Path(td) / "g.db")
            lin = store.upsert_entity("林玄", "Lin Xuan", category="person",
                                      status="confirmed")
            store.add_form(lin.id, "林玄", "Lin Xuan", form_type="name",
                           status="confirmed")
            store.add_form(lin.id, "掌门", "Qingyun Sect Leader", form_type="title",
                           chapter_from=6, status="confirmed")
            xue = store.upsert_entity("血魔老祖", "Bloodfiend Patriarch",
                                      category="person", status="confirmed")
            store.add_form(xue.id, "血魔老祖", "Bloodfiend Patriarch",
                           form_type="name", status="confirmed")
            store.add_form(xue.id, "掌门", "Bloodfiend Sect Leader",
                           form_type="title", chapter_from=5, status="confirmed")
            m = TrieMatcher()
            m.add_many(["林玄", "血魔老祖", "掌门"])
            text = ("青云门掌门林玄出战。"
                    "血煞门掌门血魔老祖亦至。")
            sel = select_for_chapter(store, 8, text, m, budget_tokens=2000)
            self.assertEqual(len(sel.senses["掌门"]), 2)
            out = MockTranslator().translate(
                chapter_no=8, text=text, selection=sel, candidates=[]
            ).translation
            self.assertIn("Qingyun Sect Leader", out)
            self.assertIn("Bloodfiend Sect Leader", out)
            # 两个译法分别落在各自句子
            s1, s2 = out.split(".")[:2] if "." in out else (out, "")
            self.assertIn("Qingyun", out.split("Bloodfiend")[0])
            store.close()


class RegistrationTests(unittest.TestCase):
    def test_conflicting_translation_is_recorded_not_overwritten(self):
        with tempfile.TemporaryDirectory() as td:
            store = GlossaryStore(Path(td) / "g.db")
            register_proposals(store, 1, [ProposedTerm(zh="林玄", en="Lin Xuan")])
            res = register_proposals(
                store, 2, [ProposedTerm(zh="林玄", en="Lin Hsuan")]
            )
            self.assertEqual(len(res.conflicts), 1)
            forms = store.forms_for_surface("林玄", usable_only=False)
            self.assertEqual(len(forms), 1)
            self.assertEqual(forms[0].en, "Lin Xuan")
            self.assertGreaterEqual(store.stats()["conflicts"], 1)
            store.close()

    def test_merge_entities(self):
        with tempfile.TemporaryDirectory() as td:
            store = GlossaryStore(Path(td) / "g.db")
            shen = store.upsert_entity("沈舟", "Shen Zhou", category="person")
            store.add_form(shen.id, "沈舟", "Shen Zhou", form_type="name")
            kid = store.upsert_entity("小子", "Little Zi", category="person")
            store.add_form(kid.id, "小子", "Little Zi", form_type="alias")
            result = store.merge_entities(kid.id, shen.id)
            self.assertEqual(result["moved_forms"], 1)
            self.assertIsNone(store.get_entity(kid.id))
            self.assertIsNotNone(store.find_entity_by_zh("小子"))
            store.close()

    def test_seed_import_confirmed(self):
        with tempfile.TemporaryDirectory() as td:
            store = GlossaryStore(Path(td) / "g.db")
            n = store.import_seed({
                "entities": [{
                    "zh": "林玄", "en": "Lin Xuan", "category": "person",
                    "forms": [{"zh": "师父", "en": "Master", "type": "title"}],
                }]
            })
            self.assertEqual(n, 1)
            f = store.forms_for_surface("师父")[0]
            self.assertEqual(f.status, "confirmed")
            store.close()


class PromptTests(unittest.TestCase):
    def test_messages_and_json_lenient_parse(self):
        with tempfile.TemporaryDirectory() as td:
            store = GlossaryStore(Path(td) / "g.db")
            e = store.upsert_entity("林玄", "Lin Xuan", category="person",
                                    status="confirmed")
            store.add_form(e.id, "林玄", "Lin Xuan", status="confirmed")
            m = TrieMatcher(); m.add("林玄")
            sel = select_for_chapter(store, 1, "林玄。", m)
            msgs = build_messages(1, "林玄。", sel, [])
            self.assertEqual(msgs[0]["role"], "system")
            self.assertIn("GLOSSARY", msgs[1]["content"])
            parsed = parse_model_json('```json\n{"translation": "x", "new_terms": []}\n```')
            self.assertEqual(parsed["translation"], "x")
            store.close()


class CliTests(unittest.TestCase):
    def test_demo_command(self):
        from wntrans.cli import main
        with tempfile.TemporaryDirectory() as td:
            workdir = Path(td) / "ex"
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = main(["demo", "--workdir", str(workdir)])
            self.assertEqual(rc, 0, buf.getvalue()[-2000:])
            self.assertTrue((workdir / "state" / "glossary.db").exists())
            self.assertTrue((workdir / "output" / "chapters" / "ch010.en.txt").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
