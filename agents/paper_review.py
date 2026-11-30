"""整篇一致性检查 —— 所有章写完之后、组装之前的一遍只读评审。

逐章流水线里每一章只看得到自己、邻章骨架和跨章状态:引言列的贡献后文有没有兑现、
摘要/结论里的说法和结果章是否一致、两章之间有没有重复段落,没有任何环节检查。
这里补上这一遍,但**只出问题清单,不改正文**:改正文要回到对应章重跑,改动才会
经过数字门禁与 MUST FIX 核验。

两部分:
1. 确定性部分(不调模型):跨章逐字重复的长句。
2. 模型部分(Review 模型):在项目目录核对批准的大纲、任务书、终稿和实验材料,按固定维度找跨章问题。
结果写 `_work/paper-review.md`,`--assemble` 把它并入 `output/待补清单.md`。
报告指纹覆盖评审规则、材料清单及内容。
"""
import hashlib
import json
import os
import re
from pathlib import Path
from tempfile import TemporaryDirectory

from .content_stage import ContentAgent, Doc

PAPER_REVIEW_NAME = "paper-review.md"
_SHA_RE = re.compile(r"^<!-- finals-sha: ([0-9a-f]+) -->$", re.M)
_SENT_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")
_WORD_RE = re.compile(r"[a-z0-9]+")

PAPER_REVIEW_INSTRUCTIONS = """\
You are the whole-paper consistency reviewer for an experimental research paper.
Every chapter was drafted, reviewed and verified on its own; you are the only reader
who sees all of them at once. You do NOT rewrite anything — you list problems that
only become visible across chapters, so the author can re-run the affected chapter.

Check exactly these dimensions:
1. Contribution fidelity — every contribution the introduction lists is actually delivered
   (method chapter) and evidenced (results chapters); nothing is claimed in the abstract or
   conclusion that the body does not establish; no chapter adds a contribution idea.md does
   not make.
2. Number and claim consistency — the same result is not described differently in two
   chapters (e.g. "improves" vs "matches", different magnitudes for the same comparison).
3. Duplication — flag passages that repeat the same explanation at the same level of detail
   without adding an argument. The Introduction may summarize a prior approach and its gap.
   Related Work may revisit the same papers, mechanisms and limitations to develop a comparison.
   If you flag duplication between these chapters, quote both passages and identify the redundant detail.
4. Terminology — one concept named two ways, an abbreviation expanded twice or never,
   a symbol defined differently in two chapters.
5. Dangling references — "as shown in Section X / Table Y / the ablation" pointing at
   content no chapter contains.
6. Flow — a chapter whose opening or closing transition does not match its neighbour.

Rules:
- Follow the author's approved Chinese and English outlines and the chapter briefs for ownership,
  prescribed wording, omissions and placement. Read the surrounding sentences before flagging a
  summary. Check the experimental protocol and source CSV rows for claims about comparisons,
  including reference-only tables that the author deliberately excluded from the manuscript.
  A chapter may defer a detail to its designated owner. Do not request moving or repeating it
  unless you can identify a conflicting claim. Preserve mandated phrasing when proposing a fix.
  For each finding cite the relevant chapter passages and the source file, section or CSV row
  that demonstrates the discrepancy. Write findings in Chinese; quote manuscript phrases verbatim.
- For ownership of limitations compare the author list in idea.md and the approved brief against
  the designated section item by item. Report omitted or misplaced items with source and location.
  For a superiority or plug-and-play claim, check the comparator set, endpoints and conditions or
  documented integration evidence. Flag unsupported scope. For criticism of a prior method in the
  introduction require an explicit author comparison or assigned note supporting that attribution.
- Treat idea.md as the author-approved source. Direct corrections to the manuscript. Check whether summaries preserve dataset exceptions, the evaluated conditions, and the distinction between a training penalty and a hard constraint.
- Report only problems you can point to in the text; quote a short phrase as evidence.
- Never judge whether the contribution is novel. Never ask for new experiments or numbers.
- Do not report problems local to one chapter — the per-chapter review already did that.
- Output Markdown only, in this shape (no preamble):
  ## Findings
  - [<chapter folder>] <dimension>: <problem, with a quoted phrase> — <which chapter to fix and how>
  (one line per finding; write "- none" if there is nothing)
"""


REVIEW_TASK = """Review the current manuscript for cross-chapter consistency. Inspect the approved
plans, all chapter briefs and finals, the experimental protocol and the original results. Check
each quantitative finding against the relevant rows. Read up to eight files per request batch.
Return the Findings section in the requested report file."""


