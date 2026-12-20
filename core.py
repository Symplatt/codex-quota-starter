"""Persistent cycle scheduler with bounded retries; all times are Unix seconds/UTC."""

import hashlib
import math
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path

from quota_policy import (
    ATTEMPT_LIMIT,
    BEIJING,
    MAX_RECOVERY_INTERVAL,
    POLL_INTERVAL,
    RECOVERY_INTERVAL,
    RETRY_BUDGET,
    RETRY_INTERVAL,
    WINDOW,
    candidate,
    evidence,
    normalize,
)
from quota_statistics import Statistics
from rpc import RPC, CodexCompatibilityError
from storage import Store

# Public imports are retained for callers of earlier releases.
__all__ = [
    "Engine",
    "Store",
    "normalize",
    "candidate",
    "evidence",
    "transient_connection_error",
    "WINDOW",
    "POLL_INTERVAL",
    "ATTEMPT_LIMIT",
    "RETRY_INTERVAL",
    "RETRY_BUDGET",
    "RECOVERY_INTERVAL",
    "MAX_RECOVERY_INTERVAL",
    "BEIJING",
]


# fmt: off
def transient_connection_error(error):
    if isinstance(error, (TimeoutError, ConnectionError)):
        return True
    message = str(error).lower()
    if any(text in message for text in ('unauthorized', 'forbidden', 'invalid_grant',
                                        'invalid token', 'account changed during workspace routing')):
        return False
    diagnostics = getattr(error, 'rpc_diagnostics', {})
    read_method = (diagnostics.get('method') in ('account/read', 'account/rateLimits/read')
                   or re.match(r'^account/(?:read|ratelimits/read)\s*[:：]', message))
    if read_method:
        # HTTP failures returned by the read-only API do not always contain a
        # transport-error phrase. Keep authentication and other permanent HTTP
        # errors out of recovery, including after restart from a stored message.
        status = re.search(
            r'\b(?:http(?:/\d(?:\.\d)?)?(?:\s+status)?'
            r'(?:\s+(?:client|server))?(?:\s+error)?'
            r'|status(?:\s+code)?)\s*[:=(]?\s*(\d{3})\b', message)
        if status:
            return int(status[1]) in (408, 425, 429, 500, 502, 503, 504)
    return any(text in message for text in (
        'workspace routing discovery timed out', 'workspace routing discovery failed',
        'workspace routing discovery cancelled', 'retry account/read',
        'error sending request', 'timed out',
        'connection reset', 'connection refused', 'connection closed',
        'temporarily unavailable', 'dns error', 'codex app server 已断开',
        'broken pipe', 'pipe has been ended', '管道已结束', '管道正在被关闭',
        'account/read 超时', 'account/ratelimits/read 超时'))
# fmt: on


