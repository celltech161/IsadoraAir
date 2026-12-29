"""May this text go into the unencrypted part of a backup? Decided by contents, never by a file's name.

The answer is yes only for what is recognized as harmless. Anything else is for the encrypted part. That a harmless
file is sealed now and then costs one step in a restore; the opposite cannot be undone. Comments and descriptions,
which do nothing, are left out of the plain copy when in doubt, so that they do not cost a unit. Standard library only."""
import datetime, json, re, shlex

# Variables of units and crontabs whose values are known to be harmless.
SAFE_VARIABLES = {"PATH", "HOME", "SHELL", "LANG", "LC_ALL", "TZ", "MAILTO", "PYTHONUNBUFFERED", "PYTHONDONTWRITEBYTECODE", "ISADORAAIR_DIR",
                  "ISA_ROOT", "RECOVERY_PAYLOAD_ROOT", "BACKUP_RECOVERY_AGE_RECIPIENT", "BACKUP_RECOVERY_AGE_RECIPIENT_FILE",
                  "TRACK_ANALYSIS_BACKEND", "JACK_NO_AUDIO_RESERVATION", "DJANGO_SETTINGS_MODULE", "XDG_RUNTIME_DIR"}
SECRET_WORD = re.compile(r"pass|pwd|\bpw\b|\bpin\b|secret|token|credential|\bcreds?\b|(api|access|private|signing|encryption|shared|stream)[ _-]?key|"
                         r"\bkey\b\s*[:=]|auth(?!or)|bearer|cookie|session|log[ _-]?in\b|signature|-----BEGIN|AGE-SECRET", re.I)
PATH = re.compile(r"[-+!@:|]*/[\w./@%:+,-]*\Z")
ADDRESS = re.compile(r"\w+://[^\s]*[@?]|[^\s/:]+:[^\s/@]+@")          # a login or a query in an address
RANDOM = re.compile(r"(?=[A-Za-z_+/=-]*\d)(?=[\d_+/=-]*[A-Za-z])[A-Za-z0-9_+/=-]{20,}")
WORD = re.compile(r"[a-z][a-z_.]*\.wsgi:application\Z|(\d{1,3}\.){3}\d{1,3}:\d{1,5}\Z|[a-z]+([_.@-]+[a-z]+)*\Z|\d{1,6}[a-z%]{0,3}\Z|\d+(\.\d+){1,3}\Z|%[a-zA-Z]\Z|\$\{?[A-Z_]+\}?\Z")
FLAG = re.compile(r"--?[A-Za-z][\w-]*\Z")
ODD = re.compile(r"[^\W\d_]\d+[^\W\d_]|\d[^\W\d_]+\d|[a-z][A-Z]\w*\d|\d\w*[a-z][A-Z]")      # letters and digits mixed as in a made-up word
SETTING = re.compile(r"(-?/[\w.@%+-]+(/[\w.@%+-]*)*)(:/[\w./@%+-]*)*\Z|age1[a-z0-9]{20,}\Z|[A-Za-z_]{1,12}([./-][A-Za-z_]{1,16})*\Z|\d{0,6}\Z|[a-z]+@[a-z.]+\Z|[a-z]+_[A-Z]+\.UTF-8\Z")
INTERPRETER = re.compile(r"(ba|da|z|k)?sh|python[\d.]*|perl|ruby|node|env|curl|wget|sshpass|mysql|psql|lftp|ftp|smbclient")


def _harmless_text(text):
    """Free text: comments, descriptions, values. Names of files may contain any word."""
    rest = " ".join(t for t in text.split() if not PATH.match(t.strip("\"'(),;")))
    return not (SECRET_WORD.search(rest) or ADDRESS.search(text) or RANDOM.search(rest))


def _harmless_remark(text):
    """Comments and descriptions do nothing, so less is enough to leave one out."""
    return _harmless_text(text) and not any(ODD.search(t) for t in text.split() if not PATH.match(t.strip("\"'(),;")))


def _known_setting(item):
    name, _, value = item.partition("=")
    if name == "TRACK_ANALYSIS_BACKEND":
        return bool(re.fullmatch(r"[a-z0-9_]{1,24}", value))        # one of IsadoraAir's own words
    return name in SAFE_VARIABLES and bool(SETTING.match(value)) and not (SECRET_WORD.search(value) and value[:1] not in "/-")


