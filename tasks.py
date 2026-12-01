"""Durable one-shot jobs; task execution never holds the quota engine lock."""

import json
import math
import os
import re
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from rpc import RPC
from task_runtime import (
    DEFAULT_MODELS,
    EFFORTS,
    MAX_CONTENT,
    QuotaNotFull,
    TaskRunner,
    absolute_path,
    available_models,
    choose_directories,
    choose_path,
    execution_directories,
    foreground_window,
    probe_windows_sandbox,
    read_markdown,
    task_environment,
    windows_sandbox_mode,
)

# Keep the existing task API while isolating process and platform operations.
__all__ = [
    "TaskScheduler",
    "EFFORTS",
    "DEFAULT_MODELS",
    "MAX_CONTENT",
    "TaskRunner",
    "QuotaNotFull",
    "windows_sandbox_mode",
    "task_environment",
    "execution_directories",
    "probe_windows_sandbox",
    "foreground_window",
    "choose_directories",
    "available_models",
    "absolute_path",
    "read_markdown",
    "choose_path",
]


class TaskScheduler:
    def __init__(
        self, store, runner=None, clock=time.time, catalog_factory=RPC, default_directory=None
    ):
        self.store, self.clock = store, clock
        # User documents belong to per-user app data, never the source/install folder.
        self.default_directory = Path(
            default_directory
            or Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
            / "QuotaStarter"
            / "tasks"
        ).resolve()
        self.runner = runner or TaskRunner()
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.create_lock = threading.Lock()
        self.thread = None
        self.catalog_factory = catalog_factory
        self.catalog_lock = threading.Lock()
        self.model_cache = None
        self.model_cache_at = 0
        with self.db() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS scheduled_tasks "
                "(id TEXT PRIMARY KEY, status TEXT NOT NULL, created REAL NOT NULL, data TEXT NOT NULL)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS scheduled_tasks_status_created ON scheduled_tasks(status,created)"
            )
            # Claim is durable before launch. A crash must never repeat a submitted job.
            while row := db.execute(
                "SELECT data FROM scheduled_tasks WHERE status='running' LIMIT 1"
            ).fetchone():
                data = json.loads(row[0])
                data.update(
                    status="failed",
                    finishedAt=self.clock(),
                    progress="后台已退出，结果未知，请检查工作目录；不会自动重试",
                )
                self.write(db, data)
                self.event(db, data, "recovered", reason=data["progress"])

    @contextmanager
    def db(self):
        # Commit task transitions and their audit event together; Store also
        # archives committed events to the existing monthly JSONL log.
        with self.store.connect() as db:
            yield db

    def event(self, db, task, action, **extra):
        detail = {
            key: task[key]
            for key in (
                "id",
                "title",
                "status",
                "cwd",
                "directories",
                "model",
                "effort",
                "mode",
                "runAt",
            )
            if key in task
        }
        detail.update(action=action, **extra)
        db.execute(
            "INSERT INTO events(time,kind,detail) VALUES (?,?,?)",
            (self.clock(), "task", json.dumps(detail, ensure_ascii=False)),
        )

    @staticmethod
    def write(db, task):
        db.execute(
            "INSERT OR REPLACE INTO scheduled_tasks VALUES (?,?,?,?)",
            (task["id"], task["status"], task["createdAt"], json.dumps(task, ensure_ascii=False)),
        )

    def settings(self):
        return {
            "directory": self.store.get("taskDirectory") or str(self.default_directory),
            "models": list(dict.fromkeys(DEFAULT_MODELS + self.store.get("taskModels", []))),
        }

    def catalog(self, force=False):
        if not force and self.model_cache is not None and self.clock() - self.model_cache_at < 300:
            return self.model_cache
        if not self.catalog_lock.acquire(False):
            raise RuntimeError("正在检测本机模型，请稍后再试")
        rpc = None
        try:
            cwd = self.store.path.parent / "task-catalog"
            cwd.mkdir(exist_ok=True)
            rpc = self.catalog_factory(cwd, deadline=time.time() + 40)
            models = available_models(rpc)
            result = [
                {
                    "model": m["model"],
                    "label": m.get("displayName") or m["model"],
                    "efforts": [
                        e["reasoningEffort"] for e in m.get("supportedReasoningEfforts", [])
                    ],
                }
                for m in models
            ]
            if not result:
                raise ValueError("本机 Codex 未返回可选模型")
            self.model_cache, self.model_cache_at = result, self.clock()
            self.store.log(
                "task",
                {"action": "models", "models": [m["model"] for m in result]},
                now=self.clock(),
            )
            return result
        finally:
            if rpc is not None:
                rpc.close()
            self.catalog_lock.release()

    def save_settings(self, body):
        directory = body.get("directory", "")
        if not isinstance(directory, str):
            raise ValueError("默认目录格式无效")
        if directory:
            directory = directory.strip()
            if Path(directory).resolve() != self.default_directory:
                directory = str(absolute_path(directory, directory=True))
            else:
                directory = str(self.default_directory)
        models = body.get("models", [])
        if (
            not isinstance(models, list)
            or len(models) > 50
            or any(
                not isinstance(m, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,99}", m)
                for m in models
            )
        ):
            raise ValueError("模型 ID 格式无效")
        if directory == str(self.default_directory):
            self.default_directory.mkdir(parents=True, exist_ok=True)
        self.store.set("taskDirectory", directory)
        self.store.set("taskModels", list(dict.fromkeys(models)))
        self.store.log("task", {"action": "settings", **self.settings()}, now=self.clock())

    def snapshot(self, detail_id=None):
        if detail_id is not None and (
            not isinstance(detail_id, str) or not re.fullmatch(r"[a-f0-9]{32}", detail_id)
        ):
            raise ValueError("任务标识无效")
        with self.db() as db:
            if detail_id:
                row = db.execute(
                    "SELECT data FROM scheduled_tasks WHERE id=? AND status!='deleted'",
                    (detail_id,),
                ).fetchone()
                if not row:
                    raise ValueError("任务不存在")
                return json.loads(row[0])
            # Remove document bodies inside SQLite, before rows enter Python;
            # a list refresh must not load 200 complete prompts and results.
            tasks = [
                json.loads(row[0])
                for row in db.execute(
                    "SELECT json_remove(data,'$.content','$.result') FROM scheduled_tasks WHERE status!='deleted' ORDER BY "
                    "CASE WHEN status IN ('waiting','running') THEN 0 ELSE 1 END, created DESC LIMIT 200"
                )
            ]
            total = db.execute(
                "SELECT COUNT(*) FROM scheduled_tasks WHERE status!='deleted'"
            ).fetchone()[0]
            counts = {
                r[0]: r[1]
                for r in db.execute(
                    "SELECT status,COUNT(*) FROM scheduled_tasks WHERE status!='deleted' GROUP BY status"
                )
            }
        return {"tasks": tasks, "total": total, "counts": counts, "settings": self.settings()}

    def create(self, body):
        return self.save_task(body)

    def edit(self, body):
        return self.save_task(body, editing=True)

    def save_task(self, body, editing=False):
        task_id, now = body.get("id"), self.clock()
        if not isinstance(task_id, str) or not re.fullmatch(r"[a-f0-9]{32}", task_id):
            raise ValueError("任务标识无效，请重新打开新建窗口")
        # Browser/session retries carry the same ID, including after lost responses.
        with self.create_lock, self.db() as db:
            # Serialize edits with the scheduler's durable claim, so a running
            # task can never execute a mixture of old and new fields.
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT data FROM scheduled_tasks WHERE id=?", (task_id,)).fetchone()
            original = json.loads(row[0]) if row else None
            if editing and (
                not original or original["status"] != "waiting" or original.get("submittedAt")
            ):
                raise ValueError("只有尚未执行的等待中任务可以修改，请刷新任务状态")
            if row and not editing:
                return json.loads(row[0])
            mode, at = body.get("mode"), body.get("runAt")
            if mode not in ("time", "quota"):
                raise ValueError("请选择开始方式")
            if mode == "time" and (
                isinstance(at, bool)
                or not isinstance(at, (int, float))
                or not math.isfinite(at)
                or not now < at <= now + 366 * 86400
            ):
                raise ValueError("请选择未来一年内的开始时间（北京时间）")
            model, effort = body.get("model"), body.get("effort")
            if not isinstance(model, str) or not re.fullmatch(
                r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,99}", model
            ):
                raise ValueError("模型 ID 格式无效")
            if effort not in EFFORTS:
                raise ValueError("推理强度无效")
            title = body.get("title", "")
            if not isinstance(title, str) or not title.strip() or len(title) > 100:
                raise ValueError("请输入 1 至 100 字的任务名称")
            current = self.store.get("current") or {}
            account = current.get("account")
            if editing:
                account = original["account"]
            if not account:
                raise ValueError("请先成功检测一次额度，确认创建任务的账户")
            path_value = original["path"] if editing else body.get("path")
            if not path_value:
                directory = self.settings()["directory"]
                if Path(directory) == self.default_directory:
                    self.default_directory.mkdir(parents=True, exist_ok=True)
                path_value = str(
                    Path(directory) / (time.strftime("%Y%m%d-%H%M%S") + "-" + task_id[:8] + ".md")
                )
            path = absolute_path(path_value)
            directories = execution_directories(body)
            source = "snapshot" if editing else body.get("source", "new")
            if source == "existing":
                content = read_markdown(str(path))
            elif source == "new" or editing and source == "snapshot":
                content = body.get("content")
                if (
                    not isinstance(content, str)
                    or not content.strip()
                    or len(content.encode("utf-8")) > MAX_CONTENT
                ):
                    raise ValueError("请输入不超过 200 KB 的任务内容")
                if not path.parent.is_dir():
                    raise ValueError("文档所在目录不存在")
                if source == "new" and path.exists():
                    raise ValueError("文件已存在，请另选文件名；读取已有文件请切换至“已有 MD”")
            else:
                raise ValueError("文档来源无效")
            task = dict(
                id=task_id,
                title=title.strip(),
                status="waiting",
                createdAt=now,
                mode=mode,
                runAt=at if mode == "time" else None,
                model=model,
                effort=effort,
                path=str(path),
                cwd=directories[0],
                directories=directories,
                content=content,
                account=account,
                progress="等待开始时间" if mode == "time" else "等待五小时额度回满",
                result="",
            )
            if editing:
                task["createdAt"] = original["createdAt"]
                task["updatedAt"] = now
            if source == "new":
                # Exclusive create never overwrites a user's document, even in a race.
                with path.open("x", encoding="utf-8", newline="\n") as output:
                    output.write(content)
            self.write(db, task)
            self.event(db, task, "edited" if editing else "created")
        return task

    def cancel(self, task_id):
        if not isinstance(task_id, str) or not re.fullmatch(r"[a-f0-9]{32}", task_id):
            raise ValueError("任务标识无效")
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT data FROM scheduled_tasks WHERE id=?", (task_id,)).fetchone()
            if not row:
                raise ValueError("任务不存在")
            task = json.loads(row[0])
            if task["status"] == "waiting":
                task.update(status="cancelled", finishedAt=self.clock(), progress="已取消")
                self.event(db, task, "cancelled", reason=task["progress"])
            elif task["status"] == "running":
                if task.get("cancelRequested"):
                    return
                task.update(cancelRequested=True, progress="正在中断，已产生的修改会保留")
                self.event(db, task, "cancel_requested")
            self.write(db, task)

    def update(self, task_id, **fields):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT data FROM scheduled_tasks WHERE id=?", (task_id,)).fetchone()
            task = json.loads(row[0])
            previous = task.copy()
            task.update(fields, updatedAt=self.clock())
            self.write(db, task)
            if fields.get("status") and fields["status"] != previous["status"]:
                self.event(
                    db,
                    task,
                    fields["status"],
                    reason=task.get("progress", ""),
                    resultPath=task.get("resultPath"),
                )
            elif fields.get("submittedAt") and not previous.get("submittedAt"):
                self.event(db, task, "submitted")
            elif fields.get("threadId") and fields["threadId"] != previous.get("threadId"):
                self.event(db, task, "session_started", threadId=fields["threadId"])
            elif fields.get("sandboxBackend") and fields["sandboxBackend"] != previous.get(
                "sandboxBackend"
            ):
                self.event(
                    db,
                    task,
                    "sandbox_ready",
                    message="Windows 沙箱已就绪：" + fields["sandboxBackend"],
                )
            elif fields.get("progress") in ("正在执行命令", "正在修改文件") and fields[
                "progress"
            ] != previous.get("progress"):
                self.event(db, task, "execution_step", message=fields["progress"])

    def delete(self, task_id):
        if not isinstance(task_id, str) or not re.fullmatch(r"[a-f0-9]{32}", task_id):
            raise ValueError("任务标识无效")
        with self.db() as db:
            # Serialize with the scheduler claim so a deleted waiting task can
            # never start. Retain a tombstone to reject stale creation retries.
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT data FROM scheduled_tasks WHERE id=?", (task_id,)).fetchone()
            if not row:
                raise ValueError("任务不存在")
            task = json.loads(row[0])
            if task["status"] == "running":
                raise ValueError("运行中的任务请先中断，结束后再删除")
            if task["status"] == "deleted":
                return
            # Delete only the exact task documents. Never recurse into any
            # execution directory or infer filenames with a broad glob.
            paths = list(
                dict.fromkeys(task[key] for key in ("path", "resultPath") if task.get(key))
            )
            for path in paths:
                document = Path(path)
                if document.suffix.lower() != ".md" or not document.is_absolute():
                    raise ValueError("任务文档路径无效，未删除任务")
                try:
                    document.unlink(missing_ok=True)
                except OSError as exc:
                    self.event(
                        db,
                        task,
                        "delete_failed",
                        reason="无法删除文档：" + str(document) + "；" + str(exc)[:1000],
                    )
                    # Commit this audit event before returning the failure.
                    failure = (
                        "无法删除任务文档，请关闭占用文件或检查权限后重试："
                        + str(document)
                        + "；"
                        + str(exc)[:1000]
                    )
                    break
            else:
                failure = None
            if not failure:
                task.update(status="deleted", deletedAt=self.clock(), content="", result="")
                self.write(db, task)
                self.event(db, task, "deleted", documents=paths)
        if failure:
            raise OSError(failure)

    def due(self, task, current, now):
        if task.get("retryAt", 0) > now:
            return False
        if task["mode"] == "time":
            return task["runAt"] <= now
        if current.get("account") != task["account"]:
            return False
        primary = current.get("primary") or {}
        checked = current.get("checkedAt", 0)
        return (
            now - checked <= 90
            and primary.get("usedPercent") == 0
            or isinstance(primary.get("resetsAt"), (float, int))
            and now >= primary["resetsAt"]
        )

    def tick(self):
        if (
            self.stop.is_set()
            or self.store.get("paused", False)
            or self.store.get("sending", False)
            or not self.lock.acquire(False)
        ):
            return
        try:
            now, current = self.clock(), self.store.get("current") or {}
            with self.db() as db:
                db.execute("BEGIN IMMEDIATE")
                task = None
                rows = db.execute(
                    "SELECT json_remove(data,'$.content','$.result') FROM scheduled_tasks "
                    "WHERE status='waiting' ORDER BY created"
                )
                for row in rows:
                    candidate = json.loads(row[0])
                    if self.due(candidate, current, now):
                        task = json.loads(
                            db.execute(
                                "SELECT data FROM scheduled_tasks WHERE id=?", (candidate["id"],)
                            ).fetchone()[0]
                        )
                        break
                rows.close()
                if not task:
                    return
                task.update(status="running", startedAt=now, progress="正在校验账户、额度和模型")
                self.write(db, task)
                self.event(db, task, "started")
            task_id = task["id"]

            def cancelled():
                return self.stop.is_set() or bool(self.snapshot(task_id).get("cancelRequested"))

            try:
                self.runner.preflight(task)
                if task.get("sandboxBackend"):
                    self.update(task_id, sandboxBackend=task["sandboxBackend"])
                if cancelled():
                    raise InterruptedError("已取消，任务未发送")
                self.update(task_id, submittedAt=self.clock(), progress="正在启动 Codex")
                result = self.runner.run(task, lambda **f: self.update(task_id, **f), cancelled)
                if cancelled():
                    raise InterruptedError("任务已中断，请检查工作目录中的实际结果")
                # Results use a unique sibling file; the prompt is an immutable snapshot.
                result_path = Path(task["path"]).with_name(
                    Path(task["path"]).stem + "-" + task_id[:8] + ".result.md"
                )
                try:
                    with result_path.open("x", encoding="utf-8", newline="\n") as output:
                        output.write(result)
                except OSError as exc:
                    self.update(
                        task_id,
                        status="completed",
                        finishedAt=self.clock(),
                        result=result,
                        progress="已完成，结果文档保存失败，请从详情复制回复：" + str(exc)[:1000],
                    )
                    return
                self.update(
                    task_id,
                    status="completed",
                    finishedAt=self.clock(),
                    result=result,
                    resultPath=str(result_path),
                    progress="已完成",
                )
            except QuotaNotFull as exc:
                if cancelled():
                    self.update(
                        task_id,
                        status="cancelled",
                        finishedAt=self.clock(),
                        progress="已取消，任务未发送",
                    )
                else:
                    self.update(
                        task_id, status="waiting", retryAt=self.clock() + 60, progress=str(exc)
                    )
            except InterruptedError as exc:
                self.update(task_id, status="cancelled", finishedAt=self.clock(), progress=str(exc))
            except Exception as exc:
                self.update(
                    task_id, status="failed", finishedAt=self.clock(), progress=str(exc)[:3000]
                )
        finally:
            self.lock.release()

    def start(self):
        if self.thread:
            return

        def run():
            while not self.stop.is_set():
                try:
                    self.tick()
                except Exception:
                    # A storage outage must not kill the scheduler or touch quota polling.
                    pass
                self.stop.wait(0.5)

        self.thread = threading.Thread(target=run, daemon=True, name="scheduled-tasks")
        self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=8)
