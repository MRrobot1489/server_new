import asyncio
import base64
import html
import json
import logging
import os
import secrets
import select
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Coroutine, Dict, Optional

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    TelegramObject,
)
import websockets
from websockets.asyncio.server import ServerConnection


# --- Логирование ---
class StdoutProxy:
    """Прокси для вывода логов в текущий sys.stdout (поддерживает redirect_stdout в тестах)."""

    def write(self, s: str) -> int:
        return sys.stdout.write(s)

    def flush(self) -> None:
        sys.stdout.flush()


_log_handler = logging.StreamHandler(StdoutProxy())
_log_handler.setFormatter(
    logging.Formatter(
        "[%(asctime)s] [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
)
logger = logging.getLogger("server")
logger.setLevel(logging.INFO)
logger.propagate = False
if not logger.handlers:
    logger.addHandler(_log_handler)


# --- Настройки ---
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

HOST = "0.0.0.0"
PORT = 8765
SAVE_DIR = Path(".")
AUDIO_DIR = Path(__file__).resolve().parent / "audio"

# Настройки Telegram
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "YOUR_TELEGRAM_BOT_TOKEN")
ADMIN_CHAT_ID = int(os.environ.get("ADMIN_CHAT_ID", "5183449275"))

# Аутентификация WebSocket (Pre-Shared Key / Token)
AUTH_TOKEN = os.environ.get(
    "REMOTE_AUTH_TOKEN",
    os.environ.get("AUTH_TOKEN", "default-insecure-token-change-me"),
)
HANDSHAKE_TIMEOUT = 10.0

# Глобальные объекты
bot: Optional[Bot] = None
dp = Dispatcher()
router = Router()

# Хранилище подключенных клиентов: {client_id: {"ws": ServerConnection, "info": dict}}
connected_clients: Dict[str, Dict[str, Any]] = {}

# Токены для кнопок воспроизведения аудио (callback_data ограничен 64 байтами)
play_file_tokens: Dict[str, tuple[str, str]] = {}

# Для отправки файлов из WebSocket-обработчика (где нет объекта Message)
last_admin_id: int = ADMIN_CHAT_ID

# Файл аудита
AUDIT_FILE = Path(__file__).resolve().parent / "audit.jsonl"


