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
ADMIN_ID = 7950161245

PREFS_FILE = os.environ.get("PREFS_FILE", "prefs.json")
CACHE_DIR = os.environ.get("CACHE_DIR", "cache")
CACHE_TTL = 24 * 3600
CHECK_EVERY = 1800

CHANNEL_ID = "@kirafear"
CHANNEL_URL = "https://t.me/kirafear"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)

router = Router()

try:
    with open(PREFS_FILE, encoding="utf-8") as f:
        prefs = json.load(f)
except Exception:
    prefs = {}


# ============================================================
# ПОЛЬЗОВАТЕЛИ И ПОДПИСКА
# ============================================================

def save_prefs():
    try:
        with open(PREFS_FILE, "w", encoding="utf-8") as f:
            json.dump(prefs, f, ensure_ascii=False)
    except Exception as e:
        logging.warning("save prefs failed: %s", e)


def user(uid):
    return prefs.setdefault(
        str(uid),
        {"group": None, "date": None, "wait": None}
    )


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

    except Exception as e:
        logging.warning(
            "subscription check failed for %s: %s",
            uid,
            e
        )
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
    W, H = pg.get_size()
    x0, t, x1, b = bbox

    x0 = max(0, x0)
    t = max(0, t)
    x1 = min(W, x1)
    b = min(H, b)

    bm = pg.render(
        scale=res / 72,
        crop=(x0, H - b, W - x1, t)
    )

    return bm.to_pil().convert("RGB")


