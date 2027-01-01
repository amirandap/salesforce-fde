import socket
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from salesforce_fde import web as web_module
from salesforce_fde.web import Answer, SiteProblem, is_public, open_page
from salesforce_fde.website import (
    choose_pages,
    read_html,
    read_robots,
    read_site,
    site_of,
    without_contacts,
)

LONG = "Northfield makes drip irrigation systems for farms. " * 6


@pytest.mark.parametrize(
    "address",
    "127.0.0.1 10.1.2.3 172.16.0.1 192.168.1.1 169.254.169.254 100.100.100.200 168.63.129.16 "
    "199.36.153.8 0.0.0.0 224.0.0.1 255.255.255.255 ::1 :: ::ffff:169.254.169.254 ::ffff:8.8.8.8 "
    "fe80::1 fe80::1%eth0 fd00:ec2::254 64:ff9b::a9fe:a9fe 2002:7f00:1:: 2001::1 2001:db8::1 "
    "ff02::1 metadata".split(),
)
def test_an_address_of_the_inside_is_not_public(address):
    assert not is_public(address)


@pytest.mark.parametrize("address", ["93.184.215.14", "8.8.8.8", "2606:4700::1111"])
def test_an_address_of_the_internet_is(address):
    assert is_public(address)


@pytest.mark.parametrize(
    "url",
    "http://example.com/ https://example.com:8443/ https://user:pass@example.com/ "
    "https://127.0.0.1/ https://2130706433/ https://0x7f.1/ https://0x7f000001/ https://[::1]/ "
    "https://[::ffff:7f00:1]/ https:///etc/passwd file:///etc/passwd".split(),
)
def test_only_plain_https_to_a_name(url, monkeypatch):
    monkeypatch.setattr(web_module, "_resolve", lambda host: pytest.fail("it asked the DNS"))
    with pytest.raises(SiteProblem, match="not a plain https address") as caught:
        open_page(url)
    assert not caught.value.again


CONNECT = socket.create_connection  # the real one, also for a second server


