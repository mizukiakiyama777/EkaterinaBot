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

RP_MEMORY_LIMIT = 45       # Порог сжатия ролки
RP_KEEP_RECENT = 18        # Сколько свежих РП-постов оставлять
RP_POST_MAX_LEN = 2200     # Макс длина сохраняемого поста в ленте РП
FLOOD_MEMORY_LIMIT = 60    # Порог сжатия флуда
FLOOD_KEEP_RECENT = 25     # Сколько свежих сообщений флуда оставлять

DUEL_CONFIRM_TIMEOUT_SEC = 3600  # 1 час тишины до авто-отмены неактивного вызова
MISMATCH_COOLDOWN_SEC = 7200     # Повторная проверка несовпадения роли не чаще раза в 2 часа

# Временные буферы в оперативке
RECENT_UNMATCHED_RP = {}   # user_key -> list of {"text": str, "ts": float}
MISMATCH_COOLDOWN = {}     # user_key -> float (ts последнего уведомления)
LAST_RP_POST_META = {}     # (chat_id, tg_user_id) -> {"ts": float, "msg_id": int, "char_name": str, "len": int}
SCENE_SUMMARY_CACHE = {}   # chat_id -> {"marker": str, "text": str}
PENDING_AUTO_DUELS = {}    # duel_req_id -> dict
PENDING_ROLLBACKS = {}     # rb_id -> dict

_LORE_KV_CACHE = {}


def _get_msk_now():
    return datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=3)))


def _today_tag():
    return _get_msk_now().strftime("%d.%m.1838")


def _now_msk_time_tag():
    return _get_msk_now().strftime("%d.%m.1838 %H:%M МСК")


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
    """Структурирует канон из lore.txt один раз в раздел 'canon'."""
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
1. НИЧЕГО НЕ ВЫДУМЫВАЙ от себя! Сохрани все факты, названия и правила из исходного текста.
2. Можно использовать аккуратные списки (•) и <b>жирные акценты</b>.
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


def _normalize_visibility(vis):
    v = str(vis or "public").lower().strip()
    if v in ("secret", "тайно", "тайный", "секрет", "секретно"):
        return "secret"
    if v in ("local", "локально", "узкий", "местный"):
        return "local"
    return "public"


def add_world_lore_entry(chat_id, section, text_val, date_str=None, title=None, visibility="public"):
    wl = load_world_lore(chat_id)
    if section not in ("chronicle", "grand_major", "grand_balls", "grand_scandals", "rumors", "canon"):
        section = "chronicle"
    vis = _normalize_visibility(visibility)
    entry = {
        "id": _new_id("wl"),
        "date": date_str or _today_tag(),
        "text": text_val.strip(),
        "visibility": vis,
    }
    if section == "canon":
        entry["title"] = (title or f"Дополнение от {entry['date']}").strip()

    existing = wl[section]
    if existing and existing[-1].get("text", "").strip().lower() == entry["text"].lower():
        return wl
    existing.append(entry)

    if section == "rumors" and len(existing) > 45:
        wl[section] = existing[-45:]
    elif section == "chronicle" and len(existing) > 70:
        wl[section] = existing[-70:]

    save_world_lore(chat_id, wl)
    return wl


def get_world_lore_for_prompt(chat_id, include_canon=False, include_secrets=False):
    """Краткая выжимка живого лора мира для промптов Кати и Газеты (без утечки тайных фактов!)."""
    wl = load_world_lore(chat_id)
    lines = []

    def _vis_ok(e):
        if include_secrets:
            return True
        return e.get("visibility", "public") != "secret"

    maj = [e for e in wl["grand_major"] if _vis_ok(e)][-6:]
    bal = [e for e in wl["grand_balls"] if _vis_ok(e)][-4:]
    scn = [e for e in wl["grand_scandals"] if _vis_ok(e)][-5:]
    chr_l = [e for e in wl["chronicle"] if _vis_ok(e)][-8:]
    rum = [e for e in wl["rumors"] if e.get("visibility", "public") == "public"][-6:]

    if maj:
        lines.append("Масштабные события ролевой:\n" + "\n".join(f"• [{e.get('date')}] {e['text']}" for e in maj))
    if bal:
        lines.append("Недавние балы:\n" + "\n".join(f"• [{e.get('date')}] {e['text']}" for e in bal))
    if scn:
        lines.append("Громкие скандалы:\n" + "\n".join(f"• [{e.get('date')}] {e['text']}" for e in scn))
    if chr_l:
        lines.append("Хроника ролевой:\n" + "\n".join(f"• [{e.get('date')}] {e['text']}" for e in chr_l))
    if rum:
        lines.append("Столичные новости и слухи:\n" + "\n".join(f"• [{e.get('date')}] {e['text']}" for e in rum))
    if include_canon and wl["canon"]:
        lines.append("Канон мира 1838:\n" + "\n".join(f"• {e.get('title', '')}: {e['text'][:400]}" for e in wl["canon"][:6]))
    return "\n\n".join(lines) if lines else "В живой хронике ролевой пока ещё пусто."


def build_public_rumors_digest(chat_id, businesses_list=None):
    """Анти-МГ дайджест: ТОЛЬКО публичная молва и общеизвестные события Петербурга (никаких тайн!)."""
    wl = load_world_lore(chat_id)
    blocks = []

    pub_rumors = [e for e in wl.get("rumors", []) if e.get("visibility", "public") == "public"][-10:]
    if pub_rumors:
        lines = "\n".join(f"• <b>[{html.escape(str(e.get('date', '1838')))}]</b> {html.escape(e['text'])}" for e in reversed(pub_rumors))
        blocks.append(f"🗣️ <b>Столичные сплетни (гудит весь свет):</b>\n{lines}")

    pub_scandals = [e for e in wl.get("grand_scandals", []) if e.get("visibility", "public") == "public"][-5:]
    if pub_scandals:
        lines = "\n".join(f"• <b>[{html.escape(str(e.get('date', '1838')))}]</b> {html.escape(e['text'])}" for e in reversed(pub_scandals))
        blocks.append(f"🔥 <b>Громкие скандалы:</b>\n{lines}")

    pub_events = [e for e in (wl.get("grand_balls", [])[-3:] + wl.get("grand_major", [])[-4:]) if e.get("visibility", "public") == "public"]
    if pub_events:
        lines = "\n".join(f"• <b>[{html.escape(str(e.get('date', '1838')))}]</b> {html.escape(e['text'])}" for e in reversed(pub_events))
        blocks.append(f"🏛️ <b>События у всех на слуху:</b>\n{lines}")

    # Публичные слухи о персонажах
    all_db = load_characters()
    prefix = f"{chat_id}:"
    char_rumor_lines = []
    for uid, chars in all_db.items():
        if uid.endswith("_active") or not uid.startswith(prefix) or not chars:
            continue
        for c in chars:
            r_vis = c.get("rumor_visibility", {})
            for r_txt in c.get("changes", {}).get("rumors", []):
                if r_vis.get(r_txt, "public") == "public":
                    char_rumor_lines.append(f"• О <b>{html.escape(str(c.get('name', 'Герое')))}</b>: <i>{html.escape(r_txt)}</i>")
    if char_rumor_lines:
        blocks.append("👤 <b>Что шепчут о персонах света:</b>\n" + "\n".join(char_rumor_lines[-8:]))

    # Слухи из заведений
    if businesses_list:
        biz_lines = []
        for b in businesses_list:
            for br in (b.get("rumors") or [])[-2:]:
                biz_lines.append(f"• В <b>«{html.escape(str(b.get('name', 'Заведении')))}»</b>: <i>{html.escape(str(br))}</i>")
        if biz_lines:
            blocks.append("🍷 <b>Разговоры в заведениях:</b>\n" + "\n".join(biz_lines[-6:]))

    if not blocks:
        return (
            "<b>🗣️ ЧТО ИЗВЕСТНО СВЕТУ (АНТИ-МГ СВОДКА)</b>\n"
            "<blockquote expandable>Пока в столичном воздухе тишина — свежих открытых слухов и громких сплетен ещё не разошлось.</blockquote>"
        )

    body = "\n\n".join(blocks)
    if len(body) > 3400:
        body = body[:3390] + "..."
    return (
        "<b>🗣️ ЧТО ИЗВЕСТНО СВЕТУ (АНТИ-МГ СВОДКА)</b>\n"
        "<i>Всё, что ваш персонаж имеет полное право знать и обсуждать в РП:</i>\n"
        f"<blockquote expandable>{body}</blockquote>"
    )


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
    """Гарантирует постоянный lore_id у анкеты персонажа."""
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
        "court_nickname": "",       # Светское прозвище (только для Кати и игроков! НПС НЕ знают)
        "court_standing": "Светский нейтралитет",  # Положение: Фавор / Нейтралитет / Немилость / Опала
        "court_opinion_cache": None, # Кэш ролевого мнения при дворе (с sig!)
        "history": "",
        "sheet_history_src": "",
        "childhood": "",
        "wounds": [],
        "health_archive": [],
        "duels_lore": "",
        "reputation": {
            "appearance": "",
            "family": "",
            "status": "",
            "behavior": "",
            "summary": "",
        },
        "wealth_label": "",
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


