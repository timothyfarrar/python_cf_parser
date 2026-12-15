import sys
import traceback
from pathlib import Path
from cf_parser import parse_cf_file
from publish_to_confluence import dependency_rows_from_source, function_trees_markdown, included_files
import shutil

FENCE = chr(96) * 3

def render_function_markdown(func):
    # Emit Confluence anchor macro right before the heading
    md_lines = [
        f'<ac:structured-macro ac:name="anchor"><ac:parameter ac:name="">{func["name"]}</ac:parameter></ac:structured-macro>',
        f"### `{func['name']}()`",
        "",
        f"**Access:** `{func.get('access', 'public')}` | **Return Type:** `{func.get('returntype', 'any')}`",
        "",
    ]
    # Add arguments, description, or code snippet here...
    return "\n".join(md_lines)

def to_markdown(file_path, url_vars, form_vars, cfparams, functions, page_story, page_pseudo, js_pseudo, deps, function_trees=None):

    file_name = Path(file_path).name
    lines = [f"# `{file_name}`\n"]

    # 1. USER STORY (Disabled for now - logic preserved in cf_logic.py)
    # lines.append("## User Story")
    # lines.append(page_story)
    # lines.append("")

    lines.append("## Outline")
    
    lines.append("### Referenced Files & Dependencies")
    if deps:
        lines.append("| Type | File / Component | Reference Syntax |")
        lines.append("| :--- | :--- | :--- |")
        for d in deps:
            lines.append(
                f"| {d.get('type', '')} | `{d.get('target', '')}` | `{d.get('detail', '')}` |"
            )
    else:
        lines.append("_No external components, includes, custom tags, or assets detected._")
    lines.append("")

    lines.append("### Request Parameters (`URL` & `FORM`)")
    if url_vars or form_vars:
        lines.append("| Scope | Variable | Referenced |")
        lines.append("| :--- | :--- | :--- |")
        for v in url_vars:
            lines.append(f"| `URL` | `{v}` | Yes |")
        for v in form_vars:
            lines.append(f"| `FORM` | `{v}` | Yes |")
    else:
        lines.append("_No direct `URL` or `FORM` references detected._")
    lines.append("")

    if cfparams:
        lines.append("### Declared `<cfparam>` Defaults")
        lines.append("| Name | Type | Default |")
        lines.append("| :--- | :--- | :--- |")
        for p in cfparams:
            lines.append(f"| `{p.get('name', '')}` | `{p.get('type', 'any')}` | `{p.get('default', '')}` |")
        lines.append("")

    lines.append("### Functions & Signatures")
    if functions:
        for fn in functions:
            lang = fn.get("language", "ColdFusion")
            lines.append(f"#### `{fn['name']}()` — [{lang}]")
            lines.append(
                f"- **Language:** `{lang}` | **Access:** `{fn['access']}` | **Return Type:** `{fn['returntype']}`"
            )

            # lines.append(f"#### `{fn['name']}()`")
            # lines.append(f"- **Access:** `{fn['access']}` | **Return Type:** `{fn['returntype']}`")
            if fn["hint"]:
                lines.append(f"- **Description:** {fn['hint']}")
            # lines.append(f"- **Function User Story:** {fn['user_story']}")
            if fn["args"]:
                lines.append("\n| Argument | Type | Required | Default | Hint |")
                lines.append("| :--- | :--- | :--- | :--- | :--- |")
                for a in fn["args"]:
                    lines.append(
                        f"| `{a.get('name', '')}` | `{a.get('type', 'any')}` | `{a.get('required', 'false')}` | `{a.get('default', '')}` | {a.get('hint', '')} |"
                    )
            else:
                lines.append("\n_No arguments._")
            lines.append("\n**Function Pseudocode:**")
            lines.append(f"{FENCE}text")
            lines.append(fn["pseudocode"])
            lines.append(f"{FENCE}\n")
            tree = (function_trees or {}).get(fn["name"])
            if tree:
                lines.append("**Dependency tree:**")
                lines.append(f"{FENCE}text")
                lines.append(tree)
                lines.append(f"{FENCE}\n")
    else:
        lines.append("_No functions defined in this file._\n")

    lines.append("## Page Pseudocode (ColdFusion -> Java Target)")
    lines.append(f"{FENCE}java")
    lines.append(page_pseudo)
    lines.append(f"{FENCE}\n")
    # if page_pseudo and page_pseudo.strip() != "PROCESS template output / variable assignments":
    #     lines.append("## Server-Side & HTML Display Pseudocode (ColdFusion / HTML -> Java Target)")
    #     lines.append(f"{FENCE}java")
    #     lines.append(page_pseudo)
    #     lines.append(f"{FENCE}\n")

    # if js_pseudo:
    #     lines.append("## Client-Side JavaScript Pseudocode (Inline `<script>`)")
    #     lines.append(f"{FENCE}javascript")
    #     lines.append(js_pseudo)
    #     lines.append(f"{FENCE}\n")

    return "\n".join(lines)


