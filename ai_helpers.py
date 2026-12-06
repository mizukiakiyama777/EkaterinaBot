import asyncio
import json
import re
import time
import html

from google import genai
from duckduckgo_search import DDGS

from config import GEMINI_KEYS, MODEL_SMART, MODEL_LITE
from errors import (
    QUOTA_ERROR,
    NO_KEY_ERROR,
    REGION_ERROR,
    SERVER_ERROR,
    UNKNOWN_ERROR,
)

# ==========================
# Состояние ключей и карантин
# ==========================

_KEY_RING_POS = 0
_MODEL_KEY_COOLDOWNS = {}   # (model_name, api_key) -> timestamp
_GLOBAL_KEY_COOLDOWNS = {}  # api_key -> timestamp (для битых/заблокированных по региону ключей)


def get_gemini_text(response):
    """Безопасно извлекает текст из ответа Gemini, исключая ошибки NoneType."""
    if not response:
        return ""
    try:
        if hasattr(response, "text") and response.text:
            return response.text.strip()
    except Exception:
        pass

    try:
        if hasattr(response, "candidates") and response.candidates:
            for cand in response.candidates:
                if cand.content and cand.content.parts:
                    parts_text = [
                        p.text for p in cand.content.parts
                        if hasattr(p, "text") and p.text
                    ]
                    if parts_text:
                        return "\n".join(parts_text).strip()
    except Exception:
        pass
    return ""


def classify_gemini_error(exc):
    """Определяет тип ошибки Gemini и возвращает соответствующий текст из errors.py."""
    msg = str(exc).lower()
    if any(k in msg for k in ["429", "quota", "resource_exhausted", "rate limit", "too many requests"]):
        return "quota", QUOTA_ERROR
    if any(k in msg for k in ["api_key_invalid", "api key not valid", "invalid api key", "401", "403", "permission_denied", "unauthenticated"]):
        return "no_key", NO_KEY_ERROR
    if any(k in msg for k in ["location", "region", "country", "failed_precondition", "not supported in your"]):
        return "region", REGION_ERROR
    if any(k in msg for k in ["500", "502", "503", "504", "unavailable", "internal", "overloaded", "deadline", "timed out", "timeout", "connection"]):
        return "server", SERVER_ERROR
    return "unknown", UNKNOWN_ERROR


def _pick_ordered_keys(model_name):
    """Возвращает список ключей: сначала живые (по кругу), затем находящиеся в карантине."""
    global _KEY_RING_POS
    if not GEMINI_KEYS:
        return []

    n = len(GEMINI_KEYS)
    start = _KEY_RING_POS % n
    _KEY_RING_POS = (_KEY_RING_POS + 1) % n

    rotated = [GEMINI_KEYS[(start + i) % n] for i in range(n)]
    now = time.time()

    healthy = []
    cooled = []
    for k in rotated:
        g_until = _GLOBAL_KEY_COOLDOWNS.get(k, 0)
        m_until = _MODEL_KEY_COOLDOWNS.get((model_name, k), 0)
        until = max(g_until, m_until)
        if until <= now:
            healthy.append(k)
        else:
            cooled.append((until, k))

    # Если все ключи временно в карантине, пробуем 2 самых «остывших» на всякий случай
    if not healthy and cooled:
        cooled.sort(key=lambda item: item[0])
        return [k for _, k in cooled[:min(2, len(cooled))]]

    return healthy


def create_client(api_key=None):
    key = api_key or (GEMINI_KEYS[0] if GEMINI_KEYS else "")
    return genai.Client(api_key=key)


async def call_gemini_async(messages, model_name=MODEL_SMART, api_key=None):
    """Выполняет запрос к Gemini в отдельном потоке."""
    def _sync_call():
        client = create_client(api_key=api_key)
        return client.models.generate_content(model=model_name, contents=messages)
    return await asyncio.to_thread(_sync_call)


