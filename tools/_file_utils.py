"""
_file_utils — 文件读取共享代码。
提供 UTF-8 → GBK fallback 读取，供 safe_edit / file_patch / file_diff 内部使用。
"""

from collections.abc import Sequence
import difflib
import hashlib
import logging
import os
import re
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


SAFE_EDIT_MAX_SIZE = 20 * 1024 * 1024
FILE_DIFF_MAX_SIZE = 50 * 1024 * 1024

# 扩展名黑名单（二进制），供 safe_read 兼容使用
_BINARY_EXTENSIONS = frozenset({
    ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".ico",
    ".mp3", ".mp4", ".avi", ".mov", ".wmv", ".flv", ".mkv",
    ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar",
    ".exe", ".dll", ".so", ".dylib", ".bin", ".dat",
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".db", ".sqlite", ".sqlite3",
})

# 文本文件扩展名白名单（即使内容像二进制也强制按文本）
_TEXT_EXTENSIONS = frozenset({
    ".py", ".js", ".ts", ".jsx", ".tsx", ".java", ".c", ".cpp", ".h", ".hpp",
    ".go", ".rs", ".rb", ".php", ".swift", ".kt", ".scala", ".clj",
    ".html", ".htm", ".css", ".scss", ".less", ".xml", ".json", ".yaml", ".yml",
    ".md", ".txt", ".rst", ".log", ".ini", ".cfg", ".conf", ".sh", ".bash", ".zsh",
    ".sql", ".vim", ".emacs", ".el", ".lisp", ".scm", ".rkt",
    ".nim", ".nims", ".nimble", ".svg",
})


# safe_read 行号前缀（f"{n:>6}│ {line}"）——LLM 连前缀一起复制给编辑工具时的防呆。
# 同时兼容 syntax_check/lint_runner 错误上下文的 "→  87│ code" 格式（可带 → 标记）。
_LINE_NUM_PREFIX_RE = re.compile(r"^[\s→]{0,8}\d{1,6}│ ?")


def strip_line_number_prefixes(text: str) -> tuple[str, bool]:
    """若文本所有非空行都带 safe_read 行号前缀（'  123│ ...'），剥除前缀。

    仅在**所有**非空行都匹配时剥除（避免破坏部分含 '│' 的正常文本）。
    调用方必须先尝试精确匹配，失败后才用本函数兜底——文件中字面包含
    '数字│' 的内容仍能走精确匹配路径。

    Returns:
        (stripped_text, changed)
    """
    if "│" not in text:
        return text, False
    lines = text.split("\n")
    content_lines = [l for l in lines if l.strip()]
    if not content_lines:
        return text, False
    if not all(_LINE_NUM_PREFIX_RE.match(l) for l in content_lines):
        return text, False
    stripped = [
        _LINE_NUM_PREFIX_RE.sub("", l, count=1) if l.strip() else l
        for l in lines
    ]
    return "\n".join(stripped), True


# 文本编码探测相关常量
_PROBE_BYTES = 512  # 文件探针字节数
_TEXT_ENCODINGS = (
    "utf-8-sig",
    "utf-8",
    "gb18030",
    "utf-16",
    "utf-16-le",
    "utf-16-be",
    "utf-32",
    "utf-32-le",
    "utf-32-be",
)
_UTF_BOMS: tuple[tuple[bytes, str], ...] = (
    (b"\xef\xbb\xbf", "utf-8-sig"),
    (b"\xff\xfe\x00\x00", "utf-32-le"),
    (b"\x00\x00\xfe\xff", "utf-32-be"),
    (b"\xff\xfe", "utf-16-le"),
    (b"\xfe\xff", "utf-16-be"),
)


def _has_chardet() -> bool:
    """检查是否安装了 chardet。"""
    try:
        import chardet  # noqa: F401
        return True
    except ImportError:
        return False


def _looks_like_text(s: str) -> bool:
    """文本特征验证：控制字符 <2% 且可打印字符 >=85%。"""
    if not s:
        return True
    total = max(len(s), 1)
    disallowed = sum(1 for c in s if ord(c) < 32 and c not in "\t\n\r")
    printable = sum(1 for c in s if c.isprintable() or c in "\t\n\r")
    return disallowed / total <= 0.02 and printable / total >= 0.85


