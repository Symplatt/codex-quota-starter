"""Durable one-shot jobs; task execution never holds the quota engine lock."""

import hashlib
import json
import os
import queue
import subprocess
import tempfile
import threading
import time
import tomllib
import uuid
from pathlib import Path

from core import normalize, transient_connection_error
from rpc import RPC, configure_proxy, find_codex

EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra")
DEFAULT_MODELS = ["gpt-6-astra", "gpt-6.1-sol"]
MAX_CONTENT = 200_000


def windows_sandbox_mode(env):
    # Keep the user's Windows isolation backend when ignoring unrelated Codex
    # configuration. With no backend, Windows may reject every shell command.
    path = Path(env.get("CODEX_HOME", str(Path.home() / ".codex"))) / "config.toml"
    config = tomllib.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    mode = config.get("windows", {}).get("sandbox", "elevated")
    if mode not in ("elevated", "unelevated", "mxc"):
        raise ValueError("Windows 沙箱配置无效，请在官方 Codex 中完成沙箱设置")
    return mode


def task_environment():
    env = os.environ.copy()
    # Desktop session/runtime handles are not valid in a standalone CLI process.
    # Keep the login home, proxy and network restrictions, never credentials.
    for key in list(env):
        if key in ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL") or (
            key.startswith("CODEX_") and key not in ("CODEX_HOME", "CODEX_SANDBOX_NETWORK_DISABLED")
        ):
            env.pop(key, None)
    configure_proxy(env)
    return env


def execution_directories(body):
    values = body.get("directories", [body.get("cwd")])
    if not isinstance(values, list) or not 1 <= len(values) <= 50:
        raise ValueError("请选择 1 至 50 个执行目录")
    if any(not isinstance(v, str) or not v.strip() for v in values):
        raise ValueError("请选择执行目录；任务只能修改所选目录内的文件")
    return list(dict.fromkeys(str(absolute_path(v, directory=True)) for v in values))


