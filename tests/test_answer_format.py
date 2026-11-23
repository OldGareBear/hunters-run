"""Hunter's answers rendered from the Markdown a model writes. Every answer here is made up."""

from __future__ import annotations

from app.answer_format import render


def test_paragraphs_lists_and_bold():
    text = (
        "The documents don't say.\n\n"
        "- **What points to the HOA:** it keeps the common areas[1].\n"
        "- **What points to you:** you keep your lot[2].\n\n"
        "Ask management."
    )
    assert str(render(text)) == (
        "<p>The documents don&#39;t say.</p>"
        "<ul><li><strong>What points to the HOA:</strong> it keeps the common areas[1].</li>"
        "<li><strong>What points to you:</strong> you keep your lot[2].</li></ul>"
        "<p>Ask management.</p>"
    )


def test_a_list_right_after_a_line_and_a_numbered_list():
    html = str(render("Two steps:\n1. Fill in the form\n2. Wait for *approval*\nThat's it."))
    assert html == (
        "<p>Two steps:</p><ol><li>Fill in the form</li>"
        "<li>Wait for <em>approval</em> That&#39;s it.</li></ol>"
    )
    assert 'start="3"' in str(render("3. Third\n4. Fourth"))


def test_headings_become_bold_lines_and_rules_disappear():
    assert str(render("## Fences\n---\nNeed approval.")) == (
        "<p><strong>Fences</strong></p><p>Need approval.</p>"
    )


def test_html_and_links_stay_text():
    html = str(render("<script>alert(1)</script> [click](https://example.com) **<b>x</b>**"))
    assert "<script>" not in html and "<b>" not in html and "<a" not in html
    assert "&lt;script&gt;" in html and "[click](https://example.com)" in html
    assert "<strong>&lt;b&gt;x&lt;/b&gt;</strong>" in html


def test_an_answer_cut_short_leaves_no_stray_marks():
    html = str(render("- **Foundation c\n\n(The answer was cut short.)"))
    assert "**" not in html and html.startswith("<ul><li>Foundation c</li></ul>")


def test_ordinary_asterisks_and_lines_stay_as_they_are():
    assert str(render("A 5 * 3 ft shed\nis fine")) == "<p>A 5 * 3 ft shed<br>is fine</p>"