def find_headers(page):
    heads = []

    for w in page.extract_words(extra_attrs=["fontname"]):
        if "bold" not in w["fontname"].lower():
            continue

        m = HEAD_RE.match(w["text"])

        if m:
            w["g"] = decode_group(m[1], m[2])
            heads.append(w)

    heads.sort(key=lambda w: w["top"])

    rows = []

    for w in heads:
        if (
            rows
            and abs(rows[-1][0]["top"] - w["top"]) < 3
        ):
            rows[-1].append(w)
        else:
            rows.append([w])

    return [
        sorted(r, key=lambda w: w["x0"])
        for r in rows
        if len(r) >= 3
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
            for pi, page in enumerate(pdf.pages):
                rows = find_headers(page)
                words = page.extract_words()

                if not words:
                    continue

                if not rows:
                    continue

                table_left = min(
                    w["x0"] for w in words
                ) - 3

                page_bottom = max(
                    w["bottom"] for w in words
                ) + 4

                pg = doc[pi]

                for ri, row in enumerate(rows):
                    cx = [
                        (r["x0"] + r["x1"]) / 2
                        for r in row
                    ]

                    pitch = (
                        (cx[-1] - cx[0]) / (len(cx) - 1)
                        if len(cx) > 1
                        else 40
                    )

                    first_left = cx[0] - pitch / 2

                    for ci, w in enumerate(row):
                        group_name = w["g"]
                        path = os.path.join(
                            tmp,
                            group_name + ".png"
                        )

                        if os.path.exists(path):
                            continue

                        left = (
                            (cx[ci - 1] + cx[ci]) / 2
                            if ci > 0
                            else cx[ci] - pitch / 2
                        )

                        right = (
                            (cx[ci] + cx[ci + 1]) / 2
                            if ci + 1 < len(cx)
                            else cx[ci] + pitch / 2
                        )

                        top = w["top"] - 3

                        bottom = (
                            rows[ri + 1][0]["top"] - 3
                            if ri + 1 < len(rows)
                            else page_bottom
                        )

                        cell = [
                            x for x in words
                            if (
                                x["x0"] >= left - 1
                                and x["x1"] <= right + 1
                                and x["top"] >= top - 1
                                and x["bottom"] <= bottom + 1
                            )
                        ]

                        cell.sort(
                            key=lambda x: (
                                round(x["top"]),
                                x["x0"]
                            )
                        )

                        sig = hashlib.sha1(
                            " ".join(
                                x["text"] for x in cell
                            ).encode()
                        ).hexdigest()

                        with open(
                            os.path.join(
                                tmp,
                                group_name + ".sig"
                            ),
                            "w",
                            encoding="utf-8"
                        ) as f:
                            f.write(sig)

                        h = max(
                            w["bottom"] - w["top"],
                            3
                        )

                        res = int(
                            min(
                                450,
                                max(250, 2000 / h)
                            )
                        )

                        # Левая часть — номера и время.
                        # Правая часть — расписание группы.
                        i1 = _render(
                            pg,
                            (table_left, top, first_left, bottom),
                            res
                        )

                        i2 = _render(
                            pg,
                            (left, top, right, bottom),
                            res
                        )

                        out = Image.new(
                            "RGB",
                            (
                                i1.width + i2.width,
                                max(i1.height, i2.height)
                            ),
                            "white"
                        )

                        out.paste(i1, (0, 0))
                        out.paste(i2, (i1.width, 0))
                        out.save(
                            path,
                            "PNG",
                            optimize=True
                        )

                        # Граница левой и правой частей нужна
                        # для раздельного распознавания колонок.
                        meta_path = os.path.join(
                            tmp,
                            group_name + ".meta.json"
                        )

                        with open(
                            meta_path,
                            "w",
                            encoding="utf-8"
                        ) as mf:
                            json.dump({
                                "left_width": i1.width,
                                "height": out.height
                            }, mf)

                        count += 1

    finally:
        doc.close()

    with open(
        os.path.join(tmp, ".ok"),
        "w",
        encoding="utf-8"
    ) as f:
        f.write(str(time.time()))

    shutil.rmtree(final, ignore_errors=True)
    os.replace(tmp, final)

    logging.info(
        "cache built: %s, groups: %d",
        sha[:8],
        count
    )


_build_lock = asyncio.Lock()


async def build_cache(sha: str, data: bytes):
    async with _build_lock:
        if os.path.exists(
            os.path.join(CACHE_DIR, sha, ".ok")
        ):
            return

        await asyncio.to_thread(
            _build_sync,
            sha,
            data
        )


async def cache_png(entry: dict, group: str):
    path = os.path.join(
        CACHE_DIR,
        entry["sha"],
        norm(group) + ".png"
    )

    if not os.path.exists(
        os.path.join(CACHE_DIR, entry["sha"], ".ok")
    ):
        await build_cache(
            entry["sha"],
            entry["data"]
        )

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

    if not os.path.exists(
        os.path.join(CACHE_DIR, entry["sha"], ".ok")
    ):
        await build_cache(
            entry["sha"],
            entry["data"]
        )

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

LINK_RE = re.compile(
    r'href="([^"]*raspisanie-zanyatij-na-'
    r'(\d{1,2})-([a-z]+)-(\d{4})[^"]*\.pdf)"',
    re.I
)

DAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]

_links = {"t": 0, "d": {}}
_pdfs = {}


async def get_links() -> dict:
    if (
        time.time() - _links["t"] < 300
        and _links["d"]
    ):
        return _links["d"]

    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(
                PAGE_URL,
                timeout=aiohttp.ClientTimeout(total=30)
            ) as r:
                r.raise_for_status()
                html = await r.text()

        found = {}

        for m in LINK_RE.finditer(html):
            mon = MONTHS.get(m[3].lower())

            if mon:
                found[
                    date(
                        int(m[4]),
                        mon,
                        int(m[2])
                    )
                ] = urljoin(PAGE_URL, m[1])

        if found:
            _links.update(
                t=time.time(),
                d=found
            )

    except Exception as e:
        logging.warning(
            "page fetch failed: %s",
            e
        )

    return _links["d"]


