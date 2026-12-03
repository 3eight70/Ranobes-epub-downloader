import argparse
import re
import socket
import sqlite3
import subprocess
import sys
import time
import warnings
from collections import deque
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from getpass import GetPassWarning, getpass
from html import escape
from importlib.util import find_spec
from math import ceil, isfinite
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import NamedTuple
from urllib.parse import urljoin, urlsplit, urlunsplit
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

import requests
from bs4 import BeautifulSoup, Comment
from ebooklib import epub

try:
    from win32ctypes.pywin32 import pywintypes, win32cred
except ImportError:
    win32cred = None


HOSTS = {f"{prefix}ranobes.{tld}" for prefix in ("", "www.") for tld in ("net", "top", "com")}
ENGLISH_HOSTS = ("ranobes.top", "ranobes.net")
CHAPTER_BATCH_SIZE = 5
NOVEL_PATH = re.compile(r"/(?:novels|ranobe)/(\d+)(?:-([^/]+))?\.html/?")
CHAPTER_PATH = re.compile(r"/[^/]+-(\d+)/\d+\.html/?")
LEGACY_RUSSIAN_CHAPTER = re.compile(r"/chapters/([^/]+)/\d+(?:-\d+)?\.html/?")
DEFAULT_DELAY = 3.0
SSH_STARTUP_TIMEOUT = 120
EPUB_DIRECTORY = Path(__file__).resolve().parent / "epub"
PROGRESS_SUFFIX = ".progress.sqlite3"
CONTINUATION_SUFFIX = " - продолжение"
CHAPTER_LABEL = re.compile(
    r"(?:(?P<book>(?:Book|Volume|Vol\.?|Книга|Том)\s+\d+)(?:\s*[.:,–—-]\s*|\s+))?"
    r"(?P<chapter>(?:Chapter|Глава)\s+\d+(?:\.\d+)?)",
    re.I,
)
LAST_CHAPTER_SOURCE_ID = "ranobes-last-chapter"
RETRYABLE = {429, 500, 502, 503, 504}
RETRY_AFTER_STATUSES = RETRYABLE | {403}
BROWSER_CHECK = re.compile(
    r"<(?:title|h[12])\b[^>]*>\s*(?:Just a moment|(?:Human|Browser) verification|"
    r"(?:Please )?Verify (?:that )?you are (?:a )?human|Security (?:check|verification)|CAPTCHA|"
    r"Проверка (?:браузера|безопасности)|Подтвердите, что вы человек|"
    r"Выберите похож(?:ую картинку|ее изображение))(?=[\s.!…|<])",
    re.I,
)
LOGIN_FORM = 'form.login_form:has(input[name="login_password"])'
SESSION_HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
}
UI_LANGUAGE = "en"


class ScraperError(Exception):
    pass


def ui(english, russian):
    return russian if UI_LANGUAGE == "ru" else english


def domain(url):
    return urlsplit(url).netloc.lower().removeprefix("www.")


def site_host(url):
    host = domain(url)
    return "ranobes.net" if host == "ranobes.top" else host


def chapter_match(parts):
    return CHAPTER_PATH.fullmatch(parts.path) or (
        LEGACY_RUSSIAN_CHAPTER.fullmatch(parts.path) if site_host(parts.geturl()) == "ranobes.com" else None
    )


def novel_match(parts):
    match = NOVEL_PATH.fullmatch(parts.path)
    if match and (not parts.path.startswith("/ranobe/") or site_host(parts.geturl()) == "ranobes.com"):
        return match
    return None


def browser_check(response):
    return (
        response.headers.get("cf-mitigated", "").lower() == "challenge"
        or BROWSER_CHECK.search(response.content[:65536].decode("utf-8", errors="replace")) is not None
    )


def mirror_refused(url, status):
    return status == 403 and domain(url) in ENGLISH_HOSTS


def input_url(value):
    value = value.strip().strip('<>"\'').replace("\\", "")
    if "://" not in value:
        value = "https://" + value
    try:
        parts = urlsplit(value)
    except ValueError as error:
        raise ScraperError(ui("Invalid Ranobes URL.", "Некорректная ссылка Ranobes.")) from error
    chapter = chapter_match(parts)
    match = chapter or novel_match(parts)
    if parts.scheme not in {"http", "https"} or parts.netloc.lower() not in HOSTS or not match:
        raise ScraperError(ui(
            "Enter a novel or chapter URL from ranobes.net, ranobes.top, or ranobes.com.",
            "Вставьте ссылку на роман или главу с ranobes.net, ranobes.top или ranobes.com.",
        ))
    return urlunsplit(("https", parts.netloc.lower(), parts.path, "", "")), match[1], chapter is not None


def response_retry_delay(response):
    value = response.headers.get("Retry-After", "").strip()
    if not value or response.status_code not in RETRY_AFTER_STATUSES:
        return None
    try:
        if value.isascii() and value.isdecimal():
            delay = float(value)
            return delay if isfinite(delay) else None
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return max(0, (date - datetime.now(timezone.utc)).total_seconds())
    except (ValueError, OverflowError):
        return None


def retry_after_error(url, delay, reason="Retry-After"):
    seconds = ceil(delay)
    return ScraperError(ui(f"{reason}: server asks to retry in {seconds}s. URL: {url}",
                           f"{reason}: сервер просит повторить через {seconds} с. Адрес: {url}"))


