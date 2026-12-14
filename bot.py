import asyncio
import html
import io
import os
import re
from typing import Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

import aiohttp
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

# ================= НАСТРОЙКИ =================
BOT_TOKEN = os.getenv("BOT_TOKEN", "ВСТАВЬ_СЮДА_ТОКЕН_БОТА")
ADMIN_CHAT_ID = int(os.getenv("ADMIN_CHAT_ID", "123456789"))

MAX_COOKIES_PER_BATCH = int(os.getenv("MAX_COOKIES_PER_BATCH", "10"))
MIN_LOOT_USD = float(os.getenv("MIN_LOOT_USD", "10.0"))
# Опционально: URL внешнего парсера инвентаря (POST {cookie, game, user_id} -> {usd, summary})
STARPETS_CHECKER_API = os.getenv("STARPETS_CHECKER_API", "").strip()

# Токены для автосоздания чеков по команде "@send <сумма> <валюта>" / "@xrocket <сумма> <валюта>"
CRYPTO_PAY_TOKEN = os.getenv("CRYPTO_PAY_TOKEN", "").strip()
XROCKET_API_KEY = os.getenv("XROCKET_API_KEY", "").strip()

COOKIE_PREFIX = "_|WARNING:-DO-NOT-SHARE-THIS.--"
MAX_TXT_SIZE_BYTES = 5 * 1024 * 1024  # 5 МБ

GAME_PLACES = {
    "Adopt Me": {"place_id": 920587237, "aliases": ["adopt me"]},
    "MM2": {"place_id": 142823291, "aliases": ["murder mystery 2", "mm2"]},
}

ASSET_ALIASES = {
    "UDST": "USDT",
    "USTD": "USDT",
    "USDT": "USDT",
    "TON": "TON",
    "TONCOIN": "TON",
    "BTC": "BTC",
    "ETH": "ETH",
    "LTC": "LTC",
    "TRX": "TRX",
    "BNB": "BNB",
    "USDC": "USDC",
}

CRYPTOBOT_BOTS = {"send", "cryptobot", "cryptotestnetbot"}
XROCKET_BOTS = {"xrocket", "tonrocketbot", "xrocketbot"}
# =============================================

bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()
router = Router()
dp.include_router(router)

order_counter = 0
active_orders: Dict[int, dict] = {}
universe_cache: Dict[int, Optional[int]] = {}
# Ожидающие редактирования инлайн-чеки от @send / @xrocket: (chat_id, message_id) -> данные выплаты
pending_inline_checks: Dict[Tuple[int, int], dict] = {}


class SellStates(StatesGroup):
    waiting_cookie = State()
    choosing_game = State()
    choosing_owner = State()
    confirming_submit = State()


class AdminPayStates(StatesGroup):
    waiting_check = State()


# ================= КЛАВИАТУРЫ =================
def main_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="💸 Сдать куки (-25% от StarPets)", callback_data="start_sell")],
            [InlineKeyboardButton(text="ℹ️ Условия и лимиты", callback_data="info")],
        ]
    )


def cancel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data="cancel")]]
    )


def game_choice_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🐾 Adopt Me", callback_data="game:Adopt Me"),
                InlineKeyboardButton(text="🔪 MM2", callback_data="game:MM2"),
            ],
            [InlineKeyboardButton(text="❌ Отмена", callback_data="cancel")],
        ]
    )


def owner_choice_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="👤 Свой аккаунт", callback_data="owner:own"),
                InlineKeyboardButton(text="👥 Чужой аккаунт", callback_data="owner:foreign"),
            ],
            [InlineKeyboardButton(text="« Назад к выбору игры", callback_data="back_to_game")],
        ]
    )


def submit_confirm_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"✅ Подтверждаю: лута от ${MIN_LOOT_USD:.0f}+",
                    callback_data="confirm_submit",
                )
            ],
            [InlineKeyboardButton(text="« Назад", callback_data="back_to_owner")],
            [InlineKeyboardButton(text="❌ Отмена", callback_data="cancel")],
        ]
    )


def admin_order_kb(user_id: int, order_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="💳 Чек Crypto Bot",
                    callback_data=f"admin_pay:CryptoBot:{user_id}:{order_id}",
                ),
                InlineKeyboardButton(
                    text="🚀 Чек xRocket",
                    callback_data=f"admin_pay:xRocket:{user_id}:{order_id}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🚫 Отклонить заявку",
                    callback_data=f"admin_reject:{user_id}:{order_id}",
                )
            ],
        ]
    )


def admin_cancel_pay_kb(order_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="❌ Отмена выдачи чека", callback_data=f"admin_pay_cancel:{order_id}")]
        ]
    )


# ================= ИЗВЛЕЧЕНИЕ КУКОВ =================
def extract_all_roblox_cookies(text: str) -> List[str]:
    if not text:
        return []
    found: List[str] = []
    seen = set()

    for line in text.replace("\x00", "").splitlines():
        cleaned = line.strip()
        if not cleaned:
            continue
        idx = cleaned.find(COOKIE_PREFIX)
        if idx == -1:
            continue
        candidate = re.split(r'[\s"\'<>]+', cleaned[idx:])[0].strip()
        if len(candidate) >= 100 and candidate not in seen:
            seen.add(candidate)
            found.append(candidate)

    return found


# ================= ПРОВЕРКА КУКА И СТАТИСТИКИ ROBLOX =================
async def get_universe_id(session: aiohttp.ClientSession, place_id: int) -> Optional[int]:
    if place_id in universe_cache:
        return universe_cache[place_id]
    try:
        async with session.get(f"https://apis.roblox.com/universes/v1/places/{place_id}/universe") as resp:
            if resp.status == 200:
                data = await resp.json()
                uid = data.get("universeId")
                universe_cache[place_id] = int(uid) if uid else None
                return universe_cache[place_id]
    except Exception:
        pass
    universe_cache[place_id] = None
    return None


