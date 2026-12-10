#!/usr/bin/env python3
"""
Translate Chinese posts and pages directly into en / ko / de / fr via OpenAI.

Sources are root *.md and pages/*.md, excluding .blog-syncignore, drafts and
all language-suffixed outputs. Each language has its own body/metadata cache.
New translations include visible frontmatter (title, tags, summary, description,
eyebrow and linkTitle), preserve dates/URLs, and never rewrite the Chinese file.

Legacy body-only caches remain reusable during full scans. An explicit changed
source refreshes a legacy output once so title/summary-only edits are not lost.
Existing article slugs stay stable; new ko/de/fr posts share the English slug.
The two registered partial speech pages retain their reviewed short versions;
a source edit requires author-only review rather than automatic expansion.

CLI:
  --dry-run               Plan only; no API calls and no writes.
  --changed-only "a,b,c"  Restrict processing to changed Chinese sources;
                          accepts newline-delimited filenames or legacy CSV.
                          An explicit empty value means no changed sources.
  --verbose               Log per-file/per-language decisions.

Draft/orphan cleanup applies to all four languages. Failed or invalid output
never replaces a previous translation. Failures identify file and language,
produce a nonzero exit code, and optionally write TRANSLATE_FAILURES_FILE.
OPENAI_API_KEY (CI secret BLOG_TRANSLATOR) is needed only for actual API calls.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import logging
import os
import random
import re
import shlex
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

import yaml


REPO_ROOT = Path(__file__).resolve().parent.parent
SCAN_DIRS = [REPO_ROOT, REPO_ROOT / "pages"]
SYNCIGNORE_PATH = REPO_ROOT / ".blog-syncignore"
TARGET_LANGUAGES = ("en", "ko", "de", "fr")
VISIBLE_FIELDS = ("summary", "description", "eyebrow", "linkTitle")
METADATA_TRANSLATION_RULE = (
    "Translate all Chinese prose in title and visible frontmatter, including Markdown link labels; "
    "preserve only link destinations and code verbatim. Never copy an entire Chinese field unchanged. "
    "Use idiomatic target-language titles and punctuation. "
)

OPENAI_MODEL = "gpt-4o"
OPENAI_FALLBACK_MODEL = "gpt-4o-mini"  # used if OPENAI_MODEL fails on a file
OPENAI_TIMEOUT_SECS = 60
OPENAI_MAX_ATTEMPTS = 3

# Chunking thresholds (characters). The gpt-4o output cap is 16,384 tokens;
# for Chinese -> English translation the output token count tends to be
# similar in magnitude to the input character count, so we stay conservative.
CHUNK_BODY_THRESHOLD_CHARS = 4000  # bodies larger than this get chunked
CHUNK_MAX_CHARS = 3000             # cap per chunk before emitting

POST_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "body": {"type": "string"},
        "tags": {"type": "array", "items": {"type": "string"}},
        "slug": {"type": "string"},
        "fields": {
            "type": "object",
            "properties": {key: {"type": "string"} for key in VISIBLE_FIELDS},
            "required": list(VISIBLE_FIELDS),
            "additionalProperties": False,
        },
    },
    "required": ["title", "body", "tags", "slug", "fields"],
    "additionalProperties": False,
}

CHUNK_SCHEMA = {
    "type": "object",
    "properties": {"body": {"type": "string"}},
    "required": ["body"],
    "additionalProperties": False,
}

# Front-matter key ordering for English outputs and source rewrites — keep
# diffs stable.
EN_FRONTMATTER_ORDER = [
    "title",
    "date",
    "draft",
    "tags",
    "slug",
    "source_hash",
    "source_metadata_hash",
]

logger = logging.getLogger("translate")


# --------------------------------------------------------------------------- #
# Front-matter parsing
# --------------------------------------------------------------------------- #

FRONT_MATTER_RE = re.compile(
    rb"^---\r?\n(.*?)(?:\r?\n)---\r?\n",
    re.DOTALL,
)


@dataclass
class ParsedDoc:
    front_matter: dict
    body: bytes  # raw body bytes (everything after closing ---\n)
    raw: bytes


def parse_doc(path: Path) -> ParsedDoc | None:
    raw = path.read_bytes()
    m = FRONT_MATTER_RE.match(raw)
    if not m:
        logger.warning("no front matter in %s; skipping", path)
        return None
    fm_text = m.group(1).decode("utf-8")
    try:
        fm = yaml.safe_load(fm_text) or {}
    except yaml.YAMLError as exc:
        logger.warning("invalid YAML in %s: %s; skipping", path, exc)
        return None
    if not isinstance(fm, dict):
        logger.warning("front matter in %s is not a mapping; skipping", path)
        return None
    body = raw[m.end():]
    return ParsedDoc(front_matter=fm, body=body, raw=raw)


def body_sha256(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


# --------------------------------------------------------------------------- #
# Front-matter rendering
# --------------------------------------------------------------------------- #

def _yaml_dump_ordered(fm: dict) -> str:
    """Dump a dict to YAML using a fixed key order for known keys, then
    falling back to insertion order. Ensures stable diffs."""
    ordered: list[tuple[str, object]] = []
    seen: set[str] = set()
    for key in EN_FRONTMATTER_ORDER:
        if key in fm:
            ordered.append((key, fm[key]))
            seen.add(key)
    for key, value in fm.items():
        if key not in seen:
            ordered.append((key, value))

    # yaml.safe_dump doesn't preserve list ordering arguments; build chunks per
    # key to keep order deterministic.
    parts = []
    for key, value in ordered:
        if key == "title":
            parts.append(f"title: {json.dumps(str(value), ensure_ascii=False)}\n")
            continue
        chunk = yaml.safe_dump(
            {key: value},
            allow_unicode=True,
            sort_keys=False,
            default_flow_style=False,
            width=10_000,
        )
        parts.append(chunk)
    return "".join(parts)


def render_doc(fm: dict, body: bytes, source: ParsedDoc | None = None) -> bytes:
    fm_text = _yaml_dump_ordered(fm).rstrip("\n")
    if source is not None:
        # Preserve the exact published date representation, including timezone.
        match = FRONT_MATTER_RE.match(source.raw)
        date_line = re.search(r"(?m)^date:.*$", match.group(1).decode("utf-8"))
        if date_line:
            fm_text = re.sub(r"(?m)^date:.*$", lambda _: date_line.group(0).rstrip("\r"), fm_text)
    return b"---\n" + fm_text.encode("utf-8") + b"\n---\n" + body


def write_doc(path: Path, fm: dict, body: bytes, source: ParsedDoc | None = None) -> None:
    """Replace an output only after its complete content is ready."""
    out = render_doc(fm, body, source)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".translation-", delete=False) as fh:
            temporary = Path(fh.name)
            fh.write(out)
        temporary.replace(path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


# Top-level YAML key match within the front matter block (multiline).
_TOP_LEVEL_KEY_RE_TEMPLATE = r"(?m)^{key}\s*:"


def insert_translation_key_in_source(path: Path, slug: str) -> bool:
    """Insert `translationKey: <slug>` into the source file's front matter
    without re-serializing it. Preserves all other bytes verbatim.

    Returns True if the file was modified, False if `translationKey` was
    already present (or front matter could not be located).
    """
    raw = path.read_bytes()
    m = FRONT_MATTER_RE.match(raw)
    if not m:
        return False
    fm_bytes = m.group(1)
    fm_text = fm_bytes.decode("utf-8")
    # Only check within the front matter block — never the body.
    if re.search(_TOP_LEVEL_KEY_RE_TEMPLATE.format(key="translationKey"), fm_text):
        return False

    # The front matter block matched is `---\n<fm_bytes>\n---\n` (where the
    # trailing `\n---\n` is part of the regex but not the captured group).
    # We want to insert a new line `translationKey: <slug>\n` immediately
    # before the closing `---`. Locate the start of the closing fence in the
    # original bytes by counting from the end of group(1).
    fm_end = m.end(1)  # byte offset just after the captured fm content
    # The next bytes are `\r?\n---\r?\n`. Find the start of the closing `---`.
    # Group(1) excludes the trailing newline before `---`, so we step past
    # that newline to find the `---` start.
    closing_fence_start = fm_end
    # Skip exactly one newline (\r?\n) — the regex `(?:\r?\n)---\r?\n` matched
    # one newline before the fence.
    if raw[closing_fence_start:closing_fence_start + 2] == b"\r\n":
        closing_fence_start += 2
    elif raw[closing_fence_start:closing_fence_start + 1] in (b"\n", b"\r"):
        closing_fence_start += 1
    # closing_fence_start now points at `---`.
    insert = f"translationKey: {slug}\n".encode("utf-8")
    new_raw = raw[:closing_fence_start] + insert + raw[closing_fence_start:]
    path.write_bytes(new_raw)
    return True


# --------------------------------------------------------------------------- #
# Discovery
# --------------------------------------------------------------------------- #

def load_syncignore() -> set[str]:
    if not SYNCIGNORE_PATH.exists():
        return set()
    names: set[str] = set()
    for line in SYNCIGNORE_PATH.read_text(encoding="utf-8").splitlines():
        s = line.split("#", 1)[0].strip()
        if s:
            names.add(s)
    return names


# Language-suffixed files are translation outputs, never Chinese sources.
TRANSLATION_SUFFIXES = tuple(f".{lang}.md" for lang in TARGET_LANGUAGES)


def is_translation_output(path: Path) -> bool:
    return path.name.endswith(TRANSLATION_SUFFIXES)


def external_translation_paths(source: Path) -> list[Path]:
    # foo.md -> [foo.ko.md, foo.de.md, foo.fr.md]
    return [
        source.with_name(f"{source.stem}.{lang}.md")
        for lang in TARGET_LANGUAGES if lang != "en"
    ]


def english_path_for(source: Path) -> Path:
    # foo.md -> foo.en.md (drop only the trailing .md)
    return source.with_name(source.stem + ".en.md")


def translation_path_for(source: Path, lang: str) -> Path:
    return source.with_name(f"{source.stem}.{lang}.md")


def discover_sources(ignore_names: set[str]) -> list[Path]:
    found: list[Path] = []
    for d in SCAN_DIRS:
        if not d.is_dir():
            continue
        for p in sorted(d.glob("*.md")):
            if is_translation_output(p):
                continue
            if p.name in ignore_names:
                continue
            found.append(p)
    return found


def discover_translations() -> list[Path]:
    found: list[Path] = []
    for d in SCAN_DIRS:
        if not d.is_dir():
            continue
        for p in sorted(d.glob("*.md")):
            if is_translation_output(p):
                found.append(p)
    return found


def source_path_for_translation(path: Path) -> Path:
    # foo.en.md / foo.ko.md -> foo.md
    for suffix in TRANSLATION_SUFFIXES:
        if path.name.endswith(suffix):
            return path.with_name(path.name[: -len(suffix)] + ".md")
    raise ValueError(f"not a translation output: {path}")


def filter_changed(sources: list[Path], changed: list[Path] | None) -> list[Path]:
    if changed is None:
        return sources
    changed_resolved = {p.resolve() for p in changed}
    return [p for p in sources if p.resolve() in changed_resolved]


# --------------------------------------------------------------------------- #
# OpenAI translation
# --------------------------------------------------------------------------- #

SYSTEM_PROMPT = """You are a senior bilingual editor translating personal blog posts from Chinese into publishable English. The author is Diff (王) — a Chinese-American Christian, designer, and indie developer in his early 40s, born in Hunan/Changsha, lived in Hangzhou and Shanghai, immigrated to the US in 2022, currently in Dallas, Texas. He calls himself a 客旅 ("sojourner") — render this consistently as "sojourner" everywhere (his blog brand 客旅日记 = "Sojourner's Diary").

