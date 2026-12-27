"""Turn the raw text of a job posting (HTML, encoded HTML or plain) into clean plain text.

Standard library only. The same file lives in both repositories and must stay identical:
jobby `utils/posting_clean.py` and jobby-scraper `scraper/posting_clean.py`.
`jobby/shared/postingClean.ts` is the TypeScript twin; both run the same cases from
jobby's `tests/fixtures/posting_clean.json`.

Output: one line per line of text, a blank line between paragraphs, "- " before list items.
Only known HTML tag names are removed, so "a < b", "<3 years" and "<your name>" survive.
Cleaning clean text changes nothing.
"""

from __future__ import annotations

import json
import re
from html import unescape
from html.entities import html5

_MAX_ROUNDS = 5

# Marks placed where a tag was, turned into newlines at the very end.
_LINE = "\x01"
_ITEM = "\x02"
_PARA = "\x03"
_ITEM_END = "\x04"

# Anything that might need work. Text without a match is returned as it is.
_DIRTY_RE = re.compile(
    "[<&{\x00-\x09\x0b-\x1f\x7f-\xa0\xad\u1680\u2000-\u200b\u2028\u2029\u202f\u205f\u3000\ufeff]"
    "|  |\n\n\n| \n|\n |^\\s|\\s\\Z"
)

