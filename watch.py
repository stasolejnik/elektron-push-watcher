#!/usr/bin/env python3
"""
eLektron push watcher.

Uruchamiany cyklicznie przez GitHub Actions (darmowe, bez limitu na publicznym repo).
Sprawdza zastępstwa i ogłoszenia ZSE Bydgoszcz, porównuje z poprzednim stanem
(state.json, commitowany z powrotem do repo przez workflow) i dla nowości publikuje
na temat FCM — appka odbiera to w ElektronFirebaseMessagingService.

WAŻNE: formuły ID muszą być identyczne z Kotlinem (SubstitutionMapper.kt,
AnnouncementMapper.kt), inaczej appka zobaczy "nowe" zastępstwo dwa razy — raz
z pusha, raz gdy sama je zeskrobie za 15 minut. Stąd java_string_hashcode() niżej —
to dokładnie ten sam algorytm co Kotlin/Java String.hashCode().
"""
import json
import os
import re
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

SCHOOL_ID = "zse-bydgoszcz"
SUBS_URL = "https://zastepstwa.zse.bydgoszcz.pl/index.html"
RSS_URLS = [
    ("rss_news", "https://zse.bydgoszcz.pl/rss.xml"),
    ("rss_latest", "https://zse.bydgoszcz.pl/rsslatest.xml"),
]
STATE_PATH = Path(__file__).parent / "state.json"
USER_AGENT = "eLektron-push-watcher/0.3 (+https://github.com/stasolejnik/elektron-push-watcher)"

# (połączenie, odczyt) w sekundach. Serwer szkoły bywa chwilowo nieosiągalny z maszyn
# GitHuba - lepiej szybko ponowić niż czekać, bo przebieg i tak powtórzy się za 5 min.
TIMEOUT = (10, 30)


class SourceUnavailable(Exception):
    """Strona szkoły nie odpowiedziała (sieć, timeout, 5xx). To nie jest błąd watchera."""


def _make_session() -> requests.Session:
    session = requests.Session()
    retry = Retry(
        total=3, connect=3, read=2, status=3,
        backoff_factor=2,  # 0 s, 4 s, 8 s
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET"}),
    )
    session.mount("https://", HTTPAdapter(max_retries=retry))
    session.headers["User-Agent"] = USER_AGENT
    return session


SESSION = _make_session()


def http_get(url: str) -> requests.Response:
    try:
        resp = SESSION.get(url, timeout=TIMEOUT)
        resp.raise_for_status()
        return resp
    except (requests.ConnectionError, requests.Timeout) as e:
        raise SourceUnavailable(f"{url}: brak połączenia ({type(e).__name__})") from e
    except requests.HTTPError as e:
        code = e.response.status_code if e.response is not None else 0
        if code >= 500 or code == 429:
            raise SourceUnavailable(f"{url}: serwer zwrócił {code}") from e
        raise


# Trwałe błędy stron (np. 403, 404) z bieżącego przebiegu. Jedno źródło nie blokuje pushy z drugiego, a przebieg
# bez żadnych zmian kończy się błędem, żeby problem było widać w Actions (patrz main).
_permanent_errors: list[str] = []


def permanent_error(source: str, error: requests.HTTPError) -> None:
    code = error.response.status_code if error.response is not None else "?"
    _permanent_errors.append(f"{source}: serwer zwrócił {code}")
    warn(f"Pominięto źródło - {_permanent_errors[-1]}")


def warn(msg: str) -> None:
    """Ostrzeżenie widoczne w podsumowaniu przebiegu GitHub Actions (bez maila o błędzie)."""
    print(f"::warning::{msg}")


