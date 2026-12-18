import io
import json
import zipfile

import frappe
from frappe.tests import IntegrationTestCase, UnitTestCase

from openaec_storage import api, wijzigingen
from openaec_storage.tests.hulp import NagebootsteS3, gebruiker, ruim_op, ruimte, upload


def ifcx(*objecten) -> bytes:
	return json.dumps({"header": {"version": "ifcx_alpha"}, "data": list(objecten)}).encode()


def docx(*alineas) -> bytes:
	lichaam = "".join(f"<w:p><w:r><w:t>{a}</w:t></w:r></w:p>" for a in alineas)
	xml = (
		'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
		f"<w:body>{lichaam}</w:body></w:document>"
	)
	buf = io.BytesIO()
	with zipfile.ZipFile(buf, "w") as z:
		z.writestr("word/document.xml", xml)
	return buf.getvalue()


def xlsx(cellen: dict) -> bytes:
	from openpyxl import Workbook

	boek = Workbook()
	blad = boek.active
	blad.title = "Blad1"
	for cel, waarde in cellen.items():
		blad[cel] = waarde
	buf = io.BytesIO()
	boek.save(buf)
	return buf.getvalue()


STEP = """ISO-10303-21;
DATA;
#1=IFCWALL('2O2Fr$t4X7Zf8NOew3FLOH',#5,'Wand A',$,$,#7,#8,$,$);
#2=IFCDOOR('1hOSvn6df7F8_7GcBWlRGQ',#5,'Deur 1',$,$,#7,#8,$,2.1,0.9);
#3=IFCCARTESIANPOINT((0.,0.,0.));
ENDSEC;
"""


class TestVergelijken(UnitTestCase):
	def test_tekst_per_regel_met_context(self):
		oud = "\n".join(f"regel {i}" for i in range(1, 11)).encode()
		nieuw = oud.replace(b"regel 5", b"regel vijf") + b"\nregel 11"
		uit = wijzigingen.vergelijk("notitie.md", oud, nieuw)
		self.assertEqual(uit["soort"], "tekst")
		self.assertEqual(uit["telling"], {"toegevoegd": 2, "verwijderd": 1, "gewijzigd": 0})
		self.assertIn({"soort": "-", "tekst": "regel 5", "oud": 5}, uit["regels"])
		self.assertIn({"soort": "+", "tekst": "regel vijf", "nieuw": 5}, uit["regels"])
		self.assertIn({"soort": "..."}, uit["regels"])
		self.assertNotIn("regel 1", [r.get("tekst") for r in uit["regels"]])

	def test_eerste_versie_is_alles_toegevoegd(self):
		uit = wijzigingen.vergelijk("a.txt", None, b"een\ntwee")
		self.assertEqual(uit["telling"]["toegevoegd"], 2)

	def test_ifcx_per_object(self):
		oud = ifcx(
			{"path": "wand", "attributes": {"bsi::ifc::class": {"code": "IfcWall"}, "bsi::ifc::prop::Name": "Wand A", "dikte": 0.2}},
			{"path": "deur", "attributes": {"bsi::ifc::prop::Name": "Deur 1"}},
		)
		nieuw = ifcx(
			{"path": "wand", "attributes": {"bsi::ifc::class": {"code": "IfcWall"}, "bsi::ifc::prop::Name": "Wand A"}},
			{"path": "wand", "attributes": {"dikte": 0.3}},
			{"path": "raam", "attributes": {"bsi::ifc::prop::Name": "Raam 1"}},
		)
		uit = wijzigingen.vergelijk("model.ifcx", oud, nieuw)
		self.assertEqual(uit["soort"], "ifcx")
		self.assertEqual(uit["telling"], {"toegevoegd": 1, "verwijderd": 1, "gewijzigd": 1})
		wand = next(i for i in uit["items"] if i["sleutel"] == "wand")
		self.assertEqual(wand["klasse"], "IfcWall")
		self.assertEqual(wand["velden"], [{"veld": "dikte", "oud": 0.2, "nieuw": 0.3}])
		self.assertEqual(next(i for i in uit["items"] if i["sleutel"] == "raam")["label"], "Raam 1")

	def test_ifc_per_globalid_en_niet_op_hernummering(self):
		nieuw = STEP.replace("#1=", "#11=").replace("#5,'Deur 1'", "#6,'Deur 1'").replace("2.1,0.9", "2.3,0.9")
		nieuw = nieuw.replace("ENDSEC;", "#4=IFCSLAB('0aBcDeFgHiJkLmNoPqRsTu',#5,'Vloer',$,$,#7,#8,$,$);\nENDSEC;")
		uit = wijzigingen.vergelijk("model.ifc", STEP.encode(), nieuw.encode())
		self.assertEqual(uit["soort"], "ifc")
		self.assertEqual(uit["telling"], {"toegevoegd": 1, "verwijderd": 0, "gewijzigd": 1})
		deur = next(i for i in uit["items"] if i["wat"] == "gewijzigd")
		self.assertEqual((deur["klasse"], deur["label"]), ("IFCDOOR", "Deur 1"))

	def test_xlsx_per_cel(self):
		uit = wijzigingen.vergelijk("begroting.xlsx", xlsx({"A1": "Post", "B2": 100}), xlsx({"A1": "Post", "B2": 120, "C3": "=B2*2"}))
		self.assertEqual(uit["soort"], "xlsx")
		self.assertEqual(uit["telling"], {"toegevoegd": 1, "verwijderd": 0, "gewijzigd": 1})
		self.assertIn({"sleutel": "Blad1!B2", "wat": "gewijzigd", "oud": 100, "nieuw": 120}, uit["items"])

	def test_docx_per_alinea(self):
		uit = wijzigingen.vergelijk("brief.docx", docx("Beste Jan,", "Tot ziens."), docx("Beste Jan,", "Hierbij de offerte.", "Tot ziens."))
		self.assertEqual(uit["soort"], "docx")
		self.assertEqual(uit["telling"]["toegevoegd"], 1)

	def test_binair_en_kapot_valt_terug_op_de_grootte(self):
		self.assertEqual(wijzigingen.vergelijk("foto.jpg", b"\x00\x01", b"\x00\x01\x02")["grootte_nieuw"], 3)
		self.assertEqual(wijzigingen.vergelijk("kapot.xlsx", b"geen zip", b"ook niet")["soort"], "binair")

	def test_afkappen(self):
		uit = wijzigingen.vergelijk("lang.txt", b"", "\n".join(str(i) for i in range(2000)).encode())
		self.assertTrue(uit["afgekapt"])
		self.assertEqual(len(uit["regels"]), wijzigingen.MAX_ITEMS)
		self.assertEqual(uit["telling"]["toegevoegd"], 2000)


