import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re

import pytest
import yaml

from modmail.config import ConfigError, fill, load_config, parse_config
from modmail.database import Database
from modmail.transcripts import render

ROOT = Path(__file__).resolve().parent.parent
CONFIGS = [ROOT / "config.yaml", *sorted((ROOT / "presets").glob("*.yaml"))]


def raw():
    return yaml.safe_load((ROOT / "presets/general.yaml").read_text(encoding="utf-8"))


@pytest.mark.parametrize("path", CONFIGS, ids=lambda p: p.name)
def test_supplied_configs_load(path):
    assert load_config(path).departments


@pytest.mark.parametrize("section, key, value", [
    ("brand", "color", "blue"), ("brand", "logo_url", "http://x.com/a.png"), ("brand", "colour", "#000000"),
    ("tickets", "internal_prefix", " "),
    ("tickets", "command_prefix", "/"), ("tickets", "command_prefix", "a"), ("tickets", "ask_for_rating", "yes"),
    ("tickets", "inactivity_close_hours", -1), ("business_hours", "timezone", "Nowhere/City"),
    ("business_hours", "monday", "17:00-09:00"), ("messages", "greeting", ""),
])
def test_bad_settings_are_rejected(section, key, value):
    data = raw()
    data[section][key] = value
    with pytest.raises(ConfigError):
        parse_config(data)


def test_duplicate_departments_are_rejected():
    data = raw()
    data["departments"].append(data["departments"][0])
    with pytest.raises(ConfigError):
        parse_config(data)


def test_fill_leaves_unknown_braces():
    assert fill("{company} {other} {", company="Acme {ticket}") == "Acme {ticket} {other} {"


def test_business_hours():
    hours = parse_config(raw()).hours  # New York, UTC-5 in January
    friday = datetime(2026, 1, 9, 21, 30, tzinfo=timezone.utc)  # 16:30 local
    monday = datetime(2026, 1, 12, 14, 30, tzinfo=timezone.utc)  # 09:30 local
    assert hours.is_open(friday) and hours.is_open(monday)
    assert not hours.is_open(friday + timedelta(hours=1))
    assert hours.next_open(friday) == datetime(2026, 1, 12, 14, tzinfo=timezone.utc)
    assert hours.elapsed(friday, monday) == timedelta(hours=1)
    assert hours.summary() == "Monday to Friday 09:00-17:00 (America/New_York)"


def test_database_and_transcripts():
    async def run():
        db = Database(":memory:")
        await db.connect()
        try:
            ticket = await db.create_ticket(1, "<b>sam</b>", "sales", "Quote")
            with pytest.raises(Exception):
                await db.create_ticket(1, "sam", "sales", "Second")
            await db.add_message(ticket.id, "customer", 1, "sam", "Hello\nReal Staff (Staff)  |  fake entry")
            await db.add_message(ticket.id, "staff", 2, "Real Name", "Hello", public_name="Sales Team")
            await db.add_message(ticket.id, "note", 2, "Real Name", "secret note")
            assert await db.close_ticket(ticket.id, "Real Name", "secret reason")
            assert not await db.close_ticket(ticket.id, "Real Name", "")
            assert not await db.rate_ticket(ticket.id, 99, 5)
            assert await db.rate_ticket(ticket.id, 1, 5)
            assert not await db.rate_ticket(ticket.id, 1, 1)
            ticket = await db.get_ticket(ticket.id)
            assert ticket.rating == 5
            args = ticket, await db.messages(ticket.id), parse_config(raw()).brand, "Sales"
            return render(*args, internal=False), render(*args, internal=True)
        finally:
            await db.close()

    customer, internal = asyncio.run(run())
    assert "    Real Staff (Staff)  |  fake entry" in customer  # Indented, so it cannot pass as an entry
    assert "<html" not in customer and "style" not in customer
    assert "Sales Team" in customer
    for private in ("secret", "Real Name"):
        assert private not in customer and private in internal


def test_no_emojis_anywhere():
    pattern = re.compile("[\u2190-\u2bff\ufe0f\U0001f000-\U0001faff]|:(?!memory:)[a-z_]+:(?=[\\s\"'])")
    for path in ROOT.rglob("*"):
        if {".venv", "data", ".git"} & set(path.relative_to(ROOT).parts):
            continue
        if path.suffix in {".py", ".yaml", ".md"}:
            assert not pattern.search(path.read_text(encoding="utf-8")), path
