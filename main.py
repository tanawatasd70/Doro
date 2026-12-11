import os
import re
import time
import random
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from threading import Thread

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv
from flask import Flask, jsonify
import motor.motor_asyncio
from bson import ObjectId
from bs4 import BeautifulSoup
import yt_dlp

try:
    from curl_cffi.requests import AsyncSession as CurlAsyncSession
    CURL_CFFI_AVAILABLE = True
except ImportError:
    CURL_CFFI_AVAILABLE = False

# ==========================================
# ⚙️ ENV & LOGGING (โหลด .env ก่อนอ่านค่าทุกตัว!)
# ==========================================
load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
)
logger = logging.getLogger("doro")

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
if not DISCORD_TOKEN:
    raise RuntimeError("DISCORD_TOKEN missing in environment.")

MONGO_URI = os.getenv("MONGO_URI")
if not MONGO_URI:
    raise RuntimeError("MONGO_URI missing in environment. (ตั้งค่าใน Render > Environment)")

GROQ_API_KEY = os.getenv("GROQ_API_KEY")
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
GROQ_URL = "https://api.groq.com/openai/v1"
GROQ_PREFERRED = [
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
    "qwen/qwen3-32b",
    "llama-3.3-70b-versatile",
    "llama-3.1-8b-instant",
]
GROQ_SKIP = ("whisper", "orpheus", "guard", "tts", "safeguard", "embed", "compound")

BOT_START_TIME = datetime.now(timezone.utc)
UI_TIMEOUT = 300  # 5 นาที ป้องกัน Memory Leak บน Render (512 MB RAM)

# ==========================================
# 🎨 DORO DESIGN SYSTEM (ธีมสี & UI Helpers)
# ==========================================
THEME_PINK = 0xFF9EBB
THEME_PURPLE = 0xA29BFE
THEME_MINT = 0x55EFC4
THEME_GOLD = 0xFFD166
THEME_CORAL = 0xFF6B6B
THEME_SKY = 0x74B9FF
THEME_DARK = 0x2B2D31
DIVIDER = "━━━━━━━━━━━━━━━━━━━━━━"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def ensure_utc(dt: datetime) -> datetime:
    """แปลง naive datetime เก่าจาก MongoDB ให้เป็น timezone-aware UTC อย่างปลอดภัย"""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_uptime() -> str:
    delta = utc_now() - BOT_START_TIME
    total_sec = int(delta.total_seconds())
    days, rem = divmod(total_sec, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days} วัน")
    if hours:
        parts.append(f"{hours} ชม.")
    if minutes:
        parts.append(f"{minutes} นาที")
    if not parts:
        parts.append(f"{secs} วิ")
    return " ".join(parts)


def make_bar(current: float, total: float, length: int = 10) -> str:
    ratio = max(0.0, min(1.0, (current / total) if total > 0 else 0.0))
    filled = int(round(ratio * length))
    return "▰" * filled + "▱" * (length - filled)


def make_embed(
    title: str,
    description: str = "",
    color: int = THEME_PINK,
    footer: str | None = None,
    thumbnail: str | None = None,
    image: str | None = None,
) -> discord.Embed:
    embed = discord.Embed(
        title=title,
        description=description,
        color=color,
        timestamp=utc_now(),
    )
    if thumbnail:
        embed.set_thumbnail(url=thumbnail)
    if image:
        embed.set_image(url=image)
    embed.set_footer(text=footer or "✨ Doro Control Center • พิมพ์ /menu เพื่อเปิดแผงควบคุม")
    return embed


async def safe_defer(interaction: discord.Interaction, *, ephemeral: bool = False):
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=ephemeral)


async def safe_reply(
    interaction: discord.Interaction,
    content: str | None = None,
    *,
    embed: discord.Embed | None = None,
    view: discord.ui.View | None = None,
    ephemeral: bool = True,
):
    kwargs = {"ephemeral": ephemeral}
    if content is not None:
        kwargs["content"] = content
    if embed is not None:
        kwargs["embed"] = embed
    if view is not None:
        kwargs["view"] = view
    if interaction.response.is_done():
        await interaction.followup.send(**kwargs)
    else:
        await interaction.response.send_message(**kwargs)


def is_safe_self_role(guild: discord.Guild, role: discord.Role) -> bool:
    """ป้องกันไม่ให้สมาชิกธรรมดากดรับยศที่มีสิทธิ์ระดับแอดมิน/Mod หรือยศสูงกว่าบอท"""
    if role.is_default() or role.managed:
        return False
    if guild.me and role >= guild.me.top_role:
        return False
    p = role.permissions
    dangerous = (
        p.administrator
        or p.manage_guild
        or p.manage_roles
        or p.manage_channels
        or p.kick_members
        or p.ban_members
        or p.manage_messages
        or p.manage_webhooks
        or p.moderate_members
    )
    return not dangerous


def explain_role_block(guild: discord.Guild, role: discord.Role) -> str | None:
    """อธิบายเหตุผลที่ยศนี้ใช้รับเองไม่ได้ เพื่อให้แอดมินแก้ได้ตรงจุด"""
    if role.is_default() or role.managed:
        return "❌ ไม่สามารถใช้ยศ `@everyone` หรือยศที่ระบบ/บอทจัดการได้ค่ะ"
    if guild.me and role >= guild.me.top_role:
        return (
            f"❌ ยศ **{role.name}** อยู่สูงกว่าหรือเท่ากับยศของบอท Doro ค่ะ\n"
            f"👉 วิธีแก้: ไปที่ **ตั้งค่าเซิร์ฟเวอร์ (Server Settings) → บทบาท (Roles)** "
            f"แล้วลากยศของบอท **Doro** ขึ้นไปไว้ **เหนือ** ยศ **{role.name}** ค่ะ"
        )
    p = role.permissions
    blocked = []
    if p.administrator: blocked.append("Administrator")
    if p.manage_guild: blocked.append("Manage Server")
    if p.manage_roles: blocked.append("Manage Roles")
    if p.manage_channels: blocked.append("Manage Channels")
    if p.kick_members: blocked.append("Kick Members")
    if p.ban_members: blocked.append("Ban Members")
    if p.manage_messages: blocked.append("Manage Messages")
    if p.manage_webhooks: blocked.append("Manage Webhooks")
    if p.moderate_members: blocked.append("Timeout Members")
    if blocked:
        return (
            f"🛡️ ยศ **{role.name}** มีสิทธิ์ระดับทีมงานเปิดอยู่ (`{', '.join(blocked)}`) จึงถูกกันไม่ให้คนทั่วไปกดรับเองค่ะ\n"
            f"👉 วิธีแก้: ปิดสิทธิ์ข้างต้นในยศ **{role.name}** หรือสร้างยศสมาชิกใหม่ที่ไม่มีสิทธิ์แอดมินค่ะ"
        )
    return None


def can_manage_role(member: discord.Member, role: discord.Role) -> bool:
    """เช็คลำดับยศว่าทั้งแอดมินและบอทมีสิทธิ์แจกยศนี้จริงไหม"""
    guild = member.guild
    if role.is_default() or role.managed:
        return False
    if guild.me and role >= guild.me.top_role:
        return False
    if member.id != guild.owner_id and role >= member.top_role:
        return False
    return True


def is_valid_http_url(url: str) -> bool:
    return bool(re.match(r"^https?://[^\s<>\"']+$", url.strip(), re.IGNORECASE))


# ==========================================
# 🌐 WEB SERVER FOR RENDER (Keep-Alive & Health)
# ==========================================
web_app = Flask("doro_keepalive")


@web_app.route("/")
def home():
    return (
        "<html><head><meta charset='utf-8'><title>Doro Bot</title></head>"
        "<body style='font-family:sans-serif;background:#1e1f22;color:#f2f3f5;padding:32px;'>"
        "<h2>🤖 Doro Bot Engine is Active! ✨</h2>"
        f"<p>⏱️ Uptime: <b>{format_uptime()}</b></p>"
        f"<p>🌐 Servers: <b>{len(bot.guilds) if bot.is_ready() else 'Starting...'}</b></p>"
        "</body></html>"
    )


@web_app.route("/health")
def health():
    return jsonify({
        "status": "ok",
        "ready": bot.is_ready(),
        "uptime": format_uptime(),
        "guilds": len(bot.guilds) if bot.is_ready() else 0,
        "latency_ms": round(bot.latency * 1000) if bot.is_ready() else None,
    })


def _run_web_server():
    port = int(os.environ.get("PORT", 8080))
    # ปิด reloader และลด log รกใน Render
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    web_app.run(host="0.0.0.0", port=port, use_reloader=False)


def server_on():
    t = Thread(target=_run_web_server, daemon=True)
    t.start()


# ==========================================
# 🍃 MONGODB ATLAS & IN-MEMORY CACHES
# ==========================================
mongo_client = motor.motor_asyncio.AsyncIOMotorClient(MONGO_URI)
db = mongo_client["doro_bot"]

# Collections เดิม (รักษา Schema ให้เข้ากัน 100% กับข้อมูลเก่า)
roblox_col = db["roblox_servers"]          # _id: game_key -> {name, url, image}
manual_codes_col = db["manual_codes"]      # _id: game_key -> {entries: [{code, desc}]}
welcome_col = db["welcome_config"]         # _id: guild_id -> {config: {channel_id, autorole_id, modlog_id, levelup_enabled}}
sticky_col = db["sticky_messages"]         # _id: channel_id -> {content, message_id}
afk_col = db["afk_users"]                  # _id: user_id -> {reason}
custom_responses_col = db["custom_responses"]  # _id: guild_id -> {entries: [...], responses: {...}}
reminders_col = db["reminders"]            # _id: auto -> {user_id, channel_id, guild_id, remind_at, message}
warnings_col = db["warnings"]              # _id: auto -> {guild_id, user_id, reason, moderator_id, timestamp}
code_announce_col = db["code_announce"]    # _id: guild_id -> {channels: {game_key: channel_id}}
known_codes_col = db["known_codes"]        # _id: game_key -> {codes: [...]}
music_state_col = db["music_state"]        # _id: guild_id -> {queue: [...], current: {...}|None, loop: bool}

# Collections ใหม่สำหรับฟีเจอร์เสริม
profiles_col = db["user_profiles"]         # _id: f"{guild_id}:{user_id}" -> {guild_id, user_id, xp, level, coins, streak, last_daily}
giveaways_col = db["giveaways"]            # _id: auto -> {guild_id, channel_id, message_id, prize, winners, host_id, end_at, participants, ended}
tickets_col = db["tickets_config"]         # _id: guild_id -> {category_id, support_role_id, counter}

# In-memory Caches (ลดการยิง MongoDB ใน on_message เหลือ 0 query!)
afk_cache: dict[int, str] = {}
sticky_cache: dict[int, dict] = {}
sticky_locks: dict[int, asyncio.Lock] = {}
sticky_last_bump: dict[int, float] = {}
custom_resp_cache: dict[int, dict[str, str]] = {}
welcome_cache: dict[int, dict] = {}
xp_cooldowns: dict[tuple[int, int], float] = {}
votekick_cooldowns: dict[int, float] = {}

default_custom_responses = {
    "bot ชื่ออะไร": "หนูชื่อ **Doro** ค่ะ! เป็นยัยบอทสุดน่ารักประจำเซิร์ฟเวอร์นี้เอง~ 🤖💕",
    "whats your name": "หนูชื่อ **Doro** ค่ะ! เป็นยัยบอทสุดน่ารักของทุกคนน~ 🤖💕",
    "doro ช่วยอะไรได้บ้าง": "หนูเปิดเพลง เล่นมินิเกม ถามตอบ AI แจกของ Giveaway จัดการยศ/Ticket และช่วยดูแลเซิร์ฟได้หมดเลยค่ะ! ลองพิมพ์ `/menu` ดูน้าา ✨",
    "doro สวัสดี": "งื้อออ สวัสดีค่าา! ยินดีที่ได้คุยด้วยนะคะ วันนี้มีอะไรให้หนูช่วยไหมเอ่ย? 🌸",
}


async def init_caches():
    """โหลดข้อมูลที่ใช้บ่อยเข้า RAM ตอนสตาร์ท เพื่อความเร็วและลดโหลด MongoDB"""
    afk_cache.clear()
    async for doc in afk_col.find():
        afk_cache[int(doc["_id"])] = doc.get("reason", "ไปทำธุระก่อนน้าา")

    sticky_cache.clear()
    async for doc in sticky_col.find():
        sticky_cache[int(doc["_id"])] = {
            "content": doc["content"],
            "message_id": doc["message_id"],
        }

    welcome_cache.clear()
    async for doc in welcome_col.find():
        welcome_cache[int(doc["_id"])] = doc.get("config", {})

    custom_resp_cache.clear()
    async for doc in custom_responses_col.find():
        merged = dict(doc.get("responses", {}))
        for item in doc.get("entries", []):
            if item.get("trigger") and item.get("reply") is not None:
                merged[item["trigger"]] = item["reply"]
        custom_resp_cache[int(doc["_id"])] = merged

    logger.info(
        f"โหลด Cache สำเร็จ: AFK={len(afk_cache)}, Sticky={len(sticky_cache)}, "
        f"Welcome={len(welcome_cache)}, CustomResp={len(custom_resp_cache)}"
    )


# ==========================================
# 🤖 BOT SUBCLASS (Proper Lifecycle for Render)
# ==========================================
intents = discord.Intents.default()
intents.message_content = True
intents.voice_states = True
intents.members = True
intents.presences = True


class DoroBot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix="!", intents=intents, help_command=None)
        self.http_session: aiohttp.ClientSession | None = None
        self._synced = False

    async def setup_hook(self):
        self.http_session = aiohttp.ClientSession()
        try:
            await init_caches()
        except Exception as e:
            logger.warning(f"init_caches failed: {type(e).__name__}: {e}")

        try:
            await load_music_state()
        except Exception as e:
            logger.warning(f"load_music_state failed: {type(e).__name__}: {e}")

        # ลงทะเบียน Persistent View ที่ใช้ custom_id ตายตัว
        self.add_view(GameCodeResultView([]))

        if not check_reminders.is_running():
            check_reminders.start()
        if not check_giveaways.is_running():
            check_giveaways.start()

        if not self._synced:
            try:
                synced = await self.tree.sync()
                self._synced = True
                logger.info(f"Synced {len(synced)} slash command(s)")
            except Exception as e:
                logger.warning(f"Slash command sync failed: {type(e).__name__}: {e}")

    async def close(self):
        if self.http_session and not self.http_session.closed:
            await self.http_session.close()
        mongo_client.close()
        await super().close()


bot = DoroBot()


async def get_http_session() -> aiohttp.ClientSession:
    if bot.http_session is None or bot.http_session.closed:
        bot.http_session = aiohttp.ClientSession()
    return bot.http_session


# ==========================================
# 🤖 AI ENGINE (Groq - OpenAI-compatible API)
# ==========================================
async def _groq_pick_model(session: aiohttp.ClientSession) -> str | None:
    async with session.get(
        f"{GROQ_URL}/models",
        headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
        timeout=aiohttp.ClientTimeout(total=30),
    ) as r:
        if r.status != 200:
            return None
        payload = await r.json()
    ids = [m.get("id", "") for m in payload.get("data", [])]
    ids = [i for i in ids if i and not any(s in i.lower() for s in GROQ_SKIP)]
    for pref in GROQ_PREFERRED:
        if pref in ids:
            return pref
    return ids[0] if ids else None


async def ask_llm(prompt: str, system: str | None = None) -> str:
    global GROQ_MODEL
    if not GROQ_API_KEY:
        raise RuntimeError("GROQ_API_KEY is not set")
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    session = await get_http_session()
    for attempt in range(2):
        async with session.post(
            f"{GROQ_URL}/chat/completions",
            headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
            json={"model": GROQ_MODEL, "messages": messages},
            timeout=aiohttp.ClientTimeout(total=60),
        ) as resp:
            data = await resp.json()
            if resp.status == 404 and attempt == 0:
                new_model = await _groq_pick_model(session)
                if new_model and new_model != GROQ_MODEL:
                    logger.warning(f"Groq model {GROQ_MODEL} not found, switching to {new_model}")
                    GROQ_MODEL = new_model
                    continue
            if resp.status != 200:
                err = data.get("error", {}) if isinstance(data, dict) else {}
                raise RuntimeError(f"Groq API {resp.status}: {err.get('message', data)}")
            text = data["choices"][0]["message"].get("content") or ""
            return re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    raise RuntimeError("Groq API: no response")


# ==========================================
# 💾 DATABASE HELPERS (Cached & Safe)
# ==========================================
async def load_roblox_data() -> dict:
    data = {}
    async for doc in roblox_col.find():
        entry = {"name": doc["name"], "url": doc["url"]}
        if doc.get("image"):
            entry["image"] = doc["image"]
        data[doc["_id"]] = entry
    if not data:
        default_data = {"blox_fruits": {"name": "🏴‍☠️ Blox Fruits", "url": "https://www.roblox.com/"}}
        await save_roblox_data(default_data)
        return default_data
    return data


async def save_roblox_data(data: dict):
    existing_ids = {doc["_id"] async for doc in roblox_col.find({}, {"_id": 1})}
    for key, val in data.items():
        await roblox_col.update_one({"_id": key}, {"$set": val}, upsert=True)
    for removed_id in existing_ids - set(data.keys()):
        await roblox_col.delete_one({"_id": removed_id})


# --- Welcome / Mod-Log / Level-Up Config ---
async def get_welcome_config(guild_id: int) -> dict:
    if guild_id in welcome_cache:
        return welcome_cache[guild_id]
    doc = await welcome_col.find_one({"_id": guild_id})
    cfg = doc.get("config", {}) if doc else {}
    welcome_cache[guild_id] = cfg
    return cfg


async def set_welcome_config_field(guild_id: int, field: str, value):
    await welcome_col.update_one({"_id": guild_id}, {"$set": {f"config.{field}": value}}, upsert=True)
    cfg = welcome_cache.setdefault(guild_id, {})
    cfg[field] = value


async def unset_welcome_config_field(guild_id: int, field: str):
    await welcome_col.update_one({"_id": guild_id}, {"$unset": {f"config.{field}": ""}}, upsert=True)
    if guild_id in welcome_cache:
        welcome_cache[guild_id].pop(field, None)


async def delete_welcome_config(guild_id: int):
    await welcome_col.delete_one({"_id": guild_id})
    welcome_cache.pop(guild_id, None)


async def send_modlog(guild: discord.Guild, embed: discord.Embed, view: discord.ui.View | None = None) -> bool:
    """ส่งรายงานไปยังห้อง Mod-Log ที่ตั้งไว้ (คืนค่า True ถ้าส่งสำเร็จ)"""
    cfg = await get_welcome_config(guild.id)
    log_id = cfg.get("modlog_id")
    if not log_id:
        return False
    ch = guild.get_channel(log_id)
    if not ch:
        return False
    try:
        if view is not None:
            await ch.send(embed=embed, view=view)
        else:
            await ch.send(embed=embed)
        return True
    except Exception as e:
        logger.warning(f"send_modlog failed: {type(e).__name__}: {e}")
        return False


# --- Sticky Message (Cached) ---
async def get_sticky(channel_id: int):
    return sticky_cache.get(channel_id)


async def set_sticky(channel_id: int, content: str, message_id: int):
    sticky_cache[channel_id] = {"content": content, "message_id": message_id}
    await sticky_col.update_one(
        {"_id": channel_id},
        {"$set": {"content": content, "message_id": message_id}},
        upsert=True,
    )


async def delete_sticky(channel_id: int):
    old = sticky_cache.pop(channel_id, None)
    await sticky_col.delete_one({"_id": channel_id})
    return old


# --- AFK (Cached) ---
async def get_afk(user_id: int):
    return afk_cache.get(user_id)


async def set_afk(user_id: int, reason: str):
    afk_cache[user_id] = reason
    await afk_col.update_one({"_id": user_id}, {"$set": {"reason": reason}}, upsert=True)


async def clear_afk(user_id: int):
    old = afk_cache.pop(user_id, None)
    await afk_col.delete_one({"_id": user_id})
    return old


# --- Custom Auto-Responses (Cached & Dot-Key Safe) ---
async def get_custom_responses(guild_id: int) -> dict[str, str]:
    if guild_id in custom_resp_cache:
        return custom_resp_cache[guild_id]
    doc = await custom_responses_col.find_one({"_id": guild_id})
    merged = dict(doc.get("responses", {})) if doc else {}
    if doc:
        for item in doc.get("entries", []):
            if item.get("trigger") and item.get("reply") is not None:
                merged[item["trigger"]] = item["reply"]
    custom_resp_cache[guild_id] = merged
    return merged


async def _persist_custom_responses(guild_id: int, mapping: dict[str, str]):
    entries = [{"trigger": k, "reply": v} for k, v in mapping.items()]
    await custom_responses_col.update_one(
        {"_id": guild_id},
        {"$set": {"entries": entries}, "$unset": {"responses": ""}},
        upsert=True,
    )


async def add_custom_response(guild_id: int, trigger: str, reply: str):
    mapping = await get_custom_responses(guild_id)
    mapping[trigger] = reply
    custom_resp_cache[guild_id] = mapping
    await _persist_custom_responses(guild_id, mapping)


async def remove_custom_response(guild_id: int, trigger: str) -> bool:
    mapping = await get_custom_responses(guild_id)
    if trigger not in mapping:
        return False
    del mapping[trigger]
    custom_resp_cache[guild_id] = mapping
    await _persist_custom_responses(guild_id, mapping)
    return True


# --- Duration Parser & Reminders ---
DURATION_PATTERN = re.compile(r"(\d+)\s*(d|h|m|s|วัน|ชม|ชั่วโมง|นาที|วิ)", re.IGNORECASE)


def parse_duration(text: str) -> timedelta | None:
    total_seconds = 0
    found = False
    for amount, unit in DURATION_PATTERN.findall(text.strip().lower()):
        found = True
        amount = int(amount)
        unit = unit.lower()
        if unit in ("d", "วัน"):
            total_seconds += amount * 86400
        elif unit in ("h", "ชม", "ชั่วโมง"):
            total_seconds += amount * 3600
        elif unit in ("m", "นาที"):
            total_seconds += amount * 60
        elif unit in ("s", "วิ"):
            total_seconds += amount
    if not found or total_seconds <= 0:
        return None
    return timedelta(seconds=total_seconds)


async def create_reminder(user_id: int, channel_id, guild_id, remind_at: datetime, content: str):
    result = await reminders_col.insert_one({
        "user_id": user_id,
        "channel_id": channel_id,
        "guild_id": guild_id,
        "remind_at": remind_at,
        "message": content,
    })
    return result.inserted_id


async def get_due_reminders(now: datetime) -> list:
    # รองรับทั้ง naive UTC (ข้อมูลเก่า) และ aware UTC (ข้อมูลใหม่)
    due = []
    async for doc in reminders_col.find():
        r_at = doc.get("remind_at")
        if isinstance(r_at, datetime) and ensure_utc(r_at) <= now:
            due.append(doc)
    return due


async def get_user_reminders(user_id: int) -> list:
    return [doc async for doc in reminders_col.find({"user_id": user_id}).sort("remind_at", 1)]


async def delete_reminder(reminder_id):
    await reminders_col.delete_one({"_id": reminder_id})


# --- Warnings / Mod-Log ---
async def add_warning(guild_id: int, user_id: int, reason: str, moderator_id: int):
    result = await warnings_col.insert_one({
        "guild_id": guild_id,
        "user_id": user_id,
        "reason": reason,
        "moderator_id": moderator_id,
        "timestamp": utc_now(),
    })
    return result.inserted_id


async def get_warnings(guild_id: int, user_id: int) -> list:
    return [doc async for doc in warnings_col.find({"guild_id": guild_id, "user_id": user_id}).sort("timestamp", -1)]


async def delete_warning(warning_id) -> bool:
    result = await warnings_col.delete_one({"_id": warning_id})
    return result.deleted_count > 0


# --- XP / Level & Economy Profiles ---
def xp_needed_for_level(level: int) -> int:
    return 100 + (level * 55) + (level * level * 15)


async def get_profile(guild_id: int, user_id: int) -> dict:
    key = f"{guild_id}:{user_id}"
    doc = await profiles_col.find_one({"_id": key})
    if not doc:
        return {
            "_id": key,
            "guild_id": guild_id,
            "user_id": user_id,
            "xp": 0,
            "level": 0,
            "coins": 100,  # โบนัสเริ่มต้นสำหรับสมาชิกใหม่
            "streak": 0,
            "last_daily": None,
        }
    return doc


async def add_xp_and_coins(guild_id: int, user_id: int, xp_gain: int, coin_gain: int = 0) -> tuple[dict, bool]:
    prof = await get_profile(guild_id, user_id)
    prof["xp"] = prof.get("xp", 0) + xp_gain
    prof["coins"] = max(0, prof.get("coins", 0) + coin_gain)
    leveled_up = False
    while prof["xp"] >= xp_needed_for_level(prof["level"]):
        prof["xp"] -= xp_needed_for_level(prof["level"])
        prof["level"] += 1
        prof["coins"] += 50 + (prof["level"] * 10)  # โบนัสเลเวลอัป
        leveled_up = True
    await profiles_col.update_one(
        {"_id": prof["_id"]},
        {"$set": {
            "guild_id": guild_id,
            "user_id": user_id,
            "xp": prof["xp"],
            "level": prof["level"],
            "coins": prof["coins"],
            "streak": prof.get("streak", 0),
            "last_daily": prof.get("last_daily"),
        }},
        upsert=True,
    )
    return prof, leveled_up


async def adjust_coins(guild_id: int, user_id: int, delta: int) -> int:
    prof = await get_profile(guild_id, user_id)
    new_coins = max(0, prof.get("coins", 0) + delta)
    await profiles_col.update_one(
        {"_id": prof["_id"]},
        {"$set": {
            "guild_id": guild_id,
            "user_id": user_id,
            "xp": prof.get("xp", 0),
            "level": prof.get("level", 0),
            "coins": new_coins,
            "streak": prof.get("streak", 0),
            "last_daily": prof.get("last_daily"),
        }},
        upsert=True,
    )
    return new_coins


async def claim_daily(guild_id: int, user_id: int) -> tuple[bool, int, int, timedelta | None]:
    """คืนค่า (success, reward, streak, remaining_time)"""
    prof = await get_profile(guild_id, user_id)
    now = utc_now()
    last = prof.get("last_daily")
    if isinstance(last, datetime):
        last_utc = ensure_utc(last)
        diff = now - last_utc
        if diff < timedelta(hours=20):
            return False, 0, prof.get("streak", 0), timedelta(hours=20) - diff
        streak = prof.get("streak", 0) + 1 if diff <= timedelta(hours=48) else 1
    else:
        streak = 1

    reward = 150 + min(streak - 1, 10) * 30 + random.randint(0, 50)
    new_coins = prof.get("coins", 0) + reward
    await profiles_col.update_one(
        {"_id": prof["_id"]},
        {"$set": {
            "guild_id": guild_id,
            "user_id": user_id,
            "xp": prof.get("xp", 0),
            "level": prof.get("level", 0),
            "coins": new_coins,
            "streak": streak,
            "last_daily": now,
        }},
        upsert=True,
    )
    return True, reward, streak, None


async def get_leaderboard(guild_id: int, sort_by: str = "level", limit: int = 10) -> list:
    if sort_by == "coins":
        cursor = profiles_col.find({"guild_id": guild_id}).sort([("coins", -1)]).limit(limit)
    else:
        cursor = profiles_col.find({"guild_id": guild_id}).sort([("level", -1), ("xp", -1)]).limit(limit)
    return [doc async for doc in cursor]


# ==========================================
# 🎵 MUSIC SYSTEM ENGINE
# ==========================================
music_queues: dict[int, list[dict]] = {}
current_songs: dict[int, dict] = {}
loop_status: dict[int, bool] = {}

YTDL_OPTIONS = {
    "format": "bestaudio/best",
    "noplaylist": True,
    "quiet": True,
    "no_warnings": True,
    "default_search": "ytsearch",
    "source_address": "0.0.0.0",
}
FFMPEG_OPTIONS = {
    "before_options": "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
    "options": "-vn",
}


def _sanitize_song(song: dict) -> dict:
    return {
        "title": song.get("title"),
        "webpage_url": song.get("webpage_url"),
        "thumbnail": song.get("thumbnail"),
        "requester": song.get("requester"),
        "duration": song.get("duration"),
    }


def format_duration_sec(sec) -> str:
    if not sec or not isinstance(sec, (int, float)):
        return "Live / ไม่ทราบ"
    sec = int(sec)
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


async def save_music_state(guild_id: int):
    queue_ref = [_sanitize_song(s) for s in music_queues.get(guild_id, [])]
    current = current_songs.get(guild_id)
    current_ref = _sanitize_song(current) if current else None
    if not queue_ref and not current_ref:
        await music_state_col.delete_one({"_id": guild_id})
        return
    await music_state_col.update_one(
        {"_id": guild_id},
        {"$set": {"queue": queue_ref, "current": current_ref, "loop": loop_status.get(guild_id, False)}},
        upsert=True,
    )


async def load_music_state():
    async for doc in music_state_col.find():
        guild_id = doc["_id"]
        queue = list(doc.get("queue") or [])
        current = doc.get("current")
        if current:
            queue = [current] + queue
        if queue:
            music_queues[guild_id] = queue
        if doc.get("loop"):
            loop_status[guild_id] = True
    if music_queues:
        logger.info(f"โหลดคิวเพลงค้างจาก MongoDB กลับมาแล้วสำหรับ {len(music_queues)} เซิร์ฟเวอร์")


async def extract_song_info(query: str) -> dict:
    def _extract():
        with yt_dlp.YoutubeDL(YTDL_OPTIONS) as ytdl:
            info = ytdl.extract_info(query, download=False)
            if "entries" in info:
                entries = [e for e in info["entries"] if e]
                if not entries:
                    raise ValueError("no results")
                info = entries[0]
            return info

    return await bot.loop.run_in_executor(None, _extract)


