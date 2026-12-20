"""Shared, stdlib-only helpers for MyAPI's deployment host "simple upgrade" feature.

This module is imported by both the container backend (FastAPI upload/status
routes) and the deployment host host worker (``scripts/ops/upgrade_worker.py``).  It must
therefore never import FastAPI, the database layer or any third-party package.

Layout (all under ``data_dir``)::

    upgrades/
      incoming/<request_id>.zip     uploaded release archive
      incoming/<request_id>.zip.part (temporary upload)
      request.json                  queued upgrade request (written by backend/CLI)
      status.json                   current/last run status (written by worker)
      history.json                  last 10 terminal runs, oldest -> newest
      worker.json                   worker heartbeat (written every few seconds)
      rollback-request.json         optional queued rollback request
      last-success.json             backup record of the last successful upgrade
      worker.log                    append-only worker log (no secrets)
      processed/                    consumed request copies (audit trail)
    release.json                    installed release metadata (written on success)

The zip validator is intentionally strict: only the runtime allowlist produced
by ``scripts/package_release.py`` is accepted, archives that try to escape the
target directory or smuggle secrets/DBs/env files are rejected, and the
``docker-compose.yml`` image tag must be exactly ``myapi:<new_version>`` so a
rollback can keep using the old image without ever overwriting it.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import secrets
import shutil
import stat
import time
import zipfile
import zlib
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple


class UpgradeError(Exception):
    """A user-presentable upgrade validation/runtime error (Chinese message)."""

    def __init__(self, message: str, code: str = "upgrade_invalid"):
        super().__init__(str(message))
        self.message = str(message)
        self.code = str(code or "upgrade_invalid")


# ---------------------------------------------------------------------------
# Constants / limits
# ---------------------------------------------------------------------------

UPGRADE_DIR_NAME = "upgrades"
INCOMING_DIR_NAME = "incoming"
PROCESSED_DIR_NAME = "processed"
REQUEST_FILENAME = "request.json"
STATUS_FILENAME = "status.json"
HISTORY_FILENAME = "history.json"
WORKER_FILENAME = "worker.json"
ROLLBACK_REQUEST_FILENAME = "rollback-request.json"
LAST_SUCCESS_FILENAME = "last-success.json"
WORKER_LOG_FILENAME = "worker.log"
RELEASE_FILENAME = "release.json"

DEFAULT_MAX_UPLOAD_MB = 30
MAX_UPLOAD_MB_LIMIT = 500
DEFAULT_MAX_UNCOMPRESSED_MB = 100
DEFAULT_MAX_FILES = 500
WORKER_HEARTBEAT_MAX_AGE = 30
HISTORY_LIMIT = 10

TERMINAL_STATES = frozenset(("success", "failed", "rolled_back"))
ACTIVE_STATES = frozenset(
    (
        "queued",
        "running",
        "validating",
        "backing_up",
        "extracting",
        "building",
        "smoke_testing",
        "switching",
        "verifying",
        "rolling_back",
    )
)

# ---- release archive allowlist (kept in sync with scripts/package_release.py) ----
TOP_FILES: Tuple[str, ...] = (
    ".dockerignore",
    ".env.example",
    "Dockerfile",
    "README.md",
    "docker-compose.yml",
    "release.json",
    "requirements.txt",
    "run.py",
)
ALLOWED_DIRS: Tuple[str, ...] = ("myapi", "scripts", "docs")
ALLOWED_SCRIPTS: Tuple[str, ...] = (
    "import_legacy.py",
    "reset_password.py",
    "backup.py",
    "_common.py",
)
REQUIRED_FILES: Tuple[str, ...] = (
    "myapi/__init__.py",
    "myapi/app.py",
    "run.py",
    "Dockerfile",
    "docker-compose.yml",
    "requirements.txt",
)
UPDATE_KEYS: Tuple[str, ...] = (
    "request_id",
    "filename",
    "size",
    "sha256",
    "version",
    "uploaded_at",
    "requested_by",
)

# ---- denylist (defence in depth; applied to every member path) ----
FORBIDDEN_SEGMENTS = {
    "demo", "data", "backups", ".tmp", ".venv", "venv", "env", "tests",
    "__pycache__", ".pytest_cache", ".benchmarks", ".git", ".github",
    ".mypy_cache", ".ruff_cache", "node_modules", "dist", "test-results",
    "playwright-report", "htmlcov", ".idea", ".vscode",
}
FORBIDDEN_SUFFIXES = (
    ".db", ".db-wal", ".db-shm", ".db-journal", ".sqlite", ".sqlite3",
    ".pyc", ".pyo", ".pyd", ".log", ".pem", ".key", ".p12", ".pfx", ".crt",
    ".bak", ".backup", ".dump", ".tar", ".gz", ".zip", ".tgz",
)
FORBIDDEN_BASENAMES = {
    ".env", ".env.local", ".env.production", ".env.development", ".env.prod",
    ".DS_Store", "Thumbs.db", "id_rsa", "id_ed25519", "id_ecdsa",
    "initial_admin.txt",
}

# ---- secret-like content signatures (labels only; never echo the value) ----
SECRET_PATTERNS: Tuple[Tuple[str, "re.Pattern[str]"], ...] = (
    ("PEM private key", re.compile(r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----")),
    ("bcrypt password hash", re.compile(r"\$2[aby]\$\d{2}\$[./A-Za-z0-9]{53}")),
    ("API key-like sk- token", re.compile(r"\bsk-[A-Za-z0-9_-]{40,}\b")),
    (
        "non-empty MYAPI_SECRET_KEY",
        # Same scope as scripts/package_release.py: a real assignment line, not
        # prose/docs that merely mention a test variable inline.
        re.compile(r"^[ \t]*MYAPI_SECRET_KEY[ \t]*=[ \t]*[\"']?[A-Za-z0-9_\-]{24,}[\"']?[ \t]*$", re.MULTILINE),
    ),
)
BINARY_SUFFIXES = (
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".woff", ".woff2", ".pdf",
)
SPECIAL_SCAN_FILES = ("myapi/__init__.py", "docker-compose.yml", "release.json")
_SCAN_CHUNK = 256 * 1024
_SCAN_OVERLAP = 1024
_SCAN_LINE_MAX = 512 * 1024
_MAX_SPECIAL_FILE_BYTES = 4 * 1024 * 1024


def _scan_text_line(line_text: str, found_labels: List[str]) -> None:
    """Run secret signatures over one complete line (keeps ^/$ line semantics)."""
    for label, pattern in SECRET_PATTERNS:
        if label not in found_labels and pattern.search(line_text):
            found_labels.append(label)


def _scan_long_partial_line(partial_text: str, found_labels: List[str]) -> None:
    """Scan an oversized single line without letting ^/$ produce false hits."""
    for label, pattern in SECRET_PATTERNS:
        if label in found_labels:
            continue
        if label == "non-empty MYAPI_SECRET_KEY":
            if re.match(r"^[ \t]*MYAPI_SECRET_KEY[ \t]*=[ \t]*[\"']?[A-Za-z0-9_\-]{24,}", partial_text):
                found_labels.append(label)
        elif pattern.search(partial_text):
            found_labels.append(label)

SEMVER_RE = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)
VERSION_SOURCE_RE = re.compile(r"^__version__\s*=\s*['\"]([^'\"]+)['\"]", re.MULTILINE)
REQUEST_ID_RE = re.compile(r"^(up|rb)_\d{8}_\d{6}_[a-z0-9]{6}$")


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

def _data_path(data_dir: Any) -> Path:
    return Path(data_dir)


def upgrade_dir(data_dir: Any) -> Path:
    return _data_path(data_dir) / UPGRADE_DIR_NAME


def incoming_dir(data_dir: Any) -> Path:
    return upgrade_dir(data_dir) / INCOMING_DIR_NAME


def processed_dir(data_dir: Any) -> Path:
    return upgrade_dir(data_dir) / PROCESSED_DIR_NAME


def request_path(data_dir: Any) -> Path:
    return upgrade_dir(data_dir) / REQUEST_FILENAME


def status_path(data_dir: Any) -> Path:
    return upgrade_dir(data_dir) / STATUS_FILENAME


def history_path(data_dir: Any) -> Path:
    return upgrade_dir(data_dir) / HISTORY_FILENAME


def worker_path(data_dir: Any) -> Path:
    return upgrade_dir(data_dir) / WORKER_FILENAME


def rollback_request_path(data_dir: Any) -> Path:
    return upgrade_dir(data_dir) / ROLLBACK_REQUEST_FILENAME


def last_success_path(data_dir: Any) -> Path:
    return upgrade_dir(data_dir) / LAST_SUCCESS_FILENAME


def worker_log_path(data_dir: Any) -> Path:
    return upgrade_dir(data_dir) / WORKER_LOG_FILENAME


def release_path(data_dir: Any) -> Path:
    return _data_path(data_dir) / RELEASE_FILENAME


# ---------------------------------------------------------------------------
# Limits
# ---------------------------------------------------------------------------

def max_upload_mb(override: Any = None) -> int:
    """Max release upload size in MB (``MYAPI_UPGRADE_MAX_MB``, default 30)."""
    value: Optional[int] = None
    if override is not None and not isinstance(override, bool):
        try:
            value = int(override)
        except (TypeError, ValueError):
            value = None
    if value is None:
        raw = os.environ.get("MYAPI_UPGRADE_MAX_MB", "").strip()
        if raw:
            try:
                value = int(raw)
            except ValueError:
                value = None
    if value is None:
        value = DEFAULT_MAX_UPLOAD_MB
    return max(1, min(MAX_UPLOAD_MB_LIMIT, int(value)))


def max_upload_bytes(override_mb: Any = None) -> int:
    return max_upload_mb(override_mb) * 1024 * 1024


def upgrade_limits(override_mb: Any = None) -> Dict[str, Any]:
    mb = max_upload_mb(override_mb)
    return {
        "max_upload_mb": mb,
        "max_upload_bytes": mb * 1024 * 1024,
        "max_uncompressed_mb": DEFAULT_MAX_UNCOMPRESSED_MB,
        "max_files": DEFAULT_MAX_FILES,
    }


# ---------------------------------------------------------------------------
# Atomic JSON / hashing helpers
# ---------------------------------------------------------------------------

def atomic_write_json(path: Any, data: Any, mode: int = 0o644) -> None:
    """Write JSON atomically with ``tmp + fsync + os.replace`` (0644 default)."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    tmp = target.with_name(".%s.%d.%s.tmp" % (target.name, os.getpid(), secrets.token_hex(4)))
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        os.replace(str(tmp), str(target))
        try:
            os.chmod(str(target), mode)
        except OSError:
            pass
    except Exception:
        try:
            if tmp.exists():
                os.unlink(str(tmp))
        except OSError:
            pass
        raise


