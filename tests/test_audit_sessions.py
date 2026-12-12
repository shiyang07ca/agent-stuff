from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "pi" / "audit-sessions.py"


def _load_audit_module():
    spec = importlib.util.spec_from_file_location("pi_audit_sessions", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_jsonl(path: Path, entries: list[dict | str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    for item in entries:
        lines.append(item if isinstance(item, str) else json.dumps(item, ensure_ascii=False))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class AuditSessionsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_audit_module()
        cls.since = dt.datetime(2026, 11, 10, 0, 0, 0, tzinfo=dt.timezone.utc)
        cls.until = dt.datetime(2026, 12, 10, 0, 0, 0, tzinfo=dt.timezone.utc)

    def test_window_boundaries_and_old_active_sessions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sessions = Path(tmp) / "sessions"
            subagents = Path(tmp) / "subagents"
            # Created before window, has one event before since, one at exact since (included),
            # and one at exact until (excluded by half-open [since, until)).
            _write_jsonl(
                sessions / "proj" / "2026-10-01T00-00-00Z_11111111-1111-4111-8111-111111111111.jsonl",
                [
                    {
                        "type": "session",
                        "version": 3,
                        "id": "11111111-1111-4111-8111-111111111111",
                        "timestamp": "2026-10-01T00:00:00Z",
                        "cwd": "/tmp/demo",
                    },
                    {
                        "type": "message",
                        "id": "e0",
                        "timestamp": "2026-11-09T23:59:59Z",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "toolCall", "id": "c0", "name": "bash", "arguments": {"command": "ls"}}],
                        },
                    },
                    {
                        "type": "message",
                        "id": "e1",
                        "timestamp": "2026-11-10T00:00:00Z",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "toolCall", "id": "c1", "name": "read", "arguments": {"path": "a.txt"}}],
                        },
                    },
                    {
                        "type": "message",
                        "id": "e2",
                        "timestamp": "2026-11-10T00:00:01Z",
                        "message": {
                            "role": "toolResult",
                            "toolCallId": "c1",
                            "toolName": "read",
                            "isError": False,
                            "content": [{"type": "text", "text": "ok"}],
                        },
                    },
                    {
                        "type": "message",
                        "id": "e3",
                        "timestamp": "2026-12-10T00:00:00Z",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "toolCall", "id": "c2", "name": "write", "arguments": {"path": "b.txt"}}],
                        },
                    },
                ],
            )
            report = self.mod.audit_sessions(sessions, subagents, self.since, self.until)
            main = report["main"]
            self.assertEqual(main["scanned_files"], 1)
            self.assertEqual(main["active_files"], 1)
            self.assertEqual(main["old_active_files"], 1)
            self.assertEqual(main["tools"]["calls_total"], 1)
            self.assertEqual(main["tools"]["calls_by_tool"], {"read": 1})
            self.assertEqual(main["tools"]["results_total"], 1)
            self.assertEqual(main["tools"]["missing_results"], 0)

    def test_fork_dedup_lineage_isolation_and_conflicts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sessions = Path(tmp) / "sessions"
            parent_file = sessions / "p" / "2026-11-15T00-00-00Z_22222222-2222-4222-8222-222222222222.jsonl"
            fork_file = sessions / "p" / "2026-11-15T01-00-00Z_33333333-3333-4333-8333-333333333333.jsonl"
            independent_file = sessions / "p" / "2026-11-15T02-00-00Z_44444444-4444-4444-8444-444444444444.jsonl"

            shared_msg = {
                "type": "message",
                "id": "abcd1234",
                "parentId": "root-parent-a",
                "timestamp": "2026-11-15T00:01:00Z",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "toolCall", "id": "call-1", "name": "mcp__internal_svc", "arguments": {}}],
                },
            }
            shared_res = {
                "type": "message",
                "id": "abcd1235",
                "parentId": "abcd1234",
                "timestamp": "2026-11-15T00:01:01Z",
                "message": {
                    "role": "toolResult",
                    "toolCallId": "call-1",
                    "toolName": "mcp__internal_svc",
                    "isError": True,
                    "content": [{"type": "text", "text": "err"}],
                },
            }
            conflict_parent = {
                "type": "message",
                "id": "conf9999",
                "parentId": "abcd1235",
                "timestamp": "2026-11-15T00:02:00Z",
                "message": {"role": "user", "content": "version A"},
            }
            conflict_fork = {
                "type": "message",
                "id": "conf9999",
                "parentId": "rewritten-parent",
                "timestamp": "2026-11-15T00:02:00Z",
                "message": {"role": "user", "content": "version B"},
            }
            weak_entry = {
                "type": "message",
                "timestamp": "2026-11-15T00:03:00Z",
                "message": {"role": "user", "content": "no id entry"},
            }

            _write_jsonl(
                parent_file,
                [
                    {
                        "type": "session",
                        "version": 3,
                        "id": "22222222-2222-4222-8222-222222222222",
                        "timestamp": "2026-11-15T00:00:00Z",
                        "cwd": "/tmp/a",
                    },
                    shared_msg,
                    shared_res,
                    conflict_parent,
                    weak_entry,
                ],
            )
            # Fork rewrites parentId on shared_msg, copies shared_res & weak_entry, and has a conflict on conf9999.
            fork_shared_msg = dict(shared_msg, parentId="fork-rewritten-parent")
            _write_jsonl(
                fork_file,
                [
                    {
                        "type": "session",
                        "version": 3,
                        "id": "33333333-3333-4333-8333-333333333333",
                        "timestamp": "2026-11-15T01:00:00Z",
                        "cwd": "/tmp/a",
                        "parentSession": str(parent_file),
                    },
                    fork_shared_msg,
                    shared_res,
                    conflict_fork,
                    weak_entry,
                ],
            )
            # Independent session with the EXACT same 8-char ID and timestamp must NOT be deduplicated away!
            _write_jsonl(
                independent_file,
                [
                    {
                        "type": "session",
                        "version": 3,
                        "id": "44444444-4444-4444-8444-444444444444",
                        "timestamp": "2026-11-15T02:00:00Z",
                        "cwd": "/tmp/b",
                    },
                    shared_msg,
                    shared_res,
                ],
            )

            report = self.mod.audit_sessions(sessions, None, self.since, self.until)
            main = report["main"]
            self.assertEqual(main["forked_files"], 1)
            # 1 from parent/fork lineage + 1 from independent session = 2 calls & 2 errors (NOT 3, NOT 1).
            self.assertEqual(main["tools"]["calls_by_tool"], {"mcp": 2})
            self.assertEqual(main["tools"]["errors_by_tool"], {"mcp": 2})
            self.assertEqual(main["duplicate_events"], 3)  # shared_msg + shared_res + weak_entry
            self.assertEqual(main["identity_conflicts"], 1)
            self.assertEqual(main["weak_identity_events"], 2)

    def test_context_edit_not_reexecuted_and_retry_evidence_levels(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sessions = Path(tmp) / "sessions"
            _write_jsonl(
                sessions / "p" / "2026-12-01T00-00-00Z_55555555-5555-4555-8555-555555555555.jsonl",
                [
                    {
                        "type": "session",
                        "version": 3,
                        "id": "55555555-5555-4555-8555-555555555555",
                        "timestamp": "2026-12-01T00:00:00Z",
                    },
                    # Initial quota failure -> not_observed
                    {
                        "type": "message",
                        "id": "a1",
                        "parentId": None,
                        "timestamp": "2026-12-01T00:00:01Z",
                        "message": {
                            "role": "assistant",
                            "stopReason": "error",
                            "errorMessage": "Antigravity quota exhausted; resets in 2h",
                            "content": [],
                        },
                    },
                    # Two consecutive context_edits (one non-null replacement containing fake toolCall, one null omit)
                    {
                        "type": "context_edit",
                        "id": "ce1",
                        "parentId": "a1",
                        "timestamp": "2026-12-01T00:00:02Z",
                        "targetId": "a1",
                        "replacement": None,
                    },
                    {
                        "type": "context_edit",
                        "id": "ce2",
                        "parentId": "ce1",
                        "timestamp": "2026-12-01T00:00:02Z",
                        "targetId": "other",
                        "replacement": {
                            "role": "assistant",
                            "content": [{"type": "toolCall", "id": "fake", "name": "bash", "arguments": {}}],
                        },
                    },
                    # Retry failure after null context_edit targeting a1 -> inferred
                    {
                        "type": "message",
                        "id": "a2",
                        "parentId": "ce2",
                        "timestamp": "2026-12-01T00:00:05Z",
                        "message": {
                            "role": "assistant",
                            "stopReason": "error",
                            "errorMessage": "Antigravity quota exhausted; resets in 2h",
                            "content": [],
                        },
                    },
                    # Explicit auto_retry_start -> confirmed
                    {
                        "type": "auto_retry_start",
                        "id": "rs1",
                        "parentId": "a2",
                        "timestamp": "2026-12-01T00:00:06Z",
                    },
                    {
                        "type": "message",
                        "id": "a3",
                        "parentId": "rs1",
                        "timestamp": "2026-12-01T00:00:09Z",
                        "message": {
                            "role": "assistant",
                            "stopReason": "error",
                            "errorMessage": "503 Service temporarily unavailable",
                            "content": [],
                        },
                    },
                    # Intervening user message breaks retry chain -> not_observed
                    {
                        "type": "context_edit",
                        "id": "ce3",
                        "parentId": "a3",
                        "timestamp": "2026-12-01T00:00:10Z",
                        "targetId": "a3",
                        "replacement": None,
                    },
                    {
                        "type": "message",
                        "id": "u1",
                        "parentId": "ce3",
                        "timestamp": "2026-12-01T00:00:20Z",
                        "message": {"role": "user", "content": "continue"},
                    },
                    {
                        "type": "message",
                        "id": "a4",
                        "parentId": "u1",
                        "timestamp": "2026-12-01T00:00:21Z",
                        "message": {
                            "role": "assistant",
                            "stopReason": "error",
                            "errorMessage": "Antigravity quota exhausted; resets in 2h",
                            "content": [],
                        },
                    },
                    # Regression P2a: failed A -> user U -> null context_edit(A) -> failed B MUST be not_observed.
                    {
                        "type": "message",
                        "id": "u2",
                        "parentId": "a4",
                        "timestamp": "2026-12-01T00:00:25Z",
                        "message": {"role": "user", "content": "retry manually"},
                    },
                    {
                        "type": "context_edit",
                        "id": "ce4",
                        "parentId": "u2",
                        "timestamp": "2026-12-01T00:00:26Z",
                        "targetId": "a4",
                        "replacement": None,
                    },
                    {
                        "type": "message",
                        "id": "a5",
                        "parentId": "ce4",
                        "timestamp": "2026-12-01T00:00:27Z",
                        "message": {
                            "role": "assistant",
                            "stopReason": "error",
                            "errorMessage": "Antigravity quota exhausted; resets in 2h",
                            "content": [],
                        },
                    },
                    # Regression P2b: failed A -> auto_retry_start -> null context_edit(A) -> failed B MUST be confirmed (not inferred).
                    {
                        "type": "auto_retry_start",
                        "id": "rs2",
                        "parentId": "a5",
                        "timestamp": "2026-12-01T00:00:28Z",
                    },
                    {
                        "type": "context_edit",
                        "id": "ce5",
                        "parentId": "rs2",
                        "timestamp": "2026-12-01T00:00:29Z",
                        "targetId": "a5",
                        "replacement": None,
                    },
                    {
                        "type": "message",
                        "id": "a6",
                        "parentId": "ce5",
                        "timestamp": "2026-12-01T00:00:31Z",
                        "message": {
                            "role": "assistant",
                            "stopReason": "error",
                            "errorMessage": "Antigravity quota exhausted; resets in 2h",
                            "content": [],
                        },
                    },
                ],
            )
            report = self.mod.audit_sessions(sessions, None, self.since, self.until)
            main = report["main"]
            # context_edit replacement must NEVER be counted as a tool call.
            self.assertEqual(main["tools"]["calls_total"], 0)
            self.assertEqual(main["assistant_errors"]["total"], 6)
            self.assertEqual(
                main["assistant_errors"]["by_category"],
                {"rate_limit_quota": 5, "service_unavailable_503": 1},
            )
            self.assertEqual(
                main["assistant_errors"]["by_retry_evidence"],
                {"confirmed": 2, "inferred": 1, "not_observed": 3},
            )

    def test_subagent_shared_session_continuation_and_corrupt_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sessions = Path(tmp) / "sessions"
            subagents = Path(tmp) / "subagents"
            parent_dir = subagents / "parent-1"
            shared_jsonl = parent_dir / "run-1" / "session" / "2026-12-02T00-00-00Z_66666666-6666-4666-8666-666666666666.jsonl"
            _write_jsonl(
                shared_jsonl,
                [
                    {
                        "type": "session",
                        "version": 3,
                        "id": "66666666-6666-4666-8666-666666666666",
                        "timestamp": "2026-12-02T00:00:00Z",
                    },
                    {
                        "type": "message",
                        "id": "sm1",
                        "timestamp": "2026-12-02T00:01:00Z",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "toolCall", "id": "sc1", "name": "codemode", "arguments": {"code": "x"}}],
                        },
                    },
                    {
                        "type": "message",
                        "id": "sm2",
                        "timestamp": "2026-12-02T00:01:01Z",
                        "message": {
                            "role": "toolResult",
                            "toolCallId": "sc1",
                            "toolName": "codemode",
                            "isError": True,
                            "content": [{"type": "text", "text": "SyntaxError: unexpected end of string"}],
                        },
                    },
                    {
                        "type": "message",
                        "id": "sm3",
                        "timestamp": "2026-12-02T00:01:05Z",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "toolCall", "id": "sc2", "name": "bash", "arguments": {"command": "true"}}],
                        },
                    },
                    {
                        "type": "message",
                        "id": "sm4",
                        "timestamp": "2026-12-02T00:01:06Z",
                        "message": {
                            "role": "toolResult",
                            "toolCallId": "sc2",
                            "toolName": "bash",
                            "isError": False,
                            "content": [{"type": "text", "text": ""}],
                        },
                    },
                ],
            )
            ts_ms = int(dt.datetime(2026, 12, 2, 0, 5, 0, tzinfo=dt.timezone.utc).timestamp() * 1000)
            (parent_dir / "run-1" / "state.json").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "runId": "run-1",
                        "status": "completed",
                        "role": "implementation",
                        "profile": "codex",
                        "stopConfirmed": True,
                        "sessionFile": str(shared_jsonl),
                        "finishedAt": ts_ms,
                    }
                ),
                encoding="utf-8",
            )
            (parent_dir / "run-2").mkdir(parents=True, exist_ok=True)
            (parent_dir / "run-2" / "state.json").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "runId": "run-2",
                        "resumedFrom": "run-1",
                        "status": "failed",
                        "role": "custom-role",
                        "profile": "secret-profile",
                        "stopConfirmed": False,
                        "sessionFile": str(shared_jsonl),
                        "finishedAt": ts_ms + 60_000,
                    }
                ),
                encoding="utf-8",
            )
            # Missing sessionFile + corrupt state
            (parent_dir / "run-3").mkdir(parents=True, exist_ok=True)
            (parent_dir / "run-3" / "state.json").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "runId": "run-3",
                        "status": "completed",
                        "stopConfirmed": True,
                        "sessionFile": str(parent_dir / "does-not-exist.jsonl"),
                        "finishedAt": ts_ms + 120_000,
                    }
                ),
                encoding="utf-8",
            )
            (parent_dir / "run-bad").mkdir(parents=True, exist_ok=True)
            (parent_dir / "run-bad" / "state.json").write_text("{corrupt json", encoding="utf-8")

            report = self.mod.audit_sessions(sessions, subagents, self.since, self.until)
            sub = report["subagents"]
            runs = report["subagent_runs"]
            # Shared JSONL is scanned and counted ONCE despite 2 state.json references.
            self.assertEqual(sub["scanned_files"], 1)
            self.assertEqual(sub["tools"]["calls_total"], 2)
            self.assertEqual(sub["codemode"]["calls"], 1)
            self.assertEqual(sub["codemode"]["syntax_errors"], 1)
            self.assertEqual(sub["codemode"]["unclosed_string_errors"], 1)
            self.assertEqual(sub["codemode"]["next_tool_outcome"], {"success": 1, "error": 0, "missing": 0})
            self.assertEqual(runs["total_runs"], 3)
            self.assertEqual(runs["resumed_runs"], 1)
            self.assertEqual(runs["shared_session_file_runs"], 2)
            self.assertEqual(runs["by_status"], {"completed": 2, "failed": 1})
            self.assertEqual(runs["by_role"], {"implementation": 1, "none": 1, "unknown": 1})
            self.assertEqual(runs["stop_confirmed"], {"true": 2, "false": 1, "unknown": 0})
            self.assertEqual(report["data_quality"]["corrupt_states"], 1)
            self.assertEqual(report["data_quality"]["missing_session_files"], 1)

    def test_skills_commands_review_work_and_missing_results(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sessions = Path(tmp) / "sessions"
            _write_jsonl(
                sessions / "p" / "2026-12-08T00-00-00Z_77777777-7777-4777-8777-777777777777.jsonl",
                [
                    {
                        "type": "session",
                        "version": 3,
                        "id": "77777777-7777-4777-8777-777777777777",
                        "timestamp": "2026-12-08T00:00:00Z",
                    },
                    {
                        "type": "message",
                        "id": "u1",
                        "timestamp": "2026-12-08T01:00:00Z",
                        "message": {
                            "role": "user",
                            "content": '<skill name="verify-setup" location="/x">body</skill>\n'
                            '<skill name="setup-verification" location="/y">body</skill>\n/reflect',
                        },
                    },
                    {
                        "type": "message",
                        "id": "u2",
                        "timestamp": "2026-12-08T01:01:00Z",
                        "message": {
                            "role": "user",
                            "content": "在开始执行前，先把当前任务变深：...",
                        },
                    },
                    {
                        "type": "message",
                        "id": "refine",
                        "timestamp": "2026-12-08T01:01:01Z",
                        "message": {"role": "user", "content": "只读分析并重写下面的任务，不执行任务本身"},
                    },
                    {
                        "type": "message",
                        "id": "a1",
                        "timestamp": "2026-12-08T01:02:00Z",
                        "message": {
                            "role": "assistant",
                            "content": [
                                {"type": "toolCall", "id": "r1", "name": "read", "arguments": {"path": "/Users/x/.agents/skills/correct/SKILL.md"}},
                                {"type": "toolCall", "id": "r2", "name": "read", "arguments": {"path": "/repo/custom-skills/engineering/correct/SKILL.md"}},
                                {"type": "toolCall", "id": "r3", "name": "read", "arguments": {"path": "/tmp/other/verify-setup/SKILL.md"}},
                                {"type": "toolCall", "id": "rw1", "name": "review_work", "arguments": {"kind": "change"}},
                                {"type": "toolCall", "id": "rw2", "name": "review_work", "arguments": {"kind": "decision"}},
                                {"type": "toolCall", "id": "cm_missing", "name": "codemode", "arguments": {"code": "1+1"}},
                            ],
                        },
                    },
                    {
                        "type": "message",
                        "id": "tr1",
                        "timestamp": "2026-12-08T01:02:01Z",
                        "message": {
                            "role": "toolResult",
                            "toolCallId": "r1",
                            "toolName": "read",
                            "isError": False,
                            "content": [{"type": "text", "text": "skill content"}],
                        },
                    },
                ],
            )
            report = self.mod.audit_sessions(sessions, None, self.since, self.until)
            main = report["main"]
            self.assertEqual(
                main["skills"]["correct"],
                {"explicit": 0, "runtime_path_read": 1, "repo_source_read": 1, "ambiguous": 0},
            )
            self.assertEqual(
                main["skills"]["verify-setup"],
                {"explicit": 1, "runtime_path_read": 0, "repo_source_read": 0, "ambiguous": 1},
            )
            self.assertEqual(main["commands"], {"reflect": 0, "refine": 1, "reframe": 0, "sharpen": 1})
            self.assertEqual(main["skills"]["setup-verification"]["explicit"], 1)
            self.assertEqual(main["review_work"]["total_calls"], 2)
            self.assertEqual(main["review_work"]["unique_sessions"], 1)
            self.assertEqual(main["review_work"]["by_kind"], {"change": 1, "decision": 1})
            self.assertEqual(main["review_work"]["by_week"], {"2026-W50": 2})
            self.assertEqual(main["codemode"]["calls"], 1)
            self.assertEqual(main["codemode"]["missing_results"], 1)
            self.assertEqual(main["tools"]["missing_results"], 5)

    def test_strict_redaction_cli_end_to_end(self) -> None:
        sentinels = [
            "SENTINEL_CWD_CORP_99",
            "SENTINEL_FILENAME_XYZ",
            "SENTINEL_MCP_INTERNAL_TOOL",
            "SENTINEL_CUSTOM_TOOL_NAME",
            "SENTINEL_PROVIDER_SECRET",
            "SENTINEL_MODEL_SECRET",
            "SENTINEL_PROFILE_SECRET",
            "SENTINEL_ROLE_SECRET",
            "SENTINEL_ERROR_TOKEN_AKIA1234",
            "SENTINEL_USER_PROMPT_BODY",
            "SENTINEL_BAD_JSON_LINE",
            "SENTINEL_BAD_STATE_CONTENT",
            "SENTINEL_TOOL_ARG_SECRET",
        ]
        with tempfile.TemporaryDirectory() as tmp:
            sessions = Path(tmp) / "sessions"
            subagents = Path(tmp) / "subagents"
            out_file = Path(tmp) / "audit-out.json"
            _write_jsonl(
                sessions / "SENTINEL_CWD_CORP_99" / "2026-12-05T00-00-00Z_SENTINEL_FILENAME_XYZ.jsonl",
                [
                    {
                        "type": "session",
                        "version": 3,
                        "id": "88888888-8888-4888-8888-888888888888",
                        "timestamp": "2026-12-05T00:00:00Z",
                        "cwd": "/Users/dev/work/SENTINEL_CWD_CORP_99",
                    },
                    {
                        "type": "message",
                        "id": "u1",
                        "timestamp": "2026-12-05T00:01:00Z",
                        "message": {"role": "user", "content": "please inspect SENTINEL_USER_PROMPT_BODY"},
                    },
                    {
                        "type": "message",
                        "id": "a1",
                        "timestamp": "2026-12-05T00:01:05Z",
                        "message": {
                            "role": "assistant",
                            "provider": "SENTINEL_PROVIDER_SECRET",
                            "model": "SENTINEL_MODEL_SECRET",
                            "stopReason": "error",
                            "errorMessage": "rate limit SENTINEL_ERROR_TOKEN_AKIA1234",
                            "content": [
                                {
                                    "type": "toolCall",
                                    "id": "t1",
                                    "name": "mcp__SENTINEL_MCP_INTERNAL_TOOL",
                                    "arguments": {"secret": "SENTINEL_TOOL_ARG_SECRET"},
                                },
                                {
                                    "type": "toolCall",
                                    "id": "t2",
                                    "name": "SENTINEL_CUSTOM_TOOL_NAME",
                                    "arguments": {"path": "/Users/dev/work/SENTINEL_CWD_CORP_99/a.py"},
                                },
                            ],
                        },
                    },
                    "{not valid json SENTINEL_BAD_JSON_LINE",
                ],
            )
            bad_state_dir = subagents / "parent" / "run-sentinel"
            bad_state_dir.mkdir(parents=True, exist_ok=True)
            (bad_state_dir / "state.json").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "runId": "run-sentinel",
                        "status": "completed",
                        "role": "SENTINEL_ROLE_SECRET",
                        "profile": "SENTINEL_PROFILE_SECRET",
                        "stopConfirmed": True,
                        "finishedAt": "2026-12-05T00:02:00Z",
                    }
                ),
                encoding="utf-8",
            )
            bad_state_dir2 = subagents / "parent" / "run-bad"
            bad_state_dir2.mkdir(parents=True, exist_ok=True)
            (bad_state_dir2 / "state.json").write_text("{corrupt SENTINEL_BAD_STATE_CONTENT", encoding="utf-8")

            proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT_PATH),
                    "--sessions-dir",
                    str(sessions),
                    "--subagents-dir",
                    str(subagents),
                    "--since",
                    "2026-11-10T00:00:00Z",
                    "--until",
                    "2026-12-10T00:00:00Z",
                    "--output",
                    str(out_file),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            file_output = out_file.read_text(encoding="utf-8")
            parsed = json.loads(file_output)
            self.assertEqual(parsed["main"]["tools"]["calls_by_tool"], {"mcp": 1, "other_tool": 1})
            self.assertEqual(parsed["subagent_runs"]["by_role"], {"unknown": 1})
            self.assertEqual(parsed["main"]["parse_errors"], 1)
            self.assertEqual(parsed["data_quality"]["corrupt_states"], 1)

            combined_text = proc.stdout + "\n" + proc.stderr + "\n" + file_output
            for sentinel in sentinels:
                self.assertNotIn(sentinel, combined_text, f"Redaction leak detected for {sentinel}")

    def test_symlink_loop_and_lone_surrogate_do_not_crash_or_leak(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sessions = Path(tmp) / "sessions"
            subagents = Path(tmp) / "subagents"
            loop_dir = sessions / "SENTINEL_LOOP_PROJ"
            loop_dir.mkdir(parents=True, exist_ok=True)
            loop_path = loop_dir / "SENTINEL_SYMLINK_LOOP.jsonl"
            os.symlink(loop_path.name, loop_path)

            # Lone UTF-16 surrogate (\ud800) inside valid JSON string.
            surrogate_file = loop_dir / "2026-12-05T00-00-00Z_99999999-9999-4999-8999-999999999999.jsonl"
            surrogate_file.write_text(
                '{"type":"session","version":3,"id":"99999999-9999-4999-8999-999999999999","timestamp":"2026-12-05T00:00:00Z"}\n'
                '{"type":"message","id":"m1","timestamp":"2026-12-05T00:01:00Z","message":{"role":"user","content":"bad \\ud800 SENTINEL_SURROGATE"}}\n',
                encoding="utf-8",
            )

            proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT_PATH),
                    "--sessions-dir",
                    str(sessions),
                    "--subagents-dir",
                    str(subagents),
                    "--since",
                    "2026-11-10T00:00:00Z",
                    "--until",
                    "2026-12-10T00:00:00Z",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stderr, "")
            parsed = json.loads(proc.stdout)
            self.assertEqual(parsed["main"]["parse_errors"], 1)
            self.assertEqual(parsed["main"]["active_files"], 1)
            combined = proc.stdout + "\n" + proc.stderr
            for sentinel in ("SENTINEL_LOOP_PROJ", "SENTINEL_SYMLINK_LOOP", "SENTINEL_SURROGATE", str(REPO_ROOT)):
                self.assertNotIn(sentinel, combined)


if __name__ == "__main__":
    unittest.main()
