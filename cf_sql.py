import html
import re

def expand_unions_and_selects(lines):
    """Ensures every UNION / UNION ALL and subsequent SELECT starts on its own clean line."""
    out = []
    for line in lines:
        lead_spaces = len(line) - len(line.lstrip(" "))
        pad = " " * lead_spaces
        # Split on UNION / UNION ALL even inside subqueries or parentheses
        parts = re.split(r"\b(UNION(?:\s+ALL)?)\b", line, flags=re.I)
        if len(parts) == 1:
            # Also split '(SELECT ' or 'SELECT ' when preceded by non-whitespace on the same line
            sub_parts = re.split(r"(?<=\S)\s+(?=\(?\s*SELECT\b)", line, flags=re.I)
            for idx, sp in enumerate(sub_parts):
                out.append(sp if idx == 0 else f"{pad}    {sp.strip()}")
        else:
            first = parts.pop(0).rstrip()
            if first:
                out.append(first)
            while len(parts) >= 2:
                u_kw = re.sub(r"\s+", " ", parts.pop(0).upper()).strip()
                rhs = parts.pop(0).strip()
                out.append(f"{pad}{u_kw}")
                if rhs:
                    sel_m = re.match(r"^(\(?\s*SELECT\b)\s*(.*)$", rhs, re.I)
                    if sel_m:
                        out.append(f"{pad}{sel_m.group(1).upper()}")
                        if sel_m.group(2).strip():
                            out.append(f"{pad}    {sel_m.group(2).strip()}")
                    else:
                        out.append(f"{pad}{rhs}")
    return [ln for ln in out if ln.strip()]

def split_top_level_unions(sql):
    """Splits a SQL query at top-level UNION / UNION ALL keywords (depth 0 outside parentheses)."""
    rx = re.compile(r"\bunion(?:\s+all)?\b", re.I)
    segments = []
    depth = 0
    i = 0
    last = 0
    n = len(sql)
    in_quote = None
    while i < n:
        ch = sql[i]
        if in_quote:
            if ch == in_quote:
                in_quote = None
            i += 1
            continue
        if ch in ('"', "'"):
            in_quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif depth == 0:
            m = rx.match(sql, i)
            if m and (i == 0 or not sql[i - 1].isalnum()):
                part = sql[last:i].strip()
                kw = re.sub(r"\s+", " ", m.group(0).upper()).strip()
                segments.append((part, kw))
                last = m.end()
                i = last
                continue
        i += 1
    tail = sql[last:].strip()
    if tail:
        segments.append((tail, ""))
    return segments

def clean_sql(raw_sql):
    sql = html.unescape(raw_sql).replace("\xa0", " ")
    sql = re.sub(r"<!---.*?--->", " ", sql, flags=re.S)
    sql = re.sub(r"--[^\r\n]*", " ", sql)
    sql = re.sub(r"/\*.*?\*/", " ", sql, flags=re.S)

    def param_repl(m):
        attr_rx = re.compile(r'(\w+)\s*=\s*(?:"((?:[^"]|"")*)"|\x27((?:[^\x27]|\x27\x27)*)\x27)', re.S)
        attrs = {
            am.group(1).lower(): (am.group(2) if am.group(2) is not None else am.group(3))
            for am in attr_rx.finditer(m.group(1))
        }
        val = attrs.get("value", "?")
        return f":{val.strip('#')}"

    sql = re.sub(r"<cfqueryparam\b([^>]+)/?>", param_repl, sql, flags=re.I)
    sql = re.sub(r"<cfif\b([^>]+)>", r" [IF \1] ", sql, flags=re.I)
    sql = re.sub(r"<cfelseif\b([^>]+)>", r" [ELSE IF \1] ", sql, flags=re.I)
    sql = re.sub(r"<cfelse\s*/?>", " [ELSE] ", sql, flags=re.I)
    sql = re.sub(r"</cfif>", " [END IF] ", sql, flags=re.I)
    sql = re.sub(r"</?cf\w+\b[^>]*>", " ", sql, flags=re.I)
    return re.sub(r"\s+", " ", sql).strip()

