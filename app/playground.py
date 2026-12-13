"""Validate draft rules and preview their actions without a rule engine."""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import secrets
from typing import Any, Optional
from uuid import uuid4

from pydantic import model_validator

from app.config import ActionConfig, RuleConditions
from app.rules import evaluate_conditions, parse_duration, parse_now
from app.state import StateStore


class PlaygroundConditions(RuleConditions):
    """The condition group of a draft, independent of live-rule settings."""

    model_config = {"extra": "forbid"}

    @model_validator(mode="after")
    def _validate_draft(self) -> PlaygroundConditions:
        for cond in [*self.numeric, *self.switch, *self.weather]:
            if not cond.entity.strip():
                raise ValueError("each condition needs an entity")
        for cond in [*self.numeric, *self.weather]:
            for value in (cond.above, cond.below):
                if value is not None and not math.isfinite(value):
                    raise ValueError("thresholds must be finite numbers")
            if cond.above is not None and cond.below is not None and cond.above >= cond.below:
                raise ValueError("the lower threshold must be less than the upper threshold")
        for cond in self.numeric:
            if cond.equals is not None and not math.isfinite(cond.equals):
                raise ValueError("numeric equality needs a finite number")
        if self.time is not None and self.time.every is not None:
            period = parse_duration(self.time.every)
            if not math.isfinite(period) or period <= 0:
                raise ValueError("time interval must be a positive, finite duration")
        return self


class PlaygroundAction(ActionConfig):
    """A switch command to preview, with no execution capability."""

    model_config = {"extra": "forbid"}

    @model_validator(mode="after")
    def _validate_preview(self) -> PlaygroundAction:
        if not self.entity.strip():
            raise ValueError("each action needs a target switch")
        if self.duration is not None:
            if not math.isfinite(self.duration):
                raise ValueError("action duration must be finite")
            if self.state != "on":
                raise ValueError("duration is only valid when state is 'on'")
        return self


class DraftVerification:
    """Bind a save request to the exact conditions and actions evaluated this session."""

    def __init__(self) -> None:
        self._key = secrets.token_bytes(32)

    def _signature(
        self, draft_id: str, conditions: PlaygroundConditions, actions: list[PlaygroundAction]
    ) -> str:
        payload = json.dumps(
            {
                "id": draft_id,
                "conditions": conditions.model_dump(mode="json"),
                "actions": [action.model_dump(mode="json") for action in actions],
            },
            sort_keys=True,
            allow_nan=False,
        ).encode()
        return hmac.new(self._key, payload, hashlib.sha256).hexdigest()

    def issue(self, conditions: PlaygroundConditions, actions: list[PlaygroundAction]) -> str:
        draft_id = uuid4().hex
        return f"{draft_id}.{self._signature(draft_id, conditions, actions)}"

    def verify(
        self, token: str, conditions: PlaygroundConditions, actions: list[PlaygroundAction]
    ) -> str:
        draft_id, _, signature = token.partition(".")
        if (
            len(draft_id) != 32
            or any(char not in "0123456789abcdef" for char in draft_id)
            or len(signature) != 64
            or any(char not in "0123456789abcdef" for char in signature)
            or not hmac.compare_digest(signature, self._signature(draft_id, conditions, actions))
        ):
            raise ValueError("Evaluate this draft again before saving it as an automation.")
        return f"automation_{draft_id}"


def evaluate_draft(
    conditions: PlaygroundConditions,
    store: StateStore,
    overrides: Optional[dict[str, Any]] = None,
    now: Optional[str] = None,
    actions: Optional[list[PlaygroundAction]] = None,
) -> dict[str, Any]:
    """Read current state and return a verdict; never schedule or execute actions."""
    simulated_now = parse_now(now) if now else None
    results, holds = evaluate_conditions(
        conditions,
        store,
        overrides=overrides,
        now=simulated_now,
        now_overridden=simulated_now is not None,
    )
    previews = []
    for index, action in enumerate(actions or [], start=1):
        entity = store.get(action.entity)
        if entity is None or entity.domain != "switch":
            raise ValueError(f"action {index}: target must be a configured switch: {action.entity}")
        duration = None
        if action.state == "on":
            duration = (
                action.duration
                if action.duration is not None
                else entity.attributes.get("pulse_duration")
            )
        previews.append({
            **action.model_dump(),
            "name": entity.name,
            "current": entity.state if entity.available else None,
            "available": entity.available,
            "effective_duration": duration,
            "would_run": holds,
        })
    return {
        "match": conditions.match,
        "holds": holds,
        "now": simulated_now.isoformat() if simulated_now else None,
        "conditions": [result.to_dict() for result in results],
        "actions": previews,
    }
