import html
import re
from cf_sql import summarize_sql_block

def clean_expr(expr):
    text = html.unescape(expr).replace("\xa0", " ")
    return re.sub(r"\s+", " ", text).strip()

def cf_to_java_expr(expr):
    text = clean_expr(expr)
    text = text.replace("##", "\x00HASH\x00")

    def repl_quoted(m):
        inner = m.group(1) if m.group(1) is not None else m.group(2)
        if "#" not in inner:
            return f'"{inner.replace(chr(34), chr(92) + chr(34))}"'
        parts = re.split(r"#([^#]+)#", inner)
        out = []
        for idx, part in enumerate(parts):
            if idx % 2 == 0:
                if part:
                    out.append(f'"{part.replace(chr(34), chr(92) + chr(34))}"')
            else:
                out.append(part.strip())
        return " + ".join(out) if out else '""'

    text = re.sub(r'"((?:[^"\\]|\\.)*)"|\x27((?:[^\x27\\]|\\.)*)\x27', repl_quoted, text)
    text = re.sub(r"#([^#\s][^#]*?)#", r"\1", text)
    return text.replace("\x00HASH\x00", "#")

def parse_tag_attrs(tag_str):
    attrs = {}
    attr_rx = re.compile(
        r'(\w+)\s*=\s*(?:"((?:[^"]|"")*)"|\x27((?:[^\x27]|\x27\x27)*)\x27)',
        re.S,
    )
    for m in attr_rx.finditer(tag_str):
        key = m.group(1).lower()
        val = m.group(2).replace('""', '"') if m.group(2) is not None else m.group(3).replace("''", "'")
        attrs[key] = clean_expr(val)
    return attrs

def strip_outer_cf_tag(tag_str, tag_name):
    inner = re.sub(rf"^<{tag_name}\b\s*", "", tag_str.strip(), flags=re.I)
    inner = re.sub(r"/?>\s*$", "", inner)
    return clean_expr(inner)


# Paired CF tags that may wrap attributes inside an HTML tag:
# <select name="s" <cfif cond>disabled="disabled"</cfif>>
_PAIRED_CF_TAGS = {
    "cfif", "cfloop", "cfoutput", "cfquery", "cftry", "cfswitch",
    "cfscript", "cfsavecontent", "cfmail", "cfhttp", "cfform",
    "cftransaction", "cflock", "cfthread",
}


def _consume_markup_tag(code, i, n):
    """i points at '<'. Return the index just after this tag's closing '>'."""
    j = i + 1
    quote = None
    in_hash = False
    paren_depth = 0
    while j < n:
        c2 = code[j]
        if quote:
            if c2 == quote:
                if j + 1 < n and code[j + 1] == quote:
                    j += 2
                    continue
                quote = None
            j += 1
            continue
        if c2 in ('"', "'"):
            quote = c2
        elif c2 == "#":
            in_hash = not in_hash
        elif c2 == "(":
            paren_depth += 1
        elif c2 == ")":
            paren_depth = max(0, paren_depth - 1)
        elif c2 == "<" and not in_hash and paren_depth == 0 and re.match(r"</?cf\w+", code[j:], re.I):
            new_j = _consume_cf_tag_span(code, j, n)
            j = new_j if new_j > j else j + 1
            continue
        elif c2 == ">" and not in_hash and paren_depth == 0:
            return j + 1
        j += 1
    return n


def _consume_cf_tag_span(code, start, n):
    """start points at '<cf...>'. Return the index after the tag, or after its matching close."""
    m = re.match(r"<(/?)(cf\w+)", code[start:], re.I)
    if not m:
        return _consume_markup_tag(code, start, n)
    is_close = bool(m.group(1))
    tag = m.group(2).lower()
    tag_end = _consume_markup_tag(code, start, n)
    if is_close or tag not in _PAIRED_CF_TAGS:
        return tag_end

    depth = 1
    i = tag_end
    open_rx = re.compile(rf"<{tag}\b", re.I)
    close_rx = re.compile(rf"</{tag}\b[^>]*>", re.I)
    while i < n and depth > 0:
        next_open = open_rx.search(code, i)
        next_close = close_rx.search(code, i)
        if not next_close:
            return tag_end
        if next_open and next_open.start() < next_close.start():
            depth += 1
            i = _consume_markup_tag(code, next_open.start(), n)
        else:
            depth -= 1
            i = next_close.end()
    return i


def strip_inline_cf_blocks(tag_str):
    """Remove <cfif>...</cfif> (and other paired CF blocks) embedded in a tag."""
    out = []
    i = 0
    n = len(tag_str)
    while i < n:
        if re.match(r"<cf\w+", tag_str[i:], re.I):
            end = _consume_cf_tag_span(tag_str, i, n)
            if end <= i:
                out.append(tag_str[i])
                i += 1
            else:
                i = end
            continue
        out.append(tag_str[i])
        i += 1
    return "".join(out)


