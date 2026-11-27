"""Process-local estimates of ArchiveXM upstream activity.

One token per proxied HLS tune; child requests carry the token. Only successful
audio requests activate/renew playback. Background jobs are scoped to their
actual task lifetime. The backend currently runs a single Uvicorn worker.
"""
from collections import Counter
from datetime import datetime, timezone
from functools import wraps
from inspect import signature
from threading import RLock
from time import monotonic
from uuid import uuid4
import re
from ipaddress import ip_address

PLAYBACK_IDLE_SECONDS = 60
# Keep dormant tokens so a paused player can resume with its original playlist.
PLAYBACK_RETENTION_SECONDS = 24 * 60 * 60
QUERY_PARAM = "axm_stream"

_lock = RLock()
_streams = {}


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


def _prune(now):
    expired = [
        key for key, row in _streams.items()
        if row["playback"] and now - row["last_seen"] >= PLAYBACK_RETENTION_SECONDS
    ]
    for key in expired:
        _streams.pop(key, None)


def playback_client_info(request=None, client_hint=None):
    """Identify clients best-effort; forwarded addresses are only display hints."""
    agent = str(request.headers.get("user-agent", "") if request else "")[:512]
    key = re.sub(r"[^a-z0-9]", "", agent.lower())
    hint = str(client_hint or "").strip().lower()
    if hint == "web":
        source = "ArchiveXM Web Player"
    elif "m3you" in key:
        source = "M3You"
    elif "bossmediaplayer" in key:
        source = "Boss Media Player"
    elif "vlc" in key:
        source = "VLC"
    elif "tivimate" in key:
        source = "TiviMate"
    elif "kodi" in key:
        source = "Kodi"
    elif "exoplayer" in key or "androidxmedia3" in key:
        source = "External player (ExoPlayer)"
    elif any(browser in key for browser in ("mozilla", "chrome", "safari", "firefox")):
        source = "External browser"
    else:
        source = "External player"

    peer = request.client.host if request and request.client else None
    # nginx sets X-Real-IP. A direct client could also supply it, so expose
    # it separately as reported, never as an authenticated client identity.
    reported = request.headers.get("x-real-ip", "") if request else ""
    try:
        reported = str(ip_address(reported.strip())) if reported else None
    except ValueError:
        reported = None

    return {
        "source": source,
        "client_ip": peer,
        "reported_ip": reported if reported != peer else None,
        "user_agent": agent or None,
    }


def register_stream(credential_id, stream_type, channel_id, *, playback=False, client_info=None):
    token = uuid4().hex
    now = monotonic()
    with _lock:
        _prune(now)
        _streams[token] = {
            "id": token, "credential_id": credential_id,
            "stream_type": stream_type, "channel_id": str(channel_id),
            "started_at": _now_iso(), "last_heartbeat": _now_iso(),
            "last_seen": now, "started_monotonic": now,
            "playback": playback, "active": not playback,
            "source": (client_info or {}).get("source") or (
                "ArchiveXM Recorder" if stream_type == "recording" else
                "ArchiveXM Download" if stream_type == "download" else "External player"
            ),
            "client_ip": (client_info or {}).get("client_ip"),
            "reported_ip": (client_info or {}).get("reported_ip"),
            "user_agent": (client_info or {}).get("user_agent"),
        }
    return token


def heartbeat_stream(token, channel_id):
    if not token:
        return
    with _lock:
        row = _streams.get(token)
        if not row or not row["playback"] or row["channel_id"] != str(channel_id):
            return
        row["last_seen"] = monotonic()
        row["last_heartbeat"] = _now_iso()
        row["active"] = True


def unregister_stream(token):
    with _lock:
        _streams.pop(token, None)


def remove_credential_streams(credential_id):
    with _lock:
        keys = [key for key, row in _streams.items() if row["credential_id"] == credential_id]
        for key in keys:
            _streams.pop(key, None)
    return len(keys)


def active_streams():
    now = monotonic()
    with _lock:
        _prune(now)
        return [
            {
                **{key: value for key, value in row.items()
                   if key not in {"last_seen", "started_monotonic", "playback", "active"}},
                "elapsed_seconds": max(0, int(now - row["started_monotonic"])),
            }
            for row in _streams.values()
            if row["active"] and (
                not row["playback"] or now - row["last_seen"] < PLAYBACK_IDLE_SECONDS
            )
        ]


def active_counts():
    return Counter(row["credential_id"] for row in active_streams())


def credential_for_token(bearer_token):
    """Attribute activity to the account owning the actual session token."""
    if not bearer_token:
        return None
    try:
        from database import Session as AuthSession, get_db_session
        with get_db_session() as db:
            session = (
                db.query(AuthSession)
                .filter(AuthSession.bearer_token == bearer_token)
                .order_by(AuthSession.is_valid.desc(), AuthSession.created_at.desc(), AuthSession.id.desc())
                .first()
            )
            return session.credential_id if session else None
    except Exception:
        # Tracking must never interfere with playback or downloads.
        return None


def track_job(stream_type):
    """Count one executing recording/download job, including bulk as one job."""
    def decorate(func):
        sig = signature(func)

        @wraps(func)
        async def wrapped(self, *args, **kwargs):
            bound = sig.bind(self, *args, **kwargs)
            channel_id = bound.arguments.get("channel_id", "")
            credential_id = credential_for_token(getattr(self, "bearer_token", None))
            token = register_stream(credential_id, stream_type, channel_id)
            try:
                return await func(self, *args, **kwargs)
            finally:
                unregister_stream(token)

        return wrapped
    return decorate


def tag_playlist(content, token):
    """Carry the same local tracking token through all proxied HLS URIs.

    Only modify ArchiveXM-local routes, never the SiriusXM resource URL itself.
    Accept either text or bytes; preserve the caller's content type.
    """
    if not token:
        return content
    binary = isinstance(content, bytes)
    text = content.decode("utf-8") if binary else content

    def tag(uri):
        if not uri.startswith("/api/streams/"):
            return uri
        base, marker, fragment = uri.partition("#")
        if re.search(r"(?:\?|&)" + QUERY_PARAM + r"=", base):
            return uri
        separator = "&" if "?" in base else "?"
        return f"{base}{separator}{QUERY_PARAM}={token}{marker}{fragment}"

    text = re.sub(r'URI="(/api/streams/[^"]+)"', lambda m: 'URI="' + tag(m.group(1)) + '"', text)
    text = re.sub(r"^(/api/streams/[^\r\n]+)", lambda m: tag(m.group(1)), text, flags=re.MULTILINE)
    return text.encode("utf-8") if binary else text


def is_audio_resource(path, content_type=""):
    clean = str(path).split("?", 1)[0].lower()
    mime = str(content_type).lower()
    return clean.endswith((".aac", ".ts", ".m4s", ".m4a", ".mp3", ".mp4")) or (
        mime.startswith("audio/") and "mpegurl" not in mime
    )