def _looks_like_utf16_or_32(raw: bytes) -> bool:
    """通过奇偶字节零值比例判断是否可能是 UTF-16/32。

    UTF-16/32 编码 ASCII 字符时隔字节为 \x00；若两侧零值比例都 <80%，
    则大概率不是 UTF-16/32，跳过尝试避免在二进制上浪费时间。
    """
    if len(raw) < 4:
        return False
    odd_bytes = raw[1::2]
    even_bytes = raw[0::2]
    odd_zero_ratio = odd_bytes.count(0) / max(len(odd_bytes), 1)
    even_zero_ratio = even_bytes.count(0) / max(len(even_bytes), 1)
    return odd_zero_ratio >= 0.8 or even_zero_ratio >= 0.8


def detect_encoding(path: str | Path, sample_size: int = _PROBE_BYTES) -> str:
    """确定性文本编码检测。

    策略（按优先级）：
    1. BOM 前置匹配
    2. 排除非 UTF-16/32 的二进制样本（零值分布分析）
    3. 按序尝试 9 种编码，解码成功且通过文本验证即返回
    4. 样本末尾截断重试（变长编码末尾可能被截断）
    5. chardet 统计模型兜底
    6. Latin-1 无损 fallback
    """
    p = Path(path)
    file_size = p.stat().st_size
    read_size = min(sample_size, file_size)
    if read_size == 0:
        return "utf-8"

    with p.open("rb") as f:
        raw = f.read(read_size)

    # 1) BOM 前置匹配
    for bom, enc in _UTF_BOMS:
        if raw.startswith(bom):
            return enc

    # 2) 是否像 UTF-16/32？不像则跳过这些编码尝试
    #    utf-8-sig 已在 BOM 检测中处理，这里不再尝试
    has_null = b"\x00" in raw
    try_utf16_32 = has_null and _looks_like_utf16_or_32(raw)
    encodings_to_try = tuple(
        e for e in _TEXT_ENCODINGS
        if e != "utf-8-sig"
        and (try_utf16_32 or (not e.startswith(("utf-16", "utf-32"))))
    )

    # 3) 按序尝试编码
    for enc in encodings_to_try:
        try:
            decoded = raw.decode(enc)
            if _looks_like_text(decoded):
                return enc
        except UnicodeDecodeError as exc:
            # 4) 末尾截断重试：变长编码样本末尾可能切到多字节中间
            if exc.start >= len(raw) - 4 and exc.start > 0:
                for trim in range(1, min(4, len(raw)) + 1):
                    try:
                        decoded = raw[:-trim].decode(enc)
                        if _looks_like_text(decoded):
                            return enc
                    except UnicodeDecodeError:
                        continue
        except Exception:
            continue

    # 5) chardet 兜底
    if _has_chardet():
        import chardet
        result = chardet.detect(raw)
        if result and result.get("confidence", 0) > 0.7:
            detected = result.get("encoding")
            if detected:
                try:
                    raw.decode(detected)
                    return detected.lower()
                except (UnicodeDecodeError, LookupError):
                    pass

    # 6) Latin-1 无损 fallback
    return "latin-1"


def is_binary_file(path: str | Path, sample_size: int = 8192) -> tuple[bool, str]:
    """检测文件是否为二进制文件，返回 (is_binary, reason)。"""
    p = Path(path)
    ext = p.suffix.lower()

    if ext in _BINARY_EXTENSIONS:
        return True, "extension"
    if ext in _TEXT_EXTENSIONS:
        return False, "text_extension"

    file_size = p.stat().st_size
    if file_size == 0:
        return False, "unknown"

    read_size = min(sample_size, file_size)
    with p.open("rb") as f:
        chunk = f.read(read_size)

    if not chunk:
        return False, "unknown"

    null_ratio = chunk.count(b"\x00") / len(chunk)
    if null_ratio > 0.3:
        return True, "content"

    control_chars = sum(1 for b in chunk if b < 32 and b not in (9, 10, 13))
    control_ratio = control_chars / len(chunk)
    if control_ratio > 0.1:
        return True, "content"

    return False, "unknown"


def _normalize_prefix(prefix: str) -> str:
    norm = str(prefix).replace("\\", "/")
    if len(norm) > 1:
        norm = norm.rstrip("/")
    return norm


