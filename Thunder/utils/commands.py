"""Registers the bot command list with Telegram."""

from pyrogram.types import BotCommand

from Thunder.bot import StreamBot
from Thunder.utils.flood_wait import with_flood_retry
from Thunder.utils.logger import logger
from Thunder.vars import Var


def get_commands():
    command_descriptions = {
        "start": "Start the bot and get a welcome message",
        "link": "(Group) Generate a direct link for a file or batch",
        "dc": "Retrieve the data center (DC) information of a user or file",
        "ping": "Check the bot's status and response time",
        "about": "Get information about the bot",
        "help": "Show help and usage instructions",
        "status": "(Admin) View bot details and current workload",
        "stats": "(Admin) View usage statistics and resource consumption",
        "broadcast": "(Admin) Send a message to all users",
        "ban": "(Admin) Ban a user",
        "unban": "(Admin) Unban a user",
        "log": "(Admin) Send bot logs",
        "restart": "(Admin) Restart the bot",
        "shell": "(Admin) Execute a shell command",
        "doctor": "(Admin) Re-check the configuration without restarting",
        "users": "(Admin) Show the total number of users",
        "authorize": "(Admin) Grant permanent access to a user",
        "deauthorize": "(Admin) Remove permanent access from a user",
        "listauth": "(Admin) List all authorized users"
    }
    return [BotCommand(name, desc) for name, desc in command_descriptions.items()]


async def set_commands() -> bool:
    """True only when Telegram accepted the command list."""
    if not Var.SET_COMMANDS:
        return False
    try:
        await with_flood_retry(lambda: StreamBot.set_bot_commands(get_commands()))
        return True
    except Exception as e:
        logger.error(f"Failed to set bot commands: {e}", exc_info=True)
        return False