def check_same_vc(interaction: discord.Interaction) -> str | None:
    """ตรวจว่าผู้ใช้อยู่ห้องเสียงเดียวกับบอทหรือไม่ (คืนข้อความเตือนถ้าไม่ผ่าน)"""
    if not interaction.user.voice or not interaction.user.voice.channel:
        return "❌ คุณพี่ต้องเข้ามาอยู่ในห้องเสียงก่อนน้าา~"
    vc = interaction.guild.voice_client if interaction.guild else None
    if vc and vc.is_connected() and vc.channel != interaction.user.voice.channel:
        return f"❌ ต้องอยู่ในห้องเสียง **{vc.channel.name}** เดียวกับน้อน Doro ถึงจะสั่งควบคุมได้ค่ะ"
    return None


def play_next_song(guild_id, vc, channel):
    asyncio.run_coroutine_threadsafe(_play_next_song_async(guild_id, vc, channel), bot.loop)


async def _play_next_song_async(guild_id, vc, channel):
    if not vc or not vc.is_connected():
        current_songs.pop(guild_id, None)
        await save_music_state(guild_id)
        return

    if loop_status.get(guild_id) and guild_id in current_songs:
        song = current_songs[guild_id]
    elif music_queues.get(guild_id):
        song = music_queues[guild_id].pop(0)
        current_songs[guild_id] = song
    else:
        current_songs.pop(guild_id, None)
        await save_music_state(guild_id)
        try:
            await vc.disconnect()
        except Exception as e:
            logger.warning(f"vc.disconnect failed: {type(e).__name__}: {e}")
        try:
            await channel.send("🎵 คิวเพลงหมดแล้ว หนูขอตัวออกจากห้องเสียงก่อนนะค๊าา~", delete_after=15)
        except Exception:
            pass
        return

    if not song.get("url"):
        try:
            info = await extract_song_info(song["webpage_url"])
            song["url"] = info["url"]
        except Exception as e:
            logger.warning(f"refresh stream url failed for '{song.get('title')}': {type(e).__name__}: {e}")
            try:
                await channel.send(
                    f"❌ เปิดเพลง **{song.get('title', '?')}** ไม่ได้ค่ะ (ลิงก์หมดอายุหรือโดนบล็อก) ข้ามไปเพลงถัดไปน้าา",
                    delete_after=10,
                )
            except Exception:
                pass
            current_songs.pop(guild_id, None)
            return await _play_next_song_async(guild_id, vc, channel)

    try:
        source = discord.FFmpegPCMAudio(song["url"], **FFMPEG_OPTIONS)
        vc.play(source, after=lambda e: play_next_song(guild_id, vc, channel))
        await save_music_state(guild_id)
    except Exception as e:
        logger.warning(f"vc.play failed: {type(e).__name__}: {e}")


# ==========================================
# ⏰ BACKGROUND TASKS (Reminders & Giveaways)
# ==========================================
@tasks.loop(seconds=30)
async def check_reminders():
    now = utc_now()
    due = await get_due_reminders(now)
    for r in due:
        try:
            embed = make_embed(
                title="⏰ ถึงเวลาแจ้งเตือนแล้วค่าา!",
                description=f"📝 {r['message']}",
                color=THEME_GOLD,
                footer="✨ Doro Reminder System",
            )
            if r.get("channel_id"):
                channel = bot.get_channel(r["channel_id"])
                if channel:
                    await channel.send(content=f"<@{r['user_id']}>", embed=embed)
            else:
                user = await bot.fetch_user(r["user_id"])
                if user:
                    await user.send(embed=embed)
        except Exception as e:
            logger.warning(f"reminder send failed: {type(e).__name__}: {e}")
        finally:
            await delete_reminder(r["_id"])


@check_reminders.before_loop
async def before_check_reminders():
    await bot.wait_until_ready()


async def finish_giveaway(doc: dict):
    """ปิดกิจกรรมแจกของและประกาศผลผู้โชคดี"""
    gw_id = doc["_id"]
    await giveaways_col.update_one({"_id": gw_id}, {"$set": {"ended": True}})

    participants = list(set(doc.get("participants", [])))
    winners_count = max(1, int(doc.get("winners", 1)))
    prize = doc.get("prize", "ของรางวัลปริศนา")

    if participants:
        picked = random.sample(participants, min(winners_count, len(participants)))
        winner_mentions = ", ".join(f"<@{uid}>" for uid in picked)
        result_text = (
            f"🎁 **ของรางวัล:** {prize}\n"
            f"🏆 **ผู้โชคดี ({len(picked)} คน):** {winner_mentions}\n"
            f"👥 **ผู้เข้าร่วมทั้งหมด:** {len(participants)} คน"
        )
    else:
        picked = []
        winner_mentions = "ไม่มีผู้เข้าร่วม"
        result_text = f"🎁 **ของรางวัล:** {prize}\n😢 ไม่มีใครกดเข้าร่วมกิจกรรมนี้เลยค่ะ"

    channel = bot.get_channel(doc.get("channel_id"))
    if not channel:
        return

    ended_embed = make_embed(
        title="🎉 กิจกรรมแจกของจบลงแล้วค่าา!",
        description=f"{result_text}\n\n{DIVIDER}\nจัดโดย <@{doc.get('host_id')}>",
        color=THEME_MINT if picked else THEME_CORAL,
        footer=f"Giveaway ID: {str(gw_id)[-6:]} • สิ้นสุดแล้ว",
    )

    reroll_view = discord.ui.View(timeout=None)
    reroll_view.add_item(
        discord.ui.Button(
            label="🔄 สุ่มผู้โชคดีใหม่ (แอดมิน)",
            style=discord.ButtonStyle.secondary,
            custom_id=f"giveaway_reroll:{gw_id}",
        )
    )

    try:
        msg = await channel.fetch_message(doc["message_id"])
        await msg.edit(embed=ended_embed, view=reroll_view)
    except Exception:
        pass

    try:
        if picked:
            await channel.send(
                content=f"🎊 ยินดีด้วยกับ {winner_mentions}! คุณได้รับรางวัล **{prize}** ค๊าา! 🎉"
            )
        else:
            await channel.send(f"📭 กิจกรรมแจก **{prize}** จบลงแล้วโดยไม่มีผู้เข้าร่วมค่ะ")
    except Exception as e:
        logger.warning(f"giveaway announce failed: {type(e).__name__}: {e}")


@tasks.loop(seconds=20)
async def check_giveaways():
    now = utc_now()
    async for doc in giveaways_col.find({"ended": False}):
        end_at = doc.get("end_at")
        if isinstance(end_at, datetime) and ensure_utc(end_at) <= now:
            try:
                await finish_giveaway(doc)
            except Exception as e:
                logger.warning(f"finish_giveaway failed: {type(e).__name__}: {e}")


@check_giveaways.before_loop
async def before_check_giveaways():
    await bot.wait_until_ready()


# ==========================================
# 🔓 PERSISTENT GROUP ROLE PANEL (🐈‍⬛ BLACK CAT)
# ==========================================
async def handle_dynamic_group_join(interaction: discord.Interaction, role_id: int):
    """ใช้ร่วมกันได้ทั้งจาก View ใน RAM และ on_interaction หลัง Render รีสตาร์ท"""
    if not interaction.guild:
        return await safe_reply(interaction, "❌ คำสั่งนี้ใช้ได้เฉพาะในเซิร์ฟเวอร์ค่ะ")
    await safe_defer(interaction, ephemeral=True)
    role = interaction.guild.get_role(role_id)
    if not role:
        return await interaction.followup.send(
            "❌ งื้อออ น้อนหาตัวยศนี้ในเซิร์ฟไม่เจอ แอดมินลบยศไปหรือเปล่านะ?", ephemeral=True
        )
    if not is_safe_self_role(interaction.guild, role):
        return await interaction.followup.send(
            "🛡️ ยศนี้มีสิทธิ์ระดับทีมงานหรืออยู่สูงกว่ายศของน้อน Doro ไม่สามารถกดรับเองได้ค่ะ", ephemeral=True
        )

    if role in interaction.user.roles:
        try:
            await interaction.user.remove_roles(role, reason="Doro Self-Role Toggle")
            return await interaction.followup.send(
                f"🏃‍♂️ ถอนยศ **{role.name}** เรียบร้อยค๊าา ไว้แวะมาใหม่น้าา", ephemeral=True
            )
        except discord.Forbidden:
            return await interaction.followup.send("❌ น้อนไม่มีสิทธิ์ถอนยศนี้ค๊าา", ephemeral=True)

    try:
        await interaction.user.add_roles(role, reason="Doro Self-Role Toggle")
        await interaction.followup.send(
            f"🎉 ยินดีต้อนรับเข้าสู่กลุ่มค๊าา! มอบยศ **{role.name}** ให้เรียบร้อยแล้วน้าา~ 💕", ephemeral=True
        )
    except discord.Forbidden:
        await interaction.followup.send(
            "❌ น้อน Doro ไม่มีสิทธิ์แจกยศนี้ รบกวนแอดมินลากยศของบอทให้สูงกว่ายศที่จะแจกน้าา", ephemeral=True
        )


class DynamicGroupJoinView(discord.ui.View):
    def __init__(self, role_id: int, emoji_str: str):
        super().__init__(timeout=None)
        self.role_id = role_id
        self.emoji_str = emoji_str

        label_map = {
            "🌸": "ดอกไม้",
            "🔓": "เข้าสู่กลุ่ม",
            "⚔️": "รับยศนักรบ",
            "🔥": "รับยศสายเดือด",
        }
        btn_label = label_map.get(emoji_str, "รับยศกลุ่ม")
        btn_style = discord.ButtonStyle.danger if emoji_str == "🌸" else discord.ButtonStyle.secondary

        btn = discord.ui.Button(
            label=btn_label,
            style=btn_style,
            emoji=emoji_str,
            custom_id=f"doro_dyn_join_{role_id}",
        )
        btn.callback = self.button_callback
        self.add_item(btn)

    async def button_callback(self, interaction: discord.Interaction):
        await handle_dynamic_group_join(interaction, self.role_id)


class RoleSetupAdminView(discord.ui.View):
    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=120)
        self.guild = guild
        self.selected_role_id: int | None = None
        self.selected_emoji = "🌸"
        self.group_images = [
            "https://images.alphacoders.com/133/1330962.png",
            "https://images.alphacoders.com/112/1123447.jpg",
        ]

        self.role_select = discord.ui.RoleSelect(
            placeholder="🎨 1. เลือกยศที่จะให้คนกดรับ (ค้นหาได้ทุกยศ)...", row=0
        )
        self.role_select.callback = self.role_callback
        self.add_item(self.role_select)

        emoji_options = [
            discord.SelectOption(label="🌸 ดอกไม้ซากุระ", value="🌸", emoji="🌸"),
            discord.SelectOption(label="🔓 กุญแจปลดล็อกห้อง", value="🔓", emoji="🔓"),
            discord.SelectOption(label="⚔️ ดาบไขว้สายบวก", value="⚔️", emoji="⚔️"),
            discord.SelectOption(label="🔥 ไฟบรรลัยกัลป์", value="🔥", emoji="🔥"),
        ]
        self.emoji_select = discord.ui.Select(
            placeholder="✨ 2. เลือกอิโมจิประจำปุ่มกด...", options=emoji_options, row=1
        )
        self.emoji_select.callback = self.emoji_callback
        self.add_item(self.emoji_select)

    async def role_callback(self, interaction: discord.Interaction):
        if not interaction.user.guild_permissions.manage_roles:
            return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Manage Roles ค่ะ")
        role = self.role_select.values[0]
        err = explain_role_block(self.guild, role)
        if err:
            self.selected_role_id = None
            return await safe_reply(interaction, err)
        self.selected_role_id = role.id
        await safe_reply(interaction, f"✅ เลือกยศ **{role.name}** เรียบร้อย! เลือกอิโมจิแล้วกดยืนยันได้เลยค่ะ")

    async def emoji_callback(self, interaction: discord.Interaction):
        if not interaction.user.guild_permissions.manage_roles:
            return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Manage Roles ค่ะ")
        self.selected_emoji = self.emoji_select.values[0]
        await safe_defer(interaction)

    @discord.ui.button(label="🚀 ยืนยันและสร้างแผงรับยศ", style=discord.ButtonStyle.success, row=2)
    async def confirm_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.user.guild_permissions.manage_roles:
            return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Manage Roles ค่ะ")
        if not self.selected_role_id:
            return await safe_reply(interaction, "❌ คุณพี่ลืมเลือกยศหรือเปล่าค๊าา? โปรดเลือกยศก่อนน้าา")

        role = self.guild.get_role(self.selected_role_id)
        if not role:
            return await safe_reply(interaction, "❌ ไม่พบยศนี้ในเซิร์ฟเวอร์แล้วค่ะ")
        err = explain_role_block(self.guild, role)
        if err:
            return await safe_reply(interaction, err)

        await safe_defer(interaction)
        embed = make_embed(
            title="🌸 ยินดีต้อนรับเข้าสู่พื้นที่พิเศษค๊าา",
            description=(
                f"### ดีใจมากที่ท่านเข้ามา 😉\n"
                f"กดปุ่ม {self.selected_emoji} ด้านล่างเพื่อรับยศ **{role.name}** และยืนยันตัวตนได้เลยนะคะ 🫠\n\n"
                f"{DIVIDER}\n"
                f"**แมวทมิฬ FAMILY 🐈‍⬛🖤**"
            ),
            color=THEME_PINK,
            thumbnail="https://i.ytimg.com/vi/jrhV4oltZd0/maxresdefault.jpg",
            image=random.choice(self.group_images),
            footer="✨ ปุ่มนี้ใช้งานได้ตลอดแม้บอทรีสตาร์ท • กดซ้ำเพื่อถอนยศ",
        )
        await interaction.channel.send(
            embed=embed, view=DynamicGroupJoinView(self.selected_role_id, self.selected_emoji)
        )
        try:
            await interaction.delete_original_response()
        except Exception:
            pass


# ==========================================
# 🎛️ UPGRADED MAIN CONTROL DASHBOARD
# ==========================================
def generate_main_menu_embed(guild: discord.Guild) -> discord.Embed:
    guild_id = guild.id
    song = current_songs.get(guild_id)
    vc = guild.voice_client
    cfg = welcome_cache.get(guild_id, {})

    online_count = len([m for m in guild.members if not m.bot and m.status != discord.Status.offline])
    ping_ms = round(bot.latency * 1000) if bot.is_ready() else 0

    embed = make_embed(
        title="🌸 Doro Control Center • แผงควบคุมอัจฉริยะ",
        description=(
            "ยินดีต้อนรับค๊าา! เลือกหมวดหมู่จาก **Dropdown ด้านล่าง** หรือกดปุ่มลัดเพื่อใช้งานได้ทันทีเลยน้าา ✨\n"
            f"{DIVIDER}"
        ),
        color=THEME_PINK,
        footer=f"✨ Doro Bot • Ping {ping_ms}ms • ออนไลน์มาแล้ว {format_uptime()}",
    )

    # สถานะเซิร์ฟเวอร์แบบย่อ
    welcome_badge = "🟢 เปิด" if cfg.get("channel_id") else "⚪ ปิด"
    modlog_badge = "🟢 เปิด" if cfg.get("modlog_id") else "⚪ ปิด"
    ai_badge = "🟢 พร้อม" if GROQ_API_KEY else "🔴 ปิด"
    embed.add_field(
        name="📊 สถานะเซิร์ฟเวอร์ & ระบบ",
        value=(
            f"👥 สมาชิก: **{guild.member_count}** *(ออนไลน์ {online_count})*\n"
            f"👋 ต้อนรับ: {welcome_badge} • 📝 Mod-Log: {modlog_badge} • 🤖 AI: {ai_badge}"
        ),
        inline=False,
    )

    # สถานะเพลงปัจจุบัน
    if vc and vc.is_connected() and song:
        state_icon = "⏸️ พักชั่วคราว" if vc.is_paused() else "▶️ กำลังเล่น"
        loop_badge = " • 🔁 วนเพลง" if loop_status.get(guild_id) else ""
        dur_str = format_duration_sec(song.get("duration"))
        embed.add_field(
            name=f"🎵 เครื่องเล่นเพลง ({state_icon}{loop_badge})",
            value=(
                f"**เพลง:** [{song['title']}]({song['webpage_url']})\n"
                f"⏱️ `{dur_str}` • 👤 ขอโดย: **{song['requester']}**"
            ),
            inline=False,
        )
        if song.get("thumbnail"):
            embed.set_thumbnail(url=song["thumbnail"])
        q = music_queues.get(guild_id, [])
        if q:
            q_lines = [f"`{idx+1}.` {s['title'][:45]}" for idx, s in enumerate(q[:3])]
            if len(q) > 3:
                q_lines.append(f"_...และอีก {len(q) - 3} เพลงในคิว_")
            embed.add_field(name=f"📋 คิวถัดไป ({len(q)} เพลง)", value="\n".join(q_lines), inline=False)
    else:
        q_waiting = len(music_queues.get(guild_id, []))
        extra = f" *(มีคิวค้าง {q_waiting} เพลง)*" if q_waiting else ""
        embed.add_field(
            name="🎵 เครื่องเล่นเพลง",
            value=f"💤 ยังไม่ได้เปิดเพลง{extra} — กดปุ่ม **🎵 เพลง** เพื่อเริ่มได้เลยค่ะ",
            inline=False,
        )
        if bot.user and bot.user.display_avatar:
            embed.set_thumbnail(url=bot.user.display_avatar.url)

    return embed


async def update_music_menu_embed(message: discord.Message | None, guild: discord.Guild):
    try:
        if message:
            await message.edit(embed=generate_main_menu_embed(guild), view=MusicControlView(guild))
    except Exception as e:
        logger.warning(f"Error updating music menu: {type(e).__name__}: {e}")


class QuickAskAIModal(discord.ui.Modal, title="🤖 ถามคำถามกับ Doro AI"):
    def __init__(self):
        super().__init__()
        self.question_input = discord.ui.TextInput(
            label="อยากถามอะไรน้อน Doro ดีค๊าา?",
            placeholder="เช่น แนะนำอนิเมะสนุกๆ 3 เรื่อง หรือช่วยเขียนโค้ด Python",
            style=discord.TextStyle.paragraph,
            max_length=1000,
            required=True,
        )
        self.add_item(self.question_input)

    async def on_submit(self, interaction: discord.Interaction):
        if not GROQ_API_KEY:
            return await safe_reply(interaction, "❌ ยังไม่ได้ตั้งค่า `GROQ_API_KEY` ในระบบค่ะ")
        await safe_defer(interaction, ephemeral=False)
        q = self.question_input.value.strip()
        try:
            ans = await ask_llm(
                q,
                system="คุณคือบอท Discord ชื่อ Doro ตอบคำถามเป็นภาษาไทยอย่างเป็นกันเอง น่ารัก กระชับ และเป็นประโยชน์",
            ) or "ขอโทษค่ะ Doro คิดคำตอบไม่ออก ลองถามใหม่อีกครั้งนะ"
            embed = make_embed(
                title="🤖 Doro AI ตอบคำถาม",
                description=f"**คำถามจาก {interaction.user.mention}:**\n> {q[:300]}\n\n{DIVIDER}\n{ans[:3400]}",
                color=THEME_PURPLE,
                footer=f"✨ Powered by Groq ({GROQ_MODEL})",
            )
            await interaction.followup.send(embed=embed)
        except Exception as e:
            await interaction.followup.send(f"❌ เชื่อมต่อ AI ไม่สำเร็จค่ะ: `{e}`", ephemeral=True)


class BotCommandControlSelect(discord.ui.Select):
    def __init__(self):
        options = [
            discord.SelectOption(
                label="🏠 หน้าแรก (Dashboard)",
                description="กลับหน้าหลักและรีเฟรชสถานะเซิร์ฟเวอร์",
                value="main_menu",
            )
        ]
        for key, cat in CATEGORY_REGISTRY.items():
            options.append(
                discord.SelectOption(label=cat["label"][:100], description=cat["description"][:100], value=key)
            )
        super().__init__(
            placeholder="🎛️ เลือกหมวดหมู่การทำงานของน้อน Doro...",
            min_values=1,
            max_values=1,
            options=options,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction):
        await safe_defer(interaction)
        value = self.values[0]
        guild = interaction.guild
        if value == "main_menu":
            await interaction.message.edit(embed=generate_main_menu_embed(guild), view=BotControlMenuView(guild))
            return
        category = CATEGORY_REGISTRY.get(value)
        if not category:
            return
        items_preview = "\n".join(
            f"• **{ACTION_REGISTRY[it]['label']}** — {ACTION_REGISTRY[it]['description']}"
            for it in category["items"]
            if it in ACTION_REGISTRY
        )
        embed = make_embed(
            title=category["label"],
            description=f"เลือกฟังก์ชันที่ต้องการจากเมนูด้านล่างได้เลยค๊าา ✨\n\n{DIVIDER}\n{items_preview}",
            color=category.get("color", THEME_PINK),
        )
        await interaction.message.edit(embed=embed, view=CategoryMenuView(guild, value))


class CategoryItemSelect(discord.ui.Select):
    def __init__(self, category_key: str):
        self.category_key = category_key
        category = CATEGORY_REGISTRY[category_key]
        options = [
            discord.SelectOption(
                label=ACTION_REGISTRY[item]["label"][:100],
                description=ACTION_REGISTRY[item]["description"][:100],
                value=item,
            )
            for item in category["items"]
            if item in ACTION_REGISTRY
        ]
        super().__init__(placeholder="👉 เลือกฟังก์ชันที่ต้องการ...", min_values=1, max_values=1, options=options, row=0)

    async def callback(self, interaction: discord.Interaction):
        await safe_defer(interaction)
        action = ACTION_REGISTRY.get(self.values[0])
        if not action:
            return
        embed, view = await action["build"](interaction.guild)
        await interaction.message.edit(embed=embed, view=view)


class CategoryMenuView(discord.ui.View):
    def __init__(self, guild: discord.Guild, category_key: str):
        super().__init__(timeout=UI_TIMEOUT)
        self.guild = guild
        self.add_item(CategoryItemSelect(category_key))

    @discord.ui.button(label="กลับหน้าแรก", style=discord.ButtonStyle.secondary, emoji="↩️", row=1)
    async def back_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await safe_defer(interaction)
        await interaction.message.edit(embed=generate_main_menu_embed(self.guild), view=BotControlMenuView(self.guild))


class BotControlMenuView(discord.ui.View):
    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=UI_TIMEOUT)
        self.guild = guild
        self.add_item(BotCommandControlSelect())

    @discord.ui.button(label="เพลง", style=discord.ButtonStyle.primary, emoji="🎵", row=1)
    async def quick_music_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await safe_defer(interaction)
        embed, view = await _build_music_view(self.guild)
        await interaction.message.edit(embed=embed, view=view)

    @discord.ui.button(label="มินิเกม", style=discord.ButtonStyle.success, emoji="🎮", row=1)
    async def quick_games_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await safe_defer(interaction)
        embed, view = await _build_minigames_view(self.guild)
        await interaction.message.edit(embed=embed, view=view)

    @discord.ui.button(label="ล้างแชท", style=discord.ButtonStyle.secondary, emoji="🧹", row=1)
    async def quick_clear_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await safe_defer(interaction)
        embed, view = await _build_clear_view(self.guild)
        await interaction.message.edit(embed=embed, view=view)

    @discord.ui.button(label="ถาม AI", style=discord.ButtonStyle.primary, emoji="🤖", row=1)
    async def quick_ai_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(QuickAskAIModal())

    @discord.ui.button(label="รีเฟรช", style=discord.ButtonStyle.secondary, emoji="🔄", row=2)
    async def refresh_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await safe_defer(interaction)
        await interaction.message.edit(embed=generate_main_menu_embed(self.guild), view=BotControlMenuView(self.guild))

    @discord.ui.button(label="ปิดแผงควบคุม", style=discord.ButtonStyle.danger, emoji="✖️", row=2)
    async def cancel_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await safe_defer(interaction)
        try:
            await interaction.message.delete()
        except Exception:
            pass


class BackToMainOnlyView(discord.ui.View):
    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=UI_TIMEOUT)
        self.guild = guild

    @discord.ui.button(label="ย้อนกลับหน้าแรก", style=discord.ButtonStyle.secondary, emoji="⬅️")
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await safe_defer(interaction)
        await interaction.message.edit(embed=generate_main_menu_embed(self.guild), view=BotControlMenuView(self.guild))


# ==========================================
# 🎵 UPGRADED MUSIC CONTROL & MODAL
# ==========================================
class MusicSearchModal(discord.ui.Modal, title="🎵 ค้นหาและเพิ่มเพลงลงคิว"):
    def __init__(self, current_msg=None):
        super().__init__()
        self.current_msg = current_msg
        self.song_query = discord.ui.TextInput(
            label="ชื่อเพลง หรือ ลิงก์ YouTube",
            placeholder="เช่น ฝนตกไหม - Three Man Down",
            required=True,
            max_length=200,
        )
        self.add_item(self.song_query)

    async def on_submit(self, interaction: discord.Interaction):
        err = check_same_vc(interaction)
        if err:
            return await safe_reply(interaction, err)
        await safe_defer(interaction, ephemeral=True)
        query = self.song_query.value.strip()
        guild = interaction.guild

        try:
            info = await extract_song_info(query)
            song_data = {
                "url": info["url"],
                "title": info["title"],
                "webpage_url": info["webpage_url"],
                "thumbnail": info.get("thumbnail"),
                "duration": info.get("duration"),
                "requester": interaction.user.display_name,
            }
        except Exception as e:
            logger.warning(f"yt_dlp search failed: {type(e).__name__}: {e}")
            return await interaction.followup.send(
                "❌ งื้อออ หนูหาเพลงนี้ไม่เจอหรือติดบล็อกจาก YouTube ค๊าา ลองเปลี่ยนชื่อเพลงดูน้าา", ephemeral=True
            )

        guild_id = guild.id
        vc = guild.voice_client
        if not vc:
            try:
                vc = await interaction.user.voice.channel.connect()
            except Exception as e:
                return await interaction.followup.send(f"❌ เข้าห้องเสียงไม่ได้ค่ะ: `{type(e).__name__}`", ephemeral=True)

        music_queues.setdefault(guild_id, [])
        if vc.is_playing() or vc.is_paused():
            music_queues[guild_id].append(song_data)
            await save_music_state(guild_id)
            await interaction.followup.send(
                f"📋 เพิ่มเพลง **{song_data['title']}** เข้าสู่คิวลำดับที่ #{len(music_queues[guild_id])} เรียบร้อยค่ะ!",
                ephemeral=True,
            )
        else:
            current_songs[guild_id] = song_data
            source = discord.FFmpegPCMAudio(song_data["url"], **FFMPEG_OPTIONS)
            vc.play(source, after=lambda e: play_next_song(guild_id, vc, interaction.channel))
            await save_music_state(guild_id)
            await interaction.followup.send(f"▶️ กำลังเปิดเพลง **{song_data['title']}** ค๊าา!", ephemeral=True)

        target_msg = self.current_msg or interaction.message
        await update_music_menu_embed(target_msg, guild)


class MusicControlView(discord.ui.View):
    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=UI_TIMEOUT)
        self.guild = guild

    @discord.ui.button(label="เข้าห้องเสียง", style=discord.ButtonStyle.primary, emoji="🎙️", row=0)
    async def join_vc_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.user.voice or not interaction.user.voice.channel:
            return await safe_reply(interaction, "❌ คุณพี่ต้องเข้าห้องเสียงก่อนน้าา หนูจะได้ตามไปถูกห้องงับ")
        await safe_defer(interaction, ephemeral=True)
        vc = interaction.guild.voice_client
        try:
            if not vc:
                await interaction.user.voice.channel.connect()
            else:
                await vc.move_to(interaction.user.voice.channel)
            await interaction.followup.send(
                f"📥 น้อน Doro เข้าห้อง **{interaction.user.voice.channel.name}** แล้วค๊าา!", ephemeral=True
            )
        except Exception as e:
            await interaction.followup.send(f"❌ เข้าห้องเสียงไม่สำเร็จ: `{type(e).__name__}`", ephemeral=True)
        await update_music_menu_embed(interaction.message, self.guild)

    @discord.ui.button(label="เปิด/เพิ่มเพลง", style=discord.ButtonStyle.success, emoji="🔍", row=0)
    async def search_play_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(MusicSearchModal(current_msg=interaction.message))

    @discord.ui.button(label="พัก/เล่นต่อ", style=discord.ButtonStyle.secondary, emoji="⏯️", row=0)
    async def pause_resume_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        err = check_same_vc(interaction)
        if err:
            return await safe_reply(interaction, err)
        vc = interaction.guild.voice_client
        if not vc or not (vc.is_playing() or vc.is_paused()):
            return await safe_reply(interaction, "❌ ตอนนี้ยังไม่ได้เปิดเพลงค่ะ")
        await safe_defer(interaction)
        if vc.is_paused():
            vc.resume()
        else:
            vc.pause()
        await update_music_menu_embed(interaction.message, self.guild)

    @discord.ui.button(label="ข้ามเพลง", style=discord.ButtonStyle.secondary, emoji="⏭️", row=0)
    async def skip_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        err = check_same_vc(interaction)
        if err:
            return await safe_reply(interaction, err)
        vc = interaction.guild.voice_client
        if not vc or not (vc.is_playing() or vc.is_paused()):
            return await safe_reply(interaction, "❌ ไม่มีเพลงกำลังเล่นอยู่ค่ะ")
        await safe_defer(interaction, ephemeral=True)
        loop_status[self.guild.id] = False
        vc.stop()
        await interaction.followup.send("⏭️ ข้ามเพลงให้แล้วค๊าา!", ephemeral=True)
        await asyncio.sleep(0.5)
        await update_music_menu_embed(interaction.message, self.guild)

    @discord.ui.button(label="วนเพลง", style=discord.ButtonStyle.secondary, emoji="🔁", row=1)
    async def loop_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        err = check_same_vc(interaction)
        if err:
            return await safe_reply(interaction, err)
        await safe_defer(interaction, ephemeral=True)
        gid = self.guild.id
        loop_status[gid] = not loop_status.get(gid, False)
        await save_music_state(gid)
        state = "เปิดโหมดวนเพลงแล้ว 🔁" if loop_status[gid] else "ปิดโหมดวนเพลงแล้ว"
        await interaction.followup.send(f"🎵 {state}", ephemeral=True)
        await update_music_menu_embed(interaction.message, self.guild)

    @discord.ui.button(label="สลับคิว", style=discord.ButtonStyle.secondary, emoji="🔀", row=1)
    async def shuffle_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        err = check_same_vc(interaction)
        if err:
            return await safe_reply(interaction, err)
        q = music_queues.get(self.guild.id, [])
        if len(q) < 2:
            return await safe_reply(interaction, "❌ ต้องมีเพลงในคิวอย่างน้อย 2 เพลงถึงจะสลับได้ค่ะ")
        await safe_defer(interaction, ephemeral=True)
        random.shuffle(q)
        await save_music_state(self.guild.id)
        await interaction.followup.send(f"🔀 สลับคิวเพลงทั้ง {len(q)} เพลงเรียบร้อยค่ะ!", ephemeral=True)
        await update_music_menu_embed(interaction.message, self.guild)

    @discord.ui.button(label="ดูคิวทั้งหมด", style=discord.ButtonStyle.primary, emoji="📋", row=1)
    async def queue_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        gid = self.guild.id
        cur = current_songs.get(gid)
        q = music_queues.get(gid, [])
        lines = []
        if cur:
            lines.append(f"**▶️ กำลังเล่น:** [{cur['title']}]({cur['webpage_url']}) *(ขอโดย {cur['requester']})*\n")
        if q:
            lines.append("**📋 คิวถัดไป:**")
            for idx, s in enumerate(q[:15], start=1):
                lines.append(f"`{idx}.` {s['title'][:55]} *({s.get('requester', '?')})*")
            if len(q) > 15:
                lines.append(f"_...และอีก {len(q) - 15} เพลง_")
        if not lines:
            lines = ["📭 คิวเพลงยังว่างเปล่าค่ะ"]
        embed = make_embed(title="📋 รายการคิวเพลงทั้งหมด", description="\n".join(lines), color=THEME_SKY)
        await safe_reply(interaction, embed=embed, ephemeral=True)

    @discord.ui.button(label="หยุด & ล้างคิว", style=discord.ButtonStyle.danger, emoji="⏹️", row=1)
    async def stop_music_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        err = check_same_vc(interaction)
        if err:
            return await safe_reply(interaction, err)
        await safe_defer(interaction, ephemeral=True)
        gid = self.guild.id
        vc = interaction.guild.voice_client
        music_queues[gid] = []
        current_songs.pop(gid, None)
        loop_status[gid] = False
        await save_music_state(gid)
        if vc and vc.is_connected():
            await vc.disconnect()
        await interaction.followup.send("⏹️ หยุดเล่นและล้างคิวเพลงทั้งหมดเรียบร้อยค๊าา!", ephemeral=True)
        await update_music_menu_embed(interaction.message, self.guild)

    @discord.ui.button(label="ย้อนกลับหน้าแรก", style=discord.ButtonStyle.secondary, emoji="⬅️", row=2)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await safe_defer(interaction)
        await interaction.message.edit(embed=generate_main_menu_embed(self.guild), view=BotControlMenuView(self.guild))


