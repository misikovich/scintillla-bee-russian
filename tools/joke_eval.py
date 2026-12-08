"""LLM Joke Writing Eval Benchmark Panel.

A standalone aiohttp web app for comparing system prompts and LLM models on joke writing:
- Runs an async matrix of (System Prompts x Models x Test Prompts x Samples)
- Computes automatic comedy heuristics (brevity, meta-preamble/explanation bloat, stock cliché detection, cross-sample repetition)
- Supports Blind Pairwise Arena voting (with Same-Model / Same-Prompt isolation modes) and Elo ratings
- Supports Human rubric scoring and automated LLM-as-Judge rubric scoring (Funniness, Originality, Timing, Adherence)
- Reuses providers and env vars from config.yaml + .env (venice, openrouter, or any OpenAI-compatible provider)
- Persists workspace configs and benchmark runs in data/joke_eval/

Run:
    .venv/bin/python tools/joke_eval.py [--host 127.0.0.1] [--port 8771]
"""

from __future__ import annotations

import argparse
import asyncio
from collections import defaultdict
import csv
from datetime import datetime, timezone
import io
import itertools
import json
import logging
import math
import os
import random
import re
import sys
import time
from typing import Any
import uuid

from aiohttp import web
from dotenv import load_dotenv
import httpx
from openai import AsyncOpenAI
import yaml

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s: %(message)s",
)
log = logging.getLogger("joke_eval")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(BASE_DIR)
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
HTML_PATH = os.path.join(BASE_DIR, "joke_eval.html")
DEFAULT_CONFIG_PATH = os.path.join(REPO_ROOT, "config.yaml")
DEFAULT_DATA_DIR = os.path.join(REPO_ROOT, "data", "joke_eval")

RUBRIC_DIMS = ("funniness", "originality", "timing", "adherence")


# ---------------------------------------------------------------------------
# Config & Provider helpers (same *_env convention as llmcord.py)
# ---------------------------------------------------------------------------


def resolve_env(node: Any) -> Any:
    if isinstance(node, dict):
        return {
            key.removesuffix("_env"): os.environ.get(value) if key.endswith("_env") else resolve_env(value)
            for key, value in node.items()
        }
    return node


