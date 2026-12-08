import hmac
import os
import re
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.redis import RedisStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    InputPollOption,
    Message,
    TelegramObject,
    Update,
)
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse

app = FastAPI(
    title="Telegram Quiz Bot",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
LETTERS = "ABCDEFGHIJKL"


def setting(name: str) -> str:
    return os.getenv(name, "").strip()


def require_settings() -> tuple[str, int, str, str]:
    token = setting("BOT_TOKEN")
    owner = setting("OWNER_ID")
    secret = setting("WEBHOOK_SECRET")
    redis_url = setting("REDIS_URL")
    if not token or not owner.isdigit() or not secret or not redis_url:
        raise HTTPException(
            status_code=503,
            detail="BOT_TOKEN, OWNER_ID, WEBHOOK_SECRET and REDIS_URL must be set.",
        )
    return token, int(owner), secret, redis_url


class OwnerOnly(BaseMiddleware):
    def __init__(self, owner_id: int) -> None:
        self.owner_id = owner_id

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = getattr(event, "from_user", None)
        if user is not None and user.id != self.owner_id:
            if isinstance(event, CallbackQuery):
                await event.answer("ئەم بۆتە تایبەتە بە خاوەنەکەی.", show_alert=True)
            elif isinstance(event, Message):
                await event.answer("ئەم بۆتە تایبەتە بە خاوەنەکەی.")
            return None
        return await handler(event, data)


class Form(StatesGroup):
    question = State()
    options = State()
    correct = State()
    explanation_choice = State()
    explanation = State()
    media_choice = State()
    photo = State()
    sticker = State()
    target_choice = State()
    target = State()
    confirm = State()


router = Router()


def keyboard(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=text, callback_data=data) for text, data in row]
            for row in rows
        ]
    )


def main_keyboard() -> InlineKeyboardMarkup:
    return keyboard([[("➕ کویزی نوێ دروست بکە", "new")]])


def cancel_keyboard() -> InlineKeyboardMarkup:
    return keyboard([[("❌ هەڵوەشێنەرەوە", "cancel")]])


def clean_option(line: str) -> str:
    return re.sub(
        r"^\s*(?:[-•*]\s+|\d{1,2}[.)]\s+|[A-Za-z][.)]\s+)",
        "",
        line.strip(),
    ).strip()


def media_name(choice: str | None) -> str:
    return {
        "image": "تەنها وێنە",
        "sticker": "تەنها ستیکەر",
        "both": "وێنە و ستیکەر",
        "none": "بێ وێنە و ستیکەر",
    }.get(choice or "none", "بێ وێنە و ستیکەر")


async def ask_media(message: Message, state: FSMContext) -> None:
    await state.set_state(Form.media_choice)
    await message.answer(
        "ستیکەر و وێنە لە کویزەکەت دادەنێیت یاخود نا؟",
        reply_markup=keyboard(
            [
                [("🖼 تەنها وێنە", "media:image"), ("🏷 تەنها ستیکەر", "media:sticker")],
                [("🖼🏷 وێنە و ستیکەر", "media:both"), ("❌ نا، هیچیان", "media:none")],
                [("❌ هەڵوەشێنەرەوە", "cancel")],
            ]
        ),
    )


async def ask_target(message: Message, state: FSMContext) -> None:
    await state.set_state(Form.target_choice)
    await message.answer(
        "کویزەکە بۆ کوێ بنێرم؟",
        reply_markup=keyboard(
            [
                [("💬 هەر لێرە بینێرە", "target:here")],
                [("📢 کەناڵ/گروپێکی تر", "target:other")],
                [("❌ هەڵوەشێنەرەوە", "cancel")],
            ]
        ),
    )


