import asyncio
import copy
import datetime
import html
import json
import os
import random
import re
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from config import MODEL_SMART, MODEL_LITE, OWNER_ID, ROLE_OWNER_ID
from memory import (
    supabase,
    USER_MEMORY,
    get_memory,
    save_memory,
    sync_user_to_db,
)
from characters import (
    load_characters,
    get_characters,
    save_characters,
    add_character,
    remove_character,
    set_active_character,
)
from ai_helpers import generate_gemini_text_safe, parse_json_from_gemini

# ==========================
# Время МСК и общие константы
# ==========================

RP_MEMORY_LIMIT = 35       # Порог сжатия ролки
RP_KEEP_RECENT = 10        # Сколько свежих РП-постов оставлять
FLOOD_MEMORY_LIMIT = 60    # Порог сжатия флуда
FLOOD_KEEP_RECENT = 25     # Сколько свежих сообщений флуда оставлять (больше, чем ролки)

DUEL_CONFIRM_TIMEOUT_SEC = 3600  # 1 час тишины до авто-отмены неактивного вызова

# Временные буферы в оперативке
RECENT_UNMATCHED_RP = {}   # user_key -> list of {"text": str, "ts": float}
MISMATCH_NOTIFIED = set()  # user_key, которым уже уточнили несовпадение роли
SCENE_SUMMARY_CACHE = {}   # chat_id -> {"marker": str, "text": str}
PENDING_AUTO_DUELS = {}    # duel_req_id -> dict
PENDING_ROLLBACKS = {}     # rb_id -> dict

_LORE_KV_CACHE = {}


def _get_msk_now():
    return datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=3)))


def _today_tag():
    return _get_msk_now().strftime("%d.%m.1838")


def _new_id(prefix):
    return f"{prefix}_{int(time.time() * 1000)}_{random.randint(100, 999)}"


# ==========================
# Хранилище в Supabase (bot_kv)
# ==========================

def lore_kv_load(key, default_factory):
    if key in _LORE_KV_CACHE:
        return copy.deepcopy(_LORE_KV_CACHE[key])
    if supabase:
        try:
            res = supabase.table("bot_kv").select("data").eq("key", key).execute()
            if res.data and len(res.data) > 0:
                val = res.data[0].get("data")
                _LORE_KV_CACHE[key] = val
                return copy.deepcopy(val)
        except Exception as e:
            print(f"[lore_system] Ошибка загрузки {key}:", e)
    val = default_factory()
    _LORE_KV_CACHE[key] = copy.deepcopy(val)
    return val


def lore_kv_save(key, data):
    _LORE_KV_CACHE[key] = copy.deepcopy(data)
    if supabase:
        try:
            supabase.table("bot_kv").upsert({"key": key, "data": data}).execute()
        except Exception as e:
            print(f"[lore_system] Ошибка сохранения {key}:", e)


def resolve_lore_chat_id(current_chat_id, gazette_chat_id=None):
    """Связывает ЛС и группу: в ЛС (chat_id > 0) открывается лор главного ролевого чата."""
    if current_chat_id < 0:
        return int(current_chat_id)
    if gazette_chat_id:
        return int(gazette_chat_id)
    return int(current_chat_id)


# ==========================
# Общий лор ролевой (world_lore)
# ==========================

def _default_world_lore():
    return {
        "chronicle": [],       # Хроника ролевой
        "grand_major": [],     # Грандиозные -> Масштабные события
        "grand_balls": [],     # Грандиозные -> Балы
        "grand_scandals": [],  # Грандиозные -> Скандалы
        "rumors": [],          # Столичные новости и слухи
        "canon": [],           # Общий канон 1838 (из lore.txt + дополнения)
        "canon_initialized": False,
        "holiday_enabled": True,
        "last_holiday_date": "",
        "holiday_history": [],
    }


def load_world_lore(chat_id):
    key = f"world_lore:{chat_id}"
    data = lore_kv_load(key, _default_world_lore)
    if not isinstance(data, dict):
        data = _default_world_lore()
    for k, v in _default_world_lore().items():
        data.setdefault(k, copy.deepcopy(v))
    return data


def save_world_lore(chat_id, data):
    lore_kv_save(f"world_lore:{chat_id}", data)


async def ensure_canon_initialized(chat_id, raw_lore_txt):
    """
    Берёт ваш файл lore.txt и один раз красиво структурирует его в раздел 'canon'
    через MODEL_SMART (со страховкой на MODEL_LITE), ничего не выдумывая.
    """
    wl = load_world_lore(chat_id)
    if wl.get("canon_initialized") and wl.get("canon"):
        return wl

    if not raw_lore_txt or not raw_lore_txt.strip():
        wl["canon_initialized"] = True
        save_world_lore(chat_id, wl)
        return wl

    prompt = f"""
У нас есть исходный файл с лором ролевой «Петербург 1838 года»:
\"\"\"
{raw_lore_txt[:9000]}
\"\"\"

Твоя задача — красиво визуально оформить и разбить этот текст на 3–6 логичных, понятных разделов на русском языке для игроков.
СТРОГИЕ ПРАВИЛА:
1. НИЧЕГО НЕ ВЫДУМЫВАЙ от себя! Сохрани все факты, названия и правила из исходного текста, только сделай подачу красивой, структурированной и атмосферной.
2. Можно использовать аккуратные списки (•) и <b>жирные акценты</b> (без тегов <p>, <br>, <h1>, <div>).
3. Верни СТРОГО JSON-массив объектов:
[
  {{"title": "Название раздела", "text": "Красивый оформленный текст раздела"}}
]
"""
    raw, err = await generate_gemini_text_safe(prompt, model_name=MODEL_SMART, fallback_to_lite=True)
    parsed = parse_json_from_gemini(raw) if raw and not err else None

    entries = []
    if isinstance(parsed, list):
        for item in parsed:
            if isinstance(item, dict) and item.get("text"):
                entries.append({
                    "id": _new_id("cn"),
                    "title": str(item.get("title") or "Устои 1838 года").strip()[:80],
                    "text": str(item.get("text")).strip()
                })

    # Фолбэк, если парсинг не удался — аккуратно режем сам lore.txt по абзацам
    if not entries:
        chunks = [c.strip() for c in raw_lore_txt.split("\n\n") if c.strip()]
        buf = ""
        part_num = 1
        for ch in chunks:
            if len(buf) + len(ch) > 1500 and buf:
                entries.append({"id": _new_id("cn"), "title": f"Канон 1838 (часть {part_num})", "text": buf.strip()})
                part_num += 1
                buf = ch
            else:
                buf = (buf + "\n\n" + ch) if buf else ch
        if buf:
            entries.append({"id": _new_id("cn"), "title": f"Канон 1838 (часть {part_num})", "text": buf.strip()})

    wl["canon"] = entries
    wl["canon_initialized"] = True
    save_world_lore(chat_id, wl)
    return wl


def add_world_lore_entry(chat_id, section, text_val, date_str=None, title=None):
    wl = load_world_lore(chat_id)
    if section not in ("chronicle", "grand_major", "grand_balls", "grand_scandals", "rumors", "canon"):
        section = "chronicle"
    entry = {
        "id": _new_id("wl"),
        "date": date_str or _today_tag(),
        "text": text_val.strip(),
    }
    if section == "canon":
        entry["title"] = (title or f"Дополнение от {entry['date']}").strip()
    # Избегаем точных дубликатов подряд
    existing = wl[section]
    if existing and existing[-1].get("text", "").strip().lower() == entry["text"].lower():
        return wl
    existing.append(entry)
    # Ограничиваем слишком длинные архивы новостей/хроники без потери последних
    if section == "rumors" and len(existing) > 40:
        wl[section] = existing[-40:]
    elif section == "chronicle" and len(existing) > 60:
        wl[section] = existing[-60:]
    save_world_lore(chat_id, wl)
    return wl


def get_world_lore_for_prompt(chat_id, include_canon=False):
    """Краткая выжимка живого лора мира для промптов Кати и Газеты."""
    wl = load_world_lore(chat_id)
    lines = []
    if wl["grand_major"]:
        lines.append("Масштабные события ролевой:\n" + "\n".join(f"• [{e.get('date')}] {e['text']}" for e in wl["grand_major"][-6:]))
    if wl["grand_balls"]:
        lines.append("Недавние балы:\n" + "\n".join(f"• [{e.get('date')}] {e['text']}" for e in wl["grand_balls"][-4:]))
    if wl["grand_scandals"]:
        lines.append("Громкие скандалы:\n" + "\n".join(f"• [{e.get('date')}] {e['text']}" for e in wl["grand_scandals"][-5:]))
    if wl["chronicle"]:
        lines.append("Хроника ролевой:\n" + "\n".join(f"• [{e.get('date')}] {e['text']}" for e in wl["chronicle"][-8:]))
    if wl["rumors"]:
        lines.append("Столичные новости и слухи:\n" + "\n".join(f"• [{e.get('date')}] {e['text']}" for e in wl["rumors"][-5:]))
    if include_canon and wl["canon"]:
        lines.append("Канон мира 1838:\n" + "\n".join(f"• {e.get('title', '')}: {e['text'][:400]}" for e in wl["canon"][:6]))
    return "\n\n".join(lines) if lines else "В живой хронике ролевой пока ещё пусто."


# ==========================
# Лор персонажей и Карточки отношений (char_lore)
# ==========================

def _default_char_lore():
    return {
        "characters": {},   # lore_id -> dict
        "relations": {},    # "idA::idB" -> dict
    }


def load_char_lore_db(chat_id):
    key = f"char_lore:{chat_id}"
    db = lore_kv_load(key, _default_char_lore)
    if not isinstance(db, dict):
        db = _default_char_lore()
    db.setdefault("characters", {})
    db.setdefault("relations", {})
    return db


def save_char_lore_db(chat_id, db):
    lore_kv_save(f"char_lore:{chat_id}", db)


def ensure_char_lore_id(user_id, char_obj):
    """Гарантирует постоянный lore_id у анкеты персонажа (сохраняется даже при переносе)."""
    if not char_obj:
        return None
    if char_obj.get("lore_id"):
        return char_obj["lore_id"]
    lid = _new_id("ch")
    char_obj["lore_id"] = lid
    chars = get_characters(user_id)
    changed = False
    for i, c in enumerate(chars):
        if c.get("name") == char_obj.get("name") and not c.get("lore_id"):
            c["lore_id"] = lid
            chars[i] = c
            changed = True
            break
    if changed:
        save_characters(user_id, chars)
    return lid


def _default_character_lore_entry(char_obj, owner_uid):
    return {
        "lore_id": char_obj.get("lore_id"),
        "owner_uid": owner_uid,
        "name": char_obj.get("name", "Безымянный"),
        "history": "",          # Общая история (биография, чин/состояние, привычки)
        "childhood": "",        # Детство
        "wounds": [],           # Активные раны/болезни [{"id", "title", "severity", "chronic", "created_at", "heal_at", "notes"}]
        "health_archive": [],   # Архив перенесённых болезней и заживших ран
        "duels_lore": "",       # Летопись дуэлей
        "reputation": {
            "appearance": "",
            "family": "",
            "status": "",
            "behavior": "",
            "summary": "",
        },
        "wealth_label": "",     # Достаток и влияние (кэш)
        "initialized": False,
    }


def _pair_key(lore_id_1, lore_id_2):
    a, b = sorted([str(lore_id_1), str(lore_id_2)])
    return f"{a}::{b}"


