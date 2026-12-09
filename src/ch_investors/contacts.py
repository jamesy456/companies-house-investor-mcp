"""Contact finder (v0.6.0 step e): public contact points from an investor website the user or agent supplies.

What it does: reads the homepage and at most a few contact, about, team and pitch pages of ONE site per investor, and
lists the email addresses, phone numbers, contact and pitch-submission pages, contact forms and company social links that
the site itself publishes, each with the page it came from.

What it does not do: no web search and no search key, no guessing of addresses from name patterns, no look-ups of people
on social networks, no sending of anything. It only visits the website it is given (same host, plus the www form), keeps
to http and https on the standard ports, refuses hosts that are not public internet addresses, obeys robots.txt, waits a
second between requests to a host and stops after a small page count. A fact it did not read on a page is not reported.
Named email addresses are personal data about the person: they are shown only because the site publishes them, with their
source, and should be used for the purpose the site publishes them for.
"""
from __future__ import annotations

import datetime
import html
import ipaddress
import re
import socket
import threading
import time
import urllib.parse
import urllib.robotparser
import zlib
import unicodedata
from html.parser import HTMLParser
from typing import Callable, Optional

import httpx

from . import __version__

USER_AGENT = f"ch-investors-contact-finder/{__version__} (reads public contact pages only)"
MAX_SITES = 25
MAX_PAGES = 5            # homepage plus four more
MAX_BYTES = 600_000
MAX_REDIRECTS = 3
SITE_SECONDS = 90.0     # wall-clock cap for everything read from one site
TOTAL_SECONDS = 600.0   # wall-clock cap for a whole run
TIMEOUT = 10.0
DELAY = 1.0
MAX_EMAILS, MAX_PHONES = 10, 5
MAX_PAGE_EMAILS = 200   # addresses read from one page

GENERIC_LOCALS = {"postmaster", "mailer-daemon", "webmaster", "legal", "compliance", "careers", "jobs", "recruitment", "hr", "complaint", "pressoffice", "press-office", "privacy", "dpo", "gdpr", "data-protection", "dataprotection", "noreply", "no-reply", "donotreply", "do-not-reply", "abuse", "security", "billing", "unsubscribe", "complaints", "info", "hello", "hi", "contact", "enquiries", "enquiry", "inquiries", "inquiry", "team", "office", "mail", "admin", "invest", "investments",
                  "investor", "investors", "pitch", "pitches", "deals", "dealflow", "submissions", "submit", "apply", "applications", "founders", "partners",
                  "press", "media", "support", "general", "reception", "ir", "fund", "funds", "investment", "enquires", "enquire", "newbusiness", "business",
                  "sales", "partnerships", "partnership", "venture", "ventures", "capital", "portfolio", "founder", "entrepreneurs", "applications", "hello-team", "office-team",
                  "investorrelations", "investor-relations", "dealflow", "deal-flow", "introductions", "intros", "welcome", "service", "customerservice", "operations",
                  "pr", "marketing", "mediarelations", "media-relations", "registrar", "registrars", "registry", "legal", "compliance", "accounts", "accounting", "finance", "hr", "careers", "jobs",
                  "recruitment", "communications", "comms", "news", "enquiries-team", "feedback", "help", "webmaster", "postmaster", "secretary", "companysecretary", "boardroom", "admissions"}
_EMAIL = re.compile(r"(?<![\w.+-])([A-Za-z0-9][A-Za-z0-9._%+-]{0,63})@((?:[A-Za-z0-9-]{1,63}\.)+[A-Za-z]{2,24})(?![\w-])")
_JUNK_DOMAINS = {"example.com", "example.org", "domain.com", "email.com", "yourdomain.com", "sentry.io", "wixpress.com", "sentry-next.wixpress.com"}
_JUNK_TLDS = {"png", "jpg", "jpeg", "gif", "svg", "webp", "css", "js", "pdf", "woff", "woff2"}
_PHONE = re.compile(r"\b(?:telephone|tel|phone|call(?: us)?|t)\s{0,16}(?:[:.]\s{0,16})?(\+?\d[\d\s().-]{7,18}\d)", re.I)
_CONTACT_WORDS = re.compile(r"contact|get[-_ ]?in[-_ ]?touch|reach[-_ ]?us|enquir|inquir", re.I)
_PITCH_WORDS = re.compile(r"pitch|submit|apply|application|entrepreneur|founders?\b|get[-_ ]?funded|funding[-_ ]?request|work[-_ ]?with[-_ ]?us", re.I)
_ABOUT_WORDS = re.compile(r"\babout\b|\bteam\b|\bpeople\b|who[-_ ]?we[-_ ]?are|\bour[-_ ]?story\b|leadership", re.I)
_X_SKIP = {"share", "intent", "home", "search", "hashtag", "i", "login", "explore", "tos", "privacy", "settings"}
_FALLBACK_PATHS = ["/contact", "/contact-us", "/about", "/team"]

CAVEATS = [
    "Only the website you supplied was read, and only a few of its pages. Nothing was searched for and nothing was guessed: every item was published on the page named next to it.",
    "A missing item means it was not on the pages read, not that the investor has none. Check the site yourself before relying on it.",
    "Named email addresses belong to a person. Use them only for the purpose the site publishes them for, and prefer the generic or pitch address when there is one.",
    "Nothing has been sent to anyone.",
]


class SiteError(Exception):
    pass


def _public_ip(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if isinstance(a, ipaddress.IPv6Address):
        if a.ipv4_mapped is not None:
            return _public_ip(str(a.ipv4_mapped))
        if a in ipaddress.ip_network("64:ff9b::/96"):
            return _public_ip(str(ipaddress.IPv4Address(int(a) & 0xFFFFFFFF)))
        if a.sixtofour is not None:
            return _public_ip(str(a.sixtofour))
        if a in ipaddress.ip_network("::/8") or a in ipaddress.ip_network("3fff::/20") or a in ipaddress.ip_network("5f00::/16"):
            return False  # unspecified, v4-compatible, documentation and segment-routing ranges (NAT64 was unwrapped above)
        if a in ipaddress.ip_network("fec0::/10") or a in ipaddress.ip_network("64:ff9b:1::/48"):
            return False
    elif a in ipaddress.ip_network("192.88.99.0/24"):
        return False
    return a.is_global and not a.is_multicast


def _default_resolve(host: str) -> list:
    try:
        return sorted({i[4][0] for i in socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)})
    except OSError:
        return []


