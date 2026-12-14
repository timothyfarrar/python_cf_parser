"""
Infer the HTTP API a server-rendered ColdFusion page would become.

A .cfm page usually does three jobs in one request: read URL and form
input, load or save data, and render HTML. This module keeps the first two
and proposes the endpoints a JavaScript app would call instead.

    python cf_api.py page.cfm
    python cf_api.py page.cfm --stdout
    python cf_api.py page.cfm --json
"""

import json
import os
import re
import sys
from pathlib import Path

from cf_parser import extract_cf_attributes
from cf_sql import summarize_sql_block


_SUBMIT_GUARD = re.compile(
    r"cgi\s*\.\s*request_method|"
    r"\bform\s*\.\s*(submit|save|savebtn|button|btn|fieldnames)\b|"
    r"(?:isDefined|structKeyExists)\s*\(\s*['\"]form\.(submit|save|button|fieldnames)|"
    r"(?:isDefined|structKeyExists)\s*\(\s*form\s*,\s*['\"](submit|save|button|fieldnames)",
    re.I,
)
_SCOPE_REF = re.compile(
    r"\b(url|form)(?:\.|\[\s*['\"])([A-Za-z_][A-Za-z0-9_]*)",
    re.I,
)
_FILE_PREFIX = re.compile(
    r"^(?:edit|view|list|show|add|new|save|update|delete|get)(?=$|_|[A-Z])",
    re.I,
)
_MODE_PARAMS = {"action", "mode", "cmd", "op", "do", "submit", "button", "btn", "search", "save"}
_DISPATCHERS = {
    "action", "mode", "cmd", "op", "do", "event", "command", "task",
    "func", "method", "operation", "act",
}
_WRITE_ACTIONS = {
    "delete": "DELETE",
    "remove": "DELETE",
    "destroy": "DELETE",
    "purge": "DELETE",
    "update": "PUT",
    "save": "SAVE",
    "add": "POST",
    "create": "POST",
    "insert": "POST",
    "new": "POST",
    "copy": "POST",
    "clone": "POST",
}
_CMP_OP = r"(?:==|(?:\beq\b|\bequal\b|\bis\b(?!\s+not)))"
_SKIP_INPUT_TYPES = {"submit", "button", "image", "reset"}
_PAIRED = {"cfquery", "cffunction", "cfscript"}
_SQL_TYPES = {
    "cf_sql_integer": "integer",
    "cf_sql_bigint": "integer",
    "cf_sql_smallint": "integer",
    "cf_sql_tinyint": "integer",
    "cf_sql_bit": "boolean",
    "cf_sql_varchar": "string",
    "cf_sql_char": "string",
    "cf_sql_longvarchar": "string",
    "cf_sql_clob": "string",
    "cf_sql_date": "date",
    "cf_sql_timestamp": "datetime",
    "cf_sql_time": "time",
    "cf_sql_decimal": "number",
    "cf_sql_numeric": "number",
    "cf_sql_float": "number",
    "cf_sql_double": "number",
    "cf_sql_money": "number",
    "numeric": "number",
    "integer": "integer",
    "string": "string",
    "boolean": "boolean",
    "date": "date",
}
_READ_WORDS = {"get", "list", "fetch", "find", "load", "read", "search", "select"}
_SKIP_CALLS = {
    "isdefined", "structkeyexists", "structkeyarray", "structkeylist", "len",
    "arraylen", "listlen", "queryexecute", "createobject", "new", "listfind",
    "listfindnocase", "listcontains", "listcontainsnocase", "refind",
    "refindnocase", "find", "findnocase", "trim", "ltrim", "rtrim", "val",
    "iif", "evaluate", "writeoutput", "writedump", "setvariable", "getvariable",
    "structnew", "arraynew", "arrayappend", "listappend", "dateformat",
    "timeformat", "now", "replace", "replacenocase", "rereplace", "left",
    "right", "mid", "ucase", "lcase", "hash", "if", "while", "for", "switch",
    "function", "return", "elseif",
}
_CREATE_WORDS = {"create", "add", "insert", "new"}
_UPDATE_WORDS = {"update", "edit", "set"}
_DELETE_WORDS = {"delete", "remove", "destroy"}


def _scan_tag_end(text, i):
    j = i + 1
    n = len(text)
    quote = None
    paren = 0
    while j < n:
        ch = text[j]
        if quote:
            if ch == quote:
                if j + 1 < n and text[j + 1] == quote:
                    j += 2
                    continue
                quote = None
            j += 1
            continue
        if ch in ("'", '"'):
            quote = ch
        elif ch == "(":
            paren += 1
        elif ch == ")":
            paren = max(0, paren - 1)
        elif ch == ">" and paren == 0:
            return j + 1
        j += 1
    return n


def _find_close(text, i, name):
    depth = 1
    rx = re.compile(rf"<(/?){re.escape(name)}\b", re.I)
    n = len(text)
    while i < n:
        match = rx.search(text, i)
        if not match:
            return None, None
        if match.group(1):
            depth -= 1
            end = _scan_tag_end(text, match.start())
            if depth == 0:
                return match.start(), end
            i = end
        else:
            depth += 1
            i = _scan_tag_end(text, match.start())
    return None, None


def _walk(content):
    """Yield structural tags in source order. Query and function bodies are not walked again."""
    rx = re.compile(r"<(/?)([A-Za-z_][\w:]*)\b", re.I)
    i = 0
    n = len(content)
    while i < n:
        if content.startswith("<!---", i):
            end = content.find("--->", i + 5)
            i = end + 4 if end != -1 else n
            continue
        if content.startswith("<!--", i):
            end = content.find("-->", i + 4)
            i = end + 3 if end != -1 else n
            continue
        match = rx.search(content, i)
        if not match:
            break
        is_close = bool(match.group(1))
        name = match.group(2).lower()
        interesting = name.startswith("cf") or name in {
            "form", "input", "select", "textarea",
        }
        if not interesting:
            i = match.end()
            continue
        end = _scan_tag_end(content, match.start())
        raw = content[match.start():end]
        body = ""
        if not is_close and name in _PAIRED:
            body_start = end
            close_at, close_end = _find_close(content, end, name)
            if close_at is not None:
                body = content[body_start:close_at]
                end = close_end
        attrs = {} if is_close or name == "cfelse" else extract_cf_attributes(raw)
        yield {
            "close": is_close,
            "name": name,
            "raw": raw,
            "attrs": attrs,
            "body": body,
            "pos": match.start(),
            "end": end,
        }
        i = end


def _is_submit_guard(raw):
    text = raw or ""
    if re.search(r"cgi\s*\.\s*request_method", text, re.I):
        return bool(re.search(r"\bpost\b", text, re.I))
    return bool(_SUBMIT_GUARD.search(text))


_BUTTON_WORDS = {"btn", "button"}
_ABBREV = {
    "cncl": "cancel",
    "canc": "cancel",
    "del": "delete",
    "upd": "update",
    "ins": "insert",
    "sv": "save",
    "appr": "approve",
    "rej": "reject",
}


def _name_words(name):
    return [part.lower() for part in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])", name or "")]


def _is_button_name(name):
    words = _name_words(name)
    if any(word in _BUTTON_WORDS for word in words):
        return True
    flat = re.sub(r"[^a-z]", "", (name or "").lower())
    return flat.endswith("btn") or flat.startswith("btn") or flat.endswith("button") or flat.startswith("button")


def _button_slug(name):
    words = [word for word in _name_words(name) if word not in _BUTTON_WORDS | {"cmd", "do", "action"}]
    if not words:
        flat = re.sub(r"(btn|button)", "", (name or "").lower())
        words = [flat] if flat else ["action"]
    return "-".join(_ABBREV.get(word, word) for word in words if word)


def _command_verb(name):
    words = [part.lower() for part in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])", name or "")]
    if words and words[0] in {"btn", "button", "cmd", "do", "action"}:
        words = words[1:]
    if words and words[-1] in {"btn", "button"}:
        words = words[:-1]
    if words and words[0] in _WRITE_ACTIONS:
        return words[0]
    flat = re.sub(r"[^a-z]", "", (name or "").lower())
    flat = re.sub(r"^(btn|button|cmd|do)", "", flat)
    flat = re.sub(r"(btn|button)$", "", flat)
    for verb in sorted(_WRITE_ACTIONS, key=len, reverse=True):
        if flat == verb:
            return verb
    return ""


def _collect_aliases(text):
    aliases = {}
    pattern = re.compile(
        r"(?<![\w.])([A-Za-z_][\w]*)\s*=\s*(url|form)\s*(?:\.|\[\s*['\"])\s*([A-Za-z_][\w]*)",
        re.I,
    )
    for match in pattern.finditer(text or ""):
        local, scope, var = match.group(1), match.group(2).lower(), match.group(3)
        if local.lower() not in {"url", "form"}:
            aliases[local.lower()] = (scope, var)
    return aliases


_READ_ACTION_VALUES = {
    "view", "list", "show", "get", "search", "display", "index",
    "detail", "read", "edit", "preview", "print",
}


def _actions_in_condition(raw, aliases):
    text = raw or ""
    found = []
    seen = set()

    def add(scope, name, value, kind):
        value = (value or "").strip()
        if not value or "#" in value:
            return
        if kind == "equals":
            name_command = bool(_command_verb(name))
            value_command = value.lower() in _WRITE_ACTIONS or bool(_command_verb(value))
            if name_command and not value_command and name.lower() not in _DISPATCHERS:
                kind = "presence"
                value = name
            elif name.lower() not in _DISPATCHERS and not name_command and not value_command:
                return
        elif name.lower() in {"submit", "button", "fieldnames", "search"}:
            return
        elif not _command_verb(name) and not _is_button_name(name):
            return
        key = (scope, name.lower(), value.lower(), kind)
        if key in seen:
            return
        seen.add(key)
        found.append({"scope": scope, "name": name, "value": value, "kind": kind})

    def picked(match, start):
        for group in match.group(start, start + 1, start + 2):
            if group is not None:
                return group
        return ""

    value_pat = r"(?:'([^']*)'|\"([^\"]*)\"|([A-Za-z_][\w]*))"
    scoped = re.compile(
        rf"\b(url|form)\s*(?:\.|\[\s*['\"])\s*([A-Za-z_][\w]*)\]?\s*{_CMP_OP}\s*{value_pat}",
        re.I | re.S,
    )
    for match in scoped.finditer(text):
        add(match.group(1).lower(), match.group(2), picked(match, 3), "equals")
    flipped = re.compile(
        rf"{value_pat}\s*{_CMP_OP}\s*\b(url|form)\s*(?:\.|\[\s*['\"])\s*([A-Za-z_][\w]*)",
        re.I | re.S,
    )
    for match in flipped.finditer(text):
        add(match.group(4).lower(), match.group(5), picked(match, 1), "equals")
    alias_pat = re.compile(
        rf"(?<![\w.])([A-Za-z_][\w]*)\s*{_CMP_OP}\s*{value_pat}",
        re.I | re.S,
    )
    for match in alias_pat.finditer(text):
        local = match.group(1).lower()
        if local not in aliases or local in {"url", "form"}:
            continue
        scope, name = aliases[local]
        add(scope, name, picked(match, 2), "equals")
    presence = re.compile(
        r"(?:isDefined|structKeyExists)\s*\(\s*"
        r"(?:['\"](form|url)\.([A-Za-z_][\w]*)['\"]|(form|url)\s*,\s*['\"]([A-Za-z_][\w]*)['\"])",
        re.I,
    )
    for match in presence.finditer(text):
        scope = (match.group(1) or match.group(3)).lower()
        name = match.group(2) or match.group(4)
        add(scope, name, name, "presence")
    for match in re.finditer(r"\blen\s*\(\s*(url|form)\s*\.\s*([A-Za-z_][\w]*)\s*\)", text, re.I):
        add(match.group(1).lower(), match.group(2), match.group(2), "presence")
    for match in re.finditer(r"\b(url|form)\s*\.\s*([A-Za-z_][\w]*)\b", text, re.I):
        add(match.group(1).lower(), match.group(2), match.group(2), "presence")
    return found


