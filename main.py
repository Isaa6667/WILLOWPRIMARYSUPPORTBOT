"""Entry point: python main.py"""

import logging
import os
from pathlib import Path
import sys

import discord
from dotenv import load_dotenv

from modmail.bot import ModmailBot
from modmail.config import ConfigError, load_config
from modmail.database import Database

ROOT = Path(__file__).resolve().parent


def main() -> None:
    load_dotenv(ROOT / ".env")
    token = os.getenv("DISCORD_TOKEN", "").strip()
    guild_id = os.getenv("GUILD_ID", "").strip()
    if not token or not guild_id.isdigit():
        sys.exit("Set DISCORD_TOKEN and GUILD_ID in the .env file. See .env.example.")
    try:
        config = load_config(ROOT / (os.getenv("CONFIG_FILE") or "config.yaml"))
        config.check_ready()
    except ConfigError as error:
        sys.exit(f"Configuration problem: {error}")
    database = Database(ROOT / (os.getenv("DATABASE_FILE") or "data/modmail.db"))
    discord.utils.setup_logging(level=logging.INFO)
    try:
        ModmailBot(config, database, int(guild_id)).run(token, log_handler=None)
    except discord.LoginFailure:
        sys.exit("Discord rejected the token. Reset it in the Developer Portal and update .env.")
    except discord.PrivilegedIntentsRequired:
        sys.exit("Enable Server Members Intent and Message Content Intent in the Developer Portal, under Bot.")


if __name__ == "__main__":
    main()
