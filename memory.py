import os
import copy
from supabase import create_client, Client
from config import SUPABASE_URL, SUPABASE_KEY

# Инициализация подключения к Supabase
supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY) if SUPABASE_URL and SUPABASE_KEY else None

USER_MEMORY = {}
USER_PROFILE = {}
VISUAL_MEMORY = {}

# Отслеживание только тех ключей, которые реально изменились в памяти
_DIRTY_KEYS = set()

def make_user_key(user_id):
    return str(user_id)

def load_user_data_from_db(user_id):
    """Подгружает данные пользователя или ветки группы (rp:/flood:) из Supabase."""
    uid = make_user_key(user_id)
    if not supabase:
        USER_MEMORY.setdefault(uid, [])
        USER_PROFILE.setdefault(uid, {})
        VISUAL_MEMORY.setdefault(uid, [])
        return
    try:
        res = supabase.table("bot_memory").select("*").eq("user_id", uid).execute()
        if res.data and len(res.data) > 0:
            row = res.data[0]
            USER_MEMORY[uid] = row.get("memory", []) or []
            USER_PROFILE[uid] = row.get("profile", {}) or {}
            VISUAL_MEMORY[uid] = row.get("visual_memory", []) or []
        else:
            USER_MEMORY.setdefault(uid, [])
            USER_PROFILE.setdefault(uid, {})
            VISUAL_MEMORY.setdefault(uid, [])
    except Exception as e:
        print(f"[Supabase memory] Ошибка загрузки для {uid}:", e)
        USER_MEMORY.setdefault(uid, [])
        USER_PROFILE.setdefault(uid, {})
        VISUAL_MEMORY.setdefault(uid, [])

def sync_user_to_db(user_id):
    """Атомарно сохраняет память одного пользователя или комнаты в облако Supabase."""
    uid = make_user_key(user_id)
    if not supabase:
        _DIRTY_KEYS.discard(uid)
        return
    try:
        supabase.table("bot_memory").upsert({
            "user_id": uid,
            "memory": USER_MEMORY.get(uid, []),
            "profile": USER_PROFILE.get(uid, {}),
            "visual_memory": VISUAL_MEMORY.get(uid, [])
        }).execute()
        _DIRTY_KEYS.discard(uid)
    except Exception as e:
        print(f"[Supabase memory] Ошибка сохранения для {uid}:", e)

def get_memory(user_id):
    """Возвращает историю сообщений диалога, РП-ветки (rp:...) или флуда (flood:...)."""
    key = make_user_key(user_id)
    if key not in USER_MEMORY:
        load_user_data_from_db(key)
    return USER_MEMORY.get(key, [])

def add_memory(user_id, message):
    key = make_user_key(user_id)
    history = get_memory(key)
    history.append(message)
    _DIRTY_KEYS.add(key)
    sync_user_to_db(key)

def save_memory(target_user_id=None):
    """
    Синхронизирует память.
    Если передан target_user_id — сохраняет ТОЛЬКО его (быстро!).
    Иначе сохраняет только реально изменившиеся ключи, не трогая остальных.
    """
    if target_user_id is not None:
        sync_user_to_db(target_user_id)
        return

    # Сохраняем только те ключи, где были реальные изменения
    for uid in list(_DIRTY_KEYS):
        sync_user_to_db(uid)

def clear_user_memory(user_id):
    key = make_user_key(user_id)
    USER_MEMORY[key] = []
    _DIRTY_KEYS.add(key)
    sync_user_to_db(key)

def get_profile(user_id):
    key = make_user_key(user_id)
    if key not in USER_PROFILE:
        load_user_data_from_db(key)
    return USER_PROFILE.get(key, {})

def set_profile(user_id, field_key, value):
    key = make_user_key(user_id)
    if key not in USER_PROFILE:
        load_user_data_from_db(key)
    USER_PROFILE[key][field_key] = value
    _DIRTY_KEYS.add(key)
    sync_user_to_db(key)

def get_visual_memory(user_id):
    key = make_user_key(user_id)
    if key not in VISUAL_MEMORY:
        load_user_data_from_db(key)
    return VISUAL_MEMORY.get(key, [])

def save_visual_memory(user_id, item):
    key = make_user_key(user_id)
    memory = get_visual_memory(key)
    memory.append(item)
    _DIRTY_KEYS.add(key)
    sync_user_to_db(key)

def clear_visual_memory(user_id):
    key = make_user_key(user_id)
    VISUAL_MEMORY[key] = []
    _DIRTY_KEYS.add(key)
    sync_user_to_db(key)