def _field_mentions(raw, aliases):
    """Every url or form field a condition tests, including names that are not save or delete."""
    text = raw or ""
    found = []
    seen = set()
    equals_fields = set()

    def add(scope, name, value, kind):
        value = (value or "").strip()
        if not name or not value or "#" in value:
            return
        if kind == "equals":
            equals_fields.add((scope, name.lower()))
        elif (scope, name.lower()) in equals_fields:
            return
        key = (scope, name.lower(), value.lower(), kind)
        if key in seen:
            return
        seen.add(key)
        found.append({"scope": scope, "name": name, "value": value, "kind": kind})

    def picked(match, start):
        for group in match.group(start, start + 1, start + 2):
            if group is not None:
                return group
        return ""

    value_pat = r"(?:'([^']*)'|\"([^\"]*)\"|([A-Za-z_][\w]*))"
    scoped = re.compile(
        rf"\b(url|form)\s*(?:\.|\[\s*['\"])\s*([A-Za-z_][\w]*)\]?\s*{_CMP_OP}\s*{value_pat}",
        re.I | re.S,
    )
    for match in scoped.finditer(text):
        add(match.group(1).lower(), match.group(2), picked(match, 3), "equals")
    flipped = re.compile(
        rf"{value_pat}\s*{_CMP_OP}\s*\b(url|form)\s*(?:\.|\[\s*['\"])\s*([A-Za-z_][\w]*)",
        re.I | re.S,
    )
    for match in flipped.finditer(text):
        add(match.group(4).lower(), match.group(5), picked(match, 1), "equals")
    alias_pat = re.compile(
        rf"(?<![\w.])([A-Za-z_][\w]*)\s*{_CMP_OP}\s*{value_pat}",
        re.I | re.S,
    )
    for match in alias_pat.finditer(text):
        local = match.group(1).lower()
        if local not in aliases or local in {"url", "form"}:
            continue
        scope, name = aliases[local]
        add(scope, name, picked(match, 2), "equals")
    presence = re.compile(
        r"(?:isDefined|structKeyExists)\s*\(\s*"
        r"(?:['\"](form|url)\.([A-Za-z_][\w]*)['\"]|(form|url)\s*,\s*['\"]([A-Za-z_][\w]*)['\"])",
        re.I,
    )
    for match in presence.finditer(text):
        scope = (match.group(1) or match.group(3)).lower()
        name = match.group(2) or match.group(4)
        add(scope, name, name, "presence")
    for match in re.finditer(
        r"\blen\s*\(\s*(url|form)\s*(?:\.|\[\s*['\"])\s*([A-Za-z_][\w]*)",
        text,
        re.I,
    ):
        add(match.group(1).lower(), match.group(2), match.group(2), "presence")
    for match in re.finditer(
        r"\b(url|form)\s*(?:\.|\[\s*['\"])\s*([A-Za-z_][\w]*)",
        text,
        re.I,
    ):
        add(match.group(1).lower(), match.group(2), match.group(2), "presence")
    return found


def _clip_code(text, limit=30):
    lines = (text or "").strip().splitlines()
    if len(lines) <= limit:
        return "\n".join(lines)
    return "\n".join(lines[:limit]) + "\n..."


def _switch_subject(expr, aliases):
    match = re.search(r"\b(url|form)\s*(?:\.|\[\s*['\"])\s*([A-Za-z_][\w]*)", expr or "", re.I)
    if match:
        scope, name = match.group(1).lower(), match.group(2)
        if name.lower() in _DISPATCHERS or _command_verb(name):
            return scope, name
    match = re.search(r"(?<![\w.])([A-Za-z_][\w]*)", expr or "")
    if match and match.group(1).lower() in aliases:
        return aliases[match.group(1).lower()]
    return None


def _scoped_subject(expr, aliases):
    """Any url or form field a cfswitch is based on."""
    match = re.search(r"\b(url|form)\s*(?:\.|\[\s*['\"])\s*([A-Za-z_][\w]*)", expr or "", re.I)
    if match:
        return match.group(1).lower(), match.group(2)
    match = re.search(r"(?<![\w.])([A-Za-z_][\w]*)", expr or "")
    if match and match.group(1).lower() in aliases:
        return aliases[match.group(1).lower()]
    return None


def _action_method(action, has_id):
    if action.get("kind") == "presence":
        verb = _command_verb(action.get("name", ""))
        if not verb:
            return ""
    else:
        value = (action.get("value") or "").strip()
        low = value.lower()
        verb = low if low in _WRITE_ACTIONS else _command_verb(value)
        if not verb and (action.get("name") or "").lower() in _DISPATCHERS:
            if not value or low in _READ_ACTION_VALUES:
                return ""
            return "POST"
    if not verb or verb not in _WRITE_ACTIONS:
        return ""
    method = _WRITE_ACTIONS[verb]
    if method == "SAVE":
        return "PUT" if has_id else "POST"
    return method


def _one_trigger(action):
    source = "{}.{}".format(action["scope"], action["name"])
    if action.get("kind") == "presence":
        when = "{} is submitted".format(source)
    else:
        when = "{} is {}".format(source, action["value"])
    return {"source": source, "value": action["value"], "when": when}


def _trigger_list(actions):
    found = []
    seen = set()
    for action in actions or []:
        trigger = _one_trigger(action)
        if trigger["when"] in seen:
            continue
        seen.add(trigger["when"])
        found.append(trigger)
    return found


def _trigger_phrase(actions):
    return " or ".join(trigger["when"] for trigger in _trigger_list(actions))


def _with_trigger(summary, actions):
    phrase = _trigger_phrase(actions)
    if not phrase:
        return summary
    text = summary[:-1] if summary.endswith(".") else summary
    if " when " in text:
        text = text.split(" when ")[0]
    return "{} when {}.".format(text, phrase)


def _read_wrapped(text, index, open_ch, close_ch):
    if index >= len(text) or text[index] != open_ch:
        return None, index
    depth = 0
    start = index
    quote = None
    while index < len(text):
        ch = text[index]
        if quote:
            if ch == quote:
                quote = None
            index += 1
            continue
        if ch in ("'", '"'):
            quote = ch
        elif ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return text[start:index + 1], index + 1
        index += 1
    return text[start:], len(text)


def _script_action_blocks(body, aliases):
    blocks = []
    for match in re.finditer(r"\bif\s*\(", body or "", re.I):
        cond, after = _read_wrapped(body, match.end() - 1, "(", ")")
        if not cond:
            continue
        after = _skip_ws(body, after)
        if after >= len(body) or body[after] != "{":
            continue
        block, end = _read_braces(body, after)
        actions = _actions_in_condition(cond, aliases)
        if not actions:
            continue
        inner = block[1:-1] if block.startswith("{") and block.endswith("}") else block
        blocks.append({"start": match.start(), "end": end, "actions": actions, "inner": inner})
    return blocks


def _query_execute_spans(body):
    found = []
    for match in re.finditer(r"queryExecute\s*\(", body or "", re.I):
        sql, index = _read_string(body, match.end())
        if sql is None:
            continue
        index = _skip_ws(body, index)
        params = ""
        if index < len(body) and body[index] == ",":
            params, index = _read_braces(body, index + 1)
        found.append((match.start(), index, _shape_from_script_sql(sql, params)))
    return found


def _kebab(name):
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1-\2", name.strip())
    text = re.sub(r"[_\s.]+", "-", text)
    text = re.sub(r"[^a-zA-Z0-9-]", "", text)
    return text.lower().strip("-")


def _resource_from_table(table):
    if not table:
        return ""
    leaf = table.split(".")[-1].strip("[]")
    return _kebab(leaf)


def _resource_from_file(filename):
    stem = Path(filename).stem
    stripped = _FILE_PREFIX.sub("", stem)
    return _kebab(stripped or stem)


def _is_id_name(name):
    low = (name or "").lower().replace("_", "")
    return low == "id" or low.endswith("id")


def _sql_type(raw):
    return _SQL_TYPES.get((raw or "").lower().strip(), "")


def _split_bind(bind):
    parts = [part for part in (bind or "").split(".") if part]
    if len(parts) >= 2 and parts[0].lower() in ("url", "form", "arguments", "attributes"):
        return parts[0].lower(), parts[-1]
    return "", parts[-1] if parts else ""


def _first_ident(text):
    match = re.match(r"([A-Za-z_@\[][\w.\[\]]*)", text.strip().lstrip("("))
    if not match:
        return ""
    return match.group(1).strip("[]").split(".")[-1]


def _verb_from_name(name):
    match = re.match(
        r"(get|list|fetch|find|load|read|search|create|add|insert|update|edit|save|delete|remove)",
        name or "",
        re.I,
    )
    word = match.group(1).lower() if match else ""
    if word in _READ_WORDS:
        return "GET"
    if word in _DELETE_WORDS:
        return "DELETE"
    if word in _UPDATE_WORDS:
        return "PUT"
    if word in _CREATE_WORDS or word == "save":
        return "POST"
    return ""


def _parse_sql(raw_sql):
    lines, _action = summarize_sql_block(raw_sql or "", "q")
    verbs = []
    tables = []
    columns = []
    set_columns = []
    binds = []
    mode = ""
    for line in lines:
        text = line.strip()
        if not text or text.startswith("IF ") or text.startswith("ELSE") or text == "END IF":
            mode = ""
            continue
        binds.extend(re.findall(r":([A-Za-z_][\w.]*)", text))
        upper = text.upper()
        if upper.startswith("SELECT"):
            verbs.append("SELECT")
            mode = "cols"
            continue
        if upper.startswith("INSERT INTO"):
            verbs.append("INSERT")
            tables.append(_first_ident(text[len("INSERT INTO"):]))
            mode = "cols" if text.endswith("(") else ""
            continue
        if upper.startswith("UPDATE "):
            verbs.append("UPDATE")
            tables.append(_first_ident(text[len("UPDATE "):]))
            mode = ""
            continue
        if upper.startswith("DELETE FROM"):
            verbs.append("DELETE")
            tables.append(_first_ident(text[len("DELETE FROM"):]))
            mode = ""
            continue
        if upper.startswith(("EXEC ", "EXECUTE ")):
            verbs.append("EXEC")
            mode = ""
            continue
        if upper.startswith("FROM "):
            tables.append(_first_ident(text[len("FROM "):]))
            mode = ""
            continue
        if upper == "SET" or upper.startswith("SET "):
            mode = "set"
            if upper != "SET":
                col = re.match(r"SET\s+([A-Za-z_][\w.]*)", text, re.I)
                if col:
                    set_columns.append(col.group(1).split(".")[-1])
            continue
        if upper.startswith((
            "WHERE", "ORDER", "GROUP", "HAVING", "VALUES", "JOIN",
            "LEFT", "RIGHT", "INNER", "FULL", "CROSS", "ON", "UNION", "AND", "OR",
        )):
            mode = ""
            continue
        if text in ("(", ")"):
            if text == ")":
                mode = ""
            continue
        if mode == "cols":
            columns.append(text.rstrip(",").strip())
        elif mode == "set":
            col = re.match(r"([A-Za-z_][\w.]*)\s*=", text)
            if col:
                set_columns.append(col.group(1).split(".")[-1])
    param_types = {}
    for match in re.finditer(r"<cfqueryparam\b([^>]*)/?>", raw_sql or "", re.I | re.S):
        attrs = extract_cf_attributes(match.group(1))
        value = re.sub(r"#([^#]+)#", r"\1", attrs.get("value", "")).strip()
        kind = _sql_type(attrs.get("cfsqltype") or attrs.get("sqltype") or "")
        if value and kind:
            param_types[value.lower()] = kind
            param_types[value.split(".")[-1].lower()] = kind
    raw_binds = re.findall(r"(?<![:\w]):([A-Za-z_][\w.]*)", raw_sql or "")
    raw_binds.extend(
        match.group(1)
        for match in re.finditer(
            r"#\s*((?:url|form|arguments)\.[A-Za-z_][\w.]*)\s*#",
            raw_sql or "",
            re.I,
        )
    )
    return {
        "verb": verbs[0] if verbs else "",
        "table": next((table for table in tables if table), ""),
        "columns": columns,
        "set_columns": set_columns,
        "binds": list(dict.fromkeys(binds + raw_binds)),
        "types": param_types,
    }


def _blank_ranges(content, ranges):
    if not ranges:
        return content
    chars = list(content)
    for start, end in ranges:
        for index in range(max(0, start), min(len(chars), end)):
            chars[index] = " "
    return "".join(chars)


def _remember(inputs, defaults, types, scope, name, default=None, type_name="", prefer_type=False):
    if scope not in ("url", "form") or not name:
        return
    key = (scope, name.lower())
    inputs.setdefault(key, {"scope": scope, "name": name})
    if default is not None and key not in defaults:
        defaults[key] = default
    if type_name and (prefer_type or key not in types):
        types[key] = type_name


def _query_op(shape, attrs, on_submit, source):
    kind = "write" if shape["verb"] in ("INSERT", "UPDATE", "DELETE") else "read"
    return {
        "kind": kind,
        "verb": shape["verb"] or "READ",
        "name": attrs.get("name") or attrs.get("result") or shape["table"] or "query",
        "table": shape["table"],
        "columns": shape["columns"],
        "set_columns": shape["set_columns"],
        "binds": shape["binds"],
        "types": shape["types"],
        "on_submit": on_submit,
        "source": source,
    }


def _note_binds(shape, inputs, defaults, types):
    for bind in shape["binds"]:
        scope, var = _split_bind(bind)
        _remember(
            inputs, defaults, types, scope, var,
            type_name=shape["types"].get(bind.lower(), shape["types"].get(var.lower(), "")),
            prefer_type=True,
        )


def _skip_ws(text, index):
    while index < len(text) and text[index].isspace():
        index += 1
    return index


