"""Yomitan v3 structured-content renderer (plain-text summary and sanitized HTML)."""

from __future__ import annotations

import html
import re
from typing import Any

# Allowed HTML tags in Yomitan v3 structured content nodes
_EMPTY_TAGS = frozenset({"br"})
_GENERIC_TAGS = frozenset({
    "ruby",
    "rt",
    "rp",
    "table",
    "thead",
    "tbody",
    "tfoot",
    "tr",
})
_TABLE_CELL_TAGS = frozenset({"td", "th"})
_STYLED_CONTAINER_TAGS = frozenset({
    "span",
    "div",
    "ol",
    "ul",
    "li",
    "details",
    "summary",
})
_BLOCK_TEXT_TAGS = frozenset({"div", "li", "tr", "summary", "details", "table"})

# Supported camelCase CSS style keys for v3 structured content (sorted alphabetically)
_ALLOWED_STYLE_KEYS: frozenset[str] = frozenset({
    "background",
    "backgroundColor",
    "borderColor",
    "borderRadius",
    "borderStyle",
    "borderWidth",
    "clipPath",
    "color",
    "cursor",
    "fontSize",
    "fontStyle",
    "fontWeight",
    "listStyleType",
    "margin",
    "marginBottom",
    "marginLeft",
    "marginRight",
    "marginTop",
    "padding",
    "paddingBottom",
    "paddingLeft",
    "paddingRight",
    "paddingTop",
    "textAlign",
    "textDecorationColor",
    "textDecorationLine",
    "textDecorationStyle",
    "textEmphasis",
    "textShadow",
    "verticalAlign",
    "whiteSpace",
    "wordBreak",
})

_NUMERIC_MARGIN_KEYS = frozenset({
    "marginBottom",
    "marginLeft",
    "marginRight",
    "marginTop",
})

_SAFE_DATA_KEY_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_UNSAFE_CSS_RE = re.compile(
    r"(?:url\s*\(|expression\s*\(|javascript:|@import|[;<>\"'\\])",
    re.IGNORECASE,
)
_SAFE_LANG_RE = re.compile(r"^[a-zA-Z0-9-]+$")
_MULTI_SPACE_RE = re.compile(r"[ \t]+")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")


def _camel_to_kebab(name: str) -> str:
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1-\2", name)
    s = _SAFE_DATA_KEY_RE.sub("-", s).strip("-").lower()
    return s


_STYLE_PROP_MAP: dict[str, str] = {
    key: _camel_to_kebab(key) for key in sorted(_ALLOWED_STYLE_KEYS)
}


def _sanitize_css_value(value: str) -> str:
    v = value.strip()
    if not v or _UNSAFE_CSS_RE.search(v):
        return ""
    return v


def _build_style_attr(style_obj: Any) -> str:
    if not isinstance(style_obj, dict):
        return ""
    decls: list[str] = []
    for key, val in style_obj.items():
        css_prop = _STYLE_PROP_MAP.get(key)
        if not css_prop:
            continue
        if key == "textDecorationLine" and isinstance(val, list):
            parts = [str(x).strip() for x in val if isinstance(x, str)]
            raw_val = " ".join(parts)
        elif key in _NUMERIC_MARGIN_KEYS and isinstance(val, (int, float)):
            raw_val = f"{val}em"
        elif isinstance(val, str):
            raw_val = val
        else:
            continue
        safe_val = _sanitize_css_value(raw_val)
        if safe_val:
            decls.append(f"{css_prop}: {safe_val}")
    return "; ".join(decls)


def _build_data_attrs(data_obj: Any) -> str:
    if not isinstance(data_obj, dict):
        return ""
    attrs: list[str] = []
    for key, val in data_obj.items():
        if not isinstance(key, str) or not isinstance(val, str):
            continue
        kebab = _camel_to_kebab(key)
        if not kebab:
            continue
        attrs.append(f'data-sc-{kebab}="{html.escape(val, quote=True)}"')
    return " ".join(attrs)


