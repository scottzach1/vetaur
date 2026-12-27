"""The only tools that Claude gets for a deep review. They read from Git, and nothing else.

Claude Code starts this as its own program, and talks to it in JSON on standard input
and output (the Model Context Protocol).
"""

import json
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

from vetaur.model import as_dict, as_list, as_str, load_json
from vetaur.text import decode, visible, visible_name
from vetaur.upstream import (
    COMMIT,
    Change,
    Commit,
    Repository,
    UpstreamError,
    is_binary,
    limited_memory,
)

PAGE = 40_000
MAX_MATCHES = 200
MAX_LINE = 400
SEEN = "seen"
SPENT = "You have read as much as this review allows. Answer now with what you know."


@dataclass(frozen=True)
class Part:
    """One repository of the package, between two versions."""

    repository: Repository
    old: str | None
    new: str
    changes: dict[str, Change]

    def text(self, path: str) -> tuple[str, bool]:
        """Return what changed in a file, and whether that is all of it."""
        text, whole = self.repository.diff(self.changes[path])
        return visible(text), whole


def dump(parts: list[Part], allowance: int) -> str:
    """Write down what the other process needs."""
    return json.dumps(
        {
            "allowance": allowance,
            "parts": [
                {
                    "path": str(part.repository.path),
                    "old": part.old,
                    "new": part.new,
                    "changes": [[key, *change] for key, change in part.changes.items()],
                }
                for part in parts
            ],
        }
    )


def load(text: str) -> tuple[list[Part], int]:
    job = json.loads(text)
    parts = [
        Part(
            Repository(Path(part["path"])),
            part["old"],
            part["new"],
            {key: Change(*change) for key, *change in part["changes"]},
        )
        for part in job["parts"]
    ]
    return parts, int(job["allowance"])


class Tools:
    """Answers each call with text. A bad call is answered with what was wrong."""

    def __init__(self, parts: list[Part], allowance: int, seen: Callable[[int, str], None]) -> None:
        self.parts = parts
        self.left = allowance
        self.seen = seen
        self.pages: dict[tuple[int, str], set[int]] = {}

    def call(self, name: str, arguments: dict[str, object]) -> str:
        tools = {
            "read_change": self.read_change,
            "read_file": self.read_file,
            "list_files": self.list_files,
            "search": self.search,
            "log": self.log,
            "show_commit": self.show_commit,
        }
        if name not in tools:
            return "There is no such tool."
        if self.left <= 0:
            return SPENT
        try:
            result = tools[name](arguments)
        except (ValueError, UpstreamError) as error:
            result = f"That did not work: {error}"
        except MemoryError:
            result = "That did not work: it is too large"
        self.left -= len(result)
        return result

    def read_change(self, arguments: dict[str, object]) -> str:
        number, part = self._part(arguments)
        path = _text(arguments, "path")
        if path not in part.changes:
            raise ValueError("no file with that path changed")
        page = _number(arguments, "page")
        text, whole = part.text(path)
        text, count = _page(text, page)
        read = self.pages.setdefault((number, path), set())
        read.add(page)
        if whole and len(read) == count:
            self.seen(number, path)
        return text

    def read_file(self, arguments: dict[str, object]) -> str:
        _, part = self._part(arguments)
        path = _text(arguments, "path")
        commit = part.new
        if arguments.get("version") == "old":
            if part.old is None:
                raise ValueError("there is no old version")
            commit = part.old
        files = part.repository.files(commit)
        # Claude only knows a strange name as it is shown.
        # Another file can have that as its real name, so only what is shown counts.
        shown = path in files and visible_name(path) == path
        name = path if shown else next((p for p in files if visible_name(p) == path), "")
        mode, blob = files.get(name, ("", ""))
        if not blob:
            raise ValueError("no such file in that version")
        if mode == "160000":
            raise ValueError("it is another repository, which is not here")
        data = part.repository.blobs([blob])[blob]
        if data is None or is_binary(data):
            raise ValueError("it is binary or too large")
        return _page(visible(decode(data)), _number(arguments, "page"))[0]

    def list_files(self, arguments: dict[str, object]) -> str:
        _, part = self._part(arguments)
        start = _text(arguments, "start", "")
        files = sorted(part.repository.files(part.new))
        names = [name for p in files if (name := visible_name(p)).startswith(start)]
        return _page("\n".join(names), _number(arguments, "page"))[0]

    def search(self, arguments: dict[str, object]) -> str:
        _, part = self._part(arguments)
        text = _text(arguments, "text")
        kind = "-E" if arguments.get("regex") is True else "-F"
        try:
            output = part.repository.git(
                *("grep", "-n", "-I", "--no-color", "--full-name", "--no-recurse-submodules"),
                *(kind, "-e", text, part.new, "--"),
            )
        except UpstreamError as error:
            # Git ends with 1 if it finds nothing.
            if str(error).endswith("exit code 1"):
                return "Nothing was found."
            raise
        lines = decode(output).removesuffix("\n").split("\n")
        shown = [visible(ln.partition(":")[2][:MAX_LINE]) for ln in lines[:MAX_MATCHES]]
        if len(lines) > MAX_MATCHES:
            shown.append(f"and {len(lines) - MAX_MATCHES} more")
        return "\n".join(shown)

    def log(self, arguments: dict[str, object]) -> str:
        _, part = self._part(arguments)
        commits = part.repository.commits(None, part.new, limit=2000)
        return _page("\n".join(line(c) for c in commits), _number(arguments, "page"))[0]

    def show_commit(self, arguments: dict[str, object]) -> str:
        _, part = self._part(arguments)
        commit = _text(arguments, "commit")
        if not (COMMIT.fullmatch(commit) or re.fullmatch(r"[0-9a-f]{7,64}", commit)):
            raise ValueError("commit must be its hash")
        output = part.repository.git(
            *("show", "--no-ext-diff", "--no-textconv", "--no-color", "--no-show-signature"),
            *("--stat", "--patch", "--format=fuller", commit, "--"),
        )
        return _page(visible(decode(output)), _number(arguments, "page"))[0]

    def _part(self, arguments: dict[str, object]) -> tuple[int, Part]:
        number = _number(arguments, "source")
        if not 1 <= number <= len(self.parts):
            raise ValueError("there is no such source")
        return number, self.parts[number - 1]