def _render_inline_fragment(text):
    """Turn attribute text into a note, expanding nested <cfif> blocks in place."""
    out = []
    i = 0
    n = len(text)
    while i < n:
        m = re.search(r"<cfif\b", text[i:], re.I)
        if not m:
            out.append(text[i:])
            break
        out.append(text[i:i + m.start()])
        start = i + m.start()
        end = _consume_cf_tag_span(text, start, n)
        if end <= start:
            out.append(text[start:])
            break
        out.append(_summarize_cfif_block(text[start:end]))
        i = end
    return clean_expr("".join(out))


def _summarize_cfif_block(block):
    open_end = _consume_markup_tag(block, 0, len(block))
    cond = strip_outer_cf_tag(block[:open_end], "cfif")
    rest = re.sub(r"</cfif\b[^>]*>\s*$", "", block[open_end:], flags=re.I)

    branches = []
    current_cond = cond
    buf = []
    i = 0
    while i < len(rest):
        if re.match(r"<cfelseif\b|<cfelse\b", rest[i:], re.I):
            branches.append((current_cond, _render_inline_fragment("".join(buf))))
            tag_end = _consume_markup_tag(rest, i, len(rest))
            tag = rest[i:tag_end]
            if re.match(r"<cfelseif\b", tag, re.I):
                current_cond = strip_outer_cf_tag(tag, "cfelseif")
            else:
                current_cond = None
            buf = []
            i = tag_end
            continue
        buf.append(rest[i])
        i += 1
    branches.append((current_cond, _render_inline_fragment("".join(buf))))

    parts = []
    for idx, (branch_cond, body) in enumerate(branches):
        body = body.strip()
        if branch_cond is None:
            parts.append(f"else {body}".strip())
        elif idx == 0:
            parts.append(f"if ({branch_cond}) {body}".strip())
        else:
            parts.append(f"else if ({branch_cond}) {body}".strip())
    return " ".join(p for p in parts if p)


def describe_inline_cf_blocks(tag_str):
    """Describe <cfif> attribute logic embedded inside an HTML tag."""
    notes = []
    i = 0
    n = len(tag_str)
    while i < n:
        m = re.search(r"<cfif\b", tag_str[i:], re.I)
        if not m:
            break
        start = i + m.start()
        end = _consume_cf_tag_span(tag_str, start, n)
        if end <= start:
            break
        notes.append(_summarize_cfif_block(tag_str[start:end]))
        i = end
    return [note for note in notes if note]


def scan_tokens(code):
    n = len(code)
    i = 0
    while i < n:
        if code[i] == "<":
            # Skip HTML comments <!-- ... --> and <!DOCTYPE ...> declarations
            if code.startswith("<!--", i):
                end_c = code.find("-->", i + 4)
                i = (end_c + 3) if end_c != -1 else n
                continue
            if re.match(r"<!doctype\b", code[i:], re.I):
                end_d = code.find(">", i + 9)
                i = (end_d + 1) if end_d != -1 else n
                continue

            # 1. Full <cfscript>...</cfscript> block
            sm = re.match(r"<cfscript\b[^>]*>", code[i:], re.I)
            if sm:
                inner_start = i + sm.end()
                end_s = re.search(r"</cfscript\s*>", code[inner_start:], re.I)
                if end_s:
                    yield ("cfscript", code[inner_start : inner_start + end_s.start()])
                    i = inner_start + end_s.end()
                    continue

            # 2. Full <cfquery>...</cfquery> block
            qm = re.match(r"<cfquery\b", code[i:], re.I)
            if qm:
                end_q = re.search(r"</cfquery\s*>", code[i:], re.I)
                if end_q:
                    yield ("query", code[i : i + end_q.end()])
                    i += end_q.end()
                    continue

            # 3. CFML & HTML UI tags (track quotes ONLY inside the tag)
            tm = re.match(
                r"</?(cf\w+|form|input|select|option|textarea|button|table|tr|th|td|label|h[1-6]|div|span|body|title|meta|link|hr|iframe|a)\b",
                code[i:],
                re.I,
            )
            if tm:
                j = _consume_markup_tag(code, i, n)
                tag_name_low = tm.group(1).lower()
                kind = "cf_tag" if tag_name_low.startswith("cf") else "html_tag"
                raw_tag = code[i:j]

                # Keep a simple text body on the opening tag and do not scan it again.
                _simple_body = {
                    "option", "title", "span", "label", "th", "td",
                    "h1", "h2", "h3", "h4", "h5", "h6",
                }
                if kind == "html_tag" and not raw_tag.startswith("</") and tag_name_low in _simple_body:
                    body_m = re.match(rf"([^<]*)</{tag_name_low}\s*>", code[j:], re.I | re.S)
                    if body_m:
                        inner_txt = clean_expr(body_m.group(1))
                        if inner_txt:
                            raw_tag = f"{raw_tag}__TEXT__{inner_txt}"
                        yield (kind, raw_tag)
                        i = j + body_m.end()
                        continue

                yield (kind, raw_tag)
                i = j
                continue
        # 4. Literal template text between tags (ignore whitespace-only gaps).
        if code[i] not in "<#":
            j = i
            while j < n and code[j] not in "<#":
                j += 1
            chunk = clean_expr(code[i:j])
            if chunk:
                yield ("text", chunk)
            i = j
            continue
        # 5. Capture standalone #expression# output bindings in template body (e.g., #Q1.NoticeText#)
        if code[i] == "#" and (i + 1 < n and code[i + 1] != "#"):
            end_h = code.find("#", i + 1)
            if end_h != -1 and "\n" not in code[i:end_h]:
                expr_txt = clean_expr(code[i + 1 : end_h])
                if expr_txt:
                    yield ("cf_expr", expr_txt)
                i = end_h + 1
                continue
        i += 1