def _read_string(text, index):
    index = _skip_ws(text, index)
    if index >= len(text) or text[index] not in ("'", '"'):
        return None, index
    quote = text[index]
    index += 1
    buf = []
    while index < len(text):
        if text[index] == quote:
            if index + 1 < len(text) and text[index + 1] == quote:
                buf.append(quote)
                index += 2
                continue
            return "".join(buf), index + 1
        buf.append(text[index])
        index += 1
    return "".join(buf), index


def _read_braces(text, index):
    index = _skip_ws(text, index)
    if index >= len(text) or text[index] != "{":
        return "", index
    depth = 0
    start = index
    quote = None
    while index < len(text):
        ch = text[index]
        if quote:
            if ch == quote:
                quote = None
            index += 1
            continue
        if ch in ("'", '"'):
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:index + 1], index + 1
        index += 1
    return text[start:], len(text)


def _shape_from_script_sql(sql, params):
    shape = _parse_sql(sql)
    mapping = {}
    types = dict(shape["types"])
    for match in re.finditer(r"(\w+)\s*:\s*\{([^{}]*)\}", params or "", re.S):
        name = match.group(1).lower()
        inner = match.group(2)
        value = re.search(r"\bvalue\s*:\s*((?:url|form)\s*\.\s*\w+)", inner, re.I)
        if value:
            mapping[name] = re.sub(r"\s+", "", value.group(1))
        sql_type = re.search(r"cfsqltype\s*:\s*['\"](\w+)['\"]", inner, re.I)
        if sql_type:
            kind = _sql_type(sql_type.group(1))
            if kind:
                types[name] = kind
                if name in mapping:
                    types[mapping[name].lower()] = kind
    skip = {"value", "cfsqltype", "sqltype", "null", "type"}
    for match in re.finditer(r"(\w+)\s*:\s*((?:url|form)\s*\.\s*\w+)", params or "", re.I):
        name = match.group(1).lower()
        if name in skip:
            continue
        mapping.setdefault(name, re.sub(r"\s+", "", match.group(2)))
    remapped = []
    for bind in shape["binds"]:
        scope, _var = _split_bind(bind)
        if not scope and bind.lower() in mapping:
            remapped.append(mapping[bind.lower()])
        else:
            remapped.append(bind)
    remapped.extend(mapping.values())
    shape["binds"] = list(dict.fromkeys(remapped))
    shape["types"] = types
    return shape


def _query_executes(body):
    found = []
    for match in re.finditer(r"queryExecute\s*\(", body or "", re.I):
        sql, index = _read_string(body, match.end())
        if sql is None:
            continue
        index = _skip_ws(body, index)
        params = ""
        if index < len(body) and body[index] == ",":
            params, index = _read_braces(body, index + 1)
        found.append(_shape_from_script_sql(sql, params))
    return found


def _resource_for(op, source_name):
    if op.get("table"):
        got = _resource_from_table(op["table"])
        if got:
            return got
    for key in ("component", "procedure", "method"):
        raw = op.get(key) or ""
        if not raw:
            continue
        leaf = raw.split(".")[-1]
        got = _resource_from_file(leaf) or _kebab(leaf)
        if got:
            return got
    return _resource_from_file(source_name) or "resource"


def _is_row_id(name, resource):
    low = re.sub(r"[^a-z0-9]", "", (name or "").lower())
    res = re.sub(r"[^a-z0-9]", "", (resource or "").lower())
    singular = res[:-1] if res.endswith("s") else res
    return low in {"id", res + "id", singular + "id"}


def _script_branch_review(body, aliases):
    found = []
    for match in re.finditer(r"\bif\s*\(", body or "", re.I):
        cond, after = _read_wrapped(body, match.end() - 1, "(", ")")
        if not cond:
            continue
        after = _skip_ws(body, after)
        if after >= len(body) or body[after] != "{":
            continue
        _block, end = _read_braces(body, after)
        checks = _field_mentions(cond, aliases)
        if not checks:
            continue
        code = _clip_code(body[match.start():end])
        if code:
            found.append({"checks": checks, "code": code})
    return found


def _branch_review(text, aliases):
    """Form and URL branches, including ones that live inside a function."""
    found = []
    stack = []

    def flush(frame, end_pos=None):
        if frame.get("checks") and frame.get("start") is not None and end_pos is not None:
            code = _clip_code(text[frame["start"]:end_pos])
            if code:
                found.append({"checks": list(frame["checks"]), "code": code})
        frame["checks"] = []
        frame["start"] = None

    def close_case(end_pos=None):
        if stack and stack[-1].get("case"):
            flush(stack.pop(), end_pos)

    for event in _walk(text or ""):
        name = event["name"]
        attrs = event["attrs"]
        if name == "cffunction" and not event["close"] and event.get("body"):
            nested = dict(aliases)
            nested.update(_collect_aliases(event["body"]))
            found.extend(_branch_review(event["body"], nested))
            continue
        if name == "cfscript" and not event["close"]:
            found.extend(_script_branch_review(event["body"], aliases))
            continue
        if name == "cfif" and not event["close"]:
            stack.append({
                "checks": _field_mentions(event["raw"], aliases),
                "start": event["pos"],
                "case": False,
            })
            continue
        if name == "cfelseif" and not event["close"]:
            if stack:
                flush(stack[-1], event["pos"])
                stack[-1] = {
                    "checks": _field_mentions(event["raw"], aliases),
                    "start": event["pos"],
                    "case": False,
                }
            continue
        if name == "cfelse" and not event["close"]:
            if stack:
                flush(stack[-1], event["pos"])
                stack[-1]["checks"] = []
                stack[-1]["start"] = None
            continue
        if name == "cfif" and event["close"]:
            if stack:
                flush(stack.pop(), event["end"])
            continue
        if name == "cfswitch" and not event["close"]:
            stack.append({
                "guard": "switch",
                "review_subject": _scoped_subject(attrs.get("expression", ""), aliases),
                "checks": [],
                "start": None,
                "case": False,
            })
            continue
        if name == "cfcase" and not event["close"]:
            close_case(event["pos"])
            review_subject = None
            for frame in reversed(stack):
                if frame.get("guard") == "switch":
                    review_subject = frame.get("review_subject")
                    break
            checks = []
            if review_subject:
                delim = attrs.get("delimiters") or ","
                for value in attrs.get("value", "").split(delim):
                    value = value.strip().strip("'\"")
                    if value and "#" not in value:
                        checks.append({
                            "scope": review_subject[0],
                            "name": review_subject[1],
                            "value": value,
                            "kind": "equals",
                        })
            stack.append({
                "checks": checks,
                "start": event["pos"],
                "case": True,
            })
            continue
        if name == "cfdefaultcase" and not event["close"]:
            close_case(event["pos"])
            continue
        if name in ("cfcase", "cfdefaultcase") and event["close"]:
            close_case(event["end"])
            continue
        if name == "cfswitch" and event["close"]:
            close_case(event["pos"])
            if stack and stack[-1].get("guard") == "switch":
                stack.pop()
            continue
    while stack:
        frame = stack.pop()
        if frame.get("guard") != "switch":
            flush(frame, len(text or ""))
    return found