class Site:
    def __init__(self, session, interval=DEFAULT_DELAY):
        self.session = session
        self.interval = interval
        self.last_request = float("-inf")
        self.retry_until = {}

    def check_retry_after(self, url):
        remaining = self.retry_until.get(domain(url), 0) - time.monotonic()
        if remaining > 0:
            raise retry_after_error(url, remaining)

    def remember_retry_after(self, response):
        delay = response_retry_delay(response)
        if delay is not None and delay > 0:
            host = domain(response.url)
            self.retry_until[host] = max(self.retry_until.get(host, 0), time.monotonic() + delay)
        return delay

    def wait_for_request(self):
        wait = self.interval - (time.monotonic() - self.last_request)
        if wait > 0:
            time.sleep(wait)
        self.last_request = time.monotonic()

    def fetch(self, url):
        return self.session.get(url, timeout=(10, 30))

    def get(self, url):
        self.check_retry_after(url)
        for attempt in range(1, 4):
            self.wait_for_request()
            delay = 2 ** attempt
            try:
                response = self.fetch(url)
            except requests.exceptions.SSLError as error:
                raise ScraperError(ui(f"TLS error for {url}: {error}", f"Ошибка TLS для {url}: {error}")) from error
            except (requests.Timeout, requests.ConnectionError) as error:
                reason = ui(f"Connection error ({error})", f"Ошибка соединения ({error})")
            except requests.RequestException as error:
                raise ScraperError(ui(f"Request failed for {url}: {error}", f"Ошибка запроса {url}: {error}")) from error
            else:
                status = response.status_code
                reason = f"HTTP {status}"
                server_delay = self.remember_retry_after(response)
                if server_delay is not None and (status == 403 or server_delay > 60 or attempt == 3):
                    raise retry_after_error(response.url, server_delay, reason)
                if server_delay is None and not mirror_refused(url, status) and browser_check(response):
                    raise ScraperError(ui(
                        f"HTTP {status}: Ranobes requires browser verification. URL: {response.url}\n"
                        "Run again with --browser and the same source URL and EPUB options.",
                        f"HTTP {status}: Ranobes запрашивает проверку браузера. Адрес: {response.url}\n"
                        "Повторите запуск с --browser, той же исходной ссылкой и теми же параметрами EPUB.",
                    ))
                if status < 400:
                    return response
                if status in {401, 403, 404, 410, 451}:
                    detail = (ui("page unavailable", "страница недоступна по этому адресу") if status in {404, 410}
                              else ui("access restricted", "сайт ограничил доступ"))
                    raise ScraperError(f"{reason}: {detail}. {response.url}")
                if status not in RETRYABLE:
                    raise ScraperError(f"{reason}: {response.url}")
                if server_delay is not None:
                    delay = server_delay
            if attempt < 3:
                wait = max(delay, self.interval - (time.monotonic() - self.last_request))
                print(ui(f"{reason}. Retrying in {wait:.1f}s: {url}", f"{reason}. Повтор через {wait:.1f} с: {url}"), file=sys.stderr)
                time.sleep(wait)
        raise ScraperError(f"{reason}: {url}")

    def page(self, url):
        response = self.get(url)
        if domain(response.url) != domain(url):
            raise ScraperError(ui(f"Ranobes redirected to a different site: {response.url}",
                                  f"Ranobes перенаправил запрос на другой сайт: {response.url}"))
        return BeautifulSoup(response.content, "html.parser"), response.url


class BrowserResponse(NamedTuple):
    status_code: int
    headers: dict
    url: str
    content: bytes


class BrowserSite(Site):
    def __init__(self, tab, interval, browser_error):
        super().__init__(None, interval)
        self.tab = tab
        self.browser_error = browser_error

    def fetch(self, url):
        documents = deque()
        requested_path = urlsplit(url).path.rstrip("/")

        def remember(response):
            if domain(response.url) != domain(url):
                return
            if not 200 <= response.status < 300 and response.status not in RETRY_AFTER_STATUSES:
                return
            request = response.request
            if not request.is_navigation_request() or request.frame != self.tab.main_frame:
                return
            while request is not None:
                address = urlsplit(request.url)
                if address.hostname in HOSTS and address.path.rstrip("/") == requested_path:
                    documents.append(response)
                    return
                request = request.redirected_from

        self.tab.on("response", remember)
        try:
            page = self.tab.goto(url, wait_until="domcontentloaded", timeout=30_000)
            if page is None:
                raise ScraperError(ui(f"The browser did not receive a page: {url}", f"Браузер не получил страницу: {url}"))
            response = self.read_response(page)
            if (domain(response.url) != domain(url) or mirror_refused(url, response.status_code)
                    or response_retry_delay(response) is not None or not browser_check(response)):
                return response
            print(ui(f"Download paused for Ranobes verification: {url}",
                     f"Загрузка приостановлена для проверки Ranobes: {url}"), flush=True)
            print(
                ui("Complete verification in the open tab. If it stays on the confirmation page, open the URL above in the same tab.",
                   "Пройдите проверку в открытой вкладке. Если сайт оставит вкладку на экране подтверждения, "
                   "откройте указанный адрес в этой же вкладке."),
                flush=True,
            )
            while True:
                if not documents:
                    self.tab.wait_for_timeout(500)
                    continue
                loaded = documents.popleft()
                if loaded is page:
                    continue
                response = self.read_response(loaded)
                if mirror_refused(url, response.status_code) or response_retry_delay(response) is not None:
                    self.last_request = time.monotonic()
                    return response
                if response.status_code < 300 and not browser_check(response):
                    self.last_request = time.monotonic()
                    print(ui("Page opened. Resuming download.", "Страница открылась. Продолжаю загрузку."), flush=True)
                    return response
        except self.browser_error as error:
            raise ScraperError(ui(f"Could not load the page in the browser: {url}. {error}",
                                  f"Не удалось загрузить страницу в браузере: {url}. {error}")) from error
        finally:
            self.tab.remove_listener("response", remember)

    def read_response(self, response):
        headers = requests.structures.CaseInsensitiveDict(response.all_headers())
        content = b"" if headers.get("cf-mitigated", "").lower() == "challenge" else response.body()
        return BrowserResponse(response.status, headers, response.url, content)


@contextmanager
def open_ssh_tunnel(destination):
    if destination is None:
        yield None
        return

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        address = listener.getsockname()
    proxy = f"{address[0]}:{address[1]}"
    print(ui(f"Connecting to SSH server {destination}.", f"Подключаюсь к SSH-серверу {destination}."), flush=True)
    try:
        process = subprocess.Popen([
            "ssh", "-N", "-T", "-D", proxy,
            "-o", "ExitOnForwardFailure=yes", "-o", "ConnectTimeout=15",
            "-o", "ControlPath=none", "-o", "ForkAfterAuthentication=no", "--", destination,
        ])
    except FileNotFoundError as error:
        raise ScraperError(ui("OpenSSH client not found. Make sure ssh is on PATH.",
                              "Клиент OpenSSH не найден. Убедитесь, что ssh доступен через PATH.")) from error

    try:
        deadline = time.monotonic() + SSH_STARTUP_TIMEOUT
        while time.monotonic() < deadline:
            exit_code = process.poll()
            if exit_code is not None:
                raise ScraperError(ui(f"SSH exited with code {exit_code} before the tunnel was ready.",
                                      f"SSH завершился с кодом {exit_code} до открытия туннеля."))
            try:
                with socket.create_connection(address, timeout=0.25):
                    break
            except OSError:
                time.sleep(0.1)
        else:
            raise ScraperError(ui(f"SSH tunnel did not open within {SSH_STARTUP_TIMEOUT} seconds.",
                                  f"SSH-туннель не открылся за {SSH_STARTUP_TIMEOUT} с."))
        yield proxy
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


