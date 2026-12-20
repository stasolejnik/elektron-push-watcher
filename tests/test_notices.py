"""Informacje szkoły: te same reguły co ZastepstwaParser.notices w aplikacji i push typu "notice"."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bs4 import BeautifulSoup  # noqa: E402

import watch  # noqa: E402

PAGE = """<html><body><table>
<tr><td>Zastępstwa w dniu 26.10.2099<br>Lekcje skrócone do 30 minut.<br>Publikacja: niedziela, godz. 13:17</td></tr>
<tr><td>Zastępstwa w dniu 27.10.2099<br>Publikacja godz. 16:10</td></tr>
</table></body></html>"""


class NoticesTest(unittest.TestCase):

    def test_staff_signature_after_time_is_not_a_notice(self):
        post = "Publikacja: niedziela, 13:40 (Bm)"
        update = "Aktualizacja: niedziela, 20:43 (Bm)"
        page = PAGE.replace("Publikacja godz. 16:10", post + "<br>" + update)
        self.assertEqual(["2099-10-26"], [n["date"] for n in watch.parse_notices(BeautifulSoup(page, "html.parser"))])
        self.assertFalse(watch.is_publication_line("Aktualizacja planu o 13:40 (Bm)"))
        self.assertFalse(watch.is_publication_line("Publikacja: niedziela, 13:40 (apel)"))

    def test_short_publication_line_is_not_a_notice(self):
        # Prawdziwa linia z 3.11.2026 - dawniej push "notice" i powiadomienie "Informacja szkoły · jutro".
        self.assertTrue(watch.is_publication_line("Publikacja dn. 03.11.26 godz. 17:22"))
        page = PAGE.replace("Publikacja godz. 16:10", "Publikacja dn. 03.11.26 godz. 17:22")
        self.assertEqual(["2099-10-26"], [n["date"] for n in watch.parse_notices(BeautifulSoup(page, "html.parser"))])

    def test_publication_line_with_a_typo_is_not_a_notice(self):
        # Prawdziwa linia z 10.11.2026: szkoła przestawiła litery w "Aktualizacja".
        self.assertTrue(watch.is_publication_line("Atkualizacja godz. 8:00"))
        self.assertTrue(watch.is_publication_line("Publikacja, pon. godz. 16:35"))
        self.assertTrue(watch.is_publication_line("Publikacja; środa 21.41"))
        self.assertTrue(watch.is_publication_line("Publikacja poniedziałek godz. 17:15"))
        self.assertFalse(watch.is_publication_line("Lekcje skrócone do godz. 12:00"))
        self.assertFalse(watch.is_publication_line("O godz. 10:50 zapraszamy na apel"))
        page = PAGE.replace("Publikacja godz. 16:10", "Publikacja godz. 16:10<br>Atkualizacja godz. 8:00")
        self.assertEqual(["2099-10-26"], [n["date"] for n in watch.parse_notices(BeautifulSoup(page, "html.parser"))])

    def test_parse_skips_publication_lines_and_days_without_text(self):
        notices = watch.parse_notices(BeautifulSoup(PAGE, "html.parser"))
        self.assertEqual(["2099-10-26"], [n["date"] for n in notices])
        changed = watch.parse_notices(BeautifulSoup(PAGE.replace("30 minut", "25 minut"), "html.parser"))
        self.assertNotEqual(notices[0]["id"], changed[0]["id"])

    def test_new_notice_is_pushed_once_but_not_on_the_first_run_with_notices(self):
        saved = {k: getattr(watch, k) for k in
                 ("STATE_PATH", "fetch_substitutions", "fetch_announcements", "fetch_notices", "get_access_token", "send_fcm")}
        env = os.environ.get("FCM_SERVICE_ACCOUNT_JSON")
        os.environ["FCM_SERVICE_ACCOUNT_JSON"] = "{}"
        tmp = tempfile.TemporaryDirectory()
        sent = []
        try:
            watch.STATE_PATH = Path(tmp.name) / "state.json"
            watch.STATE_PATH.write_text(json.dumps({"seen_subs": ["s1"], "seen_anns": ["a1"]}))
            notices = watch.parse_notices(BeautifulSoup(PAGE, "html.parser"))
            watch.fetch_substitutions = lambda: []
            watch.fetch_announcements = lambda: ([], True)
            watch.fetch_notices = lambda: list(notices)
            watch.get_access_token = lambda sa: ("token", "projekt")
            watch.send_fcm = lambda topic, data, project_id, token: sent.append((topic, data["type"], data["id"])) or True

            watch.main()   # stan bez "seen_notices" (watcher sprzed tej funkcji) - tylko zapis
            self.assertEqual([], sent)
            watch.main()
            self.assertEqual([], sent)
            changed = watch.parse_notices(BeautifulSoup(PAGE.replace("30 minut", "25 minut"), "html.parser"))
            watch.fetch_notices = lambda: list(changed)
            watch.main()
            self.assertEqual([("elektron-subs-zse-bydgoszcz", "notice", changed[0]["id"])], sent)
            watch.main()
            self.assertEqual(1, len(sent))
        finally:
            for k, v in saved.items():
                setattr(watch, k, v)
            if env is None:
                os.environ.pop("FCM_SERVICE_ACCOUNT_JSON", None)
            else:
                os.environ["FCM_SERVICE_ACCOUNT_JSON"] = env
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()


class PublicationArchiveTest(unittest.TestCase):
    """Wszystkie znaczniki publikacji z archiwum stron zastępstw (X-XII 2026) i treści, które znacznikami nie są."""

    ARCHIVE = [
        "Aktualizacja 18:53",
        "Aktualizacja 19:11",
        "Aktualizacja 24.11 godz. 19:06",
        "Aktualizacja 24.11 godz. 19:15",
        "Aktualizacja 25.11 godz. 8:33",
        "Aktualizacja czwartek, godz. 21:52",
        "Aktualizacja pon. godz. 18:05",
        "Aktualizacja wt. 7:45",
        "Aktualizacja wt. 8:48",
        "Aktualizacja wt. godz. 12:05",
        "Aktualizacja wt. godz. 8:03",
        "Aktualizacja wt. godz. 8:54",
        "Aktualizacja wt. godz. 9:30",
        "Aktualizacja wt. godz. 9:43",
        "Aktualizacja wtorek 18:53",
        "Aktualizacja wtorek, 17:54",
        "Aktualizacja środa 11:11",
        "Aktualizacja środa 14:42",
        "Aktualizacja, czwartek 7:09",
        "Aktualizacja, czwartek 7:42",
        "Aktualizacja, czwartek 9:01",
        "Aktualizacja, piątek, 8.55",
        "Aktualizacja, pon. godz. 17:37",
        "Aktualizacja, pon. godz. 19:03",
        "Aktualizacja, pon. godz. 22:00",
        "Aktualizacja, wto. godz. 10:15",
        "Aktualizacja: Czwartek, godz. 7:48",
        "Aktualizacja: Czwartek, godz. 8:03",
        "Aktualizacja: Wtorek, godz. 06:25",
        "Aktualizacja: czwartek 7:48",
        "Aktualizacja: poniedziałek, g.10:05",
        "Aktualizacja: poniedziałek, godz. 07:30",
        "Aktualizacja: poniedziałek, godz. 08.53",
        "Aktualizacja: poniedziałek, godz. 09.41",
        "Aktualizacja: poniedziałek, godz. 10:14",
        "Aktualizacja: poniedziałek, godz. 11.23",
        "Aktualizacja: poniedziałek, godz. 12:39",
        "Aktualizacja: poniedziałek, godz. 7:30",
        "Aktualizacja: poniedziałek, godz. 8:26",
        "Aktualizacja: poniedziałek, godz. 8:42",
        "Aktualizacja: poniedziałek, godz. 8:44",
        "Aktualizacja: poniedziałek, godz. 8:45",
        "Aktualizacja: poniedziałek, godz. 9:56",
        "Aktualizacja: wtorek, godz. 21:54",
        "Aktualizacja: Środa, godz. 18:44",
        "Aktualizacja: Środa, godz. 20:49",
        "Aktualizacja: środa, 09.36",
        "Atkualizacja godz. 8:00",
        "Opublikowano: niedziela, godz. 12:50",
        "Opublikowano: Środa, godz. 15:30",
        "Opublikowano: Środa, godz. 16:45",
        "Opublikowano: środa 17:05",
        "Opublikowano: środa, godz. 17:05",
        "Publikacja 16:44",
        "Publikacja 16:51",
        "Publikacja 17:10",
        "Publikacja 17:35",
        "Publikacja 18:06",
        "Publikacja 18:14",
        "Publikacja dn. 03.11.26 godz. 17:22",
        "Publikacja godz. 16:10",
        "Publikacja pon. 17:41",
        "Publikacja pon. godz. 17:18",
        "Publikacja poniedziałek godz. 17:15",
        "Publikacja środa. godz. 18:29",
        "Publikacja, Czwartek",
        "Publikacja, pon. godz. 16:35",
        "Publikacja, pon. godz. 17:09",
        "Publikacja, środa 21:41",
        "Publikacja, środa, godz. 18:20",
        "Publikacja:  środa, 18.28",
        "Publikacja: niedziela, g.15:50",
        "Publikacja: niedziela, godz. 10:30",
        "Publikacja: niedziela, godz. 11:00",
        "Publikacja: niedziela, godz. 11:50",
        "Publikacja: niedziela, godz. 12:40",
        "Publikacja: niedziela, godz. 13:17",
        "Publikacja: niedziela, godz. 17:06",
        "Publikacja: niedziela, godz. 20:55",
        "Publikacja: niedziela, godz. 9:17",
        "Publikacja: wtorek, 19.48",
        "Publikacja: Środa, godz. 17:30",
        "Publikacja: Środa, godz. 18:49",
        "Publikacja: środa, 20.35",
        "Publikacja; środa 21.41"
    ]
    CONTENT = ["Aktualizacja planu: od 14:00 lekcje skrócone", "Publikacja wyników konkursu w s. 104", "Aktualizacja: zmiana sali na 218", "Aktualizacja godzin lekcji: 3. lekcja 9:50", "Lekcje skrócone do godz. 12:00", "Opublikowano nowe zasady", "Publikacja: uczniowie klas 4 przychodzą na 9:00"]

    def test_archive_markers_are_not_content(self):
        for line in self.ARCHIVE:
            self.assertTrue(watch.is_publication_line(line), line)

    def test_content_with_keyword_stays(self):
        for line in self.CONTENT:
            self.assertFalse(watch.is_publication_line(line), line)


class NoticeIdentityTest(unittest.TestCase):
    """Ta sama informacja w innym zapisie (wielkość liter, podział linii) - ten sam identyfikator, bez ponownego pusha."""

    @staticmethod
    def page(body: str) -> str:
        return f"<html><body><table><tr><td>Zastępstwa w dniu 08.12.2099<br>{body}<br>Publikacja, pon. godz. 17:09</td></tr></table></body></html>"

    def test_same_text_in_another_format_has_the_same_id(self):
        a = watch.parse_notices(BeautifulSoup(self.page("Uwaga:<br>Klasa 5H+5J wg planu 5H1."), "html.parser"))
        b = watch.parse_notices(BeautifulSoup(self.page("UWAGA:  Klasa 5H+5J wg planu 5H1."), "html.parser"))
        c = watch.parse_notices(BeautifulSoup(self.page("UWAGA: Klasa 5H+5J wg planu 5H."), "html.parser"))
        self.assertEqual(a[0]["id"], b[0]["id"])
        self.assertNotEqual(a[0]["id"], c[0]["id"])
        # Dawny identyfikator (skrót pełnego tekstu) zostaje obok - wysłane przed zmianą nie wracają jako nowe.
        self.assertNotEqual(a[0]["id"], a[0]["legacy_id"])

