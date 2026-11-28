#!/usr/bin/env python3
"""Генератор SVG-листов профиля в стиле даташита.

Данные берутся из GitHub API. Переменные окружения:
  GH_TOKEN       токен с доступом на чтение ко всем репозиториям, включая закрытые
  AUTHOR_EMAILS  почты, с которых ты коммитишь, через запятую (хранятся в секретах,
                 чтобы не публиковать их в репозитории)
Без GH_TOKEN скрипт ничего не делает и завершается без ошибки.
"""
from __future__ import annotations

import base64
import html
import io
import json
import logging
import math
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from fontTools import subset
from fontTools.ttLib import TTFont

ROOT = Path(__file__).resolve().parent.parent
CFG = json.loads((ROOT / 'profile.json').read_text(encoding='utf-8'))
ICONS = json.loads((ROOT / 'scripts' / 'icons.json').read_text(encoding='utf-8'))
FONTS = ROOT / 'fonts'
OUT = ROOT / 'assets'
API = 'https://api.github.com'
TOKEN = os.environ.get('GH_TOKEN', '').strip()
EMAILS = {e.strip().lower() for e in re.split(r'[,;\s]+', os.environ.get('AUTHOR_EMAILS', '')) if e.strip()}
LOGIN = CFG['login']
TZ = timezone(timedelta(hours=CFG['utc_offset']))
W = 840

# ---------------------------------------------------------------- GitHub API

def api(url: str, params: dict | None = None):
    if not url.startswith('http'):
        url = API + url
    if params:
        url += ('&' if '?' in url else '?') + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={
        'Authorization': f'Bearer {TOKEN}',
        'Accept': 'application/vnd.github+json',
        'X-GitHub-Api-Version': '2022-11-28',
        'User-Agent': 'profile-datasheet-generator',
    })
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            body = r.read()
            return (json.loads(body) if body else None), r.headers.get('Link', '')
    except urllib.error.HTTPError as e:
        if e.code in (404, 409, 422, 451):  # нет доступа, пустой репозиторий, несравнимые ветки, блокировка
            return None, ''
        if e.code == 403 and e.headers.get('X-RateLimit-Remaining') != '0':  # репозиторий заблокирован GitHub
            return None, ''
        raise


def paged(path: str, params: dict | None = None) -> list:
    url = API + path + '?' + urllib.parse.urlencode(dict(params or {}, per_page=100))
    out = []
    while url:
        data, link = api(url)
        if not data:
            break
        out.extend(data)
        m = re.search(r'<([^>]+)>;\s*rel="next"', link)
        url = m.group(1) if m else None
    return out


def ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace('Z', '+00:00'))


def is_mine(c: dict) -> bool:
    login = ((c.get('author') or {}).get('login') or '').lower()
    email = (((c.get('commit') or {}).get('author') or {}).get('email') or '').lower()
    return login == LOGIN.lower() or email in EMAILS


def collect() -> dict:
    now = datetime.now(TZ)
    repos = paged('/user/repos', {'affiliation': 'owner', 'visibility': 'all'})
    own = [r for r in repos if not r['fork'] and r['name'].lower() != LOGIN.lower()]  # без репозитория профиля
    forks = [r for r in repos if r['fork']]

    commits: dict[str, tuple[str, datetime]] = {}
    for r in own:
        for c in paged(f"/repos/{r['full_name']}/commits"):
            if is_mine(c):
                commits[c['sha']] = (r['name'], ts(c['commit']['author']['date']))
    for full in CFG.get('extra_repos', []):
        for c in paged(f'/repos/{full}/commits'):
            if is_mine(c):
                commits[c['sha']] = (full.split('/')[-1], ts(c['commit']['author']['date']))

    prs, _ = api('/search/issues', {'q': f'author:{LOGIN} type:pr', 'per_page': 100})
    prs = prs or {'total_count': 0, 'items': []}
    own_prefix = f'{API}/repos/{LOGIN.lower()}/'
    external_prs = [i for i in prs['items'] if not i['repository_url'].lower().startswith(own_prefix)]

    fork_rows = []
    for r in forks:
        info, _ = api(f"/repos/{r['full_name']}")
        parent = (info or {}).get('parent')
        if not parent:
            continue
        head = urllib.parse.quote(f"{LOGIN}:{r['name']}:{r['default_branch']}", safe=':')
        base = urllib.parse.quote(parent['default_branch'], safe='')
        cmp_, _ = api(f"/repos/{parent['full_name']}/compare/{base}...{head}")
        mine = [c for c in (cmp_ or {}).get('commits', []) if is_mine(c)]
        if not mine:
            continue
        for c in mine:
            commits[c['sha']] = (r['name'], ts(c['commit']['author']['date']))
        pr = next((i['title'] for i in external_prs
                   if i['repository_url'].lower() == f"{API}/repos/{parent['full_name']}".lower() and i['state'] == 'open'), None)
        fork_rows.append({'fork': r['full_name'], 'name': r['name'], 'up': parent['full_name'],
                          'stars': parent['stargazers_count'], 'n': len(mine), 'pr': pr})
    fork_rows.sort(key=lambda f: -f['stars'])

    cutoff = now - timedelta(days=730)
    exclude = set(CFG.get('exclude_langs', []))
    langs: Counter = Counter()
    lang_repos = 0
    for r in own:
        if not r.get('pushed_at') or ts(r['pushed_at']) < cutoff:
            continue
        data, _ = api(f"/repos/{r['full_name']}/languages")
        if data:
            lang_repos += 1
            for k, v in data.items():
                if k not in exclude:
                    langs[k] += v

    return {
        'now': now,
        'own': own,
        'commits': [(repo, dt.astimezone(TZ)) for repo, dt in commits.values()],
        'pr_total': prs['total_count'],
        'external_prs': external_prs,
        'forks': fork_rows,
        'langs': langs,
        'lang_repos': lang_repos,
    }

# ---------------------------------------------------------------- text helpers

