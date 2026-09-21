"""Shared run-log WebSocket stream.

This used to be the Script Registry's router (CRUD + run + history for
built-in scripts). That feature was decommissioned in favour of Runner,
which is more capable and covers the same ground. The one thing kept here
is the WebSocket used to live-tail a run's output: Runner's frontend hook
(`useRunLogStream`) is hardcoded to this exact path, and moving it would
gain nothing while risking a client/server mismatch during a deploy.
"""

from __future__ import annotations

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect

from app.database import SessionLocal
from app.security import authenticate_token
from app.services import run_access, script_runner

router = APIRouter(prefix="/api/scripts", tags=["scripts"])

# WebSocket close codes. 1008 (policy violation) is the standard way to
# refuse a socket for authorization reasons - browsers surface it cleanly
# and it is distinguishable from a network drop.
WS_POLICY_VIOLATION = 1008


@router.websocket("/ws/runs/{run_id}")
async def run_log_stream(websocket: WebSocket, run_id: str, token: str = Query(default="")):
    """Live log tail for a running (or just-finished) Runner execution.
    Sends the backlog immediately, then streams new lines as they arrive,
    and closes once the run's EOF sentinel (None) is published.

    Authenticated exactly like the REST endpoints, via the same token - it
    just has to arrive as a query parameter, because the browser
    WebSocket API gives no way to set an Authorization header. Script
    output routinely contains hostnames, resource ids and occasionally
    credentials echoed by a careless script, so an unauthenticated socket
    here would be a live feed of production internals to anyone who could
    reach the port and guess a run id.

    Authorization is scoped to *this* run, via the same helper the REST
    endpoints use. It previously only asked whether the caller was an
    editor somewhere - which every operator is - so anyone who learned a
    run id could tail a run belonging to a team they had no part in.
    """
    async with SessionLocal() as db:
        user = await authenticate_token(token, db) if token else None
        # Resolved while the session is still open, since it needs both the
        # run row and a membership lookup.
        may_watch = user is not None and await run_access.may_view_run_id(db, user, run_id)

    if user is None:
        await websocket.close(code=WS_POLICY_VIOLATION, reason="Authentication required")
        return
    if not may_watch:
        await websocket.close(code=WS_POLICY_VIOLATION, reason="Not authorized for this run")
        return

    await websocket.accept()
    backlog, queue = script_runner.subscribe(run_id)
    try:
        for line in backlog:
            await websocket.send_json({"type": "log", "line": line})
        status = script_runner.get_status(run_id)
        if status and not status["running"]:
            # Run already finished before we connected and had no more lines.
            await websocket.send_json({"type": "done", "status": status})
            return

        while True:
            line = await queue.get()
            if line is None:  # EOF sentinel
                await websocket.send_json({"type": "done", "status": script_runner.get_status(run_id)})
                break
            await websocket.send_json({"type": "log", "line": line})
    except WebSocketDisconnect:
        pass
    finally:
        script_runner.unsubscribe(run_id, queue)
