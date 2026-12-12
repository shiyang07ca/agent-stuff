#!/usr/bin/env python3
"""只读分析本机 Pi 主会话与子代理会话 JSONL，输出严格脱敏的统计 JSON。

纯 Python 3.11+ 标准库实现（遵循 ADR 0006）。绝不写入 ~/.pi/，默认不输出
项目名、路径、文件名、会话/事件 ID、工具参数、错误原文、消息正文或非白名单自由键。

用法：
  python3 pi/audit-sessions.py [--days 30] [--since ISO] [--until ISO]
"""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
SCRIPT_VERSION = "1.0.0"

PUBLIC_TOOLS: frozenset[str] = frozenset(
    {
        "read",
        "write",
        "edit",
        "bash",
        "codemode",
        "subagent",
        "review_work",
        "delegate",
        "inspect_worktree",
        "background_start",
        "background_list",
        "background_logs",
        "background_stop",
        "get_goal",
        "create_goal",
        "update_goal",
        "web_search",
        "tool_search",
        "ask_user_question",
    }
)

TRACKED_SKILLS: tuple[str, ...] = ("correct", "verify-setup", "setup-verification")

TRACKED_COMMAND_SIGNATURES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("reflect", ("/reflect", "回顾当前完整对话，找出值得长期消除的重复摩擦和认识偏差")),
    ("refine", ("/refine", "只读分析并重写下面的任务")),
    ("reframe", ("/reframe", "从当前真实代码、相关文件和原始描述出发")),
    ("sharpen", ("/sharpen", "在开始执行前，先把当前任务变深")),
)

ASSISTANT_ERROR_CATEGORIES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "rate_limit_quota",
        re.compile(
            r"(?:rate|usage)[\s_-]*limit|quota|too[\s_-]*many[\s_-]*requests|resource[\s_-]*exhausted|\b429\b",
            re.I,
        ),
    ),
    ("service_unavailable_503", re.compile(r"\b503\b|service.*unavailable", re.I)),
    ("context_overflow", re.compile(r"context.*(?:length|window|overflow|limit)|token.*limit", re.I)),
    (
        "network",
        re.compile(r"econnreset|etimedout|econnrefused|epipe|socket|fetch failed|timed?\s*out|network", re.I),
    ),
    ("aborted", re.compile(r"\babort(?:ed)?\b", re.I)),
)

VALID_RUN_STATUSES: frozenset[str] = frozenset(
    {"queued", "running", "cancelling", "completed", "failed", "cancelled"}
)
VALID_RUN_ROLES: frozenset[str] = frozenset({"investigation", "implementation", "review"})
VALID_REVIEW_KINDS: frozenset[str] = frozenset({"change", "decision"})

SKILL_TAG_RE = re.compile(r'<skill\s+name="([^"]+)"')
UNCLOSED_STRING_RE = re.compile(r"unexpected end of string|unterminated", re.I)
UUID_IN_FILENAME_RE = re.compile(
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?:\.jsonl)?$",
    re.I,
)


def parse_timestamp(value: Any) -> dt.datetime | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            seconds = value / 1000.0 if value > 1e12 else float(value)
            return dt.datetime.fromtimestamp(seconds, tz=dt.timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc)
    return None


def extract_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
        return "\n".join(parts)
    return ""


def normalize_tool_name(name: Any) -> str:
    if not isinstance(name, str) or not name:
        return "other_tool"
    if name in PUBLIC_TOOLS:
        return name
    if name.startswith("mcp__") or name.startswith("mcp_"):
        return "mcp"
    return "other_tool"


def classify_assistant_error(stop_reason: Any, error_message: Any) -> str:
    err = error_message if isinstance(error_message, str) else ""
    sr = stop_reason if isinstance(stop_reason, str) else ""
    if sr == "aborted" and not err:
        return "aborted"
    for category, pattern in ASSISTANT_ERROR_CATEGORIES:
        if pattern.search(err):
            return category
    if sr == "aborted":
        return "aborted"
    return "other"


def classify_skill_read_path(raw_path: str) -> tuple[str | None, str]:
    """返回 (tracked_skill_name_or_None, path_bucket)。仅表达读取路径位置，不推断意图。"""
    normalized = raw_path.replace("\\", "/")
    if not normalized.endswith("/SKILL.md"):
        return None, "ambiguous"
    parts = [p for p in normalized.split("/") if p]
    if len(parts) < 2:
        return None, "ambiguous"
    skill_name = parts[-2]
    if skill_name not in TRACKED_SKILLS:
        return None, "ambiguous"
    lowered = f"/{'/'.join(parts).lower()}"
    if "/.agents/skills/" in lowered or "/.runtime/" in lowered:
        return skill_name, "runtime_path_read"
    if "/custom-skills/" in lowered or "/vendors/" in lowered or "/pi/skills/" in lowered:
        return skill_name, "repo_source_read"
    return skill_name, "ambiguous"


