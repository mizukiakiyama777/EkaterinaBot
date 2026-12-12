import os
import sys
import re
import json
import copy
import time
import datetime
import html
import random
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from config import MODEL_SMART, MODEL_LITE
from ai_helpers import generate_gemini_text_safe, parse_json_from_gemini
from memory import supabase
from characters import get_characters, save_characters, load_characters
from businesses_ui import CITY_BUSINESSES, save_businesses
from lore_system import (
    get_or_create_char_lore_entry,
    process_wounds_healing,
    sync_char_sheet_to_lore,
)

PERSISTENT_DIR = '/data' if os.path.exists('/data') else ('data' if os.path.exists('data') else '.')
NPC_REGISTRY_FILE = os.path.join(PERSISTENT_DIR, "npcs_data.json")

ACTIVE_SCENE_NPCS = {}
PENDING_BOND_REQUESTS = {}
_NPC_KV_CACHE = {}

ROLE_PRESETS = {
    "father": ("Отец", "Ребёнок"),
    "mother": ("Мать", "Ребёнок"),
    "stepm": ("Мачеха", "Пасынок / Падчерица"),
    "stepf": ("Отчим", "Пасынок / Падчерица"),
    "husb": ("Муж", "Жена"),
    "wife": ("Жена", "Муж"),
    "fiance": ("Жених / Невеста", "Жених / Невеста"),
    "sib": ("Брат / Сестра", "Брат / Сестра"),
    "serv": ("Слуга / Опекун", "Господин / Подопечный"),
}


def _msk_now():
    return datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=3)))


def _msk_date_tag():
    return _msk_now().strftime("%d.%m.1838")


def _msk_datetime_tag():
    return _msk_now().strftime("%d.%m.1838 %H:%M МСК")


def _m_attr(name, default=None):
    m = sys.modules.get("__main__") or sys.modules.get("main")
    return getattr(m, name, default) if m else default


def _get_season_info():
    fn = _m_attr("get_current_season_info")
    if callable(fn):
        return fn()
    return f"{_msk_datetime_tag()}, Санкт-Петербург"


def _npc_kv_load(key, default_factory, local_file=None):
    if key in _NPC_KV_CACHE:
        return copy.deepcopy(_NPC_KV_CACHE[key])

    if supabase:
        try:
            res = supabase.table("bot_kv").select("data").eq("key", key).execute()
            if res.data and len(res.data) > 0:
                val = res.data[0].get("data")
                _NPC_KV_CACHE[key] = val
                return copy.deepcopy(val)
        except Exception as e:
            print(f"[npcs_system] Ошибка загрузки {key} из Supabase:", e)

    if local_file and os.path.exists(local_file):
        try:
            with open(local_file, "r", encoding="utf-8") as f:
                val = json.load(f)
            _npc_kv_save(key, val, local_file)
            return copy.deepcopy(val)
        except Exception:
            pass

    val = default_factory()
    _NPC_KV_CACHE[key] = copy.deepcopy(val)
    return val