# ==========================================
# 🔊 UPGRADED SOUNDBOARD SYSTEM
# ==========================================
class SoundboardView(discord.ui.View):
    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=UI_TIMEOUT)
        self.guild = guild
        self.sounds = {
            "⚡ ประมวลผล": "https://main-tan-yrmnml8s.edgeone.dev/u_39xav15uou-lightning-237994.mp3",
            "😱 อ้าาา": "https://various-salmon-mhnmnlfm.edgeone.dev/50986408-aa-with-reverb-meme-381632.mp3",
            "🌩️ ฟ้าร้อง": "https://unhappy-amethyst-otjoq89l.edgeone.dev/u_39xav15uou-lightning-237994.mp3",
        }
        for idx, (name, url) in enumerate(self.sounds.items()):
            btn = discord.ui.Button(label=name, style=discord.ButtonStyle.primary, row=0)
            btn.callback = self._make_callback(name, url)
            self.add_item(btn)

    def _make_callback(self, name: str, url: str):
        async def _cb(interaction: discord.Interaction):
            err = check_same_vc(interaction)
            if err:
                return await safe_reply(interaction, err)
            await safe_defer(interaction, ephemeral=True)
            vc = self.guild.voice_client
            if not vc:
                try:
                    vc = await interaction.user.voice.channel.connect()
                except Exception as e:
                    return await interaction.followup.send(f"❌ เข้าห้องเสียงไม่ได้ค่ะ: `{type(e).__name__}`", ephemeral=True)
            if vc.is_playing() or vc.is_paused():
                return await interaction.followup.send(
                    "🎵 ตอนนี้กำลังเล่นเพลงหรือเสียงอื่นอยู่ค่ะ รอจบก่อนหรือกดหยุดเพลงก่อนน้าา", ephemeral=True
                )
            try:
                source = discord.FFmpegPCMAudio(url, **FFMPEG_OPTIONS)
                vc.play(source)
                await interaction.followup.send(f"🔊 ปล่อยเสียง **{name}** แล้วค๊าา!", ephemeral=True)
            except Exception as e:
                logger.warning(f"soundboard play failed: {type(e).__name__}: {e}")
                await interaction.followup.send("❌ ปล่อยเสียงไม่สำเร็จค่ะ (เช็ค ffmpeg หรือลิงก์เสียง)", ephemeral=True)

        return _cb

    @discord.ui.button(label="ย้อนกลับหน้าแรก", style=discord.ButtonStyle.secondary, emoji="⬅️", row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await safe_defer(interaction)
        await interaction.message.edit(embed=generate_main_menu_embed(self.guild), view=BotControlMenuView(self.guild))


# ==========================================
# 🧹 CLEAR CHANNEL & MODERATION TOOLS (TIMEOUT / SLOWMODE / LOCK)
# ==========================================
class CustomClearModal(discord.ui.Modal, title="🧹 ระบุจำนวนข้อความที่ต้องการลบ"):
    def __init__(self):
        super().__init__()
        self.amount_input = discord.ui.TextInput(
            label="จำนวนข้อความที่จะลบ (1 - 100)",
            placeholder="เช่น 35",
            required=True,
            max_length=3,
        )
        self.add_item(self.amount_input)

    async def on_submit(self, interaction: discord.Interaction):
        if not interaction.user.guild_permissions.manage_messages:
            return await safe_reply(interaction, "❌ คุณพี่ไม่มีสิทธิ์ Manage Messages น้าา")
        try:
            amt = int(self.amount_input.value.strip())
        except ValueError:
            return await safe_reply(interaction, "❌ กรุณากรอกเฉพาะตัวเลขจำนวนเต็มเท่านั้นค๊าา")
        if amt < 1 or amt > 100:
            return await safe_reply(interaction, "❌ กรุณาระบุตัวเลขระหว่าง 1 ถึง 100 ค๊าา")
        await safe_defer(interaction, ephemeral=True)
        try:
            deleted = await interaction.channel.purge(limit=amt)
            await interaction.followup.send(f"🧹 ลบข้อความไปแล้ว **{len(deleted)}** ข้อความค๊าา! ✨", ephemeral=True)
        except discord.Forbidden:
            await interaction.followup.send("❌ น้อน Doro ไม่มีสิทธิ์ลบข้อความในห้องนี้ค่ะ", ephemeral=True)


class SlowmodeModal(discord.ui.Modal, title="🐢 ตั้งค่า Slowmode ห้องแชท"):
    def __init__(self):
        super().__init__()
        self.sec_input = discord.ui.TextInput(
            label="จำนวนวินาที (0 = ปิด, สูงสุด 21600)",
            placeholder="เช่น 5 หรือ 0 เพื่อปิด",
            required=True,
            max_length=6,
        )
        self.add_item(self.sec_input)

    async def on_submit(self, interaction: discord.Interaction):
        if not interaction.user.guild_permissions.manage_channels:
            return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Manage Channels ถึงจะตั้ง Slowmode ได้ค่ะ")
        try:
            sec = int(self.sec_input.value.strip())
            if sec < 0 or sec > 21600:
                raise ValueError
        except ValueError:
            return await safe_reply(interaction, "❌ กรุณาใส่ตัวเลข 0 - 21600 วินาทีค่ะ")
        try:
            await interaction.channel.edit(slowmode_delay=sec, reason=f"Slowmode by {interaction.user}")
            msg = f"🐢 ตั้ง Slowmode ห้องนี้เป็น **{sec} วินาที** แล้วค่ะ" if sec else "🐇 ปิด Slowmode ของห้องนี้แล้วค่ะ"
            await safe_reply(interaction, msg)
        except discord.Forbidden:
            await safe_reply(interaction, "❌ น้อน Doro ไม่มีสิทธิ์แก้ไขห้องนี้ค่ะ")


class ClearChannelView(discord.ui.View):
    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=UI_TIMEOUT)
        self.guild = guild

    async def _do_purge(self, interaction: discord.Interaction, limit: int):
        if not interaction.user.guild_permissions.manage_messages:
            return await safe_reply(interaction, "❌ คุณพี่ไม่มีสิทธิ์ Manage Messages นะค๊าา")
        await safe_defer(interaction, ephemeral=True)
        try:
            deleted = await interaction.channel.purge(limit=limit)
            await interaction.followup.send(f"🧹 เคลียร์ข้อความให้แล้ว **{len(deleted)}** ข้อความค๊าา! ✨", ephemeral=True)
        except discord.Forbidden:
            await interaction.followup.send("❌ น้อน Doro ไม่มีสิทธิ์ลบข้อความในห้องนี้ค่ะ", ephemeral=True)

    @discord.ui.button(label="ลบ 5 แชท", style=discord.ButtonStyle.secondary, emoji="🧹", row=0)
    async def clear_5(self, interaction: discord.Interaction, btn):
        await self._do_purge(interaction, 5)

    @discord.ui.button(label="ลบ 10 แชท", style=discord.ButtonStyle.secondary, emoji="🧹", row=0)
    async def clear_10(self, interaction: discord.Interaction, btn):
        await self._do_purge(interaction, 10)

    @discord.ui.button(label="ลบ 50 แชท", style=discord.ButtonStyle.secondary, emoji="🔥", row=0)
    async def clear_50(self, interaction: discord.Interaction, btn):
        await self._do_purge(interaction, 50)

    @discord.ui.button(label="กำหนดจำนวนเอง", style=discord.ButtonStyle.primary, emoji="✍️", row=0)
    async def clear_custom(self, interaction: discord.Interaction, btn):
        if not interaction.user.guild_permissions.manage_messages:
            return await safe_reply(interaction, "❌ คุณพี่ไม่มีสิทธิ์ Manage Messages นะค๊าา")
        await interaction.response.send_modal(CustomClearModal())

    @discord.ui.button(label="Slowmode", style=discord.ButtonStyle.secondary, emoji="🐢", row=1)
    async def slowmode_btn(self, interaction: discord.Interaction, btn):
        if not interaction.user.guild_permissions.manage_channels:
            return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Manage Channels ค่ะ")
        await interaction.response.send_modal(SlowmodeModal())

    @discord.ui.button(label="ล็อก/ปลดล็อกห้อง", style=discord.ButtonStyle.secondary, emoji="🔒", row=1)
    async def lock_toggle_btn(self, interaction: discord.Interaction, btn):
        if not interaction.user.guild_permissions.manage_channels:
            return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Manage Channels ค่ะ")
        await safe_defer(interaction, ephemeral=True)
        ch = interaction.channel
        overwrite = ch.overwrites_for(self.guild.default_role)
        currently_locked = overwrite.send_messages is False
        overwrite.send_messages = None if currently_locked else False
        try:
            await ch.set_permissions(self.guild.default_role, overwrite=overwrite, reason=f"Lock toggle by {interaction.user}")
            if currently_locked:
                await interaction.followup.send(f"🔓 ปลดล็อกห้อง {ch.mention} เรียบร้อยค่ะ", ephemeral=True)
            else:
                await interaction.followup.send(f"🔒 ล็อกห้อง {ch.mention} แล้วค่ะ (สมาชิกทั่วไปส่งข้อความไม่ได้)", ephemeral=True)
        except discord.Forbidden:
            await interaction.followup.send("❌ น้อน Doro ไม่มีสิทธิ์จัดการ Permission ห้องนี้ค่ะ", ephemeral=True)

    @discord.ui.button(label="รีเซ็ตห้อง (Nuke)", style=discord.ButtonStyle.danger, emoji="💥", row=1)
    async def nuke_channel_btn(self, interaction: discord.Interaction, btn):
        if not interaction.user.guild_permissions.manage_channels:
            return await safe_reply(interaction, "❌ คุณพี่ต้องมีสิทธิ์ Manage Channels ถึงจะสั่งรีเซ็ตห้องได้ค่ะ")
        await safe_defer(interaction)
        current_channel = interaction.channel
        try:
            new_channel = await current_channel.clone(reason=f"Doro Nuke by {interaction.user}")
            await new_channel.edit(position=current_channel.position)
            await current_channel.delete(reason=f"Doro Nuke by {interaction.user}")
        except discord.Forbidden:
            return await interaction.followup.send("❌ น้อน Doro ไม่มีสิทธิ์โคลน/ลบห้องนี้ค่ะ", ephemeral=True)

        embed_nuke = make_embed(
            title="💥 ห้องแชทถูกรีเซ็ตเรียบร้อยแล้วค๊าา!",
            description=f"🧹 กวาดประวัติแชทเดิมออกหมดจด 100% แล้วค่ะ\nผู้สั่งการ: {interaction.user.mention}",
            color=THEME_CORAL,
            image="https://media.giphy.com/media/v1.Y2lkPTc5MGI3NjExM2I4N2I5M2M5MmE0MDRmYjllNWE2ZGNmMDFlNTAwYjRjYmU0Zjg2ZiZlcD12MV9pbnRlcm5hbF9naWZfYnlfaWQmY3Q9Zw/hog2UAsK791U1mZ5r9/giphy.gif",
        )
        await new_channel.send(embed=embed_nuke, delete_after=8)
        await send_modlog(
            self.guild,
            make_embed(
                title="💥 Mod-Log: รีเซ็ตห้องแชท (Nuke)",
                description=f"ห้องใหม่: {new_channel.mention}\nโดย: {interaction.user.mention}",
                color=THEME_CORAL,
            ),
        )

    @discord.ui.button(label="ย้อนกลับหน้าแรก", style=discord.ButtonStyle.secondary, emoji="⬅️", row=2)
    async def back(self, interaction: discord.Interaction, btn):
        await safe_defer(interaction)
        await interaction.message.edit(embed=generate_main_menu_embed(self.guild), view=BotControlMenuView(self.guild))


# ==========================================
# 🛡️ SAFE SELF-ROLES & WORKING ROLE REQUESTS
# ==========================================
class RoleSelect(discord.ui.Select):
    def __init__(self, guild: discord.Guild):
        safe_roles = [r for r in reversed(guild.roles) if is_safe_self_role(guild, r)]
        options = [discord.SelectOption(label=r.name[:90], value=str(r.id)) for r in safe_roles[:25]]
        if not options:
            options = [discord.SelectOption(label="ไม่มียศที่รับเองได้ (เช็คลำดับยศบอท Doro)", value="none")]
        super().__init__(placeholder="🎨 เลือกรับ/ถอนยศของคุณที่นี่ (กดซ้ำเพื่อถอน)...", options=options, row=0)

    async def callback(self, interaction: discord.Interaction):
        await safe_defer(interaction, ephemeral=True)
        if self.values[0] == "none":
            return await interaction.followup.send("❌ ยังไม่มียศที่ปลอดภัยสำหรับรับเองค่ะ", ephemeral=True)
        role = interaction.guild.get_role(int(self.values[0]))
        if not role or not is_safe_self_role(interaction.guild, role):
            return await interaction.followup.send("🛡️ ยศนี้ไม่สามารถกดรับเองได้ค่ะ", ephemeral=True)
        try:
            if role in interaction.user.roles:
                await interaction.user.remove_roles(role, reason="Doro Self-Role")
                await interaction.followup.send(f"🗑️ ถอนยศ **{role.name}** ออกให้แล้วค๊าา!", ephemeral=True)
            else:
                await interaction.user.add_roles(role, reason="Doro Self-Role")
                await interaction.followup.send(f"✅ มอบยศ **{role.name}** ให้เรียบร้อยค๊าา!", ephemeral=True)
        except discord.Forbidden:
            await interaction.followup.send(
                "❌ น้อน Doro ไม่มีสิทธิ์จัดการยศนี้ รบกวนแอดมินลากยศบอทให้สูงกว่ายศนี้น้าา", ephemeral=True
            )
        except Exception as e:
            logger.warning(f"RoleSelect failed: {type(e).__name__}: {e}")
            await interaction.followup.send("❌ จัดการยศไม่สำเร็จค่ะ ลองใหม่อีกครั้งน้าา", ephemeral=True)


class TextInputModal(discord.ui.Modal, title="📝 ส่งคำขอยศพิเศษถึงแอดมิน"):
    def __init__(self):
        super().__init__()
        self.role_name = discord.ui.TextInput(
            label="ชื่อยศพิเศษที่อยากขอ",
            placeholder="เช่น VIP, สายฟาร์ม, คนนอนดึก",
            max_length=80,
            required=True,
        )
        self.reason = discord.ui.TextInput(
            label="เหตุผลอ้อนๆ ถึงแอดมิน",
            style=discord.TextStyle.paragraph,
            placeholder="บอกเหตุผลที่อยากได้ยศนี้เลยค๊าา~",
            max_length=500,
            required=True,
        )
        self.add_item(self.role_name)
        self.add_item(self.reason)

    async def on_submit(self, interaction: discord.Interaction):
        await safe_defer(interaction, ephemeral=True)
        req_embed = make_embed(
            title="📨 มีคำขอยศพิเศษใหม่เข้ามาค่ะ!",
            description=(
                f"👤 **ผู้ขอ:** {interaction.user.mention} (`{interaction.user}`)\n"
                f"🎭 **ยศที่ขอ:** `{self.role_name.value.strip()}`\n"
                f"💬 **เหตุผล:** {self.reason.value.strip()}"
            ),
            color=THEME_GOLD,
            thumbnail=interaction.user.display_avatar.url,
            footer=f"User ID: {interaction.user.id}",
        )
        action_view = discord.ui.View(timeout=None)
        action_view.add_item(
            discord.ui.Button(
                label="✅ อนุมัติคำขอ",
                style=discord.ButtonStyle.success,
                custom_id=f"rolereq_approve:{interaction.user.id}",
            )
        )
        action_view.add_item(
            discord.ui.Button(
                label="❌ ปฏิเสธ",
                style=discord.ButtonStyle.danger,
                custom_id=f"rolereq_deny:{interaction.user.id}",
            )
        )

        sent = await send_modlog(interaction.guild, req_embed, view=action_view)
        if sent:
            await interaction.followup.send("📨 ส่งคำขอยศพิเศษไปยังห้องแอดมิน (Mod-Log) เรียบร้อยแล้วน้าา!", ephemeral=True)
        else:
            # ถ้าแอดมินยังไม่ได้ตั้งห้อง Mod-Log ให้ส่งแจ้งเจ้าของเซิร์ฟทาง DM แทน
            notified = False
            if interaction.guild.owner:
                try:
                    await interaction.guild.owner.send(
                        content=f"📬 คำขอยศพิเศษจากเซิร์ฟ **{interaction.guild.name}** (แนะนำให้ตั้งห้อง Mod-Log ใน `/menu` ค่ะ):",
                        embed=req_embed,
                    )
                    notified = True
                except Exception:
                    pass
            if notified:
                await interaction.followup.send("📨 ส่งคำขอไปให้เจ้าของเซิร์ฟเวอร์แล้วค๊าา!", ephemeral=True)
            else:
                await interaction.followup.send(
                    "⚠️ เซิร์ฟนี้ยังไม่ได้ตั้งห้อง **Mod-Log** สำหรับรับคำขอ กรุณาแจ้งแอดมินตั้งค่าใน `/menu` > ตั้งค่าต้อนรับ & Mod-Log นะคะ",
                    ephemeral=True,
                )


class RequestRoleView(discord.ui.View):
    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=UI_TIMEOUT)
        self.guild = guild
        self.add_item(RoleSelect(guild))

    @discord.ui.button(label="ส่งคำขอยศพิเศษ", style=discord.ButtonStyle.primary, emoji="📝", row=1)
    async def req_btn(self, interaction: discord.Interaction, btn):
        await interaction.response.send_modal(TextInputModal())

    @discord.ui.button(label="ล้างยศทั่วไปของฉัน", style=discord.ButtonStyle.danger, emoji="🧹", row=1)
    async def rem_btn(self, interaction: discord.Interaction, btn):
        await safe_defer(interaction, ephemeral=True)
        removable = [r for r in interaction.user.roles if is_safe_self_role(self.guild, r)]
        if not removable:
            return await interaction.followup.send("ตอนนี้คุณไม่มียศทั่วไปให้ล้างออกค่ะ", ephemeral=True)
        try:
            await interaction.user.remove_roles(*removable, reason="Doro Clear Self Roles")
            await interaction.followup.send(f"🧹 ล้างยศทั่วไปออกให้ {len(removable)} ยศเรียบร้อยจ้าา!", ephemeral=True)
        except discord.Forbidden:
            await interaction.followup.send("❌ น้อนไม่มีสิทธิ์ถอนบางยศออกค่ะ", ephemeral=True)

    @discord.ui.button(label="ย้อนกลับหน้าแรก", style=discord.ButtonStyle.secondary, emoji="⬅️", row=2)
    async def back(self, interaction: discord.Interaction, btn):
        await safe_defer(interaction)
        await interaction.message.edit(embed=generate_main_menu_embed(self.guild), view=BotControlMenuView(self.guild))


# ==========================================
# 👋 WELCOME, AUTO-ROLE & MOD-LOG CONFIG (SECURE!)
# ==========================================
class WelcomeConfigView(discord.ui.View):
    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=UI_TIMEOUT)
        self.guild = guild

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        channel_types=[discord.ChannelType.text],
        placeholder="📢 เลือกห้องส่งข้อความต้อนรับ/บอกลา...",
        row=0,
    )
    async def channel_select(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        if not interaction.user.guild_permissions.manage_guild:
            return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Manage Server ถึงจะตั้งค่านี้ได้ค่ะ")
        await safe_defer(interaction, ephemeral=True)
        channel = select.values[0]
        await set_welcome_config_field(self.guild.id, "channel_id", channel.id)
        await interaction.followup.send(f"✅ ตั้งห้อง {channel.mention} เป็นห้องต้อนรับ/บอกลาแล้วค่ะ", ephemeral=True)

    @discord.ui.select(
        cls=discord.ui.RoleSelect,
        placeholder="🎭 เลือกยศแจกอัตโนมัติ (Auto-role)...",
        row=1,
    )
    async def role_select(self, interaction: discord.Interaction, select: discord.ui.RoleSelect):
        if not interaction.user.guild_permissions.manage_guild:
            return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Manage Server ถึงจะตั้งค่านี้ได้ค่ะ")
        role = select.values[0]
        err = explain_role_block(self.guild, role)
        if err:
            return await safe_reply(interaction, err)
        await safe_defer(interaction, ephemeral=True)
        await set_welcome_config_field(self.guild.id, "autorole_id", role.id)
        await interaction.followup.send(f"✅ ตั้งยศอัตโนมัติเป็น **{role.name}** แล้วค่ะ", ephemeral=True)

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        channel_types=[discord.ChannelType.text],
        placeholder="📝 เลือกห้อง Mod-Log & รับคำขอยศพิเศษ...",
        row=2,
    )
    async def modlog_select(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        if not interaction.user.guild_permissions.manage_guild:
            return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Manage Server ถึงจะตั้งค่านี้ได้ค่ะ")
        await safe_defer(interaction, ephemeral=True)
        channel = select.values[0]
        await set_welcome_config_field(self.guild.id, "modlog_id", channel.id)
        await interaction.followup.send(f"✅ ตั้งห้อง {channel.mention} เป็นห้อง Mod-Log & คำขอยศแล้วค่ะ", ephemeral=True)

    @discord.ui.button(label="เปิด/ปิดแจ้งเลเวลอัป", style=discord.ButtonStyle.primary, emoji="✨", row=3)
    async def toggle_levelup(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.user.guild_permissions.manage_guild:
            return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Manage Server ค่ะ")
        await safe_defer(interaction, ephemeral=True)
        cfg = await get_welcome_config(self.guild.id)
        new_val = not cfg.get("levelup_enabled", True)
        await set_welcome_config_field(self.guild.id, "levelup_enabled", new_val)
        status = "เปิด" if new_val else "ปิด"
        await interaction.followup.send(f"✨ {status}การแจ้งเตือนเลเวลอัปในแชทแล้วค่ะ", ephemeral=True)

    @discord.ui.button(label="ปิด Auto-role", style=discord.ButtonStyle.secondary, emoji="🚫", row=3)
    async def disable_autorole(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.user.guild_permissions.manage_guild:
            return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Manage Server ค่ะ")
        await safe_defer(interaction, ephemeral=True)
        await unset_welcome_config_field(self.guild.id, "autorole_id")
        await interaction.followup.send("🚫 ปิด Auto-role แล้วค่ะ", ephemeral=True)

    @discord.ui.button(label="ปิดระบบทั้งหมด", style=discord.ButtonStyle.danger, emoji="❌", row=3)
    async def disable_all(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.user.guild_permissions.manage_guild:
            return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Manage Server ค่ะ")
        await safe_defer(interaction, ephemeral=True)
        await delete_welcome_config(self.guild.id)
        await interaction.followup.send("❌ ปิดการตั้งค่าต้อนรับ/Auto-role/Mod-Log ทั้งหมดแล้วค่ะ", ephemeral=True)

    @discord.ui.button(label="ย้อนกลับหน้าแรก", style=discord.ButtonStyle.secondary, emoji="⬅️", row=4)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button):
        await safe_defer(interaction)
        await interaction.message.edit(embed=generate_main_menu_embed(self.guild), view=BotControlMenuView(self.guild))


# ==========================================
# 😴 AFK / 📌 STICKY / 💬 CUSTOM AUTO-RESPONSES
# ==========================================
class AFKReasonModal(discord.ui.Modal, title="😴 ตั้งสถานะ AFK"):
    def __init__(self):
        super().__init__()
        self.reason_input = discord.ui.TextInput(
            label="เหตุผล (ไม่บังคับ)",
            required=False,
            max_length=100,
            placeholder="เช่น ไปกินข้าว, ไปนอนก่อนน้าา",
        )
        self.add_item(self.reason_input)

    async def on_submit(self, interaction: discord.Interaction):
        reason = self.reason_input.value.strip() or "ไปทำธุระก่อนน้าา"
        await set_afk(interaction.user.id, reason)
        await safe_reply(interaction, f"💤 ตั้งสถานะ AFK ให้คุณแล้วค่ะ: _{reason}_")


class AFKConfigView(discord.ui.View):
    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=UI_TIMEOUT)
        self.guild = guild

    @discord.ui.button(label="ตั้งสถานะ AFK", style=discord.ButtonStyle.primary, emoji="😴", row=0)
    async def set_afk_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(AFKReasonModal())

    @discord.ui.button(label="ปลด AFK ของฉัน", style=discord.ButtonStyle.secondary, emoji="👋", row=0)
    async def clear_afk_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if await clear_afk(interaction.user.id) is not None:
            await safe_reply(interaction, "👋 ปลดสถานะ AFK ให้แล้วค่ะ ยินดีต้อนรับกลับมาน้าา~")
        else:
            await safe_reply(interaction, "ตอนนี้คุณไม่ได้ตั้ง AFK อยู่นะคะ")

    @discord.ui.button(label="กลับหน้าแรก", style=discord.ButtonStyle.secondary, emoji="⬅️", row=1)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button):
        await safe_defer(interaction)
        await interaction.message.edit(embed=generate_main_menu_embed(self.guild), view=BotControlMenuView(self.guild))


class StickyMessageModal(discord.ui.Modal, title="📌 ตั้งข้อความปักหมุด"):
    def __init__(self, channel: discord.TextChannel):
        super().__init__()
        self.channel = channel
        self.content_input = discord.ui.TextInput(
            label="ข้อความที่จะปักหมุด", style=discord.TextStyle.paragraph, max_length=1800, required=True
        )
        self.add_item(self.content_input)

    async def on_submit(self, interaction: discord.Interaction):
        await safe_defer(interaction, ephemeral=True)
        content = self.content_input.value.strip()
        old = await delete_sticky(self.channel.id)
        if old:
            try:
                old_msg = await self.channel.fetch_message(old["message_id"])
                await old_msg.delete()
            except Exception:
                pass
        try:
            sent = await self.channel.send(f"📌 **ข้อความปักหมุด:**\n{content}")
        except Exception as e:
            return await interaction.followup.send(f"❌ ส่งข้อความไม่สำเร็จ: `{type(e).__name__}`", ephemeral=True)
        await set_sticky(self.channel.id, content, sent.id)
        await interaction.followup.send(f"✅ ตั้งข้อความปักหมุดในห้อง {self.channel.mention} เรียบร้อยค่ะ", ephemeral=True)


class StickyConfigView(discord.ui.View):
    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=UI_TIMEOUT)
        self.guild = guild
        self.selected_channel = None

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        channel_types=[discord.ChannelType.text],
        placeholder="📍 เลือกห้องที่จะตั้ง/ปิด sticky...",
        row=0,
    )
    async def channel_select(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        if not interaction.user.guild_permissions.manage_messages:
            return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Manage Messages ค่ะ")
        self.selected_channel = select.values[0]
        await safe_reply(interaction, f"📍 เลือกห้อง {self.selected_channel.mention} แล้วค่ะ กดปุ่มด้านล่างต่อได้เลย")

    @discord.ui.button(label="ตั้งข้อความปักหมุด", style=discord.ButtonStyle.success, emoji="📌", row=1)
    async def set_sticky_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.user.guild_permissions.manage_messages:
            return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Manage Messages ถึงจะตั้ง sticky ได้ค่ะ")
        if not self.selected_channel:
            return await safe_reply(interaction, "❌ กรุณาเลือกห้องจากเมนูด้านบนก่อนค่ะ")
        await interaction.response.send_modal(StickyMessageModal(self.selected_channel))

    @discord.ui.button(label="ปิด Sticky ห้องที่เลือก", style=discord.ButtonStyle.danger, emoji="🚫", row=1)
    async def clear_sticky_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.user.guild_permissions.manage_messages:
            return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Manage Messages ถึงจะปิด sticky ได้ค่ะ")
        if not self.selected_channel:
            return await safe_reply(interaction, "❌ กรุณาเลือกห้องจากเมนูด้านบนก่อนค่ะ")
        await safe_defer(interaction, ephemeral=True)
        old = await delete_sticky(self.selected_channel.id)
        if old:
            try:
                old_msg = await self.selected_channel.fetch_message(old["message_id"])
                await old_msg.delete()
            except Exception:
                pass
            await interaction.followup.send(f"🚫 ปิด sticky ของห้อง {self.selected_channel.mention} แล้วค่ะ", ephemeral=True)
        else:
            await interaction.followup.send("ห้องนี้ไม่มี sticky ตั้งอยู่ค่ะ", ephemeral=True)

    @discord.ui.button(label="กลับหน้าแรก", style=discord.ButtonStyle.secondary, emoji="⬅️", row=2)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button):
        await safe_defer(interaction)
        await interaction.message.edit(embed=generate_main_menu_embed(self.guild), view=BotControlMenuView(self.guild))