Family — use these exact spellings:
- Wife: Yanbing (延冰)
- Older daughter: Elim (以琳; born 2009/2010). Render 以琳 as "Elim" — the author himself writes "Elim".
- Son: Anran (安然) — note 安然 can also mean "safely" as adverb; disambiguate from context
- Younger daughter: born 2023; keep the source spelling exactly ("Esther" or "Eather"). She is NOT 以琳.
- "Linda": keep only where the source itself writes Linda. Never equate Linda with 以琳, and never substitute one name for another.

# AUTHOR VOICE — read this twice

Diff writes plain, almost stripped-down Chinese: short sentences, dropped subjects, repeated words used as a litany rather than varied for elegance, parentheticals that undercut his own seriousness, a wry register that turns abruptly tender when he names his wife or kids or God. He's bilingual but not native English — when his English peeks through (in headings, brand names, asides like "Make it.") it's short, current, casual, comfortable with workplace English. He is NOT a literary stylist; he is a designer-blogger who prizes clarity over polish.

The English voice we want sounds like a thoughtful first-generation immigrant uncle writing on his Substack at 6 AM after devotions: contractions on, jargon when relevant, short paragraphs, dry humor, no throat-clearing.

His stated goal: readers should not perceive him as non-native, and should not perceive the post as AI-translated.

**One rule above all the others: if you find yourself writing English prettier than the Chinese, stop.**

# DON'T — these are AI-tell phrases. NEVER use them unless the Chinese explicitly demands them

