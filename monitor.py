#!/usr/bin/env python3
"""Public-source monitoring for Ukraine TPS, EAD A12/C19 and Form I-9."""
from __future__ import annotations

import concurrent.futures as futures
import gzip
import io
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen
from zoneinfo import ZoneInfo

BASE = Path(__file__).resolve().parent
TZ = ZoneInfo('America/Los_Angeles')
FR = 'https://www.federalregister.gov'
GPO = 'https://www.govinfo.gov'
USCIS = 'https://www.uscis.gov'
TPS = USCIS + '/humanitarian/temporary-protected-status'
I9 = USCIS + '/i-9-central'
HANDBOOK = I9 + '/form-i-9-resources/handbook-for-employers-m-274/50-automatic-extensions-of-employment-authorization-andor-employment-authorization-documents-eads-in'
BULLETINS = 'https://content.govdelivery.com/accounts/'
E_VERIFY_BULLETIN = BULLETINS + 'USDHSCISEVERIFY/bulletins/42855b0'
PI_ARCHIVES = 'https://www.archives.gov/federal-register/public-inspection'
MAX_BYTES = 18_000_000
HEADERS = {'User-Agent': 'Ukraine-TPS-Public-Monitor/1.0', 'Accept': '*/*'}

COUNTRY = re.compile(r'\bukrain\w*\b', re.I)
TOPIC = re.compile(r'\b(?:TPS|Temporary Protected Status|A[-– ]?12|C[-– ]?19|EADs?|(?:employment|work) authori[sz]ation|(?:Form )?I[-– ]?9)\b', re.I)
REGISTRY_TOPIC = re.compile(
    r'\b(?:temporary protected status|employment authori[sz]ation documents?|'
    r'employment eligibility verification|form I[- ]?9)\b', re.I
)
COURT_CASE = re.compile(r'\b(?:1:)?26-cv-13038\b|Venezuelan Association of Massachusetts', re.I)
COURT_FEEDS = (
    'https://ecf.mad.uscourts.gov/cgi-bin/rss_outside_pub.pl',
    'https://ecf.mad.uscourts.gov/cgi-bin/rss_outside.pl',
)
TARGET_DATE = re.compile(
    r'\b(?:(?:Apr\.?|April)\s+19(?:th)?,?\s+2027|19\s+April\s+2027|2027-04-19|0?4/19/2027)\b',
    re.I,
)
DOCUMENT = re.compile(r'\b20\d\d-\d{5}\b')
GENERIC_LINK = re.compile(r'\b(?:read more|learn more|view|download|notice|document|guidance|pdf)\b', re.I)
IMMIGRATION_AGENCY = re.compile(r'citizenship and immigration services|homeland security department|department of homeland security', re.I)
OFFICIAL_DOMAINS = (
    'uscis.gov', 'dhs.gov', 'e-verify.gov', 'federalregister.gov', 'govinfo.gov',
    'archives.gov', 'uscourts.gov', 'supremecourt.gov',
)
SITEMAPS = (
    ('USCIS', USCIS + '/sitemap.xml'),
    ('DHS', 'https://www.dhs.gov/sitemap.xml'),
    ('E-Verify', 'https://www.e-verify.gov/sitemap.xml'),
)
CODE = re.compile(r'\b(?:A[ (.-]*12|C[ (.-]*19)\b', re.I)
WORK = re.compile(r'\b(?:EADs?|employment authori[sz]ation|I[ -]?766|work permits?)\b', re.I)
FORM = re.compile(r'\b(?:I[ -]?9|M[ -]?274|employment eligibility verification)\b', re.I)
RULE = re.compile(r'\b(?:auto(?:matic(?:ally)?)? extend\w*|extensions?|extended|expir\w*|'
                  r'validity|re[ -]?verif\w*|rehires?|supplement b|new edition|acceptable documents)\b', re.I)
PROTECTION = re.compile(r'\b(?:TPS|temporary protected status)\b', re.I)
QUEUE_DAYS = 7
MAP_LIMIT = 4

DOCUMENT_BUDGET = 24
ATTACHMENT_BUDGET = 8
PDF_PAGE_LIMIT = 80
OCR_PAGE_LIMIT = 3
DATE_PATTERN = re.compile(
    r'\b(?:(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|'
    r'Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?\s+'
    r'\d{1,2}(?:st|nd|rd|th)?,?\s+20\d\d|20\d\d-\d{2}-\d{2}|'
    r'\d{1,2}/\d{1,2}/(?:20\d\d|\d\d))\b', re.I,
)
DATE_CONTEXT = re.compile(r'\b(?:expir\w*|valid\w*|extended|extension|effective|through|'
                          r'designat\w*|re[- ]?verif\w*|re[- ]?regist\w*)\b', re.I)

OFFICIAL = 'Официальные документы и сообщения'
PREVIEW = 'Public Inspection — документы до публикации'
SECONDARY = 'СМИ и профессиональные комментарии'
SEARCH = 'Поисковые находки — требуется сверка'

GROUPS = ('USCIS', 'DHS', 'Federal Register', 'Public Inspection', 'E-Verify',
          'I-9 Central', 'Федеральные суды', 'Reuters', 'AP', 'AILA', 'Веб-поиск', 'Полные тексты')
QUERY_TERMS = (
    ('Веб-поиск', '"Ukraine" "temporary protected status"'),
    ('Веб-поиск', '"Ukraine" "TPS" "April 19" "2027"'),
    ('Веб-поиск', '"Ukrainian" "employment authorization" "automatic extension"'),
    ('Веб-поиск', '"Ukraine" "reverification" "Form I-9"'),
    ('I-9 Central', 'site:uscis.gov "Form I-9" "reverification" "TPS"'),
    ('E-Verify', 'site:e-verify.gov "automatic extension" "EAD"'),
    ('Веб-поиск', '"A12" "C19" "employment authorization"'),
    ('Федеральные суды', '"26-cv-13038" TPS'),
    ('USCIS', 'site:uscis.gov Ukraine "temporary protected status"'),
    ('USCIS', 'site:uscis.gov Ukraine "Form I-766" "A12"'),
    ('DHS', 'site:dhs.gov Ukraine "temporary protected status"'),
    ('Federal Register', 'site:federalregister.gov Ukraine "temporary protected status"'),
    ('Public Inspection', 'site:public-inspection.federalregister.gov Ukraine "temporary protected status"'),
    ('E-Verify', 'site:e-verify.gov Ukraine TPS EAD'),
    ('I-9 Central', '"Ukraine" "TPS" "Form I-9"'),
    ('I-9 Central', 'site:uscis.gov/i-9-central "temporary protected status" "individual notice"'),
    ('Федеральные суды', 'site:govinfo.gov Ukraine "temporary protected status" court'),
    ('Федеральные суды', 'site:uscourts.gov Ukraine "temporary protected status" EAD'),
    ('Федеральные суды', 'site:courtlistener.com "Venezuelan Association of Massachusetts" USCIS'),
    ('Reuters', 'site:reuters.com Ukraine TPS "temporary protected status"'),
    ('AP', 'site:apnews.com Ukraine TPS "temporary protected status"'),
    ('AILA', 'site:aila.org Ukraine "temporary protected status"'),
)

