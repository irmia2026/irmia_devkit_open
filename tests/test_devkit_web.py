"""Tests for devkit_web group list and path_options security behavior."""

import asyncio
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

quart = pytest.importorskip("quart")

from devkit_web import DevkitWebController  # noqa: E402
from tools import file_remove as _file_remove_mod  # noqa: E402


class MockClient:
    async def call_action(self, action):
        assert action == "get_group_list"
        return {"data": [{"group_id": "1001", "group_name": "当前群"}]}


class MockPlatform:
    def get_client(self):
        return MockClient()


class TestDevkitWebGroups:
    def test_group_list_ignores_config_only_left_groups(self, tmp_path):
        cfg_path = Path(tmp_path) / "group_configs.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "1001": {"group_id": "1001", "updated_at": 10},
                    "9999": {"group_id": "9999", "updated_at": 99},
                }
            ),
            encoding="utf-8",
        )

        ctx = MagicMock()
        ctx.platform_manager.platform_insts = [MockPlatform()]
        plugin = MagicMock()
        plugin._group_configs_path = str(cfg_path)
        controller = DevkitWebController(ctx, plugin)

        groups = asyncio.run(controller._get_all_groups())

        assert [g["id"] for g in groups] == ["1001"]
        assert groups[0]["name"] == "当前群"
        assert groups[0]["updated_at"] == 10


class TestDevkitWebPathOptions:
    @staticmethod
    def _post(controller, body, *, username=None):
        app = quart.Quart(__name__)

        async def _run():
            async with app.test_request_context(
                "/astrbot_plugin_irmia_devkit/path_options/save",
                method="POST",
                json=body,
            ):
                if username is not None:
                    quart.g.username = username
                res = await controller.page_save_path_options()
                if isinstance(res, tuple):
                    resp_obj, status = res
                else:
                    resp_obj, status = res, 200
                return await resp_obj.get_json(), status

        return asyncio.run(_run())

    @staticmethod
    def _make_controller(tmp_path, *, dashboard_username="astrbot"):
        cfg_path = Path(tmp_path) / "config.json"
        cfg_path.write_text(
            json.dumps({"es_path": "", "gh_path": "", "backup_dir": "", "custom_workspace": ""}),
            encoding="utf-8",
        )
        ctx = MagicMock()
        ctx.get_config.return_value = {"dashboard": {"username": dashboard_username}}
        plugin = MagicMock()
        plugin._config_path = str(cfg_path)
        return DevkitWebController(ctx, plugin), cfg_path

    def test_requires_dashboard_admin(self, tmp_path):
        controller, _ = self._make_controller(tmp_path)

        data_unauth, status_unauth = self._post(controller, {"custom_workspace": ""})
        assert status_unauth == 401
        assert data_unauth["ok"] is False

        data_key, status_key = self._post(controller, {"custom_workspace": ""}, username="apikey:k1")
        assert status_key == 403
        assert data_key["ok"] is False

        data_other, status_other = self._post(controller, {"custom_workspace": ""}, username="viewer")
        assert status_other == 403
        assert data_other["ok"] is False

    def test_validates_custom_workspace_on_save(self, tmp_path, monkeypatch):
        controller, cfg_path = self._make_controller(tmp_path)
        sys_dir = tmp_path / "sys_root"
        ws_dir = sys_dir / "workspace"
        ws_dir.mkdir(parents=True)
        monkeypatch.setattr(
            _file_remove_mod,
            "_FORBIDDEN_PREFIXES",
            [str(sys_dir.resolve()).replace("\\", "/")] + list(_file_remove_mod._FORBIDDEN_PREFIXES),
        )

        # 非法值 / 危险值返回 400 且不落盘
        for bad in (123, True, str(sys_dir), str(tmp_path), "/"):
            data_bad, status_bad = self._post(
                controller,
                {"es_path": "", "gh_path": "", "backup_dir": "", "custom_workspace": bad},
                username="astrbot",
            )
            assert status_bad == 400
            assert data_bad["ok"] is False
            assert json.loads(cfg_path.read_text(encoding="utf-8"))["custom_workspace"] == ""

        # 合法真子目录保存成功
        data_ok, status_ok = self._post(
            controller,
            {"es_path": "", "gh_path": "", "backup_dir": "", "custom_workspace": str(ws_dir)},
            username="astrbot",
        )
        assert status_ok == 200
        assert data_ok["ok"] is True
        assert json.loads(cfg_path.read_text(encoding="utf-8"))["custom_workspace"] == str(ws_dir)
