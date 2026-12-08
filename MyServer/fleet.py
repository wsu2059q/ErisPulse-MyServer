"""机器注册表：增删改查、分组标签、批量目标解析、到期计算。

存储策略：启动时 ``awarm()`` 一次性异步读入内存，之后同步读 API 只碰内存；
写入先改内存、再由单一后台 flusher 异步落库——同步公共 API 不变，
但事件循环不再被同步存储调用阻塞。
"""

from __future__ import annotations

import asyncio
import datetime
import time

MACHINE_PREFIX = "mjj:machine:"
MACHINE_LIST_KEY = "mjj:machines"
STATUS_PREFIX = "mjj:status:"
SECRET_FIELDS = ("password", "private_key", "key_path")

VALID_AUTH = ("password", "key")


def days_until(expiry: str) -> int | None:
    """
    计算距到期日（YYYY-MM-DD）的剩余天数。

    :param expiry: [str] 到期日期文本
    :return: [int | None] 剩余天数（负数 = 已过期），缺失/非法返回 None
    """
    text = str(expiry or "").strip().replace("/", "-")
    if not text:
        return None
    try:
        expiry_date = datetime.date.fromisoformat(text[:10])
    except ValueError:
        return None
    today = datetime.date.today()
    return (expiry_date - today).days


def _running_loop():
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


class Fleet:
    """机器注册表（sdk.storage KV；内存读 + 异步写）。"""

    def __init__(self, storage):
        self.storage = storage
        self._warm = False
        self._machines: dict[str, dict] = {}
        self._statuses: dict[str, dict] = {}
        self._names_cache: list[str] = []
