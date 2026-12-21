"""Rich message layer: every text message and edit the bot sends becomes a Bot API rich message
(in-message coloured buttons, premium emoji, rich text). If anything is not possible, the original sending code runs, so nothing breaks.

Installed once from AxiomX/__init__.py with `install(TOKEN)`. It patches python-telegram-bot (ExtBot) and the Pyrogram/Kurigram bot client.
Photo and video captions stay classic messages, because Telegram has no rich media captions.
"""
import asyncio
import html as _html
import json
import logging
import os
import re
from collections import OrderedDict, defaultdict
from datetime import datetime
from types import SimpleNamespace

import aiohttp

log = logging.getLogger("rich_layer")


def _note(message, *args):
    """Printed (not logged) so it shows in the Heroku logs."""
    try:
        print("[RICH] " + (message % args if args else message))
    except Exception:
        pass
TOKEN = ""
RICH_ON = os.getenv("RICH_MESSAGES", "1").lower() not in ("0", "false", "off", "no")
HERE = os.path.dirname(os.path.abspath(__file__))
PREMIUM: dict = {}        # emoji character -> custom emoji id
OVERRIDES: dict = {}      # characters the owner set by hand with /setemoji (they win over packs)
PACKS: dict = {}          # pack name -> [[character, id], ...]
RICH_MSGS: "OrderedDict" = OrderedDict()   # (chat_id, message_id) -> image url, so help screens can be edited later
_session = None
_loaded = False
OWNER = 0
PREMIUM_MODE = os.getenv("PREMIUM_EMOJI", "auto").strip().lower()          # auto = follow the owner, 1 = always on, 0 = always off
PREMIUM_OK = PREMIUM_MODE not in ("0", "false", "off", "no")   # does the owner have Telegram Premium? Custom emoji only work then.
MEDIA_SPOILER = os.getenv("MEDIA_SPOILER", "1").lower() not in ("0", "false", "off", "no")

# ------------------------------------------------------------------ emoji
_BMP = "".join(sorted(set(
    "☀☁☂☃☄☎☑☔☕☘☝☠☢☣☦☪☮☯☸☹☺♀♂♟♠♣♥♦♨♻♾♿⚒⚓⚔⚕⚖⚗⚙⚛⚜⚠⚡⚧⚪⚫⚰⚱⚽⚾⛄⛅⛈⛎⛏⛑⛓⛔⛩⛪⛰⛱⛲⛳⛴⛵⛷⛸⛹⛺⛽✂✅✈✉✊✋✌✍✏✒✔✖✝✡✨✳✴❄❇❌❎❓❔❕❗❣❤➕➖➗➡➰➿⤴⤵⬅⬆⬇⬛⬜⭐⭕〰〽㊗㊙©®‼⁉™ℹ↔↕↖↗↘↙↩↪⌚⌛⌨⏏⏩⏪⏫⏬⏭⏮⏯⏰⏱⏲⏳⏸⏹⏺Ⓜ▪▫▶◀◻◼◽◾")))
_ONE_EMOJI = "(?:[\U0001F000-\U0001FAFF]|[" + _BMP + "])"
EMOJI = re.compile("(?:[0-9#*]\ufe0f?\u20e3|" + _ONE_EMOJI + "[\ufe0f\u20e3]*(?:\u200d" + _ONE_EMOJI + "[\ufe0f]*)*)+")
SPLIT_ONE = re.compile("(?:[0-9#*]\ufe0f?\u20e3|" + _ONE_EMOJI + ")")
KEEP = re.compile(r'(<a href="tg://user\?id=-?\d+">.*?</a>|<pre.*?</pre>|<code.*?</code>|<tg-emoji.*?</tg-emoji>|<[^>]+>)', re.S)


def norm(ch: str) -> str:
    return ch.replace("\ufe0f", "").replace("\u200d", "")


def _load_builtin():
    try:
        with open(os.path.join(HERE, "data", "premium_emojis.json"), encoding="utf-8") as f:
            for pack in json.load(f).values():
                for ch, ids in pack.items():
                    if ids:
                        PREMIUM.setdefault(norm(ch), ids[0])
    except Exception as e:
        log.warning("Built-in emoji map not loaded: %s", e)


def rebuild():
    """Order of priority: hand-set emoji, then packs in the order they were added, then the built-in map."""
    merged = {}
    for pack in PACKS.values():
        for ch, cid in pack:
            merged.setdefault(norm(ch), cid)
    merged.update(OVERRIDES)
    base = {}
    _load_builtin_into(base)
    for k, v in base.items():
        merged.setdefault(k, v)
    PREMIUM.clear()
    PREMIUM.update(merged)


def _load_builtin_into(target):
    try:
        with open(os.path.join(HERE, "data", "premium_emojis.json"), encoding="utf-8") as f:
            for pack in json.load(f).values():
                for ch, ids in pack.items():
                    if ids:
                        target.setdefault(norm(ch), ids[0])
    except Exception:
        pass


def _emoji_sub(m):
    """Premium emoji when the owner has Premium and the emoji exists in the packs. Otherwise nothing, and the space after it goes too."""
    out = []
    if PREMIUM_OK:
        for ch in SPLIT_ONE.findall(m.group(1)):
            cid = PREMIUM.get(norm(ch))
            if cid:
                out.append(f'<tg-emoji emoji-id="{cid}">{ch}</tg-emoji>')
    return ("".join(out) + m.group(2)) if out else ""


EMOJI_SP = re.compile("(" + EMOJI.pattern + ")([ \u00a0]?)")


def strip_emoji(text: str) -> str:
    return EMOJI_SP.sub("", text or "")


_TAG_FIX = [(r"<(/?)strong>", r"<\1b>"), (r"<(/?)em>", r"<\1i>"), (r"<(/?)ins>", r"<\1u>"), (r"<(/?)(?:del|strike)>", r"<\1s>"),
            (r'<span class="tg-spoiler">', "<tg-spoiler>"), (r"</span>", "</tg-spoiler>"),
            (r'<emoji id="(\d+)">', r'<tg-emoji emoji-id="\1">'), (r"</emoji>", "</tg-emoji>")]


def fix_tag(tag: str) -> str:
    for pat, rep in _TAG_FIX:
        tag = re.sub(pat, rep, tag)
    return tag


def to_rich(text: str) -> str:
    """Telegram-HTML text -> rich HTML: known tags kept, normal emoji replaced by premium ones, others removed, newlines kept."""
    parts = KEEP.split(text)
    for i in range(len(parts)):
        if i % 2:
            parts[i] = fix_tag(parts[i])
        else:
            parts[i] = EMOJI_SP.sub(_emoji_sub, parts[i]).replace("\n", "<br>")
    return "".join(parts)