def _npc_kv_save(key, data, local_file=None):
    _NPC_KV_CACHE[key] = copy.deepcopy(data)
    if supabase:
        try:
            supabase.table("bot_kv").upsert({"key": key, "data": data}).execute()
        except Exception as e:
            print(f"[npcs_system] Ошибка сохранения {key} в Supabase:", e)

    if local_file:
        try:
            with open(local_file, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception:
            pass


def load_npcs_db(chat_id):
    data = _npc_kv_load(f"npcs:{chat_id}", lambda: {"active": [], "necrology": []}, NPC_REGISTRY_FILE)
    if not isinstance(data, dict):
        data = {"active": [], "necrology": []}
    data.setdefault("active", [])
    data.setdefault("necrology", [])
    return data


def save_npcs_db(chat_id, data):
    _npc_kv_save(f"npcs:{chat_id}", data, NPC_REGISTRY_FILE)


def resolve_npc_name_or_kinship(chat_id, query_str, active_char):
    """Распознаёт родство (отец -> Вольфганг) или ищет прямое имя в реестре живых НПС и некрологе."""
    # Очищаем не только знаки препинания, но и скобки [] ()
    q = query_str.lower().strip(" :.,!?«»[]()")
    if not q:
        return None, None

    db = load_npcs_db(chat_id)

    # 1. Проверяем семейные узы активного персонажа (Отец, Мачеха, Вольфганг и т.д.)
    if active_char:
        for b in active_char.get("family_bonds", []):
            if b.get("type") != "npc":
                continue
            b_role = str(b.get("role", "")).lower().strip(" []()")
            b_name = str(b.get("name", "")).lower().strip(" []()")
            if (b_role and (q == b_role or q in b_role or b_role in q)) or (b_name and (q == b_name or q in b_name)):
                for npc in db.get("active", []):
                    if npc.get("name", "").lower().strip() == b_name:
                        return npc, b.get("role")
                for d_npc in db.get("necrology", []):
                    if d_npc.get("name", "").lower().strip() == b_name:
                        return d_npc, f"{b.get('role')} (погиб)"
                return {
                    "name": b.get("name"),
                    "estate": b.get("estate", "Родственник/Близкий"),
                    "kinship": b.get("role"),
                    "appearance": b.get("appearance", "—"),
                    "personality": b.get("personality", "—"),
                    "history": b.get("history", [])
                }, b.get("role")

    # 2. Ищем среди активных городских/деловых НПС
    for npc in db.get("active", []):
        n_low = npc.get("name", "").lower().strip()
        aliases = [str(a).lower().strip() for a in npc.get("aliases", [])]
        if n_low and (q == n_low or (len(q) >= 3 and q in n_low) or (len(n_low) >= 3 and n_low in q) or q in aliases):
            return npc, npc.get("kinship")

    # 3. Проверяем некролог (только с точной проверкой, чтобы не ловить пустые имена)
    for d_npc in db.get("necrology", []):
        n_low = d_npc.get("name", "").lower().strip()
        aliases = [str(a).lower().strip() for a in d_npc.get("aliases", [])]
        if n_low and (q == n_low or (len(q) >= 4 and q == n_low) or q in aliases):
            return d_npc, d_npc.get("kinship")

    return None, None

def _find_mentioned_business_context(chat_id, query_text, post_text):
    """Если действие происходит в одном из заведений игроков — подтягивает его персонал из реестра."""
    combined = f"{query_text} {post_text}".lower()
    db = load_npcs_db(chat_id)
    for biz in CITY_BUSINESSES:
        b_name = str(biz.get("name", "")).strip()
        if not b_name or len(b_name) < 3:
            continue
        if b_name.lower() in combined:
            staff_npcs = [n for n in db.get("active", []) if n.get("workplace", "").lower() == b_name.lower()]
            staff_lines = []
            for sn in staff_npcs:
                staff_lines.append(f"- {sn.get('name')} ({sn.get('estate', 'Служащий')}): {sn.get('personality', '—')}")
            raw_staff = biz.get("staff", "")
            ctx = f"\n🏢 ДЕЙСТВИЕ ПРОИСХОДИТ В ЗАВЕДЕНИИ «{b_name}» ({biz.get('type')}, владелец: {biz.get('owner_name')}):\n"
            if staff_lines:
                ctx += "Зарегистрированный персонал этого заведения:\n" + "\n".join(staff_lines) + "\n"
            if raw_staff:
                ctx += f"Дополнительно о персонале: {raw_staff}\n"
            return ctx
    return ""


def _build_player_live_context_for_npc(chat_id, tg_user_id, char_obj, label="ИГРОК"):
    """Подтягивает для НПС актуальные раны, статусы, положение при дворе и семью (БЕЗ светского прозвища Кати!)."""
    if not char_obj:
        return ""

    uid_str = f"{chat_id}:{tg_user_id}" if tg_user_id else None
    wounds_lines = []
    standing_str = ""

    if uid_str:
        try:
            entry, _ = process_wounds_healing(chat_id, uid_str, char_obj)
            standing_str = entry.get("court_standing", "")
            for w in entry.get("wounds", []):
                w_note = f" ({w['notes']})" if w.get("notes") else ""
                wounds_lines.append(f"{w.get('title', 'Травма')} [{w.get('severity', '—')}]{w_note}")
        except Exception:
            pass

    changes = char_obj.get("changes", {})
    status_parts = []
    for k, k_ru in [("temporary", "Временные"), ("permanent", "Постоянные"), ("tragedies", "Трагедии")]:
        vals = changes.get(k, [])
        if vals:
            status_parts.append(f"{k_ru}: {', '.join(vals[:5])}")

    r_vis = char_obj.get("rumor_visibility", {})
    pub_rumors = [r for r in changes.get("rumors", []) if r_vis.get(r, "public") != "secret"]
    if pub_rumors:
        status_parts.append(f"Известные слухи о нём/ней: {', '.join(pub_rumors[:4])}")

    fam_bonds = char_obj.get("family_bonds", [])
    fam_str = ", ".join(f"{b.get('role')}: {b.get('name')}" for b in fam_bonds[:6]) if fam_bonds else ""

    lines = [
        f"• Имя: {char_obj.get('name', '—')} | Титул/Сословие: {char_obj.get('title', '—')} / {char_obj.get('estate', '—')}",
        f"• Внешность: {char_obj.get('appearance', '—')} | Характер: {char_obj.get('personality', '—')}",
    ]
    if standing_str and standing_str != "Светский нейтралитет":
        lines.append(f"• Положение при дворе (видимое обществу): {standing_str}")
    if wounds_lines:
        lines.append(f"• 🩹 АКТИВНЫЕ РАНЫ И БОЛЕЗНИ (НПС может заметить бинты, хромоту, бледность): {'; '.join(wounds_lines)}")
    if status_parts:
        lines.append(f"• Актуальные статусы: {' | '.join(status_parts)}")
    if fam_str:
        lines.append(f"• Семья и близкие узы: {fam_str}")

    return f"\n👤 {label}:\n" + "\n".join(lines)


async def generate_npc_scene_response(
    chat_id,
    user_query_raw,
    player_post,
    player_char,
    player_name,
    target_other_char=None,
    target_other_tg_id=None,
    photo_image=None,
    scene_history=None,
    initiator_tg_id=None
):
    """Генерирует пост за 1 или нескольких НПС с поддержкой фото, сносок перевода, живых статусов/ран игрока и личной памяти НПС."""
    season_info = _get_season_info()

    ooc_note = ""
    clean_post = player_post
    if "//" in player_post:
        parts = player_post.split("//", 1)
        clean_post = parts[0].strip()
        ooc_note = parts[1].strip()

    known_npc, kinship_role = resolve_npc_name_or_kinship(chat_id, user_query_raw, player_char)

    if known_npc and known_npc.get("is_dead"):
        d_date = known_npc.get("death_date", "ранее")
        d_cause = known_npc.get("death_cause", "по сюжету")
        return (
            None, "", [], "",
            f"⚰️ Персонаж <b>{html.escape(known_npc.get('name'))}</b> уже скончался ({html.escape(str(d_date))}, {html.escape(str(d_cause))}) и находится в Некрологе столицы!"
        )

    known_npc_ctx = ""
    if known_npc:
        hist_lines = "\n".join(f"  • {h}" for h in known_npc.get("history", [])[-6:]) or "  • Крупных событий ещё не записано."
        last_scenes_lines = "\n".join(f"  • {s}" for s in known_npc.get("last_scenes", [])[-6:]) or "  • Недавних встреч ещё не зафиксировано."
        wp = known_npc.get("workplace", "")
        wp_line = f"\n- Место работы: {wp}" if wp and wp != "—" else ""
        known_npc_ctx = f"""
🚨 ВНИМАНИЕ: Отыгрывается УЖЕ ЗАРЕГИСТРИРОВАННЫЙ НПС:
- Имя: {known_npc.get('name')} (Связь/Роль: {kinship_role or known_npc.get('kinship', 'Горожанин')})
- Сословие / Чин: {known_npc.get('estate', 'Житель Петербурга')}
- Внешность: {known_npc.get('appearance', '—')}
- Характер и говор: {known_npc.get('personality', '—')}{wp_line}
- Летопись судьбы:
{hist_lines}
- Память о недавних разговорах и встречах ИМЕННО С ЭТИМ НПС (учитывай это!):
{last_scenes_lines}
"""

    biz_ctx = _find_mentioned_business_context(chat_id, user_query_raw, clean_post)

    if player_char:
        player_info_block = _build_player_live_context_for_npc(chat_id, initiator_tg_id, player_char, label="ИГРОК В СЦЕНЕ")
    else:
        player_info_block = f"\n👤 ИГРОК В СЦЕНЕ:\n• Имя: {player_name}"

    guest_info = ""
    if target_other_char:
        guest_block = _build_player_live_context_for_npc(chat_id, target_other_tg_id, target_other_char, label="ВТОРОЙ ПРИСУТСТВУЮЩИЙ ПЕРСОНАЖ")
        guest_info = (
            f"{guest_block}\n"
            f"⚠️ Если игрок в заметке // НЕ уточнил, что НПС уже знаком с этим человеком — НПС видит перед собой ПОСТОРОННЕГО гостя и реагирует как на незнакомца!\n"
        )

    ooc_ctx = f"\n⚠️ ЗАМЕТКА ИГРОКА ВНЕ РОЛКИ (//): «{ooc_note}». Учти её, если это не противоречит логике сословий 1838 года!" if ooc_note else ""

    img_list = []
    if photo_image:
        img_list = photo_image if isinstance(photo_image, list) else [photo_image]

    photo_ctx = ""
    if len(img_list) == 1:
        photo_ctx = "\n📸 К СООБЩЕНИЮ ПРИКРЕПЛЕНО ФОТО (наряд/внешность/сцена). НПС обязан внимательно рассмотреть его и отреагировать в посте!"
    elif len(img_list) > 1:
        photo_ctx = f"\n📸 К СООБЩЕНИЮ ПРИКРЕПЛЁН АЛЬБОМ ИЗ {len(img_list)} ФОТО. НПС обязан рассмотреть ВСЕ {len(img_list)} изображений и прокомментировать увиденное!"

    recent_rp = "\n".join(scene_history[-8:]) if scene_history else "Начало сцены."

    prompt = f"""
Ты — профессиональный Game Master в текстовой ролевой игре (Санкт-Петербург 1838 года).
Твоя задача — ярко и исторично отыграть неигрового персонажа (или 2–3 НПС разом, если сцена требует, например отца и мачеху, либо лавочника и приказчика).

🗓️ РЕАЛЬНОЕ ТЕКУЩЕЕ ВРЕМЯ И ОБСТАНОВКА (ИГРАЕМ ПО МСК!): {season_info}.
Обязательно учитывай время суток и погоду по МСК в поведении НПС (ночью спят/уходят со службы, днём дела, вечером приёмы и т.д.).
{player_info_block}
{guest_info}
🎭 ЗАПРОС НА НПС / СИТУАЦИЯ: {user_query_raw}
{known_npc_ctx}{biz_ctx}{ooc_ctx}{photo_ctx}

📜 ПОСЛЕДНИЕ ПОСТЫ В ЧАТЕ:
{recent_rp}

💬 ПОСТ ИГРОКА:
"{clean_post}"

ПРАВИЛА И СТИЛЬ:
1. Пиши на КРАСИВОМ СОВРЕМЕННОМ РУССКОМ ЯЗЫКЕ XIX века (БЕЗ ятей ѣ, i и еров ъ на концах слов!).
2. Дворяне и иностранцы могут ввернуть 1–3 фразы на французском/немецком/английском.
3. Учитывай видимые раны/статусы игрока (если есть бинты, хромота, свежее ранение или позор/фавор — НПС может это заметить и отреагировать естественно).
4. Если НПС убили или он погиб в этой сцене — ОБЯЗАТЕЛЬНО поставь "is_dead": true и укажи причину в "death_cause".
5. В "scene_note" напиши 1 краткую фразу о том, чем закончилась эта конкретная встреча/разговор (чтобы этот НПС помнил её завтра).
6. Если произошло среднее или крупное событие (ссора, травма, долг, перемена отношения, важное знакомство, помолвка) — запиши его в "event_memory".

СТРОГИЙ ФОРМАТ ВЫВОДА:
[Ролевой пост от лица НПС]

|||TRANSLATIONS|||
[Если были иностранные фразы — с новой строки:
• фраза — перевод (язык)
Иначе пусто]

|||NPCS_JSON|||
[
  {{
    "name": "Имя НПС",
    "kinship": "Кем приходится (Отец/Мачеха/Трактирщик/Городовой)",
    "estate": "Сословие и чин",
    "appearance": "2-3 предложения о внешности",
    "personality": "Характер, повадки и говор",
    "should_register": true,
    "is_dead": false,
    "death_cause": "",
    "event_memory": "",
    "scene_note": "краткий итог разговора с {player_name}"
  }}
]

|||KATYA_OOC|||
[Иногда (по ситуации) 1–2 реплики от Екатерины II через // (особенно если игрок дерзит в // не по сословию — фыркни и осади!). Иначе пусто.]
"""
    messages = [prompt]
    if img_list:
        messages.extend(img_list)

    raw_res, err = await generate_gemini_text_safe(messages, model_name=MODEL_SMART, fallback_to_lite=True)
    if err or not raw_res:
        return None, None, None, None, err or "Не удалось оживить НПС."

    post_text = raw_res
    translations_text = ""
    npcs_data_list = []
    katya_ooc = ""

    if "|||TRANSLATIONS|||" in raw_res:
        parts = raw_res.split("|||TRANSLATIONS|||")
        post_text = parts[0].strip()
        rest = parts[1]
        if "|||NPCS_JSON|||" in rest:
            t_part, rest2 = rest.split("|||NPCS_JSON|||")
            translations_text = t_part.strip()
            if "|||KATYA_OOC|||" in rest2:
                json_part, katya_part = rest2.split("|||KATYA_OOC|||")
                katya_ooc = katya_part.strip()
            else:
                json_part = rest2.strip()
            parsed = parse_json_from_gemini(json_part)
            if isinstance(parsed, list):
                npcs_data_list = parsed
            elif isinstance(parsed, dict):
                npcs_data_list = [parsed]

    db = load_npcs_db(chat_id)
    changed = False
    date_tag = _msk_date_tag()
    dt_tag = _msk_datetime_tag()

    for n_item in npcs_data_list:
        n_name = str(n_item.get("name") or "Житель столицы").strip()
        is_dead = bool(n_item.get("is_dead", False))
        event_mem = str(n_item.get("event_memory") or "").strip()
        scene_note = str(n_item.get("scene_note") or "").strip()
        should_reg = bool(n_item.get("should_register", True))

        existing = None
        for a_npc in db["active"]:
            if a_npc.get("name", "").lower() == n_name.lower():
                existing = a_npc
                break

        if is_dead:
            if existing:
                db["active"].remove(existing)
            dead_rec = existing or copy.deepcopy(n_item)
            dead_rec["is_dead"] = True
            dead_rec["death_date"] = date_tag
            dead_rec["death_cause"] = n_item.get("death_cause") or "Скончался в ходе событий в столице"
            db["necrology"].append(dead_rec)
            changed = True
        else:
            if existing:
                if event_mem:
                    existing.setdefault("history", []).append(f"[{date_tag}] {event_mem}")
                    existing["history"] = existing["history"][-12:]
                    changed = True
                if scene_note:
                    existing.setdefault("last_scenes", []).append(f"[{dt_tag} | с {player_name}] {scene_note[:160]}")
                    existing["last_scenes"] = existing["last_scenes"][-6:]
                    changed = True
            elif should_reg and n_name not in ["Прохожий", "Слуга", "Горожанин", "Незнакомец"]:
                new_rec = {
                    "id": f"npc_{int(time.time())}_{random.randint(10, 99)}",
                    "name": n_name,
                    "kinship": n_item.get("kinship", "Житель столицы"),
                    "category": "family" if kinship_role else "city",
                    "owner_tg_id": initiator_tg_id,
                    "owner_char_name": player_char.get("name", "") if (kinship_role and player_char) else "",
                    "workplace": "—",
                    "estate": n_item.get("estate", "Житель Петербурга"),
                    "appearance": n_item.get("appearance", "—"),
                    "personality": n_item.get("personality", "—"),
                    "history": [f"[{date_tag}] {event_mem}"] if event_mem else [f"[{date_tag}] Впервые замечен в столице."],
                    "last_scenes": [f"[{dt_tag} | с {player_name}] {scene_note[:160]}"] if scene_note else [],
                }
                db["active"].append(new_rec)
                changed = True

    if changed:
        save_npcs_db(chat_id, db)

    return post_text, translations_text, npcs_data_list, katya_ooc, None


def format_npc_post_full_message(post_text, translations_text, npcs_data_list, katya_ooc=None):
    blocks = [post_text]

    if translations_text and translations_text.strip():
        blocks.append(f"📖 <b>Перевод сносок:</b>\n<i>{html.escape(translations_text.strip())}</i>")

    dead_notices = []
    if npcs_data_list:
        card_lines = ["🎭 <b>ДЕЙСТВУЮЩИЕ ЛИЦА СЦЕНЫ:</b>\n"]
        for idx, npc in enumerate(npcs_data_list, 1):
            n_name = html.escape(str(npc.get("name", "Персонаж")))
            n_kin = html.escape(str(npc.get("kinship", "Житель столицы")))
            n_est = html.escape(str(npc.get("estate", "—")))
            n_app = html.escape(str(npc.get("appearance", "—")))
            n_per = html.escape(str(npc.get("personality", "—")))
            is_dead = bool(npc.get("is_dead", False))
            status = "⚰️ <i>Погиб (перенесён в Некролог)</i>" if is_dead else "📌 <i>В столичном реестре</i>"

            if is_dead:
                cause = html.escape(str(npc.get("death_cause") or "в ходе ролевых событий"))
                dead_notices.append(f"// ⚰️ <b>Трагическая весть:</b> <b>{n_name}</b> скончался(лась) ({cause}) и вычеркнут(а) из списка живых (внесён в Некролог столицы).")

            card_lines.append(
                f"<b>{idx}. {n_name}</b> ({n_kin} / <i>{n_est}</i>)\n"
                f"• <b>Внешность:</b> {n_app}\n"
                f"• <b>Характер:</b> {n_per}\n"
                f"• <b>Статус:</b> {status}\n"
            )
        blocks.append(f"<blockquote expandable>{''.join(card_lines)}</blockquote>")

    if dead_notices:
        blocks.append("\n".join(dead_notices))

    if katya_ooc and katya_ooc.strip():
        c_text = katya_ooc.strip()
        if not c_text.startswith("//"):
            c_text = "// " + c_text
        blocks.append(f"<i>{html.escape(c_text)}</i>")

    return "\n\n".join(blocks)


# ==========================
# ИНТЕРАКТИВНЫЙ РЕЕСТР НПС (/нпс_реестр)
# ==========================

def build_npc_registry_view(chat_id, viewer_tg_id, tab="active", page=0):
    db = load_npcs_db(chat_id)
    items = db.get("active", []) if tab == "active" else db.get("necrology", [])

    per_page = 6
    total_pages = max(1, (len(items) + per_page - 1) // per_page)
    page = max(0, min(page, total_pages - 1))
    chunk = items[page * per_page:(page + 1) * per_page]

    title = "🎭 <b>ГОРОДСКОЙ РЕЕСТР НПС (1838)</b>" if tab == "active" else "⚰️ <b>СТОЛИЧНЫЙ НЕКРОЛОГ (ПОГИБШИЕ НПС)</b>"

    if not items:
        body = f"{title}\n<blockquote expandable>Здесь пока нет ни одной записи.</blockquote>"
        kb = [
            [InlineKeyboardButton("🎭 Живые НПС" if tab == "necro" else "⚰️ Некролог", callback_data=f"npcreg:{'active' if tab == 'necro' else 'necro'}:0:{viewer_tg_id}")],
            [InlineKeyboardButton("⬅️ В Реестр", callback_data=f"reg:menu:0:{viewer_tg_id}"), InlineKeyboardButton("❌ Закрыть", callback_data=f"reg:close:{viewer_tg_id}")]
        ]
        return body, InlineKeyboardMarkup(kb)

    lines = []
    btn_rows = []
    for offset, npc in enumerate(chunk):
        real_idx = page * per_page + offset + 1
        n_name = html.escape(str(npc.get("name", "Безымянный")))
        n_kin = html.escape(str(npc.get("kinship", "Горожанин")))
        n_est = html.escape(str(npc.get("estate", "—")))
        wp = npc.get("workplace", "—")
        wp_str = f" · 🏢 {html.escape(wp)}" if wp and wp != "—" else ""

        if tab == "active":
            lines.append(f"<b>{real_idx}. {n_name}</b> ({n_kin} / <i>{n_est}</i>){wp_str}")
            btn_rows.append([InlineKeyboardButton(f"🎭 {real_idx}. {npc.get('name', 'НПС')[:28]}", callback_data=f"npcreg:view:{real_idx-1}:{viewer_tg_id}")])
        else:
            d_date = npc.get("death_date", "1838")
            d_cause = html.escape(str(npc.get("death_cause", "Обстоятельства неизвестны")))
            lines.append(f"<b>{real_idx}. ⚰️ {n_name}</b> ({n_est})\n   <i>Дата:</i> {d_date} · <i>Причина:</i> {d_cause}")

    page_suffix = f" | Стр. {page + 1}/{total_pages}" if total_pages > 1 else ""
    body = f"{title}{page_suffix}\n<blockquote expandable>{chr(10).join(lines)}</blockquote>"

    nav_row = []
    if total_pages > 1:
        if page > 0:
            nav_row.append(InlineKeyboardButton("⬅️ Пред.", callback_data=f"npcreg:{tab}:{page - 1}:{viewer_tg_id}"))
        nav_row.append(InlineKeyboardButton(f"📄 {page + 1}/{total_pages}", callback_data=f"reg:noop:{viewer_tg_id}"))
        if page < total_pages - 1:
            nav_row.append(InlineKeyboardButton("След. ➡️", callback_data=f"npcreg:{tab}:{page + 1}:{viewer_tg_id}"))
    if nav_row:
        btn_rows.append(nav_row)

    toggle_btn = InlineKeyboardButton("⚰️ Открыть Некролог" if tab == "active" else "🎭 К живым НПС", callback_data=f"npcreg:{'necro' if tab == 'active' else 'active'}:0:{viewer_tg_id}")
    btn_rows.append([toggle_btn])
    btn_rows.append([InlineKeyboardButton("⬅️ В Реестр", callback_data=f"reg:menu:0:{viewer_tg_id}"), InlineKeyboardButton("❌ Закрыть", callback_data=f"reg:close:{viewer_tg_id}")])
    return body, InlineKeyboardMarkup(btn_rows)


async def handle_npc_registry_callback(query, context, clicker_user_id, is_adm, lore_chat_id):
    parts = query.data.split(":")
    tab = parts[1]
    db_npcs = load_npcs_db(lore_chat_id)
    active_list = db_npcs.get("active", [])

    if tab == "view":
        n_idx = int(parts[2])
        if not (0 <= n_idx < len(active_list)):
            await query.edit_message_text("// НПС не найден.")
            return
        npc_item = active_list[n_idx]
        h_lines = "\n".join(f"• {html.escape(str(h))}" for h in npc_item.get("history", [])) or "—"
        s_lines = "\n".join(f"• {html.escape(str(s))}" for s in npc_item.get("last_scenes", []))
        wp = npc_item.get("workplace", "—")
        wp_block = f"\n🏢 <b>Место службы:</b> {html.escape(wp)}" if wp and wp != "—" else ""
        owner_c = npc_item.get("owner_char_name", "")
        fam_block = f"\n👨‍👩‍👧 <b>Семья/Связь:</b> {html.escape(owner_c)} ({html.escape(npc_item.get('kinship', ''))})" if owner_c else ""
        scenes_part = f"\n\n🗣️ <b>Недавние встречи:</b>\n{s_lines}" if s_lines else ""

        text_card = (
            f"🎭 <b>КАРТОЧКА НПС: {html.escape(npc_item.get('name', 'НПС'))}</b>\n"
            f"🏛️ <b>Сословие/Чин:</b> {html.escape(npc_item.get('estate', '—'))}{fam_block}{wp_block}\n"
            f"👤 <b>Внешность:</b> {html.escape(npc_item.get('appearance', '—'))}\n"
            f"🧠 <b>Характер:</b> {html.escape(npc_item.get('personality', '—'))}\n"
            f"📜 <b>Летопись судьбы:</b>\n<blockquote expandable>{h_lines}{scenes_part}</blockquote>\n\n"
            f"💡 <i>Вызвать в сцену:</i> <code>/нпс {html.escape(npc_item.get('name', ''))}: [ваш пост]</code>"
        )
        can_manage = is_adm or (npc_item.get("owner_tg_id") == clicker_user_id)
        rows = []
        if can_manage:
            rows.append([
                InlineKeyboardButton("✏️ Дополнить историю", callback_data=f"npcreg:edit:{n_idx}:{clicker_user_id}"),
                InlineKeyboardButton("🏢 Нанять в бизнес", callback_data=f"npcreg:hire:{n_idx}:{clicker_user_id}")
            ])
            rows.append([
                InlineKeyboardButton("⚰️ В Некролог", callback_data=f"npcreg:necro:{n_idx}:{clicker_user_id}"),
                InlineKeyboardButton("🗑️ Удалить", callback_data=f"npcreg:del:{n_idx}:{clicker_user_id}")
            ])
        elif any(b.get("owner_user_id", "").endswith(f":{clicker_user_id}") for b in CITY_BUSINESSES):
            rows.append([InlineKeyboardButton("🏢 Нанять в своё заведение", callback_data=f"npcreg:hire:{n_idx}:{clicker_user_id}")])

        rows.append([InlineKeyboardButton("⬅️ К списку НПС", callback_data=f"npcreg:active:0:{clicker_user_id}")])
        await query.edit_message_text(text_card, reply_markup=InlineKeyboardMarkup(rows), parse_mode="HTML")
        return

    if tab == "edit":
        n_idx = int(parts[2])
        if 0 <= n_idx < len(active_list):
            npc_item = active_list[n_idx]
            if is_adm or npc_item.get("owner_tg_id") == clicker_user_id:
                context.user_data["waiting_npc_edit"] = {"chat_id": lore_chat_id, "idx": n_idx}
                await query.edit_message_text(
                    f"// ✏️ Напишите новую деталь биографии, правку характера или событие для <b>{html.escape(npc_item.get('name'))}</b> (или «отмена»):",
                    parse_mode="HTML"
                )
        return

    if tab == "hire":
        n_idx = int(parts[2])
        my_biz = [(i, b) for i, b in enumerate(CITY_BUSINESSES) if is_adm or str(b.get("owner_user_id", "")).endswith(f":{clicker_user_id}")]
        if not my_biz:
            await query.edit_message_text("// У вас нет своих заведений (/создать_бизнес).")
            return
        btns = [[InlineKeyboardButton(f"🏢 «{b.get('name')}»", callback_data=f"npcreg:hire_biz:{n_idx}:{b_i}:{clicker_user_id}")] for b_i, b in my_biz]
        btns.append([InlineKeyboardButton("⬅️ Отмена", callback_data=f"npcreg:view:{n_idx}:{clicker_user_id}")])
        await query.edit_message_text("// В какое заведение нанять этого НПС?", reply_markup=InlineKeyboardMarkup(btns))
        return

    if tab == "hire_biz":
        n_idx, b_idx = int(parts[2]), int(parts[3])
        if 0 <= n_idx < len(active_list) and 0 <= b_idx < len(CITY_BUSINESSES):
            npc_item = active_list[n_idx]
            biz = CITY_BUSINESSES[b_idx]
            npc_item["workplace"] = biz.get("name", "Заведение")
            npc_item.setdefault("history", []).append(f"[{_msk_date_tag()}] Поступил(а) на службу в заведение «{biz.get('name')}».")
            save_npcs_db(lore_chat_id, db_npcs)
            old_staff = biz.get("staff", "").strip()
            tag = f"{npc_item.get('name')} ({npc_item.get('estate', 'Служащий')})"
            if tag not in old_staff:
                biz["staff"] = f"{old_staff}, {tag}".strip(", ")
                save_businesses()
            await query.edit_message_text(
                f"// 🏢 <b>{html.escape(npc_item.get('name'))}</b> теперь служит в заведении <b>«{html.escape(biz.get('name'))}»</b>!",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ К карточке НПС", callback_data=f"npcreg:view:{n_idx}:{clicker_user_id}")]]),
                parse_mode="HTML"
            )
        return

    if tab in ["necro", "del"]:
        n_idx = int(parts[2])
        if 0 <= n_idx < len(active_list):
            npc_item = active_list[n_idx]
            if not (is_adm or npc_item.get("owner_tg_id") == clicker_user_id):
                return
            removed = active_list.pop(n_idx)
            if tab == "necro":
                removed["is_dead"] = True
                removed["death_date"] = _msk_date_tag()
                removed["death_cause"] = "Зафиксировано в архивах"
                db_npcs["necrology"].append(removed)
                save_npcs_db(lore_chat_id, db_npcs)
                await query.edit_message_text(f"// ⚰️ <b>{html.escape(removed.get('name'))}</b> перенесён в Некролог столицы.", parse_mode="HTML")
            else:
                save_npcs_db(lore_chat_id, db_npcs)
                await query.edit_message_text(f"// 🗑️ НПС <b>{html.escape(removed.get('name'))}</b> удалён из реестра.", parse_mode="HTML")
        return

    page = int(parts[2])
    text_out, markup = build_npc_registry_view(lore_chat_id, clicker_user_id, tab=tab, page=page)
    await query.edit_message_text(text_out, reply_markup=markup, parse_mode="HTML")


async def handle_npc_text_state(update, context, sender_user_id, lower, text):
    st = context.user_data.get("waiting_npc_edit")
    if not st:
        return False
    context.user_data.pop("waiting_npc_edit", None)
    if lower in ["отмена", "стоп", "нет"]:
        await update.message.reply_text("// Правка НПС отменена.")
        return True
    db = load_npcs_db(st["chat_id"])
    idx = st["idx"]
    if 0 <= idx < len(db["active"]):
        npc = db["active"][idx]
        npc.setdefault("history", []).append(f"[{_msk_date_tag()}] {text.strip()}")
        save_npcs_db(st["chat_id"], db)
        await update.message.reply_text(f"// ✅ История НПС <b>{html.escape(npc.get('name'))}</b> дополнена!", parse_mode="HTML")
    return True


# ==========================
# СИСТЕМА «СЕМЬЯ И УЗЫ» (НПС И ЖИВЫЕ ИГРОКИ)
# ==========================

def build_family_bonds_view(user_id_str, char_idx, viewer_tg_id, can_edit=True):
    chars = get_characters(user_id_str)
    if not (0 <= char_idx < len(chars)):
        return "// Персонаж не найден.", None
    char = chars[char_idx]
    bonds = char.setdefault("family_bonds", [])
    c_name = html.escape(str(char.get("name", "Персонаж")))

    if not bonds:
        body = "У этого персонажа пока нет прописанных семейных связей и близкого окружения.\n\n<i>Добавьте отца, мать, мачеху, супруга(у), слугу или связь с другим игроком!</i>"
    else:
        lines = []
        for i, b in enumerate(bonds, 1):
            icon = "🎭 НПС" if b.get("type") == "npc" else "👤 Игрок"
            b_role = html.escape(str(b.get("role", "Связь")))
            b_name = html.escape(str(b.get("name", "—")))
            uname_part = f" (@{html.escape(b['target_username'])})" if b.get("target_username") else ""
            lines.append(f"<b>{i}. {b_role}:</b> {b_name} <i>({icon}{uname_part})</i>")
        body = "\n".join(lines)

    text_out = f"👨‍👩‍👧 <b>СЕМЬЯ И УЗЫ: {c_name}</b>\n<blockquote expandable>{body}</blockquote>"

    rows = []
    for i, b in enumerate(bonds):
        rows.append([InlineKeyboardButton(f"{'🎭' if b.get('type') == 'npc' else '👤'} {b.get('role')}: {b.get('name')}"[:36], callback_data=f"fam:view:{i}:{char_idx}:{viewer_tg_id}")])

    if can_edit:
        rows.append([InlineKeyboardButton("➕ Добавить связь (НПС / Игрок)", callback_data=f"fam:add:{char_idx}:{viewer_tg_id}")])
    rows.append([InlineKeyboardButton("❌ Закрыть", callback_data=f"reg:close:{viewer_tg_id}")])
    return text_out, InlineKeyboardMarkup(rows)


async def create_family_npc_from_text(chat_id, owner_tg_id, owner_char, role_name, raw_desc):
    prompt = f"""
Пользователь создаёт личного/семейного НПС для своего персонажа ({owner_char.get('name')}, {owner_char.get('title')}/{owner_char.get('estate')}).
Роль НПС в семье/окружении: {role_name}
Описание от игрока: "{raw_desc}"

Составь подробный профиль этого НПС в Петербурге 1838 года.
Ответь СТРОГО чистым JSON:
{{
  "name": "Имя (и фамилия/титул, если есть)",
  "estate": "Сословие и чин",
  "appearance": "2-3 предложения о внешности",
  "personality": "Характер, манера речи и отношение к {owner_char.get('name')}",
  "history_summary": "1-2 предложения предыстории"
}}
"""
    raw, err = await generate_gemini_text_safe(prompt, model_name=MODEL_SMART, fallback_to_lite=True)
    data = parse_json_from_gemini(raw) if raw and not err else None
    if not isinstance(data, dict):
        data = {
            "name": raw_desc.split(",")[0].strip()[:40] or role_name,
            "estate": owner_char.get("estate", "Житель Петербурга"),
            "appearance": raw_desc[:200],
            "personality": f"{role_name} персонажа {owner_char.get('name')}",
            "history_summary": raw_desc[:250]
        }

    npc_id = f"npc_{int(time.time())}_{random.randint(100, 999)}"
    npc_obj = {
        "id": npc_id,
        "name": str(data.get("name") or role_name).strip(),
        "kinship": role_name,
        "category": "family",
        "owner_tg_id": owner_tg_id,
        "owner_char_name": owner_char.get("name", ""),
        "workplace": "—",
        "estate": str(data.get("estate") or "—"),
        "appearance": str(data.get("appearance") or "—"),
        "personality": str(data.get("personality") or "—"),
        "history": [f"[{_msk_date_tag()}] {data.get('history_summary') or raw_desc[:180]}"],
        "last_scenes": [],
    }

    db = load_npcs_db(chat_id)
    db["active"].append(npc_obj)
    save_npcs_db(chat_id, db)

    bond = {
        "id": f"fb_{int(time.time())}_{random.randint(10, 99)}",
        "type": "npc",
        "role": role_name,
        "name": npc_obj["name"],
        "npc_id": npc_id,
        "estate": npc_obj["estate"],
    }
    return npc_obj, bond


async def handle_family_callback(query, context, clicker_user_id, is_adm, chat_id, lore_chat_id):
    parts = query.data.split(":")
    prefix = parts[0]

    if prefix == "fambond_req":
        act, req_id = parts[1], parts[2]
        req = PENDING_BOND_REQUESTS.get(req_id)
        if not req:
            await query.answer("Запрос уже не актуален!", show_alert=True)
            return
        if clicker_user_id != req["to_tg_id"]:
            await query.answer("Этот запрос адресован другому игроку!", show_alert=True)
            return
        await query.answer()
        PENDING_BOND_REQUESTS.pop(req_id, None)
        if act == "no":
            await query.edit_message_text(f"// 🕊️ Игрок <b>{html.escape(req['to_char_name'])}</b> отклонил(а) предложение родства/связи.", parse_mode="HTML")
            return

        c1_list = get_characters(req["from_uid"])
        c2_list = get_characters(req["to_uid"])
        if 0 <= req["from_char_idx"] < len(c1_list) and 0 <= req["to_char_idx"] < len(c2_list):
            c1 = c1_list[req["from_char_idx"]]
            c2 = c2_list[req["to_char_idx"]]
            c1.setdefault("family_bonds", []).append({
                "id": f"fb_{int(time.time())}_1", "type": "player", "role": req["role_for_from"],
                "name": c2.get("name"), "target_uid": req["to_uid"], "target_tg_id": req["to_tg_id"], "target_username": req["to_uname"]
            })
            c2.setdefault("family_bonds", []).append({
                "id": f"fb_{int(time.time())}_2", "type": "player", "role": req["role_for_to"],
                "name": c1.get("name"), "target_uid": req["from_uid"], "target_tg_id": req["from_tg_id"], "target_username": req["from_uname"]
            })
            save_characters(req["from_uid"], c1_list)
            save_characters(req["to_uid"], c2_list)
            sync_char_sheet_to_lore(lore_chat_id, req["from_uid"], c1)
            sync_char_sheet_to_lore(lore_chat_id, req["to_uid"], c2)
            await query.edit_message_text(
                f"// ✨ <b>Узы скреплены!</b>\n"
                f"<b>{html.escape(c1.get('name'))}</b> и <b>{html.escape(c2.get('name'))}</b> отныне связаны как <i>{html.escape(req['role_for_from'])}</i> и <i>{html.escape(req['role_for_to'])}</i>!",
                parse_mode="HTML"
            )
        return

    sub = parts[1]
    user_id_str = f"{chat_id}:{clicker_user_id}"

    if sub == "list":
        c_idx = int(parts[2])
        txt, kb = build_family_bonds_view(user_id_str, c_idx, clicker_user_id)
        await query.edit_message_text(txt, reply_markup=kb, parse_mode="HTML")
        return

    if sub == "add":
        c_idx = int(parts[2])
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🎭 Личный / Семейный НПС", callback_data=f"fam:type:npc:{c_idx}:{clicker_user_id}")],
            [InlineKeyboardButton("👤 Реальный персонаж (Игрок)", callback_data=f"fam:type:plr:{c_idx}:{clicker_user_id}")],
            [InlineKeyboardButton("⬅️ Назад", callback_data=f"fam:list:{c_idx}:{clicker_user_id}")]
        ])
        await query.edit_message_text("// Кого вы хотите добавить в круг семьи или близких связей?", reply_markup=kb)
        return

    if sub == "type":
        btype, c_idx = parts[2], int(parts[3])
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("👑 Отец", callback_data=f"fam:role:father:{btype}:{c_idx}:{clicker_user_id}"),
             InlineKeyboardButton("💐 Мать", callback_data=f"fam:role:mother:{btype}:{c_idx}:{clicker_user_id}")],
            [InlineKeyboardButton("🥀 Мачеха", callback_data=f"fam:role:stepm:{btype}:{c_idx}:{clicker_user_id}"),
             InlineKeyboardButton("🎩 Отчим", callback_data=f"fam:role:stepf:{btype}:{c_idx}:{clicker_user_id}")],
            [InlineKeyboardButton("💍 Муж", callback_data=f"fam:role:husb:{btype}:{c_idx}:{clicker_user_id}"),
             InlineKeyboardButton("👰 Жена", callback_data=f"fam:role:wife:{btype}:{c_idx}:{clicker_user_id}")],
            [InlineKeyboardButton("💌 Жених / Невеста", callback_data=f"fam:role:fiance:{btype}:{c_idx}:{clicker_user_id}"),
             InlineKeyboardButton("🤝 Брат / Сестра", callback_data=f"fam:role:sib:{btype}:{c_idx}:{clicker_user_id}")],
            [InlineKeyboardButton("🤵 Слуга / Опекун", callback_data=f"fam:role:serv:{btype}:{c_idx}:{clicker_user_id}"),
             InlineKeyboardButton("✍️ Своя роль", callback_data=f"fam:role:custom:{btype}:{c_idx}:{clicker_user_id}")],
            [InlineKeyboardButton("⬅️ Назад", callback_data=f"fam:add:{c_idx}:{clicker_user_id}")]
        ])
        await query.edit_message_text("// Кем этот персонаж приходится вашему герою?", reply_markup=kb)
        return
    if sub == "sel_target":
        t_cidx = int(parts[2])
        draft = context.user_data.pop("fam_bond_draft", None)
        if not draft or t_cidx >= len(draft["t_chars"]):
            await query.edit_message_text("// Время выбора истекло. Начните привязку заново через /семья.")
            return

        st_plr = draft["st_plr"]
        t_char = draft["t_chars"][t_cidx]
        my_char = draft["my_chars"][st_plr["c_idx"]]
        t_uid = draft["t_uid"]
        t_tg_id = draft["t_tg_id"]
        t_uname = draft["t_uname"]

        req_id = f"fb{int(time.time())}{random.randint(10, 99)}"
        PENDING_BOND_REQUESTS[req_id] = {
            "from_uid": st_plr["uid"], "from_tg_id": clicker_user_id, "from_uname": draft.get("my_uname") or "",
            "from_char_idx": st_plr["c_idx"], "from_char_name": my_char.get("name", "Персонаж"),
            "to_uid": t_uid, "to_tg_id": t_tg_id, "to_uname": t_uname or "",
            "to_char_idx": t_cidx, "to_char_name": t_char.get("name", "Персонаж"),
            "role_for_from": st_plr["role"], "role_for_to": st_plr["rev_role"],
        }
        mention = f"@{t_uname}" if t_uname else f'<a href="tg://user?id={t_tg_id}">{html.escape(t_char.get("name"))}</a>'
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Подтвердить узы", callback_data=f"fambond_req:yes:{req_id}"),
            InlineKeyboardButton("❌ Отклонить", callback_data=f"fambond_req:no:{req_id}"),
        ]])
        await query.edit_message_text(
            f"// 💌 Запрос отправлен! Ждём согласия от {mention}.\n"
            f"Связываем: <b>{html.escape(my_char.get('name'))}</b> ({html.escape(st_plr['role'])}) ↔ <b>{html.escape(t_char.get('name'))}</b> ({html.escape(st_plr['rev_role'])}).",
            parse_mode="HTML"
        )
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"// 💌 {mention}, персонаж <b>{html.escape(my_char.get('name'))}</b> предлагает связать узы: <b>{html.escape(st_plr['role'])}</b> для вашей анкеты <b>{html.escape(t_char.get('name'))}</b>.\nПодтверждаете?",
            reply_markup=kb,
            parse_mode="HTML"
        )
        return
    if sub == "role":
        r_code, btype, c_idx = parts[2], parts[3], int(parts[4])
        if r_code == "custom":
            context.user_data["waiting_fam_custom_role"] = {"btype": btype, "c_idx": c_idx, "uid": user_id_str}
            await query.edit_message_text("// ✍️ Напишите текстом роль/отношение (например: <i>Тётушка</i>, <i>Крёстный отец</i>, <i>Заклятый враг</i>):", parse_mode="HTML")
            return

        role_name, reverse_role = ROLE_PRESETS.get(r_code, ("Родственник", "Родственник"))
        if btype == "npc":
            db = load_npcs_db(lore_chat_id)
            rows = [[InlineKeyboardButton("✨ Создать нового НПС", callback_data=f"fam:new_npc:{r_code}:{c_idx}:{clicker_user_id}")]]
            if db.get("active"):
                rows.append([InlineKeyboardButton("📜 Выбрать из Реестра НПС", callback_data=f"fam:reg_pick:{r_code}:{c_idx}:0:{clicker_user_id}")])
            rows.append([InlineKeyboardButton("⬅️ Назад", callback_data=f"fam:type:npc:{c_idx}:{clicker_user_id}")])
            await query.edit_message_text(f"// Выбрана роль: <b>{role_name}</b> (НПС). Создать нового или выбрать существующего?", reply_markup=InlineKeyboardMarkup(rows), parse_mode="HTML")
        else:
            context.user_data["waiting_fam_player"] = {"role": role_name, "rev_role": reverse_role, "c_idx": c_idx, "uid": user_id_str}
            await query.edit_message_text(
                f"// 👤 Выбрана роль: <b>{role_name}</b>.\nПришлите <code>@username</code> игрока (или имя его персонажа), с кем устанавливаем связь (либо «отмена»):",
                parse_mode="HTML"
            )
        return

    if sub == "new_npc":
        r_code, c_idx = parts[2], int(parts[3])
        role_name = ROLE_PRESETS.get(r_code, (r_code, r_code))[0]
        context.user_data["waiting_fam_npc_desc"] = {"role": role_name, "c_idx": c_idx, "uid": user_id_str}
        await query.edit_message_text(
            f"// 🎭 Опишите этого НПС (<b>{html.escape(role_name)}</b>) свободным текстом!\n"
            f"<i>Пример: Вольфганг, 54 года, строгий барон, хромает после войны, не терпит лжи.</i>\n<i>(Или «отмена»)</i>",
            parse_mode="HTML"
        )
        return

    if sub == "reg_pick":
        r_code, c_idx, pg = parts[2], int(parts[3]), int(parts[4])
        db = load_npcs_db(lore_chat_id)
        active = db.get("active", [])
        per_p = 6
        chunk = active[pg * per_p:(pg + 1) * per_p]
        rows = [[InlineKeyboardButton(f"🎭 {n.get('name')} ({n.get('estate', '—')})"[:38], callback_data=f"fam:bind_reg:{r_code}:{c_idx}:{pg * per_p + idx}:{clicker_user_id}")] for idx, n in enumerate(chunk)]
        nav = []
        if pg > 0:
            nav.append(InlineKeyboardButton("⬅️", callback_data=f"fam:reg_pick:{r_code}:{c_idx}:{pg - 1}:{clicker_user_id}"))
        if (pg + 1) * per_p < len(active):
            nav.append(InlineKeyboardButton("➡️", callback_data=f"fam:reg_pick:{r_code}:{c_idx}:{pg + 1}:{clicker_user_id}"))
        if nav:
            rows.append(nav)
        rows.append([InlineKeyboardButton("⬅️ Назад", callback_data=f"fam:role:{r_code}:npc:{c_idx}:{clicker_user_id}")])
        await query.edit_message_text("// Выберите НПС из городского реестра:", reply_markup=InlineKeyboardMarkup(rows))
        return

    if sub == "bind_reg":
        r_code, c_idx, n_idx = parts[2], int(parts[3]), int(parts[4])
        role_name = ROLE_PRESETS.get(r_code, (r_code, r_code))[0]
        db = load_npcs_db(lore_chat_id)
        chars = get_characters(user_id_str)
        if 0 <= n_idx < len(db["active"]) and 0 <= c_idx < len(chars):
            npc_obj = db["active"][n_idx]
            chars[c_idx].setdefault("family_bonds", []).append({
                "id": f"fb_{int(time.time())}", "type": "npc", "role": role_name,
                "name": npc_obj.get("name"), "npc_id": npc_obj.get("id", ""), "estate": npc_obj.get("estate", "—")
            })
            save_characters(user_id_str, chars)
            sync_char_sheet_to_lore(lore_chat_id, user_id_str, chars[c_idx])
            txt, kb = build_family_bonds_view(user_id_str, c_idx, clicker_user_id)
            await query.edit_message_text(f"// ✅ Связь добавлена!\n\n{txt}", reply_markup=kb, parse_mode="HTML")
        return

    if sub == "view":
        b_idx, c_idx = int(parts[2]), int(parts[3])
        chars = get_characters(user_id_str)
        if 0 <= c_idx < len(chars):
            bonds = chars[c_idx].get("family_bonds", [])
            if 0 <= b_idx < len(bonds):
                b = bonds[b_idx]
                b_type = "🎭 НПС" if b.get("type") == "npc" else "👤 Реальный игрок"
                hint = f"\n💡 <i>Вызвать в сцену:</i> <code>/нпс {html.escape(b.get('role'))}: [ваш пост]</code>" if b.get("type") == "npc" else ""
                txt = f"👨‍👩‍👧 <b>{html.escape(b.get('role'))}: {html.escape(b.get('name'))}</b> ({b_type}){hint}"
                kb = InlineKeyboardMarkup([
                    [InlineKeyboardButton("🗑️ Убрать связь", callback_data=f"fam:del:{b_idx}:{c_idx}:{clicker_user_id}")],
                    [InlineKeyboardButton("⬅️ К списку семьи", callback_data=f"fam:list:{c_idx}:{clicker_user_id}")]
                ])
                await query.edit_message_text(txt, reply_markup=kb, parse_mode="HTML")
        return

    if sub == "del":
        b_idx, c_idx = int(parts[2]), int(parts[3])
        chars = get_characters(user_id_str)
        if 0 <= c_idx < len(chars):
            bonds = chars[c_idx].get("family_bonds", [])
            if 0 <= b_idx < len(bonds):
                removed = bonds.pop(b_idx)
                save_characters(user_id_str, chars)
                if removed.get("type") == "player" and removed.get("target_uid"):
                    t_uid = removed["target_uid"]
                    t_chars = get_characters(t_uid)
                    for tc in t_chars:
                        if tc.get("name") == removed.get("name"):
                            tc["family_bonds"] = [
                                rb for rb in tc.get("family_bonds", [])
                                if not (rb.get("type") == "player" and rb.get("name") == chars[c_idx].get("name"))
                            ]
                            save_characters(t_uid, t_chars)
                            sync_char_sheet_to_lore(lore_chat_id, t_uid, tc)
                            break
                sync_char_sheet_to_lore(lore_chat_id, user_id_str, chars[c_idx])
            txt, kb = build_family_bonds_view(user_id_str, c_idx, clicker_user_id)
            await query.edit_message_text(f"// 🗑️ Связь удалена.\n\n{txt}", reply_markup=kb, parse_mode="HTML")
        return


