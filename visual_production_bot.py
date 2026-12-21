import os
import re
import json
import math
import time
import subprocess
import textwrap
from io import BytesIO
from pathlib import Path
from datetime import datetime, timezone
from typing import Any, Dict, List, Tuple

import requests
import anthropic
from PIL import Image, ImageDraw, ImageFont

from r2_storage import r2_is_configured, upload_file_to_r2
from buffer_publish import buffer_is_configured, create_instagram_draft
from photo_editor import find_photos, prepare_photo_from_url
from post_layout import (
    pick_palette,
    render_classic_text_post,
    render_post_carousel,
    render_post_cover,
)


# =========================================================
# ENV
# =========================================================

ANTHROPIC_API_KEY = os.environ["ANTHROPIC_API_KEY"]
KREA_API_KEY = os.environ["KREA_API_KEY"]
AIRTABLE_API_KEY = os.environ["AIRTABLE_API_KEY"]
AIRTABLE_BASE_ID = os.environ["AIRTABLE_BASE_ID"]

ANTHROPIC_MODEL = (os.environ.get("ANTHROPIC_MODEL") or "claude-sonnet-4-6").strip()

AIRTABLE_TABLE_NAME = os.environ.get("AIRTABLE_TABLE_NAME", "Visual Jobs")
AIRTABLE_VIEW_NAME = os.environ.get("AIRTABLE_VIEW_NAME", "Queued Visual Jobs")

BRAND_NAME = os.environ.get("BRAND_NAME", "SV FASHION MEDIA")
INSTAGRAM_HANDLE = os.environ.get("INSTAGRAM_HANDLE", "@sv_fashionacademy")
GITHUB_RUN_URL = os.environ.get("GITHUB_RUN_URL", "")
GITHUB_RUN_ID = os.environ.get("GITHUB_RUN_ID", "")

OUTPUT_DIR = Path(os.environ.get("OUTPUT_DIR", "outputs"))
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

# Krea endpoints
# Если у тебя в текущем тестовом коде другие endpoint'ы — просто замени значения в secrets/env.
KREA_API_BASE = "https://api.krea.ai"
KREA_ASPECT_RATIO = "4:5"
# Typography / rendering
CANVAS_W = 1080
CANVAS_H = 1350


def _parse_rgb(value, default):
    try:
        parts = [int(x.strip()) for x in str(value).split(",")]
        if len(parts) == 3 and all(0 <= p <= 255 for p in parts):
            return tuple(parts)
    except Exception:
        pass
    return default


# Text-only "Post" slide styling (env-overridable so it's easy to retune later).
POST_BG_COLOR = _parse_rgb(os.environ.get("POST_BG_COLOR"), (18, 35, 30))
POST_TEXT_COLOR = _parse_rgb(os.environ.get("POST_TEXT_COLOR"), (255, 255, 255))
POST_FONT_REGULAR = os.environ.get("POST_FONT_REGULAR", "fonts/Montserrat-Regular.ttf")
POST_FONT_BOLD = os.environ.get("POST_FONT_BOLD", "fonts/Montserrat-Bold.ttf")
MAX_SLIDES = 7
MIN_SLIDES = 5

# Fonts
FONT_REGULAR = os.environ.get(
    "FONT_REGULAR",
    "/usr/share/fonts/truetype/dejavu/DejaVuSansCondensed.ttf"
)
FONT_BOLD = os.environ.get(
    "FONT_BOLD",
    "/usr/share/fonts/truetype/dejavu/DejaVuSansCondensed-Bold.ttf"
)

# Statuses
STATUS_QUEUED = "Queued"
STATUS_BRIEF_READY = "Brief Ready"
STATUS_PROMPTS_APPROVED = "Prompts Approved"
STATUS_RENDERING = "In Production"
STATUS_NEEDS_REVIEW = "Needs Visual Review"
STATUS_APPROVED = "Approved Visual"
STATUS_NEEDS_TEXT_REVIEW = "Needs Text Review"
STATUS_APPROVED_TEXT = "Approved Text"
STATUS_READY_FOR_BUFFER = "Ready for Buffer"
STATUS_REDO_SLIDES = "Redo Slides"
STATUS_ERROR = "Failed"

# Форматы поста: 'Post' — карточки с реальными фото по теме, 'Post Text' —
# карточки только из текста на цветном фоне. Выбор делается при согласовании
# темы в Телеграме и едет сюда в поле Format.
POST_FORMAT_WITH_PHOTOS = "post"
POST_FORMAT_TEXT_ONLY = "post text"
POST_FORMATS = (POST_FORMAT_WITH_PHOTOS, POST_FORMAT_TEXT_ONLY)


# =========================================================
# HELPERS
# =========================================================

def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


_TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}


def slugify_ascii(text: str) -> str:
    """Lowercase ASCII slug (Cyrillic transliterated) safe for URLs/keys."""
    chars = []
    for ch in str(text or "").lower():
        if ch in _TRANSLIT:
            chars.append(_TRANSLIT[ch])
        elif ch.isalnum() and ord(ch) < 128:
            chars.append(ch)
        else:
            chars.append("-")
    slug = re.sub(r"-+", "-", "".join(chars)).strip("-")
    return slug


def build_job_r2_folder(record: Dict[str, Any]) -> str:
    """
    Human-readable, chronologically sortable R2 folder for one job:
        <YYYY-MM-DD>_<title-slug>_<record_id>
    Deterministic per record (derived from stable fields), so every step of a
    job writes into the SAME folder, and folders sort by creation date.
    """
    record_id = record.get("id", "unknown")
    fields = record.get("fields", {})
    created = str(record.get("createdTime", "") or "")
    date_part = created[:10] if len(created) >= 10 else "0000-00-00"
    title = safe_get(fields, "Source Post Title") or safe_get(fields, "Job Title") or "untitled"
    slug = slugify_ascii(title)[:40].strip("-") or "untitled"
    return f"{date_part}_{slug}_{record_id}"


def mirror_to_r2(local_path: Any, key: str, fallback_url: str) -> str:
    """
    Upload a freshly generated file to Cloudflare R2 and return its PERMANENT
    public URL. If R2 is not configured, or the upload fails for any reason,
    return the original (Krea) URL so the pipeline never breaks.
    """
    if not r2_is_configured():
        return fallback_url

    try:
        return upload_file_to_r2(str(local_path), key)
    except Exception as exc:
        print("R2 upload failed, falling back to original URL. Error:", repr(exc))
        return fallback_url


def upload_to_r2_public(local_path: Any, key: str) -> str:
    """
    Выложить локальный файл на хостинг и вернуть постоянную ссылку.

    В отличие от mirror_to_r2 запасной ссылки здесь нет: файл сделан у нас,
    и если он не выложился, то показывать нечего. Возвращает пустую строку.
    """
    if not r2_is_configured():
        print("Хостинг не настроен — ссылку получить негде.")
        return ""
    try:
        return upload_file_to_r2(str(local_path), key)
    except Exception as exc:
        print("Загрузка на хостинг не удалась:", repr(exc))
        return ""


def safe_get(fields: Dict[str, Any], key: str, default: str = "") -> str:
    value = fields.get(key, default)
    if value is None:
        return default
    if isinstance(value, list):
        return ", ".join(str(x) for x in value if x is not None)
    return str(value)


def clamp_slide_count(value: Any) -> int:
    try:
        n = int(value)
    except Exception:
        n = 6
    return max(MIN_SLIDES, min(MAX_SLIDES, n))


def extract_json(text: str) -> Dict[str, Any]:
    text = text.strip()

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        raise ValueError(f"No JSON object found in model response:\n{text}")

    return json.loads(match.group(0))


def ensure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)


def shorten(text: str, limit: int = 600) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit] + "..."
def append_note(existing_notes: str, new_note: str) -> str:
    existing = (existing_notes or "").strip()
    note = (new_note or "").strip()

    if existing and note:
        return existing + "\n\n---\n\n" + note

    if note:
        return note

    return existing


# =========================================================
# AIRTABLE
# =========================================================

def airtable_headers() -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {AIRTABLE_API_KEY}",
        "Content-Type": "application/json",
    }


def airtable_base_url() -> str:
    return f"https://api.airtable.com/v0/{AIRTABLE_BASE_ID}/{requests.utils.quote(AIRTABLE_TABLE_NAME, safe='')}"


def get_queued_visual_jobs(limit: int = 1) -> List[Dict[str, Any]]:
    """
    Fetch the next visual job the PRODUCTION bot can actually act on.

    Actionable states:
      - 'Prompts Approved'  -> generate reel keyframes (AFTER the human reviewed
                               and approved the keyframe prompts and count).
      - 'Approved Visual'   -> reel motion / carousel overlay.
      - 'Approved Text'     -> finalize (sound, caption / ready for buffer).
      - 'Redo Slides'       -> re-render only the carousel slides listed in the
                               'Redo Slides' field, then back to review.
      - 'Brief Ready' for CAROUSELS only -> generate raw carousel images.

    Reels at 'Brief Ready' are intentionally NOT fetched: that is the review
    gate where the human edits the keyframe prompts and sets Keyframe Count,
    then moves the record to 'Prompts Approved' to start generation.

    We query by formula (not a view) so the gate works no matter how the
    Airtable views are configured.
    """
    url = airtable_base_url()

    actionable_formula = (
        "OR("
        "{Visual Status}='Prompts Approved',"
        "{Visual Status}='Approved Visual',"
        "{Visual Status}='Approved Text',"
        "{Visual Status}='Redo Slides',"
        # Пост с фото на 'Brief Ready', у которого обложка ещё не собрана:
        # находим фото, рисуем обложку и оставляем запись на том же статусе.
        # Карточку с обложкой присылает телеграм-мост, решение по-прежнему
        # за человеком. Как только обложка готова, запись перестаёт быть
        # актуальной для бота и просто ждёт ответа.
        "AND("
        "{Visual Status}='Brief Ready',"
        "OR({Format}='Post',{Chosen Format}='Post'),"
        "{Cover Preview URL}='',"
        # Только свежие брифы. Иначе бот полез бы искать фото для всего
        # старого, что годами ждёт ответа на этом гейте, и завалил бы
        # Телеграм карточками по темам, которые давно неактуальны.
        "IS_AFTER(CREATED_TIME(), DATEADD(TODAY(), -7, 'days'))"
        "),"
        "AND("
        "{Visual Status}='Brief Ready',"
        "NOT(FIND('Reel', {Format} & ' ' & {Chosen Format})),"
        "{Format}!='Post',"
        "{Chosen Format}!='Post',"
        # 'Post Text' — тот же человеческий гейт, что и 'Post': ждём ответа
        # в Телеграме. Без этой пары строк текстовый пост на 'Brief Ready'
        # подхватывался бы здесь и уезжал в ветку карусели.
        "{Format}!='Post Text',"
        "{Chosen Format}!='Post Text'"
        ")"
        ")"
    )

    params = {
        "maxRecords": limit,
        "filterByFormula": actionable_formula,
    }

    response = requests.get(url, headers=airtable_headers(), params=params, timeout=30)
    print("Read Visual Jobs status:", response.status_code)
    print("Read Visual Jobs preview:", shorten(response.text, 1200))

    response.raise_for_status()
    data = response.json()
    return data.get("records", [])


def update_airtable_record(record_id: str, fields: Dict[str, Any]) -> None:
    url = f"{airtable_base_url()}/{record_id}"
    payload = {
        "fields": fields,
        "typecast": True,
    }
    response = requests.patch(url, headers=airtable_headers(), json=payload, timeout=30)
    print("Update Visual Job status:", response.status_code)
    print("Update Visual Job preview:", shorten(response.text, 1200))
    response.raise_for_status()

def fetch_airtable_record(record_id: str) -> Dict[str, Any]:
    table_name = requests.utils.quote(AIRTABLE_TABLE_NAME, safe="")
    url = f"https://api.airtable.com/v0/{AIRTABLE_BASE_ID}/{table_name}/{record_id}"

    headers = {
        "Authorization": f"Bearer {AIRTABLE_API_KEY}",
    }

    response = requests.get(url, headers=headers, timeout=60)

    if response.status_code >= 300:
        raise RuntimeError(
            f"Airtable fetch failed: {response.status_code} {response.text}"
        )

    return response.json()
def build_output_links_text(raw_items: List[Dict[str, str]], assembled_paths: List[str]) -> str:
    lines = []
    lines.append(f"Generated at: {now_iso()}")
    lines.append("")

    lines.append("Krea raw images:")
    for item in raw_items:
        slide_num = item["slide"]
        url = item["url"]
        job_id = item["job_id"]
        lines.append(f"Slide {slide_num}: {url} | job_id: {job_id}")

    lines.append("")
    lines.append("Assembled local files:")
    for path in assembled_paths:
        lines.append(path)

    return "\n".join(lines)


# =========================================================
# SOURCE CONTEXT
# =========================================================

def build_source_context(fields: Dict[str, Any]) -> str:
    """
    Собираем максимум полезного контекста из Visual Jobs.
    Если каких-то полей нет — ничего страшного.
    """

    source_post_title = safe_get(fields, "Source Post Title")
    source_post_text = safe_get(fields, "Source Post Text")
    source_final_caption = safe_get(fields, "Source Final Caption")
    source_raw_text = safe_get(fields, "Source Raw Text")
    source_hook = safe_get(fields, "Source Hook")
    source_url = safe_get(fields, "Source URL")
    chosen_format = safe_get(fields, "Chosen Format", safe_get(fields, "Format", "Carousel"))
    visual_mode = safe_get(fields, "Visual Mode", "Hybrid")
    job_title = safe_get(fields, "Job Title", "Visual Production Job")

    blocks = [
        f"Job Title: {job_title}",
        f"Chosen Format: {chosen_format}",
        f"Visual Mode: {visual_mode}",
        f"Source Post Title: {source_post_title}",
        f"Source Hook: {source_hook}",
        f"Source Post Text: {source_post_text}",
        f"Source Final Caption: {source_final_caption}",
        f"Source Raw Text: {source_raw_text}",
        f"Source URL: {source_url}",
    ]

    return "\n".join(block for block in blocks if block.strip())


# =========================================================
# CLAUDE / BRIEF GENERATION
# =========================================================

def generate_visual_brief(record: Dict[str, Any]) -> Dict[str, Any]:
    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)

    fields = record["fields"]
    source_context = build_source_context(fields)

    system_prompt = f"""
Ты — Visual Editor и Creative Director для {BRAND_NAME}.

Контекст бренда:
- Умное, но не скучное fashion-медиа
- Не глянец ради глянца, а editorial intelligence
- Умеренный минимализм, дистанция, ощущение premium
- Визуал должен ощущаться как luxury fashion editorial, not stock

Твоя задача:
1. Создать visual brief для одного поста
2. Сразу спроектировать карусель 5–7 слайдов
3. Дать Krea-ready prompts для каждого слайда

ЖЁСТКИЕ ПРАВИЛА:
- Для карусели всегда выбирай от 5 до 9 слайдов
- Делай не механические 9, а столько, сколько действительно нужно по смыслу
- Слайд 1 — cover
- Последний слайд — чёткий editorial takeaway / финальная мысль
- Каждый слайд должен содержать КОРОТКИЙ текст
- Текст для слайда должен быть типографически удобным:
  - максимум 2 короткие строки
  - максимум примерно 12 слов в строке
  - не писать длинные абзацы
- Первый слайд: короткий cover headline, 2–5 слов
- Body slides: короткие ясные мысли, не caption-length

Правила визуального языка для Krea:
- The object must look like a deliberate fashion editorial symbol, not a random product still life.
- Composition should feel like a magazine cover background, with clear negative space reserved for typography.
- cold editorial light
- matte surfaces
- stone / linen / paper / plaster textures
- quiet premium mood
- no people unless conceptually necessary
- no stock photo feel
- no glossy catalogue look
- no visual clutter
- no text inside the generated image

Если тема слабая для карусели, всё равно выстрой её так, чтобы структура была сильной:
hook → contrast → explanation → implication → final line
"""

    user_prompt = f"""
Вот контекст исходного поста:

{source_context}

Верни СТРОГО валидный JSON.
Без markdown. Без пояснений.

Схема:
{{
  "job_title": "короткое название visual job",
  "chosen_format": "Carousel" или "Reel + Carousel",
  "visual_mode": "Hybrid" или другое",
  "visual_hook": "короткий hook для visual brief",
  "visual_concept": "5-10 предложений про общую визуальную систему",
  "reel_hook": "короткий reel hook",
  "reel_duration": "30 sec",
  "reel_script": "короткий reel script",
  "shot_list": "список сцен для reel",
  "on_screen_text": "какие фразы поверх видео",
  "carousel_cover": "заголовок обложки, 2-5 слов",
  "slide_count": 5,
  "slide_texts": [
    "Слайд 1 текст",
    "Слайд 2 текст",
    "Слайд 3 текст"
  ],
  "krea_model_recommendation": "Krea Image / Nano Banana / Manual Choice",
  "render_notes": "технические примечания по рендеру и монтажу",
  "krea_prompt_pack": "общие style rules и negative prompts",
  "krea_prompts": [
    "prompt for slide 1",
    "prompt for slide 2",
    "prompt for slide 3"
  ]
}}

Требования:
- slide_count от 5 до 7
- slide_texts длиной ровно slide_count
- slide_texts[0] должен смыслово совпадать с carousel_cover
- krea_prompts длиной ровно slide_count
- slide_texts должны быть короткими, пригодными для хорошей типографики
- не делай длинных абзацев в slide_texts
"""

    message = client.messages.create(
        model=ANTHROPIC_MODEL,
        max_tokens=3000,
        system=system_prompt,
        messages=[{"role": "user", "content": user_prompt}],
    )

    response_text = message.content[0].text
    print("Claude brief raw response:")
    print(response_text)

    brief = extract_json(response_text)

    required = [
        "job_title",
        "chosen_format",
        "visual_mode",
        "visual_hook",
        "visual_concept",
        "reel_hook",
        "reel_duration",
        "reel_script",
        "shot_list",
        "on_screen_text",
        "carousel_cover",
        "slide_count",
        "slide_texts",
        "krea_model_recommendation",
        "render_notes",
        "krea_prompt_pack",
        "krea_prompts",
    ]
    for key in required:
        if key not in brief:
            raise ValueError(f"Claude response missing key: {key}")

    brief["slide_count"] = clamp_slide_count(brief["slide_count"])

    if not isinstance(brief["slide_texts"], list):
        raise ValueError("slide_texts must be a list")
    if not isinstance(brief["krea_prompts"], list):
        raise ValueError("krea_prompts must be a list")

    # Нормализуем длины
    slide_texts = [str(x).strip() for x in brief["slide_texts"] if str(x).strip()]
    krea_prompts = [str(x).strip() for x in brief["krea_prompts"] if str(x).strip()]

    # Если Claude вернул меньше — дополним
    while len(slide_texts) < brief["slide_count"]:
        slide_texts.append("EDITORIAL THOUGHT")

    while len(krea_prompts) < brief["slide_count"]:
        idx = len(krea_prompts) + 1
        fallback_prompt = (
            f"{brief['krea_prompt_pack']} "
            f"Slide {idx}. Editorial luxury still image with clear negative space, "
            f"aligned with the theme: {slide_texts[idx - 1]}"
        )
        krea_prompts.append(fallback_prompt)

    brief["slide_texts"] = slide_texts[:brief["slide_count"]]
    brief["krea_prompts"] = krea_prompts[:brief["slide_count"]]

    return brief


