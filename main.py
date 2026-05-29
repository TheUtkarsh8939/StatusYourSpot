import os
import time
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from typing import Dict, Optional, Iterable

import requests
from fastapi import FastAPI, Request, HTTPException, Body
from fastapi.responses import RedirectResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware
from dotenv import load_dotenv

load_dotenv()

SPOTIFY_CLIENT_ID = os.getenv("SPOTIFY_CLIENT_ID", "")
SPOTIFY_CLIENT_SECRET = os.getenv("SPOTIFY_CLIENT_SECRET", "")
SPOTIFY_REDIRECT_URI = os.getenv("SPOTIFY_REDIRECT_URI", "http://localhost:8000/callback")
SLACK_CLIENT_ID = os.getenv("SLACK_CLIENT_ID", "")
SLACK_CLIENT_SECRET = os.getenv("SLACK_CLIENT_SECRET", "")
SLACK_REDIRECT_URI = os.getenv("SLACK_REDIRECT_URI", "http://localhost:8000/slack/callback")
SESSION_SECRET = os.getenv("SESSION_SECRET", "")
DB_PATH = os.getenv("DB_PATH", "app.db")
SYNC_INTERVAL_SEC = int(os.getenv("SYNC_INTERVAL_SEC", "5"))

if not SESSION_SECRET:
    SESSION_SECRET = secrets.token_urlsafe(32)

SPOTIFY_AUTH_URL = "https://accounts.spotify.com/authorize"
SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"
SPOTIFY_NOW_PLAYING_URL = "https://api.spotify.com/v1/me/player/currently-playing"

SLACK_AUTH_URL = "https://slack.com/oauth/v2/authorize"
SLACK_TOKEN_URL = "https://slack.com/api/oauth.v2.access"
SLACK_PROFILE_URL = "https://slack.com/api/users.profile.set"

SCOPES = "user-read-currently-playing user-read-playback-state"
SLACK_USER_SCOPES = "users.profile:read users.profile:write"
SYNC_STOP_EVENT = threading.Event()

app = FastAPI()
app.add_middleware(SessionMiddleware, secret_key=SESSION_SECRET, https_only=False)

app.mount("/static", StaticFiles(directory="static"), name="static")
templates = Jinja2Templates(directory="templates")


