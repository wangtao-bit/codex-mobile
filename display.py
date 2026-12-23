"""Project membership and the public, displayable subset of App Server items."""

import base64
import hashlib
import json
import os
import re
import secrets
import stat
from collections import OrderedDict
from pathlib import Path
from urllib.parse import unquote


def desktop():
    root = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
    try:
        state = json.loads((root / ".codex-global-state.json").read_text())
        if not isinstance(state, dict):
            return {}, {}, set(), []
        local = state.get("local-projects") or {}
        order = state.get("project-order") or []
        fallback = [
            {
                "id": k,
                "name": local[k]["name"],
                "roots": [{"path": p} for p in local[k]["rootPaths"]],
            }
            for k in dict.fromkeys([*order, *local])
            if k in local
        ]
        aliases = (
            state.get("app-server-project-id-by-legacy-project-id-by-host") or {}
        ).get("local:" + str(root), {})
        assignments = {
            k: v.get("projectId")
            for k, v in (state.get("thread-project-assignments") or {}).items()
            if isinstance(v, dict) and v.get("projectKind") == "local"
        }
        return (
            assignments,
            aliases,
            set(state.get("projectless-thread-ids") or []),
            fallback,
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}, {}, set(), []


def group(rows, projects, preferences):
    assignments, aliases, unassigned, _ = preferences
    ids = {p["id"] for p in projects}
    roots = sorted(
        (
            (Path(r["path"]), p["id"])
            for p in projects
            for r in p["roots"]
            if r.get("path") and Path(r["path"]).is_absolute()
        ),
        key=lambda x: len(x[0].parts),
        reverse=True,
    )
    for row in rows:
        tid = row["id"]
        assigned = assignments.get(tid)
        pid = next(
            (
                k
                for k in (row.get("projectId"), aliases.get(assigned), assigned)
                if k in ids
            ),
            None,
        )
        if not pid and tid not in unassigned:
            cwd = Path(os.path.normpath(row["cwd"]))
            pid = next((k for path, k in roots if cwd.is_relative_to(path)), None)
        row["projectId"] = pid


MAX_IMAGE = 24 * 1024 * 1024
FORMATS = {
    ".jpg": "jpeg",
    ".jpeg": "jpeg",
    ".png": "png",
    ".gif": "gif",
    ".webp": "webp",
}