@contextmanager
def open_site(use_browser, interval, proxy=None):
    if not use_browser:
        with requests.Session() as session:
            session.headers.update(SESSION_HEADERS)
            if proxy is not None:
                session.trust_env = False
                session.proxies.update(http=f"socks5h://{proxy}", https=f"socks5h://{proxy}")
            yield Site(session, interval)
        return

    try:
        from playwright.sync_api import Error as BrowserError, sync_playwright
    except ImportError as error:
        raise ScraperError(ui("Install Playwright for --browser with python -m pip install playwright.",
                              "Для --browser установите Playwright командой python -m pip install playwright.")) from error
    try:
        with sync_playwright() as playwright:
            browser_proxy = {"server": f"socks5://{proxy}"} if proxy is not None else None
            for channel in ("msedge", "chrome"):
                try:
                    browser = playwright.chromium.launch(channel=channel, headless=False, proxy=browser_proxy)
                    break
                except BrowserError:
                    continue
            else:
                raise ScraperError(ui("Could not start Microsoft Edge or Google Chrome for --browser.",
                                      "Не удалось открыть Microsoft Edge или Google Chrome для режима --browser."))
            try:
                yield BrowserSite(browser.new_page(), interval, BrowserError)
            finally:
                if browser.is_connected():
                    browser.close()
    except BrowserError as error:
        raise ScraperError(ui(f"Browser mode failed: {error}", f"Браузерный режим завершился с ошибкой: {error}")) from error


def account_signed_in(page):
    return page.select_one('a[href*="logout" i], [data-logout]') or (
        not page.select_one(LOGIN_FORM) and page.select_one("#dle-content")
    )


def browser_sign_in(site, home):
    page, _ = site.page(home)
    while not account_signed_in(page):
        input(ui(f"Sign in to {domain(home)} in the open browser, then press Enter here. ",
                 f"Войдите на {domain(home)} в открытом браузере, затем нажмите Enter здесь. "))
        page, _ = site.page(home)
    print(ui("Signed in to Ranobes.", "Вход в Ranobes подтверждён."))


CREDENTIAL_TARGET = "Ranobes-Scraper:ranobes.net"
LEGACY_TOP_CREDENTIAL_TARGET = "Ranobes-Scraper:ranobes.top"


def stored_login(target=CREDENTIAL_TARGET):
    if win32cred is None:
        return None
    try:
        entry = win32cred.CredRead(target, win32cred.CRED_TYPE_GENERIC)
        return entry["UserName"], entry["CredentialBlob"].decode("utf-16-le")
    except (pywintypes.error, UnicodeError) as error:
        if getattr(error, "winerror", None) == 1168:
            return None
        print(ui("Could not read the login from Windows Credential Manager.",
                 "Не удалось прочитать данные входа из Диспетчера учётных данных Windows."), file=sys.stderr)
        return None


def save_login(login, password, target=CREDENTIAL_TARGET):
    try:
        win32cred.CredWrite({
            "Type": win32cred.CRED_TYPE_GENERIC,
            "TargetName": target,
            "UserName": login,
            "CredentialBlob": password,
            "Persist": win32cred.CRED_PERSIST_LOCAL_MACHINE,
        }, 0)
    except pywintypes.error:
        print(ui("Could not save the login in Windows Credential Manager.",
                 "Не удалось сохранить данные входа в Диспетчере учётных данных Windows."), file=sys.stderr)
        return False
    print(ui("Login saved in Windows Credential Manager.", "Данные входа сохранены в Диспетчере учётных данных Windows."))
    return True


def prompt_login(host):
    login = input(ui(f"{host} username: ", f"Логин {host}: ")).strip()
    with warnings.catch_warnings():
        warnings.simplefilter("error", GetPassWarning)
        try:
            password = getpass(ui("Ranobes password: ", "Пароль Ranobes: "))
        except GetPassWarning as error:
            raise ScraperError(ui("Use PowerShell for hidden password input.",
                                  "Откройте PowerShell для скрытого ввода пароля.")) from error
    if not login or not password:
        raise ScraperError(ui("Enter both a username and a password.", "Для входа укажите логин и пароль."))
    return login, password


class LoginCredentials:
    def __init__(self, url, remember_login):
        host = site_host(url)
        self.target = f"Ranobes-Scraper:{host}"
        self.label = " / ".join(ENGLISH_HOSTS) if self.target == CREDENTIAL_TARGET else host
        self.needs_save = remember_login
        self.from_storage = False
        self.pair = None

    def get(self):
        if self.pair is None:
            saved = None
            if not self.needs_save:
                saved = stored_login(self.target)
                if saved is None and self.target == CREDENTIAL_TARGET:
                    saved = stored_login(LEGACY_TOP_CREDENTIAL_TARGET)
            self.from_storage = saved is not None
            self.pair = saved if self.from_storage else prompt_login(self.label)
        return self.pair

    def save(self):
        if self.needs_save and save_login(*self.pair, self.target):
            self.needs_save = False


def sign_in(site, home, credentials):
    page, base = site.page(home)
    form = page.select_one(LOGIN_FORM)
    if form is None or form.get("method", "").lower() != "post":
        raise ScraperError(ui("The Ranobes sign-in form is unavailable.", "Обычная форма входа Ranobes недоступна."))
    action = urljoin(base, form.get("action") or base)
    target = urlsplit(action)
    if target.scheme != "https" or target.netloc.lower() not in HOSTS or target.netloc.lower() != urlsplit(base).netloc.lower():
        raise ScraperError(ui("The sign-in form points to a different site.", "Адрес формы входа отличается от адреса Ranobes."))

    login, password = credentials.get()
    data = {field["name"]: field.get("value", "") for field in form.select('input[type="hidden"][name]')}
    data.update(login_name=login, login_password=password)
    origin = urlunsplit((target.scheme, target.netloc, "", "", ""))
    site.check_retry_after(action)
    try:
        response = site.session.post(
            action, data=data, headers={"Origin": origin, "Referer": base},
            timeout=(10, 30), allow_redirects=False,
        )
    except requests.RequestException as error:
        raise ScraperError(ui("Could not submit the Ranobes sign-in form.", "Не удалось отправить форму входа Ranobes.")) from error
    delay = site.remember_retry_after(response)
    if delay is not None:
        raise retry_after_error(response.url, delay, f"HTTP {response.status_code}")
    if browser_check(response):
        raise ScraperError(ui("Ranobes requires verification during sign-in. Run again with --browser.",
                              "Ranobes запросил проверку при входе. Повторите запуск с --browser."))
    if response.status_code >= 400:
        raise ScraperError(ui(f"Ranobes sign-in failed with HTTP {response.status_code}.",
                              f"Вход в Ranobes завершился ошибкой HTTP {response.status_code}."))
    site.last_request = time.monotonic()
    account, _ = site.page(base)
    if not account_signed_in(account):
        if credentials.from_storage:
            raise ScraperError(ui("Ranobes did not accept the saved login. Run again with --save-login.",
                                  "Ranobes не подтвердил сохранённый вход. Повторите запуск с --save-login."))
        raise ScraperError(ui("Ranobes did not confirm sign-in. Check your username and password in a browser.",
                              "Ranobes не подтвердил вход. Проверьте логин и пароль в браузере."))
    print(ui("Signed in to Ranobes.", "Вход в Ranobes подтверждён."))
    credentials.save()