def get_or_create_char_lore_entry(chat_id, user_id, char_obj):
    lid = ensure_char_lore_id(user_id, char_obj)
    db = load_char_lore_db(chat_id)
    entry = db["characters"].get(lid)
    if not entry:
        entry = _default_character_lore_entry(char_obj, user_id)
        db["characters"][lid] = entry
        save_char_lore_db(chat_id, db)
    else:
        changed = False
        if entry.get("owner_uid") != user_id:
            entry["owner_uid"] = user_id
            changed = True
        if entry.get("name") != char_obj.get("name"):
            entry["name"] = char_obj.get("name", "Безымянный")
            changed = True
        for k, v in _default_character_lore_entry(char_obj, user_id).items():
            if k not in entry:
                entry[k] = copy.deepcopy(v)
                changed = True
        if changed:
            db["characters"][lid] = entry
            save_char_lore_db(chat_id, db)
    return entry


def process_wounds_healing(chat_id, user_id, char_obj):
    """Автоматически заживляет раны, чей срок вышел, и переносит их в историю болезней."""
    entry = get_or_create_char_lore_entry(chat_id, user_id, char_obj)
    wounds = entry.get("wounds", [])
    if not wounds:
        return entry, []

    now = time.time()
    still_active = []
    healed_titles = []
    changed = False

    for w in wounds:
        is_chronic = bool(w.get("chronic"))
        heal_at = w.get("heal_at")
        if not is_chronic and heal_at and now >= heal_at:
            healed_titles.append(w.get("title", "Ранение"))
            entry.setdefault("health_archive", []).append(
                f"[{_today_tag()}] Зажило: {w.get('title', 'Ранение')} ({w.get('severity', 'травма')})"
            )
            # Снимаем совпадающий временный статус из анкеты
            temp_list = char_obj.get("changes", {}).get("temporary", [])
            if w.get("title") in temp_list:
                temp_list.remove(w["title"])
            changed = True
        else:
            still_active.append(w)

    if changed:
        entry["wounds"] = still_active
        entry["health_archive"] = entry.get("health_archive", [])[-25:]
        db = load_char_lore_db(chat_id)
        db["characters"][entry["lore_id"]] = entry
        save_char_lore_db(chat_id, db)
        chars = get_characters(user_id)
        for i, c in enumerate(chars):
            if c.get("lore_id") == entry["lore_id"] or c.get("name") == char_obj.get("name"):
                chars[i] = char_obj
                break
        save_characters(user_id, chars)

    return entry, healed_titles


async def assess_and_add_wound(chat_id, user_id, char_obj, wound_text, context_note=""):
    """
    Катя сама (на MODEL_LITE) оценивает тяжесть ранения/болезни, средний срок заживления
    и добавляет новую травму или обновляет существующую при осложнении.
    """
    entry, _ = process_wounds_healing(chat_id, user_id, char_obj)
    existing_wounds = entry.get("wounds", [])
    existing_json = json.dumps(
        [{"id": w["id"], "title": w["title"], "severity": w["severity"], "chronic": w.get("chronic", False)} for w in existing_wounds],
        ensure_ascii=False
    )

    prompt = f"""
Ты — опытный петербургский лейб-медик 1838 года при дворе Екатерины II.
Персонаж: {char_obj.get('name')}
Новое событие/сообщение о здоровье или ране: "{wound_text}"
Контекст: "{context_note}"
Текущие активные раны/болезни: {existing_json}

ЗАДАЧА:
1. Определи:
   - action = "add" (новая рана или болезнь),
   - action = "update" (осложнение/ухудшение/продление КОНКРЕТНОЙ существующей раны — укажи её target_id),
   - action = "heal" (вылечили конкретную рану — укажи target_id).
2. Оцени тяжесть ("лёгкая", "средняя", "тяжёлая", "хроническая") и реалистичный средний срок заживления в днях (`days`):
   - царапина/синяк/лёгкий порез -> 1–2 дня
   - пулевое касательное/вывих/простуда -> 3–4 дня
   - глубокая рана/перелом/лихорадка -> 5–7 дней
   - врождённое/хроническое/неизлечимое -> chronic: true, days: 0
3. Сформулируй красивое краткое название по-русски (`title`) и пояснение (`notes`, 1 фраза, ничего не додумывая сверх фактов).

Ответь СТРОГО JSON:
{{
  "action": "add",
  "target_id": "",
  "title": "Огнестрельная рана левого плеча",
  "severity": "средняя",
  "chronic": false,
  "days": 4,
  "notes": "Получена на дуэли, требуется покой и перевязки."
}}
"""
    raw, err = await generate_gemini_text_safe(prompt, model_name=MODEL_LITE, fallback_to_lite=False)
    data = parse_json_from_gemini(raw) if raw and not err else None

    if not isinstance(data, dict):
        data = {
            "action": "add",
            "target_id": "",
            "title": wound_text[:80],
            "severity": "средняя",
            "chronic": False,
            "days": 3,
            "notes": ""
        }

    act = str(data.get("action", "add")).lower()
    target_id = str(data.get("target_id", "")).strip()
    title = str(data.get("title") or wound_text)[:90].strip()
    severity = str(data.get("severity") or "средняя").strip()
    chronic = bool(data.get("chronic", False))
    days = int(data.get("days") or (0 if chronic else 3))
    days = max(0, min(14, days))
    notes = str(data.get("notes") or "").strip()

    now = time.time()
    db = load_char_lore_db(chat_id)
    entry = db["characters"].get(entry["lore_id"], entry)
    wounds = entry.setdefault("wounds", [])

    if act == "heal" and target_id:
        for i, w in enumerate(wounds):
            if w.get("id") == target_id:
                healed = wounds.pop(i)
                entry.setdefault("health_archive", []).append(
                    f"[{_today_tag()}] Излечено: {healed.get('title')}"
                )
                break
    elif act == "update" and target_id:
        updated = False
        for w in wounds:
            if w.get("id") == target_id:
                w["title"] = title
                w["severity"] = severity
                w["chronic"] = chronic
                w["heal_at"] = None if chronic else (now + days * 86400)
                if notes:
                    w["notes"] = notes
                updated = True
                break
        if not updated:
            act = "add"

    if act == "add":
        wounds.append({
            "id": _new_id("wnd"),
            "title": title,
            "severity": severity,
            "chronic": chronic,
            "created_at": now,
            "heal_at": None if chronic else (now + max(1, days) * 86400),
            "notes": notes,
        })

    db["characters"][entry["lore_id"]] = entry
    save_char_lore_db(chat_id, db)
    return entry, title, severity, days, chronic


async def initialize_character_lore_from_sheet(chat_id, user_id, char_obj, businesses_list=None):
    """
    При первом открытии карточки лора красиво структурирует данные ИЗ АНКЕТЫ на русском (MODEL_LITE),
    не выдумывая того, чего в анкете нет.
    """
    entry = get_or_create_char_lore_entry(chat_id, user_id, char_obj)
    if entry.get("initialized"):
        return entry

    sheet_compact = {
        "name": char_obj.get("name", "—"),
        "age": char_obj.get("age", "—"),
        "gender": char_obj.get("gender", "—"),
        "title": char_obj.get("title", "—"),
        "estate": char_obj.get("estate", "—"),
        "nationality": char_obj.get("nationality", "—"),
        "family": char_obj.get("family", "—"),
        "occupation": char_obj.get("occupation", "—"),
        "appearance": char_obj.get("appearance", "—"),
        "personality": char_obj.get("personality", "—"),
        "history": char_obj.get("history", "—"),
        "likes": char_obj.get("likes", "—"),
        "dislikes": char_obj.get("dislikes", "—"),
        "allergies": char_obj.get("allergies", "—"),
        "phobias": char_obj.get("phobias", "—"),
        "skills_hobbies": char_obj.get("skills_hobbies", "—"),
        "connections": char_obj.get("connections", "—"),
        "changes": char_obj.get("changes", {}),
    }

    prompt = f"""
Ты — хронист петербургского двора 1838 года. На основе анкеты персонажа составь красивый, структурированный лор НА РУССКОМ ЯЗЫКЕ.
Анкета:
{json.dumps(sheet_compact, ensure_ascii=False)}

СТРОГИЕ ПРАВИЛА:
1. НИЧЕГО НЕ ПРИДУМЫВАЙ ОТ СЕБЯ! Опирайся только на факты из анкеты.
2. Если в анкете нет данных о детстве — в поле "childhood" напиши честно: "О детстве персонажа пока ничего не известно."
3. В "history" включи общую биографию, положение/чин/занятие, привычки и повадки (если указаны в анкете).
4. В "reputation" опиши, какое впечатление персонаж производит в свете по внешности, семье, статусу и поведению (если о чём-то нет сведений — честно укажи).
5. В "wealth_label" оцени достаток и влияние короткой фразой из 2–4 слов (например: "Знатный и обеспеченный", "Скромный достаток", "Уточняется").
6. В "health_notes" перенеси аллергии/фобии/хронические недуги из анкеты, если они указаны (иначе "").

Ответь СТРОГО чистым JSON:
{{
  "history": "текст общей истории (2-5 предложений)",
  "childhood": "текст о детстве или 'О детстве персонажа пока ничего не известно.'",
  "health_notes": "кратко про аллергии/недуги из анкеты или ''",
  "rep_appearance": "что думают о внешности",
  "rep_family": "что думают о семье",
  "rep_status": "что думают о статусе/чине",
  "rep_behavior": "что думают о поведении и характере",
  "wealth_label": "короткая оценка достатка и влияния"
}}
"""
    raw, err = await generate_gemini_text_safe(prompt, model_name=MODEL_LITE, fallback_to_lite=False)
    data = parse_json_from_gemini(raw) if raw and not err else None

    if isinstance(data, dict):
        if not entry["history"]:
            entry["history"] = str(data.get("history") or char_obj.get("history") or "О прошлом этого героя пока известно немного.").strip()
        if not entry["childhood"]:
            entry["childhood"] = str(data.get("childhood") or "О детстве персонажа пока ничего не известно.").strip()
        hn = str(data.get("health_notes") or "").strip()
        if hn and hn not in entry.get("health_archive", []):
            entry.setdefault("health_archive", []).append(f"Из анкеты: {hn}")
        rep = entry["reputation"]
        rep["appearance"] = rep["appearance"] or str(data.get("rep_appearance") or "Сведения уточняются.").strip()
        rep["family"] = rep["family"] or str(data.get("rep_family") or "Сведения уточняются.").strip()
        rep["status"] = rep["status"] or str(data.get("rep_status") or "Сведения уточняются.").strip()
        rep["behavior"] = rep["behavior"] or str(data.get("rep_behavior") or "Сведения уточняются.").strip()
        if not entry["wealth_label"]:
            entry["wealth_label"] = str(data.get("wealth_label") or char_obj.get("estate") or "Средний достаток").strip()
    else:
        if not entry["history"]:
            h_raw = char_obj.get("history")
            entry["history"] = h_raw if h_raw and h_raw != "—" else "О прошлом этого героя пока известно немного."
        if not entry["childhood"]:
            entry["childhood"] = "О детстве персонажа пока ничего не известно."
        if not entry["wealth_label"]:
            entry["wealth_label"] = str(char_obj.get("estate") or "Не определено")

    entry["initialized"] = True
    db = load_char_lore_db(chat_id)
    db["characters"][entry["lore_id"]] = entry
    save_char_lore_db(chat_id, db)
    return entry


