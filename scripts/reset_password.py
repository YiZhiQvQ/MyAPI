#!/usr/bin/env python3
"""Reset a MyAPI administrator/employee password from the command line.

Sessions are stateless HMAC cookies whose payload embeds a digest of the
user's ``password_hash`` (``pv``).  Re-hashing the password with a fresh bcrypt
salt changes that digest, so every existing session for the account becomes
invalid immediately on the next request — no session table or cleanup needed.

Usage
-----
  python scripts/reset_password.py root --password 'NewStrongPass!2026'
  python scripts/reset_password.py --username user01 --generate
  python scripts/reset_password.py --list
  python scripts/reset_password.py root --generate --all-sessions

The password can also come from ``MYAPI_NEW_PASSWORD`` or an interactive hidden
prompt.  ``--all-sessions`` additionally rotates the DB-persisted session secret
(invalidates sessions of *all* users; requires MYAPI_SECRET_KEY to be empty).
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import re
import secrets
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, List, Optional, Sequence

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parent
for _p in (str(_ROOT), str(_HERE)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from _common import (  # noqa: E402
    configure_stdio,
    connect_rw,
    default_db_path,
    display_path,
    fmt_ts,
    resolve_path,
    table_columns,
    table_exists,
)


class ResetError(Exception):
    pass


def _hash_password(password: str) -> str:
    try:
        from myapi.auth import hash_password

        return hash_password(password)
    except ImportError:
        import bcrypt

        if len(password) < 8:
            raise ValueError("密码至少需要 8 位")
        if len(password.encode("utf-8")) > 72:
            raise ValueError("密码过长（UTF-8 编码后最多 72 字节）")
        return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=12)).decode("ascii")


def _validate_password(password: str) -> None:
    try:
        from myapi.auth import validate_password

        validate_password(password)
    except ImportError:
        if not isinstance(password, str) or len(password) < 8:
            raise ValueError("密码至少需要 8 位")
        if len(password.encode("utf-8")) > 72:
            raise ValueError("密码过长（UTF-8 编码后最多 72 字节）")


def _password_version(password_hash: str) -> str:
    """Same digest as myapi.auth._password_version (kept local to avoid private import)."""
    return hashlib.sha256((password_hash or "").encode("utf-8")).hexdigest()[:16]


def _open_target(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise ResetError("数据库不存在：%s。请确认 --db，或先启动一次 MyAPI / 运行 seed_demo.py。" % path)
    try:
        conn = connect_rw(path)
    except sqlite3.Error as exc:
        raise ResetError("无法打开数据库 %s：%s" % (path, exc))
    try:
        if not table_exists(conn, "users"):
            raise ResetError("目标数据库不是 MyAPI 数据库（缺少 users 表）：%s" % path)
        cols = table_columns(conn, "users")
        if "password_hash" not in cols:
            if "password" in cols:
                raise ResetError("目标数据库看起来是 legacy gateway 源库（users.password），不是 MyAPI 目标库：%s" % path)
            raise ResetError("目标数据库 users 表缺少 password_hash 列，无法重置：%s" % path)
    except ResetError:
        conn.close()
        raise
    except sqlite3.Error as exc:
        conn.close()
        raise ResetError("读取目标数据库失败：%s" % exc)
    return conn


def _list_users(conn: sqlite3.Connection) -> int:
    rows = conn.execute(
        "SELECT id, username, display_name, role, status, last_login_at FROM users ORDER BY (role>=100) DESC, id"
    ).fetchall()
    if not rows:
        print("（数据库里没有任何用户）")
        return 0
    print("%-4s %-20s %-16s %-8s %-6s %s" % ("ID", "用户名", "显示名", "角色", "状态", "最近登录"))
    print("-" * 72)
    for r in rows:
        role = "管理员" if int(r["role"] or 0) >= 100 else "员工"
        status = "启用" if int(r["status"] or 0) == 1 else "停用"
        login = fmt_ts(r["last_login_at"]) if r["last_login_at"] else "从未"
        print("%-4d %-20s %-16s %-8s %-6s %s" % (
            int(r["id"]), str(r["username"]), str(r["display_name"] or ""), role, status, login))
    return 0


def reset_password(
    db_path: Any,
    username: str,
    password: Optional[str] = None,
    *,
    generate: bool = False,
    all_sessions: bool = False,
    now: Optional[int] = None,
) -> dict:
    """Reset *username*'s password; return a summary dict (raises ResetError)."""
    target = resolve_path(db_path)
    now_i = int(now) if now else int(time.time())
    username = (username or "").strip()
    if not username:
        raise ResetError("必须提供要重置密码的用户名（--username / 位置参数）。")

    generated: Optional[str] = None
    if generate:
        raw = secrets.token_urlsafe(12)  # 16 chars, well within bcrypt's 72-byte limit
        generated = raw
        password = raw
    if password is None or password == "":
        raise ResetError("未提供新密码。请用 --password、--generate 或交互式输入。")
    try:
        _validate_password(password)
    except ValueError as exc:
        raise ResetError("新密码不符合要求：%s" % exc)

    conn = _open_target(target)
    try:
        row = conn.execute("SELECT * FROM users WHERE username=? COLLATE NOCASE", (username,)).fetchone()
        if row is None:
            raise ResetError("用户不存在：%s（可用 --list 查看全部账号）" % username)
        uid = int(row["id"])
        uname = str(row["username"])
        old_hash = str(row["password_hash"] or "")
        is_admin = int(row["role"] or 0) >= 100
        if not table_exists(conn, "options"):
            raise ResetError("目标数据库缺少 options 表，不是完整的 MyAPI 数据库：%s" % target)

        # Optional global session invalidation: rotate the DB-persisted HMAC secret.
        env_secret = os.environ.get("MYAPI_SECRET_KEY", "").strip()
        rotate_db_secret = bool(all_sessions) and not env_secret
        secret_rotated = False
        if all_sessions and env_secret:
            print("警告：环境变量 MYAPI_SECRET_KEY 已设置，数据库里的 secret 不会生效；"
                  "如需让所有会话失效，请更换 MYAPI_SECRET_KEY 并重启服务。", file=sys.stderr)
        new_hash = _hash_password(password)
        conn.execute("BEGIN IMMEDIATE")
        try:
            if rotate_db_secret:
                new_secret = secrets.token_urlsafe(48)
                conn.execute(
                    "INSERT INTO options(key, value, updated_at) VALUES('system.secret_key', ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                    (new_secret, now_i),
                )
                secret_rotated = True
            conn.execute("UPDATE users SET password_hash=?, updated_at=? WHERE id=?", (new_hash, now_i, uid))
            if table_exists(conn, "audit_logs"):
                conn.execute(
                    "INSERT INTO audit_logs(actor_id, actor_name, action, target_type, target_id, summary, detail, ip, created_at) "
                    "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (None, "CLI reset_password", "password.reset", "employee" if not is_admin else "admin",
                     str(uid), "命令行重置 %s 的密码" % uname,
                     json.dumps({"username": uname, "all_sessions": bool(secret_rotated)}, ensure_ascii=False),
                     "", now_i),
                )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    except sqlite3.Error as exc:
        raise ResetError("写入数据库失败：%s" % exc)
    finally:
        conn.close()

    old_pv = _password_version(old_hash)
    new_pv = _password_version(new_hash)
    return {
        "user_id": uid,
        "username": uname,
        "role": 100 if is_admin else 1,
        "generated_password": generated,
        "sessions_invalidated": old_pv != new_pv,
        "secret_rotated": secret_rotated,
        "updated_at": now_i,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="reset_password.py",
        description="重置 MyAPI 管理员/员工密码，并立即使该账号的旧会话失效（会话绑定密码哈希摘要）。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python scripts/reset_password.py --list\n"
            "  python scripts/reset_password.py root --password 'NewStrongPass!2026'\n"
            "  python scripts/reset_password.py --username user01 --generate\n"
            "  python scripts/reset_password.py root --generate --all-sessions   # 所有用户会话也失效\n\n"
            "说明：\n"
            "  * 新密码 8–128 位，UTF-8 编码后不超过 72 字节（bcrypt 限制）。\n"
            "  * 改密后该账号全部旧登录 Cookie 立即失效；新密码请通过安全渠道交付。\n"
            "  * 员工（role=1）不是管理员，只能用于 API Key 转发；重置其密码不影响 API Key。\n"
            "  * 仅接受 bcrypt 旧哈希的账号；Argon2id 导入账号也应用本脚本重置一次。\n"
        ),
    )
    parser.add_argument("username_pos", nargs="?", default=None, help="要重置密码的用户名（也可用 --username）")
    parser.add_argument("--username", "-u", default=None, help="要重置密码的用户名")
    parser.add_argument("--db", default=None, help="MyAPI 数据库（默认取 MYAPI_DB_PATH / data/myapi.db）")
    parser.add_argument("--password", "-p", default=None, help="新密码（不提供则用 --generate、MYAPI_NEW_PASSWORD 或交互式输入）")
    parser.add_argument("--generate", action="store_true", help="生成随机强密码并在终端打印一次")
    parser.add_argument("--all-sessions", action="store_true", help="同时轮换 session secret，使所有用户的旧会话失效（DB secret 模式）")
    parser.add_argument("--list", action="store_true", help="列出账号（id/用户名/角色/状态/最近登录）后退出")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    configure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    db_path = resolve_path(args.db) if args.db else default_db_path()

    if args.list:
        try:
            conn = _open_target(db_path)
        except ResetError as exc:
            print("错误：%s" % exc, file=sys.stderr)
            return 1
        try:
            print("数据库：%s" % display_path(db_path))
            print("")
            _list_users(conn)
            return 0
        finally:
            conn.close()

    username = args.username or args.username_pos
    if not username:
        parser.error("需要用户名（位置参数或 --username），或使用 --list。")
    password = args.password
    if password is None and not args.generate:
        env_pw = os.environ.get("MYAPI_NEW_PASSWORD", "")
        if env_pw:
            password = env_pw
        elif sys.stdin.isatty():
            try:
                first = getpass.getpass("新密码（至少 8 位，输入不回显）: ")
                second = getpass.getpass("再次输入新密码: ")
            except (EOFError, KeyboardInterrupt):
                print("\n已取消。", file=sys.stderr)
                return 130
            if first != second:
                print("错误：两次输入的密码不一致。", file=sys.stderr)
                return 1
            password = first
        else:
            print("错误：非交互终端未提供密码；请用 --password、--generate 或设置 MYAPI_NEW_PASSWORD。", file=sys.stderr)
            return 1
    try:
        result = reset_password(
            db_path, username, password, generate=bool(args.generate), all_sessions=bool(args.all_sessions)
        )
    except ResetError as exc:
        print("错误：%s" % exc, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n已取消。", file=sys.stderr)
        return 130

    print("密码已重置")
    print("  数据库  : %s" % display_path(db_path))
    print("  账号    : %s（id=%d，%s）" % (result["username"], result["user_id"], "管理员" if result["role"] >= 100 else "员工"))
    if result["generated_password"]:
        print("  新密码  : %s（仅本次显示，请立即妥善保存）" % result["generated_password"])
    elif password is not None and not args.password:
        print("  新密码  : 已按你的输入设置（未回显）")
    else:
        print("  新密码  : 已按提供的值设置（未回显）")
    if result["sessions_invalidated"]:
        print("  会话    : 该账号的全部旧登录会话已失效（password_hash 摘要变化，Cookie 立即不可用）")
    else:
        print("  会话    : 警告：新旧哈希摘要相同，旧会话可能仍然有效", file=sys.stderr)
    if result["secret_rotated"]:
        print("  全局    : session secret 已轮换 —— 所有用户的旧会话均已失效")
    elif args.all_sessions:
        print("  全局    : 未轮换 DB session secret（见上方警告）")
    print("")
    print("后续：")
    print("  * 用新密码重新登录 http://127.0.0.1:3001 ；若仍无法登录，确认账号 status=1、用户名大小写。")
    print("  * 若曾把旧密码写入 .env / initial_admin.txt / 脚本，请同步更新或回收该文件；不要把密码提交到仓库。")
    print("  * 如该账号是 root/管理员，建议同时检查「系统设置 → 账户安全」与规则中心是否有异常变更。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
