"""Monitoring WebSockets (Phase 4C): live state for admins, WebRTC signaling for live media.

Two endpoints, both authenticated by a bearer token in the query string (a browser WebSocket
cannot set an Authorization header):

* ``/api/v1/ws/admin/monitoring`` — an **admin** viewer. Receives session deltas and proctoring
  events, and relays WebRTC answer/ICE to a candidate it has chosen to watch.
* ``/api/v1/ws/candidates/me/proctoring`` — a **candidate** publisher for *their own* active
  proctored attempt. Relays its WebRTC offer/ICE to admins watching it.

Security is server-side throughout: the token decides identity, the role decides which endpoint is
allowed, and signaling is only ever relayed along a validated admin ↔ candidate pairing for a
currently active monitorable session. No message carries a video frame — media travels peer-to-peer
over WebRTC; the WebSocket is signaling and state only. The database (reached via REST) stays
authoritative, so a missed message is corrected by the admin's periodic refresh/reconnect.
"""

import asyncio
import logging
import re
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta

from fastapi import APIRouter
from sqlalchemy import desc, select
from sqlalchemy.orm import Session
from starlette.websockets import WebSocket, WebSocketDisconnect

from app.core.config import get_settings
from app.core.database import SessionLocal
from app.models.attempt import AssessmentAttempt
from app.models.base import utcnow
from app.models.monitoring_audit import MonitoringStreamGrant
from app.models.proctoring import ProctoringSessionStatus
from app.models.user import User, UserRole
from app.realtime.hub import hub
from app.realtime.messages import MessageType, message
from app.realtime.security import SocketGuard, admit, authenticate, slots
from app.services.auth import AuthService
from app.services.monitoring import MonitoringService

log = logging.getLogger("assessx.monitoring.ws")

router = APIRouter()

# Close codes (RFC 6455 application range).
_POLICY_VIOLATION = 1008

_SDP_MAX = 200_000  # a generous ceiling on one SDP/ICE payload


@contextmanager
def _session() -> Iterator[Session]:
    """A short-lived DB session for a WebSocket handler (outside the request middleware).

    A single seam so the whole module's database access — auth and the monitorable/ownership
    checks — can be pointed at the test transaction in the suite.
    """
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


_DEFAULT_SESSION = _session


async def _run_sync[T](fn: Callable[..., T], /, *args: object) -> T:
    """Offload sync DB work to a worker thread in production; stay on-thread when tests share one Session."""
    if _session is _DEFAULT_SESSION:
        return await asyncio.to_thread(fn, *args)
    return fn(*args)


def _authenticate(token: str | None) -> User | None:
    """Resolves a token to a live user, or None. Uses its own short-lived DB session."""
    if not token:
        return None
    try:
        with _session() as db:
            session = AuthService(db, get_settings()).authenticate(token)
            user = session.user
            _ = user.role  # load while the session is open
            return user
    except Exception:  # noqa: BLE001 — any auth failure is just "not authenticated"
        return None


def _legacy(token: str) -> tuple[User, None] | None:
    """The pre-0.1.4 `?token=` credential (only while WS_ALLOW_LEGACY_TOKEN is on)."""
    user = _authenticate(token)
    return (user, None) if user else None


def _clean(value: object) -> bool:
    return isinstance(value, str) and 0 < len(value) <= _SDP_MAX


_OFFER_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _offer_id(data: dict) -> dict[str, str]:
    """The negotiation id the candidate put on its offer, relayed with every related message.

    Offers, answers and ICE candidates carry it so each side can ignore messages that belong to an
    older negotiation (a retry, a reconnect, a view reopened quickly) instead of applying an answer
    to the wrong peer connection. Only a short opaque token is accepted; anything else is dropped.
    """
    value = data.get("offer_id")
    return {"offer_id": value} if isinstance(value, str) and _OFFER_ID.match(value) else {}


@router.websocket("/ws/admin/monitoring")
async def admin_monitoring(ws: WebSocket) -> None:
    found = await _run_sync(authenticate, ws, "monitoring", _legacy)
    if found is None:
        await ws.close(code=_POLICY_VIOLATION)
        return
    user, session_id = found
    if user.role is not UserRole.ADMIN:
        await ws.accept()
        await ws.send_json(message(MessageType.ERROR, error="forbidden"))
        await ws.close(code=_POLICY_VIOLATION)
        return

    if not await admit(ws, user):
        return
    await ws.accept()
    await hub.add_admin(ws)
    await ws.send_json(message(MessageType.CONNECTION_READY, role="admin"))
    guard = SocketGuard(ws, session_id, user.id)
    watch_grants: dict[uuid.UUID, tuple[uuid.UUID | None, datetime]] = {}
    try:
        while (data := await guard.receive()) is not None:
            await _handle_admin_message(ws, user.id, data, watch_grants)
    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001
        log.debug("Admin monitoring socket error", exc_info=True)
    finally:
        # Tell each watched candidate this admin is gone, then forget the admin.
        for attempt_id in list(_watched_attempts(ws)):
            await _stop_watch(ws, attempt_id)
        hub.remove_admin(ws)
        slots.release(user.id)