def format_slide_copy_for_airtable(slide_texts: List[str]) -> str:
    lines = []
    for idx, text in enumerate(slide_texts, start=1):
        lines.append(f"Slide {idx}: {text}")
    return "\n".join(lines)
    
def parse_generated_carousel_prompts(
    fields: Dict[str, Any],
    slide_count: int,
) -> List[str]:
    raw = safe_get(fields, "Generated Carousel Prompts").strip()

    if not raw:
        raise RuntimeError(
            "Generated Carousel Prompts is empty. "
            "Production Bot must use separate slide prompts, not Krea Prompt Pack."
        )

    parts = [
        part.strip()
        for part in re.split(r"\n\s*---\s*\n", raw)
        if part.strip()
    ]

    if len(parts) != slide_count:
        raise RuntimeError(
            f"Generated Carousel Prompts count mismatch: "
            f"got {len(parts)}, expected {slide_count}."
        )

    return parts

def extract_krea_raw_items_from_output_links(output_links: str) -> List[Dict[str, str]]:
    items: List[Dict[str, str]] = []

    raw = output_links or ""

    matches = re.finditer(
        r"Slide\s+(\d+):\s*(https?://[^\s|]+)(?:\s*\|\s*job_id:\s*([A-Za-z0-9-]+))?",
        raw,
        re.IGNORECASE,
    )

    for match in matches:
        items.append(
            {
                "slide": match.group(1),
                "url": match.group(2),
                "job_id": match.group(3) or "",
            }
        )

    items.sort(key=lambda item: int(item["slide"]))

    return items


def parse_redo_slide_numbers(value: Any, slide_count: int) -> List[int]:
    """
    Slide numbers the owner asked to re-render, taken from the 'Redo Slides'
    field. Written by the Telegram bridge from a free-form reply, so accept
    anything number-shaped: "2 5", "2,5", "переделать 2 и 5".

    Out-of-range and duplicate numbers are dropped rather than raising — a
    typo in Telegram must not park the job at Failed.
    """
    numbers: List[int] = []

    for token in re.findall(r"\d+", str(value or "")):
        number = int(token)
        if 1 <= number <= slide_count and number not in numbers:
            numbers.append(number)

    return sorted(numbers)

def parse_slide_copy_for_generation(
    slide_copy: str,
    slide_count: int,
    carousel_cover: str,
    fallback_title: str,
) -> List[str]:
    raw = str(slide_copy or "").replace("\r\n", "\n").strip()

    def clean_text(value: str) -> str:
        value = str(value or "").strip()

        value = re.sub(r"\s+", " ", value).strip()
        value = value.strip()
        value = value.strip("|/").strip()
        value = value.strip("«»\"'“”‘’").strip()

        value = re.sub(
            r"(?i)^\s*(?:slide|слайд)\s*\d+\s*[:：.)-]\s*",
            "",
            value,
        ).strip()

        value = value.strip("«»\"'“”‘’").strip()

        return value

    slides_by_number: Dict[int, str] = {}

    if raw:
        marker_pattern = re.compile(
            r"(?i)"
            r"(?:^|\n|\s*[|/]\s*)"
            r"(?:slide|слайд)\s*(\d+)\s*[:：.)-]\s*"
        )

        markers = list(marker_pattern.finditer(raw))

        if markers:
            before_first_marker = raw[: markers[0].start()]
            cover_text = clean_text(before_first_marker)

            if cover_text:
                slides_by_number[1] = cover_text

            for idx, marker in enumerate(markers):
                slide_num = int(marker.group(1))
                start = marker.end()
                end = markers[idx + 1].start() if idx + 1 < len(markers) else len(raw)

                slide_text = clean_text(raw[start:end])

                if slide_text:
                    slides_by_number[slide_num] = slide_text

        else:
            parts = [
                clean_text(part)
                for part in re.split(r"\n+|\s+[|/]\s+", raw)
                if clean_text(part)
            ]

            for idx, part in enumerate(parts, start=1):
                if idx <= slide_count:
                    slides_by_number[idx] = part

    if 1 not in slides_by_number:
        cover = clean_text(carousel_cover)

        if cover:
            slides_by_number[1] = cover
        else:
            slides_by_number[1] = clean_text(fallback_title) or "EDITORIAL NOTE"

    slides: List[str] = []

    for slide_num in range(1, slide_count + 1):
        slides.append(slides_by_number.get(slide_num, ""))

    return slides[:slide_count]

def build_carousel_prompts_from_krea_prompt_pack(
    fields: Dict[str, Any],
    slide_texts: List[str],
    slide_count: int,
) -> List[str]:
    pack = safe_get(fields, "Krea Prompt Pack").strip()

    if not pack:
        raise RuntimeError("Krea Prompt Pack is empty. Visual Brief Bot must create it first.")

    style_match = re.search(
        r"(?is)STYLE RULES\s*:\s*(.*?)(?:---\s*NEGATIVE PROMPTS\s*:|NEGATIVE PROMPTS\s*:|$)",
        pack,
    )

    negative_match = re.search(
        r"(?is)NEGATIVE PROMPTS\s*:\s*(.*)$",
        pack,
    )

    global_rules = []

    if style_match:
        global_rules.append("STYLE RULES: " + style_match.group(1).strip())

    if negative_match:
        global_rules.append("NEGATIVE PROMPTS: " + negative_match.group(1).strip())

    global_rules_text = "\n".join(global_rules).strip()

    carousel_source = re.split(
        r"(?is)---\s*(?:REEL SCENES|STYLE RULES|NEGATIVE PROMPTS)\s*:?",
        pack,
    )[0].strip()

    cover_text = ""
    cover_match = re.search(
        r"(?is)COVER IMAGE[^:]*:\s*(.*?)(?:---\s*CAROUSEL|CAROUSEL SLIDE IMAGES|(?:SLIDE|СЛАЙД)\s*2\s*:|$)",
        carousel_source,
    )

    if cover_match:
        cover_text = cover_match.group(1).strip()

    slide_matches = list(
        re.finditer(
            r"(?is)(?:SLIDE|СЛАЙД)\s*(\d+)\s*:\s*",
            carousel_source,
        )
    )

    prompt_by_slide: Dict[int, str] = {}

    for idx, match in enumerate(slide_matches):
        number = int(match.group(1))
        start = match.end()
        end = slide_matches[idx + 1].start() if idx + 1 < len(slide_matches) else len(carousel_source)

        text = carousel_source[start:end].strip()
        text = re.sub(r"(?is)---.*$", "", text).strip()

        if text:
            prompt_by_slide[number] = text

    prompts: List[str] = []

    for slide_num in range(1, slide_count + 1):
        if slide_num == 1 and cover_text:
            prompt = cover_text
        else:
            prompt = prompt_by_slide.get(slide_num, "")

        if not prompt:
            prompt = (
                f"{pack}\n\n"
                f"Slide {slide_num} overlay text: {slide_texts[slide_num - 1]}"
            )

        prompt = f"""
{prompt}

Overlay text will be added manually.
Do not generate readable text inside the image.
No logo. No watermark.
Leave clear negative space for typography.

{global_rules_text}
""".strip()

        prompts.append(prompt)

    return prompts

def brief_to_airtable_fields(brief: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "Job Title": brief["job_title"],
        "Chosen Format": brief["chosen_format"],
        "Format": brief["chosen_format"],
        "Visual Mode": brief["visual_mode"],
        "Visual Hook": brief["visual_hook"],
        "Visual Concept": brief["visual_concept"],
        "Reel Hook": brief["reel_hook"],
        "Reel Duration": brief["reel_duration"],
        "Reel Script": brief["reel_script"],
        "Shot List": brief["shot_list"],
        "On-screen Text": brief["on_screen_text"],
        "Carousel Cover": brief["carousel_cover"],
        "Slide Count": brief["slide_count"],
        "Slide Copy": format_slide_copy_for_airtable(brief["slide_texts"]),
        "Krea Model Recommendation": "Manual Choice",
        "Render Notes": brief["render_notes"],
        "Visual Status": STATUS_RENDERING,
    }


# =========================================================
# KREA
# =========================================================

def krea_headers() -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {KREA_API_KEY}",
        "Content-Type": "application/json",
    }


def create_krea_image_job(prompt: str, aspect_ratio: str = KREA_ASPECT_RATIO) -> str:
    import time

    url = f"{KREA_API_BASE}/generate/image/krea/krea-2/medium"

    payload = {
        "prompt": prompt[:4000],
        "aspect_ratio": aspect_ratio,
        "resolution": "1K",
        "creativity": "low",
    }

    max_attempts = 6

    for attempt in range(1, max_attempts + 1):
        response = requests.post(
            url,
            headers=krea_headers(),
            json=payload,
            timeout=60,
        )

        print("Create Krea job URL:", url)
        print("Create Krea job attempt:", attempt, "of", max_attempts)
        print("Create Krea job status:", response.status_code)
        print("Create Krea job preview:", shorten(response.text, 1200))

        if response.status_code == 429:
            retry_after = response.headers.get("Retry-After")

            if retry_after and retry_after.isdigit():
                wait_seconds = int(retry_after)
            else:
                wait_seconds = 30 * attempt

            print(f"Krea rate limit hit. Waiting {wait_seconds} seconds before retry...")
            time.sleep(wait_seconds)
            continue

        response.raise_for_status()

        data = response.json()
        job_id = data.get("job_id")

        if not job_id:
            raise RuntimeError(f"Krea did not return job_id: {data}")

        time.sleep(8)

        return job_id

    raise RuntimeError("Krea rate limit: too many requests after retries.")


def poll_krea_job(job_id: str) -> str:
    import time

    url = f"{KREA_API_BASE}/jobs/{job_id}"

    max_attempts = 90
    sleep_seconds = 10
    last_status = None

    for attempt in range(1, max_attempts + 1):
        response = requests.get(
            url,
            headers=krea_headers(),
            timeout=60,
        )

        print("Poll Krea URL:", url)
        print("Poll Krea attempt:", attempt, "of", max_attempts)
        print("Poll Krea status:", response.status_code)
        print("Poll Krea preview:", shorten(response.text, 1200))

        response.raise_for_status()

        data = response.json()
        status = str(data.get("status", "")).lower()
        last_status = status

        result = data.get("result") or {}
        urls = result.get("urls") or []

        if status == "completed" and urls:
            return urls[0]

        if status in {"failed", "error", "cancelled", "canceled"}:
            err = data.get("error") or {}
            err_code = err.get("code", "")
            err_msg = err.get("message", "")
            raise RuntimeError(
                f"Krea job failed: {job_id} | status={status} | {err_code}: {err_msg}"
            )

        time.sleep(sleep_seconds)

    raise TimeoutError(f"Krea job timed out: {job_id} | last_status={last_status}")

def download_image(url: str, destination: Path) -> None:
    response = requests.get(url, timeout=60)
    response.raise_for_status()
    destination.write_bytes(response.content)


# =========================================================
# TYPOGRAPHY
# =========================================================

