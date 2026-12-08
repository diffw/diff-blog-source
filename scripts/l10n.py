#!/usr/bin/env python3
"""Offline helpers for the ko / de / fr translations of diff-blog-source.

No network access and no translation API calls. Translations are produced
outside this script (by a human or an AI agent) following
`l10n/TRANSLATION_GUIDE.md`; this script only scaffolds front matter and
checks that finished files are complete and structurally faithful.

Subcommands:
  scaffold <source.md> <lang>   Print the front matter a translation must use.
  check [paths...]              Check translation files (default: every
                                expected ko/de/fr file). Exit 1 on errors.
  status                        Show done / missing / stale counts per language.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
GLOSSARY_PATH = REPO_ROOT / "l10n" / "glossary.yaml"
KEEP_ENGLISH_PATH = REPO_ROOT / "l10n" / "keep_english.yaml"
PARTIAL_PATH = REPO_ROOT / "l10n" / "partial_translations.yaml"
SYNCIGNORE_PATH = REPO_ROOT / ".blog-syncignore"

LANGS = ("ko", "de", "fr")
# Every language-suffixed Markdown file is a translation output, never a
# Chinese source. Keep in sync with scripts/translate.py.
TRANSLATION_SUFFIXES = (".en.md",) + tuple(f".{lang}.md" for lang in LANGS)

FRONT_MATTER_RE = re.compile(rb"^---\r?\n(.*?)(?:\r?\n)---\r?\n", re.DOTALL)
DATE_LINE_RE = re.compile(r"(?m)^date:.*$")
HAN_RE = re.compile(r"[㐀-鿿豈-﫿]")
HEADING_RE = re.compile(r"^(#{1,6})\s")
IMAGE_RE = re.compile(r"!\[[^\]]*\]\(([^)\s]+)")
LINK_RE = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\s]+)")
BARE_URL_RE = re.compile(r"(?<![(<\[])https?://[^\s)>\]]+")
LIST_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)\s")
NUMBER_RE = re.compile(r"\d+")

REQUIRED_KEYS = ("title", "draft", "tags", "slug", "source_hash", "translated_from", "review_status")


@dataclass
class Report:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def is_translation(path: Path) -> bool:
    return path.name.endswith(TRANSLATION_SUFFIXES)


def split_doc(raw: bytes) -> tuple[str, dict, bytes] | None:
    m = FRONT_MATTER_RE.match(raw)
    if not m:
        return None
    fm_text = m.group(1).decode("utf-8")
    fm = yaml.safe_load(fm_text) or {}
    if not isinstance(fm, dict):
        return None
    return fm_text, fm, raw[m.end():]


def body_hash(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def load_glossary() -> dict:
    return yaml.safe_load(GLOSSARY_PATH.read_text(encoding="utf-8"))


def load_ignore() -> set[str]:
    if not SYNCIGNORE_PATH.exists():
        return set()
    names = set()
    for line in SYNCIGNORE_PATH.read_text(encoding="utf-8").splitlines():
        s = line.split("#", 1)[0].strip()
        if s:
            names.add(s)
    return names


def published_sources() -> list[Path]:
    """Chinese sources that are published (same rules as the sync)."""
    ignore = load_ignore()
    out = []
    for d in (REPO_ROOT, REPO_ROOT / "pages"):
        if not d.is_dir():
            continue
        for p in sorted(d.glob("*.md")):
            if is_translation(p) or p.name in ignore:
                continue
            parts = split_doc(p.read_bytes())
            if parts is None:
                continue
            if parts[1].get("draft") is True:
                continue
            out.append(p)
    return out


def translation_path(source: Path, lang: str) -> Path:
    return source.with_name(source.stem + f".{lang}.md")


def source_for(translation: Path) -> tuple[Path, str]:
    for lang in LANGS:
        suffix = f".{lang}.md"
        if translation.name.endswith(suffix):
            return translation.with_name(translation.name[: -len(suffix)] + ".md"), lang
    raise ValueError(f"not a ko/de/fr translation: {translation}")


def expected_slug(source: Path) -> str | None:
    if source.parent.name == "pages":
        return source.stem
    en = source.with_name(source.stem + ".en.md")
    if not en.exists():
        return None
    parts = split_doc(en.read_bytes())
    return None if parts is None else parts[1].get("slug")


def mapped_tags(source_tags: list, lang: str, glossary: dict) -> list[str]:
    out: list[str] = []
    for tag in source_tags or []:
        entry = glossary["tags"].get(str(tag))
        if entry is None:
            raise KeyError(f"tag {tag!r} missing from l10n/glossary.yaml")
        value = entry[lang]
        if value not in out:
            out.append(value)
    return out


def scaffold(source: Path, lang: str) -> str:
    glossary = load_glossary()
    fm_text, fm, body = split_doc(source.read_bytes())
    lines = ['title: "__TRANSLATE_TITLE__"']
    date_line = DATE_LINE_RE.search(fm_text)
    if date_line:
        lines.append(date_line.group(0))
    lines.append("draft: false")
    tags = mapped_tags(fm.get("tags") or [], lang, glossary)
    if tags:
        lines.append("tags:")
        lines.extend(f"  - {yaml.safe_dump(t, allow_unicode=True).strip().removesuffix('...').strip()}" for t in tags)
    else:
        lines.append("tags: []")
    for key in ("eyebrow", "summary"):
        if key in fm:
            lines.append(f'{key}: "__TRANSLATE_{key.upper()}__"')
    lines.append(f"slug: {json.dumps(str(expected_slug(source)), ensure_ascii=False)}")
    lines.append(f"source_hash: {body_hash(body)}")
    lines.append("translated_from: zh-cn")
    lines.append("review_status: needs-human-review")
    return "---\n" + "\n".join(lines) + "\n---\n"


# --------------------------------------------------------------------------- #
# Structural comparison
# --------------------------------------------------------------------------- #

def code_parts(text: str) -> tuple[list, str]:
    """Separate fenced code (including info strings) from translatable prose."""
    fenced, prose, content = [], [], []
    opening = marker = None
    for line in text.splitlines(keepends=True):
        clean = line.rstrip("\r\n")
        if opening is None:
            match = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", clean)
            if match:
                opening, marker, content = clean, match.group(1), []
            else:
                prose.append(line)
        elif re.fullmatch(r" {0,3}" + re.escape(marker[0]) + "{" + str(len(marker)) + r",}[ \t]*", clean):
            fenced.append((opening, "".join(content), clean))
            prose.append("\n")
            opening = marker = None
        else:
            content.append(line)
    if opening is not None:
        fenced.append((opening, "".join(content), None))
    return fenced, "".join(prose)


def strip_code(text: str) -> str:
    return code_parts(text)[1]


def blocks(text: str) -> list[str]:
    return [b for b in re.split(r"\n\s*\n", text.strip()) if b.strip()]


def structure(text: str) -> dict:
    lines = text.splitlines()
    fenced, prose = code_parts(text)
    return {
        "headings": [len(m.group(1)) for line in lines if (m := HEADING_RE.match(line))],
        "images": sorted(IMAGE_RE.findall(text)),
        "links": sorted(LINK_RE.findall(text)),
        "bare_urls": sorted(BARE_URL_RE.findall(text)),
        "list_items": sum(1 for line in lines if LIST_RE.match(line)),
        "code_fences": text.count("```"),
        "fenced_code": fenced,
        "inline_code": re.findall(r"(?<![\\`])(`+)(?!`)(.+?)(?<!`)\1(?!`)", prose, flags=re.DOTALL),
        "blockquote_lines": sum(1 for line in lines if line.lstrip().startswith(">")),
        "hr": sum(1 for line in lines if line.strip() in ("---", "***", "___")),
        "footnotes": sorted(re.findall(r"\[\^([^\]]+)\]", text)),
        "shortcodes": sorted(re.findall(r"\{\{[<%].*?[%>]\}\}", text)),
        "html_tags": sorted(re.findall(r"</?[a-zA-Z][a-zA-Z0-9]*", strip_code(text))),
        "hard_breaks": sum(1 for line in lines if line.endswith("  ") and line.strip()),
        "blocks": len(blocks(text)),
    }


EXACT_STRUCTURE_KEYS = ("headings", "images", "links", "bare_urls", "code_fences",
                        "fenced_code", "inline_code", "hr", "footnotes", "shortcodes", "html_tags",
                        "list_items", "blockquote_lines", "hard_breaks", "blocks")


LATIN_WORD_RE = re.compile(r"[A-Za-z][A-Za-z'\u2019-]*")


def _normalize_english(text: str) -> str:
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"https?://\S+|`[^`]*`", " ", text)
    text = re.sub(r"[*_>#]+|^\s*(?:[-+]|\d+\.)\s+", " ", text, flags=re.M)
    return re.sub(r"\s+", " ", text).strip()


def load_keep_english() -> dict:
    if not KEEP_ENGLISH_PATH.exists():
        return {}
    return yaml.safe_load(KEEP_ENGLISH_PATH.read_text(encoding="utf-8")) or {}


def load_partial() -> dict:
    """Sources whose body is mostly a third-party copyrighted work: ko/de/fr
    translate only the author's own words and link the original instead."""
    if not PARTIAL_PATH.exists():
        return {}
    return yaml.safe_load(PARTIAL_PATH.read_text(encoding="utf-8")) or {}


