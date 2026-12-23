"""Small, private stdio client for the local Codex App Server v2."""

import asyncio
import base64
import hashlib
import json
import os
import secrets
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from display import Pictures, compact, desktop, enrich, group, image_type


class Problem(Exception):
    pass


class RpcRejected(Problem):
    """App Server explicitly rejected a request; distinct from lost replies."""


class WriterBusy(Problem):
    """A client outside the shared App Server still holds the writer lock."""

    def __init__(self):
        super().__init__("其他客户端仍在使用这条会话。请稍后重试或使用其他会话。")


# Six history turns plus their base64 attachments must fit the stdio reader.
MAX_UPLOAD = 6 * 1024 * 1024
MAX_PHOTOS = 6
ACCESS_NOTICE_WAIT = 0.1
ACCESS_READ_TIMEOUT = 3

# Only these built-in profiles may be selected by a phone. Never forward a
# browser-provided sandbox policy, writable root or reviewer to App Server.
ACCESS = {
    # profile, effective sandbox, approval policy, reviewer
    "read": (":read-only", "readOnly", "never", "user"),
    "default": (":workspace", "workspaceWrite", "on-request", "user"),
    "auto": (":workspace", "workspaceWrite", "on-request", "auto_review"),
    "full": (":danger-full-access", "dangerFullAccess", "never", "user"),
}


def weekly_quota(reply):
    """Only expose the Codex seven-day window, never account or billing fields."""
    if not isinstance(reply, dict):
        return None
    limits = reply.get("rateLimitsByLimitId")
    codex = limits.get("codex") if isinstance(limits, dict) else None
    for limit in (codex, reply.get("rateLimits")):
        if not isinstance(limit, dict) or limit.get("limitId") not in (None, "codex"):
            continue
        for key in ("primary", "secondary"):
            window = limit.get(key)
            if not isinstance(window, dict) or window.get("windowDurationMins") != 7 * 24 * 60:
                continue
            used = window.get("usedPercent")
            if type(used) not in (int, float) or not 0 <= used <= 100:
                continue
            reset = window.get("resetsAt")
            return {
                "remainingPercent": round(100 - used, 2),
                "resetsAt": reset if type(reset) is int and 0 < reset < 10**11 else None,
            }
    return None


def access_matches(mode, settings, cwd):
    if mode not in ACCESS or not isinstance(settings, dict):
        return False
    profile, sandbox, approval, reviewer = ACCESS[mode]
    policy = settings.get("sandboxPolicy")
    active = settings.get("activePermissionProfile")
    return (
        isinstance(active, dict)
        and active.get("id") == profile
        and isinstance(policy, dict)
        and settings.get("cwd") == cwd
        and policy.get("type") == sandbox
        and (mode == "full" or policy.get("networkAccess") is False)
        and settings.get("approvalPolicy") == approval
        and settings.get("approvalsReviewer") == reviewer
    )


