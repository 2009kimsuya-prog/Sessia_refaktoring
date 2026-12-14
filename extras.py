"""Дополнения Капри: буфер обмена, окна, поиск и порядок в файлах, Wi-Fi / Bluetooth / «Не беспокоить» /
план питания, «посмотри на экран», диктовка и эмоции.

Здесь живёт вся новая логика, а actions.py только подключает её к командам. Модуль безопасно
импортируется на любой системе: всё, что работает только в Windows, вызывается лениво, внутри функций."""
import asyncio
import base64
import ctypes
import difflib
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time

log = logging.getLogger("capri")
NO_WINDOW = 0x08000000


def _norm(s):
    return re.sub(r"\s+", " ", s.lower().replace("ё", "е")).strip()


# ======================= текст для озвучки =======================

FOREIGN = re.compile(r"[　-鿿가-힯＀-￯]+")
EMOJI = re.compile(r"[\U0001F000-\U0001FAFF☀-➿️]")


def clean_for_speech(text, limit=600):
    """Ответ нейросети → текст, который можно озвучить: без markdown, эмодзи и иероглифов."""
    text = FOREIGN.sub("", text or "")
    text = EMOJI.sub("", text)
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = re.sub(r"[*_#`>]+", "", text)
    text = re.sub(r"^\s*[-•]\s+", "", text, flags=re.M)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > limit:
        cut = text[:limit]
        end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
        text = cut[:end + 1] if end > limit * 0.5 else cut.rstrip() + "…"
    return text


def shorten(text, limit=240):
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + "…"


# ======================= 5. буфер обмена =======================

CLIP_SYSTEM = ("Ты помощник, который работает с текстом. Отвечай только по делу, без вступлений, без markdown "
               "и списков: твой ответ будет прочитан вслух или вставлен как есть.")


def clip_language(c, text):
    """На какой язык переводить: сказанный в команде, а иначе — в обратный тексту."""
    if re.search(r"англ|english", c):
        return "en"
    if re.search(r"русск|по-русски", c):
        return "ru"
    cyr = len(re.findall(r"[а-яА-ЯёЁ]", text))
    lat = len(re.findall(r"[a-zA-Z]", text))
    return "en" if cyr >= lat else "ru"


def clip_intent(c):
    """Что хотят сделать с буфером: read / translate / summarize / fix / clear / None."""
    if re.search(r"(очисти|очистить|сотри|стереть|удали|опустоши)\w* .*буфер|буфер .*(очисти|сотри|удали)", c):
        return "clear"
    if re.search(r"перев(еди|ести|од)", c):
        return "translate"
    if re.search(r"перескаж|кратко|суть|резюм|объясни|что (там )?(за|значит)|о чем (этот )?текст", c):
        return "summarize"
    if re.search(r"исправь|поправь|ошибк|отредактируй|вычитай", c):
        return "fix"
    if re.search(r"прочита\w*|прочт\w*|озвуч\w*|зачитай|что (сейчас )?(в буфере|я скопировал\w*|скопировано|лежит)|"
                 r"скажи что (в буфере|я скопировал\w*)", c):
        return "read"
    return None


# ======================= 6. режимы =======================

MODE_SYNONYMS = {"сна": "сон", "сну": "сон", "сне": "сон", "ночной": "сон", "спать": "сон", "рабочий": "работа",
                 "работы": "работа", "работе": "работа", "игровой": "игра", "игры": "игра", "игре": "игра",
                 "кинотеатр": "кино", "фильм": "кино", "фильма": "кино", "учебы": "учеба", "учебный": "учеба",
                 "учёбы": "учеба", "нормальный": "обычный", "обычного": "обычный", "стандартный": "обычный"}


def _mode_key(s):
    s = _norm(s).replace("ё", "е")
    s = MODE_SYNONYMS.get(s, s)
    return s