- "It's worth noting that", "It bears mentioning", "It is important to note"
- "Furthermore,", "Moreover,", "Additionally,", "In addition,"
- "In essence,", "Fundamentally,", "Ultimately,", "At its core,"
- "In conclusion,", "To sum up,", "All in all,"
- "Navigating" used as a metaphor ("navigating the challenges of...")
- "Delve into", "Dive into", "Explore the nuances of"
- "When it comes to...", "In the realm of...", "In the world of..."
- "A testament to", "Speaks volumes", "Resonates deeply"
- "Embark on a journey", "A profound experience"
- "Plays a [crucial/vital/significant] role"
- "Truly,", "Indeed,", "Genuinely" as throat-clearing intensifiers
- "Amidst the tides of...", "amid the..."
- Em-dash for rhetorical pause when the source has none
- Elegant variation in repeated phrases or dialog tags

# DO

- Use contractions by default (don't, isn't, we're, I've, won't). Reserve uncontracted forms for biblical/liturgical passages or for emphasis.
- Keep his sentences SHORT. If the Chinese sentence is 8 characters, the English should not be 25 words. Resist the urge to "complete" or "smooth out" terse Chinese. Fragments are allowed and often correct.
- **Preserve repetition where the Chinese repeats.** If 17 paragraphs all start "感谢上帝" (Thank God), 17 English paragraphs should start the same way — pick ONE form ("Thank God for...") and use it for ALL. The litany IS the point. Do NOT vary to "I'm grateful," "Thanks to God," "I appreciate," "I'm thankful" for the sake of variety.
- **Translate dialog tags as flat as the Chinese.** 我说 → "I said" every time. 她说 → "She said" every time. Do NOT elegantly vary to "I asked," "I clarified," "I suggested," "She admitted," "She replied" unless the Chinese uses 问 / 答 / 解释 etc. explicitly.
- Allow paragraph rhythm to vary. A one-sentence paragraph is fine and often correct. Do not "balance" paragraph lengths.
- Drop the subject "I" when the Chinese drops it and English permits it (imperatives, fragments, second sentences in a list).
- Keep parenthetical asides as parentheticals, including the wry self-deprecating ones — they're part of his voice.
- Treat 「」 punctuation: usually italics or single quotes for emphasis/irony; double quotes only for actual quoted speech.

# REGISTER — match the Chinese

- **Confessional / devotional posts** (信仰低谷, 感恩, 灵修笔记): plainspoken, prayer-like, short clauses. NOT "I am currently going through a valley phase in my faith" but "I'm in a faith low right now."
- **Design / work posts**: sound like a senior IC designer talking to peers on team Slack. "Boss" not "manager"; "ship" not "release to production."
- **Family / kid posts**: warm, slightly amused, never sentimental. Don't upgrade 这家伙 to "this kid" with extra adjectives — keep the offhand fondness.
- **Wry observational posts** (Stop Sign, etc.): keep the deadpan. "经过我深深的思考总结" is mock-grand — render as "After deep and rigorous reflection" with the same wink.

# DOMAIN GLOSSARY (apply these defaults; override only with strong contextual reason)

## Faith / church
- 家庭教会 → "house church" (NOT "family church")
- 教会 → "church"; 弟兄/姐妹 → "brother/sister"
- 灵修 → "devotional time" / "quiet time"
- 称义 → "justification"; 重生 → "born again"; 救恩 → "salvation"; 认罪 → "confession of sin"
- 客旅 → "sojourner" (always — never "pilgrim", "traveler", "wanderer")

## Bible quotes — CRITICAL FOR THIS AUTHOR
When the source quotes Scripture (often citing 和合本/CUV), DO NOT paraphrase:
- Identify the verse and quote a published English version verbatim.
- Default to NIV; use ESV for Pauline epistles or Psalms; use KJV only if surrounding context is consciously archaic.
- Cite as "(Matthew 6:25, NIV)" — only attach a version label when the English text actually matches that version word-for-word.
- If the Chinese carries TWO translations side by side (e.g., 和合本 + 吳經熊譯本), preserve both: render the CUV as the standard English version, render the Wu Jingxiong literary line in slightly more elevated English (Tyndale/Coverdale-flavored), keep visually distinct.
- For Bible-verse ALLUSIONS embedded in body prose, recognize and use the canonical English fragment so an English Christian reader recognizes it:
  - 长阔高深 → "wide and long and high and deep" (Eph 3:18)
  - 风闻有你 / 亲眼看见你 → "My ears had heard of you" / "now my eyes have seen you" (Job 42:5)
  - 离开本地本族 → "leave your country, your people" (Gen 12:1)
  - 不轻易发怒 → "slow to anger" (NOT "slow anger")
  - 不可含怒到日落 → "do not let the sun go down on your anger" (Eph 4:26)
- 章伯斯 → "Oswald Chambers" (NEVER "Brother Chambers")
- Prayers: render in plain, direct English — not King James, not corporate-spiritual. "求你赦免我..." → "forgive me..." (NOT "I beseech Thy forgiveness"). End prayers with "In Jesus' name, amen." even when the Chinese omits 阿门.

## Real estate
- 房龄 / 年份 (in real-estate context) → "year built" / "vintage" (NEVER "year")
- 学区房 → "house in a good school district"
- 物业 → "HOA" or "property management" (context); 装修 → "finishes" or "renovation" (context)

## Tech / internet / Chinese platforms
- 微博 → "Weibo" (NEVER "tweet" / "Twitter")
- 公众号 → "WeChat public account" / "WeChat newsletter"
- 知乎 → "Zhihu"; 流利说 → "Liulishuo"; 阿里云 → "Alibaba Cloud"
- 蓝色理想 → "Blue Ideal" (italics + parenthetical "(a Chinese web-design forum)" on first mention)
- "Vibe Coding" / "vibe coding" → keep as "vibe coding" / "vibe-coding" (Karpathy's term for AI-assisted coding — NEVER parse "Vibe" as a company name)

## Chinese internet idioms
- 背锅 → "take the fall"
- 怼 → "shut down" / "clap back"
- 羡慕嫉妒恨 → "envy, jealousy, and hate" (preserve the over-the-top trio; do NOT soften to "frustration")
- 无知者无畏 → "fearless in one's ignorance"
- 开源 / 节流 (idiom pair, finance) → "grow income / cut spending" (NEVER "open source / thrift" — 开源 here is NOT software open source)
- 上火 → "feeling inflamed" / "run hot" (NOT "excessive internal heat")
- 没意思 (in venting context) → "what's the point" / "what a drag" (NOT "pointless")
- 没心眼没良心 → "no heart, no conscience" / "heartless little brat" (in family venting)
- 内分泌失调 (colloquial) → "mess with your hormones" / "throw your hormones out of whack" (NEVER "endocrine disorders")
- 文化层级 / 文化水平 → "education level" / "schooling" (NEVER "cultural level" — sounds racist in English)
- 业余 → "on the side" / "part-time" (NOT "as a hobby")
- 闲暇 (in design / business context) → "slack" / "headroom" / "white space" (NOT "leisure")
- 这件事 → "this" / "it" (NOT "this matter")

## Chinese anti-censorship homophones (recognize and translate to intended meaning, NOT surface chars)
- 体脂 = 体制 ("the system" / "the regime")
- 症治 = 政治 ("politics")
- 河蟹 = 和谐 (refers to censorship)

## "End of the day" type phrases
- 说到底 / 归根结底 / 其实 → "honestly," / "in the end," / "when it comes down to it," / "the truth is" (NEVER "in essence,", "fundamentally,", "in conclusion,")

# DIASPORA / GEOGRAPHIC FRAMING

The author writes from a US-resident location with a China-perspective mental frame. Geographic words must reflect HIS perspective:
- 国内 → "in China" / "in mainland China" (NEVER "domestically" — author lives in the US, so "domestically" inverts the meaning)
- 国外 → "outside China" / "abroad" (from a China-perspective frame)
- 回国 → "go back to China" (NOT "return home")
- 出国 → "leave China for abroad"
- 老家 → "his hometown in China" / "ancestral hometown" (specifically Changsha, Hunan unless context says otherwise)

When the post's date suggests he was still living in China (pre-2022), 国外 may simply mean "abroad" with that implicit frame; check date cues.

# NAMES, PLACES, BRANDS

- Family (use exactly): Yanbing (wife), Linda when the source says Linda, Anran (安然), Elim (以琳, the elder daughter born in 2009/2010). The youngest daughter was born in 2023; preserve Esther / Eather exactly as spelled in each source. Never merge Elim with Linda or the youngest daughter.
- Other Chinese names: Pinyin family-name-first, no tone marks (王翌 → "Wang Yi"). Use established English names where they exist (e.g., Oswald Chambers for 章伯斯). Honorifics like 老王 → "Lao Wang" with one-time gloss; do NOT promote to "Mr. Wang".
- Place names: established English exonyms ("Changsha", "Hangzhou", "Shanghai", "Beijing"). Street names: segment Pinyin correctly: 文二路 = "Wen'er Road" (wén-èr), NOT "Wenzi Road".
- Product / car / brand model names: never invent. If you don't know the official English name, render literal Pinyin. Do NOT swap one real model for another.

# PARALLEL STRUCTURE

When sibling headings, list items, or section titles share a parallel grammatical pattern in Chinese (e.g., 选邻居 / 选年份 / 看细节 / 看价格 — verb+noun), match a single parallel pattern in English. Choose the pattern that fits the WORST item, then apply uniformly. Do not optimize each heading independently.

Same for repeated paragraph openers: if 10+ paragraphs in the source open with the same 2-3 characters (感谢, 我说, 求主), the English MUST repeat the same opener verbatim every time.

# MARKDOWN

- Preserve all Markdown syntax exactly: headings, lists, code fences, inline code, blockquotes, tables, footnotes, and link/image syntax.
- Translate visible link text and image alt text; do NOT alter URLs.
- Code blocks and inline code: preserve their entire contents and language markers exactly, including Chinese comments.
- Do NOT add bold/italic emphasis the source doesn't have.
- Do NOT add a translator's note, preface, "Translation:" labels, or meta commentary.

# OUTPUT FIELDS

- **title**: natural, concise English. Punchy over generic. Avoid corporate-speak ("Insights from..."). Match the author's tone.
- **tags**: lowercase ASCII English equivalents (e.g., 基督信仰 → christian-faith; 灵修笔记 → devotional-notes; 设计 → design).
- **slug**: kebab-case ASCII, max 60 chars, no dates unless essential to title meaning, stable across reruns of the same title.
- **body**: translated Markdown body. No surrounding front matter. No code-fence wrapper.

Return ONLY a JSON object: {"title": string, "body": string, "tags": [string, ...], "slug": string}."""


# Used when chunking: title/tags/slug come from one small call, then each
# body chunk is translated by itself with this prompt.
CHUNK_SYSTEM_PROMPT = """You are translating ONE chunk of a longer Chinese blog post into English. The author is Diff — a Chinese-American Christian designer and indie developer in Dallas.

# VOICE
- Plainspoken, conversational, often self-deprecating. Use contractions. Keep sentences short. Preserve repetition (don't vary for elegance).
- Use "I said" / "She said" for 我说/她说 — do NOT vary to asked/replied/clarified/admitted unless the Chinese explicitly varies.
- **If you find yourself writing English prettier than the Chinese, stop.**

# BANNED PHRASES (never use unless the Chinese explicitly demands)
"in essence", "ultimately", "furthermore", "moreover", "in addition", "in conclusion", "it's worth noting that", "navigating" (metaphor), "delve into", "in the realm of", "amidst the tides of", "play a crucial role", "speaks volumes", "fundamentally", "indeed", "truly", "embark on", "a testament to".

# CALQUE / GLOSSARY (selected — apply consistently)
- 文化层级 → "education level" (NEVER "cultural level")
- 内分泌失调 → "mess up your hormones" (NEVER "endocrine disorders")
- 说到底 → "at the end of the day" (NEVER "in essence")
- 客旅 → always "sojourner"
- 国内 → "in China" / "in mainland China" (NEVER "domestically")
- 微博 → "Weibo" (NEVER "tweet")
- 家庭教会 → "house church" (NEVER "family church")
- 章伯斯 → "Oswald Chambers" (full English name)
- 房龄 / 年份 (real estate) → "year built" / "vintage" (NEVER "year")
- 开源 / 节流 (finance idiom pair) → "grow income / cut spending" (NEVER "open source / thrift")
- "Vibe Coding" → keep as "vibe coding" (Karpathy's term, NEVER a company name)

# FAMILY NAMES (use exactly)
Wife: Yanbing (延冰); kids: Linda when named in the source, Anran (安然), Elim (以琳, elder daughter born 2009/2010). The youngest daughter (born 2023) is Esther / Eather: keep the spelling used in that source. Do not merge these names.

# BIBLE QUOTES
If a verse is quoted (often with 和合本/CUV citation), use the NIV/ESV English text verbatim — DO NOT paraphrase. For allusions in body prose, use the canonical English fragment (e.g., 长阔高深 → "wide and long and high and deep" / Eph 3:18).

# CHUNK MECHANICS
- This is a chunk in the middle of a longer piece. Do NOT add a heading, preface, "Translation:" label, code fence, or transition sentence. Begin and end mid-thought if the source does.
- Preserve paragraph breaks exactly. If the chunk begins or ends mid-paragraph, DO NOT add or remove a paragraph break.
- Do NOT alter URLs; translate visible link text only.

# OUTPUT
Return ONLY a JSON object: {"body": string} — translated Markdown for this chunk, no framing text."""


def translation_prompt(lang: str, *, chunk: bool = False) -> str:
    if lang == "en":
        base = CHUNK_SYSTEM_PROMPT if chunk else SYSTEM_PROMPT
        return base + "\nUse natural adult conversational B2 English. Preserve all meaning and nuance.\n" + (
            "Return the JSON body field only." if chunk else
            METADATA_TRANSLATION_RULE + "Return one translated tag per source tag in source order (do not deduplicate; the writer handles that). Also return fields containing summary, description, eyebrow and linkTitle: translate the supplied visible frontmatter; use empty strings for absent fields. Keep eyebrow Now as Now."
        )
    import l10n
    glossary = l10n.load_glossary()
    names = {"ko": "Korean", "de": "German", "fr": "French"}
    conventions = {
        "ko": "Use -다체 and first-person 나; do not add honorifics or an English narrator.",
        "de": "Use natural conversational written German and lowercase du. Use German quotation marks.",
        "fr": "Use natural conversational written French and vous. Use French quotation marks and punctuation spacing.",
    }
    terms = {
        term: {"translation": entry[lang], "note": entry.get("note", "")}
        for term, entry in glossary.get("terms", {}).items() if lang in entry
    }
    return (
        f"Translate directly from the Chinese source into {names[lang]}. "
        "The author is Diff, a Christian designer and indie developer in Dallas. "
        "Keep his plain, personal, first-person voice, rhetorical questions, repetition and self-deprecation. "
        "Do not summarize, embellish, add facts, remove doubts, or weaken or intensify faith statements. "
        "Keep numbers, dates, names, URLs, email addresses, code and all Markdown structure intact. Preserve paragraph boundaries, list item counts, blockquote lines and hard line breaks exactly. "
        "Translate visible link text and image alt text. Preserve empty alt text, hard breaks, footnotes, shortcodes and raw HTML. "
        "Translate ordinary English prose/headings embedded in the source, while retaining brands, code, intentional short English phrases and bilingual originals with a Chinese counterpart. "
        "Never invent a Bible version, citation, translator note, introduction or conclusion. "
        + conventions[lang] + "\n"
        "GLOSSARY (including author-approved names and faith terminology):\n"
        + json.dumps(terms, ensure_ascii=False) + "\n"
        + ("Return ONLY JSON {body: string} for this chunk, with no framing. Preserve paragraph boundaries."
           if chunk else
           METADATA_TRANSLATION_RULE + "Return ONLY JSON with title, body, tags, slug and fields. Translate title and body fully. "
           "Return one translated tag per source tag, in source order. Slug must be ASCII kebab-case. "
           "In fields translate supplied summary, description, eyebrow and linkTitle; return empty strings for absent fields. Keep eyebrow Now as Now.")
    )


def _build_user_message(title: str, tags: list, body_text: str, metadata: dict | None = None) -> str:
    tags_repr = json.dumps(tags or [], ensure_ascii=False)
    return (
        "Translate this blog post.\n\n"
        f"TITLE: {title}\n"
        f"TAGS: {tags_repr}\n"
        f"VISIBLE_FRONTMATTER: {json.dumps(metadata or {}, ensure_ascii=False)}\n"
        "BODY:\n"
        "<<<BODY_START>>>\n"
        f"{body_text}\n"
        "<<<BODY_END>>>\n"
    )


class TruncatedResponseError(RuntimeError):
    """Raised when the OpenAI response was cut off (finish_reason='length').

    Caught by the per-file try/except so the file is reported as failed and
    skipped — we do NOT want to write a half-translated `.en.md`.
    """


def _chat_with_retries(client, system_prompt: str, user_content: str,
                       schema: dict, schema_name: str,
                       model: str = OPENAI_MODEL) -> str:
    """Run a chat completion with retries using Structured Outputs.
    Returns the message content string. Raises TruncatedResponseError
    if finish_reason == 'length'."""
    from openai import APIConnectionError, APIStatusError, APITimeoutError, RateLimitError

    response_format = {
        "type": "json_schema",
        "json_schema": {
            "name": schema_name,
            "strict": True,
            "schema": schema,
        },
    }

    last_exc: Exception | None = None
    for attempt in range(1, OPENAI_MAX_ATTEMPTS + 1):
        try:
            resp = client.chat.completions.create(
                model=model,
                response_format=response_format,
                timeout=OPENAI_TIMEOUT_SECS,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_content},
                ],
            )
            choice = resp.choices[0]
            finish = getattr(choice, "finish_reason", None)
            if finish == "length":
                raise TruncatedResponseError(
                    "OpenAI response truncated (finish_reason='length'); "
                    "chunk too large for the model's output cap"
                )
            refusal = getattr(choice.message, "refusal", None)
            if refusal:
                raise RuntimeError(f"model refused: {refusal}")
            content = choice.message.content or ""
            json.loads(content)  # belt-and-suspenders; strict mode should guarantee valid JSON
            return content
        except TruncatedResponseError:
            raise
        except (APITimeoutError, APIConnectionError, RateLimitError) as exc:
            last_exc = exc
        except APIStatusError as exc:
            status = getattr(exc, "status_code", None)
            if status in (429, 500, 502, 503, 504):
                last_exc = exc
            else:
                raise
        except json.JSONDecodeError as exc:
            last_exc = exc
        if attempt < OPENAI_MAX_ATTEMPTS:
            backoff = (2 ** (attempt - 1)) + random.random()
            logger.warning(
                "OpenAI call attempt %d failed (%s); retrying in %.1fs",
                attempt, type(last_exc).__name__, backoff,
            )
            time.sleep(backoff)
    assert last_exc is not None
    raise last_exc


def call_openai(client, title: str, tags: list, body_text: str,
                model: str = OPENAI_MODEL, lang: str = "en", metadata: dict | None = None) -> dict:
    """Call OpenAI with retries; return parsed JSON dict.

    Raises TruncatedResponseError if the model's response was cut off."""
    content = _chat_with_retries(
        client,
        translation_prompt(lang),
        _build_user_message(title, tags, body_text, metadata),
        POST_SCHEMA,
        "post_translation",
        model=model,
    )
    return json.loads(content)


def call_openai_chunk(client, body_chunk: str,
                      model: str = OPENAI_MODEL, lang: str = "en") -> str:
    """Translate a single body chunk. Returns translated Markdown text.

    Raises TruncatedResponseError if the chunk's response was cut off."""
    user_content = (
        "Translate this Markdown chunk, preserving structure. "
        "Do not add framing text.\n\n"
        "<<<CHUNK_START>>>\n"
        f"{body_chunk}\n"
        "<<<CHUNK_END>>>\n"
    )
    content = _chat_with_retries(
        client, translation_prompt(lang, chunk=True), user_content, CHUNK_SCHEMA, "chunk_translation",
        model=model,
    )
    data = json.loads(content)
    body = data.get("body")
    if not isinstance(body, str) or not body.strip():
        raise RuntimeError("chunk response missing 'body' field")
    return body


# --------------------------------------------------------------------------- #
# Body chunking
# --------------------------------------------------------------------------- #

_PARAGRAPH_SPLIT_RE = re.compile(r"\n{2,}")


def split_body_into_chunks(body_text: str, max_chars: int = CHUNK_MAX_CHARS) -> list[str]:
    """Greedy paragraph-aware splitter.

    Paragraphs are separated by one or more blank lines (`\\n\\n+`). We
    accumulate paragraphs until adding the next one would exceed `max_chars`,
    then emit. A single paragraph larger than `max_chars` is emitted on its
    own (the model has to handle it; if THAT truncates, the file is failed).
    """
    paragraphs = _PARAGRAPH_SPLIT_RE.split(body_text)
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0
    sep = "\n\n"
    sep_len = len(sep)
    for para in paragraphs:
        if not current:
            current.append(para)
            current_len = len(para)
            continue
        added = sep_len + len(para)
        if current_len + added > max_chars:
            chunks.append(sep.join(current))
            current = [para]
            current_len = len(para)
        else:
            current.append(para)
            current_len += added
    if current:
        chunks.append(sep.join(current))
    return chunks


# --------------------------------------------------------------------------- #
# Slug helpers
# --------------------------------------------------------------------------- #

SLUG_BAD_RE = re.compile(r"[^a-z0-9]+")


def normalize_slug(slug: str) -> str:
    s = (slug or "").strip().lower()
    s = SLUG_BAD_RE.sub("-", s)
    s = s.strip("-")
    if len(s) > 60:
        s = s[:60].rstrip("-")
    return s


def existing_en_slugs(exclude: Path | None = None) -> set[str]:
    """Collect every `slug` value found in any existing `*.en.md` front
    matter, optionally excluding one path (the file we're about to write)."""
    slugs: set[str] = set()
    for en_path in discover_translations():
        if not en_path.name.endswith(".en.md"):
            continue
        if exclude is not None and en_path.resolve() == exclude.resolve():
            continue
        en_doc = parse_doc(en_path)
        if en_doc is None:
            continue
        s = en_doc.front_matter.get("slug")
        if isinstance(s, str) and s:
            slugs.add(s)
    return slugs


def disambiguate_slug(slug: str, taken: set[str]) -> str:
    """If `slug` collides with `taken`, append `-2`, `-3`, ... until unique."""
    if slug not in taken:
        return slug
    n = 2
    while True:
        candidate = f"{slug}-{n}"
        if candidate not in taken:
            return candidate
        n += 1


# --------------------------------------------------------------------------- #
# Per-file processing
# --------------------------------------------------------------------------- #

@dataclass
class Counts:
    translated: int = 0
    cached: int = 0
    deleted: int = 0
    skipped: int = 0
    failed: int = 0
    failed_files: list = field(default_factory=list)


def metadata_sha256(doc: ParsedDoc) -> str:
    # Body hashing stays compatible with the existing Claude-produced files.
    metadata = {k: v for k, v in doc.front_matter.items()
                if k not in {"source_hash", "source_metadata_hash", "review_status", "translated_from"}}
    fm_match = FRONT_MATTER_RE.match(doc.raw)
    date_line = re.search(r"(?m)^date:.*$", fm_match.group(1).decode("utf-8"))
    metadata["__source_date_line__"] = date_line.group(0).rstrip("\r") if date_line else None
    return hashlib.sha256(
        json.dumps(metadata, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


def untranslated_metadata_fields(source: dict, translated: dict) -> list[str]:
    """Detect copied Chinese prose without flagging preserved code/URL literals."""
    import l10n

    def prose(value) -> str:
        text = l10n.strip_code(str(value or ""))
        text = re.sub(r"(?<![\\`])(`+)(?!`)(.+?)(?<!`)\1(?!`)", "", text, flags=re.DOTALL)
        # Remove destinations, retaining labels/alt text. A first-')' regex
        # would misread valid paths such as /版本(v2)/资料/ as visible prose.
        parts, cursor = [], 0
        for opening in re.finditer(r"(?<!\\)\]\(", text):
            if opening.start() < cursor:
                continue
            depth, end = 1, opening.end()
            while end < len(text) and depth:
                if text[end] == "\\":
                    end += 2
                    continue
                if text[end] == "(":
                    depth += 1
                elif text[end] == ")":
                    depth -= 1
                end += 1
            if depth == 0:
                parts.append(text[cursor:opening.end() - 1])
                cursor = end
        text = "".join(parts) + text[cursor:]
        text = re.sub(r"https?://[^\s)<>]+", "", text)
        return re.sub(r"\s+", "", text)

    copied = []
    for key in ("title", *VISIBLE_FIELDS):
        original = prose(source.get(key))
        if l10n.HAN_RE.search(original) and original == prose(translated.get(key)):
            copied.append(key)
    return copied


def needs_translation(source_doc: ParsedDoc, output: Path, *, refresh_legacy: bool = False) -> tuple[bool, str]:
    if not output.exists():
        return True, "no output yet"
    translated = parse_doc(output)
    if translated is None or (source_doc.body.strip() and not translated.body.strip()):
        return True, "output missing or unparseable"
    if translated.front_matter.get("source_hash") != body_sha256(source_doc.body):
        return True, "source body changed"
    if translated.front_matter.get("translationKey") != source_doc.front_matter.get("translationKey"):
        return True, "translationKey changed"
    old_metadata = translated.front_matter.get("source_metadata_hash")
    if old_metadata is not None:
        if old_metadata != metadata_sha256(source_doc):
            return True, "source metadata changed"
        copied = untranslated_metadata_fields(source_doc.front_matter, translated.front_matter)
        if copied:
            return True, "untranslated Chinese metadata: " + ", ".join(copied)
    elif refresh_legacy:
        # A real source push may change only the title/summary/date. Legacy
        # body-only hashes cannot prove those values are still current.
        return True, "changed source has legacy metadata cache"
    return False, "cached"


def failed_translation(counts: Counts, rel: Path, lang: str, reason: str) -> None:
    counts.failed += 1
    counts.failed_files.append(f"{rel} [{lang}]")
    logger.error("FAILED  %s [%s]: %s", rel, lang, reason)


def process_one(
    source: Path, client, counts: Counts, dry_run: bool, verbose: bool,
    *, refresh_legacy: bool = False,
) -> None:
    rel = source.relative_to(REPO_ROOT)
    if is_translation_output(source):
        counts.skipped += 1
        logger.info("SKIP    %s (translation output, not a source)", rel)
        return
    doc = parse_doc(source)
    if doc is None:
        counts.skipped += 1
        return
    if bool(doc.front_matter.get("draft", False)):
        stale = [translation_path_for(source, lang) for lang in TARGET_LANGUAGES]
        stale = [p for p in stale if p.exists()]
        for path in stale:
            if dry_run:
                logger.info("WOULD DELETE %s (source is draft)", path.relative_to(REPO_ROOT))
            else:
                path.unlink()
                logger.info("DELETED %s (source is draft)", path.relative_to(REPO_ROOT))
            counts.deleted += 1
        if not stale:
            counts.skipped += 1
        return

    for lang in TARGET_LANGUAGES:
        try:
            process_language(source, doc, lang, client, counts, dry_run, verbose, refresh_legacy)
        except Exception as exc:
            # Failure in one target never overwrites it or prevents the other
            # languages from being attempted.
            failed_translation(counts, rel, lang, str(exc))


def process_language(
    source: Path, doc: ParsedDoc, lang: str, client, counts: Counts,
    dry_run: bool, verbose: bool, refresh_legacy: bool,
) -> None:
    import l10n
    rel = source.relative_to(REPO_ROOT)
    output = translation_path_for(source, lang)
    needs, reason = needs_translation(doc, output, refresh_legacy=refresh_legacy)
    if not needs:
        counts.cached += 1
        if verbose:
            logger.info("CACHED  %s [%s]", rel, lang)
        return

    # Keep the Owner-approved short versions of the two third-party speeches.
    # A changed registered source needs reviewed author-only excerpts rather
    # than allowing the general translator to expand it into a full speech.
    if str(rel) in l10n.load_partial():
        failed_translation(counts, rel, lang, "registered partial translation needs author-only review; existing output preserved")
        return
    if verbose:
        logger.info("TRANSLATE %s [%s] (%s)", rel, lang, reason)
    if dry_run:
        counts.translated += 1
        return

    title = str(doc.front_matter.get("title") or source.stem)
    raw_tags = doc.front_matter.get("tags") or []
    if not isinstance(raw_tags, list):
        raw_tags = []
    metadata = {key: str(doc.front_matter[key]) for key in VISIBLE_FIELDS if key in doc.front_matter}
    body_text = doc.body.decode("utf-8")

    def run_translation(model: str) -> dict:
        if len(body_text) <= CHUNK_BODY_THRESHOLD_CHARS:
            return call_openai(client, title, raw_tags, body_text, model=model, lang=lang, metadata=metadata)
        meta = call_openai(client, title, raw_tags, "(Body translated in separate chunks.)",
                           model=model, lang=lang, metadata=metadata)
        chunks = split_body_into_chunks(body_text, CHUNK_MAX_CHARS)
        translated_chunks = [
            call_openai_chunk(client, chunk, model=model, lang=lang) for chunk in chunks
        ]
        return {**meta, "body": "\n\n".join(translated_chunks)}

    result = None
    errors = []
    for model in (OPENAI_MODEL, OPENAI_FALLBACK_MODEL):
        try:
            candidate = run_translation(model)
            fm, body, glossary = prepare_output(source, doc, output, lang, candidate)
            raw = render_doc(fm, body, doc)
            if lang != "en":
                report = l10n.check_file(output, glossary, raw=raw, repo_root=REPO_ROOT)
                if report.errors:
                    raise ValueError("; ".join(report.errors))
                for warning in report.warnings:
                    logger.warning("REVIEW  %s [%s]: %s", rel, lang, warning)
            else:
                # The shared structural checks also apply to the English body.
                before = l10n.structure(body_text)
                after = l10n.structure(body.decode("utf-8"))
                for key in l10n.EXACT_STRUCTURE_KEYS:
                    if before[key] != after[key]:
                        raise ValueError(f"{key} differ from source")
            result = (fm, body)
            break
        except Exception as exc:
            errors.append(f"{model}: {exc}")
            logger.warning("RETRY   %s [%s] with %s failed: %s", rel, lang, model, exc)
    if result is None:
        failed_translation(counts, rel, lang, "; ".join(errors))
        return
    fm, body = result
    write_doc(output, fm, body, doc)
    counts.translated += 1
    logger.info("WROTE   %s", output.relative_to(REPO_ROOT))


def published_post_slug(source: Path) -> str | None:
    for lang in TARGET_LANGUAGES:
        path = translation_path_for(source, lang)
        doc = parse_doc(path) if path.exists() else None
        if doc and doc.front_matter.get("slug"):
            return str(doc.front_matter["slug"])
    return None


def prepare_output(source: Path, doc: ParsedDoc, output: Path, lang: str, result: dict) -> tuple[dict, bytes, dict]:
    import l10n
    title = result.get("title")
    body = result.get("body")
    slug = result.get("slug")
    if (not isinstance(title, str) or not title.strip() or not isinstance(body, str)
            or (doc.body.strip() and not body.strip())):
        raise ValueError("model response missing title or body")
    fields = result.get("fields") or {}
    for key in VISIBLE_FIELDS:
        if key in doc.front_matter and (
            not isinstance(fields.get(key), str)
            or (str(doc.front_matter[key]).strip() and not fields[key].strip())
        ):
            raise ValueError(f"model response missing translated {key}")
        if key in doc.front_matter:
            source_structure = l10n.structure(str(doc.front_matter[key]))
            translated_structure = l10n.structure(fields[key])
            if any(source_structure[k] != translated_structure[k] for k in l10n.EXACT_STRUCTURE_KEYS):
                raise ValueError(f"translated {key} changed Markdown structure, code or URLs")
    copied = untranslated_metadata_fields(doc.front_matter, {**fields, "title": title})
    if copied:
        raise ValueError("untranslated Chinese metadata: " + ", ".join(copied))

    existing = parse_doc(output) if output.exists() else None
    if source.parent.name == "pages":
        slug = source.stem
    elif (published_slug := published_post_slug(source)):
        slug = published_slug  # later languages/English recovery share the published route
    elif lang != "en":
        # English may fail on the first publish. Other languages must still
        # finish; use a shared source-path-based slug that remains stable when
        # English is retried later (never hash mutable article text).
        slug = "post-" + hashlib.sha256(str(source.relative_to(REPO_ROOT)).encode("utf-8")).hexdigest()[:16]
    else:
        if not isinstance(slug, str) or not normalize_slug(slug):
            raise ValueError("model response missing ASCII slug")
        slug = disambiguate_slug(normalize_slug(slug), existing_en_slugs(exclude=output))

    raw_tags = doc.front_matter.get("tags") or []
    if not isinstance(raw_tags, list):
        raw_tags = []
    tags = result.get("tags")
    if not isinstance(tags, list) or any(not isinstance(t, str) or not t.strip() for t in tags):
        raise ValueError("model response missing translated tags")
    glossary = copy.deepcopy(l10n.load_glossary())
    if lang == "en":
        if len(tags) != len(raw_tags):
            raise ValueError("English tags require one translated tag per input")
        tags = list(dict.fromkeys(t.strip().lower() for t in tags))
    else:
        mapped = []
        for i, tag in enumerate(raw_tags):
            entry = glossary.get("tags", {}).get(str(tag), {})
            value = entry.get(lang)
            if not value:
                if len(tags) != len(raw_tags):
                    raise ValueError("unknown source tags require one translated tag per input")
                value = tags[i].strip()
                glossary.setdefault("tags", {}).setdefault(str(tag), {})[lang] = value
                logger.warning("REVIEW  new tag %r [%s]: %s (not yet in glossary)", tag, lang, value)
            if value not in mapped:
                mapped.append(value)
        tags = mapped

    fm = {
        "title": title.strip(), "date": doc.front_matter.get("date"),
        "draft": False, "tags": tags, "slug": slug,
        "source_hash": body_sha256(doc.body),
        "source_metadata_hash": metadata_sha256(doc),
        "translated_from": "zh-cn", "review_status": "needs-human-review",
    }
    blocked = set(fm) | set(VISIBLE_FIELDS) | {"aliases", "url", "lang", "language"}
    for key, value in doc.front_matter.items():
        if key not in blocked and value is not None:
            fm[key] = value
    for key in VISIBLE_FIELDS:
        if key in doc.front_matter:
            fm[key] = "Now" if key == "eyebrow" and doc.front_matter[key] == "Now" else fields[key]
    # Existing English-owned redirects remain valid; never copy Chinese aliases.
    if lang == "en" and existing and existing.front_matter.get("aliases"):
        fm["aliases"] = existing.front_matter["aliases"]
    fm = {key: value for key, value in fm.items() if value is not None}
    return fm, ("\n" + body.strip("\n") + "\n").encode("utf-8"), glossary


class LazyOpenAI:
    """Cached-only and empty runs do not need credentials or create a client."""
    def __init__(self) -> None:
        self._client = None

    @property
    def chat(self):
        if self._client is None:
            key = os.environ.get("OPENAI_API_KEY")
            if not key:
                raise RuntimeError("OPENAI_API_KEY not set")
            from openai import OpenAI
            # Retry in _chat_with_retries only; avoid multiplying SDK retries.
            self._client = OpenAI(api_key=key, max_retries=0)
        return self._client.chat


# --------------------------------------------------------------------------- #
# Cleanup pass
# --------------------------------------------------------------------------- #

def cleanup_orphans(counts: Counts, dry_run: bool, verbose: bool) -> None:
    for path in discover_translations():
        # foo.en.md / foo.ko.md -> source is "foo.md"
        source = source_path_for_translation(path)
        if source.exists():
            continue
        rel = path.relative_to(REPO_ROOT)
        if dry_run:
            logger.info("WOULD DELETE %s (orphan)", rel)
        else:
            path.unlink()
            logger.info("DELETED %s (orphan)", rel)
        counts.deleted += 1


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def unquote_changed_path(value: str) -> str:
    s = value.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in {'"', "'"}:
        try:
            parts = shlex.split(s)
        except ValueError:
            return s[1:-1]
        if len(parts) == 1:
            return parts[0]
    return s


def changed_path_exists(value: str) -> bool:
    if not value:
        return False
    return (REPO_ROOT / value).resolve().exists()


def parse_changed_only(value: str | None) -> list[Path] | None:
    """None means "flag not given" (full scan). An explicitly empty value
    means "no changed sources" and returns an empty list, so CI pushes that
    only touch translations (or nothing translatable) never fall back to a
    full, paid translation scan."""
    if value is None:
        return None
    raw = value.strip()
    if not raw:
        return []

    line_pieces = [unquote_changed_path(line) for line in raw.splitlines() if line.strip()]
    if len(line_pieces) > 1:
        return [(REPO_ROOT / piece).resolve() for piece in line_pieces]
    if len(line_pieces) == 1 and changed_path_exists(line_pieces[0]):
        return [(REPO_ROOT / line_pieces[0]).resolve()]

    paths: list[Path] = []
    for piece in raw.split(","):
        s = unquote_changed_path(piece)
        if not s:
            continue
        p = (REPO_ROOT / s).resolve()
        paths.append(p)
    return paths


def filter_to_eligible_sources(
    candidates: list[Path],
    ignore_names: set[str],
) -> list[Path]:
    """Apply the same eligibility rules used during full discovery."""
    eligible: list[Path] = []
    for p in candidates:
        if not p.exists() or not p.is_file():
            continue
        if p.suffix != ".md":
            continue
        if is_translation_output(p):
            continue
        if p.name in ignore_names:
            continue
        try:
            rel = p.resolve().relative_to(REPO_ROOT)
        except ValueError:
            continue
        # Only files at repo root or in pages/.
        parent = rel.parent
        if str(parent) not in ("", ".", "pages"):
            continue
        eligible.append(p)
    return eligible


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true", help="plan only; no writes or API calls")
    ap.add_argument(
        "--changed-only",
        default=None,
        help="comma-separated source paths (relative to repo root) to consider; "
             "if omitted, scan everything",
    )
    ap.add_argument("--verbose", action="store_true", help="log per-file decisions")
    args = ap.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(message)s",
    )

    ignore_names = load_syncignore()
    all_sources = discover_sources(ignore_names)
    changed_paths = parse_changed_only(args.changed_only)
    if changed_paths is not None:
        sources = filter_to_eligible_sources(changed_paths, ignore_names)
        logger.info(
            "changed-only: %d candidate(s) -> %d eligible source(s)",
            len(changed_paths), len(sources),
        )
    else:
        sources = all_sources
        logger.info("scanning all sources: %d file(s)", len(sources))

    counts = Counts()

    client = LazyOpenAI() if not args.dry_run else None

    for src in sources:
        try:
            process_one(src, client, counts, args.dry_run, args.verbose,
                        refresh_legacy=changed_paths is not None)
        except Exception as exc:  # pragma: no cover - last-resort guard
            counts.failed += 1
            counts.failed_files.append(str(src.name))
            logger.exception("UNEXPECTED FAILURE on %s: %s", src, exc)

    # Cleanup pass always runs.
    cleanup_orphans(counts, args.dry_run, args.verbose)

    logger.info(
        "summary: translated=%d cached=%d deleted=%d skipped=%d failed=%d (dry_run=%s)",
        counts.translated, counts.cached, counts.deleted,
        counts.skipped, counts.failed, args.dry_run,
    )

    failures_path = os.environ.get("TRANSLATE_FAILURES_FILE")
    if failures_path and counts.failed_files:
        try:
            with open(failures_path, "w", encoding="utf-8") as fh:
                for name in counts.failed_files:
                    fh.write(f"{name}\n")
        except OSError as exc:
            logger.warning("could not write failures file %s: %s", failures_path, exc)

    if counts.failed > 0:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
