import re
from pathlib import Path


def extract_dependencies(file_path, content):
    """Files referenced by this source. Same scan the dependency tree uses."""
    from publish_to_confluence import dependency_rows_from_source
    return dependency_rows_from_source(file_path, content)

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
    if search_roots:
        code_root = Path(search_roots[0]).resolve()
    else:
        code_root = entry.parent
    from publish_to_confluence import included_files
    files, rows = included_files(entry, code_root)
    direct_deps = rows.get(entry, [])
    nested_deps = []
    seen_nested = set()
    for path in files:
        if path == entry:
            continue
        for row in rows.get(path, []):
            key = (row.get("type"), row.get("target", "").lower(), path.name)
            if key not in seen_nested:
                seen_nested.add(key)
                nested_deps.append(dict(row, source_file=path.name))
    return direct_deps, nested_deps, files