"""Loads and validates the client configuration file."""

from __future__ import annotations

from dataclasses import MISSING, dataclass, field, fields
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
import re
from typing import Any
from zoneinfo import ZoneInfo

import yaml

ROOT = Path(__file__).resolve().parent.parent
DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


class ConfigError(Exception):
    """The configuration is invalid. The message is written for the operator."""


def parse_color(value: Any) -> int:
    text = str(value).strip().lstrip("#")
    if not re.fullmatch(r"[0-9a-fA-F]{6}", text):
        raise ConfigError(f"'{value}' is not a valid colour. Use a hex code such as #1F3A5F.")
    return int(text, 16)


def check_url(value: str) -> str:
    if value and not re.fullmatch(r"https://[^\s\"'<>]+", value):
        raise ConfigError("The logo must be a direct link starting with https://")
    return value


def fill(template: str, **values: object) -> str:
    """Replace known {placeholders}; any other braces are left untouched."""
    return re.sub(r"\{(\w+)\}", lambda m: str(values.get(m[1], m[0])), template)


@dataclass(frozen=True)
class Brand:
    company_name: str
    color: int = 0x1F3A5F
    logo_url: str = ""
    status: str = ""
    vendor_credit: str = ""


@dataclass(frozen=True)
class Server:
    support_role_id: int = 0
    category_id: int = 0
    log_channel_id: int = 0
    panel_channel_id: int = 0


@dataclass(frozen=True)
class Section:
    title: str
    text: str


@dataclass(frozen=True)
class Panel:
    title: str = "Contact {company}"
    tickets_description: str = "Select the button below to open a private ticket."
    modmail_description: str = "Send a direct message to {bot} to start a private conversation."
    button: str = "Open a ticket"
    banner: str = ""
    footer_banner: str = ""
    status_title: str = "Support Status"
    divider: bool = True
    sections: tuple[Section, ...] = ()


@dataclass(frozen=True)
class Department:
    key: str
    name: str
    description: str = ""
    role_ids: tuple[int, ...] = ()
    category_id: int = 0
    ping_role_ids: tuple[int, ...] = ()


@dataclass(frozen=True)
class TicketOptions:
    type_to_reply: bool = False
    internal_prefix: str = "//"
    command_prefix: str = "!"
    show_staff_names: bool = True
    customer_can_close: bool = True
    send_transcript_to_customer: bool = True
    ask_for_rating: bool = True
    reopen_wait_minutes: int = 10
    first_response_target_minutes: int = 60
    inactivity_warning_hours: int = 48
    inactivity_close_hours: int = 24


@dataclass(frozen=True)
class Messages:
    greeting: str
    acknowledged: str
    out_of_hours: str
    closed: str
    inactivity_warning: str
    rating: str
    blocked: str


@dataclass(frozen=True)
class BusinessHours:
    enabled: bool = False
    timezone: str = "UTC"
    schedule: tuple[tuple[time, time] | None, ...] = (None,) * 7

    def _windows(self, start: datetime, days: int):
        """Yield opening windows in UTC, beginning on the local date of start."""
        zone = ZoneInfo(self.timezone)
        first = start.astimezone(zone).date()
        for offset in range(days):
            day = first + timedelta(days=offset)
            if window := self.schedule[day.weekday()]:
                yield tuple(
                    datetime.combine(day, t, zone).astimezone(timezone.utc) for t in window
                )

    def is_open(self, now: datetime) -> bool:
        return not self.enabled or any(a <= now < b for a, b in self._windows(now, 1))

    def next_open(self, now: datetime) -> datetime | None:
        return next((a for a, _ in self._windows(now, 8) if a > now), None)

    def elapsed(self, start: datetime, end: datetime) -> timedelta:
        """Working time between two moments."""
        if not self.enabled:
            return end - start
        days = (end - start).days + 3
        total = timedelta()
        for a, b in self._windows(start, days):
            total += max(min(b, end) - max(a, start), timedelta())
        return total

    def summary(self) -> str:
        if not self.enabled:
            return "Open at all times"
        groups: list[list[int]] = []
        for i, window in enumerate(self.schedule):
            if window is None:
                continue
            if groups and groups[-1][1] == i - 1 and self.schedule[i - 1] == window:
                groups[-1][1] = i
            else:
                groups.append([i, i])
        parts = []
        for a, b in groups:
            start, end = self.schedule[a]
            label = DAYS[a].title() + (f" to {DAYS[b].title()}" if a != b else "")
            parts.append(f"{label} {start:%H:%M}-{end:%H:%M}")
        return f"{', '.join(parts)} ({self.timezone})"


