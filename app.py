"""Loopback-only dashboard + background scheduler (Python 3.11+, standard library)."""

import argparse
import errno
import json
import os
import secrets
import socket
import sqlite3
import subprocess
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from core import Engine, Store
from http_support import load_assets, read_json_object
from quota_statistics import Statistics
from schedule_queue import ScheduleQueue
from task_api import handle_task_request
from tasks import TaskScheduler
from version import VERSION
from windows_settings import Autostart

ROOT = Path(__file__).resolve().parent


def create_server(engine, host="127.0.0.1", port=31026, startup=None, tasks=None):
    csrf = secrets.token_urlsafe(32)
    startup = startup or Autostart(ROOT)
    tasks = tasks or TaskScheduler(engine.store)
    schedule_queue = ScheduleQueue(engine)
    statistics = Statistics(engine.store)
    assets = load_assets(ROOT)
    origin = f"http://127.0.0.1:{port}"
    page = (ROOT / "ui.html").read_text(encoding="utf-8").replace("__CSRF__", csrf)
    help_page = (ROOT / "help.html").read_text(encoding="utf-8").replace("__VERSION__", VERSION)
    help_content = help_page.split("</header>", 1)[1].split("</main>", 1)[0]
    page = page.replace("__HELP_CONTENT__", help_content)

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(10)

        def log_message(self, *_):
            pass

        def send(self, status, body, content_type="application/json; charset=utf-8"):
            if isinstance(body, str):
                body = body.encode("utf-8")
            elif not isinstance(body, bytes):
                body = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'",
            )
            self.end_headers()
            try:
                self.wfile.write(body)
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                pass

        def read_object(self, limit, error):
            if self.headers.get("Transfer-Encoding") is not None:
                raise ValueError(error)
            return read_json_object(self.rfile, self.headers.get("Content-Length"), limit, error)

        def host_ok(self):
            return self.headers.get("Host") == f"127.0.0.1:{port}"

        def do_GET(self):
            if not self.host_ok():
                return self.send(403, {"error": "Host rejected"})
            if self.path == "/":
                return self.send(200, page, "text/html; charset=utf-8")
            if self.path == "/help":
                return self.send(200, help_page, "text/html; charset=utf-8")
            if self.path in assets:
                body, content_type = assets[self.path]
                return self.send(200, body, content_type)
            if self.path == "/api/tasks":
                return self.send(200, tasks.snapshot())
            if self.path == "/api/statistics/export":
                try:
                    return self.send(200, statistics.export())
                except ValueError as exc:
                    return self.send(400, {"error": str(exc)})
            if self.path == "/api/session":
                if (
                    self.headers.get("X-Quota-Session") != "refresh"
                    or self.headers.get("Origin") not in (None, origin)
                    or self.headers.get("Sec-Fetch-Site") == "cross-site"
                ):
                    return self.send(403, {"error": "请求来源校验失败"})
                return self.send(200, {"token": csrf})
            if self.path == "/api/status":
                state = engine.store.get_many(
                    {
                        "paused": False,
                        "pollWhilePaused": False,
                        "delayErrorBanner": False,
                        "autoFill": False,
                        "scheduleNotice": None,
                        "current": None,
                    }
                )
                connection = engine.connection()
                return self.send(
                    200,
                    {
                        "service": "quota-starter",
                        "version": VERSION,
                        "installationPath": str(ROOT),
                        "status": engine.status,
                        "busy": engine.lock.locked() or bool(engine.read_requested),
                        "phase": engine.phase,
                        "linked": engine.linked,
                        "paused": state["paused"],
                        "pollWhilePaused": state["pollWhilePaused"],
                        "autoFill": state["autoFill"],
                        "delayErrorBanner": state["delayErrorBanner"],
                        "connection": connection,
                        "scheduleNotice": state["scheduleNotice"],
                        "scheduleQueue": schedule_queue.status(),
                        "current": state["current"],
                        "nextPoll": (
                            engine.next_poll
                            if engine.polling_enabled() and not connection.get("stopped")
                            else None
                        ),
                        "autostart": startup.apply("status"),
                        "timing": engine.timing(),
                        "attempts": engine.store.recent("attempts", 10),
                        "triggers": engine.store.trigger_history(),
                        "quotaHistory": engine.store.quota_history(compact=True),
                        "quotaFills": statistics.fills(),
                        "activity": engine.store.activity(),
                        "events": engine.store.recent("events", 30),
                    },
                )
            return self.send(404, {"error": "Not found"})

        def do_POST(self):
            if not self.host_ok() or self.headers.get("Origin") != origin:
                return self.send(403, {"error": "请求来源校验失败，请从本机软件页面操作"})
            if not secrets.compare_digest(self.headers.get("X-Quota-Token", ""), csrf):
                return self.send(
                    403, {"code": "stale_session", "error": "页面连接凭据已过期，请刷新页面后重试"}
                )
            if self.path.startswith("/api/tasks/"):
                try:
                    body = self.read_object(850_000, "任务数据格式或大小无效")
                    status, response = handle_task_request(
                        tasks, self.path.removeprefix("/api/tasks/"), body
                    )
                    return self.send(status, response)
                except (ValueError, TypeError, UnicodeError, OSError) as exc:
                    return self.send(400, {"error": str(exc)})
                except (RuntimeError, subprocess.TimeoutExpired) as exc:
                    return self.send(409, {"error": str(exc)})
            if self.path in (
                "/api/statistics/import",
                "/api/statistics/fill",
                "/api/statistics/fill-all",
            ):
                try:
                    body = self.read_object(8_000_000, "统计数据格式无效或超过 8 MB")
                    if self.path.endswith("/fill-all"):
                        return self.send(200, statistics.fill_all(body.get("account")))
                    return self.send(
                        200, statistics.apply(body, fill_only=self.path.endswith("/fill"))
                    )
                except (ValueError, TypeError, UnicodeError) as exc:
                    return self.send(400, {"error": str(exc)})
                except sqlite3.Error:
                    return self.send(503, {"error": "统计数据暂时无法保存，请稍后重试"})
            if self.path == "/api/installation/open":
                # Resolve the backend's own directory; never accept a path from the browser.
                try:
                    os.startfile(str(ROOT))
                except OSError as exc:
                    return self.send(500, {"error": "无法打开安装目录：" + str(exc)})
                return self.send(200, {"message": "已打开安装目录"})
            if self.path in ("/api/logs/open", "/api/triggers/open"):
                triggers = self.path == "/api/triggers/open"
                folder = engine.store.log_dir.resolve()
                action_name = "open_triggers" if triggers else "open_logs"
                label = "日志"
                try:
                    folder.mkdir(parents=True, exist_ok=True)
                    os.startfile(str(folder))
                except OSError as exc:
                    engine.store.log("control", {"action": action_name, "error": str(exc)})
                    return self.send(500, {"error": "无法打开" + label + "文件夹：" + str(exc)})
                engine.store.log("control", {"action": action_name, "message": str(folder)})
                return self.send(200, {"message": "已打开" + label + "文件夹"})
            if self.path == "/api/reconnect":
                try:
                    engine.reconnect()
                    return self.send(200, {"message": "正在重新连接"})
                except RuntimeError as exc:
                    return self.send(409, {"error": str(exc)})
            if self.path in ("/api/schedule", "/api/schedule/clear"):
                try:
                    if self.path.endswith("/clear"):
                        operation = schedule_queue.submit(clear=True)
                    else:
                        body = self.read_object(1024, "时间数据无效")
                        if (
                            not isinstance(body, dict)
                            or "refreshAt" not in body
                            or body["refreshAt"] is None
                        ):
                            raise ValueError("请选择时间")
                        operation = schedule_queue.submit(body["refreshAt"])
                    if operation["status"] == "failed":
                        return self.send(400, {"error": operation["error"]})
                    queued = operation["status"] == "queued"
                    return self.send(
                        202 if queued else 200,
                        {
                            "queued": queued,
                            "operationId": operation["id"],
                            "message": "已排队，检测结束后保存"
                            if queued
                            else "已恢复自动时间"
                            if self.path.endswith("/clear")
                            else "已保存时间",
                        },
                    )
                except (json.JSONDecodeError, TypeError, UnicodeError):
                    return self.send(400, {"error": "时间格式无效"})
                except ValueError as exc:
                    return self.send(400, {"error": str(exc)})
                except RuntimeError as exc:
                    return self.send(409, {"error": str(exc)})
            if self.path == "/api/pause":
                engine.set_paused(True)
                return self.send(200, {"message": "已暂停；已提交的请求可能仍会完成"})
            if self.path in (
                "/api/settings/poll-while-paused",
                "/api/settings/delay-error-banner",
                "/api/settings/auto-fill",
            ):
                try:
                    body = self.read_object(1024, "设置数据无效")
                    if not isinstance(body, dict) or not isinstance(body.get("enabled"), bool):
                        raise ValueError("设置开关必须是布尔值")
                    enabled = body["enabled"]
                    if self.path.endswith("/auto-fill"):
                        was_enabled = engine.store.get("autoFill", False)
                        current = engine.store.get("current") or {}
                        message = "已开启自动补全缺失" if enabled else "已关闭自动补全缺失"
                        if enabled and not was_enabled and current.get("account"):
                            message += "，" + statistics.fill_all(current["account"])["message"]
                        engine.store.set("autoFill", enabled)
                    elif self.path.endswith("/delay-error-banner"):
                        engine.store.set("delayErrorBanner", enabled)
                        message = "已开启延迟错误提示" if enabled else "已关闭延迟错误提示"
                    else:
                        engine.set_poll_while_paused(enabled)
                        message = "已开启暂停后额度检测" if enabled else "已关闭暂停后额度检测"
                    return self.send(200, {"message": message})
                except (ValueError, TypeError, UnicodeError) as exc:
                    return self.send(400, {"error": str(exc)})
            if self.path == "/api/resume":
                engine.resume()
                if engine.connection().get("stopped"):
                    return self.send(200, {"message": "已解除暂停；连接仍已停止，请点击重新连接"})
                return self.send(200, {"message": "已恢复运行，正在检测五小时及周额度"})
            if self.path == "/api/trigger":
                if engine.connection().get("stopped") or engine.read_requested:
                    return self.send(409, {"error": "连接已停止或正在检测，请稍后重试"})
                if engine.store.get("paused", False):
                    return self.send(409, {"error": "请先恢复运行"})
                if engine.lock.locked():
                    return self.send(409, {"error": "检测或请求正在进行"})
                engine.store.log("control", {"action": "trigger"})
                result = engine.tick(manual=True)
                return self.send(200, {"message": result})
            if self.path == "/api/check":
                try:
                    engine.request_check()
                    return self.send(202, {"message": "正在检测额度"})
                except RuntimeError as exc:
                    return self.send(409, {"error": str(exc)})
            if self.path in ("/api/autostart/enable", "/api/autostart/disable"):
                action = self.path.rsplit("/", 1)[-1]
                settings = startup.apply(action)
                engine.store.log("control", {"action": "autostart/" + action, "result": settings})
                if settings.get("error"):
                    return self.send(500, {"error": settings["error"]})
                return self.send(
                    200,
                    {
                        "message": "已开启开机自启动"
                        if settings["enabled"]
                        else "已关闭开机自启动，当前服务继续运行"
                    },
                )
            return self.send(404, {"error": "Not found"})

    class LocalServer(ThreadingHTTPServer):
        allow_reuse_address = False

        def service_actions(self):
            try:
                schedule_queue.drain()
            except (OSError, sqlite3.Error):
                # Durable edits remain queued during transient storage failures.
                pass

        def server_bind(self):
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            super().server_bind()

    return LocalServer((host, port), Handler)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", type=Path, default=ROOT / "data")
    args = parser.parse_args()
    store = Store(args.data / "quota.sqlite3")
    engine = Engine(store, args.data / "empty-workspace")
    tasks = TaskScheduler(store)
    try:
        server = create_server(engine, tasks=tasks)
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE or getattr(exc, "winerror", None) in (10013, 10048):
            return 42  # A fixed-port conflict must not start a supervisor retry loop.
        raise
    stop = threading.Event()
    scheduler_failed = threading.Event()

    def run():
        try:
            last_hour = int(time.time() // 3600)
            while not stop.is_set():
                hour = int(time.time() // 3600)
                if hour != last_hour:
                    last_hour = hour
                    current = store.get("current") or {}
                    if store.get("autoFill", False) and current.get("account"):
                        try:
                            Statistics(store).fill_all(current["account"])
                        except (ValueError, sqlite3.Error) as exc:
                            store.log("statistics", {"error": str(exc)})
                engine.audit_schedule_due()
                if (
                    (engine.polling_enabled() or engine.read_requested)
                    and not engine.connection().get("stopped")
                    and time.time() >= engine.next_poll
                ):
                    engine.tick()
                stop.wait(0.5)
        except Exception:
            # Restart through the supervisor so startup also reconciles any
            # request that was in flight when storage or memory failed.
            scheduler_failed.set()
            try:
                traceback.print_exc()
            finally:
                server.shutdown()

    tasks.start()
    store.log("service", {"action": "start", "pid": os.getpid()})
    threading.Thread(target=run, daemon=True, name="quota-scheduler").start()
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.server_close()
        tasks.close()
        engine.close()
    return 1 if scheduler_failed.is_set() else 0


if __name__ == "__main__":
    raise SystemExit(main())