def analyze_source(content, source_name="page.cfm"):
    content = content.replace("\r\n", "\n").replace("\r", "\n")
    events = list(_walk(content))
    function_ranges = [
        (event["pos"], event["end"])
        for event in events
        if event["name"] == "cffunction" and not event["close"]
    ]
    page_text = _blank_ranges(content, function_ranges)

    inputs = {}
    defaults = {}
    types = {}
    for match in _SCOPE_REF.finditer(page_text):
        _remember(inputs, defaults, types, match.group(1).lower(), match.group(2))

    data_ops = []
    forms = []
    current_form = None
    output_queries = []
    notes = []
    stack = []
    action_only = []
    review = []
    procs = []
    invokes = []
    aliases = _collect_aliases(page_text)

    def _active_actions():
        found = []
        for frame in stack:
            found.extend(frame.get("actions") or [])
        return found

    def _submit_active():
        return any(frame.get("guard") == "submit" for frame in stack)

    def _touch(is_write):
        for frame in reversed(stack):
            if frame.get("branch_actions"):
                frame["has_work"] = True
                if is_write:
                    frame["has_write"] = True
                return

    def _flush_branch(frame, end_pos=None):
        if frame.get("branch_actions") and frame.get("has_work") and not frame.get("has_write"):
            action_only.append(list(frame["branch_actions"]))
        if frame.get("checks") and frame.get("start") is not None and end_pos is not None:
            code = _clip_code(content[frame["start"]:end_pos])
            if code:
                review.append({"checks": list(frame["checks"]), "code": code})
        frame["branch_actions"] = []
        frame["actions"] = []
        frame["checks"] = []
        frame["start"] = None
        frame["has_work"] = False
        frame["has_write"] = False

    def _make_frame(raw, start):
        actions = _actions_in_condition(raw, aliases)
        if actions:
            guard = "action"
        elif _is_submit_guard(raw):
            guard = "submit"
        else:
            guard = "open"
        return {
            "guard": guard,
            "actions": list(actions),
            "branch_actions": list(actions),
            "checks": _field_mentions(raw, aliases),
            "start": start,
            "has_work": False,
            "has_write": False,
            "case": False,
        }

    def _close_case(end_pos=None):
        if stack and stack[-1].get("case"):
            _flush_branch(stack.pop(), end_pos)

    def _record(op):
        op["actions"] = [dict(item) for item in _active_actions()]
        if _submit_active():
            op["on_submit"] = True
        _touch(op.get("kind") == "write")
        data_ops.append(op)

    def _record_script(body):
        blocks = _script_action_blocks(body, aliases)
        for start, _end, shape in _query_execute_spans(body):
            actions = []
            for block in blocks:
                if block["start"] <= start < block["end"]:
                    actions.extend(block["actions"])
            if actions:
                stack.append({
                    "guard": "action",
                    "actions": actions,
                    "branch_actions": [],
                    "has_work": False,
                    "has_write": False,
                    "case": False,
                })
            _record(_query_op(shape, {}, False, "queryExecute"))
            if actions:
                stack.pop()
        for block in blocks:
            has_write = False
            for start, _end, shape in _query_execute_spans(body):
                if block["start"] <= start < block["end"] and shape.get("verb") in ("INSERT", "UPDATE", "DELETE"):
                    has_write = True
            if block["inner"].strip() and not has_write:
                action_only.append(block["actions"])
        for match in re.finditer(r"\bif\s*\(", body or "", re.I):
            cond, after = _read_wrapped(body, match.end() - 1, "(", ")")
            if not cond:
                continue
            after = _skip_ws(body, after)
            if after >= len(body) or body[after] != "{":
                continue
            block, end = _read_braces(body, after)
            checks = _field_mentions(cond, aliases)
            if not checks:
                continue
            code = _clip_code(body[match.start():end])
            if code:
                review.append({"checks": checks, "code": code})
        if body.strip():
            _touch(False)

    for event in events:
        name = event["name"]
        attrs = event["attrs"]
        if name == "cffunction":
            continue
        if any(start <= event["pos"] < end for start, end in function_ranges):
            continue

        if name == "cfif" and not event["close"]:
            stack.append(_make_frame(event["raw"], event["pos"]))
            continue
        if name == "cfelseif" and not event["close"]:
            if stack:
                _flush_branch(stack[-1], event["pos"])
                stack[-1] = _make_frame(event["raw"], event["pos"])
            continue
        if name == "cfelse" and not event["close"]:
            if stack:
                _flush_branch(stack[-1], event["pos"])
                stack[-1]["guard"] = "display"
            continue
        if name == "cfif" and event["close"]:
            if stack:
                _flush_branch(stack.pop(), event["end"])
            continue
        if name == "cfswitch" and not event["close"]:
            stack.append({
                "guard": "switch",
                "actions": [],
                "branch_actions": [],
                "subject": _switch_subject(attrs.get("expression", ""), aliases),
                "review_subject": _scoped_subject(attrs.get("expression", ""), aliases),
                "has_work": False,
                "has_write": False,
                "case": False,
            })
            continue
        if name == "cfcase" and not event["close"]:
            _close_case(event["pos"])
            subject = None
            review_subject = None
            for frame in reversed(stack):
                if frame.get("guard") == "switch":
                    subject = frame.get("subject")
                    review_subject = frame.get("review_subject")
                    break
            actions = []
            checks = []
            delim = attrs.get("delimiters") or ","
            values = [
                value.strip().strip("'\"")
                for value in attrs.get("value", "").split(delim)
                if value.strip().strip("'\"") and "#" not in value
            ]
            if subject:
                for value in values:
                    actions.append({
                        "scope": subject[0],
                        "name": subject[1],
                        "value": value,
                        "kind": "equals",
                    })
            if review_subject:
                for value in values:
                    checks.append({
                        "scope": review_subject[0],
                        "name": review_subject[1],
                        "value": value,
                        "kind": "equals",
                    })
            stack.append({
                "guard": "action" if actions else "open",
                "actions": actions,
                "branch_actions": list(actions),
                "checks": checks,
                "start": event["pos"],
                "has_work": False,
                "has_write": False,
                "case": True,
            })
            continue
        if name == "cfdefaultcase" and not event["close"]:
            _close_case(event["pos"])
            stack.append({
                "guard": "display",
                "actions": [],
                "branch_actions": [],
                "checks": [],
                "start": None,
                "has_work": False,
                "has_write": False,
                "case": True,
            })
            continue
        if name in ("cfcase", "cfdefaultcase") and event["close"]:
            _close_case(event["end"])
            continue
        if name == "cfswitch" and event["close"]:
            _close_case(event["pos"])
            if stack and stack[-1].get("guard") == "switch":
                stack.pop()
            continue

        if name == "cfparam" and not event["close"]:
            full = attrs.get("name", "")
            if "." in full:
                scope, var = full.split(".", 1)
                _remember(
                    inputs, defaults, types, scope.lower(), var,
                    default=attrs.get("default"),
                    type_name=_sql_type(attrs.get("type", "")),
                )
            continue

        if name in ("form", "cfform") and not event["close"]:
            method = (attrs.get("method") or ("post" if name == "cfform" else "get")).lower()
            current_form = {"method": method, "action": attrs.get("action", ""), "fields": []}
            forms.append(current_form)
            continue
        if name in ("form", "cfform") and event["close"]:
            current_form = None
            continue

        if name in ("input", "cfinput", "select", "cfselect", "textarea", "cftextarea") and not event["close"]:
            field = attrs.get("name") or ""
            field_type = (attrs.get("type") or "").lower()
            if field and field_type not in _SKIP_INPUT_TYPES and field.lower() not in _MODE_PARAMS:
                _remember(inputs, defaults, types, "form", field)
                if current_form is not None:
                    current_form["fields"].append(field)
            if name == "cfselect" and attrs.get("query"):
                output_queries.append(attrs["query"])
            continue

        if name in ("cfoutput", "cfloop") and not event["close"] and attrs.get("query"):
            output_queries.append(attrs["query"])
            continue
        if name == "cflocation" and not event["close"]:
            _touch(False)
            notes.append(f"After this request the page redirects to {attrs.get('url', 'another page')}.")
            continue
        if name == "cfhttp" and not event["close"]:
            _touch(False)
            notes.append(
                f"The page calls an external URL ({attrs.get('url', 'http')}). "
                "That stays a server-side call, not a browser endpoint."
            )
            continue

        if name == "cfquery" and not event["close"]:
            shape = _parse_sql(event["body"])
            _note_binds(shape, inputs, defaults, types)
            _record(_query_op(shape, attrs, False, "cfquery"))
            continue

        if name == "cfstoredproc" and not event["close"]:
            procs.append({
                "kind": "read",
                "verb": "PROC",
                "name": attrs.get("procedure", "procedure"),
                "procedure": attrs.get("procedure", "procedure"),
                "table": "",
                "columns": [],
                "set_columns": [],
                "binds": [],
                "types": {},
                "on_submit": False,
                "source": "cfstoredproc",
                "params": [],
            })
            continue
        if name == "cfprocparam" and not event["close"] and procs:
            value = re.sub(r"#([^#]+)#", r"\1", attrs.get("value", "")).strip()
            param_type = _sql_type(attrs.get("cfsqltype") or attrs.get("sqltype") or "")
            procs[-1]["params"].append({
                "name": (attrs.get("dbvarname") or value or "param").lstrip("@"),
                "value": value,
                "type": param_type,
            })
            scope, var = _split_bind(value)
            if not scope:
                scope_match = _SCOPE_REF.search(attrs.get("value", ""))
                if scope_match:
                    scope, var = scope_match.group(1).lower(), scope_match.group(2)
            if scope in ("url", "form"):
                _remember(inputs, defaults, types, scope, var, type_name=param_type)
                procs[-1]["binds"].append(f"{scope}.{var}")
                if param_type:
                    procs[-1]["types"][f"{scope}.{var}".lower()] = param_type
                    procs[-1]["types"][var.lower()] = param_type
            continue
        if name == "cfprocresult" and not event["close"] and procs:
            procs[-1]["result"] = attrs.get("name", "result")
            continue
        if name == "cfstoredproc" and event["close"] and procs:
            _record(_finish_proc(procs.pop()))
            continue

        if name == "cfinvoke" and not event["close"]:
            op = _invoke_op(event["raw"], attrs, False, inputs, defaults, types)
            if event["raw"].rstrip().endswith("/>"):
                _mark_call_candidate(op)
                _record(op)
            else:
                invokes.append(op)
            continue
        if name == "cfinvokeargument" and not event["close"] and invokes:
            _add_invoke_argument(invokes[-1], event["raw"], inputs, defaults, types)
            continue
        if name == "cfinvoke" and event["close"] and invokes:
            op = invokes.pop()
            _mark_call_candidate(op)
            _record(op)
            continue

        if name in ("cfinsert", "cfupdate") and not event["close"]:
            fields = [field.strip() for field in attrs.get("formfields", "").split(",") if field.strip()]
            for field in fields:
                _remember(inputs, defaults, types, "form", field)
            data_ops.append({
                "kind": "write",
                "verb": "INSERT" if name == "cfinsert" else "UPDATE",
                "name": attrs.get("tablename", "form"),
                "table": attrs.get("tablename", ""),
                "columns": [],
                "set_columns": fields,
                "binds": [f"form.{field}" for field in fields],
                "types": {},
                "on_submit": True,
                "source": name,
            })
            _record(data_ops.pop())
            continue

        if name == "cfscript" and not event["close"]:
            for _start, _end, shape in _query_execute_spans(event["body"]):
                _note_binds(shape, inputs, defaults, types)
            _record_script(event["body"])
            continue

        if not event["close"] and name not in {
            "cfparam", "cfloop", "form", "cfform", "input", "cfinput",
            "select", "cfselect", "textarea", "cftextarea", "cfprocparam", "cfprocresult",
            "cfargument", "cfreturn",
        }:
            _touch(False)

    while stack:
        frame = stack.pop()
        if frame.get("guard") != "switch":
            _flush_branch(frame, len(content))

    for event in events:
        if event["name"] == "cffunction" and not event["close"] and event.get("body"):
            nested = dict(aliases)
            nested.update(_collect_aliases(event["body"]))
            review.extend(_branch_review(event["body"], nested))

    if re.search(r"\bsession\s*\.\s*[A-Za-z_]", content, re.I):
        notes.append(
            "The page reads session data. A JavaScript client should send a credential, "
            "and the API should load that user on the server."
        )

    for call in _collect_calls(content):
        for arg in call.get("arguments") or []:
            _remember(inputs, defaults, types, arg["scope"], arg["var"])
        if call.get("hint") and call.get("via") != "cfinvoke":
            data_ops.append(call["op"])
        elif not call.get("hint"):
            review.append(call["review"])

    page_inputs = [
        row for row in inputs.values()
        if not (row["scope"] == "form" and row["name"].lower() in _MODE_PARAMS)
    ]
    has_id = any(row["scope"] == "url" and _is_id_name(row["name"]) for row in page_inputs)

    def _scoped_write(op):
        return any(_action_method(action, has_id) for action in op.get("actions") or [])

    list_ops = [
        op for op in data_ops
        if op["kind"] == "read" and re.match(r"(list|search)", op.get("method") or "", re.I)
    ]
    list_ids = {id(op) for op in list_ops}
    reads = [
        op for op in data_ops
        if op["kind"] == "read" and not op["on_submit"] and not _scoped_write(op)
        and not op.get("call_candidate") and id(op) not in list_ids
    ]
    submit_reads = [op for op in data_ops if op["kind"] == "read" and op["on_submit"]]
    writes = [op for op in data_ops if op["kind"] == "write"]
    if not reads and submit_reads and not writes and not action_only:
        reads = submit_reads
        submit_reads = []

    page_resource = ""
    for op in data_ops:
        page_resource = _resource_from_table(op.get("table", ""))
        if page_resource:
            break
    if not page_resource:
        page_resource = _resource_from_file(source_name) or "resource"

    foreign_post = _foreign_form(forms, source_name) and not writes and not action_only
    endpoints = []
    for op in list_ops:
        endpoints.append(_list_endpoint(op, defaults, types, source_name))
    if reads or (page_inputs and not writes and not action_only and not foreign_post and not list_ops):
        endpoints.append(_read_endpoint(
            reads, page_inputs, defaults, types, output_queries, source_name,
            include_form_filters=not writes and not action_only,
            forms=forms,
        ))
    endpoints.extend(_write_endpoints(
        writes, page_inputs, defaults, types, submit_reads, source_name,
    ))
    endpoints.extend(_action_endpoints(
        action_only, page_inputs, defaults, types, page_resource, has_id, endpoints,
    ))
    unassigned = _review_candidates(review, endpoints, page_inputs, page_resource, has_id)
    for event in events:
        if event["name"] == "cffunction" and not event["close"]:
            endpoints.extend(_endpoints_from_function(event, source_name))

    if foreign_post:
        targets = ", ".join(_foreign_form(forms, source_name))
        notes.append(f"The form posts to {targets}. Run this on that file to see the save endpoint.")

    return {
        "source": source_name,
        "inputs": {
            "url": [_public_input(row, defaults, types) for row in page_inputs if row["scope"] == "url"],
            "form": [_public_input(row, defaults, types) for row in page_inputs if row["scope"] == "form"],
        },
        "dataAccess": [_public_op(op) for op in data_ops],
        "endpoints": [ep for ep in endpoints if ep.get("method")],
        "unassigned": unassigned,
        "notes": notes,
    }


def _foreign_form(forms, source_name):
    targets = []
    for form in forms:
        action = (form.get("action") or "").strip()
        if not action:
            continue
        leaf = action.split("/")[-1].split("?")[0]
        if leaf.lower().endswith(".cfm") and leaf.lower() != source_name.lower():
            targets.append(action)
    return targets


def _finish_proc(proc):
    hinted = _verb_from_name(proc["procedure"].split(".")[-1])
    if hinted in ("POST", "PUT", "DELETE"):
        proc["kind"] = "write"
        proc["verb"] = {"POST": "INSERT", "PUT": "UPDATE", "DELETE": "DELETE"}[hinted]
        if hinted == "POST" and "update" in proc["procedure"].lower():
            proc["verb"] = "UPDATE"
    if not proc["set_columns"]:
        proc["set_columns"] = [param["name"].lstrip("@") for param in proc.get("params") or [] if param.get("name")]
    return proc


def _invoke_op(raw, attrs, on_submit, inputs, defaults, types):
    method = attrs.get("method", "execute")
    hinted = _verb_from_name(method)
    binds = []
    for arg_tag in re.findall(r"<cfinvokeargument\b[^>]*>", raw, re.I):
        arg = extract_cf_attributes(arg_tag)
        scope_match = _SCOPE_REF.search(arg.get("value", ""))
        if scope_match:
            scope, var = scope_match.group(1).lower(), scope_match.group(2)
            _remember(inputs, defaults, types, scope, var)
            binds.append(f"{scope}.{var}")
    return {
        "kind": "write" if hinted in ("POST", "PUT", "DELETE") else "read",
        "verb": {"POST": "INSERT", "PUT": "UPDATE", "DELETE": "DELETE"}.get(hinted, "INVOKE"),
        "name": attrs.get("returnvariable") or method,
        "method": method,
        "component": attrs.get("component", ""),
        "table": "",
        "columns": [],
        "set_columns": [],
        "binds": binds,
        "types": {},
        "on_submit": on_submit,
        "source": "cfinvoke",
        "passes_scope": bool(re.search(r"\b(form|url)\b", attrs.get("argumentcollection", ""), re.I)),
    }


def _add_invoke_argument(op, raw, inputs, defaults, types):
    arg = extract_cf_attributes(raw)
    scope_match = _SCOPE_REF.search(arg.get("value", ""))
    if not scope_match:
        return
    scope, var = scope_match.group(1).lower(), scope_match.group(2)
    _remember(inputs, defaults, types, scope, var)
    bind = f"{scope}.{var}"
    if bind not in op["binds"]:
        op["binds"].append(bind)
    if scope == "form" and var not in op["set_columns"]:
        op["set_columns"].append(var)


def _mark_call_candidate(op):
    """A method call that forwards several request values, and whose name is not already get/save/delete."""
    hint = _verb_from_name(op.get("method") or "")
    request_binds = [
        bind for bind in op.get("binds") or []
        if _split_bind(bind)[0] in ("url", "form")
    ]
    if not hint and (len(request_binds) >= 2 or op.get("passes_scope")):
        op["call_candidate"] = True


def _args_from_text(text):
    args = []
    seen = set()
    named_spans = []
    named = re.compile(
        r"([A-Za-z_][\w]*)\s*=\s*(url|form)\s*(?:\.|\[\s*['\"])\s*([A-Za-z_][\w]*)",
        re.I,
    )
    for match in named.finditer(text or ""):
        named_spans.append(match.span())
        key = (match.group(2).lower(), match.group(3).lower())
        if key in seen:
            continue
        seen.add(key)
        args.append({
            "name": match.group(1),
            "var": match.group(3),
            "scope": match.group(2).lower(),
            "source": "{}.{}".format(match.group(2).lower(), match.group(3)),
        })
    for match in _SCOPE_REF.finditer(text or ""):
        if any(start <= match.start() < end for start, end in named_spans):
            continue
        key = (match.group(1).lower(), match.group(2).lower())
        if key in seen:
            continue
        seen.add(key)
        args.append({
            "name": match.group(2),
            "var": match.group(2),
            "scope": match.group(1).lower(),
            "source": "{}.{}".format(match.group(1).lower(), match.group(2)),
        })
    return args