def to_classic(text: str) -> str:
    """For captions: premium emoji as <tg-emoji>, other emoji removed, newlines untouched."""
    parts = KEEP.split(text)
    for i in range(0, len(parts), 2):
        parts[i] = EMOJI_SP.sub(_emoji_sub, parts[i])
    return "".join(parts)


# ------------------------------------------------------------------ text formats
def md1_to_html(text: str) -> str:
    """Legacy Telegram Markdown (*bold* _italic_ `code` ```pre``` [link](url)) -> HTML."""
    hold = []

    def keep(s):
        hold.append(s)
        return f"\x00{len(hold) - 1}\x00"
    text = re.sub(r"```(?:[a-zA-Z0-9_+-]*\n)?(.*?)```", lambda m: keep("<pre>" + _html.escape(m.group(1).strip("\n"), quote=False) + "</pre>"), text, flags=re.S)
    text = re.sub(r"`([^`\n]+)`", lambda m: keep("<code>" + _html.escape(m.group(1), quote=False) + "</code>"), text)
    text = re.sub(r"\[([^\]\n]+)\]\(([^)\s]+)\)", lambda m: keep(f'<a href="{_html.escape(m.group(2))}">{_html.escape(m.group(1), quote=False)}</a>'), text)
    text = re.sub(r"\\([_*`\[])", lambda m: keep(_html.escape(m.group(1))), text)
    text = _html.escape(text, quote=False)
    text = re.sub(r"\*([^*\n]+)\*", r"<b>\1</b>", text)
    text = re.sub(r"(?<![A-Za-z0-9])_([^_\n]+)_(?![A-Za-z0-9])", r"<i>\1</i>", text)
    return re.sub("\x00(\\d+)\x00", lambda m: hold[int(m.group(1))], text)


def entities_to_html(text: str, entities) -> str:
    """Plain text + Telegram entities (UTF-16 offsets, as Pyrogram parses them) -> HTML."""
    u16 = text.encode("utf-16-le")

    def cut(a, b):
        return _html.escape(u16[a * 2:b * 2].decode("utf-16-le", "ignore"), quote=False)

    def tags(e):
        n = type(e).__name__
        if n.endswith("Bold"): return "<b>", "</b>"
        if n.endswith("Italic"): return "<i>", "</i>"
        if n.endswith("Underline"): return "<u>", "</u>"
        if n.endswith("Strike"): return "<s>", "</s>"
        if n.endswith("Spoiler"): return "<tg-spoiler>", "</tg-spoiler>"
        if n.endswith("Blockquote"): return ("<blockquote expandable>" if getattr(e, "collapsed", False) else "<blockquote>"), "</blockquote>"
        if n.endswith("Code"): return "<code>", "</code>"
        if n.endswith("Pre"):
            lang = getattr(e, "language", "") or ""
            return (f'<pre><code class="language-{_html.escape(lang)}">' if lang else "<pre>"), ("</code></pre>" if lang else "</pre>")
        if n.endswith("TextUrl"): return f'<a href="{_html.escape(e.url)}">', "</a>"
        if "MentionName" in n:
            uid = getattr(e.user_id, "user_id", e.user_id)
            return f'<a href="tg://user?id={uid}">', "</a>"
        if n.endswith("CustomEmoji"): return f'<tg-emoji emoji-id="{e.document_id}">', "</tg-emoji>"
        return None, None
    events = []
    for i, e in enumerate(entities or []):
        o, c = tags(e)
        if o:
            events.append((e.offset, 1, -e.length, i, o))
            events.append((e.offset + e.length, 0, e.length, -i, c))
    events.sort(key=lambda x: x[:4])
    out, pos = [], 0
    for at, _, _, _, tag in events:
        out.append(cut(pos, at))
        out.append(tag)
        pos = at
    out.append(cut(pos, len(u16) // 2))
    return "".join(out)


# ------------------------------------------------------------------ buttons
_TME = re.compile(r"^(?:https?://)?(?:t|telegram)\.me/(?![?#/]|$)\S+$", re.I)
_OTHER_URL = re.compile(r"^(?:https?://[^/\s.]+\.[^/\s]+\S*|tg://\S+)$", re.I)


def url_ok(url) -> bool:
    url = str(url or "").strip()
    if not url:
        return False
    if re.match(r"^(?:https?://)?(?:t|telegram)\.me", url, re.I):
        return bool(_TME.match(url))
    return bool(_OTHER_URL.match(url))


def sanitize_markup(markup):
    """Removes buttons Telegram refuses (an empty link such as https://t.me/, a user_id of 0) so one bad button can never
    stop a whole message. Returns the same markup, a rebuilt one, or None when no button is left."""
    rows = getattr(markup, "inline_keyboard", None)
    if rows is None:
        return markup
    keep, changed = [], False
    for row in rows:
        good = []
        for b in row:
            url, uid = getattr(b, "url", None), getattr(b, "user_id", None)
            if (url is not None and not url_ok(url)) or (uid is not None and not (isinstance(uid, int) and uid > 0)):
                changed = True
                _note("dropped a bad button: %s", str(getattr(b, "text", ""))[:30])
                continue
            good.append(b)
        if good:
            keep.append(good)
        elif row:
            changed = True
    if not changed:
        return markup
    if not keep:
        return None
    try:
        markup.inline_keyboard = keep
        return markup
    except Exception:
        try:
            return type(markup)(keep)
        except Exception:
            return markup


_STYLES = ("primary", "success", "danger")


def _style(b) -> str:
    s = getattr(b, "style", None) or (getattr(b, "api_kwargs", None) or {}).get("style")
    s = str(getattr(s, "name", s) or "").lower()
    return s if s in _STYLES else "primary"


def _flag(obj, name):
    return " " + name.replace("_", "-") if getattr(obj, name, False) else ""


def button_html(b):
    """One rich button, or None when this kind of button has no rich form (pay, game)."""
    if any(getattr(b, a, None) for a in ("pay", "callback_game", "requires_password")):
        return None
    label = to_rich(_html.escape(str(b.text), quote=False)).strip() or "\u2022"
    cid = getattr(b, "icon_custom_emoji_id", None) or (getattr(b, "api_kwargs", None) or {}).get("icon_custom_emoji_id")
    if cid and PREMIUM_OK:
        label = f'<tg-emoji emoji-id="{cid}">\u2B50</tg-emoji> {label}'
    st = f' style="{_style(b)}"'
    q = lambda v: _html.escape(str(v), quote=True)   # noqa: E731
    url, uid, data = getattr(b, "url", None), getattr(b, "user_id", None), getattr(b, "callback_data", None)
    if uid and not url:
        url = f"tg://user?id={uid}"
    if url:
        return f'<tg-button type="url"{st} url="{q(url)}">{label}</tg-button>'
    if data is not None:
        data = data.decode() if isinstance(data, bytes) else str(data)
        return f'<tg-button type="callback_data"{st} data="{q(data)}">{label}</tg-button>'
    web = getattr(b, "web_app", None)
    if web:
        return f'<tg-button type="web_app"{st} url="{q(getattr(web, "url", web))}">{label}</tg-button>'
    login = getattr(b, "login_url", None)
    if login:
        fwd = getattr(login, "forward_text", None)
        extra = (f' forward-text="{q(fwd)}"' if fwd else "") + _flag(login, "request_write_access")
        return f'<tg-button type="login_url"{st} url="{q(getattr(login, "url", login))}"{extra}>{label}</tg-button>'
    for kind in ("switch_inline_query", "switch_inline_query_current_chat"):
        val = getattr(b, kind, None)
        if val is not None:
            return f'<tg-button type="{kind}"{st} query="{q(val)}">{label}</tg-button>'
    chosen = getattr(b, "switch_inline_query_chosen_chat", None)
    if chosen is not None:
        flags = "".join(_flag(chosen, f) for f in ("allow_user_chats", "allow_bot_chats", "allow_group_chats", "allow_channel_chats"))
        return f'<tg-button type="switch_inline_query_chosen_chat"{st} query="{q(getattr(chosen, "query", "") or "")}"{flags}>{label}</tg-button>'
    copy = getattr(b, "copy_text", None)
    if copy is not None:
        return f'<tg-button type="copy_text"{st} text="{q(getattr(copy, "text", copy))}">{label}</tg-button>'
    return None


def markup_html(markup):
    """Returns the button rows as rich HTML, '' for no buttons, or None when the markup cannot be shown as rich buttons."""
    if markup is None:
        return ""
    rows = getattr(markup, "inline_keyboard", None)
    if rows is None:
        return None
    out = []
    for row in rows:
        cells = [button_html(b) for b in row]
        if any(c is None for c in cells):
            return None
        if cells:
            out.append('<tg-button-row align="center">' + "".join(cells) + "</tg-button-row>")
    return "".join(out)


def photo_src(photo):
    """A link or a Telegram file_id becomes the src of a rich <img>. Local files and bytes cannot be used (None)."""
    if not isinstance(photo, str):
        return None
    p = photo.strip()
    if re.match(r"^https?://", p, re.I) or p.startswith("tg://photo?id="):
        return p
    return f"tg://photo?id={p}" if re.fullmatch(r"[A-Za-z0-9_-]{30,}", p) else None


def _image(url, spoiler=False):
    src = photo_src(url)
    return f'<img src="{_html.escape(src)}"{" tg-spoiler" if spoiler else ""}/>' if src else ""


# ------------------------------------------------------------------ Bot API calls
async def api(method: str, payload: dict) -> dict:
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=40))
    async with _session.post(f"https://api.telegram.org/bot{TOKEN}/{method}", json=payload) as r:
        return await r.json(content_type=None)