def find_mode(spoken, names):
    """«работы» → «работа», «сна» → «сон». names — названия режимов из настроек. None, если не нашли."""
    key = _mode_key(spoken)
    keyed = {_mode_key(n): n for n in names}
    if key in keyed:
        return keyed[key]
    for k, n in keyed.items():  # общее начало: «работать» ~ «работа»
        if len(k) >= 4 and len(key) >= 4 and k[:4] == key[:4]:
            return n
    close = difflib.get_close_matches(key, list(keyed), n=1, cutoff=0.72)
    return keyed[close[0]] if close else None


def split_mode_steps(text):
    """«открой стим потом громкость 50, яркость 70» → ['открой стим', 'громкость 50', 'яркость 70']."""
    parts = re.split(r"\s*(?:,|;|\bа потом\b|\bпотом\b|\bзатем\b|\bи еще\b|\bпосле этого\b|\bдальше\b)\s*", text)
    return [p.strip(" .:-") for p in parts if p.strip(" .:-")]


# ======================= 7. окна =======================

def _user32():
    return ctypes.windll.user32


def monitor_count():
    try:
        return int(_user32().GetSystemMetrics(80))  # SM_CMONITORS
    except Exception:
        return 1


def show_window(hwnd, how):
    """how: 3 — развернуть, 9 — вернуть обычный размер."""
    _user32().ShowWindow(hwnd, how)


def set_topmost(hwnd, on):
    # HWND_TOPMOST = -1, HWND_NOTOPMOST = -2; флаги: SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE
    u = _user32()
    u.SetWindowPos.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                               ctypes.c_int, ctypes.c_uint]
    return bool(u.SetWindowPos(hwnd, -1 if on else -2, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010))


def window_command(c):
    """Фраза про окно → (действие, параметр) или None. Действия: snap (left/right), maximize, restore,
    monitor (next/left/right), pin, unpin, overview, switch."""
    has_window = re.search(r"\bокн\w*|\bокон\b", c)
    if re.search(r"(покажи|открой|включи) (все )?(окна|обзор окон|обзор задач)|обзор окон", c):
        return "overview", None
    if re.search(r"^(следующее|другое|предыдущее) окно$|^переключи(сь)? (на )?(другое|следующее) окно$|"
                 r"^(смени|поменяй|переключи) окно$", c):
        return "switch", None
    if re.search(r"\b(отк|от)крепи\w* окно|сними закрепление|убери закрепление|не держи окно поверх", c):
        return "unpin", None
    if re.search(r"закрепи\w* (это |текущее |активное )?окно( поверх (всех|остальных)( окон)?)?$|"
                 r"окно поверх (всех|остальных)|держи окно поверх|поверх всех окон", c):
        return "pin", None
    if re.search(r"монитор|экран", c) and has_window and re.search(
            r"перенеси|перемести|отправь|кинь|передвинь|перекинь|переставь|двигай|подвинь", c):
        side = "left" if re.search(r"\bлев", c) else "right" if re.search(r"\bправ", c) else "next"
        return "monitor", side
    if has_window and re.search(r"на весь экран|во весь экран|разверни|раскрой|максимиз|на максимум", c):
        return "maximize", None
    if re.search(r"^(на весь экран|во весь экран|раскрой|разверни)( это| его| её)?$", c):
        return "maximize", None
    if has_window and re.search(r"\bверни\w*|\bвосстанови\w*|обычн\w+ размер|как было|нормальн\w+ размер", c):
        return "restore", None
    sides = r"\b(левую|левая|левый|левой|левое|правую|правая|правый|правой|правое|влево|вправо|налево|направо|слева|справа)\b"
    if re.search(sides, c) and (has_window or re.search(r"\bприжми\b|\bприжать\b", c)):
        if re.search(r"монитор", c):
            return None
        side = "left" if re.search(r"лев|влево|налево|слева", c) else "right"
        return "snap", side
    return None


# ======================= 8. файлы =======================

