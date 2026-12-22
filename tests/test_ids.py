"""
Zgodność ID zastępstw z aplikacją eLektron.

watch.py i aplikacja (SubstitutionMapper.kt) liczą ID niezależnie - jeśli się rozjadą,
to samo zastępstwo przyjdzie dwa razy (z pusha i z synchronizacji w aplikacji).
fixtures/zastepstwa-2026-10-01.ids to ID z aplikacji dla tej samej zapisanej strony
(w aplikacji pilnuje tego WatcherIdCompatibilityTest, który porównuje z tym samym plikiem).

Uruchomienie:  python -m unittest discover -s tests
"""
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import watch  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"
CLASSLESS_HASHES = ("89a808e1", "7dca0cd8", "e44c45f7")


class SubstitutionIdTest(unittest.TestCase):

    def setUp(self):
        self._http_get, self._archive = watch.http_get, watch.archive_page
        # Strona szkoły przychodzi w ISO-8859-2 (zapisana kopia jest w UTF-8).
        html = (FIXTURES / "zastepstwa-2026-10-01.html").read_text(encoding="utf-8")
        watch.http_get = lambda url: types.SimpleNamespace(content=html.encode("iso-8859-2"))
        watch.archive_page = lambda raw: None   # bez zapisu do archiwum/

    def tearDown(self):
        watch.http_get, watch.archive_page = self._http_get, self._archive

    def test_ids_match_app(self):
        expected = [l for l in (FIXTURES / "zastepstwa-2026-10-01.ids").read_text(encoding="utf-8").splitlines() if l.strip()]
        # Wpisy z klasą - te same, co aplikacja zapisuje bezpośrednio (wpisy bez klasy osobno niżej).
        ids = [s["id"] for s in watch.fetch_substitutions() if s["classShortName"]]
        self.assertEqual(32, len(expected))
        self.assertEqual(expected, ids)

    def test_empty_description_is_still_a_substitution(self):
        # Prawdziwy wiersz z archiwum: "4 B(1) -" z zastępcą i uwagą "złączenie grup".
        html = ("<html><body><table><tr><td colspan=4>Zastępstwa w dniu 05.11.2099 czwartek</td></tr>"
                "<tr><td colspan=4>Jan Kowalski</td></tr>"
                "<tr><td>lekcja</td><td>opis</td><td>zastępca</td><td>uwagi</td></tr>"
                "<tr><td>2</td><td>4 B(1) -</td><td>Anna Nowak</td><td>złączenie grup</td></tr>"
                "</table><a href='http://www.vulcan.pl'>VULCAN</a></body></html>")
        watch.http_get = lambda url: types.SimpleNamespace(content=html.encode("iso-8859-2"))
        subs = watch.fetch_substitutions()
        self.assertEqual([("4B", 1, "")], [(s["classShortName"], s["groupNumber"], s["roomOrInfo"]) for s in subs])

    def test_java_hashcode(self):
        # Wartości z Kotlina/Javy: "".hashCode() == 0, "abc".hashCode() == 96354.
        self.assertEqual(0, watch.java_string_hashcode(""))
        self.assertEqual(96354, watch.java_string_hashcode("abc"))


class ClasslessTest(unittest.TestCase):

    def test_classless_entry_matches_app_unassigned_id(self):
        m = watch.CLASSLESS_RE.match("Wychowanie fizyczne - Zajęcia Świetlicowe")
        self.assertEqual(("Wychowanie fizyczne", "Zajęcia Świetlicowe"), m.groups())
        self.assertIsNone(watch.CLASSLESS_RE.match("4 H - Zajęcia Świetlicowe"))
        # Aplikacja (SubstitutionMapper): klasa "", grupa 0, skrót sali/informacji i zastępcy.
        from datetime import date
        sid = watch.substitution_id(date(2026, 11, 25), "Sławomira Nowak", 4, "", None, "Zajęcia Świetlicowe", None)
        self.assertTrue(sid.startswith(f"{watch.epoch_day(date(2026, 11, 25))}|Sławomira Nowak|4||0|"))

    def test_classless_id_includes_the_subject_like_the_app(self):
        # Wartości policzone przez SubstitutionMapper (WatcherIdCompatibilityTest.classlessIdsMatchPushWatcher).
        from datetime import date
        day = date(2027, 1, 12)
        ids = [watch.substitution_id(day, "Anna Wzorowa", 4, "", None, "Zajęcia Świetlicowe", None, subject)
               for subject in ("Wychowanie fizyczne", "Religia", "")]
        self.assertEqual(3, len(set(ids)))
        self.assertEqual(["20830|Anna Wzorowa|4||0|%s" % h for h in CLASSLESS_HASHES], ids)
        # Przedmiot liczy się tylko bez klasy.
        self.assertEqual(watch.substitution_id(day, "Anna Wzorowa", 4, "2A", 1, "105", "B. Lis"),
                         watch.substitution_id(day, "Anna Wzorowa", 4, "2A", 1, "105", "B. Lis", "Religia"))


def fetch(*rows, day="12.01.2099"):
    html = ("<html><body><table><tr><td colspan=4>Zastępstwa w dniu " + day + " poniedziałek</td></tr>"
            "<tr><td colspan=4>Anna Wzorowa</td></tr>"
            + "".join(f"<tr><td>{n}</td><td>{text}</td><td>&nbsp;</td><td>{notes}</td></tr>" for n, text, notes in rows)
            + "</table><a href='http://www.vulcan.pl'>VULCAN</a></body></html>")
    with mock.patch.object(watch, "http_get", return_value=mock.Mock(content=html.encode("iso-8859-2"))), \
            mock.patch.object(watch, "archive_page"):
        return watch.fetch_substitutions()


class JointEntryTest(unittest.TestCase):

    def read(self, text):
        return [(s["classShortName"], s["groupNumber"], s["roomOrInfo"]) for s in fetch((2, text, "&nbsp;"))]

    def test_each_class_gets_its_own_entry(self):
        # Prawdziwy wiersz z 18.10.2026: dawniej push tylko dla całej 4I z dopiskiem "j2,4D-j2 - ...".
        info = "Uczniowie przychodzą później"
        self.assertEqual([("4I", 2, info), ("4D", 2, info)], self.read("4I-j2,4D-j2 - " + info))
        self.assertEqual([("1A", 1, "216"), ("1F", 2, "216")], self.read("1 A(1), 1 F(2) - 216"))
        self.assertEqual([("2B", 1, "Zajęcia Świetlicowe")], self.read("2B-1/2 - Zajęcia Świetlicowe"))

    def test_ordinary_entries_are_unchanged(self):
        for text, expected in (("4I - 105", ("4I", None, "105")), ("4I-105", ("4I", None, "105")),
                               ("4 I(2) - pc4", ("4I", 2, "pc4")), ("4I - j2", ("4I", None, "j2")),
                               ("4I - aula, 4D - razem", ("4I", None, "aula, 4D - razem"))):
            self.assertEqual([expected], self.read(text))
        self.assertEqual([], self.read("1 A,1 B - 104"))      # nieznany opis, jak w aplikacji


if __name__ == "__main__":
    unittest.main()