def _find_char_in_chat(chat_id, name_query):
    """Ищет персонажей в чате по имени/части имени. Возвращает список (uid, char_obj)."""
    all_db = load_characters()
    prefix = f"{chat_id}:"
    q = name_query.lower().strip("«»\"'.,!? ")
    if not q:
        return []

    exact = []
    partial = []
    for uid, chars in all_db.items():
        if uid.endswith("_active") or not uid.startswith(prefix) or not chars:
            continue
        for c in chars:
            cname = str(c.get("name", "")).strip()
            clow = cname.lower()
            if not clow:
                continue
            if clow == q:
                exact.append((uid, c))
            else:
                parts = [p.strip(".,!?«»\"'") for p in clow.split() if len(p) >= 2]
                if q in parts or q in clow or any(q.startswith(p) and len(p) >= 3 for p in parts):
                    partial.append((uid, c))

    return exact if exact else partial


def compute_char_metrics(chat_id, user_id, char_obj, entry, businesses_list=None):
    """Вычисляет 4 показателя в шапке Лора (без Фавора Императрицы)."""
    # 1. Светская репутация
    rumors_cnt = len(char_obj.get("changes", {}).get("rumors", []))
    rep_sum = entry.get("reputation", {}).get("summary", "").strip()
    if rep_sum:
        rep_metric = rep_sum[:55]
    elif rumors_cnt >= 3:
        rep_metric = f"В центре сплетен (слухов: {rumors_cnt})"
    elif rumors_cnt > 0:
        rep_metric = f"На устах у света (слухов: {rumors_cnt})"
    else:
        rep_metric = "Спокойная репутация"

    # 2. Дуэльная слава
    stats = char_obj.get("stats", {})
    won = stats.get("duels_won", 0)
    lost = stats.get("duels_lost", 0)
    total_d = won + lost
    if total_d == 0:
        duel_metric = "У барьера ещё не бывал(а)"
    elif won >= 3 and won > lost:
        duel_metric = f"Гроза барьера ({won} побед / {lost} пораж.)"
    else:
        duel_metric = f"{won} побед / {lost} поражений"

    # 3. Физическое состояние
    wounds = entry.get("wounds", [])
    if not wounds:
        health_metric = "Здоров(а)"
    else:
        sevs = [w.get("severity", "").lower() for w in wounds]
        if any("тяж" in s for s in sevs):
            health_metric = f"Тяжело ранен(а) ({len(wounds)})"
        elif any("хрон" in s for s in sevs):
            health_metric = f"Хронический недуг ({len(wounds)})"
        elif any("сред" in s for s in sevs):
            health_metric = f"Ранен(а) / нездоров(а) ({len(wounds)})"
        else:
            health_metric = f"Лёгкая травма ({len(wounds)})"

    # 4. Достаток и влияние
    biz_cnt = 0
    if businesses_list:
        cname = char_obj.get("name", "")
        biz_cnt = sum(1 for b in businesses_list if b.get("owner_name") == cname)
    base_w = entry.get("wealth_label") or char_obj.get("estate") or "Уточняется"
    if biz_cnt > 0:
        wealth_metric = f"{base_w} (заведений: {biz_cnt})"
    else:
        wealth_metric = base_w

    return rep_metric, duel_metric, health_metric, wealth_metric


# ==========================
# Мнение Кати о ролевом персонаже (живая отсебятина + советы)
# ==========================

async def get_katya_character_opinion_text(char_obj, tg_user_id=None, force_refresh=False):
    """
    Возвращает живое, характерное мнение Кати о ролевом персонаже:
    короткая оценка («Фе, какой мерзкий тип...» / «Милая дама»), что нравилось,
    что не нравилось и иногда совет, как ей понравиться. Кэшируется.
    """
    rel = char_obj.get("katya_relationship", {})
    aff = rel.get("affection", 0)
    resp = rel.get("respect", 0)
    tr = rel.get("trust", 0)
    gr = rel.get("grudge", 0)
    sig = f"{aff}|{resp}|{tr}|{gr}|{len(rel.get('memories', []))}"

    cached = rel.get("katya_opinion_cache")
    if not force_refresh and isinstance(cached, dict) and cached.get("sig") == sig and cached.get("text"):
        return cached["text"]

    prompt = f"""
Ты — императрица Екатерина II (Петербург 1838 года).
Оцени ролевого персонажа от первого лица — живым, ярким, чуть язвительным или благосклонным языком (как личная заметка о герое).

Персонаж: {char_obj.get('name', 'Безымянный')} ({char_obj.get('title', '—')}, {char_obj.get('estate', '—')})
Характер из анкеты: {char_obj.get('personality', '—')}
Шкалы отношения к нему: Симпатия {aff}, Уважение {resp}, Доверие {tr}, Обида {gr}
Подмеченные черты: {', '.join(rel.get('traits', [])) or 'пока присматриваюсь'}
Впечатление: {rel.get('impression', '')}
Памятные эпизоды: {'; '.join(rel.get('memories', [])[-4:]) or 'особых эпизодов ещё не было'}

НАПИШИ КОРОТКО (4-6 строк) ПО СТРУКТУРЕ:
1. Короткая живая оценка с ходу (например: «Фе, какой несносный тип…», «Прелестная и остроумная особа!», «Любопытный, но себе на уме господин…»).
2. <b>Что понравилось:</b> (1 фраза).
3. <b>Что не нравится / раздражает:</b> (1 фраза, честно и с царской иронией).
4. <b>Совет от Императрицы:</b> (1 короткий совет, как этому герою завоевать или удержать твоё расположение).

Пиши на русском, можно с лёгкой отсебятиной в образе Екатерины II. Без markdown-звёздочек **, используй только HTML-теги <b> и <i>.
"""
    ans, err = await generate_gemini_text_safe(prompt, model_name=MODEL_LITE, fallback_to_lite=False)
    if err or not ans:
        ans = (
            f"<i>«Присматриваюсь я к вам, душа моя…»</i>\n\n"
            f"<b>Что понравилось:</b> Пока не было случая в полной мере оценить ваши таланты.\n"
            f"<b>Что не нравится:</b> Излишняя скрытность при дворе.\n"
            f"<b>Совет от Императрицы:</b> Заглядывайте ко мне на беседу почаще и проявляйте блеск ума!"
        )
    ans = re.sub(r'\*\*(.+?)\*\*', r'<b>\1</b>', ans).strip()
    rel["katya_opinion_cache"] = {"sig": sig, "text": ans}
    char_obj["katya_relationship"] = rel
    return ans


# ==========================
# Классификация: Ролка vs Флуд (смайлики НЕ отправляют в флуд!)
# ==========================

_FLOOD_SLANG_WORDS = {
    "ахах", "ахаха", "хаха", "лол", "кек", "хз", "спс", "пж", "пжлст", "кст", "кста",
    "щас", "пон", "жиза", "бро", "чел", "мб", "норм", "имхо", "крч", "ок", "оки", "го ",
    "ладн", "лан", "блин", "офтоп", "оффтоп", "админ", "мут", "варн", "кик", "пинг", "реп",
    "бот ", "лагает", "дискорд", "тг", "вк ", "рандом", "крч", "хз", "ор ", "ору"
}


def classify_and_split_group_message(text, valid_commands):
    """
    Возвращает кортеж: (msg_kind, rp_text, flood_text)
    msg_kind: "command" | "flood" | "rp" | "mixed"
    - Смайлики в РП-посте НЕ делают его флудом.
    - Одиночный слеш `/` (не команда бота) считается флудом (ошибкой набора `//`).
    - Офтопный хвост/начало (`// ...` или `(( ... ))`) отрезается в flood_text, а сам пост идёт в rp_text.
    """
    raw = (text or "").strip()
    if not raw:
        return "flood", "", ""

    low = raw.lower()

    # 1. Настоящие команды бота (не пишем их в историю диалогов)
    if any(low.startswith(cmd) for cmd in valid_commands) or low.startswith("/start"):
        return "command", "", ""

    # 2. Одиночный слеш, но не команда (например: "/ ой, забыл вторую палку" или "/привет")
    if low.startswith("/") and not low.startswith("//"):
        return "flood", "", raw

    # 3. Явные маркеры оффтопа/флуда в начале
    if low.startswith(("//", "((", "))", "!", "*офф*", "[офф]", "(офф", "офф:", "оффтоп")):
        return "flood", "", raw

    # 4. Проверка смешанного поста (РП + приписка `// ...` или `(( ... ))` в конце/начале строки)
    lines = raw.split("\n")
    rp_lines = []
    flood_lines = []
    for ln in lines:
        ln_s = ln.strip()
        ln_low = ln_s.lower()
        if ln_low.startswith(("//", "((", "))", "*офф*", "[офф]", "(офф")):
            flood_lines.append(ln_s)
        else:
            rp_lines.append(ln)

    # Проверяем инлайн-хвост `(( ... ))` в самом конце поста
    if not flood_lines:
        m_tail = re.search(r'(?:\s+|^)(\(\([^)]+\)\)|//[^\n]+)\s*$', raw)
        if m_tail and len(raw[:m_tail.start()].strip()) >= 35:
            rp_body = raw[:m_tail.start()].strip()
            off_tail = m_tail.group(1).strip()
            return "mixed", rp_body, off_tail

    if flood_lines and rp_lines:
        rp_body = "\n".join(rp_lines).strip()
        off_body = "\n".join(flood_lines).strip()
        if len(rp_body) >= 25:
            return "mixed", rp_body, off_body
        return "flood", "", raw

    # 5. Признаки ролевого поста (звёздочки действий, тире диалога, литературная длина)
    has_actions = bool(re.search(r'\*{1,2}[^*\n]{2,}\*{1,2}', raw)) and not low.startswith("*офф*")
    has_dash_speech = bool(re.search(r'(?m)^\s*[—–-]\s+\S+', raw))
    has_links = ("http://" in low or "https://" in low or "t.me/" in low)
    has_slang = any(w in low for w in _FLOOD_SLANG_WORDS)

    if has_links:
        return "flood", "", raw

    if has_actions or has_dash_speech:
        if len(raw) < 70 and has_slang:
            return "flood", "", raw
        return "rp", raw, ""

    # Без звёздочек и тире:
    if has_slang and len(raw) < 150:
        return "flood", "", raw

    if len(raw) >= 130:
        return "rp", raw, ""

    return "flood", "", raw


def detect_rp_character_for_user(user_id, rp_text):
    """
    Определяет, за кого из своих персонажей игрок написал РП-пост:
    - проверяет имена/фамилии всех его персонажей в посте;
    - если ни одно не совпало или персонажей нет — возвращает (active_or_None, matched_explicitly: bool).
    """
    chars = get_characters(user_id)
    if not chars:
        return None, False

    t_low = rp_text.lower()
    matched = []
    for c in chars:
        cname = str(c.get("name", "")).strip()
        if not cname:
            continue
        for part in cname.split():
            p = part.lower().strip(".,!?«»\"'")
            if len(p) < 3:
                continue
            stem = p[:-2] if len(p) >= 7 else (p[:-1] if len(p) >= 5 else p)
            if re.search(rf'\b{re.escape(stem)}[а-яё]*\b', t_low):
                matched.append(c)
                break

    if len(matched) == 1:
        return matched[0], True
    if len(matched) > 1:
        # Берём первого упомянутого, но помечаем, что он явно в посте
        return matched[0], True

    db = load_characters()
    act_idx = db.get(user_id + "_active", 0)
    if not isinstance(act_idx, int) or not (0 <= act_idx < len(chars)):
        act_idx = 0
    return chars[act_idx], False


# ==========================
# Проверка несовпадения анкеты и РП-поста (MODEL_LITE)
# ==========================