def _watched_attempts(ws: WebSocket) -> list[uuid.UUID]:
    return [aid for aid, admins in hub._watchers.items() if ws in admins]  # noqa: SLF001 — same package


async def _handle_admin_message(
    ws: WebSocket,
    admin_id: uuid.UUID,
    data: dict,
    watch_grants: dict[uuid.UUID, tuple[uuid.UUID | None, datetime]],
) -> None:
    kind = data.get("type")
    attempt_id = _as_uuid(data.get("attempt_id"))

    if kind == MessageType.WATCH.value and attempt_id is not None:
        if not await _run_sync(_is_active_monitorable, attempt_id):
            await ws.send_json(
                message(MessageType.ERROR, error="not_monitorable", attempt_id=str(attempt_id))
            )
            return

        raw_grant_id = data.get("stream_grant_id")
        grant_id = _as_uuid(raw_grant_id)
        if raw_grant_id is not None and grant_id is None:
            await ws.send_json(
                message(MessageType.ERROR, error="stream_grant_invalid", attempt_id=str(attempt_id))
            )
            return

        allowed, expires_at = await _run_sync(_validate_watch_grant, admin_id, attempt_id, grant_id)
        if not allowed or expires_at is None:
            await ws.send_json(
                message(MessageType.ERROR, error="stream_grant_expired", attempt_id=str(attempt_id))
            )
            return

        watch_grants[attempt_id] = (grant_id, expires_at)
        publishing = hub.watch(attempt_id, ws)
        # Ask the candidate (if connected) to (re)send an offer for this new watcher.
        await hub.send_to_candidate(attempt_id, message(MessageType.WATCH, attempt_id=str(attempt_id)))
        await ws.send_json(
            message(MessageType.PUBLISH_STATE, attempt_id=str(attempt_id), publishing=publishing)
        )

    elif kind == MessageType.UNWATCH.value and attempt_id is not None:
        watch_grants.pop(attempt_id, None)
        await _stop_watch(ws, attempt_id)

    elif (
        kind in {MessageType.WEBRTC_ANSWER.value, MessageType.ICE_CANDIDATE.value} and attempt_id is not None
    ):
        # Relayed to the candidate only if this admin is watching that attempt with an active grant.
        if not hub.is_watching(attempt_id, ws):
            return
        grant_info = watch_grants.get(attempt_id)
        if grant_info is not None:
            grant_id, exp = grant_info
            grant_invalid = exp <= utcnow()
            if not grant_invalid and grant_id is not None:
                valid, _ = await _run_sync(_validate_watch_grant, admin_id, attempt_id, grant_id)
                grant_invalid = not valid
            if grant_invalid:
                watch_grants.pop(attempt_id, None)
                await _stop_watch(ws, attempt_id)
                await ws.send_json(
                    message(MessageType.ERROR, error="stream_grant_expired", attempt_id=str(attempt_id))
                )
                return
        payload = data.get("sdp") if kind == MessageType.WEBRTC_ANSWER.value else data.get("candidate")
        if not _clean(payload):
            return
        field = "sdp" if kind == MessageType.WEBRTC_ANSWER.value else "candidate"
        await hub.send_to_candidate(
            attempt_id,
            message(MessageType(kind), attempt_id=str(attempt_id), **{field: payload}, **_offer_id(data)),
        )


async def _stop_watch(ws: WebSocket, attempt_id: uuid.UUID) -> None:
    hub.unwatch(attempt_id, ws)
    if not hub.admins_watching(attempt_id):
        await hub.send_to_candidate(attempt_id, message(MessageType.UNWATCH, attempt_id=str(attempt_id)))


@router.websocket("/ws/candidates/me/proctoring")
async def candidate_proctoring(ws: WebSocket) -> None:
    found = await _run_sync(authenticate, ws, "proctoring", _legacy)
    attempt_id = _as_uuid(ws.query_params.get("attempt_id"))
    if found is None or attempt_id is None:
        await ws.close(code=_POLICY_VIOLATION)
        return
    user, session_id = found
    owned = await _run_sync(_owned_active_session, user.id, attempt_id)
    if user.role is not UserRole.CANDIDATE or not owned:
        await ws.accept()
        await ws.send_json(message(MessageType.ERROR, error="forbidden"))
        await ws.close(code=_POLICY_VIOLATION)
        return

    if not await admit(ws, user):
        return
    await ws.accept()
    await hub.add_candidate(attempt_id, ws)
    await ws.send_json(message(MessageType.CONNECTION_READY, role="candidate", attempt_id=str(attempt_id)))
    # An admin may already be watching (the candidate app restarted or its network dropped): ask for
    # a fresh offer so live video resumes without the admin having to reopen the view.
    if hub.admins_watching(attempt_id):
        await hub.send_to_candidate(attempt_id, message(MessageType.WATCH, attempt_id=str(attempt_id)))
    await _broadcast_session(attempt_id)  # admins: the candidate app is online
    guard = SocketGuard(ws, session_id, user.id)
    try:
        while (data := await guard.receive()) is not None:
            await _handle_candidate_message(ws, attempt_id, data)
    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001
        log.debug("Candidate proctoring socket error", exc_info=True)
    finally:
        slots.release(user.id)
        if hub.remove_candidate(attempt_id, ws):
            await _broadcast_session(attempt_id)  # admins: the candidate app went offline


