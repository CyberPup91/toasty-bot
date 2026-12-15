import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from pathlib import Path
from urllib.parse import urlencode

import aiohttp
import yaml
from aiohttp import web

from bot import config, db
from bot.redeems import redeem_config
from bot.rewards import (
    create_custom_reward,
    delete_custom_reward,
    list_manageable_rewards,
    reset_reward_stream_limit,
    update_custom_reward,
)

COOKIE_NAME = "toasty_bot_session"
SESSION_TTL = 7 * 86400  # 7 days
OAUTH_STATES: dict[str, float] = {}


def _get_signing_key() -> bytes:
    """Returns a stable HMAC signing key, auto-persisting one to .env if unset."""
    secret = config.WEB_SESSION_SECRET
    if not secret:
        secret = secrets.token_hex(32)
        config.WEB_SESSION_SECRET = secret
        config.update_env_file("WEB_SESSION_SECRET", secret)
    return secret.encode("utf-8")


def _encode_session(payload: dict) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("ascii")
    sig = hmac.new(_get_signing_key(), b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def _decode_session(cookie_val: str | None) -> dict | None:
    if not cookie_val or "." not in cookie_val:
        return None
    b64, sig = cookie_val.rsplit(".", 1)
    expected = hmac.new(
        _get_signing_key(), b64.encode("ascii"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(b64.encode("ascii")).decode("utf-8"))
    except Exception:
        return None

    if data.get("exp", 0) < time.time():
        return None
    if not config.is_allowed_to_manage_redeems(data.get("login", "")):
        return None
    return data


def _require_auth(request: web.Request) -> dict:
    session = _decode_session(request.cookies.get(COOKIE_NAME))
    if not session:
        raise web.HTTPUnauthorized(
            text=json.dumps({"ok": False, "error": "Not authenticated"}),
            content_type="application/json",
        )
    if request.method in ("POST", "PATCH", "DELETE"):
        csrf_header = request.headers.get("X-CSRF-Token", "")
        if not csrf_header or not hmac.compare_digest(
            csrf_header, session.get("csrf", "")
        ):
            raise web.HTTPForbidden(
                text=json.dumps({"ok": False, "error": "Invalid CSRF token"}),
                content_type="application/json",
            )
    return session


def _resolve_redirect_uri(request: web.Request) -> str:
    if config.WEB_REDIRECT_URI:
        return config.WEB_REDIRECT_URI
    proto = request.headers.get("X-Forwarded-Proto", request.scheme)
    host = request.headers.get("X-Forwarded-Host", request.host)
    return f"{proto}://{host}/auth/callback"


async def _fetch_live_streams_map(logins: list[str]) -> dict[str, dict]:
    """Queries Twitch Helix /streams in batches of 100 and maps lowercase login -> stream dict."""
    unique = list(
        dict.fromkeys(u.strip().lower().lstrip("@") for u in logins if u.strip())
    )
    if not unique or not config.CLIENT_ID:
        return {}

    token = (config.BOT_TOKEN or "").replace("oauth:", "")
    if not token:
        return {}

    headers = {
        "Client-ID": config.CLIENT_ID,
        "Authorization": f"Bearer {token}",
    }
    live_map: dict[str, dict] = {}
    async with aiohttp.ClientSession() as http:
        for i in range(0, len(unique), 100):
            batch = unique[i : i + 100]
            params = [("user_login", login) for login in batch]
            async with http.get(
                "https://api.twitch.tv/helix/streams", headers=headers, params=params
            ) as resp:
                if resp.status != 200:
                    continue
                for s in (await resp.json()).get("data", []):
                    live_map[s["user_login"].lower()] = s
    return live_map


def _get_historical_raiders() -> dict[str, int]:
    """Reads all past raiders and their total raid counts from SQLite."""
    try:
        db.cursor.execute(
            "SELECT raider_name, COUNT(*) FROM raids GROUP BY LOWER(raider_name)"
        )
        return {row[0].lower(): row[1] for row in db.cursor.fetchall() if row[0]}
    except Exception:
        return {}


# ------------------------------------------------------------
# Twitch OAuth Routes
# ------------------------------------------------------------


async def handle_index(request: web.Request) -> web.Response:
    session = _decode_session(request.cookies.get(COOKIE_NAME))
    if not session:
        return web.Response(text=LOGIN_HTML, content_type="text/html")

    html = (
        DASHBOARD_HTML.replace("__CSRF_TOKEN__", session["csrf"])
        .replace("__USER_LOGIN__", session["display_name"])
        .replace("__CHANNEL_NAME__", config.TARGET_CHANNEL)
    )
    return web.Response(text=html, content_type="text/html")


async def handle_login(request: web.Request) -> web.Response:
    if not config.CLIENT_ID or not config.CLIENT_SECRET:
        return web.Response(
            text="CLIENT_ID or CLIENT_SECRET missing in .env", status=500
        )

    now = time.time()
    for k, exp in list(OAUTH_STATES.items()):
        if exp < now:
            OAUTH_STATES.pop(k, None)

    state = secrets.token_urlsafe(24)
    OAUTH_STATES[state] = now + 600

    params = urlencode(
        {
            "client_id": config.CLIENT_ID,
            "redirect_uri": _resolve_redirect_uri(request),
            "response_type": "code",
            "state": state,
        }
    )
    raise web.HTTPFound(f"https://id.twitch.tv/oauth2/authorize?{params}")


async def handle_callback(request: web.Request) -> web.Response:
    error = request.query.get("error")
    if error:
        return web.Response(text=f"Twitch OAuth error: {error}", status=400)

    code = request.query.get("code", "")
    state = request.query.get("state", "")
    exp = OAUTH_STATES.pop(state, None)
    if not code or not exp or exp < time.time():
        return web.Response(
            text="Invalid or expired OAuth state. Try logging in again.", status=400
        )

    redirect_uri = _resolve_redirect_uri(request)
    async with aiohttp.ClientSession() as http:
        async with http.post(
            "https://id.twitch.tv/oauth2/token",
            data={
                "client_id": config.CLIENT_ID,
                "client_secret": config.CLIENT_SECRET,
                "code": code,
                "grant_type": "authorization_code",
                "redirect_uri": redirect_uri,
            },
        ) as resp:
            if resp.status != 200:
                body = await resp.text()
                return web.Response(
                    text=f"Token exchange failed ({resp.status}): {body}", status=400
                )
            token_data = await resp.json()

        user_token = token_data["access_token"]
        async with http.get(
            "https://api.twitch.tv/helix/users",
            headers={
                "Client-ID": config.CLIENT_ID,
                "Authorization": f"Bearer {user_token}",
            },
        ) as user_resp:
            if user_resp.status != 200:
                return web.Response(text="Failed to fetch Twitch profile.", status=400)
            users = (await user_resp.json()).get("data", [])
            if not users:
                return web.Response(text="No Twitch user returned.", status=400)
            user = users[0]

    login = (user.get("login") or "").lower()
    display_name = user.get("display_name") or login

    if not config.is_allowed_to_manage_redeems(login):
        return web.Response(
            text=f"Access denied: @{login} is not in REDEEMS_ALLOWED_USERS.",
            status=403,
        )

    session_cookie = _encode_session(
        {
            "login": login,
            "display_name": display_name,
            "csrf": secrets.token_hex(16),
            "exp": int(time.time()) + SESSION_TTL,
        }
    )

    is_secure = request.headers.get(
        "X-Forwarded-Proto", request.scheme
    ) == "https" or redirect_uri.startswith("https://")
    resp = web.HTTPFound("/")
    resp.set_cookie(
        COOKIE_NAME,
        session_cookie,
        max_age=SESSION_TTL,
        httponly=True,
        samesite="Lax",
        secure=is_secure,
        path="/",
    )
    raise resp


async def handle_logout(request: web.Request) -> web.Response:
    resp = web.HTTPFound("/")
    resp.del_cookie(COOKIE_NAME, path="/")
    raise resp


# ------------------------------------------------------------
# JSON API Endpoints
# ------------------------------------------------------------


async def api_status(request: web.Request) -> web.Response:
    _require_auth(request)
    stream_id = db.get_current_stream_id()
    raids = db.get_stream_raids(stream_id) if stream_id else []
    return web.json_response(
        {
            "ok": True,
            "channel": config.TARGET_CHANNEL,
            "bot": config.BOT_NICK,
            "stream_id": stream_id,
            "tonight_raids": [{"raider": r, "viewers": v} for r, v in raids],
            "redeems_count": len(redeem_config.rewards),
            "triggers_count": len(redeem_config.triggers),
        }
    )


# --- Custom Commands ---


async def api_commands_list(request: web.Request) -> web.Response:
    _require_auth(request)
    rows = db.get_all_custom_commands()
    return web.json_response(
        {
            "ok": True,
            "commands": [{"name": n, "response": r} for n, r in rows],
        }
    )


async def api_commands_save(request: web.Request) -> web.Response:
    _require_auth(request)
    body = await request.json()
    name = (body.get("name") or "").strip().lower().lstrip("$!")
    response = (body.get("response") or "").strip()
    if not name or not response:
        return web.json_response(
            {"ok": False, "error": "Command name and response required."}, status=400
        )
    db.upsert_custom_command(name, response)
    return web.json_response({"ok": True})


async def api_commands_delete(request: web.Request) -> web.Response:
    _require_auth(request)
    name = request.match_info["name"].strip().lower().lstrip("$!")
    db.delete_custom_command(name)
    return web.json_response({"ok": True})


# --- Auto-SO Friends ---


async def api_autoso_list(request: web.Request) -> web.Response:
    _require_auth(request)
    return web.json_response({"ok": True, "friends": db.get_auto_so_friends()})


async def api_autoso_add(request: web.Request) -> web.Response:
    session = _require_auth(request)
    body = await request.json()
    username = (body.get("username") or "").strip().lower().lstrip("@")
    if not username:
        return web.json_response(
            {"ok": False, "error": "Username required."}, status=400
        )
    db.add_auto_so_friend(username, session["login"])
    return web.json_response({"ok": True})


async def api_autoso_delete(request: web.Request) -> web.Response:
    _require_auth(request)
    username = request.match_info["username"].strip().lower().lstrip("@")
    db.remove_auto_so_friend(username)
    return web.json_response({"ok": True})


# --- redeems.yaml Editor & Visual Rule Builder ---


async def api_redeems_get(request: web.Request) -> web.Response:
    _require_auth(request)
    path = Path(config.REDEEMS_CONFIG_PATH)
    raw = path.read_text(encoding="utf-8") if path.exists() else ""
    try:
        parsed = yaml.safe_load(raw) or {}
    except yaml.YAMLError:
        parsed = {}
    if not isinstance(parsed, dict):
        parsed = {}
    return web.json_response(
        {
            "ok": True,
            "yaml": raw,
            "data": parsed,
            "rewards_count": len(redeem_config.rewards),
            "triggers_count": len(redeem_config.triggers),
        }
    )


async def api_redeems_save(request: web.Request) -> web.Response:
    _require_auth(request)
    body = await request.json()

    if "data" in body and isinstance(body["data"], dict):
        incoming = body["data"]
        rewards = incoming.get("rewards", [])
        triggers = incoming.get("triggers", [])

        for idx, tr in enumerate(triggers):
            pat = (tr.get("pattern") or "").strip()
            if not pat:
                return web.json_response(
                    {
                        "ok": False,
                        "error": f"Trigger #{idx + 1} is missing a regex pattern.",
                    },
                    status=400,
                )
            try:
                re.compile(pat)
            except re.error as e:
                return web.json_response(
                    {
                        "ok": False,
                        "error": f"Invalid regex in Trigger #{idx + 1} ({tr.get('label', '')}): {e}",
                    },
                    status=400,
                )

        doc = {
            "triggers": triggers,
            "rewards": rewards,
        }
        raw_yaml = yaml.safe_dump(doc, sort_keys=False, allow_unicode=True)
    else:
        raw_yaml = body.get("yaml", "")
        try:
            parsed = yaml.safe_load(raw_yaml)
            if parsed is not None and not isinstance(parsed, dict):
                return web.json_response(
                    {"ok": False, "error": "Top-level YAML must be a mapping."},
                    status=400,
                )
        except yaml.YAMLError as e:
            return web.json_response(
                {"ok": False, "error": f"YAML syntax error: {e}"}, status=400
            )

    path = Path(config.REDEEMS_CONFIG_PATH)
    path.write_text(raw_yaml, encoding="utf-8")
    r_count, t_count = redeem_config.reload()
    return web.json_response(
        {
            "ok": True,
            "yaml": raw_yaml,
            "message": f"Saved and reloaded ({r_count} rewards, {t_count} triggers).",
        }
    )


# --- Channel Point Rewards ---


async def api_rewards_list(request: web.Request) -> web.Response:
    _require_auth(request)
    rewards = await list_manageable_rewards()
    if rewards is None:
        return web.json_response(
            {
                "ok": False,
                "error": "Could not fetch rewards from Twitch (check BROADCASTER_TOKEN).",
            },
            status=502,
        )
    return web.json_response({"ok": True, "rewards": rewards})


async def api_rewards_create(request: web.Request) -> web.Response:
    _require_auth(request)
    body = await request.json()
    title = (body.get("title") or "").strip()[:45]
    cost = int(body.get("cost") or 0)
    if not title or cost < 1:
        return web.json_response(
            {"ok": False, "error": "Title and cost >= 1 required."}, status=400
        )

    payload: dict = {
        "title": title,
        "cost": cost,
        "prompt": (body.get("prompt") or "")[:200],
        "is_enabled": bool(body.get("is_enabled", True)),
        "is_paused": bool(body.get("is_paused", False)),
        "is_user_input_required": bool(body.get("is_user_input_required", False)),
        "should_redemptions_skip_request_queue": bool(
            body.get("should_redemptions_skip_request_queue", False)
        ),
    }
    color = (body.get("background_color") or "").strip()
    if color:
        payload["background_color"] = color if color.startswith("#") else f"#{color}"

    cd = int(body.get("global_cooldown_seconds") or 0)
    if cd > 0:
        payload["is_global_cooldown_enabled"] = True
        payload["global_cooldown_seconds"] = cd

    max_stream = int(body.get("max_per_stream") or 0)
    if max_stream > 0:
        payload["is_max_per_stream_enabled"] = True
        payload["max_per_stream"] = max_stream

    max_user = int(body.get("max_per_user_per_stream") or 0)
    if max_user > 0:
        payload["is_max_per_user_per_stream_enabled"] = True
        payload["max_per_user_per_stream"] = max_user

    ok, msg = await create_custom_reward(payload)
    return web.json_response({"ok": ok, "message": msg}, status=200 if ok else 400)


async def api_rewards_patch(request: web.Request) -> web.Response:
    _require_auth(request)
    reward_id = request.match_info["reward_id"]
    body = await request.json()
    title = body.pop("current_title", reward_id)
    ok, msg = await update_custom_reward(reward_id, title, body)
    return web.json_response({"ok": ok, "message": msg}, status=200 if ok else 400)


async def api_rewards_reset(request: web.Request) -> web.Response:
    _require_auth(request)
    reward_id = request.match_info["reward_id"]
    body = await request.json()
    title = body.get("title", reward_id)
    max_per_stream = int(body.get("max_per_stream") or 1)
    ok, msg = await reset_reward_stream_limit(reward_id, title, max_per_stream)
    return web.json_response({"ok": ok, "message": msg}, status=200 if ok else 400)


async def api_rewards_delete(request: web.Request) -> web.Response:
    _require_auth(request)
    reward_id = request.match_info["reward_id"]
    title = request.query.get("title", reward_id)
    ok, msg = await delete_custom_reward(reward_id, title)
    return web.json_response({"ok": ok, "message": msg}, status=200 if ok else 400)


# --- Raid Scouting ---


async def api_raids_live(request: web.Request) -> web.Response:
    _require_auth(request)
    extra = [
        u.strip().lower().lstrip("@")
        for u in (request.query.get("extra") or "").split()
        if u.strip()
    ]
    raid_counts = _get_historical_raiders()
    candidates = list(dict.fromkeys([*raid_counts.keys(), *extra]))

    if not candidates:
        return web.json_response({"ok": True, "items": []})

    live_map = await _fetch_live_streams_map(candidates)
    items = []
    for login in candidates:
        stream = live_map.get(login)
        if not stream:
            continue
        items.append(
            {
                "user": stream.get("user_login", login),
                "display_name": stream.get("user_name", login),
                "status": "Live",
                "game": stream.get("game_name") or "No Category",
                "title": stream.get("title") or "",
                "viewers": f"{stream.get('viewer_count', 0):,}",
                "viewer_num": stream.get("viewer_count", 0),
                "raids": str(raid_counts.get(login, 0)),
            }
        )

    items.sort(key=lambda x: (-int(x["raids"]), -x["viewer_num"]))
    return web.json_response({"ok": True, "items": items})


async def api_raids_check(request: web.Request) -> web.Response:
    _require_auth(request)
    target = (request.query.get("user") or "").strip().lower().lstrip("@")
    if not target:
        return web.json_response(
            {"ok": False, "error": "Username required."}, status=400
        )

    raid_counts = _get_historical_raiders()
    live_map = await _fetch_live_streams_map([target])
    stream = live_map.get(target)

    if stream:
        item = {
            "user": stream.get("user_login", target),
            "display_name": stream.get("user_name", target),
            "status": "Live",
            "game": stream.get("game_name") or "No Category",
            "title": stream.get("title") or "",
            "viewers": f"{stream.get('viewer_count', 0):,}",
            "raids": str(raid_counts.get(target, 0)),
        }
    else:
        item = {
            "user": target,
            "display_name": target,
            "status": "Offline",
            "game": "—",
            "title": "",
            "viewers": "—",
            "raids": str(raid_counts.get(target, 0)),
        }

    return web.json_response({"ok": True, "item": item})


# ------------------------------------------------------------
# Server Lifecycle
# ------------------------------------------------------------


def create_web_app() -> web.Application:
    app = web.Application()
    app.router.add_get("/", handle_index)
    app.router.add_get("/auth/login", handle_login)
    app.router.add_get("/auth/callback", handle_callback)
    app.router.add_get("/auth/logout", handle_logout)

    app.router.add_get("/api/status", api_status)

    app.router.add_get("/api/commands", api_commands_list)
    app.router.add_post("/api/commands", api_commands_save)
    app.router.add_delete("/api/commands/{name}", api_commands_delete)

    app.router.add_get("/api/autoso", api_autoso_list)
    app.router.add_post("/api/autoso", api_autoso_add)
    app.router.add_delete("/api/autoso/{username}", api_autoso_delete)

    app.router.add_get("/api/redeems", api_redeems_get)
    app.router.add_post("/api/redeems", api_redeems_save)

    app.router.add_get("/api/rewards", api_rewards_list)
    app.router.add_post("/api/rewards", api_rewards_create)
    app.router.add_patch("/api/rewards/{reward_id}", api_rewards_patch)
    app.router.add_post("/api/rewards/{reward_id}/reset", api_rewards_reset)
    app.router.add_delete("/api/rewards/{reward_id}", api_rewards_delete)

    app.router.add_get("/api/raids/live", api_raids_live)
    app.router.add_get("/api/raids/check", api_raids_check)
    return app


async def start_web_server() -> web.AppRunner | None:
    if not config.WEB_ENABLED:
        print("[WEB] Disabled via WEB_ENABLED=false.")
        return None

    app = create_web_app()
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, config.WEB_HOST, config.WEB_PORT)
    await site.start()
    print(
        f"[WEB] Config dashboard listening on http://{config.WEB_HOST}:{config.WEB_PORT}"
    )
    return runner


# ------------------------------------------------------------
# Embedded UI Templates (Raw strings prevent backslash mangling)
# ------------------------------------------------------------

LOGIN_HTML = r"""<!doctype html>
<html lang="en">
<head>
<link rel="icon" href="data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 100 100%22><text y=%22.9em%22 font-size=%2290%22>🍞</text></svg>" />
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Toasty Bot — Login</title>
<style>
  :root { --bg:#0d0e14; --card:#161824; --border:#272b3f; --text:#eef0f8; --muted:#9aa0b8; --twitch:#9146ff; --twitch-hover:#772ce8; }
  * { box-sizing: border-box; font-family: system-ui, -apple-system, sans-serif; }
  body { margin:0; min-height:100vh; display:grid; place-items:center; background:radial-gradient(circle at top,#191c2e,#0d0e14); color:var(--text); }
  .card { width:min(420px,92vw); background:var(--card); border:1px solid var(--border); border-radius:16px; padding:32px; text-align:center; box-shadow:0 20px 50px rgba(0,0,0,.45); }
  h1 { margin:0 0 8px; font-size:1.5rem; }
  p { margin:0 0 24px; color:var(--muted); font-size:.95rem; line-height:1.5; }
  a.btn { display:inline-flex; align-items:center; justify-content:center; gap:10px; width:100%; padding:13px 18px; border-radius:10px; background:var(--twitch); color:#fff; font-weight:600; text-decoration:none; transition:background .15s; }
  a.btn:hover { background:var(--twitch-hover); }
</style>
</head>
<body>
  <div class="card">
    <h1>🍞 Toasty Bot Dashboard</h1>
    <p>Sign in with an authorized Twitch moderator or broadcaster account to manage rewards, redemptions, and commands.</p>
    <a class="btn" href="/auth/login">Continue with Twitch</a>
  </div>
</body>
</html>
"""

DASHBOARD_HTML = r"""<!doctype html>
<html lang="en">
<head>
<link rel="icon" href="data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 100 100%22><text y=%22.9em%22 font-size=%2290%22>🍞</text></svg>" />
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Toasty Bot Dashboard</title>
<style>
  :root {
    --bg:#0d0e14; --panel:#161824; --panel-2:#1d2030; --border:#292d42;
    --text:#eef0f8; --muted:#9aa0b8; --accent:#9146ff; --accent-2:#d60270;
    --ok:#22c55e; --warn:#f59e0b; --danger:#ef4444;
  }
  * { box-sizing:border-box; font-family:system-ui,-apple-system,sans-serif; }
  body { margin:0; background:var(--bg); color:var(--text); }
  header { display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:12px; padding:16px 24px; background:var(--panel); border-bottom:1px solid var(--border); }
  header h1 { margin:0; font-size:1.15rem; display:flex; align-items:center; gap:10px; }
  .pill { font-size:.78rem; padding:3px 9px; border-radius:999px; background:var(--panel-2); border:1px solid var(--border); color:var(--muted); }
  .pill.live { color:#86efac; border-color:#166534; background:#052e16; }
  .user-bar { display:flex; align-items:center; gap:12px; font-size:.9rem; color:var(--muted); }
  .user-bar a { color:var(--text); text-decoration:none; padding:6px 12px; border:1px solid var(--border); border-radius:8px; }
  nav { display:flex; flex-wrap:wrap; gap:8px; padding:14px 24px 0; border-bottom:1px solid var(--border); background:var(--panel); }
  nav button { background:transparent; border:none; border-bottom:2px solid transparent; color:var(--muted); padding:10px 14px; font-size:.92rem; font-weight:600; cursor:pointer; }
  nav button.active { color:var(--text); border-bottom-color:var(--accent); }
  main { max-width:1100px; margin:24px auto; padding:0 20px 60px; }
  .tab { display:none; }
  .tab.active { display:block; }
  .card { background:var(--panel); border:1px solid var(--border); border-radius:12px; padding:18px; margin-bottom:18px; }
  .card h2 { margin:0 0 12px; font-size:1.05rem; }
  .row { display:flex; flex-wrap:wrap; gap:10px; align-items:center; }
  .actions-wrap { display:flex; flex-wrap:wrap; gap:6px; align-items:center; }
  .grid-2 { display:grid; grid-template-columns:repeat(auto-fit, minmax(220px, 1fr)); gap:10px; }
  .grid-3 { display:grid; grid-template-columns:repeat(auto-fit, minmax(170px, 1fr)); gap:10px; }
  .field { display:flex; flex-direction:column; gap:4px; }
  .field label { font-size:.78rem; color:var(--muted); font-weight:600; }
  input, textarea, select { background:var(--panel-2); border:1px solid var(--border); color:var(--text); border-radius:8px; padding:9px 12px; font-size:.9rem; }
  input:focus, textarea:focus, select:focus { outline:none; border-color:var(--accent); }
  textarea.code { width:100%; min-height:440px; font-family:ui-monospace,SFMono-Regular,Consolas,monospace; font-size:.86rem; line-height:1.45; }
  button.btn { background:var(--accent); color:#fff; border:none; border-radius:8px; padding:9px 14px; font-weight:600; font-size:.88rem; cursor:pointer; }
  button.btn:hover { filter:brightness(1.08); }
  button.btn.sec { background:var(--panel-2); border:1px solid var(--border); color:var(--text); }
  button.btn.warn { background:#92400e; }
  button.btn.danger { background:#991b1b; }
  button.btn.sm { padding:6px 10px; font-size:.8rem; }
  table { width:100%; border-collapse:collapse; font-size:.9rem; }
  th, td { text-align:left; padding:12px 10px; border-bottom:1px solid var(--border); vertical-align:middle; }
  tbody tr:last-child td { border-bottom:none; }
  th { color:var(--muted); font-weight:600; font-size:.8rem; text-transform:uppercase; letter-spacing:.04em; }
  .badge { display:inline-block; padding:3px 9px; border-radius:999px; font-size:.76rem; font-weight:600; }
  .badge.ok { background:#052e16; color:#86efac; border:1px solid #166534; }
  .badge.paused { background:#451a03; color:#fcd34d; border:1px solid #92400e; }
  .badge.off { background:#27272a; color:#a1a1aa; border:1px solid #3f3f46; }
  .swatch { display:inline-block; width:10px; height:10px; border-radius:3px; margin-right:7px; vertical-align:middle; border:1px solid rgba(255,255,255,.2); }
  .link { color:#c4b5fd; text-decoration:none; font-weight:600; }
  .link:hover { text-decoration:underline; }
  .rule-card { background:var(--panel-2); border:1px solid var(--border); border-radius:10px; padding:14px; margin-bottom:12px; }
  .rule-head { display:flex; justify-content:space-between; align-items:center; gap:8px; margin-bottom:10px; padding-bottom:8px; border-bottom:1px solid var(--border); }
  .tier-box { margin-top:10px; padding-top:10px; border-top:1px dashed var(--border); }
  .word-chip { display:inline-flex; align-items:center; gap:6px; padding:5px 10px; border-radius:999px; background:var(--panel); border:1px solid var(--border); font-size:.85rem; }
  .word-chip button { background:transparent; border:none; color:#f87171; font-weight:700; cursor:pointer; padding:0 2px; font-size:.95rem; line-height:1; }
  .toast { position:fixed; right:20px; bottom:20px; background:#1e2235; border:1px solid var(--accent); color:var(--text); padding:12px 16px; border-radius:10px; box-shadow:0 10px 30px rgba(0,0,0,.5); opacity:0; pointer-events:none; transition:opacity .2s; max-width:420px; z-index:999; }
  .toast.show { opacity:1; }
  .muted { color:var(--muted); font-size:.85rem; }
  .mono { font-family:ui-monospace,SFMono-Regular,Consolas,monospace; }
</style>
</head>
<body>
<header>
  <h1>🍞 Toasty Bot <span class="pill">#__CHANNEL_NAME__</span> <span id="streamPill" class="pill">Checking stream...</span></h1>
  <div class="user-bar">
    <span>Signed in as <strong>__USER_LOGIN__</strong></span>
    <a href="/auth/logout">Log out</a>
  </div>
</header>

<nav>
  <button class="active" data-tab="rewards">Channel Point Rewards</button>
  <button data-tab="redeems">redeems.yaml Rules</button>
  <button data-tab="commands">Custom $Commands</button>
  <button data-tab="autoso">Auto-SO Friends</button>
  <button data-tab="raids">Raid Scout & Tonight</button>
</nav>

<main>
  <!-- TAB 1: REWARDS -->
  <section id="tab-rewards" class="tab active">
    <div class="card">
      <h2>Create Bot-Owned Reward</h2>
      <div class="row">
        <input id="rwTitle" placeholder="Reward Title (max 45 chars)" maxlength="45" style="flex:2;min-width:200px" />
        <input id="rwCost" type="number" min="1" placeholder="Cost (pts)" style="width:120px" />
        <input id="rwCooldown" type="number" min="0" placeholder="Cooldown (s)" style="width:130px" />
        <input id="rwMaxStream" type="number" min="0" placeholder="Max/Stream" style="width:125px" />
        <input id="rwColor" type="color" value="#9147FF" title="Background Color" style="width:48px;padding:3px;height:38px" />
      </div>
      <div class="row" style="margin-top:10px">
        <input id="rwPrompt" placeholder="Optional prompt shown to viewers" maxlength="200" style="flex:1;min-width:240px" />
        <label class="muted"><input type="checkbox" id="rwInput" /> Require text input</label>
        <label class="muted"><input type="checkbox" id="rwSkipQ" /> Skip queue</label>
        <label class="muted"><input type="checkbox" id="rwPaused" /> Start paused</label>
        <button class="btn" id="btnCreateReward">Create Reward</button>
      </div>
    </div>

    <div class="card">
      <div class="row" style="justify-content:space-between;margin-bottom:10px">
        <h2 style="margin:0">Bot-Owned Rewards</h2>
        <button class="btn sec sm" id="btnRefreshRewards">Refresh</button>
      </div>
      <table>
        <thead>
          <tr><th>Title</th><th>Cost</th><th>Status</th><th>Limits</th><th>Actions</th></tr>
        </thead>
        <tbody id="rewardsBody"><tr><td colspan="5" class="muted">Loading...</td></tr></tbody>
      </table>
    </div>
  </section>

  <!-- TAB 2: REDEEMS.YAML (VISUAL RULE BUILDER + RAW YAML) -->
  <section id="tab-redeems" class="tab">
    <div class="card">
      <div class="row" style="justify-content:space-between">
        <div>
          <h2 style="margin:0">Redeem & Trigger Rules</h2>
          <span id="redeemStats" class="muted"></span>
        </div>
        <div class="row">
          <button class="btn sec sm" id="btnModeVisual">Visual Builder</button>
          <button class="btn sec sm" id="btnModeRaw">Raw YAML</button>
          <button class="btn sec" id="btnReloadRedeems">Reload Disk</button>
          <button class="btn" id="btnSaveRedeems">Save & Hot-Reload</button>
        </div>
      </div>
    </div>

    <div id="visualBuilderWrap">
      <!-- Channel Point Reward Rules -->
      <div class="card">
        <div class="row" style="justify-content:space-between;margin-bottom:12px">
          <h2 style="margin:0">Channel Point Reward Rules</h2>
          <button class="btn sec sm" id="btnAddRewardRule">+ Add Reward Rule</button>
        </div>
        <datalist id="knownRewardTitles"></datalist>
        <div id="rewardRulesList"></div>
      </div>

      <!-- Predefined "Good {word}" Word Bank -->
      <div class="card">
        <div class="row" style="justify-content:space-between;margin-bottom:8px">
          <div>
            <h2 style="margin:0">"Good {word}" Predefined Word Bank</h2>
            <span class="muted">Matches <span class="mono">good &lt;word&gt;</span>, <span class="mono">goodest &lt;word&gt;</span>, or standalone words from this list only.</span>
          </div>
        </div>
        <div class="row" style="margin-bottom:12px">
          <input id="goodWordInput" placeholder="Add word (e.g. bean, sprout, gremlin)..." style="width:280px" />
          <button class="btn sec sm" id="btnAddGoodWord">+ Add Word</button>
        </div>
        <div id="goodWordsWrap" class="row"></div>
      </div>

      <!-- Global Trigger Keyword Patterns -->
      <div class="card">
        <div class="row" style="justify-content:space-between;margin-bottom:12px">
          <div>
            <h2 style="margin:0">Trigger Keyword Patterns</h2>
            <span class="muted">Evaluated top-to-bottom for <span class="mono">type: timer</span> rewards. Keep specific multi-word patterns above generic ones.</span>
          </div>
          <button class="btn sec sm" id="btnAddTriggerRule">+ Add Trigger Pattern</button>
        </div>
        <div id="triggerRulesList"></div>
      </div>
    </div>

    <div id="rawYamlWrap" class="card" style="display:none">
      <h2 style="margin-bottom:8px">Raw redeems.yaml</h2>
      <textarea id="yamlEditor" class="code" spellcheck="false"></textarea>
    </div>
  </section>

  <!-- TAB 3: CUSTOM COMMANDS -->
  <section id="tab-commands" class="tab">
    <div class="card">
      <h2>Add or Update Custom Command</h2>
      <div class="row">
        <input id="cmdName" placeholder="$command (e.g. discord)" style="width:200px" />
        <input id="cmdResp" placeholder="Chat response text..." style="flex:1;min-width:260px" />
        <button class="btn" id="btnSaveCmd">Save Command</button>
      </div>
    </div>
    <div class="card">
      <h2>Active Custom Commands</h2>
      <table>
        <thead><tr><th>Trigger</th><th>Response</th><th style="width:150px">Actions</th></tr></thead>
        <tbody id="commandsBody"></tbody>
      </table>
    </div>
  </section>

  <!-- TAB 4: AUTO-SO -->
  <section id="tab-autoso" class="tab">
    <div class="card">
      <h2>Add Auto-Shoutout Friend</h2>
      <p class="muted" style="margin-top:0">Automatically sends an announcement shoutout on their first chat message each stream.</p>
      <div class="row">
        <input id="soUser" placeholder="@username" style="width:240px" />
        <button class="btn" id="btnAddAutoSo">Add Friend</button>
      </div>
    </div>
    <div class="card">
      <h2>Auto-Shoutout List</h2>
      <div id="autosoList" class="row"></div>
    </div>
  </section>

  <!-- TAB 5: RAIDS -->
  <section id="tab-raids" class="tab">
    <div class="card">
      <h2>Check Specific Raid Target</h2>
      <div class="row">
        <input id="raidCheckUser" placeholder="Twitch username..." style="width:240px" />
        <button class="btn" id="btnCheckRaidTarget">Check Live Status</button>
      </div>
      <div id="raidCheckWrap" style="margin-top:14px"></div>
    </div>

    <div class="card">
      <div class="row" style="justify-content:space-between;margin-bottom:10px">
        <h2 style="margin:0">Live Historical Raiders</h2>
        <div class="row">
          <input id="raidExtraUsers" placeholder="Optional extra usernames (space-separated)" style="width:270px" />
          <button class="btn sec sm" id="btnScanLiveRaiders">Scan Live Raiders</button>
        </div>
      </div>
      <div id="liveRaidersWrap" class="muted">Click "Scan Live Raiders" to check all past raiders.</div>
    </div>

    <div class="card">
      <h2>Tonight's Incoming Raids</h2>
      <div id="tonightRaidsWrap" class="muted">Loading...</div>
    </div>
  </section>
</main>

<div id="toast" class="toast"></div>

<script>
const CSRF = "__CSRF_TOKEN__";
let editorMode = "visual";
let redeemState = { rewards: [], triggers: [] };
let goodWords = ["boy", "boi", "girl", "gurl", "pet", "pup", "puppy", "dog", "doggo", "cat", "kitty", "kitten", "fox", "bunny", "critter", "creature"];

const GOOD_BANK_PREFIX = "\\b(?:good(?:est)?\\s+)?(?P<word>";
const GOOD_BANK_SUFFIX = ")\\b";
const LEGACY_STANDALONE_PREFIX = "\\b(?P<word>";

function toast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.classList.add("show");
  clearTimeout(window._toastTimer);
  window._toastTimer = setTimeout(() => el.classList.remove("show"), 3500);
}

async function api(url, opts = {}) {
  const headers = { "Content-Type": "application/json", "X-CSRF-Token": CSRF, ...(opts.headers || {}) };
  const res = await fetch(url, { ...opts, headers });
  if (res.status === 401) { location.reload(); return null; }
  return await res.json();
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, c => ({ "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;" }[c]));
}

document.querySelectorAll("nav button").forEach(btn => {
  btn.addEventListener("click", () => {
    document.querySelectorAll("nav button").forEach(b => b.classList.remove("active"));
    document.querySelectorAll(".tab").forEach(t => t.classList.remove("active"));
    btn.classList.add("active");
    document.getElementById("tab-" + btn.dataset.tab).classList.add("active");
  });
});

// --- Status & Tonight's Raids ---
async function loadStatus() {
  const data = await api("/api/status");
  if (!data) return;
  const pill = document.getElementById("streamPill");
  if (data.stream_id) {
    pill.textContent = "LIVE (" + data.stream_id + ")";
    pill.classList.add("live");
  } else {
    pill.textContent = "Offline";
    pill.classList.remove("live");
  }
  const raidsEl = document.getElementById("tonightRaidsWrap");
  if (!data.tonight_raids.length) {
    raidsEl.textContent = "No incoming raids recorded for the current stream ID.";
  } else {
    raidsEl.innerHTML = `<table>
      <thead><tr><th>Raider</th><th>Viewers</th><th>Channel</th></tr></thead>
      <tbody>${data.tonight_raids.map(r => `<tr>
        <td><strong>${esc(r.raider)}</strong></td>
        <td>${esc(r.viewers)}</td>
        <td><a class="link" href="https://twitch.tv/${encodeURIComponent(r.raider)}" target="_blank" rel="noopener">twitch.tv/${esc(r.raider)}</a></td>
      </tr>`).join("")}</tbody>
    </table>`;
  }
}

// --- Rewards ---
async function loadRewards() {
  const data = await api("/api/rewards");
  const tbody = document.getElementById("rewardsBody");
  if (!data || !data.ok) {
    tbody.innerHTML = `<tr><td colspan="5" class="muted">${esc(data?.error || "Failed to load")}</td></tr>`;
    return;
  }
  const dl = document.getElementById("knownRewardTitles");
  dl.innerHTML = data.rewards.map(r => `<option value="${esc(r.title)}"></option>`).join("");

  if (!data.rewards.length) {
    tbody.innerHTML = `<tr><td colspan="5" class="muted">No rewards owned by this bot's Client ID yet.</td></tr>`;
    return;
  }
  tbody.innerHTML = data.rewards.map(r => {
    const badge = r.is_paused
      ? `<span class="badge paused">Paused</span>`
      : (r.is_enabled ? `<span class="badge ok">Active</span>` : `<span class="badge off">Disabled</span>`);
    const sLim = r.max_per_stream_setting?.is_enabled ? `Stream: ${r.max_per_stream_setting.max_per_stream}` : "";
    const cd = r.global_cooldown_setting?.is_enabled ? `CD: ${r.global_cooldown_setting.global_cooldown_seconds}s` : "";
    const limits = [sLim, cd].filter(Boolean).join(" · ") || "None";
    const color = r.background_color || "#9147FF";
    const resetBtn = r.max_per_stream_setting?.is_enabled
      ? `<button class="btn sec sm" data-action="reset" data-id="${esc(r.id)}" data-title="${esc(r.title)}" data-max="${r.max_per_stream_setting.max_per_stream}">Reset Limit</button>`
      : "";
    return `<tr>
      <td><span class="swatch" style="background:${esc(color)}"></span><strong>${esc(r.title)}</strong>${r.prompt ? `<div class="muted">${esc(r.prompt)}</div>` : ""}</td>
      <td>${r.cost.toLocaleString()}</td>
      <td>${badge}</td>
      <td class="muted">${limits}</td>
      <td>
        <div class="actions-wrap">
          <button class="btn sec sm" data-action="toggle-pause" data-id="${esc(r.id)}" data-title="${esc(r.title)}" data-paused="${r.is_paused ? "1" : "0"}">${r.is_paused ? "Unpause" : "Pause"}</button>
          <button class="btn sec sm" data-action="cost" data-id="${esc(r.id)}" data-title="${esc(r.title)}" data-cost="${r.cost}">Cost</button>
          ${resetBtn}
          <button class="btn danger sm" data-action="delete" data-id="${esc(r.id)}" data-title="${esc(r.title)}">Delete</button>
        </div>
      </td>
    </tr>`;
  }).join("");
}

document.getElementById("rewardsBody").addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-action]");
  if (!btn) return;
  const { action, id, title, paused, cost, max } = btn.dataset;

  if (action === "toggle-pause") {
    await patchReward(id, title, { is_paused: paused !== "1" });
  } else if (action === "cost") {
    const next = prompt(`New point cost for "${title}":`, cost);
    if (!next) return;
    const val = parseInt(next, 10);
    if (val >= 1) await patchReward(id, title, { cost: val });
  } else if (action === "reset") {
    const data = await api(`/api/rewards/${encodeURIComponent(id)}/reset`, {
      method: "POST",
      body: JSON.stringify({ title, max_per_stream: Number(max || 1) }),
    });
    if (data) toast(data.message || data.error);
    if (data?.ok) loadRewards();
  } else if (action === "delete") {
    if (!confirm(`Permanently delete reward "${title}"?`)) return;
    const data = await api(`/api/rewards/${encodeURIComponent(id)}?title=${encodeURIComponent(title)}`, { method: "DELETE" });
    if (data) toast(data.message || data.error);
    if (data?.ok) loadRewards();
  }
});

async function patchReward(id, title, updates) {
  const data = await api(`/api/rewards/${encodeURIComponent(id)}`, {
    method: "PATCH",
    body: JSON.stringify({ current_title: title, ...updates }),
  });
  if (data) toast(data.message || data.error);
  if (data?.ok) loadRewards();
}

document.getElementById("btnCreateReward").addEventListener("click", async () => {
  const payload = {
    title: document.getElementById("rwTitle").value,
    cost: Number(document.getElementById("rwCost").value),
    prompt: document.getElementById("rwPrompt").value,
    global_cooldown_seconds: Number(document.getElementById("rwCooldown").value || 0),
    max_per_stream: Number(document.getElementById("rwMaxStream").value || 0),
    background_color: document.getElementById("rwColor").value,
    is_user_input_required: document.getElementById("rwInput").checked,
    should_redemptions_skip_request_queue: document.getElementById("rwSkipQ").checked,
    is_paused: document.getElementById("rwPaused").checked,
  };
  const data = await api("/api/rewards", { method: "POST", body: JSON.stringify(payload) });
  if (data) toast(data.message || data.error);
  if (data?.ok) {
    document.getElementById("rwTitle").value = "";
    loadRewards();
  }
});

document.getElementById("btnRefreshRewards").addEventListener("click", loadRewards);

// --- Visual Rule Builder & redeems.yaml (1:1 Schema) ---
function setEditorMode(mode) {
  editorMode = mode;
  document.getElementById("visualBuilderWrap").style.display = mode === "visual" ? "block" : "none";
  document.getElementById("rawYamlWrap").style.display = mode === "raw" ? "block" : "none";
  document.getElementById("btnModeVisual").style.borderColor = mode === "visual" ? "var(--accent)" : "var(--border)";
  document.getElementById("btnModeRaw").style.borderColor = mode === "raw" ? "var(--accent)" : "var(--border)";
}

document.getElementById("btnModeVisual").addEventListener("click", () => setEditorMode("visual"));
document.getElementById("btnModeRaw").addEventListener("click", () => setEditorMode("raw"));

function extractGoodWordsFromTriggers(triggers) {
  const remaining = [];
  let extracted = null;

  for (const tr of triggers) {
    const label = (tr.label || "").trim();
    const pat = (tr.pattern || "").trim();
    if (label === "Good {word}") {
      if (pat.startsWith(GOOD_BANK_PREFIX) && pat.endsWith(GOOD_BANK_SUFFIX)) {
        const inner = pat.slice(GOOD_BANK_PREFIX.length, -GOOD_BANK_SUFFIX.length);
        extracted = inner.split("|").map(w => w.trim().toLowerCase()).filter(Boolean);
        continue;
      }
      if (pat.startsWith(LEGACY_STANDALONE_PREFIX) && pat.endsWith(GOOD_BANK_SUFFIX) && !pat.includes("[")) {
        const inner = pat.slice(LEGACY_STANDALONE_PREFIX.length, -GOOD_BANK_SUFFIX.length);
        extracted = inner.split("|").map(w => w.trim().toLowerCase()).filter(Boolean);
        continue;
      }
      if (pat.includes("good(?:est)?") && pat.includes("[a-z")) {
        continue;
      }
    }
    remaining.push(tr);
  }

  if (extracted && extracted.length) {
    goodWords = Array.from(new Set(extracted));
  }
  return remaining;
}

function renderGoodWords() {
  const wrap = document.getElementById("goodWordsWrap");
  if (!goodWords.length) {
    wrap.innerHTML = `<span class="muted">No words in bank yet. Add one above.</span>`;
    return;
  }
  wrap.innerHTML = goodWords.map((w, i) => `
    <span class="word-chip">
      <span>${esc(w)}</span>
      <button type="button" data-del-word="${i}" title="Remove">×</button>
    </span>
  `).join("");
}

document.getElementById("goodWordsWrap").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-del-word]");
  if (!btn) return;
  goodWords.splice(Number(btn.dataset.delWord), 1);
  renderGoodWords();
});

function addGoodWordFromInput() {
  const inp = document.getElementById("goodWordInput");
  const raw = inp.value.trim().toLowerCase();
  if (!raw) return;
  const parts = raw.split(/[\s,]+/).map(w => w.replace(/[^a-z0-9'-]/g, "")).filter(Boolean);
  for (const w of parts) {
    if (!goodWords.includes(w)) goodWords.push(w);
  }
  inp.value = "";
  renderGoodWords();
}

document.getElementById("btnAddGoodWord").addEventListener("click", addGoodWordFromInput);
document.getElementById("goodWordInput").addEventListener("keydown", (e) => {
  if (e.key === "Enter") { e.preventDefault(); addGoodWordFromInput(); }
});

function renderVisualBuilder() {
  renderGoodWords();

  const rList = document.getElementById("rewardRulesList");
  const rewards = Array.isArray(redeemState.rewards) ? redeemState.rewards : [];

  if (!rewards.length) {
    rList.innerHTML = `<div class="muted">No reward rules configured yet. Click "+ Add Reward Rule" to create one.</div>`;
  } else {
    rList.innerHTML = rewards.map((rule, idx) => {
      const rType = (rule.type || "timer").toLowerCase();
      const trigOn = (rule.trigger_on || "fulfilled").toLowerCase();
      const tiers = rule.tier_durations || {};
      const isTimer = rType === "timer";

      return `<div class="rule-card" data-rtype="reward" data-idx="${idx}">
        <div class="rule-head">
          <strong>Reward Rule #${idx + 1} ${rule.match_title ? `— ${esc(rule.match_title)}` : ""}</strong>
          <button class="btn danger sm" data-remove-rule="reward" data-idx="${idx}">Remove</button>
        </div>

        <div class="grid-3">
          <div class="field">
            <label>Twitch Reward Title (match_title)</label>
            <input list="knownRewardTitles" data-k="match_title" value="${esc(rule.match_title || "")}" placeholder="Exact Twitch reward title" />
          </div>
          <div class="field">
            <label>Action Type (type)</label>
            <select data-k="type" data-role="type-toggle">
              <option value="timer" ${isTimer ? "selected" : ""}>timer (matches trigger keywords)</option>
              <option value="command" ${!isTimer ? "selected" : ""}>command (runs static command)</option>
            </select>
          </div>
          <div class="field">
            <label>Trigger Stage (trigger_on)</label>
            <select data-k="trigger_on">
              <option value="fulfilled" ${trigOn === "fulfilled" ? "selected" : ""}>fulfilled (on Complete / Skip-Queue)</option>
              <option value="add" ${trigOn === "add" ? "selected" : ""}>add (immediately on redeem)</option>
            </select>
          </div>
        </div>

        <div data-section="timer" style="display:${isTimer ? "block" : "none"};margin-top:10px">
          <div class="grid-3">
            <div class="field">
              <label>Command Prefix (command_prefix)</label>
              <input class="mono" data-k="command_prefix" value="${esc(rule.command_prefix || "$t")}" placeholder="$t or !time" />
            </div>
            <div class="field">
              <label>Fallback Label (fallback_label)</label>
              <input data-k="fallback_label" value="${esc(rule.fallback_label || "")}" placeholder="e.g. ASMR Trigger" />
            </div>
            <div class="field">
              <label>Default Duration Mins (optional)</label>
              <input type="number" step="any" min="0" data-k="duration_minutes" value="${esc(rule.duration_minutes ?? "")}" placeholder="Fallback if sub/non-sub unset" />
            </div>
          </div>

          <div class="grid-2" style="margin-top:10px">
            <div class="field">
              <label>Non-Sub Duration Minutes</label>
              <input type="number" step="any" min="0" data-k="non_sub_duration_minutes" value="${esc(rule.non_sub_duration_minutes ?? "")}" placeholder="e.g. 2" />
            </div>
            <div class="field">
              <label>Sub Duration Minutes (default for subs)</label>
              <input type="number" step="any" min="0" data-k="sub_duration_minutes" value="${esc(rule.sub_duration_minutes ?? "")}" placeholder="e.g. 4" />
            </div>
          </div>

          <div class="tier-box">
            <div class="muted" style="margin-bottom:6px">Optional Sub-Tier Duration Overrides in Minutes (leave blank to use Sub Duration above):</div>
            <div class="grid-3">
              <div class="field"><label>Tier 1 ("1000")</label><input type="number" step="any" min="0" data-tier="1000" value="${esc(tiers["1000"] ?? tiers[1000] ?? "")}" /></div>
              <div class="field"><label>Tier 2 ("2000")</label><input type="number" step="any" min="0" data-tier="2000" value="${esc(tiers["2000"] ?? tiers[2000] ?? "")}" /></div>
              <div class="field"><label>Tier 3 ("3000")</label><input type="number" step="any" min="0" data-tier="3000" value="${esc(tiers["3000"] ?? tiers[3000] ?? "")}" /></div>
            </div>
          </div>
        </div>

        <div data-section="command" style="display:${!isTimer ? "block" : "none"};margin-top:10px">
          <div class="field">
            <label>Chat Command Template (supports {user} and {input})</label>
            <input class="mono" data-k="command" value="${esc(rule.command || "")}" placeholder="e.g. !raffle {user}" />
          </div>
        </div>
      </div>`;
    }).join("");
  }

  const tList = document.getElementById("triggerRulesList");
  const triggers = Array.isArray(redeemState.triggers) ? redeemState.triggers : [];
  if (!triggers.length) {
    tList.innerHTML = `<div class="muted">No custom trigger patterns configured yet.</div>`;
  } else {
    tList.innerHTML = triggers.map((tr, idx) => `
      <div class="rule-card" data-rtype="trigger" data-idx="${idx}">
        <div class="rule-head">
          <strong>#${idx + 1} — ${esc(tr.label || "Untitled Trigger")}</strong>
          <div class="actions-wrap">
            <button class="btn sec sm" data-move-trigger="${idx}" data-dir="-1" ${idx === 0 ? "disabled" : ""} title="Move Up">↑</button>
            <button class="btn sec sm" data-move-trigger="${idx}" data-dir="1" ${idx === triggers.length - 1 ? "disabled" : ""} title="Move Down">↓</button>
            <button class="btn danger sm" data-remove-rule="trigger" data-idx="${idx}">Remove</button>
          </div>
        </div>
        <div class="grid-2">
          <div class="field">
            <label>Timer Display Label (label)</label>
            <input data-k="label" value="${esc(tr.label || "")}" placeholder="e.g. Mic Taps" />
          </div>
          <div class="field">
            <label>Regex Pattern (pattern, case-insensitive)</label>
            <input class="mono" data-k="pattern" value="${esc(tr.pattern || "")}" placeholder="e.g. \\b(mic\\s*)?tapp?(ing|s|ies|y)?\\b" />
          </div>
        </div>
      </div>
    `).join("");
  }
}

function escapeRegexLiteral(str) {
  return str.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function collectVisualState() {
  const rewards = [];
  document.querySelectorAll('#rewardRulesList .rule-card').forEach(card => {
    const idx = Number(card.dataset.idx);
    const prev = redeemState.rewards[idx] || {};
    const matchTitle = card.querySelector('[data-k="match_title"]').value.trim();
    const rType = card.querySelector('[data-k="type"]').value;
    const triggerOn = card.querySelector('[data-k="trigger_on"]').value;

    const entry = {
      match_title: matchTitle,
      type: rType,
      trigger_on: triggerOn,
    };

    if (rType === "timer") {
      const prefix = card.querySelector('[data-k="command_prefix"]').value.trim() || "$t";
      const fallback = card.querySelector('[data-k="fallback_label"]').value.trim();
      const dur = card.querySelector('[data-k="duration_minutes"]').value.trim();
      const nonSub = card.querySelector('[data-k="non_sub_duration_minutes"]').value.trim();
      const subDur = card.querySelector('[data-k="sub_duration_minutes"]').value.trim();

      entry.command_prefix = prefix;
      if (prev.sub_command_prefix) entry.sub_command_prefix = prev.sub_command_prefix;
      if (prev.non_sub_command_prefix) entry.non_sub_command_prefix = prev.non_sub_command_prefix;
      if (dur !== "") entry.duration_minutes = Number(dur);
      if (nonSub !== "") entry.non_sub_duration_minutes = Number(nonSub);
      if (subDur !== "") entry.sub_duration_minutes = Number(subDur);

      const tiers = {};
      card.querySelectorAll('[data-tier]').forEach(inp => {
        const v = inp.value.trim();
        if (v !== "") tiers[inp.dataset.tier] = Number(v);
      });
      if (Object.keys(tiers).length) entry.tier_durations = tiers;
      if (fallback) entry.fallback_label = fallback;
    } else {
      entry.command = card.querySelector('[data-k="command"]').value.trim();
    }

    rewards.push(entry);
  });

  const triggers = [];
  document.querySelectorAll('#triggerRulesList .rule-card').forEach(card => {
    const label = card.querySelector('[data-k="label"]').value.trim();
    const pattern = card.querySelector('[data-k="pattern"]').value.trim();
    triggers.push({ label, pattern });
  });

  redeemState = { rewards, triggers };

  const finalTriggers = [...triggers];
  if (goodWords.length) {
    const escaped = goodWords.map(escapeRegexLiteral);
    finalTriggers.push({
      label: "Good {word}",
      pattern: GOOD_BANK_PREFIX + escaped.join("|") + GOOD_BANK_SUFFIX,
    });
  }

  return { rewards, triggers: finalTriggers };
}

document.getElementById("visualBuilderWrap").addEventListener("change", (e) => {
  const sel = e.target.closest('select[data-role="type-toggle"]');
  if (!sel) return;
  const card = sel.closest(".rule-card");
  const isTimer = sel.value === "timer";
  card.querySelector('[data-section="timer"]').style.display = isTimer ? "block" : "none";
  card.querySelector('[data-section="command"]').style.display = !isTimer ? "block" : "none";
});

document.getElementById("visualBuilderWrap").addEventListener("click", (e) => {
  const rem = e.target.closest("button[data-remove-rule]");
  if (rem) {
    collectVisualState();
    const idx = Number(rem.dataset.idx);
    if (rem.dataset.removeRule === "reward") {
      redeemState.rewards.splice(idx, 1);
    } else {
      redeemState.triggers.splice(idx, 1);
    }
    renderVisualBuilder();
    return;
  }

  const mv = e.target.closest("button[data-move-trigger]");
  if (mv) {
    collectVisualState();
    const idx = Number(mv.dataset.moveTrigger);
    const dir = Number(mv.dataset.dir);
    const target = idx + dir;
    if (target >= 0 && target < redeemState.triggers.length) {
      const [item] = redeemState.triggers.splice(idx, 1);
      redeemState.triggers.splice(target, 0, item);
      renderVisualBuilder();
    }
  }
});

document.getElementById("btnAddRewardRule").addEventListener("click", () => {
  collectVisualState();
  redeemState.rewards.push({
    match_title: "",
    type: "timer",
    trigger_on: "fulfilled",
    command_prefix: "$t",
    non_sub_duration_minutes: 2,
    sub_duration_minutes: 2,
    fallback_label: "",
  });
  renderVisualBuilder();
});

document.getElementById("btnAddTriggerRule").addEventListener("click", () => {
  collectVisualState();
  redeemState.triggers.push({ label: "", pattern: "" });
  renderVisualBuilder();
});

async function loadRedeems() {
  const data = await api("/api/redeems");
  if (!data?.ok) return;
  document.getElementById("yamlEditor").value = data.yaml;
  document.getElementById("redeemStats").textContent = `${data.rewards_count} active rule(s), ${data.triggers_count} trigger(s)`;
  const parsed = data.data || {};
  const rawTriggers = Array.isArray(parsed.triggers) ? parsed.triggers : [];
  redeemState = {
    rewards: Array.isArray(parsed.rewards) ? parsed.rewards : [],
    triggers: extractGoodWordsFromTriggers(rawTriggers),
  };
  renderVisualBuilder();
}

document.getElementById("btnReloadRedeems").addEventListener("click", loadRedeems);
document.getElementById("btnSaveRedeems").addEventListener("click", async () => {
  const body = editorMode === "visual"
    ? { data: collectVisualState() }
    : { yaml: document.getElementById("yamlEditor").value };
  const data = await api("/api/redeems", { method: "POST", body: JSON.stringify(body) });
  if (data) toast(data.message || data.error);
  if (data?.ok) loadRedeems();
});

// --- Commands ---
async function loadCommands() {
  const data = await api("/api/commands");
  if (!data?.ok) return;
  const tbody = document.getElementById("commandsBody");
  if (!data.commands.length) {
    tbody.innerHTML = `<tr><td colspan="3" class="muted">No custom commands yet.</td></tr>`;
    return;
  }
  tbody.innerHTML = data.commands.map(c => `<tr>
    <td class="mono">$${esc(c.name)}</td>
    <td>${esc(c.response)}</td>
    <td>
      <div class="actions-wrap">
        <button class="btn sec sm" data-action="edit" data-name="${esc(c.name)}" data-resp="${esc(c.response)}">Edit</button>
        <button class="btn danger sm" data-action="delete" data-name="${esc(c.name)}">Delete</button>
      </div>
    </td>
  </tr>`).join("");
}

document.getElementById("commandsBody").addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-action]");
  if (!btn) return;
  const { action, name, resp } = btn.dataset;
  if (action === "edit") {
    document.getElementById("cmdName").value = name;
    document.getElementById("cmdResp").value = resp;
  } else if (action === "delete") {
    if (!confirm(`Delete $${name}?`)) return;
    const data = await api(`/api/commands/${encodeURIComponent(name)}`, { method: "DELETE" });
    if (data?.ok) { toast("Deleted $" + name); loadCommands(); }
  }
});

document.getElementById("btnSaveCmd").addEventListener("click", async () => {
  const name = document.getElementById("cmdName").value;
  const response = document.getElementById("cmdResp").value;
  const data = await api("/api/commands", { method: "POST", body: JSON.stringify({ name, response }) });
  if (data?.ok) {
    toast("Saved $" + name.replace(/^[$!]+/, ""));
    document.getElementById("cmdName").value = "";
    document.getElementById("cmdResp").value = "";
    loadCommands();
  } else if (data) {
    toast(data.error);
  }
});

// --- Auto-SO ---
async function loadAutoSo() {
  const data = await api("/api/autoso");
  if (!data?.ok) return;
  const wrap = document.getElementById("autosoList");
  if (!data.friends.length) {
    wrap.innerHTML = `<span class="muted">No auto-shoutout friends configured.</span>`;
    return;
  }
  wrap.innerHTML = data.friends.map(u => `
    <span class="pill" style="display:inline-flex;align-items:center;gap:8px;padding:6px 12px;color:var(--text)">
      @${esc(u)}
      <button class="btn danger sm" style="padding:2px 7px" data-user="${esc(u)}">×</button>
    </span>`).join("");
}

document.getElementById("autosoList").addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-user]");
  if (!btn) return;
  const username = btn.dataset.user;
  const data = await api(`/api/autoso/${encodeURIComponent(username)}`, { method: "DELETE" });
  if (data?.ok) { toast("Removed @" + username); loadAutoSo(); }
});

document.getElementById("btnAddAutoSo").addEventListener("click", async () => {
  const username = document.getElementById("soUser").value;
  const data = await api("/api/autoso", { method: "POST", body: JSON.stringify({ username }) });
  if (data?.ok) {
    toast("Added @" + username.replace(/^@+/, ""));
    document.getElementById("soUser").value = "";
    loadAutoSo();
  } else if (data) {
    toast(data.error);
  }
});

// --- Raids (Structured Tables) ---
function renderRaidersTable(items) {
  if (!items || !items.length) {
    return `<div class="muted">None of your past raiders (or extra targets) are currently live.</div>`;
  }
  return `<table>
    <thead>
      <tr><th>Streamer</th><th>Status</th><th>Category & Title</th><th>Viewers</th><th>Past Raids</th><th>Quick Actions</th></tr>
    </thead>
    <tbody>${items.map(it => {
      const isLive = it.status === "Live";
      const badge = isLive
        ? `<span class="badge ok">Live</span>`
        : `<span class="badge off">Offline</span>`;
      const detail = isLive
        ? `<strong>${esc(it.game)}</strong>${it.title ? `<div class="muted">${esc(it.title)}</div>` : ""}`
        : `<span class="muted">Offline</span>`;
      const label = it.display_name && it.display_name.toLowerCase() !== it.user.toLowerCase()
        ? `${esc(it.display_name)} <span class="muted">(@${esc(it.user)})</span>`
        : `@${esc(it.user)}`;
      return `<tr>
        <td><a class="link" href="https://twitch.tv/${encodeURIComponent(it.user)}" target="_blank" rel="noopener">${label}</a></td>
        <td>${badge}</td>
        <td>${detail}</td>
        <td>${esc(it.viewers)}</td>
        <td>${esc(it.raids)}</td>
        <td><div class="actions-wrap"><button class="btn sec sm" data-copy="/raid ${esc(it.user)}">Copy /raid</button></div></td>
      </tr>`;
    }).join("")}</tbody>
  </table>`;
}

document.getElementById("tab-raids").addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-copy]");
  if (!btn) return;
  try {
    await navigator.clipboard.writeText(btn.dataset.copy);
    toast("Copied: " + btn.dataset.copy);
  } catch {
    toast("Command: " + btn.dataset.copy);
  }
});

document.getElementById("btnCheckRaidTarget").addEventListener("click", async () => {
  const user = document.getElementById("raidCheckUser").value.trim();
  if (!user) return;
  const out = document.getElementById("raidCheckWrap");
  out.innerHTML = `<span class="muted">Checking...</span>`;
  const data = await api(`/api/raids/check?user=${encodeURIComponent(user)}`);
  if (data?.ok) {
    out.innerHTML = renderRaidersTable([data.item]);
  }
});

document.getElementById("btnScanLiveRaiders").addEventListener("click", async () => {
  const out = document.getElementById("liveRaidersWrap");
  const extra = document.getElementById("raidExtraUsers").value.trim();
  out.innerHTML = `<span class="muted">Scanning Twitch streams...</span>`;
  const data = await api(`/api/raids/live?extra=${encodeURIComponent(extra)}`);
  if (data?.ok) {
    out.innerHTML = renderRaidersTable(data.items);
  }
});

setEditorMode("visual");
loadStatus();
loadRewards();
loadRedeems();
loadCommands();
loadAutoSo();
</script>
</body>
</html>
"""
