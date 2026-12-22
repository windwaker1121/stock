#!/usr/bin/env python3
"""stock_env: 從 .env 檔與環境變數安全載入設定（僅用 Python 3.7+ 標準函式庫）。

設計重點
--------
* 不使用 eval / exec / source / subprocess / shell，不展開 ``$``，不做任何插值。
* 行程環境變數（process env）優先；即使值為空字串也視為「明確設定」，不會被 .env 覆蓋。
* 錯誤訊息只包含檔案路徑、行號與變數名稱，絕不包含值。
* 不依目前工作目錄（cwd）往上搜尋 .env。

.env 檔案尋找順序（``load_env(path=None)``）
1. 呼叫端傳入的 ``path``（必須存在）。
2. 環境變數 ``STOCK_ENV_FILE``（有設定就必須存在；空字串視為錯誤）。
3. 本模組同目錄的 ``.env``（不存在時忽略，直接使用環境變數）。
"""

import configparser
import os
import re
import runpy
import sys
import threading
from pathlib import Path

__all__ = [
    "ENV_FILE_VAR",
    "EnvFileError",
    "parse_env",
    "dump_env",
    "load_env",
    "required",
    "optional",
    "reset_env_cache",
    "broker_config",
    "main",
]

ENV_FILE_VAR = "STOCK_ENV_FILE"
MODULE_DIR = Path(__file__).resolve().parent
DEFAULT_ENV_PATH = MODULE_DIR / ".env"

# (環境變數, ConfigParser section, option)
BROKER_VARS = (
    ("BROKER_ENTRY", "Core", "Entry"),
    ("BROKER_CERT_PATH", "Cert", "Path"),
    ("BROKER_API_KEY", "Api", "Key"),
    ("BROKER_API_SECRET", "Api", "Secret"),
    ("BROKER_ACCOUNT", "User", "Account"),
)

_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_LINE_RE = re.compile(r"(?:export[ \t]+)?([A-Za-z_][A-Za-z0-9_]*)[ \t]*=(.*)\Z", re.DOTALL)
_DOUBLE_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", "\\": "\\", '"': '"'}

_lock = threading.RLock()
_loaded_source = None  # 上次自動載入時的來源識別；None 表示尚未載入
_applied = {}  # 由本模組寫入 os.environ 的 {key: value}，供切換來源/重設時移除


class EnvFileError(ValueError):
    """.env 格式或檔案錯誤。訊息只含路徑、行號、變數名稱，不含值。"""


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------

def _scan_single(s, lineno, key):
    """s[0] == "'"。回傳 (value, 結束索引)。只支援 \\\\ 與 \\' 兩種跳脫，其餘字面。"""
    out = []
    i = 1
    n = len(s)
    while i < n:
        c = s[i]
        if c == "\\" and i + 1 < n and s[i + 1] in "\\'":
            out.append(s[i + 1])
            i += 2
            continue
        if c == "'":
            return "".join(out), i + 1
        out.append(c)
        i += 1
    raise EnvFileError("line %d: unterminated single-quoted value for %s" % (lineno, key))


def _scan_double(s, lineno, key):
    """s[0] == '"'。支援 JSON 風格 \\n \\r \\t \\\\ \\"；其他跳脫為錯誤。"""
    out = []
    i = 1
    n = len(s)
    while i < n:
        c = s[i]
        if c == "\\":
            if i + 1 >= n:
                break
            nxt = s[i + 1]
            if nxt not in _DOUBLE_ESCAPES:
                raise EnvFileError(
                    "line %d: unsupported escape in double-quoted value for %s" % (lineno, key)
                )
            out.append(_DOUBLE_ESCAPES[nxt])
            i += 2
            continue
        if c == '"':
            return "".join(out), i + 1
        out.append(c)
        i += 1
    raise EnvFileError("line %d: unterminated double-quoted value for %s" % (lineno, key))


def _unquoted(raw):
    """未加引號的值：只有「空白後的 #」才是註解，值中間的 # 保留。"""
    for i, c in enumerate(raw):
        if c == "#" and i > 0 and raw[i - 1] in " \t":
            raw = raw[:i]
            break
    return raw.strip(" \t")


def _parse_value(raw, lineno, key):
    rest = raw.lstrip(" \t")
    if rest[:1] == "'":
        value, end = _scan_single(rest, lineno, key)
    elif rest[:1] == '"':
        value, end = _scan_double(rest, lineno, key)
    else:
        return _unquoted(raw)
    trailing = rest[end:].lstrip(" \t")
    if trailing and not trailing.startswith("#"):
        raise EnvFileError(
            "line %d: unexpected characters after quoted value for %s" % (lineno, key)
        )
    return value


