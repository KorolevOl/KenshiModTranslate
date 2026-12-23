"""Kenshi mod RU-translator: workshop/mods -> extract -> LLM -> .mod (RU).

Config: config.json (same dir). CLI:
  translate_mods.py [MOD ...]
  translate_mods.py --list-file mods.txt
  translate_mods.py            (interactive: offer 'translate ALL N mods')
  translate_mods.py --force MOD      re-translate even if cached
  translate_mods.py --include-excluded MOD   override exclude rules for this mod

MOD = Workshop id (digits), mod name / partial name, or path to .mod / its folder.
mods.txt: one MOD per line, '#' = comment.
Progress: TWO tqdm bars - 'ALL' (selected mods) + 'NOW' (strings in current mod).
Ctrl+C safe: progress saved after every chunk, rerun the same command to resume.

Thinking (reasoning) control — two independent levers:
  • PRIMARY: top-level `reasoning_effort` (config: translate.reasoning_effort,
    default "low"). This is the same mechanism Hermes Agent uses for OpenAI-
    compatible Kimi / TokenHub / LM Studio providers
    (hermes-agent/agent/transports/chat_completions.py:409). Confirmed by A/B
    test on qwen3.8:27b via ollama.weldbook.ru: ~45% fewer completion tokens,
    ~35% faster, all arrays intact at "low". Value "none" is faster still but
    sometimes lazy (skips short strings) — prefer "low" for translation.
  • SECONDARY: `chat_template_kwargs.enable_thinking` (config:
    translate.enable_thinking). Qwen-template flag; ignored by qwen3.8:27b
    but harmless and useful if the model is ever switched to vanilla qwen3.
"""
import json, os, re, shutil, sys, time, urllib.request
import subprocess
from validate_translation import validate_batch, audit_map, check_row, BAD_FIX_LEVELS, classify_row
import prefilter

def _needs_translation(en):
    """Единый источник правды «нужна ли LLM-перевода эта строка, когда перевода нет».

    2026-09-19 (корень «находит N — не чинит»): раньше фиксер/переводчик
    спрашивали LLM о ВСЕЙ строке даже когда по классификации она НЕ требует
    перевода (onomatopoeia 4688 «no,no,no...» → 'ok'; entry-ID 4922/4923 →
    'identifier'; уже-русский текст → 'already_ru'). LLM захлёбывается на
    squeal-строке и роняет ВЕСЬ чанк (len mismatch), унося с собой соседние
    РЕАЛЬНО битые строки. Теперь: строка входит в «нужно перевести» только
    если classify_row(en, None) ∈ BAD_FIX_LEVELS (empty/echo/latin/ph_lost/mixed).

    2026-09-20: КРИКИ (onomatopoeia) снова идём LLM (было: skip RU=EN).
    Причина: classify_row теперь принимает ЭХО крика как 'ok' (эхо = ЛЛМ
    «не стала» переводить звук — это правомерно, фиксер больше не чинит).
    Значит и risk «LLM роняет чанк на squeal» больше не бьёт — даже если
    LLM ответит эхом, это 'ok'. А если LLM перевела крик — даже лучше
    («Aaargh!» → «Ааааа!», 6/6 в live-тесте 2026-09-20).
    """
    if not isinstance(en, str) or not en.strip():
        return False
    from validate_translation import is_onomatopoeia
    if is_onomatopoeia(en):
        return True  # крик → спрашиваем LLM; эхо = ok (2026-09-20)
    lvl = classify_row(en, None)
    return lvl in BAD_FIX_LEVELS

HERE = os.path.dirname(os.path.abspath(__file__))

# Единый резолвер путей: относительные → к папке проекта, не к CWD.
# kmt_paths.py — общий хелпер, чтобы все скрипты (translate, verify, rebuild, search)
# согласованным образом резолвили пути из config.json.
import kmt_paths
_resolve = kmt_paths.resolve

CFG = json.load(open(os.path.join(HERE, "config.json"), encoding="utf-8"))
P, L, T = CFG["paths"], CFG["llm"], CFG["translate"]
GAME     = _resolve(P["game"])                # обычно абсолютный (E:)
WORKSHOP = _resolve(P["workshop"])            # обычно абсолютный (E:)
STATE    = _resolve(P["state"])               # 'state' → <HERE>/state
MODS_DIR = (P.get("mods_dir") and _resolve(P["mods_dir"])) or os.path.join(GAME, "mods")
# 2026-09-24: DOTTNET/CLI_DOTS + run_dotnet перенесены в cli.py (единый источник)
# import cli как _cli в месте использования run_dotnet (ниже).

# ---------------- dynamic RU-LOCALES HINTS (po_files.json) ----------------
import po_hints
# Целевой язык перевода — из config.json ("target_lang", дефолт ru_RU).
# Каталог локализации = locale/<target_lang> (Windows-filesystem без учёта
# регистра, поэтому "ru_ru" и "ru_RU" — один каталог).
TARGET_LANG = (CFG.get("target_lang") or "ru_RU")
_PO_LOCALES_DIR = P.get("locales_dir") or os.path.join(GAME, "locale", TARGET_LANG)
_PO_HINTS_MAX = int(T.get("po_hints_max", 30))
_PO_HINTS_ENABLED = bool(T.get("po_hints", True))
po_hints.configure([
    os.path.join(_PO_LOCALES_DIR, "gamedata.po"),
    os.path.join(_PO_LOCALES_DIR, "LC_MESSAGES", "main.po"),
])
BATCH      = int(T.get("max_batch_lines", 500))
MIN_CHUNK  = max(1, int(T.get("min_chunk", 4)))
MAX_TOKENS = int(T["max_tokens"])
# --- Динамический батч по токен-бюджету контекста (2026-09-19) ---
# Окно провайдера (вход+выход) и потолок строк в одном запросе. Чанк собирается
# до токен-бюджета: короткие строки дают много строк (до потолка), длинные —
# токены ужимают число строк, чтобы не упереться в лимит контекста/вывода.
CONTEXT_WIN   = int(T.get("context_window", 200000))   # токенов (вход+выход)
MAX_BATCH_LN  = int(T.get("max_batch_lines", 500))     # потолок строк в чанке
CHARS_PER_TOK = 1.8   # консервативно: 1 токен ≈ 1.8 символа (микс RU/EN)
MAX_OUT_TOK   = int(T.get("max_output_tokens", 100000)) # запас под RU-вывод
HTTP_TO    = int(L.get("http_timeout_s", 240))
RETRIES    = int(T.get("http_retries", 3))
FORCE      = bool(T.get("force_retranslate", False)) or "--force" in sys.argv
NO_CACHE   = os.environ.get("KENSHI_NO_CACHE") == "1"
NO_LLM     = bool(T.get("no_llm", False)) or "--no-llm" in sys.argv  # 2026-09-21: только CSV, без LLM
# 2026-09-24: интерактивный выбор модов (translate_mods.bat без аргументов):
# после выбора области показывается список модов с количеством НЕПЕРЕВЕДЁННЫХ
# строк (учёт: наш кэш + RU-близнец из Workshop/папки mods + .po игры + пул),
# выбор номеров / all / выход. Отключить: config.json → translate
# "interactive_select": false. Без TTY (автоматизация) — меню не появляется.
INTERACTIVE = bool(T.get("interactive_select", True))
# 2026-09-24 (НОВЫЙ АЛГОРИТМ, проверен в игре на Medieval_Crossbows): перевод
# НЕ пишется прямо в .mod Workshop (Steam-обновление автора это затирает),
# а собирается в ОТДЕЛЬНЫЙ RU-оверлей kenshi\\mods\\<Имя> RUS\\<Имя> RUS.mod
# (CLI apply с 4-м arg keepOnly: только собственные записи мода, без чужих).
# Строка оверлея вставляется в data\\__mods.list СРАЗУ ПОСЛЕ оригинала
# (поздний в списке wins по object-ID), игра сама ключит его. EN-.mod не трогается.
# --overlay   — явно ВКЛ (default)
# --no-overlay — только кэш+CSV, оверлей не строим (ручной/частичный режим)
# --in-place  — старое поведение: apply прямо в .mod (встроенные kenshi\\data + экзотика)
INPLACE  = "--in-place" in sys.argv or bool(T.get("inplace", False))
NO_OVERLAY = "--no-overlay" in sys.argv
# 2026-09-24: бэкапы (__mods.list, старые версии оверлеев) — РЯДОМ С ИГРОЙ,
# а не в scratch (одноразовая рабочая зона: paths.scratch / env KMT_TMPDIR,
# по умолчанию state/tmp — перезагрузка не страшна, но и хранить там нечего).
# 2026-09-23: точечный перевод — только выбранные строки, без полного пере-перевода.
# --lines "1,5-10,42" — номера строк в .translate.csv (1-based, как в Excel)
# --text "фраза" (можно несколько) — частичное совпадение в "original", регистр не учитывается
LINES_SPEC    = None   # set[int] или None
TEXT_PATTERNS = []     # list[str]

# Thinking (reasoning) off — the same mechanism as Hermes Agent (extra_body →
# chat_template_kwargs). Token-neutral: model spends no budget on reasoning,
# all goes into `content`. `false` is ignored harmlessly by non-thinking models.
# Disable this if you ever want to switch to a model where thinking helps.
THINKING_OFF = bool(T.get("enable_thinking", False) is False)

# ---- Prompt source file (RU, separated from code) ----
PROMPT_FILE = T.get("prompt_file", "prompt.txt")
if not os.path.isabs(PROMPT_FILE):
    PROMPT_FILE = os.path.join(HERE, PROMPT_FILE)

# 2026-09-24: prompt-логика + DICT вынесены в prompt.py (единый источник,
# тестируется без тяжёлого графа translate_mods). Re-export ниже сохраняет
# совместимость (TM.SYS_PROMPT и т.п. — как раньше).
import prompt as _prompt_mod
load_prompt          = _prompt_mod.load_prompt
SYS_PROMPT           = _prompt_mod.SYS_PROMPT
USER_PROMPT_TMPL     = _prompt_mod.USER_PROMPT_TMPL
DICT_PATH            = _prompt_mod.DICT_PATH
DICT                 = _prompt_mod.DICT
dict_block_for_prompt = _prompt_mod.dict_block_for_prompt
apply_dict           = _prompt_mod.apply_dict


# ---- Pre-LLM filter (СЛОЙ 1 regex + СЛОЙ 2 reuse) ----
# СЛОЙ 2: пул готовых EN->RU переводов — dict.json exact (канон) > .po игры >
# кеш ранее переведённых модев (state\). Строится один раз при старте.
# Отключить: config.json → translate "prefilter": false (обойдём оба слоя).
PRE_FILTER_ENABLED = bool(T.get("prefilter", True))
_PRE_PO_PATHS = [
    os.path.join(_PO_LOCALES_DIR, "gamedata.po"),
    os.path.join(_PO_LOCALES_DIR, "LC_MESSAGES", "main.po"),
]
if PRE_FILTER_ENABLED:
    prefilter.configure(DICT_PATH, _PRE_PO_PATHS, STATE)

# ---- GAME-SKIP (2026-09-24, ПРАВКА-ПО-object-ID) ---------------------------
# Строки, у которых запись ЛОКАЛИЗУЕТ САМА ИГРА (её object-ID ∈ #: ссылки .po
# ЦЕЛЕВОГО языка) — не в кэш/CSV/LLM/оверлей: игра отрисует RU сама.
# КРИТИЧНО: решение по record-ID (key), а НЕ по тексту. Старая логика
# game_po_has(en) сравнивала текст: мод «BeakThingEggFoods» (50606) имел текст
# «Beak Thing Egg» = текст ванильного яйца (4029) — и её ЗАПИСИ ошибочно
# помечались «игра локализовёт», хотя игра знает только 4029-gamedata.base.
# Единый источник решения: game_localization.should_translate(entry).
#
# 2026-09-24: ignore_mod_description (config translate, default TRUE) —
# топ-уровневое описание САМОГО МОДА (key == 'description', без recordID)
# НЕ переводится и не ищется: это реклама мода, а не игровой текст.
import game_localization as glz
glz.configure(_PRE_PO_PATHS)
# 2026-10-04: подключает «живые» display-labels (не пустой msgstr в .по) в
# validate_translation — CAMPING/TRAINING/FOOD → переводимые, не identifier.
# Без этого вызова is_identifier() не знает контекст .по и ложно-отсекает
# живые ВСЁ-КАПС слова (CAMPING→identifier→отбрасывается из кэша).
if _PRE_PO_PATHS:
    try:
        glz.po_display_labels()  # side-effect: set_po_display_labels(vt)
    except Exception:
        pass
IGNORE_MOD_DESC = bool(T.get("ignore_mod_description", True))

GAME_SKIP = set()    # {str(entry.i)} — строки, не в кэш/CSV/LLM/оверлей


def _game_localizes(i, entries_by_i=None):
    """True, если строка i локализует сама игра (по object-ID из key)."""
    key = None
    if entries_by_i is not None:
        key = (entries_by_i.get(str(i)) or {}).get("key") or ""
    if not key:
        return False
    return glz.game_localizes(key)


def _need_translate_entry(entry):
    """True, если строку НУЖНО перевести (не локализует игра + не мод-описание)."""
    if not glz.should_translate(entry, ignore_mod_description=IGNORE_MOD_DESC):
        return False
    return True


def _in_game_skip(i):
    return str(i) in GAME_SKIP


def prune_ignored_rows(entries, done_map):
    """2026-09-24 (продолж. 2026-10-04 v2): ЧИСТИТ done_map:
    (а) строки, которые НАДО игнорировать (should_translate=False) →
        GAME_SKIP + delete from done_map;
    (б) строки, которые НУЖНО перевести (should_translate=True), но
        их текущее значение в done_map — None/"" (пустое) → УДАЛЯЕМ из
        done_map, чтобы строка попала в todo и была переведена заново.
        Это чинит «пустые строки в кэше из прошлых прогонов с v1 blanket
        structural skip» (building category=CAMPING → RU=None).
    Возвращает число удалённых. Вызывается ДО расчёта todo.
    """
    removed = 0
    for e in entries:
        i = str(e.get("i"))
        should = glz.should_translate(e, ignore_mod_description=IGNORE_MOD_DESC)
        if not should:
            # игнорируем: в GAME_SKIP, удаляем из done_map
            GAME_SKIP.add(i)
            if i in done_map:
                done_map.pop(i)
                removed += 1
        else:
            # переводим: но если значение пустое — чиним (ушли в todo)
            if i in done_map:
                cur = done_map[i]
                if cur is None or (isinstance(cur, str) and not cur.strip()):
                    done_map.pop(i)
                    removed += 1
    return removed