SKIP_DIRS = {"appdata", "node_modules", ".git", "__pycache__", "$recycle.bin", "system volume information",
             "windows", "program files", "program files (x86)", "programdata", ".venv", "venv", "site-packages"}
PARTIAL_EXT = {".crdownload", ".part", ".tmp", ".download", ".opdownload", ".partial", ".aria2", ".!ut"}
STOP_WORDS = {"про", "о", "об", "с", "со", "по", "файл", "файлы", "файла", "документ", "документы", "документа",
              "называется", "названием", "название", "под", "на", "мой", "моя", "мое", "мне", "тот", "этот",
              "где", "лежит", "находится", "компьютере", "компе", "пк", "диске", "у", "меня", "там", "который",
              "котором", "точка", "есть", "и", "в"}
EXT_WORDS = {"pdf": "pdf", "пдф": "pdf", "пдэф": "pdf", "ворд": "docx", "word": "docx", "docx": "docx",
             "док": "docx", "докс": "docx", "эксель": "xlsx", "excel": "xlsx", "xlsx": "xlsx",
             "презентация": "pptx", "презентацию": "pptx", "powerpoint": "pptx", "pptx": "pptx",
             "txt": "txt", "тхт": "txt", "zip": "zip", "зип": "zip", "mp3": "mp3", "mp4": "mp4", "png": "png",
             "jpg": "jpg", "jpeg": "jpg", "csv": "csv", "exe": "exe"}