def _passes_request_scope(text):
    return bool(re.search(
        r"argumentCollection\s*=\s*#?\s*(form|url)\b|(?:^|,)\s*(form|url)\s*(?:,|$)",
        text or "",
        re.I,
    ))


def _call_http_method(name, arguments):
    http = _verb_from_name(name)
    has_id = any(_is_id_name(arg["name"]) or _is_id_name(arg["var"]) for arg in arguments)
    if http == "POST" and has_id and re.match(r"(save|update|edit)", name or "", re.I):
        return "PUT"
    return http


def _call_resource(component, name):
    leaf = (component or "").split(".")[-1]
    return _resource_from_file(leaf) or _resource_from_file(name) or _kebab(name) or "resource"


def _call_path(component, name, arguments, http):
    resource = _call_resource(component, name)
    path = "/" + resource
    ident = ""
    for arg in arguments:
        if _is_id_name(arg["name"]):
            ident = arg["name"]
            break
        if _is_id_name(arg["var"]):
            ident = arg["var"]
            break
    listing = bool(re.match(r"(list|search)", name or "", re.I))
    if ident and http in {"GET", "PUT", "PATCH", "DELETE"} and not listing:
        path += "/{" + ident + "}"
    elif ident and http == "POST" and not re.match(r"(create|add|insert|new)", name or "", re.I):
        path += "/{" + ident + "}"
    slug = _kebab(name)
    if slug and slug != resource and http not in {"GET", "PUT", "DELETE"}:
        path += "/" + slug
    elif slug and slug != resource and http in {"GET", "PUT", "DELETE"} and not re.match(
        r"(get|list|fetch|find|load|read|search|update|edit|save|delete|remove)", name or "", re.I
    ):
        path += "/" + slug
    return path


def _call_op(component, name, arguments, http):
    verb = {"GET": "SELECT", "POST": "INSERT", "PUT": "UPDATE", "DELETE": "DELETE"}.get(http, "INVOKE")
    return {
        "kind": "write" if http in {"POST", "PUT", "DELETE"} else "read",
        "verb": verb,
        "name": name,
        "method": name,
        "component": component,
        "table": "",
        "columns": [],
        "set_columns": [arg["name"] for arg in arguments],
        "binds": ["{}.{}".format(arg["scope"], arg["var"]) for arg in arguments],
        "types": {},
        "on_submit": http != "GET",
        "source": "call",
        "arguments": arguments,
    }


def _calls_in_script(text):
    found = []
    for match in re.finditer(r"\b([A-Za-z_][\w.]*)\s*\(", text or ""):
        target = match.group(1)
        leaf = target.split(".")[-1]
        if leaf.lower() in _SKIP_CALLS or leaf.lower() in {"url", "form"}:
            continue
        before = text[max(0, match.start() - 24):match.start()]
        if re.search(r"\bfunction\s*$", before, re.I):
            continue
        args_text, end = _read_wrapped(text, match.end() - 1, "(", ")")
        if not args_text:
            continue
        inner = args_text[1:-1] if args_text.endswith(")") else args_text[1:]
        arguments = _args_from_text(inner)
        if len(arguments) < 2 and not _passes_request_scope(inner):
            continue
        component = target[:-(len(leaf) + 1)] if "." in target else ""
        http = _call_http_method(leaf, arguments)
        code = _clip_code(text[match.start():end])
        display = "{}.{}".format(component, leaf) if component else leaf
        found.append({
            "via": "script",
            "hint": http,
            "arguments": arguments,
            "op": _call_op(component, leaf, arguments, http or "POST"),
            "review": {
                "kind": "call",
                "source": display,
                "name": leaf,
                "scope": "call",
                "checks": [],
                "code": code,
                "suggestedMethod": http or "POST",
                "suggestedPath": _call_path(component, leaf, arguments, http or "POST"),
                "when": "{} is called".format(display),
                "arguments": arguments,
            },
        })
    return found


def _collect_calls(text):
    found = []
    pending = None
    pending_start = None
    for event in _walk(text or ""):
        name = event["name"]
        if name == "cffunction" and not event["close"] and event.get("body"):
            found.extend(_collect_calls(event["body"]))
            continue
        if name == "cfscript" and not event["close"]:
            found.extend(_calls_in_script(event["body"]))
            continue
        if name == "cfset" and not event["close"]:
            found.extend(_calls_in_script(event["raw"]))
            continue
        if name == "cfinvoke" and not event["close"]:
            attrs = event["attrs"]
            method = attrs.get("method", "")
            component = attrs.get("component", "")
            arguments = _args_from_text(event["raw"])
            passes = bool(re.search(r"\b(form|url)\b", attrs.get("argumentcollection", ""), re.I))
            pending = {
                "method": method,
                "component": component,
                "arguments": arguments,
                "passes": passes,
            }
            pending_start = event["pos"]
            if event["raw"].rstrip().endswith("/>"):
                found.extend(_finish_invoke_call(text, pending, pending_start, event["end"]))
                pending = None
            continue
        if name == "cfinvokeargument" and pending is not None:
            extra = _args_from_text(event["raw"])
            given = event["attrs"].get("name")
            if given:
                for arg in extra:
                    arg["name"] = given
            pending["arguments"].extend(extra)
            continue
        if name == "cfinvoke" and event["close"] and pending is not None:
            found.extend(_finish_invoke_call(text, pending, pending_start, event["end"]))
            pending = None
            continue
    return found


def _finish_invoke_call(text, pending, start, end):
    arguments = []
    seen = set()
    for arg in pending["arguments"]:
        key = (arg["scope"], arg["var"].lower(), arg["name"].lower())
        if key in seen:
            continue
        seen.add(key)
        arguments.append(arg)
    if len(arguments) < 2 and not pending["passes"]:
        return []
    http = _call_http_method(pending["method"], arguments)
    leaf = pending["method"] or "call"
    component = pending["component"]
    display = "{}.{}".format(component, leaf) if component else leaf
    code = _clip_code(text[start:end]) if start is not None else display
    return [{
        "via": "cfinvoke",
        "hint": http,
        "arguments": arguments,
        "op": _call_op(component, leaf, arguments, http or "POST"),
        "review": {
            "kind": "call",
            "source": display,
            "name": leaf,
            "scope": "call",
            "checks": [],
            "code": code,
            "suggestedMethod": http or "POST",
            "suggestedPath": _call_path(component, leaf, arguments, http or "POST"),
            "when": "{} is called".format(display),
            "arguments": arguments,
        },
    }]


def _public_input(row, defaults, types):
    key = (row["scope"], row["name"].lower())
    item = {"name": row["name"], "scope": row["scope"]}
    if key in defaults and defaults[key] is not None:
        item["default"] = defaults[key]
    if types.get(key):
        item["type"] = types[key]
    return item


def _public_op(op):
    write = op.get("kind") == "write" or op.get("verb") in ("INSERT", "UPDATE", "DELETE")
    phrase = _trigger_phrase(op.get("actions") or [])
    if write and phrase:
        when = "save, when " + phrase
    elif phrase:
        when = "when " + phrase
    elif write:
        when = "save"
    else:
        when = "after submit" if op.get("on_submit") else "page load"
    item = {
        "name": op.get("result") or op.get("name", ""),
        "operation": op.get("verb", ""),
        "table": op.get("table", ""),
        "fields": op.get("columns") or op.get("set_columns") or [],
        "when": when,
        "source": op.get("source", ""),
    }
    if op.get("procedure"):
        item["procedure"] = op["procedure"]
    if op.get("component"):
        item["component"] = op["component"]
        item["method"] = op.get("method", "")
    return item


def _primary_read(reads, output_queries):
    if not reads:
        return None
    wanted = {name.lower() for name in output_queries}

    def score(op):
        named = op.get("name", "").lower() in wanted and op.get("verb") == "SELECT"
        uses_id = any(
            _split_bind(bind)[0] in ("url", "form") and _is_id_name(_split_bind(bind)[1])
            for bind in op.get("binds") or []
        )
        return (named, uses_id, len(op.get("columns") or []), op.get("verb") == "SELECT")

    return max(reads, key=score)


def _typed(name, scope, defaults, types, bind_types):
    key = (scope, name.lower())
    item = {"name": name, "source": f"{scope}.{name}"}
    if defaults.get(key) not in (None, ""):
        item["default"] = defaults[key]
    type_name = types.get(key) or bind_types.get(f"{scope}.{name}".lower()) or bind_types.get(name.lower())
    if type_name:
        item["type"] = type_name
    return item


def _id_binds(binds):
    found = []
    seen = set()
    for bind in binds:
        scope, var = _split_bind(bind)
        if scope in ("url", "form") and _is_id_name(var) and var.lower() not in seen:
            found.append((scope, var))
            seen.add(var.lower())
    return found


def _place_params(method, path, params):
    """Path for a specific resource, query string for a list, body for POST and PUT."""
    method = (method or "GET").upper()
    path_params = []
    query_params = []
    body = []
    used = set()
    by_name = {}
    ordered = []
    for param in params or []:
        key = (param.get("name") or "").lower()
        if not key or key in by_name or key in _MODE_PARAMS:
            continue
        by_name[key] = param
        ordered.append(param)
    for name in re.findall(r"\{([A-Za-z_][\w]*)\}", path or ""):
        item = by_name.get(name.lower()) or {"name": name, "source": name}
        if item["name"].lower() in used:
            continue
        used.add(item["name"].lower())
        path_params.append(item)
    for param in ordered:
        if param["name"].lower() in used:
            continue
        used.add(param["name"].lower())
        if method in {"POST", "PUT", "PATCH"}:
            body.append(param)
        elif method == "GET":
            query_params.append(param)
    return path_params, query_params, body


def _apply_param_slots(endpoint, method, path, params):
    path_params, query_params, body = _place_params(method, path, params)
    endpoint["pathParams"] = path_params
    if query_params:
        endpoint["queryParams"] = query_params
    else:
        endpoint.pop("queryParams", None)
    if body:
        endpoint["body"] = body
    else:
        endpoint.pop("body", None)


def _read_endpoint(reads, page_inputs, defaults, types, output_queries, source_name, include_form_filters, forms):
    url_inputs = [row for row in page_inputs if row["scope"] == "url"]
    form_inputs = [row for row in page_inputs if row["scope"] == "form"]
    primary = _primary_read(reads, output_queries)
    bind_types = {}
    for op in reads:
        bind_types.update(op.get("types") or {})

    if primary and re.match(r"(list|search)", primary.get("method") or "", re.I):
        id_pairs = []
    elif primary and primary.get("verb") == "SELECT":
        id_pairs = _id_binds(primary.get("binds") or [])
    elif primary:
        id_pairs = _id_binds([bind for op in reads for bind in op.get("binds") or []])
    else:
        id_pairs = [("url", row["name"]) for row in url_inputs if _is_id_name(row["name"])][:1]

    resource = _resource_from_table((primary or {}).get("table", "")) or _resource_from_file(source_name) or "resource"
    path = "/" + resource
    path_params = []
    for scope, ident in id_pairs:
        path += "/{" + ident + "}"
        path_params.append(_typed(ident, scope, defaults, types, bind_types))

    used_ids = {param["name"].lower() for param in path_params}
    bound_url = set()
    for op in reads:
        for bind in op.get("binds") or []:
            scope, var = _split_bind(bind)
            if scope == "url":
                bound_url.add(var.lower())
    query_params = []
    for row in url_inputs:
        if row["name"].lower() in used_ids or row["name"].lower() in _MODE_PARAMS:
            continue
        if bound_url and row["name"].lower() not in bound_url:
            continue
        query_params.append(_typed(row["name"], "url", defaults, types, bind_types))

    search_form = any((form.get("method") or "").lower() == "get" for form in forms)
    bound_form = set()
    for op in reads:
        for bind in op.get("binds") or []:
            scope, var = _split_bind(bind)
            if scope == "form":
                bound_form.add(var.lower())
    for row in form_inputs:
        if row["name"].lower() in _MODE_PARAMS:
            continue
        if row["name"].lower() in bound_form:
            query_params.append(_typed(row["name"], "form", defaults, types, bind_types))
            continue
        if not include_form_filters:
            continue
        if bound_form and not search_form:
            continue
        if not bound_form and not search_form:
            continue
        query_params.append(_typed(row["name"], "form", defaults, types, bind_types))

    response = {}
    for op in reads:
        key = op.get("result") or op.get("name") or "data"
        member = {"fields": op.get("columns") or ["*"]}
        if op.get("table"):
            member["from"] = op["table"]
        if op.get("procedure"):
            member["procedure"] = op["procedure"]
        if op.get("component"):
            member["calls"] = f"{op['component']}.{op.get('method', '')}".strip(".")
        lookup = (
            op is not primary
            and op.get("verb") == "SELECT"
            and not _id_binds(op.get("binds") or [])
        )
        if lookup:
            member["lookup"] = True
        response[key] = member

    if primary and primary.get("table") and id_pairs:
        summary = f"Load one row from {primary['table']} for the page."
    elif primary and primary.get("table"):
        summary = f"Load rows from {primary['table']} for the page."
    elif reads:
        summary = "Data the page needs before it can render."
    else:
        summary = "Inputs this page reads. It does not query a database itself."

    endpoint = {
        "method": "GET",
        "path": path,
        "summary": summary,
        "response": response,
        "evidence": [
            f"{op.get('source', 'query')} {op.get('name', '')}".strip()
            for op in reads
        ] or ["page inputs"],
    }
    _apply_param_slots(endpoint, "GET", path, path_params + query_params)
    return endpoint


