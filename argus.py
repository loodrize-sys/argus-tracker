import asyncio
import os
import sys
import time
import sqlite3
import json
import zipfile
import subprocess
import re
import io
import random
import glob
import hashlib
import logging
from collections import OrderedDict
from contextlib import contextmanager
from getpass import getpass
from datetime import datetime, timezone, timedelta

import requests
import qrcode as qr_lib

from tgmint.tl import TelegramClient
from tgmint.api import API
from telethon import events
from telethon.tl.types import UserStatusOnline, UserStatusOffline, UserStatusRecently, InputUser
from telethon.tl.functions.users import GetFullUserRequest, GetUsersRequest
from telethon.tl.functions.contacts import ResolveUsernameRequest
from telethon.errors import SessionPasswordNeededError, FloodWaitError

from config import (
    API_ID, API_HASH, PASSWORD, LOG_CHANNEL,
    TRACK_FREQUENCY, EXACT_ADDRESSES, NOMINATIM_UA,
)

TRACK_FILE = "tracked_users.txt"
STATUS_FILE = "last_status.txt"
PROFILE_FILE = "last_profiles.json"
DB_FILE = "history.db"
MEDIA_DIR = "saved_media"
WHITELIST_FILE = "allowed_users.txt"
ONLINE_TIMES_FILE = "online_times.json"
LOG_FILE = "argus.log"

USERNAME_RE = re.compile(r'[A-Za-z][A-Za-z0-9_]{4,31}')

os.makedirs(MEDIA_DIR, exist_ok=True)

logging.basicConfig(
    filename=LOG_FILE,
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    encoding="utf-8",
)

BLOOD = '\033[38;5;88m'
RED = '\033[91m'
GREEN = '\033[92m'
YELLOW = '\033[93m'
GRAY = '\033[90m'
WHITE = '\033[97m'
BOLD = '\033[1m'
RESET = '\033[0m'

SEPARATOR_LINE = "─" * 40
SEPARATOR_HEAVY = "━" * 30
DOT = "•"
ARROW = "→"

PET_SPECIES = ["кошка", "собака", "дракон", "лиса", "кролик", "попугай", "хомяк", "волк"]
PET_DEATH_HOURS = 24

PET_ACTION_EFFECTS = {
    "кормить": {"hunger": 25, "mood": 5, "exp": 5},
    "гладить": {"mood": 15, "affection": 5, "exp": 3},
    "играть": {"mood": 20, "energy": -15, "hunger": -10, "exp": 8},
    "гулять": {"mood": 15, "energy": -10, "hunger": -8, "exp": 6},
    "спать": {"energy": 30, "exp": 2},
}

PET_ACTION_EMOJI = {
    "кормить": "🍖",
    "гладить": "🤲",
    "играть": "🎾",
    "гулять": "🚶",
    "спать": "😴",
}

PET_ALLOWED_FIELDS = {
    "name", "species", "hunger", "mood", "energy", "affection",
    "exp", "level", "last_update", "last_action_at", "last_action_by",
    "zero_since",
}

CASINO_START_BALANCE = 1000
CASINO_BONUS_AMOUNT = 100
CASINO_BONUS_HOURS = 24
CASINO_MIN_BET = 10
CASINO_COOLDOWN_SEC = 3
CASINO_SLOT_SYMBOLS = ["🍒", "🍋", "🍊", "🔔", "💎", "7️⃣"]

CASINO_COOLDOWN = {}

client = TelegramClient(
    "bot.session",
    api=API.TelegramDesktop.Generate(unique_id="argus_main")
)

client.parse_mode = 'html'


def strip_ansi(text):
    return re.sub(r'\x1b\[[0-9;]*m', '', text)


def sep_line():
    return SEPARATOR_LINE


def sep_heavy():
    return SEPARATOR_HEAVY


def hash_password(pwd: str) -> str:
    return hashlib.sha256(pwd.encode()).hexdigest()


def vibrate_phone(duration=1000):
    try:
        subprocess.run(["termux-vibrate", "-f", "-d", str(duration)], check=True, capture_output=True, timeout=5)
        return True
    except Exception as e:
        logging.warning(f"vibrate_phone: {e}")
        return False


def show_toast(message):
    try:
        subprocess.run(["termux-toast", "-g", "top", message], check=True, capture_output=True, timeout=5)
        return True
    except Exception as e:
        logging.warning(f"show_toast: {e}")
        return False


async def safe_delete(event):
    try:
        await event.delete()
    except Exception:
        pass


@contextmanager
def db_connect():
    conn = sqlite3.connect(DB_FILE)
    try:
        yield conn
    finally:
        conn.close()


def init_db():
    with db_connect() as conn:
        cursor = conn.cursor()
        cursor.execute("PRAGMA user_version")
        version = cursor.fetchone()[0]
        cursor.execute('''CREATE TABLE IF NOT EXISTS history (id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT, action TEXT, timestamp TEXT)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS deleted_messages (id INTEGER PRIMARY KEY, chat_title TEXT, sender TEXT, text TEXT, media_path TEXT, date TEXT)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS reminders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            text TEXT NOT NULL,
            trigger_at TEXT NOT NULL,
            created_at TEXT,
            status TEXT DEFAULT 'pending'
        )''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS rp_actions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            description TEXT NOT NULL
        )''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS pet (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            name TEXT NOT NULL,
            species TEXT NOT NULL,
            hunger REAL DEFAULT 100,
            mood REAL DEFAULT 100,
            energy REAL DEFAULT 100,
            affection REAL DEFAULT 0,
            exp INTEGER DEFAULT 0,
            level INTEGER DEFAULT 1,
            last_update TEXT,
            last_action_at TEXT,
            last_action_by TEXT,
            zero_since TEXT,
            created_at TEXT,
            created_by TEXT
        )''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS casino (
            username TEXT PRIMARY KEY,
            balance INTEGER DEFAULT 1000,
            last_bonus TEXT
        )''')
        if version < 1:
            cursor.execute("PRAGMA user_version = 1")
        conn.commit()


def log_action(username, action):
    with db_connect() as conn:
        cursor = conn.cursor()
        now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cursor.execute('INSERT INTO history (username, action, timestamp) VALUES (?, ?, ?)', (username, action, now_iso))
        conn.commit()


def save_deleted_message(msg_id, chat_title, sender, text, media_path, date):
    with db_connect() as conn:
        cursor = conn.cursor()
        cursor.execute('INSERT OR REPLACE INTO deleted_messages (id, chat_title, sender, text, media_path, date) VALUES (?, ?, ?, ?, ?, ?)',
                       (msg_id, chat_title, sender, text, media_path, date))
        conn.commit()