def get_font(path: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(path, size=size)


def sentence_split(text: str) -> List[str]:
    text = (text or "").strip()
    if not text:
        return []

    text = text.replace(" / ", "\n")
    text = re.sub(r"\s+", " ", text).strip()

    # Разбиваем на предложения
    parts = re.split(r"(?<=[\.\!\?])\s+", text)
    cleaned = []
    for part in parts:
        part = part.strip()
        if not part:
            continue
        cleaned.extend([x.strip() for x in part.split("\n") if x.strip()])

    return cleaned if cleaned else [text]


def normalize_overlay_text(text: str, is_cover: bool = False) -> List[str]:
    """
    Правила:
    1) Каждое предложение — с новой строки
    2) Первая строка — uppercase
    3) Для cover допускается 2 строки максимум
    """
    parts = sentence_split(text)
    if not parts:
        return ["EDITORIAL"]

    lines: List[str] = []
    for idx, part in enumerate(parts):
        part = part.strip()
        if not part:
            continue
        if idx == 0:
            part = part.upper()
        lines.append(part)

    if is_cover:
        # cover жёстче ограничиваем
        if len(lines) > 2:
            first = lines[0]
            rest = " ".join(lines[1:])
            lines = [first, rest]

    return lines


def wrap_text_lines(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, max_width: int) -> List[str]:
    words = text.split()
    if not words:
        return [""]

    lines = []
    current = words[0]

    for word in words[1:]:
        trial = f"{current} {word}"
        bbox = draw.textbbox((0, 0), trial, font=font)
        width = bbox[2] - bbox[0]
        if width <= max_width:
            current = trial
        else:
            lines.append(current)
            current = word

    lines.append(current)
    return lines


def prepare_text_block(
    draw: ImageDraw.ImageDraw,
    lines: List[str],
    is_cover: bool,
    max_width: int,
) -> Tuple[List[Tuple[str, str]], int, int]:
    """
    Возвращает:
    [
      ("bold", "FIRST LINE"),
      ("regular", "second line"),
      ...
    ]
    + width + height
    """
    if is_cover:
        font_bold = get_font(FONT_BOLD, 58)
        font_regular = get_font(FONT_REGULAR, 58)
        line_spacing = 8
    else:
        font_bold = get_font(FONT_BOLD, 42)
        font_regular = get_font(FONT_REGULAR, 42)
        line_spacing = 6

    prepared: List[Tuple[str, str]] = []
    max_block_width = 0
    total_height = 0

    for idx, raw_line in enumerate(lines):
        role = "bold" if idx == 0 else "regular"
        font = font_bold if role == "bold" else font_regular

        wrapped = wrap_text_lines(draw, raw_line, font, max_width)
        for line in wrapped:
            prepared.append((role, line))
            bbox = draw.textbbox((0, 0), line, font=font)
            w = bbox[2] - bbox[0]
            h = bbox[3] - bbox[1]
            max_block_width = max(max_block_width, w)
            total_height += h + line_spacing

    total_height = max(0, total_height - line_spacing)
    return prepared, max_block_width, total_height


def draw_brand_header(draw: ImageDraw.ImageDraw, slide_num: int, total_slides: int) -> None:
    header_font = get_font(FONT_REGULAR, 26)
    small_font = get_font(FONT_REGULAR, 22)

    # Brand
    draw.text((80, 70), BRAND_NAME, fill=(255, 255, 255, 235), font=header_font)

    # line under brand
    draw.line((80, 125, 180, 125), fill=(255, 255, 255, 220), width=2)

    # slide counter
    counter = f"{slide_num:02d}/{total_slides:02d}"
    bbox = draw.textbbox((0, 0), counter, font=small_font)
    w = bbox[2] - bbox[0]
    draw.text((CANVAS_W - 80 - w, 70), counter, fill=(255, 255, 255, 235), font=small_font)


def draw_handle(draw: ImageDraw.ImageDraw) -> None:
    handle_font = get_font(FONT_REGULAR, 22)
    draw.text((80, CANVAS_H - 95), INSTAGRAM_HANDLE, fill=(255, 255, 255, 235), font=handle_font)


def add_text_overlay(
    base: Image.Image,
    slide_text: str,
    slide_num: int,
    total_slides: int,
    is_cover: bool = False,
) -> Image.Image:
    img = base.convert("RGBA")
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    draw_brand_header(draw, slide_num, total_slides)
    draw_handle(draw)

    lines = normalize_overlay_text(slide_text, is_cover=is_cover)

    text_area_width = int(CANVAS_W * 0.70) if is_cover else int(CANVAS_W * 0.68)
    prepared, block_w, block_h = prepare_text_block(
        draw,
        lines,
        is_cover=is_cover,
        max_width=text_area_width,
    )

    box_padding_y = 20
    text_left_padding = 48

    if is_cover:
        box_y = int(CANVAS_H * 0.37)
    else:
        box_y = int(CANVAS_H * 0.60)

    rect_h = block_h + box_padding_y * 2

    draw.rectangle(
        [0, box_y, img.width, box_y + rect_h],
        fill=(0, 0, 0, 55),
    )

    if is_cover:
        font_bold = get_font(FONT_BOLD, 58)
        font_regular = get_font(FONT_REGULAR, 58)
        line_spacing = 8
    else:
        font_bold = get_font(FONT_BOLD, 42)
        font_regular = get_font(FONT_REGULAR, 42)
        line_spacing = 6

    cursor_x = text_left_padding
    cursor_y = box_y + box_padding_y

    for role, line in prepared:
        font = font_bold if role == "bold" else font_regular
        draw.text((cursor_x, cursor_y), line, fill=(255, 255, 255, 255), font=font)
        bbox = draw.textbbox((0, 0), line, font=font)
        h = bbox[3] - bbox[1]
        cursor_y += h + line_spacing

    return Image.alpha_composite(img, overlay).convert("RGB")

def process_reel_brief_record(record: Dict[str, Any]) -> None:
    record_id = record["id"]
    fields = record.get("fields", {})
    existing_notes = safe_get(fields, "Render Notes", "")

    print("Reel Brief Mode detected.")
    print("Record ID:", record_id)
    print("Job Title:", safe_get(fields, "Job Title"))

    update_airtable_record(
        record_id,
        {
            "Visual Status": STATUS_RENDERING,
            "Render Notes": append_note(
                existing_notes,
                f"Reel Brief Mode started at {now_iso()}",
            ),
        },
    )

    brief = generate_reel_brief(record)

    output_links = f"""
Reel Brief Mode v1 output:
No video generated yet.
No Krea render generated yet.

This record is ready for reel review:
- Reel Hook
- Reel Script
- Shot List
- On-screen Text
- Krea Prompt Pack

Generated at:
{now_iso()}
""".strip()

    update_airtable_record(
        record_id,
        {
            "Job Title": brief["job_title"],
            "Format": "Reel",
            "Chosen Format": "Reel",
            "Visual Mode": brief["visual_mode"],
            "Visual Hook": brief["visual_hook"],
            "Visual Concept": brief["visual_concept"],
            "Reel Hook": brief["reel_hook"],
            "Reel Duration": brief["reel_duration"],
            "Reel Script": brief["reel_script"],
            "Shot List": brief["shot_list"],
            "On-screen Text": brief["on_screen_text"],
            "Krea Model Recommendation": "Manual Choice",
            "Output Links": output_links,
            "Render Notes": append_note(
                existing_notes,
                f"""
Reel Brief Mode v1 completed.

{brief["render_notes"]}

Status moved to Needs Visual Review.
Generated at {now_iso()}
""",
            ),
            "Visual Status": STATUS_NEEDS_REVIEW,
        },
    )

    print("Done. Reel brief generated and moved to Needs Visual Review.")


def download_reel_image(image_url: str, filename: str) -> str:
    output_dir = Path("outputs")
    output_dir.mkdir(exist_ok=True)

    response = requests.get(image_url, timeout=120)

    if response.status_code != 200:
        raise RuntimeError(f"Could not download reel image: {image_url}")

    output_path = output_dir / filename
    output_path.write_bytes(response.content)

    print("Saved reel keyframe:", output_path)

    return str(output_path)

def parse_reel_keyframe_prompt_blocks(fields: Dict[str, Any]) -> list[Dict[str, str]]:
    raw = safe_get(fields, "Reel Keyframe Prompts", "").strip()

    if not raw:
        raise RuntimeError(
            "Reel Keyframe Prompts is empty. "
            "Production Bot must use controlled keyframe prompts, not Krea Prompt Pack."
        )

    parts = [
        part.strip()
        for part in re.split(r"\n\s*---\s*\n", raw)
        if part.strip()
    ]

    if not parts:
        raise RuntimeError("Reel Keyframe Prompts has no usable prompt blocks.")

    total = len(parts)

    def frame_name(index: int) -> str:
        # index is 0-based; first = hook, last = final, middle = frame_N
        if index == 0:
            return "hook"
        if index == total - 1:
            return "final"
        return f"frame_{index + 1}"

    return [
        {
            "name": frame_name(index),
            "prompt": prompt,
        }
        for index, prompt in enumerate(parts)
    ]

def build_reel_keyframe_prompts(fields: Dict[str, Any]) -> list[Dict[str, str]]:
    # The user's own keyframe prompts (from 'Reel Keyframe Prompts') are the
    # source of truth and already contain all creative direction. We deliberately
    # DO NOT inject Topic / Visual Hook / Visual Concept / Reel Hook here: that
    # shared preamble was identical for every keyframe (making all images look
    # alike) and leaked hook phrases as rendered text into the pictures.
    # We also do NOT force "no text" globally, because some keyframes (e.g. a
    # closing typographic frame) intentionally contain text — each prompt decides.
    keyframe_blocks = parse_reel_keyframe_prompt_blocks(fields)

    technical_rules = """
Technical constraints (do not override the creative description above):
- One single full-frame vertical 9:16 image. One camera angle, one composition.
- Not a collage, grid, split-screen, contact sheet, storyboard or sequence. No panels.
- No logos. No watermarks. No motion.
""".strip()

    prompts: list[Dict[str, str]] = []

    for index, item in enumerate(keyframe_blocks, start=1):
        name = item["name"]
        prompt_body = item["prompt"]

        prompt = f"""{prompt_body}

{technical_rules}""".strip()

        prompts.append(
            {
                "name": name,
                "prompt": prompt,
            }
        )

    print("Using Reel Keyframe Prompts as source of truth (no shared topic preamble).")
    print("Generated keyframe prompt count:", len(prompts))

    return prompts

def process_reel_keyframes_record(record: Dict[str, Any]) -> None:
    record_id = record["id"]
    fields = record.get("fields", {})

    existing_links = safe_get(fields, "Output Links", "")
    existing_notes = safe_get(fields, "Render Notes", "")

    print("Reel Keyframes Mode detected.")
    print("Record ID:", record_id)
    print("Job Title:", safe_get(fields, "Job Title"))

    try:
        update_airtable_record(
            record_id,
            {
                "Visual Status": STATUS_RENDERING,
                "Render Notes": append_note(
                    existing_notes,
                    f"Reel Keyframes Mode started at {now_iso()}",
                ),
            },
        )

        prompts = build_reel_keyframe_prompts(fields)

        results = []

        for index, item in enumerate(prompts, start=1):
            name = item["name"]
            prompt = item["prompt"]

            print("=" * 80)
            print(f"Rendering reel keyframe {index}: {name}")
            print(prompt)

            job_id = create_krea_image_job(
                prompt=prompt,
                aspect_ratio="9:16",
            )

            image_url = poll_krea_job(job_id)

            local_path = download_reel_image(
                image_url=image_url,
                filename=f"reel_keyframe_{index:02d}_{name}.png",
            )

            permanent_url = mirror_to_r2(
                local_path,
                f"bot-output/{build_job_r2_folder(record)}/keyframes/{index:02d}_{name}.png",
                image_url,
            )

            results.append(
                {
                    "index": index,
                    "name": name,
                    "image_url": permanent_url,
                    "job_id": job_id,
                    "local_path": local_path,
                }
            )

            output_lines = []

        output_lines.append("Reel keyframes generated:")

        for item in results:
            output_lines.append(
                f"Keyframe {item['index']} — {item['name']}: {item['image_url']} | job_id: {item['job_id']}"
            )

        output_lines.append("")
        output_lines.append("Artifact: visual-production-output")
        output_lines.append(f"Generated at: {now_iso()}")

        update_airtable_record(
            record_id,
            {
                "Visual Status": STATUS_NEEDS_REVIEW,
                "Output Links": "\n".join(output_lines).strip(),
                "Render Notes": append_note(
                    existing_notes,
                    f"""
Reel Keyframes Mode completed.

Generated 3 vertical 9:16 keyframes:
1. Start frame
2. Middle frame
3. Final frame

No video generated yet.
Status moved to Needs Visual Review.

Generated at:
{now_iso()}
""",
                ),
            },
        )

        print("Done. Reel keyframes generated and moved to Needs Visual Review.")

    except Exception as exc:
        print("Reel Keyframes Mode failed:", repr(exc))

        error_text = repr(exc)

        # Krea content-moderation rejection is an expected, user-fixable case:
        # return the record to the prompt-review gate (Brief Ready) with a clear
        # note instead of a dead 'Failed', and do not crash the run.
        if "content_policy" in error_text.lower():
            update_airtable_record(
                record_id,
                {
                    "Visual Status": STATUS_BRIEF_READY,
                    "Render Notes": append_note(
                        existing_notes,
                        f"""
Krea отклонил один из кадров по своей модерации (content policy).

Что делать:
1. Откройте поле Reel Keyframe Prompts.
2. Смягчите промпт проблемного кадра — уберите обнажённость, тело,
   эротические и другие чувствительные формулировки; переведите идею
   в одежду / ткань / архивную деталь / абстракцию.
3. Снова поставьте статус Prompts Approved, чтобы перегенерировать кадры.

Подробности ошибки:
{error_text}

At {now_iso()}
""",
                    ),
                },
            )
            print("Returned to Brief Ready for prompt revision (content policy).")
            return

        update_airtable_record(
            record_id,
            {
                "Visual Status": STATUS_ERROR,
                "Render Notes": append_note(
                    existing_notes,
                    f"""
Reel Keyframes Mode failed.

Error:
{error_text}

Failed at:
{now_iso()}
""",
                ),
            },
        )

        raise

def extract_reel_keyframe_urls(output_links: str) -> List[Dict[str, str]]:
    text = output_links or ""

    pattern = r"Keyframe\s*(\d+)[^\n:]*:\s*(https?://[^\s|]+)"
    matches = re.findall(pattern, text, re.IGNORECASE)

    if not matches:
        raise RuntimeError("Could not find reel keyframe image URLs in Output Links")

    seen = set()
    results: List[Dict[str, str]] = []

    for index_text, url in matches:
        index = int(index_text)

        if index in seen:
            continue

        seen.add(index)

        if index == 1:
            name = "start"
        elif index == 2:
            name = "middle"
        elif index == 3:
            name = "final"
        else:
            name = f"extra_{index}"

        results.append(
            {
                "index": str(index),
                "name": name,
                "url": url.strip().rstrip(".,)"),
            }
        )

    results.sort(key=lambda item: int(item["index"]))

    if len(results) < 3:
        raise RuntimeError(
            f"Expected 3 reel keyframe URLs, found {len(results)}: {results}"
        )

    return results
    
def parse_selected_frame_order(text: str, max_frame: int) -> list[int]:
    text = text or ""
    numbers = re.findall(r"\d+", text)

    result = []
    seen = set()

    for number_text in numbers:
        number = int(number_text)

        if number < 1 or number > max_frame:
            continue

        if number in seen:
            continue

        seen.add(number)
        result.append(number)

    if not result:
        return list(range(1, max_frame + 1))

    return result


def apply_selected_frame_order(
    keyframes: list[Dict[str, str]],
    selected_frame_order_text: str,
    ) -> list[Dict[str, str]]:
    selected_order = parse_selected_frame_order(
        selected_frame_order_text,
        max_frame=len(keyframes),
    )

    keyframe_by_index = {
        int(item["index"]): item
        for item in keyframes
        if str(item.get("index", "")).isdigit()
    }

    selected = []

    for index in selected_order:
        item = keyframe_by_index.get(index)
        if item:
            selected.append(item)

    if not selected:
        return keyframes

    print("Selected frame order:", ",".join(str(x) for x in selected_order))
    print("Selected keyframes:", [item["index"] for item in selected])

    return selected
def parse_reel_motion_prompt_blocks(
    fields: Dict[str, Any],
    expected_count: int,
) -> list[str]:
    raw = safe_get(fields, "Reel Motion Prompts", "").strip()

    if not raw:
        raise RuntimeError(
            "Reel Motion Prompts is empty. "
            "Production Bot must use controlled motion prompts, not generic motion logic."
        )

    parts = [
        part.strip()
        for part in re.split(r"\n\s*---\s*\n", raw)
        if part.strip()
    ]

    if not parts:
        raise RuntimeError("Reel Motion Prompts has no usable blocks.")

    # Keyframe count may differ from the number of motion prompts (the user can
    # change the keyframe count). If there are too few, reuse the last motion
    # prompt so the count always matches the number of keyframes.
    while len(parts) < expected_count:
        parts.append(parts[-1])

    return parts[:expected_count]
    
def build_reel_motion_prompt(fields: Dict[str, Any]) -> str:
    title = safe_get(fields, "Source Post Title") or safe_get(fields, "Job Title")
    reel_hook = safe_get(fields, "Reel Hook")
    visual_concept = safe_get(fields, "Visual Concept")

    return f"""
Create a 5 second vertical fashion editorial video from the provided start image.

ABSOLUTE RULE:
The provided image is the locked visual reference.
Do not redesign it.
Do not reinterpret it.
Do not change the object.
Do not change the material.
Do not change the shape.

The video must preserve:
- the exact object identity
- the same silhouette
- the same texture
- the same color palette
- the same background
- the same negative space
- the same lighting mood
- the same fashion editorial atmosphere

Allowed movement only:
- extremely slow camera push-in
- very subtle parallax
- barely visible breathing in the light
- slight atmospheric depth
- tiny shadow movement

Forbidden:
- no morphing
- no transformation
- no object deformation
- no new fabric
- no additional accessories
- no logo
- no text
- no letters
- no cuts
- no montage
- no fast movement
- no TikTok style
- no zoom jump

The video should feel like:
a moving fashion magazine image,
quiet luxury,
editorial intelligence,
distance,
restraint,
negative space.

Topic:
{title}

Visual concept:
{visual_concept}

Reel hook:
{reel_hook}

Final direction:
Make the image feel alive only through camera and atmosphere.
The object itself must remain stable and unchanged.
""".strip()


def create_krea_video_job(start_image_url: str, prompt: str, duration: int = 8) -> str:
    # Veo 3.1 Fast — more reliable than Kling 2.5 (which fails with 'internal'
    # on Krea) and the strongest 2026 model for fashion garment/product
    # consistency. Veo duration must be one of 4, 6 or 8 seconds.
    url = f"{KREA_API_BASE}/generate/video/google/veo-3.1-fast"

    if duration not in (4, 6, 8):
        duration = 8

    payload = {
        "prompt": prompt[:3000],
        "start_image": start_image_url,
        "aspect_ratio": "9:16",
        "duration": duration,
        "generate_audio": False,
        # 1080p (=> 1080x1920 for 9:16). The on-screen text overlay uses fixed
        # pixel sizes/positions tuned for a 1080-wide frame, so the video must be
        # 1080 wide or the text renders oversized and mispositioned.
        "resolution": "1080p",
    }

    response = requests.post(
        url,
        headers=krea_headers(),
        json=payload,
        timeout=60,
    )

    print("Create Krea video job URL:", url)
    print("Create Krea video job status:", response.status_code)
    print("Create Krea video job preview:", shorten(response.text, 1200))

    response.raise_for_status()

    data = response.json()
    job_id = data.get("job_id")

    if not job_id:
        raise RuntimeError(f"Krea video did not return job_id: {data}")

    return job_id


def extract_video_url_from_krea_result(data: Dict[str, Any]) -> str:
    result = data.get("result") or {}

    candidates: List[str] = []

    def collect_urls(obj: Any) -> None:
        if isinstance(obj, str):
            if obj.startswith("http"):
                candidates.append(obj)
            return

        if isinstance(obj, list):
            for item in obj:
                collect_urls(item)
            return

        if isinstance(obj, dict):
            for value in obj.values():
                collect_urls(value)

    collect_urls(result)

    if not candidates:
        raise RuntimeError(f"Krea video completed but no URL found: {data}")

    for url in candidates:
        lowered = url.lower()
        if ".mp4" in lowered or "video" in lowered:
            return url

    return candidates[0]


def poll_krea_video_job(job_id: str, max_wait_seconds: int = 600) -> str:
    url = f"{KREA_API_BASE}/jobs/{job_id}"
    started = time.time()

    while time.time() - started < max_wait_seconds:
        response = requests.get(
            url,
            headers={"Authorization": f"Bearer {KREA_API_KEY}"},
            timeout=60,
        )

        print("Poll Krea video URL:", url)
        print("Poll Krea video status:", response.status_code)
        print("Poll Krea video preview:", shorten(response.text, 1200))

        response.raise_for_status()

        data = response.json()
        status = data.get("status")

        if status == "completed":
            return extract_video_url_from_krea_result(data)

        if status in {"failed", "cancelled", "canceled"}:
            raise RuntimeError(f"Krea video job failed: {data}")

        time.sleep(8)

    raise TimeoutError(f"Krea video job timed out: {job_id}")


def download_reel_video(video_url: str, filename: str) -> str:
    output_dir = Path("outputs")
    output_dir.mkdir(exist_ok=True)

    response = requests.get(video_url, timeout=180)

    if response.status_code != 200:
        raise RuntimeError(f"Could not download reel video: {video_url}")

    output_path = output_dir / filename
    output_path.write_bytes(response.content)

    print("Saved reel motion clip:", output_path)

    return str(output_path)


def process_reel_motion_record(record: Dict[str, Any]) -> None:
    record_id = record["id"]
    fields = record.get("fields", {})

    existing_links = safe_get(fields, "Output Links", "")
    existing_notes = safe_get(fields, "Render Notes", "")

    print("Reel Motion Mode detected.")
    print("Record ID:", record_id)
    print("Job Title:", safe_get(fields, "Job Title"))

    try:
        update_airtable_record(
            record_id,
            {
                "Visual Status": STATUS_RENDERING,
                "Render Notes": append_note(
                    existing_notes,
                    f"Reel Motion Mode started at {now_iso()}",
                ),
            },
        )

        keyframes = extract_reel_keyframe_urls(existing_links)

        selected_frame_order_text = safe_get(fields, "Selected Frame Order", "")
        keyframes = apply_selected_frame_order(
            keyframes,
            selected_frame_order_text,
        )

        motion_prompt_blocks = parse_reel_motion_prompt_blocks(
            fields=fields,
            expected_count=len(keyframes),
        )

        base_prompt = build_reel_motion_prompt(fields)

        print("Using Reel Motion Prompts as source of truth.")
        print("Motion prompt block count:", len(motion_prompt_blocks))

        results = []

        for item in keyframes:
            index = item["index"]
            name = item["name"]
            start_image_url = item["url"]

            motion_instruction = motion_prompt_blocks[len(results)]

            prompt = f"""
{base_prompt}

Controlled motion instruction:
{motion_instruction}

This motion clip is based on keyframe {index}: {name}.

Hard rules:
- Preserve this exact source image.
- Do not redesign the image.
- Do not change the object.
- Do not introduce visual elements from other keyframes.
- Do not add text.
- Do not add logos.
- Do not add new symbols.
- Keep movement minimal, editorial, slow, controlled.
""".strip()

            print("=" * 80)
            print(f"Rendering reel motion clip {index}: {name}")
            print("Using start image URL:", start_image_url)
            print("Motion prompt:")
            print(prompt)

            # Veo can occasionally fail a job with a transient 'internal' error.
            # Retry a few times; do NOT retry on a content/moderation rejection.
            job_id = None
            video_url = None
            video_attempts = 3
            for video_attempt in range(1, video_attempts + 1):
                try:
                    job_id = create_krea_video_job(
                        start_image_url=start_image_url,
                        prompt=prompt,
                        duration=8,
                    )
                    video_url = poll_krea_video_job(job_id)
                    break
                except RuntimeError as video_exc:
                    msg = str(video_exc).lower()
                    if "content_policy" in msg or "moderation" in msg or "safety" in msg:
                        raise
                    print(f"Video clip attempt {video_attempt}/{video_attempts} failed: {video_exc}")
                    if video_attempt >= video_attempts:
                        raise
                    time.sleep(20 * video_attempt)

            local_path = download_reel_video(
                video_url=video_url,
                filename=f"reel_motion_clip_{int(index):02d}_{name}.mp4",
            )

            permanent_url = mirror_to_r2(
                local_path,
                f"bot-output/{build_job_r2_folder(record)}/motion/{int(index):02d}_{name}.mp4",
                video_url,
            )

            results.append(
                {
                    "index": index,
                    "name": name,
                    "video_url": permanent_url,
                    "job_id": job_id,
                    "local_path": local_path,
                }
            )

        output_lines = []

        if existing_links.strip():
            output_lines.append(existing_links.strip())
            output_lines.append("")
            output_lines.append("---")
            output_lines.append("")

        output_lines.append("Reel motion clips generated:")

        for item in results:
            output_lines.append(
                f"Motion clip {item['index']} — {item['name']}: {item['video_url']} | job_id: {item['job_id']}"
            )
            output_lines.append(f"Local file: {item['local_path']}")

        output_lines.append("")
        output_lines.append("Artifact: visual-production-outputs")
        output_lines.append(f"Generated at: {now_iso()}")

        update_airtable_record(
            record_id,
            {
                "Visual Status": STATUS_NEEDS_REVIEW,
                "Output Links": "\n".join(output_lines).strip(),
                "Render Notes": append_note(
                    existing_notes,
                    f"""
Reel Motion Mode completed.

Generated 3 vertical 5 sec motion clips:
1. Start
2. Middle
3. Final

No final reel assembly yet.
Status moved to Needs Visual Review.

Generated at:
{now_iso()}
""",
                ),
            },
        )

        print("Done. 3 reel motion clips generated and moved to Needs Visual Review.")

    except Exception as exc:
        print("Reel Motion Mode failed:", repr(exc))

        error_text = repr(exc)

        # A Krea video failure that survives all retries is almost always one
        # specific keyframe Veo cannot animate — typically a pure typographic /
        # text card or a near-empty/black frame. Return the record to the review
        # gate and name the failing keyframe so the user can fix just that frame,
        # instead of dying as 'Failed'.
        try:
            failed_frame = f"keyframe {index} ({name})"
        except NameError:
            failed_frame = "a keyframe"

        if "krea video job failed" in error_text.lower():
            update_airtable_record(
                record_id,
                {
                    "Visual Status": STATUS_BRIEF_READY,
                    "Render Notes": append_note(
                        existing_notes,
                        f"""
Veo не смог сделать видео из {failed_frame} (ошибка 'internal' после 3 попыток).

Обычно так бывает, если кадр — чисто типографическая карточка (текст на фоне)
или почти пустой/очень тёмный кадр: image-to-video такие не оживляет.

Что делать:
1. В поле Reel Keyframe Prompts сделайте этот кадр ФОТОГРАФИЧЕСКИМ
   (реальная editorial-сцена, без чистого текста). Закрывающий текст бот всё равно
   наложит сам через On-screen Text — кадр не обязан содержать текст.
2. Снова поставьте Prompts Approved, затем (после кадров) Approved Visual.

Подробности:
{error_text}

At {now_iso()}
""",
                    ),
                },
            )
            print(f"Returned to Brief Ready: Veo could not animate {failed_frame}.")
            return

        update_airtable_record(
            record_id,
            {
                "Visual Status": STATUS_ERROR,
                "Render Notes": append_note(
                    existing_notes,
                    f"""
Reel Motion Mode failed.

Error:
{error_text}

Failed at:
{now_iso()}
""",
                ),
            },
        )

        raise
def extract_reel_motion_clip_urls(output_links: str) -> List[Dict[str, str]]:
    text = output_links or ""

    pattern = r"Motion clip\s*(\d+)[^\n:]*:\s*(https?://[^\s|]+)"
    matches = re.findall(pattern, text, re.IGNORECASE)

    if not matches:
        raise RuntimeError("Could not find reel motion clip URLs in Output Links")

    seen = set()
    results: List[Dict[str, str]] = []

    for index_text, url in matches:
        index = int(index_text)

        if index in seen:
            continue

        seen.add(index)

        if index == 1:
            name = "start"
        elif index == 2:
            name = "middle"
        elif index == 3:
            name = "final"
        else:
            name = f"extra_{index}"

        results.append(
            {
                "index": str(index),
                "name": name,
                "url": url.strip().rstrip(".,)"),
            }
        )

    results.sort(key=lambda item: int(item["index"]))

    if len(results) < 3:
        raise RuntimeError(
            f"Expected 3 reel motion clip URLs, found {len(results)}: {results}"
        )

    return results


def download_motion_clip(video_url: str, filename: str) -> str:
    output_dir = Path("outputs")
    output_dir.mkdir(exist_ok=True)

    response = requests.get(video_url, timeout=180)

    if response.status_code != 200:
        raise RuntimeError(f"Could not download motion clip: {video_url}")

    output_path = output_dir / filename
    output_path.write_bytes(response.content)

    print("Downloaded motion clip:", output_path)

    return str(output_path)


def assemble_reel_with_ffmpeg(clip_paths: List[str], output_filename: str = "final_reel_v1.mp4") -> str:
    output_dir = Path("outputs")
    output_dir.mkdir(exist_ok=True)

    concat_file = output_dir / "concat_list.txt"

    with concat_file.open("w", encoding="utf-8") as f:
        for path in clip_paths:
            absolute_path = Path(path).resolve()
            f.write(f"file '{absolute_path}'\n")

    output_path = output_dir / output_filename

    command = [
        "ffmpeg",
        "-y",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(concat_file),
        "-c",
        "copy",
        str(output_path),
    ]

    print("Running ffmpeg concat:")
    print(" ".join(command))

    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
    )

    print("ffmpeg stdout:")
    print(result.stdout)
    print("ffmpeg stderr:")
    print(result.stderr)

    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg concat failed with code {result.returncode}")

    print("Final reel assembled:", output_path)

    return str(output_path)