def audit(event: str, **fields: Any) -> None:
    """Запись события в журнал аудита (JSON Lines)."""
    entry = {
        "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
        "event": event,
    }
    entry.update(fields)
    try:
        with open(AUDIT_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as exc:
        logger.error("Failed to write audit event '%s': %s", event, exc)


def is_admin(user_id: Optional[int]) -> bool:
    return user_id == ADMIN_CHAT_ID


async def deny(callback: CallbackQuery, handler: str) -> None:
    audit("tg_access_denied", handler=handler, user_id=callback.from_user.id)
    await callback.answer("Нет доступа.", show_alert=True)


class AdminOnlyMiddleware(BaseMiddleware):
    """Единый контроль доступа: события от ID != ADMIN_CHAT_ID отклоняются."""

    async def __call__(self, handler, event: TelegramObject, data: dict):
        user = data.get("event_from_user")
        name = getattr(handler, "__name__", str(handler))
        if user is None or not is_admin(user.id):
            if isinstance(event, CallbackQuery):
                await deny(event, name)
            else:
                audit(
                    "tg_access_denied",
                    handler=name,
                    user_id=getattr(user, "id", None),
                )
            return None
        return await handler(event, data)


router.message.middleware(AdminOnlyMiddleware())
router.callback_query.middleware(AdminOnlyMiddleware())
dp.include_router(router)


class ShellState(StatesGroup):
    is_active = State()
    target_client = State()


# --- Вспомогательные функции ---

def list_clients() -> None:
    if not connected_clients:
        logger.info("No clients connected.")
        return
    logger.info("Connected clients (%d):", len(connected_clients))
    for cid, data in connected_clients.items():
        addr = getattr(data["ws"], "remote_address", "unknown")
        logger.info("  - %s @ %s", cid, addr)


async def send_ws(cid: str, payload: dict, actor: Optional[int] = None) -> bool:
    """Отправляет JSON-команду клиенту. Возвращает False если клиент не найден."""
    entry = connected_clients.get(cid)
    if not entry:
        return False
    await entry["ws"].send(json.dumps(payload))
    audit(
        "command_sent",
        client_id=cid,
        admin_id=actor if actor is not None else last_admin_id,
        payload=payload,
    )
    return True


def build_volume_levels_keyboard(cid: str) -> InlineKeyboardMarkup:
    levels = (0, 25, 50, 75, 100)
    row = [
        InlineKeyboardButton(text=f"{p}%", callback_data=f"vol_set_{cid}_{p}")
        for p in levels
    ]
    return InlineKeyboardMarkup(inline_keyboard=[row])


def truncate_label(text: str, max_len: int = 40) -> str:
    return text if len(text) <= max_len else f"{text[:max_len - 1]}…"


def make_play_file_keyboard(cid: str, files: list[str]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for filename in files:
        token = secrets.token_urlsafe(8)
        while token in play_file_tokens:
            token = secrets.token_urlsafe(8)
        play_file_tokens[token] = (cid, filename)
        rows.append(
            [
                InlineKeyboardButton(
                    text=truncate_label(filename),
                    callback_data=f"play_file:{token}",
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def list_server_audio_files() -> list[str]:
    """Возвращает список аудиофайлов (.mp3, .wav, .ogg), хранящихся на сервере."""
    if not AUDIO_DIR.exists():
        AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    exts = {".mp3", ".wav", ".ogg"}
    files = []
    for item in AUDIO_DIR.iterdir():
        if item.is_file() and item.suffix.lower() in exts:
            files.append(item.name)
    files.sort(key=str.lower)
    return files


# --- Обработчики Telegram ---

@router.message(Command("start"))
async def cmd_start(message: Message):
    global last_admin_id
    if not is_admin(message.from_user.id):
        audit(
            "tg_access_denied",
            handler="start",
            user_id=message.from_user.id,
            username=message.from_user.username,
        )
        return
    last_admin_id = message.from_user.id

    kb = ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="Список клиентов")]],
        resize_keyboard=True,
    )
    await message.answer("Управление сервером запущено.", reply_markup=kb)


@router.message(F.text == "Список клиентов")
async def tg_list_clients(message: Message):
    if not is_admin(message.from_user.id):
        audit("tg_access_denied", handler="list_clients", user_id=message.from_user.id)
        return

    if not connected_clients:
        await message.answer("Нет активных подключений.")
        return

    for cid, data in connected_clients.items():
        info = data.get("info", {})
        text = (
            f"🆔 ID: `{cid}`\n"
            f"💻 ОС: {info.get('os', 'Unknown')}\n"
            f"👤 Host: {info.get('hostname', 'Unknown')}\n"
            f"🧠 RAM: {info.get('ram_total', info.get('ram_total_bytes', 'Unknown'))}"
        )

        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="📸 Скриншот", callback_data=f"scr_{cid}"),
                    InlineKeyboardButton(text="📷 Камера", callback_data=f"cam_{cid}"),
                ],
                [
                    InlineKeyboardButton(text="🐚 Shell", callback_data=f"sh_{cid}"),
                    InlineKeyboardButton(text="🔊 Звук", callback_data=f"vol_{cid}"),
                ],
                [InlineKeyboardButton(text="🎵 Аудио файлы", callback_data=f"audio_{cid}")],
                [
                    InlineKeyboardButton(text="🗕 Свернуть всё", callback_data=f"min_{cid}"),
                    InlineKeyboardButton(text="❌ Закрыть всё", callback_data=f"close_{cid}"),
                ],
            ]
        )
        await message.answer(text, reply_markup=kb, parse_mode="Markdown")


@router.callback_query(F.data.startswith("scr_"))
async def cb_screenshot(callback: CallbackQuery):
    cid = callback.data[4:]
    if await send_ws(cid, {"action": "screenshot"}):
        await callback.answer("Запрос скриншота отправлен.")
    else:
        await callback.answer("Клиент отключен.")


@router.callback_query(F.data.startswith("cam_"))
async def cb_webcam(callback: CallbackQuery):
    cid = callback.data[4:]
    if await send_ws(cid, {"action": "webcam"}):
        await callback.answer("Запрос фото с камеры отправлен.")
    else:
        await callback.answer("Клиент отключен.")


# --- Громкость ---