async def ensure(url: str, max_age=None):
    cur = _pdfs.get(url)

    if (
        cur
        and (
            max_age is None
            or time.time() - cur["t"] < max_age
        )
    ):
        return cur

    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(
                url,
                timeout=aiohttp.ClientTimeout(total=60)
            ) as r:
                r.raise_for_status()
                data = await r.read()

        if data[:4] != b"%PDF":
            logging.warning("URL did not return a PDF: %s", url)
            return cur

    except Exception as e:
        logging.warning(
            "pdf download failed: %s",
            e
        )
        return cur

    sha = hashlib.sha1(data).hexdigest()

    if cur and cur["sha"] == sha:
        cur["t"] = time.time()
        return cur

    entry = {
        "data": data,
        "sha": sha,
        "t": time.time()
    }

    await build_cache(sha, data)
    _pdfs[url] = entry

    if len(_pdfs) > 12:
        oldest = min(
            _pdfs,
            key=lambda k: _pdfs[k]["t"]
        )
        _pdfs.pop(oldest)

    return entry


def fmt(d: date) -> str:
    return f"{d:%d.%m} ({DAYS[d.weekday()]})"


def default_date(links: dict):
    today = date.today()

    future = sorted(
        d for d in links
        if d >= today
    )

    if future:
        return future[0]

    return max(links) if links else None


