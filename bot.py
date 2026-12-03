import asyncio
import hashlib
import io
import json
import logging
import os
import re
import shutil
import time
from datetime import date, timedelta
from urllib.parse import urljoin

import aiohttp
import pdfplumber
import pypdfium2 as pdfium
import pytesseract
from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router, BaseMiddleware
from aiogram.filters import CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from PIL import Image, ImageOps


# ============================================================
# НАСТРОЙКИ
# ============================================================

PAGE_URL = os.environ.get(
    "PAGE_URL",
    "https://urgt66.ru/partition/136056/"
)

BOT_TOKEN = os.environ.get("BOT_TOKEN")
ADMIN_ID = int(os.environ.get("ADMIN_ID", "7950161245"))

# На Render подключите Persistent Disk с Mount Path /var/data.
# Тогда prefs.json и watcher_state.json сохранятся после перезапуска.
DATA_DIR = os.environ.get("DATA_DIR", "/var/data")
os.makedirs(DATA_DIR, exist_ok=True)

PREFS_FILE = os.environ.get(
    "PREFS_FILE",
    os.path.join(DATA_DIR, "prefs.json")
)
WATCHER_STATE_FILE = os.environ.get(
    "WATCHER_STATE_FILE",
    os.path.join(DATA_DIR, "watcher_state.json")
)
CACHE_DIR = os.environ.get(
    "CACHE_DIR",
    os.path.join(DATA_DIR, "cache")
)

CACHE_TTL = 24 * 3600
CHECK_EVERY = int(os.environ.get("CHECK_EVERY", "1800"))

CHANNEL_ID = os.environ.get("CHANNEL_ID", "@kirafear")
CHANNEL_URL = os.environ.get("CHANNEL_URL", "https://t.me/kirafear")

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=60)

os.makedirs(CACHE_DIR, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)

router = Router()

# Данные пользователей
try:
    with open(PREFS_FILE, encoding="utf-8") as f:
        prefs = json.load(f)
    if not isinstance(prefs, dict):
        prefs = {}
except (FileNotFoundError, json.JSONDecodeError, OSError):
    prefs = {}

# Кэш ссылок и загруженных PDF
_links = {"t": 0, "d": {}}
_pdfs = {}

# Не допускаем параллельную перестройку одного и того же кэша
_build_lock = asyncio.Lock()


# ============================================================
# СОХРАНЕНИЕ ДАННЫХ
# ============================================================

def atomic_json_save(path: str, data):
    """Безопасная запись JSON через временный файл."""
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)

    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    os.replace(tmp, path)


def save_prefs():
    try:
        atomic_json_save(PREFS_FILE, prefs)
    except Exception:
        logging.exception("Не удалось сохранить prefs.json")


def user(uid):
    key = str(uid)
    if key not in prefs:
        prefs[key] = {
            "group": None,
            "date": None,
            "wait": None,
            "sent": {}
        }
    else:
        prefs[key].setdefault("group", None)
        prefs[key].setdefault("date", None)
        prefs[key].setdefault("wait", None)
        prefs[key].setdefault("sent", {})
    return prefs[key]


# ============================================================
# ПОДПИСКА НА КАНАЛ
# ============================================================

def subscription_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="📢 Подписаться на канал",
            url=CHANNEL_URL
        )],
        [InlineKeyboardButton(
            text="✅ Проверить подписку",
            callback_data="check_sub"
        )]
    ])


async def is_subscribed(bot: Bot, uid: int) -> bool:
    try:
        member = await bot.get_chat_member(
            chat_id=CHANNEL_ID,
            user_id=uid
        )

        if member.status in ("creator", "administrator", "member"):
            return True

        if (
            member.status == "restricted"
            and getattr(member, "is_member", False)
        ):
            return True

        return False

    except Exception:
        logging.exception("Ошибка проверки подписки пользователя %s", uid)
        return False


class SubscriptionMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        bot = data["bot"]

        if (
            isinstance(event, CallbackQuery)
            and event.data == "check_sub"
        ):
            return await handler(event, data)

        if not event.from_user:
            return await handler(event, data)

        uid = event.from_user.id

        if uid == ADMIN_ID:
            return await handler(event, data)

        if await is_subscribed(bot, uid):
            return await handler(event, data)

        text = (
            "🔒 Для использования бота необходимо подписаться "
            "на наш канал.\n\n"
            "1. Нажми «Подписаться на канал».\n"
            "2. Подпишись на канал.\n"
            "3. Вернись сюда и нажми «Проверить подписку»."
        )

        if isinstance(event, CallbackQuery):
            await event.answer()
            if event.message:
                await event.message.answer(
                    text,
                    reply_markup=subscription_keyboard()
                )
        elif isinstance(event, Message):
            await event.answer(
                text,
                reply_markup=subscription_keyboard()
            )

        return


