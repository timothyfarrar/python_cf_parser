from __future__ import annotations

import sys
import os
import re
import html
import subprocess
import argparse
from pathlib import Path
import difflib
from cf_deps import resolve_cf_target

try:
    import requests
except ImportError:
    requests = None
try:
    import markdown
except ImportError:
    markdown = None
try:
    import truststore
    truststore.inject_into_ssl()
except ImportError:
    pass

# ================= CONFIGURATION =================
CONFLUENCE_BASE_URL = "https://orhpkb.atlassian.net/wiki"
SPACE_KEY = "Dev"
EMAIL = "timothy.farrar@orhp.com"
API_TOKEN = os.environ.get("CONFLUENCE_API_TOKEN", "your-api-token")
ROOT_PARENT_ID = "3579248641"  # ID of the top-level Confluence page to nest under
SOURCE_DIR = "generated_docs"
DRY_RUN = True  # Set to False when ready to actually create pages in Confluence
DRY_RUN_OUTPUT_DIR = "dry_run_preview"
# =================================================
# =================================================

AUTH = (EMAIL, API_TOKEN)
HEADERS = {"Accept": "application/json", "Content-Type": "application/json"}

# Maps relative path (e.g. "components/faxProxy.cfc.md") -> Confluence Page Title
page_title_map = {}
# Maps lowercase component/file name -> Confluence Page Title
symbol_to_page = {}
# Maps (Confluence Page Title, lowercase_func_name) -> exact anchor name
page_anchors = {}

# Add alongside your existing global maps:
all_anchors = {}  # Maps lowercase_func_name -> list of (Confluence Page Title, exact_anchor_name)


def show_xhtml_diff(title: str, old_xhtml: str, new_xhtml: str):
    """Prints a readable unified diff between existing Confluence storage XHTML and new XHTML."""
    old_lines = old_xhtml.replace(">", ">\n").splitlines()
    new_lines = new_xhtml.replace(">", ">\n").splitlines()
    diff = list(
        difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile=f"Confluence: {title} (current)",
            tofile=f"Local: {title} (new)",
            lineterm="",
            n=2,
        )
    )
    if not diff:
        print("  [No differences detected — content is identical]")
        return

    print("\n" + "-" * 60)
    for line in diff:
        print(line)
    print("-" * 60 + "\n")

def build_index(root_dir: Path):
    """Pass 1: Index all files, folders, and function anchors before generating links."""
    for current_root, dirs, files in os.walk(root_dir):
        dirs.sort()
        files.sort()
        rel_dir = Path(current_root).relative_to(root_dir)

        # Register folder placeholder pages
        if str(rel_dir) != ".":
            folder_title = rel_dir.as_posix()
            page_title_map[folder_title] = folder_title

        for fname in files:
            if not fname.endswith(".md"):
                continue
            full_path = Path(current_root) / fname
            rel_path = full_path.relative_to(root_dir).as_posix()

            # Use relative path without .md as unique Confluence title
            clean_title = rel_path[:-3]
            page_title_map[rel_path] = clean_title

            # Map base filename (e.g., "faxproxy.cfc" and "faxproxy") to this page
            base_name = Path(clean_title).name.lower()
            symbol_to_page[base_name] = clean_title
            symbol_to_page[Path(base_name).stem] = clean_title

            # Extract function/heading names to register anchors
            content = full_path.read_text(encoding="utf-8")
            for match in re.finditer(r"^#{2,3}\s+(?:Function:\s*)?`?([a-zA-Z0-9_]+)`?", content, re.M):
                fn_name = match.group(1)
                page_anchors[(clean_title, fn_name.lower())] = fn_name
                all_anchors.setdefault(fn_name.lower(), []).append((clean_title, fn_name))


def make_confluence_link(target_page: str, anchor: str = None, display_text: str = "") -> str:
    """Builds a Confluence Storage Format link to a page and optional anchor."""
    anchor_attr = f' ac:anchor="{html.escape(anchor)}"' if anchor else ""
    return (
        f'<ac:link{anchor_attr}>'
        f'<ri:page ri:content-title="{html.escape(target_page)}" />'
        f'<ac:plain-text-link-body><![CDATA[{display_text}]]></ac:plain-text-link-body>'
        f'</ac:link>'
    )


def resolve_component_page(raw_ref: str) -> str | None:
    """Resolves dot-paths ('com.app.UserService'), slash-paths ('/includes/util.cfm'), or bare names."""
    cleaned = raw_ref.strip().strip("/\\")
    # Check full filename first (e.g., "header.cfm" or "app.js")
    fname = Path(cleaned).name.lower()
    if fname in symbol_to_page:
        return symbol_to_page[fname]
    # Check dot-delimited CFC path (e.g., "model.services.faxProxy" -> "faxproxy")
    short_name = cleaned.split(".")[-1].lower()
    return symbol_to_page.get(short_name)

def extract_file_dependencies(md_text: str, current_page_title: str) -> list[str]:
    """Scans code blocks in a Markdown file and returns sorted unique target page titles."""
    deps = set()
    code_blocks = re.findall(r"```(?:[a-zA-Z0-9_-]*)\n(.*?)```", md_text, flags=re.S)

    patterns = [
        # objFactory.new("..."), createObject("component", "...")
        r'\b(?:[a-zA-Z0-9_]+\.)*objFactory\.new\s*\(\s*["\']([^"\']+)["\']',
        r'\bcreateObject\s*\(\s*["\']component["\']\s*,\s*["\']([^"\']+)["\']',
        # new ComponentName(
        r'\bnew\s+([a-zA-Z0-9_.]+)\s*\(',
        # <cfobject component="...">, <cfinvoke component="...">
        r'<cf(?:object|invoke)\b[^>]*?\bcomponent\s*=\s*["\']([^"\']+)["\']',
        # Custom tags <cf_myTag>
        r'</?cf_([a-zA-Z0-9_]+)\b',
        # File loads: template="...", src="...", href="...", JS import/require
        r'\b(?:template|src|href)\s*=\s*["\']([^"\']+)["\']',
        r'\b(?:from|require\s*\(|import\s*\()\s*["\']([^"\']+)["\']',
    ]

    for block in code_blocks:
        for pat in patterns:
            for match in re.finditer(pat, block, flags=re.IGNORECASE):
                target = resolve_component_page(match.group(1))
                if target and target != current_page_title:
                    deps.add(target)

    return sorted(deps)


def _load_dependency_index(code_root, target_path):
    """Index the code tree once and read each file's dependencies at most once."""
    code_root = Path(code_root).resolve()
    target_path = Path(target_path).resolve()
    build_code_index(code_root)
    search_roots = _search_roots(code_root, target_path)
    try:
        root_title = target_path.relative_to(code_root).as_posix()
    except ValueError:
        root_title = target_path.name
    page_title_map[root_title] = root_title
    cache = {}
    loading = set()

    def file_deps(key):
        if key in cache:
            return cache[key]
        if key in loading:
            return []
        loading.add(key)
        path = _file_for_key(key, code_root, search_roots)
        if path is None:
            direct = code_root / key
            path = direct if direct.is_file() else None
        if path is None or not path.is_file():
            cache[key] = []
        else:
            cache[key] = extract_raw_code_dependencies(
                path.read_text(encoding="utf-8", errors="ignore"),
                key,
                current_file=path,
                search_roots=search_roots,
                code_root=code_root,
            )
        loading.discard(key)
        return cache[key]

    def direct_deps(source_text):
        return extract_raw_code_dependencies(
            source_text,
            root_title,
            current_file=target_path,
            search_roots=search_roots,
            code_root=code_root,
        )

    file_deps.search_roots = search_roots
    file_deps.code_root = code_root
    return root_title, file_deps, direct_deps