def sync_char_sheet_to_lore(chat_id, user_id, char_obj):
    """
    Синхронизирует изменения из анкеты и /семья в char_lore (и убирает рассинхрон!).
    Вызывается после /изменить_анкету и при любом изменении family_bonds.
    """
    if not char_obj:
        return
    entry = get_or_create_char_lore_entry(chat_id, user_id, char_obj)
    lid = entry["lore_id"]
    db_lore = load_char_lore_db(chat_id)
    entry = db_lore["characters"].get(lid, entry)
    changed = False

    if entry.get("name") != char_obj.get("name"):
        entry["name"] = char_obj.get("name", "Безымянный")
        changed = True

    sheet_hist = str(char_obj.get("history") or "").strip()
    if sheet_hist and sheet_hist not in ("—", "-") and sheet_hist != entry.get("sheet_history_src", ""):
        if not entry.get("history") or entry.get("history") == entry.get("sheet_history_src") or "пока известно немного" in entry.get("history", ""):
            entry["history"] = sheet_hist
        else:
            if sheet_hist[:60] not in entry.get("history", ""):
                entry["history"] = (entry["history"] + f"\n\n• [Из анкеты] {sheet_hist}").strip()
        entry["sheet_history_src"] = sheet_hist
        changed = True

    est = str(char_obj.get("estate") or "").strip()
    if est and est not in ("—", "-") and (not entry.get("wealth_label") or entry.get("wealth_label") == "Не определено"):
        entry["wealth_label"] = est
        changed = True

    fam_txt = str(char_obj.get("family") or "").strip()
    if fam_txt and fam_txt not in ("—", "-"):
        rep_fam = entry.setdefault("reputation", {}).get("family", "")
        if not rep_fam or "уточняются" in rep_fam.lower():
            entry["reputation"]["family"] = fam_txt
            changed = True

    # Синхронизируем player-to-player узы из /семья -> char_lore["relations"]
    active_family_pair_keys = set()
    all_db_chars = load_characters()
    for b in char_obj.get("family_bonds", []):
        if b.get("type") != "player":
            continue
        t_uid = b.get("target_uid")
        t_name = b.get("name")
        if not t_uid:
            continue
        t_chars = all_db_chars.get(t_uid, [])
        t_char = None
        for tc in t_chars:
            if tc.get("name") == t_name:
                t_char = tc
                break
        if not t_char:
            continue
        lid2 = ensure_char_lore_id(t_uid, t_char)
        if not lid2 or lid2 == lid:
            continue
        pk = _pair_key(lid, lid2)
        active_family_pair_keys.add(pk)

        my_role = b.get("role", "Семья")
        rev_role = my_role
        for rb in t_char.get("family_bonds", []):
            if rb.get("type") == "player" and rb.get("name") == char_obj.get("name"):
                rev_role = rb.get("role", my_role)
                break
        rel_type_label = my_role if my_role == rev_role else f"{my_role} / {rev_role}"

        rel_rec = db_lore["relations"].get(pk, {
            "char1_id": lid,
            "char2_id": lid2,
            "type": rel_type_label,
            "summary": f"Официально зафиксированные узы: {char_obj.get('name')} ({rev_role}) и {t_char.get('name')} ({my_role}).",
            "events": [],
            "from_family_bond": True,
            "updated_at": time.time(),
        })
        rel_rec["type"] = rel_type_label
        rel_rec["from_family_bond"] = True
        bond_ev = f"Связаны узами ({rel_type_label})"
        if not any(bond_ev in e for e in rel_rec.get("events", [])):
            rel_rec.setdefault("events", []).append(f"[{_today_tag()}] {bond_ev}")
        rel_rec["updated_at"] = time.time()
        db_lore["relations"][pk] = rel_rec
        changed = True

    # Если узы с игроком были удалены в /семья и в relations не было других событий — убираем авто-запись
    for pk, rdata in list(db_lore["relations"].items()):
        if lid in (rdata.get("char1_id"), rdata.get("char2_id")) and rdata.get("from_family_bond") and pk not in active_family_pair_keys:
            other_evs = [e for e in rdata.get("events", []) if "Связаны узами" not in e]
            if not other_evs:
                db_lore["relations"].pop(pk, None)
            else:
                rdata["from_family_bond"] = False
                rdata["events"] = other_evs
                rdata["type"] = "Бывшие узы / Знакомые"
            changed = True

    # Сброс устаревшего кэша IC-мнения при изменении анкеты
    if changed:
        entry["court_opinion_cache"] = None
        db_lore["characters"][lid] = entry
        save_char_lore_db(chat_id, db_lore)


def process_wounds_healing(chat_id, user_id, char_obj):
    """Автоматически заживляет раны, чей срок вышел."""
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
            temp_list = char_obj.get("changes", {}).get("temporary", [])
            if w.get("title") in temp_list:
                temp_list.remove(w["title"])
            changed = True
        else:
            still_active.append(w)

    if changed:
        entry["wounds"] = still_active
        entry["health_archive"] = entry.get("health_archive", [])[-25:]
        entry["court_opinion_cache"] = None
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
    """Оценивает тяжесть травмы и рассчитывает средний срок заживления."""
    entry, _ = process_wounds_healing(chat_id, user_id, char_obj)
    existing_wounds = entry.get("wounds", [])
    existing_json = json.dumps(
        [{"id": w["id"], "title": w["title"], "severity": w["severity"], "chronic": w.get("chronic", False)} for w in existing_wounds],
        ensure_ascii=False
    )

    prompt = f"""
Ты — опытный петербургский лейб-медик 1838 года при дворе Екатерины II.
Персонаж: {char_obj.get('name')}
Новое событие о здоровье или ране: "{wound_text}"
Контекст: "{context_note}"
Текущие раны: {existing_json}

ЗАДАЧА:
1. Определи action = "add" | "update" | "heal".
2. Оцени тяжесть ("лёгкая", "средняя", "тяжёлая", "хроническая") и средний срок в днях (`days`):
   - царапина/синяк -> 1–2 дня
   - пулевое касательное/вывих -> 3–4 дня
   - глубокая рана/перелом/лихорадка -> 5–7 дней
   - врождённое/хроническое -> chronic: true, days: 0
3. Сформулируй краткое название (`title`) и пояснение (`notes`, 1 фраза).

Ответь СТРОГО JSON:
{{
  "action": "add",
  "target_id": "",
  "title": "Огнестрельная рана левого плеча",
  "severity": "средняя",
  "chronic": false,
  "days": 4,
  "notes": "Получена на дуэли, требуется покой."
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

    entry["court_opinion_cache"] = None
    db["characters"][entry["lore_id"]] = entry
    save_char_lore_db(chat_id, db)
    return entry, title, severity, days, chronic


async def initialize_character_lore_from_sheet(chat_id, user_id, char_obj, businesses_list=None):
    """Инициализирует базовый лор персонажа из его анкеты при первом открытии."""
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
2. Если данных о детстве нет — напиши "О детстве персонажа пока ничего не известно."
3. В "wealth_label" укажи краткую оценку достатка (2-4 слова).

Ответь СТРОГО чистым JSON:
{{
  "history": "текст общей истории",
  "childhood": "текст о детстве",
  "health_notes": "кратко про аллергии/недуги или ''",
  "rep_appearance": "что думают о внешности",
  "rep_family": "что думают о семье",
  "rep_status": "что думают о статусе",
  "rep_behavior": "что думают о характере",
  "wealth_label": "оценка достатка"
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

    entry["sheet_history_src"] = str(char_obj.get("history") or "").strip()
    entry["initialized"] = True
    db = load_char_lore_db(chat_id)
    db["characters"][entry["lore_id"]] = entry
    save_char_lore_db(chat_id, db)
    sync_char_sheet_to_lore(chat_id, user_id, char_obj)
    return load_char_lore_db(chat_id)["characters"].get(entry["lore_id"], entry)


def _find_char_in_chat(chat_id, name_query):
    """Ищет персонажей в чате по имени."""
    all_db = load_characters()
    prefix = f"{chat_id}:"
    q = name_query.lower().strip("«»\"'.,!? ")
    if not q:
        return []

    exact, partial = [], []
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
    """Вычисляет показатели светской славы, дуэлей, здоровья и богатства."""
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
# Мнения Каты: РОЛЕВОЕ (IC) и ЗА КУЛИСАМИ (OOC) + ПРОЗВИЩА
# ==========================

async def get_katya_character_opinion_text(char_obj, tg_user_id=None, force_refresh=False):
    """Личное мнение Екатерины II о собеседнике ЗА КУЛИСАМИ (во флуде/OOC)."""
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
Оцени собеседника в личном диалоге ЗА КУЛИСАМИ (во флуде / OOC) — живым, царским языком с лёгкой иронией.
Собеседник: {char_obj.get('name', 'Безымянный')}
Шкалы отношений: Симпатия {aff}, Уважение {resp}, Доверие {tr}, Обида {gr}
Подмеченные черты: {', '.join(rel.get('traits', [])) or 'пока присматриваюсь'}
Впечатление: {rel.get('impression', '')}

НАПИШИ КОРОТКО (4-6 строк):
1. Живая оценка собеседника с ходу.
2. <b>Что понравилось в общении:</b> (1 фраза).
3. <b>Что раздражает:</b> (1 фраза).
4. <b>Совет от Императрицы:</b> (как заслужить благосклонность в беседах).
Без markdown-звёздочек **, используй HTML <b> и <i>.
"""
    ans, err = await generate_gemini_text_safe(prompt, model_name=MODEL_LITE, fallback_to_lite=False)
    if err or not ans:
        ans = (
            f"<i>«Присматриваюсь я к вам, душа моя…»</i>\n\n"
            f"<b>Что понравилось:</b> Приятная вежливость в разговоре.\n"
            f"<b>Что раздражает:</b> Недосказанность.\n"
            f"<b>Совет от Императрицы:</b> Заглядывайте ко мне в гости чаще и будьте искренни!"
        )
    ans = re.sub(r'\*\*(.+?)\*\*', r'<b>\1</b>', ans).strip()
    rel["katya_opinion_cache"] = {"sig": sig, "text": ans}
    char_obj["katya_relationship"] = rel
    return ans


