import asyncio
import html
import os
import re
from typing import Optional, Tuple

import aiohttp
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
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
# ID чата/группы, куда будут приходить заявки с куками (например: -1001234567890 или твой личный Telegram ID)
ADMIN_CHAT_ID = int(os.getenv("ADMIN_CHAT_ID", "123456789"))

COOKIE_PREFIX = "_|WARNING:-DO-NOT-SHARE-THIS.--"
# =============================================

bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()
router = Router()
dp.include_router(router)

order_counter = 0


class SellStates(StatesGroup):
    waiting_cookie = State()
    choosing_game = State()
    choosing_owner = State()
    confirming_foreign = State()


class AdminPayStates(StatesGroup):
    waiting_check_link = State()


# ================= КЛАВИАТУРЫ =================
def main_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="💸 Сдать кук (-25% от StarPets)", callback_data="start_sell")],
            [InlineKeyboardButton(text="ℹ️ Условия и скорость выплаты", callback_data="info")],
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


def foreign_confirm_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✅ Понятно, отправить заявку", callback_data="confirm_foreign")],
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


# ================= ПРОВЕРКА КУКА ROBLOX =================
def extract_roblox_cookie(text: str) -> Optional[str]:
    if not text:
        return None
    cleaned = text.strip()
    idx = cleaned.find(COOKIE_PREFIX)
    if idx == -1:
        return None
    cookie = cleaned[idx:].split()[0].strip()
    if len(cookie) < 100:
        return None
    return cookie


async def check_roblox_cookie(cookie: str) -> Tuple[bool, dict]:
    """
    Проверяет валидность .ROBLOSECURITY и получает ник, ID и баланс Robux.
    """
    headers = {
        "Cookie": f".ROBLOSECURITY={cookie}",
        "User-Agent": "Mozilla/5.0",
    }
    timeout = aiohttp.ClientTimeout(total=10)
    try:
        async with aiohttp.ClientSession(headers=headers, timeout=timeout) as session:
            async with session.get("https://users.roblox.com/v1/users/authenticated") as resp:
                if resp.status != 200:
                    return False, {}
                user_data = await resp.json()

            user_id = user_data.get("id")
            username = user_data.get("name", "Unknown")
            display_name = user_data.get("displayName", username)

            robux = 0
            if user_id:
                async with session.get(f"https://economy.roblox.com/v1/users/{user_id}/currency") as cur_resp:
                    if cur_resp.status == 200:
                        cur_data = await cur_resp.json()
                        robux = cur_data.get("robux", 0)

            return True, {
                "user_id": user_id,
                "username": username,
                "display_name": display_name,
                "robux": robux,
            }
    except Exception:
        return False, {}


# ================= ХЭНДЛЕРЫ ПОЛЬЗОВАТЕЛЯ =================
@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    welcome_text = (
        "👋 <b>Добро пожаловать в бота по скупке Adopt Me и MM2!</b>\n\n"
        "📉 <b>Курс скупки:</b> <code>-25%</code> от актуальной цены на сайте <b>StarPets</b>.\n"
        "⚡ <b>Моментальная выплата:</b> после передачи куки вы получаете свои деньги "
        "<b>сразу после подсчёта модерацией</b> — вам <b>не нужно ждать</b>, пока предметы "
        "продадутся на сайте StarPets!\n\n"
        "💳 Выплачиваем чеками <b>Crypto Bot</b> или <b>xRocket</b> прямо в этого бота.\n\n"
        "Нажмите кнопку ниже или просто отправьте ваш кук Roblox в формате:\n"
        "<code>_|WARNING:-DO-NOT-SHARE-THIS.--...</code>"
    )
    await message.answer(welcome_text, reply_markup=main_menu_kb())