MONTHS_GEN = ['января', 'февраля', 'марта', 'апреля', 'мая', 'июня', 'июля', 'августа', 'сентября', 'октября', 'ноября', 'декабря']
MONTHS_PREP = ['январе', 'феврале', 'марте', 'апреле', 'мае', 'июне', 'июле', 'августе', 'сентябре', 'октябре', 'ноябре', 'декабре']
MONTHS_SHORT = ['янв', 'фев', 'мар', 'апр', 'май', 'июн', 'июл', 'авг', 'сен', 'окт', 'ноя', 'дек']
DAYS = ['Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Вс']


def plural(n: int, one: str, few: str, many: str) -> str:
    n = abs(n) % 100
    if 10 < n < 20:
        return many
    n1 = n % 10
    return one if n1 == 1 else few if 2 <= n1 <= 4 else many


def in_repos(n: int) -> str:
    return f'в {n} ' + ('репозитории' if n % 10 == 1 and n % 100 != 11 else 'репозиториях')


def num(n: int) -> str:
    return f'{n:,}'.replace(',', ' ')


def pct(p: float) -> str:
    return f'{p:.1f}'.replace('.', ',') + ' %'


def esc(s) -> str:
    return html.escape(str(s), quote=True)


def f1(x: float) -> str:
    r = round(x, 1)
    return str(int(r)) if r == int(r) else str(r)


def wrap(text: str, maxc: int) -> list[str]:
    out, cur = [], ''
    for w in text.split(' '):
        if not cur:
            cur = w
        elif len(cur) + 1 + len(w) <= maxc:
            cur += ' ' + w
        else:
            out.append(cur)
            cur = w
    if cur:
        out.append(cur)
    return out


def human_date(d: date, with_year: bool = True) -> str:
    return f'{d.day} {MONTHS_GEN[d.month - 1]}' + (f' {d.year}' if with_year else '')

# ---------------------------------------------------------------- styles and fonts

SANS = "PS,'Segoe UI',Arial,sans-serif"
COND = "PSC,'Arial Narrow',Arial,sans-serif"
MONO = "PM,Consolas,monospace"

PAL = {
    'light': dict(paper='#FFFFFF', ink='#000000', muted='#575C63', hair='#C6CACF', head='#ECEEF1', spot='#2340C9',
                  pin='#A9AFB6', chip='#1A1D21', chipt='#F2F3F5', chiptop='#2A2E34', chipl='#1D2024', chipr='#141619',
                  mark='#C3C8CF', pad='#DADDE1', trace='#C9CED5'),
    'dark': dict(paper='#11151B', ink='#E9EDF1', muted='#9AA3AD', hair='#2C333C', head='#1A2028', spot='#8FA3FF',
                 pin='#8A939E', chip='#2B3139', chipt='#E9EDF1', chiptop='#414852', chipl='#323840', chipr='#272C33',
                 mark='#DDE2E8', pad='#3A424C', trace='#333B46'),
}

CSS = """
.b-paper{fill:$paper;stroke:$hair;stroke-width:1}
.b-brand{fill:$ink;font:700 30px $COND;letter-spacing:-.01em}
.b-title{fill:$ink;font:600 20px $COND}
.b-sub{fill:$muted;font:400 14px $SANS}
.b-rule{fill:$ink}
.b-hair{stroke:$hair;stroke-width:1}
.b-text{fill:$ink;font:400 14px $SANS}
.b-small{fill:$muted;font:400 12px $SANS}
.b-h{fill:$spot;font:600 18px $COND}
.b-bullet{fill:$ink}
.b-chip{fill:$chip}
.b-pin{fill:$pin}
.b-pin1{fill:$spot}
.b-pinno{fill:$chipt;font:400 10px $MONO;opacity:.7}
.b-pinlabel{fill:$ink;font:400 13px $MONO}
.b-chipname{fill:$chipt;font:600 16px $MONO;letter-spacing:.06em}
.b-chipsub{fill:$chipt;font:400 11px $MONO;opacity:.7}
.b-notch{fill:$paper}
.b-thead{fill:$head}
.b-th{fill:$ink;font:600 13px $COND}
.b-td{fill:$ink;font:400 13px $SANS}
.b-tdv{fill:$ink;font:600 13px $SANS;font-variant-numeric:tabular-nums}
.b-tdm{fill:$muted;font:400 13px $SANS}
.b-tdn{fill:$ink;font:600 13px $COND}
.b-box{fill:$paper;stroke:$ink;stroke-width:1.5}
.b-wire{stroke:$ink;stroke-width:1.5;fill:none}
.b-boxt{fill:$ink;font:600 14px $COND}
.b-open{fill:$spot;font:600 13px $SANS}
.b-heat{fill:$spot}
.b-cell{fill:none;stroke:$hair;stroke-width:1}
.b-hi{fill:$paper}
.b-chiptop{fill:$chiptop}
.b-chipl{fill:$chipl}
.b-chipr{fill:$chipr}
.b-bevel{fill:none;stroke:$chipl;stroke-width:1.2}
.b-mark{fill:$mark;font-family:$MONO}
.b-pad{fill:$pad}
.b-trace{stroke:$trace;stroke-width:1.6;fill:none;stroke-linejoin:round;stroke-linecap:round}
.b-via{fill:$paper;stroke:$trace;stroke-width:1.4}
.b-pulse{stroke:$spot;stroke-width:2.6;fill:none;stroke-linecap:round}
.b-logo{fill:$ink}
.b-logot{fill:$muted;font:400 11.5px $SANS}
.b-area{fill:$spot;fill-opacity:.14}
.b-line{stroke:$spot;stroke-width:2;fill:none;stroke-linejoin:round}
.b-night{fill:$spot;fill-opacity:.07}
.b-dotc{fill:$spot}
.b-zero{fill:$hair}
.b-axis{fill:$muted;font:400 11px $MONO;font-variant-numeric:tabular-nums}
.b-bar{fill:$spot}
.b-life{stroke:$muted;stroke-width:1;stroke-dasharray:4 4}
.b-arrow{stroke:$ink;stroke-width:1.5;fill:none}
.b-arrowd{stroke:$ink;stroke-width:1.5;fill:none;stroke-dasharray:6 4}
.b-junk{stroke:$muted;stroke-width:1.2;fill:none;stroke-dasharray:2 3}
.b-headfill{fill:$ink}
.b-headspot{fill:$spot}
.b-bracket{stroke:$muted;stroke-width:1;fill:none}
.b-commit{fill:$spot}
.b-fp{fill:$paper;stroke:$ink;stroke-width:1.5}
.b-branch{stroke:$spot;stroke-width:2;fill:none}
.b-pr{stroke:$spot;stroke-width:1.5;fill:none;stroke-dasharray:5 4}
.b-label{fill:$ink;font:600 14px $COND}
.b-star{fill:$ink}
@media (prefers-reduced-motion:reduce){.b-pulse{display:none}}
"""