async def api_rich(method: str, payload: dict, body: str) -> dict:
    payload = {k: v for k, v in payload.items() if v is not None}
    payload["rich_message"] = {"html": body}
    for attempt in range(2):
        data = await api(method, payload)
        if data.get("ok"):
            return data
        wait = (data.get("parameters") or {}).get("retry_after")
        if data.get("error_code") == 429 and wait and attempt == 0:
            await asyncio.sleep(min(wait + 1, 30))
            continue
        break
    if data.get("error_code") == 400 and " tg-spoiler/>" in body:                    # refused? first try the image without the spoiler flag
        retry = await api(method, {**payload, "rich_message": {"html": body.replace(" tg-spoiler/>", "/>")}})
        if retry.get("ok"):
            _note("Image spoiler flag was refused by Telegram, sent without it")
            return retry
    plain = re.sub(r"<img[^>]*/>", "", re.sub(r"<tg-emoji[^>]*>.*?</tg-emoji> ?", "", body, flags=re.S))   # still refused? try without emoji and image
    if plain != body and data.get("error_code") == 400 and "not modified" not in str(data.get("description", "")).lower():
        retry = await api(method, {**payload, "rich_message": {"html": plain}})
        if retry.get("ok"):
            return retry
    return data


def _remember(chat_id, message_id, img="", body="", spoiler=False):
    """Keeps what a rich message shows (image and text without buttons), so a later 'change the buttons' edit can rebuild it."""
    try:                                   # this runs AFTER a message was sent, so it must never raise (that would cause a second send)
        if message_id is None:
            return
        RICH_MSGS[(chat_id, message_id)] = {"img": img or "", "body": body or "", "spoiler": bool(spoiler)}
        while len(RICH_MSGS) > 5000:
            RICH_MSGS.popitem(last=False)
    except Exception:
        pass


# ------------------------------------------------------------------ classic messages: captions, classic buttons, spoilers
def clean_markup(markup):
    """Classic inline buttons cannot show premium emoji, so their normal emoji are removed. Safe on any markup object."""
    try:
        for row in getattr(markup, "inline_keyboard", None) or []:
            for b in row:
                t = strip_emoji(str(b.text)).strip()
                b.text = t or "\u2022"
    except Exception:
        pass
    return markup


def caption_pyro(client, text, parse_mode):
    from pyrogram import enums
    mode = parse_mode if parse_mode is not None else getattr(client, "parse_mode", None)
    if mode in (enums.ParseMode.DEFAULT, enums.ParseMode.HTML):
        return EMOJI_SP.sub(lambda m: (_pyro_emoji(m) if PREMIUM_OK else ""), text)
    return strip_emoji(text)


def _pyro_emoji(m):
    out = "".join(f'<emoji id="{PREMIUM[norm(ch)]}">{ch}</emoji>' for ch in SPLIT_ONE.findall(m.group(1)) if norm(ch) in PREMIUM)
    return (out + m.group(2)) if out else ""


_MEDIA = {"send_photo": True, "send_video": True, "send_animation": True, "send_document": False, "send_audio": False}


_PHOTO_ALLOWED = {"caption", "parse_mode", "reply_markup", "reply_to_message_id", "reply_parameters", "message_thread_id", "disable_notification",
                  "protect_content", "has_spoiler", "effect_id", "message_effect_id", "show_caption_above_media"}