@router.callback_query(F.data.startswith("vol_") & ~F.data.startswith("vol_set_"))
async def cb_volume_menu(callback: CallbackQuery):
    cid = callback.data[4:]
    if cid not in connected_clients:
        await callback.answer("Клиент отключен.")
        return
    await callback.message.answer(
        f"🔊 Выберите уровень громкости для `{cid}`:",
        reply_markup=build_volume_levels_keyboard(cid),
        parse_mode="Markdown",
    )
    await callback.answer()


@router.callback_query(F.data.startswith("vol_set_"))
async def cb_volume_set(callback: CallbackQuery):
    parts = callback.data[8:].rsplit("_", 1)
    if len(parts) != 2:
        await callback.answer("Ошибка данных.", show_alert=True)
        return
    cid, level_str = parts
    try:
        level = int(level_str)
    except ValueError:
        await callback.answer("Некорректный уровень.", show_alert=True)
        return
    if await send_ws(cid, {"action": "set_volume", "level": level}):
        await callback.answer(f"Громкость {level}% отправлена.")
        await callback.message.answer(
            f"🔊 Установлена громкость {level}% для `{cid}`", parse_mode="Markdown"
        )
    else:
        await callback.answer("Клиент отключен.")


# --- Аудио файлы ---

@router.callback_query(F.data.startswith("audio_"))
async def cb_audio_files(callback: CallbackQuery):
    cid = callback.data[6:]
    if cid not in connected_clients:
        await callback.answer("Клиент отключен.")
        return

    files = list_server_audio_files()
    if not files:
        await callback.answer("Аудиофайлы на сервере не найдены.", show_alert=True)
        await callback.message.answer(
            "🎵 В папке `audio/` на сервере нет аудиофайлов (.mp3, .wav, .ogg).\n"
            "Положите аудиофайлы в папку сервера, чтобы они появились в меню.",
            parse_mode="Markdown",
        )
        return

    await callback.answer()
    await callback.message.answer(
        f"🎵 Аудиофайлы на сервере (выберите для воспроизведения на `{cid}`):",
        reply_markup=make_play_file_keyboard(cid, files),
        parse_mode="Markdown",
    )


@router.callback_query(F.data.startswith("play_file:"))
async def cb_play_file(callback: CallbackQuery):
    token = callback.data[len("play_file:") :]
    resolved = play_file_tokens.get(token)
    if not resolved:
        await callback.answer("Кнопка устарела.", show_alert=True)
        return
    cid, filename = resolved
    if cid not in connected_clients:
        await callback.answer("Клиент отключен.", show_alert=True)
        return

    file_path = AUDIO_DIR / filename
    if not file_path.is_file():
        await callback.answer("Файл на сервере не найден.", show_alert=True)
        return

    try:
        data_bytes = file_path.read_bytes()
        b64_data = base64.b64encode(data_bytes).decode("ascii")
    except Exception as exc:
        await callback.answer(f"Ошибка чтения файла: {exc}", show_alert=True)
        return

    payload = {
        "action": "play_audio",
        "filename": filename,
        "data": b64_data,
    }

    if await send_ws(cid, payload, actor=callback.from_user.id):
        await callback.answer("Аудио отправлено клиенту!")
        await callback.message.answer(
            f"▶️ Воспроизведение звука с сервера на `{cid}`: *{filename}*",
            parse_mode="Markdown",
        )
    else:
        await callback.answer("Клиент отключен.")


# --- Свернуть / Закрыть окна ---

@router.callback_query(F.data.startswith("min_"))
async def cb_minimize(callback: CallbackQuery):
    cid = callback.data[4:]
    if await send_ws(cid, {"action": "minimize_all"}):
        await callback.answer("Команда свернуть отправлена.")
    else:
        await callback.answer("Клиент отключен.")


@router.callback_query(F.data.startswith("close_"))
async def cb_close_all(callback: CallbackQuery):
    cid = callback.data[6:]
    if await send_ws(cid, {"action": "close_all"}):
        await callback.answer("Команда закрыть все отправлена.")
        await callback.message.answer(
            f"❌ Закрытие всех окон на `{cid}`", parse_mode="Markdown"
        )
    else:
        await callback.answer("Клиент отключен.")


@router.callback_query(F.data.startswith("sh_"))
async def cb_shell_start(callback: CallbackQuery, state: FSMContext):
    cid = callback.data.split("_")[1]

    audit("shell_mode_entered", client_id=cid, admin_id=callback.from_user.id)
    await state.set_state(ShellState.is_active)
    await state.update_data(target_client=cid)

    kb = ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="Выйти из Shell")]], resize_keyboard=True
    )
    if bot:
        await bot.send_message(
            callback.from_user.id,
            f"🐚 Режим Shell активен для `{cid}`\nДля скачивания используйте: `copy <путь>`",
            reply_markup=kb,
            parse_mode="Markdown",
        )
    await callback.answer()