FONT_USE = {
    'b-brand': [('PSC', 700)], 'b-title': [('PSC', 600)], 'b-h': [('PSC', 600)], 'b-th': [('PSC', 600)],
    'b-tdn': [('PSC', 600)], 'b-boxt': [('PSC', 600)], 'b-label': [('PSC', 600)],
    'b-sub': [('PS', 400)], 'b-text': [('PS', 400)], 'b-small': [('PS', 400)], 'b-td': [('PS', 400)],
    'b-tdm': [('PS', 400)], 'b-logot': [('PS', 400)], 'b-tdv': [('PS', 600)], 'b-open': [('PS', 600)],
    'b-pinno': [('PM', 400)], 'b-pinlabel': [('PM', 400)], 'b-chipsub': [('PM', 400)], 'b-axis': [('PM', 400)],
    'b-chipname': [('PM', 600)], 'b-mark': [('PM', 400), ('PM', 600)],
}
FONT_FILES = {
    ('PS', 400): 'IBMPlexSans-Regular.ttf', ('PS', 600): 'IBMPlexSans-SemiBold.ttf',
    ('PSC', 600): 'IBMPlexSansCondensed-SemiBold.ttf', ('PSC', 700): 'IBMPlexSansCondensed-Bold.ttf',
    ('PM', 400): 'IBMPlexMono-Regular.ttf', ('PM', 600): 'IBMPlexMono-SemiBold.ttf',
}
_face_cache: dict = {}


def font_face(family: str, weight: int, chars: str) -> str:
    key = (family, weight, chars)
    if key not in _face_cache:
        opts = subset.Options()
        opts.flavor = 'woff2'
        opts.layout_features = ['kern', 'liga', 'calt', 'tnum']
        opts.name_IDs = ['*']
        opts.hinting = False
        opts.desubroutinize = True
        font = TTFont(FONTS / FONT_FILES[(family, weight)])
        sub = subset.Subsetter(opts)
        sub.populate(text=chars)
        sub.subset(font)
        buf = io.BytesIO()
        font.flavor = 'woff2'
        font.save(buf)
        b64 = base64.b64encode(buf.getvalue()).decode('ascii')
        _face_cache[key] = (f"@font-face{{font-family:{family};font-weight:{weight};"
                            f"src:url(data:font/woff2;base64,{b64}) format('woff2')}}")
    return _face_cache[key]


def render_svg(H: int, body: str, label: str, theme: str) -> str:
    p = dict(PAL[theme], SANS=SANS, COND=COND, MONO=MONO)
    css = re.sub(r'\$(\w+)', lambda m: p[m.group(1)], CSS).replace('\n', '')
    used = {c for group in re.findall(r'class="([^"]+)"', body) for c in group.split()}
    fonts = sorted({f for c in used for f in FONT_USE.get(c, [])})
    texts = re.findall(r'<text[^>]*>(.*?)</text>', body, re.S)
    chars = ''.join(sorted(set(html.unescape(re.sub(r'<[^>]+>', '', ''.join(texts))) + ' 0123456789')))
    faces = ''.join(font_face(fam, w, chars) for fam, w in fonts)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" '
            f'role="img" aria-label="{esc(label)}"><title>{esc(label)}</title><style>{faces}{css}</style>{body}</svg>')

# ---------------------------------------------------------------- sheets


def paper(H: int) -> str:
    return f'<rect x=".5" y=".5" width="839" height="{H - 1}" class="b-paper"/>'


def heading(t: str) -> str:
    return f'<text x="30" y="40" class="b-h">{esc(t)}</text>'


def caption(H: int, *lines: str) -> str:
    n = len(lines)
    return ''.join(f'<text x="420" y="{H - 20 - (n - 1 - i) * 18}" text-anchor="middle" class="b-small">{esc(t)}</text>'
                   for i, t in enumerate(lines))


def star(cx: float, cy: float, r: float) -> str:
    pts = []
    for i in range(10):
        a = -math.pi / 2 + i * math.pi / 5
        rr = r if i % 2 == 0 else r * 0.45
        pts.append(f'{f1(cx + rr * math.cos(a))},{f1(cy + rr * math.sin(a))}')
    return f'<polygon points="{" ".join(pts)}" class="b-star"/>'