def read_json(path: Any, default: Any = None) -> Any:
    """Read JSON tolerantly: missing/corrupt files return *default*."""
    try:
        with open(str(path), "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError, TypeError):
        return default


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Any, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with open(str(path), "rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# Request IDs / timestamps
# ---------------------------------------------------------------------------

def new_request_id(prefix: str = "up", now: Optional[datetime] = None) -> str:
    """``up_YYYYmmdd_HHMMSS_<rand6>`` (``rb_`` prefix for rollback requests)."""
    if prefix not in ("up", "rb"):
        raise UpgradeError("request id 前缀无效：%s" % prefix, "upgrade_bad_request")
    stamp = (now or datetime.now()).strftime("%Y%m%d_%H%M%S")
    alphabet = "abcdefghijklmnopqrstuvwxyz0123456789"
    rand = "".join(secrets.choice(alphabet) for _ in range(6))
    return "%s_%s_%s" % (prefix, stamp, rand)


def is_valid_request_id(value: Any) -> bool:
    return isinstance(value, str) and bool(REQUEST_ID_RE.match(value))


# ---------------------------------------------------------------------------
# Semver helpers
# ---------------------------------------------------------------------------

def parse_semver(version: Any) -> Tuple[int, int, int, Tuple[Any, ...]]:
    """Parse ``X.Y.Z[-pre][+build]``; raises UpgradeError on invalid input."""
    text = str(version).strip() if version is not None else ""
    match = SEMVER_RE.match(text)
    if not match:
        raise UpgradeError(
            "版本号格式无效：%s（需要 x.y.z 形式的 semver，例如 1.1.0）" % (text or "（空）")
        )
    pre_raw = match.group(4)
    pre: Tuple[Any, ...] = ()
    if pre_raw:
        pre = tuple(int(p) if p.isdigit() else p for p in pre_raw.split("."))
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)), pre)