def _forbidden_hit(path_str: str, forbidden: str) -> bool:
    """判断已规范化的绝对路径（统一正斜杠）是否位于黑名单条目内。

    黑名单条目可能带反斜杠（Windows 风格），先归一化再按
    "前缀 + /" 匹配，大小写不敏感 —— 供 _check_path_sandbox /
    safe_write / file_remove 共用同一份判定，避免多处实现口径漂移。
    """
    forbidden_norm = _normalize_prefix(forbidden)
    low = path_str.lower()
    forbidden_low = forbidden_norm.lower()
    if not forbidden_low:
        return False
    if forbidden_low == "/":
        return low.startswith("/")
    return low.startswith(forbidden_low + "/") or low == forbidden_low


def validate_custom_workspace(
    raw_ws: Any,
    *,
    forbidden_prefixes: Sequence[str] | None = None,
) -> tuple[str | None, str | None]:
    """校验并规范化 custom_workspace 配置值。

    安全要求：
    - 仅接受 str（或 None/空串表示未启用），拒绝 int/bool 等非字符串被 str() 强转启用；
    - 拒绝包含 .. 目录穿越、非绝对路径（支持 ~ 展开）、文件系统根（/、C:/ 等）；
    - 若目标已存在，必须为目录（拒绝指向普通文件或失效符号链接）；
    - 必须是受保护前缀（_FORBIDDEN_PREFIXES）的**真子目录**，且不能等于或包含
      任何受保护前缀（防止填写 /etc、/usr、C:\\Program Files 或 C:\\Windows 等
      父目录变相放行整棵保护子树）。

    Returns:
        (normalized_root, error_message)
        - 未配置（None / 空串）：(None, None)
        - 合法：(ws_norm, None)
        - 非法：(None, error_message)（同时记 warning 日志）
    """
    if raw_ws is None:
        return None, None
    if not isinstance(raw_ws, str):
        logger.warning(
            "custom_workspace 类型无效（应为字符串，实际为 %s），已忽略",
            type(raw_ws).__name__,
        )
        return None, "custom_workspace 必须是字符串路径"

    ws = raw_ws.strip()
    if not ws:
        return None, None

    if ".." in ws.replace("\\", "/").split("/"):
        logger.warning("custom_workspace 包含 .. 目录穿越，已拒绝: %s", ws)
        return None, "custom_workspace 不能包含 .. 目录穿越"

    try:
        expanded = Path(ws).expanduser()
    except (OSError, RuntimeError, ValueError) as exc:
        logger.warning("custom_workspace 路径无效（%s），已拒绝: %s", exc, ws)
        return None, f"custom_workspace 路径无效: {exc}"

    if not expanded.is_absolute():
        logger.warning("custom_workspace 必须是绝对路径，已拒绝: %s", ws)
        return None, "custom_workspace 必须是绝对路径（支持 ~ 展开）"

    try:
        p = expanded.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        logger.warning("custom_workspace 解析失败（%s），已拒绝: %s", exc, ws)
        return None, f"custom_workspace 解析失败: {exc}"

    if len(p.parts) <= 1:
        logger.warning("custom_workspace 不能指向文件系统根目录，已拒绝: %s", p)
        return None, "custom_workspace 不能指向文件系统根目录"

    if p.is_symlink() and not p.exists():
        logger.warning("custom_workspace 指向失效符号链接，已拒绝: %s", p)
        return None, "custom_workspace 不能指向失效符号链接"

    if p.exists() and not p.is_dir():
        logger.warning("custom_workspace 存在但不是目录，已拒绝: %s", p)
        return None, "custom_workspace 必须指向目录，不能是文件"

    ws_norm = _normalize_prefix(str(p))
    ws_low = ws_norm.lower()

    if forbidden_prefixes is None:
        from .file_remove import _FORBIDDEN_PREFIXES
        prefixes: Sequence[str] = _FORBIDDEN_PREFIXES
    else:
        prefixes = forbidden_prefixes

    is_proper_subdir = False
    for forbidden in prefixes:
        f_low = _normalize_prefix(str(forbidden)).lower()
        if not f_low:
            continue
        if ws_low == f_low:
            logger.warning("custom_workspace 不能设为受保护系统目录本身，已拒绝: %s", p)
            return None, f"custom_workspace 不能设为受保护系统目录本身: {p}"
        if f_low.startswith(ws_low + "/"):
            logger.warning(
                "custom_workspace 不能设为受保护系统目录（%s）的父目录，已拒绝: %s",
                forbidden,
                p,
            )
            return None, f"custom_workspace 不能设为受保护系统目录的父目录: {p}"
        if ws_low.startswith(f_low + "/"):
            is_proper_subdir = True

    if not is_proper_subdir:
        logger.warning("custom_workspace 不在受保护系统目录真子目录内，已拒绝: %s", p)
        return None, "custom_workspace 必须是受保护系统目录的真子目录（普通目录本身已允许编辑，无需配置）"

    return ws_norm, None