DATE_RE = re.compile(r"Zastępstwa w dniu\s+(\d{2}\.\d{2}\.\d{4})")
# Opis może być pusty ("4 B(1) -" przy złączeniu grup) - jak w aplikacji.
DESC_RE = re.compile(r"^(\d+)\s*([A-Z])(?:\((\d+)\))?\s*-\s*(.*)$")
# Wpis bez klasy (zajęcia łączone), np. "Wychowanie fizyczne - Zajęcia Świetlicowe": przedmiot zamiast
# klasy, zaczyna się od litery - jak CLASSLESS_RE w aplikacji (ZastepstwaParser).
CLASSLESS_RE = re.compile(r"^([^\W\d_][^-]*?)\s+-\s+(\S.*)$")
# Klasy z grupami w jednym opisie, zapisane etykietami z planu: "4I-j2,4D-j2 - Uczniowie przychodzą później"
# (18.10.2026) - jak JOINT_RE w aplikacji. Każda klasa musi mieć grupę; "1 A,1 B - 104" to nadal nieznany opis.
PLAN_LABEL = r"[jJ]\d{1,2}|\d{1,2}/\d{1,2}"
ONE_GROUP = rf"\d+\s*[A-Z]-(?:{PLAN_LABEL})"
ANY_GROUP = rf"\d+\s*[A-Z](?:\(\d+\)|-(?:{PLAN_LABEL}))"
JOINT_RE = re.compile(rf"^({ONE_GROUP}(?:\s*,\s*{ANY_GROUP})*|{ANY_GROUP}(?:\s*,\s*{ANY_GROUP})+)\s*-\s*(.*)$")
JOINT_CLASS = re.compile(rf"(\d+)\s*([A-Z])(?:\((\d+)\)|-({PLAN_LABEL}))")


def java_string_hashcode(s: str) -> int:
    """Replika Kotlin/Java String.hashCode() — 32-bit, potem interpretowana jako unsigned."""
    h = 0
    for ch in s:
        h = (31 * h + ord(ch)) & 0xFFFFFFFF
    return h


def epoch_day(d: date) -> int:
    return (d - date(1970, 1, 1)).days


def substitution_id(date_obj: date, original_teacher: str, lesson_number: int,
                     class_short: str, group_number, room_or_info: str, substitute_teacher: str,
                     subject: str | None = None) -> str:
    """[subject] - przedmiot wpisu bez klasy; w aplikacji (SubstitutionMapper) jest częścią skrótu tylko wtedy."""
    subject_key = f"|{subject}" if subject is not None and not class_short else ""
    room_hash = format(java_string_hashcode(f"{room_or_info}|{substitute_teacher or ''}{subject_key}"), "x")
    group = group_number if group_number is not None else 0
    return f"{epoch_day(date_obj)}|{original_teacher}|{lesson_number}|{class_short}|{group}|{room_hash}"


ARCHIVE_DIR = Path(__file__).parent / "archiwum" / "zastepstwa"


def archive_page(raw: bytes) -> None:
    """Zapisuje stronę zastępstw do archiwum/zastepstwa/, gdy szkoła ją zmieniła (po sumie
    SHA-256). Archiwum służy do testów parsera na prawdziwych stronach z wielu dni (1.0).
    Błąd zapisu nigdy nie przerywa wysyłania pushy."""
    try:
        import hashlib
        from datetime import datetime
        from zoneinfo import ZoneInfo
        digest = hashlib.sha256(raw).hexdigest()
        last_file = ARCHIVE_DIR / ".ostatni-sha256"
        if last_file.exists() and last_file.read_text().strip() == digest:
            return
        ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(ZoneInfo("Europe/Warsaw")).strftime("%Y-%m-%d_%H%M%S")
        (ARCHIVE_DIR / f"{stamp}.html").write_bytes(raw)   # oryginalne bajty (ISO-8859-2)
        last_file.write_text(digest + "\n")
        print(f"Archiwum: zapisano {stamp}.html")
    except Exception as e:  # noqa: BLE001 - archiwum jest dodatkiem
        print(f"::warning::Archiwum stron zastępstw: {e}")


# Ostatnio pobrana strona zastępstw - fetch_notices() czyta z niej informacje szkoły bez drugiego pobrania.
_last_subs_soup = None