@dataclass(frozen=True)
class Config:
    brand: Brand
    departments: tuple[Department, ...]
    messages: Messages
    mode: str = "modmail"
    server: Server = field(default_factory=Server)
    panel: Panel = field(default_factory=Panel)
    hours: BusinessHours = field(default_factory=BusinessHours)
    tickets: TicketOptions = field(default_factory=TicketOptions)
    tags: dict[str, str] = field(default_factory=dict)

    def check_ready(self) -> None:
        """Check the server-specific settings that a new copy leaves blank."""
        for department in self.departments:
            if set(department.ping_role_ids) - {*department.role_ids, self.server.support_role_id}:
                raise ConfigError(
                    f"{department.name}: every role in ping_role_ids must also be in role_ids, "
                    "or it would be notified about tickets it cannot see."
                )
        if not self.server.support_role_id:
            if missing := [d.name for d in self.departments if not d.role_ids]:
                raise ConfigError(
                    f"No staff role can see these departments: {', '.join(missing)}. "
                    "Add role_ids to each, or set 'server.support_role_id'."
                )
        if self.mode == "tickets" and not self.server.panel_channel_id:
            raise ConfigError("Tickets mode needs 'server.panel_channel_id', the channel for the contact button.")

    def department(self, key: str) -> Department:
        """Find a department, tolerating keys since removed from the file."""
        return next((d for d in self.departments if d.key == key), Department(key, key.title()))


def _build(cls: type, data: Any, section: str):
    """Build a flat dataclass, reporting unknown, missing and mistyped settings."""
    if not isinstance(data, dict):
        raise ConfigError(f"'{section}' must be a group of settings.")
    known = {f.name: f for f in fields(cls)}
    if unknown := set(data) - set(known):
        raise ConfigError(f"Unknown setting in '{section}': {', '.join(map(str, sorted(unknown, key=str)))}")
    for name, f in known.items():
        if name not in data:
            if f.default is MISSING:
                raise ConfigError(f"'{section}.{name}' is required.")
            continue
        value = data[name]
        if f.type == "str" and (not isinstance(value, str) or (f.default is MISSING and not value.strip())):
            raise ConfigError(f"'{section}.{name}' must be text. Put it in quotes.")
        if f.type == "bool" and not isinstance(value, bool):
            raise ConfigError(f"'{section}.{name}' must be true or false.")
        if f.type == "int" and (type(value) is not int or value < 0):
            raise ConfigError(f"'{section}.{name}' must be a whole number, 0 or higher.")
    return cls(**data)


def _parse_hours(data: Any) -> BusinessHours:
    if not isinstance(data, dict):
        raise ConfigError("'business_hours' must be a group of settings.")
    if unknown := set(data) - {"enabled", "timezone", *DAYS}:
        raise ConfigError(f"Unknown setting in 'business_hours': {', '.join(map(str, unknown))}")
    enabled = data.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ConfigError("'business_hours.enabled' must be true or false.")
    zone = data.get("timezone", "UTC")
    try:
        ZoneInfo(zone)
    except Exception:
        raise ConfigError(f"'{zone}' is not a valid timezone. Example: Europe/London") from None
    schedule: list[tuple[time, time] | None] = []
    for day in DAYS:
        text = str(data.get(day, "closed")).strip()
        if text.lower() == "closed":
            schedule.append(None)
            continue
        try:
            start, end = (datetime.strptime(p.strip(), "%H:%M").time() for p in text.split("-"))
        except ValueError:
            raise ConfigError(f"'business_hours.{day}' must look like 09:00-17:00 or closed.") from None
        if start >= end:
            raise ConfigError(f"'business_hours.{day}' must close later than it opens.")
        schedule.append((start, end))
    if enabled and not any(schedule):
        raise ConfigError("Business hours are enabled but every day is closed.")
    return BusinessHours(enabled, zone, tuple(schedule))


