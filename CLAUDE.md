# bee-bot

Discord bot "scintilla bee": a fork of [llmcord](https://github.com/jakobdylanc/llmcord) (git remote `upstream`).

## Repo rules

- Keep `llmcord.py` diffs small so upstream merges stay easy; put custom logic under `bot/`.
- `.gitignore` and `.dockerignore` are **whitelists** (`*` then `!path`): add any new tracked/runtime file to them.
- Never commit `.env`, secrets, host names, IPs, tailnet URLs, or chat members' names/nicks.

## Layout

- `llmcord.py`: bot entrypoint and message loop (patched upstream, kept at root for clean merges).
- `bot/`: Scintilla runtime package:
  - `bee.py`: RU/EN persona prompts, few-shot examples, speaker hint, image normalization (`still_image`), reply guard.
  - `satellite.py`: pre-reply router (`search`/`draw`/`panic`) and web-search summarizer.
  - `imagegen.py`: vision prompt writer + OpenRouter Images generator.
  - `fallback.py`: pooled `AsyncOpenAI` clients, per-model overrides (`with_override`), timeouts, optional model fallback.
  - `voice.py`: Discord raw-HTTP voice-message sender and offline `ffmpeg` converter.
  - `viewer.py` + `viewer.html`: in-process SSE live viewer, JSONL turn/log recorder (`data/`), retention pruner, `stats` CLI.
- `tools/`: standalone dev/eval tools (excluded from Docker image):
  - `joke_eval.py` + `joke_eval.html`: joke-writing benchmark web app (persists to `data/joke_eval/`).
- `tests/`: unit and integration tests (`test_joke_eval.py`).
- `sounds/`: panic audio (`panic.ogg` + `panic.json` shipped in Docker; `panic.mp3` source).
- `config.yaml` / `.env`: config (`*_env` keys resolve env vars) and secrets.
- `searxng/settings.yml`: bundled SearXNG config (mounted at `./searxng`).
- `docs/how-it-works.svg`: README diagram (hand-written light/dark SVG; verify with `rsvg-convert -w 1440 docs/how-it-works.svg -o /tmp/x.png`).

## Commands

- Docker: `docker compose up -d --build` (`docker compose logs bot` prints the invite URL). `.env` changes need `docker compose up -d bot`; `config.yaml` hot-reloads per message except default model (first `models:` key), `status_message`, and `viewer:`.
- Local: `.venv/bin/python llmcord.py`
- Tests: `.venv/bin/python -m unittest discover -s tests`
- Tools: `python bot/voice.py <audio>` (needs host `ffmpeg`, not in Docker image), `python bot/viewer.py stats [data] [days]`, `.venv/bin/python tools/joke_eval.py`

## Non-obvious invariants

- **Prompt design (`bot/bee.py`)**: `bee_models` skip `system_prompt`. Buzzing and name frequency come from few-shot chat turns, not system rules (examples in the system prompt cause copying/loops). Keep RU and EN prompts/examples separate.
- **Speaker hint & note order**: Speaker hint is intentionally conditional ("if not rude, be friendly"); keyword heuristics missed insults. Ephemeral search notes go before the newest user message; draw/error `final_notes` go *after* it (placed earlier, she ignored them).
- **History sanitization**: `bee.guard()` and `bee.prepare()` strip fake image links/captions/JSON and em dashes from both new replies and assistant history, or artifacts propagate across follow-ups.
- **Provider quirks**: OpenRouter models reason by default and consume `max_tokens` unless `reasoning: {enabled: false}` is sent. `satellite.text_of()` strips thinking list parts. Streaming fallback (`bot/fallback.py`) only triggers before the first chunk.
- **Satellite boundary**: Her chat model never calls tools directly (preserves tuned persona). Web snippets are summarized to ≤2 plain facts (or `NONE`) so raw web text/prompt injections never reach her prompt. `satellite.unaddressed()` strips leading `"пчол"`/`"пчела,"` so the router doesn't treat her as the drawing subject. Route failure injects `BROKEN_NOTES` via `final_notes`.
- **Drawing (`bot/imagegen.py`)**: Image model is text-to-image only (edits redraw from vision writer's description + `MsgNode.drawing`). `unblock()` inserts ZWSP into `OBSCENE_RE` words so Recraft doesn't HTTP-400 on moderation while still rendering the text cleanly. Writer enforces `response_format: json_object` and retries once without reasoning if `max_tokens` was spent thinking. `OPENROUTER_IMAGE_API_KEY` is kept separate from `OPENROUTER_API_KEY` to isolate drawing spend.
- **Panic voice (`bot/voice.py`)**: discord.py lacks voice-message sending; `voice.reply()` posts via raw HTTP with flag `1 << 13` (falling back to a plain `.ogg` attachment), skipping `min_reply_delay` and the chat model.
- **Docker & viewer**: `/app` is mounted `:ro`; only `./data` is writable (files chowned to `data/`'s owner). Viewer has **no auth** and shows live chats—keep published on `127.0.0.1:8770` only.