# 待落库写操作：key -> 值（None 表示删除）；单 flusher 顺序应用，避免乱序覆盖
        self._pending: dict[str, dict | None] = {}
        self._flush_task = None

    async def awarm(self) -> None:
        """启动预热：异步读入机器表与状态表；之后同步读一律走内存。"""
        st = self.storage
        if st is None:
            self._warm = True
            return
        try:
            names = await st.aget(MACHINE_LIST_KEY, [])
            names = [str(n) for n in names] if isinstance(names, list) else []
            machines: dict[str, dict] = {}
            statuses: dict[str, dict] = {}
            machine_keys = [f"{MACHINE_PREFIX}{n}" for n in names]
            status_keys = [f"{STATUS_PREFIX}{n}" for n in names]
            batch: dict = {}
            if hasattr(st, "aget_multi") and (machine_keys or status_keys):
                try:
                    batch = await st.aget_multi(machine_keys + status_keys) or {}
                except Exception:
                    batch = {}
            for name in names:
                key = f"{MACHINE_PREFIX}{name}"
                data = batch.get(key) if batch else await st.aget(key)
                if isinstance(data, dict):
                    machines[name] = dict(data)
                skey = f"{STATUS_PREFIX}{name}"
                status = batch.get(skey) if batch else await st.aget(skey)
                if isinstance(status, dict):
                    statuses[name] = dict(status)
            self._names_cache = names
            self._machines = machines
            self._statuses = statuses
        except Exception:
            pass
        finally:
            self._warm = True

    # ---------- 异步落库 ----------

    def _persist(self, key: str, value) -> None:
        st = self.storage
        if st is None:
            return
        loop = _running_loop()
        if loop is None or not hasattr(st, "aset"):
            try:
                if value is None:
                    st.delete(key)
                else:
                    st.set(key, value)
            except Exception:
                pass
            return
        self._pending[key] = value
        if self._flush_task is None or self._flush_task.done():
            self._flush_task = loop.create_task(self._aflush())

    async def _aflush(self) -> None:
        st = self.storage
        while self._pending:
            batch = self._pending
            self._pending = {}
            for key, value in batch.items():
                try:
                    if value is None:
                        await st.adelete(key)
                    else:
                        await st.aset(key, value)
                except Exception:
                    pass

    # ---------- 读写 ----------

    def save(self, machine: dict) -> bool:
        """
        保存机器（新增或更新）。

        :param machine: [dict] 至少含 name/ip/port/username/auth_type
        :return: [bool] 是否成功
        """
        name = str(machine.get("name") or "").strip()
        if not name:
            return False
        machine["name"] = name
        machine["updated_at"] = time.time()
        if "added_at" not in machine:
            machine["added_at"] = time.time()
        if self._warm:
            self._machines[name] = dict(machine)
            if name not in self._names_cache:
                self._names_cache.append(name)
                self._persist(MACHINE_LIST_KEY, list(self._names_cache))
            self._persist(f"{MACHINE_PREFIX}{name}", dict(machine))
            return True
        try:
            self.storage.set(f"{MACHINE_PREFIX}{name}", machine)
            names = self._names()
            if name not in names:
                names.append(name)
                self.storage.set(MACHINE_LIST_KEY, names)
        except Exception:
            return False
        return True

    def get(self, name: str) -> dict | None:
        """
        取单台机器（含凭据字段）。

        :param name: [str] 机器名
        :return: [dict | None] 机器字典，不存在返回 None
        """
        if self._warm:
            data = self._machines.get(name)
            return dict(data) if isinstance(data, dict) else None
        try:
            data = self.storage.get(f"{MACHINE_PREFIX}{name}") if self.storage else None
        except Exception:
            data = None
        return data if isinstance(data, dict) else None

    def delete(self, name: str) -> bool:
        """
        删除机器及其状态。

        :param name: [str] 机器名
        :return: [bool] 是否删除了机器
        """
        if self.get(name) is None:
            return False
        if self._warm:
            self._machines.pop(name, None)
            self._statuses.pop(name, None)
            if name in self._names_cache:
                self._names_cache.remove(name)
                self._persist(MACHINE_LIST_KEY, list(self._names_cache))
            self._persist(f"{MACHINE_PREFIX}{name}", None)
            self._persist(f"{STATUS_PREFIX}{name}", None)
            return True
        try:
            self.storage.delete(f"{MACHINE_PREFIX}{name}")
            self.storage.delete(f"{STATUS_PREFIX}{name}")
            names = self._names()
            if name in names:
                names.remove(name)
                self.storage.set(MACHINE_LIST_KEY, names)
        except Exception:
            return False
        return True

    def names(self) -> list[str]:
        """
        全部机器名。

        :return: [list[str]] 机器名列表
        """
        return self._names()

    def all(self, include_secrets: bool = False) -> list[dict]:
        """
        全部机器。

        :param include_secrets: [bool] 是否保留凭据字段 (默认: False)
        :return: [list[dict]] 机器列表，附最近状态 online
        """
        result = []
        for name in self._names():
            machine = self.get(name)
            if machine is None:
                continue
            machine["online"] = (self.status(name) or {}).get("online", False)
            if not include_secrets:
                machine = self.redact(machine)
            result.append(machine)
        return result

    def redact(self, machine: dict) -> dict:
        """
        剥离凭据字段的机器副本（API 返回用）。

        :param machine: [dict] 原始机器字典
        :return: [dict] 已剥凭据的副本
        """
        clean = dict(machine)
        for field in SECRET_FIELDS:
            if clean.get(field):
                clean[field] = "****"
        return clean

    def groups(self) -> dict[str, list[str]]:
        """
        分组视图：group 名 → 机器名列表（无分组的归 "default"）。

        :return: [dict[str, list[str]]] 分组映射
        """
        result: dict[str, list[str]] = {}
        for machine in self.all():
            group = str(machine.get("group") or "default")
            result.setdefault(group, []).append(machine["name"])
        return result

    def resolve_targets(self, spec: str) -> list[str]:
        """
        解析批量目标：逗号分隔的机器名或 group:组名。

        :param spec: [str] 如 "web-1,web-2" 或 "group:web"
        :return: [list[str]] 去重后的机器名列表
        """
        targets: list[str] = []
        for part in str(spec or "").split(","):
            part = part.strip()
            if not part:
                continue
            if part.startswith("group:"):
                targets.extend(self.groups().get(part[6:], []))
            elif self.get(part) is not None:
                targets.append(part)
        return list(dict.fromkeys(targets))

    def save_status(self, name: str, status: dict) -> None:
        """
        保存最近一次探测状态。

        :param name: [str] 机器名
        :param status: [dict] 含 online 与指标
        """
        status["checked_at"] = time.time()
        if self._warm:
            self._statuses[name] = dict(status)
            self._persist(f"{STATUS_PREFIX}{name}", dict(status))
            return
        try:
            self.storage.set(f"{STATUS_PREFIX}{name}", status)
        except Exception:
            pass

    def status(self, name: str) -> dict:
        """
        取最近一次探测状态。

        :param name: [str] 机器名
        :return: [dict] 状态字典，无记录返回空字典
        """
        if self._warm:
            data = self._statuses.get(name, {})
            return dict(data) if isinstance(data, dict) else {}
        try:
            data = self.storage.get(f"{STATUS_PREFIX}{name}", {}) if self.storage else {}
        except Exception:
            data = {}
        return data if isinstance(data, dict) else {}

    def stats(self) -> dict:
        """
        舰队统计。

        :return: [dict] {"total", "online", "offline"}
        """
        machines = self.all()
        online = sum(1 for m in machines if m.get("online"))
        return {"total": len(machines), "online": online, "offline": len(machines) - online}

    def _names(self) -> list[str]:
        """{!--< internal-use >!--} 机器名清单。"""
        if self._warm:
            return list(self._names_cache)
        try:
            data = self.storage.get(MACHINE_LIST_KEY, []) if self.storage else []
        except Exception:
            data = []
        return data if isinstance(data, list) else []