def _sanitize_telegram_html(raw_html):
    if not raw_html:
        return ""
    s = str(raw_html)
    s = re.sub(r'\*\*(.+?)\*\*', r'<b>\1</b>', s)
    s = re.sub(r'</?(?:h[1-6]|div|span|ul|ol)\s*[^>]*>', '', s, flags=re.IGNORECASE)
    s = re.sub(r'<li\s*[^>]*>', '• ', s, flags=re.IGNORECASE)
    s = re.sub(r'</li>', '\n', s, flags=re.IGNORECASE)
    s = re.sub(r'</?p\s*[^>]*>', '\n\n', s, flags=re.IGNORECASE)
    s = re.sub(r'<br\s*/?>', '\n', s, flags=re.IGNORECASE)
    s = re.sub(r'\n{3,}', '\n\n', s).strip()
    return s


async def get_katya_ic_opinion_text(chat_id, target_uid, char_obj, force_refresh=False):
    """
    Генерирует и кэширует РОЛЕВОЕ мнение Екатерины II при дворе (IC) + СВЕТСКОЕ ПРОЗВИЩЕ.
    (Прозвище знают ТОЛЬКО Катя и игроки, НПС о нём ничего не знают!).
    """
    entry = get_or_create_char_lore_entry(chat_id, target_uid, char_obj)
    stats = char_obj.get("stats") or {}
    changes = char_obj.get("changes") or {}
    hist_val = entry.get("history") or ""
    wounds_val = entry.get("wounds") or []
    duels_lore_val = entry.get("duels_lore") or ""
    rep_val = entry.get("reputation") or {}
    fam_bonds_val = char_obj.get("family_bonds") or []

    sig = (
        f"v2|{char_obj.get('name')}|{char_obj.get('title')}|{char_obj.get('estate')}|"
        f"{len(hist_val)}|{len(wounds_val)}|"
        f"{stats.get('duels_won', 0)}|{stats.get('duels_lost', 0)}|{len(duels_lore_val)}|"
        f"{len(changes.get('rumors') or [])}|{len(changes.get('tragedies') or [])}|"
        f"{len(changes.get('permanent') or [])}|{len(fam_bonds_val)}"
    )

    cached = entry.get("court_opinion_cache")
    if not force_refresh and isinstance(cached, dict) and cached.get("sig") == sig and cached.get("text"):
        return _sanitize_telegram_html(cached["text"]), entry.get("court_nickname", ""), entry.get("court_standing", "Светский нейтралитет")

    history_snip = str(hist_val)[:400]
    duels_snip = str(duels_lore_val)[:220]
    rep_snip = str(rep_val.get("behavior") or "")[:220]
    wounds_cnt = len(wounds_val)
    rumors_snip = ", ".join((changes.get("rumors") or [])[-4:]) or "без особых сплетен"

    prompt = f"""
Ты — императрица Екатерина II (Санкт-Петербург 1838 года).
Оцени дворянина/горожанина СТРОГО В РАМКАХ РОЛЕВОЙ ИГРЫ И ЕГО ДЕЛ ПРИ ДВОРЕ (IC). Никакого флуда и ООС!
Персонаж: {char_obj.get('name')} ({char_obj.get('title', '—')}, {char_obj.get('estate', '—')})
Характер из анкеты: {char_obj.get('personality', '—')}
Деяния, история и повадки: {history_snip or 'Служит отечеству'}
Дуэли: побед {stats.get('duels_won', 0)}, поражений {stats.get('duels_lost', 0)}. Летопись: {duels_snip or 'нет'}
Поведение и молва: {rep_snip or 'Держится по уставу'} | Слухи: {rumors_snip}
Активных ранений: {wounds_cnt}

ТВОЯ ЗАДАЧА:
1. Придумай или обнови меткое светское прозвище в кавычках (2-4 слова, например «Гроза дуэлей с Мойки», «Муза столичных балов», «Холодный лис»). НПС его не знают — это секретный светский эпитет между тобой и игроками!
2. Определи статус при дворе: "Особый фавор" | "Светский нейтралитет" | "Холодная немилость" | "Царская опала".
3. Напиши вердикт от лица Екатерины II (живой царский стиль, с лёгкой иронией). Используй ТОЛЬКО теги <b> и <i> (БЕЗ <br>, <p>, <div>):
- 👑 <b>Мнение Государыни:</b> (2-3 предложения о ролевых делах героя)
- 🍷 <b>Что ценит Двор:</b> (1 фраза)
- ⚡ <b>Чем рискует при дворе:</b> (1 фраза)

Ответь СТРОГО чистым JSON:
{{
  "nickname": "«...»",
  "standing": "Светский нейтралитет",
  "opinion_html": "текст вердикта с тегами <b> и <i>"
}}
"""
    raw, err = await generate_gemini_text_safe(prompt, model_name=MODEL_LITE, fallback_to_lite=False)
    data = parse_json_from_gemini(raw) if raw and not err else None

    if isinstance(data, dict):
        nick = str(data.get("nickname") or entry.get("court_nickname") or "").strip()
        stand = str(data.get("standing") or "Светский нейтралитет").strip()
        op_text = _sanitize_telegram_html(data.get("opinion_html") or "Государыня внимательно следит за деяниями сего дворянина при дворе.")
    else:
        nick = entry.get("court_nickname") or "«Придворная загадка»"
        stand = "Светский нейтралитет"
        op_text = "<b>Мнение Государыни:</b> Присматриваюсь к вашим поступкам при дворе, душа моя."

    entry["court_nickname"] = nick
    entry["court_standing"] = stand
    entry["court_opinion_cache"] = {"sig": sig, "text": op_text}
    db_lore = load_char_lore_db(chat_id)
    db_lore["characters"][entry["lore_id"]] = entry
    save_char_lore_db(chat_id, db_lore)

    return op_text, nick, stand


async def get_katya_relationship_gossip(chat_id, lid1, lid2):
    """Катя сплетничает и выдаёт царский вердикт об отношениях двух конкретных персонажей."""
    db_lore = load_char_lore_db(chat_id)
    pk = _pair_key(lid1, lid2)
    rdata = db_lore.get("relations", {}).get(pk, {})

    _, _, ch1 = find_char_by_lore_id(chat_id, lid1)
    _, _, ch2 = find_char_by_lore_id(chat_id, lid2)
    n1 = ch1.get("name", "Персонаж 1") if ch1 else "Персонаж 1"
    n2 = ch2.get("name", "Персонаж 2") if ch2 else "Персонаж 2"

    events_str = "\n".join(rdata.get("events", [])[-6:]) or "Недавно замечены вместе."
    summary_str = rdata.get("summary", "Связь между ними формируется.")
    rel_type = rdata.get("type", "Знакомство")

    prompt = f"""
Ты — императрица Екатерина II (Петербург 1838 года).
К тебе дошли светские вести об отношениях двух персонажей: {n1} и {n2}.
Характер связи: {rel_type}
Суть их отношений: {summary_str}
События между ними:
{events_str}

ТВОЯ ЗАДАЧА:
Выдай живой, язвительный, наблюдательный сплетнический комментарий от Екатерины II:
- Как они смотрятся вместе?
- Кто кем вертит или кто кого погубит?
- Одобряет ли корона этот союз/дружбу/вражду или это сулит скандал?
Начни с живого вздоха или жеста («// *Обмахивается веером*...»). Используй теги <b> и <i>. До 5–7 предложений.
"""
    ans, err = await generate_gemini_text_safe(prompt, model_name=MODEL_LITE, fallback_to_lite=False)
    if err or not ans:
        return f"// *Поправляет перстень* О связи {n1} и {n2} в свете шепчутся разное, но корона пока воздержится от скоропалительных суждений."

    return re.sub(r'\*\*(.+?)\*\*', r'<b>\1</b>', ans).strip()


# ==========================
# Классификация: Ролка vs Флуд и доклейка длинных постов
# ==========================