_TR = dict(zip("абвгдезийклмнопрстуфхцы", "abvgdeziyklmnoprstufhcy"))
_TR.update({"ё": "e", "ж": "zh", "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "", "ь": "", "э": "e", "ю": "yu", "я": "ya"})


def translit(s):
    return "".join(_TR.get(ch, ch) for ch in s)


def _stem_token(t):
    """«договора» → «догово»: падежные окончания не мешают искать по имени файла."""
    if len(t) >= 6:
        return t[:len(t) - 2]
    if len(t) == 5:
        return t[:-1]
    return t


def parse_file_query(text):
    """«про договор аренды pdf» → (['догово', 'аренд'], 'pdf')."""
    tokens, ext = [], None
    for w in re.findall(r"[\w\-]+", _norm(text)):
        if w in EXT_WORDS:
            ext = EXT_WORDS[w]
        elif w not in STOP_WORDS:
            tokens.append(w)
    return [_stem_token(t) for t in tokens], ext


def name_matches(name, tokens, ext=None):
    n = _norm(name)
    if ext and not n.endswith("." + ext):
        return False
    if not tokens:
        return False
    return all(t in n or (translit(t) and translit(t) in n) for t in tokens)


def find_files(query, roots, limit=5, max_seconds=6.0, max_entries=400000):
    """Ищет файлы по частям названия в roots (папки пользователя). Свежие — первыми.
    Возвращает [(путь, время изменения)], не больше limit."""
    tokens, ext = parse_file_query(query)
    if not tokens:
        return []
    deadline = time.time() + max_seconds
    found, seen_dirs, count = [], set(), 0
    for root in roots:
        if not root or not os.path.isdir(root):
            continue
        real = os.path.realpath(root)
        if real in seen_dirs:
            continue
        seen_dirs.add(real)
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if not d.startswith(".") and d.lower() not in SKIP_DIRS]
            for fn in filenames:
                count += 1
                if name_matches(fn, tokens, ext):
                    p = os.path.join(dirpath, fn)
                    try:
                        found.append((p, os.path.getmtime(p)))
                    except OSError:
                        pass
            if time.time() > deadline or count > max_entries:
                break
        if time.time() > deadline or count > max_entries:
            break
    found.sort(key=lambda x: x[1], reverse=True)
    out, seen = [], set()
    for p, m in found:
        key = os.path.normcase(os.path.realpath(p))
        if key not in seen:
            seen.add(key)
            out.append((p, m))
    return out[:limit]


def recent_files(folder, n=3):
    """Новейшие готовые файлы папки (без недокачанных и служебных)."""
    items = []
    try:
        for e in os.scandir(folder):
            if not e.is_file() or e.name.startswith((".", "~$")) or e.name.lower() == "desktop.ini":
                continue
            if os.path.splitext(e.name)[1].lower() in PARTIAL_EXT:
                continue
            items.append((e.path, e.stat().st_mtime))
    except OSError:
        return []
    items.sort(key=lambda x: x[1], reverse=True)
    return items[:n]


CATEGORIES = [
    ("Изображения", {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".svg", ".heic", ".tiff", ".ico"}),
    ("Документы", {".pdf", ".doc", ".docx", ".txt", ".rtf", ".odt", ".md", ".epub", ".fb2", ".djvu"}),
    ("Таблицы", {".xls", ".xlsx", ".csv", ".ods"}),
    ("Презентации", {".ppt", ".pptx", ".odp"}),
    ("Архивы", {".zip", ".rar", ".7z", ".tar", ".gz", ".iso"}),
    ("Видео", {".mp4", ".mkv", ".avi", ".mov", ".wmv", ".webm", ".flv"}),
    ("Музыка", {".mp3", ".wav", ".flac", ".ogg", ".m4a", ".aac"}),
    ("Программы", {".exe", ".msi", ".apk"}),
]
CATEGORY_OF = {ext: name for name, exts in CATEGORIES for ext in exts}


def plan_sort(folder, min_age=600, now=None):
    """Что и куда разложить в папке: [(путь файла, название категории)]. Не трогаем папки, свежие файлы
    (их могут ещё качать), недокачанные, скрытые и файлы неизвестных типов."""
    now = now or time.time()
    plan = []
    try:
        entries = list(os.scandir(folder))
    except OSError:
        return plan
    for e in entries:
        try:
            if not e.is_file(follow_symlinks=False) or e.name.startswith((".", "~$")):
                continue
            if e.name.lower() in ("desktop.ini", "thumbs.db"):
                continue
            ext = os.path.splitext(e.name)[1].lower()
            if ext in PARTIAL_EXT or ext not in CATEGORY_OF:
                continue
            if now - e.stat().st_mtime < min_age:
                continue
            plan.append((e.path, CATEGORY_OF[ext]))
        except OSError:
            continue
    return plan


def _unique_path(path):
    if not os.path.exists(path):
        return path
    base, ext = os.path.splitext(path)
    n = 2
    while os.path.exists(f"{base} ({n}){ext}"):
        n += 1
    return f"{base} ({n}){ext}"


def do_sort(folder, plan, undo_path):
    """Раскладывает файлы по папкам-категориям внутри folder. Ничего не перезаписывает, пишет журнал для
    отмены в undo_path. Возвращает {категория: сколько файлов}."""
    moved, created, counts = [], [], {}
    for src, cat in plan:
        dst_dir = os.path.join(folder, cat)
        try:
            if not os.path.isdir(dst_dir):
                os.makedirs(dst_dir)
                created.append(dst_dir)
            dst = _unique_path(os.path.join(dst_dir, os.path.basename(src)))
            shutil.move(src, dst)
        except OSError:
            log.exception("Не удалось переместить %s", src)
            continue
        moved.append({"from": dst, "to": src})
        counts[cat] = counts.get(cat, 0) + 1
    with open(undo_path, "w", encoding="utf-8") as f:
        json.dump({"moved": moved, "created": created}, f, ensure_ascii=False, indent=1)
    return counts


def undo_sort(undo_path):
    """Возвращает файлы на места по журналу. Возвращает число вернувшихся файлов или None, если журнала нет."""
    try:
        with open(undo_path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    back = 0
    for item in data.get("moved", []):
        src, dst = item["from"], _unique_path(item["to"])
        if not os.path.exists(src):
            continue
        try:
            shutil.move(src, dst)
            back += 1
        except OSError:
            log.exception("Не удалось вернуть %s", src)
    for d in data.get("created", []):
        try:
            os.rmdir(d)  # только пустые: чужие файлы не трогаем
        except OSError:
            pass
    try:
        os.remove(undo_path)
    except OSError:
        pass
    return back


# ======================= 9. Wi-Fi, Bluetooth, «Не беспокоить», питание =======================

async def _set_radio(kind, on):
    from winrt.windows.devices.radios import Radio, RadioAccessStatus, RadioKind, RadioState
    access = await Radio.request_access_async()
    if int(access) != 1:  # Allowed
        return "denied"
    want = 1 if kind == "wifi" else 3  # RadioKind: WiFi = 1, Bluetooth = 3
    found = False
    for radio in await Radio.get_radios_async():
        if int(radio.kind) != want:
            continue
        found = True
        res = await radio.set_state_async(RadioState(1 if on else 2))  # On = 1, Off = 2
        if int(res) != 1:
            return "denied"
    return "ok" if found else "no_radio"


def set_radio(kind, on):
    """kind: "wifi" / "bluetooth". Результат: ok / denied / no_radio / unavailable (нет библиотеки winrt)."""
    try:
        return asyncio.run(_set_radio(kind, on))
    except ImportError:
        return "unavailable"
    except Exception:
        log.exception("set_radio")
        return "error"


DND_KEY = r"Software\Microsoft\Windows\CurrentVersion\Notifications\Settings"
DND_VALUE = "NOC_GLOBAL_SETTING_TOASTS_ENABLED"


def set_dnd(on):
    """«Не беспокоить»: в Windows 11 это значение реестра переключает именно эту кнопку (банеры уведомлений),
    в Windows 10 — глобальный выключатель всплывающих уведомлений. Админ не нужен."""
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, DND_KEY) as key:
        winreg.SetValueEx(key, DND_VALUE, 0, winreg.REG_DWORD, 0 if on else 1)
    return True


def get_dnd():
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, DND_KEY) as key:
            return winreg.QueryValueEx(key, DND_VALUE)[0] == 0
    except OSError:
        return False