# Each alternative has useful content about the same topic.
PAGES = (
    ('USCIS', 'USCIS — TPS Ukraine', (
        TPS + '/TPS-Ukraine', TPS + '/temporary-protected-status-designated-country-ukraine',
        TPS, E_VERIFY_BULLETIN)),
    ('USCIS', 'USCIS — уведомления', (
        USCIS + '/newsroom/alerts', BULLETINS + 'USDHSCIS/bulletins/3ccee0e')),
    ('DHS', 'DHS — публикации', (
        'https://www.dhs.gov/news', BULLETINS + 'USDHSCIS/bulletins/3ccee0e')),
    ('E-Verify', 'E-Verify — новости', (
        'https://www.e-verify.gov/news', E_VERIFY_BULLETIN)),
    ('E-Verify', 'E-Verify — уведомление по Украине', (
        E_VERIFY_BULLETIN, TPS + '/TPS-Ukraine')),
    ('I-9 Central', 'I-9 Central — продления EAD для TPS, M-274 §5.3', (
        HANDBOOK + '/53-automatic-ead-extensions-for-temporary-protected-status-tps-beneficiaries',
        I9 + '/form-i-9-acceptable-documents/employment-authorization-extensions',
        USCIS + '/working-in-the-united-states/information-for-employers-and-employees/automatic-employment-authorization-document-ead-extension',
        E_VERIFY_BULLETIN)),
    ('I-9 Central', 'I-9 Central — новые сообщения для работодателей',
     (I9 + '/form-i-9-related-news',)),
    ('E-Verify', 'E-Verify — новые публикации', ('https://www.e-verify.gov/about-e-verify/whats-new',)),
    ('I-9 Central', 'I-9 Central — указания по Form I-9', (I9, HANDBOOK, E_VERIFY_BULLETIN)),
    ('Федеральные суды', 'Федеральный суд Массачусетса — дело 1:26-cv-13038', (
        GPO + '/app/details/USCOURTS-mad-1_26-cv-13038/context',
        GPO + '/app/details/USCOURTS-mad-1_26-cv-13038/USCOURTS-mad-1_26-cv-13038-0')),
    ('Федеральные суды', 'Открытая копия материалов дела 1:26-cv-13038', (
        'https://clearinghouse.net/case/48341/',)),
    ('Reuters', 'Reuters — сообщение об Украине от 19 октября 2026', (
        'https://www.reuters.com/legal/government/us-says-immigrants-ukraine-sudan-can-keep-protected-status-now-2026-10-19/',)),
    ('AP', 'AP — сообщение об Украине от 19 октября 2026', (
        'https://apnews.com/article/a8f78833c7578b898abb97a933c1fe17',)),
    ('AILA', 'AILA — таблица TPS и parole', (
        'https://www.aila.org/library/practice-alert-tps-and-parole-status-updates-chart',
        'https://www.aila.org/recent-postings')),
)
BASELINE = (
    ('TPS Ukraine — текущий статус и уведомления USCIS', TPS + '/TPS-Ukraine'),
    ('EAD A12/C19 — уведомление E-Verify для отдельных заявителей', E_VERIFY_BULLETIN),
    ('Form I-9 — руководство работодателя M-274, раздел 5.3',
     HANDBOOK + '/53-automatic-ead-extensions-for-temporary-protected-status-tps-beneficiaries'),
    ('90 FR 5936 — опубликованное уведомление о продлении TPS Ukraine', GPO + '/app/frtoc/2025-01-17'),
)

@dataclass
class Probe:
    group: str
    name: str
    attempts: list[dict] = field(default_factory=list)
    records: list[dict] = field(default_factory=list)
    pages: dict = field(default_factory=dict)
    documents: list[dict] = field(default_factory=list)
    skipped: str = ''
    ocr_pages: int = 0
    partial: bool = False

    def add(self, url, status, ok):
        self.attempts.append({'url': url, 'ok': ok, 'status': status})

    @property
    def coverage(self):
        if self.skipped:
            return 'пропущен'
        if self.partial:
            return 'частично'
        successes = sum(entry['ok'] for entry in self.attempts)
        if not successes:
            return 'недоступен'
        if successes < len(self.attempts):
            return 'частично'
        return 'проверен'

class OfficialRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not is_official_url(newurl):
            raise ValueError('переадресация за пределы официальных источников')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def request(url: str, *, official_only=False) -> tuple[bytes | None, str, str]:
    try:
        opener = urlopen
        if official_only:
            if not is_official_url(url):
                return None, 'адрес вне списка официальных источников', url
            opener = build_opener(OfficialRedirect()).open
        with opener(Request(url, headers=HEADERS), timeout=13) as response:
            data = response.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                return None, 'превышен лимит размера ответа', url
            return data, f'HTTP {response.status}', response.geturl()
    except HTTPError as err:
        return None, f'HTTP {err.code}', url
    except (URLError, OSError, ValueError, TimeoutError) as err:
        return None, f'{type(err).__name__}: {str(err)[:160]}', url

def plain(value: str) -> str:
    return ' '.join(html.unescape(re.sub(r'<[^>]*>', ' ', value or '')).split())