_FLOOD_SLANG_WORDS = {
    "ахах", "ахаха", "хаха", "лол", "кек", "хз", "спс", "пж", "пжлст", "кст", "кста",
    "щас", "пон", "жиза", "бро", "чел", "мб", "норм", "имхо", "крч", "ок", "оки", "го ",
    "ладн", "лан", "блин", "офтоп", "оффтоп", "админ", "мут", "варн", "кик", "пинг", "реп",
    "бот ", "лагает", "дискорд", "тг", "вк ", "рандом", "крч", "хз", "ор ", "ору"
}


def is_recent_rp_continuation(chat_id, tg_user_id, text):
    """Определяет, является ли короткое сообщение хвостом только что отправленного длинного РП-поста."""
    if not text:
        return False
    raw = text.strip()
    low = raw.lower()
    if low.startswith(("/", "//", "((", "))", "!", "*офф*", "[офф]", "(офф")):
        return False
    if "http://" in low or "https://" in low or "t.me/" in low:
        return False
    if any(w in low for w in _FLOOD_SLANG_WORDS):
        return False

    meta = LAST_RP_POST_META.get((int(chat_id), int(tg_user_id)))
    if not meta:
        return False
    if time.time() - meta["ts"] > 90:
        return False
    # Если предыдущий пост был длинным (близко к разбитию ТГ) — склеиваем!
    return meta.get("len", 0) >= 1500


def classify_and_split_group_message(text, valid_commands):
    raw = (text or "").strip()
    if not raw:
        return "flood", "", ""

    low = raw.lower()

    if any(low.startswith(cmd) for cmd in valid_commands) or low.startswith("/start"):
        return "command", "", ""

    if low.startswith("/") and not low.startswith("//"):
        return "flood", "", raw

    if low.startswith(("//", "((", "))", "!", "*офф*", "[офф]", "(офф", "офф:", "оффтоп")):
        return "flood", "", raw

    lines = raw.split("\n")
    rp_lines, flood_lines = [], []
    for ln in lines:
        ln_s = ln.strip()
        ln_low = ln_s.lower()
        if ln_low.startswith(("//", "((", "))", "*офф*", "[офф]", "(офф")):
            flood_lines.append(ln_s)
        else:
            rp_lines.append(ln)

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

    if has_slang and len(raw) < 150:
        return "flood", "", raw

    if len(raw) >= 130:
        return "rp", raw, ""

    return "flood", "", raw


def detect_rp_character_for_user(user_id, rp_text):
    """
    Определяет, за какого из персонажей игрока написан пост:
    1) Учитывает префиксы (Имя: / [Имя]), полные слова, основы и сокращения с заглавной буквы (Клео -> Клеопатра).
    2) Если в одном посте упомянуты оба своих персонажа (Риккардо и Клео) — выбирает того,
       чьё имя встретилось РАНЬШЕ в посте (или активного при совпадении позиции).
    """
    chars = get_characters(user_id)
    if not chars:
        return None, False

    db = load_characters()
    act_idx = db.get(user_id + "_active", 0)
    if not isinstance(act_idx, int) or not (0 <= act_idx < len(chars)):
        act_idx = 0
    active_char = chars[act_idx]

    t_low = rp_text.lower()
    # Извлекаем все слова с заглавной буквы >= 4 букв (или >= 3, если стоят в начале/после *) для ловли сокращений типа Клео
    cap_words = [(m.start(), m.group(0).lower()) for m in re.finditer(r'\b[А-ЯЁA-Z][а-яёa-z]{2,}\b', rp_text)]

    matched = []  # (first_pos, is_not_active, char_obj)
    for c in chars:
        cname = str(c.get("name", "")).strip()
        if not cname:
            continue

        best_pos = None
        name_parts = [p.lower().strip(".,!?«»\"'") for p in cname.split() if len(p.strip(".,!?«»\"'")) >= 3]
        aliases = [str(a).lower().strip() for a in c.get("aliases", []) if len(str(a).strip()) >= 3]

        for p in name_parts + aliases:
            stem = p[:-2] if len(p) >= 7 else (p[:-1] if len(p) >= 5 else p)
            m = re.search(rf'\b{re.escape(stem)}[а-яёa-z]*\b', t_low)
            if m:
                if best_pos is None or m.start() < best_pos:
                    best_pos = m.start()

        # Проверка сокращений с заглавной буквы (например «Клео» для «Клеопатра»)
        if best_pos is None and name_parts:
            first_name = name_parts[0]
            for pos_w, cw in cap_words:
                if len(cw) >= 3 and first_name.startswith(cw) and cw not in ("она", "оно", "они", "его", "ему", "как", "что", "это", "или", "при", "под", "над"):
                    best_pos = pos_w
                    break

        if best_pos is not None:
            is_not_active = 0 if c.get("name") == active_char.get("name") else 1
            matched.append((best_pos, is_not_active, c))

    if matched:
        matched.sort(key=lambda x: (x[0], x[1]))
        return matched[0][2], True

    return active_char, False


def record_unmatched_rp_post(user_id, rp_text, tg_name):
    lst = RECENT_UNMATCHED_RP.setdefault(user_id, [])
    lst.append({"text": rp_text[:500], "ts": time.time(), "tg_name": tg_name})
    if len(lst) > 3:
        RECENT_UNMATCHED_RP[user_id] = lst[-3:]


async def check_rp_identity_mismatch(user_id, char_obj, force_after_creation=False):
    now = time.time()
    last_ts = MISMATCH_COOLDOWN.get(user_id, 0)
    if not force_after_creation and (now - last_ts) < MISMATCH_COOLDOWN_SEC:
        return None

    recent = RECENT_UNMATCHED_RP.get(user_id)
    if not recent:
        return None

    rp_sample = "\n---\n".join(item["text"] for item in recent[-2:])

    if not char_obj:
        MISMATCH_COOLDOWN[user_id] = now
        RECENT_UNMATCHED_RP.pop(user_id, None)
        return (
            "// Постойте, душа моя! Я видела, как вы уже отыгрывали в зале, но вашей анкеты у меня до сих пор нет. "
            "Не сочтите за труд — подайте анкету через /новая_анкета, чтобы я знала, как вас величать!"
        )

    prompt = f"""
Проверь, соответствует ли ролевой пост игрока его активной анкете (имя и пол).
Анкета: Имя: {char_obj.get('name', '—')}, Пол: {char_obj.get('gender', '—')}
Пост игрока:
\"\"\"
{rp_sample}
\"\"\"

Если в посте явно другой пол или другое имя действующего героя — верни mismatch=true. Иначе false.
Ответь СТРОГО JSON: {{"mismatch": false, "rp_clue": ""}}
"""
    raw, err = await generate_gemini_text_safe(prompt, model_name=MODEL_LITE, fallback_to_lite=False)
    data = parse_json_from_gemini(raw) if raw and not err else None
    MISMATCH_COOLDOWN[user_id] = now

    if isinstance(data, dict) and data.get("mismatch"):
        clue = str(data.get("rp_clue") or "другого персонажа").strip()
        RECENT_UNMATCHED_RP.pop(user_id, None)
        return (
            f"// Анкетка хороша, милая, но я заметила, что вы отыгрывали за <i>{html.escape(clue)}</i>, "
            f"а активным сейчас стоит <b>{html.escape(char_obj.get('name', 'другой персонаж'))}</b>. "
            f"Если персонажей несколько — не забывайте переключаться через /мои_персонажи или добавить второго через /новая_анкета!"
        )
    return None


# ==========================
# Запись, склейка, редактирование и сжатие памяти
# ==========================

def append_group_rp_message(chat_id, char_name, rp_text, msg_id=None, tg_user_id=None):
    key = f"rp:{chat_id}"
    hist = get_memory(key)
    snippet = rp_text.strip()
    now = time.time()

    # Склейка многочастного длинного РП-поста от одного игрока (Часть 1/2 + Часть 2/2)
    if tg_user_id is not None and msg_id is not None:
        meta = LAST_RP_POST_META.get((int(chat_id), int(tg_user_id)))
        if meta and (now - meta["ts"] <= 90) and meta.get("len", 0) >= 1500 and meta.get("char_name") == char_name:
            prev_tag = f"[msg:{meta['msg_id']}]"
            for idx in range(len(hist) - 1, -1, -1):
                if prev_tag in str(hist[idx]):
                    combined = f"[msg:{msg_id}] " + str(hist[idx]) + "\n" + snippet
                    if len(combined) > RP_POST_MAX_LEN + 120:
                        combined = combined[:RP_POST_MAX_LEN + 117] + "..."
                    hist[idx] = combined
                    LAST_RP_POST_META[(int(chat_id), int(tg_user_id))] = {
                        "ts": now,
                        "msg_id": msg_id,
                        "char_name": char_name,
                        "len": meta["len"] + len(snippet),
                    }
                    SCENE_SUMMARY_CACHE.pop(int(chat_id), None)
                    return

    tag = f"[msg:{msg_id}] " if msg_id else ""
    if len(snippet) > RP_POST_MAX_LEN:
        snippet = snippet[:RP_POST_MAX_LEN - 3] + "..."
    hist.append(f"{tag}[{_now_msk_time_tag()} | {char_name}]: {snippet}")

    if tg_user_id is not None and msg_id is not None:
        LAST_RP_POST_META[(int(chat_id), int(tg_user_id))] = {
            "ts": now,
            "msg_id": msg_id,
            "char_name": char_name,
            "len": len(rp_text.strip()),
        }
    SCENE_SUMMARY_CACHE.pop(int(chat_id), None)