def parse_env(text):
    """解析 .env 文字並回傳 dict。不執行、不插值、不展開任何內容。

    支援：``KEY=VALUE``、``export KEY=VALUE``、空行、``#`` 註解行、CRLF、UTF-8 BOM。
    不支援多行值（未閉合引號即報錯）。重複 key、無效行、NUL 皆報錯。
    """
    if not isinstance(text, str):
        raise TypeError("parse_env() expects str")
    if text.startswith("﻿"):
        text = text[1:]
    result = {}
    for lineno, line in enumerate(text.split("\n"), 1):
        if line.endswith("\r"):
            line = line[:-1]
        if "\x00" in line:
            raise EnvFileError("line %d: NUL character is not allowed" % lineno)
        if "\r" in line:
            raise EnvFileError("line %d: stray carriage return is not allowed" % lineno)
        stripped = line.strip(" \t")
        if not stripped or stripped.startswith("#"):
            continue
        m = _LINE_RE.match(stripped)
        if not m:
            raise EnvFileError("line %d: invalid line (expected KEY=VALUE)" % lineno)
        key, raw = m.group(1), m.group(2)
        if key in result:
            raise EnvFileError("line %d: duplicate key %s" % (lineno, key))
        result[key] = _parse_value(raw, lineno, key)
    return result


def dump_env(mapping):
    """輸出單引號 .env 文字，與本模組 parse_env 及 Docker Compose .env 相容。

    單引號內 ``'`` 輸出為 ``\\'``；``$`` 與 ``#`` 保持字面。
    為避免不同解析器對反斜線的歧義，以下值會被拒絕（請改用外部檔案）：
    含換行/CR/NUL、含連續 ``\\\\``、含 ``\\'``、以 ``\\`` 結尾。
    """
    lines = []
    for key, value in mapping.items():
        if not isinstance(key, str) or not _KEY_RE.match(key):
            raise ValueError("invalid env key name")
        if not isinstance(value, str):
            raise TypeError("value for %s must be str" % key)
        if "\n" in value or "\r" in value or "\x00" in value:
            raise ValueError(
                "value for %s contains newline/NUL; multi-line secrets are unsupported, "
                "store them in an external file" % key
            )
        if "\\\\" in value or "\\'" in value or value.endswith("\\"):
            raise ValueError(
                "value for %s has an ambiguous backslash sequence; store it in an external file"
                % key
            )
        lines.append("%s='%s'\n" % (key, value.replace("'", "\\'")))
    return "".join(lines)


# ---------------------------------------------------------------------------
# 載入
# ---------------------------------------------------------------------------

def _read_env_file(path):
    try:
        with open(str(path), "r", encoding="utf-8", newline="") as fh:
            text = fh.read()
    except UnicodeDecodeError:
        raise EnvFileError("%s: file is not valid UTF-8" % path) from None
    try:
        return parse_env(text)
    except EnvFileError as exc:
        raise EnvFileError("%s: %s" % (path, exc)) from None


def _resolve_path(path, environ):
    """回傳 (Path, must_exist)。"""
    if path is not None:
        return Path(path), True
    explicit = environ.get(ENV_FILE_VAR)
    if explicit is not None:
        if explicit == "":
            raise EnvFileError("%s is set but empty" % ENV_FILE_VAR)
        return Path(explicit), True
    return Path(DEFAULT_ENV_PATH), False


def _source_key(environ):
    explicit = environ.get(ENV_FILE_VAR)
    if explicit is not None:
        return ("explicit", explicit)
    return ("default", str(DEFAULT_ENV_PATH))


def _unapply():
    """移除先前由本模組寫入、且尚未被他人改動的環境變數。"""
    for key, value in list(_applied.items()):
        if os.environ.get(key) == value:
            del os.environ[key]
    _applied.clear()


def load_env(path=None, environ=None):
    """載入 .env 到 environ（預設 os.environ），已存在的 key（含空值）一律不覆蓋。

    回傳實際寫入的 key 名稱 tuple（不含值）。
    """
    global _loaded_source
    target = os.environ if environ is None else environ
    with _lock:
        file_path, must_exist = _resolve_path(path, target)
        try:
            values = _read_env_file(file_path)
        except FileNotFoundError:
            if must_exist:
                raise EnvFileError("env file not found: %s" % file_path) from None
            values = {}
        applied = []
        for key, value in values.items():
            if key not in target:
                target[key] = value
                applied.append(key)
        if target is os.environ:
            for key in applied:
                _applied[key] = os.environ[key]
            _loaded_source = _source_key(os.environ)
        return tuple(applied)


def _ensure_loaded():
    """每個來源只載入一次；STOCK_ENV_FILE 改變時先移除舊檔寫入的值再重新載入。"""
    global _loaded_source
    with _lock:
        key = _source_key(os.environ)
        if _loaded_source == key:
            return
        if _loaded_source is not None:
            _unapply()
            _loaded_source = None
        load_env()


def reset_env_cache():
    """清除載入狀態並移除本模組寫入 os.environ 的值（測試隔離用）。"""
    global _loaded_source
    with _lock:
        _unapply()
        _loaded_source = None


