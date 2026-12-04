"""Owner-only commands."""

import asyncio
import html
import os
import shutil
import stat
import sys
import time
from functools import partial
from io import BytesIO
from pathlib import Path
from typing import Any

import psutil
from pyrogram import filters
from pyrogram.client import Client
from pyrogram.enums import ParseMode
from pyrogram.errors import MessageNotModified
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from Thunder import StartTime, __version__
from Thunder.bot import StreamBot, client_bot_ids, client_keys, multi_clients, work_loads
from Thunder.utils.bot_utils import get_user, reply
from Thunder.utils.broadcast import broadcast_message
from Thunder.utils.database import db
from Thunder.utils.flood_wait import with_flood_retry
from Thunder.utils.human_readable import humanbytes
from Thunder.utils.logger import LOG_FILE, listener, logger
from Thunder.utils.messages import (
    MSG_ADMIN_AUTH_LIST_HEADER,
    MSG_ADMIN_NO_BAN_REASON,
    MSG_ADMIN_USER_BANNED,
    MSG_ADMIN_USER_UNBANNED,
    MSG_AUTH_USER_INFO,
    MSG_AUTHORIZE_FAILED,
    MSG_AUTHORIZE_SUCCESS,
    MSG_AUTHORIZE_USAGE,
    MSG_BAN_REASON_SUFFIX,
    MSG_BAN_USAGE,
    MSG_BROADCAST_USAGE,
    MSG_BUTTON_CLOSE,
    MSG_CANNOT_BAN_OWNER,
    MSG_CHANNEL_BANNED,
    MSG_CHANNEL_BANNED_REASON_SUFFIX,
    MSG_CHANNEL_NOT_BANNED,
    MSG_CHANNEL_UNBANNED,
    MSG_DB_ERROR,
    MSG_DB_STATS,
    MSG_DEAUTHORIZE_FAILED,
    MSG_DEAUTHORIZE_SUCCESS,
    MSG_DEAUTHORIZE_USAGE,
    MSG_DOCTOR_FAILED,
    MSG_DOCTOR_RUNNING,
    MSG_ERROR_GENERIC,
    MSG_INVALID_BROADCAST_CMD,
    MSG_INVALID_USER_ID,
    MSG_LOG_FILE_CAPTION,
    MSG_LOG_FILE_EMPTY,
    MSG_LOG_FILE_MISSING,
    MSG_NO_AUTH_USERS,
    MSG_RESTARTING,
    MSG_SHELL_ERROR,
    MSG_SHELL_EXECUTING,
    MSG_SHELL_NO_OUTPUT,
    MSG_SHELL_OUTPUT,
    MSG_SHELL_OUTPUT_STDERR,
    MSG_SHELL_OUTPUT_STDOUT,
    MSG_SHELL_USAGE,
    MSG_SPEEDTEST_ERROR,
    MSG_SPEEDTEST_INIT,
    MSG_SPEEDTEST_RESULT,
    MSG_STATUS_ERROR,
    MSG_SYSTEM_STATS,
    MSG_SYSTEM_STATUS,
    MSG_UNBAN_USAGE,
    MSG_USER_BANNED_NOTIFICATION,
    MSG_USER_NOT_IN_BAN_LIST,
    MSG_USER_UNBANNED_NOTIFICATION,
    MSG_WORKLOAD_ITEM,
)
from Thunder.utils.time_format import get_readable_time
from Thunder.utils.tokens import authorize, deauthorize, list_allowed
from Thunder.vars import Var

owner_filter = filters.private & filters.user(Var.OWNER_ID)

_MARKDOWN_ESCAPE_TRANS = str.maketrans({
    "\\": "\\\\",
    "_": "\\_",
    "*": "\\*",
    "[": "\\[",
    "]": "\\]",
    "`": "\\`",
})


def _escape_markdown(text: str) -> str:
    return text.translate(_MARKDOWN_ESCAPE_TRANS)


TELEGRAM_MESSAGE_LIMIT = 4096