@router.message(ShellState.is_active, F.text == "Выйти из Shell")
async def cmd_shell_exit(message: Message, state: FSMContext):
    await state.clear()
    kb = ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="Список клиентов")]], resize_keyboard=True
    )
    await message.answer("Режим Shell завершен.", reply_markup=kb)


@router.message(ShellState.is_active)
async def shell_command_handler(message: Message, state: FSMContext):
    data = await state.get_data()
    cid = data.get("target_client")

    if not await send_ws(
        cid, {"action": "shell", "command": message.text}, actor=message.from_user.id
    ):
        await message.answer("Ошибка: клиент отключился.")
        await state.clear()


# --- Серверный диспетчер сообщений от клиентов ---

class MessageDispatcher:
    """Реестр обработчиков входящих сообщений от клиентов."""

    def __init__(self) -> None:
        self._handlers: Dict[
            str,
            Callable[[ServerConnection, str, dict, str], Coroutine[Any, Any, None]],
        ] = {}

    def register(self, msg_type: str):
        def decorator(
            func: Callable[
                [ServerConnection, str, dict, str], Coroutine[Any, Any, None]
            ]
        ):
            self._handlers[msg_type] = func
            return func

        return decorator

    async def dispatch(
        self, ws: ServerConnection, client_id: str, data: dict, peer_str: str
    ) -> None:
        msg_type = data.get("type")
        if not msg_type or not isinstance(msg_type, str):
            logger.warning("Message from %s missing 'type': %r", client_id, data)
            return

        handler = self._handlers.get(msg_type)
        if not handler:
            logger.warning(
                "Unknown message type '%s' received from %s", msg_type, client_id
            )
            return

        try:
            await handler(ws, client_id, data, peer_str)
        except Exception as exc:
            logger.error(
                "Error processing message type '%s' from %s: %s",
                msg_type,
                client_id,
                exc,
                exc_info=True,
            )


msg_dispatcher = MessageDispatcher()


@msg_dispatcher.register("sys_info")
async def handle_sys_info(
    ws: ServerConnection, client_id: str, data: dict, peer_str: str
) -> None:
    safe_info = {
        k: v for k, v in data.items() if k not in ("auth_token", "token")
    }
    connected_clients[client_id]["info"] = safe_info
    logger.info("Updated sys_info for %s", client_id)


@msg_dispatcher.register("info")
async def handle_info(
    ws: ServerConnection, client_id: str, data: dict, peer_str: str
) -> None:
    info_msg = data.get("message", "")
    logger.info("Info from %s: %s", client_id, info_msg)
    audit("client_info", client_id=client_id, message=info_msg[:500])
    if bot and info_msg:
        await bot.send_message(
            last_admin_id, f"ℹ️ `{client_id}`: {info_msg}", parse_mode="Markdown"
        )


@msg_dispatcher.register("audio_list")
async def handle_audio_list(
    ws: ServerConnection, client_id: str, data: dict, peer_str: str
) -> None:
    files = data.get("files", [])
    logger.info("Audio list from %s: %d files", client_id, len(files))
    audit("audio_list", client_id=client_id, count=len(files), files=files)
    if bot:
        if files:
            await bot.send_message(
                last_admin_id,
                f"🎵 Аудио файлы на `{client_id}` (нажмите для воспроизведения):",
                reply_markup=make_play_file_keyboard(client_id, files),
                parse_mode="Markdown",
            )
        else:
            await bot.send_message(
                last_admin_id,
                f"🎵 Аудио файлы на `{client_id}`: не найдено.",
                parse_mode="Markdown",
            )


@msg_dispatcher.register("screenshot_result")
async def handle_screenshot_result(
    ws: ServerConnection, client_id: str, data: dict, peer_str: str
) -> None:
    image_data = base64.b64decode(data.get("data", ""))
    audit("screenshot_result", client_id=client_id, bytes=len(image_data))
    logger.info("Received screenshot from %s (%d bytes)", client_id, len(image_data))
    if bot:
        photo = BufferedInputFile(image_data, filename="screenshot.png")
        await bot.send_photo(
            ADMIN_CHAT_ID, photo, caption=f"📸 Скриншот: {client_id}"
        )