def probe_windows_sandbox(task, env):
    mode = windows_sandbox_mode(env)
    modes = [mode] + (["mxc"] if mode == "elevated" else [])
    for backend in modes:
        result = subprocess.run(
            [
                find_codex(),
                "-c",
                "windows.sandbox=" + json.dumps(backend),
                "sandbox",
                "-P",
                ":workspace",
                "-C",
                task["cwd"],
                "cmd.exe",
                "/d",
                "/c",
                "exit 0",
            ],
            cwd=task["cwd"],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=45,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode == 0:
            return backend
        error = (result.stderr or result.stdout)[-2000:]
        # Probe only before submitting a task. MXC keeps Windows isolation and
        # the workspace policy; no retry of model work or full-access fallback.
        if backend != "elevated" or not any(
            t in error.lower() for t in ("helper_unknown_error", "setup refresh", "setup failed")
        ):
            break
    raise RuntimeError("Windows 沙箱初始化失败，任务未提交：" + error)


def foreground_window():
    if os.name != "nt":
        return 0
    import ctypes as ct
    from ctypes import wintypes as wt

    user = ct.WinDLL("user32")
    user.GetForegroundWindow.restype = wt.HWND
    return user.GetForegroundWindow() or 0


def choose_directories(owner=0):
    """Windows IFileOpenDialog supports selecting several folders in one visit."""
    import ctypes as ct
    from ctypes import wintypes as wt

    user = ct.WinDLL("user32")
    user.IsWindow.argtypes = [wt.HWND]
    if not owner or not user.IsWindow(owner):
        owner = foreground_window()

    class GUID(ct.Structure):
        _fields_ = [("data", ct.c_ubyte * 16)]

        def __init__(self, value):
            super().__init__()
            self.data[:] = uuid.UUID(value).bytes_le

    ole = ct.OleDLL("ole32")
    ole.CoTaskMemFree.argtypes = [ct.c_void_p]

    def invoke(ptr, index, types=(), args=(), result=ct.c_long):
        table = ct.cast(ptr, ct.POINTER(ct.POINTER(ct.c_void_p))).contents
        value = ct.WINFUNCTYPE(result, ct.c_void_p, *types)(table[index])(ptr, *args)
        if result == ct.c_long and value < 0:
            raise OSError(value, "无法打开目录选择窗口")
        return value

    dialog, items = ct.c_void_p(), ct.c_void_p()
    ole.CoInitializeEx(None, 2)
    try:
        hr = ole.CoCreateInstance(
            ct.byref(GUID("DC1C5A9C-E88A-4DDE-A5A1-60F82A20AEF7")),
            None,
            1,
            ct.byref(GUID("D57C7288-D4AD-4768-BE02-9D969532D960")),
            ct.byref(dialog),
        )
        if hr < 0:
            raise OSError(hr, "无法打开目录选择窗口")
        invoke(dialog, 9, (wt.DWORD,), (0x20 | 0x40 | 0x200 | 0x800,))
        invoke(dialog, 17, (wt.LPCWSTR,), ("选择执行目录（可多选）",))
        # Cancellation is a normal empty result, distinct from a picker failure.
        # An unowned dialog from the background HTTP process can open behind
        # the browser with its own Python taskbar entry. Own it by the window
        # that received the user's click so it stays above that browser.
        shown = invoke(dialog, 3, (wt.HWND,), (owner or None,), result=wt.DWORD)
        if shown == 0x800704C7:
            return []
        if shown & 0x80000000:
            raise OSError(shown, "无法打开目录选择窗口")
        invoke(dialog, 27, (ct.POINTER(ct.c_void_p),), (ct.byref(items),))
        count = wt.DWORD()
        invoke(items, 7, (ct.POINTER(wt.DWORD),), (ct.byref(count),))
        paths = []
        for index in range(count.value):
            item, name = ct.c_void_p(), ct.c_void_p()
            try:
                invoke(items, 8, (wt.DWORD, ct.POINTER(ct.c_void_p)), (index, ct.byref(item)))
                invoke(item, 5, (wt.DWORD, ct.POINTER(ct.c_void_p)), (0x80058000, ct.byref(name)))
                paths.append(ct.wstring_at(name))
            finally:
                if name.value:
                    ole.CoTaskMemFree(name)
                if item.value:
                    invoke(item, 2, result=wt.ULONG)
        return paths
    finally:
        if items.value:
            invoke(items, 2, result=wt.ULONG)
        if dialog.value:
            invoke(dialog, 2, result=wt.ULONG)
        ole.CoUninitialize()


def available_models(rpc):
    models, cursor, seen = [], None, set()
    while True:
        page = rpc.call("model/list", {"cursor": cursor, "limit": 100})
        models.extend(m for m in page["data"] if not m.get("hidden"))
        cursor = page.get("nextCursor")
        if not cursor:
            return models
        if cursor in seen:
            raise ValueError("模型目录分页重复")
        seen.add(cursor)


def absolute_path(value, *, directory=False):
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise ValueError("请输入完整路径")
    path = Path(value.strip()).expanduser()
    if not path.is_absolute():
        raise ValueError("请使用绝对路径")
    path = path.resolve()
    if directory:
        if not path.is_dir():
            raise ValueError("目录不存在，请先创建或选择已有目录")
    elif path.suffix.lower() != ".md":
        raise ValueError("任务文件必须是 .md 文档")
    return path


def read_markdown(path):
    path = absolute_path(path)
    if path.stat().st_size > MAX_CONTENT:
        raise ValueError("任务文档不能超过 200 KB")
    content = path.read_text(encoding="utf-8-sig")
    if not content.strip():
        raise ValueError("任务文档内容不能为空")
    return content


def choose_path(kind):
    """Run the native picker in a disposable process, outside HTTP/quota threads."""
    if kind not in ("directory", "directories", "open", "save"):
        raise ValueError("路径选择类型无效")
    script = """import sys, tkinter as tk
from tkinter import filedialog
root=tk.Tk(); root.withdraw(); root.attributes('-topmost', True)
kind=sys.argv[1]
options=dict(parent=root, title='选择任务目录' if kind=='directory' else '选择任务 MD 文档')
if kind=='directory': result=filedialog.askdirectory(**options)
elif kind=='open': result=filedialog.askopenfilename(**options,filetypes=[('Markdown','*.md')])
else: result=filedialog.asksaveasfilename(**options,defaultextension='.md',filetypes=[('Markdown','*.md')])
print(result); root.destroy()
"""
    import sys

    if kind == "directories":
        script = "import sys,json; sys.path.insert(0,sys.argv[2]); from tasks import choose_directories; print(json.dumps(choose_directories(int(sys.argv[3]))))"
    owner = foreground_window()
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", script, kind, str(Path(__file__).parent), str(owner)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=180,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode:
        raise RuntimeError("无法打开路径选择窗口，请手动填写完整路径")
    return json.loads(result.stdout) if kind == "directories" else result.stdout.strip()


class QuotaNotFull(RuntimeError):
    pass


class TaskRunner:
    def __init__(self, rpc_factory=RPC, popen=subprocess.Popen):
        self.rpc_factory, self.popen = rpc_factory, popen

    def preflight(self, task):
        rpc, deadline = None, time.time() + 60
        try:
            for attempt in range(5):
                try:
                    if rpc is None:
                        rpc = self.rpc_factory(Path(task["cwd"]), deadline=deadline)
                    account = rpc.account()
                    raw = rpc.limits()
                    break
                except Exception as exc:
                    if (
                        not transient_connection_error(exc)
                        or attempt == 4
                        or time.time() + 10 >= deadline
                    ):
                        raise
                    if rpc is not None and (
                        isinstance(exc, (TimeoutError, ConnectionError)) or not rpc.is_alive()
                    ):
                        rpc.close()
                        rpc = None
                    # Retry only read-only preflight, never a submitted task.
                    time.sleep(10)
            identity = account.get("email") or raw.get("accountId")
            if (
                not identity
                or hashlib.sha256(identity.encode()).hexdigest()[:24] != task["account"]
            ):
                raise ValueError("账户与创建任务时不一致，请使用原账户登录")
            snap = normalize(raw)
            if snap["plan"] not in (None, "plus"):
                raise ValueError("任务仅使用已验证的 Plus 订阅")
            if task["mode"] == "quota" and snap["primary"]["usedPercent"] != 0:
                raise QuotaNotFull("五小时额度尚未回满，继续等待")
            if snap["blocked"]:
                raise ValueError("额度受限，本次任务未发送")
            models = available_models(rpc)
            model = next(
                (m for m in models if m["model"] == task["model"] and not m.get("hidden")), None
            )
            if not model:
                raise ValueError("本机 Codex 未提供此模型：" + task["model"])
            supported = [e["reasoningEffort"] for e in model["supportedReasoningEfforts"]]
            if task["effort"] not in supported:
                raise ValueError("该模型不支持所选推理强度，可用：" + " / ".join(supported))
            execution_directories(task)
            if os.name == "nt":
                task["sandboxBackend"] = probe_windows_sandbox(task, task_environment())
            if rpc.account() != account:
                raise ValueError("发送前账户发生变化，任务已停止")
        finally:
            if rpc is not None:
                rpc.close()

    @staticmethod
    def terminate(proc):
        if proc.poll() is not None:
            return
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        else:
            proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

    def run(self, task, update, cancelled):
        env = task_environment()
        args = [
            find_codex(),
            "--no-daemon",
            "exec",
            "--ignore-user-config",
            "--json",
            "--color",
            "never",
            "--skip-git-repo-check",
            "-C",
            task["cwd"],
            "-m",
            task["model"],
        ]
        for directory in task.get("directories", [task["cwd"]])[1:]:
            args.extend(["--add-dir", directory])
        for setting in (
            'model_provider="openai"',
            'forced_login_method="chatgpt"',
            'approval_policy="never"',
            'service_tier="default"',
            'default_permissions=":workspace"',
            "features.respect_system_proxy=false",
            "features.system_proxy_fallback=false",
            "model_reasoning_effort=" + json.dumps(task["effort"]),
        ):
            args.extend(["-c", setting])
        if os.name == "nt":
            args.extend(
                [
                    "-c",
                    "windows.sandbox="
                    + json.dumps(task.get("sandboxBackend") or windows_sandbox_mode(env)),
                ]
            )
        schema = {
            "type": "object",
            "properties": {
                "taskStatus": {"type": "string", "enum": ["completed", "failed"]},
                "summary": {"type": "string"},
            },
            "required": ["taskStatus", "summary"],
            "additionalProperties": False,
        }
        schema_temp = tempfile.TemporaryDirectory(prefix="quota-task-schema-")
        schema_path = Path(schema_temp.name) / "result.json"
        schema_path.write_text(json.dumps(schema), encoding="utf-8")
        args.extend(["--output-schema", str(schema_path)])
        args.append("-")
        try:
            proc = self.popen(
                args,
                cwd=task["cwd"],
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            schema_temp.cleanup()
            raise
        events, errors = queue.Queue(maxsize=256), []
        reader_stop = threading.Event()

        def read_events():
            try:
                for line in proc.stdout:
                    while not reader_stop.is_set():
                        try:
                            events.put(line, timeout=0.5)
                            break
                        except queue.Full:
                            continue
                    if reader_stop.is_set():
                        return
            finally:
                if not reader_stop.is_set():
                    events.put(None)

        def read_errors():
            for line in proc.stderr:
                errors.append(line)
                del errors[:-20]

        threading.Thread(target=read_events, daemon=True).start()
        threading.Thread(target=read_errors, daemon=True).start()
        result, completed, failure, report = "", False, None, None
        deadline = time.monotonic() + 86400
        try:
            proc.stdin.write(
                task["content"] + "\n\n"
                "执行完毕后按指定 JSON 格式报告实际结果。只有任务要求全部完成才将 taskStatus 设为 completed；"
                "权限拦截、命令无法执行或任务未完成必须设为 failed，并在 summary 说明原因。"
                "不要将仅回复消息或会话结束当作任务完成。summary 使用自然语言，包含完整成果。"
            )
            proc.stdin.close()
            while True:
                if cancelled():
                    raise InterruptedError("任务已中断；已产生的文件修改请在工作目录检查")
                if time.monotonic() > deadline:
                    raise TimeoutError("执行超过 24 小时，结果未知，未自动重试")
                try:
                    line = events.get(timeout=0.5)
                except queue.Empty:
                    continue
                if line is None:
                    break
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                kind = event.get("type")
                if kind == "thread.started":
                    update(threadId=event.get("thread_id"), progress="正在执行")
                elif kind in ("item.started", "item.updated", "item.completed"):
                    item = event.get("item", {})
                    label = {
                        "command_execution": "正在执行命令",
                        "file_change": "正在修改文件",
                        "reasoning": "正在思考",
                        "agent_message": "正在生成回复",
                    }.get(item.get("type"))
                    if label:
                        update(progress=label)
                    if kind == "item.completed" and item.get("type") == "agent_message":
                        text = item.get("text", "")
                        try:
                            candidate = json.loads(text)
                            if (
                                isinstance(candidate, dict)
                                and candidate.get("taskStatus") in ("completed", "failed")
                                and isinstance(candidate.get("summary"), str)
                            ):
                                report = candidate
                                text = candidate["summary"]
                        except ValueError:
                            pass
                        result = (result + text + "\n")[-200_000:]
                        update(result=result)
                elif kind == "turn.completed":
                    completed = True
                    failure = None
                    update(progress="任务已完成", usage=event.get("usage"))
                elif kind in ("turn.failed", "error"):
                    failure = str(
                        event.get("error", {}).get("message")
                        if isinstance(event.get("error"), dict)
                        else event.get("message") or event.get("error") or "Codex 执行失败"
                    )
            code = proc.wait(timeout=10)
            if failure or code != 0 or not completed:
                raise RuntimeError(
                    failure
                    or ("".join(errors)[-2000:] if code else "")
                    or "未收到完成确认，结果未知，未自动重试"
                )
            if not report:
                raise RuntimeError("未收到任务结果报告，结果未知，未自动重试")
            if report["taskStatus"] != "completed":
                raise RuntimeError(report["summary"] or "Codex 报告任务未完成")
            return result
        finally:
            reader_stop.set()
            self.terminate(proc)
            for stream in (proc.stdout, proc.stderr):
                stream.close()
            schema_temp.cleanup()
