#!/usr/bin/env python3
"""OpenAI-compatible escalation router for the Nyx Hermes profile.

The router is intentionally dependency-free.  It sits in front of the local
llama.cpp server, annotates chat/completions requests with fast/deep reasoning
settings, and keeps lightweight per-task state inferred from the chat transcript.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


def env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


def env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)))
    except ValueError:
        return default


BACKEND_URL = os.environ.get("NYX_BACKEND_URL", "http://127.0.0.1:8081/v1").rstrip("/")
HOST = os.environ.get("NYX_ROUTER_HOST", "127.0.0.1")
PORT = env_int("NYX_ROUTER_PORT", 8091)
STATE_DIR = Path(os.environ.get("NYX_ROUTER_STATE", "/home/charles/.hermes/profiles/nyx/nyx_router_state"))
_STATE_LOCK = threading.Lock()
LOG_PATH = Path(os.environ.get("NYX_ROUTER_LOG", "/home/charles/.hermes/profiles/nyx/logs/nyx-router.log"))

FAST_MAX_LOOPS = env_int("NYX_FAST_MAX_LOOPS", 4)
FAST_MAX_FAILED_TOOL_CALLS = env_int("NYX_FAST_MAX_FAILED_TOOL_CALLS", 3)
THINKING_MAX_LOOPS = env_int("NYX_THINKING_MAX_LOOPS", 5)
THINKING_MAX_FAILED_TOOL_CALLS = env_int("NYX_THINKING_MAX_FAILED_TOOL_CALLS", 4)
REPEATED_ACTION_FAST_THRESHOLD = env_int("NYX_REPEATED_ACTION_FAST_THRESHOLD", 4)
REPEATED_DEEP_THRESHOLD = env_int("NYX_REPEATED_ACTION_DEEP_THRESHOLD", 5)
THINKING_MIN_PROGRESS_SCORE = env_float("NYX_THINKING_MIN_PROGRESS_SCORE", 0.20)
DEESCALATION_STABILITY_THRESHOLD = env_int("NYX_DEESCALATION_STABILITY_THRESHOLD", 5)
CONSECUTIVE_FAILURE_THRESHOLD = env_int("NYX_CONSECUTIVE_FAILURE_THRESHOLD", 3)

REASONING_BUDGET_FAST = env_int("NYX_REASONING_BUDGET_FAST", 0)
REASONING_BUDGET_DEEP = env_int("NYX_REASONING_BUDGET_DEEP", 4096)
MIN_DEEP_MAX_TOKENS = env_int("NYX_MIN_DEEP_MAX_TOKENS", 256)
USE_REASONING_BUDGET = env_bool("NYX_USE_REASONING_BUDGET", True)

CLOUD_FALLBACK_ENABLED = env_bool("NYX_CLOUD_FALLBACK_ENABLED", False)
CLOUD_REQUIRE_CONFIRMATION = env_bool("NYX_CLOUD_REQUIRE_CONFIRMATION", True)
CLOUD_MAX_CALLS_PER_TASK = env_int("NYX_CLOUD_MAX_CALLS_PER_TASK", 1)
CLOUD_SEND_FULL_CONTEXT = env_bool("NYX_CLOUD_SEND_FULL_CONTEXT", False)
CLOUD_SANITIZE = env_bool("NYX_CLOUD_SANITIZE", True)
REASONING_EXPOSURE = os.environ.get("NYX_REASONING_EXPOSURE", "native").strip().lower()

UNIFIED_PATTERNS: list[tuple[str, str, str]] = [
    # (pattern, severity, label)
    # severity: "think" = escalate to local_thinking, "cloud" = escalate to cloud

    # --- Explicit think/reason directives (require directive context) ---
    (r"\bthink\s+(hard|deeply|carefully|step\s*by\s*step)\b", "think", "explicit_think"),
    (r"\bthink\s+about\b", "think", "think_about"),
    (r"\breason\s+(through|carefully|step\s*by\s*step)\b", "think", "reason_through"),
    (r"\buse\s+(deep\s+)?reasoning\b", "think", "use_reasoning"),
    (r"\bdeep\s+(dive|think|reasoning|analysis|research)\b", "think", "deep_dive"),
    (r"\bbe\s+(thorough|careful|rigorous)\b", "think", "be_thorough"),
    (r"\bdouble[- ]check\b", "think", "double_check"),
    (r"\bsanity[- ]check\b", "think", "sanity_check"),
    (r"\bare you sure\b", "think", "are_you_sure"),
    (r"\bmake\s+sure\b", "think", "make_sure"),
    (r"\bwalk\s+(me\s+)?through\b", "think", "walk_through"),

    # --- Debugging/diagnosis (require directive context) ---
    (r"\bdebug\s+(this|the|that|it|the\s+code|the\s+issue|the\s+error)\b", "think", "debug_directive"),
    (r"\bdiagnos(e|is|tic)\s+(this|the|that|it|the\s+issue|the\s+problem)\b", "think", "diagnose_directive"),
    (r"\binvestigate\s+(this|the|that|it|the\s+issue|what|why|how)\b", "think", "investigate_directive"),
    (r"\bresearch\s+(this|the|that|how|why|the\s+best|the\s+right)\b", "think", "research_directive"),
    (r"\btraceback\b", "think", "traceback"),

    # --- Engineering / planning (bare verbs OK — inherently complex) ---
    (r"\bbenchmark\b", "think", "benchmark"),
    (r"\boptimi[sz]e\b", "think", "optimize"),
    (r"\barchitecture\b", "think", "architecture"),
    (r"\brefactor\b", "think", "refactor"),
    (r"\bimplement\b", "think", "implement"),

    # --- Analytical intent (bare verbs OK — inherently complex) ---
    (r"\bcompare\b", "think", "compare"),
    (r"\bcomparison\b", "think", "comparison"),
    (r"\bversus\b", "think", "versus"),
    (r"\bvs\.?\b", "think", "vs"),
    (r"\bfigure\s+out\b", "think", "figure_out"),
    (r"\bplan(?:ning)?\b", "think", "plan"),
    (r"\bdesign\b", "think", "design"),
    (r"\breview\b", "think", "review"),
    (r"\baudit\b", "think", "audit"),
    (r"\brecommend\b", "think", "recommend"),
    (r"\btroubleshoot\b", "think", "troubleshoot"),
    (r"\bsolve\b", "think", "solve"),
    (r"\bexplain\s+why\b", "think", "explain_why"),
    (r"\bdig\s+into\b", "think", "dig_into"),
    (r"\blook\s+into\b", "think", "look_into"),
    (r"\bwork\s+through\b", "think", "work_through"),
    (r"\bbreak\s+down\b", "think", "break_down"),
    (r"\bmake\s+sense\s+of\b", "think", "make_sense_of"),
    (r"\bweigh\b", "think", "weigh"),
    (r"\bwhich\b.*\b(better|best|should|would|recommended|preferred)\b", "think", "which_better"),
    (r"\bpros\s+and\s+cons\b", "think", "pros_and_cons"),
    (r"\btrade-?off\b", "think", "tradeoff"),

    # --- Natural language debugging (conversational phrasing) ---
    (r"\bwhat'?s?\s+(going\s+on|wrong|happening|up)\b", "think", "natural_debug"),
    (r"\bwhat\s+is\s+the\s+issue\b", "think", "natural_issue"),
    (r"\bwhat\s+is\s+the\s+problem\b", "think", "natural_problem"),
    (r"\bfigure\s+out\b", "think", "figure_out"),
    (r"\bwork\s+out\b", "think", "work_out"),
    (r"\bsort\s+(this\s+)?(out|up)\b", "think", "sort_out"),
    (r"\btrack\s+down\b", "think", "track_down"),
    (r"\bpinpoint\b", "think", "pinpoint"),
    (r"\bnarrow\s+down\b", "think", "narrow_down"),
    (r"\bfix\s+(this\s+)?(up|this\s+out)\b", "think", "fix_up"),
    (r"\buncover\b", "think", "uncover"),
    (r"\bfind\s+(the\s+)?(cause|reason|issue|source)\b", "think", "find_cause"),
    (r"\bfix\s+this\s+up\b", "think", "fix_this_up"),
    (r"\bfix\s+this\s+out\b", "think", "fix_this_out"),

    # --- Investigation and discovery ---
    (r"\btrack\s+the\s+problem\b", "think", "track_problem"),
    (r"\btrace\s+(the\s+)?(cause|issue|problem|issue)\b", "think", "trace_issue"),
    (r"\broot\s+cause\b", "think", "root_cause"),
    (r"\bwhat\s+caused\b", "think", "what_caused"),
    (r"\bwhy\s+is\s+(this|it)\s+(happening|going|breaking|failing|crashing|throwing)\b", "think", "why_happening"),
    (r"\bwhy\s+does\s+(this|it)\s+(work|fail|break|crash|error)\b", "think", "why_works_fails"),

    # --- Planning and scoping ---
    (r"\bscope\s+(out|this|this\s+out)\b", "think", "scope_out"),
    (r"\boutline\b", "think", "outline"),
    (r"\bmap\s+out\b", "think", "map_out"),
    (r"\bwalk\s+(me\s+)?through\b", "think", "walk_through"),
    (r"\bwork\s+through\b", "think", "work_through"),
    (r"\bbreak\s+this\s+down\b", "think", "break_down"),
    (r"\bbreak\s+it\s+down\b", "think", "break_it_down"),

    # --- Alternatives and comparisons ---
    (r"\balternatives?\s+to\b", "think", "alternatives_to"),
    (r"\bcompare\s+(with|to|against)\b", "think", "compare_with"),
    (r"\btrade[- ]off\b", "think", "tradeoff"),
    (r"\btrade\s+offs\b", "think", "trade_offs"),

    # --- Recovery and resolution ---
    (r"\bhow\s+do\s+(i|we)\s+fix\s+(this|it|the)\b", "think", "how_fix"),
    (r"\bhow\s+can\s+(i|we)\s+(fix|resolve|solve)\s+(this|it|the)\b", "think", "how_fix_resolve"),
    (r"\bwhat\s+should\s+i\s+(do|try|check|run)\s+(to|for)\s+(fix|resolve|solve|debug|investigate)\b", "think", "what_should_do"),
    (r"\bwhat\s+should\s+i\s+(try|do|check)\s+next\b", "think", "what_try_next"),
    (r"\bwhat\s+should\s+i\s+do\b", "think", "what_do"),

    # --- Why/how questions (require question context to avoid false positives) ---
    (r"\bwhy\b.*\bfail", "think", "why_fail"),
    (r"\bwhy\b.*\b(error|broken|wrong|crash|bug)\b", "think", "why_error"),
    (r"\bhow\b.*\b(should|would|can|could|do|does)\b.*\b(fix|solve|debug|implement|build|create|write|design)\b", "think", "how_to_complex"),
    (r"\bhow\b.*\bfix\b.*\bthis\b", "think", "how_fix_this"),
    (r"\bhow\b.*\bfix\b", "think", "how_fix"),
]

FAST_DIRECTIVE_PATTERNS = [
    r"\bquick\s+(answer|reply|response|check)\b",
    r"\bfast\s+(answer|reply|response|mode|pass)\b",
    r"\bbrief\s+(answer|reply|response|summary)\b",
    r"\bconcise\s+(answer|reply|response|summary)\b",
    r"\bsimple\s+(answer|reply|response)\b",
    r"\bjust\s+(answer|say|tell me)\b",
    r"\bno\s+(thinking|reasoning|deep\s+thinking|deep\s+reasoning)\b",
    r"\bdon'?t\s+(think|reason|overthink)\b",
    r"\bdo\s+not\s+(think|reason|overthink)\b",
    r"\bwithout\s+(thinking|reasoning|analysis)\b",
    r"\bno\s+deep\s+dive\b",
    r"\bskip\s+(the\s+)?(reasoning|analysis|deep\s+dive)\b",
]

STRIP_DIRECTIVE_PATTERNS = [
    re.compile(r"(?i)\bthink\s+(hard|deeply|carefully|step\s*by\s*step)\s*(and|about|through|:)?\s*"),
    re.compile(r"(?i)\breason\s+(through|carefully|step\s*by\s*step)\s*(and|about|:)?\s*"),
    re.compile(r"(?i)\buse\s+(deep\s+)?reasoning\s*(and|for|:)?\s*"),
    re.compile(r"(?i)\bdeep\s+(dive|think|reasoning|analysis|research)\s*(and|on|about|:)?\s*"),
    re.compile(r"(?i)\banaly[sz]e\s+(carefully|deeply|thoroughly)\s*(and|:)?\s*"),
    re.compile(r"(?i)\bbe\s+(thorough|careful|rigorous)\s*(and|:)?\s*"),
    re.compile(r"(?i)\bquick\s+(answer|reply|response|check)\s*:\s*"),
    re.compile(r"(?i)\bfast\s+(answer|reply|response|mode|pass)\s*:\s*"),
    re.compile(r"(?i)\bbrief\s+(answer|reply|response|summary)\s*:\s*"),
    re.compile(r"(?i)\bconcise\s+(answer|reply|response|summary)\s*:\s*"),
    re.compile(r"(?i)\bsimple\s+(answer|reply|response)\s*:\s*"),
    re.compile(r"(?i)\bjust\s+(answer|say|tell me)\s*:\s*"),
    re.compile(r"(?i)\bno\s+(thinking|reasoning|deep\s+thinking|deep\s+reasoning)\s*,?\s*"),
    re.compile(r"(?i)\bdon'?t\s+(think|reason|overthink)\s*,?\s*"),
    re.compile(r"(?i)\bdo\s+not\s+(think|reason|overthink)\s*,?\s*"),
    re.compile(r"(?i)\bwithout\s+(thinking|reasoning|analysis)\s*,?\s*"),
    re.compile(r"(?i)\bno\s+deep\s+dive\s*,?\s*"),
    re.compile(r"(?i)\bskip\s+(the\s+)?(reasoning|analysis|deep\s+dive)\s*,?\s*"),
]


# Weighted bare-verb patterns: (pattern, base_score, label)
# base_score: 0.0 = ignore, 0.7+ = direct think trigger, 0.4-0.6 = contribute to complex task
# Context modifiers applied at call site
CONTEXT_AWARE_PATTERNS: list[tuple[str, float, str]] = [
    # High-confidence bare verbs — almost always complex
    (r"\brefactor\b", 0.9, "refactor"),
    (r"\boptimi[sz]e\b", 0.85, "optimize"),
    (r"\bbenchmark\b", 0.85, "benchmark"),
    (r"\barchitecture\b", 0.85, "architecture"),

    # Medium-confidence — context-dependent
    (r"\bimplement\b", 0.55, "implement"),
    (r"\binstall\b", 0.45, "install"),
    (r"\bconfigure\b", 0.45, "configure"),
    (r"\bsql\b", 0.35, "sql"),
    (r"\banaly[sz]e\b", 0.65, "analyze"),
    (r"\bevaluate\b", 0.65, "evaluate"),
    (r"\bassess\b", 0.6, "assess"),
]

FAILURE_PATTERNS = [
    r"\bcommand\s+failed\b",
    r"\bexit\s+code\s*[1-9]",
    r"\bpermission\s+denied\b",
    r"\bnot\s+found\b.*\b(file|directory|command|path)\b",
    r"\bno\s+such\s+(file|directory)\b",
    r"\btraceback\b",
    r"\bexception\b.*\b(raised|occurred|thrown)\b",
    r"\bfatal\b",
    r"\bcritical\s+error\b",
    r"\bsegfault\b",
    r"\bout\s+of\s+(memory|space)\b",
    r"\bconnection\s+(refused|reset|timed?\s*out)\b",
    r"\btimeout\b.*\b(expired|exceeded|waiting)\b",
]

SECRET_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9_\-]{20,}"),
    re.compile(r"ghp_[A-Za-z0-9_]{20,}"),
    re.compile(r"-----BEGIN [A-Z ]+ PRIVATE KEY-----.*?-----END [A-Z ]+ PRIVATE KEY-----", re.S),
    re.compile(r"(?i)(password|passwd|pwd|token|api[_-]?key|secret)\s*[:=]\s*['\"]?[^'\"\s]+"),
    re.compile(r"\b\d{8,11}\b"),
    re.compile(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b"),
]


@dataclass
class RouterState:
  session_id: str
  current_tier: str = "local_fast"
  loop_count: int = 0
  failed_tool_calls: int = 0
  consecutive_failures: int = 0
  repeated_action_count: int = 0
  last_progress_score: float = 1.0
  cloud_calls: int = 0
  escalations: list[dict[str, Any]] = field(default_factory=list)
  updated_at: float = field(default_factory=time.time)
  consecutive_simple_count: int = 0
  last_escalation_tier: str = ""


def log(event: dict[str, Any]) -> None:
    event = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **event}
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOG_PATH.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, sort_keys=True) + "\n")


def _state_file_for(session_id: str) -> Path:
    return STATE_DIR / f"{session_id}.json"


def load_state(session_id: str) -> RouterState | None:
    path = _state_file_for(session_id)
    try:
        return RouterState(**json.loads(path.read_text(encoding="utf-8")))
    except Exception:
        return None


def save_state(state: RouterState) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    path = _state_file_for(state.session_id)
    tmp = path.with_suffix(".tmp.json")
    tmp.write_text(json.dumps(asdict(state), indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def _migrate_old_state() -> None:
    old_path = STATE_DIR.with_suffix(".json")
    if not old_path.exists():
        return
    try:
        raw = json.loads(old_path.read_text(encoding="utf-8"))
    except Exception:
        return
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    for key, value in raw.items():
        try:
            state = RouterState(**value)
            save_state(state)
        except TypeError:
            continue
    old_path.rename(old_path.with_suffix(".json.bak"))


def message_text(message: dict[str, Any]) -> str:
    content = message.get("content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                parts.append(str(item.get("text") or item.get("content") or ""))
            else:
                parts.append(str(item))
        return "\n".join(parts)
    return str(content)


def latest_user_text(messages: list[dict[str, Any]]) -> str:
    for msg in reversed(messages):
        if msg.get("role") == "user":
            return message_text(msg)
    return ""


def session_id_for(body: dict[str, Any], headers: dict[str, str]) -> str:
    for key in ("x-hermes-session-id", "x-session-id", "x-request-id"):
        if headers.get(key):
            return headers[key]
    if isinstance(body.get("metadata"), dict):
        for key in ("session_id", "conversation_id", "task_id"):
            if body["metadata"].get(key):
                return str(body["metadata"][key])
    messages = body.get("messages") or []
    seed = ""
    for msg in messages:
        if msg.get("role") in {"system", "user"}:
            seed += msg.get("role", "") + ":" + message_text(msg)[:1200] + "\n"
        if msg.get("role") == "user":
            break
    return hashlib.sha256(seed.encode("utf-8", errors="ignore")).hexdigest()[:24]


def normalize_command(value: str) -> str:
    value = re.sub(r"\s+", " ", value.strip())
    value = re.sub(r"/tmp/[^\s]+", "/tmp/<tmp>", value)
    value = re.sub(r"\b\d{4,}\b", "<num>", value)
    return value[:2000]


def action_fingerprint(tool_name: str, args: Any) -> str:
    if not isinstance(args, str):
        args = json.dumps(args, sort_keys=True, default=str)
    normalized = {"tool": tool_name, "command": normalize_command(args)}
    return hashlib.sha256(json.dumps(normalized, sort_keys=True).encode()).hexdigest()


def collect_action_fingerprints(messages: list[dict[str, Any]]) -> list[str]:
    fps: list[str] = []
    for msg in messages:
        if msg.get("role") != "assistant":
            continue
        for call in msg.get("tool_calls") or []:
            fn = call.get("function") or {}
            fps.append(action_fingerprint(str(fn.get("name", "")), fn.get("arguments", "")))
    return fps


def repeated_action_count(fps: list[str]) -> int:
    if not fps:
        return 0
    last = fps[-1]
    count = 0
    for fp in reversed(fps):
        if fp != last:
            break
        count += 1
    return count


def failed_tool_calls(messages: list[dict[str, Any]]) -> int:
    count = 0
    for msg in messages:
        if msg.get("role") != "tool":
            continue
        text = message_text(msg).lower()
        if any(re.search(pattern, text) for pattern in FAILURE_PATTERNS):
            count += 1
    return count


def consecutive_failures(messages: list[dict[str, Any]]) -> int:
    """Count the trailing streak of consecutive failed tool calls."""
    streak = 0
    for msg in reversed(messages):
        if msg.get("role") != "tool":
            continue
        text = message_text(msg).lower()
        if any(re.search(pattern, text) for pattern in FAILURE_PATTERNS):
            streak += 1
        else:
            break
    return streak


def assistant_loops(messages: list[dict[str, Any]]) -> int:
    return sum(1 for msg in messages if msg.get("role") == "assistant")


def is_complex_task(text: str) -> bool:
    """Check if the text contains complex task indicators.
    
    Uses weighted scoring for bare-verb patterns to reduce false positives.
    Returns True if any high-confidence pattern (score >= 0.7) matches,
    or if the text contains any UNIFIED_PATTERNS match (existing behavior).
    """
    lowered = text.lower()
    
    # Check weighted bare-verb patterns
    for pattern, base_score, _ in CONTEXT_AWARE_PATTERNS:
        if re.search(pattern, lowered):
            score = apply_context_modifiers(base_score, lowered, pattern)
            if score >= 0.7:
                return True
            # Scores 0.4-0.6 are borderline — fall through to UNIFIED_PATTERNS check
            # which may still match via a higher-confidence path
    
    # Check existing unified patterns (these are all high-confidence)
    return any(re.search(pattern, lowered) for pattern, _, _ in UNIFIED_PATTERNS)


def apply_context_modifiers(base_score: float, text: str, pattern: str) -> float:
    """Adjust base keyword score based on sentence context.
    
    Modifiers:
    - Past tense verbs: -0.3 (e.g., "installed" is not a request)
    - Verb used as object/noun: -0.3 (e.g., "the sql file")
    - Imperative/command mood: +0.15 (e.g., "install the package")
    - Near a directive word: +0.1 (e.g., "install and configure")
    - Casual/conversational: -0.2 (e.g., "I installed it last week")
    """
    score = base_score
    
    # Past tense indicators
    if re.search(r"\b(installed|installed|configured|configured|implemented|implemented|analyzed|analyzed|evaluated|evaluated|assessed|assessed|benchmarked|benchmarked|refactored|refactored|designed|designed|planned|planned)" + r"\b", text):
        score -= 0.3
    
    # Verb used as object/noun (pattern appears near "the", "a", "of", "with")
    if re.search(r"\b(the|a|of|with|about|in|on)\s+[^\s]+\s+" + re.escape(pattern.lstrip("\\b")).replace("\\b", "") + r"\b", text):
        score -= 0.3
    elif re.search(r"\b" + re.escape(pattern.lstrip("\\b")).replace("\\b", "") + r"\s+(file|path|directory|folder|setting|settings|command|command|option|options|config)", text):
        score -= 0.3
    
    # Imperative mood — pattern appears as the first significant word
    words = text.split()
    pat_word = pattern.lstrip("\\b").rstrip("\\b")
    for i, word in enumerate(words):
        if re.search(pattern, word.lower()):
            if i < 3:
                # Don't boost if preceded by article ("the install path")
                if i > 0 and words[i-1].lower() in {"the", "a", "an"}:
                    pass  # no boost for noun phrases
                else:
                    score += 0.15
            break
    
    # Near a directive word
    if re.search(r"\b(install|configure|implement|analyze|fix|debug|refactor|optimize|benchmark)\b", text):
        score += 0.1
    
    # Casual conversational indicators
    if re.search(r"\b(i|me|we)\s+(installed|installed|configured|configured|implemented|implemented|analyzed|analyzed|benchmarked|benchmarked)\b", text):
        score -= 0.2
    
    return max(0.0, min(1.0, score))


def keyword_directive(text: str) -> str | None:
    lowered = text.lower()
    # "No thinking" should beat "think" if the user says both in one sentence.
    if any(re.search(pattern, lowered) for pattern in FAST_DIRECTIVE_PATTERNS):
        return "local_fast"
    for pattern, severity, _ in UNIFIED_PATTERNS:
        if re.search(pattern, lowered):
            if severity == "cloud":
                return "cloud"
            return "local_thinking"
    return None


def slash_controls(text: str) -> set[str]:
    controls = set()
    for token in re.findall(r"(?m)(?:^|\s)/(fast|deep|cloud|localonly|nocloud|reset)\b", text.lower()):
        controls.add(token)
    return controls


def strip_slash_controls(text: str) -> str:
    text = re.sub(r"(?m)(?:^|\s)/(?:fast|deep|cloud|localonly|nocloud|reset)\b", " ", text)
    for pattern in STRIP_DIRECTIVE_PATTERNS:
        text = pattern.sub(" ", text)
    return re.sub(r"[ \t]{2,}", " ", text).strip()


def consume_router_commands(body: dict[str, Any]) -> None:
    for msg in body.get("messages") or []:
        if msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            msg["content"] = strip_slash_controls(content)
        elif isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and isinstance(item.get("text"), str):
                    item["text"] = strip_slash_controls(item["text"])


def estimate_progress_score(failed: int, repeated: int) -> float:
    score = 1.0
    if failed:
        score -= min(0.5, failed * 0.10)
    if repeated > 1:
        score -= min(0.45, (repeated - 1) * 0.12)
    return max(0.0, round(score, 2))


def maybe_escalate(state: RouterState, body: dict[str, Any]) -> dict[str, Any]:
    messages = body.get("messages") or []
    user_text = latest_user_text(messages)
    controls = slash_controls(user_text)

    if "reset" in controls:
        state.current_tier = "local_fast"
        state.loop_count = 0
        state.failed_tool_calls = 0
        state.repeated_action_count = 0
        state.consecutive_failures = 0
        state.last_progress_score = 1.0
        state.escalations.clear()
        state_saved = True

    fps = collect_action_fingerprints(messages)
    state.loop_count = assistant_loops(messages)
    state.failed_tool_calls = failed_tool_calls(messages)
    state.consecutive_failures = consecutive_failures(messages)
    state.repeated_action_count = repeated_action_count(fps)
    state.last_progress_score = estimate_progress_score(state.failed_tool_calls, state.repeated_action_count)

    complex_task = is_complex_task(user_text)
    previous = state.current_tier
    effective_tier = state.current_tier
    reason = "default"
    sticky_change = False
    state_saved = False
    cloud_allowed = CLOUD_FALLBACK_ENABLED and "localonly" not in controls and "nocloud" not in controls

    # --- De-escalation: if task stabilizes at higher tier, revert after N consecutive simple requests ---
    # Only consider de-escalation when no explicit directive was given.
    # (If the user sends /deep or /fast, that should take priority.)
    user_directive_given = "fast" in controls or "deep" in controls or "cloud" in controls
    directive_from_keyword = (
        keyword_directive(user_text) in {"local_fast", "local_thinking", "cloud"}
    )
    has_directive = user_directive_given or directive_from_keyword

    is_task_simple = (
        not complex_task
        and state.loop_count < FAST_MAX_LOOPS
        and state.failed_tool_calls == 0
        and state.repeated_action_count < REPEATED_ACTION_FAST_THRESHOLD
        and state.last_progress_score >= THINKING_MIN_PROGRESS_SCORE
    )
    if not has_directive and state.current_tier != "local_fast" and is_task_simple:
        state.consecutive_simple_count += 1
    elif has_directive:
        # User explicit directive resets the de-escalation counter
        state.consecutive_simple_count = 0
    else:
        state.consecutive_simple_count = 0

    # --- De-escalation: after directives are processed, check if we can go back down ---
    if (
        not has_directive
        and state.current_tier != "local_fast"
        and state.consecutive_simple_count >= DEESCALATION_STABILITY_THRESHOLD
    ):
        prev = state.current_tier
        if state.current_tier == "cloud":
            state.current_tier = "local_thinking"
        elif state.current_tier == "local_thinking":
            state.current_tier = "local_fast"
        if state.current_tier != prev:
            effective_tier = state.current_tier
            reason = f"de-escalated after {state.consecutive_simple_count} simple requests"
            sticky_change = True
            state.consecutive_simple_count = 0

    if "fast" in controls:
        state.current_tier = "local_fast"
        effective_tier = state.current_tier
        reason = "/fast override"
        sticky_change = state.current_tier != previous
    elif "deep" in controls:
        state.current_tier = "local_thinking"
        effective_tier = state.current_tier
        reason = "/deep override"
        sticky_change = state.current_tier != previous
    elif "cloud" in controls:
        state.current_tier = "cloud" if cloud_allowed else "local_thinking"
        effective_tier = state.current_tier
        reason = "/cloud override" if cloud_allowed else "/cloud requested but cloud disabled/localonly"
        sticky_change = state.current_tier != previous
    elif (directive := keyword_directive(user_text)) == "local_fast":
        effective_tier = "local_fast"
        reason = "fast keyword directive"
    elif directive == "local_thinking":
        effective_tier = "local_thinking"
        reason = "thinking keyword directive"
    elif state.current_tier == "local_fast":
        if complex_task:
            effective_tier = "local_thinking"
            reason = "complex task detected"
        elif state.loop_count >= FAST_MAX_LOOPS:
            state.current_tier = "local_thinking"
            effective_tier = state.current_tier
            reason = f"loop_count >= {FAST_MAX_LOOPS}"
            sticky_change = state.current_tier != previous
        elif state.failed_tool_calls >= FAST_MAX_FAILED_TOOL_CALLS:
            state.current_tier = "local_thinking"
            effective_tier = state.current_tier
            reason = f"failed_tool_calls >= {FAST_MAX_FAILED_TOOL_CALLS}"
            sticky_change = state.current_tier != previous
        elif state.repeated_action_count >= REPEATED_ACTION_FAST_THRESHOLD:
            state.current_tier = "local_thinking"
            effective_tier = state.current_tier
            reason = f"repeated_action_count >= {REPEATED_ACTION_FAST_THRESHOLD}"
            sticky_change = state.current_tier != previous
        elif state.consecutive_failures >= CONSECUTIVE_FAILURE_THRESHOLD:
            state.current_tier = "local_thinking"
            effective_tier = state.current_tier
            reason = f"consecutive_failures >= {CONSECUTIVE_FAILURE_THRESHOLD}"
            sticky_change = state.current_tier != previous
    elif state.current_tier == "local_thinking":
        if state.loop_count >= THINKING_MAX_LOOPS:
            state.current_tier = "cloud" if cloud_allowed else "local_thinking"
            effective_tier = state.current_tier
            reason = f"thinking loop_count >= {THINKING_MAX_LOOPS}"
            sticky_change = state.current_tier != previous
        elif state.failed_tool_calls >= THINKING_MAX_FAILED_TOOL_CALLS:
            state.current_tier = "cloud" if cloud_allowed else "local_thinking"
            effective_tier = state.current_tier
            reason = f"thinking failed_tool_calls >= {THINKING_MAX_FAILED_TOOL_CALLS}"
            sticky_change = state.current_tier != previous
        elif state.repeated_action_count >= REPEATED_DEEP_THRESHOLD:
            state.current_tier = "cloud" if cloud_allowed else "local_thinking"
            effective_tier = state.current_tier
            reason = f"thinking repeated_action_count >= {REPEATED_DEEP_THRESHOLD}"
            sticky_change = state.current_tier != previous
        elif state.last_progress_score < THINKING_MIN_PROGRESS_SCORE:
            state.current_tier = "cloud" if cloud_allowed else "local_thinking"
            effective_tier = state.current_tier
            reason = f"progress_score < {THINKING_MIN_PROGRESS_SCORE}"
            sticky_change = state.current_tier != previous

    if sticky_change:
        state.escalations.append(
            {
                "from": previous,
                "to": state.current_tier,
                "reason": reason,
                "ts": time.time(),
            }
        )
        state_saved = True
    state.updated_at = time.time()
    return {
        "tier": effective_tier,
        "state_tier": state.current_tier,
        "reason": reason,
        "cloud_allowed": cloud_allowed,
        "sanitized": CLOUD_SANITIZE,
        "loop_count": state.loop_count,
        "failed_tool_calls": state.failed_tool_calls,
        "repeated_action_count": state.repeated_action_count,
        "progress_score": state.last_progress_score,
        "consecutive_simple_count": state.consecutive_simple_count,
        "deescalation_threshold": DEESCALATION_STABILITY_THRESHOLD,
        "state_saved": state_saved,
    }


def sanitize(text: str) -> str:
    if not CLOUD_SANITIZE:
        return text
    for pattern in SECRET_PATTERNS:
        text = pattern.sub("[REDACTED]", text)
    return text


def build_cloud_handoff(body: dict[str, Any], decision: dict[str, Any]) -> str:
    messages = body.get("messages") or []
    user_goal = latest_user_text(messages)
    attempts = []
    failures = []
    for msg in messages[-20:]:
        role = msg.get("role", "")
        text = message_text(msg)
        if role == "assistant" and msg.get("tool_calls"):
            attempts.append(json.dumps(msg.get("tool_calls"), default=str)[:2000])
        if role == "tool" and any(re.search(p, text.lower()) for p in FAILURE_PATTERNS):
            failures.append(text[:2000])
    context = "\n\n".join(f"{m.get('role')}: {message_text(m)[:1500]}" for m in messages[-10:])
    if not CLOUD_SEND_FULL_CONTEXT:
        context = context[:5000]
    packet = f"""You are the fallback model for a local Hermes-agent run.

