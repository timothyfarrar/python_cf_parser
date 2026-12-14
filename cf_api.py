"""
Infer the HTTP API a server-rendered ColdFusion page would become.

A .cfm page usually does three jobs in one request: read URL and form
input, load or save data, and render HTML. This module keeps the first two
and proposes the endpoints a JavaScript app would call instead.

    python cf_api.py page.cfm
    python cf_api.py page.cfm --json
"""

import json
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
    procs = []
    invokes = []

    for event in events:
        name = event["name"]
        attrs = event["attrs"]
        if name == "cffunction":
            continue
        if any(start <= event["pos"] < end for start, end in function_ranges):
            continue

        if name == "cfif" and not event["close"]:
            stack.append("submit" if _is_submit_guard(event["raw"]) else "open")
            continue
        if name == "cfelseif" and not event["close"]:
            if stack:
                stack[-1] = "submit" if _is_submit_guard(event["raw"]) else "open"
            continue
        if name == "cfelse" and not event["close"]:
            if stack and stack[-1] == "submit":
                stack[-1] = "display"
            continue
        if name == "cfif" and event["close"]:
            if stack:
                stack.pop()
            continue

        on_submit = "submit" in stack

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
            notes.append(f"After this request the page redirects to {attrs.get('url', 'another page')}.")
            continue
        if name == "cfhttp" and not event["close"]:
            notes.append(
                f"The page calls an external URL ({attrs.get('url', 'http')}). "
                "That stays a server-side call, not a browser endpoint."
            )
            continue

        if name == "cfquery" and not event["close"]:
            shape = _parse_sql(event["body"])
            _note_binds(shape, inputs, defaults, types)
            data_ops.append(_query_op(shape, attrs, on_submit, "cfquery"))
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
                "on_submit": on_submit,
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
            data_ops.append(_finish_proc(procs.pop()))
            continue

        if name == "cfinvoke" and not event["close"]:
            op = _invoke_op(event["raw"], attrs, on_submit, inputs, defaults, types)
            if event["raw"].rstrip().endswith("/>"):
                data_ops.append(op)
            else:
                invokes.append(op)
            continue
        if name == "cfinvokeargument" and not event["close"] and invokes:
            _add_invoke_argument(invokes[-1], event["raw"], inputs, defaults, types)
            continue
        if name == "cfinvoke" and event["close"] and invokes:
            data_ops.append(invokes.pop())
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
            continue

        if name == "cfscript" and not event["close"]:
            for shape in _query_executes(event["body"]):
                _note_binds(shape, inputs, defaults, types)
                data_ops.append(_query_op(shape, {}, on_submit, "queryExecute"))

    if re.search(r"\bsession\s*\.\s*[A-Za-z_]", content, re.I):
        notes.append(
            "The page reads session data. A JavaScript client should send a credential, "
            "and the API should load that user on the server."
        )

    page_inputs = [
        row for row in inputs.values()
        if not (row["scope"] == "form" and row["name"].lower() in _MODE_PARAMS)
    ]
    reads = [op for op in data_ops if op["kind"] == "read" and not op["on_submit"]]
    submit_reads = [op for op in data_ops if op["kind"] == "read" and op["on_submit"]]
    writes = [op for op in data_ops if op["kind"] == "write"]
    if not reads and submit_reads and not writes:
        reads = submit_reads
        submit_reads = []

    foreign_post = _foreign_form(forms, source_name) and not writes
    endpoints = []
    if reads or (page_inputs and not writes and not foreign_post):
        endpoints.append(_read_endpoint(
            reads, page_inputs, defaults, types, output_queries, source_name,
            include_form_filters=not writes,
            forms=forms,
        ))
    endpoints.extend(_write_endpoints(
        writes, page_inputs, defaults, types, submit_reads, source_name,
    ))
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
    item = {
        "name": op.get("result") or op.get("name", ""),
        "operation": op.get("verb", ""),
        "table": op.get("table", ""),
        "fields": op.get("columns") or op.get("set_columns") or [],
        "when": "save" if write else ("after submit" if op.get("on_submit") else "page load"),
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


def _read_endpoint(reads, page_inputs, defaults, types, output_queries, source_name, include_form_filters, forms):
    url_inputs = [row for row in page_inputs if row["scope"] == "url"]
    form_inputs = [row for row in page_inputs if row["scope"] == "form"]
    primary = _primary_read(reads, output_queries)
    bind_types = {}
    for op in reads:
        bind_types.update(op.get("types") or {})

    if primary and primary.get("verb") == "SELECT":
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
    query_params = []
    for row in url_inputs:
        if row["name"].lower() in used_ids or row["name"].lower() in _MODE_PARAMS:
            continue
        query_params.append(_typed(row["name"], "url", defaults, types, bind_types))

    search_form = any((form.get("method") or "").lower() == "get" for form in forms)
    if include_form_filters:
        bound_form = set()
        for op in reads:
            for bind in op.get("binds") or []:
                scope, var = _split_bind(bind)
                if scope == "form":
                    bound_form.add(var.lower())
        for row in form_inputs:
            if row["name"].lower() in _MODE_PARAMS:
                continue
            if bound_form and row["name"].lower() not in bound_form and not search_form:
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
        "pathParams": path_params,
        "queryParams": query_params,
        "response": response,
        "evidence": [
            f"{op.get('source', 'query')} {op.get('name', '')}".strip()
            for op in reads
        ] or ["page inputs"],
    }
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
        path = "/" + resource
        path_params = []
        id_names = set()
        if method != "POST":
            for scope, ident in id_pairs:
                path += "/{" + ident + "}"
                path_params.append(_typed(ident, scope, defaults, types, bind_types))
                id_names.add(ident.lower())

        candidates = []
        if op.get("verb") == "INSERT":
            for col in op.get("columns") or []:
                if re.fullmatch(r"[A-Za-z_]\w*", col):
                    candidates.append(col)
        candidates.extend(op.get("set_columns") or [])
        for bind in binds:
            scope, var = _split_bind(bind)
            if scope == "form":
                candidates.append(var)
        if not candidates and op.get("verb") != "DELETE":
            candidates = [row["name"] for row in form_inputs]

        body = []
        body_seen = set()
        for name in candidates:
            if name.lower() in body_seen or name.lower() in _MODE_PARAMS:
                continue
            if name.lower() in id_names and method != "POST":
                continue
            body_seen.add(name.lower())
            body.append(_typed(name, "form", defaults, types, bind_types))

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

        endpoint = {
            "method": method,
            "path": path,
            "summary": summary,
            "pathParams": path_params,
            "body": body,
            "operations": [f"{verb} {table}".strip()],
        }
        if submit_reads:
            endpoint["response"] = {
                (read.get("result") or read.get("name") or "result"): {"fields": read.get("columns") or ["*"]}
                for read in submit_reads
            }
        endpoints.append(endpoint)
    return endpoints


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
    path_params = []
    query_params = []
    body = []
    for arg in arguments:
        item = {"name": arg["name"], "source": f"arguments.{arg['name']}"}
        mapped = _sql_type(arg.get("type", ""))
        if mapped:
            item["type"] = mapped
        elif arg.get("type"):
            item["type"] = arg["type"]
        if arg.get("default") is not None:
            item["default"] = arg["default"]
        if method in ("GET", "PUT", "DELETE") and _is_id_name(arg["name"]):
            path += "/{" + arg["name"] + "}"
            path_params.append(item)
        elif method == "GET":
            query_params.append(item)
        else:
            body.append(item)

    endpoint = {
        "method": method,
        "path": path,
        "summary": f"Component function {fname}().",
        "pathParams": path_params,
        "fromFunction": fname,
        "evidence": [f"cffunction {fname} access={access}"],
    }
    if method == "GET":
        endpoint["queryParams"] = query_params
    elif body:
        endpoint["body"] = body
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


def _load_with_includes(path, seen):
    """Pull relative cfinclude files into the page so their queries count."""
    content = path.read_text(encoding="utf-8", errors="ignore")
    notes = []

    def replace(match):
        template = extract_cf_attributes(match.group(0)).get("template", "").strip()
        if not template or template.startswith(("#", "/", "http")):
            if template:
                notes.append(f"Did not open include {template}. Its queries are not part of this result.")
            return " "
        target = (path.parent / template).resolve()
        if target in seen:
            return " "
        if not target.is_file():
            notes.append(f"Did not find include {template}. Its queries are not part of this result.")
            return " "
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


def main(argv):
    args = list(argv)
    as_json = False
    if "--json" in args:
        as_json = True
        args.remove("--json")
    if not args:
        print("Usage: python cf_api.py <file.cfm> [--json]", flush=True)
        return 1
    try:
        report = analyze_file(args[0])
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr, flush=True)
        return 1
    if as_json:
        print(json.dumps(report, indent=2))
    else:
        print(render_text(report), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