def update_group_rp_message(chat_id, msg_id, char_name, new_rp_text):
    """Обновляет отредактированный РП-пост в памяти, сохраняя исходную метку времени."""
    key = f"rp:{chat_id}"
    hist = get_memory(key)
    tag_needle = f"[msg:{msg_id}]"
    snippet = new_rp_text.strip()
    if len(snippet) > RP_POST_MAX_LEN:
        snippet = snippet[:RP_POST_MAX_LEN - 3] + "..."

    for idx in range(len(hist) - 1, -1, -1):
        s = str(hist[idx])
        if tag_needle in s:
            tags = " ".join(re.findall(r'\[msg:\d+\]', s))
            m_hdr = re.search(r'\[([^\]]+?\|[^\]]+?)\]:', s)
            if m_hdr:
                time_part = m_hdr.group(1).split("|")[0].strip()
                hdr = f"[{time_part} | {char_name}]"
            else:
                hdr = f"[{_now_msk_time_tag()} | {char_name}]"
            hist[idx] = f"{tags} {hdr}: {snippet}".strip()
            USER_MEMORY[key] = hist
            save_memory(key)
            SCENE_SUMMARY_CACHE.pop(int(chat_id), None)
            return True
    return False


def append_group_flood_message(chat_id, speaker_label, flood_text, msg_id=None):
    key = f"flood:{chat_id}"
    hist = get_memory(key)
    tag = f"[msg:{msg_id}] " if msg_id else ""
    snippet = flood_text.strip()
    if len(snippet) > 450:
        snippet = snippet[:447] + "..."
    hist.append(f"{tag}[{_get_msk_now().strftime('%H:%M МСК')} | {speaker_label}]: {snippet}")
    SCENE_SUMMARY_CACHE.pop(int(chat_id), None)


def update_group_flood_message(chat_id, msg_id, speaker_label, new_flood_text):
    key = f"flood:{chat_id}"
    hist = get_memory(key)
    tag_needle = f"[msg:{msg_id}]"
    snippet = new_flood_text.strip()
    if len(snippet) > 450:
        snippet = snippet[:447] + "..."
    for idx in range(len(hist) - 1, -1, -1):
        s = str(hist[idx])
        if tag_needle in s:
            hist[idx] = f"[msg:{msg_id}] [{_get_msk_now().strftime('%H:%M МСК')} | {speaker_label}]: {snippet}"
            USER_MEMORY[key] = hist
            save_memory(key)
            SCENE_SUMMARY_CACHE.pop(int(chat_id), None)
            return True
    return False


async def compress_personal_memory(user_id, limit=50):
    history = get_memory(user_id)
    if len(history) < limit:
        return
    old_messages = history[:-20]
    recent_tail = history[-20:]
    prompt = "Сделай краткую долговременную память диалога с пользователем, сохранив важные факты:\n" + "\n".join(str(m) for m in old_messages)
    text_res, err_msg = await generate_gemini_text_safe(prompt, model_name=MODEL_LITE, fallback_to_lite=False)
    if not err_msg and text_res:
        USER_MEMORY[str(user_id)] = ["Долговременная память:\n" + text_res] + recent_tail
        save_memory(user_id)


async def compress_flood_memory(chat_id):
    key = f"flood:{chat_id}"
    history = get_memory(key)
    if len(history) < FLOOD_MEMORY_LIMIT:
        return
    old_messages = history[:-FLOOD_KEEP_RECENT]
    recent_tail = history[-FLOOD_KEEP_RECENT:]
    prompt = "Сделай краткую выжимку недавнего флуда игроков в чате без воды:\n" + "\n".join(str(m) for m in old_messages)
    text_res, err = await generate_gemini_text_safe(prompt, model_name=MODEL_LITE, fallback_to_lite=False)
    if not err and text_res:
        USER_MEMORY[key] = ["Сводка недавнего флуда:\n" + text_res] + recent_tail
        save_memory(key)


async def compress_rp_and_extract_lore(chat_id):
    key = f"rp:{chat_id}"
    history = get_memory(key)
    if len(history) < RP_MEMORY_LIMIT:
        return

    old_messages = history[:-RP_KEEP_RECENT]
    recent_tail = history[-RP_KEEP_RECENT:]
    posts_block = "\n".join(str(m) for m in old_messages)

    all_db = load_characters()
    prefix = f"{chat_id}:"
    char_map = {}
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
1. Составь связную сюжетную выжимку `summary` (с указанием времени/локаций сцен).
2. Вытащи реальные факты и оцени уровень их огласки (`visibility`):
   - "public" = произошло при свидетелях / громко в свете
   - "local" = видели лишь немногие в одном месте/заведении
   - "secret" = тайный сговор, личная тайна без свидетелей
   Поля JSON:
   - `world_chronicle`: массив {{"text": "...", "visibility": "public"|"local"|"secret"}} (0–2 события).
   - `grand_event`: {{"category": "major"|"ball"|"scandal", "text": "...", "visibility": "public"|"local"}} (или null).
   - `char_updates`: массив {{"name": "Точное имя", "field": "history"|"childhood"|"wound"|"heal_wound"|"reputation", "text": "..."}} для персонажей [{', '.join(char_names)}].
   - `relation_updates`: массив {{"char1": "...", "char2": "...", "type": "...", "event": "..."}}.

Посты:
\"\"\"
{posts_block[:15000]}
\"\"\"
Ответь СТРОГО чистым JSON:
{{
  "summary": "...",
  "world_chronicle": [],
  "grand_event": null,
  "char_updates": [],
  "relation_updates": []
}}
"""
    raw, err = await generate_gemini_text_safe(prompt, model_name=MODEL_LITE, fallback_to_lite=False)
    data = parse_json_from_gemini(raw) if raw and not err else None
    if not isinstance(data, dict) or not data.get("summary"):
        return

    USER_MEMORY[key] = ["Хроника предыдущих сцен ролевой:\n" + str(data["summary"]).strip()] + recent_tail
    save_memory(key)

    for wc in data.get("world_chronicle") or []:
        if isinstance(wc, dict) and wc.get("text"):
            add_world_lore_entry(chat_id, "chronicle", str(wc["text"]).strip(), visibility=wc.get("visibility", "public"))
        elif isinstance(wc, str) and wc.strip():
            add_world_lore_entry(chat_id, "chronicle", wc.strip(), visibility="public")

    ge = data.get("grand_event")
    if isinstance(ge, dict) and ge.get("text"):
        cat_map = {"ball": "grand_balls", "scandal": "grand_scandals", "major": "grand_major"}
        sec = cat_map.get(str(ge.get("category", "major")).lower(), "grand_major")
        add_world_lore_entry(chat_id, sec, str(ge["text"]).strip(), visibility=ge.get("visibility", "public"))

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

        if lore_changed:
            entry["court_opinion_cache"] = None
        db_lore["characters"][lid] = entry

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
# Добавление и правка Лора
# ==========================

async def apply_add_to_lore(chat_id, sender_user_id_str, sender_tg_id, is_admin_flag, target_uid, target_char, section_hint, raw_fact, visibility_hint="public"):
    sec = (section_hint or "").lower().strip()
    vis = _normalize_visibility(visibility_hint)

    # Авто-распознавание пометки секретности в тексте
    fact_clean = raw_fact.strip()
    m_vis = re.match(r'^(тайно|секретно|локально|в узком кругу|публично)[:\s]+([\s\S]+)$', fact_clean, re.IGNORECASE)
    if m_vis:
        vis = _normalize_visibility(m_vis.group(1))
        fact_clean = m_vis.group(2).strip()

    # Если добавляют в общие слухи города
    if any(w in sec for w in ["слух", "город", "свет", "новост"]) and not target_char:
        add_world_lore_entry(chat_id, "rumors", fact_clean, visibility=vis)
        return True, f"// 🗣️ Записала в столичные слухи ({'тайно' if vis == 'secret' else ('локально' if vis == 'local' else 'публично')})!"

    if not target_char:
        return False, "// Не нашла такого персонажа в реестре, милая."

    entry, _ = process_wounds_healing(chat_id, target_uid, target_char)
    owner_tg = int(target_uid.split(":")[1]) if ":" in str(target_uid) else None
    is_owner_of_char = (owner_tg == int(sender_tg_id))

    is_relation = any(w in sec for w in ["отношен", "связ", "друж", "враж", "любов", "rel"])

    if not is_relation and not is_admin_flag and not is_owner_of_char:
        return False, "// Полноте, дополнять лор чужого персонажа дозволено только ему самому или администрации!"

    if is_relation:
        all_db = load_characters()
        prefix = f"{chat_id}:"
        second_uid, second_char = None, None
        fact_low = fact_clean.lower()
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
Новый факт: "{fact_clean}"

Ответь СТРОГО JSON:
{{"type": "краткий статус связи", "summary": "обновлённое связное описание", "event": "1 строчка-событие"}}
"""
        raw, err = await generate_gemini_text_safe(prompt, model_name=MODEL_SMART, fallback_to_lite=True)
        data = parse_json_from_gemini(raw) if raw and not err else None
        if isinstance(data, dict):
            existing_rel["type"] = str(data.get("type") or existing_rel.get("type") or "Знакомые")[:50]
            existing_rel["summary"] = str(data.get("summary") or fact_clean).strip()
            ev = str(data.get("event") or fact_clean).strip()
        else:
            existing_rel["summary"] = (existing_rel.get("summary", "") + f"\n{fact_clean}").strip()
            ev = fact_clean[:180]

        existing_rel["char1_id"] = lid1
        existing_rel["char2_id"] = lid2
        existing_rel.setdefault("events", []).append(f"[{_today_tag()}] {ev}")
        existing_rel["events"] = existing_rel["events"][-15:]
        existing_rel["updated_at"] = time.time()
        db_lore["relations"][pk] = existing_rel
        save_char_lore_db(chat_id, db_lore)
        return True, f"// 🤝 Записала в карточку отношений между <b>{html.escape(target_char.get('name'))}</b> и <b>{html.escape(second_char.get('name'))}</b>!"

    if any(w in sec for w in ["болез", "ран", "травм", "здоров", "недуг"]):
        _, w_title, w_sev, w_days, w_chr = await assess_and_add_wound(chat_id, target_uid, target_char, fact_clean)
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
Красиво дополни раздел «{label_ru}» персонажа {target_char.get('name')}. Ничего не выдумывай!
Что было: "{cur_val}"
Новый факт: "{fact_clean}"