def record_unmatched_rp_post(user_id, rp_text, tg_name):
    """Сохраняет последний РП-пост игрока для проверки при диалоге или создании анкеты."""
    lst = RECENT_UNMATCHED_RP.setdefault(user_id, [])
    lst.append({"text": rp_text[:500], "ts": time.time(), "tg_name": tg_name})
    if len(lst) > 3:
        RECENT_UNMATCHED_RP[user_id] = lst[-3:]


async def check_rp_identity_mismatch(user_id, char_obj, force_after_creation=False):
    """
    Сравнивает недавние РП-посты игрока с его анкетой (имя/пол).
    Возвращает уточняющую реплику Кати (1 раз) или None.
    """
    if not force_after_creation and user_id in MISMATCH_NOTIFIED:
        return None

    recent = RECENT_UNMATCHED_RP.get(user_id)
    if not recent:
        return None

    rp_sample = "\n---\n".join(item["text"] for item in recent[-2:])

    if not char_obj:
        MISMATCH_NOTIFIED.add(user_id)
        return (
            "// Постойте, душа моя! Я видела, как вы уже отыгрывали в зале, но вашей анкеты у меня до сих пор нет. "
            "Не сочтите за труд — подайте анкету через /новая_анкета, чтобы я знала, как вас величать!"
        )

    prompt = f"""
Проверь, соответствует ли ролевой пост игрока его анкете (имя и пол).
Анкета:
- Имя: {char_obj.get('name', '—')}
- Пол: {char_obj.get('gender', '—')}

Недавний РП-пост игрока:
\"\"\"
{rp_sample}
\"\"\"

ПРАВИЛА:
1. Если в посте явно другой пол (например, игрок отыгрывает от мужского лица «он пошёл, поправил камзол», а в анкете женщина — или наоборот) ИЛИ явно указано другое имя персонажа (например, в посте роль «Николь», а в анкете «Фелиция») — верни mismatch=true и кратко укажи, кто/какой пол был в посте.
2. Если имя совпадает, или имя не упоминалось и пол сходится (или непонятно) — верни mismatch=false.

Ответь СТРОГО JSON:
{{"mismatch": false, "rp_clue": ""}}
"""
    raw, err = await generate_gemini_text_safe(prompt, model_name=MODEL_LITE, fallback_to_lite=False)
    data = parse_json_from_gemini(raw) if raw and not err else None
    MISMATCH_NOTIFIED.add(user_id)

    if isinstance(data, dict) and data.get("mismatch"):
        clue = str(data.get("rp_clue") or "другого персонажа").strip()
        RECENT_UNMATCHED_RP.pop(user_id, None)
        return (
            f"// Анкетка хороша, милая, но я заметила, что недавно вы ролили за {html.escape(clue)} — "
            f"вы точно отыгрывали именно за <b>{html.escape(char_obj.get('name', 'этого персонажа'))}</b>? "
            f"Если у вас несколько героев, обязательно добавьте вторую анкету через /новая_анкета!"
        )
    return None


# ==========================
# Запись в память ролки/флуда и сжатие на MODEL_LITE
# ==========================

def append_group_rp_message(chat_id, char_name, rp_text, msg_id=None):
    key = f"rp:{chat_id}"
    hist = get_memory(key)
    tag = f"[msg:{msg_id}] " if msg_id else ""
    snippet = rp_text.strip()
    if len(snippet) > 550:
        snippet = snippet[:547] + "..."
    hist.append(f"{tag}[{_today_tag()} | {char_name}]: {snippet}")
    SCENE_SUMMARY_CACHE.pop(int(chat_id), None)


def append_group_flood_message(chat_id, speaker_label, flood_text, msg_id=None):
    key = f"flood:{chat_id}"
    hist = get_memory(key)
    tag = f"[msg:{msg_id}] " if msg_id else ""
    snippet = flood_text.strip()
    if len(snippet) > 350:
        snippet = snippet[:347] + "..."
    hist.append(f"{tag}[{speaker_label}]: {snippet}")


async def compress_personal_memory(user_id, limit=50):
    """Сжимает личную память игрока, НЕ удаляя последние 20 сообщений."""
    history = get_memory(user_id)
    if len(history) < limit:
        return
    old_messages = history[:-20]
    recent_tail = history[-20:]
    prompt = "Сделай краткую, но точную долговременную память диалога с пользователем, сохранив важные факты и договорённости:\n" + "\n".join(str(m) for m in old_messages)
    text_res, err_msg = await generate_gemini_text_safe(prompt, model_name=MODEL_LITE, fallback_to_lite=False)
    if not err_msg and text_res:
        USER_MEMORY[str(user_id)] = ["Долговременная память:\n" + text_res] + recent_tail
        save_memory(user_id)


async def compress_flood_memory(chat_id):
    """Сжимает память флуда группы (оставляя 25 последних сообщений)."""
    key = f"flood:{chat_id}"
    history = get_memory(key)
    if len(history) < FLOOD_MEMORY_LIMIT:
        return
    old_messages = history[:-FLOOD_KEEP_RECENT]
    recent_tail = history[-FLOOD_KEEP_RECENT:]
    prompt = (
        "Сделай краткую выжимку недавнего флуда и ООС-разговоров игроков в чате "
        "(кто о чём договаривался с Екатериной или между собой). Сохрани имена, без воды:\n"
        + "\n".join(str(m) for m in old_messages)
    )
    text_res, err = await generate_gemini_text_safe(prompt, model_name=MODEL_LITE, fallback_to_lite=False)
    if not err and text_res:
        USER_MEMORY[key] = ["Сводка недавнего флуда:\n" + text_res] + recent_tail
        save_memory(key)


async def compress_rp_and_extract_lore(chat_id):
    """
    Сжимает память ролевой (оставляя 10 последних постов) через MODEL_LITE
    и попутно вытаскивает реальные факты в Общий Лор и Лор Персонажей (детство, болезни, отношения, репутация).
    """
    key = f"rp:{chat_id}"
    history = get_memory(key)
    if len(history) < RP_MEMORY_LIMIT:
        return

    old_messages = history[:-RP_KEEP_RECENT]
    recent_tail = history[-RP_KEEP_RECENT:]
    posts_block = "\n".join(str(m) for m in old_messages)

    # Список существующих персонажей чата для точной привязки фактов
    all_db = load_characters()
    prefix = f"{chat_id}:"
    char_map = {}  # lower_name -> (uid, char_obj)
    char_names = []
    for uid, chars in all_db.items():
        if uid.endswith("_active") or not uid.startswith(prefix) or not chars:
            continue
        for c in chars:
            cn = c.get("name")
            if cn:
                char_names.append(cn)
                char_map[cn.lower()] = (uid, c)

    prompt = f"""
Ты — архивариус ролевой игры «Петербург 1838 года».
Проанализируй блок старых ролевых постов и:
1. Составь связную сюжетную выжимку `summary` (что произошло в этих постах).
2. Вытащи ТОЛЬКО реальные, невыдуманные факты, если они были в постах:
   - `world_chronicle`: 0–2 важных события для Хроники ролевой.
   - `grand_event`: объект {{"category": "major"|"ball"|"scandal", "text": "..."}} ТОЛЬКО если случилось по-настоящему масштабное событие, бал или громкий скандал (иначе null).
   - `char_updates`: массив фактов про конкретных персонажей из списка [{', '.join(char_names)}]:
     {{"name": "Точное имя", "field": "history"|"childhood"|"wound"|"heal_wound"|"reputation", "text": "факт строго по постам"}}
   - `relation_updates`: массив новых эпизодов между двумя персонажами из списка:
     {{"char1": "Имя 1", "char2": "Имя 2", "type": "тип связи", "event": "что между ними произошло"}}

НИЧЕГО НЕ ПРИДУМЫВАЙ! Если в постах ничего важного для лора/детства/болезней нет — оставляй массивы пустыми.
Посты:
\"\"\"
{posts_block[:12000]}
\"\"\"

Ответь СТРОГО чистым JSON:
{{
  "summary": "краткая сюжетная хроника этих постов",
  "world_chronicle": [],
  "grand_event": null,
  "char_updates": [],
  "relation_updates": []
}}
"""
    raw, err = await generate_gemini_text_safe(prompt, model_name=MODEL_LITE, fallback_to_lite=False)
    data = parse_json_from_gemini(raw) if raw and not err else None
    if not isinstance(data, dict) or not data.get("summary"):
        # Не удаляем посты, если ни один ключ не смог сжать
        return

    USER_MEMORY[key] = ["Хроника предыдущих сцен ролевой:\n" + str(data["summary"]).strip()] + recent_tail
    save_memory(key)

    # Записываем факты в Общий Лор
    for wc in data.get("world_chronicle") or []:
        if isinstance(wc, str) and wc.strip():
            add_world_lore_entry(chat_id, "chronicle", wc.strip())

    ge = data.get("grand_event")
    if isinstance(ge, dict) and ge.get("text"):
        cat_map = {"ball": "grand_balls", "scandal": "grand_scandals", "major": "grand_major"}
        sec = cat_map.get(str(ge.get("category", "major")).lower(), "grand_major")
        add_world_lore_entry(chat_id, sec, str(ge["text"]).strip())

    # Записываем факты в Лор Персонажей
    db_lore = load_char_lore_db(chat_id)
    lore_changed = False
    for cu in data.get("char_updates") or []:
        if not isinstance(cu, dict):
            continue
        cname = str(cu.get("name") or "").strip().lower()
        ftext = str(cu.get("text") or "").strip()
        field = str(cu.get("field") or "").strip().lower()
        if not cname or not ftext or cname not in char_map:
            continue
        uid, cobj = char_map[cname]
        entry = get_or_create_char_lore_entry(chat_id, uid, cobj)
        lid = entry["lore_id"]
        entry = db_lore["characters"].get(lid, entry)

        if field == "childhood":
            if "не известно" in entry.get("childhood", "").lower() or not entry.get("childhood"):
                entry["childhood"] = ftext
            elif ftext not in entry["childhood"]:
                entry["childhood"] += f"\n• {ftext}"
            lore_changed = True
        elif field == "history":
            if ftext not in entry.get("history", ""):
                entry["history"] = (entry.get("history", "") + f"\n• [{_today_tag()}] {ftext}").strip()
                lore_changed = True
        elif field == "reputation":
            if ftext not in entry["reputation"].get("behavior", ""):
                entry["reputation"]["behavior"] = (entry["reputation"].get("behavior", "") + f" {ftext}").strip()
                lore_changed = True
        elif field == "wound":
            await assess_and_add_wound(chat_id, uid, cobj, ftext, context_note="Из ролевого поста")
            db_lore = load_char_lore_db(chat_id)
        elif field == "heal_wound":
            if entry.get("wounds"):
                healed = entry["wounds"].pop(0)
                entry.setdefault("health_archive", []).append(
                    f"[{_today_tag()}] Вылечено по сюжету: {healed.get('title')} ({ftext})"
                )
                lore_changed = True

        db_lore["characters"][lid] = entry

    # Записываем отношения между персонажами
    for ru in data.get("relation_updates") or []:
        if not isinstance(ru, dict):
            continue
        c1 = str(ru.get("char1") or "").strip().lower()
        c2 = str(ru.get("char2") or "").strip().lower()
        ev = str(ru.get("event") or "").strip()
        rtype = str(ru.get("type") or "Знакомые").strip()
        if c1 in char_map and c2 in char_map and c1 != c2 and ev:
            uid1, obj1 = char_map[c1]
            uid2, obj2 = char_map[c2]
            lid1 = ensure_char_lore_id(uid1, obj1)
            lid2 = ensure_char_lore_id(uid2, obj2)
            pk = _pair_key(lid1, lid2)
            rel_rec = db_lore["relations"].get(pk, {
                "char1_id": lid1,
                "char2_id": lid2,
                "type": rtype,
                "summary": "",
                "events": [],
                "updated_at": time.time(),
            })
            if rtype:
                rel_rec["type"] = rtype
            entry_line = f"[{_today_tag()}] {ev}"
            if entry_line not in rel_rec["events"]:
                rel_rec["events"].append(entry_line)
                rel_rec["events"] = rel_rec["events"][-15:]
            rel_rec["updated_at"] = time.time()
            db_lore["relations"][pk] = rel_rec
            lore_changed = True

    if lore_changed:
        save_char_lore_db(chat_id, db_lore)
