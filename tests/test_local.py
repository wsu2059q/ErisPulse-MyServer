"""本机目标：默认关闭、显式开关、虚拟机器不落库、审计与远程同口径。"""

from __future__ import annotations

from MyServer import local, texts
from MyServer.Config import MyServerConfig
from MyServer.fleet import Fleet
from fakes import FakeStorage


def test_local_target_defaults_off():
    assert MyServerConfig().local_target_enabled is False


def test_config_description_uses_i18n_dict():
    field = MyServerConfig.__dataclass_fields__["local_target_enabled"]
    assert field.metadata["description"]["i18n"] == "MyServer.local_target_enabled"
    assert "local_target_enabled" in texts.STRINGS


def test_fleet_virtual_target_is_memory_only():
    storage = FakeStorage()
    fleet = Fleet(storage)
    assert fleet.save({"name": "web-1", "ip": "1.1.1.1"})
    fleet.set_virtual({"name": local.LOCAL_TARGET_NAME, "channel": "local",
                       "virtual": True, "username": "", "ip": "localhost"})
    names = fleet.names()
    assert "web-1" in names and local.LOCAL_TARGET_NAME in names
    machine = fleet.get(local.LOCAL_TARGET_NAME)
    assert machine["channel"] == "local" and machine["virtual"] is True
    # 虚拟目标不可删除、不落存储
    assert fleet.delete(local.LOCAL_TARGET_NAME) is False
    fleet.save_status(local.LOCAL_TARGET_NAME, {"online": True})
    assert fleet.status(local.LOCAL_TARGET_NAME)["online"] is True
    assert not any(key.startswith("mjj:status:local") for key in storage._kv)
    assert not any(key.startswith("mjj:machine:local") for key in storage._kv)
    # 分组批量目标不隐式包含虚拟目标
    assert local.LOCAL_TARGET_NAME not in fleet.groups().get("default", [])
    fleet.clear_virtual(local.LOCAL_TARGET_NAME)
    assert fleet.get(local.LOCAL_TARGET_NAME) is None


def test_reserved_name_rejected():
    fleet = Fleet(FakeStorage())
    assert fleet.save({"name": local.LOCAL_TARGET_NAME, "ip": "1.1.1.1"}) is False
    assert fleet.get(local.LOCAL_TARGET_NAME) is None


def test_main_sync_local_target_and_factory(main):
    assert main.sync_local_target() is False
    assert main.fleet.get(local.LOCAL_TARGET_NAME) is None
    main._cfg.local_target_enabled = True
    assert main.sync_local_target() is True
    machine = main.fleet.get(local.LOCAL_TARGET_NAME)
    assert machine["channel"] == "local"
    assert isinstance(main.make_client(machine), local.LocalClient)
    main._cfg.local_target_enabled = False
    assert main.sync_local_target() is False
    assert main.fleet.get(local.LOCAL_TARGET_NAME) is None


async def test_local_exec_records_same_audit_fields(main, monkeypatch):
    main._cfg.local_target_enabled = True
    main.sync_local_target()

    async def fake_exec(self, cmd, timeout=30):
        return {"stdout": "ok\n", "stderr": "", "exit_code": 0}

    monkeypatch.setattr(local.LocalClient, "exec_command", fake_exec)
    result = await main.ops.exec(local.LOCAL_TARGET_NAME, "echo ok", actor="dashboard")
    assert result["ok"] is True and result["level"] == "ok"
    row = main.audit.tail(local.LOCAL_TARGET_NAME)[0]
    assert row["machine"] == local.LOCAL_TARGET_NAME
    assert row["actor"] == "dashboard"
    assert row["action"] == "exec"
    assert row["detail"] == "echo ok"
    assert row["level"] == "ok"


async def test_local_target_is_dashboard_only(main, monkeypatch):
    main._cfg.local_target_enabled = True
    main.sync_local_target()

    async def fake_exec(self, cmd, timeout=30):
        return {"stdout": "", "stderr": "", "exit_code": 0}

    monkeypatch.setattr(local.LocalClient, "exec_command", fake_exec)
    blocked = await main.ops.exec(local.LOCAL_TARGET_NAME, "echo ok", actor="ai:eco")
    assert blocked["ok"] is False
    assert blocked["error"] == texts.t("local_dashboard_only")
    # 危险命令仍走同一确认闸
    blocked = await main.ops.exec(local.LOCAL_TARGET_NAME, "rm -rf /", actor="dashboard")
    assert blocked["needs_confirm"] is True
    assert main.audit.tail(local.LOCAL_TARGET_NAME)[0]["action"] == "exec_blocked"


async def test_dashboard_toggle_mounts_and_unmounts(main):
    from MyServer.dashboard import DashboardIntegration

    dash = DashboardIntegration(main)

    class FakeRequest:
        def __init__(self, body):
            self._body = body

        async def json(self):
            return self._body

    result = await dash._api_config_save(FakeRequest({"local_target_enabled": True}))
    assert result["updated"] == 1
    assert main.fleet.get(local.LOCAL_TARGET_NAME) is not None
    result = await dash._api_config_save(FakeRequest({"local_target_enabled": False}))
    assert result["updated"] == 1
    assert main.fleet.get(local.LOCAL_TARGET_NAME) is None


async def test_public_overview_hides_local_target(main):
    from MyServer.dashboard import DashboardIntegration

    main._cfg.public_page = True
    main._cfg.local_target_enabled = True
    main.sync_local_target()
    data = await DashboardIntegration(main)._api_public_overview(None)
    assert all(machine["name"] != local.LOCAL_TARGET_NAME for machine in data["machines"])


async def test_ws_auth_gates_local_target(main):
    from MyServer.dashboard import DashboardIntegration

    dash = DashboardIntegration(main)
    dash.setup()
    token = dash._own_token()

    class FakeWebSocket:
        def __init__(self, machine_name):
            self.query_params = {"token": token, "machine": machine_name}

    assert await dash._ws_auth(FakeWebSocket(local.LOCAL_TARGET_NAME)) is False
    main._cfg.local_target_enabled = True
    main.sync_local_target()
    assert await dash._ws_auth(FakeWebSocket(local.LOCAL_TARGET_NAME)) is True


async def test_local_client_exec_roundtrip():
    client = local.LocalClient()
    result = await client.exec_command("echo myserver-local", timeout=10)
    assert result["exit_code"] == 0
    assert "myserver-local" in result["stdout"]
    await client.close()
