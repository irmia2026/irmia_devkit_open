"""Tests for custom_workspace — 自定义工作区目录定向放行（默认关闭，零行为变化）。

平台无关设计：用 monkeypatch 把临时受保护根 sys_dir 注入 _FORBIDDEN_PREFIXES，
在其下构造真子目录 workspace 与兄弟目录 workspace-evil，模拟“工作区位于系统目录内”。
注意 safe_write 在模块级 from-import 了黑名单，需单独 patch 其命名空间副本。
"""

import asyncio
import importlib
import json
import logging
import os
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from tools import config as _tool_config
from tools import file_remove as _file_remove_mod
from tools import safe_write as _safe_write_mod
from tools import _file_utils as _file_utils_mod
from tools._file_utils import (
    _custom_workspace_root,
    _forbidden_hit,
    check_path_allowed,
    custom_workspace_allows,
    validate_custom_workspace,
)
from tools.file_diff import compare as file_diff
from tools.file_hash import compute as file_hash
from tools.file_patch import patch as file_patch, preview as file_preview
from tools.file_remove import move as file_move
from tools.file_remove import remove as file_remove
from tools.multi_edit import run as multi_edit
from tools.safe_edit import edit as safe_edit, rollback as safe_rollback
from tools.safe_read import read as safe_read
from tools.safe_write import write as safe_write


@pytest.fixture
def danger_dirs(tmp_path_factory):
    """在受保护根 sys_dir 下构造工作区与其兄弟目录，兼验真子目录与前缀边界：

    - sys_dir  模拟被拉黑的系统前缀（如 /usr、/root、C:\\Program Files）
    - ws_dir   sys_dir/workspace，作为受保护前缀的真子目录配置为自定义工作区
    - evil_dir sys_dir/workspace-evil，与 ws_dir 共享字符串前缀但必须仍被拦截
    """
    root = tmp_path_factory.mktemp("custom_ws")
    sys_dir = root / "sys_root"
    ws_dir = sys_dir / "workspace"
    evil_dir = sys_dir / "workspace-evil"
    ws_dir.mkdir(parents=True)
    evil_dir.mkdir(parents=True)
    return ws_dir, evil_dir


@pytest.fixture
def blacklist(danger_dirs, monkeypatch):
    """把 sys_dir 追加进黑名单，平台无关地模拟“工作区位于危险区域内”。

    保留原始 _FORBIDDEN_PREFIXES —— 真实系统目录（/etc、C:/Windows/System32 等）在测试中同样生效。
    """
    ws_dir, evil_dir = danger_dirs
    sys_dir = ws_dir.parent
    fake = [
        str(sys_dir.resolve()).replace("\\", "/"),
    ] + list(_file_remove_mod._FORBIDDEN_PREFIXES)
    # _file_utils 在函数内读取 _file_remove._FORBIDDEN_PREFIXES、file_remove 走模块全局，
    # patch 模块属性即可；safe_write 是模块级 from-import，需单独 patch。
    monkeypatch.setattr(_file_remove_mod, "_FORBIDDEN_PREFIXES", fake)
    monkeypatch.setattr(_safe_write_mod, "_FORBIDDEN_PREFIXES", fake)
    return ws_dir, evil_dir


def _configure_workspace(ws_dir: Path) -> None:
    """配置自定义工作区 + 隔离备份目录。"""
    _tool_config.set_config({
        "custom_workspace": str(ws_dir),
        "backup_dir": str(ws_dir.parent.parent / "backups"),
    })