def iter_dependency_nodes(root_title, root_deps, file_deps):
    """Walk a dependency tree once. The same rules decide which files docs include."""
    expanded = set()

    def walk(key, path_stack, depth):
        circular = key in path_stack
        yield key, depth, circular
        if circular or key in expanded:
            return
        expanded.add(key)
        children = root_deps if depth == 0 else file_deps(key)
        next_stack = path_stack | {key}
        for child in children:
            yield from walk(child, next_stack, depth + 1)

    yield from walk(root_title, set(), 0)


def _render_dependency_lines(root_title, root_deps, file_deps, root_label=None, as_tokens=False):
    """Render one tree. A file already on the path, or already expanded, is not walked again."""
    ascii_lines = []
    first = True
    for page_title, depth, circular in iter_dependency_nodes(root_title, root_deps, file_deps):
        display_name = root_label if first else None
        first = False
        shown = display_name or page_title
        if as_tokens and not display_name:
            ascii_shown = "[[dep:{}]]".format(page_title)
        else:
            ascii_shown = shown
        ascii_prefix = ("    " * depth) + ("└── " if depth > 0 else "")
        if not as_tokens:
            ascii_prefix += "[ ] "
        suffix = " (circular reference)" if circular else ""
        ascii_lines.append("{}{}{}".format(ascii_prefix, ascii_shown, suffix))
    ascii_tree = "\n".join(ascii_lines)
    checklist = dependency_tree_checklist(ascii_tree, [0]) or "<ac:task-list></ac:task-list>"
    xhtml = "\n".join([
        "<h2>Component Dependency Review Checklist</h2>",
        "<p>Recursive dependency tree generated from code references. Check off items as reviewed.</p>",
        checklist,
    ])
    return ascii_tree, xhtml


def build_code_dependency_tree(code_root: Path, target_path: Path, root_source=None, root_label=None, as_tokens=False) -> tuple[str, str]:
    """Builds a recursive ASCII preview and Confluence XHTML task list starting from target_path."""
    root_title, file_deps, direct_deps = _load_dependency_index(code_root, target_path)
    if root_source is None:
        root_deps = file_deps(root_title)
    else:
        root_deps = direct_deps(root_source)
    return _render_dependency_lines(root_title, root_deps, file_deps, root_label, as_tokens)


def function_trees_markdown(source_path, code_root):
    """One dependency index per CFC, then a tree for each function."""
    source_path = Path(source_path).resolve()
    text = source_path.read_text(encoding="utf-8", errors="ignore")
    root_title, file_deps, direct_deps = _load_dependency_index(code_root, source_path)
    trees = {}
    for fn in functions_in(text):
        name = fn["name"]
        if name in trees:
            continue
        label = "[[dep:{}]] :: {}".format(root_title, name)
        ascii_tree, _ = _render_dependency_lines(
            root_title,
            direct_deps(function_dependency_source(text, fn)),
            file_deps,
            label,
            as_tokens=True,
        )
        trees[name] = ascii_tree
    return trees


def _dependency_kind(key):
    name = key.replace("\\", "/").rsplit("/", 1)[-1].lower()
    if name.endswith(".cfc"):
        return "CFC Component"
    if name.endswith((".cfm", ".cfml")):
        return "Template Include"
    if name.endswith(".js"):
        return "JavaScript"
    if name.endswith(".css"):
        return "Stylesheet (CSS)"
    if "." in name and not name.endswith((".htm", ".html")):
        return "CFC Component"
    return "File"


def _dependency_row(key):
    return {"type": _dependency_kind(key), "target": key, "detail": key}


def dependency_rows_from_source(file_path, content, code_root=None):
    """Direct files referenced by this source, using the dependency-tree scan."""
    file_path = Path(file_path).resolve()
    if code_root is None:
        code_root = file_path.parent
    _root_title, _file_deps, direct_deps = _load_dependency_index(code_root, file_path)
    return [_dependency_row(key) for key in direct_deps(content)]


def included_files(entry_file, code_root):
    """ColdFusion files reached from entry_file by the same walk as the dependency tree.

    Returns (files, rows_by_file). rows_by_file maps each file to its direct references.
    """
    entry = Path(entry_file).resolve()
    code_root = Path(code_root).resolve()
    root_title, file_deps, _direct_deps = _load_dependency_index(code_root, entry)
    search_roots = file_deps.search_roots
    root_deps = file_deps(root_title)
    doc_ext = {".cfc", ".cfm", ".cfml"}
    files = []
    rows = {}
    seen = set()

    def add(path, keys):
        path = Path(path).resolve()
        if not path.is_file() or path.suffix.lower() not in doc_ext:
            return
        if path not in seen:
            seen.add(path)
            files.append(path)
        rows.setdefault(path, [_dependency_row(key) for key in keys])

    add(entry, root_deps)
    for key, depth, _circular in iter_dependency_nodes(root_title, root_deps, file_deps):
        path = entry if key == root_title else _file_for_key(key, code_root, search_roots)
        if path is None:
            continue
        keys = root_deps if depth == 0 else file_deps(key)
        add(path, keys)
    files.sort(key=lambda path: (path != entry, str(path).lower()))
    return files, rows


def linkify_dep_tokens(text):
    """Pass 2: turn [[dep:path]] markers into Confluence page links."""
    def repl(match):
        raw = match.group(1).strip()
        target = None
        if raw in page_title_map:
            target = page_title_map[raw]
        else:
            for title in page_title_map.values():
                if title == raw:
                    target = title
                    break
        if not target:
            target = resolve_component_page(raw)
        if not target:
            return raw
        return make_confluence_link(target, display_text=raw)

    return re.sub(r"\[\[dep:([^\]]+)\]\]", repl, text)


_DEP_TREE_LINE = re.compile(
    r"^(?P<indent> *)"
    r"(?P<branch>└── )?"
    r"(?P<box>\[ \] )?"
    r"(?P<body>(?:\[\[dep:[^\]]+\]\]|\S+)(?: :: \S+)?)"
    r"(?: \(circular reference\))?$"
)


def _linked_dep(raw):
    """Confluence link for a dependency path. Unresolved paths stay plain text."""
    linked = linkify_dep_tokens("[[dep:{}]]".format(raw))
    if linked == raw:
        return html.escape(raw)
    return linked


def _checklist_label(body):
    match = re.match(r"^(?:\[\[dep:([^\]]+)\]\]|(\S+))(.*)$", body)
    raw = (match.group(1) or match.group(2)).strip()
    return _linked_dep(raw) + html.escape(match.group(3) or "")


