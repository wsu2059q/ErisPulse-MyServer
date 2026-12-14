"""聊天命令参数解析：@提及前缀不得混入机器名（群聊回归）。"""

from MyServer.commands import Menu, _reply_text


class FakeEvent:
    """最小事件替身：command 元数据 + alt_message（OneBot 群聊形态）。"""

    def __init__(self, alt, args=None, with_command=True):
        self.data = {"alt_message": alt}
        if with_command:
            self.data["command"] = {"name": "server.status", "args": list(args or [])}
        self.replies = []

    def get(self, key, default=None):
        return self.data.get(key, default)

    def get_message(self):
        return self.data.get("message", [])

    def get_alt_message(self):
        return self.data.get("alt_message", "")

    def get_platform(self):
        return "onebot11"

    def get_user_id(self):
        return "42"

    async def reply(self, text):
        self.replies.append(text)


def _add_machine(main, name):
    main.fleet.save({"name": name, "ip": "1.2.3.4", "port": 22,
                     "username": "root", "auth_type": "password", "password": "x"})


def _mock_client(main):
    class FakeClient:
        def __init__(self, machine):
            pass

        async def connect(self):
            return True

        async def collect_metrics(self):
            return {"cpu_percent": 12, "mem_percent": 34, "disk_percent": 56,
                    "load1": 0.2, "uptime_s": 3600, "hostname": "tx"}

        async def close(self):
            pass

    main.make_client = FakeClient


async def test_status_machine_name_ignores_mention_prefix(main):
    """群聊 @bot 后跟命令：机器名取框架 args，而不是整段原文。"""
    _add_machine(main, "腾讯云")
    _mock_client(main)
    event = FakeEvent("@小eris(=^ω^=)本喵承包此群 /server.status 腾讯云", ["腾讯云"])
    await Menu(main).show_status(event)
    assert event.replies and event.replies[0].startswith("🟢 腾讯云"), event.replies
    assert "/server.status" not in event.replies[0]


async def test_arg_prefers_framework_args(main):
    event = FakeEvent("@bot /server.status web-1 tok", ["web-1", "tok"])
    assert Menu(main)._arg(event) == "web-1 tok"


async def test_arg_fallback_strips_mention_and_command(main):
    event = FakeEvent("@bot /server.status 腾讯云", with_command=False)
    assert Menu(main)._arg(event) == "腾讯云"


async def test_status_without_arg_shows_usage(main):
    _add_machine(main, "腾讯云")
    event = FakeEvent("@bot /server.status", [])
    await Menu(main).show_status(event)
    assert event.replies and "腾讯云" in event.replies[0]
    assert "用法" in event.replies[0]


def test_reply_text_skips_mention_segment():
    reply = FakeEvent("@bot 腾讯云")
    reply.data["message"] = [
        {"type": "mention", "data": {"user_id": "1", "user_name": "bot"}},
        {"type": "text", "data": {"text": " 腾讯云 "}},
    ]
    assert _reply_text(reply) == "腾讯云"


def test_reply_text_falls_back_to_alt_message():
    reply = FakeEvent(" web-1 ")
    assert _reply_text(reply) == "web-1"