async def _run_model_with_keys(messages, model_name):
    """Прогоняет запрос по всем доступным ключам для одной модели."""
    candidate_keys = _pick_ordered_keys(model_name)
    if not candidate_keys:
        return "", NO_KEY_ERROR, "no_key"

    last_err_msg = UNKNOWN_ERROR
    last_err_type = "unknown"

    for idx, api_key in enumerate(candidate_keys, 1):
        try:
            response = await call_gemini_async(messages, model_name=model_name, api_key=api_key)
            text = get_gemini_text(response)
            if text:
                return text, None, None
            # Пустой ответ — считаем временным сбоем и пробуем другой ключ
            print(f"[Gemini {model_name}] Пустой ответ (ключ #{idx}/{len(candidate_keys)}), пробую следующий ключ...")
            _MODEL_KEY_COOLDOWNS[(model_name, api_key)] = time.time() + 10
            last_err_type = "server"
            last_err_msg = SERVER_ERROR
        except Exception as e:
            print(f"ОШИБКА GEMINI ({model_name}, попытка {idx}/{len(candidate_keys)}):", e)
            err_type, err_msg = classify_gemini_error(e)
            last_err_type = err_type
            last_err_msg = err_msg

            now = time.time()
            if err_type == "quota":
                _MODEL_KEY_COOLDOWNS[(model_name, api_key)] = now + 65
            elif err_type in ("no_key", "region"):
                _GLOBAL_KEY_COOLDOWNS[api_key] = now + 3600
            else:
                _MODEL_KEY_COOLDOWNS[(model_name, api_key)] = now + 10

    return "", last_err_msg, last_err_type


async def generate_gemini_text_safe(messages, model_name=MODEL_SMART, fallback_to_lite=True):
    """
    Надёжный вызов Gemini:
    1. Перебирает все живые ключи для выбранной модели при любых ошибках/пустом ответе.
    2. Если модель != MODEL_LITE и все ключи на ней упали — страхует через MODEL_LITE.
    """
    text, err_msg, err_type = await _run_model_with_keys(messages, model_name)
    if text:
        return text, None

    if fallback_to_lite and model_name != MODEL_LITE:
        print(f"[Gemini Fallback] {model_name} недоступна ({err_type}), переключаюсь на страховку {MODEL_LITE}...")
        lite_text, lite_err, _ = await _run_model_with_keys(messages, MODEL_LITE)
        if lite_text:
            return lite_text, None
        return "", lite_err or err_msg

    return "", err_msg


def parse_json_from_gemini(raw_text, default=None):
    """Аккуратно извлекает JSON-объект или JSON-список из ответа модели."""
    if not raw_text:
        return default
    clean = re.sub(r'```(?:json)?\s*', '', str(raw_text), flags=re.IGNORECASE)
    clean = clean.replace('```', '').strip()

    try:
        return json.loads(clean)
    except Exception:
        pass

    for pattern in (r'\{[\s\S]*\}', r'\[[\s\S]*\]'):
        m = re.search(pattern, clean)
        if m:
            try:
                return json.loads(m.group(0))
            except Exception:
                continue
    return default


# ==========================
# ПОИСК В ИНТЕРНЕТЕ С ИСТОЧНИКАМИ (DUCKDUCKGO)
# ==========================