async def _pyro_photo_as_rich(client, args, kwargs):
    """send_photo(chat, link_or_file_id, caption, buttons) -> one rich message. Local files and bytes stay normal photos."""
    chat = kwargs.get("chat_id", args[0] if args else None)
    photo = kwargs.get("photo", args[1] if len(args) > 1 else None)
    kw = {k: v for k, v in kwargs.items() if v is not None and k not in ("chat_id", "photo")}
    chat = norm_chat(chat)
    if len(args) > 2 or chat is None or not photo_src(photo) or not set(kw) <= _PHOTO_ALLOWED:
        return None
    if "reply_markup" in kw:
        kw["reply_markup"] = sanitize_markup(kw["reply_markup"])
        if kw["reply_markup"] is None:
            kw.pop("reply_markup")
    spoiler = MEDIA_SPOILER if kw.get("has_spoiler") is None else bool(kw.get("has_spoiler"))
    return await pyro_rich_send(client, chat, kw.get("caption") or "", kw, image=photo, spoiler=spoiler)


def _patch_pyro_media(cls):
    def wrap(orig, spoiler):
        async def method(self, *args, **kwargs):
            try:
                if _is_rich_client(self) and orig.__name__ == "send_photo":
                    done = await _pyro_photo_as_rich(self, args, kwargs)
                    if done is not None:
                        return done
            except Exception as e:
                _note("Rich photo skipped: %s: %s", type(e).__name__, e)
            try:
                if _is_rich_client(self):
                    if spoiler and MEDIA_SPOILER and kwargs.get("has_spoiler") is None:
                        kwargs["has_spoiler"] = True
                    cap = kwargs.get("caption")
                    if isinstance(cap, str) and cap:
                        kwargs["caption"] = caption_pyro(self, cap, kwargs.get("parse_mode"))
                    if kwargs.get("reply_markup") is not None:
                        kwargs["reply_markup"] = clean_markup(sanitize_markup(kwargs["reply_markup"]))
            except Exception as e:
                _note("Media options skipped: %s", e)
            return await orig(self, *args, **kwargs)
        return method
    for name, spoiler in _MEDIA.items():
        if hasattr(cls, name):
            setattr(cls, name, wrap(getattr(cls, name), spoiler))
    orig_answer = cls.answer_callback_query

    async def answer_callback_query(self, callback_query_id, text=None, *args, **kwargs):
        return await orig_answer(self, callback_query_id, strip_emoji(text).strip() if isinstance(text, str) else text, *args, **kwargs)
    cls.answer_callback_query = answer_callback_query


# ------------------------------------------------------------------ Pyrogram / Kurigram
def norm_chat(chat_id):
    """int for numeric ids (also '-1001234' strings), '@name' for usernames, None for anything else."""
    if isinstance(chat_id, bool):
        return None
    if isinstance(chat_id, int):
        return chat_id
    if isinstance(chat_id, str):
        t = chat_id.strip()
        if re.fullmatch(r"-?\d+", t):
            return int(t)
        if re.fullmatch(r"@\w{4,}", t):
            return t
    return None


_PYRO_ALLOWED = {"parse_mode", "reply_markup", "reply_to_message_id", "reply_parameters", "message_thread_id", "disable_notification",
                 "protect_content", "link_preview_options", "disable_web_page_preview", "invert_media", "effect_id", "message_effect_id"}


def _pyro_message(client, chat_id, message_id, text):
    try:
        from pyrogram import enums, types
        kind = enums.ChatType.PRIVATE if isinstance(chat_id, int) and chat_id > 0 else enums.ChatType.SUPERGROUP
        return types.Message(id=message_id, chat=types.Chat(id=chat_id, type=kind, client=client), date=datetime.now(), text=text, client=client)
    except Exception:
        return SimpleNamespace(id=message_id, chat=SimpleNamespace(id=chat_id), text=text, from_user=None)


async def _pyro_html(client, text, parse_mode) -> str:
    from pyrogram import enums
    mode = parse_mode if parse_mode is not None else getattr(client, "parse_mode", None)
    if mode == enums.ParseMode.DISABLED:
        return _html.escape(text, quote=False)
    parsed = await client.parser.parse(text, mode)
    return entities_to_html(parsed["message"], parsed["entities"])


def _reply_id(kw):
    rp = kw.get("reply_parameters")
    return getattr(rp, "message_id", None) or kw.get("reply_to_message_id")


async def pyro_rich_send(client, chat_id, text, kw, image="", raw=False, spoiler=False):
    """Sends a rich message. Returns a Message, or None when the normal sender must be used instead.
    raw=True means `text` is already rich HTML (tables, headings, images), so it is not parsed again."""
    body_html = text if raw else await _pyro_html(client, text, kw.get("parse_mode"))
    rows = markup_html(kw.get("reply_markup"))
    if rows is None or (not body_html.strip() and not photo_src(image)):
        return None
    core = to_rich(body_html)
    body = _image(image, spoiler) + core + rows
    if len(body) > 30000:
        return None
    reply = _reply_id(kw)
    data = await api_rich("sendRichMessage", {
        "chat_id": chat_id, "message_thread_id": kw.get("message_thread_id"), "disable_notification": kw.get("disable_notification") or None,
        "protect_content": kw.get("protect_content") or None,
        "reply_parameters": {"message_id": reply, "allow_sending_without_reply": True} if reply else None}, body)
    if not data.get("ok"):
        _note("Rich send refused (%s), using the normal sender", data.get("description"))
        return None
    mid = data["result"]["message_id"]
    _remember(chat_id, mid, image, core, spoiler)
    return _pyro_message(client, chat_id, mid, text)


async def pyro_rich_edit(client, chat_id, message_id, text, kw, image=None):
    body_html = await _pyro_html(client, text, kw.get("parse_mode"))
    rows = markup_html(kw.get("reply_markup"))
    if rows is None or not body_html.strip():
        return None
    entry = RICH_MSGS.get((chat_id, message_id)) or {}
    img = entry.get("img", "") if image is None else image
    spoiler = bool(entry.get("spoiler")) if image is None else False
    core = to_rich(body_html)
    data = await api_rich("editMessageText", {"chat_id": chat_id, "message_id": message_id}, _image(img, spoiler) + core + rows)
    if not data.get("ok"):
        if "not modified" in str(data.get("description", "")).lower():
            return _pyro_message(client, chat_id, message_id, text)
        return None
    _remember(chat_id, message_id, img, core, spoiler)
    return _pyro_message(client, chat_id, message_id, text)


def _is_rich_client(client) -> bool:
    return RICH_ON and bool(TOKEN) and getattr(client, "bot_token", None) == TOKEN