POWER_SCHEMES = {"balanced": ("SCHEME_BALANCED", "сбалансированный"),
                 "performance": ("SCHEME_MIN", "высокая производительность"),
                 "saver": ("SCHEME_MAX", "экономия энергии")}


def _decode(raw):
    for enc in ("utf-8", "cp866", "cp1251"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def power_kind(c):
    if re.search(r"производительн|максимальн\w+ (мощност|скорост)|на полную мощность|турбо", c):
        return "performance"
    if re.search(r"эконом|энергосбереж|батаре|заряд", c):
        return "saver"
    if re.search(r"сбалансирован|обычн|нормальн|по умолчанию|стандартн", c):
        return "balanced"
    return None


def set_power(kind):
    alias, _ = POWER_SCHEMES[kind]
    r = subprocess.run(["powercfg", "/setactive", alias], capture_output=True, creationflags=NO_WINDOW)
    return r.returncode == 0


def get_power():
    """Название текущего плана питания или None."""
    r = subprocess.run(["powercfg", "/getactivescheme"], capture_output=True, creationflags=NO_WINDOW)
    m = re.search(r"\(([^)]+)\)", _decode(r.stdout))
    return m.group(1) if m else None


# ======================= 12. «посмотри на экран» =======================

def grab_screen(hwnd=None, max_side=1280):
    """Скриншот окна hwnd (или всего экрана) → (jpeg_base64, png_bytes). Большие снимки уменьшаем."""
    from PIL import Image, ImageGrab
    img = None
    if hwnd:
        try:
            from ctypes import wintypes
            r = wintypes.RECT()
            ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(r))
            if r.right - r.left > 80 and r.bottom - r.top > 80:
                img = ImageGrab.grab(bbox=(max(r.left, -10000), max(r.top, -10000), r.right, r.bottom),
                                     all_screens=True)
        except Exception:
            log.exception("Скриншот окна не вышел, беру весь экран")
    if img is None:
        img = ImageGrab.grab()
    img = img.convert("RGB")
    if max(img.size) > max_side:
        k = max_side / max(img.size)
        img = img.resize((max(1, int(img.width * k)), max(1, int(img.height * k))), Image.LANCZOS)
    jpg, png = io.BytesIO(), io.BytesIO()
    img.save(jpg, "JPEG", quality=85)
    img.save(png, "PNG")
    return base64.b64encode(jpg.getvalue()).decode("ascii"), png.getvalue()