def _chunk_telegram_text(text: str) -> list[str]:
    """Split plain text so each escaped ``<pre>`` chunk fits Telegram."""
    capacity = TELEGRAM_MESSAGE_LIMIT - len("<pre></pre>")
    escaped_lengths = {"&": 5, "<": 4, ">": 4, '"': 6, "'": 6}
    chunks = []
    current = []
    current_length = 0
    for char in text:
        # Telegram's limit is measured in UTF-16 code units, not Python code points.
        char_length = escaped_lengths.get(char, 2 if ord(char) > 0xFFFF else 1)
        if current and current_length + char_length > capacity:
            chunks.append("".join(current))
            current = []
            current_length = 0
        current.append(char)
        current_length += char_length
    if current or not chunks:
        chunks.append("".join(current))
    return chunks


async def _run_secondary_client_checks(report) -> None:
    """Check independent clients concurrently while preserving report order."""
    from Thunder.utils import preflight

    entries = [
        (client_id, client, client_keys.get(client_id, f"Client {client_id}"))
        for client_id, client in sorted(multi_clients.items())
        if client_id != 0
    ]

    async def check(entry):
        client_id, client, key = entry
        try:
            return await preflight.check_secondary_client(
                client, key, Var.BIN_CHANNEL, client_bot_ids.get(client_id))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Doctor: check for {key} raised: {e}", exc_info=True)
            return [(preflight.WARN, f"⚠ {key}: could not be checked. See the log.")]

    outcomes = await asyncio.gather(*(check(entry) for entry in entries), return_exceptions=True)
    for outcome in outcomes:
        if isinstance(outcome, asyncio.CancelledError):
            raise outcome
        if isinstance(outcome, BaseException):
            logger.error("A secondary configuration check raised unexpectedly", exc_info=outcome)
            report.add(preflight.WARN, "⚠ Some secondary clients could not be checked. See the log.")
        else:
            report.extend(outcome)


async def _send_with_flood_retry(operation) -> None:
    await with_flood_retry(operation, attempts=3)


async def _deliver_doctor_report(status_msg, message, rendered: str) -> None:
    """Deliver every chunk, falling back to a reply if the status edit fails."""
    for index, chunk in enumerate(_chunk_telegram_text(rendered)):
        text = f"<pre>{html.escape(chunk)}</pre>"
        sender = status_msg.edit_text if index == 0 else message.reply_text

        try:
            await _send_with_flood_retry(partial(sender, text, parse_mode=ParseMode.HTML))
        except MessageNotModified:
            pass
        except Exception as exc:
            logger.warning(f"Could not deliver the doctor report: {type(exc).__name__}: {exc}")
            if index == 0:
                try:
                    await _send_with_flood_retry(
                        partial(message.reply_text, text, parse_mode=ParseMode.HTML)
                    )
                except Exception:
                    pass


@StreamBot.on_message(filters.command("users") & owner_filter)
async def get_total_users(client: Client, message: Message):
    try:
        total = await db.total_users_count()
        await reply(message,
                    text=MSG_DB_STATS.format(total_users=total),
                    parse_mode=ParseMode.MARKDOWN,
                    reply_markup=InlineKeyboardMarkup(
                        [[InlineKeyboardButton(MSG_BUTTON_CLOSE, callback_data="close_panel")]]))
    except Exception as e:
        logger.error(f"Error in get_total_users: {e}", exc_info=True)
        await reply(message, text=MSG_DB_ERROR)


@StreamBot.on_message(filters.command("broadcast") & owner_filter)
async def broadcast_handler(client: Client, message: Message):
    mode = "all"
    command = message.command
    if not command:
        return await reply(message, text=MSG_INVALID_BROADCAST_CMD)
    if len(command) > 1:
        arg = command[1].lower().strip()
        if arg in ("help", "--help", "-h"):
            return await reply(message, text=MSG_BROADCAST_USAGE, parse_mode=ParseMode.MARKDOWN)
        if arg == "authorized":
            mode = "authorized"
        elif arg == "regular":
            mode = "regular"
        else:
            safe_arg = arg.replace("`", "'")
            await reply(
                message,
                text=f"❌ **Invalid argument:** `{safe_arg}`\n\n{MSG_BROADCAST_USAGE}",
                parse_mode=ParseMode.MARKDOWN
            )
            return

    if not message.reply_to_message:
        return await reply(message, text=MSG_INVALID_BROADCAST_CMD)

    await broadcast_message(client, message, mode=mode)