# ============================================================
# НОРМАЛИЗАЦИЯ НОМЕРОВ ГРУПП
# ============================================================

LAT = "ABCEHKMOPTXYI"
CYR = "АВСЕНКМОРТХУИ"
TR = str.maketrans(LAT, CYR)

def norm(s: str) -> str:
    return re.sub(
        r"[\s\-–—−]",
        "",
        s.upper().translate(TR)
    )


HEAD_RE = re.compile(r"^([^\d\-]{0,3})-(\d{3})$")


def decode_group(prefix: str, digits: str) -> str:
    p = prefix.replace('"', "Т").replace("!", "С")
    p = re.sub(
        r"[^А-ЯA-Z]",
        "",
        p.upper().translate(TR)
    )
    return (p or "П") + digits


# ============================================================
# ОБРЕЗКА PDF И ПОИСК КОЛОНОК ГРУПП
# ============================================================

def _render(pg, bbox, res):
    width, height = pg.get_size()
    x0, top, x1, bottom = bbox

    x0 = max(0, x0)
    top = max(0, top)
    x1 = min(width, x1)
    bottom = min(height, bottom)

    bitmap = pg.render(
        scale=res / 72,
        crop=(x0, height - bottom, width - x1, top)
    )

    return bitmap.to_pil().convert("RGB")


def find_headers(page):
    heads = []

    for word in page.extract_words(extra_attrs=["fontname"]):
        if "bold" not in word.get("fontname", "").lower():
            continue

        match = HEAD_RE.match(word["text"])
        if match:
            word["g"] = decode_group(match[1], match[2])
            heads.append(word)

    heads.sort(key=lambda w: w["top"])
    rows = []

    for word in heads:
        if rows and abs(rows[-1][0]["top"] - word["top"]) < 3:
            rows[-1].append(word)
        else:
            rows.append([word])

    return [
        sorted(row, key=lambda w: w["x0"])
        for row in rows
        if len(row) >= 3
    ]


def _build_sync(sha: str, pdf_bytes: bytes):
    final = os.path.join(CACHE_DIR, sha)
    tmp = final + ".tmp"

    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp, exist_ok=True)

    doc = pdfium.PdfDocument(pdf_bytes)
    count = 0

    try:
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            for page_index, page in enumerate(pdf.pages):
                rows = find_headers(page)
                words = page.extract_words()

                if not words or not rows:
                    continue

                table_left = min(w["x0"] for w in words) - 3
                page_bottom = max(w["bottom"] for w in words) + 4
                pdf_page = doc[page_index]

                for row_index, row in enumerate(rows):
                    centers = [
                        (item["x0"] + item["x1"]) / 2
                        for item in row
                    ]

                    pitch = (
                        (centers[-1] - centers[0]) / (len(centers) - 1)
                        if len(centers) > 1
                        else 40
                    )

                    first_left = centers[0] - pitch / 2

                    for col_index, word in enumerate(row):
                        group_name = word["g"]
                        image_path = os.path.join(
                            tmp,
                            group_name + ".png"
                        )

                        if os.path.exists(image_path):
                            continue

                        left = (
                            (centers[col_index - 1] + centers[col_index]) / 2
                            if col_index > 0
                            else centers[col_index] - pitch / 2
                        )

                        right = (
                            (centers[col_index] + centers[col_index + 1]) / 2
                            if col_index + 1 < len(centers)
                            else centers[col_index] + pitch / 2
                        )

                        top = word["top"] - 3
                        bottom = (
                            rows[row_index + 1][0]["top"] - 3
                            if row_index + 1 < len(rows)
                            else page_bottom
                        )

                        cell = [
                            item for item in words
                            if (
                                item["x0"] >= left - 1
                                and item["x1"] <= right + 1
                                and item["top"] >= top - 1
                                and item["bottom"] <= bottom + 1
                            )
                        ]

                        cell.sort(
                            key=lambda item: (
                                round(item["top"]),
                                item["x0"]
                            )
                        )

                        signature = hashlib.sha1(
                            " ".join(
                                item["text"] for item in cell
                            ).encode("utf-8")
                        ).hexdigest()

                        with open(
                            os.path.join(tmp, group_name + ".sig"),
                            "w",
                            encoding="utf-8"
                        ) as f:
                            f.write(signature)

                        header_height = max(
                            word["bottom"] - word["top"],
                            3
                        )

                        resolution = int(
                            min(450, max(250, 2000 / header_height))
                        )

                        # Левая часть — номера и время.
                        # Правая часть — расписание группы.
                        left_image = _render(
                            pdf_page,
                            (table_left, top, first_left, bottom),
                            resolution
                        )
                        right_image = _render(
                            pdf_page,
                            (left, top, right, bottom),
                            resolution
                        )

                        output = Image.new(
                            "RGB",
                            (
                                left_image.width + right_image.width,
                                max(left_image.height, right_image.height)
                            ),
                            "white"
                        )

                        output.paste(left_image, (0, 0))
                        output.paste(right_image, (left_image.width, 0))
                        output.save(
                            image_path,
                            "PNG",
                            optimize=True
                        )

                        with open(
                            os.path.join(tmp, group_name + ".meta.json"),
                            "w",
                            encoding="utf-8"
                        ) as meta_file:
                            json.dump({
                                "left_width": left_image.width,
                                "height": output.height
                            }, meta_file)

                        count += 1

    finally:
        doc.close()

    with open(os.path.join(tmp, ".ok"), "w", encoding="utf-8") as f:
        f.write(str(time.time()))

    shutil.rmtree(final, ignore_errors=True)
    os.replace(tmp, final)

    logging.info("Кэш построен: %s, групп: %d", sha[:8], count)