class AddCustomResponseModal(discord.ui.Modal, title="➕ เพิ่มข้อความตอบกลับอัตโนมัติ"):
    def __init__(self, guild_id: int):
        super().__init__()
        self.guild_id = guild_id
        self.trigger_input = discord.ui.TextInput(
            label="คำที่ให้บอทจับ (พิมพ์เล็ก)",
            placeholder="เช่น doro กินข้าวยัง",
            max_length=200,
            required=True,
        )
        self.reply_input = discord.ui.TextInput(
            label="ข้อความที่บอทจะตอบกลับ",
            style=discord.TextStyle.paragraph,
            max_length=1500,
            required=True,
        )
        self.add_item(self.trigger_input)
        self.add_item(self.reply_input)

    async def on_submit(self, interaction: discord.Interaction):
        trigger = self.trigger_input.value.strip().lower()
        reply = self.reply_input.value.strip()
        await add_custom_response(self.guild_id, trigger, reply)
        await safe_reply(interaction, f"✅ เพิ่มข้อความตอบกลับสำหรับคำว่า `{trigger}` เรียบร้อยค่ะ")


class RemoveCustomResponseModal(discord.ui.Modal, title="🗑️ ลบข้อความตอบกลับอัตโนมัติ"):
    def __init__(self, guild_id: int):
        super().__init__()
        self.guild_id = guild_id
        self.trigger_input = discord.ui.TextInput(
            label="พิมพ์คำที่ต้องการลบให้ตรงเป๊ะ",
            placeholder="เช่น doro กินข้าวยัง",
            required=True,
        )
        self.add_item(self.trigger_input)

    async def on_submit(self, interaction: discord.Interaction):
        trigger = self.trigger_input.value.strip().lower()
        removed = await remove_custom_response(self.guild_id, trigger)
        if removed:
            await safe_reply(interaction, f"🗑️ ลบข้อความตอบกลับ `{trigger}` แล้วค่ะ")
        else:
            await safe_reply(interaction, f"❌ หาไม่เจอคำว่า `{trigger}` ในรายการที่ตั้งไว้ค่ะ")


class CustomResponseConfigView(discord.ui.View):
    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=UI_TIMEOUT)
        self.guild = guild

    @discord.ui.button(label="ดูรายการทั้งหมด", style=discord.ButtonStyle.primary, emoji="📋", row=0)
    async def view_list(self, interaction: discord.Interaction, button: discord.ui.Button):
        await safe_defer(interaction, ephemeral=True)
        dynamic = await get_custom_responses(self.guild.id)
        lines = []
        if default_custom_responses:
            lines.append("**🌸 ค่าเริ่มต้นของระบบ:**")
            lines.extend(f"🔹 `{k}`" for k in default_custom_responses)
        if dynamic:
            lines.append("\n**⚙️ ตั้งเพิ่มเองในเซิร์ฟนี้:**")
            lines.extend(f"🔸 `{k}` → {v[:60]}" for k, v in dynamic.items())
        embed = make_embed(
            title="📋 รายการข้อความตอบกลับอัตโนมัติ",
            description="\n".join(lines)[:3900] if lines else "ยังไม่มีรายการเลยค่ะ",
            color=THEME_PURPLE,
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

    @discord.ui.button(label="เพิ่มข้อความ", style=discord.ButtonStyle.success, emoji="➕", row=0)
    async def add_response(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.user.guild_permissions.manage_guild:
            return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Manage Server ถึงจะเพิ่มได้ค่ะ")
        await interaction.response.send_modal(AddCustomResponseModal(self.guild.id))

    @discord.ui.button(label="ลบข้อความ", style=discord.ButtonStyle.danger, emoji="🗑️", row=0)
    async def remove_response(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.user.guild_permissions.manage_guild:
            return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Manage Server ถึงจะลบได้ค่ะ")
        await interaction.response.send_modal(RemoveCustomResponseModal(self.guild.id))

    @discord.ui.button(label="กลับหน้าแรก", style=discord.ButtonStyle.secondary, emoji="⬅️", row=1)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button):
        await safe_defer(interaction)
        await interaction.message.edit(embed=generate_main_menu_embed(self.guild), view=BotControlMenuView(self.guild))


# ==========================================
# 🪪 INFO CARDS / ⏰ REMINDERS / ⚠️ WARNINGS & TIMEOUT / 📊 ANALYTICS
# ==========================================
class UserInfoSelect(discord.ui.UserSelect):
    def __init__(self, guild: discord.Guild):
        super().__init__(placeholder="👤 เลือกสมาชิกที่ต้องการดูข้อมูล...", row=0)
        self.guild = guild

    async def callback(self, interaction: discord.Interaction):
        await safe_defer(interaction)
        member = self.guild.get_member(self.values[0].id)
        if not member:
            return
        prof = await get_profile(self.guild.id, member.id)
        roles = [r.mention for r in reversed(member.roles) if not r.is_default()]
        embed = make_embed(
            title=f"👤 การ์ดข้อมูลสมาชิก: {member.display_name}",
            color=member.color.value if member.color.value else THEME_SKY,
            thumbnail=member.display_avatar.url,
        )
        embed.add_field(name="🏷️ ชื่อผู้ใช้", value=f"`{member}`", inline=True)
        embed.add_field(name="🆔 User ID", value=f"`{member.id}`", inline=True)
        embed.add_field(name="🟢 สถานะ", value=str(member.status).title(), inline=True)
        embed.add_field(name="⭐ เลเวล / เหรียญ", value=f"Lv.**{prof['level']}** • 🪙 **{prof['coins']:,}**", inline=True)
        embed.add_field(name="📅 สมัคร Discord", value=discord.utils.format_dt(member.created_at, style="D"), inline=True)
        embed.add_field(
            name="📥 เข้าเซิร์ฟเมื่อ",
            value=discord.utils.format_dt(member.joined_at, style="D") if member.joined_at else "ไม่ทราบ",
            inline=True,
        )
        embed.add_field(
            name=f"🎭 ยศทั้งหมด ({len(roles)})",
            value=", ".join(roles[:15]) if roles else "ไม่มียศ",
            inline=False,
        )
        await interaction.message.edit(embed=embed, view=InfoCardView(self.guild))


class InfoCardView(discord.ui.View):
    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=UI_TIMEOUT)
        self.guild = guild
        self.add_item(UserInfoSelect(guild))

    @discord.ui.button(label="ข้อมูลเซิร์ฟเวอร์", style=discord.ButtonStyle.primary, emoji="🏠", row=1)
    async def server_info(self, interaction: discord.Interaction, button: discord.ui.Button):
        await safe_defer(interaction)
        guild = self.guild
        embed = make_embed(
            title=f"🏠 ข้อมูลเซิร์ฟเวอร์: {guild.name}",
            color=THEME_MINT,
            thumbnail=guild.icon.url if guild.icon else None,
        )
        embed.add_field(name="👑 เจ้าของเซิร์ฟ", value=str(guild.owner) if guild.owner else "ไม่ทราบ", inline=True)
        embed.add_field(name="🆔 Server ID", value=f"`{guild.id}`", inline=True)
        embed.add_field(name="📅 สร้างเมื่อ", value=discord.utils.format_dt(guild.created_at, style="D"), inline=True)
        embed.add_field(name="👥 สมาชิก", value=str(guild.member_count), inline=True)
        embed.add_field(name="🗂️ ห้องแชท/เสียง", value=str(len(guild.channels)), inline=True)
        embed.add_field(name="🎭 จำนวนยศ", value=str(len(guild.roles)), inline=True)
        embed.add_field(
            name="🚀 ระดับ Boost",
            value=f"Level {guild.premium_tier} ({guild.premium_subscription_count} boosts)",
            inline=True,
        )
        await interaction.message.edit(embed=embed, view=self)

    @discord.ui.button(label="กลับหน้าแรก", style=discord.ButtonStyle.secondary, emoji="⬅️", row=2)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button):
        await safe_defer(interaction)
        await interaction.message.edit(embed=generate_main_menu_embed(self.guild), view=BotControlMenuView(self.guild))


class ReminderModal(discord.ui.Modal, title="⏰ ตั้งการแจ้งเตือน"):
    def __init__(self, channel):
        super().__init__()
        self.channel = channel
        self.time_input = discord.ui.TextInput(
            label="เวลา (เช่น 10m, 2h, 1d3h30m)",
            placeholder="d=วัน h=ชม m=นาที s=วิ เช่น 1h30m",
            required=True,
            max_length=50,
        )
        self.message_input = discord.ui.TextInput(
            label="ข้อความที่จะแจ้งเตือน", style=discord.TextStyle.paragraph, max_length=1000, required=True
        )
        self.dm_input = discord.ui.TextInput(
            label="ส่งเป็น DM ไหม? (พิมพ์ ใช่ หรือ ไม่)",
            placeholder="ไม่ (ค่าเริ่มต้น = ส่งในห้องนี้)",
            required=False,
            max_length=10,
        )
        self.add_item(self.time_input)
        self.add_item(self.message_input)
        self.add_item(self.dm_input)

    async def on_submit(self, interaction: discord.Interaction):
        delta = parse_duration(self.time_input.value)
        if not delta:
            return await safe_reply(interaction, "❌ อ่านรูปแบบเวลาไม่ออกค่ะ ลองใหม่เช่น `10m`, `2h`, `1d3h30m` นะคะ")
        remind_at = utc_now() + delta
        want_dm = self.dm_input.value.strip().lower() in ("ใช่", "yes", "y", "dm")
        target_channel_id = None if want_dm else self.channel.id
        await create_reminder(
            user_id=interaction.user.id,
            channel_id=target_channel_id,
            guild_id=interaction.guild.id if interaction.guild else None,
            remind_at=remind_at,
            content=self.message_input.value.strip(),
        )
        where = "ทาง DM" if want_dm else f"ในห้อง {self.channel.mention}"
        await safe_reply(
            interaction,
            f"⏰ ตั้งการแจ้งเตือนแล้วค่ะ! หนูจะเตือน{where} {discord.utils.format_dt(remind_at, style='R')} น้าา",
        )


class ReminderConfigView(discord.ui.View):
    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=UI_TIMEOUT)
        self.guild = guild

    @discord.ui.button(label="ตั้งการแจ้งเตือนใหม่", style=discord.ButtonStyle.success, emoji="⏰", row=0)
    async def new_reminder(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(ReminderModal(interaction.channel))

    @discord.ui.button(label="ดูรายการแจ้งเตือนของฉัน", style=discord.ButtonStyle.primary, emoji="📋", row=0)
    async def list_reminders(self, interaction: discord.Interaction, button: discord.ui.Button):
        await safe_defer(interaction, ephemeral=True)
        reminders = await get_user_reminders(interaction.user.id)
        if not reminders:
            return await interaction.followup.send("ยังไม่มีการแจ้งเตือนที่ตั้งไว้เลยค่ะ", ephemeral=True)
        lines = []
        for r in reminders[:15]:
            ts = discord.utils.format_dt(ensure_utc(r["remind_at"]), style="R")
            lines.append(f"🔹 {ts} — {r['message'][:80]}")
        embed = make_embed(title="📋 รายการแจ้งเตือนของคุณ", description="\n".join(lines), color=THEME_GOLD)
        await interaction.followup.send(embed=embed, ephemeral=True)

    @discord.ui.button(label="กลับหน้าแรก", style=discord.ButtonStyle.secondary, emoji="⬅️", row=1)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button):
        await safe_defer(interaction)
        await interaction.message.edit(embed=generate_main_menu_embed(self.guild), view=BotControlMenuView(self.guild))


class WarningReasonModal(discord.ui.Modal, title="⚠️ เพิ่มคำเตือนสมาชิก"):
    def __init__(self, guild: discord.Guild, target: discord.Member, moderator: discord.Member):
        super().__init__()
        self.guild = guild
        self.target = target
        self.moderator = moderator
        self.reason_input = discord.ui.TextInput(
            label="เหตุผลของคำเตือน", style=discord.TextStyle.paragraph, max_length=500, required=True
        )
        self.add_item(self.reason_input)

    async def on_submit(self, interaction: discord.Interaction):
        reason = self.reason_input.value.strip()
        await add_warning(self.guild.id, self.target.id, reason, self.moderator.id)
        await safe_reply(interaction, f"⚠️ เพิ่มคำเตือนให้ **{self.target.display_name}** เรียบร้อยค่ะ")
        await send_modlog(
            self.guild,
            make_embed(
                title="⚠️ Mod-Log: เพิ่มคำเตือนสมาชิก",
                description=f"👤 **เป้าหมาย:** {self.target.mention}\n🛡️ **โดย:** {self.moderator.mention}\n📝 **เหตุผล:** {reason}",
                color=THEME_GOLD,
            ),
        )


class TimeoutMemberModal(discord.ui.Modal, title="🔇 Timeout สมาชิกชั่วคราว"):
    def __init__(self, guild: discord.Guild, target: discord.Member):
        super().__init__()
        self.guild = guild
        self.target = target
        self.duration_input = discord.ui.TextInput(
            label="ระยะเวลา (เช่น 10m, 1h, 1d)",
            placeholder="สูงสุด 28 วัน (เช่น 10m)",
            required=True,
            max_length=30,
        )
        self.reason_input = discord.ui.TextInput(
            label="เหตุผล",
            placeholder="ระบุเหตุผลที่ Timeout",
            required=False,
            max_length=300,
        )
        self.add_item(self.duration_input)
        self.add_item(self.reason_input)

    async def on_submit(self, interaction: discord.Interaction):
        if not interaction.user.guild_permissions.moderate_members:
            return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Timeout Members ค่ะ")
        delta = parse_duration(self.duration_input.value)
        if not delta or delta > timedelta(days=28):
            return await safe_reply(interaction, "❌ ระยะเวลาไม่ถูกต้อง (ต้องอยู่ระหว่าง 1 วินาที - 28 วัน)")
        reason = self.reason_input.value.strip() or f"Timeout by {interaction.user}"
        try:
            await self.target.timeout(delta, reason=reason)
            await safe_reply(
                interaction,
                f"🔇 สั่ง Timeout **{self.target.display_name}** เป็นเวลา **{self.duration_input.value.strip()}** เรียบร้อยค่ะ",
            )
            await send_modlog(
                self.guild,
                make_embed(
                    title="🔇 Mod-Log: Timeout สมาชิก",
                    description=f"👤 **เป้าหมาย:** {self.target.mention}\n⏱️ **ระยะเวลา:** `{self.duration_input.value.strip()}`\n🛡️ **โดย:** {interaction.user.mention}\n📝 **เหตุผล:** {reason}",
                    color=THEME_CORAL,
                ),
            )
        except discord.Forbidden:
            await safe_reply(interaction, "❌ น้อนไม่มีสิทธิ์ Timeout สมาชิกคนนี้ (ยศเขาอาจสูงกว่าบอทค่ะ)")


class DeleteWarningSelect(discord.ui.Select):
    def __init__(self, warnings: list):
        options = [
            discord.SelectOption(
                label=(w["reason"][:90] or "(ไม่มีรายละเอียด)"),
                description=f"ID: {str(w['_id'])[-6:]}",
                value=str(w["_id"]),
            )
            for w in warnings[:25]
        ]
        super().__init__(placeholder="🗑️ เลือกคำเตือนที่ต้องการลบ...", options=options)

    async def callback(self, interaction: discord.Interaction):
        if not (interaction.user.guild_permissions.kick_members or interaction.user.guild_permissions.manage_messages):
            return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ถึงจะลบคำเตือนได้ค่ะ")
        removed = await delete_warning(ObjectId(self.values[0]))
        if removed:
            await safe_reply(interaction, "🗑️ ลบคำเตือนนั้นแล้วค่ะ")
        else:
            await safe_reply(interaction, "❌ ลบไม่สำเร็จ อาจถูกลบไปแล้วค่ะ")


class WarningTargetSelect(discord.ui.UserSelect):
    def __init__(self, guild: discord.Guild):
        super().__init__(placeholder="👤 เลือกสมาชิกที่ต้องการจัดการคำเตือน/Timeout...", row=0)
        self.guild = guild

    async def callback(self, interaction: discord.Interaction):
        member = self.guild.get_member(self.values[0].id)
        if not member:
            return await safe_reply(interaction, "❌ หาสมาชิกคนนี้ในเซิร์ฟไม่เจอค่ะ")
        self.view.selected_member = member
        await safe_reply(interaction, f"👤 เลือก **{member.display_name}** แล้วค่ะ กดปุ่มด้านล่างต่อได้เลย")


class WarningConfigView(discord.ui.View):
    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=UI_TIMEOUT)
        self.guild = guild
        self.selected_member: discord.Member | None = None
        self.add_item(WarningTargetSelect(guild))

    @discord.ui.button(label="เพิ่มคำเตือน", style=discord.ButtonStyle.danger, emoji="⚠️", row=1)
    async def add_warn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not (interaction.user.guild_permissions.kick_members or interaction.user.guild_permissions.manage_messages):
            return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Kick Members หรือ Manage Messages ค่ะ")
        if not self.selected_member:
            return await safe_reply(interaction, "❌ กรุณาเลือกสมาชิกจากเมนูด้านบนก่อนค่ะ")
        await interaction.response.send_modal(WarningReasonModal(self.guild, self.selected_member, interaction.user))

    @discord.ui.button(label="ดูคำเตือน", style=discord.ButtonStyle.primary, emoji="📋", row=1)
    async def view_warns(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self.selected_member:
            return await safe_reply(interaction, "❌ กรุณาเลือกสมาชิกจากเมนูด้านบนก่อนค่ะ")
        await safe_defer(interaction, ephemeral=True)
        warnings = await get_warnings(self.guild.id, self.selected_member.id)
        if not warnings:
            return await interaction.followup.send(
                f"🎉 **{self.selected_member.display_name}** ยังไม่เคยโดนเตือนเลยค่ะ", ephemeral=True
            )
        lines = []
        for w in warnings[:15]:
            mod = self.guild.get_member(w["moderator_id"])
            mod_name = mod.display_name if mod else str(w["moderator_id"])
            ts = discord.utils.format_dt(ensure_utc(w["timestamp"]), style="D")
            lines.append(f"🔸 `{str(w['_id'])[-6:]}` — {w['reason'][:80]} _(โดย {mod_name}, {ts})_")
        embed = make_embed(
            title=f"⚠️ ประวัติคำเตือนของ {self.selected_member.display_name} ({len(warnings)} ครั้ง)",
            description="\n".join(lines),
            color=THEME_CORAL,
        )
        del_view = discord.ui.View(timeout=120)
        del_view.add_item(DeleteWarningSelect(warnings))
        await interaction.followup.send(embed=embed, view=del_view, ephemeral=True)

    @discord.ui.button(label="Timeout สมาชิก", style=discord.ButtonStyle.secondary, emoji="🔇", row=1)
    async def timeout_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.user.guild_permissions.moderate_members:
            return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Timeout Members ค่ะ")
        if not self.selected_member:
            return await safe_reply(interaction, "❌ กรุณาเลือกสมาชิกจากเมนูด้านบนก่อนค่ะ")
        if self.selected_member.id == interaction.user.id or self.selected_member.id == self.guild.owner_id:
            return await safe_reply(interaction, "❌ ไม่สามารถสั่ง Timeout เป้าหมายนี้ได้ค่ะ")
        await interaction.response.send_modal(TimeoutMemberModal(self.guild, self.selected_member))

    @discord.ui.button(label="กลับหน้าแรก", style=discord.ButtonStyle.secondary, emoji="⬅️", row=2)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button):
        await safe_defer(interaction)
        await interaction.message.edit(embed=generate_main_menu_embed(self.guild), view=BotControlMenuView(self.guild))


class BulkAssignRoleSelect(discord.ui.Select):
    def __init__(self, guild: discord.Guild):
        self.guild = guild
        roles = [r for r in reversed(guild.roles) if is_safe_self_role(guild, r)]
        options = [discord.SelectOption(label=r.name[:90], value=str(r.id)) for r in roles[:25]]
        super().__init__(
            placeholder="🎁 เลือกยศที่จะแจกให้คนไร้ยศทั้งหมด...",
            options=options or [discord.SelectOption(label="ไม่มียศให้เลือก (เช็คลำดับยศบอท)", value="none")],
        )

    async def callback(self, interaction: discord.Interaction):
        if not interaction.user.guild_permissions.manage_roles:
            return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Manage Roles ค่ะ")
        await safe_defer(interaction, ephemeral=True)
        if self.values[0] == "none":
            return await interaction.followup.send("❌ ไม่มียศที่บอทสามารถแจกได้ค่ะ", ephemeral=True)
        role = interaction.guild.get_role(int(self.values[0]))
        if not role or not can_manage_role(interaction.user, role):
            return await interaction.followup.send("❌ ไม่สามารถแจกยศนี้ได้ (เช็คลำดับยศด้วยค่ะ)", ephemeral=True)
        no_role_members = [m for m in interaction.guild.members if not m.bot and len(m.roles) == 1]
        if not no_role_members:
            return await interaction.followup.send("🎉 ไม่มีใครไร้ยศแล้วค่ะตอนนี้!", ephemeral=True)
        success, failed = 0, 0
        for m in no_role_members:
            try:
                await m.add_roles(role, reason=f"Bulk assign by {interaction.user}")
                success += 1
            except Exception as e:
                failed += 1
                logger.warning(f"bulk role assign failed for {m}: {type(e).__name__}: {e}")
            await asyncio.sleep(0.5)
        msg = f"✅ แจกยศ **{role.name}** ให้สมาชิก **{success}** คนเรียบร้อยค๊าา!"
        if failed:
            msg += f"\n⚠️ แจกไม่สำเร็จ **{failed}** คน"
        await interaction.followup.send(msg, ephemeral=True)


class MemberAnalyticsView(discord.ui.View):
    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=UI_TIMEOUT)
        self.guild = guild

    @discord.ui.button(label="สถิติภาพรวมเซิร์ฟ", style=discord.ButtonStyle.success, emoji="📊", row=0)
    async def server_stats(self, interaction: discord.Interaction, btn):
        await safe_defer(interaction)
        all_members = self.guild.member_count
        bots = len([m for m in self.guild.members if m.bot])
        humans = all_members - bots
        online_humans = len([m for m in self.guild.members if not m.bot and m.status != discord.Status.offline])
        in_vc = len([m for m in self.guild.members if m.voice])

        embed = make_embed(title=f"📈 สถิติประชากรของ {self.guild.name}", color=THEME_MINT)
        embed.add_field(name="👥 ประชากรทั้งหมด", value=f"**{all_members}** คน (มนุษย์ {humans} | บอท {bots})", inline=False)
        embed.add_field(name="🟢 ออนไลน์ (มนุษย์)", value=f"**{online_humans}** คน", inline=True)
        embed.add_field(name="🔊 อยู่ในห้องเสียง", value=f"**{in_vc}** คน", inline=True)
        await interaction.message.edit(embed=embed, view=self)

    @discord.ui.button(label="ทีมงานออนไลน์", style=discord.ButtonStyle.secondary, emoji="🛡️", row=0)
    async def staff_list(self, interaction: discord.Interaction, btn):
        await safe_defer(interaction)
        staff = [
            m.mention
            for m in self.guild.members
            if not m.bot and m.guild_permissions.kick_members and m.status != discord.Status.offline
        ]
        embed = make_embed(
            title="🛡️ ทีมงานที่พร้อมสแตนด์บาย",
            description="\n".join(staff) if staff else "ตอนนี้แอดมินออฟไลน์กันหมดเลยค่ะ",
            color=THEME_GOLD,
        )
        await interaction.message.edit(embed=embed, view=self)

    @discord.ui.button(label="ค้นหาคนไร้ยศ", style=discord.ButtonStyle.primary, emoji="👤", row=0)
    async def unassigned_members(self, interaction: discord.Interaction, btn):
        await safe_defer(interaction)
        no_role = [m.mention for m in self.guild.members if not m.bot and len(m.roles) == 1]
        desc = (
            ", ".join(no_role[:30]) + (f" ...และอีก {len(no_role) - 30} คน" if len(no_role) > 30 else "")
            if no_role
            else "🎉 ยอดเยี่ยมมากค่ะ! ทุกคนในเซิร์ฟมียศติดตัวกันหมดแล้ว"
        )
        embed = make_embed(
            title="👤 สมาชิกที่ยังไม่มียศ",
            description=desc,
            color=THEME_GOLD,
            footer=f"พบทั้งหมด {len(no_role)} คน",
        )
        await interaction.message.edit(embed=embed, view=self)

    @discord.ui.button(label="แจกยศให้คนไร้ยศ", style=discord.ButtonStyle.success, emoji="🎁", row=0)
    async def bulk_assign_role(self, interaction: discord.Interaction, btn):
        if not interaction.user.guild_permissions.manage_roles:
            return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Manage Roles ถึงจะแจกยศแบบนี้ได้ค่ะ")
        no_role = [m for m in self.guild.members if not m.bot and len(m.roles) == 1]
        if not no_role:
            return await safe_reply(interaction, "🎉 ไม่มีใครไร้ยศแล้วค่ะตอนนี้!")
        view = discord.ui.View(timeout=120)
        view.add_item(BulkAssignRoleSelect(self.guild))
        await safe_reply(
            interaction,
            f"พบสมาชิกไร้ยศ **{len(no_role)}** คน เลือกยศที่จะแจกให้ทั้งหมดด้านล่างเลยค่ะ:",
            view=view,
        )

    @discord.ui.button(label="ย้อนกลับหน้าแรก", style=discord.ButtonStyle.secondary, emoji="⬅️", row=1)
    async def back(self, interaction: discord.Interaction, btn):
        await safe_defer(interaction)
        await interaction.message.edit(embed=generate_main_menu_embed(self.guild), view=BotControlMenuView(self.guild))


# ==========================================
# 🛡️ MULTI-ROLE MANAGEMENT (SECURE!)
# ==========================================
class MultiRoleSelectDropdown(discord.ui.Select):
    def __init__(self, guild: discord.Guild):
        me_top = guild.me.top_role if guild.me else None
        roles = [r for r in guild.roles if not r.is_default() and not r.managed and (me_top is None or r < me_top)]
        options = [discord.SelectOption(label=r.name[:90], value=str(r.id)) for r in roles[:25]]
        super().__init__(
            placeholder="🛡️ ขั้นตอนที่ 1: เลือกยศที่ต้องการแจก...",
            options=options or [discord.SelectOption(label="ไม่มียศที่บอทแจกได้", value="none")],
        )

    async def callback(self, interaction: discord.Interaction):
        if not interaction.user.guild_permissions.manage_roles:
            return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Manage Roles ค่ะ")
        if self.values[0] != "none":
            self.view.selected_role_id = int(self.values[0])
        await safe_defer(interaction)


class MultiMemberSelectDropdown(discord.ui.UserSelect):
    def __init__(self):
        super().__init__(placeholder="👥 ขั้นตอนที่ 2: เลือกสมาชิก (สูงสุด 25 คน)...", min_values=1, max_values=25)

    async def callback(self, interaction: discord.Interaction):
        if not interaction.user.guild_permissions.manage_roles:
            return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Manage Roles ค่ะ")
        self.view.selected_members = self.values
        await safe_defer(interaction)


class MultiRoleManagementView(discord.ui.View):
    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=180)
        self.guild = guild
        self.selected_role_id: int | None = None
        self.selected_members = []
        self.add_item(MultiRoleSelectDropdown(guild))
        self.add_item(MultiMemberSelectDropdown())

    @discord.ui.button(label="ยืนยันแจกยศหมู่", style=discord.ButtonStyle.success, emoji="✅", row=2)
    async def confirm(self, interaction: discord.Interaction, btn):
        if not interaction.user.guild_permissions.manage_roles:
            return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Manage Roles ถึงจะกดยืนยันได้ค่ะ")
        if not self.selected_role_id or not self.selected_members:
            return await safe_reply(interaction, "❌ กรุณาเลือกทั้งยศและสมาชิกก่อนกดยืนยันค่ะ")

        r = self.guild.get_role(self.selected_role_id)
        if not r or not can_manage_role(interaction.user, r):
            return await safe_reply(interaction, "🛡️ คุณหรือบอทไม่มีสิทธิ์แจกยศนี้ (เช็คลำดับยศด้วยนะคะ)")

        await safe_defer(interaction, ephemeral=True)
        success, failed = 0, 0
        for u in self.selected_members:
            m = self.guild.get_member(u.id)
            if m:
                try:
                    await m.add_roles(r, reason=f"Multi-role by {interaction.user}")
                    success += 1
                except Exception as e:
                    failed += 1
                    logger.warning(f"mass add_roles failed for {u.id}: {type(e).__name__}: {e}")
        try:
            await interaction.message.delete()
        except Exception:
            pass
        summary = f"🛡️ มอบยศ **{r.name}** สำเร็จ **{success}** คนค๊าา!"
        if failed:
            summary += f" (ล้มเหลว {failed} คน)"
        await interaction.followup.send(summary, ephemeral=True)