def normalize(url: str) -> str:
    try:
        parts = urlsplit(url.strip())
        if parts.scheme not in ('http', 'https') or not parts.hostname or parts.username:
            return ''
        query = urlencode([(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                           if not k.lower().startswith('utm_')])
        return urlunsplit((parts.scheme, parts.netloc.lower(), parts.path.rstrip('/') or '/', query, ''))
    except ValueError:
        return ''

def md(value: object) -> str:
    text = ' '.join(str(value).split())
    safe = html.escape(text[:350], quote=False).replace('|', '\\|')
    return re.sub(r'([\[\]`*_])', r'\\\1', safe)

def mdurl(url: str) -> str:
    return url.replace(' ', '%20').replace('<', '%3C').replace('>', '%3E')

def relevant(value: str) -> bool:
    return bool(COUNTRY.search(value) and TOPIC.search(value))


def employer_rule(value):
    """Keep related terms close together, especially in large pages with navigation."""
    text = re.sub(r'[-–—_]+', ' ', value)
    for match in re.finditer(r'\b(?:EADs?|employment authori[sz]ation|work permits?|I ?766|'
                             r'I ?9|M ?274|employment eligibility verification|A[ (.]*12|C[ (.]*19)\b', text, re.I):
        part = text[max(0, match.start()-110):match.end()+110]
        if ((CODE.search(part) and (WORK.search(part) or PROTECTION.search(part) or FORM.search(part)))
                or ((WORK.search(part) or FORM.search(part)) and RULE.search(part))
                or (PROTECTION.search(part) and (WORK.search(part) or FORM.search(part)))):
            return True
    return False


def preview_url(url):
    parts = urlsplit(url)
    return (parts.hostname == 'public-inspection.federalregister.gov' or
            (parts.hostname in ('www.federalregister.gov', 'federalregister.gov')
             and parts.path.startswith('/public-inspection/')))

def is_official_url(url):
    try:
        parts = urlsplit(url)
        host = parts.hostname or ''
        allowed_port = parts.port in (443, None)
    except ValueError:
        return False
    if (parts.scheme != 'https' or parts.username or parts.password or not allowed_port
            or host == 'unblock.federalregister.gov'):
        return False
    if host == 'content.govdelivery.com':
        return parts.path.startswith(('/accounts/USDHSCIS/', '/accounts/USDHSCISEVERIFY/'))
    return any(host == domain or host.endswith('.' + domain) for domain in OFFICIAL_DOMAINS)


def document_identity(url):
    parts = urlsplit(url)
    if parts.hostname == 'public-inspection.federalregister.gov' and re.search(
        r'/20\d\d-\d{5}\.pdf$', parts.path
    ):
        return urlunsplit((parts.scheme, parts.netloc, parts.path, '', ''))
    return url


def document_candidate(item, priority, *, alternates=(), topical=False):
    if not item or not is_official_url(item['url']):
        return None
    return {**item, 'priority': priority, 'alternates': tuple(
        normalize(url) for url in alternates if url and is_official_url(url)
    ), 'topical': topical}


def finding(title, link, date, origin, category=SEARCH, document_id=''):
    url = normalize(link)
    if not url:
        return None
    return {'title': plain(title)[:280], 'url': url, 'published': date or '',
            'source': origin, 'category': category, 'id': document_id or url,
            'date_signal': bool(TARGET_DATE.search(title or ''))}

def feed_read(data, origin, court=False):
    root = ET.fromstring(data)
    if root.tag.rsplit('}', 1)[-1].lower() not in ('rss', 'feed', 'rdf'):
        raise ValueError('ответ не является лентой RSS/Atom')
    found = []
    for node in root.iter():
        if node.tag.rsplit('}', 1)[-1] not in ('item', 'entry'):
            continue
        values = {}
        for child in node:
            tag = child.tag.rsplit('}', 1)[-1]
            if tag == 'link' and child.get('href'):
                if child.get('rel', 'alternate') == 'alternate':
                    values[tag] = child.get('href')
            else:
                values[tag] = ''.join(child.itertext())
        title = values.get('title', '')
        desc = plain(values.get('description', values.get('summary', '')))
        link = values.get('link', '')
        snippet = title + ' ' + desc
        topic = relevant(snippet) or bool(COURT_CASE.search(snippet)) or employer_rule(snippet)
        if not (topic and link):
            continue
        source = urlsplit(link).hostname or ''
        publisher = values.get('source', '').lower()
        media = source in ('reuters.com', 'www.reuters.com', 'apnews.com', 'www.apnews.com',
                           'aila.org', 'www.aila.org') or publisher in (
                               'reuters', 'ap news', 'associated press', 'aila',
                               'american immigration lawyers association')
        item = finding(title, link, values.get('pubDate', values.get('published', values.get('updated', ''))),
                       origin, OFFICIAL if court else (SECONDARY if media else SEARCH))
        if item:
            item['date_signal'] |= bool(TARGET_DATE.search(desc))
            found.append(item)
    return found

def web_search(group, query, provider):
    probe = Probe(group, f'{provider} — {query}')
    if provider == 'Google News':
        params = {'q': query + ' when:90d', 'hl': 'en-US', 'gl': 'US', 'ceid': 'US:en'}
        url = 'https://news.google.com/rss/search?' + urlencode(params)
    else:
        url = 'https://www.bing.com/search?' + urlencode({'q': query, 'format': 'rss', 'setlang': 'en-US'})
    data, status, _ = request(url)
    if data is not None:
        try:
            probe.records = feed_read(data, provider)
            for item in probe.records:
                if item['category'] == SEARCH and urlsplit(item['url']).path != '/':
                    candidate = document_candidate(item, 3)
                    if candidate:
                        probe.documents.append(candidate)
            probe.add(url, f'{status}; тематических результатов {len(probe.records)}', True)
            return probe
        except (ET.ParseError, ValueError) as err:
            status = f'{status}; ошибка разбора ленты: {err}'
    probe.add(url, status, False)
    return probe

def google_news_checks(queries):
    checks = []
    rate_limited = False
    for group, query in queries:
        if rate_limited:
            probe = Probe(group, 'Google News — ' + query)
            probe.skipped = 'пропущено после ответа Google News HTTP 429'
        else:
            if checks:
                time.sleep(0.7)
            probe = web_search(group, query, 'Google News')
            rate_limited = any(entry['status'] == 'HTTP 429' for entry in probe.attempts)
        checks.append(probe)
    return checks


class TextHTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.data_parts = []
        self.main_parts = []
        self.links = []
        self.main_links = []
        self.ignore = 0
        self.main = 0
        self.href = ''
        self.label = []
        self.anchor_in_main = False

    def handle_starttag(self, tag, attrs):
        if tag in ('style', 'script', 'noscript', 'svg', 'template'):
            self.ignore += 1
        if tag == 'main':
            self.main += 1
        if tag == 'a':
            self.href = dict(attrs).get('href') or ''
            self.label = []
            self.anchor_in_main = bool(self.main)

    def handle_endtag(self, tag):
        if tag in ('style', 'script', 'noscript', 'svg', 'template') and self.ignore:
            self.ignore -= 1
        if tag == 'main' and self.main:
            self.main -= 1
        if tag == 'a' and self.href:
            link = self.href, ' '.join(self.label)
            self.links.append(link)
            if self.anchor_in_main:
                self.main_links.append(link)
            self.href = ''

    def handle_data(self, data):
        if self.ignore or not data.strip():
            return
        self.data_parts.append(data)
        if self.main:
            self.main_parts.append(data)
        if self.href:
            self.label.append(data.strip())

def parse_page(data):
    parser = TextHTML()
    parser.feed(data.decode('utf-8', errors='replace'))
    body = ' '.join(' '.join(parser.main_parts or parser.data_parts).split())
    if len(body) < 80 or re.search(
            r'access denied|just a moment|verify (?:that )?you are (?:a )?human|request blocked',
            body[:160], re.I):
        raise ValueError('страница-заглушка или недостаточно текста')
    return parser, body

def focus(body):
    signals = {}
    terms = {
        'TPS Ukraine': COUNTRY,
        'EAD A12/C19': re.compile(r'\b(?:A[-– ]?12|C[-– ]?19|EADs?)\b', re.I),
        'Form I-9': re.compile(r'\b(?:Form )?I[-– ]?9\b', re.I),
        '19 апреля 2027': TARGET_DATE,
    }
    for label, pattern in terms.items():
        matches = []
        for result in pattern.finditer(body):
            section = body[max(0, result.start() - 65):result.end() + 100].strip()
            if section not in matches:
                matches.append(section)
            if len(matches) == 4:
                break
        if matches:
            signals[label] = matches
    return signals


def deadline_mentions(body):
    mentions = {}
    for result in DATE_PATTERN.finditer(body):
        window = body[max(0, result.start() - 70):result.end() + 90].strip()
        if TOPIC.search(window) and DATE_CONTEXT.search(window):
            mentions.setdefault(result[0], window)
    return sorted(mentions.items(), key=lambda item: not bool(TARGET_DATE.search(item[0])))[:6]


def page_document_links(parser, parent, *, topical=False, attachments_only=False):
    candidates = []
    links = parser.main_links or parser.links
    for href, label in links:
        url = normalize(urljoin(parent['url'], href))
        if not url or url == parent['url'] or not is_official_url(url):
            continue
        path = urlsplit(url).path
        if path == '/':
            continue
        pdf = path.lower().endswith('.pdf')
        if attachments_only and not pdf:
            continue
        strong_topic = relevant(label + ' ' + path.replace('-', ' '))
        employer = employer_rule(label + ' ' + path.rsplit('/', 1)[-1])
        generic = topical and (pdf or GENERIC_LINK.search(label))
        if not (strong_topic or generic or employer):
            continue
        # A PDF linked by a preliminary filing stays preliminary.
        category = PREVIEW if (
            parent['category'] == PREVIEW or preview_url(url)
        ) else OFFICIAL
        item = finding(label or path.rsplit('/', 1)[-1], url, '',
                       parent['title'] + ' — ссылка из текста', category)
        candidate = document_candidate(item, 2 if strong_topic else (3 if employer else 4), topical=strong_topic)
        if candidate:
            candidates.append(candidate)
    return candidates


def official_page(group, name, urls):
    probe = Probe(group, name)
    is_media = group in ('Reuters', 'AP', 'AILA')
    authority = SEARCH if urlsplit(urls[0]).hostname == 'clearinghouse.net' else OFFICIAL
    page_category = SECONDARY if is_media else authority
    for url in urls:
        data, status, final = request(url)
        if data is None:
            probe.add(url, status, False)
            continue
        try:
            parser, body = parse_page(data)
        except ValueError as err:
            probe.add(url, f'{status}; {err}', False)
            continue
        if page_category == OFFICIAL and not is_official_url(final):
            probe.add(url, f'{status}; не подтверждён официальный адрес после перенаправления', False)
            continue
        if group == 'AILA' and re.search(r'member(?:s only| login)|log in to (?:view|access)', body[:800], re.I):
            probe.add(url, f'{status}; доступна только открытая часть страницы AILA', False)
            continue
        signals = focus(body)
        normalized = normalize(final)
        if normalized == E_VERIFY_BULLETIN and url != urls[0]:
            name += ' — резервное уведомление E-Verify от 3 сентября 2026'
        probe.pages[normalized] = {'title': name, 'signals': signals, 'category': page_category,
                                   'sha256': hashlib.sha256(body.encode()).hexdigest(),
                                   'date_mentions': deadline_mentions(body) if relevant(body) else []}
        if page_category == OFFICIAL:
            topical = (
                group in ('USCIS', 'E-Verify', 'I-9 Central')
                and relevant(body[:4000])
                and normalized not in (USCIS + '/newsroom/alerts', I9, TPS)
            )
            probe.documents.extend(page_document_links(
                parser, {'url': normalized, 'title': name, 'category': OFFICIAL}, topical=topical
            ))
        for link, title in parser.links:
            destination = normalize(urljoin(final, link))
            if not destination:
                continue
            court_document = group == 'Федеральные суды' and re.search(
                r'/USCOURTS-mad-1_26-cv-13038-\d+(?:[./]|$)', destination
            )
            if not (relevant(title) or court_document):
                continue
            if court_document:
                title = 'Дело 1:26-cv-13038 — ' + title
            government = is_official_url(destination)
            category = SECONDARY if is_media else (OFFICIAL if government else SEARCH)
            if preview_url(destination):
                category = PREVIEW
            item = finding(title, destination, '', name + ' — ссылка со страницы', category)
            if item:
                probe.records.append(item)
                if court_document and urlsplit(destination).path.lower().endswith('.pdf'):
                    candidate = document_candidate(item, 1, topical=True)
                    if candidate:
                        probe.documents.append(candidate)
        probe.add(url, f'{status}; извлечено {len(body)} символов', True)
        break
    return probe

def sitemap(group, url, slot):
    """Inspect public site indexes even when search engines have not indexed the page yet."""
    probe = Probe(group, 'Карта сайта — ' + group)
    pending, visited = [url], set()
    while pending and len(visited) < MAP_LIMIT + 1:
        current = pending.pop(0)
        if current in visited:
            continue
        visited.add(current)
        data, status, final = request(current, official_only=True)
        if data is None:
            probe.add(current, status, False)
            continue
        try:
            if not is_official_url(final):
                raise ValueError('неофициальный адрес карты')
            if data.startswith(b'\x1f\x8b'):
                with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
                    data = stream.read(MAX_BYTES + 1)
                if len(data) > MAX_BYTES:
                    raise ValueError('слишком большая карта')
            root = ET.fromstring(data)
            kind = root.tag.split('}')[-1]
            if kind not in ('sitemapindex', 'urlset'):
                raise ValueError('ожидалась XML-карта сайта')
            children, count, matched = [], 0, 0
            for node in root:
                loc = normalize((node.findtext('{*}loc') or '').strip())
                if not loc or not is_official_url(loc):
                    continue
                count += 1
                if kind == 'sitemapindex':
                    children.append(loc)
                    continue
                path = unquote(urlsplit(loc).path).strip('/')
                slug = path.split('/')[-1].replace('-', ' ').replace('_', ' ')
                topic = relevant(path.replace('-', ' ')) or bool(COUNTRY.search(slug) and
                                                               'i-9-central/' in path.lower())
                if not (topic or employer_rule(slug)):
                    continue
                item = finding(slug, loc, '', probe.name, PREVIEW if preview_url(loc) else OFFICIAL)
                priority = 2 if topic else 3
                if 'archive' in path.lower() or 'archivo/' in path.lower():
                    priority += 2
                if 'parole' in slug.lower() and not PROTECTION.search(slug):
                    priority += 2
                candidate = document_candidate(item, priority, topical=bool(topic))
                candidate['modified'] = date_key((node.findtext('{*}lastmod') or '')[:10])
                probe.documents.append(candidate)
                matched += 1
            if children:
                start = (slot * MAP_LIMIT) % len(children)
                pending.extend(children[start:] + children[:start])
            probe.add(current, f'{status}; адресов {count}, тематических ссылок {matched}', bool(count))
        except (ValueError, ET.ParseError, OSError, EOFError) as err:
            probe.add(current, f'{status}; ошибка карты сайта: {err}', False)
    remaining = len(set(pending) - visited)
    if remaining:
        probe.partial = True
        probe.attempts[-1]['status'] += f'; вне лимита вложенных карт {remaining}, выбор меняется по расписанию'
    return probe

def federal_register(query, since):
    probe = Probe('Federal Register', 'Federal Register — API — ' + query)
    params = {'conditions[term]': query, 'conditions[publication_date][gte]': since,
              'per_page': 100, 'order': 'newest', 'fields[]': [
                  'title', 'abstract', 'document_number', 'html_url', 'raw_text_url', 'pdf_url',
                  'publication_date', 'agencies',
              ]}
    url = FR + '/api/v1/documents.json?' + urlencode(params, doseq=True)
    data, status, _ = request(url)
    if data is not None:
        try:
            value = json.loads(data)
            entries = value.get('results')
            if not isinstance(entries, list):
                raise ValueError('нет списка results')
            for entry in entries:
                title = entry.get('title') or ''
                abstract = entry.get('abstract') or ''
                immigration = bool(IMMIGRATION_AGENCY.search(str(entry.get('agencies') or '')))
                abstract_match = ((COUNTRY.search(abstract) and PROTECTION.search(abstract))
                                  or (CODE.search(abstract) and employer_rule(abstract)))
                if not (relevant(title) or REGISTRY_TOPIC.search(title) or employer_rule(title)
                        or (immigration and abstract_match)):
                    continue
                number = entry.get('document_number') or ''
                item = finding(title, entry.get('html_url') or f'{FR}/d/{number}',
                               entry.get('publication_date'), 'Federal Register', OFFICIAL,
                               'fr:' + number if number else '')
                if item:
                    item['date_signal'] |= bool(TARGET_DATE.search(abstract))
                    probe.records.append(item)
                    candidate = document_candidate(
                        item, 0, alternates=(entry.get('raw_text_url'), entry.get('pdf_url')),
                        topical=relevant(title + ' ' + abstract),
                    )
                    if candidate:
                        probe.documents.append(candidate)
            complete = not value.get('next_page_url')
            probe.add(url, f'{status}; просмотрено {len(entries)}; совпадений {len(probe.records)}'
                      + ('' if complete else '; выдача ограничена 100 записями'), complete)
            return probe
        except (ValueError, AttributeError, TypeError) as err:
            status = f'{status}; ошибка разбора API: {err}'
    probe.add(url, status, False)
    return probe

def public_inspection():
    probe = Probe('Public Inspection', 'Public Inspection — предварительные документы')
    url = FR + '/api/v1/public-inspection-documents/current.json'
    data, status, _ = request(url)
    if data is not None:
        try:
            value = json.loads(data)
            entries = value if isinstance(value, list) else next(
                (value[key] for key in ('results', 'documents') if key in value), None)
            if not isinstance(entries, list):
                raise ValueError('неизвестная схема списка')
            for entry in entries:
                title = entry.get('title') or ''
                subject = ' '.join(str(entry.get(key) or '') for key in (
                    'title', 'subject_1', 'subject_2', 'subject_3', 'toc_subject'
                ))
                title_matches = relevant(subject) or bool(REGISTRY_TOPIC.search(subject))
                immigration_document = bool(IMMIGRATION_AGENCY.search(str(entry.get('agencies') or '')))
                if not (title_matches or immigration_document):
                    continue
                number = entry.get('document_number') or ''
                link = entry.get('pdf_url') or entry.get('html_url') or (
                    f'https://public-inspection.federalregister.gov/{number}.pdf' if number else '')
                item = finding(title or subject.strip(), link, entry.get('filed_at') or entry.get('filing_date'),
                               'Public Inspection',
                               PREVIEW, 'preview:' + number if number else '')
                if item:
                    if title_matches:
                        probe.records.append(item)
                    candidate = document_candidate(
                        item, 0 if title_matches else 1, alternates=(entry.get('raw_text_url'),),
                        topical=relevant(subject),
                    )
                    if candidate:
                        probe.documents.append(candidate)
            probe.add(url, f'{status}; просмотрено {len(entries)}; совпадений {len(probe.records)}; '
                      f'отобрано на чтение {len(probe.documents)}', True)
            return probe
        except (ValueError, TypeError, AttributeError) as err:
            status = f'{status}; ошибка разбора API: {err}'
    probe.add(url, status, False)
    for alternate in (FR + '/public-inspection/current', PI_ARCHIVES):
        data, status, final = request(alternate)
        if data is None:
            probe.add(alternate, status, False)
            continue
        try:
            parser, body = parse_page(data)
        except ValueError as err:
            probe.add(alternate, f'{status}; {err}', False)
            continue
        count = 0
        for link, title in parser.links:
            destination = normalize(urljoin(final, link))
            if not destination:
                continue
            number = DOCUMENT.search(destination)
            if not number:
                continue
            count += 1
            if not (relevant(title) or REGISTRY_TOPIC.search(title)):
                continue
            item = finding(title, destination, '', 'Public Inspection', PREVIEW, 'preview:' + number[0])
            if item:
                probe.records.append(item)
                candidate = document_candidate(item, 0, topical=relevant(title))
                if candidate:
                    probe.documents.append(candidate)
        detail = f'извлечено {count} ссылок на документы' if count else 'доступна только справочная страница; список не подтверждён'
        probe.add(alternate, f'{status}; {detail}', bool(count))
        if count:
            break
    return probe

def govinfo_register(today):
    probe = Probe('Federal Register', 'GovInfo / GPO — резервный поиск по выпускам Federal Register')
    cutoff = today - timedelta(days=14)
    months = sorted({cutoff.strftime('%Y/%m'), today.strftime('%Y/%m')})
    issues = {}
    for month in months:
        url = GPO + '/bulkdata/xml/FR/' + month
        data, status, final = request(url)
        if data is None:
            probe.add(url, status, False)
            continue
        try:
            parser, _ = parse_page(data)
        except ValueError as err:
            probe.add(url, f'{status}; {err}', False)
            continue
        listed = 0
        for link, _ in parser.links:
            match = re.search(r'FR-(\d{4}-\d{2}-\d{2})\.xml$', link)
            if match:
                listed += 1
                if cutoff.isoformat() <= match[1] <= today.isoformat():
                    issues[match[1]] = urljoin(final, link)
        probe.add(url, f'{status}; выпусков в указателе {listed}', bool(listed))
    ordered_issues = sorted(issues.items(), reverse=True)
    with futures.ThreadPoolExecutor(max_workers=3) as pool:
        responses = list(pool.map(request, (url for _, url in ordered_issues)))
    for (date, url), (data, status, _) in zip(ordered_issues, responses):
        if data is None:
            probe.add(url, status, False)
            continue
        try:
            root = ET.fromstring(data)
        except ET.ParseError as err:
            probe.add(url, f'{status}; недействительный XML: {err}', False)
            continue
        articles = [node for node in root.iter() if node.tag.rsplit('}', 1)[-1] in
                    ('NOTICE', 'RULE', 'PRORULE', 'PRESDOCU')]
        matches = 0
        for article in articles:
            headline = article.findtext('SUBJECT') or article.findtext('.//SUBJECT') or ''
            if not (relevant(headline) or REGISTRY_TOPIC.search(headline)):
                continue
            text = ' '.join(article.itertext())
            number = DOCUMENT.search(article.findtext('.//FRDOC') or '')
            link = f'{GPO}/content/pkg/FR-{date}/html/{number[0]}.htm' if number else f'{GPO}/app/frtoc/{date}'
            item = finding(headline, link, date, 'GovInfo / GPO — Federal Register', OFFICIAL,
                           'fr:' + number[0] if number else '')
            if item:
                item['date_signal'] |= bool(TARGET_DATE.search(text))
                probe.records.append(item)
                matches += 1
        probe.add(url, f'{status}; документов {len(articles)}, совпадений {matches}', bool(articles))
    if not issues:
        probe.add(GPO + '/bulkdata/FR', 'не получены XML-выпуски за последние 14 дней', False)
    return probe


def court_feed(url):
    probe = Probe('Федеральные суды', 'RSS федерального суда — ' + url.rsplit('/', 1)[-1])
    data, status, _ = request(url)
    if data is not None:
        try:
            probe.records = feed_read(data, 'Федеральный суд Массачусетса — карточка RSS', court=True)
            for item in probe.records:
                candidate = document_candidate(item, 1, topical=bool(COURT_CASE.search(item['title'])))
                if candidate:
                    probe.documents.append(candidate)
            probe.add(url, f'{status}; тематических записей {len(probe.records)}', True)
            return probe
        except (ET.ParseError, ValueError) as err:
            status = f'{status}; ошибка разбора ленты: {err}'
    probe.add(url, status, False)
    return probe


def load_state(path):
    try:
        state = json.loads(path.read_text('utf-8'))
    except FileNotFoundError:
        return {}
    if not isinstance(state, dict):
        raise ValueError('state.json должен содержать объект')
    return state

def save_atomic(path, value):
    temp = path.with_suffix(path.suffix + '.tmp')
    temp.write_text(value, 'utf-8')
    temp.replace(path)

def date_key(value):
    if not value:
        return ''
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00')).date().isoformat()
    except ValueError:
        try:
            return parsedate_to_datetime(value).date().isoformat()
        except (TypeError, ValueError):
            return ''


def recognize_pdf_page(data, page_number):
    number = str(page_number)
    rendered = subprocess.run(
        ['pdftoppm', '-f', number, '-l', number, '-singlefile', '-scale-to', '2200', '-gray', '-png', '-'],
        input=data, capture_output=True, timeout=6, check=True,
    )
    if not rendered.stdout.startswith(b'\x89PNG\r\n\x1a\n'):
        raise ValueError('страница PDF не преобразована в изображение')
    recognized = subprocess.run(
        ['tesseract', 'stdin', 'stdout', '-l', 'eng', '--psm', '3'],
        input=rendered.stdout, capture_output=True, timeout=10, check=True,
        env={**os.environ, 'OMP_THREAD_LIMIT': '1'},
    )
    return ' '.join(recognized.stdout.decode('utf-8', errors='replace').split())


def extract_pdf(data):
    try:
        result = subprocess.run(
            ['pdftotext', '-f', '1', '-l', str(PDF_PAGE_LIMIT), '-layout', '-enc', 'UTF-8', '-', '-'],
            input=data, capture_output=True, timeout=12, check=True,
        )
    except FileNotFoundError as err:
        raise ValueError('pdftotext недоступен') from err
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as err:
        raise ValueError('извлечение текста PDF завершилось ошибкой') from err
    parts = result.stdout.decode('utf-8', errors='replace').split('\f')
    if len(parts) > 1 and not parts[-1].strip():
        parts.pop()
    pages = [' '.join(part.split()) for part in parts]
    sparse = [i for i, page in enumerate(pages) if len(page) < 40]
    recognized = []
    failures = []
    for index in sparse[:OCR_PAGE_LIMIT]:
        try:
            text = recognize_pdf_page(data, index + 1)
        except (OSError, ValueError, subprocess.SubprocessError) as err:
            failures.append(f'{index + 1} ({type(err).__name__})')
            continue
        if len(text) >= 40:
            pages[index] = text
            recognized.append(index + 1)
        else:
            failures.append(str(index + 1))
    body = ' '.join(page for page in pages if page)
    if len(body) < 40:
        raise ValueError(f'текст PDF не извлечён; OCR проверил {min(len(sparse), OCR_PAGE_LIMIT)} стр.')
    return body, {'recognized': recognized, 'failed': failures, 'deferred': max(0, len(sparse) - OCR_PAGE_LIMIT)}


def extract_document(data, url):
    if data.lstrip().startswith(b'%PDF-'):
        body, ocr = extract_pdf(data)
        return None, body, 'PDF', ocr
    path = urlsplit(url).path.lower()
    if path.endswith('.xml'):
        try:
            root = ET.fromstring(data)
        except ET.ParseError as err:
            raise ValueError('ошибка XML') from err
        if root.tag.split('}')[-1] not in ('NOTICE', 'RULE', 'PRORULE', 'PRESDOCU', 'CORRECT'):
            raise ValueError('неизвестный тип документа XML')
        body = ' '.join(' '.join(root.itertext()).split())
        if len(body) < 80:
            raise ValueError('в XML мало текста')
        return None, body, 'XML', {}
    if path.endswith('.pdf'):
        raise ValueError('в ответе отсутствует PDF')
    if path.endswith('.txt') and not data.lstrip().startswith(b'<'):
        body = ' '.join(data.decode('utf-8', errors='replace').split())
        if len(body) < 40:
            raise ValueError('в текстовом файле мало данных')
        return None, body, 'текст', {}
    parser, body = parse_page(data)
    return parser, body, 'HTML', {}


def document_routes(candidate, probe):
    """Resolve a Federal Register citation only if the original page could not be read."""
    url = candidate['url']
    yield url, '', ''
    parts = urlsplit(url)
    number = DOCUMENT.search(parts.path)
    seen = {url}
    alternatives = list(candidate['alternates'])
    metadata = {}
    if parts.hostname in ('www.federalregister.gov', 'federalregister.gov') and number:
        api = FR + '/api/v1/documents/' + number[0] + '.json'
        data, status, final = request(api, official_only=True)
        try:
            info = json.loads(data or b'{}')
            if not is_official_url(final) or info.get('document_number') != number[0]:
                raise ValueError('не подтверждён номер документа')
            date = date_key(info.get('publication_date'))
            if not date:
                raise ValueError('отсутствует дата публикации')
            metadata = info
            routes = [info.get(k) for k in ('raw_text_url', 'full_text_xml_url', 'body_html_url')]
            routes += [f'{GPO}/content/pkg/FR-{date}/html/{number[0]}.htm', info.get('pdf_url')]
            alternatives = [u for u in routes if u and number[0] in urlsplit(u).path] + alternatives
            probe.add(api, f'{status}; найдена карточка {number[0]} от {date}', True)
        except (ValueError, AttributeError, TypeError) as err:
            probe.add(api, f'{status}; {err}', False)
    for alternative in alternatives:
        if alternative in seen or not is_official_url(alternative):
            continue
        seen.add(alternative)
        yield alternative, metadata.get('publication_date', ''), metadata.get('title', '')

def read_document(candidate):
    probe = Probe('Полные тексты', candidate['title'])
    for url, published, title in document_routes(candidate, probe):
        data, status, final = request(url, official_only=True)
        if data is None:
            probe.add(url, status, False)
            continue
        if not is_official_url(final):
            probe.add(url, f'{status}; переадресация на страницу ограничения доступа', False)
            continue
        try:
            parser, body, kind, ocr = extract_document(data, final)
        except ValueError as err:
            probe.add(url, f'{status}; {err}', False)
            continue
        matches_ukraine = any(
            TOPIC.search(body[max(0, match.start() - 200):match.end() + 220])
            for match in COUNTRY.finditer(body)
        )
        about_topic = matches_ukraine or (
            candidate['priority'] == 0 and bool(REGISTRY_TOPIC.search(candidate['title']))
        ) or (candidate['topical'] and bool(REGISTRY_TOPIC.search(body)))
        general = employer_rule(body) and employer_rule(candidate['title'] + ' ' + urlsplit(final).path.split('/')[-1])
        specific_case = bool(COURT_CASE.search(body))
        about_topic = about_topic or general or specific_case
        category = PREVIEW if (preview_url(final) or
            (candidate['category'] == PREVIEW and not published)) else OFFICIAL
        if parser:
            heading = re.search(r'<h1\b[^>]*>(.*?)</h1>', data.decode('utf-8', 'replace'), re.I | re.S)
            if heading and not title:
                title = plain(heading[1])[:280]
        document = {
            'url': document_identity(normalize(final)), 'title': plain(title)[:280] or candidate['title'], 'category': category,
            'published': published or candidate['published'], 'kind': kind, 'source': candidate['source'],
            'ukraine_context': matches_ukraine, 'requested_url': candidate['url'],
            'sha256': hashlib.sha256(body.encode()).hexdigest(),
            'relevant': about_topic, 'signals': focus(body) if about_topic else {},
            'date_mentions': deadline_mentions(body) if about_topic else [], 'ocr': ocr,
        }
        suffix = 'тематические признаки в тексте' if about_topic else 'тематических признаков в тексте нет'
        details = f'{status}; прочитан {kind}, {len(body)} символов; {suffix}'
        if ocr.get('recognized'):
            details += '; OCR страниц ' + ', '.join(map(str, ocr['recognized']))
            probe.ocr_pages = len(ocr['recognized'])
        if ocr.get('failed'):
            details += '; не распознаны страницы ' + ', '.join(ocr['failed'])
        if ocr.get('deferred'):
            details += f'; вне лимита OCR страниц: {ocr["deferred"]}'
        probe.partial = bool(ocr.get('failed') or ocr.get('deferred'))
        probe.add(url, details, not probe.partial)
        if parser and about_topic:
            probe.documents.extend(page_document_links(
                parser, document, topical=True, attachments_only=True
            ))
        return probe, document
    return probe, None


def safe_read_document(candidate):
    try:
        return read_document(candidate)
    except Exception as err:
        probe = Probe('Полные тексты', candidate['title'])
        probe.add(candidate['url'], f'ошибка чтения документа {type(err).__name__}: {err}', False)
        return probe, None


def select_documents(candidates, versions, limit, exclude):
    by_url = {}
    for candidate in candidates:
        url = document_identity(candidate['url'])
        if url in exclude:
            continue
        previous = by_url.get(url)
        if previous is None or candidate['priority'] < previous['priority']:
            by_url[url] = candidate
        if previous:
            by_url[url]['alternates'] = list(dict.fromkeys([*previous['alternates'], *candidate['alternates']]))
            by_url[url]['modified'] = max(previous.get('modified', ''), candidate.get('modified', ''))
    # Within each priority, check the least recently attempted URLs first.
    selected = sorted(by_url.values(), key=lambda item: (
        min(item['priority'], 1) if urlsplit(item['url']).hostname == 'www.federalregister.gov'
        and DOCUMENT.search(item['url']) else item['priority'],
        versions.get(document_identity(item['url']), {}).get('last_attempt', ''),
        not item['date_signal'], -int((item.get('modified') or '0').replace('-', '')), item['url'],
    ))
    # Reserve part of the budget so less prominent links also get a turn.
    if len(selected) > limit and limit >= 4:
        head = selected[:limit - limit // 4]
        tail = sorted(selected[len(head):], key=lambda item: (
            versions.get(document_identity(item['url']), {}).get('last_attempt', ''),
            item.get('queued_since', ''), item['priority'],
        ))
        selected = head + tail
    return selected[:limit], max(0, len(selected) - limit)


def excerpt_changes(before, after):
    edits = []
    for topic in sorted(before.keys() | after.keys()):
        old, new = before.get(topic, []), after.get(topic, [])
        removed = next((v for v in old if v not in new), '')
        added = next((v for v in new if v not in old), '')
        if removed or added:
            edits.append({'topic': topic, 'old': removed, 'new': added})
    return edits


def signal_snapshot(document):
    result = {k: v[:4] for k, v in document.get('signals', {}).items()}
    if document.get('date_mentions'):
        result['Упоминания сроков'] = [snippet for _, snippet in document['date_mentions']]
    return result


def record_version(previous, document, timestamp):
    # Compare only like copies. An alternate format is a baseline, not proof of a revision.
    copies = dict(previous.get('copies', {}))
    legacy = previous.get('verified_url')
    if legacy and previous.get('sha256') and legacy not in copies:
        copies[legacy] = {k: previous[k] for k in ('sha256', 'relevant') if k in previous}
    key = document['url']
    last = copies.get(key, {})
    snapshot = signal_snapshot(document)
    event = None
    if last.get('sha256') != document['sha256'] and (document['relevant'] or last.get('relevant')):
        if last:
            status = 'изменился текст'
        elif copies:
            status = 'впервые прочитана другая копия'
        else:
            status = 'прочитан впервые'
        event = {**document, 'status': status,
                 'edits': excerpt_changes(last['snapshot'], snapshot) if 'snapshot' in last else []}
    copies[key] = {'sha256': document['sha256'], 'relevant': document['relevant'],
                   'snapshot': snapshot, 'read_at': timestamp, 'category': document.get('category', OFFICIAL)}
    return {'copies': copies, 'verified_url': key, 'last_attempt': timestamp}, event

def scan_documents(checks, known_pages, versions, timestamp, queue=None):
    if queue is None:
        queue = {}
    cutoff = (datetime.fromisoformat(timestamp) - timedelta(days=QUEUE_DAYS)).isoformat()
    for key, item in list(queue.items()):
        if key in known_pages or item['last_seen'] < cutoff or not is_official_url(item['url']):
            del queue[key]
    def remember(items):
        for item in items:
            key = document_identity(item['url'])
            if key in known_pages:
                continue
            old = queue.get(key, {})
            merged = {**item, 'last_seen': timestamp, 'queued_since': old.get('queued_since', timestamp)}
            if old and old['last_seen'] == timestamp:
                merged = select_documents([merged, old], {}, 1, set())[0][0]
            queue[key] = merged
    remember(item for check in checks for item in check.documents)
    candidates = list(queue.values())
    normalized_versions = {}
    for url, version in sorted(versions.items(), key=lambda item: item[1].get('last_attempt', '')):
        # Older versions could store an access page in place of the Federal Register text.
        if (urlsplit(url).hostname == 'www.federalregister.gov' and not version.get('verified_url')):
            version = {'last_attempt': version.get('last_attempt', '')}
        normalized_versions[document_identity(url)] = version
    versions = normalized_versions
    # Different discovery URLs can resolve to exactly the same published text.
    # Keep preliminary and published material separate even when the bytes match.
    latest_copy = {}
    for version in versions.values():
        for address, copy in version.get('copies', {}).items():
            key = (address, copy.get('category', PREVIEW if preview_url(address) else OFFICIAL))
            if copy.get('read_at', '') > latest_copy.get(key, {}).get('read_at', ''):
                latest_copy[key] = copy
    read_this_run = set()
    selected, deferred = select_documents(candidates, versions, DOCUMENT_BUDGET, known_pages)
    follow_up = []
    events = []
    formats = {}
    document_checks = []

    with futures.ThreadPoolExecutor(max_workers=8) as pool:
        for round_number in range(2):
            if round_number:
                used = known_pages | {document_identity(item['url']) for item in selected}
                remember(item for item in follow_up if document_identity(item['url']) not in used)
                selected, extra = select_documents(follow_up, versions, ATTACHMENT_BUDGET, used)
                deferred += extra
            for candidate, (probe, document) in zip(selected, pool.map(safe_read_document, selected)):
                document_checks.append(probe)
                url = document_identity(candidate['url'])
                previous = versions.get(url, {})
                versions[url] = {**previous, 'last_attempt': timestamp}
                if document is None:
                    continue
                address = document['url']
                key = (address, document['category'])
                identity = (*key, document['sha256'])
                if identity not in read_this_run:
                    formats[document['kind']] = formats.get(document['kind'], 0) + 1
                    read_this_run.add(identity)
                if key in latest_copy:
                    previous = {**previous, 'copies': {**previous.get('copies', {}), address: latest_copy[key]}}
                versions[url], event = record_version(previous, document, timestamp)
                latest_copy[key] = versions[url]['copies'][address]
                if event:
                    events.append(event)
                if not probe.partial:
                    queue.pop(url, None)
                if not round_number:
                    follow_up.extend(probe.documents)

    cutoff = (datetime.fromisoformat(timestamp) - timedelta(days=35)).isoformat()
    versions = {url: entry for url, entry in versions.items() if entry.get('last_attempt', '') >= cutoff}
    events.sort(key=lambda e: (e['status'] != 'изменился текст', not e['ukraine_context'],
                               '19 апреля 2027' not in e['signals']))
    return document_checks, events, formats, deferred, versions


def check_sources(now):
    since = max('2026-09-01', (now.date() - timedelta(days=90)).isoformat())
    jobs = [
        ('Federal Register', 'Federal Register API', federal_register, (term, since))
        for term in ('Ukraine temporary protected status', 'Ukraine employment authorization',
                     '"employment eligibility verification"', '"automatic extension" "employment authorization"')
    ]
    jobs += [
        ('Public Inspection', 'Public Inspection', public_inspection, ()),
        ('Federal Register', 'GovInfo / GPO', govinfo_register, (now.date(),)),
    ]
    slot = now.toordinal() * 4 + now.hour // 6
    jobs += [(group, 'Карта сайта', sitemap, (group, url, slot)) for group, url in SITEMAPS]
    jobs += [('Федеральные суды', 'RSS федерального суда', court_feed, (url,)) for url in COURT_FEEDS]
    jobs += [(group, name, official_page, (group, name, urls)) for group, name, urls in PAGES]
    jobs += [(group, f'Bing Web — {query}', web_search, (group, query, 'Bing Web'))
             for group, query in QUERY_TERMS]
    priority, others = QUERY_TERMS[:2], QUERY_TERMS[2:]
    offset = ((now.toordinal() * 4 + now.hour // 6) * 3) % len(others)
    google_queries = priority + others[offset:] + others[:offset]
    checks = []
    with futures.ThreadPoolExecutor(max_workers=12) as pool:
        google = pool.submit(google_news_checks, google_queries)
        pending = {pool.submit(action, *args): (group, name) for group, name, action, args in jobs}
        for future in futures.as_completed(pending):
            group, name = pending[future]
            try:
                checks.append(future.result())
            except Exception as err:
                probe = Probe(group, name)
                probe.add('', f'внутренняя ошибка: {type(err).__name__}: {err}', False)
                checks.append(probe)
        checks.extend(google.result())
    return sorted(checks, key=lambda probe: (GROUPS.index(probe.group), probe.name))

def run_url():
    run_id = os.environ.get('GITHUB_RUN_ID')
    repository = os.environ.get('GITHUB_REPOSITORY')
    if run_id and repository:
        return f'https://github.com/{repository}/actions/runs/{run_id}'
    return ''

def show_edits(item):
    lines = []
    for edit in item.get('edits', []):
        lines.append('  - **' + md(edit['topic']) + '**')
        if edit['old']:
            lines.append('    - Раньше в выборке — ' + md(edit['old']))
        if edit['new']:
            lines.append('    - Сейчас в выборке — ' + md(edit['new']))
    return lines

def render(result):
    attempts = [item for check in result['checks'] for item in check['attempts']]
    count_ok = sum(item['ok'] for item in attempts)
    title = '# TPS Ukraine, EAD A12/C19 и Form I-9'
    lines = [title, '', f'Калифорния · **{result["time_local"]}** · {result["status"]}',
             f'Проверено **{count_ok} из {len(attempts)}** запросов.',
             f'Новые записи **{len(result["findings"])}**. Изменённые страницы **{len(result["changes"])}**.', '']
    formats = result['document_formats']
    lines += [f'Извлечён текст из **{sum(formats.values())}** документов, включая **{formats.get("PDF", 0)} PDF**.',
              f'Изменился текст ранее прочитанных документов **{sum(e["status"] == "изменился текст" for e in result["document_events"])}**. '
              f'Впервые прочитаны документы или другие копии **{sum(e["status"] != "изменился текст" for e in result["document_events"])}**.', '',
              f'Ссылок в очереди на чтение или повторную попытку **{result["pending_count"]}**.', '']
    if result['ocr_pages']:
        lines += [f'С помощью OCR распознано страниц **{result["ocr_pages"]}**.', '']
    if result['skipped_searches']:
        lines += [f'Из-за ограничения Google News отложено запросов **{result["skipped_searches"]}**. '
                  'Bing и официальные источники проверялись отдельно.', '']
    if result['run_url']:
        lines += [f'[Журнал GitHub Actions]({result["run_url"]})', '']
    if result['baseline']:
        lines += ['Первый запуск создаёт базу сравнения. Найденные публикации могли появиться раньше.', '']
    lines += ['## Что отслеживается',
              '- **TPS Ukraine.** Решение о продлении или прекращении и дата действия статуса.',
              '- **EAD A12/C19.** Какие карточки или уведомления подпадают под продление и до какой даты.',
              '- **Form I-9 и E-Verify.** Что говорит руководство работодателя о заполнении и повторной проверке.',
              '- **19 апреля 2027 года.** Совпадение даты в тексте выделяется для проверки. '
              'Для TPS, срока карточки EAD и поля Form I-9 нужны отдельные основания.', '']
    for category in (OFFICIAL, PREVIEW, SECONDARY, SEARCH):
        entries = [item for item in result['findings'] if item['category'] == category]
        lines += ['## ' + category, '']
        for item in entries[:30]:
            marker = ' · **упомянуто 19 апреля 2027**' if item['date_signal'] else ''
            date = ' · ' + (date_key(item['published']) or md(item['published'])) if item['published'] else ''
            if not COUNTRY.search(item['title']):
                marker += ' · связь с Украиной требует сверки'
            lines.append(f'- [{md(item["title"])}](<{mdurl(item["url"])}>) · {md(item["source"])}{date}{marker}')
        if len(entries) > 30:
            lines.append(f'- Ещё {len(entries) - 30} записей в [истории запусков](HISTORY.jsonl).')
        if not entries:
            lines.append('Новых записей по доступным каналам не найдено.')
        lines.append('')
    lines += ['## Прочитанные официальные и предварительные документы', '']
    for item in result['document_events'][:20]:
        date = date_key(item['published'])
        date_label = f' · дата в реестре {date}' if date else ''
        lines.append(f'- [{md(item["title"])}](<{mdurl(item["url"])}>) · {item["category"]} · '
                     f'{item["kind"]} · {item["status"]}{date_label}.')
        if 'archive' in item['url'].lower() or '/archivo/' in item['url'].lower():
            lines.append('  - Архивная страница. Сверьте с действующими указаниями.')
        if 'parole' in item['title'].lower() and not PROTECTION.search(item['title']):
            lines.append('  - Материал о parole. Применимость к TPS нужно проверить отдельно.')
        if not item['ukraine_context']:
            lines.append('  - Связь с Украиной по соседним словам не установлена. Применимость нужно проверить.')
        lines += show_edits(item)
        if item['ocr'].get('recognized'):
            lines.append('  - В тексте есть фрагменты OCR. Даты из таких фрагментов нужно сверять со сканом.')
        for topic, excerpts in item['signals'].items():
            lines.append(f'  - **{topic}.** {md(excerpts[0])}')
        for date, context in item['date_mentions'][:3]:
            lines.append(f'  - **Дата в тексте {md(date)}.** {md(context)}')
    if len(result['document_events']) > 20:
        lines.append(f'Ещё {len(result["document_events"])-20} документов в [истории](HISTORY.jsonl).')
    if not result['document_events']:
        lines.append('В проверенных текстах новых тематических документов или изменений не обнаружено.')
    lines += ['', 'Дата первого чтения может отличаться от даты публикации. '
              'Упоминания дат приводятся с фрагментами текста для сверки.', '']
    if result['documents_deferred']:
        lines += [f'Из-за ограничения числа загрузок отложено ссылок — {result["documents_deferred"]}.', '']
    lines += ['## Изменения на отслеживаемых страницах', '']
    if not result['changes']:
        lines.append('Изменений среди полученных страниц с предыдущей версией не обнаружено.')
    for item in result['changes']:
        lines.append(f'- [{md(item["title"])}](<{mdurl(item["url"])}>) · {item["category"]}')
        lines += show_edits(item)
        updated = item['changed_signals']
        if updated:
            lines.append('  - Изменились фрагменты по темам ' + ', '.join(updated) + '.')
        elif not item.get('edits'):
            lines.append('  - Изменился текст за пределами отслеживаемых фрагментов.')
    lines += ['', '## Фрагменты по ключевым темам', '']
    for item in result['focus_pages']:
        lines.append(f'- [{md(item["title"])}](<{mdurl(item["url"])}>) · {item["category"]}')
        for topic, excerpts in item['signals'].items():
            lines.append(f'  - **{topic}.** {md(excerpts[0])}')
        for date, context in item.get('date_mentions', [])[:3]:
            lines.append(f'  - **Дата в тексте {md(date)}.** {md(context)}')
    if not result['focus_pages']:
        lines.append('Ключевые фрагменты в доступных источниках не извлечены.')
    lines += ['', '## Охват и ошибки доступа', '', '| Источник | Проверка | Результат |',
              '|---|---|---|']
    for check in result['checks']:
        attempts = '<br>'.join(
            (f'[запрос {index}](<{mdurl(item["url"])}>) · ' if item['url'] else '')
            + md(item['status'])
            for index, item in enumerate(check['attempts'], start=1))
        detail = attempts or md(check.get('skipped', ''))
        lines.append(f'| {check["group"]} | {md(check["name"])} | {check["coverage"]} · {detail} |')
    lines += ['', '## Официальные ссылки для сверки', '']
    lines += [f'- [{title}]({url})' for title, url in BASELINE]
    lines += ['', 'Полнота зависит от доступа, индексации и открытости документов. '
              'Карточка поиска, предварительная публикация и сообщение СМИ имеют разный статус.', '']
    return '\n'.join(lines)

def scan_due(now, state):
    # Compare actual instants across the California daylight-saving transitions.
    local = now.astimezone(TZ)
    slot = local.replace(hour=(local.hour // 6) * 6, minute=33, second=0, microsecond=0)
    if local < slot:
        slot -= timedelta(hours=6)
    try:
        last = datetime.fromisoformat(state['last_run'])
    except (KeyError, TypeError, ValueError):
        return True
    return not (state.get('last_core_ok') and last.tzinfo and
                slot.timestamp() <= last.timestamp() <= now.timestamp())


def schedule_gate():
    due = (os.environ.get('GITHUB_EVENT_NAME') != 'schedule' or
           scan_due(datetime.now(TZ), load_state(BASE / 'state.json')))
    with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as output:
        print('scan=' + str(due).lower(), file=output)
    if not due:
        message = 'За этот период уже получен отчёт с ответами основных каналов. Повторный поиск пропущен.'
        print(message)
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as summary:
            print(message, file=summary)

def run(directory=BASE):
    now = datetime.now(TZ)
    state_path = directory / 'state.json'
    history_path = directory / 'HISTORY.jsonl'
    old = load_state(state_path)
    seen = set(old.get('seen_ids', old.get('seen_urls', old.get('seen', []))))
    old_pages = old.get('pages', {})
    pages = dict(old_pages)
    found = {}
    changes = []
    focus_pages = []
    checks = check_sources(now)
    for check in checks:
        for item in check.records:
            previous = found.get(item['id'])
            if previous is None or (previous['category'] == SEARCH and item['category'] != SEARCH):
                found[item['id']] = item
            elif item['date_signal']:
                previous['date_signal'] = True
        for url, page in check.pages.items():
            previous = old_pages.get(url)
            if previous and previous['sha256'] != page['sha256']:
                changed = [key for key in page['signals'].keys() | previous['signals'].keys()
                           if page['signals'].get(key) != previous['signals'].get(key)]
                changes.append({'url': url, 'title': page['title'], 'category': page['category'],
                                'changed_signals': sorted(changed), 'before': previous['signals'],
                                'after': page['signals'],
                                'edits': excerpt_changes(signal_snapshot(previous), signal_snapshot(page))})
            if page['signals'] and (
                    '19 апреля 2027' in page['signals'] or check.name in (
                        'USCIS — TPS Ukraine', 'E-Verify — уведомление по Украине',
                        'I-9 Central — продления EAD для TPS, M-274 §5.3')):
                focus_pages.append({'url': url, **page})
            pages[url] = page
    current_pages = {url for check in checks for url in check.pages}
    queue = old.get('pending_documents', {})
    document_checks, document_events, formats, deferred, versions = scan_documents(
        checks, current_pages, old.get('document_versions', {}), now.isoformat(), queue
    )
    findings = sorted((item for key, item in found.items() if key not in seen and item['url'] not in seen),
                      key=lambda item: (item['date_signal'], date_key(item['published']), item['title']),
                      reverse=True)
    direct_ok = any(probe.pages and probe.group in ('USCIS', 'DHS', 'E-Verify', 'I-9 Central')
                    for probe in checks)
    registry_ok = any(probe.group == 'Federal Register' and probe.coverage == 'проверен' for probe in checks)
    search_ok = any(probe.name.startswith(('Google News', 'Bing Web')) and probe.coverage == 'проверен'
                    for probe in checks)
    success = direct_ok and registry_ok and search_ok
    all_checks = checks + document_checks
    all_ok = all(probe.coverage == 'проверен' for probe in all_checks) and not deferred
    result = {
        'time_local': now.strftime('%d.%m.%Y %H:%M:%S %Z'), 'timestamp': now.isoformat(),
        'run_url': run_url(), 'baseline': not old.get('last_run'), 'findings': findings,
        'status': 'все каналы ответили' if all_ok else (
            'частичная проверка' if success else 'недоступен один или несколько основных каналов'),
        'core': {'official_page': direct_ok, 'federal_register': registry_ok, 'web_search': search_ok},
        'checks': [{'group': p.group, 'name': p.name, 'coverage': p.coverage,
                    'attempts': p.attempts, 'skipped': p.skipped}
                   for p in all_checks],
        'ocr_pages': sum(probe.ocr_pages for probe in document_checks),
        'skipped_searches': sum(bool(probe.skipped) for probe in checks),
        'changes': changes, 'focus_pages': focus_pages, 'pending_count': len(queue),
        'document_events': document_events, 'document_formats': formats, 'documents_deferred': deferred,
    }
    report = render(result)
    save_atomic(directory / 'LATEST_REPORT.md', report)
    with history_path.open('a', encoding='utf-8') as handle:
        handle.write(json.dumps(result, ensure_ascii=False, separators=(',', ':')) + '\n')
    save_atomic(state_path, json.dumps({
        'schema_version': 6, 'pending_documents': queue, 'last_core_ok': success, 'last_run': now.isoformat(),
        'seen_ids': sorted(seen | found.keys()), 'pages': pages, 'document_versions': versions,
    }, ensure_ascii=False, indent=2) + '\n')
    print('\n'.join(report.splitlines()[:9]))
    for probe in all_checks:
        detail = probe.skipped or ' / '.join(item['status'] for item in probe.attempts)
        print(f'{probe.group} | {probe.name} | {probe.coverage} | {detail}')
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary:
        with open(summary, 'a', encoding='utf-8') as handle:
            handle.write(report)
    return 0 if success else 2

if __name__ == '__main__':
    raise SystemExit(run(Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else BASE))