def dependency_tree_checklist(code_text, task_ids):
    """Turn a dependency-tree block into a Confluence checklist.

    Returns None when the block is ordinary code. task_ids is a one-item list
    so ids stay unique across every tree on the page.
    """
    content = [line.rstrip() for line in code_text.splitlines() if line.strip()]
    if not content:
        return None
    parsed = []
    for line in content:
        match = _DEP_TREE_LINE.match(line)
        if not match:
            return None
        if not (match.group("branch") or match.group("box") or "[[dep:" in match.group("body")):
            return None
        parsed.append((
            len(match.group("indent")) // 4,
            match.group("body"),
            line.rstrip().endswith("(circular reference)"),
        ))
    lines = ["<ac:task-list>"]
    for depth, body, circular in parsed:
        task_ids[0] += 1
        indent = "&nbsp;" * (depth * 6)
        branch = "&#8627; " if depth > 0 else ""
        note = " <em>(circular reference)</em>" if circular else ""
        lines.append(
            "<ac:task><ac:task-id>{}</ac:task-id>"
            "<ac:task-status>incomplete</ac:task-status>"
            "<ac:task-body>{}{}{}{}</ac:task-body></ac:task>".format(
                task_ids[0], indent, branch, _checklist_label(body), note
            )
        )
    lines.append("</ac:task-list>")
    return "\n".join(lines)


def linkify_code_block(code_text: str, current_page_title: str) -> str:
    """Escapes code and injects <ac:link> tags for CFML, CFScript, Custom Tags, and JS."""
    escaped = html.escape(code_text)

    # 1. Factory & CFScript Instantiations:
    #    - request.objFactory.new("...") / application.objFactory.new("...") / objFactory.new("...")
    #    - new path.to.Component(
    #    - createObject("component", "path.to.Component")
    def repl_factory(m):
        prefix, quote, comp_path = m.group(1), m.group(2), m.group(3)
        target = resolve_component_page(comp_path)
        if target:
            return f"{prefix}{quote}{make_confluence_link(target, display_text=comp_path)}{quote}"
        return m.group(0)

    escaped = re.sub(
        r'(\b(?:[a-zA-Z0-9_]+\.)*objFactory\.new\s*\(\s*)(&quot;|&#x27;)([^&]+?)(\2)',
        repl_factory,
        escaped,
        flags=re.IGNORECASE,
    )

    escaped = re.sub(
        r'(\bcreateObject\s*\(\s*(?:&quot;|&#x27;)component(?:&quot;|&#x27;)\s*,\s*)(&quot;|&#x27;)([^&]+?)(\2)',
        repl_factory,
        escaped,
        flags=re.IGNORECASE,
    )

    def repl_new_keyword(m):
        comp_path = m.group(1)
        target = resolve_component_page(comp_path)
        if target:
            return f"new {make_confluence_link(target, display_text=comp_path)}("
        return m.group(0)

    escaped = re.sub(r'\bnew\s+([a-zA-Z0-9_.]+)\s*\(', repl_new_keyword, escaped)

    # 2. CFML Tag Instantiations & Calls (<cfobject component="...">, <cfinvoke component="..." method="...">)
    def repl_cf_tag_comp(m):
        prefix, quote, comp_path = m.group(1), m.group(2), m.group(3)
        target = resolve_component_page(comp_path)
        if target:
            return f"{prefix}{quote}{make_confluence_link(target, display_text=comp_path)}{quote}"
        return m.group(0)

    escaped = re.sub(
        r'(&lt;cf(?:object|invoke)\b[^&]*?\bcomponent\s*=\s*)(&quot;|&#x27;)([^&]+?)(\2)',
        repl_cf_tag_comp,
        escaped,
        flags=re.IGNORECASE,
    )

    # 3. ColdFusion Custom Tags (<cf_myCustomTag ...> or <cfmodule template="...">)
    def repl_custom_tag(m):
        bracket, tag_name = m.group(1), m.group(2)
        target = resolve_component_page(tag_name)
        if target:
            return f"{bracket}{make_confluence_link(target, display_text=tag_name)}"
        return m.group(0)

    escaped = re.sub(r'(&lt;/?cf_)([a-zA-Z0-9_]+)\b', repl_custom_tag, escaped, flags=re.IGNORECASE)

    # 4. File Loads & JS Imports:
    #    - template="...", src="...", href="..." (cfinclude, cfmodule, <script src>, <link href>)
    #    - JS ES6 import ... from "..." / require("...") / import("...")
    def repl_file_attr(m):
        prefix, quote, file_ref = m.group(1), m.group(2), m.group(3)
        target = resolve_component_page(file_ref)
        if target:
            return f"{prefix}{quote}{make_confluence_link(target, display_text=file_ref)}{quote}"
        return m.group(0)

    escaped = re.sub(
        r'(\b(?:template|src|href)\s*=\s*)(&quot;|&#x27;)([^&]+?)(\2)',
        repl_file_attr,
        escaped,
        flags=re.IGNORECASE,
    )

    escaped = re.sub(
        r'(\b(?:from|require\s*\(|import\s*\()\s*)(&quot;|&#x27;)([^&]+?)(\2)',
        repl_file_attr,
        escaped,
    )

    # 5. Method Calls:
    #    - Same-page: this.fn(), variables.fn(), or standalone fn() defined in current file
    #    - Cross-file: obj.fn() where fn() resolves to a documented method
    def repl_scoped_call(m):
        obj_name, fn_name = m.group(1), m.group(2)
        fn_lower = fn_name.lower()

        # Check same-page scopes first
        if obj_name.lower() in ("this", "variables", "super"):
            anchor = page_anchors.get((current_page_title, fn_lower))
            if anchor:
                return f"{obj_name}.{make_confluence_link(current_page_title, anchor=anchor, display_text=fn_name)}("

        # Check if obj_name itself matches a component page name (e.g., faxProxy.sendFax())
        comp_target = resolve_component_page(obj_name)
        if comp_target:
            anchor = page_anchors.get((comp_target, fn_lower))
            link_obj = make_confluence_link(comp_target, display_text=obj_name)
            link_fn = make_confluence_link(comp_target, anchor=anchor, display_text=fn_name) if anchor else fn_name
            return f"{link_obj}.{link_fn}("

        # Fallback: if method name is globally unique across codebase, link directly to its anchor
        matches = all_anchors.get(fn_lower, [])
        if len(matches) == 1:
            target_page, anchor = matches[0]
            return f"{obj_name}.{make_confluence_link(target_page, anchor=anchor, display_text=fn_name)}("

        return m.group(0)

    escaped = re.sub(
        r'\b([a-zA-Z0-9_]+)\.([a-zA-Z0-9_]+)\s*\(',
        repl_scoped_call,
        escaped,
    )

    # Standalone function calls in same file (e.g., myHelperFunc() in CFScript or JS)
    def repl_bare_call(m):
        fn_name = m.group(1)
        anchor = page_anchors.get((current_page_title, fn_name.lower()))
        if anchor:
            return f"{make_confluence_link(current_page_title, anchor=anchor, display_text=fn_name)}("
        return m.group(0)

    escaped = re.sub(r'(?<![.\w])([a-zA-Z0-9_]+)\s*\(', repl_bare_call, escaped)
    escaped = linkify_dep_tokens(escaped)

    return f'<pre style="background:#f4f5f7;padding:12px;border-radius:4px;overflow-x:auto;"><code>{escaped}</code></pre>'