Ответь СТРОГО чистым JSON:
"""
    if target_field == "reputation":
        prompt += '{"appearance": "...", "family": "...", "status": "...", "behavior": "...", "summary": "краткий статус"}'
    else:
        prompt += '{"text": "объединённый красивый текст без выдумок"}'

    raw, err = await generate_gemini_text_safe(prompt, model_name=MODEL_SMART, fallback_to_lite=True)
    data = parse_json_from_gemini(raw) if raw and not err else None

    if target_field == "reputation":
        rep = entry.setdefault("reputation", {})
        if isinstance(data, dict):
            for k in ("appearance", "family", "status", "behavior", "summary"):
                if data.get(k):
                    rep[k] = str(data[k]).strip()
        else:
            rep["behavior"] = (rep.get("behavior", "") + f" {fact_clean}").strip()
    else:
        if isinstance(data, dict) and data.get("text"):
            entry[target_field] = str(data["text"]).strip()
        else:
            entry[target_field] = (cur_val + f"\n• {fact_clean}").strip() if cur_val else fact_clean

    entry["initialized"] = True
    entry["court_opinion_cache"] = None
    db_lore["characters"][entry["lore_id"]] = entry
    save_char_lore_db(chat_id, db_lore)
    return True, f"// 📜 Успешно дополнила {label_ru} персонажа <b>{html.escape(target_char.get('name'))}</b>!"


async def apply_admin_world_lore_edit(chat_id, instruction_text):
    wl = load_world_lore(chat_id)
    snapshot = {
        k: [{"id": e["id"], "date": e.get("date", ""), "title": e.get("title", ""), "visibility": e.get("visibility", "public"), "text": e["text"][:350]} for e in wl.get(k, [])[-15:]]
        for k in ("chronicle", "grand_major", "grand_balls", "grand_scandals", "rumors", "canon")
    }
    prompt = f"""
Администратор хочет обновить Общий Лор ролевой.
Текущие записи: {json.dumps(snapshot, ensure_ascii=False)}
Указание: "{instruction_text}"

Ответь СТРОГО JSON:
{{"action": "add"|"edit"|"delete", "section": "chronicle", "id": "", "title": "", "visibility": "public"|"local"|"secret", "text": "..."}}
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
    vis = _normalize_visibility(data.get("visibility", "public"))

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
                    e["visibility"] = vis
                    if new_title and s_k == "canon":
                        e["title"] = new_title
                    save_world_lore(chat_id, wl)
                    return True, "// ✏️ Запись в общем лоре обновлена!"

    if new_text:
        add_world_lore_entry(chat_id, sec, new_text, title=new_title or None, visibility=vis)
        return True, "// 📜 Новая запись добавлена в общий лор!"
    return False, "// Пустой текст для изменения."


