"""The read-only inspector: a small web page over the API, at /inspect.

The page itself is public (it holds no data); everything it shows comes from normal
API reads made with the key the person types in, so it sees exactly what that key may
see. It only calls read endpoints. Searches are audited as ACCESS entries like any
other read; explain, history and profile views are not audited.
"""

from importlib import resources

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response

router = APIRouter(tags=["inspector"], include_in_schema=False)

_FILES = {
    "index.html": "text/html; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
    "style.css": "text/css; charset=utf-8",
}
# Scripts only from this server, nothing inline, no framing, no outside requests: a
# memory that contains markup can't run, and the page can't be embedded elsewhere.
_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; "
        "connect-src 'self'; img-src 'self'; base-uri 'none'; form-action 'none'; "
        "frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


def _serve(name: str) -> Response:
    if name not in _FILES:
        raise HTTPException(404)
    body = resources.files("memory_layer.inspector").joinpath(name).read_bytes()
    return Response(body, media_type=_FILES[name], headers=_HEADERS)


@router.get("/inspect")
def inspector_page() -> Response:
    return _serve("index.html")


@router.get("/inspect/{name}")
def inspector_asset(name: str) -> Response:
    return _serve(name)