def _list_endpoint(op, defaults, types, source_name):
    resource = _resource_for(op, source_name)
    path = "/" + (resource or "resource")
    params = []
    for arg in op.get("arguments") or []:
        item = _typed(arg["var"], arg["scope"], defaults, types, op.get("types") or {})
        item["name"] = arg["name"]
        item["source"] = arg["source"]
        params.append(item)
    if not params:
        for bind in op.get("binds") or []:
            scope, var = _split_bind(bind)
            if scope in ("url", "form"):
                params.append(_typed(var, scope, defaults, types, op.get("types") or {}))
    called = "{}.{}".format(op.get("component"), op.get("method")).strip(".")
    endpoint = {
        "method": "GET",
        "path": path,
        "summary": "List {} from {}.".format(resource, called or resource),
        "operations": ["LIST {}".format(resource)],
    }
    _apply_param_slots(endpoint, "GET", path, params)
    return endpoint


def _write_endpoints(writes, page_inputs, defaults, types, submit_reads, source_name):
    if not writes:
        return []
    form_inputs = [row for row in page_inputs if row["scope"] == "form"]
    url_inputs = [row for row in page_inputs if row["scope"] == "url"]
    collapsed = []
    seen = {}
    for op in writes:
        key = (op.get("verb"), (op.get("table") or op.get("procedure") or op.get("name") or "").lower())
        if key in seen and op.get("verb") in ("INSERT", "UPDATE", "DELETE"):
            prior = seen[key]
            prior["set_columns"] = list(dict.fromkeys((prior.get("set_columns") or []) + (op.get("set_columns") or [])))
            prior["binds"] = list(dict.fromkeys((prior.get("binds") or []) + (op.get("binds") or [])))
            prior["columns"] = list(dict.fromkeys((prior.get("columns") or []) + (op.get("columns") or [])))
            prior["actions"] = (prior.get("actions") or []) + [
                action for action in (op.get("actions") or [])
                if action not in (prior.get("actions") or [])
            ]
            continue
        seen[key] = op
        collapsed.append(op)

    endpoints = []
    for op in collapsed:
        method = {"INSERT": "POST", "UPDATE": "PUT", "DELETE": "DELETE"}.get(op.get("verb"), "POST")
        resource = _resource_for(op, source_name)
        binds = op.get("binds") or []
        bind_types = op.get("types") or {}
        id_pairs = [pair for pair in _id_binds(binds) if _is_row_id(pair[1], resource)]
        called = (op.get("method") or op.get("procedure") or "").split(".")[-1]
        if method == "POST" and _verb_from_name(called) == "POST" and any(scope == "url" for scope, _name in id_pairs):
            method = "PUT"
        if method in ("PUT", "DELETE") and not id_pairs:
            for row in url_inputs + form_inputs:
                if _is_row_id(row["name"], resource):
                    id_pairs.append((row["scope"], row["name"]))
                    break
            for arg in op.get("arguments") or []:
                ident = arg["name"] if _is_id_name(arg["name"]) else ""
                if not ident and _is_id_name(arg["var"]):
                    ident = arg["var"]
                if ident and ident.lower() not in {pair[1].lower() for pair in id_pairs}:
                    id_pairs.append((arg["scope"], ident))
        path = "/" + resource
        if method != "POST":
            for _scope, ident in id_pairs:
                path += "/{" + ident + "}"

        params = []
        if op.get("arguments"):
            for arg in op["arguments"]:
                item = _typed(arg["var"], arg["scope"], defaults, types, bind_types)
                item["name"] = arg["name"]
                item["source"] = arg["source"]
                params.append(item)
        else:
            trigger_names = {
                action["name"].lower()
                for action in (op.get("actions") or [])
                if action.get("kind") == "presence"
            }
            candidates = []
            if op.get("verb") == "INSERT":
                for col in op.get("columns") or []:
                    if re.fullmatch(r"[A-Za-z_]\w*", col):
                        candidates.append((col, "form"))
            for col in op.get("set_columns") or []:
                candidates.append((col, "form"))
            for bind in binds:
                scope, var = _split_bind(bind)
                if scope in ("url", "form"):
                    candidates.append((var, scope))
            if not candidates and op.get("verb") != "DELETE":
                candidates = [(row["name"], row["scope"]) for row in form_inputs]
            for scope, ident in id_pairs:
                candidates.append((ident, scope))
            seen_names = set()
            for name, scope in candidates:
                if name.lower() in seen_names or name.lower() in _MODE_PARAMS or name.lower() in trigger_names:
                    continue
                seen_names.add(name.lower())
                params.append(_typed(name, scope, defaults, types, bind_types))

        verb = {"POST": "INSERT", "PUT": "UPDATE", "DELETE": "DELETE"}.get(method, op.get("verb") or "write")
        table = op.get("table") or resource
        if op.get("procedure"):
            summary = f"Run {op['procedure']} when the form is submitted."
        elif op.get("component"):
            summary = f"Call {op['component']}.{op.get('method', '')} when the form is submitted."
        elif method == "POST":
            summary = f"Create a row in {table} from the form."
        elif method == "PUT":
            summary = f"Update the row in {table} from the form."
        elif method == "DELETE":
            summary = f"Delete the row from {table}."
        else:
            summary = "Submit the form."
        summary = _with_trigger(summary, op.get("actions"))

        endpoint = {
            "method": method,
            "path": path,
            "summary": summary,
            "operations": [f"{verb} {table}".strip()],
        }
        _apply_param_slots(endpoint, method, path, params)
        triggers = _trigger_list(op.get("actions"))
        if triggers:
            endpoint["triggeredBy"] = triggers
        if submit_reads:
            endpoint["response"] = {
                (read.get("result") or read.get("name") or "result"): {"fields": read.get("columns") or ["*"]}
                for read in submit_reads
            }
        endpoints.append(endpoint)
    return endpoints


def _action_endpoints(groups, page_inputs, defaults, types, resource, has_id, existing):
    covered = set()
    for endpoint in existing:
        for trigger in endpoint.get("triggeredBy") or []:
            covered.add((trigger["source"].lower(), str(trigger["value"]).lower(), endpoint["method"]))
    form_inputs = [row for row in page_inputs if row["scope"] == "form"]
    url_inputs = [row for row in page_inputs if row["scope"] == "url"]
    buckets = {}
    for actions in groups:
        for action in actions:
            method = _action_method(action, has_id)
            if not method:
                continue
            trigger = _one_trigger(action)
            key = (trigger["source"].lower(), str(trigger["value"]).lower(), method)
            if key in covered:
                continue
            covered.add(key)
            buckets.setdefault(method, []).append(trigger)
    endpoints = []
    create_values = {"add", "create", "insert", "new", "copy", "clone"}
    for method, triggers in buckets.items():
        path = "/" + (resource or "resource")
        path_params = []
        creates = any(str(trigger["value"]).lower() in create_values for trigger in triggers)
        if method != "POST" or (has_id and not creates):
            for row in url_inputs + form_inputs:
                if _is_row_id(row["name"], resource):
                    path += "/{" + row["name"] + "}"
                    path_params.append(_typed(row["name"], row["scope"], defaults, types, {}))
                    break
        skip = {trigger["source"].split(".")[-1].lower() for trigger in triggers}
        params = []
        for row in url_inputs + form_inputs:
            if row["name"].lower() in _MODE_PARAMS or row["name"].lower() in skip:
                continue
            params.append(_typed(row["name"], row["scope"], defaults, types, {}))
        phrase = " or ".join(trigger["when"] for trigger in triggers)
        if method == "DELETE":
            verb = "Delete the row"
        elif method == "PUT":
            verb = "Update the row"
        elif creates:
            verb = "Create a row"
        else:
            verb = "Run this action"
        endpoint = {
            "method": method,
            "path": path,
            "summary": "{} when {}.".format(verb, phrase),
            "triggeredBy": triggers,
            "operations": ["{} {}".format(method, resource or "resource")],
        }
        _apply_param_slots(endpoint, method, path, path_params + params)
        endpoints.append(endpoint)
    return endpoints


def _check_label(checks):
    parts = []
    for check in checks:
        source = "{}.{}".format(check["scope"], check["name"])
        if check.get("kind") == "equals" and check["value"].lower() != check["name"].lower():
            parts.append("{} is {}".format(source, check["value"]))
        else:
            parts.append(source)
    return ", ".join(parts)


def _suggest_path(checks, resource, id_name):
    check = checks[0]
    path = "/" + (resource or "resource")
    if id_name and not _is_row_id(check["name"], resource):
        path += "/{" + id_name + "}"
    if check.get("kind") == "equals" and check["value"].lower() != check["name"].lower():
        slug = _kebab(check["value"]) or "action"
    elif _is_button_name(check["name"]):
        slug = _button_slug(check["name"]) or "action"
    else:
        slug = _kebab(check["name"]) or "action"
        if check["scope"] == "form" and _is_id_name(check["name"]) and not _is_row_id(check["name"], resource):
            slug = re.sub(r"-id$", "", slug) or "action"
            if not id_name:
                path += "/{" + check["name"] + "}"
    return path + "/" + slug


def _matching_endpoints(endpoints, checks):
    keys = set()
    for check in checks or []:
        source = "{}.{}".format(check["scope"], check["name"]).lower()
        keys.add((source, str(check.get("value", "")).lower()))
    matched = []
    for endpoint in endpoints or []:
        for trigger in endpoint.get("triggeredBy") or []:
            pair = (trigger.get("source", "").lower(), str(trigger.get("value", "")).lower())
            if pair in keys:
                matched.append(endpoint)
                break
    return matched


def _review_candidates(review, endpoints, page_inputs, resource, has_id):
    """Every form or URL branch, including cancel and delete."""
    id_name = ""
    for row in page_inputs:
        if row["scope"] == "url" and _is_row_id(row["name"], resource):
            id_name = row["name"]
            break
    found = []
    seen = set()
    for item in review:
        if item.get("kind") == "call":
            key = ("call", item.get("code", "").strip().lower())
            if key in seen:
                continue
            seen.add(key)
            found.append(item)
            continue
        interesting = []
        for check in item.get("checks") or []:
            name = check["name"].lower()
            if name in {"submit", "fieldnames", "button"}:
                continue
            # url.id is the record key. A form field that merely ends in ID is still a branch.
            if check["scope"] == "url" and _is_id_name(name):
                continue
            interesting.append(check)
        if not interesting:
            continue
        label = _check_label(interesting)
        key = (label.lower(), item.get("code", "").strip().lower())
        if key in seen:
            continue
        seen.add(key)
        first = interesting[0]
        suggested_method = ""
        for check in interesting:
            suggested_method = _action_method(check, has_id) or suggested_method
        suggested_path = _suggest_path(interesting, resource, id_name)
        if suggested_method in {"DELETE", "PUT"} and id_name:
            suggested_path = "/{}/{{{}}}".format(resource or "resource", id_name)
        for endpoint in _matching_endpoints(endpoints, interesting):
            suggested_method = suggested_method or endpoint.get("method") or ""
            if endpoint.get("path"):
                suggested_path = endpoint["path"]
            break
        found.append({
            "source": label,
            "name": first["name"],
            "scope": first["scope"],
            "checks": interesting,
            "code": item.get("code", ""),
            "suggestedMethod": suggested_method,
            "suggestedPath": suggested_path,
            "when": _check_label(interesting),
        })
    return found


_HTTP_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}


def _params_for_assignment(report, item):
    if item.get("arguments"):
        return [
            {"name": arg["name"], "source": arg.get("source") or arg["name"]}
            for arg in item["arguments"]
        ]
    skip = {(item.get("name") or "").lower()}
    params = []
    for row in report["inputs"]["url"] + report["inputs"]["form"]:
        if row["name"].lower() in _MODE_PARAMS or row["name"].lower() in skip:
            continue
        params.append(_typed(row["name"], row["scope"], {}, {}, {}))
    return params


