# H2 — The local server answers only its own page

Read `README.md` in this folder first and follow its rules. Finding F1 in `docs/REVIEW.md`.

## Why

Localie's GUI is a web page served from `http://127.0.0.1:8765/` that calls `/api/...` on the same server. The
API can start paid model runs and write into game folders. Today it answers anyone who can reach the port: a
request with a foreign `Host` and `Origin` header reached a handler, and endpoints with an optional body accept
a bodyless POST, which any web page open in the user's browser can send to `127.0.0.1` without a preflight.

Three checks close this:
1. **Host**: only requests addressed to this machine by a local name are served (stops DNS rebinding).
2. **Origin**: an API request that carries an `Origin` header must come from the server's own page.
3. **Token**: the page gets a random token when it is served and sends it with every API call. Another site
   cannot read the page, so it cannot know the token.

## Files

- `localie/server/app.py` — a middleware, the token in the served page, `serve`
- `localie/server/static/app.js` — only the function `api` (and one constant above it)
- `tests/test_server_guard.py` — new

Do not change any endpoint, `index.html`, or any other file.

## Design

### `localie/server/app.py`

Imports to add: `hmac`, `os`, `secrets`, `from urllib.parse import urlsplit`.

Module level, after `app.mount(...)`:

```python
API_TOKEN = secrets.token_urlsafe(24)                 # new on every start; the page carries it to the API
LOCAL_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1"}
LOCAL_HOSTS |= {h.strip().lower() for h in os.environ.get("LOCALIE_ALLOWED_HOSTS", "").split(",") if h.strip()}


def _host_name(value: str) -> str:
    """'127.0.0.1:8765' -> '127.0.0.1'; '[::1]:8765' -> '[::1]'; lower case."""
```

`_host_name`: strip, lower; if it starts with `[`, return up to and including the first `]`; otherwise cut at
the last `:` only when what follows is all digits; return the result. An empty value returns `""`.

Middleware (registered with `@app.middleware("http")`, defined after the exception handler):

```python
@app.middleware("http")
async def _guard(request: Request, call_next):
    """Serve only this computer's own page: a local Host, and for the API the page's token and origin."""
```

Order of checks:
1. `host = _host_name(request.headers.get("host", ""))`; if `host not in LOCAL_HOSTS` → return
   `JSONResponse({"error": "Localie only answers requests made to this computer."}, status_code=400)`.
2. If `request.url.path.startswith("/api/")`:
   a. `origin = request.headers.get("origin")`; if it is set and `origin != "null"`: take
      `urlsplit(origin).hostname` (lower case, may be None; for an IPv6 origin wrap it back in brackets) and,
      if it is not in `LOCAL_HOSTS` (also accept the bare `::1` form), → 403
      `{"error": "This request did not come from the Localie page."}`. An `Origin` of the literal string
      `"null"` → 403 with the same message.
   b. `token = request.headers.get("x-localie-token", "")`; if not
      `hmac.compare_digest(token.encode(), API_TOKEN.encode())` → 403
      `{"error": "Reload the Localie page (its session token is missing or out of date)."}`.
3. `return await call_next(request)`.

`index()` (the `/` handler): after the asset-stamp loop, put the token into the page:

```python
    html = html.replace("</head>", f'  <meta name="localie-token" content="{API_TOKEN}">\n</head>', 1)
```

`serve(host=..., port=..., open_browser=...)`: before starting uvicorn, `LOCAL_HOSTS.add(host.lower())` so a
user who binds another address on purpose can still use the GUI.

Static files (`/static/...`) and `/` need the Host check only.

### `localie/server/static/app.js`

Above `async function api(`:

```js
const API_TOKEN = document.querySelector('meta[name="localie-token"]')?.content || '';
```

(The name `TOKEN` is already used further down for a regular expression: do not reuse it.)

In `api`, the headers become: always `'X-Localie-Token': API_TOKEN`, plus `'Content-Type': 'application/json'`
when there is a body:

```js
    method, headers: { 'X-Localie-Token': API_TOKEN, ...(body !== undefined ? { 'Content-Type': 'application/json' } : {}) },
```

When the response status is 403 and the error text mentions "session token", the thrown message stays the
server's text (it already tells the user to reload). No other change.

## Tests — `tests/test_server_guard.py`

No HTTP client library is installed: call the ASGI app directly. Put this helper in the test file:

```python
import asyncio
import json

from localie.server import app as server


def call(method: str, path: str, headers: dict | None = None, body: bytes = b"") -> tuple[int, bytes]:
    """One request straight into the ASGI app: (status, response body)."""
    hdrs = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {"type": "http", "method": method, "path": path, "raw_path": path.encode(), "query_string": b"",
             "headers": hdrs, "scheme": "http", "server": ("127.0.0.1", 8765), "client": ("127.0.0.1", 50000),
             "http_version": "1.1", "asgi": {"version": "3.0"}, "root_path": ""}
    sent: list[dict] = []
    done = False

    async def receive():
        nonlocal done
        if done:
            return {"type": "http.disconnect"}
        done = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        sent.append(message)

    asyncio.run(server.app(scope, receive, send))
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    return status, b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
```

`GOOD = {"Host": "127.0.0.1:8765"}` and `TOKEN = {"X-Localie-Token": server.API_TOKEN}`.

Tests and expected results (use `/api/meta`, a GET that needs no project):

1. `test_page_carries_the_token`: `call("GET", "/", GOOD)` → status 200 and the body contains
   `name="localie-token"` and `server.API_TOKEN`.
2. `test_api_needs_the_token`: `call("GET", "/api/meta", GOOD)` → 403; with `{**GOOD, **TOKEN}` → 200 and the
   body is JSON with a `"version"` key; with a wrong token → 403.
3. `test_foreign_host_is_refused`: `call("GET", "/api/meta", {"Host": "evil.example", **TOKEN})` → 400; also
   `call("GET", "/", {"Host": "evil.example"})` → 400.
4. `test_foreign_origin_is_refused`: `{**GOOD, **TOKEN, "Origin": "https://evil.example"}` → 403; the same with
   `"Origin": "null"` → 403.
5. `test_own_origin_is_accepted`: `{**GOOD, **TOKEN, "Origin": "http://127.0.0.1:8765"}` → 200; also with
   `"Host": "localhost:8765"` and `"Origin": "http://localhost:8765"` → 200.
6. `test_bodyless_post_without_token_does_nothing`: `call("POST", "/api/pick-file", GOOD)` → 403 (this endpoint
   would open a file dialog: the test proves the handler is not reached, so never call it with a valid token).
7. `test_host_name`: `server._host_name("127.0.0.1:8765") == "127.0.0.1"`, `"[::1]:8765"` → `"[::1]"`,
   `"LOCALHOST"` → `"localhost"`, `""` → `""`, `"example.com:80"` → `"example.com"`.
8. `test_static_needs_only_a_local_host`: `call("GET", "/static/app.js", GOOD)` → 200.

## Report

As the README says, plus: whether any existing code calls the HTTP API from outside the page (search the
project for `/api/`), because such a caller would now need the token.