def render_structured_content_html(node: Any) -> str:
    """Render a Yomitan v3 structuredContent node into sanitized HTML."""
    if node is None:
        return ""
    if isinstance(node, str):
        return html.escape(node).replace("\n", "<br>")
    if isinstance(node, list):
        return "".join(render_structured_content_html(child) for child in node)
    if not isinstance(node, dict):
        return html.escape(str(node))

    tag = node.get("tag")
    if not isinstance(tag, str):
        return ""

    if tag in _EMPTY_TAGS:
        data_attr = _build_data_attrs(node.get("data"))
        return f"<br {data_attr}>" if data_attr else "<br>"

    if tag == "img":
        path = node.get("path") if isinstance(node.get("path"), str) else ""
        alt = node.get("alt") if isinstance(node.get("alt"), str) else ""
        desc = node.get("description") if isinstance(node.get("description"), str) else ""
        title = node.get("title") if isinstance(node.get("title"), str) else desc
        label = alt or desc
        attrs = ['class="yomitan-sc-img"']
        if path:
            attrs.append(f'data-path="{html.escape(path, quote=True)}"')
        if title:
            attrs.append(f'title="{html.escape(title, quote=True)}"')
        data_attr = _build_data_attrs(node.get("data"))
        if data_attr:
            attrs.append(data_attr)
        return f"<span {' '.join(attrs)}>{html.escape(label)}</span>"

    if tag == "a":
        href = node.get("href") if isinstance(node.get("href"), str) else ""
        inner = render_structured_content_html(node.get("content"))
        attrs = ['class="gloss-link"']
        lang = node.get("lang")
        if isinstance(lang, str) and _SAFE_LANG_RE.match(lang):
            attrs.append(f'lang="{lang}"')
        if href.startswith(("http://", "https://")):
            attrs.append(f'href="{html.escape(href, quote=True)}"')
            attrs.append('target="_blank" rel="noreferrer noopener"')
        elif href.startswith("?"):
            attrs.append(f'data-href="{html.escape(href, quote=True)}"')
        return f"<a {' '.join(attrs)}>{inner}</a>"

    is_generic = tag in _GENERIC_TAGS
    is_cell = tag in _TABLE_CELL_TAGS
    is_styled = tag in _STYLED_CONTAINER_TAGS
    if not (is_generic or is_cell or is_styled):
        # Unknown/disallowed tag: safely render only its child content
        return render_structured_content_html(node.get("content"))

    attrs_list: list[str] = []
    data_attr = _build_data_attrs(node.get("data"))
    if data_attr:
        attrs_list.append(data_attr)

    lang = node.get("lang")
    if isinstance(lang, str) and _SAFE_LANG_RE.match(lang):
        attrs_list.append(f'lang="{lang}"')

    if is_cell:
        col_span = node.get("colSpan")
        row_span = node.get("rowSpan")
        if isinstance(col_span, int) and col_span >= 1:
            attrs_list.append(f'colspan="{col_span}"')
        if isinstance(row_span, int) and row_span >= 1:
            attrs_list.append(f'rowspan="{row_span}"')

    if is_cell or is_styled:
        style_str = _build_style_attr(node.get("style"))
        if style_str:
            attrs_list.append(f'style="{html.escape(style_str, quote=True)}"')

    if is_styled:
        title = node.get("title")
        if isinstance(title, str) and title:
            attrs_list.append(f'title="{html.escape(title, quote=True)}"')
        if tag == "details" and node.get("open") is True:
            attrs_list.append("open")

    inner = render_structured_content_html(node.get("content"))
    attr_text = f" {' '.join(attrs_list)}" if attrs_list else ""
    return f"<{tag}{attr_text}>{inner}</{tag}>"


