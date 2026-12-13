import itertools
import re
import io
import json
import copy
import base64
import random
import time
import datetime
import os
import shutil
import asyncio
import threading
import logging
import html
import urllib.parse
from contextlib import asynccontextmanager
import httpx
from http.server import HTTPServer, BaseHTTPRequestHandler
from PIL import Image

from telegram import (
    Update,
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReactionTypeEmoji,
)
from telegram.constants import ChatAction
from telegram.error import NetworkError, TimedOut, Conflict, TelegramError
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

from config import (
    TELEGRAM_TOKEN,
    GEMINI_KEYS,
    MODEL_NAME,
    MODEL_SMART,
    MODEL_LITE,
    OWNER_ID,
    ROLE_OWNER_ID,
)
from errors import (
    QUOTA_ERROR,
    NO_KEY_ERROR,
    REGION_ERROR,
    SERVER_ERROR,
    UNKNOWN_ERROR,
)
from memory import (
    supabase,
    USER_MEMORY,
    USER_PROFILE,
    clear_user_memory,
    get_profile,
    save_memory,
    get_memory,
    get_visual_memory,
    save_visual_memory,
    clear_visual_memory,
)
from characters import (
    get_characters,
    add_character,
    save_character_list,
    remove_character,
    set_active_character,
    get_active_character,
    add_character_change,
    get_character_changes,
    clear_character_temporary_changes,
    remove_character_change,
    save_characters,
    load_characters,
)
from npcs_system import (
    ACTIVE_SCENE_NPCS,
    generate_npc_scene_response,
    format_npc_post_full_message,
    build_npc_registry_view,
    load_npcs_db,
    save_npcs_db,
    build_family_bonds_view,
    handle_family_callback,
    handle_family_text_state,
    handle_npc_registry_callback,
    handle_npc_text_state,
)
from ekaterina import PERSONALITY

from ai_helpers import (
    generate_gemini_text_safe,
    parse_json_from_gemini,
    ask_gemini_with_web_search,
)
from lore_system import (
    resolve_lore_chat_id,
    load_world_lore,
    save_world_lore,
    ensure_canon_initialized,
    add_world_lore_entry,
    get_world_lore_for_prompt,
    load_char_lore_db,
    save_char_lore_db,
    ensure_char_lore_id,
    get_or_create_char_lore_entry,
    process_wounds_healing,
    assess_and_add_wound,
    get_katya_ic_opinion_text,
    get_katya_relationship_gossip,
    initialize_character_lore_from_sheet,
    compute_char_metrics,
    get_katya_character_opinion_text,
    classify_and_split_group_message,
    detect_rp_character_for_user,
    record_unmatched_rp_post,
    check_rp_identity_mismatch,
    append_group_rp_message,
    append_group_flood_message,
    compress_personal_memory,
    compress_flood_memory,
    compress_rp_and_extract_lore,
    apply_add_to_lore,
    apply_admin_world_lore_edit,
    apply_admin_char_lore_edit,
    get_lore_root_markup,
    build_world_lore_view,
    search_world_lore_text,
    build_char_lore_list_view,
    find_char_by_lore_id,
    build_char_lore_card_view,
    build_pair_relation_card_view,
    transfer_character_and_lore,
    is_scene_query,
    generate_scene_summary,
    touch_pending_duel_activity,
    maybe_detect_rp_duel,
    cleanup_expired_pending_duels,
    is_rollback_trigger,
    execute_rp_rollback,
    format_rel_delta_footer,
    is_recent_rp_continuation,
    update_group_rp_message,
    update_group_flood_message,
    sync_char_sheet_to_lore,
    build_public_rumors_digest,
    is_scene_rollback_trigger,
    collect_scene_rollback_targets,
    execute_scene_rollback,
    MISMATCH_COOLDOWN,
    PENDING_AUTO_DUELS,
    PENDING_ROLLBACKS,
    RECENT_UNMATCHED_RP,
    
)
from businesses_ui import (
    CITY_BUSINESSES,
    load_businesses,
    save_businesses,
    get_business_index_by_query,
    generate_business_assortment,
    maybe_add_business_rumor,
    send_or_show_business_card,
    handle_business_callback,
    handle_business_text_state,
    handle_business_photo_state,
)

REPORT_DEVELOPER_ID = 727703718
OWNER_IDS = {OWNER_ID, ROLE_OWNER_ID}
BASE_ADMIN_IDS = [OWNER_ID, ROLE_OWNER_ID, 727703718, 5714213307]
ADMIN_IDS = list(BASE_ADMIN_IDS)
BACKGROUND_TASKS = set()
_CHAT_LOCKS = {}
ACTIVE_CHARACTER = {}


async def send_long_html(message, text_html, reply_markup=None):
    if len(text_html) <= 3800:
        try:
            await message.reply_text(text_html, reply_markup=reply_markup, parse_mode="HTML")
            return
        except Exception:
            pass

    raw_content = text_html
    if raw_content.startswith("<blockquote expandable>") and raw_content.endswith("</blockquote>"):
        raw_content = raw_content[len("<blockquote expandable>"): -len("</blockquote>")]

    limit = 3500
    chunks = [raw_content[i:i + limit] for i in range(0, len(raw_content), limit)]
    for idx_c, chunk in enumerate(chunks):
        formatted_chunk = f"<blockquote expandable>{chunk}</blockquote>"
        kb = reply_markup if idx_c == len(chunks) - 1 else None
        try:
            await message.reply_text(formatted_chunk, reply_markup=kb, parse_mode="HTML")
        except Exception:
            try:
                await message.get_bot().send_message(chat_id=message.chat_id, text=formatted_chunk, reply_markup=kb, parse_mode="HTML")
            except Exception as e:
                print("Ошибка отправки чанка HTML:", e)


@asynccontextmanager
async def get_chat_lock(chat_id):
    yield


# ==========================
# Фоновый веб-сервер для Render (Health Check & Anti-Sleep)
# ==========================

class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header('Content-type', 'text/plain; charset=utf-8')
        self.end_headers()
        self.wfile.write(b"Ekaterina Bot is alive and well!")

    def log_message(self, format, *args):
        pass


def run_health_server():
    port = int(os.environ.get("PORT", 8080))
    server = HTTPServer(("0.0.0.0", port), HealthCheckHandler)
    print(f"Фоновый веб-сервер для Render запущен на порту {port}")
    server.serve_forever()


# ==========================
# Правила ролевой и базовый лор
# ==========================

with open("rules.txt", "r", encoding="utf-8") as file:
    RULES = file.read()
with open("relationship_rules.txt", "r", encoding="utf-8") as file:
    RELATIONSHIP_RULES = file.read()
with open("lore.txt", "r", encoding="utf-8") as file:
    LORE = file.read()

TRIGGERS = [
    "катя",
    "катюша",
    "кать",
    "екатерина",
]

print("Найдено Gemini ключей:", len(GEMINI_KEYS))
print("Используемые модели -> Умная:", MODEL_SMART, "| Лёгкая:", MODEL_LITE)

if not GEMINI_KEYS:
    raise Exception("Нет Gemini ключей")

PERSISTENT_DIR = '/data' if os.path.exists('/data') else ('data' if os.path.exists('data') else '.')
_KV_CACHE = {}


def _kv_load(key, default_factory, local_file=None):
    if key in _KV_CACHE:
        return copy.deepcopy(_KV_CACHE[key])

    if supabase:
        try:
            res = supabase.table("bot_kv").select("data").eq("key", key).execute()
            if res.data and len(res.data) > 0:
                val = res.data[0].get("data")
                _KV_CACHE[key] = val
                return copy.deepcopy(val)
        except Exception as e:
            print(f"Ошибка загрузки {key} из Supabase:", e)

    if local_file and os.path.exists(local_file):
        try:
            with open(local_file, "r", encoding="utf-8") as f:
                val = json.load(f)
            _kv_save(key, val, local_file)
            return copy.deepcopy(val)
        except Exception as e:
            print(f"Ошибка миграции {local_file}:", e)

    val = default_factory()
    _KV_CACHE[key] = copy.deepcopy(val)
    return val


def _kv_save(key, data, local_file=None):
    _KV_CACHE[key] = copy.deepcopy(data)
    if supabase:
        try:
            supabase.table("bot_kv").upsert({"key": key, "data": data}).execute()
        except Exception as e:
            print(f"Ошибка сохранения {key} в Supabase:", e)

    if local_file:
        try:
            with open(local_file, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception:
            pass


# ==========================
# Статус «печатает...», автоудаление и двойные сообщения
# ==========================

@asynccontextmanager
async def keep_typing(bot, chat_id):
    """Показывает в чате статус «печатает...» на всё время генерации ответа."""
    stop_event = asyncio.Event()

    async def _typing_loop():
        while not stop_event.is_set():
            try:
                await bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
            except Exception:
                pass
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=4.0)
            except asyncio.TimeoutError:
                continue

    task = asyncio.create_task(_typing_loop())
    try:
        yield
    finally:
        stop_event.set()
        try:
            await task
        except Exception:
            pass


def schedule_auto_delete(bot, chat_id, message_id, delay=20):
    """Удаляет короткое уведомление через `delay` секунд."""
    async def _worker():
        await asyncio.sleep(delay)
        try:
            await bot.delete_message(chat_id=chat_id, message_id=message_id)
        except Exception:
            pass

    t = asyncio.create_task(_worker())
    BACKGROUND_TASKS.add(t)
    t.add_done_callback(BACKGROUND_TASKS.discard)


_PIPE_SEP_RE = re.compile(r'(?:«\s*)?(?:\\?[|¦│｜]\s*){2,}(?:\s*»)?')


def clean_katya_reply_text(raw_answer):
    if not raw_answer:
        return ""
    ans = str(raw_answer).strip()
    ans = re.sub(r'^(?:Answering in-character|Thinking Process|I will answer|Here is the response)[^\n]*\n*', '', ans, flags=re.IGNORECASE).strip()
    ans = re.sub(r'^\*?\((?:answering|in-character)[^)]*\)\*?\s*', '', ans, flags=re.IGNORECASE).strip()
    ans = _PIPE_SEP_RE.sub(' ||| ', ans)
    ans = re.sub(r'^//+\s*(?:\n+|\|\|\|\s*)+', '// ', ans)
    ans = re.sub(r'^//+\s*', '// ', ans)
    if not ans.startswith("//"):
        ans = "// " + ans
    if "|||" in ans:
        segs = [re.sub(r'^//+\s*', '', s).strip() for s in ans.split("|||")]
        segs = [s for s in segs if re.search(r'[а-яА-ЯёЁa-zA-Z0-9]', s)]
        if not segs:
            return "// *Изящным жестом поправляет веер.*"
        ans = "// " + " ||| ".join(segs)
    return ans


async def send_katya_split_reply(update_msg, bot, chat_id, answer, allow_split=True, suffix=""):
    """Отправляет ответ Кати (делит на 2 живых сообщения по |||, оба с //, без пустых //) и добавляет плашку отношений."""
    if not answer:
        return

    answer = _PIPE_SEP_RE.sub(" ||| ", str(answer))
    full_text = f"{answer}{suffix}" if suffix else answer

    if not allow_split or "|||" not in answer or "<blockquote" in answer.lower() or len(full_text) > 3800:
        clean_single = re.sub(r'\s*\|\|\|\s*', '\n\n', full_text).strip()
        if len(clean_single) > 4000:
            await send_long_html(update_msg, clean_single)
        else:
            try:
                await update_msg.reply_text(clean_single, parse_mode="HTML")
            except Exception:
                await update_msg.reply_text(clean_single)
        return

    has_rp_prefix = answer.lstrip().startswith("//")
    raw_parts = [re.sub(r'^//+\s*', '', p).strip() for p in answer.split("|||")]
    parts = [p for p in raw_parts if re.search(r'[а-яА-ЯёЁa-zA-Z0-9]', p)]

    if len(parts) > 2:
        parts = [parts[0], "\n\n".join(parts[1:])]

    if not parts:
        return

    if len(parts) == 1:
        single_out = f"// {parts[0]}" if has_rp_prefix else parts[0]
        if suffix:
            single_out += suffix
        try:
            await update_msg.reply_text(single_out, parse_mode="HTML")
        except Exception:
            await update_msg.reply_text(single_out)
        return

    for idx, body in enumerate(parts):
        part = f"// {body}" if has_rp_prefix else body
        if idx == len(parts) - 1 and suffix:
            part = f"{part}{suffix}"

        if idx == 0:
            try:
                await update_msg.reply_text(part, parse_mode="HTML")
            except Exception:
                await update_msg.reply_text(part)
        else:
            try:
                await bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
                await asyncio.sleep(0.8)
            except Exception:
                pass
            try:
                await bot.send_message(chat_id=chat_id, text=part, parse_mode="HTML")
            except Exception:
                await bot.send_message(chat_id=chat_id, text=part)


# ==========================
# Управление динамическими администраторами
# ==========================

ADMINS_FILE_NAME = "admins.json"
ADMINS_FILE = os.path.join(PERSISTENT_DIR, ADMINS_FILE_NAME)
DYNAMIC_ADMIN_IDS = []


def load_admins():
    global DYNAMIC_ADMIN_IDS, ADMIN_IDS
    loaded = _kv_load("admins", list, ADMINS_FILE)
    DYNAMIC_ADMIN_IDS = [int(x) for x in loaded] if isinstance(loaded, list) else []
    ADMIN_IDS = list(dict.fromkeys(BASE_ADMIN_IDS + DYNAMIC_ADMIN_IDS))


def save_admins():
    global ADMIN_IDS
    ADMIN_IDS = list(dict.fromkeys(BASE_ADMIN_IDS + DYNAMIC_ADMIN_IDS))
    _kv_save("admins", DYNAMIC_ADMIN_IDS, ADMINS_FILE)


def is_admin(tg_user_id):
    return int(tg_user_id) in ADMIN_IDS


def is_owner(tg_user_id):
    return int(tg_user_id) in OWNER_IDS


load_admins()


# ==========================
# Статусы, даты и сезон
# ==========================

def normalize_status_category(cat_str):
    if not cat_str:
        return "temporary"
    c = str(cat_str).lower().strip()
    if c in ["rumor", "rumors", "слух", "слухи", "сплетня", "сплетни"]:
        return "rumors"
    elif c in ["tragedy", "tragedies", "трагедия", "трагедии"]:
        return "tragedies"
    elif c in ["permanent", "постоянный", "постоянные", "perm"]:
        return "permanent"
    elif c in ["achievement", "achievements", "достижение", "достижения"]:
        return "achievements"
    else:
        return "temporary"


RUMOR_MAX_AGE_SECONDS = 7 * 86400
MAX_ACTIVE_RUMORS = 5


def clean_expired_statuses_and_rumors(char):
    if not char or not isinstance(char, dict):
        return char

    if "changes" not in char or not isinstance(char["changes"], dict):
        char["changes"] = {"permanent": [], "temporary": [], "achievements": [], "tragedies": [], "rumors": []}

    changes = char["changes"]
    status_times = char.setdefault("status_times", {})
    archived_rumors = changes.setdefault("archived_rumors", [])

    now = time.time()
    rumors = changes.get("rumors", [])
    valid_rumors = []

    for r in rumors:
        r_time = status_times.get(r)
        if r_time and (now - r_time > RUMOR_MAX_AGE_SECONDS):
            archived_rumors.append(f"{r} (забыт обществом)")
            status_times.pop(r, None)
            continue
        valid_rumors.append(r)

    if len(valid_rumors) > MAX_ACTIVE_RUMORS:
        excess = valid_rumors[:-MAX_ACTIVE_RUMORS]
        valid_rumors = valid_rumors[-MAX_ACTIVE_RUMORS:]
        for ex in excess:
            archived_rumors.append(f"{ex} (ушел в архив)")
            status_times.pop(ex, None)

    changes["rumors"] = valid_rumors
    if len(archived_rumors) > 10:
        changes["archived_rumors"] = archived_rumors[-10:]

    return char


def get_msk_now():
    return datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=3)))


def get_current_season_info():
    now = get_msk_now()
    month = now.month
    day = now.day
    weekday_idx = now.weekday()
    time_str = now.strftime("%H:%M")

    hour = now.hour
    if 5 <= hour < 12:
        time_of_day = "утро"
    elif 12 <= hour < 17:
        time_of_day = "день"
    elif 17 <= hour < 23:
        time_of_day = "вечер"
    else:
        time_of_day = "ночь"

    weekdays_ru = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"]
    months_genitive_ru = [
        "", "января", "февраля", "марта", "апреля", "мая", "июня",
        "июля", "августа", "сентября", "октября", "ноября", "декабря"
    ]

    weekday_str = weekdays_ru[weekday_idx]
    month_str = months_genitive_ru[month]

    if month in [12, 1, 2]:
        season = "Зима"
        phase = "начало" if month == 12 else ("середина" if month == 1 else "конец")
    elif month in [3, 4, 5]:
        season = "Весна"
        phase = "начало" if month == 3 else ("середина" if month == 4 else "конец")
    elif month in [6, 7, 8]:
        season = "Лето"
        phase = "начало" if month == 6 else ("середина" if month == 7 else "конец")
    else:
        season = "Осень"
        phase = "начало" if month == 9 else ("середина" if month == 10 else "конец")

    return f"{weekday_str}, {day} {month_str} 1838 года, {time_str} МСК ({time_of_day}, {season}, {phase} сезона)"


# ==========================
# СИСТЕМА ЖИВЫХ И УСТОЙЧИВЫХ ОТНОШЕНИЙ С ЕКАТЕРИНОЙ II
# ==========================

def ensure_katya_relationship(char, tg_user_id=None):
    if not char or not isinstance(char, dict):
        return None
    rel = char.get("katya_relationship")
    if not isinstance(rel, dict):
        rel = {}
    default_imp = "Императрица пока лишь присматривается к вам и оценивает ваши манеры при петербургском дворе."
    rel.setdefault("affection", 0)
    rel.setdefault("respect", 0)
    rel.setdefault("trust", 0)
    rel.setdefault("grudge", 0)
    rel.setdefault("active_grudge", "")
    rel.setdefault("traits", [])
    rel.setdefault("memories", [])
    rel.setdefault("impression", default_imp)
    rel.setdefault("last_decay_date", "")

    if tg_user_id is not None and not rel.get("owner_preset_applied"):
        uid_int = int(tg_user_id)
        if uid_int == OWNER_ID:
            rel["affection"] = max(int(rel["affection"]), 85)
            rel["respect"] = max(int(rel["respect"]), 85)
            rel["trust"] = max(int(rel["trust"]), 85)
            rel["grudge"] = 0
            rel["active_grudge"] = ""
            for tr in ["создательница", "дозволено на «ты»"]:
                if tr not in rel["traits"]:
                    rel["traits"].append(tr)
            if not rel.get("impression") or rel["impression"] == default_imp:
                rel["impression"] = (
                    "Моя дорогая создательница и самый близкий человек при дворе. "
                    "Я бесконечно люблю и уважаю её, полностью ей доверяю и всегда позволяю обращаться ко мне на «ты»."
                )
            if not rel.get("memories"):
                rel["memories"].append("[При дворе] Особая связь: создательница любима и глубоко уважаема, ей дозволено быть на «ты».")
            rel["owner_preset_applied"] = True
        elif uid_int == ROLE_OWNER_ID:
            rel["affection"] = max(int(rel["affection"]), 85)
            rel["respect"] = max(int(rel["respect"]), 80)
            rel["trust"] = max(int(rel["trust"]), 80)
            rel["grudge"] = 0
            rel["active_grudge"] = ""
            for tr in ["любимый внук", "дозволено на «ты»"]:
                if tr not in rel["traits"]:
                    rel["traits"].append(tr)
            if not rel.get("impression") or rel["impression"] == default_imp:
                rel["impression"] = (
                    "Мой дорогой внук, цесаревич Романов Пик Рудольфович II. "
                    "К нему я питаю искреннюю любовь, гордость и глубокое уважение — ему дозволено говорить со мной на «ты» без лишнего официоза."
                )
            if not rel.get("memories"):
                rel["memories"].append("[При дворе] Родная кровь: цесаревич Пик — любимый внук Императрицы, ему дозволено обращаться на «ты».")
            rel["owner_preset_applied"] = True

    today_str = get_msk_now().strftime("%Y-%m-%d")
    if rel.get("last_decay_date") != today_str:
        if rel["grudge"] > 0 and rel.get("last_decay_date"):
            rel["grudge"] = max(0, int(rel["grudge"]) - 5)
            if rel["grudge"] == 0:
                rel["active_grudge"] = ""
        rel["last_decay_date"] = today_str

    char["katya_relationship"] = rel
    return rel


def reset_katya_relationship(char, tg_user_id=None):
    if not char or not isinstance(char, dict):
        return
    char.pop("katya_relationship", None)
    ensure_katya_relationship(char, tg_user_id=tg_user_id)


def get_relationship_stage_label(rel):
    aff = rel.get("affection", 0)
    resp = rel.get("respect", 0)
    tr = rel.get("trust", 0)
    gr = rel.get("grudge", 0)

    if gr >= 60:
        return "⚡ Глубокая обида и царский гнев"
    if gr >= 30:
        return "❄️ Холодная обида и настороженность"

    avg = (aff * 0.45) + (resp * 0.35) + (tr * 0.20)
    if avg >= 65 and tr >= 40:
        return "👑 Особый фавор Императрицы"
    if avg >= 40:
        return "🌹 Тёплая благосклонность"
    if avg >= 15:
        if resp >= 25 and aff < 10:
            return "🎖️ Сдержанное уважение"
        return "✨ Приятное расположение"
    if avg > -15:
        if resp >= 30 and aff <= -15:
            return "⚔️ Холодное уважение к достойному оппоненту"
        if aff >= 20 and resp <= -15:
            return "🦋 Снисходительная симпатия"
        return "⚖️ Светский нейтралитет (присматривается)"
    if avg > -45:
        return "😒 Прохладная неприязнь"
    return "🧊 Ледяное презрение двора"


def _clamp_val(val, min_v, max_v):
    return max(min_v, min(max_v, int(val)))


def apply_relationship_update(
    char,
    aff_d=0,
    resp_d=0,
    tr_d=0,
    gr_d=0,
    active_grudge=None,
    clear_grudge=False,
    new_trait=None,
    memory_event=None,
    impression=None,
    is_owner_target=False
):
    """Применяет честные дельты без обнуления на *0.35. Возвращает словарь фактических дельт."""
    actual = {"aff": 0, "resp": 0, "tr": 0, "gr": 0}
    if not char:
        return actual
    rel = ensure_katya_relationship(char)

    if is_owner_target:
        if gr_d > 0: gr_d = 0
        if aff_d < 0: aff_d = 0
        if resp_d < 0: resp_d = 0
        active_grudge = None

    aff_d = _clamp_val(aff_d, -6, 6)
    resp_d = _clamp_val(resp_d, -6, 6)
    tr_d = _clamp_val(tr_d, -5, 5)
    gr_d = _clamp_val(gr_d, -25, 10)

    if rel["grudge"] > 0 and gr_d <= 0 and aff_d >= 0 and resp_d >= 0:
        rel["grudge"] = max(0, rel["grudge"] - 2)
        if rel["grudge"] == 0:
            rel["active_grudge"] = ""

    if rel["grudge"] >= 25 and gr_d >= 0 and not clear_grudge:
        if aff_d > 0: aff_d = 0
        if tr_d > 0: tr_d = 0

    if aff_d:
        old_v = rel["affection"]
        rel["affection"] = _clamp_val(old_v + aff_d, -100, 100)
        actual["aff"] = rel["affection"] - old_v
    if resp_d:
        old_v = rel["respect"]
        rel["respect"] = _clamp_val(old_v + resp_d, -100, 100)
        actual["resp"] = rel["respect"] - old_v
    if tr_d:
        old_v = rel["trust"]
        rel["trust"] = _clamp_val(old_v + tr_d, -100, 100)
        actual["tr"] = rel["trust"] - old_v
    if gr_d:
        old_v = rel["grudge"]
        rel["grudge"] = _clamp_val(old_v + gr_d, 0, 100)
        actual["gr"] = rel["grudge"] - old_v

    if clear_grudge or rel["grudge"] == 0:
        rel["grudge"] = 0
        rel["active_grudge"] = ""

    if active_grudge and isinstance(active_grudge, str) and active_grudge.strip() and not is_owner_target:
        rel["active_grudge"] = active_grudge.strip()[:200]

    if new_trait and isinstance(new_trait, str):
        nt = new_trait.strip().lower()[:60]
        if nt and nt not in rel["traits"]:
            rel["traits"].append(nt)
            if len(rel["traits"]) > 6:
                rel["traits"] = rel["traits"][-6:]

    if memory_event and isinstance(memory_event, str):
        me = memory_event.strip()[:200]
        if me:
            date_tag = get_msk_now().strftime("%d.%m")
            entry = f"[{date_tag}] {me}"
            if not rel["memories"] or rel["memories"][-1] != entry:
                rel["memories"].append(entry)
                if len(rel["memories"]) > 10:
                    rel["memories"] = rel["memories"][-10:]

    if impression and isinstance(impression, str) and impression.strip():
        rel["impression"] = impression.strip()[:650]

    char["katya_relationship"] = rel
    return actual


def format_katya_relationship_block(char, include_char_header=False, tg_user_id=None):
    rel = ensure_katya_relationship(char, tg_user_id=tg_user_id)
    stage = get_relationship_stage_label(rel)
    c_name = html.escape(str(char.get("name", "Безымянный")))

    def _fmt_signed(v):
        return f"+{v}" if v > 0 else str(v)

    header = ""
    if include_char_header:
        header += f"👤 <b>{c_name}</b> — "
    header += f"👑 <b>Отношение Екатерины II:</b> <i>{stage}</i>\n"

    traits_str = ", ".join(html.escape(t) for t in rel.get("traits", [])) if rel.get("traits") else "пока присматривается"
    impression_str = html.escape(rel.get("impression") or "—")

    body = (
        f"❤️ Симпатия: <b>{_fmt_signed(rel['affection'])}</b> | "
        f"👑 Уважение: <b>{_fmt_signed(rel['respect'])}</b>\n"
        f"🔐 Доверие: <b>{_fmt_signed(rel['trust'])}</b> | "
        f"⚡ Обида: <b>{rel['grudge']}/100</b>\n"
        f"🎭 <b>Какой она вас видит:</b> <i>{traits_str}</i>\n"
    )

    if rel.get("grudge", 0) > 0 and rel.get("active_grudge"):
        body += f"💢 <b>Причина обиды:</b> {html.escape(rel['active_grudge'])}\n"

    body += (
        f"│────────✤────────│\n"
        f"💭 <b>Впечатление Императрицы:</b>\n"
        f"<i>{impression_str}</i>\n"
    )

    memories = rel.get("memories", [])
    if memories:
        mem_lines = "\n".join(f"• {html.escape(m)}" for m in memories[-6:])
        body += f"\n📜 <b>Памятные эпизоды и слова:</b>\n{mem_lines}\n"
    else:
        body += "\n📜 <b>Памятные эпизоды:</b> пока не накопились — пообщайтесь с Екатериной или проявите себя при дворе."

    return f"{header}<blockquote expandable>{body}</blockquote>"


def get_katya_relationship_prompt_context(char, tg_user_id=None):
    if not char:
        return ""
    rel = ensure_katya_relationship(char, tg_user_id=tg_user_id)
    stage = get_relationship_stage_label(rel)
    mem_text = "\n".join(f"  - {m}" for m in rel.get("memories", [])[-5:]) if rel.get("memories") else "  - Значимых эпизодов ещё не было."
    grudge_line = f"\n- Открытая обида (помни об этом!): {rel['active_grudge']}" if rel.get("grudge", 0) > 0 and rel.get("active_grudge") else ""
    traits_line = ", ".join(rel.get("traits", [])) if rel.get("traits") else "не определены"

    return f"""
👑 ТВОЁ РЕАЛЬНОЕ ОТНОШЕНИЕ К ЭТОМУ ПЕРСОНАЖУ (учитывай это в интонации, теплоте или холодности):
- Стадия: {stage}
- Шкалы: Симпатия {rel['affection']}/100, Уважение {rel['respect']}/100, Доверие {rel['trust']}/100, Обида {rel['grudge']}/100
- Подмеченные черты: {traits_line}{grudge_line}
- Твоё впечатление: {rel['impression']}
- Память о прошлых моментах:
{mem_text}
Будь снисходительной, мудрой и величественной монархиней — не обижайся по пустякам!
"""


def save_character_object(user_id, char_obj):
    if not char_obj:
        return
    all_chars = get_characters(user_id)
    if not all_chars:
        return
    db = load_characters()
    active_idx = db.get(user_id + "_active", None)
    saved = False
    if isinstance(active_idx, int) and 0 <= active_idx < len(all_chars):
        if all_chars[active_idx].get("name") == char_obj.get("name"):
            all_chars[active_idx] = char_obj
            saved = True
    if not saved:
        for i, c in enumerate(all_chars):
            if c.get("name") == char_obj.get("name"):
                all_chars[i] = char_obj
                saved = True
                break
    if saved:
        save_characters(user_id, all_chars)
        if user_id in ACTIVE_CHARACTER and ACTIVE_CHARACTER[user_id].get("name") == char_obj.get("name"):
            ACTIVE_CHARACTER[user_id] = char_obj


# ==========================
# СЕКРЕТНЫЕ АДМИНИСТРАТИВНЫЕ ДИРЕКТИВЫ (Supabase: directives)
# ==========================

DIRECTIVES_FILE_NAME = "directives.json"
DIRECTIVES_FILE = os.path.join(PERSISTENT_DIR, DIRECTIVES_FILE_NAME)

ADMIN_DIRECTIVES = {}
_DIRECTIVES_DB_KEYS = set()


def save_directives():
    global _DIRECTIVES_DB_KEYS
    if supabase:
        try:
            removed_keys = _DIRECTIVES_DB_KEYS - set(ADMIN_DIRECTIVES.keys())
            for rk in removed_keys:
                supabase.table("directives").delete().eq("target_key", rk).execute()
            if ADMIN_DIRECTIVES:
                rows = [{"target_key": k, "directive": v} for k, v in ADMIN_DIRECTIVES.items()]
                supabase.table("directives").upsert(rows).execute()
            _DIRECTIVES_DB_KEYS = set(ADMIN_DIRECTIVES.keys())
        except Exception as e:
            print("Ошибка сохранения directives в Supabase:", e)

    try:
        with open(DIRECTIVES_FILE, "w", encoding="utf-8") as f:
            json.dump(ADMIN_DIRECTIVES, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def load_directives():
    global ADMIN_DIRECTIVES, _DIRECTIVES_DB_KEYS
    if supabase:
        try:
            res = supabase.table("directives").select("target_key, directive").execute()
            if res.data:
                ADMIN_DIRECTIVES = {row["target_key"]: row["directive"] for row in res.data}
                _DIRECTIVES_DB_KEYS = set(ADMIN_DIRECTIVES.keys())
                return
        except Exception as e:
            print("Ошибка загрузки directives из Supabase:", e)

    try:
        with open(DIRECTIVES_FILE, "r", encoding="utf-8") as f:
            ADMIN_DIRECTIVES = json.load(f)
    except Exception:
        ADMIN_DIRECTIVES = {}
    if ADMIN_DIRECTIVES and supabase:
        save_directives()


load_directives()


def get_directive_for_user(user_id, active_char=None, username=None):
    directives = []
    if user_id in ADMIN_DIRECTIVES:
        directives.append(ADMIN_DIRECTIVES[user_id])
    if username:
        uname_key = "@" + username.lower().replace("@", "")
        if uname_key in ADMIN_DIRECTIVES:
            directives.append(ADMIN_DIRECTIVES[uname_key])
    if active_char and active_char.get("name"):
        cname_key = active_char.get("name").lower().strip()
        if cname_key in ADMIN_DIRECTIVES:
            directives.append(ADMIN_DIRECTIVES[cname_key])
    return " ".join(directives) if directives else None
# ==========================
# ХУДОЖЕСТВЕННАЯ МАСТЕРСКАЯ КАТИ (NOVELAI ЧЕРЕЗ NAISTERA LEGACY PROMPT)
# ==========================

NAISTERA_TOKEN = "x292aUIwo7hh1xIMjti13qHg"
STYLES_GUIDE_URL = "https://t.me/naistera_old/258"
ART_GUIDE_TELEGRAPH_URL = "https://telegra.ph/Generacii-artov-v-Ekaterine-II-11-26"
ART_QUIZ_FILE = os.path.join(PERSISTENT_DIR, "art_quiz.json")
ART_QUIZ_COOLDOWN_SECONDS = 3 * 3600

ART_QUIZ_QUESTIONS = [
    {
        "q": "Какое правило пользования генерациями и наказание за злоупотребление указаны в руководстве?",
        "options": [
            "На весь чат выделено 100 генераций в день; за обильный спам генерациями ради шутки выдаётся чёрный список с платным выходом.",
            "Каждому участнику даётся 100 генераций в сутки; при превышении доступ автоматически восстанавливается на следующий день.",
            "На чат выделено 100 генераций в неделю; за злоупотребление модерация ограничивается устным предупреждением без блокировки доступа."
        ]
    },
    {
        "q": "Нейросеть NovelAI v4.5 не имеет жёсткой цензуры. Что будет, если отправить в общий чат картинку, противоречащую нормам (особенно без спойлера)?",
        "options": [
            "Модерация удалит изображение и выдаст нарушителю аут (варн + мут).",
            "Бот автоматически скроет картинку под спойлер, если в тексте запроса встречались сомнительные слова.",
            "Наказание последует только в случае жалобы другого игрока; при первом нарушении картинку просто попросят убрать."
        ]
    },
    {
        "q": "Как правильно поступить, если при сканировании вашей единственной фотографии Катя перепутала оттенок волос, или вы случайно нажали не ту кнопку в студии?",
        "options": [
            "Исправить ошибку через кнопку «Правки внешности», а если нажали кнопку случайно — просто написать слово «отмена».",
            "Удалить персонажа и загрузить фото заново; чтобы выйти из режима ввода, нужно снова прописать команду /студия.",
            "Прислать сразу 3–5 фотографий с разным освещением для переобучения профиля, а для отмены проигнорировать сообщение."
        ]
    },
    {
        "q": "Нужно ли выбирать стиль в /студия перед тем, как начинать генерировать арты?",
        "options": [
            "Да, стиль нужно обязательно выбрать заранее перед генерацией.",
            "Необязательно: без выбранного стиля нейросеть автоматически подбирает подходящую рисовку под сюжет вашего запроса.",
            "Стиль требуется задавать только в «Прямом режиме», а в «Режиме ИИ» он не учитывается."
        ]
    },
    {
        "q": "Зачем необходимо обязательно выбирать стиль перед генерацией?",
        "options": [
            "Чтобы избежать неудачных и непредсказуемых генераций (а также уменьшить количество артефактов вроде лишних рук и смазанности).",
            "Без заданного стиля модель NovelAI v4.5 снижает детализацию с 25 шагов до минимальной и ухудшает разрешение.",
            "Без указания стиля бот игнорирует сохранённую внешность вашего персонажа из профиля."
        ]
    },
    {
        "q": "Какие стили поддерживает используемая Катей нейросеть и от чего зависит их стабильность?",
        "options": [
            "Стили конкретных художников, аниме и игр (например, Genshin Impact, Nekopara); стабильность зависит от того, сколько артов с ними изучила нейросеть.",
            "Только классическую живопись XIX века и базовое аниме; стабильность зависит от длины вашего описания.",
            "Любые стили, описанные своими словами на русском языке; стабильность зависит от выбранного формата кадра."
        ]
    },
    {
        "q": "Как лучше всего описать постоянную внешность персонажа в /студия?",
        "options": [
            "Описать внешность ёмко и по делу, не приписывая детали, которые не нужны нейросети в обычных сценах (ситуативные вещи лучше писать в сам промт по ситуации).",
            "Заполнить описание на весь лимит сообщения Telegram, добавив биографию, манеры и все скрытые особенности тела.",
            "Указать только характер и эмоциональный настрой героя, оставив детали внешности на усмотрение нейросети."
        ]
    },
    {
        "q": "Почему не нужно прописывать лишние или скрытые детали (например, особенности тела под одеждой) в полную постоянную внешность?",
        "options": [
            "Это может вызывать картинки, которые не соответствуют тому, что вы хотите — нейросеть будет пытаться впихнуть эти детали даже туда, где они не нужны.",
            "Скрытые подробности автоматически активируют цензурный фильтр, и запрос будет отклонён с ошибкой.",
            "Подробная внешность перегружает промпт, из-за чего бот перестаёт учитывать стиль художника."
        ]
    },
    {
        "q": "Что именно точно нужно описывать при настройке постоянной внешности персонажа?",
        "options": [
            "Только постоянные видимые внешние черты: пол, возраст, точный цвет и причёску волос, цвет глаз, заметные черты лица, телосложение и привычную одежду.",
            "Психологический портрет, привычки, страхи и социальный статус персонажа в ролевой.",
            "Только теги окружения, освещения и ракурса камеры, чтобы каждый арт выглядел в единой атмосфере."
        ]
    },
    {
        "q": "В чём главное отличие «Режима ИИ» от «Прямого режима» в студии?",
        "options": [
            "В «Режиме ИИ» вы пишете запрос обычным текстом (и Катя может сцензурировать жёсткие запросы), а в «Прямом режиме» сами пишете промпт на английском языке через запятую.",
            "«Режим ИИ» позволяет генерировать арты прямо в общем чате, а «Прямой режим» работает только в личных сообщениях с ботом.",
            "«Режим ИИ» работает только с вертикальным форматом артов, а «Прямой режим» открывает доступ к горизонтальному и квадратному."
        ]
    },
    {
        "q": "Можно ли сгенерировать то, что вы обсуждали в переписке с Катей (например, дизайн платья), и что нужно не забывать проверять перед генерацией?",
        "options": [
            "Да, можно обсудить вещь с Катей и попросить сгенерировать; перед генерацией важно не забывать проверять свой текущий режим в /студия.",
            "Нет, генерация работает только через отдельное описание в /арт без учёта истории диалога.",
            "Да, но для этого обязательно предварительно загрузить фотографию-референс в «Прямом режиме»."
        ]
    }
]


def load_art_quiz_data():
    data = _kv_load("art_quiz", lambda: {"passed": {}, "cooldowns": {}, "in_progress": {}}, ART_QUIZ_FILE)
    if not isinstance(data, dict):
        data = {}
    data.setdefault("passed", {})
    data.setdefault("cooldowns", {})
    data.setdefault("in_progress", {})
    return data


def save_art_quiz_data(data):
    _kv_save("art_quiz", data, ART_QUIZ_FILE)


def has_passed_art_quiz(tg_user_id):
    return str(tg_user_id) in load_art_quiz_data().get("passed", {})


def get_art_quiz_cooldown_left(tg_user_id):
    until = load_art_quiz_data().get("cooldowns", {}).get(str(tg_user_id), 0)
    return max(0, int(until - time.time()))


def format_wait_duration(seconds):
    hours = seconds // 3600
    mins = (seconds % 3600) // 60
    secs = seconds % 60
    if hours > 0:
        return f"{hours} ч. {mins} мин."
    if mins > 0:
        return f"{mins} мин. {secs} сек."
    return f"{secs} сек."


async def send_art_quiz_gate(message, context, tg_user_id, is_private):
    left = get_art_quiz_cooldown_left(tg_user_id)
    if left > 0:
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("📖 Читать руководство по генерациям", url=ART_GUIDE_TELEGRAPH_URL)]
        ])
        await message.reply_text(
            f"// *Хмурит брови и захлопывает альбом с эскизами*\n"
            f"Вы недавно провалили экзамен по художественной части, милая! "
            f"Ступайте внимательно перечитывать руководство, а следующая попытка откроется через <b>{format_wait_duration(left)}</b>.",
            reply_markup=kb,
            parse_mode="HTML",
            disable_web_page_preview=True
        )
        return

    if not is_private:
        bot_uname = context.bot.username
        rows = []
        if bot_uname:
            rows.append([InlineKeyboardButton("📝 Пройти экзамен в ЛС", url=f"https://t.me/{bot_uname}?start=art_quiz")])
        rows.append([InlineKeyboardButton("📖 Прочитать руководство", url=ART_GUIDE_TELEGRAPH_URL)])
        await message.reply_text(
            "// 🎨 Прежде чем пользоваться командой <code>/студия</code> и генерировать арты, вы обязаны изучить руководство и сдать короткий экзамен у меня <b>в личных сообщениях (ЛС)</b>!\n\n"
            "<i>Нажмите на кнопку ниже, чтобы перейти ко мне в ЛС и начать тест (если ещё не нажимали /start в боте — обязательно нажмите).</i>",
            reply_markup=InlineKeyboardMarkup(rows),
            parse_mode="HTML",
            disable_web_page_preview=True
        )
    else:
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("📝 Начать экзамен", callback_data=f"aq:start:{tg_user_id}")],
            [InlineKeyboardButton("📖 Сначала прочитать статью", url=ART_GUIDE_TELEGRAPH_URL)]
        ])
        await message.reply_text(
            "// 🎨 <b>Художественный экзамен перед допуском к кистям</b>\n\n"
            "Чтобы не тратить драгоценные генерации впустую, вам предстоит ответить на <b>11 вопросов</b> по руководству.\n"
            "⚠️ <i>Внимание: при первой же ошибке экзамен прервётся, и пересдать его можно будет только через <b>3 часа</b>!</i>",
            reply_markup=kb,
            parse_mode="HTML",
            disable_web_page_preview=True
        )


def build_art_quiz_question_view(tg_user_id, q_idx):
    q_data = ART_QUIZ_QUESTIONS[q_idx]
    total = len(ART_QUIZ_QUESTIONS)
    order = [0, 1, 2]
    random.shuffle(order)
    letters = ["А", "Б", "В"]

    lines = [
        f"🎨 <b>Экзамен по генерациям | Вопрос {q_idx + 1} из {total}</b>",
        "│────────✤────────│",
        f"<b>{html.escape(q_data['q'])}</b>\n"
    ]
    btn_row = []
    for pos, orig_idx in enumerate(order):
        letter = letters[pos]
        lines.append(f"<b>{letter})</b> {html.escape(q_data['options'][orig_idx])}\n")
        btn_row.append(InlineKeyboardButton(f"Выбрать {letter}", callback_data=f"aq:ans:{q_idx}:{orig_idx}:{tg_user_id}"))

    return "\n".join(lines), InlineKeyboardMarkup([btn_row])


ART_ASPECT_RATIOS = {
    "portrait": ("2:3", "Портрет (2:3)"),
    "landscape": ("3:2", "Пейзаж (3:2)"),
    "square": ("1:1", "Квадрат (1:1)"),
    "tall": ("9:16", "Высокий (9:16)"),
    "wide": ("16:9", "Широкий (16:9)"),
}


def ensure_studio_defaults(char):
    if not char or not isinstance(char, dict):
        return char
    if char.get("art_aspect_ratio") not in ART_ASPECT_RATIOS:
        char["art_aspect_ratio"] = "portrait"
    if char.get("art_prompt_mode") not in ["ai", "direct"]:
        char["art_prompt_mode"] = "ai"
    ds = char.get("direct_settings")
    if not isinstance(ds, dict):
        ds = {}
    ds.setdefault("include_style", True)
    ds.setdefault("include_character", True)
    ds.setdefault("include_extra", True)
    char["direct_settings"] = ds
    if not isinstance(char.get("art_extra_prompts"), list):
        char["art_extra_prompts"] = []
    return char


async def _call_naistera_worker(tags_prompt, aspect_ratio="portrait"):
    clean_tags = re.sub(r'[\r\n"«»`#]+', ' ', tags_prompt).strip()
    clean_tags = re.sub(r'\s{2,}', ' ', clean_tags)[:4500]

    ratio_str = ART_ASPECT_RATIOS.get(aspect_ratio, ("2:3", ""))[0]
    encoded_prompt = urllib.parse.quote(clean_tags, safe="")
    while len(encoded_prompt) > 6800 and "," in clean_tags:
        clean_tags = clean_tags.rsplit(",", 1)[0].strip()
        encoded_prompt = urllib.parse.quote(clean_tags, safe="")

    request_url = f"https://naistera.org/prompt/{encoded_prompt}?preset=digital&aspect_ratio={ratio_str}&token={NAISTERA_TOKEN}"

    try:
        async with httpx.AsyncClient(timeout=120.0, follow_redirects=True) as client:
            resp = await client.get(request_url)
            content_type = resp.headers.get("content-type", "").lower()

            if resp.status_code == 200 and content_type.startswith("image/") and len(resp.content) > 500:
                return resp.content, clean_tags, None

            err_body = resp.text[:350] if resp.text else f"HTTP {resp.status_code}"
            print("Ошибка ответа Наистеры (Legacy):", resp.status_code, content_type, err_body)

            if resp.status_code == 410:
                return None, clean_tags, "Эндпоинт Наистеры устарел (Ошибка 410)."
            if "quota" in err_body.lower() or "limit" in err_body.lower() or resp.status_code == 429:
                return None, clean_tags, "Исчерпан лимит генераций по токену в Наистере."
            if resp.status_code == 414:
                return None, clean_tags, "Промпт оказался слишком длинным для URL-запроса. Сократите его немного."

            return None, clean_tags, f"Художественная мастерская Наистеры ответила ошибкой ({resp.status_code})."

    except Exception as e:
        print("Ошибка соединения с Наистерой (Legacy):", e)
        return None, clean_tags, "Мастерская Наистеры сейчас не отвечает. Попробуйте позже."


def find_active_char_location(user_id, tg_user_id):
    db = load_characters()
    chars = db.get(user_id, [])
    if chars:
        idx = db.get(user_id + "_active", 0)
        if not isinstance(idx, int) or not (0 <= idx < len(chars)):
            idx = 0
        ACTIVE_CHARACTER[user_id] = chars[idx]
        return user_id, idx, chars[idx]

    suffix = f":{tg_user_id}"
    for k, v in db.items():
        if not k.endswith("_active") and k.endswith(suffix) and v:
            idx = db.get(k + "_active", 0)
            if not isinstance(idx, int) or not (0 <= idx < len(v)):
                idx = 0
            return k, idx, v[idx]
    return None, None, None


def get_real_active_character(user_id, tg_user_id):
    if user_id in ACTIVE_CHARACTER and ACTIVE_CHARACTER[user_id]:
        return ACTIVE_CHARACTER[user_id]
    _, _, char_obj = find_active_char_location(user_id, tg_user_id)
    return char_obj


def save_character_at_location(target_uid, char_idx, char_obj):
    if not target_uid or char_obj is None:
        return
    chars = get_characters(target_uid)
    if 0 <= char_idx < len(chars):
        chars[char_idx] = char_obj
        save_characters(target_uid, chars)
    if target_uid in ACTIVE_CHARACTER and ACTIVE_CHARACTER[target_uid].get("name") == char_obj.get("name"):
        ACTIVE_CHARACTER[target_uid] = char_obj


def _name_in_text(full_name, text_low):
    for part in str(full_name or "").split():
        p = part.lower().strip(".,!?«»\"'")
        if len(p) < 3:
            continue
        stem = p[:-2] if len(p) >= 7 else (p[:-1] if len(p) >= 5 else p)
        if re.search(rf'\b{re.escape(stem)}[а-яё]*\b', text_low):
            return True
    return False


def get_studio_markup(owner_id, char, multi_chars=False):
    ensure_studio_defaults(char)
    has_art_app = bool((char.get("art_appearance") or "").strip())
    has_art_style = bool((char.get("art_style") or "").strip())
    ratio_code = ART_ASPECT_RATIOS[char["art_aspect_ratio"]][0]
    mode_label = "🤖 Через ИИ" if char["art_prompt_mode"] == "ai" else "⚡ Прямой"
    extras = char.get("art_extra_prompts", [])
    enabled_cnt = sum(1 for e in extras if e.get("enabled"))

    rows = [
        [
            InlineKeyboardButton("📸 Внешность по фото", callback_data=f"studio:photo:{owner_id}"),
            InlineKeyboardButton("✍️ Внешность текстом", callback_data=f"studio:text:{owner_id}")
        ],
        [
            InlineKeyboardButton("🎨 Задать стиль", callback_data=f"studio:style:{owner_id}"),
            InlineKeyboardButton(f"📐 Формат: {ratio_code}", callback_data=f"studio:ratio_menu:{owner_id}")
        ],
        [
            InlineKeyboardButton(f"⚙️ Режим: {mode_label}", callback_data=f"studio:toggle_mode:{owner_id}"),
            InlineKeyboardButton("🔧 Прямой режим", callback_data=f"studio:direct_menu:{owner_id}")
        ],
        [
            InlineKeyboardButton(f"👗 Отдельные промпты ({enabled_cnt}/{len(extras)})", callback_data=f"studio:extras:{owner_id}"),
            InlineKeyboardButton("📸 Промпт по фото", callback_data=f"studio:photo_prompt:{owner_id}")
        ]
    ]

    manage_row = []
    if has_art_app:
        manage_row.append(InlineKeyboardButton("✏️ Правки внешности", callback_data=f"studio:edit:{owner_id}"))
        manage_row.append(InlineKeyboardButton("🗑️ Сброс внешности", callback_data=f"studio:reset:{owner_id}"))
    if manage_row:
        rows.append(manage_row)

    if has_art_style:
        rows.append([InlineKeyboardButton("🧹 Сбросить свой стиль", callback_data=f"studio:reset_style:{owner_id}")])
    if multi_chars:
        rows.append([InlineKeyboardButton("👥 Сменить персонажа", callback_data=f"studio:chars:{owner_id}")])
    rows.append([InlineKeyboardButton("❌ Закрыть", callback_data=f"reg:close:{owner_id}")])
    return InlineKeyboardMarkup(rows)


def get_direct_settings_markup(owner_id, char):
    ensure_studio_defaults(char)
    ds = char["direct_settings"]
    st_icon = "✅" if ds["include_style"] else "⬜️"
    ch_icon = "✅" if ds["include_character"] else "⬜️"
    ex_icon = "✅" if ds["include_extra"] else "⬜️"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"{st_icon} Личный стиль", callback_data=f"studio:direct_toggle:style:{owner_id}")],
        [InlineKeyboardButton(f"{ch_icon} Персонаж (внешность)", callback_data=f"studio:direct_toggle:char:{owner_id}")],
        [InlineKeyboardButton(f"{ex_icon} Отдельные промпты", callback_data=f"studio:direct_toggle:extra:{owner_id}")],
        [InlineKeyboardButton("⬅️ Назад в студию", callback_data=f"studio:back:{owner_id}")]
    ])


def get_extras_list_markup(owner_id, char):
    ensure_studio_defaults(char)
    extras = char["art_extra_prompts"]
    rows = []
    for idx, item in enumerate(extras):
        icon = "✅" if item.get("enabled") else "⬜️"
        title = str(item.get("name", "Без названия"))[:32]
        rows.append([InlineKeyboardButton(f"{icon} {title}", callback_data=f"studio:extra_view:{idx}:{owner_id}")])
    rows.append([
        InlineKeyboardButton("➕ Создать вручную", callback_data=f"studio:extra_new:{owner_id}"),
        InlineKeyboardButton("📸 Промпт по фото", callback_data=f"studio:photo_prompt:{owner_id}")
    ])
    if any(e.get("enabled") for e in extras):
        rows.append([InlineKeyboardButton("🔴 Выключить все", callback_data=f"studio:extra_disable_all:{owner_id}")])
    rows.append([InlineKeyboardButton("⬅️ Назад в студию", callback_data=f"studio:back:{owner_id}")])
    return InlineKeyboardMarkup(rows)


def get_extra_item_markup(owner_id, idx, enabled):
    toggle_text = "🔴 Выключить" if enabled else "✅ Включить"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(toggle_text, callback_data=f"studio:extra_toggle:{idx}:{owner_id}")],
        [
            InlineKeyboardButton("🏷️ Переименовать", callback_data=f"studio:extra_rename:{idx}:{owner_id}"),
            InlineKeyboardButton("✏️ Изменить промпт", callback_data=f"studio:extra_edit:{idx}:{owner_id}")
        ],
        [InlineKeyboardButton("🗑️ Удалить промпт", callback_data=f"studio:extra_del:{idx}:{owner_id}")],
        [InlineKeyboardButton("⬅️ К списку промптов", callback_data=f"studio:extras:{owner_id}")]
    ])


def format_studio_card(char):
    ensure_studio_defaults(char)
    c_name = html.escape(str(char.get("name", "Безымянный")))
    art_app = (char.get("art_appearance") or "").strip()
    art_style = (char.get("art_style") or "").strip()
    base_app = (char.get("appearance") or "—").strip()

    if art_app:
        app_block = f"✨ <b>Особая арт-внешность (сохранена):</b>\n<i>{html.escape(art_app)}</i>"
    else:
        app_block = (
            f"📄 <b>Особая арт-внешность:</b> <i>не задана</i>\n"
            f"<i>(Из анкеты: {html.escape(base_app[:220])})</i>"
        )

    if art_style:
        style_block = f"🎨 <b>Личный стиль:</b>\n<code>{html.escape(art_style)}</code>"
    else:
        style_block = "🎨 <b>Личный стиль:</b> <i>стандартный (не задан)</i>"

    ratio_label = ART_ASPECT_RATIOS[char["art_aspect_ratio"]][1]
    mode_desc = (
        "🤖 <b>Умный (через Катю)</b> — ИИ переводит запрос в теги NovelAI"
        if char["art_prompt_mode"] == "ai"
        else "⚡ <b>Прямой</b> — твой промпт уходит в NovelAI без изменений"
    )

    extras = char.get("art_extra_prompts", [])
    enabled_extras = [e.get("name", "Без названия") for e in extras if e.get("enabled")]
    extras_line = (
        ", ".join(f"<code>{html.escape(n)}</code>" for n in enabled_extras)
        if enabled_extras
        else "<i>нет активных</i>"
    )

    ds = char["direct_settings"]
    direct_flags = (
        f"Стиль {'✅' if ds['include_style'] else '⬜️'} · "
        f"Персонаж {'✅' if ds['include_character'] else '⬜️'} · "
        f"Отдельные промпты {'✅' if ds['include_extra'] else '⬜️'}"
    )

    body = (
        f"👤 <b>Персонаж:</b> {c_name}\n"
        f"│────────✤────────│\n"
        f"{app_block}\n\n"
        f"{style_block}\n"
        f"📖 <a href=\"{STYLES_GUIDE_URL}\">Здесь можно посмотреть стили и теги художников</a>\n"
        f"│────────✤────────│\n"
        f"📐 <b>Разрешение:</b> {ratio_label}\n"
        f"⚙️ <b>Режим:</b> {mode_desc}\n"
        f"🔧 <b>Подклейка в прямом режиме:</b> {direct_flags}\n"
        f"👗 <b>Включённые отдельные промпты:</b> {extras_line}\n"
        f"│────────✤────────│\n"
        f"💡 <i>Порядок отправки: Стиль → Твой промпт → Отдельные промпты.</i>"
    )
    return f"🎨 <b>АРТ-СТУДИЯ ПЕРСОНАЖА (NOVELAI 4.5)</b>\n<blockquote expandable>{body}</blockquote>"


async def describe_character_photo_for_art(image):
    prompt = """
Рассмотри изображение персонажа максимально внимательно, как художник-портретист и историк костюма.
Составь ОЧЕНЬ ПОДРОБНОЕ описание его внешности НА РУССКОМ ЯЗЫКЕ (6-10 насыщенных предложений).
Обязательно отрази:
- Пол, примерный возраст, черты лица, овал, форму бровей, губ, носа, оттенок кожи (румянец, веснушки, бледность).
- Глаза: точный оттенок радужки, форму разреза, выражение взгляда, блики.
- Волосы: точный оттенок (с переливами), текстуру (гладкие, волнистые, тугие кудри, выбившиеся пряди), длину и конструкцию прически/укладки.
- Телосложение, осанку, шею и плечи.
- Одежду и аксессуары (если видны): материалы, фактуру тканей (бархат, атлас, кружево, плотное сукно, полупрозрачный шифон), крой, вышивку, пуговицы, украшения и оттенки цветов.
Выведи ТОЛЬКО само описание обычным текстом.
"""
    return await generate_gemini_text_safe([prompt, image], model_name=MODEL_LITE, fallback_to_lite=False)


async def edit_art_appearance_with_ai(current_appearance, user_edits):
    prompt = f"""
Текущее описание внешности:
"{current_appearance}"

Пользователь просит изменить:
"{user_edits}"

Перепиши описание внешности НА РУССКОМ ЯЗЫКЕ, сохранив всю детализацию текстур, оттенков и черт, но точно внедрив запрошенные правки.
Выведи ТОЛЬКО итоговый обновленный текст.
"""
    return await generate_gemini_text_safe(prompt, model_name=MODEL_LITE, fallback_to_lite=False)


async def get_character_danbooru_tags(char):
    if not char:
        return ""
    raw_app = (char.get("art_appearance") or "").strip() or (char.get("appearance") or "").strip()
    if not raw_app or raw_app == "—":
        return ""

    src_key = f"{char.get('gender', '')}|{char.get('age', '')}|{raw_app}"
    if char.get("art_appearance_en") and char.get("art_appearance_en_src") == src_key:
        return char["art_appearance_en"]

    lat_cnt = len(re.findall(r'[a-zA-Z]', raw_app))
    cyr_cnt = len(re.findall(r'[а-яА-ЯёЁ]', raw_app))
    if lat_cnt > cyr_cnt * 2 and lat_cnt > 10:
        char["art_appearance_en"] = raw_app
        char["art_appearance_en_src"] = src_key
        return raw_app

    prompt = f"""
Переведи описание внешности персонажа в МАКСИМАЛЬНО ПОДРОБНЫЕ английские Danbooru-теги и короткие текстурные описатели для NovelAI Diffusion V4.5 через запятую.
Пол: {char.get('gender', '—')}
Возраст: {char.get('age', '—')}
Внешность: {raw_app}

ПРАВИЛА:
- Начни с тега пола (1girl / 1boy) и возраста, затем цвет/текстура волос и укладки, оттенок и выражение глаз, черты лица и кожи, телосложение.
- Если указана одежда или украшения — обязательно передай их ткани, фактуру, вышивку, складки и оттенки, не сокращая!
- ТОЛЬКО теги и описательные фразы через запятую, без полных предложений и точек!
"""
    tags, err = await generate_gemini_text_safe(prompt, model_name=MODEL_LITE, fallback_to_lite=False)
    if tags and not err:
        tags = re.sub(r'[\n\r"«»`/?#]+', ' ', tags).strip(" ,")
        char["art_appearance_en"] = tags
        char["art_appearance_en_src"] = src_key
        return tags
    return ""


async def generate_novelai_prompt_from_photo(image, user_focus_text):
    focus = (user_focus_text or "").strip() or (
        "опиши максимально подробно весь наряд, посадку по фигуре, форму рукавов, "
        "каждую оборку и складку, как ткань лежит и струится, все текстуры и мелкие детали"
    )
    prompt = f"""
Ты — элитный художник по костюму, закройщик и мастер-промптер для NovelAI Diffusion V4.5.
Пользователь прислал изображение и указал, ЧТО ИМЕННО нужно превратить в подробнейший промпт:
"{focus}"

СТРОГИЕ ГРАНИЦЫ:
- Описывай ТОЛЬКО то, что попросил пользователь!
- Если он просит описать «только платье / одежду / наряд / аксессуары» — КАТЕГОРИЧЕСКИ НЕ описывай лицо, глаза, волосы, кожу, пол, телосложение и фон!
- Если он просит описать вместе с позой или фоном — так же подробно опиши и их.

Опиши посадку и крой, рукава и манжеты, слои юбки, физику драпировки и складок, каждую оборку/волан/кружево, текстуру материала, фурнитуру и сложные оттенки.
Пиши промпт СТРОГО НА АНГЛИЙСКОМ ЯЗЫКЕ через запятую (80–150 точных Danbooru-тегов и текстурных описателей, без masterpiece/best quality).

ФОРМАТ ОТВЕТА — СТРОГО 2 СТРОКИ БЕЗ MARKDOWN:
TITLE: Короткое красивое название на русском (2–4 слова)
PROMPT: ultra-detailed english prompt separated by commas
"""
    raw, err = await generate_gemini_text_safe([prompt, image], model_name=MODEL_SMART, fallback_to_lite=True)
    if err or not raw:
        return None, None, err or "Не удалось составить промпт по изображению."

    clean_raw = re.sub(r'```[a-zA-Z]*\s*', '', raw).replace('```', '').strip()
    m_title = re.search(r'(?im)^\s*TITLE\s*:\s*(.+)$', clean_raw)
    m_prompt = re.search(r'(?ims)^\s*PROMPT\s*:\s*(.+)$', clean_raw)
    if m_prompt:
        title = (m_title.group(1).strip() if m_title else "Детальный промпт по фото")[:60]
        nai_prompt = m_prompt.group(1).strip()
        nai_prompt = re.sub(r'[\n\r"«»`/?#]+', ' ', nai_prompt)
        nai_prompt = re.sub(r'\s{2,}', ' ', nai_prompt).strip(" ,")
        if nai_prompt:
            return title, nai_prompt, None

    data = parse_json_from_gemini(clean_raw)
    if isinstance(data, dict) and data.get("prompt"):
        title = str(data.get("title") or "Детальный промпт по фото").strip()[:60]
        nai_prompt = re.sub(r'[\n\r"«»`/?#]+', ' ', str(data["prompt"])).strip(" ,")
        return title, nai_prompt, None

    fallback_prompt = re.sub(r'[\n\r"«»`/?#]+', ' ', clean_raw)
    fallback_prompt = re.sub(r'\s{2,}', ' ', fallback_prompt).strip(" ,")
    return "Детальный промпт по фото", fallback_prompt, None


async def build_art_prompt_with_ai(user_request, active_char=None, chat_id=None):
    if active_char:
        ensure_studio_defaults(active_char)

    req_low = user_request.lower()
    personal_style = (active_char.get("art_style") or "").strip() if active_char else ""
    enabled_extras = [
        (e.get("prompt") or "").strip()
        for e in (active_char.get("art_extra_prompts") or [])
        if e.get("enabled") and (e.get("prompt") or "").strip()
    ] if active_char else []

    if active_char and active_char.get("art_prompt_mode") == "direct":
        ds = active_char["direct_settings"]
        parts = []
        used_names = []

        if ds.get("include_style", True) and personal_style:
            parts.append(personal_style)
        parts.append(user_request.strip())
        if ds.get("include_character", True):
            char_tags = await get_character_danbooru_tags(active_char)
            if char_tags:
                parts.append(char_tags)
            used_names.append(active_char.get("name", "Персонаж"))
        if ds.get("include_extra", True) and enabled_extras:
            parts.extend(enabled_extras)

        final_prompt = ", ".join(p.strip(" ,") for p in parts if p and p.strip(" ,"))
        final_prompt = re.sub(r'[\n\r"«»`#]+', ' ', final_prompt).strip()
        return final_prompt, used_names

    self_phrases = [
        "мой персонаж", "моего персонажа", "моему персонажу", "моим персонажем",
        "моя героиня", "мою героиню", "моей героини", "мой герой", "моего героя",
        "по анкете", "из анкеты", "своего персонажа", "свою героиню"
    ]
    wants_self = (
        any(p in req_low for p in self_phrases)
        or bool(re.search(r'\b(я|меня|себя|мной|мне|портрет)\b', req_low))
        or (active_char and _name_in_text(active_char.get("name"), req_low))
    )

    used_chars = []
    if wants_self and active_char:
        used_chars.append(("Персонаж игрока", active_char))

    if chat_id:
        for _, tc in get_all_active_characters(filter_chat_id=chat_id):
            if active_char and tc.get("name") == active_char.get("name") and wants_self:
                continue
            if _name_in_text(tc.get("name"), req_low):
                used_chars.append(("Персонаж из ролевой", tc))

    char_context = ""
    used_names = []
    if used_chars:
        char_context = "\n🚨 ДАННЫЕ ПЕРСОНАЖА (ПЕРЕВЕДИ КАЖДУЮ ДЕТАЛЬ В АНГЛИЙСКИЕ DANBOORU-ТЕГИ!):\n"
        for role_label, ch in used_chars:
            used_names.append(ch.get("name", "Персонаж"))
            chosen_app = (ch.get("art_appearance") or "").strip() or ch.get("appearance", "—")
            char_context += (
                f"[{role_label}: {ch.get('name', '—')}]\n"
                f"- Пол и возраст: {ch.get('gender', '—')}, {ch.get('age', '—')}\n"
                f"- Внешность и детали: {chosen_app}\n\n"
            )

    extras_note = ""
    if enabled_extras:
        extras_note = (
            "\n⚠️ ВАЖНО: После твоего промпта автоматически будет добавлен отдельный блок наряда/деталей "
            f"({', '.join(enabled_extras)[:300]}). Поэтому НЕ выдумывай другую одежду, если пользователь сам прямо не назвал её!\n"
        )

    prompt = f"""
Ты — профессиональный мастер-промптер для нейросети NovelAI Diffusion V4.5.
Запрос пользователя: "{user_request}"
{char_context}{extras_note}

ТВОЯ ЗАДАЧА — подробно перевести и раскрыть запрос пользователя в Danbooru-теги на английском языке через запятую для NovelAI V4.5.
ПРАВИЛА:
1. ТОЛЬКО теги через запятую, без предложений, точек и объяснений.
2. Не добавляй художников, если пользователь сам их не просил в этом запросе.
3. Один персонаж: `1girl, solo` или `1boy, solo`; двое: `2people`, без `solo`.
4. Верни ТОЛЬКО готовую строку тегов!
"""
    ai_body, err = await generate_gemini_text_safe(prompt, model_name=MODEL_LITE, fallback_to_lite=False)
    if not ai_body:
        ai_body = f"{user_request}, 19th century imperial russia, highly detailed"

    ai_body = re.sub(r'[\n\r"«»`/?#]+', ' ', ai_body).strip(" ,")
    final_parts = []
    if personal_style:
        final_parts.append(personal_style)
    final_parts.append(ai_body)
    if enabled_extras:
        final_parts.extend(enabled_extras)

    return ", ".join(p.strip(" ,") for p in final_parts if p and p.strip(" ,")), used_names


async def generate_katya_art(user_request, active_char=None, chat_id=None):
    aspect_ratio = active_char.get("art_aspect_ratio", "portrait") if active_char else "portrait"
    tags_prompt, used_names = await build_art_prompt_with_ai(user_request, active_char=active_char, chat_id=chat_id)
    img_bytes, clean_tags, err = await _call_naistera_worker(tags_prompt, aspect_ratio=aspect_ratio)
    return img_bytes, clean_tags, used_names, err


async def build_context_art_prompt(user_request, user_id, replied_text="", active_char=None):
    history = get_memory(user_id)[-18:]
    visual_memory = get_visual_memory(user_id)[-6:]
    hist_str = "\n".join(str(m) for m in history) if history else "Истории почти нет."
    vis_str = "\n".join(str(v) for v in visual_memory) if visual_memory else "Нет."
    rep_str = f'\nСообщение, на которое ответил пользователь:\n"{replied_text}"\n' if replied_text else ""

    char_str = ""
    personal_style = ""
    enabled_extras = []
    if active_char:
        ensure_studio_defaults(active_char)
        app_val = (active_char.get("art_appearance") or "").strip() or active_char.get("appearance", "—")
        char_str = (
            f"\nДанные персонажа: {active_char.get('name')}, {active_char.get('gender')}, "
            f"{active_char.get('age')}, внешность: {app_val}\n"
        )
        personal_style = (active_char.get("art_style") or "").strip()
        enabled_extras = [
            (e.get("prompt") or "").strip()
            for e in (active_char.get("art_extra_prompts") or [])
            if e.get("enabled") and (e.get("prompt") or "").strip()
        ]

    prompt = f"""
Ты — мастер-промптер Danbooru для NovelAI Diffusion V4.5.
Пользователь попросил нарисовать то, что обсуждалось в диалоге: "{user_request}"

📜 ИСТОРИЯ ДИАЛОГА:
{hist_str}

👁️ ВИЗУАЛЬНАЯ ПАМЯТЬ:
{vis_str}
{rep_str}{char_str}

Верни ТОЛЬКО строку подробных Danbooru-тегов через запятую на английском языке!
"""
    ai_body, err = await generate_gemini_text_safe(prompt, model_name=MODEL_LITE, fallback_to_lite=False)
    if not ai_body:
        ai_body = f"masterpiece, best quality, {replied_text or user_request}, 19th century, detailed"

    ai_body = re.sub(r'[\n\r"«»`/?#]+', ' ', ai_body).strip(" ,")
    parts = []
    if personal_style:
        parts.append(personal_style)
    parts.append(ai_body)
    if enabled_extras:
        parts.extend(enabled_extras)
    return ", ".join(p.strip(" ,") for p in parts if p and p.strip(" ,"))


async def generate_katya_art_from_context(user_request, user_id, replied_text="", active_char=None):
    aspect_ratio = active_char.get("art_aspect_ratio", "portrait") if active_char else "portrait"
    tags_prompt = await build_context_art_prompt(user_request, user_id, replied_text=replied_text, active_char=active_char)
    return await _call_naistera_worker(tags_prompt, aspect_ratio=aspect_ratio)


# ==========================
# ГЕНЕРАТОР СВЕТСКИХ СОВЕТОВ ПО ОТЫГРЫШУ (/совет)
# ==========================

async def generate_roleplay_advice(user_query, active_char, user_id, chat_id):
    all_active = get_all_active_characters(filter_chat_id=chat_id)
    target_char = None
    if user_query:
        q_lower = user_query.lower()
        for tuid, tc in all_active:
            if tuid != user_id:
                c_name = tc.get("name", "").lower()
                if c_name and (c_name in q_lower or any(part in q_lower for part in c_name.split() if len(part) > 3)):
                    target_char = tc
                    break

    season_info = get_current_season_info()
    target_info = ""
    if target_char:
        target_info = f"""
ВНИМАНИЕ: В запросе упоминается второй персонаж из реестра:
- Имя: {target_char.get('name')} | Титул/Сословие: {target_char.get('title', '—')} / {target_char.get('estate', '—')}
- Характер: {target_char.get('personality', '—')} | Любит: {target_char.get('likes', '—')} | Не любит: {target_char.get('dislikes', '—')}
- Фобии: {target_char.get('phobias', '—')} | Навыки: {target_char.get('skills_hobbies', '—')}
"""

    char_info = "Не выбран"
    if active_char:
        char_info = f"Имя: {active_char.get('name')}, Сословие: {active_char.get('estate')}, Титул: {active_char.get('title')}, Характер: {active_char.get('personality')}, Навыки: {active_char.get('skills_hobbies')}"

    prompt = f"""
Ты — Всезнающий Светский Наставник и Мастер ТРИ в лице Екатерины II (Петербург 1838 года).
Пользователь просит совет по отыгрышу: "{user_query}"
Персонаж: {char_info}
{target_info}
🗓️ ОБСТАНОВКА (1838): {season_info}.

Заголовок СНАРУЖИ цитат:
<b>💡 Императорский Наставник | Совет по отыгрышу</b>

Каждый из 6 разделов в СВОЕЙ ОТДЕЛЬНОЙ ЦИТАТЕ <blockquote>...</blockquote>:
1. 📌 Механика действия и правила сцены
2. 🎭 Телесная кинематика и физика отыгрыша
3. 🎲 Разделение «Мастер vs Дилетант»
4. 🏆 Исход и финал сцены (Победа и Поражение)
5. 🕵️‍♂️ Тайные уловки и шулерство (обязательно оберни суть в <tg-spoiler>...</tg-spoiler>)
6. 🚫 ТАБУ И ЗАПРЕТЫ

ТЕХНИЧЕСКОЕ ТАБУ: Используй ТОЛЬКО <i>, <b>, <u>, <s>, <strong>, <blockquote>, <tg-spoiler>.
"""
    ans, err_msg = await generate_gemini_text_safe(prompt, model_name=MODEL_SMART, fallback_to_lite=True)
    if err_msg:
        return err_msg
    if not ans:
        return "// Простите, милая, не удалось составить совет прямо сейчас."
    ans = re.sub(r'</?h[1-6]\s*[^>]*>', '', ans)
    ans = re.sub(r'</?p\s*[^>]*>', '\n\n', ans)
    ans = re.sub(r'<br\s*/?>', '\n', ans)
    return ans
# ==========================
# КЭШ УЧАСТНИКОВ И ИНТЕРАКТИВНЫЙ РЕЕСТР (/реестр)
# ==========================

USERS_META_FILE_NAME = "users_meta.json"
USERS_META_FILE = os.path.join(PERSISTENT_DIR, USERS_META_FILE_NAME)
USERS_META = {}


def load_users_meta():
    global USERS_META
    loaded = _kv_load("users_meta", dict, USERS_META_FILE)
    USERS_META = loaded if isinstance(loaded, dict) else {}


def save_users_meta():
    _kv_save("users_meta", USERS_META, USERS_META_FILE)


load_users_meta()


def get_random_liko_emoji():
    emoji_ranges = [
        (0x1F600, 0x1F64F),  # Смайлы и лица
        (0x1F400, 0x1F43E),  # Животные
        (0x1F330, 0x1F37F),  # Еда, растения, напитки
        (0x1F380, 0x1F3C4),  # Развлечения и праздники
        (0x1F440, 0x1F4AA),  # Жесты и значки
        (0x1F910, 0x1F97F),  # Разные современные эмодзи
        (0x1F980, 0x1F9AE),  # Фауна
    ]
    start, end = random.choice(emoji_ranges)
    return chr(random.randint(start, end))


def update_user_meta(tg_user_id, username, first_name):
    uid_str = str(tg_user_id)
    uname = username or ""
    fname = first_name or "Участник"
    old = USERS_META.get(uid_str)
    if old and old.get("username", "") == uname and old.get("first_name", "") == fname:
        return
    updated = dict(old) if isinstance(old, dict) else {}
    updated["username"] = uname
    updated["first_name"] = fname
    USERS_META[uid_str] = updated
    save_users_meta()


def get_registry_menu_markup(owner_id):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("👥 Участники и персонажи", callback_data=f"reg:users:0:{owner_id}")],
        [InlineKeyboardButton("🏢 Заведения столицы", callback_data=f"reg:biz:0:{owner_id}")],
        [InlineKeyboardButton("🎭 Реестр столичных НПС", callback_data=f"npcreg:active:0:{owner_id}")],
        [InlineKeyboardButton("❌ Закрыть", callback_data=f"reg:close:{owner_id}")]
    ])


def _paginate_blocks(blocks, max_chars=2600, max_items=10):
    pages = []
    cur_page = []
    cur_len = 0
    for blk in blocks:
        if cur_page and (cur_len + len(blk) > max_chars or len(cur_page) >= max_items):
            pages.append("\n".join(cur_page))
            cur_page = [blk]
            cur_len = len(blk)
        else:
            cur_page.append(blk)
            cur_len += len(blk)
    if cur_page:
        pages.append("\n".join(cur_page))
    return pages


async def build_registry_users_page(bot, chat_id, sender_user_id, owner_id, page=0):
    gazette_chat = load_gazette_data().get("gazette_chat_id")
    target_chat_id = resolve_lore_chat_id(chat_id, gazette_chat)

    data = load_characters()
    b_users = load_birthdays_data().get("users", {})
    prefix = f"{target_chat_id}:"
    entries = []

    for key, chars in data.items():
        if key.endswith("_active") or not key.startswith(prefix) or not chars:
            continue
        tg_uid_str = key.split(":", 1)[1]
        if not tg_uid_str.isdigit():
            continue

        active_idx = data.get(key + "_active", 0)
        if not isinstance(active_idx, int) or not (0 <= active_idx < len(chars)):
            active_idx = 0

        meta = USERS_META.get(tg_uid_str)
        if not meta:
            b_u = b_users.get(tg_uid_str)
            if b_u and (b_u.get("username") or b_u.get("first_name")):
                update_user_meta(tg_uid_str, b_u.get("username", ""), b_u.get("first_name", "Участник"))
                meta = USERS_META.get(tg_uid_str)
            elif target_chat_id < 0:
                try:
                    member = await bot.get_chat_member(target_chat_id, int(tg_uid_str))
                    update_user_meta(tg_uid_str, member.user.username or "", member.user.first_name or "Участник")
                    meta = USERS_META.get(tg_uid_str)
                except Exception:
                    meta = {"username": "", "first_name": "Участник"}
            else:
                meta = {"username": "", "first_name": "Участник"}

        entries.append((tg_uid_str, meta, chars, active_idx))

    if not entries:
        text = (
            "<b>👥 РЕЕСТР УЧАСТНИКОВ И ПЕРСОНАЖЕЙ (1838)</b>\n"
            "<blockquote expandable>В реестре этого чата пока нет зарегистрированных участников и персонажей, милая.</blockquote>"
        )
        markup = InlineKeyboardMarkup([
            [InlineKeyboardButton("🏢 Заведения", callback_data=f"reg:biz:0:{owner_id}"),
             InlineKeyboardButton("⬅️ В меню", callback_data=f"reg:menu:0:{owner_id}")],
            [InlineKeyboardButton("❌ Закрыть", callback_data=f"reg:close:{owner_id}")]
        ])
        return text, markup

    blocks = []
    for num, (tg_uid_str, meta, chars, active_idx) in enumerate(entries, 1):
        fname = html.escape(meta.get("first_name") or "Участник")
        uname = meta.get("username") or ""
        tg_link = f'<a href="tg://user?id={tg_uid_str}">{fname}</a>'
        uname_str = f" (@{html.escape(uname)})" if uname else ""

        lines = [f"<b>{num}.</b> {tg_link}{uname_str}"]
        for c_i, ch in enumerate(chars):
            c_name = html.escape(str(ch.get("name", "Без имени")))
            c_title = str(ch.get("title", "—")).strip()
            c_estate = str(ch.get("estate", "—")).strip()
            meta_parts = [p for p in [c_title, c_estate] if p and p not in ["—", "-"]]
            meta_str = f" — <i>{html.escape(' / '.join(meta_parts))}</i>" if meta_parts else ""
            star = " ★" if c_i == active_idx else ""
            lines.append(f"   • {c_name}{meta_str}{star}")
        blocks.append("\n".join(lines) + "\n")

    pages = _paginate_blocks(blocks, max_chars=2600, max_items=10)
    total_pages = len(pages)
    page = max(0, min(page, total_pages - 1))

    page_suffix = f" | Стр. {page + 1}/{total_pages}" if total_pages > 1 else ""
    header = f"<b>👥 РЕЕСТР УЧАСТНИКОВ И ПЕРСОНАЖЕЙ (1838){page_suffix}</b>\n"
    footer = "\n<i>★ — активный персонаж · Имя игрока — вечная ссылка на профиль</i>"
    text = f"{header}<blockquote expandable>{pages[page]}\n{footer}</blockquote>"

    kb_rows = []
    if total_pages > 1:
        nav_row = []
        if page > 0:
            nav_row.append(InlineKeyboardButton("⬅️ Пред.", callback_data=f"reg:users:{page - 1}:{owner_id}"))
        nav_row.append(InlineKeyboardButton(f"📄 {page + 1}/{total_pages}", callback_data=f"reg:noop:{owner_id}"))
        if page < total_pages - 1:
            nav_row.append(InlineKeyboardButton("След. ➡️", callback_data=f"reg:users:{page + 1}:{owner_id}"))
        kb_rows.append(nav_row)

    kb_rows.append([
        InlineKeyboardButton("🏢 Заведения", callback_data=f"reg:biz:0:{owner_id}"),
        InlineKeyboardButton("⬅️ В меню", callback_data=f"reg:menu:0:{owner_id}"),
        InlineKeyboardButton("❌ Закрыть", callback_data=f"reg:close:{owner_id}")
    ])
    return text, InlineKeyboardMarkup(kb_rows)


def build_registry_businesses_page(owner_id, page=0):
    if not CITY_BUSINESSES:
        text = (
            "<b>🏢 РЕЕСТР ЗАВЕДЕНИЙ САНКТ-ПЕТЕРБУРГА (1838)</b>\n"
            "<blockquote expandable>В реестре столицы пока нет ни одного зарегистрированного заведения, милая.</blockquote>"
        )
        markup = InlineKeyboardMarkup([
            [InlineKeyboardButton("👥 Участники", callback_data=f"reg:users:0:{owner_id}"),
             InlineKeyboardButton("⬅️ В меню", callback_data=f"reg:menu:0:{owner_id}")],
            [InlineKeyboardButton("❌ Закрыть", callback_data=f"reg:close:{owner_id}")]
        ])
        return text, markup

    per_page = 6
    total_pages = max(1, (len(CITY_BUSINESSES) + per_page - 1) // per_page)
    page = max(0, min(page, total_pages - 1))
    start_i = page * per_page
    chunk = CITY_BUSINESSES[start_i:start_i + per_page]

    blocks = []
    kb_rows = []
    for offset, b in enumerate(chunk):
        real_idx = start_i + offset
        b_name = html.escape(str(b.get("name", "—")))
        b_type = html.escape(str(b.get("type", "—")))
        b_owner = html.escape(str(b.get("owner_name", "—")))
        b_status = html.escape(str(b.get("status", "—")))
        blocks.append(
            f"{real_idx + 1}. <b>«{b_name}»</b> — {b_type}\n"
            f"   <i>Владелец:</i> {b_owner} · <i>Статус:</i> {b_status}"
        )
        kb_rows.append([InlineKeyboardButton(f"🏢 {real_idx + 1}. «{b.get('name', 'Заведение')}»"[:40], callback_data=f"biz:view:{real_idx}:{owner_id}")])

    page_suffix = f" | Стр. {page + 1}/{total_pages}" if total_pages > 1 else ""
    header = f"<b>🏢 РЕЕСТР ЗАВЕДЕНИЙ САНКТ-ПЕТЕРБУРГА (1838){page_suffix}</b>\n"
    footer = "\n💡 <i>Нажмите на кнопку нужного заведения ниже, чтобы посмотреть фото, меню и цены!</i>"
    text = f"{header}<blockquote expandable>{chr(10).join(blocks)}\n{footer}</blockquote>"

    if total_pages > 1:
        nav_row = []
        if page > 0:
            nav_row.append(InlineKeyboardButton("⬅️ Пред.", callback_data=f"reg:biz:{page - 1}:{owner_id}"))
        nav_row.append(InlineKeyboardButton(f"📄 {page + 1}/{total_pages}", callback_data=f"reg:noop:{owner_id}"))
        if page < total_pages - 1:
            nav_row.append(InlineKeyboardButton("След. ➡️", callback_data=f"reg:biz:{page + 1}:{owner_id}"))
        kb_rows.append(nav_row)

    kb_rows.append([
        InlineKeyboardButton("👥 Участники", callback_data=f"reg:users:0:{owner_id}"),
        InlineKeyboardButton("⬅️ В меню", callback_data=f"reg:menu:0:{owner_id}"),
        InlineKeyboardButton("❌ Закрыть", callback_data=f"reg:close:{owner_id}")
    ])
    return text, InlineKeyboardMarkup(kb_rows)


# ==========================
# ХРАНИЛИЩЕ И ЛОГИКА ИМПЕРСКОЙ ГАЗЕТЫ (Supabase: gazette)
# ==========================

GAZETTE_FILE_NAME = "gazette.json"
GAZETTE_FILE = os.path.join(PERSISTENT_DIR, GAZETTE_FILE_NAME)
GAZETTE_CACHE = None


def _default_gazette_dict():
    return {
        "gazette_chat_id": None,
        "last_pinned_msg_id": None,
        "last_auto_issue_date": None,
        "pending_ads": {},
        "approved_ads": [],
        "archive": []
    }


def save_gazette_data(data):
    global GAZETTE_CACHE
    GAZETTE_CACHE = copy.deepcopy(data)
    if supabase:
        try:
            supabase.table("gazette").upsert({"id": 1, "data": data}).execute()
        except Exception as e:
            print("Ошибка сохранения gazette в Supabase:", e)
    try:
        with open(GAZETTE_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def load_gazette_data():
    global GAZETTE_CACHE
    if GAZETTE_CACHE is not None:
        return copy.deepcopy(GAZETTE_CACHE)

    if supabase:
        try:
            res = supabase.table("gazette").select("data").eq("id", 1).execute()
            if res.data and len(res.data) > 0 and isinstance(res.data[0].get("data"), dict):
                data = res.data[0]["data"]
                for k, v in _default_gazette_dict().items():
                    data.setdefault(k, copy.deepcopy(v))
                GAZETTE_CACHE = data
                return copy.deepcopy(GAZETTE_CACHE)
        except Exception as e:
            print("Ошибка загрузки gazette из Supabase:", e)

    if os.path.exists(GAZETTE_FILE):
        try:
            with open(GAZETTE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            for k, v in _default_gazette_dict().items():
                data.setdefault(k, copy.deepcopy(v))
            save_gazette_data(data)
            return copy.deepcopy(GAZETTE_CACHE)
        except Exception as e:
            print("Ошибка загрузки gazette.json:", e)

    GAZETTE_CACHE = _default_gazette_dict()
    return copy.deepcopy(GAZETTE_CACHE)


# ==========================
# ХРАНИЛИЩЕ И ЛОГИКА ЛИЧНЫХ ДНЕЙ РОЖДЕНИЯ (Supabase: bot_kv)
# ==========================

BIRTHDAYS_FILE_NAME = "birthdays.json"
BIRTHDAYS_FILE = os.path.join(PERSISTENT_DIR, BIRTHDAYS_FILE_NAME)

MONTHS_GENITIVE_BDAY = [
    "", "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря"
]

MAX_DAYS_IN_MONTH = {
    1: 31, 2: 29, 3: 31, 4: 30, 5: 31, 6: 30,
    7: 31, 8: 31, 9: 30, 10: 31, 11: 30, 12: 31
}


def load_birthdays_data():
    data = _kv_load("birthdays", lambda: {"users": {}, "pinned": {}}, BIRTHDAYS_FILE)
    if not isinstance(data, dict):
        data = {}
    data.setdefault("users", {})
    data.setdefault("pinned", {})
    return data


def save_birthdays_data(data):
    _kv_save("birthdays", data, BIRTHDAYS_FILE)


def format_birthday_date(day, month):
    return f"{day} {MONTHS_GENITIVE_BDAY[month]}"


def parse_birthday_deterministic(raw_text):
    t = raw_text.lower().replace("ё", "е").strip(" .!?,")
    m_num = re.match(r'^(\d{1,2})\s*[./\-\s]\s*(\d{1,2})$', t)
    if m_num:
        day, month = int(m_num.group(1)), int(m_num.group(2))
        if 1 <= month <= 12 and 1 <= day <= MAX_DAYS_IN_MONTH[month]:
            return day, month
        return None, None

    t_clean = re.sub(r'(\d{1,2})\s*[-–]?\s*(?:е|ое|ье|го|ого|я)\b', r'\1', t)
    month_patterns = [
        (1, r'\bянвар[ьяею]?|\bянв\b'),
        (2, r'\bфеврал[ьяею]?|\bфев\b'),
        (3, r'\bмарт[аеу]?|\bмар\b'),
        (4, r'\bапрел[ьяею]?|\bапр\b'),
        (5, r'\bма[йяею]\b'),
        (6, r'\bиюн[ьяею]?\b'),
        (7, r'\bиюл[ьяею]?\b'),
        (8, r'\bавгуст[аеу]?|\bавг\b'),
        (9, r'\bсентябр[ьяею]?|\bсент\b|\bсен\b'),
        (10, r'\bоктябр[ьяею]?|\bокт\b'),
        (11, r'\bноябр[ьяею]?|\bнояб\b|\bноя\b'),
        (12, r'\bдекабр[ьяею]?|\bдек\b'),
    ]

    found_month = None
    remaining = t_clean
    for m_num_val, pat in month_patterns:
        match = re.search(pat, remaining)
        if match:
            found_month = m_num_val
            remaining = (remaining[:match.start()] + " " + remaining[match.end():]).strip()
            break

    if not found_month:
        return None, None

    digit_match = re.search(r'\b(\d{1,2})\b', remaining)
    if digit_match:
        day = int(digit_match.group(1))
        if 1 <= day <= MAX_DAYS_IN_MONTH[found_month]:
            return day, found_month
        return None, None

    tokens = re.findall(r'[а-я]+', remaining)
    teens = [
        ("одиннадцат", 11), ("двенадцат", 12), ("тринадцат", 13),
        ("четырнадцат", 14), ("пятнадцат", 15), ("шестнадцат", 16),
        ("семнадцат", 17), ("восемнадцат", 18), ("девятнадцат", 19),
    ]
    tens = [("двадцат", 20), ("тридцат", 30), ("десят", 10)]
    units = [
        ("перв", 1), ("один", 1), ("одн", 1),
        ("втор", 2), ("два", 2), ("две", 2),
        ("трет", 3), ("три", 3),
        ("четверт", 4), ("четыр", 4),
        ("пят", 5), ("шест", 6),
        ("седьм", 7), ("сем", 7),
        ("восьм", 8), ("восем", 8), ("девят", 9),
    ]

    total_day = 0
    matched_any = False
    for tok in tokens:
        matched_tok = False
        for prefix, val in teens + tens + units:
            if tok.startswith(prefix):
                total_day += val
                matched_tok = True
                break
        if matched_tok:
            matched_any = True

    if matched_any and 1 <= total_day <= MAX_DAYS_IN_MONTH[found_month]:
        return total_day, found_month
    return None, None


async def parse_birthday_with_fallback(raw_text):
    day, month = parse_birthday_deterministic(raw_text)
    if day and month:
        return day, month

    prompt = f"""
Извлеки из текста пользователя дату рождения (ТОЛЬКО число и месяц).
Текст пользователя: "{raw_text}"
Ответь СТРОГО чистым JSON: {{"day": 14, "month": 11}} (или null если не разобрать).
"""
    raw, err_msg = await generate_gemini_text_safe(prompt, model_name=MODEL_LITE, fallback_to_lite=False)
    data = parse_json_from_gemini(raw) if raw and not err_msg else None
    if isinstance(data, dict):
        d = data.get("day")
        m = data.get("month")
        if isinstance(d, int) and isinstance(m, int) and 1 <= m <= 12 and 1 <= d <= MAX_DAYS_IN_MONTH[m]:
            return d, m
    return None, None


def build_birthday_message(people, day, month):
    date_label = format_birthday_date(day, month)
    header = "🥂 <b>ИМПЕРАТОРСКИЙ ТОСТ | ДЕНЬ РОЖДЕНИЯ ПРИ ДВОРЕ</b>\n"

    if len(people) == 1:
        p = people[0]
        gender = str(p.get("gender", "")).lower()
        is_male = any(w in gender for w in ["муж", "м", "мужской", "парень", "мальчик"])
        role_word = "Именинник дня" if is_male else "Именинница дня"
        dear_word = "дорогой" if is_male else "дорогая"

        body = (
            f"ㅤㅤ∴ ════ ∴ ✦ ∴ ════ ∴\n\n"
            f"📅 <b>Дата:</b> <i>{date_label}</i>\n"
            f"🎂 <b>{role_word}:</b> <b>{html.escape(p['char_name'])}</b> ({p['mention']})\n"
            f"│────────✤────────│\n\n"
            f"<i>// *Екатерина II поднимает хрустальный бокал шампанского и благосклонно улыбается*</i>\n\n"
            f"Сегодня наш петербургский свет празднует ваш особенный день, {dear_word}! "
            f"От лица всего двора поздравляю вас с днём рождения. Пусть фортуна благоволит вам и на блестящих балах, "
            f"и в тайных интригах, в шкатулке не переводятся ассигнации, а каждый день приносит повод для гордости и радости. "
            f"Поднимаю бокал за ваше здравие и блистательные свершения!\n\n"
            f"ㅤㅤ∴ ════ ∴ ✦ ∴ ════ ∴\n"
            f"<i>С высочайшим благоволением, Императрица Екатерина II 👑</i>"
        )
    else:
        list_lines = "\n".join(f"• <b>{html.escape(p['char_name'])}</b> ({p['mention']})" for p in people)
        body = (
            f"ㅤㅤ∴ ════ ∴ ✦ ∴ ════ ∴\n\n"
            f"📅 <b>Дата:</b> <i>{date_label}</i>\n"
            f"🎂 <b>Наши дорогие именинники дня:</b>\n"
            f"{list_lines}\n"
            f"│────────✤────────│\n\n"
            f"<i>// *Екатерина II поднимает хрустальный бокал шампанского и оглядывает залу*</i>\n\n"
            f"Сегодня наш петербургский свет празднует особенный день! От лица всего двора поздравляю вас с днём рождения, милые мои. "
            f"Пусть фортуна не отворачивается от вас ни на балах, ни в тайных интригах, в кошельке не переводятся ассигнации, "
            f"а перо и шпага всегда служат вам верой и правдой. Поднимаю бокал за ваше здравие и блестящие свершения при дворе!\n\n"
            f"ㅤㅤ∴ ════ ∴ ✦ ∴ ════ ∴\n"
            f"<i>С высочайшим благоволением, Императрица Екатерина II 👑</i>"
        )

    return f"{header}<blockquote expandable>{body}</blockquote>"


async def maybe_ask_birthday_after_first_char(message, user_id, sender_user_id, chat_id):
    chars = get_characters(user_id)
    if len(chars) != 1:
        return
    b_data = load_birthdays_data()
    if str(sender_user_id) in b_data.get("users", {}):
        return

    buttons = InlineKeyboardMarkup([
        [InlineKeyboardButton("🎂 Добавить дату рождения", callback_data=f"bday:ask:{sender_user_id}")],
        [InlineKeyboardButton("❌ Нет, не нужно", callback_data=f"bday:decline:{sender_user_id}")]
    ])
    await message.get_bot().send_message(
        chat_id=chat_id,
        text=(
            "// ✨ Поздравляю с вашей первой анкетой при дворе!\n"
            "Не желаете ли указать вашу <b>личную дату рождения</b> (только число и месяц, к анкете она не привязывается), "
            "чтобы я могла торжественно поздравить вас в этот день?"
        ),
        reply_markup=buttons,
        parse_mode="HTML"
    )


async def scheduled_birthday_loop(app):
    while True:
        try:
            now_msk = get_msk_now()
            today_str = now_msk.strftime("%Y-%m-%d")
            b_data = load_birthdays_data()
            changed = False

            for p_chat_id, p_info in list(b_data.get("pinned", {}).items()):
                if p_info.get("pin_date") != today_str:
                    try:
                        await app.bot.unpin_chat_message(chat_id=int(p_chat_id), message_id=p_info["message_id"])
                    except Exception as e:
                        print("Не удалось открепить вчерашнее поздравление:", e)
                    b_data["pinned"].pop(p_chat_id, None)
                    changed = True

            if now_msk.hour == 0 and now_msk.minute < 5:
                year = now_msk.year
                is_leap = (year % 4 == 0 and (year % 100 != 0 or year % 400 == 0))
                grouped_by_chat = {}
                gazette_chat = load_gazette_data().get("gazette_chat_id")
                all_chars_db = load_characters()

                for tg_uid_str, u in b_data.get("users", {}).items():
                    if u.get("declined") or not u.get("day") or not u.get("month"):
                        continue
                    if u.get("last_congratulated_year") == year:
                        continue

                    u_day, u_month = u["day"], u["month"]
                    is_today = (u_day == now_msk.day and u_month == now_msk.month)
                    is_feb29_fallback = (
                        not is_leap and u_day == 29 and u_month == 2
                        and now_msk.month == 2 and now_msk.day == 28
                    )
                    if not (is_today or is_feb29_fallback):
                        continue

                    raw_chat_id = u.get("chat_id")
                    if raw_chat_id and int(raw_chat_id) < 0:
                        target_chat_id = int(raw_chat_id)
                    elif gazette_chat:
                        target_chat_id = int(gazette_chat)
                    else:
                        continue

                    chars = get_characters(u.get("user_key", ""))
                    if not chars:
                        chars = get_characters(f"{target_chat_id}:{tg_uid_str}")
                    if not chars:
                        for k, v in all_chars_db.items():
                            if not k.endswith("_active") and k.endswith(f":{tg_uid_str}") and v:
                                chars = v
                                break

                    first_char = chars[0] if chars else None
                    char_name = first_char.get("name") if first_char else None
                    if not char_name or char_name == "—":
                        char_name = u.get("first_name", "Гость")
                    gender = first_char.get("gender", "") if first_char else ""

                    uname = u.get("username")
                    mention = f"@{uname.lstrip('@')}" if uname else f'<a href="tg://user?id={u["tg_user_id"]}">{html.escape(char_name)}</a>'

                    grouped_by_chat.setdefault(target_chat_id, []).append({
                        "tg_uid_str": tg_uid_str,
                        "char_name": char_name,
                        "gender": gender,
                        "mention": mention,
                    })

                for t_chat_id, people in grouped_by_chat.items():
                    try:
                        msg_text = build_birthday_message(people, now_msk.day, now_msk.month)
                        sent_msg = await app.bot.send_message(chat_id=t_chat_id, text=msg_text, parse_mode="HTML")
                        try:
                            await app.bot.pin_chat_message(chat_id=t_chat_id, message_id=sent_msg.message_id, disable_notification=False)
                            b_data["pinned"][str(t_chat_id)] = {"message_id": sent_msg.message_id, "pin_date": today_str}
                        except Exception as e:
                            print("Не удалось закрепить поздравление с ДР:", e)

                        for p in people:
                            b_data["users"][p["tg_uid_str"]]["last_congratulated_year"] = year
                        changed = True
                    except Exception as e:
                        print(f"Ошибка отправки поздравления в чат {t_chat_id}:", e)

            if changed:
                save_birthdays_data(b_data)
        except Exception as e:
            print("Ошибка в планировщике дней рождения:", e)

        await asyncio.sleep(30)


async def publish_weekly_gazette(bot, target_chat_id=None):
    """Генерирует и публикует газету с подтяжкой реальных Грандиозных событий и новостей из лора."""
    g_data = load_gazette_data()
    chat_to_send = target_chat_id or g_data.get("gazette_chat_id")

    if not chat_to_send:
        print("Ошибка публикации газеты: Чат для газеты не привязан!")
        return False, "Чат для газеты еще не привязан! Напишите /чат_газеты в ролевой группе."

    approved_ads = g_data.get("approved_ads", [])
    ads_text = "\n".join(f"• <i>{ad['author_name']}:</i> «{ad['text']}»" for ad in approved_ads) if approved_ads else "• <i>На текущую неделю особых объявлений от жителей столицы не поступало.</i>"

    world_events_ctx = get_world_lore_for_prompt(chat_to_send, include_canon=False)
    date_str = get_msk_now().strftime("%d.%m.") + "1838г."
    date_season_info = get_current_season_info()
    biz_names = ", ".join(f"«{b.get('name')}» ({b.get('type')})" for b in CITY_BUSINESSES[:6]) or "нет"

    prompt = f"""
Ты — главный редактор газеты «Санкт-Петербургские Ведомости» в 1838 году.
Сгенерируй еженедельный номер газеты за дату: {date_str}.
ОБЯЗАТЕЛЬНО уложись в 2800–3500 символов целиком, чтобы всё красиво влезло в одно сообщение!

🗓️ ДАТА И СЕЗОН: {date_season_info}.
🏛️ ЗАВЕДЕНИЯ СТОЛИЦЫ: {biz_names}.

📜 РЕАЛЬНЫЕ ГРАНДИОЗНЫЕ СОБЫТИЯ И СЛУХИ В РОЛЕВОЙ (можешь отразить самые громкие из них в светской хронике, но НИЧЕГО не выдумывай про игроков сверх написанного здесь!):
{world_events_ctx}

📣 ОДОБРЕННЫЕ ОБЪЯВЛЕНИЯ ЖИТЕЛЕЙ:
{ads_text}

ПРАВИЛА:
1. Подневный прогноз погоды на неделю (Пн–Вс) по сезону ({date_season_info}).
2. Про игроков — ТОЛЬКО реальные факты из Грандиозных событий выше и Одобренных объявлений (не додумывай!).
3. Без законов и указов правительства.
4. Заголовок СНАРУЖИ цитаты:
<b>📰 САНКТ-ПЕТЕРБУРГСКИЕ ВЕДОМОСТИ | Выпуск от {date_str}</b>
Содержимое внутри ОДНОГО <blockquote expandable> ... </blockquote> с 7 разделами:
1. ☀️ Подневный прогноз погоды
2. 🎭 Светская хроника, балы и громкие события столицы
3. 🚔 Происшествия и криминальная хроника (НПС)
4. 🌍 Заграничные и имперские вести 1838 года
5. 🛍️ Коммерческий вестник (упомяни 1–2 заведения из реестра)
6. 📣 Частные объявления жителей:
{ads_text}
7. 👗 Столичный вестник моды

ТЕХНИЧЕСКОЕ ТАБУ: ТОЛЬКО <i>, <b>, <u>, <s>, <strong>, <blockquote> (никаких <h1>-<h6>, <p>, <div>, <span>, <br>, <ul>, <li>).
"""
    try:
        gazette_text, err_msg = await generate_gemini_text_safe(prompt, model_name=MODEL_SMART, fallback_to_lite=True)
        if err_msg:
            return False, err_msg
        if not gazette_text:
            return False, "ИИ не сгенерировал текст газеты."

        gazette_text = re.sub(r'\*\*(.+?)\*\*', r'<b>\1</b>', gazette_text)
        gazette_text = re.sub(r'</?(?:h[1-6]|div|span|ul|ol)\s*[^>]*>', '', gazette_text, flags=re.IGNORECASE)
        gazette_text = re.sub(r'<li\s*[^>]*>', '• ', gazette_text, flags=re.IGNORECASE)
        gazette_text = re.sub(r'</li>', '\n', gazette_text, flags=re.IGNORECASE)
        gazette_text = re.sub(r'</?p\s*[^>]*>', '\n\n', gazette_text, flags=re.IGNORECASE)
        gazette_text = re.sub(r'<br\s*/?>', '\n', gazette_text, flags=re.IGNORECASE)
        gazette_text = re.sub(r'\n{3,}', '\n\n', gazette_text).strip()

        last_pinned = g_data.get("last_pinned_msg_id")
        if last_pinned:
            try:
                await bot.unpin_chat_message(chat_id=chat_to_send, message_id=last_pinned)
            except Exception as e:
                print("Не удалось открепить старую газету:", e)

        if len(gazette_text) <= 4000:
            try:
                sent_msg = await bot.send_message(chat_id=chat_to_send, text=gazette_text, parse_mode="HTML")
            except TelegramError as html_err:
                print("Ошибка HTML при отправке газеты, отправляю текстом:", html_err)
                sent_msg = await bot.send_message(chat_id=chat_to_send, text=re.sub(r'<[^>]+>', '', gazette_text)[:4000])
        else:
            sent_msg = None
            for idx_c in range(0, len(gazette_text), 3500):
                chunk = gazette_text[idx_c:idx_c + 3500]
                msg_part = f"<blockquote expandable>{chunk}</blockquote>" if "<blockquote" not in chunk else chunk
                try:
                    m = await bot.send_message(chat_id=chat_to_send, text=msg_part, parse_mode="HTML")
                except TelegramError:
                    m = await bot.send_message(chat_id=chat_to_send, text=re.sub(r'<[^>]+>', '', chunk))
                if idx_c == 0:
                    sent_msg = m

        if sent_msg:
            try:
                await bot.pin_chat_message(chat_id=chat_to_send, message_id=sent_msg.message_id)
                g_data["last_pinned_msg_id"] = sent_msg.message_id
            except Exception as e:
                print("Не удалось закрепить новую газету:", e)

        g_data["approved_ads"] = []

        summary_prompt = f"Сделай ОДНО короткое, красивое предложение-выжимку главных новостей этого выпуска газеты 1838 года:\n{gazette_text[:1000]}"
        sum_res, _ = await generate_gemini_text_safe(summary_prompt, model_name=MODEL_LITE, fallback_to_lite=False)
        short_summary = sum_res.replace("\n", " ") if sum_res else f"Свежий выпуск Санкт-Петербургских Ведомостей от {date_str}."

        g_data["archive"].append({"date": date_str, "summary": short_summary, "deleted": False})
        save_gazette_data(g_data)
        return True, "Газета успешно напечатана, отправлена и закреплена!"

    except Exception as e:
        print("Ошибка при выпуске газеты:", e)
        return False, f"Ошибка при генерации газеты: {e}"


# ==========================
# Новогодние / Зимние мини-события раз в 2 дня (09:00–12:00 МСК)
# ==========================

async def generate_holiday_mini_event(bot, target_chat_id):
    """Генерирует в стиле самой Кати живое зимнее/новогоднее городское мини-событие и шлёт в чат."""
    wl = load_world_lore(target_chat_id)
    prev_list = wl.get("holiday_history", [])[-6:]
    prev_text = "\n".join(f"- {p}" for p in prev_list) if prev_list else "Ещё не было."
    season_info = get_current_season_info()

    prompt = f"""
Ты — императрица Екатерина II в своём обычном стиле: величественная, живая, с лёгкой царской иронией, начинаешь сообщение с «//».
На дворе зимний праздничный сезон в Петербурге 1838 года ({season_info}).
Придумай КОРОТКОЕ атмосферное зимнее / новогоднее мини-событие на улицах или площадях Петербурга (2–4 предложения), которое станет приятным поводом для игроков пойти туда и поролить.

Примеры идей (НЕ повторяй уже бывшие!):
- На Дворцовой или Сенатской площади нарядили огромную ель с фонариками и лентами.
- На льду Невы открыли блестящий каток с факелами и горячим сбитнем.
- На Невский завезли диковинные южные мандарины, жареные каштаны и расписные пряники.
- У Аничкова моста устроили ледяные горки и катания на расписных тройках.
- Городские музыканты играют вальсы у Адмиралтейства, падает пушистый снег.

Что уже было недавно (НЕ повторяйся):
{prev_text}

Напиши строго от лица Екатерины II в её стиле (с `//` в начале), живо приглашая петербуржцев взглянуть или прогуляться. Без списков и хештегов.
"""
    msg_text, err = await generate_gemini_text_safe(prompt, model_name=MODEL_SMART, fallback_to_lite=True)
    if err or not msg_text:
        return False, err or "Не удалось сгенерировать мини-событие."

    if not msg_text.startswith("//"):
        msg_text = "// " + msg_text

    await bot.send_message(chat_id=target_chat_id, text=msg_text)

    wl["last_holiday_date"] = get_msk_now().strftime("%Y-%m-%d")
    hist = wl.setdefault("holiday_history", [])
    hist.append(msg_text[:160])
    wl["holiday_history"] = hist[-10:]
    save_world_lore(target_chat_id, wl)
    return True, msg_text


async def scheduled_monday_gazette_loop(app):
    warned_missing_chat = None
    while True:
        try:
            now_msk = get_msk_now()
            today_str = now_msk.strftime("%Y-%m-%d")
            if now_msk.weekday() == 0 and now_msk.hour >= 9:
                g_data = load_gazette_data()
                if not g_data.get("gazette_chat_id"):
                    if warned_missing_chat != today_str:
                        print("[Газета] Понедельник >= 09:00 МСК, но gazette_chat_id не привязан (/чат_газеты)!")
                        warned_missing_chat = today_str
                elif g_data.get("last_auto_issue_date") != today_str:
                    print("Запуск планового автовыпуска понедельничной газеты...")
                    ok, err_info = await publish_weekly_gazette(app.bot)
                    if ok:
                        g_data = load_gazette_data()
                        g_data["last_auto_issue_date"] = today_str
                        save_gazette_data(g_data)
                    else:
                        print("[Газета] Ошибка автовыпуска:", err_info)
                        await asyncio.sleep(300)
        except Exception as e:
            print("Ошибка в фоновом планировщике газеты:", e)
        await asyncio.sleep(30)


async def scheduled_holiday_events_loop(app):
    """Каждые 2 дня с 09:00 до 12:00 МСК отправляет зимнее/новогоднее мини-событие, если режим включён."""
    while True:
        try:
            now_msk = get_msk_now()
            if 9 <= now_msk.hour < 12:
                # В понедельник пропускаем первые 15 минут, чтобы газета спокойно ушла в 09:00
                if not (now_msk.weekday() == 0 and now_msk.hour == 9 and now_msk.minute < 15):
                    g_chat = load_gazette_data().get("gazette_chat_id")
                    if g_chat:
                        wl = load_world_lore(int(g_chat))
                        if wl.get("holiday_enabled", True):
                            last_str = wl.get("last_holiday_date") or ""
                            should_send = False
                            if not last_str:
                                should_send = True
                            else:
                                try:
                                    last_dt = datetime.date.fromisoformat(last_str)
                                    if (now_msk.date() - last_dt).days >= 2:
                                        should_send = True
                                except Exception:
                                    should_send = True

                            if should_send:
                                ok, info = await generate_holiday_mini_event(app.bot, int(g_chat))
                                if not ok:
                                    print("[Праздник] Ошибка мини-события:", info)
                                    await asyncio.sleep(300)
        except Exception as e:
            print("Ошибка в планировщике новогодних мини-событий:", e)
        await asyncio.sleep(60)


async def scheduled_pending_duels_loop(app):
    """Раз в минуту проверяет истёкшие (1 час тишины) автовызовы на дуэль."""
    while True:
        try:
            await cleanup_expired_pending_duels(app.bot)
        except Exception as e:
            print("Ошибка очистки просроченных дуэлей:", e)
        await asyncio.sleep(60)


async def post_init(application: Application) -> None:
    try:
        await application.bot.set_my_commands([
            BotCommand("help", "Свод всех команд и правил"),
            BotCommand("lore", "Лор мира и персонажей"),
            BotCommand("npc", "Отыгрыш за НПС (/нпс [кто]: [пост])"),
            BotCommand("npcs", "Реестр столичных НПС"),
            BotCommand("scene", "Что сейчас происходит в ролевой"),
            BotCommand("search", "Поиск в интернете со ссылками"),
            BotCommand("art", "Нарисовать картину (ИИ)"),
            BotCommand("studio", "Арт-студия персонажа"),
            BotCommand("anketa", "Моя анкета, лор и мнение Кати"),
            BotCommand("my_chars", "Выбор персонажа, ДР, мнение Кати"),
            BotCommand("new_anketa", "Создать новую анкету"),
            BotCommand("edit_anketa", "Изменить анкету"),
            BotCommand("relations", "Подробное отношение Кати ко мне"),
            BotCommand("reestr", "Реестр участников и заведений"),
            BotCommand("letter", "Написать изысканное письмо"),
            BotCommand("gletter", "Написать групповое письмо"),
            BotCommand("event", "Сгенерировать ролевое событие"),
            BotCommand("advice", "Совет по отыгрышу и этикету"),
            BotCommand("duel", "Вызвать на дуэль (@username)"),
            BotCommand("stats", "Дуэльная статистика персонажа"),
            BotCommand("rules", "Законы и правила ролевой"),
            BotCommand("create_business", "Зарегистрировать заведение"),
            BotCommand("close_business", "Закрыть своё заведение"),
            BotCommand("gazette_ad", "Подать объявление в газету"),
            BotCommand("gazette_archive", "Архив газет столицы"),
            BotCommand("report", "Отправить репорт разработчику"),
            BotCommand("clear", "Очистить память диалога с Катей"),
        ])
    except Exception as e:
        print("Не удалось установить меню команд:", e)

    # Инициализируем красивый Общий канон 1838 из lore.txt для главного чата, если ещё не создан
    try:
        g_chat = load_gazette_data().get("gazette_chat_id")
        if g_chat:
            await ensure_canon_initialized(int(g_chat), LORE)
    except Exception as e:
        print("Ошибка инициализации канона при старте:", e)

    for coro in (
        scheduled_monday_gazette_loop(application),
        scheduled_birthday_loop(application),
        scheduled_holiday_events_loop(application),
        scheduled_pending_duels_loop(application),
    ):
        task = asyncio.create_task(coro)
        BACKGROUND_TASKS.add(task)
        task.add_done_callback(BACKGROUND_TASKS.discard)


async def global_error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    err = context.error
    if isinstance(err, (NetworkError, TimedOut)):
        print(f"[Сетевое предупреждение]: Кратковременный сбой связи с серверами Telegram: {err}")
        return
    if isinstance(err, Conflict):
        print("[Критическая ошибка]: Запущено две копии бота одновременно с одним токеном!")
        return
    print(f"[Непредвиденная ошибка бота]: {err}")
    # ==========================
# Интерактивный /помощь с кнопками и База знаний команд для Кати
# ==========================

COMMANDS_KNOWLEDGE = """
СПРАВОЧНИК ТВОИХ КОМАНД (подсказывай игрокам, если спрашивают, как что-то сделать):
- Анкеты и Статусы: /новая_анкета (создать героя), /анкета (посмотреть свою анкету, удалить, открыть лор и мнение Кати), /мои_персонажи (переключиться между героями, указать дату рождения, удалить анкету), /изменить_анкету (поправить поля), /выбрать_персонажа [№], /удалить_персонажа, /добавить_статус (внести временный, постоянный статус, слух или трагедию), /удалить_статус, /отношения_кати.
- НПС и Семья: /нпс [кто]: [пост] (отыграть за любого НПС, отца, мачеху или лавочника; при реплае на их ответ диалог продолжается сам!), /нпс_реестр или /реестр_нпс (посмотреть всех жителей и некролог).
- Лор и Сцена: /лор (открыть общий лор и лор персонажей), /лор [Имя] или «лор Имя», /слухи или «что известно свету» (Анти-МГ сводка только открытой молвы Петербурга), «Катя, добавь в лор [раздел/слухов] ...», /сцена или «Катя, что происходит?» / «где все?» (2 цитаты: параллельные сцены ролевой и флуд), «Катя, забудь про это» (откат 1 поста) и /откат_сцены / «Катя, откати сцену» (массовый откат ветки).
- Оценка и Помощь: реплай на чужой пост или фото с вопросом «Кать, а так можно?» (проверка по правилам 1838 года), /правила, /пункт [№], /совет [вопрос] (совет по отыгрышу).
- Заведения: /создать_бизнес (открыть заведение), /реестр (участники, заведения и НПС с кнопками), /заведение [номер/название] (открыть карточку с фото Снаружи/Внутри, меню и ценами и управлением для владельца), /закрыть_бизнес.
- Дуэли и События: /дуэль @username (вызвать на дуэль — плюс Катя сама ловит вызов из РП-поста!), /дуэль_победа, /дуэль_поражение, /дуэль_отмена, /статистика, /event (случайное ролевое событие).
- Письма и Газета: /письмо (составить дореформенное письмо), /групповое_письмо, /редакция [текст] (подать объявление в газету), /архив_газет.
- Арт и Поиск: /студия (настройка внешности, стиля и режима для артов — требуется сдать короткий тест в ЛС), /арт [описание], /поиск [запрос].
- - Прочее: /лико [смайлик] (выбрать свой смайлик для созыва), /приказ / /зов / /созыв / /все [повод] (созыв всех участников для админов), /репорт [текст] (написать разработчику), /clear (очистить личную память диалога).
"""


def build_help_view(owner_id, category="menu", is_admin_flag=False):
    categories = {
        "menu": (
            "<b>📜 ИМПЕРАТОРСКИЙ ПУТЕВОДИТЕЛЬ ПО КОМАНДАМ (1838)</b>\n"
            "<i>Нажмите на нужный раздел ниже, чтобы посмотреть команды и живые фразы:</i>",
            None
        ),
        "anketa": (
            "<b>👤 Анкеты, Персонажи и Отношения</b>\n"
            "• <code>/новая_анкета</code> (<code>/new_anketa</code>) — подать анкету нового героя.\n"
            "• <code>/анкета</code> (<code>моя анкета</code>) — ваша анкета + кнопки Лора, Мнения Кати, Заведения и Удаления.\n"
            "• <code>/мои_персонажи</code> (<code>/my_chars</code>) — смена активного героя, личная дата рождения, мнение Кати и удаление.\n"
            "• <code>/изменить_анкету</code> (<code>/edit_anketa</code>) — изменить или дополнить поля анкеты.\n"
            "• <code>/выбрать_персонажа [№]</code> / <code>/удалить_персонажа [№]</code>.\n"
            "• <code>/отношения_кати</code> (<code>/relations</code>) — шкала и история отношения Екатерины к вам.\n"
            "• <code>/добавить_статус</code> / <code>/удалить_статус</code> — статусы и слухи в анкете.",
        ),
        "npc": (
            "<b>🎭 Неигровые Персонажи (НПС) и Семья</b>\n"
            "• <code>/нпс [Кто]: [Пост]</code> — вызвать НПС (например: <code>/нпс Отец: *вошёл в кабинет* — Батюшка, вы звали?</code>).\n"
            "• <b>Продолжение диалога:</b> просто отвечайте (Reply) на ответ НПС — Катя продолжит отыгрывать за него без новых команд!\n"
            "• <b>Фото и наряды:</b> можно прикрепить фото/альбом с подписью <code>/нпс ...</code> — НПС оценит ваш образ.\n"
            "• <code>/нпс_реестр</code> (или кнопка в <code>/реестр</code>) — досье на жителей города и столичный некролог.",
        ),
        "lore": (
            "<b>📜 Лор мира, Персонажей и Сцена</b>\n"
            "• <code>/лор</code> (<code>/lore</code>) — меню: <b>Обычный лор</b> и <b>Лор персонажей</b>.\n"
            "• <code>/лор [Имя]</code> или просто <code>лор [Имя]</code> — сразу открыть лор конкретного героя.\n"
            "• <code>/слухи</code> (<code>что известно свету</code>) — Анти-МГ сводка только публичной молвы.\n"
            "• <code>Катя, добавь в лор [детства / болезней / дуэлей / репутации / отношений / слухов] ...</code>.\n"
            "• <code>/сцена</code> (или <code>Катя, что происходит?</code> / <code>где все?</code>) — 2 цитаты: ролевые сцены и флуд.\n"
            "• <code>/откат_сцены</code> (или реплаем <code>Катя, откати сцену</code>) — откат нескольких постов ветки.",
        ),
        "biz": (
            "<b>🏢 Заведения и Реестр столицы</b>\n"
            "• <code>/реестр</code> (<code>/reestr</code>) — участники, заведения и НПС Петербурга с интерактивными кнопками.\n"
            "• <code>/создать_бизнес</code> (<code>/create_business</code>) — зарегистрировать своё заведение.\n"
            "• <code>/заведение [номер или название]</code> — открыть карточку (фото, меню, управление).\n"
            "• <code>/закрыть_бизнес</code> (<code>/close_business</code>) — закрыть своё заведение.",
        ),
        "duels": (
            "<b>⚔️ Дуэли, События и Советы</b>\n"
            "• <code>/дуэль @username</code> (<code>/duel @username</code>) — вызвать на дуэль.\n"
            "• <code>/дуэль_победа</code> / <code>/дуэль_поражение</code> / <code>/дуэль_отмена</code> — подвести итог.\n"
            "• <code>/статистика</code> (<code>/stats</code>) — история дуэлей персонажа.\n"
            "• <code>/event</code> (<code>/событие</code>) — сгенерировать ролевое происшествие.\n"
            "• <code>/совет [вопрос]</code> (<code>/advice</code>) — совет по этикету 1838 года.",
        ),
        "letters": (
            "<b>💌 Письма и «Санкт-Петербургские Ведомости»</b>\n"
            "• <code>/письмо</code> (<code>/letter</code>) — дореформенное письмо с ѣ и ъ.\n"
            "• <code>/групповое_письмо</code> (<code>/gletter</code>) — рассылка писем группе.\n"
            "• <code>/редакция [текст]</code> (<code>/gazette_ad</code>) — подать объявление в еженедельную газету.\n"
            "• <code>/архив_газет</code> (<code>/gazette_archive</code>) — архив прошлых номеров.",
        ),
        "art": (
            "<b>🎨 Арт-студия, Поиск и Прочее</b>\n"
            "• <code>/лико [смайлик]</code> — посмотреть или выбрать свой смайлик для созыва.\n"
            "• <code>/студия</code> (<code>/studio</code>) — настройка внешности, стиля и формата для артов.\n"
            "• <code>/арт [описание]</code> (<code>/нарисуй</code>) — нарисовать картину.\n"
            "• <code>/поиск [запрос]</code> (<code>/search</code>) — поиск в интернете с источниками.\n"
            "• <code>/правила</code>, <code>/пункт [№]</code> — свод правил ролевой.\n"
            "• <code>/репорт [текст]</code> — обращение разработчику.\n"
            "• <code>/clear</code> — очистить память личного диалога.",
        ),
        "phrases": (
            "<b>💬 Живые фразы для общения с Катей</b>\n"
            "• <b>Reply на чужой пост/фото:</b> <i>«Кать, а так можно?»</i> — проверка по правилам эпохи.\n"
            "• <b>Reply на свой РП-пост:</b> <i>«Катя, забудь про это»</i> — откат действия.\n"
            "• <b>Обстановка:</b> <i>«Катя, что происходит?»</i> / <i>«Катя, где все?»</i>.\n"
            "• <b>Быстрый лор:</b> <i>«лор Имя»</i>.\n"
            "• <b>Оффтоп:</b> начинай сообщение с <code>//</code> или <code>((</code>.",
        ),
        "admin": (
            "<b>👑 Полномочия модерации и владельцев</b>\n"
            "• <code>/приказ</code>, <code>/зов</code>, <code>/созыв</code>, <code>/собрание</code>, <code>/все</code>, <code>/all [повод]</code> — общий созыв участников группы смайликами.\n"
            "• <code>/сказать [текст]</code> / <code>/объявить [текст]</code> (в ЛС) — передать слово Екатерины в группу (с автозакрепом).\n"
            "• <code>Катя, измени в общем лоре ...</code> / <code>Катя, измени в лоре персонажа [Имя] ...</code>.\n"
            "• <code>/праздник_вкл</code> / <code>/праздник_выкл</code> / <code>/мини_событие</code>.\n"
            "• <code>/добавить_анкету</code>, <code>/удалить_анкету @ник [№]</code>.\n"
            "• <code>/сбросить_отношения [@ник]</code>, <code>/дать_достижение</code>.\n"
            "• <code>/дуэль_исход @победитель @проигравший</code>, <code>/дуэль_сброс</code>.\n"
            "• <code>/чат_газеты</code>, <code>/выпуск_газеты</code>, <code>/удалить_газету [№]</code>.\n"
            "• <code>/отношение @ник [директива]</code>, <code>/директивы</code>.\n"
            "• <code>/админы</code>, <code>/добавить_админа</code>, <code>/удалить_админа</code>.",
        ),
    }

    rows = [
        [
            InlineKeyboardButton("👤 Анкеты", callback_data=f"help:anketa:{owner_id}"),
            InlineKeyboardButton("🎭 НПС и Семья", callback_data=f"help:npc:{owner_id}"),
        ],
        [
            InlineKeyboardButton("📜 Лор и Сцена", callback_data=f"help:lore:{owner_id}"),
            InlineKeyboardButton("🏢 Заведения и Реестр", callback_data=f"help:biz:{owner_id}"),
        ],
        [
            InlineKeyboardButton("⚔️ Дуэли и События", callback_data=f"help:duels:{owner_id}"),
            InlineKeyboardButton("💌 Письма и Газета", callback_data=f"help:letters:{owner_id}"),
        ],
        [
            InlineKeyboardButton("🎨 Арт и Поиск", callback_data=f"help:art:{owner_id}"),
            InlineKeyboardButton("💬 Живые фразы", callback_data=f"help:phrases:{owner_id}"),
        ],
    ]
    if is_admin_flag:
        rows.append([InlineKeyboardButton("👑 Админ-команды", callback_data=f"help:admin:{owner_id}")])

    if category != "menu":
        rows.append([
            InlineKeyboardButton("⬅️ В главное меню", callback_data=f"help:menu:{owner_id}"),
            InlineKeyboardButton("❌ Закрыть", callback_data=f"reg:close:{owner_id}"),
        ])
    else:
        rows.append([InlineKeyboardButton("❌ Закрыть", callback_data=f"reg:close:{owner_id}")])

    content = categories.get(category, categories["menu"])[0]
    if category == "menu":
        text_out = f"{content}"
    else:
        text_out = f"<blockquote expandable>{content}</blockquote>"
    return text_out, InlineKeyboardMarkup(rows)


# ==========================
# Глобальные вспомогательные функции реестра, кэша и достижений
# ==========================

USERNAME_CACHE = {}
ACTIVE_DUELS = {}
ALBUM_BUFFER = {}


def get_all_active_characters(filter_chat_id=None):
    data = load_characters()
    active_chars = []
    for key in data:
        if key.endswith("_active"):
            continue
        if filter_chat_id and not key.startswith(f"{filter_chat_id}:"):
            continue
        uid = str(key)
        index = data.get(uid + "_active", None)
        characters = data.get(uid, [])
        if characters:
            if index is not None and 0 <= index < len(characters):
                active_chars.append((uid, characters[index]))
            else:
                active_chars.append((uid, characters[0]))
    return active_chars


def get_global_society_registry(filter_chat_id=None):
    active_chars = get_all_active_characters(filter_chat_id=filter_chat_id)
    if not active_chars:
        return "В реестре высшего света пока пусто."

    registry = "🏰 ГЛОБАЛЬНЫЙ СВЕТСКИЙ РЕЕСТР ПЕТЕРБУРГА (1838):\n"
    for uid, char in active_chars:
        clean_expired_statuses_and_rumors(char)
        name = char.get("name", "Неизвестный")
        title = char.get("title", "—")
        estate = char.get("estate", "—")
        occupation = char.get("occupation", "—")
        changes = char.get("changes", {})

        statuses = []
        for k in ["permanent", "temporary", "achievements", "tragedies", "rumors"]:
            if k in changes and changes[k]:
                statuses.extend(changes[k])

        status_info = f" | Статусы/слухи: {', '.join(statuses)}" if statuses else ""
        connections_info = f" | Связи: {char.get('connections', '—')}" if char.get('connections') else ""
        registry += f"- {title} {name} ({estate}, деятельность: {occupation}){status_info}{connections_info}\n"
    return registry


async def edit_character_sheet_with_ai(current_char, user_changes_text):
    prompt = f"""
У нас есть существующая анкета персонажа (XIX век) в формате JSON:
{json.dumps(current_char, ensure_ascii=False, indent=2)}

Пользователь передал следующие изменения или дополнения для этой анкеты:
"{user_changes_text}"

Твоя задача — обновить поля персонажа с учетом этих изменений.
Верни СТРОГО обновленный JSON со всеми теми же ключами:
name, age, gender, title, estate, nationality, family, appearance, personality, history, occupation, likes, dislikes, allergies, phobias, skills_hobbies, connections.
"""
    raw, err_msg = await generate_gemini_text_safe(prompt, model_name=MODEL_LITE, fallback_to_lite=False)
    updated_data = parse_json_from_gemini(raw) if raw and not err_msg else None
    if not isinstance(updated_data, dict):
        return current_char
    for key in [
        "lore_id", "changes", "achievement_times", "status_times", "stats", "katya_relationship",
        "art_appearance", "art_appearance_en", "art_appearance_en_src",
        "art_style", "art_aspect_ratio", "art_prompt_mode", "direct_settings", "art_extra_prompts",
        "family_bonds"
    ]:
        if key in current_char:
            updated_data[key] = current_char[key]
    return updated_data


ALL_ACHIEVEMENTS = {
    "Перо не знает усталости": "Написать письма (ступенчатое)",
    "Любимчик фортуны": "Получить удачный исход в ролевых событиях",
    "Законодатель столичной моды": "Прислать Кате на оценку наряды через картинки",
    "Любимец императрицы": "Написать Кате суммарно сообщения",
    "Мастер дуэльных интриг": "Получить средний или кризисный масштаб конфликта либо участвовать в дуэлях",
    "Любимец петербургских сплетен": "Накопить в разделе слухов анкеты записей",
    "Ночной призрак Фонтанки": "Отправить боту сообщения в ночное время (01:00 - 05:00)",
    "Знаток императорских уставов": "Обратиться к правилам ролевой через ключевые слова",
    "Любитель чистых страниц": "Использовать команду сброса памяти (/clear)",
    "Мастер груптрик": "Отправить групповое письмо сразу трём и более адресатам",
    "Хроничар светских перемен": "Успешно добавить в анкету персонажа любые статусы",
    "Эстет городских трущоб и балов": "Сгенерировать ролевые события в разных темах",
    "Повелитель вееров и реплик": "Написать суммарно реплик в диалоге с ботом",
    "Таинственный незнакомец": "Сменить активного персонажа",
    "Путник ночных дорог": "Сгенерировать ролевое событие в ночное время суток",
    "Именитый гильдеец": "Зарегистрировать собственное заведение в Петербурге"
}


def award_achievement_to_char(char, achievement_name):
    if "changes" not in char:
        char["changes"] = {"permanent": [], "temporary": [], "achievements": [], "tragedies": [], "rumors": []}
    if "achievement_times" not in char:
        char["achievement_times"] = {}
    ach_list = char["changes"].get("achievements", [])
    if achievement_name not in ach_list:
        ach_list.append(achievement_name)
        char["changes"]["achievements"] = ach_list
        char["achievement_times"][achievement_name] = time.time()
        return True
    return False


def check_character_achievements(user_id, char, stat_key, amount=1, sub_category=None):
    if not char:
        return []
    if "stats" not in char:
        char["stats"] = {}

    char["stats"][stat_key] = char["stats"].get(stat_key, 0) + amount
    if sub_category:
        if "sub_stats" not in char["stats"]:
            char["stats"]["sub_stats"] = {}
        if isinstance(sub_category, list):
            for sc in sub_category:
                char["stats"]["sub_stats"][sc] = True
        else:
            char["stats"]["sub_stats"][sub_category] = True

    unlocked = []
    letters_count = char["stats"].get("letters_written", 0)
    if letters_count >= 30 and award_achievement_to_char(char, "Перо не знает усталости (III степень)"):
        unlocked.append("Перо не знает усталости (III степень)")
    elif letters_count >= 15 and award_achievement_to_char(char, "Перо не знает усталости (II степень)"):
        unlocked.append("Перо не знает усталости (II степень)")
    elif letters_count >= 5 and award_achievement_to_char(char, "Перо не знает усталости (I степень)"):
        unlocked.append("Перо не знает усталости (I степень)")

    luck_count = char["stats"].get("luck_success", 0)
    if luck_count >= 15 and award_achievement_to_char(char, "Любимчик фортуны (III степень)"):
        unlocked.append("Любимчик фортуны (III степень)")
    elif luck_count >= 8 and award_achievement_to_char(char, "Любимчик фортуны (II степень)"):
        unlocked.append("Любимчик фортуны (II степень)")
    elif luck_count >= 3 and award_achievement_to_char(char, "Любимчик фортуны (I степень)"):
        unlocked.append("Любимчик фортуны (I степень)")

    outfits_count = char["stats"].get("outfits_sent", 0)
    if outfits_count >= 15 and award_achievement_to_char(char, "Законодатель столичной моды (III степень)"):
        unlocked.append("Законодатель столичной моды (III степень)")
    elif outfits_count >= 8 and award_achievement_to_char(char, "Законодатель столичной моды (II степень)"):
        unlocked.append("Законодатель столичной моды (II степень)")
    elif outfits_count >= 3 and award_achievement_to_char(char, "Законодатель столичной моды (I степень)"):
        unlocked.append("Законодатель столичной моды (I степень)")

    msg_count = char["stats"].get("messages_to_katya", 0)
    if msg_count >= 150 and award_achievement_to_char(char, "Любимец императрицы (III степень)"):
        unlocked.append("Любимец императрицы (III степень)")
    elif msg_count >= 70 and award_achievement_to_char(char, "Любимец императрицы (II степень)"):
        unlocked.append("Любимец императрицы (II степень)")
    elif msg_count >= 30 and award_achievement_to_char(char, "Любимец императрицы (I степень)"):
        unlocked.append("Любимец императрицы (I степень)")

    if char["stats"].get("duels_conflicts", 0) >= 3 and award_achievement_to_char(char, "Мастер дуэльных интриг"):
        unlocked.append("Мастер дуэльных интриг")
    if len(char.get("changes", {}).get("rumors", [])) >= 3 and award_achievement_to_char(char, "Любимец петербургских сплетен"):
        unlocked.append("Любимец петербургских сплетен")
    if char["stats"].get("night_messages", 0) >= 5 and award_achievement_to_char(char, "Ночной призрак Фонтанки"):
        unlocked.append("Ночной призрак Фонтанки")
    if char["stats"].get("rules_checked", 0) >= 5 and award_achievement_to_char(char, "Знаток императорских уставов"):
        unlocked.append("Знаток императорских уставов")
    if char["stats"].get("memory_clears", 0) >= 3 and award_achievement_to_char(char, "Любитель чистых страниц"):
        unlocked.append("Любитель чистых страниц")
    if char["stats"].get("group_letters_sent", 0) >= 1 and award_achievement_to_char(char, "Мастер груптрик"):
        unlocked.append("Мастер груптрик")

    total_statuses = sum(len(char.get("changes", {}).get(k, [])) for k in ["permanent", "temporary", "achievements", "tragedies", "rumors"])
    if total_statuses >= 5 and award_achievement_to_char(char, "Хроничар светских перемен"):
        unlocked.append("Хроничар светских перемен")

    sub_stats = char["stats"].get("sub_stats", {})
    if all(th in sub_stats for th in ["отношения", "карьера", "деньги", "тайны", "быт"]) and award_achievement_to_char(char, "Эстет городских трущоб и балов"):
        unlocked.append("Эстет городских трущоб и балов")
    if char["stats"].get("total_replies", 0) >= 50 and award_achievement_to_char(char, "Повелитель вееров и реплик"):
        unlocked.append("Повелитель вееров и реплик")
    if char["stats"].get("character_switches", 0) >= 5 and award_achievement_to_char(char, "Таинственный незнакомец"):
        unlocked.append("Таинственный незнакомец")
    if char["stats"].get("night_events", 0) >= 1 and award_achievement_to_char(char, "Путник ночных дорог"):
        unlocked.append("Путник ночных дорог")
    if char["stats"].get("businesses_created", 0) >= 1 and award_achievement_to_char(char, "Именитый гильдеец"):
        unlocked.append("Именитый гильдеец")

    return unlocked


# ==========================
# Вспомогательные функции, анкеты и дуэли
# ==========================

def get_status_duration(timestamp):
    diff = time.time() - timestamp
    if diff < 60:
        return f"{int(diff)} сек."
    elif diff < 3600:
        return f"{int(diff // 60)} мин."
    elif diff < 86400:
        return f"{int(diff // 3600)} ч. {int((diff % 3600) // 60)} мин."
    else:
        return f"{int(diff // 86400)} дн. {int((diff % 86400) // 3600)} ч."


def get_dear(char):
    if not char:
        return "дорогая"
    gender = str(char.get("gender", "")).lower()
    if any(w in gender for w in ["муж", "м", "мужской", "парень", "мальчик"]):
        return "дорогой"
    return "дорогая"


def get_mily(char):
    if not char:
        return "милая"
    gender = str(char.get("gender", "")).lower()
    if any(w in gender for w in ["муж", "м", "мужской", "парень", "мальчик"]):
        return "милый"
    return "милая"


def format_character_sheet(char):
    clean_expired_statuses_and_rumors(char)
    name = char.get("name", "Безымянный")
    age = char.get("age", "—")
    gender = char.get("gender", "—")
    family = char.get("family", "—")
    occupation = char.get("occupation", "—")

    title_estate = char.get("title", "—")
    if char.get("estate") and char.get("estate") not in ["—", "-", ""]:
        if title_estate in ["—", "-", ""]:
            title_estate = char.get("estate")
        elif char.get("estate") not in title_estate:
            title_estate += f" / {char.get('estate')}"

    nationality = char.get("nationality", "—")
    appearance = char.get("appearance", "—")
    personality = char.get("personality", "—")
    history = char.get("history", "—")
    likes = char.get("likes", "—")
    dislikes = char.get("dislikes", "—")
    allergies = char.get("allergies", "—")
    phobias = char.get("phobias", "—")
    skills_hobbies = char.get("skills_hobbies", "—")
    connections = char.get("connections", "—")

    sheet_text = (
        f"<b>Анкета персонажа:</b> {name}\n"
        f"ㅤㅤ∴ ════ ∴ ✦ ∴ ════ ∴\n"
        f"<b>Возраст/Пол:</b> {age}, {gender}\n"
        f"<b>Семья:</b> {family}\n"
        f"<b>Работа:</b> {occupation}\n"
        f"<b>Титул/Сословие:</b> {title_estate}\n"
        f"<b>Национальность:</b> {nationality}\n"
        f"<b>Внешность:</b> {appearance}\n"
        f"│────────✤────────│\n"
    )

    if personality and personality not in ["—", "-"]:
        sheet_text += f"<b>Характеристики:</b> {personality}\n"
    if history and history not in ["—", "-"]:
        sheet_text += f"<b>Биография персонажа:</b> {history}\n"

    sheet_text += (
        f"<b>Любит:</b> {likes}\n"
        f"<b>Не любит:</b> {dislikes}\n\n"
        f"<b>Аллергии:</b> {allergies}\n"
        f"<b>Фобии:</b> {phobias}\n"
        f"<b>Навыки + хобби:</b> {skills_hobbies}\n"
    )

    if connections and connections not in ["—", "-"]:
        sheet_text += f"<b>Связи с другими персонажами:</b> {connections}\n"

    sheet_text += "│────────✤────────│\n\n<b>•Статусы полученные в ролевой•</b>\n\n"

    changes = char.get("changes", {})
    status_times = char.get("status_times", {})
    achievement_times = char.get("achievement_times", {})

    perm = changes.get("permanent", [])
    temp = changes.get("temporary", [])
    ach = changes.get("achievements", [])
    rum = changes.get("rumors", [])
    trg = changes.get("tragedies", [])
    arch_rum = changes.get("archived_rumors", [])

    temp_with_time = [f"{t} ({get_status_duration(status_times[t])})" if t in status_times else t for t in temp]
    rum_with_time = [f"{r} ({get_status_duration(status_times[r])})" if r in status_times else r for r in rum]
    ach_with_time = [f"{a} ({get_status_duration(achievement_times[a])})" if a in achievement_times else a for a in ach]

    sheet_text += "<b>Постоянные:</b> " + (", ".join(perm) if perm else "—") + "\n\n"
    sheet_text += "<b>Временные:</b> " + (", ".join(temp_with_time) if temp_with_time else "—") + "\n\n"
    sheet_text += "<b>Достижения:</b> " + (", ".join(ach_with_time) if ach_with_time else "—") + "\n\n"
    sheet_text += "<b>Слухи в обществе:</b> " + (", ".join(rum_with_time) if rum_with_time else "—") + "\n\n"
    if arch_rum:
        sheet_text += "<b>Архив забытых слухов:</b> " + (", ".join(arch_rum)) + "\n\n"
    sheet_text += "<b>Трагедии:</b> " + (", ".join(trg) if trg else "—") + "\n"

    return f"<blockquote expandable>{sheet_text}</blockquote>"


def get_sheet_action_markup(user_id_str, char_idx, char_obj, viewer_tg_id, allow_delete=True):
    """Кнопки под анкетой: Лор персонажа, Мнение Кати, Семья и Узы, Заведение (если есть) и Удалить."""
    lid = ensure_char_lore_id(user_id_str, char_obj)
    row1 = [
        InlineKeyboardButton("📜 Лор персонажа", callback_data=f"lore:cview:{lid}:history:0:{viewer_tg_id}"),
        InlineKeyboardButton("👑 Мнение Кати", callback_data=f"lore:opinion:{lid}:{viewer_tg_id}"),
    ]
    rows = [row1]
    if allow_delete:
        rows.append([InlineKeyboardButton("👨‍👩‍👧 Семья и Узы", callback_data=f"fam:list:{char_idx}:{viewer_tg_id}")])

    biz_row = []
    for b_idx, b in enumerate(CITY_BUSINESSES):
        if b.get("owner_name") == char_obj.get("name"):
            biz_row.append(InlineKeyboardButton(f"🏢 {str(b.get('name', 'Заведение'))[:24]}", callback_data=f"biz:view:{b_idx}:{viewer_tg_id}"))
            break
    if allow_delete:
        biz_row.append(InlineKeyboardButton("🗑️ Удалить эту анкету", callback_data=f"del_char:pick:{char_idx}:{viewer_tg_id}"))
    if biz_row:
        rows.append(biz_row)

    return InlineKeyboardMarkup(rows)


def get_rule_by_number(number_str, is_relationship=False):
    source_text = RELATIONSHIP_RULES if is_relationship else RULES
    for line in source_text.split("\n"):
        if line.strip().startswith(f"{number_str}."):
            return line.strip()
    return ""


async def generate_duel_verdict_and_injury(winner_name, loser_name, posts_log):
    log_text = "\n".join(posts_log) if posts_log else "Дуэлянты сошлись у барьера и произвели выстрелы."
    prompt = f"""
Ты — императрица Екатерина II (Петербург 1838 года).
Только что завершилась дуэль чести между двумя участниками.
Победитель: {winner_name}
Проигравший: {loser_name}

Лог ролевых постов дуэли:
{log_text}

ТВОЯ ЗАДАЧА:
1. Прочитай посты, найди куда пришёлся удар или пуля. Если деталей нет, придумай реалистичное дворянское ранение (плечо, касательное по рёбрам, простреленный сюртук, рассечённая скула).
2. Составь язвительный, живой комментарий от Екатерины II (2-4 предложения).
3. Сформулируй краткий статус травмы для проигравшего.

Ответь СТРОГО JSON:
{{
  "verdict": "текст комментария Екатерины",
  "injury": "краткое название статуса травмы"
}}
"""
    raw, err_msg = await generate_gemini_text_safe(prompt, model_name=MODEL_SMART, fallback_to_lite=True)
    data = parse_json_from_gemini(raw) if raw and not err_msg else None
    if isinstance(data, dict):
        verdict = data.get("verdict") or f"// Поздравляю с победой, {winner_name}! А вам, {loser_name}, советую показаться лекарям."
        injury = data.get("injury") or "Ранение на дуэли"
        return verdict, injury
    return (
        f"// *Екатерина обмахивается веером* Поздравляю с победой, {winner_name}! А вам, {loser_name}, стоит беречь себя на Черной речке.",
        "Боевое ранение на дуэли"
    )


def apply_duel_result(target_user_id, result_type, opponent_name, duration, end_time_str):
    chars = get_characters(target_user_id)
    if not chars:
        return []
    active_char = ACTIVE_CHARACTER.get(target_user_id) or chars[0]

    if "stats" not in active_char:
        active_char["stats"] = {}
    if "duels_history" not in active_char["stats"]:
        active_char["stats"]["duels_history"] = []

    active_char["stats"]["duels_conflicts"] = active_char["stats"].get("duels_conflicts", 0) + 1

    tg_id = int(target_user_id.split(":")[1]) if ":" in target_user_id else None
    is_own = tg_id in OWNER_IDS if tg_id else False

    if result_type == "win":
        active_char["stats"]["duels_won"] = active_char["stats"].get("duels_won", 0) + 1
        res_str = "Победа"
        apply_relationship_update(
            active_char, resp_d=3,
            memory_event=f"Одержал(а) победу в дуэли против {opponent_name}",
            is_owner_target=is_own
        )
    elif result_type == "loss":
        active_char["stats"]["duels_lost"] = active_char["stats"].get("duels_lost", 0) + 1
        res_str = "Поражение"
        apply_relationship_update(
            active_char, resp_d=-1,
            memory_event=f"Проиграл(а) поединок против {opponent_name}",
            is_owner_target=is_own
        )
    else:
        active_char["stats"]["duels_cancelled"] = active_char["stats"].get("duels_cancelled", 0) + 1
        res_str = "Отменена"

    unlocked = []
    if result_type != "cancel":
        active_char["stats"]["duels_history"].append({
            "opponent": opponent_name,
            "result": res_str,
            "duration": duration,
            "ended_at": end_time_str
        })
        unlocked += check_character_achievements(target_user_id, active_char, "duels_conflicts", 1)
        if result_type == "win":
            unlocked += check_character_achievements(target_user_id, active_char, "luck_success", 1)

    for i, c in enumerate(chars):
        if c.get("name") == active_char.get("name"):
            chars[i] = active_char
            break

    save_characters(target_user_id, chars)
    ACTIVE_CHARACTER[target_user_id] = active_char
    return unlocked


MEMORY_LIMIT = 50
WAITING_CHARACTER = {}
WAITING_CHARACTER_UPDATE = {}

VISUAL_MEMORY_PROMPT = """
Ты решаешь, нужно ли сохранить изображение в памяти для будущих разговоров.
Ответь строго JSON без пояснений:
{"type": "none|context|character|avatar|pet|preference|object", "save": false, "replace": false, "summary": ""}
"""


async def update_visual_memory(images, text, user_id):
    history = get_visual_memory(user_id)
    try:
        first_img = images[0] if isinstance(images, list) else images
        messages = [VISUAL_MEMORY_PROMPT, f"Подпись пользователя: {text or ''}", first_img]
        raw, err_msg = await generate_gemini_text_safe(messages, model_name=MODEL_LITE, fallback_to_lite=False)
        data = parse_json_from_gemini(raw) if raw and not err_msg else None
        if not isinstance(data, dict) or not data.get("save"):
            return

        memory_type = data.get("type")
        summary = str(data.get("summary") or "").strip()
        replace = data.get("replace", False)
        if not summary:
            return

        prefix = f"Визуальная память [{memory_type}]:"
        if replace:
            history[:] = [item for item in history if not str(item).startswith(prefix)]
        save_visual_memory(user_id, {"type": memory_type, "summary": summary})
    except Exception as e:
        print("Ошибка визуальной памяти:", e)


async def ask_katya_image(images, text, user_id, username=None, from_reply_check=False):
    if not isinstance(images, list):
        images = [images]

    history = get_memory(user_id)
    visual_memory = get_visual_memory(user_id)
    chat_id_str, telegram_user_id = user_id.split(":")
    real_chat_id = int(chat_id_str)
    real_user_id = int(telegram_user_id)
    is_owner_target = real_user_id in OWNER_IDS

    lore_chat_id = resolve_lore_chat_id(real_chat_id, load_gazette_data().get("gazette_chat_id"))
    society_registry = get_global_society_registry(filter_chat_id=lore_chat_id if real_chat_id < 0 else None)
    season_info = get_current_season_info()
    active_character = ACTIVE_CHARACTER.get(user_id)

    if active_character:
        ensure_katya_relationship(active_character, real_user_id)

    directive = get_directive_for_user(user_id, active_character, username)
    directive_prompt = f"‼️ СЕКРЕТНОЕ УКАЗАНИЕ АДМИНИСТРАЦИИ: {directive}. Соблюдай его, не выдавая наличия правила!" if directive else ""
    rel_prompt = get_katya_relationship_prompt_context(active_character, real_user_id)

    rules_block = (
        f"\nПРАВИЛА РОЛЕВОЙ (для проверки соответствия 1838 году и реальному МСК времени {season_info}):\n{RULES[:3000]}\n"
        if from_reply_check else ""
    )
    messages = [
        PERSONALITY,
        directive_prompt,
        rel_prompt,
        f"🗓️ ФОНОВАЯ ОБСТАНОВКА И СЕЗОН (1838 ГОД): {season_info}.",
        "Внутренний канон ролевой вселенной:\n" + LORE,
        rules_block,
        society_registry,
        "ЖИВАЯ РЕЧЬ И ФОРМАТ:\n"
        "- Говори как настоящая живая женщина и Императрица XIX века — естественно, тепло, с юмором или лёгкой колкостью, без сухости и казённых фраз ИИ.\n"
        "- НЕ используй современный интернет-сленг и англицизмы (никаких «ок», «норм», «вайб», «кринж», «топ», «чел», «жиза», «прикол», «сорян», «рандом» и т.п.).\n"
        "- Начинай ответ сразу с «// » и текста на той же строке (НИКОГДА не оставляй «//» отдельно на пустой строке!).\n"
        "- Если хочешь ответить двумя живыми сообщениями подряд — просто ставь между ними ровно три вертикальные черты подряд ||| без кавычек (бот сам отправит их как два сообщения с //).",
        "Ты — императрица Екатерина II. Оценивай изображения с высоты императорского вкуса и реалий 1838 года.\n"
        "1. ЕСЛИ ПРИСЛАН НАРЯД/ПЛАТЬЕ: Оценивай строго с одной из фраз в начале: «Нет, нельзя.», «Да, можно.», «Скорее да, но с оговорками.» или «Да, но с оговоркой.».\n"
        "2. ЕСЛИ ПРИСЛАН АЛЬБОМ НАРЯДОВ: Разбери и сравни их по очереди.\n"
        "3. ЕСЛИ ПРИСЛАН НЕ НАРЯД: НЕ используй шаблон «Да, можно/Нет, нельзя» — реагируй естественно в образе (а если спрашивают «можно ли так по правилам/по эпохе» — дай чёткий ответ с опорой на правила и 1838 год)."
    ]

    if real_user_id == OWNER_ID:
        messages.insert(1, "Этот пользователь — моя любимая создательница (совладелец). Я её очень люблю и позволяю обращаться на «ты».")
    if real_user_id == ROLE_OWNER_ID:
        messages.insert(1, "Этот пользователь — мой любимый внук, цесаревич Пик (владелец). Я его очень люблю и позволяю обращаться на «ты».")

    if active_character:
        clean_expired_statuses_and_rumors(active_character)
        char_info = (
            f"Активный персонаж: {active_character.get('name')} ({active_character.get('gender')}, "
            f"{active_character.get('age')}, {active_character.get('title')} / {active_character.get('estate')})"
        )
        messages.insert(3, char_info)

    for item in history[-15:]:
        messages.append(item)
    for item in visual_memory[-5:]:
        messages.append("Визуальная память:\n" + str(item))

    messages.append(text or "Посмотри на изображение (изображения).")
    for img in images:
        messages.append(img)

    answer, err_msg = await generate_gemini_text_safe(messages, model_name=MODEL_SMART, fallback_to_lite=True)
    if err_msg:
        return err_msg
    if not answer:
        return "// Я не смогла разглядеть данные изображения либо они претят нормам приличия."

    answer = clean_katya_reply_text(answer)

    if active_character and not from_reply_check:
        ans_low = answer.lower()
        if "да, можно." in ans_low:
            apply_relationship_update(
                active_character, aff_d=2, resp_d=2, new_trait="утонченный вкус",
                memory_event="Продемонстрировал(а) великолепный наряд, одобренный Императрицей",
                is_owner_target=is_owner_target
            )
            save_character_object(user_id, active_character)
        elif "нет, нельзя." in ans_low and not is_owner_target:
            apply_relationship_update(
                active_character, aff_d=-1, resp_d=-1,
                memory_event="Прислал(а) наряд, не подходящий нормам светского приличия",
                is_owner_target=False
            )
            save_character_object(user_id, active_character)

    history.append(f"Пользователь отправил изображение ({len(images)} шт.).")
    if text:
        history.append("Подпись: " + text)
    history.append("Катя: " + answer.replace("|||", "\n\n"))

    await update_visual_memory(images, text, user_id)
    save_memory(user_id)
    return answer


def should_remember(text):
    important_words = ["я люблю", "мне нравится", "запомни", "меня зовут", "мой возраст", "моя работа"]
    return any(w in text.lower() for w in important_words)


async def analyze_question_for_rule(user_text):
    prompt = f"""
У нас есть две системы правил ролевой:
1. Основные правила (1..35):
{RULES}
2. Правила отношений (1..6):
{RELATIONSHIP_RULES}

Вопрос: "{user_text}"
Ответь СТРОГО JSON: {{"found": true, "type": "main"|"relationship", "number": "номер"}} или {{"found": false}}.
"""
    raw, err_msg = await generate_gemini_text_safe(prompt, model_name=MODEL_LITE, fallback_to_lite=False)
    data = parse_json_from_gemini(raw) if raw and not err_msg else None
    return data if isinstance(data, dict) else {"found": False}


# ==========================
# Письма (Одиночные и Групповые)
# ==========================

def _enforce_expandable_letter_html(raw_text, is_group=False):
    if not raw_text:
        return ""
    ans = raw_text.strip()
    ans = re.sub(r'^```(?:html)?\s*', '', ans, flags=re.IGNORECASE)
    ans = re.sub(r'\s*```$', '', ans)
    ans = re.sub(r'\*\*(.+?)\*\*', r'<b>\1</b>', ans)
    ans = re.sub(r'</?h[1-6]\s*[^>]*>', '', ans, flags=re.IGNORECASE)
    ans = re.sub(r'</?p\s*[^>]*>', '\n\n', ans, flags=re.IGNORECASE)
    ans = re.sub(r'<br\s*/?>', '\n', ans)
    ans = re.sub(r'</?div\s*[^>]*>', '\n', ans, flags=re.IGNORECASE)
    ans = re.sub(r'</?span\s*[^>]*>', '', ans, flags=re.IGNORECASE)
    ans = re.sub(r'\n{3,}', '\n\n', ans).strip()

    ans = re.sub(r'<blockquote(?:\s+[^>]*)?>', '<blockquote expandable>', ans, flags=re.IGNORECASE)
    ans = re.sub(r'</blockquote>', '</blockquote>', ans, flags=re.IGNORECASE)

    if '<blockquote' not in ans.lower():
        m_adr = re.search(r'(?is)(.*?)\n+(адресат(?:ы)?\s*:[^\n]+)\s*$', ans)
        if m_adr:
            ans = f"<blockquote expandable>{m_adr.group(1).strip()}</blockquote>\n<blockquote expandable>{m_adr.group(2).strip()}</blockquote>"
        else:
            ans = f"<blockquote expandable>{ans}</blockquote>"

    open_cnt = len(re.findall(r'<blockquote\b[^>]*>', ans, flags=re.IGNORECASE))
    close_cnt = len(re.findall(r'</blockquote>', ans, flags=re.IGNORECASE))
    if open_cnt > close_cnt:
        ans += "</blockquote>" * (open_cnt - close_cnt)
    return ans


async def rewrite_letter_command_with_char(text, active_character):
    char_context = ""
    if active_character:
        char_context = f"""
Автор письма: {active_character.get('name', '—')}, {active_character.get('gender', '—')}, {active_character.get('age', '—')},
Титул/Сословие: {active_character.get('title', '—')} / {active_character.get('estate', '—')}, Характер: {active_character.get('personality', '—')}
"""
    prompt = f"""
Ты — помощница в стилизации писем для ролевой (Петербург 1838 года).
{char_context}
Черновик: "{text}"

ПРАВИЛА:
1. Выдай СРАЗУ ГОТОВОЕ РАЗВЁРНУТОЕ ПИСЬМО (минимум 5–7 красивых строк) в русской дореформенной орфографии (ѣ, i, ѳ, ъ).
2. Без вводных слов и ```html.
3. Первая цитата: <blockquote expandable>Текст обращения, письмо, подпись и в конце:
ㅤㅤ∴ ════ ∴ ✦ ════ ∴</blockquote>
   Вторая цитата: <blockquote expandable>Адресат: [Титул и Имя] ([username])</blockquote>
4. Только теги Telegram (<blockquote>, <b>, <i>, <u>, <s>).
"""
    ans, err_msg = await generate_gemini_text_safe(prompt, model_name=MODEL_SMART, fallback_to_lite=True)
    if err_msg:
        return err_msg
    if not ans:
        return "// Охъ, милая, чернильница опрокинулась, и письмо не удалось составить."
    return _enforce_expandable_letter_html(ans, is_group=False)


async def generate_group_letters_command_with_char(query_text, active_character):
    char_context = ""
    if active_character:
        char_context = f"Автор письма: {active_character.get('name', '—')} ({active_character.get('title', '—')} / {active_character.get('estate', '—')})"

    prompt = f"""
Ты — помощница в стилизации писем для ролевой (Петербург 1838 года).
{char_context}
Данные для ГРУППОВОГО письма: "{query_text}"

ПРАВИЛА:
1. Дореформенная орфография (ѣ, i, ѳ, ъ), минимум 5–7 строк, без вводных слов и ```html.
2. РЕЖИМ А (Одинаковое): если письмо «одинаковое» или без разделения — одно общее письмо с вариантами пола через / («дорогой/ая», «прекрасен/на») в <blockquote expandable>...</blockquote> и одна цитата Адресаты: ...
   РЕЖИМ Б (Разные): для каждого адресата своя пара цитат.
3. Только теги Telegram (<blockquote>, <b>, <i>, <u>, <s>).
"""
    ans, err_msg = await generate_gemini_text_safe(prompt, model_name=MODEL_SMART, fallback_to_lite=True)
    if err_msg:
        return err_msg
    if not ans:
        return "// Охъ, милая, чернильница опрокинулась, групповые послания не удалось составить."
    return _enforce_expandable_letter_html(ans, is_group=True)


# ==========================
# Генерация ролевых событий (Events)
# ==========================

async def generate_roleplay_event(char_list_str, theme, chat_id_for_lore=None):
    try:
        char_list = json.loads(char_list_str)
        if not isinstance(char_list, list):
            char_list = [char_list]
    except Exception:
        char_list = []

    if not char_list:
        return "// Произошла ошибка парсинга участников события.", False, False

    main_char = char_list[0]
    char_name = main_char.get("name", "Персонаж")
    season_info = get_current_season_info()

    participants_info = ""
    for idx, char in enumerate(char_list, 1):
        clean_expired_statuses_and_rumors(char)
        changes = char.get("changes", {})
        statuses = []
        for k in ["permanent", "temporary", "achievements", "tragedies", "rumors"]:
            if k in changes and changes[k]:
                statuses.extend(changes[k])
        status_str = f", статусы: {', '.join(statuses)}" if statuses else ""
        participants_info += (
            f"{idx}. {char.get('title', '—')} {char.get('name', 'Неизвестный')} "
            f"({char.get('estate', '—')}, {char.get('occupation', '—')}), характер: {char.get('personality', '—')}"
            f"{status_str}\n"
        )

    luck_roll = random.randint(1, 100)
    if luck_roll <= 15:
        luck, is_success = "🟢 Удачное (Выгода, редкая удача, покровительство)", True
    elif luck_roll <= 65:
        luck, is_success = "⚪️ Нейтральное (Случайное происшествие, загадка, новость)", False
    elif luck_roll <= 90:
        luck, is_success = "🟡 Слабо отрицательное (Мелкие неприятности, досадный конфуз)", False
    else:
        luck, is_success = "🔴 Неудачное (Скандал, финансовая утеря, ранение, беда)", False

    scale_roll = random.randint(1, 100)
    if scale_roll <= 60:
        scale, is_duel_conflict, is_crisis = "🌱 Легкое (Бытовая ситуация, конфуз)", False, False
    elif scale_roll <= 90:
        scale, is_duel_conflict, is_crisis = "⚔️ Среднее (Заметный конфликт, долг, вызов на дуэль)", True, False
    else:
        scale, is_duel_conflict, is_crisis = "🔥 Кризисное (Государственный/светский масштаб, скандал)", True, True

    owned_businesses = [b for b in CITY_BUSINESSES if b.get("owner_name") == char_name]
    other_businesses = [b for b in CITY_BUSINESSES if b.get("owner_name") != char_name]

    business_context = ""
    chosen_biz = None
    if owned_businesses and random.random() < 0.5:
        chosen_biz = random.choice(owned_businesses)
        business_context = f"\nПерсонаж {char_name} владеет заведением «{chosen_biz.get('name')}» ({chosen_biz.get('type')}). Свяжи событие с ним.\n"
    elif other_businesses and random.random() < 0.15:
        chosen_biz = random.choice(other_businesses)
        business_context = f"\nВплети фоновую локацию: заведение «{chosen_biz.get('name')}» ({chosen_biz.get('type')}).\n"

    prompt = f"""
Ты — Мастер Игры в лице Екатерины II (Петербург 1838 года).
Сгенерируй ролевое событие-зацепку.
🗓️ СЕЗОН: {season_info}.
👥 УЧАСТНИКИ:
{participants_info}
{business_context}

СТРОГИЙ ФОРМАТ:
1. СНАРУЖИ цитаты blockquote:
🎲 <b>Название события:</b> «[Название]»
<b>Исход:</b> {luck}
<b>Масштаб:</b> {scale}
<b>Тема:</b> {theme}

2. Остальной текст внутри ОДНОГО <blockquote expandable> ... </blockquote>:
- 📖 <b>Предыстория</b>
- 📍 <b>Где разворачивается сцена</b>
- 🔍 <b>Суть происшествия и зацепка</b>
[При Среднее или Кризисное]: 🗣️ <b>Светские толки и слухи</b>
[При Кризисное]: 📰 <b>Сводка из петербургских газет</b>
- 👥 <b>Идеи для совместного отыгрыша</b>
- 📖 <b>Предлагаемые изменения в анкету</b>

ТЕХНИЧЕСКОЕ ТАБУ: ТОЛЬКО <i>, <b>, <u>, <s>, <strong>, <blockquote>.
"""
    event_text, err_msg = await generate_gemini_text_safe(prompt, model_name=MODEL_SMART, fallback_to_lite=True)
    if err_msg:
        return err_msg, False, False
    if not event_text:
        return "// Простите, дорогая, вестовые с вашим событием потерялись в пути.", False, False

    event_text = re.sub(r'</?h[1-6]\s*[^>]*>', '', event_text)
    event_text = re.sub(r'</?p\s*[^>]*>', '\n\n', event_text)
    event_text = re.sub(r'<br\s*/?>', '\n', event_text)
    event_text = re.sub(r'</?div\s*[^>]*>', '\n', event_text)
    event_text = re.sub(r'</?span\s*[^>]*>', '', event_text)
    event_text = re.sub(r'\n{3,}', '\n\n', event_text)

    # Если случилось кризисное событие — заносим в Грандиозные события; если замешано заведение — редко кидаем молву
    m_title = re.search(r'«([^»]+)»', event_text)
    ev_title = m_title.group(1) if m_title else theme
    if chat_id_for_lore and is_crisis:
        add_world_lore_entry(chat_id_for_lore, "grand_major", f"Событие с {char_name}: «{ev_title}» ({theme}).")
    if chosen_biz and (is_duel_conflict or random.random() < 0.35):
        maybe_add_business_rumor(chosen_biz, f"По слухам, здесь произошло событие «{ev_title}» с участием {char_name}.")

    return event_text, is_success, is_duel_conflict


# ==========================
# Совмещенный анализ диалога: Статусы + Живые отношения + Реакции
# ==========================

ALLOWED_KATYA_REACTIONS = {
    "👍", "👎", "❤️", "🔥", "👏", "🤔", "🤯", "😱", "🤬", "😢",
    "🎉", "🤩", "🙏", "👌", "🤡", "🥱", "🥴", "😍", "🤣", "⚡",
    "🏆", "💔", "🤨", "😐", "🍾", "💅", "🗿", "👀", "😇", "🥰"
}


async def analyze_dialogue_for_status_and_relationship(user_text, katya_answer, user_id, skip_rel_update=False):
    active_char = ACTIVE_CHARACTER.get(user_id)
    if not active_char:
        u_low = (user_text or "").lower()
        if any(w in u_low for w in ["реакц", "лайк", "сердеч", "огон", "эмодзи"]):
            for em in ALLOWED_KATYA_REACTIONS:
                if em in user_text:
                    return {"status": None, "reaction": em, "rel_deltas": {}}
            if any(w in u_low for w in ["сердеч", "любл", "❤️"]):
                return {"status": None, "reaction": "❤️", "rel_deltas": {}}
            if any(w in u_low for w in ["огон", "🔥"]):
                return {"status": None, "reaction": "🔥", "rel_deltas": {}}
            if "лайк" in u_low or "👍" in u_low:
                return {"status": None, "reaction": "👍", "rel_deltas": {}}
            return {"status": None, "reaction": "💅", "rel_deltas": {}}
        return None

    clean_expired_statuses_and_rumors(active_char)
    real_user_id = int(user_id.split(":")[1])
    is_owner_target = real_user_id in OWNER_IDS
    rel = ensure_katya_relationship(active_char, real_user_id)
    current_changes = active_char.get("changes", {})
    society_registry = get_global_society_registry()

    owner_note = ""
    if is_owner_target:
        owner_note = "\n⚠️ ВНИМАНИЕ: Собеседник — владелец или совладелец. Ему можно обращаться на «ты» и шутить; не ставь ему обиду за «ты»!"

    rel_instruction = (
        "ЗАДАЧА 2: Сейчас игрок просто попросил оценить чужой пост по правилам — ОБЯЗАТЕЛЬНО поставь все дельты отношений в 0!"
        if skip_rel_update
        else """ЗАДАЧА 2 — ЖИВОЕ ИЗМЕНЕНИЕ ОТНОШЕНИЙ С КАТЕЙ:
Оценивай реплику естественно, как настоящая Императрица:
1. На сухие бытовые/технические вопросы (про команды, правила, время) — ставь дельты 0.
2. Если игрок проявляет искреннюю учтивость, галантность, делает остроумный комплимент, душевно беседует или предлагает хорошую идею — ставь +1..+3 к симпатии и/или уважению (+1 доверие при искренности).
3. Если дерзит, спорит нагловато или скучно язвит — ставь -1..-3 к симпатии/уважению.
4. При прямом грубом оскорблении короны или Екатерины — поднимай обиду (+3..+8) и пиши краткую причину в active_grudge.
5. Если была обида, а игрок извинился или смягчил тон — grudge_delta: -10..-25, clear_grudge=true."""
    )

    prompt = f"""
Проанализируй одну реплику игрока и ответ Екатерины II (Петербург 1838).
Персонаж игрока: {active_char.get('name')}
Статусы персонажа: {json.dumps(current_changes, ensure_ascii=False)}
{owner_note}

Отношения Кати к персонажу сейчас:
Симпатия: {rel['affection']}, Уважение: {rel['respect']}, Доверие: {rel['trust']}, Обида: {rel['grudge']}
Незакрытая обида: "{rel.get('active_grudge', '')}"

Реестр персонажей:
{society_registry[:3000]}

Сообщение игрока: "{user_text}"
Ответ Кати: "{katya_answer}"

ЗАДАЧА 1 — СТАТУСЫ/СЛУХИ:
- Если игрок в диалоге прямо просит тебя внести/добавить или убрать временный статус (temporary), постоянный статус (permanent), слух (rumors) или трагедию (tragedies) себе или другому персонажу из реестра -> обязательно выполни (status_action="add" или "remove", нужный status_type, и target_character_name если это другой персонаж).
- Слух про ДРУГОГО персонажа из реестра -> status_action="add", status_type="rumors", target_character_name="Точное имя", status_text="текст".
- Важное сюжетное происшествие СЕБЕ -> status_action="add"/"remove", status_type="temporary"/"permanent"/"tragedies"/"rumors", target_character_name="", status_text="текст".
- Обычная болтовня/вопрос без просьбы о статусе -> status_action="none".

{rel_instruction}

ЗАДАЧА 3 — ЭМОДЗИ-РЕАКЦИЯ:
- Если просит поставить реакцию -> выбери из списка (не null).
- Иначе — лишь в 20–30% случаев при яркой эмоции (на рутину -> null):
  "❤️", "🥰", "👏", "💅", "🍾", "🏆", "🤣", "🔥", "👀", "🎉", "🤨", "😐", "🥱", "👎", "⚡", "🗿", "🤯", "😱", "💔", "😢"

Ответь СТРОГО чистым JSON:
{{
  "status_action": "none",
  "status_type": "temporary",
  "status_text": "",
  "target_character_name": "",
  "affection_delta": 0,
  "respect_delta": 0,
  "trust_delta": 0,
  "grudge_delta": 0,
  "active_grudge": "",
  "clear_grudge": false,
  "new_trait": "",
  "memory_event": "",
  "updated_impression": "",
  "reaction": null
}}
"""
    raw, err_msg = await generate_gemini_text_safe(prompt, model_name=MODEL_LITE, fallback_to_lite=False)
    data = parse_json_from_gemini(raw) if raw and not err_msg else None
    if not isinstance(data, dict):
        return None

    actual_deltas = {"aff": 0, "resp": 0, "tr": 0, "gr": 0}
    if not skip_rel_update:
        aff_d = int(data.get("affection_delta") or 0)
        resp_d = int(data.get("respect_delta") or 0)
        tr_d = int(data.get("trust_delta") or 0)
        gr_d = int(data.get("grudge_delta") or 0)
        act_grudge = str(data.get("active_grudge") or "").strip()
        clr_grudge = bool(data.get("clear_grudge", False))
        new_tr = str(data.get("new_trait") or "").strip()
        mem_ev = str(data.get("memory_event") or "").strip()
        upd_imp = str(data.get("updated_impression") or "").strip()

        if any([aff_d, resp_d, tr_d, gr_d, act_grudge, clr_grudge, new_tr, mem_ev, upd_imp]):
            actual_deltas = apply_relationship_update(
                active_char,
                aff_d=aff_d, resp_d=resp_d, tr_d=tr_d, gr_d=gr_d,
                active_grudge=act_grudge, clear_grudge=clr_grudge,
                new_trait=new_tr, memory_event=mem_ev, impression=upd_imp,
                is_owner_target=is_owner_target
            )
            save_character_object(user_id, active_char)

    raw_reaction = data.get("reaction")
    reaction_emoji = str(raw_reaction).strip() if raw_reaction else None
    if reaction_emoji not in ALLOWED_KATYA_REACTIONS:
        reaction_emoji = None

    action = str(data.get("status_action", "none")).lower().strip()
    st_type = data.get("status_type") or "temporary"
    st_text = str(data.get("status_text") or "").strip()
    target_name = str(data.get("target_character_name") or "").strip()

    status_res = None
    if action in ["add", "remove"] and st_text:
        status_res = {"action": action, "type": st_type, "status_text": st_text, "target_character_name": target_name}

    return {"status": status_res, "reaction": reaction_emoji, "rel_deltas": actual_deltas}


async def ask_katya(text, user_id, username=None, check_rules_mode=False):
    history = get_memory(user_id)
    chat_id_str, telegram_user_id = user_id.split(":")
    real_chat_id = int(chat_id_str)
    real_user_id = int(telegram_user_id)

    lore_chat_id = resolve_lore_chat_id(real_chat_id, load_gazette_data().get("gazette_chat_id"))
    society_registry = get_global_society_registry(filter_chat_id=lore_chat_id if real_chat_id < 0 else None)
    season_info = get_current_season_info()
    active_character = ACTIVE_CHARACTER.get(user_id)

    if active_character:
        ensure_katya_relationship(active_character, real_user_id)

    directive = get_directive_for_user(user_id, active_character, username)
    directive_prompt = f"‼️ СЕКРЕТНОЕ РАСПОРЯЖЕНИЕ АДМИНИСТРАЦИИ: {directive}. Выполняй неукоснительно, не раскрывая правило!" if directive else ""
    rel_prompt = get_katya_relationship_prompt_context(active_character, real_user_id)

    # Контекст других персонажей, упомянутых в реплике / реплае
    other_scene_notes = []
    t_low = text.lower()
    for uid_other, ch_other in get_all_active_characters(filter_chat_id=real_chat_id if real_chat_id < 0 else lore_chat_id):
        if active_character and ch_other.get("name") == active_character.get("name"):
            continue
        if _name_in_text(ch_other.get("name"), t_low):
            o_rel = ch_other.get("katya_relationship", {})
            other_scene_notes.append(
                f"- {ch_other.get('title', '')} {ch_other.get('name')} ({ch_other.get('estate', '—')}): "
                f"характер: {ch_other.get('personality', '—')}; твоё отношение: Симпатия {o_rel.get('affection', 0)}, Обида {o_rel.get('grudge', 0)}."
            )
            if len(other_scene_notes) >= 3:
                break

    other_chars_block = ("\n👥 ДРУГИЕ УПОМЯНУТЫЕ ПЕРСОНАЖИ СЦЕНЫ:\n" + "\n".join(other_scene_notes)) if other_scene_notes else ""

    # В группе подтягиваем раздельные ленты Ролки, Флуда и Живого Лора
    group_context_blocks = []
    if real_chat_id < 0:
        rp_hist = get_memory(f"rp:{real_chat_id}")
        flood_hist = get_memory(f"flood:{real_chat_id}")
        world_lore_str = get_world_lore_for_prompt(lore_chat_id, include_canon=False)
        if world_lore_str:
            group_context_blocks.append("📜 ЖИВОЙ ЛОР И СОБЫТИЯ ЭТОЙ РОЛЕВОЙ:\n" + world_lore_str[:2200])
        if rp_hist:
            group_context_blocks.append("🎭 ПОСЛЕДНИЕ РОЛЕВЫЕ ПОСТЫ (1838 — события мира):\n" + "\n".join(str(x) for x in rp_hist[-10:]))
        if flood_hist:
            group_context_blocks.append("💬 НЕДАВНИЙ ФЛУД И ООС-РАЗГОВОРЫ В ЧАТЕ (болтовня игроков, НЕ путать с событиями 1838 года!):\n" + "\n".join(str(x) for x in flood_hist[-20:]))

    rules_eval_block = ""
    if check_rules_mode:
        rules_eval_block = (
            f"\n⚖️ ЗАДАЧА ОЦЕНКИ ПОСТА ПО ПРАВИЛАМ: Собеседник ответил на чужой пост и спрашивает, можно ли так по правилам ролевой, реалиям 1838 года "
            f"и текущему времени МСК ({season_info} — у нас играют по реальному времени МСК!). "
            "Обязательно сверь с правилами ниже и дай чёткий, справедливый вердикт:\n"
            + RULES[:3500]
        )

    messages = [
        PERSONALITY,
        directive_prompt,
        rel_prompt,
        f"🗓️ ФОНОВЫЕ ЗНАНИЯ О МИРЕ (1838 ГОД): {season_info}. НЕ называй дату, год, день недели или время суток сама по себе, если прямо не спросили.",
        "ПРАВИЛО ИСТОРИЧЕСКОЙ ТОЧНОСТИ: Если спрашивают о реальных исторических фактах — сначала дай ТОЧНЫЙ исторический факт, а затем краткий царский комментарий.",
        "УМЕНИЕ СТАВИТЬ РЕАКЦИИ: Ты умеешь ставить эмодзи-реакции (система делает это за тебя). Не говори, что технически не умеешь.",
        "УМЕНИЕ УПРАВЛЯТЬ СТАТУСАМИ: Ты умеешь вносить и убирать в анкетах персонажей временные и постоянные статусы, а также слухи и трагедии (после твоего ответа система сама выводит кнопки подтверждения). Никогда не говори, что технически не можешь вносить статусы — если игрок просит или этого требует сюжет, соглашайся как Императрица (либо подсказывай команду /добавить_статус и /удалить_статус).",
        COMMANDS_KNOWLEDGE,
        "Внутренний канон мира:\n" + LORE,
        rules_eval_block,
        society_registry,
        other_chars_block,
        "\n\n".join(group_context_blocks),
        "ЖИВАЯ РЕЧЬ И ФОРМАТ (СОБЛЮДАЙ СТРОГО!):\n"
        "- Общайся как живая, остроумная, харизматичная Императрица XIX века: по-человечески, с живыми интонациями, эмоциями и характером, но без ятей/ъ и без казённого стиля ИИ.\n"
        "- КАТЕГОРИЧЕСКИ ЗАПРЕЩЁН современный молодёжный/интернетный сленг и англицизмы (никаких «окей/ок», «норм», «топ», «вайб», «кринж», «краш», «рофл», «чел», «бро», «хз», «жиза», «кайф», «прикол», «душнила», «сорян», «рандом», «фича», «забей», «пруф» и т.п.)!\n"
        "- Даже если во флуде выше игроки пишут сленгом — ты всё понимаешь, но сама НИКОГДА не перенимаешь их словечки (даже команды объясняй по-русски: «ответ на сообщение» вместо «реплай»).\n"
        "- Начинай ответ сразу с «// » и самой реплики на той же строке (НИКОГДА не отправляй «//» отдельно и не делай лишних пробелов после «// »).\n"
        "- Как в живой переписке, ты можешь часто отвечать двумя короткими сообщениями подряд — просто ставь между ними ровно три вертикальные черты подряд ||| без кавычек, и в обеих частях пиши осмысленный текст.",
    ]

    if real_user_id == OWNER_ID:
        messages.insert(1, "Этот пользователь — моя создательница (совладелец). Я её очень люблю, уважаю и свободно позволяю обращаться ко мне на «ты».")
    if real_user_id == ROLE_OWNER_ID:
        messages.insert(1, "Этот пользователь — мой любимый внук, цесаревич Пик (владелец). Я его очень люблю, уважаю и свободно позволяю обращаться на «ты».")

    if active_character:
        clean_expired_statuses_and_rumors(active_character)
        char_info = f"""
Активный персонаж собеседника:
Имя: {active_character.get('name')} | Пол: {active_character.get('gender')} | Возраст: {active_character.get('age')}
Титул/Сословие: {active_character.get('title')} / {active_character.get('estate')}
Семья: {active_character.get('family')} | Работа: {active_character.get('occupation')}
Характер: {active_character.get('personality')} | Биография: {active_character.get('history')}
Любит: {active_character.get('likes')} | Не любит: {active_character.get('dislikes')}
Аллергии: {active_character.get('allergies')} | Фобии: {active_character.get('phobias')}
Навыки: {active_character.get('skills_hobbies')} | Связи: {active_character.get('connections')}
"""
        changes = active_character.get("changes", {})
        status_times = active_character.get("status_times", {})
        if changes:
            char_info += "\nТекущие статусы персонажа:\n"
            for k, v in changes.items():
                if v and k != "archived_rumors":
                    if k == "temporary":
                        v_timed = [f"{st} ({get_status_duration(status_times[st])})" if st in status_times else st for st in v]
                        char_info += f"- {k}: {', '.join(v_timed)}\n"
                    else:
                        char_info += f"- {k}: {', '.join(v)}\n"
        messages.insert(3, char_info)

    for item in history[-20:]:
        messages.append(item)
    messages.append(text)

    answer, err_msg = await generate_gemini_text_safe(messages, model_name=MODEL_SMART, fallback_to_lite=True)
    if err_msg:
        return err_msg

    if not answer:
        answer = "// (Екатерина лишь изящно взмахнула веером и предпочла сменить тему разговора...)"

    answer = clean_katya_reply_text(answer)

    history.append("Пользователь: " + text)
    history.append("Катя: " + answer.replace("|||", "\n\n"))

    if should_remember(text):
        history.append("ВАЖНЫЙ ФАКТ: " + text)

    await compress_personal_memory(user_id, limit=MEMORY_LIMIT)
    save_memory(user_id)
    return answer
# ==========================
# Telegram Handlers: Приветствие, Фото и Утилиты
# ==========================

def pick_outfit_reaction(answer, caption=""):
    ans_low = (answer or "").lower()
    cap_low = (caption or "").lower()
    asked = any(w in cap_low for w in ["реакц", "лайк", "сердеч", "оцени", "эмодзи", "огонь"])

    if "да, можно." in ans_low:
        return random.choice(["❤️", "💅", "🔥", "👏", "😍", "🏆"])
    if "скорее да" in ans_low or "с оговоркой" in ans_low or "с оговорками" in ans_low:
        return "👌" if asked else random.choice(["👌", "🤔", "💅", None])
    if "нет, нельзя." in ans_low:
        return random.choice(["🤨", "👎", "🥱", "🤡", "🗿"])
    if asked or random.random() < 0.35:
        return random.choice(["👀", "❤️", "🔥", "💅"])
    return None


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type == "private" and context.args and context.args[0] == "art_quiz":
        uid = update.effective_user.id
        if has_passed_art_quiz(uid):
            await update.message.reply_text("// ✨ Вы уже успешно сдали художественный экзамен! Можете смело пользоваться командами /студия, /арт и /нарисуй.")
            return
        await send_art_quiz_gate(update.message, context, uid, is_private=True)
        return
    await update.message.reply_text("// Я Екатерина II. Готова помочь вам в нашей ролевой. Нажмите /help чтобы увидеть все команды.")


async def send_long_message(message, text):
    limit = 3900
    for i in range(0, len(text), limit):
        chunk = text[i:i + limit]
        formatted_chunk = f"<blockquote expandable>{chunk}</blockquote>"
        try:
            await message.reply_text(formatted_chunk, parse_mode="HTML")
        except Exception:
            try:
                await message.get_bot().send_message(chat_id=message.chat_id, text=formatted_chunk, parse_mode="HTML")
            except Exception as e:
                print("Ошибка отправки длинного сообщения:", e)


async def send_raw_long_message(message, text):
    limit = 4000
    for i in range(0, len(text), limit):
        chunk = text[i:i + limit]
        try:
            await message.get_bot().send_message(chat_id=message.chat_id, text=chunk, parse_mode="HTML")
        except Exception as e:
            print("Ошибка отправки сырого длинного сообщения:", e)


async def _format_tg_mention_with_username(bot, chat_id, tg_uid, fallback_name):
    """Возвращает @username (или кликабельную ссылку, если юзернейма нет)."""
    meta = USERS_META.get(str(tg_uid), {})
    uname = meta.get("username")
    if not uname and chat_id < 0:
        try:
            mem = await bot.get_chat_member(chat_id, int(tg_uid))
            uname = mem.user.username or ""
            update_user_meta(tg_uid, uname, mem.user.first_name or fallback_name)
        except Exception:
            pass
    if uname:
        return f"@{html.escape(uname.lstrip('@'))}"
    fname = html.escape(meta.get("first_name") or fallback_name)
    return f'<a href="tg://user?id={tg_uid}">{fname}</a>'


async def welcome_new_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.new_chat_members:
        return

    chat_id = update.effective_chat.id
    for member in update.message.new_chat_members:
        if member.id == context.bot.id:
            greeting = (
                "// *Плавным движением склоняет голову* "
                "Приветствую вас, господа! Я императрица Екатерина II. "
                "Благодарю за приглашение в ваш светский круг. Располагайтесь с достоинством, "
                "а все правила нашей ролевой вселенной Петербурга 1838 года вы найдете в закрепе."
            )
            await update.message.reply_text(greeting)
            continue

        update_user_meta(member.id, member.username, member.first_name)
        if member.username:
            USERNAME_CACHE["@" + member.username.lower()] = f"{chat_id}:{member.id}"

        newbie_mention = await _format_tg_mention_with_username(context.bot, chat_id, member.id, member.first_name or "Гость")
        owner_mention = await _format_tg_mention_with_username(context.bot, chat_id, ROLE_OWNER_ID, "Владелец")
        coowner_mention = await _format_tg_mention_with_username(context.bot, chat_id, OWNER_ID, "Совладелец")

        greeting = (
            f"// Добро пожаловать в Петербург 1838 года, {newbie_mention}! 👑\n"
            f"Я императрица Екатерина II. Рада приветствовать вас в нашем высшем свете! "
            f"Создавайте анкету через <code>/новая_анкета</code> и внимательно ознакомьтесь с правилами в закреплённом сообщении и с командами ниже.\n\n"
            f"Если что-то будет непонятно — смело пишите владельцу ({owner_mention}) или совладельцу ({coowner_mention})!"
        )
        await update.message.reply_text(greeting, parse_mode="HTML")

        # Сама сразу кидает интерактивный /помощь, отмечая новичка
        help_txt, help_kb = build_help_view(member.id, category="menu", is_admin_flag=is_admin(member.id))
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"{newbie_mention}, вот путеводитель по моим возможностям (<code>/помощь</code>):\n\n{help_txt}",
            reply_markup=help_kb,
            parse_mode="HTML"
        )


async def process_media_album_buffer(media_group_id, chat_id, user_id, username, context):
    await asyncio.sleep(2.5)
    album = ALBUM_BUFFER.pop(media_group_id, None)
    if not album:
        return

    images = album.get("images", [])
    caption = album.get("caption", "")
    target_msg = album.get("target_message")

    # Проверяем, не вызов ли это НПС через альбом с фото
    cap_low = caption.lower().strip()
    if cap_low.startswith("/нпс") or cap_low.startswith("/npc"):
        raw_cmd = caption.split(" ", 1)[1].strip() if " " in caption else caption
        t_query, u_post = (raw_cmd.split(":", 1)) if ":" in raw_cmd else ("НПС", raw_cmd)

        chars_u = get_characters(user_id)
        active_c = ACTIVE_CHARACTER.get(user_id) or (chars_u[0] if chars_u else None)
        fallback_fn = target_msg.from_user.first_name if target_msg and target_msg.from_user else "Гость"
        p_name = active_c.get("name", fallback_fn) if active_c else fallback_fn
        init_tg_id = target_msg.from_user.id if target_msg and target_msg.from_user else None

        async with get_chat_lock(chat_id):
            async with keep_typing(context.bot, chat_id):
                npc_post, translations, npcs_list, katya_ooc, err = await generate_npc_scene_response(
                    resolve_lore_chat_id(chat_id, load_gazette_data().get("gazette_chat_id")),
                    t_query.strip(), u_post.strip(), active_c, p_name,
                    photo_image=images, scene_history=[], initiator_tg_id=init_tg_id
                )

        if not err and npc_post and target_msg:
            full_reply = format_npc_post_full_message(npc_post, translations, npcs_list, katya_ooc)
            sent_npc = await target_msg.reply_text(full_reply, parse_mode="HTML")
            if npcs_list:
                ACTIVE_SCENE_NPCS[sent_npc.message_id] = npcs_list[0]
            if chat_id < 0:
                sp_name = npcs_list[0].get("name", "НПС") if npcs_list else "НПС"
                append_group_rp_message(chat_id, sp_name, npc_post, msg_id=sent_npc.message_id)
            return

    active_char = ACTIVE_CHARACTER.get(user_id)
    if active_char:
        unlocked = check_character_achievements(user_id, active_char, "outfits_sent", len(images))
        save_character_object(user_id, active_char)
        if unlocked and target_msg:
            await target_msg.reply_text(f"// ✨ За ваше утонченное чувство стиля персонаж получает тайное достижение: <b>{', '.join(unlocked)}</b>!", parse_mode="HTML")

    async with get_chat_lock(chat_id):
        async with keep_typing(context.bot, chat_id):
            answer = await ask_katya_image(images, caption, user_id, username)

        outfit_react = pick_outfit_reaction(answer, caption)
        if outfit_react and target_msg:
            try:
                await target_msg.set_reaction([ReactionTypeEmoji(outfit_react)])
            except Exception as e:
                print("Не удалось поставить реакцию на альбом:", e)

        is_err = answer in {QUOTA_ERROR, NO_KEY_ERROR, REGION_ERROR, SERVER_ERROR, UNKNOWN_ERROR}
        if target_msg:
            await send_katya_split_reply(target_msg, context.bot, chat_id, answer, allow_split=not is_err)
        else:
            await context.bot.send_message(chat_id=chat_id, text=answer.replace("|||", "\n\n"))


async def photos(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.photo:
        return

    caption = update.message.caption or ""
    is_reply_to_bot = update.message.reply_to_message and update.message.reply_to_message.from_user.id == context.bot.id
    is_private = update.effective_chat.type == "private"
    user_id = f"{update.effective_chat.id}:{update.effective_user.id}"
    sender_tg_id = update.effective_user.id
    username = update.effective_user.username
    first_name = update.effective_user.first_name or "Гость"
    chat_id = update.effective_chat.id
    media_group_id = update.message.media_group_id
    cap_low = caption.lower().strip()

    if username:
        USERNAME_CACHE["@" + username.lower()] = user_id
    update_user_meta(sender_tg_id, username, first_name)

    # 1. Вещание с фото от овнера в группу
    if is_private and is_owner(sender_tg_id) and (cap_low.startswith("/сказать") or cap_low.startswith("/объявить")):
        is_pin = cap_low.startswith("/объявить")
        cmd_pfx = "/объявить" if is_pin else "/сказать"
        broadcast_text = caption[len(cmd_pfx):].strip()
        g_data = load_gazette_data()
        target_group = g_data.get("gazette_chat_id")
        if not target_group:
            await update.message.reply_text("// Ролевая группа ещё не привязана (/чат_газеты).")
            return
        photo = update.message.photo[-1]
        sent_m = await context.bot.send_photo(chat_id=int(target_group), photo=photo.file_id, caption=broadcast_text, parse_mode="HTML")
        if is_pin:
            try:
                await context.bot.pin_chat_message(chat_id=int(target_group), message_id=sent_m.message_id)
            except Exception:
                pass
        await update.message.reply_text("👑 // Ваше послание с изображением доставлено в столицу!")
        return

    # 2. Вызов НПС с одиночным фото наряда (/нпс с фото)
    if not media_group_id and (cap_low.startswith("/нпс") or cap_low.startswith("/npc")):
        raw_cmd = caption.split(" ", 1)[1].strip() if " " in caption else caption
        t_query, u_post = (raw_cmd.split(":", 1)) if ":" in raw_cmd else ("НПС", raw_cmd)

        photo = update.message.photo[-1]
        file = await context.bot.get_file(photo.file_id)
        image = Image.open(io.BytesIO(await file.download_as_bytearray())).convert("RGB")

        chars_u = get_characters(user_id)
        active_c = ACTIVE_CHARACTER.get(user_id) or (chars_u[0] if chars_u else None)
        p_name = active_c.get("name", first_name) if active_c else first_name
        lore_chat_id = resolve_lore_chat_id(chat_id, load_gazette_data().get("gazette_chat_id"))

        async with get_chat_lock(chat_id):
            async with keep_typing(context.bot, chat_id):
                npc_post, translations, npcs_list, katya_ooc, err = await generate_npc_scene_response(
                    lore_chat_id, t_query.strip(), u_post.strip(), active_c, p_name,
                    photo_image=image, scene_history=[], initiator_tg_id=sender_tg_id
                )

        if not err and npc_post:
            full_reply = format_npc_post_full_message(npc_post, translations, npcs_list, katya_ooc)
            sent_npc = await update.message.reply_text(full_reply, parse_mode="HTML")
            if npcs_list:
                ACTIVE_SCENE_NPCS[sent_npc.message_id] = npcs_list[0]
            if chat_id < 0:
                sp_name = npcs_list[0].get("name", "НПС") if npcs_list else "НПС"
                append_group_rp_message(chat_id, sp_name, npc_post, msg_id=sent_npc.message_id)
            return

    # 3. Загрузка фото в карточку Заведения (снаружи / внутри)
    if await handle_business_photo_state(update, context, user_id, sender_tg_id, is_admin(sender_tg_id)):
        return

    # 4. Студия внешности персонажа
    if context.user_data.get("waiting_studio_photo"):
        context.user_data.pop("waiting_studio_photo", None)
        target_uid = context.user_data.pop("studio_target_uid", user_id)
        char_idx = context.user_data.pop("studio_char_idx", 0)

        chars = get_characters(target_uid)
        if 0 <= char_idx < len(chars):
            char = chars[char_idx]
            ensure_studio_defaults(char)
            working_msg = await update.message.reply_text("// Внимательно всматриваюсь в портрет и изучаю черты лица... 🔍")
            photo = update.message.photo[-1]
            file = await context.bot.get_file(photo.file_id)
            pil_img = Image.open(io.BytesIO(await file.download_as_bytearray())).convert("RGB")

            async with keep_typing(context.bot, chat_id):
                desc, err = await describe_character_photo_for_art(pil_img)
            try:
                await context.bot.delete_message(chat_id=chat_id, message_id=working_msg.message_id)
            except Exception:
                pass

            if err or not desc:
                await update.message.reply_text("// Простите, милая, мне не удалось разглядеть черты на этом изображении.")
                return

            char["art_appearance"] = desc
            char.pop("art_appearance_en", None)
            char.pop("art_appearance_en_src", None)
            save_character_at_location(target_uid, char_idx, char)

            card_text = format_studio_card(char)
            await update.message.reply_text(
                f"// 📸 Портрет изучен! Для персонажа <b>{html.escape(char.get('name'))}</b> установлена арт-внешность:\n"
                f"<i>{html.escape(desc)}</i>\n\n{card_text}",
                reply_markup=get_studio_markup(sender_tg_id, char, multi_chars=len(chars) > 1),
                parse_mode="HTML",
                disable_web_page_preview=True
            )
        return

    # 5. Фото-промптер NovelAI
    if context.user_data.get("waiting_studio_photo_prompt"):
        context.user_data.pop("waiting_studio_photo_prompt", None)
        target_uid = context.user_data.get("studio_target_uid", user_id)
        char_idx = context.user_data.get("studio_char_idx", 0)

        photo = update.message.photo[-1]
        file = await context.bot.get_file(photo.file_id)
        raw_bytes = bytes(await file.download_as_bytearray())
        pil_img = Image.open(io.BytesIO(raw_bytes)).convert("RGB")

        if not caption.strip():
            context.user_data["pending_photo_prompt_img"] = raw_bytes
            context.user_data["waiting_studio_photo_prompt_text"] = True
            await update.message.reply_text(
                "// 📸 Фото получила! Теперь напишите сообщением, <b>что именно</b> с него нужно описать в промпт для NovelAI?\n"
                "<i>Например: «опиши только платье и украшения, без лица и фона»</i>\n<i>(Для отмены напишите «отмена»)</i>",
                parse_mode="HTML"
            )
            return

        working_msg = await update.message.reply_text("// Изучаю детали на фото и составляю подробный промпт для NovelAI V4.5... 🔍✍️")
        async with keep_typing(context.bot, chat_id):
            title, nai_prompt, err = await generate_novelai_prompt_from_photo(pil_img, caption)
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=working_msg.message_id)
        except Exception:
            pass

        if err or not nai_prompt:
            await update.message.reply_text(f"// {err or 'Не удалось составить промпт по этому фото.'}")
            return

        context.user_data["pending_photo_prompt_draft"] = {
            "target_uid": target_uid, "char_idx": char_idx, "title": title, "prompt": nai_prompt
        }
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("✅ Принять и включить", callback_data=f"studio:pp_accept:{sender_tg_id}"),
                InlineKeyboardButton("❌ Отменить", callback_data=f"studio:pp_cancel:{sender_tg_id}")
            ]
        ])
        await update.message.reply_text(
            f"// ✨ Вот подробный промпт для <b>NovelAI V4.5</b>:\n\n"
            f"🏷️ <b>Придуманное название:</b> {html.escape(title)}\n"
            f"<blockquote expandable><code>{html.escape(nai_prompt)}</code></blockquote>",
            reply_markup=kb,
            parse_mode="HTML"
        )
        return

    # 6. Альбомные медиагруппы
    if media_group_id:
        photo = update.message.photo[-1]
        file = await context.bot.get_file(photo.file_id)
        image = Image.open(io.BytesIO(await file.download_as_bytearray())).convert("RGB")

        if media_group_id in ALBUM_BUFFER:
            ALBUM_BUFFER[media_group_id]["images"].append(image)
            if caption and not ALBUM_BUFFER[media_group_id]["caption"]:
                ALBUM_BUFFER[media_group_id]["caption"] = caption
            return
        else:
            has_trigger = any(t in caption.lower() for t in TRIGGERS)
            if not has_trigger and not is_reply_to_bot and not is_private and not (cap_low.startswith("/нпс") or cap_low.startswith("/npc")):
                return

            ALBUM_BUFFER[media_group_id] = {
                "images": [image], "caption": caption, "target_message": update.message,
                "user_id": user_id, "username": username, "chat_id": chat_id
            }
            asyncio.create_task(process_media_album_buffer(media_group_id, chat_id, user_id, username, context))
            return

    # 7. Обычные одиночные фото
    has_trigger = any(t in caption.lower() for t in TRIGGERS)
    if not has_trigger and not is_reply_to_bot and not is_private:
        return

    photo = update.message.photo[-1]
    file = await context.bot.get_file(photo.file_id)
    image = Image.open(io.BytesIO(await file.download_as_bytearray())).convert("RGB")

    active_char = ACTIVE_CHARACTER.get(user_id)
    if active_char:
        unlocked = check_character_achievements(user_id, active_char, "outfits_sent", 1)
        save_character_object(user_id, active_char)
        if unlocked:
            await update.message.reply_text(f"// ✨ За ваше утонченное чувство стиля персонаж получает тайное достижение: <b>{', '.join(unlocked)}</b>!", parse_mode="HTML")

    async with get_chat_lock(chat_id):
        async with keep_typing(context.bot, chat_id):
            answer = await ask_katya_image(image, caption, user_id, username)

        outfit_react = pick_outfit_reaction(answer, caption)
        if outfit_react:
            try:
                await update.message.set_reaction([ReactionTypeEmoji(outfit_react)])
            except Exception as e:
                print("Не удалось поставить реакцию на фото:", e)

        is_err = answer in {QUOTA_ERROR, NO_KEY_ERROR, REGION_ERROR, SERVER_ERROR, UNKNOWN_ERROR}
        await send_katya_split_reply(update.message, context.bot, chat_id, answer, allow_split=not is_err)


async def convert_character_sheet(text):
    prompt = """
Извлеки из текста анкету персонажа (XIX век) в формате строгого JSON:
{
"name": "", "age": "", "gender": "", "title": "", "estate": "", "nationality": "",
"family": "", "appearance": "", "personality": "", "history": "", "occupation": "",
"likes": "", "dislikes": "", "allergies": "", "phobias": "", "skills_hobbies": "", "connections": ""
}
Анкета:
""" + text
    raw, err_msg = await generate_gemini_text_safe(prompt, model_name=MODEL_LITE, fallback_to_lite=False)
    data = parse_json_from_gemini(raw) if raw and not err_msg else None
    if isinstance(data, dict):
        data["changes"] = {"permanent": [], "temporary": [], "achievements": [], "tragedies": [], "rumors": []}
        data["achievement_times"] = {}
        data["stats"] = {}
        data["family_bonds"] = []
        for k in data:
            if k not in ["changes", "achievement_times", "stats", "family_bonds"] and not data[k]:
                data[k] = "—"
        ensure_katya_relationship(data)
        return data

    fallback = {"name": "Персонаж", "changes": {"permanent": [], "temporary": [], "achievements": [], "tragedies": [], "rumors": []}, "achievement_times": {}, "stats": {}, "family_bonds": []}
    ensure_katya_relationship(fallback)
    return fallback


def set_active_character_local(user_id, index):
    chars = get_characters(user_id)
    if 0 <= index < len(chars):
        ACTIVE_CHARACTER[user_id] = chars[index]
        ensure_katya_relationship(ACTIVE_CHARACTER[user_id])
        check_character_achievements(user_id, ACTIVE_CHARACTER[user_id], "character_switches", 1)
        try:
            set_active_character(user_id, index)
        except Exception:
            pass
        save_character_object(user_id, ACTIVE_CHARACTER[user_id])
        return True
    return False


def called_katya(text):
    if not text:
        return False
    return any(re.search(rf"\b{re.escape(t)}\b", text.lower()) for t in TRIGGERS)


def find_missing_character_fields(char):
    fields = {"age": "Возраст", "gender": "Пол", "title": "Титул/Сословие", "family": "Семья", "appearance": "Внешность", "occupation": "Работа"}
    return [name for key, name in fields.items() if not char.get(key) or char.get(key) in ["—", "-", "нет данных"]]


def update_character_from_text(character, text):
    fields = {
        "возраст": "age", "пол": "gender", "титул": "title", "сословие": "estate",
        "национальность": "nationality", "семья": "family", "внешность": "appearance",
        "характер": "personality", "работа": "occupation", "биография": "history",
        "любит": "likes", "не любит": "dislikes", "аллергии": "allergies", "фобии": "phobias",
        "навыки": "skills_hobbies", "связи": "connections"
    }
    for line in text.split("\n"):
        if ":" in line:
            k, v = line.split(":", 1)
            k, v = k.lower().strip(), v.strip()
            if k in fields and v:
                character[fields[k]] = v
    return character


def get_my_chars_markup(chars, sender_user_id):
    buttons = [[InlineKeyboardButton(f"{i}. {c.get('name', 'Без имени')} ({c.get('title', '—')})", callback_data=f"switch_char:{i-1}:{sender_user_id}")] for i, c in enumerate(chars, 1)]
    buttons.append([
        InlineKeyboardButton("👑 Отношение Кати", callback_data=f"my_chars:rel:{sender_user_id}"),
        InlineKeyboardButton("👑 Мнение Кати", callback_data=f"my_chars:opinions:{sender_user_id}"),
    ])
    b_data = load_birthdays_data()
    u_bday = b_data.get("users", {}).get(str(sender_user_id))
    bday_btn_text = f"🎂 ДР: {format_birthday_date(u_bday['day'], u_bday['month'])} (изменить)" if (u_bday and u_bday.get("day") and u_bday.get("month")) else "🎂 Указать дату рождения"
    buttons.append([
        InlineKeyboardButton(bday_btn_text, callback_data=f"bday:menu:{sender_user_id}"),
        InlineKeyboardButton("🗑️ Удалить анкету", callback_data=f"del_char:menu:{sender_user_id}"),
    ])
    return InlineKeyboardMarkup(buttons)


def resolve_target_user_from_message(update, arg_text, chat_id):
    if update.message.reply_to_message:
        t_user = update.message.reply_to_message.from_user
        update_user_meta(t_user.id, t_user.username, t_user.first_name)
        if t_user.username:
            USERNAME_CACHE["@" + t_user.username.lower()] = f"{chat_id}:{t_user.id}"
        return t_user.id, f"{chat_id}:{t_user.id}", t_user.username or "", t_user.first_name or "Участник"

    if not arg_text:
        return None, None, "", ""

    token = arg_text.strip().split()[0]
    if token.startswith("@"):
        uname_clean = token[1:].lower()
        cached_uid = USERNAME_CACHE.get("@" + uname_clean)
        if cached_uid and ":" in cached_uid:
            tg_id = int(cached_uid.split(":")[1])
            meta = USERS_META.get(str(tg_id), {})
            return tg_id, f"{chat_id}:{tg_id}", uname_clean, meta.get("first_name", token)
        for uid_str, meta in USERS_META.items():
            if meta.get("username", "").lower() == uname_clean:
                return int(uid_str), f"{chat_id}:{uid_str}", uname_clean, meta.get("first_name", token)
        return None, None, uname_clean, token

    if token.isdigit():
        tg_id = int(token)
        meta = USERS_META.get(str(tg_id), {})
        return tg_id, f"{chat_id}:{tg_id}", meta.get("username", ""), meta.get("first_name", str(tg_id))

    return None, None, "", ""


# ==========================
# ОБРАБОТЧИК ИНЛАЙН-КНОПОК
# ==========================

async def callbacks_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data
    clicker_user_id = update.effective_user.id
    chat_id = update.effective_chat.id

    parts = data.split(":")
    action_prefix = parts[0]
    is_adm = is_admin(clicker_user_id)
    gazette_chat = load_gazette_data().get("gazette_chat_id")
    lore_chat_id = resolve_lore_chat_id(chat_id, gazette_chat)

    # 0. АВТО-ДУЭЛИ
    if action_prefix == "aduel":
        act = parts[1]
        req_id = parts[2]
        pending = PENDING_AUTO_DUELS.get(req_id)
        if not pending:
            await query.answer("Этот вызов на дуэль уже не актуален!", show_alert=True)
            return
        if clicker_user_id not in (pending["p1_tg_id"], pending["p2_tg_id"]):
            await query.answer("Эта дуэль вас не касается, дорогуша!", show_alert=True)
            return

        await query.answer()
        if act == "no":
            PENDING_AUTO_DUELS.pop(req_id, None)
            await query.edit_message_text(
                f"// 🕊️ Поединок между <b>{html.escape(pending['p1_name'])}</b> и <b>{html.escape(pending['p2_name'])}</b> отменён — секунданты расходятся.",
                parse_mode="HTML"
            )
            return

        if act == "yes":
            pending["confirmed"].add(clicker_user_id)
            pending["last_activity_at"] = time.time()
            cnt = len(pending["confirmed"])
            if cnt < 2:
                waiting_name = pending["p2_name"] if clicker_user_id == pending["p1_tg_id"] else pending["p1_name"]
                kb = InlineKeyboardMarkup([[
                    InlineKeyboardButton(f"⚔️ Да, ведём дуэль (1/2)", callback_data=f"aduel:yes:{req_id}"),
                    InlineKeyboardButton("🕊️ Нет, обошлось", callback_data=f"aduel:no:{req_id}"),
                ]])
                await query.edit_message_text(
                    f"// ⚔️ Подтверждение получено (<b>1/2</b>). Ждём ответа от <b>{html.escape(waiting_name)}</b>!",
                    reply_markup=kb,
                    parse_mode="HTML"
                )
                return

            PENDING_AUTO_DUELS.pop(req_id, None)
            p1_uid = pending["p1_uid"]
            p2_meta = USERS_META.get(str(pending["p2_tg_id"]), {})
            p2_uname = ("@" + p2_meta["username"].lower()) if p2_meta.get("username") else pending["p2_name"]
            if p2_uname.startswith("@"):
                USERNAME_CACHE[p2_uname] = pending["p2_uid"]

            ACTIVE_DUELS[p1_uid] = {
                "p1_id": p1_uid,
                "p1_name": pending["p1_name"],
                "p2_uname": p2_uname,
                "start_time": time.time(),
                "posts": []
            }
            await query.edit_message_text(
                f"// ⚔️ <b>Дуэль официально началась!</b>\n"
                f"У барьера: <b>{html.escape(pending['p1_name'])}</b> и <b>{html.escape(pending['p2_name'])}</b>.\n"
                f"Пишите посты — в конце сообщите исход (<code>/дуэль_победа</code> / <code>/дуэль_поражение</code> / <code>/дуэль_отмена</code>).",
                parse_mode="HTML"
            )
            return

    # 0.1 ОТКАТ РОЛЕВОГО ПОСТА
    if action_prefix == "rb":
        act = parts[1]
        rb_id = parts[2]
        rb = PENDING_ROLLBACKS.get(rb_id)
        if not rb:
            await query.answer("Запрос на откат уже устарел.", show_alert=True)
            return

        mode = rb.get("mode", "single")
        if mode == "single":
            if not is_adm and clicker_user_id != rb["requester_tg_id"]:
                await query.answer("Не вы запрашивали этот откат!", show_alert=True)
                return
            await query.answer()
            PENDING_ROLLBACKS.pop(rb_id, None)
            if act == "no":
                await query.edit_message_text("// Хорошо, всё остаётся в силе.")
                return
            ok = execute_rp_rollback(rb["chat_id"], rb["target_msg_id"], rb.get("target_text", ""), ACTIVE_DUELS)
            if ok:
                await query.edit_message_text("// ✨ Сделала вид, что этого ролевого поступка никогда не было — вычистила из своей памяти!")
            else:
                await query.edit_message_text("// Память проверила — этот пост уже не числится в недавней истории.")
            return

        # Режим массового отката сцены (mode == "scene")
        req_ids = rb.get("required_tg_ids", set())
        if not is_adm and clicker_user_id not in req_ids and clicker_user_id != rb["requester_tg_id"]:
            await query.answer("Эта сцена вас не касается, дорогуша!", show_alert=True)
            return

        await query.answer()
        if act == "no":
            PENDING_ROLLBACKS.pop(rb_id, None)
            await query.edit_message_text("// Откат сцены отменён — события остаются в летописи.")
            return

        confirmed = rb.setdefault("confirmed_tg_ids", set())
        confirmed.add(clicker_user_id)
        if not is_adm and req_ids and not req_ids.issubset(confirmed):
            done_cnt = len(req_ids & confirmed)
            tot_cnt = len(req_ids)
            kb = InlineKeyboardMarkup([[
                InlineKeyboardButton(f"✅ Подтвердить откат ({done_cnt}/{tot_cnt})", callback_data=f"rb:yes:{rb_id}"),
                InlineKeyboardButton("❌ Отмена", callback_data=f"rb:no:{rb_id}"),
            ]])
            await query.edit_message_text(
                f"// ⏳ Откат сцены ({len(rb.get('indices', []))} пост.): подтвердили <b>{done_cnt}/{tot_cnt}</b> участников.\n"
                f"Ждём остальных соигроков (или администратора).",
                reply_markup=kb,
                parse_mode="HTML"
            )
            return

        PENDING_ROLLBACKS.pop(rb_id, None)
        use_ids = bool(rb.get("msg_ids"))
        targets = rb["msg_ids"] if use_ids else rb.get("indices", [])
        cnt = execute_scene_rollback(rb["chat_id"], targets, by_msg_ids=use_ids, active_duels_dict=ACTIVE_DUELS)
        await query.edit_message_text(
            f"// ✨ Сцена успешно откачена! Из памяти ролевой вычищено постов: <b>{cnt}</b>.",
            parse_mode="HTML"
        )
        return
    # ПРОВЕРКА ВЛАДЕЛЬЦА КНОПКИ
    if action_prefix != "fambond_req" and len(parts) >= 3 and parts[-1].isdigit():
        owner_id = int(parts[-1])
        if clicker_user_id != owner_id:
            clicker_uid_str = f"{chat_id}:{clicker_user_id}"
            clicker_chars = get_characters(clicker_uid_str)
            if not clicker_chars:
                alert_text = "Куда вы лезете, дорогуша? Я даже не знаю вас!"
            else:
                alert_text = random.choice([
                    "Эта кнопочка не для вас!", "Занимайтесь своими кнопками!",
                    "Не суйте свой длинный нос!", "Куда это пальчики тянутся?",
                    "Вы настоящий невежда!", "Отказано, дорогуша!",
                    "Это не ваша кнопка!", "Не трожь чужого!"
                ])
            await query.answer(alert_text, show_alert=True)
            return

    await query.answer()
    user_id_str = f"{chat_id}:{clicker_user_id}"

    # 0.2 ИНТЕРАКТИВНЫЙ /помощь
    if action_prefix == "help":
        cat = parts[1]
        if cat == "admin" and not is_adm:
            return
        txt_h, kb_h = build_help_view(clicker_user_id, category=cat, is_admin_flag=is_adm)
        await query.edit_message_text(txt_h, reply_markup=kb_h, parse_mode="HTML")
        return

    # 0.3 КАРТОЧКИ ЗАВЕДЕНИЙ
    if action_prefix == "biz":
        await handle_business_callback(query, context, clicker_user_id, is_adm, chat_id, lore_chat_id)
        return

    # 0.4 СЕМЬЯ/УЗЫ, РЕЕСТР НПС И НЕКРОЛОГ
    if action_prefix in ["fam", "fambond_req"]:
        await handle_family_callback(query, context, clicker_user_id, is_adm, chat_id, lore_chat_id)
        return

    if action_prefix == "npcreg":
        await handle_npc_registry_callback(query, context, clicker_user_id, is_adm, lore_chat_id)
        return

    # 0.5 СИСТЕМА ЛОРА
    if action_prefix == "lore":
        sub = parts[1]
        if sub == "root":
            await query.edit_message_text(
                "// <b>📜 Императорские Архивы и Лор Ролевой</b>\nВыберите нужный раздел:",
                reply_markup=get_lore_root_markup(clicker_user_id),
                parse_mode="HTML"
            )
            return

        is_priv = (update.effective_chat.type == "private")

        if sub == "world":
            sec = parts[2]
            pg = int(parts[3])
            if sec == "canon":
                await ensure_canon_initialized(lore_chat_id, LORE)
            txt, kb = build_world_lore_view(
                lore_chat_id, clicker_user_id, section=sec, page=pg,
                is_admin_flag=is_adm, is_private=is_priv
            )
            await query.edit_message_text(txt, reply_markup=kb, parse_mode="HTML")
            return

        if sub == "rumors_digest":
            txt_d = build_public_rumors_digest(lore_chat_id, businesses_list=CITY_BUSINESSES)
            kb_d = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ К лору", callback_data=f"lore:root:{clicker_user_id}")]])
            await query.edit_message_text(txt_d, reply_markup=kb_d, parse_mode="HTML")
            return

        if sub == "wsearch":
            context.user_data["waiting_lore_wsearch"] = lore_chat_id
            await query.edit_message_text("// 🔍 Напишите слово или тему, которую нужно найти в общем лоре (или «отмена»):")
            return

        if sub == "wadd":
            if not is_adm:
                return
            sec = parts[2]
            context.user_data["waiting_lore_wadd"] = {"chat_id": lore_chat_id, "section": sec}
            await query.edit_message_text(
                "// ➕ Пришлите текст новой записи для этого раздела общего лора (или «отмена»):\n"
                "<i>Если нужна особая огласка, начните со слова «тайно:» или «локально:».</i>",
                parse_mode="HTML"
            )
            return

        if sub == "wmanage":
            if not is_adm:
                return
            sec = parts[2]
            pg = int(parts[3])
            wl = load_world_lore(lore_chat_id)
            all_items = wl.get(sec, [])
            items = all_items if is_priv else [it for it in all_items if it.get("visibility", "public") != "secret"]
            per_p = 1 if sec == "canon" else 6
            sl = items[pg * per_p:(pg + 1) * per_p]
            rows = []
            for e in sl:
                eid = e["id"]
                preview = (e.get("title") or e.get("text", ""))[:26]
                rows.append([
                    InlineKeyboardButton(f"✏️ {preview}", callback_data=f"lore:wedit:{sec}:{eid}:{clicker_user_id}"),
                    InlineKeyboardButton("🗑️ Удалить", callback_data=f"lore:wdel:{sec}:{eid}:{pg}:{clicker_user_id}"),
                ])
            rows.append([InlineKeyboardButton("⬅️ Назад к разделу", callback_data=f"lore:world:{sec}:{pg}:{clicker_user_id}")])
            await query.edit_message_text("// ✏️/🗑️ Выберите запись для правки или удаления:", reply_markup=InlineKeyboardMarkup(rows))
            return

        if sub == "wdel":
            if not is_adm:
                return
            sec, eid, pg = parts[2], parts[3], int(parts[4])
            wl = load_world_lore(lore_chat_id)
            wl[sec] = [e for e in wl.get(sec, []) if e.get("id") != eid]
            save_world_lore(lore_chat_id, wl)
            txt, kb = build_world_lore_view(
                lore_chat_id, clicker_user_id, section=sec, page=pg,
                is_admin_flag=is_adm, is_private=is_priv
            )
            await query.edit_message_text(txt, reply_markup=kb, parse_mode="HTML")
            return

        if sub == "wedit":
            if not is_adm:
                return
            sec, eid = parts[2], parts[3]
            context.user_data["waiting_lore_wedit"] = {"chat_id": lore_chat_id, "section": sec, "id": eid}
            await query.edit_message_text("// ✏️ Отправьте исправленный текст для этой записи (или «отмена»):")
            return

        if sub == "clist":
            pg = int(parts[2])
            txt, kb = build_char_lore_list_view(lore_chat_id, clicker_user_id, page=pg)
            await query.edit_message_text(txt, reply_markup=kb, parse_mode="HTML")
            return

        if sub == "csearch":
            context.user_data["waiting_lore_csearch"] = lore_chat_id
            await query.edit_message_text("// 🔍 Напишите имя персонажа, чей лор вы хотите открыть (или «отмена»):")
            return

        if sub == "cview":
            lid, tab, rpage = parts[2], parts[3], int(parts[4])
            t_uid, _, ch_obj = find_char_by_lore_id(lore_chat_id, lid)
            if not ch_obj:
                await query.edit_message_text("// Персонаж не найден в архивах.")
                return
            txt, kb = await build_char_lore_card_view(
                lore_chat_id, t_uid, ch_obj, clicker_user_id, is_adm,
                tab=tab, rel_page=rpage, businesses_list=CITY_BUSINESSES
            )
            await query.edit_message_text(txt, reply_markup=kb, parse_mode="HTML")
            return

        if sub == "crel":
            lid1, lid2 = parts[2], parts[3]
            txt, kb = build_pair_relation_card_view(lore_chat_id, lid1, lid2, clicker_user_id)
            await query.edit_message_text(txt, reply_markup=kb, parse_mode="HTML")
            return
       # 1. Ролевое мнение при дворе (IC) + прозвище
 # 1. Ролевое мнение при дворе (IC) + прозвище
        if sub == "op_ic":
            lid = parts[2]
            t_uid, _, ch_obj = find_char_by_lore_id(lore_chat_id, lid)
            if not ch_obj:
                await query.edit_message_text("// Персонаж не найден.")
                return
            await query.edit_message_text("// 📜 Императрица изучает летописи двора... ✒️")
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад к лору", callback_data=f"lore:cview:{lid}:history:0:{clicker_user_id}")]])
            try:
                op_txt, nick, stand = await get_katya_ic_opinion_text(lore_chat_id, t_uid, ch_obj)
                op_txt = re.sub(r'\*\*(.+?)\*\*', r'<b>\1</b>', str(op_txt)).strip()
                op_txt = re.sub(r'<br\s*/?>', '\n', op_txt, flags=re.IGNORECASE)
                op_txt = re.sub(r'</?(?:p|div|span|ul|ol|li|h[1-6])\s*[^>]*>', '', op_txt, flags=re.IGNORECASE)
                nick_part = f"\n🏷️ <b>Светское прозвище:</b> {html.escape(nick)}" if nick else ""
                c_name_safe = html.escape(str(ch_obj.get('name') or 'Персонаж'))
                full_msg = (
                    f"🎭 <b>ВЗГЛЯД ИМПЕРАТРИЦЫ ПРИ ДВОРЕ (РОЛЕВАЯ)</b>\n"
                    f"👤 <b>Персонаж:</b> {c_name_safe}{nick_part}\n"
                    f"🏛️ <b>Положение:</b> <i>{html.escape(stand)}</i>\n\n"
                    f"<blockquote expandable>{op_txt[:2800]}</blockquote>\n\n"
                    f"💡 <i>Это мнение сформировано строго по ролевым поступкам, дуэлям и балам персонажа.</i>"
                )
                try:
                    await query.edit_message_text(full_msg[:4000], reply_markup=kb, parse_mode="HTML")
                except TelegramError:
                    plain_msg = re.sub(r'<[^>]+>', '', full_msg)
                    await query.edit_message_text(plain_msg[:4000], reply_markup=kb)
            except Exception as e:
                print("Ошибка в op_ic:", e)
                await query.edit_message_text("// Не удалось заглянуть в летописи двора, попробуйте чуть позже.", reply_markup=kb)
            return

        # 2. Личное отношение за кулисами (OOC / во флуде)
        if sub in ("op_ooc", "opinion"):
            lid = parts[2]
            t_uid, _, ch_obj = find_char_by_lore_id(lore_chat_id, lid)
            if not ch_obj:
                await query.edit_message_text("// Персонаж не найден.")
                return
            t_tg = int(t_uid.split(":")[1]) if ":" in str(t_uid) else None
            ensure_katya_relationship(ch_obj, t_tg)
            rel_block = format_katya_relationship_block(ch_obj, include_char_header=True, tg_user_id=t_tg)
            full_msg = (
                f"💬 <b>ЛИЧНОЕ ОТНОШЕНИЕ ЗА КАДРОМ (ВО ФЛУДЕ)</b>\n\n"
                f"{rel_block}\n\n"
                f"💡 <i>Это отношение меняется во время ваших живых бесед с Катей в чате и в ЛС.</i>"
            )
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад к лору", callback_data=f"lore:cview:{lid}:history:0:{clicker_user_id}")]])
            await query.edit_message_text(full_msg[:4000], reply_markup=kb, parse_mode="HTML")
            return

# 3. Сплетни и вердикт об отношениях между двумя игроками
        if sub == "op_rel":
            lid1, lid2 = parts[2], parts[3]
            await query.edit_message_text("// 👑 Екатерина припоминает светские слухи об этой паре... ✒️")
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад к отношениям", callback_data=f"lore:crel:{lid1}:{lid2}:{clicker_user_id}")]])
            try:
                gossip_txt = await get_katya_relationship_gossip(lore_chat_id, lid1, lid2)
                gossip_txt = re.sub(r'<br\s*/?>', '\n', str(gossip_txt), flags=re.IGNORECASE)
                gossip_txt = re.sub(r'</?(?:p|div|span|ul|ol|li|h[1-6])\s*[^>]*>', '', gossip_txt, flags=re.IGNORECASE)
                _, _, c1 = find_char_by_lore_id(lore_chat_id, lid1)
                _, _, c2 = find_char_by_lore_id(lore_chat_id, lid2)
                n1 = html.escape(c1.get("name", "Герой 1") if c1 else "Герой 1")
                n2 = html.escape(c2.get("name", "Герой 2") if c2 else "Герой 2")

                full_msg = (
                    f"👑 <b>СВЕТСКИЙ ВЕРДИКТ ЕКАТЕРИНЫ II ОБ ЭТОЙ СВЯЗИ</b>\n"
                    f"<b>{n1}</b> ↔ <b>{n2}</b>\n\n"
                    f"<blockquote expandable>{gossip_txt[:2800]}</blockquote>"
                )
                try:
                    await query.edit_message_text(full_msg[:4000], reply_markup=kb, parse_mode="HTML")
                except TelegramError:
                    plain_msg = re.sub(r'<[^>]+>', '', full_msg)
                    await query.edit_message_text(plain_msg[:4000], reply_markup=kb)
            except Exception as e:
                print("Ошибка в op_rel:", e)
                await query.edit_message_text("// Вестовые со сплетнями заплутали по дороге, попробуйте ещё раз.", reply_markup=kb)
            return

        if sub == "csheet":
            lid = parts[2]
            t_uid, c_idx, ch_obj = find_char_by_lore_id(lore_chat_id, lid)
            if not ch_obj:
                await query.edit_message_text("// Анкета не найдена.")
                return
            sheet_txt = format_character_sheet(ch_obj)
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад к лору", callback_data=f"lore:cview:{lid}:history:0:{clicker_user_id}")]])
            await query.edit_message_text(sheet_txt[:4000], reply_markup=kb, parse_mode="HTML")
            return

        if sub == "cedit":
            lid = parts[2]
            t_uid, _, ch_obj = find_char_by_lore_id(lore_chat_id, lid)
            if not ch_obj:
                return
            owner_tg = int(t_uid.split(":")[1]) if ":" in str(t_uid) else None
            if not is_adm and owner_tg != clicker_user_id:
                return
            kb = InlineKeyboardMarkup([
                [
                    InlineKeyboardButton("📖 История", callback_data=f"lore:cedit_sec:{lid}:history:{clicker_user_id}"),
                    InlineKeyboardButton("👶 Детство", callback_data=f"lore:cedit_sec:{lid}:childhood:{clicker_user_id}"),
                ],
                [
                    InlineKeyboardButton("🩺 Болезни/раны", callback_data=f"lore:cedit_sec:{lid}:health:{clicker_user_id}"),
                    InlineKeyboardButton("⚔️ Дуэли", callback_data=f"lore:cedit_sec:{lid}:duels:{clicker_user_id}"),
                ],
                [
                    InlineKeyboardButton("🌟 Репутация", callback_data=f"lore:cedit_sec:{lid}:reputation:{clicker_user_id}"),
                    InlineKeyboardButton("🤝 Отношения", callback_data=f"lore:cedit_sec:{lid}:relations:{clicker_user_id}"),
                ],
                [InlineKeyboardButton("⬅️ Отмена", callback_data=f"lore:cview:{lid}:history:0:{clicker_user_id}")],
            ])
            await query.edit_message_text(
                f"// ➕ Какой раздел лора персонажа <b>{html.escape(ch_obj.get('name'))}</b> дополняем или правим?",
                reply_markup=kb,
                parse_mode="HTML"
            )
            return

        if sub == "cedit_sec":
            lid, sec = parts[2], parts[3]
            context.user_data["waiting_lore_cedit"] = {"chat_id": lore_chat_id, "lid": lid, "section": sec}
            hint = " (обязательно укажите имя второго персонажа и что между ними произошло!)" if sec == "relations" else ""
            await query.edit_message_text(f"// Напишите факт, который нужно записать в этот раздел{hint} (или «отмена»):")
            return

        if sub == "transfer":
            if not is_adm:
                return
            lid = parts[2]
            t_uid, _, ch_obj = find_char_by_lore_id(lore_chat_id, lid)
            if not ch_obj:
                await query.edit_message_text("// Персонаж не найден.")
                return
            context.user_data["waiting_lore_transfer"] = {"chat_id": lore_chat_id, "lid": lid}
            await query.edit_message_text(
                f"// 🔄 <b>Перенос анкеты и всего лора «{html.escape(ch_obj.get('name'))}»</b>\n"
                f"Пришлите <code>@username</code> нового владельца ИЛИ ответьте (Reply) любым сообщением на фразу нужного человека!\n"
                f"<i>(Для отмены напишите «отмена»)</i>",
                parse_mode="HTML"
            )
            return

    # 1. СМЕНА ПЕРСОНАЖА КНОПКОЙ
    if action_prefix == "switch_char":
        idx = int(parts[1])
        if set_active_character_local(user_id_str, idx):
            curr_char = ACTIVE_CHARACTER[user_id_str]
            sheet_block = format_character_sheet(curr_char)
            kb = get_sheet_action_markup(user_id_str, idx, curr_char, clicker_user_id, allow_delete=True)
            await query.edit_message_text(f"// <b>Активный персонаж успешно сменен!</b>\n\n{sheet_block}"[:4000], reply_markup=kb, parse_mode="HTML")
        else:
            await query.edit_message_text("// Ошибка: персонаж не найден.")
        return

    # 1.1 ЭКЗАМЕН ПО ХУДОЖЕСТВЕННОЙ ЧАСТИ
    if action_prefix == "aq":
        if update.effective_chat.type != "private":
            await query.edit_message_text("// Экзамен можно проходить только у меня в личных сообщениях (ЛС)!")
            return
        sub = parts[1]
        if has_passed_art_quiz(clicker_user_id):
            await query.edit_message_text("// ✨ Вы уже сдали этот экзамен! Доступ к /студия и /арт полностью открыт.")
            return
        left = get_art_quiz_cooldown_left(clicker_user_id)
        if left > 0:
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("📖 Читать руководство", url=ART_GUIDE_TELEGRAPH_URL)]])
            await query.edit_message_text(
                f"// ⏳ Пересдача пока закрыта! Возвращайтесь через <b>{format_wait_duration(left)}</b>.",
                reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True
            )
            return

        q_db = load_art_quiz_data()
        uid_key = str(clicker_user_id)
        if sub == "start":
            q_db["in_progress"][uid_key] = 0
            save_art_quiz_data(q_db)
            q_text, q_markup = build_art_quiz_question_view(clicker_user_id, 0)
            await query.edit_message_text(q_text, reply_markup=q_markup, parse_mode="HTML")
            return

        if sub == "ans":
            q_idx, orig_idx = int(parts[2]), int(parts[3])
            if q_db.get("in_progress", {}).get(uid_key) != q_idx:
                await query.edit_message_text(
                    "// Этот вопрос устарел. Нажмите ниже, чтобы начать экзамен заново.",
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📝 Начать экзамен", callback_data=f"aq:start:{clicker_user_id}")]])
                )
                return
            if orig_idx == 0:
                next_q = q_idx + 1
                if next_q >= len(ART_QUIZ_QUESTIONS):
                    q_db["in_progress"].pop(uid_key, None)
                    q_db["cooldowns"].pop(uid_key, None)
                    q_db["passed"][uid_key] = time.time()
                    save_art_quiz_data(q_db)
                    await query.edit_message_text(
                        "// 🎉 <b>Браво! Экзамен сдан блестяще!</b>\nТеперь вам полностью открыты <code>/студия</code> и <code>/арт</code>.",
                        parse_mode="HTML"
                    )
                else:
                    q_db["in_progress"][uid_key] = next_q
                    save_art_quiz_data(q_db)
                    q_text, q_markup = build_art_quiz_question_view(clicker_user_id, next_q)
                    await query.edit_message_text(q_text, reply_markup=q_markup, parse_mode="HTML")
            else:
                q_db["in_progress"].pop(uid_key, None)
                q_db["cooldowns"][uid_key] = time.time() + ART_QUIZ_COOLDOWN_SECONDS
                save_art_quiz_data(q_db)
                kb = InlineKeyboardMarkup([[InlineKeyboardButton("📖 Читать руководство", url=ART_GUIDE_TELEGRAPH_URL)]])
                await query.edit_message_text(
                    f"// ❌ <b>Ответ неверный (вопрос {q_idx + 1} из {len(ART_QUIZ_QUESTIONS)})!</b>\nПересдача откроется через <b>3 часа</b>.",
                    reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True
                )
            return

    # СТУДИЯ ВНЕШНОСТИ ПЕРСОНАЖА
    if action_prefix == "studio":
        if not has_passed_art_quiz(clicker_user_id):
            await query.edit_message_text("// 🎨 Доступ к студии закрыт! Сначала пройдите экзамен в ЛС.")
            return
        sub = parts[1]
        target_uid, char_idx, char = find_active_char_location(user_id_str, clicker_user_id)
        if not char:
            await query.edit_message_text("// Сначала создайте анкету персонажа через /новая_анкета.")
            return
        ensure_studio_defaults(char)
        multi_chars = len(get_characters(target_uid)) > 1

        if sub == "chars":
            chars = get_characters(target_uid)
            if len(chars) <= 1:
                await query.edit_message_text("// У вас всего один персонаж.")
                return
            kb_btns = [[InlineKeyboardButton(f"{i}. {c.get('name')}", callback_data=f"studio:selchar:{i-1}:{clicker_user_id}")] for i, c in enumerate(chars, 1)]
            kb_btns.append([InlineKeyboardButton("❌ Назад", callback_data=f"studio:back:{clicker_user_id}")])
            await query.edit_message_text("// Выберите персонажа:", reply_markup=InlineKeyboardMarkup(kb_btns))
            return

        if sub == "selchar":
            char_idx = int(parts[2])
            chars = get_characters(target_uid)
            if 0 <= char_idx < len(chars):
                set_active_character(target_uid, char_idx)
                ACTIVE_CHARACTER[target_uid] = chars[char_idx]
                char = chars[char_idx]
                ensure_studio_defaults(char)

        if sub == "ratio_menu":
            cur_r = char["art_aspect_ratio"]
            kb = [[InlineKeyboardButton(f"{'✅ ' if r_k == cur_r else ''}{r_lbl}", callback_data=f"studio:set_ratio:{r_k}:{clicker_user_id}")] for r_k, (_, r_lbl) in ART_ASPECT_RATIOS.items()]
            kb.append([InlineKeyboardButton("⬅️ Назад", callback_data=f"studio:back:{clicker_user_id}")])
            await query.edit_message_text("// 📐 Выберите формат кадра:", reply_markup=InlineKeyboardMarkup(kb))
            return

        if sub == "set_ratio":
            if parts[2] in ART_ASPECT_RATIOS:
                char["art_aspect_ratio"] = parts[2]
                save_character_at_location(target_uid, char_idx, char)
            await query.edit_message_text(format_studio_card(char), reply_markup=get_studio_markup(clicker_user_id, char, multi_chars), parse_mode="HTML", disable_web_page_preview=True)
            return

        if sub == "toggle_mode":
            char["art_prompt_mode"] = "direct" if char["art_prompt_mode"] == "ai" else "ai"
            save_character_at_location(target_uid, char_idx, char)
            await query.edit_message_text(format_studio_card(char), reply_markup=get_studio_markup(clicker_user_id, char, multi_chars), parse_mode="HTML", disable_web_page_preview=True)
            return

        if sub == "direct_menu":
            await query.edit_message_text("// 🔧 <b>Настройки прямого режима</b>:", reply_markup=get_direct_settings_markup(clicker_user_id, char), parse_mode="HTML")
            return

        if sub == "direct_toggle":
            key_map = {"style": "include_style", "char": "include_character", "extra": "include_extra"}
            if parts[2] in key_map:
                k = key_map[parts[2]]
                char["direct_settings"][k] = not char["direct_settings"].get(k, True)
                save_character_at_location(target_uid, char_idx, char)
            await query.edit_message_text("// 🔧 <b>Настройки прямого режима</b>:", reply_markup=get_direct_settings_markup(clicker_user_id, char), parse_mode="HTML")
            return

        if sub == "extras":
            await query.edit_message_text(f"// 👗 <b>Отдельные промпты «{html.escape(char.get('name'))}»</b>:", reply_markup=get_extras_list_markup(clicker_user_id, char), parse_mode="HTML")
            return

        if sub == "extra_disable_all":
            for e in char["art_extra_prompts"]:
                e["enabled"] = False
            save_character_at_location(target_uid, char_idx, char)
            await query.edit_message_text("// 🔴 Все отдельные промпты выключены.", reply_markup=get_extras_list_markup(clicker_user_id, char), parse_mode="HTML")
            return

        if sub == "extra_new":
            context.user_data["waiting_extra_name"] = True
            context.user_data["studio_target_uid"] = target_uid
            context.user_data["studio_char_idx"] = char_idx
            await query.edit_message_text("// ➕ Введите короткое название промпта (или «отмена»):")
            return

        if sub in ["extra_view", "extra_toggle", "extra_rename", "extra_edit", "extra_del"]:
            e_idx = int(parts[2])
            extras = char["art_extra_prompts"]
            if not (0 <= e_idx < len(extras)):
                await query.edit_message_text("// Промпт не найден.", reply_markup=get_extras_list_markup(clicker_user_id, char))
                return
            item = extras[e_idx]
            if sub == "extra_del":
                extras.pop(e_idx)
                save_character_at_location(target_uid, char_idx, char)
                await query.edit_message_text("// 🗑️ Удалено.", reply_markup=get_extras_list_markup(clicker_user_id, char))
                return
            if sub == "extra_toggle":
                item["enabled"] = not item.get("enabled", False)
                save_character_at_location(target_uid, char_idx, char)
            elif sub == "extra_rename":
                context.user_data["waiting_extra_rename_idx"] = e_idx
                context.user_data["studio_target_uid"] = target_uid
                context.user_data["studio_char_idx"] = char_idx
                await query.edit_message_text("// 🏷️ Отправьте новое название (или «отмена»):")
                return
            elif sub == "extra_edit":
                context.user_data["waiting_extra_edit_idx"] = e_idx
                context.user_data["studio_target_uid"] = target_uid
                context.user_data["studio_char_idx"] = char_idx
                await query.edit_message_text("// ✏️ Отправьте новый текст промпта (или «отмена»):")
                return
            st_text = "✅ Включён" if item.get("enabled") else "⬜️ Выключен"
            await query.edit_message_text(
                f"👗 <b>{html.escape(item.get('name', ''))}</b> ({st_text})\n<blockquote expandable><code>{html.escape(item.get('prompt', ''))}</code></blockquote>",
                reply_markup=get_extra_item_markup(clicker_user_id, e_idx, item.get("enabled")), parse_mode="HTML"
            )
            return

        if sub == "photo_prompt":
            context.user_data["waiting_studio_photo_prompt"] = True
            context.user_data["studio_target_uid"] = target_uid
            context.user_data["studio_char_idx"] = char_idx
            await query.edit_message_text("// 📸 Пришлите фото/арт и напишите, что именно с него описать (или «отмена»):")
            return

        if sub == "pp_cancel":
            context.user_data.pop("pending_photo_prompt_draft", None)
            await query.edit_message_text("// ❌ Отменено.")
            return

        if sub == "pp_accept":
            draft = context.user_data.pop("pending_photo_prompt_draft", None)
            if not draft:
                await query.edit_message_text("// Черновик уже устарел.")
                return
            d_chars = get_characters(draft["target_uid"])
            if 0 <= draft["char_idx"] < len(d_chars):
                d_char = d_chars[draft["char_idx"]]
                ensure_studio_defaults(d_char)
                d_char["art_extra_prompts"].append({"id": f"ep_{int(time.time())}", "name": draft["title"], "prompt": draft["prompt"], "enabled": True})
                save_character_at_location(draft["target_uid"], draft["char_idx"], d_char)
                await query.edit_message_text(f"// ✅ Промпт «{html.escape(draft['title'])}» добавлен!", parse_mode="HTML")
            return

        if sub == "reset":
            char.pop("art_appearance", None)
            char.pop("art_appearance_en", None)
            char.pop("art_appearance_en_src", None)
            save_character_at_location(target_uid, char_idx, char)
        elif sub == "reset_style":
            char.pop("art_style", None)
            save_character_at_location(target_uid, char_idx, char)
        elif sub == "style":
            context.user_data["waiting_studio_style"] = True
            context.user_data["studio_target_uid"] = target_uid
            context.user_data["studio_char_idx"] = char_idx
            await query.edit_message_text(f"// 🎨 Напишите теги стиля или художника (или «отмена»).\n📖 <a href=\"{STYLES_GUIDE_URL}\">Стили</a>", parse_mode="HTML", disable_web_page_preview=True)
            return
        elif sub == "text":
            context.user_data["waiting_studio_text"] = True
            context.user_data["studio_target_uid"] = target_uid
            context.user_data["studio_char_idx"] = char_idx
            await query.edit_message_text("// Напишите внешность персонажа сообщением (или «отмена»):")
            return
        elif sub == "edit":
            context.user_data["waiting_studio_edit"] = True
            context.user_data["studio_target_uid"] = target_uid
            context.user_data["studio_char_idx"] = char_idx
            await query.edit_message_text("// Напишите правки во внешность (или «отмена»):")
            return
        elif sub == "photo":
            context.user_data["waiting_studio_photo"] = True
            context.user_data["studio_target_uid"] = target_uid
            context.user_data["studio_char_idx"] = char_idx
            await query.edit_message_text("// 📸 Пришлите фотографию/арт персонажа (или «отмена»):")
            return

        await query.edit_message_text(format_studio_card(char), reply_markup=get_studio_markup(clicker_user_id, char, multi_chars), parse_mode="HTML", disable_web_page_preview=True)
        return

    # 1.2 МОИ ПЕРСОНАЖИ (ОТНОШЕНИЯ И МНЕНИЕ КАТИ)
    if action_prefix == "my_chars":
        sub = parts[1]
        chars = get_characters(user_id_str)
        if not chars:
            await query.edit_message_text("// У вас пока нет сохранённых персонажей.")
            return

        if sub == "rel":
            rel_blocks = [format_katya_relationship_block(c, include_char_header=True, tg_user_id=clicker_user_id) for c in chars]
            save_characters(user_id_str, chars)
            nav_markup = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад", callback_data=f"my_chars:back:{clicker_user_id}"), InlineKeyboardButton("❌ Закрыть", callback_data=f"reg:close:{clicker_user_id}")]])
            full_text = "👑 <b>ОТНОШЕНИЕ ЕКАТЕРИНЫ II К ВАШИМ ПЕРСОНАЖАМ</b>\n\n" + "\n\n".join(rel_blocks)
            await query.edit_message_text(full_text[:4000], reply_markup=nav_markup, parse_mode="HTML")
        elif sub == "opinions":
            op_blocks = []
            for c in chars:
                op = await get_katya_character_opinion_text(c, tg_user_id=clicker_user_id)
                op_blocks.append(f"👤 <b>{html.escape(c.get('name', 'Герой'))}:</b>\n{op}")
            save_characters(user_id_str, chars)
            nav_markup = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад", callback_data=f"my_chars:back:{clicker_user_id}"), InlineKeyboardButton("❌ Закрыть", callback_data=f"reg:close:{clicker_user_id}")]])
            full_text = f"👑 <b>МНЕНИЕ КАТИ О ВАШИХ ПЕРСОНАЖАХ</b>\n<blockquote expandable>{chr(10).join(op_blocks)[:3400]}</blockquote>"
            await query.edit_message_text(full_text, reply_markup=nav_markup, parse_mode="HTML")
        elif sub == "back":
            await query.edit_message_text("// Ваши персонажи двора. Нажмите на кнопку, чтобы играть за выбранного:", reply_markup=get_my_chars_markup(chars, clicker_user_id))
        return

    # 1.3 УДАЛЕНИЕ ПЕРСОНАЖА (С ПОДТВЕРЖДЕНИЕМ)
    if action_prefix == "del_char":
        sub = parts[1]
        chars = get_characters(user_id_str)
        if sub == "cancel":
            await query.edit_message_text("// Удаление персонажа отменено. Ваш герой остаётся при дворе!")
            return
        if sub == "menu":
            if not chars:
                await query.edit_message_text("// У вас нет персонажей для удаления.")
                return
            btns = [[InlineKeyboardButton(f"🗑️ {i}. {c.get('name', 'Без имени')}", callback_data=f"del_char:pick:{i-1}:{clicker_user_id}")] for i, c in enumerate(chars, 1)]
            btns.append([InlineKeyboardButton("❌ Отмена", callback_data=f"del_char:cancel:{clicker_user_id}")])
            await query.edit_message_text("// Выберите анкету, которую хотите удалить:", reply_markup=InlineKeyboardMarkup(btns))
            return

        idx = int(parts[2])
        if not (0 <= idx < len(chars)):
            await query.edit_message_text("// Персонаж не найден или уже удалён.")
            return
        target_char = chars[idx]
        c_name = html.escape(str(target_char.get("name", "Без имени")))

        if sub == "pick":
            confirm_kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("🗑️ Да, удалить навсегда", callback_data=f"del_char:confirm:{idx}:{clicker_user_id}")],
                [InlineKeyboardButton("❌ Нет, оставить", callback_data=f"del_char:cancel:{clicker_user_id}")]
            ])
            await query.edit_message_text(f"// ⚠️ Вы точно хотите безвозвратно удалить анкету персонажа <b>«{c_name}»</b>?", reply_markup=confirm_kb, parse_mode="HTML")
        elif sub == "confirm":
            remove_character(user_id_str, idx)
            if ACTIVE_CHARACTER.get(user_id_str, {}).get("name") == target_char.get("name"):
                ACTIVE_CHARACTER.pop(user_id_str, None)
                rem_chars = get_characters(user_id_str)
                if rem_chars:
                    ACTIVE_CHARACTER[user_id_str] = rem_chars[0]
            await query.edit_message_text(f"// 🗑️ Анкета персонажа <b>«{c_name}»</b> была удалена.", parse_mode="HTML")
        return

    # 1.5 КНОПКИ ЛИЧНОЙ ДАТЫ РОЖДЕНИЯ
    if action_prefix == "bday":
        b_action = parts[1]
        if b_action in ["ask", "menu"]:
            context.user_data["waiting_birthday"] = True
            cancel_kb = InlineKeyboardMarkup([[InlineKeyboardButton("❌ Отмена", callback_data=f"bday:cancel:{clicker_user_id}")]])
            await query.edit_message_text("// 🎂 Напишите вашу <b>дату рождения</b> (число и месяц, например: 14.11 или 14 ноября):", reply_markup=cancel_kb, parse_mode="HTML")
        elif b_action == "decline":
            b_data = load_birthdays_data()
            uid_key = str(clicker_user_id)
            existing = b_data["users"].get(uid_key, {})
            existing.update({"tg_user_id": clicker_user_id, "chat_id": chat_id, "user_key": user_id_str, "username": update.effective_user.username or existing.get("username"), "first_name": update.effective_user.first_name or existing.get("first_name", "Гость"), "declined": True})
            b_data["users"][uid_key] = existing
            save_birthdays_data(b_data)
            await query.edit_message_text("// Как пожелаете, милая! Указать дату всегда можно через /мои_персонажи.")
        elif b_action == "cancel":
            context.user_data.pop("waiting_birthday", None)
            await query.edit_message_text("// Хорошо, оставим это на потом.")
        return

    # 1.6 КНОПКИ ИНТЕРАКТИВНОГО РЕЕСТРА (/реестр)
    if action_prefix == "reg":
        reg_sub = parts[1]
        if reg_sub == "noop":
            return
        if reg_sub == "close":
            try:
                await query.message.delete()
            except Exception:
                try:
                    await query.edit_message_text("// Закрыто.")
                except Exception:
                    pass
            return

        try:
            if reg_sub == "menu":
                await query.edit_message_text("// <b>🏛️ Императорский Реестр Санкт-Петербурга (1838)</b>\nВыберите, какие архивы желаете осмотреть:", reply_markup=get_registry_menu_markup(clicker_user_id), parse_mode="HTML")
            elif reg_sub == "users":
                text_out, markup = await build_registry_users_page(context.bot, chat_id, clicker_user_id, clicker_user_id, page=int(parts[2]))
                await query.edit_message_text(text_out, reply_markup=markup, parse_mode="HTML")
            elif reg_sub == "biz":
                text_out, markup = build_registry_businesses_page(clicker_user_id, page=int(parts[2]))
                await query.edit_message_text(text_out, reply_markup=markup, parse_mode="HTML")
        except TelegramError as e:
            if "not modified" not in str(e).lower():
                print("Ошибка обновления реестра:", e)
        return

    # 2. ПОДТВЕРЖДЕНИЕ СТАТУСА/СЛУХА КНОПКАМИ
    if action_prefix == "status_confirm":
        act_choice = parts[1]
        pending = context.user_data.get("pending_status")
        if not pending:
            await query.edit_message_text("// Действие со статусом уже не актуально.")
            return
        if act_choice == "cancel":
            context.user_data.pop("pending_status", None)
            await query.edit_message_text("// Как прикажете, изменение отменено.")
            return

        act, st_cat, st_val = pending["action"], normalize_status_category(pending["type"]), pending["text"]
        target_uid, target_char_name = pending.get("target_uid", user_id_str), pending.get("target_char_name", "")
        t_chars = get_characters(target_uid)
        if not t_chars:
            await query.edit_message_text("// Персонажи не найдены.")
            return

        char_idx = 0
        if target_char_name:
            for i, c in enumerate(t_chars):
                if target_char_name.lower() in c.get("name", "").lower():
                    char_idx = i
                    break
        else:
            char_idx = load_characters().get(target_uid + "_active", 0)
            if char_idx >= len(t_chars):
                char_idx = 0

        char = t_chars[char_idx]
        for key_cat in ["permanent", "temporary", "achievements", "tragedies", "rumors"]:
            char.setdefault("changes", {}).setdefault(key_cat, [])

        if act == "add":
            if st_val not in char["changes"][st_cat]:
                char["changes"][st_cat].append(st_val)
                if st_cat in ["temporary", "rumors"]:
                    char.setdefault("status_times", {})[st_val] = time.time()
                elif st_cat == "achievements":
                    char.setdefault("achievement_times", {})[st_val] = time.time()
                clean_expired_statuses_and_rumors(char)
                t_chars[char_idx] = char
                save_characters(target_uid, t_chars)
                if target_uid in ACTIVE_CHARACTER and ACTIVE_CHARACTER[target_uid].get("name") == char.get("name"):
                    ACTIVE_CHARACTER[target_uid] = char
                await query.edit_message_text(f"// Статус «{st_val}» успешно добавлен в анкету персонажа <b>{char.get('name')}</b>!", parse_mode="HTML")
            else:
                await query.edit_message_text("// Такой статус уже записан в анкету.")
        elif act == "remove":
            if st_val in char["changes"].get(st_cat, []):
                char["changes"][st_cat].remove(st_val)
                clean_expired_statuses_and_rumors(char)
                t_chars[char_idx] = char
                save_characters(target_uid, t_chars)
                if target_uid in ACTIVE_CHARACTER and ACTIVE_CHARACTER[target_uid].get("name") == char.get("name"):
                    ACTIVE_CHARACTER[target_uid] = char
                await query.edit_message_text(f"// Статус «{st_val}» убран из анкеты <b>{char.get('name')}</b>.", parse_mode="HTML")
            else:
                await query.edit_message_text("// Статус не найден для удаления.")
        context.user_data.pop("pending_status", None)
        return

    # 3. ВЫБОР ТИПА СТАТУСА
    if action_prefix == "set_status_type":
        st_t = parts[1]
        if st_t == "cancel":
            context.user_data.pop("waiting_status_type", None)
            await query.edit_message_text("// Добавление статуса отменено.")
            return
        context.user_data["waiting_status_type"] = st_t
        names_map = {"temporary": "временный статус", "permanent": "постоянный статус", "rumors": "слух", "tragedies": "трагедию"}
        await query.edit_message_text(f"// Напишите текст для записи в раздел <b>{names_map[st_t]}</b>:", parse_mode="HTML")
        return

    # 4. ИНТЕРАКТИВНЫЕ ИВЕНТЫ
    if action_prefix == "ev_mode":
        mode = parts[1]
        my_chars = get_characters(user_id_str)
        if mode == "cancel":
            for k in ["event_participants", "letter_step", "letter_query", "letter_char_idx", "letter_npc_char", "group_letter_step", "group_letter_query"]:
                context.user_data.pop(k, None)
            for m_id in context.user_data.pop("letter_cleanup_ids", []) + context.user_data.pop("gletter_cleanup_ids", []):
                try:
                    await context.bot.delete_message(chat_id=chat_id, message_id=m_id)
                except Exception:
                    pass
            try:
                await query.message.delete()
            except Exception:
                await query.edit_message_text("// Действие отменено.")
            return

        if mode == "single":
            if len(my_chars) == 1:
                context.user_data["event_participants"] = [my_chars[0]]
                await show_event_theme_buttons(query, my_chars[0], clicker_user_id)
            else:
                buttons = [[InlineKeyboardButton(c.get('name', 'Без имени'), callback_data=f"ev_single_char:{i}:{clicker_user_id}")] for i, c in enumerate(my_chars)]
                buttons.append([InlineKeyboardButton("❌ Отмена", callback_data=f"ev_mode:cancel:{clicker_user_id}")])
                await query.edit_message_text("// Кто из ваших персонажей отправится в приключение?", reply_markup=InlineKeyboardMarkup(buttons))
            return

        if mode == "multi":
            buttons = [
                [InlineKeyboardButton("🎲 Перст судьбы (Случайные компаньоны)", callback_data=f"ev_multi_mode:random:{clicker_user_id}")],
                [InlineKeyboardButton("❌ Отмена", callback_data=f"ev_mode:cancel:{clicker_user_id}")]
            ]
            await query.edit_message_text("// Как выберем спутников?", reply_markup=InlineKeyboardMarkup(buttons))
            return

    if action_prefix == "ev_single_char":
        idx = int(parts[1])
        my_chars = get_characters(user_id_str)
        if 0 <= idx < len(my_chars):
            context.user_data["event_participants"] = [my_chars[idx]]
            await show_event_theme_buttons(query, my_chars[idx], clicker_user_id)
        return

    if action_prefix == "ev_multi_mode":
        all_active_in_chat = get_all_active_characters(filter_chat_id=chat_id)
        companions = [item for item in all_active_in_chat if item[0] != user_id_str]
        my_chars = get_characters(user_id_str)
        my_active = ACTIVE_CHARACTER.get(user_id_str) or (my_chars[0] if my_chars else None)
        if not companions:
            context.user_data["event_participants"] = [my_active]
            await query.edit_message_text("// Других персонажей пока нет, кручу колесо одиночной судьбы!")
            await show_event_theme_buttons(query, my_active, clicker_user_id)
            return
        chosen_companions = random.sample(companions, min(len(companions), random.randint(1, 3)))
        participants = [my_active] + [item[1] for item in chosen_companions]
        context.user_data["event_participants"] = participants
        await show_event_theme_buttons(query, my_active, clicker_user_id, custom_title=f"Судьба определила спутников: {', '.join(c.get('name') for c in participants[1:])}!")
        return

    if action_prefix == "ev_theme":
        theme_key = parts[1]
        themes_map = {
            "rel": ("Отношения и репутация", "отношения"),
            "car": ("Власть, карьера и положение", "карьера"),
            "mon": ("Деньги, векселя и имущество", "деньги"),
            "sec": ("Тайны и прошлое", "тайны"),
            "soc": ("Светская жизнь, быт и досуг", "быт"),
            "rnd": ("Случайная тема", random.choice(["отношения", "карьера", "деньги", "тайны", "быт"]))
        }
        theme_str, sub_key = themes_map.get(theme_key, ("Случайная тема", "быт"))
        participants = context.user_data.pop("event_participants", None)
        if not participants:
            my_chars = get_characters(user_id_str)
            participants = [ACTIVE_CHARACTER.get(user_id_str) or my_chars[0]]
        char = participants[0]
        await query.edit_message_text(f"// Кручу колесо судьбы для <b>{char.get('name')}</b>... 📜", parse_mode="HTML")

        async with keep_typing(context.bot, chat_id):
            event_result, is_success, is_duel_conflict = await generate_roleplay_event(
                json.dumps(participants, ensure_ascii=False), theme_str, chat_id_for_lore=lore_chat_id
            )
        unlocked = []
        if is_success: unlocked += check_character_achievements(user_id_str, char, "luck_success", 1)
        if is_duel_conflict: unlocked += check_character_achievements(user_id_str, char, "duels_conflicts", 1)
        if 1 <= get_msk_now().hour < 5: unlocked += check_character_achievements(user_id_str, char, "night_events", 1)
        unlocked += check_character_achievements(user_id_str, char, "event_theme_dummy", 1, sub_category=sub_key)
        save_character_object(user_id_str, char)

        await context.bot.send_message(chat_id=chat_id, text=event_result, parse_mode="HTML")
        if unlocked:
            await context.bot.send_message(chat_id=chat_id, text=f"// ✨ Персонаж получает тайные достижения: <b>{', '.join(list(set(unlocked)))}</b>!", parse_mode="HTML")
        return

    # 5. СОВЕТ
    if action_prefix == "adv_topic":
        topic_map = {
            "duel": "как отыграть дуэль на шпагах и пистолетах?",
            "cards": "как отыграть карточную игру (Штосс, Вист, Бостон)?",
            "balls": "как отыграть поведение на балу и язык веера?",
            "intrigue": "как отыграть тайные интриги и заговор?",
            "npc": "как отыграть слуг, кучеров и извозчиков (НПС)?",
            "debts": "как отыграть векселя, залоги и долговые расписки?"
        }
        user_query = topic_map.get(parts[1], "общий совет по светскому этикету")
        chars = get_characters(user_id_str)
        active_char = ACTIVE_CHARACTER.get(user_id_str) or (chars[0] if chars else None)
        await query.edit_message_text("// Открываю старинные светские трактаты и составляю наставление... 📜")
        async with keep_typing(context.bot, chat_id):
            advice_res = await generate_roleplay_advice(user_query, active_char, user_id_str, chat_id)
        await send_long_html(query.message, advice_res)
        return

    # 6. СОЗДАНИЕ / ЗАКРЫТИЕ БИЗНЕСА
    if action_prefix == "biz_owner":
        idx = int(parts[1])
        chars = get_characters(user_id_str)
        if 0 <= idx < len(chars):
            chosen_char = chars[idx]
            context.user_data["biz_owner"] = chosen_char
            context.user_data["biz_step"] = "info"
            await query.edit_message_text(
                f"// Владельцем заведения выбран(а): <b>{chosen_char.get('name')}</b>.\n\n"
                f"Укажите в ответном сообщении через запятую:\n"
                f"<b>1. Название заведения</b>\n<b>2. Тип заведения</b>\n<b>3. Статус</b>\n"
                f"<i>Пример: Трактир «Веселый Гусаръ», Трактир, Свежеоткрытое предприятие</i>",
                parse_mode="HTML"
            )
        return

    if action_prefix == "biz_close":
        idx = int(parts[1])
        user_businesses = [b for b in CITY_BUSINESSES if b.get("owner_user_id") == user_id_str]
        if not user_businesses:
            char_names = [c.get("name") for c in get_characters(user_id_str)]
            user_businesses = [b for b in CITY_BUSINESSES if b.get("owner_name") in char_names]
        if 0 <= idx < len(user_businesses):
            b_to_close = user_businesses[idx]
            CITY_BUSINESSES.remove(b_to_close)
            save_businesses()
            await query.edit_message_text(f"// Заведение <b>«{b_to_close.get('name')}»</b> закрыто и вычеркнуто из реестра.", parse_mode="HTML")
        return

    # 8. АНКЕТА ДЛЯ МОДЕРАТОРОВ
    if action_prefix == "adm_sheet":
        if len(parts) >= 5:
            target_uid, c_idx = f"{parts[1]}:{parts[2]}", int(parts[3])
            t_tg_id = int(parts[2]) if parts[2].lstrip("-").isdigit() else None
        else:
            target_uid, c_idx = parts[1], int(parts[2])
            t_tg_id = int(target_uid.split(":")[1]) if ":" in target_uid and target_uid.split(":")[1].isdigit() else None

        t_chars = get_characters(target_uid)
        if 0 <= c_idx < len(t_chars):
            c_obj = t_chars[c_idx]
            sheet_b = format_character_sheet(c_obj)
            kb = get_sheet_action_markup(target_uid, c_idx, c_obj, clicker_user_id, allow_delete=False)
            await query.edit_message_text(sheet_b[:4000], reply_markup=kb, parse_mode="HTML")
        else:
            await query.edit_message_text("// Анкета не найдена.")
        return

    # 9. ПИСЬМА (С ПОЛНЫМ УДАЛЕНИЕМ ЧЕРНОВИКОВ!)
    if action_prefix == "let_char":
        choice_idx = int(parts[1])
        chars = get_characters(user_id_str)
        letter_query = context.user_data.get("letter_query", "").strip()
        cleanup_ids = context.user_data.setdefault("letter_cleanup_ids", [])

        if choice_idx == len(chars):
            context.user_data["letter_step"] = "npc_details"
            await query.edit_message_text("// 🎭 От какого именно НПС пишем письмо?\nНапишите его имя, титул или краткое описание.")
            return

        if 0 <= choice_idx < len(chars):
            chosen_char = chars[choice_idx]
            if letter_query:
                context.user_data.pop("letter_query", None)
                mily = get_mily(chosen_char)
                await query.edit_message_text(f"// Перо скрипит по бумаге, {mily}, составляю послание... ✍️")
                async with keep_typing(context.bot, chat_id):
                    answer = await rewrite_letter_command_with_char(letter_query, chosen_char)
                unlocked = check_character_achievements(user_id_str, chosen_char, "letters_written", 1)
                save_character_object(user_id_str, chosen_char)

                for m_id in context.user_data.pop("letter_cleanup_ids", []):
                    try:
                        await context.bot.delete_message(chat_id=chat_id, message_id=m_id)
                    except Exception:
                        pass

                await context.bot.send_message(chat_id=chat_id, text=answer, parse_mode="HTML")
                if unlocked:
                    await context.bot.send_message(chat_id=chat_id, text=f"// ✨ Персонаж получает достижение: <b>{', '.join(unlocked)}</b>!", parse_mode="HTML")
            else:
                context.user_data["letter_step"] = "content"
                context.user_data["letter_char_idx"] = choice_idx
                dear = get_dear(chosen_char)
                msg = (
                    f"// ✍️ Прекрасно, {dear}. Пишем письмо от лица <b>{html.escape(chosen_char.get('name', 'Персонажа'))}</b>.\n\n"
                    f"Отправьте содержание письма по шаблону одним сообщением:\n"
                    f"<b>1. Кому:</b> [Титул, имя получателя и @username]\n"
                    f"<b>2. Суть письма:</b> [О чём пишем]\n"
                    f"<b>3. Тон и детали:</b> [Вежливый, тёплый, строгий]\n<i>(Или «отмена»)</i>"
                )
                await query.edit_message_text(msg, parse_mode="HTML")
        return

    # 10. ГРУППОВЫЕ ПИСЬМА
    if action_prefix == "glet_char":
        choice_idx = int(parts[1])
        chars = get_characters(user_id_str)
        existing_query = context.user_data.get("group_letter_query", "").strip()

        if choice_idx == len(chars):
            context.user_data["group_letter_step"] = "npc_details"
            await query.edit_message_text("// 🎭 От какого именно НПС пишем групповые письма?\nНапишите его имя, титул или описание.")
            return

        if 0 <= choice_idx < len(chars):
            chosen_char = chars[choice_idx]
            if existing_query:
                context.user_data.pop("group_letter_query", None)
                mily = get_mily(chosen_char)
                await query.edit_message_text(f"// Составляю групповые послания, {mily}... ✍️")
                async with keep_typing(context.bot, chat_id):
                    answer = await generate_group_letters_command_with_char(existing_query, chosen_char)
                for m_id in context.user_data.pop("gletter_cleanup_ids", []):
                    try:
                        await context.bot.delete_message(chat_id=chat_id, message_id=m_id)
                    except Exception:
                        pass
                await send_raw_long_message(query.message, answer)
            else:
                context.user_data["group_letter_step"] = "content"
                context.user_data["group_letter_char_idx"] = choice_idx
                dear = get_dear(chosen_char)
                await query.edit_message_text(
                    f"// Прекрасно, {dear}. Опишите детали группового письма одним сообщением:\n"
                    "1. Тема.\n2. Адресаты (@username).\n3. Особенности.\n4. Одинаковое или разное."
                )
        return


async def show_event_theme_buttons(query, char, owner_id, custom_title=None):
    dear = get_dear(char)
    title_text = custom_title or f"// Какую сферу жизни затронем, {dear}?"
    buttons = [
        [InlineKeyboardButton("💌 Отношения и репутация", callback_data=f"ev_theme:rel:{owner_id}"),
         InlineKeyboardButton("🏛️ Карьера и власть", callback_data=f"ev_theme:car:{owner_id}")],
        [InlineKeyboardButton("💰 Деньги и векселя", callback_data=f"ev_theme:mon:{owner_id}"),
         InlineKeyboardButton("🕵️ Тайны и прошлое", callback_data=f"ev_theme:sec:{owner_id}")],
        [InlineKeyboardButton("🎭 Светский быт и балы", callback_data=f"ev_theme:soc:{owner_id}"),
         InlineKeyboardButton("🎲 Перст судьбы (Рандом)", callback_data=f"ev_theme:rnd:{owner_id}")],
        [InlineKeyboardButton("❌ Отмена", callback_data=f"ev_mode:cancel:{owner_id}")]
    ]
    await query.edit_message_text(title_text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")
    # ==========================
# ОСНОВНОЙ ОБРАБОТЧИК СООБЩЕНИЙ
# ==========================

async def messages(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.text:
        return

    text = update.message.text
    user_id = f"{update.effective_chat.id}:{update.effective_user.id}"
    sender_user_id = update.effective_user.id
    username = update.effective_user.username
    first_name = update.effective_user.first_name or "Гость"
    lower = text.lower().strip()
    chat_id = update.effective_chat.id
    is_private = update.effective_chat.type == "private"
    replied_msg = update.message.reply_to_message
    is_reply_to_bot = bool(replied_msg and replied_msg.from_user and replied_msg.from_user.id == context.bot.id)
    is_reply_to_other = bool(replied_msg and replied_msg.from_user and replied_msg.from_user.id != context.bot.id)

    if text.startswith("/"):
        for st_k in [
            "waiting_studio_photo", "waiting_studio_style", "waiting_studio_text",
            "waiting_studio_edit", "waiting_studio_photo_prompt", "waiting_studio_photo_prompt_text",
            "pending_photo_prompt_img", "waiting_extra_name", "waiting_extra_text",
            "waiting_biz_photo", "waiting_biz_edit",
            "waiting_npc_edit", "waiting_fam_custom_role",
            "waiting_fam_npc_desc", "waiting_fam_player",
            "waiting_extra_rename_idx", "waiting_extra_edit_idx",
            "waiting_lore_wsearch", "waiting_lore_csearch", "waiting_lore_wadd",
            "waiting_lore_wedit", "waiting_lore_cedit", "waiting_lore_transfer",
            "waiting_biz_photo", "waiting_biz_edit",
        ]:
            context.user_data.pop(st_k, None)
        parts_cmd = text.split(None, 1)
        clean_cmd = re.sub(r'@[a-zA-Z0-9_]+$', '', parts_cmd[0])
        if clean_cmd != parts_cmd[0]:
            text = clean_cmd + (" " + parts_cmd[1] if len(parts_cmd) > 1 else "")
            lower = text.lower().strip()

    if username:
        USERNAME_CACHE["@" + username.lower()] = user_id
    update_user_meta(sender_user_id, username, first_name)

    if chat_id < 0:
        touch_pending_duel_activity(chat_id, sender_user_id)

    if lower.startswith("/start"):
        return

    gazette_chat = load_gazette_data().get("gazette_chat_id")
    lore_chat_id = resolve_lore_chat_id(chat_id, gazette_chat)

    valid_commands = [
        "/лико", "/приказ", "/зов", "/созыв", "/собрание", "/все", "/all",
        "/дать_достижение", "/достижение", "/реестр", "/reestr", "/заведение",
        "/закрыть_бизнес", "/close_business", "/создать_бизнес", "/create_business",
        "/дуэль", "/duel", "/дуэль_победа", "/дуэль_поражение", "/дуэль_отмена",
        "/статистика", "/stats", "/письмо", "/letter", "/групповое_письмо", "/гписьмо", "/gletter",
        "/clear", "/правила", "/rules", "/пункт", "/пункт_отношений",
        "/добавить_статус", "/удалить_статус", "/изменить_анкету", "/edit_anketa",
        "/анкета", "/anketa", "/новая_анкета", "/new_anketa",
        "/выбрать_персонажа", "/удалить_персонажа", "/отношения_кати", "/отношение_кати", "/relations",
        "/сбросить_отношения", "/сброс_отношений", "/reset_relations",
        "/событие", "/event", "/чат_газеты", "/редакция", "/gazette_ad",
        "/одобрить", "/отклонить", "/изменить", "/выпуск_газеты",
        "/архив_газет", "/gazette_archive", "/удалить_газету", "/удалить_выпуск",
        "/отношение", "/указание", "/сбросить_отношение", "/сбросить_указание", "/список_отношений", "/директивы",
        "/совет", "/advice", "/добавить_анкету", "/удалить_анкету",
        "/добавить_админа", "/удалить_админа", "/админы",
        "/репорт", "/report", "/дуэль_исход", "/дуэль_сброс",
        "/поиск", "/search", "/арт", "/art", "/нарисуй", "/draw", "/студия", "/studio",
        "/мои_персонажи", "/персонажи", "/my_chars", "/помощь", "/help", "/сброс_теста",
        "/лор", "/lore", "/лор_персонажа", "/сцена", "/что_происходит",
        "/праздник_вкл", "/праздник_выкл", "/мини_событие",
        "/сказать", "/объявить", "/нпс", "/npc", "/нпс_реестр", "/реестр_нпс",
        "/семья", "/узы","/слухи", "/rumors", "/откат_сцены", "/rollback_scene",
        "/лико", "/приказ", "/зов", "/созыв", "/собрание", "/все", "/all"
    ]

    # ==========================
    # ВЕЩАНИЕ ОВНЕРА В ГРУППУ ИЗ ЛС (/сказать, /объявить)
    # ==========================
    if lower.startswith("/сказать") or lower.startswith("/объявить"):
        if not is_owner(sender_user_id):
            await update.message.reply_text("// Эта царская привилегия доступна только создателям, милая.")
            return

        is_pin = lower.startswith("/объявить")
        cmd_pfx = "/объявить" if is_pin else "/сказать"
        broadcast_text = text[len(cmd_pfx):].strip()

        if not broadcast_text and not update.message.reply_to_message:
            await update.message.reply_text("// Укажите текст после команды! Пример: <code>/сказать Господа, бал начинается!</code>", parse_mode="HTML")
            return

        g_data = load_gazette_data()
        target_group = g_data.get("gazette_chat_id")
        if not target_group:
            await update.message.reply_text("// Чат ролевой группы не привязан! Введите /чат_газеты в группе.")
            return

        try:
            sent_msg = await context.bot.send_message(chat_id=int(target_group), text=broadcast_text, parse_mode="HTML")
            if is_pin:
                try:
                    await context.bot.pin_chat_message(chat_id=int(target_group), message_id=sent_msg.message_id)
                except Exception:
                    pass
            await update.message.reply_text("👑 // Ваше высочайшее слово передано в столицу!")
        except Exception as e:
            await update.message.reply_text(f"// Ошибка отправки: {e}")
        return

    # ==========================
    # ВЫЗОВ НПС (/нпс) И РЕПЛАИ НА СООБЩЕНИЯ НПС
    # ==========================
    is_npc_cmd = lower.startswith("/нпс") or lower.startswith("/npc")
    is_reply_to_npc = (
        is_reply_to_bot
        and replied_msg
        and replied_msg.message_id in ACTIVE_SCENE_NPCS
        and not text.startswith("/")
        and not is_rollback_trigger(lower)
    )

    if is_npc_cmd or is_reply_to_npc:
        target_query = ""
        user_post = text

        if is_npc_cmd:
            raw_arg = text.split(" ", 1)[1].strip() if " " in text else ""
            if not raw_arg:
                await update.message.reply_text("// Укажите, кого зовёте или свой пост! Пример: <code>/нпс Отец: Батюшка, я вернулся.</code>", parse_mode="HTML")
                return
            if ":" in raw_arg:
                target_query, user_post = raw_arg.split(":", 1)
                target_query = target_query.strip()
                user_post = user_post.strip()
            else:
                target_query = raw_arg
        else:
            prev_info = ACTIVE_SCENE_NPCS.get(replied_msg.message_id, {})
            target_query = prev_info.get("name", "НПС")

        # Находим активного персонажа игрока даже если анкета создана в ЛС
        active_c = get_real_active_character(user_id, sender_user_id)
        if user_post:
            det_c, det_ok = detect_rp_character_for_user(user_id, user_post)
            if det_ok and det_c:
                active_c = det_c
        p_name = active_c.get("name", first_name) if active_c else first_name

        other_char = None
        other_tg_id = None
        if is_reply_to_other and replied_msg:
            other_tg_id = replied_msg.from_user.id
            r_uid = f"{chat_id}:{other_tg_id}"
            other_char = get_real_active_character(r_uid, other_tg_id)

        recent_rp = get_memory(f"rp:{chat_id}")[-8:] if chat_id < 0 else []

        async with get_chat_lock(chat_id):
            async with keep_typing(context.bot, chat_id):
                npc_post, translations, npcs_list, katya_ooc, err = await generate_npc_scene_response(
                    lore_chat_id, target_query, user_post, active_c, p_name,
                    target_other_char=other_char, target_other_tg_id=other_tg_id,
                    photo_image=None, scene_history=recent_rp, initiator_tg_id=sender_user_id
                )

        if err or not npc_post:
            await update.message.reply_text(f"// {err or 'НПС не смог ответить.'}", parse_mode="HTML")
            return

        full_reply = format_npc_post_full_message(npc_post, translations, npcs_list, katya_ooc)

        # Безопасная отправка с защитой от битого HTML и превышения лимита
        sent_npc = None
        try:
            if len(full_reply) > 4000:
                await send_long_html(update.message, full_reply)
            else:
                sent_npc = await update.message.reply_text(full_reply, parse_mode="HTML")
        except TelegramError:
            clean_plain = re.sub(r'</?(?:b|i|u|s|blockquote|code|pre|a)[^>]*>', '', full_reply)
            sent_npc = await update.message.reply_text(clean_plain[:4000])

        if sent_npc and npcs_list:
            ACTIVE_SCENE_NPCS[sent_npc.message_id] = npcs_list[0]

        if chat_id < 0 and npc_post:
            sp_name = npcs_list[0].get("name", "НПС") if npcs_list else "НПС"
            msg_identifier = sent_npc.message_id if sent_npc else update.message.message_id
            append_group_rp_message(chat_id, sp_name, npc_post, msg_id=msg_identifier)
        return

# ==========================
    # РЕЕСТР НПС, СЕМЬЯ И ИХ СОСТОЯНИЯ ВВОДА
    # ==========================
    if lower in ["/нпс_реестр", "/реестр_нпс", "реестр нпс", "катя реестр нпс"]:
        text_out, markup = build_npc_registry_view(lore_chat_id, sender_user_id, tab="active", page=0)
        await update.message.reply_text(text_out, reply_markup=markup, parse_mode="HTML")
        return

    if lower in ["/семья", "/узы", "моя семья"]:
        chars = get_characters(user_id)
        if not chars:
            await update.message.reply_text("// Сначала создайте анкету (/новая_анкета).")
            return
        c_idx = load_characters().get(user_id + "_active", 0)
        if not isinstance(c_idx, int) or not (0 <= c_idx < len(chars)):
            c_idx = 0
        txt, kb = build_family_bonds_view(user_id, c_idx, sender_user_id)
        await update.message.reply_text(txt, reply_markup=kb, parse_mode="HTML")
        return

    if await handle_npc_text_state(update, context, sender_user_id, lower, text):
        return
    if await handle_family_text_state(update, context, sender_user_id, username, chat_id, lore_chat_id, lower, text):
        return

    # ==========================
    # ЗАПИСЬ В РП / ФЛУД И АВТО-ДУЭЛИ (в группе)
    # ==========================
    msg_kind, rp_part, flood_part = classify_and_split_group_message(text, valid_commands)
    if chat_id < 0 and msg_kind == "flood" and is_recent_rp_continuation(chat_id, sender_user_id, text):
        msg_kind, rp_part, flood_part = "rp", text, ""

    if chat_id < 0 and msg_kind != "command":
        if msg_kind in ("rp", "mixed") and rp_part:
            rp_char, matched_expl = detect_rp_character_for_user(user_id, rp_part)
            if not rp_char or not matched_expl:
                record_unmatched_rp_post(user_id, rp_part, first_name)
            char_label = rp_char.get("name", first_name) if rp_char else first_name
            append_group_rp_message(chat_id, char_label, rp_part, msg_id=update.message.message_id, tg_user_id=sender_user_id)
            asyncio.create_task(asyncio.to_thread(save_memory, f"rp:{chat_id}"))
            if len(get_memory(f"rp:{chat_id}")) >= 45:
                asyncio.create_task(compress_rp_and_extract_lore(chat_id))
            if rp_char:
                asyncio.create_task(
                    maybe_detect_rp_duel(chat_id, user_id, sender_user_id, rp_char, rp_part, context.bot, ACTIVE_DUELS)
                )

        if msg_kind in ("flood", "mixed") and flood_part:
            act_chars = get_characters(user_id)
            act_c = ACTIVE_CHARACTER.get(user_id) or (act_chars[0] if act_chars else None)
            sp_label = act_c.get("name", first_name) if act_c else first_name
            append_group_flood_message(chat_id, sp_label, flood_part, msg_id=update.message.message_id)
            if len(get_memory(f"flood:{chat_id}")) >= 60:
                asyncio.create_task(compress_flood_memory(chat_id))

    my_uname_tag = "@" + username.lower() if username else ""
    for d_id, d_data in ACTIVE_DUELS.items():
        is_p1 = (d_data["p1_id"] == user_id)
        is_p2 = (my_uname_tag and d_data["p2_uname"] == my_uname_tag)
        if is_p1 or is_p2:
            if msg_kind in ("rp", "mixed") and len(rp_part or text) >= 15:
                char_tag = d_data["p1_name"] if is_p1 else "Противник"
                det_duel_char, det_duel_ok = detect_rp_character_for_user(user_id, rp_part or text)
                if det_duel_ok and det_duel_char:
                    char_tag = det_duel_char.get("name", char_tag)
                elif ACTIVE_CHARACTER.get(user_id):
                    char_tag = ACTIVE_CHARACTER[user_id].get("name", char_tag)
                d_data.setdefault("posts", []).append(f"{char_tag}: {rp_part or text}")

    # ==========================
    # КОМАНДА /помощь (/help)
    # ==========================
    if lower in ["/помощь", "/help", "катя помощь", "катя, помощь", "катя команды"]:
        h_txt, h_kb = build_help_view(sender_user_id, category="menu", is_admin_flag=is_admin(sender_user_id))
        await update.message.reply_text(h_txt, reply_markup=h_kb, parse_mode="HTML")
        return
# ==========================
    # ВЫБОР СВОЕГО СМАЙЛИКА ДЛЯ СОЗЫВА (/лико)
    # ==========================
    if lower.startswith("/лико") or lower.startswith("катя лико") or lower.startswith("катя, лико"):
        cmd_pfx = "/лико"
        for p in ["катя, лико", "катя лико", "/лико"]:
            if lower.startswith(p):
                cmd_pfx = p
                break

        arg = text[len(cmd_pfx):].strip()
        uid_k = str(sender_user_id)
        meta = USERS_META.setdefault(uid_k, {"username": username or "", "first_name": first_name})

        if not arg:
            cur_emoji = meta.get("assigned_emoji")
            if not cur_emoji:
                cur_emoji = get_random_liko_emoji()
                meta["assigned_emoji"] = cur_emoji
                USERS_META[uid_k] = meta
                save_users_meta()

            await update.message.reply_text(
                f"// Ваше текущее лико при созыве: {html.escape(cur_emoji)}\n\n"
                f"Чтобы выбрать собственный смайлик, отправьте его после команды:\n"
                f"<i>Пример:</i> <code>/лико 🦊</code> или <code>/лико 💎</code>",
                parse_mode="HTML"
            )
            return

        chosen_emoji = arg.split()[0][:8]
        meta["assigned_emoji"] = chosen_emoji
        USERS_META[uid_k] = meta
        save_users_meta()

        await update.message.reply_text(
            f"// Отныне ваше лико при созыве — {html.escape(chosen_emoji)}.",
            parse_mode="HTML"
        )
        return

    # ==========================
    # ВЫСОЧАЙШИЙ СОЗЫВ / ПРИКАЗ / ЗОВ (по 6 чел.)
    # ==========================
    summon_prefixes = ("/приказ", "/зов", "/созыв", "/собрание", "/все", "/all")
    if any(lower.startswith(pfx) for pfx in summon_prefixes):
        if chat_id >= 0:
            await update.message.reply_text("// Созыв можно объявлять только в ролевой группе, милая.")
            return

        if not is_admin(sender_user_id):
            await update.message.reply_text("// Право отдавать приказ и созывать высший свет принадлежит исключительно монархам и администрации!")
            return

        parts = text.split(" ", 1)
        used_cmd = parts[0].lower()
        reason_text = parts[1].strip() if len(parts) > 1 else "Срочный сбор дворянства при дворе!"
        title_word = "ПРИКАЗ" if "приказ" in used_cmd else "СОЗЫВ"

        working_msg = await update.message.reply_text("// 🔔 Глашатаи собирают списки...")

        candidate_ids = set()
        admin_ids_in_chat = set()
        all_db = load_characters()

        for uid_k in all_db.keys():
            if not uid_k.endswith("_active") and ":" in uid_k:
                tg_part = uid_k.split(":")[-1]
                if tg_part.isdigit() and int(tg_part) != context.bot.id:
                    candidate_ids.add(int(tg_part))

        for uid_str in USERS_META.keys():
            if uid_str.isdigit() and int(uid_str) != context.bot.id:
                candidate_ids.add(int(uid_str))

        try:
            admins_list = await context.bot.get_chat_administrators(chat_id)
            for adm in admins_list:
                if not adm.user.is_bot:
                    admin_ids_in_chat.add(adm.user.id)
                    update_user_meta(adm.user.id, adm.user.username, adm.user.first_name)
        except Exception:
            pass

        users_to_tag = set(admin_ids_in_chat)
        to_check = [uid for uid in candidate_ids if uid not in admin_ids_in_chat]

        sem = asyncio.Semaphore(10)

        async def _check_member(uid):
            async with sem:
                for _ in range(2):
                    try:
                        member = await context.bot.get_chat_member(chat_id, uid)
                        if member.user.is_bot:
                            return None
                        if member.status in ("creator", "administrator", "member"):
                            return uid
                        if member.status == "restricted" and getattr(member, "is_member", True):
                            return uid
                        return None
                    except TelegramError as err:
                        retry_after = getattr(err, "retry_after", None)
                        if retry_after:
                            await asyncio.sleep(float(retry_after) + 0.5)
                            continue
                        return None
                    except Exception:
                        return None
                return None

        if to_check:
            results = await asyncio.gather(*(_check_member(uid) for uid in to_check))
            for valid_uid in results:
                if valid_uid is not None:
                    users_to_tag.add(valid_uid)

        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=working_msg.message_id)
        except Exception:
            pass

        if not users_to_tag:
            await update.message.reply_text("// В столичных реестрах пока не найдено жителей для сбора.")
            return

        emoji_tags = []
        for t_id in sorted(users_to_tag):
            meta = USERS_META.get(str(t_id), {})
            user_emoji = meta.get("assigned_emoji")
            if not user_emoji:
                user_emoji = get_random_liko_emoji()
                meta["assigned_emoji"] = user_emoji
                USERS_META[str(t_id)] = meta

            emoji_tags.append(f'<a href="tg://user?id={t_id}">{html.escape(user_emoji)}</a>')

        save_users_meta()

        header = (
            f"👑 <b>ВЫСОЧАЙШИЙ {title_word} ЕГО ИМПЕРАТОРСКОГО ВЕЛИЧЕСТВА</b>\n"
            f"ㅤㅤ∴ ════ ∴ ✦ ∴ ════ ∴\n"
            f"<i>// Над Петербургом разносится колокольный звон, глашатаи разворачивают гербовые свитки!</i>\n\n"
            f"📜 <b>Повод:</b>\n"
            f"<blockquote expandable>{html.escape(reason_text)}</blockquote>\n\n"
            f"🏛️ <b>Дворянские грамоты вручены:</b>\n"
        )

        chunk_size = 6
        total_users = len(emoji_tags)
        for i in range(0, total_users, chunk_size):
            chunk = emoji_tags[i:i + chunk_size]
            tags_line = "  ".join(chunk)

            if i == 0:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=f"{header}{tags_line}",
                    parse_mode="HTML"
                )
            else:
                part_num = (i // chunk_size) + 1
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=f"🔔 <i>Царская депеша (часть {part_num}):</i>\n{tags_line}",
                    parse_mode="HTML"
                )
            await asyncio.sleep(0.4)
        return
    # ==========================
    # ПРАЗДНИЧНЫЕ МИНИ-СОБЫТИЯ
    # ==========================
    if lower in ["/праздник_вкл", "/праздник_выкл", "/мини_событие"]:
        if not is_admin(sender_user_id):
            await update.message.reply_text("// Эти команды доступны только администрации, милая.")
            return
        if lower == "/праздник_вкл":
            wl = load_world_lore(lore_chat_id)
            wl["holiday_enabled"] = True
            save_world_lore(lore_chat_id, wl)
            await update.message.reply_text("// 🎄 Праздничные зимние мини-события **включены** (выходят раз в 2 дня с 9:00 до 12:00 МСК).", parse_mode="Markdown")
        elif lower == "/праздник_выкл":
            wl = load_world_lore(lore_chat_id)
            wl["holiday_enabled"] = False
            save_world_lore(lore_chat_id, wl)
            await update.message.reply_text("// ❄️ Праздничные мини-события **отключены**.", parse_mode="Markdown")
        else:
            t_chat = gazette_chat or chat_id
            ok, res = await generate_holiday_mini_event(context.bot, int(t_chat))
            if not ok:
                await update.message.reply_text(f"// {res}")
        return

    # ==========================
    # СОСТОЯНИЯ ЛОРА И ЗАВЕДЕНИЙ
    # ==========================
    if context.user_data.get("waiting_lore_wsearch"):
        t_cid = context.user_data.pop("waiting_lore_wsearch")
        if lower in ["отмена", "стоп", "нет"]:
            await update.message.reply_text("// Поиск по лору отменён.")
            return
        res_txt = search_world_lore_text(t_cid, text, include_secrets=(is_admin(sender_user_id) and is_private))
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("📜 К общему лору", callback_data=f"lore:world:chronicle:0:{sender_user_id}")]])
        await update.message.reply_text(res_txt, reply_markup=kb, parse_mode="HTML")
        return

    if context.user_data.get("waiting_lore_csearch"):
        t_cid = context.user_data.pop("waiting_lore_csearch")
        if lower in ["отмена", "стоп", "нет"]:
            await update.message.reply_text("// Поиск персонажа отменён.")
            return
        all_db = load_characters()
        prefix = f"{t_cid}:"
        q = lower.strip("«»\"'.,!? ")
        matches = []
        for uid_k, chars_l in all_db.items():
            if uid_k.endswith("_active") or not uid_k.startswith(prefix) or not chars_l:
                continue
            for ch_o in chars_l:
                if q in str(ch_o.get("name", "")).lower():
                    matches.append((uid_k, ch_o))
        if not matches:
            await update.message.reply_text("// Персонажа с таким именем в реестре не найдено.")
            return
        if len(matches) == 1:
            u_m, c_m = matches[0]
            txt_c, kb_c = await build_char_lore_card_view(t_cid, u_m, c_m, sender_user_id, is_admin(sender_user_id), "history", 0, CITY_BUSINESSES)
            await update.message.reply_text(txt_c, reply_markup=kb_c, parse_mode="HTML")
        else:
            btns = []
            for u_m, c_m in matches[:8]:
                lid_m = ensure_char_lore_id(u_m, c_m)
                btns.append([InlineKeyboardButton(f"{c_m.get('name')} ({c_m.get('title', '—')})"[:42], callback_data=f"lore:cview:{lid_m}:history:0:{sender_user_id}")])
            await update.message.reply_text("// Найдено несколько персонажей — кого именно открыть?", reply_markup=InlineKeyboardMarkup(btns))
        return

    if context.user_data.get("waiting_lore_wadd"):
        st = context.user_data.pop("waiting_lore_wadd")
        if lower in ["отмена", "стоп", "нет"]:
            await update.message.reply_text("// Добавление записи отменено.")
            return
        if chat_id < 0:
            try:
                await update.message.delete()
            except Exception:
                pass
        vis_w = "public"
        clean_w_text = text.strip()
        m_wvis = re.match(r'^(тайно|секретно|локально|публично)[:\s]+([\s\S]+)$', clean_w_text, re.IGNORECASE)
        if m_wvis:
            vis_w = m_wvis.group(1)
            clean_w_text = m_wvis.group(2).strip()
        add_world_lore_entry(st["chat_id"], st["section"], clean_w_text, visibility=vis_w)
        sent = await context.bot.send_message(chat_id=chat_id, text="// 📜 Запись успешно добавлена в общий лор!")
        schedule_auto_delete(context.bot, chat_id, sent.message_id, 20)
        return

    if context.user_data.get("waiting_lore_wedit"):
        st = context.user_data.pop("waiting_lore_wedit")
        if lower in ["отмена", "стоп", "нет"]:
            await update.message.reply_text("// Правка отменена.")
            return
        wl = load_world_lore(st["chat_id"])
        for e in wl.get(st["section"], []):
            if e.get("id") == st["id"]:
                e["text"] = text.strip()
                break
        save_world_lore(st["chat_id"], wl)
        sent = await update.message.reply_text("// ✏️ Запись в общем лоре обновлена!")
        schedule_auto_delete(context.bot, chat_id, sent.message_id, 20)
        return

    if context.user_data.get("waiting_lore_cedit"):
        st = context.user_data.pop("waiting_lore_cedit")
        if lower in ["отмена", "стоп", "нет"]:
            await update.message.reply_text("// Дополнение лора отменено.")
            return
        if chat_id < 0:
            try:
                await update.message.delete()
            except Exception:
                pass
        t_uid, _, ch_obj = find_char_by_lore_id(st["chat_id"], st["lid"])
        ok, reply_txt = await apply_add_to_lore(
            st["chat_id"], user_id, sender_user_id, is_admin(sender_user_id),
            t_uid, ch_obj, st["section"], text
        )
        sent = await context.bot.send_message(chat_id=chat_id, text=reply_txt, parse_mode="HTML")
        schedule_auto_delete(context.bot, chat_id, sent.message_id, 20)
        return

    if context.user_data.get("waiting_lore_transfer"):
        st = context.user_data.pop("waiting_lore_transfer")
        if lower in ["отмена", "стоп", "нет"]:
            await update.message.reply_text("// Перенос анкеты и лора отменён.")
            return
        t_tg_id, _, t_uname, t_fname = resolve_target_user_from_message(update, text, st["chat_id"])
        if not t_tg_id:
            await update.message.reply_text("// Не удалось определить нового владельца! Пришлите @username или ответьте (Reply) на сообщение нужного игрока.")
            return
        ok, res_name = transfer_character_and_lore(st["chat_id"], st["lid"], t_tg_id)
        if ok:
            label = f"@{t_uname}" if t_uname else f'<a href="tg://user?id={t_tg_id}">{html.escape(t_fname)}</a>'
            await update.message.reply_text(f"// 🔄 Персонаж <b>«{html.escape(res_name)}»</b> и весь его лор успешно перенесены на {label}!", parse_mode="HTML")
        else:
            await update.message.reply_text(f"// {res_name}")
        return

    if await handle_business_text_state(update, context, user_id, sender_user_id, is_admin(sender_user_id), lore_chat_id):
        return

    # ==========================
    # КОМАНДЫ ЛОРА И СЛУХОВ (/лор, /слухи)
    # ==========================
    if lower in ["/слухи", "/rumors", "катя слухи", "катя, слухи", "что известно свету", "катя что известно свету", "катя, что известно свету"]:
        txt_d = build_public_rumors_digest(lore_chat_id, businesses_list=CITY_BUSINESSES)
        kb_d = InlineKeyboardMarkup([[InlineKeyboardButton("📜 Открыть весь Лор", callback_data=f"lore:root:{sender_user_id}")]])
        await update.message.reply_text(txt_d, reply_markup=kb_d, parse_mode="HTML")
        return

    if lower in ["/лор", "/lore"]:
        await update.message.reply_text(
            "// <b>📜 Императорские Архивы и Лор Ролевой</b>\nВыберите, что желаете открыть:",
            reply_markup=get_lore_root_markup(sender_user_id),
            parse_mode="HTML"
        )
        return

    lore_char_query = None
    for pfx in ["/лор_персонажа", "/лор", "/lore", "катя лор", "катя, лор"]:
        if lower.startswith(pfx + " "):
            lore_char_query = text[len(pfx):].strip()
            break

    is_bare_lore = False
    if lore_char_query is None and lower.startswith("лор ") and len(text.split()) <= 5:
        lore_char_query = text[4:].strip()
        is_bare_lore = True

    if lore_char_query:
        all_db = load_characters()
        prefix = f"{lore_chat_id}:"
        q = lore_char_query.lower().strip("«»\"'.,!? ")
        exact_m, part_m = [], []
        for uid_k, chars_l in all_db.items():
            if uid_k.endswith("_active") or not uid_k.startswith(prefix) or not chars_l:
                continue
            for ch_o in chars_l:
                clow = str(ch_o.get("name", "")).lower()
                if clow == q:
                    exact_m.append((uid_k, ch_o))
                elif q and (q in clow or any(q == p.strip(".,!?") for p in clow.split())):
                    part_m.append((uid_k, ch_o))
        found_m = exact_m or part_m
        if found_m:
            if len(found_m) == 1:
                u_m, c_m = found_m[0]
                async with keep_typing(context.bot, chat_id):
                    txt_c, kb_c = await build_char_lore_card_view(lore_chat_id, u_m, c_m, sender_user_id, is_admin(sender_user_id), "history", 0, CITY_BUSINESSES)
                await update.message.reply_text(txt_c, reply_markup=kb_c, parse_mode="HTML")
            else:
                btns = []
                for u_m, c_m in found_m[:8]:
                    lid_m = ensure_char_lore_id(u_m, c_m)
                    btns.append([InlineKeyboardButton(f"{c_m.get('name')} ({c_m.get('title', '—')})"[:42], callback_data=f"lore:cview:{lid_m}:history:0:{sender_user_id}")])
                await update.message.reply_text("// Кого именно из персонажей изволите открыть?", reply_markup=InlineKeyboardMarkup(btns))
            return
        elif not is_bare_lore:
            await update.message.reply_text(f"// Персонаж «{html.escape(lore_char_query)}» не найден в архивах лора.", parse_mode="HTML")
            return

    # Прямое админ-изменение общего лора
    m_adm_world = re.match(r'^катя,?\s+(?:измени|добавь|удали)\s+(?:в\s+общем\s+лоре|в\s+грандиозн\w*\s+событи\w*|в\s+хронике)[:\s]+([\s\S]+)$', text, re.IGNORECASE)
    if m_adm_world:
        if not is_admin(sender_user_id):
            await update.message.reply_text("// Править общий лор могут только администраторы.")
            return
        if chat_id < 0:
            try:
                await update.message.delete()
            except Exception:
                pass
        async with keep_typing(context.bot, chat_id):
            _, msg_res = await apply_admin_world_lore_edit(lore_chat_id, text)
        sent = await context.bot.send_message(chat_id=chat_id, text=msg_res, parse_mode="HTML")
        schedule_auto_delete(context.bot, chat_id, sent.message_id, 20)
        return

    # Прямое админ-изменение лора персонажа
    m_adm_char = re.match(r'^катя,?\s+измени\s+в\s+лоре\s+персонажа\s+([^:]+?)\s*:\s*([\s\S]+)$', text, re.IGNORECASE)
    if m_adm_char:
        if not is_admin(sender_user_id):
            await update.message.reply_text("// Править чужой лор через эту команду могут только администраторы.")
            return
        cname_hint = m_adm_char.group(1).strip()
        instr = m_adm_char.group(2).strip()
        all_db = load_characters()
        prefix = f"{lore_chat_id}:"
        t_uid, t_ch = None, None
        for uid_k, chars_l in all_db.items():
            if uid_k.endswith("_active") or not uid_k.startswith(prefix) or not chars_l:
                continue
            for ch_o in chars_l:
                if cname_hint.lower() in str(ch_o.get("name", "")).lower():
                    t_uid, t_ch = uid_k, ch_o
                    break
            if t_ch:
                break
        if not t_ch:
            await update.message.reply_text(f"// Персонаж «{html.escape(cname_hint)}» не найден.", parse_mode="HTML")
            return
        if chat_id < 0:
            try:
                await update.message.delete()
            except Exception:
                pass
        async with keep_typing(context.bot, chat_id):
            _, msg_res = await apply_admin_char_lore_edit(lore_chat_id, t_uid, t_ch, instr)
        sent = await context.bot.send_message(chat_id=chat_id, text=msg_res, parse_mode="HTML")
        schedule_auto_delete(context.bot, chat_id, sent.message_id, 20)
        return

    # Добавление в лор
    m_add_lore = re.match(r'^катя,?\s+добавь\s+в\s+лор(?:\s+(детства|болезн\w*|дуэл\w*|репутац\w*|отношени\w*|персонажа|истори\w*|слух\w*))?[:\s]+([\s\S]+)$', text, re.IGNORECASE)
    if m_add_lore:
        sec_hint = m_add_lore.group(1) or "история"
        fact_body = m_add_lore.group(2).strip()
        target_uid = f"{lore_chat_id}:{sender_user_id}"
        chars_u = get_characters(target_uid)
        target_char = ACTIVE_CHARACTER.get(target_uid) or ACTIVE_CHARACTER.get(user_id) or (chars_u[0] if chars_u else None)

        if sec_hint.lower().startswith("слух"):
            target_char = None
        elif is_admin(sender_user_id) and ":" in fact_body:
            maybe_name, rest_fact = fact_body.split(":", 1)
            if maybe_name.strip().lower() not in ("тайно", "секретно", "локально", "публично"):
                all_db = load_characters()
                for uid_k, chars_l in all_db.items():
                    if uid_k.endswith("_active") or not uid_k.startswith(f"{lore_chat_id}:") or not chars_l:
                        continue
                    for ch_o in chars_l:
                        if maybe_name.strip().lower() in str(ch_o.get("name", "")).lower() and len(maybe_name.strip()) >= 3:
                            target_uid, target_char = uid_k, ch_o
                            fact_body = rest_fact.strip()
                            break

        if chat_id < 0:
            try:
                await update.message.delete()
            except Exception:
                pass

        async with keep_typing(context.bot, chat_id):
            _, msg_res = await apply_add_to_lore(
                lore_chat_id, user_id, sender_user_id, is_admin(sender_user_id),
                target_uid, target_char, sec_hint, fact_body
            )
        sent = await context.bot.send_message(chat_id=chat_id, text=msg_res, parse_mode="HTML")
        schedule_auto_delete(context.bot, chat_id, sent.message_id, 20)
        return

    # ==========================
    # МАССОВЫЙ ОТКАТ СЦЕНЫ И ОТКАТ 1 ПОСТА
    # ==========================
    if is_scene_rollback_trigger(lower):
        m_cnt = re.search(r'(\d+)', lower)
        cnt_arg = int(m_cnt.group(1)) if m_cnt else None
        if not replied_msg and not cnt_arg:
            await update.message.reply_text(
                "// Ответьте (Reply) на <b>первый пост</b> сцены, которую нужно откатить, "
                "или укажите количество: <code>/откат_сцены 5</code>.",
                parse_mode="HTML"
            )
            return

        start_mid = replied_msg.message_id if (replied_msg and not cnt_arg) else None
        res_collect = collect_scene_rollback_targets(chat_id, start_msg_id=start_mid, count=cnt_arg)
        if not res_collect or not res_collect[0]:
            await update.message.reply_text("// Не нашла этих постов в недавней ролевой памяти.")
            return

        indices, req_tg_ids, char_names, msg_ids = res_collect
        if not is_admin(sender_user_id) and len(req_tg_ids) == 0:
            req_tg_ids = {sender_user_id}

        rb_id = f"rbs_{int(time.time()*1000)}_{random.randint(10, 99)}"
        PENDING_ROLLBACKS[rb_id] = {
            "mode": "scene",
            "chat_id": chat_id,
            "requester_tg_id": sender_user_id,
            "indices": indices,
            "msg_ids": msg_ids,
            "required_tg_ids": req_tg_ids,
            "confirmed_tg_ids": {sender_user_id},
        }
        who_str = ", ".join(html.escape(n) for n in char_names) or "участники"
        need_other = (not is_admin(sender_user_id)) and len(req_tg_ids - {sender_user_id}) > 0
        btn_lbl = f"✅ Подтвердить (1/{len(req_tg_ids)})" if need_other else f"✅ Да, откатить ({len(indices)} пост.)"
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton(btn_lbl, callback_data=f"rb:yes:{rb_id}"),
            InlineKeyboardButton("❌ Отмена", callback_data=f"rb:no:{rb_id}"),
        ]])
        extra_note = "\n<i>Поскольку в сцене несколько игроков — нужно согласие всех участников или администратора.</i>" if need_other else ""
        await update.message.reply_text(
            f"// ⚠️ Откатить сцену (<b>{len(indices)} пост.</b>, участники: {who_str})?{extra_note}",
            reply_markup=kb,
            parse_mode="HTML"
        )
        return

    if is_rollback_trigger(lower):
        if not replied_msg:
            await update.message.reply_text("// Ответьте (Reply) этой фразой на конкретный ролевой пост, который хотите откатить, милая.")
            return
        if not is_admin(sender_user_id) and replied_msg.from_user.id != sender_user_id:
            await update.message.reply_text("// Полноте! Вы не можете отменять чужие ролевые поступки — только свой собственный пост (или это делает администрация).")
            return
        r_text = replied_msg.text or replied_msg.caption or ""
        r_kind, _, _ = classify_and_split_group_message(r_text, valid_commands)
        if r_kind == "flood" or r_kind == "command":
            await update.message.reply_text("// Милая, это обычный флуд, а не ролевое событие! Откат работает только на ролевые посты.")
            return

        rb_id = f"rb_{int(time.time()*1000)}_{random.randint(10, 99)}"
        PENDING_ROLLBACKS[rb_id] = {
            "mode": "single",
            "chat_id": chat_id,
            "requester_tg_id": sender_user_id,
            "target_msg_id": replied_msg.message_id,
            "target_text": r_text[:120],
        }
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Да, откатить действие", callback_data=f"rb:yes:{rb_id}"),
            InlineKeyboardButton("❌ Нет, оставить", callback_data=f"rb:no:{rb_id}"),
        ]])
        await update.message.reply_text("// ⚠️ Точно ли вы хотите откатить и вычеркнуть из памяти этот ролевой поступок?", reply_markup=kb)
        return

    # ==========================
    # КОМАНДА «ЧТО ПРОИСХОДИТ?» (/сцена)
    # ==========================
    if is_scene_query(lower):
        chars = get_characters(user_id)
        active_char = ACTIVE_CHARACTER.get(user_id) or (chars[0] if chars else None)
        async with keep_typing(context.bot, chat_id):
            summary_msg = await generate_scene_summary(lore_chat_id, active_char, ACTIVE_DUELS)
        await update.message.reply_text(summary_msg, parse_mode="HTML")
        return

    # ==========================
    # КОМАНДА /студия (/studio)
    # ==========================
    if lower in ["/студия", "/studio", "катя студия", "катя, студия"]:
        if not has_passed_art_quiz(sender_user_id):
            await send_art_quiz_gate(update.message, context, sender_user_id, is_private)
            return
        target_uid, char_idx, char = find_active_char_location(user_id, sender_user_id)
        if not char:
            await update.message.reply_text("// У вас пока нет сохранённых персонажей. Создайте анкету командой /новая_анкета.")
            return
        ensure_studio_defaults(char)
        await update.message.reply_text(format_studio_card(char), reply_markup=get_studio_markup(sender_user_id, char, len(get_characters(target_uid)) > 1), parse_mode="HTML", disable_web_page_preview=True)
        return

    if context.user_data.get("waiting_studio_photo_prompt_text"):
        context.user_data.pop("waiting_studio_photo_prompt_text", None)
        raw_bytes = context.user_data.pop("pending_photo_prompt_img", None)
        target_uid = context.user_data.get("studio_target_uid", user_id)
        char_idx = context.user_data.get("studio_char_idx", 0)
        if lower in ["отмена", "стоп", "нет"] or not raw_bytes:
            await update.message.reply_text("// Создание промпта по фото отменено.")
            return
        pil_img = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
        working_msg = await update.message.reply_text("// Изучаю фото и составляю подробный промпт для NovelAI V4.5... 🔍✍️")
        async with keep_typing(context.bot, chat_id):
            title, nai_prompt, err = await generate_novelai_prompt_from_photo(pil_img, text)
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=working_msg.message_id)
        except Exception:
            pass
        if err or not nai_prompt:
            await update.message.reply_text(f"// {err or 'Не удалось составить промпт.'}")
            return
        context.user_data["pending_photo_prompt_draft"] = {"target_uid": target_uid, "char_idx": char_idx, "title": title, "prompt": nai_prompt}
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Принять и включить", callback_data=f"studio:pp_accept:{sender_user_id}"), InlineKeyboardButton("❌ Отменить", callback_data=f"studio:pp_cancel:{sender_user_id}")]])
        await update.message.reply_text(f"// ✨ Промпт готов:\n🏷️ <b>{html.escape(title)}</b>\n<blockquote expandable><code>{html.escape(nai_prompt)}</code></blockquote>", reply_markup=kb, parse_mode="HTML")
        return

    if context.user_data.get("waiting_extra_name"):
        context.user_data.pop("waiting_extra_name", None)
        if lower in ["отмена", "стоп", "нет"]:
            await update.message.reply_text("// Отменено.")
            return
        context.user_data["new_extra_name"] = text.strip()[:60]
        context.user_data["waiting_extra_text"] = True
        await update.message.reply_text("// Теперь отправьте текст промпта (на английском для NovelAI) или «отмена»:")
        return

    if context.user_data.get("waiting_extra_text"):
        context.user_data.pop("waiting_extra_text", None)
        e_name = context.user_data.pop("new_extra_name", "Новый промпт")
        target_uid = context.user_data.pop("studio_target_uid", user_id)
        char_idx = context.user_data.pop("studio_char_idx", 0)
        if lower in ["отмена", "стоп", "нет"]:
            await update.message.reply_text("// Отменено.")
            return
        chars = get_characters(target_uid)
        if 0 <= char_idx < len(chars):
            char = chars[char_idx]
            ensure_studio_defaults(char)
            char["art_extra_prompts"].append({"id": f"ep_{int(time.time())}", "name": e_name, "prompt": text.strip(), "enabled": True})
            save_character_at_location(target_uid, char_idx, char)
            await update.message.reply_text(f"// ✅ Промпт <b>«{html.escape(e_name)}»</b> сохранён!", reply_markup=get_extras_list_markup(sender_user_id, char), parse_mode="HTML")
        return

    if context.user_data.get("waiting_extra_rename_idx") is not None:
        e_idx = context.user_data.pop("waiting_extra_rename_idx")
        target_uid = context.user_data.pop("studio_target_uid", user_id)
        char_idx = context.user_data.pop("studio_char_idx", 0)
        if lower not in ["отмена", "стоп", "нет"]:
            chars = get_characters(target_uid)
            if 0 <= char_idx < len(chars):
                char = chars[char_idx]
                ensure_studio_defaults(char)
                if 0 <= e_idx < len(char["art_extra_prompts"]):
                    char["art_extra_prompts"][e_idx]["name"] = text.strip()[:60]
                    save_character_at_location(target_uid, char_idx, char)
                    await update.message.reply_text("// 🏷️ Название обновлено!")
        else:
            await update.message.reply_text("// Отменено.")
        return

    if context.user_data.get("waiting_extra_edit_idx") is not None:
        e_idx = context.user_data.pop("waiting_extra_edit_idx")
        target_uid = context.user_data.pop("studio_target_uid", user_id)
        char_idx = context.user_data.pop("studio_char_idx", 0)
        if lower not in ["отмена", "стоп", "нет"]:
            chars = get_characters(target_uid)
            if 0 <= char_idx < len(chars):
                char = chars[char_idx]
                ensure_studio_defaults(char)
                if 0 <= e_idx < len(char["art_extra_prompts"]):
                    char["art_extra_prompts"][e_idx]["prompt"] = text.strip()
                    save_character_at_location(target_uid, char_idx, char)
                    await update.message.reply_text("// ✏️ Текст промпта обновлён!")
        else:
            await update.message.reply_text("// Отменено.")
        return

    if context.user_data.get("waiting_studio_style"):
        context.user_data.pop("waiting_studio_style", None)
        target_uid = context.user_data.pop("studio_target_uid", user_id)
        char_idx = context.user_data.pop("studio_char_idx", 0)
        if lower in ["отмена", "стоп", "нет"]:
            await update.message.reply_text("// Отменено.")
            return
        chars = get_characters(target_uid)
        if 0 <= char_idx < len(chars):
            char = chars[char_idx]
            if lower in ["сброс", "сбросить", "очистить"]:
                char.pop("art_style", None)
            else:
                char["art_style"] = text.strip()
            save_character_at_location(target_uid, char_idx, char)
            await update.message.reply_text(format_studio_card(char), reply_markup=get_studio_markup(sender_user_id, char, len(chars) > 1), parse_mode="HTML", disable_web_page_preview=True)
        return

    if context.user_data.get("waiting_studio_text"):
        context.user_data.pop("waiting_studio_text", None)
        target_uid = context.user_data.pop("studio_target_uid", user_id)
        char_idx = context.user_data.pop("studio_char_idx", 0)
        if lower in ["отмена", "стоп", "нет"]:
            await update.message.reply_text("// Отменено.")
            return
        chars = get_characters(target_uid)
        if 0 <= char_idx < len(chars):
            char = chars[char_idx]
            char["art_appearance"] = text.strip()
            char.pop("art_appearance_en", None)
            char.pop("art_appearance_en_src", None)
            save_character_at_location(target_uid, char_idx, char)
            await update.message.reply_text(format_studio_card(char), reply_markup=get_studio_markup(sender_user_id, char, len(chars) > 1), parse_mode="HTML", disable_web_page_preview=True)
        return

    if context.user_data.get("waiting_studio_edit"):
        context.user_data.pop("waiting_studio_edit", None)
        target_uid = context.user_data.pop("studio_target_uid", user_id)
        char_idx = context.user_data.pop("studio_char_idx", 0)
        if lower in ["отмена", "стоп", "нет"]:
            await update.message.reply_text("// Отменено.")
            return
        chars = get_characters(target_uid)
        if 0 <= char_idx < len(chars):
            char = chars[char_idx]
            cur_app = char.get("art_appearance") or char.get("appearance", "")
            working_msg = await update.message.reply_text("// Вношу правки во внешность... ✒️")
            async with keep_typing(context.bot, chat_id):
                updated, err = await edit_art_appearance_with_ai(cur_app, text)
            try:
                await context.bot.delete_message(chat_id=chat_id, message_id=working_msg.message_id)
            except Exception:
                pass
            if err or not updated:
                await update.message.reply_text("// Не удалось внести корректировки.")
                return
            char["art_appearance"] = updated
            char.pop("art_appearance_en", None)
            char.pop("art_appearance_en_src", None)
            save_character_at_location(target_uid, char_idx, char)
            await update.message.reply_text(format_studio_card(char), reply_markup=get_studio_markup(sender_user_id, char, len(chars) > 1), parse_mode="HTML", disable_web_page_preview=True)
        return

    if (context.user_data.get("waiting_studio_photo") or context.user_data.get("waiting_studio_photo_prompt")) and lower in ["отмена", "стоп", "нет"]:
        context.user_data.pop("waiting_studio_photo", None)
        context.user_data.pop("waiting_studio_photo_prompt", None)
        await update.message.reply_text("// Ожидание фото отменено.")
        return

    # ==========================
    # КОМАНДА /поиск (/search)
    # ==========================
    if lower.startswith("/поиск") or lower.startswith("/search") or lower.startswith("катя найди") or lower.startswith("катя, найди"):
        search_query = ""
        for pfx in ["/поиск", "/search", "катя, найди", "катя найди"]:
            if lower.startswith(pfx):
                search_query = text[len(pfx):].strip(" ,:")
                break
        chars = get_characters(user_id)
        active_char = ACTIVE_CHARACTER.get(user_id) or (chars[0] if chars else None)
        mily = get_mily(active_char)
        if not search_query:
            await update.message.reply_text(f"// Укажите запрос после команды, {mily}! Пример: <code>/поиск биография Пушкина</code>", parse_mode="HTML")
            return
        working_msg = await update.message.reply_text(f"// Минутку, {mily}, я сейчас сама всё поищу и проверю... 🌐")
        async with keep_typing(context.bot, chat_id):
            answer_text, sources, err = await ask_gemini_with_web_search(search_query, user_id=user_id)
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=working_msg.message_id)
        except Exception:
            pass
        if err:
            await update.message.reply_text(f"// {err}")
            return
        if not answer_text:
            await update.message.reply_text(f"// Простите, {mily}, ничего не нашла.")
            return
        sources_block = ""
        if sources:
            sources_block = "\n\n🔗 <b>Изученные источники:</b>\n" + "\n".join(f"{idx}. <a href=\"{html.escape(uri)}\">{html.escape(title[:65])}</a>" for idx, (title, uri) in enumerate(sources[:5], 1))
        await send_long_html(update.message, f"<b>🌐 Результаты поиска:</b>\n<blockquote expandable>{answer_text}{sources_block}</blockquote>")
        return

    # ==========================
    # КОМАНДА /арт / /нарисуй
    # ==========================
    art_prefixes = ["/арт", "/art", "/нарисуй", "/draw", "катя, нарисуй", "катя нарисуй", "катя, арт", "катя арт"]
    is_art_cmd = any(lower.startswith(pfx) for pfx in art_prefixes)
    is_context_art = (not is_art_cmd and is_reply_to_bot and any(w in lower for w in ["нарисуй", "изобрази", "воплоти", "набросай", "картин"]))

    if is_art_cmd or is_context_art:
        if not has_passed_art_quiz(sender_user_id):
            await send_art_quiz_gate(update.message, context, sender_user_id, is_private)
            return
        art_query = ""
        if is_art_cmd:
            for pfx in art_prefixes:
                if lower.startswith(pfx):
                    art_query = text[len(pfx):].strip(" ,:")
                    break
        else:
            art_query = text

        active_char = get_real_active_character(user_id, sender_user_id)
        dear = get_dear(active_char)
        working_msg = await update.message.reply_text(f"// *Берусь за кисти и мольберт...* Переношу замысел на холст для вас, {dear}! 🎨")

        context_phrases = ["это", "то что мы обсуждали", "то, что мы обсуждали", "этот дизайн", "этот наряд", "это платье", "наше обсуждение"]
        wants_context = is_context_art or (art_query.lower().strip(" .!?") in context_phrases) or (not art_query.strip() and is_reply_to_bot)

        if wants_context:
            replied_txt = (replied_msg.text or replied_msg.caption or "") if replied_msg else ""
            async with keep_typing(context.bot, chat_id):
                img_bytes, eng_prompt, err = await generate_katya_art_from_context(art_query or "нарисуй то, что мы обсуждали", user_id, replied_text=replied_txt, active_char=active_char)
            used_names = []
        else:
            if not art_query.strip():
                await update.message.reply_text("// Что именно вы желаете увидеть на холсте, милая? Пример: <code>/арт бал в Зимнем дворце</code>", parse_mode="HTML")
                try:
                    await context.bot.delete_message(chat_id=chat_id, message_id=working_msg.message_id)
                except Exception:
                    pass
                return
            async with keep_typing(context.bot, chat_id):
                img_bytes, eng_prompt, used_names, err = await generate_katya_art(art_query, active_char=active_char, chat_id=chat_id)

        if active_char:
            t_uid, t_cidx, _ = find_active_char_location(user_id, sender_user_id)
            if t_uid is not None:
                save_character_at_location(t_uid, t_cidx, active_char)
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=working_msg.message_id)
        except Exception:
            pass
        if err or not img_bytes:
            await update.message.reply_text(f"// {err or 'Увы, краски подвели меня.'}")
            return
        try:
            await update.message.delete()
        except Exception:
            pass

        char_tag = f"\n👤 <b>Персонаж(и):</b> {html.escape(', '.join(used_names))}" if used_names else ""
        prompt_preview = eng_prompt[:600] + ("..." if len(eng_prompt) > 600 else "")
        requester_link = f'<a href="tg://user?id={sender_user_id}">{html.escape(first_name)}</a>'
        caption_text = (
            f"// *Изящным жестом откладывает кисть* Вот ваш холст, {dear} ({requester_link})! 🎨\n"
            f"<blockquote expandable>🖌️ <b>Запрос:</b> <i>{html.escape(art_query[:150])}</i>{char_tag}\n"
            f"✨ <b>Промпт для нейросети:</b> <i>{html.escape(prompt_preview)}</i></blockquote>"
        )
        try:
            bio_main = io.BytesIO(img_bytes)
            bio_main.name = "katya_art.png"
            await context.bot.send_photo(chat_id=chat_id, photo=bio_main, caption=caption_text, parse_mode="HTML")
        except Exception as e:
            print("Ошибка отправки фото:", e)
            await context.bot.send_message(chat_id=chat_id, text="// Картина написана, но передать её в чат не удалось.")
        if not is_private:
            try:
                bio_dm = io.BytesIO(img_bytes)
                bio_dm.name = "katya_art.png"
                await context.bot.send_photo(chat_id=sender_user_id, photo=bio_dm, caption=caption_text, parse_mode="HTML")
            except Exception:
                pass
        return

    # ==========================
    # КОМАНДЫ АДМИНОВ, РЕПОРТ И СБРОС
    # ==========================
    if lower.startswith("/сброс_теста"):
        if not is_admin(sender_user_id):
            await update.message.reply_text("// Команда доступна только модераторам.")
            return
        arg = text[len("/сброс_теста"):].strip()
        t_tg_id, _, _, _ = resolve_target_user_from_message(update, arg, chat_id) if (replied_msg or arg) else (sender_user_id, None, None, None)
        if not t_tg_id:
            await update.message.reply_text("// Игрок не найден.")
            return
        q_db = load_art_quiz_data()
        for k in ("passed", "cooldowns", "in_progress"):
            q_db[k].pop(str(t_tg_id), None)
        save_art_quiz_data(q_db)
        await update.message.reply_text(f"// 🔄 Статус и таймер художественного экзамена для ID <code>{t_tg_id}</code> сброшены!", parse_mode="HTML")
        return

    if lower.startswith("/репорт") or lower.startswith("/report") or lower.startswith("катя репорт") or lower.startswith("катя, репорт"):
        report_text = ""
        for pfx in ["/репорт", "/report", "катя, репорт", "катя репорт"]:
            if lower.startswith(pfx):
                report_text = text[len(pfx):].strip(" ,")
                break
        if not report_text:
            await update.message.reply_text("// Укажите суть обращения после <code>/репорт</code>!", parse_mode="HTML")
            return
        sender_uname = f"@{username}" if username else "—"
        chat_title = update.effective_chat.title or "Личные сообщения"
        report_payload = (
            f"🚨 <b>НОВОЕ ДОНЕСЕНИЕ / РЕПОРТ РАЗРАБОТЧИКУ</b>\nㅤㅤ∴ ════ ∴ ✦ ∴ ════ ∴\n"
            f"👤 <b>Отправитель:</b> {html.escape(first_name)} ({html.escape(sender_uname)})\n"
            f"🆔 <b>ID:</b> <code>{sender_user_id}</code> | 📍 <b>Чат:</b> {html.escape(chat_title)} (<code>{chat_id}</code>)\n"
            f"│────────✤────────│\n📝 {html.escape(report_text)}"
        )
        try:
            await context.bot.send_message(chat_id=REPORT_DEVELOPER_ID, text=report_payload, parse_mode="HTML")
            await update.message.reply_text("// Ваше донесение доставлено лично в руки разработчику! 📜")
        except Exception as e:
            print("Ошибка репорта:", e)
            await update.message.reply_text("// Не удалось передать донесение.")
        return

    if lower.startswith("/сбросить_отношения") or lower.startswith("/сброс_отношений") or lower.startswith("/reset_relations"):
        if not is_admin(sender_user_id):
            await update.message.reply_text("// Доступно только модераторам, милая.")
            return
        arg = ""
        for pfx in ["/сбросить_отношения", "/сброс_отношений", "/reset_relations"]:
            if lower.startswith(pfx):
                arg = text[len(pfx):].strip()
                break
        target_tg_id, target_uid, t_uname, t_fname = resolve_target_user_from_message(update, arg, chat_id) if (replied_msg or arg) else (sender_user_id, user_id, username or "", first_name)
        if not target_tg_id or not target_uid:
            await update.message.reply_text("// Игрок не найден.")
            return
        t_chars = get_characters(target_uid)
        if not t_chars:
            await update.message.reply_text("// У игрока нет персонажей.")
            return
        t_idx = load_characters().get(target_uid + "_active", 0)
        if not isinstance(t_idx, int) or not (0 <= t_idx < len(t_chars)):
            t_idx = 0
        target_char = t_chars[t_idx]
        reset_katya_relationship(target_char, tg_user_id=target_tg_id)
        save_character_object(target_uid, target_char)
        await update.message.reply_text(f"// 👑 Отношение Екатерины II к персонажу <b>«{html.escape(str(target_char.get('name')))}»</b> сброшено!", parse_mode="HTML")
        return

    if lower.startswith("/добавить_админа"):
        if not is_owner(sender_user_id):
            await update.message.reply_text("// Назначать администраторов могут лишь Владельцы, милая.")
            return
        tg_id, _, t_uname, t_fname = resolve_target_user_from_message(update, text[len("/добавить_админа"):].strip(), chat_id)
        if not tg_id:
            await update.message.reply_text("// Ответьте на сообщение игрока или укажите @username / ID!")
            return
        if is_admin(tg_id):
            await update.message.reply_text("// Этот человек уже администратор.")
            return
        DYNAMIC_ADMIN_IDS.append(int(tg_id))
        save_admins()
        label = f"@{t_uname}" if t_uname else f'<a href="tg://user?id={tg_id}">{html.escape(t_fname)}</a>'
        await update.message.reply_text(f"// 👑 {label} пожалован(а) правами <b>администратора</b>!", parse_mode="HTML")
        return

    if lower.startswith("/удалить_админа"):
        if not is_owner(sender_user_id):
            await update.message.reply_text("// Лишать прав могут только Владельцы.")
            return
        tg_id, _, t_uname, t_fname = resolve_target_user_from_message(update, text[len("/удалить_админа"):].strip(), chat_id)
        if not tg_id:
            await update.message.reply_text("// Ответьте на сообщение админа или укажите @username / ID!")
            return
        if int(tg_id) in BASE_ADMIN_IDS:
            await update.message.reply_text("// Невозможно снять базового владельца.")
            return
        if int(tg_id) not in DYNAMIC_ADMIN_IDS:
            await update.message.reply_text("// Не найден в списке назначенных админов.")
            return
        DYNAMIC_ADMIN_IDS.remove(int(tg_id))
        save_admins()
        await update.message.reply_text("// 👑 Права администратора сняты.")
        return

    if lower == "/админы":
        if not is_admin(sender_user_id):
            await update.message.reply_text("// Доступно только модераторам.")
            return
        lines = []
        for idx, aid in enumerate(ADMIN_IDS, 1):
            meta = USERS_META.get(str(aid), {})
            fname = html.escape(meta.get("first_name") or f"ID {aid}")
            uname = meta.get("username")
            uname_part = f" (@{html.escape(uname)})" if uname else ""
            role = "👑 Владелец" if aid == ROLE_OWNER_ID else ("👑 Совладелец" if aid == OWNER_ID else ("🛡️ Базовый админ" if aid in BASE_ADMIN_IDS else "✒️ Админ"))
            lines.append(f"{idx}. <a href=\"tg://user?id={aid}\">{fname}</a>{uname_part} — <i>{role}</i> (<code>{aid}</code>)")
        await update.message.reply_text("<blockquote expandable><b>👑 СПИСОК АДМИНИСТРАЦИИ:</b>\n\n" + "\n".join(lines) + "</blockquote>", parse_mode="HTML")
        return

    if lower.startswith("/добавить_анкету") or lower.startswith("катя добавь анкету") or lower.startswith("катя, добавь анкету"):
        if not is_admin(sender_user_id):
            await update.message.reply_text("// Добавлять анкеты другим могут только администраторы.")
            return
        rest = ""
        for pfx in ["/добавить_анкету", "катя, добавь анкету", "катя добавь анкету"]:
            if lower.startswith(pfx):
                rest = text[len(pfx):].strip()
                break
        inline_sheet = ""
        first_arg = rest
        if replied_msg:
            tg_id, target_uid, t_uname, t_fname = resolve_target_user_from_message(update, "", chat_id)
            inline_sheet = rest
        else:
            if "\n" in rest:
                first_arg, inline_sheet = rest.split("\n", 1)
                first_arg = first_arg.strip()
            else:
                parts_sp = rest.split(" ", 1)
                first_arg = parts_sp[0] if parts_sp else ""
                inline_sheet = parts_sp[1].strip() if len(parts_sp) > 1 and (first_arg.startswith("@") or first_arg.isdigit()) else ""
            tg_id, target_uid, t_uname, t_fname = resolve_target_user_from_message(update, first_arg, chat_id)
        if not tg_id or not target_uid:
            await update.message.reply_text("// Ответьте на сообщение игрока ИЛИ укажите @username / ID!")
            return
        label = f"@{t_uname}" if t_uname else f'<a href="tg://user?id={tg_id}">{html.escape(t_fname)}</a>'
        if inline_sheet and len(inline_sheet) > 15:
            working_msg = await update.message.reply_text(f"// Оформляю анкету для {label}... ✒️", parse_mode="HTML")
            async with keep_typing(context.bot, chat_id):
                char = await convert_character_sheet(inline_sheet)
            ensure_katya_relationship(char, tg_id)
            add_character(target_uid, char)
            try:
                await context.bot.delete_message(chat_id=chat_id, message_id=working_msg.message_id)
            except Exception:
                pass
            await update.message.reply_text(f"// ✅ Персонаж <b>«{html.escape(char.get('name', 'Персонаж'))}»</b> добавлен игроку {label}!", parse_mode="HTML")
        else:
            context.user_data["admin_add_sheet_target"] = {"target_uid": target_uid, "label": label, "tg_id": tg_id}
            await update.message.reply_text(f"// Пришлите текст новой анкеты для {label} следующим сообщением (или «отмена»).", parse_mode="HTML")
        return

    if lower.startswith("/дуэль_сброс"):
        if not is_admin(sender_user_id):
            await update.message.reply_text("// Доступно только модерации.")
            return
        parts = text.split(" ", 1)
        if len(parts) < 2:
            ACTIVE_DUELS.clear()
            PENDING_AUTO_DUELS.clear()
            await update.message.reply_text("// Все активные дуэли в столице сброшены.")
            return
        target_tag = parts[1].strip().lower()
        removed = False
        for d_k, d_v in list(ACTIVE_DUELS.items()):
            if d_v["p2_uname"] == target_tag or target_tag in d_k:
                ACTIVE_DUELS.pop(d_k, None)
                removed = True
        await update.message.reply_text(f"// Дуэль для <b>{target_tag}</b> сброшена." if removed else "// Активной дуэли не найдено.", parse_mode="HTML")
        return

    if lower.startswith("/дуэль_исход"):
        if not is_admin(sender_user_id):
            await update.message.reply_text("// Доступно только модераторам.")
            return
        parts = text.split()
        if len(parts) < 3:
            await update.message.reply_text("// Пример: <code>/дуэль_исход @победитель @проигравший</code>", parse_mode="HTML")
            return
        win_uname, lose_uname = parts[1].lower(), parts[2].lower()
        win_uid, lose_uid = USERNAME_CACHE.get(win_uname), USERNAME_CACHE.get(lose_uname)
        if not win_uid or not lose_uid:
            await update.message.reply_text("// Не удалось найти ID одного из участников.")
            return
        end_time_str = get_msk_now().strftime("%H:%M")
        apply_duel_result(win_uid, "win", lose_uname, "Админ-арбитраж", end_time_str)
        apply_duel_result(lose_uid, "loss", win_uname, "Админ-арбитраж", end_time_str)
        await update.message.reply_text(f"// ⚔️ Победа: <b>{win_uname}</b> | Поражение: <b>{lose_uname}</b>", parse_mode="HTML")
        return

    has_active_state = any([
        user_id in WAITING_CHARACTER, user_id in WAITING_CHARACTER_UPDATE,
        context.user_data.get("letter_step"), context.user_data.get("group_letter_step"),
        context.user_data.get("biz_step"), context.user_data.get("edit_sheet_step"),
        context.user_data.get("waiting_status_type"), context.user_data.get("waiting_status_remove"),
        context.user_data.get("ad_step"), context.user_data.get("waiting_birthday"),
        context.user_data.get("admin_add_sheet_target"),
        context.user_data.get("waiting_npc_edit"), context.user_data.get("waiting_fam_custom_role"),
        context.user_data.get("waiting_fam_npc_desc"), context.user_data.get("waiting_fam_player"),
    ])

    # ==========================
    # ИВЕНТЫ, ПЕРСОНАЖИ, РЕЕСТР, ОТНОШЕНИЯ, СТАТУСЫ, ДИРЕКТИВЫ
    # ==========================
    if re.search(r"катя,?\s*(сгенерируй\s+)?событие", lower) or lower in ["/event", "/событие"]:
        chars = get_characters(user_id)
        if not chars:
            await update.message.reply_text("// Сначала создайте анкету (/новая_анкета).")
            return
        dear = get_dear(ACTIVE_CHARACTER.get(user_id) or chars[0])
        buttons = [
            [InlineKeyboardButton("👤 Одиночное приключение", callback_data=f"ev_mode:single:{sender_user_id}")],
            [InlineKeyboardButton("👥 Совместное приключение", callback_data=f"ev_mode:multi:{sender_user_id}")],
            [InlineKeyboardButton("❌ Отмена", callback_data=f"ev_mode:cancel:{sender_user_id}")]
        ]
        await update.message.reply_text(f"// Для кого крутим колесо судьбы, {dear}?", reply_markup=InlineKeyboardMarkup(buttons))
        return

    if lower in ["катя мои персонажи", "катя, мои персонажи", "катя персонажи", "/мои_персонажи", "/персонажи", "/my_chars"]:
        chars = get_characters(user_id)
        if not chars:
            await update.message.reply_text("// У вас пока нет персонажей. Создайте анкету командой /новая_анкета.")
            return
        await update.message.reply_text("// Ваши персонажи двора. Нажмите на кнопку, чтобы играть за выбранного:", reply_markup=get_my_chars_markup(chars, sender_user_id))
        return

    if lower in ["/реестр", "/reestr", "катя реестр", "катя, реестр"]:
        await update.message.reply_text("// <b>🏛️ Императорский Реестр Санкт-Петербурга (1838)</b>\nВыберите, какие архивы желаете осмотреть:", reply_markup=get_registry_menu_markup(sender_user_id), parse_mode="HTML")
        return

    if lower in ["список бизнесов", "катя список бизнесов"]:
        text_out, markup = build_registry_businesses_page(sender_user_id, page=0)
        await update.message.reply_text(text_out, reply_markup=markup, parse_mode="HTML")
        return

    if lower in ["/отношения_кати", "/отношение_кати", "/relations", "катя как ты ко мне относишься", "катя, как ты ко мне относишься", "катя отношение ко мне"]:
        chars = get_characters(user_id)
        if not chars:
            await update.message.reply_text("// У вас пока нет персонажей.")
            return
        active_char = ACTIVE_CHARACTER.get(user_id) or chars[0]
        rel_block = format_katya_relationship_block(active_char, include_char_header=True, tg_user_id=sender_user_id)
        save_character_object(user_id, active_char)
        await send_long_html(update.message, rel_block)
        return

    if re.search(r"катя,?\s+добавь\s+статус", lower) or lower == "/добавить_статус":
        buttons = [
            [InlineKeyboardButton("⏳ Временный статус", callback_data=f"set_status_type:temporary:{sender_user_id}"),
             InlineKeyboardButton("📌 Постоянный статус", callback_data=f"set_status_type:permanent:{sender_user_id}")],
            [InlineKeyboardButton("🗣️ Слух в обществе", callback_data=f"set_status_type:rumors:{sender_user_id}"),
             InlineKeyboardButton("💔 Трагедия", callback_data=f"set_status_type:tragedies:{sender_user_id}")],
            [InlineKeyboardButton("❌ Отмена", callback_data=f"set_status_type:cancel:{sender_user_id}")]
        ]
        await update.message.reply_text("// Какой тип статуса добавить в анкету?", reply_markup=InlineKeyboardMarkup(buttons))
        return

    if re.search(r"катя,?\s+удали\s+статус", lower) or lower == "/удалить_статус":
        context.user_data["waiting_status_remove"] = True
        await update.message.reply_text("// Укажите точное название статуса, который нужно убрать.")
        return

    if lower.startswith("/отношение") or lower.startswith("/указание"):
        if not is_admin(sender_user_id):
            await update.message.reply_text("// Доступно только модераторам.")
            return
        parts = text.split(" ", 2)
        if len(parts) < 3:
            await update.message.reply_text("// Пример: <code>/отношение @username Будь мягче</code>", parse_mode="HTML")
            return
        ADMIN_DIRECTIVES[parts[1].strip().lower()] = parts[2].strip()
        save_directives()
        await update.message.reply_text(f"// Директива для <b>{parts[1].strip().lower()}</b> сохранена.", parse_mode="HTML")
        return

    if lower.startswith("/сбросить_отношение") or lower.startswith("/сбросить_указание"):
        if not is_admin(sender_user_id):
            await update.message.reply_text("// Доступно только модераторам.")
            return
        parts = text.split(" ", 1)
        if len(parts) < 2:
            return
        tk = parts[1].strip().lower()
        if tk in ADMIN_DIRECTIVES:
            ADMIN_DIRECTIVES.pop(tk)
            save_directives()
            await update.message.reply_text(f"// Директива для <b>{tk}</b> отменена.", parse_mode="HTML")
        else:
            await update.message.reply_text("// Активных директив не найдено.")
        return

    if lower in ["/список_отношений", "/директивы"]:
        if not is_admin(sender_user_id):
            await update.message.reply_text("// Доступно только модераторам.")
            return
        if not ADMIN_DIRECTIVES:
            await update.message.reply_text("// Особых директив пока нет.")
            return
        res = "<b>🔒 Секретные директивы:</b>\n\n" + "\n".join(f"• <b>{k}:</b> {v}" for k, v in ADMIN_DIRECTIVES.items())
        await update.message.reply_text(f"<blockquote expandable>{res}</blockquote>", parse_mode="HTML")
        return

    if lower.startswith("/удалить_анкету") or lower.startswith("катя принудительно удали анкету"):
        if not is_admin(sender_user_id):
            await update.message.reply_text("// Доступно только модераторам.")
            return
        target_user_id_str = None
        if replied_msg:
            target_user_id_str = f"{chat_id}:{replied_msg.from_user.id}"
        else:
            parts = text.split(" ", 1)
            if len(parts) > 1 and parts[1].strip():
                arg = parts[1].strip()
                if arg.startswith("@"):
                    target_user_id_str = USERNAME_CACHE.get(arg.lower())
                    if not target_user_id_str:
                        _, target_user_id_str, _, _ = resolve_target_user_from_message(update, arg, chat_id)
                else:
                    for tuid, tc in get_all_active_characters():
                        if arg.lower() in tc.get("name", "").lower():
                            target_user_id_str = tuid
                            break
        if not target_user_id_str:
            await update.message.reply_text("// Ответьте на сообщение игрока или укажите @username / имя.")
            return
        t_chars = get_characters(target_user_id_str)
        if not t_chars:
            await update.message.reply_text("// Анкет не найдено.")
            return
        parts_list = text.split(" ")
        idx_del = int(parts_list[-1]) - 1 if len(parts_list) > 1 and parts_list[-1].isdigit() else 0
        if 0 <= idx_del < len(t_chars):
            deleted = t_chars[idx_del]
            remove_character(target_user_id_str, idx_del)
            if ACTIVE_CHARACTER.get(target_user_id_str, {}).get("name") == deleted.get("name"):
                ACTIVE_CHARACTER.pop(target_user_id_str, None)
            await update.message.reply_text(f"// Персонаж <b>«{deleted.get('name')}»</b> удалён модерацией.", parse_mode="HTML")
        return

    # ==========================
    # КОМАНДА /совет (/advice)
    # ==========================
    if lower.startswith("/совет") or lower.startswith("/advice") or lower.startswith("катя совет") or lower.startswith("катя, совет"):
        user_query = ""
        for pfx in ["/совет", "/advice", "катя, совет", "катя совет"]:
            if lower.startswith(pfx):
                user_query = text[len(pfx):].strip(" ,")
                break
        if not user_query:
            buttons = [
                [InlineKeyboardButton("⚔️ Дуэльный этикет", callback_data=f"adv_topic:duel:{sender_user_id}"), InlineKeyboardButton("🃏 Карты и Штосс", callback_data=f"adv_topic:cards:{sender_user_id}")],
                [InlineKeyboardButton("💃 Балы и веер", callback_data=f"adv_topic:balls:{sender_user_id}"), InlineKeyboardButton("💌 Тайные интриги", callback_data=f"adv_topic:intrigue:{sender_user_id}")],
                [InlineKeyboardButton("🎭 Отыгрыш НПС", callback_data=f"adv_topic:npc:{sender_user_id}"), InlineKeyboardButton("💰 Векселя", callback_data=f"adv_topic:debts:{sender_user_id}")],
                [InlineKeyboardButton("❌ Отмена", callback_data=f"ev_mode:cancel:{sender_user_id}")]
            ]
            await update.message.reply_text("// <b>💡 По какому поводу требуется совет?</b>", reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")
            return
        chars = get_characters(user_id)
        active_char = ACTIVE_CHARACTER.get(user_id) or (chars[0] if chars else None)
        working_msg = await update.message.reply_text("// Открываю старинные светские трактаты... 📜")
        async with keep_typing(context.bot, chat_id):
            advice_res = await generate_roleplay_advice(user_query, active_char, user_id, chat_id)
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=working_msg.message_id)
        except Exception:
            pass
        await send_long_html(update.message, advice_res)
        return

    # ==========================
    # ГАЗЕТА: МОДЕРАЦИЯ И КОМАНДЫ
    # ==========================
    if is_private and is_admin(sender_user_id) and replied_msg:
        r_txt = replied_msg.text or replied_msg.caption or ""
        match_id = re.search(r'ad_\d+_\d+', r_txt)
        if match_id and (lower.startswith("/одобрить") or lower.startswith("/отклонить") or lower.startswith("/изменить")):
            ad_id = match_id.group(0)
            g_data = load_gazette_data()
            if ad_id not in g_data["pending_ads"]:
                await update.message.reply_text("// Заявка уже обработана.")
                return
            ad_item = g_data["pending_ads"].pop(ad_id)
            if lower.startswith("/одобрить"):
                g_data["approved_ads"].append({"author_name": ad_item["author_name"], "text": ad_item["text"]})
                save_gazette_data(g_data)
                await update.message.reply_text(f"// Заявка <code>{ad_id}</code> <b>ОДОБРЕНА</b>!", parse_mode="HTML")
            elif lower.startswith("/отклонить"):
                save_gazette_data(g_data)
                await update.message.reply_text(f"// Заявка <code>{ad_id}</code> <b>ОТКЛОНЕНА</b>.", parse_mode="HTML")
            elif lower.startswith("/изменить"):
                parts = text.split(" ", 1)
                if len(parts) >= 2 and parts[1].strip():
                    g_data["approved_ads"].append({"author_name": ad_item["author_name"], "text": parts[1].strip()})
                    save_gazette_data(g_data)
                    await update.message.reply_text(f"// Заявка <code>{ad_id}</code> отредактирована и <b>ОДОБРЕНА</b>!", parse_mode="HTML")
            return

    if lower == "/чат_газеты":
        if not is_admin(sender_user_id):
            await update.message.reply_text("// Доступно только модераторам.")
            return
        g_data = load_gazette_data()
        if g_data.get("gazette_chat_id") == chat_id:
            await update.message.reply_text("// Этот чат уже и так привязан для публикации Имперской Газеты и общего Лора! 📰")
            return
        g_data["gazette_chat_id"] = chat_id
        save_gazette_data(g_data)
        await ensure_canon_initialized(chat_id, LORE)
        await update.message.reply_text("// Официальный чат для Имперской Газеты и Лора успешно привязан и сохранён в базе! 📰")
        return

    ad_step = context.user_data.get("ad_step")
    if ad_step and lower in ["отмена", "нет", "отменить", "стоп"]:
        context.user_data.pop("ad_step", None)
        context.user_data.pop("ad_text", None)
        await update.message.reply_text("// Подача объявления отменена.")
        return

    if ad_step == "select_author":
        clean_text = re.sub(r'[^\d]', '', text)
        if not clean_text:
            await update.message.reply_text("// Напишите номер цифрой.")
            return
        idx = int(clean_text) - 1
        chars = get_characters(user_id)
        if idx == len(chars):
            author_name = "Анонимный житель столицы"
        elif 0 <= idx < len(chars):
            author_name = chars[idx].get("name", "Житель столицы")
        else:
            await update.message.reply_text("// Неверный номер.")
            return
        ad_text = context.user_data.pop("ad_text", "")
        context.user_data.pop("ad_step", None)
        ad_id = f"ad_{int(time.time())}_{random.randint(100, 999)}"
        uname = "@" + username if username else "—"
        g_data = load_gazette_data()
        g_data["pending_ads"][ad_id] = {"id": ad_id, "user_id": user_id, "author_name": author_name, "username": uname, "text": ad_text}
        save_gazette_data(g_data)
        await update.message.reply_text(f"// Объявление от <b>{author_name}</b> передано в редакцию! ✒️", parse_mode="HTML")
        note = f"📝 <b>Новая заявка в газету!</b>\n<code>{ad_id}</code> | Автор: {author_name} ({uname})\n<i>{html.escape(ad_text)}</i>\n\nReply: <code>/одобрить</code>, <code>/отклонить</code>, <code>/изменить ...</code>"
        for aid in [OWNER_ID, ROLE_OWNER_ID]:
            try:
                await context.bot.send_message(chat_id=aid, text=note, parse_mode="HTML")
            except Exception:
                pass
        return

    if lower.startswith("/редакция") or lower.startswith("/gazette_ad"):
        parts = text.split(" ", 1)
        if len(parts) < 2 or not parts[1].strip():
            await update.message.reply_text("// Пример: <code>/редакция Продаю скакуна.</code>", parse_mode="HTML")
            return
        chars = get_characters(user_id)
        context.user_data["ad_text"] = parts[1].strip()
        context.user_data["ad_step"] = "select_author"
        msg = "// От чьего имени подаём объявление?\n\n" + "".join(f"{i}. {c.get('name')} ({c.get('title', '—')})\n" for i, c in enumerate(chars, 1)) + f"{len(chars)+1}. 🕵️ Анонимно\n*(Напишите номер или «отмена»)*"
        await update.message.reply_text(msg)
        return

    if lower in ["/выпуск_газеты", "катя выпуск газеты", "катя, выпуск газеты"]:
        if not is_admin(sender_user_id):
            await update.message.reply_text("// Верстать газету может только Редакция, милая.")
            return
        working_msg = await update.message.reply_text("// Печатные станки пущены в ход... 📰")
        async with keep_typing(context.bot, chat_id):
            ok, msg_res = await publish_weekly_gazette(context.bot, target_chat_id=chat_id)
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=working_msg.message_id)
        except Exception:
            pass
        if not ok:
            await update.message.reply_text(f"// {msg_res}")
        return

    if lower.startswith("/удалить_газету") or lower.startswith("/удалить_выпуск"):
        if not is_admin(sender_user_id):
            return
        parts = text.split(" ", 1)
        clean_num = re.sub(r'[^\d]', '', parts[1]) if len(parts) > 1 else ""
        if not clean_num:
            await update.message.reply_text("// Укажите номер выпуска.")
            return
        idx_del = int(clean_num) - 1
        g_data = load_gazette_data()
        archive = g_data.get("archive", [])
        if 0 <= idx_del < len(archive):
            archive[idx_del]["deleted"] = True
            archive[idx_del]["summary"] = "🔥 [Выпуск изъят из архива]"
            save_gazette_data(g_data)
            await update.message.reply_text(f"// Выпуск №{idx_del + 1} предан огню! 🔥")
        return

    if lower in ["/архив_газет", "/gazette_archive", "катя архив газет", "катя, архив газет"]:
        archive = load_gazette_data().get("archive", [])
        if not archive:
            await update.message.reply_text("// В архиве пока пусто.")
            return
        lines = [f"• <b>Выпуск №{i} ({iss.get('date', '—')}):</b> " + ("<i>🔥 [Изъят]</i>" if iss.get("deleted") else iss.get("summary", "")) for i, iss in enumerate(archive, 1)]
        await send_long_html(update.message, "<b>📜 ИСТОРИЧЕСКИЙ АРХИВ «ВЕДОМОСТЕЙ»:</b>\n\n" + "\n".join(lines))
        return

    # ==========================
    # ФИЛЬТР ОБРАЩЕНИЯ К КАТЕ
    # ==========================
    is_command = any(lower.startswith(cmd) for cmd in valid_commands)
    is_addressed_to_katya = called_katya(text)
    if not is_addressed_to_katya and not is_reply_to_bot and not has_active_state and not is_command and not is_private:
        return

    # ВВОД ДАТЫ РОЖДЕНИЯ
    if context.user_data.get("waiting_birthday"):
        if lower in ["отмена", "нет", "отменить", "стоп"]:
            context.user_data.pop("waiting_birthday", None)
            await update.message.reply_text("// Ввод даты рождения отменён.")
            return
        day, month = await parse_birthday_with_fallback(text)
        if not day or not month:
            await update.message.reply_text("// Не разобрала дату. Пример: <code>14.11</code> или <code>14 ноября</code> (либо «отмена»).", parse_mode="HTML")
            return
        b_data = load_birthdays_data()
        uid_key = str(sender_user_id)
        old_e = b_data["users"].get(uid_key, {})
        b_data["users"][uid_key] = {"tg_user_id": sender_user_id, "chat_id": chat_id, "user_key": user_id, "username": username or old_e.get("username"), "first_name": first_name, "day": day, "month": month, "declined": False, "last_congratulated_year": old_e.get("last_congratulated_year")}
        save_birthdays_data(b_data)
        context.user_data.pop("waiting_birthday", None)
        await update.message.reply_text(f"// 🎂 Записала дату рождения: <b>{format_birthday_date(day, month)}</b>!", parse_mode="HTML")
        return

    # АДМИНСКОЕ ДОБАВЛЕНИЕ АНКЕТЫ (ШАГ 2)
    admin_target = context.user_data.get("admin_add_sheet_target")
    if admin_target:
        context.user_data.pop("admin_add_sheet_target", None)
        if lower in ["отмена", "нет", "отменить", "стоп"]:
            await update.message.reply_text("// Отменено.")
            return
        working_msg = await update.message.reply_text(f"// Оформляю анкету для {admin_target['label']}... ✒️", parse_mode="HTML")
        async with keep_typing(context.bot, chat_id):
            char = await convert_character_sheet(text)
        ensure_katya_relationship(char, admin_target.get("tg_id"))
        add_character(admin_target["target_uid"], char)
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=working_msg.message_id)
        except Exception:
            pass
        await update.message.reply_text(f"// ✅ Персонаж <b>«{html.escape(char.get('name', 'Персонаж'))}»</b> добавлен!", parse_mode="HTML")
        return

    creation_triggers = ["/start", "новая анкета", "создать анкету", "/новая_анкета", "/new_anketa"]
    is_creation_request = any(trigger in lower for trigger in creation_triggers)

    if not is_creation_request and user_id not in WAITING_CHARACTER:
        if user_id not in ACTIVE_CHARACTER or not ACTIVE_CHARACTER[user_id]:
            chars = get_characters(user_id)
            if not chars:
                if (is_addressed_to_katya or is_reply_to_bot or is_private) and not is_admin(sender_user_id):
                    mismatch_msg = await check_rp_identity_mismatch(user_id, None)
                    await update.message.reply_text(
                        mismatch_msg or "// *Смотрит через лорнет* Прежде чем вести беседы при дворе, создайте анкету (/новая_анкета), милая!"
                    )
                    return
            else:
                idx_act = load_characters().get(user_id + "_active", 0)
                if not isinstance(idx_act, int) or not (0 <= idx_act < len(chars)):
                    idx_act = 0
                ACTIVE_CHARACTER[user_id] = chars[idx_act]

    # ДОСТИЖЕНИЯ И ПРОВЕРКА АНКЕТЫ МОДЕРАТОРАМИ
    if is_admin(sender_user_id) and (lower.startswith("/дать_достижение") or lower.startswith("/достижение")):
        if not replied_msg:
            await update.message.reply_text("// Ответьте этой командой на сообщение игрока.")
            return
        parts = text.split(" ", 1)
        if len(parts) < 2:
            return
        target_uid_s = f"{chat_id}:{replied_msg.from_user.id}"
        t_chars = get_characters(target_uid_s)
        if not t_chars:
            await update.message.reply_text("// У игрока нет персонажей.")
            return
        t_active = ACTIVE_CHARACTER.get(target_uid_s) or t_chars[0]
        if award_achievement_to_char(t_active, parts[1].strip()):
            save_character_object(target_uid_s, t_active)
            await update.message.reply_text(f"// Пожаловано достижение «{parts[1].strip()}»!", parse_mode="HTML")
        else:
            await update.message.reply_text("// Уже есть это достижение.")
        return

    if "покажи его анкету" in lower or "покажи анкету" in lower:
        if not is_admin(sender_user_id):
            await update.message.reply_text("// *Крутит у виска веером* Сие есть государственная тайна!")
            return
        if not replied_msg:
            await update.message.reply_text("// Ответьте этой командой на сообщение нужного игрока.")
            return
        target_uid_s = f"{chat_id}:{replied_msg.from_user.id}"
        chars = get_characters(target_uid_s)
        if not chars:
            await update.message.reply_text("// У игрока нет анкет.")
            return
        if len(chars) == 1:
            kb = get_sheet_action_markup(target_uid_s, 0, chars[0], sender_user_id, allow_delete=False)
            await send_long_html(update.message, format_character_sheet(chars[0]), reply_markup=kb)
            return
        buttons = [[InlineKeyboardButton(f"{i}. {c.get('name')}", callback_data=f"adm_sheet:{target_uid_s}:{i-1}:{sender_user_id}")] for i, c in enumerate(chars, 1)]
        buttons.append([InlineKeyboardButton("❌ Отмена", callback_data=f"ev_mode:cancel:{sender_user_id}")])
        await update.message.reply_text("// Выберите анкету:", reply_markup=InlineKeyboardMarkup(buttons))
        return

    # ==========================
    # ЗАВЕДЕНИЯ (/заведение)
    # ==========================
    if lower.startswith("/заведение") or lower.startswith("катя заведение") or lower.startswith("катя, заведение"):
        parts = text.split(" ", 1)
        if len(parts) < 2 or not parts[1].strip():
            await update.message.reply_text("// Укажите номер или название заведения! Пример: <code>/заведение 1</code>", parse_mode="HTML")
            return
        b_idx = get_business_index_by_query(parts[1].strip())
        if b_idx is None:
            await update.message.reply_text("// Заведение не найдено в реестре.")
            return
        await send_or_show_business_card(context.bot, chat_id, b_idx, sender_user_id, is_admin(sender_user_id), tab="outside", reply_to_msg=update.message)
        return

    if lower.startswith("/закрыть_бизнес") or lower.startswith("/close_business") or lower in ["катя закрыть бизнес", "катя, закрыть бизнес"]:
        user_businesses = [b for b in CITY_BUSINESSES if b.get("owner_user_id") == user_id]
        if not user_businesses:
            char_names = [c.get("name") for c in get_characters(user_id)]
            user_businesses = [b for b in CITY_BUSINESSES if b.get("owner_name") in char_names]
        if not user_businesses:
            await update.message.reply_text("// У вас нет заведений для закрытия.")
            return
        buttons = [[InlineKeyboardButton(f"🚪 «{b.get('name')}»", callback_data=f"biz_close:{i}:{sender_user_id}")] for i, b in enumerate(user_businesses)]
        buttons.append([InlineKeyboardButton("❌ Отмена", callback_data=f"ev_mode:cancel:{sender_user_id}")])
        await update.message.reply_text("// Какое заведение закрыть?", reply_markup=InlineKeyboardMarkup(buttons))
        return

    biz_step = context.user_data.get("biz_step")
    if biz_step and lower in ["отмена", "нет", "отменить", "стоп"]:
        for k in ["biz_step", "biz_owner", "biz_name", "biz_type", "biz_status", "biz_description"]:
            context.user_data.pop(k, None)
        await update.message.reply_text("// Создание заведения отменено.")
        return

    if lower.startswith("/создать_бизнес") or lower.startswith("/create_business") or lower in ["катя создать бизнес", "катя, создать бизнес"]:
        chars = get_characters(user_id)
        if not chars:
            await update.message.reply_text("// Сначала создайте анкету.")
            return
        dear = get_dear(ACTIVE_CHARACTER.get(user_id) or chars[0])
        buttons = [[InlineKeyboardButton(f"{i}. {c.get('name')}", callback_data=f"biz_owner:{i-1}:{sender_user_id}")] for i, c in enumerate(chars, 1)]
        buttons.append([InlineKeyboardButton("❌ Отмена", callback_data=f"ev_mode:cancel:{sender_user_id}")])
        await update.message.reply_text(f"// Кто станет владельцем заведения, {dear}?", reply_markup=InlineKeyboardMarkup(buttons))
        return

    if biz_step == "info":
        parts = [p.strip() for p in text.split(",")]
        if len(parts) < 3:
            await update.message.reply_text("// Укажите 3 параметра через запятую: Название, Тип, Статус!")
            return
        context.user_data["biz_name"], context.user_data["biz_type"], context.user_data["biz_status"] = parts[0], parts[1], parts[2]
        context.user_data["biz_step"] = "description"
        await update.message.reply_text("// Как выглядит заведение снаружи и внутри (можно также указать район)? *(Или «Пропустить»)*")
        return

    if biz_step == "description":
        desc = "—" if lower in ["пропустить", "на усмотрение кати", "нет"] else text.strip()
        owner_char = context.user_data["biz_owner"]
        b_name, b_type, b_status = context.user_data["biz_name"], context.user_data["biz_type"], context.user_data["biz_status"]
        working_msg = await update.message.reply_text(f"// Составляю реестровую запись и меню для «{b_name}»... ✒️")
        async with keep_typing(context.bot, chat_id):
            assortment = await generate_business_assortment(b_name, b_type, b_status, owner_char.get("name"), season_info=get_current_season_info(), chat_id=lore_chat_id)
        new_biz = {
            "name": b_name, "type": b_type, "status": b_status, "description": desc,
            "assortment": assortment, "owner_name": owner_char.get("name"), "owner_user_id": user_id,
            "photo_outside": "", "photo_inside": "", "district": "", "staff": "", "rumors": [],
        }
        CITY_BUSINESSES.append(new_biz)
        new_idx = len(CITY_BUSINESSES) - 1
        save_businesses()
        unlocked = check_character_achievements(user_id, owner_char, "businesses_created", 1)
        apply_relationship_update(owner_char, aff_d=2, resp_d=3, memory_event=f"Открыл(а) заведение «{b_name}»", is_owner_target=(sender_user_id in OWNER_IDS))
        save_character_object(user_id, owner_char)
        for k in ["biz_step", "biz_owner", "biz_name", "biz_type", "biz_status", "biz_description"]:
            context.user_data.pop(k, None)
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=working_msg.message_id)
        except Exception:
            pass
        await send_or_show_business_card(context.bot, chat_id, new_idx, sender_user_id, is_admin(sender_user_id), tab="outside", reply_to_msg=update.message)
        if unlocked:
            await update.message.reply_text(f"// ✨ Достижение: <b>{', '.join(unlocked)}</b>!", parse_mode="HTML")
        return

    # ==========================
    # ДУЭЛИ
    # ==========================
    if lower.startswith("катя дуэль") or lower.startswith("/дуэль") or lower.startswith("/duel"):
        chars = get_characters(user_id)
        if not chars:
            await update.message.reply_text("// Сначала создайте анкету.")
            return
        match = re.search(r'@(\w+)', text)
        if not match:
            await update.message.reply_text("// Укажите @username противника! Пример: <code>/дуэль @username</code>", parse_mode="HTML")
            return
        opp_uname = "@" + match.group(1).lower()
        my_uname = "@" + username.lower() if username else ""
        if opp_uname == my_uname and my_uname:
            await update.message.reply_text("// Нельзя вызывать самого себя на дуэль.")
            return
        active_char = ACTIVE_CHARACTER.get(user_id) or chars[0]
        for d_id, d_data in list(ACTIVE_DUELS.items()):
            if d_id == user_id or (d_data["p2_uname"] in (opp_uname, my_uname) and d_data["p2_uname"]):
                await update.message.reply_text("// Один из вас уже участвует в другой активной дуэли.")
                return
        ACTIVE_DUELS[user_id] = {"p1_id": user_id, "p1_name": active_char.get("name", "Безымянный"), "p2_uname": opp_uname, "start_time": time.time(), "posts": []}
        await update.message.reply_text(f"// Секунданты на месте против <b>{opp_uname}</b>. Дуэль началась! По окончании введите <code>/дуэль_победа</code> / <code>/дуэль_поражение</code> / <code>/дуэль_отмена</code>. ⚔️", parse_mode="HTML")
        return

    duel_end_phrases = [
        "катя дуэль отменена", "катя, дуэль отменена", "/дуэль_отмена",
        "катя я выйграл дуэль", "катя я выиграл дуэль", "катя, я выйграл дуэль", "катя, я выиграл дуэль", "/дуэль_победа",
        "катя я проиграл дуэль", "катя, я проиграл дуэль", "/дуэль_поражение"
    ]
    if lower in duel_end_phrases:
        my_uname = "@" + username.lower() if username else ""
        duel_key, is_initiator = None, False
        if user_id in ACTIVE_DUELS:
            duel_key, is_initiator = user_id, True
        else:
            for k, v in ACTIVE_DUELS.items():
                if v["p2_uname"] == my_uname and my_uname:
                    duel_key, is_initiator = k, False
                    break
        if not duel_key:
            await update.message.reply_text("// У вас сейчас нет активной дуэли.")
            return
        d = ACTIVE_DUELS.pop(duel_key)
        p1_id, p1_name, p2_uname, duel_posts = d["p1_id"], d["p1_name"], d["p2_uname"], d.get("posts", [])
        p2_id = USERNAME_CACHE.get(p2_uname)
        duration = get_status_duration(d["start_time"])
        end_time_str = get_msk_now().strftime("%H:%M")

        p2_name = p2_uname
        if p2_id and get_characters(p2_id):
            p2_chars = get_characters(p2_id)
            p2_name = (ACTIVE_CHARACTER.get(p2_id) or p2_chars[0]).get("name", p2_uname)

        if "отмен" in lower:
            apply_duel_result(p1_id, "cancel", p2_name, duration, end_time_str)
            if p2_id:
                apply_duel_result(p2_id, "cancel", p1_name, duration, end_time_str)
            await update.message.reply_text("// Дуэль отменена по обоюдному согласию.")
            return

        won_by_caller = ("выиграл" in lower or "выйграл" in lower or "победа" in lower)
        if (won_by_caller and is_initiator) or (not won_by_caller and not is_initiator):
            p1_res, p2_res, winner_name, loser_name, loser_uid = "win", "loss", p1_name, p2_name, p2_id
        else:
            p1_res, p2_res, winner_name, loser_name, loser_uid = "loss", "win", p2_name, p1_name, p1_id

        ach1 = apply_duel_result(p1_id, p1_res, p2_name, duration, end_time_str)
        ach2 = apply_duel_result(p2_id, p2_res, p1_name, duration, end_time_str) if p2_id else []

        working_msg = await update.message.reply_text("// Лейб-медики спешат к барьеру... 🩸")
        async with keep_typing(context.bot, chat_id):
            verdict_text, injury_name = await generate_duel_verdict_and_injury(winner_name, loser_name, duel_posts)
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=working_msg.message_id)
        except Exception:
            pass

        wound_days_note = ""
        if loser_uid and get_characters(loser_uid):
            l_chars = get_characters(loser_uid)
            a_idx = load_characters().get(loser_uid + "_active", 0)
            if a_idx >= len(l_chars):
                a_idx = 0
            loser_char = l_chars[a_idx]
            loser_char.setdefault("changes", {"permanent": [], "temporary": [], "achievements": [], "tragedies": [], "rumors": []})
            loser_char.setdefault("status_times", {})
            loser_char["changes"]["temporary"].append(injury_name)
            loser_char["status_times"][injury_name] = time.time()
            l_chars[a_idx] = loser_char
            save_characters(loser_uid, l_chars)
            ACTIVE_CHARACTER[loser_uid] = loser_char
            _, w_t, w_sev, w_days, w_chr = await assess_and_add_wound(
                lore_chat_id, loser_uid, loser_char, injury_name,
                context_note=f"Дуэль против {winner_name}. Посты: {' | '.join(duel_posts[-3:])}"
            )
            wound_days_note = f" ({w_sev}, заживёт ~через {w_days} дн.)" if not w_chr else f" ({w_sev})"

        msg = (
            f"⚔️ <b>ДУЭЛЬНЫЙ ВЕРДИКТ ЕЕ ВЕЛИЧЕСТВА</b>\nㅤㅤ∴ ════ ∴ ✦ ∴ ════ ∴\n"
            f"🏆 <b>Триумфатор:</b> {winner_name}\n🩸 <b>Побежденный:</b> {loser_name}\n\n"
            f"<blockquote expandable>{verdict_text}</blockquote>\n\n"
            f"🩹 <b>Получена травма:</b> «{injury_name}»{wound_days_note}"
        )
        await update.message.reply_text(msg, parse_mode="HTML")
        if ach1 and is_initiator:
            await update.message.reply_text(f"// ✨ Достижение: <b>{', '.join(ach1)}</b>!", parse_mode="HTML")
        elif ach2 and not is_initiator:
            await update.message.reply_text(f"// ✨ Достижение: <b>{', '.join(ach2)}</b>!", parse_mode="HTML")
        return

    # ==========================
    # СТАТУСЫ, ВЫБОР, УДАЛЕНИЕ, РЕДАКТИРОВАНИЕ, АНКЕТА, СТАТИСТИКА
    # ==========================
    waiting_status_type = context.user_data.get("waiting_status_type")
    if waiting_status_type:
        context.user_data.pop("waiting_status_type", None)
        char = ACTIVE_CHARACTER.get(user_id)
        if not char:
            await update.message.reply_text("// Сначала выберите персонажа.")
            return
        st_text = text.strip(" '\"«»")
        st_cat = normalize_status_category(waiting_status_type)
        clean_expired_statuses_and_rumors(char)
        if st_text and st_text not in char["changes"].get(st_cat, []):
            char["changes"].setdefault(st_cat, []).append(st_text)
            if st_cat in ["temporary", "rumors"]:
                char.setdefault("status_times", {})[st_text] = time.time()
            elif st_cat == "achievements":
                char.setdefault("achievement_times", {})[st_text] = time.time()
            save_character_object(user_id, char)
            unlocked = check_character_achievements(user_id, char, "status_added", 1)
            save_character_object(user_id, char)
            await update.message.reply_text(f"// Статус добавлен: {st_text}")
            if unlocked:
                await update.message.reply_text(f"// ✨ Достижение: <b>{', '.join(unlocked)}</b>!", parse_mode="HTML")
        else:
            await update.message.reply_text("// Не удалось добавить статус.")
        return

    if context.user_data.get("waiting_status_remove"):
        context.user_data.pop("waiting_status_remove", None)
        st_text = text.strip(" '\"«»")
        char = ACTIVE_CHARACTER.get(user_id)
        if char:
            for cat in ["temporary", "permanent", "achievements", "tragedies", "rumors"]:
                if st_text in char.get("changes", {}).get(cat, []):
                    char["changes"][cat].remove(st_text)
                    save_character_object(user_id, char)
                    await update.message.reply_text(f"// Статус «{st_text}» убран.")
                    return
        await update.message.reply_text(f"// Статус «{st_text}» не найден.")
        return

    match = re.search(r"(?:катя,?\s+выбери\s+персонажа|/выбрать_персонажа)\s+(\d+)", lower)
    if match:
        idx = int(match.group(1)) - 1
        if set_active_character_local(user_id, idx):
            curr_char = ACTIVE_CHARACTER[user_id]
            kb = get_sheet_action_markup(user_id, idx, curr_char, sender_user_id, allow_delete=True)
            await send_long_html(update.message, "// Хорошо. Теперь играем за:\n\n" + format_character_sheet(curr_char), reply_markup=kb)
        else:
            await update.message.reply_text("// Такого персонажа нет.")
        return

    match_del = re.search(r"(?:катя,?\s+удали\s+персонажа|/удалить_персонажа)\s+(\d+)", lower)
    if match_del:
        idx = int(match_del.group(1)) - 1
        chars = get_characters(user_id)
        if 0 <= idx < len(chars):
            c_name = html.escape(str(chars[idx].get("name", "Без имени")))
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("🗑️ Да, удалить навсегда", callback_data=f"del_char:confirm:{idx}:{sender_user_id}")], [InlineKeyboardButton("❌ Нет, оставить", callback_data=f"del_char:cancel:{sender_user_id}")]])
            await update.message.reply_text(f"// ⚠️ Вы точно хотите безвозвратно удалить анкету <b>«{c_name}»</b>?", reply_markup=kb, parse_mode="HTML")
        else:
            await update.message.reply_text("// Неверный номер персонажа.")
        return

    if lower in ["/удалить_персонажа", "катя удали персонажа", "катя, удали персонажа"]:
        chars = get_characters(user_id)
        if not chars:
            await update.message.reply_text("// У вас пока нет персонажей.")
            return
        btns = [[InlineKeyboardButton(f"🗑️ {i}. {c.get('name', 'Без имени')}", callback_data=f"del_char:pick:{i-1}:{sender_user_id}")] for i, c in enumerate(chars, 1)]
        btns.append([InlineKeyboardButton("❌ Отмена", callback_data=f"del_char:cancel:{sender_user_id}")])
        await update.message.reply_text("// Какую анкету удалить?", reply_markup=InlineKeyboardMarkup(btns))
        return

    if context.user_data.get("edit_sheet_step"):
        context.user_data.pop("edit_sheet_step", None)
        if lower in ["отмена", "нет", "отменить", "стоп"]:
            await update.message.reply_text("// Изменение анкеты отменено.")
            return
        active_char = ACTIVE_CHARACTER.get(user_id) or (get_characters(user_id)[0] if get_characters(user_id) else None)
        if not active_char:
            return
        working_msg = await update.message.reply_text("// Вношу исправления... ✒️")
        async with keep_typing(context.bot, chat_id):
            updated_char = await edit_character_sheet_with_ai(active_char, text)
        all_chars = get_characters(user_id)
        c_idx = 0
        for i, c in enumerate(all_chars):
            if c.get("name") == active_char.get("name"):
                all_chars[i] = updated_char
                c_idx = i
                break
        save_characters(user_id, all_chars)
        ACTIVE_CHARACTER[user_id] = updated_char
        sync_char_sheet_to_lore(lore_chat_id, user_id, updated_char)
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=working_msg.message_id)
        except Exception:
            pass
        kb = get_sheet_action_markup(user_id, c_idx, updated_char, sender_user_id, allow_delete=True)
        await send_long_html(update.message, format_character_sheet(updated_char), reply_markup=kb)
        return

    if re.search(r"катя,?\s+измени\s+анкету", lower) or lower in ["/изменить_анкету", "/edit_anketa"]:
        chars = get_characters(user_id)
        if not chars:
            await update.message.reply_text("// Сначала создайте анкету.")
            return
        context.user_data["edit_sheet_step"] = True
        await update.message.reply_text("// Напишите, какие поля анкеты изменить/дополнить (или «отмена»):")
        return

    if any(phrase in lower for phrase in ["моя анкета", "текущий персонаж", "покажи мою анкету"]) or lower in ["катя анкета", "катя, анкета", "анкета", "/анкета", "/anketa"]:
        chars = get_characters(user_id)
        if not chars:
            await update.message.reply_text("// У вас пока нет персонажей (/новая_анкета).")
            return
        c_idx = load_characters().get(user_id + "_active", 0)
        if not isinstance(c_idx, int) or not (0 <= c_idx < len(chars)):
            c_idx = 0
        char = ACTIVE_CHARACTER.get(user_id) or chars[c_idx]
        ACTIVE_CHARACTER[user_id] = char
        kb = get_sheet_action_markup(user_id, c_idx, char, sender_user_id, allow_delete=True)
        await send_long_html(update.message, format_character_sheet(char), reply_markup=kb)
        return

    if lower.startswith("/статистика") or lower.startswith("/stats") or lower.startswith("катя, статистика") or lower.startswith("катя статистика"):
        chars = get_characters(user_id)
        if not chars:
            await update.message.reply_text("// Сначала создайте анкету.")
            return
        active_char = ACTIVE_CHARACTER.get(user_id) or chars[0]
        stats = active_char.get("stats", {})
        duels_history = stats.get("duels_history", [])
        hist_str = "\n".join(f"{i}. <b>{dh.get('opponent')}</b> — <b>{dh.get('result')}</b> ({dh.get('duration')}, {dh.get('ended_at')})" for i, dh in enumerate(duels_history, 1)) or "— (Дуэлей ещё не было)"
        sheet_text = (
            f"<b>⚔️ Дуэльная статистика:</b> {active_char.get('name')}\n"
            f"<b>Всего:</b> {stats.get('duels_conflicts', 0)} | <b>Побед:</b> {stats.get('duels_won', 0)} | <b>Поражений:</b> {stats.get('duels_lost', 0)} | <b>Отмен:</b> {stats.get('duels_cancelled', 0)}\n\n"
            f"<b>📜 История:</b>\n{hist_str}"
        )
        await send_long_html(update.message, f"<blockquote expandable>{sheet_text}</blockquote>")
        return

    # ==========================
    # ПИСЬМА И ГРУППОВЫЕ ПИСЬМА
    # ==========================
    letter_step = context.user_data.get("letter_step")
    if letter_step and lower in ["отмена", "нет", "отменить", "стоп"]:
        context.user_data.pop("letter_step", None)
        context.user_data.pop("letter_query", None)
        context.user_data.pop("letter_char_idx", None)
        context.user_data.pop("letter_npc_char", None)
        for m_id in context.user_data.pop("letter_cleanup_ids", []) + [update.message.message_id]:
            try:
                await context.bot.delete_message(chat_id=chat_id, message_id=m_id)
            except Exception:
                pass
        return

    if letter_step == "npc_details":
        context.user_data.setdefault("letter_cleanup_ids", []).append(update.message.message_id)
        npc_info = text.strip()
        letter_query = context.user_data.pop("letter_query", "").strip()
        npc_char = {"name": npc_info, "title": "НПС", "estate": "НПС", "gender": "—", "age": "—", "personality": f"НПС: {npc_info}"}
        if letter_query:
            context.user_data.pop("letter_step", None)
            working_msg = await update.message.reply_text(f"// Составляю послание от НПС ({npc_info})... ✍️")
            async with keep_typing(context.bot, chat_id):
                answer = await rewrite_letter_command_with_char(letter_query, npc_char)
            for m_id in context.user_data.pop("letter_cleanup_ids", []) + [working_msg.message_id]:
                try:
                    await context.bot.delete_message(chat_id=chat_id, message_id=m_id)
                except Exception:
                    pass
            await context.bot.send_message(chat_id=chat_id, text=answer, parse_mode="HTML")
        else:
            context.user_data["letter_step"] = "content"
            context.user_data["letter_npc_char"] = npc_char
            sent_p = await update.message.reply_text(f"// ✍️ Пишем от НПС (<b>{html.escape(npc_info)}</b>). Отправьте суть и адресата одним сообщением (или «отмена»):", parse_mode="HTML")
            context.user_data.setdefault("letter_cleanup_ids", []).append(sent_p.message_id)
        return

    if letter_step == "content":
        context.user_data.setdefault("letter_cleanup_ids", []).append(update.message.message_id)
        idx = context.user_data.pop("letter_char_idx", 0)
        npc_char = context.user_data.pop("letter_npc_char", None)
        context.user_data.pop("letter_step", None)
        chosen_char = npc_char or (get_characters(user_id)[idx] if 0 <= idx < len(get_characters(user_id)) else None)
        working_msg = await update.message.reply_text("// Перо скрипит по бумаге... ✍️")
        async with keep_typing(context.bot, chat_id):
            answer = await rewrite_letter_command_with_char(text, chosen_char)
        for m_id in context.user_data.pop("letter_cleanup_ids", []) + [working_msg.message_id]:
            try:
                await context.bot.delete_message(chat_id=chat_id, message_id=m_id)
            except Exception:
                pass
        unlocked = []
        if not npc_char and chosen_char:
            unlocked = check_character_achievements(user_id, chosen_char, "letters_written", 1)
            save_character_object(user_id, chosen_char)
        await context.bot.send_message(chat_id=chat_id, text=answer, parse_mode="HTML")
        if unlocked:
            await context.bot.send_message(chat_id=chat_id, text=f"// ✨ Достижение: <b>{', '.join(unlocked)}</b>!", parse_mode="HTML")
        return

    if lower.startswith("/письмо") or lower.startswith("/letter"):
        letter_query = ""
        for pfx in ["/письмо", "/letter"]:
            if lower.startswith(pfx):
                letter_query = text.strip()[len(pfx):].strip()
                break
        try:
            await update.message.delete()
        except Exception:
            pass
        chars = get_characters(user_id)
        context.user_data["letter_query"] = letter_query
        buttons = [[InlineKeyboardButton(f"{i}. {c.get('name')}", callback_data=f"let_char:{i-1}:{sender_user_id}")] for i, c in enumerate(chars, 1)]
        buttons.append([InlineKeyboardButton("🎭 Написать от лица НПС", callback_data=f"let_char:{len(chars)}:{sender_user_id}")])
        buttons.append([InlineKeyboardButton("❌ Отмена", callback_data=f"ev_mode:cancel:{sender_user_id}")])
        sent_q = await context.bot.send_message(chat_id=chat_id, text="// Кто пишет это послание?", reply_markup=InlineKeyboardMarkup(buttons))
        context.user_data["letter_cleanup_ids"] = [sent_q.message_id]
        return

    group_letter_step = context.user_data.get("group_letter_step")
    if group_letter_step and lower in ["отмена", "нет", "отменить", "стоп"]:
        for k in ["group_letter_step", "group_letter_char_idx", "group_letter_npc_char", "group_letter_query"]:
            context.user_data.pop(k, None)
        for m_id in context.user_data.pop("gletter_cleanup_ids", []) + [update.message.message_id]:
            try:
                await context.bot.delete_message(chat_id=chat_id, message_id=m_id)
            except Exception:
                pass
        return

    if group_letter_step == "npc_details":
        context.user_data.setdefault("gletter_cleanup_ids", []).append(update.message.message_id)
        npc_info = text.strip()
        existing_query = context.user_data.get("group_letter_query", "").strip()
        npc_char = {"name": npc_info, "title": "НПС", "estate": "НПС", "gender": "—", "age": "—", "personality": f"НПС: {npc_info}"}
        if existing_query:
            context.user_data.pop("group_letter_step", None)
            context.user_data.pop("group_letter_query", None)
            working_msg = await update.message.reply_text("// Составляю групповые письма... ✍️")
            async with keep_typing(context.bot, chat_id):
                answer = await generate_group_letters_command_with_char(existing_query, npc_char)
            for m_id in context.user_data.pop("gletter_cleanup_ids", []) + [working_msg.message_id]:
                try:
                    await context.bot.delete_message(chat_id=chat_id, message_id=m_id)
                except Exception:
                    pass
            await send_raw_long_message(update.message, answer)
        else:
            context.user_data["group_letter_step"] = "content"
            context.user_data["group_letter_npc_char"] = npc_char
            sent_p = await update.message.reply_text(f"// Пишем от НПС ({npc_info}). Опишите тему, адресатов и одинаковое/разное (или «отмена»):")
            context.user_data.setdefault("gletter_cleanup_ids", []).append(sent_p.message_id)
        return

    if group_letter_step == "content":
        context.user_data.setdefault("gletter_cleanup_ids", []).append(update.message.message_id)
        idx = context.user_data.pop("group_letter_char_idx", 0)
        npc_char = context.user_data.pop("group_letter_npc_char", None)
        context.user_data.pop("group_letter_step", None)
        chosen_char = npc_char or (get_characters(user_id)[idx] if 0 <= idx < len(get_characters(user_id)) else None)
        working_msg = await update.message.reply_text("// Составляю групповые послания... ✍️")
        async with keep_typing(context.bot, chat_id):
            answer = await generate_group_letters_command_with_char(text, chosen_char)
        for m_id in context.user_data.pop("gletter_cleanup_ids", []) + [working_msg.message_id]:
            try:
                await context.bot.delete_message(chat_id=chat_id, message_id=m_id)
            except Exception:
                pass
        await send_raw_long_message(update.message, answer)
        return

    if lower.startswith("/групповое_письмо") or lower.startswith("/гписьмо") or lower.startswith("/gletter"):
        group_query = text.strip().split(" ", 1)[1] if " " in text.strip() else ""
        try:
            await update.message.delete()
        except Exception:
            pass
        chars = get_characters(user_id)
        context.user_data["group_letter_query"] = group_query
        buttons = [[InlineKeyboardButton(f"{i}. {c.get('name')}", callback_data=f"glet_char:{i-1}:{sender_user_id}")] for i, c in enumerate(chars, 1)]
        buttons.append([InlineKeyboardButton("🎭 Написать от лица НПС", callback_data=f"glet_char:{len(chars)}:{sender_user_id}")])
        buttons.append([InlineKeyboardButton("❌ Отмена", callback_data=f"ev_mode:cancel:{sender_user_id}")])
        sent_q = await context.bot.send_message(chat_id=chat_id, text="// Кто пишет эти групповые послания?", reply_markup=InlineKeyboardMarkup(buttons))
        context.user_data["gletter_cleanup_ids"] = [sent_q.message_id]
        return

    # ==========================
    # НОВАЯ АНКЕТА
    # ==========================
    if lower in ["катя новая анкета", "катя, новая анкета", "/новая_анкета", "/new_anketa"]:
        WAITING_CHARACTER[user_id] = True
        msg_prompt = await update.message.reply_text("// Пришлите анкету нового персонажа (Имя, Возраст, Пол, Внешность и т.д.).")
        context.user_data["new_char_msg_ids"] = [update.message.message_id, msg_prompt.message_id]
        return

    if WAITING_CHARACTER.get(user_id):
        async with keep_typing(context.bot, chat_id):
            char = await convert_character_sheet(text)
        ensure_katya_relationship(char, sender_user_id)
        ensure_char_lore_id(user_id, char)
        add_character(user_id, char)
        WAITING_CHARACTER.pop(user_id, None)
        context.user_data.setdefault("new_char_msg_ids", []).append(update.message.message_id)

        missing = find_missing_character_fields(char)
        if missing:
            WAITING_CHARACTER_UPDATE[user_id] = char
            msg_upd = await update.message.reply_text("// Анкета сохранена, но не хватает данных: " + ", ".join(missing) + "\nМожете прислать их следом.")
            context.user_data["new_char_msg_ids"].append(msg_upd.message_id)
        else:
            for m_id in context.user_data.pop("new_char_msg_ids", []):
                try:
                    await context.bot.delete_message(chat_id=chat_id, message_id=m_id)
                except Exception:
                    pass
            await context.bot.send_message(chat_id=chat_id, text=f"<blockquote expandable>Персонаж {html.escape(char.get('name', 'Герой'))} успешно добавлен и готов к светской жизни!</blockquote>", parse_mode="HTML")
            mismatch_reply = await check_rp_identity_mismatch(user_id, char, force_after_creation=True)
            if mismatch_reply:
                await context.bot.send_message(chat_id=chat_id, text=mismatch_reply, parse_mode="HTML")
            await maybe_ask_birthday_after_first_char(update.message, user_id, sender_user_id, chat_id)
        return

    if user_id in WAITING_CHARACTER_UPDATE:
        char = update_character_from_text(WAITING_CHARACTER_UPDATE.pop(user_id), text)
        ensure_katya_relationship(char, sender_user_id)
        chars = get_characters(user_id)
        for i, c in enumerate(chars):
            if c.get("name") == char.get("name"):
                chars[i] = char
                break
        save_characters(user_id, chars)
        context.user_data.setdefault("new_char_msg_ids", []).append(update.message.message_id)
        for m_id in context.user_data.pop("new_char_msg_ids", []):
            try:
                await context.bot.delete_message(chat_id=chat_id, message_id=m_id)
            except Exception:
                pass
        await context.bot.send_message(chat_id=chat_id, text=f"<blockquote expandable>Персонаж {html.escape(char.get('name', 'Герой'))} добавлен.</blockquote>", parse_mode="HTML")
        mismatch_reply = await check_rp_identity_mismatch(user_id, char, force_after_creation=True)
        if mismatch_reply:
            await context.bot.send_message(chat_id=chat_id, text=mismatch_reply, parse_mode="HTML")
        await maybe_ask_birthday_after_first_char(update.message, user_id, sender_user_id, chat_id)
        return

    # ==========================
    # ПАМЯТЬ И ПРАВИЛА
    # ==========================
    if lower in ["катя забудь все", "катя, забудь все", "катя забудь всё", "катя, забудь всё", "/clear"]:
        clear_user_memory(user_id)
        clear_visual_memory(user_id)
        active_char = ACTIVE_CHARACTER.get(user_id)
        unlocked = check_character_achievements(user_id, active_char, "memory_clears", 1)
        save_character_object(user_id, active_char)
        await update.message.reply_text("// Начнем наш личный диалог сначала.")
        if unlocked:
            await update.message.reply_text(f"// ✨ Достижение: <b>{', '.join(unlocked)}</b>!", parse_mode="HTML")
        return

    if lower in ["катя правила", "катя, правила", "/правила", "/rules"]:
        full_rules = RULES + "\n\n--- ПРАВИЛА ОТНОШЕНИЙ ---\n\n" + RELATIONSHIP_RULES
        active_char = ACTIVE_CHARACTER.get(user_id)
        unlocked = check_character_achievements(user_id, active_char, "rules_checked", 1)
        save_character_object(user_id, active_char)
        await send_long_message(update.message, full_rules)
        if unlocked:
            await update.message.reply_text(f"// ✨ Достижение: <b>{', '.join(unlocked)}</b>!", parse_mode="HTML")
        return

    match_rel_punct = re.search(r"(?:катя,?\s+пункт\s+отношений|/пункт_отношений)\s+(\d+)", lower)
    if match_rel_punct:
        rule_text = get_rule_by_number(match_rel_punct.group(1), is_relationship=True)
        active_char = ACTIVE_CHARACTER.get(user_id)
        unlocked = check_character_achievements(user_id, active_char, "rules_checked", 1)
        save_character_object(user_id, active_char)
        await update.message.reply_text(f"<blockquote expandable>{rule_text}</blockquote>" if rule_text else "// Такого пункта нет.", parse_mode="HTML")
        if rule_text and unlocked:
            await update.message.reply_text(f"// ✨ Достижение: <b>{', '.join(unlocked)}</b>!", parse_mode="HTML")
        return

    match_punct = re.search(r"(?:катя,?\s+пункт|/пункт)\s+(\d+)", lower)
    if match_punct:
        rule_text = get_rule_by_number(match_punct.group(1), is_relationship=False)
        active_char = ACTIVE_CHARACTER.get(user_id)
        unlocked = check_character_achievements(user_id, active_char, "rules_checked", 1)
        save_character_object(user_id, active_char)
        await update.message.reply_text(f"<blockquote expandable>{rule_text}</blockquote>" if rule_text else "// Такого пункта нет.", parse_mode="HTML")
        if rule_text and unlocked:
            await update.message.reply_text(f"// ✨ Достижение: <b>{', '.join(unlocked)}</b>!", parse_mode="HTML")
        return

    rule_triggers = ["правил", "пункт", "можно ли", "разрешен", "запрещен", "лимити", "по правилам"]
    if not is_reply_to_other and any(trigger in lower for trigger in rule_triggers):
        rule_check = await analyze_question_for_rule(text)
        if rule_check and rule_check.get("found"):
            found_rule_text = get_rule_by_number(str(rule_check.get("number")), is_relationship=(rule_check.get("type") == "relationship"))
            active_char = ACTIVE_CHARACTER.get(user_id)
            unlocked = check_character_achievements(user_id, active_char, "rules_checked", 1)
            save_character_object(user_id, active_char)
            if found_rule_text:
                await update.message.reply_text(f"<blockquote expandable>{found_rule_text}</blockquote>", parse_mode="HTML")
                if unlocked:
                    await update.message.reply_text(f"// ✨ Достижение: <b>{', '.join(unlocked)}</b>!", parse_mode="HTML")
                return

    # ==========================
    # ОБЫЧНЫЙ ЖИВОЙ ДИАЛОГ С КАТЕЙ
    # ==========================
    active_char = ACTIVE_CHARACTER.get(user_id)
    unlocked_msgs, unlocked_replies, unlocked_night = [], [], []
    if active_char:
        unlocked_msgs = check_character_achievements(user_id, active_char, "messages_to_katya", 1)
        unlocked_replies = check_character_achievements(user_id, active_char, "total_replies", 1)
        if 1 <= get_msk_now().hour < 5:
            unlocked_night = check_character_achievements(user_id, active_char, "night_messages", 1)

    if is_reply_to_other and replied_msg.photo:
        async with get_chat_lock(chat_id):
            async with keep_typing(context.bot, chat_id):
                r_photo = replied_msg.photo[-1]
                r_file = await context.bot.get_file(r_photo.file_id)
                r_img = Image.open(io.BytesIO(await r_file.download_as_bytearray())).convert("RGB")
                r_author = replied_msg.from_user.first_name or "Игрок"
                r_cap = replied_msg.caption or ""
                combined_q = f"[Игрок {first_name} отвечает на фото, которое прислал(а) {r_author} (подпись: «{r_cap}»)]\nВопрос к тебе: {text}"
                answer = await ask_katya_image(r_img, combined_q, user_id, username, from_reply_check=True)

            is_err = answer in {QUOTA_ERROR, NO_KEY_ERROR, REGION_ERROR, SERVER_ERROR, UNKNOWN_ERROR}
            await send_katya_split_reply(update.message, context.bot, chat_id, answer, allow_split=not is_err)
            if chat_id < 0:
                append_group_flood_message(chat_id, f"Екатерина II → {first_name}", answer.replace("|||", " "))
        return

    text_with_context = text
    is_checking_other_post = False
    if is_reply_to_bot and (replied_msg.text or replied_msg.caption):
        raw_reply_text = (replied_msg.text or replied_msg.caption).replace("//", "").strip()
        text_with_context = f"[Это ответ на твою реплику: \"{raw_reply_text}\"]\n\n{text}"
    elif is_reply_to_other and (replied_msg.text or replied_msg.caption):
        r_author_uid = f"{chat_id}:{replied_msg.from_user.id}"
        r_chars = get_characters(r_author_uid)
        r_char_name = (ACTIVE_CHARACTER.get(r_author_uid) or (r_chars[0] if r_chars else {})).get("name") or replied_msg.from_user.first_name or "Игрок"
        raw_reply_text = (replied_msg.text or replied_msg.caption).strip()
        text_with_context = f"[Это ответ на сообщение от {r_char_name}: \"{raw_reply_text}\"]\n\nВопрос/реплика тебе: {text}"
        is_checking_other_post = any(w in lower for w in ["можно", "правил", "не пг", "пг", "мг", "1838", "нормальн", "проверь", "по эпохе", "так делали"])

    mismatch_notice = await check_rp_identity_mismatch(user_id, active_char)
    if mismatch_notice:
        await update.message.reply_text(mismatch_notice, parse_mode="HTML")

    async with get_chat_lock(chat_id):
        async with keep_typing(context.bot, chat_id):
            answer = await ask_katya(text_with_context, user_id, username, check_rules_mode=is_checking_other_post)

        if chat_id < 0:
            sp_name = active_char.get("name", first_name) if active_char else first_name
            append_group_flood_message(chat_id, f"Екатерина II → {sp_name}", answer.replace("|||", " "))
            asyncio.create_task(asyncio.to_thread(save_memory, f"flood:{chat_id}"))

        all_chat_achievements = list(set(unlocked_msgs + unlocked_replies + unlocked_night))
        if active_char:
            clean_expired_statuses_and_rumors(active_char)
            save_character_object(user_id, active_char)

        analysis_res = await analyze_dialogue_for_status_and_relationship(
            text, answer.replace("|||", "\n\n"), user_id, skip_rel_update=is_checking_other_post
        )
        rel_footer = ""
        if isinstance(analysis_res, dict) and analysis_res.get("rel_deltas"):
            rel_footer = format_rel_delta_footer(analysis_res["rel_deltas"])

        is_err = answer in {QUOTA_ERROR, NO_KEY_ERROR, REGION_ERROR, SERVER_ERROR, UNKNOWN_ERROR}
        await send_katya_split_reply(update.message, context.bot, chat_id, answer, allow_split=not is_err, suffix=rel_footer)

    if all_chat_achievements and active_char:
        await update.message.reply_text(f"// ✨ Персонаж получает достижение: <b>{', '.join(all_chat_achievements)}</b>!", parse_mode="HTML")

    reaction_emoji = analysis_res.get("reaction") if isinstance(analysis_res, dict) else None
    if reaction_emoji:
        try:
            await update.message.set_reaction([ReactionTypeEmoji(reaction_emoji)])
        except Exception as e:
            print("Не удалось поставить реакцию:", e)

    status_analysis = analysis_res.get("status") if isinstance(analysis_res, dict) else None
    if status_analysis and status_analysis.get("action") in ["add", "remove"]:
        action = status_analysis["action"]
        st_type = status_analysis.get("type", "temporary")
        st_text = status_analysis.get("status_text", "")
        target_char_name = status_analysis.get("target_character_name", "")

        target_uid, target_display_name = user_id, "вашу анкету"
        if target_char_name:
            t_name_clean = target_char_name.lower().strip()
            for tuid, tc in get_all_active_characters():
                c_name = tc.get("name", "").lower().strip()
                if t_name_clean == c_name or t_name_clean in c_name or c_name in t_name_clean:
                    target_uid = tuid
                    target_display_name = f"анкету персонажа «{tc.get('name')}»"
                    target_char_name = tc.get("name")
                    break

        if st_text:
            proposal = f"// Добавить статус «{st_text}» в {target_display_name}?" if action == "add" else f"// Удалить статус «{st_text}» из {target_display_name}?"
            context.user_data["pending_status"] = {"action": action, "type": st_type, "text": st_text, "target_uid": target_uid, "target_char_name": target_char_name}
            confirm_markup = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Записать", callback_data=f"status_confirm:apply:{sender_user_id}"), InlineKeyboardButton("❌ Отклонить", callback_data=f"status_confirm:cancel:{sender_user_id}")]])
            await update.message.reply_text(proposal, reply_markup=confirm_markup)

    print("Запрос:", text)


# ==========================
# Обработка отредактированных сообщений в группе
# ==========================

async def edited_messages(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.edited_message
    if not msg or not msg.text or not msg.from_user:
        return
    chat_id = msg.chat_id
    if chat_id >= 0:
        return

    text = msg.text
    user_id = f"{chat_id}:{msg.from_user.id}"
    first_name = msg.from_user.first_name or "Гость"

    valid_commands = [
        "/дать_достижение", "/достижение", "/реестр", "/reestr", "/заведение",
        "/закрыть_бизнес", "/close_business", "/создать_бизнес", "/create_business",
        "/дуэль", "/duel", "/дуэль_победа", "/дуэль_поражение", "/дуэль_отмена",
        "/статистика", "/stats", "/письмо", "/letter", "/групповое_письмо", "/гписьмо", "/gletter",
        "/clear", "/правила", "/rules", "/пункт", "/пункт_отношений",
        "/добавить_статус", "/удалить_статус", "/изменить_анкету", "/edit_anketa",
        "/анкета", "/anketa", "/новая_анкета", "/new_anketa",
        "/выбрать_персонажа", "/удалить_персонажа", "/отношения_кати", "/отношение_кати", "/relations",
        "/сбросить_отношения", "/сброс_отношений", "/reset_relations",
        "/событие", "/event", "/чат_газеты", "/редакция", "/gazette_ad",
        "/одобрить", "/отклонить", "/изменить", "/выпуск_газеты",
        "/архив_газет", "/gazette_archive", "/удалить_газету", "/удалить_выпуск",
        "/отношение", "/указание", "/сбросить_отношение", "/сбросить_указание", "/список_отношений", "/директивы",
        "/совет", "/advice", "/добавить_анкету", "/удалить_анкету",
        "/добавить_админа", "/удалить_админа", "/админы",
        "/репорт", "/report", "/дуэль_исход", "/дуэль_сброс",
        "/поиск", "/search", "/арт", "/art", "/нарисуй", "/draw", "/студия", "/studio",
        "/мои_персонажи", "/персонажи", "/my_chars", "/помощь", "/help", "/сброс_теста",
        "/лор", "/lore", "/лор_персонажа", "/сцена", "/что_происходит", "/слухи", "/rumors",
        "/откат_сцены", "/rollback_scene", "/праздник_вкл", "/праздник_выкл", "/мини_событие",
        "/сказать", "/объявить", "/нпс", "/npc", "/нпс_реестр", "/реестр_нпс", "/семья", "/узы",
    ]
    msg_kind, rp_part, flood_part = classify_and_split_group_message(text, valid_commands)

    if msg_kind in ("rp", "mixed") and rp_part:
        rp_char, _ = detect_rp_character_for_user(user_id, rp_part)
        char_label = rp_char.get("name", first_name) if rp_char else first_name
        update_group_rp_message(chat_id, msg.message_id, char_label, rp_part)

    if msg_kind in ("flood", "mixed") and flood_part:
        act_chars = get_characters(user_id)
        act_c = ACTIVE_CHARACTER.get(user_id) or (act_chars[0] if act_chars else None)
        sp_label = act_c.get("name", first_name) if act_c else first_name
        update_group_flood_message(chat_id, msg.message_id, sp_label, flood_part)


# ==========================
# Запуск бота
# ==========================

def main():
    threading.Thread(target=run_health_server, daemon=True).start()
    print("Екатерина запускается...")

    app = (
        Application.builder()
        .token(TELEGRAM_TOKEN)
        .connect_timeout(30.0)
        .read_timeout(60.0)
        .write_timeout(30.0)
        .pool_timeout(30.0)
        .concurrent_updates(True)
        .post_init(post_init)
        .build()
    )

    app.add_error_handler(global_error_handler)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.PHOTO, photos))
    app.add_handler(MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS, welcome_new_member))
    app.add_handler(CallbackQueryHandler(callbacks_handler))
    app.add_handler(MessageHandler(filters.UpdateType.EDITED_MESSAGE & filters.TEXT, edited_messages))
    app.add_handler(MessageHandler(filters.TEXT, messages))

    print("Екатерина запущена!")
    app.run_polling(drop_pending_updates=True, timeout=30, bootstrap_retries=-1)


if __name__ == "__main__":
    main()