# ==========================
# Ручное добавление и админ-правки Лора
# ==========================

def _resolve_char_by_name_or_active(chat_id, user_id, name_hint=""):
    if name_hint:
        found = _find_char_in_chat(chat_id, name_hint)
        if found:
            return found[0]
    chars = get_characters(user_id)
    if not chars:
        return None, None
    db = load_characters()
    idx = db.get(user_id + "_active", 0)
    if not isinstance(idx, int) or not (0 <= idx < len(chars)):
        idx = 0
    return user_id, chars[idx]


async def apply_add_to_lore(chat_id, sender_user_id_str, sender_tg_id, is_admin_flag, target_uid, target_char, section_hint, raw_fact):
    """
    Красиво (но ничего не выдумывая!) добавляет факт в лор персонажа или в отношения между двумя персонажами.
    Возвращает (ok: bool, reply_text: str).
    """
    if not target_char:
        return False, "// Не нашла такого персонажа в реестре, милая."

    entry, _ = process_wounds_healing(chat_id, target_uid, target_char)
    owner_tg = int(target_uid.split(":")[1]) if ":" in str(target_uid) else None
    is_owner_of_char = (owner_tg == int(sender_tg_id))

    sec = (section_hint or "").lower().strip()
    is_relation = any(w in sec for w in ["отношен", "связ", "друж", "враж", "любов", "rel"])

    if not is_relation and not is_admin_flag and not is_owner_of_char:
        return False, "// Полноте, дополнять лор чужого персонажа дозволено только ему самому или администрации!"

    # Если это добавление отношений между target_char и вторым персонажем
    if is_relation:
        # Ищем второго персонажа в тексте raw_fact
        all_db = load_characters()
        prefix = f"{chat_id}:"
        second_uid, second_char = None, None
        fact_low = raw_fact.lower()
        for uid, chars in all_db.items():
            if uid.endswith("_active") or not uid.startswith(prefix) or not chars:
                continue
            for c in chars:
                if c.get("name") == target_char.get("name"):
                    continue
                for part in str(c.get("name", "")).split():
                    p = part.lower().strip(".,!?«»\"'")
                    if len(p) >= 3 and p[:max(3, len(p) - 1)] in fact_low:
                        second_uid, second_char = uid, c
                        break
                if second_char:
                    break
            if second_char:
                break

        if not second_char:
            return False, "// Укажите имя второго персонажа, с которым связана эта история отношений!"

        second_owner_tg = int(second_uid.split(":")[1]) if ":" in str(second_uid) else None
        if not is_admin_flag and not is_owner_of_char and second_owner_tg != int(sender_tg_id):
            return False, "// Дополнять карточку отношений могут только сами участники этой связи или администрация!"

        lid1 = ensure_char_lore_id(target_uid, target_char)
        lid2 = ensure_char_lore_id(second_uid, second_char)
        pk = _pair_key(lid1, lid2)
        db_lore = load_char_lore_db(chat_id)
        existing_rel = db_lore["relations"].get(pk, {"type": "Знакомые", "summary": "", "events": []})

        prompt = f"""
Красиво оформи на русском языке историю отношений между двумя персонажами (Петербург 1838 года), НИЧЕГО НЕ ВЫДУМЫВАЯ.
Персонажи: {target_char.get('name')} и {second_char.get('name')}
Текущее описание: {existing_rel.get('summary') or 'пока не описано'}
Новый факт от игрока: "{raw_fact}"

Ответь СТРОГО JSON:
{{"type": "краткий статус связи (например: Друзья / Тайная вражда / Любовь / Соперники)", "summary": "обновлённое связное описание без отсебятины", "event": "1 короткая строчка-событие"}}
"""
        raw, err = await generate_gemini_text_safe(prompt, model_name=MODEL_SMART, fallback_to_lite=True)
        data = parse_json_from_gemini(raw) if raw and not err else None
        if isinstance(data, dict):
            existing_rel["type"] = str(data.get("type") or existing_rel.get("type") or "Знакомые")[:50]
            existing_rel["summary"] = str(data.get("summary") or raw_fact).strip()
            ev = str(data.get("event") or raw_fact).strip()
        else:
            existing_rel["summary"] = (existing_rel.get("summary", "") + f"\n{raw_fact}").strip()
            ev = raw_fact[:180]

        existing_rel["char1_id"] = lid1
        existing_rel["char2_id"] = lid2
        existing_rel.setdefault("events", []).append(f"[{_today_tag()}] {ev}")
        existing_rel["events"] = existing_rel["events"][-15:]
        existing_rel["updated_at"] = time.time()
        db_lore["relations"][pk] = existing_rel
        save_char_lore_db(chat_id, db_lore)
        return True, f"// 🤝 Записала в карточку отношений между <b>{html.escape(target_char.get('name'))}</b> и <b>{html.escape(second_char.get('name'))}</b>!"

    # Разделы самого персонажа: болезни / детство / дуэли / репутация / общая история
    if any(w in sec for w in ["болез", "ран", "травм", "здоров", "недуг"]):
        _, w_title, w_sev, w_days, w_chr = await assess_and_add_wound(chat_id, target_uid, target_char, raw_fact)
        term_str = "хроническое" if w_chr else f"около {w_days} дн."
        return True, f"// 🩺 Записала в лор болезней <b>{html.escape(target_char.get('name'))}</b>: «{html.escape(w_title)}» ({w_sev}, {term_str})."

    db_lore = load_char_lore_db(chat_id)
    entry = db_lore["characters"].get(entry["lore_id"], entry)

    if any(w in sec for w in ["детств", "юност", "ребен", "малы"]):
        target_field = "childhood"
        label_ru = "лор детства"
        cur_val = entry.get("childhood", "")
        if "не известно" in cur_val.lower():
            cur_val = ""
    elif any(w in sec for w in ["дуэл", "боев", "поедин"]):
        target_field = "duels_lore"
        label_ru = "летопись дуэлей"
        cur_val = entry.get("duels_lore", "")
    elif any(w in sec for w in ["репутац", "молв", "слух"]):
        target_field = "reputation"
        label_ru = "светскую репутацию"
        cur_val = json.dumps(entry.get("reputation", {}), ensure_ascii=False)
    else:
        target_field = "history"
        label_ru = "общую историю"
        cur_val = entry.get("history", "")

    prompt = f"""
Красиво перепиши и дополни раздел «{label_ru}» персонажа {target_char.get('name')} НА РУССКОМ ЯЗЫКЕ.
СТРОГО: ничего не выдумывай и не искажай смысл, опирайся только на уже написанное и новый факт!
Что уже было: "{cur_val}"
Новый факт: "{raw_fact}"

Ответь СТРОГО чистым JSON:
"""
    if target_field == "reputation":
        prompt += '{"appearance": "...", "family": "...", "status": "...", "behavior": "...", "summary": "краткий статус в 3-5 словах"}'
    else:
        prompt += '{"text": "объединённый красивый связный текст без выдумок"}'

    raw, err = await generate_gemini_text_safe(prompt, model_name=MODEL_SMART, fallback_to_lite=True)
    data = parse_json_from_gemini(raw) if raw and not err else None

    if target_field == "reputation":
        rep = entry.setdefault("reputation", {})
        if isinstance(data, dict):
            for k in ("appearance", "family", "status", "behavior", "summary"):
                if data.get(k):
                    rep[k] = str(data[k]).strip()
        else:
            rep["behavior"] = (rep.get("behavior", "") + f" {raw_fact}").strip()
    else:
        if isinstance(data, dict) and data.get("text"):
            entry[target_field] = str(data["text"]).strip()
        else:
            entry[target_field] = (cur_val + f"\n• {raw_fact}").strip() if cur_val else raw_fact

    entry["initialized"] = True
    db_lore["characters"][entry["lore_id"]] = entry
    save_char_lore_db(chat_id, db_lore)
    return True, f"// 📜 Успешно дополнила {label_ru} персонажа <b>{html.escape(target_char.get('name'))}</b>!"


async def apply_admin_world_lore_edit(chat_id, instruction_text):
    """Админ-правка общего лора: `Катя, измени в общем лоре ...` (на MODEL_LITE со страховкой)."""
    wl = load_world_lore(chat_id)
    snapshot = {
        k: [{"id": e["id"], "date": e.get("date", ""), "title": e.get("title", ""), "text": e["text"][:350]} for e in wl.get(k, [])[-15:]]
        for k in ("chronicle", "grand_major", "grand_balls", "grand_scandals", "rumors", "canon")
    }
    prompt = f"""
Ты — помощница администрации. Администратор хочет обновить Общий Лор ролевой.
Текущие записи (id + начало текста):
{json.dumps(snapshot, ensure_ascii=False)}

Указание администратора: "{instruction_text}"

Выбери действие:
- "add": добавить новую запись (укажи section: chronicle | grand_major | grand_balls | grand_scandals | rumors | canon)
- "edit": изменить существующую запись по её id (остальные записи не трогай!)
- "delete": удалить запись по её id

Ответь СТРОГО JSON:
{{"action": "add"|"edit"|"delete", "section": "chronicle", "id": "", "title": "", "text": "красивый итоговый текст по-русски"}}
"""
    raw, err = await generate_gemini_text_safe(prompt, model_name=MODEL_LITE, fallback_to_lite=False)
    data = parse_json_from_gemini(raw) if raw and not err else None
    if not isinstance(data, dict):
        return False, "// Не удалось разобрать правку общего лора."

    act = data.get("action", "add")
    sec = data.get("section", "chronicle")
    if sec not in ("chronicle", "grand_major", "grand_balls", "grand_scandals", "rumors", "canon"):
        sec = "chronicle"
    eid = str(data.get("id") or "").strip()
    new_text = str(data.get("text") or "").strip()
    new_title = str(data.get("title") or "").strip()

    if act == "delete" and eid:
        for s_k in ("chronicle", "grand_major", "grand_balls", "grand_scandals", "rumors", "canon"):
            before = len(wl[s_k])
            wl[s_k] = [e for e in wl[s_k] if e.get("id") != eid]
            if len(wl[s_k]) < before:
                save_world_lore(chat_id, wl)
                return True, "// 🗑️ Указанная запись удалена из общего лора."
        return False, "// Запись с таким ID не найдена."

    if act == "edit" and eid and new_text:
        for s_k in ("chronicle", "grand_major", "grand_balls", "grand_scandals", "rumors", "canon"):
            for e in wl[s_k]:
                if e.get("id") == eid:
                    e["text"] = new_text
                    if new_title and s_k == "canon":
                        e["title"] = new_title
                    save_world_lore(chat_id, wl)
                    return True, "// ✏️ Запись в общем лоре обновлена!"

    if new_text:
        add_world_lore_entry(chat_id, sec, new_text, title=new_title or None)
        return True, "// 📜 Новая запись добавлена в общий лор!"
    return False, "// Пустой текст для изменения."