class Engine:
    # fmt: off
    def __init__(self, store, cwd, rpc_factory=RPC, clock=time.time, sleeper=time.sleep):
        self.store, self.cwd, self.rpc_factory, self.clock = store, Path(cwd), rpc_factory, clock
        self.cwd.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.rpc = None
        self.next_poll = 0
        self.status = '正在启动'
        self.phase = 'connecting'
        self.linked = False
        self.read_requested = None
        self.pause_event = threading.Event()
        self.sleeper = sleeper
        if self.store.get('sending', False):
            self.stop_connection()
        retry = self.store.get('connection', {})
        last_attempt = self.store.recent('attempts', 1)
        # Older releases permanently stopped after read-only network failures.
        # Read-only transport failures from older versions can be retried safely.
        if (retry.get('stopped') and retry.get('stopReason') in (None, 'manual_required')
                and not self.store.get('sending', False)
                and not (last_attempt and last_attempt[0]['status'] in ('reserved', 'unknown')
                         and last_attempt[0]['started'] >= retry.get('startedAt', 0))
                and transient_connection_error(retry.get('error', ''))):
            self.stop_connection(recoverable=True)
            retry = self.connection()
        if retry.get('recoveryAt') and retry.get('recoveryPolicy') != 'backoff-v1':
            # Migrate a legacy twenty-minute wait once. Restarts must never move
            # an already scheduled recovery farther into the future.
            retry['recoveryAt'] = max(self.clock(), min(retry['recoveryAt'], self.clock() + RECOVERY_INTERVAL))
            retry['nextAt'] = retry['recoveryAt']
            retry['recoveryInterval'] = RECOVERY_INTERVAL
            retry['recoveryPolicy'] = 'backoff-v1'
            self.store.set('connection', retry)
        if retry.get('stopped'):
            self.status = '已断开，请点击重新连接'
            self.phase = 'stopped'
        elif retry:
            self.next_poll = retry.get('nextAt', 0)
            self.status = ('连接暂时不可用，等待自动重连' if retry.get('recoveryAt')
                           else '连接/检测失败：等待重试')
            self.phase = 'retry_wait'
        current = self.store.get('current')
        reset_at = (current or {}).get('primary', {}).get('resetsAt')
        if isinstance(reset_at, (int, float)) and not isinstance(reset_at, bool) and math.isfinite(reset_at):
            # Also reconcile plans inherited from older versions while disconnected.
            self.store.cancel_invalid_schedule(
                reset_at, self.clock(), used_percent=current['primary'].get('usedPercent'))
    # fmt: on

    # fmt: off
    def connection(self):
        return self.store.get('connection', {})
    # fmt: on

    # fmt: off
    def request_check(self):
        if not self.lock.acquire(blocking=False):
            raise RuntimeError('检测或请求正在进行')
        try:
            if self.connection().get('stopped'):
                raise RuntimeError('已断开，请点击重新连接')
            if self.read_requested:
                raise RuntimeError('正在等待检测')
            if self.connection().get('failures'):
                raise RuntimeError('正在等待重试，请稍后再检测')
            self.read_requested = 'check'
            self.status = '正在检测额度'
            self.phase = 'checking'
            self.next_poll = 0
            self.store.log('control', {'action': 'check'}, self.clock())
        finally:
            self.lock.release()
    # fmt: on

    # fmt: off
    def set_paused(self, paused):
        self.store.set('paused', paused)
        if paused:
            self.pause_event.set()
        else:
            self.pause_event.clear()
        self.store.log('control', {'action': 'pause' if paused else 'resume'})
    # fmt: on

    def set_poll_while_paused(self, enabled):
        if not isinstance(enabled, bool):
            raise ValueError("检测开关必须是布尔值")
        self.store.set("pollWhilePaused", enabled)
        self.store.log("control", {"action": "poll_while_paused", "enabled": enabled}, self.clock())
        if enabled and self.store.get("paused", False):
            self.next_poll = 0

    def resume(self):
        self.set_paused(False)
        if self.connection().get("stopped"):
            return
        # One quota response contains both windows. Queue a read-only first
        # round on resume instead of waiting for the old minute deadline.
        if not self.read_requested:
            self.read_requested = "resume"
        if not self.lock.locked() and not self.connection().get("failures"):
            self.next_poll = 0
            self._phase("checking", "正在检测五小时及周额度")

    def polling_enabled(self):
        return not self.store.get("paused", False) or self.store.get("pollWhilePaused", False)

    # fmt: off
    def reconnect(self):
        if not self.lock.acquire(blocking=False):
            raise RuntimeError('检测或请求正在进行')
        try:
            if self.read_requested == 'reconnect':
                return
            self.close()
            self.store.set('connection', {})
            self.store.set('sending', False)
            self.status = '正在重新连接'
            self.phase = 'connecting'
            self.linked = False
            self.read_requested = 'reconnect'
            self.next_poll = 0
            self.store.log('control', {'action': 'reconnect'})
        finally:
            self.lock.release()
    # fmt: on

    # fmt: off
    def stop_connection(self, *, recoverable=False):
        state = self.connection()
        state['stopped'] = not recoverable
        state['stopReason'] = 'network' if recoverable else 'manual_required'
        state.pop('recoveryAt', None)
        if recoverable:
            rounds = min(state.get('recoveryRounds', 0) + 1, 5)
            interval = min(RECOVERY_INTERVAL * 2 ** (rounds - 1), MAX_RECOVERY_INTERVAL)
            state['recoveryRounds'] = rounds
            state['recoveryAt'] = self.clock() + interval
            state['nextAt'] = state['recoveryAt']
            state['recoveryInterval'] = interval
            state['recoveryPolicy'] = 'backoff-v1'
        self.store.set('connection', state)
        self.next_poll = state['recoveryAt'] if recoverable else 0
        self.status = ('连接暂时不可用，等待自动重连' if recoverable
                       else '已断开，请点击重新连接')
        self.read_requested = None
        self.phase = 'retry_wait' if recoverable else 'stopped'
        self.linked = False
        self.close()
        if recoverable:
            self.store.log('connection_recovery', {'nextAt': self.next_poll, 'error': state.get('error')})
        else:
            self.store.log('connection_stopped', {'message': self.status, 'error': state.get('error')})
    # fmt: on

    # fmt: off
    def failed_connection(self, error):
        now = self.clock()
        state = self.connection()
        state.setdefault('startedAt', now)
        state['failures'] = state.get('failures', 0) + 1
        state['nextAt'] = min(now + RETRY_INTERVAL, state['startedAt'] + RETRY_BUDGET)
        state['error'] = str(error)[:1200]
        state['upgradeRequired'] = isinstance(error, CodexCompatibilityError)
        state['recoverable'] = (transient_connection_error(error)
                                and not self.store.get('sending', False))
        state['readOnlyRecovery'] = state['recoverable']
        self.store.set('connection', state)
        self.linked = False
        diagnostics = getattr(error, 'rpc_diagnostics', {})
        # A completed read-only HTTP error leaves the JSON-RPC stream usable.
        # Keep its discovered account route within the bounded retry round;
        # local timeouts/broken pipes require a fresh transport instead.
        keep_transport = (state['recoverable']
                          and not isinstance(error, (TimeoutError, ConnectionError))
                          and diagnostics.get('method') in ('account/read', 'account/rateLimits/read')
                          and self.rpc and self.rpc.is_alive())
        if not keep_transport:
            self.close()
        diagnostics['reusedTransport'] = bool(keep_transport)
        self.store.log('connection_failure', {'error': state['error'], 'failures': state['failures'],
                                             'nextAt': state['nextAt'], 'diagnostics': diagnostics}, now)
        if state['upgradeRequired'] or state['failures'] >= ATTEMPT_LIMIT or now >= state['startedAt'] + RETRY_BUDGET:
            self.stop_connection(recoverable=state['recoverable'])
        else:
            self.next_poll = state['nextAt']
            self.phase = 'retry_wait'
            self.status = f'连接/检测失败：{error}；等待第 {state["failures"] + 1}/{ATTEMPT_LIMIT} 次尝试'
        return self.status
    # fmt: on

    # fmt: off
    def connect(self):
        state = self.connection()
        if not state:
            state = {'startedAt': self.clock(), 'failures': 0, 'nextAt': self.clock()}
            self.store.set('connection', state)
        deadline = state['startedAt'] + RETRY_BUDGET
        if not self.rpc:
            self.rpc = (RPC(str(self.cwd), deadline=deadline) if self.rpc_factory is RPC
                        else self.rpc_factory(str(self.cwd)))
        self.rpc.deadline = deadline
    # fmt: on

    # fmt: off
    def close(self):
        if self.rpc:
            rpc = self.rpc
            self.rpc = None
            rpc.close()
    # fmt: on

    def set_schedule(self, send_at=None, *, refresh_at=None):
        if refresh_at is not None:
            if (
                isinstance(refresh_at, bool)
                or not isinstance(refresh_at, (int, float))
                or not math.isfinite(refresh_at)
                or refresh_at % 60
            ):
                raise ValueError("请选择整分钟的刷新时间")
            send_at = refresh_at - WINDOW
        if send_at is not None:
            if (
                isinstance(send_at, bool)
                or not isinstance(send_at, (int, float))
                or not math.isfinite(send_at)
                or send_at <= self.clock()
                or send_at > self.clock() + 366 * 86400
            ):
                raise ValueError("请选择未来一年内的时间")
        if not self.lock.acquire(blocking=False):
            raise RuntimeError("正在检测或发送，请稍后再修改时间")
        try:
            if self.store.get("paused", False):
                raise ValueError("软件已暂停，请先恢复运行再修改时间")
            if self.read_requested:
                raise RuntimeError("正在等待检测，请稍后再修改时间")
            if send_at is not None:
                current = self.store.get("current")
                if not current:
                    raise ValueError("请先检测 GPT 刷新时间")
                if send_at <= current["primary"]["resetsAt"]:
                    raise ValueError("只能选择 GPT 正常刷新时刻之后的时间")
            if refresh_at is not None and send_at < self.store.guard_until():
                raise ValueError("所选刷新时间早于防重复保护结束后的可选时间")
            previous = self.store.get("schedule")
            schedule = (
                None
                if send_at is None
                else {
                    "id": uuid.uuid4().hex,
                    "sendAt": send_at,
                    "createdAt": self.clock(),
                    "status": "pending",
                }
            )
            self.store.set("schedule", schedule)
            action = (
                "clear"
                if schedule is None
                else ("update" if previous and previous.get("status") == "pending" else "create")
            )
            self.store.log(
                "schedule",
                {
                    "action": action,
                    "previous": previous,
                    **(schedule or {}),
                    "refreshAt": send_at + WINDOW if send_at is not None else None,
                },
                self.clock(),
            )
            return schedule
        finally:
            self.lock.release()

    def timing(self):
        schedule = self.store.get("schedule")
        current = self.store.get("current")
        server = current["primary"]["resetsAt"] if current else None
        guard = self.store.guard_until() if server else None
        automatic_send_at = max(server + 2, guard) if server else None
        if schedule and schedule["status"] == "pending":
            send_at = schedule["sendAt"]
            mode = "manual"
        else:
            send_at = automatic_send_at
            mode = "auto"
        return {
            "mode": mode,
            "schedule": schedule,
            "sendAt": send_at,
            "automaticSendAt": automatic_send_at,
            "estimatedResetAt": send_at + WINDOW if send_at else None,
            "serverResetAt": server,
            "minSendAt": math.floor(max(server, self.clock())) + 1 if server else None,
            "minRefreshAt": math.ceil(
                (max(math.floor(max(server, self.clock())) + 1, guard) + WINDOW) / 60
            )
            * 60
            if server
            else None,
            "maxRefreshAt": math.floor((self.clock() + 366 * 86400 + WINDOW) / 60) * 60,
        }

    def audit_schedule_due(self, reason=None):
        plan = self.store.get("schedule")
        if not plan or plan["status"] != "pending" or self.clock() < plan["sendAt"]:
            return
        if self.store.get("paused", False):
            reason = "软件已暂停，定时请求尚未发送；恢复运行后重新校验"
        elif self.connection().get("stopped"):
            reason = "连接已停止，定时请求未发送：" + str(
                self.connection().get("error") or "请重新连接"
            )
        elif reason is None:
            if self.connection().get("failures") or self.connection().get("recoveryAt"):
                reason = "连接暂时不可用，等待重连后重新校验"
            elif self.next_poll > self.clock() and not plan.get("lastReport"):
                reason = "已到计划时间，等待下一轮额度检测后发送"
            else:
                return
        self.store.report_schedule("waiting", reason, self.clock(), plan["id"])

    def select_candidate(self, snapshot, previous, now, manual):
        if self.store.cancel_invalid_schedule(
            snapshot["primary"]["resetsAt"], now, used_percent=snapshot["primary"]["usedPercent"]
        ):
            return None, "计划已取消：服务器刷新时间已达到或超过计划发送时间", None
        schedule = self.store.get("schedule")
        if not manual and schedule and schedule["status"] == "pending":
            if now < schedule["sendAt"]:
                # Allow an intervening automatic cycle only if even a late retry's
                # uncertainty guard expires before the planned send. Rechecked
                # after prepare; this request must not consume the manual plan.
                if (
                    snapshot["primary"]["usedPercent"] == 0
                    and max(
                        now + WINDOW + RETRY_BUDGET + 120,
                        snapshot["primary"]["resetsAt"],
                    )
                    < schedule["sendAt"]
                ):
                    cycle, reason = candidate(snapshot, previous, now)
                    return cycle, reason, None
                return None, "等待手动设定时间", None
            cycle, reason = candidate(snapshot, previous, now, manual=True)
            return cycle, ("按手动时间发送" if cycle else reason), schedule["id"]
        cycle, reason = candidate(snapshot, previous, now, manual)
        return cycle, reason, None

    def _phase(self, phase, status):
        self.phase, self.status = phase, status

    # fmt: off
    def _ok(self, status):
        previous = self.connection()
        if previous.get('failures') or previous.get('autoRecovery') or previous.get('readOnlyRecovery'):
            self.store.log('connection_recovered', {'message': '已恢复连接，账户和额度核验成功',
                                                   'failures': previous.get('failures', 0)}, self.clock())
        self.store.set('connection', {})
        # All successful operations resume the same periodic cadence. Only explicit
        # checks/reconnects and failed-operation retries may wake it sooner.
        self.next_poll = self.clock() + POLL_INTERVAL
        if self.rpc:
            self.rpc.deadline = None
        self._phase('idle', status)
        return status
    # fmt: on

    # fmt: off
    def _read(self, expected=None):
        account = self.rpc.account()
        raw = self.rpc.limits()
        identity = account.get('email') or raw.get('accountId')
        if not identity:
            raise ValueError('无法识别账户，停止触发以保护防重复状态')
        if expected and (identity != expected[0] or
                         (expected[1] and raw.get('accountId') != expected[1])):
            raise ValueError('账户发生变化，停止本轮发送')
        snapshot = normalize(raw)
        if snapshot['plan'] not in (None, 'plus'):
            raise ValueError('目标额度桶不是 Plus')
        self.linked = True
        return (identity, raw.get('accountId')), snapshot
    # fmt: on

    def _publish(self, identity, snapshot, *, reconnected=False, revalidate_idle_plan=False):
        refresh_weekly = (
            snapshot["primary"]["usedPercent"] == 0
            or reconnected
            or self.read_requested in ("check", "reconnect", "resume")
        )
        if snapshot["primary"]["usedPercent"] == 0 and self.rpc is not None:
            # Every full reading gets one immediate follow-up. Reuse the validated
            # read path so both windows and the account stay consistent; never loop
            # if the follow-up is also full. All publish paths share this rule.
            _, fresh = self._read(identity)
            snapshot.update(fresh)
        account_key = hashlib.sha256(identity[0].encode()).hexdigest()[:24]
        now = self.clock()
        weekly_key = "weekly-reset:" + account_key
        weekly = self.store.get(weekly_key)
        weekly_end = (snapshot.get("secondary") or {}).get("resetsAt")
        previous_weekly_end = (weekly or {}).get("resetsAt")
        # A new weekly window can already have usage at its first sample.
        if weekly_end is not None and weekly_end > now and weekly_end != previous_weekly_end:
            refresh_weekly = True
        if refresh_weekly:
            weekly = {
                "resetsAt": weekly_end,
                "checkedAt": now,
            }
            self.store.set(weekly_key, weekly)
        secondary = snapshot.get("secondary")
        pending_key = "weekly-trigger:" + account_key
        if secondary and secondary["usedPercent"] == 0:
            previous = self.store.get("snapshot:" + account_key) or {}
            prior = previous.get("secondary") or {}
            crossed_boundary = 0 < prior.get("resetsAt", 0) <= now < secondary["resetsAt"]
            if prior.get("usedPercent", 0) > 0 or crossed_boundary:
                self.store.set(pending_key, f"weekly:{account_key}:{now}")
            pending = self.store.get(pending_key)
            if pending:
                with self.store.connect() as db:
                    claimed = db.execute(
                        "SELECT 1 FROM claims WHERE cycle=?", (pending,)
                    ).fetchone()
                if claimed:
                    self.store.set(pending_key, None)
                else:
                    snapshot["weeklyCycle"] = pending
        elif secondary and self.store.get(pending_key):
            self.store.set(pending_key, None)
        self.store.set("snapshot:" + account_key, snapshot)
        fill_due = self.store.publish_current(
            {
                "checkedAt": now,
                "account": account_key,
                **snapshot,
                "weeklyResetAt": (weekly or {}).get("resetsAt"),
            },
        )
        self.store.sample(account_key, snapshot, now)
        if (refresh_weekly or fill_due) and self.store.get("autoFill", False):
            try:
                Statistics(self.store).fill_all(account_key, automatic=True)
            except (ValueError, sqlite3.Error) as exc:
                self.store.log("statistics", {"error": str(exc)})
        cancelled = self.store.cancel_invalid_schedule(
            snapshot["primary"]["resetsAt"],
            now,
            used_percent=snapshot["primary"]["usedPercent"],
            reconnected=revalidate_idle_plan,
        )
        return account_key, cancelled

    # fmt: off
    def _wait_retry(self):
        state = self.connection()
        delay = max(0, state['nextAt'] - self.clock())
        # Pause wakes a real retry wait immediately; tests inject an advancing clock.
        if self.sleeper is time.sleep:
            self.pause_event.wait(delay)
        else:
            self.sleeper(delay)
        if self.clock() >= state['startedAt'] + RETRY_BUDGET:
            self.stop_connection()
            return False
        return not self.store.get('paused', False)
    # fmt: on

    # fmt: off
    def _send_reserved(self, attempt, account_key, identity, before, prepared, detail):
        status = 'unknown'
        first = True
        while True:
            if self.store.get('paused', False):
                detail['stoppedReason'] = '已暂停，停止本轮发送重试'
                break
            try:
                if not first:
                    self._phase('connecting', '正在重新连接')
                    self.connect()
                    _, fresh = self._read(identity)
                    self._publish(identity, fresh)
                    if fresh['blocked']:
                        detail['stoppedReason'] = '额度受限，停止本轮发送重试'
                        break
                    if (fresh['primary']['resetsAt'] > before['primary']['resetsAt'] + 5
                            and fresh['primary']['usedPercent'] > 0):
                        detail['stoppedReason'] = '新窗口已有使用，停止本轮发送重试'
                        break
                    self._phase('preparing', '已连接，正在准备小额请求')
                    prepared = self.rpc.prepare(self.cwd)
                    _, fresh = self._read(identity)
                    self._publish(identity, fresh)
                    if fresh['blocked'] or self.store.get('paused', False):
                        detail['stoppedReason'] = '额度受限或已暂停，停止本轮发送重试'
                        break
                    if (fresh['primary']['resetsAt'] > before['primary']['resetsAt'] + 5
                            and fresh['primary']['usedPercent'] > 0):
                        detail['stoppedReason'] = '新窗口已有使用，停止本轮发送重试'
                        break
                if self.clock() >= self.connection()['startedAt'] + RETRY_BUDGET:
                    self.stop_connection()
                    break
                self._phase('sending', '已连接，正在发送小额请求')
                detail.setdefault('submissions', []).append({'startedAt': self.clock(), 'prepared': prepared})
                self.store.record_submission(attempt, account_key, detail, self.clock())
                result = self.rpc.send_minimal(prepared)
                status = result['status']
                detail['result'] = result
                if status == 'completed':
                    break
                raise RuntimeError('请求未完成：' + status)
            except ValueError as exc:
                detail['stoppedReason'] = str(exc)
                self.stop_connection()
                break
            except Exception as exc:
                status = 'unknown'
                detail.setdefault('retries', []).append({'time': self.clock(), 'error': str(exc)[:1200]})
                self.store.finish(attempt, account_key, status, detail, None, self.clock())
                self.failed_connection(exc)
                if self.connection().get('stopped'):
                    break
                if not self._wait_retry():
                    if not self.connection().get('stopped'):
                        detail['stoppedReason'] = '已暂停，停止本轮发送重试'
                    break
            first = False
        return status
    # fmt: on

    # fmt: off
    def tick(self, manual=False, *, check_only=False):
        if not self.lock.acquire(blocking=False):
            return '检测或请求正在进行'
        attempt = None
        detail = {}
        due_reason = None
        try:
            if not self.polling_enabled() and not (manual or check_only or self.read_requested):
                self.status = '已暂停，自动额度检测已关闭'
                return self.status
            now = self.clock()
            retry = self.connection()
            if retry.get('stopped'):
                return self.status
            if retry.get('recoveryAt'):
                if now < retry['recoveryAt']:
                    return self.status
                retry = {'startedAt': now, 'nextAt': now, 'failures': 0,
                         'recoveryRounds': retry.get('recoveryRounds', 0),
                         'readOnlyRecovery': True, 'recoverable': True}
                self.store.set('connection', retry)
                self.read_requested = 'recover'
            elif retry.get('autoRecovery'):
                # An interrupted probe from a legacy version keeps its guard.
                self.stop_connection(recoverable=True)
                return self.status
            if retry and now >= retry['startedAt'] + RETRY_BUDGET:
                self.stop_connection(recoverable=retry.get('recoverable', False))
                return self.status
            if retry and now < retry['nextAt']:
                return self.status
            requested = self.read_requested or ('recover' if retry.get('readOnlyRecovery') else None)
            self._phase('connecting' if not self.rpc else 'checking',
                        '正在连接' if not self.rpc else '正在检测额度')
            started = self.clock()
            self.connect()
            identity, snap = self._read()
            account_key = hashlib.sha256(identity[0].encode()).hexdigest()[:24]
            previous = self.store.get('snapshot:' + account_key)
            reconnected = requested in ('reconnect', 'recover') or bool(retry.get('readOnlyRecovery'))
            # Automatic recovery can read a rolling timestamp from an idle
            # window. Only a user-requested recheck after a connection failure
            # or an explicit reconnect should revalidate an idle plan.
            _, cancelled = self._publish(
                identity, snap, reconnected=reconnected,
                revalidate_idle_plan=reconnected and requested in ('check', 'reconnect'))
            now = self.clock()
            self.store.log('check', {**snap, 'durationSeconds': round(now - started, 3)}, now)
            if requested or check_only:
                self.read_requested = None
                due_reason = '本轮为只读额度检测，定时请求等待后续自动调度'
                message = '已连接，额度已更新' if requested in ('reconnect', 'recover') else '当前额度已更新'
                if self.store.get('paused', False):
                    message = '已暂停；' + message
                if cancelled:
                    message += '；计划已取消：服务器刷新时间已达到或超过计划发送时间'
                return self._ok(message)
            if cancelled:
                return self._ok('计划已取消：服务器刷新时间已达到或超过计划发送时间')
            if self.store.get('paused', False):
                return self._ok('已暂停发送，继续检测额度')
            cycle, reason, schedule_id = self.select_candidate(snap, previous, now, manual)
            if not cycle:
                return self._ok(reason)
            if self.store.guard_blocks(cycle, now):
                return self._ok('本周期已有发送记录，等待下一窗口；结果未知时保留防重复保护')
            with self.store.connect() as db:
                claimed = db.execute('SELECT 1 FROM claims WHERE cycle=?', (cycle,)).fetchone()
            if claimed:
                return self._ok('该重置边界已处理，等待服务器给出新窗口')
            self._phase('preparing', '已连接，正在准备小额请求')
            prepared = self.rpc.prepare(self.cwd)
            _, fresh = self._read(identity)
            _, cancelled = self._publish(identity, fresh)
            now = self.clock()
            if cancelled:
                return self._ok('计划已取消：服务器刷新时间已达到或超过计划发送时间')
            cycle, reason, schedule_id = self.select_candidate(fresh, snap, now, manual)
            if not cycle or self.store.get('paused', False):
                return self._ok(reason if cycle is None else '已暂停')
            # Read-only setup has completed successfully. Start the bounded send
            # round here so slow quota/routing reads cannot leave a newly
            # submitted turn with only the tail of the setup timeout.
            self._ok('已连接，正在准备小额请求')
            self.connect()
            detail = {'before': fresh, 'prepared': prepared, 'reason': reason,
                      'manual': manual, 'scheduleId': schedule_id}
            attempt = self.store.claim(account_key, cycle, now, detail, schedule_id)
            if attempt is None:
                return self._ok('本周期已处理')
            if schedule_id:
                self.store.report_schedule('submitted', '已到计划时间，正在发送小额请求', self.clock(), schedule_id, attempt=attempt)
            status = self._send_reserved(attempt, account_key, identity, fresh, prepared, detail)
            if status == 'completed':
                # Persist the acknowledged send before the separate read-only check.
                # A failed verification must not be mistaken for an unknown submission.
                self.store.finish(attempt, account_key, status, detail, None, self.clock())
                self.store.set('sending', False)
            after = None
            if self.rpc and not self.connection().get('stopped'):
                try:
                    self._phase('verifying', '已连接，正在核验请求结果')
                    _, after = self._read(identity)
                    self._publish(identity, after)
                except Exception as exc:
                    detail['afterError'] = str(exc)[:1200]
                    self.failed_connection(exc)
            detail['after'] = after
            last_start = detail.get('submissions', [{}])[-1].get('startedAt', now)
            detail['evidence'] = evidence(fresh, after, last_start, status == 'completed')
            detail['finishedAt'] = self.clock()
            self.store.finish(attempt, account_key, status, detail, after, self.clock())
            self.store.log('trigger', {'attempt': attempt, 'status': status, **detail})
            if schedule_id:
                self.store.report_schedule(status, detail.get('stoppedReason') or detail['evidence'],
                                           self.clock(), schedule_id, attempt=attempt,
                                           afterError=detail.get('afterError'))
            self.store.set('sending', False)
            attempt = None
            if self.connection().get('stopped') or detail.get('afterError'):
                return self.status
            return self._ok(detail.get('stoppedReason') or detail['evidence'])
        except Exception as exc:
            if attempt is not None:
                detail['error'] = str(exc)[:1200]
                self.store.finish(attempt, account_key, 'unknown', detail, None, self.clock())
                self.store.set('sending', False)
                self.stop_connection()
            else:
                self.failed_connection(exc)
            if attempt is not None:
                self.store.log('error', {'message': self.status, 'error': str(exc)[:1200]})
                if detail.get('scheduleId'):
                    self.store.report_schedule('unknown', '请求结果未知，未自动重复提交：' + str(exc)[:1200],
                                               self.clock(), detail['scheduleId'], attempt=attempt)
            return self.status
        finally:
            try:
                self.audit_schedule_due(due_reason or self.status)
                self.store.set('health', {'status': self.status, 'updatedAt': self.clock(), 'nextPoll': self.next_poll})
            finally:
                self.lock.release()
    # fmt: on