async def build_cache(sha: str, data: bytes):
    async with _build_lock:
        marker = os.path.join(CACHE_DIR, sha, ".ok")
        if os.path.exists(marker):
            return

        await asyncio.to_thread(_build_sync, sha, data)


async def cache_png(entry: dict, group: str):
    group_key = norm(group)
    path = os.path.join(
        CACHE_DIR,
        entry["sha"],
        group_key + ".png"
    )

    marker = os.path.join(CACHE_DIR, entry["sha"], ".ok")
    if not os.path.exists(marker):
        await build_cache(entry["sha"], entry["data"])

    if os.path.exists(path):
        with open(path, "rb") as f:
            return f.read()

    return None


async def cache_sig(entry: dict, group: str):
    path = os.path.join(
        CACHE_DIR,
        entry["sha"],
        norm(group) + ".sig"
    )

    marker = os.path.join(CACHE_DIR, entry["sha"], ".ok")
    if not os.path.exists(marker):
        await build_cache(entry["sha"], entry["data"])

    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return f.read()

    return None


# ============================================================
# ССЫЛКИ НА РАСПИСАНИЯ И PDF
# ============================================================

MONTHS = {
    "yanvarya": 1,
    "fevralya": 2,
    "marta": 3,
    "aprelya": 4,
    "maya": 5,
    "iyunya": 6,
    "iyulya": 7,
    "avgusta": 8,
    "sentyabrya": 9,
    "oktyabrya": 10,
    "noyabrya": 11,
    "dekabrya": 12
}

# Поддерживаются одинарные/двойные кавычки, абсолютные и относительные href.
LINK_RE = re.compile(
    r"""href\s*=\s*["']([^"']*?raspisanie-zanyatij-na-
    (\d{1,2})-([a-z]+)-(\d{4})[^"']*?\.pdf(?:\?[^"']*)?)["']""",
    re.I | re.X
)

DAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]


def fmt(d: date) -> str:
    return f"{d:%d.%m} ({DAYS[d.weekday()]})"


async def get_links() -> dict:
    if time.time() - _links["t"] < 300 and _links["d"]:
        return _links["d"]

    try:
        async with aiohttp.ClientSession(timeout=REQUEST_TIMEOUT) as session:
            async with session.get(
                PAGE_URL,
                headers={"User-Agent": "Mozilla/5.0"}
            ) as response:
                response.raise_for_status()
                html = await response.text()

        found = {}

        for match in LINK_RE.finditer(html):
            day = int(match[2])
            month = MONTHS.get(match[3].lower())
            year = int(match[4])

            if not month:
                continue

            try:
                schedule_date = date(year, month, day)
            except ValueError:
                continue

            found[schedule_date] = urljoin(PAGE_URL, match[1])

        if found:
            _links.update(t=time.time(), d=found)
            logging.info(
                "На странице найдено расписаний: %d",
                len(found)
            )
        else:
            logging.warning(
                "На странице не найдены ссылки по шаблону расписания. "
                "Проверьте HTML сайта и LINK_RE."
            )

    except Exception:
        logging.exception("Не удалось получить страницу расписания")

    return _links["d"]