def command(line):
    try:
        parts = shlex.split(line)
    except ValueError:
        return False
    if not parts or not _harmless_text(line):
        return False
    inline = any(INTERPRETER.fullmatch(p.lstrip("-+!@:|").rsplit("/", 1)[-1]) for p in parts)
    before = ""
    for part in parts:
        name, equals, value = part.partition("=")
        if equals and _known_setting(part):
            pass
        elif PATH.match(part):
            pass
        elif FLAG.match(name):
            if inline and name in ("-c", "-e") or equals and not (PATH.match(value) or WORD.match(value)):
                return False                              # a program in an argument, or a value nobody knows
        elif not WORD.match(part) or (len(before) == 2 and before[0] == "-"):
            return False                                  # "-p hunter": what a one-letter option takes is not known
        before = part
    return True


def unit(text):
    """The text of a unit file as it may be stored, or None. Only comments and descriptions can be missing from it."""
    kept = []
    for line in re.sub(r"\\\n", " ", text).splitlines():
        bare = line.strip()
        if not bare or re.fullmatch(r"\[[A-Za-z]+\]", bare):
            kept.append(line); continue
        key, equals, value = bare.partition("=")
        key, value = key.strip(), value.strip()
        if bare[0] in "#;" or key == "Description":
            if _harmless_remark(bare):
                kept.append(line)
            continue
        if not equals or not re.fullmatch(r"[A-Z][A-Za-z0-9]*", key) or SECRET_WORD.search(key) or key.startswith("StandardInput"):
            return None
        if key == "Environment":
            try:
                known = all(map(_known_setting, shlex.split(value)))
            except ValueError:
                return None
            if not known:
                return None
        elif key.startswith("Exec"):
            if value and not command(value):
                return None
        elif not _harmless_text(value):
            return None
        kept.append(line)
    same = re.sub(r"\\\n", " ", text).splitlines() == kept
    return text if same else "\n".join(kept) + "\n"


def crontab(text):
    """The same for a crontab."""
    kept = []
    for line in text.splitlines():
        bare = line.strip()
        if not bare or bare[0] == "#":
            if _harmless_remark(bare):
                kept.append(line)
            continue
        setting = re.match(r"([A-Za-z_]\w*)\s*=\s*(.*)", bare)
        if setting:
            if not _known_setting(f"{setting[1]}={setting[2].strip(chr(34))}"):
                return None
            kept.append(line); continue
        fields = bare.split(None, 1 if bare[0] == "@" else 5)
        if len(fields) != (2 if bare[0] == "@" else 6):
            return None
        # Redirections and "a && b" are the usual shell of a crontab; each command is judged alone.
        for part in re.split(r"&&|\|\||[;|]", re.sub(r"\d?>>?\s*(&\d|/[\w./-]+)", " ", fields[-1])):
            words = part.split()
            while words and _known_setting(words[0]):
                words.pop(0)
            if not command(" ".join(words)):
                return None
        kept.append(line)
    return text if kept == text.splitlines() else "\n".join(kept) + "\n"


NUMBER = re.compile(r"[0-9]{1,6}")
DATE = re.compile(r"20\d\d-?\d\d-?\d\d(T\d\d:\d\d(:\d\d(\.\d{1,6})?)?(Z|[+-]\d\d:\d\d)?)?", re.A)
EPISODE_FIELDS = {"last_episode", "last_published_episode", "sequence_high"}


def _episode(value):
    """An episode's number, or the date that serves as one."""
    if isinstance(value, str):
        return bool(NUMBER.fullmatch(value)) or _date(value)
    return type(value) is int and 0 <= value < 10 ** 6


def _date(value):
    if not isinstance(value, str) or not DATE.fullmatch(value):
        return False
    try:
        return bool(datetime.datetime.fromisoformat(value))
    except ValueError:
        return False


def _once(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("a name twice: only the last would be looked at")
    return fields


def history(text):
    """JSON of a companion that says which episode was fetched last, and when each was. This is the whole of what it may
    hold: every field is known, every value a number or a date. An address, a file name or a title may hold anything, so
    a history with one is not stored in plain, however harmless it looks."""
    try:
        found = json.loads(text, object_pairs_hook=_once)
    except (ValueError, RecursionError):
        return False
    if not isinstance(found, dict):
        return False
    for name, value in found.items():
        if name == "history":
            if not isinstance(value, dict) or not all(_episode(k) and _date(v) for k, v in value.items()):
                return False
        elif name not in EPISODE_FIELDS or not (value is None or _episode(value)):
            return False
    return True
