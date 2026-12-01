"""wntrans 命令行。

典型用法：
  # 离线演示（Mock 模型，跑内置十章）
  python -m wntrans demo

  # 真实翻译（OpenAI 兼容端点）
  export WN_LLM_API_KEY=... WN_LLM_BASE_URL=https://api.deepseek.com/v1 WN_LLM_MODEL=deepseek-chat
  python -m wntrans run --chapters ./chapters --db ./glossary.db --out ./output --provider openai

  # 审核自动登记的词条
  python -m wntrans glossary list --db ./glossary.db --status auto
  python -m wntrans glossary approve 12 --db ./glossary.db
  python -m wntrans glossary reject 13 --db ./glossary.db
  python -m wntrans glossary tree --db ./glossary.db
  python -m wntrans glossary export --db ./glossary.db --out glossary.json
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

from . import __version__
from .demo_data import write_demo_chapters
from .extractor import discover_candidates, high_precision_candidates
from .models import ProposedTerm, STATUS_CONFIRMED, STATUS_REJECTED
from .pipeline import Pipeline, PipelineConfig
from .register import register_proposals
from .select import format_range
from .storage import GlossaryStore
from .translators import build_translator


def _parse_only(s: str | None) -> set[int] | None:
    if not s:
        return None
    out: set[int] = set()
    for part in s.split(","):
        part = part.strip()
        if "-" in part:
            a, b = part.split("-", 1)
            out.update(range(int(a), int(b) + 1))
        elif part:
            out.add(int(part))
    return out


def _print_report(r) -> None:
    flag = {"done": "✓", "skipped": "·", "failed": "✗"}.get(r.status, "?")
    line = (
        f"  {flag} Ch.{r.chapter_no:03d} {r.status:<7} "
        f"selected={r.selected_forms:>3} tokens≈{r.token_estimate:>4} "
        f"new_forms={r.new_forms:>2} linked={r.linked_forms} "
        f"conflicts={r.conflicts}"
    )
    print(line)
    for w in r.warnings:
        print(f"      ⚠ {w}")
    for e in r.errors:
        print(f"      ✗ {e}")


def cmd_run(args: argparse.Namespace) -> int:
    translator = build_translator(
        args.provider,
        model=args.model,
        base_url=args.base_url,
        api_key=args.api_key,
    ) if args.provider != "mock" else build_translator("mock")
    cfg = PipelineConfig(
        chapters_dir=Path(args.chapters),
        db_path=Path(args.db),
        out_dir=Path(args.out),
        translator=translator,
        budget_tokens=args.budget_tokens,
        max_entries=args.max_entries,
        force=args.force,
        only=_parse_only(args.only),
    )
    print(f"[wntrans {__version__}] provider={translator.name}")
    print(f"  chapters={cfg.chapters_dir} db={cfg.db_path} out={cfg.out_dir}")
    failed = 0
    with Pipeline(cfg) as pipe:
        reports = pipe.run()
        for r in reports:
            _print_report(r)
            if r.status == "failed":
                failed += 1
        stats = pipe.store.stats()
    print("\n术语库统计:", json.dumps(stats, ensure_ascii=False))
    if failed:
        print(f"\n{failed} 章失败，详见 output/reports/ 与 events。", file=sys.stderr)
        return 1
    print("\n完成。译文在 output/chapters/，每章检索明细在 output/selection/。")
    return 0


def cmd_scan(args: argparse.Namespace) -> int:
    """只做全量候选扫描，把高精度疑似词写成 candidate 状态条目（供人工先审后译）。"""
    chapters_dir = Path(args.chapters)
    with GlossaryStore(args.db) as store:
        from .matcher import TrieMatcher, parse_chapter_no

        matcher = TrieMatcher()
        matcher.add_many(f.surface_zh for f in store.usable_forms())
        total = 0
        for i, p in enumerate(sorted(chapters_dir.glob("*.txt"), key=lambda x: x.name)):
            no = parse_chapter_no(p.name, fallback_index=i)
            text = p.read_text(encoding="utf-8")
            raw = discover_candidates(text, matcher)
            hp = high_precision_candidates(text, raw)
            props = [
                ProposedTerm(zh=c.surface, en=None,
                             category={"person": "person", "daoist": "person"}.get(
                                 c.kind, c.kind if c.kind in
                                 ("sect", "place", "technique", "event", "title") else "other"),
                             form_type={"person": "name", "daoist": "alias"}.get(
                                 c.kind,
                                 {"title": "title", "sect": "sect", "place": "place",
                                  "technique": "technique", "event": "event"}.get(
                                     c.kind, "term")))
                for c in hp
            ]
            reg = register_proposals(store, no, props)
            matcher.add_many(c.surface for c in hp)
            total += reg.added_forms
            print(f"  Ch.{no:03d}: raw={len(raw)} hp={len(hp)} queued={reg.added_forms}")
        print(f"\n扫描完成，新增候选条目 {total}。用 `glossary list --status candidate` 审核。")
    return 0


def cmd_glossary(args: argparse.Namespace) -> int:
    with GlossaryStore(args.db) as store:
        action = args.glossary_action
        if action == "stats":
            print(json.dumps(store.stats(), ensure_ascii=False, indent=2))
            return 0
        if action == "export":
            data = store.export_dict()
            text = json.dumps(data, ensure_ascii=False, indent=2)
            if args.out:
                Path(args.out).write_text(text, encoding="utf-8")
                print(f"已导出 {len(data['entities'])} 实体 / {len(data['forms'])} 形式 -> {args.out}")
            else:
                print(text)
            return 0
        if action == "conflicts":
            events = store.list_events(kind="conflict")
            if not events:
                print("没有冲突记录。")
            for e in events:
                print(f"#{e['id']} Ch.{e['chapter_no']} {e['ts']}")
                print("   ", json.dumps(e["detail"], ensure_ascii=False))
            return 0
        if action == "list":
            forms = store.pending_forms() if args.status == "auto" else store.search_forms("")
            if args.status:
                forms = [f for f in forms if f.status == args.status]
            if args.category:
                forms = [f for f in forms if (store.get_entity(f.entity_id) and
                                              store.get_entity(f.entity_id).category == args.category)]
            if args.search:
                forms = store.search_forms(args.search)
            forms = forms[: args.limit]
            for f in forms:
                ent = store.get_entity(f.entity_id)
                print(
                    f"form#{f.id:<5} [{f.status:<9}] {f.surface_zh} -> {f.en or '∅'} "
                    f"({f.form_type}, {ent.canonical_zh if ent else f.entity_id}"
                    f"{('/' + ent.category) if ent else ''}"
                    f"{(' Ch.' + str(f.chapter_from) + '+' if f.chapter_from else '')})"
                )
            print(f"\n共 {len(forms)} 条（上限 {args.limit}）；stats 查看总数。")
            return 0
        if action == "tree":
            for ent in store.list_entities():
                forms = store.forms_of_entity(ent.id)
                if not forms:
                    continue
                print(f"\n● [{ent.category}] {ent.canonical_zh} = {ent.canonical_en or '?'} "
                      f"(id={ent.id}, status={ent.status}, first=Ch.{ent.first_chapter})")
                for f in forms:
                    rng = ""
                    if f.chapter_from is not None or f.chapter_to is not None:
                        rng = f"  [Ch.{f.chapter_from or '?'}-{f.chapter_to or '+'}]"
                    hint = f"  # {f.context_hint}" if f.context_hint else ""
                    print(f"    - {f.surface_zh:<8} -> {f.en or '∅':<28} "
                          f"({f.form_type}/{f.status}){rng}{hint}")
            return 0
        if action == "approve":
            f = store.get_form(args.form_id)
            if f is None:
                print(f"form#{args.form_id} 不存在", file=sys.stderr)
                return 1
            fields = {"status": STATUS_CONFIRMED}
            if args.en:
                fields["en"] = args.en
            store.update_form(args.form_id, **fields)
            ent = store.get_entity(f.entity_id)
            if ent and ent.status != STATUS_CONFIRMED:
                store.set_entity_status(ent.id, STATUS_CONFIRMED)
            store.record_event("form_approved", None, {"form_id": args.form_id})
            print(f"已确认 form#{args.form_id}: {f.surface_zh} -> {args.en or f.en}")
            return 0
        if action == "reject":
            store.update_form(args.form_id, status=STATUS_REJECTED)
            store.record_event("form_rejected", None, {"form_id": args.form_id})
            print(f"已驳回 form#{args.form_id}（不再参与检索）")
            return 0
        if action == "add":
            eid = None
            if args.entity_zh:
                ent = store.find_entity_by_zh(args.entity_zh)
                if ent is None:
                    ent = store.upsert_entity(args.entity_zh, None,
                                              category=args.category or "person",
                                              status=STATUS_CONFIRMED)
                eid = ent.id
            else:
                ent = store.upsert_entity(args.zh, args.en,
                                          category=args.category or "other",
                                          status=STATUS_CONFIRMED)
                eid = ent.id
            f = store.add_form(
                entity_id=eid, surface_zh=args.zh, en=args.en,
                form_type=args.type or "name", chapter_from=args.from_ch,
                chapter_to=args.to_ch, context_hint=args.hint,
                status=STATUS_CONFIRMED,
            )
            store.record_event("manual_add", None, {"form_id": f.id, "zh": args.zh})
            print(f"已加入术语库 form#{f.id}: {args.zh} -> {args.en}")
            return 0
        if action == "merge":
            src = store.get_entity(args.src) or store.find_entity_by_zh(args.src)
            dst = store.get_entity(args.dst) or store.find_entity_by_zh(args.dst)
            if src is None or dst is None:
                print(f"实体未找到：src={args.src} dst={args.dst}", file=sys.stderr)
                return 1
            result = store.merge_entities(src.id, dst.id)
            print(f"已合并 {src.canonical_zh}({src.id}) -> {dst.canonical_zh}({dst.id}): {result}")
            return 0
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    workdir = Path(args.workdir)
    chapters_dir = workdir / "chapters"
    db_path = workdir / "state" / "glossary.db"
    out_dir = workdir / "output"
    if args.fresh:
        shutil.rmtree(workdir, ignore_errors=True)
    write_demo_chapters(chapters_dir)
    print(f"[demo] 已写入 10 章演示文本到 {chapters_dir}")
    translator = build_translator("mock")
    cfg = PipelineConfig(
        chapters_dir=chapters_dir,
        db_path=db_path,
        out_dir=out_dir,
        translator=translator,
        budget_tokens=args.budget_tokens,
        max_entries=args.max_entries,
    )
    with Pipeline(cfg) as pipe:
        reports = pipe.run()
        for r in reports:
            _print_report(r)
        stats = pipe.store.stats()
        print("\n=== 术语库演变树 ===")
        cmd_glossary_tree(pipe.store)
    print("\n=== 统计 ===")
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    print(f"\n演示完成：")
    print(f"  译文目录   {out_dir / 'chapters'}")
    print(f"  检索明细   {out_dir / 'selection'}")
    print(f"  章节报告   {out_dir / 'reports'}")
    print(f"  术语库     {db_path}")
    print("可运行：python -m wntrans glossary tree --db " + str(db_path))
    return 0


def cmd_glossary_tree(store: GlossaryStore) -> None:
    for ent in store.list_entities():
        forms = store.forms_of_entity(ent.id)
        if not forms:
            continue
        print(f"\n● [{ent.category}] {ent.canonical_zh} = {ent.canonical_en or '?'}")
        for f in forms:
            rng = format_range(f)
            rng = f"  {rng}" if rng else ""
            hint = f"  # {f.context_hint}" if f.context_hint else ""
            print(f"    - {f.surface_zh:<8} -> {f.en or '∅':<26} "
                  f"({f.form_type}/{f.status}){rng}{hint}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m wntrans",
        description="网文长篇连载模型翻译流水线：本章相关术语检索 + 新专名登记 + 称呼演变建模",
    )
    parser.add_argument("--version", action="version", version=f"wntrans {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="翻译一个章节目录")
    p_run.add_argument("--chapters", required=True, help="章节目录（*.txt，文件名含章节号）")
    p_run.add_argument("--db", default="glossary.db", help="术语库 SQLite 路径")
    p_run.add_argument("--out", default="output", help="输出目录")
    p_run.add_argument("--provider", default="auto",
                       choices=["auto", "mock", "openai"], help="翻译提供商")
    p_run.add_argument("--model", default=None)
    p_run.add_argument("--base-url", default=None)
    p_run.add_argument("--api-key", default=None)
    p_run.add_argument("--budget-tokens", type=int, default=1500, help="术语块 token 预算")
    p_run.add_argument("--max-entries", type=int, default=80)
    p_run.add_argument("--only", default=None, help="只跑指定章，如 1-3 或 1,4,7")
    p_run.add_argument("--force", action="store_true", help="忽略已完成状态强制重译")
    p_run.set_defaults(func=cmd_run)

    p_scan = sub.add_parser("scan", help="只扫描候选新专名并入审核队列")
    p_scan.add_argument("--chapters", required=True)
    p_scan.add_argument("--db", default="glossary.db")
    p_scan.set_defaults(func=cmd_scan)

    p_gl = sub.add_parser("glossary", help="术语库维护")
    gl_sub = p_gl.add_subparsers(dest="glossary_action", required=True)

    gl_list = gl_sub.add_parser("list", help="列出词条（默认全部）")
    gl_list.add_argument("--db", default="glossary.db")
    gl_list.add_argument("--status", choices=["auto", "candidate", "confirmed", "rejected"],
                         default=None)
    gl_list.add_argument("--category", default=None)
    gl_list.add_argument("--search", default=None)
    gl_list.add_argument("--limit", type=int, default=200)
    gl_list.set_defaults(func=cmd_glossary)

    gl_stats = gl_sub.add_parser("stats")
    gl_stats.add_argument("--db", default="glossary.db")
    gl_stats.set_defaults(func=cmd_glossary)

    gl_tree = gl_sub.add_parser("tree", help="按实体展示称呼演变树")
    gl_tree.add_argument("--db", default="glossary.db")
    gl_tree.set_defaults(func=cmd_glossary)

    gl_exp = gl_sub.add_parser("export", help="导出 JSON")
    gl_exp.add_argument("--db", default="glossary.db")
    gl_exp.add_argument("--out", default=None)
    gl_exp.set_defaults(func=cmd_glossary)

    gl_conf = gl_sub.add_parser("conflicts", help="查看译名冲突事件")
    gl_conf.add_argument("--db", default="glossary.db")
    gl_conf.set_defaults(func=cmd_glossary)

    gl_app = gl_sub.add_parser("approve", help="确认/补译一个 form")
    gl_app.add_argument("form_id", type=int)
    gl_app.add_argument("--db", default="glossary.db")
    gl_app.add_argument("--en", default=None, help="同时设置英文译法")
    gl_app.set_defaults(func=cmd_glossary)

    gl_rej = gl_sub.add_parser("reject", help="驳回一个 form")
    gl_rej.add_argument("form_id", type=int)
    gl_rej.add_argument("--db", default="glossary.db")
    gl_rej.set_defaults(func=cmd_glossary)

    gl_add = gl_sub.add_parser("add", help="人工新增词条/称呼")
    gl_add.add_argument("--db", default="glossary.db")
    gl_add.add_argument("--zh", required=True)
    gl_add.add_argument("--en", required=True)
    gl_add.add_argument("--category", default="other",
                       choices=["person", "sect", "place", "technique", "item",
                                "event", "title", "other"])
    gl_add.add_argument("--type", default="name",
                       choices=["name", "title", "alias", "sect", "place",
                                "technique", "item", "event", "term"])
    gl_add.add_argument("--entity-zh", default=None, help="挂到已有实体（其中文名）下")
    gl_add.add_argument("--from-ch", type=int, default=None)
    gl_add.add_argument("--to-ch", type=int, default=None)
    gl_add.add_argument("--hint", default=None)
    gl_add.set_defaults(func=cmd_glossary)

    gl_merge = gl_sub.add_parser("merge", help="合并两个实体（去重/归并临时称呼实体）")
    gl_merge.add_argument("--db", default="glossary.db")
    gl_merge.add_argument("--src", required=True, help="来源实体 id 或中文名")
    gl_merge.add_argument("--dst", required=True, help="目标实体 id 或中文名")
    gl_merge.set_defaults(func=cmd_glossary)

    p_demo = sub.add_parser("demo", help="用内置十章与 Mock 模型端到端演示")
    p_demo.add_argument("--workdir", default="examples")
    p_demo.add_argument("--budget-tokens", type=int, default=1500)
    p_demo.add_argument("--max-entries", type=int, default=80)
    p_demo.add_argument("--no-fresh", dest="fresh", action="store_false")
    p_demo.set_defaults(func=cmd_demo)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