def split_top_level_commas(text):
    """Splits comma-separated SQL items without breaking inside parentheses (e.g. ISNULL(a, b))."""
    items = []
    buf = []
    depth = 0
    for ch in text:
        if ch == "(":
            depth += 1
            buf.append(ch)
        elif ch == ")":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif ch == "," and depth == 0:
            items.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if buf:
        items.append("".join(buf).strip())
    return [i for i in items if i]

def split_top_level_keyword(text, keyword):
    """Splits text at the first top-level occurrence of keyword (depth 0 outside parentheses)."""
    rx = re.compile(rf"\b{keyword}\b", re.I)
    depth = 0
    i = 0
    n = len(text)
    in_quote = None
    while i < n:
        ch = text[i]
        if in_quote:
            if ch == in_quote:
                in_quote = None
            i += 1
            continue
        if ch in ('"', "'"):
            in_quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif depth == 0:
            m = rx.match(text, i)
            if m and (i == 0 or not text[i - 1].isalnum()):
                return text[:i].strip(), text[m.end():].strip()
        i += 1
    return text.strip(), ""

def format_where_lines(where_clause):
    """Formats WHERE conditions cleanly onto indented lines with no 'FILTER' prefix."""
    clean_w = re.sub(r"^\s*where\b\s*", "", where_clause, flags=re.I).strip()
    if not clean_w:
        return []
    parts = re.split(r"\b(AND|OR)\b", clean_w, flags=re.I)
    if len(parts) <= 1:
        return [f"    WHERE {clean_w}"]
    first_cond = parts.pop(0).strip()
    lines = [f"    WHERE {first_cond}"]
    while len(parts) >= 2:
        op = parts.pop(0).upper()
        cond = parts.pop(0).strip()
        lines.append(f"        {op} {cond}")
    return lines