def markdown_to_confluence_xhtml(md_text: str, current_page_title: str) -> str:
    """Pass 2: Convert Markdown to Confluence XHTML with TOC, anchors, and linked code."""
    # Extract fenced code blocks before Markdown parsing so we can inject links inside them
    code_blocks = []

    def stash_code(m):
        code_blocks.append(m.group(2))
        return f"@@CODEBLOCK_{len(code_blocks) - 1}@@"

    stashed_md = re.sub(r"```([a-zA-Z0-9_-]*)\n(.*?)```", stash_code, md_text, flags=re.S)

    # Convert remaining Markdown to HTML
    body_html = markdown.markdown(stashed_md, extensions=["tables", "fenced_code"])

    # Add Confluence Anchor macros to H2/H3 headings so headers & methods are linkable
    def add_heading_anchor(m):
        tag, inner = m.group(1), m.group(2)
        clean_name = re.sub(r"<[^>]+>", "", inner).replace("Function:", "").strip()
        anchor_macro = (
            f'<ac:structured-macro ac:name="anchor">'
            f'<ac:parameter ac:name="">{html.escape(clean_name)}</ac:parameter>'
            f'</ac:structured-macro>'
        )
        return f"<{tag}>{anchor_macro}{inner}</{tag}>"

    body_html = re.sub(r"<(h[23])>(.*?)</\1>", add_heading_anchor, body_html, flags=re.S)

    # Restore code blocks. Dependency trees become checklists; other blocks stay code.
    task_ids = [0]
    for idx, raw_code in enumerate(code_blocks):
        replacement = dependency_tree_checklist(raw_code, task_ids)
        if replacement is None:
            replacement = linkify_code_block(raw_code, current_page_title)

        def put(match, repl=replacement):
            return repl

        body_html = re.sub(r"<p>\s*@@CODEBLOCK_{}@@\s*</p>".format(idx), put, body_html, count=1)
        body_html = body_html.replace("@@CODEBLOCK_{}@@".format(idx), replacement)

    body_html = linkify_dep_tokens(body_html)

    # Prepend Table of Contents macro
    toc_macro = '<ac:structured-macro ac:name="toc" /><hr />'
    return toc_macro + body_html


def get_existing_page(title: str) -> tuple[str, int, str] | None:
    """Returns (page_id, current_version, existing_xhtml) if the page exists, else None."""
    url = f"{CONFLUENCE_BASE_URL}/rest/api/content"
    params = {"spaceKey": SPACE_KEY, "title": title, "expand": "version,body.storage"}
    resp = requests.get(url, auth=AUTH, headers=HEADERS, params=params)
    resp.raise_for_status()
    results = resp.json().get("results", [])
    if not results:
        return None
    page = results[0]
    existing_xhtml = page.get("body", {}).get("storage", {}).get("value", "")
    return page["id"], page["version"]["number"], existing_xhtml


def create_confluence_page(title: str, parent_id: str, xhtml_body: str) -> str:
    """Creates a new page under parent_id and returns its new page ID."""
    url = f"{CONFLUENCE_BASE_URL}/rest/api/content"
    payload = {
        "type": "page",
        "title": title,
        "ancestors": [{"id": parent_id}],
        "space": {"key": SPACE_KEY},
        "body": {
            "storage": {
                "value": xhtml_body,
                "representation": "storage",
            }
        },
    }
    resp = requests.post(url, auth=AUTH, headers=HEADERS, json=payload)
    resp.raise_for_status()
    return resp.json()["id"]

def update_confluence_page(page_id: str, title: str, current_version: int, xhtml_body: str):
    """Updates an existing Confluence page by incrementing its version number."""
    url = f"{CONFLUENCE_BASE_URL}/rest/api/content/{page_id}"
    payload = {
        "id": page_id,
        "type": "page",
        "title": title,
        "version": {"number": current_version + 1},
        "body": {
            "storage": {
                "value": xhtml_body,
                "representation": "storage",
            }
        },
    }
    resp = requests.put(url, auth=AUTH, headers=HEADERS, json=payload)
    resp.raise_for_status()

def publish_directory(root_dir: Path):
    build_index(root_dir)

    if DRY_RUN:
        preview_root = Path(DRY_RUN_OUTPUT_DIR)
        preview_root.mkdir(parents=True, exist_ok=True)
        print("*** DRY RUN ENABLED — No pages will be created or updated in Confluence ***")
        print(f"*** Saving previews to: {preview_root} ***\n")

    folder_ids = {".": ROOT_PARENT_ID}
    created_pages = []
    updated_pages = []
    skipped_existing = []
    unchanged_pages = []
    would_update = []
    approve_all = False
    skip_all = False

    for current_root, dirs, files in os.walk(root_dir):
        dirs.sort()
        files.sort()
        rel_dir = Path(current_root).relative_to(root_dir)
        rel_dir_key = rel_dir.as_posix()

        # 1. Folder Pages (Never need content overwrite since they just hold the children macro)
        if rel_dir_key != ".":
            parent_key = rel_dir.parent.as_posix()
            parent_id = folder_ids[parent_key]
            folder_title = rel_dir_key

            existing = get_existing_page(folder_title)
            if existing:
                folder_ids[rel_dir_key] = existing[0]
                skipped_existing.append(f"[Folder] {folder_title}")
            elif DRY_RUN:
                folder_ids[rel_dir_key] = f"DRY_RUN_ID_{folder_title}"
                created_pages.append(f"[Folder] {folder_title} (under {parent_id})")
            else:
                folder_body = '<ac:structured-macro ac:name="children" />'
                new_id = create_confluence_page(folder_title, parent_id, folder_body)
                folder_ids[rel_dir_key] = new_id
                created_pages.append(f"[Folder] {folder_title}")

        # 2. Markdown File Pages
        current_parent_id = folder_ids[rel_dir_key]
        for fname in files:
            if not fname.endswith(".md"):
                continue

            full_path = Path(current_root) / fname
            rel_path = full_path.relative_to(root_dir).as_posix()
            page_title = page_title_map[rel_path]

            md_text = full_path.read_text(encoding="utf-8")
            xhtml_body = markdown_to_confluence_xhtml(md_text, page_title)

            existing = get_existing_page(page_title)

            if DRY_RUN:
                preview_file = Path(DRY_RUN_OUTPUT_DIR) / f"{rel_path[:-3]}.confluence"
                preview_file.parent.mkdir(parents=True, exist_ok=True)
                preview_file.write_text(xhtml_body, encoding="utf-8")

                if existing:
                    if normalize_xhtml(existing[2]) == normalize_xhtml(xhtml_body):
                        unchanged_pages.append(rel_path)
                    else:
                        would_update.append(f"{rel_path} (v{existing[1]} -> v{existing[1] + 1})")
                else:
                    created_pages.append(f"{rel_path} -> Title: '{page_title}'")
                continue

            # Live Run: Auto-skip identical pages, otherwise ask for approval
            if existing:
                page_id, current_ver, existing_xhtml = existing

                if normalize_xhtml(existing_xhtml) == normalize_xhtml(xhtml_body):
                    unchanged_pages.append(rel_path)
                    continue

                if skip_all:
                    skipped_existing.append(rel_path)
                    continue

                if not approve_all:
                    while True:
                        choice = input(
                            f"\nPage '{page_title}' has changes (v{current_ver}). "
                            f"Update? [y]es / [n]o / [d]iff / [a]ll / [s]kip all: "
                        ).strip().lower()

                        if choice == "d":
                            show_xhtml_diff(page_title, existing_xhtml, xhtml_body)
                            continue
                        if choice == "a":
                            approve_all = True
                            break
                        if choice == "s":
                            skip_all = True
                            skipped_existing.append(rel_path)
                            break
                        if choice == "y":
                            break
                        if choice == "n":
                            skipped_existing.append(rel_path)
                            break
                        print("  Invalid choice. Enter y, n, d, a, or s.")

                    if skip_all or choice == "n":
                        continue

                update_confluence_page(page_id, page_title, current_ver, xhtml_body)
                updated_pages.append(f"{rel_path} (v{current_ver} -> v{current_ver + 1})")
            else:
                create_confluence_page(page_title, current_parent_id, xhtml_body)
                created_pages.append(rel_path)

    # Summary Report
    print(f"\n=== {'Would Create' if DRY_RUN else 'Created'} ({len(created_pages)}) ===")
    for item in created_pages:
        print(f"  + {item}")

    if DRY_RUN:
        print(f"\n=== Would Prompt to Update ({len(would_update)}) ===")
        for item in would_update:
            print(f"  ~ {item}")
    else:
        print(f"\n=== Updated ({len(updated_pages)}) ===")
        for item in updated_pages:
            print(f"  ~ {item}")

    print(f"\n=== Unchanged - Auto-Skipped ({len(unchanged_pages)}) ===")
    for item in unchanged_pages:
        print(f"  = {item}")

    print(f"\n=== Skipped ({len(skipped_existing)}) ===")
    for item in skipped_existing:
        print(f"  - {item}")