class TestUnconfiguredByDefault:
    """未配置 custom_workspace：所有行为与引入本功能前完全一致。"""

    def test_check_path_allowed_blocks(self, blacklist):
        ws_dir, _ = blacklist
        target = ws_dir / "app.py"
        result = check_path_allowed(target)
        assert result is not None
        assert result["ok"] is False
        assert "系统目录" in result["error"]

    def test_safe_edit_blocked_file_intact(self, blacklist):
        ws_dir, _ = blacklist
        target = ws_dir / "app.py"
        target.write_text("x = 1\ny = 2\n", encoding="utf-8")
        result = safe_edit(str(target), "x = 1", "x = 42")
        assert result["ok"] is False
        assert "系统目录" in result["error"]
        assert target.read_text(encoding="utf-8") == "x = 1\ny = 2\n"

    def test_safe_write_blocked_no_file(self, blacklist):
        ws_dir, _ = blacklist
        result = safe_write(str(ws_dir / "new.py"), "x = 1\n")
        assert result["ok"] is False
        assert "系统目录" in result["error"]
        assert not (ws_dir / "new.py").exists()

    def test_safe_write_overwrite_blocked(self, blacklist):
        ws_dir, _ = blacklist
        target = ws_dir / "app.py"
        target.write_text("x = 1\n", encoding="utf-8")
        result = safe_write(str(target), "x = 2\n", overwrite=True)
        assert result["ok"] is False
        assert target.read_text(encoding="utf-8") == "x = 1\n"

    def test_multi_edit_blocked(self, blacklist):
        ws_dir, _ = blacklist
        target = ws_dir / "app.py"
        target.write_text("x = 1\n", encoding="utf-8")
        result = multi_edit([{"file": str(target), "old": "x = 1", "new": "x = 2"}])
        assert result["ok"] is False
        assert target.read_text(encoding="utf-8") == "x = 1\n"

    def test_file_patch_and_preview_blocked(self, blacklist):
        ws_dir, _ = blacklist
        target = ws_dir / "note.txt"
        target.write_text("hello\n", encoding="utf-8")
        assert file_patch(str(target), "hello", "hi")["ok"] is False
        assert file_preview(str(target), "hello", "hi")["ok"] is False
        assert target.read_text(encoding="utf-8") == "hello\n"

    def test_read_side_blocked(self, blacklist):
        ws_dir, _ = blacklist
        target = ws_dir / "note.txt"
        target.write_text("hello\n", encoding="utf-8")
        assert safe_read(str(target))["ok"] is False
        assert file_diff(str(target), str(target))["ok"] is False
        assert file_hash(str(target))["ok"] is False


class TestConfiguredWorkspace:
    """配置 custom_workspace 后：安全编辑链与配套读取在工作区内恢复可用。"""

    def test_check_path_allows_inside(self, blacklist):
        ws_dir, _ = blacklist
        _configure_workspace(ws_dir)
        deep = ws_dir / "sub" / "deep" / "app.py"  # 深层子目录同样放行
        deep.parent.mkdir(parents=True)
        assert check_path_allowed(deep) is None
        assert check_path_allowed(ws_dir) is None  # 目录本身也放行
        assert custom_workspace_allows(str(deep.resolve()).replace("\\", "/")) is True

    def test_safe_edit_and_rollback(self, blacklist):
        ws_dir, _ = blacklist
        _configure_workspace(ws_dir)
        target = ws_dir / "app.py"
        target.write_text("x = 1\ny = 2\n", encoding="utf-8")
        result = safe_edit(str(target), "x = 1", "x = 42")
        assert result["ok"] is True
        assert "x = 42" in target.read_text(encoding="utf-8")
        rb = safe_rollback(str(target))
        assert rb["ok"] is True
        assert target.read_text(encoding="utf-8") == "x = 1\ny = 2\n"

    def test_safe_write_create_and_overwrite(self, blacklist):
        ws_dir, _ = blacklist
        _configure_workspace(ws_dir)
        result = safe_write(str(ws_dir / "new.py"), "x = 1\n")
        assert result["ok"] is True and result["created"] is True
        result2 = safe_write(str(ws_dir / "new.py"), "x = 2\n", overwrite=True)
        assert result2["ok"] is True
        assert (ws_dir / "new.py").read_text(encoding="utf-8") == "x = 2\n"

    def test_multi_edit_atomic(self, blacklist):
        ws_dir, _ = blacklist
        _configure_workspace(ws_dir)
        a = ws_dir / "a.py"
        a.write_text("x = 1\n", encoding="utf-8")
        b = ws_dir / "b.py"
        b.write_text("y = 1\n", encoding="utf-8")
        result = multi_edit([
            {"file": str(a), "old": "x = 1", "new": "x = 2"},
            {"file": str(b), "old": "y = 1", "new": "y = 2"},
        ])
        assert result["ok"] is True
        assert "x = 2" in a.read_text(encoding="utf-8")
        assert "y = 2" in b.read_text(encoding="utf-8")

    def test_file_patch_and_preview(self, blacklist):
        ws_dir, _ = blacklist
        _configure_workspace(ws_dir)
        target = ws_dir / "note.txt"
        target.write_text("hello world\n", encoding="utf-8")
        assert file_preview(str(target), "hello", "hi")["ok"] is True
        assert file_patch(str(target), "hello", "hi")["ok"] is True
        assert target.read_text(encoding="utf-8") == "hi world\n"

    def test_read_side_allowed(self, blacklist):
        ws_dir, _ = blacklist
        _configure_workspace(ws_dir)
        target = ws_dir / "note.txt"
        target.write_text("hello\nworld\n", encoding="utf-8")
        assert safe_read(str(target))["ok"] is True
        assert file_diff(str(target), str(target))["ok"] is True
        assert file_hash(str(target))["ok"] is True