def summarize_sql_block(raw_sql, query_name="unnamedQuery", is_qoq=False):
    sql = clean_sql(raw_sql)
    if not sql:
        return [f"-- Empty SQL query: {query_name}"], f"execute query `{query_name}`"

    steps = []

    # 1. Stored Procedure (EXEC / EXECUTE)
    exec_m = re.match(r"^(?:exec|execute)\s+([a-zA-Z0-9_.\[\]]+)(.*)", sql, re.I)
    if exec_m:
        proc_name = exec_m.group(1)
        proc_args = exec_m.group(2).strip()
        steps.append(f"EXEC {proc_name}")
        if proc_args:
            for arg in split_top_level_commas(proc_args):
                steps.append(f"    {arg}")
        return steps, f"run stored procedure `{proc_name}`"

    # 2. SELECT (handles single SELECT and multi-branch UNION / UNION ALL on new lines)
    if re.match(r"^(?:with\b.*?\)\s*)?select\b", sql, re.I):
        union_parts = split_top_level_unions(sql)
        first_table = "unknown_table"

        for idx, (branch_sql, union_kw) in enumerate(union_parts):
            before_from, after_from = split_top_level_keyword(branch_sql, "FROM")
            raw_cols = re.sub(r"^select\s+(?:distinct\s+|top\s+\d+\s+)?", "", before_from, flags=re.I).strip() or "*"
            col_list = split_top_level_commas(raw_cols)

            from_part, rest = split_top_level_keyword(after_from, "WHERE")
            if rest:
                where_part, _ = split_top_level_keyword(rest, r"GROUP\s+BY|ORDER\s+BY")
                tail_m = re.search(r"\b(GROUP\s+BY|ORDER\s+BY)\b(.*)$", rest, re.I)
                group_order = f"{tail_m.group(1).upper()} {tail_m.group(2).strip()}" if tail_m else ""
            else:
                where_part = ""
                from_part, _ = split_top_level_keyword(after_from, r"GROUP\s+BY|ORDER\s+BY")
                tail_m = re.search(r"\b(GROUP\s+BY|ORDER\s+BY)\b(.*)$", after_from, re.I)
                group_order = f"{tail_m.group(1).upper()} {tail_m.group(2).strip()}" if tail_m else ""

            join_splits = re.split(r"\b((?:LEFT|RIGHT|INNER|FULL|CROSS)?\s*JOIN\b)", from_part, flags=re.I)
            main_table = join_splits.pop(0).strip()
            if idx == 0 and main_table:
                first_table = main_table.split().pop(0)

            # Always put SELECT on its own line
            steps.append("SELECT")
            for c in col_list:
                steps.append(f"    {c},")
            steps[-1] = steps[-1].rstrip(",")

            if main_table:
                clean_tbl = main_table.split().pop(0)
                from_line = f"FROM {main_table}"
                if is_qoq:
                    from_line += f" -- [Query of Queries: '{clean_tbl}' is an in-memory ColdFusion query recordset variable]"
                steps.append(from_line)

            while len(join_splits) >= 2:
                j_kw = re.sub(r"\s+", " ", join_splits.pop(0).upper()).strip()
                j_body = join_splits.pop(0).strip()
                join_line = f"    {j_kw} {j_body}"
                if is_qoq and j_body:
                    join_tbl = j_body.split().pop(0)
                    join_line += f" -- [Query of Queries: '{join_tbl}' is an in-memory ColdFusion query recordset variable]"
                steps.append(join_line)

            if where_part:
                steps.extend(format_where_lines(where_part))
            if group_order:
                steps.append(f"    {group_order}")

            if union_kw:
                steps.append(union_kw)

        return expand_unions_and_selects(steps), f"retrieve records from `{first_table}`"

    # 3. INSERT
    ins_m = re.match(r"^insert\s+(?:into\s+)?([a-zA-Z0-9_.\[\]]+)\s*(?:\(([^)]+)\))?\s*(.*)$", sql, re.I)
    if ins_m:
        tbl = ins_m.group(1)
        raw_cols = ins_m.group(2).strip() if ins_m.group(2) else ""
        rest_sql = ins_m.group(3).strip()
        col_list = split_top_level_commas(raw_cols)
        if col_list:
            if len(col_list) <= 3:
                steps.append(f"INSERT INTO {tbl} ({', '.join(col_list)})")
            else:
                steps.append(f"INSERT INTO {tbl} (")
                for c in col_list:
                    steps.append(f"    {c},")
                steps[-1] = steps[-1].rstrip(",")
                steps.append(")")
        else:
            steps.append(f"INSERT INTO {tbl}")
        if re.match(r"^(?:with\b.*?\)\s*)?select\b", rest_sql, re.I):
            sel_steps, _ = summarize_sql_block(rest_sql, query_name, is_qoq=is_qoq)
            steps.extend(sel_steps)
        return expand_unions_and_selects(steps), f"insert a new record into `{tbl}`"

    # 4. UPDATE
    upd_m = re.match(r"^update\s+([a-zA-Z0-9_.\[\]]+)\s+set\s+(.*)$", sql, re.I)
    if upd_m:
        tbl = upd_m.group(1)
        set_part, where_part = split_top_level_keyword(upd_m.group(2).strip(), "WHERE")
        set_items = split_top_level_commas(set_part)
        if len(set_items) <= 2:
            steps.append(f"UPDATE {tbl} SET {', '.join(set_items)}")
        else:
            steps.append(f"UPDATE {tbl} SET")
            for s in set_items:
                steps.append(f"    {s},")
            steps[-1] = steps[-1].rstrip(",")
        if where_part:
            steps.extend(format_where_lines(where_part))
        return steps, f"update records in `{tbl}`"

    # 5. DELETE
    del_m = re.match(r"^delete\s+(?:from\s+)?([a-zA-Z0-9_.\[\]]+)\s*(.*)$", sql, re.I)
    if del_m:
        tbl = del_m.group(1)
        _, where_part = split_top_level_keyword(del_m.group(2).strip(), "WHERE")
        steps.append(f"DELETE FROM {tbl}")
        if where_part:
            steps.extend(format_where_lines(where_part))
        return steps, f"delete records from `{tbl}`"

    # Fallback for custom/DDL SQL
    steps.append(sql)
    return steps, f"execute SQL operation in `{query_name}`"