async def handle_family_text_state(update, context, sender_user_id, username, chat_id, lore_chat_id, lower, text):
    st_role = context.user_data.get("waiting_fam_custom_role")
    if st_role:
        context.user_data.pop("waiting_fam_custom_role", None)
        if lower in ["отмена", "стоп", "нет"]:
            await update.message.reply_text("// Добавление связи отменено.")
            return True
        role_name = text.strip()[:40]
        if st_role["btype"] == "npc":
            context.user_data["waiting_fam_npc_desc"] = {"role": role_name, "c_idx": st_role["c_idx"], "uid": st_role["uid"]}
            await update.message.reply_text(f"// 🎭 Роль: <b>{html.escape(role_name)}</b>. Теперь опишите этого НПС свободным текстом (или «отмена»):", parse_mode="HTML")
        else:
            context.user_data["waiting_fam_player"] = {"role": role_name, "rev_role": role_name, "c_idx": st_role["c_idx"], "uid": st_role["uid"]}
            await update.message.reply_text(f"// 👤 Роль: <b>{html.escape(role_name)}</b>. Пришлите <code>@username</code> игрока или имя его персонажа:", parse_mode="HTML")
        return True

    st_npc = context.user_data.get("waiting_fam_npc_desc")
    if st_npc:
        context.user_data.pop("waiting_fam_npc_desc", None)
        if lower in ["отмена", "стоп", "нет"]:
            await update.message.reply_text("// Создание семейного НПС отменено.")
            return True
        chars = get_characters(st_npc["uid"])
        c_idx = st_npc["c_idx"]
        if not (0 <= c_idx < len(chars)):
            await update.message.reply_text("// Персонаж не найден.")
            return True
        wait_m = await update.message.reply_text("// Вписываю нового родственника в семейные архивы... ✒️")
        npc_obj, bond = await create_family_npc_from_text(lore_chat_id, sender_user_id, chars[c_idx], st_npc["role"], text)
        chars[c_idx].setdefault("family_bonds", []).append(bond)
        save_characters(st_npc["uid"], chars)
        sync_char_sheet_to_lore(lore_chat_id, st_npc["uid"], chars[c_idx])
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=wait_m.message_id)
        except Exception:
            pass
        txt, kb = build_family_bonds_view(st_npc["uid"], c_idx, sender_user_id)
        await update.message.reply_text(
            f"// ✨ НПС <b>{html.escape(npc_obj['name'])}</b> ({html.escape(st_npc['role'])}) создан!\n"
            f"Теперь можно звать его командой: <code>/нпс {html.escape(st_npc['role'])}: [пост]</code>\n\n{txt}",
            reply_markup=kb, parse_mode="HTML"
        )
        return True

    st_plr = context.user_data.get("waiting_fam_player")
    if st_plr:
        context.user_data.pop("waiting_fam_player", None)
        if lower in ["отмена", "стоп", "нет"]:
            await update.message.reply_text("// Отменено.")
            return True

        all_db = load_characters()
        resolve_fn = _m_attr("resolve_target_user_from_message")
        t_tg_id, _, t_uname, _ = resolve_fn(update, text, chat_id) if callable(resolve_fn) else (None, None, "", "")

        t_chars = []
        t_uid = None
        q = lower.strip("«»\"'.,!?@ ")

        # 1. Если ввели @username — ищем и в USERS_META, и по совпадению юзернейма в базе
        if text.strip().startswith("@"):
            clean_u = text.strip().lstrip("@").lower()
            t_uname = clean_u
            users_meta_dict = _m_attr("USERS_META") or {}
            for uid_k, u_data in users_meta_dict.items():
                if str(u_data.get("username", "")).lower() == clean_u:
                    t_tg_id = int(uid_k)
                    break

        # 2. Ищем анкеты по числовому ID
        if t_tg_id:
            suffix = f":{t_tg_id}"
            for k, v in all_db.items():
                if not k.endswith("_active") and (k == str(t_tg_id) or k.endswith(suffix)) and v:
                    t_chars = v
                    t_uid = k
                    break

        # 3. Если по юзернейму не нашли — ищем по имени персонажа по всей базе
        if not t_chars and q:
            for k, v in all_db.items():
                if k.endswith("_active") or not v:
                    continue
                for ch in v:
                    c_name_low = str(ch.get("name", "")).lower()
                    if q == c_name_low or q in c_name_low:
                        t_chars = v
                        t_uid = k
                        if ":" in k and k.split(":")[-1].isdigit():
                            t_tg_id = int(k.split(":")[-1])
                        break
                if t_chars:
                    break

        # 4. Находим анкету самого автора запроса
        my_chars = get_characters(st_plr["uid"])
        if not my_chars:
            suffix_my = f":{sender_user_id}"
            for k, v in all_db.items():
                if not k.endswith("_active") and (k == str(sender_user_id) or k.endswith(suffix_my)) and v:
                    my_chars = v
                    st_plr["uid"] = k
                    break

        if not my_chars or not (0 <= st_plr["c_idx"] < len(my_chars)):
            await update.message.reply_text("// Ошибка: не удалось определить вашу собственную анкету. Откройте /семья заново.")
            return True

        if not t_chars or not t_tg_id:
            await update.message.reply_text(
                "// ❌ Не удалось найти персонажа! Попробуйте написать <b>точное имя персонажа</b> (например: <i>Риккардо</i>) "
                "или ответьте (Reply) на любое сообщение этого игрока в чате.",
                parse_mode="HTML"
            )
            return True

        my_char = my_chars[st_plr["c_idx"]]

        # ЕСЛИ У ДРУГА НЕСКОЛЬКО ПЕРСОНАЖЕЙ — ДАЁМ ВЫБОР КНОПКАМИ!
        if len(t_chars) > 1:
            context.user_data["fam_bond_draft"] = {
                "st_plr": st_plr,
                "t_uid": t_uid,
                "t_tg_id": t_tg_id,
                "t_uname": t_uname,
                "t_chars": t_chars,
                "my_chars": my_chars,
                "my_uname": username or ""
            }
            btn_rows = []
            for idx_c, tc in enumerate(t_chars):
                c_title = tc.get("title", "")
                label = f"{tc.get('name')} ({c_title})" if c_title and c_title != "—" else tc.get('name')
                btn_rows.append([InlineKeyboardButton(f"👤 {label}"[:38], callback_data=f"fam:sel_target:{idx_c}:{sender_user_id}")])
            btn_rows.append([InlineKeyboardButton("❌ Отмена", callback_data=f"ev_mode:cancel:{sender_user_id}")])

            await update.message.reply_text(
                f"// 👥 У этого игрока несколько персонажей! Выберите, кого именно связываем узами с <b>{html.escape(my_char.get('name'))}</b>:",
                reply_markup=InlineKeyboardMarkup(btn_rows),
                parse_mode="HTML"
            )
            return True

        # ЕСЛИ ПЕРСОНАЖ ВСЕГО ОДИН — СРАЗУ ШЛЁМ ЗАПРОС
        t_char = t_chars[0]
        req_id = f"fb{int(time.time())}{random.randint(10, 99)}"
        PENDING_BOND_REQUESTS[req_id] = {
            "from_uid": st_plr["uid"], "from_tg_id": sender_user_id, "from_uname": username or "",
            "from_char_idx": st_plr["c_idx"], "from_char_name": my_char.get("name", "Персонаж"),
            "to_uid": t_uid, "to_tg_id": t_tg_id, "to_uname": t_uname or "",
            "to_char_idx": 0, "to_char_name": t_char.get("name", "Персонаж"),
            "role_for_from": st_plr["role"], "role_for_to": st_plr["rev_role"],
        }
        mention = f"@{t_uname}" if t_uname else f'<a href="tg://user?id={t_tg_id}">{html.escape(t_char.get("name"))}</a>'
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Подтвердить узы", callback_data=f"fambond_req:yes:{req_id}"),
            InlineKeyboardButton("❌ Отклонить", callback_data=f"fambond_req:no:{req_id}"),
        ]])
        await update.message.reply_text(
            f"// 💌 {mention}, персонаж <b>{html.escape(my_char.get('name'))}</b> указывает вас как: <b>{html.escape(st_plr['role'])}</b> для вашей анкеты <b>{html.escape(t_char.get('name'))}</b>.\nПодтверждаете эту связь?",
            reply_markup=kb, parse_mode="HTML"
        )
        return True

    return False