import os
import time
import secrets
from typing import Dict, Optional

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

TOKENS: Dict[str, Dict[str, str]] = {}
SLACK_TOKENS: Dict[str, Dict[str, str]] = {}
SYNC_PREFS: Dict[str, bool] = {}
SLACK_LAST_STATUS: Dict[str, str] = {}

app = FastAPI()
app.add_middleware(SessionMiddleware, secret_key=SESSION_SECRET, https_only=False)

app.mount("/static", StaticFiles(directory="static"), name="static")
templates = Jinja2Templates(directory="templates")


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
    is_connected = session_id in TOKENS
    slack_connected = session_id in SLACK_TOKENS
    sync_enabled = SYNC_PREFS.get(session_id, False)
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
    TOKENS[session_id] = {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "expires_at": str(int(time.time()) + expires_in - 30),
    }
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
    SLACK_TOKENS[session_id] = {
        "user_access_token": user_token,
    }
    return RedirectResponse("/")


@app.post("/logout")
def logout(request: Request):
    session_id = _get_session_id(request)
    TOKENS.pop(session_id, None)
    request.session.pop("oauth_state", None)
    return JSONResponse({"ok": True})


@app.post("/slack/logout")
def slack_logout(request: Request):
    session_id = _get_session_id(request)
    SLACK_TOKENS.pop(session_id, None)
    request.session.pop("slack_oauth_state", None)
    SYNC_PREFS.pop(session_id, None)
    SLACK_LAST_STATUS.pop(session_id, None)
    return JSONResponse({"ok": True})


@app.get("/api/status-sync")
def get_status_sync(request: Request):
    session_id = _get_session_id(request)
    return JSONResponse(
        {
            "enabled": SYNC_PREFS.get(session_id, False),
            "spotify_connected": session_id in TOKENS,
            "slack_connected": session_id in SLACK_TOKENS,
        }
    )


@app.post("/api/status-sync")
def set_status_sync(request: Request, enabled: bool = Body(..., embed=True)):
    session_id = _get_session_id(request)
    SYNC_PREFS[session_id] = enabled
    if not enabled and session_id in SLACK_TOKENS:
        token = SLACK_TOKENS[session_id]["user_access_token"]
        _set_slack_status(token, "", "")
        SLACK_LAST_STATUS[session_id] = ""
    return JSONResponse({"ok": True, "enabled": enabled})


@app.post("/api/sync-slack")
def sync_slack(
    request: Request,
    track: str = Body("", embed=True),
    artists: str = Body("", embed=True),
    is_playing: bool = Body(True, embed=True),
):
    session_id = _get_session_id(request)
    if not SYNC_PREFS.get(session_id, False):
        return JSONResponse({"ok": True, "skipped": True})
    if session_id not in TOKENS or session_id not in SLACK_TOKENS:
        raise HTTPException(status_code=400, detail="Missing connections")
    status_text = f"{track} - {artists}".strip(" -") if is_playing else ""
    last_text = SLACK_LAST_STATUS.get(session_id, "")
    if status_text == last_text:
        return JSONResponse({"ok": True, "skipped": True})
    token = SLACK_TOKENS[session_id]["user_access_token"]
    emoji = ":spotify:" if status_text else ""
    _set_slack_status(token, status_text, emoji)
    SLACK_LAST_STATUS[session_id] = status_text
    return JSONResponse({"ok": True, "status_text": status_text})


@app.get("/api/now-playing")
def now_playing(request: Request):
    session_id = _get_session_id(request)
    token_data = TOKENS.get(session_id)
    if not token_data:
        raise HTTPException(status_code=401, detail="Not connected")
    if _token_is_expired(token_data):
        refreshed = _refresh_access_token(token_data.get("refresh_token", ""))
        token_data.update(refreshed)
    headers = {"Authorization": f"Bearer {token_data['access_token']}"}
    response = requests.get(SPOTIFY_NOW_PLAYING_URL, headers=headers, timeout=10)
    if response.status_code == 204:
        return JSONResponse({"is_playing": False})
    if response.status_code == 401:
        TOKENS.pop(session_id, None)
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