async def fetch_robux(session: aiohttp.ClientSession, user_id: int) -> int:
    try:
        async with session.get(f"https://economy.roblox.com/v1/users/{user_id}/currency") as resp:
            if resp.status == 200:
                data = await resp.json()
                return int(data.get("robux", 0))
    except Exception:
        pass
    return 0


async def fetch_yearly_purchases(session: aiohttp.ClientSession, user_id: int) -> int:
    try:
        url = (
            f"https://economy.roblox.com/v2/users/{user_id}/transaction-totals"
            "?timeFrame=Year&transactionType=summary"
        )
        async with session.get(url) as resp:
            if resp.status == 200:
                data = await resp.json()
                return abs(int(data.get("purchasesTotal") or 0))
    except Exception:
        pass
    return 0


async def fetch_game_donate(
    session: aiohttp.ClientSession,
    user_id: int,
    place_id: int,
    universe_id: Optional[int],
    aliases: List[str],
) -> int:
    total = 0
    cursor = ""
    for _ in range(2):
        url = (
            f"https://economy.roblox.com/v2/users/{user_id}/transactions"
            f"?transactionType=Purchase&limit=100"
            + (f"&cursor={cursor}" if cursor else "")
        )
        try:
            async with session.get(url) as resp:
                if resp.status != 200:
                    break
                tx_json = await resp.json()
        except Exception:
            break

        for tx in tx_json.get("data", []):
            amount = abs(int((tx.get("currency") or {}).get("amount") or 0))
            if not amount:
                continue
            details = tx.get("details") or {}
            place_info = details.get("place") or {}
            tx_place_id = int(place_info.get("placeId") or 0)
            tx_universe_id = int(place_info.get("universeId") or 0)
            desc = f"{tx.get('description', '')} {details.get('name', '')}".lower()

            if (
                tx_place_id == place_id
                or (universe_id and tx_universe_id == universe_id)
                or any(alias in desc for alias in aliases)
            ):
                total += amount

        cursor = tx_json.get("nextPageCursor") or ""
        if not cursor:
            break
    return total


async def fetch_game_badges_count(
    session: aiohttp.ClientSession,
    user_id: int,
    place_id: int,
    universe_id: Optional[int],
) -> int:
    count = 0
    cursor = ""
    for _ in range(2):
        url = (
            f"https://badges.roblox.com/v1/users/{user_id}/badges"
            f"?limit=100&sortOrder=Desc"
            + (f"&cursor={cursor}" if cursor else "")
        )
        try:
            async with session.get(url) as resp:
                if resp.status != 200:
                    break
                b_json = await resp.json()
        except Exception:
            break

        for badge in b_json.get("data", []):
            awarder_id = int((badge.get("awarder") or {}).get("id") or 0)
            if awarder_id == place_id or (universe_id and awarder_id == universe_id):
                count += 1

        cursor = b_json.get("nextPageCursor") or ""
        if not cursor:
            break
    return count


async def check_roblox_cookie(cookie: str, game: str) -> Tuple[bool, dict, str]:
    headers = {
        "Cookie": f".ROBLOSECURITY={cookie}",
        "User-Agent": "Mozilla/5.0",
    }
    timeout = aiohttp.ClientTimeout(total=15)

    try:
        async with aiohttp.ClientSession(headers=headers, timeout=timeout) as session:
            async with session.get("https://users.roblox.com/v1/users/authenticated") as resp:
                if resp.status != 200:
                    return False, {}, "Невалидный кук или устаревшая сессия"
                user_data = await resp.json()

            user_id = user_data.get("id")
            username = user_data.get("name", "Unknown")
            if not user_id:
                return False, {}, "Не удалось получить профиль Roblox"

            game_cfg = GAME_PLACES.get(game, {"place_id": 0, "aliases": []})
            place_id = game_cfg["place_id"]
            aliases = game_cfg["aliases"]
            universe_id = await get_universe_id(session, place_id) if place_id else None

            robux, yearly_spend, game_donate, game_badges = await asyncio.gather(
                fetch_robux(session, user_id),
                fetch_yearly_purchases(session, user_id),
                fetch_game_donate(session, user_id, place_id, universe_id, aliases),
                fetch_game_badges_count(session, user_id, place_id, universe_id),
            )

            ext_usd: Optional[float] = None
            ext_summary = ""
            if STARPETS_CHECKER_API:
                try:
                    async with session.post(
                        STARPETS_CHECKER_API,
                        json={"cookie": cookie, "game": game, "user_id": user_id},
                        headers={"Content-Type": "application/json"},
                    ) as ext_resp:
                        if ext_resp.status == 200:
                            ext_data = await ext_resp.json()
                            ext_usd = float(ext_data.get("usd", 0.0))
                            ext_summary = str(ext_data.get("summary", ""))
                except Exception:
                    pass

            profile = {
                "cookie": cookie,
                "user_id": user_id,
                "username": username,
                "robux": robux,
                "yearly_spend": yearly_spend,
                "game_donate": game_donate,
                "game_badges": game_badges,
                "ext_usd": ext_usd,
                "ext_summary": ext_summary,
            }

            if ext_usd is not None and ext_usd < MIN_LOOT_USD:
                return (
                    False,
                    profile,
                    f"Лут оценён в ${ext_usd:.2f} (минимум ${MIN_LOOT_USD:.2f} по StarPets)",
                )

            return True, profile, ""
    except Exception:
        return False, {}, "Ошибка подключения к API Roblox"


