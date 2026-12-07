"""Safety tests for the ko / de / fr translations.

They prove that Korean / German / French files are treated only as
translation outputs: never fed back as Chinese sources, never producing
nested files such as `foo.ko.en.md`, and that a push which only adds those
files does not fall back to a full translation scan.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import l10n  # noqa: E402
import translate  # noqa: E402

WORKFLOW = ROOT / ".github" / "workflows" / "sync-posts-to-blog.yml"

ZH = "---\ntitle: 测试\ndate: 2020-05-28T06:44:22+00:00\ndraft: false\ntags:\n  - 设计\n---\n第一段，10 万用户。\n\n## 小标题\n\n- 列表\n\n![图](https://example.com/a.png)\n"


class TempRepoMixin:
    def setUp(self) -> None:  # noqa: D401
        self._tempdir = tempfile.TemporaryDirectory()
        self.repo = Path(self._tempdir.name).resolve()
        (self.repo / "pages").mkdir()
        self._orig = (translate.REPO_ROOT, translate.SCAN_DIRS, translate.SYNCIGNORE_PATH)
        translate.REPO_ROOT = self.repo
        translate.SCAN_DIRS = [self.repo, self.repo / "pages"]
        translate.SYNCIGNORE_PATH = self.repo / ".blog-syncignore"

    def tearDown(self) -> None:
        translate.REPO_ROOT, translate.SCAN_DIRS, translate.SYNCIGNORE_PATH = self._orig
        self._tempdir.cleanup()

    def write(self, name: str, text: str) -> Path:
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def write_cached_translation(self, zh_name: str, lang: str = "en") -> None:
        zh = translate.parse_doc(self.repo / zh_name)
        stem = zh_name[: -len(".md")]
        self.write(
            f"{stem}.{lang}.md",
            "---\ntitle: Test\ndraft: false\ntags: []\nslug: test\n"
            f"source_hash: {translate.body_sha256(zh.body)}\n---\nBody\n",
        )


class TranslateSourceDiscoveryTests(TempRepoMixin, unittest.TestCase):
    def test_ko_de_fr_are_translation_outputs(self) -> None:
        for name in ("a.en.md", "a.ko.md", "a.de.md", "a.fr.md"):
            self.assertTrue(translate.is_translation_output(Path(name)), name)
        for name in ("a.md", "koala.md", "a.kor.md", "de.md", "fr.md"):
            self.assertFalse(translate.is_translation_output(Path(name)), name)

    def test_full_scan_never_treats_translations_as_sources(self) -> None:
        self.write("post.md", ZH)
        for lang in ("ko", "de", "fr"):
            self.write(f"post.{lang}.md", "---\ntitle: X\ndraft: false\n---\nX\n")
            self.write(f"pages/about.{lang}.md", "---\ntitle: X\n---\nX\n")
        self.write("pages/about.md", "---\ntitle: 关于\n---\n关于\n")
        names = [p.name for p in translate.discover_sources(set())]
        self.assertEqual(sorted(names), ["about.md", "post.md"])

    def test_changed_only_drops_ko_de_fr_files(self) -> None:
        self.write("post.md", ZH)
        for lang in ("ko", "de", "fr"):
            self.write(f"post.{lang}.md", "---\ntitle: X\ndraft: false\n---\nX\n")
        candidates = translate.parse_changed_only("post.ko.md\npost.de.md\npost.fr.md")
        self.assertEqual(translate.filter_to_eligible_sources(candidates, set()), [])

    def test_explicit_empty_changed_only_is_not_a_full_scan(self) -> None:
        self.assertIsNone(translate.parse_changed_only(None))
        self.assertEqual(translate.parse_changed_only(""), [])
        self.assertEqual(translate.parse_changed_only("\n  \n"), [])

    def test_process_one_refuses_translation_outputs(self) -> None:
        ko = self.write("post.ko.md", "---\ntitle: X\ndraft: false\n---\nX\n")
        counts = translate.Counts()
        # client=None: any attempt to translate would raise AttributeError.
        translate.process_one(ko, None, counts, dry_run=False, verbose=True)
        self.assertEqual(counts.skipped, 1)
        self.assertFalse((self.repo / "post.ko.en.md").exists())

    def test_main_with_only_translation_changes_makes_no_api_client(self) -> None:
        self.write("post.md", ZH)
        self.write_cached_translation("post.md")
        for lang in ("ko", "de", "fr"):
            self.write(f"post.{lang}.md", "---\ntitle: X\ndraft: false\n---\nX\n")
        env_backup = os.environ.pop("OPENAI_API_KEY", None)
        try:
            # Same input CI produces for a push that only adds ko/de/fr files.
            rc = translate.main(["--changed-only", ""])
        finally:
            if env_backup is not None:
                os.environ["OPENAI_API_KEY"] = env_backup
        # Without a key the old code refused (rc=2) because it always built an
        # OpenAI client; now nothing needs translating, so no client is built.
        self.assertEqual(rc, 0)
        self.assertEqual(
            sorted(p.name for p in self.repo.glob("*.md")),
            ["post.de.md", "post.en.md", "post.fr.md", "post.ko.md", "post.md"],
        )

    def test_full_dry_run_reuses_all_legacy_language_caches(self) -> None:
        self.write("post.md", ZH)
        for lang in ("en", "ko", "de", "fr"):
            self.write_cached_translation("post.md", lang)
        with self.assertLogs("translate", level="INFO") as logs:
            rc = translate.main(["--dry-run", "--verbose"])
        self.assertEqual(rc, 0)
        summary = [line for line in logs.output if "summary:" in line][-1]
        self.assertIn("translated=0", summary)
        self.assertIn("cached=4", summary)


class TranslateCleanupTests(TempRepoMixin, unittest.TestCase):
    def test_orphan_ko_de_fr_are_removed_like_english(self) -> None:
        for lang in ("en", "ko", "de", "fr"):
            self.write(f"gone.{lang}.md", "---\ntitle: X\n---\nX\n")
        self.write("kept.md", ZH)
        self.write("kept.ko.md", "---\ntitle: X\n---\nX\n")
        counts = translate.Counts()
        translate.cleanup_orphans(counts, dry_run=False, verbose=False)
        self.assertEqual(counts.deleted, 4)
        self.assertEqual(sorted(p.name for p in self.repo.glob("*.md")), ["kept.ko.md", "kept.md"])

    def test_draft_source_removes_all_languages(self) -> None:
        src = self.write("post.md", ZH.replace("draft: false", "draft: true"))
        for lang in ("en", "ko", "de", "fr"):
            self.write(f"post.{lang}.md", "---\ntitle: X\n---\nX\n")
        counts = translate.Counts()
        translate.process_one(src, None, counts, dry_run=False, verbose=False)
        self.assertEqual(counts.deleted, 4)
        self.assertEqual([p.name for p in self.repo.glob("*.md")], ["post.md"])


class WorkflowChangedFilesTests(unittest.TestCase):
    """Run the real `Compute changed Markdown files` step from the workflow."""

    def setUp(self) -> None:
        workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        steps = workflow["jobs"]["sync"]["steps"]
        self.script = next(s["run"] for s in steps if s.get("id") == "changed")
        self._tempdir = tempfile.TemporaryDirectory()
        self.repo = Path(self._tempdir.name)
        self.git("init", "-q")
        self.git("config", "user.email", "t@example.com")
        self.git("config", "user.name", "t")
        (self.repo / "post.md").write_text(ZH, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-qm", "base")
        self.before = self.git("rev-parse", "HEAD").strip()

    def tearDown(self) -> None:
        self._tempdir.cleanup()

    def git(self, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=self.repo, check=True,
                              capture_output=True, text=True).stdout

    def run_step(self, event: str = "push", before: str | None = None) -> dict:
        after = self.git("rev-parse", "HEAD").strip()
        out = self.repo / "github_output"
        out.write_text("")
        env = dict(os.environ, GITHUB_OUTPUT=str(out), EVENT_NAME=event,
                   BEFORE_SHA=before if before is not None else self.before, AFTER_SHA=after)
        subprocess.run(["bash", "-c", self.script], cwd=self.repo, env=env, check=True,
                       capture_output=True, text=True)
        text = out.read_text()
        result = {}
        lines = iter(text.splitlines())
        for line in lines:
            if line.endswith("<<EOF"):
                key = line[: -len("<<EOF")]
                block = []
                for inner in lines:
                    if inner == "EOF":
                        break
                    block.append(inner)
                result[key] = "\n".join(block)
            elif "=" in line:
                key, value = line.split("=", 1)
                result[key] = value
        return result

    def commit(self, files: dict[str, str]) -> None:
        for name, text in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-qm", "change")

    def test_push_with_only_new_language_files_has_no_sources(self) -> None:
        self.commit({
            "post.ko.md": "x", "post.de.md": "x", "post.fr.md": "x",
            "pages/about.ko.md": "x", "post.en.md": "x",
            "l10n/TRANSLATION_GUIDE.md": "x",
        })
        result = self.run_step()
        self.assertEqual(result["mode"], "changed")
        names = [n for n in result["files"].splitlines() if n.strip()]
        # Only the non-root guide may appear; translate.py ignores non-root
        # paths, and no translation file is passed on.
        self.assertTrue(all(not n.endswith((".en.md", ".ko.md", ".de.md", ".fr.md")) for n in names), names)
        eligible = translate.filter_to_eligible_sources(
            [self.repo / n for n in names], set()) if names else []
        self.assertEqual([p for p in eligible if p.parent == self.repo], [])

    def test_push_with_only_ko_de_fr_outputs_an_empty_list(self) -> None:
        self.commit({"post.ko.md": "x", "post.de.md": "x", "post.fr.md": "x"})
        result = self.run_step()
        self.assertEqual(result["mode"], "changed")
        self.assertEqual(result["files"].strip(), "")
        # translate.py receives `--changed-only ""` -> an empty list, not a
        # full scan.
        self.assertEqual(translate.parse_changed_only(result["files"]), [])

    def test_push_with_chinese_change_still_lists_it(self) -> None:
        self.commit({"post.md": ZH + "\n新的一段。\n", "post.ko.md": "x"})
        result = self.run_step()
        self.assertEqual(result["mode"], "changed")
        self.assertEqual(result["files"].strip().splitlines(), ["post.md"])

    def test_push_with_only_a_chinese_page_lists_it(self) -> None:
        self.commit({"pages/about.md": ZH, "pages/about.fr.md": "translated output"})
        result = self.run_step()
        self.assertEqual(result["mode"], "changed")
        self.assertEqual(result["files"].strip().splitlines(), ["pages/about.md"])

    def test_manual_dispatch_is_full_scan_mode(self) -> None:
        result = self.run_step(event="workflow_dispatch")
        self.assertEqual(result["mode"], "all")


class L10nCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tempdir = tempfile.TemporaryDirectory()
        self.repo = Path(self._tempdir.name).resolve()
        (self.repo / "l10n").mkdir()
        (self.repo / "l10n" / "glossary.yaml").write_text(
            (ROOT / "l10n" / "glossary.yaml").read_text(encoding="utf-8"), encoding="utf-8")
        self._orig = (l10n.REPO_ROOT, l10n.GLOSSARY_PATH, l10n.SYNCIGNORE_PATH, l10n.KEEP_ENGLISH_PATH, l10n.PARTIAL_PATH)
        l10n.KEEP_ENGLISH_PATH = self.repo / "l10n" / "missing-keep.yaml"
        l10n.PARTIAL_PATH = self.repo / "l10n" / "missing-partial.yaml"
        l10n.REPO_ROOT = self.repo
        l10n.GLOSSARY_PATH = self.repo / "l10n" / "glossary.yaml"
        l10n.SYNCIGNORE_PATH = self.repo / ".blog-syncignore"
        self.src = self.repo / "post.md"
        self.src.write_text(ZH, encoding="utf-8")
        (self.repo / "post.en.md").write_text("---\ntitle: T\nslug: test-post\n---\nB\n", encoding="utf-8")

    def tearDown(self) -> None:
        l10n.REPO_ROOT, l10n.GLOSSARY_PATH, l10n.SYNCIGNORE_PATH, l10n.KEEP_ENGLISH_PATH, l10n.PARTIAL_PATH = self._orig
        self._tempdir.cleanup()

    def good(self) -> str:
        fm = l10n.scaffold(self.src, "de").replace("__TRANSLATE_TITLE__", "Test")
        return fm + "Erster Absatz, 100.000 Nutzer.\n\n## Untertitel\n\n- Liste\n\n![Bild](https://example.com/a.png)\n"

    def check(self, text: str) -> l10n.Report:
        path = self.repo / "post.de.md"
        path.write_text(text, encoding="utf-8")
        return l10n.check_file(path, l10n.load_glossary())

    def test_suffix_lists_agree(self) -> None:
        self.assertEqual(set(l10n.TRANSLATION_SUFFIXES), set(translate.TRANSLATION_SUFFIXES))

    def test_scaffold_copies_date_slug_and_maps_tags(self) -> None:
        fm = l10n.scaffold(self.src, "ko")
        self.assertIn("date: 2020-05-28T06:44:22+00:00\n", fm)
        self.assertIn('slug: "test-post"\n', fm)
        self.assertIn("  - 디자인\n", fm)
        self.assertIn("review_status: needs-human-review\n", fm)

    def test_scaffold_quotes_numeric_slug_so_check_passes(self) -> None:
        (self.repo / "post.en.md").write_text('---\ntitle: T\nslug: "2007"\n---\nB\n', encoding="utf-8")
        fm = l10n.scaffold(self.src, "de")
        self.assertIn('slug: "2007"\n', fm)
        self.assertEqual(yaml.safe_load(fm.strip().strip("-"))["slug"], "2007")

    def test_good_translation_passes(self) -> None:
        self.assertEqual(self.check(self.good()).errors, [])

    def test_changed_date_url_aliases_and_stale_hash_fail(self) -> None:
        bad = self.good().replace("2020-05-28T06:44:22+00:00", "2020-05-28 06:44:22+00:00")
        self.assertTrue(any("date line" in e for e in self.check(bad).errors))
        bad = self.good().replace("https://example.com/a.png", "https://example.com/b.png")
        self.assertTrue(any("images differ" in e for e in self.check(bad).errors))
        bad = self.good().replace("draft: false\n", "draft: false\naliases:\n  - /x/\n")
        self.assertTrue(any("aliases" in e for e in self.check(bad).errors))
        bad = self.good().replace("draft: false\n", "draft: false\nurl: /blog/x/\n")
        self.assertTrue(any("url must not" in e for e in self.check(bad).errors))
        bad = self.good().replace("draft: false\n", "draft: false\ntranslationKey: x\n")
        self.assertTrue(any("translationKey" in e for e in self.check(bad).errors))
        bad = self.good().replace(l10n.body_hash(l10n.split_doc(self.src.read_bytes())[2]), "0" * 64)
        self.assertTrue(any("source_hash" in e for e in self.check(bad).errors))

    def test_long_english_prose_must_be_translated_unless_allowlisted(self) -> None:
        para = ("Ive's team does not attend a lot of design conferences even though they win "
                "lots of awards and the two reasons offered for this are simple")
        self.src.write_text(ZH + "\n" + para + "\n", encoding="utf-8")
        kept = self.good() + "\n" + para + "\n"
        self.assertTrue(any("English block kept verbatim" in e for e in self.check(kept).errors))
        translated = self.good() + "\nIves Team besucht kaum Designkonferenzen.\n"
        self.assertEqual(self.check(translated).errors, [])
        (self.repo / "l10n" / "keep_english.yaml").write_text('"post.md": "original letter + translation"\n', encoding="utf-8")
        self._orig_keep = l10n.KEEP_ENGLISH_PATH
        l10n.KEEP_ENGLISH_PATH = self.repo / "l10n" / "keep_english.yaml"
        try:
            self.assertEqual(self.check(kept).errors, [])
        finally:
            l10n.KEEP_ENGLISH_PATH = self._orig_keep

    def test_partial_translation_needs_registry_links_and_no_copied_source(self) -> None:
        speech = ("Stay hungry and stay foolish is what the speaker told the graduates "
                  "on that sunny morning in California")
        self.src.write_text(ZH + "\n" + speech + "\n", encoding="utf-8")
        fm = l10n.scaffold(self.src, "de").replace("__TRANSLATE_TITLE__", "Test")
        short = fm + "Hinweis.\n\n- [Original](https://example.com/orig)\n"
        # Not registered: the normal 1:1 structure checks still fail it.
        self.assertTrue(any("headings differ" in e for e in self.check(short).errors))
        (self.repo / "l10n" / "partial_translations.yaml").write_text(
            '"post.md":\n  reason: third-party speech\n  links:\n    - "https://example.com/orig"\n', encoding="utf-8")
        l10n.PARTIAL_PATH = self.repo / "l10n" / "partial_translations.yaml"
        rep = self.check(short)
        self.assertEqual(rep.errors, [])
        self.assertTrue(any("partial translation" in w for w in rep.warnings))
        self.assertTrue(any("must link the original" in e
                            for e in self.check(short.replace("https://example.com/orig", "https://x.test/")).errors))
        self.assertTrue(any("copies source text" in e for e in self.check(short + "\n" + speech + "\n").errors))
        self.assertTrue(any("source_hash" in e
                            for e in self.check(short.replace(l10n.body_hash(l10n.split_doc(self.src.read_bytes())[2]), "0" * 64)).errors))
        self.assertTrue(any("Chinese character" in e for e in self.check(short + "\n测试正文照搬\n").errors))
        (self.repo / "l10n" / "partial_translations.yaml").write_text('"post.md":\n  reason: x\n', encoding="utf-8")
        self.assertTrue(any("at least one original link" in e for e in self.check(short).errors))

    def test_short_english_line_and_english_title_only_warn(self) -> None:
        self.src.write_text(ZH.replace("title: 测试", "title: Design and Innovation at Apple")
                            + "\nThis is a short English line of exactly ten words here.\n", encoding="utf-8")
        fm = l10n.scaffold(self.src, "de").replace("__TRANSLATE_TITLE__", "Design and Innovation at Apple")
        text = fm + "Erster Absatz, 100.000 Nutzer.\n\n## Untertitel\n\n- Liste\n\n![Bild](https://example.com/a.png)\n\nThis is a short English line of exactly ten words here.\n"
        rep = self.check(text)
        self.assertEqual(rep.errors, [])
        self.assertTrue(any("English block kept verbatim (11 words)" in w for w in rep.warnings))
        self.assertTrue(any("English title kept verbatim" in w for w in rep.warnings))

    def test_footnote_and_shortcode_must_survive(self) -> None:
        self.src.write_text(ZH + "\n引用[^a]\n\n{{< project_list >}}\n\n[^a]: 出处\n", encoding="utf-8")
        good = self.good() + "\nZitat[^a]\n\n{{< project_list >}}\n\n[^a]: Quelle\n"
        self.assertEqual(self.check(good).errors, [])
        self.assertTrue(any("footnotes differ" in e for e in self.check(good.replace("[^a]:", "[^b]:")).errors))
        self.assertTrue(any("shortcodes differ" in e for e in self.check(good.replace("{{< project_list >}}", "")).errors))

    def test_missing_heading_and_untranslated_title_fail(self) -> None:
        bad = self.good().replace("## Untertitel\n\n", "")
        self.assertTrue(any("headings differ" in e for e in self.check(bad).errors))
        bad = l10n.scaffold(self.src, "de") + "x\n"
        self.assertTrue(any("title not translated" in e for e in self.check(bad).errors))


if __name__ == "__main__":
    unittest.main()
