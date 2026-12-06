import datetime
import html
import json
import os
import random
import re
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto
from telegram.error import TelegramError

from config import MODEL_SMART, MODEL_LITE
from memory import supabase
from characters import load_characters
from ai_helpers import generate_gemini_text_safe, parse_json_from_gemini
from lore_system import load_char_lore_db

PERSISTENT_DIR = '/data' if os.path.exists('/data') else ('data' if os.path.exists('data') else '.')
BUSINESSES_FILE_NAME = "businesses.json"
BUSINESSES_FILE = os.path.join(PERSISTENT_DIR, BUSINESSES_FILE_NAME)

CITY_BUSINESSES = []


def _get_msk_now():
    return datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=3)))


def _today_tag():
    return _get_msk_now().strftime("%d.%m.1838")


def _ensure_biz_defaults(b):
    if not isinstance(b, dict):
        return b
    b.setdefault("name", "Заведение")
    b.setdefault("type", "—")
    b.setdefault("status", "—")
    b.setdefault("description", "—")
    b.setdefault("assortment", "—")
    b.setdefault("owner_name", "—")
    b.setdefault("owner_user_id", "")
    b.setdefault("photo_outside", "")
    b.setdefault("photo_inside", "")
    b.setdefault("district", "")
    b.setdefault("staff", "")
    b.setdefault("rumors", [])
    return b