def _compare_prerelease(left: Tuple[Any, ...], right: Tuple[Any, ...]) -> int:
    if left == right:
        return 0
    if not left:
        return 1  # a release outranks any prerelease
    if not right:
        return -1
    for a, b in zip(left, right):
        if a == b:
            continue
        a_num, b_num = isinstance(a, int), isinstance(b, int)
        if a_num and b_num:
            return -1 if a < b else 1
        if a_num != b_num:
            return -1 if a_num else 1  # numeric identifiers sort before alphanumeric
        return -1 if str(a) < str(b) else 1
    if len(left) == len(right):
        return 0
    return -1 if len(left) < len(right) else 1


def compare_versions(left: Any, right: Any) -> int:
    """Return -1 / 0 / 1 comparing two semver strings (build metadata ignored)."""
    a = parse_semver(left)
    b = parse_semver(right)
    if a[:3] != b[:3]:
        return -1 if a[:3] < b[:3] else 1
    return _compare_prerelease(a[3], b[3])


def is_newer_version(new_version: Any, current_version: Any) -> bool:
    return compare_versions(new_version, current_version) > 0


def validate_upgrade_version(new_version: Any, current_version: Any) -> None:
    """Strict upgrade only: same version and downgrade are rejected clearly."""
    new_text = str(new_version).strip() if new_version is not None else ""
    cur_text = str(current_version).strip() if current_version is not None else ""
    parse_semver(new_text)
    parse_semver(cur_text)
    try:
        cmp_result = compare_versions(new_text, cur_text)
    except UpgradeError:
        raise
    if cmp_result == 0:
        raise UpgradeError(
            "新版本 %s 与当前版本相同，仅支持升级到更高版本（同版本重装请手工执行）" % new_text
        )
    if cmp_result < 0:
        raise UpgradeError(
            "新版本 %s 低于当前版本 %s，不支持降级（如需回退请使用回滚功能）" % (new_text, cur_text)
        )


def extract_version_from_source(source: str) -> Optional[str]:
    match = VERSION_SOURCE_RE.search(source or "")
    return match.group(1).strip() if match else None


# ---------------------------------------------------------------------------
# Zip validation
# ---------------------------------------------------------------------------

def _short(value: Any, limit: int = 120) -> str:
    text = str(value)
    return text if len(text) <= limit else text[:limit] + "…"


def _path_problem(rel: str, is_dir: bool) -> Optional[str]:
    if not rel:
        return "空路径"
    if "\x00" in rel:
        return "包含 NUL 字符"
    if "\\" in rel:
        return "包含反斜杠"
    if rel.startswith("/"):
        return "绝对路径"
    if re.match(r"^[A-Za-z]:", rel):
        return "带盘符的路径"
    parts = rel.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            return "非规范路径片段"
        low = part.lower()
        if part in FORBIDDEN_SEGMENTS or low in FORBIDDEN_SEGMENTS:
            return "禁止的目录/片段 %s" % part
        if low in FORBIDDEN_BASENAMES:
            return "禁止的文件名 %s" % part
        if part == ".env" or part.startswith(".env."):
            if not (part == ".env.example" and rel == ".env.example" and not is_dir):
                return "环境/密钥文件 %s" % part
        if low.endswith(FORBIDDEN_SUFFIXES):
            return "禁止的扩展名 %s" % part
    return None