# ==========================================
# 🚫 SAFE VOTE KICK SYSTEM
# ==========================================
class MemberSelect(discord.ui.UserSelect):
    def __init__(self, guild: discord.Guild):
        super().__init__(placeholder="👤 เลือกเป้าหมายที่จะเปิดโหวตเตะ...")
        self.guild = guild

    async def callback(self, interaction: discord.Interaction):
        now = time.monotonic()
        last = votekick_cooldowns.get(self.guild.id, 0)
        if now - last < 60:
            rem = int(60 - (now - last))
            return await safe_reply(interaction, f"⏳ กรุณารออีก **{rem} วินาที** ก่อนเปิดโหวตเตะครั้งใหม่ค่ะ")

        target = self.values[0]
        m_obj = interaction.guild.get_member(target.id)
        if not m_obj:
            return await safe_reply(interaction, "❌ ไม่พบสมาชิกคนนี้ในเซิร์ฟค่ะ")
        if m_obj.bot or m_obj.id == self.guild.owner_id:
            return await safe_reply(interaction, "🛡️ ไม่สามารถเปิดโหวตเตะบอทหรือเจ้าของเซิร์ฟเวอร์ได้ค่ะ")
        if m_obj.guild_permissions.administrator or m_obj.guild_permissions.kick_members:
            return await safe_reply(interaction, "🛡️ ไม่สามารถเปิดโหวตเตะทีมงาน/แอดมินได้ค่ะ")

        await safe_defer(interaction)
        online_humans = len([m for m in self.guild.members if m.status != discord.Status.offline and not m.bot])
        req = max(3, online_humans // 2 + 1)
        embed = make_embed(
            title="⚖️ ตั้งค่าโหวตลงมติ",
            description=f"🎯 **เป้าหมาย:** {m_obj.mention}\n📊 **คะแนนที่ต้องใช้:** **{req}** เสียง\n\nเลือกประเภทการลงมติด้านล่าง:",
            color=THEME_CORAL,
        )
        await interaction.message.edit(embed=embed, view=VoteKickTypeView(m_obj, req, self.guild))


class MemberSelectView(discord.ui.View):
    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=UI_TIMEOUT)
        self.guild = guild
        self.add_item(MemberSelect(guild))

    @discord.ui.button(label="ย้อนกลับหน้าแรก", style=discord.ButtonStyle.secondary, emoji="⬅️", row=1)
    async def back(self, interaction: discord.Interaction, btn):
        await safe_defer(interaction)
        await interaction.message.edit(embed=generate_main_menu_embed(self.guild), view=BotControlMenuView(self.guild))


class VoteKickTypeView(discord.ui.View):
    def __init__(self, target: discord.Member, req_votes: int, guild: discord.Guild):
        super().__init__(timeout=60)
        self.target = target
        self.req = req_votes
        self.guild = guild

    @discord.ui.button(label="เตะออกจากห้องเสียง", style=discord.ButtonStyle.primary, emoji="🔊")
    async def vc_kick(self, interaction: discord.Interaction, btn):
        await safe_defer(interaction)
        votekick_cooldowns[self.guild.id] = time.monotonic()
        vp = VoteProgressView(self.target, "voice", self.req, self.guild)
        await interaction.message.edit(embed=vp.build_embed(), view=vp)

    @discord.ui.button(label="ดีดออกจากเซิร์ฟ (แอดมิน)", style=discord.ButtonStyle.danger, emoji="💥")
    async def server_kick(self, interaction: discord.Interaction, btn):
        if not interaction.user.guild_permissions.kick_members:
            return await safe_reply(interaction, "🛡️ การเปิดโหวตเตะออกจากเซิร์ฟเวอร์ต้องเริ่มโดยผู้ที่มีสิทธิ์ Kick Members ค่ะ")
        await safe_defer(interaction)
        votekick_cooldowns[self.guild.id] = time.monotonic()
        vp = VoteProgressView(self.target, "server", self.req, self.guild)
        await interaction.message.edit(embed=vp.build_embed(), view=vp)

    @discord.ui.button(label="ย้อนกลับหน้าแรก", style=discord.ButtonStyle.secondary, emoji="⬅️", row=1)
    async def back(self, interaction: discord.Interaction, btn):
        await safe_defer(interaction)
        await interaction.message.edit(embed=generate_main_menu_embed(self.guild), view=BotControlMenuView(self.guild))


class VoteProgressView(discord.ui.View):
    def __init__(self, target: discord.Member, k_type: str, req: int, guild: discord.Guild):
        super().__init__(timeout=120)
        self.target = target
        self.k_type = k_type
        self.req = req
        self.guild = guild
        self.voters: set[int] = set()

    def build_embed(self) -> discord.Embed:
        action_label = "ดีดออกจากห้องเสียง 🔊" if self.k_type == "voice" else "เตะออกจากเซิร์ฟเวอร์ 💥"
        bar = make_bar(len(self.voters), self.req, 10)
        return make_embed(
            title=f"🚨 เปิดโหวต: {action_label}",
            description=(
                f"🎯 **เป้าหมาย:** {self.target.mention}\n"
                f"📊 **ความคืบหน้า:** `{bar}` **{len(self.voters)}/{self.req}** เสียง\n\n"
                "กดปุ่มด้านล่างหากเห็นด้วย (หมดเวลาใน 2 นาที)"
            ),
            color=THEME_CORAL,
        )

    @discord.ui.button(label="เห็นด้วย! (Vote)", style=discord.ButtonStyle.success, emoji="👍")
    async def vote(self, interaction: discord.Interaction, btn):
        if interaction.user.id == self.target.id:
            return await safe_reply(interaction, "❌ เป้าหมายไม่สามารถโหวตตัวเองได้ค่ะ")
        if interaction.user.id in self.voters:
            return await safe_reply(interaction, "❌ คุณลงคะแนนโหวตไปแล้วค่ะ")

        self.voters.add(interaction.user.id)
        if len(self.voters) >= self.req:
            await safe_defer(interaction)
            try:
                await interaction.message.delete()
            except Exception:
                pass
            try:
                if self.k_type == "voice":
                    if self.target.voice:
                        await self.target.move_to(None, reason="Doro VoteKick")
                elif self.k_type == "server":
                    await self.target.kick(reason="Doro VoteKick")
                await interaction.channel.send(
                    embed=make_embed(
                        title="🔨 ประชามติสำเร็จ!",
                        description=f"ดำเนินการกับ {self.target.mention} เรียบร้อยค๊าา ({len(self.voters)}/{self.req} เสียง)",
                        color=THEME_CORAL,
                    )
                )
            except discord.Forbidden:
                await interaction.channel.send(f"❌ โหวตผ่านแล้ว แต่น้อน Doro ไม่มีสิทธิ์จัดการ {self.target.mention} ค่ะ")
            except Exception as e:
                logger.warning(f"vote-kick failed: {type(e).__name__}: {e}")
                await interaction.channel.send(f"❌ เกิดข้อผิดพลาดตอนดำเนินการกับ {self.target.mention} ค่ะ")
            self.stop()
        else:
            await interaction.response.edit_message(embed=self.build_embed(), view=self)


# ==========================================
# 📊 UPGRADED POLL SYSTEM (NO DUPLICATE MODAL, LIVE BAR, LOCKABLE)
# ==========================================
class VoteView(discord.ui.View):
    def __init__(self, question: str, choices: list[str], creator_id: int | None = None):
        super().__init__(timeout=3600)  # 1 ชั่วโมง (ป้องกัน memory leak)
        self.question = question
        # ลบตัวเลือกซ้ำและจำกัดสูงสุด 12 ตัวเลือกเพื่อไม่เกินลิมิตปุ่มของ Discord
        deduped = list(dict.fromkeys([c.strip() for c in choices if c.strip()]))[:12]
        self.choice_list = deduped
        self.user_votes: dict[int, int] = {}  # user_id -> choice_index
        self.creator_id = creator_id
        self.locked = False

        for idx, choice in enumerate(self.choice_list):
            btn = discord.ui.Button(
                label=choice[:75],
                style=discord.ButtonStyle.primary,
                row=idx // 5,
            )
            btn.callback = self._make_vote_cb(idx)
            self.add_item(btn)

        lock_row = min(4, (len(self.choice_list) - 1) // 5 + 1)
        lock_btn = discord.ui.Button(
            label="ปิดโพล",
            style=discord.ButtonStyle.danger,
            emoji="🔒",
            row=lock_row,
        )
        lock_btn.callback = self.lock_poll
        self.add_item(lock_btn)

    def _make_vote_cb(self, idx: int):
        async def _cb(interaction: discord.Interaction):
            if self.locked:
                return await safe_reply(interaction, "🔒 โพลนี้ถูกปิดการโหวตแล้วค่ะ")
            prev = self.user_votes.get(interaction.user.id)
            if prev == idx:
                return await safe_reply(interaction, f"✅ คุณโหวต **{self.choice_list[idx]}** อยู่แล้วค่ะ")
            self.user_votes[interaction.user.id] = idx
            await interaction.response.edit_message(embed=self.create_embed(), view=self)
        return _cb

    async def lock_poll(self, interaction: discord.Interaction):
        is_allowed = (
            (self.creator_id and interaction.user.id == self.creator_id)
            or interaction.user.guild_permissions.manage_messages
        )
        if not is_allowed:
            return await safe_reply(interaction, "❌ เฉพาะผู้สร้างโพลหรือแอดมินเท่านั้นที่ปิดโพลได้ค่ะ")
        self.locked = True
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(embed=self.create_embed(), view=self)
        self.stop()

    def create_embed(self) -> discord.Embed:
        counts = [0] * len(self.choice_list)
        for choice_idx in self.user_votes.values():
            if 0 <= choice_idx < len(counts):
                counts[choice_idx] += 1
        total = sum(counts)
        max_votes = max(counts) if counts else 0

        status_line = "🔒 **ปิดโหวตแล้ว — สรุปผลคะแนน**" if self.locked else "👇 กดปุ่มด้านล่างเพื่อโหวต (เปลี่ยนใจกดเลือกใหม่ได้ค่ะ)"
        lines = [status_line, ""]
        for idx, choice in enumerate(self.choice_list):
            cnt = counts[idx]
            pct = (cnt / total * 100) if total > 0 else 0
            bar = make_bar(cnt, total, 10)
            crown = " 👑" if total > 0 and cnt == max_votes else ""
            lines.append(f"**{idx + 1}. {choice}**{crown}\n`{bar}` **{pct:.1f}%** ({cnt} เสียง)")

        return make_embed(
            title=f"📊 โพล: {self.question}",
            description="\n".join(lines),
            color=THEME_MINT if self.locked else THEME_PURPLE,
            footer=f"📊 ยอดผู้โหวตทั้งหมด {total} คน • Doro Poll",
        )


class AskQuestionTextModal(discord.ui.Modal, title="✍️ ตั้งคำถามโพลแสนสนุก"):
    def __init__(self, parent_view):
        super().__init__()
        self.parent_view = parent_view
        self.question = discord.ui.TextInput(
            label="หัวข้อโพล",
            placeholder="เช่น เย็นนี้กินอะไรดีคะ?",
            max_length=200,
            required=True,
        )
        self.choices_input = discord.ui.TextInput(
            label="ตัวเลือก (คั่นด้วยเครื่องหมาย , สูงสุด 12)",
            style=discord.TextStyle.paragraph,
            placeholder="เช่น พิซซ่า, ชาบู, ข้าวมันไก่",
            max_length=600,
            required=True,
        )
        self.add_item(self.question)
        self.add_item(self.choices_input)

    async def on_submit(self, interaction: discord.Interaction):
        choices = [c.strip() for c in self.choices_input.value.split(",") if c.strip()]
        if len(choices) < 2:
            return await safe_reply(interaction, "❌ กรุณาใส่ตัวเลือกอย่างน้อย 2 ข้อ (คั่นด้วย `,`) นะคะ")
        self.parent_view.question_text = self.question.value.strip()
        self.parent_view.poll_choices = choices[:12]
        await safe_reply(
            interaction,
            f"✅ บันทึกโพล **{self.parent_view.question_text}** ({len(self.parent_view.poll_choices)} ตัวเลือก) แล้วค่ะ! กดปุ่ม **ยืนยันปล่อยโพล** ได้เลย",
        )


class AskQuestionView(discord.ui.View):
    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=UI_TIMEOUT)
        self.guild = guild
        self.question_text: str | None = None
        self.poll_choices: list[str] = []
        self.target_channel: discord.TextChannel | None = None

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        channel_types=[discord.ChannelType.text],
        placeholder="📢 เลือกห้องที่จะปล่อยโพล...",
        row=0,
    )
    async def channel_select(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        self.target_channel = select.values[0]
        await safe_reply(interaction, f"📍 เลือกห้อง {self.target_channel.mention} เรียบร้อยค๊าา")

    @discord.ui.button(label="กรอกคำถาม & ตัวเลือก", style=discord.ButtonStyle.primary, emoji="✏️", row=1)
    async def input_btn(self, interaction: discord.Interaction, btn):
        await interaction.response.send_modal(AskQuestionTextModal(self))

    @discord.ui.button(label="ยืนยันปล่อยโพล", style=discord.ButtonStyle.success, emoji="🚀", row=1)
    async def send_btn(self, interaction: discord.Interaction, btn):
        if not self.question_text or not self.poll_choices or not self.target_channel:
            return await safe_reply(interaction, "❌ กรุณาเลือกห้องและกรอกคำถามก่อนน้าา!")
        view = VoteView(self.question_text, self.poll_choices, creator_id=interaction.user.id)
        try:
            await self.target_channel.send(embed=view.create_embed(), view=view)
            await safe_reply(interaction, f"🎉 ปล่อยโพลไปยังห้อง {self.target_channel.mention} เรียบร้อยแล้วค๊าา!")
        except discord.Forbidden:
            await safe_reply(interaction, "❌ น้อน Doro ไม่มีสิทธิ์ส่งข้อความในห้องนั้นค่ะ")

    @discord.ui.button(label="ย้อนกลับหน้าแรก", style=discord.ButtonStyle.secondary, emoji="⬅️", row=2)
    async def back(self, interaction: discord.Interaction, btn):
        await safe_defer(interaction)
        await interaction.message.edit(embed=generate_main_menu_embed(self.guild), view=BotControlMenuView(self.guild))


# ==========================================
# 🎮 ROBLOX PRIVATE SERVERS (SECURE + VALIDATED!)
# ==========================================
class AddRobloxServerModal(discord.ui.Modal, title="🎮 เพิ่มลิงก์ Private Server"):
    def __init__(self, selected_emoji: str):
        super().__init__()
        self.selected_emoji = selected_emoji
        self.game_id = discord.ui.TextInput(
            label="รหัสเกม (อังกฤษพิมพ์เล็ก ไม่เว้นวรรค)", placeholder="เช่น blox_fruits", required=True, max_length=40
        )
        self.game_name = discord.ui.TextInput(
            label="ชื่อเกมที่จะแสดงบนเมนู", placeholder="เช่น Blox Fruits", required=True, max_length=60
        )
        self.game_url = discord.ui.TextInput(
            label="ลิงก์ Private Server (https://...)", placeholder="https://www.roblox.com/...", required=True, max_length=300
        )
        self.game_image = discord.ui.TextInput(
            label="ลิงก์รูปภาพปก (เว้นว่างได้)", placeholder="https://...", required=False, max_length=300
        )
        self.add_item(self.game_id)
        self.add_item(self.game_name)
        self.add_item(self.game_url)
        self.add_item(self.game_image)

    async def on_submit(self, interaction: discord.Interaction):
        if not (interaction.user.guild_permissions.manage_guild or interaction.user.guild_permissions.manage_channels):
            return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Manage Server หรือ Manage Channels ค่ะ")
        url = self.game_url.value.strip()
        if not is_valid_http_url(url) or ("roblox.com" not in url.lower() and "ro.blox.com" not in url.lower()):
            return await safe_reply(interaction, "🛡️ กรุณาใส่ลิงก์ที่ขึ้นต้นด้วย `https://` และเป็นโดเมนของ Roblox เท่านั้นค่ะ")
        img = self.game_image.value.strip() if self.game_image.value else None
        if img and not is_valid_http_url(img):
            return await safe_reply(interaction, "❌ ลิงก์รูปภาพไม่ถูกต้องค่ะ (ต้องขึ้นต้นด้วย https://)")

        g_id = self.game_id.value.strip().lower().replace(" ", "_")
        full_display_name = f"{self.selected_emoji} {self.game_name.value.strip()}"
        current_data = await load_roblox_data()
        current_data[g_id] = {"name": full_display_name, "url": url, "image": img}
        await save_roblox_data(current_data)
        await safe_reply(interaction, f"✅ บันทึกเกม **{full_display_name}** เรียบร้อยค๊าา!")


class RobloxEmojiSelect(discord.ui.Select):
    def __init__(self):
        emoji_options = [
            discord.SelectOption(label="🏴‍☠️ โจรสลัด", value="🏴‍☠️"),
            discord.SelectOption(label="⚔️ ดาบไขว้", value="⚔️"),
            discord.SelectOption(label="🔥 ไฟ/พลัง", value="🔥"),
            discord.SelectOption(label="🥊 นวมต่อสู้", value="🥊"),
            discord.SelectOption(label="⚽ ฟุตบอล", value="⚽"),
            discord.SelectOption(label="⭐ ดาววิเศษ", value="⭐"),
        ]
        super().__init__(placeholder="🎨 เลือกอิโมจิประจำเกมก่อนนะค๊าา...", options=emoji_options)

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(AddRobloxServerModal(selected_emoji=self.values[0]))


class RobloxEmojiSelectView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=60)
        self.add_item(RobloxEmojiSelect())


class RobloxServerSelect(discord.ui.Select):
    def __init__(self, roblox_data: dict):
        options = (
            [discord.SelectOption(label=data["name"][:90], value=key) for key, data in list(roblox_data.items())[:25]]
            if roblox_data
            else [discord.SelectOption(label="ยังไม่มีเกมในคลัง", value="none")]
        )
        super().__init__(placeholder="🎮 เลือกเกมที่ต้องการเข้าเล่นได้เลยค๊าา...", options=options, row=0)

    async def callback(self, interaction: discord.Interaction):
        if self.values[0] == "none":
            return await safe_reply(interaction, "ยังไม่มีเกมในคลังค่ะ")
        current_data = await load_roblox_data()
        game_data = current_data.get(self.values[0])
        if game_data:
            embed = make_embed(
                title=f"🚀 เข้าเล่นเกม {game_data['name']}",
                description="กดปุ่มด้านล่างเพื่อวาร์ปเข้า Private Server ได้เลยค๊าา! ✨",
                color=THEME_SKY,
                image=game_data.get("image"),
            )
            view = discord.ui.View(timeout=120)
            view.add_item(discord.ui.Button(label="👉 กดที่นี่เพื่อเข้าเซิร์ฟ", url=game_data["url"]))
            await safe_reply(interaction, embed=embed, view=view, ephemeral=True)


class DeleteRobloxServerModal(discord.ui.Modal, title="🗑️ ลบลิงก์เซิร์ฟเวอร์วี"):
    def __init__(self):
        super().__init__()
        self.game_id = discord.ui.TextInput(
            label="พิมพ์รหัสเกมที่ต้องการลบ (เช่น blox_fruits)", placeholder="เช่น blox_fruits", required=True
        )
        self.add_item(self.game_id)

    async def on_submit(self, interaction: discord.Interaction):
        if not (interaction.user.guild_permissions.manage_guild or interaction.user.guild_permissions.manage_channels):
            return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Manage Server หรือ Manage Channels ค่ะ")
        await safe_defer(interaction, ephemeral=True)
        g_id = self.game_id.value.strip().lower().replace(" ", "_")
        current_data = await load_roblox_data()
        if g_id in current_data:
            deleted_name = current_data[g_id]["name"]
            del current_data[g_id]
            await save_roblox_data(current_data)
            await interaction.followup.send(f"🗑️ ลบเกม **{deleted_name}** ออกจากคลังแสงเรียบร้อยค๊าา!", ephemeral=True)
        else:
            await interaction.followup.send(f"❌ ไม่พบรหัสเกม `{g_id}` ในระบบค๊าา", ephemeral=True)


class RobloxServerView(discord.ui.View):
    def __init__(self, guild: discord.Guild, roblox_data: dict):
        super().__init__(timeout=UI_TIMEOUT)
        self.guild = guild
        self.add_item(RobloxServerSelect(roblox_data))

    @discord.ui.button(label="เพิ่มเกม (แอดมิน)", style=discord.ButtonStyle.primary, emoji="➕", row=1)
    async def add_btn(self, interaction: discord.Interaction, btn):
        if not (interaction.user.guild_permissions.manage_guild or interaction.user.guild_permissions.manage_channels):
            return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Manage Server หรือ Manage Channels ถึงจะเพิ่มเกมได้ค่ะ")
        await safe_reply(interaction, "🎨 เลือกอิโมจิเพื่อเริ่มตั้งค่าเกมค๊าา:", view=RobloxEmojiSelectView())

    @discord.ui.button(label="ลบเกม (แอดมิน)", style=discord.ButtonStyle.danger, emoji="🗑️", row=1)
    async def del_btn(self, interaction: discord.Interaction, btn):
        if not (interaction.user.guild_permissions.manage_guild or interaction.user.guild_permissions.manage_channels):
            return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Manage Server หรือ Manage Channels ถึงจะลบเกมได้ค่ะ")
        await interaction.response.send_modal(DeleteRobloxServerModal())

    @discord.ui.button(label="ย้อนกลับหน้าแรก", style=discord.ButtonStyle.secondary, emoji="⬅️", row=1)
    async def back(self, interaction: discord.Interaction, btn):
        await safe_defer(interaction)
        await interaction.message.edit(embed=generate_main_menu_embed(self.guild), view=BotControlMenuView(self.guild))


# ==========================================
# 🎁 ROBLOX GAME CODES (PERSISTENT)
# ==========================================
GAME_CODE_SOURCES = {
    "blox_fruits": {"label": "🍈 Blox Fruits", "url": "https://progameguides.com/roblox/roblox-blox-fruits-codes/"},
    "grow_a_garden": {"label": "🌱 Grow a Garden", "url": "https://progameguides.com/roblox/grow-a-garden-codes/"},
    "anime_vanguards": {"label": "⚔️ Anime Vanguards", "url": "https://progameguides.com/roblox/anime-vanguards-codes/"},
    "fisch": {"label": "🎣 Fisch", "url": "https://progameguides.com/roblox/fisch-codes/"},
    "fruit_battlegrounds": {"label": "🥊 Fruit Battlegrounds", "url": "https://progameguides.com/roblox/fruits-battlegrounds-codes/"},
    "steal_a_brainrot": {"label": "🧠 Steal a Brainrot", "url": "https://progameguides.com/roblox/steal-a-brainrot-codes/"},
    "anime_expeditions": {"label": "🗺️ Anime Expeditions", "url": "https://progameguides.com/roblox/anime-expeditions-codes/"},
}

CODE_FETCH_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,th;q=0.8",
}


async def get_manual_codes(game_key: str) -> list[tuple[str, str]]:
    doc = await manual_codes_col.find_one({"_id": game_key})
    entries = doc.get("entries", []) if doc else []
    return [(e.get("code", ""), e.get("desc", "")) for e in entries if e.get("code")]


async def add_manual_code(game_key: str, code: str, desc: str):
    doc = await manual_codes_col.find_one({"_id": game_key})
    entries = doc.get("entries", []) if doc else []
    for e in entries:
        if e.get("code", "").lower() == code.lower():
            e["desc"] = desc
            await manual_codes_col.update_one({"_id": game_key}, {"$set": {"entries": entries}}, upsert=True)
            return
    entries.append({"code": code, "desc": desc})
    await manual_codes_col.update_one({"_id": game_key}, {"$set": {"entries": entries}}, upsert=True)


async def remove_manual_code(game_key: str, code: str) -> bool:
    doc = await manual_codes_col.find_one({"_id": game_key})
    entries = doc.get("entries", []) if doc else []
    new_entries = [e for e in entries if e.get("code", "").lower() != code.lower()]
    if len(new_entries) == len(entries):
        return False
    await manual_codes_col.update_one({"_id": game_key}, {"$set": {"entries": new_entries}}, upsert=True)
    return True


async def get_announce_channel(guild_id: int, game_key: str):
    doc = await code_announce_col.find_one({"_id": guild_id})
    return doc.get("channels", {}).get(game_key) if doc else None


async def set_announce_channel(guild_id: int, game_key: str, channel_id: int):
    await code_announce_col.update_one({"_id": guild_id}, {"$set": {f"channels.{game_key}": channel_id}}, upsert=True)


async def unset_announce_channel(guild_id: int, game_key: str):
    await code_announce_col.update_one({"_id": guild_id}, {"$unset": {f"channels.{game_key}": ""}}, upsert=True)


def parse_codes_from_html(html: str) -> list[tuple[str, str]]:
    soup = BeautifulSoup(html, "html.parser")
    codes: list[tuple[str, str]] = []
    active_heading = None
    for heading in soup.find_all(["h2", "h3", "h4"]):
        if "active code" in heading.get_text(strip=True).lower():
            active_heading = heading
            break
    table = active_heading.find_next("table") if active_heading else soup.find("table")
    if not table:
        return codes
    for row in table.find_all("tr"):
        cells = [c.get_text(strip=True) for c in row.find_all(["td", "th"])]
        cells = [c for c in cells if c and c.lower() != "copy"]
        if len(cells) >= 2 and cells[0].lower() not in ("code", ""):
            codes.append((cells[0], cells[1]))
        elif len(cells) == 1 and cells[0].lower() not in ("code", ""):
            codes.append((cells[0], ""))
    return codes


def build_codes_embed(game_label: str, source_url: str, codes: list[tuple[str, str]], from_manual: bool = False) -> discord.Embed:
    if not codes:
        return make_embed(
            title=f"📭 {game_label} — ยังไม่มีโค้ดตอนนี้",
            description=f"ลองเช็กอีกทีทีหลังนะคะ หรือดูที่ [แหล่งข้อมูล]({source_url})",
            color=THEME_PINK,
        )
    lines = [f"`{code}` — {desc}" if desc else f"`{code}`" for code, desc in codes[:20]]
    footer = f"ทั้งหมด {len(codes)} โค้ด • " + ("อัปเดตโดยแอดมิน" if from_manual else "จาก progameguides.com")
    return make_embed(title=f"🎁 โค้ดที่ใช้งานได้ — {game_label}", description="\n".join(lines), color=THEME_MINT, footer=footer)


async def _close_ui_message(interaction: discord.Interaction):
    try:
        await interaction.response.edit_message(content="✅ ปิดเมนูแล้วค่ะ", embed=None, view=None)
    except Exception:
        await safe_reply(interaction, "✅ ปิดเมนูแล้วค่ะ")


async def _back_to_game_codes_menu(interaction: discord.Interaction):
    embed, view = await _build_game_codes_view(interaction.guild)
    await interaction.response.edit_message(content=None, embed=embed, view=view)


def _code_copy_custom_id(code: str) -> str:
    return f"codecopy:{code}"[:100]


async def _send_code_copy_message(interaction: discord.Interaction, code: str):
    await safe_reply(
        interaction,
        f"📋 กดไอคอนคัดลอกที่มุมกล่องด้านล่างได้เลยค่ะ (มือถือกดค้างที่โค้ด):\n```\n{code}\n```",
        ephemeral=True,
    )


class GameCodeSelect(discord.ui.Select):
    def __init__(self):
        options = [discord.SelectOption(label=info["label"], value=key) for key, info in GAME_CODE_SOURCES.items()]
        super().__init__(placeholder="🎮 เลือกเกมที่ต้องการดูโค้ด...", options=options, row=0, custom_id="game_code_select")

    async def callback(self, interaction: discord.Interaction):
        await safe_defer(interaction)
        game_key = self.values[0]
        info = GAME_CODE_SOURCES[game_key]
        codes = await get_manual_codes(game_key)
        embed = build_codes_embed(info["label"], info["url"], codes, from_manual=True)
        new_view = GameCodeResultView(codes[:20])
        try:
            await interaction.message.edit(embed=embed, view=new_view)
        except Exception:
            await interaction.followup.send(embed=embed, ephemeral=True)


class CodeCopyButton(discord.ui.Button):
    def __init__(self, code: str, row: int):
        super().__init__(
            label=f"📋 {code}"[:80],
            style=discord.ButtonStyle.secondary,
            row=row,
            custom_id=_code_copy_custom_id(code),
        )
        self.code = code

    async def callback(self, interaction: discord.Interaction):
        await _send_code_copy_message(interaction, self.code)


class GameCodeView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(GameCodeSelect())

    @discord.ui.button(label="เพิ่มโค้ด", style=discord.ButtonStyle.success, emoji="➕", row=3, custom_id="game_code_add")
    async def add_code_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.user.guild_permissions.manage_guild:
            return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Manage Server ถึงจะเพิ่มโค้ดได้ค่ะ")
        await safe_reply(interaction, "เลือกเกมที่จะเพิ่มโค้ดให้ค่ะ:", view=AddCodeAdminView())

    @discord.ui.button(label="ลบโค้ด", style=discord.ButtonStyle.danger, emoji="🗑️", row=3, custom_id="game_code_remove")
    async def remove_code_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.user.guild_permissions.manage_guild:
            return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Manage Server ถึงจะลบโค้ดได้ค่ะ")
        await safe_reply(interaction, "เลือกเกมที่จะลบโค้ดออกค่ะ:", view=RemoveCodeAdminView())

    @discord.ui.button(label="ตั้งห้องประกาศ", style=discord.ButtonStyle.secondary, emoji="📢", row=3, custom_id="game_code_announce")
    async def announce_setup_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.user.guild_permissions.manage_guild:
            return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Manage Server ค่ะ")
        await safe_reply(interaction, "ตั้งค่าห้องประกาศโค้ดใหม่ได้ที่นี่ค่ะ:", view=CodeAnnounceConfigView(interaction.guild))

    @discord.ui.button(label="ปิด", style=discord.ButtonStyle.danger, emoji="❌", row=4, custom_id="game_code_close")
    async def close_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _close_ui_message(interaction)