async def apply_admin_char_lore_edit(chat_id, target_uid, target_char, instruction_text):
    """Админ-правка лора конкретного персонажа."""
    entry, _ = process_wounds_healing(chat_id, target_uid, target_char)
    prompt = f"""
Администратор вносит правку в Лор персонажа {target_char.get('name')}.
Текущие данные лора:
{json.dumps({"history": entry.get("history"), "childhood": entry.get("childhood"), "duels_lore": entry.get("duels_lore"), "reputation": entry.get("reputation"), "wealth_label": entry.get("wealth_label"), "wounds": entry.get("wounds")}, ensure_ascii=False)}

Указание администратора: "{instruction_text}"

Верни JSON только с теми полями, которые нужно обновить (или оставь старые без искажений):
{{"history": null, "childhood": null, "duels_lore": null, "wealth_label": null, "reputation": null, "remove_wound_title": ""}}
"""
    raw, err = await generate_gemini_text_safe(prompt, model_name=MODEL_LITE, fallback_to_lite=False)
    data = parse_json_from_gemini(raw) if raw and not err else None
    if not isinstance(data, dict):
        return False, "// Не удалось разобрать правку для лора персонажа."

    db_lore = load_char_lore_db(chat_id)
    entry = db_lore["characters"].get(entry["lore_id"], entry)
    for k in ("history", "childhood", "duels_lore", "wealth_label"):
        if data.get(k):
            entry[k] = str(data[k]).strip()
    if isinstance(data.get("reputation"), dict):
        for rk, rv in data["reputation"].items():
            if rv and rk in entry["reputation"]:
                entry["reputation"][rk] = str(rv).strip()
    rm_w = str(data.get("remove_wound_title") or "").strip().lower()
    if rm_w:
        entry["wounds"] = [w for w in entry.get("wounds", []) if rm_w not in w.get("title", "").lower()]

    entry["initialized"] = True
    db_lore["characters"][entry["lore_id"]] = entry
    save_char_lore_db(chat_id, db_lore)
    return True, f"// ✏️ Лор персонажа <b>{html.escape(target_char.get('name'))}</b> изменён по распоряжению администрации!"


# ==========================
# Интерфейс и кнопки для /лор и /лор_персонажа
# ==========================

def get_lore_root_markup(owner_id):
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📜 Обычный лор", callback_data=f"lore:world:chronicle:0:{owner_id}"),
            InlineKeyboardButton("👤 Лор персонажей", callback_data=f"lore:clist:0:{owner_id}"),
        ],
        [InlineKeyboardButton("❌ Закрыть", callback_data=f"reg:close:{owner_id}")],
    ])


def _world_section_meta(sec):
    mapping = {
        "chronicle": ("📜 ХРОНИКА РОЛЕВОЙ", "Пока хронисты не записали ни одного события в ролевой."),
        "grand_major": ("🎇 ГРАНДИОЗНЫЕ СОБЫТИЯ | Масштабные вехи", "Масштабных событий в ролевой пока не зафиксировано."),
        "grand_balls": ("💃 ГРАНДИОЗНЫЕ СОБЫТИЯ | Балы", "Записей о прошедших балах пока нет."),
        "grand_scandals": ("🔥 ГРАНДИОЗНЫЕ СОБЫТИЯ | Скандалы", "Громких скандалов пока не случилось."),
        "rumors": ("📰 СТОЛИЧНЫЕ НОВОСТИ И СЛУХИ", "Свежих столичных сплетен пока нет."),
        "canon": ("📖 ОБЩИЙ КАНОН 1838 ГОДА", "Канон мира пока пуст."),
    }
    return mapping.get(sec, mapping["chronicle"])


def build_world_lore_view(chat_id, owner_id, section="chronicle", page=0, is_admin_flag=False):
    wl = load_world_lore(chat_id)
    items = wl.get(section, [])
    title_hdr, empty_msg = _world_section_meta(section)

    per_page = 1 if section == "canon" else 6
    total_pages = max(1, (len(items) + per_page - 1) // per_page)
    page = max(0, min(page, total_pages - 1))

    if not items:
        body_text = f"<i>{empty_msg}</i>"
    else:
        slice_items = items[page * per_page:(page + 1) * per_page]
        lines = []
        for idx, it in enumerate(slice_items, start=page * per_page + 1):
            if section == "canon":
                t_part = f"<b>{html.escape(it.get('title', 'Раздел'))}</b>\n\n" if it.get("title") else ""
                lines.append(f"{t_part}{it.get('text', '')}")
            else:
                dt = html.escape(str(it.get("date", "1838")))
                lines.append(f"<b>{idx}. [{dt}]</b> {html.escape(str(it.get('text', '')))}")
        body_text = "\n\n".join(lines)

    if len(body_text) > 3300:
        body_text = body_text[:3290] + "..."

    page_mark = f" (Стр. {page + 1}/{total_pages})" if len(items) > per_page else ""
    text_out = f"<b>{title_hdr}{page_mark}</b>\n<blockquote expandable>{body_text}</blockquote>"

    rows = []
    if total_pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton("⬅️ Пред.", callback_data=f"lore:world:{section}:{page - 1}:{owner_id}"))
        nav.append(InlineKeyboardButton(f"📄 {page + 1}/{total_pages}", callback_data=f"reg:noop:{owner_id}"))
        if page < total_pages - 1:
            nav.append(InlineKeyboardButton("След. ➡️", callback_data=f"lore:world:{section}:{page + 1}:{owner_id}"))
        rows.append(nav)

    # Подразделы Грандиозных событий
    if section.startswith("grand_"):
        rows.append([
            InlineKeyboardButton("🎇 Масштабные", callback_data=f"lore:world:grand_major:0:{owner_id}"),
            InlineKeyboardButton("💃 Балы", callback_data=f"lore:world:grand_balls:0:{owner_id}"),
            InlineKeyboardButton("🔥 Скандалы", callback_data=f"lore:world:grand_scandals:0:{owner_id}"),
        ])

    # Главные вкладки Обычного лора
    rows.append([
        InlineKeyboardButton("📜 Хроника", callback_data=f"lore:world:chronicle:0:{owner_id}"),
        InlineKeyboardButton("🎇 Грандиозные", callback_data=f"lore:world:grand_major:0:{owner_id}"),
    ])
    rows.append([
        InlineKeyboardButton("📰 Новости и слухи", callback_data=f"lore:world:rumors:0:{owner_id}"),
        InlineKeyboardButton("📖 Канон 1838", callback_data=f"lore:world:canon:0:{owner_id}"),
    ])

    tools_row = [InlineKeyboardButton("🔍 Поиск по лору", callback_data=f"lore:wsearch:{owner_id}")]
    if is_admin_flag:
        tools_row.append(InlineKeyboardButton("➕ Добавить", callback_data=f"lore:wadd:{section}:{owner_id}"))
        if items:
            tools_row.append(InlineKeyboardButton("✏️/🗑️ Правка", callback_data=f"lore:wmanage:{section}:{page}:{owner_id}"))
    rows.append(tools_row)

    rows.append([
        InlineKeyboardButton("👤 Лор персонажей", callback_data=f"lore:clist:0:{owner_id}"),
        InlineKeyboardButton("⬅️ В меню", callback_data=f"lore:root:{owner_id}"),
    ])
    return text_out, InlineKeyboardMarkup(rows)


def search_world_lore_text(chat_id, query_str):
    wl = load_world_lore(chat_id)
    q = query_str.lower().strip()
    if not q:
        return "// Укажите слово или тему для поиска."

    sections = [
        ("chronicle", "📜 Хроника"),
        ("grand_major", "🎇 Масштабные события"),
        ("grand_balls", "💃 Балы"),
        ("grand_scandals", "🔥 Скандалы"),
        ("rumors", "📰 Новости и слухи"),
        ("canon", "📖 Канон 1838"),
    ]
    hits = []
    for sec_key, sec_name in sections:
        for e in wl.get(sec_key, []):
            hay = f"{e.get('title', '')} {e.get('date', '')} {e.get('text', '')}".lower()
            if q in hay:
                dt = e.get("date") or e.get("title") or ""
                snippet = e.get("text", "")[:260]
                hits.append(f"• <b>[{sec_name} | {html.escape(str(dt))}]</b> {html.escape(snippet)}")

    if not hits:
        return f"// В столичных архивах по запросу «<i>{html.escape(query_str)}</i>» ничего не найдено."

    body = "\n\n".join(hits[:15])
    return f"<b>🔍 Результаты поиска по лору («{html.escape(query_str)}»):</b>\n<blockquote expandable>{body}</blockquote>"


def _get_all_chars_in_chat(chat_id):
    all_db = load_characters()
    prefix = f"{chat_id}:"
    res = []
    for uid, chars in all_db.items():
        if uid.endswith("_active") or not uid.startswith(prefix) or not chars:
            continue
        for idx, c in enumerate(chars):
            res.append((uid, idx, c))
    return res


def build_char_lore_list_view(chat_id, owner_id, page=0):
    items = _get_all_chars_in_chat(chat_id)
    if not items:
        return (
            "<b>👤 ЛОР ПЕРСОНАЖЕЙ</b>\n<blockquote expandable>В ролевом реестре пока нет персонажей.</blockquote>",
            InlineKeyboardMarkup([
                [InlineKeyboardButton("📜 Обычный лор", callback_data=f"lore:world:chronicle:0:{owner_id}"),
                 InlineKeyboardButton("⬅️ В меню", callback_data=f"lore:root:{owner_id}")]
            ])
        )

    per_page = 8
    total_pages = max(1, (len(items) + per_page - 1) // per_page)
    page = max(0, min(page, total_pages - 1))
    chunk = items[page * per_page:(page + 1) * per_page]

    rows = []
    for uid, c_idx, ch in chunk:
        lid = ensure_char_lore_id(uid, ch)
        c_name = ch.get("name", "Безымянный")
        c_title = ch.get("title", "")
        label = f"{c_name} ({c_title})" if c_title and c_title != "—" else c_name
        rows.append([InlineKeyboardButton(label[:42], callback_data=f"lore:cview:{lid}:history:0:{owner_id}")])

    if total_pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton("⬅️ Пред.", callback_data=f"lore:clist:{page - 1}:{owner_id}"))
        nav.append(InlineKeyboardButton(f"📄 {page + 1}/{total_pages}", callback_data=f"reg:noop:{owner_id}"))
        if page < total_pages - 1:
            nav.append(InlineKeyboardButton("След. ➡️", callback_data=f"lore:clist:{page + 1}:{owner_id}"))
        rows.append(nav)

    rows.append([
        InlineKeyboardButton("🔍 Найти персонажа", callback_data=f"lore:csearch:{owner_id}"),
        InlineKeyboardButton("📜 Обычный лор", callback_data=f"lore:world:chronicle:0:{owner_id}"),
    ])
    rows.append([InlineKeyboardButton("⬅️ В меню", callback_data=f"lore:root:{owner_id}")])

    text_out = (
        f"<b>👤 ЛОР ПЕРСОНАЖЕЙ (Стр. {page + 1}/{total_pages})</b>\n"
        f"<i>Выберите героя, чтобы открыть его историю, показатели, болезни и связи (или введите «лор Имя»):</i>"
    )
    return text_out, InlineKeyboardMarkup(rows)


def find_char_by_lore_id(chat_id, lore_id):
    all_db = load_characters()
    prefix = f"{chat_id}:"
    for uid, chars in all_db.items():
        if uid.endswith("_active") or not uid.startswith(prefix) or not chars:
            continue
        for idx, c in enumerate(chars):
            if c.get("lore_id") == lore_id:
                return uid, idx, c
    return None, None, None


