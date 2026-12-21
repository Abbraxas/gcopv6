"""Chat completions with every provider you give a key for. Put ANY of these in the environment and the chatbot uses it,
falling back to the next one when a provider fails. Several keys for one provider can be separated by spaces, commas or new lines.

  Cloudflare   CF_ACCOUNT_ID + CF_API_TOKEN          Groq        GROQ_API_KEY
  Gemini       GEMINI_API_KEY (or GOOGLE_GEMINI_API_KEY)    OpenAI      OPENAI_API_KEY
  Claude       ANTHROPIC_API_KEY (or CLAUDE_API_KEY)        OpenRouter  OPENROUTER_API_KEY
  Grok (xAI)   XAI_API_KEY (or GROK_API_KEY)         DeepSeek    DEEPSEEK_API_KEY
  Mistral      MISTRAL_API_KEY                       Together    TOGETHER_API_KEY
  Any OpenAI-style API: AI_API_KEY + AI_BASE_URL (full chat completions URL) + AI_MODEL

Models can be chosen with GROQ_MODEL, GEMINI_MODEL, OPENAI_MODEL, CLAUDE_MODEL, CF_CHAT_MODEL, OPENROUTER_MODEL, XAI_MODEL,
DEEPSEEK_MODEL, MISTRAL_MODEL, TOGETHER_MODEL. AI_PROVIDERS=groq,gemini sets the order. Without any key a free fallback is tried last."""
import itertools
import os
import re

_ROTATE = itertools.count()

OPENAI_STYLE = {
    # name: (keys env names, url, default models, token parameter)
    "groq": (("GROQ_API_KEY",), "https://api.groq.com/openai/v1/chat/completions", ["openai/gpt-oss-120b", "openai/gpt-oss-20b"], "max_tokens"),
    "openai": (("OPENAI_API_KEY",), "https://api.openai.com/v1/chat/completions", ["gpt-5-mini", "gpt-4.1-mini", "gpt-4o-mini"], "max_completion_tokens"),
    "openrouter": (("OPENROUTER_API_KEY",), "https://openrouter.ai/api/v1/chat/completions", ["openrouter/auto"], "max_tokens"),
    "xai": (("XAI_API_KEY", "GROK_API_KEY"), "https://api.x.ai/v1/chat/completions", ["grok-4-fast", "grok-3-mini"], "max_tokens"),
    "deepseek": (("DEEPSEEK_API_KEY",), "https://api.deepseek.com/chat/completions", ["deepseek-chat"], "max_tokens"),
    "mistral": (("MISTRAL_API_KEY",), "https://api.mistral.ai/v1/chat/completions", ["mistral-small-latest"], "max_tokens"),
    "together": (("TOGETHER_API_KEY",), "https://api.together.xyz/v1/chat/completions", ["meta-llama/Llama-3.3-70B-Instruct-Turbo"], "max_tokens"),
}
MODEL_ENV = {"groq": "GROQ_MODEL", "openai": "OPENAI_MODEL", "openrouter": "OPENROUTER_MODEL", "xai": "XAI_MODEL", "deepseek": "DEEPSEEK_MODEL",
             "mistral": "MISTRAL_MODEL", "together": "TOGETHER_MODEL"}
CF_MODELS = ["@cf/google/gemma-4-26b-a4b-it", "@cf/zai-org/glm-4.7-flash", "@cf/moonshotai/kimi-k2.6"]
GEMINI_MODELS = ["gemini-3.8-flash", "gemini-3.7-flash"]
CLAUDE_MODELS = ["claude-haiku-5-5", "claude-sonnet-5-5"]
ORDER = ["cloudflare", "groq", "gemini", "openai", "claude", "openrouter", "xai", "deepseek", "mistral", "together", "custom"]
TUNING = ("temperature", "top_p", "reasoning_effort", "max_tokens", "max_completion_tokens")


def _keys(*names):
    """Every key found in the given variables, split on spaces, commas, semicolons and new lines. '0' and blanks are ignored."""
    found = []
    for n in names:
        found += [k for k in re.split(r"[\s,;]+", os.getenv(n) or "") if k and k != "0"]
    return list(dict.fromkeys(found))


def _models(env_name, defaults):
    first = (os.getenv(env_name) or "").strip()
    return list(dict.fromkeys(([first] if first else []) + defaults))


def providers() -> dict:
    """name -> list of keys, for every provider that has at least one key."""
    out = {}
    accounts, tokens = _keys("CF_ACCOUNT_ID"), _keys("CF_API_TOKEN")
    if accounts and tokens:
        out["cloudflare"] = tokens
    for name, (envs, *_rest) in OPENAI_STYLE.items():
        if _keys(*envs):
            out[name] = _keys(*envs)
    if _keys("GEMINI_API_KEY", "GOOGLE_GEMINI_API_KEY"):
        out["gemini"] = _keys("GEMINI_API_KEY", "GOOGLE_GEMINI_API_KEY")
    if _keys("ANTHROPIC_API_KEY", "CLAUDE_API_KEY"):
        out["claude"] = _keys("ANTHROPIC_API_KEY", "CLAUDE_API_KEY")
    if _keys("AI_API_KEY") and (os.getenv("AI_BASE_URL") or "").strip():
        out["custom"] = _keys("AI_API_KEY")
    return out


def configured() -> list:
    return list(providers())


def _order(names):
    wanted = [x.strip().lower() for x in re.split(r"[,\s]+", os.getenv("AI_PROVIDERS") or "") if x.strip()]
    first = [n for n in wanted if n in names]
    return first + [n for n in ORDER if n in names and n not in first]