def kb(links: dict):
    rows = []
    cur = []

    for d in sorted(links)[-6:]:
        cur.append(
            InlineKeyboardButton(
                text=fmt(d),
                callback_data=f"d:{d.isoformat()}"
            )
        )

        if len(cur) == 3:
            rows.append(cur)
            cur = []

    if cur:
        rows.append(cur)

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

    return InlineKeyboardMarkup(
        inline_keyboard=rows
    )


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
        have = ", ".join(
            fmt(x) for x in sorted(links)
        )

        return await msg.answer(
            f"На {d:%d.%m.%Y} расписания на сайте нет.\n"
            f"Есть: {have}",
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
        png = await cache_png(
            entry,
            u["group"]
        )

        if png:
            sig = (
                await cache_sig(entry, u["group"])
                or hashlib.sha1(png).hexdigest()
            )

            _mark_sent(u, d, sig)
            save_prefs()

            return await msg.answer_photo(
                BufferedInputFile(
                    png,
                    "schedule.png"
                ),
                caption=(
                    f"Группа {u['group']} · "
                    f"{d:%d.%m.%Y} "
                    f"({DAYS[d.weekday()]})"
                ),
                reply_markup=kb(links)
            )

        await msg.answer(
            f"Группу «{u['group']}» на {d:%d.%m} "
            "не нашёл. Отправляю полное расписание."
        )

    await msg.answer_document(
        BufferedInputFile(
            entry["data"],
            f"Расписание_{d:%d.%m.%Y}.pdf"
        ),
        reply_markup=kb(links)
    )


def parse_date(t: str):
    m = re.match(
        r"^(\d{1,2})[.\-/](\d{1,2})(?:[.\-/](\d{2,4}))?$",
        t.strip()
    )

    if not m:
        return None

    yr = m[3]

    yr = (
        date.today().year
        if not yr
        else (
            int(yr) + 2000
            if len(yr) == 2
            else int(yr)
        )
    )

    try:
        return date(
            yr,
            int(m[2]),
            int(m[1])
        )
    except ValueError:
        return None


# ============================================================
# РАССЫЛКА АДМИНИСТРАТОРАМ
# ============================================================

@router.message(F.text.startswith("/broadcast"))
async def send_to_all_users(message: Message):
    if message.from_user.id != ADMIN_ID:
        return

    text_to_send = message.text.replace(
        "/broadcast",
        "",
        1
    ).strip()

    if not text_to_send:
        return await message.answer(
            "Напиши так: /broadcast Твой текст"
        )

    status_msg = await message.answer(
        "⏳ Начинаю рассылку..."
    )

    try:
        with open(
            PREFS_FILE,
            "r",
            encoding="utf-8"
        ) as f:
            users_data = json.load(f)

    except Exception as e:
        return await status_msg.edit_text(
            f"❌ Ошибка чтения базы: {e}"
        )

    success = 0
    failed = 0

    for user_id in users_data.keys():
        if str(user_id) == str(ADMIN_ID):
            continue

        try:
            await message.bot.send_message(
                chat_id=int(user_id),
                text=text_to_send
            )

            success += 1
            await asyncio.sleep(0.05)

        except Exception as e:
            failed += 1
            logging.error(
                "Не доставлено %s: %s",
                user_id,
                e
            )

    await status_msg.edit_text(
        f"✅ Готово!\n"
        f"Доставлено: {success}\n"
        f"Не доставлено: {failed}"
    )


# ============================================================
# КНОПКИ И КОМАНДЫ БОТА
# ============================================================

@router.callback_query(F.data == "check_sub")
async def check_subscription(
    c: CallbackQuery,
    bot: Bot
):
    if not await is_subscribed(
        bot,
        c.from_user.id
    ):
        await c.answer(
            "Подписка не найдена. Подпишись на канал "
            "и попробуй ещё раз.",
            show_alert=True
        )

        if c.message:
            await c.message.answer(
                "🔒 Сначала подпишись на канал:",
                reply_markup=subscription_keyboard()
            )

        return

    await c.answer(
        "✅ Подписка подтверждена!"
    )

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
async def start(m: Message):
    user(m.from_user.id)["wait"] = "group"
    save_prefs()

    await m.answer(
        "Привет! Напиши номер своей группы, например: ИТ-121\n\n"
        "Я буду сам присылать новое расписание, "
        "как только оно появится на сайте."
    )


@router.callback_query(F.data.startswith("d:"))
async def cb_day(c: CallbackQuery):
    await c.answer()

    if not user(c.from_user.id)["group"]:
        user(c.from_user.id)["wait"] = "group"
        return await c.message.answer(
            "Сначала напиши номер группы."
        )

    await send_schedule(
        c.message,
        c.from_user.id,
        date.fromisoformat(c.data[2:])
    )


@router.callback_query(F.data == "chgroup")
async def cb_group(c: CallbackQuery):
    await c.answer()

    user(c.from_user.id)["wait"] = "group"
    save_prefs()

    await c.message.answer(
        "Напиши номер новой группы:"
    )


@router.callback_query(F.data == "full")
async def cb_full(c: CallbackQuery):
    await c.answer()

    u = user(c.from_user.id)

    d = (
        date.fromisoformat(u["date"])
        if u["date"]
        else None
    )

    await send_schedule(
        c.message,
        c.from_user.id,
        d,
        full=True
    )


@router.message(F.text)
async def text_handler(m: Message):
    u = user(m.from_user.id)
    t = m.text.strip()

    d = parse_date(t)

    if d and u["group"]:
        return await send_schedule(
            m,
            m.from_user.id,
            d
        )

    u["group"] = t.upper()
    u["wait"] = None
    save_prefs()

    await send_schedule(
        m,
        m.from_user.id
    )


# ============================================================
# ОТСЛЕЖИВАНИЕ ИЗМЕНЕНИЙ РАСПИСАНИЯ
# ============================================================

def _same_sent(
    u: dict,
    d: date,
    sig: str
) -> bool:
    return (
        u.setdefault("sent", {}).get(d.isoformat())
        == sig
    )


def _mark_sent(
    u: dict,
    d: date,
    sig: str
):
    sent = u.setdefault("sent", {})
    sent[d.isoformat()] = sig

    for k in sorted(sent)[:-10]:
        del sent[k]


async def notify(
    bot: Bot,
    d: date,
    entry: dict,
    only_mark=False
):
    for uid, u in list(prefs.items()):
        if not u.get("group"):
            continue

        try:
            if not await is_subscribed(
                bot,
                int(uid)
            ):
                continue

            png = await cache_png(
                entry,
                u["group"]
            )

            if not png:
                continue

            sig = (
                await cache_sig(
                    entry,
                    u["group"]
                )
                or hashlib.sha1(png).hexdigest()
            )

            if _same_sent(u, d, sig):
                continue

            if not only_mark:
                await bot.send_photo(
                    int(uid),
                    BufferedInputFile(
                        png,
                        "schedule.png"
                    ),
                    caption=(
                        f"🆕 Новое расписание · "
                        f"{u['group']} · "
                        f"{d:%d.%m.%Y} "
                        f"({DAYS[d.weekday()]})"
                    )
                )

                await asyncio.sleep(0.1)

            _mark_sent(u, d, sig)

        except Exception as e:
            logging.warning(
                "send to %s failed: %s",
                uid,
                e
            )

    save_prefs()


async def watcher(bot: Bot):
    seen = {}
    first = True

    while True:
        try:
            _links["t"] = 0
            links = await get_links()

            for d, url in sorted(links.items()):
                if d < date.today() - timedelta(days=1):
                    continue

                entry = await ensure(
                    url,
                    max_age=0
                )

                if not entry:
                    continue

                if seen.get(url) != entry["sha"]:
                    seen[url] = entry["sha"]

                    await notify(
                        bot,
                        d,
                        entry,
                        only_mark=first
                    )

            if links:
                first = False

        except Exception as e:
            logging.warning(
                "watcher error: %s",
                e
            )

        await asyncio.sleep(CHECK_EVERY)


async def cleanup_loop():
    while True:
        await asyncio.sleep(3600)

        try:
            now = time.time()
            actual = {
                e["sha"]
                for e in _pdfs.values()
            }

            if not os.path.exists(CACHE_DIR):
                continue

            for name in os.listdir(CACHE_DIR):
                d = os.path.join(
                    CACHE_DIR,
                    name
                )

                if not os.path.isdir(d):
                    continue

                marker = os.path.join(
                    d,
                    ".ok"
                )

                age = now - (
                    os.path.getmtime(marker)
                    if os.path.exists(marker)
                    else os.path.getmtime(d)
                )

                if (
                    age > CACHE_TTL
                    or (
                        name not in actual
                        and not name.endswith(".tmp")
                    )
                ):
                    shutil.rmtree(
                        d,
                        ignore_errors=True
                    )

                    logging.info(
                        "cache removed: %s",
                        name[:8]
                    )

            for e in list(_pdfs.values()):
                await build_cache(
                    e["sha"],
                    e["data"]
                )

        except Exception as e:
            logging.warning(
                "cleanup error: %s",
                e
            )


# ============================================================
# РАСПОЗНАВАНИЕ РАСПИСАНИЯ ДЛЯ ВИДЖЕТА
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

    with open(
        meta_path,
        encoding="utf-8"
    ) as f:
        meta = json.load(f)

    image = Image.open(
        io.BytesIO(png)
    ).convert("L")

    image = ImageOps.autocontrast(image)

    ocr = pytesseract.image_to_data(
        image,
        lang="rus+eng",
        config="--oem 3 --psm 6",
        output_type=pytesseract.Output.DICT
    )

    left_width = int(meta["left_width"])

    # Каждая строка OCR хранится отдельно.
    lines = {}

    for i, raw in enumerate(ocr["text"]):
        word = raw.strip()

        if not word:
            continue

        try:
            confidence = float(ocr["conf"][i])
        except (ValueError, TypeError):
            continue

        if confidence < 20:
            continue

        x = int(ocr["left"][i])
        y = int(ocr["top"][i])
        h = int(ocr["height"][i])

        line_key = (
            ocr["block_num"][i],
            ocr["par_num"][i],
            ocr["line_num"][i]
        )

        row = lines.setdefault(
            line_key,
            {
                "y": [],
                "left": [],
                "right": []
            }
        )

        row["y"].append(y + h / 2)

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

    time_rows.sort(
        key=lambda item: item[0]
    )

    # Две временные строки — одна пара.
    pairs = []

    for i in range(0, len(time_rows) - 1, 2):
        first = time_rows[i]
        second = time_rows[i + 1]

        pairs.append({
            "center": (
                first[0] + second[0]
            ) / 2,
            "time": (
                first[1] + " | " + second[1]
            ),
            "lines": []
        })

    if not pairs:
        raise RuntimeError(
            "Не удалось распознать время занятий."
        )

    # Текст правой колонки прикрепляем к ближайшей паре.
    for row in lines.values():
        if not row["right"]:
            continue

        y = sum(row["y"]) / len(row["y"])
        text = " ".join(row["right"]).strip()

        if not text:
            continue

        nearest = min(
            pairs,
            key=lambda pair: abs(
                pair["center"] - y
            )
        )

        nearest["lines"].append(
            (y, text)
        )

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
                line = teacher_re.sub(
                    "",
                    line
                ).strip()

            room_match = room_re.search(line)

            if room_match:
                room = room_match.group(0).strip()
                line = room_re.sub(
                    "",
                    line
                ).strip()

            line = re.sub(
                r"\s+",
                " ",
                line
            ).strip()

            if line:
                subject_parts.append(line)

        subject = re.sub(
            r"\s+",
            " ",
            " ".join(subject_parts)
        ).strip()

        # Не отправляем пустые ячейки как отдельные пары.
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
    group = request.query.get(
        "group",
        ""
    ).strip()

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
                    {"error": "Неверный формат даты. Используй ГГГГ-ММ-ДД"},
                    status=400
                )

        if target:
            if target not in links:
                available = ", ".join(
                    d.isoformat()
                    for d in sorted(links)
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

            d = target

        else:
            d = default_date(links)

        if not d:
            return web.json_response(
                {"error": "Не найдена дата расписания"},
                status=404
            )

        entry = await ensure(links[d])

        if not entry:
            return web.json_response(
                {"error": "Не удалось скачать PDF"},
                status=500
            )

        png = await cache_png(
            entry,
            group
        )

        if not png:
            return web.json_response(
                {
                    "error": (
                        f"Группа {group} не найдена "
                        f"на {d:%d.%m}"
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
            "date": d.strftime("%d.%m.%Y"),
            "schedule": schedule,
            "raw_text": ""
        })

    except Exception as e:
        logging.exception(
            "Widget parsing failed"
        )

        return web.json_response(
            {"error": str(e)},
            status=500
        )


# ============================================================
# HEALTH CHECK И ЗАПУСК
# ============================================================

async def health(request):
    return web.Response(text="ok")


async def main():
    shutil.rmtree(
        CACHE_DIR,
        ignore_errors=True
    )

    os.makedirs(
        CACHE_DIR,
        exist_ok=True
    )

    app = web.Application()

    app.router.add_get(
        "/",
        health
    )

    app.router.add_get(
        "/api/widget",
        get_widget_image
    )

    runner = web.AppRunner(app)
    await runner.setup()

    await web.TCPSite(
        runner,
        "0.0.0.0",
        int(os.environ.get("PORT", 10000))
    ).start()

    bot = Bot(
        os.environ["BOT_TOKEN"]
    )

    dp = Dispatcher()
    dp.include_router(router)

    dp.message.outer_middleware(
        SubscriptionMiddleware()
    )

    dp.callback_query.outer_middleware(
        SubscriptionMiddleware()
    )

    await bot.delete_webhook(
        drop_pending_updates=True
    )

    tasks = [
        asyncio.create_task(
            watcher(bot)
        ),
        asyncio.create_task(
            cleanup_loop()
        )
    ]

    try:
        await dp.start_polling(bot)

    finally:
        for task in tasks:
            task.cancel()

        await bot.session.close()
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