@StreamBot.on_message(filters.command("status") & owner_filter)
async def show_status(client: Client, message: Message):
    try:
        uptime_str = get_readable_time(int(time.time() - StartTime))
        workload_items = ""
        sorted_workloads = sorted(work_loads.items(), key=lambda item: item[0])
        for client_id, load_val in sorted_workloads:
            workload_items += MSG_WORKLOAD_ITEM.format(
                bot_name=f"🔹 Client {client_id}", load=load_val)

        total_workload = sum(work_loads.values())
        status_text_str = MSG_SYSTEM_STATUS.format(
            uptime=uptime_str, active_bots=len(multi_clients),
            total_workload=total_workload, workload_items=workload_items,
            version=__version__)
        await reply(message,
                    text=status_text_str,
                    parse_mode=ParseMode.MARKDOWN,
                    reply_markup=InlineKeyboardMarkup(
                        [[InlineKeyboardButton(MSG_BUTTON_CLOSE, callback_data="close_panel")]]))
    except Exception as e:
        logger.error(f"Error in show_status: {e}", exc_info=True)
        await reply(message, text=MSG_STATUS_ERROR)


def _collect_system_stats() -> tuple[float, Any, float, int | None, Any, Any, Any]:
    return (
        psutil.boot_time(),
        psutil.net_io_counters(),
        psutil.cpu_percent(interval=0.5),
        psutil.cpu_count(logical=False),
        psutil.cpu_freq(),
        psutil.virtual_memory(),
        psutil.disk_usage("."),
    )


@StreamBot.on_message(filters.command("stats") & owner_filter)
async def show_stats(client: Client, message: Message):
    try:
        (
            sys_uptime,
            net_io_counters,
            cpu_percent,
            cpu_cores,
            cpu_freq,
            ram_info,
            disk,
        ) = await asyncio.to_thread(_collect_system_stats)
        sys_uptime_str = get_readable_time(int(time.time() - sys_uptime))
        bot_uptime_str = get_readable_time(int(time.time() - StartTime))
        cpu_freq_ghz = f"{cpu_freq.current / 1000:.2f}" if cpu_freq else "N/A"
        ram_total = humanbytes(ram_info.total)
        ram_used = humanbytes(ram_info.used)
        ram_free = humanbytes(ram_info.free)

        stats_text_val = MSG_SYSTEM_STATS.format(
            sys_uptime=sys_uptime_str,
            bot_uptime=bot_uptime_str,
            cpu_percent=cpu_percent,
            cpu_cores=cpu_cores,
            cpu_freq=cpu_freq_ghz,
            ram_total=ram_total,
            ram_used=ram_used,
            ram_free=ram_free,
            disk_percent=disk.percent,
            total=humanbytes(disk.total),
            used=humanbytes(disk.used),
            free=humanbytes(disk.free),
            upload=humanbytes(net_io_counters.bytes_sent if net_io_counters else 0),
            download=humanbytes(net_io_counters.bytes_recv if net_io_counters else 0)
        )

        await reply(message,
                    text=stats_text_val,
                    parse_mode=ParseMode.MARKDOWN,
                    reply_markup=InlineKeyboardMarkup(
                        [[InlineKeyboardButton(MSG_BUTTON_CLOSE, callback_data="close_panel")]]))
    except Exception as e:
        logger.error(f"Error in show_stats: {e}", exc_info=True)
        await reply(message, text=MSG_STATUS_ERROR)


def _flush_for_exec() -> None:
    """Drain queued logs and stdio buffers before os.execv replaces this process."""
    try:
        if getattr(listener, "_thread", None) is not None:
            listener.stop()
    except Exception:
        pass
    for stream in (sys.stdout, sys.stderr):
        if stream is not None:
            try:
                stream.flush()
            except Exception:
                pass


