"""本机执行通道：LocalClient 与 SSHClient 接口一致，供 ops/monitor/终端/文件复用。

本机目标以虚拟机器形式挂载（Fleet.set_virtual），不落存储、不携带凭据；
命令执行走与远程相同的 ServerOps.exec 审计路径。
"""

from __future__ import annotations

import asyncio
import os
import platform
import shlex
import shutil
import signal
import tempfile

from .ssh import METRICS_SCRIPT, parse_metrics
from .utils import format_size

# 本机目标保留名：由设置页开关控制是否挂载，任何用户机器不得占用
LOCAL_TARGET_NAME = "local"
LOCAL_CHANNEL = "local"
# 单次执行回传的 stdout/stderr 上限（字节），超出保留尾部
LOCAL_OUTPUT_LIMIT = 262144
# 本机指标采集超时（秒）
LOCAL_METRICS_TIMEOUT = 15
# 本机交互终端默认 shell（POSIX 无 $SHELL 时）
LOCAL_SHELL_FALLBACK = "/bin/sh"


class _LocalStdin:
    """交互进程的写入口（管道或伪终端）。"""

    def __init__(self, owner: "LocalProcess"):
        self._owner = owner

    def write(self, data) -> None:
        """
        写入终端输入。

        :param data: [str | bytes] 输入内容
        """
        payload = data if isinstance(data, (bytes, bytearray)) else str(data).encode("utf-8", "ignore")
        owner = self._owner
        if owner._master_fd is not None:
            try:
                os.write(owner._master_fd, payload)
            except OSError:
                pass
        elif owner._proc.stdin is not None:
            owner._proc.stdin.write(payload)

    async def drain(self) -> None:
        """等待管道写入缓冲区清空（伪终端模式无缓冲）。"""
        owner = self._owner
        if owner._master_fd is None and owner._proc.stdin is not None:
            await owner._proc.stdin.drain()


class _LocalStdout:
    """交互进程的读出口（按块读出）。"""

    def __init__(self, owner: "LocalProcess"):
        self._owner = owner

    async def read(self, n: int = 65536) -> bytes:
        """
        读取至多 n 字节；进程结束返回空字节串。

        :param n: [int] 单次上限字节数 (默认: 65536)
        :return: [bytes] 输出块
        """
        owner = self._owner
        chunk = await owner._chunks.get()
        if len(chunk) > n:
            owner._chunks.put_nowait(chunk[n:])
            return chunk[:n]
        return chunk

    def at_eof(self) -> bool:
        """进程是否已退出。"""
        return self._owner._proc.returncode is not None