def sheet_title(today: date) -> tuple[int, str]:
    H = 644
    C, S, sc, cx, cy, ZT = math.cos(math.pi / 6), 0.5, 18, 420, 292, 1.2

    def iso(x, y, z=0.0):
        return cx + (x - y) * C * sc, cy + (x + y) * S * sc - z * sc

    def poly(pts, cls):
        return f'<polygon points="{" ".join(f"{f1(X)},{f1(Y)}" for X, Y in (iso(*p) for p in pts))}" class="{cls}"/>'

    sides = [('-y', True, lambda d, l: (l, -d)), ('-x', True, lambda d, l: (-d, l)),
             ('+x', False, lambda d, l: (d, l)), ('+y', False, lambda d, l: (l, d))]
    pulse = {'+x': (2, 6), '+y': (3, 7), '-x': (1, 5), '-y': (4, 8)}
    traces = {True: [], False: []}
    pins = {True: [], False: []}
    pn = 0
    for key, back, m in sides:
        for k in range(10):
            t = -4.05 + k * 0.9
            t2 = t * 1.45
            d1 = 6.6 + (k % 3) * 0.5
            d2 = d1 + abs(t2 - t)
            dend = max(d2 + 0.8, 10.2 + ((k * 7) % 4) * 0.45)
            scr = [iso(*m(d, l)) for d, l in ((6.2, t), (d1, t), (d2, t2), (dend, t2))]
            dstr = 'M' + ' L'.join(f'{f1(a)} {f1(b)}' for a, b in scr)
            traces[back].append(f'<path d="{dstr}" class="b-trace"/>')
            ex, ey = scr[-1]
            traces[back].append(f'<ellipse cx="{f1(ex)}" cy="{f1(ey)}" rx="3.4" ry="2" class="b-via"/>')
            if k in pulse[key]:
                ln = sum(math.dist(scr[i], scr[i - 1]) for i in range(1, len(scr)))
                dur = 2.3 + (pn * 0.41) % 1.3
                traces[back].append(
                    f'<path d="{dstr}" class="b-pulse" stroke-dasharray="16 {f1(ln + 16)}" stroke-dashoffset="16">'
                    f'<animate attributeName="stroke-dashoffset" from="16" to="{f1(-ln)}" dur="{dur:.2f}s" '
                    f'begin="{pn * 0.5:.2f}s" repeatCount="indefinite"/></path>')
                pn += 1
            pins[back].append(poly([(*m(d, l), 0) for d, l in ((5.05, t - .27), (6.4, t - .27), (6.4, t + .27), (5.05, t + .27))], 'b-pad'))
            pins[back].append(poly([(*m(d, l), .05) for d, l in ((5.4, t - .16), (6.2, t - .16), (6.2, t + .16), (5.4, t + .16))], 'b-pin'))
            pins[back].append(poly([(*m(d, l), z) for d, l, z in ((5.0, t - .16, .5), (5.0, t + .16, .5), (5.4, t + .16, .05), (5.4, t - .16, .05))], 'b-pin'))
    b = 5
    body = (poly([(b, -b, 0), (b, b, 0), (b, b, ZT), (b, -b, ZT)], 'b-chipr')
            + poly([(-b, b, 0), (b, b, 0), (b, b, ZT), (-b, b, ZT)], 'b-chipl')
            + poly([(-b, -b, ZT), (b, -b, ZT), (b, b, ZT), (-b, b, ZT)], 'b-chiptop')
            + poly([(-b + .45, -b + .45, ZT), (b - .45, -b + .45, ZT), (b - .45, b - .45, ZT), (-b + .45, b - .45, ZT)], 'b-bevel'))

    def M(x, y):
        X, Y = iso(x, y, ZT)
        return f'matrix({C:.4f},{-S},{C:.4f},{S},{f1(X)},{f1(Y)})'

    datecode = f'{today:%y}{today.isocalendar()[1]:02d} A'
    body += f'<text transform="{M(-0.7, 0)}" text-anchor="middle" class="b-mark" style="font-size:36px;font-weight:600;letter-spacing:3px">MS0RM</text>'
    body += f'<text transform="{M(1.2, 0)}" text-anchor="middle" class="b-mark" style="font-size:15px;letter-spacing:1px">KP-2018 PERM RU</text>'
    body += f'<text transform="{M(2.5, 0)}" text-anchor="middle" class="b-mark" style="font-size:15px;letter-spacing:1px">{datecode}</text>'
    body += f'<circle r="7" transform="{M(-3.6, 3.6)}" class="b-mark" style="opacity:.45"/>'

    s = paper(H)
    s += f'<text x="30" y="46" class="b-brand">{esc(CFG["brand"])}</text>'
    s += f'<text x="810" y="34" text-anchor="end" class="b-title">{esc(CFG["name"])}</text>'
    s += f'<text x="810" y="54" text-anchor="end" class="b-sub">{esc(CFG["role"])}</text>'
    s += '<rect x="30" y="66" width="780" height="3" class="b-rule"/>'
    s += f'<text x="30" y="90" class="b-text">{esc(CFG["tagline"])}</text>'
    s += f'<text x="810" y="90" text-anchor="end" class="b-small">Ред. {today:%Y-%m}</text>'
    s += '<line x1="30" y1="102.5" x2="810" y2="102.5" class="b-hair"/>'
    s += ''.join(traces[True]) + ''.join(pins[True]) + body + ''.join(traces[False]) + ''.join(pins[False])
    s += '<text x="420" y="492" text-anchor="middle" class="b-small">Рис. 1. MS0RM в корпусе QFP-40</text>'
    s += '<line x1="30" y1="508.5" x2="810" y2="508.5" class="b-hair"/>'
    cw = 780 / 8
    for i, (icon, name) in enumerate(CFG['logos'][:16]):
        mx = 30 + (i % 8) * cw + cw / 2
        top = 526 + (i // 8) * 58
        s += f'<g transform="translate({f1(mx - 13)} {top}) scale({26 / 24:.4f})"><path d="{ICONS.get(icon, "")}" class="b-logo"/></g>'
        s += f'<text x="{f1(mx)}" y="{top + 44}" text-anchor="middle" class="b-logot">{esc(name)}</text>'
    return H, s


def sheet_features(left_pins: list[str]) -> tuple[int, str]:
    body, y = '', 76
    for f in CFG['features']:
        lines = wrap(f, 44)
        body += f'<rect x="30" y="{y - 9}" width="6" height="6" class="b-bullet"/>'
        body += ''.join(f'<text x="46" y="{y + i * 20}" class="b-text">{esc(l)}</text>' for i, l in enumerate(lines))
        y += len(lines) * 20 + 10
    H = max(344, y + 14)
    s = paper(H) + heading('Особенности') + body
    right = CFG['tech_pins'][:8]
    s += '<rect x="560" y="50" width="130" height="240" rx="3" class="b-chip"/><path d="M617 50 a8 8 0 0 0 16 0 Z" class="b-notch"/>'
    for i in range(8):
        py = 68 + i * 28
        s += f'<rect x="540" y="{py - 4}" width="20" height="8" class="{"b-pin1" if i == 0 else "b-pin"}"/>'
        s += f'<rect x="690" y="{py - 4}" width="20" height="8" class="b-pin"/>'
        s += f'<text x="568" y="{py + 3.5}" class="b-pinno">{i + 1}</text>'
        s += f'<text x="682" y="{py + 3.5}" text-anchor="end" class="b-pinno">{16 - i}</text>'
        if i < len(left_pins):
            s += f'<text x="532" y="{py + 4.5}" text-anchor="end" class="b-pinlabel">{esc(left_pins[i])}</text>'
        if i < len(right):
            s += f'<text x="718" y="{py + 4.5}" class="b-pinlabel">{esc(right[i])}</text>'
    s += '<text x="625" y="168" text-anchor="middle" class="b-chipname">MS0RM</text>'
    s += '<text x="625" y="186" text-anchor="middle" class="b-chipsub">2018</text>'
    s += '<text x="625" y="318" text-anchor="middle" class="b-small">Рис. 2. Выводы: языки слева, технологии справа</text>'
    return H, s


def table(H: int, title: str, cols: list[tuple[str, int]], rows: list[list[tuple[str, str]]], row_h=None) -> str:
    s = paper(H) + heading(title)
    s += '<rect x="30" y="56" width="780" height="30" class="b-thead"/>'
    s += ''.join(f'<text x="{x}" y="76" class="b-th">{esc(t)}</text>' for t, x in cols)
    return s


def sheet_stats(st: dict) -> tuple[int, str]:
    rows = st['rows']
    rh = 36
    H = 86 + len(rows) * rh + 26
    s = table(H, 'Характеристики', [('Параметр', 42), ('Значение', 330), ('Примечание', 430)], [])
    for i, (a, b, c) in enumerate(rows):
        y = 86 + i * rh
        s += (f'<text x="42" y="{y + 23}" class="b-td">{esc(a)}</text>'
              f'<text x="330" y="{y + 23}" class="b-tdv">{esc(b)}</text>'
              f'<text x="430" y="{y + 23}" class="b-tdm">{esc(c)}</text>'
              f'<line x1="30" y1="{y + rh + .5}" x2="810" y2="{y + rh + .5}" class="b-hair"/>')
    return H, s


def sheet_projects(open_map: dict) -> tuple[int, str]:
    y, rows = 86, []
    for p in CFG['projects']:
        dl, sl = wrap(p['desc'], 40), wrap(p['stack'], 22)
        h = max(len(dl), len(sl)) * 18 + 18
        rows.append((p, dl, sl, y, h))
        y += h
    H = y + 26
    s = table(H, 'Проекты', [('Репозиторий', 42), ('Описание', 240), ('Стек', 545), ('Код', 722)], [])
    for p, dl, sl, y, h in rows:
        is_open = open_map.get(p['repo'], False)
        s += f'<text x="42" y="{y + 22}" class="b-tdn">{esc(p["repo"])}</text>'
        s += ''.join(f'<text x="240" y="{y + 22 + i * 18}" class="b-td">{esc(l)}</text>' for i, l in enumerate(dl))
        s += ''.join(f'<text x="545" y="{y + 22 + i * 18}" class="b-tdm">{esc(l)}</text>' for i, l in enumerate(sl))
        s += f'<text x="722" y="{y + 22}" class="{"b-open" if is_open else "b-tdm"}">{"открыт" if is_open else "закрыт"}</text>'
        s += f'<line x1="30" y1="{y + h + .5}" x2="810" y2="{y + h + .5}" class="b-hair"/>'
    return H, s


def sheet_forks(forks: list[dict]) -> tuple[int, str]:
    row_h = 124
    H = 64 + max(1, len(forks)) * row_h + 8
    s = paper(H) + ('<defs><marker id="prA" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="7" markerHeight="7" '
                    'orient="auto-start-reverse"><path d="M0 0 L10 5 L0 10 z" class="b-headspot"/></marker></defs>')
    s += heading('Форки с доработками')
    if not forks:
        return H, s + '<text x="40" y="110" class="b-td">Форков с моими коммитами пока нет.</text>'
    for i, f in enumerate(forks):
        top = 64 + i * row_h
        yu, yf, fx = top + 30, top + 70, 200
        stars = num(f['stars'])
        s += f'<text x="40" y="{top + 18}" class="b-label">{esc(f["up"])}</text>'
        s += f'<text x="800" y="{top + 18}" text-anchor="end" class="b-tdv">{stars}</text>'
        s += star(800 - len(stars) * 7.6 - 10, top + 13.5, 6)
        s += f'<line x1="40" y1="{yu}" x2="800" y2="{yu}" class="b-wire"/>'
        dots = min(f['n'], 24)
        step = min(28, (780 - (fx + 80)) / max(1, dots - 1)) if dots > 1 else 0
        last = fx + 80 + (dots - 1) * step
        show_pr = bool(f['pr']) and last + 330 < 820
        end = last + 20 if show_pr else 780
        s += f'<path d="M{fx} {yu} C {fx + 30} {yu}, {fx + 30} {yf}, {fx + 70} {yf} H {f1(end)}" class="b-branch"/>'
        s += f'<circle cx="{fx}" cy="{yu}" r="4.5" class="b-fp"/>'
        s += ''.join(f'<circle cx="{f1(fx + 80 + k * step)}" cy="{yf}" r="4.5" class="b-commit"/>' for k in range(dots))
        note = f'{f["n"]} {plural(f["n"], "мой коммит", "моих коммита", "моих коммитов")}'
        if show_pr:
            s += (f'<path d="M{f1(last + 20)} {yf} C {f1(last + 60)} {yf}, {f1(last + 60)} {yu}, {f1(last + 100)} {yu}" '
                  f'class="b-pr" marker-end="url(#prA)"/>')
            room = int((800 - (last + 112)) / 6.6)
            title = f['pr'] if len(f['pr']) <= room else f['pr'][:room - 1] + '…'
            s += f'<text x="{f1(last + 112)}" y="{yu + 17}" class="b-open">PR открыт</text>'
            s += f'<text x="{f1(last + 112)}" y="{yu + 33}" class="b-small">{esc(title)}</text>'
        else:
            note += ' поверх исходного проекта' + (', PR открыт' if f['pr'] else '')
        s += f'<text x="{fx + 70}" y="{yf + 28}" class="b-td"><tspan class="b-tdn">{esc(f["fork"])}</tspan>, {esc(note)}</text>'
    return H, s


LEVELS = (0, .22, .45, .72, 1)


def lvl(n: int) -> int:
    return 0 if n == 0 else 1 if n < 5 else 2 if n < 15 else 3 if n < 40 else 4


def sheet_activity(daily: dict, start: date, today: date, extra: list[str]) -> tuple[int, str]:
    grid0 = start - timedelta(days=start.weekday())
    weeks = ((today - grid0).days // 7) + 1
    total = sum(daily.get(start + timedelta(days=i), 0) for i in range((today - start).days + 1))
    s_lines = (f'Рис. 3. Коммиты по дням с {human_date(start, start.year != today.year)} по {human_date(today)}, всего {num(total)}.',
               'Учтены свои репозитории' + (' и ' + ', '.join(extra) if extra else '') + '.')
    if weeks <= 10:
        x0, cw, top, rh = 30, 780 / 7, 86, 44
        H = top + weeks * rh + 66
        s = paper(H) + heading('Активность') + '<rect x="30" y="56" width="780" height="30" class="b-thead"/>'
        s += ''.join(f'<text x="{f1(x0 + i * cw + 12)}" y="76" class="b-th">{t}</text>' for i, t in enumerate(DAYS))
        for w in range(weeks):
            for dw in range(7):
                d = grid0 + timedelta(days=w * 7 + dw)
                x, y = x0 + dw * cw, top + w * rh
                if start <= d <= today:
                    n = daily.get(d, 0)
                    l = lvl(n)
                    hi = ' b-hi' if l >= 3 else ''
                    if l:
                        s += f'<rect x="{f1(x)}" y="{y}" width="{f1(cw)}" height="{rh}" class="b-heat" fill-opacity="{LEVELS[l]}"/>'
                    label = f'{d.day} {MONTHS_SHORT[d.month - 1]}' if d.day == 1 else str(d.day)
                    s += f'<text x="{f1(x + 10)}" y="{y + 17}" class="b-small{hi}">{label}</text>'
                    if n:
                        s += f'<text x="{f1(x + cw - 10)}" y="{y + rh - 11}" text-anchor="end" class="b-tdv{hi}">{n}</text>'
                s += f'<rect x="{f1(x)}" y="{y}" width="{f1(cw)}" height="{rh}" class="b-cell"/>'
        return H, s + caption(H, *s_lines)
    # long range: GitHub-style grid, columns are weeks
    weeks = min(weeks, 53)
    grid0 = today - timedelta(days=today.weekday()) - timedelta(weeks=weeks - 1)
    x0, top = 70, 76
    cell = min(18.0, (780 - 40) / weeks - 2)
    H = top + 7 * (cell + 2) + 70
    s = paper(H) + heading('Активность')
    s += ''.join(f'<text x="{x0 - 10}" y="{f1(top + i * (cell + 2) + cell * .75)}" text-anchor="end" class="b-small">{t}</text>'
                 for i, t in enumerate(DAYS) if i % 2 == 0)
    last_month = None
    for w in range(weeks):
        x = x0 + w * (cell + 2)
        mon = grid0 + timedelta(weeks=w)
        if mon.month != last_month:
            s += f'<text x="{f1(x)}" y="{top - 8}" class="b-small">{MONTHS_SHORT[mon.month - 1]}</text>'
            last_month = mon.month
        for dw in range(7):
            d = mon + timedelta(days=dw)
            if d > today or d < start:
                continue
            y = top + dw * (cell + 2)
            l = lvl(daily.get(d, 0))
            s += (f'<rect x="{f1(x)}" y="{f1(y)}" width="{f1(cell)}" height="{f1(cell)}" class="b-heat" fill-opacity="{LEVELS[l]}"/>'
                  if l else f'<rect x="{f1(x + .5)}" y="{f1(y + .5)}" width="{f1(cell - 1)}" height="{f1(cell - 1)}" class="b-cell"/>')
    return H, s + caption(H, *s_lines)


def sheet_hours(punch: list[list[int]], total: int, night_share: float) -> tuple[int, str]:
    hours = [sum(punch[d][h] for d in range(7)) for h in range(24)]
    x0, step, g_top, g_base, band_b, H = 90, 30, 70, 160, 348, 432
    hx = lambda h: x0 + h * step + 15
    top_v = max(50, math.ceil(max(hours) / 50) * 50)
    k = 90 / top_v
    s = paper(H) + heading('Время коммитов')
    s += f'<rect x="{x0}" y="{g_top - 8}" width="{6 * step}" height="{band_b - g_top + 8}" class="b-night"/>'
    s += f'<rect x="{x0 + 22 * step}" y="{g_top - 8}" width="{2 * step}" height="{band_b - g_top + 8}" class="b-night"/>'
    for v in (0, top_v // 2, top_v):
        y = g_base - v * k
        s += (f'<line x1="{x0}" y1="{f1(y)}" x2="{x0 + 24 * step}" y2="{f1(y)}" class="b-hair"/>'
              f'<text x="{x0 - 8}" y="{f1(y + 4)}" text-anchor="end" class="b-axis">{v}</text>')
    pts = [(hx(h), g_base - v * k) for h, v in enumerate(hours)]
    line = ' L'.join(f'{f1(a)} {f1(b)}' for a, b in pts)
    s += f'<path d="M{hx(0)} {g_base} L{line} L{hx(23)} {g_base} Z" class="b-area"/><path d="M{line}" class="b-line"/>'
    peak = max(range(24), key=lambda h: hours[h])
    px, py = pts[peak]
    lx, anchor = (px + 9, 'start') if peak < 20 else (px - 9, 'end')
    s += f'<circle cx="{f1(px)}" cy="{f1(py)}" r="3.5" class="b-dotc"/><text x="{f1(lx)}" y="{f1(py + 4)}" text-anchor="{anchor}" class="b-tdv">{hours[peak]}</text>'
    vmax = max(max(r) for r in punch) or 1
    for d, row in enumerate(punch):
        y = 190 + d * 24
        s += f'<text x="{x0 - 8}" y="{y + 4}" text-anchor="end" class="b-small">{DAYS[d]}</text>'
        for h, v in enumerate(row):
            s += (f'<circle cx="{hx(h)}" cy="{y}" r="{f1(math.sqrt(v / vmax) * 10.5)}" class="b-dotc" fill-opacity=".85"/>'
                  if v else f'<circle cx="{hx(h)}" cy="{y}" r="1.3" class="b-zero"/>')
    s += ''.join(f'<text x="{hx(h)}" y="366" text-anchor="middle" class="b-axis">{h:02d}:00</text>' for h in range(0, 24, 3))
    s += caption(H, f'Рис. 4. Коммиты по часам и дням недели, {CFG["tz_label"]}, всего {num(total)} {plural(total, "коммит", "коммита", "коммитов")}.',
                 f'Затенены часы с 22:00 до 06:00, на них приходится {round(night_share)} % коммитов.')
    return H, s


def sheet_langs(langs: list[tuple[str, float]], n_repos: int) -> tuple[int, str]:
    top, rh = 70, 26
    H = top + len(langs) * rh + 44
    sx = 430 / max(p for _, p in langs)
    s = paper(H) + heading('Состав кода')
    for i, (n, p) in enumerate(langs):
        y = top + i * rh + 12
        w = p * sx
        s += (f'<text x="42" y="{y + 5}" class="b-td">{esc(n)}</text>'
              f'<rect x="180" y="{y - 5}" width="{f1(max(w, 1.5))}" height="10" class="b-bar"/>'
              f'<text x="{f1(190 + w)}" y="{y + 5}" class="b-tdv">{pct(p)}</text>')
    s += caption(H, f'Рис. 5. Доля кода {in_repos(n_repos)} с коммитами за два года, без HTML и CSS')
    return H, s


def sheet_vpn() -> tuple[int, str]:
    H = 304
    s = paper(H) + heading('Типовая схема включения')
    s += '<text x="40" y="86" class="b-small">Клиенты на amneziawg</text>'
    for i, t in enumerate(('Android', 'Windows', 'iOS')):
        y = 98 + i * 42
        s += f'<rect x="40" y="{y}" width="150" height="32" class="b-box"/><text x="115" y="{y + 21}" text-anchor="middle" class="b-boxt">{t}</text>'
    s += '<path d="M190 114 H240 M190 156 H240 M190 198 H240 M240 114 V198 M240 156 H320" class="b-wire"/>'
    s += '<text x="250" y="148" class="b-small">туннель</text>'
    s += ('<rect x="320" y="126" width="190" height="60" class="b-box"/><text x="415" y="152" text-anchor="middle" class="b-boxt">Узлы AWG 2.0</text>'
          '<text x="415" y="172" text-anchor="middle" class="b-small">Россия и Латвия</text>')
    s += ('<rect x="630" y="70" width="180" height="60" class="b-box"/><text x="720" y="96" text-anchor="middle" class="b-boxt">Кабинет и Mini App</text>'
          '<text x="720" y="116" text-anchor="middle" class="b-small">React</text>')
    s += ('<rect x="630" y="196" width="180" height="60" class="b-box"/><text x="720" y="222" text-anchor="middle" class="b-boxt">Биллинг</text>'
          '<text x="720" y="242" text-anchor="middle" class="b-small">Go</text>')
    s += '<path d="M720 130 V196" class="b-wire"/><text x="730" y="168" class="b-small">API</text>'
    s += '<path d="M630 226 H570 V156 H510" class="b-wire"/><text x="578" y="196" class="b-small">доступ</text>'
    return H, s + caption(H, 'Рис. 6. Устройство m1ndst0rm VPN')


def sheet_awg() -> tuple[int, str]:
    H, xc, xs = 476, 170, 670
    mid = (xc + xs) / 2
    s = paper(H) + ('<defs><marker id="awgA" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" '
                    'orient="auto-start-reverse"><path d="M0 0 L10 5 L0 10 z" class="b-headfill"/></marker></defs>')
    s += heading('Обмен пакетами AmneziaWG 2.0')
    for x, t in ((xc, 'Клиент'), (xs, 'Сервер')):
        s += (f'<rect x="{x - 70}" y="60" width="140" height="32" class="b-box"/>'
              f'<text x="{x}" y="81" text-anchor="middle" class="b-boxt">{t}</text>'
              f'<line x1="{x}" y1="92" x2="{x}" y2="420" class="b-life"/>')

    def arrow(y, right, cls, label=None):
        a, b = (xc + 2, xs - 3) if right else (xs - 2, xc + 3)
        out = f'<line x1="{a}" y1="{y}" x2="{b}" y2="{y}" class="{cls}" marker-end="url(#awgA)"/>'
        if label:
            out += f'<text x="{f1(mid)}" y="{y - 8}" text-anchor="middle" class="b-td">{esc(label)}</text>'
        return out

    s += arrow(130, True, 'b-arrowd', 'I1…I5: сигнатурные пакеты, похожие на другой протокол')
    s += f'<text x="{f1(mid)}" y="164" text-anchor="middle" class="b-td">Jc мусорных пакетов случайного размера от Jmin до Jmax байт</text>'
    s += ''.join(f'<line x1="{xc + 2}" y1="{y}" x2="{xs - 3}" y2="{y}" class="b-junk" marker-end="url(#awgA)"/>' for y in (176, 186, 196))
    s += arrow(248, True, 'b-arrow', 'Инициация: S1 + 148 байт, тип из диапазона H1')
    s += arrow(298, False, 'b-arrow', 'Ответ: S2 + 92 байта, тип из диапазона H2')
    s += arrow(348, False, 'b-arrowd', 'Или cookie под нагрузкой: S3 + 64 байта, тип из H3')
    s += f'<text x="{f1(mid)}" y="390" text-anchor="middle" class="b-td">Данные: S4 + 32 байта заголовка и тега + полезная нагрузка, тип из H4</text>'
    s += arrow(400, True, 'b-arrow') + arrow(412, False, 'b-arrow')
    s += '<path d="M700 118 H708 V200 H700" class="b-bracket"/><text x="716" y="164" class="b-small">маскировка</text>'
    s += '<path d="M700 226 H708 V416 H700" class="b-bracket"/><text x="716" y="318" class="b-small">WireGuard</text>'
    return H, s + caption(H, 'Рис. 7. Обмен пакетами AmneziaWG 2.0, параметры Jc, S1–S4, H1–H4 и I1–I5 задаются в конфиге')

# ---------------------------------------------------------------- assembly


def build(data: dict) -> list[tuple[str, int, str, str]]:
    now: datetime = data['now']
    today = now.date()
    commits = data['commits']
    total = len(commits)

    year_c = [c for c in commits if c[1].year == today.year]
    month_c = [c for c in year_c if c[1].month == today.month]
    daily = Counter(dt.date() for _, dt in commits)
    punch = [[0] * 24 for _ in range(7)]
    for _, dt in commits:
        punch[dt.weekday()][dt.hour] += 1
    night = sum(punch[d][h] for d in range(7) for h in (22, 23, 0, 1, 2, 3, 4, 5))

    own = data['own']
    open_map = {r['name']: not r['private'] for r in own}
    starred = sorted(((r['stargazers_count'], r['name']) for r in own if r['stargazers_count']), reverse=True)
    forked = sorted(((r['forks_count'], r['name']) for r in own if r['forks_count']), reverse=True)
    lang_total = sum(data['langs'].values()) or 1
    langs = [(k, v * 100 / lang_total) for k, v in data['langs'].most_common(10)]
    ext = data['external_prs']
    fork_commits = sum(f['n'] for f in data['forks'])

    def listing(pairs, limit=3):
        items = [f'{name} {n}' for n, name in pairs[:limit]]
        return ', '.join(items) + (', …' if len(pairs) > limit else '') if items else '—'

    first_year = min((dt.year for _, dt in commits), default=today.year)
    active = len({dt.date() for _, dt in month_c})
    rows = [
        ('Коммиты за всё время', num(total), f'с {first_year} года, все репозитории и почты'),
        (f'Коммиты в {today.year} году', num(len(year_c)), in_repos(len({r for r, _ in year_c}))),
        (f'Коммиты в {MONTHS_PREP[today.month - 1]} {today.year}', num(len(month_c)),
         f'{active} {plural(active, "день", "дня", "дней")} с коммитами из {today.day}'),
        ('Своих репозиториев', num(len(own)),
         f'{sum(open_map.values())} {plural(sum(open_map.values()), "открытый", "открытых", "открытых")}'),
        ('Звёзды', num(sum(n for n, _ in starred)), listing(starred)),
        ('Форки моих репозиториев', num(sum(n for n, _ in forked)), listing(forked)),
        ('Pull requests', num(data['pr_total']),
         (f'1 в чужой проект, {ext[0]["repository_url"].split("/repos/")[-1]}' if len(ext) == 1
          else f'{len(ext)} в чужие проекты' if ext else 'все в своих репозиториях')),
        ('Коммиты в форках чужих проектов', num(fork_commits),
         ', '.join(f'{f["name"]} {f["n"]}' for f in data['forks'][:3]) or '—'),
    ]

    start = date.fromisoformat(CFG['heatmap_start'])
    sheets = [
        ('01-title', *sheet_title(today), f'{CFG["brand"]}, {CFG["name"]}, {CFG["role"]}. Рендер микросхемы MS0RM и логотипы технологий'),
        ('02-features', *sheet_features([k for k, _ in langs[:8]]), 'Особенности и выводы: языки и технологии'),
        ('03-stats', *sheet_stats({'rows': rows}), 'Характеристики: коммиты, репозитории, звёзды, форки и pull requests'),
        ('04-projects', *sheet_projects(open_map), 'Проекты'),
        ('05-forks', *sheet_forks(data['forks']), 'Форки с доработками'),
        ('06-activity', *sheet_activity(daily, start, today, CFG.get('extra_repos', [])), 'Коммиты по дням'),
        ('07-hours', *sheet_hours(punch, total, 100 * night / max(1, total)), 'Коммиты по часам и дням недели'),
        ('08-languages', *sheet_langs(langs, data['lang_repos']), 'Состав кода по языкам'),
        ('09-vpn', *sheet_vpn(), 'Схема m1ndst0rm VPN'),
        ('10-awg', *sheet_awg(), 'Обмен пакетами AmneziaWG 2.0'),
    ]
    return sheets


def main() -> int:
    logging.getLogger('fontTools').setLevel(logging.ERROR)
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    if not TOKEN:
        print('GH_TOKEN не задан, пропускаю обновление.')
        return 0
    if not EMAILS:
        print('AUTHOR_EMAILS не задан: учитываю только коммиты, привязанные к логину.')
    data = collect()
    OUT.mkdir(exist_ok=True)
    for name, H, body, label in build(data):
        for theme in ('light', 'dark'):
            (OUT / f'{name}-{theme}.svg').write_text(render_svg(H, body, label, theme), encoding='utf-8', newline='\n')
    n_c, n_r, n_f = len(data['commits']), len(data['own']), len(data['forks'])
    print(f'Готово: {n_c} {plural(n_c, "коммит", "коммита", "коммитов")}, '
          f'{n_r} {plural(n_r, "репозиторий", "репозитория", "репозиториев")}, '
          f'{n_f} {plural(n_f, "форк", "форка", "форков")} с доработками.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
