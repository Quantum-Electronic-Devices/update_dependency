#!/usr/bin/env python3
"""Write a Dependabot style pull request body for a dependency bump.

The body has the same layout as the ones Dependabot writes:

    Bumps [NAME](https://github.com/OWNER/REPO) from OLD to NEW.
    <details> Release notes </details>   every release from OLD (exclusive) to NEW
    <details> Changelog </details>       the matching part of CHANGELOG.md etc.
    <details> Commits </details>         the newest commits and a compare link

Release notes and changelogs are rendered to HTML with the GitHub Markdown API
in the context of the upstream repository, like Dependabot does.

All upstream text is untrusted. Links to upstream issues and pull requests go
through redirect.github.com (as Dependabot does), so they do not add
cross-references to the upstream issues, and @mentions and bare #123
references are broken up with a zero-width space so that opening the pull
request neither notifies anybody nor links unrelated issues of this repository.

Each section is optional: if the API cannot provide it, a warning is logged and
the section is left out. Only the first line (the "Bumps ..." line) is always
written.

Usage: pr_body.py OUTPUT_FILE
Environment: REPOSITORY, DEP_NAME, LOCAL_VERSION, UPSTREAM_VERSION, GH_TOKEN,
             GITHUB_API_URL (optional)
"""

import base64
import html
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

API_URL = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
ZWSP = "​"
MAX_BODY = 65000  # GitHub rejects pull request bodies above 65536 characters
MAX_BODY_BYTES = 120000  # the body is passed to gh as one argument, limited to 128 KiB
MAX_RELEASES = 10  # releases shown in the release notes section
MAX_COMMITS = 10  # commits shown in the commits section, as Dependabot does
RELEASE_NOTES_BUDGET = 30000  # characters of rendered HTML per section
CHANGELOG_BUDGET = 15000
CHANGELOG_NAMES = re.compile(
    r"^(changelog|changes|history|news|release[-_ ]?notes)(\.(md|markdown|txt|rst))?$",
    re.IGNORECASE,
)


def warn(message):
    print(f"::warning::{message}")


class Api:
    def __init__(self, token):
        self.token = token

    def _request(self, path, data=None):
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "update-dependency-action",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        body = None
        if data is not None:
            body = json.dumps(data).encode()
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(API_URL + path, data=body, headers=headers)
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.read().decode("utf-8", errors="replace")

    def get(self, path):
        """Return the decoded JSON, or None if the resource does not exist."""
        try:
            return json.loads(self._request(path))
        except urllib.error.HTTPError as error:
            if error.code in (404, 409, 422):
                return None
            raise

    def render(self, markdown, context):
        return self._request("/markdown", {"text": markdown, "mode": "gfm", "context": context})


def quote(value):
    return urllib.parse.quote(value, safe="")


# --- sanitising -------------------------------------------------------------

TAG = re.compile(r"(<[^>]*>)")
NOISY_ATTRIBUTES = re.compile(r'\s(?:data-[\w-]+|class|id|aria-[\w-]+|title|tabindex|dir)="[^"]*"')
HEADING_ANCHOR = re.compile(r'<a[^>]*href="#[^"]*"[^>]*>\s*<svg.*?</svg>\s*</a>', re.DOTALL)
HEADING_WRAPPER = re.compile(r'<div class="markdown-heading"[^>]*>(.*?)</div>', re.DOTALL)
SVG = re.compile(r"<svg.*?</svg>", re.DOTALL)
ISSUE_LINK = re.compile(r'href="https://github\.com/([^/"]+/[^/"]+/(?:issues|pull|discussions)/\d+[^"]*)"')
BARE_ISSUE = re.compile(r"(?<![&\w])#(\d)")


def defuse_text(text):
    """Break @mentions and bare #123 references in plain text (not in tags)."""
    return BARE_ISSUE.sub("#" + ZWSP + r"\1", text.replace("@", "@" + ZWSP))


def defuse_html(fragment):
    parts = TAG.split(fragment)
    for index in range(0, len(parts), 2):  # even indices are text, odd ones tags
        parts[index] = defuse_text(parts[index])
    return "".join(parts)


def sanitize_html(fragment):
    """Make HTML from the Markdown API safe and tidy for a pull request body."""
    fragment = HEADING_ANCHOR.sub("", fragment)
    fragment = HEADING_WRAPPER.sub(r"\1", fragment)
    fragment = SVG.sub("", fragment)
    fragment = NOISY_ATTRIBUTES.sub("", fragment)
    fragment = ISSUE_LINK.sub(r'href="https://redirect.github.com/\1"', fragment)
    return defuse_html(fragment).strip()