@contextmanager
def _get_db() -> Iterable[sqlite3.Connection]:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def _init_db() -> None:
    with _get_db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS spotify_tokens (
                session_id TEXT PRIMARY KEY,
                access_token TEXT NOT NULL,
                refresh_token TEXT NOT NULL,
                expires_at INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS slack_tokens (
                session_id TEXT PRIMARY KEY,
                user_access_token TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sync_prefs (
                session_id TEXT PRIMARY KEY,
                enabled INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS slack_last_status (
                session_id TEXT PRIMARY KEY,
                status_text TEXT NOT NULL
            )
            """
        )


def _db_fetchone(query: str, params: tuple = ()) -> Optional[sqlite3.Row]:
    with _get_db() as conn:
        cursor = conn.execute(query, params)
        return cursor.fetchone()


def _db_fetchall(query: str, params: tuple = ()) -> list[sqlite3.Row]:
    with _get_db() as conn:
        cursor = conn.execute(query, params)
        return cursor.fetchall()


def _save_spotify_token(
    session_id: str, access_token: str, refresh_token: str, expires_at: int
) -> None:
    with _get_db() as conn:
        conn.execute(
            """
            INSERT INTO spotify_tokens (session_id, access_token, refresh_token, expires_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                access_token=excluded.access_token,
                refresh_token=excluded.refresh_token,
                expires_at=excluded.expires_at
            """,
            (session_id, access_token, refresh_token, expires_at),
        )


def _get_spotify_token(session_id: str) -> Optional[Dict[str, str]]:
    row = _db_fetchone(
        "SELECT access_token, refresh_token, expires_at FROM spotify_tokens WHERE session_id=?",
        (session_id,),
    )
    if not row:
        return None
    return {
        "access_token": row["access_token"],
        "refresh_token": row["refresh_token"],
        "expires_at": str(row["expires_at"]),
    }


def _delete_spotify_token(session_id: str) -> None:
    with _get_db() as conn:
        conn.execute("DELETE FROM spotify_tokens WHERE session_id=?", (session_id,))


def _save_slack_token(session_id: str, user_access_token: str) -> None:
    with _get_db() as conn:
        conn.execute(
            """
            INSERT INTO slack_tokens (session_id, user_access_token)
            VALUES (?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                user_access_token=excluded.user_access_token
            """,
            (session_id, user_access_token),
        )


def _get_slack_token(session_id: str) -> Optional[str]:
    row = _db_fetchone(
        "SELECT user_access_token FROM slack_tokens WHERE session_id=?",
        (session_id,),
    )
    return row["user_access_token"] if row else None


def _delete_slack_token(session_id: str) -> None:
    with _get_db() as conn:
        conn.execute("DELETE FROM slack_tokens WHERE session_id=?", (session_id,))


def _set_sync_pref(session_id: str, enabled: bool) -> None:
    with _get_db() as conn:
        conn.execute(
            """
            INSERT INTO sync_prefs (session_id, enabled)
            VALUES (?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                enabled=excluded.enabled
            """,
            (session_id, int(enabled)),
        )


def _get_sync_pref(session_id: str) -> bool:
    row = _db_fetchone("SELECT enabled FROM sync_prefs WHERE session_id=?", (session_id,))
    return bool(row["enabled"]) if row else False


def _delete_sync_pref(session_id: str) -> None:
    with _get_db() as conn:
        conn.execute("DELETE FROM sync_prefs WHERE session_id=?", (session_id,))


def _get_last_status(session_id: str) -> str:
    row = _db_fetchone(
        "SELECT status_text FROM slack_last_status WHERE session_id=?", (session_id,)
    )
    return row["status_text"] if row else ""


def _set_last_status(session_id: str, status_text: str) -> None:
    with _get_db() as conn:
        conn.execute(
            """
            INSERT INTO slack_last_status (session_id, status_text)
            VALUES (?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                status_text=excluded.status_text
            """,
            (session_id, status_text),
        )


def _delete_last_status(session_id: str) -> None:
    with _get_db() as conn:
        conn.execute("DELETE FROM slack_last_status WHERE session_id=?", (session_id,))


def _get_session_id(request: Request) -> str:
    session_id = request.session.get("sid")
    if not session_id:
        session_id = secrets.token_urlsafe(16)
        request.session["sid"] = session_id
    return session_id


def _token_is_expired(token_data: Dict[str, str]) -> bool:
    return int(token_data.get("expires_at", "0")) <= int(time.time())


def _refresh_access_token(refresh_token: str) -> Dict[str, str]:
    payload = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": SPOTIFY_CLIENT_ID,
        "client_secret": SPOTIFY_CLIENT_SECRET,
    }
    response = requests.post(SPOTIFY_TOKEN_URL, data=payload, timeout=10)
    if response.status_code != 200:
        raise HTTPException(status_code=502, detail="Failed to refresh token")
    data = response.json()
    access_token = data.get("access_token", "")
    if not access_token:
        raise HTTPException(status_code=502, detail="Refresh token failed")
    expires_in = int(data.get("expires_in", 0))
    return {
        "access_token": access_token,
        "expires_at": str(int(time.time()) + expires_in - 30),
    }


def _set_slack_status(user_token: str, text: str, emoji: str) -> None:
    payload = {"profile": {"status_text": text, "status_emoji": emoji}}
    headers = {"Authorization": f"Bearer {user_token}"}
    response = requests.post(SLACK_PROFILE_URL, headers=headers, json=payload, timeout=10)
    data = response.json()
    if response.status_code != 200 or not data.get("ok"):
        raise HTTPException(status_code=502, detail="Slack status update failed")


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    session_id = _get_session_id(request)
    is_connected = _get_spotify_token(session_id) is not None
    slack_connected = _get_slack_token(session_id) is not None
    sync_enabled = _get_sync_pref(session_id)
    return templates.TemplateResponse(
        "index.html",
        {
            "request": request,
            "connected": is_connected,
            "slack_connected": slack_connected,
            "sync_enabled": sync_enabled,
        },
    )


@app.get("/login")
def login(request: Request):
    if not SPOTIFY_CLIENT_ID or not SPOTIFY_CLIENT_SECRET:
        raise HTTPException(status_code=500, detail="Missing Spotify credentials")
    state = secrets.token_urlsafe(16)
    request.session["oauth_state"] = state
    params = {
        "response_type": "code",
        "client_id": SPOTIFY_CLIENT_ID,
        "scope": SCOPES,
        "redirect_uri": SPOTIFY_REDIRECT_URI,
        "state": state,
        "show_dialog": "false",
    }
    url = requests.Request("GET", SPOTIFY_AUTH_URL, params=params).prepare().url
    return RedirectResponse(url)


@app.get("/slack/login")
def slack_login(request: Request):
    if not SLACK_CLIENT_ID or not SLACK_CLIENT_SECRET:
        raise HTTPException(status_code=500, detail="Missing Slack credentials")
    state = secrets.token_urlsafe(16)
    request.session["slack_oauth_state"] = state
    params = {
        "client_id": SLACK_CLIENT_ID,
        "redirect_uri": SLACK_REDIRECT_URI,
        "state": state,
        "user_scope": SLACK_USER_SCOPES,
    }
    url = requests.Request("GET", SLACK_AUTH_URL, params=params).prepare().url
    return RedirectResponse(url)


@app.get("/callback")
def callback(request: Request, code: Optional[str] = None, state: Optional[str] = None):
    saved_state = request.session.get("oauth_state")
    if not code or not state or state != saved_state:
        raise HTTPException(status_code=400, detail="Invalid OAuth state")
    payload = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": SPOTIFY_REDIRECT_URI,
        "client_id": SPOTIFY_CLIENT_ID,
        "client_secret": SPOTIFY_CLIENT_SECRET,
    }
    response = requests.post(SPOTIFY_TOKEN_URL, data=payload, timeout=10)
    if response.status_code != 200:
        raise HTTPException(status_code=502, detail="Token exchange failed")
    data = response.json()
    access_token = data.get("access_token", "")
    refresh_token = data.get("refresh_token", "")
    expires_in = int(data.get("expires_in", 0))
    session_id = _get_session_id(request)
    _save_spotify_token(
        session_id,
        access_token,
        refresh_token,
        int(time.time()) + expires_in - 30,
    )
    return RedirectResponse("/")


@app.get("/slack/callback")
def slack_callback(request: Request, code: Optional[str] = None, state: Optional[str] = None):
    saved_state = request.session.get("slack_oauth_state")
    if not code or not state or state != saved_state:
        raise HTTPException(status_code=400, detail="Invalid Slack OAuth state")
    payload = {
        "code": code,
        "client_id": SLACK_CLIENT_ID,
        "client_secret": SLACK_CLIENT_SECRET,
        "redirect_uri": SLACK_REDIRECT_URI,
    }
    response = requests.post(SLACK_TOKEN_URL, data=payload, timeout=10)
    data = response.json()
    if response.status_code != 200 or not data.get("ok"):
        raise HTTPException(status_code=502, detail="Slack token exchange failed")
    authed_user = data.get("authed_user", {})
    user_token = authed_user.get("access_token", "")
    if not user_token:
        raise HTTPException(status_code=502, detail="Slack user token missing")
    session_id = _get_session_id(request)
    _save_slack_token(session_id, user_token)
    return RedirectResponse("/")


@app.post("/logout")
def logout(request: Request):
    session_id = _get_session_id(request)
    _delete_spotify_token(session_id)
    request.session.pop("oauth_state", None)
    return JSONResponse({"ok": True})


@app.post("/slack/logout")
def slack_logout(request: Request):
    session_id = _get_session_id(request)
    _delete_slack_token(session_id)
    request.session.pop("slack_oauth_state", None)
    _delete_sync_pref(session_id)
    _delete_last_status(session_id)
    return JSONResponse({"ok": True})


@app.get("/api/status-sync")
def get_status_sync(request: Request):
    session_id = _get_session_id(request)
    return JSONResponse(
        {
            "enabled": _get_sync_pref(session_id),
            "spotify_connected": _get_spotify_token(session_id) is not None,
            "slack_connected": _get_slack_token(session_id) is not None,
        }
    )


@app.post("/api/status-sync")
def set_status_sync(request: Request, enabled: bool = Body(..., embed=True)):
    session_id = _get_session_id(request)
    _set_sync_pref(session_id, enabled)
    slack_token = _get_slack_token(session_id)
    if not enabled and slack_token:
        _set_slack_status(slack_token, "", "")
        _set_last_status(session_id, "")
    return JSONResponse({"ok": True, "enabled": enabled})


@app.post("/api/sync-slack")
def sync_slack(
    request: Request,
    track: str = Body("", embed=True),
    artists: str = Body("", embed=True),
    is_playing: bool = Body(True, embed=True),
):
    session_id = _get_session_id(request)
    if not _get_sync_pref(session_id):
        return JSONResponse({"ok": True, "skipped": True})
    if not _get_spotify_token(session_id) or not _get_slack_token(session_id):
        raise HTTPException(status_code=400, detail="Missing connections")
    status_text = f"{track} - {artists}".strip(" -") if is_playing else ""
    last_text = _get_last_status(session_id)
    if status_text == last_text:
        return JSONResponse({"ok": True, "skipped": True})
    token = _get_slack_token(session_id)
    emoji = ":spotify:" if status_text else ""
    if not token:
        raise HTTPException(status_code=400, detail="Missing Slack token")
    _set_slack_status(token, status_text, emoji)
    _set_last_status(session_id, status_text)
    return JSONResponse({"ok": True, "status_text": status_text})


@app.get("/api/now-playing")
def now_playing(request: Request):
    session_id = _get_session_id(request)
    token_data = _get_spotify_token(session_id)
    if not token_data:
        raise HTTPException(status_code=401, detail="Not connected")
    if _token_is_expired(token_data):
        refreshed = _refresh_access_token(token_data.get("refresh_token", ""))
        token_data.update(refreshed)
        _save_spotify_token(
            session_id,
            token_data.get("access_token", ""),
            token_data.get("refresh_token", ""),
            int(token_data.get("expires_at", "0")),
        )
    headers = {"Authorization": f"Bearer {token_data['access_token']}"}
    response = requests.get(SPOTIFY_NOW_PLAYING_URL, headers=headers, timeout=10)
    if response.status_code == 204:
        return JSONResponse({"is_playing": False})
    if response.status_code == 401:
        _delete_spotify_token(session_id)
        raise HTTPException(status_code=401, detail="Token expired")
    if response.status_code != 200:
        raise HTTPException(status_code=502, detail="Spotify API error")
    data = response.json()
    item = data.get("item") or {}
    artists = ", ".join([a.get("name", "") for a in item.get("artists", [])])
    album = item.get("album", {})
    images = album.get("images", [])
    cover = images[0]["url"] if images else ""
    return JSONResponse(
        {
            "is_playing": data.get("is_playing", False),
            "track": item.get("name", ""),
            "artists": artists,
            "album": album.get("name", ""),
            "cover": cover,
            "progress_ms": data.get("progress_ms", 0),
            "duration_ms": item.get("duration_ms", 0),
        }
    )


def _get_sync_rows() -> list[Dict[str, str]]:
    rows = _db_fetchall(
        """
        SELECT s.session_id, s.access_token, s.refresh_token, s.expires_at,
               l.user_access_token, COALESCE(last.status_text, '') AS last_status
        FROM sync_prefs p
        JOIN spotify_tokens s ON s.session_id = p.session_id
        JOIN slack_tokens l ON l.session_id = p.session_id
        LEFT JOIN slack_last_status last ON last.session_id = p.session_id
        WHERE p.enabled = 1
        """
    )
    return [
        {
            "session_id": row["session_id"],
            "access_token": row["access_token"],
            "refresh_token": row["refresh_token"],
            "expires_at": str(row["expires_at"]),
            "user_access_token": row["user_access_token"],
            "last_status": row["last_status"],
        }
        for row in rows
    ]


def _sync_session(row: Dict[str, str]) -> None:
    session_id = row["session_id"]
    token_data = {
        "access_token": row["access_token"],
        "refresh_token": row["refresh_token"],
        "expires_at": row["expires_at"],
    }
    if _token_is_expired(token_data):
        refreshed = _refresh_access_token(token_data.get("refresh_token", ""))
        token_data.update(refreshed)
        _save_spotify_token(
            session_id,
            token_data.get("access_token", ""),
            token_data.get("refresh_token", ""),
            int(token_data.get("expires_at", "0")),
        )
    headers = {"Authorization": f"Bearer {token_data['access_token']}"}
    response = requests.get(SPOTIFY_NOW_PLAYING_URL, headers=headers, timeout=10)
    if response.status_code == 204:
        status_text = ""
    elif response.status_code == 401:
        _delete_spotify_token(session_id)
        return
    elif response.status_code != 200:
        return
    else:
        data = response.json()
        item = data.get("item") or {}
        artists = ", ".join([a.get("name", "") for a in item.get("artists", [])])
        status_text = f"{item.get('name', '')} - {artists}".strip(" -") if data.get("is_playing") else ""

    last_status = row.get("last_status", "")
    if status_text == last_status:
        return
    emoji = ":spotify:" if status_text else ""
    _set_slack_status(row["user_access_token"], status_text, emoji)
    _set_last_status(session_id, status_text)


def _sync_worker() -> None:
    while not SYNC_STOP_EVENT.is_set():
        for row in _get_sync_rows():
            try:
                _sync_session(row)
            except HTTPException:
                continue
            except requests.RequestException:
                continue
        SYNC_STOP_EVENT.wait(SYNC_INTERVAL_SEC)


@app.on_event("startup")
def _startup() -> None:
    _init_db()
    worker = threading.Thread(target=_sync_worker, daemon=True)
    worker.start()


@app.on_event("shutdown")
def _shutdown() -> None:
    SYNC_STOP_EVENT.set()