SCREEN_SYSTEM = ("Ты помощница-ассистент, которая смотрит на скриншот экрана пользователя. Ответ озвучивается "
                 "синтезатором речи: отвечай по-русски, 2–4 коротких предложения, без markdown, списков и эмодзи. "
                 "Не выдумывай то, чего не видно на картинке. Если на экране есть личные данные "
                 "(пароли, номера карт), не зачитывай их.")


def screen_kind(c):
    if re.search(r"ошибк|не работает|сломал|почему не", c):
        return "error"
    if re.search(r"перев", c):
        return "translate"
    if re.search(r"прочита|прочт|озвуч|что (тут |здесь |там )?написано|зачитай", c):
        return "read"
    if re.search(r"перескаж|резюм|суть|кратко", c):
        return "summarize"
    return "describe"


def screen_prompt(kind):
    return {
        "describe": "Опиши, что сейчас на экране и чем занят пользователь.",
        "read": "Прочитай главный текст на экране так, как его удобно слушать. Если текста много, дай суть.",
        "error": "На экране ошибка или проблема. Объясни простыми словами, что случилось и что сделать.",
        "translate": "Переведи основной текст на экране на русский. Если он уже русский, переведи на английский.",
        "summarize": "Кратко перескажи, о чём страница или документ на экране.",
    }[kind]


VISION_RE = re.compile(r"qwen\d?(\.\d)?-?vl|qwen2\.5vl|qwen3-vl|llava|gemma3|minicpm-v|llama3\.2-vision|moondream|"
                       r"bakllava|granite3\.2-vision|mistral-small3|pixtral", re.I)


def pick_vision_model(installed, wanted=""):
    """Модель Ollama, которая умеет смотреть на картинки: из настройки vision_model, а иначе первая подходящая."""
    names = installed or []
    if wanted:
        for n in names:
            if n == wanted or n.startswith(wanted + ":"):
                return n
    cands = [n for n in names if VISION_RE.search(n) and not re.match(r"gemma3:(1b|270m)", n)]
    for key in ("qwen2.5vl", "qwen3-vl", "gemma3", "llama3.2-vision", "minicpm-v", "llava"):
        for n in cands:
            if key in n:
                return n
    return cands[0] if cands else None


def ask_vision_local(model, jpg_b64, prompt, timeout=180):
    import local_ai
    resp = local_ai._post("/api/chat", {
        "model": model, "stream": False, "think": False, "keep_alive": "10m",
        "messages": [{"role": "system", "content": SCREEN_SYSTEM},
                     {"role": "user", "content": prompt, "images": [jpg_b64]}],
        "options": {"num_predict": 400, "temperature": 0.3},
    }, timeout)
    return clean_for_speech(local_ai.strip_reasoning(resp.get("message", {}).get("content", "")))


def ask_vision_cloud(ai, jpg_b64, prompt):
    resp = ai.client.messages.create(
        model=ai.model, max_tokens=600, system=SCREEN_SYSTEM,
        messages=[{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": jpg_b64}},
            {"type": "text", "text": prompt}]}])
    return clean_for_speech(" ".join(b.text for b in resp.content if b.type == "text"))


