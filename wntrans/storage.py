"""术语库存储：SQLite（标准库），原子写入、可查询、可审核。

设计要点见 models.py。库文件默认 ``glossary.db``，附带 WAL。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

from .models import (
    Entity,
    Form,
    Relation,
    STATUS_AUTO,
    STATUS_CONFIRMED,
    STATUS_REJECTED,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS entities (
    id TEXT PRIMARY KEY,
    canonical_zh TEXT NOT NULL,
    canonical_en TEXT,
    category TEXT NOT NULL DEFAULT 'other',
    first_chapter INTEGER,
    status TEXT NOT NULL DEFAULT 'auto',
    notes TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS forms (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_id TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    surface_zh TEXT NOT NULL,
    en TEXT,
    form_type TEXT NOT NULL DEFAULT 'name',
    chapter_from INTEGER,
    chapter_to INTEGER,
    context_hint TEXT,
    priority INTEGER NOT NULL DEFAULT 100,
    status TEXT NOT NULL DEFAULT 'auto',
    source_chapter INTEGER,
    occurrences INTEGER NOT NULL DEFAULT 0,
    last_chapter INTEGER,
    created_at TEXT NOT NULL,
    UNIQUE(entity_id, surface_zh)
);
CREATE INDEX IF NOT EXISTS idx_forms_surface ON forms(surface_zh);
CREATE INDEX IF NOT EXISTS idx_forms_entity ON forms(entity_id);
CREATE INDEX IF NOT EXISTS idx_forms_status ON forms(status);
CREATE TABLE IF NOT EXISTS relations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    from_entity TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    to_entity TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    rel TEXT NOT NULL,
    chapter_from INTEGER,
    chapter_to INTEGER,
    note TEXT,
    UNIQUE(from_entity, to_entity, rel)
);
CREATE TABLE IF NOT EXISTS chapters (
    no INTEGER PRIMARY KEY,
    path TEXT,
    source_sha TEXT,
    chars INTEGER,
    status TEXT NOT NULL DEFAULT 'pending',
    output_path TEXT,
    selected_forms INTEGER DEFAULT 0,
    token_estimate INTEGER DEFAULT 0,
    new_forms INTEGER DEFAULT 0,
    warnings TEXT,
    error TEXT,
    translated_at TEXT
);
CREATE TABLE IF NOT EXISTS chapter_terms (
    chapter_no INTEGER NOT NULL,
    surface_zh TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (chapter_no, surface_zh)
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    chapter_no INTEGER,
    kind TEXT NOT NULL,
    detail TEXT
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def entity_id_for(canonical_zh: str) -> str:
    """由中文规范名生成稳定实体 id（同名实体始终落到同一行）。"""
    digest = hashlib.sha1(canonical_zh.encode("utf-8")).hexdigest()[:12]
    return f"ent_{digest}"


def _row_to_entity(row: sqlite3.Row) -> Entity:
    return Entity(
        id=row["id"],
        canonical_zh=row["canonical_zh"],
        canonical_en=row["canonical_en"],
        category=row["category"],
        first_chapter=row["first_chapter"],
        status=row["status"],
        notes=row["notes"],
    )


def _row_to_form(row: sqlite3.Row) -> Form:
    return Form(
        id=row["id"],
        entity_id=row["entity_id"],
        surface_zh=row["surface_zh"],
        en=row["en"],
        form_type=row["form_type"],
        chapter_from=row["chapter_from"],
        chapter_to=row["chapter_to"],
        context_hint=row["context_hint"],
        priority=row["priority"],
        status=row["status"],
        source_chapter=row["source_chapter"],
        occurrences=row["occurrences"],
        last_chapter=row["last_chapter"],
    )


class GlossaryStore:
    """术语库 + 章节运行状态。"""

    def __init__(self, db_path: str | Path):
        self.path = Path(db_path)
        if self.path.parent and not self.path.parent.exists():
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        self.conn.execute(
            "INSERT OR IGNORE INTO schema_meta(key,value) VALUES('schema_version','1')"
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "GlossaryStore":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ---------- events ----------

    def record_event(
        self, kind: str, chapter_no: Optional[int] = None, detail: Any = None
    ) -> None:
        self.conn.execute(
            "INSERT INTO events(ts, chapter_no, kind, detail) VALUES(?,?,?,?)",
            (now_iso(), chapter_no, kind,
             json.dumps(detail, ensure_ascii=False) if detail is not None else None),
        )
        self.conn.commit()

    def list_events(self, kind: Optional[str] = None, limit: int = 500) -> list[dict]:
        if kind:
            rows = self.conn.execute(
                "SELECT * FROM events WHERE kind=? ORDER BY id DESC LIMIT ?",
                (kind, limit),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            if d.get("detail"):
                try:
                    d["detail"] = json.loads(d["detail"])
                except json.JSONDecodeError:
                    pass
            out.append(d)
        return out

    # ---------- entities ----------

    def get_entity(self, entity_id: str) -> Optional[Entity]:
        row = self.conn.execute(
            "SELECT * FROM entities WHERE id=?", (entity_id,)
        ).fetchone()
        return _row_to_entity(row) if row else None

    def find_entity_by_zh(self, zh: str) -> Optional[Entity]:
        """按规范中文名，或按任意 form 的表面形式反查实体。"""
        row = self.conn.execute(
            "SELECT * FROM entities WHERE canonical_zh=?", (zh,)
        ).fetchone()
        if row:
            return _row_to_entity(row)
        row = self.conn.execute(
            "SELECT e.* FROM entities e JOIN forms f ON f.entity_id=e.id "
            "WHERE f.surface_zh=? LIMIT 1",
            (zh,),
        ).fetchone()
        return _row_to_entity(row) if row else None

    def list_entities(self, status: Optional[str] = None) -> list[Entity]:
        if status:
            rows = self.conn.execute(
                "SELECT * FROM entities WHERE status=? ORDER BY first_chapter, id",
                (status,),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM entities ORDER BY first_chapter, id"
            ).fetchall()
        return [_row_to_entity(r) for r in rows]

    def upsert_entity(
        self,
        canonical_zh: str,
        canonical_en: Optional[str],
        category: str = "other",
        first_chapter: Optional[int] = None,
        status: str = STATUS_AUTO,
        entity_id: Optional[str] = None,
        notes: Optional[str] = None,
    ) -> Entity:
        eid = entity_id or entity_id_for(canonical_zh)
        ts = now_iso()
        existing = self.get_entity(eid)
        if existing is None:
            self.conn.execute(
                "INSERT INTO entities(id, canonical_zh, canonical_en, category, "
                "first_chapter, status, notes, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (eid, canonical_zh, canonical_en, category, first_chapter, status,
                 notes, ts, ts),
            )
        else:
            # 不覆盖已人工确认的规范译法；空值补上
            new_en = existing.canonical_en or canonical_en
            self.conn.execute(
                "UPDATE entities SET canonical_en=COALESCE(canonical_en,?), "
                "category=CASE WHEN ?='other' THEN category ELSE ? END, "
                "first_chapter=COALESCE(first_chapter,?), updated_at=? WHERE id=?",
                (canonical_en, category, category, first_chapter, ts, eid),
            )
            if existing.status == STATUS_REJECTED:
                pass
        self.conn.commit()
        return self.get_entity(eid)  # type: ignore[return-value]

    def set_entity_status(self, entity_id: str, status: str) -> None:
        self.conn.execute(
            "UPDATE entities SET status=?, updated_at=? WHERE id=?",
            (status, now_iso(), entity_id),
        )
        self.conn.commit()

    def delete_entity_if_empty(self, entity_id: str) -> bool:
        """删除没有任何 form 的实体（称呼临时挂靠后清理用）。"""
        n = self.conn.execute(
            "SELECT COUNT(*) c FROM forms WHERE entity_id=?", (entity_id,)
        ).fetchone()["c"]
        if n == 0:
            self.conn.execute("DELETE FROM entities WHERE id=?", (entity_id,))
            self.conn.commit()
            return True
        return False

    def merge_entities(self, from_id: str, to_id: str) -> dict[str, int]:
        """把 ``from_id`` 实体合并进 ``to_id``（人工去重/归并称呼用）。

        - 同表面的 Form：保留目标行，合并出现次数后删除来源行；
        - 其余 Form 改挂到目标实体；
        - 关系重指向；最后删除来源实体。返回各类处理计数。
        """
        if from_id == to_id:
            raise ValueError("不能合并实体到自身")
        if self.get_entity(from_id) is None or self.get_entity(to_id) is None:
            raise ValueError("实体不存在")
        moved = merged_forms = 0
        for f in self.forms_of_entity(from_id):
            dup = self.conn.execute(
                "SELECT id FROM forms WHERE entity_id=? AND surface_zh=?",
                (to_id, f.surface_zh),
            ).fetchone()
            if dup:
                self.conn.execute(
                    "UPDATE forms SET occurrences=occurrences+?, "
                    "last_chapter=COALESCE(?, last_chapter) WHERE id=?",
                    (f.occurrences, f.last_chapter, dup["id"]),
                )
                self.conn.execute("DELETE FROM forms WHERE id=?", (f.id,))
                merged_forms += 1
            else:
                self.conn.execute(
                    "UPDATE forms SET entity_id=? WHERE id=?", (to_id, f.id)
                )
                moved += 1
        self.conn.execute(
            "UPDATE relations SET from_entity=? WHERE from_entity=?",
            (to_id, from_id),
        )
        self.conn.execute(
            "UPDATE relations SET to_entity=? WHERE to_entity=?",
            (to_id, from_id),
        )
        # 合并后可能产生完全重复的关系行，去重
        self.conn.execute(
            "DELETE FROM relations WHERE id IN ("
            "SELECT id FROM relations r WHERE EXISTS ("
            "SELECT 1 FROM relations r2 WHERE r2.id<r.id "
            "AND r2.from_entity=r.from_entity AND r2.to_entity=r.to_entity "
            "AND r2.rel=r.rel))"
        )
        self.conn.execute("DELETE FROM entities WHERE id=?", (from_id,))
        self.conn.commit()
        self.record_event(
            "entity_merge", None,
            {"from": from_id, "to": to_id, "moved_forms": moved,
             "merged_forms": merged_forms},
        )
        return {"moved_forms": moved, "merged_forms": merged_forms}

    # ---------- forms ----------

    def add_form(
        self,
        entity_id: str,
        surface_zh: str,
        en: Optional[str],
        form_type: str = "name",
        chapter_from: Optional[int] = None,
        chapter_to: Optional[int] = None,
        context_hint: Optional[str] = None,
        priority: int = 100,
        status: str = STATUS_AUTO,
        source_chapter: Optional[int] = None,
    ) -> Form:
        """新增一个 form；同一实体下同一表面已存在则返回已有行（空译法会补上）。"""
        ts = now_iso()
        row = self.conn.execute(
            "SELECT * FROM forms WHERE entity_id=? AND surface_zh=?",
            (entity_id, surface_zh),
        ).fetchone()
        if row is not None:
            if (not row["en"]) and en:
                # 候选词补到译法；状态不被降级（auto 仍由审核流程决定）
                new_status = row["status"]
                if status != STATUS_CANDIDATE:
                    new_status = status
                self.conn.execute(
                    "UPDATE forms SET en=?, status=? WHERE id=?",
                    (en, new_status, row["id"]),
                )
                self.conn.commit()
            return self.get_form(row["id"])  # type: ignore[return-value]
        cur = self.conn.execute(
            "INSERT INTO forms(entity_id, surface_zh, en, form_type, chapter_from, "
            "chapter_to, context_hint, priority, status, source_chapter, "
            "occurrences, last_chapter, created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,0,?,?)",
            (entity_id, surface_zh, en, form_type, chapter_from, chapter_to,
             context_hint, priority, status, source_chapter, source_chapter, ts),
        )
        self.conn.commit()
        return self.get_form(cur.lastrowid)  # type: ignore[return-value]

    def get_form(self, form_id: int) -> Optional[Form]:
        row = self.conn.execute("SELECT * FROM forms WHERE id=?", (form_id,)).fetchone()
        return _row_to_form(row) if row else None

    def update_form(self, form_id: int, **fields: Any) -> Form:
        allowed = {
            "en", "form_type", "chapter_from", "chapter_to", "context_hint",
            "priority", "status", "source_chapter", "occurrences", "last_chapter",
            "entity_id",
        }
        sets, vals = [], []
        for k, v in fields.items():
            if k in allowed:
                sets.append(f"{k}=?")
                vals.append(v)
        if sets:
            vals.append(form_id)
            self.conn.execute(f"UPDATE forms SET {', '.join(sets)} WHERE id=?", vals)
            self.conn.commit()
        return self.get_form(form_id)  # type: ignore[return-value]

    def move_form(self, form_id: int, target_entity_id: str) -> None:
        """把一个表面形式挂到另一个实体下（称呼消歧/合并用）。

        若目标实体下已有同一 surface，则保留目标行、把本行的出现次数合并后删除。
        """
        form = self.get_form(form_id)
        if form is None:
            return
        dup = self.conn.execute(
            "SELECT id FROM forms WHERE entity_id=? AND surface_zh=? AND id<>?",
            (target_entity_id, form.surface_zh, form_id),
        ).fetchone()
        if dup:
            self.conn.execute(
                "UPDATE forms SET occurrences=occurrences+?, "
                "last_chapter=COALESCE(MAX(last_chapter,?),?) WHERE id=?",
                (form.occurrences, form.last_chapter, form.last_chapter, dup["id"]),
            )
            self.conn.execute("DELETE FROM forms WHERE id=?", (form_id,))
        else:
            self.conn.execute(
                "UPDATE forms SET entity_id=? WHERE id=?",
                (target_entity_id, form_id),
            )
        self.conn.commit()

    def forms_for_surface(self, surface_zh: str, usable_only: bool = True) -> list[Form]:
        sql = "SELECT * FROM forms WHERE surface_zh=?"
        params: tuple = (surface_zh,)
        if usable_only:
            sql += " AND en IS NOT NULL AND en<>'' AND status<>?"
            params = (surface_zh, STATUS_REJECTED)
        rows = self.conn.execute(sql, params).fetchall()
        return [_row_to_form(r) for r in rows]

    def forms_of_entity(self, entity_id: str, usable_only: bool = False) -> list[Form]:
        sql = "SELECT * FROM forms WHERE entity_id=?"
        if usable_only:
            sql += " AND en IS NOT NULL AND en<>'' AND status<>?"
            rows = self.conn.execute(
                sql + " ORDER BY CASE form_type WHEN 'name' THEN 0 WHEN 'title' THEN 1 "
                "WHEN 'alias' THEN 2 ELSE 3 END, COALESCE(chapter_from,0), id",
                (entity_id, STATUS_REJECTED),
            ).fetchall()
        else:
            rows = self.conn.execute(
                sql + " ORDER BY id", (entity_id,)
            ).fetchall()
        return [_row_to_form(r) for r in rows]

    def usable_forms(self) -> list[Form]:
        rows = self.conn.execute(
            "SELECT * FROM forms WHERE en IS NOT NULL AND en<>'' AND status<>? "
            "ORDER BY id",
            (STATUS_REJECTED,),
        ).fetchall()
        return [_row_to_form(r) for r in rows]

    def pending_forms(self) -> list[Form]:
        """待人工审核：auto（机器登记）或 candidate（有词无译）。"""
        rows = self.conn.execute(
            "SELECT * FROM forms WHERE status IN (?,?) ORDER BY id",
            (STATUS_AUTO, "candidate"),
        ).fetchall()
        return [_row_to_form(r) for r in rows]

    def search_forms(self, query: str) -> list[Form]:
        like = f"%{query}%"
        rows = self.conn.execute(
            "SELECT * FROM forms WHERE surface_zh LIKE ? OR en LIKE ? ORDER BY id",
            (like, like),
        ).fetchall()
        return [_row_to_form(r) for r in rows]

    def bump_occurrence(self, form_id: int, chapter_no: int, count: int = 1) -> None:
        self.conn.execute(
            "UPDATE forms SET occurrences=occurrences+?, last_chapter=? WHERE id=?",
            (count, chapter_no, form_id),
        )
        self.conn.commit()

    # ---------- relations ----------

    def add_relation(
        self,
        from_entity: str,
        to_entity: str,
        rel: str,
        chapter_from: Optional[int] = None,
        chapter_to: Optional[int] = None,
        note: Optional[str] = None,
    ) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO relations(from_entity,to_entity,rel,"
            "chapter_from,chapter_to,note) VALUES(?,?,?,?,?,?)",
            (from_entity, to_entity, rel, chapter_from, chapter_to, note),
        )
        self.conn.commit()

    def relations_from(self, entity_ids: Iterable[str]) -> list[Relation]:
        ids = list(entity_ids)
        if not ids:
            return []
        placeholders = ",".join("?" * len(ids))
        rows = self.conn.execute(
            f"SELECT * FROM relations WHERE from_entity IN ({placeholders}) "
            f"OR to_entity IN ({placeholders})",
            ids + ids,
        ).fetchall()
        return [
            Relation(
                id=r["id"], from_entity=r["from_entity"], to_entity=r["to_entity"],
                rel=r["rel"], chapter_from=r["chapter_from"],
                chapter_to=r["chapter_to"], note=r["note"],
            )
            for r in rows
        ]

    # ---------- chapter state ----------

    def upsert_chapter_terms(self, chapter_no: int, counts: dict[str, int]) -> None:
        self.conn.executemany(
            "INSERT INTO chapter_terms(chapter_no, surface_zh, count) VALUES(?,?,?) "
            "ON CONFLICT(chapter_no, surface_zh) DO UPDATE SET count=excluded.count",
            [(chapter_no, s, c) for s, c in counts.items()],
        )
        self.conn.commit()

    def get_chapter(self, no: int) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM chapters WHERE no=?", (no,)
        ).fetchone()
        return dict(row) if row else None

    def mark_chapter(
        self,
        no: int,
        path: str,
        sha: str,
        chars: int,
        status: str,
        output_path: Optional[str] = None,
        selected_forms: int = 0,
        token_estimate: int = 0,
        new_forms: int = 0,
        warnings: Optional[list[str]] = None,
        error: Optional[str] = None,
    ) -> None:
        self.conn.execute(
            "INSERT INTO chapters(no,path,source_sha,chars,status,output_path,"
            "selected_forms,token_estimate,new_forms,warnings,error,translated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(no) DO UPDATE SET path=excluded.path, source_sha=excluded.source_sha,"
            "chars=excluded.chars, status=excluded.status, output_path=excluded.output_path,"
            "selected_forms=excluded.selected_forms, token_estimate=excluded.token_estimate,"
            "new_forms=excluded.new_forms, warnings=excluded.warnings, error=excluded.error,"
            "translated_at=excluded.translated_at",
            (no, path, sha, chars, status, output_path, selected_forms,
             token_estimate, new_forms,
             json.dumps(warnings or [], ensure_ascii=False), error, now_iso()),
        )
        self.conn.commit()

    def list_chapters(self) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM chapters ORDER BY no").fetchall()
        return [dict(r) for r in rows]

    # ---------- maintenance / export ----------

    def stats(self) -> dict[str, int]:
        def scalar(sql: str) -> int:
            return int(self.conn.execute(sql).fetchone()[0])
        return {
            "entities": scalar("SELECT COUNT(*) FROM entities"),
            "forms": scalar("SELECT COUNT(*) FROM forms"),
            "usable_forms": scalar(
                "SELECT COUNT(*) FROM forms WHERE en IS NOT NULL AND en<>'' "
                f"AND status<>'{STATUS_REJECTED}'"
            ),
            "auto_forms": scalar(f"SELECT COUNT(*) FROM forms WHERE status='{STATUS_AUTO}'"),
            "confirmed_forms": scalar(
                f"SELECT COUNT(*) FROM forms WHERE status='{STATUS_CONFIRMED}'"
            ),
            "candidate_forms": scalar("SELECT COUNT(*) FROM forms WHERE status='candidate'"),
            "rejected_forms": scalar(f"SELECT COUNT(*) FROM forms WHERE status='{STATUS_REJECTED}'"),
            "relations": scalar("SELECT COUNT(*) FROM relations"),
            "chapters_done": scalar("SELECT COUNT(*) FROM chapters WHERE status='done'"),
            "conflicts": scalar("SELECT COUNT(*) FROM events WHERE kind='conflict'"),
        }

    def export_dict(self) -> dict[str, Any]:
        entities = [_row_to_entity(r).__dict__ for r in
                    self.conn.execute("SELECT * FROM entities ORDER BY id").fetchall()]
        forms = []
        for r in self.conn.execute("SELECT * FROM forms ORDER BY id").fetchall():
            f = _row_to_form(r).__dict__
            forms.append(f)
        relations = [dict(r) for r in self.conn.execute(
            "SELECT * FROM relations ORDER BY id").fetchall()]
        return {
            "version": 1,
            "exported_at": now_iso(),
            "entities": entities,
            "forms": forms,
            "relations": relations,
        }

    def import_seed(self, seed: dict[str, Any], chapter_no: int = 0) -> int:
        """导入人工种子术语表。

        格式：
        {"entities": [{"zh": "林玄", "en": "Lin Xuan", "category": "person",
                       "forms": [{"zh": "师父", "en": "Master", "type": "title",
                                  "from": 1, "to": null, "hint": "..."}]}]}
        也支持扁平 {"terms": [{"zh":..., "en":..., "category":..., ...}]}。
        导入的条目状态为 confirmed。返回写入的 form 数。
        """
        count = 0
        entities = seed.get("entities")
        if entities:
            for ent in entities:
                e = self.upsert_entity(
                    canonical_zh=ent["zh"],
                    canonical_en=ent.get("en"),
                    category=ent.get("category", "other"),
                    first_chapter=ent.get("first_chapter", chapter_no or None),
                    status=STATUS_CONFIRMED,
                    notes=ent.get("notes"),
                )
                for fm in ent.get("forms", []):
                    self.add_form(
                        entity_id=e.id,
                        surface_zh=fm["zh"],
                        en=fm.get("en"),
                        form_type=fm.get("type", "name"),
                        chapter_from=fm.get("from"),
                        chapter_to=fm.get("to"),
                        context_hint=fm.get("hint"),
                        priority=fm.get("priority", 100),
                        status=STATUS_CONFIRMED,
                        source_chapter=chapter_no or None,
                    )
                    count += 1
        for t in seed.get("terms", []):
            e = self.upsert_entity(
                canonical_zh=t["zh"],
                canonical_en=t.get("en"),
                category=t.get("category", "other"),
                first_chapter=t.get("first_chapter", chapter_no or None),
                status=STATUS_CONFIRMED,
            )
            self.add_form(
                entity_id=e.id, surface_zh=t["zh"], en=t.get("en"),
                form_type=t.get("type", "name"),
                chapter_from=t.get("from"), chapter_to=t.get("to"),
                context_hint=t.get("hint"), status=STATUS_CONFIRMED,
                source_chapter=chapter_no or None,
            )
            count += 1
        self.record_event("seed_import", chapter_no or None, {"forms": count})
        return count
