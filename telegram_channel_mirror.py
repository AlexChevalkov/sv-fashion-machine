"""
Дубль постов из Instagram в Telegram-канал.

Источник — Buffer, список УЖЕ ВЫШЕДШИХ постов @sv_fashionacademy. Поэтому в
канал попадает ровно то, что опубликовано: с правками текста и заменами
картинок, которые владелец сделал в Buffer. Черновики сюда не попадают.

Что дублируется: посты с картинками (карусель и текстовые карточки) —
первый слайд плюс весь текст поста одним сообщением. Рилсы, сторис и записи
без текста пропускаются.

Почему не sendPhoto: подпись к фото у ботов — максимум 1024 знака, а посты
обычно 1200–1900. Поэтому длинный пост уходит сообщением (лимит 4096) с
большой картинкой над текстом (link preview). Короткий — обычным фото.

Память о том, что отправлено, — таблица Airtable «Telegram канал». Запись
создаётся ДО отправки: если прогон оборвётся посередине, пост не уйдёт
в канал второй раз.

Режимы (MIRROR_MODE):
    live  — рабочий;
    test  — последний подходящий пост уходит владельцу в личку, в канал и
            Airtable ничего не пишется.
"""

import html
import io
import os
import re
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import requests

from editorial_rules import _TAG_RE, _is_tag_only_line
from r2_storage import r2_is_configured, upload_file_to_r2


BUFFER_ENDPOINT = "https://api.buffer.com/graphql"
BUFFER_ORG_ID = os.environ.get("BUFFER_ORG_ID", "6a247fc6e3f872bb26e14600")
BUFFER_CHANNEL_ID = os.environ.get("BUFFER_CHANNEL_ID", "6a2481eac687a22dd46ad06c")
TG_CHANNEL = os.environ.get("TELEGRAM_CHANNEL", "@yudashkin_academy")
LOG_TABLE = os.environ.get("AIRTABLE_MIRROR_TABLE", "Telegram канал")

# Старше этого срока не дублируем: после простоя канал не завалит архивом.
LOOKBACK_HOURS = int(os.environ.get("MIRROR_LOOKBACK_HOURS", "24"))
MAX_PER_RUN = 2

CAPTION_LIMIT = 1024
MESSAGE_LIMIT = 4096

SENDING, SENT, NO_ACCESS, FAILED = (
    "Отправляется", "Отправлен", "Нет доступа к каналу", "Ошибка",
)
# Эти статусы пробуем снова; остальные — окончательные.
RETRY_STATUSES = (NO_ACCESS, FAILED)

POSTS_QUERY = """
query SentPosts($input: PostsInput!, $first: Int) {
  posts(input: $input, first: $first) {
    edges { node {
      id text sentAt externalLink
      metadata { ... on InstagramPostMetadata { type } }
      assets { __typename mimeType source }
    } }
  }
}
"""


# ------------------------------------------------------------- чистая логика ---

def strip_hashtags(text: str) -> str:
    """Убрать хвост хэштегов. Остальной текст не меняется ни на знак."""
    lines = str(text or "").strip().split("\n")
    while lines and (not lines[-1].strip() or _is_tag_only_line(lines[-1])):
        lines.pop()
    if lines:
        match = re.search(r"(\s+#[^\s#]+)+\s*$", lines[-1])
        if match and _TAG_RE.search(match.group(0)):
            lines[-1] = lines[-1][: match.start()].rstrip()
    return "\n".join(lines).strip()


def first_image(post: dict) -> str:
    for asset in post.get("assets") or []:
        if (asset.get("mimeType") or "").startswith("image/") or \
                asset.get("__typename") == "ImageAsset":
            return asset.get("source") or ""
    return ""


def is_mirrorable(post: dict) -> bool:
    kind = ((post.get("metadata") or {}).get("type") or "post").lower()
    return kind in ("post", "carousel") and bool(
        strip_hashtags(post.get("text")) and first_image(post)
    )


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def tg_len(text: str) -> int:
    """Телеграм считает длину в единицах UTF-16 (эмодзи — две)."""
    return len(text.encode("utf-16-le")) // 2


def to_html(text: str) -> str:
    """Первая строка — жирный заголовок, дальше текст как есть."""
    head, _, rest = text.partition("\n")
    # Если пост начинается сразу с длинного абзаца, это не заголовок.
    if len(head) <= 200:
        return f"<b>{html.escape(head, quote=False)}</b>" + (
            "\n" + html.escape(rest, quote=False) if rest else "")
    return html.escape(text, quote=False)


