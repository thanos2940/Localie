# H3 — API models as a fallback: the calling module

Read `README.md` in this folder first and follow its rules. Finding D1 in `docs/REVIEW.md`; the owner's decision
is at the top of `docs/PLAN_engines.md`.

## Why

Localie translates through command-line agents (Antigravity, Claude Code, Gemini CLI). Two things stop them:
the CLI's safety filter refuses some lines, and quotas run out. The owner wants an API model to take over in
exactly those two cases. This handoff builds the module that calls an API model and reports the result in the
shape the runner already understands. **The orchestrator wires it into `server/runner.py`; you do not touch the
runner.**

## Files

- `localie/engines/__init__.py` — new (a docstring, nothing else)
- `localie/engines/api.py` — new
- `tests/test_engines_api.py` — new

Standard library only (`urllib.request`, `json`, `threading`, `http.server` in tests). No other file changes.

## Design — `localie/engines/api.py`

### Model names

An API model is written `api:<provider>:<model>`, for example `api:gemini:gemini-3.8-flash`,
`api:anthropic:claude-sonnet-5-5`, `api:openai:gpt-oss-120b`. Providers: `gemini`, `anthropic`, `openai`
(`openai` means any OpenAI-compatible chat-completions server, including local ones).

```python
PREFIX = "api:"
PROVIDERS = ("gemini", "anthropic", "openai")

def is_api(model: str | None) -> bool            # starts with "api:" (case-insensitive prefix)
def parse(model: str) -> tuple[str, str]         # ("gemini", "gemini-3.8-flash"); ValueError if malformed
```

`parse`: split into at most three parts on `:`; the provider is lower-cased and must be in `PROVIDERS`; the model
name is the rest (it may contain `:` and `/`, e.g. `api:openai:meta/llama-3:free`) and must not be empty.
`ValueError(f"not an API model name: {model!r} (expected api:<gemini|anthropic|openai>:<model>)")` otherwise.

### Keys and addresses

```python
def setting(name: str) -> str        # environment variable NAME, else localie.json "keys"[name.lower()], else ""
def key_for(provider: str) -> str    # GEMINI_API_KEY (or GOOGLE_API_KEY) | ANTHROPIC_API_KEY | OPENAI_API_KEY
def base_url(provider: str) -> str   # GEMINI_BASE_URL | ANTHROPIC_BASE_URL | OPENAI_BASE_URL, with defaults
def available(model: str) -> bool    # a well-formed name whose provider can be called
```

- `setting` reads `os.environ` first, then `localie.paths.load_config().get("keys", {})` with the lower-cased
  name (so `localie.json` may hold `{"keys": {"gemini_api_key": "...", "openai_base_url": "http://localhost:11434/v1"}}`).
  Values are stripped.
- Defaults for `base_url`: gemini `https://generativelanguage.googleapis.com`, anthropic `https://api.anthropic.com`,
  openai `https://api.openai.com/v1`. Trailing `/` removed.
- `available`: False for a malformed name; True when `key_for(provider)` is set; for `openai` also True when no
  key is set but `OPENAI_BASE_URL` is set (local servers need no key).

### The call

```python
@dataclass
class ApiReply:
    text: str = ""
    tokens_in: int = 0
    tokens_out: int = 0
    seconds: float = 0.0
    failure: str = ""        # "", "quota", "rate", "auth", "blocked", "error", "stopped"
    message: str = ""
    wait: float | None = None

def call(model: str, prompt: str, stop: threading.Event | None = None, timeout: float = 600.0) -> ApiReply
```

`call` never raises. It:
1. Parses the name (malformed → `ApiReply(failure="error", message=<the ValueError text>)`).
2. If `not available(model)` → `ApiReply(failure="auth", message=f"no API key for {provider}: set
   {NAME}_API_KEY or add it to localie.json under \"keys\"")`, with no network request.
3. If `stop` is set already → `ApiReply(failure="stopped")`.
4. Builds the request for the provider (below), sends it with `urllib.request.urlopen(req, timeout=timeout)`,
   measures `seconds`, parses the answer.
5. `urllib.error.HTTPError` → read the body (at most 4,000 characters, decode with `errors="replace"`),
   `failure = _classify(status, body)`, `message = f"HTTP {status}: {body[:300]}"`, `wait` from the `Retry-After`
   header when it is a number of seconds.