_SCRIPT_CONTROL = {"if", "elseif", "for", "while", "catch", "switch", "function", "foreach"}
_FACTORY_RE = re.compile(
    r"(?P<var>var\s+)?(?P<lhs>[A-Za-z_][\w.]*)\s*=\s*(?:(?:request|application|variables|this|caller)\.)?objFactory\.new\s*\(\s*(['\"])(?P<path>.*?)\3\s*\)",
    re.I,
)
_CREATE_RE = re.compile(
    r"createObject\s*\(\s*(['\"])component\1\s*,\s*(['\"])(?P<path>.*?)\2\s*\)",
    re.I,
)


def rewrite_factory(text):
    def factory_repl(m):
        var = m.group("var") or ""
        return f'{var}{m.group("lhs")} = beanFactory.getBean("{m.group("path")}")'

    text = _FACTORY_RE.sub(factory_repl, text)
    return _CREATE_RE.sub(lambda m: f'beanFactory.getBean("{m.group("path")}")', text)


def _lex_script(text):
    tokens = []
    i = 0
    n = len(text)
    while i < n:
        if text[i].isspace():
            i += 1
            continue
        if text.startswith("//", i):
            end = text.find("\n", i)
            comment = text[i: n if end == -1 else end].strip()
            tokens.append(("comment", comment))
            i = n if end == -1 else end
            continue
        if text[i] in ("'", '"'):
            quote = text[i]
            j = i + 1
            buf = [quote]
            while j < n:
                if text[j] == quote:
                    if j + 1 < n and text[j + 1] == quote:
                        buf.append(quote)
                        buf.append(quote)
                        j += 2
                        continue
                    buf.append(quote)
                    j += 1
                    break
                buf.append(text[j])
                j += 1
            tokens.append(("str", "".join(buf)))
            i = j
            continue
        matched = False
        for op in ("===", "==", "!=", "<=", ">=", "&&", "||", "+=", "-=", "&=", "++", "--", "?:", "=>"):
            if text.startswith(op, i):
                tokens.append(("op", op))
                i += len(op)
                matched = True
                break
        if matched:
            continue
        if text[i] in "{}()[];,":
            tokens.append(("punct", text[i]))
            i += 1
            continue
        if text[i] in "=+-*/%<>&!?:":
            tokens.append(("op", text[i]))
            i += 1
            continue
        m = re.match(r"[A-Za-z_][\w.]*|\d+(?:\.\d+)?", text[i:])
        if m:
            tokens.append(("word", m.group(0)))
            i += len(m.group(0))
            continue
        tokens.append(("word", text[i]))
        i += 1
    return tokens


def _join_script(tokens):
    parts = []
    prev = None
    for kind, val in tokens:
        if kind == "op" and val in ("++", "--"):
            parts.append(val)
        elif kind == "op":
            parts.append(" " + val + " ")
        elif kind == "punct" and val == ",":
            parts.append(",")
        elif kind == "punct" and val in (")", "]", ";"):
            parts.append(val)
        elif kind == "punct" and val == "(":
            prev_word = prev[1].lower() if prev and prev[0] == "word" else ""
            if prev_word in _SCRIPT_CONTROL and parts and not parts[-1].endswith(" "):
                parts.append(" ")
            parts.append("(")
        elif kind == "punct" and val == "{":
            if parts and not parts[-1].endswith(" "):
                parts.append(" ")
            parts.append("{")
        elif kind == "punct" and val == "[":
            parts.append("[")
        else:
            if parts and not parts[-1].endswith(("(", "[", " ")):
                parts.append(" ")
            parts.append(val)
        prev = (kind, val)
    text = "".join(parts)
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\s+,", ",", text)
    text = re.sub(r"\(\s+", "(", text)
    text = re.sub(r"\s+\)", ")", text)
    text = re.sub(r"\[\s+", "[", text)
    text = re.sub(r"\s+\]", "]", text)
    return text.strip()