def review_documents(chapters: list[dict], workspace) -> list[Doc]:
    import config
    from .number_gate import is_example_file
    from .outline import OUTLINE_PATH, OUTLINE_ZH_PATH
    from .results_tables import collect_tables, recover_table_layouts

    root = Path(config.DATA_ROOT)
    tables = {t.name: t for t in collect_tables(root)}
    sources = [Path(config.IDEA_PATH), Path(OUTLINE_ZH_PATH), Path(OUTLINE_PATH),
               root / config.SETTINGS_FILENAME]
    docs = [Doc(path.name, path=path, required=True) for path in sources]
    for meta in chapters:
        folder = Path(workspace) / meta["folder"]
        for filename in ("brief.md", "final.md"):
            path = folder / filename
            doc = Doc(f"{folder.name}/{filename}", path=path, required=True)
            if filename == "final.md" and path.is_file():
                raw = path.read_text(encoding="utf-8", errors="replace")
                rendered = recover_table_layouts(raw, tables)
                if rendered != raw:
                    doc.text = rendered
                    doc.max_chars = len(rendered)
            docs.append(doc)
    from .citation_plan import required_from_brief
    from .materials import note_docs
    intro_keys = sorted({row["key"] for ch in chapters if ch.get("type") == "intro"
                         for row in required_from_brief(Path(workspace) / ch["folder"])})
    docs.extend(note_docs(intro_keys, len(intro_keys), required=intro_keys))
    for path in sorted(root.rglob("*")):
        if path.suffix.lower() == ".csv" and path.is_file() and not is_example_file(path.name):
            docs.append(Doc(path.relative_to(root).as_posix(), path=path,
                            required=path.name.lower().startswith("ref_")))
    return docs


def finals_fingerprint(chapters: list[dict], workspace) -> str:
    digest = hashlib.sha256()
    for value in (PAPER_REVIEW_INSTRUCTIONS, REVIEW_TASK):
        digest.update(value.encode() + b"\0")
    for doc in review_documents(chapters, workspace):
        path = Path(doc.path) if doc.path is not None else None
        content = path.read_bytes() if path and path.is_file() else None
        entry = [doc.name, doc.required, hashlib.sha256(content).hexdigest() if content is not None else None,
                 doc.text]
        digest.update(json.dumps(entry, ensure_ascii=False).encode() + b"\0")
    return digest.hexdigest()[:16]


def _norm_sentence(sentence: str) -> str:
    return " ".join(_WORD_RE.findall(sentence.lower()))


def duplicate_sentences(texts: dict[str, str], min_words: int = 12) -> list[str]:
    """跨章逐字(规范化后)重复的长句:[人读的描述]。同一章内的重复不报。"""
    seen: dict[str, tuple[str, str]] = {}
    out, reported = [], set()
    for folder, text in texts.items():
        for sentence in _SENT_SPLIT_RE.split(text or ""):
            sentence = sentence.strip()
            if sentence.startswith(("|", "#", "[TABLE", "[FIGURE")):
                continue
            norm = _norm_sentence(sentence)
            if len(norm.split()) < min_words:
                continue
            first = seen.get(norm)
            if first is None:
                seen[norm] = (folder, sentence)
            elif first[0] != folder and norm not in reported:
                reported.add(norm)
                out.append(f"[{folder}] duplication: sentence repeated verbatim from "
                           f"{first[0]}: \"{sentence[:140]}\"")
    return out


def _limitation_items(idea):
    """提取作者局限性小节中的编号项或项目符号，给整篇核对分配稳定顺序。"""
    parts = re.split(r"(?m)^#{1,6}\s+([^\n]+)\n", idea)
    items = []
    for title, body in zip(parts[1::2], parts[2::2]):
        if not re.search(r"局限|不足|limitations?", title, re.I):
            continue
        listed = re.findall(r"(?m)^\s*(?:\d+[.)、]|[-*])\s+(.+)$", body)
        items.extend(listed or [p.strip() for p in body.split("\n\n") if p.strip()])
    return items


def _limitation_passages(chapters, workspace, texts):
    """优先使用任务书指定的局限性小节；没有专节时按讨论、结论的顺序核对。"""
    from .chapter_type import parse_brief_type
    from .orchestrator import parse_brief_sections
    owners = {}
    for chapter in chapters:
        folder = chapter["folder"]
        path = Path(workspace) / folder
        types = parse_brief_type(path)["sections"]
        body = texts.get(folder, "")
        if chapter.get("type") == "limitations":
            owners[folder] = body
        for section in parse_brief_sections(str(path)):
            if types.get(section["number"]) != "limitations":
                continue
            title = re.escape(section["title"])
            part = re.search(rf"(?im)^(#{{1,6}})[ \t]+(?:\d+[.\d]*\s+)?{title}[ \t]*$"
                             r"(?P<body>[\s\S]*?)(?=^#{1,6}[ \t]+|\Z)", body)
            owners[folder] = owners.get(folder, "") + ("\n" + part["body"] if part else "")
    if owners:
        return owners
    for kind in ("discussion", "conclusion"):
        fallback = {ch["folder"]: texts.get(ch["folder"], "") for ch in chapters if ch.get("type") == kind}
        if fallback:
            return fallback
    return {}