def process_reel_assembly_record(record: Dict[str, Any]) -> None:
    record_id = record["id"]
    fields = record.get("fields", {})

    existing_links = safe_get(fields, "Output Links", "")
    existing_notes = safe_get(fields, "Render Notes", "")

    print("Reel Assembly Mode detected.")
    print("Record ID:", record_id)
    print("Job Title:", safe_get(fields, "Job Title"))

    try:
        update_airtable_record(
            record_id,
            {
                "Visual Status": STATUS_RENDERING,
                "Render Notes": append_note(
                    existing_notes,
                    f"Reel Assembly Mode started at {now_iso()}",
                ),
            },
        )

        clips = extract_reel_motion_clip_urls(existing_links)

        local_clip_paths = []

        for item in clips:
            index = int(item["index"])
            name = item["name"]
            url = item["url"]

            local_path = download_motion_clip(
                video_url=url,
                filename=f"source_motion_clip_{index:02d}_{name}.mp4",
            )

            local_clip_paths.append(local_path)

        final_reel_path = assemble_reel_with_ffmpeg(
            clip_paths=local_clip_paths,
            output_filename="final_reel_v1.mp4",
        )

        output_lines = []

        if existing_links.strip():
            output_lines.append(existing_links.strip())
            output_lines.append("")
            output_lines.append("---")
            output_lines.append("")

        output_lines.append("Final reel assembled:")
        output_lines.append(f"Local file: {final_reel_path}")
        output_lines.append("Artifact: visual-production-outputs")
        output_lines.append(f"Generated at: {now_iso()}")

        update_airtable_record(
            record_id,
            {
                "Visual Status": STATUS_NEEDS_REVIEW,
                "Output Links": "\n".join(output_lines).strip(),
                "Render Notes": append_note(
                    existing_notes,
                    f"""
Reel Assembly Mode completed.

Assembled 3 motion clips into final_reel_v1.mp4.
No text overlay yet.
No voiceover yet.
Status moved to Needs Visual Review.

Generated at:
{now_iso()}
""",
                ),
            },
        )

        print("Done. Final reel assembled and moved to Needs Visual Review.")

    except Exception as exc:
        print("Reel Assembly Mode failed:", repr(exc))

        update_airtable_record(
            record_id,
            {
                "Visual Status": STATUS_ERROR,
                "Render Notes": append_note(
                    existing_notes,
                    f"""
Reel Assembly Mode failed.

Error:
{repr(exc)}

Failed at:
{now_iso()}
""",
                ),
            },
        )

        raise   
def clean_overlay_line(line: str) -> str:
    line = line or ""
    line = line.strip()

    # remove bullets / numbering
    line = re.sub(r"^\s*[-•*]\s*", "", line)
    line = re.sub(r"^\s*\d+[.)]\s*", "", line)

    # remove scene / shot labels
    line = re.sub(
        r"^\s*(scene|shot|сцена|кадр)\s*\d+\s*[:.-]\s*",
        "",
        line,
        flags=re.IGNORECASE,
    )

    # remove timecodes at the beginning:
    # 0-3 sec:, 3–8 sec:, 0:03-0:08:, etc.
    line = re.sub(
        r"^\s*\d+\s*[-–]\s*\d+\s*(sec|seconds|с|сек|секунд)\s*[:.-]\s*",
        "",
        line,
        flags=re.IGNORECASE,
    )

    line = re.sub(
        r"^\s*\d+:\d+\s*[-–]\s*\d+:\d+\s*[:.-]\s*",
        "",
        line,
        flags=re.IGNORECASE,
    )

    # remove accidental remaining internal timecode
    line = re.sub(
        r"\b\d+\s*[-–]\s*\d+\s*(sec|seconds|с|сек|секунд)\s*[:.-]\s*",
        "",
        line,
        flags=re.IGNORECASE,
    )

    line = line.strip(" \"'“”«»|")
    line = re.sub(r"\s+", " ", line).strip()

    return line


def wrap_overlay_text(text: str, width: int = 30, max_lines=2) -> str:
    text = clean_overlay_line(text)

    if not text:
        return ""

    wrapped = textwrap.wrap(
        text,
        width=width,
        break_long_words=False,
        replace_whitespace=False,
    )

    # max_lines=None (or 0) means no limit — keep every wrapped line.
    if max_lines:
        wrapped = wrapped[:max_lines]

    return "\n".join(wrapped)


def normalize_field_name(name: str) -> str:
    name = str(name or "").strip().lower()

    # protect against accidental Cyrillic letters in field names
    name = name.replace("о", "o")
    name = name.replace("е", "e")
    name = name.replace("а", "a")

    name = re.sub(r"[^a-z0-9а-яё]+", "", name)

    return name


def get_field_fuzzy(fields: Dict[str, Any], possible_names: List[str], default: str = "") -> str:
    wanted = {normalize_field_name(name) for name in possible_names}

    for actual_name, value in fields.items():
        if normalize_field_name(actual_name) in wanted:
            if value is None:
                return default
            if isinstance(value, list):
                return ", ".join(str(x) for x in value if x is not None)
            return str(value)

    return default


def split_overlay_text_blocks(raw_text: str) -> List[str]:
    raw_text = (raw_text or "").replace("\r\n", "\n").strip()

    if not raw_text:
        return []

    # Pick the separator, most explicit first:
    #   1) lines of --- , 2) blank lines, 3) single newlines (one phrase per
    #   line), 4) legacy " / " separator when everything is on one line.
    if re.search(r"(?m)^\s*-{3,}\s*$", raw_text):
        chunks = re.split(r"(?m)^\s*-{3,}\s*$", raw_text)
    elif re.search(r"\n\s*\n", raw_text):
        chunks = re.split(r"\n\s*\n", raw_text)
    elif "\n" in raw_text:
        chunks = raw_text.split("\n")
    else:
        chunks = re.split(r"\s+/\s+", raw_text)

    blocks: List[str] = []

    for chunk in chunks:
        lines: List[str] = []

        for raw_line in chunk.splitlines():
            line = raw_line.strip()

            if not line:
                continue

            # Remove bullets and numbering.
            line = re.sub(r"^\s*[-•*]\s*", "", line)
            line = re.sub(r"^\s*(?:Overlay\s*)?\d+\s*[:.)-]\s*", "", line, flags=re.I)
            # Remove scene/slide labels like "Сцена 1:", "Scene 2 -", "Слайд 3.".
            line = re.sub(
                r"^\s*(?:scene|shot|slide|сцена|кадр|слайд)\s*\d+\s*[:.)-]\s*",
                "",
                line,
                flags=re.I,
            )
            # Strip surrounding quotes / guillemets.
            line = line.strip("«»\"'“”‘’").strip()

            if line:
                lines.append(line)

        text = "\n".join(lines).strip()

        if text:
            blocks.append(text)

    return blocks


def collect_overlay_texts(fields: Dict[str, Any]) -> List[str]:
    overlay_texts: List[str] = []

    # 1. Main universal field.
    overlay_script = safe_get(fields, "Overlay Script", "").strip()

    if overlay_script:
        overlay_texts = split_overlay_text_blocks(overlay_script)

    # 2. Fallback: existing On-screen Text field.
    if not overlay_texts:
        on_screen_text = safe_get(fields, "On-screen Text", "").strip()

        if on_screen_text:
            overlay_texts = split_overlay_text_blocks(on_screen_text)

    # 3. Fallback: old Overlay 1 / Overlay 2 / Overlay 3 / ... fields.
    # This is dynamic: it supports Overlay 1 through Overlay 20 without changing code.
    if not overlay_texts:
        numbered_overlays = []

        for key, value in fields.items():
            match = re.fullmatch(r"Overlay\s+(\d+)", str(key).strip(), flags=re.I)

            if not match:
                continue

            text = str(value or "").strip()

            if not text:
                continue

            index = int(match.group(1))
            numbered_overlays.append((index, text))

        numbered_overlays.sort(key=lambda item: item[0])

        overlay_texts = [text for _, text in numbered_overlays]

    # 4. Last fallback: current record hooks only.
    # No old hardcoded phrases. No previous reel topics.
    if not overlay_texts:
        for key in ["Reel Hook", "Visual Hook", "Source Hook", "Source Post Title", "Job Title"]:
            value = safe_get(fields, key, "").strip()

            if value:
                overlay_texts.append(value)
                break

    if not overlay_texts:
        overlay_texts = ["EDITORIAL NOTE"]

    # Remove exact duplicates.
    clean_texts: List[str] = []
    seen = set()

    for text in overlay_texts:
        text = str(text or "").strip()

        if not text:
            continue

        key = re.sub(r"\s+", " ", text).lower()

        if key in seen:
            continue

        seen.add(key)
        clean_texts.append(text)

    print("Overlay texts:")
    for idx, text in enumerate(clean_texts, start=1):
        print(f"{idx}: {text}")

    return clean_texts


