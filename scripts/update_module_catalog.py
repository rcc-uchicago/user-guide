#!/usr/bin/env python3
"""Update one cluster's modules in docs/software/software_modules.json from its modulefiles.

Run this on the cluster (it needs read access to the modulefile tree), then
commit the updated JSON. The "Software Module Catalog" pages are rendered from
the JSON at build time by hooks/module_catalog.py, so no access to /software is
needed when the docs are built.

    python3 scripts/update_module_catalog.py --cluster midway3
    python3 scripts/update_module_catalog.py --cluster midway2 --modulepath /software/modulefiles2

PyYAML is used if available; otherwise a simple line-based parser reads the
.yaml files (enough for the name/description/tags/url fields used here).

For every module (top-level directory under --modulepath) the script collects:
  * the versions, i.e. what `module avail` shows: every file below the module
    directory that starts with the "#%Module" magic cookie
  * the default version from .version (if present, else the newest version)
  * description and url from the .yaml next to the default (or newest) version
  * the union of the `tags:` from all versions' .yaml files
then applies the corrections for this cluster in scripts/module_catalog_overrides.json
(for .yaml files with wrong metadata that cannot be fixed right away).

The JSON holds both clusters. Each package has an id, a display name, a tier
("list" or "full") and one entry per cluster it is installed on:
    "clusters": {"<cluster>": {"module", "versions", "default",
                               "description", "url", "tags"}}
"full" packages also carry hand-curated fields (summary, fields, features,
docs, how_to_run, review, notes). Only the --cluster entries are rewritten:
the other cluster and all curated fields are kept as they are. A module is
matched to a package by its module name on this cluster, else by package id;
new modules are added as "list" packages, and modules that are gone are
removed from this cluster (a "list" package left on no cluster is dropped).
"""

import argparse
import datetime
import json
import os
import re
import sys

try:
    import yaml
except ImportError:  # e.g. an older system Python without PyYAML
    yaml = None

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_OUTPUT = os.path.join(HERE, "..", "docs", "software", "software_modules.json")
DEFAULT_OVERRIDES = os.path.join(HERE, "module_catalog_overrides.json")


def natural_key(s):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


def is_modulefile(path):
    try:
        with open(path, "rb") as f:
            return f.read(8) == b"#%Module"
    except OSError:
        return False


def find_versions(moddir):
    """Return module versions (paths relative to moddir), like `module avail`."""
    versions = []
    for root, dirs, files in os.walk(moddir, followlinks=True):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for fname in files:
            if fname.startswith(".") or fname.endswith((".yaml", ".yml", "~")):
                continue
            path = os.path.join(root, fname)
            if is_modulefile(path):
                versions.append(os.path.relpath(path, moddir))
    return sorted(versions, key=natural_key)


def read_default(moddir):
    path = os.path.join(moddir, ".version")
    try:
        with open(path) as f:
            lines = [l for l in f if not l.lstrip().startswith("#")]  # skip commented-out defaults
    except OSError:
        return ""
    found = re.findall(r'ModulesVersion\s+"?([^"\s]+)"?', "".join(lines))
    return found[-1] if found else ""


def read_hidden(moddir, name):
    """Return (whole module hidden, set of hidden versions) from .modulerc."""
    hidden_all, hidden = False, set()
    try:
        with open(os.path.join(moddir, ".modulerc")) as f:
            lines = f.readlines()
    except OSError:
        return hidden_all, hidden
    for line in lines:
        words = line.split()
        if not words or words[0] != "module-hide":
            continue
        for w in words[1:]:
            if w.startswith("-"):
                continue
            if w == name:
                hidden_all = True
            elif w.startswith(name + "/"):
                hidden.add(w[len(name) + 1:])
    return hidden_all, hidden


def parse_lenient(text):
    """Fallback for .yaml files that are not valid YAML (or when PyYAML is missing).

    Reads top-level `key: value` lines; any following line that is not a new
    top-level key is treated as a continuation of the previous value.
    """
    raw = {}
    key = None
    for line in text.splitlines():
        m = re.match(r"^([A-Za-z][\w-]*):(?:\s+(.*)|$)", line)
        if m:
            key = m.group(1)
            raw[key] = [(m.group(2) or "").strip()]
        elif key is not None and line.strip() and not line.lstrip().startswith("#"):
            raw[key].append(line.strip())
    data = {}
    for key, parts in raw.items():
        first = parts[0]
        if first in ("|", "|-", "|+", ">", ">-", ">+"):
            parts = parts[1:]
        items = [p for p in parts[1:] if p]
        if not first and items and all(p.startswith("- ") or p == "-" for p in items):
            data[key] = [p[1:].strip().strip("'\"") for p in items]  # block sequence
            continue
        value = " ".join(p for p in parts if p).strip()
        if value.startswith("["):
            end = value.find("]")
            value = value[1:end if end >= 0 else len(value)]
            data[key] = [v.strip().strip("'\"") for v in value.split(",")]
        else:
            data[key] = value.strip("'\"")
    return data


def load_yaml(path):
    try:
        with open(path, errors="replace") as f:
            text = f.read()
    except OSError as e:
        print(f"warning: cannot read {path}: {e}", file=sys.stderr)
        return {}
    if yaml is not None:
        try:
            data = yaml.safe_load(text)
            if isinstance(data, dict):
                return data
        except yaml.YAMLError:
            pass
    return parse_lenient(text)


def as_list(value):
    if value is None:
        return []
    if isinstance(value, str):
        value = value.split(",")
    if not isinstance(value, (list, tuple)):
        value = [value]
    return [str(v).strip() for v in value if v is not None and str(v).strip()]


def clean(text):
    """Collapse whitespace into single spaces."""
    if text is None:
        return ""
    return " ".join(str(text).split())