class BookSource:
    def __init__(self, site, authenticate=None):
        self.site = site
        self.authenticate = authenticate
        self.signed_in = set()
        self.fallback_host = None

    def load(self, url, read_page, position=1, cached=None):
        if domain(url) not in ENGLISH_HOSTS:
            return self.load_page(url, read_page, cached)

        parts = urlsplit(url)._replace(scheme="https")
        batch = (position - 1) // CHAPTER_BATCH_SIZE
        preferred = self.fallback_host or ENGLISH_HOSTS[batch % len(ENGLISH_HOSTS)]
        alternate = ENGLISH_HOSTS[1] if preferred == ENGLISH_HOSTS[0] else ENGLISH_HOSTS[0]
        try:
            return self.load_page(parts._replace(netloc=preferred).geturl(), read_page, cached)
        except ScraperError as error:
            try:
                result = self.load_page(parts._replace(netloc=alternate).geturl(), read_page, cached)
            except ScraperError as alternate_error:
                raise ScraperError(f"{preferred}: {error}\n{alternate}: {alternate_error}") from alternate_error
            self.fallback_host = alternate
            print(ui(f"Switched to {alternate}. {preferred}: {error}",
                     f"Переключаюсь на {alternate}. {preferred}: {error}"), file=sys.stderr, flush=True)
            return result

    def load_page(self, url, read_page, cached):
        host = domain(url)
        if self.authenticate is not None and host not in self.signed_in:
            self.authenticate(urljoin(url, "/"))
            self.signed_in.add(host)
        page, base = cached if cached is not None and domain(cached[1]) == host else self.site.page(url)
        if host in ENGLISH_HOSTS and CHAPTER_PATH.fullmatch(urlsplit(url).path) and chapter_key(url) != chapter_key(base):
            raise ScraperError(ui(f"Expected the requested chapter: {url}. Received: {base}",
                                  f"Вместо запрошенной главы {url} открылась страница {base}"))
        return read_page(page, base)


def text_of(element):
    return element.get_text(" ", strip=True) if element else ""


def clean_content(element):
    for comment in element.find_all(string=lambda value: isinstance(value, Comment)):
        comment.extract()
    for tag in element.select("script, style, iframe, svg, noscript, template, [hidden], [aria-hidden=true]"):
        if tag.parent is not None:
            tag.decompose()
    allowed = {
        "p", "div", "br", "hr", "b", "strong", "i", "em", "u", "s", "del", "sub", "sup",
        "blockquote", "ol", "ul", "li", "pre", "code", "h2", "h3", "h4", "ruby", "rt", "rp",
    }
    for tag in element.find_all(True):
        if tag.name in allowed:
            tag.attrs.clear()
        else:
            tag.unwrap()
    return element.decode_contents().replace("\u0000", "")


def first_chapter(page, base, novel_id):
    path = f"/chapters/{novel_id}/first"
    for link in page.select("a[href]"):
        address = urljoin(base, link["href"])
        target = urlsplit(address)
        if (target.scheme in {"http", "https"} and target.netloc.lower() in HOSTS
                and site_host(address) == site_host(base) and target.path.rstrip("/") == path):
            return target._replace(fragment="").geturl()
        if text_of(link).casefold() in {"start reading", "начать чтение", "начало"}:
            address = chapter_address(address, novel_id, base)
            if address:
                return address
    raise ScraperError(ui(f"No start-reading link on the novel page: {base}", f"На странице романа не найдена ссылка на первую главу: {base}"))


def read_novel(page, base, novel_id, find_first):
    heading = page.select_one("h1.title, h1")
    if heading:
        for label in heading.select(".subtitle, [hidden]"):
            if label.parent is not None:
                label.decompose()
    title = text_of(heading)
    if not title:
        raise ScraperError(ui(f"Could not determine the novel's title: {base}", f"Не удалось определить название романа: {base}"))
    first = first_chapter(page, base, novel_id) if find_first else None
    return page, base, title, first


def chapter_address(url, novel_id, novel_url=None):
    parts = urlsplit(url)
    match = chapter_match(parts)
    if parts.scheme not in {"http", "https"} or parts.netloc.lower() not in HOSTS or not match:
        return None
    valid_ids = {novel_id}
    if novel_url:
        if site_host(url) != site_host(novel_url):
            return None
        novel = novel_match(urlsplit(novel_url))
        if novel:
            valid_ids.update(novel.groups())
    if match[1] in valid_ids:
        return input_url(url)[0]
    return None


def chapter_novel(page, base, novel_id):
    for link in page.select('a[href*="/novels/"], a[href*="/ranobe/"]'):
        address = urljoin(base, link["href"])
        match = novel_match(urlsplit(address))
        if match and novel_id in match.groups() and chapter_address(base, novel_id, address):
            return input_url(address)[0]
    raise ScraperError(ui(f"No matching novel link on the chapter page: {base}", f"На странице главы не найдена ссылка на этот роман: {base}"))


def chapter_key(url):
    return urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]


def next_chapter(page, base, novel_id, novel_url=None):
    links = page.select('a[href][rel~="next"], link[href][rel~="next"]')
    for link in page.select("a[href]"):
        labels = (text_of(link), link.get("title", ""), link.get("aria-label", ""))
        if any(" ".join(label.split()).strip(" »›→").casefold() in {
            "next", "next chapter", "go to next chapter", "вперёд", "вперед", "следующая глава",
        } for label in labels):
            links.append(link)
    for link in links:
        address = chapter_address(urljoin(base, link["href"]), novel_id, novel_url)
        if address and site_host(address) == site_host(base):
            return address
    return None