def format_cfscript(text):
    """Re-indent a CFScript island so a one-line legacy block stays readable."""
    tokens = _lex_script(text)
    lines = []
    buf = []
    rel = 0
    paren = 0
    bracket = 0
    i = 0
    n = len(tokens)

    def flush():
        nonlocal buf
        rendered = _join_script(buf)
        if rendered:
            lines.append((rel, rendered))
        buf = []

    while i < n:
        kind, val = tokens[i]
        if kind == "comment":
            if buf:
                flush()
            lines.append((rel, val))
            i += 1
            continue
        if kind == "punct" and val == "{":
            buf.append((kind, val))
            flush()
            rel += 1
            i += 1
            continue
        if kind == "punct" and val == "}":
            if buf:
                flush()
            rel = max(0, rel - 1)
            nxt = tokens[i + 1] if i + 1 < n else None
            if nxt and nxt[0] == "word" and nxt[1].lower() in ("else", "catch", "finally"):
                buf = [("punct", "}")]
                i += 1
                continue
            lines.append((rel, "}"))
            i += 1
            continue
        if kind == "punct" and val == "(":
            paren += 1
        elif kind == "punct" and val == ")" :
            paren = max(0, paren - 1)
        elif kind == "punct" and val == "[":
            bracket += 1
        elif kind == "punct" and val == "]":
            bracket = max(0, bracket - 1)
        elif kind == "punct" and val == ";" and paren == 0 and bracket == 0:
            buf.append((kind, val))
            flush()
            i += 1
            continue
        buf.append((kind, val))
        i += 1
    if buf:
        flush()
    return lines


def normalize_statement(expr):
    parts = format_cfscript(expr)
    if not parts:
        return clean_expr(expr)
    text = " ".join(line for _, line in parts).strip()
    return text


def _quoted(val):
    return '"' + str(val).replace('"', '\\"') + '"'


def _param_default(val):
    """cfparam defaults are quoted attributes: bare words are strings, #expr# stays an expression."""
    text = (val if val is not None else "null").strip()
    if text == "":
        return '""'
    if re.search(r"#.+#", text):
        return re.sub(r"#([^#]+)#", r"\1", text).strip()
    if re.fullmatch(r"-?\d+(?:\.\d+)?", text) or text.lower() in ("true", "false", "null"):
        return text
    if re.match(r"[A-Za-z_][\w.]*\s*\(", text):
        return text
    return _quoted(text)


def _row_bounds(attrs):
    bits = []
    if "startrow" in attrs or "endrow" in attrs:
        bits.append(f"rows {attrs.get('startrow', '1')}..{attrs.get('endrow', 'end')}")
    if "maxrows" in attrs:
        bits.append(f"limit {attrs['maxrows']}")
    return (" " + " ".join(bits)) if bits else ""


def _query_header(attrs, sql_lines):
    name = attrs.get("name") or attrs.get("result") or "query"
    first = ""
    for line in sql_lines:
        word = line.strip().split(" ", 1)[0].upper()
        if word in ("IF", "ELSE"):
            continue
        first = word
        break
    label = "QueryResult" if first in ("INSERT", "UPDATE", "DELETE", "EXEC", "EXECUTE") else "ResultSet"
    if attrs.get("dbtype", "").lower() == "query":
        call = "queryOfQueries()"
    else:
        args = []
        if attrs.get("datasource"):
            args.append(_quoted(attrs["datasource"]))
        for key in ("maxrows", "cachedwithin", "timeout"):
            if attrs.get(key):
                args.append(f"{key}={attrs[key]}")
        call = f"query({', '.join(args)})"
    return f"{label} {name} = {call}"


def _tag_is_block(raw):
    return not raw.rstrip().endswith("/>")


def _fold_invoke_arguments(tokens):
    """Pull <cfinvokeargument> tags onto the opening <cfinvoke> so the call stays one statement."""
    folded = []
    i = 0
    while i < len(tokens):
        tkind, raw = tokens[i]
        if tkind == "cf_tag" and re.match(r"<cfinvoke\b", raw, re.I):
            args = []
            j = i + 1
            while j < len(tokens):
                nkind, nraw = tokens[j]
                if nkind == "cf_tag" and re.match(r"<cfinvokeargument\b", nraw, re.I):
                    args.append(nraw)
                    j += 1
                    continue
                break
            if args:
                raw = raw + "\n" + "\n".join(args)
            folded.append((tkind, raw))
            i = j
            continue
        folded.append((tkind, raw))
        i += 1
    return folded