async def apply_admin_char_lore_edit(chat_id, target_uid, target_char, instruction_text):
    entry, _ = process_wounds_healing(chat_id, target_uid, target_char)
    prompt = f"""
Администратор вносит правку в Лор персонажа {target_char.get('name')}.
Текущий лор: {json.dumps({"history": entry.get("history"), "childhood": entry.get("childhood"), "duels_lore": entry.get("duels_lore"), "reputation": entry.get("reputation"), "wealth_label": entry.get("wealth_label"), "wounds": entry.get("wounds")}, ensure_ascii=False)}
Указание: "{instruction_text}"

Верни JSON с обновляемыми полями:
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
    entry["court_opinion_cache"] = None
    db_lore["characters"][entry["lore_id"]] = entry
    save_char_lore_db(chat_id, db_lore)
    return True, f"// ✏️ Лор персонажа <b>{html.escape(target_char.get('name'))}</b> изменён администрацией!"


# ==========================
# Интерфейс и кнопки для /лор
# ==========================

def get_lore_root_markup(owner_id):
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📜 Обычный лор", callback_data=f"lore:world:chronicle:0:{owner_id}"),
            InlineKeyboardButton("👤 Лор персонажей", callback_data=f"lore:clist:0:{owner_id}"),
        ],
        [InlineKeyboardButton("🗣️ Что известно свету? (Анти-МГ)", callback_data=f"lore:rumors_digest:{owner_id}")],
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


def build_world_lore_view(chat_id, owner_id, section="chronicle", page=0, is_admin_flag=False, is_private=False):
    wl = load_world_lore(chat_id)
    all_items = wl.get(section, [])
    # В группе тайные ("secret") записи скрыты, чтобы игроки не спойлерили! Админ видит их в ЛС.
    if is_admin_flag and is_private:
        items = all_items
    else:
        items = [it for it in all_items if it.get("visibility", "public") != "secret"]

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
                vis = it.get("visibility", "public")
                vis_badge = "🕵️ " if vis == "secret" else ("🏠 " if vis == "local" else "")
                lines.append(f"<b>{idx}. {vis_badge}[{dt}]</b> {html.escape(str(it.get('text', '')))}")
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

    if section.startswith("grand_"):
        rows.append([
            InlineKeyboardButton("🎇 Масштабные", callback_data=f"lore:world:grand_major:0:{owner_id}"),
            InlineKeyboardButton("💃 Балы", callback_data=f"lore:world:grand_balls:0:{owner_id}"),
            InlineKeyboardButton("🔥 Скандалы", callback_data=f"lore:world:grand_scandals:0:{owner_id}"),
        ])

    rows.append([
        InlineKeyboardButton("📜 Хроника", callback_data=f"lore:world:chronicle:0:{owner_id}"),
        InlineKeyboardButton("🎇 Грандиозные", callback_data=f"lore:world:grand_major:0:{owner_id}"),
    ])
    rows.append([
        InlineKeyboardButton("📰 Новости и слухи", callback_data=f"lore:world:rumors:0:{owner_id}"),
        InlineKeyboardButton("📖 Канон 1838", callback_data=f"lore:world:canon:0:{owner_id}"),
    ])

    tools_row = [
        InlineKeyboardButton("🔍 Поиск", callback_data=f"lore:wsearch:{owner_id}"),
        InlineKeyboardButton("🗣️ Молва света", callback_data=f"lore:rumors_digest:{owner_id}"),
    ]
    if is_admin_flag:
        tools_row.append(InlineKeyboardButton("➕ Добавить", callback_data=f"lore:wadd:{section}:{owner_id}"))
        if items:
            tools_row.append(InlineKeyboardButton("✏️/🗑️", callback_data=f"lore:wmanage:{section}:{page}:{owner_id}"))
    rows.append(tools_row)

    rows.append([
        InlineKeyboardButton("👤 Лор персонажей", callback_data=f"lore:clist:0:{owner_id}"),
        InlineKeyboardButton("⬅️ В меню", callback_data=f"lore:root:{owner_id}"),
    ])
    return text_out, InlineKeyboardMarkup(rows)


def search_world_lore_text(chat_id, query_str, include_secrets=False):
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
            if not include_secrets and e.get("visibility", "public") == "secret":
                continue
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
    """Формирует карточку лора персонажа со светским прозвищем, показателями, синхронизированной семьёй и мнениями."""
    entry = await initialize_character_lore_from_sheet(chat_id, target_uid, char_obj, businesses_list=businesses_list)
    entry, healed = process_wounds_healing(chat_id, target_uid, char_obj)
    lid = entry["lore_id"]

    rep_m, duel_m, health_m, wealth_m = compute_char_metrics(chat_id, target_uid, char_obj, entry, businesses_list)
    c_name = html.escape(str(char_obj.get("name", "Безымянный")))
    c_title = html.escape(str(char_obj.get("title", "—")))
    c_estate = html.escape(str(char_obj.get("estate", "—")))

    nick_str = f"🏷️ <i>Светское прозвище:</i> <b>{html.escape(entry.get('court_nickname'))}</b>\n" if entry.get("court_nickname") else ""
    standing_str = f"🏛️ <i>Положение при дворе:</i> <b>{html.escape(entry.get('court_standing', 'Светский нейтралитет'))}</b>\n"

    header = (
        f"👤 <b>ЛОР ПЕРСОНАЖА: {c_name}</b>\n"
        f"<i>{c_title} / {c_estate}</i>\n"
        f"{nick_str}{standing_str}"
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
    char_relations = []
    for pk, rdata in db_lore.get("relations", {}).items():
        if lid in (rdata.get("char1_id"), rdata.get("char2_id")):
            if rdata.get("summary") or rdata.get("events"):
                other_id = rdata["char2_id"] if rdata["char1_id"] == lid else rdata["char1_id"]
                _, _, other_char = find_char_by_lore_id(chat_id, other_id)
                if other_char:
                    char_relations.append((other_id, other_char.get("name", "Неизвестный"), rdata))

    npc_family_bonds = [b for b in char_obj.get("family_bonds", []) if b.get("type") == "npc"]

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
        r_vis = char_obj.get("rumor_visibility", {})
        pub_rumors = [r for r in rumors if r_vis.get(r, "public") != "secret"]
        rum_txt = ", ".join(pub_rumors) if pub_rumors else "свежих открытых сплетен не замечено"
        body = (
            f"🌟 <b>Светская репутация в Петербурге:</b>\n\n"
            f"• <b>О внешности:</b> {html.escape(rep.get('appearance') or 'Сведения уточняются.')}\n"
            f"• <b>О семье:</b> {html.escape(rep.get('family') or 'Сведения уточняются.')}\n"
            f"• <b>О статусе:</b> {html.escape(rep.get('status') or 'Сведения уточняются.')}\n"
            f"• <b>О поведении:</b> {html.escape(rep.get('behavior') or 'Сведения уточняются.')}\n\n"
            f"🗣️ <b>Актуальная молва:</b> <i>{html.escape(rum_txt)}</i>"
        )
    elif tab == "relations":
        parts = []
        if npc_family_bonds:
            fam_lines = "\n".join(
                f"• <b>{html.escape(str(b.get('role', 'Близкий')))}:</b> {html.escape(str(b.get('name', '—')))} <i>(НПС, {html.escape(str(b.get('estate', '—')))})</i>"
                for b in npc_family_bonds
            )
            parts.append(f"👨‍👩‍👧 <b>Семья и близкие НПС:</b>\n{fam_lines}")

        if not char_relations and not npc_family_bonds:
            body = "🤝 <b>Отношения и семья:</b>\n<i>У этого героя пока не зафиксировано связей с другими персонажами чата или семейными НПС.</i>"
        else:
            if char_relations:
                per_p = 5
                tot_p = max(1, (len(char_relations) + per_p - 1) // per_p)
                rel_page = max(0, min(rel_page, tot_p - 1))
                sl = char_relations[rel_page * per_p:(rel_page + 1) * per_p]
                parts.append(
                    f"🤝 <b>Отношения с персонажами (Стр. {rel_page + 1}/{tot_p}):</b>\n"
                    f"<i>Нажмите на связь ниже, чтобы открыть карточку отношений и царские сплетни:</i>"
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
            body = "\n\n".join(parts)
            extra_rows.append([InlineKeyboardButton("⬅️ К истории персонажа", callback_data=f"lore:cview:{lid}:history:0:{clicker_tg_id}")])

    text_out = f"{header}{healed_note}<blockquote expandable>{body[:3000]}</blockquote>"

    rows = list(extra_rows)
    total_rel_cnt = len(char_relations) + len(npc_family_bonds)
    rows.append([
        InlineKeyboardButton("📖 История", callback_data=f"lore:cview:{lid}:history:0:{clicker_tg_id}"),
        InlineKeyboardButton("👶 Детство", callback_data=f"lore:cview:{lid}:childhood:0:{clicker_tg_id}"),
        InlineKeyboardButton("🩺 Болезни", callback_data=f"lore:cview:{lid}:health:0:{clicker_tg_id}"),
    ])
    rows.append([
        InlineKeyboardButton("⚔️ Дуэли", callback_data=f"lore:cview:{lid}:duels:0:{clicker_tg_id}"),
        InlineKeyboardButton("🌟 Репутация", callback_data=f"lore:cview:{lid}:reputation:0:{clicker_tg_id}"),
        InlineKeyboardButton(f"🤝 Связи ({total_rel_cnt})", callback_data=f"lore:cview:{lid}:relations:0:{clicker_tg_id}"),
    ])

    act_row = [
        InlineKeyboardButton("🎭 При дворе (Ролевая)", callback_data=f"lore:op_ic:{lid}:{clicker_tg_id}"),
        InlineKeyboardButton("💬 За кулисами (Флуд)", callback_data=f"lore:op_ooc:{lid}:{clicker_tg_id}"),
        InlineKeyboardButton("📄 Анкета", callback_data=f"lore:csheet:{lid}:{clicker_tg_id}"),
    ]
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
        [InlineKeyboardButton("👑 Сплетни и вердикт Кати", callback_data=f"lore:op_rel:{lid1}:{lid2}:{clicker_tg_id}")],
        [InlineKeyboardButton("⬅️ К связям", callback_data=f"lore:cview:{lid1}:relations:0:{clicker_tg_id}"),
         InlineKeyboardButton("📖 К истории персонажа", callback_data=f"lore:cview:{lid1}:history:0:{clicker_tg_id}")]
    ])
    return text_out, markup


def transfer_character_and_lore(chat_id, lore_id, new_tg_user_id):
    old_uid, c_idx, char_obj = find_char_by_lore_id(chat_id, lore_id)
    if not char_obj:
        return False, "Персонаж не найден."

    new_uid = f"{chat_id}:{int(new_tg_user_id)}"
    if old_uid == new_uid:
        return False, "Этот персонаж уже принадлежит данному пользователю."

    remove_character(old_uid, c_idx)
    add_character(new_uid, char_obj)
    new_chars = get_characters(new_uid)
    if len(new_chars) == 1:
        set_active_character(new_uid, 0)

    db_lore = load_char_lore_db(chat_id)
    if lore_id in db_lore["characters"]:
        db_lore["characters"][lore_id]["owner_uid"] = new_uid
        save_char_lore_db(chat_id, db_lore)

    return True, char_obj.get("name", "Персонаж")


# ==========================
# Команда «Что происходит?» (/сцена) — 2 свернутые цитаты + параллельные сцены
# ==========================

def is_scene_query(lower_text):
    triggers = [
        "/сцена", "/что_происходит", "/scene",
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
    flood_hist = get_memory(f"flood:{chat_id}")

    duel_note = ""
    if active_duels_dict:
        d_lines = [f"{d['p1_name']} против {d['p2_uname']}" for d in active_duels_dict.values()]
        if d_lines:
            duel_note = "\nАктивные дуэли сейчас: " + "; ".join(d_lines)

    rp_tail_marker = rp_hist[-1][:80] if rp_hist else ""
    flood_tail_marker = flood_hist[-1][:80] if flood_hist else ""
    marker = f"{len(rp_hist)}:{rp_tail_marker}|{len(flood_hist)}:{flood_tail_marker}|{duel_note}"

    cached = SCENE_SUMMARY_CACHE.get(int(chat_id))
    if cached and cached.get("marker") == marker:
        return f"// Ну смотри, {dear}...\n\n{cached['text']}"

    if not rp_hist and not flood_hist:
        return f"// Ну смотри, {dear}, и в ролевой, и во флуде пока тишина — свежих разговоров ещё не было."

    recent_rp = "\n".join(str(x) for x in rp_hist[-22:]) if rp_hist else "Свежих ролевых постов нет."
    recent_flood = "\n".join(str(x) for x in flood_hist[-28:]) if flood_hist else "Во флуде сейчас тихо."
    now_msk_str = _get_msk_now().strftime("%H:%M МСК")

    prompt = f"""
Ты — императрица Екатерина II. Текущее время: {now_msk_str}.
Сделай ДВЕ отдельные короткие сводки:
1. По ролевым постам (`rp_scenes`): РАЗДЕЛИ параллельные сцены в разных локациях/ветках! Для каждой активной сцены укажи:
   - локацию/место,
   - участников,
   - время последнего поста по МСК (из меток постов),
   - что именно там сейчас происходит и на ком остановилось (2–3 предложения).
   Если все в одной сцене — выдай 1 элемент; если идут 2–3 параллельные сцены — выдай каждую отдельно!