def save_businesses():
    for b in CITY_BUSINESSES:
        _ensure_biz_defaults(b)
    if supabase:
        try:
            supabase.table("businesses").upsert({"id": 1, "data": CITY_BUSINESSES}).execute()
            supabase.table("businesses").delete().neq("id", 1).execute()
        except Exception as e:
            print("Ошибка сохранения businesses в Supabase:", e)
    try:
        with open(BUSINESSES_FILE, "w", encoding="utf-8") as f:
            json.dump(CITY_BUSINESSES, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def load_businesses():
    global CITY_BUSINESSES
    if supabase:
        try:
            res = supabase.table("businesses").select("*").execute()
            if res.data:
                rows_sorted = sorted(res.data, key=lambda r: r.get("id", 0))
                if len(rows_sorted) == 1 and isinstance(rows_sorted[0].get("data"), list):
                    CITY_BUSINESSES = [_ensure_biz_defaults(x) for x in rows_sorted[0]["data"]]
                else:
                    collected = []
                    for r in rows_sorted:
                        d = r.get("data")
                        if isinstance(d, list):
                            collected.extend(d)
                        elif isinstance(d, dict) and d:
                            collected.append(d)
                    CITY_BUSINESSES = [_ensure_biz_defaults(x) for x in collected]
                return
        except Exception as e:
            print("Ошибка загрузки businesses из Supabase:", e)

    local_path = BUSINESSES_FILE
    if not os.path.exists(local_path) and os.path.exists(f"data/{BUSINESSES_FILE_NAME}"):
        local_path = f"data/{BUSINESSES_FILE_NAME}"
    try:
        with open(local_path, "r", encoding="utf-8") as f:
            loaded = json.load(f)
            CITY_BUSINESSES = [_ensure_biz_defaults(x) for x in loaded] if isinstance(loaded, list) else []
    except FileNotFoundError:
        CITY_BUSINESSES = []

    if CITY_BUSINESSES and supabase:
        save_businesses()


load_businesses()


def get_business_index_by_query(query_str):
    q = str(query_str or "").strip().lower()
    if not q:
        return None
    if q.isdigit():
        idx = int(q) - 1
        if 0 <= idx < len(CITY_BUSINESSES):
            return idx
    for idx, b in enumerate(CITY_BUSINESSES):
        if q in str(b.get("name", "")).lower():
            return idx
    return None


def get_city_suppliers_context(chat_id):
    """
    Собирает краткую выжимку о том, чем занимаются персонажи и их семьи в городе
    (например, чья семья производит вино, ткань, чай и т.д.), чтобы связывать меню с лором игроков.
    """
    all_db = load_characters()
    prefix = f"{chat_id}:"
    lore_db = load_char_lore_db(chat_id) if chat_id else {"characters": {}}
    lines = []

    for uid, chars in all_db.items():
        if uid.endswith("_active") or (chat_id and not uid.startswith(prefix)) or not chars:
            continue
        for c in chars:
            cname = c.get("name", "—")
            occ = c.get("occupation", "—")
            fam = c.get("family", "—")
            hist = str(c.get("history", ""))[:180]
            lid = c.get("lore_id")
            lore_hist = ""
            if lid and lid in lore_db.get("characters", {}):
                lore_hist = str(lore_db["characters"][lid].get("history", ""))[:200]
            combined = " | ".join(p for p in [occ, fam, hist, lore_hist] if p and p != "—")
            if combined:
                lines.append(f"- {cname}: {combined[:320]}")

    if CITY_BUSINESSES:
        lines.append("Другие заведения города: " + ", ".join(f"«{b.get('name')}» ({b.get('type')})" for b in CITY_BUSINESSES))

    return "\n".join(lines[:30]) if lines else "Особых городских поставщиков не указано."


async def generate_business_assortment(name, b_type, status, owner_name, season_info="", chat_id=None):
    suppliers = get_city_suppliers_context(chat_id)
    prompt = f"""
Ты — Катя (Екатерина II), ведущая ролевой игры Петербурга 1838 года.
Сгенерируй меню или ассортимент для заведения:
Название: "{name}"
Тип: {b_type}
Статус: {status}
Владелец: {owner_name}
Текущий сезон: {season_info}

🏭 Возможные поставщики и промыслы персонажей города (используй, если подходит к типу заведения, ничего лишнего не выдумывая):
{suppliers}

Напиши 5–8 позиций товаров, блюд или услуг с короткими аппетитными/атмосферными описаниями и ценами в рублях и ассигнациях XIX века.
Ответь сразу готовым красивым списком без лишнего вступления (используй <b>жирный</b> и <i>курсив</i> HTML, без **).
"""
    text_res, err_msg = await generate_gemini_text_safe(prompt, model_name=MODEL_SMART, fallback_to_lite=True)
    if err_msg or not text_res:
        return "1. <b>Особое угощение от заведения</b> — <i>подаётся к столу с пылу с жару</i> — 5 руб. асс.\n2. <b>Чай из купеческих запасов</b> — <i>душистый, с лимоном и мёдом</i> — 1 руб. асс."
    return re.sub(r'\*\*(.+?)\*\*', r'<b>\1</b>', text_res).strip()


async def smart_edit_business_menu(biz, user_request, chat_id=None, more_ideas=False):
    """
    Умный редактор меню: понимает запросы вроде «добавь разного алкоголя и цены»,
    добавляет описания и подглядывает в промыслы персонажей/семей города + предлагает варианты.
    """
    _ensure_biz_defaults(biz)
    suppliers = get_city_suppliers_context(chat_id)
    extra_hint = "\nПредложи побольше интересных и свежих вариантов напитков/блюд на выбор!" if more_ideas else ""

    prompt = f"""
Ты — Катя (Екатерина II), помогаешь владельцу заведения «{biz['name']}» ({biz['type']}, владелец: {biz['owner_name']}) составить или обновить меню/ассортимент в Петербурге 1838 года.

Текущее меню заведения:
\"\"\"
{biz.get('assortment', 'Пока пусто')}
\"\"\"

Запрос владельца:
"{user_request}"
{extra_hint}

🏭 Промыслы и семейные производства персонажей города (ВАЖНО: если запрос касается товаров, которые производит персонаж или его семья — например, вино, выпечка, ткани — обязательно учти это и предложи реальную поставку от этого героя/семьи!):
{suppliers}

ТВОЯ ЗАДАЧА:
1. Подготовь обновлённый вариант меню (`new_menu`) по запросу владельца:
   - Сохрани прежние позиции (если владелец не просил их убрать/заменить),
   - Укажи цены XIX века (рубли/копейки/ассигнации),
   - Добавь короткие, вкусные и атмосферные описания позиций.
   - Используй только HTML-теги <b> и <i> (без **, <p>, <br>).
   - Уложись примерно в 600–1400 символов, чтобы меню читалось легко.
2. В поле `suggestion` (2–3 предложения от лица Кати с `//`) коротко прокомментируй результат, упомяни, если подтянула чьего-то местного поставщика, и предложи ещё 2–3 конкретных варианта, что можно докинуть (например, какие сорта вина, пива, закусок или услуг), спросив: утвердить так или подправить?

Ответь СТРОГО чистым JSON:
{{
  "new_menu": "итоговый текст меню",
  "suggestion": "// комментарий и варианты от Кати"
}}
"""
    raw, err = await generate_gemini_text_safe(prompt, model_name=MODEL_SMART, fallback_to_lite=True)
    data = parse_json_from_gemini(raw) if raw and not err else None
    if isinstance(data, dict) and data.get("new_menu"):
        new_menu = re.sub(r'\*\*(.+?)\*\*', r'<b>\1</b>', str(data["new_menu"])).strip()
        sugg = re.sub(r'\*\*(.+?)\*\*', r'<b>\1</b>', str(data.get("suggestion") or "// Вот обновлённый список, душа моя. Утверждаем?")).strip()
        return new_menu, sugg
    return None, "// Прости, милая, перо задрожало — попробуй сформулировать пожелание чуть иначе."


def maybe_add_business_rumor(biz_or_name, rumor_text):
    """Добавляет свежую молву в карточку заведения (максимум 6 последних записей)."""
    target = None
    if isinstance(biz_or_name, dict):
        target = biz_or_name
    else:
        q = str(biz_or_name or "").lower()
        for b in CITY_BUSINESSES:
            if q and q in b.get("name", "").lower():
                target = b
                break
    if not target:
        return False

    _ensure_biz_defaults(target)
    entry = f"[{_today_tag()}] {rumor_text.strip()}"
    rumors = target["rumors"]
    if rumors and rumors[-1] == entry:
        return False
    rumors.append(entry)
    target["rumors"] = rumors[-6:]
    save_businesses()
    return True


def _is_biz_owner(biz, user_id, sender_tg_id, is_admin_flag):
    if is_admin_flag:
        return True
    owner_uid = str(biz.get("owner_user_id") or "")
    if owner_uid == str(user_id):
        return True
    if ":" in owner_uid and owner_uid.split(":")[1].isdigit():
        return int(owner_uid.split(":")[1]) == int(sender_tg_id)
    return False


def _format_biz_overview(biz, view_side="outside"):
    _ensure_biz_defaults(biz)
    b_name = html.escape(str(biz.get("name", "—")))
    b_type = html.escape(str(biz.get("type", "—")))
    b_owner = html.escape(str(biz.get("owner_name", "—")))
    b_status = html.escape(str(biz.get("status", "—")))
    district = html.escape(str(biz.get("district") or "").strip())
    staff = html.escape(str(biz.get("staff") or "").strip())
    desc = html.escape(str(biz.get("description") or "—"))

    side_tag = "🏠 <b>Вид снаружи</b>" if view_side == "outside" else "🛋️ <b>Интерьер (внутри)</b>"
    has_out = bool(biz.get("photo_outside"))
    has_in = bool(biz.get("photo_inside"))
    no_photo_note = ""
    if view_side == "outside" and not has_out and not has_in:
        no_photo_note = "\n<i>(Фотографии пока не загружены владельцем)</i>"
    elif view_side == "outside" and not has_out and has_in:
        no_photo_note = "\n<i>(Фото фасада снаружи пока нет — показано фото внутри)</i>"
    elif view_side == "inside" and not has_in:
        no_photo_note = "\n<i>(Отдельное фото интерьера пока не добавлено)</i>"

    lines = [
        f"🏛️ <b>«{b_name}»</b> — {b_type}",
        f"{side_tag}{no_photo_note}",
        f"👑 <b>Владелец:</b> {b_owner}",
        f"📌 <b>Статус:</b> {b_status}",
    ]
    if district:
        lines.append(f"📍 <b>Район / Адрес:</b> {district}")
    if staff:
        lines.append(f"👥 <b>Персонал:</b> {staff}")
    if desc and desc != "—":
        lines.append(f"📝 <b>О заведении:</b> {desc}")

    rumors = biz.get("rumors", [])
    if rumors:
        lines.append("\n🗣️ <b>Молва о заведении:</b>")
        for r in rumors[-3:]:
            lines.append(f"• <i>{html.escape(r)}</i>")

    return "\n".join(lines)


def _format_biz_menu_text(biz):
    _ensure_biz_defaults(biz)
    b_name = html.escape(str(biz.get("name", "—")))
    menu = str(biz.get("assortment") or "Меню пока не составлено.")
    return f"📜 <b>МЕНЮ И ЦЕНЫ: «{b_name}»</b>\n\n{menu}"


def get_biz_card_markup(b_idx, biz, owner_id, can_manage=False):
    _ensure_biz_defaults(biz)
    rows = [
        [
            InlineKeyboardButton("🏠 Снаружи", callback_data=f"biz:tab:{b_idx}:outside:{owner_id}"),
            InlineKeyboardButton("🛋️ Внутри", callback_data=f"biz:tab:{b_idx}:inside:{owner_id}"),
            InlineKeyboardButton("📜 Меню и цены", callback_data=f"biz:tab:{b_idx}:menu:{owner_id}"),
        ]
    ]
    if can_manage:
        rows.append([InlineKeyboardButton("⚙️ Управление заведением", callback_data=f"biz:manage:{b_idx}:{owner_id}")])
    rows.append([InlineKeyboardButton("❌ Закрыть", callback_data=f"reg:close:{owner_id}")])
    return InlineKeyboardMarkup(rows)


def get_biz_manage_markup(b_idx, owner_id):
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📜 Править меню", callback_data=f"biz:m_menu:{b_idx}:{owner_id}"),
            InlineKeyboardButton("📸 Фото (Снаружи/Внутри)", callback_data=f"biz:m_photos:{b_idx}:{owner_id}"),
        ],
        [
            InlineKeyboardButton("📍 Район / Адрес", callback_data=f"biz:m_district:{b_idx}:{owner_id}"),
            InlineKeyboardButton("👥 Персонал", callback_data=f"biz:m_staff:{b_idx}:{owner_id}"),
        ],
        [InlineKeyboardButton("✏️ Описание и статус", callback_data=f"biz:m_desc:{b_idx}:{owner_id}")],
        [InlineKeyboardButton("⬅️ Назад к карточке", callback_data=f"biz:tab:{b_idx}:outside:{owner_id}")],
    ])


