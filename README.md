<h1 align="center">
  scintilla bee 🐝
</h1>

<h3 align="center"><i>
  A Discord bee who buzzes in every phrase. In Russian and English.
</i></h3>

Scintilla is a Discord bot: a girl bee who talks like a teasing old buddy, buzzes more than she talks, and panics at
slippers, swatters, jars, nets and bug spray — replying with a panicked voice message when threatened. She sees images
(including animated GIFs), tracks who's who in chat, searches the web for fresh facts, and draws pictures on request.

She runs on any OpenAI-compatible chat API (Venice, OpenRouter, etc.) with optional per-model failover. The bot is a
fork of [llmcord](https://github.com/jakobdylanc/llmcord): persona in [bot/bee.py](bot/bee.py), satellite router & web
search in [bot/satellite.py](bot/satellite.py), drawing in [bot/imagegen.py](bot/imagegen.py), voice messages in
[bot/voice.py](bot/voice.py), client pooling & failover in [bot/fallback.py](bot/fallback.py), and live viewer &
recorder in [bot/viewer.py](bot/viewer.py).

## Talking to her

@mention her or call her by name ("пчол…", "bee") to start a conversation; reply to her messages to continue it. In DMs
you can just talk.

> **Миша:** как дела?<br>
> **Scintilla:** бзззз~ да норм, Миша, бзз, солнышко, нектар, бжжж. сам как, бзбзз?

> **Тёма:** кто написал войну и мир?<br>
> **Scintilla:** бзз, Толстой, бззз. Лев, бзбзз. классика же, бжж

> **Петя:** кто выиграл последний чм по футболу?<br>
> **Scintilla:** бззз Испания, Петь, бззз. аргентинцев в допах дожали, бжжж

She answers in the language of your message, snaps back only when someone is rude to her, remembers the reply chain (up
to `max_messages`), and ignores channels/threads where she lacks permission to reply.

## How she works

![A new message goes to two models: the satellite, whose router decides whether to search the web or draw, and Scintilla, the chat model. Search results are summarized into a search note in her prompt; drawing has a prompt writer and an image model make a picture, adding a draw note to her prompt and attaching the picture to the reply. Her prompt (persona, reply chain, search note, newest message with a speaker note, draw note) goes to the chat model, whose guarded answer becomes the Discord reply.](docs/how-it-works.svg)

**Satellite (`bot/satellite.py`).** A short helper call before she replies (its output never goes to Discord). Its router
reads the last four turns and decides:

- **Web search.** If fresh facts are needed, it queries Tavily, Exa or bundled SearXNG and summarizes results into 1–2
  plain facts (or a "found nothing" note). Raw web text never enters her prompt, preventing prompt injection and keeping
  her persona prompt untouched.
- **Drawing (`bot/imagegen.py`).** A vision prompt writer turns the request, recent chat, attached/replied-to images, and
  any web fact into an image prompt, and an image model on OpenRouter's Images API generates it. The image attaches to
  her reply, a final draw note tells her what she drew (or why she didn't), and the prompt is stored on her message so
  follow-ups can modify it. Edits redraw from description (the image model is text-to-image only).
- **Panic voice (`bot/voice.py`).** If the newest message threatens her with a slipper, swatter, newspaper, jar, net or bug
  spray, she skips drawing and the chat model and replies immediately with `panic_sound` as a Discord voice message
  (falling back to a plain audio file if voice messages aren't allowed).

**Chat model (`bot/bee.py`).** Built fresh per reply:

- RU or EN system persona + few-shot buzzing examples as chat turns.
- Reply chain formatted as `"Name: text"` with `@Name` mentions; animated GIFs (middle frame) and large images are
  normalized to JPEG, capped across the chain by `max_chain_images`.
- Ephemeral search note (if any) before the newest turn, a conditional speaker hint on who is writing now, and an
  optional draw/error note after the newest turn.
- Post-processing guard trims runaway repeats, strips leading name labels, fake image links/captions, and em dashes.

**Failover (`bot/fallback.py`).** Chat, satellite, and draw writer each support optional `fallback:` / `writer_fallback:`
models and per-model provider overrides.

**Live viewer & recording (`bot/viewer.py`).** Optional read-only SSE web UI showing live turns, stage timings, prompts,
generated images, API usage/cost, and logs. With `record_dir`, turns and logs persist as daily JSONL files (with
`keep_days` pruning) and can be summarized via `python bot/viewer.py stats [data] [days]`.

## Setup & running

### 1. Discord application

1. [Discord Developer Portal](https://discord.com/developers/applications) → **New Application**.
2. **Bot** tab: copy token (**Reset Token**) and enable **Message Content Intent**.
3. **General Information**: copy **Application ID**.

### 2. Configure & run

```sh
cp .env.example .env     # Discord token/ID + provider keys (Venice, OpenRouter, Tavily/Exa)
$EDITOR config.yaml      # providers:, models:, bee_models:, satellite:, imagegen:, panic_sound:, viewer:
docker compose up -d --build
docker compose logs bot  # prints the invite URL
```

Without Docker:

```sh
uv venv && uv pip install -r requirements.txt && .venv/bin/python llmcord.py
```

`config.yaml` hot-reloads on every message except the default model (first entry under `models:`), `status_message`, and
`viewer:`. Optional host `ffmpeg` is only needed to convert custom panic sounds (`python bot/voice.py sounds/panic.mp3`).

| Setting | Purpose |
|---|---|
| `providers:` / `models:` | OpenAI-compatible endpoints and params (`temperature`, `max_tokens`, `read_timeout`, optional `fallback:` / `fallback_params:`) |
| `bee_models:` | Models that use Scintilla's prompt and examples (`system_prompt` is skipped for them) |
| `:vision` suffix | Enables sending images to a model (stripped before API calls) |
| `satellite:` | Router & search (`model`, optional `base_url`/`api_key`/`fallback`, `search`: `tavily`/`exa`/`searxng`, timeouts). Delete to disable |
| `imagegen:` | Drawing (`writer`, optional overrides/fallback, `model`, `style`, `max_input_images`, `per_user_per_hour`). Needs `satellite:`. Delete to disable |
| `panic_sound:` | Ogg/Opus + sibling `.json` from `bot/voice.py` sent on panic. Needs `satellite:`. Delete to reply with text |
| `viewer:` | Live web UI (`port`, `host`) and JSONL recording (`record_dir`, `keep_days`). Bound to `127.0.0.1:8770` in Docker (no auth). Delete to disable |
| `max_messages`, `max_images`, `max_chain_images` | Reply chain length, per-message images, and total images resent across a chain |
| `history_since` | ISO timestamp cutoff to ignore older messages in reply chains |
| `min_reply_delay` | Minimum seconds before sending a plain reply ("typing…" shown meanwhile) |
| `allow_bots`, `max_bot_replies_per_minute` | Lets other bots trigger her via explicit `@mention` in text, rate-limited per channel |

## Upstream differences

Kept minimal in `llmcord.py` so upstream merges stay easy: `bee_models`, `satellite`, `imagegen`, `panic_sound`,
`fallback`, `viewer`, name triggers (`пчол…`/`bee`), permission checks before typing, placeholders for stickers/unseen
attachments, `max_chain_images`, `history_since`, `min_reply_delay`, `prefix_user_ids: false`, rate-limited bot replies,
and plain Discord message content instead of Components V2 `TextDisplay`.

## Credits

- [llmcord](https://github.com/jakobdylanc/llmcord) by jakobdylanc
- [BeeLLM](https://huggingface.co/schizophyllume/BeeLLM) by schizophyllume (original inspiration)

License: [MIT](LICENSE.md).