async def _ocr(png_bytes):
    from winrt.windows.graphics.imaging import BitmapDecoder
    from winrt.windows.media.ocr import OcrEngine
    from winrt.windows.storage.streams import DataWriter, InMemoryRandomAccessStream
    stream = InMemoryRandomAccessStream()
    writer = DataWriter(stream)
    writer.write_bytes(png_bytes)
    await writer.store_async()
    await writer.flush_async()
    writer.detach_stream()
    stream.seek(0)
    decoder = await BitmapDecoder.create_async(stream)
    bitmap = await decoder.get_software_bitmap_async()
    engine = OcrEngine.try_create_from_user_profile_languages()
    if engine is None:
        return ""
    result = await engine.recognize_async(bitmap)
    return result.text or ""


def windows_ocr(png_bytes):
    """Текст с картинки средствами Windows (без нейросети). Пустая строка — текста нет, None — OCR недоступен."""
    try:
        return asyncio.run(_ocr(png_bytes)).strip()
    except ImportError:
        return None
    except Exception:
        log.exception("windows_ocr")
        return None


# ======================= 13. диктовка =======================

PUNCT = [("точка с запятой", ";"), ("вопросительный знак", "?"), ("восклицательный знак", "!"),
         ("открыть скобку", "("), ("открой скобку", "("), ("закрыть скобку", ")"), ("закрой скобку", ")"),
         ("многоточие", "…"), ("двоеточие", ":"), ("запятая", ","), ("запятую", ","), ("точка", "."),
         ("тире", "—"), ("дефис", "-")]
NEWLINES = [("новый абзац", 2), ("с новой строки", 1), ("новая строка", 1), ("новую строку", 1), ("абзац", 2)]
DELETE_WORD = ["удали последнее слово", "сотри последнее слово", "удали слово", "сотри слово"]
CLOSERS = {".", ",", "?", "!", ":", ";", "…", ")"}


def is_dictation_stop(text):
    t = _norm(text)
    words = t.split()
    return (len(words) <= 5 and bool(re.search(r"диктов", t))
            and bool(re.search(r"\b(стоп|хватит|законч\w*|заверш\w*|выключ\w*|останов\w*|конец|отключ\w*|выход|"
                               r"хорош|достаточно)\b", t)))


def dictation_segments(raw, state):
    """Распознанная фраза → список действий [("text", "..."), ("newline", n), ("delword",)].
    state — словарь {"cap": следующее слово с большой буквы, "line": в строке уже есть текст}; меняется на месте."""
    words = _norm(raw).split()
    segs, i = [], 0

    def add_text(s, attach):
        if segs and segs[-1][0] == "text":
            prev = segs[-1][1]
            segs[-1] = ("text", prev + ("" if attach else " ") + s)
        else:
            segs.append(("text", (("" if attach or not state["line"] else " ") + s)))
        state["line"] = True

    while i < len(words):
        matched = False
        for phrase in DELETE_WORD:
            n = len(phrase.split())
            if words[i:i + n] == phrase.split():
                segs.append(("delword",))
                i += n
                matched = True
                break
        if matched:
            continue
        for phrase, count in NEWLINES:
            n = len(phrase.split())
            if words[i:i + n] == phrase.split():
                segs.append(("newline", count))
                state["cap"], state["line"] = True, False
                i += n
                matched = True
                break
        if matched:
            continue
        for phrase, mark in PUNCT:
            n = len(phrase.split())
            if words[i:i + n] == phrase.split():
                attach = mark in CLOSERS
                if mark == "(":
                    add_text(mark, False)
                    state["glue"] = True
                else:
                    add_text(mark, attach)
                if mark in (".", "?", "!", "…"):
                    state["cap"] = True
                i += n
                matched = True
                break
        if matched:
            continue
        w = words[i]
        if state["cap"]:
            w, state["cap"] = w[:1].upper() + w[1:], False
        if state.pop("glue", False):
            add_text(w, True)
        else:
            add_text(w, False)
        i += 1
    return segs


# ======================= 15. эмоции =======================

