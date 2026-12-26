from __future__ import annotations

import os

from .errors import ContractError


class OptionalLocalModelUnavailable(ContractError):
    """A missing optional runtime or weight, distinct from contract drift."""


def optional_local_models_disabled() -> bool:
    return os.environ.get("MVP_SKIP_OPTIONAL_LOCAL_MODELS", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def skipped_local_model(component: str, reason: str) -> dict[str, str]:
    return {"status": "skipped", "component": component, "reason": reason}