def run_paper_review(model, chapters: list[dict], workspace, out_path, *,
                     force: bool = False) -> dict:
    """跑一遍整篇一致性检查,写 out_path。返回 {"status", "findings", "path"}。

    status: "skipped"(终稿没变)、"done"、"deterministic-only"(没有模型或调用失败)。
    """
    out_path = Path(out_path)
    sha = finals_fingerprint(chapters, workspace)
    if not force and out_path.is_file():
        old_text = out_path.read_text(encoding="utf-8", errors="replace")
        m = _SHA_RE.search(old_text)
        # 只有模型评审真正跑成("Status: done")才算完成。额度用完/网关失败时只留下
        # 确定性结果,下次运行必须重试模型那一半,不能因为终稿没变就跳过。
        if m and m.group(1) == sha and "\nStatus: done " in old_text:
            return {"status": "skipped", "findings": read_paper_review(out_path), "path": out_path}
    texts = {}
    for meta in chapters:
        path = Path(workspace) / meta["folder"] / "final.md"
        if path.is_file():
            texts[meta["folder"]] = path.read_text(encoding="utf-8", errors="replace")
    findings = duplicate_sentences(texts)
    status, model_note = "deterministic-only", "model review not run"
    coverage = []
    if model is not None and texts:
        try:
            docs = review_documents(chapters, workspace)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(dir=out_path.parent) as tmp:
                stage = Path(tmp)
                agent = ContentAgent(model, PAPER_REVIEW_INSTRUCTIONS, "Review")
                idea = next(doc for doc in docs if doc.name == "idea.md")
                items = _limitation_items(idea.load() or "")
                task = REVIEW_TASK
                if items:
                    owners = _limitation_passages(chapters, workspace, texts)
                    task += ("\nAfter Findings append a section titled exactly '## Limitations coverage'. "
                             "For every listed ID output one line 'L1 | chapter-folder | exact continuous "
                             "English quote from the designated limitations passage' or 'L1 | MISSING | reason'. "
                             "Use no Markdown list prefix. Include only genuine evidence in the correct section.\n")
                    task += "\n".join(f"L{i}: {item}" for i, item in enumerate(items, 1))
                outcome = agent.run_stage(task, docs, [out_path.name], stage,
                                          max_read_rounds=max(12, len(docs)))
                if outcome.missing:
                    raise ValueError("整篇审查未交付")
                report = (stage / out_path.name).read_text(encoding="utf-8").strip()
                if not report.startswith("## Findings"):
                    raise ValueError("整篇审查缺少 Findings 小节")
                findings_text, _, coverage_text = report.partition("## Limitations coverage")
                for index, item in enumerate(items, 1):
                    ident = f"L{index}"
                    rows = re.findall(rf"(?m)^{ident} *\| *([^|\n]+?) *\| *(.+)$", coverage_text)
                    owner, quote = rows[0] if len(rows) == 1 else ("MISSING", "缺少逐项核对记录")
                    if owner not in owners or quote not in owners.get(owner, "") or not quote.strip():
                        findings.append(f"局限性 {ident} 待核对：{item}（{quote}）")
                        owner = "MISSING"
                    coverage.append(f"{ident} | {owner} | {quote}")
                lines = [ln.strip()[2:].strip() for ln in findings_text.splitlines()
                         if ln.strip().startswith("- ")]
                if not lines:
                    raise ValueError("整篇审查未报告核查结果")
                if finals_fingerprint(chapters, workspace) != sha:
                    raise ValueError("审查期间材料已变更，需要重审")
                audit = stage / (out_path.name + ".reads.json")
                dest = out_path.with_name(audit.name)
                if audit.is_file():
                    os.replace(audit, dest)
                else:
                    dest.unlink(missing_ok=True)
            findings += [ln for ln in lines if ln.lower() not in ("none", "none.")]
            status, model_note = "done", "model review done"
        except Exception as exc:
            model_note = f"model review failed: {type(exc).__name__}"
            if isinstance(exc, ValueError):
                print(f"[整篇一致性] {exc}", flush=True)
    lines = [f"<!-- finals-sha: {sha} -->",
             "# Whole-paper consistency review (read-only; fix by re-running the chapter)", "",
             f"Status: {status} ({model_note})", "", "## Findings", ""]
    lines += [f"- {f}" for f in findings] if findings else ["- none"]
    if coverage:
        lines.extend(["", "## Limitations coverage", "", *coverage])
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_name(f".{out_path.name}.{os.getpid()}.tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.replace(tmp, out_path)
    return {"status": status, "findings": findings, "path": out_path}


def read_paper_review(path) -> list[str]:
    """已有 paper-review.md 的发现行(不含 "none")。"""
    path = Path(path)
    if not path.is_file():
        return []
    text = path.read_text(encoding="utf-8", errors="replace")
    if "## Findings" not in text:
        return []
    body = text.split("## Findings", 1)[1]
    return [ln[2:].strip() for ln in body.splitlines()
            if ln.startswith("- ") and ln[2:].strip().lower() not in ("none", "none.")]
