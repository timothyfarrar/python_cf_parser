import html
import re


class Tok:
    def __init__(self, kind, text, cond=""):
        self.kind = kind
        self.text = text
        self.cond = cond


_KEYWORDS = {
    "select", "from", "where", "and", "or", "not", "in", "is", "null", "like",
    "between", "join", "on", "left", "right", "inner", "full", "cross", "outer",
    "group", "by", "order", "asc", "desc", "union", "all", "insert", "into",
    "values", "update", "set", "delete", "distinct", "top", "as", "case",
    "when", "then", "else", "end", "having", "exists", "limit", "offset",
    "with", "exec", "execute", "distinct",
}

_JOIN_KWS = {
    "join", "left join", "right join", "inner join", "full join", "cross join",
    "left outer join", "right outer join", "full outer join",
}

_CLAUSE_KWS = {
    "select", "from", "where", "group by", "order by", "having", "union",
    "union all", "set", "values", "insert", "insert into", "update", "delete",
    "delete from", "limit", "offset", "with", "exec", "execute", "on",
} | _JOIN_KWS

_AFTER_WHERE = {"group by", "order by", "having", "union", "union all", "limit", "offset"}
_AFTER_FROM = _AFTER_WHERE | {"where", "on"} | _JOIN_KWS
_BOOL_STOPS = _AFTER_WHERE | {"and", "or"} | _JOIN_KWS


def _scan_tag_end(text, i):
    j = i + 1
    n = len(text)
    quote = None
    paren = 0
    while j < n:
        c = text[j]
        if quote:
            if c == quote:
                if j + 1 < n and text[j + 1] == quote:
                    j += 2
                    continue
                quote = None
            j += 1
            continue
        if c in ("'", '"'):
            quote = c
        elif c == "(":
            paren += 1
        elif c == ")":
            paren = max(0, paren - 1)
        elif c == ">" and paren == 0:
            return j + 1
        j += 1
    return n


def _tag_attrs(tag):
    attrs = {}
    attr_rx = re.compile(
        r'(\w+)\s*=\s*(?:"((?:[^"]|"")*)"|\'((?:[^\']|\'\')*)\')',
        re.S,
    )
    for m in attr_rx.finditer(tag):
        key = m.group(1).lower()
        val = m.group(2) if m.group(2) is not None else m.group(3)
        val = val.replace('""', '"').replace("''", "'")
        attrs[key] = re.sub(r"\s+", " ", html.unescape(val)).strip()
    return attrs


def _condition_text(tag, tag_name):
    inner = re.sub(rf"^<{tag_name}\b\s*", "", tag.strip(), flags=re.I)
    inner = re.sub(r"/?\s*>$", "", inner).strip()
    inner = re.sub(r"#([^#]+)#", r"\1", inner)
    inner = re.sub(r"\s+", " ", inner).strip()
    inner = re.sub(r"\(\s+", "(", inner)
    inner = re.sub(r"\s+\)", ")", inner)
    return inner


def _query_param_token(tag):
    attrs = _tag_attrs(tag)
    val = attrs.get("value")
    null_flag = attrs.get("null")
    sqltype = (attrs.get("cfsqltype") or attrs.get("sqltype") or "").lower()

    def compact(expr):
        expr = re.sub(r"#([^#]+)#", r"\1", expr).strip()
        return re.sub(r"\s+", "", expr)

    if val is None or val.strip() == "":
        if null_flag and null_flag.strip().lower() not in ("true", "yes", "1"):
            return Tok("word", ":" + compact(null_flag))
        return Tok("word", "NULL")

    val = val.strip()
    if re.fullmatch(r"#.+#", val):
        return Tok("word", ":" + compact(val[1:-1]))
    if "#" in val:
        parts = re.split(r"#([^#]+)#", val)
        bits = []
        for idx, part in enumerate(parts):
            if idx % 2 == 0:
                if part:
                    bits.append("'" + part.replace("'", "''") + "'")
            elif part.strip():
                bits.append(compact(part))
        return Tok("word", "CONCAT(" + ", ".join(bits) + ")")

    numeric_type = any(k in sqltype for k in ("int", "numeric", "decimal", "float", "double", "bigint", "money", "bit"))
    if re.fullmatch(r"-?\d+(?:\.\d+)?", val) and (numeric_type or not sqltype or "char" not in sqltype):
        if "char" in sqltype or "text" in sqltype:
            return Tok("str", "'" + val.replace("'", "''") + "'")
        return Tok("word", val)
    return Tok("str", "'" + val.replace("'", "''") + "'")


