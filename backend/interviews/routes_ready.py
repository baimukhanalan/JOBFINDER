"""Route for the ready-interviews board (`/ready`) — the "click and attend" surface.

Mounted on the dashboard app (guarded include, like the other interview routers). Admin-gated
by the AdminAuthMiddleware (NOT on the public allowlist), because the cards link straight to
our personas' real booking/join links — a logged-in operator opens them and attends as the
persona (the interview-cockpit model). The page reads a cached snapshot
(`backend.interviews.ready_board.load_snapshot`), so the render does no network; the snapshot
is rebuilt by the `--refresh` CLI on a cron.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends
from fastapi.responses import HTMLResponse, JSONResponse

from backend.interviews import auth, ready_board

router = APIRouter()


@router.get("/ready", response_class=HTMLResponse)
def ready_page(me: dict = Depends(auth.current_responsible)) -> HTMLResponse:
    return HTMLResponse(ready_board.render_page())


@router.post("/ready/refresh")
def ready_refresh(me: dict = Depends(auth.current_responsible)) -> JSONResponse:
    """Operator-triggered rebuild (scan + liveness check). Also runnable from cron via
    `python -m backend.interviews.ready_board --refresh`."""
    try:
        snap = ready_board.refresh()
        return JSONResponse({"ok": True, "counts": snap.get("counts", {})})
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)