def message_input(a, upload=None):
    text = a.get("text", "")
    images = a.get("images", [])
    if not isinstance(text, str) or len(text) > 16000:
        raise Problem("文字不能超过 16000 个字符")
    if not isinstance(images, list) or len(images) > MAX_PHOTOS:
        raise Problem("每次最多发送 6 张图片")
    inp = []
    remaining = MAX_UPLOAD
    for url in images:
        if not isinstance(url, str) or not url.startswith("data:image/"):
            raise Problem("请选择本机图片")
        header, _, encoded = url.partition(",")
        if len(encoded) > 4 * ((remaining + 2) // 3):
            raise Problem("图片合计不能超过 6 MiB")
        try:
            raw = base64.b64decode(encoded, validate=True)
        except ValueError:
            raise Problem("无法读取图片") from None
        kind = image_type(raw)
        if not kind or header != f"data:image/{kind};base64":
            raise Problem("请选择有效的 PNG、JPEG、GIF 或 WebP 图片")
        remaining -= len(raw)
        if remaining < 0:
            raise Problem("图片合计不能超过 6 MiB")
        inp.append({"type": "image", "url": url})
    text = text.strip()
    if upload is not None:
        text = (text + "\n\n" if text else "") + upload.message()
    if text:
        inp.append({"type": "text", "text": text, "text_elements": []})
    if not inp:
        raise Problem("请输入文字或添加附件")
    return inp


def clip(s, n=24000):
    s = s or ""
    return s if len(s) <= n else s[: n // 2] + "\n…中间内容已省略…\n" + s[-n // 2 :]


def row(t):
    return {
        "id": t["id"],
        "forkedFromId": t.get("forkedFromId"),
        "name": clip(t.get("name") or t.get("preview") or "新会话", 120),
        "cwd": t["cwd"],
        "projectId": t.get("projectId"),
        "updated": t["updatedAt"],
        "model": t.get("model") or "",
        "effort": t.get("reasoningEffort"),
    }


def incomplete(turn):
    return turn["status"] == "inProgress" or (
        turn["status"] == "interrupted" and not turn.get("completedAt")
    )


@dataclass
class Session:
    active: str | None = None
    desktop_turn: bool = False
    sending: bool = False
    finished: str | None = None
    provider: str | None = None
    settings: dict = field(default_factory=dict)
    models: dict = field(default_factory=dict)
    live: dict = field(default_factory=dict)
    summaries: dict = field(default_factory=dict)
    approvals: dict = field(default_factory=dict)
    prompts: dict = field(default_factory=dict)
    prompt_items: set = field(default_factory=set)
    error: str = ""
    diff: str = ""
    access: str = "default"
    access_update: asyncio.Event | None = None
    access_reports: list[dict] = field(default_factory=list)


class Bridge:
    def __init__(self, binary):
        self.binary = binary
        self.shared = Path(binary).resolve() == Path(__file__).with_name("shared_cli.py").resolve()
        self.running = set()
        self.seq = 0
        self.pending = {}
        self.quota_request = None
        self.known = {}
        self.pictures = Pictures()
        self.projects = []
        self.preferences = ({}, {}, set(), [])
        self.lock = asyncio.Lock()
        self.proc = None
        self.dead = False
        self.sessions: dict[str, Session] = {}
        self.root = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))

    async def open(self):
        # Use the installed provider configuration, not the parent task's thread identity.
        env = dict(os.environ)
        env.pop("CODEX_THREAD_ID", None)
        self.proc = await asyncio.create_subprocess_exec(
            self.binary,
            "app-server",
            "--stdio",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
            limit=64 * 1024 * 1024,
        )
        self.reader = asyncio.create_task(self.read())
        await self.rpc(
            "initialize",
            {
                "capabilities": {"experimentalApi": True},
                "clientInfo": {
                    "name": "codex_mobile_local",
                    "title": "Codex Mobile",
                    "version": "3.17.1",
                },
            },
        )
        self.write({"method": "initialized"})

    async def close(self):
        if not self.proc:
            return
        if self.proc.returncode is None:
            self.proc.stdin.close()
            try:
                await asyncio.wait_for(self.proc.wait(), 4)
            except asyncio.TimeoutError:
                self.proc.terminate()
                await self.proc.wait()
        await asyncio.gather(self.reader, return_exceptions=True)

    def write(self, obj):
        if self.dead or self.proc.stdin.is_closing():
            raise Problem("App Server 已断开，请在电脑重启手机端")
        self.proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode())

    async def rpc(self, method, params):
        if self.dead:
            raise Problem("App Server 已退出，请在电脑重启")
        self.seq += 1
        key = self.seq
        fut = self.pending[key] = asyncio.get_running_loop().create_future()
        try:
            self.write({"id": key, "method": method, "params": params})
            return await asyncio.wait_for(fut, 45)
        except asyncio.TimeoutError:
            raise Problem("App Server 响应超时，请先刷新确认执行状态，不要重复发送")
        finally:
            self.pending.pop(key, None)

    async def read(self):
        try:
            async for line in self.proc.stdout:
                msg = json.loads(line)
                if "method" in msg:
                    if "id" in msg:
                        self.ask(msg)
                    else:
                        self.event(msg["method"], msg.get("params") or {})
                else:
                    fut = self.pending.get(msg.get("id"))
                    if fut and not fut.done():
                        if "error" in msg:
                            fut.set_exception(
                                RpcRejected(clip(msg["error"]["message"], 500))
                            )
                        else:
                            fut.set_result(msg.get("result"))
        finally:
            self.dead = True
            for fut in self.pending.values():
                if not fut.done():
                    fut.set_exception(Problem("App Server 已退出，请重启手机端"))

    def ask(self, msg):
        p = msg["params"]
        chat = self.sessions.get(p.get("threadId"))
        # A desktop request may be broadcast to every subscriber. Only its
        # originating client may answer it; a mobile decline would cancel it.
        if self.shared and (not chat or (chat.desktop_turn and not chat.sending)):
            return
        if msg["method"] == "item/tool/requestUserInput":
            questions = p.get("questions")
            if (not chat or not chat.active or chat.desktop_turn
                    or p.get("turnId") != chat.active or not questions):
                if not self.shared:
                    self.write({"id": msg["id"], "result": {"answers": {}}})
                return
            # Unlike approvals, these requests live until resolved by Codex.
            if any(rid == msg["id"] for rid, _ in chat.prompts.values()):
                return
            key = secrets.token_hex(12)
            chat.prompts[key] = (msg["id"], {"id": key, "questions": questions})
        elif msg["method"] in (
            "item/commandExecution/requestApproval",
            "item/fileChange/requestApproval",
        ):
            tid = p.get("threadId")
            chat = self.sessions.get(tid)
            item = chat.live.get(p.get("itemId"), {}) if chat else {}
            detail = p.get("command") or item.get("text") or ""
            if (
                chat is not None
                and chat.active
                and p.get("turnId") == chat.active
                and detail
                and len(detail) <= 20000
                and not p.get("grantRoot")
            ):
                key = secrets.token_hex(12)
                chat.approvals[key] = (
                    msg["id"],
                    {
                        "id": key,
                        "detail": detail,
                        "reason": p.get("reason"),
                        "cwd": p.get("cwd"),
                        "kind": msg["method"],
                    },
                )
                asyncio.get_running_loop().call_later(180, self.expire, tid, key)
            else:
                self.write({"id": msg["id"], "result": {"decision": "decline"}})
        elif msg["method"] == "item/permissions/requestApproval":
            self.write(
                {"id": msg["id"], "result": {"permissions": {}, "scope": "turn"}}
            )
        elif msg["method"] == "mcpServer/elicitation/request":
            self.write(
                {
                    "id": msg["id"],
                    "result": {"action": "decline", "content": None, "_meta": None},
                }
            )
        else:
            self.write(
                {
                    "id": msg["id"],
                    "error": {
                        "code": -32601,
                        "message": "Unsupported request in mobile client",
                    },
                }
            )

    def expire(self, tid, key):
        chat = self.sessions.get(tid)
        if chat and key in chat.approvals and not self.dead:
            self.decide(chat, key, "decline")

    def decide(self, chat, key, decision):
        if decision not in ("accept", "decline") or key not in chat.approvals:
            raise Problem("审批已失效")
        rid, _ = chat.approvals.pop(key)
        self.write({"id": rid, "result": {"decision": decision}})

    async def answer(self, tid, chat, data):
        key, turn = data.get("key"), data.get("turn")
        if (not chat.active or chat.desktop_turn or turn != chat.active
                or not isinstance(key, str) or key not in chat.prompts):
            raise Problem("这个问题已处理或本轮已结束，请刷新会话")
        rid, prompt = chat.prompts[key]
        questions, values = prompt["questions"], data.get("answers")
        if not isinstance(values, list) or len(values) != len(questions):
            raise Problem("请回答所有问题")
        answers = {}
        for q, value in zip(questions, values):
            if not isinstance(value, str) or not value.strip() or len(value) > 16000:
                raise Problem("每题请填写 1–16000 个字符")
            if q.get("options") and not q.get("isOther") and not any(
                o["label"] == value for o in q["options"]
            ):
                raise Problem("请选择提供的选项")
            answers[q["id"]] = {"answers": [value]}
        if rid is not None:  # Request IDs include integer zero.
            self.write({"id": rid, "result": {"answers": answers}})
            del chat.prompts[key]
            return

        # Async message questions have no RPC request ID. Reply inside the
        # originating turn; never fall back to starting a different turn.
        text = values[0] if len(values) == 1 else "\n".join(
            f"{i}. {value}" for i, value in enumerate(values, 1)
        )
        inp = message_input({"text": text})
        del chat.prompts[key]
        try:
            await self.rpc("turn/steer", {
                "threadId": tid, "expectedTurnId": turn, "input": inp,
            })
        except RpcRejected:
            if chat.active == turn:
                chat.prompts[key] = (rid, prompt)
            raise

    def event(self, m, p):
        tid = p.get("threadId")
        if m == "thread/status/changed":
            if p["status"]["type"] == "active":
                self.running.add(tid)
            else:
                self.running.discard(tid)
        chat = self.sessions.get(tid)
        if not chat:
            return
        if m == "thread/settings/updated":
            settings = p.get("threadSettings") or {}
            if chat.access_update is not None:
                chat.access_reports.append(settings)
                chat.access_update.set()
            elif not access_matches(chat.access, settings, self.known[tid]["cwd"]):
                chat.access = "unknown"
        elif m == "turn/started":
            if chat.active != p["turn"]["id"]:
                chat.prompts.clear()
                chat.prompt_items.clear()
                chat.desktop_turn = self.shared and (not chat.sending or p.get("externalTurn", False))
                chat.diff = chat.error = ""
                chat.live.clear()
                chat.summaries.clear()
            chat.active = p["turn"]["id"]
        elif m == "turn/completed":
            t = p["turn"]
            chat.finished = t["id"]
            if chat.active and chat.active != t["id"]:
                return
            chat.error = (t.get("error") or {}).get("message") or ""
            chat.active = None
            chat.desktop_turn = False
            self.running.discard(tid)
            chat.approvals.clear()
            chat.prompts.clear()
            chat.prompt_items.clear()
            chat.live.clear()
            chat.summaries.clear()
        elif m == "serverRequest/resolved":
            chat.prompts = {
                k: v for k, v in chat.prompts.items() if v[0] != p.get("requestId")
            }
            chat.approvals = {
                k: v for k, v in chat.approvals.items() if v[0] != p.get("requestId")
            }
        elif not chat.active or p.get("turnId", chat.active) != chat.active:
            return
        elif m in ("item/started", "item/completed"):
            item = p["item"]
            if (m == "item/completed" and item["type"] == "agentMessage"
                    and item.get("questions") and not chat.desktop_turn
                    and item["id"] not in chat.prompt_items):
                chat.prompt_items.add(item["id"])
                questions = [
                    {"id": str(i), "question": q["title"], "isOther": True,
                     "options": [{"label": label} for label in q.get("options") or []]}
                    for i, q in enumerate(item["questions"])
                ]
                key = secrets.token_hex(12)
                chat.prompts[key] = (None, {"id": key, "questions": questions})
            it = compact(item, self.pictures, self.known[tid]["cwd"])
            if it:
                chat.live[p["item"]["id"]] = it
        elif m == "item/reasoning/summaryTextDelta":
            key = p["itemId"]
            values = chat.summaries.setdefault(key, {})
            idx = p["summaryIndex"]
            values[idx] = values.get(idx, "") + p["delta"]
            chat.live[key] = {
                "kind": "reasoning",
                "text": "\n\n".join(values[i] for i in sorted(values)),
                "id": key,
            }
        elif m in (
            "item/agentMessage/delta",
            "item/commandExecution/outputDelta",
            "item/plan/delta",
        ):
            it = chat.live.setdefault(
                p["itemId"],
                {"id": p["itemId"], "kind": m.split("/")[1], "text": "", "status": ""},
            )
            it["text"] += p["delta"]
        elif m == "turn/diff/updated":
            chat.diff = p["diff"]
        elif m == "error" and not p.get("willRetry"):
            chat.error = p["error"]["message"]

    async def load_projects(self):
        self.preferences = desktop()
        projects = []
        cursor = None
        try:
            while True:
                response = await self.rpc(
                    "project/list", {"limit": 100, "cursor": cursor}
                )
                projects.extend(response["data"])
                cursor = response.get("nextCursor")
                if not cursor:
                    break
        except Problem:
            projects = self.preferences[-1]
        self.projects = projects

    async def listing(self, cursor=None):
        if not cursor:
            await self.load_projects()
        params = {
            "sortKey": "updated_at",
            "limit": 50,
            "cursor": cursor,
            "useStateDbOnly": True,
        }
        # A long-running App Server can still default to its startup provider
        # after a login switch. Read the current setting for each list request.
        try:
            config = (await self.rpc("config/read", {})).get("config") or {}
        except RpcRejected:
            config = {}
        provider = config.get("model_provider")
        if isinstance(provider, str) and provider.strip():
            params["modelProviders"] = [provider]
        result = await self.rpc("thread/list", params)
        rows = [
            row(t)
            for t in result["data"]
            if not t.get("ephemeral") and not t.get("parentThreadId")
        ]
        self.classify(rows)
        self.known.update({r["id"]: r for r in rows})
        if not cursor:
            visible = {r["id"] for r in rows}
            rows.extend(self.known[k] for k in self.sessions if k not in visible)
        # Legacy clients see one representative session, preferring a running one.
        first = next(
            (k for k, c in self.sessions.items() if c.active),
            next(iter(self.sessions), None),
        )
        return {
            "rows": rows,
            "projects": [
                {"id": p["id"], "name": p["name"], "roots": self.roots(p)}
                for p in self.projects
            ],
            "cursor": result.get("nextCursor"),
            "owned": first,
            "active": self.sessions[first].active if first else None,
            "sessions": self.overview(),
        }

    def overview(self):
        return [
            {"id": tid, "active": c.active, "pending": len(c.approvals) + len(c.prompts),
             "needsReply": bool(c.prompts),
             "error": bool(c.error), "finished": c.finished, "access": c.access}
            for tid, c in self.sessions.items()
        ]

    def marker(self, tid):
        # App Server uses null both for legacy threads and explicit unassignment.
        return self.root / "mobile-projectless" / hashlib.sha256(tid.encode()).hexdigest()

    def classify(self, rows):
        outside = {
            r["id"] for r in rows
            if not r.get("projectId") and self.marker(r["id"]).is_file()
        }
        group(rows, self.projects, self.preferences)
        for r in rows:
            if r["id"] in outside:
                r["projectId"] = None

    @staticmethod
    def roots(project):
        return [
            r["path"] for r in project.get("roots", [])
            if r.get("path") and Path(r["path"]).is_absolute()
        ]

    async def project(self, a):
        pid = a.get("projectId")
        if pid == "":
            return None
        await self.load_projects()
        for project in self.projects:
            if project["id"] == pid:
                return project
        raise Problem("项目不存在，请刷新列表后重试")

    async def destination(self, a):
        project = await self.project(a)
        if project:
            roots = self.roots(project)
            path = a.get("root", roots[0] if roots else None)
            if path not in roots:
                raise Problem("请选择项目中已有的工作目录")
            return Path(path).resolve()
        try:
            base = Path.home() / "Codex" / "Mobile"
            base.mkdir(parents=True, exist_ok=True, mode=0o700)
            return Path(tempfile.mkdtemp(prefix="chat-", dir=base)).resolve()
        except OSError as exc:
            raise Problem("未能创建独立工作目录，请检查磁盘空间和目录权限") from exc

    def mark_assignment(self, tid, pid):
        marker = self.marker(tid)
        try:
            if pid:
                marker.unlink(missing_ok=True)
            else:
                marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                marker.touch(mode=0o600)
        except OSError as exc:
            raise Problem("已更新电脑端归属，但未能保存手机归类标记，请刷新核对") from exc

    async def edit(self, tid, op, a):
        t = self.known[tid]
        if op == "rename":
            name = a.get("name")
            if (
                not isinstance(name, str)
                or not 1 <= len(name.strip()) <= 120
                or not name.replace("\u200d", "").strip()
                or not name.replace("\u200d", "").isprintable()
            ):
                raise Problem("请输入 1–120 个字符的单行标题")
            await self.rpc("thread/name/set", {"threadId": tid, "name": name.strip()})
            t["name"] = name.strip()
        else:
            project = await self.project(a)
            pid = project["id"] if project else None
            result = await self.rpc(
                "thread/metadata/update", {"threadId": tid, "projectId": pid or ""}
            )
            thread = result["thread"]
            if thread["id"] != tid or thread.get("projectId") != pid:
                raise Problem("未能确认项目归属，请刷新列表核对")
            t["projectId"] = pid
            self.mark_assignment(tid, pid)
        return t

    async def history(self, tid, cursor=None, limit=6):
        try:
            res = await self.rpc(
                "thread/turns/list",
                {
                    "threadId": tid,
                    "limit": limit,
                    "cursor": cursor,
                    "sortDirection": "desc",
                    "itemsView": "full",
                },
            )
        except Problem as exc:
            if "not materialized yet" in str(exc) and tid in self.sessions:
                return {"turns": [], "cursor": None}
            raise
        turns = []
        for t in reversed(res["data"]):
            items = [
                it
                for i in t["items"]
                if (it := compact(i, self.pictures, self.known[tid]["cwd"]))
            ]
            turns.append(
                {
                    "id": t["id"],
                    "status": t["status"],
                    "uncertain": incomplete(t),
                    "items": items,
                    "error": (t.get("error") or {}).get("message") or "",
                }
            )
        return {"turns": turns, "cursor": res.get("nextCursor")}

    def state(self, tid):
        chat = self.sessions.get(tid)
        return {
            "owned": tid if chat else None,
            "desktopTurn": chat.desktop_turn if chat else tid in self.running,
            "shared": self.shared,
            "access": chat.access if chat else None,
            "sessions": self.overview(),
            "settings": chat.settings.copy() if chat else None,
            "active": chat.active if chat else None,
            "finished": chat.finished if chat else None,
            "live": [
                enrich(item.copy(), self.pictures, self.known[tid]["cwd"])
                for item in chat.live.values()
            ]
            if chat
            else [],
            "diff": chat.diff if chat else "",
            "approvals": [a for _, a in chat.approvals.values()] if chat else [],
            "prompts": [a for _, a in chat.prompts.values()] if chat else [],
            "error": chat.error if chat else "",
        }

    async def read_access(self, tid, cwd):
        # thread/read has no permissions. Only rejoin an already loaded, idle
        # thread, without history or overrides, to get its effective settings.
        def check(reply):
            thread = reply.get("thread") if isinstance(reply, dict) else None
            if (
                not isinstance(thread, dict)
                or thread.get("id") != tid
                or thread.get("cwd") != cwd
                or thread.get("status") != {"type": "idle"}
                or tid in self.running
            ):
                raise Problem("会话状态已改变，请等本轮结束后重新核对权限")

        check(await self.rpc("thread/read", {"threadId": tid, "includeTurns": False}))
        live = await self.rpc("thread/resume", {"threadId": tid, "excludeTurns": True})
        check(live)
        return {**live, "sandboxPolicy": live.get("sandbox")}

    async def set_access(self, tid, chat, mode):
        if chat.active or chat.approvals or tid in self.running:
            raise Problem("任务执行或等待审批时不能更改访问权限")
        if not isinstance(mode, str) or mode not in ACCESS:
            raise Problem("不支持的访问权限")
        if chat.access == mode:
            return
        profile, _, approval, reviewer = ACCESS[mode]
        cwd = self.known[tid]["cwd"]
        # An unchanged profile returns {} without a settings notification.
        # Require a verified notification or live readback, never just the ACK.
        update = chat.access_update = asyncio.Event()
        previous, chat.access = chat.access, "unknown"
        try:
            await self.rpc(
                "thread/settings/update",
                {
                    "threadId": tid,
                    "permissions": profile,
                    "approvalPolicy": approval,
                    "approvalsReviewer": reviewer,
                },
            )
        except RpcRejected as exc:
            if not update.is_set():
                chat.access = previous
            raise Problem(f"电脑拒绝了权限变更：{exc}") from exc
        else:
            try:
                await asyncio.wait_for(update.wait(), ACCESS_NOTICE_WAIT)
            except asyncio.TimeoutError:
                try:
                    live = await asyncio.wait_for(
                        self.read_access(tid, cwd), ACCESS_READ_TIMEOUT
                    )
                except (asyncio.TimeoutError, RpcRejected) as exc:
                    raise Problem(
                        "无法读取电脑当前权限，已暂停发送，请稍后重新核对"
                    ) from exc
                chat.access_reports.append(live)
            if chat.active or chat.approvals or tid in self.running:
                raise Problem("会话正在回复，请等本轮结束后重新核对权限")
            # A desktop notification can arrive while the readback is pending.
            if not chat.access_reports or not all(
                access_matches(mode, report, cwd) for report in chat.access_reports
            ):
                raise Problem("电脑返回的权限与所选不符，已暂停发送，请重新选择权限")
            chat.access = mode
        finally:
            chat.access_update = None
            chat.access_reports.clear()

    async def model_list(self, chat):
        params = {"limit": 100, "includeHidden": False}
        if chat.provider:
            params["modelProvider"] = chat.provider
        models = {}
        while True:
            page = await self.rpc("model/list", params.copy())
            for m in page["data"]:
                if m.get("hidden"):
                    continue
                name = m["model"]
                levels = [e["reasoningEffort"] for e in m["supportedReasoningEfforts"]]
                default = m.get("defaultReasoningEffort")
                models[name] = {
                    "model": name,
                    "name": m.get("displayName") or name,
                    "efforts": levels,
                    "defaultEffort": default if default in levels else next(iter(levels), None),
                    "images": "image" in m.get("inputModalities", ["image"]),
                }
            if not page.get("nextCursor"):
                break
            params["cursor"] = page["nextCursor"]
        chat.models = models
        return {"models": list(models.values())}

    def turn_options(self, chat, a):
        options = {k: a[k] for k in ("model", "effort") if k in a}
        if options and chat.active:
            raise Problem("任务执行中不能更改模型或推理强度")
        model = options.get("model", chat.settings.get("model"))
        spec = chat.models.get(model) if isinstance(model, str) else None
        if options:
            if not spec:
                raise Problem("模型不可用，请重新选择")
            if "effort" in options and options["effort"] not in spec["efforts"]:
                raise Problem("当前模型不支持该推理强度")
            if "model" in options and "effort" not in options and spec["efforts"]:
                options["effort"] = spec["defaultEffort"]
        if a.get("images") and spec and not spec["images"]:
            raise Problem("当前模型不支持图片，请选择其他模型")
        return options

    async def resume(self, opts):
        try:
            return await self.rpc("thread/resume", opts)
        except Problem as exc:
            if "already has an active writer" in str(exc):
                raise WriterBusy() from exc
            raise

    async def read_quota(self):
        try:
            result = await asyncio.wait_for(self.rpc("account/rateLimits/read", {}), 12)
            return weekly_quota(result)
        except (Problem, asyncio.TimeoutError):
            # Account lookup can fail independently of local chat operations.
            return None

    async def action(self, op, a, *, upload=None):
        if op == "usage":
            # Do not queue sends, approvals or history behind the network lookup.
            if self.quota_request is None or self.quota_request.done():
                self.quota_request = asyncio.create_task(self.read_quota())
            return {"weekly": await asyncio.shield(self.quota_request)}
        # In-memory snapshots have no await points. Don't queue them behind
        # slow project listings, history reads or model requests.
        if op in ("state", "overview"):
            if self.dead:
                raise Problem("App Server 已断开，请重启服务")
            if op == "overview":
                return {"sessions": self.overview()}
            tid = a.get("id")
            if not isinstance(tid, str) or tid not in self.known:
                raise Problem("请刷新会话列表后重试")
            return self.state(tid)
        async with self.lock:
            if self.dead:
                raise Problem("App Server 已断开，请重启服务")
            if op == "list":
                return await self.listing(a.get("cursor"))
            tid = a.get("id")
            if op != "create" and (not isinstance(tid, str) or tid not in self.known):
                raise Problem("请刷新会话列表后重试")
            if op == "history":
                return await self.history(tid, a.get("cursor"))
            if op in ("rename", "move"):
                return await self.edit(tid, op, a)
            if op in ("create", "take", "new", "fork"):
                if op == "create":
                    cwd = await self.destination(a)
                else:
                    if op != "new" and tid in self.sessions:
                        raise Problem("此会话已经加入，请刷新后进入")
                    cwd = Path(self.known[tid]["cwd"]).resolve()
                if not cwd.is_dir() or cwd in (Path("/"), Path.home()):
                    raise Problem(
                        "请使用存在的具体项目目录，不能直接使用主目录或根目录"
                    )
                opts = {
                    "approvalPolicy": "on-request",
                    "approvalsReviewer": "user",
                    "permissions": ":workspace",
                    "cwd": str(cwd),
                }
                if op in ("new", "create"):
                    pid = a["projectId"] if op == "create" else self.known[tid].get("projectId")
                    if pid:
                        opts["projectId"] = pid
                    r = await self.rpc("thread/start", opts)
                else:
                    if a.get("confirmed") is not True:
                        raise Problem("请先确认加入会话")
                    if tid in self.running:
                        raise Problem("正在回复，请等本轮结束后再加入")
                    h = await self.history(tid, limit=1)
                    last = h["turns"][-1] if h["turns"] else None
                    if last and last["uncertain"]:
                        raise Problem(
                            "最后一轮没有正常结束记录，可能仍在运行。请等待，或在同目录新建会话"
                        )
                    opts.update(threadId=tid, excludeTurns=True)
                    if op == "fork":
                        if not last or last["status"] != "completed" or not last["id"]:
                            raise Problem("只能从已完成的最后一轮创建分支")
                        if a.get("lastTurnId") != last["id"]:
                            raise Problem("原会话已更新，请重新打开查看后再创建分支")
                        opts.update(lastTurnId=last["id"], deferGoalContinuation=True)
                        r = await self.rpc("thread/fork", opts)
                    else:
                        r = await self.resume(opts)
                t = row(r["thread"])
                if not t["id"] or t["id"] in self.sessions:
                    raise Problem("会话标识无效或重复，请刷新列表核对")
                if op == "take" and t["id"] != tid:
                    await self.rpc("thread/unsubscribe", {"threadId": t["id"]})
                    raise Problem("无法确认原会话，已取消加入")
                if op == "fork" and (
                    not t["id"] or t["id"] == tid or t["forkedFromId"] != tid
                ):
                    if t["id"] and t["id"] != tid:
                        await self.rpc("thread/unsubscribe", {"threadId": t["id"]})
                    raise Problem("无法确认分支来源，请刷新会话列表查看")
                if op == "create" and t["projectId"] != (pid or None):
                    await self.rpc("thread/unsubscribe", {"threadId": t["id"]})
                    raise Problem("未能确认新会话的项目归属，请刷新列表核对")
                joining = self.shared and op == "take"
                if joining and (tid in self.running or (r["thread"].get("status") or {}).get("type") == "active"):
                    await self.rpc("thread/unsubscribe", {"threadId": tid})
                    raise Problem("正在回复，请等本轮结束后再加入")
                matches = access_matches("default", {**r, "sandboxPolicy": r.get("sandbox")}, str(cwd))
                if not matches and (not joining or r.get("cwd") != str(cwd) or t["cwd"] != str(cwd)):
                    await self.rpc("thread/unsubscribe", {"threadId": t["id"]})
                    raise Problem("无法确认工作目录或沙箱策略，已取消加入")
                if op in ("create", "new") and not pid and not t["projectId"]:
                    try:
                        self.mark_assignment(t["id"], None)
                    except Problem:
                        await self.rpc("thread/unsubscribe", {"threadId": t["id"]})
                        raise
                else:
                    self.classify([t])
                self.known[t["id"]] = t
                t["model"] = r.get("model") or t["model"]
                t["effort"] = r.get("reasoningEffort") or t["effort"]
                self.sessions[t["id"]] = joined = Session(
                    provider=r.get("modelProvider") or r["thread"].get("modelProvider"),
                    settings={k: t[k] for k in ("model", "effort")},
                )
                if not matches:
                    # Never silently change a desktop profile (including read-only)
                    # or inherit a desktop grant. Require an explicit selection.
                    joined.access = "unknown"
                return t
            chat = self.sessions.get(tid)
            if not chat:
                raise Problem("请先加入这个会话")
            if op == "models":
                return await self.model_list(chat)
            if op == "access":
                if a.get("previous") != chat.access:
                    raise Problem("会话权限已改变，请刷新后重新选择")
                if a.get("mode") in ("full", "auto") and a.get("confirmed") is not True:
                    raise Problem("请先确认当前会话的授权范围")
                await self.set_access(tid, chat, a.get("mode"))
            elif op == "release":
                if chat.active or chat.approvals:
                    raise Problem("请等待任务结束或先停止任务")
                if chat.access in ("full", "auto"):
                    await self.set_access(tid, chat, "default")
                await self.rpc("thread/unsubscribe", {"threadId": tid})
                del self.sessions[tid]
            elif op == "answer":
                await self.answer(tid, chat, a)
            elif op == "approve":
                self.decide(chat, a.get("key"), a.get("decision"))
            elif op == "stop":
                if chat.desktop_turn:
                    raise Problem("请在电脑上停止电脑发起的任务")
                if not chat.active or chat.active != a.get("turn"):
                    raise Problem("该轮已经结束")
                await self.rpc(
                    "turn/interrupt", {"threadId": tid, "turnId": chat.active}
                )
            elif op == "send":
                if chat.access == "unknown" or a.get("access", "default") != chat.access:
                    raise Problem("会话权限未确认或已改变，请核对权限后重新发送")
                if chat.active or chat.approvals or tid in self.running or chat.sending:
                    raise Problem("本轮尚未结束，请等回复完成后再发送")
                if a.get("turn") is not None:
                    raise Problem("任务状态已改变，请刷新后确认")
                if "attachments" in a:
                    raise Problem("文件需要通过附件上传")
                inp = message_input(a, upload)
                options = self.turn_options(chat, a)
                if self.shared:
                    profile, _, approval, reviewer = ACCESS[chat.access]
                    options = dict(options, permissions=profile, approvalPolicy=approval,
                                   approvalsReviewer=reviewer, cwd=self.known[tid]["cwd"])
                chat.sending = True
                try:
                    if upload is not None:
                        upload.keep = True
                    r = await self.rpc("turn/start", {"threadId": tid, "input": inp, **options})
                except RpcRejected:
                    if upload is not None:
                        upload.keep = False
                    raise
                finally:
                    chat.sending = False
                if "model" in options:
                    chat.settings["effort"] = None
                chat.settings.update({k: options[k] for k in ("model", "effort") if k in options})
                self.known[tid].update(chat.settings)
                if r["turn"]["id"] != chat.finished and r["turn"]["status"] == "inProgress":
                    chat.active = r["turn"]["id"]
                    chat.desktop_turn = False
            else:
                raise Problem("不支持的操作")
            return self.state(tid)