def collect(modulepath):
    entries = []
    for name in sorted(os.listdir(modulepath), key=natural_key):
        moddir = os.path.join(modulepath, name)
        if name.startswith(".") or not os.path.isdir(moddir):
            continue
        hidden_all, hidden = read_hidden(moddir, name)
        if hidden_all:
            continue
        versions = [v for v in find_versions(moddir) if v not in hidden]
        if not versions:
            continue
        default = read_default(moddir)
        if default not in versions:
            default = ""

        metas = {}
        for v in versions:
            for ext in (".yaml", ".yml"):
                ypath = os.path.join(moddir, v + ext)
                if os.path.isfile(ypath):
                    metas[v] = load_yaml(ypath)
                    break

        # Prefer metadata of the default version, then the newest version.
        order = ([default] if default else []) + list(reversed(versions))
        description = url = ""
        for v in order:
            meta = metas.get(v, {})
            description = description or clean(meta.get("description"))
            url = url or clean(meta.get("url"))

        tags = []
        seen = set()
        for v in order:
            for tag in as_list(metas.get(v, {}).get("tags")):
                tag = clean(tag).lower()
                if tag and tag not in seen:
                    seen.add(tag)
                    tags.append(tag)

        entries.append({
            "module": name,
            "versions": versions,
            "default": default or versions[-1],  # what `module load <name>` loads
            "tags": tags,
            "url": url,
            "description": description,
        })
    return entries


def apply_overrides(entries, path, cluster):
    """Replace description/url/tags of modules listed for `cluster` in the overrides file."""
    if not path or not os.path.isfile(path):
        return
    with open(path) as f:
        overrides = json.load(f).get(cluster, {})
    by_name = {e["module"]: e for e in entries}
    for name, fields in overrides.items():
        entry = by_name.get(name)
        if entry is None:
            print(f"note: override for '{name}' ignored: no such module on {cluster}", file=sys.stderr)
            continue
        changed = False
        for field, value in fields.items():
            if field == "tags":
                value = [clean(t).lower() for t in as_list(value)]
            elif field in ("description", "url"):
                value = clean(value)
            else:
                print(f"warning: override for '{name}': unknown field '{field}'", file=sys.stderr)
                continue
            if entry[field] != value:
                entry[field] = value
                changed = True
        if not changed:
            print(f"note: override for '{name}' is no longer needed; remove it from {path}",
                  file=sys.stderr)


def merge(catalog, entries, cluster, label, exported):
    """Replace the `cluster` entries of the packages in `catalog` with `entries`."""
    clusters = catalog.setdefault("clusters", [])
    info = next((c for c in clusters if c.get("id") == cluster), None)
    if info is None:
        info = {"id": cluster, "label": label or cluster.capitalize(), "sample": False}
        clusters.append(info)
    elif label:
        info["label"] = label
    info["exported"] = exported

    packages = catalog.setdefault("packages", [])
    by_module = {p["clusters"][cluster]["module"]: p
                 for p in packages if cluster in p.get("clusters", {})}
    by_id = {p["id"]: p for p in packages}
    found = set()
    added, removed = [], []
    for e in entries:
        name = e["module"]
        pkg = by_module.get(name)
        if pkg is None:
            pkg = by_id.get(name)
            if pkg is not None and (cluster in pkg["clusters"] or id(pkg) in found):
                pkg = None  # id taken by a package with another module on this cluster
        if pkg is None:
            pid = name if name not in by_id else f"{name}-{cluster}"
            pkg = {"id": pid, "tier": "list", "clusters": {}, "name": name}
            packages.append(pkg)
            by_id[pid] = pkg
            added.append(name)
        found.add(id(pkg))
        pkg["clusters"][cluster] = {k: e[k] for k in
                                    ("module", "versions", "default", "description", "url", "tags")}

    for pkg in list(packages):
        if cluster in pkg.get("clusters", {}) and id(pkg) not in found:
            removed.append(pkg["clusters"].pop(cluster)["module"])
            if not pkg["clusters"]:
                if pkg.get("tier") == "list":
                    packages.remove(pkg)
                else:
                    print(f"warning: '{pkg['id']}' has curated content but is no longer "
                          "installed on any cluster; remove it by hand if it is gone for good",
                          file=sys.stderr)
    packages.sort(key=lambda p: natural_key(p["id"]))
    return added, removed


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--modulepath", default="/software/modulefiles")
    p.add_argument("--cluster", required=True, help="cluster name, e.g. midway3 or midway2")
    p.add_argument("--label", help="cluster name shown on the pages (default: kept, or e.g. Midway3)")
    p.add_argument("-o", "--output", default=DEFAULT_OUTPUT,
                   help="catalog JSON to update in place (default: %(default)s)")
    p.add_argument("--overrides", default=DEFAULT_OVERRIDES,
                   help="JSON file with metadata corrections (default: %(default)s)")
    args = p.parse_args()
    args.cluster = args.cluster.lower()

    entries = collect(args.modulepath)
    apply_overrides(entries, args.overrides, args.cluster)

    catalog = {}
    if os.path.isfile(args.output):
        with open(args.output, encoding="utf-8") as f:
            catalog = json.load(f)
    exported = datetime.datetime.now().replace(microsecond=0).isoformat()
    added, removed = merge(catalog, entries, args.cluster, args.label, exported)

    tmp = args.output + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(catalog, f, indent=1, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, args.output)

    untagged = sum(1 for e in entries if not e["tags"])
    print(f"Wrote {len(entries)} {args.cluster} modules ({untagged} without tags) "
          f"to {os.path.normpath(args.output)}")
    for what, names in (("added", added), ("removed", removed)):
        if names:
            print(f"  {what} {len(names)}: {', '.join(names)}")


if __name__ == "__main__":
    main()
