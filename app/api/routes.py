"""REST API routes."""

from __future__ import annotations

from typing import Any, Literal, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field, ValidationError, model_validator

from app.auth import make_token_dependency
from app.history import ActionTrigger
from app.modbus.client import ModbusError
from app.system import SmartHomeSystem


class SetStateRequest(BaseModel):
    state: Literal["on", "off"]
    duration: Optional[float] = Field(default=None, gt=0)
    source: str = Field(default="api", min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_.-]*$")

    @model_validator(mode="after")
    def _duration_requires_on(self) -> SetStateRequest:
        if self.duration is not None and self.state != "on":
            raise ValueError("duration is only valid when state is 'on'")
        return self


class PlaygroundRequest(BaseModel):
    """Dry-run options: ``overrides`` maps entity ids to fake values."""

    overrides: dict[str, Any] = Field(default_factory=dict)
    now: Optional[str] = None


def create_api_router(system: SmartHomeSystem, token: str) -> APIRouter:
    router = APIRouter(prefix="/api")
    require_token = make_token_dependency(token)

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

    @router.get("/actions", dependencies=[Depends(require_token)])
    async def list_actions(
        limit: int = Query(default=100, ge=1, le=500),
        before: Optional[int] = Query(default=None, ge=1),
        entity_id: Optional[str] = None,
        device: Optional[str] = None,
        source: Optional[str] = None,
        result: Optional[Literal["success", "error", "cancelled"]] = None,
    ) -> list[dict[str, Any]]:
        return system.history.list(
            limit=limit, before=before, entity_id=entity_id,
            device=device, source=source, result=result,
        )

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
                entity_id, body.state == "on", body.duration,
                trigger=ActionTrigger(source=body.source),
            )
        except ModbusError as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY, detail=f"modbus error: {exc}"
            ) from exc
        return updated.to_dict()

    @router.get("/rules", dependencies=[Depends(require_token)])
    async def list_rules() -> list[dict[str, Any]]:
        return system.list_rules()

    @router.post(
        "/rules", status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_token)]
    )
    async def create_rule(body: dict[str, Any]) -> dict[str, Any]:
        try:
            return await system.create_rule(body)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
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

    @router.delete(
        "/rules/{rule_id}", status_code=status.HTTP_204_NO_CONTENT,
        dependencies=[Depends(require_token)],
    )
    async def delete_rule(rule_id: str) -> None:
        try:
            await system.delete_rule(rule_id)
        except KeyError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"unknown rule: {rule_id}",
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