async def show_preview(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    await state.set_state(Form.confirm)
    lines = []
    for index, option in enumerate(data.get("options", [])):
        mark = " ✅" if index == int(data.get("correct_index", 0)) else ""
        lines.append(f"{LETTERS[index]}. {option}{mark}")
    text = (
        "پێش ناردن سەیری بکە:\n\n"
        f"پرسیار:\n{data.get('question', '')}\n\n"
        "هەڵبژاردنەکان:\n"
        + "\n".join(lines)
        + f"\n\nڕوونکردنەوە: {data.get('explanation') or 'نییە'}"
        + f"\nوێنە/ستیکەر: {media_name(data.get('media_choice'))}"
        + f"\nشوێنی ناردن: {data.get('target_label', 'هەر لێرە')}"
    )
    await message.answer(
        text,
        reply_markup=keyboard(
            [
                [("✅ کویزەکە بنێرە", "confirm:send")],
                [("🔄 لە سەرەتاوە", "confirm:restart")],
                [("❌ هەڵوەشێنەرەوە", "cancel")],
            ]
        ),
    )


async def begin(message: Message, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(Form.question)
    await message.answer("پرسیارەکە بنووسە:", reply_markup=cancel_keyboard())


@router.message(CommandStart())
@router.message(Command("newquiz"))
async def start(message: Message, state: FSMContext) -> None:
    if message.chat.type != ChatType.PRIVATE:
        await message.answer("بۆ دروستکردنی کویز، لە چاتی تایبەتی بۆتەکەدا /start بنێرە.")
        return
    await state.clear()
    await message.answer(
        "سڵاو! 👋\nمن کویزی تیلیگرامت بۆ دروست دەکەم.\nدوگمەکە دابگرە و هەنگاو بە هەنگاو بەردەوام بە.",
        reply_markup=main_keyboard(),
    )


@router.message(Command("cancel"))
async def cancel_command(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("هەڵوەشێنرایەوە.", reply_markup=main_keyboard())


@router.callback_query(F.data == "cancel")
async def cancel_callback(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await callback.answer("هەڵوەشێنرایەوە")
    if callback.message:
        await callback.message.answer("هەڵوەشێنرایەوە.", reply_markup=main_keyboard())


@router.callback_query(F.data == "new")
async def new_quiz(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message or callback.message.chat.type != ChatType.PRIVATE:
        await callback.answer("لە چاتی تایبەتی بۆتەکەدا دروستی بکە.", show_alert=True)
        return
    await callback.answer()
    await begin(callback.message, state)


@router.message(StateFilter(Form.question), F.text)
async def receive_question(message: Message, state: FSMContext) -> None:
    question = (message.text or "").strip()
    if not question or len(question) > 300:
        await message.answer("پرسیارەکە دەبێت لە 1 تا 300 پیت بێت. دووبارە بینووسە:")
        return
    await state.update_data(question=question)
    await state.set_state(Form.options)
    await message.answer(
        "هەڵبژاردنەکان بنووسە، هەر هەڵبژاردنێک لە دێڕێکدا.\n\n"
        "نموونە:\n1939–1958\n1958–1970\n1970–1975\n1975–1991\n\n"
        "دەتوانیت 2 تا 12 هەڵبژاردن بنووسیت.",
        reply_markup=cancel_keyboard(),
    )


@router.message(StateFilter(Form.question))
async def question_not_text(message: Message) -> None:
    await message.answer("تکایە پرسیارەکە بە دەق بنووسە:")


@router.message(StateFilter(Form.options), F.text)
async def receive_options(message: Message, state: FSMContext) -> None:
    options = [clean_option(line) for line in (message.text or "").splitlines()]
    options = [option for option in options if option]
    if not 2 <= len(options) <= 12:
        await message.answer("دەبێت 2 تا 12 هەڵبژاردن بنووسیت، هەر یەکێک لە دێڕێکدا:")
        return
    if any(len(option) > 100 for option in options):
        await message.answer("هەر هەڵبژاردنێک دەبێت لە 100 پیت زیاتر نەبێت. دووبارە بینووسە:")
        return
    await state.update_data(options=options)
    await state.set_state(Form.correct)
    rows = [
        [(f"{LETTERS[index]}. {option[:42] + '...' if len(option) > 45 else option}", f"correct:{index}")]
        for index, option in enumerate(options)
    ]
    rows.append([("❌ هەڵوەشێنەرەوە", "cancel")])
    await message.answer("کامەیان وەڵامی ڕاستە؟ دوگمەکەی دابگرە:", reply_markup=keyboard(rows))


@router.message(StateFilter(Form.options))
async def options_not_text(message: Message) -> None:
    await message.answer("تکایە هەڵبژاردنەکان بە دەق بنووسە، هەر یەکێک لە دێڕێکدا:")


@router.callback_query(StateFilter(Form.correct), F.data.startswith("correct:"))
async def receive_correct(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message or not callback.data:
        return
    options = (await state.get_data()).get("options", [])
    try:
        index = int(callback.data.split(":", 1)[1])
    except (ValueError, IndexError):
        await callback.answer("هەڵبژاردنەکە هەڵەیە.", show_alert=True)
        return
    if not 0 <= index < len(options):
        await callback.answer("هەڵبژاردنەکە هەڵەیە.", show_alert=True)
        return
    await state.update_data(correct_index=index)
    await state.set_state(Form.explanation_choice)
    await callback.answer("وەڵامی ڕاست دیاری کرا ✅")
    await callback.message.answer(
        "ڕوونکردنەوە زیاد دەکەیت؟\nڕوونکردنەوەکە دوای وەڵامدانی هەڵە پیشان دەدرێت.",
        reply_markup=keyboard(
            [
                [("📝 ڕوونکردنەوە زیاد بکە", "explanation:add")],
                [("➡️ بێ ڕوونکردنەوە بەردەوام بە", "explanation:skip")],
                [("❌ هەڵوەشێنەرەوە", "cancel")],
            ]
        ),
    )


@router.callback_query(StateFilter(Form.explanation_choice), F.data == "explanation:add")
async def explanation_add(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message:
        return
    await state.set_state(Form.explanation)
    await callback.answer()
    await callback.message.answer(
        "ڕوونکردنەوەکە بنووسە. دەبێت لە 200 پیت زیاتر نەبێت:",
        reply_markup=cancel_keyboard(),
    )


@router.callback_query(StateFilter(Form.explanation_choice), F.data == "explanation:skip")
async def explanation_skip(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message:
        return
    await state.update_data(explanation=None)
    await callback.answer()
    await ask_media(callback.message, state)


@router.message(StateFilter(Form.explanation), F.text)
async def receive_explanation(message: Message, state: FSMContext) -> None:
    explanation = (message.text or "").strip()
    if len(explanation) > 200 or explanation.count("\n") > 2:
        await message.answer(
            "ڕوونکردنەوەکە دەبێت لە 200 پیت زیاتر نەبێت و لە 2 دێڕی نوێ زیاتر نەبێت. دووبارە بینووسە:"
        )
        return
    await state.update_data(explanation=explanation or None)
    await ask_media(message, state)


@router.message(StateFilter(Form.explanation))
async def explanation_not_text(message: Message) -> None:
    await message.answer("تکایە ڕوونکردنەوەکە بە دەق بنووسە:")


@router.callback_query(StateFilter(Form.media_choice), F.data.startswith("media:"))
async def receive_media_choice(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message or not callback.data:
        return
    choice = callback.data.split(":", 1)[1]
    if choice not in {"image", "sticker", "both", "none"}:
        await callback.answer("هەڵبژاردنەکە هەڵەیە.", show_alert=True)
        return
    await state.update_data(media_choice=choice, photo_file_id=None, sticker_file_id=None)
    await callback.answer()
    if choice in {"image", "both"}:
        await state.set_state(Form.photo)
        await callback.message.answer(
            "وێنەکە بنێرە. وەک وێنە بینێرە، نەک وەک فایل:",
            reply_markup=cancel_keyboard(),
        )
    elif choice == "sticker":
        await state.set_state(Form.sticker)
        await callback.message.answer("ستیکەرەکە بنێرە:", reply_markup=cancel_keyboard())
    else:
        await ask_target(callback.message, state)


@router.message(StateFilter(Form.photo), F.photo)
async def receive_photo(message: Message, state: FSMContext) -> None:
    if not message.photo:
        return
    await state.update_data(photo_file_id=message.photo[-1].file_id)
    if (await state.get_data()).get("media_choice") == "both":
        await state.set_state(Form.sticker)
        await message.answer(
            "وێنەکە وەرگیرا ✅\nئێستا ستیکەرەکە بنێرە:",
            reply_markup=cancel_keyboard(),
        )
    else:
        await message.answer("وێنەکە وەرگیرا ✅")
        await ask_target(message, state)


@router.message(StateFilter(Form.photo))
async def photo_missing(message: Message) -> None:
    await message.answer("تکایە وێنەیەک بنێرە. وەک وێنە بینێرە، نەک وەک فایل:")


@router.message(StateFilter(Form.sticker), F.sticker)
async def receive_sticker(message: Message, state: FSMContext) -> None:
    if not message.sticker:
        return
    await state.update_data(sticker_file_id=message.sticker.file_id)
    await message.answer("ستیکەرەکە وەرگیرا ✅")
    await ask_target(message, state)


@router.message(StateFilter(Form.sticker))
async def sticker_missing(message: Message) -> None:
    await message.answer("تکایە ستیکەرێک بنێرە:")


@router.callback_query(StateFilter(Form.target_choice), F.data == "target:here")
async def target_here(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message:
        return
    await state.update_data(target_chat_id=callback.message.chat.id, target_label="هەر لێرە")
    await callback.answer()
    await show_preview(callback.message, state)


@router.callback_query(StateFilter(Form.target_choice), F.data == "target:other")
async def target_other(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message:
        return
    await state.set_state(Form.target)
    await callback.answer()
    await callback.message.answer(
        "ناوی بەکارهێنەری کەناڵ/گروپەکە یان IDیەکەی بنووسە.\n\n"
        "نموونە: @channelname\nیان: -1001234567890\n\n"
        "بۆتەکە دەبێت لە کەناڵ/گروپەکەدا ئەدمین بێت و دەسەڵاتی پۆستکردنی هەبێت.",
        reply_markup=cancel_keyboard(),
    )


@router.message(StateFilter(Form.target), F.text)
async def receive_target(message: Message, state: FSMContext) -> None:
    text = (message.text or "").strip()
    match = re.search(r"(?:https?://)?t\.me/([A-Za-z0-9_]{5,})", text)
    if match:
        target: int | str = f"@{match.group(1)}"
    elif re.fullmatch(r"@[A-Za-z0-9_]{5,}", text):
        target = text
    elif re.fullmatch(r"-?\d+", text):
        target = int(text)
    else:
        await message.answer("ئەمە ڕاست نییە. @username یان IDی کەناڵ/گروپەکە بنووسە:")
        return
    await state.update_data(target_chat_id=target, target_label=str(target))
    await show_preview(message, state)


@router.message(StateFilter(Form.target))
async def target_not_text(message: Message) -> None:
    await message.answer("تکایە @username یان IDی کەناڵ/گروپەکە بە دەق بنووسە:")


async def publish(bot: Bot, data: dict[str, Any]) -> None:
    target = data["target_chat_id"]
    photo_id = data.get("photo_file_id")
    sticker_id = data.get("sticker_file_id")

    await bot.get_chat(target)
    if sticker_id:
        await bot.send_sticker(chat_id=target, sticker=sticker_id)

    poll = {
        "chat_id": target,
        "question": data["question"],
        "options": [InputPollOption(text=option) for option in data["options"]],
        "type": "quiz",
        "correct_option_ids": [int(data["correct_index"])],
        "explanation": data.get("explanation"),
        "allows_multiple_answers": False,
        "allows_revoting": False,
        "shuffle_options": False,
        "allow_adding_options": False,
    }
    media = InputMediaPhoto(media=photo_id) if photo_id else None
    try:
        await bot.send_poll(**poll, media=media, is_anonymous=False)
    except TelegramBadRequest:
        try:
            await bot.send_poll(**poll, media=media, is_anonymous=True)
        except TelegramBadRequest:
            if not photo_id:
                raise
            await bot.send_photo(chat_id=target, photo=photo_id)
            await bot.send_poll(**poll, media=None, is_anonymous=True)


@router.callback_query(StateFilter(Form.confirm), F.data == "confirm:restart")
async def restart(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message:
        return
    await callback.answer()
    await begin(callback.message, state)


@router.callback_query(StateFilter(Form.confirm), F.data == "confirm:send")
async def confirm_send(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    if not callback.message:
        return
    data = await state.get_data()
    if not {"question", "options", "correct_index", "target_chat_id"}.issubset(data):
        await callback.answer("زانیارییەکان تەواو نین. لە سەرەتاوە دەست پێبکە.", show_alert=True)
        return
    await callback.answer("کویزەکە دەنێردرێت...")
    try:
        await publish(bot, data)
    except TelegramAPIError as exc:
        await callback.message.answer(
            "کویزەکە نەنێردرا ❌\n"
            "دڵنیابە بۆتەکە لە کەناڵ/گروپەکەدا ئەدمینە و دەسەڵاتی پۆستکردنی هەیە.\n\n"
            f"هەڵەکە: {exc}",
            reply_markup=keyboard(
                [
                    [("✅ دووبارە هەوڵ بدە", "confirm:send")],
                    [("🔄 لە سەرەتاوە", "confirm:restart")],
                    [("❌ هەڵوەشێنەرەوە", "cancel")],
                ]
            ),
        )
        return
    await state.clear()
    await callback.message.answer("کویزەکە بە سەرکەوتوویی نێردرا ✅", reply_markup=main_keyboard())


@router.message()
async def fallback(message: Message) -> None:
    if message.chat.type == ChatType.PRIVATE:
        await message.answer("بۆ دروستکردنی کویزی نوێ دوگمەکە دابگرە:", reply_markup=main_keyboard())


_dispatcher: Dispatcher | None = None
_dispatcher_key: tuple[int, str] | None = None


def get_dispatcher(owner_id: int, redis_url: str) -> Dispatcher:
    """Reuse one dispatcher in a warm serverless instance.

    An aiogram router can only be attached to one dispatcher, so creating a
    fresh dispatcher for every webhook would fail on the second request.
    Redis keeps the quiz steps between separate Vercel invocations.
    """
    global _dispatcher, _dispatcher_key
    key = (owner_id, redis_url)
    if _dispatcher is None or _dispatcher_key != key:
        storage = RedisStorage.from_url(redis_url)
        dispatcher = Dispatcher(storage=storage)
        dispatcher.include_router(router)
        router.message.middleware(OwnerOnly(owner_id))
        router.callback_query.middleware(OwnerOnly(owner_id))
        _dispatcher = dispatcher
        _dispatcher_key = key
    return _dispatcher


@app.get("/")
async def health() -> dict[str, bool | str]:
    return {"ok": True, "service": "telegram-quiz-bot"}


@app.get("/api/setup")
async def setup_webhook(request: Request, key: str = Query(...)) -> JSONResponse:
    token, _owner_id, secret, _redis_url = require_settings()
    if not hmac.compare_digest(key, secret):
        raise HTTPException(status_code=403, detail="Wrong setup key.")

    production_host = setting("VERCEL_PROJECT_PRODUCTION_URL")
    if production_host:
        base_url = f"https://{production_host}".rstrip("/")
    else:
        base_url = str(request.base_url).rstrip("/")

    bot = Bot(token=token)
    try:
        await bot.set_webhook(
            url=f"{base_url}/api/webhook",
            secret_token=secret,
            allowed_updates=["message", "callback_query"],
            drop_pending_updates=False,
        )
        me = await bot.get_me()
    finally:
        await bot.session.close()

    return JSONResponse(
        {
            "ok": True,
            "bot": f"@{me.username}",
            "webhook": f"{base_url}/api/webhook",
            "next": "Open the bot in Telegram and send /start.",
        }
    )


@app.post("/api/webhook")
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
) -> JSONResponse:
    token, owner_id, secret, redis_url = require_settings()
    if not x_telegram_bot_api_secret_token or not hmac.compare_digest(
        x_telegram_bot_api_secret_token, secret
    ):
        raise HTTPException(status_code=403, detail="Wrong webhook secret.")

    update = Update.model_validate(await request.json())
    bot = Bot(token=token)
    dispatcher = get_dispatcher(owner_id, redis_url)
    try:
        await dispatcher.feed_update(bot, update)
    finally:
        await bot.session.close()
    return JSONResponse({"ok": True})