def add_reminder(text, trigger_dt):
    with db_connect() as conn:
        cursor = conn.cursor()
        cursor.execute('INSERT INTO reminders (text, trigger_at, created_at) VALUES (?, ?, ?)',
                       (text, trigger_dt.strftime("%Y-%m-%d %H:%M:%S"), datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
        rem_id = cursor.lastrowid
        conn.commit()
    return rem_id


def get_pending_reminders():
    with db_connect() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT id, text, trigger_at FROM reminders WHERE status = 'pending' ORDER BY trigger_at ASC")
        rows = cursor.fetchall()
    return rows


def get_due_reminders():
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with db_connect() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT id, text, trigger_at FROM reminders WHERE status = 'pending' AND trigger_at <= ? ORDER BY trigger_at ASC", (now_str,))
        rows = cursor.fetchall()
    return rows


def mark_reminder_done(rem_id):
    with db_connect() as conn:
        cursor = conn.cursor()
        cursor.execute("UPDATE reminders SET status = 'done' WHERE id = ?", (rem_id,))
        conn.commit()


def delete_reminder(rem_id):
    with db_connect() as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM reminders WHERE id = ?", (rem_id,))
        affected = cursor.rowcount
        conn.commit()
    return affected > 0


_rp_cache = {"data": None, "expires": 0}


def add_rp_action(name, description):
    with db_connect() as conn:
        cursor = conn.cursor()
        try:
            cursor.execute("INSERT INTO rp_actions (name, description) VALUES (?, ?)", (name.lower(), description))
            conn.commit()
            _rp_cache["data"] = None
            return True
        except sqlite3.IntegrityError:
            return False


def get_all_rp():
    if _rp_cache["data"] is not None and datetime.now().timestamp() < _rp_cache["expires"]:
        return _rp_cache["data"]
    with db_connect() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT name, description FROM rp_actions ORDER BY name ASC")
        rows = cursor.fetchall()
    _rp_cache["data"] = rows
    _rp_cache["expires"] = datetime.now().timestamp() + 5
    return rows


def delete_rp_action(name):
    with db_connect() as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM rp_actions WHERE name = ?", (name.lower(),))
        affected = cursor.rowcount
        conn.commit()
    if affected:
        _rp_cache["data"] = None
    return affected > 0


def get_pet():
    with db_connect() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT name, species, hunger, mood, energy, affection, exp, level, last_update, last_action_at, last_action_by, zero_since, created_at, created_by FROM pet WHERE id = 1")
        row = cursor.fetchone()
    if not row:
        return None
    keys = ["name", "species", "hunger", "mood", "energy", "affection", "exp", "level", "last_update", "last_action_at", "last_action_by", "zero_since", "created_at", "created_by"]
    return dict(zip(keys, row))


def create_pet(name, species, created_by):
    with db_connect() as conn:
        cursor = conn.cursor()
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            cursor.execute('''INSERT INTO pet (id, name, species, hunger, mood, energy, affection, exp, level, last_update, last_action_at, last_action_by, zero_since, created_at, created_by)
                              VALUES (1, ?, ?, 100, 100, 100, 0, 0, 1, ?, NULL, NULL, NULL, ?, ?)''',
                           (name, species, now, now, created_by))
            conn.commit()
            return True
        except sqlite3.IntegrityError:
            return False


def update_pet_fields(fields: dict):
    fields = {k: v for k, v in fields.items() if k in PET_ALLOWED_FIELDS}
    if not fields:
        return
    with db_connect() as conn:
        cursor = conn.cursor()
        set_clause = ", ".join([f"{k} = ?" for k in fields.keys()])
        values = list(fields.values()) + [1]
        cursor.execute(f"UPDATE pet SET {set_clause} WHERE id = ?", values)
        conn.commit()


def delete_pet():
    with db_connect() as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM pet WHERE id = 1")
        affected = cursor.rowcount
        conn.commit()
    return affected > 0


def pet_level_title(level):
    titles = {1: "Малыш", 2: "Друг", 3: "Верный спутник", 4: "Любимец", 5: "Член семьи", 6: "Хранитель", 7: "Легенда"}
    return titles.get(level, "Легенда")


def pet_progress_bar(value, max_value=100, length=10):
    value = max(0, min(max_value, value))
    filled = int(value / max_value * length)
    return "█" * filled + "░" * (length - filled)


def pet_species_emoji(species):
    emojis = {"кошка": "🐱", "собака": "🐶", "дракон": "🐉", "лиса": "🦊",
              "кролик": "🐰", "попугай": "🦜", "хомяк": "🐹", "волк": "🐺"}
    return emojis.get(species.lower(), "🐾")


def pet_recalc(pet):
    if not pet:
        return None
    now = datetime.now()
    last = pet.get("last_update")
    try:
        last_dt = datetime.strptime(last, "%Y-%m-%d %H:%M:%S") if last else now
    except Exception:
        last_dt = now
    dt = max(0, (now - last_dt).total_seconds())
    hunger = max(0.0, min(100.0, pet["hunger"] - dt / 600.0))
    mood = max(0.0, min(100.0, pet["mood"] - dt / 900.0))
    energy = max(0.0, min(100.0, pet["energy"] + dt / 300.0))
    zero_since = pet.get("zero_since")
    if hunger <= 0 and mood <= 0:
        if not zero_since:
            zero_since = now.strftime("%Y-%m-%d %H:%M:%S")
    else:
        zero_since = None
    return {"hunger": hunger, "mood": mood, "energy": energy, "zero_since": zero_since,
            "last_update": now.strftime("%Y-%m-%d %H:%M:%S")}


def pet_apply_decay_save(pet):
    if not pet:
        return None, False
    recalc = pet_recalc(pet)
    update_pet_fields(recalc)
    pet.update(recalc)
    if pet.get("zero_since"):
        try:
            zs = datetime.strptime(pet["zero_since"], "%Y-%m-%d %H:%M:%S")
            if (datetime.now() - zs).total_seconds() >= PET_DEATH_HOURS * 3600:
                return pet, True
        except Exception:
            logging.exception("pet_apply_decay_save: zero_since parse error")
    return pet, False


def pet_card_text(pet):
    emoji = pet_species_emoji(pet["species"])
    level = pet["level"]
    title = pet_level_title(level)
    exp_next = level * 100
    exp = pet["exp"]
    hunger = pet["hunger"]
    mood = pet["mood"]
    energy = pet["energy"]
    affection = pet["affection"]

    if hunger < 20 and mood < 20:
        comment = f"{pet['name']} совсем ослаб и еле дышит."
    elif hunger < 30:
        comment = f"{pet['name']} голоден и жалобно смотрит."
    elif mood < 30:
        comment = f"{pet['name']} грустит и скучает."
    elif energy < 20:
        comment = f"{pet['name']} совсем без сил, хочет спать."
    elif affection > 70 and mood > 70:
        comment = f"{pet['name']} ластится и довольно мурлычет."
    elif hunger > 80 and mood > 80:
        comment = f"{pet['name']} счастлив и полон сил."
    else:
        comment = f"{pet['name']} чувствует себя нормально."

    last_by = pet.get("last_action_by") or "—"

    text = (
        f"Argus | Питомец\n"
        f"{sep_heavy()}\n"
        f"{emoji} {pet['name']} ({pet['species'].capitalize()})\n"
        f"⭐ Уровень: {level} ({title})\n"
        f"📊 Опыт: {exp}/{exp_next}\n"
        f"{sep_heavy()}\n"
        f"🍖 Сытость:       {pet_progress_bar(hunger)} {int(hunger)}\n"
        f"😊 Настроение:    {pet_progress_bar(mood)} {int(mood)}\n"
        f"⚡ Энергия:       {pet_progress_bar(energy)} {int(energy)}\n"
        f"❤️ Привязанность: {pet_progress_bar(affection)} {int(affection)}\n"
        f"{sep_heavy()}\n"
        f"💬 {comment}\n"
        f"👤 Последнее действие от: @{last_by}\n"
        f"{sep_heavy()}"
    )
    return strip_ansi(text)


def pet_random_event(hunger, mood, energy, affection):
    candidates = []
    if hunger < 15:
        candidates.append(("голоден", {"mood": -10}, "😢 Питомец голоден и жалобно скулит."))
    elif hunger < 30:
        candidates.append(("нашел_еду", {"hunger": 20}, "🍖 Питомец нашёл еду и с аппетитом съел."))
    if mood < 15:
        candidates.append(("грустит", {"affection": -3}, "💔 Питомец грустит и отворачивается."))
    elif mood < 30:
        candidates.append(("скучает", {"mood": -5}, "😔 Питомец заскучал и тихо вздыхает."))
    if energy > 80:
        candidates.append(("хочет_играть", {"mood": 5}, "🎾 Питомец полон энергии и хочет играть."))
    if energy < 20:
        candidates.append(("хочет_спать", {"mood": -5}, "😴 Питомец совсем без сил и хочет спать."))
    if affection > 70:
        candidates.append(("ластится", {"mood": 5, "affection": 2}, "❤️ Питомец ластится и трётся о ноги."))
    if hunger > 80 and mood > 80:
        candidates.append(("счастлив", {"exp": 5}, "✨ Питомец счастлив и полон сил."))
    if not candidates:
        return None
    return random.choice(candidates)


def pet_apply_action(pet, action, username):
    hunger = pet["hunger"]
    mood = pet["mood"]
    energy = pet["energy"]
    affection = pet["affection"]
    exp = pet["exp"]
    event_text = None

    effects = PET_ACTION_EFFECTS.get(action, {})
    hunger = max(0.0, min(100.0, hunger + effects.get("hunger", 0)))
    mood = max(0.0, min(100.0, mood + effects.get("mood", 0)))
    energy = max(0.0, min(100.0, energy + effects.get("energy", 0)))
    affection = max(0.0, min(100.0, affection + effects.get("affection", 0)))
    exp += effects.get("exp", 0)
    level = 1 + exp // 100

    if random.random() < 0.10:
        event = pet_random_event(hunger, mood, energy, affection)
        if event:
            _, ev_effects, ev_text = event
            hunger = max(0.0, min(100.0, hunger + ev_effects.get("hunger", 0)))
            mood = max(0.0, min(100.0, mood + ev_effects.get("mood", 0)))
            energy = max(0.0, min(100.0, energy + ev_effects.get("energy", 0)))
            affection = max(0.0, min(100.0, affection + ev_effects.get("affection", 0)))
            exp += ev_effects.get("exp", 0)
            level = 1 + exp // 100
            event_text = ev_text

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    fields = {
        "hunger": hunger, "mood": mood, "energy": energy, "affection": affection,
        "exp": exp, "level": level, "last_action_at": now_str, "last_action_by": username,
        "last_update": now_str,
    }
    if hunger <= 0 and mood <= 0:
        if not pet.get("zero_since"):
            fields["zero_since"] = now_str
    else:
        fields["zero_since"] = None
    update_pet_fields(fields)
    pet.update(fields)
    return pet, event_text


# ---------- КАЗИНО ----------

def get_casino(username):
    username = username.lower()
    with db_connect() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT balance, last_bonus FROM casino WHERE username = ?", (username,))
        row = cursor.fetchone()
        if row:
            return {"balance": row[0], "last_bonus": row[1]}
        cursor.execute("INSERT INTO casino (username, balance, last_bonus) VALUES (?, ?, NULL)",
                       (username, CASINO_START_BALANCE))
        conn.commit()
        return {"balance": CASINO_START_BALANCE, "last_bonus": None}


def update_casino(username, balance, last_bonus=None):
    username = username.lower()
    with db_connect() as conn:
        cursor = conn.cursor()
        if last_bonus is not None:
            cursor.execute("UPDATE casino SET balance = ?, last_bonus = ? WHERE username = ?",
                           (balance, last_bonus, username))
        else:
            cursor.execute("UPDATE casino SET balance = ? WHERE username = ?", (balance, username))
        conn.commit()


def casino_cooldown_remaining(username):
    last = CASINO_COOLDOWN.get(username.lower())
    if not last:
        return 0
    elapsed = (datetime.now() - last).total_seconds()
    return max(0, int(CASINO_COOLDOWN_SEC - elapsed))


def casino_set_cooldown(username):
    CASINO_COOLDOWN[username.lower()] = datetime.now()


def casino_bonus_remaining(last_bonus_str):
    if not last_bonus_str:
        return 0
    try:
        last = datetime.strptime(last_bonus_str, "%Y-%m-%d %H:%M:%S")
    except Exception:
        return 0
    next_time = last + timedelta(hours=CASINO_BONUS_HOURS)
    remaining = (next_time - datetime.now()).total_seconds()
    return max(0, int(remaining))


def casino_format_time(seconds):
    if seconds <= 0:
        return "—"
    h = seconds // 3600
    m = (seconds % 3600) // 60
    return f"{h} ч {m} мин" if h else f"{m} мин"


def casino_bonus(username):
    data = get_casino(username)
    remaining = casino_bonus_remaining(data.get("last_bonus"))
    if remaining > 0:
        return False, remaining
    new_balance = data["balance"] + CASINO_BONUS_AMOUNT
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    update_casino(username, new_balance, now_str)
    return True, new_balance


def casino_check_bet(username, amount):
    if amount < CASINO_MIN_BET:
        return False, f"❌ Минимальная ставка: {CASINO_MIN_BET}", None
    data = get_casino(username)
    if data["balance"] <= 0:
        return False, "❌ Баланс 0. Возьмите бонус: казино бонус", None
    if amount > data["balance"]:
        return False, f"❌ Недостаточно монет. Баланс: {data['balance']}", None
    return True, None, data


def casino_coin(username, amount, choice):
    ok, err, data = casino_check_bet(username, amount)
    if not ok:
        return err
    result = random.choice(["орел", "решка"])
    win = (result == choice)
    new_balance = data["balance"] + amount if win else data["balance"] - amount
    update_casino(username, new_balance)
    choice_emoji = "🦅 Орёл" if choice == "орел" else "🪙 Решка"
    result_emoji = "🦅 Орёл" if result == "орел" else "🪙 Решка"
    if win:
        return strip_ansi(
            f"Argus | Казино\n"
            f"{sep_heavy()}\n"
            f"🎰 Ставка: {amount} на {choice_emoji}\n"
            f"🪙 Выпало: {result_emoji}\n"
            f"✅ Выигрыш: +{amount}\n"
            f"💰 Баланс: {new_balance}\n"
            f"{sep_heavy()}"
        )
    return strip_ansi(
        f"Argus | Казино\n"
        f"{sep_heavy()}\n"
        f"🎰 Ставка: {amount} на {choice_emoji}\n"
        f"🪙 Выпало: {result_emoji}\n"
        f"❌ Проигрыш: -{amount}\n"
        f"💰 Баланс: {new_balance}\n"
        f"{sep_heavy()}"
    )


def casino_slots(username, amount):
    ok, err, data = casino_check_bet(username, amount)
    if not ok:
        return err
    reels = [random.choice(CASINO_SLOT_SYMBOLS) for _ in range(3)]
    if reels[0] == reels[1] == reels[2]:
        multiplier = 10
        win = True
    elif reels[0] == reels[1] or reels[1] == reels[2] or reels[0] == reels[2]:
        multiplier = 2
        win = True
    else:
        multiplier = 0
        win = False
    if win:
        profit = amount * multiplier
        new_balance = data["balance"] + profit
        update_casino(username, new_balance)
        return strip_ansi(
            f"Argus | Казино\n"
            f"{sep_heavy()}\n"
            f"🎰 Ставка: {amount}\n"
            f"{reels[0]} | {reels[1]} | {reels[2]}\n"
            f"✅ Выигрыш: x{multiplier} (+{profit})\n"
            f"💰 Баланс: {new_balance}\n"
            f"{sep_heavy()}"
        )
    new_balance = data["balance"] - amount
    update_casino(username, new_balance)
    return strip_ansi(
        f"Argus | Казино\n"
        f"{sep_heavy()}\n"
        f"🎰 Ставка: {amount}\n"
        f"{reels[0]} | {reels[1]} | {reels[2]}\n"
        f"❌ Проигрыш: -{amount}\n"
        f"💰 Баланс: {new_balance}\n"
        f"{sep_heavy()}"
    )


def casino_dice(username, amount, guess):
    ok, err, data = casino_check_bet(username, amount)
    if not ok:
        return err
    if guess < 1 or guess > 6:
        return "❌ Число должно быть от 1 до 6"
    result = random.randint(1, 6)
    win = (result == guess)
    if win:
        profit = amount * 6
        new_balance = data["balance"] + profit
        update_casino(username, new_balance)
        return strip_ansi(
            f"Argus | Казино\n"
            f"{sep_heavy()}\n"
            f"🎰 Ставка: {amount} на {guess}\n"
            f"🎲 Выпало: {result}\n"
            f"✅ Выигрыш: x6 (+{profit})\n"
            f"💰 Баланс: {new_balance}\n"
            f"{sep_heavy()}"
        )
    new_balance = data["balance"] - amount
    update_casino(username, new_balance)
    return strip_ansi(
        f"Argus | Казино\n"
        f"{sep_heavy()}\n"
        f"🎰 Ставка: {amount} на {guess}\n"
        f"🎲 Выпало: {result}\n"
        f"❌ Проигрыш: -{amount}\n"
        f"💰 Баланс: {new_balance}\n"
        f"{sep_heavy()}"
    )


def casino_roulette(username, amount, choice):
    ok, err, data = casino_check_bet(username, amount)
    if not ok:
        return err
    choice = choice.lower()
    if choice in ("красное", "красный", "к"):
        bet_type = "red"
    elif choice in ("черное", "чёрное", "черный", "чёрный", "ч"):
        bet_type = "black"
    elif choice in ("зеро", "0", "зе"):
        bet_type = "zero"
    else:
        return "❌ Ставка: красное / чёрное / зеро"

    number = random.randint(0, 36)
    red_numbers = {1, 3, 5, 7, 9, 12, 14, 16, 18, 19, 21, 23, 25, 27, 30, 32, 34, 36}

    if number == 0:
        result_type = "zero"
        result_label = "🟢 0 (зеро)"
    elif number in red_numbers:
        result_type = "red"
        result_label = f"🔴 {number} (красное)"
    else:
        result_type = "black"
        result_label = f"⚫ {number} (чёрное)"

    if bet_type == result_type:
        if bet_type == "zero":
            profit = amount * 14
            mult = 14
        else:
            profit = amount * 2
            mult = 2
        new_balance = data["balance"] + profit
        update_casino(username, new_balance)
        return strip_ansi(
            f"Argus | Казино\n"
            f"{sep_heavy()}\n"
            f"🎰 Ставка: {amount} на {choice}\n"
            f"🎯 Выпало: {result_label}\n"
            f"✅ Выигрыш: x{mult} (+{profit})\n"
            f"💰 Баланс: {new_balance}\n"
            f"{sep_heavy()}"
        )
    new_balance = data["balance"] - amount
    update_casino(username, new_balance)
    return strip_ansi(
        f"Argus | Казино\n"
        f"{sep_heavy()}\n"
        f"🎰 Ставка: {amount} на {choice}\n"
        f"🎯 Выпало: {result_label}\n"
        f"❌ Проигрыш: -{amount}\n"
        f"💰 Баланс: {new_balance}\n"
        f"{sep_heavy()}"
    )


def casino_top():
    with db_connect() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT username, balance FROM casino WHERE balance > 0 ORDER BY balance DESC LIMIT 10")
        rows = cursor.fetchall()
    if not rows:
        return strip_ansi(
            f"Argus | Казино топ\n"
            f"{sep_heavy()}\n"
            f"Пусто.\n"
            f"{sep_heavy()}"
        )
    body = "\n".join(f"{i}. @{u} — {b}" for i, (u, b) in enumerate(rows, 1))
    return strip_ansi(
        f"Argus | Казино топ\n"
        f"{sep_heavy()}\n"
        f"{body}\n"
        f"{sep_heavy()}"
    )


def casino_balance_card(username):
    data = get_casino(username)
    remaining = casino_bonus_remaining(data.get("last_bonus"))
    bonus_line = f"🎁 Бонус: через {casino_format_time(remaining)}" if remaining > 0 else "🎁 Бонус доступен: казино бонус"
    return strip_ansi(
        f"Argus | Казино\n"
        f"{sep_heavy()}\n"
        f"💰 Баланс: {data['balance']}\n"
        f"{bonus_line}\n"
        f"{sep_heavy()}\n"
        f"Мин. ставка: {CASINO_MIN_BET}\n"
        f"Игры: монетка, слот, кости, рулетка\n"
        f"{sep_heavy()}"
    )


async def handle_casino_command(event, text, lower_text, username):
    if not (lower_text == "казино" or lower_text == "каз" or lower_text.startswith("казино ") or lower_text.startswith("каз ")):
        return False

    parts = text.split()
    sub_parts = parts[1:]

    if not sub_parts:
        await safe_delete(event)
        await event.respond(casino_balance_card(username))
        return True

    sub = sub_parts[0].lower()

    if sub in ("монетка", "слот", "кости", "рулетка"):
        cd = casino_cooldown_remaining(username)
        if cd > 0:
            await event.respond(strip_ansi(
                f"Argus | Казино\n"
                f"{sep_heavy()}\n"
                f"⏳ Подождите {cd} сек.\n"
                f"{sep_heavy()}"
            ))
            return True

    if sub == "бонус":
        await safe_delete(event)
        ok, result = casino_bonus(username)
        if ok:
            await event.respond(strip_ansi(
                f"Argus | Казино\n"
                f"{sep_heavy()}\n"
                f"🎁 Бонус: +{CASINO_BONUS_AMOUNT}\n"
                f"💰 Баланс: {result}\n"
                f"{sep_heavy()}"
            ))
        else:
            await event.respond(strip_ansi(
                f"Argus | Казино\n"
                f"{sep_heavy()}\n"
                f"🎁 Бонус уже получен.\n"
                f"⏳ Следующий через: {casino_format_time(result)}\n"
                f"{sep_heavy()}"
            ))
        return True

    if sub == "топ":
        await safe_delete(event)
        await event.respond(casino_top())
        return True

    if sub in ("монетка", "слот", "кости", "рулетка"):
        if len(sub_parts) < 2:
            await event.respond(strip_ansi(
                f"Argus | Казино\n"
                f"{sep_heavy()}\n"
                f"❌ Укажите ставку.\n"
                f"{sep_heavy()}"
            ))
            return True
        try:
            amount = int(sub_parts[1])
        except ValueError:
            await event.respond(strip_ansi(
                f"Argus | Казино\n"
                f"{sep_heavy()}\n"
                f"❌ Ставка должна быть числом.\n"
                f"{sep_heavy()}"
            ))
            return True

        await safe_delete(event)

        if sub == "монетка":
            choice = "орел"
            if len(sub_parts) >= 3:
                arg = sub_parts[2].lower()
                if arg in ("орел", "орёл", "о"):
                    choice = "орел"
                elif arg in ("решка", "р"):
                    choice = "решка"
                else:
                    await event.respond(strip_ansi(
                        f"Argus | Казино\n"
                        f"{sep_heavy()}\n"
                        f"❌ Ставка: орел / решка\n"
                        f"{sep_heavy()}"
                    ))
                    return True
            await event.respond(casino_coin(username, amount, choice))

        elif sub == "слот":
            await event.respond(casino_slots(username, amount))

        elif sub == "кости":
            if len(sub_parts) < 3:
                await event.respond(strip_ansi(
                    f"Argus | Казино\n"
                    f"{sep_heavy()}\n"
                    f"❌ Укажите число 1–6.\n"
                    f"{sep_heavy()}"
                ))
                return True
            try:
                guess = int(sub_parts[2])
            except ValueError:
                await event.respond(strip_ansi(
                    f"Argus | Казино\n"
                    f"{sep_heavy()}\n"
                    f"❌ Число должно быть 1–6\n"
                    f"{sep_heavy()}"
                ))
                return True
            await event.respond(casino_dice(username, amount, guess))

        elif sub == "рулетка":
            if len(sub_parts) < 3:
                await event.respond(strip_ansi(
                    f"Argus | Казино\n"
                    f"{sep_heavy()}\n"
                    f"❌ Укажите: красное / чёрное / зеро\n"
                    f"{sep_heavy()}"
                ))
                return True
            await event.respond(casino_roulette(username, amount, sub_parts[2]))

        casino_set_cooldown(username)
        return True

    await event.respond(strip_ansi(
        f"Argus | Казино\n"
        f"{sep_heavy()}\n"
        f"❌ Неизвестная команда.\n"
        f"{sep_heavy()}"
    ))
    return True


_name_cache = {}


async def get_tg_display_name(user_id_or_username):
    key = str(user_id_or_username)
    cached = _name_cache.get(key)
    if cached and datetime.now().timestamp() < cached[2]:
        return cached[0], cached[1], cached[3]
    try:
        entity = None
        uname = None
        if isinstance(user_id_or_username, str):
            uname = user_id_or_username.lstrip("@")
            try:
                resolved = await client(ResolveUsernameRequest(uname))
                if resolved.users:
                    entity = resolved.users[0]
            except Exception as e:
                logging.warning(f"resolve @{uname} failed: {e}")
        if entity is None:
            entity = await client.get_entity(user_id_or_username)
            uname = getattr(entity, "username", None)
        if uname:
            try:
                resolved = await client(ResolveUsernameRequest(uname))
                if resolved.users:
                    entity = resolved.users[0]
            except Exception as e:
                logging.warning(f"re-resolve @{uname} failed: {e}")
        full = await client(GetFullUserRequest(entity))
        real_user = full.users[0] if full.users else entity
        first = real_user.first_name or ""
        last = real_user.last_name or ""
        name = f"{first} {last}".strip()
        if not name:
            name = getattr(real_user, "username", None) or "Пользователь"
        uid = real_user.id
        uname = getattr(real_user, "username", None)
        _name_cache[key] = (uid, name, datetime.now().timestamp() + 300, uname)
        return uid, name, uname
    except Exception:
        logging.exception(f"get_tg_display_name({user_id_or_username})")
        return None, "Пользователь", None


def parse_reminder_time(arg):
    now = datetime.now()
    arg = arg.strip().lower()

    rel_match = re.fullmatch(r'(?:(\d+)\s*ч(?:ас(?:а|ов)?)?)?\s*(?:(\d+)\s*м(?:ин(?:ут[ыа]?)?)?)?\s*(?:(\d+)\s*с(?:ек(?:унд[ыа]?)?)?)?', arg)
    if rel_match and any(rel_match.groups()) and any(c in arg for c in ['ч', 'м', 'с']):
        hours = int(rel_match.group(1) or 0)
        minutes = int(rel_match.group(2) or 0)
        seconds = int(rel_match.group(3) or 0)
        if hours or minutes or seconds:
            return now + timedelta(hours=hours, minutes=minutes, seconds=seconds)

    abs_match = re.fullmatch(r'(\d{1,2}):(\d{2})(?:\s+(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?)?', arg)
    if abs_match:
        hh = int(abs_match.group(1))
        mm = int(abs_match.group(2))
        if not (0 <= hh < 24 and 0 <= mm < 60):
            return None
        day = abs_match.group(3)
        month = abs_match.group(4)
        year = abs_match.group(5)
        if day and month:
            day = int(day)
            month = int(month)
            year = int(year) if year else now.year
            if year < 100:
                year += 2000
            try:
                return datetime(year, month, day, hh, mm)
            except ValueError:
                return None
        else:
            target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if target <= now:
                target += timedelta(days=1)
            return target
    return None


def _parse_reminder_args(rest: str):
    rest = rest.strip()
    if not rest:
        return None, ""
    tokens = rest.split()
    for n in (2, 1):
        if len(tokens) < n + 1:
            continue
        candidate = " ".join(tokens[:n])
        dt = parse_reminder_time(candidate)
        if dt is not None:
            return dt, " ".join(tokens[n:])
    if len(tokens) == 1:
        dt = parse_reminder_time(tokens[0])
        if dt is not None:
            return dt, ""
    return None, ""


async def reminders_loop():
    while True:
        try:
            due = get_due_reminders()
            for rem_id, text, trigger_at in due:
                mark_reminder_done(rem_id)
                show_toast(f"⏰ {text}")
                vibrate_phone(2000)
                msg = strip_ansi(
                    f"Argus | Напоминание\n"
                    f"{sep_heavy()}\n"
                    f"💬 Напоминание: {text}\n"
                    f"🕒 Время срабатывания: {trigger_at}\n"
                    f"🆔 ID: {rem_id}\n"
                    f"{sep_heavy()}"
                )
                try:
                    await client.send_message(LOG_CHANNEL, msg)
                except Exception:
                    logging.exception("reminders_loop send")
            if due:
                await asyncio.sleep(1)
            else:
                pending = get_pending_reminders()
                if pending:
                    try:
                        next_time = datetime.strptime(pending[0][2], "%Y-%m-%d %H:%M:%S")
                        wait = max(1, (next_time - datetime.now()).total_seconds())
                        await asyncio.sleep(min(wait, 60))
                    except Exception:
                        await asyncio.sleep(30)
                else:
                    await asyncio.sleep(30)
        except Exception:
            logging.exception("reminders_loop")
            await asyncio.sleep(5)


_cache_files = {}


def _read_cached(path, parser):
    if not os.path.exists(path):
        return parser([])
    mtime = os.path.getmtime(path)
    cached = _cache_files.get(path)
    if cached and cached[0] == mtime:
        return cached[1]
    with open(path, "r") as f:
        data = parser(f)
    _cache_files[path] = (mtime, data)
    return data


def _invalidate_cache(path):
    _cache_files.pop(path, None)


def load_users():
    return _read_cached(TRACK_FILE, lambda f: [line.strip() for line in f if line.strip()])


def save_users(users):
    with open(TRACK_FILE, "w") as f:
        for user in users:
            f.write(f"{user}\n")
    _invalidate_cache(TRACK_FILE)


def load_statuses():
    def parse(f):
        s = {}
        for line in f:
            if ":" in line:
                user, status = line.strip().split(":", 1)
                s[user] = status
        return s
    return _read_cached(STATUS_FILE, parse)


def save_statuses(statuses):
    with open(STATUS_FILE, "w") as f:
        for user, status in statuses.items():
            f.write(f"{user}:{status}\n")
    _invalidate_cache(STATUS_FILE)


def load_profiles():
    if not os.path.exists(PROFILE_FILE):
        return {}
    try:
        with open(PROFILE_FILE, "r") as f:
            return json.load(f)
    except Exception:
        logging.exception("load_profiles")
        return {}


def save_profiles(profiles):
    with open(PROFILE_FILE, "w") as f:
        json.dump(profiles, f)


def load_online_times():
    if not os.path.exists(ONLINE_TIMES_FILE):
        return {}
    try:
        with open(ONLINE_TIMES_FILE, "r") as f:
            return json.load(f)
    except Exception:
        logging.exception("load_online_times")
        return {}


def save_online_times(times):
    try:
        with open(ONLINE_TIMES_FILE, "w") as f:
            json.dump(times, f)
    except Exception:
        logging.exception("save_online_times")


def format_duration(seconds):
    if seconds is None or seconds < 0:
        return "—"
    seconds = int(seconds)
    h = seconds // 3600
    m = (seconds % 3600) // 60
    s = seconds % 60
    return f"{h:02d}:{m:02d}:{s:02d}"


def load_whitelist():
    return _read_cached(WHITELIST_FILE, lambda f: [line.strip().lower() for line in f if line.strip()])


def save_whitelist(users):
    with open(WHITELIST_FILE, "w") as f:
        for user in users:
            f.write(f"{user}\n")
    _invalidate_cache(WHITELIST_FILE)


def add_user_to_tracker(username):
    users = load_users()
    username = username.strip().replace("@", "")
    if username not in users:
        users.append(username)
        save_users(users)
        statuses = load_statuses()
        statuses[username] = "unknown"
        save_statuses(statuses)
        return True
    return False


def add_to_whitelist(username):
    username = username.strip().replace("@", "").lower()
    wl = load_whitelist()
    if username not in wl:
        wl.append(username)
        save_whitelist(wl)
        return True
    return False


def remove_from_whitelist(username):
    username = username.strip().replace("@", "").lower()
    wl = load_whitelist()
    if username in wl:
        wl.remove(username)
        save_whitelist(wl)
        return True
    return False


def create_backup(include_media=True, keep_last=5):
    try:
        backup_name = f"argus_backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.zip"
        files_to_backup = [DB_FILE, TRACK_FILE, WHITELIST_FILE, PROFILE_FILE, STATUS_FILE, ONLINE_TIMES_FILE]
        with zipfile.ZipFile(backup_name, 'w', zipfile.ZIP_DEFLATED) as zipf:
            for file in files_to_backup:
                if os.path.exists(file):
                    zipf.write(file)
            if include_media and os.path.isdir(MEDIA_DIR):
                for root, _, files in os.walk(MEDIA_DIR):
                    for fname in files:
                        full = os.path.join(root, fname)
                        arcname = os.path.relpath(full, os.getcwd())
                        zipf.write(full, arcname)
        backups = sorted(glob.glob("argus_backup_*.zip"))
        for old in backups[:-keep_last]:
            try:
                os.remove(old)
            except Exception:
                pass
        return backup_name
    except Exception:
        logging.exception("create_backup")
        return None


def check_password():
    print(f"{BLOOD}{BOLD}")
    print(sep_heavy() * 2)
    print("                  ARGUS")
    print("           СИСТЕМА ЗАЩИЩЕНА")
    print(sep_heavy() * 2)
    print(f"{RESET}")

    attempts = 3
    while attempts > 0:
        print(f"{GRAY}Введите пароль:{RESET}")
        try:
            pwd = getpass(f"{BLOOD}{ARROW} {RESET}")
        except (EOFError, KeyboardInterrupt):
            print(f"\n{RED}[!] Прервано.{RESET}")
            sys.exit(1)
        if hash_password(pwd) == hash_password(PASSWORD):
            print(f"{GREEN}[+] ДОСТУП РАЗРЕШЕН{RESET}")
            time.sleep(1)
            return True
        else:
            attempts -= 1
            print(f"{RED}[-] НЕВЕРНЫЙ ПАРОЛЬ! Осталось попыток: {attempts}{RESET}\n")
    print(f"{RED}[!] ДОСТУП ЗАБЛОКИРОВАН{RESET}")
    sys.exit(1)


async def qr_login():
    await client.connect()
    if await client.is_user_authorized():
        print(f"{GREEN}[+] Сессия уже активна.{RESET}")
        return
    print(f"\n{BLOOD}[*] Запрос QR-кода...{RESET}")
    qr = await client.qr_login()

    def render_qr(url):
        os.system('clear')
        print(f"{BLOOD}{BOLD}{sep_heavy() * 2}{RESET}")
        print(f"{WHITE}{BOLD}     ВХОД В TELEGRAM ПО QR-КОДУ{RESET}")
        print(f"{BLOOD}{BOLD}{sep_heavy() * 2}{RESET}\n")
        qr_obj = qr_lib.QRCode(border=1)
        qr_obj.add_data(url)
        qr_obj.make(fit=True)
        f = io.StringIO()
        qr_obj.print_ascii(out=f, invert=True)
        print(f.getvalue())
        print(f"{GRAY}Ссылка:{RESET}")
        print(f"{BLOOD}{url}{RESET}\n")
        print(f"{YELLOW}Ожидание сканирования...{RESET}")

    while True:
        render_qr(qr.url)
        try:
            await qr.wait(timeout=60)
            print(f"\n{GREEN}[+] QR отсканирован!{RESET}")
            break
        except asyncio.TimeoutError:
            print(f"\n{YELLOW}[!] QR истёк, генерирую новый...{RESET}")
            await qr.recreate()
        except SessionPasswordNeededError:
            print(f"\n{YELLOW}[!] Включена 2FA — нужен облачный пароль.{RESET}")
            pwd = getpass(f"{BLOOD}Пароль 2FA: {RESET}")
            await client.sign_in(password=pwd)
            print(f"{GREEN}[+] Вход с 2FA выполнен.{RESET}")
            break
    print(f"{GREEN}[+] Успешный вход в Telegram!{RESET}\n")
    time.sleep(1)


async def get_user_dossier(username):
    try:
        entity = await client.get_entity(username)
        full = await client(GetFullUserRequest(entity))
        user_id = entity.id
        first_name = entity.first_name or ""
        last_name = entity.last_name or ""
        full_name = f"{first_name} {last_name}".strip()
        username_str = f"@{entity.username}" if entity.username else "Отсутствует"
        bio = full.full_user.about or "Пусто"

        status = entity.status
        if isinstance(status, UserStatusOnline):
            status_str = "В сети"
        elif isinstance(status, UserStatusOffline):
            if isinstance(status.was_online, (int, float)):
                utc_time = datetime.fromtimestamp(status.was_online, tz=timezone.utc)
            else:
                if status.was_online.tzinfo is None:
                    utc_time = status.was_online.replace(tzinfo=timezone.utc)
                else:
                    utc_time = status.was_online
            local_time = utc_time.astimezone()
            status_str = f"Был(а) в {local_time.strftime('%d.%m.%Y %H:%M:%S')}"
        elif isinstance(status, UserStatusRecently):
            status_str = "Недавно"
        else:
            status_str = "Скрыт"

        msg = (
            f"Argus | Досье\n"
            f"{sep_heavy()}\n"
            f"👤 Имя пользователя: {full_name or 'Не указано'}\n"
            f"🆔 ID: {user_id}\n"
            f"📧 Username: {username_str}\n"
            f"📝 Описание: {bio}\n"
            f"📍 Статус сети: {status_str}\n"
            f"{sep_heavy()}"
        )
        return strip_ansi(msg)
    except Exception as e:
        logging.exception(f"get_user_dossier({username})")
        return strip_ansi(
            f"Argus | Досье\n"
            f"{sep_heavy()}\n"
            f"❌ Ошибка: не удалось получить данные.\n"
            f"Пользователь: {username}\n"
            f"Причина: {e}\n"
            f"{sep_heavy()}"
        )


async def _execute_rp(event, rp_name, sender, reply_mode=False):
    rps = dict(get_all_rp())
    if rp_name not in rps:
        await event.respond(f"❌ РП '{rp_name}' не найдено.")
        return

    description = rps[rp_name]
    _, sender_name, _ = await get_tg_display_name(sender.id)
    sender_link = f'<a href="tg://user?id={sender.id}">{sender_name}</a>'

    targets = []
    if reply_mode:
        reply_msg = await event.get_reply_message()
        if not reply_msg:
            await event.respond("❌ Не удалось получить сообщение.")
            return
        peer = await reply_msg.get_sender()
        if not peer:
            await event.respond("❌ Не удалось определить автора.")
            return
        tid, tname, _ = await get_tg_display_name(peer.id)
        if tid is None:
            tid = peer.id
        targets.append(f'<a href="tg://user?id={tid}">{tname}</a>')
    else:
        for username in event.text.split()[2:]:
            if not username.startswith('@'):
                continue
            tid, tname, _ = await get_tg_display_name(username)
            targets.append(f'<a href="tg://user?id={tid}">{tname}</a>' if tid else username)

    if not targets:
        await event.respond("❌ Не удалось определить цель РП.")
        return

    if len(targets) == 1:
        action_text = f"{sender_link} {description} {targets[0]}"
    else:
        action_text = f"{sender_link} {description} " + ", ".join(targets[:-1]) + f" и {targets[-1]}"

    await event.respond(f"🎭 {action_text}")
    await safe_delete(event)


def get_weather(city=""):
    if not city:
        return strip_ansi(f"🌤️ Argus | Погода\n\n❌ Ошибка: укажите город.")
    geo_url = f"https://geocoding-api.open-meteo.com/v1/search?name={city}&count=5&language=ru&format=json"
    try:
        geo_res = requests.get(geo_url, timeout=10).json()
        if not geo_res.get('results'):
            return strip_ansi(f"🌤️ Argus | Погода\n\n❌ Ошибка: город '{city}' не найден.")
        loc = None
        for res in geo_res['results']:
            if res.get('country') == 'Россия' or res.get('country_code') == 'RU':
                loc = res
                break
        if not loc:
            loc = geo_res['results'][0]
        lat, lon = loc['latitude'], loc['longitude']
        city_name = loc['name']
        country = loc.get('country', '')
        admin1 = loc.get('admin1', '')
    except Exception as e:
        logging.exception("weather geo")
        return strip_ansi(f"🌤️ Argus | Погода\n\n❌ Ошибка: {e}")

    forecast_url = (
        f"https://api.open-meteo.com/v1/forecast?"
        f"latitude={lat}&longitude={lon}"
        f"&daily=weathercode,temperature_2m_max,temperature_2m_min,"
        f"apparent_temperature_max,apparent_temperature_min,"
        f"precipitation_sum,precipitation_probability_max,"
        f"windspeed_10m_max,winddirection_10m_dominant,"
        f"sunrise,sunset,uv_index_max"
        f"&windspeed_unit=ms&timezone=auto&forecast_days=3"
    )
    try:
        res = requests.get(forecast_url, timeout=10).json()
        daily = res.get('daily', {})
        wmo_codes = {
            0: "☀️ Ясно", 1: "🌤 Ясно", 2: "⛅ Облачно", 3: "☁️ Пасмурно",
            45: "🌫 Туман", 48: "🌫 Туман", 51: "🌦 Морось", 53: "🌦 Морось", 55: "🌦 Морось",
            61: "🌧 Дождь", 63: "🌧 Дождь", 65: "🌧 Ливень", 71: "🌨 Снег", 73: "🌨 Снег", 75: "🌨 Снег",
            80: "🌦 Ливень", 81: "🌦 Ливень", 82: "⛈ Ливень", 95: "⛈ Гроза", 96: "⛈ Гроза", 99: "⛈ Гроза"
        }
        wind_dirs = ["С", "СВ", "В", "ЮВ", "Ю", "ЮЗ", "З", "СЗ"]
        days_count = len(daily.get('time', []))

        def pick(key, default):
            arr = daily.get(key) or [default] * days_count
            if len(arr) < days_count:
                arr = list(arr) + [default] * (days_count - len(arr))
            return arr

        t_max_arr = pick('temperature_2m_max', None)
        t_min_arr = pick('temperature_2m_min', None)
        feels_max_arr = pick('apparent_temperature_max', None)
        feels_min_arr = pick('apparent_temperature_min', None)
        precip_arr = pick('precipitation_sum', 0)
        rain_arr = pick('precipitation_probability_max', 0)
        wind_arr = pick('windspeed_10m_max', 0)
        winddir_arr = pick('winddirection_10m_dominant', 0)
        uv_arr = pick('uv_index_max', 0)
        sunrise_arr = pick('sunrise', "")
        sunset_arr = pick('sunset', "")
        code_arr = pick('weathercode', -1)

        location_str = city_name
        if admin1 and admin1 != city_name:
            location_str += f", {admin1}"
        location_str += f", {country}"

        output = f"🌤️ Argus | Погода\n"
        output += f"{sep_heavy()}\n"
        output += f"🌍 Локация: {location_str}\n"

        for i in range(days_count):
            date_fmt = datetime.strptime(daily['time'][i], "%Y-%m-%d").strftime("%d.%m")
            if i == 0:
                day_label = f"Сегодня ({date_fmt})"
            elif i == 1:
                day_label = f"Завтра ({date_fmt})"
            else:
                day_label = date_fmt

            desc = wmo_codes.get(code_arr[i], "❓")
            wind_deg = winddir_arr[i] or 0
            wind_dir = wind_dirs[int((wind_deg + 22.5) // 45) % 8]

            def fmt_time(iso):
                return iso.split("T")[1] if iso and "T" in iso else "—"

            def fmt_num(v, suffix=""):
                return f"{v}{suffix}" if v is not None else "—"

            output += f"\n📅 {day_label}\n"
            output += f"  {desc}\n"
            output += f"  🌡️ Температура: {fmt_num(t_min_arr[i], '°C')} ... {fmt_num(t_max_arr[i], '°C')}\n"
            output += f"  🤔 Ощущается: {fmt_num(feels_min_arr[i], '°C')} ... {fmt_num(feels_max_arr[i], '°C')}\n"
            output += f"  ☔ Осадки: {fmt_num(precip_arr[i], ' мм')}\n"
            output += f"  💧 Вероятность: {fmt_num(rain_arr[i], '%')}\n"
            output += f"  💨 Ветер: {fmt_num(wind_arr[i], ' м/с')} ({wind_dir})\n"
            output += f"  🔆 UV: {fmt_num(uv_arr[i])}\n"
            output += f"  🌅 Рассвет: {fmt_time(sunrise_arr[i])}   🌇 Закат: {fmt_time(sunset_arr[i])}\n"

        output += f"{sep_heavy()}"
        return strip_ansi(output)
    except Exception as e:
        logging.exception("weather")
        return strip_ansi(f"🌤️ Argus | Погода\n\n❌ Ошибка: {e}")


def get_geo_by_address(address):
    if not address:
        return strip_ansi(f"Argus | Гео\n\n❌ Ошибка: укажите адрес.")

    clean_address = " ".join(address.lower().replace(",", " ").split())
    if clean_address in EXACT_ADDRESSES:
        lat, lon, title = EXACT_ADDRESSES[clean_address]
        return strip_ansi(
            f"Argus | Гео\n"
            f"{sep_heavy()}\n"
            f"📍 Адрес: {title}\n"
            f"🌍 Широта: {lat}\n"
            f"🌍 Долгота: {lon}\n"
            f"🔗 Карты: https://maps.google.com/?q={lat},{lon}\n"
            f"{sep_heavy()}"
        )

    parts = address.replace(",", " ").split()
    housenumber = None
    city = "Ишимбай"
    street_parts = []
    for p in parts:
        if p.isdigit():
            housenumber = p
        elif p.lower() in ["ишимбай", "башкортостан", "респ", "ул", "улица", "россия", "453215", "453204"]:
            continue
        else:
            street_parts.append(p)
    street = " ".join(street_parts)
    url = "https://nominatim.openstreetmap.org/search"
    headers = {"User-Agent": NOMINATIM_UA}
    params = {"format": "json", "limit": 5, "accept-language": "ru", "city": city,
              "street": f"{housenumber} {street}" if housenumber else street}
    try:
        data = requests.get(url, params=params, headers=headers, timeout=10).json()
        if not data:
            params = {"q": address, "format": "json", "limit": 1, "accept-language": "ru"}
            data = requests.get(url, params=params, headers=headers, timeout=10).json()
        if not data:
            return strip_ansi(f"Argus | Гео\n\n❌ Ничего не найдено.")
        best = data[0]
        lat, lon = best.get('lat'), best.get('lon')
        return strip_ansi(
            f"Argus | Гео\n"
            f"{sep_heavy()}\n"
            f"📍 Адрес: {best.get('display_name')}\n"
            f"🌍 Широта: {lat}\n"
            f"🌍 Долгота: {lon}\n"
            f"🔗 Карты: https://maps.google.com/?q={lat},{lon}\n"
            f"{sep_heavy()}"
        )
    except Exception as e:
        logging.exception("geo")
        return strip_ansi(f"Argus | Гео\n\n❌ Ошибка: {e}")


message_cache = OrderedDict()


@client.on(events.NewMessage(incoming=True))
async def intercept_messages(event):
    try:
        chat = await event.get_chat()
        chat_title = getattr(chat, 'title', 'Личный чат')
        sender = await event.get_sender()
        name = (sender.first_name or '') + ' ' + (sender.last_name or '')
        name = name.strip() or getattr(sender, 'username', 'Неизвестный')
        text, media_path = event.text or "", None
        if event.media:
            try:
                downloaded = await event.download_media(file=MEDIA_DIR)
                if downloaded:
                    media_path = downloaded
                    text = text or f"[Медиа: {os.path.basename(media_path)}]"
            except Exception:
                text = text or "[Медиа (ошибка)]"
        if not text:
            text = "[Текст отсутствует]"
        message_cache[event.id] = {'chat_title': chat_title, 'sender': name, 'text': text,
                                   'media_path': media_path, 'date': event.date.strftime("%d.%m.%Y %H:%M:%S")}
        if len(message_cache) > 1000:
            message_cache.popitem(last=False)
    except Exception:
        logging.exception("intercept_messages")


@client.on(events.MessageDeleted)
async def handle_deleted(event):
    for msg_id in event.deleted_ids:
        if msg_id in message_cache:
            info = message_cache[msg_id]
            save_deleted_message(msg_id, info['chat_title'], info['sender'], info['text'], info['media_path'], info['date'])
            msg = strip_ansi(
                f"Argus | Перехват\n"
                f"{sep_heavy()}\n"
                f"📍 Чат: {info['chat_title']}\n"
                f"👤 От: {info['sender']}\n"
                f"💬 Текст: {info['text']}\n"
                f"🕒 Время: {info['date']}\n"
                f"{sep_heavy()}"
            )
            try:
                if info['media_path']:
                    msg += f"\n📁 Медиа сохранено: {info['media_path']}"
                    await client.send_file(LOG_CHANNEL, info['media_path'], caption=msg)
                else:
                    await client.send_message(LOG_CHANNEL, msg)
            except Exception:
                logging.exception("handle_deleted send")
            del message_cache[msg_id]


async def check_profile_and_status(username, current_statuses, current_profiles):
    try:
        entity = await client.get_entity(username)
        full_user = await client(GetFullUserRequest(entity))
        name = (entity.first_name or '') + ' ' + (entity.last_name or '')
        name = name.strip() or username
        current_avatar_id = full_user.full_user.profile_photo.id if full_user.full_user.profile_photo else None
        current_bio = full_user.full_user.about or ""

        prev = current_profiles.get(username, {})
        if prev:
            changes = []
            if prev.get('name') != name:
                changes.append(f"  • Имя: {prev.get('name')} → {name}")
            if prev.get('avatar_id') != current_avatar_id:
                changes.append("  • Смена аватарки")
            if prev.get('bio') != current_bio:
                changes.append(f"  • Био: '{prev.get('bio')}' → '{current_bio}'")
            if changes:
                msg = strip_ansi(
                    f"Argus | Изменение\n"
                    f"{sep_heavy()}\n"
                    f"👤 Объект: {name}\n"
                    f"🆔 Username: @{username}\n"
                    f"📝 Изменения:\n"
                    + "\n".join(changes) + "\n"
                    f"📅 Дата: {datetime.now().strftime('%d.%m.%Y')}\n"
                    f"🕒 Время: {datetime.now().strftime('%H:%M:%S')}\n"
                    f"{sep_heavy()}"
                )
                try:
                    await client.send_message(LOG_CHANNEL, msg)
                except Exception:
                    logging.exception("profile change send")

        current_profiles[username] = {'name': name, 'avatar_id': current_avatar_id, 'bio': current_bio}

        status = entity.status
        now = datetime.now()
        now_str = now.strftime("%d.%m.%Y %H:%M:%S")
        is_online = isinstance(status, UserStatusOnline)
        prev_status = current_statuses.get(username, "unknown")

        online_times = load_online_times()

        if is_online and prev_status == "offline":
            log_action(username, "Вход в сеть")
            online_times[username] = now.strftime("%Y-%m-%d %H:%M:%S")
            save_online_times(online_times)
            msg = strip_ansi(
                f"Argus | Мониторинг\n"
                f"{sep_heavy()}\n"
                f"👤 Объект: {name}\n"
                f"🆔 Username: @{username}\n"
                f"🟢 Вход: {now.strftime('%H:%M:%S')}\n"
                f"📅 Дата: {now.strftime('%d.%m.%Y')}\n"
                f"{sep_heavy()}"
            )
            try:
                await client.send_message(LOG_CHANNEL, msg)
            except Exception:
                logging.exception("online send")

        elif not is_online and prev_status == "online":
            log_action(username, "Выход из сети")
            online_since = online_times.pop(username, None)
            save_online_times(online_times)
            duration_str = "—"
            if online_since:
                try:
                    since_dt = datetime.strptime(online_since, "%Y-%m-%d %H:%M:%S")
                    duration_str = format_duration((now - since_dt).total_seconds())
                except Exception:
                    duration_str = "—"
            msg = strip_ansi(
                f"Argus | Мониторинг\n"
                f"{sep_heavy()}\n"
                f"👤 Объект: {name}\n"
                f"🆔 Username: @{username}\n"
                f"🔴 Выход: {now.strftime('%H:%M:%S')}\n"
                f"📅 Дата: {now.strftime('%d.%m.%Y')}\n"
                f"Длительность: {duration_str}\n"
                f"{sep_heavy()}"
            )
            try:
                await client.send_message(LOG_CHANNEL, msg)
            except Exception:
                logging.exception("offline send")

        current_statuses[username] = "online" if is_online else "offline"

        if is_online:
            return f"🟢 {GREEN}В СЕТИ{RESET}   | {WHITE}{name}{RESET} (@{username})\n            {GRAY}└─ {now_str}{RESET}"
        elif isinstance(status, UserStatusOffline):
            if isinstance(status.was_online, (int, float)):
                utc_time = datetime.fromtimestamp(status.was_online, tz=timezone.utc)
            else:
                if status.was_online.tzinfo is None:
                    utc_time = status.was_online.replace(tzinfo=timezone.utc)
                else:
                    utc_time = status.was_online
            last_seen = utc_time.astimezone().strftime("%d.%m.%Y %H:%M:%S")
            return f"🔴 {RED}НЕ В СЕТИ{RESET} | {WHITE}{name}{RESET} (@{username})\n            {GRAY}└─ Был(а): {last_seen}{RESET}"
        elif isinstance(status, UserStatusRecently):
            return f"🟡 {YELLOW}НЕДАВНО{RESET}  | {WHITE}{name}{RESET} (@{username})\n            {GRAY}└─ Скрывает время{RESET}"
        else:
            return f"⚫ {GRAY}СКРЫТО{RESET}   | {WHITE}{name}{RESET} (@{username})\n            {GRAY}└─ Недоступен{RESET}"
    except FloodWaitError as e:
        logging.warning(f"FloodWait {e.seconds}s on @{username}")
        await asyncio.sleep(e.seconds)
        return f"⏳ {YELLOW}FLOODWAIT{RESET} | @{username} ({e.seconds} сек.)"
    except Exception as e:
        logging.exception(f"check_profile_and_status({username})")
        return f"❌ {RED}ОШИБКА{RESET}   | @{username}\n            {GRAY}└─ {e}{RESET}"


async def handle_reminder_command(event, text, lower_text):
    if lower_text.startswith("напомнить "):
        await safe_delete(event)
        rest = event.text[len("напомнить "):].strip()
        if not rest:
            await event.respond(strip_ansi(f"Argus | Напоминание\n\n❌ Формат неверный."))
            return True
        if rest.lower().startswith("через "):
            rest = rest[len("через "):].strip()
        trigger_dt, rem_text = _parse_reminder_args(rest)
        if trigger_dt is None or not rem_text.strip():
            await event.respond(strip_ansi(f"Argus | Напоминание\n\n❌ Не удалось разобрать время/текст."))
            return True
        rem_id = add_reminder(rem_text, trigger_dt)
        await event.respond(strip_ansi(
            f"Argus | Напоминание\n"
            f"{sep_heavy()}\n"
            f"🆔 ID: {rem_id}\n"
            f"💬 Текст: {rem_text}\n"
            f"🕒 Время: {trigger_dt.strftime('%d.%m.%Y %H:%M:%S')}\n"
            f"{sep_heavy()}"
        ))
        return True

    if lower_text in ("напоминания", "напоминания список"):
        await safe_delete(event)
        pending = get_pending_reminders()
        if not pending:
            await event.respond(strip_ansi(f"Argus | Напоминания\n\nАктивных нет."))
        else:
            body = "".join(f"🆔 {rid} | {rtime} | {rtext}\n" for rid, rtext, rtime in pending)
            await event.respond(strip_ansi(
                f"Argus | Напоминания\n"
                f"{sep_heavy()}\n{body}{sep_heavy()}"
            ))
        return True

    if lower_text.startswith("-напомнить ") or lower_text.startswith("удалить напоминание "):
        await safe_delete(event)
        try:
            rid = int(text.split()[-1])
        except ValueError:
            await event.respond(strip_ansi(f"Argus | Напоминание\n\n❌ Укажи ID."))
            return True
        if delete_reminder(rid):
            await event.respond(strip_ansi(f"Argus | Напоминание\n\n🗑 #{rid} удалено."))
        else:
            await event.respond(strip_ansi(f"Argus | Напоминание\n\n⚠️ #{rid} не найдено."))
        return True
    return False


async def handle_pet_command(event, text, lower_text, username):
    if not (lower_text == "пет" or lower_text.startswith("пет ")):
        return False
    parts = text.split(maxsplit=2)
    sub = parts[1].lower() if len(parts) > 1 else ""

    if not sub or sub == "карточка":
        await safe_delete(event)
        pet = get_pet()
        if not pet:
            await event.respond(strip_ansi(
                f"🐾 Argus | Питомец\n{sep_heavy()}\nПитомца ещё нет.\n{sep_heavy()}"
            ))
            return True
        pet, died = pet_apply_decay_save(pet)
        if died:
            delete_pet()
            await event.respond(strip_ansi(
                f"Argus | Питомец умер\n"
                f"{sep_heavy()}\n"
                f"💀 {pet['name']} ({pet['species'].capitalize()}), ур. {pet['level']}\n"
                f"😢 Причина: голод и тоска\n"
                f"📅 Дата: {datetime.now().strftime('%d.%m.%Y')}\n"
                f"{sep_heavy()}"
            ))
            return True
        await event.respond(pet_card_text(pet))
        return True

    if sub == "создать":
        await safe_delete(event)
        if get_pet():
            await event.respond(strip_ansi(f"Argus | Питомец\n\nПитомец уже существует."))
            return True
        if len(parts) < 3:
            await event.respond(strip_ansi(f"Argus | Питомец\n\n❌ Формат: пет создать имя вид"))
            return True
        rest = parts[2].strip().split(maxsplit=1)
        if len(rest) < 2:
            await event.respond(strip_ansi(f"Argus | Питомец\n\n❌ Укажи имя и вид."))
            return True
        name, species = rest[0].strip(), rest[1].strip().lower()
        if species not in PET_SPECIES:
            await event.respond(strip_ansi(f"Argus | Питомец\n\n❌ Вид не поддерживается."))
            return True
        if not name or len(name) > 32:
            await event.respond(strip_ansi(f"Argus | Питомец\n\n❌ Имя 1–32 символа."))
            return True
        if create_pet(name, species, username):
            await event.respond(strip_ansi(
                f"Argus | Питомец создан\n"
                f"{sep_heavy()}\n"
                f"{pet_species_emoji(species)} {name} ({species.capitalize()})\n"
                f"👤 Создал(-а): @{username}\n"
                f"📅 Дата: {datetime.now().strftime('%d.%m.%Y')}\n"
                f"{sep_heavy()}"
            ))
        else:
            await event.respond(strip_ansi(f"Argus | Питомец\n\n❌ Не удалось создать."))
        return True

    if sub == "удалить":
        await safe_delete(event)
        if delete_pet():
            await event.respond(strip_ansi(f"Argus | Питомец\n\nПитомец удалён."))
        else:
            await event.respond(strip_ansi(f"Argus | Питомец\n\n⚠️ Питомца и так нет."))
        return True

    if sub == "имя":
        await safe_delete(event)
        pet = get_pet()
        if not pet:
            await event.respond(strip_ansi(f"Argus | Питомец\n\n⚠️ Питомца нет."))
            return True
        if len(parts) < 3:
            await event.respond(strip_ansi(f"Argus | Питомец\n\n❌ Формат: пет имя новое"))
            return True
        new_name = parts[2].strip()
        if not new_name or len(new_name) > 32:
            await event.respond(strip_ansi(f"Argus | Питомец\n\n❌ Имя 1–32 символа."))
            return True
        update_pet_fields({"name": new_name})
        await event.respond(strip_ansi(f"Argus | Питомец\n\nПитомец переименован в {new_name}."))
        return True

    action_map = {"кормить": "кормить", "гладить": "гладить", "играть": "играть",
                  "гулять": "гулять", "спать": "спать"}
    if sub in action_map:
        await safe_delete(event)
        pet = get_pet()
        if not pet:
            await event.respond(strip_ansi(f"Argus | Питомец\n\n⚠️ Питомца нет."))
            return True
        pet, died = pet_apply_decay_save(pet)
        if died:
            delete_pet()
            await event.respond(strip_ansi(
                f"Argus | Питомец умер\n"
                f"{sep_heavy()}\n"
                f"💀 {pet['name']} ({pet['species'].capitalize()}), ур. {pet['level']}\n"
                f"😢 Причина: голод и тоска\n"
                f"📅 Дата: {datetime.now().strftime('%d.%m.%Y')}\n"
                f"{sep_heavy()}"
            ))
            return True
        pet, event_text = pet_apply_action(pet, action_map[sub], username)
        emoji = PET_ACTION_EMOJI.get(sub, "•")
        text_out = (
            f"Argus | Питомец\n"
            f"{sep_heavy()}\n"
            f"{emoji} {sub.capitalize()} — @{username}\n"
        )
        if event_text:
            text_out += f"✨ Событие: {event_text}\n"
        text_out += f"{sep_heavy()}\n\n{pet_card_text(pet)}"
        await event.respond(strip_ansi(text_out))
        return True

    return False


async def handle_rp_manage(event, text, lower_text):
    if lower_text.startswith("+рп "):
        await safe_delete(event)
        parts = text[4:].split("|")
        if len(parts) != 2:
            await event.respond("❌ Формат: +рп название | описание")
            return True
        name, desc = parts[0].strip(), parts[1].strip()
        if add_rp_action(name, desc):
            await event.respond(f"✅ РП {name} добавлено.")
        else:
            await event.respond(f"⚠️ РП {name} уже существует.")
        return True
    if lower_text.startswith("-рп "):
        await safe_delete(event)
        name = text[4:].strip()
        if delete_rp_action(name):
            await event.respond(f"🗑 РП {name} удалено.")
        else:
            await event.respond(f"⚠️ РП {name} не найдено.")
        return True
    if lower_text == "рп список":
        await safe_delete(event)
        rps = get_all_rp()
        if not rps:
            await event.respond("Argus | РП список\n\nПусто.")
            return True
        body = "\n".join(f"• {name} - {desc}" for name, desc in rps)
        await event.respond(strip_ansi(
            f"Argus | РП список\n"
            f"{sep_heavy()}\n"
            f"{body}\n"
            f"{sep_heavy()}"
        ))
        return True
    return False


async def handle_rp_invoke(event, text, lower_text, sender):
    if event.is_reply and lower_text in dict(get_all_rp()):
        await _execute_rp(event, lower_text, sender, reply_mode=True)
        return True
    if lower_text.startswith("рп "):
        parts = text.split()
        if len(parts) < 2:
            return True
        rp_name = parts[1]
        if rp_name not in dict(get_all_rp()):
            await event.respond(f"❌ РП '{rp_name}' не найдено.")
            return True
        if len(parts) < 3 and not event.is_reply:
            await event.respond("❌ Укажи пользователя или ответь на сообщение.")
            return True
        await _execute_rp(event, rp_name, sender, reply_mode=event.is_reply and len(parts) < 3)
        return True
    return False


def get_time_text():
    now = datetime.now()
    months_ru = {
        1: "январь", 2: "февраль", 3: "март", 4: "апрель",
        5: "май", 6: "июнь", 7: "июль", 8: "август",
        9: "сентябрь", 10: "октябрь", 11: "ноябрь", 12: "декабрь",
    }
    return strip_ansi(
        f"Argus | Точное время\n"
        f"{sep_heavy()}\n"
        f"⏰ Время:  {now.strftime('%H:%M:%S')}\n"
        f"📅 Число: {now.day}\n"
        f"📆 Месяц: {months_ru[now.month]}\n"
        f"📆 Год: {now.year}\n"
        f"{sep_heavy()}"
    )


@client.on(events.NewMessage(incoming=True))
async def incoming_commands(event):
    if not event or not event.is_private or not event.text:
        return
    sender = await event.get_sender()
    uname = (getattr(sender, 'username', '') or '').lower()
    if not uname or uname not in load_whitelist():
        return
    text = event.text.strip().lower()

    if await handle_reminder_command(event, text, text): return
    if await handle_pet_command(event, event.text.strip(), text, uname): return
    if await handle_casino_command(event, event.text.strip(), text, uname): return
    if await handle_rp_manage(event, event.text.strip(), text): return
    if await handle_rp_invoke(event, event.text.strip(), text, sender): return

    if text == "толкнуть":
        await safe_delete(event)
        if vibrate_phone(1000):
            await event.respond(strip_ansi(f"Argus | Вибрация\n{sep_heavy()}\n✅ Отправлено\n{sep_heavy()}"))
        else:
            await event.respond(strip_ansi(f"Argus | Вибрация\n{sep_heavy()}\n❌ Ошибка\n{sep_heavy()}"))
    elif text.startswith("текст "):
        await safe_delete(event)
        message_text = event.text[6:].strip()
        if message_text and show_toast(message_text):
            await event.respond(strip_ansi(f"Argus | Вывод на экран\n{sep_heavy()}\n✅ Отправлено\n{sep_heavy()}"))
        else:
            await event.respond(strip_ansi(f"Argus | Вывод на экран\n{sep_heavy()}\n❌ Ошибка\n{sep_heavy()}"))
    elif text == "точное время":
        await safe_delete(event)
        await event.respond(get_time_text())
    elif text.startswith("погода"):
        await safe_delete(event)
        parts = event.text.split(maxsplit=1)
        await event.respond(get_weather(parts[1] if len(parts) > 1 else ""))
    elif text.startswith("гео "):
        await safe_delete(event)
        parts = event.text.split(maxsplit=1)
        await event.respond(get_geo_by_address(parts[1] if len(parts) > 1 else ""))
    elif text.startswith("досье "):
        await safe_delete(event)
        await event.respond(await get_user_dossier(text[6:].strip()))


@client.on(events.NewMessage(outgoing=True))
async def outgoing_commands(event):
    if not event or not event.text:
        return
    text = event.text.strip()
    lower_text = text.lower()

    if await handle_reminder_command(event, text, lower_text): return

    sender = await event.get_sender()
    uname = (getattr(sender, 'username', '') or 'me').lower()
    if await handle_pet_command(event, text, lower_text, uname): return
    if await handle_casino_command(event, text, lower_text, uname): return
    if await handle_rp_manage(event, text, lower_text): return
    if await handle_rp_invoke(event, text, lower_text, sender): return

    if text == "толкнуть":
        await safe_delete(event)
        if vibrate_phone(1000):
            await event.respond(strip_ansi(f"Argus | Вибрация\n{sep_heavy()}\n✅ Отправлено\n{sep_heavy()}"))
        else:
            await event.respond(strip_ansi(f"Argus | Вибрация\n{sep_heavy()}\n❌ Ошибка\n{sep_heavy()}"))
    elif text.startswith("текст "):
        await safe_delete(event)
        message_text = event.text[6:].strip()
        if message_text and show_toast(message_text):
            await event.respond(strip_ansi(f"Argus | Вывод на экран\n{sep_heavy()}\n✅ Отправлено\n{sep_heavy()}"))
        else:
            await event.respond(strip_ansi(f"Argus | Вывод на экран\n{sep_heavy()}\n❌ Ошибка\n{sep_heavy()}"))
    elif text.startswith("+") and not text.startswith("+wl") and not text.startswith("+рп"):
        await safe_delete(event)
        candidate = text[1:].strip().replace("@", "")
        if not USERNAME_RE.fullmatch(candidate):
            await event.respond(strip_ansi(f"Argus | Трекер\n{sep_heavy()}\n❌ Некорректный username\n{sep_heavy()}"))
            return
        if add_user_to_tracker(candidate):
            await event.respond(strip_ansi(f"Argus | Трекер\n{sep_heavy()}\n➕ @{candidate} добавлен\n{sep_heavy()}"))
        else:
            await event.respond(strip_ansi(f"Argus | Трекер\n{sep_heavy()}\n⚠️ @{candidate} уже в трекере\n{sep_heavy()}"))
    elif text.startswith("-") and not text.startswith("-wl") and not text.startswith("-рп") and not text.startswith("-напомнить"):
        await safe_delete(event)
        u = text[1:].strip().replace("@", "")
        if not USERNAME_RE.fullmatch(u):
            await event.respond(strip_ansi(f"Argus | Трекер\n{sep_heavy()}\n❌ Некорректный username\n{sep_heavy()}"))
            return
        users = load_users()
        if u in users:
            users.remove(u); save_users(users)
            times = load_online_times()
            if u in times:
                times.pop(u, None)
                save_online_times(times)
            await event.respond(strip_ansi(f"Argus | Трекер\n{sep_heavy()}\n➖ @{u} удалён\n{sep_heavy()}"))
        else:
            await event.respond(strip_ansi(f"Argus | Трекер\n{sep_heavy()}\n⚠️ @{u} не найден\n{sep_heavy()}"))
    elif lower_text.startswith("+wl "):
        await safe_delete(event)
        candidate = text[4:].strip().replace("@", "")
        if not USERNAME_RE.fullmatch(candidate):
            await event.respond(strip_ansi(f"Argus | Белый список\n{sep_heavy()}\n❌ Некорректный username\n{sep_heavy()}"))
            return
        if add_to_whitelist(candidate):
            await event.respond(strip_ansi(f"Argus | Белый список\n{sep_heavy()}\n➕ @{candidate} добавлен\n{sep_heavy()}"))
        else:
            await event.respond(strip_ansi(f"Argus | Белый список\n{sep_heavy()}\n⚠️ @{candidate} уже в белом списке\n{sep_heavy()}"))
    elif lower_text.startswith("-wl "):
        await safe_delete(event)
        candidate = text[4:].strip().replace("@", "")
        if not USERNAME_RE.fullmatch(candidate):
            await event.respond(strip_ansi(f"Argus | Белый список\n{sep_heavy()}\n❌ Некорректный username\n{sep_heavy()}"))
            return
        if remove_from_whitelist(candidate):
            await event.respond(strip_ansi(f"Argus | Белый список\n{sep_heavy()}\n➖ @{candidate} удалён\n{sep_heavy()}"))
        else:
            await event.respond(strip_ansi(f"Argus | Белый список\n{sep_heavy()}\n⚠️ @{candidate} не найден\n{sep_heavy()}"))
    elif lower_text == "белый список":
        await safe_delete(event)
        wl = load_whitelist()
        if not wl:
            await event.respond(strip_ansi(f"Argus | Доверенные\n{sep_heavy()}\nПусто.\n{sep_heavy()}"))
        else:
            await event.respond(strip_ansi(
                f"Argus | Доверенные\n{sep_heavy()}\n" + "\n".join(f"• @{u}" for u in wl) + f"\n{sep_heavy()}"
            ))
    elif lower_text == "точное время":
        await safe_delete(event)
        await event.respond(get_time_text())
    elif lower_text.startswith("погода"):
        await safe_delete(event)
        parts = text.split(maxsplit=1)
        await event.respond(get_weather(parts[1] if len(parts) > 1 else ""))
    elif lower_text.startswith("гео "):
        await safe_delete(event)
        await event.respond(get_geo_by_address(text[4:].strip()))
    elif lower_text.startswith("досье "):
        await safe_delete(event)
        await event.respond(await get_user_dossier(text[6:].strip()))
    elif lower_text in ("бэкап", "backup"):
        await safe_delete(event)
        backup_file = create_backup()
        if backup_file:
            try:
                await client.send_file(LOG_CHANNEL, backup_file, caption=strip_ansi(
                    f"Argus | Бэкап\n{sep_heavy()}\nФайл: {backup_file}\nДата: {datetime.now().strftime('%d.%m.%Y %H:%M:%S')}\n{sep_heavy()}"
                ))
                await event.respond(strip_ansi(f"Argus | Бэкап\n{sep_heavy()}\n✅ Отправлен\n{sep_heavy()}"))
                os.remove(backup_file)
            except Exception as e:
                logging.exception("backup send")
                await event.respond(strip_ansi(f"Argus | Бэкап\n{sep_heavy()}\n❌ Ошибка: {e}\n{sep_heavy()}"))
        else:
            await event.respond(strip_ansi(f"Argus | Бэкап\n{sep_heavy()}\n❌ Не удалось создать\n{sep_heavy()}"))


async def tracker_loop():
    while True:
        users = load_users()
        current_statuses, current_profiles = load_statuses(), load_profiles()
        os.system('clear')
        print(f"{BLOOD}{BOLD}")
        print(sep_heavy() * 2)
        print("                  ARGUS")
        print("               МОНИТОРИНГ")
        print(sep_heavy() * 2)
        print(f"{RESET}")
        if not users:
            print(f"{YELLOW}Список отслеживаемых пуст.{RESET}")
        else:
            for user in users:
                result = await check_profile_and_status(user, current_statuses, current_profiles)
                print(f"\n{result}")
                print(f"{GRAY}{sep_line()}{RESET}")
                await asyncio.sleep(2)
        save_statuses(current_statuses)
        save_profiles(current_profiles)
        print(f"\n{GRAY}{sep_line()}{RESET}")
        print(f"{WHITE}Обновлено:{RESET} {datetime.now().strftime('%H:%M:%S')}")
        for remaining in range(TRACK_FREQUENCY, 0, -1):
            filled = int((TRACK_FREQUENCY - remaining + 1) / TRACK_FREQUENCY * 10)
            bar = "=" * filled + "-" * (10 - filled)
            print(f"\r{GRAY}След. проверка:{RESET} [{bar}] {remaining} сек.", end="", flush=True)
            await asyncio.sleep(1)
        print(f"\n{GRAY}{sep_line()}{RESET}")


def show_list():
    users = load_users()
    print(f"\n{BLOOD}{BOLD}")
    print(sep_heavy() * 2)
    print("         СПИСОК ОТСЛЕЖИВАЕМЫХ")
    print(sep_heavy() * 2)
    print(f"{RESET}")
    if not users:
        print(f"{YELLOW}Список пуст.{RESET}")
    else:
        for idx, u in enumerate(users, 1):
            print(f"{GRAY}{idx}.{RESET} @{u}")
    input(f"\n{GRAY}Enter...{RESET}")


def show_history():
    users = load_users()
    if not users:
        print(f"\n{YELLOW}Список пуст.{RESET}")
        input(f"\n{GRAY}Enter...{RESET}")
        return
    os.system('clear')
    print(f"{BLOOD}{BOLD}")
    print(sep_heavy() * 2)
    print("              ВЫБОР ЦЕЛИ")
    print(sep_heavy() * 2)
    print(f"{RESET}")
    for idx, u in enumerate(users, 1):
        print(f"{GRAY}{idx}.{RESET} @{u}")
    print(f"{GRAY}0.{RESET} Отмена")
    choice = input(f"\n{BLOOD}Номер {ARROW} {RESET}")
    try:
        idx = int(choice)
        if idx == 0:
            return
        target = users[idx - 1]
    except (ValueError, IndexError):
        print(f"{RED}Неверный выбор!{RESET}")
        time.sleep(1)
        return
    with db_connect() as conn:
        cursor = conn.cursor()
        cursor.execute('SELECT action, timestamp FROM history WHERE username = ? ORDER BY timestamp DESC LIMIT 50', (target,))
        records = cursor.fetchall()
    os.system('clear')
    print(f"{BLOOD}{BOLD}")
    print(sep_heavy() * 2)
    print(f"              ИСТОРИЯ @{target}")
    print(sep_heavy() * 2)
    print(f"{RESET}\n")
    if not records:
        print(f"{YELLOW}История пуста.{RESET}")
    else:
        for action, timestamp in records:
            try:
                dt = datetime.strptime(timestamp, "%Y-%m-%d %H:%M:%S")
            except ValueError:
                dt = datetime.strptime(timestamp, "%d.%m.%Y %H:%M:%S")
            color = GREEN if "Вход" in action else RED
            print(f"{color}[{dt.strftime('%d.%m.%Y %H:%M:%S')}]{RESET} | {WHITE}{action}{RESET}")
    input(f"\n{GRAY}Enter...{RESET}")


def show_help():
    os.system('clear')
    print(f"{BLOOD}{BOLD}")
    print(sep_heavy() * 2)
    print("                  ARGUS")
    print("                 ПОМОЩЬ")
    print(sep_heavy() * 2)
    print(f"{RESET}")
    print("\nКоманды в Telegram:")
    print("  +username       добавить в трекер")
    print("  -username       удалить из трекера")
    print("  +wl username    добавить в белый список")
    print("  -wl username    удалить из белого списка")
    print("  белый список    показать доверенных")
    print("  список          показать отслеживаемых")
    print("  рп список       список РП")
    print("  рп название @ник  выполнить РП")
    print("  +рп название | описание  добавить РП")
    print("  -рп название    удалить РП")
    print("  пет             карточка питомца")
    print("  пет создать имя вид  создать питомца")
    print("  пет кормить     покормить")
    print("  пет гладить     погладить")
    print("  пет играть      поиграть")
    print("  пет гулять      погулять")
    print("  пет спать       уложить спать")
    print("  пет имя новое   переименовать")
    print("  пет удалить     удалить питомца")
    print("  казино          баланс")
    print("  казино бонус    бонус")
    print("  казино монетка ставка [орел/решка]")
    print("  казино слот ставка")
    print("  казино кости ставка 1-6")
    print("  казино рулетка ставка [красное/чёрное/зеро]")
    print("  казино топ      топ игроков")
    print("  напомнить время текст  создать напоминание")
    print("  напоминания     список напоминаний")
    print("  -напомнить ID   удалить напоминание")
    print("  точное время    дата и время")
    print("  погода город    прогноз погоды")
    print("  гео адрес       координаты")
    print("  досье username  информация о профиле")
    print("  толкнуть        вибрация")
    print("  текст сообщение вывод на экран")
    print("  бэкап           резервная копия")
    input(f"\n{GRAY}Enter...{RESET}")


async def main():
    init_db()
    check_password()

    os.system('clear')
    print(f"{GREEN}{BOLD}")
    print(sep_heavy() * 2)
    print("            ДОБРО ПОЖАЛОВАТЬ")
    print("               В СИСТЕМУ")
    print(sep_heavy() * 2)
    print(f"{RESET}")
    time.sleep(1)

    while True:
        os.system('clear')
        print(f"{BLOOD}{BOLD}")
        print(sep_heavy() * 2)
        print("                  ARGUS")
        print("               ГЛАВНОЕ МЕНЮ")
        print(sep_heavy() * 2)
        print(f"{RESET}")
        print("  [1] Мониторинг")
        print("  [2] Список отслеживаемых")
        print("  [3] История отслеживаемых")
        print("  [4] Помощь")
        print("  [5] Завершить работу")
        print(f"{BLOOD}{BOLD}{sep_heavy() * 2}{RESET}")
                choice = input(f"\n{BLOOD}Выбор {ARROW} {RESET}")
        if choice == "2":
            show_list()
        elif choice == "3":
            show_history()
        elif choice == "4":
            show_help()
        elif choice == "5":
            print(f"{RED}Выход...{RESET}")
            sys.exit()
        elif choice == "1":
            break
        else:
            print(f"{RED}Неверный ввод!{RESET}")
            time.sleep(1)

    print(f"\n{BLOOD}[*] Подключение к Telegram...{RESET}")
    if not await client.is_user_authorized():
        await qr_login()
    else:
        await client.start()
    print(f"{GREEN}[+] Соединение установлено.{RESET}")
    print(f"{GREEN}[+] Argus запущен!{RESET}")
    print(f"{GREEN}[+] CTRL+C для остановки.{RESET}\n")
    time.sleep(1)
    asyncio.create_task(reminders_loop())
    await tracker_loop()


if __name__ == '__main__':
    try:
        with client:
            client.loop.run_until_complete(main())
    except KeyboardInterrupt:
        print(f"\n{RED}[!] Трекер остановлен.{RESET}")