class TestSafetyBoundaries:
    """配置 custom_workspace 后依然保持的安全边界。"""

    def test_sibling_prefix_dir_still_blocked(self, blacklist):
        """workspace-evil 与 workspace 共享字符串前缀，但绝不能被误放行。"""
        ws_dir, evil_dir = blacklist
        _configure_workspace(ws_dir)
        result = check_path_allowed(evil_dir / "app.py")
        assert result is not None
        assert result["ok"] is False

    def test_parent_sys_dir_files_still_blocked(self, blacklist):
        """同一受保护树下的工作区外文件（sys_dir/secret.conf）仍拦截。"""
        ws_dir, _ = blacklist
        _configure_workspace(ws_dir)
        secret = ws_dir.parent / "secret.conf"
        secret.write_text("token=abc\n", encoding="utf-8")
        result = check_path_allowed(secret)
        assert result is not None
        assert result["ok"] is False
        assert safe_edit(str(secret), "abc", "xyz")["ok"] is False
        assert secret.read_text(encoding="utf-8") == "token=abc\n"

    def test_dotdot_traversal_still_blocked(self, blacklist):
        """.. 穿越永远拦截 —— 即使从工作区内部发起。"""
        ws_dir, evil_dir = blacklist
        _configure_workspace(ws_dir)
        evil_file = evil_dir / "app.py"
        evil_file.write_text("x = 1\n", encoding="utf-8")
        traversal = str(ws_dir / ".." / "workspace-evil" / "app.py")
        result = check_path_allowed(traversal)
        assert result is not None
        assert ".." in result["error"]
        assert safe_edit(traversal, "x = 1", "x = 2")["ok"] is False
        assert evil_file.read_text(encoding="utf-8") == "x = 1\n"

    def test_symlink_escape_still_blocked(self, blacklist):
        """工作区内 symlink 指向工作区外受保护路径时，resolve 后仍拦截。"""
        ws_dir, evil_dir = blacklist
        _configure_workspace(ws_dir)

        evil_file = evil_dir / "secret.py"
        evil_file.write_text("secret = 1\n", encoding="utf-8")
        escape_link = ws_dir / "escape.py"
        link_dir = ws_dir / "link_evil_dir"
        try:
            escape_link.symlink_to(evil_file)
            link_dir.symlink_to(evil_dir, target_is_directory=True)
        except OSError:
            pytest.skip("当前环境无创建 symlink 权限")

        # 文件 symlink 逃逸：读写编辑链全部拦截
        assert check_path_allowed(escape_link)["ok"] is False
        assert safe_read(str(escape_link))["ok"] is False
        assert safe_edit(str(escape_link), "secret = 1", "secret = 2")["ok"] is False
        assert safe_write(str(escape_link), "hacked\n", overwrite=True)["ok"] is False
        assert multi_edit([{"file": str(escape_link), "old": "secret = 1", "new": "secret = 2"}])["ok"] is False
        assert file_patch(str(escape_link), "secret = 1", "secret = 2")["ok"] is False
        assert evil_file.read_text(encoding="utf-8") == "secret = 1\n"

        # 目录 symlink 逃逸：同样拦截
        assert check_path_allowed(link_dir / "secret.py")["ok"] is False
        assert safe_edit(str(link_dir / "secret.py"), "secret = 1", "secret = 2")["ok"] is False
        assert evil_file.read_text(encoding="utf-8") == "secret = 1\n"

        # 工作区内部合法 symlink（目标仍在工作区内）应可正常访问
        inner_target = ws_dir / "real.py"
        inner_target.write_text("ok = 1\n", encoding="utf-8")
        inner_link = ws_dir / "alias.py"
        inner_link.symlink_to(inner_target)
        assert check_path_allowed(inner_link) is None
        assert safe_read(str(inner_link))["ok"] is True

    def test_file_remove_still_blocked(self, blacklist):
        """删除不享受放行 —— 黑名单区域内的文件始终不可删。"""
        ws_dir, _ = blacklist
        _configure_workspace(ws_dir)
        target = ws_dir / "app.py"
        target.write_text("x = 1\n", encoding="utf-8")
        result = file_remove(str(target))
        assert result["ok"] is False
        assert "系统目录" in result["error"]
        assert target.exists()

    def test_file_move_still_blocked(self, blacklist):
        """移出不享受放行 —— 黑名单区域内的文件始终不可移动。"""
        ws_dir, _ = blacklist
        _configure_workspace(ws_dir)
        target = ws_dir / "app.py"
        target.write_text("x = 1\n", encoding="utf-8")
        dest = ws_dir.parent.parent / "dest"
        result = file_move([str(target)], str(dest))
        assert result["ok"] is False
        assert target.exists()

    def test_filesystem_root_ignored(self, blacklist, caplog):
        """/ 或盘符根会被拒绝并记日志 —— 防止配置成根目录变相放行整盘。"""
        ws_dir, _ = blacklist
        fs_root = os.path.abspath(os.sep)
        _tool_config.set_config({"custom_workspace": fs_root})
        with caplog.at_level(logging.WARNING):
            assert _custom_workspace_root() is None
        assert any("根目录" in r.message for r in caplog.records)
        result = check_path_allowed(ws_dir / "app.py")
        assert result is not None
        assert result["ok"] is False

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX 真实黑名单路径 /etc")
    def test_real_system_prefix_still_blocked_posix(self, blacklist):
        """配置工作区后，真实系统目录（/etc）仍然拦截。"""
        ws_dir, _ = blacklist
        _configure_workspace(ws_dir)
        result = check_path_allowed("/etc/passwd")
        assert result is not None
        assert result["ok"] is False

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows 真实黑名单路径 C:/Windows/System32")
    def test_real_system_prefix_still_blocked_windows(self, blacklist):
        """配置工作区后，Windows 真实系统目录（C:/Windows/System32）仍然拦截。"""
        ws_dir, _ = blacklist
        _configure_workspace(ws_dir)
        result = check_path_allowed("C:/Windows/System32/drivers/etc/hosts")
        assert result is not None
        assert result["ok"] is False