class GameCodeResultView(GameCodeView):
    def __init__(self, codes: list[tuple[str, str]]):
        super().__init__()
        for idx, (code, _desc) in enumerate(codes[:10]):
            self.add_item(CodeCopyButton(code, 1 + (idx // 5)))
        back_btn = discord.ui.Button(
            label="ย้อนกลับ", style=discord.ButtonStyle.secondary, emoji="↩️", row=4, custom_id="game_code_back"
        )
        back_btn.callback = self._back_callback
        self.add_item(back_btn)

    async def _back_callback(self, interaction: discord.Interaction):
        await _back_to_game_codes_menu(interaction)


class AddCodeModal(discord.ui.Modal):
    def __init__(self, game_key: str, game_label: str):
        super().__init__(title=f"เพิ่มโค้ด — {game_label}"[:45])
        self.game_key = game_key
        self.codes_input = discord.ui.TextInput(
            label="โค้ด (บรรทัดละ 1 โค้ด)",
            placeholder="CODE1 - คำอธิบาย\nCODE2 - คำอธิบาย",
            style=discord.TextStyle.paragraph,
            max_length=4000,
            required=True,
        )
        self.add_item(self.codes_input)

    async def on_submit(self, interaction: discord.Interaction):
        added = []
        for line in str(self.codes_input.value).splitlines():
            line = line.strip()
            if not line:
                continue
            code, desc = line, ""
            for sep in (" - ", " — ", " : ", "-", ":"):
                if sep in line:
                    code, desc = line.split(sep, 1)
                    break
            code, desc = code.strip(), desc.strip()
            if code:
                await add_manual_code(self.game_key, code, desc)
                added.append(code)
        if not added:
            return await safe_reply(interaction, "❌ ไม่พบโค้ดที่ใส่มาเลยค่ะ")
        code_list = ", ".join(f"`{c}`" for c in added)
        await safe_reply(interaction, f"✅ เพิ่ม {len(added)} โค้ด ให้ **{GAME_CODE_SOURCES[self.game_key]['label']}** แล้วค่ะ!\n{code_list}")


class AddCodeGameSelect(discord.ui.Select):
    def __init__(self):
        options = [discord.SelectOption(label=info["label"], value=key) for key, info in GAME_CODE_SOURCES.items()]
        super().__init__(placeholder="🎮 เลือกเกมที่จะเพิ่มโค้ดให้...", options=options)

    async def callback(self, interaction: discord.Interaction):
        game_key = self.values[0]
        await interaction.response.send_modal(AddCodeModal(game_key, GAME_CODE_SOURCES[game_key]["label"]))


class AddCodeAdminView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=120)
        self.add_item(AddCodeGameSelect())

    @discord.ui.button(label="ย้อนกลับ", style=discord.ButtonStyle.secondary, emoji="↩️", row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _back_to_game_codes_menu(interaction)

    @discord.ui.button(label="ปิด", style=discord.ButtonStyle.danger, emoji="❌", row=1)
    async def close_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _close_ui_message(interaction)


class RemoveCodeGameSelect(discord.ui.Select):
    def __init__(self):
        options = [discord.SelectOption(label=info["label"], value=key) for key, info in GAME_CODE_SOURCES.items()]
        super().__init__(placeholder="🎮 เลือกเกมที่จะลบโค้ด...", options=options)

    async def callback(self, interaction: discord.Interaction):
        game_key = self.values[0]
        info = GAME_CODE_SOURCES[game_key]
        entries = await get_manual_codes(game_key)
        if not entries:
            return await safe_reply(interaction, f"📭 เกม **{info['label']}** ยังไม่มีโค้ดเก็บไว้ค่ะ")
        await interaction.response.edit_message(
            content=f"เลือกโค้ดที่จะลบออกจาก **{info['label']}**:", view=RemoveCodePickView(game_key, entries)
        )


class RemoveCodePicker(discord.ui.Select):
    def __init__(self, game_key: str, entries: list[tuple[str, str]]):
        self.game_key = game_key
        options = [discord.SelectOption(label=code[:100], description=(desc[:100] or None)) for code, desc in entries[:25]]
        super().__init__(placeholder="🗑️ เลือกโค้ดที่จะลบ...", options=options)

    async def callback(self, interaction: discord.Interaction):
        code = self.values[0]
        await remove_manual_code(self.game_key, code)
        await interaction.response.edit_message(content=f"🗑️ ลบโค้ด `{code}` แล้วค่ะ", view=None)


class RemoveCodePickView(discord.ui.View):
    def __init__(self, game_key: str, entries: list[tuple[str, str]]):
        super().__init__(timeout=120)
        self.add_item(RemoveCodePicker(game_key, entries))

    @discord.ui.button(label="ย้อนกลับ", style=discord.ButtonStyle.secondary, emoji="↩️", row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="เลือกเกมที่จะลบโค้ดออกค่ะ:", embed=None, view=RemoveCodeAdminView())

    @discord.ui.button(label="ปิด", style=discord.ButtonStyle.danger, emoji="❌", row=1)
    async def close_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _close_ui_message(interaction)


class RemoveCodeAdminView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=120)
        self.add_item(RemoveCodeGameSelect())

    @discord.ui.button(label="ย้อนกลับ", style=discord.ButtonStyle.secondary, emoji="↩️", row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _back_to_game_codes_menu(interaction)

    @discord.ui.button(label="ปิด", style=discord.ButtonStyle.danger, emoji="❌", row=1)
    async def close_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _close_ui_message(interaction)


class CodeAnnounceGameSelect(discord.ui.Select):
    def __init__(self):
        options = [discord.SelectOption(label=info["label"], value=key) for key, info in GAME_CODE_SOURCES.items()]
        super().__init__(placeholder="🎮 1. เลือกเกมที่จะตั้งห้องประกาศ...", options=options, row=0)

    async def callback(self, interaction: discord.Interaction):
        self.view.selected_game = self.values[0]
        info = GAME_CODE_SOURCES[self.values[0]]
        cur_id = await get_announce_channel(interaction.guild.id, self.values[0])
        ch = interaction.guild.get_channel(cur_id) if cur_id else None
        await safe_reply(
            interaction,
            f"เลือกเกม **{info['label']}** แล้วค่ะ (ห้องปัจจุบัน: {ch.mention if ch else '*ยังไม่ได้ตั้ง*'})",
        )


class CodeAnnounceChannelSelect(discord.ui.ChannelSelect):
    def __init__(self):
        super().__init__(placeholder="📢 2. เลือกห้องที่จะประกาศโค้ดใหม่...", channel_types=[discord.ChannelType.text], row=1)

    async def callback(self, interaction: discord.Interaction):
        if not interaction.user.guild_permissions.manage_guild:
            return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Manage Server ค่ะ")
        if not self.view.selected_game:
            return await safe_reply(interaction, "❌ กรุณาเลือกเกมจากเมนูด้านบนก่อนค่ะ")
        channel = self.values[0]
        await set_announce_channel(interaction.guild.id, self.view.selected_game, channel.id)
        await safe_reply(interaction, f"✅ ตั้งห้องประกาศของ **{GAME_CODE_SOURCES[self.view.selected_game]['label']}** เป็น {channel.mention} แล้วค่ะ")


class CodeAnnounceConfigView(discord.ui.View):
    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=120)
        self.guild = guild
        self.selected_game = None
        self.add_item(CodeAnnounceGameSelect())
        self.add_item(CodeAnnounceChannelSelect())

    @discord.ui.button(label="ปิดประกาศเกมที่เลือก", style=discord.ButtonStyle.danger, emoji="🚫", row=2)
    async def disable_announce(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.user.guild_permissions.manage_guild:
            return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Manage Server ค่ะ")
        if not self.selected_game:
            return await safe_reply(interaction, "❌ กรุณาเลือกเกมจากเมนูด้านบนก่อนค่ะ")
        await unset_announce_channel(self.guild.id, self.selected_game)
        await safe_reply(interaction, f"🚫 ปิดประกาศของ **{GAME_CODE_SOURCES[self.selected_game]['label']}** แล้วค่ะ")

    @discord.ui.button(label="ย้อนกลับ", style=discord.ButtonStyle.secondary, emoji="↩️", row=3)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _back_to_game_codes_menu(interaction)

    @discord.ui.button(label="ปิด", style=discord.ButtonStyle.danger, emoji="❌", row=3)
    async def close_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _close_ui_message(interaction)


# ==========================================
# 💰 NEW FEATURE: XP / LEVEL & DORO COINS ECONOMY
# ==========================================
def build_rank_embed(member: discord.Member, prof: dict) -> discord.Embed:
    level = prof.get("level", 0)
    xp = prof.get("xp", 0)
    needed = xp_needed_for_level(level)
    coins = prof.get("coins", 0)
    streak = prof.get("streak", 0)
    bar = make_bar(xp, needed, 12)
    pct = (xp / needed * 100) if needed > 0 else 0

    embed = make_embed(
        title=f"🏅 การ์ดโปรไฟล์ของ {member.display_name}",
        description=(
            f"⭐ **เลเวล:** `Lv.{level}`\n"
            f"✨ **XP:** `{bar}` **{xp:,} / {needed:,}** ({pct:.0f}%)\n"
            f"{DIVIDER}\n"
            f"🪙 **Doro Coins:** `{coins:,}` เหรียญ\n"
            f"🔥 **Daily Streak:** `{streak}` วันติดต่อกัน"
        ),
        color=THEME_GOLD,
        thumbnail=member.display_avatar.url,
        footer="✨ พิมพ์คุยในเซิร์ฟเพื่อเก็บ XP หรือใช้ /daily รับเหรียญทุกวัน!",
    )
    return embed


async def build_leaderboard_embed(guild: discord.Guild, sort_by: str = "level") -> discord.Embed:
    rows = await get_leaderboard(guild.id, sort_by=sort_by, limit=10)
    medals = ["🥇", "🥈", "🥉"]
    lines = []
    for idx, doc in enumerate(rows):
        member = guild.get_member(doc["user_id"])
        name = member.display_name if member else f"User {doc['user_id']}"
        prefix = medals[idx] if idx < 3 else f"`#{idx + 1}`"
        if sort_by == "coins":
            lines.append(f"{prefix} **{name}** — 🪙 `{doc.get('coins', 0):,}` เหรียญ *(Lv.{doc.get('level', 0)})*")
        else:
            lines.append(f"{prefix} **{name}** — ⭐ `Lv.{doc.get('level', 0)}` *({doc.get('xp', 0):,} XP • 🪙 {doc.get('coins', 0):,})*")

    title = "🏆 อันดับเศรษฐี Doro Coin" if sort_by == "coins" else "🏆 อันดับเลเวลประจำเซิร์ฟเวอร์"
    return make_embed(
        title=title,
        description="\n".join(lines) if lines else "ยังไม่มีข้อมูลอันดับในเซิร์ฟนี้เลยค่ะ มาเริ่มคุยกันเถอะ!",
        color=THEME_GOLD if sort_by == "coins" else THEME_PURPLE,
    )


class TransferCoinsModal(discord.ui.Modal, title="💸 โอนเหรียญ Doro Coin ให้เพื่อน"):
    def __init__(self, guild: discord.Guild, target: discord.Member):
        super().__init__()
        self.guild = guild
        self.target = target
        self.amount_input = discord.ui.TextInput(
            label=f"จำนวนเหรียญที่จะโอนให้ {target.display_name}"[:45],
            placeholder="เช่น 100",
            required=True,
            max_length=9,
        )
        self.add_item(self.amount_input)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            amt = int(self.amount_input.value.strip())
            if amt <= 0:
                raise ValueError
        except ValueError:
            return await safe_reply(interaction, "❌ กรุณาใส่จำนวนเหรียญเป็นตัวเลขมากกว่า 0 ค่ะ")
        sender_prof = await get_profile(self.guild.id, interaction.user.id)
        if sender_prof.get("coins", 0) < amt:
            return await safe_reply(interaction, f"❌ เหรียญไม่พอค่ะ (คุณมีอยู่ `{sender_prof.get('coins', 0):,}` เหรียญ)")
        await adjust_coins(self.guild.id, interaction.user.id, -amt)
        await adjust_coins(self.guild.id, self.target.id, amt)
        await safe_reply(
            interaction,
            f"💸 โอน **{amt:,} Doro Coins** ให้ {self.target.mention} เรียบร้อยแล้วค๊าา! ✨",
            ephemeral=False,
        )


class TransferTargetSelect(discord.ui.UserSelect):
    def __init__(self, guild: discord.Guild):
        super().__init__(placeholder="💸 เลือกเพื่อนที่จะโอนเหรียญ Doro Coin ให้...", row=0)
        self.guild = guild

    async def callback(self, interaction: discord.Interaction):
        target = self.guild.get_member(self.values[0].id)
        if not target or target.bot or target.id == interaction.user.id:
            return await safe_reply(interaction, "❌ เลือกโอนให้สมาชิกคนอื่นที่ไม่ใช่บอทหรือตัวเองนะคะ")
        await interaction.response.send_modal(TransferCoinsModal(self.guild, target))


class ProfileEconomyView(discord.ui.View):
    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=UI_TIMEOUT)
        self.guild = guild
        self.add_item(TransferTargetSelect(guild))

    @discord.ui.button(label="การ์ดโปรไฟล์ฉัน", style=discord.ButtonStyle.primary, emoji="🏅", row=1)
    async def my_rank(self, interaction: discord.Interaction, btn):
        await safe_defer(interaction, ephemeral=True)
        prof = await get_profile(self.guild.id, interaction.user.id)
        await interaction.followup.send(embed=build_rank_embed(interaction.user, prof), ephemeral=True)

    @discord.ui.button(label="รับเหรียญรายวัน", style=discord.ButtonStyle.success, emoji="🎁", row=1)
    async def daily_btn(self, interaction: discord.Interaction, btn):
        await safe_defer(interaction, ephemeral=True)
        ok, reward, streak, rem = await claim_daily(self.guild.id, interaction.user.id)
        if ok:
            await interaction.followup.send(
                embed=make_embed(
                    title="🎁 รับรางวัลรายวันสำเร็จ!",
                    description=f"คุณได้รับ **+{reward:,} Doro Coins** 🪙\n🔥 Streak ต่อเนื่อง: **{streak} วัน**",
                    color=THEME_MINT,
                ),
                ephemeral=True,
            )
        else:
            hrs, r_sec = divmod(int(rem.total_seconds()), 3600)
            mins = r_sec // 60
            await interaction.followup.send(
                f"⏳ คุณรับรางวัลรายวันไปแล้วค่ะ กลับมารับใหม่ในอีก **{hrs} ชม. {mins} นาที** น้าา", ephemeral=True
            )

    @discord.ui.button(label="อันดับเลเวล", style=discord.ButtonStyle.secondary, emoji="🏆", row=1)
    async def lb_level(self, interaction: discord.Interaction, btn):
        await safe_defer(interaction)
        await interaction.message.edit(embed=await build_leaderboard_embed(self.guild, "level"), view=self)

    @discord.ui.button(label="อันดับเหรียญ", style=discord.ButtonStyle.secondary, emoji="🪙", row=1)
    async def lb_coins(self, interaction: discord.Interaction, btn):
        await safe_defer(interaction)
        await interaction.message.edit(embed=await build_leaderboard_embed(self.guild, "coins"), view=self)

    @discord.ui.button(label="ย้อนกลับหน้าแรก", style=discord.ButtonStyle.secondary, emoji="⬅️", row=2)
    async def back(self, interaction: discord.Interaction, btn):
        await safe_defer(interaction)
        await interaction.message.edit(embed=generate_main_menu_embed(self.guild), view=BotControlMenuView(self.guild))


# ==========================================
# 🎮 NEW FEATURE: MINI-GAMES & FUN HUB
# ==========================================
EIGHT_BALL_ANSWERS = [
    "✨ แน่นอนที่สุดเลยค๊าา! ลุยโลด!",
    "🌸 ดวงกำลังมาเลยค่ะ มีโอกาสสำเร็จสูงมาก!",
    "💫 ดูทรงแล้วน่าจะดีนะคะ ลองดูได้เลย~",
    "🤔 อืมม... น้อน Doro ยังไม่แน่ใจ ลองถามใหม่ตอนใจนิ่งๆ นะคะ",
    "☁️ 50/50 เลยค่ะ อยู่ที่จังหวะและการตัดสินใจของคุณพี่แล้ว!",
    "🌧️ ช่วงนี้อาจจะยังไม่เหมาะนะคะ ลองพักก่อนสักนิด",
    "🚫 น้อนว่าอย่าเพิ่งดีกว่าค๊าา เดี๋ยวจะช้ำใจเอา!",
    "🌟 ปาฏิหาริย์กำลังจะเกิดขึ้นค่ะ เชื่อมั่นเข้าไว้!",
]


class EightBallModal(discord.ui.Modal, title="🔮 ลูกแก้วทำนายดวงของน้อน Doro"):
    def __init__(self):
        super().__init__()
        self.q = discord.ui.TextInput(
            label="คำถามที่อยากให้ลูกแก้วทำนาย",
            placeholder="เช่น พรุ่งนี้สุ่มกาชาจะได้ตัวหน้าตู้ไหม?",
            max_length=200,
            required=True,
        )
        self.add_item(self.q)

    async def on_submit(self, interaction: discord.Interaction):
        ans = random.choice(EIGHT_BALL_ANSWERS)
        embed = make_embed(
            title="🔮 ผลการทำนายจากลูกแก้ววิเศษ",
            description=f"**คำถามของ {interaction.user.mention}:**\n> {self.q.value.strip()}\n\n**คำทำนาย:** {ans}",
            color=THEME_PURPLE,
        )
        await interaction.response.send_message(embed=embed)


class RandomPickerModal(discord.ui.Modal, title="🎯 วงล้อสุ่มช่วยตัดสินใจ"):
    def __init__(self):
        super().__init__()
        self.items = discord.ui.TextInput(
            label="ตัวเลือก (คั่นด้วยเครื่องหมาย , )",
            placeholder="เช่น ชาบู, หมูกระทะ, ซูชิ, ข้าวมันไก่",
            style=discord.TextStyle.paragraph,
            max_length=500,
            required=True,
        )
        self.add_item(self.items)

    async def on_submit(self, interaction: discord.Interaction):
        choices = [c.strip() for c in self.items.value.split(",") if c.strip()]
        if len(choices) < 2:
            return await safe_reply(interaction, "❌ ใส่ตัวเลือกอย่างน้อย 2 อย่างคั่นด้วย `,` นะคะ")
        picked = random.choice(choices)
        embed = make_embed(
            title="🎯 วงล้อของน้อน Doro เลือกให้แล้วค๊าา!",
            description=f"จากทั้งหมด **{len(choices)}** ตัวเลือก\n\n🏆 **ผลลัพธ์คือ:** `{picked}` ✨",
            color=THEME_MINT,
        )
        await interaction.response.send_message(embed=embed)


class RPSGameView(discord.ui.View):
    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=120)
        self.guild = guild

    async def _play(self, interaction: discord.Interaction, user_choice: str):
        moves = {"rock": "✊ ค้อน", "paper": "🖐️ กระดาษ", "scissors": "✌️ กรรไกร"}
        bot_choice = random.choice(list(moves.keys()))
        wins = {("rock", "scissors"), ("paper", "rock"), ("scissors", "paper")}

        if user_choice == bot_choice:
            result = "🤝 **เสมอกันค่ะ!** (ไม่ได้ไม่เสียเหรียญ)"
            color = THEME_GOLD
            delta = 0
        elif (user_choice, bot_choice) in wins:
            result = "🎉 **คุณชนะน้อน Doro!** รับไปเลย **+40 Doro Coins** 🪙"
            color = THEME_MINT
            delta = 40
        else:
            result = "😈 **น้อน Doro ชนะค๊าา!** เสีย **-20 Doro Coins** 🪙"
            color = THEME_CORAL
            delta = -20

        bal = await adjust_coins(self.guild.id, interaction.user.id, delta)
        embed = make_embed(
            title="✊✌️🖐️ ผลเป่ายิ้งฉุบกับน้อน Doro",
            description=(
                f"👤 คุณออก: **{moves[user_choice]}**\n"
                f"🤖 Doro ออก: **{moves[bot_choice]}**\n\n"
                f"{result}\n"
                f"💰 เหรียญคงเหลือ: `{bal:,}` Doro Coins"
            ),
            color=color,
        )
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="ค้อน", style=discord.ButtonStyle.primary, emoji="✊")
    async def rock(self, interaction: discord.Interaction, btn):
        await self._play(interaction, "rock")

    @discord.ui.button(label="กรรไกร", style=discord.ButtonStyle.primary, emoji="✌️")
    async def scissors(self, interaction: discord.Interaction, btn):
        await self._play(interaction, "scissors")

    @discord.ui.button(label="กระดาษ", style=discord.ButtonStyle.primary, emoji="🖐️")
    async def paper(self, interaction: discord.Interaction, btn):
        await self._play(interaction, "paper")


class MiniGamesView(discord.ui.View):
    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=UI_TIMEOUT)
        self.guild = guild

    @discord.ui.button(label="เป่ายิ้งฉุบ", style=discord.ButtonStyle.primary, emoji="✊", row=0)
    async def rps_btn(self, interaction: discord.Interaction, btn):
        embed = make_embed(
            title="✊✌️🖐️ เป่ายิ้งฉุบกับน้อน Doro!",
            description="เลือกออกอาวุธด้านล่างเลยค่ะ!\n🏆 ชนะได้ **+40 เหรียญ** • แพ้เสีย **-20 เหรียญ**",
            color=THEME_PURPLE,
        )
        await safe_reply(interaction, embed=embed, view=RPSGameView(self.guild), ephemeral=True)

    @discord.ui.button(label="โยนเหรียญ (หัว/ก้อย)", style=discord.ButtonStyle.success, emoji="🪙", row=0)
    async def coinflip_btn(self, interaction: discord.Interaction, btn):
        side = random.choice(["หัว 👑", "ก้อย 🪙"])
        win = random.choice([True, False])
        delta = 30 if win else -20
        bal = await adjust_coins(self.guild.id, interaction.user.id, delta)
        txt = f"🎉 ทายถูก! รับ **+30 เหรียญ**" if win else "😅 พลาดนิดเดียว! เสีย **-20 เหรียญ**"
        embed = make_embed(
            title="🪙 ผลการโยนเหรียญ",
            description=f"เหรียญออก: **{side}**\n{txt}\n💰 เหรียญคงเหลือ: `{bal:,}` เหรียญ",
            color=THEME_MINT if win else THEME_CORAL,
        )
        await safe_reply(interaction, embed=embed, ephemeral=True)

    @discord.ui.button(label="ทอยลูกเต๋า 2 ลูก", style=discord.ButtonStyle.secondary, emoji="🎲", row=0)
    async def dice_btn(self, interaction: discord.Interaction, btn):
        d1, d2 = random.randint(1, 6), random.randint(1, 6)
        bonus = 80 if d1 == d2 else (15 if d1 + d2 >= 9 else 0)
        bal = await adjust_coins(self.guild.id, interaction.user.id, bonus)
        extra = (
            f"\n🎊 **JACKPOT ออกดับเบิล!** รับโบนัส **+{bonus} เหรียญ**!"
            if d1 == d2
            else (f"\n✨ แต้มสูง! รับโบนัส **+{bonus} เหรียญ**" if bonus else "\nลองทอยใหม่เพื่อลุ้นดับเบิลดูน้าา~")
        )
        embed = make_embed(
            title="🎲 ทอยลูกเต๋าเสี่ยงโชค",
            description=f"คุณทอยได้: **[ {d1} ]** + **[ {d2} ]** = รวม **{d1 + d2}** แต้ม{extra}\n💰 เหรียญคงเหลือ: `{bal:,}` เหรียญ",
            color=THEME_GOLD if bonus else THEME_SKY,
        )
        await safe_reply(interaction, embed=embed, ephemeral=True)

    @discord.ui.button(label="ลูกแก้วทำนายดวง", style=discord.ButtonStyle.primary, emoji="🔮", row=1)
    async def eightball_btn(self, interaction: discord.Interaction, btn):
        await interaction.response.send_modal(EightBallModal())

    @discord.ui.button(label="สุ่มช่วยตัดสินใจ", style=discord.ButtonStyle.secondary, emoji="🎯", row=1)
    async def picker_btn(self, interaction: discord.Interaction, btn):
        await interaction.response.send_modal(RandomPickerModal())

    @discord.ui.button(label="ย้อนกลับหน้าแรก", style=discord.ButtonStyle.secondary, emoji="⬅️", row=2)
    async def back(self, interaction: discord.Interaction, btn):
        await safe_defer(interaction)
        await interaction.message.edit(embed=generate_main_menu_embed(self.guild), view=BotControlMenuView(self.guild))


# ==========================================
# 🎉 NEW FEATURE: PERSISTENT GIVEAWAY SYSTEM
# ==========================================
async def create_giveaway_in_channel(
    channel: discord.TextChannel,
    host: discord.Member,
    prize: str,
    delta: timedelta,
    winners: int,
):
    end_at = utc_now() + delta
    doc = {
        "guild_id": channel.guild.id,
        "channel_id": channel.id,
        "message_id": 0,
        "prize": prize,
        "winners": max(1, min(winners, 20)),
        "host_id": host.id,
        "end_at": end_at,
        "participants": [],
        "ended": False,
    }
    res = await giveaways_col.insert_one(doc)
    gw_id = res.inserted_id

    embed = make_embed(
        title="🎉 กิจกรรมแจกของ (GIVEAWAY)!",
        description=(
            f"🎁 **ของรางวัล:** **{prize}**\n"
            f"🏆 **จำนวนผู้โชคดี:** `{doc['winners']}` คน\n"
            f"⏰ **ปิดรับสมัคร:** {discord.utils.format_dt(end_at, style='R')} ({discord.utils.format_dt(end_at, style='f')})\n"
            f"👥 **ผู้เข้าร่วมตอนนี้:** `0` คน\n\n"
            f"{DIVIDER}\nจัดโดย {host.mention} • กดปุ่มด้านล่างเพื่อร่วมลุ้น!"
        ),
        color=THEME_PINK,
        footer=f"Giveaway ID: {str(gw_id)[-6:]} • ปุ่มทำงานตลอดแม้บอทรีสตาร์ท",
    )
    view = discord.ui.View(timeout=None)
    view.add_item(
        discord.ui.Button(
            label="🎉 เข้าร่วมลุ้นรางวัล (0)",
            style=discord.ButtonStyle.success,
            custom_id=f"giveaway_join:{gw_id}",
        )
    )
    msg = await channel.send(embed=embed, view=view)
    await giveaways_col.update_one({"_id": gw_id}, {"$set": {"message_id": msg.id}})
    return msg


async def handle_giveaway_join(interaction: discord.Interaction, gw_id_str: str):
    await safe_defer(interaction, ephemeral=True)
    try:
        oid = ObjectId(gw_id_str)
    except Exception:
        return await interaction.followup.send("❌ ไม่พบกิจกรรมนี้ค่ะ", ephemeral=True)

    doc = await giveaways_col.find_one({"_id": oid})
    if not doc or doc.get("ended"):
        return await interaction.followup.send("📭 กิจกรรมนี้จบลงไปแล้วค่ะ", ephemeral=True)

    participants = list(doc.get("participants", []))
    uid = interaction.user.id
    if uid in participants:
        participants.remove(uid)
        msg_txt = "👋 ถอนชื่อออกจากกิจกรรมแจกของแล้วค่ะ"
    else:
        participants.append(uid)
        msg_txt = f"🎉 ลงทะเบียนร่วมลุ้น **{doc['prize']}** สำเร็จ! ขอให้โชคดีน้าา~"

    await giveaways_col.update_one({"_id": oid}, {"$set": {"participants": participants}})
    count = len(participants)
    end_at = ensure_utc(doc["end_at"])
    embed = make_embed(
        title="🎉 กิจกรรมแจกของ (GIVEAWAY)!",
        description=(
            f"🎁 **ของรางวัล:** **{doc['prize']}**\n"
            f"🏆 **จำนวนผู้โชคดี:** `{doc['winners']}` คน\n"
            f"⏰ **ปิดรับสมัคร:** {discord.utils.format_dt(end_at, style='R')} ({discord.utils.format_dt(end_at, style='f')})\n"
            f"👥 **ผู้เข้าร่วมตอนนี้:** `{count}` คน\n\n"
            f"{DIVIDER}\nจัดโดย <@{doc['host_id']}> • กดปุ่มด้านล่างเพื่อร่วมลุ้น!"
        ),
        color=THEME_PINK,
        footer=f"Giveaway ID: {str(oid)[-6:]} • ปุ่มทำงานตลอดแม้บอทรีสตาร์ท",
    )
    view = discord.ui.View(timeout=None)
    view.add_item(
        discord.ui.Button(
            label=f"🎉 เข้าร่วมลุ้นรางวัล ({count})",
            style=discord.ButtonStyle.success,
            custom_id=f"giveaway_join:{oid}",
        )
    )
    try:
        await interaction.message.edit(embed=embed, view=view)
    except Exception:
        pass
    await interaction.followup.send(msg_txt, ephemeral=True)


async def handle_giveaway_reroll(interaction: discord.Interaction, gw_id_str: str):
    if not interaction.user.guild_permissions.manage_guild:
        return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Manage Server ถึงจะสุ่มใหม่ได้ค่ะ")
    await safe_defer(interaction, ephemeral=False)
    try:
        doc = await giveaways_col.find_one({"_id": ObjectId(gw_id_str)})
    except Exception:
        doc = None
    if not doc:
        return await interaction.followup.send("❌ ไม่พบข้อมูลกิจกรรมนี้ค่ะ", ephemeral=True)
    participants = list(set(doc.get("participants", [])))
    if not participants:
        return await interaction.followup.send("😢 ไม่มีรายชื่อผู้เข้าร่วมให้สุ่มใหม่ค่ะ", ephemeral=True)
    winner = random.choice(participants)
    await interaction.followup.send(
        f"🔄 **สุ่มผู้โชคดีใหม่!** ยินดีด้วยกับ <@{winner}> สำหรับรางวัล **{doc['prize']}** ค๊าา! 🎉"
    )