async def build_char_lore_card_view(
    chat_id, target_uid, char_obj, clicker_tg_id, is_admin_flag,
    tab="history", rel_page=0, businesses_list=None
):
    """Формирует карточку лора персонажа с показателями, историей, болезнями, дуэлями, репутацией и связями."""
    entry = await initialize_character_lore_from_sheet(chat_id, target_uid, char_obj, businesses_list=businesses_list)
    entry, healed = process_wounds_healing(chat_id, target_uid, char_obj)
    lid = entry["lore_id"]

    rep_m, duel_m, health_m, wealth_m = compute_char_metrics(chat_id, target_uid, char_obj, entry, businesses_list)
    c_name = html.escape(str(char_obj.get("name", "Безымянный")))
    c_title = html.escape(str(char_obj.get("title", "—")))
    c_estate = html.escape(str(char_obj.get("estate", "—")))

    header = (
        f"👤 <b>ЛОР ПЕРСОНАЖА: {c_name}</b>\n"
        f"<i>{c_title} / {c_estate}</i>\n"
        f"│────────✤────────│\n"
        f"🌟 <b>Репутация:</b> {html.escape(rep_m)}\n"
        f"⚔️ <b>Дуэльная слава:</b> {html.escape(duel_m)}\n"
        f"🩺 <b>Физ. состояние:</b> {html.escape(health_m)}\n"
        f"💎 <b>Достаток и влияние:</b> {html.escape(wealth_m)}\n"
    )

    healed_note = ""
    if healed:
        healed_note = f"\n✨ <i>Зажили раны: {', '.join(html.escape(h) for h in healed)}</i>\n"

    db_lore = load_char_lore_db(chat_id)
    # Ищем связи, где есть история
    char_relations = []
    for pk, rdata in db_lore.get("relations", {}).items():
        if lid in (rdata.get("char1_id"), rdata.get("char2_id")):
            if rdata.get("summary") or rdata.get("events"):
                other_id = rdata["char2_id"] if rdata["char1_id"] == lid else rdata["char1_id"]
                _, _, other_char = find_char_by_lore_id(chat_id, other_id)
                if other_char:
                    char_relations.append((other_id, other_char.get("name", "Неизвестный"), rdata))

    body = ""
    extra_rows = []

    if tab == "history":
        body = f"📖 <b>Общая история, чин и повадки:</b>\n{html.escape(entry.get('history') or 'О прошлом персонажа пока неизвестно.')}"
    elif tab == "childhood":
        body = f"👶 <b>Лор детства:</b>\n{html.escape(entry.get('childhood') or 'О детстве персонажа пока ничего не известно.')}"
    elif tab == "health":
        wounds = entry.get("wounds", [])
        arch = entry.get("health_archive", [])
        parts = ["🩺 <b>Болезни и ранения персонажа:</b>"]
        if wounds:
            parts.append("\n<b>Активные:</b>")
            now = time.time()
            for w in wounds:
                if w.get("chronic"):
                    left_str = "хроническое"
                elif w.get("heal_at"):
                    rem_h = max(1, int((w["heal_at"] - now) // 3600))
                    left_str = f"заживёт ~через {rem_h // 24} дн." if rem_h >= 24 else f"заживёт ~через {rem_h} ч."
                else:
                    left_str = "наблюдается"
                note = f" — <i>{html.escape(w['notes'])}</i>" if w.get("notes") else ""
                parts.append(f"• <b>{html.escape(w.get('title', 'Травма'))}</b> ({w.get('severity', '—')}, {left_str}){note}")
        else:
            parts.append("\n<b>Активные:</b> Сейчас персонаж полностью здоров.")
        if arch:
            parts.append("\n<b>История прошлых болезней и ран:</b>")
            for a in arch[-8:]:
                parts.append(f"• {html.escape(a)}")
        body = "\n".join(parts)
    elif tab == "duels":
        d_hist = char_obj.get("stats", {}).get("duels_history", [])
        parts = ["⚔️ <b>Летопись дуэлей:</b>"]
        if entry.get("duels_lore"):
            parts.append(html.escape(entry["duels_lore"]))
        if d_hist:
            parts.append("\n<b>Зафиксированные поединки:</b>")
            for idx_d, dh in enumerate(d_hist[-8:], 1):
                parts.append(f"{idx_d}. Против <b>{html.escape(str(dh.get('opponent', '—')))}</b> — {html.escape(str(dh.get('result', '—')))} ({dh.get('ended_at', '')})")
        elif not entry.get("duels_lore"):
            parts.append("Персонаж ещё ни разу не выходил к барьеру.")
        body = "\n".join(parts)
    elif tab == "reputation":
        rep = entry.get("reputation", {})
        rumors = char_obj.get("changes", {}).get("rumors", [])
        rum_txt = ", ".join(rumors) if rumors else "свежих сплетен не замечено"
        body = (
            f"🌟 <b>Светская репутация в Петербурге:</b>\n\n"
            f"• <b>О внешности:</b> {html.escape(rep.get('appearance') or 'Сведения уточняются.')}\n"
            f"• <b>О семье:</b> {html.escape(rep.get('family') or 'Сведения уточняются.')}\n"
            f"• <b>О статусе:</b> {html.escape(rep.get('status') or 'Сведения уточняются.')}\n"
            f"• <b>О поведении:</b> {html.escape(rep.get('behavior') or 'Сведения уточняются.')}\n\n"
            f"🗣️ <b>Актуальная молва:</b> <i>{html.escape(rum_txt)}</i>"
        )
    elif tab == "relations":
        if not char_relations:
            body = "🤝 <b>Отношения с другими персонажами:</b>\n<i>У этого героя пока не зафиксировано личных историй с другими персонажами чата.</i>"
        else:
            per_p = 5
            tot_p = max(1, (len(char_relations) + per_p - 1) // per_p)
            rel_page = max(0, min(rel_page, tot_p - 1))
            sl = char_relations[rel_page * per_p:(rel_page + 1) * per_p]
            body = (
                f"🤝 <b>Отношения с персонажами (Стр. {rel_page + 1}/{tot_p}):</b>\n"
                f"<i>Нажмите на имя ниже, чтобы открыть подробную карточку их отношений:</i>"
            )
            for o_id, o_name, rdata in sl:
                rtype = rdata.get("type", "Связь")
                extra_rows.append([InlineKeyboardButton(f"🤝 {o_name} ({rtype})"[:42], callback_data=f"lore:crel:{lid}:{o_id}:{clicker_tg_id}")])
            if tot_p > 1:
                nav = []
                if rel_page > 0:
                    nav.append(InlineKeyboardButton("⬅️", callback_data=f"lore:cview:{lid}:relations:{rel_page - 1}:{clicker_tg_id}"))
                nav.append(InlineKeyboardButton(f"{rel_page + 1}/{tot_p}", callback_data=f"reg:noop:{clicker_tg_id}"))
                if rel_page < tot_p - 1:
                    nav.append(InlineKeyboardButton("➡️", callback_data=f"lore:cview:{lid}:relations:{rel_page + 1}:{clicker_tg_id}"))
                extra_rows.append(nav)
            extra_rows.append([InlineKeyboardButton("⬅️ К истории персонажа", callback_data=f"lore:cview:{lid}:history:0:{clicker_tg_id}")])

    text_out = f"{header}{healed_note}<blockquote expandable>{body[:3000]}</blockquote>"

    rows = list(extra_rows)
    rows.append([
        InlineKeyboardButton("📖 История", callback_data=f"lore:cview:{lid}:history:0:{clicker_tg_id}"),
        InlineKeyboardButton("👶 Детство", callback_data=f"lore:cview:{lid}:childhood:0:{clicker_tg_id}"),
        InlineKeyboardButton("🩺 Болезни", callback_data=f"lore:cview:{lid}:health:0:{clicker_tg_id}"),
    ])
    rows.append([
        InlineKeyboardButton("⚔️ Дуэли", callback_data=f"lore:cview:{lid}:duels:0:{clicker_tg_id}"),
        InlineKeyboardButton("🌟 Репутация", callback_data=f"lore:cview:{lid}:reputation:0:{clicker_tg_id}"),
        InlineKeyboardButton(f"🤝 Связи ({len(char_relations)})", callback_data=f"lore:cview:{lid}:relations:0:{clicker_tg_id}"),
    ])

    act_row = [
        InlineKeyboardButton("👑 Мнение Кати", callback_data=f"lore:opinion:{lid}:{clicker_tg_id}"),
        InlineKeyboardButton("📄 Анкета", callback_data=f"lore:csheet:{lid}:{clicker_tg_id}"),
    ]
    # Кнопка заведения, если у персонажа оно есть
    if businesses_list:
        for b_idx, b in enumerate(businesses_list):
            if b.get("owner_name") == char_obj.get("name"):
                act_row.append(InlineKeyboardButton(f"🏢 {str(b.get('name', 'Заведение'))[:18]}", callback_data=f"biz:view:{b_idx}:{clicker_tg_id}"))
                break
    rows.append(act_row)

    owner_tg = int(target_uid.split(":")[1]) if ":" in str(target_uid) else None
    manage_row = []
    if is_admin_flag or owner_tg == int(clicker_tg_id):
        manage_row.append(InlineKeyboardButton("➕ Дополнить / Поправить", callback_data=f"lore:cedit:{lid}:{clicker_tg_id}"))
    if is_admin_flag:
        manage_row.append(InlineKeyboardButton("🔄 Перенести (Админ)", callback_data=f"lore:transfer:{lid}:{clicker_tg_id}"))
    if manage_row:
        rows.append(manage_row)

    rows.append([
        InlineKeyboardButton("👥 Все персонажи", callback_data=f"lore:clist:0:{clicker_tg_id}"),
        InlineKeyboardButton("📜 Общий лор", callback_data=f"lore:world:chronicle:0:{clicker_tg_id}"),
    ])
    return text_out, InlineKeyboardMarkup(rows)


def build_pair_relation_card_view(chat_id, lid1, lid2, clicker_tg_id):
    db_lore = load_char_lore_db(chat_id)
    pk = _pair_key(lid1, lid2)
    rdata = db_lore.get("relations", {}).get(pk, {})
    _, _, ch1 = find_char_by_lore_id(chat_id, lid1)
    _, _, ch2 = find_char_by_lore_id(chat_id, lid2)
    n1 = html.escape(ch1.get("name", "Персонаж 1") if ch1 else "Персонаж 1")
    n2 = html.escape(ch2.get("name", "Персонаж 2") if ch2 else "Персонаж 2")

    rtype = html.escape(rdata.get("type", "Знакомые"))
    summary = html.escape(rdata.get("summary") or "История отношений ещё формируется.")
    events = rdata.get("events", [])
    ev_lines = "\n".join(f"• {html.escape(e)}" for e in events[-10:]) if events else "Ключевые эпизоды пока не записаны."

    text_out = (
        f"🤝 <b>ОТНОШЕНИЯ ПЕРСОНАЖЕЙ</b>\n"
        f"<b>{n1}</b> ↔ <b>{n2}</b>\n"
        f"<i>Статус связи: {rtype}</i>\n"
        f"<blockquote expandable>{summary}\n\n"
        f"📜 <b>История моментов:</b>\n{ev_lines}</blockquote>"
    )
    markup = InlineKeyboardMarkup([
        [InlineKeyboardButton("⬅️ К связям", callback_data=f"lore:cview:{lid1}:relations:0:{clicker_tg_id}"),
         InlineKeyboardButton("📖 К истории персонажа", callback_data=f"lore:cview:{lid1}:history:0:{clicker_tg_id}")]
    ])
    return text_out, markup


def transfer_character_and_lore(chat_id, lore_id, new_tg_user_id):
    """Переносит анкету и весь лор персонажа с одного игрока на другого (только для админов)."""
    old_uid, c_idx, char_obj = find_char_by_lore_id(chat_id, lore_id)
    if not char_obj:
        return False, "Персонаж не найден."

    new_uid = f"{chat_id}:{int(new_tg_user_id)}"
    if old_uid == new_uid:
        return False, "Этот персонаж уже принадлежит данному пользователю."

    # Забираем у старого владельца
    remove_character(old_uid, c_idx)
    # Добавляем новому владельцу
    add_character(new_uid, char_obj)
    new_chars = get_characters(new_uid)
    if len(new_chars) == 1:
        set_active_character(new_uid, 0)

    # Обновляем owner_uid в лоре персонажа (отношения по lore_id сохраняются автоматически!)
    db_lore = load_char_lore_db(chat_id)
    if lore_id in db_lore["characters"]:
        db_lore["characters"][lore_id]["owner_uid"] = new_uid
        save_char_lore_db(chat_id, db_lore)

    return True, char_obj.get("name", "Персонаж")


# ==========================
# Команда «Что происходит?» (/сцена) на MODEL_LITE с кэшем
# ==========================

def is_scene_query(lower_text):
    triggers = [
        "/сцена", "/что_происходит",
        "катя что происходит", "катя, что происходит",
        "катя а что происходит", "катя, а что происходит",
        "катя где все", "катя, где все",
        "катя а где кто", "катя, а где кто",
        "катя кто где", "катя, кто где",
        "катя где сейчас все", "катя, где сейчас все",
    ]
    return any(lower_text == t or lower_text.startswith(t + " ") or lower_text.startswith(t + "?") for t in triggers)


async def generate_scene_summary(chat_id, requester_char, active_duels_dict=None):
    gender = str(requester_char.get("gender", "")).lower() if requester_char else ""
    dear = "дорогой" if any(w in gender for w in ["муж", "м", "мужской", "парень", "мальчик"]) else "дорогая"

    rp_hist = get_memory(f"rp:{chat_id}")
    marker = f"{len(rp_hist)}::{rp_hist[-1][:80] if rp_hist else ''}"
    cached = SCENE_SUMMARY_CACHE.get(int(chat_id))
    if cached and cached.get("marker") == marker:
        return f"// Ну смотри, {dear}...\n\n{cached['text']}"

    if not rp_hist:
        return f"// Ну смотри, {dear}, в ролевой пока тишина — свежих сцен ещё не было."

    recent_posts = "\n".join(str(x) for x in rp_hist[-14:])
    duel_note = ""
    if active_duels_dict:
        d_lines = [f"{d['p1_name']} против {d['p2_uname']}" for d in active_duels_dict.values()]
        if d_lines:
            duel_note = "\nАктивные дуэли сейчас: " + "; ".join(d_lines)

    prompt = f"""
Ты — императрица Екатерина II. На основе последних ролевых постов сделай КОРОТКУЮ, понятную сводку на русском языке:
- Кто из персонажей сейчас активен в сцене,
- В каких локациях они находятся,
- Что именно сейчас происходит.
НЕ начинай с приветствий, просто выдай саму сводку (4–7 предложений, со списком локаций/участников).
{duel_note}

Последние посты ролевой:
\"\"\"
{recent_posts}
\"\"\"
"""
    ans, err = await generate_gemini_text_safe(prompt, model_name=MODEL_LITE, fallback_to_lite=False)
    if err or not ans:
        return f"// Прости, {dear}, вестовые с докладом о сцене заблудились по дороге."

    ans = re.sub(r'\*\*(.+?)\*\*', r'<b>\1</b>', ans).strip()
    SCENE_SUMMARY_CACHE[int(chat_id)] = {"marker": marker, "text": ans}
    return f"// Ну смотри, {dear}...\n\n{ans}"


# ==========================
# Авто-ловля дуэлей в ролке (Оба подтверждают + 1 час тишины)
# ==========================

_DUEL_PREFILTER_STEMS = ("дуэл", "барьер", "перчатк", "секундант", "сатисфакц", "стрелятьс")


def touch_pending_duel_activity(chat_id, tg_user_id):
    """Обновляет время последней активности, если кто-то из двух участников дуэли написал в чат."""
    now = time.time()
    for d in PENDING_AUTO_DUELS.values():
        if d["chat_id"] == int(chat_id) and int(tg_user_id) in (d["p1_tg_id"], d["p2_tg_id"]):
            d["last_activity_at"] = now


async def maybe_detect_rp_duel(chat_id, challenger_uid, challenger_tg_id, challenger_char, rp_text, bot, active_duels_dict):
    """Проверяет РП-пост на прямой вызов к дуэли и шлёт кнопки обоим участникам."""
    if not challenger_char:
        return
    low = rp_text.lower()
    if not any(st in low for st in _DUEL_PREFILTER_STEMS):
        return
    if challenger_uid in active_duels_dict:
        return

    # Не дублируем, если по этой паре уже висит приглашение
    for pd in PENDING_AUTO_DUELS.values():
        if pd["chat_id"] == int(chat_id) and pd["p1_tg_id"] == int(challenger_tg_id):
            return

    all_chars = _get_all_chars_in_chat(chat_id)
    candidates = [c.get("name") for u, _, c in all_chars if u != challenger_uid and c.get("name")]
    if not candidates:
        return

    prompt = f"""
Проверь этот ролевой пост: вызывает ли персонаж {challenger_char.get('name')} прямо СЕЙЧАС другого персонажа на дуэль?
Пост:
\"\"\"
{rp_text[:900]}
\"\"\"
Возможные персонажи в чате: {', '.join(candidates)}

ПРАВИЛА:
1. Если это просто воспоминание о прошлом, шутка, упоминание слова «дуэль» без реального вызова к поединку — is_challenge=false!
2. Только если это прямой ролевой вызов на дуэль / бросок перчатки конкретному оппоненту — is_challenge=true и точное имя оппонента из списка.

Ответь СТРОГО JSON:
{{"is_challenge": false, "target_name": ""}}
"""
    raw, err = await generate_gemini_text_safe(prompt, model_name=MODEL_LITE, fallback_to_lite=False)
    data = parse_json_from_gemini(raw) if raw and not err else None
    if not isinstance(data, dict) or not data.get("is_challenge"):
        return

    t_name = str(data.get("target_name") or "").strip()
    found = _find_char_in_chat(chat_id, t_name)
    if not found:
        return
    target_uid, target_char = found[0]
    if target_uid == challenger_uid:
        return

    target_tg_id = int(target_uid.split(":")[1])
    req_id = _new_id("aduel")
    now = time.time()

    p1_name = challenger_char.get("name", "Вызывающий")
    p2_name = target_char.get("name", "Вызванный")
    p1_link = f'<a href="tg://user?id={challenger_tg_id}">{html.escape(p1_name)}</a>'
    p2_link = f'<a href="tg://user?id={target_tg_id}">{html.escape(p2_name)}</a>'

    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("⚔️ Да, ведём дуэль (0/2)", callback_data=f"aduel:yes:{req_id}"),
            InlineKeyboardButton("🕊️ Нет, обошлось", callback_data=f"aduel:no:{req_id}"),
        ]
    ])
    sent = await bot.send_message(
        chat_id=chat_id,
        text=(
            f"// *Вскидывает бровь, вглядываясь в сцену*\n"
            f"Господа {p1_link} и {p2_link}, кажется, дело дошло до барьера! Вы действительно начинаете дуэль?\n"
            f"<i>(Нажать могут только вы двое; если оба промолчите час — вызов аннулируется.)</i>"
        ),
        reply_markup=kb,
        parse_mode="HTML"
    )
    PENDING_AUTO_DUELS[req_id] = {
        "chat_id": int(chat_id),
        "message_id": sent.message_id,
        "p1_uid": challenger_uid,
        "p1_tg_id": int(challenger_tg_id),
        "p1_name": p1_name,
        "p2_uid": target_uid,
        "p2_tg_id": int(target_tg_id),
        "p2_name": p2_name,
        "confirmed": set(),
        "created_at": now,
        "last_activity_at": now,
    }