def _patch_pyrogram():
    import pyrogram
    cls = pyrogram.Client
    orig_send, orig_edit, orig_cap = cls.send_message, cls.edit_message_text, cls.edit_message_caption

    async def send_message(self, chat_id, text, *args, **kwargs):
        if kwargs.get("reply_markup") is not None:
            kwargs["reply_markup"] = sanitize_markup(kwargs["reply_markup"])
        try:
            kw = {k: v for k, v in kwargs.items() if v is not None}
            if _is_rich_client(self) and norm_chat(chat_id) is not None and isinstance(text, str) and not args and set(kw) <= _PYRO_ALLOWED:
                _ensure_loaded()
                done = await pyro_rich_send(self, norm_chat(chat_id), text, kw)
                if done is not None:
                    return done
        except Exception as e:
            _note("Rich send skipped: %s: %s", type(e).__name__, e)
        return await orig_send(self, chat_id, text, *args, **kwargs)

    async def edit_message_text(self, chat_id, message_id, text, *args, **kwargs):
        if kwargs.get("reply_markup") is not None:
            kwargs["reply_markup"] = sanitize_markup(kwargs["reply_markup"])
        try:
            kw = {k: v for k, v in kwargs.items() if v is not None}
            if _is_rich_client(self) and norm_chat(chat_id) is not None and isinstance(text, str) and not args and set(kw) <= _PYRO_ALLOWED:
                done = await pyro_rich_edit(self, norm_chat(chat_id), message_id, text, kw)
                if done is not None:
                    return done
        except Exception as e:
            _note("Rich edit skipped: %s: %s", type(e).__name__, e)
        return await orig_edit(self, chat_id, message_id, text, *args, **kwargs)

    async def edit_message_caption(self, chat_id, message_id, caption, *args, **kwargs):
        """Help menus edit the 'caption' of the start photo. When that message is a rich text message, edit its text instead."""
        if kwargs.get("reply_markup") is not None:
            kwargs["reply_markup"] = sanitize_markup(kwargs["reply_markup"])
        kw = {k: v for k, v in kwargs.items() if v is not None}
        rich_ok = _is_rich_client(self) and norm_chat(chat_id) is not None and isinstance(caption, str) and not args and set(kw) <= _PYRO_ALLOWED
        chat_id = norm_chat(chat_id) if rich_ok else chat_id
        known = rich_ok and (chat_id, message_id) in RICH_MSGS
        if _is_rich_client(self) and isinstance(caption, str) and not known:
            try:
                caption = caption_pyro(self, caption, kwargs.get("parse_mode"))
                if kwargs.get("reply_markup") is not None:
                    clean_markup(kwargs["reply_markup"])
            except Exception:
                pass
        if known:
            try:
                done = await pyro_rich_edit(self, chat_id, message_id, caption, kw)
                if done is not None:
                    return done
            except Exception as e:
                _note("Rich caption edit skipped: %s", e)
        try:
            return await orig_cap(self, chat_id, message_id, caption, *args, **kwargs)
        except Exception as err:
            if rich_ok and not known:                      # it may be a rich message from before a restart
                try:
                    done = await pyro_rich_edit(self, chat_id, message_id, caption, kw, image="")
                    if done is not None:
                        return done
                except Exception:
                    pass
            raise err
    orig_markup = cls.edit_message_reply_markup

    async def edit_message_reply_markup(self, chat_id, message_id, reply_markup=None, *args, **kwargs):
        """Help menus change pages by editing only the buttons. On a rich message the buttons are part of the message, so it is rebuilt."""
        reply_markup = sanitize_markup(reply_markup) if reply_markup is not None else None
        try:
            entry = RICH_MSGS.get((chat_id, message_id))
            if entry and entry.get("body") and _is_rich_client(self):
                rows = markup_html(reply_markup)
                if rows is not None:
                    data = await api_rich("editMessageText", {"chat_id": chat_id, "message_id": message_id}, _image(entry["img"], entry.get("spoiler")) + entry["body"] + rows)
                    if data.get("ok") or "not modified" in str(data.get("description", "")).lower():
                        return _pyro_message(self, chat_id, message_id, "")
        except Exception as e:
            _note("Rich button edit skipped: %s", e)
        return await orig_markup(self, chat_id, message_id, reply_markup, *args, **kwargs)
    cls.edit_message_reply_markup = edit_message_reply_markup
    cls.send_message, cls.edit_message_text, cls.edit_message_caption = send_message, edit_message_text, edit_message_caption
    _patch_pyro_media(cls)


# ------------------------------------------------------------------ python-telegram-bot
def _real(v):
    return None if type(v).__name__ == "DefaultValue" else v


def _ptb_mode(bot, kw):
    pm = kw.get("parse_mode", None)
    if type(pm).__name__ == "DefaultValue":
        pm = getattr(getattr(bot, "defaults", None), "parse_mode", None)
    return str(getattr(pm, "value", pm)) if pm else None


_PTB_BLOCK = ("entities", "business_connection_id", "direct_messages_topic_id", "suggested_post_parameters", "allow_paid_broadcast")


def _ptb_html(text, mode):
    if mode is None:
        return _html.escape(text, quote=False)
    if mode.lower() == "html":
        return text
    if mode.lower() == "markdown":
        return md1_to_html(text)
    return None                                                     # MarkdownV2: the normal sender handles it


def _ptb_ok(args, kw, n_positional):
    return len(args) <= n_positional and not any(kw.get(k) for k in _PTB_BLOCK) and not kw.get("inline_message_id")