# Jak ZastepstwaParser.isPublicationLine w aplikacji: linia zaczyna się od słowa kluczowego, a reszta to wyłącznie
# dni tygodnia, daty, godziny i słowa pomocnicze ("godz.", "g.", "dn.") - znacznik publikacji, nie treść
# ("Publikacja, Czwartek", "Publikacja; środa 21.41"). "Aktualizacja planu: od 14:00 lekcje skrócone" to treść.
PUBLICATION_START = re.compile(r"^(publikacja|opublikowan[oy]|aktualizacja|zaktualizowan[oy])(?![^\W\d_])", re.IGNORECASE)
_META_TOKEN = re.compile(r"\d{1,2}\.\d{1,2}\.\d{2,4}|\d{1,2}[:.]\d{2}|[^\W\d_]+|\d+|\S")
_ALLOWED_META = re.compile(
    r"(?:poniedzia[lł]ek|pon|wtorek|wt|wto|[sś]roda|[sś]r|[sś]ro|czwartek|czw|pi[aą]tek|pt|pi[aą]|sobota|sob|"
    r"niedziela|niedz|ndz|nd|dzi[sś]|dzisiaj|jutro|godz|godzina|g|dn|dnia|r|o|z|w|zast[eę]pstw|zast[eę]pstwa|strony|"
    r"\d{1,2}\.\d{1,2}\.\d{2,4}|\d{1,2}[:.]\d{2}|[.,:;()\-–])", re.IGNORECASE)
_KEYWORD_RE = re.compile(r"^[^\W\d_]{8,}")
_PUBLICATION_KEYWORDS = ("publikacja", "opublikowano", "opublikowany", "aktualizacja", "zaktualizowano", "zaktualizowany")