The local model is stuck. Your job is not to restart from scratch.
Use the task summary, attempted actions, errors, and current state to propose the next best action or final answer.

Original user goal:
{user_goal}

Current tier:
{decision.get('tier')}

Attempts so far:
{chr(10).join('- ' + x for x in attempts) or '- none captured'}

Observed failures:
{chr(10).join('- ' + x for x in failures) or '- none captured'}

Relevant context:
{context}

Constraints:
- Prefer local/self-hosted solutions when possible.
- Do not ask for information already present.
- Provide a concrete next action.
- If the issue is impossible with the available information, say exactly what is missing.
"""
    return sanitize(packet)


def apply_tier(body: dict[str, Any], decision: dict[str, Any], state: RouterState) -> dict[str, Any]:
    tier = decision["tier"]
    body = json.loads(json.dumps(body))
    consume_router_commands(body)
    if tier == "cloud":
        if not CLOUD_FALLBACK_ENABLED or CLOUD_REQUIRE_CONFIRMATION or state.cloud_calls >= CLOUD_MAX_CALLS_PER_TASK:
            tier = "local_thinking"
            decision["tier"] = tier
            decision["reason"] += "; cloud requires confirmation or is unavailable"
            handoff = build_cloud_handoff(body, decision)
            guidance = (
                "Nyx escalation router: local thinking tier active. Cloud fallback was indicated, "
                "but it is disabled, unavailable, or requires confirmation. Use this sanitized "
                "handoff summary internally to recover locally:\n\n" + handoff
            )
            body.setdefault("messages", []).insert(1, {"role": "system", "content": guidance})
        else:
            # Cloud provider will be wired once credentials/model endpoint are supplied.
            tier = "local_thinking"
            decision["tier"] = tier
            decision["reason"] += "; cloud client not configured yet"

    thinking = tier == "local_thinking"
    budget = REASONING_BUDGET_DEEP if thinking else REASONING_BUDGET_FAST

    prev_kwargs = body.get("chat_template_kwargs") if isinstance(body.get("chat_template_kwargs"), dict) else {}
    body["chat_template_kwargs"] = {**prev_kwargs, "enable_thinking": thinking}
    body["reasoning"] = "on" if thinking else "off"
    if USE_REASONING_BUDGET:
        body["reasoning_budget"] = budget
    if thinking and MIN_DEEP_MAX_TOKENS > 0:
        for token_key in ("max_tokens", "max_completion_tokens"):
            if token_key in body and isinstance(body[token_key], int) and body[token_key] < MIN_DEEP_MAX_TOKENS:
                body[token_key] = MIN_DEEP_MAX_TOKENS
    body.setdefault("metadata", {})
    if isinstance(body["metadata"], dict):
        body["metadata"]["nyx_router"] = decision
    return body


def expose_reasoning_nonstream(payload: bytes) -> bytes:
    if REASONING_EXPOSURE not in {"content_tags", "think_tags", "openwebui"}:
        return payload
    try:
        data = json.loads(payload)
    except Exception:
        return payload
    for choice in data.get("choices") or []:
        msg = choice.get("message")
        if not isinstance(msg, dict):
            continue
        reasoning = msg.get("reasoning_content")
        if not reasoning:
            continue
        content = msg.get("content") or ""
        if "<think>" not in content:
            msg["content"] = f"<think>\n{reasoning}\n</think>\n\n{content}".rstrip()
    return json.dumps(data).encode("utf-8")


def expose_reasoning_stream(payload: bytes) -> bytes:
    if REASONING_EXPOSURE not in {"content_tags", "think_tags", "openwebui"}:
        return payload

    reasoning_open: dict[int, bool] = {}
    out_lines: list[bytes] = []

    for raw_line in payload.splitlines(keepends=True):
        line = raw_line.rstrip(b"\r\n")
        newline = raw_line[len(line):]
        if not line.startswith(b"data: "):
            out_lines.append(raw_line)
            continue
        data_part = line[6:].strip()
        if data_part == b"[DONE]":
            out_lines.append(raw_line)
            continue
        try:
            event = json.loads(data_part)
        except Exception:
            out_lines.append(raw_line)
            continue

        for idx, choice in enumerate(event.get("choices") or []):
            delta = choice.get("delta")
            if not isinstance(delta, dict):
                continue
            reasoning = delta.pop("reasoning_content", None)
            if reasoning:
                prefix = "<think>\n" if not reasoning_open.get(idx) else ""
                reasoning_open[idx] = True
                delta["content"] = prefix + reasoning
            elif delta.get("content") and reasoning_open.get(idx):
                delta["content"] = "\n</think>\n\n" + delta["content"]
                reasoning_open[idx] = False
            elif choice.get("finish_reason") and reasoning_open.get(idx):
                delta["content"] = "\n</think>\n"
                reasoning_open[idx] = False

        out_lines.append(b"data: " + json.dumps(event).encode("utf-8") + newline)
    return b"".join(out_lines)


def expose_reasoning(payload: bytes, content_type: str) -> bytes:
    if "text/event-stream" in content_type.lower():
        return expose_reasoning_stream(payload)
    return expose_reasoning_nonstream(payload)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        if self.path == "/health":
            self.send_json({"ok": True, "backend": BACKEND_URL})
            return
        self.proxy()

    def do_POST(self) -> None:
        self.proxy()

    def log_message(self, format: str, *args: Any) -> None:
        log({"level": "access", "client": self.client_address[0], "message": format % args})

    def send_json(self, data: Any, status: int = 200) -> None:
        raw = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def proxy(self) -> None:
        length = int(self.headers.get("content-length") or 0)
        raw_body = self.rfile.read(length) if length else b""
        target = BACKEND_URL + self.path.removeprefix("/v1")
        method = self.command
        out_body = raw_body
        decision = None
        session_id = None

        if method == "POST" and self.path.rstrip("/") == "/v1/chat/completions" and raw_body:
            try:
                body = json.loads(raw_body)
                headers = {k.lower(): v for k, v in self.headers.items()}
                session_id = session_id_for(body, headers)
                with _STATE_LOCK:
                    state = load_state(session_id)
                    was_loaded = state is not None
                    if state is None:
                        state = RouterState(session_id=session_id)
                    decision = maybe_escalate(state, body)
                    body = apply_tier(body, decision, state)
                    if was_loaded or decision.get("state_saved"):
                        save_state(state)
                out_body = json.dumps(body).encode("utf-8")
                log({"level": "decision", "session_id": session_id, **decision})
            except Exception as exc:
                log({"level": "error", "error": f"router decision failed: {exc}"})

        headers = {
            key: value
            for key, value in self.headers.items()
            if key.lower() not in {"host", "content-length", "accept-encoding", "connection"}
        }
        if out_body:
            headers["content-length"] = str(len(out_body))
            headers.setdefault("content-type", "application/json")
        req = urllib.request.Request(target, data=out_body if method != "GET" else None, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=env_int("NYX_BACKEND_TIMEOUT", 1800)) as resp:
                payload = resp.read()
                content_type = resp.headers.get("content-type", "application/json")
                if method == "POST" and self.path.rstrip("/") == "/v1/chat/completions":
                    payload = expose_reasoning(payload, content_type)
                self.send_response(resp.status)
                for key, value in resp.headers.items():
                    if key.lower() in {"transfer-encoding", "connection", "content-encoding", "content-length"}:
                        continue
                    self.send_header(key, value)
                self.send_header("content-length", str(len(payload)))
                self.send_header("x-nyx-router", "1")
                if decision:
                    self.send_header("x-nyx-tier", decision["tier"])
                    self.send_header("x-nyx-reason", decision["reason"][:200])
                self.end_headers()
                self.wfile.write(payload)
        except urllib.error.HTTPError as exc:
            payload = exc.read()
            self.send_response(exc.code)
            self.send_header("content-type", exc.headers.get("content-type", "application/json"))
            self.send_header("content-length", str(len(payload)))
            self.send_header("x-nyx-router", "1")
            self.end_headers()
            self.wfile.write(payload)
        except Exception as exc:
            log({"level": "error", "error": str(exc), "target": target})
            self.send_json({"error": {"message": str(exc), "type": "nyx_router_error"}}, status=502)


def main() -> int:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    _migrate_old_state()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    log({"level": "info", "message": "nyx-router starting", "host": HOST, "port": PORT, "backend": BACKEND_URL})
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