# Backward-compatible wrapper.
# Old code may still call parse_on_screen_texts(...), but now it uses the universal logic.
def parse_on_screen_texts(fields: Dict[str, Any], expected_count: int = 0) -> List[str]:
    return collect_overlay_texts(fields)

def write_drawtext_file(text: str, filename: str) -> str:
    output_dir = Path("outputs")
    output_dir.mkdir(exist_ok=True)

    path = output_dir / filename
    path.write_text(text, encoding="utf-8")

    return str(path.resolve())


def ffmpeg_escape_text(value: str) -> str:
    value = value or ""
    value = value.replace("\\", "\\\\")
    value = value.replace(":", "\\:")
    value = value.replace("'", "\\'")
    return value


def get_video_duration_seconds(input_video_path: str) -> float:
    command = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(input_video_path),
    ]

    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
    )

    if result.returncode != 0:
        print("Could not read video duration with ffprobe.")
        print(result.stderr)
        return 0.0

    try:
        return float(result.stdout.strip())
    except Exception:
        return 0.0


def choose_reel_overlay_font_size(text: str) -> int:
    lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]
    longest_line = max((len(line) for line in lines), default=len(str(text or "")))

    if longest_line <= 18:
        return 58

    if longest_line <= 26:
        return 52

    if longest_line <= 34:
        return 46

    return 40


def add_on_screen_text_to_reel(
    input_video_path: str,
    overlay_texts: List[str],
    output_filename: str = "final_reel_text_v1.mp4",
    segment_duration_seconds: float = 0.0,
) -> str:
    output_dir = Path("outputs")
    output_dir.mkdir(exist_ok=True)

    output_path = output_dir / output_filename

    overlay_texts = [str(text or "").strip() for text in overlay_texts if str(text or "").strip()]

    if not overlay_texts:
        overlay_texts = ["EDITORIAL NOTE"]

    text_files = []

    for idx, text in enumerate(overlay_texts, start=1):
        # Wrap long phrases so the text never runs off the frame — no line
        # limit, keep as many lines as needed. The wrapped version is stored
        # back so the font-size chooser below measures the real longest line.
        wrapped_text = wrap_overlay_text(text, width=26, max_lines=None)
        overlay_texts[idx - 1] = wrapped_text
        text_files.append(
            write_drawtext_file(
                text=wrapped_text,
                filename=f"onscreen_text_{idx:02d}.txt",
            )
        )

    total_segments = max(1, len(text_files))

    video_duration = get_video_duration_seconds(input_video_path)

    if video_duration <= 0:
        video_duration = total_segments * 5.0

    segment_duration = video_duration / total_segments

    font_regular = globals().get(
        "FONT_REGULAR",
        "/usr/share/fonts/truetype/dejavu/DejaVuSansCondensed.ttf",
    )

    font_bold = globals().get(
        "FONT_BOLD",
        "/usr/share/fonts/truetype/dejavu/DejaVuSansCondensed-Bold.ttf",
    )

    brand_name = globals().get("BRAND_NAME", "SV FASHION MEDIA")
    instagram_handle = globals().get("INSTAGRAM_HANDLE", "@sv_fashionacademy")

    filters = []

    # Brand header
    filters.append(
        "drawtext="
        f"fontfile='{font_regular}':"
        f"text='{ffmpeg_escape_text(brand_name)}':"
        "x=80:"
        "y=70:"
        "fontsize=26:"
        "fontcolor=white@0.92"
    )

    # Small brand underline
    filters.append(
        "drawbox="
        "x=80:"
        "y=125:"
        "w=120:"
        "h=2:"
        "color=white@0.82:"
        "t=fill"
    )

    # Instagram handle
    filters.append(
        "drawtext="
        f"fontfile='{font_regular}':"
        f"text='{ffmpeg_escape_text(instagram_handle)}':"
        "x=80:"
        "y=h-95:"
        "fontsize=22:"
        "fontcolor=white@0.92"
    )

    for idx, text_file in enumerate(text_files, start=1):
        start = (idx - 1) * segment_duration

        if idx == total_segments:
            end = video_duration + 0.25
        else:
            end = idx * segment_duration

        counter = f"{idx:02d}/{total_segments:02d}"
        text = overlay_texts[idx - 1]
        font_size = choose_reel_overlay_font_size(text)

        # Counter top-right
        filters.append(
            "drawtext="
            f"fontfile='{font_regular}':"
            f"text='{counter}':"
            f"enable='between(t,{start:.2f},{end:.2f})':"
            "x=w-tw-80:"
            "y=70:"
            "fontsize=22:"
            "fontcolor=white@0.92"
        )

        # Full-width semi-transparent plaque
        filters.append(
            "drawbox="
            f"enable='between(t,{start:.2f},{end:.2f})':"
            "x=0:"
            "y=ih*0.61:"
            "w=iw:"
            "h=240:"
            "color=black@0.20:"
            "t=fill"
        )

        # Main editorial text
        filters.append(
            "drawtext="
            f"fontfile='{font_bold}':"
            f"textfile='{text_file}':"
            f"enable='between(t,{start:.2f},{end:.2f})':"
            "x=80:"
            "y=h*0.64:"
            f"fontsize={font_size}:"
            "fontcolor=white:"
            "line_spacing=8"
        )

    filter_chain = ",".join(filters)

    command = [
        "ffmpeg",
        "-y",
        "-i",
        str(input_video_path),
        "-vf",
        filter_chain,
        "-map",
        "0:v:0",
        "-map",
        "0:a?",
        "-c:v",
        "libx264",
        "-preset",
        "medium",
        "-crf",
        "18",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "copy",
        str(output_path),
    ]

    print("Running ffmpeg text overlay:")
    print(" ".join(command))

    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
    )

    print("ffmpeg stdout:")
    print(result.stdout)
    print("ffmpeg stderr:")
    print(result.stderr)

    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg text overlay failed with code {result.returncode}")

    print("Final reel with text created:", output_path)

    return str(output_path)

def process_reel_text_overlay_record(record: Dict[str, Any]) -> None:
    record_id = record["id"]
    fields = record.get("fields", {})

    existing_links = safe_get(fields, "Output Links", "")
    existing_notes = safe_get(fields, "Render Notes", "")

    print("Reel Text Overlay Mode detected.")
    print("Record ID:", record_id)
    print("Job Title:", safe_get(fields, "Job Title"))

    try:
        update_airtable_record(
            record_id,
            {
                "Visual Status": STATUS_RENDERING,
                "Render Notes": append_note(
                    existing_notes,
                    f"Reel Text Overlay Mode started at {now_iso()}",
                ),
            },
        )

        # Re-download the 3 motion clips and assemble again in this runner
        clips = extract_reel_motion_clip_urls(existing_links)

        local_clip_paths = []

        for item in clips:
            index = int(item["index"])
            name = item["name"]
            url = item["url"]

            local_path = download_motion_clip(
                video_url=url,
                filename=f"text_source_motion_clip_{index:02d}_{name}.mp4",
            )

            local_clip_paths.append(local_path)

        final_reel_path = assemble_reel_with_ffmpeg(
            clip_paths=local_clip_paths,
            output_filename="final_reel_v1_for_text.mp4",
        )

        expected_overlay_count = len(local_clip_paths)

        overlay_texts = collect_overlay_texts(fields)

        if not overlay_texts:
            overlay_texts = ["EDITORIAL NOTE"]

        if len(overlay_texts) > expected_overlay_count:
            overlay_texts = overlay_texts[:expected_overlay_count]

        # If there are fewer overlay phrases than clips, reuse the last one so
        # every clip still gets a caption instead of failing the whole render.
        while len(overlay_texts) < expected_overlay_count:
            overlay_texts.append(overlay_texts[-1])

        print("Overlay texts:")
        for idx, text in enumerate(overlay_texts, start=1):
            print(f"{idx}: {text}")

        final_text_reel_path = add_on_screen_text_to_reel(
            input_video_path=final_reel_path,
            overlay_texts=overlay_texts,
            output_filename="final_reel_text_v1.mp4",
        )

        cover_title = (
            safe_get(fields, "Reel Cover Title")
            or safe_get(fields, "Source Post Title")
            or safe_get(fields, "Job Title")
            or "SV FASHION MEDIA"
        )

        reel_cover_path = create_reel_cover_from_keyframe(
            output_links=existing_links,
            title=cover_title,
            fields=fields,
        )

        output_lines = []

        if existing_links.strip():
            output_lines.append(existing_links.strip())
            output_lines.append("")
            output_lines.append("---")
            output_lines.append("")

        output_lines.append("Final reel with text generated:")
        output_lines.append(f"Local file: {final_text_reel_path}")
        output_lines.append("")
        output_lines.append("Reel cover generated:")
        output_lines.append(f"Local file: {reel_cover_path}")
        output_lines.append("")
        output_lines.append("Artifact: visual-production-outputs")
        output_lines.append(f"Generated at: {now_iso()}")

        update_airtable_record(
            record_id,
            {
                "Visual Status": STATUS_NEEDS_REVIEW,
                "Output Links": "\n".join(output_lines).strip(),
                "Render Notes": append_note(
                    existing_notes,
                    f"""
Reel Text Overlay Mode completed.

Created final_reel_text_v1.mp4.
Added 3 on-screen text overlays.
No voiceover yet.
No music yet.
Status moved to Needs Visual Review.

Generated at:
{now_iso()}
""",
                ),
            },
        )

        print("Done. Final reel with text generated and moved to Needs Visual Review.")

    except Exception as exc:
        print("Reel Text Overlay Mode failed:", repr(exc))

        update_airtable_record(
            record_id,
            {
                "Visual Status": STATUS_ERROR,
                "Render Notes": append_note(
                    existing_notes,
                    f"""
Reel Text Overlay Mode failed.

Error:
{repr(exc)}

Failed at:
{now_iso()}
""",
                ),
            },
        )

        raise 
def get_reel_cover_title(fields: Dict[str, Any], overlay_texts: List[str]) -> str:
    title = safe_get(fields, "Reel Cover Title", "")

    if not title:
        title = safe_get(fields, "Overlay 1", "")

    if not title and overlay_texts:
        title = overlay_texts[0]

    if not title:
        title = safe_get(fields, "Reel Hook", "")

    if not title:
        title = "Luxury продаёт дистанцию"

    title = clean_overlay_line(title)
    title = title.replace("\n", " ").strip()

    return title


def fit_cover_image_to_canvas(image: Image.Image, width: int = 1080, height: int = 1920) -> Image.Image:
    image = image.convert("RGB")

    scale = max(width / image.width, height / image.height)
    new_w = int(image.width * scale)
    new_h = int(image.height * scale)

    resized = image.resize((new_w, new_h), Image.LANCZOS)

    left = max(0, (new_w - width) // 2)
    top = max(0, (new_h - height) // 2)

    return resized.crop((left, top, left + width, top + height))


def draw_reel_cover_text(base: Image.Image, title: str) -> Image.Image:
    canvas = base.convert("RGBA")
    overlay = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    width, height = canvas.size

    title = title.upper()
    font = get_font(FONT_BOLD, 64)

    max_text_width = int(width * 0.78)
    wrapped_lines = wrap_text_lines(draw, title, font, max_text_width)
    wrapped_lines = wrapped_lines[:4]
    line_spacing = 10
    line_heights = []

    total_text_height = 0

    for line in wrapped_lines:
        bbox = draw.textbbox((0, 0), line, font=font)
        line_h = bbox[3] - bbox[1]
        line_heights.append(line_h)
        total_text_height += line_h + line_spacing

    total_text_height = max(0, total_text_height - line_spacing)

    padding_x = 32
    padding_y = 24
    text_left_padding = 48

    box_y = int(height * 0.66)
    box_h = total_text_height + padding_y * 2

    draw.rectangle(
        [0, box_y, width, box_y + box_h],
        fill=(0, 0, 0, 76),
    )

    cursor_y = box_y + padding_y

    for idx, line in enumerate(wrapped_lines):
        draw.text(
            (text_left_padding, cursor_y),
            line,
            font=font,
            fill=(255, 255, 255, 255),
        )
        cursor_y += line_heights[idx] + line_spacing

    result = Image.alpha_composite(canvas, overlay).convert("RGB")
    return result
def create_reel_cover_from_keyframe(
    output_links: str,
    title: str,
    output_filename: str = "reel_cover_v1.png",
    fields: Dict[str, Any] = None,
) -> str:
    fields = fields or {}

    keyframes = extract_reel_keyframe_urls(output_links)

    if not keyframes:
        raise RuntimeError("No keyframe URL found for reel cover")

    cover_frame_index_text = safe_get(fields, "Cover Frame Index", "").strip()

    cover_frame_index = None

    if cover_frame_index_text:
        match = re.search(r"\d+", cover_frame_index_text)
        if match:
            cover_frame_index = int(match.group(0))

    # If Cover Frame Index is empty, use first selected frame.
    if cover_frame_index is None:
        selected_frame_order_text = safe_get(fields, "Selected Frame Order", "").strip()
        selected_numbers = re.findall(r"\d+", selected_frame_order_text)

        if selected_numbers:
            cover_frame_index = int(selected_numbers[0])

    selected_keyframe = None

    if cover_frame_index is not None:
        for item in keyframes:
            item_index = str(item.get("index", ""))

            if item_index.isdigit() and int(item_index) == cover_frame_index:
                selected_keyframe = item
                break

    if selected_keyframe is None:
        selected_keyframe = keyframes[0]

    keyframe_url = selected_keyframe["url"]

    print("Reel cover selected keyframe:", selected_keyframe)

    response = requests.get(keyframe_url, timeout=120)

    if response.status_code != 200:
        raise RuntimeError(f"Could not download keyframe for reel cover: {keyframe_url}")

    cover_title = safe_get(fields, "Reel Cover Title", "").strip()

    if not cover_title:
        cover_title = title

    image = Image.open(BytesIO(response.content)).convert("RGB")
    image = fit_cover_image_to_canvas(image, width=1080, height=1920)
    image = draw_reel_cover_text(image, cover_title)

    output_dir = Path("outputs")
    output_dir.mkdir(exist_ok=True)

    output_path = output_dir / output_filename
    image.save(output_path, format="PNG", quality=95)

    print("Reel cover created:", output_path)

    return str(output_path)
def generate_final_reel_caption(record: Dict[str, Any]) -> Dict[str, Any]:
    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)

    fields = record.get("fields", {})

    source_title = safe_get(fields, "Source Post Title")
    reel_hook = safe_get(fields, "Reel Hook")
    reel_script = safe_get(fields, "Reel Script")
    visual_concept = safe_get(fields, "Visual Concept")

    overlay_texts = collect_overlay_texts(fields)
    overlay_lines = "\n".join(
        f"{idx}. {text}" for idx, text in enumerate(overlay_texts, start=1)
    )

    system_prompt = f"""
Ты — fashion editor и автор Instagram caption для {BRAND_NAME}.

Стиль:
- умно
- сухо
- точно
- без глянцевой восторженности
- без emoji
- без продажного тона
- без "вдохновляемся"
- без "must-have"
- без дешёвых hashtags

Формат:
короткий Instagram caption для fashion-media reel.
"""

    user_prompt = f"""
Сделай caption к Instagram Reel.

Контекст:
Source title: {source_title}

Reel hook:
{reel_hook}

Visual concept:
{visual_concept}

Reel script:
{reel_script}

On-screen text:
{overlay_lines}


Верни строго валидный JSON без markdown.

Схема:
{{
  "final_reel_caption": "готовый caption на русском"
}}

Требования к caption:
- 5–9 коротких строк
- без emoji
- без hashtags
- без прямой продажи
- звучит как короткая fashion-media колонка
- тема должна строго соответствовать Source title, Reel hook, Visual concept и Reel script
- не использовать старые темы из предыдущих рилов
- не добавлять luxury / дистанцию / желание / недоступность, если этого нет в текущем контексте
- финальная строка должна быть сильной, но не пафосной
"""

    message = client.messages.create(
        model=ANTHROPIC_MODEL,
        max_tokens=1200,
        system=system_prompt,
        messages=[{"role": "user", "content": user_prompt}],
    )

    response_text = message.content[0].text

    print("Claude final reel caption raw response:")
    print(response_text)

    data = extract_json(response_text)

    if "final_reel_caption" not in data:
        raise ValueError("Claude response missing final_reel_caption")

    data["final_reel_caption"] = str(data["final_reel_caption"]).strip()

    return data


def process_reel_caption_record(record: Dict[str, Any]) -> None:
    record_id = record["id"]
    fields = record.get("fields", {})

    existing_links = safe_get(fields, "Output Links", "")
    existing_notes = safe_get(fields, "Render Notes", "")

    print("Final Reel Caption Mode detected.")
    print("Record ID:", record_id)
    print("Job Title:", safe_get(fields, "Job Title"))

    try:
        update_airtable_record(
            record_id,
            {
                "Visual Status": STATUS_RENDERING,
                "Render Notes": append_note(
                    existing_notes,
                    f"Final Reel Caption Mode started at {now_iso()}",
                ),
            },
        )

        caption_data = generate_final_reel_caption(record)
        final_caption = caption_data["final_reel_caption"]

        output_lines = []

        if existing_links.strip():
            output_lines.append(existing_links.strip())
            output_lines.append("")
            output_lines.append("---")
            output_lines.append("")

        output_lines.append("Final reel caption generated:")
        output_lines.append("Stored in Airtable field: Final Reel Caption")
        output_lines.append("")
        output_lines.append(build_ready_for_buffer_summary())
        output_lines.append("")
        output_lines.append(f"Generated at: {now_iso()}")

        update_airtable_record(
            record_id,
            {
                "Final Reel Caption": final_caption,
                "Visual Status": STATUS_READY_FOR_BUFFER,
                "Output Links": "\n".join(output_lines).strip(),
                "Render Notes": append_note(
                    existing_notes,
                    f"""
Final Reel Caption Mode completed.

Final Reel Caption generated.
Reel package is ready for Buffer / manual posting.

Status moved to Ready for Buffer.

Generated at:
{now_iso()}
""",
                ),
            },
        )

        print("Done. Final reel caption generated and moved to Ready for Buffer.")
        print("Final caption:")
        print(final_caption)

    except Exception as exc:
        print("Final Reel Caption Mode failed:", repr(exc))

        update_airtable_record(
            record_id,
            {
                "Visual Status": STATUS_ERROR,
                "Render Notes": append_note(
                    existing_notes,
                    f"""
Final Reel Caption Mode failed.

Error:
{repr(exc)}

Failed at:
{now_iso()}
""",
                ),
            },
        )

        raise
def build_ready_for_buffer_summary() -> str:
    lines = []

    lines.append("READY FOR BUFFER PACKAGE")
    lines.append("")
    lines.append("Files in GitHub Actions artifact:")
    lines.append("- final_reel_sound_v1.mp4")
    lines.append("- reel_cover_v1.png")
    lines.append("")
    lines.append("Artifact name:")
    lines.append("visual-production-outputs")
    lines.append("")

    if GITHUB_RUN_URL:
        lines.append("GitHub run:")
        lines.append(GITHUB_RUN_URL)
        lines.append("")

    if GITHUB_RUN_ID:
        lines.append(f"GitHub run id: {GITHUB_RUN_ID}")
        lines.append("")

    lines.append("Manual publishing checklist:")
    lines.append("1. Open the GitHub run.")
    lines.append("2. Download artifact: visual-production-outputs.")
    lines.append("3. Upload final_reel_sound_v1.mp4 to Buffer / Instagram.")
    lines.append("4. Use reel_cover_v1.png as cover.")
    lines.append("5. Copy Final Reel Caption.")
    lines.append("6. After scheduling, set Visual Status = Sent to Buffer.")

    return "\n".join(lines)
def add_ambient_sound_to_reel(
    input_video_path: str,
    output_filename: str = "final_reel_sound_v1.mp4",
) -> str:
    output_dir = Path("outputs")
    output_dir.mkdir(exist_ok=True)

    output_path = output_dir / output_filename

    video_duration = get_video_duration_seconds(input_video_path)

    if video_duration <= 0:
        video_duration = 60.0

    # Make audio slightly longer than video so ffmpeg never cuts the video.
    audio_duration = video_duration + 1.0

    command = [
        "ffmpeg",
        "-y",
        "-i",
        str(input_video_path),

        "-f",
        "lavfi",
        "-i",
        f"anoisesrc=color=brown:amplitude=0.28:duration={audio_duration:.2f}",

        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=82:sample_rate=48000:duration={audio_duration:.2f}",

        "-filter_complex",
        (
            "[1:a]lowpass=f=1400,highpass=f=55,volume=0.75[a1];"
            "[2:a]volume=0.07[a2];"
            "[a1][a2]amix=inputs=2:duration=longest,"
            "afade=t=in:st=0:d=1.0,"
            "alimiter=limit=0.85[aout]"
        ),

        "-map",
        "0:v:0",
        "-map",
        "[aout]",

        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-b:a",
        "192k",

        "-t",
        f"{video_duration:.2f}",

        str(output_path),
    ]

    print("Running ffmpeg ambient sound:")
    print(" ".join(command))
    print("Input video duration:", video_duration)
    print("Generated audio duration:", audio_duration)

    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
    )

    print("ffmpeg stdout:")
    print(result.stdout)
    print("ffmpeg stderr:")
    print(result.stderr)

    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg ambient sound failed with code {result.returncode}")

    print("Final reel with ambient sound created:", output_path)

    return str(output_path)


