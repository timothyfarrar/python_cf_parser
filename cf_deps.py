import re
from pathlib import Path


def extract_dependencies(file_path, content):
    """
    Scans CFML and CFScript code for referenced components (.cfc),
    includes (.cfm), custom tags (<cf_...>, <cfmodule>), JS, and CSS files.
    """
    cleaned = re.sub(r"<!---.*?--->", "", content, flags=re.S)
    cleaned = re.sub(r"/\*.*?\*/", "", cleaned, flags=re.S)
    cleaned = re.sub(r"//.*", "", cleaned)

    deps = []
    seen = set()

    def add_dep(dep_type, target, detail=""):
        key = (dep_type, target.lower())
        if target and key not in seen:
            seen.add(key)
            deps.append({"type": dep_type, "target": target, "detail": detail})
            if target and key not in seen:
                seen.add(key)
                resolved = resolve_cf_target(target, file_path, search_roots or [Path(file_path).parent])
                deps.append({
                    "type": dep_type,
                    "target": target,
                    "detail": detail,
                    "resolved_path": str(resolved) if resolved else "",
                })

    # 1. <cfinclude template="..."> and cfinclude "..."
    for m in re.finditer(r'<cfinclude\b[^>]*template\s*=\s*[\'"]([^\'"]+)[\'"]', cleaned, re.I):
        add_dep("Template Include", m.group(1), "<cfinclude>")
    for m in re.finditer(r'\bcfinclude\s+[\'"]([^\'"]+)[\'"]', cleaned, re.I):
        add_dep("Template Include", m.group(1), "cfinclude")

    # 2. ColdFusion Components: CreateObject, new path.to.Comp(), <cfobject>, <cfinvoke>
    for m in re.finditer(
        r'createObject\s*\(\s*[\'"]component[\'"]\s*,\s*[\'"]([^\'"]+)[\'"]\s*\)',
        cleaned,
        re.I,
    ):
        add_dep("CFC Component", m.group(1), "createObject()")

    for m in re.finditer(
        r'\b(?:(?:request|application|variables|this)\.)?objFactory\.new\s*\(\s*[\x27\x22]([^\x27\x22]+)[\x27\x22]',
        cleaned,
        re.I,
    ):
        add_dep("CFC Component", m.group(1), "objFactory.new()")
        
    for m in re.finditer(
        r'<cfobject\b[^>]*component\s*=\s*[\'"]([^\'"]+)[\'"]',
        cleaned,
        re.I,
    ):
        add_dep("CFC Component", m.group(1), "<cfobject>")

    for m in re.finditer(
        r'<cfinvoke\b[^>]*component\s*=\s*[\'"]([^\'"]+)[\'"]',
        cleaned,
        re.I,
    ):
        add_dep("CFC Component", m.group(1), "<cfinvoke>")

    for m in re.finditer(r'\bnew\s+([a-zA-Z0-9_]+(?:\.[a-zA-Z0-9_]+)+)\s*\(', cleaned):
        add_dep("CFC Component", m.group(1), "new ()")

    # 3. Custom Tags (<cf_tagname> and <cfmodule template/name="...">)
    for m in re.finditer(r'<cf_([a-zA-Z0-9_]+)\b', cleaned, re.I):
        add_dep("Custom Tag", f"cf_{m.group(1)}", f"<cf_{m.group(1)}>")

    for m in re.finditer(
        r'<cfmodule\b[^>]*(?:template|name)\s*=\s*[\'"]([^\'"]+)[\'"]',
        cleaned,
        re.I,
    ):
        add_dep("Custom Tag (cfmodule)", m.group(1), "<cfmodule>")

    # 4. JavaScript Files (<script src="...">)
    for m in re.finditer(r'<script\b[^>]*\bsrc\s*=\s*[\'"]([^\'"]+)[\'"]', cleaned, re.I):
        add_dep("JavaScript", m.group(1), "<script src>")

    # 5. Stylesheets (<link href="...css">)
    for m in re.finditer(r'<link\b[^>]*\bhref\s*=\s*[\'"]([^\'"]+\.css[^\'"]*)[\'"]', cleaned, re.I):
        add_dep("Stylesheet (CSS)", m.group(1), "<link href>")

    # 6. Form Actions & Redirects (<form action="...">, <cflocation url="...">)
    for m in re.finditer(r'<form\b[^>]*\baction\s*=\s*[\'"]([^\'"]+)[\'"]', cleaned, re.I):
        add_dep("Form Target", m.group(1), "<form action>")

    for m in re.finditer(r'<cflocation\b[^>]*\burl\s*=\s*[\'"]([^\'"]+)[\'"]', cleaned, re.I):
        add_dep("Redirect Target", m.group(1), "<cflocation>")

    return deps

def resolve_cf_target(target_str, current_file, search_roots):
    clean = target_str.split("?").pop(0).strip()
    if not clean or "#" in clean or clean.lower().startswith(("http://", "https://", "//")):
        return None

    curr_dir = Path(current_file).parent
    candidates = [(curr_dir / clean.lstrip("/\\")).resolve()]

    dotted_rel = None
    if "." in clean and not clean.lower().endswith((".cfm", ".cfc", ".js", ".css", ".html")):
        dotted_rel = clean.replace(".", "/") + ".cfc"

    for root in search_roots:
        r_path = Path(root)
        candidates.append((r_path / clean.lstrip("/\\")).resolve())
        if dotted_rel:
            candidates.append((r_path / dotted_rel).resolve())
        if clean.lower().startswith("cf_"):
            tag_file = clean[3:] + ".cfm"
            candidates.append((curr_dir / tag_file).resolve())
            candidates.append((r_path / tag_file).resolve())

    for c in candidates:
        if c.is_file():
            return c

    # Fallback: match by dotted suffix (e.g. "system.fax.faxGateway") or exact .cfc filename
    suffix_match = (dotted_rel or f"{clean}.cfc").replace("\\", "/").lower()
    for root in search_roots:
        r_path = Path(root)
        if r_path.is_dir():
            for match in r_path.rglob("*.cfc"):
                norm_path = str(match).replace("\\", "/").lower()
                if norm_path.endswith("/" + suffix_match):
                    return match.resolve()

    return None


def collect_recursive_dependencies(entry_file, search_roots=None):
    """
    Recursively walks all reachable CFML files starting from entry_file.
    Returns (direct_deps, nested_deps, all_resolved_cf_files).
    """
    entry = Path(entry_file).resolve()
    roots = [Path(r).resolve() for r in (search_roots or [entry.parent])]

    visited_files = set()
    queue = [(entry, 0)]
    direct_deps = []
    nested_deps = []
    seen_nested = set()

    while queue:
        curr_file, depth = queue.pop(0)
        if curr_file in visited_files or not curr_file.is_file():
            continue
        visited_files.add(curr_file)

        text = curr_file.read_text(encoding="utf-8", errors="ignore")
        file_deps = extract_dependencies(curr_file, text)

        for d in file_deps:
            resolved = resolve_cf_target(d.get("target", ""), curr_file, roots)
            d["resolved_path"] = str(resolved) if resolved else ""
            d["source_file"] = curr_file.name

            if depth == 0:
                direct_deps.append(d)
            else:
                key = (d.get("type"), d.get("target", "").lower(), curr_file.name)
                if key not in seen_nested:
                    seen_nested.add(key)
                    nested_deps.append(d)

            if resolved and resolved.suffix.lower() in (".cfm", ".cfc", ".cfml") and resolved not in visited_files:
                queue.append((resolved, depth + 1))

    return direct_deps, nested_deps, sorted(visited_files)