def lex_query_body(raw):
    text = html.unescape(raw).replace("\xa0", " ")
    tokens = []
    i = 0
    n = len(text)
    while i < n:
        if text[i].isspace():
            i += 1
            continue
        if text.startswith("<!---", i):
            end = text.find("--->", i + 5)
            i = end + 4 if end != -1 else n
            continue
        if text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = end + 2 if end != -1 else n
            continue
        if text.startswith("--", i):
            end = text.find("\n", i)
            i = end + 1 if end != -1 else n
            continue
        if text[i] == "<" and re.match(r"</?[A-Za-z!]", text[i:]):
            end = _scan_tag_end(text, i)
            tag = text[i:end]
            low = tag.lstrip().lower()
            if low.startswith("<cfqueryparam"):
                tokens.append(_query_param_token(tag))
            elif low.startswith("<cfif"):
                tokens.append(Tok("ctl", "IF", _condition_text(tag, "cfif")))
            elif low.startswith("<cfelseif"):
                tokens.append(Tok("ctl", "ELSEIF", _condition_text(tag, "cfelseif")))
            elif low.startswith("<cfelse"):
                tokens.append(Tok("ctl", "ELSE"))
            elif low.startswith("</cfif"):
                tokens.append(Tok("ctl", "ENDIF"))
            i = end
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
            tokens.append(Tok("str", "".join(buf)))
            i = j
            continue
        if text[i] == "#" and i + 1 < n and text[i + 1] != "#":
            end = text.find("#", i + 1)
            if end != -1 and "\n" not in text[i + 1:end]:
                expr = re.sub(r"\s+", " ", text[i + 1:end]).strip()
                if expr:
                    tokens.append(Tok("word", expr))
                i = end + 1
                continue
        for op in ("<=>", "<=", ">=", "<>", "!="):
            if text.startswith(op, i):
                tokens.append(Tok("op", op))
                i += len(op)
                break
        else:
            if text[i] in "=<>+-*/%":
                tokens.append(Tok("op", text[i]))
                i += 1
                continue
            if text[i] in "(),;*":
                tokens.append(Tok("punct", text[i]))
                i += 1
                continue
            m = re.match(r"@?[A-Za-z_][\w.\[\]]*|\d+(?:\.\d+)?", text[i:])
            if m:
                tokens.append(Tok("word", m.group(0)))
                i += len(m.group(0))
                continue
            i += 1
    return tokens


def _display_word(text):
    return text.upper() if text.lower() in _KEYWORDS else text


def inline(tokens):
    if not tokens:
        return ""
    parts = []
    for t in tokens:
        if t.kind == "punct" and t.text == ",":
            parts.append(",")
            continue
        if t.kind == "punct" and t.text == ")":
            parts.append(")")
            continue
        if t.kind == "punct" and t.text == "(":
            if parts and re.search(r"[A-Za-z0-9_)\]]$", parts[-1]) and parts[-1].upper() not in ("AND", "OR", "IN", "ON", "JOIN"):
                # function call sits against the name; keywords keep a space
                prev = parts[-1].upper()
                if prev in ("IN", "AND", "OR", "ON", "JOIN", "SELECT", "WHERE", "FROM"):
                    parts.append(" (")
                else:
                    parts.append("(")
            else:
                if parts and not parts[-1].endswith(" "):
                    parts.append(" ")
                parts.append("(")
            continue
        if t.kind == "op":
            parts.append(" " + t.text + " ")
            continue
        text = t.text if t.kind != "word" else _display_word(t.text)
        if parts and not parts[-1].endswith(("(", " ")):
            parts.append(" ")
        parts.append(text)
    rendered = "".join(parts)
    rendered = re.sub(r"\s+,", ",", rendered)
    rendered = re.sub(r"\(\s+", "(", rendered)
    rendered = re.sub(r"\s+\)", ")", rendered)
    rendered = re.sub(r"[ \t]{2,}", " ", rendered)
    return rendered.strip()


def _split_commas(tokens):
    items = []
    buf = []
    depth = 0
    for t in tokens:
        if t.kind == "punct" and t.text == "(":
            depth += 1
            buf.append(t)
        elif t.kind == "punct" and t.text == ")":
            depth = max(0, depth - 1)
            buf.append(t)
        elif t.kind == "punct" and t.text == "," and depth == 0:
            if buf:
                items.append(buf)
            buf = []
        else:
            buf.append(t)
    if buf:
        items.append(buf)
    return items