async def ensure(url: str, max_age=None):
    current = _pdfs.get(url)

    if (
        current
        and (
            max_age is None
            or time.time() - current["t"] < max_age
        )
    ):
        return current

    try:
        async with aiohttp.ClientSession(timeout=REQUEST_TIMEOUT) as session:
            async with session.get(
                url,
                headers={"User-Agent": "Mozilla/5.0"}
            ) as response:
                response.raise_for_status()
                data = await response.read()

        if not data.startswith(b"%PDF"):
            logging.warning("Ссылка не вернула PDF: %s", url)
            return current

    except Exception:
        logging.exception("Ошибка скачивания PDF: %s", url)
        return current

    sha = hashlib.sha1(data).hexdigest()

    if current and current["sha"] == sha:
        current["t"] = time.time()
        return current

    entry = {
        "data": data,
        "sha": sha,
        "t": time.time()
    }

    await build_cache(sha, data)
    _pdfs[url] = entry

    if len(_pdfs) > 12:
        oldest_url = min(
            _pdfs,
            key=lambda key: _pdfs[key]["t"]
        )
        _pdfs.pop(oldest_url, None)

    return entry


def default_date(links: dict):
    today = date.today()
    future = sorted(d for d in links if d >= today)

    if future:
        return future[0]

    return max(links) if links else None


def kb(links: dict):
    rows = []
    current_row = []

    for schedule_date in sorted(links)[-6:]:
        current_row.append(
            InlineKeyboardButton(
                text=fmt(schedule_date),
                callback_data=f"d:{schedule_date.isoformat()}"
            )
        )

        if len(current_row) == 3:
            rows.append(current_row)
            current_row = []

    if current_row:
        rows.append(current_row)

    rows.append([
        InlineKeyboardButton(
            text="🔁 Сменить группу",
            callback_data="chgroup"
        )
    ])
    rows.append([
        InlineKeyboardButton(
            text="📄 Всё расписание (PDF)",
            callback_data="full"
        )
    ])

    return InlineKeyboardMarkup(inline_keyboard=rows)


# ============================================================
# ОТПРАВКА РАСПИСАНИЯ В TELEGRAM
# ============================================================

async def send_schedule(
    msg: Message,
    uid,
    d=None,
    full=False
):
    u = user(uid)
    links = await get_links()

    if not links:
        return await msg.answer(
            "Не получилось открыть страницу расписания на сайте. "
            "Попробуй позже."
        )

    d = d or default_date(links)

    if d not in links:
        available = ", ".join(fmt(x) for x in sorted(links))
        return await msg.answer(
            f"На {d:%d.%m.%Y} расписания на сайте нет.\nЕсть: {available}",
            reply_markup=kb(links)
        )

    u["date"] = d.isoformat()
    save_prefs()

    entry = await ensure(links[d])

    if not entry:
        return await msg.answer(
            "Не удалось скачать PDF. Попробуй позже.",
            reply_markup=kb(links)
        )

    if not full and u["group"]:
        png = await cache_png(entry, u["group"])

        if png:
            signature = (
                await cache_sig(entry, u["group"])
                or hashlib.sha1(png).hexdigest()
            )

            _mark_sent(u, d, signature)
            save_prefs()

            return await msg.answer_photo(
                BufferedInputFile(png, "schedule.png"),
                caption=(
                    f"Группа {u['group']} · "
                    f"{d:%d.%m.%Y} ({DAYS[d.weekday()]})"
                ),
                reply_markup=kb(links)
            )

        await msg.answer(
            f"Группу «{u['group']}» на {d:%d.%m} "
            "не нашёл. Отправляю полное расписание."
        )

    return await msg.answer_document(
        BufferedInputFile(
            entry["data"],
            f"Расписание_{d:%d.%m.%Y}.pdf"
        ),
        reply_markup=kb(links)
    )


def parse_date(value: str):
    match = re.match(
        r"^(\d{1,2})[.\-/](\d{1,2})(?:[.\-/](\d{2,4}))?$",
        value.strip()
    )

    if not match:
        return None

    year_text = match[3]
    year = (
        date.today().year
        if not year_text
        else (
            int(year_text) + 2000
            if len(year_text) == 2
            else int(year_text)
        )
    )

    try:
        return date(year, int(match[2]), int(match[1]))
    except ValueError:
        return None


# ============================================================
# РАССЫЛКА АДМИНИСТРАТОРА
# ============================================================