def normalize_xhtml(xhtml_str: str) -> str:
    """Normalizes minor Confluence storage whitespace so identical pages aren't flagged as changed."""
    s = re.sub(r"\s+", " ", xhtml_str).strip()
    s = re.sub(r"\s*/>", "/>", s)
    return s

CODE_EXTENSIONS = {".cfc", ".cfm", ".cfml", ".js", ".ts", ".html", ".htm"}

def _line_of(text, index):
    return text.count("\n", 0, index) + 1


def _match_brace(text, open_index):
    """Return the index just after the closing brace that matches text[open_index]."""
    depth = 0
    i = open_index
    quote = None
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if ch == "/" and text.startswith("//", i):
            i = text.find("\n", i)
            if i < 0:
                return len(text)
            continue
        if ch == "/" and text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = len(text) if end < 0 else end + 2
            continue
        if ch == "<" and text.startswith("<!---", i):
            end = text.find("--->", i + 5)
            i = len(text) if end < 0 else end + 4
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return len(text)


def functions_in(text):
    """Tag and script functions, with body offsets into the original file text."""
    found = []
    stack = []
    mask = _skipped_mask(text)
    lower = text.lower()
    i = 0
    while i < len(text):
        if mask[i]:
            i += 1
            continue
        if lower.startswith("<cffunction", i) and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] == "_")):
            end = _tag_end(text, i)
            name_match = re.search(r'\bname\s*=\s*["\']([^"\']+)["\']', text[i:end], re.I)
            stack.append((i, name_match.group(1) if name_match else "unnamed", end))
            i = max(end, i + 1)
            continue
        if lower.startswith("</cffunction", i):
            end = _tag_end(text, i)
            if stack:
                start, name, body_start = stack.pop()
                found.append({
                    "name": name,
                    "start": start,
                    "end": end,
                    "body_start": body_start,
                    "body_end": i,
                })
            i = max(end, i + 1)
            continue
        i += 1

    script_fn = re.compile(
        r"(?:(?:public|private|remote|package)\s+)?(?:[A-Za-z_][\w.]*\s+)?function\s+([A-Za-z_][\w]*)\s*\([^)]*\)\s*\{",
        re.I,
    )
    for match in script_fn.finditer(text):
        if mask[match.start()]:
            continue
        end = _match_brace(text, match.end() - 1)
        found.append({
            "name": match.group(1),
            "start": match.start(),
            "end": end,
            "body_start": match.end(),
            "body_end": max(match.end(), end - 1),
        })
    return found


def enclosing_function(text, line_number):
    """The innermost function whose span covers this 1-based line."""
    try:
        line = int(line_number)
    except (TypeError, ValueError):
        return None
    matches = []
    for fn in functions_in(text):
        if _line_of(text, fn["start"]) <= line <= _line_of(text, max(fn["start"], fn["end"] - 1)):
            matches.append(fn)
    if not matches:
        return None
    matches.sort(key=lambda fn: fn["end"] - fn["start"])
    return matches[0]


def function_dependency_source(text, fn):
    """Function body plus same-file functions it calls, for the file-tree scan."""
    functions = functions_in(text)
    by_name = {}
    for item in functions:
        by_name.setdefault(item["name"].lower(), item)
    seen = set()
    chunks = []

    def walk(item):
        key = item["name"].lower()
        if key in seen:
            return
        seen.add(key)
        body = text[item["body_start"]:item["body_end"]]
        chunks.append(body)
        for call in re.finditer(r"\b([A-Za-z_][\w]*)\s*\(", body):
            other = by_name.get(call.group(1).lower())
            if other:
                walk(other)
        for invoke in re.finditer(r"<cfinvoke\b([^>]*)>", body, re.I):
            attrs = invoke.group(1)
            if re.search(r"\bcomponent\s*=", attrs, re.I):
                continue
            method = re.search(r'\bmethod\s*=\s*["\']([^"\']+)["\']', attrs, re.I)
            if method:
                other = by_name.get(method.group(1).lower())
                if other:
                    walk(other)

    walk(fn)
    header = _copy_cfimports(text)
    body = "\n".join(chunks)
    if header:
        return header + "\n" + body
    return body


def _copy_cfimports(text):
    """cfimport tags from the whole file, so a function tree can resolve prefix:tag names."""
    mask = _skipped_mask(text)
    chunks = []
    for match in re.finditer(r"<cfimport\b", text, re.I):
        if mask[match.start()]:
            continue
        chunks.append(text[match.start():_tag_end(text, match.start())])
    for match in re.finditer(r"\bcfimport\s*\(", text, re.I):
        if mask[match.start()]:
            continue
        end = _call_end(text, match.end() - 1)
        chunks.append(text[match.start():end])
    return "\n".join(chunks)


