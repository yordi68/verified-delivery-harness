"""Order lifecycle states and the legal transitions between them."""

from __future__ import annotations

ORDER_STATES = (
    "queued",
    "discovering",
    "building",
    "testing",
    "deploying",
    "live",
    "failed",
)

ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "queued": {"discovering", "failed"},
    "discovering": {"building", "failed"},
    "building": {"testing", "failed"},
    "testing": {"deploying", "failed"},
    "deploying": {"live", "failed"},
    "live": set(),
    "failed": set(),
}

# In-flight states that must be resumed after a process restart.
RESUMABLE_STATES = ("queued", "discovering", "building", "testing", "deploying")


class InvalidTransition(RuntimeError):
    pass


def ensure_transition(current: str, new: str) -> None:
    if new not in ALLOWED_TRANSITIONS.get(current, set()):
        raise InvalidTransition(f"illegal order transition: {current} -> {new}")
