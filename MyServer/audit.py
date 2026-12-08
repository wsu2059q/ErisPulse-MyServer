"""审计记录：敏感操作落库与检索。

写入先入内存队列、由单 flusher 异步落库；同步 ``record()`` 调用点不变，
但事件循环不再被同步存储调用阻塞。异步上下文查列表用 ``atail()``。
"""

from __future__ import annotations

import asyncio
import hashlib
import time

AUDIT_TABLE = "myserver_audit"
_SCHEMA = {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "ts": "REAL NOT NULL",
    "machine": "TEXT NOT NULL",
    "actor": "TEXT NOT NULL",
    "action": "TEXT NOT NULL",
    "detail": "TEXT",
    "level": "TEXT",
    "digest": "TEXT",
}


class AuditLog:
    """审计日志（sdk.storage 单表）。"""

    def __init__(self, storage):
        self.storage = storage
        self._initialized = False
        self._pending: list[dict] = []
        self._flush_task = None

    def _ensure_table(self):
        """{!--< internal-use >!--} 惰性建表（同步路径兜底）。"""
        if self._initialized:
            return
        try:
            if not self.storage.HasTable(AUDIT_TABLE):
                self.storage.CreateTable(AUDIT_TABLE, dict(_SCHEMA))
            self._initialized = True
        except Exception:
            pass

    def record(self, machine: str, actor: str, action: str, detail: str = "",
               level: str = "ok") -> None:
        """
        落一条审计。

        :param machine: [str] 机器名
        :param actor: [str] 操作者标识（chat:onebot11:uid / dashboard / ai:eco）
        :param action: [str] 动作（exec/confirm/session/upload/download）
        :param detail: [str] 命令或路径文本
        :param level: [str] 危险级 ok/warn/confirm
        """
        st = self.storage
        if st is None:
            return
        row = {
            "ts": time.time(),
            "machine": str(machine or ""),
            "actor": str(actor or ""),
            "action": str(action or ""),
            "detail": str(detail or "")[:2000],
            "level": str(level or "ok"),
            "digest": hashlib.sha256(str(detail or "").encode()).hexdigest()[:12],
        }
        if not hasattr(st, "aHasTable"):
            self._ensure_table()
            try:
                st.Table(AUDIT_TABLE).Insert(row).Execute()
            except Exception:
                pass
            return
        self._pending.append(row)
        if len(self._pending) > 5000:
            del self._pending[:1000]
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._flush_task is None or self._flush_task.done():
            self._flush_task = loop.create_task(self._aflush())

    async def _aflush(self) -> None:
        st = self.storage
        while self._pending:
            batch, self._pending = self._pending, []
            try:
                if not await st.aHasTable(AUDIT_TABLE):
                    await st.aCreateTable(AUDIT_TABLE, dict(_SCHEMA))
            except Exception:
                pass
            for row in batch:
                try:
                    await st.Table(AUDIT_TABLE).Insert(row).aExecute()
                except Exception:
                    pass

    def tail(self, machine: str = "", limit: int = 20) -> list[dict]:
        """
        最近审计（新在前；同步，仅脚本/测试用，异步上下文请 await atail）。

        :param machine: [str] 机器名过滤，空 = 全部 (默认: "")
        :param limit: [int] 条数上限 (默认: 20)
        :return: [list[dict]] 审计行
        """
        self._ensure_table()
        try:
            query = self.storage.Table(AUDIT_TABLE).Select("*").ToDict()
            if machine:
                rows = (query.Where("machine = ?", machine)
                        .OrderBy("ts", desc=True).Limit(int(limit)).Execute())
            else:
                rows = query.OrderBy("ts", desc=True).Limit(int(limit)).Execute()
            return rows if rows else []
        except Exception:
            return []

    async def atail(self, machine: str = "", limit: int = 20) -> list[dict]:
        """最近审计（异步）：面板/命令等异步上下文用这个。"""
        st = self.storage
        if st is None or not hasattr(st, "aHasTable"):
            return self.tail(machine, limit)
        try:
            if not await st.aHasTable(AUDIT_TABLE):
                return []
            query = st.Table(AUDIT_TABLE).Select("*").ToDict()
            if machine:
                rows = await (query.Where("machine = ?", machine)
                              .OrderBy("ts", desc=True).Limit(int(limit)).aExecute())
            else:
                rows = await query.OrderBy("ts", desc=True).Limit(int(limit)).aExecute()
            return rows if rows else []
        except Exception:
            return []

    def cleanup(self, retention_days: int = 30) -> None:
        """
        清理超期审计。

        :param retention_days: [int] 保留天数 (默认: 30)
        """
        self._ensure_table()
        try:
            cutoff = time.time() - retention_days * 86400
            self.storage.Table(AUDIT_TABLE).Delete().Where("ts < ?", cutoff).Execute()
        except Exception:
            pass
