# Plan: model providers, token cost and budgets

> **Owner's decision (2026-11-16): command-line agents stay the main path.** An API model is used only as a
> fallback, in two cases: the CLI's safety filter refused lines, or every configured CLI model is out of quota.
> A project setting "CLI only" switches the fallback off. So the first step is not the provider rewrite below but
> a small addition, described here; sections 1–5 remain the longer-term design.
>
> **API fallback (being built, `handoffs/H3_api_fallback.md`):**
> - A project setting `api_fallbacks`: a comma-separated list of `api:<provider>:<model>` entries, provider one of
>   `gemini`, `anthropic`, `openai` (any OpenAI-compatible server, including local ones). The runner appends them
>   after the CLI model and its CLI fallbacks, so `_pick` reaches them only while all CLI models are paused.
> - On a safety refusal the refused lines go to the first available API model right after the one retry, before
>   any splitting. The Gemini API call asks for no safety blocking (`BLOCK_NONE` thresholds), which is the reason
>   this path can succeed where the CLI could not.
> - Keys come from the environment (`GEMINI_API_KEY`, `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `OPENAI_BASE_URL`) or
>   from `localie.json` (`"keys": {...}`, already ignored by git). A missing or rejected key pauses that one model
>   for a day with a log line; it never stops the run.
> - `cli_only: true` in the project settings removes every `api:` entry.
> - Not tested against a real provider until a key exists on this machine: the tests use a local fake server.

Findings: D1–D4 in `REVIEW.md`.

## Goal

Anyone can translate with whatever model access they have (an agent CLI, an API key, or a local model);
Localie sends only the tokens the translation needs; and a run states its expected cost before it starts and
stops at a limit the user set.

## Where the tokens go today

One measured call (context guide for MADiSON, `gemini-3.8-flash-low` through `agy`): the prompt was 10,930
characters, which is about 2,700 tokens of text, and the provider reported 14,902 input tokens. The
difference, roughly 12,000 tokens, is what the agent CLI adds to every request (its own system prompt and
tool definitions). A translation batch pays that on every call, including fix rounds. This is one
measurement on one CLI; step 1 below measures it properly before anything is built on it.

## Design

### 1. A provider interface (`localie/engines/`)

`server/runner.py` today mixes three things: how to call a model, how to read failures, and how to schedule
batches. The first two move out.

```
localie/engines/
  base.py        Provider: name, models(), call(Request) -> Reply, quota() -> groups | None, capabilities
  cli_agy.py     Antigravity CLI   (today's build_command / stream parsing, unchanged behaviour)
  cli_claude.py  Claude Code CLI
  cli_gemini.py  Gemini CLI
  api_anthropic.py   Messages API
  api_openai.py      OpenAI-compatible chat endpoint (OpenAI, OpenRouter, Ollama, LM Studio, llama.cpp server)
  api_google.py      Gemini API
  failures.py    classify_failure, parse_wait (moved as they are, with their tests)
```

`Request` is `{system: str, static: str, batch: str, model, max_output_tokens}`: the prompt in the three parts
`core/prompts.py` already builds in that order (role and format rules; context guide and style rules; this
batch's glossary hits, examples and lines). CLI providers join them into one string, as now. API providers
send `system` and `static` as cacheable prefix blocks and `batch` as the user message, so the guide and rules
are paid in full once and at the cached rate afterwards, by the provider's own caching rules.

`capabilities` says what the runner may use: `caching`, `batch_api`, `json_output`, `reports_quota`,
`max_context`. The runner asks; it never names a provider.

`Reply` stays as it is (text, tokens in/out, seconds, failure, wait) and gains `cached_tokens` and `cost`
(computed from a price table, see 3).

API keys are read from the environment (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`,
`LOCALIE_OPENAI_BASE_URL`) or from `localie.json` under `keys`, which is already in `.gitignore`. Keys are
never written to a project folder, a log or a prompt.

### 2. Model names that do not rot (D2)

- Defaults are not literals in `DEFAULT_SETTINGS`. Each provider has `default_models()`: the CLI providers ask
  the CLI (`agy models`, cached for a day), the API providers carry a short list that is checked against the
  provider's model list on first use.
- A configured model that the provider no longer lists produces one clear log line and the provider's default
  is used; the run does not stop.
- Settings store `{provider, model, fallbacks: [{provider, model}]}`: a fallback can be another provider
  (today it must be the same CLI).

### 3. Estimate before, budget during (D3)

- `core/estimate.py`: from the project's own numbers (unique strings left, characters per kind, the static
  prompt's size, the batch size, the usage table's tokens per saved string when it has data), compute expected
  requests, input and output tokens, and cost with a price table `engines/prices.json` (price per million
  tokens in, out, cached; a date; "unknown" for models not in it). Shown on the Agents page and printed by
  `localie auto` before the run starts.