_PUBLIC_SUFFIXES = {"co.uk", "org.uk", "ac.uk", "gov.uk", "me.uk", "ltd.uk", "plc.uk", "net.uk", "sch.uk", "nhs.uk", "police.uk", "com.au", "net.au", "org.au", "co.nz", "co.jp", "co.za", "co.in",
                    "com.br", "com.cn", "com.hk", "com.sg", "com.mx", "com.tr", "co.il", "co.kr", "com.ng", "co.ke", "com.ar", "com.co", "com.pk", "com.ph", "com.my", "com.vn", "com.ua", "com.eg", "co.th", "co.id", "co.ug", "co.tz", "co.zw", "com.gh", "com.pe", "com.ec", "com.ve", "com.uy", "com.bd", "com.sa", "com.pl", "or.ke", "ac.za", "org.za", "pythonanywhere.com", "repl.co", "glitch.me", "000webhostapp.com", "wordpress.org", "godaddysites.com", "square.site", "strikingly.com", "tumblr.com", "medium.com", "notion.site", "framer.app", "framer.website", "bubbleapps.io", "wixstudio.io", "ngrok.io", "workers.dev", "surge.sh", "render.com", "railway.app", "up.railway.app", "streamlit.app", "gitbook.io", "mystrikingly.com", "ghost.io", "substack.com", "github.io", "gitlab.io", "herokuapp.com", "vercel.app", "netlify.app", "pages.dev", "web.app",
                    "firebaseapp.com", "blogspot.com", "wordpress.com", "wixsite.com", "azurewebsites.net", "cloudfront.net", "appspot.com", "amazonaws.com", "onrender.com", "fly.dev", "uk.com", "eu.com", "us.com", "de.com", "gb.com", "org.nz", "net.nz", "ac.jp", "or.jp", "ne.jp", "com.tw", "org.tw", "co.nl", "weebly.com", "squarespace.com", "wixsite.com", "myshopify.com", "webflow.io", "carrd.co", "typepad.com", "tumblr.com"}


def clean_website(raw) -> tuple:
    """(url, host) for a supplied website, or SiteError. A bare domain gets https://. No IP addresses, logins, odd ports or non-web schemes."""
    if not isinstance(raw, str) or not raw.strip():
        raise SiteError("no website given")
    s = raw.strip()
    if len(s) > 300 or re.search(r"[\s\x00-\x1f]", s):
        raise SiteError("the website is not a plain address")
    if "://" not in s:
        s = "https://" + s
    try:
        u = urllib.parse.urlsplit(s)
        port = u.port
    except ValueError:
        raise SiteError("the website address is not valid") from None
    if u.scheme not in ("http", "https"):
        raise SiteError("only http and https websites are read")
    if u.username or u.password:
        raise SiteError("a website address with a login in it is not accepted")
    if port not in (None, 80, 443):
        raise SiteError("only the standard web ports are used")
    host = (u.hostname or "").lower().rstrip(".")
    if not host or "." not in host or not re.fullmatch(r"[a-z0-9.-]+", host) or host.startswith((".", "-")) or ".." in host:
        raise SiteError("the website needs a public domain name such as example.com (no IP addresses or local names)")
    if re.fullmatch(r"(0x[0-9a-f]+|[0-9]+)(\.(0x[0-9a-f]+|[0-9]+))*", host) or re.fullmatch(r"[0-9.]+", host):
        raise SiteError("the website needs a domain name, not an IP address")
    if not re.search(r"[a-z]", host.rsplit(".", 1)[-1]) or len(host.rsplit(".", 1)[-1]) < 2:
        raise SiteError("the website needs a public domain name such as example.com")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise SiteError("the website needs a domain name, not an IP address")
    if host in _PUBLIC_SUFFIXES:
        raise SiteError("that is a shared public domain ending, not one organisation's website")
    if host.endswith((".local", ".internal", ".localhost", ".lan", ".home", ".corp", ".test", ".invalid")):
        raise SiteError("the website needs a public domain name")
    return urllib.parse.urlunsplit((u.scheme, host, u.path or "/", "", "")), host


def _same_site(host: str, base: str) -> bool:
    strip = lambda h: h[4:] if h.startswith("www.") else h  # noqa: E731
    return strip(host) == strip(base)