def canonical_semantic_hash(entry: dict[str, Any]) -> str:
    """计算排除 fork 重写字段 parentId 后的语义载荷哈希，覆盖消息与非消息条目。"""
    payload = {k: v for k, v in entry.items() if k != "parentId"}
    # ensure_ascii=True 可安全序列化孤立 UTF-16 代理项（如 \ud800），避免 encode("utf-8") 崩溃。
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _safe_resolve(path: Path) -> Path | None:
    try:
        return path.resolve(strict=True)
    except (OSError, RuntimeError):
        return None


def file_physical_key(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
        return (st.st_dev, st.st_ino)
    except OSError:
        return None


def extract_uuid_hint(path_or_id: str) -> str | None:
    match = UUID_IN_FILENAME_RE.search(path_or_id.strip())
    return match.group(1).lower() if match else None


class _UnionFind:
    def __init__(self) -> None:
        self._parent: dict[str, str] = {}

    def find(self, key: str) -> str:
        root = self._parent.setdefault(key, key)
        while root != self._parent[root]:
            root = self._parent[root]
        curr = key
        while self._parent[curr] != root:
            nxt = self._parent[curr]
            self._parent[curr] = root
            curr = nxt
        return root

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            if ra < rb:
                self._parent[rb] = ra
            else:
                self._parent[ra] = rb


def _empty_scope_counters() -> dict[str, Any]:
    return {
        "scanned_files": 0,
        "active_files": 0,
        "unique_sessions": 0,
        "old_active_files": 0,
        "forked_files": 0,
        "duplicate_events": 0,
        "identity_conflicts": 0,
        "weak_identity_events": 0,
        "parse_errors": 0,
        "tool_calls_total": 0,
        "tool_results_total": 0,
        "tool_errors_total": 0,
        "missing_tool_results": 0,
        "tool_calls_by_tool": collections.Counter(),
        "tool_results_by_tool": collections.Counter(),
        "tool_errors_by_tool": collections.Counter(),
        "codemode": {
            "calls": 0,
            "results": 0,
            "errors": 0,
            "syntax_errors": 0,
            "unclosed_string_errors": 0,
            "missing_results": 0,
            "next_tool_outcome": collections.Counter(),
        },
        "assistant_errors_total": 0,
        "assistant_errors_by_category": collections.Counter(),
        "assistant_errors_by_retry_evidence": collections.Counter(),
        "skills": {
            name: {
                "explicit": 0,
                "runtime_path_read": 0,
                "repo_source_read": 0,
                "ambiguous": 0,
            }
            for name in TRACKED_SKILLS
        },
        "commands": {name: 0 for name, _ in TRACKED_COMMAND_SIGNATURES},
        "review_work": {
            "total_calls": 0,
            "unique_sessions": set(),
            "by_kind": collections.Counter(),
            "by_week": collections.Counter(),
        },
    }


def _serialize_scope(scope: dict[str, Any]) -> dict[str, Any]:
    return {
        "scanned_files": scope["scanned_files"],
        "active_files": scope["active_files"],
        "unique_sessions": scope["unique_sessions"],
        "old_active_files": scope["old_active_files"],
        "forked_files": scope["forked_files"],
        "duplicate_events": scope["duplicate_events"],
        "identity_conflicts": scope["identity_conflicts"],
        "weak_identity_events": scope["weak_identity_events"],
        "parse_errors": scope["parse_errors"],
        "tools": {
            "calls_total": scope["tool_calls_total"],
            "results_total": scope["tool_results_total"],
            "errors_total": scope["tool_errors_total"],
            "missing_results": scope["missing_tool_results"],
            "calls_by_tool": dict(sorted(scope["tool_calls_by_tool"].items())),
            "results_by_tool": dict(sorted(scope["tool_results_by_tool"].items())),
            "errors_by_tool": dict(sorted(scope["tool_errors_by_tool"].items())),
        },
        "codemode": {
            "calls": scope["codemode"]["calls"],
            "results": scope["codemode"]["results"],
            "errors": scope["codemode"]["errors"],
            "syntax_errors": scope["codemode"]["syntax_errors"],
            "unclosed_string_errors": scope["codemode"]["unclosed_string_errors"],
            "missing_results": scope["codemode"]["missing_results"],
            "next_tool_outcome": {
                "success": scope["codemode"]["next_tool_outcome"]["success"],
                "error": scope["codemode"]["next_tool_outcome"]["error"],
                "missing": scope["codemode"]["next_tool_outcome"]["missing"],
            },
        },
        "assistant_errors": {
            "total": scope["assistant_errors_total"],
            "by_category": dict(sorted(scope["assistant_errors_by_category"].items())),
            "by_retry_evidence": {
                "confirmed": scope["assistant_errors_by_retry_evidence"]["confirmed"],
                "inferred": scope["assistant_errors_by_retry_evidence"]["inferred"],
                "not_observed": scope["assistant_errors_by_retry_evidence"]["not_observed"],
            },
        },
        "skills": scope["skills"],
        "commands": scope["commands"],
        "review_work": {
            "total_calls": scope["review_work"]["total_calls"],
            "unique_sessions": len(scope["review_work"]["unique_sessions"]),
            "by_kind": dict(sorted(scope["review_work"]["by_kind"].items())),
            "by_week": dict(sorted(scope["review_work"]["by_week"].items())),
        },
    }


def _combine_scopes(main: dict[str, Any], sub: dict[str, Any]) -> dict[str, Any]:
    combined = _empty_scope_counters()
    scalar_keys = (
        "scanned_files",
        "active_files",
        "unique_sessions",
        "old_active_files",
        "forked_files",
        "duplicate_events",
        "identity_conflicts",
        "weak_identity_events",
        "parse_errors",
        "tool_calls_total",
        "tool_results_total",
        "tool_errors_total",
        "missing_tool_results",
        "assistant_errors_total",
    )
    for key in scalar_keys:
        combined[key] = main[key] + sub[key]
    for ckey in (
        "tool_calls_by_tool",
        "tool_results_by_tool",
        "tool_errors_by_tool",
        "assistant_errors_by_category",
        "assistant_errors_by_retry_evidence",
    ):
        combined[ckey] = main[ckey] + sub[ckey]
    for cm_key in ("calls", "results", "errors", "syntax_errors", "unclosed_string_errors", "missing_results"):
        combined["codemode"][cm_key] = main["codemode"][cm_key] + sub["codemode"][cm_key]
    combined["codemode"]["next_tool_outcome"] = (
        main["codemode"]["next_tool_outcome"] + sub["codemode"]["next_tool_outcome"]
    )
    for skill in TRACKED_SKILLS:
        for bucket in ("explicit", "runtime_path_read", "repo_source_read", "ambiguous"):
            combined["skills"][skill][bucket] = main["skills"][skill][bucket] + sub["skills"][skill][bucket]
    for cmd, _ in TRACKED_COMMAND_SIGNATURES:
        combined["commands"][cmd] = main["commands"][cmd] + sub["commands"][cmd]
    combined["review_work"]["total_calls"] = main["review_work"]["total_calls"] + sub["review_work"]["total_calls"]
    combined["review_work"]["unique_sessions"] = (
        main["review_work"]["unique_sessions"] | sub["review_work"]["unique_sessions"]
    )
    combined["review_work"]["by_kind"] = main["review_work"]["by_kind"] + sub["review_work"]["by_kind"]
    combined["review_work"]["by_week"] = main["review_work"]["by_week"] + sub["review_work"]["by_week"]
    return combined


def _is_failed_assistant_entry(entry: dict[str, Any]) -> bool:
    if entry.get("type") != "message":
        return False
    msg = entry.get("message")
    if not isinstance(msg, dict) or msg.get("role") != "assistant":
        return False
    return msg.get("stopReason") in ("error", "aborted") or bool(msg.get("errorMessage"))


def _classify_retry_evidence(
    index: int,
    rows: list[dict[str, Any]],
    by_id: dict[str, dict[str, Any]],
) -> str:
    """沿完整分支父链区分 confirmed / inferred / not_observed。

    - 确认显式 auto_retry_start 优先于推断证据；
    - 仅当 null context_edit 指向的失败 assistant 位于连续父链上（期间无 user/custom_message 介入）时才标 inferred。
    """
    entry = rows[index]
    parent_id = entry.get("parentId")
    steps = 0
    seen_ids: set[str] = set()
    cur_id = parent_id
    saw_confirmed = False
    omitted_null_targets: set[str] = set()
    omitted_failed_assistant_targets: set[str] = set()
    reached_omitted_failed = False

    while isinstance(cur_id, str) and cur_id and cur_id not in seen_ids and steps < 16:
        seen_ids.add(cur_id)
        steps += 1
        node = by_id.get(cur_id)
        if node is None:
            break
        ntype = node.get("type")
        if ntype == "auto_retry_start" or (ntype == "custom" and node.get("customType") == "auto_retry_start"):
            saw_confirmed = True
            cur_id = node.get("parentId")
            continue
        if ntype == "context_edit":
            if node.get("replacement") is None:
                target_id = node.get("targetId")
                if isinstance(target_id, str) and target_id:
                    omitted_null_targets.add(target_id)
                    target = by_id.get(target_id)
                    if target is not None and _is_failed_assistant_entry(target):
                        omitted_failed_assistant_targets.add(target_id)
            cur_id = node.get("parentId")
            continue
        if ntype == "custom_message":
            break
        if ntype == "message":
            role = (node.get("message") or {}).get("role")
            if role == "assistant":
                if cur_id in omitted_failed_assistant_targets:
                    reached_omitted_failed = True
                break
            if role == "toolResult" and cur_id in omitted_null_targets:
                cur_id = node.get("parentId")
                continue
            if role in ("user", "custom", "toolResult"):
                break
        cur_id = node.get("parentId")

    if saw_confirmed:
        return "confirmed"
    if reached_omitted_failed:
        return "inferred"

    # 兼容无 parentId 链接的精简日志：只在前一条显式为 auto_retry_start 或指向前一失败 assistant 的 null context_edit 时生效。
    if not parent_id and index > 0:
        prev = rows[index - 1]
        if prev.get("type") == "auto_retry_start":
            return "confirmed"
        if prev.get("type") == "context_edit" and prev.get("replacement") is None:
            target = by_id.get(str(prev.get("targetId", "")))
            if target is not None and _is_failed_assistant_entry(target):
                return "inferred"
    return "not_observed"


def _collect_subagent_states(
    subagents_dir: Path,
    since: dt.datetime,
    until: dt.datetime,
) -> tuple[dict[str, Any], list[Path], int, int]:
    """扫描 state.json：按 runId 去重统计运行状态，并收集有效 sessionFile 引用。"""
    summary = {
        "total_runs": 0,
        "resumed_runs": 0,
        "shared_session_file_runs": 0,
        "by_status": collections.Counter(),
        "by_role": collections.Counter(),
        "stop_confirmed": {"true": 0, "false": 0, "unknown": 0},
    }
    referenced_sessions: list[Path] = []
    corrupt_states = 0
    missing_session_files = 0
    if not subagents_dir.exists():
        return summary, referenced_sessions, corrupt_states, missing_session_files

    seen_run_ids: set[str] = set()
    session_ref_counts: collections.Counter[str] = collections.Counter()
    in_window_session_refs: list[str] = []

    for state_path in sorted(subagents_dir.rglob("state.json")):
        try:
            raw = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            corrupt_states += 1
            continue
        if not isinstance(raw, dict):
            corrupt_states += 1
            continue
        spec = raw.get("spec") if isinstance(raw.get("spec"), dict) else {}
        run_id = raw.get("runId") or spec.get("runId")
        if (not isinstance(run_id, str) or not run_id.strip()) and UUID_IN_FILENAME_RE.fullmatch(state_path.parent.name):
            run_id = state_path.parent.name
        if raw.get("version") != 1 or not isinstance(run_id, str) or not run_id.strip():
            corrupt_states += 1
            continue
        if run_id in seen_run_ids:
            continue
        seen_run_ids.add(run_id)

        session_file = raw.get("sessionFile") or spec.get("sessionFile")
        norm_session_key: str | None = None
        if isinstance(session_file, str) and session_file.strip():
            sf_path = Path(session_file)
            try:
                if sf_path.is_file() and sf_path.suffix == ".jsonl":
                    resolved_sf = _safe_resolve(sf_path)
                    if resolved_sf is not None:
                        referenced_sessions.append(resolved_sf)
                        norm_session_key = str(resolved_sf)
                        session_ref_counts[norm_session_key] += 1
                    else:
                        missing_session_files += 1
                else:
                    missing_session_files += 1
            except (OSError, RuntimeError):
                missing_session_files += 1

        run_ts = (
            parse_timestamp(raw.get("finishedAt"))
            or parse_timestamp(raw.get("startedAt"))
            or parse_timestamp(raw.get("queuedAt"))
        )
        if run_ts is None or not (since <= run_ts < until):
            continue

        summary["total_runs"] += 1
        if raw.get("resumedFrom") or spec.get("resumedFrom"):
            summary["resumed_runs"] += 1
        if norm_session_key is not None:
            in_window_session_refs.append(norm_session_key)

        status = raw.get("status")
        status_label = status if isinstance(status, str) and status in VALID_RUN_STATUSES else "other"
        summary["by_status"][status_label] += 1

        role = raw.get("role") if raw.get("role") is not None else spec.get("role")
        if role is None or role == "":
            role_label = "none"
        elif isinstance(role, str) and role in VALID_RUN_ROLES:
            role_label = role
        else:
            role_label = "unknown"
        summary["by_role"][role_label] += 1

        sc = raw.get("stopConfirmed")
        if sc is True:
            summary["stop_confirmed"]["true"] += 1
        elif sc is False:
            summary["stop_confirmed"]["false"] += 1
        else:
            summary["stop_confirmed"]["unknown"] += 1

    summary["shared_session_file_runs"] = sum(
        1 for key in in_window_session_refs if session_ref_counts[key] > 1
    )
    return summary, referenced_sessions, corrupt_states, missing_session_files


def _load_jsonl_records(
    files: list[Path],
    seen_physical_files: set[tuple[int, int]],
    scope: dict[str, Any],
) -> list[dict[str, Any]]:
    loaded: list[dict[str, Any]] = []
    for path in files:
        phys = file_physical_key(path)
        resolved_path = _safe_resolve(path) if phys is not None else None
        if phys is None or resolved_path is None:
            # 坏符号链接、符号链接环或不可访问文件不崩溃、不泄露路径，计入 parse_errors。
            scope["scanned_files"] += 1
            scope["parse_errors"] += 1
            continue
        if phys in seen_physical_files:
            continue
        seen_physical_files.add(phys)
        scope["scanned_files"] += 1
        rows: list[dict[str, Any]] = []
        try:
            with resolved_path.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        obj = json.loads(stripped)
                    except json.JSONDecodeError:
                        scope["parse_errors"] += 1
                        continue
                    if not isinstance(obj, dict):
                        scope["parse_errors"] += 1
                        continue
                    rows.append(obj)
        except OSError:
            scope["parse_errors"] += 1
            continue
        header = next((r for r in rows if r.get("type") == "session"), {})
        if header.get("parentSession"):
            scope["forked_files"] += 1
        loaded.append(
            {
                "path": resolved_path,
                "header": header,
                "rows": rows,
            }
        )
    return loaded


def _build_lineages(loaded: list[dict[str, Any]]) -> dict[str, str]:
    """根据 session header 的 parentSession 构建 fork 谱系根，防止跨独立会话误去重。"""
    uf = _UnionFind()
    by_path: dict[str, str] = {}
    by_basename: dict[str, str] = {}
    by_session_id: dict[str, str] = {}
    by_uuid_hint: dict[str, str] = {}
    by_parent_token: dict[str, str] = {}

    for rec in loaded:
        key = str(rec["path"])
        uf.find(key)
        by_path[key] = key
        by_basename.setdefault(rec["path"].name, key)
        sid = rec["header"].get("id")
        if isinstance(sid, str) and sid:
            by_session_id.setdefault(sid.lower(), key)
        hint = extract_uuid_hint(rec["path"].name)
        if hint:
            by_uuid_hint.setdefault(hint, key)

    for rec in loaded:
        key = str(rec["path"])
        parent_raw = rec["header"].get("parentSession")
        if not isinstance(parent_raw, str) or not parent_raw.strip():
            continue
        parent_str = parent_raw.strip()
        matched: str | None = None
        if parent_str in by_path:
            matched = by_path[parent_str]
        elif Path(parent_str).name in by_basename:
            matched = by_basename[Path(parent_str).name]
        elif parent_str.lower() in by_session_id:
            matched = by_session_id[parent_str.lower()]
        else:
            phint = extract_uuid_hint(parent_str)
            if phint and phint in by_uuid_hint:
                matched = by_uuid_hint[phint]
            elif phint and phint in by_session_id:
                matched = by_session_id[phint]

        if matched is not None:
            uf.union(key, matched)
        else:
            # 父文件已不在目录中时，让共享同一 parentSession 的兄弟 fork 仍归入同一谱系。
            prev_sibling = by_parent_token.get(parent_str)
            if prev_sibling is not None:
                uf.union(key, prev_sibling)
            else:
                by_parent_token[parent_str] = key

    return {str(rec["path"]): uf.find(str(rec["path"])) for rec in loaded}


def _process_scope(
    loaded: list[dict[str, Any]],
    since: dt.datetime,
    until: dt.datetime,
    scope: dict[str, Any],
) -> None:
    lineages = _build_lineages(loaded)
    seen_identities: dict[tuple[str, str, str, str], str] = {}
    seen_weak_identities: set[tuple[str, str, str, str]] = set()
    active_session_ids: set[str] = set()

    for rec in loaded:
        rows: list[dict[str, Any]] = rec["rows"]
        header: dict[str, Any] = rec["header"]
        lineage_root = lineages[str(rec["path"])]
        session_key = str(header.get("id") or rec["path"])
        header_ts = parse_timestamp(header.get("timestamp"))

        by_id: dict[str, dict[str, Any]] = {}
        call_index: dict[str, tuple[str, dict[str, Any]]] = {}
        result_by_call_id: dict[str, dict[str, Any]] = {}
        for row in rows:
            rid = row.get("id")
            if isinstance(rid, str) and rid:
                by_id[rid] = row
            if row.get("type") == "message":
                msg = row.get("message")
                if not isinstance(msg, dict):
                    continue
                role = msg.get("role")
                if role == "assistant" and isinstance(msg.get("content"), list):
                    for part in msg["content"]:
                        if isinstance(part, dict) and part.get("type") == "toolCall":
                            cid = part.get("id")
                            if isinstance(cid, str) and cid:
                                args = part.get("arguments")
                                call_index[cid] = (
                                    str(part.get("name", "")),
                                    args if isinstance(args, dict) else {},
                                )
                elif role == "toolResult":
                    cid = msg.get("toolCallId")
                    if isinstance(cid, str) and cid:
                        result_by_call_id[cid] = msg

        file_has_recent = False
        window_call_ids: dict[str, str] = {}
        window_result_ids: set[str] = set()

        for idx, row in enumerate(rows):
            rtype = str(row.get("type", ""))
            msg = row.get("message") if isinstance(row.get("message"), dict) else {}
            ts = parse_timestamp(row.get("timestamp")) or parse_timestamp(msg.get("timestamp"))
            if ts is None or not (since <= ts < until):
                continue

            ts_str = str(row.get("timestamp") or msg.get("timestamp") or "")
            sem_hash = canonical_semantic_hash(row)
            entry_id = row.get("id")
            if isinstance(entry_id, str) and entry_id:
                ident = (lineage_root, entry_id, rtype, ts_str)
                prev_hash = seen_identities.get(ident)
                if prev_hash is not None:
                    if prev_hash == sem_hash:
                        scope["duplicate_events"] += 1
                    else:
                        scope["identity_conflicts"] += 1
                    continue
                seen_identities[ident] = sem_hash
            else:
                scope["weak_identity_events"] += 1
                weak_ident = (lineage_root, rtype, ts_str, sem_hash)
                if weak_ident in seen_weak_identities:
                    scope["duplicate_events"] += 1
                    continue
                seen_weak_identities.add(weak_ident)

            file_has_recent = True
            active_session_ids.add(session_key)

            # 只把原始 message 条目计为实际执行；context_edit / custom 等不计为工具调用。
            if rtype != "message":
                continue
            role = msg.get("role")
            content = msg.get("content")

            if role == "assistant":
                if _is_failed_assistant_entry(row):
                    scope["assistant_errors_total"] += 1
                    cat = classify_assistant_error(msg.get("stopReason"), msg.get("errorMessage"))
                    scope["assistant_errors_by_category"][cat] += 1
                    retry_ev = _classify_retry_evidence(idx, rows, by_id)
                    scope["assistant_errors_by_retry_evidence"][retry_ev] += 1

                if isinstance(content, list):
                    for part in content:
                        if not isinstance(part, dict) or part.get("type") != "toolCall":
                            continue
                        raw_name = str(part.get("name", ""))
                        norm_name = normalize_tool_name(raw_name)
                        scope["tool_calls_total"] += 1
                        scope["tool_calls_by_tool"][norm_name] += 1
                        cid = part.get("id")
                        if isinstance(cid, str) and cid:
                            window_call_ids[cid] = raw_name
                        args = part.get("arguments") if isinstance(part.get("arguments"), dict) else {}

                        if raw_name == "codemode":
                            scope["codemode"]["calls"] += 1
                        elif raw_name == "review_work":
                            scope["review_work"]["total_calls"] += 1
                            scope["review_work"]["unique_sessions"].add(session_key)
                            kind = args.get("kind", "change")
                            kind_label = kind if isinstance(kind, str) and kind in VALID_REVIEW_KINDS else "other"
                            scope["review_work"]["by_kind"][kind_label] += 1
                            iso_year, iso_week, _ = ts.isocalendar()
                            scope["review_work"]["by_week"][f"{iso_year}-W{iso_week:02d}"] += 1
                        elif raw_name == "read":
                            raw_path = args.get("path")
                            if isinstance(raw_path, str):
                                skill_name, bucket = classify_skill_read_path(raw_path)
                                if skill_name is not None:
                                    scope["skills"][skill_name][bucket] += 1

            elif role == "user":
                txt = extract_text(content)
                stripped = txt.lstrip()
                for cmd_name, sigs in TRACKED_COMMAND_SIGNATURES:
                    if any(stripped.startswith(sig) for sig in sigs):
                        scope["commands"][cmd_name] += 1
                for skill_name in set(SKILL_TAG_RE.findall(txt)):
                    if skill_name in scope["skills"]:
                        scope["skills"][skill_name]["explicit"] += 1

            elif role == "toolResult":
                cid = msg.get("toolCallId")
                if isinstance(cid, str) and cid:
                    window_result_ids.add(cid)
                raw_name = str(msg.get("toolName") or (call_index.get(str(cid), ("", {}))[0]))
                norm_name = normalize_tool_name(raw_name)
                is_err = bool(msg.get("isError"))
                scope["tool_results_total"] += 1
                scope["tool_results_by_tool"][norm_name] += 1
                if is_err:
                    scope["tool_errors_total"] += 1
                    scope["tool_errors_by_tool"][norm_name] += 1

                if raw_name == "codemode":
                    scope["codemode"]["results"] += 1
                    if is_err:
                        scope["codemode"]["errors"] += 1
                        err_txt = extract_text(content)
                        if "SyntaxError" in err_txt:
                            scope["codemode"]["syntax_errors"] += 1
                            if UNCLOSED_STRING_RE.search(err_txt):
                                scope["codemode"]["unclosed_string_errors"] += 1
                            outcome = _next_tool_outcome(idx, rows, result_by_call_id)
                            scope["codemode"]["next_tool_outcome"][outcome] += 1

        # 统计窗口内有调用但同文件缺结果的 toolCall。
        for cid, raw_name in window_call_ids.items():
            if cid not in window_result_ids and cid not in result_by_call_id:
                scope["missing_tool_results"] += 1
                if raw_name == "codemode":
                    scope["codemode"]["missing_results"] += 1

        if file_has_recent:
            scope["active_files"] += 1
            if header_ts is not None and header_ts < since:
                scope["old_active_files"] += 1

    scope["unique_sessions"] = len(active_session_ids)


def _next_tool_outcome(
    err_idx: int,
    rows: list[dict[str, Any]],
    result_by_call_id: dict[str, dict[str, Any]],
) -> str:
    """检查同会话中紧随 codemode 语法错误后的首个 assistant 工具调用结果（不声称等价于任务意图恢复）。"""
    for j in range(err_idx + 1, len(rows)):
        row = rows[j]
        if row.get("type") != "message":
            continue
        msg = row.get("message")
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role == "user":
            return "missing"
        if role == "assistant" and isinstance(msg.get("content"), list):
            for part in msg["content"]:
                if isinstance(part, dict) and part.get("type") == "toolCall":
                    cid = part.get("id")
                    res = result_by_call_id.get(str(cid)) if isinstance(cid, str) else None
                    if res is None:
                        return "missing"
                    return "error" if res.get("isError") else "success"
    return "missing"


def audit_sessions(
    sessions_dir: Path,
    subagents_dir: Path | None,
    since: dt.datetime,
    until: dt.datetime,
) -> dict[str, Any]:
    main_scope = _empty_scope_counters()
    sub_scope = _empty_scope_counters()
    seen_physical_files: set[tuple[int, int]] = set()

    main_files = sorted(sessions_dir.rglob("*.jsonl")) if sessions_dir.exists() else []
    main_loaded = _load_jsonl_records(main_files, seen_physical_files, main_scope)
    _process_scope(main_loaded, since, until, main_scope)

    corrupt_states = 0
    missing_session_files = 0
    sub_runs_summary = {
        "total_runs": 0,
        "resumed_runs": 0,
        "shared_session_file_runs": 0,
        "by_status": collections.Counter(),
        "by_role": collections.Counter(),
        "stop_confirmed": {"true": 0, "false": 0, "unknown": 0},
    }

    if subagents_dir is not None and subagents_dir.exists():
        sub_runs_summary, state_refs, corrupt_states, missing_session_files = _collect_subagent_states(
            subagents_dir, since, until
        )
        discovered_sub = sorted(subagents_dir.rglob("*.jsonl"))
        sub_candidates = discovered_sub + state_refs
        sub_loaded = _load_jsonl_records(sub_candidates, seen_physical_files, sub_scope)
        _process_scope(sub_loaded, since, until, sub_scope)

    combined_scope = _combine_scopes(main_scope, sub_scope)

    return {
        "schema_version": SCHEMA_VERSION,
        "tool": {
            "name": "pi/audit-sessions.py",
            "version": SCRIPT_VERSION,
        },
        "window": {
            "since_utc": since.isoformat().replace("+00:00", "Z"),
            "until_utc": until.isoformat().replace("+00:00", "Z"),
            "interval": "[since, until)",
            "days": round((until - since).total_seconds() / 86400.0, 4),
        },
        "definitions": {
            "tool_calls": "raw top-level assistant toolCall blocks; context_edit replacements are excluded",
            "skill_reads": "classified by read path only (not intent); codemode-internal reads are not observable",
            "codemode_next_tool_outcome": "result of the first following assistant toolCall in the same file; does not assert full task recovery",
            "retry_evidence": "confirmed (auto_retry_start), inferred (branch null context_edit targeting prior failed assistant), or not_observed",
            "milestones": {
                "p07_commands_30d_review_after": "2026-12-31",
                "p07_verify_setup_30d_review_after": "2027-01-06",
                "review_work_tightened_commit": "03a1538",
                "review_work_tightened_date": "2026-12-09",
            },
        },
        "data_quality": {
            "corrupt_states": corrupt_states,
            "missing_session_files": missing_session_files,
            "codemode_internal_calls_observable": False,
        },
        "main": _serialize_scope(main_scope),
        "subagents": _serialize_scope(sub_scope),
        "combined": _serialize_scope(combined_scope),
        "subagent_runs": {
            "total_runs": sub_runs_summary["total_runs"],
            "resumed_runs": sub_runs_summary["resumed_runs"],
            "shared_session_file_runs": sub_runs_summary["shared_session_file_runs"],
            "by_status": dict(sorted(sub_runs_summary["by_status"].items())),
            "by_role": dict(sorted(sub_runs_summary["by_role"].items())),
            "stop_confirmed": sub_runs_summary["stop_confirmed"],
        },
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only Pi session audit tool emitting strictly redacted JSON metrics."
    )
    parser.add_argument(
        "--sessions-dir",
        type=Path,
        default=Path.home() / ".pi/agent/sessions",
        help="Main Pi sessions directory (default: ~/.pi/agent/sessions)",
    )
    parser.add_argument(
        "--subagents-dir",
        type=Path,
        default=Path.home() / ".pi/agent/tmux-subagents",
        help="Subagent runs directory (default: ~/.pi/agent/tmux-subagents)",
    )
    parser.add_argument(
        "--no-subagents",
        action="store_true",
        help="Skip scanning tmux-subagents directory",
    )
    parser.add_argument(
        "--days",
        type=float,
        default=30.0,
        help="Window size in days when --since is not provided (default: 30)",
    )
    parser.add_argument(
        "--since",
        type=str,
        default=None,
        help="Inclusive UTC start timestamp (ISO8601)",
    )
    parser.add_argument(
        "--until",
        type=str,
        default=None,
        help="Exclusive UTC end timestamp (ISO8601, default: now UTC)",
    )
    parser.add_argument(
        "--output",
        type=str,
        default="-",
        help="Output JSON path or '-' for stdout (default: '-')",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    until = parse_timestamp(args.until) if args.until else dt.datetime.now(tz=dt.timezone.utc)
    if until is None:
        sys.stderr.write("Error: invalid --until timestamp (expected ISO8601).\n")
        return 2

    if args.since is not None:
        since = parse_timestamp(args.since)
        if since is None:
            sys.stderr.write("Error: invalid --since timestamp (expected ISO8601).\n")
            return 2
    else:
        if args.days <= 0:
            sys.stderr.write("Error: --days must be positive.\n")
            return 2
        since = until - dt.timedelta(days=args.days)

    if since >= until:
        sys.stderr.write("Error: --since must be strictly earlier than --until.\n")
        return 2

    sub_dir = None if args.no_subagents else args.subagents_dir
    try:
        report = audit_sessions(args.sessions_dir, sub_dir, since, until)
        serialized = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
        if args.output == "-":
            sys.stdout.write(serialized)
        else:
            Path(args.output).write_text(serialized, encoding="utf-8")
    except OSError:
        sys.stderr.write("Error: failed to read input or write audit output.\n")
        return 1
    except Exception:
        sys.stderr.write("Error: audit failed unexpectedly.\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