@contextmanager
def server(monkeypatch, respond, addresses=("93.184.215.14",)):
    """The real client against a local server. Only the encryption and the last jump are not
    real. It gives the addresses that the client tried to reach."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            try:
                respond(self)
            except OSError:
                pass

        def log_message(self, *args):
            pass

    listener = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=listener.serve_forever, args=(0.05,), daemon=True).start()
    reached = []

    def local(address, timeout=None):
        reached.append(address)
        return CONNECT(listener.server_address, timeout)

    monkeypatch.setattr(web_module, "_resolve", lambda host: list(addresses))
    monkeypatch.setattr(web_module.socket, "create_connection", local)
    monkeypatch.setattr(web_module, "_encrypt", lambda plain, host: plain)
    try:
        yield reached
    finally:
        listener.shutdown()
        listener.server_close()


def send(handler, body=b"", status=200, kind="text/html", **headers):
    handler.send_response(status)
    handler.send_header("Content-Type", kind)
    for name, value in headers.items():
        handler.send_header(name.replace("_", "-"), value)
    handler.end_headers()
    handler.wfile.write(body)


def test_connects_to_the_address_that_was_checked(monkeypatch):
    with server(monkeypatch, lambda handler: send(handler, b"hi")) as reached:
        assert open_page("https://example.com/") == Answer(200, None, "hi")
    assert reached == [("93.184.215.14", 443)]


def test_one_address_of_the_inside_is_enough_to_refuse(monkeypatch):
    with server(monkeypatch, send, ("93.184.215.14", "169.254.169.254")) as reached:
        with pytest.raises(SiteProblem, match="not on the public internet") as caught:
            open_page("https://example.com/")
    assert reached == [] and not caught.value.again


def test_a_redirect_is_told_and_not_followed(monkeypatch):
    def respond(handler):
        send(handler, status=302, Location="http://169.254.169.254/")

    with server(monkeypatch, respond) as reached:
        assert open_page("https://example.com/").location == "http://169.254.169.254/"
    assert len(reached) == 1


def test_a_page_that_never_ends_is_cut(monkeypatch):
    monkeypatch.setattr(web_module, "MAX_BYTES", 1000)

    def respond(handler):
        send(handler)
        while True:
            handler.wfile.write(b"x" * 400)

    with server(monkeypatch, respond):
        answer = open_page("https://example.com/")
    assert (len(answer.body), answer.cut) == (1000, True)


@pytest.mark.parametrize("part", ["headers", "body"])
def test_one_byte_at_a_time_does_not_hold_it(monkeypatch, part):
    def respond(handler):
        if part == "body":
            send(handler)
        while True:
            handler.wfile.write(b"x")
            time.sleep(0.05)

    with server(monkeypatch, respond):
        started = time.monotonic()
        with pytest.raises(SiteProblem, match="did not answer") as caught:
            open_page("https://example.com/", 0.3)
    assert caught.value.again and time.monotonic() - started < 2


def test_reads_text_and_nothing_else(monkeypatch):
    with server(monkeypatch, lambda handler: send(handler, b"%PDF", kind="application/pdf")):
        assert open_page("https://example.com/").body == ""
    with server(monkeypatch, lambda handler: send(handler, b"zip", Content_Encoding="gzip")):
        with pytest.raises(SiteProblem, match="compressed"):
            open_page("https://example.com/")
    spanish = "Compañía".encode("latin-1")
    kind = "text/html; charset=iso-8859-1"
    with server(monkeypatch, lambda handler: send(handler, spanish, kind=kind)):
        assert open_page("https://example.com/").body == "Compañía"
    with server(monkeypatch, lambda handler: send(handler, b"hi", kind="text/html; charset=rot13")):
        assert open_page("https://example.com/").body == "hi"


@pytest.mark.parametrize(
    ("written", "site"),
    [
        ("example.com", "example.com"),
        (" HTTPS://www.Example.com/about?x=1 ", "example.com"),
        ("www.example.com.", "example.com"),
        (None, None),
        ("localhost", None),
        ("10.0.0.1", None),
        ("127.1", None),
        ("https://[::1]/", None),
        ("https://[", None),
        ("not a site", None),
        ("a..com", None),
    ],
)
def test_the_domain_is_read_however_it_was_typed(written, site):
    assert site_of(written) == site


def test_reads_what_a_visitor_sees():
    text, links = read_html(
        "<title>Acme</title><!-- a > b --><script>if (a<b) '<script>'</script><p>Tools &amp; parts"
        "<br>since&nbsp;<b>19</b>98</p><div style='color:red; display: none'><div>secret</div>"
        "orders</div><p hidden>more</p><select><option>Spain</select>3 < 4 "
        "<A class=x HREF='/about?a=1&amp;b=2'>About</a><a href=https://x.example/>x\u200b</a>"
    )
    assert text == "Acme\nTools & parts\nsince 1998\n3 < 4 Aboutx"
    assert links == ["/about?a=1&b=2", "https://x.example/"]


@pytest.mark.parametrize(
    "piece", ["<", "<a ", "<!--", "<script>", '<a href="', "<div style='", "<p hidden>", "&", "a@"]
)
def test_broken_html_ends_quickly(piece):
    started = time.monotonic()
    without_contacts(read_html(piece * (1_000_000 // len(piece)))[0])
    assert time.monotonic() - started < 5


def test_robots_the_longest_rule_wins_and_our_group_comes_first():
    rules = "User-agent: *\nDisallow: /private\nAllow: /private/about\nDisallow: /*.php$\nDisallow:"
    allowed = read_robots(rules)
    paths = ("/", "/private", "/private/about", "/x.php", "/x.php?a")
    assert [allowed(path) for path in paths] == [True, False, True, False, True]
    ours = (
        "User-agent: *\nAllow: /\n\nUser-agent: other\nUser-agent: Salesforce-FDE\nDisallow: / #x"
    )
    assert not read_robots(ours)("/")
    assert read_robots("<html>not robots</html>")("/")
    started = time.monotonic()
    read_robots(f"User-agent: *\nDisallow: {'/*a' * 2000}b")("/" + "a" * 5000)
    assert time.monotonic() - started < 0.5


def test_chooses_pages_about_the_company():
    links = (
        "/about /about/history /contact#map /our/team /about/people /services /services?add=1 "
        "/blog/about-us /about.pdf https://other.example/about http://example.com/company "
        "mailto:x@example.com https://shop.example.com/products /steam-services https://["
    ).split()
    assert choose_pages(links, "https://example.com/", "example.com", 4) == [
        "https://example.com/about",
        "https://example.com/contact",
        "https://example.com/services",
        "https://example.com/about/history",
    ]


class Pages:
    def __init__(self, **pages):
        self.visits = []
        self.pages = pages.pop("pages", {}) | pages

    def __call__(self, url, seconds):
        self.visits.append(url)
        found = self.pages.get(url, Answer(404))
        return Answer(200, None, found) if isinstance(found, str) else found


def site(pages, most=4):
    web = Pages(pages=pages)
    return read_site("example.com", most, web), web.visits


def test_follows_redirects_inside_the_site():
    found, visits = site(
        {
            "https://example.com/": Answer(301, "https://www.example.com/"),
            "https://www.example.com/": LONG,
        }
    )
    assert found.pages[0].url == "https://www.example.com/"
    assert "https://www.example.com/robots.txt" in visits


@pytest.mark.parametrize(
    "location",
    [
        "https://bigger.example/",
        "https://169.254.169.254/latest",
        "https://notexample.com/",
        "https://example.com.evil.example/",
        "https://[",
    ],
)
def test_a_redirect_to_somewhere_else_stops_it(location):
    web = Pages(pages={"https://example.com/": Answer(302, location)})
    with pytest.raises(SiteProblem, match="sends visitors to"):
        read_site("example.com", 4, web)
    assert not any(url.startswith(location) for url in web.visits)


def test_a_redirect_in_circles_stops_it():
    with pytest.raises(SiteProblem, match="too many times"):
        site({"https://example.com/": Answer(302, "/")})


def test_robots_closes_the_site_and_a_broken_one_waits():
    web = Pages(pages={"https://example.com/robots.txt": "User-agent: *\nDisallow: /"})
    with pytest.raises(SiteProblem, match="asks not to read"):
        read_site("example.com", 4, web)
    assert web.visits == ["https://example.com/robots.txt"]
    broken = {f"https://{host}example.com/robots.txt": Answer(503) for host in ("", "www.")}
    with pytest.raises(SiteProblem, match="could not say") as caught:
        site(broken)
    assert caught.value.again


def test_reads_as_many_pages_as_it_was_told():
    links = "".join(f"<a href=/{name}>x</a>" for name in "about contact services office".split())
    found, visits = site(
        {
            "https://example.com/": LONG + links,
            "https://example.com/about": "Call +1 (555) 010-0199 or write to jane@example.com",
            "https://example.com/services": Answer(500),
        }
    )
    assert len(visits) == 5  # robots.txt and four pages
    assert found.missed == 2
    assert found.pages[1].text == "Call [phone] or write to [email]"


@pytest.mark.parametrize(
    ("page", "why"),
    [
        ("<h1>example.com</h1>This domain is for sale", "parked"),
        ("Coming soon", "not finished"),
        ('<div id="root"></div><script src=app.js></script>', "almost no text"),
        (Answer(403), "answered 403"),
    ],
)
def test_says_why_there_is_no_site(page, why):
    with pytest.raises(SiteProblem, match=why):
        site({"https://example.com/": page})
