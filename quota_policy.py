"""Pure quota validation, scheduling decisions and the existing timing policy."""

import math
from datetime import timedelta, timezone

WINDOW = 18000
POLL_INTERVAL = 60
ATTEMPT_LIMIT = 5
RETRY_INTERVAL = 10
RETRY_BUDGET = 60
RECOVERY_INTERVAL = 30
MAX_RECOVERY_INTERVAL = 300
BEIJING = timezone(timedelta(hours=8))


def normalize(raw):
    if not isinstance(raw, dict):
        raise ValueError("服务器额度数据格式无效")
    buckets = raw.get("rateLimitsByLimitId")
    if buckets is not None and not isinstance(buckets, dict):
        raise ValueError("服务器额度桶格式无效")
    bucket = buckets.get("codex") if buckets is not None else raw.get("rateLimits")
    if not isinstance(bucket, dict) or bucket.get("limitId") != "codex":
        raise ValueError("服务器未返回 codex 目标额度桶，停止触发")
    primary = bucket.get("primary")
    if not isinstance(primary, dict) or primary.get("windowDurationMins") != 300:
        raise ValueError("服务器未返回 300 分钟窗口，停止触发")

    def checked(window):
        if not isinstance(window, dict):
            raise ValueError("额度窗口数据缺失")
        for field in ("usedPercent", "resetsAt", "windowDurationMins"):
            value = window.get(field)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
            ):
                raise ValueError("额度窗口字段不完整")
        if (
            not 0 <= window["usedPercent"] <= 100
            or window["resetsAt"] <= 0
            or window["windowDurationMins"] <= 0
        ):
            raise ValueError("额度窗口字段无效")
        return {k: window[k] for k in ("usedPercent", "resetsAt", "windowDurationMins")}

    primary = checked(primary)
    secondary = checked(bucket["secondary"]) if bucket.get("secondary") is not None else None
    blocked = (
        raw.get("ordinaryUsageAllowed") is False
        or primary["usedPercent"] >= 100
        or (secondary is not None and secondary["usedPercent"] >= 100)
        or bool(bucket.get("rateLimitReachedType"))
        or bool(bucket.get("spendControlReached"))
    )
    # Explicit individual limits must also be respected, including unknown future shapes.
    if bucket.get("individualLimit"):
        blocked = True
    return {
        "primary": primary,
        "secondary": secondary,
        "blocked": blocked,
        "plan": bucket.get("planType"),
        "bucket": "codex",
    }


def candidate(snapshot, previous, now, manual=False):
    if snapshot["blocked"]:
        return None, "额度受限，等待服务器恢复"
    end = snapshot["primary"]["resetsAt"]
    used = snapshot["primary"]["usedPercent"]
    if snapshot.get("weeklyCycle") and not manual:
        return snapshot["weeklyCycle"], "周额度已恢复至100%"
    if end <= now - 2:
        return f"after:{end}", "已越过服务器重置边界"
    if manual:
        return f"cycle:{end}", "手动触发"
    if used == 0:
        return f"cycle:{end}", "服务器显示空闲额度，尝试启动一次"
    if previous and abs(previous["primary"]["resetsAt"] - end) > 5:
        return None, "服务器窗口已变化且已有使用，无需额外启动"
    return None, "等待服务器重置时间"


def evidence(before, after, started, completed):
    if not completed:
        return "请求未确认完成；周期起点未验证"
    if not after:
        return "请求完成；后续额度读取失败，周期起点未验证"
    old, new = before["primary"]["resetsAt"], after["primary"]["resetsAt"]
    if abs(old - new) <= 5:
        return "发送小额请求，该请求并未导致下次额度刷新时间出现变化（相差≤5秒视为不变）"
    if old <= started and abs(new - started - WINDOW) <= 120:
        return "发送小额请求，ChatGPT将于5小时后刷新额度"
    return "观察到重置时间变化；尚不足以判定周期锚定规则"
