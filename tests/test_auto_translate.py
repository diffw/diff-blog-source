"""Four-language publishing behavior with deterministic OpenAI test doubles."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import translate

BODIES = {
    "en": "A short post with 10 readers.",
    "ko": "독자 10명과 함께 쓰는 짧은 글이다.",
    "de": "Ein kurzer Beitrag mit 10 Lesern.",
    "fr": "Un court billet pour 10 lecteurs.",
}


class AutoTranslationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        (self.root / "pages").mkdir()
        self.config = patch.multiple(translate, REPO_ROOT=self.root,
            SCAN_DIRS=[self.root, self.root / "pages"], SYNCIGNORE_PATH=self.root / ".blog-syncignore")
        self.config.start()
        self.api = patch.object(translate, "call_openai", side_effect=self.fake_api)
        self.calls = self.api.start()

    def tearDown(self):
        self.api.stop()
        self.config.stop()
        self.temp.cleanup()

    def source(self, name="post.md", extra="", body="一篇短文章，10 位读者。\n"):
        path = self.root / name
        path.write_text("---\ntitle: 测试\ndate: 2026-12-07T09:00:00-06:00\n"
                        "draft: false\ntags: [设计]\n" + extra + "---\n" + body)
        return path

    def fake_api(self, client, title, tags, body, *, model, lang, metadata):
        return {"title": f"Test {lang}", "body": BODIES[lang], "tags": [f"tag-{lang}" for _ in tags],
                "slug": "new-model-slug", "fields": {k: f"{lang} summary" for k in metadata}}

    def run_source(self, source, **kwargs):
        counts = translate.Counts()
        translate.process_one(source, None, counts, False, False, **kwargs)
        return counts

    def outputs(self, source):
        return [translate.translation_path_for(source, lang) for lang in translate.TARGET_LANGUAGES]

    def read(self, path):
        return translate.parse_doc(path).front_matter

    def cached(self, source, *, metadata_hash=False):
        doc = translate.parse_doc(source)
        for lang, path in zip(translate.TARGET_LANGUAGES, self.outputs(source)):
            fm = {"title": f"Existing {lang}", "draft": False, "tags": [], "slug": "existing-slug",
                  "source_hash": translate.body_sha256(doc.body)}
            if metadata_hash:
                fm["source_metadata_hash"] = translate.metadata_sha256(doc)
            translate.write_doc(path, fm, BODIES[lang].encode())

    def test_new_post_creates_four_languages_from_chinese_without_touching_source(self):
        src = self.source()
        before = src.read_bytes()
        counts = self.run_source(src)
        self.assertEqual(counts.translated, 4)
        self.assertEqual(counts.failed, 0)
        self.assertEqual(src.read_bytes(), before)
        self.assertEqual({c.kwargs["lang"] for c in self.calls.call_args_list}, set(translate.TARGET_LANGUAGES))
        self.assertTrue(all("一篇短文章" in c.args[3] for c in self.calls.call_args_list))
        self.assertTrue(all(p.exists() for p in self.outputs(src)))
        for p in self.outputs(src):
            self.assertEqual(self.read(p)["slug"], "new-model-slug")
            self.assertEqual(self.read(p)["review_status"], "needs-human-review")

    def test_pages_translate_visible_metadata_and_keep_page_urls_and_date(self):
        src = self.source("pages/about.md", "summary: 中文简介\ndescription: 中文描述\neyebrow: Now\n"
                          "linkTitle: 关于\ntranslationKey: about-page\naliases: [/old-chinese/]\nurl: /chinese/\nlang: zh-cn\n")
        counts = self.run_source(src)
        self.assertEqual(counts.failed, 0)
        for lang, p in zip(translate.TARGET_LANGUAGES, self.outputs(src)):
            fm = self.read(p)
            self.assertEqual(fm["summary"], f"{lang} summary")
            self.assertEqual(fm["description"], f"{lang} summary")
            self.assertEqual(fm["linkTitle"], f"{lang} summary")
            self.assertEqual(fm["eyebrow"], "Now")
            self.assertEqual(fm["slug"], "about")
            self.assertEqual(fm["translationKey"], "about-page")
            for forbidden in ("aliases", "url", "lang"):
                self.assertNotIn(forbidden, fm)
            self.assertIn("date: 2026-12-07T09:00:00-06:00\n", p.read_text())

    def test_pages_without_date_do_not_get_one(self):
        src = self.source("pages/now.md")
        src.write_text(src.read_text().replace("date: 2026-12-07T09:00:00-06:00\n", ""))
        self.assertEqual(self.run_source(src).translated, 4)
        for p in self.outputs(src):
            self.assertNotIn("date", self.read(p))

    def test_pages_only_changed_cli_generates_four_outputs_without_processing_other_posts(self):
        src = self.source("pages/now.md", "summary: 中文简介\n")
        other = self.source("other-post.md")
        self.cached(other)
        before = {p: p.read_bytes() for p in self.outputs(other)}
        self.assertEqual(translate.main(["--changed-only", "pages/now.md"]), 0)
        self.assertEqual(self.calls.call_count, 4)
        self.assertTrue(all(p.exists() for p in self.outputs(src)))
        self.assertEqual(before, {p: p.read_bytes() for p in self.outputs(other)})

    def test_unchanged_legacy_outputs_are_not_rewritten_or_sent_to_api(self):
        src = self.source()
        self.cached(src)
        before = {p: p.read_bytes() for p in self.outputs(src)}
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(translate.main([]), 0)
        self.calls.assert_not_called()
        self.assertEqual(before, {p: p.read_bytes() for p in self.outputs(src)})

    def test_second_run_reuses_all_four_new_caches(self):
        src = self.source()
        self.run_source(src)
        self.calls.reset_mock()
        self.assertEqual(self.run_source(src).cached, 4)
        self.calls.assert_not_called()

    def test_one_missing_language_only_calls_that_language(self):
        src = self.source()
        self.cached(src)
        translate.translation_path_for(src, "ko").unlink()
        counts = self.run_source(src)
        self.assertEqual((counts.translated, counts.cached), (1, 3))
        self.assertEqual(self.calls.call_args.kwargs["lang"], "ko")

    def test_body_edit_refreshes_all_languages_without_changing_published_slug(self):
        src = self.source()
        self.cached(src)
        src.write_text(src.read_text() + "新增内容。\n")
        self.assertEqual(self.run_source(src).translated, 4)
        self.assertTrue(all(self.read(p)["slug"] == "existing-slug" for p in self.outputs(src)))

    def test_metadata_only_edit_refreshes_new_caches(self):
        src = self.source("pages/about.md", "summary: 中文简介\n")
        self.run_source(src)
        src.write_text(src.read_text().replace("中文简介", "新的中文简介"))
        self.calls.reset_mock()
        self.assertEqual(self.run_source(src).translated, 4)
        self.assertEqual(self.calls.call_args.kwargs["metadata"]["summary"], "新的中文简介")

    def test_real_source_push_refreshes_legacy_metadata_caches(self):
        src = self.source()
        self.cached(src)
        src.write_text(src.read_text().replace("title: 测试", "title: 新标题"))
        counts = self.run_source(src, refresh_legacy=True)
        self.assertEqual(counts.translated, 4)
        self.assertTrue(all(c.args[1] == "新标题" for c in self.calls.call_args_list))

    def test_failed_language_preserves_previous_output_and_other_languages_progress(self):
        src = self.source()
        self.cached(src)
        old_fr = self.outputs(src)[-1].read_bytes()
        src.write_text(src.read_text() + "修改正文。\n")
        def fail_fr(*args, **kwargs):
            if kwargs["lang"] == "fr":
                raise RuntimeError("offline test failure")
            return self.fake_api(*args, **kwargs)
        self.calls.side_effect = fail_fr
        counts = self.run_source(src)
        self.assertEqual((counts.translated, counts.failed), (3, 1))
        self.assertEqual(self.outputs(src)[-1].read_bytes(), old_fr)
        self.assertIn("[fr]", counts.failed_files[0])
        self.assertEqual(translate.main(["--changed-only", "post.md"]), 1)

    def test_first_publish_english_failure_does_not_block_other_languages_or_move_their_urls(self):
        src = self.source()
        def fail_english(*args, **kwargs):
            if kwargs["lang"] == "en":
                raise RuntimeError("offline English failure")
            return self.fake_api(*args, **kwargs)
        self.calls.side_effect = fail_english
        counts = self.run_source(src)
        self.assertEqual((counts.translated, counts.failed), (3, 1))
        self.assertEqual(self.calls.call_count, 5)
        self.assertFalse(self.outputs(src)[0].exists())
        routes = {self.read(p)["slug"] for p in self.outputs(src)[1:]}
        self.assertEqual(len(routes), 1)
        before = {p: p.read_bytes() for p in self.outputs(src)[1:]}
        self.calls.side_effect = self.fake_api
        counts = self.run_source(src)
        self.assertEqual((counts.translated, counts.cached), (1, 3))
        self.assertIn(self.read(self.outputs(src)[0])["slug"], routes)
        self.assertEqual(before, {p: p.read_bytes() for p in self.outputs(src)[1:]})

    def test_date_representation_edit_invalidates_cache_and_preserves_the_new_line(self):
        src = self.source()
        self.run_source(src)
        src.write_text(src.read_text().replace("date: 2026-12-07T", "date: 2026-12-07 "))
        self.assertEqual(self.run_source(src, refresh_legacy=True).translated, 4)
        for p in self.outputs(src):
            self.assertIn("date: 2026-12-07 09:00:00-06:00\n", p.read_text())

    def test_missing_metadata_field_is_rejected_without_overwrite(self):
        src = self.source("pages/about.md", "summary: 中文简介\n")
        self.cached(src)
        before = {p: p.read_bytes() for p in self.outputs(src)}
        self.calls.side_effect = lambda *a, **k: {**self.fake_api(*a, **k), "fields": {}}
        counts = self.run_source(src, refresh_legacy=True)
        self.assertEqual(counts.failed, 4)
        self.assertEqual(before, {p: p.read_bytes() for p in self.outputs(src)})

    def test_metadata_links_cannot_disappear_during_translation(self):
        src = self.source("pages/about.md", "summary: 中文[链接](https://example.com)\n")
        self.cached(src)
        before = {p: p.read_bytes() for p in self.outputs(src)}
        counts = self.run_source(src, refresh_legacy=True)
        self.assertEqual(counts.failed, 4)
        self.assertEqual(before, {p: p.read_bytes() for p in self.outputs(src)})

    def test_copied_chinese_link_summary_retries_fallback_before_saving(self):
        src = self.source("pages/about.md", "summary: 了解[测试流程](https://example.com/summary)。\n")
        original = self.read(src)["summary"]
        def result(*args, **kwargs):
            value = self.fake_api(*args, **kwargs)
            value["fields"]["summary"] = (
                original if kwargs["model"] == translate.OPENAI_MODEL else
                "Learn about the [test process](https://example.com/summary).")
            return value
        self.calls.side_effect = result
        counts = self.run_source(src)
        self.assertEqual((counts.translated, counts.failed), (4, 0))
        self.assertEqual(self.calls.call_count, 8)
        for path in self.outputs(src):
            self.assertNotEqual(self.read(path)["summary"], original)

    def test_copied_chinese_metadata_cannot_overwrite_previous_output(self):
        src = self.source("pages/about.md", "summary: 中文简介\n")
        self.cached(src)
        before = {p: p.read_bytes() for p in self.outputs(src)}
        self.calls.side_effect = lambda *a, **k: {
            **self.fake_api(*a, **k), "fields": {"summary": "中文简介"}}
        counts = self.run_source(src, refresh_legacy=True)
        self.assertEqual((counts.failed, self.calls.call_count), (4, 8))
        self.assertEqual(before, {p: p.read_bytes() for p in self.outputs(src)})

    def test_current_cache_with_copied_summary_refreshes_only_affected_language(self):
        src = self.source("pages/about.md", "summary: 中文简介\n")
        self.run_source(src)
        broken = self.outputs(src)[-1]
        doc = translate.parse_doc(broken)
        doc.front_matter["summary"] = "中文简介"
        translate.write_doc(broken, doc.front_matter, doc.body)
        before = {p: p.read_bytes() for p in self.outputs(src)[:-1]}
        self.calls.reset_mock()
        counts = self.run_source(src)
        self.assertEqual((counts.translated, counts.cached), (1, 3))
        self.assertEqual(self.calls.call_count, 1)
        self.assertEqual(self.calls.call_args.kwargs["lang"], "fr")
        self.assertNotEqual(self.read(broken)["summary"], "中文简介")
        self.assertEqual(before, {p: p.read_bytes() for p in before})
        self.calls.reset_mock()
        self.assertEqual(self.run_source(src).cached, 4)
        self.calls.assert_not_called()

    def test_copied_title_and_each_visible_field_are_detected(self):
        for field in ("title", *translate.VISIBLE_FIELDS):
            with self.subTest(field=field):
                self.assertEqual(translate.untranslated_metadata_fields(
                    {field: "中文内容"}, {field: " 中文内容 \n"}), [field])

    def test_chinese_in_protected_metadata_code_or_urls_is_not_a_leak(self):
        for summary in ("[Docs](https://example.com/中文)", "[Docs](/资料/)",
                        "[Docs](../文档.md)", "![Image](/图片.png)",
                        "[Docs](/版本(v2)/资料/)", r"[Docs \[v2\]](/资料/)",
                        r"[Docs](/版本\(v2\)/资料/)"):
            with self.subTest(summary=summary):
                src = self.source("pages/about.md",
                    f"summary: '{summary}'\n"
                    "description: '`print(中文)`'\neyebrow: Now\nlinkTitle: Diff\n")
                metadata = {key: self.read(src)[key] for key in translate.VISIBLE_FIELDS}
                self.calls.side_effect = lambda *a, **k: {**self.fake_api(*a, **k), "fields": metadata}
                self.assertEqual(self.run_source(src, refresh_legacy=True).translated, 4)
                self.calls.reset_mock()
                self.assertEqual(self.run_source(src).cached, 4)
                self.calls.assert_not_called()

    def test_chinese_link_labels_are_still_detected_with_relative_destinations(self):
        for value in ("[中文标签](/资料/)", "![中文描述](../图片.png)"):
            with self.subTest(value=value):
                self.assertEqual(translate.untranslated_metadata_fields(
                    {"summary": value}, {"summary": value}), ["summary"])

    def test_legacy_chinese_metadata_still_requires_explicit_source_refresh(self):
        src = self.source("pages/about.md", "summary: 中文简介\n")
        self.cached(src)
        for path in self.outputs(src):
            doc = translate.parse_doc(path)
            doc.front_matter["summary"] = "中文简介"
            translate.write_doc(path, doc.front_matter, doc.body)
        self.assertEqual(self.run_source(src).cached, 4)
        self.calls.assert_not_called()
        self.assertEqual(self.run_source(src, refresh_legacy=True).translated, 4)

    def test_structural_error_retries_fallback_before_saving(self):
        src = self.source(body="中文[链接](https://example.com)。\n")
        def result(*a, **k):
            value = self.fake_api(*a, **k)
            if k["model"] == translate.OPENAI_FALLBACK_MODEL:
                value["body"] += " [Link](https://example.com)"
            return value
        self.calls.side_effect = result
        self.assertEqual(self.run_source(src).translated, 4)
        self.assertEqual(self.calls.call_count, 8)
        self.assertTrue(all("https://example.com" in p.read_text() for p in self.outputs(src)))

    def test_unknown_tags_can_be_translated_without_changing_glossary(self):
        src = self.source()
        src.write_text(src.read_text().replace("[设计]", "[新标签]"))
        self.assertEqual(self.run_source(src).translated, 4)
        for lang, p in zip(translate.TARGET_LANGUAGES, self.outputs(src)):
            self.assertEqual(self.read(p)["tags"], [f"tag-{lang}"])

    def test_nonempty_english_tags_cannot_disappear(self):
        src = self.source()
        self.cached(src)
        before = self.outputs(src)[0].read_bytes()
        src.write_text(src.read_text() + "更新正文。\n")
        def empty_tags(*args, **kwargs):
            result = self.fake_api(*args, **kwargs)
            if kwargs["lang"] == "en":
                result["tags"] = []
            return result
        self.calls.side_effect = empty_tags
        counts = self.run_source(src)
        self.assertEqual((counts.translated, counts.failed), (3, 1))
        self.assertEqual(self.outputs(src)[0].read_bytes(), before)

    def test_changed_code_cannot_overwrite_old_translations(self):
        for code in ("```sh\nprintf hello\n```", "~~~~sh\nprintf hello\n~~~~", "Run `printf hello`."):
            with self.subTest(code=code):
                src = self.source(body=code + "\n")
                self.cached(src)
                before = {p: p.read_bytes() for p in self.outputs(src)}
                self.calls.side_effect = lambda *a, **k: {
                    **self.fake_api(*a, **k), "body": code.replace("hello", "goodbye")}
                counts = self.run_source(src, refresh_legacy=True)
                self.assertEqual(counts.failed, 4)
                self.assertEqual(before, {p: p.read_bytes() for p in self.outputs(src)})

    def test_unchanged_fenced_and_inline_code_can_be_published(self):
        body = "```sh\nprintf hello\n```\n\nRun `printf hello`.\n"
        src = self.source(body=body)
        self.calls.side_effect = lambda *a, **k: {**self.fake_api(*a, **k), "body": body}
        self.assertEqual(self.run_source(src).translated, 4)

    def test_lost_hard_breaks_or_list_items_do_not_replace_valid_outputs(self):
        src = self.source(body="第一句。  \n第二句。\n\n- 第一条\n- 第二条\n")
        self.cached(src)
        before = {p: p.read_bytes() for p in self.outputs(src)}
        self.calls.side_effect = lambda *a, **k: {
            **self.fake_api(*a, **k), "body": BODIES[k['lang']] + "\n\n- One item\n"}
        self.assertEqual(self.run_source(src, refresh_legacy=True).failed, 4)
        self.assertEqual(before, {p: p.read_bytes() for p in self.outputs(src)})

    def test_long_posts_use_the_target_language_for_every_chunk(self):
        src = self.source(body="第一段，10 位读者。\n\n第二段，10 位读者。\n")
        with patch.object(translate, "CHUNK_BODY_THRESHOLD_CHARS", 5), \
             patch.object(translate, "CHUNK_MAX_CHARS", 15), \
             patch.object(translate, "call_openai_chunk", side_effect=lambda c, b, *, model, lang: BODIES[lang]) as chunks:
            self.assertEqual(self.run_source(src).translated, 4)
        self.assertEqual({c.kwargs["lang"] for c in chunks.call_args_list}, set(translate.TARGET_LANGUAGES))
        self.assertGreaterEqual(chunks.call_count, 8)

    def test_registered_partial_pages_cannot_be_expanded_by_general_translator(self):
        src = self.source()
        self.cached(src)
        src.write_text(src.read_text() + "更新。\n")
        with patch("l10n.load_partial", return_value={"post.md": {"links": ["https://example.com"]}}):
            counts = self.run_source(src)
        self.assertEqual((counts.translated, counts.failed), (0, 4))
        self.calls.assert_not_called()

    def test_empty_body_page_translates_metadata_and_then_uses_cache(self):
        src = self.source("pages/about.md", "summary: 中文简介\n", body="")
        self.calls.side_effect = lambda *a, **k: {**self.fake_api(*a, **k), "body": ""}
        self.assertEqual(self.run_source(src).translated, 4)
        self.calls.reset_mock()
        self.assertEqual(self.run_source(src).cached, 4)
        self.calls.assert_not_called()

    def test_client_request_contains_chinese_metadata_and_target_language(self):
        self.api.stop()
        result = {"title": "Test", "body": "Text", "tags": [], "slug": "test", "fields": {}}
        with patch.object(translate, "_chat_with_retries", return_value=json.dumps(result)) as chat:
            for lang in translate.TARGET_LANGUAGES:
                translate.call_openai(None, "中文标题", [], "中文正文", lang=lang, metadata={"summary": "中文简介"})
                call = chat.call_args
                self.assertIn("中文正文", call.args[2])
                self.assertIn("中文简介", call.args[2])
                self.assertEqual(call.args[3], translate.POST_SCHEMA)
                self.assertIn("fields", call.args[3]["required"])
                self.assertIn({"en": "English", "ko": "Korean", "de": "German", "fr": "French"}[lang], call.args[1])


if __name__ == "__main__":
    unittest.main()
