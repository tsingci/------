"""Optional, pluggable AI review for *low-confidence* figure locations.

This module is deliberately inert by default:

* It never imports a web client, never opens a socket and never reads an API
  key.  ``review()`` returns ``manual_review_required`` unless a provider has
  been *explicitly* registered or configured by the caller.
* The hook accepts only what the local extractor already has: the **already
  cropped image** (a path or raw bytes) and the **candidate boxes** plus a small
  context dict.  It does not receive the whole PDF and does not upload anything.
* A provider is any callable ``fn(cropped_image, candidates, context) -> dict``.
  It may be registered in-process with :func:`register_provider`, or named by
  the environment variable ``FIGURE_AI_FALLBACK_PROVIDER`` as
  ``"package.module:function"``.  Merely setting that variable is not enough:
  :func:`is_enabled` also requires ``FIGURE_AI_FALLBACK_ENABLED=1``.

Return shape (always a dict, never raises for a missing/broken provider)::

    {
      "status": "unavailable" | "ok" | "error",
      "confirmation": "ai_suggested_verified" | "manual_review_required",
      "selected_candidate": int | None,
      "suggested_box": [x0, y0, x1, y1] | None,
      "panels": [{"letter": "A", "box": [x0, y0, x1, y1]}] | None,
      "reason": str,
      "provider": str | None,
    }

For figure-location review the caller validates the selected candidate against
the page and neighbouring candidates. For panel splitting, the caller validates
the complete set of returned boxes against the figure and detected labels.
"""

from __future__ import annotations

import importlib
import os
from typing import Any, Callable, Dict, List, Optional

ENABLED_ENV = "FIGURE_AI_FALLBACK_ENABLED"
PROVIDER_ENV = "FIGURE_AI_FALLBACK_PROVIDER"

#: In-process registry.  Kept empty on purpose: nothing is auto-discovered.
_PROVIDERS: Dict[str, Callable[..., Dict[str, Any]]] = {}


def register_provider(name: str, fn: Callable[..., Dict[str, Any]]) -> None:
    """Register an in-process review callable (test seams / local plugins)."""
    _PROVIDERS[name] = fn


def unregister_all() -> None:
    """Drop every registered provider (used by tests)."""
    _PROVIDERS.clear()


def is_enabled() -> bool:
    """True only when both the opt-in switch and a provider are present."""
    if os.environ.get(ENABLED_ENV, "").strip() not in ("1", "true", "yes", "on"):
        return False
    return bool(os.environ.get(PROVIDER_ENV, "").strip() or _PROVIDERS)


def _resolve_provider():
    """Return a callable provider, or ``None`` when none is configured."""
    spec = os.environ.get(PROVIDER_ENV, "").strip()
    if spec:
        module_name, _, attr = spec.partition(":")
        if not module_name or not attr:
            return None
        try:
            module = importlib.import_module(module_name)
            fn = getattr(module, attr, None)
        except Exception:
            return None
        return fn if callable(fn) else None
    if _PROVIDERS:
        # deterministic: the first explicitly registered provider
        return next(iter(_PROVIDERS.values()))
    return None


def _unavailable(reason: str) -> Dict[str, Any]:
    return {
        "status": "unavailable",
        "confirmation": "manual_review_required",
        "selected_candidate": None,
        "suggested_box": None,
        "reason": reason,
        "provider": None,
    }


def review(cropped_image: Any,
           candidates: List[Dict[str, Any]],
           context: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Ask the optional provider to pick / propose a box for a cropped figure.

    ``cropped_image`` is the *already cropped* local PNG path (or bytes) of the
    low-confidence figure; ``candidates`` is the manifest's candidate list with
    ``box`` / ``score`` / ``column`` / ``reasons``.  ``context`` carries the
    page number, caption and figure number only.  No network call is made here.
    """
    if not is_enabled():
        return _unavailable(
            "AI 复核默认关闭（未设置 %s=1 或 %s），该条目保留待人工复核。"
            % (ENABLED_ENV, PROVIDER_ENV))
    provider = _resolve_provider()
    if provider is None:
        return _unavailable(
            "AI 复核已开启但没有可用的 provider（%s 指向的模块或函数不可加载），"
            "该条目保留待人工复核。" % PROVIDER_ENV)
    try:
        result = provider(cropped_image, list(candidates or []), dict(context or {}))
    except Exception as exc:  # a broken provider must never abort the extraction
        return {
            "status": "error",
            "confirmation": "manual_review_required",
            "selected_candidate": None,
            "suggested_box": None,
            "reason": "AI 复核调用失败（%s: %s），保留待人工复核。"
                      % (type(exc).__name__, exc),
            "provider": getattr(provider, "__name__", "provider"),
        }
    if not isinstance(result, dict):
        return {
            "status": "error",
            "confirmation": "manual_review_required",
            "selected_candidate": None,
            "suggested_box": None,
            "reason": "AI 复核返回格式错误（期望 dict），保留待人工复核。",
            "provider": getattr(provider, "__name__", "provider"),
        }
    return {
        "status": result.get("status") or "ok",
        "confirmation": result.get("confirmation") or "manual_review_required",
        "selected_candidate": result.get("selected_candidate"),
        "suggested_box": result.get("suggested_box"),
        "panels": result.get("panels"),
        "reason": result.get("reason") or "",
        "provider": result.get("provider") or getattr(provider, "__name__", "provider"),
    }