_INERT_TAGS = {"script", "style", "noscript", "template"}
_VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
_CSS_COMMENT = re.compile(r"/\*.*?(?:\*/|$)", re.S)
_HIDDEN_STYLE = re.compile(r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\s*(?:!\s*important\s*)?(?:;|$)", re.I)


class _Page(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links, self.text, self.cf_hidden = [], [], False
        self._hidden_tag, self._hidden_depth = None, 0
        self._href, self._atext, self._in_form = None, [], False
        self.has_textarea_form = False

    def handle_starttag(self, tag, attrs):
        if self._hidden_tag is not None:
            if tag == self._hidden_tag:
                self._hidden_depth += 1
            return
        a = dict(attrs)
        if (tag in _INERT_TAGS or "hidden" in a or (a.get("aria-hidden") or "").strip().lower() == "true"
                or _HIDDEN_STYLE.search(_CSS_COMMENT.sub("", a.get("style") or ""))):
            if tag not in _VOID_TAGS:
                self._hidden_tag, self._hidden_depth = tag, 1
            return
        if tag == "a":
            self._href, self._atext = a.get("href"), []
        elif tag == "form":
            self._in_form = True
        elif tag == "textarea" and self._in_form:
            self.has_textarea_form = True
        if "data-cfemail" in a:
            self.cf_hidden = True

    def handle_endtag(self, tag):
        if self._hidden_tag is not None:
            if tag == self._hidden_tag:
                self._hidden_depth -= 1
                if not self._hidden_depth:
                    self._hidden_tag = None
            return
        if tag == "a" and self._href is not None:
            self.links.append((self._href, " ".join("".join(self._atext).split())))
            self._href = None
        elif tag == "form":
            self._in_form = False

    def handle_data(self, data):
        if self._hidden_tag is not None:
            return
        self.text.append(data)
        if self._href is not None:
            self._atext.append(data)


def _kind(local: str) -> str:
    return "generic" if local.lower().split("+")[0] in GENERIC_LOCALS else "named"


def parse_page(body: str, page_url: str) -> dict:
    """What one HTML page publishes: emails, phones, links (absolute), company social links, a contact-form flag and a protected-email flag."""
    p = _Page()
    try:
        p.feed(body)
        p.close()
    except Exception:  # noqa: BLE001 - broken markup must not stop the run
        pass
    emails, phones, links, linkedin, xs = [], [], [], [], []
    seen_emails = set()

    def add_email(addr: str):
        if len(emails) >= MAX_PAGE_EMAILS:
            return
        addr = addr.strip().strip(".").lower()
        m = _EMAIL.fullmatch(addr)
        if not m or m[2] in _JUNK_DOMAINS or m[2].rsplit(".", 1)[-1] in _JUNK_TLDS or addr in seen_emails:
            return
        seen_emails.add(addr)
        emails.append(addr)
    for href, text in p.links:
        href = html.unescape(href or "").strip()
        low = href.lower()
        if low.startswith("mailto:"):
            for part in urllib.parse.unquote(href[7:].split("?", 1)[0]).split(","):
                add_email(part)
        elif low.startswith("tel:"):
            num = re.sub(r"[^\d+]", "", urllib.parse.unquote(href[4:]))
            if 9 <= len(re.sub(r"\D", "", num)) <= 15 and num not in phones:
                phones.append(num)
        elif not re.match(r"[a-z][a-z0-9+.-]*:", low) or low.startswith(("http://", "https://")):
            try:
                u = urllib.parse.urlsplit(urllib.parse.urljoin(page_url, href))
                host = (u.hostname or "").lower()
            except ValueError:
                continue
            if u.scheme not in ("http", "https") or not host:
                continue
            segs = [s for s in u.path.split("/") if s]
            if (host == "linkedin.com" or host.endswith(".linkedin.com")) and len(segs) >= 2 and segs[0] in ("company", "school"):
                url = f"https://www.linkedin.com/{segs[0]}/{segs[1]}"
                if url not in linkedin:
                    linkedin.append(url)
            elif host in ("twitter.com", "www.twitter.com", "x.com", "www.x.com") and segs and segs[0].lower() not in _X_SKIP and re.fullmatch(r"\w{1,15}", segs[0]):
                url = f"https://x.com/{segs[0]}"
                if url not in xs:
                    xs.append(url)
            links.append((urllib.parse.urlunsplit((u.scheme, u.netloc.lower(), u.path or "/", u.query, "")), text))
    text = html.unescape(" ".join(p.text))
    for m in _EMAIL.finditer(text):
        add_email(m[0])
    for m in _PHONE.finditer(text):
        digits = re.sub(r"\D", "", m[1])
        num = ("+" if m[1].strip().startswith("+") else "") + digits
        if 9 <= len(digits) <= 15 and num not in phones and not re.fullmatch(r"(?:19|20)\d{6,}", digits):
            phones.append(num)
    return {"emails": emails, "phones": phones, "links": links, "linkedin": linkedin, "x": xs, "form": bool(p.has_textarea_form), "protected_email": p.cf_hidden}


class _Blocked(httpx.ConnectError):
    """The host did not resolve to a public internet address."""


class _PinnedTransport(httpx.BaseTransport):
    """Resolves the host once, checks every answer is a public address, and connects to that vetted address (Host header and TLS name kept).
    The connection can therefore never go to an address that was not checked, even if DNS answers differently a moment later."""

    def __init__(self, resolve: Callable, inner: Optional[httpx.BaseTransport] = None):
        self.resolve = resolve
        self.inner = inner or httpx.HTTPTransport(retries=0, trust_env=False, limits=httpx.Limits(max_keepalive_connections=0))  # no reused connections: the pool is keyed by IP, so a second host on one IP must never ride the first host's TLS session

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        ips = self.resolve(host)
        if not ips or not all(_public_ip(i) for i in ips):
            raise _Blocked("the website does not resolve to a public internet address")
        last = None
        for ip in ips:
            headers = [(k, v) for k, v in request.headers.raw if k.lower() not in (b"host", b"connection")] + [(b"Host", host.encode("ascii")), (b"Connection", b"close")]
            ext = dict(request.extensions)
            if request.url.scheme == "https":
                ext["sni_hostname"] = host
            pinned = httpx.Request(request.method, request.url.copy_with(host=ip), headers=headers, content=request.content, extensions=ext)
            try:
                return self.inner.handle_request(pinned)
            except httpx.ConnectError as e:
                last = e
        raise last or _Blocked("no address to connect to")

    def close(self) -> None:
        self.inner.close()


def make_client(resolve: Optional[Callable] = None) -> httpx.Client:
    """The client the contact finder uses by default: no proxy or other settings from the environment, no automatic redirects, vetted-address connections."""
    try:
        return httpx.Client(timeout=TIMEOUT, follow_redirects=False, trust_env=False, transport=_PinnedTransport(resolve or _default_resolve))
    except (OSError, ValueError) as e:  # for example an unreadable certificate file
        raise ValueError(f"could not set up secure connections ({type(e).__name__})") from None


def _origin(url: urllib.parse.SplitResult) -> tuple:
    return url.scheme, url.hostname, url.port or (443 if url.scheme == "https" else 80)


class _Fetcher:
    def __init__(self, client: httpx.Client, resolve: Optional[Callable], sleep: Callable, host: str, until: Optional[float] = None):
        self.client, self.resolve, self.sleep, self.host = client, resolve, sleep, host
        self.last = 0.0
        self.deadline = time.monotonic() + SITE_SECONDS
        if until is not None:
            self.deadline = min(self.deadline, until)  # the whole-run cap
        self.robots_map: dict = {}
        self.robots_state = "unread"
        self.robots_status = None  # HTTP status of the robots.txt answer, for the note when it is refused
        self._reading_robots = False

    def _open(self, url: str):
        """Send the request with the site deadline enforced while waiting for the response headers too: the request runs in a helper thread
        and is abandoned (and closed when it finally answers) if the deadline passes. A server dripping headers cannot hold the run."""
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise SiteError("this site took too long, so reading stopped")
        box: dict = {}
        done = threading.Event()
        lock = threading.Lock()

        def run():
            try:
                req = self.client.build_request("GET", url, headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml", "Accept-Encoding": "gzip, deflate, identity"})
                resp = self.client.send(req, stream=True)
                with lock:
                    if box.get("abandoned"):
                        resp.close()
                    else:
                        box["r"] = resp
            except BaseException as e:  # noqa: BLE001 - handed back to the caller
                box["e"] = e
            finally:
                done.set()
        threading.Thread(target=run, daemon=True).start()
        if not done.wait(left):
            with lock:
                box["abandoned"] = True
                if "r" in box:
                    box["r"].close()
            raise SiteError("this site took too long to answer, so reading stopped")
        if "e" in box:
            raise box["e"]
        return box["r"]

    def _host_ok(self, host: str):
        if not _same_site(host, self.host):
            raise SiteError("the site sent the page to a different website, which is not followed")
        if self.resolve is not None:
            ips = self._bounded(self.resolve, host)
            if not ips or not all(_public_ip(i) for i in ips):
                raise SiteError("the website does not resolve to a public internet address")

    def _bounded(self, fn, *args):
        """Run fn in a helper thread that is abandoned at the site deadline, so a slow DNS answer cannot hold the run."""
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise SiteError("this site took too long, so reading stopped")
        box: dict = {}
        done = threading.Event()

        def run():
            try:
                box["v"] = fn(*args)
            except BaseException as e:  # noqa: BLE001
                box["e"] = e
            finally:
                done.set()
        threading.Thread(target=run, daemon=True).start()
        if not done.wait(left):
            raise SiteError("this site took too long to answer, so reading stopped")
        if "e" in box:
            raise box["e"]
        return box["v"]

    def _over_time(self):
        if time.monotonic() > self.deadline:
            raise SiteError("this site took too long, so reading stopped")

    def get(self, url: str, any_type: bool = False) -> tuple:
        """(status, body_text or None, final_url). Redirects are followed by hand, staying on the same site, up to MAX_REDIRECTS.
        Only the initial robots.txt fetch is exempt from the robots policy check."""
        prev_scheme = None
        for hop in range(MAX_REDIRECTS + 1):
            try:
                u = urllib.parse.urlsplit(url)
                port = u.port
            except ValueError:
                raise SiteError("redirected to an address that is not valid") from None
            if u.scheme not in ("http", "https") or port not in (None, 80, 443):
                raise SiteError("redirected to something that is not a plain web page")
            if u.username is not None or u.password is not None or "@" in u.netloc:
                raise SiteError("redirected to an address with a login in it, which is not followed")
            if prev_scheme == "https" and u.scheme == "http":
                raise SiteError("redirected from https to plain http, which is not followed")
            prev_scheme = u.scheme
            self._host_ok((u.hostname or "").lower())
            self._over_time()
            policy_fetch = (hop == 0 and any_type and self._reading_robots
                            and url == f"{u.scheme}://{u.netloc}/robots.txt")
            if not policy_fetch and not self.allowed(url):
                reason = "a page that robots.txt asks automated readers to stay out of"
                raise SiteError(f"redirected to {reason}" if hop else f"refused to fetch {reason}")
            self._over_time()
            wait = DELAY - (time.monotonic() - self.last)
            if self.last and wait > 0:
                self.sleep(wait)
            self.last = time.monotonic()
            r = self._open(url)
            try:
                if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("location"):
                    url = urllib.parse.urljoin(url, r.headers["location"])
                    continue
                if r.status_code != 200:
                    return r.status_code, None, url
                ctype = r.headers.get("content-type", "").lower()
                if not any_type and ctype and not any(k in ctype for k in ("html", "xml", "text/plain")):
                    return 200, None, url
                coding = r.headers.get("content-encoding", "identity").strip().lower()
                if coding not in ("", "identity", "gzip", "x-gzip", "deflate"):
                    return 200, None, url  # an encoding we did not ask for: not decoded
                dec = None if coding in ("", "identity") or r.is_stream_consumed else zlib.decompressobj(zlib.MAX_WBITS | 16 if "gzip" in coding else zlib.MAX_WBITS)
                buf, raw_total, seen_chunk = b"", 0, False
                try:
                    for chunk in (r.content[:MAX_BYTES + 1],) if r.is_stream_consumed else r.iter_raw():  # raw chunks, decoded here with a hard size cap, so a small compressed body cannot expand without limit
                        self._over_time()
                        raw_total += len(chunk)
                        if dec is None:
                            buf += chunk
                        else:
                            try:
                                buf += dec.decompress(chunk, MAX_BYTES - len(buf) + 1)
                            except zlib.error:
                                if seen_chunk or "gzip" in coding:
                                    raise
                                dec = zlib.decompressobj(-zlib.MAX_WBITS)  # a raw deflate stream, which some servers send
                                buf += dec.decompress(chunk, MAX_BYTES - len(buf) + 1)
                        seen_chunk = True
                        if len(buf) >= MAX_BYTES or raw_total > 4 * MAX_BYTES:
                            break
                except zlib.error:
                    return 200, None, url
                buf = buf[:MAX_BYTES]
                enc = r.encoding or "utf-8"
            finally:
                r.close()
            try:
                body = buf.decode(enc, errors="replace")
            except LookupError:
                body = buf.decode("utf-8", errors="replace")
            return 200, body, url
        raise SiteError("too many redirects")

    def read_robots(self, base: str) -> bool:
        """True when robots.txt lets us in. 404 or 410 mean no rules; 401, 403, a server error or no answer mean we fetch nothing.
        Read once for each scheme, host and port."""
        if self._reading_robots:  # structural guard: reading robots.txt may never start another robots.txt read (a redirect chain must fail closed, not recurse)
            return False
        root = urllib.parse.urlsplit(base)
        key = _origin(root)
        url = f"{root.scheme}://{root.netloc}/robots.txt"
        self._reading_robots = True
        try:
            status, body, _ = self.get(url, any_type=True)
        except httpx.HTTPError:
            self.robots_state = "unreadable"
            return False
        finally:
            self._reading_robots = False
        rp = urllib.robotparser.RobotFileParser()
        if status in (404, 410):
            rp.parse([])
        elif status == 200:
            rp.parse((body or "").splitlines())
        else:
            self.robots_status = status
            self.robots_state = "refused" if status in (401, 403) else "unreadable"
            return False
        self.robots_map[key] = rp
        self.robots_state = "read"
        return True

    def allowed(self, url: str) -> bool:
        url = urllib.parse.urldefrag(url).url
        parsed = urllib.parse.urlsplit(url)
        key = _origin(parsed)
        if key not in self.robots_map:
            saved = self.robots_state
            try:
                ok = self.read_robots(url)
            except SiteError:
                ok = False
            self.robots_state = saved
            if not ok:
                return False
        policy = self.robots_map[key]
        if not policy.can_fetch(USER_AGENT, url):
            return False
        # Python 3.14 implicitly allows /robots.txt. For ordinary fetches, apply
        # the selected group's rules to that path too.
        find_entry = getattr(policy, "_find_entry", None)
        if find_entry and "?" not in url and urllib.parse.unquote(parsed.path) == "/robots.txt":
            entry = find_entry(USER_AGENT)
            return entry is None or entry.allowance("/robots.txt")
        return True


_SKIP_SEGMENTS = re.compile(r"^(news|press|blog|article|articles|post|posts|release|releases|insights?|case-stud(y|ies)|stories|story|events?|podcasts?|careers?|jobs?|portfolio|current-offers?|offers?)$", re.I)
_CONTACT_SEG = re.compile(r"^(contact|contact-us|contactus|get-in-touch|getintouch|reach-us|enquir(y|ies)|enquire|contact-?us)$", re.I)
_PITCH_SEG = re.compile(r"^(pitch|pitch-us|pitch-to-us|apply|apply-now|applications?|submit|submissions?|submit-your-pitch|founders?|entrepreneurs?|get-funded|funding-request|work-with-us)$", re.I)
_CONTACT_TEXT = re.compile(r"^(contact( us)?|get in touch|reach us|enquiries|enquire)\b", re.I)
_PITCH_TEXT = re.compile(r"^(pitch( to us| us)?|apply( now| for funding)?|submit( a| your)? (pitch|business plan|application)|for founders|founders|entrepreneurs|get funded|work with us)\b", re.I)


def page_kind(url: str, text: str = "") -> Optional[str]:
    """"contact", "pitch" or "about" for a link on the investor's own site, or None. Matched on whole path segments (and short link text),
    not loose words, so a press release, the homepage or a portfolio page is not offered as a contact or pitch page."""
    u = urllib.parse.urlsplit(url)
    segs = [x for x in u.path.split("/") if x]
    if not segs or any(_SKIP_SEGMENTS.match(x) for x in segs):
        return None
    text = " ".join(text.split())
    if any(_CONTACT_SEG.match(x) for x in segs) or (len(text) <= 30 and _CONTACT_TEXT.match(text)):
        return "contact"
    if any(_PITCH_SEG.match(x) for x in segs) or (len(text) <= 40 and _PITCH_TEXT.match(text)):
        return "pitch"
    if len(segs) == 1 and (_ABOUT_WORDS.search(segs[0]) or (len(text) <= 25 and _ABOUT_WORDS.search(text))):
        return "about"
    return None


def _phone_key(n: str) -> str:
    """Digits only, with a UK 0 or 00 44 prefix and "(0)" folded to 44, so +44 20 7946 0958 and 020 7946 0958 are one number."""
    d = re.sub(r"\(0\)", "", n)
    d = re.sub(r"\D", "", d)
    if d.startswith("0044"):
        d = d[2:]
    elif d.startswith("0"):
        d = "44" + d[1:]
    return d


def _rank_links(links: list, base_host: str, home: str) -> list:
    """Candidate pages on the same site: contact first, then pitch, then about and team. Each URL once, no files."""
    scored, seen = [], {home.rstrip("/")}
    for url, text in links:
        u = urllib.parse.urlsplit(url)
        if not _same_site((u.hostname or "").lower(), base_host) or re.search(r"\.(pdf|jpe?g|png|gif|svg|zip|docx?|xlsx?|mp4)$", u.path, re.I):
            continue
        key = url.rstrip("/")
        if key in seen:
            continue
        score = {"contact": 0, "pitch": 1, "about": 2}.get(page_kind(url, text))
        if score is None:
            continue
        seen.add(key)
        scored.append((score, len(url), url))
    return [u for _, _, u in sorted(scored)]


def find_site(investor: str, website, client: httpx.Client, resolve: Optional[Callable] = _default_resolve, sleep: Callable = time.sleep, until: Optional[float] = None) -> dict:
    out = {"investor": investor, "website": None, "status": "", "note": "", "pages_read": [], "emails": [], "phones": [], "linkedin_company": [], "x": [],
           "contact_pages": [], "submission_pages": [], "contact_form_pages": [], "protected_email_pages": []}
    try:
        home, host = clean_website(website)
    except SiteError as e:
        out.update(status="not read", note=str(e))
        return out
    out["website"] = home
    f = _Fetcher(client, resolve, sleep, host, until)
    later = []
    try:
        if not f.read_robots(home):
            if f.robots_state == "refused":  # often a bot shield blocking the request, not a policy written for this tool
                why = f"the site refuses our request for robots.txt (HTTP {f.robots_status}, often its bot protection rather than a rule for this tool)"
            else:
                why = "robots.txt could not be read" + (f" (status {f.robots_status})" if f.robots_status else "")
            out.update(status="not read", note=f"{why}, so nothing was fetched; open the site yourself and add its contact page by hand")
            return out
        if not f.allowed(home):
            out.update(status="not read", note="the site's robots.txt asks automated readers to stay out of its homepage, so nothing was fetched")
            return out
        queue, done, parsed, finals = [home], set(), [], set()
        while queue and len(out["pages_read"]) < MAX_PAGES:
            url = queue.pop(0)
            if url.rstrip("/") in done:
                continue
            done.add(url.rstrip("/"))
            if not f.allowed(url):
                out["pages_read"].append({"url": url, "status": "skipped (robots.txt)"})
                continue
            try:
                status, body, final = f.get(url)
            except SiteError as e:
                out["pages_read"].append({"url": url, "status": f"skipped ({e})"})
                if not parsed:
                    out.update(status="not read", note=str(e))
                    return out
                later.append(str(e))
                continue
            except httpx.HTTPError as e:
                if not parsed:
                    raise
                out["pages_read"].append({"url": url, "status": f"could not be read ({type(e).__name__})"})
                later.append(f"a page could not be reached ({type(e).__name__})")
                continue
            if body is None:
                out["pages_read"].append({"url": final, "status": f"HTTP {status}" if status != 200 else "not a web page"})
                if not parsed:
                    out.update(status="not read", note=f"the homepage answered HTTP {status}" if status != 200 else "the homepage is not a web page")
                    return out
                continue
            if final.rstrip("/") in finals:
                continue  # the same page reached by another address (for example with and without a trailing slash): listed and read once
            finals.add(final.rstrip("/"))
            out["pages_read"].append({"url": final, "status": "read"})
            pg = parse_page(body, final)
            parsed.append((final, pg))
            if len(parsed) == 1:
                cands = _rank_links(pg["links"], host, final)
                queue += cands[:MAX_PAGES - 1]
                if not cands:
                    root = urllib.parse.urlsplit(final)
                    queue += [f"{root.scheme}://{root.netloc}{p}" for p in _FALLBACK_PATHS[:MAX_PAGES - 1]]
        emails = {}
        for url, pg in parsed:
            for e in pg["emails"]:
                emails.setdefault(e, url)
            for ph in pg["phones"]:
                if all(_phone_key(ph) != _phone_key(x["number"]) for x in out["phones"]):
                    out["phones"].append({"number": ph, "source_url": url})
            out["linkedin_company"] += [x for x in pg["linkedin"] if x not in out["linkedin_company"]]
            out["x"] += [x for x in pg["x"] if x not in out["x"]]
            if pg["form"]:
                out["contact_form_pages"].append(url)
            if pg["protected_email"]:
                out["protected_email_pages"].append(url)
        for url, text in [lk for _, pg in parsed for lk in pg["links"]]:
            u = urllib.parse.urlsplit(url)
            if not _same_site((u.hostname or "").lower(), host):
                continue
            kind = page_kind(url, text)
            if kind == "contact":
                if url not in out["contact_pages"]:
                    out["contact_pages"].append(url)
            elif kind == "pitch" and url not in out["submission_pages"]:
                out["submission_pages"].append(url)
        out["contact_pages"], out["submission_pages"] = out["contact_pages"][:3], out["submission_pages"][:3]
        base_dom = host[4:] if host.startswith("www.") else host
        rows = []
        for e, src in emails.items():
            local, dom = e.split("@", 1)
            rows.append({"email": e, "kind": _kind(local), "same_domain": dom == base_dom or dom.endswith("." + base_dom), "source_url": src, "subdomain": dom != base_dom and dom.endswith("." + base_dom)})
        rows.sort(key=lambda r: (not r["same_domain"], r["kind"] != "generic", r["email"]))
        out["emails"], out["phones"] = rows[:MAX_EMAILS], out["phones"][:MAX_PHONES]
        found = any(out[k] for k in ("emails", "phones", "contact_pages", "submission_pages", "contact_form_pages", "linkedin_company", "x"))
        out["status"] = "found" if found else "nothing found"
        notes = []
        if later:
            notes.append(f"{len(later)} later page(s) were not read ({later[0]}); what was read before is kept")
        if not found:
            notes.append(f"{len(parsed)} page(s) read and none published an email, phone, contact page or form")
        if out["protected_email_pages"] and not out["emails"]:
            notes.append("the site hides its email behind its own protection script, which is not decoded here")
        if any(r["kind"] == "named" for r in out["emails"]):
            notes.append("named addresses are a person's: use them only for what the site publishes them for")
        if len(rows) > MAX_EMAILS:
            notes.append(f"{len(rows) - MAX_EMAILS} more address(es) not shown")
        out["note"] = "; ".join(notes)
        return out
    except SiteError as e:
        out.update(status="not read", note=str(e))
        return out
    except _Blocked:
        out.update(status="not read", note="the website does not resolve to a public internet address")
        return out
    except httpx.HTTPError as e:
        out.update(status="not read", note=f"the site could not be reached ({type(e).__name__})")
        return out
    except Exception as e:  # noqa: BLE001 - one odd site must never cost the other sites their results
        out.update(status="not read", note=f"this site could not be read ({type(e).__name__})")
        return out


def find_contacts(sites: list, client: Optional[httpx.Client] = None, resolve: Optional[Callable] = _default_resolve, sleep: Callable = time.sleep) -> dict:
    """sites: [{"investor": name, "website": url}]. Returns {"contacts": [...], "generated": date, "caveats": [...]}. One bad site never stops the others."""
    if not isinstance(sites, list) or not sites:
        raise ValueError("give at least one {investor, website} pair")
    if len(sites) > MAX_SITES:
        raise ValueError(f"at most {MAX_SITES} investors per run")
    for s in sites:
        if not isinstance(s, dict) or not isinstance(s.get("investor"), str) or not s["investor"].strip() or len(s["investor"]) > 200:
            raise ValueError("each site needs an investor name and a website")
    own = client is None
    client = client or make_client(resolve)
    out, seen = [], set()
    until = time.monotonic() + TOTAL_SECONDS
    try:
        for s in sites:
            name = " ".join(s["investor"].split())
            if time.monotonic() >= until:
                entry = {"investor": name, "website": None, "status": "not read", "note": "the run time limit was reached before this site", "pages_read": [], "emails": [], "phones": [],
                         "linkedin_company": [], "x": [], "contact_pages": [], "submission_pages": [], "contact_form_pages": [], "protected_email_pages": []}
            else:
                entry = find_site(name, s.get("website"), client, resolve, sleep, until)
            key = (entry["investor"].lower(), entry["website"])
            if key not in seen:
                seen.add(key)
                out.append(entry)
    finally:
        if own:
            client.close()
    return {"contacts": out, "generated": datetime.date.today().isoformat(), "caveats": list(CAVEATS)}


# -- supplied contacts (a9, hardened in a10): a saved find_contacts result handed to rank or drafts ---------------------

MAX_SUPPLIED = 200
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_SUPPLIED_EMAIL = re.compile(rf"[A-Za-z0-9](?:[A-Za-z0-9._%+'-]{{0,62}}[A-Za-z0-9])?@(?:{_LABEL}\.)+[A-Za-z]{{2,24}}")
_OWN_SITE_KEYS = ("contact_pages", "submission_pages", "contact_form_pages")
_URL_KEYS = ("contact_pages", "submission_pages", "contact_form_pages", "linkedin_company", "x")


def strip_unsafe(v, n: int = 300) -> str:
    """Text with control and invisible formatting characters (including bidi controls) removed, whitespace tidied, trimmed to n."""
    if not isinstance(v, str):
        return ""
    return " ".join("".join(" " if ch in "\r\n\t" else ch for ch in v if unicodedata.category(ch) not in ("Cc", "Cf", "Zl", "Zp") or ch in "\r\n\t").split())[:n]


def _s(v, n: int = 300) -> str:
    return strip_unsafe(v, n)


_BAD_TLDS = {"local", "internal", "localhost", "lan", "home", "corp", "test", "invalid", "arpa", "onion", "intranet", "private", "localdomain"}
_INVISIBLE = ("Cc", "Cf", "Zl", "Zp", "Zs")


def _bad_domain(dom: str) -> bool:
    labels = dom.lower().split(".")
    return (labels[-1] in _BAD_TLDS or "localhost" in labels or any(l.startswith("xn--") for l in labels)
            or sum(l.isdigit() for l in labels[:4]) >= 4 or all(l.isdigit() for l in labels[:-1]))


def _valid_email(e) -> bool:
    if not (isinstance(e, str) and len(e) <= 254 and _SUPPLIED_EMAIL.fullmatch(e) is not None and ".." not in e):
        return False
    local, dom = e.rsplit("@", 1)
    return "%" not in local and not _bad_domain(dom)


def _http(u) -> Optional[str]:
    """A plain public web address (clean_website rules: no login, IP, local name or odd port) with a scheme, or None. Control, invisible and bidi characters refuse it."""
    if not isinstance(u, str) or not u.startswith(("http://", "https://")) or len(u) > 500 or any(unicodedata.category(ch) in _INVISIBLE for ch in u):
        return None
    try:
        clean_website(u[:300]) if len(u) <= 300 else (_ for _ in ()).throw(SiteError("long"))
    except SiteError:
        return None
    return u


def _host_of(u) -> str:
    try:
        return (urllib.parse.urlsplit(u).hostname or "").lower() if isinstance(u, str) else ""
    except ValueError:
        return ""


def _on_domain(host: str, base: str) -> bool:
    """host is base or a subdomain of it (a leading www. is ignored on the base)."""
    base = base[4:] if base.startswith("www.") else base
    return bool(host and base) and (host == base or host.endswith("." + base))


def _list(v) -> list:
    return v if isinstance(v, list) else []


def best_email(emails) -> Optional[dict]:
    """The email to suggest: on the investor's own domain first, then generic before named, then as listed. Not simply the first in the file."""
    ems = [e for e in _list(emails) if isinstance(e, dict) and isinstance(e.get("email"), str) and not _never_suggest(e["email"])]
    return min(enumerate(ems), key=lambda t: (t[1].get("same_domain") is not True, _is_press(t[1]["email"]), t[1].get("kind") != "generic", t[0]))[1] if ems else None


_NEVER_SUGGEST = {"noreply", "donotreply", "abuse", "dpo", "privacy", "gdpr", "dataprotection", "security", "billing", "unsubscribe", "complaints", "complaint",
                  "postmaster", "mailerdaemon", "webmaster", "legal", "compliance", "careers", "jobs", "recruitment", "hr"}  # compared with dots, dashes and underscores removed
_NEVER_PREFIX = ("noreply", "donotreply", "dpo", "privacy")  # noreply-alerts@, privacyteam@


def _never_suggest(addr) -> bool:
    """Mailboxes that are not for a pitch (no-reply, abuse, data protection, privacy) are never suggested as the best email."""
    return str(addr).split("@", 1)[0].lower().split("+")[0].replace(".", "").replace("-", "").replace("_", "") in _NEVER_SUGGEST or str(addr).split("@", 1)[0].lower().replace(".", "").replace("-", "").replace("_", "").startswith(_NEVER_PREFIX)


_PRESS_LOCALS = {"press", "pressoffice", "pressteam", "pr", "media", "mediarelations", "media-relations", "presse", "news", "communications", "comms", "marketing", "editor", "editorial"}


def _is_press(addr) -> bool:
    """A press or media mailbox is for journalists, so it is the last choice for a pitch."""
    local = str(addr).split("@", 1)[0].lower().replace(".", "-").replace("_", "-")
    return local in _PRESS_LOCALS or local.startswith(("press-", "media-", "pr-"))


def sanitise_contacts(obj) -> list:
    """Rows from a saved contact-finder result, copied field by field. The file is outside data: only known fields of the expected type are kept,
    each email must be exactly one plain address, links must be public web addresses, control and bidi characters are removed and text is trimmed.
    Raises ValueError when it is not a contact-finder result."""
    if not isinstance(obj, dict) or not isinstance(obj.get("contacts"), list):
        raise ValueError("the contacts file must be a result saved by the contacts command (a JSON object with a contacts list)")
    out = []
    for c in obj["contacts"][:MAX_SUPPLIED]:
        if not isinstance(c, dict) or not _s(c.get("investor"), 200):
            continue
        row = {"investor": _s(c["investor"], 200), "website": _http(c.get("website")), "status": _s(c.get("status"), 40), "note": _s(c.get("note"), 400)}
        base = _host_of(row["website"]) if row["website"] else ""
        row["emails"], dropped = [], 0
        for e in _list(c.get("emails"))[:MAX_EMAILS]:
            if not (isinstance(e, dict) and _valid_email(e.get("email"))):
                dropped += 1
                continue
            local, dom = e["email"].rsplit("@", 1)
            src = _http(e.get("source_url"))
            if src and not _on_domain(_host_of(src), base):
                src = None  # a page on another site is not evidence for this site's address
            # same_domain and kind are worked out here from the row's own website and the address: the supplied flags are ignored
            row["emails"].append({"email": e["email"], "kind": _kind(local), "same_domain": _on_domain(dom.lower(), base), "source_url": src,
                                 "subdomain": _on_domain(dom.lower(), base) and dom.lower() != (base[4:] if base.startswith("www.") else base)})
        row["dropped"] = dropped
        row["phones"] = [{"number": _s(p["number"], 40)} for p in _list(c.get("phones"))[:MAX_PHONES] if isinstance(p, dict) and isinstance(p.get("number"), str) and re.fullmatch(r"[0-9+()\s.-]{5,30}", p["number"])]
        for k in _URL_KEYS:
            urls = [u for u in (_http(x) for x in _list(c.get(k))[:3]) if u]
            if k in _OWN_SITE_KEYS:
                urls = [u for u in urls if base and _on_domain(_host_of(u), base)]  # a contact or pitch page must be on the investor's own site
            elif k == "linkedin_company":
                urls = [u for u in urls if _on_domain(_host_of(u), "linkedin.com")]
            elif k == "x":
                urls = [u for u in urls if _on_domain(_host_of(u), "x.com") or _on_domain(_host_of(u), "twitter.com")]
            row[k] = urls
        out.append(row)
    return out


def duplicate_rows(rows: list) -> list:
    """Names of supplied rows ignored because an earlier row had the same name: the first one wins."""
    from .normalise import normalise_name
    seen, out = set(), []
    for r in rows:
        k = normalise_name(r["investor"])
        if k in seen:
            out.append(r["investor"])
        seen.add(k)
    return out


_GP_WORDS = re.compile(r"\b(GPGP|GP|GENERAL PARTNER|ACTING AS|NOMINEES?|TRUSTEES?|MANAGER|MANAGEMENT|CARRY)\b")


def match_contacts(rows: list, investors: list) -> tuple:
    """(rows for investors in this export, in rank order; names that matched no investor). An exact normalised name match comes first.
    A supplied name may also match ranked investors whose names begin with it as whole words (a manager's short name), but only when they
    are all members of one real fund family (a family key shared by two or more ranked investors). A single company that merely starts with the
    same word never matches. The longest supplied name is tried first. The row goes to a non-general-partner member of the family when there is
    one (else the top ranked), and the note says which entity it went to."""
    from .normalise import normalise_name
    from .analysis import family_key
    by = {}
    for r in rows:
        by.setdefault(normalise_name(r["investor"]), r)  # a duplicate name: the first row wins (duplicate_rows lists the rest)
    names = [(inv, normalise_name(inv.get("investor") or "")) for inv in investors]
    fkeys = [family_key(inv.get("investor") or inv.get("normalised")) for inv, _ in names]
    members = {}
    for fk in fkeys:
        if fk:
            members[fk] = members.get(fk, 0) + 1
    chosen, used_rows = {}, set()
    for i, (inv, k) in enumerate(names):
        if k in by and k not in used_rows:
            used_rows.add(k)
            chosen[i] = (by[k], False)
    for k in sorted((k for k in by if k not in used_rows and k), key=lambda k: -len(k)):
        cands = [i for i, (inv, nk) in enumerate(names) if i not in chosen and nk.startswith(k + " ")]
        real = [i for i in cands if fkeys[i] is not None]  # only funds with a family key can be members
        fks = {fkeys[i] for i in real}
        if real and len(fks) == 1 and members.get(next(iter(fks)), 0) >= 2 and all(fkeys[i] is not None or _GP_WORDS.search(names[i][1]) for i in cands):
            # a candidate with no family key vetoes the match unless it looks like the family's general partner or manager entity
            pick = next((i for i in real if not _GP_WORDS.search(names[i][1])), real[0])
            used_rows.add(k)
            chosen[pick] = (by[k], True)
        elif len(cands) == 1 and len(k.split()) >= 2:
            # a full manager name (two or more words) that starts exactly one ranked investor's name is that investor; a one-word stem is too loose
            used_rows.add(k)
            chosen[cands[0]] = (by[k], False)
    kept = []
    for i in sorted(chosen):
        r, fam = chosen[i]
        row = {**r, "investor": names[i][0]["investor"]}
        if fam:
            row["matched_by"] = "fund family"
            row["note"] = ("matched by fund family: you supplied \"" + r["investor"] + "\" and it went to " + pretty_name(names[i][0]["investor"]) + ". " + (r.get("note") or "")[:1].upper() + (r.get("note") or "")[1:]).strip()
        kept.append(row)
    return kept, [r["investor"] for r in rows if normalise_name(r["investor"]) not in used_rows]


def pretty_name(n: str) -> str:
    from .analysis import pretty
    return pretty(n)