def pick_posts(posts: list, log: dict, now: datetime) -> list:
    """Что отправить сейчас, от старых к новым."""
    edge = now - timedelta(hours=LOOKBACK_HOURS)
    done_links = {
        row["link"] for row in log.values()
        if row["link"] and row["status"] not in RETRY_STATUSES
    }
    due = []
    for post in posts:
        row = log.get(post["id"])
        if row and row["status"] not in RETRY_STATUSES:
            continue
        # Один и тот же пост может быть в Buffer дважды (через Buffer и
        # подтянутый из Instagram) — ссылка у них одна.
        if post.get("externalLink") and post["externalLink"] in done_links:
            continue
        if not post.get("sentAt") or parse_time(post["sentAt"]) < edge:
            continue
        if is_mirrorable(post):
            due.append(post)
    return sorted(due, key=lambda p: parse_time(p["sentAt"]))[:MAX_PER_RUN]


# --------------------------------------------------------------------- сеть ---

def fetch_posts() -> list:
    response = requests.post(
        BUFFER_ENDPOINT,
        headers={"Authorization": "Bearer " + os.environ["BUFFER_ACCESS_TOKEN"]},
        json={"query": POSTS_QUERY, "variables": {"first": 20, "input": {
            "organizationId": BUFFER_ORG_ID,
            "filter": {"status": ["sent"], "channelIds": [BUFFER_CHANNEL_ID]},
            "sort": [{"field": "dueAt", "direction": "desc"}],
        }}},
        timeout=60,
    )
    data = response.json()
    if data.get("errors") or not (data.get("data") or {}).get("posts"):
        raise RuntimeError(f"Buffer: HTTP {response.status_code} {str(data)[:500]}")
    return [edge["node"] for edge in data["data"]["posts"]["edges"]]


class Ambiguous(Exception):
    """Ответа нет: сообщение могло уйти, а могло и нет. Повторять нельзя."""


def tg(method: str, files=None, **params) -> dict:
    url = f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}/{method}"
    try:
        if files:
            return requests.post(url, data=params, files=files, timeout=60).json()
        return requests.post(url, json=params, timeout=60).json()
    except Exception as exc:
        # Текст исключения содержит адрес с токеном — в лог только тип.
        raise Ambiguous(type(exc).__name__) from None


def tell_owner(text: str) -> None:
    try:
        tg("sendMessage", chat_id=os.environ["TELEGRAM_CHAT_ID"], text=text)
    except Ambiguous as exc:
        print("Владельцу не дописались:", exc)


def bot_can_post() -> bool:
    me = tg("getMe").get("result") or {}
    print("Бот:", "@" + me.get("username", "?"))
    member = tg("getChatMember", chat_id=TG_CHANNEL, user_id=me.get("id"))
    info = member.get("result") or {}
    allowed = info.get("status") == "administrator" and bool(info.get("can_post_messages"))
    print("Право публиковать в", TG_CHANNEL, "—", allowed,
          "" if allowed else member.get("description") or info.get("status"))
    return allowed


def at_call(method: str, record_id: str = "", **kwargs) -> dict:
    url = (f"https://api.airtable.com/v0/{os.environ['AIRTABLE_BASE_ID']}/"
           f"{quote(LOG_TABLE, safe='')}" + (f"/{record_id}" if record_id else ""))
    response = requests.request(
        method, url, timeout=60,
        headers={"Authorization": f"Bearer {os.environ['AIRTABLE_API_KEY']}"}, **kwargs,
    )
    if response.status_code != 200:
        raise RuntimeError(f"Airtable: HTTP {response.status_code} {response.text[:300]}")
    return response.json()


def read_log() -> dict:
    """Последние записи журнала. Не прочитался — падаем: без него будут дубли."""
    data = at_call("GET", params={
        "pageSize": 100, "sort[0][field]": "Вышел в Instagram", "sort[0][direction]": "desc",
    })
    return {
        row["fields"].get("Buffer ID"): {
            "id": row["id"],
            "status": row["fields"].get("Статус", ""),
            "link": row["fields"].get("Instagram", ""),
        }
        for row in data.get("records", [])
    }


def write_log(record_id: str, fields: dict) -> str:
    body = {"fields": fields, "typecast": True}
    return at_call("PATCH" if record_id else "POST", record_id, json=body)["id"]


