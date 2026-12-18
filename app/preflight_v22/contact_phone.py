"""Public phone calls to action in the HTML we received (not a JS-rendered session)."""
from html.parser import HTMLParser
import re
from urllib.parse import unquote

# Keep the original spelling. Do not pick up arbitrary numbers from scripts,
# tracking configuration, fax links, postal addresses or markup attributes.
_NUMBER = re.compile(r"(?<!\d)\+?\(?\d[\d ().\-\u00a0]{7,23}\d(?!\d)")
_PRIMARY = {"header", "nav", "footer"}
_SKIP = {"script", "style", "template", "noscript", "svg"}


class _Phones(HTMLParser):
    def __init__(self):
        super().__init__()
        self.active: list[str] = []
        self.links: list[tuple[int, str]] = []

    def handle_starttag(self, tag, attrs):
        if tag in _PRIMARY | _SKIP:
            self.active.append(tag)
        if tag != "a" or _SKIP.intersection(self.active):
            return
        href = (dict(attrs).get("href") or "").strip()
        if href.lower().startswith("tel:"):
            dial = unquote(href[4:]).split(";")[0].strip()
            self.record(dial, 0 if _PRIMARY.intersection(self.active) else 2, link=True)

    def handle_endtag(self, tag):
        if tag in self.active:
            del self.active[len(self.active) - 1 - self.active[::-1].index(tag):]

    def handle_data(self, data):
        if _SKIP.intersection(self.active):
            return
        if _PRIMARY.intersection(self.active):
            self.record(data, 1)
        else:
            for label in re.finditer(r"\b(?:phone|call)[:：]?\s*", data, re.I):
                self.record(data[label.end():label.end() + 28], 3, link=True)

    def record(self, text, priority, *, link=False):
        for match in _NUMBER.finditer(text):
            if link and match.start() != 0:
                break
            value = match.group().strip()
            if 10 <= len(re.sub(r"\D", "", value)) <= 15:
                self.links.append((priority, value))


def contact_phones(document: str) -> list[tuple[int, str]]:
    parser = _Phones()
    try:
        parser.feed(document)
        parser.close()
    except (AssertionError, ValueError):
        return []
    return sorted(parser.links, key=lambda item: item[0])