def make_page(title, filename, content, language="en"):
    page = epub.EpubHtml(title=title, file_name=filename, lang=language)
    page.content = f"<h1>{escape(title)}</h1>\n{content}"
    return page


def add_cover(book, site, cover, base):
    if cover is None:
        return
    source = cover.get("data-src") or cover.get("src")
    if not source:
        return
    url = urljoin(base, source)
    if urlsplit(url).scheme != "https":
        return
    try:
        content = site.get(url).content
    except ScraperError as error:
        print(ui(f"Cover skipped. {error}", f"Обложка пропущена. {error}"), file=sys.stderr)
        return
    if content.startswith(b"\xff\xd8\xff"):
        book.set_cover("cover.jpg", content)
    elif content.startswith(b"\x89PNG\r\n\x1a\n"):
        book.set_cover("cover.png", content)
    elif content.startswith((b"GIF87a", b"GIF89a")):
        book.set_cover("cover.gif", content)


def prepare_progress(database, selection, latest):
    database.executescript("""
        CREATE TABLE IF NOT EXISTS download (
            id INTEGER PRIMARY KEY CHECK (id = 1), selection TEXT NOT NULL, latest TEXT
        );
        CREATE TABLE IF NOT EXISTS chapters (
            position INTEGER PRIMARY KEY, chapter_key TEXT NOT NULL UNIQUE,
            next_url TEXT, title TEXT NOT NULL, content TEXT, source_url TEXT
        );
    """)
    database.execute("BEGIN IMMEDIATE")
    with database:
        if not has_chapter_source(database):
            database.execute("ALTER TABLE chapters ADD COLUMN source_url TEXT")
    database.execute("INSERT OR IGNORE INTO download VALUES (1, ?, ?)", (selection, latest))
    previous_selection, previous_latest = database.execute(
        "SELECT selection, latest FROM download WHERE id = 1"
    ).fetchone()
    if previous_selection != selection:
        previous_url, _, previous_range = previous_selection.rpartition("#")
        url, _, chapter_range = selection.rpartition("#")
        if (not previous_url or previous_range != chapter_range or site_host(previous_url) != site_host(url)
                or urlsplit(input_url(previous_url)[0]).path != urlsplit(url).path):
            raise ScraperError(ui(
                "The saved download uses a different URL or chapter range. Choose another output with -o.",
                "Сохранённый прогресс использует другую ссылку или диапазон. Выберите другой EPUB через -o.",
            ))
    return previous_latest


def has_chapter_source(database):
    return any(column[1] == "source_url" for column in database.execute("PRAGMA table_info(chapters)"))


def download_chapters(database, source, address, novel_id, start, end, latest, first_page, novel_url=None):
    seen = set()
    position = 1
    last_chapter = None
    for saved_position, key, next_url, source_url in database.execute(
        "SELECT position, chapter_key, next_url, source_url FROM chapters ORDER BY position"
    ):
        seen.add(key)
        position = saved_position + 1
        last_chapter = source_url
        if not last_chapter and address and chapter_key(address) == key:
            last_chapter = chapter_address(address, novel_id, novel_url)
        address = next_url
    if position > 1 and address:
        print(ui(f"Resuming at position {position}: {address}",
                 f"Продолжаю с позиции {position}: {address}"), flush=True)

    def read_chapter(page, final_url):
        current = chapter_address(final_url, novel_id, novel_url)
        if not current:
            raise ScraperError(ui(f"Expected a chapter from the same novel: {final_url}", f"Ожидалась страница главы того же романа: {final_url}"))
        key = chapter_key(current)
        if key in seen:
            raise ScraperError(ui(f"The next-chapter link points to a chapter already read: {final_url}", f"Ссылка на следующую главу ведёт на уже прочитанную страницу: {final_url}"))

        heading = page.select_one("h1.title, #arrticle h1, #arrticle h2")
        body = page.select_one("#arrticle, #article.chapter-content, .chapter-content, .reading-content")
        if heading:
            for label in heading.select("div.category, .subtitle, [hidden]"):
                if label.parent is not None:
                    label.decompose()
        title = text_of(heading).rstrip(" |")
        if not title or body is None:
            raise ScraperError(ui(f"Could not find the title or text for chapter position {position}: {final_url}", f"Не удалось извлечь заголовок или текст главы {position}: {final_url}"))
        following = next_chapter(page, final_url, novel_id, novel_url) if end != position else None
        if not following:
            if position < start or (end is not None and position < end):
                raise ScraperError(ui(f"The chapter list ended at position {position}. Check the range.", f"Список глав закончился на позиции {position}. Проверьте диапазон."))
            if end is None and latest and chapter_key(latest) != key and chapter_key(latest) not in seen:
                raise ScraperError(ui(f"Download stopped at position {position} before the latest chapter: {latest}", f"Загрузка остановилась на позиции {position} до последней главы. Ожидался адрес {latest}"))

        content = None
        if position >= start:
            content = clean_content(body)
            if not text_of(body):
                raise ScraperError(ui(f"There is no text at chapter position {position}: {final_url}", f"На странице главы {position} нет текста: {final_url}"))
        return current, key, following, title, content

    while address and (end is None or position <= end):
        cached = first_page[1:] if first_page is not None and address == first_page[0] else None
        current, key, address, title, content = source.load(address, read_chapter, position, cached)
        database.execute(
            "INSERT INTO chapters (position, chapter_key, next_url, title, content, source_url) VALUES (?, ?, ?, ?, ?, ?)",
            (position, key, address, title, content, current),
        )
        seen.add(key)
        if content is not None:
            print(f"{position}. {title}", flush=True)
        elif position % 25 == 0:
            print(ui(f"Chapters passed before the selected range: {position}",
                     f"Просмотрено глав до начала выбранного диапазона: {position}"))
        last_chapter = current
        position += 1
    return last_chapter


def default_filename(title, start, end, chapter_url=None):
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", title)[:100].strip(" .") or "Ranobes"
    if chapter_url:
        stem += f" ({chapter_key(chapter_url).removesuffix('.html')})"
    if start != 1 or end is not None:
        stem += f" ({start}-{end if end is not None else 'end'})"
    return f"{stem}.epub"


