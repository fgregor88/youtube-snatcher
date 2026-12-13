"""Turn a YouTube description into safe HTML: clickable links and timestamps that seek the player."""

import re

from markupsafe import Markup, escape

# A link, or a timestamp such as 3:15 or 1:02:30 (not part of a longer number like 12:30:45:10).
_TOKEN = re.compile(
    r"(?P<url>\bhttps?://[^\s<>\"']+|\bwww\.[^\s<>\"']+)"
    r"|(?<![\d:])(?P<ts>(?:(?P<h>\d{1,2}):)?(?P<m>\d{1,2}):(?P<s>[0-5]\d))(?![\d:])"
)
_TRAILING = ".,;:!?)]}'\""


def to_html(text: str) -> Markup:
    if not text:
        return Markup("")
    out = []
    pos = 0
    for m in _TOKEN.finditer(text):
        out.append(escape(text[pos:m.start()]))
        pos = m.end()
        if m.group("url"):
            url = m.group("url")
            tail = ""
            # Leave closing punctuation outside the link, e.g. "(see https://x.com/a)."
            while url and url[-1] in _TRAILING and not (url[-1] == ")" and url.count("(") >= url.count(")")):
                tail = url[-1] + tail
                url = url[:-1]
            href = url if url.startswith("http") else "https://" + url
            out.append(Markup('<a href="{}" target="_blank" rel="noopener nofollow">{}</a>').format(href, url))
            out.append(escape(tail))
        else:
            secs = int(m.group("h") or 0) * 3600 + int(m.group("m")) * 60 + int(m.group("s"))
            out.append(Markup('<a href="#t={0}" class="ts" data-t="{0}">{1}</a>').format(secs, m.group("ts")))
    out.append(escape(text[pos:]))
    return Markup("").join(out)