async def send_or_show_business_card(bot, chat_id, b_idx, viewer_tg_id, is_admin_flag, tab="outside", reply_to_msg=None):
    """Отправляет карточку заведения (с фото, если оно есть, или текстом, если фото ещё нет)."""
    if not (0 <= b_idx < len(CITY_BUSINESSES)):
        return
    biz = _ensure_biz_defaults(CITY_BUSINESSES[b_idx])
    user_id_str = f"{chat_id}:{viewer_tg_id}"
    can_manage = _is_biz_owner(biz, user_id_str, viewer_tg_id, is_admin_flag)
    markup = get_biz_card_markup(b_idx, biz, viewer_tg_id, can_manage=can_manage)

    if tab == "menu":
        text_out = _format_biz_menu_text(biz)
        if len(text_out) > 3800:
            text_out = text_out[:3790] + "..."
        msg_text = f"<blockquote expandable>{text_out}</blockquote>"
        if reply_to_msg:
            await reply_to_msg.reply_text(msg_text, reply_markup=markup, parse_mode="HTML")
        else:
            await bot.send_message(chat_id=chat_id, text=msg_text, reply_markup=markup, parse_mode="HTML")
        return

    caption = _format_biz_overview(biz, view_side=tab)
    photo_id = biz.get("photo_outside") if tab == "outside" else biz.get("photo_inside")
    if not photo_id:
        photo_id = biz.get("photo_outside") or biz.get("photo_inside")

    if photo_id:
        cap_trim = caption[:1000] + ("..." if len(caption) > 1000 else "")
        try:
            if reply_to_msg:
                await reply_to_msg.reply_photo(photo=photo_id, caption=cap_trim, reply_markup=markup, parse_mode="HTML")
            else:
                await bot.send_photo(chat_id=chat_id, photo=photo_id, caption=cap_trim, reply_markup=markup, parse_mode="HTML")
            return
        except TelegramError as e:
            print("Не удалось отправить фото заведения:", e)

    msg_text = f"<blockquote expandable>{caption}</blockquote>"
    if reply_to_msg:
        await reply_to_msg.reply_text(msg_text, reply_markup=markup, parse_mode="HTML")
    else:
        await bot.send_message(chat_id=chat_id, text=msg_text, reply_markup=markup, parse_mode="HTML")


