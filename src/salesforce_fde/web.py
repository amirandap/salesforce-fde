"""One GET to a public website. The addresses come from data that anyone can type in a form, so
this must not be a way to reach the inside of our own network.
"""

import codecs
import http.client
import ipaddress
import re
import socket
import ssl
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

AGENT = "salesforce-fde"
MAX_BYTES = 1_000_000
MAX_SECONDS = 10.0
_HEADERS = {
    "User-Agent": f"{AGENT}/0.1 (automated; reads a few public pages of a company site)",
    "Accept": "text/html, text/plain;q=0.5",
    "Accept-Encoding": "identity",  # a small compressed file can open into a huge one
    "Connection": "close",
}
_TEXT = re.compile(r"text/(html|plain)|application/xhtml", re.I)
_BLOCKED = [
    ipaddress.ip_network(one)
    for one in (
        "0.0.0.0/8 10.0.0.0/8 100.64.0.0/10 127.0.0.0/8 169.254.0.0/16 172.16.0.0/12 192.0.0.0/24 "
        "192.0.2.0/24 192.88.99.0/24 192.168.0.0/16 198.18.0.0/15 198.51.100.0/24 203.0.113.0/24 "
        "224.0.0.0/4 240.0.0.0/4 2001::/23 2001:db8::/32 2002::/16 3fff::/20 "
        # Public addresses that answer only to the machines of Azure and Google Cloud.
        "168.63.129.16/32 199.36.153.0/24"
    ).split()
]
_INTERNET_6 = ipaddress.ip_network("2000::/3")  # the rest is local, mapped or reserved


class SiteProblem(Exception):
    """Why a site could not be used, in words for the sales team. `again` when another day may go
    better."""

    def __init__(self, message: str, again: bool = False):
        super().__init__(message)
        self.again = again


@dataclass(frozen=True)
class Answer:
    status: int
    location: str | None = None
    body: str = ""  # empty when the content is not text
    cut: bool = False  # only the first part was read, because it is too large


Web = Callable[[str, float], Answer]  # an address and how many seconds are left


def is_public(address: str) -> bool:
    try:
        found = ipaddress.ip_address(address)
    except ValueError:
        return False
    if found.version == 6 and (found.scope_id or found not in _INTERNET_6):
        return False
    return not any(found in network for network in _BLOCKED if network.version == found.version)


def open_page(url: str, seconds: float = MAX_SECONDS) -> Answer:
    """Redirects are reported and never followed, so the caller checks each one."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if parts.scheme != "https" or parts.netloc.lower() != host or not _is_name(host):
        raise SiteProblem(f"{url[:80]} is not a plain https address")
    connection = _Pinned(host, timeout=min(seconds, MAX_SECONDS))
    # A timeout of a socket starts again with every byte. This one does not.
    alarm = threading.Timer(min(seconds, MAX_SECONDS), connection.abort)
    alarm.daemon = True
    alarm.start()
    try:
        path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        connection.request("GET", path, headers=_HEADERS)
        return _read(connection, host)
    except (OSError, http.client.HTTPException, ValueError) as error:
        raise SiteProblem(f"{host} did not answer ({type(error).__name__})", again=True) from error
    finally:
        alarm.cancel()
        connection.close()


def _read(connection: "_Pinned", host: str) -> Answer:
    response = connection.getresponse()
    kind, location = response.getheader("Content-Type", ""), response.getheader("Location")
    if location or not _TEXT.match(kind):
        return Answer(response.status, location)
    if response.getheader("Content-Encoding", "identity") != "identity":
        raise SiteProblem(f"{host} only answers compressed")
    chunks, size = [], 0
    while size <= MAX_BYTES and (chunk := response.read1(65_536)):
        chunks.append(chunk)
        size += len(chunk)
    if connection.aborted:  # what arrived can be half a page
        raise TimeoutError
    data = b"".join(chunks)
    return Answer(response.status, None, _decode(data[:MAX_BYTES], kind), size > MAX_BYTES)


class _Pinned(http.client.HTTPSConnection):
    """Connects to the very address that was checked. Asking the DNS twice would let it change its
    answer in between."""

    aborted = False
    # http.client lets go of `sock` once it has the headers, and the body is still to come.
    _open: socket.socket | None = None

    def connect(self) -> None:
        addresses = _resolve(self.host)
        if not addresses or not all(is_public(one) for one in addresses):
            raise SiteProblem(f"The address of {self.host} is not on the public internet")
        plain = socket.create_connection((addresses[0], self.port), self.timeout)
        self._open = plain  # so abort also reaches the handshake
        self._open = self.sock = _encrypt(plain, self.host)
        if self.aborted:  # just while it changed
            self.abort()

    def abort(self) -> None:
        self.aborted = True
        if self._open:
            try:
                self._open.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def _resolve(host: str) -> list[str]:
    return [str(one[4][0]) for one in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)]


def _encrypt(plain: socket.socket, host: str) -> socket.socket:
    return ssl.create_default_context().wrap_socket(plain, server_hostname=host)


def _is_name(host: str) -> bool:
    """A literal address, in any of the ways to write one, would skip the lookup."""
    last = host.rpartition(".")[2]
    return bool(re.fullmatch(r"[a-z][a-z0-9-]*", last)) and bool(re.fullmatch(r"[a-z0-9.-]+", host))


def _decode(data: bytes, kind: str) -> str:
    named = re.search(r"charset=[\"']?([\w-]+)", kind, re.I)
    if not named:
        start = data[:2048].decode("latin-1")
        named = re.search(r"<meta[^>]{0,200}charset=[\"']?([\w-]+)", start, re.I)
    try:
        codec = codecs.lookup(named[1] if named else "utf-8").name
        return data.decode(codec, "replace")
    except (LookupError, ValueError):
        return data.decode("utf-8", "replace")


def seconds_left(end: float) -> float:
    return end - time.monotonic()