def process_target(target_path, out_dir=None):
    target = Path(target_path).resolve()
    print(f"[cf_docgen] Target: {target}", flush=True)

    if not target.exists():
        print(f"[cf_docgen] ERROR: Target path does not exist: {target}", flush=True)
        sys.exit(1)

    if not out_dir or out_dir.strip() in ("", "\\docs", "/docs"):
        base = target.parent if target.is_file() else target
        out_root = base / "docs"
    else:
        out_root = Path(out_dir).resolve()

    code_root = out_root.parent
    dep_rows = None
    if target.is_file():
        files, dep_rows = included_files(target, code_root)
    else:
        files = [
            f for f in target.rglob("*")
            if f.is_file() and f.suffix.lower() in (".cfm", ".cfc", ".cfml")
        ]

    doc_map = {}
    for f in files:
        try:
            rel = f.relative_to(out_root.parent)
        except ValueError:
            rel = Path(f.name) if target.is_file() else f.relative_to(target)
        rel_path = Path(rel)
        doc_map[f.resolve()] = out_root / rel_path.with_name(rel_path.name + ".md")

    generated_docs = []

    for f in files:
        f_res = f.resolve()
        out_file = doc_map[f_res]
        is_primary = (f_res == target)
        needs_gen = (
            is_primary
            or not out_file.exists()
            or f_res.stat().st_mtime > out_file.stat().st_mtime
        )

        if not needs_gen:
            continue

        url_v, form_v, params, funcs, p_story, p_pseudo, j_pseudo, _deps = parse_cf_file(f)
        if dep_rows is not None and f_res in dep_rows:
            deps = dep_rows[f_res]
        else:
            deps = dependency_rows_from_source(
                f, f.read_text(encoding="utf-8", errors="ignore"), code_root
            )
        function_trees = None
        if f.suffix.lower() == ".cfc":
            function_trees = function_trees_markdown(f, code_root)
        md = to_markdown(
            f, url_v, form_v, params, funcs, p_story, p_pseudo, j_pseudo, deps, function_trees
        )
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_text(md.replace("\r\n", "\n").replace("\r", "\n"), encoding="utf-8", newline="\n")
        generated_docs.append(out_file)

    # Refresh staging folder while preserving subfolder structure (safe against OneDrive/Explorer locks)
    staging_dir = out_root / "_upload_batch"
    if staging_dir.exists():
        for old_file in sorted(staging_dir.rglob("*"), reverse=True):
            try:
                if old_file.is_file():
                    old_file.unlink()
                elif old_file.is_dir():
                    old_file.rmdir()
            except OSError:
                pass
    staging_dir.mkdir(parents=True, exist_ok=True)

    all_feature_docs = sorted(doc_map.values(), key=lambda p: (p != doc_map.get(target), str(p)))
    staged_files = []

    for doc_path in all_feature_docs:
        try:
            rel_doc = doc_path.relative_to(out_root)
        except ValueError:
            rel_doc = Path(doc_path.name)
        dest = staging_dir / rel_doc
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(doc_path, dest)
        staged_files.append((doc_path, rel_doc))

    # Print Confluence Upload Manifest & Staging Path
    print("\n" + "=" * 64, flush=True)
    print(f"CONFLUENCE UPLOAD MANIFEST ({len(all_feature_docs)} file(s))", flush=True)
    print(f"Staging Folder: {staging_dir}", flush=True)
    print("=" * 64, flush=True)
    for idx, (orig_path, rel_doc) in enumerate(staged_files, start=1):
        status = "GENERATED" if orig_path in generated_docs else "UP-TO-DATE"
        print(f"  {idx}. [{status}] {rel_doc}", flush=True)
    print("=" * 64 + "\n", flush=True)

if __name__ == "__main__":
    try:
        args = sys.argv[1:]
        if not args:
            print("Usage: python cf_docgen.py <file_or_folder> [output_folder]", flush=True)
            sys.exit(1)
        t_arg = args.pop(0)
        o_arg = args.pop(0) if args else None
        process_target(t_arg, o_arg)
    except Exception:
        err_text = traceback.format_exc()
        print(f"[cf_docgen] FATAL ERROR:\n{err_text}", file=sys.stderr, flush=True)
        error_log = Path(__file__).resolve().parent / "cf_docgen_error.log"
        error_log.write_text(err_text, encoding="utf-8")
        sys.exit(1)