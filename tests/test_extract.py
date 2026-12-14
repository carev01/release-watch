from pathlib import Path

from release_watch.watch.extract import (
    body_hash,
    extract_markdown,
    html_to_markdown,
    normalize,
    punct_insensitive,
    strip_furniture,
)

PAGES = Path(__file__).parent / "fixtures" / "pages"
URL = "https://x.com/rn"


def test_selector_extracts_only_that_node():
    html = '<nav>Menu stuff</nav><div id="c"><h2>2026-10-01</h2><p>A</p></div>'
    md = extract_markdown(html, URL, "#c")
    assert md.startswith("## 2026-10-01")
    assert "A" in md and "Menu" not in md


def test_missing_selector_returns_empty():
    assert extract_markdown("<p>x</p>", URL, "#nope") == ""


def test_no_selector_uses_main_content():
    md = extract_markdown((PAGES / "changelog.html").read_text(), URL)
    assert "# October 28, 2026" in md
    assert "Pricing" not in md


def test_html_to_markdown_keeps_lists():
    assert "* one" in html_to_markdown("<ul><li>one</li></ul>") or "- one" in html_to_markdown("<ul><li>one</li></ul>")


def test_normalize_strips_tokens_and_noise():
    a = "## 2026-10-01\n\n![x](https://cdn.x.com/i.png?sig=abc&se=1)\nNew thing.\nLast updated: Oct 3"
    b = "## 2026-10-01\n![x](https://cdn.x.com/i.png?sig=def&se=2)\n\nNew   thing.\nLast updated: Oct 9"
    assert body_hash(a) == body_hash(b)
    assert "sig=" not in normalize(a)


def test_punct_insensitive_ignores_punctuation():
    assert punct_insensitive("Fixed bug.") == punct_insensitive("Fixed  bug")
    assert punct_insensitive("Fixed bug") != punct_insensitive("Fixed bugs")


def test_main_content_preferred_over_trafilatura():
    html = ('<html><body><nav>Menu</nav><div role="main"><h1>Notes</h1><p>' + "Intro text. " * 20 + '</p>'
            '<h3><a name="v5"></a>Device Version 5.7.8 - Jul 23, 2026</h3><p>Fixed it.</p></div>'
            '<footer>Footer</footer></body></html>')
    md = extract_markdown(html, URL)
    assert "Device Version 5.7.8 - Jul 23, 2026" in md and "Fixed it." in md
    assert "Menu" not in md and "Footer" not in md


def test_falls_back_to_body_without_chrome():
    html = ("<html><body><nav>Menu</nav><div><h2>October 1, 2026</h2><p>" + "Text here. " * 40
            + "</p></div><footer>Foot</footer></body></html>")
    md = extract_markdown(html, URL)
    assert md.startswith("## October 1, 2026") and "Menu" not in md and "Foot" not in md


def test_deeply_nested_html_does_not_crash():
    html = "<div>" * 3000 + "<h2>October 1, 2026</h2><p>Deep text.</p>" + "</div>" * 3000
    md = html_to_markdown(html)
    assert "October 1, 2026" in md and "Deep text." in md


def test_more_noise_patterns_ignored():
    base = "## 2026-10-01\n\nNew thing.\n"
    for noise in ("Last Published Date: 10/03/2026", "Updated: Oct 3, 2026", "Published 3 days ago",
                  "1.2K views", "12 out of 15 found this helpful", "Last Uploaded:November 12, 2026 5:01 pm"):
        assert body_hash(base + noise) == body_hash(base), noise


def test_feedback_buttons_and_article_pager_are_page_furniture():
    # AvePoint and Securiti help pages (2026-11-09): a feedback prompt and a Document360 pager under the notes.
    base = "## 1.149\n\n* Fixed the asset discovery metric (PRIV-226273)."
    chrome = ("\n\nWas this article helpful?\n\nYes  No\n\nPrevious article\n\nTroubleshooting for PCS\n\n"
              "Next article\n\nIntegrations API Reference")
    assert body_hash(base + chrome) == body_hash(base)
    assert body_hash(base + "\n\nOn this page\n\nWas this article helpful?\n\nYesNo") == body_hash(base + "\n\nOn this page")
    html = f"<main><h2>1.149</h2><ul><li>{'Fixed the asset discovery metric. ' * 8}</li></ul>" \
           "<p>Was this article helpful?</p><p>Yes No</p><p>Previous article</p><p>Troubleshooting for PCS</p>" \
           "<p>Next article</p><p>Integrations API Reference</p></main>"
    md = extract_markdown(html, URL)
    assert "Fixed the asset" in md and "helpful" not in md and "Previous article" not in md and "PCS" not in md


def test_a_line_that_only_mentions_the_next_article_is_kept():
    text = "## 1.149\n\n* The Next article button now opens in a new tab."
    assert "next article button" in normalize(text)


def test_signed_image_link_with_spaces_in_the_name_ignores_its_token():
    # Securiti's Document360 screenshots: "Screenshot ... PM.png?sv=...&st=<now>&sig=<new each visit>".
    link = "![Form](https://cdn.us.document360.io/x/Screenshot 2026-09-15 at 4.01.00 PM.png?st=2026-11-{}T02%3A22&sig={})"
    assert body_hash("## 1.151\n\n" + link.format("06", "abc")) == body_hash("## 1.151\n\n" + link.format("09", "xyz"))
    assert "4.01.00 pm.png" in normalize(link.format("06", "abc"))


def test_signed_image_link_with_parentheses_in_the_name_ignores_its_token():
    # Securiti (2026-12-14): "updatedlayout(1).png?...&sig=..." stopped the query rule at the ")", so every read
    # hashed differently and no change on the page could be confirmed.
    link = "![Layout](https://cdn.us.document360.io/x/Images/settings_updatedlayout(1).png?st=2026-12-{}T17%3A11&sig={})"
    bare = "See https://cdn.us.document360.io/x/Images/profiles(1).png?st=2026-12-{}T17&sig={} for more."
    for text in (link, bare):
        assert body_hash("## 1.154\n\n" + text.format("14", "abc")) == body_hash("## 1.154\n\n" + text.format("21", "xyz"))
    assert "settings_updatedlayout(1).png" in normalize(link.format("14", "abc"))
    assert "for more" in normalize(bare.format("14", "abc"))


def test_renumbered_in_page_anchors_are_not_a_change():
    # Docusaurus (Kasten, Portworx) numbers section anchors in page order; a release added on top renumbers them all.
    old = '## 8.0.11\n\n### Bug Fixes[​](#bug-fixes-26 "Direct link to Bug Fixes")\n\n* Fixed restore.'
    new = '## 8.0.11\n\n### Bug Fixes[​](#bug-fixes-27 "Direct link to Bug Fixes")\n\n* Fixed restore.'
    assert body_hash(old) == body_hash(new)
    assert body_hash(old) != body_hash(old.replace("restore", "backup"))


def test_on_this_page_contents_are_furniture():
    # Kasten's "On this page" list lands under the oldest entry and grows with every release.
    entry = "## 2.5.4\n\n* Fixed restore. See [Known Issues](#known-issues) first."
    toc = "\n\n* [9.0.11](#9011)\n* [9.0.10](#9010)\n  + [Upgrade Notes](#upgrade-notes)"
    assert body_hash(entry + toc) == body_hash(entry)
    assert strip_furniture(entry + toc) == entry