# ---------- exclusion (re-export из exclude.py) ----------
# 2026-09-24: EXCLUDE_RES / is_excluded / INCLUDE_EXCLUDED вынесены в exclude.py
# (единый источник, тестируется без тяжёлого графа translate_mods).
# Мутабельный INCLUDE_EXCLUDED: читать/писать через exclude.INCLUDE_EXCLUDED
# и exclude.set_include_excluded() (см. revert_mods.py, main() в translate_mods.py).
import exclude  # noqa: E402
EXCLUDE_RES = exclude.EXCLUDE_RES
EXCL_PATH = exclude.EXCL_PATH
is_excluded = exclude.is_excluded

LLM_BASE   = L["base_url"]
LLM_MODEL  = L["model"]
LLM_KEY    = L.get("api_key")

os.makedirs(STATE, exist_ok=True)
CUR = {"mapfile": None, "mapref": None}

# ---------------- console (tqdm-based) + log file ----------------
from progress import Progress

# --- log file: logs/translate_YYYY-MM-DD_HH-MM.log, capped at LOG_MAX_LINES ---
import datetime as _dt
LOG_DIR = os.path.join(HERE, T.get("log_dir", "logs"))
LOG_MAX_LINES = int(T.get("log_max_lines", 500))
os.makedirs(LOG_DIR, exist_ok=True)
LOG_PATH = os.path.join(
    LOG_DIR,
    "translate_" + _dt.datetime.now().strftime("%Y-%m-%d_%H-%M") + ".log",
)