def _patch_ptb():
    from telegram import Message
    from telegram.error import BadRequest
    from telegram.ext import ExtBot
    orig_send, orig_edit = ExtBot.send_message, ExtBot.edit_message_text

    async def send_message(self, *args, **kwargs):
        if kwargs.get("reply_markup") is not None:
            kwargs["reply_markup"] = sanitize_markup(kwargs["reply_markup"])
        try:
            chat_id = kwargs.get("chat_id", args[0] if args else None)
            text = kwargs.get("text", args[1] if len(args) > 1 else None)
            if RICH_ON and chat_id is not None and isinstance(text, str) and _ptb_ok(args, kwargs, 2):
                _ensure_loaded()
                body_html = _ptb_html(text, _ptb_mode(self, kwargs))
                rows = markup_html(kwargs.get("reply_markup"))
                if body_html is not None and rows is not None and body_html.strip():
                    rp = kwargs.get("reply_parameters")
                    reply = getattr(rp, "message_id", None) or kwargs.get("reply_to_message_id")
                    payload = {"chat_id": chat_id, "message_thread_id": _real(kwargs.get("message_thread_id")),
                               "disable_notification": _real(kwargs.get("disable_notification")) or None,
                               "protect_content": _real(kwargs.get("protect_content")) or None,
                               "reply_parameters": {"message_id": reply, "allow_sending_without_reply": True} if reply else None}
                    payload = {k: v for k, v in payload.items() if v is not None}
                    try:
                        core = to_rich(body_html)
                        sent = await _ptb_call(self, "sendRichMessage", payload, core + rows, Message)
                        _remember(getattr(sent, "chat_id", chat_id), getattr(sent, "message_id", None), "", core)
                        return sent
                    except BadRequest as e:
                        _note("Rich send refused: %s", e)
        except Exception as e:
            if type(e).__name__ not in ("BadRequest",):
                _note("Rich send skipped: %s: %s", type(e).__name__, e)
        return await orig_send(self, *args, **kwargs)

    async def edit_message_text(self, *args, **kwargs):
        if kwargs.get("reply_markup") is not None:
            kwargs["reply_markup"] = sanitize_markup(kwargs["reply_markup"])
        try:
            text = kwargs.get("text", args[0] if args else None)
            if RICH_ON and isinstance(text, str) and kwargs.get("chat_id") is not None and kwargs.get("message_id") is not None and _ptb_ok(args, kwargs, 1):
                body_html = _ptb_html(text, _ptb_mode(self, kwargs))
                rows = markup_html(kwargs.get("reply_markup"))
                if body_html is not None and rows is not None and body_html.strip():
                    try:
                        core = to_rich(body_html)
                        done = await _ptb_call(self, "editMessageText", {"chat_id": kwargs["chat_id"], "message_id": kwargs["message_id"]}, core + rows, Message)
                        _remember(kwargs["chat_id"], kwargs["message_id"], "", core)
                        return done
                    except BadRequest as e:
                        if "not modified" in str(e).lower():
                            raise
        except Exception as e:
            if "not modified" in str(e).lower():
                raise
            if type(e).__name__ != "BadRequest":
                _note("Rich edit skipped: %s: %s", type(e).__name__, e)
        return await orig_edit(self, *args, **kwargs)
    orig_markup = ExtBot.edit_message_reply_markup

    async def edit_message_reply_markup(self, *args, **kwargs):
        if kwargs.get("reply_markup") is not None:
            kwargs["reply_markup"] = sanitize_markup(kwargs["reply_markup"])
        try:
            entry = RICH_MSGS.get((kwargs.get("chat_id"), kwargs.get("message_id")))
            if RICH_ON and entry and entry.get("body") and not args and not kwargs.get("inline_message_id"):
                rows = markup_html(kwargs.get("reply_markup"))
                if rows is not None:
                    return await _ptb_call(self, "editMessageText", {"chat_id": kwargs["chat_id"], "message_id": kwargs["message_id"]},
                                           entry["body"] + rows, Message)
        except Exception as e:
            if "not modified" in str(e).lower():
                raise
            _note("Rich button edit skipped: %s", e)
        return await orig_markup(self, *args, **kwargs)
    ExtBot.edit_message_reply_markup = edit_message_reply_markup
    ExtBot.send_message, ExtBot.edit_message_text = send_message, edit_message_text
    _patch_ptb_media(ExtBot)


_PTB_PHOTO_OK = {"chat_id", "photo", "caption", "parse_mode", "reply_markup", "reply_parameters", "reply_to_message_id", "message_thread_id",
                 "disable_notification", "protect_content", "has_spoiler", "message_effect_id", "read_timeout", "write_timeout", "connect_timeout",
                 "pool_timeout", "api_kwargs", "allow_sending_without_reply"}


async def _ptb_photo_as_rich(bot, args, kwargs):
    """python-telegram-bot send_photo with a link or file_id -> one rich message."""
    from telegram import Message
    if args or not photo_src(kwargs.get("photo")) or kwargs.get("chat_id") is None:
        return None
    if not {k for k, v in kwargs.items() if v is not None and type(v).__name__ != "DefaultValue"} <= _PTB_PHOTO_OK:
        return None
    caption = kwargs.get("caption") or ""
    body_html = _ptb_html(caption, _ptb_mode(bot, kwargs)) if caption else ""
    rows = markup_html(sanitize_markup(kwargs.get("reply_markup")) if kwargs.get("reply_markup") is not None else None)
    if body_html is None or rows is None:
        return None
    rp = kwargs.get("reply_parameters")
    reply = getattr(rp, "message_id", None) or kwargs.get("reply_to_message_id")
    payload = {"chat_id": kwargs["chat_id"], "message_thread_id": _real(kwargs.get("message_thread_id")),
               "disable_notification": _real(kwargs.get("disable_notification")) or None,
               "reply_parameters": {"message_id": reply, "allow_sending_without_reply": True} if reply else None}
    payload = {k: v for k, v in payload.items() if v is not None}
    spoiler = MEDIA_SPOILER if kwargs.get("has_spoiler") is None else bool(kwargs.get("has_spoiler"))
    core = to_rich(body_html)
    sent = await _ptb_call(bot, "sendRichMessage", payload, _image(kwargs["photo"], spoiler) + core + rows, Message)
    _remember(getattr(sent, "chat_id", kwargs["chat_id"]), getattr(sent, "message_id", None), kwargs["photo"], core, spoiler)
    return sent


def _patch_ptb_media(ExtBot):
    def wrap(orig, spoiler):
        async def method(self, *args, **kwargs):
            try:
                if RICH_ON and orig.__name__ == "send_photo":
                    done = await _ptb_photo_as_rich(self, args, kwargs)
                    if done is not None:
                        return done
            except Exception as e:
                if type(e).__name__ != "BadRequest":
                    _note("Rich photo skipped: %s: %s", type(e).__name__, e)
            try:
                if RICH_ON:
                    if spoiler and MEDIA_SPOILER and kwargs.get("has_spoiler") is None:
                        kwargs["has_spoiler"] = True
                    cap = kwargs.get("caption")
                    if isinstance(cap, str) and cap:
                        mode = _ptb_mode(self, kwargs)
                        if mode and mode.lower() == "html":
                            kwargs["caption"] = to_classic(cap)
                        elif mode and mode.lower() == "markdown":
                            kwargs["caption"] = to_classic(md1_to_html(cap))
                            kwargs["parse_mode"] = "HTML"
                        else:
                            kwargs["caption"] = strip_emoji(cap)
                    if kwargs.get("reply_markup") is not None:
                        kwargs["reply_markup"] = clean_markup(sanitize_markup(kwargs["reply_markup"]))
            except Exception as e:
                _note("Media options skipped: %s", e)
            return await orig(self, *args, **kwargs)
        return method
    for name, spoiler in _MEDIA.items():
        if hasattr(ExtBot, name):
            setattr(ExtBot, name, wrap(getattr(ExtBot, name), spoiler))
    orig_answer = ExtBot.answer_callback_query

    async def answer_callback_query(self, *args, **kwargs):
        if isinstance(kwargs.get("text"), str):
            kwargs["text"] = strip_emoji(kwargs["text"]).strip()
        return await orig_answer(self, *args, **kwargs)
    ExtBot.answer_callback_query = answer_callback_query


