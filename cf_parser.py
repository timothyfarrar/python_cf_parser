import re
from pathlib import Path
from cf_logic import generate_pseudocode_and_story
from cf_deps import extract_dependencies

def extract_cf_attributes(tag_str):
    """
    Extracts HTML/CFML tag attributes without truncating when single quotes
    appear inside double-quoted values (or vice versa), or with CFML ''/"" escapes.
    """
    attrs = {}
    attr_pattern = re.compile(
        r'(\w+)\s*=\s*(?:"((?:[^"]|"")*)"|\x27((?:[^\x27]|\x27\x27)*)\x27)',
        re.S,
    )
    for m in attr_pattern.finditer(tag_str):
        key = m.group(1).lower()
        if m.group(2) is not None:
            val = m.group(2).replace('""', '"')
        else:
            val = m.group(3).replace("''", "'")
        attrs[key] = re.sub(r"\s+", " ", val).strip()
    return attrs

def iter_cf_tags(text, tag_name, paired=False):
    """
    Finds all <tag_name ...> (and </tag_name> if paired=True) safely,
    handling single quotes inside double quotes, double quotes inside single quotes,
    and ColdFusion '' / "" escapes without regex backtracking or skipping.
    """
    open_rx = re.compile(rf"<{tag_name}\b", re.I)
    close_rx = re.compile(rf"</{tag_name}\s*>", re.I) if paired else None

    pos = 0
    length = len(text)
    while pos < length:
        m = open_rx.search(text, pos)
        if not m:
            break

        idx = m.end()
        quote_char = None
        tag_end = -1

        while idx < length:
            ch = text[idx]
            if quote_char:
                if ch == quote_char:
                    # Handle ColdFusion doubled quote escape ("" or '')
                    if idx + 1 < length and text[idx + 1] == quote_char:
                        idx += 2
                        continue
                    quote_char = None
            else:
                if ch in ('"', "'"):
                    quote_char = ch
                elif ch == ">":
                    tag_end = idx
                    break
            idx += 1

        if tag_end == -1:
            break

        attr_str = text[m.end():tag_end]

        if not paired:
            yield attr_str, ""
            pos = tag_end + 1
        else:
            cm = close_rx.search(text, tag_end + 1)
            if not cm:
                break
            body = text[tag_end + 1 : cm.start()]
            yield attr_str, body
            pos = cm.end()