2. По флуду (`flood_summary`): кратко (2–4 предложения), о чём сейчас болтают или что обсуждают игроки за кадром.
{duel_note}

ПОСТЫ РОЛЕВОЙ:
\"\"\"
{recent_rp[:11000]}
\"\"\"

СООБЩЕНИЯ ФЛУДА:
\"\"\"
{recent_flood[:6000]}
\"\"\"

Ответь СТРОГО чистым JSON:
{{
  "rp_scenes": [
    {{"location": "Локация / Сцена", "participants": "Имена", "last_time": "ЧЧ:ММ МСК", "summary": "Суть происходящего"}}
  ],
  "flood_summary": "Краткая сводка флуда"
}}
"""
    raw, err = await generate_gemini_text_safe(prompt, model_name=MODEL_LITE, fallback_to_lite=False)
    data = parse_json_from_gemini(raw) if raw and not err else None

    if not isinstance(data, dict):
        return f"// Прости, {dear}, вестовые с докладом о сцене заблудились по дороге."

    rp_scenes = data.get("rp_scenes") or []
    if not rp_hist:
        rp_block = "<i>В ролевой пока тишина — свежих сцен ещё не было.</i>"
    elif isinstance(rp_scenes, list) and rp_scenes:
        sc_lines = []
        for idx_s, sc in enumerate(rp_scenes, 1):
            if not isinstance(sc, dict):
                continue
            loc = html.escape(str(sc.get("location") or "Петербург"))
            who = html.escape(str(sc.get("participants") or "Уточняется"))
            tm = html.escape(str(sc.get("last_time") or now_msk_str))
            sm = html.escape(str(sc.get("summary") or ""))
            prefix_n = f"<b>{idx_s}. 📍 {loc}</b>" if len(rp_scenes) > 1 else f"<b>📍 {loc}</b>"
            sc_lines.append(f"{prefix_n} <i>({tm})</i>\n👥 <b>Участники:</b> {who}\n{sm}")
        rp_block = "\n\n".join(sc_lines) if sc_lines else "<i>События уточняются.</i>"
    else:
        rp_block = "<i>Свежих сцен пока не разобрано.</i>"

    flood_txt = str(data.get("flood_summary") or "").strip()
    if not flood_hist:
        flood_block = "<i>Во флуде сейчас тихо.</i>"
    else:
        flood_block = html.escape(flood_txt or "Игроки перекидываются парой слов за кадром.")

    combined = (
        f"🎭 <b>В ролевой сейчас:</b>\n"
        f"<blockquote expandable>{rp_block[:1800]}</blockquote>\n\n"
        f"💬 <b>Во флуде сейчас:</b>\n"
        f"<blockquote expandable>{flood_block[:1200]}</blockquote>"
    )
    SCENE_SUMMARY_CACHE[int(chat_id)] = {"marker": marker, "text": combined}
    return f"// Ну смотри, {dear}...\n\n{combined}"


# ==========================
# Авто-ловля дуэлей в ролке
# ==========================

_DUEL_PREFILTER_STEMS = ("дуэл", "барьер", "перчатк", "секундант", "сатисфакц", "стрелятьс")


def touch_pending_duel_activity(chat_id, tg_user_id):
    now = time.time()
    for d in PENDING_AUTO_DUELS.values():
        if d["chat_id"] == int(chat_id) and int(tg_user_id) in (d["p1_tg_id"], d["p2_tg_id"]):
            d["last_activity_at"] = now


async def maybe_detect_rp_duel(chat_id, challenger_uid, challenger_tg_id, challenger_char, rp_text, bot, active_duels_dict):
    if not challenger_char:
        return
    low = rp_text.lower()
    if not any(st in low for st in _DUEL_PREFILTER_STEMS):
        return
    if challenger_uid in active_duels_dict:
        return

    for pd in PENDING_AUTO_DUELS.values():
        if pd["chat_id"] == int(chat_id) and pd["p1_tg_id"] == int(challenger_tg_id):
            return

    all_chars = _get_all_chars_in_chat(chat_id)
    candidates = [c.get("name") for u, _, c in all_chars if u != challenger_uid and c.get("name")]
    if not candidates:
        return

    prompt = f"""
Проверь пост: вызывает ли персонаж {challenger_char.get('name')} прямо СЕЙЧАС другого персонажа на дуэль?
Пост:
\"\"\"
{rp_text[:900]}
\"\"\"
Возможные персонажи: {', '.join(candidates)}

Только если это прямой вызов оппоненту к барьеру — is_challenge=true и имя из списка. Иначе false.
Ответь СТРОГО JSON: {{"is_challenge": false, "target_name": ""}}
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
# Откат ролевого поста и массовый откат сцены + плашка отношений
# ==========================

def is_rollback_trigger(lower_text):
    return any(p in lower_text for p in [
        "катя забудь про это", "катя, забудь про это",
        "катя откати это", "катя, откати это",
    ])


def is_scene_rollback_trigger(lower_text):
    triggers = [
        "/откат_сцены",
        "катя откати сцену", "катя, откати сцену",
        "катя откати с этого поста", "катя, откати с этого поста",
        "катя забудь сцену", "катя, забудь сцену",
    ]
    if any(lower_text == t or lower_text.startswith(t + " ") for t in triggers):
        return True
    if re.search(r'катя,?\s+(?:откати|забудь)\s+последн\w+\s+\d+\s+пост', lower_text):
        return True
    return False


def _resolve_char_owner_tg(chat_id, char_name):
    all_db = load_characters()
    prefix = f"{chat_id}:"
    cn_low = str(char_name or "").strip().lower()
    if not cn_low:
        return None
    for uid, chars in all_db.items():
        if uid.endswith("_active") or not uid.startswith(prefix) or not chars:
            continue
        for c in chars:
            if str(c.get("name", "")).strip().lower() == cn_low:
                tg_part = uid.split(":", 1)[1]
                if tg_part.isdigit():
                    return int(tg_part)
    return None


def collect_scene_rollback_targets(chat_id, start_msg_id=None, count=None):
    """
    Собирает список постов из rp:{chat_id} для массового отката сцены:
    либо начиная с конкретного msg_id до конца, либо последние count постов.
    """
    key = f"rp:{chat_id}"
    hist = get_memory(key)
    if not hist:
        return [], set(), []

    selected_indices = []
    if start_msg_id:
        needle = f"[msg:{start_msg_id}]"
        start_idx = None
        for idx, item in enumerate(hist):
            if needle in str(item):
                start_idx = idx
                break
        if start_idx is None:
            return [], set(), []
        # Ограничиваем 20 постами за раз, чтобы случайно не снести всю историю за неделю
        selected_indices = list(range(start_idx, min(len(hist), start_idx + 20)))
    elif count and count > 0:
        n = min(15, int(count))
        non_summary = [i for i, item in enumerate(hist) if not str(item).startswith("Хроника предыдущих")]
        selected_indices = non_summary[-n:]

    if not selected_indices:
        return [], set(), []

    msg_ids = []
    involved_tg_ids = set()
    char_names = []
    for idx in selected_indices:
        s = str(hist[idx])
        ids_found = re.findall(r'\[msg:(\d+)\]', s)
        msg_ids.extend(ids_found)
        m_hdr = re.search(r'\[[^\]]+?\|\s*([^\]]+)\]:', s)
        if m_hdr:
            cname = m_hdr.group(1).strip()
            if cname and cname not in char_names:
                char_names.append(cname)
            tg_own = _resolve_char_owner_tg(chat_id, cname)
            if tg_own:
                involved_tg_ids.add(tg_own)

    return selected_indices, involved_tg_ids, char_names, msg_ids


def execute_scene_rollback(chat_id, indices_or_msg_ids, by_msg_ids=True, active_duels_dict=None):
    key = f"rp:{chat_id}"
    hist = get_memory(key)
    removed_cnt = 0
    removed_snippets = []

    if by_msg_ids:
        id_set = {str(x) for x in indices_or_msg_ids}
        new_hist = []
        for item in hist:
            s = str(item)
            item_ids = set(re.findall(r'\[msg:(\d+)\]', s))
            if item_ids & id_set:
                removed_cnt += 1
                m_body = re.split(r'\]:\s*', s, maxsplit=1)
                if len(m_body) > 1:
                    removed_snippets.append(m_body[1][:55])
                continue
            new_hist.append(item)
    else:
        idx_set = set(indices_or_msg_ids)
        new_hist = []
        for i, item in enumerate(hist):
            if i in idx_set:
                removed_cnt += 1
                s = str(item)
                m_body = re.split(r'\]:\s*', s, maxsplit=1)
                if len(m_body) > 1:
                    removed_snippets.append(m_body[1][:55])
                continue
            new_hist.append(item)

    if removed_cnt > 0:
        USER_MEMORY[key] = new_hist
        save_memory(key)
        SCENE_SUMMARY_CACHE.pop(int(chat_id), None)

    if active_duels_dict and removed_snippets:
        for d_data in active_duels_dict.values():
            posts = d_data.get("posts", [])
            d_data["posts"] = [p for p in posts if not any(sn and sn in str(p) for sn in removed_snippets)]

    return removed_cnt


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