def _call_end(text, open_paren):
    quote = None
    depth = 0
    i = open_paren
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == quote:
                if i + 1 < len(text) and text[i + 1] == quote:
                    i += 2
                    continue
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return len(text)


def build_code_index(code_root: Path):
    """Indexes raw source files in the workspace so --tree-only can trace any open file."""
    page_title_map.clear()
    symbol_to_page.clear()
    for current_root, dirs, files in os.walk(code_root):
        dirs[:] = [d for d in sorted(dirs) if d not in ("docs", ".git", "node_modules", "__pycache__", ".vscode")]
        for fname in sorted(files):
            if Path(fname).suffix.lower() not in CODE_EXTENSIONS:
                continue
            full_path = Path(current_root) / fname
            rel_path = full_path.relative_to(code_root).as_posix()

            page_title_map[rel_path] = rel_path
            base_name = fname.lower()
            symbol_to_page[base_name] = rel_path
            symbol_to_page[Path(base_name).stem] = rel_path

def _skipped_mask(text):
    """Marks comments and quoted strings so tags inside them are ignored."""
    mask = bytearray(len(text))
    i = 0
    while i < len(text):
        if text.startswith("<!---", i):
            end = text.find("--->", i + 5)
            end = len(text) if end < 0 else end + 4
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            end = len(text) if end < 0 else end + 2
        elif text.startswith("//", i) and not (i > 0 and text[i - 1] == ":"):
            end = text.find("\n", i)
            end = len(text) if end < 0 else end
        elif text[i] in ("'", '"'):
            quote = text[i]
            end = i + 1
            while end < len(text):
                if text[end] == "\\":
                    end += 2
                    continue
                if text[end] == quote:
                    if end + 1 < len(text) and text[end + 1] == quote:
                        end += 2
                        continue
                    end += 1
                    break
                end += 1
        else:
            i += 1
            continue
        mask[i:end] = b"\x01" * (end - i)
        i = max(end, i + 1)
    return mask


def _tag_end(text, start):
    """Index just after the '>' that closes the tag at start, respecting quotes."""
    quote = None
    i = start + 1
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                if i + 1 < len(text) and text[i + 1] == quote:
                    i += 2
                    continue
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
        elif ch == ">":
            return i + 1
        i += 1
    return len(text)


def _attr(attrs, name):
    match = re.search(
        r'\b%s\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|([^\s>]+))' % re.escape(name),
        attrs,
        re.I,
    )
    if not match:
        return ""
    return next(group for group in match.groups() if group is not None)


def _without_comments(text):
    text = re.sub(r"<!---.*?--->", " ", text, flags=re.S)
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.S)
    return text


def _search_roots(code_root, target_path):
    """Folders to search when a component path is not a direct file under code_root."""
    home = Path.home().resolve()
    roots = [Path(code_root).resolve()]
    current = Path(target_path).resolve().parent
    highest = None
    for _ in range(6):
        if current == home or current == Path(current.anchor) or len(current.parts) < 3:
            break
        if (current / ".git").is_dir():
            highest = current
            break
        if _dir_has_cf(current):
            highest = current
        if current.parent == current:
            break
        current = current.parent
    if highest and highest not in roots:
        roots.append(highest)
    parent = Path(target_path).resolve().parent
    if parent not in roots:
        roots.append(parent)
    return roots


def _dir_has_cf(directory):
    if any(directory.glob("*.cfc")) or any(directory.glob("*.cfm")) or any(directory.glob("*.cfml")):
        return True
    try:
        children = list(directory.iterdir())
    except OSError:
        return False
    for child in children:
        if child.is_dir() and not child.name.startswith("."):
            if any(child.glob("*.cfc")) or any(child.glob("*.cfm")) or any(child.glob("*.cfml")):
                return True
    return False


def _looks_like_path(raw):
    raw = (raw or "").strip()
    if not raw or "#" in raw or " " in raw or any(ch in raw for ch in "(){}[]"):
        return False
    lower = raw.lower()
    if lower.startswith(("http://", "https://", "//")):
        return False
    if raw.endswith((".", "/", "\\")):
        return False
    return "/" in raw or "\\" in raw or "." in raw


def _path_candidates(value):
    value = (value or "").strip()
    if not value or "#" in value:
        pieces = []
    else:
        pieces = [value]
    if "," in value or "|" in value:
        pieces = [part.strip() for part in re.split(r"[,|]", value)]
    found = []
    for part in pieces:
        if _looks_like_path(part) or re.fullmatch(r"[A-Za-z_][\w]*", part or ""):
            if part and "#" not in part and " " not in part:
                found.append(part)
    return found


def _graph_key(found, code_root):
    found = Path(found).resolve()
    try:
        return found.relative_to(Path(code_root).resolve()).as_posix()
    except ValueError:
        return found.as_posix()


def _indexed_path(raw):
    clean = (raw or "").strip().strip("/\\")
    if not clean or "#" in clean:
        return None
    if "." in clean and not clean.lower().endswith((".cfc", ".cfm", ".cfml", ".js", ".css", ".html", ".htm")):
        suffix = clean.replace(".", "/").lower() + ".cfc"
    else:
        suffix = clean.replace("\\", "/").lower()
    hits = []
    for rel in page_title_map:
        norm = rel.replace("\\", "/").lower()
        if norm == suffix or norm.endswith("/" + suffix):
            hits.append(rel)
    if hits:
        return sorted(hits)[0]
    return None


def _resolve_key(raw, current_file, search_roots, code_root, allow_short):
    indexed = _indexed_path(raw)
    if indexed:
        return indexed
    found = None
    if current_file is not None and search_roots:
        found = resolve_cf_target(raw, current_file, search_roots)
    if found is not None:
        return _graph_key(found, code_root)
    if not allow_short:
        return None
    stem = raw.strip().split(".")[-1].lower()
    if stem in ("result", "data", "name", "value", "type", "text", "item", "list", "query", "form", "url"):
        return None
    title = resolve_component_page(raw)
    if title:
        return title
    return None


def _switch_blocks(text):
    mask = _skipped_mask(text)
    lower = text.lower()
    stack = []
    blocks = []
    i = 0
    while i < len(text):
        if mask[i]:
            i += 1
            continue
        if lower.startswith("<cfswitch", i) and (i == 0 or text[i - 1] != "<"):
            end = _tag_end(text, i)
            stack.append(end)
            i = max(end, i + 1)
            continue
        if lower.startswith("</cfswitch", i) and stack:
            start = stack.pop()
            if not stack:
                blocks.append(text[start:i])
            i = max(_tag_end(text, i), i + 1)
            continue
        i += 1
    return blocks


def _file_from_url(raw):
    """Path portion of a navigation URL. Query strings and anchors are not part of the file."""
    raw = (raw or "").strip()
    if not raw or raw.lower().startswith(("http://", "https://", "//", "javascript:", "mailto:", "about:")):
        return ""
    raw = raw.split("?")[0].split("#")[0].strip()
    if not raw or raw.endswith(("/", "\\", ".")):
        return ""
    if any(ch in raw for ch in " (){}[]"):
        return ""
    return raw