def _extract_plain_text_parts(node: Any, out: list[str]) -> None:
    if node is None:
        return
    if isinstance(node, str):
        out.append(node)
        return
    if isinstance(node, list):
        for child in node:
            _extract_plain_text_parts(child, out)
        return
    if not isinstance(node, dict):
        out.append(str(node))
        return

    tag = node.get("tag")
    if tag == "br":
        out.append("\n")
        return
    if tag in ("rt", "rp"):
        # Omit ruby annotations from plain-text summaries so words remain readable
        return
    if tag == "img":
        alt = node.get("alt")
        desc = node.get("description")
        if isinstance(alt, str) and alt:
            out.append(alt)
        elif isinstance(desc, str) and desc:
            out.append(desc)
        return

    if tag in _BLOCK_TEXT_TAGS and out and not out[-1].endswith("\n"):
        out.append("\n")

    _extract_plain_text_parts(node.get("content"), out)

    if tag in _BLOCK_TEXT_TAGS and out and not out[-1].endswith("\n"):
        out.append("\n")
    elif tag in ("td", "th"):
        out.append("\t")


def render_structured_content_text(node: Any) -> str:
    """Render a Yomitan v3 structuredContent node into clean plain text."""
    parts: list[str] = []
    _extract_plain_text_parts(node, parts)
    raw = "".join(parts)
    lines = [_MULTI_SPACE_RE.sub(" ", line).strip() for line in raw.splitlines()]
    cleaned = "\n".join(line for line in lines if line)
    return _MULTI_NEWLINE_RE.sub("\n\n", cleaned).strip()


def render_glossary_item(item: Any) -> tuple[str, str]:
    """Render a single Yomitan term glossary item into (plain_text, safe_html)."""
    if isinstance(item, str):
        text = item.strip()
        return text, html.escape(item).replace("\n", "<br>")

    if isinstance(item, dict):
        item_type = item.get("type")
        if item_type == "text":
            raw = item.get("text", "")
            raw_str = raw if isinstance(raw, str) else str(raw)
            return raw_str.strip(), html.escape(raw_str).replace("\n", "<br>")
        if item_type == "structured-content":
            content = item.get("content")
            plain = render_structured_content_text(content)
            rendered_html = (
                f'<span class="structured-content">'
                f"{render_structured_content_html(content)}"
                f"</span>"
            )
            return plain, rendered_html
        if item_type == "image":
            desc = item.get("description") if isinstance(item.get("description"), str) else ""
            alt = item.get("alt") if isinstance(item.get("alt"), str) else ""
            path = item.get("path") if isinstance(item.get("path"), str) else ""
            plain = (desc or alt).strip()
            label = html.escape(desc or alt or path)
            rendered_html = (
                f'<span class="yomitan-image" data-path="{html.escape(path, quote=True)}">'
                f"{label}</span>"
            )
            return plain, rendered_html

    if isinstance(item, list) and len(item) == 2 and isinstance(item[0], str):
        # Yomitan v3 deinflection reference item: [uninflected_term, [rules...]]
        base = item[0]
        rules = item[1] if isinstance(item[1], list) else []
        rule_str = ", ".join(str(r) for r in rules)
        plain = f"{base} ({rule_str})" if rule_str else base
        return plain, html.escape(plain)

    fallback = str(item)
    return fallback.strip(), html.escape(fallback)


def render_glossary(glossary_items: list[Any]) -> tuple[list[str], str]:
    """Render a term's glossary list into (plain_text_list, combined_html)."""
    plain_list: list[str] = []
    html_items: list[str] = []

    for item in glossary_items:
        plain, item_html = render_glossary_item(item)
        if plain:
            plain_list.append(plain)
        if item_html:
            html_items.append(item_html)

    if not html_items:
        return plain_list, ""
    if len(html_items) == 1:
        return plain_list, html_items[0]
    combined = "<ul>" + "".join(f"<li>{h}</li>" for h in html_items) + "</ul>"
    return plain_list, combined