class LocalProcess:
    """本地交互进程（POSIX 伪终端 / 其余平台管道），WS 终端直接复用。"""

    def __init__(self, proc, master_fd: int | None = None):
        self._proc = proc
        self._master_fd = master_fd
        self._chunks: asyncio.Queue[bytes] = asyncio.Queue()
        self._pump_task = None
        self._closed = False
        self.stdin = _LocalStdin(self)
        self.stdout = _LocalStdout(self)

    @classmethod
    async def spawn(cls, command: str) -> "LocalProcess":
        """
        启动交互进程并接管输出。

        :param command: [str] shell 命令
        :return: [LocalProcess] 进程包装
        """
        if os.name == "posix":
            import pty

            master, slave = pty.openpty()
            proc = await asyncio.create_subprocess_shell(
                command, stdin=slave, stdout=slave, stderr=slave,
                preexec_fn=os.setsid, close_fds=True)
            os.close(slave)
            obj = cls(proc, master)
            loop = asyncio.get_running_loop()

            def on_readable() -> None:
                try:
                    data = os.read(master, 65536)
                except OSError:
                    data = b""
                if not data:
                    try:
                        loop.remove_reader(master)
                    except Exception:
                        pass
                    obj._chunks.put_nowait(b"")
                    return
                obj._chunks.put_nowait(data)

            loop.add_reader(master, on_readable)
            return obj
        proc = await asyncio.create_subprocess_shell(
            command, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        obj = cls(proc)

        async def pump() -> None:
            while True:
                data = await proc.stdout.read(65536)
                await obj._chunks.put(data or b"")
                if not data:
                    break

        obj._pump_task = asyncio.ensure_future(pump())
        return obj

    def change_terminal_size(self, cols: int, rows: int) -> None:
        """
        调整伪终端窗口大小（管道模式忽略）。

        :param cols: [int] 列数
        :param rows: [int] 行数
        """
        if self._master_fd is None:
            return
        try:
            import fcntl
            import struct
            import termios

            fcntl.ioctl(self._master_fd, termios.TIOCSWINSZ,
                        struct.pack("HHHH", max(2, rows), max(2, cols), 0, 0))
        except Exception:
            pass

    def terminate(self) -> None:
        """终止进程及其子进程组（幂等）。"""
        if self._closed:
            return
        self._closed = True
        if self._master_fd is not None:
            try:
                asyncio.get_event_loop().remove_reader(self._master_fd)
            except Exception:
                pass
        if self._pump_task is not None:
            self._pump_task.cancel()
            self._pump_task = None
        try:
            if os.name == "posix":
                os.killpg(os.getpgid(self._proc.pid), signal.SIGTERM)
            else:
                self._proc.terminate()
        except Exception:
            pass
        if self._master_fd is not None:
            try:
                os.close(self._master_fd)
            except Exception:
                pass
            self._master_fd = None


class LocalClient:
    """本机 shell 通道（不建立网络连接，执行不携带凭据）。"""

    channel = LOCAL_CHANNEL
    is_local = True

    def __init__(self, machine_name: str = LOCAL_TARGET_NAME):
        self.name = machine_name
        self._connected = False
        self._processes: set[LocalProcess] = set()

    async def connect(self) -> bool:
        """本机通道无握手，直接标记可用。"""
        self._connected = True
        return True

    @property
    def connected(self) -> bool:
        """[bool] 当前通道是否可用。"""
        return self._connected

    def interactive_command(self) -> str:
        """交互终端的启动命令：Windows 用 COMSPEC，其余用 $SHELL。"""
        if os.name == "nt":
            return os.environ.get("COMSPEC") or "cmd.exe"
        return os.environ.get("SHELL") or LOCAL_SHELL_FALLBACK

    async def create_process(self, command: str = "", term_type: str = "xterm-256color",
                             term_size: tuple = (120, 30)) -> LocalProcess:
        """
        启动交互进程。

        :param command: [str] 启动命令，空 = interactive_command()
        :param term_type: [str] 终端类型（保留参数，与 SSHClient 对齐）
        :param term_size: [tuple] 初始窗口 (cols, rows)
        :return: [LocalProcess] 进程包装
        """
        process = await LocalProcess.spawn(command or self.interactive_command())
        process.change_terminal_size(int(term_size[0]), int(term_size[1]))
        self._processes.add(process)
        return process

    async def close(self) -> None:
        """结束全部跟踪的本地进程并标记通道关闭。"""
        for process in list(self._processes):
            try:
                process.terminate()
            except Exception:
                pass
        self._processes.clear()
        self._connected = False

    async def exec_command(self, cmd: str, timeout: int = 30) -> dict:
        """
        本机执行单条命令。

        :param cmd: [str] 命令文本
        :param timeout: [int] 超时秒数 (默认: 30)
        :return: [dict] stdout / stderr / exit_code；超时 exit_code=-1 且带 timed_out=True
        """
        proc = await asyncio.create_subprocess_shell(
            str(cmd), stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=(os.name == "posix"))
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            _kill(proc)
            try:
                await proc.wait()
            except Exception:
                pass
            return {"stdout": "", "stderr": "timeout", "exit_code": -1, "timed_out": True}
        return {
            "stdout": _clip(stdout),
            "stderr": _clip(stderr),
            "exit_code": proc.returncode,
        }

    async def exec_script(self, script: str, timeout: int = 120) -> dict:
        """
        多行脚本执行：落临时文件后由本机 shell 执行，结束清理。

        :param script: [str] 脚本内容
        :param timeout: [int] 超时秒数 (默认: 120)
        :return: [dict] 同 exec_command
        """
        suffix = ".cmd" if os.name == "nt" else ".sh"
        fd, path = tempfile.mkstemp(prefix="myserver_local_", suffix=suffix)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(script)
            runner = f'cmd /c "{path}"' if os.name == "nt" else f"sh {shlex.quote(path)}"
            return await self.exec_command(runner, timeout=timeout)
        finally:
            try:
                os.unlink(path)
            except Exception:
                pass

    async def collect_metrics(self) -> dict:
        """
        采集本机指标：POSIX 复用远端采集脚本，缺项由解释器内建补齐。

        :return: [dict] 与 parse_metrics 相同字段结构
        """
        if os.name == "posix":
            result = await self.exec_command(METRICS_SCRIPT, timeout=LOCAL_METRICS_TIMEOUT)
            metrics = parse_metrics(result.get("stdout", ""))
            if metrics.get("hostname"):
                return metrics
        return _platform_metrics()

    async def check_alive(self) -> bool:
        """探活：本机进程始终可达。"""
        return True

    # ---------- 文件 ----------

    async def upload(self, local_path: str, remote_path: str, max_mb: int = 100) -> dict:
        """
        本机文件复制（语义同 SFTP 上传）。

        :param local_path: [str] 源文件路径
        :param remote_path: [str] 目标路径
        :param max_mb: [int] 体积上限 MB (默认: 100)
        :return: [dict] size（字节）、size_text
        :raises ValueError: 超出体积上限
        """
        size = os.path.getsize(local_path)
        if size > max_mb * 1024 * 1024:
            raise ValueError(f"file exceeds {max_mb} MB limit ({format_size(size)})")
        shutil.copyfile(local_path, remote_path)
        return {"size": size, "size_text": format_size(size)}

    async def download(self, remote_path: str, local_path: str, max_mb: int = 100) -> dict:
        """
        本机文件复制（语义同 SFTP 下载）。

        :param remote_path: [str] 源文件路径
        :param local_path: [str] 目标路径
        :param max_mb: [int] 体积上限 MB (默认: 100)
        :return: [dict] size（字节）、size_text
        :raises ValueError: 超出体积上限
        """
        size = os.path.getsize(remote_path)
        if size > max_mb * 1024 * 1024:
            raise ValueError(f"file exceeds {max_mb} MB limit ({format_size(size)})")
        shutil.copyfile(remote_path, local_path)
        return {"size": size, "size_text": format_size(size)}

    async def list_dir(self, remote_path: str = ".") -> list:
        """
        本机目录列表。

        :param remote_path: [str] 目录路径 (默认: ".")
        :return: [list] [{name, is_dir, size, mtime}]
        """
        entries = []
        with os.scandir(remote_path) as iterator:
            for entry in iterator:
                try:
                    stat = entry.stat()
                    is_dir = entry.is_dir()
                    size = 0 if is_dir else stat.st_size
                    mtime = stat.st_mtime
                except OSError:
                    continue
                entries.append({"name": entry.name, "is_dir": is_dir,
                                "size": size, "mtime": mtime})
        entries.sort(key=lambda item: (not item["is_dir"], item["name"].lower()))
        return entries

    async def read_text(self, remote_path: str, max_bytes: int = 262144) -> str:
        """
        读取本机文本文件。

        :param remote_path: [str] 文件路径
        :param max_bytes: [int] 体积上限字节 (默认: 262144)
        :return: [str] 文件文本
        :raises ValueError: 超限或二进制文件
        """
        with open(remote_path, "rb") as handle:
            data = handle.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError("文件超过在线编辑上限（256 KB）")
        if b"\x00" in data:
            raise ValueError("二进制文件不支持在线编辑")
        return data.decode("utf-8", "replace")

    async def write_text(self, remote_path: str, text: str) -> dict:
        """
        写回本机文本文件。

        :param remote_path: [str] 文件路径
        :param text: [str] 文件内容
        :return: [dict] size（字节）
        """
        data = text.encode("utf-8")
        with open(remote_path, "wb") as handle:
            handle.write(data)
        return {"size": len(data)}

    async def mkdir(self, remote_path: str) -> None:
        """
        创建本机目录。

        :param remote_path: [str] 目录路径
        """
        os.mkdir(remote_path)

    async def rename(self, old_path: str, new_path: str) -> None:
        """
        重命名 / 移动。

        :param old_path: [str] 原路径
        :param new_path: [str] 新路径
        """
        os.rename(old_path, new_path)

    async def delete(self, remote_path: str, is_dir: bool = False) -> None:
        """
        删除本机文件或目录（目录递归删除）。

        :param remote_path: [str] 目标路径
        :param is_dir: [bool] 是否目录
        """
        if is_dir:
            shutil.rmtree(remote_path, ignore_errors=False)
        else:
            os.remove(remote_path)


def _clip(data: bytes) -> str:
    """{!--< internal-use >!--} 解码并保留尾部。"""
    if len(data) > LOCAL_OUTPUT_LIMIT:
        data = data[-LOCAL_OUTPUT_LIMIT:]
    return data.decode("utf-8", "replace")


def _kill(proc) -> None:
    """{!--< internal-use >!--} 结束进程组。"""
    try:
        if os.name == "posix":
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        else:
            proc.kill()
    except Exception:
        pass


def _platform_metrics() -> dict:
    """{!--< internal-use >!--} 解释器内建指标（无 /proc 平台兜底）。"""
    metrics = {
        "hostname": platform.node(),
        "os": f"{platform.system()} {platform.release()}".strip(),
        "kernel": platform.version(),
        "uptime_s": None,
        "cpu_cores": os.cpu_count(),
        "cpu_percent": None,
        "load1": None, "load5": None, "load15": None,
        "mem_percent": None, "mem_used_text": "", "mem_total_text": "",
        "disk_percent": None, "disk_used_text": "", "disk_total_text": "",
        "net_rx_bytes": None, "net_tx_bytes": None, "tcp": None,
    }
    try:
        usage = shutil.disk_usage(os.path.abspath(os.sep))
        if usage.total:
            metrics["disk_percent"] = round(usage.used / usage.total * 100, 1)
            metrics["disk_used_text"] = format_size(usage.used)
            metrics["disk_total_text"] = format_size(usage.total)
    except Exception:
        pass
    try:
        load = os.getloadavg()
        metrics["load1"], metrics["load5"], metrics["load15"] = load
    except (AttributeError, OSError):
        pass
    try:
        with open("/proc/meminfo", encoding="utf-8", errors="ignore") as handle:
            info = {}
            for line in handle:
                parts = line.split()
                if len(parts) >= 2 and parts[0].endswith(":"):
                    info[parts[0][:-1]] = float(parts[1])
        total = info.get("MemTotal")
        avail = info.get("MemAvailable")
        if total and avail is not None:
            used = max(0.0, total - avail)
            metrics["mem_percent"] = round(used / total * 100, 1)
            metrics["mem_used_text"] = format_size(used * 1024)
            metrics["mem_total_text"] = format_size(total * 1024)
    except Exception:
        pass
    try:
        with open("/proc/uptime", encoding="utf-8", errors="ignore") as handle:
            metrics["uptime_s"] = float(handle.read().split()[0])
    except Exception:
        pass
    return metrics