def _call_args(text, open_paren):
    """Arguments of the call whose opening parenthesis is at open_paren."""
    args = []
    start = open_paren + 1
    i = start
    quote = None
    depth = 1
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == quote:
                if i + 1 < len(text) and text[i + 1] == quote:
                    i += 2
                    continue
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                args.append(text[start:i].strip())
                return args
        elif ch == "," and depth == 1:
            args.append(text[start:i].strip())
            start = i + 1
        i += 1
    return args


def _assignment_value(text, start):
    i = start
    while i < len(text) and text[i] in " \t\r\n":
        i += 1
    if i >= len(text):
        return ""
    j = i
    quote = None
    while j < len(text):
        ch = text[j]
        if quote:
            if ch == quote:
                if j + 1 < len(text) and text[j + 1] == quote:
                    j += 2
                    continue
                quote = None
            j += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            j += 1
            continue
        if ch in ";\n":
            break
        j += 1
    return text[i:j].strip()


def _add_url_assigned(text, expr, add):
    name = expr.split(".")[-1]
    pattern = r'(?<![\w])%s\s*=\s*["\']([^"\']+)["\']' % re.escape(name)
    for match in re.finditer(pattern, text, re.I):
        path = _file_from_url(match.group(1))
        if path and _looks_like_path(path):
            add(path, True)


def _add_navigation_expr(text, expr, add):
    expr = (expr or "").strip().rstrip(";").strip()
    if not expr or expr.lower() in ("window.location", "window.location.href", "location", "location.href"):
        return
    literals = re.findall(r'["\']([^"\']*)["\']', expr)
    quoted_only = re.fullmatch(
        r'(?:["\'][^"\']*["\']\s*(?:&|\+)\s*)*["\'][^"\']*["\']',
        expr,
    )
    if literals and quoted_only:
        path = _file_from_url("".join(literals))
        if path and _looks_like_path(path):
            add(path, True)
        return
    if literals and expr[0] in ("'", '"'):
        path = _file_from_url(literals[0])
        if path and _looks_like_path(path):
            add(path, True)
        return
    if re.fullmatch(r"[A-Za-z_][\w.]*", expr):
        _add_url_assigned(text, expr, add)


def _add_window_navigation(text, add):
    for match in re.finditer(r"\bwindow\.open\s*\(", text, re.I):
        args = _call_args(text, match.end() - 1)
        if args:
            _add_navigation_expr(text, args[0], add)
    for match in re.finditer(r"\bwindow\.location(?:\.href)?\s*=", text, re.I):
        _add_navigation_expr(text, _assignment_value(text, match.end()), add)
    for match in re.finditer(r"\bwindow\.location\.(?:assign|replace)\s*\(", text, re.I):
        args = _call_args(text, match.end() - 1)
        if args:
            _add_navigation_expr(text, args[0], add)


def _component_refs(code_text):
    """Raw component and file references in a function or file, including cfswitch branches."""
    text = _without_comments(code_text)
    refs = []

    def add(raw, allow_short, keep_missing=True):
        raw = (raw or "").strip()
        if raw and "#" not in raw:
            refs.append((raw, allow_short, keep_missing))

    patterns = [
        r'\b(?:[A-Za-z_][\w]*\.)*objFactory\.(?:new|get)\s*\(\s*["\']([^"\']+)["\']',
        r'\bcreateObject\s*\(\s*["\']component["\']\s*,\s*["\']([^"\']+)["\']',
        r'\bnew\s+([A-Za-z_][\w.]*)\s*\(',
        r'\.(?:getBean|getInstance|getComponent)\s*\(\s*["\']([^"\']+)["\']',
        r'\binclude\s+["\']([^"\']+)["\']',
        r'\b(?:template|src|href)\s*=\s*["\']([^"\']+)["\']',
        r'\b(?:from|require\s*\(|import\s*\()\s*["\']([^"\']+)["\']',
        r'</?cf_([A-Za-z_][\w]*)\b',
    ]
    for pattern in patterns:
        for match in re.finditer(pattern, text, re.I):
            add(match.group(1), True)

    for match in re.finditer(r'<(cf(?:object|invoke|include|module)|form|cflocation)\b', text, re.I):
        end = _tag_end(text, match.start())
        attrs = text[match.start():end]
        kind = match.group(1).lower()
        if kind in ("cfobject", "cfinvoke"):
            add(_attr(attrs, "component"), True)
            expr = _attr(attrs, "component")
            var_match = re.fullmatch(r"#([A-Za-z_][\w.]*)#", expr or "")
            if var_match:
                _add_assigned(text, var_match.group(1), add)
        elif kind == "cfinclude":
            add(_attr(attrs, "template"), True)
        elif kind == "cfmodule":
            add(_attr(attrs, "template") or _attr(attrs, "name"), True)
        elif kind == "form":
            add(_attr(attrs, "action"), True)
        elif kind == "cflocation":
            add(_attr(attrs, "url"), True)

    for match in re.finditer(
        r'\bcreateObject\s*\(\s*["\']component["\']\s*,\s*([^)]*)\)',
        text,
        re.I,
    ):
        expr = match.group(1).strip()
        literals = re.findall(r'["\']([^"\']*)["\']', expr)
        if literals and re.fullmatch(r'(?:["\'][^"\']*["\']\s*&\s*)*["\'][^"\']*["\']', expr):
            add("".join(literals), True)
        elif re.fullmatch(r"[A-Za-z_][\w.]*", expr):
            _add_assigned(text, expr, add)

    simple_cases = []
    for block in _switch_blocks(text):
        for match in re.finditer(r"<cfcase\b", block, re.I):
            end = _tag_end(block, match.start())
            for cand in _path_candidates(_attr(block[match.start():end], "value")):
                if "." in cand or "/" in cand or "\\" in cand:
                    add(cand, True)
                elif re.fullmatch(r"[A-Za-z_][\w]*", cand):
                    simple_cases.append(cand)
        for match in re.finditer(r'=\s*["\']([^"\']+)["\']', block):
            for cand in _path_candidates(match.group(1)):
                if _looks_like_path(cand):
                    add(cand, True)

    prefixes = [
        match.group(1)
        for match in re.finditer(r'["\']([A-Za-z_][\w.]*\.)["\']\s*&', text)
    ]
    for prefix in prefixes:
        for name in simple_cases:
            add(prefix + name, True, False)
    _add_window_navigation(text, add)
    _add_prefix_custom_tags(text, add)
    return refs


def _script_named_arg(args, name):
    match = re.search(
        r'\b%s\s*(?:=|:)\s*(?:"([^"]*)"|\'([^\']*)\'|([^\s,)]+))' % re.escape(name),
        args,
        re.I,
    )
    if not match:
        return ""
    return next(group for group in match.groups() if group is not None)


