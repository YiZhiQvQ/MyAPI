#!/usr/bin/env python3
"""Online SQLite backup for MyAPI.

* Uses SQLite's ``Connection.backup`` API, so it is safe while the service is
  running (WAL mode included) and produces a consistent snapshot.
* Default destination: ``backups/`` under the project root, or the directory in
  ``MYAPI_BACKUP_DIR`` (Docker sets ``/data/backups`` so backups live on the
  mounted volume).  Override with ``--out``.
* ``--keep N`` archives older **MyAPI backups created by this script** (files
  matching ``<label>-YYYYMMDD-HHMMSS*.db`` directly in the backup directory) to
  ``<out>/archive/``.  Nothing is ever deleted: unrelated files, archives and
  any user files are never touched.
* Verifies the backup with ``PRAGMA integrity_check`` and reports row counts.

Usage
-----
  python scripts/backup.py
  python scripts/backup.py --db data/myapi.db --out backups --keep 7
  python scripts/backup.py --label before-import --keep 10
  python scripts/backup.py --list
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, List, Optional, Sequence, Tuple

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parent
for _p in (str(_ROOT), str(_HERE)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from _common import (  # noqa: E402
    backup_sqlite,
    configure_stdio,
    db_summary_counts,
    default_backup_dir,
    default_db_path,
    display_path,
    human_bytes,
    resolve_path,
    table_columns,
    table_exists,
)

_LABEL_RE = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")


class BackupError(Exception):
    pass


def _validate_source(db_path: Path) -> None:
    if not db_path.is_file():
        raise BackupError("数据库不存在：%s" % db_path)
    try:
        conn = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            if not table_exists(conn, "users"):
                raise BackupError("目标文件不是 MyAPI 数据库（缺少 users 表）：%s" % db_path)
            cols = table_columns(conn, "users")
            if "password_hash" not in cols:
                raise BackupError("目标文件看起来不是 MyAPI 数据库（users 缺少 password_hash）：%s" % db_path)
            row = conn.execute("PRAGMA integrity_check").fetchone()
            if row is not None and str(row[0]).lower() != "ok":
                raise BackupError("源数据库完整性检查失败：%s" % row[0])
        finally:
            conn.close()
    except BackupError:
        raise
    except sqlite3.Error as exc:
        raise BackupError("无法读取数据库 %s：%s" % (db_path, exc))


def _backup_regex(label: str) -> "re.Pattern[str]":
    return re.compile(r"^%s-\d{8}-\d{6}(?:-\d+)?\.db$" % re.escape(label))


def list_own_backups(out_dir: Path, label: str) -> List[Path]:
    """Own backup files only, oldest first (by name / timestamp)."""
    pattern = _backup_regex(label)
    if not out_dir.is_dir():
        return []
    files = [
        p for p in out_dir.iterdir()
        if p.is_file() and pattern.match(p.name)
    ]
    return sorted(files, key=lambda p: (p.name, p.stat().st_mtime))


def _archive_old(out_dir: Path, label: str, keep: int) -> Tuple[List[Path], List[Path]]:
    """Move oldest own backups beyond *keep* into ``out/archive``; never deletes."""
    own = list_own_backups(out_dir, label)
    if len(own) <= keep:
        return [], []
    to_archive = own[: len(own) - keep]
    archive_dir = out_dir / "archive"
    archive_dir.mkdir(parents=True, exist_ok=True)
    moved: List[Path] = []
    for src in to_archive:
        dest = archive_dir / src.name
        counter = 1
        while dest.exists():
            dest = archive_dir / ("%s-%d%s" % (src.stem, counter, src.suffix))
            counter += 1
        shutil.move(str(src), str(dest))
        moved.append(dest)
    return to_archive, moved


def make_backup(
    db_path: Any,
    out_dir: Any = None,
    *,
    label: str = "myapi",
    keep: Optional[int] = None,
    now: Optional[datetime] = None,
) -> dict:
    """Create one backup and optionally archive older own backups."""
    if not _LABEL_RE.match(label or ""):
        raise BackupError("--label 仅支持字母、数字、下划线、点、短横线（1–40 字符）")
    if keep is not None and int(keep) < 1:
        raise BackupError("--keep 必须是 >= 1 的整数（本脚本从不删除备份，超出的旧备份会移入 archive/）")
    target = resolve_path(db_path)
    _validate_source(target)
    out = resolve_path(out_dir) if out_dir else default_backup_dir()
    out.mkdir(parents=True, exist_ok=True)
    try:
        dest = backup_sqlite(target, out, prefix=label, now=now, verify=True)
    except Exception as exc:
        raise BackupError("备份失败：%s" % exc)

    summary: dict = {"backup": str(dest), "size": dest.stat().st_size, "label": label,
                     "out_dir": str(out), "archived": [], "kept": [], "counts": {}}
    try:
        conn = sqlite3.connect(str(dest))
        conn.row_factory = sqlite3.Row
        try:
            integrity = conn.execute("PRAGMA integrity_check").fetchone()
            summary["integrity"] = str(integrity[0]) if integrity is not None else "unknown"
            summary["counts"] = db_summary_counts(conn)
        finally:
            conn.close()
    except sqlite3.Error:
        summary["integrity"] = "unknown"

    if keep is not None:
        archived_from, moved_to = _archive_old(out, label, int(keep))
        summary["archived"] = [{"from": str(a), "to": str(b)} for a, b in zip(archived_from, moved_to)]
        summary["kept"] = [str(p) for p in list_own_backups(out, label)]
    return summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="backup.py",
        description="MyAPI SQLite 在线备份（安全地热备份；--keep 仅把旧的自有备份移入 archive/，不删除任何文件）。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python scripts/backup.py                          # backups/myapi-YYYYmmdd-HHMMSS.db\n"
            "  python scripts/backup.py --keep 7                 # 只保留最新 7 份，其余移到 backups/archive/\n"
            "  python scripts/backup.py --label before-import    # 自定义前缀（例如切换前）\n"
            "  python scripts/backup.py --out D:/backups --keep 14\n"
            "  python scripts/backup.py --list                   # 列出本脚本生成的自有备份\n\n"
            "Docker：默认 MYAPI_BACKUP_DIR=/data/backups（在挂载卷内），也可在容器内执行本脚本。\n"
        ),
    )
    parser.add_argument("--db", default=None, help="MyAPI 数据库（默认取 MYAPI_DB_PATH / data/myapi.db）")
    parser.add_argument("--out", default=None, help="备份目录（默认 backups/ 或 MYAPI_BACKUP_DIR）")
    parser.add_argument("--label", default="myapi", help="备份文件前缀（默认 myapi）")
    parser.add_argument("--keep", type=int, default=None, metavar="N", help="保留最新 N 份；更旧的自有备份移入 <out>/archive/（不删除，默认全部保留）")
    parser.add_argument("--list", action="store_true", help="只列出该目录下本脚本生成的自有备份，不创建新备份")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    configure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    db = resolve_path(args.db) if args.db else default_db_path()
    out = resolve_path(args.out) if args.out else default_backup_dir()

    if args.list:
        files = list_own_backups(out, args.label)
        print("备份目录：%s（前缀 %s）" % (display_path(out), args.label))
        if not files:
            print("  （暂无本脚本生成的备份）")
            return 0
        for p in files:
            stat = p.stat()
            print("  %-44s %10s  %s" % (p.name, human_bytes(stat.st_size), datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S")))
        arch = out / "archive"
        if arch.is_dir():
            n = len([x for x in arch.iterdir() if x.is_file()])
            print("  archive/ 另有 %d 个已归档文件（不会被自动删除）" % n)
        return 0

    try:
        summary = make_backup(db, out, label=args.label, keep=args.keep)
    except BackupError as exc:
        print("错误：%s" % exc, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n已取消。", file=sys.stderr)
        return 130
    except sqlite3.Error as exc:
        print("错误：SQLite 操作失败：%s" % exc, file=sys.stderr)
        return 1

    line = "=" * 68
    print(line)
    print("  MyAPI SQLite 在线备份完成")
    print(line)
    print("  源数据库: %s" % display_path(db))
    print("  备份文件: %s（%s）" % (display_path(summary["backup"]), human_bytes(int(summary.get("size") or 0))))
    print("  完整性  : PRAGMA integrity_check = %s" % summary.get("integrity", "?"))
    counts = summary.get("counts") or {}
    if counts:
        print("  数据快照: " + " / ".join("%s=%s" % (k, counts[k]) for k in
                                       ("users", "tokens", "channels", "user_subscriptions", "logs", "mods", "mod_runs")
                                       if k in counts))
    if args.keep is not None:
        archived = summary.get("archived") or []
        if archived:
            print("  归档    : %d 份旧备份已移入 %s/archive/（未删除）：" % (len(archived), display_path(out)))
            for item in archived:
                print("            - %s" % Path(item["from"]).name)
        else:
            print("  归档    : 自有备份数量未超过 --keep %d，无需归档" % int(args.keep))
        print("  当前保留: %d 份（%s）" % (len(summary.get("kept") or []), display_path(out)))
    print("")
    print("提示：")
    print("  * 备份包含完整业务数据与上游渠道 Key，请限制目录权限并妥善保管，勿提交到仓库。")
    print("  * 恢复步骤见 README.md（先停服务 -> 备份当前库 -> 用备份替换 -> 启动并验证）。")
    print("  * 本脚本从不删除备份文件；--keep 只会把旧的自有备份移动到 archive/。")
    print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
