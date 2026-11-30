"""统一工作目录模式：三个角色、API/CLI 读取往返和读取门禁的离线验证。"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config
from agents.agents import create_agents
from agents.claude_cli_model import ClaudeCliModel
from agents.content_stage import ContentAgent, Doc, parse_file_blocks, run_content_stage
from agents.resilient_model import ResilientModel
from agents.retry_policy import RetrySchedule
from agents.workspace import MAX_READ_CHARS, Workspace


class ScriptedReader:
    """模拟任意 API provider 的文本请求往返，不连接服务端。"""

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def generate(self, messages, **kwargs):
        self.calls.append(messages)
        return SimpleNamespace(content=self.replies.pop(0))


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        (self.root / "inbox").mkdir()
        (self.root / "inbox/idea.md").write_text("AUTHOR MECHANISM", encoding="utf-8")
        (self.root / "inbox/unused.md").write_text("UNREAD SECRET", encoding="utf-8")
        self.config = patch.multiple(config, PROJECT_ROOT=self.root, HAS_PROJECT=True)
        self.config.start()
        self.addCleanup(self.config.stop)
        self.env = patch.dict(os.environ)
        self.env.start()
        self.addCleanup(self.env.stop)
        for name in ("AGENT_READ_MATERIALS", "CLAUDE_CLI_READ_MATERIALS"):
            os.environ.pop(name, None)
        self.docs = [Doc("idea.md", self.root / "inbox/idea.md")]
        self.reads = '<list_files path="."/>\n<read_file path="inbox/idea.md"/>'

    def test_evidence_inputs_are_required(self):
        docs = [Doc("data-index.md", text="numbers"), Doc("citation-check.md", text="missing citation"),
                Doc("note:assigned", text="method description", required=True), Doc("note:optional", text="extra")]
        view = Workspace(docs, self.root)
        self.assertEqual(view.required, {path for name, path, _ in view.manifest if name != "note:optional"})
        view.respond('<list_files path="."/>')
        self.assertEqual(set(view.missing()), view.required)


    def test_all_three_api_roles_default_to_reads_before_output(self):
        for index, role in enumerate(("Manager", "Draft", "Review")):
            with self.subTest(role=role):
                model = ScriptedReader([self.reads, '<file name="out.md">AUTHOR MECHANISM</file>'])
                agents = create_agents(model, model, model)
                agent = agents[index]
                out = self.root / "_work" / role
                result = agent.run_stage("Write from the author source", self.docs, ["out.md"], out)
                self.assertEqual(result.missing, [])
                first = model.calls[0][-1].content
                self.assertIn(str(self.root), first)
                self.assertIn('path="inbox/idea.md"', first)
                self.assertNotIn("AUTHOR MECHANISM", first)
                self.assertIn("AUTHOR MECHANISM", model.calls[1][-1].content)
                self.assertNotIn("UNREAD SECRET", model.calls[1][-1].content)
                audit = json.loads((out / "out.md.reads.json").read_text())
                self.assertTrue(audit["listed"])
                self.assertEqual(audit["read"], ["inbox/idea.md"])
                self.assertEqual(audit["missing"], [])

    def test_unread_sources_block_deliverables_and_ask_for_reads(self):
        final = '<file name="out.md">Premature content</file>'
        model = ScriptedReader([final, self.reads, final])
        out = self.root / "_work/retry"
        result = run_content_stage(ContentAgent(model, "SYS", "Review"), "Review", self.docs, ["out.md"], out)
        self.assertEqual(result.rounds, 3)
        self.assertIn("not accepted", model.calls[1][-1].content)
        self.assertEqual(result.missing, [])
        model = ScriptedReader([final] * 3)
        out = self.root / "_work/blocked"
        result = run_content_stage(ContentAgent(model, "SYS", "Draft"), "Write", self.docs, ["out.md"], out)
        self.assertEqual(result.missing, ["out.md"])
        self.assertFalse((out / "out.md").exists())

    def test_read_requests_are_not_saved_as_single_deliverable(self):
        self.assertEqual(parse_file_blocks(self.reads, ["out.md"]), {})

    def test_reads_search_and_traversal_are_scoped_and_bounded(self):
        workspace = Workspace(self.docs, self.root / "_work")
        listing = workspace.respond('<list_files path="."/>')
        self.assertIn("inbox/", listing)
        listing = workspace.respond('<list_files path="inbox"/>')
        self.assertIn("inbox/idea.md", listing)
        self.assertIn("inbox/unused.md", listing)
        self.assertIn("failed", workspace.respond('<list_files path=".."/>'))
        for path in ("../outside.md", str(self.root / "inbox/unused.md"), "inbox/unused.md", ".env"):
            result = workspace.respond(f'<read_file path="{path}"/>')
            self.assertIn("failed", result)
            self.assertNotIn("UNREAD SECRET", result)
        self.assertEqual(workspace.read, set())
        result = workspace.respond('<search_files query="MECHANISM"/>')
        self.assertIn("AUTHOR MECHANISM", result)
        self.assertEqual(workspace.read, set())
        workspace.respond('<read_file path="inbox/idea.md" start_line="999"/>')
        self.assertEqual(workspace.read, set())
        (self.root / "inbox/idea.md").write_text("x" * 150_000)
        result = workspace.respond('<read_file path="inbox/idea.md" line_count="999999"/>')
        self.assertLess(len(result), MAX_READ_CHARS + 200)
        self.assertNotIn("inbox/idea.md", workspace.read)
        for start in range(MAX_READ_CHARS, 150_000, MAX_READ_CHARS):
            workspace.respond(f'<read_file path="inbox/idea.md" start_char="{start}"/>')
        self.assertIn("inbox/idea.md", workspace.read)
        (self.root / "inbox/idea.md").write_text("CHANGED SOURCE")
        workspace.save_audit(self.root / "_work", "Draft", ["out.md"])
        audit = json.loads((self.root / "_work/out.md.reads.json").read_text())
        self.assertIn("inbox/idea.md", audit["missing"])
        self.assertNotIn("inbox/idea.md", audit["read"])
        workspace.respond('<read_file path="inbox/idea.md" line_count="1"/>')
        self.assertEqual(workspace.coverage["inbox/idea.md"], [(0, len("CHANGED SOURCE"))])

    def test_declared_symlink_cannot_escape_project(self):
        with tempfile.TemporaryDirectory() as other:
            external = Path(other) / "source.md"
            external.write_text("EXTERNAL")
            link = self.root / "inbox/link.md"
            link.symlink_to(external)
            with self.assertRaises(ValueError):
                Workspace([Doc("link", link)], self.root / "_work")

    def test_global_off_switch_restores_inline_for_api_and_cli(self):
        os.environ["AGENT_READ_MATERIALS"] = "0"
        api = ScriptedReader(['<file name="out.md">Content</file>'])
        out = self.root / "_work/inline"
        run_content_stage(ContentAgent(api, "SYS", "Manager"), "Write", self.docs, ["out.md"], out)
        self.assertIn("AUTHOR MECHANISM", api.calls[0][-1].content)
        self.assertFalse(ClaudeCliModel("sonnet").read_materials)

    def test_cli_uses_paper_directory_without_copying_materials(self):
        processes = []
        replies = [self.reads, '<file name="out.md">Written after reading</file>']

        class FakeProcess:
            returncode = 0

            def __init__(self, args, **kwargs):
                self.prompt = ""
                self.cwd = Path(kwargs["cwd"])
                self.assertions = args
                processes.append(self)

            def communicate(self, input=None, timeout=None):
                self.prompt = input
                return json.dumps(dict(is_error=False, result=replies.pop(0), usage={})), ""

        with patch("agents.claude_cli_model.subprocess.Popen", FakeProcess):
            model = ResilientModel(ClaudeCliModel("sonnet"), RetrySchedule())
            out = self.root / "_work/cli"
            result = run_content_stage(ContentAgent(model, "SYS", "Draft"), "Write", self.docs, ["out.md"], out)
        self.assertEqual(result.missing, [])
        self.assertTrue(all(process.cwd == self.root for process in processes))
        self.assertNotIn("AUTHOR MECHANISM", processes[0].prompt)
        self.assertIn("AUTHOR MECHANISM", processes[1].prompt)
        self.assertTrue((self.root / "inbox/idea.md").is_file())
        self.assertFalse((self.root / "materials").exists())


if __name__ == "__main__":
    unittest.main()