@msg_dispatcher.register("webcam_result")
async def handle_webcam_result(
    ws: ServerConnection, client_id: str, data: dict, peer_str: str
) -> None:
    image_data = base64.b64decode(data.get("data", ""))
    audit("webcam_result", client_id=client_id, bytes=len(image_data))
    logger.info("Received webcam photo from %s (%d bytes)", client_id, len(image_data))
    if bot:
        photo = BufferedInputFile(image_data, filename="webcam.png")
        await bot.send_photo(ADMIN_CHAT_ID, photo, caption=f"📷 Камера: {client_id}")


@msg_dispatcher.register("shell_result")
async def handle_shell_result(
    ws: ServerConnection, client_id: str, data: dict, peer_str: str
) -> None:
    output = data.get("output", "(empty)")
    logger.info(
        "Shell result from %s: %r%s",
        client_id,
        output[:80],
        "..." if len(output) > 80 else "",
    )
    audit(
        "shell_result",
        client_id=client_id,
        chars=len(output),
        output=output[:2000],
    )
    if bot:
        MAX_OUTPUT = 3800
        display = output[:MAX_OUTPUT]
        truncated = len(output) > MAX_OUTPUT
        display = (
            display.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
        )
        safe_cid = html.escape(client_id)
        text = f"<b>🐚 {safe_cid}:</b>\n<code>{display}</code>"
        if truncated:
            text += "\n<b>[TRUNCATED]</b>"
        await bot.send_message(last_admin_id, text, parse_mode="HTML")


@msg_dispatcher.register("file_result")
async def handle_file_result(
    ws: ServerConnection, client_id: str, data: dict, peer_str: str
) -> None:
    raw_filename = data.get("filename", "downloaded_file")
    # Защита от path traversal на стороне сервера при сохранении/отправке
    filename = Path(raw_filename).name or "downloaded_file"
    file_bytes = base64.b64decode(data.get("data", ""))
    audit(
        "file_result",
        client_id=client_id,
        filename=filename,
        bytes=len(file_bytes),
    )
    logger.info(
        "Received file '%s' from %s (%d bytes)", filename, client_id, len(file_bytes)
    )
    if bot:
        doc = BufferedInputFile(file_bytes, filename=filename)
        safe_caption = f"📁 Файл от `{client_id.replace('`', '')}`"
        await bot.send_document(
            last_admin_id, doc, caption=safe_caption
        )


@msg_dispatcher.register("clipboard_data")
async def handle_clipboard_data(
    ws: ServerConnection, client_id: str, data: dict, peer_str: str
) -> None:
    text = data.get("text", "")
    logger.info(
        "Clipboard from %s: %r%s",
        client_id,
        text[:80],
        "..." if len(text) > 80 else "",
    )
    audit("clipboard_data", client_id=client_id, chars=len(text))
    if bot and text:
        MAX_CLIP = 3800
        display = text[:MAX_CLIP]
        truncated = len(text) > MAX_CLIP
        display = (
            display.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
        )
        safe_cid = html.escape(client_id)
        msg = f"📋 <b>Буфер обмена</b> [{safe_cid}]:\n<code>{display}</code>"
        if truncated:
            msg += "\n<b>[TRUNCATED]</b>"
        await bot.send_message(last_admin_id, msg, parse_mode="HTML")


# --- WebSocket сервер с аутентификацией ---