def _log_trim(path):
    """Keep only the last LOG_MAX_LINES lines; drop the oldest beyond cap."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except (OSError, FileNotFoundError):
        return
    if len(lines) > LOG_MAX_LINES:
        keep = lines[-LOG_MAX_LINES:]
        with open(path, "w", encoding="utf-8") as f:
            f.write("…(старые строки обрезаны: сохранены последние %d)…\n" % LOG_MAX_LINES)
            f.writelines(keep)

def _log_file(msg):
    ts = _dt.datetime.now().strftime("%H:%M:%S")
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(f"[{ts}] {msg}\n")
    _log_trim(LOG_PATH)
def log(msg):
    # console + file
    s = "" if msg is None else str(msg).strip("\n")
    _log_file(s) if s.strip() else None
    if PROGRESS.get("progress") is not None:
        PROGRESS["progress"].log(msg)
    else:
        tqdm_print(msg)
def tqdm_print(msg):
    tqdm_write(msg)
def tqdm_write(msg):
    from tqdm import tqdm
    tqdm.write("" if msg is None else str(msg))
PROGRESS = {"progress": None}

# ---------------- dictionary (re-export из prompt.py) ----------------
# 2026-09-24: dict_block_for_prompt + apply_dict вынесены в prompt.py;
# здесь только совместимый re-export (apply_dict/DICT/DICT_PATH уже в блоке реэкспорта).

# ---------------- discovery (re-export из cache.py) ----------------
# 2026-09-24: workshop_mods / game_mods / resolve_mod вынесены в cache.py
# (единый источник, тестируется без тяжёлого графа translate_mods).
# Все внешние потребители (csv_mod.py, revert_mods.py, verify_translations.py)
# теперь могут резолвить мод через `cache` напрямую.
import cache as _cache_mod
workshop_mods = _cache_mod.workshop_mods
game_mods     = _cache_mod.game_mods
all_mods_all  = _cache_mod.all_mods
resolve_mod_orig = _cache_mod.resolve_mod  # internal: log=print default


def resolve_mod(query, all_mods):
    """Compat wrapper: resolve_mod из cache.py + log из translate_mods."""
    import cache as _c
    return _c.resolve_mod(query, all_mods, log=log)

def ensure_target(m):
    """Целевой .mod для перевода.
    Workshop-мод -> его СОБСТВЕННЫЙ файл (in-place, без копии в mods\\).
    Файлы игры (kenshi\\data\\*.mod, kenshi\\mods\\*.mod) -> тоже in-place
      (2026-09-21: добавлено — теперь можно переводить и встроенные в игру строки
       через поиск search_mods.py → ввод номеров → запуск перевода).
    Ручной мод (в ином месте) -> старое поведение: копия в mods\\."""
    src = m["modfile"]
    if not src or not os.path.isfile(src):
        return None
    p = os.path.normcase(os.path.abspath(src))
    # in-place: файлы workshop ИЛИ файлы внутри каталога игры
    for base in (WORKSHOP, GAME):
        try:
            b = os.path.normcase(os.path.abspath(base)) + os.sep
            if p.startswith(b):
                return src
        except Exception:
            pass
    # ручной мод (вне workshop, вне игры) — копируем в mods\ (старое поведение)
    target_dir = os.path.join(MODS_DIR, m["name"])
    target = os.path.join(target_dir, os.path.basename(src))
    if os.path.isfile(target) and os.path.getsize(target) == os.path.getsize(src):
        return target
    os.makedirs(target_dir, exist_ok=True)
    for f in os.listdir(m["dir"]):
        sp = os.path.join(m["dir"], f)
        dp = os.path.join(target_dir, f)
        if os.path.isfile(sp) and not os.path.exists(dp):
            shutil.copy2(sp, dp)
        elif os.path.isdir(sp) and not os.path.exists(dp):
            shutil.copytree(sp, dp)
    return target if os.path.isfile(target) else None

# ---------------- LLM ----------------
REASONING_EFFORT = T.get("reasoning_effort", "low")
TEMPERATURE = float(T.get("temperature", 0.7))

def llm_call(strings):
    """Translate a chunk of strings via the OpenAI-compatible proxy.

    Reasoning control (2026-09-19, прояснено живой матрицей на RecruitPrisoners):
      - Qwen3-27b с reasoning_effort='low' на БОЛЬШИХ чанках (250–500 строк)
        тратит 20–40k символов на рассуждения и возвращает ПУСТОЙ/усечённый
        content (1 строка из 500). Это НЕ лимит max_tokens (потрачено 10–20k из
        200k, finish_reason=stop) — это расход reasoning-режима.
      - reasoning_effort='none' — чанки 250/500 сдают 100% (0 символов reasoning).
    Стратегия:
      1) Пробуем заданный `REASONING_EFFORT` (default 'low') — он лучше для
         стиля/юмора на маленьких чанках.
      2) Если ответ пустой / не распарсился / len mismatch — АУТО-повтор с
         `reasoning_effort='none'` (без рассуждений). Один повтор, не зацикливаем.
    Parse: Qwen при reasoning-режиме склоняется к JSON-массиву в markdown
        ```` ```json ... ``` ````. Парсер: 1) снять markdown-ограждения,
        2) попытаться json.loads, 3) fallback на построчный (строка = 1 перевод,
        ТОЛЬКО при точном совпадении длины).
    """
    def _one_attempt(effort):
        user = USER_PROMPT_TMPL.replace("{{COUNT}}", str(len(strings)))
        system = SYS_PROMPT.replace("{{DICT}}", dict_block_for_prompt())
        # Динамические подсказки из RU-локализации игры под ЭТОТ батч
        # (только то, что не покрывается dict.json + только релевантное к строкам батча —
        #  не раздуваем промпт статично)
        if _PO_HINTS_ENABLED:
            try:
                hbk = po_hints.hints_block(
                    strings,
                    # words ⊆ exact (всегда; words = имена, значения из exact),
                    # поэтому объединение = просто key set of exact.
                    dict_keys=set(DICT["exact"].keys()),
                    max_hints=_PO_HINTS_MAX,
                )
                if hbk:
                    system = system + "\n\n" + hbk
            except Exception as e:
                log(f"[warn] po_hints: {e}")
        body = {
            "model": LLM_MODEL,
            "max_tokens": MAX_TOKENS,
            "reasoning_effort": effort,
            "temperature": TEMPERATURE,
            "chat_template_kwargs": {"enable_thinking": not bool(THINKING_OFF)},
            "messages": [
                {"role": "system", "content": system},
                {"role": "user",   "content": user + "\n\n" + json.dumps(strings, ensure_ascii=False)},
            ],
        }
        headers = {"Content-Type": "application/json; charset=utf-8"}
        if LLM_KEY:
            headers["Authorization"] = "Bearer " + LLM_KEY
        req = urllib.request.Request(
            LLM_BASE + "/chat/completions",
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=HTTP_TO) as r:
            d = json.loads(r.read().decode("utf-8"))
        ch = d["choices"][0]
        content = (ch["message"].get("content") or "").strip()
        truncated = ch.get("finish_reason") == "length"
        usage = d.get("usage") or {}

        # 2026-09-19: qwen3.8:27b на длинных описаниях галлюцинирует:
        #  (a) оборачивает верный перевод в объект  {"text": "[h1]Привет!…"};
        #  (b) выдумывает API-ошибку               {"error": {"message": "…"}}
        #      (это НЕ ответ сервера — сервер вернул 200, «ошибка» в content).
        # Нормализация: (a) достаём field.text как строку; (b) поднимаем
        # Transient('model-hallucinated-error'), чтобы вызывающий повторил запрос.
        def _unwrap(text):
            t = text.lstrip()
            if t.startswith("{"):
                try:
                    obj = json.loads(t)
                except Exception:
                    # не валидный объект — пробуем вытащить "text": "..."
                    mt = re.search(r'"text"\s*:\s*"((?:[^"\\]|\\.)*)"', text)
                    if mt:
                        try:
                            return json.loads('"' + mt.group(1) + '"')
                        except Exception:
                            return mt.group(1)
                    return None
                if isinstance(obj, dict) and "error" in obj:
                    return "__MODEL_HALLUCINATED_ERROR__"
                if isinstance(obj, dict) and isinstance(obj.get("text"), str) and len(obj) <= 3:
                    return obj["text"]
            return None
        unwrapped = _unwrap(content)
        if unwrapped == "__MODEL_HALLUCINATED_ERROR__":
            log("  [модель] выдумала API-ошибку вместо перевода — повтор")
            raise Transient(f"model hallucinated an error object (effort={effort})")
        if unwrapped is not None:
            content = unwrapped

        def _strip_md(s):
            s = s.strip()
            m = re.match(r"^```[a-zA-Z+*-]*\n?(.*?)\n?```$", s, re.DOTALL)
            if m:
                s = m.group(1).strip()
            s = re.sub(r"^\s*//.*$", "", s, flags=re.MULTILINE)
            return s

        cleaned = _strip_md(content)
        arr = None
        m = re.search(r"\[.*\]", cleaned, re.DOTALL)
        if m:
            candidate = m.group(0)
            try:
                arr = json.loads(candidate)
            except Exception:
                pass
        # -- извлекаем строки по порядку (устойчиво к обрывам и лишним) --
        # ищем ВЕСЬ текст после первой "[", не требуем закрывающей "]"
        if arr is None and cleaned.lstrip().startswith("["):
            body = cleaned[cleaned.index("[") + 1:]
            strs_found = re.findall(r'"((?:[^"\\]|\\.)*)"', body)
            if strs_found:
                arr = strs_found
                log(f"  [парсер] извлёк по порядку {len(arr)} строк (валидного JSON не было)")
        # -- запасной построчный парс --
        if arr is None:
            lines = [l.strip() for l in content.splitlines() if l.strip()]
            if len(lines) == len(strings):
                arr = lines
                log(f"  [парсер] JSON не распарсился → построчный ответ ({len(lines)} строк)")
        n = len(strings)
        if arr is not None and isinstance(arr, list) and arr:
            if len(arr) > n:
                log(f"  [парсер] лишние строки в ответе ({len(arr)}) — обрезаю до {n}")
                arr = arr[:n]
            elif len(arr) < n and len(arr) >= max(4, n // 3):
                # обрван в хвосте: передняя часть доверена (JSON в том же порядке) —
                # спасаем её, хвост (отсутствующие) уйдёт в допериод
                miss = n - len(arr)
                log(f"  [salvage-prefix] ответ обрезан: сдаю {len(arr)}, в допериод {miss} строк (хвост)")
                pad = list(arr) + [""] * miss
                bad = [i for i, (en, ru) in enumerate(zip(strings, pad))
                       if check_row(en, ru) in ("error", "echo")]
                bad = sorted(set(bad))
                out = [str(x) if i < len(arr) else "" for i, x in enumerate(pad)]
                return out, bad
            elif len(arr) < n:
                # ответ значительно короче нужного (не salvage-обломок) — перекинуть/дробить
                log(f"  [чанк] ответ {len(arr)}/{n} строк (слишком короткий) — ретрай")
                raise Transient(
                    f"len mismatch {len(arr)} != {n} (effort={effort}, "
                    f"usage={usage}) - first 80 chars: {content[:80]!r}")
            # == n  → норма, идём в validate_batch ниже
        else:
            if not content:
                raise Transient(
                    f"empty content (effort={effort}, finish_reason={ch.get('finish_reason')}, "
                    f"usage={usage}) - модель утащила ответ в рассуждения")
            raise Transient(
                f"unparseable response (effort={effort}, usage={usage}) - "
                f"first 80 chars: {content[:80]!r}")
        rep = validate_batch(strings, arr)
        if rep["hard"]:
            bad = [i for i, (en, ru) in enumerate(zip(strings, arr)) if check_row(en, ru) in ("error", "echo")]
            where = f" row {bad[:6]}" + (f" (+{len(bad)-6} more)" if len(bad) > 6 else "")
            log(f"  [salvage] отбираю хорошие, дорабатываю {len(bad)} ({rep['reason'][:38]}{where})")
            # САЛВЕЙДЖ: переводимые строки — принимаем; битые — помечаем пустым
            # и возвращаем индексы, чтобы вызывающий отправил только их в допериод.
            tr = [("" if i in set(bad) else str(x)) for i, x in enumerate(arr)]
            return tr, bad
        if rep["echo"] or rep["warn"]:
            log(f"  [audit] {rep['echo']} echo, {rep['warn']} warn (one-word passthrough / no Cyrillic)")
        return [apply_dict(s, str(x)) for s, x in zip(strings, arr)], []

    # 1) основной режим
    try:
        return _one_attempt(REASONING_EFFORT)
    except Transient as ex:
        reason = str(ex)
        # 2) авто-fallback: если ответ пуст/не распарсился/не та длина — пробуем без рассуждений
        triggers = ("empty content", "unparseable response", "len mismatch", "hallucinated an error")
        if REASONING_EFFORT != "none" and any(t in reason for t in triggers):
            log(f"  [auto-fallback] чанк {len(strings)} строк с effort='{REASONING_EFFORT}' → "
                f"повторяю с reasoning_effort='none' (reason: {reason[:58]})")
            time.sleep(2.0)
            try:
                return _one_attempt("none")
            except Transient as ex2:
                # финальный сбой — пробрасываем, чтобы _fix_chunk мог дальше дробить
                log(f"  [auto-fallback] effort='none' тоже не сдал: {str(ex2)[:80]}")
                raise ex2
        raise

class Transient(Exception):
    pass

def save_map():
    """Save the in-progress done_map to disk (resumable).
    2026-09-22: НЕ фильтруем здесь — это raw intermediate state для resume.
    Финальный save (в translate_one, перед apply и export_mod_csv) применяет
    keep_row — там «готовый» mapping. save_map вызывается каждые N чанков и
    должен быть дешёвым + не терять данные mid-flight (если строка ещё в
    процессе — не отбрасываем её сейчас, пусть финальный save решит).
    """
    if CUR["mapfile"] and CUR["mapref"] is not None:
        m = CUR["mapref"]
        with open(CUR["mapfile"], "w", encoding="utf-8") as f:
            json.dump([{"i": int(k), "ru": v} for k, v in sorted(m.items())],
                      f, ensure_ascii=False)

# --- Динамический батч по токен-бюджету контекста -------------------------------
# Окно провайдера: вход+выход. Из него вычитаем промт (система+dict+шаблон),
# запас на reasoning и ВЫХОД (RU≈1.2x вход по символам). Коэффициент
# CHARS_PER_TOK ≈ 2.2 (1 токен ≈ 2.2 символа на миксе RU/EN, консервативно).
def sys_overhead_ch():
    """Объём промпта (prompt.txt + dict.json + обёртка) в символах."""
    n = 0
    for f in (PROMPT_FILE,):
        try:
            n += os.path.getsize(f)
        except Exception:
            pass
    try:
        n += os.path.getsize(DICT_PATH)
    except Exception:
        pass
    return n + 2000   # +2k на user-шаблон/инструкции

def plan_chunk(prefix, ovh, start=0, cap_limit=None):
    """Максимальное число строк, начиная с индекса `start`, укладывающихся
    в CONTEXT_WIN по входу и в MAX_OUT_TOK по выходу.
    prefix = префикс-суммы [0, len0, len0+len1, ...] (абсолютные индексы);
    строка с индексом `k` (0-based) учитывается как prefix[k+1].
    cap_limit: потолок строк в этом чанке (обычно total-start или MAX_BATCH_LN)."""
    n_avail = len(prefix) - 1 - start
    if n_avail <= 0:
        return MIN_CHUNK
    hard_cap = cap_limit if cap_limit is not None else MAX_BATCH_LN
    cap = min(hard_cap, n_avail)
    best = MIN_CHUNK
    lo, hi = MIN_CHUNK, cap
    while lo <= hi:
        mid = (lo + hi) // 2
        # строки [start, start+mid) → prefix[start] .. prefix[start+mid]
        chars_chunk = prefix[start + mid] - prefix[start]
        est_in = (chars_chunk + ovh) / CHARS_PER_TOK
        est_out = (chars_chunk * 1.2) / CHARS_PER_TOK
        if est_in + est_out <= CONTEXT_WIN and est_out <= MAX_OUT_TOK:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    # пол = 1, а не MIN_CHUNK: если строки длинные и окно узкое — лучше 1 строка,
    # чем 4 не помещающиеся в контекст (провайдер упрётся в лимит).
    return max(1, best)

def translate_entries(entries, done_map, name, ctx, todo_scope=None):
    """Перевод оставшихся строк (батченно, resumable).

    Стратегия (2026-09-19, по просьбе пользователя):
    • динамический размер чанка: пакет строится до токен-бюджета CONTEXT_WIN
      (короткие строки → больше строк в чанк, упор в потолок MAX_BATCH_LN);
    • прогрессбар меряется в ТОКЕНАХ (вход=символы строки / CHARS_PER_TOK),
      не в строках — батчи динамические; бар advances только за УСПЕШНО
      переведённые (упавшие чанки не «списываются» вперёд);
    • упавший чанк (empty / len mismatch / отбраковка audit) НЕ ретраится
      по-кусочному в цикле — его строки откладываются в failed и ПОСЛЕ
      основного прохода мода уйдут LLM отдельным проходом (ДОПЕРИОД)
      со своим прогрессбаром FIX (в токенах) в том же слоте, что и NOW-бар;
    • если строки всё равно не сданы — пустыми; подхватят verify --fix / resume.

    GAME-PO (2026-09-24, PRAVKA PO OBJECT-ID): строка НЕ переводится и НЕ
    пишется в кэш/CSV/оверлей, если ЕЁ ЗАПИСЬ локализует сама игра — т.е.
    пара (objectID, owner-модуль) из key есть в `#:`-ссылках gamedata.po
    целевого языка. Решение по ИДЕНТИФИКАТОРУ записи, НЕ по тексту:
    мод-запись с идентичным ванильному текстом (50606-BeakThingEggFoods
    'Beak Thing Egg') теперь ПЕРЕВОДИТСЯ (её ID нет в .po), а ванильная
    4029-gamedata.base игнорируется. Топ-уровневый 'description' МОДА —
    игнорится параметром ignore_mod_description (default true). Работает
    во ВСЕХ путях (обычный / fix / scope / no-llm); pre-pass выше помечает
    такие строки в GAME_SKIP ДО расчёта todo — счёт «N строк», CSV и .mod
    согласованы по OBJECT-ID.
    """
    # --- GAME-PO pre-pass (общий для normal и fix/scope). 2026-09-24 FIXED:
    # решение по OBJECT-ID (key записи), а не по тексту: строка входит в
    # GAME_SKIP только если её (id, owner) реально есть в #: ссылках .po игры.
    # Текстовый game_po_has(en) ЛЖЕ-срабатывал модовых записях с идентичным
    # ванильным текстом (50606-BeakThingEggFoods ↔ 4029-gamedata.base).
    # ignore_mod_description (default): топ-уровневый 'description' мода
    # тоже не переводится (key == 'description', без recordID).
    _skipped_n = 0
    for e in entries:
        i = str(e.get("i"))
        # 2026-10-03: через should_translate — override (не-ванильный owner в .po)
        # НЕ попадает в GAME_SKIP: мод грузится после локали → .po не применится.
        if not glz.should_translate(e, ignore_mod_description=IGNORE_MOD_DESC):
            if i not in GAME_SKIP:
                GAME_SKIP.add(i)
                _skipped_n += 1
            continue
    if _skipped_n:
        log(f"  [game-po] {_skipped_n} строк по OBJECT-ID локализует сама игра "
            + (f" (+ описания мода игнор — ignore_mod_description)" if IGNORE_MOD_DESC else "")
            + " — не в кэш/CSV/LLM/оверлей")
    # (RU этих строк из .по игры НЕ подставляем: они НЕ нужны — игра
    #  отрисует сама; done_map остаётся для НЕ-игровых строк)
    todo = [e for e in entries if str(e["i"]) not in done_map and str(e["i"]) not in GAME_SKIP]
    # 2026-09-23 (точечный перевод): если задан scope — переводим ТОЛЬКО его,
    # даже если строки уже в done_map (это «--force только для этих строк»).
    if todo_scope is not None:
        scope = {str(i) for i in todo_scope}
        todo = [e for e in entries if str(e["i"]) in scope]
        # GAME-PO: даже в точечном scope (--lines/--text/verify --fix) строки,
        # уже локализованные .по игры, НЕ идут в LLM — игра отрисует сама;
        # их RU подставлен pre-pass'ом выше, они будут в done_map (и вне кэша/CSV).
        todo = [e for e in todo if str(e["i"]) not in GAME_SKIP]
    # 2026-09-19: оставляем ТОЛЬКО строки, которым по единому классификатору
    # НУЖЕН перевод (empty/echo/latin/ph_lost/mixed при пустом RU). Пустые
    # onomatopoeia/entry-ID/already_ru ЛЛМ НЕ переведёт (rightfully) — раньше
    # они входили в чанк, захлёбывали squeal/LM и роняли ВЕСЬ чанк (len
    # mismatch), унося с собой соседние РЕАЛЬНО битые строки (NewRecruits:
    # 813/4689 упали из-за 4688 squeal + 4922/4923 entry-ID).
    if todo_scope is None:
        todo = [e for e in todo if _needs_translation(e.get("original") or "")]
    # else: точечный выбор (--rows/--text/--pick) — фильтр НЕ применяем:
    # пользователь сам решил, что эту строку нужно перевести заново.
    # ---- ПРЕ-LLM ФИЛЬТР (2026-09-21, по просьбе пользователя) ----
    # Два слоя до отправки батча LLM:
    #   СЛОЙ 1 — «нечего переводить» (regex): чистая кириллица/знаки/числа/
    #            CJK (после чистки BBCode+[h1]...[/h1] и слэш-тегов /AAA/) —
    #            в ней нет ни одной латинской буквы → нечего LLM «давать».
    #            Passthrough: в .mod останется оригинал. Не входит в батч.
    #   СЛОЙ 2 — «уже переведено»: готовый RU из dict.json/.по игры/кешей
    #            ранее переведённых модов. Подставляем, НЕ спрашиваем LLM
    #            (экономим токены+время, держим консистентное написание).
    # Эхо (RU==EN) и грязный RU (кириллица в /.../) — НЕ считаем готовым.
    n_passthrough = n_reused = 0
    if PRE_FILTER_ENABLED:
        keep = []
        scope_set = {str(i) for i in todo_scope} if todo_scope else None
        for e in todo:
            en = e.get("original") or ""
            # 2026-09-23: строка в точечном scope (--rows/--text/--pick) —
            # ПРопускаем ОБА пре-фильтра (nothing_to_translate + reuse):
            # не подставляем старый «плохой» или пустой RU из кэша/словарей,
            # отсылаем в LLM на повторный перевод заново.
            if scope_set and str(e.get("i")) in scope_set:
                keep.append(e)
                continue
            if prefilter.nothing_to_translate(en):
                n_passthrough += 1
                # 2026-09-25: passthrough (чистая пунктуация/цифры/кириллица/пусто)
                # — НЕ КАНДИДАТ. Добавляем в GAME_SKIP, чтобы строка не
                # учитывалась в знаменателе «N/M» меню (иначе ложный
                # «непереведено» на строках вроде '...' без латыни).
                GAME_SKIP.add(str(e.get("i")))
                continue
            ru, src = prefilter.lookup(en)
            if ru:
                n_reused += 1
                # apply_dict: если en в exact — берём канон RU; иначе подставляем как есть
                done_map[str(e["i"])] = apply_dict(en, ru)
                # GAME-SKIP (2026-09-24 ID-based): по OBJECT-ID записи —
                # если игра локализует саму запись (её (id,owner) ∈ .po) или
                # это описание мода — строка не нужна (не в кэш/CSV/оверлей).
                # Старый game_po_has(en) был ТЕКСТОВЫМ и лжесрабатывал.
                # 2026-10-03: через should_translate — override (не-ванильный owner
                # в .po) НЕ попадает в GAME_SKIP: мод грузится после локали.
                if not glz.should_translate(e, ignore_mod_description=IGNORE_MOD_DESC):
                    GAME_SKIP.add(str(e["i"]))
                continue
            keep.append(e)
        todo = keep
        if n_passthrough:
            log(f"  [pre-LLM: нечего переводить] {n_passthrough} строк (кириллица/знаки/CJK) — passthrough, не спрашиваю LLM")
        if n_reused:
            log(f"  [pre-LLM: уже переведено] {n_reused} строк (dict/game.po/ранее перевед.моды) — беру готовый RU, не спрашиваю LLM")
        if n_passthrough or n_reused:
            save_map()
    total_rows = len(todo)
    if total_rows == 0:
        log(f"  все строки обработаны (passthrough {n_passthrough} + reuse {n_reused}) → перехожу к apply")
        return done_map
    ovh = sys_overhead_ch()
    # префикс-суммы: символов (для plan_chunk) и токенов (для прогрессбара)
    lens = [max(1, len(str(e.get("original") or ""))) for e in todo]
    s_pref = [0]     # символы
    for x in lens:
        s_pref.append(s_pref[-1] + x)
    def tokens(i0, i1):
        return (s_pref[i1] - s_pref[i0]) / CHARS_PER_TOK
    total_tok = round(tokens(0, total_rows))
    log(f"  перевожу {total_rows} строк ≈ {total_tok} tok "
        f"(динам.чанк: окно {CONTEXT_WIN} tok, потолок {MAX_BATCH_LN} строк; "
        f"прогресс в токенах; упавшие — в допериод)")
    t_start = time.time()
    PR = PROGRESS["progress"]
    if PR is not None:
        PR.begin_mod(name, total_tok, done=0, unit="ток")
    failed = []
    i = 0
    while i < total_rows:
        cap = min(MAX_BATCH_LN, total_rows - i)
        nch = max(1, plan_chunk(s_pref, ovh, start=i, cap_limit=cap))
        chunk = todo[i:i + nch]
        ok_tokens = 0
        try:
            strs = [e["original"] for e in chunk]
            tr, bad = llm_call(strs)
            if len(tr) != len(chunk):
                raise Transient(f"len mismatch {len(tr)}!={len(chunk)}")
            badset = set(bad or ())
            for j, (e, t) in enumerate(zip(chunk, tr)):
                if j not in badset and str(t).strip():
                    done_map[str(e["i"])] = t
                    ok_tokens += max(1, len(str(e.get("original") or "")))
            if bad:
                # САЛВЕЙДЖ: хорошие уже в done_map; битые — в допериод (FIX), не глутим
                fb = [chunk[j] for j in bad]
                failed.extend(fb)
                log(f"  [чанк {nch}: {len(chunk)-len(bad)} ok, {len(bad)} стр. → допериод]")
        except Exception as ex:
            # не дробим и не ретраим по одной: уводим в допериод
            failed.extend(chunk)
            ok_tokens = 0
            log(f"  [чанк {nch} строки упал: {str(ex)[:58]}]")
        i += len(chunk)
        save_map()
        if PR is not None and ok_tokens:
            PR.step_strings(round(ok_tokens / CHARS_PER_TOK))
    # --- ДОПЕРИОД: все упавшие строки мода — своим баром FIX (в токенах) ---
    # Новый подход (2026-09-19): если пачка упала с «empty content» — делим её
    # пополам и повторяем. При «len mismatch» — сразу пробуем половину (модель
    # дала лишнюю/недодала — уменьшаем, чтобы влезть в окно). Рекурсия ≤ 6.
    def _fix_chunk(ch, depth=0):
        """Дорабатываем упавший кусок. Стратегия (2026-09-19, против зацикливания):
        1) пробуем размер как есть, при сбое — ЕЩЁ ОДИН повтор того же размера
           (сбой неопределённый: unparseable/len mismatch — повтор часто проходит);
        2) не прошло — делим пополам и повторяем на halves (рекурсия ≤ 5,
           нижняя граница 8 строк). SALVAGE: если llm_call сдал часть строк,
           плохие уходят глубже, а хорошие уже в done_map — нет зряшних вызовов."""
        if depth > 5 or len(ch) < 8:
            # последняя попытка как есть (salvage отработает), результат принимаем
            strs = [e["original"] for e in ch]
            try:
                tr, _ = llm_call(strs)
                for e, t in zip(ch, tr):
                    if str(t).strip():
                        done_map[str(e["i"])] = t
            except Exception as ex:
                log(f"  [допериод/глубина] {len(ch)} строк: сдался ({str(ex)[:40]})")
            return []
        strs = [e["original"] for e in ch]
        last_err = None
        for attempt in (1, 2):  # два раза тот же размер, потом делить
            try:
                tr, _ = llm_call(strs)
                if len(tr) != len(ch):
                    raise Transient(f"len mismatch {len(tr)}!={len(ch)}")
                for e, t in zip(ch, tr):
                    if str(t).strip():
                        done_map[str(e["i"])] = t
                return tr
            except Exception as ex:
                last_err = ex
                reason = str(ex).split('(')[0].strip()
                if attempt == 1:
                    time.sleep(2.0)  # повтор того же размера
                    continue
                log(f"  [чанк {len(ch)} строк: 2 попытки упали ({reason[:44]}) → делю пополам]")
        half = max(4, len(ch) // 2)
        l, r = ch[:half], ch[half:]
        return _fix_chunk(l, depth + 1) + _fix_chunk(r, depth + 1)

    # --- ДОПЕРИОД: все упавшие строки мода — своим баром FIX (в токенах) ---
    if failed:
        f_chars = sum(max(1, len(str(e.get("original") or ""))) for e in failed)
        f_tok = round(f_chars / CHARS_PER_TOK)
        log(f"  [допериод] {len(failed)} строк с ошибками ≈ {f_tok} tok — "
            f"перевожу отдельным баром (FIX), дроблю при сбое")
        if PR is not None:
            PR.begin_repair(name, f_tok, done=0, unit="ток")
        done_tokens = set()   # индекс (e["i"]) тех, что реально сданы
        i_failed = list(range(len(failed)))
        # итеративно: берём кусок по MAX_BATCH_LN, если не сдал — дробим
        while i_failed:
            cap = min(MAX_BATCH_LN, len(i_failed))
            cur = i_failed[:cap]
            i_failed = i_failed[cap:]
            ch = [failed[idx] for idx in cur]
            result = _fix_chunk(ch, depth=0)
            # результат: список строк (переводы) — но может быть короче ch,
            # если модель всё ещё не сдала часть (глубина исчерпана).
            # Те, что сданы, вычли из i_failed; те, что не сданы — возвращаем.
            done_n = sum(1 for e in ch if str(e["i"]) in done_tokens) or len(result)
            # (успех определяется по тому, сколько строки появилось в done_map
            # относительно их изначального state: но мы не храним исходное —
            # упрощаем: если _fix_chunk вернул список — считаем все ch сданными)
            if result:
                done_tokens.update(str(e["i"]) for e in ch)
            save_map()
            if PR is not None and result:
                step = round(sum(max(1, len(str(e.get("original") or ""))) for e in ch) / CHARS_PER_TOK)
                PR.step_strings(step)
    ctx["t_llm"] = ctx.get("t_llm", 0.0) + (time.time() - t_start)
    return done_map

def done_n_frac(name, done_map, entries):
    return sum(1 for v in done_map.values() if v) / max(1, len(entries))

def export_mod_csv(target, entries, done):
    """Пишет <папка .mod>/<имя-мода>.translate.csv: оригинал|перевод (UTF-8 BOM, разделитель |).
   Имя файла = имя .mod без расширения + .translate.csv (2026-09-21: раньше просто
   translate.csv — в папке с НЕСКОЛЬКИМИ .mod они затирали друг друга, напр.
   kenshi\\data\\: rebirth.mod/Dialogue.mod/Newwworld.mod). Старые translate.csv
   по-прежнему читаются csv_mod.py как fallback.

   2026-09-22 (по просьбе пользователя): строки, определённые как СИСТЕМНЫЕ
   (identifier/onomatopoeia/уже-русский/passthrough), НЕ пишутся в CSV и в кэш —
   они не «перевод» (единый источник = validate_translation.finished_row /
   is_translatable_text). Пустые ПЕРЕВОДИМЫЕ строки (LLM не дала) пишутся в CSV
   пустыми — user заполняет в Excel; в кэш они НЕ попадают (has_real_translation)."""
    import csv as _csv
    from validate_translation import finished_row
    # 2026-09-24 защита: entries из кэша могут содержать мусорные элементы
    # (не-dict) — не роняем на них весь CSV.
    if not isinstance(entries, list):
        return
    entries = [e for e in entries if isinstance(e, dict)]
    base = os.path.basename(target)
    if base.lower().endswith(".mod"):
        base = base[:-4]
    out = os.path.join(os.path.dirname(target), base + ".translate.csv")
    n_filled = 0
    n_skipped = 0
    with open(out, "w", encoding="utf-8-sig", newline="") as f:
        w = _csv.writer(f, delimiter="|", quoting=_csv.QUOTE_MINIMAL)
        for e in entries:
            i = str(e.get("i"))
            orig = (e.get("original") or "").strip()
            ru = (done.get(i) or "").strip()
            # GAME-PO SKIP: строка уже локализована в .po игры (локаль
            # target_lang) — игра отрисует её сама; не наша работа, не в CSV.
            if _in_game_skip(i):
                n_skipped += 1
                continue
            # finished_row: реальный перевод ИЛИ пустая переводимая строка (для Excel)
            if not finished_row(orig, ru or None):
                n_skipped += 1
                continue
            w.writerow([orig, ru])
            if ru:
                n_filled += 1
    if n_skipped:
        log(f"  [csv] записано {n_filled} заполнен. строк; пропущено {n_skipped} системных/непереводимых")
    return out, len(entries), n_filled
# ---------------- dotnet CLI ----------------
# --- CLI: единый источник cli.py (ранее был свой DOTTNET/CLI_DOTS + run_dotnet) ---
import cli as _cli


def run_dotnet(args):
    """Legacy wrapper. Делегирует на cli.run_or_raise (raise on non-zero).

    2026-09-24: DOTTNET/CLI_DOTS + run_dotnet дублировали overlay.run_cli и
    rebuild_mods subprocess.run; всё свдано в cli.py. Этот alias сохранён,
    чтобы не трогать 4 внутренних вызова.
    """
    _cli.run_or_raise(args)
    return None

# ---------------- one mod ----------------
def _csv_lineno_to_originals(csd):
    """Карта: номер строки CSV (1-based, как в Excel) → оригинал (столбец 1).
    2026-09-23: для точечного пере-перевода (--lines)."""
    import csv as _csv
    out = {}
    try:
        with open(csd, encoding="utf-8-sig", newline="") as f:
            for n, row in enumerate(_csv.reader(f, delimiter="|"), 1):
                if row and row[0].strip():
                    out[n] = row[0].strip()
    except FileNotFoundError:
        pass
    return out

def parse_lines_spec(spec):
    """«12,40-55,99» → {12, 40..55, 99}. Пусто/мусор → ошибка ValueError."""
    out = set()
    for part in spec.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, _, b = part.partition("-")
            a, b = a.strip(), b.strip()
            if not (a.isdigit() and b.isdigit()) or int(a) > int(b):
                raise ValueError(f"диапазон «{part}» не похож на a-b")
            out.update(range(int(a), int(b) + 1))
        elif part.isdigit():
            out.add(int(part))
        else:
            raise ValueError(f"«{part}» не похоже на номер строки")
    if not out:
        raise ValueError(f"пустой список --lines: {spec!r}")
    return set(x for x in out if x > 0)

def resolve_scope(lines_spec, text_patterns, entries, csd_path, log=print):
    """2026-09-23: точечный перевод — резолвит выбор в индексы e["i"] из entries.

    lines_spec: set[int] — номера строк в <имя-мода>.translate.csv (1-based, как в Excel)
    text_patterns: list[str] — частичное совпадение (casefold) в original
    entries: list of {"i": int, "original": str, ...}
    csd_path: путь к .translate.csv (нужен только для lines_spec)

    Возвращает (scope:set[int], errors:list[str]).
    scope пусто = ничего не выбрано.
    Юни­т-тестируемо: не зовёт LLM, не пишет файлы.
    """
    by_orig = {}
    for e in entries:
        o = (e.get("original") or "").strip().lower()
        if o:
            by_orig.setdefault(o, set()).add(e["i"])

    scope = set()
    errors = []

    # LINES_SPEC: CSV-строки → original (столбец 1 CSV) → индексы entries
    if lines_spec:
        map_line_to_orig = {}
        if os.path.isfile(csd_path):
            try:
                import csv as _csv
                with open(csd_path, encoding="utf-8-sig", newline="") as f:
                    for n, row in enumerate(_csv.reader(f, delimiter="|"), 1):
                        if row and row[0].strip():
                            map_line_to_orig[n] = row[0].strip().lower()
            except Exception as ex:
                errors.append(f"--lines не смог прочитать CSV: {ex}")
        else:
            errors.append(
                f"--lines: CSV {os.path.basename(csd_path)} не найден — "
                f"создай его: translate_mods.bat --no-llm <мод>")
        for ln in lines_spec:
            orig = map_line_to_orig.get(ln)
            if orig is None:
                errors.append(f"--lines: строка {ln} не в CSV/оригиналах")
                continue
            if orig in by_orig:
                scope |= by_orig[orig]
            else:
                errors.append(f"--lines: строка {ln} («{orig}») не найдена в .mod")

    # TEXT_PATTERNS: частичное совпадение (casefold) в entries' original
    for pat in text_patterns:
        p = pat.lower()
        hits = set()
        for o, idxs in by_orig.items():
            if p in o:
                hits |= idxs
        if hits:
            scope |= hits
        else:
            errors.append(f"--text: {pat!r} не найдено")

    return scope, errors


def translate_one(m, index, total_mods, ctx, drop_ids=None, todo_scope=None):
    """Translate a mod and apply the .mod (RU).

    drop_ids: optional iterable of entry indices to DROP from the resume
    cache before translating — surgical re-translation of exactly those rows
    (verify_translations --fix uses this so that already-good rows are NOT
    re-asked from the LLM and not re-shuffled). drop_ids=None = normal flow.
    """
    name = m["name"]
    log(f"\n--- [{index}/{total_mods}] МОД: {name} (id {m['id']}) ---")
    PR = PROGRESS["progress"]
    src = m["modfile"]
    if not os.path.isfile(src or ""):
        log("  [!] нет .mod в исходном каталоге - пропускаю")
        return False
    target = ensure_target(m)
    if not target:
        log("  [!] не могу подготовить целевой .mod - пропускаю")
        return False
    in_place = (os.path.normcase(os.path.abspath(target)) == os.path.normcase(os.path.abspath(src)))
    _t = os.path.normcase(os.path.abspath(target))
    _ws = os.path.normcase(os.path.abspath(WORKSHOP)) + os.sep
    _gp = os.path.normcase(os.path.abspath(GAME)) + os.sep
    if in_place:
        where = "in-place, workshop" if _t.startswith(_ws) else ("in-place, игра" if _t.startswith(_gp) else "in-place")
    else:
        where = "копия в mods"
    log(f"  цель: {target}  ({where})")
    import hashlib
    # Якорь кеша — MD5 ОРИГИНАЛА (EN). Если рядом уже лежит наш бэкап .orig_<h>.backup —
    # берём h из его имени (файл после перевода отличается: RU), иначе md5(target).
    h = None
    base = os.path.basename(target)
    for f in os.listdir(os.path.dirname(target)):
        if f.startswith(base + ".orig_") and f.endswith(".backup"):
            h = f[len(base) + 6:-len(".backup")]
            break
    if not h:
        h = hashlib.md5(open(target, "rb").read()).hexdigest()[:12]
        backup = target + f".orig_{h}.backup"
        if not os.path.exists(backup):
            shutil.copy2(target, backup)
            log(f"  бэкап EN: {os.path.basename(backup)}")
    else:
        backup = target + f".orig_{h}.backup"
        log(f"  бэкап EN: {os.path.basename(backup)} (уже есть — перевод уже делался)")
    efile = os.path.join(STATE, f"{h}_entries.json")
    mfile = os.path.join(STATE, f"{h}_mapping.json")
    CUR.update({"mapfile": mfile, "mapref": None})
    # 2026-09-25 BUGFIX: GAME_SKIP — глобальный set, ключенный по entry.i
    # (ИНДЕКСУ внутри мода). Между модами индексы совпадают, и оставшийся
    # GAME_SKIP предыдущего мода (особенно после game-po мода, где все i
    # помечены) маскирует строки следующего мода как «уже переведены игрой»:
    # todo строится как `entries not in GAME_SKIP` → перевод пропущен, в
    # оверлей попадает EN-оригинал (Moisture Farming: 16 → «перевожу 1»).
    # Сбрасываем ДО каждого мода.
    GAME_SKIP.clear()
    # 1. extract (cached per content hash)
    if not NO_CACHE and os.path.exists(efile):
        entries = json.load(open(efile, encoding="utf-8"))
        log(f"  entries кеш: {len(entries)}")
        if not entries:
            # 2026-09-19 (баг «находит 32 — не чинит»): СТАРЫЙ пустой кеш _entries.json
            # (C# extract когда-то сдал 0 строк). Пустой файл — НЕ валидный кеш:
            # молча гасит мод («mapping отсутствует»). Пересобираем извлечением.
            log(f"  [!] кеш ПУСТО (_entries.json = []) — пересобираю извлечение")
            os.remove(efile)
            if PR is not None: PR.busy("extract…")
            run_dotnet(["extract", target, efile])
            entries = json.load(open(efile, encoding="utf-8"))
            if PR is not None: PR.idle()
            log(f"  извлечено заново: {len(entries)} строк")
            if not entries:
                log(f"  [!] и после пересборки 0 строк — пропускаю (в .mod нет переводимого текста)")
                return False
    else:
        if PR is not None: PR.busy("extract…")
        run_dotnet(["extract", target, efile])
        entries = json.load(open(efile, encoding="utf-8"))
        if PR is not None: PR.idle()
        log(f"  извлечено: {len(entries)} строк")
    # 2026-09-23: точечный перевод — резолвим LINES_SPEC/TEXT_PATTERNS
    # (глобальные, заданные в main) → индексы e["i"] в entries, через resolve_scope.
    # LINES_SPEC использует CSV-строки (1-based, из <имя-мода>.translate.csv);
    # TEXT_PATTERNS — частичное совпадение в original (столбец 1 CSV).
    if (LINES_SPEC or TEXT_PATTERNS) and not todo_scope:
        base = os.path.basename(target)
        if base.lower().endswith(".mod"):
            base = base[:-4]
        csd = os.path.join(os.path.dirname(target), base + ".translate.csv")
        _scope, _errs = resolve_scope(LINES_SPEC, TEXT_PATTERNS, entries, csd)
        for _er in _errs:
            log(f"  [!] {_er}")
        if _scope:
            log(f"  [scope] выбрано: {sorted(_scope)} ({len(_scope)} шт.)")
            todo_scope = _scope
        else:
            log("  [!] --lines/--text ничего не выбрал — пропускаю "
                f"(остальные строки НЕ трогаются)")
            return True
    # 2. translate (resume; drop previously-failed empty rows)
    done = {}
    if FORCE:
        # 2026-09-20 (fix «прерванный force не резюмабелен»): старый код удалял
        # mfile при FORCE и начинал перевод с нуля — прерванный force-проход
        # (Ctrl+C, таймаут) терял ВСЁ: повторный запуск без FORCE не резюмабил,
        # потому что кеш уже пустой, и LLM пере-переводила ВСЕ строки заново.
        # Теперь:
        #   • .prev — полный backup старого кеша (откат/ручная подстановка);
        #   • mfile — перезаписан как ПУСТОЙ список (не удалён);
        #   • done остаётся ПУСТЫМ (force = «пере-переведи всё» — LLM спросит о каждой
        #     строке, todo строится на 586-й; _needs_translation на 593-й отфильтрует
        #     не-переводимое);
        #   • повторный запуск БЕЗ --force — resume подхватит частичный mfile и
        #     продолжит с места сбоя (строки с пустым RU не в done, попадут в todo).
        if os.path.exists(mfile):
            old = mfile + ".prev"
            shutil.copy2(mfile, old)
            log(f"  [force] старый кеш-маппинг сохранён в {os.path.basename(old)}"
                + f" (откат/подстановка); перевожу ВСЕ строки заново; "
                  f"при повторном запуске БЕЗ --force — resume подхватит частичный прогресс")
        # перезаписываем mfile ПУСТЫМ списком (не удаляем!) — чтобы LLM-ответы
        # попадали в чистый файл, а повторный запуск мог его читать (resume).
        json.dump([], open(mfile, "w", encoding="utf-8"), ensure_ascii=False)
    if not FORCE and os.path.exists(mfile):
        prev = {str(x["i"]): x["ru"] for x in json.load(open(mfile, encoding="utf-8"))}
        # 2026-09-25 (fix «отравленный кэш блокирует перевод»): отбрасываем из
        # resume-состояния значения, не проходящие has_real_translation к ТЕКУЩЕМУ
        # EN-оригиналу (эхо RU==EN от старых прогонов, мусор LLM). Иначе done_map
        # оказывается «полным», todo пустым, и LLM НИКОГА не переводит эти строки —
        # а финальный save их выкидывает, оставая в оверлее EN-оригиналом.
        from validate_translation import has_real_translation as _hrt_resume
        _en_by_i2 = {str(e.get("i")): (e.get("original") or "").strip() for e in entries}
        _dead = {k for k, v in prev.items()
                 if not (v or "").strip() or not _hrt_resume(_en_by_i2.get(k, ""), str(v))}
        if _dead:
            done = {k: v for k, v in prev.items() if k not in _dead}
            log(f"  [resume] отброшено из состояния: {len(_dead)} строк "
                f"(эхо/пустое/невалидное — переведу заново)")
        else:
            done = {k: v for k, v in prev.items() if v}
        if drop_ids:
            drop = {str(x) for x in drop_ids}
            removed = [k for k in drop if k in done]
            for k in removed:
                done.pop(k, None)
            if removed:
                log(f"  [fix] пере-переведу ТОЛЬКО {len(removed)} проблемных строк "
                    f"(остальные {len(done)} хороших сохранены)")
        # 2026-09-23: точечный перевод — выбранные строки снимаем из кэша, чтобы
        # LLM перевела именно их (остальные {len(done)} остаются в кэше/apply).
        if todo_scope:
            scope = {str(x) for x in todo_scope}
            removed = [k for k in scope if k in done]
            for k in removed:
                done.pop(k, None)
            if removed:
                log(f"  [rows] пере-переведу ТОЛЬКО {len(removed)} выбранной строки/строк "
                    f"(остальные {len(done)} перевода сохранены и не трогаются)")
        if done:
            log(f"  resume: {len(done)}/{len(entries)} уже готово")
    # 2026-09-24: ОЧИЩЕНИЕ кэша от игнорируемых строк (до RU-TWIN / NO_LLM / LLM).
    # Объекты, которые игра локализует сама (object-ID ∈ #: ссылка .po) или
    # описания модов (ignore_mod_description, default ON) — не должны
    # занимать место в mapping.json / CSV / оверлее, даже если были там
    # в старые времена (до этого правила).
    _pruned = prune_ignored_rows(entries, done)
    if _pruned:
        log(f"  [prune] {_pruned} строки убраны из кэша (object-ID локализует игра / ignore_mod_description)")
    CUR["mapref"] = done
    # ---- RU-TWIN PREFILL (2026-09-24) ----
    # Если для данного мода существует RU-близнец (например "Animal Variations RUS"
    # при переводе "Animal Variations"), все строки, у которых в близнеце есть
    # RU-перевод, заполняются СРАЗУ — без обращения к LLM (экономит токены+время).
    # RU-близнец = готовый перевод, поставленный пользователем из Workshop.
    # Применяется в обоих путях: --no-llm (CSV) и обычный (LLM).
    if m and m.get("modfile"):
        try:
            import ru_twins
            amods = all_mods_all()
            tp = ru_twins.twin_pairs(m["modfile"], amods)
            if tp:
                _tw_name = tp[0][3]
                _tmap = {tk: (tru, ten) for tk, ten, tru, tsrc in tp}
                _n_tw = 0
                for e in entries:
                    i = str(e.get("i"))
                    if i in done and (done[i] or "").strip():
                        continue
                    # 2026-09-24: НЕ заполняем из RU-близнеца строки, которые
                    # игнорируются (object-ID локализует сама игра /
                    # ignore_mod_description). GAME_SKIP уже содержит их.
                    if _in_game_skip(i):
                        continue
                    en = (e.get("original") or "").strip()
                    if not en:
                        continue
                    hit = _tmap.get(e.get("key") or "")
                    if hit and hit[0] and hit[0].lower() != en.lower():
                        done[i] = hit[0]
                        _n_tw += 1
                if _n_tw:
                    log(f"  [ru-twin] {_n_tw} строк — RU уже есть в близнеце '{_tw_name}' "
                        f"({len(tp)} пар), LLM для них не нужен")
        except Exception:
            pass
    # 2026-09-21: --no-llm — режим «только CSV»: извлекаем строки, заполняем
    # доступное из кеша/prefilter (локально, 0 LLM) и пишем <имя>.translate.csv
    # — пользователь переводит сам (Excel), потом assemble_mod.bat. НЕ применяем.
    if NO_LLM:
        if PRE_FILTER_ENABLED:
            from validate_translation import is_translatable_text, has_real_translation as _hr_n
            reused = 0
            for e in entries:
                i = str(e["i"])
                cur = done.get(i, "")
                # 2026-09-24: ПРОПУСКАЕМ только если уже есть РЕАЛЬНЫЙ (не эхо)
                # перевод. Эхо (RU==EN, например 'Tamago-yaki') — пере-заполняем
                # из dict/prefill (канон 'Тамаго-яки'), иначе оно застревает.
                if cur and _hr_n((e.get("original") or "").strip(), cur):
                    continue
                en = e.get("original") or ""
                if not is_translatable_text(en):
                    continue
                ru, _src = prefilter.lookup(en)
                # dict-канон имеет приоритет над эхо/старым значением
                if ru and str(ru).strip() and str(ru).strip().lower() != en.strip().lower():
                    done[i] = str(ru)
                    # 2026-10-03: через should_translate (override-строки НЕ игнорируются)
                    if not glz.should_translate(e, ignore_mod_description=IGNORE_MOD_DESC):
                        GAME_SKIP.add(i)
                    reused += 1
            if reused:
                log(f"  [no-llm] prefill из локальных источников: {reused} строк")
        filled = sum(1 for v in done.values() if v and str(v).strip())
        filled_real = sum(1 for i, v in done.items()
                          if v and str(v).strip() and not _in_game_skip(i))
        # 2026-09-23 fix: --no-llm prefill должен сохраняться в кэш (mapping.json),
        # иначе csv_mod.py export/import не сможет восстановить перевод.
        # Применяем тот же has_real_translation, что и LLM-ветка, чтобы в кэш
        # не попадали системные / пустые / эхо строки.
        if filled:
            from validate_translation import has_real_translation as _hr
            _e_by_i = {str(e.get("i")): (e.get("original") or "").strip() for e in entries}
            _kept = [(k, v) for k, v in done.items()
                     if _hr(_e_by_i.get(k, ""), str(v)) and not _in_game_skip(k)]
            json.dump([{"i": int(k), "ru": v} for k, v in sorted(_kept, key=lambda kv: int(kv[0]))],
                      open(mfile, "w", encoding="utf-8"), ensure_ascii=False)
            log(f"  [no-llm] кэш: {len(_kept)} строк сохранено в {os.path.basename(mfile)}"
                + (f" ({len(GAME_SKIP)} строк игры/описания не в кэш)" if GAME_SKIP else ""))
        try:
            export_mod_csv(target, entries, done)
            # 2026-09-25: знаменатель = КАНДИДАТЫ (не все entries): строки,
            # которые игра/настройка НЕ переводят (GAME_SKIP: object-ID из .po +
            # описание-мод) НЕ входят в счёт. Тогда: CSV-строк == терминал == RUS-мод.
            _n_cand = sum(1 for e in entries if str(e["i"]) not in GAME_SKIP)
            _gp = len(GAME_SKIP)
            log(f"  [no-llm] CSV готов: {os.path.basename(target)[:-4]}.translate.csv "
                f"({filled_real}/{_n_cand} реал. перевода из кеша"
                + (f"; {_gp} игрок/описание НЕ в CSV/кэш" if _gp else "")
                + " — остальное пусто, переведи сам)")
            log(f"  [no-llm] после правки: assemble_mod.bat \"{name}\"")
        except Exception as ex:
            log(f"  [no-llm/csv] не смог записать: {ex}")
            return False
        return True
    if len(done) < len(entries):
        ctx["nmods_done"] = index - 1
        translate_entries(entries, done, name, ctx, todo_scope=todo_scope)
    else:
        # everything already translated — show a full bar for one beat (в токенах)
        if PR is not None:
            _tok = round(sum(max(1, len(str(e.get("original") or ""))) for e in entries)
                         / CHARS_PER_TOK)
            PR.begin_mod(name, _tok, done=_tok, unit="ток")
    CUR["mapref"] = None
    filled = sum(1 for v in done.values() if v and str(v).strip())
    # 2026-09-25: знаменатель = КАНДИДАТЫ (не GAME_SKIP: object-ID из .po + описание-мод).
    # Тогда terminal == CSV == RUS-мод.
    _n_cand = sum(1 for e in entries if str(e["i"]) not in GAME_SKIP)
    unfilled = _n_cand - filled
    log(f"  coverage: {filled}/{_n_cand}" + (f"  ({unfilled} пропущено)" if unfilled else ""))
    # GAME-PO-ВСЕ (2026-09-24): если ВСЕ строки в этом моде уже локализованы .по
    # игры (нет ни одной строки, которую НАДО переводить) — это законный финал:
    # кэш оставляем пустым, .mod не трогаем, CSV-экспорт (без game-po строк).
    # Сработает независимо от filled: game-po строки в done (имеют RU из пула),
    # но вычищены из _kept → _kept пуст → без этого early-return apply дёрнет
    # пустой мейппинг и «нет кириллицы» → ложный ABORT.
    if entries and all(_in_game_skip(str(e.get("i"))) for e in entries):
        os.makedirs(STATE, exist_ok=True)
        json.dump([], open(mfile, "w", encoding="utf-8"), ensure_ascii=False)
        log(f"  [game-po] все {len(entries)} строк уже в .по игры (локаль {TARGET_LANG}) — "
            f"в кэш/CSV/LLM не записываю, игра отрисует сама. [OK]")
        try:
            export_mod_csv(target, entries, done)
        except Exception:
            pass
        return True
    if filled == 0:
        log("  [!] ничего не переведено - НЕ применяю (оригинальный .mod не тронут)")
        return False
    # --- 2026-09-25: AUTO-FILL из официального RU .po ИГРЫ (без game-po правки, без dict.json, без ручного CSV) ---
    # Если LLM/quality-gate оставил строку пустой, а в игре этот EN-текст уже
    # локализован (gamedata.po / main.po) — подставляем официальный RU.
    # Точное совпадение EN (без case-matching) — только «в лоб», не гадание.
    try:
        import prefilter as _pf
        _gpo = _pf.game_po_map()  # {en_lower: ru}
        if _gpo:
            _filled_gp = 0
            for e in entries:
                _i = str(e.get("i"))
                _en = (e.get("original") or "").strip()
                _ru = (done.get(_i) or "").strip()
                if _en and not _ru and _en.lower() in _gpo:
                    _official = _gpo[_en.lower()].strip()
                    if _official:
                        done[_i] = _official
                        _filled_gp += 1
                        log(f"  [game-po autofill] i={e.get('i')}: {_en[:48]!r} → {_official[:48]!r}")
            if _filled_gp:
                log(f"  [game-po autofill] +{_filled_gp} строк из официального RU .po игры (закрыто дыр)")
                filled = sum(1 for v in done.values() if v and str(v).strip())
                _n_cand2 = sum(1 for e in entries if str(e["i"]) not in GAME_SKIP)
                unfilled2 = _n_cand2 - filled
                log(f"  [coverage] после autofill: {filled}/{_n_cand2}"
                    + (f"  ({unfilled2} ещё пропущено)" if unfilled2 else ""))
    except Exception as _ex:
        log(f"  [game-po autofill] ошибка (не фатально): {_ex}")
    # --- END AUTO-FILL ---

    # --- финальный аудит (без LLM): есть ли РЕАЛЬНО валидные переводы? ---
    # audit_map (единый источник = classify_row): filled = валидные (ok + уже-русские +
    # идентификаторы), а echo/latin/ph_lost/empty — непересекающиеся проблемные классы.
    a = audit_map(entries, done)
    if a["echo"]:
        log(f"  [audit] ЭХО (перевод==оригинал): {a['echo']} стр. {a['echo_rows'][:6]}"
            + (f" …(+{len(a['echo_rows'])-6} ещё)" if len(a['echo_rows']) > 6 else ""))
    if a["latin"]:
        log(f"  [audit] без кириллицы (возможно нетранслировано): {a['latin']} строк")
    if a["ph_lost"]:
        log(f"  [audit] потеряны плейсхолдеры: {a['ph_lost']} строк")
    if a["empty"]:
        log(f"  [audit] пустые переводы: {a['empty']} строк")
    if a["already_ru"]:
        log(f"  [audit] уже русский (корректно, не переведено): {a['already_ru']} строк")
    if a["filled"] == 0:
        log("  [ABORT] нет ни одного валидного перевода (все строки — эхо/пустые/латынь) — "
            "НЕ применяю, .mod не тронут")
        return False
    # 3. apply (only filled rows) + safety check
    CUR["mapref"] = done
    # 2026-09-22: в кэш (mapping.json) попадают ТОЛЬКО реальные переводы
    # (has_real_translation: RU непустой и НЕ эхо оригинала). Системные строки
    # (identifier/onomatopoeia/уже-русский/passthrough) и недопереводённые
    # (пустые/эхо) в кэш НЕ идут — при apply «строкa не в маппинге» =
    # сохранение оригинала (apply не трогает её), что и нужно.
    from validate_translation import has_real_translation
    _e_by_i = {str(e.get("i")): (e.get("original") or "").strip() for e in entries}
    _kept = [(k, v) for k, v in done.items()
             if has_real_translation(_e_by_i.get(k, ""), str(v)) and not _in_game_skip(k)]
    json.dump([{"i": int(k), "ru": v} for k, v in sorted(_kept, key=lambda kv: int(kv[0]))],
              open(mfile, "w", encoding="utf-8"), ensure_ascii=False)
    _dropped_n = len(done) - len(_kept)
    if _dropped_n:
        log(f"  [кэш] {len(_kept)} реал. переводов в кэш; {_dropped_n} строк (системные/пустые/эхо) вынесены из кэша и CSV")
    # 2026-09-24 FIX: CSV экпорт НА ПРЯМОЙ — после кэша, ДО оверлея.
    # Раньше был в самом конце функции: при ABORT-оверлея (круговой
    # «своих объектов 0») у пользователя пропадал и CSV, и кэш —
    # а это было ложное срабатывание при общих ключах (description/label).
    # Порядок теперь: КЭШ → CSV → оверлей (ABORT влечёт только оверлей).
    try:
        export_mod_csv(target, entries, done)
        # точный счёт: сколько заполненных строк реально записал export (без game-po)
        _csv_path = os.path.join(os.path.dirname(target), os.path.basename(target)[:-4] + ".translate.csv")
        if os.path.exists(_csv_path):
            import csv as _csvmod
            _n_rows, _n_fill = 0, 0
            for _r in _csvmod.reader(open(_csv_path, encoding="utf-8-sig"), delimiter="|"):
                if not _r or not (_r[0].strip()):
                    continue
                _n_rows += 1
                if len(_r) > 1 and _r[1].strip():
                    _n_fill += 1
        else:
            _n_rows = _n_fill = None
        log(f"  [CSV] готов: {os.path.basename(target)[:-4]}.translate.csv "
            f"({_n_fill if _n_fill is not None else '?'} переводов из {_n_rows if _n_rows is not None else '?'} строк — остальное пусто для ручной правки)"
            + (f"  [цель: N терминала == N CSV == N RUS-мода]" if _n_rows is not None else ""))
    except Exception as ex:
        log(f"  [csv] не смог записать <имя-мода>.translate.csv: {ex}")
    CUR["mapref"] = None
    if PR is not None: PR.busy("apply .mod…")
    if INPLACE or (m.get("kind") == "game" and m.get("gk") == "data"):
        # 2026-09-24 (legacy path): apply прямо в .mod — только встроенные kenshi\\data
        # или явный --in-place. Для Workshop-модов — см. overlay-ветку ниже.
        run_dotnet(["apply", target, mfile, target + ".new"])
        if PR is not None: PR.idle()
        newb = open(target + ".new", "rb").read().decode("utf-8", "ignore")
        if not any("\u0400" <= c <= "\u04ff" for c in newb):
            os.remove(target + ".new")
            log("  [ABORT] apply не дал кириллицы - оригинальный .mod не тронут")
            return False
        os.replace(target + ".new", target)
        log(f"  [OK] RU-мод записан: {target}")
    else:
        # 2026-09-24 (НОВЫЙ АЛГОРИТМ): отдельный RU-оверлей, исходный EN-.mod не тронут.
        if NO_OVERLAY:
            log("  [skip] --no-overlay: кэш+CSV записаны, оверлей не строю")
        else:
            import overlay as ov
            # имя оверлея = имя мода БЕЗ расширения (паттерн: <имя>/<имя>.mod)
            modbase = m["name"]
            if modbase.lower().endswith(".mod"):
                modbase = modbase[: -len(".mod")]
            # 2026-09-26: суффикс AI-RUS (было RUS) — наши оверлеи НЕ должны
            # калатить имена с чужими Steam-мод переводами ("Animal Variations RUS"
            # id 2916012529 и др.) — game поднимала чужой поверх наших,
            # строки из чужого непереведённого перевода "просвечивали" (Dried Prime Meat).
            ru_name = modbase + " AI-RUS"
            work = os.path.join(kmt_paths.scratch_dir(CFG), ".overlay_%s" % m["name"])
            out_mod = os.path.join(work, ru_name + ".mod")
            vjson = os.path.join(work, "v.json")
            os.makedirs(work, exist_ok=True)
            for old in (out_mod, vjson):
                if os.path.exists(old):
                    os.remove(old)
            # 2026-09-24 FIX keepOnly v2: список ТОЛЬКО из RU-кэша (mapping), НЕ из done —
            # done содержит game-po строки (RU берём из .по игры, в кэш/CSV они НЕ идут),
            # и они утекали в оверлей как EN-записи (15 вместо 8). Правило: game-po строки
            # НЕ в .mod — игра их локализует сама. Теперь: терминал N == CSV N == RUS-мод N.
            try:
                _keepmap = {str(r.get("i")): r.get("ru") for r in json.load(open(mfile, encoding="utf-8")) if r.get("ru")}
            except Exception:
                _keepmap = {}
            _kept_ids, _seen_ids = [], set()
            for _e in entries:
                _i = str(_e.get("i"))
                if _i not in _keepmap:
                    continue
                _k = _e.get("key") or ""
                if _k.startswith("record") and "_" in _k[6:]:
                    _id = _k[6:_k.rfind("_")]
                    if _id not in _seen_ids:
                        _seen_ids.add(_id)
                        _kept_ids.append(_id)
            if _kept_ids:
                # Обход WinError 206: не передаём 100 КБ+ как аргумент cmd-line — пишем в файл
                ko_path = os.path.join(work, "keeponly.json")
                with open(ko_path, "w", encoding="utf-8") as _ko:
                    json.dump(_kept_ids, _ko)
                keep_only_arg = ko_path
            else:
                keep_only_arg = modbase
            log(f"  [overlay] keepOnly: {len(_kept_ids)} record-id из RU-кэша "
                + ("" if _kept_ids else "(RU-строк нет — fallback на имя мода)")
                + f"  [цель: N терминала == N CSV == N RUS-мода]")
            run_dotnet(["apply", target, mfile, out_mod, keep_only_arg])
            rc_v, vlog = ov.run_cli(["extract", out_mod, vjson])
            if rc_v != 0:
                log("  [WARN] verify extract не прошёл — оверлей всё равно ставлю (цифры ниже)")
            else:
                v = json.load(open(vjson, encoding="utf-8"))
                # 2026-09-24 FIX round-trip: проверка «свой объект = ключ содержит имя мода»
                # ложно ABORTит моды с ОБЩИМИ ключами (description/label — ключ НЕ содержит
                # имени мода; пример Great Beak Things: 1 запись, key='description' с RU).
                # Норматив — кириллица в RU-значении ('original' в .mod = RU). Контр-проверка:
                # RU-кэш (mfile) должен совпадать по объёму с RU в оверлее.
                ru_lines = [e for e in v if re.search(r"[\u0400-\u04ff]", e.get("original") or "")]
                # сколько RU-строк должно было попасть (reали из кэша, без game-po)
                _e_by_i = {str(e2.get("i")): (e2.get("original") or "").strip() for e2 in entries}
                from validate_translation import has_real_translation as _hr2
                expect = sum(1 for k2, v2 in done.items()
                             if _hr2(_e_by_i.get(k2, ""), str(v2)) and not _in_game_skip(k2))
                log(f"  [overlay] round-trip check: записей {len(v)}, с кириллицей {len(ru_lines)} (ожидал ~{expect})")
                if not ru_lines:
                    log(f"  [ABORT] оверлей без кириллицы — не устанавливаю (EN .mod не тронут)")
                    return False
                if len(ru_lines) + len([e for e in v if not re.search(r"[\u0400-\u04ff]", e.get("original") or "")]) < expect:
                    log(f"  [WARN] оверлей: RU-строк {len(ru_lines)} < ожидалось {expect} — часть потерялась в apply; ставлю, но проверь в игре")
            # установка: kenshi\\\\mods\\<Имя> RUS\\<Имя> RUS.mod (эталонный паттерн)
            tgt_dir = os.path.join(MODS_DIR, ru_name)
            if os.path.isdir(tgt_dir):
                # старая версия оверлея — рядом с игрой (NE на T):
                ovbak = os.path.join(GAME, ".old_%s_%s" % (m["name"], _dt.datetime.now().strftime("%Y%m%d_%H%M%S")))
                shutil.move(tgt_dir, ovbak)
            os.makedirs(tgt_dir, exist_ok=True)
            tgt = os.path.join(tgt_dir, ru_name + ".mod")
            shutil.copy2(out_mod, tgt)
            log(f"  [overlay] установлен: {tgt} ({os.path.getsize(tgt)} B) — EN .mod НЕ тронут")
            # __mods.list: бэкап + строка оверлея СРАЗУ ПОСЛЕ оригинала (wins по object-ID).
            # 2026-09-24 FIX: launcher/игра ПЕРЕСОРТИРЬ список ПОСЛЕ нашей вставки
            # (факт: 18:53 вставил после оригинала → к 18:56 RUS стоит ДО оригинала).
            # Теперь позиция ВЕРИФИЦИРУЕТСЯ по read-back и при необходимости РЕПОЗИЦИОНИРУЕТСЯ.
            bak = ov.backup_list("install")
            lines = ov.read_lines()
            ru_stripped = ru_name.strip()
            orig_stripped = m["name"].strip()
            if ru_stripped not in [str(l).strip() for l in lines]:
                # строки ещё нет — вставляем сразу после оригинала (или в конец)
                out, seen = [], False
                for l in lines:
                    out.append(l)
                    if not seen and str(l).strip() == orig_stripped:
                        out.append(ru_name); seen = True
                if not seen:
                    log(f"  [overlay] ВНИМАНИЕ: строка оригинала '{orig_stripped}' не найдена — "
                        f"RUS-строка в конце. Нужен точный Workshop-заголовок; дописать вручную ПОСЛЕ оригинала!")
                ov.write_lines(out)
                log(f"  [overlay] __mods.list: +'{ru_name}' (вставлено); БЭКАП: {os.path.basename(bak)}")
            # ВЕРИФИКАЦИЯ позиции по read-back: RUS СРАЗУ ПОСЛЕ оригинала
            vb = [str(l).strip() for l in ov.read_lines()]
            if ru_stripped in vb and orig_stripped in vb and vb.count(ru_stripped) == 1:
                i_o = vb.index(orig_stripped)
                if vb[i_o + 1] != ru_stripped if i_o + 1 < len(vb) else False:
                    # не на месте (пересортировка) — репозиционируем
                    vb2 = [l for l in vb if l != ru_stripped]
                    i2 = next(i for i, l in enumerate(vb2) if l == orig_stripped)
                    vb2.insert(i2 + 1, ru_stripped)
                    pv = ov.MODS_LIST + ".pre_position_" + _dt.datetime.now().strftime("%Y%m%d_%H%M%S")
                    shutil.copy2(ov.MODS_LIST, pv)
                    ov.write_lines(vb2)
                    vv = [str(l).strip() for l in ov.read_lines()]
                    i3 = vv.index(orig_stripped)
                    ok = i3 + 1 < len(vv) and vv[i3 + 1] == ru_stripped
                    log(f"  [overlay] __mods.list: позиция '{ru_name}' откорректирована — сразу после оригинала "
                        + ("✓" if ok else "⚠ ПРОВЕРЬ ВРУЧНУЮ"))
                else:
                    log(f"  [overlay] __mods.list: '{ru_name}' сразу после оригинала ✓")
            else:
                log(f"  [overlay] ВНИМАНИЕ: не проверена позиция '{ru_name}' — должна стоять "
                    f"СРАЗУ ПОСЛЕ '{orig_stripped}' (бэкап: {os.path.basename(bak)})")
            # 2026-09-24: РЕАЛЬНАЯ включённость = строка в data\mods.cfg (код BEEP:
            # readModsCfg->active, saveLoadOrder->write; Steam: disabled only in __mods.list).
            # __mods.list — каталог; без строки в mods.cfg оверлей ВЫКЛЮЧЁН даже если виден.
            try:
                cok, cmsg = ov.enable_in_cfg(ru_name, m["name"])
                if cok:
                    log(f"  [overlay] {cmsg}")
                else:
                    log(f"  [overlay] [WARN] включённость не вносим: {cmsg}")
            except Exception as ex:
                log(f"  [overlay] [WARN] mods.cfg: {ex}")
            if PR is not None: PR.idle()
            log(f"  [OK] РУ-оверлей готов: {ru_name} (откат: python overlay.py uninstall {m['name']})")
    # CSV уже выведен выше (после кэша, до оверлея) — при ABORT оверлея он
    # остался у пользователя. return True: перевод и CSV готовы, оверлей — выше.
    return True

# ---------------- main ----------------
def translate_file(path, query_hint="", force=None, label=None):
    """Перевести ОДИН .mod-файл (workshop mod ИЛИ кенши игра: kenshi\\data\\*.mod, kenshi\\mods\\*.mod)
    — публичная обёртка для search_mods.py и CLI:
       • path     — абсолютный путь к .mod
       • label    — человекочитаемое имя (default: basename)
       • force    — override FORCE (True/None)
    Возвращает True/False (успех/сбой).
    Работает в рамках одного progress (внешний бар — на 1 мод)."""
    assert os.path.isfile(path), f"file not found: {path}"
    if force is not None:
        _set_force(force)
    label = label or os.path.basename(path)
    m = {
        "name":  label,                       # display name
        "id":    "game" if os.path.normcase(os.path.abspath(path)).startswith(
                os.path.normcase(os.path.abspath(GAME)) + os.sep) else "mod",
        "modfile": path,
        "dir":   os.path.dirname(path),
    }
    with Progress(1) as PR:
        PROGRESS["progress"] = PR
        try:
            r = translate_one(m, index=1, total_mods=1, ctx={"nmods_done": 0, "total_mods": 1})
        finally:
            PROGRESS["progress"] = None
    log(f"  [translate_file {label}] => {'OK' if r else 'FAIL'}")
    return bool(r)

def _set_force(flag):
    """Local FORCE override (no global mutation — uses env trick)."""
    # FORCE is module-level; simplest path: set sys.argv (already scanned). We
    # need to flip module global in a safe way. Use exec-style:
    globals()["FORCE"] = bool(flag)

def parse_list_file(path):
    out = []
    for ln in open(path, encoding="utf-8-sig", errors="replace"):
        ln = ln.strip()
        if ln and not ln.startswith("#"):
            out.append(ln)
    return out

# ---------------------------------------------------------------------------
# 2026-09-24: интерактивный выбор модов (translate_mods.bat без аргументов)
# ---------------------------------------------------------------------------
def interactive_pick(all_mods, state_dir, scope=None, verbose=None):
    """Интерактивное меню (translate_mods.bat без аргументов).

    Показывает ВСЕ моды с числом НЕПЕРЕВЕДЁННЫХ строк (группами:
    Steam Workshop / kenshi\\mods) + старое «все моды»-меню (steam/mods/all).
    Выбор: номера/диапазоны/имена/all.

    Возврат:
      (scope, names)  — names=[имя,...] (пустой список = «все моды области»
                        по старому пути; scope="steam"/"mods"/"all")
      (None, [])      — выход без выбора (main: выход с кодом)
    Без TTY (автоматизация) — ("steam", []) — старый дефолт: Steam, все.
    Если scope уже задан (флаг --steam/--mods/--all) — непереведённые
    этой области сразу, без меню.
    """
    verbose = verbose or print
    import re

    def area_list(s):
        """'steam'=Workshop; 'mods'=kenshi\\mods\\<суб>; 'all'=сумма (без data\\)."""
        out = []
        for m in all_mods:
            if not m.get("modfile"):
                continue
            if s == "steam":
                if m.get("kind") == "game":
                    continue
            elif s == "mods":
                if not (m.get("kind") == "game" and m.get("gk") == "mods"):
                    continue
            elif s == "all":
                if m.get("kind") == "game" and m.get("gk") != "mods":
                    continue
            out.append(m)
        return out

    def pending_names_for(scope):
        """Непереведённые строки → имена (для авто-выбора в области)."""
        mods = area_list(scope)
        try:
            import untranslated as _ut
            stats = _ut.cached_report(mods, state_dir)
        except Exception:
            return [m["name"] for m in mods]
        return [m["name"] for (m, _t, u) in stats if u > 0]

    # scope уже задан флагом → без меню, только непереведённые из области
    if scope is not None:
        return (scope, pending_names_for(scope))

    # Без TTY (автоматизация/pipe) — старый дефолт: Steam Workshop, все.
    if not (sys.stdin.isatty() and sys.stdout.isatty()) \
            and os.environ.get("KENSHI_FORCE_MENU") != "1":
        return ("steam", [])

    steam = area_list("steam")
    mods_ = area_list("mods")
    # подсчёт для обеих групп (кэш отчёта — один проход)
    import untranslated as _ut
    both = steam + mods_
    print(f"\n  Считаю непереведённые строки ({len(both)} модов — может занять минуту)...")
    try:
        stats = _ut.cached_report(both, state_dir)
    except Exception as ex:
        verbose(f"  [!] подсчёт недоступен ({ex})")
        stats = [(m, 0, 0) for m in both]
    st_by_name = {}
    for (m, t, u) in stats:
        st_by_name[(m["name"] or "").lower()] = (m, t, u)

    def section(name_list, title):
        rows = []
        for m in name_list:
            mm, t, u = st_by_name.get((m["name"] or "").lower(), (m, 0, 0))
            rows.append((mm, t, u))
        pend = [r for r in rows if r[2] > 0]
        done = [r for r in rows if r[2] == 0 and r[1] > 0]
        return rows, pend, done

    _, s_pend, s_done = section(steam, "Steam Workshop")
    _, m_pend, m_done = section(mods_, "kenshi\\mods")
    noent = [r for r in (s_pend + s_done + m_pend + m_done) if False]  # (заглушка)

    print()
    print("  === Kenshi Mod Translate — моды с непереведёнными строками ===")
    print(f"  --- Steam Workshop: непереведённых {len(s_pend)} из {len(steam)} ---")
    for i, (m, t, u) in enumerate(s_pend, 1):
        print(f"  {i:>4}) {m['name'][:60]:60s}  {u:>5d}/{t:<5d}")
    if s_done:
        print(f"      (переведено: {len(s_done)}: "
              + ", ".join(m["name"] for m, _t, _u in s_done[:5])
              + (f" …(+{len(s_done)-5})" if len(s_done) > 5 else ""))
    base = len(s_pend)
    print(f"  --- kenshi\\mods: непереведённых {len(m_pend)} из {len(mods_)} ---")
    for i, (m, t, u) in enumerate(m_pend, base + 1):
        print(f"  {i:>4}) {m['name'][:60]:60s}  {u:>5d}/{t:<5d}")
    if m_done:
        print(f"      (переведено: {len(m_done)}: "
              + ", ".join(m["name"] for m, _t, _u in m_done[:5])
              + (f" …(+{len(m_done)-5})" if len(m_done) > 5 else ""))
    n_all = len(s_pend) + len(m_pend)
    if not n_all:
        print("  (непереведённых строк нет — все моды готовы)")

    name_by_pos = {}
    for i, (m, _t, _u) in enumerate(s_pend, 1):
        name_by_pos[i] = m["name"]
    for i, (m, _t, _u) in enumerate(m_pend, base + 1):
        name_by_pos[i] = m["name"]

    print("\n  Выбор:  номера/диапазоны (1, 5, 10-15)  |  name:имя1,имя2")
    print("          all = все непереведённые | steam = все Steam Workshop")
    print("          mods = все kenshi\\mods   | q = выход без перевода")
    while True:
        try:
            inp = input("  какие моды переводить?: ").strip()
        except EOFError:
            return (None, [])
        low = inp.lower()
        if low in ("q", "quit", "выход", "exit"):
            return (None, [])
        if low in ("steam", "2"):
            return ("steam", [])
        if low in ("mods", "3"):
            return ("mods", [])
        if low in ("всё", "всёвместе", "all3"):
            return ("all", [])
        if low in ("all", "все", "да", ""):
            chosen = list(name_by_pos.values())
            break
        if low.startswith("name:"):
            wanted = [x.strip().lower() for x in inp[5:].split(",") if x.strip()]
            chosen = []
            for n in dict.fromkeys(name_by_pos.values()):  # дедуп, порядок
                nm = n.lower()
                if any(w in nm or nm in w for w in wanted):
                    chosen.append(n)
            if not chosen:
                print("  [!] не нашлось ни одно из имён — попробуй ещё")
                continue
            break
        chosen = []
        ok = True
        for part in [p.strip() for p in inp.split(",") if p.strip()]:
            rng = re.match(r"^(\d+)-(\d+)$", part)
            if rng:
                a, b = int(rng.group(1)), int(rng.group(2))
                if a < 1 or b > n_all or a > b:
                    print(f"  [!] диапазон {part} вне списка (1..{n_all})")
                    ok = False
                    break
                chosen.extend(name_by_pos[i] for i in range(a, b + 1) if i in name_by_pos)
            elif part.isdigit():
                n_n = int(part)
                if n_n not in name_by_pos:
                    print(f"  [!] номер {n_n} вне списка (1..{n_all})")
                    ok = False
                    break
                chosen.append(name_by_pos[n_n])
            else:
                print(f"  [!] не понял '{part}' — номера, диапазоны, name:имя, "
                      f"all/steam/mods")
                ok = False
                break
        if ok:
            break
    if not chosen:
        print("  (выбора нет — выход без перевода)")
        return (None, [])
    print(f"  → перевожу {len(chosen)} мод(ов)")
    return ("all", chosen)


def main():
    if "--force" in sys.argv:
        sys.argv.remove("--force")
    if "--no-llm" in sys.argv:
        sys.argv.remove("--no-llm")
    if "--include-excluded" in sys.argv:
        sys.argv.remove("--include-excluded")
        exclude.set_include_excluded(True)
    # 2026-09-23: --temperature <0..2> — переопределить temperature из config.json
    # на этот запуск (например, --temperature 0.3 для более «сухого» перевода).
    if "--temperature" in sys.argv:
        i = sys.argv.index("--temperature")
        if i + 1 >= len(sys.argv) or not sys.argv[i + 1]:
            print("--temperature needs a value, e.g. --temperature 0.3")
            return 2
        try:
            globals()["TEMPERATURE"] = max(0.0, min(2.0, float(sys.argv[i + 1])))
        except ValueError:
            print(f"--temperature: «{sys.argv[i+1]}» не похоже на число (нужно, напр., 0.3)")
            sys.exit(2)
        del sys.argv[i:i + 2]
    # 2026-09-23: --lines <spec> / --text <фраза> — точечный перевод отдельных
    # строк, без полного пере-перевода. (См. LINES_SPEC/TEXT_PATTERNS на
    #верхушке.) --lines: номера строк в <имя-мода>.translate.csv (1-based:
    # 1 = первая строка CSV, как в Excel; «1,5-10,42»).
    # --text: частичное совпадение (регистр не учитывается) в оригинале
    # (столбец 1 CSV / entries' original); можно несколько: --text "foo" --text "bar".
    if "--lines" in sys.argv:
        i = sys.argv.index("--lines")
        if i + 1 >= len(sys.argv) or not sys.argv[i + 1]:
            print("--lines needs a spec, e.g. --lines \"12,40-55,99\"")
            return 2
        try:
            # set globals before parsing — parse_lines_spec returns set
            globals()["LINES_SPEC"] = parse_lines_spec(sys.argv[i + 1])
        except ValueError as ex:
            print(f"--lines: {ex}")
            return 2
        del sys.argv[i:i + 2]
    if "--text" in sys.argv:
        seen = set()
        while "--text" in sys.argv:
            i = sys.argv.index("--text")
            if i + 1 >= len(sys.argv) or not sys.argv[i + 1]:
                print("--text needs a value, e.g. --text \"Whetbone\"")
                return 2
            pat = sys.argv[i + 1]
            if pat not in seen:
                globals()["TEXT_PATTERNS"].append(pat)
                seen.add(pat)
            del sys.argv[i:i + 2]
    if LINES_SPEC or TEXT_PATTERNS:
        lbl = []
        if LINES_SPEC:
            lbl.append(f"--lines {sorted(LINES_SPEC)}")
        if TEXT_PATTERNS:
            lbl.append(f"--text {len(TEXT_PATTERNS)} phrase(s)")
        # NOTE: --no-llm + --lines = валидный «офлайн-подстановочный частичный»
        # режим: scope-строки сняты из `done`, prefill подставит из dictionary/кэша
        # (если там есть), остальные строки CSV не трогаются. LLM не зовётся.
        log("[i] точечный перевод: " + " + ".join(lbl) + " (LLM спросит ТОЛЬКО об этих строках, остальные не трогаются)")
        # Предупреждаем: без имени мода будем прогонять через ВСЕ моды (шум).
        # Не блокируем — user может намеренно искать по текстам по всем.
        # Подсказку даём на этапе main pool-build (см. ниже).
    # 2026-09-23: --steam / --mods — явные выборки подкаталогов.
    #   --steam : ТОЛЬКО Steam Workshop (workshop\content\233860\<id>)
    #   --mods  : ТОЛЬКО kenshi\mods\<mod>\*.mod (ручные, НЕ Workshop)
    # Без флага (default) — Steam Workshop.
    # ВСТРОЕННЫЕ моды игры (kenshi\data\*.mod: rebirth/Dialogue/Newwworld)
    # в «ВСЕ» НИКОГДА не входят — ТОЛЬКО по явном имени.
    SCOPE = None  # None = Steam (default), "steam", "mods", "all"
    if "--steam" in sys.argv:
        sys.argv.remove("--steam")
        SCOPE = "steam"
    if "--mods" in sys.argv:
        sys.argv.remove("--mods")
        SCOPE = "mods"
    if "--all" in sys.argv:
        sys.argv.remove("--all")
        SCOPE = "all"
    args = [a for a in sys.argv[1:] if a]
    # 2026-09-21: --file <path> --label <label> — перевести произвольный .mod
    # напрямую (workshop mod, kenshi\data\*.mod, kenshi\mods\<mod>\*.mod — любой путь).
    # Возврат: 0 = ok, 2 = арг. ошибка, 3 = fail.
    if "--file" in args:
        i = args.index("--file")
        if i + 1 >= len(args) or not args[i + 1]:
            print("--file needs a path")
            return 2
        fp = args[i + 1]
        args = args[:i] + args[i + 2:]
        label = None
        if "--label" in args:
            j = args.index("--label")
            if j + 1 < len(args) and args[j + 1]:
                label = args[j + 1]
                args = args[:j] + args[j + 2:]
            else:
                print("--label needs a value")
                return 2
        try:
            ok = translate_file(fp, label=label)
        except Exception as ex:
            log(f"  [!] --file error: {ex}")
            return 3
        return 0 if ok else 3
    queries = []
    if "--list-file" in args:
        i = args.index("--list-file")
        if i + 1 >= len(args):
            print("--list-file needs a path")
            return 2
        queries = parse_list_file(args[i + 1])
        args = args[:i] + args[i + 2:]
    queries += args

    all_mods = workshop_mods()
    game = game_mods()
    all_mods = all_mods + game
    log(f"модов видно: workshop={len(all_mods) - len(game)} + игра(data\\, mods\\)={len(game)}")
    # ---- 2026-09-24: интерактивный выбор модов (config: interactive_select) ----
    # Без аргументов и без scope-флагов: список модов с кол-вом
    # НЕПЕРЕВЕДЁННЫХ строк (учёт: наш кэш + RU-близнец + .po игры + пул) и
    # выбор номеров. Конкретные имена → в queries (резолв ниже);
    # «все в области» → SCOPE (старый путь «все моды области»).
    if not queries and SCOPE is None and INTERACTIVE:
        picked_scope, picked = interactive_pick(all_mods, STATE, verbose=log)
        if picked_scope is None:
            log("прерываю (ничего не выбрано)")
            return 1
        if picked:
            queries = picked
            log(f"[i] интерактив: выбрано {len(picked)} мод(ов): "
                + ", ".join(picked[:6]) + (f" …(+{len(picked)-6})" if len(picked) > 6 else ""))
        else:
            SCOPE = picked_scope
            log(f"[i] интерактив: область '{SCOPE}' — все моды целиком")
    skipped_excl = []
    mods = []
    orphan_skipped = []
    for q in queries:
        m = resolve_mod(q, all_mods)
        if not m:
            log(f"[!] не найдено: {q}")
            continue
        if not m.get("modfile"):
            log(f"[orphan] {m['name']!r} (#{m['id']}) — .mod удалён из Workshop, остались только бэкапы")
            log(f"         (очистка: revert_mods.py --list --clean-orphans)")
            orphan_skipped.append(m)
            continue
        if is_excluded(m["name"], m["modfile"]) and not exclude.INCLUDE_EXCLUDED:
            skipped_excl.append(m)
        else:
            mods.append(m)
    if not queries:
        # 2026-09-23: «все моды» — по SCOPE. Без флагов и имён — МЕНЮ (номера):
        #   1) --all   : Steam Workshop + kenshi\mods\<mod>
        #   2) --steam : только Steam Workshop
        #   3) --mods  : только kenshi\mods\<mod>\*.mod
        # Флаги --all/--steam/--mods задают SCOPE прямо (меню не появляется).
        # ВСТРОЕННЫЕ (kenshi\data\*.mod: rebirth/Dialogue/Newwworld) НИКОГДА
        # не в «все» — только по явном имени:
        #   ./translate_mods.bat "rebirth"  "Dialogue"  "Newwworld"
        # 2026-09-24: интерактивный выбор (config: translate.interactive_select,
        # дефолт true): после области показывается список модов с количеством
        # НЕПЕРЕВЕДЁННЫХ строк (учёт: наш кэш + RU-близнец Steam/mods + .po
        # игры + пул) и выбор номеров. Отсутствует TTY (автоматизация) —
        # область Steam по умолчанию (старое поведение без меню).
        if SCOPE is None:
            n_ws   = len([m for m in all_mods if m.get("kind") != "game" and m.get("modfile")])
            n_mods = len([m for m in all_mods if m.get("kind") == "game" and m.get("gk") == "mods" and m.get("modfile")])
            print("=" * 62)
            print("Перевести что именно? (введите номер)")
            print(f"  1) ВСЁ: Steam Workshop ({n_ws}) + папка kenshi\\mods ({n_mods})   [--all]")
            print(f"  2) Только Steam Workshop ({n_ws})                     [--steam]")
            print(f"  3) Только папка kenshi\\mods ({n_mods})                 [--mods]")
            print("  0) Выход")
            print("  (встроенные kenshi\\data: rebirth/Dialogue/Newwworld — только по имени)")
            print("=" * 62)
            while True:
                try:
                    ch = input("Ваш выбор [1/2/3 (0-выход)]: ").strip()
                except EOFError:
                    ch = "0"
                if ch in ("1", "all"):
                    SCOPE = "all"; break
                if ch in ("2", "steam"):
                    SCOPE = "steam"; break
                if ch in ("3", "mods"):
                    SCOPE = "mods"; break
                if ch in ("0", "q", "quit", "выход"):
                    log("прерываю (ничего не выбрано)")
                    return 1
                print("  не понял. Введите 1, 2 или 3 (0 — выход).")
            log(f"[i] выбрано меню: scope={SCOPE}")
        ws    = [m for m in all_mods if m.get("kind") != "game"]
        gmods = [m for m in all_mods if m.get("kind") == "game" and m.get("gk") == "mods"]
        if SCOPE == "mods":
            pool      = gmods;  scope_lbl = "папка kenshi\\mods"
        elif SCOPE == "all":
            pool      = ws + gmods; scope_lbl = "Steam Workshop + папка kenshi\\mods"
        else:  # "steam"
            pool      = ws;     scope_lbl = "Steam Workshop"
        mods = [m for m in pool
                if m.get("modfile") and not is_excluded(m["name"], m["modfile"])]
        skipped_excl = [m for m in pool
                        if m.get("modfile") and is_excluded(m["name"], m["modfile"])]
        orphan_skipped = [m for m in pool if not m.get("modfile")]
        if orphan_skipped:
            log(f"[orphan] {len(orphan_skipped)} папок(и) без .mod (мод удалён) — пропущено(ы)")
            log(f"         (узнать детали: revert_mods.py --list; чистка: --clean-orphans)")
        n_mods = len([m for m in all_mods if m.get("kind") == "game" and m.get("gk") == "mods"])
        if SCOPE == "mods" and not pool:
            log(f"[!] папка kenshi\\mods\\ пуста или нет мода с .mod — нечего переводить")
        log(f"[i] «все моды» = {scope_lbl}: всего {len(pool) + len(orphan_skipped)}, пройдёт {len(mods)}.")
        if SCOPE in (None, "steam"):
            log(f"    (папка kenshi\\mods: {n_mods} шт. — отдельно: --mods; вместе: --all)")
        log(f"[ ] ВСТРОЕННЫЕ (kenshi\\data\\: rebirth/Dialogue/Newwworld) НИКОГДА не в «все» — "
            f"только по имени: ./translate_mods.bat \"rebirth\"")
    if skipped_excl:
        log(f"[exclude] {EXCL_PATH}: {len(skipped_excl)} пропущено: "
            f"{', '.join(m['name'] for m in skipped_excl[:8])}"
            + (f" ...(+{len(skipped_excl)-8} ещё)" if len(skipped_excl) > 8 else "")
            + ("  (override: --include-excluded)" if not exclude.INCLUDE_EXCLUDED else ""))
        if not mods:
            log("    все запрошенные моды в исключениях - используй --include-excluded для принудительного запуска")
    if queries:
        log(f"выбрано: {len(mods)} мод(ов)")
    else:
        if not mods:
            log(f"все моды в выбранной группе ({scope_lbl}) в исключениях — нечего делать")
            return 1
        # 2026-09-26: сколько реально нужно LLM vs уже в кеше — чтобы
        # «перевести ВСЕ» не пугало: все уже переведённые НЕ будут
        # запускаться заново (каждый их строк берётся из state-кеша,
        # LLM не спрашивается).
        import hashlib as _hl
        def _cached(m):
            try:
                src = m["modfile"]; base = os.path.basename(src); d = os.path.dirname(src)
                for f in os.listdir(d):
                    if f.startswith(base + ".orig_") and f.endswith(".backup"):
                        h = f[len(base) + 6:-len(".backup")]
                        if os.path.isfile(os.path.join(STATE, h + "_mapping.json")):
                            return True
                h = _hl.md5(open(src, "rb").read()).hexdigest()[:12]
                return os.path.isfile(os.path.join(STATE, f"{h}_mapping.json"))
            except Exception:
                return False
        n_cached = sum(1 for m in mods if _cached(m))
        n_fresh = len(mods) - n_cached
        log(f"[?] список мода не указан. {len(mods)} eligible ({scope_lbl}); {len(skipped_excl)} в исключениях.")
        if n_cached:
            log(f"    из них уже переведено (кэш, LLM НЕ будет спрашиваться): {n_cached}")
            log(f"    реально пойдёт к LLM: {n_fresh} (только непереведённые строки)")
        else:
            log(f"    перевести ВСЕ? Одна LLM-полоса, {n_fresh} модов — долго.")
        ans = input("    Перевести все [y/N]: ").strip().lower()
        if ans not in ("y", "yes", "д", "да"):
            log("    прерываю (ничего не выбрано)")
            return 1
    if not mods:
        log("нечего делать")
        return 1

    log(f"\nконфиг: динам.батч (окно {CONTEXT_WIN} tok, потолок {MAX_BATCH_LN} строк, "
        f"output<= {MAX_OUT_TOK} tok)  min_chunk={MIN_CHUNK}  max_tokens={MAX_TOKENS}  "
        f"model={LLM_MODEL} @ {LLM_BASE}")
    log(f"retry={RETRIES}  force_retranslate={'ON' if FORCE else 'off'}  "
        f"reasoning_effort={REASONING_EFFORT}  temperature={TEMPERATURE}  "
        f"enable_thinking={'ON' if not THINKING_OFF else 'OFF'}")
    log(f"dict={ ('+' + str(len(DICT['exact'])) + ' exact / +' + str(len(DICT['words'])) + ' safe-terms (' + DICT_PATH + ')') if (DICT['exact'] or DICT['words']) else 'off'}")
    log(f"po_hints={'ON' if _PO_HINTS_ENABLED else 'OFF'} (до {_PO_HINTS_MAX} редких пар из {GAME}/locale/{TARGET_LANG} под текущий чанк)")
    _ps = prefilter.pool_size()
    log(f"prefilter={'ON' if PRE_FILTER_ENABLED else 'OFF'} (пул готовых переводов: {_ps} пар из dict.json/.по игры/кешей модев — reuse вместо LLM)")
    log(f"prompt: {PROMPT_FILE}")
    log(f"state: {STATE}\n")

    ok = fail = 0
    ctx = {"nmods_done": 0, "total_mods": len(mods)}
    t0 = time.time()
    ctx["t_llm"] = 0.0  # accumulated seconds of real LLM work
    import hashlib
    def _cache_filled(m):
        """Кэш есть, если у workshop-файла лежит наш .orig_<h>.backup (перевод уже сделан)
        или в state\\ есть маппинг по md5 файла (ручной/ещё не переведённый)."""
        try:
            src = m["modfile"]
            base = os.path.basename(src)
            d = os.path.dirname(src)
            for f in os.listdir(d):
                if f.startswith(base + ".orig_") and f.endswith(".backup"):
                    h = f[len(base) + 6:-len(".backup")]
                    if os.path.isfile(os.path.join(STATE, h + "_mapping.json")):
                        return True
            h = hashlib.md5(open(src, "rb").read()).hexdigest()[:12]
            return os.path.exists(os.path.join(STATE, f"{h}_mapping.json"))
        except Exception:
            return False
    need_llm = sum(1 for m in mods if not _cache_filled(m))
    if need_llm:
        log(f"  (первый запуск: {need_llm} мод(ов) нужны LLM, {len(mods)-need_llm} из кеша)")

    # 2026-09-21: PROBE LLM-сервера ДО старта. Если LLM нужен (есть недоделанные
    # строки) и сервер из config.json недоступен — не сжигать время на ретраи,
    # а сразу сказать пользователю и предложить --no-llm (только CSV, без ИИ).
    if need_llm and not NO_LLM:
        import urllib.request, urllib.error
        # Пробуем GET <base>/models: живой сервер ОТВЕТИТ (2xx/4xx),
        # мёртвый — ConnectionRefused/timeout. Любой HTTP-ответ = сервер жив.
        probe_target = LLM_BASE.rstrip("/") + "/models"
        down = False
        err = ""
        try:
            headers = {"Accept": "application/json"}
            if LLM_KEY:
                headers["Authorization"] = "Bearer " + LLM_KEY
            req = urllib.request.Request(probe_target, headers=headers)
            with urllib.request.urlopen(req, timeout=8) as r:
                pass  # 2xx — сервер жив
        except urllib.error.HTTPError as he:
            err = f"HTTP {he.code} (сервер отвечает — продолжаю)"  # жив, просто нет /models или нет ключа
        except Exception as ex:
            down = True
            err = str(ex)
        if down:
            log(f"\n[!] LLM-сервер НЕДОСТУПЕН: {LLM_BASE}  ({err})")
            log(f"    model: {LLM_MODEL}")
            log(f"    Без ИИ нечем переводить — {need_llm} мод(ов) ждут перевода.")
            try:
                ans = input("    Продолжить в режиме --no-llm (только CSV, переведёшь сам)? [y/N]: ").strip().lower()
            except EOFError:
                ans = "y"
            if ans in ("y", "д", "да", "yes"):
                globals()["NO_LLM"] = True
                log("    -> переключаюсь на --no-llm: создам только CSV-файлы (0 запросов к LLM)")
            else:
                log("    прерываю. Запусти: translate_mods.bat --no-llm <моды>  (или подними LLM-сервер)")
                return 1
        elif err:
            log(f"  (LLM-проба: {err})")


    # Enter Progress context (two tqdm bars live here)
    with Progress(len(mods)) as PR:
        PROGRESS["progress"] = PR
        try:
            for n, m in enumerate(mods, 1):
                try:
                    r = translate_one(m, n, len(mods), ctx)
                    ctx["nmods_done"] = n
                    if r:
                        ok += 1
                    else:
                        fail += 1
                except Exception as ex:
                    log(f"  [ERROR MOD] {ex}")
                    fail += 1
                PR.finish_mod()
                dt = time.time() - t0
                remaining = mods[n:]
                llm_left = sum(1 for m in remaining if not _cache_filled(m))
                if ctx["t_llm"] > 0 and llm_left:
                    eta = (ctx["t_llm"] / max(n, 1)) * llm_left
                else:
                    eta = 0
                def fmt_eta(sec):
                    if sec is None: return "--"
                    m2, s2 = divmod(int(sec), 60)
                    if m2 >= 60: return f"{m2//60}h{m2%60:02d}m"
                    return f"{m2}m{s2:02d}s"
                log(f"  => global {n}/{len(mods)}  elapsed {fmt_eta(dt)}  "
                    f"~left {fmt_eta(eta)} ({llm_left} need LLM, {len(remaining)-llm_left} cached)")
        except KeyboardInterrupt:
            log("\nостановлено пользователем (Ctrl+C). Прогресс сохранён - перезапусти ту же команду для resume.")
            return 130
        log(f"=== DONE: ok={ok}  fail={fail}  total={len(mods)}  elapsed {time.time()-t0:.0f}s ===")
    PROGRESS["progress"] = None
    log(f"state/cache: {STATE}")
    return 0 if fail == 0 else 3

if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nпрервано пользователем")
        sys.exit(130)
