"""内部历史库（本地 SQLite）：记录已成功归档的视频，供后续同番号版本择优。

2026-12-30 schema v3：
- 判重身份 = 归一番号（number_key：系列 + 数字值）+ extra（FLAB 片段）+ 分集 part；
  版本、字幕、分辨率不拆身份；展示用 number / 路径保持原串；
- 同一身份只保留最佳一份，优先级：版本档位（LTX > 破解 > 流出 > 无码 > 有码）
  > 分辨率 > 中文字幕 -C > 文件大小；
- 后续同身份较差/相同候选由计划器移入回收站；新候选更优时替换旧档（旧档视频入回收站）；
- schema < 3 旧库首次写打开（含 open_existing 触发的升级）先备份到 `.bak_schema{ver}_时间戳.sqlite3`，
  再在单事务内按新身份键重建、按 compare_rank 留优并保留最早 first_organized_at；
  被合并掉的旧行写入同目录 `.migration_conflicts_<时间戳>.json` 并挂到实例属性；
- 只写本地，不写云盘；仅归档成功并经执行器回读后才记录。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime
from pathlib import Path

from .config import ConfigError
from .naming import content_key, number_key, numbers_match, version_tier_from_mosaic

SCHEMA_VERSION = 3
HISTORY_BACKENDS = ("openlist", "local")


def _normalize_backend_name(backend: str | None) -> str:
    value = str(backend or "openlist").strip().lower()
    if value not in HISTORY_BACKENDS:
        raise ConfigError(f"非法的历史库 backend 标记：{backend!r}")
    return value


def _has_named_table(conn, name: str) -> bool:
    try:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone() is not None
    except sqlite3.DatabaseError:
        return False


def _stored_backend(conn) -> str:
    if not _has_named_table(conn, "mdx_meta"):
        return "openlist"
    try:
        row = conn.execute("SELECT value FROM mdx_meta WHERE key='backend'").fetchone()
    except sqlite3.DatabaseError as exc:
        raise ConfigError("历史库 mdx_meta 表结构异常，无法确认 backend 归属") from exc
    value = str(row[0]).strip() if row and row[0] is not None else "openlist"
    return _normalize_backend_name(value)


def verify_history_backend_path(db_path: str | Path, expected_backend: str) -> None:
    """只读校验历史库归属：无 mdx_meta 的旧库视为 openlist，后端不符直接 ConfigError。"""
    raw = str(db_path or "").strip()
    expected = _normalize_backend_name(expected_backend)
    if not raw or raw == ":memory:":
        return
    p = Path(raw).expanduser()
    if not p.exists():
        return
    uri = p.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10.0)
    try:
        stored = _stored_backend(conn)
    except sqlite3.DatabaseError:
        return
    finally:
        conn.close()
    if stored != expected:
        raise ConfigError(
            f"历史库后端不匹配：该历史库标记为 backend={stored}，当前配置 backend={expected}。"
            "本地模式与网盘模式必须使用各自独立的 history_db，拒绝跨后端混用同一历史库"
        )


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _norm_part(part):
    if part is None or part == "":
        return None
    try:
        return int(part)
    except Exception:
        return str(part)


def identity_key(number, extra, part, *_legacy) -> str:
    """内容身份键（只含番号 + extra + part；旧参数 mosaic/subtitle 被忽略）。"""
    return content_key(number, extra, part)


def row_identity_key(row: dict) -> str:
    return identity_key(row.get("number"), row.get("extra"), row.get("part"))


def _resolution(v):
    if v is None or v == "":
        return None
    try:
        return int(v)
    except Exception:
        return None


def _size(row: dict) -> int:
    return int(row.get("size_bytes", row.get("size", 0)) or 0)


def _version_tier(row: dict) -> int:
    val = row.get("version_tier")
    if val is not None and val != "":
        try:
            return int(val)
        except Exception:
            pass
    attrs = row.get("attributes") or {}
    if isinstance(attrs, str):
        try:
            attrs = json.loads(attrs)
        except Exception:
            attrs = {}
    if attrs:
        if attrs.get("ltx"):
            return 5
        if attrs.get("cracked"):
            return 4
        if attrs.get("leaked"):
            return 3
        if attrs.get("uncensored"):
            return 2
        if attrs.get("youma"):
            return 1
    return version_tier_from_mosaic(row.get("mosaic"))


def rank_tuple(row: dict) -> tuple:
    """比较用优先级元组（越大越优）：版本档位 > 分辨率 > 中文字幕 > 大小。"""
    res = _resolution(row.get("resolution_height"))
    return (
        _version_tier(row),
        res if res is not None else 0,
        1 if row.get("subtitle") else 0,
        _size(row),
    )


def compare_rank(new_row: dict, best_row: dict) -> int:
    """返回 -1=新较差 / 0=相同 / 1=新更优。"""
    a, b = rank_tuple(new_row), rank_tuple(best_row)
    if a < b:
        return -1
    if a > b:
        return 1
    return 0


def compare_specs(new_row: dict, best_row: dict) -> int:
    """兼容旧调用：完整优先级比较（版本 > 分辨率 > 字幕 > 大小）。"""
    return compare_rank(new_row, best_row)


def is_lower_spec(new_row: dict, best_row: dict) -> bool:
    return compare_rank(new_row, best_row) < 0


_CREATE_SQL = """
CREATE TABLE IF NOT EXISTS organized_videos (
    identity_key TEXT PRIMARY KEY,
    number TEXT NOT NULL,
    extra TEXT NOT NULL DEFAULT '',
    part INTEGER,
    version_tier INTEGER NOT NULL DEFAULT 1,
    mosaic TEXT NOT NULL DEFAULT '',
    subtitle INTEGER NOT NULL DEFAULT 0,
    size_bytes INTEGER NOT NULL,
    resolution_height INTEGER,
    category TEXT,
    target_path TEXT,
    folder_rel TEXT,
    target_name TEXT,
    source_path TEXT,
    source_name TEXT,
    spec_json TEXT NOT NULL DEFAULT '{}',
    first_organized_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_organized_number ON organized_videos(number);
"""

_RECORD_COLS = [
    "identity_key", "number", "extra", "part", "version_tier", "mosaic", "subtitle",
    "size_bytes", "resolution_height", "category", "target_path", "folder_rel",
    "target_name", "source_path", "source_name", "spec_json",
    "first_organized_at", "updated_at",
]


def _has_table(conn) -> bool:
    try:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='organized_videos'"
        ).fetchone() is not None
    except sqlite3.DatabaseError:
        return False


def _columns(conn) -> set[str]:
    try:
        return {r[1] for r in conn.execute("PRAGMA table_info(organized_videos)").fetchall()}
    except sqlite3.DatabaseError:
        return set()


def _next_available_path(stem: str, suffix: str) -> Path:
    """按 `<stem><suffix>` / `<stem>_N<suffix>` 取一个尚不存在的本地路径，避免覆盖已有文件。"""
    idx = 0
    while True:
        tag = "" if idx == 0 else f"_{idx}"
        p = Path(f"{stem}{tag}{suffix}")
        if not p.exists():
            return p
        idx += 1


class HistoryDB:
    """线程安全的本地 SQLite 历史库（执行器多 worker 并发写时由内部锁串行化）。"""

    def __init__(self, path, *, readonly: bool = False, backend: str | None = None):
        raw = str(path or "").strip()
        if not raw:
            raise ValueError("历史库路径不能为空")
        self.readonly = readonly
        self.backend = _normalize_backend_name(backend)
        self.migration_backup: str | None = None
        self.migration_conflicts_file: str | None = None
        self.migration_conflicts: list[dict] = []
        if raw == ":memory:":
            self.path = raw
        else:
            self.path = str(Path(raw).expanduser().resolve())
            if not readonly:
                Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        conn = sqlite3.connect(self.path, check_same_thread=False, timeout=10.0)
        self.conn: sqlite3.Connection | None = conn
        conn.row_factory = sqlite3.Row
        with self._lock:
            conn.execute("PRAGMA busy_timeout = 5000")
            if not readonly:
                try:
                    ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
                except sqlite3.DatabaseError as exc:
                    try:
                        conn.close()
                    finally:
                        self.conn = None
                    raise RuntimeError(
                        f"历史库无法打开（文件损坏或不是 SQLite 数据库）：{self.path}"
                    ) from exc
                if ver > SCHEMA_VERSION:
                    try:
                        conn.close()
                    finally:
                        self.conn = None
                    raise RuntimeError(f"历史库版本过新：{ver} > {SCHEMA_VERSION}")
                self._check_and_tag_backend()
                try:
                    self._prepare_writable()
                except sqlite3.DatabaseError as exc:
                    try:
                        conn.close()
                    finally:
                        self.conn = None
                    raise RuntimeError(
                        f"历史库无法打开（文件损坏或不是 SQLite 数据库）：{self.path}"
                    ) from exc
                except Exception:
                    conn.close()
                    self.conn = None
                    raise
            else:
                try:
                    ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
                except sqlite3.DatabaseError as exc:
                    try:
                        conn.close()
                    finally:
                        self.conn = None
                    raise RuntimeError(
                        f"历史库无法读取（文件损坏或不是 SQLite 数据库）：{self.path}"
                    ) from exc
                if ver > SCHEMA_VERSION:
                    try:
                        conn.close()
                    finally:
                        self.conn = None
                    raise RuntimeError(f"历史库版本过新：{ver} > {SCHEMA_VERSION}")
                self._check_and_tag_backend()

    def _check_and_tag_backend(self) -> None:
        """在任何迁移/写表之前校验 backend；不符时关闭连接并抛 ConfigError（绝不改写对方库）。"""
        conn = self._require_conn()
        try:
            has_meta = _has_named_table(conn, "mdx_meta")
            has_org = _has_table(conn)
            ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
            # 无 meta 的旧库（已有 organized_videos 或 user_version>0）视为 openlist；全新空库按当前后端初始化
            stored = _stored_backend(conn) if (has_meta or has_org or ver > 0) else self.backend
        except Exception:
            conn.close()
            self.conn = None
            raise
        if stored != self.backend:
            conn.close()
            self.conn = None
            raise ConfigError(
                f"历史库后端不匹配：该历史库标记为 backend={stored}，当前配置 backend={self.backend}。"
                "本地模式与网盘模式必须使用各自独立的 history_db，拒绝跨后端混用同一历史库"
            )
        if not self.readonly:
            conn.execute("CREATE TABLE IF NOT EXISTS mdx_meta (key TEXT PRIMARY KEY, value TEXT)")
            conn.execute("INSERT OR REPLACE INTO mdx_meta (key, value) VALUES ('backend', ?)", (self.backend,))
            conn.commit()

    def _prepare_writable(self):
        conn = self._require_conn()
        ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
        table = _has_table(conn)
        cols = _columns(conn) if table else set()
        needs_migrate = table and ("version_tier" not in cols or ver < SCHEMA_VERSION)
        if needs_migrate:
            self._migrate_schema(ver)
            return
        conn.executescript(_CREATE_SQL)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.commit()

    def _migrate_schema(self, ver: int):
        """通用版本迁移（ver < SCHEMA_VERSION）：先备份，再单事务按新身份键重建并留痕被合并行。"""
        conn = self._require_conn()
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup = ""
        if self.path != ":memory:":
            backup_path = _next_available_path(
                f"{self.path}.bak_schema{ver}_{stamp}", ".sqlite3"
            )
            backup = str(backup_path)
            _sqlite_backup_snapshot(Path(self.path), backup_path)
            self.migration_backup = backup

        conflict_path: Path | None = None
        conflicts: list[dict] = []
        conflict_written = False
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = [dict(r) for r in conn.execute("SELECT * FROM organized_videos").fetchall()]
            groups: dict[str, list[tuple[dict, dict]]] = {}
            for r in rows:
                rec = {
                    "number": str(r.get("number") or ""),
                    "extra": str(r.get("extra") or ""),
                    "part": _norm_part(r.get("part")),
                    "version_tier": _version_tier(r),
                    "mosaic": str(r.get("mosaic") or ""),
                    "subtitle": 1 if r.get("subtitle") else 0,
                    "size_bytes": int(r.get("size_bytes") or 0),
                    "resolution_height": _resolution(r.get("resolution_height")),
                    "category": r.get("category"),
                    "target_path": r.get("target_path"),
                    "folder_rel": r.get("folder_rel"),
                    "target_name": r.get("target_name"),
                    "source_path": r.get("source_path"),
                    "source_name": r.get("source_name"),
                    "spec_json": r.get("spec_json") or "{}",
                    "first_organized_at": r.get("first_organized_at") or now_iso(),
                    "updated_at": r.get("updated_at") or now_iso(),
                }
                rec["identity_key"] = row_identity_key(rec)
                groups.setdefault(rec["identity_key"], []).append((r, rec))

            grouped: dict[str, dict] = {}
            for key, pairs in groups.items():
                best_pair = pairs[0]
                for pair in pairs[1:]:
                    if compare_rank(pair[1], best_pair[1]) > 0:
                        best_pair = pair
                rec = dict(best_pair[1])
                timestamps = [
                    str(p[1].get("first_organized_at") or "")
                    for p in pairs if p[1].get("first_organized_at")
                ]
                if timestamps:
                    rec["first_organized_at"] = min(timestamps)
                grouped[key] = rec
                for old_row, loser_rec in pairs:
                    if old_row is best_pair[0]:
                        continue
                    conflicts.append({
                        "old_identity_key": str(old_row.get("identity_key") or ""),
                        "number": loser_rec["number"],
                        "target_path": loser_rec["target_path"],
                        "target_size": loser_rec["size_bytes"],
                        "new_identity_key": key,
                    })

            conn.execute("DROP TABLE IF EXISTS organized_videos_v1")
            conn.execute("ALTER TABLE organized_videos RENAME TO organized_videos_v1")
            conn.execute("DROP INDEX IF EXISTS idx_organized_number")
            for stmt in _CREATE_SQL.strip().split(";"):
                stmt = stmt.strip()
                if stmt:
                    conn.execute(stmt)
            cols = ", ".join(_RECORD_COLS)
            marks = ", ".join("?" for _ in _RECORD_COLS)
            for key in sorted(grouped):
                rec = grouped[key]
                conn.execute(f"INSERT INTO organized_videos ({cols}) VALUES ({marks})",
                             [rec[c] for c in _RECORD_COLS])
            conn.execute("DROP TABLE organized_videos_v1")
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

            # 冲突报告在提交前原子落盘，避免“库已迁移但合并记录静默丢失”；仅冲突存在时写。
            if conflicts and self.path != ":memory:":
                conflict_path = _next_available_path(
                    f"{self.path}.migration_conflicts_{stamp}", ".json"
                )
                payload = json.dumps(conflicts, ensure_ascii=False, indent=2) + "\n"
                tmp = conflict_path.with_name(f".{conflict_path.name}.{os.getpid()}.tmp")
                try:
                    tmp.write_text(payload, encoding="utf-8")
                    os.replace(tmp, conflict_path)
                finally:
                    if tmp.exists():
                        tmp.unlink()
                conflict_written = True

            conn.commit()
        except Exception:
            conn.rollback()
            if conflict_written and conflict_path is not None:
                try:
                    conflict_path.unlink()
                except OSError:
                    pass
            raise

        if conflict_path is not None and conflicts:
            self.migration_conflicts_file = str(conflict_path)
            self.migration_conflicts = conflicts

    @classmethod
    def open_existing(cls, path, *, backend: str | None = None):
        """计划/只读阶段使用：文件不存在返回 None；schema < 3 旧库会先备份并自动迁移到 v3。"""
        raw = str(path or "").strip()
        if not raw:
            return None
        expected = _normalize_backend_name(backend)
        if raw == ":memory:":
            return cls(raw, backend=expected)
        p = Path(raw).expanduser()
        if not p.exists():
            return None
        probe = sqlite3.connect(str(p), timeout=10.0)
        try:
            ver = int(probe.execute("PRAGMA user_version").fetchone()[0])
            table = probe.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='organized_videos'"
            ).fetchone() is not None
            cols = {r[1] for r in probe.execute("PRAGMA table_info(organized_videos)").fetchall()} if table else set()
            needs = table and (ver < SCHEMA_VERSION or "version_tier" not in cols)
        except sqlite3.DatabaseError:
            needs = False
        finally:
            probe.close()
        if needs:
            obj = cls(str(p), readonly=False, backend=expected)
            obj.readonly = True
            return obj
        return cls(str(p), readonly=True, backend=expected)

    def close(self):
        with self._lock:
            conn = self.conn
            self.conn = None
            if conn is not None:
                conn.close()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def _require_conn(self) -> sqlite3.Connection:
        if self.conn is None:
            raise RuntimeError("历史库已关闭")
        return self.conn

    def get_by_key(self, key: str) -> dict | None:
        with self._lock:
            conn = self._require_conn()
            try:
                row = conn.execute(
                    "SELECT * FROM organized_videos WHERE identity_key = ?", (key,)
                ).fetchone()
            except sqlite3.OperationalError:
                return None
            return dict(row) if row else None

    def lookup(self, row: dict) -> dict | None:
        return self.get_by_key(row_identity_key(row))

    def lookup_fields(self, number, extra, part, *_legacy) -> dict | None:
        return self.get_by_key(identity_key(number, extra, part))

    def record_success(self, row: dict, target_path: str | None = None) -> str:
        """记录一条成功归档记录；同一内容身份只保留最佳一条。

        返回 inserted / updated / kept_existing。新记录较差时不降级覆盖。
        """
        if self.readonly:
            raise RuntimeError("只读历史库不可写入")
        key = row_identity_key(row)
        part = _norm_part(row.get("part"))
        now = now_iso()
        size = _size(row)
        resolution = _resolution(row.get("resolution_height"))
        target = target_path or row.get("target_path") or ""
        spec = {
            "attributes": row.get("attributes") or {},
            "ext": row.get("ext"),
            "kind": row.get("kind"),
            "version_suffix": row.get("version_suffix"),
            "version_label": row.get("version_label"),
            "version_source": row.get("version_source"),
            "domestic": bool(row.get("domestic")),
            "domestic_reasons": list(row.get("domestic_reasons") or []),
            "resolution": row.get("resolution"),
            "width": row.get("width"),
            "height": row.get("height"),
            "subtitle_source": row.get("subtitle_source"),
            "probe_status": row.get("probe_status"),
            "spec_summary": row.get("spec_summary"),
        }
        rec = {
            "identity_key": key,
            "number": str(row.get("number") or ""),
            "extra": str(row.get("extra") or ""),
            "part": part,
            "version_tier": _version_tier(row),
            "mosaic": str(row.get("mosaic") or ""),
            "subtitle": 1 if row.get("subtitle") else 0,
            "size_bytes": size,
            "resolution_height": resolution,
            "category": row.get("category"),
            "target_path": target or None,
            "folder_rel": row.get("folder_rel"),
            "target_name": row.get("target_name"),
            "source_path": row.get("path") or row.get("source_path"),
            "source_name": row.get("name") or row.get("source_name"),
            "spec_json": json.dumps(spec, ensure_ascii=False, sort_keys=True),
            "first_organized_at": now,
            "updated_at": now,
        }
        with self._lock:
            conn = self._require_conn()
            existing = self.get_by_key(key)
            if existing is None:
                cols = ", ".join(_RECORD_COLS)
                marks = ", ".join("?" for _ in _RECORD_COLS)
                conn.execute(
                    f"INSERT INTO organized_videos ({cols}) VALUES ({marks})",
                    [rec[c] for c in _RECORD_COLS],
                )
                conn.commit()
                return "inserted"
            if compare_rank(rec, existing) < 0:
                return "kept_existing"
            update_cols = [c for c in _RECORD_COLS if c not in ("identity_key", "first_organized_at")]
            sets = ", ".join(f"{c} = ?" for c in update_cols)
            conn.execute(
                f"UPDATE organized_videos SET {sets} WHERE identity_key = ?",
                [rec[c] for c in update_cols] + [key],
            )
            conn.commit()
            return "updated"

    def import_archive_rows(self, rows: list[dict]) -> dict:
        """从已验证成功的计划中回填 archive 行；兼容旧计划没有 extra / version_tier 字段。"""
        stats = {"inserted": 0, "updated": 0, "kept_existing": 0, "skipped_rows": 0}
        for row in rows:
            if row.get("action") not in (None, "archive"):
                stats["skipped_rows"] += 1
                continue
            rec = dict(row)
            if "extra" not in rec:
                parts = str(rec.get("variant_key") or "").split("|")
                rec["extra"] = parts[1] if len(parts) >= 4 else None
            result = self.record_success(rec, rec.get("target_path"))
            stats[result] = stats.get(result, 0) + 1
        return stats

    def all_records(self) -> list[dict]:
        """只读返回全部内部历史记录（修复计划只读校验用）。"""
        with self._lock:
            conn = self._require_conn()
            try:
                cur = conn.execute("SELECT * FROM organized_videos")
                return [dict(r) for r in cur.fetchall()]
            except sqlite3.OperationalError:
                return []

    def relocate_folders(self, folder_map: dict[str, str], dest_root: str) -> int:
        """目录原地改名后同步历史库的 folder_rel 与 target_path（单事务）。"""
        clean_map = {str(k).strip("/"): str(v).strip("/") for k, v in (folder_map or {}).items() if k and v}
        if not clean_map:
            return 0
        root = str(dest_root or "").rstrip("/")
        with self._lock:
            conn = self._require_conn()
            rows = [dict(r) for r in conn.execute(
                "SELECT identity_key, folder_rel, target_path FROM organized_videos"
            ).fetchall()]
            updates = []
            for r in rows:
                fr = str(r.get("folder_rel") or "")
                new_fr = clean_map.get(fr)
                if not new_fr:
                    continue
                old_tp = str(r.get("target_path") or "")
                fname = old_tp.rsplit("/", 1)[-1] if old_tp else ""
                if root:
                    new_tp = f"{root}/{new_fr}/{fname}" if fname else f"{root}/{new_fr}"
                else:
                    new_tp = old_tp.replace(f"/{fr}/", f"/{new_fr}/", 1)
                updates.append((new_fr, new_tp, now_iso(), r["identity_key"]))
            if not updates:
                return 0
            try:
                conn.execute("BEGIN")
                conn.executemany(
                    "UPDATE organized_videos SET folder_rel = ?, target_path = ?, updated_at = ? "
                    "WHERE identity_key = ?",
                    updates,
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            return len(updates)

    def list_records(self, number: str | None = None, limit: int = 50) -> list[dict]:
        limit = max(1, int(limit or 50))
        with self._lock:
            conn = self._require_conn()
            try:
                if number:
                    query = str(number)
                    q_key = number_key(query)
                    cur = conn.execute("SELECT * FROM organized_videos ORDER BY updated_at DESC")
                    out: list[dict] = []
                    for r in cur:
                        row = dict(r)
                        rnum = str(row.get("number") or "")
                        if numbers_match(rnum, query) or (q_key and number_key(rnum) == q_key):
                            out.append(row)
                            if len(out) >= limit:
                                break
                    return out
                cur = conn.execute(
                    "SELECT * FROM organized_videos ORDER BY updated_at DESC LIMIT ?", (limit,)
                )
                return [dict(r) for r in cur.fetchall()]
            except sqlite3.OperationalError:
                return []

    def find_by_size(self, size_bytes: int) -> list[dict]:
        """按字节大小精确查询全部历史记录（供 planner 同字节跨番号兜底复核使用）。"""
        with self._lock:
            conn = self._require_conn()
            try:
                cur = conn.execute(
                    "SELECT * FROM organized_videos WHERE size_bytes = ? ORDER BY number, target_path",
                    (int(size_bytes),),
                )
                return [dict(r) for r in cur.fetchall()]
            except (sqlite3.OperationalError, TypeError, ValueError):
                return []

    def count(self) -> int:
        with self._lock:
            conn = self._require_conn()
            try:
                return int(conn.execute("SELECT COUNT(*) FROM organized_videos").fetchone()[0])
            except sqlite3.OperationalError:
                return 0

def _unique_db_backup(path: Path, label: str) -> Path:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    bp = path.with_name(f"{path.name}.bak_{label}_{stamp}.sqlite3")
    idx = 1
    while bp.exists():
        bp = path.with_name(f"{path.name}.bak_{label}_{stamp}_{idx}.sqlite3")
        idx += 1
    return bp


def _sqlite_backup_snapshot(src: Path, dst: Path) -> None:
    """用 SQLite 在线备份 API 生成一致的独立快照（包含 WAL 中已提交的数据）。"""
    if dst.exists():
        raise RuntimeError(f"备份目标已存在，拒绝覆盖：{dst}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        src_conn = sqlite3.connect(str(src), timeout=10.0)
        dst_conn = sqlite3.connect(str(dst), timeout=10.0)
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()
    except Exception:
        try:
            if dst.exists():
                dst.unlink()
        except OSError:
            pass
        raise


def reset_history_db(db_path: str, *, backend: str | None = None) -> dict:
    """把旧历史库备份为时间戳快照，并新建一个空库（保留旧库备份，不丢 WAL 数据）。"""
    expected = _normalize_backend_name(backend)
    raw = str(db_path or "").strip()
    if not raw or raw == ":memory:":
        return {"skipped": True, "backup": "", "history_path": raw, "updated": 0}
    path = Path(raw).expanduser().resolve()
    verify_history_backend_path(path, expected)
    backup = ""
    if path.exists():
        bp = _unique_db_backup(path, "destchange")
        _sqlite_backup_snapshot(path, bp)
        backup = str(bp)
        # 快照已完整生成，再移除原库及其 sidecar，保证新建的是干净空库。
        for side in (path, Path(str(path) + "-wal"), Path(str(path) + "-shm")):
            if side.exists():
                side.unlink()
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
    h = HistoryDB(str(path), backend=expected)
    h.close()
    return {"skipped": False, "backup": backup, "history_path": str(path), "updated": 0}


def prepare_history_dest_change(old_db_path: str, new_db_path: str, old_dest_root: str,
                                new_dest_root: str, mode: str = "new", *,
                                backend: str | None = None) -> dict:
    """修改 dest_root 时处理本地历史库。

    mode="new"     ：备份旧库后新建空库（默认，不修改旧库记录；旧库保留在备份文件里）。
    mode="migrate" ：备份旧库后把 target_path 的 dest_root 前缀批量替换为新 dest_root。
    不涉及云盘请求，不删除旧库备份。
    """
    expected = _normalize_backend_name(backend)
    if mode not in ("new", "migrate"):
        raise ValueError(f"未知的历史库处理方式：{mode}")
    old_root = str(old_dest_root or "").rstrip("/")
    new_root = str(new_dest_root or "").rstrip("/")
    if not old_root or not new_root or old_root == new_root:
        return {"skipped": True, "mode": mode, "backup": "", "updated": 0, "history_path": str(new_db_path or "")}
    old_raw = str(old_db_path or "").strip()
    new_raw = str(new_db_path or "").strip()
    if not new_raw or new_raw == ":memory:":
        return {"skipped": True, "mode": mode, "backup": "", "updated": 0, "history_path": new_raw}
    new_path = Path(new_raw).expanduser().resolve()
    old_path = Path(old_raw).expanduser().resolve() if old_raw and old_raw != ":memory:" else new_path
    same = old_path == new_path
    verify_history_backend_path(old_path, expected)
    verify_history_backend_path(new_path, expected)

    if mode == "new":
        if same:
            res = reset_history_db(str(new_path), backend=expected)
            return {"skipped": False, "mode": "new", "backup": res["backup"],
                    "updated": 0, "history_path": str(new_path)}
        new_path.parent.mkdir(parents=True, exist_ok=True)
        if new_path.exists():
            raise RuntimeError(f"新历史库路径已存在，拒绝覆盖；请先备份或改名：{new_path}")
        backup = ""
        if old_path.exists():
            bp = _unique_db_backup(old_path, "destchange")
            _sqlite_backup_snapshot(old_path, bp)
            backup = str(bp)
        h = HistoryDB(str(new_path), backend=expected)
        h.close()
        return {"skipped": False, "mode": "new", "backup": backup,
                "updated": 0, "history_path": str(new_path)}

    # migrate
    if not old_path.exists():
        new_path.parent.mkdir(parents=True, exist_ok=True)
        if not new_path.exists():
            h = HistoryDB(str(new_path), backend=expected)
            h.close()
        return {"skipped": False, "mode": "migrate", "backup": "", "updated": 0,
                "history_path": str(new_path)}
    if not same and new_path.exists():
        raise RuntimeError(f"目标历史库路径已存在，拒绝覆盖：{new_path}")
    bp = _unique_db_backup(old_path, "destchange")
    _sqlite_backup_snapshot(old_path, bp)
    if same:
        target = old_path
    else:
        new_path.parent.mkdir(parents=True, exist_ok=True)
        _sqlite_backup_snapshot(old_path, new_path)
        target = new_path
    h = HistoryDB(str(target), backend=expected)
    h.close()
    conn = sqlite3.connect(str(target), timeout=10.0)
    updated = 0
    try:
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='organized_videos'"
        ).fetchone() is not None
        if has_table:
            rows = conn.execute("SELECT identity_key, target_path FROM organized_videos").fetchall()
            now = now_iso()
            for key, tp in rows:
                text = str(tp or "")
                if text == old_root:
                    new_tp = new_root
                elif text.startswith(old_root + "/"):
                    new_tp = new_root + text[len(old_root):]
                else:
                    continue
                conn.execute(
                    "UPDATE organized_videos SET target_path = ?, updated_at = ? WHERE identity_key = ?",
                    (new_tp, now, key),
                )
                updated += 1
            conn.commit()
    finally:
        conn.close()
    return {"skipped": False, "mode": "migrate", "backup": str(bp), "updated": updated,
            "history_path": str(target)}