def _check_name(name):
    if not isinstance(name, str) or not _KEY_RE.match(name):
        raise ValueError("invalid environment variable name")


def required(name):
    """取得必要設定；缺少或為空時 RuntimeError（訊息只含變數名稱）。"""
    _check_name(name)
    _ensure_loaded()
    value = os.environ.get(name)
    if value is None or value == "":
        raise RuntimeError("required environment variable %s is missing or empty" % name)
    return value


def optional(name, default=""):
    """取得選用設定；未設定時回傳 default（明確設定為空字串則回傳空字串）。"""
    _check_name(name)
    _ensure_loaded()
    return os.environ.get(name, default)



def postgres_kwargs():
    """Pass credentials as driver keyword arguments, never interpolate a DSN."""
    password = required("POSTGRES_PASSWORD")
    try:
        port = int(required("POSTGRES_PORT"))
    except ValueError:
        raise RuntimeError("POSTGRES_PORT must be an integer") from None
    if not 1 <= port <= 65535:
        raise RuntimeError("POSTGRES_PORT must be between 1 and 65535")
    return dict(host=required("POSTGRES_HOST"), port=port,
                dbname=required("POSTGRES_DB"), user=required("POSTGRES_USER"),
                password=password, sslmode=optional("POSTGRES_SSLMODE", "prefer"),
                connect_timeout=10)

# ---------------------------------------------------------------------------
# 券商設定
# ---------------------------------------------------------------------------

def broker_config(config=None):
    """以環境變數填入記憶體中的 ConfigParser，不寫入磁碟。

    必須使用 ``ConfigParser(interpolation=None)`` 或 ``RawConfigParser``，
    避免密碼中的 ``%`` 被當成插值語法。config 為 None 時自動建立。
    """
    if config is None:
        config = configparser.ConfigParser(interpolation=None)
    elif not isinstance(config, configparser.RawConfigParser) or type(
        getattr(config, "_interpolation", None)
    ) is not configparser.Interpolation:
        raise TypeError(
            "broker_config() requires ConfigParser(interpolation=None) or RawConfigParser"
        )
    _ensure_loaded()
    missing = [var for var, _s, _o in BROKER_VARS if not os.environ.get(var)]
    if missing:
        raise RuntimeError(
            "required environment variables missing or empty: %s" % ", ".join(missing)
        )
    for var, section, option in BROKER_VARS:
        if not config.has_section(section):
            config.add_section(section)
        config.set(section, option, os.environ[var])
    return config


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

USAGE = "usage: python stock_env.py [--env-file FILE] --run SCRIPT [args...]"


class _UsageError(Exception):
    pass


def _parse_cli(argv):
    env_file = None
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in ("-h", "--help"):
            return None
        if arg == "--env-file":
            if i + 1 >= len(argv):
                raise _UsageError("--env-file requires a value")
            env_file = argv[i + 1]
            i += 2
            continue
        if arg.startswith("--env-file="):
            env_file = arg[len("--env-file="):]
            i += 1
            continue
        if arg == "--run":
            if i + 1 >= len(argv):
                raise _UsageError("--run requires a script path")
            return env_file, argv[i + 1], list(argv[i + 2:])
        raise _UsageError("unexpected argument at position %d" % (i + 1))
    raise _UsageError("--run SCRIPT is required")


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:]
    try:
        parsed = _parse_cli(argv)
    except _UsageError as exc:
        print("stock_env: %s" % exc, file=sys.stderr)
        print(USAGE, file=sys.stderr)
        return 2
    if parsed is None:
        print(USAGE)
        return 0
    env_file, script, script_args = parsed

    if env_file is not None:
        if env_file == "":
            print("stock_env: --env-file must not be empty", file=sys.stderr)
            return 2
        os.environ[ENV_FILE_VAR] = os.path.abspath(env_file)
    try:
        reset_env_cache()
        _ensure_loaded()
    except (EnvFileError, OSError) as exc:
        print("stock_env: %s" % exc, file=sys.stderr)
        return 2

    script_path = os.path.abspath(script)
    if not os.path.isfile(script_path):
        print("stock_env: script not found: %s" % script_path, file=sys.stderr)
        return 2
    script_dir = os.path.dirname(script_path)
    module_dir = str(MODULE_DIR)
    for entry in (script_dir, module_dir):
        while entry in sys.path:
            sys.path.remove(entry)
    sys.path.insert(0, module_dir)
    if script_dir != module_dir:
        sys.path.insert(0, script_dir)

    sys.argv = [script_path] + script_args
    runpy.run_path(script_path, run_name="__main__")
    return 0


if __name__ == "__main__":
    # 讓被執行的腳本 `import stock_env` 取得同一個模組實例（共用載入狀態）。
    sys.modules.setdefault("stock_env", sys.modules[__name__])
    raise SystemExit(main())