class SqlFormatter:
    def __init__(self, tokens):
        self.tokens = tokens
        self.i = 0
        self.n = len(tokens)
        self.base = 0
        self.lines = []

    def peek_kw(self):
        words = []
        ends = []
        j = self.i
        while j < self.n and len(words) < 3:
            t = self.tokens[j]
            if t.kind != "word":
                break
            words.append(t.text.lower())
            ends.append(j + 1)
            j += 1
        if not words:
            return None, self.i
        phrases = []
        if len(words) >= 3:
            phrases.append((" ".join(words[:3]), ends[2]))
        if len(words) >= 2:
            phrases.append((" ".join(words[:2]), ends[1]))
        phrases.append((words[0], ends[0]))
        for phrase, nxt in phrases:
            if phrase in _CLAUSE_KWS or phrase in ("and", "or"):
                return phrase, nxt
        return None, self.i

    def emit(self, text, extra=0):
        cleaned = re.sub(r"[ \t]{2,}", " ", text).strip()
        if cleaned:
            self.lines.append(("    " * (self.base + extra)) + cleaned)

    def _word_is(self, word):
        return (
            self.i < self.n
            and self.tokens[self.i].kind == "word"
            and self.tokens[self.i].text.lower() == word
        )

    def _at_paren(self):
        return self.i < self.n and self.tokens[self.i].kind == "punct" and self.tokens[self.i].text == "("

    def emit_ctl(self):
        t = self.tokens[self.i]
        self.i += 1
        if t.text in ("ELSE", "ELSEIF", "ENDIF"):
            self.base = max(0, self.base - 1)
        if t.text == "IF":
            self.emit(f"IF {t.cond}".rstrip())
            self.base += 1
        elif t.text == "ELSEIF":
            self.emit(f"ELSE IF {t.cond}".rstrip())
            self.base += 1
        elif t.text == "ELSE":
            self.emit("ELSE")
            self.base += 1
        else:
            self.emit("END IF")

    def read_expr(self, stop_kws):
        buf = []
        paren = 0
        expect_between_and = False
        while self.i < self.n:
            t = self.tokens[self.i]
            if t.kind == "ctl" and paren == 0:
                break
            if t.kind == "punct" and t.text == "(":
                paren += 1
                buf.append(t)
                self.i += 1
                continue
            if t.kind == "punct" and t.text == ")":
                if paren == 0:
                    break
                paren -= 1
                buf.append(t)
                self.i += 1
                continue
            if paren == 0:
                kw, _ = self.peek_kw()
                if expect_between_and and kw == "and":
                    expect_between_and = False
                elif kw in stop_kws:
                    break
                if t.kind == "word" and t.text.lower() == "between":
                    expect_between_and = True
            buf.append(t)
            self.i += 1
        return buf

    def _matching_inner(self, start):
        depth = 0
        inner = []
        j = start
        while j < self.n:
            t = self.tokens[j]
            if t.kind == "punct" and t.text == "(":
                if depth > 0:
                    inner.append(t)
                depth += 1
            elif t.kind == "punct" and t.text == ")":
                depth -= 1
                if depth == 0:
                    return inner, j + 1
                inner.append(t)
            elif depth > 0:
                inner.append(t)
            j += 1
        return inner, self.n

    def _paren_is_block(self):
        inner, _ = self._matching_inner(self.i)
        if any(t.kind == "ctl" for t in inner):
            return True
        if any(t.kind == "word" and t.text.lower() in ("select", "from", "where", "union") for t in inner):
            return True
        depth = 0
        for t in inner:
            if t.kind == "punct" and t.text == "(":
                depth += 1
            elif t.kind == "punct" and t.text == ")":
                depth = max(0, depth - 1)
            elif depth == 0 and t.kind == "word" and t.text.lower() in ("and", "or"):
                return True
        return len(inline(inner)) > 70

    def _emit_inner_paren(self, pad=None):
        inner, end = self._matching_inner(self.i)
        self.i = end
        sub_lines = SqlFormatter(inner).run()
        level = self.base + 1 if pad is None else pad
        for line in sub_lines:
            self.lines.append(("    " * level) + line)

    def _emit_comma_body(self):
        """Current token is '('. Emit items and consume the closing paren."""
        inner, end = self._matching_inner(self.i)
        self.i = end
        if any(t.kind == "ctl" for t in inner):
            for line in SqlFormatter(inner).run():
                self.lines.append(("    " * (self.base + 1)) + line)
            return
        items = _split_commas(inner)
        for idx, item in enumerate(items):
            comma = "," if idx < len(items) - 1 else ""
            self.emit(inline(item) + comma, 1)

    def _read_alias(self):
        kw, _ = self.peek_kw()
        if kw:
            return ""
        if self.i < self.n and self.tokens[self.i].kind == "word":
            name = self.tokens[self.i].text
            self.i += 1
            return name
        return ""

    def format_select(self, nxt):
        self.i = nxt
        quals = []
        while self.i < self.n:
            if self._word_is("distinct"):
                quals.append("DISTINCT")
                self.i += 1
                continue
            if self._word_is("top"):
                self.i += 1
                top_n = []
                if self.i < self.n and self.tokens[self.i].kind in ("word", "str"):
                    top_n.append(self.tokens[self.i].text)
                    self.i += 1
                quals.append("TOP " + " ".join(top_n) if top_n else "TOP")
                continue
            break
        header = "SELECT" + ((" " + " ".join(quals)) if quals else "")
        self.emit(header)
        col = []
        paren = 0
        while self.i < self.n:
            t = self.tokens[self.i]
            if t.kind == "ctl" and paren == 0:
                if col:
                    self.emit(inline(col), 1)
                    col = []
                self.emit_ctl()
                continue
            if paren == 0:
                kw, _ = self.peek_kw()
                if kw in (_AFTER_FROM | {"from"}):
                    break
            if t.kind == "punct" and t.text == "(":
                paren += 1
                col.append(t)
            elif t.kind == "punct" and t.text == ")":
                paren = max(0, paren - 1)
                col.append(t)
            elif t.kind == "punct" and t.text == "," and paren == 0:
                self.emit(inline(col) + ",", 1)
                col = []
            else:
                col.append(t)
            self.i += 1
        if col:
            self.emit(inline(col), 1)

    def format_from(self, nxt):
        self.i = nxt
        if self._at_paren():
            self.emit("FROM (")
            self._emit_inner_paren()
            alias = self._read_alias()
            self.emit(")" + (f" {alias}" if alias else ""))
            return
        expr = self.read_expr(_AFTER_FROM)
        self.emit("FROM " + inline(expr))

    def format_where(self, nxt):
        self.i = nxt
        if self._at_paren() and self._paren_is_block():
            self.emit("WHERE (")
            self._emit_inner_paren()
            self.emit(")")
            return
        expr = self.read_expr(_BOOL_STOPS)
        self.emit(("WHERE " + inline(expr)).rstrip())

    def format_and(self, kw, nxt):
        self.i = nxt
        if self._at_paren() and self._paren_is_block():
            extra = 0 if self.base else 1
            self.emit(kw.upper() + " (", extra)
            self._emit_inner_paren(self.base + extra + 1)
            self.emit(")", extra)
            return
        expr = self.read_expr(_BOOL_STOPS)
        # Inside a cfif, this line is already the block body. At the top of a WHERE, nest it.
        self.emit((kw.upper() + " " + inline(expr)).rstrip(), 0 if self.base else 1)

    def format_join(self, kw, nxt):
        self.i = nxt
        expr = self.read_expr(_AFTER_FROM | {"on"})
        self.emit(f"{kw.upper()} {inline(expr)}".rstrip(), 1)

    def format_on(self, nxt):
        self.i = nxt
        expr = self.read_expr(_AFTER_FROM - {"on"})
        self.emit(("ON " + inline(expr)).rstrip(), 2)

    def format_simple(self, label, nxt, stops):
        self.i = nxt
        expr = self.read_expr(stops)
        self.emit((label + " " + inline(expr)).rstrip())

    def format_insert(self, kw, nxt):
        self.i = nxt
        if kw == "insert" and self._word_is("into"):
            self.i += 1
        table = self.tokens[self.i].text if self.i < self.n and self.tokens[self.i].kind == "word" else ""
        if table:
            self.i += 1
        if self._at_paren():
            self.emit(f"INSERT INTO {table} (".rstrip())
            self._emit_comma_body()
            self.emit(")")
        else:
            self.emit(f"INSERT INTO {table}".rstrip())

    def format_values(self, nxt):
        self.i = nxt
        if self._at_paren():
            self.emit("VALUES (")
            self._emit_comma_body()
            self.emit(")")
            return
        kw, _ = self.peek_kw()
        if kw == "select":
            return
        expr = self.read_expr(_CLAUSE_KWS)
        self.emit(("VALUES " + inline(expr)).rstrip())

    def format_update(self, nxt):
        self.i = nxt
        expr = self.read_expr({"set", "where"})
        self.emit("UPDATE " + inline(expr))

    def format_delete(self, kw, nxt):
        self.i = nxt
        if kw == "delete" and self._word_is("from"):
            self.i += 1
        expr = self.read_expr({"where"})
        self.emit("DELETE FROM " + inline(expr))

    def format_set(self, nxt):
        self.i = nxt
        items = []
        buf = []
        paren = 0
        while self.i < self.n:
            t = self.tokens[self.i]
            if t.kind == "ctl" and paren == 0:
                break
            if t.kind == "punct" and t.text == "(":
                paren += 1
            elif t.kind == "punct" and t.text == ")" and paren:
                paren -= 1
            elif paren == 0:
                kw, _ = self.peek_kw()
                if kw in {"where", "from"}:
                    break
                if t.kind == "punct" and t.text == ",":
                    if buf:
                        items.append(buf)
                    buf = []
                    self.i += 1
                    continue
            buf.append(t)
            self.i += 1
        if buf:
            items.append(buf)
        if len(items) <= 1:
            self.emit(("SET " + (inline(items[0]) if items else "")).rstrip())
        else:
            self.emit("SET")
            for idx, item in enumerate(items):
                comma = "," if idx < len(items) - 1 else ""
                self.emit(inline(item) + comma, 1)

    def format_exec(self, nxt):
        self.i = nxt
        name = ""
        if self.i < self.n and self.tokens[self.i].kind == "word":
            name = self.tokens[self.i].text
            self.i += 1
        self.emit(f"EXEC {name}".rstrip())
        rest = []
        while self.i < self.n and self.tokens[self.i].kind != "ctl":
            rest.append(self.tokens[self.i])
            self.i += 1
        for idx, item in enumerate(_split_commas(rest)):
            comma = "," if idx < len(_split_commas(rest)) - 1 else ""
            self.emit(inline(item) + comma, 1)

    def run(self):
        while self.i < self.n:
            if self.tokens[self.i].kind == "ctl":
                self.emit_ctl()
                continue
            kw, nxt = self.peek_kw()
            if kw == "select":
                self.format_select(nxt)
            elif kw == "from":
                self.format_from(nxt)
            elif kw == "where":
                self.format_where(nxt)
            elif kw in ("and", "or"):
                self.format_and(kw, nxt)
            elif kw in _JOIN_KWS:
                self.format_join(kw, nxt)
            elif kw == "on":
                self.format_on(nxt)
            elif kw == "group by":
                self.format_simple("GROUP BY", nxt, {"order by", "having", "union", "union all", "limit", "offset"})
            elif kw == "order by":
                self.format_simple("ORDER BY", nxt, {"union", "union all", "limit", "offset"})
            elif kw == "having":
                self.format_simple("HAVING", nxt, {"order by", "union", "union all", "limit", "offset"})
            elif kw in ("union", "union all"):
                self.emit(kw.upper())
                self.i = nxt
            elif kw in ("insert", "insert into"):
                self.format_insert(kw, nxt)
            elif kw == "update":
                self.format_update(nxt)
            elif kw in ("delete", "delete from"):
                self.format_delete(kw, nxt)
            elif kw == "set":
                self.format_set(nxt)
            elif kw == "values":
                self.format_values(nxt)
            elif kw in ("exec", "execute"):
                self.format_exec(nxt)
            elif kw in ("limit", "offset"):
                self.format_simple(kw.upper(), nxt, {"union", "union all", "offset"})
            elif self._at_paren() and self._paren_is_block():
                self.emit("(")
                self._emit_inner_paren()
                self.emit(")")
            else:
                before = self.i
                expr = self.read_expr(_CLAUSE_KWS | {"and", "or"})
                if expr:
                    self.emit(inline(expr))
                if self.i == before:
                    self.i += 1
        return self.lines


def _action_for(tokens, query_name):
    for t in tokens:
        if t.kind != "word":
            continue
        word = t.text.lower()
        if word == "select":
            return f"retrieve records for `{query_name}`"
        if word == "insert":
            return f"insert a record in `{query_name}`"
        if word == "update":
            return f"update records in `{query_name}`"
        if word == "delete":
            return f"delete records in `{query_name}`"
        if word in ("exec", "execute"):
            return f"execute procedure in `{query_name}`"
        break
    return f"execute SQL in `{query_name}`"


def summarize_sql_block(raw_sql, query_name="unnamedQuery", is_qoq=False):
    tokens = lex_query_body(raw_sql or "")
    if not tokens:
        return [], f"execute SQL in `{query_name}`"
    lines = SqlFormatter(tokens).run()
    lines = [ln.rstrip() for ln in lines if ln.strip()]
    action = _action_for(tokens, query_name)
    if is_qoq:
        action = "query of queries: " + action
    return lines, action
