"""Expose the vault's folder structure and PARA policy so the calling LLM can
choose the right destination folder itself — no classifier needed on the server.

Two sources for the 30-Resources whitelists:

* ``TAXONOMY_CMD`` configured (Thomas's server): the vault's own taxonomy module
  (``~/.hermes/scripts/lib/taxonomy.py --json``) is the single reader of the
  ``_whitelist.yaml`` files. Its legal-destination list also prunes the folder
  tree, so retired/legacy folders under ``30-Resources/`` are never offered.
* not configured (generic install): the yamls are read here, and only the
  subfolders they list are offered under a whitelisted domain.
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
from pathlib import Path

import yaml

# Top-level folders that are never classification targets even if present.
# 90-Archive is excluded on purpose: it is a terminal store (종료·폐기), not a
# destination for new notes.
_ROOT_EXCLUDE = {"attachments", "Wiki", "90-Archive"}
# PARA buckets follow an ``NN-`` numeric prefix (00-, 01-, 10-, 40-, 90- ...).
_PARA_ROOT = re.compile(r"^\d{2}-")
_RESOURCES = "30-Resources"
_WHITELIST_DOMAINS = ("30-Resources/AI", "30-Resources/Development")
_CMD_TIMEOUT = 20

# Short, stable summary of the PARA policy the vault follows. Kept compact on
# purpose: it is guidance for the model, not a spec dump.
PARA_POLICY = """\
PARA buckets (pick the most specific fit):
- 01-Inbox/        new unsorted captures; Daily/ for journal, Web-Clippings/ for URLs
- 10-Projects/     active work with an end date (e.g. Development/, Github-*/)
- 20-Areas/        ongoing responsibilities (People/, Daily-Brain/, Journal/)
- 30-Resources/    reference material — ONLY the whitelisted folders listed below
- 40-프롬프트/      reusable prompts / prompt engineering assets
- 00-System/, 02-Todo/, 03-Staging/  system, dashboards, HIL staging (rarely a save target)
- docs/            project/engineering docs

The folder list below is scanned live from disk (new NN-* buckets appear without a
code change); under 30-Resources/ it is limited to the whitelisted destinations.
(90-Archive/, attachments/, Wiki/ are intentionally excluded as destinations.)

Rules:
- Never write a .md file to the vault root.
- 30-Resources/AI/ and 30-Resources/Development/ have subcategory whitelists (below);
  pick one of their categories (never the domain root). If none fits, use that
  whitelist's `fallback`.
- Purpose Gate: a note saved into 30-Resources/ or 03-Staging/ must have frontmatter
  `collectionPurpose: "<why it is kept / how it will be reused, one sentence>"`.
  Without one, save it to 01-Inbox/ instead.
- If unsure, put it in 01-Inbox/ (URLs: 01-Inbox/Web-Clippings/) and the nightly
  classifier will sort it.
"""


def _load_whitelist(vault_root: Path, rel: str) -> dict | None:
    path = vault_root / rel
    if not path.is_file():
        return None
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    cats = data.get("categories", {})
    if not isinstance(cats, dict):
        return None
    simplified = {name: (meta or {}).get("description", "") for name, meta in cats.items()}
    return {"categories": simplified, "fallback": data.get("fallback")}


def _from_taxonomy_cmd(cmd: str, vault_root: Path) -> dict | None:
    """Run the vault's taxonomy module; None if it is unusable (caller falls back)."""
    try:
        proc = subprocess.run(
            shlex.split(cmd) + ["--vault", str(vault_root)],
            capture_output=True, text=True, timeout=_CMD_TIMEOUT,
        )
        if proc.returncode != 0:
            return None
        data = json.loads(proc.stdout)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) and "legal_destinations" in data else None


def _discover_roots(vault_root: Path) -> list[str]:
    """Discover PARA bucket folders from disk: any top-level ``NN-*`` dir plus
    ``docs``. Beats a hardcoded list — new buckets (e.g. 40-프롬프트, 50-*) are
    picked up automatically."""
    roots: list[str] = []
    for child in sorted(vault_root.iterdir()):
        if not child.is_dir():
            continue
        name = child.name
        if name.startswith(".") or name in _ROOT_EXCLUDE:
            continue
        if _PARA_ROOT.match(name) or name == "docs":
            roots.append(name)
    return roots


def _folder_tree(vault_root: Path, max_depth: int = 2,
                 resources_allowed: set[str] | None = None) -> list[str]:
    """List visible folders (depth-limited) under the PARA buckets, relative.

    ``resources_allowed``: when given, folders under 30-Resources/ are kept only if
    they are in this set (or are an ancestor of an entry in it)."""
    roots = _discover_roots(vault_root)
    out: list[str] = []
    for root in roots:
        base = vault_root / root
        if not base.is_dir():
            continue
        out.append(root + "/")
        for child in sorted(base.rglob("*")):
            if not child.is_dir():
                continue
            rel = child.relative_to(vault_root)
            if any(part.startswith(".") for part in rel.parts):
                continue
            if len(rel.parts) > max_depth:
                continue
            rel_s = rel.as_posix()
            if resources_allowed is not None and rel_s.startswith(_RESOURCES + "/"):
                if rel_s not in resources_allowed and not any(
                    a.startswith(rel_s + "/") for a in resources_allowed
                ):
                    continue
            out.append(rel_s + "/")
    return out


def build_taxonomy(vault_root: Path, taxonomy_cmd: str | None = None) -> dict:
    data = _from_taxonomy_cmd(taxonomy_cmd, vault_root) if taxonomy_cmd else None
    if data is not None:
        allowed = set(data.get("legal_destinations") or []) | set(
            data.get("resources_domains") or []
        )
        whitelists = {}
        for dom in _WHITELIST_DOMAINS:
            wl = (data.get("whitelists") or {}).get(dom)
            whitelists[dom] = (
                {"categories": wl.get("categories", {}), "fallback": wl.get("fallback"),
                 "auto_only": wl.get("auto_only", [])}
                if isinstance(wl, dict) else None
            )
        return {
            "policy": PARA_POLICY,
            "folders": _folder_tree(vault_root, resources_allowed=allowed),
            "whitelists": whitelists,
            # exact folders a note may be saved into (domain roots are not destinations)
            "resources_destinations": sorted(
                f for f in (data.get("legal_destinations") or [])
                if f.startswith(_RESOURCES + "/")
            ),
            "taxonomy_source": "vault taxonomy module",
        }

    whitelists = {dom: _load_whitelist(vault_root, f"{dom}/_whitelist.yaml")
                  for dom in _WHITELIST_DOMAINS}
    allowed: set[str] | None = None
    if any(whitelists.values()):
        # Prune unlisted subfolders of whitelisted domains; other 30-Resources/* stay.
        allowed = set()
        res = vault_root / _RESOURCES
        if res.is_dir():
            for child in res.iterdir():
                if child.is_dir():
                    allowed.add(f"{_RESOURCES}/{child.name}")
        for dom, wl in whitelists.items():
            if wl:
                allowed |= {f"{dom}/{name}" for name in wl["categories"]}
    return {
        "policy": PARA_POLICY,
        "folders": _folder_tree(vault_root, resources_allowed=allowed),
        "whitelists": whitelists,
        "taxonomy_source": "whitelist yaml",
    }