def _rotate(keys):
    """A different key goes first every call, so several keys share the load."""
    i = next(_ROTATE) % len(keys)
    return keys[i:] + keys[:i]


def _text(data):
    """Reads the answer from the reply shapes of OpenAI-style APIs and Cloudflare."""
    if not isinstance(data, dict):
        return ""
    result = data.get("result") if isinstance(data.get("result"), dict) else data
    reply = result.get("response")
    if not reply:
        msg = ((result.get("choices") or [{}])[0].get("message") or {})
        reply = msg.get("content")
        if isinstance(reply, list):
            reply = "".join(p.get("text", "") for p in reply if isinstance(p, dict))
    return str(reply).strip() if reply else ""


async def _post(session, url, headers, payload):
    """POST JSON. On a 400 the tuning parameters are dropped once and the request repeated (not every model accepts them)."""
    for attempt in range(2):
        async with session.post(url, headers=headers, json=payload) as r:
            if r.status == 200:
                return await r.json(content_type=None)
            body = (await r.text())[:160]
            if r.status == 400 and attempt == 0 and any(k in payload for k in TUNING):
                payload = {k: v for k, v in payload.items() if k not in TUNING}
                continue
            print(f"[AI] {url.split('//')[1].split('/')[0]} answered {r.status}: {body}")
            return None
    return None


async def _openai_style(session, name, key, messages):
    envs, url, defaults, token_param = OPENAI_STYLE[name]
    for model in _models(MODEL_ENV[name], defaults):
        payload = {"model": model, "messages": messages, token_param: 500, "temperature": 0.9}
        if name in ("groq", "openai"):
            payload["reasoning_effort"] = "low"
        text = _text(await _post(session, url, {"Authorization": f"Bearer {key}"}, payload))
        if text:
            return text
    return ""


async def _custom(session, key, messages):
    url, model = os.getenv("AI_BASE_URL").strip(), (os.getenv("AI_MODEL") or "gpt-4o-mini").strip()
    return _text(await _post(session, url, {"Authorization": f"Bearer {key}"}, {"model": model, "messages": messages, "max_tokens": 500, "temperature": 0.9}))


async def _cloudflare(session, key, messages):
    accounts = _keys("CF_ACCOUNT_ID")
    account = accounts[min(len(accounts) - 1, _keys("CF_API_TOKEN").index(key))] if accounts else ""
    for model in _models("CF_CHAT_MODEL", CF_MODELS):
        text = _text(await _post(session, f"https://api.cloudflare.com/client/v4/accounts/{account}/ai/run/{model}",
                                 {"Authorization": f"Bearer {key}"}, {"messages": messages, "max_tokens": 400, "temperature": 0.9}))
        if text:
            return text
    return ""


async def _gemini(session, key, messages):
    system = "\n".join(m["content"] for m in messages if m["role"] == "system")
    contents = [{"role": "model" if m["role"] == "assistant" else "user", "parts": [{"text": m["content"]}]} for m in messages if m["role"] != "system"]
    for model in _models("GEMINI_MODEL", GEMINI_MODELS):
        data = await _post(session, f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent", {"x-goog-api-key": key},
                           {"systemInstruction": {"parts": [{"text": system}]}, "contents": contents,
                            "generationConfig": {"temperature": 0.9, "maxOutputTokens": 500}})
        try:
            parts = data["candidates"][0]["content"]["parts"] if data else []
            text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
        except (KeyError, IndexError, TypeError):
            text = ""
        if text:
            return text
    return ""


async def _claude(session, key, messages):
    system = "\n".join(m["content"] for m in messages if m["role"] == "system")
    turns = [{"role": m["role"], "content": m["content"]} for m in messages if m["role"] in ("user", "assistant")]
    for model in _models("CLAUDE_MODEL", CLAUDE_MODELS) if not os.getenv("ANTHROPIC_MODEL") else _models("ANTHROPIC_MODEL", CLAUDE_MODELS):
        data = await _post(session, "https://api.anthropic.com/v1/messages", {"x-api-key": key, "anthropic-version": "2023-06-01"},
                           {"model": model, "max_tokens": 500, "system": system, "messages": turns, "temperature": 0.9})
        try:
            text = "".join(b.get("text", "") for b in (data or {}).get("content", []) if b.get("type") == "text").strip()
        except (AttributeError, TypeError):
            text = ""
        if text:
            return text
    return ""


async def _keyless(session, messages):
    """Last resort, no key. May stop working at any time."""
    return _text(await _post(session, "https://text.pollinations.ai/openai", {}, {"model": "openai", "messages": messages}))


async def complete(session, messages) -> str:
    """Tries every provider that has a key (and every key of it) and returns the first answer, or '' when all failed."""
    have = providers()
    for name in _order(list(have)):
        for key in _rotate(have[name])[:4]:
            try:
                if name == "cloudflare":
                    text = await _cloudflare(session, key, messages)
                elif name == "gemini":
                    text = await _gemini(session, key, messages)
                elif name == "claude":
                    text = await _claude(session, key, messages)
                elif name == "custom":
                    text = await _custom(session, key, messages)
                else:
                    text = await _openai_style(session, name, key, messages)
                if text:
                    return text
            except Exception as e:
                print(f"[AI] {name} failed: {type(e).__name__}: {e}")
    try:
        return await _keyless(session, messages)
    except Exception as e:
        print(f"[AI] keyless failed: {type(e).__name__}: {e}")
        return ""