@router.callback_query(F.data == "info")
async def cb_info(callback: CallbackQuery):
    text = (
        "📌 <b>Как проходит сделка:</b>\n\n"
        "1️⃣ Вы отправляете кук Roblox (<code>_|WARNING:-DO-NOT-SHARE-THIS.--...</code>).\n"
        "2️⃣ Выбираете игру (<b>Adopt Me</b> или <b>MM2</b>) и тип аккаунта.\n"
        "3️⃣ Модератор заходит, оценивает инвентарь по прайсу <b>StarPets -25%</b> и забирает лут.\n"
        "4️⃣ Сразу после подсчёта модерацией вам в бота приходит чек <b>Crypto Bot</b> или <b>xRocket</b>.\n\n"
        "⏳ <b>Ждать продажи вещей на StarPets не нужно</b> — выплата происходит сразу после проверки!"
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
        "🔑 <b>Отправьте ваш кук Roblox</b> одним сообщением.\n\n"
        "Формат:\n"
        "<code>_|WARNING:-DO-NOT-SHARE-THIS.--Sharing-this-will-allow-someone-to-log-in-as-you-and-to-steal-your-ROBUX-and-items.|...</code>\n\n"
        "⚡ Напоминаем: после передачи куки вы получите деньги <b>сразу после подсчёта модерацией</b> — "
        "ждать продажи на сайте StarPets не нужно.",
        reply_markup=cancel_kb(),
    )
    await callback.answer()


@router.message(SellStates.waiting_cookie)
async def process_cookie_in_state(message: Message, state: FSMContext):
    await handle_cookie_submission(message, state)


@router.message(F.text.contains(COOKIE_PREFIX))
async def process_direct_cookie(message: Message, state: FSMContext):
    current_state = await state.get_state()
    if current_state and current_state.startswith("AdminPayStates"):
        return
    await handle_cookie_submission(message, state)


async def handle_cookie_submission(message: Message, state: FSMContext):
    cookie = extract_roblox_cookie(message.text or "")
    if not cookie:
        await message.answer(
            "⚠️ Неверный формат кука.\n"
            "Кук должен начинаться с:\n"
            "<code>_|WARNING:-DO-NOT-SHARE-THIS.--Sharing-this-will-allow-someone-to-log-in-as-you-and-to-steal-your-ROBUX-and-items.|</code>",
            reply_markup=cancel_kb(),
        )
        return

    wait_msg = await message.answer("⏳ Проверяю валидность кука...")
    is_valid, profile = await check_roblox_cookie(cookie)

    if not is_valid:
        await wait_msg.edit_text(
            "❌ <b>Кук невалидный или сессия устарела.</b>\n"
            "Проверьте правильность копирования и отправьте рабочий кук:",
            reply_markup=cancel_kb(),
        )
        return

    await state.update_data(cookie=cookie, profile=profile)
    await state.set_state(SellStates.choosing_game)

    await wait_msg.edit_text(
        f"✅ Кук принят! Аккаунт: <b>{html.escape(profile['username'])}</b> (Robux: <b>{profile['robux']}</b>)\n\n"
        "🎮 <b>Выберите игру, с которой сдаёте лут (-25% от StarPets):</b>",
        reply_markup=game_choice_kb(),
    )