def _custom_workspace_root() -> str | None:
    """读取并校验配置的 custom_workspace（自定义工作区目录）。"""
    from .config import get_config

    ws_norm, _ = validate_custom_workspace(get_config().get("custom_workspace"))
    return ws_norm


def _is_windows_os() -> bool:
    return os.name == "nt"


def custom_workspace_allows(path_str: str) -> bool:
    """判断已规范化的绝对路径（统一正斜杠）是否位于自定义工作区内。

    未配置或配置值不合法时恒为 False —— 默认行为与未引入本功能前完全一致。
    边界按 "前缀 + /" 匹配，/x/workspace-evil 不会被 /x/workspace 误放行。
    仅在 Windows（os.name == "nt"）下折叠大小写；POSIX 文件系统区分大小写，
    严格按原样比较以避免大小写不同路径在 Linux 上 fail-open。
    """
    ws = _custom_workspace_root()
    if not ws:
        return False
    if _is_windows_os():
        target = path_str.lower()
        prefix = ws.lower()
    else:
        target = path_str
        prefix = ws
    return target == prefix or target.startswith(prefix + "/")


def _check_path_sandbox(
    path: str | Path,
    *,
    raw_path: str | Path | None = None,
    resolved_path: Path | None = None,
    allow_custom_workspace: bool = False,
    forbidden_prefixes: Sequence[str] | None = None,
    error_prefix: str = "禁止访问系统目录",
    proposal: str = "路径位于受保护的系统目录中，操作已被拦截。",
    use_raw_in_error: bool = False,
) -> dict | None:
    """统一路径沙箱校验：拒绝 .. 穿越和受保护系统目录访问。

    供 _check_path_safety（读取/编辑链）、safe_write._check_forbidden、
    file_remove 共用同一套校验路径，确保 .. 检查顺序、symlink resolve 语义、
    前缀归一化与 custom_workspace 放行边界严格一致。
    """
    raw = str(path if raw_path is None else raw_path).replace("\\", "/")
    if ".." in raw.split("/"):
        return {"ok": False, "error": "路径包含 .. 穿越，已被拒绝"}

    p = resolved_path if resolved_path is not None else Path(path).resolve()
    path_str = str(p).replace("\\", "/")

    if allow_custom_workspace and custom_workspace_allows(path_str):
        return None

    if forbidden_prefixes is None:
        from .file_remove import _FORBIDDEN_PREFIXES
        prefixes: Sequence[str] = _FORBIDDEN_PREFIXES
    else:
        prefixes = forbidden_prefixes

    display_path = path if use_raw_in_error else p
    evidence_path = str(path) if use_raw_in_error else str(p)
    for forbidden in prefixes:
        if _forbidden_hit(path_str, forbidden):
            return {
                "ok": False,
                "error": f"{error_prefix}: {display_path}",
                "proposal": proposal,
                "evidence": {"path": evidence_path, "blocked_by": forbidden},
            }
    return None


def _check_path_safety(path: str | Path, *, read: bool = True) -> dict | None:
    """统一路径安全校验：拒绝 .. 穿越和系统目录访问。

    配置了自定义工作区（custom_workspace）且路径位于其内时，
    跳过系统目录拦截 —— 用于工作区本身位于系统目录等危险区域的场景。
    .. 穿越检查不受放行影响，始终最先生效。
    """
    return _check_path_sandbox(
        path,
        allow_custom_workspace=True,
        error_prefix="禁止访问系统目录",
        proposal="路径位于受保护的系统目录中，读取操作已被拦截。",
    )


def check_path_allowed(path: str | Path) -> dict | None:
    """safe_read 专用入口：检查路径是否允许访问。"""
    return _check_path_safety(path, read=True)


def read_file(path: str | Path, *, encoding: str = "auto") -> str:
    """读取文件内容。编码 auto 时自动检测，否则使用指定编码。保留原始换行符。"""
    p = Path(path)
    enc = detect_encoding(p) if encoding == "auto" else encoding
    with p.open("r", encoding=enc, errors="replace", newline="") as f:
        return f.read()


