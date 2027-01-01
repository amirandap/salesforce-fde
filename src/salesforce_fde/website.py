"""A few pages of one company site: its own domain, what robots.txt allows, and no pages about
people. Everything here was written by strangers, so each step takes time in line with its length.
"""

import html
import re
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urldefrag, urljoin, urlsplit

from .web import AGENT, Answer, SiteProblem, Web, open_page, seconds_left

HOPS = 5
SITE_SECONDS = 45
PAGE_TEXT = 15_000
LITTLE_TEXT = 200
LONGEST = 200  # an address is shown next to each quote


@dataclass(frozen=True)
class Page:
    url: str
    text: str
    cut: bool = False


@dataclass(frozen=True)
class Site:
    pages: list[Page]
    missed: int  # chosen pages that could not be read


def site_of(website: str | None) -> str | None:
    """The domain in a field that people fill in many ways. None when it cannot be a public
    site."""
    text = (website or "").strip().lower()
    try:
        host = urlsplit(text if re.match(r"[a-z]+://", text) else f"https://{text}").hostname or ""
    except ValueError:
        return None
    host = host.removesuffix(".").removeprefix("www.")
    name = r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.){1,8}(?:[a-z]{2,63}|xn--[a-z0-9-]{1,59})"
    return host if re.fullmatch(name, host) else None


def belongs_to(host: str, site: str) -> bool:
    """The domain or something under it. Never a sibling, so no list of suffixes is needed."""
    return host == site or host.endswith(f".{site}")


def read_site(site: str, most: int, web: Web = open_page) -> Site:
    reader = _Reader(site, web, time.monotonic() + SITE_SECONDS)
    try:
        url, home, links = reader.open(f"https://{site}/")
    except SiteProblem as problem:
        if not problem.again or seconds_left(reader.end) <= 0:
            raise
        url, home, links = reader.open(f"https://www.{site}/")  # many only answer with www
    if len(home.text) < 2_000 and _PARKED.search(home.text):
        raise SiteProblem(f"{site} is a parked domain, there is no company site")
    if len(home.text) < 500 and _UNFINISHED.search(home.text):
        raise SiteProblem(f"{site} is not finished yet")
    pages, missed = [home], 0
    for link in choose_pages(links, url, site, most - 1):
        try:
            _, page, _ = reader.open(link)
        except SiteProblem:
            missed += 1
            continue
        if page.text and not any(page.url == one.url or page.text == one.text for one in pages):
            pages.append(page)
    if sum(len(page.text) for page in pages) < LITTLE_TEXT:
        raise SiteProblem(f"{site} has almost no text. It may only show it with JavaScript")
    return Site(pages, missed)


class _Reader:
    def __init__(self, site: str, web: Web, end: float):
        self.site, self.web, self.end = site, web, end
        self.robots: dict[str, Callable[[str], bool]] = {}

    def open(self, start: str) -> tuple[str, Page, list[str]]:
        url, answer = self._follow(start, self._ask_robots)
        host = urlsplit(url).hostname
        if answer.status != 200:
            again = answer.status >= 500 or answer.status == 429
            raise SiteProblem(f"{host} answered {answer.status}", again)
        text, links = read_html(answer.body)
        kept = without_contacts(text)
        url = urldefrag(url).url
        return url, Page(url, kept[:PAGE_TEXT], answer.cut or len(kept) > PAGE_TEXT), links

    def _follow(self, url: str, check: Callable[[str], None]) -> tuple[str, Answer]:
        for _ in range(HOPS + 1):
            host = _host(url)
            if not belongs_to(host, self.site):
                raise SiteProblem(
                    f"{self.site} sends visitors to {host[:80] or 'an address that is not valid'}. "
                    "If that is the company, change its website in Salesforce"
                )
            if len(url) > LONGEST:
                raise SiteProblem(f"{host} redirects to an address that is too long")
            check(url)
            if (left := seconds_left(self.end)) <= 0:
                raise SiteProblem(f"{self.site} is too slow", again=True)
            answer = self.web(url, left)
            if not 300 <= answer.status <= 399 or not answer.location:
                return url, answer
            url = _join(url, answer.location)
        raise SiteProblem(f"{self.site} redirects too many times")

    def _ask_robots(self, url: str) -> None:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if host not in self.robots:
            _, answer = self._follow(f"https://{host}/robots.txt", lambda _: None)
            # Without an answer nobody knows what is allowed. A missing file allows everything.
            if answer.status >= 500 or answer.status == 429:
                said = f"{host} could not say what robots may read ({answer.status})"
                raise SiteProblem(said, again=True)
            self.robots[host] = read_robots(answer.body if answer.status == 200 else "")
        path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        if not self.robots[host](path):
            raise SiteProblem(f"The robots.txt of {host} asks not to read {parts.path or '/'}")