def downloaded_range(database):
    first = database.execute(
        "SELECT chapter_key, title FROM chapters WHERE content IS NOT NULL ORDER BY position LIMIT 1"
    ).fetchone()
    if first is None:
        return None
    last = database.execute(
        "SELECT chapter_key, title FROM chapters WHERE content IS NOT NULL ORDER BY position DESC LIMIT 1"
    ).fetchone()
    labels = []
    for key, title in (first, last):
        match = CHAPTER_LABEL.match(title)
        if match:
            labels.append(". ".join(" ".join(part.split()) for part in match.groups() if part))
        else:
            labels.append(f"ID {key.removesuffix('.html')}")
    return " - ".join(labels)


def save_book(book, output, reading_order):
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    book.toc = reading_order
    book.spine = reading_order
    # Write beside the destination so readers only see a complete EPUB.
    with NamedTemporaryFile(dir=output.parent, suffix=".epub", delete=False) as handle:
        temporary = Path(handle.name)
    try:
        epub.write_epub(temporary, book, {"raise_exceptions": True})
        temporary.rename(output)
    finally:
        temporary.unlink(missing_ok=True)


def select_resume_file(progress_only=False):
    folders = dict.fromkeys((EPUB_DIRECTORY, EPUB_DIRECTORY.parent, Path.cwd()))
    suffixes = (".epub" + PROGRESS_SUFFIX,) if progress_only else (".epub", ".epub" + PROGRESS_SUFFIX)
    files = [
        path
        for folder in folders if folder.is_dir()
        for path in sorted(folder.iterdir(), key=lambda item: item.name.casefold())
        if path.is_file() and path.name.lower().endswith(suffixes)
    ]
    labels = []
    for path in files:
        if path.name.lower().endswith(PROGRESS_SUFFIX):
            state = ui("unfinished download", "незавершённая загрузка")
            label = f"{path.name[:-len(PROGRESS_SUFFIX)]} [{state}]"
            try:
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as database:
                    chapters = downloaded_range(database)
            except sqlite3.Error:
                chapters = None
            if chapters:
                label += f" ({chapters})"
        else:
            label = path.name
        if path.parent == EPUB_DIRECTORY:
            label = f"epub/{label}"
        labels.append(label)
    while True:
        if files:
            print(ui("Select a saved download:" if progress_only else "Select a file to continue:",
                     "Выберите сохранение:" if progress_only else "Выберите файл для продолжения:"))
        else:
            print(ui("No matching files in epub/ or the project or current folder.",
                     "Подходящих файлов нет в epub/, папке проекта или текущей папке."))
        for number, label in enumerate(labels, 1):
            print(f"{number}. {label}")
        choice = input(ui("Number, file path, or Enter to go back: ",
                          "Номер, путь к файлу или Enter для возврата: ")).strip().strip("\"'")
        if not choice:
            return None
        if choice.isascii() and choice.isdecimal() and len(choice) <= len(str(len(files))):
            number = int(choice)
            if 1 <= number <= len(files):
                return files[number - 1]
        else:
            path = Path(choice)
            if path.is_file() and path.name.lower().endswith(suffixes):
                return path.resolve()
        print(ui("Choose one of the listed files or enter a valid path.",
                 "Выберите файл из списка или укажите правильный путь."))


def interactive_source():
    while True:
        print(ui("1. Download a new book\n2. Continue a book\n3. Build EPUB from a saved download",
                 "1. Скачать новую книгу\n2. Продолжить книгу\n3. Собрать EPUB из сохранения"))
        choice = input(ui("Choose an action [1]: ", "Выберите действие [1]: ")).strip()
        if choice in {"", "1"}:
            return input_url(input(ui("Novel or chapter URL: ", "Ссылка на роман или главу: "))), None, False
        if choice in {"2", "3"}:
            selected = select_resume_file(progress_only=choice == "3")
            if selected is not None:
                return None, selected, choice == "3"


def saved_chapter_source(database, start_url):
    source_column = "source_url" if has_chapter_source(database) else "NULL"
    latest = database.execute(
        f"SELECT position, chapter_key, {source_column} FROM chapters WHERE content IS NOT NULL ORDER BY position DESC LIMIT 1"
    ).fetchone()
    if latest is None:
        return None
    position, key, source = latest
    if source:
        return source
    previous = database.execute("SELECT next_url FROM chapters WHERE position = ?", (position - 1,)).fetchone()
    candidate = previous[0] if previous else start_url
    if candidate and chapter_key(candidate) == key and site_host(candidate) == site_host(start_url):
        return candidate
    return None


def add_saved_chapters(book, database, reading_order, language):
    for position, title, content in database.execute(
        "SELECT position, title, content FROM chapters WHERE content IS NOT NULL ORDER BY position"
    ):
        chapter = make_page(title, f"chapter-{position}.xhtml", content, language)
        book.add_item(chapter)
        reading_order.append(chapter)


def book_language(url):
    return "ru" if site_host(url) == "ranobes.com" else "en"


def export_saved_book(path, output=None):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as database:
        database.execute("BEGIN")
        chapters = downloaded_range(database)
        if not chapters:
            raise ScraperError(ui("This download has no saved chapters.", "В этом сохранении пока нет скачанных глав."))
        saved = database.execute("SELECT selection FROM download WHERE id = 1").fetchone()
        if not saved:
            raise ScraperError(ui("The save has no source URL.", "В сохранении отсутствует исходная ссылка."))
        url = input_url(saved[0].rpartition("#")[0])[0]
        language = book_language(url)
        stem = Path(path.name[:-len(PROGRESS_SUFFIX)]).stem
        if output is None:
            partial = ui("partial", "черновик")
            output = EPUB_DIRECTORY / f"{stem} - {partial} ({chapters}).epub"
        elif output.suffix.lower() != ".epub":
            output = output.with_name(output.name + ".epub")
        if output.parent.resolve() == EPUB_DIRECTORY:
            EPUB_DIRECTORY.mkdir(exist_ok=True)
        if output.exists():
            raise ScraperError(ui(f"File already exists: {output.resolve()}", f"Файл уже существует: {output.resolve()}"))
        book = epub.EpubBook()
        book.set_identifier(f"{saved[0]}-partial")
        book.set_title(stem)
        book.set_language(language)
        source = saved_chapter_source(database, url)
        if source:
            book.add_metadata("DC", "source", source, {"id": LAST_CHAPTER_SOURCE_ID})
        reading_order = []
        add_saved_chapters(book, database, reading_order, language)
    save_book(book, output, reading_order)
    return output