class TestWorkspaceValidationHardening:
    """危险值、类型错误、相对路径、符号链接指向系统目录等校验加固。"""

    def test_rejects_forbidden_prefix_itself_and_parent(self, blacklist, caplog):
        """受保护前缀本身（/etc、sys_dir）及其父目录（sys_dir.parent、C:\\Windows 等）均拒绝并记日志。"""
        ws_dir, _ = blacklist
        sys_dir = ws_dir.parent
        parent_of_sys = sys_dir.parent

        for bad in (sys_dir, parent_of_sys):
            caplog.clear()
            with caplog.at_level(logging.WARNING):
                root, err = validate_custom_workspace(str(bad))
            assert root is None
            assert err is not None
            assert len(caplog.records) >= 1

        # 确认真实系统目录本身及父目录被拒绝（不放行整棵子树）
        if sys.platform == "win32":
            for win_bad in ("C:\\", "C:\\Windows", "C:\\Users", "C:\\Program Files", "C:\\Windows\\System32"):
                root, err = validate_custom_workspace(win_bad)
                assert root is None and err is not None
        else:
            for posix_bad in ("/", "/etc", "/usr", "/root", "/var"):
                root, err = validate_custom_workspace(posix_bad)
                assert root is None and err is not None

        # 运行时配置为 sys_dir 本身时也不会放行其内文件
        _tool_config.set_config({"custom_workspace": str(sys_dir)})
        assert _custom_workspace_root() is None
        assert check_path_allowed(ws_dir / "app.py")["ok"] is False

    def test_rejects_non_protected_dir(self, danger_dirs, tmp_path, caplog):
        """非受保护系统的普通目录不是真子目录，应拒绝并记日志。"""
        normal_dir = tmp_path / "normal_proj"
        normal_dir.mkdir()
        with caplog.at_level(logging.WARNING):
            root, err = validate_custom_workspace(str(normal_dir))
        assert root is None
        assert err is not None and "真子目录" in err
        assert any("真子目录" in r.message for r in caplog.records)

    def test_rejects_non_string_and_relative_values(self, blacklist, caplog):
        """123 / true / 相对路径 / .. 穿越不会被 str() 强转为 <cwd>/123 静默启用。"""
        for bad in (123, True, False, ["x"], {"path": "/etc"}, "123", "true", ".", "relative/ws", "/tmp/../etc/sub"):
            caplog.clear()
            _tool_config.set_config({"custom_workspace": bad})
            with caplog.at_level(logging.WARNING):
                assert _custom_workspace_root() is None
            assert len(caplog.records) >= 1

    def test_rejects_existing_regular_file(self, blacklist, caplog):
        """指向已存在的普通文件（而非目录）时拒绝。"""
        ws_dir, _ = blacklist
        file_in_ws = ws_dir / "single.txt"
        file_in_ws.write_text("hi\n", encoding="utf-8")
        with caplog.at_level(logging.WARNING):
            root, err = validate_custom_workspace(str(file_in_ws))
        assert root is None
        assert err is not None and "目录" in err

    def test_rejects_symlink_pointing_to_forbidden_prefix(self, blacklist, tmp_path):
        """custom_workspace 本身是指向系统目录的符号链接时，resolve 后拦截。"""
        ws_dir, _ = blacklist
        sys_dir = ws_dir.parent
        link = tmp_path / "ws_link_to_sys"
        try:
            link.symlink_to(sys_dir, target_is_directory=True)
        except OSError:
            pytest.skip("当前环境无创建 symlink 权限")
        root, err = validate_custom_workspace(str(link))
        assert root is None
        assert err is not None

    def test_tilde_expansion(self, blacklist, monkeypatch):
        """支持 ~ 展开：~/workspace 解析到受保护目录真子目录时允许，~ 本身指向系统根时拒绝。"""
        ws_dir, _ = blacklist
        sys_dir = ws_dir.parent
        monkeypatch.setenv("HOME", str(sys_dir))
        monkeypatch.setenv("USERPROFILE", str(sys_dir))

        root_tilde, err_tilde = validate_custom_workspace("~")
        assert root_tilde is None and err_tilde is not None

        root_sub, err_sub = validate_custom_workspace("~/workspace")
        assert err_sub is None
        assert root_sub == str(ws_dir.resolve()).replace("\\", "/")