async def _broadcast_session(attempt_id: uuid.UUID) -> None:
    """Pushes the attempt's current tile (including candidate presence) to connected admins."""
    if not hub.has_admins:
        return

    def _load_delta() -> dict:
        with _session() as db:
            return MonitoringService(db).session_delta(attempt_id)

    try:
        delta = await _run_sync(_load_delta)
    except Exception:  # noqa: BLE001 — presence is best-effort; the admin's REST refresh is authoritative
        log.debug("Presence broadcast skipped", exc_info=True)
        return
    await hub.broadcast_admins(delta)


async def _handle_candidate_message(ws: WebSocket, attempt_id: uuid.UUID, data: dict) -> None:
    kind = data.get("type")
    # A candidate can only ever signal about *their own* bound attempt — the attempt id is the
    # connection's, never taken from the message.
    if kind in {MessageType.WEBRTC_OFFER.value, MessageType.ICE_CANDIDATE.value}:
        payload = data.get("sdp") if kind == MessageType.WEBRTC_OFFER.value else data.get("candidate")
        if not _clean(payload):
            return
        field = "sdp" if kind == MessageType.WEBRTC_OFFER.value else "candidate"
        await hub.relay_to_watchers(
            attempt_id,
            message(MessageType(kind), attempt_id=str(attempt_id), **{field: payload}, **_offer_id(data)),
        )
    elif kind == MessageType.PUBLISH_STATE.value:
        publishing = bool(data.get("publishing"))
        await hub.relay_to_watchers(
            attempt_id, message(MessageType.PUBLISH_STATE, attempt_id=str(attempt_id), publishing=publishing)
        )


# -- validation (own DB session; WS is outside the request middleware) ------------------------


def _as_uuid(value: object) -> uuid.UUID | None:
    if not isinstance(value, str):
        return None
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


def _is_active_monitorable(attempt_id: uuid.UUID) -> bool:
    with _session() as db:
        attempt = db.get(AssessmentAttempt, attempt_id)
        if attempt is None or not attempt.is_active or attempt.proctoring_session is None:
            return False
        return attempt.proctoring_session.status is ProctoringSessionStatus.ACTIVE


def _validate_watch_grant(
    admin_id: uuid.UUID, attempt_id: uuid.UUID, grant_id: uuid.UUID | None
) -> tuple[bool, datetime | None]:
    """Verifies optional/issued StreamAuthorizationGrant ownership, revocation, and expiry."""
    now = utcnow()
    with _session() as db:
        return check_stream_grant_valid(db, admin_id, attempt_id, grant_id, now=now)


def check_stream_grant_valid(
    db: Session,
    admin_id: uuid.UUID,
    attempt_id: uuid.UUID,
    grant_id: uuid.UUID | None,
    *,
    now: datetime | None = None,
) -> tuple[bool, datetime | None]:
    """Pure DB grant validation helper (also directly unit-testable)."""
    current = now or utcnow()
    if grant_id is not None:
        grant = db.get(MonitoringStreamGrant, grant_id)
        if (
            grant is None
            or grant.administrator_id != admin_id
            or grant.attempt_id != attempt_id
            or grant.revoked_at is not None
            or grant.expires_at <= current
        ):
            return False, None
        return True, grant.expires_at

    # Legacy/no-grant-id path: check if an active grant exists, else ensure most recent wasn't revoked
    latest = db.scalar(
        select(MonitoringStreamGrant)
        .where(
            MonitoringStreamGrant.administrator_id == admin_id,
            MonitoringStreamGrant.attempt_id == attempt_id,
        )
        .order_by(desc(MonitoringStreamGrant.created_at))
        .limit(1)
    )
    if latest is not None:
        if latest.revoked_at is not None or latest.expires_at <= current:
            return False, None
        return True, latest.expires_at

    return True, current + timedelta(minutes=15)


def _owned_active_session(user_id: uuid.UUID, attempt_id: uuid.UUID) -> bool:
    with _session() as db:
        attempt = db.get(AssessmentAttempt, attempt_id)
        if attempt is None or attempt.candidate_id != user_id or not attempt.is_active:
            return False
        session = attempt.proctoring_session
        return session is not None and session.status is ProctoringSessionStatus.ACTIVE
