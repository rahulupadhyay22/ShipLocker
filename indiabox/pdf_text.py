"""Safe text for reportlab Paragraphs.

reportlab's Paragraph parses an HTML-like markup (<b>, <font>, <img src=...>).
Anything not written by us -- customer names, addresses, emails, even
admin-entered company details -- must be escaped before it goes into a
Paragraph, or:
- <img src="http://..."> makes the server fetch that URL (SSRF), and
- unbalanced/unknown markup raises, so the invoice/declaration PDF is
  silently never generated.
Table cells given plain strings are drawn as text and need no escaping.
"""
from xml.sax.saxutils import escape


def pdf_text(value, multiline=False):
    text = escape('' if value is None else str(value))
    if multiline:
        text = text.replace('\r\n', '\n').replace('\n', '<br/>')
    return text