def _allowed_rel(rel: str) -> bool:
    if rel in TOP_FILES:
        return True
    parts = rel.split("/")
    top = parts[0]
    if top == "myapi" and len(parts) >= 2:
        return True
    if top == "docs" and len(parts) >= 2:
        return True
    if top == "scripts":
        if len(parts) == 2 and parts[1] in ALLOWED_SCRIPTS:
            return True
        if len(parts) == 3 and parts[1] == "ops":
            return True
    return False


def _allowed_dir(rel: str) -> bool:
    if rel in ALLOWED_DIRS:
        return True
    if rel == "scripts/ops":
        return True
    return rel.startswith("myapi/") or rel.startswith("docs/") or rel.startswith("scripts/ops/")


def _compose_images(text: str) -> List[str]:
    """Extract ``image:`` values from a compose file (tiny YAML-subset parser)."""
    images: List[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = re.match(r"^image\s*:\s*(.+)$", line)
        if not match:
            continue
        value = match.group(1).strip()
        if value[:1] in ("'", '"'):
            quote = value[0]
            end = value.find(quote, 1)
            value = value[1:end] if end > 0 else value.strip(quote)
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
        images.append(value)
    return images


def _validate_zip_file(
    zf: zipfile.ZipFile,
    *,
    size: int,
    sha256: str,
    filename: str,
    current_version: Optional[str],
    max_bytes: int,
    max_uncompressed: int,
    max_files: int,
) -> Dict[str, Any]:
    if size <= 0:
        raise UpgradeError("发布包为空")
    if size > max_bytes:
        raise UpgradeError(
            "发布包大小 %.2f MB 超过上限 %d MB" % (size / (1024.0 * 1024.0), max_bytes // (1024 * 1024))
        )
    if max_files < 1 or max_uncompressed < 1:
        raise UpgradeError("升级包限制配置无效")

    try:
        infos = zf.infolist()
    except (zipfile.BadZipFile, ValueError) as exc:
        raise UpgradeError("不是有效的 zip 文件：%s" % exc)

    files_seen: Dict[str, zipfile.ZipInfo] = {}
    dirs_seen = set()
    file_count = 0
    total_declared = 0
    for info in infos:
        name = info.filename
        if not isinstance(name, str) or not name:
            raise UpgradeError("升级包包含空文件名")
        if "\x00" in name or "\\" in name:
            raise UpgradeError("升级包成员路径非法：%s" % _short(name))
        is_dir = bool(info.is_dir()) or name.endswith("/")
        rel = name[:-1] if name.endswith("/") else name
        problem = _path_problem(rel, is_dir)
        if problem is not None:
            raise UpgradeError("升级包包含不允许的成员（%s）：%s" % (problem, _short(rel)))
        if info.flag_bits & 0x1:
            raise UpgradeError("升级包包含加密文件，拒绝处理：%s" % _short(rel))
        mode = (info.external_attr >> 16) & 0xFFFF
        file_type = stat.S_IFMT(mode)
        if file_type == stat.S_IFLNK:
            raise UpgradeError("升级包包含符号链接，拒绝处理：%s" % _short(rel))
        if is_dir:
            if not _allowed_dir(rel):
                raise UpgradeError("升级包包含不允许的目录：%s" % _short(rel))
            if file_type not in (0, stat.S_IFDIR):
                raise UpgradeError("升级包包含特殊文件，拒绝处理：%s" % _short(rel))
            if rel in dirs_seen or rel in files_seen:
                raise UpgradeError("升级包包含重复路径：%s" % _short(rel))
            dirs_seen.add(rel)
            continue
        if not _allowed_rel(rel):
            raise UpgradeError("升级包包含不在发布 allowlist 内的路径：%s" % _short(rel))
        if rel in files_seen or rel in dirs_seen:
            raise UpgradeError("升级包包含重复路径：%s" % _short(rel))
        if file_type not in (0, stat.S_IFREG):
            raise UpgradeError("升级包包含特殊文件，拒绝处理：%s" % _short(rel))
        if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise UpgradeError("升级包使用了不支持的压缩方式：%s" % _short(rel))
        if info.file_size < 0:
            raise UpgradeError("升级包成员大小无效：%s" % _short(rel))
        file_count += 1
        if file_count > max_files:
            raise UpgradeError("升级包文件数超过上限（最多 %d 个）" % max_files)
        total_declared += int(info.file_size)
        if total_declared > max_uncompressed:
            raise UpgradeError(
                "升级包解压后总大小超过上限（%d MB）" % max(1, max_uncompressed // (1024 * 1024))
            )
        files_seen[rel] = info

    if not files_seen:
        raise UpgradeError("升级包为空（没有任何文件）")
    missing = [name for name in REQUIRED_FILES if name not in files_seen]
    if missing:
        raise UpgradeError("升级包缺少必要文件：%s" % "、".join(missing))

    special: Dict[str, bytes] = {}
    actual_total = 0
    for rel in sorted(files_seen):
        info = files_seen[rel]
        lower = rel.lower()
        skip_scan = lower.endswith(BINARY_SUFFIXES)
        want_bytes = rel in SPECIAL_SCAN_FILES
        buf = bytearray() if want_bytes else None
        found_labels: List[str] = []
        binary = skip_scan
        first_chunk = True
        line_buf = bytearray()
        line_truncated = False
        try:
            with zf.open(info, "r") as fh:
                while True:
                    chunk = fh.read(_SCAN_CHUNK)
                    if not chunk:
                        break
                    actual_total += len(chunk)
                    if actual_total > max_uncompressed:
                        raise UpgradeError(
                            "升级包解压后实际大小超过上限（%d MB）"
                            % max(1, max_uncompressed // (1024 * 1024))
                        )
                    if buf is not None:
                        buf.extend(chunk)
                        if len(buf) > _MAX_SPECIAL_FILE_BYTES:
                            raise UpgradeError("升级包关键文件过大：%s" % _short(rel))
                    if first_chunk:
                        first_chunk = False
                        if b"\x00" in chunk[:8192]:
                            binary = True
                    if not binary:
                        # Scan complete lines so ^/$ anchored signatures (the
                        # MYAPI_SECRET_KEY assignment check) keep line semantics.
                        line_buf.extend(chunk)
                        while True:
                            newline = line_buf.find(b"\n")
                            if newline < 0:
                                break
                            raw_line = bytes(line_buf[:newline])
                            del line_buf[: newline + 1]
                            if not line_truncated:
                                _scan_text_line(raw_line.decode("utf-8", "ignore").rstrip("\r"), found_labels)
                            line_truncated = False
                        if len(line_buf) > _SCAN_LINE_MAX:
                            _scan_long_partial_line(
                                bytes(line_buf).decode("utf-8", "ignore"), found_labels
                            )
                            line_buf = bytearray(line_buf[-_SCAN_OVERLAP:])
                            line_truncated = True
                if not binary and line_buf and not line_truncated:
                    _scan_text_line(
                        bytes(line_buf).decode("utf-8", "ignore").rstrip("\r"), found_labels
                    )
        except UpgradeError:
            raise
        except (zipfile.BadZipFile, RuntimeError, NotImplementedError, EOFError, OSError, zlib.error, ValueError) as exc:
            raise UpgradeError("读取升级包成员失败（%s）：%s" % (_short(rel), exc))
        if found_labels:
            raise UpgradeError(
                "升级包疑似包含敏感信息：%s（%s），已拒绝" % (_short(rel), "、".join(found_labels))
            )
        if buf is not None:
            special[rel] = bytes(buf)

    init_text = special.get("myapi/__init__.py", b"").decode("utf-8", "replace")
    version = extract_version_from_source(init_text)
    if not version:
        raise UpgradeError("无法从 myapi/__init__.py 读取 __version__")
    parse_semver(version)

    compose_text = special.get("docker-compose.yml", b"").decode("utf-8", "replace")
    images = _compose_images(compose_text)
    expected_image = "myapi:%s" % version
    if not images:
        raise UpgradeError("docker-compose.yml 缺少 image: %s" % expected_image)
    for image in images:
        if image != expected_image:
            raise UpgradeError(
                "docker-compose.yml 的 image 必须为 %s（实际：%s）" % (expected_image, _short(image, 80))
            )

    if "release.json" in special:
        try:
            meta = json.loads(special["release.json"].decode("utf-8", "replace") or "{}")
        except ValueError as exc:
            raise UpgradeError("release.json 不是有效的 JSON：%s" % exc)
        if not isinstance(meta, dict):
            raise UpgradeError("release.json 必须是 JSON 对象")
        if meta.get("version") is not None and str(meta.get("version")) != version:
            raise UpgradeError(
                "release.json 的 version（%s）与 myapi/__init__.py（%s）不一致"
                % (_short(meta.get("version"), 40), version)
            )

    if current_version is not None and str(current_version).strip() != "":
        validate_upgrade_version(version, current_version)

    return {
        "ok": True,
        "version": version,
        "previous_version": str(current_version) if current_version is not None else None,
        "image": expected_image,
        "compose_image": expected_image,
        "sha256": sha256,
        "size": int(size),
        "filename": filename,
        "files": file_count,
        "uncompressed_size": actual_total,
        "members": sorted(files_seen),
        "validated_at": int(time.time()),
    }


def _zip_limits(
    max_bytes: Optional[int],
    max_uncompressed_bytes: Optional[int],
    max_files: Optional[int],
) -> Tuple[int, int, int]:
    max_b = int(max_bytes) if max_bytes is not None else max_upload_bytes()
    max_u = (
        int(max_uncompressed_bytes)
        if max_uncompressed_bytes is not None
        else DEFAULT_MAX_UNCOMPRESSED_MB * 1024 * 1024
    )
    max_f = int(max_files) if max_files is not None else DEFAULT_MAX_FILES
    return max_b, max_u, max_f


def validate_release_zip(
    zip_path: Any,
    current_version: Optional[str] = None,
    *,
    filename: Optional[str] = None,
    max_bytes: Optional[int] = None,
    max_uncompressed_bytes: Optional[int] = None,
    max_files: Optional[int] = None,
) -> Dict[str, Any]:
    """Validate a release zip on disk against the strict allowlist.

    Raises :class:`UpgradeError` with a Chinese message on any problem.  When
    *current_version* is given, the archive version must be strictly higher.
    """
    path = Path(zip_path)
    if not path.is_file():
        raise UpgradeError("发布包不存在：%s" % path)
    try:
        size = int(path.stat().st_size)
    except OSError as exc:
        raise UpgradeError("无法读取发布包：%s" % exc)
    max_b, max_u, max_f = _zip_limits(max_bytes, max_uncompressed_bytes, max_files)
    if size <= 0:
        raise UpgradeError("发布包为空")
    if size > max_b:
        raise UpgradeError(
            "发布包大小 %.2f MB 超过上限 %d MB" % (size / (1024.0 * 1024.0), max_b // (1024 * 1024))
        )
    try:
        sha = sha256_file(path)
    except OSError as exc:
        raise UpgradeError("读取发布包失败：%s" % exc)
    try:
        with zipfile.ZipFile(str(path), "r") as zf:
            return _validate_zip_file(
                zf,
                size=size,
                sha256=sha,
                filename=filename or path.name,
                current_version=current_version,
                max_bytes=max_b,
                max_uncompressed=max_u,
                max_files=max_f,
            )
    except UpgradeError:
        raise
    except (zipfile.BadZipFile, zipfile.LargeZipFile) as exc:
        raise UpgradeError("不是有效的 zip 文件：%s" % exc)
    except (OSError, ValueError, RuntimeError) as exc:
        raise UpgradeError("读取升级包失败：%s" % exc)


def validate_release_bytes(
    data: bytes,
    current_version: Optional[str] = None,
    *,
    filename: str = "myapi-upgrade.zip",
    max_bytes: Optional[int] = None,
    max_uncompressed_bytes: Optional[int] = None,
    max_files: Optional[int] = None,
) -> Dict[str, Any]:
    """In-memory variant of :func:`validate_release_zip` (for tests/tools)."""
    if not isinstance(data, (bytes, bytearray)):
        raise UpgradeError("发布包数据必须是 bytes")
    raw = bytes(data)
    max_b, max_u, max_f = _zip_limits(max_bytes, max_uncompressed_bytes, max_files)
    if not raw:
        raise UpgradeError("发布包为空")
    if len(raw) > max_b:
        raise UpgradeError(
            "发布包大小 %.2f MB 超过上限 %d MB" % (len(raw) / (1024.0 * 1024.0), max_b // (1024 * 1024))
        )
    try:
        with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
            return _validate_zip_file(
                zf,
                size=len(raw),
                sha256=sha256_bytes(raw),
                filename=filename,
                current_version=current_version,
                max_bytes=max_b,
                max_uncompressed=max_u,
                max_files=max_f,
            )
    except UpgradeError:
        raise
    except (zipfile.BadZipFile, zipfile.LargeZipFile) as exc:
        raise UpgradeError("不是有效的 zip 文件：%s" % exc)
    except (OSError, ValueError, RuntimeError) as exc:
        raise UpgradeError("读取升级包失败：%s" % exc)


def extract_release_zip(
    zip_path: Any,
    dest_dir: Any,
    *,
    max_bytes: Optional[int] = None,
    max_uncompressed_bytes: Optional[int] = None,
    max_files: Optional[int] = None,
) -> Dict[str, Any]:
    """Safely extract a validated release zip into *dest_dir*.

    Re-validates the archive (structure, allowlist, secrets, size/count) before
    writing anything and enforces the real decompressed byte budget while
    extracting.  Only regular files are written; symlink/special entries are
    rejected by the validator.
    """
    info = validate_release_zip(
        zip_path,
        None,
        max_bytes=max_bytes,
        max_uncompressed_bytes=max_uncompressed_bytes,
        max_files=max_files,
    )
    max_b, max_u, max_f = _zip_limits(max_bytes, max_uncompressed_bytes, max_files)
    dest = Path(dest_dir)
    try:
        if dest.exists():
            if not dest.is_dir():
                raise UpgradeError("解压目标不是目录：%s" % dest)
            if any(dest.iterdir()):
                raise UpgradeError("解压目标目录已存在且非空：%s" % dest)
        else:
            dest.mkdir(parents=True, exist_ok=True)
    except UpgradeError:
        raise
    except OSError as exc:
        raise UpgradeError("无法创建解压目录：%s" % exc)
    root = dest.resolve()
    total = 0
    written = 0
    try:
        with zipfile.ZipFile(str(zip_path), "r") as zf:
            for member in zf.infolist():
                name = member.filename
                if member.is_dir() or name.endswith("/"):
                    continue
                rel = name[:-1] if name.endswith("/") else name
                if _path_problem(rel, False) is not None or not _allowed_rel(rel):
                    raise UpgradeError("升级包成员路径非法：%s" % _short(rel))
                target = (dest / rel).resolve()
                try:
                    target.relative_to(root)
                except ValueError:
                    raise UpgradeError("升级包成员路径越界：%s" % _short(rel))
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(member, "r") as src, open(str(target), "wb") as out:
                    while True:
                        chunk = src.read(_SCAN_CHUNK)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > max_u:
                            raise UpgradeError(
                                "升级包解压后实际大小超过上限（%d MB）" % (max_u // (1024 * 1024))
                            )
                        out.write(chunk)
                written += 1
                mode = 0o644
                if rel == "scripts/ops/upgrade_worker.py" or (
                    rel.startswith("scripts/ops/") and rel.endswith(".sh")
                ):
                    mode = 0o755
                try:
                    os.chmod(str(target), mode)
                except OSError:
                    pass
    except UpgradeError:
        raise
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError, EOFError, OSError, zlib.error, ValueError) as exc:
        raise UpgradeError("解压升级包失败：%s" % exc)
    result = dict(info)
    result.update({"dest": str(dest), "extracted_files": written, "extracted_bytes": total})
    return result


# ---------------------------------------------------------------------------
# State readers (shared by API + worker)
# ---------------------------------------------------------------------------

def normalize_request(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    request_id = raw.get("request_id") or raw.get("id") or ""
    try:
        size = int(raw.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    result: Dict[str, Any] = {
        "request_id": str(request_id),
        "filename": str(raw.get("filename") or ""),
        "size": size,
        "sha256": str(raw.get("sha256") or ""),
        "version": str(raw.get("version") or ""),
        "uploaded_at": raw.get("uploaded_at"),
        "requested_by": str(raw.get("requested_by") or ""),
    }
    if raw.get("from_version") is not None:
        result["from_version"] = str(raw.get("from_version"))
    return result


_STEP_STATUS_MAP = {
    "success": "ok",
    "done": "ok",
    "ok": "ok",
    "running": "running",
    "pending": "skipped",
    "skipped": "skipped",
    "failed": "failed",
    "error": "failed",
    "warning": "warning",
    "warn": "warning",
}


def normalize_step(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    status = str(raw.get("status") or "").strip().lower()
    return {
        "name": str(raw.get("name") or ""),
        "status": _STEP_STATUS_MAP.get(status, status or "running"),
        "detail": str(raw.get("detail") or ""),
        "at": raw.get("at"),
    }


def normalize_steps(raw: Any) -> List[Dict[str, Any]]:
    steps: List[Dict[str, Any]] = []
    if isinstance(raw, list):
        for item in raw:
            step = normalize_step(item)
            if step is not None:
                steps.append(step)
    return steps


def normalize_backup(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    keys = (
        "db", "app", "dir", "log", "boot_guard", "host_backup", "smoke_dir",
        "old_image", "old_image_ref", "old_compose_image", "release_before",
        "release_existed",
    )
    result = {key: raw.get(key) for key in keys if raw.get(key) not in (None, "")}
    return result or None


def normalize_last(raw: Any) -> Optional[Dict[str, Any]]:
    """Normalize status.json (or a history entry) into the API ``last`` shape."""
    if not isinstance(raw, dict):
        return None
    state = str(raw.get("state") or "").strip() or "failed"
    started = raw.get("started_at")
    updated = raw.get("updated_at")
    if updated is None:
        updated = raw.get("finished_at") if raw.get("finished_at") is not None else started
    return {
        "request_id": str(raw.get("request_id") or ""),
        "state": state,
        "from_version": str(raw.get("from_version") or ""),
        "to_version": str(raw.get("to_version") or ""),
        "message": str(raw.get("message") or ""),
        "filename": str(raw.get("filename") or ""),
        "started_at": started,
        "updated_at": updated,
        "finished_at": raw.get("finished_at"),
        "steps": normalize_steps(raw.get("steps")),
        "backup": normalize_backup(raw.get("backup")),
        "log_path": raw.get("log_path") or raw.get("log") or "",
        "rolled_back": bool(raw.get("rolled_back")),
        "rollback_available": bool(raw.get("rollback_available")),
    }


def normalize_history_entry(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    return {
        "request_id": str(raw.get("request_id") or ""),
        "state": str(raw.get("state") or ""),
        "from_version": str(raw.get("from_version") or ""),
        "to_version": str(raw.get("to_version") or ""),
        "message": str(raw.get("message") or ""),
        "filename": str(raw.get("filename") or ""),
        "started_at": raw.get("started_at"),
        "finished_at": raw.get("finished_at"),
        "rolled_back": bool(raw.get("rolled_back")),
        "backup": normalize_backup(raw.get("backup")),
        "log_path": raw.get("log_path") or "",
    }


def read_history(data_dir: Any) -> List[Dict[str, Any]]:
    """Return history entries oldest -> newest (tolerates list or {"entries": []})."""
    raw = read_json(history_path(data_dir), [])
    if isinstance(raw, dict):
        raw = raw.get("entries") or raw.get("history") or []
    if not isinstance(raw, list):
        return []
    entries: List[Dict[str, Any]] = []
    for item in raw:
        entry = normalize_history_entry(item)
        if entry is not None:
            entries.append(entry)
    return entries[-HISTORY_LIMIT:]


def is_terminal_state(state: Any) -> bool:
    return str(state or "") in TERMINAL_STATES


def is_active_state(state: Any) -> bool:
    state_text = str(state or "")
    return bool(state_text) and state_text not in TERMINAL_STATES


def upgrade_busy(state: Dict[str, Any]) -> bool:
    """True when a new upload / rollback must be rejected as busy."""
    if not isinstance(state, dict):
        return False
    if state.get("pending") is not None:
        return True
    if state.get("rollback_pending"):
        return True
    last = state.get("last") or {}
    return is_active_state(last.get("state"))


def read_upgrade_state(
    data_dir: Any,
    current_version: Optional[str] = None,
    now: Optional[float] = None,
    *,
    max_upload_mb_override: Any = None,
) -> Dict[str, Any]:
    """Build the full state returned by ``GET /api/admin/upgrade``.

    ``supported`` only depends on a fresh heartbeat in ``data_dir/upgrades``,
    never on a hard-coded deployment host path.
    """
    now_i = int(now if now is not None else time.time())
    data_path = _data_path(data_dir)

    worker_raw = read_json(worker_path(data_path), None)
    worker: Dict[str, Any] = {
        "last_seen_at": None,
        "available": False,
        "heartbeat_age_seconds": None,
    }
    if isinstance(worker_raw, dict):
        raw_seen = worker_raw.get("last_seen_at")
        try:
            seen = int(float(raw_seen)) if raw_seen is not None else None
        except (TypeError, ValueError):
            seen = None
        if seen is not None:
            age = now_i - seen
            available = -5 <= age <= WORKER_HEARTBEAT_MAX_AGE
            worker = {
                "last_seen_at": seen,
                "available": bool(available),
                "heartbeat_age_seconds": int(age),
            }

    pending_raw = read_json(request_path(data_path), None)
    pending = normalize_request(pending_raw) if isinstance(pending_raw, dict) else None
    if pending is not None and not pending.get("request_id"):
        pending = None
    rollback_raw = read_json(rollback_request_path(data_path), None)
    rollback_pending = bool(isinstance(rollback_raw, dict) and rollback_raw.get("request_id"))

    history_chronological = read_history(data_path)
    history = list(reversed(history_chronological[-HISTORY_LIMIT:]))

    last: Optional[Dict[str, Any]] = None
    status_raw = read_json(status_path(data_path), None)
    if isinstance(status_raw, dict) and status_raw.get("state"):
        last = normalize_last(status_raw)
    elif history:
        last = normalize_last(history[0])
    if last is None:
        last = None

    release_raw = read_json(release_path(data_path), None)
    release = release_raw if isinstance(release_raw, dict) else None
    current_build: Optional[str] = None
    if release is not None:
        release_sha = str(release.get("sha256") or "").strip()
        if release_sha:
            current_build = release_sha[:12]

    last_success = read_json(last_success_path(data_path), None)
    rollback_available = bool(
        isinstance(last_success, dict)
        and last is not None
        and last.get("state") == "success"
        and last_success.get("request_id") == last.get("request_id")
    )
    if last is not None:
        last["rollback_available"] = rollback_available

    return {
        "ok": True,
        "current_version": str(current_version or ""),
        "current_build": current_build,
        "release": release,
        "supported": bool(worker["available"]),
        "worker": worker,
        "limits": upgrade_limits(max_upload_mb_override),
        "pending": pending,
        "last": last,
        "history": history,
        "rollback_available": rollback_available,
        "rollback_pending": rollback_pending,
        "server_time": now_i,
    }


def sanitize_upload_filename(raw: Any) -> str:
    """Return a safe basename for display/storage (never a path); '' if unusable."""
    try:
        from urllib.parse import unquote

        text = unquote(str(raw or ""), errors="replace")
    except Exception:
        text = str(raw or "")
    text = text.replace("\\", "/").split("/")[-1]
    cleaned_chars: List[str] = []
    for ch in text:
        code = ord(ch)
        if code < 32 or code == 127:
            continue
        if ch in '<>:"/\\|?*':
            continue
        cleaned_chars.append(ch)
    cleaned = "".join(cleaned_chars).strip().strip(".")
    cleaned = re.sub(r"\s+", " ", cleaned)
    if len(cleaned) > 120:
        stem, dot, ext = cleaned.rpartition(".")
        if dot and len(ext) <= 10:
            cleaned = stem[: 120 - len(ext) - 1].rstrip(". ") + "." + ext
        else:
            cleaned = cleaned[:120].rstrip(". ")
    return cleaned


__all__ = [
    "UpgradeError",
    "UPGRADE_DIR_NAME", "INCOMING_DIR_NAME", "PROCESSED_DIR_NAME", "REQUEST_FILENAME",
    "STATUS_FILENAME", "HISTORY_FILENAME", "WORKER_FILENAME", "ROLLBACK_REQUEST_FILENAME",
    "LAST_SUCCESS_FILENAME", "WORKER_LOG_FILENAME", "RELEASE_FILENAME",
    "DEFAULT_MAX_UPLOAD_MB", "DEFAULT_MAX_UNCOMPRESSED_MB", "DEFAULT_MAX_FILES",
    "WORKER_HEARTBEAT_MAX_AGE", "HISTORY_LIMIT", "TERMINAL_STATES", "ACTIVE_STATES",
    "TOP_FILES", "ALLOWED_DIRS", "ALLOWED_SCRIPTS", "REQUIRED_FILES", "FORBIDDEN_SEGMENTS",
    "FORBIDDEN_SUFFIXES", "FORBIDDEN_BASENAMES", "SECRET_PATTERNS",
    "upgrade_dir", "incoming_dir", "processed_dir", "request_path", "status_path",
    "history_path", "worker_path", "rollback_request_path", "last_success_path",
    "worker_log_path", "release_path",
    "max_upload_mb", "max_upload_bytes", "upgrade_limits",
    "atomic_write_json", "read_json", "sha256_bytes", "sha256_file",
    "new_request_id", "is_valid_request_id",
    "parse_semver", "compare_versions", "is_newer_version", "validate_upgrade_version",
    "extract_version_from_source",
    "validate_release_zip", "validate_release_bytes", "extract_release_zip",
    "normalize_request", "normalize_step", "normalize_steps", "normalize_backup",
    "normalize_last", "normalize_history_entry", "read_history",
    "is_terminal_state", "is_active_state", "upgrade_busy", "read_upgrade_state",
    "sanitize_upload_filename",
]