_NAMES = (
    "a|abbr|acronym|address|article|aside|b|big|blockquote|body|br|button|caption|center|cite|code|col|colgroup|"
    "dd|del|details|dfn|div|dl|dt|em|fieldset|figcaption|figure|font|footer|form|h[1-6]|head|header|hr|html|i|"
    "iframe|img|input|ins|kbd|label|legend|li|link|main|mark|meta|nav|nobr|noscript|ol|option|p|pre|q|s|samp|"
    "section|select|small|source|span|strike|strong|style|script|sub|summary|sup|svg|table|tbody|td|template|"
    "textarea|tfoot|th|thead|title|tr|tt|u|ul|var|video|wbr|path|g|(?:o|w|v|m|st1):[a-z0-9]+"
)
_ATTRS = r"""(?:(?:[^<>"']|"[^"<]*"|'[^'<]*')*|[^<>]*)"""
_TAG_RE = re.compile(rf"<(/?)({_NAMES})(?=[\s/>]){_ATTRS}>", re.IGNORECASE)
# A tag cut off at the very end of a text that was truncated.
_CUT_TAG_RE = re.compile(rf"</?(?:{_NAMES})(?=\s)[^<>]*=[^<>]*\Z", re.IGNORECASE)
_HIDDEN_RE = re.compile(
    r"<(script|style|svg|template|noscript|head|iframe)\b[^<>]*(?<!/)>.*?</\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_DECLARATION_RE = re.compile(r"<![A-Za-z\[][^<>]*>|<\?xml[^<>]*>")
# An innermost block element. A newline inside one is only HTML source wrapping; a newline
# outside (plain text joined to HTML, as some boards send it) is meant.
_WRAPPED_RE = re.compile(
    r"<(p|li|div|h[1-6]|td|blockquote)(?=[\s/>])[^<>]*>(?:(?!<(?:p|li|div|ul|ol)(?=[\s/>]))[\s\S])*?</\1\s*>",
    re.IGNORECASE,
)
_BR_RE = re.compile(rf"<br(?=[\s/>]){_ATTRS}>[ \t\r]*\n?", re.IGNORECASE)
_ENTITY_RE = re.compile(r"&(#[0-9]{1,8}|#[xX][0-9a-fA-F]{1,8}|[A-Za-z][A-Za-z0-9]{1,31});")

# A stylesheet rule that ended up as text: selectors, then only "property: value" pairs in braces.
_CSS_BLOCK_RE = re.compile(r"\{([^{}]{0,3000})\}")
_CSS_COMMENT_RE = re.compile(r"/\*[^*{}]*\*/")
_CSS_QUOTED_RE = re.compile(r""""[^"\n]*"|'[^'\n]*'""")
_CSS_PAIR_RE = re.compile(r"\s*-{0,2}[A-Za-z][\w-]*\s*:.*", re.DOTALL)
_CSS_PROPERTY_RE = re.compile(
    r"(?:^|;)\s*(?:font|margin|padding|color|line-height|mso-|text-|background|border|width|display|height|max-|min-|position|clear)[\w-]*\s*:",
    re.IGNORECASE,
)
_SELECTOR_RE = re.compile(
    r"(?:(?:p|li|div|span|table|tr|td|th|ul|ol|a|body|html|strong|em|font|img|h[1-6])(?:[.#:][\w-]+)*"
    r"|[.#@][\w-]+(?:[.#:][\w-]+)*|[\w-]+(?:[.#][\w-]+)+(?::[\w-]+)*|[>+~])"
)
_WORD_RE = re.compile(r"[^\s,]+")

_SPACES_RE = re.compile("[\t\x0b\x0c\xa0\u1680\u2000-\u200a\u202f\u205f\u3000]")
_INVISIBLE_RE = re.compile("[\x00\x05-\x08\x0e-\x1f\x7f-\x84\x86-\x9f\xad\u200b\ufeff]")
_NEWLINE_RE = re.compile("\r\n?|[\u2028\u2029\x85]")
# UTF-8 that was read as Latin-1 ("we\u00e2\x80\x99re" for "we\u2019re"). The pair below never occurs otherwise.
_MOJIBAKE_SIGN = "\u00e2\x80"
_MOJIBAKE_RE = re.compile("[\xc2-\xf4][\x80-\xbf]{1,3}")
_ITEM_RE = re.compile(f"{_ITEM}[ \n{_LINE}{_PARA}]*(?:[•·▪◦‣●*–-][ \n{_LINE}{_PARA}]+|[•▪◦‣●] *)?")
_EMPTY_ITEM_RE = re.compile(f"{_ITEM}[ \n{_LINE}{_PARA}]*{_ITEM_END}")
_BREAK_RE = re.compile(f"[ \n]*[{_LINE}{_PARA}][ \n{_LINE}{_PARA}]*")
_LIST_GAP_RE = re.compile(r"^(- .*)\n\n+(?=- )", re.MULTILINE)


def clean_posting_text(text: str) -> str:
    """The posting as clean plain text. Safe to call again on its own result."""
    if not text or not _DIRTY_RE.search(text) or _is_json(text):
        return text or ""

    if _MOJIBAKE_SIGN in text:
        text = _MOJIBAKE_RE.sub(_repair_bytes, text)
    text = _INVISIBLE_RE.sub("", _NEWLINE_RE.sub("\n", text).replace(_LINE, ""))
    text = text.replace(_ITEM, "").replace(_PARA, "").replace(_ITEM_END, "")
    had_items = False
    for _ in range(_MAX_ROUNDS):
        before = text
        text = _strip_markup(text)
        had_items = had_items or _ITEM in text
        text = _ENTITY_RE.sub(_decode_entity, text)
        text = _INVISIBLE_RE.sub("", _NEWLINE_RE.sub("\n", text))
        if text == before:
            break

    if "{" in text:
        text = _drop_stylesheet(text)
    text = re.sub(" {2,}", " ", _SPACES_RE.sub(" ", text))
    # Short whitespace runs keep the patterns below fast on any input.
    text = re.sub("\n{3,}", "\n\n", re.sub(" ?\n ?", "\n", text))
    text = _EMPTY_ITEM_RE.sub(_LINE, text).replace(_ITEM_END, _LINE)
    text = _ITEM_RE.sub(f"{_LINE}- ", text)
    text = _BREAK_RE.sub(_newlines, text)
    text = "\n".join(line.strip() for line in text.split("\n"))
    if had_items:
        text = _LIST_GAP_RE.sub(r"\1\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _is_json(text: str) -> bool:
    """Some sources store a JSON record in place of the text. Leave those alone."""
    if not text.lstrip().startswith(("{", "[")):
        return False
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def _repair_bytes(match: re.Match[str]) -> str:
    try:
        return match.group(0).encode("latin-1").decode("utf-8")
    except UnicodeDecodeError:
        return match.group(0)


def _drop_stylesheet(text: str) -> str:
    kept: list[str] = []
    end = 0
    for block in _CSS_BLOCK_RE.finditer(text):
        # A ";" inside a quoted value does not end it.
        body = _CSS_QUOTED_RE.sub('""', _CSS_COMMENT_RE.sub(" ", block.group(1)))
        pairs = [pair for pair in body.split(";") if pair.strip()]
        if not _CSS_PROPERTY_RE.search(body) or not all(map(_CSS_PAIR_RE.fullmatch, pairs)):
            continue
        # Walk back from the brace over everything that reads as a selector.
        floor = max(end, block.start() - 300)
        start = -1
        for word in reversed(list(_WORD_RE.finditer(text, floor, block.start()))):
            if not _SELECTOR_RE.fullmatch(word.group(0)):
                break
            start = word.start()
        if start < 0:
            continue
        kept.append(text[end:start])
        kept.append("\n")
        end = block.end()
    kept.append(text[end:])
    return "".join(kept)


def _decode_entity(match: re.Match[str]) -> str:
    # Only "&name;" with its semicolon: "?a=1&region=2" must not become "®ion".
    name = match.group(1)
    if name.startswith("#") or f"{name};" in html5:
        return unescape(match.group(0))
    return match.group(0)


def _strip_markup(text: str) -> str:
    if "<" not in text:
        return text
    if "-->" in text:
        text = _COMMENT_RE.sub(" ", text)
    text = _DECLARATION_RE.sub(" ", text)
    if "</" in text:
        text = _HIDDEN_RE.sub(_PARA, text)
    if not _TAG_RE.search(text):
        return text
    text = _CUT_TAG_RE.sub("", text)
    text = _BR_RE.sub(_LINE, text)
    text = _WRAPPED_RE.sub(_unwrap, text)
    return _TAG_RE.sub(_replace_tag, text)


def _unwrap(match: re.Match[str]) -> str:
    return match.group(0).replace("\n", " ")


def _replace_tag(match: re.Match[str]) -> str:
    closing = match.group(1) == "/"
    name = match.group(2).lower()
    if name == "li":
        return _ITEM_END if closing else _LINE + _ITEM
    if re.fullmatch(r"h[1-6]", name):
        return _LINE if closing else _PARA
    if name in ("p", "ul", "ol", "dl", "table", "blockquote", "pre", "hr"):
        return _PARA
    if name in ("br", "div", "tr", "section", "article", "header", "footer", "dt", "dd", "caption"):
        return _LINE
    if name in ("td", "th", "img"):
        return " "
    return ""


def _newlines(match: re.Match[str]) -> str:
    run = match.group(0)
    return "\n\n" if _PARA in run or run.count(_LINE) + run.count("\n") > 1 else "\n"