6. `urllib.error.URLError`, `TimeoutError`, `OSError`, `json.JSONDecodeError`, `KeyError`, `IndexError`, `TypeError`
   while sending or parsing → `failure="error"`, `message` = the exception text, at most 300 characters.
7. If `stop` is set when the answer arrives and the text is empty → `failure="stopped"`.

`_classify(status: int, body: str) -> str`:
- body (lower-cased) contains any of `"safety"`, `"content_filter"`, `"content policy"`, `"blocked"`,
  `"prohibited"` **and** status is 400 → `"blocked"`;
- 401 or 403 → `"auth"`;
- 429 → `"quota"` if the body contains any of `"quota"`, `"exhausted"`, `"billing"`, `"credit"`,
  `"insufficient"`, else `"rate"`;
- 500, 502, 503, 504, 529 → `"rate"`;
- anything else → `"error"`.

Maximum answer length: `MAX_OUTPUT_TOKENS = int(os.environ.get("LOCALIE_API_MAX_TOKENS", "16000"))`, read when
the module is imported.

#### Gemini

`POST {base}/v1beta/models/{model}:generateContent`, headers `Content-Type: application/json`,
`x-goog-api-key: <key>`. Body:

```json
{"contents": [{"role": "user", "parts": [{"text": "<prompt>"}]}],
 "safetySettings": [
   {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_NONE"},
   {"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_NONE"},
   {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "BLOCK_NONE"},
   {"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "BLOCK_NONE"}],
 "generationConfig": {"maxOutputTokens": 16000}}
```

(This is game dialogue being translated; the CLI's default filter refuses whole batches because of single
lines, which is the reason this fallback exists.)

Answer: text = the `text` of every part of `candidates[0].content.parts` joined; `tokens_in` =
`usageMetadata.promptTokenCount`, `tokens_out` = `usageMetadata.candidatesTokenCount` plus
`usageMetadata.thoughtsTokenCount` when present (missing fields count as 0). **Blocked** when
`promptFeedback.blockReason` is present, or there are no candidates, or `candidates[0].finishReason` is one of
`SAFETY`, `RECITATION`, `PROHIBITED_CONTENT`, `BLOCKLIST`, `SPII` and the text is empty: then
`failure="blocked"`, `message` = the reason. (A `MAX_TOKENS` finish with text is a normal reply: the runner asks
again for the lines that are missing.)

#### Anthropic

`POST {base}/v1/messages`, headers `Content-Type: application/json`, `x-api-key: <key>`,
`anthropic-version: 2023-06-01`. Body: `{"model": "<model>", "max_tokens": 16000,
"messages": [{"role": "user", "content": "<prompt>"}]}`.

Answer: text = the `text` of every block of `content` whose `type` is `"text"`, joined; `tokens_in` =
`usage.input_tokens` + `usage.cache_read_input_tokens` + `usage.cache_creation_input_tokens` (missing = 0);
`tokens_out` = `usage.output_tokens`. **Blocked** when `stop_reason == "refusal"`.

#### OpenAI-compatible

`POST {base}/chat/completions`, headers `Content-Type: application/json` and, when a key is set,
`Authorization: Bearer <key>`. Body: `{"model": "<model>", "messages": [{"role": "user", "content": "<prompt>"}],
"max_tokens": 16000}`.

Answer: text = `choices[0].message.content` (None → `""`); `tokens_in` = `usage.prompt_tokens`, `tokens_out` =
`usage.completion_tokens` (missing = 0). **Blocked** when `choices[0].finish_reason == "content_filter"`.

### Never log or return a key

No key may appear in `message`, in an exception text you pass on, or anywhere else. For Gemini the key is sent
in a header (not in the URL) for that reason. Before putting an HTTP error body or exception text into
`message`, replace every occurrence of the key (when it is non-empty) with `"***"`.

## Tests — `tests/test_engines_api.py`

A fake server in the test file: `http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)` in a daemon thread;
`Handler.do_POST` records `(path, headers, json body)` in a list and answers with the status, headers and JSON
body the test queued. A pytest fixture starts it, yields `(base_url, recorded, queue)`, and shuts it down. Point
the module at it with `monkeypatch.setenv("GEMINI_BASE_URL", base_url)` (and the other two), and set keys with
`monkeypatch.setenv("GEMINI_API_KEY", "k-gem")`, etc. Use `monkeypatch.delenv(..., raising=False)` for keys a
test needs absent, and `monkeypatch.setattr("localie.paths.load_config", lambda: {})` so the developer's own
`localie.json` cannot leak into tests (`setting` must call `localie.paths.load_config` through the module —
`from .. import paths` then `paths.load_config()` — so this patch works).