def untranslated_english(src_text: str, dst_text: str) -> list[tuple[int, str]]:
    """English lines of the source (no Han characters, >= 10 words) that
    appear verbatim in the translation. Returns (word_count, excerpt)."""
    dst_norm = _normalize_english(strip_code(dst_text))
    found = []
    for line in strip_code(src_text).splitlines():
        if HAN_RE.search(line):
            continue
        norm = _normalize_english(line)
        words = LATIN_WORD_RE.findall(norm)
        if len(words) >= 10 and norm and norm in dst_norm:
            found.append((len(words), norm[:80]))
    return found


def check_file(path: Path, glossary: dict, *, raw: bytes | None = None,
               repo_root: Path | None = None) -> Report:
    rep = Report()
    source, lang = source_for(path)
    if not source.exists():
        rep.errors.append("Chinese source missing (orphan translation)")
        return rep
    src_parts = split_doc(source.read_bytes())
    parts = split_doc(path.read_bytes() if raw is None else raw)
    if parts is None or src_parts is None:
        rep.errors.append("front matter missing or invalid")
        return rep
    fm_text, fm, body = parts
    src_fm_text, src_fm, src_body = src_parts

    for key in REQUIRED_KEYS:
        if key not in fm:
            rep.errors.append(f"front matter key missing: {key}")
    title = str(fm.get("title") or "")
    if not title or "__TRANSLATE" in title:
        rep.errors.append("title not translated")
    for key in ("eyebrow", "summary"):
        if key in src_fm and (key not in fm or "__TRANSLATE" in str(fm.get(key))):
            rep.errors.append(f"{key} not translated")
    for key in ("aliases", "url"):
        if key in fm:
            rep.errors.append(f"{key} must not be set on translations (would claim another URL)")
    if fm.get("translationKey") != src_fm.get("translationKey"):
        rep.errors.append("translationKey must match the Chinese source (absent when the source has none)")
    if fm.get("draft") is not False:
        rep.errors.append("draft must be false")
    src_date = DATE_LINE_RE.search(src_fm_text)
    dst_date = DATE_LINE_RE.search(fm_text)
    if (src_date.group(0) if src_date else None) != (dst_date.group(0) if dst_date else None):
        rep.errors.append(
            f"date line differs from source: {dst_date.group(0) if dst_date else None!r}"
            f" != {src_date.group(0) if src_date else None!r}")
    want_slug = expected_slug(source)
    if want_slug and fm.get("slug") != want_slug:
        rep.errors.append(f"slug {fm.get('slug')!r} != expected {want_slug!r}")
    if fm.get("source_hash") != body_hash(src_body):
        rep.errors.append("source_hash does not match the Chinese body (stale or wrong)")
    if fm.get("translated_from") != "zh-cn":
        rep.errors.append("translated_from must be zh-cn")
    try:
        want_tags = mapped_tags(src_fm.get("tags") or [], lang, glossary)
        if (fm.get("tags") or []) != want_tags:
            rep.errors.append(f"tags {fm.get('tags')!r} != glossary mapping {want_tags!r}")
    except KeyError as exc:
        rep.errors.append(str(exc))

    text = body.decode("utf-8")
    src_text = src_body.decode("utf-8")
    if not text.strip():
        if src_text.strip():
            rep.errors.append("empty body")
        return rep
    if "__TRANSLATE" in text:
        rep.errors.append("placeholder left in body")

    partial = load_partial().get(str(source.relative_to(repo_root or REPO_ROOT)))
    if partial is not None:
        # Third-party body deliberately not translated (l10n/partial_translations.yaml):
        # skip the 1:1 structure comparison, but require the original links and
        # never allow the source's English prose to be copied in.
        links = partial.get("links") if isinstance(partial, dict) else None
        if not links:
            rep.errors.append("partial_translations.yaml entry needs a reason and at least one original link")
            links = []
        for url in links:
            if f"]({url})" not in text:
                rep.errors.append(f"partial translation must link the original: {url}")
        for n_words, excerpt in untranslated_english(src_text, text):
            rep.errors.append(f"partial translation copies source text ({n_words} words): {excerpt!r}")
        scrub = re.sub(r"\]\([^)]*\)", "]()", strip_code(text))
        han = HAN_RE.findall(re.sub(r"https?://\S+", "", scrub))
        if han:
            rep.errors.append(f"partial translation contains {len(han)} Chinese character(s), e.g. "
                              f"{''.join(han[:12])!r} (third-party text must not be copied)")
        partial = partial if isinstance(partial, dict) else {}
        rep.warnings.append(f"partial translation (third-party text not translated): {partial.get('reason')}")
        return rep

    a, b = structure(src_text), structure(text)
    for key in EXACT_STRUCTURE_KEYS:
        if a[key] != b[key]:
            rep.errors.append(f"{key} differ: source={a[key]!r} translation={b[key]!r}")
    # English prose copied verbatim instead of translated (TRANSLATION_GUIDE §2).
    keep = load_keep_english()
    src_rel = str(source.relative_to(repo_root or REPO_ROOT))
    for n_words, excerpt in untranslated_english(src_text, text):
        msg = f"English block kept verbatim ({n_words} words): {excerpt!r}"
        if n_words >= 25 and src_rel not in keep:
            rep.errors.append(msg + " — translate it, or list the source in l10n/keep_english.yaml with a reason")
        elif n_words < 25:
            rep.warnings.append(msg)
    src_title = str(src_fm.get("title") or "")
    if (not HAN_RE.search(src_title) and len(LATIN_WORD_RE.findall(src_title)) >= 3
            and title.strip() == src_title.strip()):
        rep.warnings.append(f"English title kept verbatim: {title!r} (translate unless it is an official name or deliberate tagline)")

    # Leftover Chinese characters outside URLs / code (warn; some are legit,
    # e.g. a Chinese book title kept in parentheses).
    scrub = strip_code(text)
    scrub = re.sub(r"\]\([^)]*\)", "]()", scrub)
    scrub = re.sub(r"https?://\S+", "", scrub)
    han = HAN_RE.findall(scrub + title)
    if han:
        rep.warnings.append(f"{len(han)} Han character(s) left, e.g. {''.join(han[:12])!r}")

    # Numbers that appear in the source but nowhere in the translation.
    dst_numbers = set(NUMBER_RE.findall(re.sub(r"(?<=\d)[.,   ](?=\d{3}\b)", "", text)))
    missing = sorted(set(NUMBER_RE.findall(src_text)) - dst_numbers, key=lambda s: (len(s), s))
    if missing:
        rep.warnings.append(f"numbers not found in translation: {missing[:20]}")

    ratio = len(text) / max(1, len(src_text))
    low, high = {"ko": (0.6, 2.2), "de": (1.2, 5.0), "fr": (1.2, 5.0)}[lang]
    if not low <= ratio <= high:
        rep.warnings.append(f"length ratio {ratio:.2f} outside {low}-{high}")
    return rep


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def cmd_check(paths: list[str], as_json: bool, strict: bool) -> int:
    glossary = load_glossary()
    if paths:
        targets = [Path(p).resolve() for p in paths]
        missing = []
    else:
        targets, missing = [], []
        for src in published_sources():
            for lang in LANGS:
                t = translation_path(src, lang)
                (targets if t.exists() else missing).append(t)
    results = {}
    n_err = 0
    for t in targets:
        if not t.name.endswith(tuple(f".{lang}.md" for lang in LANGS)):
            print(f"skip (not a ko/de/fr translation): {t.name}")
            continue
        rep = check_file(t, glossary)
        n_err += bool(rep.errors)
        results[str(t.relative_to(REPO_ROOT))] = {"errors": rep.errors, "warnings": rep.warnings}
    if as_json:
        print(json.dumps({"results": results, "missing": [str(m.relative_to(REPO_ROOT)) for m in missing]},
                         ensure_ascii=False, indent=1))
    else:
        for name, r in results.items():
            if r["errors"] or r["warnings"]:
                print(f"== {name}")
                for e in r["errors"]:
                    print(f"  ERROR {e}")
                for w in r["warnings"]:
                    print(f"  warn  {w}")
        print(f"checked={len(targets)} with_errors={n_err} missing={len(missing)}")
    if n_err or (strict and missing):
        return 1
    return 0


def cmd_status() -> int:
    counts = {lang: Counter() for lang in LANGS}
    for src in published_sources():
        src_hash = body_hash(split_doc(src.read_bytes())[2])
        for lang in LANGS:
            t = translation_path(src, lang)
            if not t.exists():
                counts[lang]["missing"] += 1
                continue
            parts = split_doc(t.read_bytes())
            ok = parts is not None and parts[1].get("source_hash") == src_hash
            counts[lang]["done" if ok else "stale"] += 1
    for lang in LANGS:
        print(lang, dict(counts[lang]))
    return 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("scaffold")
    sp.add_argument("source")
    sp.add_argument("lang", choices=LANGS)
    cp = sub.add_parser("check")
    cp.add_argument("paths", nargs="*")
    cp.add_argument("--json", action="store_true")
    cp.add_argument("--strict", action="store_true", help="also fail when expected translations are missing")
    sub.add_parser("status")
    args = ap.parse_args(argv)
    if args.cmd == "scaffold":
        sys.stdout.write(scaffold(Path(args.source).resolve(), args.lang))
        return 0
    if args.cmd == "check":
        return cmd_check(args.paths, args.json, args.strict)
    return cmd_status()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
