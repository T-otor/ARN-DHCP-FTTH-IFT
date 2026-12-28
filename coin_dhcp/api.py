from __future__ import annotations

import hmac
import os
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field

from .controller import Controller, ControllerError


class Assignment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    vlan: int = Field(ge=1, le=4094)
    ipv4: str
    ipv4_gateway: str
    ipv6_prefix: str


class Dhcp6RouteEvent(BaseModel):
    prefix: str
    remote_address: str | None = None


controller = Controller.from_env()
app = FastAPI(title="COIN DHCP controller", version="0.1.0")


@app.on_event("startup")
def reconcile_state() -> None:
    # Kea config-set is in-memory; reconstruct it and the VLAN links after restarts.
    controller.reconcile()


def authenticate(authorization: Annotated[str | None, Header()] = None) -> None:
    expected = os.environ.get("COIN_API_TOKEN", "")
    if not expected:
        raise HTTPException(503, "COIN_API_TOKEN is not configured")
    supplied = authorization or ""
    scheme, _, token = supplied.partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(token, expected):
        raise HTTPException(401, "Invalid bearer token")


@app.get("/healthz")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/internal/dhcp6-route")
def learn_dhcp6_route(event: Dhcp6RouteEvent,
                      authorization: Annotated[str | None, Header()] = None) -> dict[str, str]:
    expected = os.environ.get("KEA_ROUTE_TOKEN", "")
    scheme, _, token = (authorization or "").partition(" ")
    if not expected or scheme.lower() != "bearer" or not hmac.compare_digest(token, expected):
        raise HTTPException(401, "Invalid route-hook token")
    try:
        controller.learn_dhcp6_next_hop(event.prefix, event.remote_address)
        return {"status": "applied"}
    except ControllerError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc


@app.put("/v1/services/{service_id}", dependencies=[Depends(authenticate)])
def put_service(service_id: str, assignment: Assignment) -> dict[str, object]:
    if not service_id or len(service_id) > 128:
        raise HTTPException(422, "service_id must contain 1 to 128 characters")
    try:
        return controller.upsert(service_id, assignment.model_dump())
    except ControllerError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc


@app.delete("/v1/services/{service_id}", status_code=204, dependencies=[Depends(authenticate)])
def delete_service(service_id: str) -> Response:
    try:
        controller.delete(service_id)
    except ControllerError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc
    return Response(status_code=204)