def load_cover(url: str) -> bytes:
    """Первый слайд в JPEG: PNG карточек тяжёлый для превью Телеграма."""
    from PIL import Image

    response = requests.get(url, timeout=120)
    response.raise_for_status()
    image = Image.open(io.BytesIO(response.content)).convert("RGB")
    out = io.BytesIO()
    image.save(out, "JPEG", quality=92)
    return out.getvalue()


def host_cover(post_id: str, data: bytes) -> str:
    if not r2_is_configured():
        raise RuntimeError("Хостинг картинок (R2) не настроен.")
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "cover.jpg"
        path.write_bytes(data)
        url = upload_file_to_r2(str(path), f"telegram-mirror/{post_id}.jpg")
    # Прогреть кеш: Телеграм забирает картинку сам и один раз.
    requests.get(url, timeout=60).raise_for_status()
    return url


def send_post(chat_id: str, post: dict) -> dict:
    text = strip_hashtags(post["text"])
    cover = load_cover(first_image(post))
    if tg_len(text) <= CAPTION_LIMIT:
        return tg("sendPhoto", files={"photo": ("cover.jpg", cover, "image/jpeg")},
                  chat_id=chat_id, caption=to_html(text), parse_mode="HTML")
    if tg_len(text) > MESSAGE_LIMIT:
        raise RuntimeError(f"Текст длиннее {MESSAGE_LIMIT} знаков.")
    return tg("sendMessage", chat_id=chat_id, text=to_html(text), parse_mode="HTML",
              link_preview_options={
                  "url": host_cover(post["id"], cover),
                  "prefer_large_media": True,
                  "show_above_text": True,
              })


# ------------------------------------------------------------------- прогон ---

def mirror(post: dict, row: dict, allowed: bool) -> None:
    title = strip_hashtags(post["text"]).split("\n")[0][:120]
    fields = {
        "Пост": title, "Buffer ID": post["id"],
        "Instagram": post.get("externalLink") or None,
        "Вышел в Instagram": post["sentAt"],
    }
    record_id, was = (row or {}).get("id", ""), (row or {}).get("status", "")

    if not allowed:
        if was != NO_ACCESS:
            write_log(record_id, {**fields, "Статус": NO_ACCESS})
            tell_owner(f"⚠️ Пост «{title}» не ушёл в {TG_CHANNEL}: бот не администратор "
                       "канала. Добавьте его с правом публикации — пост уйдёт сам.")
        return

    record_id = write_log(record_id, {**fields, "Статус": SENDING})
    try:
        result = send_post(TG_CHANNEL, post)
        error = "" if result.get("ok") else str(result.get("description"))
    except Ambiguous as exc:
        # Статус остаётся «Отправляется»: повтор мог бы дать дубль.
        tell_owner(f"⚠️ Телеграм не ответил при отправке «{title}». Проверьте канал: "
                   "если поста нет, поставьте в Airtable статус «Ошибка» — отправлю снова.")
        print("Нет ответа:", exc)
        return
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"

    if error:
        print("Не отправлен:", post["id"], error[:300])
        write_log(record_id, {"Статус": FAILED})
        if was != FAILED:
            tell_owner(f"⚠️ Пост «{title}» не ушёл в канал: {error[:300]}\nПопробую ещё раз.")
        return

    message_id = result["result"]["message_id"]
    write_log(record_id, {
        "Статус": SENT,
        "Telegram": f"https://t.me/{TG_CHANNEL.lstrip('@')}/{message_id}",
    })
    print("Отправлен:", post["id"], "→", message_id)


def main() -> None:
    posts = fetch_posts()
    print("Вышедших постов прочитано:", len(posts))
    allowed = None

    if os.environ.get("MIRROR_MODE", "live") == "test":
        bot_can_post()
        print("Записей в журнале:", len(read_log()))
        sample = next((p for p in posts if is_mirrorable(p)), None)
        if not sample:
            raise SystemExit("Подходящих постов нет.")
        result = send_post(os.environ["TELEGRAM_CHAT_ID"], sample)
        print("Проба в личку:", sample["id"], result.get("ok"), result.get("description", ""))
        if not result.get("ok"):
            raise SystemExit(1)
        return

    log = read_log()
    due = pick_posts(posts, log, datetime.now(timezone.utc))
    print("К отправке:", len(due))
    for post in due:
        if allowed is None:
            allowed = bot_can_post()
        mirror(post, log.get(post["id"]), allowed)
        time.sleep(2)


if __name__ == "__main__":
    main()
