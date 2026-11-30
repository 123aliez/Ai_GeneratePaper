"""阶段材料的只读工作目录：统一为各 provider 执行浏览、读取和搜索。"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
from html import escape
from pathlib import Path
from xml.etree import ElementTree

REQUEST_RE = re.compile(r"<(?:list_files|read_file|search_files)\b[^<>]*?/>", re.S)
READ_TAG_RE = re.compile(r"<(?:list_files|read_file|search_files)\b")
MAX_READ_CHARS = 24_000
MAX_READ_LINES = 300
MAX_SEARCH_CHARS = 8_000
CORE_INPUTS = {"data-index.md", "idea.md", "brief.md", "input.md", "实验设置.md", "cross-chapter-state.md",
               "outline.md", "outline.zh.md", "final.md", "final.zh.md"}


def workspace_enabled(model) -> bool:
    """统一开关优先；保留旧 CLI 开关和显式模型配置的兼容行为。"""
    setting = os.getenv("AGENT_READ_MATERIALS")
    if setting is not None:
        return setting == "1"
    model_setting = getattr(model, "read_materials", None)
    if isinstance(model_setting, bool):
        return model_setting
    return os.getenv("CLAUDE_CLI_READ_MATERIALS", "1") == "1"


class Workspace:
    """只提供本阶段声明的材料，读取原路径，不复制作者材料。"""

    def __init__(self, docs, out_dir):
        import config
        paths = [str(Path(d.path).resolve()) for d in docs if d.path is not None]
        self.root = (Path(config.PROJECT_ROOT).resolve() if config.HAS_PROJECT else
                     Path(os.path.commonpath([str(Path(out_dir).resolve()), *paths])))
        self.docs = {}
        self.required = set()
        self.read = set()
        self.listed = False
        self.events = []
        self.coverage = {}
        self.content_hashes = {}
        self.manifest = []
        for index, doc in enumerate(docs, 1):
            if doc.path is not None:
                source = Path(doc.path).resolve()
                try:
                    path = source.relative_to(self.root).as_posix()
                except ValueError as exc:
                    raise ValueError(f"阶段材料超出论文工作目录：{doc.name}") from exc
                exists = source.is_file()
            else:
                # 动态摘录保留为阶段内存视图，不复制整套材料到临时目录。
                path, exists = f"@stage/{index:02d}.md", doc.text is not None
            self.manifest.append((doc.name, path, exists))
            if exists:
                self.docs[path] = doc
                if (doc.required or doc.name in CORE_INPUTS or doc.name.endswith("-check.md")
                        or doc.name.startswith(("draft-v", "review-v", "final:"))):
                    self.required.add(path)

    def prompt(self) -> str:
        lines = [f'<workspace root="{escape(str(self.root))}">',
                 "You are working in this paper's current project directory. The entries below are",
                 "a read-only manifest, NOT document contents. Python executes the read requests you",
                 "return; you do not execute code or write files yourself. Do not guess unseen contents.",
                 "FIRST inspect the current folder with <list_files path=\".\"/>. Then use",
                 '<read_file path="path from the manifest" start_line="1" line_count="300"/>',
                 "to read every required input through EOF before writing. Large reads return a",
                 "next_start_char value; continue with <read_file path=\"...\" start_char=\"N\"/>.",
                 "Other inputs are available to read or search as needed for the current task.",
                 '<search_files query="literal text" pattern="*"/> searches the listed sources.',
                 "You may return several requests together. Only declared stage inputs are readable;",
                 "paths are relative to the workspace root. No shell or write requests are available.",
                 "The sources and output rules in the system prompt still apply. Requests are handled",
                 "by Python just like reference <lookup> requests. Return scientific deliverables only",
                 "after reading their sources. Reading records are checked before files are accepted.",
                 "<documents>"]
        for name, path, exists in self.manifest:
            lines.append(f'<document name="{escape(name)}" path="{escape(path)}" '
                         f'required="{str(path in self.required).lower()}" '
                         f'status="{"available" if exists else "missing"}"/>')
        return "\n".join(lines + ["</documents>", "</workspace>"])

    def missing(self) -> list[str]:
        if not self.docs:
            return []
        # 读取后作者若改了核心文件，必须重新读，不能沿用旧内容的读取凭据。
        for path in list(self.required & self.read):
            try:
                digest = hashlib.sha256(self._load(path).encode("utf-8")).hexdigest()
            except (OSError, ValueError):
                digest = None
            if digest != self.content_hashes.get(path):
                self.read.discard(path)
                self.coverage.pop(path, None)
                self.content_hashes.pop(path, None)
        return (["list_files(.)"] if not self.listed else []) + sorted(self.required - self.read)

    def requests(self, reply) -> list[str]:
        return REQUEST_RE.findall(reply or "")[:8]

    def _load(self, path):
        doc = self.docs[path]
        if doc.path is not None:
            source = Path(doc.path).resolve()
            if not source.is_relative_to(self.root) or source != self.root / path:
                raise ValueError("source path changed or escaped the workspace")
        if doc.path is not None and doc.text is None and doc.max_chars is None:
            # 分段读取本身有输出上限，不再先按旧内联模式截断整份文件。
            body = source.read_text(encoding="utf-8-sig", errors="replace")
        else:
            body = doc.load()
        if body is None:
            raise ValueError("source is no longer available")
        return body

    def _record_read(self, path, body, start, end):
        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
        if self.content_hashes.get(path) != digest:
            self.coverage[path] = []
            self.read.discard(path)
            self.content_hashes[path] = digest
        if end > start or not body:
            intervals = sorted(self.coverage[path] + [(start, end)])
            merged = []
            for left, right in intervals:
                if merged and left <= merged[-1][1]:
                    merged[-1] = (merged[-1][0], max(right, merged[-1][1]))
                else:
                    merged.append((left, right))
            self.coverage[path] = merged
            if merged == [(0, len(body))]:
                self.read.add(path)

    def respond(self, request: str) -> str:
        """只读有界结果；失败的读取不计入读取记录。"""
        try:
            node = ElementTree.fromstring(request)
            if node.tag == "list_files":
                prefix = node.get("path", ".").strip().rstrip("/")
                if prefix == "@stage":
                    paths = sorted(p for p in self.docs if p.startswith("@stage/"))
                else:
                    directory = (self.root / (prefix or ".")).resolve()
                    if not directory.is_relative_to(self.root) or not directory.is_dir():
                        raise ValueError("directory is outside the workspace or does not exist")
                    paths = sorted((p.relative_to(self.root).as_posix() + ("/" if p.is_dir() else ""))
                                   for p in directory.iterdir() if not p.name.startswith("."))
                    if directory == self.root:
                        self.listed = True
                        if any(p.startswith("@stage/") for p in self.docs):
                            paths.append("@stage/ (stage excerpts)")
                result = "\n".join(paths[:200]) or "(empty directory)"
                result += "\nOnly the stage inputs in the manifest can be opened as source material."
            elif node.tag == "read_file":
                path = node.get("path", "")
                if path not in self.docs:
                    raise ValueError("path is not a declared input; copy a path from the manifest")
                start = int(node.get("start_line", "1"))
                count = int(node.get("line_count", str(MAX_READ_LINES)))
                if start < 1 or count < 1:
                    raise ValueError("start_line and line_count must be positive")
                count = min(count, MAX_READ_LINES)
                body = self._load(path)
                lines = body.splitlines(keepends=True)
                if "start_char" in node.attrib:
                    begin = int(node.attrib["start_char"])
                    if begin < 0:
                        raise ValueError("start_char must be nonnegative")
                    begin = min(begin, len(body))
                    end = min(len(body), begin + MAX_READ_CHARS)
                else:
                    begin = sum(len(line) for line in lines[:start - 1])
                    end = min(sum(len(line) for line in lines[:start - 1 + count]),
                              begin + MAX_READ_CHARS)
                self._record_read(path, body, begin, end)
                result = (f"Source: {path}; characters {begin}:{end} of {len(body)}; "
                          f"next_start_char={end if end < len(body) else 'EOF'}\n" + body[begin:end])
            elif node.tag == "search_files":
                query = node.get("query", "")
                if not query or len(query) > 200:
                    raise ValueError("query must contain 1–200 characters of literal text")
                pattern = node.get("pattern", "*")
                matches = []
                for path, doc in self.docs.items():
                    if fnmatch.fnmatchcase(path, pattern):
                        for number, line in enumerate(self._load(path).splitlines(), 1):
                            if query.casefold() in line.casefold():
                                matches.append(f"{path}:{number}: {line[:500]}")
                            if len(matches) >= 30:
                                break
                    if len(matches) >= 30:
                        break
                result = ("\n".join(matches) or "(no matches)")[:MAX_SEARCH_CHARS]
            else:
                raise ValueError("unknown read operation")
            event = dict(operation=node.tag, arguments=node.attrib, ok=True, characters=len(result))
        except (ElementTree.ParseError, ValueError, OSError) as exc:
            result = f"Read request failed: {exc}"
            event = dict(operation="invalid", ok=False)
        self.events.append(event)
        return "<workspace_result>\n" + escape(result, quote=False) + "\n</workspace_result>"

    def save_audit(self, out_dir, owner, deliverables):
        """每个阶段独立记录，既能检查门禁，也能追溯实际读取。"""
        name = ".".join(deliverables)
        path = Path(out_dir) / f"{name}.reads.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        missing = self.missing()
        data = dict(owner=owner, workspace=str(self.root), required=sorted(self.required),
                    read=sorted(self.read), coverage=self.coverage, listed=self.listed,
                    content_sha256=self.content_hashes, missing=missing, events=self.events)
        tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