@router.message(F.text.startswith("/broadcast"))
async def send_to_all_users(message: Message):
    if not message.from_user or message.from_user.id != ADMIN_ID:
        return

    text_to_send = message.text.replace("/broadcast", "", 1).strip()

    if not text_to_send:
        return await message.answer(
            "Напиши так: /broadcast Твой текст"
        )

    status_message = await message.answer("⏳ Начинаю рассылку...")

    try:
        with open(PREFS_FILE, "r", encoding="utf-8") as f:
            users_data = json.load(f)
    except Exception as error:
        return await status_message.edit_text(
            f"❌ Ошибка чтения базы: {error}"
        )

    success = 0
    failed = 0

    for user_id in users_data:
        if str(user_id) == str(ADMIN_ID):
            continue

        try:
            await message.bot.send_message(
                chat_id=int(user_id),
                text=text_to_send
            )
            success += 1
            await asyncio.sleep(0.05)

        except Exception as error:
            failed += 1
            logging.error(
                "Не доставлено пользователю %s: %s",
                user_id,
                error
            )

    await status_message.edit_text(
        f"✅ Готово!\nДоставлено: {success}\nНе доставлено: {failed}"
    )


# ============================================================
# КНОПКИ И КОМАНДЫ
# ============================================================

@router.callback_query(F.data == "check_sub")
async def check_subscription(c: CallbackQuery, bot: Bot):
    if not await is_subscribed(bot, c.from_user.id):
        await c.answer(
            "Подписка не найдена. Подпишись на канал и попробуй ещё раз.",
            show_alert=True
        )

        if c.message:
            await c.message.answer(
                "🔒 Сначала подпишись на канал:",
                reply_markup=subscription_keyboard()
            )
        return

    await c.answer("✅ Подписка подтверждена!")

    u = user(c.from_user.id)
    u["wait"] = "group"
    save_prefs()

    if c.message:
        await c.message.answer(
            "Привет! Напиши номер своей группы, например: ИТ-121\n\n"
            "Я буду сам присылать новое расписание, "
            "как только оно появится на сайте."
        )


@router.message(CommandStart())
async def start(message: Message):
    u = user(message.from_user.id)
    u["wait"] = "group"
    save_prefs()

    await message.answer(
        "Привет! Напиши номер своей группы, например: ИТ-121\n\n"
        "Я буду сам присылать новое расписание, "
        "как только оно появится на сайте."
    )


@router.callback_query(F.data.startswith("d:"))
async def cb_day(c: CallbackQuery):
    await c.answer()

    u = user(c.from_user.id)
    if not u["group"]:
        u["wait"] = "group"
        save_prefs()
        return await c.message.answer("Сначала напиши номер группы.")

    await send_schedule(
        c.message,
        c.from_user.id,
        date.fromisoformat(c.data[2:])
    )


@router.callback_query(F.data == "chgroup")
async def cb_group(c: CallbackQuery):
    await c.answer()

    u = user(c.from_user.id)
    u["wait"] = "group"
    save_prefs()

    await c.message.answer("Напиши номер новой группы:")


@router.callback_query(F.data == "full")
async def cb_full(c: CallbackQuery):
    await c.answer()

    u = user(c.from_user.id)
    schedule_date = (
        date.fromisoformat(u["date"])
        if u.get("date")
        else None
    )

    await send_schedule(
        c.message,
        c.from_user.id,
        schedule_date,
        full=True
    )


@router.message(F.text)
async def text_handler(message: Message):
    u = user(message.from_user.id)
    text_value = message.text.strip()

    # Дату принимаем только после того, как группа уже сохранена.
    parsed = parse_date(text_value)
    if parsed and u.get("group"):
        return await send_schedule(
            message,
            message.from_user.id,
            parsed
        )

    # Ввод группы.
    u["group"] = text_value.upper()
    u["wait"] = None
    save_prefs()

    await send_schedule(message, message.from_user.id)


# ============================================================
# ОТСЛЕЖИВАНИЕ ИЗМЕНЕНИЙ РАСПИСАНИЯ
# ============================================================

def _same_sent(u: dict, d: date, sig: str) -> bool:
    return u.setdefault("sent", {}).get(d.isoformat()) == sig


def _mark_sent(u: dict, d: date, sig: str):
    sent = u.setdefault("sent", {})
    sent[d.isoformat()] = sig

    for key in sorted(sent)[:-10]:
        del sent[key]


