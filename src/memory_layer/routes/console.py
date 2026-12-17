"""The console: a web app over the API, at /console.

Unlike the read-only inspector it can write (confirm, reject, close, edit metadata,
add, refresh the profile, revert, forget), but only through the normal endpoints with
the key the person types in, so every change is authorized and audited like any other
API call. The page itself holds no data.
"""

from importlib import resources

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response

router = APIRouter(tags=["console"], include_in_schema=False)

_FILES = {
    "index.html": "text/html; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
    "style.css": "text/css; charset=utf-8",
    "llms.txt": "text/plain; charset=utf-8",
}
# Same policy as the inspector: scripts only from this server, nothing inline, no
# framing, no outside requests, so memory text holding markup can't run.
_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; "
        "connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; "
        "frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


def _serve(name: str) -> Response:
    if name not in _FILES:
        raise HTTPException(404)
    body = resources.files("memory_layer.console").joinpath(name).read_bytes()
    return Response(body, media_type=_FILES[name], headers=_HEADERS)


@router.get("/console")
def console_page() -> Response:
    return _serve("index.html")


@router.get("/console/{name}")
def console_asset(name: str) -> Response:
    return _serve(name)