EMOTION_RULES = [
    ("angry", r"\bпф+\b|бесит|достал|раздража|дерзост|злюсь|злая|как ты смеешь|отвали|заткнись|не лезь|"
              r"идиот|дура\b|тупая|тупой|ненавижу|убирайся"),
    ("sad", r"к сожалению|жаль\b|грустно|печаль|не получилось|не смогла|не нашла|не могу|сбой|ошибк|сломал|"
            r"не работает|не слышу|обидно|скучаю|одиноко|плохо"),
    ("surprised", r"\bого\b|\bвау\b|неужели|серьезно\?|серьёзно\?|не может быть|ничего себе|вот это да|"
                  r"\bуау\b|\?!|!\?"),
    ("happy", r"\bура\b|отлично|класс\b|круто|супер|здорово|рада|рад\b|весело|ха-?ха|хех|смешно|"
              r"спасибо|молодец|умница|люблю|прекрасно|замечательно|готово!|получилось"),
]
USER_EMOTION_RULES = [
    ("happy", r"спасибо|молодец|умница|умничка|круто|класс\b|супер|ты лучшая|обожаю|люблю тебя|красотка"),
    ("angry", r"\bдура\b|тупая|заткнись|бесишь|ненавижу|идиотка|убирайся|отвали|ты бесполезная"),
    ("sad", r"мне грустно|мне плохо|мне одиноко|я устал|я устала"),
]
EMOTION_COMMANDS = [
    ("happy", r"^(улыбнись|порадуйся|обрадуйся|засмейся|похихикай|рассмейся|развеселись)\b"),
    ("angry", r"^(разозлись|злись|рассердись|покажи злость|сделай злое лицо)\b"),
    ("sad", r"^(погрусти|грусти|расстройся|поплачь|сделай грустное лицо)\b"),
    ("surprised", r"^(удивись|покажи удивление|сделай удивлённое лицо|сделай удивленное лицо)\b"),
]


def emotion_command(c):
    for name, pattern in EMOTION_COMMANDS:
        if re.search(pattern, c):
            return name
    return None


def detect_emotion(user_text, reply_text, action=None):
    """Какую эмоцию показать, пока Капри отвечает. Сначала смотрим на слова пользователя (похвала, грубость),
    потом на её ответ. "neutral" — ничего особенного."""
    u, r = _norm(user_text or ""), _norm(reply_text or "")
    for name, pattern in USER_EMOTION_RULES:
        if re.search(pattern, u):
            return name
    if action in ("fail",):
        return "sad"
    if action == "wave":
        return "happy"
    for name, pattern in EMOTION_RULES:
        if re.search(pattern, r):
            return name
    if r.count("!") >= 2:
        return "happy"
    return "neutral"


# ======================= автозапуск вместе с Windows =======================

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "Capri"


def _pythonw():
    """Python без чёрного окна консоли: тот же интерпретатор, что запустил Капри, но pythonw.exe."""
    exe = sys.executable
    if exe.lower().endswith("python.exe"):
        cand = exe[:-len("python.exe")] + "pythonw.exe"
        if os.path.exists(cand):
            return cand
    return exe


def autostart_command(base):
    return f'"{_pythonw()}" "{os.path.join(base, "main.py")}" --autostart'


def autostart_enabled(base):
    """Капри стоит в автозагрузке и путь верный (если папку переместили, запись устарела — вернёт False)."""
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            return winreg.QueryValueEx(key, RUN_NAME)[0] == autostart_command(base)
    except OSError:
        return False


def set_autostart(on, base):
    """Включить или убрать запуск Капри при входе в Windows (запись текущего пользователя, админ не нужен)."""
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
        if on:
            winreg.SetValueEx(key, RUN_NAME, 0, winreg.REG_SZ, autostart_command(base))
        else:
            try:
                winreg.DeleteValue(key, RUN_NAME)
            except FileNotFoundError:
                pass