async def ask_gemini_with_web_search(query_text, user_id=None):
    """Выполняет бесплатный поиск через DuckDuckGo, отбирает полезные ссылки и отвечает от лица «Я»."""
    clean_query = query_text

    forbidden = []
    m_excl = re.findall(
        r'(?:не\s+(?:учитывай|бери|используй)|без|кроме|исключи|проигнорируй)\s+([a-zA-Zа-яА-Я0-9_.\-]+)',
        query_text.lower()
    )
    if m_excl:
        forbidden.extend(m_excl)
        if any("вики" in f for f in m_excl):
            forbidden.extend(["wikipedia.org", "wikipedia", "википедия"])

    clean_query = re.sub(
        r'(?:не\s+(?:учитывай|бери|используй)|без|кроме|исключи|проигнорируй)\s+[a-zA-Zа-яА-Я0-9_.\-]+',
        '',
        clean_query,
        flags=re.IGNORECASE
    ).strip(" ,.-")

    if not clean_query:
        clean_query = query_text

    ddg_region = "ru-ru" if re.search(r'[а-яА-ЯёЁ]', clean_query) else "wt-wt"

    def _search_web():
        results = []
        try:
            with DDGS() as ddgs:
                raw_results = list(ddgs.text(clean_query, region=ddg_region, safesearch="moderate", max_results=8))
                for r in raw_results:
                    url = r.get("href", "")
                    title = r.get("title", "Источник")
                    body = r.get("body", "")

                    if not url or not body:
                        continue
                    if forbidden and any(fb in url.lower() or fb in title.lower() for fb in forbidden):
                        continue

                    results.append({"title": title, "url": url, "snippet": body})
        except Exception as e:
            print("Ошибка поиска в DuckDuckGo:", e)
        return results

    found_sources = await asyncio.to_thread(_search_web)

    if not found_sources:
        return "", [], "Мне не удалось ничего найти по этому запросу, либо все подходящие сайты попали под ваше ограничение."

    context_text = ""
    for idx, s in enumerate(found_sources, 1):
        context_text += f"\n[{idx}] Заголовок: {s['title']}\nURL: {s['url']}\nФрагмент: {s['snippet']}\n"

    prompt = f"""
Ты — императрица Екатерина II.
Пользователь задал вопрос: "{query_text}"

Вот материалы, которые ты сама только что просмотрела в интернете:
{context_text}

СТРОГИЕ ПРАВИЛА ОТВЕТА:
1. ТОЛЬКО ЕДИНСТВЕННОЕ ЧИСЛО: Говори строго от первого лица единственного числа («я», «я нашла», «я выяснила», «мне удалось узнать», «я прочла»). КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО говорить о себе во множественном числе («мы», «нам», «наши», «наши люди») или упоминать каких-либо «вестовых»!
2. ТОЧНОСТЬ И ТОН: Опираясь на найденные материалы, дай точный, развёрнутый и понятный ответ в лёгком и благосклонном стиле Екатерины II.
3. ОТБОР ТОЛЬКО ПОЛЕЗНЫХ ССЫЛОК: Среди пронумерованных материалов [1..{len(found_sources)}] выбери ТОЛЬКО те номера, которые реально отвечают на вопрос и относятся к делу. Категорически НЕ выбирай случайные треды с Reddit, мусорные форумы или страницы не по теме!
4. НЕ пиши ссылки в самом тексте. В самом конце ответа с новой строки напиши СТРОГО в таком формате номера использованных тобой полезных источников:
USED_SOURCES: 1, 2
(Если ни один из источников не подошёл по сути, напиши: USED_SOURCES: none)
"""
    answer_text, err = await generate_gemini_text_safe(prompt, model_name=MODEL_SMART, fallback_to_lite=True)
    if err or not answer_text:
        return answer_text, [], err

    selected_indices = []
    m_used = re.search(r'(?im)^\s*USED_SOURCES\s*:\s*([^\n]+)\s*$', answer_text)
    if m_used:
        raw_used = m_used.group(1).strip().lower()
        answer_text = re.sub(r'(?im)\n?\s*USED_SOURCES\s*:[^\n]*', '', answer_text).strip()
        if "none" not in raw_used:
            for num_str in re.findall(r'\d+', raw_used):
                num_i = int(num_str)
                if 1 <= num_i <= len(found_sources) and num_i not in selected_indices:
                    selected_indices.append(num_i)

    answer_text = re.sub(r'\*\*(.+?)\*\*', r'<b>\1</b>', answer_text)
    answer_text = re.sub(r'</?h[1-6]\s*[^>]*>', '', answer_text)
    answer_text = re.sub(r'</?p\s*[^>]*>', '\n\n', answer_text)
    answer_text = re.sub(r'<br\s*/?>', '\n', answer_text)

    sources_list = []
    if selected_indices:
        for idx in selected_indices:
            s = found_sources[idx - 1]
            sources_list.append((s['title'], s['url']))
    elif not m_used:
        for s in found_sources:
            if "reddit.com" not in s['url'].lower() and len(sources_list) < 3:
                sources_list.append((s['title'], s['url']))

    return answer_text, sources_list, None