async def notify(
    bot: Bot,
    d: date,
    entry: dict,
    only_mark=False
):
    """Отправляет изменившееся расписание всем подписанным пользователям."""
    delivered = 0
    skipped = 0

    for uid, user_data in list(prefs.items()):
        group = user_data.get("group")
        if not group:
            continue

        try:
            if not await is_subscribed(bot, int(uid)):
                skipped += 1
                continue

            png = await cache_png(entry, group)
            if not png:
                logging.info(
                    "Группа %s не найдена в PDF для %s",
                    group,
                    d
                )
                continue

            signature = (
                await cache_sig(entry, group)
                or hashlib.sha1(png).hexdigest()
            )

            if _same_sent(user_data, d, signature):
                continue

            if not only_mark:
                await bot.send_photo(
                    int(uid),
                    BufferedInputFile(png, "schedule.png"),
                    caption=(
                        f"🆕 Новое расписание · "
                        f"{group} · "
                        f"{d:%d.%m.%Y} ({DAYS[d.weekday()]})"
                    )
                )
                delivered += 1
                await asyncio.sleep(0.1)

            _mark_sent(user_data, d, signature)

        except Exception:
            logging.exception(
                "Ошибка отправки расписания пользователю %s",
                uid
            )

    save_prefs()

    logging.info(
        "Рассылка для %s завершена. Отправлено: %d, "
        "пропущено по подписке: %d",
        d,
        delivered,
        skipped
    )


# ============================================================
# СОСТОЯНИЕ WATCHER И АВТОМАТИЧЕСКАЯ ПРОВЕРКА
# ============================================================

def load_watcher_state():
    try:
        with open(WATCHER_STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)

        if not isinstance(data, dict):
            raise ValueError("Некорректный формат watcher_state.json")

        return {
            "initialized": bool(data.get("initialized", False)),
            "pdfs": data.get("pdfs", {})
        }

    except FileNotFoundError:
        return {"initialized": False, "pdfs": {}}
    except Exception:
        logging.exception(
            "Не удалось прочитать состояние watcher; "
            "будет создана новая база"
        )
        return {"initialized": False, "pdfs": {}}


def save_watcher_state(state):
    try:
        atomic_json_save(WATCHER_STATE_FILE, state)
    except Exception:
        logging.exception("Не удалось сохранить watcher_state.json")


async def watcher(bot: Bot):
    """
    Первый успешный проход сохраняет текущие PDF без рассылки.
    Все последующие новые URL и изменения PDF вызывают notify().
    Состояние сохраняется на диск после каждой обработанной ссылки.
    """
    state = load_watcher_state()

    logging.info(
        "Watcher запущен. База инициализирована: %s. "
        "Сохранённых PDF: %d",
        state["initialized"],
        len(state["pdfs"])
    )

    while True:
        try:
            # Принудительно обновляем HTML страницы.
            _links["t"] = 0
            links = await get_links()

            if not links:
                logging.warning(
                    "Watcher: ссылки на расписания не найдены"
                )
            else:
                logging.info(
                    "Watcher: найдено ссылок: %d",
                    len(links)
                )

                # Если это самый первый запуск, сначала скачиваем все
                # доступные PDF. Базу считаем созданной только после
                # успешной проверки всех доступных ссылок.
                initial_pass = not state["initialized"]
                all_downloaded = True

                for schedule_date, url in sorted(links.items()):
                    if schedule_date < date.today() - timedelta(days=1):
                        continue

                    logging.info(
                        "Watcher проверяет %s: %s",
                        schedule_date,
                        url
                    )

                    entry = await ensure(url, max_age=0)
                    if not entry:
                        all_downloaded = False
                        logging.warning(
                            "Watcher не смог получить PDF для %s",
                            schedule_date
                        )
                        continue

                    new_sha = entry["sha"]
                    old_sha = state["pdfs"].get(url)

                    if initial_pass:
                        state["pdfs"][url] = new_sha
                        save_watcher_state(state)

                        logging.info(
                            "Исходная версия сохранена: %s (%s)",
                            schedule_date,
                            new_sha[:10]
                        )
                        continue

                    if old_sha != new_sha:
                        if old_sha is None:
                            logging.info(
                                "Обнаружено новое расписание: %s",
                                schedule_date
                            )
                        else:
                            logging.info(
                                "Обнаружено обновление расписания: %s",
                                schedule_date
                            )

                        # Сначала уведомляем, затем сохраняем SHA.
                        # Если процесс аварийно завершится до сохранения,
                        # следующая проверка повторит попытку.
                        await notify(
                            bot,
                            schedule_date,
                            entry,
                            only_mark=False
                        )

                        state["pdfs"][url] = new_sha
                        save_watcher_state(state)

                    else:
                        logging.info(
                            "Изменений нет: %s",
                            schedule_date
                        )

                if initial_pass and all_downloaded:
                    state["initialized"] = True
                    save_watcher_state(state)
                    logging.info(
                        "Первичная инициализация watcher завершена"
                    )

                # Ссылки, удалённые с сайта, убираем из истории.
                actual_urls = set(links.values())
                removed = [
                    url for url in state["pdfs"]
                    if url not in actual_urls
                ]

                for url in removed:
                    del state["pdfs"][url]

                if removed:
                    save_watcher_state(state)
                    logging.info(
                        "Из истории удалено устаревших ссылок: %d",
                        len(removed)
                    )

        except asyncio.CancelledError:
            logging.info("Watcher остановлен")
            raise

        except Exception:
            logging.exception("Критическая ошибка в watcher")

        logging.info(
            "Следующая проверка расписания через %d секунд",
            CHECK_EVERY
        )
        await asyncio.sleep(CHECK_EVERY)