def _parse_departments(data: Any) -> tuple[Department, ...]:
    if not isinstance(data, list) or not 1 <= len(data) <= 25:
        raise ConfigError("'departments' must list between 1 and 25 departments.")
    result = []
    for number, item in enumerate(data, 1):
        if isinstance(item, dict):
            for key in ("role_ids", "ping_role_ids"):
                roles = item.get(key) or []
                if not isinstance(roles, list) or not all(str(r).isdigit() for r in roles):
                    raise ConfigError(f"Department {number}: {key} must be a list of role IDs.")
                item = {**item, key: tuple(int(r) for r in roles)}
        department = _build(Department, item, f"department {number}")
        if len(department.key) > 50 or len(department.name) > 80 or len(department.description) > 100:
            raise ConfigError(f"Department {number}: limits are key 50, name 80, description 100 characters.")
        result.append(department)
    if len({d.key for d in result}) != len(result):
        raise ConfigError("Each department needs a unique key.")
    return tuple(result)


def _parse_panel(data: Any) -> Panel:
    if isinstance(data, dict):
        sections = data.get("sections") or []
        if not isinstance(sections, list) or len(sections) > 8:
            raise ConfigError("'panel.sections' must be a list of up to 8 sections.")
        data = {**data, "sections": tuple(
            _build(Section, item, f"panel section {n}") for n, item in enumerate(sections, 1)
        )}
    panel = _build(Panel, data, "panel")
    if not 1 <= len(panel.button) <= 80:
        raise ConfigError("'panel.button' must be 1 to 80 characters.")
    titles = [panel.title, panel.status_title, *(s.title for s in panel.sections)]
    texts = [panel.tickets_description, panel.modmail_description, *(s.text for s in panel.sections)]
    # Discord allows 6000 characters per message. The rest is kept for the status section.
    if max(map(len, titles)) > 150 or max(map(len, texts)) > 4000 or sum(map(len, titles + texts)) > 4500:
        raise ConfigError("The panel is too long. Limits are 150 characters per title and 4500 in total.")
    for image in (panel.banner, panel.footer_banner):
        if image and not ((ROOT / image).is_file() and image.lower().endswith((".png", ".jpg", ".jpeg", ".gif"))):
            raise ConfigError(f"Panel image not found, or not a PNG, JPG or GIF: {image}")
    return panel


def parse_config(data: Any) -> Config:
    if not isinstance(data, dict):
        raise ConfigError("The configuration file is empty or not valid.")
    allowed = {"mode", "server", "panel", "brand", "departments", "business_hours", "tickets", "messages", "tags"}
    if unknown := set(data) - allowed:
        raise ConfigError(f"Unknown section: {', '.join(map(str, unknown))}")
    mode = data.get("mode", "modmail")
    if mode not in ("modmail", "tickets"):
        raise ConfigError("'mode' must be modmail or tickets.")
    panel = _parse_panel(data.get("panel") or {})
    brand = data.get("brand")
    if isinstance(brand, dict) and "color" in brand:
        brand = {**brand, "color": parse_color(brand["color"])}
    brand = _build(Brand, brand, "brand")
    check_url(brand.logo_url)
    if len(brand.company_name) > 80:
        raise ConfigError("'brand.company_name' must be 80 characters or fewer.")
    options = _build(TicketOptions, data.get("tickets") or {}, "tickets")
    if not options.internal_prefix.strip():
        raise ConfigError("'tickets.internal_prefix' cannot be blank.")
    prefix = options.command_prefix
    if not re.fullmatch(r"[^\w\s@#<]{1,3}", prefix) or prefix == "/":
        raise ConfigError("'tickets.command_prefix' must be 1 to 3 symbols, such as !")
    if prefix.startswith(options.internal_prefix) or options.internal_prefix.startswith(prefix):
        raise ConfigError("'tickets.command_prefix' and 'tickets.internal_prefix' must be different.")
    replies = data.get("tags") or {}
    if not isinstance(replies, dict) or not all(isinstance(v, str) for v in replies.values()):
        raise ConfigError("'tags' must be a list of name: text pairs.")
    return Config(
        mode=mode,
        server=_build(Server, data.get("server") or {}, "server"),
        panel=panel,
        brand=brand,
        departments=_parse_departments(data.get("departments")),
        messages=_build(Messages, data.get("messages"), "messages"),
        hours=_parse_hours(data.get("business_hours") or {}),
        tickets=options,
        tags={str(k).lower(): v for k, v in replies.items()},
    )


def load_config(path: str | Path) -> Config:
    try:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"Configuration file not found: {path}") from None
    except yaml.YAMLError as error:
        raise ConfigError(f"{path} is not valid YAML: {error}") from None
    return parse_config(data)