class TestWorkspaceHelpers:
    """_custom_workspace_root / custom_workspace_allows / _forbidden_hit 单元行为。"""

    def test_default_config_value(self):
        """set_config({}) 后 custom_workspace 默认为空串，放行恒为 False。"""
        _tool_config.set_config({})
        assert _tool_config.get_config().get("custom_workspace", "unset") == ""
        assert _custom_workspace_root() is None
        assert custom_workspace_allows("/etc/passwd") is False
        assert custom_workspace_allows("C:/Windows/System32/x.dll") is False

    def test_trailing_slash_normalized(self, blacklist):
        ws_dir, _ = blacklist
        _tool_config.set_config({"custom_workspace": str(ws_dir) + os.sep + os.sep})
        expected = str(ws_dir.resolve()).replace("\\", "/")
        assert _custom_workspace_root() == expected
        assert custom_workspace_allows(expected + "/a.py") is True

    def test_case_folding_only_on_windows(self, blacklist, monkeypatch):
        """POSIX 区分大小写防 fail-open；Windows (os.name == 'nt') 才折叠大小写。"""
        ws_dir, evil_dir = blacklist
        _tool_config.set_config({"custom_workspace": str(ws_dir)})
        ws_norm = str(ws_dir.resolve()).replace("\\", "/")
        evil_norm = str(evil_dir.resolve()).replace("\\", "/")

        assert custom_workspace_allows(ws_norm) is True
        assert custom_workspace_allows(ws_norm + "/a.py") is True
        assert custom_workspace_allows(evil_norm + "/a.py") is False

        # POSIX 下不同大小写不放行（避免 Linux fail-open）
        monkeypatch.setattr(_file_utils_mod, "_is_windows_os", lambda: False)
        assert custom_workspace_allows(ws_norm.upper() + "/A.PY") is False

        # Windows 下折叠大小写
        monkeypatch.setattr(_file_utils_mod, "_is_windows_os", lambda: True)
        assert custom_workspace_allows(ws_norm.upper() + "/A.PY") is True
        assert custom_workspace_allows(evil_norm.upper() + "/A.PY") is False

    def test_forbidden_hit_normalizes_entries(self):
        """共用黑名单判定：条目统一正斜杠归一化 + 大小写不敏感 + 前缀边界。"""
        assert _forbidden_hit("c:/windows/system32/x.dll", "C:\\Windows\\System32") is True
        assert _forbidden_hit("C:/Program Files/app/x.exe", "C:\\Program Files") is True
        assert _forbidden_hit("C:/Program Files (x86)/app/x.exe", "C:/Program Files") is False
        assert _forbidden_hit("/usr/local/bin/t", "/usr") is True
        assert _forbidden_hit("/usrlocal/bin/t", "/usr") is False
        assert _forbidden_hit("/etc", "/etc") is True
        assert _forbidden_hit("/etcx/t", "/etc") is False