async def handle_business_callback(query, context, clicker_tg_id, is_admin_flag, chat_id, lore_chat_id):
    """Обрабатывает все callback_data начинающиеся с `biz:`."""
    parts = query.data.split(":")
    sub = parts[1]
    user_id_str = f"{chat_id}:{clicker_tg_id}"

    if sub in ("view", "tab"):
        b_idx = int(parts[2])
        tab = parts[3] if sub == "tab" else "outside"
        if not (0 <= b_idx < len(CITY_BUSINESSES)):
            await query.edit_message_text("// Заведение не найдено в реестре.")
            return

        biz = _ensure_biz_defaults(CITY_BUSINESSES[b_idx])
        can_manage = _is_biz_owner(biz, user_id_str, clicker_tg_id, is_admin_flag)
        markup = get_biz_card_markup(b_idx, biz, clicker_tg_id, can_manage=can_manage)
        is_currently_photo = bool(query.message and query.message.photo)

        if tab == "menu":
            menu_txt = _format_biz_menu_text(biz)
            if is_currently_photo:
                if len(menu_txt) <= 1000:
                    try:
                        await query.edit_message_caption(caption=menu_txt, reply_markup=markup, parse_mode="HTML")
                        return
                    except TelegramError:
                        pass
                # Если меню длиннее 1000 символов — переводим окно в текстовую карточку
                try:
                    await query.message.delete()
                except Exception:
                    pass
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=f"<blockquote expandable>{menu_txt[:3600]}</blockquote>",
                    reply_markup=markup,
                    parse_mode="HTML"
                )
            else:
                await query.edit_message_text(
                    f"<blockquote expandable>{menu_txt[:3600]}</blockquote>",
                    reply_markup=markup,
                    parse_mode="HTML"
                )
            return

        # tab == "outside" или "inside"
        caption = _format_biz_overview(biz, view_side=tab)
        target_photo = biz.get("photo_outside") if tab == "outside" else biz.get("photo_inside")
        if not target_photo:
            target_photo = biz.get("photo_outside") or biz.get("photo_inside")

        if target_photo:
            cap_trim = caption[:1000] + ("..." if len(caption) > 1000 else "")
            if is_currently_photo:
                try:
                    await query.edit_message_media(
                        media=InputMediaPhoto(media=target_photo, caption=cap_trim, parse_mode="HTML"),
                        reply_markup=markup,
                    )
                    return
                except TelegramError:
                    try:
                        await query.edit_message_caption(caption=cap_trim, reply_markup=markup, parse_mode="HTML")
                        return
                    except TelegramError:
                        pass
            try:
                await query.message.delete()
            except Exception:
                pass
            await context.bot.send_photo(chat_id=chat_id, photo=target_photo, caption=cap_trim, reply_markup=markup, parse_mode="HTML")
            return

        # Фото вообще нет — текстовая карточка
        text_msg = f"<blockquote expandable>{caption}</blockquote>"
        if is_currently_photo:
            try:
                await query.message.delete()
            except Exception:
                pass
            await context.bot.send_message(chat_id=chat_id, text=text_msg, reply_markup=markup, parse_mode="HTML")
        else:
            await query.edit_message_text(text_msg, reply_markup=markup, parse_mode="HTML")
        return

    if sub == "manage":
        b_idx = int(parts[2])
        if not (0 <= b_idx < len(CITY_BUSINESSES)):
            return
        biz = _ensure_biz_defaults(CITY_BUSINESSES[b_idx])
        if not _is_biz_owner(biz, user_id_str, clicker_tg_id, is_admin_flag):
            return
        msg_txt = f"// ⚙️ <b>Управление заведением «{html.escape(biz['name'])}»</b>\nВыберите, что хотите настроить:"
        if query.message and query.message.photo:
            try:
                await query.message.delete()
            except Exception:
                pass
            await context.bot.send_message(chat_id=chat_id, text=msg_txt, reply_markup=get_biz_manage_markup(b_idx, clicker_tg_id), parse_mode="HTML")
        else:
            await query.edit_message_text(msg_txt, reply_markup=get_biz_manage_markup(b_idx, clicker_tg_id), parse_mode="HTML")
        return

    if sub == "m_photos":
        b_idx = int(parts[2])
        if not (0 <= b_idx < len(CITY_BUSINESSES)):
            return
        biz = _ensure_biz_defaults(CITY_BUSINESSES[b_idx])
        if not _is_biz_owner(biz, user_id_str, clicker_tg_id, is_admin_flag):
            return
        out_st = "✅ загружено" if biz.get("photo_outside") else "⬜️ нет"
        in_st = "✅ загружено" if biz.get("photo_inside") else "⬜️ нет"
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton(f"🏠 Загрузить Снаружи ({out_st})", callback_data=f"biz:up_photo:{b_idx}:outside:{clicker_tg_id}"),
                InlineKeyboardButton(f"🛋️ Загрузить Внутри ({in_st})", callback_data=f"biz:up_photo:{b_idx}:inside:{clicker_tg_id}"),
            ],
            [InlineKeyboardButton("🗑️ Очистить фото", callback_data=f"biz:clear_photos:{b_idx}:{clicker_tg_id}")],
            [InlineKeyboardButton("⬅️ Назад", callback_data=f"biz:manage:{b_idx}:{clicker_tg_id}")],
        ])
        await query.edit_message_text(
            f"// 📸 <b>Фотографии для «{html.escape(biz['name'])}»</b>\n"
            "Нажмите на нужную кнопку и отправьте фотографию в чат (в группе ваше исходное фото будет сразу удалено для чистоты).",
            reply_markup=kb,
            parse_mode="HTML"
        )
        return

    if sub == "up_photo":
        b_idx = int(parts[2])
        side = parts[3]
        if not (0 <= b_idx < len(CITY_BUSINESSES)):
            return
        biz = _ensure_biz_defaults(CITY_BUSINESSES[b_idx])
        if not _is_biz_owner(biz, user_id_str, clicker_tg_id, is_admin_flag):
            return
        context.user_data["waiting_biz_photo"] = {"b_idx": b_idx, "side": side}
        side_name = "снаружи (фасад)" if side == "outside" else "внутри (интерьер)"
        await query.edit_message_text(
            f"// 📸 Пришлите фотографию <b>{side_name}</b> для заведения «{html.escape(biz['name'])}» следующим сообщением.\n"
            "<i>(Для отмены напишите «отмена»)</i>",
            parse_mode="HTML"
        )
        return

    if sub == "clear_photos":
        b_idx = int(parts[2])
        if not (0 <= b_idx < len(CITY_BUSINESSES)):
            return
        biz = _ensure_biz_defaults(CITY_BUSINESSES[b_idx])
        if not _is_biz_owner(biz, user_id_str, clicker_tg_id, is_admin_flag):
            return
        biz["photo_outside"] = ""
        biz["photo_inside"] = ""
        save_businesses()
        await query.edit_message_text(
            f"// 🗑️ Фотографии заведения «{html.escape(biz['name'])}» очищены.",
            reply_markup=get_biz_manage_markup(b_idx, clicker_tg_id),
            parse_mode="HTML"
        )
        return

    if sub in ("m_menu", "m_district", "m_staff", "m_desc"):
        b_idx = int(parts[2])
        if not (0 <= b_idx < len(CITY_BUSINESSES)):
            return
        biz = _ensure_biz_defaults(CITY_BUSINESSES[b_idx])
        if not _is_biz_owner(biz, user_id_str, clicker_tg_id, is_admin_flag):
            return
        context.user_data["waiting_biz_edit"] = {"b_idx": b_idx, "field": sub}
        prompts_map = {
            "m_menu": (
                f"// 📜 <b>Меню «{html.escape(biz['name'])}»</b>\n"
                "Напишите в свободной форме, что добавить, убрать или изменить в меню и ценах — я красиво всё оформлю, добавлю описания и учту поставщиков в городе!\n"
                "<i>Примеры: «добавь разного алкоголя и укажи цены», «убери уху и сделай описания к блюдам».\n(Для отмены напишите «отмена»)</i>"
            ),
            "m_district": (
                f"// 📍 Укажите <b>район и адрес</b> заведения «{html.escape(biz['name'])}» в Петербурге:\n"
                "<i>Пример: Набережная Мойки, д. 18 (или «очистить» / «отмена»)</i>"
            ),
            "m_staff": (
                f"// 👥 Укажите <b>персонал / работников</b> заведения «{html.escape(biz['name'])}»:\n"
                "<i>Пример: Управляющий Иван Петров, повар-француз месье Жан (или «очистить» / «отмена»)</i>"
            ),
            "m_desc": (
                f"// ✏️ Напишите новое <b>описание</b> экстерьера/интерьера (или статус) для «{html.escape(biz['name'])}»:\n"
                "<i>(Для отмены напишите «отмена»)</i>"
            ),
        }
        await query.edit_message_text(prompts_map[sub], parse_mode="HTML")
        return

    if sub == "menu_accept":
        draft = context.user_data.pop("pending_biz_menu_draft", None)
        if not draft:
            await query.edit_message_text("// Черновик меню уже устарел.")
            return
        b_idx = draft["b_idx"]
        if 0 <= b_idx < len(CITY_BUSINESSES):
            CITY_BUSINESSES[b_idx]["assortment"] = draft["new_menu"]
            save_businesses()
            await query.edit_message_text(
                f"// ✅ Меню заведения <b>«{html.escape(CITY_BUSINESSES[b_idx]['name'])}»</b> обновлено и сохранено!",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("📜 Открыть карточку", callback_data=f"biz:tab:{b_idx}:menu:{clicker_tg_id}")]
                ]),
                parse_mode="HTML"
            )
        return

    if sub == "menu_more":
        draft = context.user_data.get("pending_biz_menu_draft")
        if not draft:
            await query.edit_message_text("// Черновик уже устарел.")
            return
        b_idx = draft["b_idx"]
        biz = CITY_BUSINESSES[b_idx]
        await query.edit_message_text("// Подбираю ещё идеи и варианты для вашего меню... 🍷✒️")
        new_menu, sugg = await smart_edit_business_menu(biz, draft["last_request"], chat_id=lore_chat_id, more_ideas=True)
        if not new_menu:
            await query.edit_message_text(sugg)
            return
        draft["new_menu"] = new_menu
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("✅ Утвердить", callback_data=f"biz:menu_accept:{clicker_tg_id}"),
                InlineKeyboardButton("🎲 Ещё варианты", callback_data=f"biz:menu_more:{clicker_tg_id}"),
            ],
            [
                InlineKeyboardButton("✏️ Уточнить", callback_data=f"biz:menu_tweak:{clicker_tg_id}"),
                InlineKeyboardButton("❌ Отмена", callback_data=f"biz:menu_cancel:{clicker_tg_id}"),
            ],
        ])
        preview = f"{sugg}\n\n<blockquote expandable>{new_menu[:3000]}</blockquote>"
        await query.edit_message_text(preview, reply_markup=kb, parse_mode="HTML")
        return

    if sub == "menu_tweak":
        draft = context.user_data.get("pending_biz_menu_draft")
        if not draft:
            await query.edit_message_text("// Черновик уже устарел.")
            return
        context.user_data["waiting_biz_edit"] = {"b_idx": draft["b_idx"], "field": "m_menu"}
        await query.edit_message_text("// Напишите, что поправить или какие из предложенных вариантов добавить:")
        return

    if sub == "menu_cancel":
        context.user_data.pop("pending_biz_menu_draft", None)
        await query.edit_message_text("// Правка меню отменена.")
        return