class GiveawayModal(discord.ui.Modal, title="🎉 สร้างกิจกรรมแจกของ (Giveaway)"):
    def __init__(self, target_channel: discord.TextChannel):
        super().__init__()
        self.target_channel = target_channel
        self.prize = discord.ui.TextInput(label="ชื่อของรางวัล", placeholder="เช่น Nitro 1 เดือน, 500 Robux", max_length=120, required=True)
        self.duration = discord.ui.TextInput(label="ระยะเวลา (เช่น 10m, 2h, 1d)", placeholder="เช่น 1h30m", max_length=30, required=True)
        self.winners = discord.ui.TextInput(label="จำนวนผู้โชคดี (ตัวเลข)", placeholder="1", default="1", max_length=2, required=True)
        self.add_item(self.prize)
        self.add_item(self.duration)
        self.add_item(self.winners)

    async def on_submit(self, interaction: discord.Interaction):
        if not interaction.user.guild_permissions.manage_guild:
            return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Manage Server ถึงจะสร้าง Giveaway ได้ค่ะ")
        delta = parse_duration(self.duration.value)
        if not delta or delta < timedelta(seconds=30):
            return await safe_reply(interaction, "❌ รูปแบบเวลาไม่ถูกต้อง (ขั้นต่ำ 30 วินาที เช่น `10m`, `2h`, `1d`)")
        try:
            w = int(self.winners.value.strip())
            if w < 1 or w > 20:
                raise ValueError
        except ValueError:
            return await safe_reply(interaction, "❌ จำนวนผู้โชคดีต้องเป็นตัวเลข 1-20 ค่ะ")
        await safe_defer(interaction, ephemeral=True)
        await create_giveaway_in_channel(self.target_channel, interaction.user, self.prize.value.strip(), delta, w)
        await interaction.followup.send(f"🎉 สร้าง Giveaway ในห้อง {self.target_channel.mention} เรียบร้อยแล้วค๊าา!", ephemeral=True)


class GiveawaySetupView(discord.ui.View):
    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=UI_TIMEOUT)
        self.guild = guild
        self.target_channel: discord.TextChannel | None = None

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        channel_types=[discord.ChannelType.text],
        placeholder="📢 เลือกห้องที่จะจัด Giveaway (ไม่เลือก = ห้องนี้)...",
        row=0,
    )
    async def channel_select(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        self.target_channel = select.values[0]
        await safe_reply(interaction, f"📍 เลือกห้อง {self.target_channel.mention} แล้วค่ะ กดปุ่มสร้าง Giveaway ได้เลย")

    @discord.ui.button(label="สร้าง Giveaway ใหม่", style=discord.ButtonStyle.success, emoji="🎉", row=1)
    async def create_btn(self, interaction: discord.Interaction, btn):
        if not interaction.user.guild_permissions.manage_guild:
            return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Manage Server ถึงจะสร้าง Giveaway ได้ค่ะ")
        ch = self.target_channel or interaction.channel
        await interaction.response.send_modal(GiveawayModal(ch))

    @discord.ui.button(label="ย้อนกลับหน้าแรก", style=discord.ButtonStyle.secondary, emoji="⬅️", row=2)
    async def back(self, interaction: discord.Interaction, btn):
        await safe_defer(interaction)
        await interaction.message.edit(embed=generate_main_menu_embed(self.guild), view=BotControlMenuView(self.guild))


# ==========================================
# 🎫 NEW FEATURE: PERSISTENT TICKET SYSTEM
# ==========================================
async def handle_ticket_open(interaction: discord.Interaction):
    if not interaction.guild:
        return await safe_reply(interaction, "❌ ใช้ได้เฉพาะในเซิร์ฟเวอร์ค่ะ")
    await safe_defer(interaction, ephemeral=True)
    guild = interaction.guild
    doc = await tickets_col.find_one({"_id": guild.id}) or {}
    counter = int(doc.get("counter", 0)) + 1
    await tickets_col.update_one({"_id": guild.id}, {"$set": {"counter": counter}}, upsert=True)

    # เช็คว่ามีห้อง ticket เดิมของผู้ใช้นี้อยู่ไหม
    expected_topic = f"doro-ticket:{interaction.user.id}"
    for ch in guild.text_channels:
        if ch.topic == expected_topic:
            return await interaction.followup.send(f"🎫 คุณมี Ticket เปิดอยู่แล้วที่ห้อง {ch.mention} ค่ะ!", ephemeral=True)

    category = guild.get_channel(doc.get("category_id")) if doc.get("category_id") else interaction.channel.category
    support_role = guild.get_role(doc.get("support_role_id")) if doc.get("support_role_id") else None

    overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        interaction.user: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
        guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True),
    }
    if support_role:
        overwrites[support_role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)

    try:
        ticket_ch = await guild.create_text_channel(
            name=f"ticket-{counter:03d}-{interaction.user.name[:12]}",
            category=category,
            overwrites=overwrites,
            topic=expected_topic,
            reason=f"Ticket opened by {interaction.user}",
        )
    except discord.Forbidden:
        return await interaction.followup.send("❌ น้อน Doro ไม่มีสิทธิ์ Manage Channels เพื่อสร้างห้อง Ticket ค่ะ", ephemeral=True)

    embed = make_embed(
        title=f"🎫 Ticket #{counter:03d}",
        description=(
            f"สวัสดีค่ะ {interaction.user.mention}! 🌸\n"
            "พิมพ์รายละเอียดเรื่องที่ต้องการติดต่อหรือแจ้งปัญหาไว้ในห้องนี้ได้เลยนะคะ ทีมงานจะรีบมาตอบให้ค่ะ\n\n"
            f"{DIVIDER}\nเมื่อเสร็จธุระแล้ว กดปุ่ม **🔒 ปิด Ticket** ด้านล่างได้เลยค่ะ"
        ),
        color=THEME_SKY,
        footer="✨ Doro Support Ticket",
    )
    close_view = discord.ui.View(timeout=None)
    close_view.add_item(
        discord.ui.Button(label="🔒 ปิด Ticket", style=discord.ButtonStyle.danger, custom_id="ticket_close")
    )
    ping = f"{interaction.user.mention}" + (f" {support_role.mention}" if support_role else "")
    await ticket_ch.send(content=ping, embed=embed, view=close_view)
    await interaction.followup.send(f"✅ เปิดห้อง Ticket ให้เรียบร้อยแล้วค่ะ: {ticket_ch.mention}", ephemeral=True)


async def handle_ticket_close(interaction: discord.Interaction):
    ch = interaction.channel
    if not ch or not (ch.topic or "").startswith("doro-ticket:"):
        return await safe_reply(interaction, "❌ ห้องนี้ไม่ใช่ห้อง Ticket ค่ะ")
    owner_id = int(ch.topic.split(":")[1])
    if interaction.user.id != owner_id and not interaction.user.guild_permissions.manage_channels:
        return await safe_reply(interaction, "❌ เฉพาะผู้เปิด Ticket หรือแอดมินเท่านั้นที่ปิดได้ค่ะ")
    await safe_reply(interaction, "🔒 กำลังปิดและลบห้อง Ticket ใน 5 วินาทีค่ะ...", ephemeral=False)
    await send_modlog(
        interaction.guild,
        make_embed(
            title="🎫 Mod-Log: ปิด Ticket",
            description=f"ห้อง: `#{ch.name}`\nเจ้าของ Ticket: <@{owner_id}>\nปิดโดย: {interaction.user.mention}",
            color=THEME_SKY,
        ),
    )
    await asyncio.sleep(5)
    try:
        await ch.delete(reason=f"Ticket closed by {interaction.user}")
    except Exception:
        pass


class TicketSetupView(discord.ui.View):
    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=UI_TIMEOUT)
        self.guild = guild

    @discord.ui.select(
        cls=discord.ui.RoleSelect,
        placeholder="🛡️ เลือกยศทีมงานที่จะเห็นห้อง Ticket (ไม่บังคับ)...",
        row=0,
    )
    async def support_role_select(self, interaction: discord.Interaction, select: discord.ui.RoleSelect):
        if not interaction.user.guild_permissions.manage_guild:
            return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Manage Server ค่ะ")
        role = select.values[0]
        await tickets_col.update_one({"_id": self.guild.id}, {"$set": {"support_role_id": role.id}}, upsert=True)
        await safe_reply(interaction, f"✅ ตั้งยศทีมงาน Support เป็น **{role.name}** เรียบร้อยค่ะ")

    @discord.ui.button(label="ส่งแผงเปิด Ticket ลงห้องนี้", style=discord.ButtonStyle.success, emoji="🎫", row=1)
    async def spawn_panel(self, interaction: discord.Interaction, btn):
        if not interaction.user.guild_permissions.manage_guild:
            return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Manage Server ถึงจะสร้างแผง Ticket ได้ค่ะ")
        await safe_defer(interaction, ephemeral=True)
        embed = make_embed(
            title="🎫 ศูนย์ช่วยเหลือ & ติดต่อทีมงาน",
            description=(
                "หากพบปัญหา อยากสอบถามข้อมูล หรือต้องการติดต่อแอดมินแบบส่วนตัว\n"
                "กดปุ่ม **🎫 เปิด Ticket** ด้านล่างได้เลยนะคะ น้อน Doro จะสร้างห้องส่วนตัวให้ทันที! ✨"
            ),
            color=THEME_SKY,
            footer="✨ ปุ่มทำงานถาวรแม้บอทรีสตาร์ท",
        )
        panel_view = discord.ui.View(timeout=None)
        panel_view.add_item(
            discord.ui.Button(label="🎫 เปิด Ticket", style=discord.ButtonStyle.primary, custom_id="ticket_open")
        )
        await interaction.channel.send(embed=embed, view=panel_view)
        await interaction.followup.send("✅ ส่งแผง Ticket ลงห้องนี้เรียบร้อยแล้วค่ะ!", ephemeral=True)

    @discord.ui.button(label="ย้อนกลับหน้าแรก", style=discord.ButtonStyle.secondary, emoji="⬅️", row=2)
    async def back(self, interaction: discord.Interaction, btn):
        await safe_defer(interaction)
        await interaction.message.edit(embed=generate_main_menu_embed(self.guild), view=BotControlMenuView(self.guild))


# ==========================================
# 📋 VIEW BUILDERS & REGISTRIES
# ==========================================
async def _build_music_view(guild):
    return generate_main_menu_embed(guild), MusicControlView(guild)


async def _build_soundboard_view(guild):
    embed = make_embed(
        title="🔊 ระบบเสียง Soundboard ของน้อง Doro",
        description="เลือกเสียงเอฟเฟกต์ที่ต้องการปล่อยในห้องเสียงได้เลยค๊าา! ✨\n*(ต้องอยู่ในห้องเสียงเดียวกับบอท และต้องไม่มีเพลงเล่นอยู่)*",
        color=THEME_GOLD,
    )
    return embed, SoundboardView(guild)


async def _build_minigames_view(guild):
    embed = make_embed(
        title="🎮 ศูนย์มินิเกม & ความสนุกของน้อน Doro",
        description=(
            "มาเล่นเกมสนุกๆ สะสมเหรียญ **Doro Coins** 🪙 หรือให้หนูช่วยทำนายดวงกันเถอะ!\n\n"
            "• ✊ **เป่ายิ้งฉุบ** — ชนะได้ `+40` / แพ้ `-20` เหรียญ\n"
            "• 🪙 **โยนเหรียญ** — ลุ้นหัวก้อย `+30` / `-20` เหรียญ\n"
            "• 🎲 **ทอยลูกเต๋า** — ออกดับเบิลรับแจ็คพอต `+80` เหรียญ!\n"
            "• 🔮 **ลูกแก้วทำนายดวง** & 🎯 **สุ่มช่วยตัดสินใจ**"
        ),
        color=THEME_PURPLE,
    )
    return embed, MiniGamesView(guild)


async def _build_economy_view(guild):
    embed = await build_leaderboard_embed(guild, "level")
    return embed, ProfileEconomyView(guild)


async def _build_giveaway_view(guild):
    embed = make_embed(
        title="🎉 ระบบจัดกิจกรรมแจกของ (Giveaway)",
        description=(
            "สร้างกิจกรรมแจกของพร้อมปุ่มกดเข้าร่วมและจับฉลากอัตโนมัติเมื่อหมดเวลา!\n"
            "ข้อมูลเก็บใน MongoDB ถาวร — **ไม่หายแม้บอทรีสตาร์ทบน Render** ✨"
        ),
        color=THEME_PINK,
    )
    return embed, GiveawaySetupView(guild)


async def _build_ticket_view(guild):
    embed = make_embed(
        title="🎫 ระบบ Ticket ติดต่อแอดมิน",
        description=(
            "1. เลือกยศทีมงานที่จะเห็นห้อง Ticket (ไม่บังคับ)\n"
            "2. กดปุ่ม **ส่งแผงเปิด Ticket ลงห้องนี้** เพื่อให้สมาชิกกดเปิดห้องส่วนตัวได้เลยค่ะ"
        ),
        color=THEME_SKY,
    )
    return embed, TicketSetupView(guild)


async def _build_clear_view(guild):
    embed = make_embed(
        title="🧹 จัดการแชท / Slowmode / ล็อกห้อง / Nuke",
        description=(
            "เลือกเครื่องมือจัดการห้องแชทด้านล่างได้เลยค่ะ:\n"
            "• 🧹 **ลบแชท** (5 / 10 / 50 / กำหนดเอง)\n"
            "• 🐢 **Slowmode** & 🔒 **ล็อก/ปลดล็อกห้อง**\n"
            "• 💥 **Nuke**: โคลนห้องใหม่และลบห้องเดิมเพื่อล้างประวัติ 100%"
        ),
        color=THEME_DARK,
    )
    return embed, ClearChannelView(guild)


async def _build_roles_view(guild):
    embed = make_embed(
        title="🛡️ ระบบรับยศอัตโนมัติ & ขอยศพิเศษ",
        description=(
            "เลือกรับ/ถอนยศทั่วไปจากเมนูด้านล่างได้เลยค่ะ *(ระบบกรองยศแอดมินออกอัตโนมัติเพื่อความปลอดภัย)*\n"
            "หรือกด **📝 ส่งคำขอยศพิเศษ** เพื่อส่งเรื่องตรงถึงห้อง Mod-Log ของแอดมินได้เลยน้าา~ ✨"
        ),
        color=THEME_PINK,
    )
    return embed, RequestRoleView(guild)


async def _build_poll_view(guild):
    embed = make_embed(
        title="📊 ระบบสร้างคำถามโพล",
        description="เลือกห้องที่จะปล่อยโพล และกรอกหัวข้อ + ตัวเลือกด้านล่างได้เลยค่ะ (รองรับสูงสุด 12 ตัวเลือก พร้อมปุ่มปิดโพล) ✨",
        color=THEME_PURPLE,
    )
    return embed, AskQuestionView(guild)


async def _build_roblox_view(guild):
    embed = make_embed(
        title="🎮 คลังแสง Private Server Roblox",
        description="เลือกเกมจากเมนูด้านล่างเพื่อรับปุ่มวาร์ปเข้า Private Server ได้เลยค่ะ!\n*(เฉพาะแอดมินที่มีสิทธิ์ Manage Server/Channels เท่านั้นที่เพิ่ม/ลบเกมได้)*",
        color=THEME_SKY,
    )
    roblox_data = await load_roblox_data()
    return embed, RobloxServerView(guild, roblox_data)


async def _build_game_codes_view(guild):
    embed = make_embed(
        title="🎁 ระบบเช็คโค้ดเกม Roblox",
        description="เลือกเกมจากเมนูด้านล่างเลยค่ะ มีปุ่มกดคัดลอกโค้ดแยกทีละปุ่มให้ใช้ง่ายๆ บนมือถือด้วยน้าา~ 🔍",
        color=THEME_PINK,
    )
    return embed, GameCodeView()


async def _build_kick_view(guild):
    embed = make_embed(
        title="⚖️ ระบบโหวตลงมติ (VoteKick)",
        description="เลือกสมาชิกที่ต้องการเปิดโหวตด้านล่าง *(ป้องกันการโหวตบอท/เจ้าของเซิร์ฟ/ทีมงาน และมี cooldown 60 วิ)*",
        color=THEME_CORAL,
    )
    return embed, MemberSelectView(guild)


async def _build_welcome_view(guild):
    cfg = await get_welcome_config(guild.id)
    ch = guild.get_channel(cfg.get("channel_id")) if cfg.get("channel_id") else None
    role = guild.get_role(cfg.get("autorole_id")) if cfg.get("autorole_id") else None
    log_ch = guild.get_channel(cfg.get("modlog_id")) if cfg.get("modlog_id") else None
    lv_on = "🟢 เปิด" if cfg.get("levelup_enabled", True) else "🔴 ปิด"
    embed = make_embed(
        title="👋 ตั้งค่าต้อนรับ, Auto-role & Mod-Log",
        description=(
            f"📢 **ห้องต้อนรับ/บอกลา:** {ch.mention if ch else '*ยังไม่ได้ตั้ง*'}\n"
            f"🎭 **ยศอัตโนมัติ (Auto-role):** {role.mention if role else '*ปิดอยู่*'}\n"
            f"📝 **ห้อง Mod-Log & คำขอยศ:** {log_ch.mention if log_ch else '*ยังไม่ได้ตั้ง*'}\n"
            f"✨ **แจ้งเตือนเลเวลอัป:** {lv_on}\n\n"
            "*(ต้องมีสิทธิ์ Manage Server ถึงจะแก้ไขการตั้งค่านี้ได้)*"
        ),
        color=THEME_MINT,
    )
    return embed, WelcomeConfigView(guild)


async def _build_afk_view(guild):
    embed = make_embed(
        title="😴 ระบบ AFK",
        description="กดปุ่ม **ตั้งสถานะ AFK** เพื่อแจ้งคนที่มาแท็กหาคุณ (และระบบจะปลด AFK ให้อัตโนมัติเมื่อคุณกลับมาพิมพ์แชทค่ะ)",
        color=THEME_DARK,
    )
    return embed, AFKConfigView(guild)


async def _build_sticky_view(guild):
    embed = make_embed(
        title="📌 ข้อความปักหมุด (Sticky Message)",
        description="เลือกห้องและตั้งข้อความที่ต้องการให้ลอยอยู่ล่างสุดของห้องนั้นเสมอ *(มีระบบกันสแปม/Rate-Limit อัตโนมัติ)*",
        color=THEME_SKY,
    )
    return embed, StickyConfigView(guild)


async def _build_analytics_view(guild):
    embed = make_embed(
        title="📈 ศูนย์สถิติและข้อมูลสมาชิก",
        description="เช็คสถิติภาพรวม ทีมงานออนไลน์ ค้นหาคนไร้ยศ หรือแจกยศหมู่ให้คนไร้ยศในคลิกเดียว ✨",
        color=THEME_MINT,
    )
    return embed, MemberAnalyticsView(guild)


async def _build_custom_responses_view(guild):
    embed = make_embed(
        title="💬 ข้อความตอบกลับอัตโนมัติ",
        description="ตั้งคำให้ Doro ตอบกลับอัตโนมัติในเซิร์ฟเวอร์นี้ *(ทำงานผ่าน RAM Cache เร็วทันใจ)*",
        color=THEME_PURPLE,
    )
    return embed, CustomResponseConfigView(guild)


async def _build_info_card_view(guild):
    embed = make_embed(
        title="🪪 การ์ดข้อมูลเซิร์ฟเวอร์และสมาชิก",
        description="เลือกสมาชิกจากเมนูเพื่อดูการ์ดข้อมูลพร้อมเลเวล/เหรียญ หรือกดปุ่มดูข้อมูลเซิร์ฟเวอร์ได้เลยค่ะ ✨",
        color=THEME_SKY,
    )
    return embed, InfoCardView(guild)


async def _build_reminder_view(guild):
    embed = make_embed(
        title="⏰ ระบบตั้งการแจ้งเตือน (Reminders)",
        description="ตั้งเตือนตัวเองในอนาคตผ่าน DM หรือในห้องแชทได้ทันที (เช็คทุก 30 วินาที และไม่หายเมื่อบอทรีสตาร์ท)",
        color=THEME_GOLD,
    )
    return embed, ReminderConfigView(guild)


async def _build_warnings_view(guild):
    embed = make_embed(
        title="⚠️ คำเตือน, Mod-log & Timeout",
        description="เลือกสมาชิกจากเมนูด้านล่างเพื่อ **เพิ่ม/ดู/ลบคำเตือน** หรือ **สั่ง Timeout ชั่วคราว** ได้เลยค่ะ",
        color=THEME_CORAL,
    )
    return embed, WarningConfigView(guild)


async def _build_help_view(guild):
    embed = make_embed(
        title="📘 คู่มือคำสั่งและความสามารถของน้อน Doro ✨",
        description=(
            "**⚡ คำสั่ง Slash Commands (พิมพ์ `/` เพื่อใช้งาน):**\n"
            "• `/menu` — เปิดแผงควบคุม Doro Control Center\n"
            "• `/ask <คำถาม>` — คุยและถามคำถามกับ Doro AI\n"
            "• `/summarize [จำนวน]` — ให้ AI สรุปแชทล่าสุดในห้อง\n"
            "• `/translate <ภาษา> <ข้อความ>` — แปลภาษาอัจฉริยะด้วย AI\n"
            "• `/rank [สมาชิก]` & `/leaderboard` — ดูเลเวล XP & เหรียญ Doro Coin\n"
            "• `/daily` — รับเหรียญประจำวัน + Streak โบนัส\n"
            "• `/poll` • `/remind` • `/giveaway` • `/avatar` • `/ping`\n\n"
            f"{DIVIDER}\n"
            "**✍️ คำสั่งพิมพ์ด่วน (Quick Text Commands):**\n"
            "• `doro เมนู` / `doro menu` — เปิดแผงควบคุม UI\n"
            "• `doro เล่น <ชื่อเพลง/ลิงก์>` — เปิดเพลงหรือเพิ่มลงคิว\n"
            "• `doro afk [เหตุผล]` — ตั้งสถานะไม่อยู่\n"
            "• `doro โค้ด` / `doro เพิ่มโค้ด` / `doro ลบโค้ด` — จัดการโค้ดเกม Roblox\n"
            "• `doro ลบข้อความ <จำนวน>` — ล้างแชทอย่างไว\n"
            "• `doro ให้ยศ` • `doro สร้างปุ่มรับยศ` • `doro sticky <ข้อความ|off>`"
        ),
        color=THEME_PINK,
    )
    return embed, BackToMainOnlyView(guild)


ACTION_REGISTRY = {
    "setup_music": {"label": "🎵 เครื่องเล่นเพลง YouTube", "description": "เปิดเพลง พัก/เล่นต่อ วนเพลง สลับคิว และดูคิวทั้งหมด", "build": _build_music_view},
    "setup_soundboard": {"label": "🔊 ระบบ Soundboard", "description": "ปล่อยเสียงเอฟเฟกต์น่ารักๆ ในห้องเสียง", "build": _build_soundboard_view},
    "setup_minigames": {"label": "🎮 ศูนย์มินิเกม & เสี่ยงดวง", "description": "เป่ายิ้งฉุบ โยนเหรียญ ทอยเต๋า ลูกแก้วทำนายดวง วงล้อสุ่ม", "build": _build_minigames_view},
    "setup_economy": {"label": "💰 เลเวล, เหรียญ & อันดับ", "description": "ดูการ์ดโปรไฟล์ รับเหรียญรายวัน โอนเหรียญ และ Leaderboard", "build": _build_economy_view},
    "setup_giveaway": {"label": "🎉 จัดกิจกรรมแจกของ (Giveaway)", "description": "สร้างกิจกรรมแจกของพร้อมปุ่มเข้าร่วมและจับฉลากอัตโนมัติ", "build": _build_giveaway_view},
    "setup_ticket": {"label": "🎫 ระบบ Ticket ติดต่อแอดมิน", "description": "ตั้งแผงเปิดห้อง Ticket ส่วนตัวสำหรับแจ้งปัญหา", "build": _build_ticket_view},
    "setup_clear": {"label": "🧹 ล้างแชท / Slowmode / ล็อกห้อง / Nuke", "description": "กวาดข้อความ ตั้ง Slowmode ล็อกห้อง หรือรีเซ็ตห้องแชท", "build": _build_clear_view},
    "setup_roles": {"label": "🛡️ รับยศเอง & ขอยศพิเศษ", "description": "เลือกรับยศที่ปลอดภัย หรือส่งคำขอยศพิเศษถึงแอดมิน", "build": _build_roles_view},
    "setup_warnings": {"label": "⚠️ คำเตือน & Timeout", "description": "เพิ่ม/ดู/ลบคำเตือน และสั่ง Timeout สมาชิก", "build": _build_warnings_view},
    "setup_welcome": {"label": "👋 ต้อนรับ, Auto-role & Mod-Log", "description": "ตั้งห้องต้อนรับ แจกยศอัตโนมัติ ห้อง Mod-Log และแจ้งเลเวลอัป", "build": _build_welcome_view},
    "setup_kick": {"label": "⚖️ โหวตลงมติ (VoteKick)", "description": "เปิดโหวตดีดออกจากห้องเสียงหรือเซิร์ฟเวอร์อย่างปลอดภัย", "build": _build_kick_view},
    "setup_afk": {"label": "😴 ระบบ AFK", "description": "ตั้ง/ปลดสถานะไม่อยู่ พร้อมแจ้งคนที่แท็กหา", "build": _build_afk_view},
    "setup_sticky": {"label": "📌 ข้อความปักหมุด (Sticky)", "description": "ปักข้อความให้ลอยอยู่ล่างสุดของห้องเสมอ", "build": _build_sticky_view},
    "setup_custom_responses": {"label": "💬 ตอบกลับอัตโนมัติ", "description": "ตั้ง/ดู/ลบคำตอบกลับอัตโนมัติประจำเซิร์ฟ", "build": _build_custom_responses_view},
    "setup_poll": {"label": "📊 สร้างคำถามโพล", "description": "สร้างโพลนับคะแนนแบบเรียลไทม์พร้อมแถบเปอร์เซ็นต์", "build": _build_poll_view},
    "setup_analytics": {"label": "📈 สถิติสมาชิก & แจกยศคนไร้ยศ", "description": "ดูสถิติเซิร์ฟเวอร์ ทีมงานออนไลน์ และแจกยศหมู่", "build": _build_analytics_view},
    "setup_info_cards": {"label": "🪪 การ์ดข้อมูลเซิร์ฟ/สมาชิก", "description": "ดูรายละเอียดเซิร์ฟเวอร์หรือโปรไฟล์สมาชิก", "build": _build_info_card_view},
    "setup_reminders": {"label": "⏰ ตั้งการแจ้งเตือน", "description": "ตั้งเตือนตัวเองในอนาคตผ่าน DM หรือห้องแชท", "build": _build_reminder_view},
    "roblox_servers": {"label": "🎮 คลัง Private Server Roblox", "description": "รวมลิงก์เซิร์ฟเวอร์วีเกมโปรดของแก๊ง", "build": _build_roblox_view},
    "game_codes": {"label": "🎁 เช็คโค้ดเกม Roblox", "description": "ดูโค้ดล่าสุดพร้อมปุ่มคัดลอกทีละโค้ด", "build": _build_game_codes_view},
    "show_commands": {"label": "📖 คู่มือคำสั่งทั้งหมด", "description": "ดูรายการ Slash Commands และคำสั่งพิมพ์ด่วน", "build": _build_help_view},
}

CATEGORY_REGISTRY = {
    "cat_fun": {
        "label": "🎵 บันเทิง & มินิเกม",
        "description": "เพลง YouTube / Soundboard / มินิเกม / เลเวล & เหรียญ",
        "color": THEME_PURPLE,
        "items": ["setup_music", "setup_soundboard", "setup_minigames", "setup_economy"],
    },
    "cat_community": {
        "label": "🎉 กิจกรรม & คอมมูนิตี้",
        "description": "Giveaway แจกของ / Ticket ติดต่อแอดมิน / โพล / แจ้งเตือน / AFK",
        "color": THEME_PINK,
        "items": ["setup_giveaway", "setup_ticket", "setup_poll", "setup_reminders", "setup_afk"],
    },
    "cat_manage": {
        "label": "🛡️ จัดการเซิร์ฟเวอร์ (Mod)",
        "description": "ล้างแชท / ยศ / คำเตือน & Timeout / ต้อนรับ & Mod-Log / Sticky / โหวตเตะ",
        "color": THEME_CORAL,
        "items": ["setup_clear", "setup_roles", "setup_warnings", "setup_welcome", "setup_sticky", "setup_custom_responses", "setup_kick"],
    },
    "cat_info": {
        "label": "📊 ข้อมูล & สถิติ",
        "description": "สถิติสมาชิก / การ์ดข้อมูลเซิร์ฟและสมาชิก",
        "color": THEME_MINT,
        "items": ["setup_analytics", "setup_info_cards"],
    },
    "cat_roblox": {
        "label": "🎮 โซน Roblox",
        "description": "คลังลิงก์ Private Server และเช็คโค้ดเกม",
        "color": THEME_SKY,
        "items": ["roblox_servers", "game_codes"],
    },
    "cat_help": {
        "label": "📖 คู่มือคำสั่งทั้งหมด",
        "description": "ดูวิธีใช้ Slash Commands และคำสั่งด่วนทั้งหมด",
        "color": THEME_GOLD,
        "items": ["show_commands"],
    },
}


# ==========================================
# ⚙️ CORE EVENTS & PERSISTENT INTERACTION ROUTER
# ==========================================
@bot.event
async def on_ready():
    await bot.change_presence(
        activity=discord.Activity(
            type=discord.ActivityType.listening,
            name="/menu • Doro Bot ✨",
        )
    )
    logger.info(f"Doro Bot is READY as {bot.user} across {len(bot.guilds)} guild(s)!")


