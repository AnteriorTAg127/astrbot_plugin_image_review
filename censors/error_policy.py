"""Fail-closed policy for censor parse/service errors."""

from __future__ import annotations

from enum import Enum

from ..database import RiskLevel

# Structured sentinel returned by censor implementations on service/parse failures.
# It is an in-process object, never derived from model text, so prompt injection
# cannot forge a censor error (or a real hit) by including marker strings.
CENSOR_ERROR = object()


class CensorErrorPolicy(str, Enum):
    """How to treat images whose censor result could not be parsed."""

    REVIEW = "review"
    BLOCK = "block"

    def to_risk_level(self) -> RiskLevel:
        """Return the risk level used for unparseable censor results."""
        return RiskLevel.Review if self == CensorErrorPolicy.REVIEW else RiskLevel.Block


def resolve_error_policy(config: dict) -> CensorErrorPolicy:
    """Resolve the configured fail-closed policy, defaulting to Review.

    Args:
        config: Plugin or censor configuration dictionary.

    Returns:
        Configured CensorErrorPolicy; invalid values fall back to Review.
    """
    raw = config.get("censor_error_policy")
    if raw is None:
        # Top-level config wins; nested censor configs inherit from it.
        raw = config.get("vlai", {}).get("censor_error_policy")
    if raw is None:
        raw = config.get("gif_enhanced", {}).get("censor_error_policy")
    if raw is None:
        raw = CensorErrorPolicy.REVIEW.value
    try:
        return CensorErrorPolicy(str(raw))
    except ValueError:
        return CensorErrorPolicy.REVIEW