def _params_for_path(path, report):
    catalog = {}
    for row in report["inputs"]["url"] + report["inputs"]["form"]:
        catalog.setdefault(row["name"].lower(), row)
    params = []
    for name in re.findall(r"\{([A-Za-z_][\w]*)\}", path or ""):
        row = catalog.get(name.lower())
        item = {"name": name, "source": "{}.{}".format(row["scope"], row["name"]) if row else name}
        if row and row.get("type"):
            item["type"] = row["type"]
        if row and "default" in row:
            item["default"] = row["default"]
        params.append(item)
    return params


def prompt_for_unassigned(report, read_line=None):
    """Show each form or URL check and ask whether it should be an endpoint."""
    pending = list(report.get("unassigned") or [])
    if not pending:
        return report
    if read_line is None:
        if not sys.stdin.isatty():
            return report
        read_line = input
    print("", flush=True)
    print("Form and URL checks to review: {}".format(len(pending)), flush=True)
    still = []
    for item in pending:
        print("", flush=True)
        print(item.get("code") or item["source"], flush=True)
        print("", flush=True)
        if item.get("suggestedMethod"):
            print("Suggested: {} {}".format(item["suggestedMethod"], item["suggestedPath"]), flush=True)
        answer = read_line("Should this be an API endpoint? [y/N] ").strip().lower()
        matched = _matching_endpoints(report.get("endpoints"), item.get("checks"))
        if answer not in {"y", "yes"}:
            drop = {id(ep) for ep in matched}
            if drop:
                report["endpoints"] = [ep for ep in report["endpoints"] if id(ep) not in drop]
            continue
        guess = (item.get("suggestedMethod") or "").upper()
        if guess:
            method = read_line("Method (GET, POST, PUT, PATCH, DELETE) [{}]: ".format(guess)).strip().upper()
            if not method:
                method = guess
        else:
            method = read_line("Method (GET, POST, PUT, PATCH, DELETE): ").strip().upper()
        if method not in _HTTP_METHODS:
            print("Leaving {} for later.".format(item["source"]), flush=True)
            still.append(item)
            continue
        entered = read_line("Path [{}]: ".format(item["suggestedPath"])).strip()
        path = entered or item["suggestedPath"]
        if not path.startswith("/"):
            path = "/" + path
        params = _params_for_assignment(report, item)
        if matched:
            endpoint = matched[0]
            endpoint["method"] = method
            endpoint["path"] = path
            endpoint["summary"] = "Runs when {}.".format(item["when"])
            endpoint["assigned"] = True
            _apply_param_slots(endpoint, method, path, params)
            extra = {id(ep) for ep in matched[1:]}
            if extra:
                report["endpoints"] = [ep for ep in report["endpoints"] if id(ep) not in extra]
            continue
        endpoint = {
            "method": method,
            "path": path,
            "summary": "Runs when {}.".format(item["when"]),
            "triggeredBy": [{
                "source": item["source"],
                "value": item["name"],
                "when": item["when"],
            }],
            "assigned": True,
        }
        _apply_param_slots(endpoint, method, path, params)
        report["endpoints"].append(endpoint)
    report["unassigned"] = still
    return report


def _endpoints_from_function(event, source_name):
    attrs = event["attrs"]
    fname = attrs.get("name", "action")
    access = (attrs.get("access") or "public").lower()
    is_cfc = source_name.lower().endswith(".cfc")
    if access == "private" or access == "package" and not is_cfc:
        return []
    if not is_cfc and access != "remote":
        return []

    arguments = []
    shapes = []
    for inner in _walk(event["body"]):
        if inner["name"] == "cfargument" and not inner["close"]:
            arg = {"name": inner["attrs"].get("name", "arg"), "type": inner["attrs"].get("type", "")}
            if "default" in inner["attrs"]:
                arg["default"] = inner["attrs"].get("default")
            arguments.append(arg)
        elif inner["name"] == "cfquery" and not inner["close"]:
            shapes.append(_parse_sql(inner["body"]))
        elif inner["name"] == "cfscript" and not inner["close"]:
            shapes.extend(_query_executes(inner["body"]))
        elif inner["name"] == "cfstoredproc" and not inner["close"]:
            shapes.append({
                "verb": {"GET": "SELECT", "POST": "INSERT", "PUT": "UPDATE", "DELETE": "DELETE"}.get(
                    _verb_from_name(inner["attrs"].get("procedure", "").split(".")[-1]), ""
                ),
                "table": "",
                "columns": [],
                "procedure": inner["attrs"].get("procedure", ""),
            })

    named = _verb_from_name(fname)
    method = named or ("GET" if not any(arg["name"].lower() not in ("",) for arg in arguments) else "POST")
    if not named:
        method = "GET" if _function_looks_like_read(arguments, shapes) else "POST"
    resource = ""
    columns = []
    for shape in shapes:
        if shape.get("table") and not resource:
            resource = _resource_from_table(shape["table"])
        if shape.get("columns"):
            columns = shape["columns"]
        sql_method = {"INSERT": "POST", "UPDATE": "PUT", "DELETE": "DELETE", "SELECT": "GET"}.get(shape.get("verb"), "")
        if sql_method in ("PUT", "DELETE") and named in ("", "POST"):
            method = sql_method
        elif sql_method == "POST" and not named:
            method = "POST"
        elif sql_method == "GET" and not named:
            method = "GET"
    if not resource:
        resource = _resource_from_file(fname) or _kebab(fname)

    path = "/" + resource
    raw_params = []
    listing = bool(re.match(r"(list|search)", fname, re.I))
    for arg in arguments:
        item = {"name": arg["name"], "source": "arguments.{}".format(arg["name"])}
        mapped = _sql_type(arg.get("type", ""))
        if mapped:
            item["type"] = mapped
        elif arg.get("type"):
            item["type"] = arg["type"]
        if arg.get("default") is not None:
            item["default"] = arg["default"]
        raw_params.append(item)
        if method in ("GET", "PUT", "PATCH", "DELETE") and _is_id_name(arg["name"]) and not listing:
            path += "/{" + arg["name"] + "}"

    endpoint = {
        "method": method,
        "path": path,
        "summary": f"Component function {fname}().",
        "fromFunction": fname,
        "evidence": [f"cffunction {fname} access={access}"],
    }
    _apply_param_slots(endpoint, method, path, raw_params)
    if columns:
        endpoint["response"] = {fname: {"fields": columns}}
    return [endpoint]


def _function_looks_like_read(arguments, shapes):
    if any(shape.get("verb") in ("INSERT", "UPDATE", "DELETE") for shape in shapes):
        return False
    if any(shape.get("verb") == "SELECT" for shape in shapes):
        return True
    return len(arguments) <= 1


def render_text(report):
    lines = [report["source"], ""]
    url_inputs = report["inputs"]["url"]
    form_inputs = report["inputs"]["form"]
    if url_inputs or form_inputs:
        lines.append("Inputs the page reads")
        for row in url_inputs + form_inputs:
            extra = []
            if row.get("type"):
                extra.append(row["type"])
            if "default" in row:
                extra.append(f"default {row['default']}")
            suffix = f" ({', '.join(extra)})" if extra else ""
            lines.append(f"  {row['scope']}.{row['name']}{suffix}")
        lines.append("")
    if report["dataAccess"]:
        lines.append("Data the page touches")
        for op in report["dataAccess"]:
            fields = ", ".join(op.get("fields") or []) or "*"
            if op.get("component"):
                action = f"call {op['component']}.{op.get('method', '')}".strip(".")
            elif op.get("procedure"):
                action = f"{op['operation']} {op['procedure']}"
            elif op.get("table") and op.get("name") and op["name"].lower() not in (op["table"].lower(), "query"):
                action = f"{op['operation']} {op['name']} from {op['table']}"
            else:
                action = f"{op['operation']} {op.get('table') or op.get('name') or 'query'}"
            lines.append(f"  {op['when']}: {action} [{fields}]")
        lines.append("")
    if not report["endpoints"]:
        lines.append("No API endpoints inferred.")
        if not (url_inputs or form_inputs or report["dataAccess"]):
            lines.append("This file does not read URL or form input, and it does not load or save data.")
    else:
        lines.append("Proposed endpoints")
        lines.append("")
        for ep in report["endpoints"]:
            lines.append(f"{ep['method']} {ep['path']}")
            lines.append(f"  {ep['summary']}")
            if ep.get("fromFunction"):
                lines.append(f"  From function: {ep['fromFunction']}()")
            if ep.get("pathParams"):
                lines.append("  Path: " + ", ".join(_fmt_param(param) for param in ep["pathParams"]))
            if ep.get("queryParams"):
                lines.append("  Query: " + ", ".join(_fmt_param(param) for param in ep["queryParams"]))
            if ep.get("triggeredBy"):
                lines.append("  When: " + " or ".join(trigger["when"] for trigger in ep["triggeredBy"]))
            if ep.get("body"):
                lines.append("  Body: " + ", ".join(_fmt_param(param) for param in ep["body"]))
            if ep.get("response"):
                parts = []
                for key, spec in ep["response"].items():
                    fields = ", ".join(spec.get("fields") or ["*"])
                    mark = " (lookup, can be its own GET later)" if spec.get("lookup") else ""
                    parts.append(f"{key}: {fields}{mark}")
                lines.append("  Returns: " + "; ".join(parts))
            lines.append("")
    if report["notes"]:
        lines.append("Notes")
        for note in report["notes"]:
            lines.append(f"  - {note}")
    return "\n".join(lines).rstrip() + "\n"


def render_markdown(report):
    lines = ["# {}".format(report["source"]), ""]
    lines.append("Inferred HTTP API for a JavaScript client. The page's URL and form actions are separate endpoints from the data it loads on render.")
    lines.append("")
    url_inputs = report["inputs"]["url"]
    form_inputs = report["inputs"]["form"]
    if url_inputs or form_inputs:
        lines.append("## Inputs")
        lines.append("")
        lines.append("| Scope | Name | Type | Default |")
        lines.append("| --- | --- | --- | --- |")
        for row in url_inputs + form_inputs:
            lines.append("| {} | {} | {} | {} |".format(
                row["scope"],
                row["name"],
                row.get("type", ""),
                row.get("default", ""),
            ))
        lines.append("")
    if report["dataAccess"]:
        lines.append("## Data")
        lines.append("")
        for op in report["dataAccess"]:
            fields = ", ".join(op.get("fields") or []) or "*"
            if op.get("component"):
                action = "call {}.{}".format(op["component"], op.get("method", "")).strip(".")
            elif op.get("procedure"):
                action = "{} {}".format(op["operation"], op["procedure"])
            elif op.get("table") and op.get("name") and op["name"].lower() not in (op["table"].lower(), "query"):
                action = "{} {} from {}".format(op["operation"], op["name"], op["table"])
            else:
                action = "{} {}".format(op["operation"], op.get("table") or op.get("name") or "query")
            lines.append("- **{}** — {} [{}]".format(op["when"], action, fields))
        lines.append("")
    if not report["endpoints"]:
        lines.append("## Endpoints")
        lines.append("")
        lines.append("No API endpoints inferred.")
        lines.append("")
    else:
        lines.append("## Endpoints")
        lines.append("")
        for ep in report["endpoints"]:
            lines.append("### `{} {}`".format(ep["method"], ep["path"]))
            lines.append("")
            lines.append(ep["summary"])
            lines.append("")
            if ep.get("fromFunction"):
                lines.append("From function `{}()`.".format(ep["fromFunction"]))
                lines.append("")
            if ep.get("triggeredBy"):
                lines.append("**When**")
                lines.append("")
                for trigger in ep["triggeredBy"]:
                    lines.append("- {}".format(trigger["when"]))
                lines.append("")
            if ep.get("pathParams"):
                lines.append("**Path**")
                lines.append("")
                for param in ep["pathParams"]:
                    lines.append("- {}".format(_fmt_param(param)))
                lines.append("")
            if ep.get("queryParams"):
                lines.append("**Query**")
                lines.append("")
                for param in ep["queryParams"]:
                    lines.append("- {}".format(_fmt_param(param)))
                lines.append("")
            if ep.get("body"):
                lines.append("**Body**")
                lines.append("")
                for param in ep["body"]:
                    lines.append("- {}".format(_fmt_param(param)))
                lines.append("")
            if ep.get("response"):
                lines.append("**Returns**")
                lines.append("")
                for key, spec in ep["response"].items():
                    fields = ", ".join(spec.get("fields") or ["*"])
                    mark = " Lookup. This can be its own GET later." if spec.get("lookup") else ""
                    lines.append("- `{}`: {}{}".format(key, fields, mark))
                lines.append("")
    if report.get("unassigned"):
        lines.append("## Possible endpoints")
        lines.append("")
        lines.append("These branches test a form or URL field. Run this again in a terminal and answer whether each one should be an endpoint.")
        lines.append("")
        for item in report["unassigned"]:
            lines.append("### `{}`".format(item["source"]))
            lines.append("")
            if item.get("suggestedMethod"):
                lines.append("Suggested: `{} {}`".format(item["suggestedMethod"], item["suggestedPath"]))
            else:
                lines.append("Suggested path: `{}`".format(item["suggestedPath"]))
            lines.append("")
            if item.get("code"):
                lines.append("```cfm")
                lines.append(item["code"])
                lines.append("```")
                lines.append("")
    if report["notes"]:
        lines.append("## Notes")
        lines.append("")
        for note in report["notes"]:
            lines.append("- {}".format(note))
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _fmt_param(param):
    bits = [param["name"]]
    if param.get("type"):
        bits.append(param["type"])
    if "default" in param:
        bits.append(f"default {param['default']}")
    if param.get("source"):
        bits.append(param["source"])
    return bits[0] + (" (" + ", ".join(bits[1:]) + ")" if len(bits) > 1 else "")