def generate_pseudocode_and_story(code_block, name, kind="function", url_vars=None, form_vars=None, hint="", args=None):
    url_vars = url_vars or []
    form_vars = form_vars or []
    args = args or []

    cleaned = re.sub(r"<!---.*?--->", "", code_block, flags=re.S)
    cleaned = re.sub(r"/\*.*?\*/", "", cleaned, flags=re.S)
    # keep // in HTML/URLs
    cleaned = re.sub(r"&nbsp;?", r"\\u00A0", cleaned, flags=re.I).replace("\xa0", r"\u00A0")

    steps = []
    actions = set()
    mutated_props = set()
    has_return = False
    indent = 0
    loop_modes = []
    output_modes = []

    def add_step(text, level=None):
        lvl = indent if level is None else max(0, level)
        steps.append(("    " * lvl) + cf_to_java_expr(text))

    def add_kept_line(text, level=None):
        """Keep a line exactly as formatted. Used for SQL so comments and quote rewriting stay off it."""
        lvl = indent if level is None else max(0, level)
        steps.append(("    " * lvl) + text)

    def process_cfscript_text(script_text):
        nonlocal has_return
        for rel, line in format_cfscript(script_text):
            if re.match(r"^return\b", line, re.I):
                has_return = True
            if line.lstrip().startswith("//"):
                add_kept_line(line.strip(), indent + rel)
            else:
                add_kept_line(cf_to_java_expr(rewrite_factory(line)), indent + rel)

    tokens = _fold_invoke_arguments(list(scan_tokens(cleaned)))

    # If file/function has CFML tags, process tag stream; otherwise process CFScript lines
    if tokens:
        for tkind, raw in tokens:
            if tkind == "query":
                open_m = re.match(r"<cfquery\b([^>]*)>(.*)</cfquery>", raw, re.I | re.S)
                if open_m:
                    q_attrs = parse_tag_attrs(open_m.group(1))
                    q_name = q_attrs.get("name", "unnamedQuery")
                    is_qoq = q_attrs.get("dbtype", "").lower() == "query"
                    q_steps, q_action = summarize_sql_block(open_m.group(2), q_name, is_qoq=is_qoq)
                    add_step(_query_header(q_attrs, q_steps))
                    for qs in q_steps:
                        if qs and qs.strip():
                            add_kept_line(qs, indent + 1)
                    actions.add(q_action)

            elif tkind == "cf_tag":
                low = raw.lower()
                is_close = low.startswith("</")
                tname = re.match(r"</?cf(\w+)", low).group(1)

                if is_close:
                    if tname in ("case", "defaultcase"):
                        add_step("break;")
                        indent = max(0, indent - 1)
                    elif tname == "loop":
                        if loop_modes:
                            loop_modes.pop()
                        indent = max(0, indent - 1)
                        add_step("}")
                    elif tname == "output":
                        mode = output_modes.pop() if output_modes else ""
                        if mode in ("group", "rows"):
                            indent = max(0, indent - 1)
                            add_step("}")
                    elif tname in ("if", "switch", "try", "transaction", "lock", "savecontent", "thread", "mail", "http", "module", "storedproc") or tname.startswith("_"):
                        indent = max(0, indent - 1)
                        add_step("}")
                    continue

                attrs = parse_tag_attrs(raw)

                if tname == "if":
                    add_step(f"if ({normalize_statement(strip_outer_cf_tag(raw, 'cfif'))}) {{")
                    indent += 1
                elif tname == "elseif":
                    add_step(f"}} else if ({normalize_statement(strip_outer_cf_tag(raw, 'cfelseif'))}) {{", indent - 1)
                elif tname == "else":
                    add_step("} else {", indent - 1)
                elif tname == "switch":
                    add_step(f"switch ({attrs.get('expression', 'value')}) {{")
                    indent += 1
                elif tname == "case":
                    delim = attrs.get("delimiters", ",")
                    raw_val = attrs.get("value", "")
                    for v in ([x.strip() for x in raw_val.split(delim)] if delim else [raw_val]):
                        add_step(f'case "{v}":')
                    indent += 1
                elif tname == "defaultcase":
                    add_step("default:")
                    indent += 1
                elif tname == "loop":
                    if "query" in attrs and "group" in attrs:
                        add_step(f"for (Row group : {attrs['query']}{_row_bounds(attrs)} grouped by {attrs['group']}) {{")
                        loop_modes.append("group")
                    elif "query" in attrs:
                        add_step(f"for (Row row : {attrs['query']}{_row_bounds(attrs)}) {{")
                        loop_modes.append("rows")
                    elif "list" in attrs:
                        idx_v = attrs.get("index") or attrs.get("item") or "item"
                        delim = attrs.get("delimiters", ",")
                        if delim == ",":
                            add_step(f"for (String {idx_v} : list({attrs['list']})) {{")
                        else:
                            add_step(f"for (String {idx_v} : list({attrs['list']}, {_quoted(delim)})) {{")
                        loop_modes.append("other")
                    elif "array" in attrs:
                        var = attrs.get("item") or attrs.get("index") or "item"
                        add_step(f"for (Object {var} : {attrs['array']}) {{")
                        loop_modes.append("other")
                    elif "collection" in attrs or "struct" in attrs:
                        item = attrs.get("item", "key")
                        src = attrs.get("collection") or attrs.get("struct")
                        add_step(f"for (String {item} : {src}) {{")
                        loop_modes.append("other")
                    elif "from" in attrs and "to" in attrs:
                        idx_v = attrs.get("index", "i")
                        step = attrs.get("step", "1")
                        add_step(f"for ({idx_v} = {attrs['from']}; {idx_v} <= {attrs['to']}; {idx_v} += {step}) {{")
                        loop_modes.append("other")
                    elif "condition" in attrs:
                        add_step(f"while ({normalize_statement(attrs['condition'])}) {{")
                        loop_modes.append("other")
                    elif "file" in attrs:
                        idx_v = attrs.get("index", "line")
                        add_step(f"for (String {idx_v} : file({_quoted(attrs['file'])})) {{")
                        loop_modes.append("other")
                    elif loop_modes and loop_modes[-1] == "group":
                        add_step("for (Row row : group) {")
                        loop_modes.append("rows")
                    else:
                        add_step("loop {")
                        loop_modes.append("other")
                    indent += 1
                elif tname == "try":
                    add_step("try {")
                    indent += 1
                elif tname == "catch":
                    add_step(f"}} catch ({attrs.get('type', 'Exception')} e) {{", indent - 1)

                elif tname == "finally":
                    add_step("} finally {", indent - 1)
                elif tname == "param":
                    pname = attrs.get("name", "param")
                    add_step(f"{pname} = coalesce({pname}, {_param_default(attrs.get('default', 'null'))});")
                elif tname == "http":
                    res_v = attrs.get("result", "httpResponse")
                    call = f'HttpResponse {res_v} = httpClient.send({attrs.get("method", "GET").upper()}, {_quoted(attrs.get("url", "externalUrl"))})'
                    if _tag_is_block(raw):
                        add_step(call + " {")
                        indent += 1
                    else:
                        add_step(call + ";")
                    actions.add("communicate with an external HTTP service")
                elif tname == "httpparam":
                    add_step(f'httpParam(type={_quoted(attrs.get("type", ""))}, name={_quoted(attrs.get("name", ""))}, value={_quoted(attrs.get("value", ""))});')
                elif tname == "mail":
                    call = f'mailService.send(to={_quoted(attrs.get("to", "recipient"))}, subject={_quoted(attrs.get("subject", ""))})'
                    if _tag_is_block(raw):
                        add_step(call + " {")
                        indent += 1
                    else:
                        add_step(call + ";")
                    actions.add("send an email notification")
                elif tname == "mailparam":
                    if attrs.get("file"):
                        add_step(f'attach({_quoted(attrs["file"])});')
                    else:
                        add_step(f'mailParam(name={_quoted(attrs.get("name", ""))}, value={_quoted(attrs.get("value", ""))});')
                elif tname == "invoke":
                    comp = attrs.get("component") or attrs.get("webservice") or "service"
                    method = attrs.get("method", "execute")
                    if "argumentcollection" in attrs:
                        arg_text = attrs["argumentcollection"]
                    else:
                        bits = []
                        for arg_tag in re.findall(r"<cfinvokeargument\b[^>]*>", raw, re.I):
                            arg = parse_tag_attrs(arg_tag)
                            bits.append(f'{arg.get("name", "arg")}={_quoted(arg.get("value", ""))}')
                        arg_text = ", ".join(bits)
                    call = f"{comp}.{method}({arg_text})"
                    ret_v = attrs.get("returnvariable", "")
                    if ret_v:
                        call = f"{ret_v} = {call}"
                    add_step(call + ";")
                elif tname == "include":
                    add_step(f'include({_quoted(attrs.get("template", "template"))});')
                elif tname == "module":
                    target = attrs.get("template") or attrs.get("name") or "module"
                    rest = [f"{key}={_quoted(val)}" for key, val in attrs.items() if key not in ("template", "name") and val != ""]
                    call = f'module({_quoted(target)}' + (", " + ", ".join(rest) if rest else "") + ")"
                    if _tag_is_block(raw):
                        add_step(call + " {")
                        indent += 1
                    else:
                        add_step(call + ";")
                elif tname.startswith("_"):
                    rest = [f"{key}={_quoted(val)}" for key, val in attrs.items() if val != ""]
                    call = f"cf{tname}({', '.join(rest)})"
                    if _tag_is_block(raw):
                        add_step(call + " {")
                        indent += 1
                    else:
                        add_step(call + ";")
                elif tname == "object":
                    add_step(f'{attrs.get("name", "obj")} = beanFactory.getBean({_quoted(attrs.get("component", ""))});')
                elif tname == "storedproc":
                    call = f'storedProc({_quoted(attrs.get("procedure", "procedure"))}, datasource={_quoted(attrs.get("datasource", ""))})'
                    if _tag_is_block(raw):
                        add_step(call + " {")
                        indent += 1
                    else:
                        add_step(call + ";")
                elif tname == "procparam":
                    sql_type = attrs.get("cfsqltype") or attrs.get("sqltype") or "cf_sql_varchar"
                    slot = attrs.get("dbvarname") or attrs.get("variable") or ""
                    slot_txt = (slot + " ") if slot else ""
                    if attrs.get("type", "in").lower() == "out":
                        add_step(f"procOut {slot_txt}{sql_type};")
                    else:
                        add_step(f"procParam {slot_txt}{sql_type} = {_quoted(attrs.get('value', ''))};")
                elif tname == "procresult":
                    add_step(f"procResult {attrs.get('name', 'result')};")
                elif tname == "lock":
                    add_step(f'lock(scope={_quoted(attrs.get("scope", "session"))}, type={_quoted(attrs.get("type", "exclusive"))}, timeout={_quoted(attrs.get("timeout", "10"))}) {{')
                    indent += 1
                elif tname == "savecontent":
                    add_step(f"saveContent({attrs.get('variable', 'content')}) {{")
                    indent += 1
                elif tname == "thread":
                    add_step(f'thread(name={_quoted(attrs.get("name", "thread"))}) {{')
                    indent += 1
                elif tname in ("form", "input", "select", "textarea"):
                    if tname == "form":
                        add_step(f"RENDER form {_quoted(attrs.get('name', ''))} -> {attrs.get('method', 'POST').upper()} {_quoted(attrs.get('action', ''))}")
                    elif tname == "select":
                        selected = f" selected={attrs['selected']}" if attrs.get("selected") else ""
                        source = ""
                        if attrs.get("query"):
                            source = f" query={attrs['query']} value={attrs.get('value', '')} display={attrs.get('display', '')}"
                        add_step(f"RENDER UI field (select): {_quoted(attrs.get('name', 'select'))}{source}{selected}")
                    else:
                        field_type = attrs.get("type", tname)
                        field_name = attrs.get("name", "field")
                        val_note = f" = {_quoted(attrs['value'])}" if attrs.get("value") else ""
                        add_step(f"RENDER UI field ({field_type}): {_quoted(field_name)}{val_note}")
                elif tname == "insert":
                    add_step(f'insertForm({_quoted(attrs.get("datasource", ""))}, {_quoted(attrs.get("tablename", ""))}, fields={_quoted(attrs.get("formfields", ""))});')
                elif tname == "update":
                    add_step(f'updateForm({_quoted(attrs.get("datasource", ""))}, {_quoted(attrs.get("tablename", ""))}, fields={_quoted(attrs.get("formfields", ""))});')
                elif tname == "file":
                    action = attrs.get("action", "").lower()
                    if action == "read":
                        add_step(f'{attrs.get("variable", "fileData")} = fileRead({_quoted(attrs.get("file", ""))});')
                    elif action in ("write", "append"):
                        add_step(f'file{action.capitalize()}({_quoted(attrs.get("file", ""))}, {_quoted(attrs.get("output", ""))});')
                    elif action == "upload":
                        add_step(f'fileUpload({_quoted(attrs.get("destination", ""))}, {_quoted(attrs.get("filefield", ""))});')
                    elif action == "delete":
                        add_step(f'fileDelete({_quoted(attrs.get("file", ""))});')
                    elif action in ("copy", "move", "rename"):
                        add_step(f'file{action.capitalize()}({_quoted(attrs.get("source", ""))}, {_quoted(attrs.get("destination", ""))});')
                    elif action:
                        add_step(f'fileAction({_quoted(action)});')
                elif tname == "directory":
                    action = attrs.get("action", "list").lower()
                    if action == "list":
                        add_step(f'{attrs.get("name", "dirList")} = directoryList({_quoted(attrs.get("directory", ""))});')
                    elif action == "create":
                        add_step(f'directoryCreate({_quoted(attrs.get("directory", ""))});')
                    elif action == "delete":
                        add_step(f'directoryDelete({_quoted(attrs.get("directory", ""))});')
                elif tname == "cookie":
                    add_step(f'cookie.set({_quoted(attrs.get("name", ""))}, {_quoted(attrs.get("value", ""))});')
                elif tname == "content":
                    if attrs.get("type"):
                        add_step(f'response.setContentType({_quoted(attrs["type"])});')
                    if attrs.get("file"):
                        add_step(f'response.streamFile({_quoted(attrs["file"])});')
                elif tname == "dump":
                    add_step(f"dump({attrs.get('var', 'value')});")
                elif tname == "abort":
                    if attrs.get("showerror"):
                        add_step(f'abort({_quoted(attrs["showerror"])});')
                    else:
                        add_step("abort();")
                elif tname == "exit":
                    add_step(f'exit({_quoted(attrs.get("method", "exittemplate"))});')
                elif tname == "break":
                    add_step("break;")
                elif tname == "continue":
                    add_step("continue;")
                elif tname == "rethrow":
                    add_step("throw e;")
                elif tname == "location":
                    add_step(f'return redirect({_quoted(attrs.get("url", "targetUrl"))});')
                elif tname == "return":
                    has_return = True
                    expr = normalize_statement(strip_outer_cf_tag(raw, "cfreturn"))
                    add_step(f"return {expr or 'void'};")
                elif tname == "throw":
                    safe_msg = attrs.get("message", "Application error").replace('"', '\\"')
                    add_step(f'throw new {attrs.get("type", "RuntimeException")}("{safe_msg}");')
                elif tname == "transaction":
                    action = attrs.get("action", "begin").lower()
                    if action in ("commit", "rollback") and not _tag_is_block(raw):
                        add_step(f"transaction.{action}();")
                    else:
                        add_step("transaction {")
                        indent += 1
                elif tname == "set":
                    expr = normalize_statement(strip_outer_cf_tag(raw, "cfset"))
                    expr = rewrite_factory(expr).rstrip()
                    if expr.endswith(";"):
                        expr = expr[:-1].rstrip()
                    pm = re.match(r"^(variables|this)\.([a-zA-Z0-9_.]+)\s*=\s*(.+)$", expr, re.I)
                    if pm:
                        mutated_props.add(f"this.{pm.group(2)}")
                        add_step(f"this.{pm.group(2)} = {pm.group(3)};")
                    else:
                        add_step(expr + ";")
                elif tname == "header":
                    if attrs.get("statuscode"):
                        add_step(f'response.setStatus({attrs["statuscode"]});')
                    else:
                        add_step(f'response.setHeader({_quoted(attrs.get("name", ""))}, {_quoted(attrs.get("value", ""))});')
                elif tname == "output":
                    if "query" in attrs and "group" in attrs:
                        add_step(f"for (Row group : {attrs['query']}{_row_bounds(attrs)} grouped by {attrs['group']}) {{")
                        indent += 1
                        output_modes.append("group")
                    elif "query" in attrs:
                        add_step(f"for (Row row : {attrs['query']}{_row_bounds(attrs)}) {{")
                        indent += 1
                        output_modes.append("rows")
                    elif output_modes and output_modes[-1] == "group":
                        add_step("for (Row row : group) {")
                        indent += 1
                        output_modes.append("rows")
                    else:
                        output_modes.append("plain")
            elif tkind == "cfscript":
                process_cfscript_text(raw)
            elif tkind == "text":
                add_step(f"OUTPUT {_quoted(raw)};")
            elif tkind == "cf_expr":
                add_step(f"OUTPUT {raw};")
            elif tkind == "html_tag":
                if raw.startswith("</"):
                    continue
                inner_text = ""
                if "__TEXT__" in raw:
                    raw, inner_text = raw.split("__TEXT__", 1)
                hm = re.match(r"<([a-z0-9]+)", raw.lower())
                if not hm:
                    continue
                hname = hm.group(1)
                cond_notes = describe_inline_cf_blocks(raw)
                cond_txt = "".join(f" [{note}]" for note in cond_notes)
                hattrs = parse_tag_attrs(strip_inline_cf_blocks(raw))
                txt_note = f': "{inner_text}"' if inner_text else ""

                def add_html_step(text, suffix=cond_txt):
                    add_step(f"{text}{suffix}" if suffix else text)

                if hname == "title":
                    add_html_step(f"RENDER page <title>{txt_note}")
                elif hname == "body":
                    onload = hattrs.get("onload", "")
                    add_html_step("RENDER <body>" + (f" -> onLoad: {onload}" if onload else ""))
                elif hname == "meta":
                    mname = hattrs.get("name") or hattrs.get("http-equiv") or ""
                    mval = hattrs.get("content", "")
                    if mname:
                        add_html_step(f'RENDER <meta> {mname} = "{mval}"')
                elif hname == "link":
                    href = hattrs.get("href", "")
                    if href:
                        add_html_step(f"INCLUDE stylesheet -> '{href}'")
                elif hname == "span":
                    scls = hattrs.get("id") or hattrs.get("class") or ""
                    if scls or inner_text:
                        add_html_step(f"RENDER span '{scls}'{txt_note}")
                elif hname == "form":
                    fid = hattrs.get("id") or hattrs.get("name") or ""
                    add_html_step(f"RENDER form '{fid}' -> {hattrs.get('method', 'GET').upper()} {hattrs.get('action', 'self')}")
                elif hname in ("input", "select", "textarea"):
                    itype = hattrs.get("type", hname).lower()
                    fname = hattrs.get("name") or hattrs.get("id") or "unnamed"
                    fval = hattrs.get("value", "")
                    val_note = f" = {fval}" if fval else ""
                    add_html_step(f"RENDER UI field ({itype}): '{fname}'{val_note}")
                elif hname == "option":
                    oval = hattrs.get("value") or hattrs.get("id") or "option"
                    add_html_step(f"RENDER UI field (option): '{oval}'{txt_note}")
                elif hname == "button":
                    bname = hattrs.get("id") or hattrs.get("name") or "button"
                    add_html_step(f"RENDER button ({hattrs.get('type', 'button')}): '{bname}'")
                elif hname == "table":
                    tid = hattrs.get("id") or hattrs.get("class") or "dataTable"
                    add_html_step(f"RENDER HTML table '{tid}'")
                elif hname == "tr":
                    add_html_step("RENDER table row")
                elif hname in ("th", "td"):
                    add_html_step(f"RENDER table cell ({hname.upper()}){txt_note}")
                elif hname.startswith("h") and len(hname) == 2:
                    add_html_step(f"RENDER heading ({hname.upper()}){txt_note}")
                elif hname == "label":
                    for_id = hattrs.get("for", "")
                    add_html_step(f"RENDER label" + (f" for '{for_id}'" if for_id else "") + txt_note)
                elif hname == "div":
                    did = hattrs.get("id") or hattrs.get("class") or ""
                    if did:
                        add_html_step(f"RENDER section '{did}'")
                    elif cond_notes:
                        add_html_step(f"RENDER section '{hname}'")
                elif hname == "iframe":
                    add_html_step(f"RENDER iframe -> '{hattrs.get('src', '')}'")
                elif hname == "a" and hattrs.get("href") and not hattrs.get("href").startswith("#"):
                    add_html_step(f"RENDER link -> '{hattrs.get('href')}'")
    else:
        process_cfscript_text(cleaned)

    if not steps:
        steps.append("PROCESS template output / variable assignments")

    pseudocode = "\n".join(steps)
    user_story = f"**As** a user or calling service, **I want to** execute `{name}`, **so that** the {kind} completes its workflow."
    return user_story, pseudocode