class TestWijzigingenInDeOpslag(IntegrationTestCase):
	def setUp(self):
		ruim_op()
		self.s3 = NagebootsteS3().start()
		self.lid = gebruiker("wijziger")
		self.ruimte = ruimte("Wijzigingen", {self.lid: "schrijver"})
		frappe.set_user(self.lid)

	def tearDown(self):
		frappe.set_user("Administrator")
		self.s3.stop()
		ruim_op()

	def _versie(self, bestand, volgnummer):
		return frappe.db.get_value("Bestandsversie", {"bestand": bestand, "volgnummer": volgnummer}, "name")

	def test_wijzigingen_per_versie_en_vergelijken(self):
		eerste = upload(self.ruimte, "notitie.txt", b"een\ntwee\ndrie")
		tweede = upload(self.ruimte, "notitie.txt", b"een\n2\ndrie\nvier", basis_versie=1)
		bestand = tweede["bestand"]
		self.assertEqual(eerste["bestand"], bestand)
		for nummer in (1, 2):
			wijzigingen.bereken(self._versie(bestand, nummer))

		lijst = api.versies(bestand)
		self.assertEqual(lijst[0]["wijzigingen"], {"soort": "tekst", "toegevoegd": 2, "verwijderd": 1, "gewijzigd": 0})
		self.assertEqual(lijst[1]["wijzigingen"]["toegevoegd"], 3)

		uit = api.vergelijk(bestand)
		self.assertEqual((uit["van"], uit["tot"]), (1, 2))
		self.assertIn({"soort": "+", "tekst": "vier", "nieuw": 4}, uit["wijzigingen"]["regels"])
		# Een versie die nog niet is uitgerekend, of twee versies die niet op elkaar volgen: meteen uitrekenen.
		upload(self.ruimte, "notitie.txt", b"een\n2\ndrie\nvier\nvijf", basis_versie=2)
		self.assertEqual(api.vergelijk(bestand, van=1, tot=3)["wijzigingen"]["telling"]["toegevoegd"], 3)
		self.assertEqual(api.vergelijk(bestand, van=0, tot=1)["wijzigingen"]["telling"]["toegevoegd"], 3)

	def test_vergelijken_vraagt_leesrecht(self):
		bestand = upload(self.ruimte, "geheim.txt", b"x")["bestand"]
		frappe.set_user(gebruiker("buiten"))
		with self.assertRaises(frappe.PermissionError):
			api.vergelijk(bestand)

	def test_nieuwste_laatst_gewijzigd_eerst_met_maker_en_pad(self):
		map_ = api.maak_map(ruimte=self.ruimte, naam="Tekeningen")["map"]
		oud = upload(self.ruimte, "oud.txt", b"a")["bestand"]
		nieuw = upload(self.ruimte, "nieuw.txt", b"b", map_naam=map_)["bestand"]
		frappe.db.set_value("Opslagbestand", oud, "modified", "2026-01-01 00:00:00", update_modified=False)
		wijzigingen.bereken(self._versie(nieuw, 1))

		uit = api.nieuwste(self.ruimte)
		self.assertEqual([b["name"] for b in uit["bestanden"]], [nieuw, oud])
		eerste = uit["bestanden"][0]
		self.assertEqual((eerste["map_pad"], eerste["maker"], eerste["huidige_versie"]), ("Tekeningen", self.lid, 1))
		self.assertEqual(eerste["wijzigingen"]["toegevoegd"], 1)
		self.assertEqual([b["name"] for b in api.nieuwste(self.ruimte, map=map_)["bestanden"]], [nieuw])
		self.assertEqual([b["name"] for b in api.nieuwste(self.ruimte, zoek="oud")["bestanden"]], [oud])
