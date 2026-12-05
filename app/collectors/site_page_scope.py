"""Explicit page scope for public collection and findings."""
import re
from urllib.parse import parse_qsl, unquote, urlsplit


def is_admin_page(url):
    if not url:
        return False
    try:
        parts = urlsplit(str(url))
    except ValueError:
        return False  # Invalid URLs remain the existing URL validator's responsibility.
    segments = unquote(parts.path).casefold().split("/")
    return (any(s in {"wp-login.php", "wp-admin"} for s in segments)
            or any(key.casefold() == "action" for key, _ in parse_qsl(parts.query, keep_blank_values=True)))


_SYSTEM_SEGMENTS = frozenset({
    "_dm", "dmpagenotfound", "emailshare", "email-share",
    "account", "my-account", "login", "log-in", "signin", "sign-in", "logout", "log-out",
    "signup", "sign-up", "register", "registration", "注册", "註冊",
    "checkout", "cart", "shopping-cart", "search", "search-results", "feed",
})
_SYSTEM_QUERY_KEYS = frozenset({"page", "paged", "q", "query", "s", "search"})
SYSTEM_PAGE_EXCLUSION = "System and utility pages were excluded from the public page sample."


def is_system_page(*urls: str | None) -> bool:
    for url in urls:
        if not url:
            continue
        if is_admin_page(url):
            return True
        try:
            parts = urlsplit(str(url))
        except ValueError:
            continue
        path = unquote(parts.path).casefold()
        segments = path.split("/")
        if (any(segment in _SYSTEM_SEGMENTS for segment in segments)
                or re.search(r"(?:^|/)page/[0-9]+(?:/|$)", path)
                or any(key.casefold() in _SYSTEM_QUERY_KEYS
                       for key, _ in parse_qsl(parts.query, keep_blank_values=True))):
            return True
    return False