async def cleanup_expired_pending_duels(bot):
    """Отменяет неактивные вызовы на дуэль через 1 час молчания участников."""
    now = time.time()
    for req_id, d in list(PENDING_AUTO_DUELS.items()):
        if now - d.get("last_activity_at", now) >= DUEL_CONFIRM_TIMEOUT_SEC:
            PENDING_AUTO_DUELS.pop(req_id, None)
            try:
                await bot.edit_message_text(
                    chat_id=d["chat_id"],
                    message_id=d["message_id"],
                    text=(
                        f"// Прошёл целый час, а {html.escape(d['p1_name'])} и {html.escape(d['p2_name'])} так и не вышли к барьеру. "
                        f"Автовызов снят — если надумаете стреляться, вызовите сами через /дуэль."
                    ),
                    parse_mode="HTML"
                )
            except Exception:
                pass


# ==========================
# Откат ролевого поста («Катя, забудь про это»)
# ==========================

def is_rollback_trigger(lower_text):
    return any(p in lower_text for p in [
        "катя забудь про это", "катя, забудь про это",
        "катя откати это", "катя, откати это",
    ])


def execute_rp_rollback(chat_id, target_msg_id, target_text_fallback="", active_duels_dict=None):
    """Вычищает ролевой пост из памяти rp:{chat_id} и из дуэльного буфера."""
    key = f"rp:{chat_id}"
    hist = get_memory(key)
    removed = False
    tag_prefix = f"[msg:{target_msg_id}]"

    new_hist = []
    for item in hist:
        s = str(item)
        if target_msg_id and tag_prefix in s:
            removed = True
            continue
        new_hist.append(item)

    if not removed and target_text_fallback:
        needle = target_text_fallback.strip()[:60]
        if needle:
            for idx in range(len(new_hist) - 1, -1, -1):
                if needle in str(new_hist[idx]):
                    new_hist.pop(idx)
                    removed = True
                    break

    if removed:
        USER_MEMORY[key] = new_hist
        save_memory(key)
        SCENE_SUMMARY_CACHE.pop(int(chat_id), None)

    if active_duels_dict and target_text_fallback:
        needle = target_text_fallback.strip()[:60]
        if needle:
            for d_data in active_duels_dict.values():
                posts = d_data.get("posts", [])
                for idx in range(len(posts) - 1, -1, -1):
                    if needle in str(posts[idx]):
                        posts.pop(idx)
                        removed = True
                        break

    return removed


def format_rel_delta_footer(rel_deltas):
    """Формирует плашку изменений отношения Екатерины II в цитате."""
    if not isinstance(rel_deltas, dict):
        return ""

    fields = [
        ("aff", "❤️ Симпатия"),
        ("resp", "👑 Уважение"),
        ("tr", "🔐 Доверие"),
        ("gr", "⚡ Обида"),
    ]
    parts = []
    for key, label in fields:
        val = int(rel_deltas.get(key) or 0)
        if val != 0:
            sign = f"+{val}" if val > 0 else str(val)
            parts.append(f"{label} {sign}")

    if not parts:
        return ""

    return f"\n\n<blockquote>📊 <b>Отношение:</b> {' · '.join(parts)}</blockquote>"