def _edit_distance(a: str, b: str) -> int:
    """Odległość Damerau-Levenshteina (zamiana sąsiednich liter to jedna zmiana)."""
    d = [[i if j == 0 else j if i == 0 else 0 for j in range(len(b) + 1)] for i in range(len(a) + 1)]
    for i in range(1, len(a) + 1):
        for j in range(1, len(b) + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            d[i][j] = min(d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                d[i][j] = min(d[i][j], d[i - 2][j - 2] + 1)
    return d[len(a)][len(b)]


def _publication_rest(line: str):
    m = PUBLICATION_START.match(line)
    return line[m.end():] if m else None


def is_publication_line(line: str) -> bool:
    """Jak ZastepstwaParser.isPublicationLine: także z literówką w słowie kluczowym ("Atkualizacja godz. 8:00")."""
    line = line.strip()
    rest = _publication_rest(line)
    if rest is None:
        m = _KEYWORD_RE.match(line)
        if not m:
            return False
        first = m.group(0)
        fixed = next((k for k in _PUBLICATION_KEYWORDS if 1 <= _edit_distance(first.lower(), k) <= 2), None)
        if fixed is None:
            return False
        rest = _publication_rest(fixed + line[len(first):])
        if rest is None:
            return False
    # Tylko krótki podpis po godzinie na końcu wiersza, jak w aplikacji.
    rest = re.sub(r"(\d{1,2}[:.]\d{2})\s*\([A-ZĄĆĘŁŃÓŚŹŻ][^\W\d_]{1,2}\)[.,;]?$", r"\1", rest)
    return all(_ALLOWED_META.fullmatch(t) for t in _META_TOKEN.findall(rest))


def _cell_lines(cell) -> list[str]:
    """Linie tekstu komórki jak w aplikacji: <br> i bloki (p, div, li) dzielą linie."""
    from bs4 import NavigableString, Tag
    parts: list[str] = []

    def walk(node):
        if isinstance(node, NavigableString):
            parts.append(str(node).replace("\n", " ").replace("\r", " "))
        elif isinstance(node, Tag):
            name = node.name.lower()
            if name == "br":
                parts.append("\n")
                return
            block = name in ("p", "div", "li")
            if block:
                parts.append("\n")
            for child in node.children:
                walk(child)
            if block:
                parts.append("\n")

    for child in cell.children:
        walk(child)
    return [re.sub(r"[ \t]+", " ", line.replace("\u00a0", " ")).strip() for line in "".join(parts).split("\n")]


def parse_notices(soup) -> list[dict]:
    """
    Informacje szkoły pod datami (np. skrócone lekcje) - te same reguły co ZastepstwaParser.notices
    w aplikacji. ID = data + skrót treści: zmiana treści to nowe powiadomienie.
    """
    import hashlib
    texts: dict[str, list[str]] = {}
    for table in soup.find_all("table"):
        for row in table.find_all("tr"):
            cells = row.find_all(["td", "th"], recursive=False)
            if len(cells) != 1:
                continue
            m = DATE_RE.search(cells[0].get_text(" ", strip=True))
            if not m:
                continue
            lines = _cell_lines(cells[0])
            header = next((i for i, line in enumerate(lines) if DATE_RE.search(line)), -1)
            body = [line for line in lines[header + 1:] if line and not is_publication_line(line)]
            if body:
                texts.setdefault(m.group(1), []).extend(body)
    out = []
    for date_raw, lines in texts.items():
        text = "\n".join(lines)
        day = datetime.strptime(date_raw, "%d.%m.%Y").date()
        # Skrót treści bez różnic w wielkości liter, odstępach i podziale linii (jak SchoolNotices.comparable w aplikacji):
        # poprawka samego zapisu ("Uwaga:" w osobnej linii -> "UWAGA: ..." w jednej) nie jest nową informacją.
        comparable = re.sub(r"\s+", " ", text).strip().lower()
        digest = hashlib.sha256(comparable.encode("utf-8")).hexdigest()[:16]
        # Dawny skrót (z pełnego tekstu) - informacje wysłane przed tą zmianą nie wracają jako nowe.
        legacy = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
        out.append({"id": f"notice|{day.isoformat()}|{digest}", "legacy_id": f"notice|{day.isoformat()}|{legacy}",
                    "date": day.isoformat()})
    return out


def withdrawal_signals(soup, ids, previous, today):
    """Jeden sygnał sprawdzenia na dzień. O wycofaniu rozstrzyga aplikacja po pobraniu strony."""
    import hashlib
    published = set()
    if soup is not None:
        for row in soup.find_all("tr"):
            cells = row.find_all(["td", "th"], recursive=False)
            if len(cells) != 1:
                continue
            match = DATE_RE.search(cells[0].get_text(" ", strip=True))
            if match:
                try:
                    day = datetime.strptime(match.group(1), "%d.%m.%Y").date().isoformat()
                except ValueError:
                    continue
                if day >= today:
                    published.add(day)
    # Nieobecny nagłówek dnia oznacza inny eksport, a nie odwołanie wszystkich zajęć.
    snapshot = {day: slots for day, slots in previous.items() if day >= today}
    slots = {day: set() for day in published}
    for key in ids:
        parts = key.split("|")
        if len(parts) != 6:
            continue
        try:
            day = date.fromordinal(date(1970, 1, 1).toordinal() + int(parts[0])).isoformat()
        except (ValueError, OverflowError):
            continue
        if day in slots:
            # Pomijamy ostatnie pole ID (sala i zastępca). Korekta już ma własny push.
            slots[day].add(hashlib.sha256(key.rsplit("|", 1)[0].encode()).hexdigest()[:24])
    signals = []
    for day, fresh in sorted(slots.items()):
        if set(previous.get(day, [])) - fresh:
            signals.append({"id": "withdrawn-" + day, "date": day})
        snapshot[day] = sorted(fresh)
    return signals, snapshot


def fetch_notices() -> list[dict] | None:
    """Informacje szkoły z ostatnio pobranej strony zastępstw; None - strony nie pobrano."""
    return None if _last_subs_soup is None else parse_notices(_last_subs_soup)


def ensure_complete_page(soup) -> None:
    """
    Ta sama kontrola co w aplikacji (ZastepstwaParser.hasRecognizedLayout i hasFooter): ucięta strona bez
    stopki albo strona awarii z HTTP 200 to SourceUnavailable, stan zostaje bez zmian. Dawniej wpisy spoza
    uciętej części wypadały z seen_subs i następny przebieg wysyłał je ponownie jako push na wszystkie telefony.
    """
    text = soup.get_text(" ", strip=True)
    if DATE_RE.search(text):
        vulcan = any("vulcan" in (a.get("href") or "").lower() for a in soup.find_all("a"))
        if not vulcan and "przygotowano za pomoc" not in text.lower():
            raise SourceUnavailable("Strona zastępstw bez stopki (ucięta odpowiedź)")
        return
    # Pusty eksport w dni wolne jest poprawny; strona awarii z HTTP 200 nie jest.
    title = soup.title.get_text(strip=True) if soup.title else ""
    numbered = any(cells and cells[0].get_text(strip=True).isdigit()
                   for cells in (row.find_all(["td", "th"], recursive=False) for row in soup.find_all("tr")))
    if title.lower() != "inf. o zast." or numbered:
        raise SourceUnavailable("Nierozpoznana strona zastępstw")


def fetch_substitutions() -> list[dict]:
    global _last_subs_soup
    resp = http_get(SUBS_URL)
    archive_page(resp.content)
    html = resp.content.decode("iso-8859-2", errors="replace")
    soup = BeautifulSoup(html, "html.parser")
    ensure_complete_page(soup)
    _last_subs_soup = soup
    tables = soup.find_all("table")
    if not tables:
        print("Brak <table> w dokumencie zastępstw", file=sys.stderr)
        return []

    # WAŻNE: klasy CSS (st0, st7, st14...) Optivum numeruje od nowa przy każdym eksporcie -
    # zmieniają się z dnia na dzień. Dawniej wiersze rozpoznawane po "st7"/"st10" - 30.09.2026
    # z 32 zastępstw odczytane zostało 1. Teraz wyłącznie struktura tabeli (jak w aplikacji):
    #  - 1 komórka + "Zastępstwa w dniu dd.mm.rrrr" -> data,
    #  - 1 komórka tuż przed nagłówkami kolumn (albo tuż przed pierwszym wpisem) -> nauczyciel,
    #  - 4 komórki, pierwsza to numer lekcji -> wpis; puste wiersze pomijane.
    out = []
    current_date_raw = None
    current_teacher = None
    candidate_teacher = None

    for row in (tr for t in tables for tr in t.find_all("tr")):
        cells = row.find_all(["td", "th"], recursive=False)
        if not cells:
            continue
        texts = [c.get_text(strip=True) for c in cells]

        if len(cells) == 1:
            m = DATE_RE.search(texts[0])
            if m:
                current_date_raw = m.group(1)
                current_teacher = None
                candidate_teacher = None
            elif texts[0]:
                candidate_teacher = texts[0]
            continue

        if len(cells) != 4:
            continue
        if not any(texts):
            continue
        if {t.lower() for t in texts} == {"lekcja", "opis", "zastępca", "uwagi"}:
            current_teacher = candidate_teacher
            candidate_teacher = None
            continue

        try:
            lesson_no = int(texts[0])
        except ValueError:
            continue
        # Blok nauczyciela bez wiersza nagłówków kolumn - nazwisko tuż nad wpisem.
        if candidate_teacher is not None:
            current_teacher = candidate_teacher
            candidate_teacher = None
        if not (0 <= lesson_no <= 12):
            continue
        if current_date_raw is None or current_teacher is None:
            continue

        joint = JOINT_RE.match(texts[1])
        m = DESC_RE.match(texts[1]) if not joint else None
        joined = CLASSLESS_RE.match(texts[1]) if not m and not joint else None
        subject = None
        if joint:
            # Osobny wpis (i push) dla każdej klasy: "4I-j2" -> 4I, grupa 2; "2B-1/2" -> 2B, grupa 1.
            room_or_info = joint.group(2).strip()
            classes = []
            for c in JOINT_CLASS.finditer(joint.group(1)):
                label = c.group(3) or c.group(4).split("/")[0].lstrip("jJ")
                classes.append((f"{c.group(1)}{c.group(2)}", int(label)))
        elif joined:
            # Bez klasy: push z pustą klasą i ID jak w aplikacji dla wpisu bez przypisanej klasy.
            # Aplikacja (od 1.0.5) sprawdza wtedy zastępstwa i sama przypisuje klasę z planu albo
            # pokazuje wpis w części "Bez przypisanej klasy"; starsze wersje ignorują pustą klasę.
            classes = [("", None)]
            subject = joined.group(1).strip()
            room_or_info = joined.group(2).strip()
        elif not m:
            continue
        else:
            classes = [(f"{m.group(1)}{m.group(2)}", int(m.group(3)) if m.group(3) else None)]
            room_or_info = m.group(4).strip()
        substitute_teacher = texts[2] or None
        notes = texts[3] or None

        date_obj = datetime.strptime(current_date_raw, "%d.%m.%Y").date()
        for class_short, group in classes:
            args = (date_obj, current_teacher, lesson_no, class_short, group, room_or_info, substitute_teacher)
            out.append({
                "id": substitution_id(*args, subject),
                "date": date_obj.isoformat(),
                "lessonNumber": lesson_no,
                "classShortName": class_short,
                "groupNumber": group,
                "roomOrInfo": room_or_info,
                "substituteTeacher": substitute_teacher,
                "notes": notes,
                "originalTeacher": current_teacher,
                # Jawny znacznik wpisu bez klasy - pusta wartość w danych FCM nie musi dotrzeć. Dawne ID (bez przedmiotu)
                # zostaje w legacy_id, żeby zmiana sposobu liczenia nie wysłała ponownie wpisów ze strony.
                **({"unassigned": "1", "legacy_id": substitution_id(*args)} if not class_short else {}),
            })

    print(f"Sparsowano {len(out)} zastępstw")
    return out


def strip_html(s: str) -> str:
    return re.sub(r"<[^>]+>", "", s or "").strip()


def fetch_announcements() -> tuple[list[dict], bool]:
    """Zwraca (ogłoszenia, czy_wszystkie_kanały_pobrane). Niedostępny kanał jest pomijany."""
    out = []
    complete = True
    for source, url in RSS_URLS:
        try:
            resp = http_get(url)
        except SourceUnavailable as e:
            warn(f"Pominięto kanał RSS - {e}")
            complete = False
            continue
        except requests.HTTPError as e:
            permanent_error(f"kanał RSS {source}", e)
            complete = False
            continue
        soup = BeautifulSoup(resp.content, "xml")
        for item in soup.find_all("item"):
            guid_tag = item.find("guid")
            link_tag = item.find("link")
            guid = (guid_tag.get_text(strip=True) if guid_tag else None) or \
                   (link_tag.get_text(strip=True) if link_tag else None)
            if not guid:
                continue
            title = (item.find("title").get_text(strip=True) if item.find("title") else "")
            link = (link_tag.get_text(strip=True) if link_tag else "")
            desc_tag = item.find("description")
            description = desc_tag.get_text() if desc_tag else ""
            excerpt = strip_html(description)[:280] or None
            img_match = re.search(r'<img[^>]+src="([^"]+)"', description or "")
            cover = img_match.group(1) if img_match else None
            pub_tag = item.find("pubDate")
            pub_raw = pub_tag.get_text(strip=True) if pub_tag else ""
            published_at = parse_pubdate(pub_raw)
            out.append({
                "id": guid,
                "title": title,
                "url": link,
                "publishedAt": published_at,
                "excerpt": excerpt,
                "coverImageUrl": cover,
                "source": "RSS_NEWS" if source == "rss_news" else "RSS_LATEST",
            })
    print(f"Sparsowano {len(out)} ogłoszeń RSS")
    return out, complete


def parse_pubdate(raw: str) -> str:
    from email.utils import parsedate_to_datetime
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    except Exception:
        return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def load_state() -> dict:
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    return {"seen_subs": [], "seen_anns": []}


def save_state(state: dict) -> None:
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def send_fcm(topic: str, data: dict, project_id: str, access_token: str) -> bool:
    """Wysyła push na temat FCM. True - FCM przyjął wiadomość; False - nie udało się."""
    url = f"https://fcm.googleapis.com/v1/projects/{project_id}/messages:send"
    payload = {
        "message": {
            "topic": topic,
            "android": {"priority": "high"},
            "data": {k: str(v) for k, v in data.items() if v is not None},
        }
    }
    try:
        resp = requests.post(
            url,
            headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
            json=payload, timeout=20,
        )
    except (requests.ConnectionError, requests.Timeout) as e:
        warn(f"FCM: nie wysłano powiadomienia ({type(e).__name__})")
        return False
    if not resp.ok:
        print(f"FCM send błąd ({resp.status_code}): {resp.text}", file=sys.stderr)
        return False
    return True


# Ile przebiegów z rzędu ponawiamy wysłanie tego samego wpisu, zanim go pominiemy
# (jeden uszkodzony wpis, np. odrzucany przez FCM, nie może blokować kolejki na zawsze).
MAX_SEND_ATTEMPTS = 3


def send_fresh(items: list[dict], kind: str, topic: str, failures: dict,
               project_id: str, token: str) -> set[str]:
    """
    Wysyła nowe wpisy. Zwraca ID, które NIE trafiają jeszcze do "widzianych" (nieudane,
    do ponowienia w następnym przebiegu). [failures] (id -> liczba nieudanych prób)
    jest aktualizowane w miejscu; po MAX_SEND_ATTEMPTS wpis jest pomijany na stałe.
    """
    retry = set()
    for item in items:
        payload = {k: v for k, v in item.items() if k != "legacy_id"}
        payload["type"] = kind
        if send_fcm(topic, payload, project_id, token):
            failures.pop(item["id"], None)
            continue
        attempts = failures.get(item["id"], 0) + 1
        if attempts >= MAX_SEND_ATTEMPTS:
            warn(f"FCM: pomijam {kind} {item['id']} po {attempts} nieudanych próbach")
            failures.pop(item["id"], None)
        else:
            failures[item["id"]] = attempts
            retry.add(item["id"])
    return retry


def get_access_token(service_account_json: str) -> tuple[str, str]:
    from google.auth.transport.requests import Request
    from google.oauth2 import service_account

    info = json.loads(service_account_json)
    creds = service_account.Credentials.from_service_account_info(
        info, scopes=["https://www.googleapis.com/auth/firebase.messaging"]
    )
    creds.refresh(Request())
    return creds.token, info["project_id"]


def main() -> None:
    sa_json = os.environ.get("FCM_SERVICE_ACCOUNT_JSON")
    if not sa_json:
        print("Brak sekretu FCM_SERVICE_ACCOUNT_JSON - patrz README (Konfiguracja)", file=sys.stderr)
        sys.exit(1)

    _permanent_errors.clear()
    state = load_state()
    before = json.dumps(state, sort_keys=True)
    seen_subs = set(state.get("seen_subs", []))
    seen_anns = set(state.get("seen_anns", []))
    # ID -> liczba nieudanych prób wysłania (patrz send_fresh).
    failed_subs = dict(state.get("failed_subs", {}))
    failed_anns = dict(state.get("failed_anns", {}))
    # Informacje szkoły: brak klucza w stanie = pierwszy przebieg z tą funkcją (tylko zapis).
    notices_known = "seen_notices" in state
    seen_notices = set(state.get("seen_notices", []))
    failed_notices = dict(state.get("failed_notices", {}))

    # Każde źródło osobno: awaria jednego nie blokuje drugiego. Jeśli źródło nie odpowiedziało,
    # jego część stanu zostaje bez zmian - inaczej następny udany przebieg uznałby wszystkie
    # zastępstwa/ogłoszenia za nowe i rozesłał je ponownie.
    try:
        subs = fetch_substitutions()
    except SourceUnavailable as e:
        warn(f"Zastępstwa niedostępne - {e}")
        subs = None
    except requests.HTTPError as e:
        permanent_error("strona zastępstw", e)
        subs = None
    anns, anns_complete = fetch_announcements()

    if subs is None and not anns and not anns_complete:
        warn("Strony szkoły nie odpowiadają - spróbuję w następnym przebiegu.")
        if _permanent_errors:
            sys.exit(1)
        return

    notices = fetch_notices() if subs is not None else None
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo("Europe/Warsaw")).date().isoformat()
    fresh_notices = [n for n in (notices or []) if notices_known and n["id"] not in seen_notices
                     and n.get("legacy_id") not in seen_notices and n["date"] >= today]
    # ID pozostaje zgodne z aplikacją. Pierwszy odczyt starych wpisów tylko ustala punkt odniesienia.
    import hashlib
    previous = dict(state.get("sub_note_hashes", {}))
    # Wpis bez klasy znany pod dawnym ID (bez przedmiotu) jest znany także pod nowym.
    for s in (subs or []):
        legacy = s.get("legacy_id")
        if legacy in seen_subs:
            seen_subs.add(s["id"])
        if legacy in previous:
            previous.setdefault(s["id"], previous[legacy])
    hashes = {s["id"]: hashlib.sha256((s.get("notes") or "").strip().encode()).hexdigest()
              for s in (subs or [])}
    old_slots = state.get("sub_slots", {})
    signals, slots = withdrawal_signals(_last_subs_soup if subs is not None else None, hashes, old_slots, today)
    fresh_notices.extend(signals)
    fresh_subs = []
    for item in (subs or []):
        key = item["id"]
        if key in previous and previous[key] != hashes[key]:
            fresh_subs.append(dict(item, notesChanged="1"))
        elif key not in seen_subs:
            fresh_subs.append(item)
    # To samo ogłoszenie bywa w obu kanałach RSS - jedno powiadomienie na wpis.
    fresh_anns = list({a["id"]: a for a in anns if a["id"] not in seen_anns}.values())

    print(f"Nowych zastępstw: {len(fresh_subs)}, nowych ogłoszeń: {len(fresh_anns)}, nowych informacji szkoły: {len(fresh_notices)}")

    # Pierwsze uruchomienie (pusty state.json) — nie zalewamy pushami całej historii,
    # tylko zapisujemy snapshot. Dokładnie ta sama zasada co initial_sync_done w appce.
    # Liczniki nieudanych prób też się liczą: gdy WSZYSTKIE nowości się nie wysłały, listy
    # "widzianych" mogą być puste - to nie jest pierwsze uruchomienie.
    # Informacje szkoły też: strona bez zastępstw (np. w ferie) z samą informacją to nie pierwszy przebieg.
    is_first_run = (not old_slots and not state.get("seen_subs") and not state.get("seen_anns") and not state.get("seen_notices")
                    and not failed_subs and not failed_anns and not failed_notices)

    if (fresh_subs or fresh_anns or fresh_notices) and not is_first_run:
        try:
            token, project_id = get_access_token(sa_json)
        except (requests.ConnectionError, requests.Timeout, OSError) as e:
            # Stan nie jest zapisywany - te same nowości zostaną wysłane w następnym przebiegu.
            warn(f"Brak połączenia z Google (token FCM): {type(e).__name__} - ponowię za chwilę.")
            return
        # Do "widzianych" trafia wpis dopiero po udanym wysłaniu. Dawniej stan zapisywał się
        # zawsze, więc push, którego FCM nie przyjął, przepadał na zawsze.
        retry_subs = send_fresh(fresh_subs, "substitution", f"elektron-subs-{SCHOOL_ID}",
                                failed_subs, project_id, token)
        retry_anns = send_fresh(fresh_anns, "announcement", f"elektron-anns-{SCHOOL_ID}",
                                failed_anns, project_id, token)
        # Informacja szkoły: sygnał do pobrania strony zastępstw (aplikacja 1.0.2+ sama powiadamia;
        # starsze wersje ignorują nieznany typ).
        retry_notices = send_fresh(fresh_notices, "notice", f"elektron-subs-{SCHOOL_ID}",
                                   failed_notices, project_id, token)
    else:
        retry_subs, retry_anns, retry_notices = set(), set(), set()

    if subs is not None:
        for signal in signals:
            if signal["id"] in retry_notices:
                day = signal["date"]
                slots[day] = old_slots[day]
        state["sub_slots"] = slots
        current_subs = {s["id"] for s in subs}
        # Po błędzie zachowujemy poprzedni skrót, aby ponowienie też miało znacznik zmiany.
        state["sub_note_hashes"] = {
            k: previous[k] if k in retry_subs else v for k, v in hashes.items()
            if k not in retry_subs or k in previous
        }
        state["seen_subs"] = sorted(current_subs - retry_subs)
        # Liczniki prób tylko dla wpisów wciąż obecnych na stronie.
        failed_subs = {k: v for k, v in failed_subs.items() if k in current_subs}
    # Pełny odczyt RSS = lista jest aktualna (stare wpisy wypadają). Częściowy = tylko dopisujemy.
    anns_ids = {a["id"] for a in anns}
    state["seen_anns"] = sorted((anns_ids if anns_complete else seen_anns | anns_ids) - retry_anns)
    if anns_complete:
        failed_anns = {k: v for k, v in failed_anns.items() if k in anns_ids}
    if notices is not None:
        current_notices = {n["id"] for n in notices}
        state["seen_notices"] = sorted(current_notices - retry_notices)
        pending = {item["id"] for item in signals}
        failed_notices = {k: v for k, v in failed_notices.items() if k in current_notices or k in pending}
    state["failed_notices"] = failed_notices
    state["failed_subs"] = failed_subs
    state["failed_anns"] = failed_anns
    save_state(state)
    # Błąd dopiero przy przebiegu bez zmian: workflow zapisuje stan tylko po udanym przebiegu, więc kończenie błędem
    # po wysłaniu pushy wysłałoby je za 5 minut jeszcze raz.
    if _permanent_errors and json.dumps(state, sort_keys=True) == before:
        sys.exit(1)

if __name__ == "__main__":
    main()
