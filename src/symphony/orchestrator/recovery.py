"""Bounded failure classification, fingerprinting, and shared-budget delegation policy.

Deterministic module (zero LLM calls). Keeps ordinary recoverable failures
moving while preventing runaway retries, recursive delegation, repeated identical
errors, and independent budget resets for child/specialist workers.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Literal

FailureCategory = Literal[
    "workspace_git",
    "dependency_install",
    "compilation",
    "test_failure",
    "runtime_error",
    "process_crash",
    "network_transient",
    "quota_exhausted",
    "permission_auth",
    "ambiguous_requirements",
]

RecoveryAction = Literal[
    "deterministic_recover",
    "agent_retry",
    "delegate_specialist",
    "escalate_human",
]

# Profile ceilings shared across the parent task and ALL specialist/recovery workers.
PROFILE_LIMITS: dict[str, tuple[int, float, int]] = {
    # profile -> (max_total_turns, max_wall_clock_seconds, max_additional_workers)
    "simple": (3, 180.0, 0),
    "standard": (5, 600.0, 1),
    "complex": (15, 1800.0, 2),
}

_CATEGORY_PATTERNS: list[tuple[FailureCategory, tuple[str, ...]]] = [
    (
        "quota_exhausted",
        (
            "usage limit",
            "usage_limit",
            "insufficient_quota",
            "quota exceeded",
            "quota",
            "out of credits",
            "credit balance",
            "billing",
            "weekly limit",
            "monthly limit",
            "session limit",
        ),
    ),
    (
        "permission_auth",
        (
            "not logged in",
            "unauthorized",
            "authentication",
            "invalid api key",
            "invalid token",
            "requires approval",
            "elevation required",
            "administrator",
            "global install",
            "push rejected",
            "permission denied",
        ),
    ),
    (
        "workspace_git",
        (
            "after_create",
            "_worktree_cleanup",
            "worktree",
            "workspace is missing",
            "merge conflict",
            "git add",
            "git commit",
            "git checkout",
            ".pytest_cache",
            "index.lock",
        ),
    ),
    (
        "dependency_install",
        (
            "npm err",
            "npm install",
            "pnpm",
            "yarn",
            "pip install",
            "uv sync",
            "modulenotfounderror",
            "cannot find module",
            "package not found",
            "could not find a version",
        ),
    ),
    (
        "compilation",
        (
            "syntaxerror",
            "compile error",
            "tsc ",
            "build failed",
            "vite build",
            "failed to compile",
            "typeerror:",
        ),
    ),
    (
        "test_failure",
        (
            "assertionerror",
            "pytest",
            "test failed",
            "tests failed",
            "failed tests",
        ),
    ),
    (
        "network_transient",
        (
            "429",
            "rate limit",
            "rate_limit",
            "too many requests",
            "temporarily overloaded",
            "service unavailable",
            "connection reset",
            "connection timed out",
            "network error",
            "econnreset",
            "etimedout",
        ),
    ),
    (
        "process_crash",
        (
            "segfault",
            "sigkill",
            "sigterm",
            "exit -15",
            "process exited unexpectedly",
            "brokenpipeerror",
            "turn_timeout",
        ),
    ),
    (
        "ambiguous_requirements",
        (
            "ambiguous",
            "unclear requirement",
            "product decision",
            "missing acceptance criteria",
            "needs clarification",
        ),
    ),
]

_SPECIALIST_FOR_CATEGORY: dict[FailureCategory, str] = {
    "workspace_git": "recovery_specialist",
    "dependency_install": "recovery_specialist",
    "compilation": "backend_specialist",
    "test_failure": "testing_specialist",
    "runtime_error": "recovery_specialist",
    "process_crash": "recovery_specialist",
}

_VOLATILE_RE = re.compile(
    r"(\d{4}-\d{2}-\d{2}T[\d:.]+Z?|"  # ISO timestamps
    r"\b[0-9a-f]{8,40}\b|"            # hex hashes / run IDs
    r"\bpid[=:\s]+\d+\b|"             # PIDs
    r"\b\d{4,}\b)",                   # long volatile numbers
    re.IGNORECASE,
)


def error_fingerprint(reason: str, error: str | None) -> str:
    """Return a stable short fingerprint for detecting repeated identical errors."""
    raw = f"{reason}: {error or ''}".strip().lower()
    normalized = " ".join(_VOLATILE_RE.sub("<n>", raw).split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def classify_failure(reason: str, error: str | None) -> FailureCategory:
    """Deterministically classify a failure string into one of 10 categories."""
    text = f"{reason}: {error or ''}".lower()
    # Special case: sandbox PermissionError on disposable cache dirs is a workspace error.
    if "access is denied" in text and (".pytest_cache" in text or "__pycache__" in text):
        return "workspace_git"
    for category, markers in _CATEGORY_PATTERNS:
        if any(marker in text for marker in markers):
            return category
    return "runtime_error"


@dataclass
class SharedTaskBudget:
    """Cumulative resource budget shared by parent task + all delegated workers."""

    parent_task_id: str
    profile: str = "standard"
    max_total_turns: int = 5
    max_wall_clock_seconds: float = 600.0
    max_additional_workers: int = 1
    turns_used: int = 0
    seconds_used: float = 0.0
    delegated_workers: list[str] = field(default_factory=list)
    seen_fingerprints: set[str] = field(default_factory=set)
    recovery_attempts: int = 0

    @classmethod
    def for_profile(cls, parent_task_id: str, profile: str = "standard") -> "SharedTaskBudget":
        key = (profile or "standard").strip().lower()
        turns, seconds, extra = PROFILE_LIMITS.get(key, PROFILE_LIMITS["standard"])
        return cls(
            parent_task_id=parent_task_id,
            profile=key if key in PROFILE_LIMITS else "standard",
            max_total_turns=turns,
            max_wall_clock_seconds=seconds,
            max_additional_workers=extra,
        )

    @property
    def remaining_turns(self) -> int:
        return max(0, self.max_total_turns - self.turns_used)

    @property
    def remaining_seconds(self) -> float:
        return max(0.0, self.max_wall_clock_seconds - self.seconds_used)

    @property
    def remaining_additional_workers(self) -> int:
        return max(0, self.max_additional_workers - len(self.delegated_workers))

    def record_consumption(self, *, turns: int = 0, seconds: float = 0.0) -> None:
        self.turns_used += max(0, turns)
        self.seconds_used += max(0.0, seconds)

    def can_delegate(self, *, depth: int) -> bool:
        # Prevent recursive delegation: only the root task (depth == 0) may delegate.
        if depth > 0:
            return False
        if self.remaining_additional_workers <= 0:
            return False
        if self.remaining_turns <= 0 or self.remaining_seconds <= 0.0:
            return False
        return True

    def register_delegate(self, worker_id: str, *, depth: int) -> bool:
        if not self.can_delegate(depth=depth):
            return False
        if worker_id in self.delegated_workers:
            return False
        self.delegated_workers.append(worker_id)
        return True

    def snapshot(self) -> dict[str, object]:
        return {
            "parent_task_id": self.parent_task_id,
            "profile": self.profile,
            "turns_used": self.turns_used,
            "max_total_turns": self.max_total_turns,
            "remaining_turns": self.remaining_turns,
            "seconds_used": round(self.seconds_used, 2),
            "max_wall_clock_seconds": self.max_wall_clock_seconds,
            "remaining_seconds": round(self.remaining_seconds, 2),
            "delegated_workers": list(self.delegated_workers),
            "max_additional_workers": self.max_additional_workers,
            "recovery_attempts": self.recovery_attempts,
        }


@dataclass(frozen=True)
class RecoveryDecision:
    action: RecoveryAction
    category: FailureCategory
    fingerprint: str
    reason: str
    specialist_role: str | None = None


def decide_recovery(
    reason: str,
    error: str | None,
    budget: SharedTaskBudget,
    *,
    depth: int = 0,
) -> RecoveryDecision:
    """Choose the next bounded recovery step without consuming any LLM tokens."""
    category = classify_failure(reason, error)
    fp = error_fingerprint(reason, error)

    # 1. Non-negotiable human escalations.
    if category == "quota_exhausted":
        return RecoveryDecision(
            action="escalate_human",
            category=category,
            fingerprint=fp,
            reason="Provider quota exhausted; paused for operator decision (no failover loop).",
        )
    if category == "permission_auth":
        return RecoveryDecision(
            action="escalate_human",
            category=category,
            fingerprint=fp,
            reason="Credentials, authentication, or elevated permission required.",
        )
    if category == "ambiguous_requirements":
        return RecoveryDecision(
            action="escalate_human",
            category=category,
            fingerprint=fp,
            reason="Task requires operator clarification before proceeding.",
        )

    # 2. Shared cumulative budget guard.
    if budget.remaining_turns <= 0 or budget.remaining_seconds <= 0.0:
        return RecoveryDecision(
            action="escalate_human",
            category=category,
            fingerprint=fp,
            reason="Shared task execution budget exhausted.",
        )

    # 3. Repeated identical failure detection.
    if fp in budget.seen_fingerprints:
        specialist = _SPECIALIST_FOR_CATEGORY.get(category)
        if specialist and budget.can_delegate(depth=depth):
            return RecoveryDecision(
                action="delegate_specialist",
                category=category,
                fingerprint=fp,
                specialist_role=specialist,
                reason=f"Repeated {category} failure ({fp}); delegating once to {specialist}.",
            )
        return RecoveryDecision(
            action="escalate_human",
            category=category,
            fingerprint=fp,
            reason=f"Repeated identical {category} failure ({fp}); stopping to prevent loop.",
        )

    budget.seen_fingerprints.add(fp)
    budget.recovery_attempts += 1

    # 4. Prefer inexpensive deterministic recovery first.
    if category in ("workspace_git", "network_transient", "process_crash"):
        return RecoveryDecision(
            action="deterministic_recover",
            category=category,
            fingerprint=fp,
            reason=f"Attempting bounded deterministic recovery for {category}.",
        )

    # 5. Ordinary engineering failures (deps, build, tests, runtime): let agent fix.
    return RecoveryDecision(
        action="agent_retry",
        category=category,
        fingerprint=fp,
        reason=f"Retrying within shared budget to diagnose and fix {category}.",
    )