# ============================================================
# ОЧИСТКА КЭША
# ============================================================

async def cleanup_loop():
    while True:
        await asyncio.sleep(3600)

        try:
            now = time.time()
            active_shas = {
                entry["sha"] for entry in _pdfs.values()
            }

            if not os.path.exists(CACHE_DIR):
                os.makedirs(CACHE_DIR, exist_ok=True)
                continue

            for name in os.listdir(CACHE_DIR):
                path = os.path.join(CACHE_DIR, name)

                if not os.path.isdir(path):
                    continue

                marker = os.path.join(path, ".ok")
                timestamp_path = (
                    marker if os.path.exists(marker) else path
                )
                age = now - os.path.getmtime(timestamp_path)

                # Не удаляем временные каталоги во время перестройки.
                if name.endswith(".tmp"):
                    continue

                if age > CACHE_TTL and name not in active_shas:
                    shutil.rmtree(path, ignore_errors=True)
                    logging.info("Удалён старый кэш: %s", name[:10])

            # Восстанавливаем кэш для PDF, которые ещё хранятся в памяти.
            for entry in list(_pdfs.values()):
                await build_cache(entry["sha"], entry["data"])

        except Exception:
            logging.exception("Ошибка очистки кэша")


# ============================================================
# РАСПОЗНАВАНИЕ РАСПИСАНИЯ ДЛЯ SCRIPTABLE
# ============================================================

def parse_group_schedule(
    png: bytes,
    entry: dict,
    group: str
):
    """
    Распознаёт время и содержание правой колонки группы.
    Время берётся из левой колонки изображения.
    """
    group_key = norm(group)
    base = os.path.join(
        CACHE_DIR,
        entry["sha"],
        group_key
    )
    meta_path = base + ".meta.json"

    if not os.path.exists(meta_path):
        raise RuntimeError(
            "Не найдены границы колонок группы. "
            "Перестройте кэш расписания."
        )

    with open(meta_path, encoding="utf-8") as f:
        meta = json.load(f)

    image = Image.open(io.BytesIO(png)).convert("L")
    image = ImageOps.autocontrast(image)

    ocr = pytesseract.image_to_data(
        image,
        lang="rus+eng",
        config="--oem 3 --psm 6",
        output_type=pytesseract.Output.DICT
    )

    left_width = int(meta["left_width"])
    lines = {}

    for index, raw in enumerate(ocr["text"]):
        word = raw.strip()
        if not word:
            continue

        try:
            confidence = float(ocr["conf"][index])
        except (ValueError, TypeError):
            continue

        if confidence < 20:
            continue

        x = int(ocr["left"][index])
        y = int(ocr["top"][index])
        height = int(ocr["height"][index])

        line_key = (
            ocr["block_num"][index],
            ocr["par_num"][index],
            ocr["line_num"][index]
        )

        row = lines.setdefault(
            line_key,
            {"y": [], "left": [], "right": []}
        )

        row["y"].append(y + height / 2)

        if x < left_width:
            row["left"].append(word)
        else:
            row["right"].append(word)

    time_re = re.compile(
        r"\d{1,2}[.:]\d{2}\s*[-–—]\s*\d{1,2}[.:]\d{2}"
    )

    time_rows = []

    for row in lines.values():
        left_text = " ".join(row["left"])

        for match in time_re.findall(left_text):
            normalized = (
                match.replace(".", ":")
                .replace("–", "-")
                .replace("—", "-")
            )
            time_rows.append((
                sum(row["y"]) / len(row["y"]),
                normalized
            ))

    time_rows.sort(key=lambda item: item[0])

    pairs = []
    for index in range(0, len(time_rows) - 1, 2):
        first = time_rows[index]
        second = time_rows[index + 1]

        pairs.append({
            "center": (first[0] + second[0]) / 2,
            "time": first[1] + " | " + second[1],
            "lines": []
        })

    if not pairs:
        raise RuntimeError("Не удалось распознать время занятий.")

    for row in lines.values():
        if not row["right"]:
            continue

        y = sum(row["y"]) / len(row["y"])
        text_value = " ".join(row["right"]).strip()
        if not text_value:
            continue

        nearest = min(
            pairs,
            key=lambda pair: abs(pair["center"] - y)
        )
        nearest["lines"].append((y, text_value))

    room_re = re.compile(
        r"(?i)\bДОТ\b|\b[А-ЯA-ZЁ]-?\d{3}\b|\b\d{3}\b"
    )
    teacher_re = re.compile(
        r"[А-ЯЁ][а-яё]+\s+[А-ЯЁ]\.\s*[А-ЯЁ]\."
    )

    schedule = []

    for pair in pairs:
        subject_parts = []
        teacher = ""
        room = ""

        for _, line in sorted(pair["lines"]):
            line = line.strip()

            teacher_match = teacher_re.search(line)
            if teacher_match:
                teacher = teacher_match.group(0).strip()
                line = teacher_re.sub("", line).strip()

            room_match = room_re.search(line)
            if room_match:
                room = room_match.group(0).strip()
                line = room_re.sub("", line).strip()

            line = re.sub(r"\s+", " ", line).strip()
            if line:
                subject_parts.append(line)

        subject = re.sub(
            r"\s+",
            " ",
            " ".join(subject_parts)
        ).strip()

        if not subject and not teacher and not room:
            continue

        schedule.append({
            "time": pair["time"],
            "subject": subject,
            "room": room,
            "teacher": teacher
        })

    return schedule