def _exec_restart() -> None:
    """Replace the running process via thunder.sh when available, else Python directly."""
    # Prefer thunder.sh for updates; otherwise restart Python directly.
    repo_dir = Path(__file__).resolve().parents[3]
    script = repo_dir / "thunder.sh"
    bash = shutil.which("bash")
    extra_args = sys.argv[1:]
    try:
        previous_cwd: str | None = os.getcwd()
    except OSError:
        previous_cwd = None
    os.chdir(repo_dir)
    try:
        # Flush only once exec is imminent: a failed exec must leave logging on.
        if os.name != "nt" and bash and script.is_file():
            _flush_for_exec()
            os.execv(bash, ["bash", str(script), *extra_args])
        _flush_for_exec()
        os.execv(sys.executable, [sys.executable, "-m", "Thunder", *extra_args])
    except OSError:
        if previous_cwd is not None:
            try:
                os.chdir(previous_cwd)
            except OSError:
                pass
        raise


def _log_file_state() -> str | None:
    try:
        st = os.stat(LOG_FILE)
    except (FileNotFoundError, NotADirectoryError):
        return MSG_LOG_FILE_MISSING
    if not stat.S_ISREG(st.st_mode):
        return MSG_LOG_FILE_MISSING
    if st.st_size == 0:
        return MSG_LOG_FILE_EMPTY
    return None


@StreamBot.on_message(filters.command("restart") & owner_filter)
async def restart_bot(client: Client, message: Message):
    chat = message.chat
    if chat is None or chat.id is None:
        await reply(message, text=MSG_ERROR_GENERIC)
        return
    msg = await reply(message, text=MSG_RESTARTING)
    await db.add_restart_message(msg.id, chat.id)

    try:
        _exec_restart()
    except OSError as e:
        if getattr(listener, "_thread", None) is None:
            listener.start()
        logger.error(f"Could not restart the bot: {e}", exc_info=True)
        await reply(message, text=MSG_ERROR_GENERIC)


@StreamBot.on_message(filters.command("log") & owner_filter)
async def send_logs(client: Client, message: Message):
    try:
        problem = await asyncio.to_thread(_log_file_state)
        if problem is not None:
            await reply(message, text=problem)
            return

        await _send_with_flood_retry(
            lambda: message.reply_document(LOG_FILE, caption=MSG_LOG_FILE_CAPTION)
        )
    except Exception as e:
        logger.error(f"Error sending log file: {e}", exc_info=True)
        await reply(message, text=MSG_ERROR_GENERIC)


@StreamBot.on_message(filters.command("authorize") & owner_filter)
async def authorize_command(client: Client, message: Message):
    command = message.command or []
    if len(command) != 2:
        return await reply(
            message, text=MSG_AUTHORIZE_USAGE, parse_mode=ParseMode.MARKDOWN)
    if message.from_user is None:
        return await reply(message, text=MSG_ERROR_GENERIC)

    try:
        user_id = int(command[1])
        success = await authorize(user_id, message.from_user.id)
        await reply(message,
                    text=(MSG_AUTHORIZE_SUCCESS.format(user_id=user_id)
                          if success else MSG_AUTHORIZE_FAILED.format(user_id=user_id)))
    except ValueError:
        await reply(message, text=MSG_INVALID_USER_ID)
    except Exception as e:
        logger.error(f"Error in authorize_command: {e}", exc_info=True)
        await reply(message, text=MSG_ERROR_GENERIC)


@StreamBot.on_message(filters.command("deauthorize") & owner_filter)
async def deauthorize_command(client: Client, message: Message):
    command = message.command or []
    if len(command) != 2:
        return await reply(
            message, text=MSG_DEAUTHORIZE_USAGE, parse_mode=ParseMode.MARKDOWN)

    try:
        user_id = int(command[1])
        success = await deauthorize(user_id)
        await reply(message,
                    text=(MSG_DEAUTHORIZE_SUCCESS.format(user_id=user_id)
                          if success else MSG_DEAUTHORIZE_FAILED.format(user_id=user_id)))
    except ValueError:
        await reply(message, text=MSG_INVALID_USER_ID)
    except Exception as e:
        logger.error(f"Error in deauthorize_command: {e}", exc_info=True)
        await reply(message, text=MSG_ERROR_GENERIC)