async def handle_client(ws: ServerConnection) -> None:
    client_id = "Unknown"
    peer = getattr(ws, "remote_address", None)
    peer_str = f"{peer[0]}:{peer[1]}" if peer else "unknown"
    audit("ws_connect", remote=peer_str)
    logger.info("New incoming WebSocket connection from %s", peer_str)

    try:
        # 1. Рукопожатие и обязательная аутентификация
        try:
            async with asyncio.timeout(HANDSHAKE_TIMEOUT):
                first_msg_raw = await ws.recv()
        except asyncio.TimeoutError:
            logger.warning("Handshake timed out from %s", peer_str)
            audit("ws_auth_timeout", remote=peer_str)
            await ws.close(code=1008, reason="Handshake timeout")
            return

        if isinstance(first_msg_raw, bytes):
            first_msg_raw = first_msg_raw.decode("utf-8", errors="replace")

        try:
            first_msg = json.loads(first_msg_raw)
        except Exception:
            logger.warning("Invalid handshake JSON from %s", peer_str)
            await ws.close(code=1003, reason="Invalid JSON")
            return

        if not isinstance(first_msg, dict):
            logger.warning("Handshake payload is not a dict from %s", peer_str)
            await ws.close(code=1003, reason="Invalid handshake structure")
            return

        if first_msg.get("type") != "sys_info":
            logger.warning(
                "First message is not sys_info from %s: %r", peer_str, first_msg
            )
            audit("ws_auth_invalid_type", remote=peer_str)
            await ws.close(code=1002, reason="Handshake must be sys_info")
            return

        raw_cid = first_msg.get("client_id")
        if not isinstance(raw_cid, str) or not raw_cid.strip():
            client_id = f"node-{secrets.token_hex(4)}"
        else:
            client_id = raw_cid.strip()

        token = first_msg.get("auth_token") or first_msg.get("token")

        # Проверка pre-shared key (защита от несанкционированного доступа и DoS выселения)
        if not token or not secrets.compare_digest(str(token), str(AUTH_TOKEN)):
            logger.warning(
                "Authentication failed for client '%s' from %s", client_id, peer_str
            )
            audit("ws_auth_failed", client_id=client_id, remote=peer_str)
            await ws.close(code=1008, reason="Authentication failed")
            return

        audit("ws_auth_success", client_id=client_id, remote=peer_str)

        # Выселение старого соединения ТОЛЬКО после успешной аутентификации.
        # Сначала регистрируем новое соединение (без секретного токена), чтобы закрытие
        # старого ws в finally не удалило сессию нового ws.
        existing = connected_clients.get(client_id)
        safe_info = {
            k: v for k, v in first_msg.items() if k not in ("auth_token", "token")
        }
        connected_clients[client_id] = {"ws": ws, "info": safe_info}

        if existing and existing["ws"] is not ws:
            logger.info("Evicting stale session for authenticated %s", client_id)
            audit("ws_evict", client_id=client_id, remote=peer_str)
            try:
                await existing["ws"].close(
                    code=1000, reason="Replaced by new connection"
                )
            except Exception:
                pass

        logger.info("Client connected: %s", client_id)
        audit(
            "client_registered",
            client_id=client_id,
            remote=peer_str,
            sys_info={
                k: safe_info.get(k)
                for k in ("os", "os_release", "hostname", "architecture", "user")
            },
        )

        # 2. Обработка последующих сообщений от клиента
        async for message in ws:
            if isinstance(message, bytes):
                logger.warning("Ignoring binary frame from %s", client_id)
                continue
            try:
                data = json.loads(message)
            except json.JSONDecodeError:
                logger.warning("Ignoring invalid JSON from %s", client_id)
                continue
            await msg_dispatcher.dispatch(ws, client_id, data, peer_str)

    except websockets.ConnectionClosed:
        pass
    except Exception as e:
        logger.error("Error handling client %s: %s", client_id, e)
        audit("ws_error", client_id=client_id, remote=peer_str, error=str(e)[:500])
    finally:
        entry = connected_clients.get(client_id)
        if entry and entry["ws"] is ws:
            del connected_clients[client_id]
            logger.info("Client disconnected: %s", client_id)
            audit("ws_disconnect", client_id=client_id, remote=peer_str)


async def run_ws_server():
    # max_size=100MB позволяет безопасно передавать файлы до 50MB в Base64 без разрыва соединения
    async with websockets.serve(
        handle_client, HOST, PORT, max_size=100 * 1024 * 1024
    ):
        logger.info("WebSocket server started on %s:%s", HOST, PORT)
        await asyncio.get_running_loop().create_future()


