from scraper.models import Job
from scraper.text import html_to_text


def test_empty_input():
    assert html_to_text("") == ""


def test_strips_tags():
    assert html_to_text("<p>Hello <strong>world</strong></p>") == "Hello world"


def test_unescapes_entities():
    assert html_to_text("<p>Tom &amp; Jerry &gt; cats</p>") == "Tom & Jerry > cats"


def test_block_tags_become_newlines():
    html = "<ul><li>First</li><li>Second</li></ul><p>Para</p>"
    assert html_to_text(html) == "- First\n- Second\n\nPara"


def test_br_becomes_newline():
    assert html_to_text("Line one<br>Line two<br/>Line three") == "Line one\nLine two\nLine three"


def test_collapses_blank_lines():
    html = "<p>First</p><p></p><p></p><p>Second</p>"
    assert html_to_text(html) == "First\n\nSecond"


def test_truncates_at_word_boundary_with_ellipsis():
    text = "word " * 500  # far longer than max_chars
    result = html_to_text(f"<p>{text}</p>", max_chars=20)
    assert len(result) <= 21  # 20 chars + ellipsis char
    assert result.endswith("…")
    assert " " not in result[-2:-1]  # didn't cut mid-word before the ellipsis


def test_no_truncation_when_under_limit():
    result = html_to_text("<p>Short text</p>", max_chars=1500)
    assert result == "Short text"


def test_does_not_truncate_by_default():
    """max_chars defaults to None. It used to default to 1500, which silently
    capped essentially every job description — discarding exactly the
    requirements text downstream consumers parse for skills."""
    body = "word " * 2000
    result = html_to_text(f"<p>{body}</p>")
    assert len(result) > 1500
    assert not result.endswith("…")
    assert result == body.strip()


def test_entity_encoded_html_is_stripped_not_revealed():
    """Greenhouse sends its HTML entity-encoded. Removing tags before decoding
    left every tag in the stored text."""
    encoded = "&lt;p style=&quot;margin:0&quot;&gt;Join R&amp;amp;D&amp;nbsp;now&lt;/p&gt;"
    assert html_to_text(encoded) == "Join R&D now"


def test_keeps_text_that_only_looks_like_markup():
    text = "a < b, <3 years of C++, send to <your name> <jane@x.com>"
    assert html_to_text(text) == text


def test_job_descriptions_are_cleaned_on_construction():
    job = Job(
        id="a:1",
        company="A",
        title="T",
        location="",
        url="u",
        posted_on="",
        source="apple",
        description="<p>Tom &amp; Jerry</p>",
    )
    assert job.description == "Tom & Jerry"