@router.callback_query(F.data == "back_to_game")
async def cb_back_to_game(callback: CallbackQuery, state: FSMContext):
    await state.set_state(SellStates.choosing_game)
    await callback.message.edit_text(
        "🎮 <b>Выберите игру, с которой сдаёте лут (-25% от StarPets):</b>",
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
        "👥 <b>Укажите, чей это аккаунт:</b>",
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

    if owner_type == "foreign":
        await state.set_state(SellStates.confirming_foreign)
        await callback.message.edit_text(
            "⚠️ <b>ВНИМАНИЕ!</b>\n\n"
            "Вы выбрали <b>чужой аккаунт</b>.\n"
            "После того как лут с кука будет забран, <b>аккаунт будет термнут</b>.\n\n"
            "Подтвердите отправку заявки модерации:",
            reply_markup=foreign_confirm_kb(),
        )
        await callback.answer()
        return

    await finalize_and_send_to_admin(callback, state)


@router.callback_query(SellStates.confirming_foreign, F.data == "confirm_foreign")
async def cb_confirm_foreign(callback: CallbackQuery, state: FSMContext):
    await finalize_and_send_to_admin(callback, state)


async def finalize_and_send_to_admin(callback: CallbackQuery, state: FSMContext):
    global order_counter
    data = await state.get_data()
    cookie: str = data.get("cookie", "")
    game: str = data.get("game", "Не указана")
    owner_type: str = data.get("owner_type", "own")
    profile: dict = data.get("profile", {})

    if not cookie:
        await callback.message.edit_text("⚠️ Сессия истекла. Начните заново через /start.")
        await state.clear()
        await callback.answer()
        return

    order_counter += 1
    order_id = order_counter

    user = callback.from_user
    tg_username = f"@{user.username}" if user.username else "без username"
    owner_label = "Свой аккаунт" if owner_type == "own" else "Чужой аккаунт (⚠️ БУДЕТ ТЕРМНУТ)"

    rbx_name = html.escape(str(profile.get("username", "Unknown")))
    rbx_id = html.escape(str(profile.get("user_id", "—")))
    rbx_robux = profile.get("robux", 0)

    admin_text = (
        f"🔥 <b>НОВАЯ ЗАЯВКА НА СКУП #{order_id}</b>\n\n"
        f"👤 <b>Продавец:</b> {html.escape(user.full_name)} ({tg_username})\n"
        f"🆔 <b>TG ID:</b> <code>{user.id}</code>\n"
        f"🎮 <b>Игра:</b> {html.escape(game)} (-25% от StarPets)\n"
        f"📌 <b>Тип аккаунта:</b> {owner_label}\n\n"
        f"🤖 <b>Roblox профиль:</b>\n"
        f"• Ник: <b>{rbx_name}</b> (ID: <code>{rbx_id}</code>)\n"
        f"• Баланс Robux: <b>{rbx_robux}</b>\n\n"
        f"🍪 <b>Кук (нажмите чтобы скопировать):</b>\n"
        f"<code>{html.escape(cookie)}</code>"
    )

    cookie_file = BufferedInputFile(
        cookie.encode("utf-8"),
        filename=f"order_{order_id}_{profile.get('username', 'cookie')}.txt",
    )

    try:
        await bot.send_message(
            chat_id=ADMIN_CHAT_ID,
            text=admin_text,
            reply_markup=admin_order_kb(user.id, order_id),
        )
        await bot.send_document(
            chat_id=ADMIN_CHAT_ID,
            document=cookie_file,
            caption=f"📄 Кук по заявке #{order_id} ({rbx_name})",
        )
    except Exception as e:
        await callback.message.edit_text(
            f"❌ Ошибка отправки заявки модерации. Проверьте ADMIN_CHAT_ID.\n<code>{html.escape(str(e))}</code>"
        )
        await state.clear()
        await callback.answer()
        return

    await state.clear()
    await callback.message.edit_text(
        f"✅ <b>Заявка #{order_id} успешно передана модерации!</b>\n\n"
        f"🎮 Игра: <b>{html.escape(game)}</b>\n"
        f"👤 Аккаунт: <b>{html.escape(profile.get('username', ''))}</b>\n\n"
        "⏳ <b>Ожидайте подсчёта:</b> модератор заберёт лут, посчитает сумму по курсу "
        "<b>-25% от StarPets</b> и сразу отправит вам чек <b>Crypto Bot</b> или <b>xRocket</b> прямо сюда.\n"
        "Вам <b>не нужно ждать</b>, пока предметы продадутся на сайте StarPets!",
        reply_markup=main_menu_kb(),
    )
    await callback.answer("Заявка отправлена!")


# ================= ВЫПЛАТА ЧЕКА МОДЕРАТОРОМ =================
@router.callback_query(F.data.startswith("admin_pay:"))
async def cb_admin_pay_start(callback: CallbackQuery, state: FSMContext):
    _, provider, target_user_id_str, order_id_str = callback.data.split(":")
    await state.set_state(AdminPayStates.waiting_check_link)
    await state.update_data(
        provider=provider,
        target_user_id=int(target_user_id_str),
        order_id=int(order_id_str),
    )

    provider_name = "Crypto Bot" if provider == "CryptoBot" else "xRocket"
    await callback.message.reply(
        f"💸 <b>Выплата по заявке #{order_id_str} через {provider_name}</b>\n"
        f"Получатель: <code>{target_user_id_str}</code>\n\n"
        f"Отправьте в ответ ссылку на чек <b>{provider_name}</b> "
        "(можно вместе с суммой/комментарием, например: <code>https://t.me/CryptoBot?start=CQ... 12.5 USDT</code>):"
    )
    await callback.answer()


@router.message(AdminPayStates.waiting_check_link)
async def process_admin_check_link(message: Message, state: FSMContext):
    data = await state.get_data()
    provider = data.get("provider", "CryptoBot")
    target_user_id = data.get("target_user_id")
    order_id = data.get("order_id")

    text = (message.text or "").strip()
    url_match = re.search(r"https?://\S+", text)
    if not url_match:
        await message.reply("⚠️ В сообщении не найдена ссылка на чек (`https://t.me/...`). Отправьте ссылку ещё раз:")
        return

    check_url = url_match.group(0)
    extra_note = text.replace(check_url, "").strip()
    provider_name = "Crypto Bot" if provider == "CryptoBot" else "xRocket"

    await send_check_to_user(
        admin_message=message,
        target_user_id=target_user_id,
        provider_name=provider_name,
        check_url=check_url,
        order_id=order_id,
        note=extra_note,
    )
    await state.clear()


@router.message(Command("pay"))
async def cmd_manual_pay(message: Message):
    """
    Резервная команда для отправки чека вручную из чата модерации:
    /pay <TG_ID> <CryptoBot|xRocket> <ссылка_на_чек> [комментарий]
    """
    if message.chat.id != ADMIN_CHAT_ID:
        return

    parts = (message.text or "").split(maxsplit=4)
    if len(parts) < 4:
        await message.reply(
            "Формат команды:\n"
            "<code>/pay &lt;TG_ID&gt; &lt;CryptoBot|xRocket&gt; &lt;ссылка_на_чек&gt; [сумма/комментарий]</code>"
        )
        return

    _, user_id_raw, provider_raw, check_url, *rest = parts
    if not user_id_raw.isdigit():
        await message.reply("⚠️ TG_ID должен состоять из цифр.")
        return

    provider_name = "xRocket" if "rocket" in provider_raw.lower() else "Crypto Bot"
    note = rest[0] if rest else ""

    await send_check_to_user(
        admin_message=message,
        target_user_id=int(user_id_raw),
        provider_name=provider_name,
        check_url=check_url,
        order_id=None,
        note=note,
    )


async def send_check_to_user(
    admin_message: Message,
    target_user_id: int,
    provider_name: str,
    check_url: str,
    order_id: Optional[int],
    note: str = "",
):
    order_str = f" по заявке <b>#{order_id}</b>" if order_id else ""
    note_str = f"\n💰 <b>Детали:</b> {html.escape(note)}" if note else ""

    user_text = (
        f"🎉 <b>Подсчёт завершён! Вам пришёл чек{order_str}</b>\n\n"
        f"💳 <b>Платёжная система:</b> {provider_name}{note_str}\n\n"
        "⚡ Как и обещали — вы получили оплату сразу после подсчёта модерацией, "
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
        await admin_message.reply(
            f"✅ Чек <b>{provider_name}</b> успешно отправлен пользователю <code>{target_user_id}</code>!"
        )
    except Exception as e:
        await admin_message.reply(
            f"❌ Не удалось доставить чек пользователю <code>{target_user_id}</code>: <code>{html.escape(str(e))}</code>"
        )


@router.callback_query(F.data.startswith("admin_reject:"))
async def cb_admin_reject(callback: CallbackQuery):
    _, target_user_id_str, order_id_str = callback.data.split(":")
    try:
        await bot.send_message(
            chat_id=int(target_user_id_str),
            text=f"❌ Ваша заявка <b>#{order_id_str}</b> была отклонена модерацией (пустой инвентарь или невалидный кук).",
        )
    except Exception:
        pass
    await callback.message.reply(f"🚫 Заявка #{order_id_str} отклонена.")
    await callback.answer("Отклонено")


async def main():
    print("Бот запущен...")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())