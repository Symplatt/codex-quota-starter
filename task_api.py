"""Task HTTP operations, separate from scheduling and request authentication."""

import os
from pathlib import Path
from typing import Any

from task_runtime import choose_path, read_markdown
from tasks import TaskScheduler


def handle_task_request(
    tasks: TaskScheduler, route: str, body: dict[str, Any]
) -> tuple[int, dict[str, Any]]:
    if route == "create":
        return 200, {"task": tasks.create(body), "message": "已添加预设任务"}
    if route == "edit":
        return 200, {"task": tasks.edit(body), "message": "已修改预设任务"}
    if route == "delete":
        tasks.delete(body.get("id"))
        return 200, {"message": "已删除任务及任务文档、结果文档"}
    if route == "settings":
        tasks.save_settings(body)
        return 200, {"message": "已保存任务设置"}
    if route == "models":
        if not isinstance(body.get("force", False), bool):
            raise ValueError("模型检测参数无效")
        return 200, {"models": tasks.catalog(body.get("force", False))}
    if route == "detail":
        return 200, {"task": tasks.snapshot(body.get("id", "invalid"))}
    if route == "open-directory":
        task = tasks.snapshot(body.get("id", "invalid"))
        folders = task.get("directories", [task["cwd"]])
        index = body.get("index", 0)
        if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(folders):
            raise ValueError("执行目录序号无效")
        folder = Path(folders[index])
        if not folder.is_absolute() or not folder.is_dir():
            raise ValueError("执行目录不存在或无法访问")
        os.startfile(str(folder))
        return 200, {"message": "已打开执行目录"}
    if route == "cancel":
        tasks.cancel(body.get("id"))
        return 200, {"message": "已取消或正在中断任务"}
    if route == "read":
        return 200, {"content": read_markdown(body.get("path"))}
    if route == "pick":
        selected = choose_path(body.get("kind"))
        return 200, {"paths": selected} if body.get("kind") == "directories" else {"path": selected}
    return 404, {"error": "Not found"}