def line(commit: Commit) -> str:
    """Show a commit on one line."""
    name, author, email, time, subject = commit
    who = f"{visible_name(author[:60])} <{visible_name(email[:80])}>"
    return f"{name[:12]} {time[:10]} {who} {visible_name(subject[:120])}"


def _page(text: str, page: int) -> tuple[str, int]:
    count = max(1, -(-len(text) // PAGE))
    if not 1 <= page <= count:
        raise ValueError(f"there are {count} pages")
    part = text[(page - 1) * PAGE : page * PAGE]
    return (part if count == 1 else f"(page {page} of {count})\n{part}"), count


def _text(arguments: dict[str, object], name: str, default: str | None = None) -> str:
    value = arguments.get(name, default)
    if not isinstance(value, str) or "\0" in value or (default is None and not value):
        raise ValueError(f"{name} must be text")
    return value


def _number(arguments: dict[str, object], name: str) -> int:
    value = arguments.get(name, 1)
    if type(value) is not int:
        raise ValueError(f"{name} must be a number")
    return value


def _tool(name: str, about: str, /, **more: tuple[str, str]) -> dict[str, object]:
    properties: dict[str, object] = {
        "source": {"type": "integer", "description": "Number of the source. 1 if left out."}
    }
    for key, (kind, meaning) in more.items():
        properties[key] = {"type": kind, "description": meaning}
    required = [key for key in more if key in {"path", "text", "commit"}]
    schema = {"type": "object", "properties": properties, "required": required}
    return {"name": name, "description": about, "inputSchema": schema}


NEXT = ("integer", "Which page, starting at 1.")
TOOLS = [
    _tool(
        "read_change",
        "Show what changed in one file of the list of changes.",
        path=("string", "The path exactly as in the list."),
        page=NEXT,
    ),
    _tool(
        "read_file",
        "Show a whole file of the source.",
        path=("string", "Its path."),
        version=("string", "new or old. new if left out."),
        page=NEXT,
    ),
    _tool(
        "list_files",
        "List the paths in the new version.",
        start=("string", "Only paths that start with this."),
        page=NEXT,
    ),
    _tool(
        "search",
        "Search every text file of the new version.",
        text=("string", "What to look for."),
        regex=("boolean", "Whether it is an extended regular expression."),
    ),
    _tool("log", "List the commits up to the new version, newest first.", page=NEXT),
    _tool(
        "show_commit",
        "Show the message and the changes of one commit.",
        commit=("string", "Its hash."),
        page=NEXT,
    ),
]


def answer(tools: Tools, message: dict[str, object]) -> dict[str, object] | None:
    """Return the reply to a message, or None if it needs none."""
    if "id" not in message:
        return None
    reply: dict[str, object] = {"jsonrpc": "2.0", "id": message["id"]}
    raw = message.get("params")
    params = as_dict(raw) if raw is not None else {}
    match message.get("method"):
        case "initialize":
            info = {"name": "source", "version": "1"}
            version = params.get("protocolVersion", "2025-06-18")
            result: dict[str, object] = {"protocolVersion": version, "serverInfo": info}
            reply["result"] = {**result, "capabilities": {"tools": {}}}
        case "ping":
            reply["result"] = {}
        case "tools/list":
            reply["result"] = {"tools": TOOLS}
        case "tools/call":
            text = tools.call(as_str(params.get("name")), as_dict(params.get("arguments") or {}))
            reply["result"] = {"content": [{"type": "text", "text": text}]}
        case _:
            reply["error"] = {"code": -32601, "message": "there is no such method"}
    return reply


def serve(directory: Path, lines: TextIO = sys.stdin, out: TextIO = sys.stdout) -> None:
    """Answer until Claude Code closes the input. Note every change it has read in full."""
    parts, allowance = load((directory / "job").read_text())
    with limited_memory(), (directory / SEEN).open("a", buffering=1) as seen:
        tools = Tools(parts, allowance, lambda *key: print(json.dumps(key), file=seen))
        for text in lines:
            if reply := answer(tools, as_dict(load_json(text))):
                print(json.dumps(reply), file=out, flush=True)


def read_seen(directory: Path) -> set[tuple[int, str]]:
    result: set[tuple[int, str]] = set()
    path = directory / SEEN
    for text in path.read_text().split("\n")[:-1] if path.exists() else []:
        number, name = as_list(load_json(text))
        result.add((int(str(number)), as_str(name)))
    return result