def _load_devkit_controller_with_stubs(monkeypatch):
    """在缺少 astrbot/quart 依赖的 CI 环境中加载 DevkitWebController。"""
    stubbed = False
    try:
        import astrbot.api  # noqa: F401
        import astrbot.api.star  # noqa: F401
    except ImportError:
        stubbed = True
        astrbot_mod = types.ModuleType("astrbot")
        api_mod = types.ModuleType("astrbot.api")
        api_mod.logger = logging.getLogger("test.devkit_web")
        star_mod = types.ModuleType("astrbot.api.star")

        class _Ctx:
            pass

        star_mod.Context = _Ctx
        astrbot_mod.api = api_mod
        monkeypatch.setitem(sys.modules, "astrbot", astrbot_mod)
        monkeypatch.setitem(sys.modules, "astrbot.api", api_mod)
        monkeypatch.setitem(sys.modules, "astrbot.api.star", star_mod)

    try:
        import quart  # noqa: F401
    except ImportError:
        stubbed = True
        quart_mod = types.ModuleType("quart")
        quart_mod.jsonify = lambda payload: payload
        quart_mod.request = types.SimpleNamespace()
        quart_mod.g = types.SimpleNamespace()
        monkeypatch.setitem(sys.modules, "quart", quart_mod)

    if stubbed:
        monkeypatch.delitem(sys.modules, "devkit_web", raising=False)
    import devkit_web
    return importlib.reload(devkit_web) if stubbed else devkit_web