def _cfimport_taglibs(text):
    """prefix -> tag library directory, from cfimport in this source."""
    libraries = {}
    mask = _skipped_mask(text)
    for match in re.finditer(r"<cfimport\b", text, re.I):
        if mask[match.start()]:
            continue
        attrs = text[match.start():_tag_end(text, match.start())]
        prefix = _attr(attrs, "prefix").strip()
        taglib = _attr(attrs, "taglib").strip()
        if prefix and taglib and "#" not in prefix and "#" not in taglib:
            libraries[prefix.lower()] = taglib
    for match in re.finditer(r"\bcfimport\s*\(", text, re.I):
        if mask[match.start()]:
            continue
        end = _call_end(text, match.end() - 1)
        args = text[match.end():end - 1]
        prefix = _script_named_arg(args, "prefix").strip()
        taglib = _script_named_arg(args, "taglib").strip().strip("\"'")
        if prefix and taglib and "#" not in prefix and "#" not in taglib:
            libraries[prefix.lower()] = taglib
    return libraries


def _add_prefix_custom_tags(text, add):
    """<prefix:customTag> from a cfimport tag library. <cf_customTag> is handled separately."""
    libraries = _cfimport_taglibs(text)
    if not libraries:
        return
    mask = _skipped_mask(text)
    for match in re.finditer(r"<\s*/?\s*([A-Za-z_][\w]*)\s*:\s*([A-Za-z_][\w]*)\b", text):
        if mask[match.start()]:
            continue
        taglib = libraries.get(match.group(1).lower())
        if not taglib:
            continue
        folder = taglib.replace("\\", "/").rstrip("/")
        add(folder + "/" + match.group(2) + ".cfm", True)


def _add_assigned(text, expr, add):
    name = expr.split(".")[-1]
    pattern = r'(?<![\w])%s\s*=\s*["\']([^"\']+)["\']' % re.escape(name)
    for match in re.finditer(pattern, text, re.I):
        for cand in _path_candidates(match.group(1)):
            if _looks_like_path(cand):
                add(cand, True)


def _expand_graph(dep_graph, search_roots, code_root):
    """Load dependency lists for files discovered outside the initial index."""
    pending = list(dep_graph.keys())
    seen = set()
    while pending:
        key = pending.pop()
        if key in seen:
            continue
        seen.add(key)
        for child in dep_graph.get(key, []):
            if child in dep_graph:
                pending.append(child)
                continue
            path = _file_for_key(child, code_root, search_roots)
            if path is None:
                dep_graph[child] = []
            else:
                dep_graph[child] = extract_raw_code_dependencies(
                    path.read_text(encoding="utf-8", errors="ignore"),
                    child,
                    current_file=path,
                    search_roots=search_roots,
                    code_root=code_root,
                )
            pending.append(child)


def _file_for_key(key, code_root, search_roots):
    candidate = Path(key)
    if candidate.is_file():
        return candidate
    for root in [code_root, *search_roots]:
        found = Path(root) / key
        if found.is_file():
            return found
    return None


def extract_raw_code_dependencies(code_text, current_title, current_file=None, search_roots=None, code_root=None):
    """Scans CFML/CFScript for component and file references, including cfswitch branches."""
    if code_root is None:
        code_root = Path(".").resolve()
    if search_roots is None:
        search_roots = [Path(code_root)]
    deps = set()
    for raw, allow_short, keep_missing in _component_refs(code_text):
        if raw.lower().startswith("cf_"):
            raw = raw[3:] + ".cfm"
        key = _resolve_key(raw, current_file, search_roots, code_root, allow_short)
        if not key and keep_missing and _looks_like_path(raw):
            key = raw
        if key and key != current_title:
            deps.add(key)
    return sorted(deps)

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Publish Markdown docs to Confluence.")
    parser.add_argument(
        "--source-dir",
        default=SOURCE_DIR,
        help="Directory containing the Markdown files to upload.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview XHTML output locally without creating pages in Confluence.",
    )
    parser.add_argument(
        "--output-dir",
        default=DRY_RUN_OUTPUT_DIR,
        help="Directory to write XHTML preview files during a dry run.",
    )
    parser.add_argument(
        "--tree-only",
        action="store_true",
        help="Generate only the recursive Confluence dependency tree locally without calling Confluence API.",
    )
    parser.add_argument(
        "--copy",
        action="store_true",
        help="Copy the generated dependency tree to the Windows clipboard.",
    )
    parser.add_argument(
        "--root-file",
        default=None,
        help="Optional active file path to use as the root of the dependency tree.",
    )
    parser.add_argument(
        "--function-line",
        type=int,
        default=None,
        help="1-based cursor line. With --tree-only, the tree starts at the function on this line.",
    )
    args = parser.parse_args()

    SOURCE_DIR = args.source_dir
    DRY_RUN = args.dry_run
    DRY_RUN_OUTPUT_DIR = args.output_dir

    if args.tree_only:
        if not args.root_file:
            print("Error: --root-file is required when running --tree-only.")
            sys.exit(1)

        code_root = Path(SOURCE_DIR).resolve()
        target_path = Path(args.root_file).resolve()

        if not target_path.exists():
            print(f"Error: File not found: {target_path}")
            sys.exit(1)

        root_source = None
        root_label = None
        if args.function_line:
            source_text = target_path.read_text(encoding="utf-8", errors="ignore")
            fn = enclosing_function(source_text, args.function_line)
            if not fn:
                print("Cursor is not inside a function.", file=sys.stderr)
                sys.exit(1)
            root_source = function_dependency_source(source_text, fn)
            try:
                rel = target_path.relative_to(code_root).as_posix()
            except ValueError:
                rel = target_path.name
            root_label = "{} :: {}".format(rel, fn["name"])

        ascii_tree, tree_xhtml = build_code_dependency_tree(
            code_root, target_path, root_source=root_source, root_label=root_label
        )

        print("\n=== Component Dependency Tree Preview ===\n")
        print(ascii_tree)
        print("\n=========================================\n")

        if args.function_line:
            sys.exit(0)

        approve = input("Approve and append this checklist to a Confluence page? [y/n]: ").strip().lower()
        if approve != "y":
            print("Cancelled — no changes made to Confluence.")
            sys.exit(0)

        page_input = input("Paste the Confluence page URL (or numeric Page ID): ").strip()
        id_match = re.search(r"/pages/(\d+)", page_input) or re.fullmatch(r"(\d+)", page_input)

        if not id_match:
            print("Error: Could not find a valid Confluence Page ID in that URL.")
            sys.exit(1)

        target_page_id = id_match.group(1)

        url = f"{CONFLUENCE_BASE_URL}/rest/api/content/{target_page_id}"
        resp = requests.get(url, auth=AUTH, headers=HEADERS, params={"expand": "version,body.storage"})
        resp.raise_for_status()
        page_data = resp.json()

        title = page_data["title"]
        current_ver = page_data["version"]["number"]
        existing_body = page_data.get("body", {}).get("storage", {}).get("value", "")

        combined_body = f"{existing_body}<hr />{tree_xhtml}"
        update_confluence_page(target_page_id, title, current_ver, combined_body)
        print(f"\nSuccess! Appended dependency checklist to '{title}' (v{current_ver} -> v{current_ver + 1}).")
    else:
        publish_directory(Path(SOURCE_DIR))