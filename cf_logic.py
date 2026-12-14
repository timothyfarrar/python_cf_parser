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

                # <option ...>Label</option> — keep the label with the tag when it has no nested markup.
                if kind == "html_tag" and not raw_tag.startswith("</") and tag_name_low == "option":
                    body_m = re.match(r"([^<]*)</option\s*>", code[j:], re.I | re.S)
                    if body_m:
                        inner_txt = clean_expr(body_m.group(1))
                        if inner_txt:
                            raw_tag = f"{raw_tag}__TEXT__{inner_txt}"
                        yield (kind, raw_tag)
                        i = j + body_m.end()
                        continue

                # Capture inner text for text-bearing display tags (e.g., <title>Notices</title>, <span>Notices</span>)
                if not raw_tag.startswith("</") and tag_name_low in ("title", "span", "label", "th", "td", "h1", "h2", "h3", "h4", "h5", "h6"):
                    next_lt = code.find("<", j)
                    inner_txt = clean_expr(code[j:next_lt]) if next_lt != -1 else ""
                    if inner_txt:
                        raw_tag = f"{raw_tag}__TEXT__{inner_txt}"

                yield (kind, raw_tag)
                i = j
                continue
        # 4. Capture standalone #expression# output bindings in template body (e.g., #Q1.NoticeText#)
        if code[i] == "#" and (i + 1 < n and code[i + 1] != "#"):
            end_h = code.find("#", i + 1)
            if end_h != -1 and "\n" not in code[i:end_h]:
                expr_txt = clean_expr(code[i + 1 : end_h])
                if expr_txt:
                    yield ("cf_expr", expr_txt)
                i = end_h + 1
                continue
        i += 1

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
    cfoutput_query_depth = 0

    def add_step(text, level=None):
        lvl = indent if level is None else max(0, level)
        steps.append(("    " * lvl) + cf_to_java_expr(text))

    def process_cfscript_text(script_text):
        nonlocal indent, has_return
        for raw_line in script_text.splitlines():
         line = clean_expr(raw_line)
         if not line:
             continue
         if line.startswith("}"):
             indent = max(0, indent - 1)

         # Convert objFactory.new(...) in CFScript
         fm = re.search(
             r"^(?:var\s+)?([a-zA-Z0-9_.]+)\s*=\s*(?:(?:request|application|variables|this)\.)?objFactory\.new\s*\(\s*[\x27\x22]([^\x27\x22]+)[\x27\x22]\s*\)\s*;?$",
             line,
             re.I,
         )
         if fm:
             cls = fm.group(2).split(".").pop()
             add_step(f"{cls} {fm.group(1)} = beanFactory.getBean({cls}.class); // {fm.group(2)}")
         else:
             if re.match(r"^return\b", line, re.I):
                 has_return = True
             add_step(line)

         if line.endswith("{"):
             indent += 1

    tokens = list(scan_tokens(cleaned))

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
                    add_step(f"// Repository / DAO Operation -> ResultSet '{q_name}'")
                    for qs in q_steps:
                        if qs and qs.strip():
                            add_step(qs)
                    actions.add(q_action)

            elif tkind == "cf_tag":
                low = raw.lower()
                is_close = low.startswith("</")
                tname = re.match(r"</?cf(\w+)", low).group(1)

                if is_close:
                    if tname in ("case", "defaultcase"):
                        indent = max(0, indent - 1)
                        add_step("break;")
                    elif tname in ("if", "loop", "switch", "try", "transaction"):
                        indent = max(0, indent - 1)
                        add_step("}")
                    elif tname == "output" and cfoutput_query_depth:
                        cfoutput_query_depth -= 1
                        indent = max(0, indent - 1)
                        add_step("}")
                    continue

                attrs = parse_tag_attrs(raw)

                if tname == "if":
                    add_step(f"if ({strip_outer_cf_tag(raw, 'cfif')}) {{")
                    indent += 1
                elif tname == "elseif":
                    add_step(f"}} else if ({strip_outer_cf_tag(raw, 'cfelseif')}) {{", indent - 1)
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
                    if "query" in attrs:
                        add_step(f"for (Row row : {attrs.get('query')}) {{")
                    elif "array" in attrs:
                        add_step(f"for (Object {attrs.get('index', 'item')} : {attrs.get('array')}) {{")
                    elif "from" in attrs and "to" in attrs:
                        idx_v = attrs.get("index", "i")
                        add_step(f"for (int {idx_v} = {attrs.get('from')}; {idx_v} <= {attrs.get('to')}; {idx_v}++) {{")
                    else:
                        desc = ", ".join(f"{k}={v}" for k, v in attrs.items()) or "items"
                        add_step(f"for ({desc}) {{")
                    indent += 1
                elif tname == "try":
                    add_step("try {")
                    indent += 1
                elif tname == "catch":
                    add_step(f"}} catch ({attrs.get('type', 'Exception')} e) {{", indent - 1)

                elif tname == "param":
                    add_step(f"// Input/default: {attrs.get('type', 'Object')} {attrs.get('name', 'param')} = coalesce({attrs.get('name', 'param')}, {attrs.get('default', 'null')});")
                elif tname == "http":
                    res_v = attrs.get("result", "httpResponse")
                    add_step(f"HttpResponse {res_v} = httpClient.send({attrs.get('method', 'GET').upper()}, {attrs.get('url', 'externalUrl')});")
                    actions.add("communicate with an external HTTP service")
                elif tname == "mail":
                    add_step(f"mailService.send(to={attrs.get('to', 'recipient')}, subject=\"{attrs.get('subject', '')}\");")
                    actions.add("send an email notification")
                elif tname == "invoke":
                    ret_v = attrs.get("returnvariable", "")
                    prefix = f"Object {ret_v} = " if ret_v else ""
                    add_step(f"{prefix}{attrs.get('component', 'service')}.{attrs.get('method', 'execute')}();")
                elif tname == "include":
                    add_step(f"// Delegate to template: {attrs.get('template', 'template')}")
                elif tname == "location":
                    add_step(f'return redirect("{attrs.get("url", "targetUrl")}");')
                elif tname == "return":
                    has_return = True
                    expr = strip_outer_cf_tag(raw, "cfreturn")
                    add_step(f"return {expr or 'void'};")
                elif tname == "throw":
                    safe_msg = attrs.get("message", "Application error").replace('"', '\\"')
                    add_step(f'throw new {attrs.get("type", "RuntimeException")}("{safe_msg}");')
                elif tname == "transaction":
                    add_step("@Transactional // Begin database transaction {")
                    indent += 1
                elif tname == "set":
                    expr = strip_outer_cf_tag(raw, "cfset")
                    fm = re.search(
                        r"^([a-zA-Z0-9_.]+)\s*=\s*(?:(?:request|application|variables|this)\.)?objFactory\.new\s*\(\s*[\x27\x22]([^\x27\x22]+)[\x27\x22]\s*\)",
                        expr,
                        re.I,
                    )
                    if fm:
                        cls = fm.group(2).split(".").pop()
                        add_step(f"{cls} {fm.group(1)} = beanFactory.getBean({cls}.class); // {fm.group(2)}")
                    else:
                        pm = re.match(r"^(variables|this)\.([a-zA-Z0-9_.]+)\s*=\s*(.+)$", expr, re.I)
                        if pm:
                            mutated_props.add(f"this.{pm.group(2)}")
                            add_step(f"this.{pm.group(2)} = {pm.group(3)};")
                        else:
                            add_step(f"{expr};")
                elif tname == "header":
                    h_name = attrs.get("name", "")
                    h_val = attrs.get("value", "")
                    add_step(f'response.setHeader("{h_name}", "{h_val}");')
                elif tname == "output":
                    if "query" in attrs:
                        add_step(f"for (Row row : {attrs.get('query')}) {{ // <cfoutput query>")
                        indent += 1
                        cfoutput_query_depth += 1
                    else:
                        add_step("// Render dynamic <cfoutput> block")
            elif tkind == "cfscript":
                process_cfscript_text(raw)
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