def read_file_with_encoding(
    path: str | Path,
    *,
    encoding: str = "auto",
    max_bytes: int | None = None,
) -> tuple[str, str]:
    """读取文件内容，同时返回检测到的编码。保留原始换行符。"""
    p = Path(path)
    enc = detect_encoding(p) if encoding == "auto" else encoding
    with p.open("r", encoding=enc, errors="replace", newline="") as f:
        if max_bytes is None:
            return f.read(), enc
        return f.read(max_bytes), enc


def human_size(n: int) -> str:
    """字节数 → 人类可读大小（保留一位小数，整数则省略小数）。"""
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if n < 1024:
            s = f"{n:.1f}{unit}"
            return s.replace(".0", "") if ".0" in s else s
        n /= 1024
    s = f"{n:.1f}PB"
    return s.replace(".0PB", "PB")


def _atomic_target_mode(path: str | Path) -> int | None:
    """返回原子替换后的 POSIX 权限位；非 POSIX 平台不做 mode 处理。"""
    if os.name != "posix":
        return None
    try:
        return Path(path).stat().st_mode & 0o777
    except FileNotFoundError:
        return 0o644


def atomic_write_text(path: str | Path, content: str, encoding: str = "utf-8") -> None:
    """原子写入文本文件：先写同目录临时文件，再 os.replace 替换目标文件。

    保留原始换行符（调用方需确保 content 中的换行符已是期望形式）。
    POSIX 下保留现有文件权限位；新文件默认 0644。
    """
    import os as _os
    import tempfile as _tmp

    target = Path(path)
    fd, tmp_path = _tmp.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    tmp = Path(tmp_path)
    try:
        with _os.fdopen(fd, "w", encoding=encoding, newline="") as f:
            f.write(content)
        final_mode = _atomic_target_mode(target)
        if final_mode is not None:
            _os.chmod(tmp, final_mode)
        _os.replace(str(tmp), str(target))
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _first_existing_parent(path: Path) -> Path:
    """向上查找第一个存在的父目录。"""
    cur = path
    while cur and not cur.exists():
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return cur if cur and cur.exists() else Path.home()


def backup_name_stem(p: Path) -> str:
    """生成包含父目录哈希的备份文件名主干，避免同名不同目录文件混淆。"""
    parent_str = str(p.parent.resolve()).replace("\\", "/")
    dir_hash = hashlib.sha256(parent_str.encode("utf-8")).hexdigest()[:8]
    return f"{p.name}.{dir_hash}"


# 备份文件名规则：{backup_name_stem}.{时间戳}[.{种类}].bak
#   时间戳为 %Y%m%d_%H%M%S_%f（safe_edit/safe_write/multi_edit）
#   或 %Y%m%d%H%M%S（rollback 的 prerollback 快照）
_BACKUP_NAME_RE = re.compile(
    r"^(?P<stem>.+\.[0-9a-f]{8})\.(?:\d{8}_\d{6}_\d{6}|\d{14})(?:\.[a-z]+)?\.bak$"
)


def prune_backups(backup_dir: str, keep_per_file: int = 10, max_total_mb: int = 500) -> None:
    """清理备份目录：每个源文件保留最近 keep_per_file 份，再按总大小 LRU 淘汰最旧的。

    按备份文件名主干（源文件名+目录哈希）分组，组内按 mtime 保留最新若干份；
    随后统计幸存备份总大小，超过 max_total_mb 时从最旧开始删除直到达标。
    用 os.scandir 单次扫描（Windows 上缓存 stat 数据），避免每次编辑付出显著开销。
    防御性设计：任何异常静默吞掉——备份清理绝不能弄挂编辑主流程。
    """
    try:
        if not os.path.isdir(backup_dir):
            return
        # (path, mtime, size) 三元组，stat 数据来自 scandir 缓存
        groups: dict[str, list[tuple[str, float, int]]] = {}
        with os.scandir(backup_dir) as it:
            for entry in it:
                try:
                    if not entry.name.endswith(".bak") or not entry.is_file():
                        continue
                    st = entry.stat()
                except OSError:
                    continue
                m = _BACKUP_NAME_RE.match(entry.name)
                key = m.group("stem") if m else entry.name
                groups.setdefault(key, []).append((entry.path, st.st_mtime, st.st_size))
        keep = max(keep_per_file, 0)
        survivors: list[tuple[str, float, int]] = []
        for files in groups.values():
            files.sort(key=lambda t: t[1], reverse=True)
            survivors.extend(files[:keep])
            for path, _, _ in files[keep:]:
                try:
                    os.unlink(path)
                except OSError:
                    pass
        # 全局 LRU：总大小超限，从最旧开始淘汰
        max_bytes = max_total_mb * 1024 * 1024
        survivors.sort(key=lambda t: t[1])
        total = sum(t[2] for t in survivors)
        for path, _, size in survivors:
            if total <= max_bytes:
                break
            try:
                os.unlink(path)
                total -= size
            except OSError:
                pass
    except Exception:
        pass