@StreamBot.on_message(filters.command("listauth") & owner_filter)
async def list_authorized_command(client: Client, message: Message):
    users = await list_allowed()
    if not users:
        return await reply(
            message, text=MSG_NO_AUTH_USERS)

    text = MSG_ADMIN_AUTH_LIST_HEADER
    for i, user in enumerate(users, 1):
        display_name = "Unknown"
        try:
            tg_user = await get_user(client, user["user_id"])
            if tg_user is not None:
                raw_display_name = f"@{tg_user.username}" if tg_user.username else tg_user.first_name or "Unknown"
                display_name = _escape_markdown(raw_display_name)
        except Exception:
            logger.error("Failed to fetch tg_user for user_id=%s", user["user_id"], exc_info=True)

        text += MSG_AUTH_USER_INFO.format(
            i=i,
            display_name=display_name,
            user_id=user["user_id"],
            authorized_by=user["authorized_by"],
            auth_time=user["authorized_at"]
        )

    await reply(message,
                text=text,
                parse_mode=ParseMode.MARKDOWN,
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton(MSG_BUTTON_CLOSE, callback_data="close_panel")]]))


@StreamBot.on_message(filters.command("ban") & owner_filter)
async def ban_command(client: Client, message: Message):
    command = message.command or []
    if len(command) < 2:
        return await reply(message, text=MSG_BAN_USAGE)

    try:
        target_id = int(command[1])
        reason = " ".join(command[2:]) or MSG_ADMIN_NO_BAN_REASON
        banned_by_id = message.from_user.id if message.from_user else None

        if target_id == Var.OWNER_ID:
            return await reply(message, text=MSG_CANNOT_BAN_OWNER)

        if target_id < 0:
            await db.add_banned_channel(
                channel_id=target_id,
                reason=reason,
                banned_by=banned_by_id
            )
            text = MSG_CHANNEL_BANNED.format(channel_id=target_id)
            if reason != MSG_ADMIN_NO_BAN_REASON:
                text += MSG_CHANNEL_BANNED_REASON_SUFFIX.format(reason=reason)
            await reply(message, text=text)
            try:
                await _send_with_flood_retry(lambda: client.leave_chat(target_id))
            except Exception as e:
                logger.warning(f"Could not leave banned channel {target_id}: {e}", exc_info=True)
        else:
            await db.add_banned_user(
                user_id=target_id,
                reason=reason,
                banned_by=banned_by_id
            )
            text = MSG_ADMIN_USER_BANNED.format(user_id=target_id)
            if reason != MSG_ADMIN_NO_BAN_REASON:
                text += MSG_BAN_REASON_SUFFIX.format(reason=reason)
            await reply(message, text=text)
            try:
                await _send_with_flood_retry(
                    lambda: client.send_message(target_id, MSG_USER_BANNED_NOTIFICATION)
                )
            except Exception as e:
                logger.warning(f"Could not notify banned user {target_id}: {e}", exc_info=True)

    except ValueError:
        await reply(message, text=MSG_INVALID_USER_ID)
    except Exception as e:
        logger.error(f"Error in ban_command: {e}", exc_info=True)
        await reply(message, text=MSG_ERROR_GENERIC)


@StreamBot.on_message(filters.command("unban") & owner_filter)
async def unban_command(client: Client, message: Message):
    command = message.command or []
    if len(command) != 2:
        return await reply(message, text=MSG_UNBAN_USAGE)

    try:
        target_id = int(command[1])

        if target_id < 0:
            if await db.remove_banned_channel(channel_id=target_id):
                await reply(message, text=MSG_CHANNEL_UNBANNED.format(channel_id=target_id))
            else:
                await reply(message, text=MSG_CHANNEL_NOT_BANNED.format(channel_id=target_id))
        else:
            if await db.remove_banned_user(user_id=target_id):
                await reply(message, text=MSG_ADMIN_USER_UNBANNED.format(user_id=target_id))
                try:
                    await _send_with_flood_retry(
                        lambda: client.send_message(target_id, MSG_USER_UNBANNED_NOTIFICATION)
                    )
                except Exception as e:
                    logger.warning(f"Could not notify unbanned user {target_id}: {e}", exc_info=True)
            else:
                await reply(message, text=MSG_USER_NOT_IN_BAN_LIST.format(user_id=target_id))
    except ValueError:
        await reply(message, text=MSG_INVALID_USER_ID)
    except Exception as e:
        logger.error(f"Error in unban_command: {e}", exc_info=True)
        await reply(message, text=MSG_ERROR_GENERIC)