def parse_cf_file(file_path):
    content = Path(file_path).read_text(encoding="utf-8", errors="ignore")

    url_vars = sorted(set(re.findall(r'\burl(?:\.|\[\s*[\x27\x22])([a-zA-Z0-9_]+)', content, re.I)))
    form_vars = sorted(set(re.findall(r'\bform(?:\.|\[\s*[\x27\x22])([a-zA-Z0-9_]+)', content, re.I)))

    cfparams = []
    for match in re.finditer(r"<cfparam\b([^>]+)>", content, re.I):
        attrs = dict(re.findall(r'(\w+)\s*=\s*[\x27\x22]([^\x27\x22]*)[\x27\x22]', match.group(1)))
        if "name" in attrs:
            cfparams.append(attrs)

    # Separate client-side <script> blocks from server-side ColdFusion
    js_blocks = []

    def strip_script(m):
        if re.search(r'\brunat\s*=\s*[\x27\x22]server[\x27\x22]', m.group(1), re.I):
            return m.group(0)
        js_blocks.append(m.group(2))
        return ""

    cf_only_content = re.sub(r"<script\b([^>]*)>(.*?)</script>", strip_script, content, flags=re.I | re.S)

    functions = []

    # 1. Tag-based functions (<cffunction>) -> ColdFusion (CFML)
    for attr_str, body in iter_cf_tags(cf_only_content, "cffunction", paired=True):
        attrs = extract_cf_attributes(attr_str)
        args = [
            extract_cf_attributes(arg_attr_str)
            for arg_attr_str, _ in iter_cf_tags(body, "cfargument", paired=False)
        ]
        fn_name = attrs.get("name", "unnamed")
        fn_hint = attrs.get("hint", "")
        story, pseudo = generate_pseudocode_and_story(
            body, fn_name, kind="function", hint=fn_hint, args=args
        )
        functions.append({
            "name": fn_name,
            "language": "ColdFusion (CFML)",
            "access": attrs.get("access", "public"),
            "returntype": attrs.get("returntype", "any"),
            "hint": fn_hint,
            "args": args,
            "user_story": story,
            "pseudocode": pseudo,
        })

    # 2. Server-side CFScript functions -> ColdFusion (CFScript)
    script_fn_pattern = re.compile(
        r'(?:/\*\*(.*?)\*/\s*)?(?:(public|private|remote|package)\s+)?(?:([a-zA-Z0-9_.]+)\s+)?function\s+([a-zA-Z0-9_]+)\s*\(([^)]*)\)\s*\{',
        re.I | re.S,
    )
    for s_match in script_fn_pattern.finditer(cf_only_content):
        access, ret_type, name, raw_args = s_match.groups()
        if name.lower() in ("if", "for", "while", "switch", "catch"):
            continue

        start_idx = s_match.end()
        depth = 1
        idx = start_idx
        while idx < len(cf_only_content) and depth > 0:
            if cf_only_content.find("{", idx, idx + 1) != -1:
                depth += 1
            elif cf_only_content.find("}", idx, idx + 1) != -1:
                depth -= 1
            idx += 1
        body = cf_only_content[start_idx : idx - 1]

        args = []
        for raw_arg in [a.strip() for a in raw_args.split(",") if a.strip()]:
            req = "required" in raw_arg.lower()
            clean_arg = re.sub(r"\brequired\b", "", raw_arg, flags=re.I).strip()
            eq_split = clean_arg.split("=", 1)
            default_val = eq_split.pop().strip() if len(eq_split) > 1 else ""
            parts = eq_split.pop().split()
            arg_name = parts.pop() if parts else raw_arg
            arg_type = parts.pop() if parts else "any"
            args.append({"name": arg_name, "type": arg_type, "required": str(req), "default": default_val})

        story, pseudo = generate_pseudocode_and_story(
            body, name, kind="function", args=args
        )
        functions.append({
            "name": name,
            "language": "ColdFusion (CFScript)",
            "access": access or "public",
            "returntype": ret_type or "any",
            "hint": "",
            "args": args,
            "user_story": story,
            "pseudocode": pseudo,
        })

    # 3. Client-side <script> functions -> JavaScript (from both .cfm and .cfc)
    js_fn_pattern = re.compile(
        r"(?:async\s+)?function\s+([a-zA-Z0-9_$]+)\s*\(([^)]*)\)\s*\{",
        re.I,
    )
    inline_js_bodies = []
    for js_code in js_blocks:
        if not js_code.strip():
            continue
        inline_js_bodies.append(js_code)
        for j_match in js_fn_pattern.finditer(js_code):
            j_name, raw_args = j_match.groups()
            if j_name.lower() in ("if", "for", "while", "switch", "catch"):
                continue

            start_idx = j_match.end()
            depth = 1
            idx = start_idx
            while idx < len(js_code) and depth > 0:
                if js_code.find("{", idx, idx + 1) != -1:
                    depth += 1
                elif js_code.find("}", idx, idx + 1) != -1:
                    depth -= 1
                idx += 1
            body = js_code[start_idx : idx - 1]

            args = []
            for raw_arg in [a.strip() for a in raw_args.split(",") if a.strip()]:
                eq_split = raw_arg.split("=", 1)
                default_val = eq_split.pop().strip() if len(eq_split) > 1 else ""
                arg_name = eq_split.pop().strip()
                args.append({"name": arg_name, "type": "any", "required": "false", "default": default_val})

            story, pseudo = generate_pseudocode_and_story(
                body, j_name, kind="function", args=args
            )
            functions.append({
                "name": j_name,
                "language": "JavaScript",
                "access": "client",
                "returntype": "any",
                "hint": "",
                "args": args,
                "user_story": story,
                "pseudocode": pseudo,
            })

    # 4. Page-level ColdFusion + HTML Display Pseudocode
    page_body = re.sub(r"<cffunction\b.*?</cffunction>", "", cf_only_content, flags=re.I | re.S)
    page_story, page_pseudo = generate_pseudocode_and_story(
        page_body, Path(file_path).name, kind="page", url_vars=url_vars, form_vars=form_vars
    )

    # 5. Inline Client-Side JavaScript Pseudocode (jQuery handlers, DOM events, inline script logic)
    js_pseudo = ""
    if inline_js_bodies:
        combined_js = "\n".join(inline_js_bodies)
        _, raw_js_pseudo = generate_pseudocode_and_story(
            combined_js, Path(file_path).name, kind="script"
        )
        if raw_js_pseudo and raw_js_pseudo.strip() != "PROCESS template output / variable assignments":
            js_pseudo = raw_js_pseudo

    deps = extract_dependencies(file_path, content)

    return url_vars, form_vars, cfparams, functions, page_story, page_pseudo, js_pseudo, deps