# ============================================================
# API ДЛЯ ВИДЖЕТА SCRIPTABLE
# ============================================================

async def get_widget_image(request):
    group = request.query.get("group", "").strip()

    if not group:
        return web.json_response(
            {"error": "Не указана группа"},
            status=400
        )

    date_str = request.query.get("date")

    try:
        links = await get_links()

        if not links:
            return web.json_response(
                {"error": "Сайт не отдал ссылки на PDF"},
                status=404
            )

        target = None

        if date_str:
            try:
                target = date.fromisoformat(date_str)
            except ValueError:
                return web.json_response(
                    {
                        "error": (
                            "Неверный формат даты. "
                            "Используй ГГГГ-ММ-ДД"
                        )
                    },
                    status=400
                )

        if target:
            if target not in links:
                available = ", ".join(
                    d.isoformat() for d in sorted(links)
                )
                return web.json_response(
                    {
                        "error": (
                            f"Расписания на {target:%d.%m.%Y} нет. "
                            f"Доступные даты: {available}"
                        )
                    },
                    status=404
                )
            schedule_date = target
        else:
            schedule_date = default_date(links)

        if not schedule_date:
            return web.json_response(
                {"error": "Не найдена дата расписания"},
                status=404
            )

        entry = await ensure(links[schedule_date])
        if not entry:
            return web.json_response(
                {"error": "Не удалось скачать PDF"},
                status=500
            )

        png = await cache_png(entry, group)
        if not png:
            return web.json_response(
                {
                    "error": (
                        f"Группа {group} не найдена "
                        f"на {schedule_date:%d.%m}"
                    )
                },
                status=404
            )

        schedule = await asyncio.to_thread(
            parse_group_schedule,
            png,
            entry,
            group
        )

        return web.json_response({
            "group": group.upper(),
            "date": schedule_date.strftime("%d.%m.%Y"),
            "schedule": schedule,
            "raw_text": ""
        })

    except Exception as error:
        logging.exception("Ошибка обработки виджета")

        return web.json_response(
            {"error": str(error)},
            status=500
        )


# ============================================================
# HEALTH CHECK И ЗАПУСК
# ============================================================

async def health(request):
    return web.Response(text="ok")


async def main():
    if not BOT_TOKEN:
        raise RuntimeError(
            "Не задана переменная окружения BOT_TOKEN в Render"
        )

    os.makedirs(CACHE_DIR, exist_ok=True)

    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/api/widget", get_widget_image)

    runner = web.AppRunner(app)
    await runner.setup()

    port = int(os.environ.get("PORT", "10000"))
    await web.TCPSite(
        runner,
        "0.0.0.0",
        port
    ).start()

    bot = Bot(BOT_TOKEN)
    dp = Dispatcher()
    dp.include_router(router)

    dp.message.outer_middleware(SubscriptionMiddleware())
    dp.callback_query.outer_middleware(SubscriptionMiddleware())

    await bot.delete_webhook(drop_pending_updates=True)

    tasks = [
        asyncio.create_task(watcher(bot)),
        asyncio.create_task(cleanup_loop())
    ]

    logging.info("Бот запущен. HTTP-порт: %s", port)

    try:
        await dp.start_polling(bot)

    finally:
        for task in tasks:
            task.cancel()

        await asyncio.gather(*tasks, return_exceptions=True)
        await bot.session.close()
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