def read_progress(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as database:
        saved = database.execute("SELECT selection FROM download WHERE id = 1").fetchone()
        links = database.execute(
            "SELECT position, next_url FROM chapters ORDER BY position DESC LIMIT 2"
        ).fetchall()
    match = re.fullmatch(r"(.+)#([1-9][0-9]*)-([1-9][0-9]*|end)", saved[0]) if saved else None
    if match is None:
        raise ScraperError(ui(f"No saved download in {path.name}.", f"В файле нет сохранённой загрузки: {path.name}"))
    url, start, end = match.groups()
    target = input_url(url)
    checkpoint = None
    if links:
        position, next_url = links[0]
        # With no next chapter, use the preceding row's link to find the novel page.
        address = next_url or (links[1][1] if len(links) > 1 else None)
        if address:
            checkpoint_url, checkpoint_id, is_chapter = input_url(address)
            same_site = site_host(checkpoint_url) == site_host(target[0])
            legacy_transition = site_host(checkpoint_url) == "ranobes.com" and checkpoint_id.isdigit() != target[1].isdigit()
            if not (is_chapter and same_site and (checkpoint_id == target[1] or legacy_transition)):
                raise ScraperError(ui(f"Invalid saved chapter link in {path.name}.", f"Некорректная ссылка на главу в файле {path.name}."))
            checkpoint = address, position + 1 if next_url else position
    return target, int(start), None if end == "end" else int(end), checkpoint


def epub_last_chapter(path):
    try:
        with ZipFile(path) as archive:
            container = ElementTree.fromstring(archive.read("META-INF/container.xml"))
            package = container.find(".//{*}rootfile").attrib["full-path"]
            metadata = ElementTree.fromstring(archive.read(package)).find("{*}metadata")
    except (AttributeError, BadZipFile, ElementTree.ParseError, KeyError) as error:
        raise ScraperError(ui(f"Could not read the EPUB metadata: {path.name}", f"Не удалось прочитать данные EPUB: {path.name}")) from error
    if metadata is None:
        raise ScraperError(ui(f"No metadata in the EPUB: {path.name}", f"В EPUB отсутствуют метаданные: {path.name}"))

    source = metadata.find(f'{{http://purl.org/dc/elements/1.1/}}source[@id="{LAST_CHAPTER_SOURCE_ID}"]')
    if source is not None and source.text:
        link = source.text
    else:
        link = input(ui("This EPUB has no saved chapter URL. Enter the URL of its last chapter: ",
                        "В этом EPUB нет сохранённой ссылки. Вставьте URL последней главы на Ranobes: "))
    target = input_url(link)
    if not target[2]:
        raise ScraperError(ui("Enter the URL of the last chapter in this EPUB.", "Для продолжения нужна ссылка на последнюю главу EPUB."))
    for identifier in metadata.findall("{http://purl.org/dc/elements/1.1/}identifier"):
        if identifier.text and identifier.text.startswith(("http://", "https://")):
            try:
                original = input_url(identifier.text)
            except ScraperError:
                continue
            same_site = site_host(original[0]) == site_host(target[0])
            if original[2]:
                legacy_transition = site_host(original[0]) == "ranobes.com" and original[1].isdigit() != target[1].isdigit()
                same_novel = original[1] == target[1] or legacy_transition
            else:
                same_novel = chapter_address(target[0], original[1], original[0]) is not None
            if not same_site or not same_novel:
                raise ScraperError(ui("The selected chapter belongs to another novel.", "Указанная глава относится к другому роману."))
            break
    return target


def main(argv=None):
    global UI_LANGUAGE
    parser = argparse.ArgumentParser(description="Download Ranobes chapters and build EPUB files.")
    parser.add_argument("url", nargs="?", help="novel or starting chapter URL")
    parser.add_argument("--lang", choices=("en", "ru"), help="language for the terminal interface")
    parser.add_argument("--start", type=int, help="first position relative to the starting chapter (default: 1)")
    parser.add_argument("--end", type=int, help="last position, inclusive")
    parser.add_argument("-o", "--output", type=Path, help="output EPUB path")
    parser.add_argument("--delay", type=float, default=DEFAULT_DELAY, help="seconds between requests (default: 3)")
    parser.add_argument("--browser", action="store_true", help="open a browser for manual sign-in and site checks")
    parser.add_argument("--ssh", metavar="DESTINATION", help="download via SSH (user@host, ssh://user@host:port, or an SSH config alias)")
    parser.add_argument("--save-login", action="store_true", help="enter and save your credentials in Windows")
    auth = parser.add_mutually_exclusive_group()
    auth.add_argument("--login", dest="login", action="store_true", default=True, help="sign in to Ranobes (default)")
    auth.add_argument("--guest", dest="login", action="store_false", help="download public chapters without signing in")
    args = parser.parse_args(argv)
    UI_LANGUAGE = args.lang or "en"
    if args.save_login and (args.browser or not args.login or sys.platform != "win32"):
        parser.error(ui("--save-login requires direct sign-in on Windows.", "--save-login доступен в Windows при обычном входе без --browser и --guest."))
    if args.save_login and win32cred is None:
        parser.error(ui("Install the dependencies for --save-login with python -m pip install -r requirements.txt.", "Для --save-login установите зависимости: python -m pip install -r requirements.txt"))
    try:
        if not isfinite(args.delay) or args.delay < 0:
            raise ScraperError(ui("--delay must be a finite, non-negative number of seconds.", "Интервал --delay должен быть конечным неотрицательным числом секунд."))
        if args.url is None:
            if args.lang is None and sys.stdin.isatty():
                while True:
                    language_choice = input("Language / Язык [1]: 1. English  2. Русский: ").strip()
                    if language_choice in {"", "1", "2"}:
                        UI_LANGUAGE = "ru" if language_choice == "2" else "en"
                        break
            target, selected, export_only = interactive_source()
            if export_only:
                exported = export_saved_book(selected, args.output)
                print(ui(f"EPUB saved: {exported.resolve()}", f"EPUB сохранён: {exported.resolve()}"))
                return 0
        else:
            target, selected = input_url(args.url), None
        output = args.output
        progress = None
        checkpoint = None
        after_epub = False
        start = 1 if args.start is None else args.start
        end = args.end
        if selected is not None and selected.name.lower().endswith(PROGRESS_SUFFIX):
            progress = selected
            resumed_output = selected.with_name(selected.name[:-len(PROGRESS_SUFFIX)])
            target, start, end, checkpoint = read_progress(progress)
            if (args.start is not None and args.start != start) or (args.end is not None and args.end != end):
                raise ScraperError(ui("Use the original chapter range for this saved download.", "Для выбранного сохранения используйте его исходный диапазон глав."))
            if output is not None and output.resolve() != resumed_output.resolve():
                raise ScraperError(ui("Use the original EPUB output path for this saved download.", "Для выбранного сохранения используйте его исходный путь EPUB."))
            output = output or EPUB_DIRECTORY / resumed_output.name
        elif selected is not None:
            target = epub_last_chapter(selected)
            after_epub = True
            if output is None:
                output = EPUB_DIRECTORY / f"{selected.stem}{CONTINUATION_SUFFIX}.epub"

        if start < 1 or (end is not None and end < start):
            raise ScraperError(ui("The range must satisfy 1 ≤ start ≤ end.", "Нужен диапазон 1 ≤ начальная позиция ≤ конечная позиция."))
        if output is not None and output.suffix.lower() != ".epub":
            output = output.with_name(output.name + ".epub")
        if args.ssh is not None and not args.browser and find_spec("socks") is None:
            raise ScraperError(ui('Install SOCKS support with python -m pip install "requests[socks]".',
                                  'Установите поддержку SOCKS командой python -m pip install "requests[socks]".'))
        with open_ssh_tunnel(args.ssh) as proxy, open_site(args.browser, args.delay, proxy) as site:
            credentials = LoginCredentials(target[0], args.save_login)

            def authenticate(home):
                if args.browser:
                    browser_sign_in(site, home)
                else:
                    sign_in(site, home, credentials)

            source = BookSource(site, authenticate if args.login else None)
            url, novel_id, from_chapter = target
            lookup, position = checkpoint or (url, 1)
            language = book_language(url)
            first_page = None
            novel = url
            if from_chapter:
                def read_start(page, base):
                    return page, base, chapter_novel(page, base, novel_id)

                chapter_page, chapter_base, novel = source.load(lookup, read_start, position)
                if after_epub:
                    following = next_chapter(chapter_page, chapter_base, novel_id, novel)
                    if following is None:
                        print(ui(f"There is no chapter after the last chapter in {selected.name}.", f"После последней главы {selected.name} пока нет следующей главы."))
                        return 0
                    if chapter_key(following) == chapter_key(chapter_base):
                        raise ScraperError(ui(f"The next-chapter link points to the current page: {chapter_base}", f"Ссылка на следующую главу ведёт на текущую страницу: {chapter_base}"))
                    url = input_url(following)[0]
                else:
                    first_page = lookup, chapter_page, chapter_base
            page, base, title, first = source.load(
                novel, lambda page, base: read_novel(page, base, novel_id, not from_chapter and checkpoint is None), position
            )
            if from_chapter:
                first = url
            latest = None
            if end is None:
                for link in page.select(".r-fullstory-chapters a[href]"):
                    latest = chapter_address(urljoin(base, link["href"]), novel_id, base)
                    if latest:
                        break
            print(title)
            output = output or EPUB_DIRECTORY / default_filename(title, start, end, url if from_chapter else None)
            if output.parent.resolve() == EPUB_DIRECTORY:
                EPUB_DIRECTORY.mkdir(exist_ok=True)
            if output.exists():
                raise ScraperError(ui(f"File already exists. Choose another path: {output.resolve()}", f"Файл уже существует. Выберите другой путь: {output.resolve()}"))
            if not output.parent.is_dir():
                raise ScraperError(ui(f"Output folder not found: {output.parent.resolve()}", f"Папка для сохранения не найдена: {output.parent.resolve()}"))

            selection = f"{url}#{start}-{end if end is not None else 'end'}"
            book = epub.EpubBook()
            book.set_identifier(selection)
            book.set_title(title)
            book.set_language(language)
            author = text_of(page.select_one('[itemprop="creator"] a, [itemprop="creator"]'))
            if author:
                book.add_author(author)

            reading_order = []
            description = page.select_one(".moreless__full, .cont-text.showcont-h")
            if description and not from_chapter:
                content = clean_content(description)
                if text_of(description):
                    intro = make_page("Введение" if language == "ru" else "Introduction", "intro.xhtml", content, language)
                    book.add_item(intro)
                    reading_order.append(intro)
            if progress is None:
                progress = output.with_name(output.name + PROGRESS_SUFFIX)
                if args.output is None and not progress.exists():
                    legacy_folder = selected.parent if after_epub else Path.cwd()
                    legacy_progress = legacy_folder / progress.name
                    if legacy_progress.is_file():
                        progress = legacy_progress
            with closing(sqlite3.connect(progress, isolation_level=None)) as database:
                latest = prepare_progress(database, selection, latest)
                last_chapter = download_chapters(database, source, first, novel_id, start, end, latest, first_page, base)
                if selected is not None and args.output is None:
                    chapters = downloaded_range(database)
                    if chapters:
                        stem = output.stem
                        if stem.endswith(CONTINUATION_SUFFIX):
                            stem = Path(default_filename(title, 1, None)).stem + CONTINUATION_SUFFIX
                        output = output.with_name(f"{stem} ({chapters}).epub")
                        if output.exists():
                            raise ScraperError(f"Файл уже существует: {output.resolve()}")
                if last_chapter:
                    book.add_metadata("DC", "source", last_chapter, {"id": LAST_CHAPTER_SOURCE_ID})
                add_saved_chapters(book, database, reading_order, language)
            add_cover(book, site, page.select_one(".r-fullstory-poster img, .poster img"), base)
            save_book(book, output, reading_order)
            try:
                progress.unlink(missing_ok=True)
            except OSError as error:
                print(ui(f"EPUB saved. Could not remove the progress file {progress}: {error}", f"EPUB готов. Не удалось удалить служебный файл {progress}: {error}"), file=sys.stderr)
        print(ui(f"EPUB saved: {output.resolve()}", f"EPUB сохранён: {output.resolve()}"))
        return 0
    except (EOFError, KeyboardInterrupt):
        print(ui("\nDownload stopped. Choose Continue a book in the menu to resume.",
                 "\nЗагрузка остановлена. Для возобновления выберите «Продолжить книгу» в меню."), file=sys.stderr)
        return 130
    except (ScraperError, OSError, sqlite3.Error) as error:
        print(ui(f"Error: {error}", f"Ошибка: {error}"), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