def _host(url: str) -> str:
    try:
        return urlsplit(url).hostname or ""
    except ValueError:
        return ""


def _join(base: str, link: str) -> str:
    try:
        return urljoin(base, link)
    except ValueError:
        return ""


_WANTED = [
    re.compile(words)
    for words in (
        r"about|nosotros|quienes|empresa|company|who-we-are",
        r"contact",
        r"service|servicio|product|solution|solucion|what-we-do",
        r"industr|sector|market|location|ubicacion|office",
    )
]
_UNWANTED = re.compile(
    r"[/_-](team|people|staff|leadership|equipo|directiv|founder|career|jobs?|empleo|blog|news"
    r"|noticia|press|event|privacy|privacidad|legal|terms|cookie|login|account|cart)"
    r"|\.(?!html?$|php$|aspx?$)[a-z0-9]{2,5}$"
)
_PARKED = re.compile(
    r"domain (name )?(is|may be) (for sale|parked|available)|buy this domain|domain parking"
    r"|parked (free|domain|by)|this domain (has expired|is registered)"
    r"|dominio (est[aá] )?(en venta|a la venta|estacionado)|compr(a|e|ar) este dominio",
    re.I,
)
_UNFINISHED = re.compile(
    r"coming soon|under construction|en construcci[oó]n|pr[oó]ximamente|index of /"
    r"|default web page|it works!",
    re.I,
)


def choose_pages(links: list[str], home: str, site: str, most: int) -> list[str]:
    """One page of each subject first. The shallow ones say more than the deep ones."""
    found: dict[str, tuple[int, int]] = {}
    for link in links:
        url = urldefrag(_join(home, link)).url
        if not url or len(url) > LONGEST or url == home or url in found:
            continue
        try:
            parts = urlsplit(url)
            path = parts.path.lower()
            plain = parts.scheme == "https" and parts.netloc.lower() == (parts.hostname or "")
        except ValueError:
            continue
        # A link with parameters may do something, like adding to a cart.
        if not plain or parts.query or not belongs_to(parts.hostname or "", site):
            continue
        if path in ("", "/") or _UNWANTED.search(path):
            continue
        rank = next((n for n, words in enumerate(_WANTED) if words.search(path)), None)
        if rank is not None:
            found[url] = (rank, len([part for part in path.split("/") if part]))
    ordered = sorted(found, key=lambda url: found[url])
    firsts = {found[url][0]: url for url in reversed(ordered)}
    first = [firsts[rank] for rank in sorted(firsts)]
    return [*first, *(url for url in ordered if url not in first)][:most]


def read_robots(text: str) -> Callable[[str], bool]:
    """What robots.txt lets us read, as RFC 9309 says."""
    groups: dict[str, list[tuple[bool, str]]] = {}
    agents: list[str] = []
    in_rules = False
    for line in re.split(r"\r\n|\n|\r", text):
        name, colon, value = line.partition("#")[0].partition(":")
        name, value = name.strip().lower(), value.strip()
        if not colon:
            continue
        if name == "user-agent":
            agents = [value.lower()] if in_rules else [*agents, value.lower()]
            in_rules = False
            groups.setdefault(value.lower(), [])
        elif name in ("allow", "disallow"):
            in_rules = True
            if value:
                for agent in agents:
                    groups[agent].append((name == "allow", value))
    rules = groups.get(AGENT, groups.get("*", []))
    # The longest rule wins, and allow wins a tie.
    rules = sorted(rules, key=lambda rule: (len(rule[1]), rule[0]), reverse=True)
    return lambda path: next((allow for allow, rule in rules if _matches(rule, path)), True)