async def handle_business_photo_state(update, context, user_id, sender_tg_id, is_admin_flag):
    """Перехватывает фото, если владелец загружает снимок снаружи/внутри для заведения. Возвращает True, если обработано."""
    state = context.user_data.get("waiting_biz_photo")
    if not state or not update.message or not update.message.photo:
        return False

    context.user_data.pop("waiting_biz_photo", None)
    b_idx = state["b_idx"]
    side = state["side"]
    chat_id = update.effective_chat.id

    if not (0 <= b_idx < len(CITY_BUSINESSES)):
        await update.message.reply_text("// Заведение не найдено.")
        return True

    biz = _ensure_biz_defaults(CITY_BUSINESSES[b_idx])
    if not _is_biz_owner(biz, user_id, sender_tg_id, is_admin_flag):
        return True

    file_id = update.message.photo[-1].file_id
    if side == "outside":
        biz["photo_outside"] = file_id
        side_ru = "снаружи"
    else:
        biz["photo_inside"] = file_id
        side_ru = "внутри"

    save_businesses()

    # Удаляем сырое фото пользователя в группе для чистоты чата
    if update.effective_chat.type != "private":
        try:
            await update.message.delete()
        except Exception:
            pass

    await context.bot.send_message(
        chat_id=chat_id,
        text=f"// 📸 Фото <b>{side_ru}</b> прикреплено к заведению «{html.escape(biz['name'])}»!",
        parse_mode="HTML"
    )
    await send_or_show_business_card(
        context.bot, chat_id, b_idx, sender_tg_id, is_admin_flag, tab=side
    )
    return True