@bot.event
async def on_interaction(interaction: discord.Interaction):
    """ตัวดักจับถาวร (Persistent Router) สำหรับปุ่มที่ต้องทำงานต่อได้แม้ Render รีสตาร์ท"""
    if interaction.type != discord.InteractionType.component:
        return
    if interaction.response.is_done():
        return
    custom_id = (interaction.data or {}).get("custom_id", "")
    if not custom_id:
        return

    try:
        if custom_id.startswith("codecopy:"):
            await _send_code_copy_message(interaction, custom_id[len("codecopy:"):])
        elif custom_id.startswith("doro_dyn_join_"):
            role_id_str = custom_id[len("doro_dyn_join_"):]
            if role_id_str.isdigit():
                await handle_dynamic_group_join(interaction, int(role_id_str))
        elif custom_id.startswith("giveaway_join:"):
            await handle_giveaway_join(interaction, custom_id[len("giveaway_join:"):])
        elif custom_id.startswith("giveaway_reroll:"):
            await handle_giveaway_reroll(interaction, custom_id[len("giveaway_reroll:"):])
        elif custom_id == "ticket_open":
            await handle_ticket_open(interaction)
        elif custom_id == "ticket_close":
            await handle_ticket_close(interaction)
        elif custom_id.startswith("rolereq_approve:") or custom_id.startswith("rolereq_deny:"):
            if not interaction.user.guild_permissions.manage_roles:
                return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Manage Roles ถึงจะจัดการคำขอนี้ได้ค่ะ")
            approved = custom_id.startswith("rolereq_approve:")
            uid = int(custom_id.split(":", 1)[1])
            status_text = f"✅ อนุมัติโดย {interaction.user.mention}" if approved else f"❌ ปฏิเสธโดย {interaction.user.mention}"
            embed = interaction.message.embeds[0] if interaction.message.embeds else make_embed("คำขอยศพิเศษ")
            embed.color = THEME_MINT if approved else THEME_CORAL
            embed.add_field(name="📌 สถานะการตรวจสอบ", value=status_text, inline=False)
            await interaction.response.edit_message(embed=embed, view=None)
            member = interaction.guild.get_member(uid) if interaction.guild else None
            if member:
                try:
                    dm_msg = (
                        f"🎉 คำขอยศพิเศษของคุณในเซิร์ฟ **{interaction.guild.name}** ได้รับการอนุมัติแล้วค่ะ! (ตรวจสอบโดย {interaction.user.display_name})"
                        if approved
                        else f"💌 คำขอยศพิเศษของคุณในเซิร์ฟ **{interaction.guild.name}** ยังไม่ผ่านการอนุมัติในครั้งนี้ค่ะ"
                    )
                    await member.send(dm_msg)
                except Exception:
                    pass
    except Exception as e:
        logger.warning(f"on_interaction router error ({custom_id}): {type(e).__name__}: {e}")


@bot.event
async def on_member_join(member: discord.Member):
    cfg = await get_welcome_config(member.guild.id)
    if not cfg:
        return
    channel = member.guild.get_channel(cfg.get("channel_id")) if cfg.get("channel_id") else None
    if channel:
        embed = make_embed(
            title="🎉 ยินดีต้อนรับเพื่อนใหม่เข้าสู่เซิร์ฟเวอร์!",
            description=(
                f"สวัสดีค่าา {member.mention}! ยินดีต้อนรับสู่ **{member.guild.name}** น้าา~ 💕\n"
                f"คุณคือสมาชิกคนที่ **#{member.guild.member_count}** ของพวกเราค่ะ ✨"
            ),
            color=THEME_MINT,
            thumbnail=member.display_avatar.url,
            footer=f"✨ Doro Welcome • ขอให้สนุกใน {member.guild.name} นะคะ",
        )
        try:
            await channel.send(embed=embed)
        except Exception as e:
            logger.warning(f"welcome message failed: {type(e).__name__}: {e}")

    autorole_id = cfg.get("autorole_id")
    if autorole_id:
        role = member.guild.get_role(autorole_id)
        if role and is_safe_self_role(member.guild, role):
            try:
                await member.add_roles(role, reason="Doro Auto-role on join")
            except Exception as e:
                logger.warning(f"autorole failed: {type(e).__name__}: {e}")


@bot.event
async def on_member_remove(member: discord.Member):
    cfg = await get_welcome_config(member.guild.id)
    if not cfg:
        return
    channel = member.guild.get_channel(cfg.get("channel_id")) if cfg.get("channel_id") else None
    if channel:
        embed = make_embed(
            title="💔 มีเพื่อนออกจากเซิร์ฟไปแล้วง้อ...",
            description=f"**{member.display_name}** (`{member}`) ออกจากเซิร์ฟเวอร์ไปแล้วค่ะ ไว้แวะมาเจอกันใหม่น้าา 🥺",
            color=THEME_CORAL,
            thumbnail=member.display_avatar.url,
        )
        try:
            await channel.send(embed=embed)
        except Exception as e:
            logger.warning(f"goodbye message failed: {type(e).__name__}: {e}")


# ==========================================
# 💬 MESSAGE LISTENER (0-DB-QUERY CACHE + XP + QUICK COMMANDS)
# ==========================================
@bot.event
async def on_message(message: discord.Message):
    if message.author.bot:
        return

    msg = message.content.strip()
    lower_msg = msg.lower()
    parts = msg.split()
    guild = message.guild

    # --- 💤 ระบบ AFK (เช็คจาก RAM Cache ไม่ยิง DB) ---
    if lower_msg == "doro afk" or lower_msg.startswith("doro afk "):
        reason = msg[len("doro afk"):].strip() or "ไปทำธุระก่อนน้าา"
        await set_afk(message.author.id, reason)
        await message.channel.send(
            f"💤 ตั้งสถานะ AFK ให้ **{message.author.display_name}** แล้วค่ะ: _{reason}_", delete_after=8
        )
        return

    if message.author.id in afk_cache:
        await clear_afk(message.author.id)
        await message.channel.send(
            f"👋 ยินดีต้อนรับกลับมาค่ะ **{message.author.display_name}** ปลด AFK ให้แล้วน้าา~", delete_after=5
        )

    if message.mentions:
        afk_lines = []
        for m in message.mentions:
            if m.id == message.author.id:
                continue
            reason = afk_cache.get(m.id)
            if reason is not None:
                afk_lines.append(f"💤 **{m.display_name}** กำลัง AFK อยู่ค่ะ: _{reason}_")
        if afk_lines:
            await message.channel.send("\n".join(afk_lines), delete_after=8)

    # --- ⭐ ระบบเก็บ XP อัตโนมัติ (Cooldown 60 วิ/คน เพื่อกันปั๊ม) ---
    if guild and len(msg) >= 3:
        xp_key = (guild.id, message.author.id)
        now_ts = time.monotonic()
        if now_ts - xp_cooldowns.get(xp_key, 0) >= 60:
            xp_cooldowns[xp_key] = now_ts
            try:
                xp_gain = random.randint(15, 25)
                prof, leveled_up = await add_xp_and_coins(guild.id, message.author.id, xp_gain, coin_gain=random.randint(3, 8))
                if leveled_up:
                    cfg = welcome_cache.get(guild.id, {})
                    if cfg.get("levelup_enabled", True):
                        lv_embed = make_embed(
                            title="🎉 LEVEL UP!",
                            description=(
                                f"ยินดีด้วยค่ะ {message.author.mention}! คุณอัปเกรดเป็น **Level {prof['level']}** แล้ว! 🌟\n"
                                f"🪙 โบนัสเลเวลอัป: **+{50 + prof['level'] * 10:,} Doro Coins**"
                            ),
                            color=THEME_GOLD,
                            thumbnail=message.author.display_avatar.url,
                        )
                        await message.channel.send(embed=lv_embed, delete_after=15)
            except Exception as e:
                logger.warning(f"XP update failed: {type(e).__name__}: {e}")

    # --- 💬 ข้อความตอบกลับอัตโนมัติ (จาก RAM Cache) ---
    if lower_msg in default_custom_responses:
        await message.channel.send(default_custom_responses[lower_msg])
        return
    if guild:
        guild_resps = custom_resp_cache.get(guild.id)
        if guild_resps is None:
            guild_resps = await get_custom_responses(guild.id)
        if lower_msg in guild_resps:
            await message.channel.send(guild_resps[lower_msg])
            return

    # --- คำสั่งด้านล่างต้องอยู่ในเซิร์ฟเวอร์ (กัน DM Crash) ---
    if guild:
        # Sticky command
        if lower_msg.startswith("doro sticky "):
            if not message.author.guild_permissions.manage_messages:
                return await message.channel.send("❌ ต้องมีสิทธิ์ Manage Messages ถึงจะตั้ง sticky ได้ค่ะ")
            content = msg[len("doro sticky "):].strip()
            if content.lower() in ("off", "ปิด"):
                old = await delete_sticky(message.channel.id)
                if old:
                    try:
                        old_msg = await message.channel.fetch_message(old["message_id"])
                        await old_msg.delete()
                    except Exception:
                        pass
                return await message.channel.send("📌 ปิดข้อความปักหมุดของห้องนี้แล้วค่ะ", delete_after=5)
            sent = await message.channel.send(f"📌 **ข้อความปักหมุด:**\n{content}")
            await set_sticky(message.channel.id, content, sent.id)
            return

        # Open Main UI Menu
        if any(f"doro {k}" in lower_msg or f"doro{k}" in lower_msg for k in ("เมนู", "menu", "คำสั่งเพลง", "music")):
            try:
                await message.delete()
            except Exception:
                pass
            await message.channel.send(embed=generate_main_menu_embed(guild), view=BotControlMenuView(guild))
            return

        # Multi-role quick UI
        if any(f"doro {k}" in lower_msg or f"doro{k}" in lower_msg for k in ("ให้ยศ", "addrole")):
            if not message.author.guild_permissions.manage_roles:
                return await message.channel.send("❌ ต้องมีสิทธิ์ Manage Roles ค่ะ", delete_after=5)
            try:
                await message.delete()
            except Exception:
                pass
            await message.channel.send(
                embed=make_embed(title="🛡️ ระบบมอบยศกลุ่มอัจฉริยะ", description="เลือกยศและสมาชิกด้านล่างได้เลยค่ะ"),
                view=MultiRoleManagementView(guild),
            )
            return

        # Roblox game codes UI
        if lower_msg in ("doro โค้ด", "doro code", "doro โคด"):
            embed, view = await _build_game_codes_view(guild)
            await message.channel.send(embed=embed, view=view)
            return

        # Add manual code (แก้บั๊ก split index เดิมแล้ว!)
        if lower_msg.startswith("doro เพิ่มโค้ด "):
            if not message.author.guild_permissions.manage_guild:
                return await message.channel.send("❌ ต้องมีสิทธิ์ Manage Server ถึงจะเพิ่มโค้ดได้ค่ะ")
            rest = msg[len("doro เพิ่มโค้ด "):].strip()
            args = rest.split(maxsplit=2)
            if len(args) < 2:
                game_list = ", ".join(f"`{k}`" for k in GAME_CODE_SOURCES)
                return await message.channel.send(
                    f"❌ รูปแบบ: `doro เพิ่มโค้ด <game_key> <โค้ด> [คำอธิบาย]`\nเกมที่มี: {game_list}"
                )
            game_key = args[0].lower()
            code = args[1]
            desc = args[2] if len(args) >= 3 else ""
            if game_key not in GAME_CODE_SOURCES:
                game_list = ", ".join(f"`{k}`" for k in GAME_CODE_SOURCES)
                return await message.channel.send(f"❌ ไม่รู้จักเกม `{game_key}` ค่ะ ใช้ได้แค่: {game_list}")
            await add_manual_code(game_key, code, desc)
            await message.channel.send(f"✅ เพิ่มโค้ด `{code}` ให้เกม `{game_key}` เรียบร้อยค๊าา!")
            return

        # Remove manual code (แก้บั๊ก split index เดิมแล้ว!)
        if lower_msg.startswith("doro ลบโค้ด "):
            if not message.author.guild_permissions.manage_guild:
                return await message.channel.send("❌ ต้องมีสิทธิ์ Manage Server ถึงจะลบโค้ดได้ค่ะ")
            rest = msg[len("doro ลบโค้ด "):].strip()
            args = rest.split(maxsplit=1)
            if len(args) < 2:
                return await message.channel.send("❌ รูปแบบ: `doro ลบโค้ด <game_key> <โค้ด>`")
            game_key, code = args[0].lower(), args[1].strip()
            if await remove_manual_code(game_key, code):
                await message.channel.send(f"🗑️ ลบโค้ด `{code}` ออกจากเกม `{game_key}` แล้วค่ะ")
            else:
                await message.channel.send(f"❌ หาโค้ด `{code}` ในเกม `{game_key}` ไม่เจอค่ะ")
            return

        # Clear messages quick command
        if ("doro ลบข้อความ" in lower_msg or "doro clear" in lower_msg) and len(parts) >= 3:
            if not message.author.guild_permissions.manage_messages:
                return await message.channel.send("❌ ต้องมีสิทธิ์ Manage Messages ค่ะ", delete_after=5)
            try:
                amount = int(parts[2])
            except ValueError:
                return await message.channel.send("❌ รูปแบบ: `doro ลบข้อความ <จำนวน>` ต้องเป็นตัวเลขค่ะ", delete_after=6)
            if amount < 1 or amount > 100:
                return await message.channel.send("❌ กรุณาระบุจำนวนระหว่าง 1-100 ค่ะ", delete_after=6)
            try:
                deleted = await message.channel.purge(limit=amount + 1)
                await message.channel.send(f"🧹 ลบข้อความไปแล้ว **{max(0, len(deleted) - 1)}** ข้อความค่ะ", delete_after=5)
            except discord.Forbidden:
                await message.channel.send("❌ น้อน Doro ไม่มีสิทธิ์ลบข้อความในห้องนี้ค่ะ", delete_after=6)
            return

        # Role panel setup
        if lower_msg == "doro สร้างปุ่มรับยศ":
            if not message.author.guild_permissions.manage_roles:
                return await message.channel.send("❌ ต้องมีสิทธิ์ Manage Roles ค่ะ", delete_after=5)
            try:
                await message.delete()
            except Exception:
                pass
            admin_embed = make_embed(
                title="🛠️ แผงตั้งค่ากล่องรับยศเข้ากลุ่ม (แอดมิน)",
                description="เลือกยศและอิโมจิด้านล่าง จากนั้นกดยืนยันเพื่อสร้างแผงรับยศถาวรได้เลยค่ะ! ✨",
                color=THEME_DARK,
            )
            await message.channel.send(embed=admin_embed, view=RoleSetupAdminView(guild), delete_after=120)
            return

        # Quick play music
        if lower_msg.startswith("doro เล่น ") or lower_msg.startswith("doro play "):
            query = " ".join(parts[2:]).strip()
            if not query:
                return await message.channel.send("❌ โปรดระบุชื่อเพลงหรือลิงก์ให้หนูด้วยค๊าา")
            if not message.author.voice or not message.author.voice.channel:
                return await message.channel.send("❌ คุณพี่ต้องเข้ามาอยู่ในห้องคุยเสียงก่อนสั่งหนูเปิดเพลงนะค๊าา")
            vc = guild.voice_client
            if vc and vc.is_connected() and vc.channel != message.author.voice.channel:
                return await message.channel.send(f"❌ ต้องอยู่ในห้องเสียง **{vc.channel.name}** เดียวกับน้อน Doro ค่ะ")

            searching = await message.channel.send(f"🔍 กำลังค้นหาเพลง **'{query}'** บน YouTube แป๊บน้าา...")
            try:
                info = await extract_song_info(query)
                song_data = {
                    "url": info["url"],
                    "title": info["title"],
                    "webpage_url": info["webpage_url"],
                    "thumbnail": info.get("thumbnail"),
                    "duration": info.get("duration"),
                    "requester": message.author.display_name,
                }
            except Exception as e:
                logger.warning(f"yt_dlp search failed: {type(e).__name__}: {e}")
                return await searching.edit(content="❌ หาเพลงนี้ไม่เจอหรือติดบล็อกจาก YouTube ค่ะ ลองเปลี่ยนคำค้นดูน้าา")

            guild_id = guild.id
            if not vc:
                vc = await message.author.voice.channel.connect()
            music_queues.setdefault(guild_id, [])
            if vc.is_playing() or vc.is_paused():
                music_queues[guild_id].append(song_data)
                await save_music_state(guild_id)
                await searching.edit(content=f"📋 เพิ่มเพลง **{song_data['title']}** เข้าคิว (#{len(music_queues[guild_id])}) เรียบร้อยค่ะ!")
            else:
                current_songs[guild_id] = song_data
                source = discord.FFmpegPCMAudio(song_data["url"], **FFMPEG_OPTIONS)
                vc.play(source, after=lambda e: play_next_song(guild_id, vc, message.channel))
                await save_music_state(guild_id)
                try:
                    await searching.delete()
                except Exception:
                    pass
                await message.channel.send(embed=generate_main_menu_embed(guild), view=MusicControlView(guild))
            return

        # --- 📌 Sticky Message Bump (ใช้ RAM Cache + Lock + Cooldown 3 วิ กัน Rate-Limit!) ---
        sticky = sticky_cache.get(message.channel.id)
        if sticky:
            now_mono = time.monotonic()
            if now_mono - sticky_last_bump.get(message.channel.id, 0) >= 3.0:
                lock = sticky_locks.setdefault(message.channel.id, asyncio.Lock())
                if not lock.locked():
                    async with lock:
                        sticky_last_bump[message.channel.id] = time.monotonic()
                        current_sticky = sticky_cache.get(message.channel.id)
                        if current_sticky:
                            try:
                                old_msg = await message.channel.fetch_message(current_sticky["message_id"])
                                await old_msg.delete()
                            except Exception:
                                pass
                            try:
                                new_msg = await message.channel.send(f"📌 **ข้อความปักหมุด:**\n{current_sticky['content']}")
                                await set_sticky(message.channel.id, current_sticky["content"], new_msg.id)
                            except Exception as e:
                                logger.warning(f"sticky repost failed: {type(e).__name__}: {e}")

    await bot.process_commands(message)


# ==========================================
# ⚡ SLASH COMMANDS (12 คำสั่งใช้งานง่าย)
# ==========================================
@bot.tree.command(name="menu", description="เปิดแผงควบคุมระบบ UI อัจฉริยะของน้อน Doro")
async def slash_menu(interaction: discord.Interaction):
    if not interaction.guild:
        return await safe_reply(interaction, "❌ กรุณาใช้ `/menu` ภายในเซิร์ฟเวอร์ค่ะ")
    await interaction.response.send_message(
        embed=generate_main_menu_embed(interaction.guild),
        view=BotControlMenuView(interaction.guild),
    )


@bot.tree.command(name="ping", description="เช็คสถานะความเร็วบอท, ฐานข้อมูล MongoDB และเวลาออนไลน์")
async def slash_ping(interaction: discord.Interaction):
    await safe_defer(interaction, ephemeral=False)
    ws_ms = round(bot.latency * 1000)
    t0 = time.perf_counter()
    try:
        await db.command("ping")
        db_ms = f"`{round((time.perf_counter() - t0) * 1000)} ms` 🟢"
    except Exception:
        db_ms = "🔴 เชื่อมต่อไม่ได้"

    embed = make_embed(
        title="📡 สถานะการทำงานของ Doro Bot",
        description=(
            f"⚡ **Discord WebSocket:** `{ws_ms} ms`\n"
            f"🍃 **MongoDB Atlas:** {db_ms}\n"
            f"⏱️ **Uptime:** `{format_uptime()}`\n"
            f"🌐 **เซิร์ฟเวอร์ที่ดูแล:** `{len(bot.guilds)}` เซิร์ฟ\n"
            f"🤖 **AI Model:** `{GROQ_MODEL if GROQ_API_KEY else 'ปิดใช้งาน'}`"
        ),
        color=THEME_MINT,
    )
    await interaction.followup.send(embed=embed)


@bot.tree.command(name="ask", description="ถามคำถามหรือคุยกับ Doro AI")
@app_commands.describe(question="คำถามหรือข้อความที่อยากคุยกับ AI")
async def ask_ai(interaction: discord.Interaction, question: str):
    if not GROQ_API_KEY:
        return await safe_reply(interaction, "❌ ยังไม่ได้ตั้งค่า `GROQ_API_KEY` ในระบบค่ะ")
    await interaction.response.defer(thinking=True)
    try:
        answer = await ask_llm(
            question,
            system="คุณคือบอท Discord ชื่อ Doro ตอบคำถามเป็นภาษาไทยอย่างเป็นกันเอง น่ารัก กระชับ เข้าใจง่าย และเป็นประโยชน์",
        ) or "ขอโทษค่ะ Doro คิดคำตอบไม่ออก ลองถามใหม่อีกครั้งนะ"

        if len(answer) <= 3500:
            embed = make_embed(
                title="🤖 Doro AI ตอบคำถาม",
                description=f"**คำถาม:** {question[:300]}\n\n{DIVIDER}\n{answer}",
                color=THEME_PURPLE,
                footer=f"✨ Powered by Groq ({GROQ_MODEL})",
            )
            await interaction.followup.send(embed=embed)
        else:
            chunks = [answer[i:i + 1900] for i in range(0, len(answer), 1900)]
            await interaction.followup.send(f"**คำถาม:** {question}\n\n{chunks[0]}")
            for chunk in chunks[1:]:
                await interaction.followup.send(chunk)
    except Exception as e:
        await interaction.followup.send(f"❌ เกิดข้อผิดพลาดในการเชื่อมต่อ AI: `{e}`")


@bot.tree.command(name="summarize", description="ให้ Doro AI ช่วยสรุปแชทล่าสุดในห้องนี้")
@app_commands.describe(limit="จำนวนข้อความล่าสุดที่จะให้สรุป (5 - 100)")
async def summarize_chat(interaction: discord.Interaction, limit: app_commands.Range[int, 5, 100] = 30):
    if not GROQ_API_KEY:
        return await safe_reply(interaction, "❌ ยังไม่ได้ตั้งค่า `GROQ_API_KEY` ในระบบค่ะ")
    await interaction.response.defer(thinking=True)
    try:
        messages = []
        async for msg in interaction.channel.history(limit=limit):
            if not msg.author.bot and msg.content.strip():
                messages.append(f"{msg.author.display_name}: {msg.content}")
        if not messages:
            return await interaction.followup.send("❌ ไม่พบข้อความแชทของสมาชิกในห้องนี้ให้สรุปค่ะ")
        messages.reverse()
        summary = await ask_llm("ช่วยสรุปบทสนทนาต่อไปนี้เป็นข้อๆ สั้นๆ เข้าใจง่ายเป็นภาษาไทย:\n\n" + "\n".join(messages))
        embed = make_embed(
            title=f"📝 สรุปแชทล่าสุด ({len(messages)} ข้อความ)",
            description=summary[:4000] if summary else "ไม่สามารถสรุปได้",
            color=THEME_SKY,
            footer=f"✨ Summarized by Doro AI ({GROQ_MODEL})",
        )
        await interaction.followup.send(embed=embed)
    except Exception as e:
        await interaction.followup.send(f"❌ ไม่สามารถสรุปแชทได้: `{e}`")


@bot.tree.command(name="translate", description="แปลภาษาด้วย Doro AI อย่างเป็นธรรมชาติ")
@app_commands.describe(target_language="ภาษาปลายทาง เช่น ไทย, อังกฤษ, ญี่ปุ่น, เกาหลี", text="ข้อความที่ต้องการแปล")
async def slash_translate(interaction: discord.Interaction, target_language: str, text: str):
    if not GROQ_API_KEY:
        return await safe_reply(interaction, "❌ ยังไม่ได้ตั้งค่า `GROQ_API_KEY` ในระบบค่ะ")
    await interaction.response.defer(thinking=True)
    try:
        translated = await ask_llm(
            f"แปลข้อความต่อไปนี้เป็นภาษา {target_language} ให้เป็นธรรมชาติที่สุด (ตอบเฉพาะคำแปลเท่านั้น):\n\n{text}",
            system="คุณคือนักแปลภาษามืออาชีพ แปลตรงความหมาย สละสลวย และเป็นธรรมชาติ",
        )
        embed = make_embed(
            title=f"🌐 แปลภาษา → {target_language}",
            description=f"**ต้นฉบับ:**\n> {text[:800]}\n\n**คำแปล:**\n{translated[:3000]}",
            color=THEME_SKY,
        )
        await interaction.followup.send(embed=embed)
    except Exception as e:
        await interaction.followup.send(f"❌ แปลภาษาไม่สำเร็จ: `{e}`")


@bot.tree.command(name="rank", description="ดูการ์ดเลเวล XP และเหรียญ Doro Coin")
@app_commands.describe(member="เลือกสมาชิกที่ต้องการดู (ไม่ใส่ = ดูของตัวเอง)")
async def slash_rank(interaction: discord.Interaction, member: discord.Member | None = None):
    if not interaction.guild:
        return await safe_reply(interaction, "❌ ใช้ได้เฉพาะในเซิร์ฟเวอร์ค่ะ")
    target = member or interaction.user
    prof = await get_profile(interaction.guild.id, target.id)
    await interaction.response.send_message(embed=build_rank_embed(target, prof))


@bot.tree.command(name="leaderboard", description="ดูอันดับเลเวลหรืออันดับเหรียญ Doro Coin ประจำเซิร์ฟ")
@app_commands.describe(category="เลือกดูอันดับตามเลเวลหรือเหรียญ")
@app_commands.choices(category=[
    app_commands.Choice(name="⭐ อันดับเลเวล (XP)", value="level"),
    app_commands.Choice(name="🪙 อันดับเศรษฐี (Doro Coins)", value="coins"),
])
async def slash_leaderboard(interaction: discord.Interaction, category: str = "level"):
    if not interaction.guild:
        return await safe_reply(interaction, "❌ ใช้ได้เฉพาะในเซิร์ฟเวอร์ค่ะ")
    await safe_defer(interaction)
    embed = await build_leaderboard_embed(interaction.guild, sort_by=category)
    await interaction.followup.send(embed=embed)


@bot.tree.command(name="daily", description="รับเหรียญ Doro Coin ประจำวัน พร้อมโบนัส Streak!")
async def slash_daily(interaction: discord.Interaction):
    if not interaction.guild:
        return await safe_reply(interaction, "❌ ใช้ได้เฉพาะในเซิร์ฟเวอร์ค่ะ")
    ok, reward, streak, rem = await claim_daily(interaction.guild.id, interaction.user.id)
    if ok:
        embed = make_embed(
            title="🎁 รับรางวัลรายวันสำเร็จ!",
            description=f"ยินดีด้วยค่ะ {interaction.user.mention}!\nคุณได้รับ **+{reward:,} Doro Coins** 🪙\n🔥 Daily Streak: **{streak} วันติดต่อกัน**",
            color=THEME_MINT,
            thumbnail=interaction.user.display_avatar.url,
        )
        await interaction.response.send_message(embed=embed)
    else:
        hrs, r_sec = divmod(int(rem.total_seconds()), 3600)
        mins = r_sec // 60
        await safe_reply(interaction, f"⏳ คุณรับรางวัลรายวันไปแล้วค่ะ กลับมารับใหม่ในอีก **{hrs} ชม. {mins} นาที** น้าา")


@bot.tree.command(name="avatar", description="ดูรูปโปรไฟล์ขนาดใหญ่ของสมาชิก")
@app_commands.describe(member="เลือกสมาชิก (ไม่ใส่ = ของตัวเอง)")
async def slash_avatar(interaction: discord.Interaction, member: discord.Member | None = None):
    target = member or interaction.user
    url = target.display_avatar.with_size(1024).url
    embed = make_embed(
        title=f"🖼️ รูปโปรไฟล์ของ {target.display_name}",
        description=f"[🔗 เปิดรูปขนาดเต็ม]({url})",
        color=THEME_PINK,
        image=url,
    )
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="poll", description="สร้างโพลโหวตอย่างรวดเร็ว")
@app_commands.describe(question="หัวข้อคำถามโพล", choices="ตัวเลือก คั่นด้วยเครื่องหมายจุลภาค (,) เช่น พิซซ่า, ชาบู, ซูชิ")
async def slash_poll(interaction: discord.Interaction, question: str, choices: str):
    opts = [c.strip() for c in choices.split(",") if c.strip()]
    if len(opts) < 2:
        return await safe_reply(interaction, "❌ กรุณาใส่ตัวเลือกอย่างน้อย 2 ข้อ คั่นด้วย `,` ค่ะ")
    view = VoteView(question.strip(), opts[:12], creator_id=interaction.user.id)
    await interaction.response.send_message(embed=view.create_embed(), view=view)


@bot.tree.command(name="remind", description="ตั้งการแจ้งเตือนด่วน")
@app_commands.describe(time_str="เวลา เช่น 10m, 2h, 1d30m", message="ข้อความที่จะให้เตือน", dm="ส่งทาง DM หรือไม่")
async def slash_remind(interaction: discord.Interaction, time_str: str, message: str, dm: bool = False):
    delta = parse_duration(time_str)
    if not delta:
        return await safe_reply(interaction, "❌ รูปแบบเวลาไม่ถูกต้อง ลองเช่น `10m`, `2h`, `1d30m` ค่ะ")
    remind_at = utc_now() + delta
    await create_reminder(
        user_id=interaction.user.id,
        channel_id=None if dm else interaction.channel.id,
        guild_id=interaction.guild.id if interaction.guild else None,
        remind_at=remind_at,
        content=message.strip(),
    )
    where = "ทาง DM" if dm else f"ในห้อง {interaction.channel.mention}"
    await safe_reply(
        interaction,
        f"⏰ ตั้งการแจ้งเตือนแล้วค่ะ! หนูจะเตือน{where} {discord.utils.format_dt(remind_at, style='R')} น้าา",
    )


@bot.tree.command(name="giveaway", description="สร้างกิจกรรมแจกของ (เฉพาะแอดมิน)")
@app_commands.describe(prize="ชื่อของรางวัล", duration="ระยะเวลา เช่น 10m, 2h, 1d", winners="จำนวนผู้โชคดี (1-20)")
async def slash_giveaway(
    interaction: discord.Interaction,
    prize: str,
    duration: str,
    winners: app_commands.Range[int, 1, 20] = 1,
):
    if not interaction.guild or not interaction.user.guild_permissions.manage_guild:
        return await safe_reply(interaction, "❌ ต้องมีสิทธิ์ Manage Server ถึงจะสร้าง Giveaway ได้ค่ะ")
    delta = parse_duration(duration)
    if not delta or delta < timedelta(seconds=30):
        return await safe_reply(interaction, "❌ รูปแบบเวลาไม่ถูกต้อง (ขั้นต่ำ 30 วินาที เช่น `10m`, `2h`, `1d`)")
    await safe_defer(interaction, ephemeral=True)
    await create_giveaway_in_channel(interaction.channel, interaction.user, prize.strip(), delta, winners)
    await interaction.followup.send(f"🎉 สร้าง Giveaway รางวัล **{prize}** เรียบร้อยแล้วค๊าา!", ephemeral=True)


# ==========================================
# 🚀 LAUNCH SERVER & BOT
# ==========================================
if __name__ == "__main__":
    server_on()
    bot.run(DISCORD_TOKEN)