# ================= СОЗДАНИЕ / ПАРСИНГ ЧЕКОВ =================
def parse_moderator_check_command(text: str) -> Optional[Tuple[str, str, str]]:
    """
    Принимает любую положительную сумму и валюту:
    @send 15.5 usdt | @send 100 udst | @send 42 | @xrocket 3,25 ton
    """
    if not text:
        return None
    match = re.fullmatch(
        r"@(send|cryptobot|xrocket)\s+(\d+(?:[.,]\d+)?)(?:\s+([a-zA-Z]{2,10}))?",
        text.strip(),
        flags=re.IGNORECASE,
    )
    if not match:
        return None

    cmd = match.group(1).lower()
    raw_amount = match.group(2).replace(",", ".")
    raw_asset = (match.group(3) or "USDT").upper()

    try:
        amount_val = float(raw_amount)
        if amount_val <= 0:
            return None
    except ValueError:
        return None

    amount_str = f"{amount_val:.8f}".rstrip("0").rstrip(".")
    asset = ASSET_ALIASES.get(raw_asset, raw_asset)
    provider = "xRocket" if cmd == "xrocket" else "CryptoBot"
    return provider, amount_str, asset


def _is_expected_inline_bot(message: Message, expected_provider: str) -> bool:
    if not message.via_bot or not message.via_bot.username:
        return False
    uname = message.via_bot.username.lower()
    if expected_provider == "CryptoBot":
        return uname in CRYPTOBOT_BOTS
    if expected_provider == "xRocket":
        return uname in XROCKET_BOTS
    return False


def _is_valid_check_url(url: str, expected_provider: str) -> bool:
    """
    Строго проверяет, что URL — именно ссылка активации чека (с ?start= или ?startapp=),
    а не ссылка на новостной канал вроде t.me/CryptoBotRU.
    """
    if not url:
        return False
    try:
        parsed = urlparse(url.strip())
    except Exception:
        return False

    scheme = parsed.scheme.lower()
    host = parsed.netloc.lower()
    path_parts = [p.lower() for p in parsed.path.split("/") if p]
    qs = parse_qs(parsed.query)

    allowed_bots = CRYPTOBOT_BOTS if expected_provider == "CryptoBot" else XROCKET_BOTS
    has_check_param = bool(qs.get("start") or qs.get("startapp"))

    # Обычные ссылки https://t.me/send?start=CQ... или https://t.me/send/app?startapp=...
    if scheme in ("http", "https") and host in ("t.me", "telegram.me", "telegram.dog"):
        if not path_parts:
            return False
        bot_username = path_parts[0]
        if bot_username not in allowed_bots:
            return False
        return has_check_param

    # Диплинки tg://resolve?domain=send&start=CQ...
    if scheme == "tg" and host == "resolve":
        domains = [d.lower() for d in qs.get("domain", [])]
        if any(d in allowed_bots for d in domains) and has_check_param:
            return True

    return False


def extract_inline_check_url(message: Message, expected_provider: str) -> Optional[str]:
    """
    Ищет настоящую ссылку активации чека ТОЛЬКО в кнопках (и при необходимости в URL-сущностях,
    строго проходящих _is_valid_check_url). Ссылки на каналы (t.me/CryptoBotRU) игнорируются.
    """
    if message.reply_markup and message.reply_markup.inline_keyboard:
        for row in message.reply_markup.inline_keyboard:
            for btn in row:
                btn_url = (btn.url or (btn.web_app.url if btn.web_app else "") or "").strip()
                if _is_valid_check_url(btn_url, expected_provider):
                    return btn_url

    text_sources = [
        (message.text or "", message.entities or []),
        (message.caption or "", message.caption_entities or []),
    ]
    for src_text, entities in text_sources:
        for ent in entities:
            cand_url = ""
            if ent.type == "text_link" and ent.url:
                cand_url = ent.url.strip()
            elif ent.type == "url":
                cand_url = src_text[ent.offset : ent.offset + ent.length].strip()
            if _is_valid_check_url(cand_url, expected_provider):
                return cand_url

    return None


def extract_inline_check_amount(message: Message) -> str:
    raw = (message.text or message.caption or "").strip()
    match = re.search(
        r"(\d+(?:[.,]\d+)?)\s*(USDT|TON|BTC|ETH|LTC|TRX|BNB|USDC)",
        raw,
        flags=re.IGNORECASE,
    )
    if match:
        return f"{match.group(1).replace(',', '.')} {match.group(2).upper()}"
    return ""


async def create_cryptobot_check(amount_str: str, asset: str, pin_user_id: int) -> Tuple[Optional[str], str]:
    if not CRYPTO_PAY_TOKEN:
        return (
            None,
            "Не задан CRYPTO_PAY_TOKEN в переменных окружения Bothost. "
            "Добавьте токен из @CryptoBot (Crypto Pay → My Apps) или выберите всплывающий инлайн-чек после ввода @send <сумма> <валюта>.",
        )
    url = "https://pay.crypt.bot/api/createCheck"
    headers = {"Crypto-Pay-API-Token": CRYPTO_PAY_TOKEN}
    payload = {
        "asset": asset,
        "amount": amount_str,
        "pin_to_user_id": pin_user_id,
    }
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12)) as session:
            async with session.post(url, headers=headers, json=payload) as resp:
                data = await resp.json()
                if data.get("ok") and data.get("result", {}).get("bot_check_url"):
                    return data["result"]["bot_check_url"], ""
                err = (data.get("error") or {}).get("name") or str(data)
                return None, f"Crypto Bot API ошибка: {err}"
    except Exception as exc:
        return None, f"Ошибка запроса к Crypto Bot API: {exc}"


