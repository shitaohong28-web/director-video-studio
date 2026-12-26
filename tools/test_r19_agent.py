"""Offline integration checks for actual stdio and function-call subprocesses."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

TOOLS = Path(__file__).resolve().parent
AGENT = TOOLS / "studio_agent.py"
COMMAND = [sys.executable, "-B", "-E", "-s", "-X", "utf8", str(AGENT)]
TOOL_NAMES = {"studio_status", "studio_demo", "studio_plan", "studio_summary", "studio_preview"}
PRIVATE_TEXT = "不能回传的虚构访谈口令"


def encoded(value):
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


def message(ident, method, **params):
    item = {"jsonrpc": "2.0", "method": method, "params": params}
    if ident is not None:
        item["id"] = ident
    return item


def initialize(version="2025-11-25"):
    return message(1, "initialize", protocolVersion=version, capabilities={},
                   clientInfo={"name": "offline-test", "version": "1"})


READY = message(None, "notifications/initialized")


def call(ident, name, **arguments):
    return message(ident, "tools/call", name=name, arguments=arguments)


def fixture():
    # Several separate question/answer groups supply genuinely different options.
    segments = []
    for place in ("花园", "球场", "工作坊", "阅览室", "操场", "礼堂"):
        for person, text in [
            ("HOST", f"为什么选择在{place}试点？"),
            ("GUEST_A", f"因为附近居民来{place}方便。"),
            ("GUEST_B", f"但是{place}的场地要先预约。"),
            ("GUEST_A", f"所以我们保留了{place}的候补登记。"),
            ("GUEST_A", f"最后，{place}的预约交给志愿者管理。"),
            ("HOST", "[SILENCE]"),
        ]:
            t = 5 * len(segments)
            segments.append({"start": t, "end": t + 5, "speaker": person, "text": text})
    segments[1]["text"] += PRIVATE_TEXT
    return {"segments": segments}


class AgentBoundary(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="代理 测试 ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.workspace = self.root / "工作 区"
        self.inbox = self.workspace / "inbox"
        self.env = {k: v for k, v in os.environ.items() if k.upper() in {"SYSTEMROOT", "WINDIR"}}
        self.env.update({k: str(self.root) for k in ("USERPROFILE", "HOME", "TMP", "TEMP", "TMPDIR")})
        # A deliberately broken *test* profile must neither be used nor repaired.
        self.config = self.root / "environment.json"
        self.config.write_text(PRIVATE_TEXT, encoding="utf-8")
        self.env.update(VIDEO_DIRECTOR_HOME=str(self.root / "broken"),
                        VIDEO_DIRECTOR_ENVIRONMENT_CONFIG=str(self.config),
                        VIDEO_DIRECTOR_HISTORY_ROOTS=str(self.root),
                        VIDEO_DIRECTOR_WORK_INDEX=str(self.config),
                        VIDEO_DIRECTOR_INDEX_ONLY="1", PYTHONIOENCODING="ascii")

    def run_cli(self, *args, data=b"", fails=False, workspace=True):
        cmd = list(COMMAND) + list(args)
        if workspace:
            cmd.extend(["--workspace", str(self.workspace)])
        result = subprocess.run(cmd, input=data, capture_output=True, cwd=self.root, env=self.env, timeout=120)
        self.assertEqual(result.returncode, 2 if fails else 0, (result.stdout, result.stderr))
        self.assertEqual(result.stderr, b"")
        self.assertTrue(result.stdout.endswith(b"\n"))
        for fragment in (str(self.root), self.root.name, str(TOOLS), PRIVATE_TEXT):
            self.assertNotIn(fragment.encode("utf-8"), result.stdout)
        self.assertEqual(self.config.read_text("utf-8"), PRIVATE_TEXT)
        self.assertFalse((self.root / "broken").exists())
        return [json.loads(line.decode("utf-8")) for line in result.stdout.splitlines()]

    def direct(self, tool, args, **opts):
        value, = self.run_cli("call", tool, data=args if isinstance(args, bytes) else encoded(args), **opts)
        return value

    def session(self, *items):
        return self.run_cli("serve", data=b"".join(
            (item if isinstance(item, bytes) else encoded(item)) + b"\n" for item in items))

    def assert_safe_run(self, result):
        self.assertRegex(result["run_id"], "^[a-f0-9]{20}$")
        self.assertEqual(result["run_dir"], "runs/" + result["run_id"])
        self.assertEqual(result["native_reviewer"], "NOT_RUN")
        self.assertTrue(result["human_review_required"])
        self.assertTrue(result["offline_only"])
        self.assertFalse(result["media_rendered"] or result["final_master_generated"])
        for relative in result["outputs"].values():
            self.assertTrue(relative.startswith(result["run_dir"] + "/"))
            path = self.workspace / relative
            self.assertTrue(path.resolve().is_relative_to(self.workspace))
            self.assertGreater(path.stat().st_size, 0)
        loaded = self.direct("studio_summary", {"run_id": result["run_id"]})
        self.assertEqual(loaded, result)

    def test_catalog_versions_notifications_and_default_workspace(self):
        tools, = self.run_cli("tools", workspace=False)
        self.assertEqual({t["function"]["name"] for t in tools}, TOOL_NAMES)
        self.assertTrue(all(t["type"] == "function" for t in tools))
        for version in ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05", "unsupported"):
            with self.subTest(version=version):
                responses = self.session(initialize(version), message(2, "ping"), call(3, "studio_demo"), READY,
                                         message(4, "tools/list"), call(None, "studio_demo"),
                                         message(None, "notifications/cancelled"), call("读", "studio_status"))
                self.assertEqual([row["id"] for row in responses], [1, 2, 3, 4, "读"])
                selected = "2025-11-25" if version == "unsupported" else version
                self.assertEqual(responses[0]["result"]["protocolVersion"], selected)
                self.assertEqual(responses[1]["result"], {})
                self.assertEqual(responses[2]["error"]["code"], -32002)
                mcp = responses[3]["result"]["tools"]
                self.assertEqual({t["name"] for t in mcp}, TOOL_NAMES)
                self.assertEqual([t["inputSchema"] for t in mcp], [t["function"]["parameters"] for t in tools])
                self.assertTrue(all(t["inputSchema"]["additionalProperties"] is False for t in mcp))
                status = responses[-1]["result"]
                self.assertFalse(status["isError"])
                self.assertEqual(json.loads(status["content"][0]["text"])["status"], "READY_OFFLINE")
                self.assertEqual("structuredContent" in status, selected >= "2025-06-18")
        self.assertFalse(self.workspace.exists())
        self.assertFalse(self.direct("studio_status", {}, workspace=False)["inbox_exists"])
        default = self.root / ".video-director-workspace" / "agents" / "inbox"
        default.mkdir(parents=True)
        self.assertTrue(self.direct("studio_status", {}, workspace=False)["inbox_exists"])

    def test_demo_real_workbench_and_summary_projection(self):
        response = self.session(initialize(), READY, call(2, "studio_demo", option="B"))[-1]["result"]
        self.assertFalse(response["isError"])
        demo = response["structuredContent"]
        self.assertEqual(json.loads(response["content"][0]["text"]), demo)
        self.assertEqual(demo["status"], "DEMO_READY")
        self.assertEqual(demo["selected_option"], "B")
        self.assertEqual(demo["auto_review"], "PARTIAL_TEXT_ONLY")
        self.assertTrue(demo["subtitle_warnings"])
        self.assertEqual([opt["estimated_duration_sec"] for opt in demo["options"]], [26, 20])
        self.assert_safe_run(demo)
        workbench = self.workspace / demo["outputs"]["workbench_html"]
        self.assertIn("<html", workbench.read_text("utf-8").lower())
        report = workbench.parent / "AUTO_REVIEW_SUMMARY.json"
        doc = json.loads(report.read_bytes())
        doc["engine_report"]["status"] = PRIVATE_TEXT
        report.write_bytes(encoded(doc))
        bad = self.direct("studio_summary", {"run_id": demo["run_id"]}, fails=True)
        self.assertEqual(bad["error"], "SUMMARY_UNAVAILABLE")

    def test_real_plan_and_private_text(self):
        folder = self.inbox / "周末 访谈"
        folder.mkdir(parents=True)
        path = folder / "节目.json"
        original = encoded(fixture())
        path.write_bytes(original)
        args = {"transcript": "周末 访谈/节目.json", "option": "B", "target_duration_sec": 105,
                "subject": "虚构讲述者", "topic": "如何开放公共空间"}
        result = self.direct("studio_plan", args)
        self.assertEqual(result["status"], "PROPOSALS_READY")
        self.assertEqual(result["selected_option"], "B")
        self.assertEqual(result["target_duration_sec"], 105)
        self.assertEqual(result["segment_count"], 36)
        self.assertEqual([item["option"] for item in result["options"]], ["A", "B"])
        self.assertTrue(all("coherence" in item and "speech_sec" in item for item in result["options"]))
        self.assert_safe_run(result)
        self.assertEqual(path.read_bytes(), original)
        brief = self.workspace / result["outputs"]["brief"]
        self.assertEqual(json.loads(brief.read_bytes())["selected_option_id"], "OPT_B_TENSION_REORDER")
        self.assertIn("原片选段", (self.workspace / result["outputs"]["compare_html"]).read_text("utf-8"))
        self.assertIn(PRIVATE_TEXT, (brief.parent / "imported_research.json").read_text("utf-8"))
        self.assertEqual((brief.parent.parent / "source.json").read_bytes(), original)
        brief.write_bytes(brief.read_bytes() + b"\n")
        changed = self.direct("studio_summary", {"run_id": result["run_id"]}, fails=True)
        self.assertEqual(changed["error"], "SUMMARY_UNAVAILABLE")

    def test_import_limits_estimates_short_and_invalid_timing(self):
        self.inbox.mkdir(parents=True)
        (self.inbox / "未记时.txt").write_text("嘉宾：" + PRIVATE_TEXT, encoding="utf-8-sig")
        (self.inbox / "短.srt").write_text(
            "1\n00:00:00,000 --> 00:00:02,000\n主持人：为什么？\n\n"
            "2\n00:00:02,000 --> 00:00:04,000\n嘉宾：" + PRIVATE_TEXT, encoding="utf-8")
        (self.inbox / "坏.srt").write_text("1\nbad --> 00:00:01,000\n" + PRIVATE_TEXT, encoding="utf-8")
        replies = self.session(initialize(), READY,
                               call(2, "studio_plan", transcript="未记时.txt"),
                               call(3, "studio_plan", transcript="短.srt"),
                               call(4, "studio_plan", transcript="坏.srt"))
        estimated, short, invalid = [item["result"]["structuredContent"] for item in replies[1:]]
        self.assertEqual(estimated["status"], "TIMECODES_REQUIRED")
        self.assertEqual(short["status"], "MORE_MATERIAL_REQUIRED")
        self.assertNotEqual(estimated["run_id"], short["run_id"])
        for result in (estimated, short):
            self.assert_safe_run(result)
            self.assertFalse(result["options"])
            self.assertNotIn("brief", result["outputs"])
        self.assertTrue(replies[-1]["result"]["isError"])
        self.assertEqual(invalid["error"], "WORKFLOW_FAILED")

    def test_rpc_limits_and_recovery(self):
        frames = self.session(
            b"{", b"\xff", b" " * 65537, b'{"jsonrpc":"2.0","id":0,"id":1}', [], initialize(), READY,
            initialize(), message(True, "ping"), message(2, "resources/list"),
            call(3, "studio_publish"), call(4, "studio_demo", option="C"),
            message(5, "tools/call", name="studio_plan", arguments=[]),
            message(6, "tools/list", cursor="unknown"), message(7, "ping"))
        self.assertEqual([r["error"]["code"] for r in frames[:5]], [-32700, -32700, -32600, -32700, -32600])
        self.assertEqual([r["error"]["code"] for r in frames[6:10]], [-32600, -32600, -32601, -32602])
        for item in frames[10:12]:
            self.assertTrue(item["result"]["isError"])
            self.assertEqual(item["result"]["structuredContent"]["error"], "INVALID_ARGUMENTS")
        self.assertEqual(frames[-2]["error"]["code"], -32602)
        self.assertEqual(frames[-1]["result"], {})
        self.assertFalse(self.workspace.exists())
        for malformed in (b"{}", b"null", b"{", b" " * 65537, b'{"option":NaN}'):
            self.assertIn("error", self.direct("studio_plan", malformed, fails=True))
        self.assertEqual(self.direct("studio_publish", {}, fails=True)["error"], "UNKNOWN_TOOL")

    def test_no_paths_commands_overrides_or_binary(self):
        self.inbox.mkdir(parents=True)
        outside = self.root / "秘密.txt"
        outside.write_text(PRIVATE_TEXT, encoding="utf-8")
        (self.inbox / "binary.txt").write_bytes(b"not\x00text")
        (self.inbox / "oversized.txt").write_bytes(b"x" * (1024 * 1024 + 1))
        (self.inbox / "lines.txt").write_bytes(b"x\n" * 4097)
        (self.inbox / "bad.txt").write_bytes(b"\xff")
        (self.inbox / "ok.txt").write_text("本地虚构稿件", encoding="utf-8")
        unsafe = [str(outside), "../秘密.txt", "..\\秘密.txt", "/outside.txt", "\\\\host\\share\\x.txt",
                  "Z:" + "/outside.txt", "Z:outside.txt", "ok.txt:stream.txt", "CON.txt", "x/../ok.txt",
                  "sub. /ok.txt", "oversized.txt", "lines.txt", "binary.txt", "bad.txt",
                  "ok.txt.", "bad.mp4", "bad.txt\x00", "missing.json"]
        invalid = [{"transcript": path} for path in unsafe]
        for key in ("workspace", "media", "out", "command", "config", "approve", "publish", "url"):
            invalid.append({"transcript": "ok.txt", key: "test"})
        for target in (True, -1, 0, 86401, "10", None, [], {}):
            invalid.append({"transcript": "ok.txt", "target_duration_sec": target})
        invalid += [{"transcript": "ok.txt", "topic": " "}, {"transcript": "ok.txt", "subject": "s" * 161}]
        requests = [call(i + 2, "studio_plan", **args) for i, args in enumerate(invalid)]
        requests.extend([call(100, "studio_summary", run_id="../inbox"), call(101, "studio_demo", config="x")])
        replies = self.session(initialize(), READY, *requests)[1:]
        self.assertEqual(len(replies), len(requests))
        for row in replies:
            self.assertTrue(row["result"]["isError"], row["id"])
        self.assertFalse((self.workspace / "runs").exists())
        self.assertEqual(outside.read_text("utf-8"), PRIVATE_TEXT)
        self.workspace = TOOLS.parent
        self.assertEqual(self.direct("studio_status", {}, fails=True)["error"], "UNSAFE_WORKSPACE")

    def test_hard_link_cannot_be_imported(self):
        self.inbox.mkdir(parents=True)
        other = self.root / "outside.txt"
        other.write_text(PRIVATE_TEXT, encoding="utf-8")
        try:
            os.link(other, self.inbox / "linked.txt")
        except PermissionError:
            self.skipTest("Host does not permit hard-link fixtures")
        result = self.direct("studio_plan", {"transcript": "linked.txt"}, fails=True)
        self.assertEqual(result["error"], "INVALID_TRANSCRIPT")
        self.assertFalse((self.workspace / "runs").exists())

    def test_linked_directories_cannot_redirect_reads_or_writes(self):
        def link(target, path):
            if os.name == "nt":
                import _winapi
                _winapi.CreateJunction(str(target), str(path))
            else:
                path.symlink_to(target, target_is_directory=True)

        self.inbox.mkdir(parents=True)
        other = self.root / "outside"
        other.mkdir()
        (other / "text.txt").write_text(PRIVATE_TEXT, encoding="utf-8")
        try:
            link(other, self.inbox / "redirect")
        except PermissionError:
            self.skipTest("Host does not permit junction or symlink fixtures")
        rejected = self.direct("studio_plan", {"transcript": "redirect/text.txt"}, fails=True)
        self.assertEqual(rejected["error"], "INVALID_TRANSCRIPT")
        link(other, self.workspace / "runs")
        self.assertEqual(self.direct("studio_demo", {}, fails=True)["error"], "UNSAFE_WORKSPACE")
        self.assertEqual([file.name for file in other.iterdir()], ["text.txt"])
        self.workspace = self.root / "linked-workspace"
        link(other, self.workspace)
        self.assertEqual(self.direct("studio_demo", {}, fails=True)["error"], "UNSAFE_WORKSPACE")


if __name__ == "__main__":
    unittest.main()