def inline_html(text, repo):
    """Render a commit subject the way Dependabot does: escaped, code spans and issue links."""
    text = html.escape(text, quote=False)
    text = re.sub(r"`([^`]+)`", r"<code>\1</code>", text)
    text = defuse_text(text)
    return re.sub(
        "#" + ZWSP + r"(\d+)",
        lambda m: f'<a href="https://redirect.github.com/{repo}/issues/{m.group(1)}">#{m.group(1)}</a>',
        text,
    )


def truncate_markdown(markdown, limit):
    """Cut markdown at a line break and close an open code fence."""
    if len(markdown) <= limit:
        return markdown, False
    cut = markdown[:limit]
    if "\n" in cut:
        cut = cut[: cut.rindex("\n")]
    if len(re.findall(r"^\s*(```|~~~)", cut, re.MULTILINE)) % 2:
        cut += "\n```"
    return cut, True


def render_limited(api, markdown, repo, budget):
    """Render markdown so that the HTML stays within budget characters."""
    limit = budget
    while limit > 200:
        source, truncated = truncate_markdown(markdown, limit)
        rendered = sanitize_html(api.render(source, repo))
        if len(rendered) <= budget:
            return rendered, truncated
        limit //= 2
    return "", True


# --- sections ---------------------------------------------------------------


def details(summary, source_url, source_text, content, truncated):
    lines = [
        "<details>",
        f"<summary>{summary}</summary>",
        f'<p><em>Sourced from <a href="{source_url}">{html.escape(source_text)}</a>.</em></p>',
        "<blockquote>",
        content,
        "</blockquote>",
    ]
    if truncated:
        lines.append("<p>... (truncated)</p>")
    lines.append("</details>")
    return "\n".join(lines)


def releases_between(api, repo, old, new):
    """Published releases newer than old up to and including new, newest first."""
    releases = api.get(f"/repos/{repo}/releases?per_page=100") or []
    releases = [r for r in releases if not r.get("draft") and not r.get("prerelease")]
    tags = [r.get("tag_name") for r in releases]
    if new not in tags:
        return []
    start = tags.index(new)
    end = tags.index(old) if old in tags else -1
    if end <= start:
        return [releases[start]]
    return releases[start:end]


def tag_message(api, repo, tag):
    """The message of an annotated tag, without its signature."""
    ref = api.get(f"/repos/{repo}/git/ref/tags/{quote(tag)}")
    if not ref or ref.get("object", {}).get("type") != "tag":
        return ""
    tag_object = api.get(f"/repos/{repo}/git/tags/{ref['object']['sha']}") or {}
    message = tag_object.get("message") or ""
    return re.split(r"-----BEGIN [A-Z ]*SIGNATURE-----", message)[0].strip()


def release_notes_section(api, repo, name, old, new):
    releases = releases_between(api, repo, old, new)
    source_url = f"https://github.com/{repo}/releases"
    source_text = f"{name}'s releases"
    if not releases:
        # No GitHub release: use the message of an annotated tag instead.
        message = tag_message(api, repo, new)
        if not message or message == new:
            return None
        releases = [{"name": new, "tag_name": new, "body": message}]
        source_url = f"https://github.com/{repo}/releases/tag/{quote(new)}"
        source_text = f"{name}'s tag {new}"

    shown = releases[:MAX_RELEASES]
    parts, budget, truncated = [], RELEASE_NOTES_BUDGET, len(releases) > len(shown)
    for index, release in enumerate(shown):
        title = (release.get("name") or "").strip() or release.get("tag_name") or ""
        heading = f"<h2>{defuse_text(html.escape(' '.join(title.split())))}</h2>"
        body = (release.get("body") or "").strip()
        budget -= len(heading)
        rendered, cut = render_limited(api, body, repo, budget) if body else ("", False)
        parts.append(heading)
        if rendered:
            parts.append(rendered)
        budget -= len(rendered)
        if cut or (budget < 500 and index < len(shown) - 1):
            truncated = True
            break
    return details("Release notes", source_url, source_text, "\n".join(parts), truncated)


def version_line(version):
    """Matches a changelog line that starts the entry of the given version.

    That is a Markdown heading naming the version ("## [1.2.3] - 2024-01-01",
    "# sofia-sip v1.2.3") or a line starting with it ("1.2.3 (2024-01-01)",
    "Version 1.2.3", "v1.2.3:").
    """
    number = re.escape(version[1:] if version[:1] in "vV" else version)
    tail = r"\[?[vV]?" + number + r"(?![\w.+-])"
    return re.compile(
        r"^\s{0,3}(?:#{1,6}\s+(?:.*?[\s(])?|(?:release|version)\s+)?" + tail,
        re.IGNORECASE,
    )