async def create_xrocket_check(amount_str: str, asset: str) -> Tuple[Optional[str], str]:
    if not XROCKET_API_KEY:
        return (
            None,
            "Не задан XROCKET_API_KEY в переменных окружения Bothost. "
            "Добавьте ключ из @xrocket (Rocket Pay) или выберите всплывающий инлайн-чек после ввода @xrocket <сумма> <валюта>.",
        )
    currency = "TONCOIN" if asset == "TON" else asset
    url = "https://pay.xrocket.tg/multi-cheque"
    headers = {"Rocket-Pay-Key": XROCKET_API_KEY}
    payload = {
        "currency": currency,
        "chequePerUser": float(amount_str),
        "usersNumber": 1,
        "refProgram": 0,
        "sendNotifications": True,
        "enableCaptcha": False,
    }
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12)) as session:
            async with session.post(url, headers=headers, json=payload) as resp:
                data = await resp.json()
                link = (data.get("data") or {}).get("link")
                if data.get("success") and link:
                    return link, ""
                return None, f"xRocket API ошибка: {data.get('message') or data}"
    except Exception as exc:
        return None, f"Ошибка запроса к xRocket API: {exc}"


def clear_pending_inline_for_order(order_id: int):
    stale_keys = [k for k, v in pending_inline_checks.items() if v.get("order_id") == order_id]
    for k in stale_keys:
        pending_inline_checks.pop(k, None)


# ================= ХЭНДЛЕРЫ ПОЛЬЗОВАТЕЛЯ =================
@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    welcome_text = (
        "👋 <b>Добро пожаловать в бота по скупке Adopt Me и MM2!</b>\n\n"
        "📉 <b>Курс скупки:</b> <code>-25%</code> от цены на сайте <b>StarPets</b>.\n"
        f"💰 <b>Минимальная сумма лута:</b> на каждом аккаунте должно быть лута <b>больше чем на ${MIN_LOOT_USD:.0f}</b> по StarPets (пустые и дешёвые куки отклоняются).\n"
        f"📄 <b>Лимит загрузки:</b> можно отправить один кук текстом или <b>.TXT файл</b> — максимум <b>{MAX_COOKIES_PER_BATCH} куков</b> в одном файле.\n\n"
        "⚡ <b>Моментальная выплата:</b> после передачи куки вы получаете свои деньги "
        "<b>сразу после подсчёта модерацией</b> — ждать продажи на сайте StarPets <b>не нужно</b>!\n"
        "💳 Выплаты приходят чеком <b>Crypto Bot</b> или <b>xRocket</b> прямо сюда."
    )
    await message.answer(welcome_text, reply_markup=main_menu_kb())


@router.callback_query(F.data == "info")
async def cb_info(callback: CallbackQuery):
    text = (
        "📌 <b>Условия и порядок скупки:</b>\n\n"
        f"1️⃣ Отправляете кук текстом или <b>.TXT файл</b> (максимум <b>{MAX_COOKIES_PER_BATCH} куков</b> в одном файле).\n"
        f"2️⃣ <b>Важно:</b> на каждом отправленном аккаунте должно быть лута <b>больше чем на ${MIN_LOOT_USD:.0f}</b> по ценам StarPets. Аккаунты с лутом меньше ${MIN_LOOT_USD:.0f} не скупаются и отклоняются.\n"
        "3️⃣ Выбираете игру (<b>Adopt Me</b> или <b>MM2</b>) и тип аккаунта.\n"
        "4️⃣ Модерация проверяет инвентарь, считает сумму по <b>StarPets -25%</b> и сразу отправляет чек <b>Crypto Bot</b> или <b>xRocket</b>.\n\n"
        "⏳ <b>Ждать продажи вещей на StarPets не нужно</b> — выплата сразу после подсчёта!"
    )
    await callback.message.edit_text(text, reply_markup=main_menu_kb())
    await callback.answer()