async def run_telegram_bot(
    initial_backoff: float = 3.0, max_backoff: float = 60.0
) -> None:
    """Супервизор Telegram-бота с автоматическим восстановлением при сетевых ошибках."""
    global bot
    if not bot:
        logger.warning("Bot instance is None. Telegram bot disabled.")
        return

    logger.info("Starting Telegram bot supervisor...")
    backoff = initial_backoff

    while True:
        try:
            # Если aiohttp-сессия была закрыта, пересоздаем её перед повторным стартом
            bot_session = getattr(bot, "session", None)
            if (
                bot_session
                and getattr(bot_session, "_session", None)
                and bot_session._session.closed
            ):
                bot_proxy = getattr(bot_session, "proxy", None)
                bot.session = AiohttpSession(proxy=bot_proxy) if bot_proxy else AiohttpSession()

            logger.info("Starting Telegram bot polling...")
            await dp.start_polling(
                bot, handle_signals=False, close_bot_session=False
            )
            logger.info("Telegram bot polling stopped normally.")
            break
        except asyncio.CancelledError:
            logger.info("Telegram bot task cancelled.")
            raise
        except Exception as exc:
            logger.error(
                "Telegram bot polling crashed: %s. Reconnecting in %.1fs...",
                exc,
                backoff,
                exc_info=True,
            )
            audit("telegram_bot_error", error=str(exc))
            try:
                await asyncio.sleep(backoff)
            except asyncio.CancelledError:
                logger.info("Telegram bot sleep cancelled.")
                raise
            backoff = min(backoff * 2, max_backoff)


async def terminal_input_handler(
    stop_event: Optional[asyncio.Event] = None,
) -> None:
    loop = asyncio.get_running_loop()
    logger.info("Terminal commands available: list, exit, quit")

    def _read_stdin() -> Optional[str]:
        if sys.platform != "win32" and hasattr(sys.stdin, "fileno"):
            try:
                while stop_event is None or not stop_event.is_set():
                    r, _, _ = select.select([sys.stdin], [], [], 0.25)
                    if r:
                        return sys.stdin.readline()
                return None
            except Exception:
                pass
        return sys.stdin.readline()

    while stop_event is None or not stop_event.is_set():
        try:
            line = await loop.run_in_executor(None, _read_stdin)
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.warning("Terminal input error: %s", exc)
            return

        if line is None:
            break

        if not line:
            # EOF получен (запуск в фоне, через systemd, без tty или /dev/null)
            logger.info("Terminal input EOF reached. Terminal handler stopping.")
            return

        cmd = line.strip().lower()
        if not cmd:
            continue

        if cmd in {"exit", "quit"}:
            logger.info("Shutdown requested from terminal...")
            current = asyncio.current_task()
            for task in asyncio.all_tasks():
                if task is not current:
                    task.cancel()
            return

        if cmd == "list":
            list_clients()
            continue


async def main() -> None:
    global bot
    logging.getLogger("websockets.server").setLevel(logging.CRITICAL)

    tg_proxy = os.environ.get("TELEGRAM_PROXY")
    if not tg_proxy:
        # Автоматическая проверка локальных прокси (127.0.0.1:10809, 192.168.1.106:8888, socks5://127.0.0.1:10808)
        import socket
        from urllib.parse import urlparse
        for cand in ["http://127.0.0.1:10809", "socks5://127.0.0.1:10808", "http://192.168.1.106:8888"]:
            try:
                parsed = urlparse(cand)
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.settimeout(0.4)
                s.connect((parsed.hostname, parsed.port))
                s.close()
                tg_proxy = cand
                logger.info("Auto-detected Telegram proxy: %s", tg_proxy)
                break
            except Exception:
                pass

    try:
        if tg_proxy:
            logger.info("Initializing Telegram bot with proxy: %s", tg_proxy)
            session = AiohttpSession(proxy=tg_proxy)
        else:
            session = AiohttpSession()
        bot = Bot(token=TELEGRAM_TOKEN, session=session)
    except Exception as exc:
        logger.error(
            "Failed to initialize Telegram bot: %s. Running in WS-only mode.", exc
        )
        bot = None

    term_stop_event = asyncio.Event()
    ws_task = asyncio.create_task(run_ws_server(), name="ws_server")
    tg_task = asyncio.create_task(run_telegram_bot(), name="telegram_bot")
    term_task = asyncio.create_task(
        terminal_input_handler(term_stop_event), name="terminal_input"
    )

    try:
        # WS сервер — основной жизненный цикл. Сбои Telegram или терминала изолированы.
        await ws_task
    except asyncio.CancelledError:
        pass
    except Exception as exc:
        logger.critical(
            "WebSocket server raised fatal exception: %s", exc, exc_info=True
        )
    finally:
        term_stop_event.set()
        for t in (tg_task, term_task, ws_task):
            if not t.done():
                t.cancel()
        await asyncio.gather(tg_task, term_task, ws_task, return_exceptions=True)
        if bot and bot.session:
            try:
                await bot.session.close()
            except Exception:
                pass


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass