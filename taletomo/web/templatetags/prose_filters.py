import re
from django import template
from django.utils.html import escape
from django.utils.safestring import mark_safe

register = template.Library()

_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_ITALIC_RE = re.compile(r"(?<!\*)\*([^*\n]+?)\*(?!\*)")


@register.filter(name="render_inline_md")
def render_inline_md(value: str) -> str:
    """Safely render basic Markdown bold (**text**) and italics (*text*) as HTML."""
    if not value:
        return ""
    safe = escape(str(value))
    safe = _BOLD_RE.sub(r"<strong>\1</strong>", safe)
    safe = _ITALIC_RE.sub(r"<em>\1</em>", safe)
    return mark_safe(safe)