@router.callback_query(F.data == "cancel")
async def cb_cancel(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.edit_text("❌ Действие отменено.", reply_markup=main_menu_kb())
    await callback.answer()


@router.callback_query(F.data == "start_sell")
async def cb_start_sell(callback: CallbackQuery, state: FSMContext):
    await state.set_state(SellStates.waiting_cookie)
    await callback.message.edit_text(
        f"🔑 <b>Отправьте кук текстом или прикрепите .TXT файл (максимум {MAX_COOKIES_PER_BATCH} куков в одном файле).</b>\n\n"
        f"⚠️ <b>ОБЯЗАТЕЛЬНОЕ УСЛОВИЕ:</b>\n"
        f"На каждом куке должно быть лута <b>больше чем на ${MIN_LOOT_USD:.0f}</b> по ценам <b>StarPets</b>! "
        f"Не отправляйте пустые аккаунты или инвентари дешевле ${MIN_LOOT_USD:.0f} — они будут отклонены.\n\n"
        "Формат кука:\n"
        "<code>_|WARNING:-DO-NOT-SHARE-THIS.--...</code>\n\n"
        "⚡ Деньги выплачиваются <b>сразу после подсчёта модерацией</b> — ждать продажи на StarPets не нужно.",
        reply_markup=cancel_kb(),
    )
    await callback.answer()


async def receive_cookies_batch(message: Message, state: FSMContext, cookies: List[str]):
    if not cookies:
        await message.answer(
            "⚠️ Не найдено ни одного кука в формате:\n"
            "<code>_|WARNING:-DO-NOT-SHARE-THIS.--...</code>",
            reply_markup=cancel_kb(),
        )
        return

    if len(cookies) > MAX_COOKIES_PER_BATCH:
        await message.answer(
            f"🚫 <b>Превышен лимит куков!</b>\n\n"
            f"В вашем сообщении/файле найдено: <b>{len(cookies)} куков</b>.\n"
            f"За один раз можно загрузить <b>максимум {MAX_COOKIES_PER_BATCH} куков</b> в одном .TXT файле.\n\n"
            f"Оставьте до {MAX_COOKIES_PER_BATCH} куков (на каждом лута <b>от ${MIN_LOOT_USD:.0f}+</b> по StarPets) и отправьте файл снова.",
            reply_markup=cancel_kb(),
        )
        return

    await state.update_data(cookies=cookies)
    await state.set_state(SellStates.choosing_game)
    await message.answer(
        f"📥 Загружено куков: <b>{len(cookies)} из {MAX_COOKIES_PER_BATCH}</b>\n"
        f"💰 Напоминание: на каждом куке должно быть лута <b>больше ${MIN_LOOT_USD:.0f}</b> по StarPets.\n\n"
        "🎮 <b>Выберите игру для скупки (-25% от StarPets):</b>",
        reply_markup=game_choice_kb(),
    )


@router.message(F.document)
async def handle_txt_document(message: Message, state: FSMContext):
    if message.chat.id == ADMIN_CHAT_ID:
        return
    current_state = await state.get_state()
    if current_state and current_state.startswith("AdminPayStates"):
        return

    doc = message.document
    filename = (doc.file_name or "").lower()
    mime = (doc.mime_type or "").lower()

    if not (filename.endswith(".txt") or mime == "text/plain"):
        if current_state == SellStates.waiting_cookie.state:
            await message.answer(
                f"⚠️ Отправьте именно текстовый файл <b>.txt</b> (максимум {MAX_COOKIES_PER_BATCH} куков).",
                reply_markup=cancel_kb(),
            )
        return

    if doc.file_size and doc.file_size > MAX_TXT_SIZE_BYTES:
        await message.answer("⚠️ Файл слишком большой (максимум 5 МБ).", reply_markup=cancel_kb())
        return

    buf = io.BytesIO()
    await bot.download(doc, destination=buf)
    raw_bytes = buf.getvalue()

    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        text = raw_bytes.decode("cp1251", errors="ignore")

    cookies = extract_all_roblox_cookies(text)
    await receive_cookies_batch(message, state, cookies)


@router.message(SellStates.waiting_cookie, F.text)
async def handle_cookie_text_in_state(message: Message, state: FSMContext):
    cookies = extract_all_roblox_cookies(message.text or "")
    await receive_cookies_batch(message, state, cookies)


@router.message(F.text.contains(COOKIE_PREFIX))
async def handle_direct_cookie_text(message: Message, state: FSMContext):
    if message.chat.id == ADMIN_CHAT_ID:
        return
    current_state = await state.get_state()
    if current_state and current_state.startswith("AdminPayStates"):
        return
    cookies = extract_all_roblox_cookies(message.text or "")
    await receive_cookies_batch(message, state, cookies)


@router.callback_query(F.data == "back_to_game")
async def cb_back_to_game(callback: CallbackQuery, state: FSMContext):
    await state.set_state(SellStates.choosing_game)
    await callback.message.edit_text(
        "🎮 <b>Выберите игру для скупки (-25% от StarPets):</b>",
        reply_markup=game_choice_kb(),
    )
    await callback.answer()


@router.callback_query(SellStates.choosing_game, F.data.startswith("game:"))
async def cb_game_chosen(callback: CallbackQuery, state: FSMContext):
    game = callback.data.split(":", 1)[1]
    await state.update_data(game=game)
    await state.set_state(SellStates.choosing_owner)
    await callback.message.edit_text(
        f"🎮 Игра: <b>{html.escape(game)}</b>\n\n"
        "👥 <b>Укажите, чей это аккаунт (или чьи аккаунты в файле):</b>",
        reply_markup=owner_choice_kb(),
    )
    await callback.answer()


@router.callback_query(F.data == "back_to_owner")
async def cb_back_to_owner(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    game = data.get("game", "Не выбрана")
    await state.set_state(SellStates.choosing_owner)
    await callback.message.edit_text(
        f"🎮 Игра: <b>{html.escape(game)}</b>\n\n"
        "👥 <b>Укажите, чей это аккаунт:</b>",
        reply_markup=owner_choice_kb(),
    )
    await callback.answer()


@router.callback_query(SellStates.choosing_owner, F.data.startswith("owner:"))
async def cb_owner_chosen(callback: CallbackQuery, state: FSMContext):
    owner_type = callback.data.split(":", 1)[1]
    await state.update_data(owner_type=owner_type)
    await state.set_state(SellStates.confirming_submit)

    data = await state.get_data()
    cookies_count = len(data.get("cookies") or [])
    game = data.get("game", "Adopt Me")

    foreign_block = ""
    if owner_type == "foreign":
        foreign_block = (
            "🚨 <b>ПРЕДУПРЕЖДЕНИЕ ПО ЧУЖОМУ АККАУНТУ:</b>\n"
            "После того как лут с кука будет забран, <b>аккаунт будет термнут</b>!\n\n"
        )

    await callback.message.edit_text(
        f"{foreign_block}"
        f"💰 <b>ПОДТВЕРЖДЕНИЕ ТРЕБОВАНИЙ ПО ЛУТУ:</b>\n"
        f"• Игра: <b>{html.escape(game)}</b>\n"
        f"• Куков к отправке: <b>{cookies_count}</b>\n\n"
        f"⚠️ Мы принимаем только аккаунты, на которых лута <b>БОЛЬШЕ ЧЕМ НА ${MIN_LOOT_USD:.0f}</b> по ценам <b>StarPets</b>.\n"
        f"Если на куке меньше ${MIN_LOOT_USD:.0f} — заявка будет отклонена модерацией.\n\n"
        "Нажмите кнопку ниже, чтобы подтвердить и отправить куки на проверку:",
        reply_markup=submit_confirm_kb(),
    )
    await callback.answer()


@router.callback_query(SellStates.confirming_submit, F.data == "confirm_submit")
async def cb_confirm_submit(callback: CallbackQuery, state: FSMContext):
    await process_batch_and_send(callback, state)


async def process_batch_and_send(callback: CallbackQuery, state: FSMContext):
    global order_counter
    data = await state.get_data()
    cookies: List[str] = data.get("cookies") or []
    game: str = data.get("game", "Adopt Me")
    owner_type: str = data.get("owner_type", "own")

    if not cookies:
        await callback.message.edit_text(
            "⚠️ Сессия истекла. Начните заново через /start.",
            reply_markup=main_menu_kb(),
        )
        await state.clear()
        await callback.answer()
        return

    await callback.answer("Проверяю куки...")
    await callback.message.edit_text(
        f"⏳ <b>Проверяю валидность куков ({len(cookies)} шт.)</b> для <b>{html.escape(game)}</b>..."
    )

    results = await asyncio.gather(*(check_roblox_cookie(c, game) for c in cookies))

    valid_profiles: List[dict] = []
    rejected_lines: List[str] = []

    for idx, (passed, profile, reject_reason) in enumerate(results, start=1):
        if passed:
            valid_profiles.append(profile)
        else:
            nick = profile.get("username") or f"Кук #{idx}"
            rejected_lines.append(f"• <b>{html.escape(str(nick))}</b>: {html.escape(reject_reason)}")

    await state.clear()

    if not valid_profiles:
        await callback.message.edit_text(
            f"❌ <b>Ни один кук не прошёл проверку ({html.escape(game)}).</b>\n\n"
            + "\n".join(rejected_lines),
            reply_markup=main_menu_kb(),
        )
        return

    order_counter += 1
    order_id = order_counter

    user = callback.from_user
    tg_username = f"@{user.username}" if user.username else "без username"
    owner_label = "Свой аккаунт" if owner_type == "own" else "Чужой аккаунт (⚠️ БУДЕТ ТЕРМНУТ)"

    only_cookies_txt = "\n".join(p["cookie"] for p in valid_profiles)
    cookie_file = BufferedInputFile(
        only_cookies_txt.encode("utf-8"),
        filename=f"order_{order_id}_{len(valid_profiles)}_cookies.txt",
    )

    accounts_lines: List[str] = []
    accepted_names: List[str] = []
    for i, p in enumerate(valid_profiles, start=1):
        rbx_name = html.escape(str(p["username"]))
        rbx_id = html.escape(str(p["user_id"]))
        accepted_names.append(f"• <b>{rbx_name}</b>")
        ext_part = f" | StarPets: <b>${p['ext_usd']:.2f}</b>" if p.get("ext_usd") is not None else ""
        accounts_lines.append(
            f"{i}. <b>{rbx_name}</b> (<code>{rbx_id}</code>) — "
            f"R$: <b>{p['robux']}</b> | Год: <b>{p['yearly_spend']} R$</b> | "
            f"{html.escape(game)}: <b>{p['game_donate']} R$</b>, бдг: <b>{p['game_badges']}</b>{ext_part}"
        )

    admin_text = (
        f"🔥 <b>НОВАЯ ЗАЯВКА НА СКУП #{order_id}</b>\n\n"
        f"👤 <b>Продавец:</b> {html.escape(user.full_name)} ({tg_username})\n"
        f"🆔 <b>TG ID:</b> <code>{user.id}</code>\n"
        f"🎮 <b>Игра:</b> {html.escape(game)} (-25% от StarPets)\n"
        f"📌 <b>Тип аккаунта:</b> {owner_label}\n"
        f"💰 <b>Заявлено продавцом:</b> лут &gt; ${MIN_LOOT_USD:.0f}\n\n"
        f"🤖 <b>Валидные аккаунты ({len(valid_profiles)} шт.):</b>\n"
        + "\n".join(accounts_lines)
        + "\n\n📄 <b>Куки находятся только в .TXT файле выше.</b>"
    )

    try:
        doc_msg = await bot.send_document(
            chat_id=ADMIN_CHAT_ID,
            document=cookie_file,
            caption=f"📄 Заявка #{order_id} — только валидные куки ({len(valid_profiles)} шт.)",
        )
        card_msg = await bot.send_message(
            chat_id=ADMIN_CHAT_ID,
            text=admin_text,
            reply_markup=admin_order_kb(user.id, order_id),
        )
        active_orders[order_id] = {
            "status": "open",
            "user_id": user.id,
            "count": len(valid_profiles),
            "usernames": [p["username"] for p in valid_profiles],
            "game": game,
            "chat_id": ADMIN_CHAT_ID,
            "card_msg_id": card_msg.message_id,
            "doc_msg_id": doc_msg.message_id,
        }
    except Exception as exc:
        await callback.message.edit_text(
            f"❌ Ошибка отправки заявки модерации: <code>{html.escape(str(exc))}</code>",
            reply_markup=main_menu_kb(),
        )
        return

    summary_parts = [
        f"✅ <b>Заявка #{order_id} передана модерации!</b>",
        f"🎮 Игра: <b>{html.escape(game)}</b>",
        f"🍪 Валидных куков в заявке: <b>{len(valid_profiles)}</b>",
        f"❌ Невалидных пропущено: <b>{len(rejected_lines)}</b>",
        "\n<b>Аккаунты в работе:</b>\n" + "\n".join(accepted_names),
        (
            f"\n⚡ Если лута больше <b>${MIN_LOOT_USD:.0f}</b> по StarPets, модератор "
            "посчитает сумму по <b>-25%</b> и сразу отправит вам чек <b>Crypto Bot</b> или <b>xRocket</b> — "
            "ждать продажи на сайте StarPets <b>не нужно</b>!"
        ),
    ]
    if rejected_lines:
        summary_parts.append("\n<b>Не прошли проверку:</b>\n" + "\n".join(rejected_lines))

    await callback.message.edit_text("\n".join(summary_parts), reply_markup=main_menu_kb())


# ================= ЗАКРЫТИЕ ЗАЯВКИ В ЧАТЕ МОДЕРАЦИИ =================
async def close_admin_order_message(order_id: int, status_text: str):
    order = active_orders.get(order_id)
    if not order:
        return

    chat_id = order["chat_id"]
    card_msg_id = order["card_msg_id"]
    doc_msg_id = order["doc_msg_id"]

    try:
        await bot.delete_message(chat_id=chat_id, message_id=doc_msg_id)
    except Exception:
        pass

    try:
        await bot.edit_message_text(
            chat_id=chat_id,
            message_id=card_msg_id,
            text=status_text,
            reply_markup=None,
        )
    except Exception:
        pass


# ================= ОТКЛОНЕНИЕ ЗАЯВКИ МОДЕРАТОРОМ =================
@router.callback_query(F.data.startswith("admin_reject:"))
async def cb_admin_reject(callback: CallbackQuery):
    _, target_user_id_str, order_id_str = callback.data.split(":")
    order_id = int(order_id_str)
    target_user_id = int(target_user_id_str)

    order = active_orders.get(order_id)
    if not order or order["status"] != "open":
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await callback.answer("Эта заявка уже закрыта.", show_alert=True)
        return

    order["status"] = "rejected"
    clear_pending_inline_for_order(order_id)

    mod_name = (
        f"@{callback.from_user.username}"
        if callback.from_user.username
        else html.escape(callback.from_user.full_name)
    )
    names_preview = html.escape(", ".join(order["usernames"]))

    await close_admin_order_message(
        order_id=order_id,
        status_text=(
            f"🚫 <b>Заявка #{order_id} отклонена</b> модератором {mod_name}.\n"
            f"Аккаунты ({order['count']} шт., {html.escape(order['game'])}): <b>{names_preview}</b>\n"
            "<i>.TXT файл с куками удалён из чата.</i>"
        ),
    )

    try:
        await bot.send_message(
            chat_id=target_user_id,
            text=(
                f"❌ Ваша заявка <b>#{order_id}</b> ({names_preview}) "
                f"была отклонена модерацией (меньше ${MIN_LOOT_USD:.0f} лута по StarPets или пустой инвентарь)."
            ),
        )
    except Exception:
        pass

    await callback.answer("Заявка отклонена, .TXT с куками удалён")


# ================= ВЫПЛАТА ЧЕКА МОДЕРАТОРОМ (НА ЛЮБУЮ СУММУ) =================
async def deliver_check_and_close(
    order_id: int,
    target_user_id: int,
    provider: str,
    check_url: str,
    amount_label: str,
    mod_name: str,
    state: Optional[FSMContext] = None,
) -> bool:
    order = active_orders.get(order_id)
    if not order or order["status"] != "open":
        if state:
            await state.clear()
        return False

    provider_name = "Crypto Bot" if provider == "CryptoBot" else "xRocket"
    amount_line = f"\n💰 <b>Сумма:</b> {html.escape(amount_label)}" if amount_label else ""
    user_text = (
        f"🎉 <b>Подсчёт завершён! Вам пришёл чек по заявке #{order_id}</b>\n\n"
        f"💳 <b>Платёжная система:</b> {provider_name}{amount_line}\n\n"
        "⚡ Вы получили оплату сразу после подсчёта модерацией, "
        "не дожидаясь продажи вещей на StarPets.\n"
        "Нажмите кнопку ниже, чтобы забрать деньги:"
    )
    claim_kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"💰 Забрать чек ({provider_name})", url=check_url)]
        ]
    )

    try:
        await bot.send_message(chat_id=target_user_id, text=user_text, reply_markup=claim_kb)
    except Exception as exc:
        await bot.send_message(
            chat_id=ADMIN_CHAT_ID,
            text=f"❌ Не удалось отправить чек пользователю <code>{target_user_id}</code>: <code>{html.escape(str(exc))}</code>",
        )
        return False

    order["status"] = "paid"
    clear_pending_inline_for_order(order_id)

    names_preview = html.escape(", ".join(order["usernames"]))
    await close_admin_order_message(
        order_id=order_id,
        status_text=(
            f"✅ <b>Заявка #{order_id} оплачена</b> ({provider_name} {amount_label}) модератором {mod_name}.\n"
            f"Аккаунты ({order['count']} шт., {html.escape(order['game'])}): <b>{names_preview}</b>\n"
            "<i>.TXT файл с куками удалён из чата.</i>"
        ),
    )

    await bot.send_message(
        chat_id=ADMIN_CHAT_ID,
        text=f"✅ Чек <b>{provider_name}</b> {html.escape(amount_label)} по заявке <b>#{order_id}</b> отправлен пользователю <code>{target_user_id}</code>!",
    )
    if state:
        await state.clear()
    return True