async def handle_business_text_state(update, context, user_id, sender_tg_id, is_admin_flag, lore_chat_id):
    """Обрабатывает текстовый ввод при редактировании меню/адреса/персонала/описания заведения."""
    text = (update.message.text or "").strip()
    low = text.lower()
    chat_id = update.effective_chat.id

    if context.user_data.get("waiting_biz_photo") and low in ("отмена", "стоп", "нет"):
        context.user_data.pop("waiting_biz_photo", None)
        await update.message.reply_text("// Загрузка фото заведения отменена.")
        return True

    state = context.user_data.get("waiting_biz_edit")
    if not state:
        return False

    context.user_data.pop("waiting_biz_edit", None)
    if low in ("отмена", "стоп", "нет"):
        await update.message.reply_text("// Редактирование заведения отменено.")
        return True

    b_idx = state["b_idx"]
    field = state["field"]
    if not (0 <= b_idx < len(CITY_BUSINESSES)):
        await update.message.reply_text("// Заведение не найдено.")
        return True

    biz = _ensure_biz_defaults(CITY_BUSINESSES[b_idx])
    if not _is_biz_owner(biz, user_id, sender_tg_id, is_admin_flag):
        return True

    if field == "m_district":
        biz["district"] = "" if low in ("очистить", "удалить", "сброс") else text
        save_businesses()
        await update.message.reply_text(
            f"// 📍 Район и адрес для «{html.escape(biz['name'])}» обновлён!",
            reply_markup=get_biz_manage_markup(b_idx, sender_tg_id),
            parse_mode="HTML"
        )
        return True

    if field == "m_staff":
        biz["staff"] = "" if low in ("очистить", "удалить", "сброс") else text
        save_businesses()
        await update.message.reply_text(
            f"// 👥 Персонал заведения «{html.escape(biz['name'])}» обновлён!",
            reply_markup=get_biz_manage_markup(b_idx, sender_tg_id),
            parse_mode="HTML"
        )
        return True

    if field == "m_desc":
        biz["description"] = text
        save_businesses()
        await update.message.reply_text(
            f"// ✏️ Описание заведения «{html.escape(biz['name'])}» обновлено!",
            reply_markup=get_biz_manage_markup(b_idx, sender_tg_id),
            parse_mode="HTML"
        )
        return True

    if field == "m_menu":
        working = await update.message.reply_text("// Составляю обновлённое меню с ценами и описаниями... 📜✒️")
        new_menu, sugg = await smart_edit_business_menu(biz, text, chat_id=lore_chat_id)
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=working.message_id)
        except Exception:
            pass

        if not new_menu:
            await update.message.reply_text(sugg)
            return True

        context.user_data["pending_biz_menu_draft"] = {
            "b_idx": b_idx,
            "new_menu": new_menu,
            "last_request": text,
        }
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("✅ Утвердить", callback_data=f"biz:menu_accept:{sender_tg_id}"),
                InlineKeyboardButton("🎲 Ещё варианты", callback_data=f"biz:menu_more:{sender_tg_id}"),
            ],
            [
                InlineKeyboardButton("✏️ Уточнить", callback_data=f"biz:menu_tweak:{sender_tg_id}"),
                InlineKeyboardButton("❌ Отмена", callback_data=f"biz:menu_cancel:{sender_tg_id}"),
            ],
        ])
        await update.message.reply_text(
            f"{sugg}\n\n<blockquote expandable>{new_menu[:3000]}</blockquote>",
            reply_markup=kb,
            parse_mode="HTML"
        )
        return True

    return False