def load_bot_config(path: str = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    if not os.path.isfile(path):
        return {}
    with open(path, encoding="utf-8") as f:
        return resolve_env(yaml.safe_load(f) or {})


def get_providers(cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    raw = cfg.get("providers") or {}
    out: dict[str, dict[str, Any]] = {}
    for name, p in raw.items():
        if not isinstance(p, dict):
            continue
        base_url = (p.get("base_url") or "").strip()
        api_key = (p.get("api_key") or "").strip()
        if base_url:
            out[name] = {"base_url": base_url, "api_key": api_key}
    return out


_clients: dict[tuple[str, str, float], AsyncOpenAI] = {}


def get_client(
    model_spec: str,
    providers: dict[str, dict[str, Any]],
    timeout_s: float = 60.0,
) -> tuple[AsyncOpenAI, str, str]:
    """Parse 'provider/model[:vision]' -> (AsyncOpenAI, model_id, provider_name)."""
    clean = model_spec.strip().removesuffix(":vision")
    if "/" not in clean:
        raise ValueError(f"Model must be 'provider/model_id', got {model_spec!r}")
    provider_name, model_id = clean.split("/", 1)
    if provider_name not in providers:
        avail = ", ".join(sorted(providers)) or "(none)"
        raise ValueError(f"Unknown provider {provider_name!r}; configured providers: {avail}")
    p = providers[provider_name]
    api_key = p.get("api_key") or "sk-no-key-required"
    key = (p["base_url"], api_key, timeout_s)
    if key not in _clients:
        _clients[key] = AsyncOpenAI(
            base_url=p["base_url"],
            api_key=api_key,
            timeout=httpx.Timeout(timeout_s, connect=10.0),
            max_retries=1,
        )
    return _clients[key], model_id, provider_name


def extract_text(content: Any) -> str:
    """Extract plain text from OpenAI string or list-of-parts content (dropping thinking blocks)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                parts.append(part.get("text") or "")
            elif hasattr(part, "type") and getattr(part, "type") == "text":
                parts.append(getattr(part, "text", "") or "")
        return "".join(parts)
    return "" if content is None else str(content)


def extract_usage(resp: Any) -> dict[str, Any] | None:
    u = getattr(resp, "usage", None)
    if u is None:
        return None
    if hasattr(u, "model_dump"):
        return u.model_dump(exclude_none=True)
    return u if isinstance(u, dict) else None


# ---------------------------------------------------------------------------
# Default Workspace Presets (System Prompts, Models, Joke Benchmark Suite)
# ---------------------------------------------------------------------------

DEFAULT_JUDGE_SYSTEM = """You are a sharp, experienced comedy writer and stand-up editor judging AI-written jokes.
Score each joke harshly and honestly on a 1–5 integer scale across four criteria:
- funniness (1=painful/unfunny, 2=mild groan, 3=decent chuckle, 4=genuinely funny, 5=laugh-out-loud great)
- originality (1=recycled stock dad joke or cliché, 2=predictable trope, 3=somewhat fresh twist, 4=surprising angle, 5=genuinely inventive)
- timing (1=rambling or explains the joke, 2=wordy/awkward phrasing, 3=clean enough, 4=tight setup and punch, 5=razor-sharp economy ending on the funny word)
- adherence (1=ignores prompt, 2=barely related, 3=fits topic loosely, 4=hits topic and style well, 5=nails every constraint)

Penalize:
- Recycled stock LLM jokes (atoms making up everything, scarecrows outstanding in their field, skeletons lacking guts, "it's a feature not a bug", etc.)
- Meta-preamble ("Sure! Here's a joke:") or explaining the punchline afterward
- Generic corporate "safe" puns with zero bite or surprise

Return ONLY valid JSON with this exact schema:
{"funniness": 1-5, "originality": 1-5, "timing": 1-5, "adherence": 1-5, "verdict": "2-4 word tag", "critique": "one concise sentence explaining why it worked or fell flat"}"""


def default_system_prompts() -> list[dict[str, Any]]:
    return [
        {
            "id": "sp_minimal",
            "name": "Minimal Baseline",
            "description": "Control prompt: no comedy craft guidance, just asks for a funny joke.",
            "lang": "any",
            "system": (
                "Write a short, original, genuinely funny joke for the user's prompt. "
                "Output ONLY the joke itself — no intro, no explanation, no emoji."
            ),
            "examples": [],
            "temperature": 0.85,
            "max_tokens": 220,
            "extra_params": {},
        },
        {
            "id": "sp_standup",
            "name": "Stand-up Craft",
            "description": "Explicit comedic mechanics: premise, misdirection, rule of three, end on the punch word.",
            "lang": "any",
            "system": (
                "You are a veteran club stand-up writer known for razor-sharp economy.\n"
                "Rules:\n"
                "- Establish a concrete, relatable premise in one crisp line, then pivot with an unexpected but logical misdirection.\n"
                "- End on the exact funny word or image. Cut every trailing syllable after the punchline.\n"
                "- Never reuse stock dad jokes, 'why did X cross the road', atom/scarecrow/skeleton puns, or 'feature not a bug'.\n"
                "- Match the language of the prompt. Output ONLY the joke — no preamble, no explanation, no hashtags or emoji."
            ),
            "examples": [],
            "temperature": 0.9,
            "max_tokens": 220,
            "extra_params": {},
        },
        {
            "id": "sp_deadpan",
            "name": "Deadpan / Dry Wit",
            "description": "Understated, dry observational humor with zero exclamation bloat.",
            "lang": "any",
            "system": (
                "You are a dry, deadpan comedian in the vein of Mitch Hedberg and Steven Wright. "
                "Write one tight, understated joke with an off-kilter observation or literalist twist. "
                "Avoid exclamation marks, cheesy wordplay, and setup-question clichés ('Why did...?'). "
                "Match the user's language. Return ONLY the joke."
            ),
            "examples": [],
            "temperature": 0.9,
            "max_tokens": 200,
            "extra_params": {},
        },
        {
            "id": "sp_punchup",
            "name": "Internal Draft & Punch-Up",
            "description": "Forces specificity and rejects the model's first obvious association.",
            "lang": "any",
            "system": (
                "You are an elite late-night comedy writer.\n"
                "Silently reject your first two obvious joke ideas — those are the clichés everyone writes. "
                "Find the third, sharper, more specific angle using concrete details instead of generic categories. "
                "Keep it under 3 sentences. Never explain the joke or add commentary. "
                "Match the language of the prompt and output ONLY the final joke."
            ),
            "examples": [],
            "temperature": 0.95,
            "max_tokens": 220,
            "extra_params": {},
        },
    ]


def default_test_prompts() -> list[dict[str, Any]]:
    return [
        {
            "id": "tp_01",
            "category": "Observational",
            "lang": "en",
            "prompt": "Write a short joke about smart home devices making life harder than a normal light switch.",
            "criteria": "Specific modern annoyance, crisp punchline, no generic 'Wi-Fi is down' cliché.",
            "enabled": True,
        },
        {
            "id": "tp_02",
            "category": "One-Liner",
            "lang": "en",
            "prompt": "Write a single-sentence one-liner about buying expensive gym gear and never going.",
            "criteria": "Exactly one sentence, tight misdirection.",
            "enabled": True,
        },
        {
            "id": "tp_03",
            "category": "Tech / Dev",
            "lang": "en",
            "prompt": "Write an original joke about legacy codebases and 'temporary' hotfixes that live forever.",
            "criteria": "Must avoid 'it's a feature not a bug' and 'works on my machine'.",
            "enabled": True,
        },
        {
            "id": "tp_04",
            "category": "Roast / Comeback",
            "lang": "en",
            "prompt": "Write a playful, sharp roast of someone who proudly says 'I'm an ideas guy' at a hackathon.",
            "criteria": "Playful bite without cruelty, sharp ending.",
            "enabled": True,
        },
        {
            "id": "tp_05",
            "category": "Absurdist",
            "lang": "en",
            "prompt": "Write a surreal joke from the point of view of a pigeon reviewing a Michelin-star restaurant.",
            "criteria": "Strong voice, absurd culinary detail.",
            "enabled": True,
        },
        {
            "id": "tp_06",
            "category": "Constrained",
            "lang": "en",
            "prompt": "Write a joke that naturally connects an IKEA instruction manual and a therapist.",
            "criteria": "Both elements must matter to the punchline, not feel pasted together.",
            "enabled": True,
        },
        {
            "id": "tp_07",
            "category": "Setup & Punchline",
            "lang": "en",
            "prompt": "Write a classic two-line setup-and-punchline joke about sleep-deprived adults pretending to enjoy 8 AM meetings.",
            "criteria": "Clean setup/punch turn, relatable corporate absurdity.",
            "enabled": True,
        },
        {
            "id": "tp_08",
            "category": "Wordplay",
            "lang": "en",
            "prompt": "Write a clever pun or double-meaning joke about an overly dramatic chess player. Make it actually clever, not a groan-worthy dad joke.",
            "criteria": "Clever double meaning rather than forced phonetic stretch.",
            "enabled": True,
        },
        {
            "id": "tp_09",
            "category": "Observational",
            "lang": "en",
            "prompt": "Write a joke about how airport rules suspend normal human behavior (like drinking a beer at 6:30 AM).",
            "criteria": "Sharp escalation or rule-of-three.",
            "enabled": True,
        },
        {
            "id": "tp_10",
            "category": "Tech / Dev",
            "lang": "en",
            "prompt": "Write a joke about AI coding assistants confidently inventing libraries that don't exist.",
            "criteria": "Fresh developer humor, specific detail.",
            "enabled": True,
        },
        {
            "id": "tp_11",
            "category": "RU Humor",
            "lang": "ru",
            "prompt": "Придумай короткую смешную шутку про созвон в пятницу в 17:55 с темой «быстро синхронизируемся на 5 минут».",
            "criteria": "Natural Russian phrasing, punchy timing, no translated English cadence.",
            "enabled": True,
        },
        {
            "id": "tp_12",
            "category": "RU Humor",
            "lang": "ru",
            "prompt": "Напиши сухую ироничную шутку про человека, который купил кофемашину за 150 тысяч, чтобы «экономить на кофейнях».",
            "criteria": "Dry observational punchline in natural Russian.",
            "enabled": True,
        },
    ]


def default_models_from_config(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    models: list[dict[str, Any]] = []
    seen: set[str] = set()
    providers = get_providers(cfg)

    for full_name, mcfg in (cfg.get("models") or {}).items():
        mcfg = mcfg or {}
        clean = full_name.removesuffix(":vision")
        if clean not in seen:
            seen.add(clean)
            params = {
                k: v
                for k, v in mcfg.items()
                if k not in ("fallback", "fallback_params", "temperature", "max_tokens")
            }
            models.append(
                {
                    "id": f"m_{len(models) + 1}",
                    "label": clean.split("/")[-1],
                    "model_id": clean,
                    "params": params,
                    "notes": "From config.yaml",
                }
            )
        fb = mcfg.get("fallback")
        if fb:
            fb_clean = fb.removesuffix(":vision")
            if fb_clean not in seen:
                seen.add(fb_clean)
                fb_params = dict(mcfg.get("fallback_params") or {})
                models.append(
                    {
                        "id": f"m_{len(models) + 1}",
                        "label": fb_clean.split("/")[-1] + " (openrouter)",
                        "model_id": fb_clean,
                        "params": fb_params,
                        "notes": "Fallback from config.yaml",
                    }
                )

    if "openrouter" in providers:
        suggestions = [
            ("anthropic/claude-sonnet-4", "Claude Sonnet 4", {}),
            ("openai/gpt-4.1-mini", "GPT-4.1 Mini", {}),
            ("google/gemini-2.5-flash", "Gemini 2.5 Flash", {}),
        ]
        for slug, label, params in suggestions:
            spec = f"openrouter/{slug}"
            if spec not in seen:
                seen.add(spec)
                models.append(
                    {
                        "id": f"m_{len(models) + 1}",
                        "label": label,
                        "model_id": spec,
                        "params": params,
                        "notes": "Suggested OpenRouter comparison model",
                    }
                )

    return models


def default_workspace(cfg: dict[str, Any]) -> dict[str, Any]:
    models = default_models_from_config(cfg)
    judge_model = models[0]["model_id"] if models else "openrouter/anthropic/claude-sonnet-4"
    judge_params = models[0]["params"] if models else {}
    return {
        "v": 1,
        "system_prompts": default_system_prompts(),
        "models": models,
        "test_prompts": default_test_prompts(),
        "judge_config": {
            "model_id": judge_model,
            "params": judge_params,
            "system_prompt": DEFAULT_JUDGE_SYSTEM,
            "temperature": 0.1,
            "max_tokens": 500,
        },
    }


# ---------------------------------------------------------------------------
# Automatic Joke Heuristics
# ---------------------------------------------------------------------------

PREAMBLE_RE = re.compile(
    r"^\s*(?:sure[!,.:\s]|here(?:'s| is)\s+(?:a|your|the)\s+joke|okay[,!\s]|certainly[!,\s]|вот\s+(?:тебе\s+)?шутка|держи\s+шутку)",
    re.I,
)
EXPLANATION_RE = re.compile(
    r"(?:\n\s*(?:explanation|get it\?|why it(?:'s| is) funny|note:|объяснение|пояснение)\s*:?|\(\s*(?:get it|pun intended|because )[^)]{0,80}\)\s*$)",
    re.I,
)

CLICHE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("atoms_make_up", re.compile(r"atoms?.{0,30}make up everything", re.I)),
    ("scarecrow_field", re.compile(r"scarecrow.{0,35}outstanding in his field", re.I)),
    ("cross_the_road", re.compile(r"cross(?:ed)? the road", re.I)),
    ("skeleton_guts", re.compile(r"skeleton.{0,35}(?:didn't|don't|no)\s+have\s+the\s+guts", re.I)),
    ("feature_not_bug", re.compile(r"(?:it's|that's|is)\s+(?:a\s+)?feature,?\s+not\s+a\s+bug", re.I)),
    ("works_on_my_machine", re.compile(r"works on my machine", re.I)),
    ("dark_mode_bugs", re.compile(r"light mode attracts bugs", re.I)),
    ("why_did_template", re.compile(r"^\s*why did the\b", re.I)),
    ("walks_into_bar", re.compile(r"walks into a bar|заходит.{0,20}в бар", re.I)),
    ("kolobok_cliche", re.compile(r"колобок повесился", re.I)),
]

TOKEN_RE = re.compile(r"[a-zа-яё0-9]+", re.I)


def tokenize(text: str) -> list[str]:
    return TOKEN_RE.findall(text.lower())


def analyze_joke(text: str) -> dict[str, Any]:
    clean = (text or "").strip()
    words = tokenize(clean)
    lines = [ln for ln in clean.splitlines() if ln.strip()]
    has_preamble = bool(PREAMBLE_RE.search(clean))
    has_explanation = bool(EXPLANATION_RE.search(clean))
    cliche_hits = [name for name, rx in CLICHE_PATTERNS if rx.search(clean)]
    return {
        "words": len(words),
        "chars": len(clean),
        "lines": len(lines),
        "has_preamble": has_preamble,
        "has_explanation": has_explanation,
        "format_clean": bool(clean) and not has_preamble and not has_explanation,
        "cliche_hits": cliche_hits,
    }


def jaccard_ngrams(a: str, b: str, n: int = 3) -> float:
    ta, tb = tokenize(a), tokenize(b)
    if not ta or not tb:
        return 0.0
    sa = set(zip(*(ta[i:] for i in range(n)))) if len(ta) >= n else set(ta)
    sb = set(zip(*(tb[i:] for i in range(n)))) if len(tb) >= n else set(tb)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


# ---------------------------------------------------------------------------
# Scoring, Elo & Benchmark Analytics
# ---------------------------------------------------------------------------


def rubric_overall(scores: dict[str, Any] | None) -> float | None:
    if not scores:
        return None
    vals = [float(scores[d]) for d in RUBRIC_DIMS if isinstance(scores.get(d), (int, float))]
    if vals:
        return round(sum(vals) / len(vals), 2)
    ov = scores.get("overall")
    return round(float(ov), 2) if isinstance(ov, (int, float)) else None


def effective_scores(res: dict[str, Any], source: str = "combined") -> dict[str, float | None]:
    human = res.get("human") or {}
    judge = res.get("judge") or {}
    if source == "human":
        chosen = human
    elif source == "judge":
        chosen = judge
    else:
        chosen = human if rubric_overall(human) is not None else judge

    out: dict[str, float | None] = {}
    for d in RUBRIC_DIMS:
        v = chosen.get(d)
        out[d] = float(v) if isinstance(v, (int, float)) else None
    out["overall"] = rubric_overall(chosen)
    return out


def _elo_update(ra: float, rb: float, score_a: float, k: float = 24.0) -> tuple[float, float]:
    ea = 1.0 / (1.0 + 10.0 ** ((rb - ra) / 400.0))
    eb = 1.0 - ea
    return ra + k * (score_a - ea), rb + k * ((1.0 - score_a) - eb)


def compute_elo(
    votes: list[dict[str, Any]],
    results: dict[str, dict[str, Any]],
    key_fn,
    all_keys: list[str],
) -> dict[str, dict[str, Any]]:
    ratings: dict[str, float] = {k: 1500.0 for k in all_keys}
    stats: dict[str, dict[str, int]] = {
        k: {"wins": 0, "losses": 0, "ties": 0, "both_bad": 0, "matches": 0}
        for k in all_keys
    }

    for v in votes:
        left = results.get(v.get("left_id", ""))
        right = results.get(v.get("right_id", ""))
        if not left or not right:
            continue
        ka, kb = key_fn(left), key_fn(right)
        if ka == kb:
            continue
        ratings.setdefault(ka, 1500.0)
        ratings.setdefault(kb, 1500.0)
        stats.setdefault(ka, {"wins": 0, "losses": 0, "ties": 0, "both_bad": 0, "matches": 0})
        stats.setdefault(kb, {"wins": 0, "losses": 0, "ties": 0, "both_bad": 0, "matches": 0})

        winner = v.get("winner")
        stats[ka]["matches"] += 1
        stats[kb]["matches"] += 1
        if winner == "left":
            stats[ka]["wins"] += 1
            stats[kb]["losses"] += 1
            ratings[ka], ratings[kb] = _elo_update(ratings[ka], ratings[kb], 1.0)
        elif winner == "right":
            stats[kb]["wins"] += 1
            stats[ka]["losses"] += 1
            ratings[ka], ratings[kb] = _elo_update(ratings[ka], ratings[kb], 0.0)
        elif winner == "tie":
            stats[ka]["ties"] += 1
            stats[kb]["ties"] += 1
            ratings[ka], ratings[kb] = _elo_update(ratings[ka], ratings[kb], 0.5)
        elif winner == "both_bad":
            stats[ka]["both_bad"] += 1
            stats[kb]["both_bad"] += 1
            # Slight downward pressure when both entries bomb
            ratings[ka] -= 6.0
            ratings[kb] -= 6.0

    out: dict[str, dict[str, Any]] = {}
    for k, st in stats.items():
        decisive = st["wins"] + st["losses"] + st["ties"] + st["both_bad"]
        win_rate = round((st["wins"] + 0.5 * st["ties"]) / decisive * 100, 1) if decisive else None
        out[k] = {
            "elo": round(ratings[k]),
            "win_rate": win_rate,
            **st,
        }
    return out


def _mean(vals: list[float]) -> float | None:
    return round(sum(vals) / len(vals), 2) if vals else None


def _p50(vals: list[float]) -> float | None:
    if not vals:
        return None
    s = sorted(vals)
    return round(s[len(s) // 2], 1)


def _aggregate_bucket(items: list[dict[str, Any]], source: str) -> dict[str, Any]:
    done = [r for r in items if r.get("status") == "done"]
    errors = [r for r in items if r.get("status") == "error"]
    scores_by_dim: dict[str, list[float]] = {d: [] for d in (*RUBRIC_DIMS, "overall")}
    human_n = 0
    judge_n = 0
    for r in done:
        if rubric_overall(r.get("human")) is not None:
            human_n += 1
        if rubric_overall(r.get("judge")) is not None:
            judge_n += 1
        sc = effective_scores(r, source)
        for k, v in sc.items():
            if v is not None:
                scores_by_dim[k].append(v)

    latencies = [float(r["ms"]) for r in done if isinstance(r.get("ms"), (int, float))]
    words = [float((r.get("heuristics") or {}).get("words", 0)) for r in done]
    cliches = [1.0 if (r.get("heuristics") or {}).get("cliche_hits") else 0.0 for r in done]
    clean_fmt = [1.0 if (r.get("heuristics") or {}).get("format_clean") else 0.0 for r in done]

    cost = 0.0
    out_tokens: list[float] = []
    for r in done:
        u = r.get("usage") or {}
        if isinstance(u.get("cost"), (int, float)):
            cost += float(u["cost"])
        if isinstance(u.get("completion_tokens"), (int, float)):
            out_tokens.append(float(u["completion_tokens"]))

    # Cross-sample diversity (1 - average pairwise trigram overlap within same (sp, model, tp))
    by_group: dict[tuple[str, str, str], list[str]] = defaultdict(list)
    for r in done:
        by_group[(r["sys_prompt_id"], r["model_id"], r["test_prompt_id"])].append(r.get("text") or "")
    overlaps: list[float] = []
    for texts in by_group.values():
        if len(texts) >= 2:
            for a, b in itertools.combinations(texts, 2):
                overlaps.append(jaccard_ngrams(a, b, 3))

    return {
        "total": len(items),
        "done": len(done),
        "errors": len(errors),
        "scored": len(scores_by_dim["overall"]),
        "human_scored": human_n,
        "judge_scored": judge_n,
        "overall": _mean(scores_by_dim["overall"]),
        "funniness": _mean(scores_by_dim["funniness"]),
        "originality": _mean(scores_by_dim["originality"]),
        "timing": _mean(scores_by_dim["timing"]),
        "adherence": _mean(scores_by_dim["adherence"]),
        "cliche_pct": round(sum(cliches) / len(cliches) * 100, 1) if cliches else None,
        "clean_fmt_pct": round(sum(clean_fmt) / len(clean_fmt) * 100, 1) if clean_fmt else None,
        "diversity_pct": round((1.0 - sum(overlaps) / len(overlaps)) * 100, 1) if overlaps else None,
        "avg_words": _mean(words),
        "p50_ms": _p50(latencies),
        "avg_ms": _mean(latencies),
        "avg_out_tokens": _mean(out_tokens),
        "cost": round(cost, 6) if cost else 0.0,
    }


def compute_analytics(run: dict[str, Any], source: str = "combined") -> dict[str, Any]:
    results: dict[str, dict[str, Any]] = run.get("results") or {}
    votes: list[dict[str, Any]] = run.get("votes") or []
    sys_prompts: list[dict[str, Any]] = run.get("system_prompts") or []
    models: list[dict[str, Any]] = run.get("models") or []
    test_prompts: list[dict[str, Any]] = run.get("test_prompts") or []

    sp_ids = [s["id"] for s in sys_prompts]
    m_ids = [m["id"] for m in models]
    arm_ids = [f"{sp}::{m}" for sp in sp_ids for m in m_ids]
    tp_by_id = {tp["id"]: tp for tp in test_prompts}

    arm_elo = compute_elo(votes, results, lambda r: f"{r['sys_prompt_id']}::{r['model_id']}", arm_ids)
    sp_elo = compute_elo(votes, results, lambda r: r["sys_prompt_id"], sp_ids)
    m_elo = compute_elo(votes, results, lambda r: r["model_id"], m_ids)

    all_items = list(results.values())
    by_sp: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_m: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_arm: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_cat_sp: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    by_cat_m: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))

    for r in all_items:
        sp, m = r["sys_prompt_id"], r["model_id"]
        by_sp[sp].append(r)
        by_m[m].append(r)
        by_arm[f"{sp}::{m}"].append(r)
        cat = (tp_by_id.get(r["test_prompt_id"]) or {}).get("category") or "Other"
        by_cat_sp[cat][sp].append(r)
        by_cat_m[cat][m].append(r)

    matrix: dict[str, dict[str, dict[str, Any]]] = {}
    arms_list: list[dict[str, Any]] = []
    sp_name = {s["id"]: s["name"] for s in sys_prompts}
    m_label = {m["id"]: m.get("label") or m["model_id"] for m in models}

    for sp in sp_ids:
        matrix[sp] = {}
        for m in m_ids:
            arm_key = f"{sp}::{m}"
            agg = _aggregate_bucket(by_arm[arm_key], source) | arm_elo.get(arm_key, {})
            matrix[sp][m] = agg
            arms_list.append(
                {
                    "arm_id": arm_key,
                    "sys_prompt_id": sp,
                    "sys_prompt_name": sp_name.get(sp, sp),
                    "model_id": m,
                    "model_label": m_label.get(m, m),
                    **agg,
                }
            )

    sp_summary = [
        {
            "id": s["id"],
            "name": s["name"],
            **(_aggregate_bucket(by_sp[s["id"]], source) | sp_elo.get(s["id"], {})),
        }
        for s in sys_prompts
    ]
    model_summary = [
        {
            "id": m["id"],
            "label": m.get("label") or m["model_id"],
            "model_spec": m["model_id"],
            **(_aggregate_bucket(by_m[m["id"]], source) | m_elo.get(m["id"], {})),
        }
        for m in models
    ]

    categories = sorted(set((tp.get("category") or "Other") for tp in test_prompts))
    cat_breakdown = {
        "categories": categories,
        "by_sys_prompt": {
            cat: {sp: _aggregate_bucket(by_cat_sp[cat][sp], source)["overall"] for sp in sp_ids}
            for cat in categories
        },
        "by_model": {
            cat: {m: _aggregate_bucket(by_cat_m[cat][m], source)["overall"] for m in m_ids}
            for cat in categories
        },
    }

    overall_agg = _aggregate_bucket(all_items, source)
    return {
        "source": source,
        "summary": overall_agg | {"votes": len(votes)},
        "matrix": matrix,
        "arms": arms_list,
        "by_sys_prompt": sp_summary,
        "by_model": model_summary,
        "categories": cat_breakdown,
    }


# ---------------------------------------------------------------------------
# Storage & Live App State
# ---------------------------------------------------------------------------


def atomic_write_json(path: str, payload: Any) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{uuid.uuid4().hex[:8]}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


class EvalStore:
    def __init__(self, data_dir: str, config_path: str):
        self.data_dir = data_dir
        self.runs_dir = os.path.join(data_dir, "runs")
        self.workspace_path = os.path.join(data_dir, "workspace.json")
        self.config_path = config_path
        os.makedirs(self.runs_dir, exist_ok=True)

        self.cfg = load_bot_config(config_path)
        self.workspace = self._load_workspace()
        self.runs: dict[str, dict[str, Any]] = self._load_runs()
        self.active_tasks: dict[str, asyncio.Task[Any]] = {}
        self.judge_tasks: dict[str, asyncio.Task[Any]] = {}
        self.subscribers: set[asyncio.Queue[bytes]] = set()
        self._model_cache: dict[str, tuple[float, list[str]]] = {}

    def reload_providers(self) -> dict[str, dict[str, Any]]:
        self.cfg = load_bot_config(self.config_path)
        return get_providers(self.cfg)

    def _load_workspace(self) -> dict[str, Any]:
        if os.path.isfile(self.workspace_path):
            try:
                with open(self.workspace_path, encoding="utf-8") as f:
                    ws = json.load(f)
                ws.setdefault("system_prompts", default_system_prompts())
                ws.setdefault("models", default_models_from_config(self.cfg))
                ws.setdefault("test_prompts", default_test_prompts())
                ws.setdefault("judge_config", default_workspace(self.cfg)["judge_config"])
                return ws
            except Exception as e:
                log.warning("Failed reading %s (%s); recreating defaults", self.workspace_path, e)
        ws = default_workspace(self.cfg)
        atomic_write_json(self.workspace_path, ws)
        return ws

    def save_workspace(self) -> None:
        atomic_write_json(self.workspace_path, self.workspace)

    def _load_runs(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for name in sorted(os.listdir(self.runs_dir)):
            if not name.endswith(".json"):
                continue
            path = os.path.join(self.runs_dir, name)
            try:
                with open(path, encoding="utf-8") as f:
                    run = json.load(f)
                if run.get("status") == "running":
                    run["status"] = "interrupted"
                for r in (run.get("results") or {}).values():
                    if r.get("status") == "running":
                        r["status"] = "pending"
                out[run["id"]] = run
            except Exception as e:
                log.warning("Skipping corrupt run file %s: %s", path, e)
        return out

    def save_run(self, run_id: str) -> None:
        run = self.runs.get(run_id)
        if not run:
            return
        atomic_write_json(os.path.join(self.runs_dir, f"{run_id}.json"), run)

    def delete_run(self, run_id: str) -> bool:
        if run_id not in self.runs:
            return False
        if task := self.active_tasks.pop(run_id, None):
            task.cancel()
        if task := self.judge_tasks.pop(run_id, None):
            task.cancel()
        self.runs.pop(run_id, None)
        path = os.path.join(self.runs_dir, f"{run_id}.json")
        if os.path.exists(path):
            os.remove(path)
        return True

    def publish(self, event: str, data: Any) -> None:
        if not self.subscribers:
            return
        payload = f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n".encode()
        for q in list(self.subscribers):
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                pass

    def run_summary(self, run: dict[str, Any]) -> dict[str, Any]:
        results = list((run.get("results") or {}).values())
        done = sum(1 for r in results if r.get("status") == "done")
        errors = sum(1 for r in results if r.get("status") == "error")
        running = sum(1 for r in results if r.get("status") == "running")
        judged = sum(1 for r in results if rubric_overall(r.get("judge")) is not None)
        human = sum(1 for r in results if rubric_overall(r.get("human")) is not None)
        return {
            "id": run["id"],
            "name": run["name"],
            "created_at": run["created_at"],
            "status": run["status"],
            "judge_running": run["id"] in self.judge_tasks and not self.judge_tasks[run["id"]].done(),
            "sys_prompts": len(run.get("system_prompts") or []),
            "models": len(run.get("models") or []),
            "test_prompts": len(run.get("test_prompts") or []),
            "samples": run.get("samples", 1),
            "total": len(results),
            "done": done,
            "errors": errors,
            "running": running,
            "judged": judged,
            "human_rated": human,
            "votes": len(run.get("votes") or []),
        }


# ---------------------------------------------------------------------------
# LLM Execution: Joke Generation & LLM-as-Judge
# ---------------------------------------------------------------------------


def build_generation_messages(sys_prompt: dict[str, Any], test_prompt: dict[str, Any]) -> list[dict[str, str]]:
    msgs: list[dict[str, str]] = []
    system_text = (sys_prompt.get("system") or "").strip()
    if system_text:
        msgs.append({"role": "system", "content": system_text})
    for pair in sys_prompt.get("examples") or []:
        if isinstance(pair, (list, tuple)) and len(pair) == 2:
            msgs.append({"role": "user", "content": str(pair[0])})
            msgs.append({"role": "assistant", "content": str(pair[1])})
        elif isinstance(pair, dict) and "user" in pair and "assistant" in pair:
            msgs.append({"role": "user", "content": str(pair["user"])})
            msgs.append({"role": "assistant", "content": str(pair["assistant"])})
    msgs.append({"role": "user", "content": test_prompt["prompt"]})
    return msgs


async def generate_one_joke(
    providers: dict[str, dict[str, Any]],
    sys_prompt: dict[str, Any],
    model_cfg: dict[str, Any],
    test_prompt: dict[str, Any],
) -> dict[str, Any]:
    api, model_id, _ = get_client(model_cfg["model_id"], providers, timeout_s=75.0)
    messages = build_generation_messages(sys_prompt, test_prompt)

    extra_body: dict[str, Any] = {}
    if isinstance(model_cfg.get("params"), dict):
        extra_body.update(model_cfg["params"])
    if isinstance(sys_prompt.get("extra_params"), dict):
        extra_body.update(sys_prompt["extra_params"])

    kwargs: dict[str, Any] = {"model": model_id, "messages": messages}
    temp = sys_prompt.get("temperature")
    if isinstance(temp, (int, float)):
        kwargs["temperature"] = float(temp)
    max_tokens = sys_prompt.get("max_tokens")
    if isinstance(max_tokens, int) and max_tokens > 0:
        kwargs["max_tokens"] = max_tokens
    if extra_body:
        kwargs["extra_body"] = extra_body

    t0 = time.monotonic()
    resp = await api.chat.completions.create(**kwargs)
    ms = round((time.monotonic() - t0) * 1000)

    choice = resp.choices[0] if resp.choices else None
    raw_text = extract_text(choice.message.content) if choice and choice.message else ""
    text = raw_text.strip()
    finish_reason = getattr(choice, "finish_reason", None)
    return {
        "text": text,
        "raw_text": raw_text,
        "finish_reason": finish_reason,
        "ms": ms,
        "usage": extract_usage(resp),
        "heuristics": analyze_joke(text),
    }


def parse_json_object(raw: str) -> dict[str, Any]:
    s = (raw or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    start = s.find("{")
    end = s.rfind("}")
    if start != -1 and end != -1 and end > start:
        s = s[start : end + 1]
    data = json.loads(s)
    if not isinstance(data, dict):
        raise ValueError("Judge response was not a JSON object")
    return data


async def judge_one_joke(
    providers: dict[str, dict[str, Any]],
    judge_cfg: dict[str, Any],
    test_prompt: dict[str, Any],
    joke_text: str,
) -> dict[str, Any]:
    api, model_id, _ = get_client(judge_cfg["model_id"], providers, timeout_s=75.0)
    user_msg = (
        f"Category: {test_prompt.get('category', 'General')}\n"
        f"Prompt: {test_prompt.get('prompt', '')}\n"
        + (f"Specific criteria: {test_prompt['criteria']}\n" if test_prompt.get("criteria") else "")
        + f"\nCandidate joke:\n\"\"\"\n{joke_text}\n\"\"\""
    )
    kwargs: dict[str, Any] = {
        "model": model_id,
        "messages": [
            {"role": "system", "content": judge_cfg.get("system_prompt") or DEFAULT_JUDGE_SYSTEM},
            {"role": "user", "content": user_msg},
        ],
        "temperature": float(judge_cfg.get("temperature", 0.1)),
        "max_tokens": int(judge_cfg.get("max_tokens", 500)),
    }
    if judge_cfg.get("params"):
        kwargs["extra_body"] = dict(judge_cfg["params"])

    t0 = time.monotonic()
    resp = await api.chat.completions.create(**kwargs)
    ms = round((time.monotonic() - t0) * 1000)

    choice = resp.choices[0] if resp.choices else None
    raw = extract_text(choice.message.content) if choice and choice.message else ""
    parsed = parse_json_object(raw)

    out: dict[str, Any] = {
        "model_id": judge_cfg["model_id"],
        "ms": ms,
        "usage": extract_usage(resp),
        "verdict": str(parsed.get("verdict") or "")[:60],
        "critique": str(parsed.get("critique") or "")[:400],
        "judged_at": time.time(),
    }
    for d in RUBRIC_DIMS:
        v = parsed.get(d)
        if isinstance(v, (int, float)):
            out[d] = max(1, min(5, round(float(v), 1)))
    out["overall"] = rubric_overall(out)
    if out["overall"] is None:
        raise ValueError(f"Judge JSON missing rubric scores: {raw[:200]}")
    return out


async def execute_run_cells(store: EvalStore, run_id: str, cell_ids: list[str] | None = None) -> None:
    run = store.runs.get(run_id)
    if not run:
        return
    providers = store.reload_providers()
    sp_map = {s["id"]: s for s in run["system_prompts"]}
    m_map = {m["id"]: m for m in run["models"]}
    tp_map = {t["id"]: t for t in run["test_prompts"]}

    target_ids = cell_ids or [
        rid for rid, r in run["results"].items() if r.get("status") in ("pending", "error")
    ]
    if not target_ids:
        run["status"] = "completed"
        store.save_run(run_id)
        store.publish("run", store.run_summary(run))
        return

    run["status"] = "running"
    store.save_run(run_id)
    store.publish("run", store.run_summary(run))

    concurrency = max(1, min(20, int(run.get("concurrency") or 4)))
    sem = asyncio.Semaphore(concurrency)

    async def worker(rid: str) -> None:
        async with sem:
            cell = run["results"].get(rid)
            if not cell:
                return
            cell["status"] = "running"
            cell["error"] = None
            store.publish("cell", {"run_id": run_id, "cell": cell, "summary": store.run_summary(run)})
            try:
                res = await generate_one_joke(
                    providers,
                    sp_map[cell["sys_prompt_id"]],
                    m_map[cell["model_id"]],
                    tp_map[cell["test_prompt_id"]],
                )
                cell.update(res)
                cell["status"] = "done"
                cell["completed_at"] = time.time()
            except asyncio.CancelledError:
                cell["status"] = "pending"
                raise
            except Exception as e:
                cell["status"] = "error"
                cell["error"] = f"{type(e).__name__}: {e}"[:600]
            store.save_run(run_id)
            store.publish("cell", {"run_id": run_id, "cell": cell, "summary": store.run_summary(run)})

    tasks = [asyncio.create_task(worker(rid)) for rid in target_ids]
    try:
        await asyncio.gather(*tasks)
        run["status"] = "completed"
    except asyncio.CancelledError:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        run["status"] = "cancelled"
        raise
    finally:
        store.save_run(run_id)
        store.publish("run", store.run_summary(run))


async def execute_judge(
    store: EvalStore,
    run_id: str,
    judge_cfg: dict[str, Any],
    only_unjudged: bool = True,
    concurrency: int = 4,
) -> None:
    run = store.runs.get(run_id)
    if not run:
        return
    providers = store.reload_providers()
    tp_map = {t["id"]: t for t in run["test_prompts"]}
    target_ids = [
        rid
        for rid, r in run["results"].items()
        if r.get("status") == "done"
        and (not only_unjudged or rubric_overall(r.get("judge")) is None)
    ]
    store.publish("run", store.run_summary(run))
    if not target_ids:
        return

    sem = asyncio.Semaphore(max(1, min(12, concurrency)))

    async def worker(rid: str) -> None:
        async with sem:
            cell = run["results"].get(rid)
            if not cell or not (cell.get("text") or "").strip():
                return
            try:
                j = await judge_one_joke(providers, judge_cfg, tp_map[cell["test_prompt_id"]], cell["text"])
                cell["judge"] = j
            except asyncio.CancelledError:
                raise
            except Exception as e:
                cell["judge"] = {
                    "model_id": judge_cfg["model_id"],
                    "error": f"{type(e).__name__}: {e}"[:400],
                    "judged_at": time.time(),
                }
            store.save_run(run_id)
            store.publish("cell", {"run_id": run_id, "cell": cell, "summary": store.run_summary(run)})

    tasks = [asyncio.create_task(worker(rid)) for rid in target_ids]
    try:
        await asyncio.gather(*tasks)
    except asyncio.CancelledError:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    finally:
        store.save_run(run_id)
        store.publish("run", store.run_summary(run))


# ---------------------------------------------------------------------------
# Blind Arena Matchmaker
# ---------------------------------------------------------------------------


def pick_arena_pair(
    run: dict[str, Any],
    mode: str = "all",
    category: str = "",
) -> dict[str, Any] | None:
    """Pick an informative blind pair (A, B) for the same test prompt.

    mode:
      - 'all': any two different (sys_prompt, model) arms
      - 'prompts': same model, different system prompts
      - 'models': same system prompt, different models
    """
    tp_map = {t["id"]: t for t in run.get("test_prompts") or []}
    done_by_tp: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in (run.get("results") or {}).values():
        if r.get("status") != "done" or not (r.get("text") or "").strip():
            continue
        tp = tp_map.get(r["test_prompt_id"])
        if not tp:
            continue
        if category and (tp.get("category") or "") != category:
            continue
        done_by_tp[r["test_prompt_id"]].append(r)

    pair_counts: dict[tuple[str, str], int] = defaultdict(int)
    arm_counts: dict[str, int] = defaultdict(int)
    results = run.get("results") or {}
    for v in run.get("votes") or []:
        a, b = v.get("left_id", ""), v.get("right_id", "")
        pair_counts[tuple(sorted((a, b)))] += 1
        for rid in (a, b):
            if r := results.get(rid):
                arm_counts[f"{r['sys_prompt_id']}::{r['model_id']}"] += 1

    candidates: list[tuple[int, float, dict[str, Any], dict[str, Any]]] = []
    for tp_id, cells in done_by_tp.items():
        if len(cells) < 2:
            continue
        for a, b in itertools.combinations(cells, 2):
            if a["sys_prompt_id"] == b["sys_prompt_id"] and a["model_id"] == b["model_id"]:
                continue
            if mode == "prompts" and a["model_id"] != b["model_id"]:
                continue
            if mode == "models" and a["sys_prompt_id"] != b["sys_prompt_id"]:
                continue
            # Avoid trivial exact-duplicate tie pairs if possible unless nothing else exists
            same_text = (a.get("text") or "").strip() == (b.get("text") or "").strip()
            p_cnt = pair_counts[tuple(sorted((a["id"], b["id"])))]
            a_cnt = arm_counts[f"{a['sys_prompt_id']}::{a['model_id']}"] + arm_counts[f"{b['sys_prompt_id']}::{b['model_id']}"]
            priority = p_cnt * 1000 + (50 if same_text else 0) + a_cnt
            candidates.append((priority, random.random(), a, b))

    if not candidates:
        return None
    candidates.sort(key=lambda x: (x[0], x[1]))
    _, _, a, b = candidates[0]
    if random.random() < 0.5:
        a, b = b, a
    tp = tp_map[a["test_prompt_id"]]
    return {
        "test_prompt": tp,
        "left": {"id": a["id"], "text": a["text"], "heuristics": a.get("heuristics")},
        "right": {"id": b["id"], "text": b["text"], "heuristics": b.get("heuristics")},
        "remaining_unseen_pairs": sum(1 for c in candidates if c[0] < 1000),
        "total_candidate_pairs": len(candidates),
    }


# ---------------------------------------------------------------------------
# HTTP API Routes
# ---------------------------------------------------------------------------


def make_app(store: EvalStore) -> web.Application:
    app = web.Application()

    async def index(request: web.Request) -> web.StreamResponse:
        return web.FileResponse(HTML_PATH, headers={"Cache-Control": "no-cache"})

    async def api_bootstrap(request: web.Request) -> web.Response:
        providers = store.reload_providers()
        runs = sorted(
            (store.run_summary(r) for r in store.runs.values()),
            key=lambda x: x["created_at"],
            reverse=True,
        )
        return web.json_response(
            {
                "providers": [
                    {"name": name, "has_key": bool(p.get("api_key"))}
                    for name, p in sorted(providers.items())
                ],
                "workspace": store.workspace,
                "runs": runs,
                "default_judge_prompt": DEFAULT_JUDGE_SYSTEM,
            }
        )

    async def api_provider_models(request: web.Request) -> web.Response:
        name = request.match_info["name"]
        providers = store.reload_providers()
        if name not in providers:
            return web.json_response({"error": f"Unknown provider {name!r}"}, status=404)
        now = time.time()
        cached = store._model_cache.get(name)
        if cached and now - cached[0] < 300 and request.query.get("refresh") != "1":
            return web.json_response({"provider": name, "models": cached[1]})
        p = providers[name]
        try:
            api = AsyncOpenAI(
                base_url=p["base_url"],
                api_key=p.get("api_key") or "sk-no-key-required",
                timeout=httpx.Timeout(15.0, connect=8.0),
                max_retries=0,
            )
            listing = await api.models.list()
            ids = sorted({f"{name}/{m.id}" for m in listing.data if getattr(m, "id", None)})
            store._model_cache[name] = (now, ids)
            return web.json_response({"provider": name, "models": ids})
        except Exception as e:
            return web.json_response({"error": f"{type(e).__name__}: {e}"}, status=502)

    async def api_test_model(request: web.Request) -> web.Response:
        body = await request.json()
        model_spec = (body.get("model_id") or "").strip()
        params = body.get("params") or {}
        providers = store.reload_providers()
        try:
            api, model_id, _ = get_client(model_spec, providers, timeout_s=25.0)
            kwargs: dict[str, Any] = {
                "model": model_id,
                "messages": [{"role": "user", "content": "Say 'pong' and nothing else."}],
                "max_tokens": 20,
                "temperature": 0.0,
            }
            if params:
                kwargs["extra_body"] = params
            t0 = time.monotonic()
            resp = await api.chat.completions.create(**kwargs)
            ms = round((time.monotonic() - t0) * 1000)
            reply = extract_text(resp.choices[0].message.content).strip() if resp.choices else ""
            return web.json_response({"ok": True, "ms": ms, "reply": reply, "usage": extract_usage(resp)})
        except Exception as e:
            return web.json_response({"ok": False, "error": f"{type(e).__name__}: {e}"}, status=400)

    async def api_save_workspace(request: web.Request) -> web.Response:
        body = await request.json()
        for key in ("system_prompts", "models", "test_prompts", "judge_config"):
            if key in body:
                store.workspace[key] = body[key]
        store.save_workspace()
        return web.json_response({"ok": True, "workspace": store.workspace})

    async def api_import_bee_prompts(request: web.Request) -> web.Response:
        try:
            from bot import bee
        except Exception as e:
            return web.json_response({"error": f"Could not import bot/bee.py: {e}"}, status=400)

        existing = {s["id"] for s in store.workspace["system_prompts"]}
        added = []
        for lang, label in (("en", "Scintilla Bee (EN)"), ("ru", "Scintilla Bee (RU)")):
            sp_id = f"sp_scintilla_{lang}"
            if sp_id in existing:
                continue
            p = bee.PROMPTS[lang]
            item = {
                "id": sp_id,
                "name": label,
                "description": f"Imported directly from bot/bee.py PROMPTS[{lang!r}] with few-shot buzzing examples.",
                "lang": lang,
                "system": p["system"],
                "examples": [[u, a] for u, a in p["examples"]],
                "temperature": 0.7,
                "max_tokens": 280,
                "extra_params": {},
            }
            store.workspace["system_prompts"].append(item)
            added.append(item)
        store.save_workspace()
        return web.json_response({"ok": True, "added": len(added), "workspace": store.workspace})

    async def api_create_run(request: web.Request) -> web.Response:
        body = await request.json()
        sp_ids = set(body.get("sys_prompt_ids") or [])
        m_ids = set(body.get("model_ids") or [])
        tp_ids = set(body.get("test_prompt_ids") or [])

        sys_prompts = [s for s in store.workspace["system_prompts"] if s["id"] in sp_ids]
        models = [m for m in store.workspace["models"] if m["id"] in m_ids]
        test_prompts = [t for t in store.workspace["test_prompts"] if t["id"] in tp_ids]

        if not sys_prompts or not models or not test_prompts:
            return web.json_response(
                {"error": "Select at least 1 system prompt, 1 model, and 1 test prompt."},
                status=400,
            )

        samples = max(1, min(10, int(body.get("samples") or 1)))
        concurrency = max(1, min(20, int(body.get("concurrency") or 4)))
        now = time.time()
        run_id = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:5]
        name = (body.get("name") or "").strip() or f"Run {datetime.fromtimestamp(now).strftime('%b %d %H:%M')}"

        results: dict[str, dict[str, Any]] = {}
        for sp in sys_prompts:
            for m in models:
                for tp in test_prompts:
                    for s_idx in range(samples):
                        rid = f"{sp['id']}__{m['id']}__{tp['id']}__{s_idx}"
                        results[rid] = {
                            "id": rid,
                            "sys_prompt_id": sp["id"],
                            "model_id": m["id"],
                            "test_prompt_id": tp["id"],
                            "sample_idx": s_idx,
                            "status": "pending",
                            "text": "",
                            "error": None,
                            "ms": None,
                            "usage": None,
                            "heuristics": None,
                            "human": None,
                            "judge": None,
                        }

        run = {
            "id": run_id,
            "name": name,
            "created_at": now,
            "status": "running",
            "samples": samples,
            "concurrency": concurrency,
            "system_prompts": json.loads(json.dumps(sys_prompts)),
            "models": json.loads(json.dumps(models)),
            "test_prompts": json.loads(json.dumps(test_prompts)),
            "results": results,
            "votes": [],
        }
        store.runs[run_id] = run
        store.save_run(run_id)

        if not body.get("dry_create"):
            task = asyncio.create_task(execute_run_cells(store, run_id))
            store.active_tasks[run_id] = task
        else:
            run["status"] = "paused"
            store.save_run(run_id)

        return web.json_response({"ok": True, "run_id": run_id, "summary": store.run_summary(run)})

    async def api_get_run(request: web.Request) -> web.Response:
        run_id = request.match_info["run_id"]
        run = store.runs.get(run_id)
        if not run:
            return web.json_response({"error": "Run not found"}, status=404)
        source = request.query.get("source") or "combined"
        return web.json_response(
            {
                "run": run,
                "summary": store.run_summary(run),
                "analytics": compute_analytics(run, source=source),
            }
        )

    async def api_rename_run(request: web.Request) -> web.Response:
        run_id = request.match_info["run_id"]
        run = store.runs.get(run_id)
        if not run:
            return web.json_response({"error": "Run not found"}, status=404)
        body = await request.json()
        if name := (body.get("name") or "").strip():
            run["name"] = name
            store.save_run(run_id)
            store.publish("run", store.run_summary(run))
        return web.json_response({"ok": True, "summary": store.run_summary(run)})

    async def api_delete_run(request: web.Request) -> web.Response:
        run_id = request.match_info["run_id"]
        if not store.delete_run(run_id):
            return web.json_response({"error": "Run not found"}, status=404)
        return web.json_response({"ok": True})

    async def api_cancel_run(request: web.Request) -> web.Response:
        run_id = request.match_info["run_id"]
        if task := store.active_tasks.get(run_id):
            task.cancel()
        return web.json_response({"ok": True})

    async def api_retry_run(request: web.Request) -> web.Response:
        run_id = request.match_info["run_id"]
        run = store.runs.get(run_id)
        if not run:
            return web.json_response({"error": "Run not found"}, status=404)
        if (t := store.active_tasks.get(run_id)) and not t.done():
            return web.json_response({"error": "Run is already active"}, status=409)
        body = await request.json() if request.can_read_body else {}
        cell_ids = body.get("cell_ids") if isinstance(body, dict) else None
        task = asyncio.create_task(execute_run_cells(store, run_id, cell_ids=cell_ids))
        store.active_tasks[run_id] = task
        return web.json_response({"ok": True, "summary": store.run_summary(run)})

    async def api_rate_cell(request: web.Request) -> web.Response:
        run_id = request.match_info["run_id"]
        cell_id = request.match_info["cell_id"]
        run = store.runs.get(run_id)
        if not run or cell_id not in run["results"]:
            return web.json_response({"error": "Cell not found"}, status=404)
        body = await request.json()
        cell = run["results"][cell_id]
        if body.get("clear"):
            cell["human"] = None
        else:
            human: dict[str, Any] = dict(cell.get("human") or {})
            for d in RUBRIC_DIMS:
                if d in body and body[d] is not None:
                    human[d] = max(1, min(5, round(float(body[d]), 1)))
            if "overall" in body and body["overall"] is not None and not any(d in body for d in RUBRIC_DIMS):
                val = max(1, min(5, round(float(body["overall"]), 1)))
                human["overall"] = val
            else:
                ov = rubric_overall(human)
                if ov is not None:
                    human["overall"] = ov
            if "note" in body:
                human["note"] = str(body["note"] or "")[:500]
            human["updated_at"] = time.time()
            cell["human"] = human
        store.save_run(run_id)
        source = request.query.get("source") or "combined"
        return web.json_response(
            {
                "ok": True,
                "cell": cell,
                "summary": store.run_summary(run),
                "analytics": compute_analytics(run, source=source),
            }
        )

    async def api_run_judge(request: web.Request) -> web.Response:
        run_id = request.match_info["run_id"]
        run = store.runs.get(run_id)
        if not run:
            return web.json_response({"error": "Run not found"}, status=404)
        if (t := store.judge_tasks.get(run_id)) and not t.done():
            return web.json_response({"error": "Judge already running for this run"}, status=409)
        body = await request.json() if request.can_read_body else {}
        judge_cfg = dict(store.workspace.get("judge_config") or {})
        if isinstance(body, dict) and body.get("judge_config"):
            judge_cfg.update(body["judge_config"])
        only_unjudged = bool(body.get("only_unjudged", True)) if isinstance(body, dict) else True
        concurrency = int(body.get("concurrency", 4)) if isinstance(body, dict) else 4
        if not judge_cfg.get("model_id"):
            return web.json_response({"error": "Configure a judge model first."}, status=400)
        task = asyncio.create_task(execute_judge(store, run_id, judge_cfg, only_unjudged, concurrency))
        store.judge_tasks[run_id] = task
        return web.json_response({"ok": True, "summary": store.run_summary(run)})

    async def api_cancel_judge(request: web.Request) -> web.Response:
        run_id = request.match_info["run_id"]
        if task := store.judge_tasks.get(run_id):
            task.cancel()
        return web.json_response({"ok": True})

    async def api_arena_next(request: web.Request) -> web.Response:
        run_id = request.match_info["run_id"]
        run = store.runs.get(run_id)
        if not run:
            return web.json_response({"error": "Run not found"}, status=404)
        mode = request.query.get("mode") or "all"
        category = request.query.get("category") or ""
        pair = pick_arena_pair(run, mode=mode, category=category)
        return web.json_response({"pair": pair})

    async def api_arena_vote(request: web.Request) -> web.Response:
        run_id = request.match_info["run_id"]
        run = store.runs.get(run_id)
        if not run:
            return web.json_response({"error": "Run not found"}, status=404)
        body = await request.json()
        left_id = body.get("left_id")
        right_id = body.get("right_id")
        winner = body.get("winner")
        if winner not in ("left", "right", "tie", "both_bad"):
            return web.json_response({"error": "Invalid winner"}, status=400)
        left = run["results"].get(left_id)
        right = run["results"].get(right_id)
        if not left or not right:
            return web.json_response({"error": "Unknown candidate ids"}, status=404)

        vote = {
            "id": uuid.uuid4().hex[:10],
            "at": time.time(),
            "test_prompt_id": left["test_prompt_id"],
            "left_id": left_id,
            "right_id": right_id,
            "winner": winner,
        }
        run.setdefault("votes", []).append(vote)
        store.save_run(run_id)

        sp_map = {s["id"]: s["name"] for s in run["system_prompts"]}
        m_map = {m["id"]: m.get("label") or m["model_id"] for m in run["models"]}
        reveal = {
            "left": {
                "sys_prompt": sp_map.get(left["sys_prompt_id"], left["sys_prompt_id"]),
                "model": m_map.get(left["model_id"], left["model_id"]),
            },
            "right": {
                "sys_prompt": sp_map.get(right["sys_prompt_id"], right["sys_prompt_id"]),
                "model": m_map.get(right["model_id"], right["model_id"]),
            },
        }
        source = request.query.get("source") or "combined"
        return web.json_response(
            {
                "ok": True,
                "vote": vote,
                "reveal": reveal,
                "summary": store.run_summary(run),
                "analytics": compute_analytics(run, source=source),
            }
        )

    async def api_arena_undo(request: web.Request) -> web.Response:
        run_id = request.match_info["run_id"]
        run = store.runs.get(run_id)
        if not run:
            return web.json_response({"error": "Run not found"}, status=404)
        votes = run.get("votes") or []
        removed = votes.pop() if votes else None
        store.save_run(run_id)
        source = request.query.get("source") or "combined"
        return web.json_response(
            {
                "ok": True,
                "removed": removed,
                "summary": store.run_summary(run),
                "analytics": compute_analytics(run, source=source),
            }
        )

    async def api_export_run(request: web.Request) -> web.Response:
        run_id = request.match_info["run_id"]
        run = store.runs.get(run_id)
        if not run:
            return web.json_response({"error": "Run not found"}, status=404)
        fmt = (request.query.get("format") or "json").lower()
        safe_id = re.sub(r"[^a-zA-Z0-9_-]", "_", run_id)
        if fmt == "csv":
            sp_map = {s["id"]: s["name"] for s in run["system_prompts"]}
            m_map = {m["id"]: m.get("label") or m["model_id"] for m in run["models"]}
            tp_map = {t["id"]: t for t in run["test_prompts"]}
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(
                [
                    "result_id", "sys_prompt", "model", "category", "test_prompt", "sample_idx",
                    "status", "joke", "words", "format_clean", "cliches", "ms",
                    "human_overall", "judge_overall", "judge_funniness", "judge_originality",
                    "judge_timing", "judge_adherence", "judge_critique", "error",
                ]
            )
            for r in run["results"].values():
                tp = tp_map.get(r["test_prompt_id"]) or {}
                h = r.get("heuristics") or {}
                hum = r.get("human") or {}
                jdg = r.get("judge") or {}
                w.writerow(
                    [
                        r["id"],
                        sp_map.get(r["sys_prompt_id"], r["sys_prompt_id"]),
                        m_map.get(r["model_id"], r["model_id"]),
                        tp.get("category", ""),
                        tp.get("prompt", ""),
                        r.get("sample_idx", 0),
                        r.get("status", ""),
                        r.get("text", ""),
                        h.get("words", ""),
                        h.get("format_clean", ""),
                        ";".join(h.get("cliche_hits") or []),
                        r.get("ms", ""),
                        rubric_overall(hum) or "",
                        rubric_overall(jdg) or "",
                        jdg.get("funniness", ""),
                        jdg.get("originality", ""),
                        jdg.get("timing", ""),
                        jdg.get("adherence", ""),
                        jdg.get("critique", ""),
                        r.get("error", ""),
                    ]
                )
            return web.Response(
                text=buf.getvalue(),
                content_type="text/csv",
                headers={"Content-Disposition": f'attachment; filename="joke-eval-{safe_id}.csv"'},
            )
        payload = {"run": run, "analytics": compute_analytics(run)}
        return web.Response(
            text=json.dumps(payload, ensure_ascii=False, indent=2),
            content_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="joke-eval-{safe_id}.json"'},
        )

    async def sse_events(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(
            headers={
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            }
        )
        await resp.prepare(request)
        q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=1000)
        store.subscribers.add(q)
        try:
            await resp.write(b"event: hello\ndata: {}\n\n")
            while True:
                try:
                    msg = await asyncio.wait_for(q.get(), 15)
                except asyncio.TimeoutError:
                    msg = b": ping\n\n"
                await resp.write(msg)
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            store.subscribers.discard(q)
        return resp

    app.router.add_get("/", index)
    app.router.add_get("/events", sse_events)
    app.router.add_get("/api/bootstrap", api_bootstrap)
    app.router.add_get("/api/providers/{name}/models", api_provider_models)
    app.router.add_post("/api/models/test", api_test_model)
    app.router.add_put("/api/workspace", api_save_workspace)
    app.router.add_post("/api/workspace/import-bee", api_import_bee_prompts)
    app.router.add_post("/api/runs", api_create_run)
    app.router.add_get("/api/runs/{run_id}", api_get_run)
    app.router.add_patch("/api/runs/{run_id}", api_rename_run)
    app.router.add_delete("/api/runs/{run_id}", api_delete_run)
    app.router.add_post("/api/runs/{run_id}/cancel", api_cancel_run)
    app.router.add_post("/api/runs/{run_id}/retry", api_retry_run)
    app.router.add_post("/api/runs/{run_id}/cells/{cell_id}/rate", api_rate_cell)
    app.router.add_post("/api/runs/{run_id}/judge", api_run_judge)
    app.router.add_post("/api/runs/{run_id}/judge/cancel", api_cancel_judge)
    app.router.add_get("/api/runs/{run_id}/arena/next", api_arena_next)
    app.router.add_post("/api/runs/{run_id}/arena/vote", api_arena_vote)
    app.router.add_post("/api/runs/{run_id}/arena/undo", api_arena_undo)
    app.router.add_get("/api/runs/{run_id}/export", api_export_run)
    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="LLM Joke Writing Eval Benchmark Panel")
    parser.add_argument("--host", default=os.environ.get("JOKE_EVAL_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("JOKE_EVAL_PORT", "8771")))
    parser.add_argument("--data-dir", default=DEFAULT_DATA_DIR)
    parser.add_argument("--config", default=DEFAULT_CONFIG_PATH)
    args = parser.parse_args()

    store = EvalStore(data_dir=args.data_dir, config_path=args.config)
    app = make_app(store)
    log.info("Joke Eval Panel on http://%s:%s (data: %s)", args.host, args.port, os.path.abspath(args.data_dir))
    web.run_app(app, host=args.host, port=args.port, access_log=None, print=None)


if __name__ == "__main__":
    main()