@router.callback_query(F.data.startswith("admin_pay:"))
async def cb_admin_pay_start(callback: CallbackQuery, state: FSMContext):
    _, provider, target_user_id_str, order_id_str = callback.data.split(":")
    order_id = int(order_id_str)
    target_user_id = int(target_user_id_str)

    order = active_orders.get(order_id)
    if not order or order["status"] != "open":
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await callback.answer("Заявка уже закрыта или оплачена.", show_alert=True)
        return

    await state.set_state(AdminPayStates.waiting_check)
    await state.update_data(
        provider=provider,
        target_user_id=target_user_id,
        order_id=order_id,
    )

    cmd_prefix = "@send" if provider == "CryptoBot" else "@xrocket"
    provider_name = "Crypto Bot" if provider == "CryptoBot" else "xRocket"

    await callback.message.reply(
        f"💸 <b>Выплата по заявке #{order_id} через {provider_name}</b>\n"
        f"Получатель: <code>{target_user_id}</code>\n\n"
        f"Отправьте чек на <b>любую сумму</b> в формате: <code>{cmd_prefix} &lt;сумма&gt; &lt;валюта&gt;</code>\n"
        f"Примеры: <code>{cmd_prefix} 12.5 usdt</code> · <code>{cmd_prefix} 45 usdt</code> · <code>{cmd_prefix} 3.2 ton</code>\n"
        "<i>(можно отправить текстом для автосоздания через API или выбрать всплывающий инлайн-чек Telegram)</i>.",
        reply_markup=admin_cancel_pay_kb(order_id),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("admin_pay_cancel:"))