def _shell_caption(command: str, limit: int = 1024) -> str:
    """Keep document captions within Telegram's limit without splitting HTML entities."""
    caption = MSG_SHELL_OUTPUT.format(command=html.escape(command))
    if len(caption) <= limit:
        return caption
    budget = max(0, limit - len(MSG_SHELL_OUTPUT.format(command="...")))
    snippet = command[:budget]
    while snippet:
        candidate = MSG_SHELL_OUTPUT.format(command=html.escape(f"{snippet}..."))
        if len(candidate) <= limit:
            return candidate
        snippet = snippet[: len(snippet) - max(1, (len(candidate) - limit + 3) // 4)]
    return MSG_SHELL_OUTPUT.format(command="...")[:limit]


@StreamBot.on_message(filters.command("shell") & owner_filter)
async def run_shell_command(client: Client, message: Message):
    args = message.command or []
    if len(args) < 2:
        return await reply(
            message, text=MSG_SHELL_USAGE, parse_mode=ParseMode.HTML)

    command = " ".join(args[1:])
    status_msg = await reply(
        message,
        text=MSG_SHELL_EXECUTING.format(command=html.escape(command)),
        parse_mode=ParseMode.HTML,
    )

    try:
        process = await asyncio.create_subprocess_shell(
            command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )

        stdout, stderr = await process.communicate()

        output = ""
        if stdout:
            output += MSG_SHELL_OUTPUT_STDOUT.format(
                output=html.escape(stdout.decode(errors="ignore")))
        if stderr:
            output += MSG_SHELL_OUTPUT_STDERR.format(
                error=html.escape(stderr.decode(errors="ignore")))

        output = output.strip() or MSG_SHELL_NO_OUTPUT

        await _send_with_flood_retry(status_msg.delete)

        if len(output) > 4096:
            file = BytesIO(output.encode())
            file.name = "shell_output.txt"
            await _send_with_flood_retry(
                lambda: message.reply_document(
                    file,
                    caption=_shell_caption(command),
                    parse_mode=ParseMode.HTML,
                )
            )
        else:
            await reply(message, text=output, parse_mode=ParseMode.HTML)

    except Exception as e:
        error_text = MSG_SHELL_ERROR.format(error=html.escape(str(e)))
        try:
            try:
                await _send_with_flood_retry(
                    lambda: status_msg.edit_text(error_text, parse_mode=ParseMode.HTML)
                )
            except MessageNotModified:
                pass
        except Exception:
            await reply(message, text=error_text, parse_mode=ParseMode.HTML)


@StreamBot.on_message(filters.command("doctor") & owner_filter)
async def doctor_command(client: Client, message: Message):
    """Re-run startup checks."""
    status_msg = await reply(message, text=MSG_DOCTOR_RUNNING)
    from Thunder.utils import preflight

    report = preflight.Report()
    configuration_report = preflight.Report()
    secondary_report = preflight.Report()
    outcomes = await asyncio.gather(
        preflight.verify_configuration(configuration_report),
        preflight.check_public_url(Var.URL, StreamBot.me.username if StreamBot.me else None),
        # Drift is caught against the keys recorded at boot, never re-derived here.
        _run_secondary_client_checks(secondary_report),
        return_exceptions=True,
    )

    report.extend(configuration_report.results)
    if isinstance(outcomes[0], BaseException):
        if isinstance(outcomes[0], asyncio.CancelledError):
            raise outcomes[0]
        logger.error(f"Doctor: configuration checks raised: {outcomes[0]}", exc_info=outcomes[0])
        report.add(preflight.WARN, "⚠ Some configuration checks could not run. See the log.")

    if isinstance(outcomes[1], BaseException):
        if isinstance(outcomes[1], asyncio.CancelledError):
            raise outcomes[1]
        logger.error(f"Doctor: public URL check raised: {outcomes[1]}", exc_info=outcomes[1])
        report.add(preflight.WARN, "⚠ The public URL could not be checked. See the log.")
    else:
        report.extend(outcomes[1])

    report.extend(secondary_report.results)
    if isinstance(outcomes[2], BaseException):
        if isinstance(outcomes[2], asyncio.CancelledError):
            raise outcomes[2]
        logger.error(f"Doctor: secondary checks raised: {outcomes[2]}", exc_info=outcomes[2])
        report.add(preflight.WARN, "⚠ Some secondary clients could not be checked. See the log.")

    try:
        rendered = report.render(verbose=True, diagnostic=True)
    except Exception as e:
        logger.error(f"Error in doctor_command: {e}", exc_info=True)
        rendered = MSG_DOCTOR_FAILED

    await _deliver_doctor_report(status_msg, message, rendered)


@StreamBot.on_message(filters.command("speedtest") & owner_filter)
async def speedtest_command(client: Client, message: Message):
    status_msg = await reply(message, text=MSG_SPEEDTEST_INIT)
    try:
        from Thunder.utils.speedtest import run_speedtest

        result_dict, image_url = await run_speedtest()
        if result_dict is None:
            try:
                await _send_with_flood_retry(lambda: status_msg.edit_text(MSG_SPEEDTEST_ERROR))
            except MessageNotModified:
                pass
            return

        result_text = _format_speedtest_result(result_dict)
        await _send_result(message, status_msg, result_text, image_url)
    except Exception as e:
        logger.error(f"Error in speedtest_command: {e}", exc_info=True)
        try:
            try:
                await _send_with_flood_retry(lambda: status_msg.edit_text(MSG_SPEEDTEST_ERROR))
            except MessageNotModified:
                pass
        except Exception:
            await reply(message, text=MSG_SPEEDTEST_ERROR)


def _format_speedtest_result(result_dict: dict) -> str:
    s, c = result_dict["server"], result_dict["client"]
    return MSG_SPEEDTEST_RESULT.format(
        download_mbps=_fmt(result_dict["download_mbps"]),
        upload_mbps=_fmt(result_dict["upload_mbps"]),
        download_bps=humanbytes(result_dict["download_bps"]),
        upload_bps=humanbytes(result_dict["upload_bps"]),
        ping=_fmt(result_dict["ping"]),
        timestamp=result_dict["timestamp"],
        bytes_sent=humanbytes(result_dict["bytes_sent"]),
        bytes_received=humanbytes(result_dict["bytes_received"]),
        server_name=s["name"],
        server_country=f"{s['country']} ({s['cc']})",
        server_sponsor=s["sponsor"],
        server_latency=_fmt(s["latency"]),
        server_lat=_fmt(s["lat"], 4),
        server_lon=_fmt(s["lon"], 4),
        client_ip=c["ip"],
        client_lat=_fmt(c["lat"], 4),
        client_lon=_fmt(c["lon"], 4),
        client_isp=c["isp"],
        client_isprating=c["isprating"],
        client_country=c["country"]
    )


async def _send_result(message: Message, status_msg: Message, result_text: str, image_url: str | None):
    if image_url:
        await _send_with_flood_retry(
            lambda: message.reply_photo(image_url, caption=result_text, parse_mode=ParseMode.MARKDOWN)
        )
        await _send_with_flood_retry(status_msg.delete)
    else:
        try:
            await _send_with_flood_retry(
                lambda: status_msg.edit_text(result_text, parse_mode=ParseMode.MARKDOWN)
            )
        except MessageNotModified:
            pass


def _fmt(value, decimals: int = 2) -> str:
    return f"{float(value):.{decimals}f}"