async def _ptb_call(bot, method, payload, body, message_cls):
    from telegram.error import BadRequest
    variants = [body]
    plain = re.sub(r"<tg-emoji[^>]*>.*?</tg-emoji> ?", "", body, flags=re.S)
    if plain != body:
        variants.append(plain)
    for n, variant in enumerate(variants):
        try:
            return await bot.do_api_request(method, api_kwargs={**payload, "rich_message": {"html": variant}}, return_type=message_cls)
        except BadRequest as e:
            if "not modified" in str(e).lower() or n == len(variants) - 1:
                raise


# ------------------------------------------------------------------ saved emoji (MongoDB)
async def check_owner_premium():
    """Asks Telegram whether the owner has Premium. Without an answer the last known state stays."""
    global PREMIUM_OK
    if PREMIUM_MODE != "auto" or not OWNER or not TOKEN:
        return
    try:
        data = await api("getChatMember", {"chat_id": OWNER, "user_id": OWNER})
        if data.get("ok"):
            PREMIUM_OK = bool(data["result"]["user"].get("is_premium", False))
    except Exception as e:
        _note("Owner Premium check skipped: %s", e)


def set_premium(value: bool):
    """Called when an update from the owner arrives: it carries the real Premium flag."""
    global PREMIUM_OK
    if PREMIUM_MODE != "auto":
        return
    if bool(value) != PREMIUM_OK:
        _note("Owner Premium is now %s", bool(value))
    PREMIUM_OK = bool(value)


async def _premium_watch():
    while True:
        await check_owner_premium()
        await asyncio.sleep(3600)


def _ensure_loaded():
    global _loaded
    if _loaded:
        return
    _loaded = True
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(load_db())
        loop.create_task(_premium_watch())
    except RuntimeError:
        pass


async def load_db():
    try:
        from AxiomX import database
        doc = await database["premium_emoji"].find_one({"_id": "emoji"}) or {}
        PACKS.clear(); PACKS.update(doc.get("packs", {}))
        OVERRIDES.clear(); OVERRIDES.update(doc.get("overrides", {}))
        rebuild()
    except Exception as e:
        log.warning("Saved emoji not loaded: %s", e)


async def save_db():
    from AxiomX import database
    await database["premium_emoji"].update_one({"_id": "emoji"}, {"$set": {"packs": PACKS, "overrides": OVERRIDES}}, upsert=True)


async def fetch_pack(ref: str):
    name = ref.strip().rstrip("/").split("/")[-1].split("?")[0]
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as s:
        async with s.get(f"https://api.telegram.org/bot{TOKEN}/getStickerSet", params={"name": name}) as r:
            data = await r.json(content_type=None)
    if not data.get("ok"):
        raise ValueError(data.get("description", "Pack not found"))
    pack = data["result"]
    items = [[st.get("emoji") or "\u2728", st["custom_emoji_id"]] for st in pack["stickers"] if st.get("custom_emoji_id")]
    if not items:
        raise ValueError("That is not a custom emoji pack.")
    return pack["name"], pack.get("title", name), items


# ------------------------------------------------------------------ rich logs and Telethon
async def ptb_send_rich(bot, chat_id, html_text, markup=None):
    """Sends ready rich HTML from python-telegram-bot code. Returns the Message, or None so the caller can use its old sender."""
    try:
        if not RICH_ON or chat_id is None:
            return None
        from telegram import Message
        rows = markup_html(sanitize_markup(markup)) if markup is not None else ""
        if rows is None:
            return None
        return await _ptb_call(bot, "sendRichMessage", {"chat_id": chat_id}, to_rich(html_text) + rows, Message)
    except Exception as e:
        _note("Rich log skipped: %s: %s", type(e).__name__, e)
        return None


def log_html(title, body_html, rows=(), footer=""):
    """The shape of every log message: heading, the ORIGINAL text in a quote (long ones collapse), a small table, an optional footer."""
    quote = "blockquote expandable" if len(body_html) > 700 else "blockquote"
    table = ""
    if rows:
        table = "<table bordered>" + "".join("<tr><td>" + a + "</td><td>" + b + "</td></tr>" for a, b in rows) + "</table>"
    return f"<h3>{title}</h3><{quote}>{body_html}</{quote}>{table}" + (f"<footer>{footer}</footer>" if footer else "")


def _tele_style(b):
    st = getattr(b, "style", None)
    for name in ("success", "danger", "primary"):
        if getattr(st, "bg_" + name, False) or getattr(st, name, False):
            return name
    return "primary"


def _tele_button(b):
    n = type(b).__name__
    label = to_rich(_html.escape(str(getattr(b, "text", "")), quote=False)).strip() or "\u2022"
    st = f' style="{_tele_style(b)}"'
    q = lambda v: _html.escape(str(v), quote=True)   # noqa: E731
    if n == "KeyboardButtonCallback":
        data = b.data.decode("utf-8") if isinstance(b.data, (bytes, bytearray)) else str(b.data)
        return f'<tg-button type="callback_data"{st} data="{q(data)}">{label}</tg-button>'
    if n == "KeyboardButtonUrl":
        return f'<tg-button type="url"{st} url="{q(b.url)}">{label}</tg-button>' if url_ok(b.url) else ""
    if n in ("KeyboardButtonWebView", "KeyboardButtonSimpleWebView"):
        return f'<tg-button type="web_app"{st} url="{q(b.url)}">{label}</tg-button>'
    if n == "KeyboardButtonUrlAuth":
        fwd = getattr(b, "fwd_text", None)
        return f'<tg-button type="login_url"{st} url="{q(b.url)}"' + (f' forward-text="{q(fwd)}"' if fwd else "") + f">{label}</tg-button>"
    if n == "KeyboardButtonSwitchInline":
        kind = "switch_inline_query_current_chat" if getattr(b, "same_peer", False) else "switch_inline_query"
        return f'<tg-button type="{kind}"{st} query="{q(b.query)}">{label}</tg-button>'
    if n == "KeyboardButtonCopy":
        return f'<tg-button type="copy_text"{st} text="{q(b.copy_text)}">{label}</tg-button>'
    return None