def process_reel_sound_record(record: Dict[str, Any]) -> None:
    record_id = record["id"]
    fields = record.get("fields", {})

    existing_links = safe_get(fields, "Output Links", "")
    existing_notes = safe_get(fields, "Render Notes", "")

    print("Reel Ambient Sound Mode detected.")
    print("Record ID:", record_id)
    print("Job Title:", safe_get(fields, "Job Title"))

    try:
        update_airtable_record(
            record_id,
            {
                "Visual Status": STATUS_RENDERING,
                "Render Notes": append_note(
                    existing_notes,
                    f"Reel Ambient Sound Mode started at {now_iso()}",
                ),
            },
        )

        # Recreate final reel with text in the current runner
        clips = extract_reel_motion_clip_urls(existing_links)

        local_clip_paths = []

        for item in clips:
            index = int(item["index"])
            name = item["name"]
            url = item["url"]

            local_path = download_motion_clip(
                video_url=url,
                filename=f"sound_source_motion_clip_{index:02d}_{name}.mp4",
            )

            local_clip_paths.append(local_path)

        final_reel_path = assemble_reel_with_ffmpeg(
            clip_paths=local_clip_paths,
            output_filename="final_reel_v1_for_sound.mp4",
        )

        overlay_texts = parse_on_screen_texts(fields)

        final_text_reel_path = add_on_screen_text_to_reel(
            input_video_path=final_reel_path,
            overlay_texts=overlay_texts,
            output_filename="final_reel_text_v1_for_sound.mp4",
        )

        final_sound_reel_path = add_ambient_sound_to_reel(
            input_video_path=final_text_reel_path,
            output_filename="final_reel_sound_v1.mp4",
        )

        reel_cover_title = get_reel_cover_title(fields, overlay_texts)

        reel_cover_path = create_reel_cover_from_keyframe(
            output_links=existing_links,
            title=(
                safe_get(fields, "Reel Cover Title")
                or safe_get(fields, "Source Post Title")
                or safe_get(fields, "Job Title")
                or "SV FASHION MEDIA"
        ),
            fields=fields,
        )

        output_lines = []

        if existing_links.strip():
            output_lines.append(existing_links.strip())
            output_lines.append("")
            output_lines.append("---")
            output_lines.append("")

        output_lines.append("Final reel with sound generated:")
        output_lines.append(f"Local file: {final_sound_reel_path}")
        output_lines.append("")
        output_lines.append("Reel cover generated:")
        output_lines.append(f"Local file: {reel_cover_path}")
        output_lines.append("")
        output_lines.append("Sound style:")
        output_lines.append("Subtle ambient room tone + low drone. No voice. No beat.")
        output_lines.append("")
        output_lines.append("Artifact: visual-production-outputs")
        output_lines.append(f"Generated at: {now_iso()}")

        update_airtable_record(
            record_id,
            {
                "Visual Status": STATUS_NEEDS_REVIEW,
                "Output Links": "\n".join(output_lines).strip(),
                "Render Notes": append_note(
                    existing_notes,
                    f"""
Reel Ambient Sound Mode completed.

Created final_reel_sound_v1.mp4.
Added subtle ambient sound.
No voiceover.
No music track.
Status moved to Needs Visual Review.

Generated at:
{now_iso()}
""",
                ),
            },
        )

        print("Done. Final reel with ambient sound generated and moved to Needs Visual Review.")

    except Exception as exc:
        print("Reel Ambient Sound Mode failed:", repr(exc))

        update_airtable_record(
            record_id,
            {
                "Visual Status": STATUS_ERROR,
                "Render Notes": append_note(
                    existing_notes,
                    f"""
Reel Ambient Sound Mode failed.

Error:
{repr(exc)}

Failed at:
{now_iso()}
""",
                ),
            },
        )

        raise 
def pick_post_caption(fields: Dict[str, Any]) -> str:
    """Best available caption for the Buffer post."""
    for key in ("Final Reel Caption", "Source Final Caption", "Final Caption"):
        value = safe_get(fields, key, "")
        if value and value.strip():
            return value.strip()
    return safe_get(fields, "Job Title", "") or ""


def publish_draft_to_buffer(
    record_id: str,
    is_reel: bool,
    caption: str,
    video_local_path: str = "",
    image_local_paths: Any = None,
    job_folder: str = "",
):
    """
    Upload the final media to R2 (permanent public URL) and create an
    Instagram DRAFT in Buffer. Returns (ok: bool, info: str). Never raises,
    so a Buffer/R2 problem can never break the production pipeline.
    """
    folder = job_folder or record_id
    try:
        if not buffer_is_configured():
            return False, "Buffer not configured (no BUFFER_ACCESS_TOKEN)."

        if is_reel:
            video_url = mirror_to_r2(
                video_local_path,
                f"bot-output/{folder}/final/final_reel.mp4",
                "",
            )
            if not video_url:
                return False, "R2 upload failed for reel video (no public URL)."
            return create_instagram_draft(caption=caption, video_url=video_url)

        image_urls = []
        for index, local_path in enumerate(image_local_paths or [], start=1):
            url = mirror_to_r2(
                local_path,
                f"bot-output/{folder}/final/slide_{index:02d}.png",
                "",
            )
            if url:
                image_urls.append(url)
        if not image_urls:
            return False, "R2 upload failed for carousel slides (no public URLs)."
        return create_instagram_draft(caption=caption, image_urls=image_urls)
    except Exception as exc:
        return False, f"Buffer publish exception: {exc!r}"


def strip_trailing_hashtags(text: str) -> str:
    """Drop the trailing hashtag block (and blank lines) from post text."""
    lines = str(text or "").rstrip().split("\n")
    while lines:
        stripped = lines[-1].strip()
        if stripped == "" or stripped.startswith("#"):
            lines.pop()
        else:
            break
    return "\n".join(lines).strip()


def split_text_into_slides(full_text: str, min_slides: int = 3, max_slides: int = 7) -> List[str]:
    """
    Split the FULL post text into 3–7 slide blocks (the whole text, in parts —
    NOT short key phrases). Uses the author's paragraphs as natural break
    points; merges adjacent paragraphs by length when there are too many.
    """
    text = strip_trailing_hashtags(full_text)
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]

    if not paragraphs:
        return [text.strip()] if text.strip() else []

    # Too few paragraphs but long text: split the longest ones by sentences.
    while len(paragraphs) < min_slides and any(len(p) > 200 for p in paragraphs):
        longest_i = max(range(len(paragraphs)), key=lambda i: len(paragraphs[i]))
        sentences = re.split(r"(?<=[.!?])\s+", paragraphs[longest_i])
        if len(sentences) < 2:
            break
        mid = len(sentences) // 2
        paragraphs[longest_i:longest_i + 1] = [
            " ".join(sentences[:mid]).strip(),
            " ".join(sentences[mid:]).strip(),
        ]

    if len(paragraphs) <= max_slides:
        return paragraphs

    # Too many: greedily merge adjacent paragraphs into <= max_slides balanced groups.
    target = sum(len(p) for p in paragraphs) / max_slides
    groups, current, current_len = [], [], 0
    for paragraph in paragraphs:
        if current and current_len + len(paragraph) > target and len(groups) < max_slides - 1:
            groups.append("\n\n".join(current))
            current, current_len = [], 0
        current.append(paragraph)
        current_len += len(paragraph)
    if current:
        groups.append("\n\n".join(current))
    return groups


def load_post_font(bold: bool, size: int) -> ImageFont.FreeTypeFont:
    """Load the Post font (Montserrat) with graceful fallback to DejaVu."""
    path = POST_FONT_BOLD if bold else POST_FONT_REGULAR
    for candidate in (
        path,
        globals().get("FONT_BOLD" if bold else "FONT_REGULAR", ""),
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold
        else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ):
        if not candidate:
            continue
        try:
            return ImageFont.truetype(candidate, size=size)
        except Exception:
            continue
    return ImageFont.load_default()


# Post slide layout (pixels on a 1080x1350 canvas).
POST_MARGIN_LEFT = 128    # left margin (wider)
POST_MARGIN_RIGHT = 96    # right margin
POST_MARGIN_TOP = 130
POST_MARGIN_BOTTOM = 150


def _wrap_body_to_lines(draw, text, font, max_width):
    """Wrap body text into display lines, inserting a blank line ("") between
    paragraphs so paragraph breaks survive inside a slide."""
    lines = []
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    for i, paragraph in enumerate(paragraphs):
        if i > 0:
            lines.append("")
        lines.extend(wrap_text_lines(draw, paragraph, font, max_width))
    return lines