- Runner settings `budget_tokens_day`, `budget_tokens_project`, `budget_cost_project` (0 = none). The runner
  checks before each claim and stops with the status "budget reached", like a batch limit today.
- The usage table gains `cached_in` and `cost` columns; the GUI shows cost per day and per 1,000 strings.

### 4. Cheaper requests

In order of expected saving; each is measured on 2,000 strings of a real project before it is kept.

1. **Direct API with prefix caching** (section 1): removes the CLI overhead and pays the static part at the
   cached rate.
2. **Batch APIs for work nobody waits for** (providers with `batch_api`): glossary and review phases, and
   translation when the user chooses "overnight". The runner submits batches, stores the provider's batch id in
   the task's manifest, polls, and ingests results through the same `parse_reply` → `apply_lines` → `submit`
   path. A task that waits for a provider batch is "open" like any interrupted batch, so a restart loses nothing.
3. **Static part diet.** The context guide and style rules are sent whole in every prompt. Measure their token
   share per batch; if it is over a third on a provider without caching, send the style rules that apply to
   the kinds in the batch (rules tagged by kind: UI, dialogue, names) instead of all of them.
4. **Output diet.** Answers are `N| text`. For review the model already answers only changed lines. For
   translation of names (short, many per batch), allow `N|=` for kept lines (exists) and nothing else changes.
5. **Glossary section diet.** Only terms that match the batch are sent (exists). Add: drop a term whose
   rendering already appears in the "similar lines" examples of the same prompt.

### 5. Small things

- D4: read the project's default model once per runner start and when settings are saved, not in `_pick`.
- One process per call stays for CLI providers; API providers reuse one HTTP client per lane.
- The 30-minute call timeout becomes per provider (API calls: 10 minutes).

## Steps

1. **Measure.** A script `tools/measure_overhead.py` sends the same three prompts (short, a 100-line batch, a
   300-line batch) through each installed CLI and reports billed input tokens against the prompt's own token
   count. This confirms or corrects the 12,000-token figure and sets the priority of everything below.
2. Move call and failure code into `localie/engines/` with the three CLI providers; `runner.py` imports them.
   No behaviour change; `tests/test_runner.py` passes unchanged (its fake CLI becomes a fake provider).
3. `api_openai.py` first (one implementation covers OpenAI, OpenRouter and local servers), with a fake HTTP
   server in tests: success, 429 with `retry-after`, 401, truncated output, safety refusal.
4. `api_anthropic.py` and `api_google.py` with cache markers; test that the static blocks are byte-identical
   between two batches of the same kind (the condition for a cache hit).
5. Settings and GUI: provider picker, key status (set / not set, never the key), model list from the provider.
6. Estimate and budgets (section 3).
7. Batch APIs (section 4.2), then the diets, each behind a measurement.

## Acceptance

- A user with only an API key, or only a local OpenAI-compatible server, can run `localie auto`.
- For the same 300-line batch, the direct API provider is billed fewer input tokens than the CLI provider, and
  the second batch of a kind shows cached input tokens.
- A run with `budget_tokens_project` stops within one batch of the limit and says why.
- The estimate for a finished project is within a factor of 1.5 of what the usage table recorded.

## Risks and open decisions

- Local models skip and merge lines far more often than hosted ones: the adaptive batch size in
  `PLAN_quality.md` must land before local providers are advertised.
- Price tables go stale: show the table's date next to every cost and allow an override file.
- **Decision for the owner:** whether API providers are in the first public release or the CLIs stay the only
  supported path with the API as "experimental".
