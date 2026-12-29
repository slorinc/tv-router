import logging
import os

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

import pia
from core import Router

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

app = FastAPI(title="TV Router")
router = Router()
STATIC = os.path.join(os.path.dirname(__file__), "static")


class ConnectReq(BaseModel):
    region_id: str


class CredsReq(BaseModel):
    username: str
    password: str


@app.on_event("startup")
def _startup() -> None:
    router.start()


@app.get("/")
def index() -> FileResponse:
    return FileResponse(os.path.join(STATIC, "index.html"), headers={"Cache-Control": "no-cache"})


@app.get("/api/status")
def status() -> dict:
    return router.status()


@app.get("/api/regions")
def regions() -> list[dict]:
    try:
        return router.regions()
    except pia.PIAError as e:
        raise HTTPException(502, str(e))


@app.post("/api/connect")
def connect(req: ConnectReq) -> dict:
    if not router.has_credentials():
        raise HTTPException(400, "Set your PIA credentials first")
    try:
        router.select(req.region_id)
    except ValueError as e:
        raise HTTPException(404, str(e))
    except pia.PIAError as e:
        raise HTTPException(502, str(e))
    return {"ok": True}


@app.post("/api/disconnect")
def disconnect() -> dict:
    router.select(None)
    return {"ok": True}


@app.post("/api/credentials")
def credentials(req: CredsReq) -> dict:
    try:
        router.set_credentials(req.username.strip(), req.password)
    except pia.AuthError as e:
        raise HTTPException(401, str(e))
    except pia.PIAError as e:
        raise HTTPException(502, str(e))
    return {"ok": True}


@app.post("/api/publicip")
def publicip() -> dict:
    return {"public_ip": router.refresh_public_ip()}