def changelog_section(api, repo, name, old, new):
    listing = api.get(f"/repos/{repo}/contents?ref={quote(new)}") or []
    files = [f for f in listing if f.get("type") == "file" and CHANGELOG_NAMES.match(f.get("name", ""))]
    if not files:
        return None
    entry = sorted(files, key=lambda f: (not f["name"].lower().startswith("changelog"), f["name"]))[0]
    blob = api.get(f"/repos/{repo}/contents/{quote(entry['name'])}?ref={quote(new)}")
    if not blob or blob.get("encoding") != "base64":
        return None
    lines = base64.b64decode(blob["content"]).decode("utf-8", errors="replace").splitlines()

    new_line, old_line = version_line(new), version_line(old)
    start = next((i for i, line in enumerate(lines) if new_line.match(line)), None)
    if start is None:
        return None
    end = next((i for i in range(start + 1, len(lines)) if old_line.match(lines[i])), len(lines))
    excerpt = "\n".join(lines[start:end]).strip()
    if not entry["name"].lower().endswith((".md", ".markdown")):
        excerpt = "```\n" + excerpt.replace("```", "'''") + "\n```"
    rendered, truncated = render_limited(api, excerpt, repo, CHANGELOG_BUDGET)
    if not rendered:
        return None
    source_url = f"https://github.com/{repo}/blob/{quote(new)}/{quote(entry['name'])}"
    return details("Changelog", source_url, f"{name}'s changelog", rendered, truncated or end == len(lines))


def commits_section(api, repo, old, new):
    comparison = api.get(f"/repos/{repo}/compare/{quote(old)}...{quote(new)}")
    if not comparison:
        return None
    commits = list(reversed(comparison.get("commits") or []))  # newest first
    compare_url = f"https://github.com/{repo}/compare/{quote(old)}...{quote(new)}"
    lines = ["<details>", "<summary>Commits</summary>", "<ul>"]
    for commit in commits[:MAX_COMMITS]:
        sha = commit["sha"]
        subject = (commit.get("commit", {}).get("message") or "").split("\n", 1)[0]
        lines.append(
            f'<li><a href="https://github.com/{repo}/commit/{sha}"><code>{sha[:7]}</code></a> '
            f"{inline_html(subject, repo)}</li>"
        )
    if comparison.get("total_commits", len(commits)) > MAX_COMMITS:
        lines.append(f'<li>Additional commits viewable in <a href="{compare_url}">compare view</a></li>')
    else:
        lines.append(f'<li>See full diff in <a href="{compare_url}">compare view</a></li>')
    lines += ["</ul>", "</details>"]
    return "\n".join(lines)


def main():
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    repository = os.environ["REPOSITORY"].rstrip("/")
    if repository.endswith(".git"):
        repository = repository[:-4]
    match = re.fullmatch(r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)", repository)
    if not match:
        sys.exit("::error::'repository' must look like https://github.com/<owner>/<repo>")
    repo = match.group(1)
    name = os.environ["DEP_NAME"]
    old, new = os.environ["LOCAL_VERSION"], os.environ["UPSTREAM_VERSION"]
    api = Api(os.environ.get("GH_TOKEN", ""))

    header = f"Bumps [{name}](https://github.com/{repo}) from {old} to {new}."
    sections = []
    for title, build in (
        ("release notes", lambda: release_notes_section(api, repo, name, old, new)),
        ("changelog", lambda: changelog_section(api, repo, name, old, new)),
        ("commits", lambda: commits_section(api, repo, old, new)),
    ):
        try:
            section = build()
        except Exception as error:  # a missing section must not fail the update
            warn(f"Could not add the {title} to the pull request: {error}")
            continue
        if section:
            sections.append(section)

    # Drop sections from the largest down until the body fits.
    def too_long(text):
        return len(text) > MAX_BODY or len(text.encode("utf-8")) > MAX_BODY_BYTES

    while sections and too_long("\n".join([header, *sections, "<br />"])):
        sections.remove(max(sections, key=len))
    body = "\n".join([header, *sections, "<br />"]) + "\n"

    with open(sys.argv[1], "w", encoding="utf-8") as output:
        output.write(body)
    print(body)


if __name__ == "__main__":
    main()