def _matches(rule: str, path: str) -> bool:
    """With `*` for anything and `$` for the end. It never goes back, so no rule is slow."""
    ends = rule.endswith("$")
    first, *rest = rule.removesuffix("$").split("*")
    if not path.startswith(first):
        return False
    if not rest:
        return not ends or path == first
    at, last = len(first), rest.pop()
    for piece in rest:
        if (found := path.find(piece, at)) < 0:
            return False
        at = found + len(piece)
    return path.endswith(last) and len(path) - len(last) >= at if ends else last in path[at:]


_SKIP = {"noscript", "template", "svg", "select"}
_RAW = {"script", "style", "textarea", "iframe"}  # what they hold is not HTML
_INLINE = set("a abbr b bdi em font i mark small span strong sub sup u wbr".split())
_VOID = set("area base br col embed hr img input link meta source track wbr".split())
_NAME = re.compile(r"</?([a-z][a-z0-9]*)", re.I)
_HREF = re.compile(r"""\shref\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", re.I)
_HIDDEN = re.compile(r"""\shidden(?=[\s>=])|\sstyle\s*=\s*["'][^"']*display\s*:\s*none""", re.I)


def read_html(source: str) -> tuple[str, list[str]]:
    """The text that a visitor sees, and the links."""
    text: list[str] = []
    links: list[str] = []
    skipping, depth, at = "", 0, 0  # the element being ignored and how many are open inside it
    while at < len(source):
        start = source.find("<", at)
        if start < 0:
            break
        if not skipping:
            text.append(source[at:start])
        if source.startswith("<!--", start):
            end = source.find("-->", start + 4)
            if end < 0:
                return _tidy(text), links
            at = end + 3
            continue
        if not re.match(r"[a-zA-Z/!?]", source[start + 1 : start + 2]):
            if not skipping:
                text.append("<")
            at = start + 1
            continue
        end = source.find(">", start)
        if end < 0:
            return _tidy(text), links
        tag, at = source[start : end + 1], end + 1
        closes = tag[1] == "/"
        named = _NAME.match(tag)
        name = named[1].lower() if named else ""
        if skipping:
            if name == skipping:
                depth += -1 if closes else 1
            if not depth:
                skipping = ""
            continue
        if name not in _INLINE:
            text.append("\n")
        if closes or name in _VOID or (name == "svg" and tag.endswith("/>")):
            continue
        if name in _RAW:
            found = re.compile(f"</{name}", re.I).search(source, at)
            if not found:
                return _tidy(text), links
            at = found.start()
        elif name in _SKIP or (name not in ("body", "html") and _HIDDEN.search(tag)):
            skipping, depth = name, 1
        elif name == "a" and (href := _HREF.search(tag)):
            links.append(html.unescape(next(filter(None, href.groups()), "").strip()))
    if not skipping:
        text.append(source[at:])
    return _tidy(text), [link for link in links if link]


def _tidy(parts: list[str]) -> str:
    lines = html.unescape("".join(parts)).split("\n")
    seen = (
        "".join(one for one in line if one.isspace() or unicodedata.category(one) not in _UNSEEN)
        for line in lines
    )
    return "\n".join(line for line in (" ".join(one.split()) for one in seen) if line)


_UNSEEN = {"Cc", "Cf", "Co", "Cn"}


def without_contacts(text: str) -> str:
    """Emails and phones belong to people. They go before anything else sees the text."""
    text = re.sub(r"[^\s@<>()]{1,64}@[^\s@<>()]{1,190}", "[email]", text)
    return re.sub(r"(?:\+|\(|\b)\d(?:[ .()/-]{0,3}\d){7,14}\b", "[phone]", text)