def image_type(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "webp"
    return None


def load_local(path):
    # Walk each component without following links, including after registration.
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for component in path.parts[1:-1]:
            child = os.open(
                component, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY, dir_fd=fd
            )
            os.close(fd)
            fd = child
        with os.fdopen(
            os.open(path.name, os.O_NOFOLLOW | os.O_RDONLY | os.O_NONBLOCK, dir_fd=fd),
            "rb",
        ) as source:
            info = os.fstat(source.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_nlink != 1
                or info.st_size > MAX_IMAGE
            ):
                return None
            return source.read(MAX_IMAGE + 1)
    finally:
        os.close(fd)


class Pictures:
    """Session-local, bounded index; the browser never supplies a path."""

    def __init__(self):
        self.key = secrets.token_bytes(32)
        self.entries = OrderedDict()
        self.size = 0

    def add(self, src, cwd, attachment=False, *, viewed=False):
        if not isinstance(src, str) or not src:
            return ""
        if src.startswith("data:image/"):
            header, _, encoded = src.partition(",")
            if (
                not re.fullmatch("data:image/(png|gif|webp|jpeg);base64", header)
                or len(encoded) > MAX_IMAGE * 4 // 3 + 4
            ):
                return ""
            try:
                value = base64.b64decode(encoded, validate=True)
            except ValueError:
                return ""
            if not image_type(value) or len(value) > MAX_IMAGE:
                return ""
            raw = value
            size = len(raw)
        else:
            if len(src) > 4096 or "://" in src:
                return ""
            path = Path(src if attachment else unquote(src))
            base = Path(cwd or "/")
            if not path.is_absolute():
                path = base / path
            if (
                not path.is_absolute()
                or path.suffix.lower() not in FORMATS
                or any(p.startswith(".") or "\x00" in p for p in path.parts)
            ):
                return ""
            home = Path.home()
            allowed = (
                base.is_relative_to(home) and base != home and path.is_relative_to(base)
            ) or path.is_relative_to(home / "codex")
            if attachment:
                allowed = (
                    allowed
                    or path.is_relative_to(home)
                    # Only an App Server imageView can register a tool's temp file.
                    or (viewed and path.is_relative_to('/tmp'))
                    or (
                        path.parent == Path("/tmp")
                        and path.name.startswith("codex-clipboard-")
                    )
                )
            if not allowed:
                return ""
            value = path
            raw = os.fsencode(path)
            size = 0
        token = hashlib.blake2b(raw, key=self.key, digest_size=20).hexdigest()
        if token not in self.entries:
            self.entries[token] = (value, size)
            self.size += size
        self.entries.move_to_end(token)
        while len(self.entries) > 4096 or self.size > 96 * 1024 * 1024:
            self.size -= self.entries.popitem(last=False)[1][1]
        return "/picture/" + token

    def get(self, token):
        entry = self.entries.get(token)
        if not entry:
            return None
        value = entry[0]
        try:
            data = load_local(value) if isinstance(value, Path) else value
        except (OSError, ValueError):
            return None
        if not data or len(data) > MAX_IMAGE:
            return None
        kind = image_type(data)
        if not kind or (
            isinstance(value, Path) and FORMATS[value.suffix.lower()] != kind
        ):
            return None
        return data, "image/" + kind


# Keep Markdown intact for the parser; only register local image destinations.
IMAGE = re.compile(
    r'!\[[^\]\n]*\]\(<?([^\n]*?\.(?:jpg|jpeg|png|webp|gif))>?(?:\s+"[^"\n]*")?\)', re.I
)


def compact(item, pictures=None, cwd=None):
    kind = item["type"]
    parts = []
    images = []
    out = {"kind": kind, "status": item.get("status", ""), "id": item.get("id", "")}

    def picture(src, label="图片"):
        ref = pictures.add(src, cwd, True, viewed=kind == 'imageView') if pictures else ''
        images.append({"src": ref, "alt": label})

    def content(entries):
        for c in entries or []:
            if not isinstance(c, dict):
                continue
            typ = c.get("type")
            if typ in ("text", "inputText", "input_text"):
                parts.append(c.get("text") or "")
            elif typ == "localImage":
                picture(c.get("path"), Path(c.get("path") or "").name)
            elif typ in ("image", "inputImage", "input_image"):
                src = c.get("url") or c.get("imageUrl") or c.get("image_url")
                if c.get("data"):
                    src = "data:" + str(c.get("mimeType")) + ";base64," + c["data"]
                picture(src)
            elif typ in ("mention", "skill"):
                parts.append(c.get("name") or c.get("path") or "")
            elif typ in ("audio", "localAudio", "inputAudio", "input_audio"):
                parts.append("音频附件（暂不支持播放）")

    if kind == "userMessage":
        content(item["content"])
    elif kind in ("agentMessage", "plan"):
        parts.append(item.get("text") or "")
        for question in item.get("questions") or []:
            parts.append(question["title"])
            parts.extend("- " + label for label in question.get("options") or [])
        if item.get("phase") == "commentary":
            out["phase"] = "commentary"
    elif kind == "reasoning":
        parts = [s for s in item.get("summary") or [] if isinstance(s, str)]
        if not any(parts):
            return None
    elif kind == "commandExecution":
        parts = [item.get("command", ""), item.get("aggregatedOutput") or ""]
    elif kind == "fileChange":
        parts = [c["path"] + "\n" + c["diff"] for c in item["changes"]]
        out["files"] = list(dict.fromkeys(c["path"] for c in item["changes"]))
    elif kind in ("mcpToolCall", "dynamicToolCall"):
        parts.append(
            " / ".join(
                filter(
                    None,
                    [item.get("server") or item.get("namespace"), item.get("tool")],
                )
            )
        )
        content((item.get("result") or {}).get("content") or item.get("contentItems"))
        if item.get("error"):
            parts.append(item["error"].get("message") or "")
    elif kind == "functionCallOutput":
        parts.append(item.get("name") or "")
        if isinstance(item.get("output"), str):
            parts.append(item["output"])
        else:
            content(item.get("output"))
    elif kind == "webSearch":
        parts.append(
            item.get("query") or (item.get("action") or {}).get("url") or "网页搜索"
        )
    elif kind == "imageView":
        picture(item.get("path"), "查看的图片")
    elif kind == "imageGeneration":
        src = item.get("savedPath")
        if not src and item.get("result"):
            src = "data:image/png;base64," + item["result"]
        picture(src, "生成的图片")
        if item.get("failure"):
            parts.append(item["failure"].get("message") or "生成失败")
    elif kind in ("enteredReviewMode", "exitedReviewMode"):
        parts.append(item.get("review") or "代码审查")
    elif kind in ("subAgentActivity", "collabAgentToolCall"):
        parts.append(item.get("tool") or item.get("kind") or "子任务")
    elif kind == "contextCompaction":
        parts.append("已压缩上下文")
    elif kind == "sleep":
        parts.append("等待中" if item.get("status") == "inProgress" else "等待结束")
    else:
        return None
    out["text"] = ("\n\n" if kind == "reasoning" else "\n").join(parts)
    if images:
        out["images"] = images
    return enrich(out, pictures, cwd)


def enrich(out, pictures, cwd):
    if (
        pictures
        and out["kind"] in ("agentMessage", "userMessage", "plan", "reasoning")
        and "![" in out["text"]
    ):
        out["refs"] = {
            src: pictures.add(src, cwd)
            for src in IMAGE.findall(out["text"])
            if len(src) <= 4096
        }
    return out
