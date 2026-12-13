"""REST API routes."""

from __future__ import annotations

from typing import Any, Literal, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, status
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

from app.auth import make_token_dependency
from app.modbus.client import ModbusError
from app.playground import DraftVerification, PlaygroundAction, PlaygroundConditions, evaluate_draft
from app.system import RuleConflict, SmartHomeSystem


class SetStateRequest(BaseModel):
    state: Literal["on", "off"]
    duration: Optional[float] = Field(default=None, gt=0)

    @model_validator(mode="after")
    def _duration_requires_on(self) -> SetStateRequest:
        if self.duration is not None and self.state != "on":
            raise ValueError("duration is only valid when state is 'on'")
        return self


class PlaygroundRequest(BaseModel):
    """Dry-run options: ``overrides`` maps entity ids to fake values."""

    overrides: dict[str, Any] = Field(default_factory=dict)
    now: Optional[str] = None


class PlaygroundDraftRequest(PlaygroundRequest):
    """Evaluate conditions and preview actions independently of configured rules."""

    model_config = {"extra": "forbid"}

    conditions: PlaygroundConditions
    actions: list[PlaygroundAction] = Field(default_factory=list)


class SaveAutomationRequest(BaseModel):
    """Persist a verified draft; simulation values and enablement are not accepted."""

    model_config = {"extra": "forbid"}

    name: str = Field(min_length=1, max_length=120)
    conditions: PlaygroundConditions
    actions: list[PlaygroundAction] = Field(min_length=1)
    verification_token: str = Field(min_length=1, max_length=97)

    @field_validator("name", mode="before")
    @classmethod
    def _trim_name(cls, value: Any) -> Any:
        return value.strip() if isinstance(value, str) else value


def create_api_router(system: SmartHomeSystem, token: str) -> APIRouter:
    router = APIRouter(prefix="/api")
    require_token = make_token_dependency(token)
    verification = DraftVerification()

    @router.get("/health")
    async def health() -> dict:
        return {
            "status": "ok",
            "devices": system.device_status(),
            "entity_count": len(system.store.all()),
        }

    @router.get("/entities", dependencies=[Depends(require_token)])
    async def list_entities(domain: Optional[str] = None) -> list[dict]:
        entities = system.store.all()
        if domain is not None:
            entities = [entity for entity in entities if entity.domain == domain]
        return [entity.to_dict() for entity in entities]

    @router.get("/entities/{entity_id}", dependencies=[Depends(require_token)])
    async def get_entity(entity_id: str) -> dict:
        entity = system.store.get(entity_id)
        if entity is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=f"unknown entity: {entity_id}"
            )
        return entity.to_dict()

    @router.get("/devices", dependencies=[Depends(require_token)])
    async def list_devices() -> list[dict[str, Any]]:
        return system.list_devices()

    @router.patch("/devices/{device_name}", dependencies=[Depends(require_token)])
    async def patch_device(device_name: str, body: dict[str, Any]) -> dict[str, Any]:
        if not body:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="empty body"
            )
        try:
            return await system.update_device(device_name, body)
        except KeyError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"unknown device: {device_name}",
            ) from exc
        except (ValueError, ValidationError) as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
            ) from exc

    @router.patch("/entities/{entity_id}", dependencies=[Depends(require_token)])
    async def patch_entity(entity_id: str, body: dict[str, Any]) -> dict[str, Any]:
        if not body:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="empty body"
            )
        try:
            return (await system.update_entity(entity_id, body)).to_dict()
        except KeyError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"unknown entity: {entity_id}",
            ) from exc
        except (ValueError, ValidationError) as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
            ) from exc

    @router.post("/entities/{entity_id}/set", dependencies=[Depends(require_token)])
    async def set_entity(entity_id: str, body: SetStateRequest) -> dict:
        entity = system.store.get(entity_id)
        if entity is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=f"unknown entity: {entity_id}"
            )
        if entity.domain != "switch":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"entity {entity_id} is not controllable",
            )
        try:
            updated = await system.set_switch(
                entity_id, body.state == "on", body.duration
            )
        except ModbusError as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY, detail=f"modbus error: {exc}"
            ) from exc
        return updated.to_dict()

    @router.get("/rules", dependencies=[Depends(require_token)])
    async def list_rules() -> list[dict[str, Any]]:
        return system.list_rules()

    @router.post("/rules", dependencies=[Depends(require_token)])
    async def save_automation(body: SaveAutomationRequest) -> dict[str, Any]:
        try:
            rule_id = verification.verify(body.verification_token, body.conditions, body.actions)
            return await system.create_automation(rule_id, body.name, body.conditions, body.actions)
        except RuleConflict as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except (OSError, RuntimeError) as exc:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=("Could not save the automation to configuration. "
                        "Your draft is still available; try again."),
            ) from exc

    @router.patch("/rules/{rule_id}", dependencies=[Depends(require_token)])
    async def patch_rule(rule_id: str, body: dict[str, Any]) -> dict[str, Any]:
        if not body:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="empty body"
            )
        try:
            return await system.update_rule(rule_id, body)
        except KeyError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"unknown rule: {rule_id}",
            ) from exc
        except (ValueError, ValidationError) as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
            ) from exc

    @router.post("/playground/evaluate", dependencies=[Depends(require_token)])
    async def playground_draft(body: PlaygroundDraftRequest) -> dict[str, Any]:
        try:
            result = evaluate_draft(
                body.conditions, system.store, body.overrides, body.now, actions=body.actions
            )
            result["verification_token"] = (
                verification.issue(body.conditions, body.actions) if body.actions else None
            )
            return result
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
            ) from exc

    @router.post("/playground/rules/{rule_id}", dependencies=[Depends(require_token)])
    async def playground_rule(
        rule_id: str, body: PlaygroundRequest = Body()
    ) -> dict[str, Any]:
        """Dry-run a rule's conditions (no actions executed)."""
        try:
            return system.evaluate_rule_playground(rule_id, body.overrides, body.now)
        except KeyError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"unknown rule: {rule_id}",
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
            ) from exc

    @router.get("/weather", dependencies=[Depends(require_token)])
    async def get_weather() -> dict[str, Any]:
        data = system.list_weather()
        if data is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="weather is not configured"
            )
        return data

    @router.patch("/weather", dependencies=[Depends(require_token)])
    async def patch_weather(body: dict[str, Any]) -> dict[str, Any]:
        if not body:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="empty body"
            )
        try:
            return await system.update_weather(body)
        except KeyError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="weather is not configured",
            ) from exc
        except (ValueError, ValidationError) as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
            ) from exc

    return router
