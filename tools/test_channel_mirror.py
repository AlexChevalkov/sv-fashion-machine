"""Проверка дубля в Telegram-канал без сети: python tools/test_channel_mirror.py"""

import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import telegram_channel_mirror as m  # noqa: E402

os.environ["TELEGRAM_CHAT_ID"] = "1"
NOW = datetime(2026, 12, 21, 12, tzinfo=timezone.utc)
IMG = {"__typename": "ImageAsset", "mimeType": "image/png", "source": "http://x/1"}
VID = {"__typename": "VideoAsset", "mimeType": "video/mp4", "source": "http://x/v"}


def post(pid, text="Заголовок\n\nТекст", assets=(IMG, IMG), kind="post",
         sent="2026-12-21T09:00:00.000Z", link=None):
    return {"id": pid, "text": text, "assets": list(assets), "sentAt": sent,
            "externalLink": link, "metadata": {"type": kind}}


def ids(posts, log=None):
    return [p["id"] for p in m.pick_posts(posts, log or {}, NOW)]


# Текст: хэштеги в хвосте уходят, остальное без изменений.
assert m.strip_hashtags("А & Б\n\nТекст #1 <b>\n\n#sv_fashion_media #Dior") == "А & Б\n\nТекст #1 <b>"
assert m.strip_hashtags("Заголовок\n\nКонец. #Dior #Мода") == "Заголовок\n\nКонец."
assert m.to_html("Elie Saab и H&M\n\n<текст>") == "<b>Elie Saab и H&amp;M</b>\n\n&lt;текст&gt;"

# Отбор: рилсы, сторис, пустые и старые не идут; порядок — от старых к новым.
assert ids([post("reel", assets=[VID], kind="reel"), post("story", kind="story"),
            post("empty", text=""), post("tags", text="#a_b #мода"),
            post("old", sent="2026-12-19T09:00:00.000Z")]) == []
assert ids([post("b"), post("a", sent="2026-12-21T08:00:00.000Z")]) == ["a", "b"]

# Повторов нет — ни по ID, ни по ссылке Instagram.
row = lambda s, link="": {"id": "rec", "status": s, "link": link}
assert ids([post("a")], {"a": row(m.SENT)}) == []
assert ids([post("a")], {"a": row(m.SENDING)}) == []
assert ids([post("a")], {"a": row(m.FAILED)}) == ["a"]
assert ids([post("copy", link="L")], {"a": row(m.SENT, "L")}) == []

# Отправка: длинный текст — сообщение с картинкой над ним, короткий — фото.
calls, writes = [], []


def fake_tg(method, files=None, **params):
    calls.append((method, params))
    return {"ok": True, "result": {"message_id": 7}}


m.tg = fake_tg
m.load_cover = lambda url: b"jpg"
m.host_cover = lambda pid, data: "http://r2/c.jpg"
m.write_log = lambda rid, fields: writes.append(fields) or "rec"

m.send_post("@c", post("a", text="З\n\n" + "я" * 1500))
assert calls[-1][0] == "sendMessage" and calls[-1][1]["link_preview_options"]["show_above_text"]
m.send_post("@c", post("a"))
assert calls[-1][0] == "sendPhoto"

# Журнал пишется до отправки и закрывается ссылкой.
writes.clear()
m.mirror(post("a"), None, True)
assert [w["Статус"] for w in writes] == [m.SENDING, m.SENT]
assert writes[-1]["Telegram"].endswith("/yudashkin_academy/7")


# Нет ответа Телеграма — статус остаётся «Отправляется», повтора не будет.
def boom(*args):
    raise m.Ambiguous("ReadTimeout")


m.send_post = boom
writes.clear()
m.mirror(post("a"), None, True)
assert [w["Статус"] for w in writes] == [m.SENDING]

# Нет прав — предупреждаем один раз.
calls.clear()
m.mirror(post("a"), None, False)
m.mirror(post("a"), row(m.NO_ACCESS), False)
assert len(calls) == 1

print("OK")
