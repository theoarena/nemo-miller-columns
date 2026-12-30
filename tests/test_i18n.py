"""gettext catalog for Miller Columns copy."""

import os
import sys
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from miller.i18n import _, install, ngettext, reset


class I18nTests(unittest.TestCase):
    def tearDown(self):
        reset()

    def test_english_msgid_without_catalog(self):
        self.assertEqual(_("Empty folder"), "Empty folder")
        self.assertEqual(ngettext("%d item", "%d items", 1) % 1, "1 item")
        self.assertEqual(ngettext("%d item", "%d items", 2) % 2, "2 items")

    def test_pt_catalog_empty_folder_and_plurals(self):
        install(languages=["pt"])
        self.assertEqual(_("Empty folder"), "Pasta vazia")
        self.assertEqual(_("Loading…"), "Carregando…")
        self.assertEqual(_("Open in Terminal"), "Abrir no Terminal")
        self.assertEqual(_("New Document"), "Novo Documento")
        self.assertEqual(_("Empty Document"), "Documento Vazio")
        self.assertEqual(ngettext("%d item", "%d items", 1) % 1, "1 item")
        self.assertEqual(ngettext("%d item", "%d items", 2) % 2, "2 itens")

    def test_pt_BR_uses_pt_catalog(self):
        install(languages=["pt_BR"])
        self.assertEqual(_("Empty folder"), "Pasta vazia")
        self.assertEqual(_("Loading…"), "Carregando…")

    def test_it_catalog_loading_and_plurals(self):
        install(languages=["it"])
        self.assertEqual(_("Empty folder"), "Cartella vuota")
        self.assertEqual(_("Open in Terminal"), "Apri nel Terminale")
        self.assertEqual(ngettext("%d item", "%d items", 1) % 1, "1 oggetto")
        self.assertEqual(ngettext("%d item", "%d items", 2) % 2, "2 oggetti")

    def test_it_IT_uses_it_catalog(self):
        install(languages=["it_IT"])
        self.assertEqual(_("Empty folder"), "Cartella vuota")
        self.assertEqual(_("Open in Terminal"), "Apri nel Terminale")

    def test_missing_language_returns_english_msgid(self):
        install(languages=["ru"])
        self.assertEqual(_("Empty folder"), "Empty folder")
        self.assertEqual(ngettext("%d item", "%d items", 2) % 2, "2 items")

    def test_english_header_action_msgids(self):
        expected = [
            "Sort",
            "Sort by",
            "Direction",
            "Name",
            "Ascending",
            "Descending",
            "Sort: %s, %s",
            "Folder is read-only",
            "New Folder",
            "Type",
            "Size",
            "Modified",
        ]
        for msgid in expected:
            self.assertEqual(_(msgid), msgid)
        self.assertEqual(
            _("Sort: %s, %s") % (_("Name"), _("Ascending").lower()),
            "Sort: Name, ascending",
        )

    def test_pt_header_action_msgids(self):
        expected = {
            "Sort": "Ordenar",
            "Sort by": "Ordenar por",
            "Direction": "Direção",
            "Name": "Nome",
            "Ascending": "Crescente",
            "Descending": "Decrescente",
            "Sort: %s, %s": "Ordenar: %s, %s",
            "Folder is read-only": "A pasta é somente leitura",
            "New Folder": "Nova Pasta",
            "Type": "Tipo",
            "Size": "Tamanho",
            "Modified": "Modificado",
        }
        for lang in ("pt", "pt_BR"):
            install(languages=[lang])
            for msgid, translation in expected.items():
                self.assertEqual(_(msgid), translation)
            self.assertEqual(
                _("Sort: %s, %s") % (_("Name"), _("Ascending").lower()),
                "Ordenar: Nome, crescente",
            )

    def test_it_catalog_baseline_plurals_and_header_actions(self):
        expected = {
            "Empty folder": "Cartella vuota",
            "New Folder": "Nuova Cartella",
            "Type": "Tipo",
            "Size": "Dimensione",
            "Modified": "Modificato",
            "Sort": "Ordina",
            "Sort by": "Ordina per",
            "Direction": "Direzione",
            "Name": "Nome",
            "Ascending": "Crescente",
            "Descending": "Decrescente",
            "Sort: %s, %s": "Ordina: %s, %s",
            "Folder is read-only": "La cartella è di sola lettura",
        }
        for lang in ("it", "it_IT"):
            install(languages=[lang])
            for msgid, translation in expected.items():
                self.assertEqual(_(msgid), translation)
            self.assertEqual(ngettext("%d item", "%d items", 1) % 1, "1 oggetto")
            self.assertEqual(ngettext("%d item", "%d items", 2) % 2, "2 oggetti")
            self.assertEqual(
                _("Sort: %s, %s") % (_("Name"), _("Ascending").lower()),
                "Ordina: Nome, crescente",
            )
