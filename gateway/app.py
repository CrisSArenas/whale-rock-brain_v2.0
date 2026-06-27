"""V3 gateway — email-gated portal in front of the V1 and V2 dashboards.

Responsibilities
----------------
1. Email-only access gate. The allowlist lives ONLY in the ALLOWED_EMAILS env
   secret (server-side) and is never sent to the browser.
2. A landing page with two cards: Version 1 and Version 2.
3. A reverse proxy that forwards /v1/* and /v2/* to the two real dashboards,
   which run as separate child processes on 127.0.0.1:8001 / :8002.

The session is a signed, HttpOnly cookie (Starlette SessionMiddleware). Every
protected route checks it, so hitting /v1 or /v2 without logging in is rejected.
"""
from __future__ import annotations

import os
from pathlib import Path

import httpx
from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware


# --- Configuration (all from the environment; nothing secret is hard-coded) ---

BASE_DIR = Path(__file__).resolve().parent
TEMPLATES = Jinja2Templates(directory=str(BASE_DIR / "templates"))

# A long, random string. Rotating it logs everyone out (that's fine).
SESSION_SECRET = os.environ.get("SESSION_SECRET", "dev-only-insecure-secret-change-me")

# Comma-separated allowlist, e.g. "a@x.com,b@y.com". Server-side only.
_RAW_ALLOWED = os.environ.get("ALLOWED_EMAILS", "")
ALLOWED_EMAILS: set[str] = {
    e.strip().lower() for e in _RAW_ALLOWED.split(",") if e.strip()
}

# Secure cookie requires HTTPS. Azure ingress is HTTPS; local dev is plain HTTP,
# so allow opting out with COOKIE_SECURE=false for localhost testing.
COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "true").lower() != "false"

# Upstream child dashboards.
UPSTREAMS = {
    "v1": os.environ.get("V1_UPSTREAM", "http://127.0.0.1:8001"),
    "v2": os.environ.get("V2_UPSTREAM", "http://127.0.0.1:8002"),
}

# Headers we must not blindly forward/return (hop-by-hop or recomputed).
_DROP_REQUEST_HEADERS = {"host", "content-length", "connection"}
_DROP_RESPONSE_HEADERS = {
    "content-encoding",
    "content-length",
    "transfer-encoding",
    "connection",
    "keep-alive",
    "content-type",  # re-set via media_type to avoid a duplicate header
}


app = FastAPI(title="Whale Rock Brain — Portal", docs_url=None, redoc_url=None)
app.add_middleware(
    SessionMiddleware,
    secret_key=SESSION_SECRET,
    https_only=COOKIE_SECURE,
    same_site="lax",
    max_age=60 * 60 * 8,  # 8-hour session
)

# One shared client. Long timeout because /api/refresh runs the LLM pipeline.
_client = httpx.AsyncClient(timeout=httpx.Timeout(600.0, connect=10.0))


@app.on_event("shutdown")
async def _close_client() -> None:
    await _client.aclose()


# --- Auth helpers -------------------------------------------------------------

def _current_email(request: Request) -> str | None:
    return request.session.get("email")


# --- Public routes ------------------------------------------------------------

@app.get("/health", include_in_schema=False)
async def health() -> dict:
    """Unauthenticated liveness probe for Azure."""
    return {"status": "ok", "allowlist_size": len(ALLOWED_EMAILS)}


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
async def login_page(request: Request) -> Response:
    if _current_email(request):
        return RedirectResponse("/home", status_code=303)
    return TEMPLATES.TemplateResponse(request, "login.html", {"error": None})


@app.post("/auth/login", include_in_schema=False)
async def login(request: Request, email: str = Form(...)) -> Response:
    normalized = email.strip().lower()
    if normalized in ALLOWED_EMAILS:
        request.session["email"] = normalized
        return RedirectResponse("/home", status_code=303)
    # Generic message — never reveal which emails are on the list.
    return TEMPLATES.TemplateResponse(
        request,
        "login.html",
        {"error": "This email is not authorized for access."},
        status_code=401,
    )


@app.post("/auth/logout", include_in_schema=False)
async def logout(request: Request) -> Response:
    request.session.clear()
    return RedirectResponse("/", status_code=303)


@app.get("/home", response_class=HTMLResponse, include_in_schema=False)
async def home(request: Request) -> Response:
    email = _current_email(request)
    if not email:
        return RedirectResponse("/", status_code=303)
    return TEMPLATES.TemplateResponse(request, "home.html", {"email": email})


# --- Reverse proxy ------------------------------------------------------------

async def _proxy(request: Request, version: str, path: str) -> Response:
    if not _current_email(request):
        # API/XHR calls want JSON; document navigations want the login page.
        if path.startswith("api/") or path == "api":
            raise HTTPException(status_code=401, detail="Not authenticated.")
        return RedirectResponse("/", status_code=303)

    upstream = UPSTREAMS[version]
    url = f"{upstream}/{path}"

    fwd_headers = {
        k: v for k, v in request.headers.items()
        if k.lower() not in _DROP_REQUEST_HEADERS
    }
    body = await request.body()

    try:
        upstream_resp = await _client.request(
            request.method,
            url,
            params=request.query_params,
            headers=fwd_headers,
            content=body,
        )
    except httpx.RequestError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Upstream {version} unavailable: {exc!s}",
        )

    resp_headers = {
        k: v for k, v in upstream_resp.headers.items()
        if k.lower() not in _DROP_RESPONSE_HEADERS
    }
    return Response(
        content=upstream_resp.content,
        status_code=upstream_resp.status_code,
        headers=resp_headers,
        media_type=upstream_resp.headers.get("content-type"),
    )


# Bare /v1 and /v2 → normalize to the trailing-slash form the base href expects.
@app.get("/v1", include_in_schema=False)
async def v1_root() -> Response:
    return RedirectResponse("/v1/", status_code=307)


@app.get("/v2", include_in_schema=False)
async def v2_root() -> Response:
    return RedirectResponse("/v2/", status_code=307)


_PROXY_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]


@app.api_route("/v1/{path:path}", methods=_PROXY_METHODS, include_in_schema=False)
async def proxy_v1(request: Request, path: str) -> Response:
    return await _proxy(request, "v1", path)


@app.api_route("/v2/{path:path}", methods=_PROXY_METHODS, include_in_schema=False)
async def proxy_v2(request: Request, path: str) -> Response:
    return await _proxy(request, "v2", path)