async def cb_admin_pay_cancel(callback: CallbackQuery, state: FSMContext):
    order_id = int(callback.data.split(":", 1)[1])
    clear_pending_inline_for_order(order_id)
    await state.clear()
    await callback.message.edit_text("❌ Выдача чека отменена.")
    await callback.answer()


@router.message(AdminPayStates.waiting_check)
async def process_admin_check(message: Message, state: FSMContext):
    data = await state.get_data()
    expected_provider: str = data.get("provider", "CryptoBot")
    target_user_id: int = data["target_user_id"]
    order_id: int = data["order_id"]

    order = active_orders.get(order_id)
    if not order or order["status"] != "open":
        await state.clear()
        await message.reply("⚠️ Эта заявка уже закрыта.")
        return

    provider_name = "Crypto Bot" if expected_provider == "CryptoBot" else "xRocket"
    cmd_prefix = "@send" if expected_provider == "CryptoBot" else "@xrocket"
    mod_name = (
        f"@{message.from_user.username}"
        if message.from_user and message.from_user.username
        else html.escape(message.from_user.full_name if message.from_user else "Модератор")
    )

    # 1. Проверяем, есть ли уже готовая ссылка активации чека (?start= / ?startapp=)
    inline_url = extract_inline_check_url(message, expected_provider)
    if inline_url:
        amount_label = extract_inline_check_amount(message)
        try:
            await message.delete()
        except Exception:
            pass
        await deliver_check_and_close(
            order_id=order_id,
            target_user_id=target_user_id,
            provider=expected_provider,
            check_url=inline_url,
            amount_label=amount_label,
            mod_name=mod_name,
            state=state,
        )
        return

    # 2. Если сообщение отправлено через @send / @xrocket, но кнопка ещё грузится —
    #    не трогаем сообщение и ждём его редактирования (edited_message)
    if _is_expected_inline_bot(message, expected_provider):
        pending_inline_checks[(message.chat.id, message.message_id)] = {
            "order_id": order_id,
            "target_user_id": target_user_id,
            "provider": expected_provider,
            "mod_name": mod_name,
            "state": state,
        }
        return

    if message.via_bot:
        await message.reply(
            f"⚠️ Вы выбрали выплату через <b>{provider_name}</b>, а чек отправлен через @{html.escape(message.via_bot.username or 'другого бота')}.",
            reply_markup=admin_cancel_pay_kb(order_id),
        )
        return

    # 3. Обычный текст в формате "@send 15.5 usdt" / "@xrocket 3 ton" (автосоздание через API)
    parsed = parse_moderator_check_command(message.text or "")
    if not parsed:
        await message.reply(
            f"⚠️ Неверный формат! Введите любую сумму строго в формате:\n"
            f"<code>{cmd_prefix} &lt;сумма&gt; &lt;валюта&gt;</code> (например: <code>{cmd_prefix} 15.5 usdt</code>)",
            reply_markup=admin_cancel_pay_kb(order_id),
        )
        return

    cmd_provider, amount_str, asset = parsed
    if cmd_provider != expected_provider:
        await message.reply(
            f"⚠️ Вы выбрали выплату через <b>{provider_name}</b>. Используйте: <code>{cmd_prefix} &lt;сумма&gt; &lt;валюта&gt;</code>",
            reply_markup=admin_cancel_pay_kb(order_id),
        )
        return

    amount_label = f"{amount_str} {asset}"
    if expected_provider == "CryptoBot":
        check_url, err = await create_cryptobot_check(amount_str, asset, target_user_id)
    else:
        check_url, err = await create_xrocket_check(amount_str, asset)

    if not check_url:
        await message.reply(
            f"❌ {html.escape(err)}",
            reply_markup=admin_cancel_pay_kb(order_id),
        )
        return

    await deliver_check_and_close(
        order_id=order_id,
        target_user_id=target_user_id,
        provider=expected_provider,
        check_url=check_url,
        amount_label=amount_label,
        mod_name=mod_name,
        state=state,
    )


@router.edited_message()
async def process_edited_inline_check(message: Message):
    """
    Ловит момент, когда @send / @xrocket дописывает в инлайн-сообщение настоящую кнопку с ?start=CQ...
    """
    key = (message.chat.id, message.message_id)
    pending = pending_inline_checks.get(key)
    if not pending:
        return

    expected_provider: str = pending["provider"]
    check_url = extract_inline_check_url(message, expected_provider)
    if not check_url:
        return

    pending_inline_checks.pop(key, None)
    amount_label = extract_inline_check_amount(message)

    try:
        await message.delete()
    except Exception:
        pass

    await deliver_check_and_close(
        order_id=pending["order_id"],
        target_user_id=pending["target_user_id"],
        provider=expected_provider,
        check_url=check_url,
        amount_label=amount_label,
        mod_name=pending["mod_name"],
        state=pending["state"],
    )


async def main():
    print("Бот запущен...")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
