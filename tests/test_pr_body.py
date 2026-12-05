import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import pr_body  # noqa: E402

ZWSP = "​"


class SanitizeTest(unittest.TestCase):
    def test_issue_links_use_redirect(self):
        html = pr_body.sanitize_html(
            '<a class="issue-link" data-url="https://github.com/a/b/issues/1" '
            'href="https://github.com/a/b/pull/12">#12</a>'
        )
        self.assertEqual(html, f'<a href="https://redirect.github.com/a/b/pull/12">#{ZWSP}12</a>')

    def test_mentions_and_bare_refs_are_defused(self):
        html = pr_body.sanitize_html("<p>@alice fixed #7 &#39;x&#39;</p>")
        self.assertEqual(html, f"<p>@{ZWSP}alice fixed #{ZWSP}7 &#39;x&#39;</p>")

    def test_heading_anchors_are_removed(self):
        html = pr_body.sanitize_html(
            '<div class="markdown-heading" dir="auto"><h2 class="heading-element" dir="auto">Hi</h2>'
            '<a id="user-content-hi" class="anchor" href="#hi"><svg><path d="x"></path></svg></a></div>'
        )
        self.assertEqual(html, "<h2>Hi</h2>")

    def test_commit_subject(self):
        self.assertEqual(
            pr_body.inline_html("Fix `a<b` (#42) by @bob", "o/r"),
            'Fix <code>a&lt;b</code> (<a href="https://redirect.github.com/o/r/issues/42">#42</a>)'
            f" by @{ZWSP}bob",
        )


class MarkdownTest(unittest.TestCase):
    def test_truncate_closes_fence(self):
        self.assertEqual(pr_body.truncate_markdown("a\n```\ncode\nmore\n```\nz", 14), ("a\n```\ncode\n```", True))

    def test_short_text_is_kept(self):
        self.assertEqual(pr_body.truncate_markdown("abc", 10), ("abc", False))


class ChangelogTest(unittest.TestCase):
    def test_version_lines(self):
        line = pr_body.version_line("v1.13.20")
        for text in ["## [1.13.20] - 2024", "# sofia-sip v1.13.20", "v1.13.20:", "Version 1.13.20", "1.13.20 (2024)"]:
            self.assertTrue(line.match(text), text)
        for text in ["## 1.13.200", "## 1.13.20-rc1", "- fixed a bug in 1.13.20", "## 11.13.20"]:
            self.assertFalse(line.match(text), text)


if __name__ == "__main__":
    unittest.main()