_INCLUDE_TAG = re.compile(r"<cfinclude\b[^>]*>", re.I)
_DYN_TMPL = re.compile(
    r"^(?P<prefix>.*?)#\s*(?P<scope>url|form)\s*\.\s*(?P<var>[A-Za-z_][\w]*)\s*#(?P<suffix>[^#]*)$",
    re.I,
)


def _expand_dynamic_template(path, template, seen, notes):
    """Turn actions/#url.action#.cfm into one cfif per file in that folder."""
    match = _DYN_TMPL.match(template.replace("\\", "/"))
    if not match:
        return None
    prefix = match.group("prefix")
    scope = match.group("scope").lower()
    var = match.group("var")
    suffix = match.group("suffix").split("?")[0].strip()
    if suffix.lower() not in {".cfm", ".cfc", ""}:
        return None
    if not prefix and var.lower() not in _DISPATCHERS and not _command_verb(var):
        return None
    folder = (path.parent / prefix).resolve() if prefix else path.parent.resolve()
    if not folder.is_dir():
        notes.append("Did not find action folder {} for {}.{}.".format(prefix.strip("/") or ".", scope, var))
        return None
    ext = suffix or ".cfm"
    children = sorted(child for child in folder.glob("*" + ext) if child.is_file())
    if len(children) > 40:
        notes.append("Action folder {} has more than 40 files. Only the first 40 were read.".format(prefix.strip("/") or "."))
        children = children[:40]
    blocks = []
    for child in children:
        resolved = child.resolve()
        if resolved in seen or resolved == path.resolve():
            continue
        if '"' in child.stem or "'" in child.stem:
            continue
        seen.add(resolved)
        inner, inner_notes = _load_with_includes(child, seen)
        notes.extend(inner_notes)
        blocks.append('<cfif {}.{} EQ "{}">\n{}\n</cfif>'.format(scope, var, child.stem, inner))
    where = prefix.strip("/") or "."
    if blocks:
        notes.append("Read {} action file(s) from {} for {}.{}.".format(len(blocks), where, scope, var))
    else:
        notes.append("No action files in {} for {}.{}.".format(where, scope, var))
    return "\n".join(blocks)


def _load_with_includes(path, seen):
    """Pull relative cfinclude files into the page so their queries count."""
    content = path.read_text(encoding="utf-8", errors="ignore")
    notes = []

    def replace(match):
        template = extract_cf_attributes(match.group(0)).get("template", "").strip()
        if "#" in template:
            expanded = _expand_dynamic_template(path, template, seen, notes)
            if expanded is None:
                notes.append(f"Did not open include {template}. Its queries are not part of this result.")
                return match.group(0)
            return expanded
        if not template or template.startswith(("/", "http")):
            if template:
                notes.append(f"Did not open include {template}. Its queries are not part of this result.")
            return match.group(0)
        target = (path.parent / template).resolve()
        if target in seen:
            return " "
        if not target.is_file():
            notes.append(f"Did not find include {template}. Its queries are not part of this result.")
            return match.group(0)
        seen.add(target)
        inner, inner_notes = _load_with_includes(target, seen)
        notes.extend(inner_notes)
        return "\n" + inner + "\n"

    return _INCLUDE_TAG.sub(replace, content), notes


def analyze_file(path):
    file_path = Path(path)
    if not file_path.is_file():
        raise FileNotFoundError(f"File not found: {file_path}")
    content, include_notes = _load_with_includes(file_path, {file_path.resolve()})
    report = analyze_source(content, file_path.name)
    report["notes"] = include_notes + report["notes"]
    return report


def _is_docgen_tree(docs):
    if not docs.is_dir():
        return False
    for path in docs.rglob("*.md"):
        if path.name.endswith((".cfm.md", ".cfc.md", ".cfml.md")):
            return True
    return False


def _docgen_api_path(source):
    """Put the report in the same docs tree cf_docgen.py writes."""
    target = Path(source).resolve()
    exact = None
    outermost = None
    cursor = target.parent if target.is_file() else target
    for _ in range(20):
        docs = cursor / "docs"
        try:
            rel = target.relative_to(cursor)
        except ValueError:
            rel = Path(target.name)
        api = docs / rel.parent / (target.stem + ".api.md")
        sibling = docs / rel.parent / (rel.name + ".md")
        if sibling.is_file():
            exact = api
            break
        if _is_docgen_tree(docs):
            outermost = api
        if (cursor / ".git").exists():
            break
        parent = cursor.parent
        if parent == cursor:
            break
        cursor = parent
    dest = exact or outermost
    if dest is None:
        base = target.parent if target.is_file() else target
        dest = base / "docs" / (target.stem + ".api.md")
    dest.parent.mkdir(parents=True, exist_ok=True)
    return dest


def _snippet_plan(snippet, source_name):
    """Guess a method, path, and inputs for a highlighted block."""
    report = analyze_source(snippet, source_name)
    method = ""
    path = ""
    summary = "Highlighted block."
    arguments = []
    for item in report.get("unassigned") or []:
        if item.get("kind") != "call":
            continue
        method = item.get("suggestedMethod") or "POST"
        path = item.get("suggestedPath") or ""
        summary = "Runs when {}.".format(item.get("when") or item.get("source"))
        arguments = item.get("arguments") or []
        break
    if not method and report.get("endpoints"):
        chosen = report["endpoints"][0]
        method = chosen.get("method") or "POST"
        path = chosen.get("path") or ""
        summary = chosen.get("summary") or summary
        arguments = (chosen.get("pathParams") or []) + (chosen.get("queryParams") or []) + (chosen.get("body") or [])
    if not method:
        for item in report.get("unassigned") or []:
            method = item.get("suggestedMethod") or "POST"
            path = item.get("suggestedPath") or ""
            summary = "Runs when {}.".format(item.get("when") or item.get("source"))
            break
    params = []
    if arguments and "source" in arguments[0] and arguments[0].get("name"):
        for arg in arguments:
            params.append({"name": arg["name"], "source": arg.get("source") or arg["name"]})
    else:
        for arg in _args_from_text(snippet):
            params.append({"name": arg["name"], "source": arg["source"]})
    if not params:
        for row in report["inputs"]["url"] + report["inputs"]["form"]:
            params.append({"name": row["name"], "source": "{}.{}".format(row["scope"], row["name"])})
    if not method:
        method = "POST" if any(param["source"].startswith("form.") for param in params) else "GET"
    if not path:
        resource = _resource_from_file(source_name) or "resource"
        path = "/" + resource
        for param in params:
            if _is_id_name(param["name"]):
                path += "/{" + param["name"] + "}"
                break
    return method, path, summary, params


def _render_endpoint_block(endpoint, code):
    lines = ["### `{} {}`".format(endpoint["method"], endpoint["path"]), ""]
    lines.append(endpoint.get("summary") or "Highlighted block.")
    lines.append("")
    lines.append("Added from a highlighted block.")
    lines.append("")
    if code.strip():
        lines.append("```cfm")
        lines.append(code.strip())
        lines.append("```")
        lines.append("")
    for label, key in (("Path", "pathParams"), ("Query", "queryParams"), ("Body", "body")):
        if not endpoint.get(key):
            continue
        lines.append("**{}**".format(label))
        lines.append("")
        for param in endpoint[key]:
            lines.append("- {}".format(_fmt_param(param)))
        lines.append("")
    return "\n".join(lines)


def _insert_endpoint_block(existing, block):
    addition = "\n" + block
    for marker in ("\n## Possible endpoints", "\n## Notes"):
        if marker in existing:
            return existing.replace(marker, addition + marker, 1)
    if "## Endpoints" not in existing:
        existing = existing.rstrip() + "\n\n## Endpoints\n"
    return existing.rstrip() + "\n" + addition


def add_highlighted_endpoint(source, snippet, out=None, read_line=None):
    """Ask for the method and path, then add the highlighted block to the API doc."""
    snippet = snippet or ""
    if not snippet.strip():
        print("Select a block of code first, then run this again.", flush=True)
        return 1
    source_path = Path(source)
    source_name = source_path.name
    method, path, summary, params = _snippet_plan(snippet, source_name)
    if read_line is None:
        if not sys.stdin.isatty():
            read_line = None
        else:
            read_line = input
    print("", flush=True)
    print(snippet.strip(), flush=True)
    print("", flush=True)
    print("This should be an endpoint.", flush=True)
    print("Suggested: {} {}".format(method, path), flush=True)
    if read_line is not None:
        entered = read_line("Method (GET, POST, PUT, PATCH, DELETE) [{}]: ".format(method)).strip().upper()
        if entered:
            method = entered
        if method not in _HTTP_METHODS:
            print("Need a method of GET, POST, PUT, PATCH, or DELETE.", flush=True)
            return 1
        entered_path = read_line("Path [{}]: ".format(path)).strip()
        if entered_path:
            path = entered_path if entered_path.startswith("/") else "/" + entered_path
    endpoint = {
        "method": method,
        "path": path,
        "summary": summary,
        "assigned": True,
        "triggeredBy": [{"source": "selection", "value": "", "when": "a highlighted block"}],
    }
    _apply_param_slots(endpoint, method, path, params)
    print("", flush=True)
    if endpoint.get("pathParams"):
        print("Path: {}".format(", ".join(param["name"] for param in endpoint["pathParams"])), flush=True)
    if endpoint.get("queryParams"):
        print("Query: {}".format(", ".join(param["name"] for param in endpoint["queryParams"])), flush=True)
    if endpoint.get("body"):
        print("Body: {}".format(", ".join(param["name"] for param in endpoint["body"])), flush=True)
    if not endpoint.get("pathParams") and not endpoint.get("queryParams") and not endpoint.get("body"):
        print("No form or URL inputs in that block.", flush=True)
    if read_line is not None:
        answer = read_line("Write this endpoint? [Y/n] ").strip().lower()
        if answer in {"n", "no"}:
            print("Left the API doc unchanged.", flush=True)
            return 0
    dest = markdown_path(source, out)
    block = _render_endpoint_block(endpoint, snippet)
    if dest.exists():
        text = _insert_endpoint_block(dest.read_text(encoding="utf-8"), block)
    else:
        text = "# {}\n\n## Endpoints\n\n{}".format(source_name, block)
    if not text.endswith("\n"):
        text += "\n"
    dest.write_text(text, encoding="utf-8")
    print("Wrote {}".format(dest), flush=True)
    return 0


def markdown_path(source, out=None):
    source_path = Path(source)
    if not out:
        return _docgen_api_path(source_path)
    dest = Path(out)
    if out.endswith(("/", "\\")) or dest.is_dir():
        dest.mkdir(parents=True, exist_ok=True)
        return dest / (source_path.stem + ".api.md")
    dest.parent.mkdir(parents=True, exist_ok=True)
    return dest


def main(argv):
    args = list(argv)
    as_json = False
    to_stdout = False
    as_endpoint = False
    out = None
    snippet = None
    if "--json" in args:
        as_json = True
        args.remove("--json")
    if "--stdout" in args:
        to_stdout = True
        args.remove("--stdout")
    if "--as-endpoint" in args:
        as_endpoint = True
        index = args.index("--as-endpoint")
        if index + 1 < len(args) and not args[index + 1].startswith("--"):
            snippet = args[index + 1]
            del args[index:index + 2]
        else:
            del args[index]
            snippet = os.environ.get("CF_ENDPOINT_CODE", "")
    if "--out" in args:
        index = args.index("--out")
        if index + 1 >= len(args):
            print("Usage: python cf_api.py <file.cfm> [--out file.md] [--stdout] [--json] [--as-endpoint]", flush=True)
            return 1
        out = args[index + 1]
        del args[index:index + 2]
    if not args:
        print("Usage: python cf_api.py <file.cfm> [--out file.md] [--stdout] [--json] [--as-endpoint]", flush=True)
        return 1
    if as_endpoint:
        if not Path(args[0]).is_file():
            print("File not found: {}".format(args[0]), file=sys.stderr, flush=True)
            return 1
        return add_highlighted_endpoint(args[0], snippet or "", out)
    try:
        report = analyze_file(args[0])
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr, flush=True)
        return 1
    prompt_for_unassigned(report)
    if as_json:
        print(json.dumps(report, indent=2))
        return 0
    text = render_markdown(report)
    if to_stdout:
        print(text, end="")
        return 0
    dest = markdown_path(args[0], out)
    dest.write_text(text, encoding="utf-8")
    print("Wrote {}".format(dest))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
