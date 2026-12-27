"""Fail-closed policy for censor parse/service errors."""

from __future__ import annotations

from enum import Enum

from ..database import RiskLevel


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


def is_censor_error_reason(reason: str) -> bool:
    """Whether a risk reason came from a censor/configuration error, not a real hit.

    Args:
        reason: Risk reason attached to a Review/Block result.

    Returns:
        True when the reason carries the fail-closed error-policy marker.
    """
    return "(censor error policy:" in reason