def _tele_rows(client, buttons):
    """Telethon buttons -> rich rows. '' for none, None when a button kind has no rich form."""
    if not buttons:
        return ""
    markup = client.build_reply_markup(buttons, inline_only=True)
    out = []
    for row in getattr(markup, "rows", []) or []:
        cells = [_tele_button(b) for b in row.buttons]
        if any(c is None for c in cells):
            return None
        cells = [c for c in cells if c]
        if cells:
            out.append('<tg-button-row align="center">' + "".join(cells) + "</tg-button-row>")
    return "".join(out)


def _tele_html(client, text, parse_mode):
    from telethon import utils
    parser = client.parse_mode if parse_mode == () else (utils.sanitize_parse_mode(parse_mode) if parse_mode else None)
    if parser is None:
        return _html.escape(text, quote=False)
    plain, entities = parser.parse(text)
    return entities_to_html(plain, entities)


async def _tele_message(client, chat, mid, text):
    try:
        got = await client.get_messages(chat, ids=mid)
        if got is not None:
            return got
    except Exception:
        pass
    try:
        from datetime import datetime as _dt
        from telethon import types as _tt
        msg = _tt.Message(id=mid, peer_id=await client.get_peer_id(chat), date=_dt.now(), message=text, out=True)
        msg._finish_init(client, {}, None)
        return msg
    except Exception:
        return SimpleNamespace(id=mid, chat_id=chat, message=text, text=text)


_TELE_BLOCK = ("file", "attributes", "formatting_entities", "schedule", "comment_to", "thumb", "force_document", "supports_streaming", "nosound_video")


def register_telethon(client):
    """Makes the Telethon bot client send rich messages too. Everything it cannot do as rich goes through the normal Telethon methods."""
    if not RICH_ON:
        return
    from telethon import utils
    orig_send, orig_edit = client.send_message, client.edit_message

    async def send_message(entity, message="", *args, **kwargs):
        try:
            if isinstance(message, str) and message and not args and not any(kwargs.get(k) for k in _TELE_BLOCK):
                chat = utils.get_peer_id(await client.get_input_entity(entity))
                body_html = _tele_html(client, message, kwargs.get("parse_mode", ()))
                rows = _tele_rows(client, kwargs.get("buttons"))
                if rows is not None and body_html.strip():
                    reply = kwargs.get("reply_to")
                    reply = getattr(reply, "id", reply)
                    core = to_rich(body_html)
                    data = await api_rich("sendRichMessage", {"chat_id": chat, "disable_notification": kwargs.get("silent") or None,
                                                              "reply_parameters": {"message_id": reply, "allow_sending_without_reply": True} if reply else None}, core + rows)
                    if data.get("ok"):
                        mid = data["result"]["message_id"]
                        _remember(chat, mid, "", core)
                        return await _tele_message(client, chat, mid, message)
                    _note("Telethon rich send refused: %s", data.get("description"))
        except Exception as e:
            _note("Telethon rich send skipped: %s: %s", type(e).__name__, e)
        return await orig_send(entity, message, *args, **kwargs)

    async def edit_message(entity, message=None, text=None, *args, **kwargs):
        try:
            ent, mid, new = entity, message, text
            if hasattr(entity, "chat_id") and hasattr(entity, "id") and not isinstance(entity, (int, str)):      # edit_message(Message, text)
                ent, mid, new = entity.peer_id, entity.id, message
            new = new if new is not None else kwargs.get("text")
            if isinstance(new, str) and new and not args and not any(kwargs.get(k) for k in _TELE_BLOCK):
                chat = utils.get_peer_id(await client.get_input_entity(ent))
                mid = getattr(mid, "id", mid)
                body_html = _tele_html(client, new, kwargs.get("parse_mode", ()))
                rows = _tele_rows(client, kwargs.get("buttons"))
                if rows is not None and body_html.strip():
                    core = to_rich(body_html)
                    data = await api_rich("editMessageText", {"chat_id": chat, "message_id": mid}, core + rows)
                    if data.get("ok") or "not modified" in str(data.get("description", "")).lower():
                        _remember(chat, mid, "", core)
                        return await _tele_message(client, chat, mid, new)
                    _note("Telethon rich edit refused: %s", data.get("description"))
        except Exception as e:
            _note("Telethon rich edit skipped: %s: %s", type(e).__name__, e)
        return await orig_edit(entity, message, text, *args, **kwargs)
    client.send_message, client.edit_message = send_message, edit_message


async def send_log(client, chat_id, text, title="Log", parse_mode=None):
    """Sends a log written for Pyrogram as a rich message. The text itself is unchanged. Returns None when the caller must use its old sender."""
    try:
        chat = norm_chat(chat_id)
        if not _is_rich_client(client) or chat is None or not isinstance(text, str):
            return None
        from datetime import datetime as _dt, timezone as _tz
        body = await _pyro_html(client, text, parse_mode)
        built = log_html("\U0001F4CB " + _html.escape(title, quote=False), body, footer=_dt.now(_tz.utc).strftime("%Y-%m-%d %H:%M UTC"))
        return await pyro_rich_send(client, chat, built, {}, raw=True)
    except Exception as e:
        _note("Rich log skipped: %s: %s", type(e).__name__, e)
        return None


# ------------------------------------------------------------------ rich start and help
async def send_rich(client, chat_id, html_text, markup=None, image="", reply_to=None, spoiler=None):
    """Used by the start and help screens. Returns the sent Message, or None so the caller can use its old code."""
    try:
        if not _is_rich_client(client):
            return None
        kw = {"parse_mode": __import__("pyrogram").enums.ParseMode.HTML, "reply_markup": markup}
        if reply_to:
            kw["reply_to_message_id"] = reply_to
        return await pyro_rich_send(client, chat_id, html_text, kw, image, raw=True, spoiler=MEDIA_SPOILER if spoiler is None else spoiler)
    except Exception as e:
        _note("Rich screen skipped: %s", e)
        return None


def display_name(user, fallback="there") -> str:
    """First name for greetings. Invisible-only names fall back to @username or `fallback`."""
    import unicodedata
    raw = getattr(user, "first_name", None) or ""
    name = "".join(c for c in raw if c not in "\u2800\u3164\u115f\u1160\uffa0\u200b\u2060\ufeff\u00ad" and unicodedata.category(c) != "Cc").strip()
    if any(not c.isspace() and unicodedata.category(c) not in ("Zs", "Mn", "Me", "Cf") for c in name):
        return name
    uname = getattr(user, "username", None)
    return f"@{uname}" if uname else fallback


def install(token: str, owner_id: int = 0):
    global TOKEN, OWNER
    TOKEN, OWNER = token, int(owner_id or 0)
    _load_builtin()
    for patch in (_patch_pyrogram, _patch_ptb):
        try:
            patch()
        except Exception:
            log.exception("Could not install %s. The bot keeps working with normal messages.", patch.__name__)