def render_all_post_slides(slide_dir, title: str, body: str):
    """
    Balanced Post layout:
    - ONE font size for all slides (consistent look);
    - body split into 3–7 chunks with ~equal line counts (only the LAST slide
      may have fewer lines); paragraph breaks kept inside a slide;
    - text vertically centred; brand top-left; slide counter bottom-left;
    - slide 1 additionally shows the title in UPPERCASE.
    Returns the list of saved slide file paths.
    """
    measure = ImageDraw.Draw(Image.new("RGB", (CANVAS_W, CANVAS_H)))
    left = POST_MARGIN_LEFT
    max_width = CANVAS_W - POST_MARGIN_LEFT - POST_MARGIN_RIGHT

    region_top = 200               # below the brand header
    region_bottom = CANVAS_H - 118  # above the counter
    region_h = region_bottom - region_top

    chosen = None
    for size in (47, 43, 39, 35, 31, 28):
        body_font = load_post_font(bold=False, size=size)
        line_h = int(size * 1.42)
        # Title size kept constant vs the previous look (offset +15 cancels the
        # +1 body bump); title line spacing slightly increased.
        title_font = load_post_font(bold=True, size=size + 15)
        title_line_h = int((size + 15) * 1.22)
        title_lines = (
            wrap_text_lines(measure, title.strip().upper(), title_font, max_width)
            if title.strip() else []
        )
        title_block_h = (len(title_lines) * title_line_h + title_line_h) if title_lines else 0

        body_lines = _wrap_body_to_lines(measure, body, body_font, max_width)
        total = max(1, len(body_lines))

        max_lines_other = max(1, region_h // line_h)
        max_lines_first = max(1, (region_h - title_block_h) // line_h)

        for n_slides in range(3, 8):
            lines_per_slide = (total + n_slides - 1) // n_slides
            if lines_per_slide <= max_lines_other and lines_per_slide <= max_lines_first:
                chosen = (body_font, line_h, title_font, title_lines, title_line_h,
                          title_block_h, body_lines, n_slides)
                break
        if chosen:
            break

    if chosen is None:
        chosen = (body_font, line_h, title_font, title_lines, title_line_h,
                  title_block_h, body_lines, 7)

    body_font, line_h, title_font, title_lines, title_line_h, title_block_h, body_lines, n_slides = chosen
    lines_per_slide = (max(1, len(body_lines)) + n_slides - 1) // n_slides

    brand = globals().get("BRAND_NAME", "SV FASHION MEDIA")
    brand_font = load_post_font(bold=True, size=26)
    counter_font = load_post_font(bold=False, size=24)
    counter_color = tuple(min(255, c + 110) for c in POST_BG_COLOR)

    slide_paths = []
    for i in range(n_slides):
        chunk = body_lines[i * lines_per_slide:(i + 1) * lines_per_slide]
        while chunk and chunk[0] == "":
            chunk.pop(0)
        while chunk and chunk[-1] == "":
            chunk.pop()
        is_first = (i == 0)

        canvas = Image.new("RGB", (CANVAS_W, CANVAS_H), POST_BG_COLOR)
        draw = ImageDraw.Draw(canvas)

        # Brand header, top-left (like carousels/reels).
        draw.text((left, 74), brand, font=brand_font, fill=POST_TEXT_COLOR)
        draw.line([(left, 122), (left + 120, 122)], fill=POST_TEXT_COLOR, width=2)

        block_h = len(chunk) * line_h + (title_block_h if is_first else 0)
        y = region_top + max(0, (region_h - block_h) // 2)

        if is_first and title_lines:
            for tline in title_lines:
                draw.text((left, y), tline, font=title_font, fill=POST_TEXT_COLOR)
                y += title_line_h
            y += title_line_h  # blank row between title and text

        for line in chunk:
            if line:
                draw.text((left, y), line, font=body_font, fill=POST_TEXT_COLOR)
            y += line_h

        # Slide counter, bottom-left.
        draw.text((left, CANVAS_H - 74), f"{i + 1:02d}/{n_slides:02d}",
                  font=counter_font, fill=counter_color)

        out_path = slide_dir / f"post_slide_{i + 1:02d}.png"
        canvas.save(str(out_path), format="PNG")
        slide_paths.append(str(out_path))
        print(f"Rendered post slide {i + 1}/{n_slides}")

    return slide_paths


def post_format_of(fields: Dict[str, Any]) -> str:
    return (
        safe_get(fields, "Format") or safe_get(fields, "Chosen Format")
    ).strip().lower()


def split_post_title_body(fields: Dict[str, Any], caption: str):
    """
    Разложить текст поста на заголовок обложки и тело.

    Общий код для превью обложки и для сборки карусели: иначе в Телеграме
    можно было бы увидеть одну обложку, а в Buffer получить другую.
    """
    body_text = strip_trailing_hashtags(caption)
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", body_text) if p.strip()]
    if len(paragraphs) >= 2:
        return paragraphs[0], "\n\n".join(paragraphs[1:]), body_text
    title = safe_get(fields, "Job Title", "") or (paragraphs[0] if paragraphs else "")
    return title, body_text, body_text


def format_photo_candidates(photos: List[Dict[str, str]]) -> str:
    """Список найденных фото для Airtable: «номер. ссылка | источник»."""
    lines = []
    for n, photo in enumerate(photos, start=1):
        credit = (photo.get("credit") or "").strip()
        lines.append(f"{n}. {photo['url']}" + (f" | {credit}" if credit else ""))
    return "\n".join(lines)


def parse_photo_candidates(raw: str) -> List[Dict[str, str]]:
    """Разобрать поле Photo Candidates обратно в список {"url", "credit"}."""
    candidates = []
    for line in (raw or "").splitlines():
        match = re.match(r"^\s*\d+\.\s*(\S+)\s*(?:\|\s*(.*))?$", line)
        if not match:
            continue
        url = match.group(1).strip()
        if url.startswith("http"):
            candidates.append({"url": url, "credit": (match.group(2) or "").strip()})
    return candidates


def fetch_post_photos(
    fields: Dict[str, Any], out_dir: Path
) -> List[Dict[str, str]]:
    """
    Собрать фото для карусели из того, что уже выбрано в Airtable.

    Обложка — из 'Cover Photo URL' (владелец мог заменить её в Телеграме),
    остальные — из 'Photo Candidates' в их порядке. Файлы на хостинге уже
    обрезаны и подписаны, поэтому подпись второй раз не ставим.
    """
    candidates = parse_photo_candidates(safe_get(fields, "Photo Candidates", ""))
    cover_url = safe_get(fields, "Cover Photo URL", "").strip()

    ordered = []
    if cover_url:
        cover_credit = next(
            (c["credit"] for c in candidates if c["url"] == cover_url), ""
        )
        ordered.append({"url": cover_url, "credit": cover_credit})
    ordered += [c for c in candidates if c["url"] != cover_url]

    photos = []
    for n, item in enumerate(ordered[:3], start=1):
        path = prepare_photo_from_url(
            item["url"], out_dir / f"photo_{n:02d}.jpg", credit=item["credit"]
        )
        if path:
            photos.append({"path": path, "credit": item["credit"], "origin": "выбрано"})
        else:
            print("Фото не удалось забрать с хостинга:", item["url"][:100])
            # Обложку заменить нечем — дальше без фото, чем с чужой обложкой.
            if n == 1:
                return []
    return photos


def process_post_cover_preview(record: Dict[str, Any]) -> None:
    """
    Собрать обложку поста и показать её ДО полной сборки карусели.

    Статус остаётся 'Brief Ready': карточку с картинкой присылает
    телеграм-мост, решение по-прежнему принимает человек. Ссылка на обложку
    дублируется в 'Output Links' — по нему мост понимает, что карточку надо
    прислать заново, когда обложка сменилась.
    """
    record_id = record["id"]
    fields = record.get("fields", {})
    existing_notes = safe_get(fields, "Render Notes", "")

    caption = pick_post_caption(fields)
    title, body, body_text = split_post_title_body(fields, caption)

    work_dir = OUTPUT_DIR / record_id / "cover"
    ensure_dir(work_dir)

    candidates = parse_photo_candidates(safe_get(fields, "Photo Candidates", ""))
    chosen_cover = safe_get(fields, "Cover Photo URL", "").strip()

    if candidates or chosen_cover:
        # Фото уже искали — владелец просто сменил обложку. Второй раз
        # не ищем: это и деньги, и другой набор картинок.
        print("Фото уже найдены ранее, беру выбранное:", chosen_cover[:100] or "первое")
        photos = fetch_post_photos(fields, work_dir / "photos")
    else:
        print("Ищу фото по теме для обложки.")
        found = []
        try:
            found = find_photos(
                title=safe_get(fields, "Job Title", "") or title,
                text=body_text,
                source_url=safe_get(fields, "Source URL", ""),
                want=3,
                out_dir=work_dir / "photos",
                model=ANTHROPIC_MODEL,
            )
        except Exception as photo_error:
            print("Фоторедактор не справился:", repr(photo_error))

        photos = []
        for n, photo in enumerate(found, start=1):
            url = upload_to_r2_public(
                photo["path"],
                f"{build_job_r2_folder(record)}/photo_{n:02d}_{int(time.time())}.jpg",
            )
            if not url:
                print(f"Фото {n} не загрузилось на хостинг, пропускаю.")
                continue
            photos.append({**photo, "url": url})

        candidates = [
            {"url": p["url"], "credit": p.get("credit", "")} for p in photos
        ]
        chosen_cover = candidates[0]["url"] if candidates else ""

    palette = pick_palette(safe_get(fields, "Post Color", ""), seed=record_id)
    cover_path = render_post_cover(
        work_dir, title, body, photos=photos, palette=palette, brand=BRAND_NAME,
    )

    preview_url = upload_to_r2_public(
        cover_path,
        f"{build_job_r2_folder(record)}/cover_preview_{int(time.time())}.png",
    )
    if not preview_url:
        # Без ссылки картинку в Телеграм не отправить. Бросаем — вызывающий
        # уводит запись с актуального статуса, иначе она встанет в голову
        # очереди и будет выбираться каждый прогон, блокируя остальное.
        raise RuntimeError("обложка не выложилась на хостинг")

    photo_note = (
        f"Обложка: {photos[0].get('credit') or 'без подписи'}"
        if photos
        else "Фото по теме не нашлись — обложка текстовая."
    )
    update_airtable_record(record_id, {
        "Cover Preview URL": preview_url,
        "Cover Photo URL": chosen_cover,
        "Photo Candidates": format_photo_candidates(candidates),
        "Output Links": append_note(
            safe_get(fields, "Output Links", ""),
            f"Cover preview: {preview_url}",
        ),
        "Render Notes": append_note(
            existing_notes,
            f"""
Обложка собрана для показа в Телеграме в {now_iso()}.
Найдено фото: {len(candidates)}. {photo_note}
Статус остался 'Brief Ready' — жду ответа.
""",
        ),
    })
    print("Cover preview ready:", preview_url)


def process_post_record(record: Dict[str, Any]) -> None:
    """
    Post: render N colour-background slides (no Krea, no video), upload to R2
    and push a carousel DRAFT to Buffer. Caption = full post text.

    Format 'Post' puts real photos found for the topic on the cover and inside;
    format 'Post Text' renders the same slides without any photos.
    """
    record_id = record["id"]
    fields = record.get("fields", {})
    existing_notes = safe_get(fields, "Render Notes", "")

    post_format = post_format_of(fields)
    wants_photos = post_format != POST_FORMAT_TEXT_ONLY

    print(
        "Post Mode detected. Format:", repr(post_format),
        "— фото по теме" if wants_photos else "— только текст, без фото",
    )

    update_airtable_record(record_id, {"Visual Status": STATUS_RENDERING})

    caption = pick_post_caption(fields)

    # Slide 1 title = the post's opening line (hook); the rest is the body text.
    title, body, body_text = split_post_title_body(fields, caption)

    slide_dir = OUTPUT_DIR / record_id / "post"
    ensure_dir(slide_dir)

    # Фото: первое — на обложку, ещё до двух — внутрь.
    #
    # Обычно они уже выбраны на шаге обложки, и владелец видел и утвердил
    # именно их — поэтому берём готовое с хостинга и НЕ ищем заново, иначе
    # в Buffer уехала бы не та обложка, которую он согласовал.
    #
    # Для формата 'Post Text' фото не нужны вовсе — это осознанный выбор при
    # согласовании темы, а не нехватка картинок.
    photos = []
    if wants_photos:
        photos = fetch_post_photos(fields, slide_dir / "photos")
        if photos:
            print(f"Беру {len(photos)} уже выбранных фото.")
        else:
            # Обложку не собирали (старая запись, ручной перевод статуса)
            # или файлы не отдались — ищем на месте, как раньше.
            print("Готовых фото нет, ищу по теме.")
            try:
                photos = find_photos(
                    title=safe_get(fields, "Job Title", "") or title,
                    text=body_text,
                    source_url=safe_get(fields, "Source URL", ""),
                    want=3,
                    out_dir=slide_dir / "photos",
                    model=ANTHROPIC_MODEL,
                )
            except Exception as photo_error:
                print("Photo editor failed, rendering text-only:", repr(photo_error))
                photos = []

    post_color = safe_get(fields, "Post Color", "")
    if wants_photos:
        palette = pick_palette(post_color, seed=record_id)
        slide_paths = render_post_carousel(
            slide_dir,
            title,
            body,
            photos=photos,
            palette=palette,
            brand=BRAND_NAME,
        )
    else:
        # Текстовый формат: заголовок прописными и начало текста на первой
        # карточке. Фон фирменный зелёный; другой — только если выбран явно.
        palette = "green"
        if post_color.strip().lower() not in ("", "авто"):
            palette = pick_palette(post_color, seed=record_id)
        slide_paths = render_classic_text_post(
            slide_dir, title, body, palette=palette, brand=BRAND_NAME,
        )
    if photos:
        photo_note = "Фото: " + ", ".join(
            f"{p['credit']} ({p['origin']})" for p in photos
        )
    elif wants_photos:
        photo_note = "Фото не найдены — карусель только из текста."
    else:
        photo_note = "Формат «Post Text» — карточки только из текста, фото не искали."

    ok, info = publish_draft_to_buffer(
        record_id,
        is_reel=False,
        caption=caption,
        image_local_paths=slide_paths,
        job_folder=build_job_r2_folder(record),
    )
    print("Buffer publish result:", ok, info)

    if ok:
        final_status = "Sent for Buffer"
        buffer_note = f"Buffer draft created automatically. {info}"
    else:
        final_status = STATUS_READY_FOR_BUFFER
        buffer_note = f"Buffer draft NOT created ({info}). Post manually from the output."

    update_airtable_record(
        record_id,
        {
            "Visual Status": final_status,
            "Slide Count": len(slide_paths),
            "Render Notes": append_note(
                existing_notes,
                f"""
Post Mode v2: {len(slide_paths)} slides (palette {palette}). {photo_note}
{buffer_note}
Status moved to {final_status}.
Generated at:
{now_iso()}
""",
            ),
        },
    )

    print("Post finalize complete. Status:", final_status)


def process_reel_after_visual_approval(record: Dict[str, Any]) -> None:
    record_id = record["id"]

    try:
        current_record = fetch_airtable_record(record_id)
        fields = current_record.get("fields", {})
        output_links = safe_get(fields, "Output Links", "")
        existing_notes = safe_get(fields, "Render Notes", "")

        print("Reel Approved Visual pipeline started.")
        print("Has motion clips:", "Reel motion clips generated" in output_links)
        print("Has final reel assembled:", "Final reel assembled" in output_links)
        print("Has final reel with text:", "Final reel with text generated" in output_links)

        if "Reel motion clips generated" not in output_links:
            print("Step 1: generating reel motion clips...")
            process_reel_motion_record(current_record)

            current_record = fetch_airtable_record(record_id)
            fields = current_record.get("fields", {})
            output_links = safe_get(fields, "Output Links", "")

        if "Final reel assembled" not in output_links:
            print("Step 2: assembling final reel...")
            process_reel_assembly_record(current_record)

            current_record = fetch_airtable_record(record_id)
            fields = current_record.get("fields", {})
            output_links = safe_get(fields, "Output Links", "")

        if "Final reel with text generated" not in output_links:
            print("Step 3: generating reel text overlay preview...")
            process_reel_text_overlay_record(current_record)

            current_record = fetch_airtable_record(record_id)
            fields = current_record.get("fields", {})
            output_links = safe_get(fields, "Output Links", "")

        # Finalize: no separate text-review gate, no sound. Take the caption
        # (reviewed earlier at the Brief Ready gate; generated here as a
        # fallback), then push a DRAFT to Buffer. Buffer/R2 failure is
        # non-fatal — we fall back to "Ready for Buffer" for manual posting.
        current_record = fetch_airtable_record(record_id)
        fields = current_record.get("fields", {})

        caption = pick_post_caption(fields)
        if not caption:
            try:
                caption = generate_final_reel_caption(current_record)["final_reel_caption"]
            except Exception as caption_error:
                print("Caption generation failed, using title:", repr(caption_error))
                caption = safe_get(fields, "Job Title", "")

        ok, info = publish_draft_to_buffer(
            record_id,
            is_reel=True,
            caption=caption,
            video_local_path="outputs/final_reel_text_v1.mp4",
            job_folder=build_job_r2_folder(current_record),
        )
        print("Buffer publish result:", ok, info)

        if ok:
            final_status = "Sent for Buffer"
            buffer_note = f"Buffer draft created automatically. {info}"
        else:
            final_status = STATUS_READY_FOR_BUFFER
            buffer_note = f"Buffer draft NOT created ({info}). Post manually from the output."

        update_airtable_record(
            record_id,
            {
                "Visual Status": final_status,
                "Final Reel Caption": caption,
                "Render Notes": append_note(
                    existing_notes,
                    f"""
Auto pipeline after visual approval completed (motion, assembly, on-screen text).
No sound (by design — own rights-cleared audio is added in Instagram).
{buffer_note}

Status moved to {final_status}.
Generated at:
{now_iso()}
""",
                ),
            },
        )

        print("Reel finalize complete. Status:", final_status)

    except Exception as error:
        print("Auto visual approval pipeline failed:", repr(error))

        update_airtable_record(
            record_id,
            {
                "Visual Status": STATUS_ERROR,
                "Render Notes": (
                    f"Auto visual approval pipeline failed.\n\n"
                    f"Error:\n{repr(error)}\n\n"
                    f"Failed at:\n{now_iso()}"
                ),
            },
        )

        raise


def process_reel_after_text_approval(record: Dict[str, Any]) -> None:
    record_id = record["id"]

    try:
        current_record = fetch_airtable_record(record_id)

        process_reel_text_overlay_record(current_record)

        current_record = fetch_airtable_record(record_id)
        process_reel_sound_record(current_record)

        current_record = fetch_airtable_record(record_id)
        process_reel_caption_record(current_record)

        update_airtable_record(
            record_id,
            {
                "Visual Status": STATUS_READY_FOR_BUFFER,
                "Render Notes": (
                    f"Auto pipeline after text approval completed.\n"
                    f"Final text, ambient sound, cover and caption generated.\n"
                    f"Status moved to Ready for Buffer.\n\n"
                    f"Generated at:\n{now_iso()}"
                ),
            },
        )

    except Exception as error:
        print("Auto text approval pipeline failed:", repr(error))
        update_airtable_record(
            record_id,
            {
                "Visual Status": STATUS_ERROR,
                "Render Notes": (
                    f"Auto text approval pipeline failed.\n\n"
                    f"Error:\n{repr(error)}\n\n"
                    f"Failed at:\n{now_iso()}"
                ),
            },
        )
        raise        
def process_record(record: Dict[str, Any]) -> None:
    record_id = record["id"]
    fields = record["fields"]
    job_title = safe_get(fields, "Job Title", "Untitled Visual Job")

    print("=" * 80)
    print(f"Processing record: {record_id}")
    print(f"Job title: {job_title}")

    status_value = safe_get(fields, "Visual Status", "").strip()

    format_value = (
    safe_get(fields, "Format") or safe_get(fields, "Chosen Format")
    ).strip().lower()

    output_links_value = safe_get(fields, "Output Links", "")

    is_reel_job = (
        "reel" in format_value
        or "reel keyframes generated" in output_links_value.lower()
        or "reel motion clips generated" in output_links_value.lower()
        or "final reel assembled" in output_links_value.lower()
        or "final reel with text generated" in output_links_value.lower()
    )

    print("DEBUG ROUTING format_value:", repr(format_value))
    print("DEBUG ROUTING status_value:", repr(status_value))
    print("DEBUG ROUTING is_reel_job:", is_reel_job)
    print("DEBUG ROUTING output_has_keyframes:", "reel keyframes generated" in output_links_value.lower())
    print("DEBUG ROUTING output_has_motion:", "reel motion clips generated" in output_links_value.lower())

       # REEL PIPELINE
    # Пост бывает двух видов, выбор делается при согласовании темы в Телеграме:
    #   'Post'      — карточки с реальными фото по теме;
    #   'Post Text' — карточки только из текста на цветном фоне.
    # Ветка сборки одна, различие — ищем ли иллюстрации.
    is_post_job = format_value in POST_FORMATS

    # POST PIPELINE (text-only slides). Single approval gate: it waits at
    # Brief Ready for the human to review the text, then renders on Approved Visual.
    #
    # 'Approved Text' is accepted as the same green light. A Post has no separate
    # text-review gate, so that status can only arrive by hand — and because the
    # bot fetches a single actionable record per run, a Post sitting on a status
    # with no handler used to block the whole queue indefinitely.
    if is_post_job:
        if (
            status_value == STATUS_BRIEF_READY
            and format_value == POST_FORMAT_WITH_PHOTOS
        ):
            # Обложку собираем ДО полной сборки, чтобы владелец увидел её
            # в Телеграме и успел заменить фото. Статус не меняем: это
            # по-прежнему тот же человеческий гейт.
            print("DEBUG post action: Brief Ready -> собираю обложку для показа")
            try:
                process_post_cover_preview(record)
            except Exception as cover_error:
                # Запись уводим с актуального статуса: бот берёт по одной
                # записи за прогон, и падающая на 'Brief Ready' встала бы
                # в голову очереди навсегда. На 'Needs Visual Review' о ней
                # спросит телеграм-мост, а ответ «да» соберёт пост как
                # раньше — с поиском фото прямо на сборке.
                print("Cover preview failed:", repr(cover_error))
                update_airtable_record(
                    record["id"],
                    {
                        "Visual Status": STATUS_NEEDS_REVIEW,
                        "Render Notes": append_note(
                            safe_get(fields, "Render Notes", ""),
                            f"Обложку собрать не удалось в {now_iso()}:\n"
                            f"{repr(cover_error)}\n"
                            f"Перевёл на '{STATUS_NEEDS_REVIEW}', чтобы не держать "
                            f"очередь. Ответ «да» соберёт пост обычным путём.",
                        ),
                    },
                )
        elif status_value in (STATUS_APPROVED, STATUS_APPROVED_TEXT):
            print(f"DEBUG post action: {status_value} -> render text slides")
            try:
                process_post_record(record)
            except Exception as post_error:
                print("Post pipeline failed:", repr(post_error))
                update_airtable_record(
                    record["id"],
                    {
                        "Visual Status": STATUS_ERROR,
                        "Render Notes": f"Post pipeline failed at {now_iso()}:\n{repr(post_error)}",
                    },
                )
        else:
            # Any other status on a Post has no handler here. Leaving it alone
            # would park it at the head of the queue forever, so send it back to
            # the human gate instead — the Telegram bridge asks about
            # 'Needs Visual Review', and answering "да" moves it to
            # 'Approved Visual' and renders it.
            print(
                f"Post record on a status the post pipeline cannot act on "
                f"({status_value}). Parking it at {STATUS_NEEDS_REVIEW} so it "
                f"does not block the queue."
            )
            update_airtable_record(
                record["id"],
                {
                    "Visual Status": STATUS_NEEDS_REVIEW,
                    "Render Notes": append_note(
                        safe_get(fields, "Render Notes", ""),
                        f"""
Status '{status_value}' is not part of the Post pipeline (a Post is approved
once, at Brief Ready, and renders on '{STATUS_APPROVED}').
Moved to '{STATUS_NEEDS_REVIEW}' at {now_iso()} so the queue keeps moving.
""",
                    ),
                },
            )
        return

    if is_reel_job:
        print("DEBUG entering reel pipeline")

        if status_value == STATUS_PROMPTS_APPROVED:
            print("DEBUG reel action: Prompts Approved -> keyframes")
            process_reel_keyframes_record(record)
            return

        if status_value == STATUS_BRIEF_READY:
            print("DEBUG reel action: Brief Ready -> waiting for prompt review")
            print(
                "Keyframe prompts are ready. Review/edit 'Reel Keyframe Prompts' and "
                "'Keyframe Count', then set status to 'Prompts Approved' to generate keyframes."
            )
            return

        if status_value == STATUS_QUEUED:
            print("DEBUG reel action: Queued -> brief")
            process_reel_brief_record(record)
            return

        if status_value == STATUS_APPROVED:
            print("DEBUG reel action: Approved Visual -> assembly/text overlay")
            process_reel_after_visual_approval(record)
            return

        if status_value == STATUS_APPROVED_TEXT:
            print("DEBUG reel action: Approved Text -> ready for buffer")
            process_reel_after_text_approval(record)
            return

        print(f"Reel record skipped. Status: {status_value}")
        return
    # CAROUSEL FINAL APPROVAL
    if status_value == STATUS_APPROVED_TEXT:
        existing_render_notes = safe_get(fields, "Render Notes", "")

        ready_note = (
            f"Carousel text approved.\n"
            f"Status moved to Ready for Buffer.\n"
            f"Approved at: {now_iso()}"
        )

        if existing_render_notes.strip():
            render_notes = existing_render_notes.strip() + "\n\n---\n\n" + ready_note
        else:
            render_notes = ready_note

        update_airtable_record(
            record_id,
            {
                "Visual Status": STATUS_READY_FOR_BUFFER,
                "Render Notes": render_notes,
            },
        )

        print("Carousel text approved. Moved to Ready for Buffer.")
        return

    # CAROUSEL TEXT OVERLAY AFTER VISUAL APPROVAL
    if status_value == STATUS_APPROVED:
        output_links_existing = safe_get(fields, "Output Links", "")
        raw_items = extract_krea_raw_items_from_output_links(output_links_existing)

        if not raw_items:
            print("Carousel Approved Visual, but no Krea raw image links found. Generating raw images first.")
            status_value = STATUS_BRIEF_READY
        else:
            try:
                update_airtable_record(
                    record_id,
                    {
                        "Visual Status": STATUS_RENDERING,
                    },
                )

                slide_count = len(raw_items)

                slide_texts = parse_slide_copy_for_generation(
                    slide_copy=safe_get(fields, "Slide Copy"),
                    slide_count=slide_count,
                    carousel_cover=safe_get(fields, "Carousel Cover"),
                    fallback_title=safe_get(fields, "Source Post Title") or safe_get(fields, "Job Title"),
                )
                print("Parsed carousel slide texts:")
                for debug_idx, debug_text in enumerate(slide_texts, start=1):
                    print(f"Slide {debug_idx} overlay text:", debug_text[:500])
                
                raw_dir = OUTPUT_DIR / record_id / "raw"
                assembled_dir = OUTPUT_DIR / record_id / "assembled"
                ensure_dir(raw_dir)
                ensure_dir(assembled_dir)

                assembled_paths: List[str] = []

                for idx, item in enumerate(raw_items):
                    slide_num = idx + 1
                    raw_url = item["url"]

                    print(f"Assembling overlay slide {slide_num}/{slide_count}")
                    print("Raw image URL:", raw_url)

                    raw_path = raw_dir / f"slide_{slide_num:02d}_raw.png"
                    output_path = assembled_dir / f"assembled_slide_{slide_num:02d}.png"

                    download_image(raw_url, raw_path)

                    source = Image.open(raw_path)
                    # Carousel is 4:5 (1080x1350). Without explicit size this
                    # defaults to 9:16 and distorts the slide.
                    source = fit_cover_image_to_canvas(source, width=CANVAS_W, height=CANVAS_H)

                    result = add_text_overlay(
                        source,
                        slide_texts[idx],
                        slide_num,
                        slide_count,
                        is_cover=(slide_num == 1),
                    )

                    result.save(output_path, format="PNG", quality=95)

                    assembled_paths.append(str(output_path))

                output_links = build_output_links_text(raw_items, assembled_paths)

                existing_render_notes = safe_get(fields, "Render Notes", "")

                production_note = (
                    f"Carousel overlay text assembled.\n"
                    f"Generated at: {now_iso()}"
                )

                if existing_render_notes.strip():
                    render_notes = existing_render_notes.strip() + "\n\n---\n\n" + production_note
                else:
                    render_notes = production_note

                # Finalize carousel: upload assembled slides to R2 and push a
                # DRAFT to Buffer (no separate text-review gate). Non-fatal on
                # failure — fall back to "Ready for Buffer" for manual posting.
                caption = pick_post_caption(fields)
                ok, info = publish_draft_to_buffer(
                    record_id,
                    is_reel=False,
                    caption=caption,
                    image_local_paths=assembled_paths,
                    job_folder=build_job_r2_folder(record),
                )
                print("Buffer publish result:", ok, info)

                if ok:
                    final_status = "Sent for Buffer"
                    buffer_note = f"Buffer draft created automatically. {info}"
                else:
                    final_status = STATUS_READY_FOR_BUFFER
                    buffer_note = f"Buffer draft NOT created ({info}). Post manually from the output."

                update_airtable_record(
                    record_id,
                    {
                        "Visual Status": final_status,
                        "Output Links": output_links,
                        "Render Notes": render_notes + "\n\n" + buffer_note,
                    },
                )

                print("Carousel finalize complete. Status:", final_status)
                return

            except Exception as error:
                print("ERROR while assembling carousel overlays:", error)

                update_airtable_record(
                    record_id,
                    {
                        "Visual Status": STATUS_ERROR,
                        "Render Notes": f"Error at {now_iso()}:\n{str(error)}",
                    },
                )

                raise

    # CAROUSEL: RE-RENDER ONLY THE SLIDES THE OWNER REJECTED
    #
    # The review gate in Telegram is all-or-nothing by default. When the owner
    # answers with slide numbers instead of "да", the bridge parks them here so
    # the good slides survive: their Krea images stay exactly as approved and
    # only the listed ones are generated again.
    if status_value == STATUS_REDO_SLIDES:
        existing_items = extract_krea_raw_items_from_output_links(output_links_value)
        slide_count = len(existing_items)
        redo_numbers = parse_redo_slide_numbers(
            safe_get(fields, "Redo Slides"), slide_count
        )

        if not existing_items or not redo_numbers:
            reason = (
                "no Krea raw images in Output Links"
                if not existing_items
                else f"no usable slide numbers in {safe_get(fields, 'Redo Slides')!r}"
            )
            print(f"Redo Slides skipped: {reason}. Returning to review.")
            update_airtable_record(
                record_id,
                {
                    "Visual Status": STATUS_NEEDS_REVIEW,
                    "Redo Slides": "",
                    "Render Notes": append_note(
                        safe_get(fields, "Render Notes", ""),
                        f"Redo request ignored at {now_iso()}: {reason}.",
                    ),
                },
            )
            return

        try:
            update_airtable_record(record_id, {"Visual Status": STATUS_RENDERING})

            krea_prompts = parse_generated_carousel_prompts(
                fields=fields,
                slide_count=slide_count,
            )

            raw_dir = OUTPUT_DIR / record_id / "raw"
            ensure_dir(raw_dir)

            items_by_slide = {int(item["slide"]): dict(item) for item in existing_items}

            # New R2 key per attempt. Overwriting the old key would leave the
            # previous image in Cloudflare's edge cache, and the review card in
            # Telegram would show the picture that was just rejected.
            version = time.strftime("%Y%m%d%H%M%S", time.gmtime())

            for slide_num in redo_numbers:
                prompt = krea_prompts[slide_num - 1]

                print(f"Re-rendering slide {slide_num}/{slide_count}")
                print("Prompt:", prompt)

                job_id = create_krea_image_job(
                    prompt=prompt,
                    aspect_ratio=KREA_ASPECT_RATIO,
                )

                url = poll_krea_job(job_id)

                raw_path = raw_dir / f"slide_{slide_num:02d}_raw.png"
                download_image(url, raw_path)

                permanent_url = mirror_to_r2(
                    raw_path,
                    f"bot-output/{build_job_r2_folder(record)}"
                    f"/carousel/slide_{slide_num:02d}_v{version}.png",
                    url,
                )

                items_by_slide[slide_num] = {
                    "slide": str(slide_num),
                    "url": permanent_url,
                    "job_id": job_id,
                }

            raw_items = [items_by_slide[num] for num in sorted(items_by_slide)]

            update_airtable_record(
                record_id,
                {
                    "Visual Status": STATUS_NEEDS_REVIEW,
                    "Output Links": build_output_links_text(raw_items, []),
                    "Redo Slides": "",
                    "Render Notes": append_note(
                        safe_get(fields, "Render Notes", ""),
                        f"Re-rendered slides {', '.join(str(n) for n in redo_numbers)} "
                        f"at {now_iso()}. Other slides kept as approved.",
                    ),
                },
            )

            print("Slides re-rendered:", redo_numbers, "-> Needs Visual Review.")
            return

        except Exception as error:
            print("ERROR while re-rendering slides:", error)

            update_airtable_record(
                record_id,
                {
                    "Visual Status": STATUS_ERROR,
                    "Render Notes": append_note(
                        safe_get(fields, "Render Notes", ""),
                        f"Slide re-render failed at {now_iso()}:\n{str(error)}",
                    ),
                },
            )

            raise

    # CAROUSEL RAW IMAGE GENERATION
    if status_value != STATUS_BRIEF_READY:
        print(f"Carousel record skipped. Status: {status_value}")
        return

    try:
        update_airtable_record(
            record_id,
            {
                "Visual Status": STATUS_RENDERING,
            },
        )

        slide_count = clamp_slide_count(safe_get(fields, "Slide Count", "6"))

        krea_prompts = parse_generated_carousel_prompts(
            fields=fields,
            slide_count=slide_count,
        )

        raw_dir = OUTPUT_DIR / record_id / "raw"
        ensure_dir(raw_dir)

        raw_items: List[Dict[str, str]] = []

        # Сначала реальные фото по теме (фоторедактор). Krea генерирует
        # только те слайды, для которых подходящих фото не нашлось.
        photos = []
        try:
            photos = find_photos(
                title=safe_get(fields, "Source Post Title") or job_title,
                text=safe_get(fields, "Source Final Caption") or safe_get(fields, "Final Reel Caption"),
                source_url=safe_get(fields, "Source URL"),
                want=slide_count,
                out_dir=raw_dir / "photos",
                model=ANTHROPIC_MODEL,
            )
        except Exception as photo_error:
            print("Photo editor failed, all slides via Krea:", repr(photo_error))
            photos = []

        for idx, photo in enumerate(photos[:slide_count]):
            slide_num = idx + 1
            permanent_url = mirror_to_r2(
                photo["path"],
                f"bot-output/{build_job_r2_folder(record)}/carousel/slide_{slide_num:02d}.jpg",
                "",
            )
            if not permanent_url:
                print(f"R2 upload failed for photo slide {slide_num}; stopping photo slides here.")
                break
            raw_items.append(
                {
                    "slide": str(slide_num),
                    "url": permanent_url,
                    "job_id": "photo-" + re.sub(r"[^A-Za-z0-9]+", "-", photo.get("credit", "") or "source").strip("-"),
                }
            )
            print(f"Slide {slide_num}: real photo from {photo.get('credit')}")

        for idx in range(len(raw_items), slide_count):
            slide_num = idx + 1
            prompt = krea_prompts[idx]

            print(f"Rendering raw slide {slide_num}/{slide_count}")
            print("Prompt:", prompt)

            job_id = create_krea_image_job(
                prompt=prompt,
                aspect_ratio=KREA_ASPECT_RATIO,
            )

            url = poll_krea_job(job_id)

            raw_path = raw_dir / f"slide_{slide_num:02d}_raw.png"
            download_image(url, raw_path)

            permanent_url = mirror_to_r2(
                raw_path,
                f"bot-output/{build_job_r2_folder(record)}/carousel/slide_{slide_num:02d}.png",
                url,
            )

            raw_items.append(
                {
                    "slide": str(slide_num),
                    "url": permanent_url,
                    "job_id": job_id,
                }
            )

        output_links = build_output_links_text(raw_items, [])

        existing_render_notes = safe_get(fields, "Render Notes", "")

        production_note = (
            f"Raw carousel images generated.\n"
            f"Generated at: {now_iso()}"
        )

        if existing_render_notes.strip():
            render_notes = existing_render_notes.strip() + "\n\n---\n\n" + production_note
        else:
            render_notes = production_note

        update_airtable_record(
            record_id,
            {
                "Visual Status": STATUS_NEEDS_REVIEW,
                "Output Links": output_links,
                "Slide Count": slide_count,
                "Render Notes": render_notes,
            },
        )

        print("Raw carousel images generated. Moved to Needs Visual Review.")

    except Exception as error:
        print("ERROR while processing record:", error)

        update_airtable_record(
            record_id,
            {
                "Visual Status": STATUS_ERROR,
                "Render Notes": f"Error at {now_iso()}:\n{str(error)}",
            },
        )

        raise
def main() -> None:
    print("Visual Production Bot v2 started:", now_iso())

    records = get_queued_visual_jobs(limit=1)

    if not records:
        print("No queued visual jobs found.")
        return

    for record in records:
        process_record(record)

    print("Visual Production Bot v2 finished.")


if __name__ == "__main__":
    main()