Tests and expected results:

1. `test_parse_and_is_api`: `parse("api:gemini:gemini-3.8-flash") == ("gemini", "gemini-3.8-flash")`;
   `parse("API:OpenAI:meta/llama-3:free") == ("openai", "meta/llama-3:free")`; `ValueError` for `"gemini-3.8-flash"`,
   `"api:foo:x"`, `"api:gemini:"`; `is_api("api:gemini:x")` True, `is_api("gemini-3.8-flash")` False,
   `is_api(None)` False.
2. `test_available`: no keys → `available("api:gemini:x")` False; with `GEMINI_API_KEY` → True; `GOOGLE_API_KEY`
   alone → True; `api:openai:x` with no key and no `OPENAI_BASE_URL` → False; with only `OPENAI_BASE_URL` → True;
   a key in `load_config()["keys"]["anthropic_api_key"]` (patch `load_config`) → `available("api:anthropic:x")` True.
3. `test_gemini_success`: queue `{"candidates": [{"content": {"parts": [{"text": "1| Γειά"}, {"text": "\n2| Κόσμε"}]},
   "finishReason": "STOP"}], "usageMetadata": {"promptTokenCount": 120, "candidatesTokenCount": 30,
   "thoughtsTokenCount": 5}}` → `text == "1| Γειά\n2| Κόσμε"`, `tokens_in == 120`, `tokens_out == 35`,
   `failure == ""`. The recorded request: path `/v1beta/models/gemini-3.8-flash:generateContent`, header
   `x-goog-api-key` equals the key, the body has four `safetySettings` all with threshold `BLOCK_NONE`, and the
   prompt is in `contents[0].parts[0].text`. The key does not appear in the recorded path.
4. `test_gemini_blocked`: `{"promptFeedback": {"blockReason": "SAFETY"}}` → `failure == "blocked"`; and
   `{"candidates": [{"finishReason": "SAFETY"}]}` → `failure == "blocked"`.
5. `test_anthropic_success_and_refusal`: `{"content": [{"type": "text", "text": "1| Γειά"}], "stop_reason":
   "end_turn", "usage": {"input_tokens": 100, "output_tokens": 20, "cache_read_input_tokens": 50}}` → text,
   `tokens_in == 150`, `tokens_out == 20`; request path `/v1/messages`, headers `x-api-key` and
   `anthropic-version: 2023-06-01`, body `max_tokens == 16000`. A reply with `"stop_reason": "refusal"` →
   `failure == "blocked"`.
6. `test_openai_success_filter_and_no_key`: `{"choices": [{"message": {"content": "1| Γειά"}, "finish_reason":
   "stop"}], "usage": {"prompt_tokens": 90, "completion_tokens": 10}}` → text and tokens; request path
   `/chat/completions` (the base URL given to the module is `base_url` itself), header `Authorization: Bearer
   k-oai`. With `finish_reason: "content_filter"` → `blocked`. With no key but `OPENAI_BASE_URL` set → the call
   succeeds and the request has no `Authorization` header.
7. `test_http_errors`: status 429 with body `{"error": {"message": "Quota exceeded for this project"}}` and header
   `Retry-After: 37` → `failure == "quota"`, `wait == 37.0`; 429 with body `{"error": "slow down"}` → `"rate"`;
   401 → `"auth"`; 503 → `"rate"`; 400 with body mentioning `safety` → `"blocked"`; 404 → `"error"`.
8. `test_no_key_makes_no_request`: no key → `call("api:gemini:x", "hi")` has `failure == "auth"`, the message
   names `GEMINI_API_KEY`, and the fake server recorded nothing.
9. `test_key_never_in_message`: a 400 whose body echoes the key (`{"error": "bad key k-gem"}`) → `"k-gem"` is not
   in `reply.message`.
10. `test_stop_and_network_error`: `stop` already set → `failure == "stopped"`, nothing recorded; a base URL that
    nothing listens on (`http://127.0.0.1:9`) with `timeout=2` → `failure == "error"`, no exception.
11. `test_malformed_name`: `call("gemini-3.8-flash", "hi").failure == "error"`.

## Report

As the README says, plus: anything in the three providers' request or answer shapes you were unsure about
(the orchestrator cannot test against the real services yet: no key is installed).