def find_closest_line(content: str, old: str, threshold: float = 0.5) -> dict | None:
    """在 content 中找与 old 首行最接近的匹配行，返回行号和文本。保留缩进。"""
    lines = content.split("\n")
    best = None
    best_ratio = 0
    first_line = old.split("\n")[0]
    for i, line in enumerate(lines):
        ratio = difflib.SequenceMatcher(None, first_line, line).ratio()
        if ratio > best_ratio:
            best_ratio = ratio
            best = (i + 1, line.rstrip("\r")[:80])
    if best and best_ratio > threshold:
        return {"line": best[0], "text": best[1]}
    return None


def align_whitespace(
    content: str, old: str, new: str, preserve_inner_indent: bool = True
) -> tuple[str, str] | None:
    """Whitespace-tolerant fallback matching (P0-1).

    当精确匹配失败时，尝试对齐 old/new 的行首/行尾空白与 content 中匹配的位置。
    返回 (aligned_old, aligned_new) 或 None。
    对标 Aider 的 replace_part_with_missing_leading_whitespace()。

    preserve_inner_indent=True 时，new 溢出行不压扁为单一缩进级别，
    而是计算 old→content 的缩进增量 delta，统一平移所有 new 行，
    保留嵌套函数/类的内部缩进结构。
    """
    old_lines = old.split("\n")
    content_lines = content.split("\n")
    # 去掉行首行尾空白后的 old 文本
    old_stripped = [l.strip() for l in old_lines]
    if not old_stripped or not old_stripped[0]:
        return None
    # 在 content 中逐行查找匹配的第一个 stripped 行
    for i, cl in enumerate(content_lines):
        if cl.strip() == old_stripped[0]:
            # 检查后续行是否匹配
            if i + len(old_lines) > len(content_lines):
                continue
            match = True
            for j in range(1, len(old_lines)):
                if content_lines[i + j].strip() != old_stripped[j]:
                    match = False
                    break
            if match:
                # 对齐 new 的行首空白到 content 中匹配位置
                aligned_old = "\n".join(content_lines[i:i + len(old_lines)])
                new_lines = new.split("\n")
                aligned_new_lines = []

                if preserve_inner_indent:
                    # 缩进增量法：计算 old→content 的平移 delta，
                    # 对所有 new 行统一应用，保留内部缩进结构。
                    # 空行（无内容）保持原样，不强制加缩进。
                    first_old_indent = len(content_lines[i]) - len(content_lines[i].lstrip())
                    first_new_indent = len(new_lines[0]) - len(new_lines[0].lstrip())
                    delta = first_old_indent - first_new_indent
                    for nl in new_lines:
                        stripped = nl.lstrip()
                        if not stripped:
                            aligned_new_lines.append(nl)
                        else:
                            original_indent = len(nl) - len(stripped)
                            new_indent = max(0, original_indent + delta)
                            aligned_new_lines.append(" " * new_indent + stripped)
                else:
                    # 原行为：溢出行复用最后一行的缩进（简单场景够用，嵌套结构会出问题）
                    for j, nl in enumerate(new_lines):
                        content_idx = i + j if j < len(old_lines) else i + len(old_lines) - 1
                        content_indent = content_lines[content_idx][
                            :len(content_lines[content_idx]) - len(content_lines[content_idx].lstrip())
                        ]
                        new_stripped = nl.lstrip()
                        aligned_new_lines.append(content_indent + new_stripped)

                aligned_new = "\n".join(aligned_new_lines)
                return (aligned_old, aligned_new)
    return None


class SymlinkGuard:
    """Symlink 循环检测复用组件。供 dir_tree / dir_list 共享。"""

    def __init__(self):
        self._visited: set[tuple[int, int]] = set()

    def is_seen(self, path: str) -> bool:
        try:
            st = os.stat(path)
            key = (st.st_dev, st.st_ino)
            if key in self._visited:
                return True
            self._visited.add(key)
            return False
        except OSError:
            return False
