"""整篇组装(纯标准库,不调模型,不编译):各章终稿 → 交付物。

输出到 output/:
- paper.md / paper.zh.md   整篇初稿(英文 + 中文审阅版);`[TABLE: ...]` 已按 CSV 渲染,
                            `[[TAB:x]]` / `[[FIG:x]]` 已换成 Table N / Figure N
- latex/                   LaTeX 工程:main.tex + sections/*.tex + refs.bib(只含被引条目)
- 待补清单.md               缺数据 / 缺引用 / 缺设计细节 / 需核对的代码细节 / 未核验原因,按章列出
- 图表清单.md               每张图的编号、图题、数据来源和**绘图提示词**
- 数字溯源表.md             正文每个数字 → 值 → CSV 文件:行

CLI 在组装后编译 LaTeX;md→tex 是一个保守的转换器(标题/段落/列表/表格/公式/引用),
转换后会做静态检查(括号配平、引用 key 都在 refs.bib 里、标签不重复)。
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from . import results_tables as rt
from .citation_supplement import unknown_cite_keys
from .references import bib_entry_text, load_bib

MARKERS = [
    ("MISSING DATA", "缺数据:结果表里没有这个数字"),
    ("MISSING RESULT", "缺结果:结果表里没有这个结果"),
    ("UNKNOWN", "未知:材料里没有这个信息"),
    ("CITATION NEEDED", "缺引用:需要补一条文献"),
    ("DESIGN DETAIL NEEDED", "缺设计细节:idea.md 没写到"),
    ("IDEA NEEDED", "缺 idea:idea.md 没写到"),
    ("REFERENCE NEEDED", "缺文献:文献库里没有合适的"),
    ("FROM CODE — 需核对", "来自代码静态解析,需核对是否与实际实验一致"),
]
_MARKER_RE = re.compile(r"\[(" + "|".join(re.escape(m) for m, _ in MARKERS) + r")(?::[^\]]*)?\]")
_UNKNOWN_RES_RE = re.compile(r"⟨未知结果 ([^⟩]+)⟩")
_FIG_HEAD_RE = re.compile(r"^\[FIGURE\s+([\w\-]+)\s*:\s*(.+?)\]\s*$")
_REF_RE = re.compile(r"\[\[(TAB|FIG):([^\]]+)\]\]")
_SEC_RE = re.compile(r"\[\[SEC:([^\]]+)\]\]")
_LEADING_NUM_RE = re.compile(r"^\s*\d+(?:\.\d+)*[.)、]?\s+")


# ── 数据结构 ─────────────────────────────────────────────────────────────
@dataclass
class Chapter:
    folder: str
    title: str
    ctype: str
    number: int
    en: str = ""
    zh: str = ""
    status: str = ""                  # verified / unverified / ""
    reasons: list = field(default_factory=list)
    todo: str = ""
    used: list = field(default_factory=list)      # numbers-used.json 的 used 列表
    sections: list = field(default_factory=list)  # 大纲里的小节标题(用来统一标题层级)
    contract: list = field(default_factory=list)  # contract-check.md 的粗检提示(不含 skipped)


@dataclass
class Figure:
    number: int
    fid: str
    title: str
    chapter: str
    fields: dict


# ── 读取章节 ─────────────────────────────────────────────────────────────
def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""


ABSTRACT_MAX_WORDS = 250


def unify_inline_math(text: str) -> str:
    """行内数学统一成 $...$(模型常混用 \\(...\\)):Markdown 预览器多半不认 \\( \\)。
    围栏代码块里的内容不动。"""
    out, fence = [], False
    for line in text.splitlines():
        if line.strip().startswith(("```", "~~~")):
            fence = not fence
        out.append(line if fence else re.sub(r"\\\((.+?)\\\)", r"$\1$", line))
    return "\n".join(out) + ("\n" if text.endswith("\n") else "")


_CHAPTER_REF_RE = re.compile(r"\b(?:the|this|that)\s+(?:abstract|introduction|related[- ]work|method|methods|"
                             r"experimental[- ]setup|experiments?|results?|conclusion)\s+(?:chapter|section)\b", re.I)


_PART_NAMES = r"(?:Abstract|Introduction|Related Work|Method|Experimental Setup|Results|Conclusion)"
_BARE_PART_RE = re.compile(
    rf"\b(?:in|of|see|from|by)\s+{_PART_NAMES}\b(?!\s+(?:section|chapter))"
    rf"|\b{_PART_NAMES}\s+(?:provides?|presents?|shows?|supports?|reports?|describes?)\b")


def chapter_refs(text: str) -> list[str]:
    """"the method chapter" / 裸章名("in Results")这类指向其他章的指代
    (论文里应写 Section N,由 [[SEC:标题]] 占位符生成)。"""
    found = {m.group(0).lower() for m in _CHAPTER_REF_RE.finditer(text)}
    found |= {m.group(0) for m in _BARE_PART_RE.finditer(text)}
    return sorted(found)


_PROCESS_WORD_RE = re.compile(
    r"\b(?:the|this|that|these|those)\s+(?:supplied|provided|attached)\b"
    r"|\b(?:supplied|provided|attached)\s+(?:reference|data|result|material|idea|note|index|outline|"
    r"document|information|settings?)"
    r"|\b(?:data|reference|result)s?\s+index\b|\bevidence pack\b|\bidea\.md\b|\bthe (?:outline|brief)\b",
    re.I)


def process_words(text: str) -> list[str]:
    """把写作流程(输入材料、索引、大纲)写进论文正文的用语。"""
    return sorted({m.group(0).lower() for m in _PROCESS_WORD_RE.finditer(text)})


def collapse_abstract(text: str) -> str:
    """摘要只能一段:把正文里的多个段落并成一段(只做机械拼接,不改一个字)。
    标题行、表格、代码块、公式块不动;只有一段或含这类块时原样返回。"""
    if not text.strip():
        return text
    blocks = [b.strip() for b in re.split(r"\n\s*\n", text.strip()) if b.strip()]
    heads = [b for b in blocks if re.match(r"^#{1,6}\s", b)]
    paras = [b for b in blocks if b not in heads]
    if len(paras) <= 1 or any(re.match(r"^(```|~~~|\||\$\$|[-*]\s|\d+[.)]\s)", b) for b in paras):
        return text
    merged = " ".join(" ".join(b.split()) for b in paras)
    return "\n\n".join(heads + [merged]) + "\n"


def load_chapters(chapters_meta: list[dict], workspace: Path) -> list[Chapter]:
    out = []
    for meta in chapters_meta:
        folder = workspace / meta["folder"]
        ch = Chapter(folder=meta["folder"], title=meta["title"], ctype=meta.get("type", ""),
                     number=int(meta.get("number", len(out) + 1)),
                     en=_read(folder / "final.md"), zh=_read(folder / "final.zh.md"),
                     todo=_read(folder / "todo.md"),
                     sections=[str(x) for x in meta.get("sections", [])])
        ch.en, ch.zh = unify_inline_math(ch.en), unify_inline_math(ch.zh)
        if ch.ctype in {"intro", "abstract", "conclusion"}:
            # 已审大纲的小节保留为写作要点，交付时按连续正文排版。
            for lang in ("en", "zh"):
                body, _ = normalize_headings(getattr(ch, lang), ch.title, ch.sections)
                setattr(ch, lang, re.sub(r"(?m)^\x00H\d+\x00.*$\n?", "", body))
        if ch.ctype == "abstract":
            ch.en, ch.zh = collapse_abstract(ch.en), collapse_abstract(ch.zh)
        vtext = _read(folder / "verification.md")
        if "Status: UNVERIFIED" in vtext:
            ch.status = "unverified"
            ch.reasons = [ln[2:].strip() for ln in vtext.splitlines() if ln.startswith("- ")]
        elif "Status: VERIFIED" in vtext:
            ch.status = "verified"
        try:
            ch.used = json.loads(_read(folder / "numbers-used.json") or "{}").get("used", [])
        except ValueError:
            ch.used = []
        # 契约粗检只进待补清单。skipped(多类型章)不是提示,不收录。
        ch.contract = [ln[len("- [CONTRACT] "):].strip()
                       for ln in _read(folder / "contract-check.md").splitlines()
                       if ln.startswith("- [CONTRACT] ") and not ln[len("- [CONTRACT] "):].startswith("skipped:")]
        out.append(ch)
    return out


# ── 图/表占位符 ───────────────────────────────────────────────────────────
def parse_figure_blocks(text: str) -> list[dict]:
    """文本里的 [FIGURE id: 图题] 占位块 → [{id,title,start,end,fields}]。块到空行结束。"""
    lines = text.splitlines()
    blocks, i = [], 0
    while i < len(lines):
        m = _FIG_HEAD_RE.match(lines[i].strip())
        if not m:
            i += 1
            continue
        j = i + 1
        body = []
        while (j < len(lines) and lines[j].strip() and not lines[j].startswith("\x00H")
               and not lines[j].strip().startswith(("[FIGURE", "[TABLE"))):
            body.append(lines[j].strip().replace("\x00", ""))
            j += 1
        fields: dict = {}
        key = None
        for ln in body:
            fm = re.match(r"^(Type|Width|Note|Data|Source|Supports)\s*[.:：]\s*(.*)$", ln, re.IGNORECASE)
            if fm:
                key = fm.group(1).capitalize()
                fields[key] = fm.group(2).strip()
            elif key:
                fields[key] += " " + ln
        title = m.group(2).strip().rstrip(".。")
        note = fields.get("Note", "")
        if title and re.match(re.escape(title) + r"(?=$|[\s.(。])", note, re.I):
            rest = note[len(title):].lstrip()
            if rest.startswith("(") and ")" in rest:
                expansion, rest = rest.split(")", 1)
                title += " " + expansion + ")"
            fields["Note"] = rest.lstrip(".。 ")
        blocks.append({"id": m.group(1), "title": title, "start": i, "end": j,
                       "fields": fields})
        i = j
    return blocks


def fill_figure_fields(text: str, settings: str) -> str:
    """仅用同一图标识下作者明确填写的字段补缺，按行倒序替换以保持块的位置。"""
    lines = text.splitlines()
    sources = {}
    for section in re.split(r"(?m)^#{1,6}\s+", settings):
        match = re.search(r"(?:图标识|Figure ID)\s*[:：]?\s*\x60([\w-]+)\x60", section, re.I)
        if match:
            fields = re.findall(r"(?im)^-\s*(Note|Source|Data|Supports|Type|Width)(?:（[^）]*）)?\s*[:：]\s*(.+)$", section)
            sources[match[1]] = {k.capitalize(): v.strip() for k, v in fields}
    for block in reversed(parse_figure_blocks(text)):
        fields = block["fields"]
        changed = False
        for key, value in sources.get(block["id"], {}).items():
            if not fields.get(key) or _MARKER_RE.fullmatch(fields[key]):
                fields[key] = value
                changed = True
        if changed:
            lines[block["start"]+1:block["end"]] = [f"{k}: {v}" for k, v in fields.items()]
    return "\n".join(lines)


def _slug(text: str) -> str:
    """LaTeX 标签 / 文件名用的 ASCII 短名。含非 ASCII(如中文表名)时加哈希后缀,
    保证不同名字不会撞成同一个标签。"""
    base = re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-").lower()
    if text.isascii() and base:
        return base
    import hashlib
    return (base or "x") + "-" + hashlib.sha1(text.encode("utf-8")).hexdigest()[:6]


def _strip_num(title: str) -> str:
    return _LEADING_NUM_RE.sub("", title).strip()


def _norm_title(title: str) -> str:
    return re.sub(r"\s+", " ", _strip_num(title)).strip().lower()


def normalize_headings(text: str, chapter_title: str,
                       sections: list[str] | None = None) -> tuple[str, list[tuple[int, str]]]:
    """返回 (正文, [(相对层级, 标题)])。相对层级 1 = 章下一级小节。

    规则:最浅层级的标题恰好一个、是第一个标题、且后面还有更深的小节标题 → 它就是章标题
    (丢弃,用大纲里的章名);否则它本身就是小节(不删)。代码围栏与 $$ 公式块里的 `#` 行
    不是标题。标题行在正文里以哨兵 `\x00H<level>\x00<title>` 表示;输入里本来就带的
    控制字符先清掉,免得伪造哨兵。
    """
    text = text.replace("\x00", "")
    lines = text.splitlines()
    heads, fence, math = [], False, False
    for i, ln in enumerate(lines):
        st = ln.strip()
        if st.startswith("```") or st.startswith("~~~"):
            fence = not fence
            continue
        if not fence and st == "$$":
            math = not math
            continue
        if fence or math:
            continue
        m = re.match(r"^(#{1,6})\s+(.*?)\s*$", ln)
        if m:
            heads.append((i, len(m.group(1)), m.group(2)))
    if not heads:
        return text, []
    if sections:
        known = {_norm_title(t) for t in sections}
        if any(_norm_title(h[2]) in known for h in heads):
            return _normalize_by_outline(lines, heads, chapter_title, known)
    shallow = min(h[1] for h in heads)
    top = [h for h in heads if h[1] == shallow]
    drop_first = len(top) == 1 and heads[0][1] == shallow and len(heads) > 1
    # 整章只有一个标题且与章名相同(摘要、结论常见):不留一个同名的小节标题
    if len(heads) == 1 and _strip_num(heads[0][2]).lower() == _strip_num(chapter_title).lower():
        drop_first = True
    base = shallow + (1 if drop_first else 0)
    heading_idx = {h[0]: h for h in heads}
    out, collected = [], []
    for i, ln in enumerate(lines):
        if i in heading_idx:
            _, level, title = heading_idx[i]
            if drop_first and level == shallow:
                continue
            rel = max(1, level - base + 1)
            title = _strip_num(title)
            collected.append((rel, title))
            out.append(f"\x00H{rel}\x00{title}")
        else:
            out.append(ln)
    return "\n".join(out), collected


def _normalize_by_outline(lines, heads, chapter_title, known):
    """按大纲统一层级:大纲里的小节一律是相对层级 1(模型常把同级小节写成 ## / ###
    混用);章名标题丢弃;其余更细的标题相对于它所在小节的原层级下移。"""
    heading_idx = {h[0]: h for h in heads}
    out, collected = [], []
    section_level = None
    for i, ln in enumerate(lines):
        if i not in heading_idx:
            out.append(ln)
            continue
        _, level, title = heading_idx[i]
        key = _norm_title(title)
        if key == _norm_title(chapter_title) and (key not in known or len(heads) == 1):
            continue
        if key in known:
            section_level, rel = level, 1
        elif section_level is None:
            rel = 1
        else:
            rel = max(2, level - section_level + 1)
        collected.append((rel, _strip_num(title)))
        out.append(f"\x00H{rel}\x00{_strip_num(title)}")
    return "\n".join(out), collected


# ── paper.md ─────────────────────────────────────────────────────────────
@dataclass
class Numbering:
    tables: dict = field(default_factory=dict)    # 表名 → 号
    figures: dict = field(default_factory=dict)   # 图 id → 号
    figure_list: list = field(default_factory=list)
    sections: dict = field(default_factory=dict)  # 规范化标题 → "4" / "4.2"
    chapter_labels: dict = field(default_factory=dict)  # 章 folder → "4"
    section_labels: dict = field(default_factory=dict)  # (folder, 小节序号) → "4.2"
    figure_assets: dict = field(default_factory=dict)  # 图标识 → 作者提供的原图路径


def number_items(chapters: list[Chapter]) -> Numbering:
    """按出现顺序给表/图编号(跨章连续)。"""
    num = Numbering()
    n_chapter = 0
    for ch in chapters:
        if ch.en.strip() and ch.ctype != "abstract":
            n_chapter += 1
            num.chapter_labels[ch.folder] = str(n_chapter)
            num.sections.setdefault(_norm_title(ch.title), str(n_chapter))
            if ch.ctype in {"intro", "conclusion"}:
                for title in ch.sections:
                    num.sections.setdefault(_norm_title(title), str(n_chapter))
            _, heads = normalize_headings(ch.en, ch.title, ch.sections)
            n_sub = 0
            for rel, title in heads:
                if rel == 1:
                    n_sub += 1
                    label = f"{n_chapter}.{n_sub}"
                    num.section_labels[(ch.folder, n_sub)] = label
                    num.sections.setdefault(_norm_title(title), label)
        for p in rt.find_table_placeholders(ch.en):
            if p["name"].lower().startswith("ref_"):
                continue
            if p["name"] not in num.tables:
                num.tables[p["name"]] = len(num.tables) + 1
        for b in parse_figure_blocks(ch.en):
            if b["id"] not in num.figures:
                num.figures[b["id"]] = len(num.figures) + 1
                num.figure_list.append(Figure(num.figures[b["id"]], b["id"], b["title"],
                                              ch.folder, b["fields"]))
    return num


def _section_ref(m, num: Numbering) -> str:
    label = num.sections.get(_norm_title(m.group(1)))
    return f"Section {label}" if label else f"[SEC:{m.group(1).strip()}?]"


def _replace_refs_md(text: str, num: Numbering) -> str:
    text = _SEC_RE.sub(lambda m: _section_ref(m, num), text)
    def sub(m):
        kind, name = m.group(1), m.group(2).strip()
        table = num.tables if kind == "TAB" else num.figures
        if name in table:
            return f"{'Table' if kind == 'TAB' else 'Figure'} {table[name]}"
        return m.group(0)
    return _REF_RE.sub(sub, text)


def _expand_tables_md(text: str, tables: dict, num: Numbering) -> str:
    by_name = {t.name: t for t in tables.values()}
    def sub(m):
        p = rt.parse_table_placeholder(m.group("body"))
        t = by_name.get(p["name"])
        if t is None or not t.is_grid:
            return f"**[TABLE `{p['name']}` 在结果目录里不存在 — 见待补清单]**"
        try:
            return rt.render_table_markdown(t, p["caption"], p["note"], num.tables.get(p["name"], 0), cols=p.get("cols"), panels=p.get("layout") == "panels")
        except ValueError as exc:
            return f"**[TABLE {p['name']}: {exc}]**"
    return rt.TABLE_PLACEHOLDER_RE.sub(sub, text)


def _figure_block_md(block: dict, number: int, asset: str = "") -> str:
    f = block["fields"]
    if asset:
        asset = f"latex/figures/fig{number}-{_slug(block['id'])}{Path(asset).suffix.lower()}"
    lines = ([f"![{block['title']}]({asset})"] if asset else [])
    lines.append(f"> **Figure {number}. {block['title']}**" + ("" if asset else " *(待补图,见《图表清单.md》)*"))
    if f.get("Note"):
        lines.append(f"> {f['Note']}")
    return "\n".join(lines)


def build_paper_md(chapters: list[Chapter], num: Numbering, tables: dict, lang: str = "en") -> str:
    parts = []
    for ch in chapters:
        text = ch.en if lang == "en" else (ch.zh or ch.en)
        if not text.strip():
            parts.append(f"## {ch.title}\n\n**[本章没有生成终稿 — 见待补清单]**\n")
            continue
        body, _heads = normalize_headings(text, ch.title, ch.sections)
        # 图占位块 → 图注块
        lines = body.splitlines()
        blocks = {b["start"]: b for b in parse_figure_blocks(body)}
        out, i = [], 0
        while i < len(lines):
            if i in blocks:
                b = blocks[i]
                out.append(_figure_block_md(b, num.figures.get(b["id"], 0), num.figure_assets.get(b["id"], "")))
                i = b["end"]
                continue
            out.append(lines[i])
            i += 1
        body = "\n".join(out)
        body = _expand_tables_md(body, tables, num)
        body = _replace_refs_md(body, num)
        n_sub = [0]

        def heading(m, ch=ch, n_sub=n_sub):
            rel, title = int(m.group(1)), m.group(2)
            if rel == 1:
                n_sub[0] += 1
                label = num.section_labels.get((ch.folder, n_sub[0]))
                title = f"{label} {title}" if label else title
            return "#" * (rel + 2) + " " + title
        body = re.sub(r"\x00H(\d)\x00(.*)", heading, body)
        label = num.chapter_labels.get(ch.folder)
        parts.append(f"## {label + ' ' if label else ''}{ch.title}\n\n{body.strip()}\n")
    return "\n".join(parts).strip() + "\n"


# ── md → LaTeX ───────────────────────────────────────────────────────────
# 保护区:行内数学 + 白名单命令(引用 / 交叉引用 / 标签 / 少量排版)。白名单之外的反斜杠
# 一律转义——模型写的文本、图题、作者字段不能夹带 \input / \write18 之类的命令。
_SAFE_CMDS = (r"(?:(?:paren|text|auto|foot|smart|super)?cite[a-zA-Z]*|ref|eqref|label|textbf|textit|"
              r"emph|texttt|todo|url|mathbf|mathrm|mathcal|mathbb|boldsymbol)")
_PROTECT_RE = re.compile(
    r"(\$(?!\s)[^$\n]*?(?<!\s)\$"                                           # 行内数学($5 and $10 不算)
    r"|\\\(.+?\\\)"                                                      # \( ... \)
    rf"|\\{_SAFE_CMDS}\*?(?:\[[^\]]*\])*(?:\{{(?:[^{{}}]|\{{[^{{}}]*\}})*\}})*)")
_DANGEROUS_RE = re.compile(
    r"\\(?:input|include|includeonly|write|openout|openin|read|immediate|catcode|def|edef|gdef|xdef|"
    r"let|csname|usepackage|RequirePackage|documentclass|newcommand|renewcommand|providecommand|loop|"
    r"special|pdfshellescape|directlua|lstinputlisting|verbatiminput|InputIfFileExists)(?![A-Za-z])"
    r"|\^\^")                                                           # ^^ 字符转换可绕过命令黑名单
_SAFE_ENVS = { "equation", "equation*", "align", "align*", "gather", "gather*", "multline", "multline*",
              "split", "cases", "aligned", "array", "matrix", "pmatrix", "bmatrix"}
_TEX_SPECIALS = {"&": r"\&", "%": r"\%", "_": r"\_", "#": r"\#", "{": r"\{", "}": r"\}",
                 "~": r"\textasciitilde{}", "^": r"\textasciicircum{}", "$": r"\$"}
_UNICODE_TEX = {"α": r"$\alpha$", "λ": r"$\lambda$", "ŷ": r"$\hat{y}$", "≥": r"$\geq$", "≤": r"$\leq$", "×": r"$\times$", "±": r"$\pm$", "→": r"$\rightarrow$",
                "←": r"$\leftarrow$", "↑": r"$\uparrow$", "↓": r"$\downarrow$", "≈": r"$\approx$",
                "≠": r"$\neq$", "∈": r"$\in$", "∞": r"$\infty$", "−": "-", "–": "--", "—": "---",
                "“": "``", "”": "''", "‘": "`", "’": "'", "…": r"\ldots{}", "†": r"\dag{}"}


def _escape_plain(text: str) -> str:
    # 正文可同时含百分号及其 LaTeX 写法，统一后只转义一次。
    text = text.replace(r"\%", "%")
    out = []
    for ch in text:
        out.append(r"\textbackslash{}" if ch == "\\" else _TEX_SPECIALS.get(ch, _UNICODE_TEX.get(ch, ch)))
    return "".join(out)


def _inline_to_tex(text: str, num: Numbering) -> str:
    # 模型常把公式引用写成 $\eqref{...}$;eqref 本身就进数学模式,不该再包 $ $
    text = re.sub(r"\$\s*(\\eqref\{[^}]+\})\s*\$", r"\1", text)
    # 交叉引用
    def ref(m):
        kind, name = m.group(1), m.group(2).strip()
        table = num.tables if kind == "TAB" else num.figures
        if name in table:
            return ("Table " if kind == "TAB" else "Figure ") + r"\ref{" + \
                   ("tab:" if kind == "TAB" else "fig:") + _slug(name) + "}"
        return f"[{kind}:{name}?]"
    text = _REF_RE.sub(ref, text)
    text = _SEC_RE.sub(lambda m: _section_ref(m, num), text)
    # 标记 → \todo
    text = _MARKER_RE.sub(lambda m: "\x01" + m.group(1) + "\x02", text)
    text = _UNKNOWN_RES_RE.sub(lambda m: "\x01unknown result " + m.group(1) + "\x02", text)
    pieces, last = [], 0
    for m in _PROTECT_RE.finditer(text):
        pieces.append(_style(_escape_plain(text[last:m.start()])))
        span = m.group(0)
        if _DANGEROUS_RE.search(span):
            span = _escape_plain(span)
        elif re.match(r"\\(?:textbf|textit|emph|texttt)\{", span):
            span = re.sub(r"(?<!\\)([&%#_])", r"\\\1", span)      # 排版命令参数里的特殊字符仍要转义
        pieces.append(span)
        last = m.end()
    pieces.append(_style(_escape_plain(text[last:])))
    out = "".join(pieces)
    return re.sub(r"\x01([^\x02]*)\x02",
                  lambda m: r"\todo{" + m.group(1).replace("—", "---").replace("需核对", "to check") + "}", out)


def _style(escaped: str) -> str:
    escaped = re.sub(r"`([^`]+)`", r"\\texttt{\1}", escaped)
    escaped = re.sub(r"\*\*([^*]+)\*\*", r"\\textbf{\1}", escaped)
    escaped = re.sub(r"(?<![\w*])\*([^*\n]+)\*(?![\w*])", r"\\textit{\1}", escaped)
    escaped = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"\1", escaped)
    return escaped


def _md_table_to_tex(rows: list[list[str]], num: Numbering) -> str:
    columns = max(map(len, rows))
    cells = [row + [""] * (columns - len(row)) for row in rows]
    wide = columns >= 4 or max(sum(map(len, row)) for row in cells) >= 65
    env = "table*" if wide else "table"
    widths = [max(map(len, column)) for column in zip(*cells)]
    wrapped = any(w > 22 for w in widths)
    colspec = "".join(r">{\raggedright\arraybackslash}X" if w > 22 else "l" for w in widths)
    out = [rf"\begin{{{env}}}[t]", r"\centering", r"\small"]
    if wrapped:
        out.append(rf"\begin{{tabularx}}{{\linewidth}}{{{colspec}}}")
    else:
        out.extend([r"\setbox0=\hbox{", rf"\begin{{tabular}}{{{colspec}}}"])
    out.append(r"\toprule")
    for i, row in enumerate(cells):
        out.append(" & ".join(_inline_to_tex(cell, num) for cell in row) + r" \\")
        if i == 0:
            out.append(r"\midrule")
    out.append(r"\bottomrule")
    if wrapped:
        out.append(r"\end{tabularx}")
    else:
        out.extend([r"\end{tabular}}", r"\noindent\makebox[\linewidth][c]{\ifdim\wd0>\linewidth\resizebox{\linewidth}{!}{\box0}\else\box0\fi}\par"])
    out.append(rf"\end{{{env}}}")
    return "\n".join(out)


def _wide_figure(block: dict, num: Numbering) -> bool:
    fields = block["fields"]
    width = fields.get("Width", "").casefold()
    if width in {"wide", "single"}:
        return width == "wide"
    # 旧占位块没有 Width，多面板图可从既有图注识别。
    note = fields.get("Note", "")
    if re.search(r"\b(?:each panel|multi[- ]panel|panels)\b|\(b\)|多面板", note, re.I):
        return True
    asset = num.figure_assets.get(block["id"])
    if not asset:
        return False
    try:
        if Path(asset).suffix.lower() == ".pdf":
            result = subprocess.run(["pdfinfo", "-f", "1", "-l", "1", str(asset)],
                                    capture_output=True, text=True, timeout=5, check=True)
            size = re.search(r"size:\s*([\d.]+) x ([\d.]+) pts", result.stdout)
            if not size:
                return False
            w, h = map(float, size.groups())
        else:
            from PIL import Image
            with Image.open(asset) as im:
                w, h = im.size
        return w >= 1.6 * h
    except (ImportError, OSError, ValueError, subprocess.SubprocessError):
        return False


def _figure_tex(block: dict, number: int, num: Numbering) -> str:
    f = block["fields"]
    caption = block["title"]
    if f.get("Note"):
        caption += (" " if caption.endswith(("!", "?", "！", "？")) else ". ") + f["Note"]
    stem = f"figures/fig{number}-{_slug(block['id'])}"
    wide = _wide_figure(block, num)
    env = "figure*" if wide else "figure"
    width = r"\linewidth" if wide else r"0.8\linewidth"
    box = (r"\fbox{\parbox[c][3cm][c]{\dimexpr" + width + r"-2\fboxsep-2\fboxrule\relax}{\centering Figure " + str(number)
           + r" --- to be supplied\\ (see the figure list)}}")
    for ext in reversed((".pdf", ".png", ".jpg", ".jpeg")):
        box = (rf"\IfFileExists{{{stem}{ext}}}{{\includegraphics[width={width}]{{{stem}{ext}}}}}"
               + "{" + box + "}")
    return "\n".join([rf"\begin{{{env}}}[t]", r"\centering", box,
                      rf"\caption{{{_inline_to_tex(caption, num)}}}", rf"\label{{fig:{_slug(block['id'])}}}",
                      rf"\end{{{env}}}"])


def _guard_block(chunk: list[str], env: str | None = None) -> list[str]:
    """原样放行的公式 / 环境块:环境不在白名单、或含 \\input \\write 之类的危险原语时,
    改成转义后的 verbatim 块并标 \\todo,不让模型文本在编译时读文件 / 执行命令。"""
    text = "\n".join(chunk)
    if (env is not None and env not in _SAFE_ENVS) or _DANGEROUS_RE.search(text):
        safe = [ln.replace(r"\end{verbatim}", r"\end {verbatim}") for ln in chunk]
        return [r"\todo{unsafe LaTeX block shown verbatim}", r"\begin{verbatim}", *safe, r"\end{verbatim}"]
    if chunk and chunk[0] == r"\[" and chunk[-1] == r"\]":
        # 独立公式由 LaTeX 自动编号，显式指定的数学环境照原样输出。
        body = chunk[1:-1]
        # 作者用独立的 \qquad 分隔两个完整定义时可安全折行，保留同一公式编号。
        left, separator, right = "\n".join(body).partition("\n" + r"\qquad" + "\n")
        if (separator and left.rstrip().endswith(",") and "=" in right
                and left.count("{") == left.count("}")
                and left.count(r"\left") == left.count(r"\right") and r"\begin" not in left):
            body = [r"\begin{gathered}", left + r" \\", right, r"\end{gathered}"]
        elif len(body) == 1 and re.fullmatch(r"[^%&#$]+", body[0]) and not re.search(
                r"\\(?:begin|end|label|tag|notag|nonumber)\b|\\\\", body[0]):
            # 单行公式按实际宽度缩小，公式编号仍由外层 equation 生成。
            body = [r"\setbox0=\hbox{$\displaystyle " + body[0] + r"$}",
                    r"\ifdim\wd0>\columnwidth\resizebox{\columnwidth}{!}{\box0}\else\box0\fi"]
        return [r"\begin{equation}", *body, r"\end{equation}"]
    return list(chunk)


def md_to_tex(md: str, num: Numbering, tables: dict, *, level_offset: int = 0) -> str:
    by_name = {t.name: t for t in tables.values()}
    lines = md.splitlines()
    blocks = {b["start"]: b for b in parse_figure_blocks(md)}
    out: list[str] = []
    para: list[str] = []
    list_stack: list[tuple[int, str]] = []        # (缩进, itemize/enumerate)
    i = 0

    def flush_para():
        if para:
            out.append(_inline_to_tex(" ".join(para), num))
            out.append("")
            para.clear()

    def close_lists(to_indent=-1):
        while list_stack and list_stack[-1][0] > to_indent:
            out.append(rf"\end{{{list_stack.pop()[1]}}}")

    while i < len(lines):
        raw = lines[i]
        line = raw.rstrip()
        stripped = line.strip()
        if i in blocks:
            flush_para(); close_lists()
            b = blocks[i]
            out.append(_figure_tex(b, num.figures.get(b["id"], 0), num))
            out.append("")
            i = b["end"]
            continue
        hm = re.match(r"^\x00H(\d)\x00(.*)$", stripped)
        if hm:
            flush_para(); close_lists()
            rel = int(hm.group(1)) + level_offset
            cmd = {1: "subsection", 2: "subsubsection"}.get(rel, "paragraph")
            out.append(rf"\{cmd}{{{_inline_to_tex(hm.group(2), num)}}}")
            out.append("")
            i += 1
            continue
        tm = rt.TABLE_PLACEHOLDER_RE.match(line)
        if tm:
            flush_para(); close_lists()
            p = rt.parse_table_placeholder(tm.group("body"))
            t = by_name.get(p["name"])
            if t is not None and t.is_grid:
                try:
                    out.append(rt.render_table_latex(t, p["caption"], p["note"], f"tab:{_slug(p['name'])}", cols=p.get("cols"), panels=p.get("layout") == "panels"))
                except ValueError as exc:
                    out.append(rf"\todo{{{_escape_plain(str(exc))}}}")
            else:
                out.append(rf"\todo{{table {_escape_plain(p['name'])} not found}}")
            out.append("")
            i += 1
            continue
        if stripped.startswith("```"):
            flush_para(); close_lists()
            j = i + 1
            code = []
            while j < len(lines) and not lines[j].strip().startswith("```"):
                code.append(lines[j])
                j += 1
            code = [ln.replace(r"\end{verbatim}", r"\end {verbatim}") for ln in code]   # 不让内容提前结束环境
            out += [r"\begin{verbatim}", *code, r"\end{verbatim}", ""]
            i = j + 1
            continue
        if stripped.startswith(("$$", r"\[", r"\begin{")):
            flush_para(); close_lists()
            if stripped.startswith(r"\begin{"):
                env = re.match(r"\\begin\{([^}]+)\}", stripped).group(1)
                j = i
                chunk = []
                while j < len(lines):
                    chunk.append(lines[j])
                    if rf"\end{{{env}}}" in lines[j]:
                        break
                    j += 1
                out += _guard_block(chunk, env) + [""]
                i = j + 1
                continue
            closer = "$$" if stripped.startswith("$$") else r"\]"
            first_line, end, suffix = stripped[2:].partition(closer)
            if end:
                out += _guard_block([r"\[", first_line.strip(), r"\]"]) + [""]
                if suffix.strip():
                    para.append(suffix.strip())
                i += 1
                continue
            j = i + 1
            chunk = [first_line.strip()] if first_line.strip() else []
            while j < len(lines) and lines[j].strip() != closer and not lines[j].strip().endswith(closer):
                chunk.append(lines[j])
                j += 1
            if j < len(lines) and lines[j].strip() not in (closer,):
                chunk.append(lines[j].strip()[: -len(closer)])
            out += _guard_block([r"\[", *chunk, r"\]"]) + [""]
            i = j + 1
            continue
        if "|" in stripped and stripped.startswith("|") and i + 1 < len(lines) and \
                re.match(r"^\s*\|?[\s:\-|]+\|[\s:\-|]*$", lines[i + 1]):
            flush_para(); close_lists()
            rows = []
            j = i
            while j < len(lines) and lines[j].strip().startswith("|"):
                if not re.match(r"^\s*\|?[\s:\-|]+\|[\s:\-|]*$", lines[j]):
                    rows.append([c.strip() for c in lines[j].strip().strip("|").split("|")])
                j += 1
            out += [_md_table_to_tex(rows, num), ""]
            i = j
            continue
        bm = re.match(r"^(\s*)([-*+]|\d+[.)])\s+(.*)$", line)
        if bm:
            flush_para()
            indent = len(bm.group(1).expandtabs(4))
            kind = "enumerate" if bm.group(2)[0].isdigit() else "itemize"
            close_lists(indent)
            if list_stack and list_stack[-1][0] == indent and list_stack[-1][1] != kind:
                out.append(rf"\end{{{list_stack.pop()[1]}}}")
            if not list_stack or list_stack[-1][0] < indent:
                out.append(rf"\begin{{{kind}}}")
                list_stack.append((indent, kind))
            out.append(r"\item " + _inline_to_tex(bm.group(3), num))
            i += 1
            continue
        if not stripped:
            flush_para()
            nxt = next((l for l in lines[i + 1:] if l.strip()), "")
            if not (list_stack and re.match(r"^\s*([-*+]|\d+[.)])\s+", nxt)):
                close_lists()                       # 空行后接着还是列表项:列表不关(松散列表)
            i += 1
            continue
        if stripped.startswith(">"):
            flush_para(); close_lists()
            out += [r"\begin{quote}", _inline_to_tex(stripped.lstrip("> ").strip(), num), r"\end{quote}", ""]
            i += 1
            continue
        para.append(stripped)
        i += 1
    flush_para()
    close_lists()
    return "\n".join(out).strip() + "\n"


_BUILTIN_TEMPLATE = r"""\documentclass[11pt]{article}
\usepackage[utf8]{inputenc}
\usepackage[T1]{fontenc}
\usepackage{graphicx,booktabs,amsmath,amssymb,hyperref,xcolor}
\usepackage[numbers]{natbib}
\newcommand{\todo}[1]{\textcolor{red}{\textbf{[#1]}}}
\title{%TITLE%}
\author{%AUTHORS%}
\date{}
\begin{document}
\maketitle
% PAPER_BODY
\bibliographystyle{plainnat}
\bibliography{refs}
\end{document}
"""


def _inline_result_floats(tex: str) -> str:
    """在双栏正文中就地排表：宽表前收齐两栏，表后重新分栏。"""
    # 章首图若位于首段之前，先排小节标题和至多两段引入文字。
    # 仅移动紧接章标题的图；遇到公式、列表或下一标题即止。
    opening = re.match(
        r"(\\section\{[^\n]*\}\n\n)(\\begin\{figure\}\[[^\]]*\](?:(?!\\end\{figure\}).)*\\end\{figure\})\n\n"
        r"((?:\\subsection\{[^\n]*\}\n\n)?(?:[^\s\\][^\n]*\n\n){1,2})",
        tex, re.S)
    if opening:
        tex = (opening[1] + opening[3] + opening[2] + "\n\n" + tex[opening.end():])
    def replace(match):
        kind, content = match.groups()
        if kind == "figure*":
            # multicol 支持跨栏浮动图；保留 figure* 让 LaTeX 安排页顶。
            return match.group(0)
        caption_type = kind.rstrip("*")
        content = content.replace(r"\caption{", rf"\captionof{{{caption_type}}}{{", 1)
        if kind.endswith("*"):
            return (r"\end{multicols}" + "\n" + r"\noindent\begin{minipage}{\textwidth}"
                    + content + r"\end{minipage}\par" + "\n" + r"\begin{multicols}{2}")
        return (r"\par\noindent\begin{minipage}{\columnwidth}" + content
                + r"\end{minipage}\par\smallskip")
    return re.sub(r"\\begin\{(table\*?|figure\*?)\}\[[^\]]*\](.*?)\\end\{\1\}",
                  replace, tex, flags=re.S)


_FIGURE_SUFFIXES = (".pdf", ".png", ".jpg", ".jpeg")
_LATEX_RESOURCE_SUFFIXES = {
    ".cls", ".bst", ".sty", ".tex", ".bib", ".clo", ".def", ".cfg", ".fd",
    ".bbx", ".cbx", ".lbx", ".ist", ".enc", ".map", ".ttf", ".otf",
    ".pdf", ".png", ".jpg", ".jpeg", ".eps", ".svg",
}


def bind_input_figures(num: Numbering, figures_dir: Path) -> None:
    """图标识与作者原图绑定，编号变化时仍按相同标识寻找输入。"""
    candidates = list(figures_dir.iterdir()) if figures_dir.is_dir() else []
    for fid in num.figures:
        if Path(fid).name != fid:
            continue
        source = next((p for ext in _FIGURE_SUFFIXES for p in candidates
                       if p.stem == fid and p.suffix.lower() == ext and p.is_file()), None)
        if source:
            num.figure_assets[fid] = str(source.resolve())


def _copy_figure_assets(num: Numbering, out_dir: Path) -> None:
    for fid, asset in num.figure_assets.items():
        source = Path(asset)
        stem = out_dir / "figures" / f"fig{num.figures[fid]}-{_slug(fid)}"
        stem.parent.mkdir(parents=True, exist_ok=True)
        for ext in _FIGURE_SUFFIXES:
            dest = stem.with_suffix(ext)
            if ext != source.suffix.lower():
                dest.unlink(missing_ok=True)
        stem.with_suffix(source.suffix.lower()).write_bytes(source.read_bytes())


def build_latex(chapters: list[Chapter], num: Numbering, tables: dict, out_dir: Path,
                template_dir: Path | None, title: str, authors: list[str],
                bib_path: Path) -> dict:
    """写 latex/ 工程。返回 {"files": [...], "cited": [...], "checks": [...]}。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    sec_dir = out_dir / "sections"
    sec_dir.mkdir(exist_ok=True)
    for old in sec_dir.glob("*.tex"):
        old.unlink()
    template_main = (template_dir / "main.tex") if template_dir and (template_dir / "main.tex").is_file() else None
    template_source = template_main.read_text(encoding="utf-8") if template_main else _BUILTIN_TEMPLATE
    # elsarticle 的 5p 标题会主动切回原生双栏。标题就地输出后由正文统一管理双栏。
    inline_from_title = bool(re.search(r"(?m)^[ \t]*\\documentclass\s*(?:\[[^]]*\]\s*)?\{elsarticle\}", template_source)
                             and any(rt.find_table_placeholders(ch.en) for ch in chapters))
    inputs, abstract_tex, files = [], "", []
    inline_columns = inline_from_title
    for idx, ch in enumerate(chapters, start=1):
        body_md, _ = normalize_headings(ch.en, ch.title, ch.sections)
        if not ch.en.strip():
            tex = rf"\todo{{chapter {_escape_plain(ch.title)}: no final text}}" + "\n"
        else:
            tex = md_to_tex(body_md, num, tables)
        if ch.ctype == "abstract":
            abstract_tex = "\\begin{abstract}\n" + tex + "\\end{abstract}\n"
            continue
        name = f"{_slug(ch.folder)}.tex"
        section = rf"\section{{{_inline_to_tex(ch.title, num)}}}" + "\n\n" + tex
        if (not inline_columns and ch.ctype in {"experiments", "results", "ablation", "analysis"}
                and r"\begin{table*}" in tex and rt.find_table_placeholders(ch.en)):
            inputs.append("\\onecolumn\n\\begin{multicols}{2}")
            inline_columns = True
        if inline_columns:
            section = _inline_result_floats(section)
        (sec_dir / name).write_text(section, encoding="utf-8")
        inputs.append(rf"\input{{sections/{name[:-4]}}}" + ("" if inline_columns else "\n" + r"\FloatBarrier"))
        files.append(f"sections/{name}")

    if template_main:
        for p in template_dir.rglob("*"):
            if p.is_file() and p.name != "main.tex":
                dest = out_dir / p.relative_to(template_dir)
                if p.suffix.lower() in _LATEX_RESOURCE_SUFFIXES and not p.stem.casefold().startswith("readme"):
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(p.read_bytes())
                elif dest.is_file():
                    # 清理旧版复制过、仍能按同一路径识别出的模板说明文件。
                    dest.unlink()
        tpl = template_main.read_text(encoding="utf-8", errors="replace")
    else:
        tpl = _BUILTIN_TEMPLATE
    # 在组装副本上切换期刊模式，保留模板中的作者、摘要及参考文献设置。
    preamble = re.sub(r"(?<!\\)%[^\n]*", "", tpl.split(r"\begin{document}", 1)[0])
    packages = re.findall(r"\\(?:usepackage|RequirePackage)\s*(?:\[[^]]*\]\s*)?\{([^}]+)\}", preamble)
    has_lmodern = any("lmodern" in (p.strip() for p in group.split(",")) for group in packages)

    def column_options(match):
        opts = [o.strip() for o in (match[1] or "").split(",") if o.strip()]
        drop = {"onecolumn", "twocolumn"}
        if match[2] == "elsarticle":
            drop.update({"preprint", "review", "final", "1p", "3p", "5p", "10pt", "11pt", "12pt"})
        opts = [o for o in opts if o not in drop]
        if match[2] == "elsarticle":
            opts.extend(["final", "5p"])
        opts.append("twocolumn")
        declaration = rf"\documentclass[{','.join(opts)}]{{{match[2]}}}"
        return declaration if has_lmodern else declaration + "\n" + r"\usepackage{lmodern}"

    tpl = re.sub(r"(?m)^[ \t]*\\documentclass\s*(?:\[([^\]]*)\]\s*)?\{([^}]+)\}",
                 column_options, tpl, count=1)
    # 某些类会在标题页切回单栏，正文开始前按实际状态校正。
    body_columns = r"\makeatletter\if@twocolumn\else\twocolumn\fi\makeatother"
    if r"\newcommand{\todo}" not in tpl and r"\providecommand{\todo}" not in tpl:
        tpl = tpl.replace(r"\begin{document}", "\\providecommand{\\todo}[1]{\\textbf{[#1]}}\n\\begin{document}", 1)
    tpl = (tpl.replace("%TITLE%", _escape_plain(title))
              .replace("%AUTHORS%", _escape_plain(", ".join(authors) or "Anonymous"))
              .replace("%ABSTRACT%", ""))
    tpl = tpl.replace(r"\begin{document}", r"\usepackage{tabularx,booktabs,graphicx,placeins,multicol,capt-of}" + "\n" + r"\begin{document}", 1)
    if inline_from_title:
        title_setup = r"""\begin{document}
\onecolumn
\let\paperOriginalTitle\maketitle
\def\maketitle{\let\paperOriginalColumns\twocolumn
  \def\twocolumn[##1]{##1}\paperOriginalTitle
  \let\twocolumn\paperOriginalColumns}
\raggedcolumns"""
        tpl = tpl.replace(r"\begin{document}", title_setup, 1)
        body_columns = r"\begin{multicols}{2}"
    if inline_columns:
        # 每次跨栏表前后会各切换一次 multicols，统一收紧两侧的环境间距。
        body_columns = r"\setlength{\multicolsep}{5pt plus 1pt minus 1pt}" + "\n" + body_columns
    body = body_columns + "\n" + "\n".join(inputs)
    block = (abstract_tex + "\n" if abstract_tex else "") + body
    if "% PAPER_BODY" in tpl:
        tpl = tpl.replace("% PAPER_BODY", block, 1)
    else:
        tpl = tpl.replace(r"\end{document}", block + "\n\\end{document}", 1)
    if inline_columns:
        tpl = tpl.replace(r"\end{document}", "\\end{multicols}\n" + r"\end{document}", 1)
    (out_dir / "main.tex").write_text(tpl, encoding="utf-8")
    files.append("main.tex")

    _copy_figure_assets(num, out_dir)
    all_tex = list(sec_dir.glob("*.tex")) + [out_dir / "main.tex"]
    cited = sorted(set(k for f in all_tex for k in _cite_keys(f.read_text(encoding="utf-8"))))
    bib_text = bib_entry_text(bib_path, cited)
    (out_dir / "refs.bib").write_text(bib_text, encoding="utf-8")
    files.append("refs.bib")
    # 静态检查对着**输出的** refs.bib(被引条目缺失会在这里暴露)
    return {"files": files, "cited": cited, "checks": static_checks(out_dir, out_dir / "refs.bib")}


_CITE_ANY_RE = re.compile(r"\\(?:paren|text|auto|foot|smart|super)?cite[a-zA-Z]*\*?(?:\[[^\]]*\])*\{([^}]*)\}")


def _cite_keys(tex: str) -> list[str]:
    keys = []
    for m in _CITE_ANY_RE.finditer(tex):
        keys += [k.strip() for k in m.group(1).split(",") if k.strip() and k.strip() != "*"]
    return keys


def static_checks(latex_dir: Path, bib_path: Path) -> list[str]:
    """LaTeX 工程静态检查(不编译)。返回问题清单。"""
    problems = []
    known = set(load_bib(bib_path)[0])
    labels: dict = {}
    for f in sorted(latex_dir.rglob("*.tex")):
        text = f.read_text(encoding="utf-8", errors="replace")
        stripped = re.sub(r"(?<!\\)%.*", "", text)
        if stripped.count("{") != stripped.count("}"):
            # \{ \} 转义不计
            opens = len(re.findall(r"(?<!\\)\{", stripped))
            closes = len(re.findall(r"(?<!\\)\}", stripped))
            if opens != closes:
                problems.append(f"{f.name}: 花括号不配平({opens} 个 {{ / {closes} 个 }})")
        # 被转义成文字的命令(如表注里的 \cite 变成 \textbackslash{}cite\{...\}):编译不报错,
        # 但成品里是乱码,原有检查都看不出来。
        for m in re.finditer(r"\\textbackslash(?:\{\}|\\\{\\\})([A-Za-z]{2,})", stripped):
            problems.append(f"{f.name}: 命令 \\{m.group(1)} 被转义成了普通文字(成品会显示乱码)")
        for key in unknown_cite_keys(stripped, known):
            problems.append(f"{f.name}: 引用 key '{key}' 不在 refs.bib 里")
        for lab in re.findall(r"\\label\{([^}]+)\}", stripped):
            if lab in labels:
                problems.append(f"标签 {lab} 重复({labels[lab]} 与 {f.name})")
            labels[lab] = f.name
        for env in set(re.findall(r"\\begin\{([^}]+)\}", stripped)):
            if len(re.findall(rf"\\begin\{{{re.escape(env)}\}}", stripped)) != \
                    len(re.findall(rf"\\end\{{{re.escape(env)}\}}", stripped)):
                problems.append(f"{f.name}: 环境 {env} 的 begin/end 不配对")
    for f in sorted(latex_dir.rglob("*.tex")):
        for ref in re.findall(r"\\(?:eq)?ref\{([^}]+)\}", f.read_text(encoding="utf-8", errors="replace")):
            if ref not in labels:
                problems.append(f"{f.name}: \\ref{{{ref}}} 没有对应的 \\label")
    return problems


# ── 待补清单 / 图表清单 / 溯源表 ─────────────────────────────────────────
def collect_markers(text: str) -> list[tuple[str, str]]:
    """正文里的缺口标记 → [(标记, 所在句上下文)]。"""
    found = []
    for m in _MARKER_RE.finditer(text):
        s = max(0, m.start() - 60)
        found.append((m.group(1), text[s:m.end() + 40].replace("\n", " ").strip()))
    for m in _UNKNOWN_RES_RE.finditer(text):
        s = max(0, m.start() - 60)
        found.append(("未知结果", text[s:m.end() + 40].replace("\n", " ").strip()))
    return found


_BRITISH_FORMS = [
    "analyse", "analysed", "analysing", "modelling", "modelled", "centre", "centred", "summarise",
    "summarised", "summarising", "organise", "organised", "behaviour", "colour", "generalise",
    "generalised", "optimise", "optimised", "recognise", "recognised", "normalise", "normalised",
    "characterise", "characterised", "utilise", "emphasise", "emphasised", "favour", "labelled",
    "labelling", "neighbour", "regularise", "regularisation", "visualise", "initialise",
]


def british_spellings(text: str) -> list[str]:
    """正文里出现的英式拼写(全文统一用美式)。"""
    words = set(re.findall(r"[A-Za-z]+", re.sub(r"\\[a-zA-Z]+\{[^}]*\}", " ", text)))
    return sorted(w for w in words if w.lower() in _BRITISH_FORMS)


def build_todo_report(chapters: list[Chapter], extra_notes: list[str], num: Numbering,
                      tables: dict) -> str:
    out = ["# 待补清单(程序汇总)", "",
           "初稿允许带缺口,但缺口都在这里。**“未核验”的章节不能当成已通过检查。**", ""]
    if extra_notes:
        out += ["## 材料与流程提醒", ""] + [f"- {n}" for n in extra_notes] + [""]
    unverified = [c for c in chapters if c.status == "unverified"]
    out += ["## 核验状态", ""]
    for c in chapters:
        tag = {"verified": "核验通过", "unverified": "**未核验**"}.get(c.status, "无记录")
        out.append(f"- {c.number}. {c.title}({c.folder}): {tag}" + ("" if c.en.strip() else " — 没有终稿"))
    out.append("")
    figs_cited = set()
    for c in chapters:
        figs_cited |= {m.group(2).strip() for m in _REF_RE.finditer(c.en) if m.group(1) == "FIG"}
    known_tables = {t.name for t in tables.values()}
    for c in chapters:
        items = []
        for hit in c.contract:
            items.append(f"[章节约束] {hit}(程序粗检,请人工判断)")
        for reason in c.reasons:
            items.append(f"未核验原因: {reason}")
        for kind, ctx in collect_markers(c.en):
            desc = dict(MARKERS).get(kind, kind)
            items.append(f"[{kind}] {desc}:…{ctx}…")
        items.extend(rt.table_style_warnings(c.en, tables, result_prose=False))
        for name in rt.unknown_tables(c.en, known_tables):
            items.append(f"[TABLE] 表 `{name}` 在结果目录里不存在")
        for m in _REF_RE.finditer(c.en):
            kind, name = m.group(1), m.group(2).strip()
            if (kind == "TAB" and name not in num.tables) or (kind == "FIG" and name not in num.figures):
                items.append(f"交叉引用 `{m.group(0)}` 找不到对应的{'表' if kind == 'TAB' else '图'}占位符")
        for b in parse_figure_blocks(c.en):
            if b["id"] not in figs_cited:
                items.append(f"图 `{b['id']}` 没有被正文引用")
        for u in c.used:
            if u.get("negative"):
                items.append(f"派生数字 {u['placeholder']} = {u['text']} 为负,检查正文措辞(提升 / 下降)")
        if not c.en.strip():
            items.append("本章没有终稿(流程失败或尚未生成)")
        refs = chapter_refs(c.en)
        if refs:
            items.append("口语式指代其他章(应改成 Section N): " + "; ".join(refs))
        for m in _SEC_RE.finditer(c.en):
            if _norm_title(m.group(1)) not in num.sections:
                items.append(f"章节引用 `{m.group(0)}` 找不到对应的标题")
        pw = process_words(c.en)
        if pw:
            items.append("正文出现工作流用语(应直接陈述事实): " + "; ".join(pw))
        brit = british_spellings(c.en)
        if brit:
            items.append("英式拼写(全文应统一美式): " + ", ".join(brit))
        if not c.en.strip():
            pass
        elif c.ctype == "abstract":
            words = len(re.sub(r"^#.*$", "", c.en, flags=re.M).split())
            if words > ABSTRACT_MAX_WORDS:
                items.append(f"摘要 {words} 词,超过 {ABSTRACT_MAX_WORDS} 词,投稿前需压缩")
        todo_lines = [ln for ln in c.todo.splitlines() if ln.strip().startswith("-")]
        for ln in todo_lines[:30]:
            if "No outstanding" not in ln:
                items.append("todo.md: " + ln.strip("- ").strip())
        if items:
            out += [f"## {c.number}. {c.title}", ""] + [f"- {x}" for x in dict.fromkeys(items)] + [""]
    if not unverified and not any(ln.startswith("## ") and ln[3:4].isdigit() for ln in out) \
            and all(c.en.strip() for c in chapters):
        out += ["(没有发现缺口)", ""]
    out += ["## 投稿前", "",
            "- 人工核对全部引用与数字(数字溯源表在 `数字溯源表.md`)。",
            "- 按会议要求披露 LLM 的使用;作者对全文内容(含引用)负全责。", ""]
    return "\n".join(out)


def _prompt_for_figure(fig: Figure, tables: dict) -> str:
    f = fig.fields
    kind = (f.get("Type") or "").lower()
    kind_zh = {"bar": "分组柱状图", "line": "折线图", "scatter": "散点图", "heatmap": "热图",
               "diagram": "示意图 / 架构图"}.get(kind, kind or "图")
    lines = [f"请绘制一幅**{kind_zh}**,用于学术论文,风格简洁,黑白打印也可读,色盲安全配色,图内不放标题。",
             f"图题:{fig.title}"]
    if f.get("Note"):
        lines.append(f"图注/要表达的内容:{f['Note']}")
    if f.get("Data"):
        lines.append(f"数据来源:{f['Data']}")
        for t in tables.values():
            if t.is_grid and not t.reference_only and (t.name in f["Data"]):
                lines.append(f"数据(取自 {t.file},原样):")
                lines.append(rt.render_table_markdown(t))
                for col in t.cols:
                    if not rt.is_sd_column(col):
                        continue
                    values = [f"{label}={t.cells[label, col].raw}" for label in t.labels
                              if (label, col) in t.cells]
                    if values:
                        lines.append(f"仅供图内绘制标准差（{col}）：{', '.join(values)}")
    if f.get("Source"):
        lines.append(f"设计依据:{f['Source']}(见 idea.md 对应小节)")
    if f.get("Supports"):
        lines.append(f"它要支撑的论断:{f['Supports']}")
    lines.append("输出矢量图(PDF/SVG)或 300dpi 以上位图;坐标轴写清含义和单位。")
    return "\n".join(lines)


def build_figure_report(num: Numbering, tables: dict, chapters: dict) -> str:
    out = ["# 图表清单(程序汇总)", "",
           "已画好的图放到 inbox/figures/<图标识>.pdf（也支持 png/jpg/jpeg），系统自动按图号复制。",
           "重跑 `--go` / `--assemble` 后占位框会自动换成图;`paper.md` 里的图注块已带编号。", ""]
    if not num.figure_list:
        out.append("(没有图占位符)")
    for fig in num.figure_list:
        out += [f"## Figure {fig.number} — {fig.title}", "",
                f"- 所在章节:{chapters.get(fig.chapter, fig.chapter)}",
                f"- id:`{fig.fid}`;建议文件名:`fig{fig.number}-{_slug(fig.fid)}.pdf`",
                f"- 输入状态:{num.figure_assets.get(fig.fid, '待补图')}",
                f"- 类型:{fig.fields.get('Type', '?')}", "", "**绘图提示词**:", "", "```",
                _prompt_for_figure(fig, tables), "```", ""]
    return "\n".join(out)


def build_trace_report(chapters: list[Chapter], res_map: dict, sources: dict,
                       tables_used: dict) -> str:
    out = ["# 数字溯源表(程序汇总)", "",
           "正文里每个来自结果表的数字:占位符 → 替换后的值 → CSV 里的来源(文件:行)。", ""]
    any_row = False
    for c in chapters:
        rows = []
        for u in c.used:
            if u["kind"] == "RES":
                rid = u["ids"][0]
                entry = res_map.get(rid, {})
                rows.append((u["placeholder"], u["text"], entry.get("key", "?"), sources.get(entry.get("key", ""), "?")))
            else:
                a, b = (res_map.get(i, {}) for i in u["ids"])
                op = "a − b" if u["kind"] == "DIFF" else "(a − b) / b × 100"
                rows.append((u["placeholder"], u["text"],
                             f"{op};a={a.get('key','?')},b={b.get('key','?')}",
                             f"{sources.get(a.get('key',''), '?')} 与 {sources.get(b.get('key',''), '?')}"))
        if rows:
            any_row = True
            out += [f"## {c.number}. {c.title}", "", "| 占位符 | 正文里的值 | 结果键 / 算法 | 来源 |", "|---|---|---|---|"]
            for ph, val, key, src in rows:
                out.append(f"| `{ph}` | {val} | {key} | {src} |")
            out.append("")
    if tables_used:
        out += ["## 整表渲染", "", "| 表 | 来源文件 |", "|---|---|"]
        for name, file in tables_used.items():
            out.append(f"| Table(`{name}`) | {file} |")
        out.append("")
        any_row = True
    if not any_row:
        out.append("(正文里没有来自结果表的数字)")
    return "\n".join(out) + "\n"


def build_citation_coverage(bib_keys, cited, plan_rows, *, levels=None, occurrences=None) -> str:
    """全文引用去重计数，并逐篇列出必引缺失、omit 理由和实际出现位置。"""
    keys, used = set(bib_keys), set(cited) & set(bib_keys)
    levels, occurrences = levels or {}, occurrences or {}
    missing = keys - used
    allocated = {r["key"] for r in plan_rows if r["status"] == "cite"}
    omitted = {r["key"] for r in plan_rows if r["status"] == "omit"} - allocated
    omitted &= missing
    lines = ["# 引用覆盖", "",
             f"refs.bib 共 {len(keys)} 篇；正文引用 {len(used)} 篇；未引用 {len(missing)} 篇"
             f"（其中分配表标 omit 的 {len(omitted)} 篇）。", "",
             "## 未引用（分配为 cite 却没引用）", "",
             "| key | 级别 | 分配位置 | 作用 |", "|---|---|---|---|"]
    for key in sorted(missing - omitted):
        rows = [r for r in plan_rows if r["key"] == key and r["status"] == "cite"]
        locations = "；".join(f"{r['chapter']}.{r['section']}" for r in rows) or "未分配"
        roles = "；".join(r["role"].replace("|", "/") for r in rows)
        lines.append(f"| {key} | {levels.get(key, 'B')} | {locations} | {roles} |")
    if not missing - omitted:
        lines.append("| (none) | | | |")
    lines += ["", "## 未引用（分配表标 omit）", "", "| key | 理由 |", "|---|---|"]
    for key in sorted(omitted):
        reasons = "；".join(r["reason"].replace("|", "/") for r in plan_rows
                           if r["key"] == key and r["status"] == "omit")
        lines.append(f"| {key} | {reasons} |")
    if not omitted:
        lines.append("| (none) | |")
    lines += ["", "## 已引用", "", "| key | 出现的章节 |", "|---|---|"]
    for key in sorted(used):
        lines.append(f"| {key} | {'；'.join(occurrences.get(key, []))} |")
    if not used:
        lines.append("| (none) | |")
    return "\n".join(lines) + "\n"