class TestDevkitWebPathOptionsAuthAndValidation:
    """devkit_web.page_save_path_options 的管理员鉴权与服务端校验（CI 可跑）。"""

    @staticmethod
    def _make_controller(monkeypatch, tmp_path, *, username=None, dashboard_username="astrbot", payload=None):
        dw = _load_devkit_controller_with_stubs(monkeypatch)
        cfg_file = tmp_path / "config.json"
        cfg_file.write_text(
            json.dumps({"es_path": "", "gh_path": "", "backup_dir": "", "custom_workspace": ""}),
            encoding="utf-8",
        )
        ctx = MagicMock()
        ctx.get_config.return_value = {"dashboard": {"username": dashboard_username}}
        plugin = MagicMock()
        plugin._config_path = str(cfg_file)
        ctrl = dw.DevkitWebController(ctx, plugin)

        async def _get_json(force=True, silent=True):
            return payload

        monkeypatch.setattr(ctrl, "_request", lambda: types.SimpleNamespace(get_json=_get_json))
        g_ns = types.SimpleNamespace() if username is None else types.SimpleNamespace(username=username)
        monkeypatch.setattr(ctrl, "_g", lambda: g_ns)
        monkeypatch.setattr(ctrl, "_jsonify", lambda data: data)
        return ctrl, cfg_file

    def test_rejects_unauthenticated_and_non_admin(self, monkeypatch, tmp_path):
        # 1. 未登录（g.username 缺失） -> 401
        ctrl, cfg_file = self._make_controller(monkeypatch, tmp_path, username=None, payload={"custom_workspace": ""})
        resp, status = asyncio.run(ctrl.page_save_path_options())
        assert status == 401
        assert resp["ok"] is False

        # 2. API Key（非管理员面板会话） -> 403
        ctrl, _ = self._make_controller(monkeypatch, tmp_path, username="apikey:k123", payload={"custom_workspace": ""})
        resp, status = asyncio.run(ctrl.page_save_path_options())
        assert status == 403
        assert resp["ok"] is False

        # 3. 非管理员用户名 -> 403
        ctrl, _ = self._make_controller(monkeypatch, tmp_path, username="guest_user", payload={"custom_workspace": ""})
        resp, status = asyncio.run(ctrl.page_save_path_options())
        assert status == 403
        assert resp["ok"] is False

    def test_rejects_invalid_and_dangerous_custom_workspace(self, blacklist, monkeypatch, tmp_path):
        ws_dir, _ = blacklist
        sys_dir = ws_dir.parent

        for bad_val in (123, True, ["x"], str(sys_dir), str(sys_dir.parent), os.path.abspath(os.sep), str(tmp_path)):
            ctrl, cfg_file = self._make_controller(
                monkeypatch,
                tmp_path,
                username="astrbot",
                payload={"es_path": "", "gh_path": "", "backup_dir": "", "custom_workspace": bad_val},
            )
            resp, status = asyncio.run(ctrl.page_save_path_options())
            assert status == 400, f"expected 400 for {bad_val!r}, got {status} {resp}"
            assert resp["ok"] is False
            saved = json.loads(cfg_file.read_text(encoding="utf-8"))
            assert saved["custom_workspace"] == ""

    def test_admin_can_save_valid_workspace_and_clear(self, blacklist, monkeypatch, tmp_path):
        ws_dir, _ = blacklist
        ctrl, cfg_file = self._make_controller(
            monkeypatch,
            tmp_path,
            username="astrbot",
            payload={"es_path": "", "gh_path": "", "backup_dir": "", "custom_workspace": str(ws_dir)},
        )
        resp = asyncio.run(ctrl.page_save_path_options())
        assert resp["ok"] is True
        assert resp["paths"]["custom_workspace"] == str(ws_dir)
        saved = json.loads(cfg_file.read_text(encoding="utf-8"))
        assert saved["custom_workspace"] == str(ws_dir)
        assert _tool_config.get_config().get("custom_workspace") == str(ws_dir)

        # 允许置空关闭
        ctrl2, _ = self._make_controller(
            monkeypatch,
            tmp_path,
            username="astrbot",
            payload={"es_path": "", "gh_path": "", "backup_dir": "", "custom_workspace": ""},
        )
        resp2 = asyncio.run(ctrl2.page_save_path_options())
        assert resp2["ok"] is True
        assert json.loads(cfg_file.read_text(encoding="utf-8"))["custom_workspace"] == ""
