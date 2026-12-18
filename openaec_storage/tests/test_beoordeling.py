"""Beoordelingen op het projectdossier (beoordeling.py): aanbieden, besluiten in stappen, uitkomst, intrekken, rechten
en de instelling `vrijgeven`."""

import frappe
from frappe.tests import IntegrationTestCase

from openaec_storage import beoordeling, dossier
from openaec_storage.tests.hulp import NagebootsteS3, foutcode, gebruiker, ruim_op, upload


class TestWerkdagen(IntegrationTestCase):
	def test_werkdagen_slaan_het_weekend_over(self):
		# Vrijdag 18 december 2026 + 5 werkdagen = vrijdag 25 december.
		self.assertEqual(str(beoordeling.werkdagen_na("2026-12-18", 5)), "2026-12-25")
		self.assertEqual(str(beoordeling.werkdagen_na("2026-12-18", 1)), "2026-12-21")


class TestBeoordeling(IntegrationTestCase):
	def setUp(self):
		self.s3 = NagebootsteS3().start()
		frappe.set_user("Administrator")
		self.oud = frappe.local.conf.get("openaec_dossier")
		frappe.db.delete("Mapsjabloon", {"name": dossier.DOSSIERSJABLOON})
		dossier.zorg_voor_dossiersjabloon()
		self.indiener = gebruiker("indiener")
		self.constructeur = gebruiker("constructeur")
		self.projectleider = gebruiker("projectleider")
		self.lezer = gebruiker("lezer")
		self.gast = gebruiker("gast")
		self.buiten = gebruiker("buiten")
		self.beheerder = gebruiker("beheerder")
		self.ruimte = (
			frappe.get_doc(
				{
					"doctype": "Ruimte",
					"naam": "Brug Zuidkade",
					"soort": "project",
					"mapsjabloon": dossier.DOSSIERSJABLOON,
					"leden": [
						{"gebruiker": self.beheerder, "rol": "beheerder"},
						{"gebruiker": self.indiener, "rol": "schrijver"},
						{"gebruiker": self.constructeur, "rol": "schrijver"},
						{"gebruiker": self.projectleider, "rol": "schrijver"},
						{"gebruiker": self.lezer, "rol": "lezer"},
						{"gebruiker": self.gast, "rol": "gast"},
					],
				}
			)
			.insert(ignore_permissions=True)
			.name
		)
		self.map = dossier.map_op_pad(self.ruimte, ["Fases", "DO", "Constructie"], maak=False)
		frappe.set_user(self.indiener)
		self.ligger = self._document("Ligger.pdf")
		self.pijler = self._document("Pijler wapening.pdf")

	def tearDown(self):
		frappe.set_user("Administrator")
		if self.oud is None:
			frappe.local.conf.pop("openaec_dossier", None)
		else:
			frappe.local.conf["openaec_dossier"] = self.oud
		for doctype in ("Dossierbeoordeling", "Dossierbeoordeling Document", "Dossierbeoordeling Beoordelaar", "Dossierbeoordeling Besluit"):
			frappe.db.delete(doctype)
		frappe.db.delete("ToDo", {"reference_type": "Dossierbeoordeling"})
		frappe.db.delete("Notification Log", {"document_type": "Dossierbeoordeling"})
		ruim_op()
		self.s3.stop()

	def _document(self, naam: str) -> str:
		b = upload(self.ruimte, naam, b"%PDF-1", self.map)["bestand"]
		dossier.zet_eigenschappen([b], {"documentcode": "AUTO", "discipline": "CO", "soort": "TEK", "revisie": "A"})
		return b

	def _status(self, bestand: str, versie: int | None = None) -> str:
		if versie is None:
			return frappe.db.get_value("Opslagbestand", bestand, "revisiestatus")
		return frappe.db.get_value("Bestandsversie", {"bestand": bestand, "volgnummer": versie}, "revisiestatus")

	def _taken(self, gebruiker: str, naam: str) -> list:
		return frappe.get_all(
			"ToDo",
			filters={"allocated_to": gebruiker, "reference_type": "Dossierbeoordeling", "reference_name": naam, "status": "Open"},
			pluck="description",
			ignore_permissions=True,
		)

	def _bied_aan(self, bestanden, stappen, **kw) -> dict:
		frappe.set_user(self.indiener)
		return beoordeling.bied_aan(bestanden, stappen, **kw)

	def _beoordeel(self, wie: str, naam: str, besluiten: dict, afronden: bool = True) -> dict:
		frappe.set_user(wie)
		uit = None
		for document, (besluit, opmerking) in besluiten.items():
			uit = beoordeling.besluit(naam, document, besluit, opmerking)
		if afronden:
			uit = beoordeling.rond_af(naam)
		return uit

	# --- aanbieden ---

	def test_aanbieden_legt_versies_vast_en_zet_de_status(self):
		b = self._bied_aan([self.ligger, self.pijler], [[self.constructeur]], titel="Constructie DO", bericht="Graag voor vrijdag")
		self.assertEqual(b["status"], "lopend")
		self.assertEqual((b["stap"], b["aantal_stappen"]), (1, 1))
		self.assertEqual([d["versie"] for d in b["documenten"]], [1, 1])
		self.assertEqual(b["documenten"][0]["revisie"], "A")
		self.assertTrue(b["termijn"])
		self.assertEqual(self._status(self.ligger), "ter_beoordeling")
		self.assertEqual(self._status(self.ligger, 1), "ter_beoordeling")
		# De beoordelaar krijgt een taak met de termijn en een melding; de indiener niet.
		self.assertEqual(len(self._taken(self.constructeur, b["naam"])), 1)
		self.assertTrue(frappe.db.exists("Notification Log", {"for_user": self.constructeur, "document_name": b["naam"]}))
		self.assertFalse(self._taken(self.indiener, b["naam"]))
		# Actueel toont de stap en de termijn.
		frappe.set_user(self.indiener)
		doc = next(d for g in dossier.actueel(self.ruimte)["groepen"] for d in g["documenten"] if d["bestand"] == self.ligger)
		self.assertEqual(doc["beoordeling"]["naam"], b["naam"])
		self.assertEqual(doc["beoordeling"]["stap"], 1)

	def test_aanbieden_weigert(self):
		frappe.set_user(self.indiener)
		los = upload(self.ruimte, "Zonder code.pdf", b"%PDF-1", self.map)["bestand"]
		self.assertEqual(
			foutcode(self, frappe.ValidationError, beoordeling.bied_aan, [los], [[self.constructeur]]),
			"beoordeling_geen_documentcode",
		)
		self.assertEqual(
			foutcode(self, frappe.ValidationError, beoordeling.bied_aan, [self.ligger], [[self.buiten]]), "beoordeling_geen_lid"
		)
		self.assertEqual(
			foutcode(
				self,
				frappe.ValidationError,
				beoordeling.bied_aan,
				[self.ligger],
				[[{"gebruiker": self.lezer, "rol": "ter_kennisname"}]],
			),
			"beoordeling_geen_beoordelaar",
		)
		beoordeling.bied_aan([self.ligger], [[self.constructeur]])
		self.assertEqual(
			foutcode(self, frappe.ValidationError, beoordeling.bied_aan, [self.ligger], [[self.projectleider]]),
			"beoordeling_loopt_al",
		)
		# Een lezer mag niet aanbieden (geen schrijfrecht).
		frappe.set_user(self.lezer)
		with self.assertRaises(frappe.PermissionError):
			beoordeling.bied_aan([self.pijler], [[self.constructeur]])

	def test_lezer_kan_beoordelaar_zijn(self):
		b = self._bied_aan([self.ligger], [[self.lezer]])
		b = self._beoordeel(self.lezer, b["naam"], {self.ligger: ("akkoord", None)})
		self.assertEqual(b["status"], "afgerond")
		self.assertEqual(self._status(self.ligger), "vrijgegeven")

	# --- besluiten en uitkomst ---

	def test_een_stap_akkoord_geeft_vrij_en_actueel_volgt(self):
		b = self._bied_aan([self.ligger], [[self.constructeur]])
		# Intussen een nieuwe versie (concept): de beoordeling blijft over versie 1 gaan.
		frappe.set_user(self.indiener)
		upload(self.ruimte, "Ligger.pdf", b"%PDF-2", self.map, basis_versie=1)
		self.assertEqual(self._status(self.ligger), "concept")
		frappe.set_user(self.constructeur)
		self.assertTrue(beoordeling.beoordeling(b["naam"])["documenten"][0]["nieuwere_versie"])
		b = self._beoordeel(self.constructeur, b["naam"], {self.ligger: ("akkoord_opmerkingen", "Wapening L2 nog nalopen")})
		self.assertEqual(b["status"], "afgerond")
		self.assertEqual(b["documenten"][0]["uitkomst"], "vrijgegeven")
		self.assertEqual(self._status(self.ligger, 1), "vrijgegeven")
		self.assertEqual(self._status(self.ligger, 2), "concept")
		# Actueel toont de vrijgegeven versie 1, niet de nieuwere concept.
		frappe.set_user(self.indiener)
		doc = next(d for g in dossier.actueel(self.ruimte)["groepen"] for d in g["documenten"] if d["bestand"] == self.ligger)
		self.assertEqual((doc["versie"], doc["voorlopig"]), (1, False))
		self.assertFalse(self._taken(self.constructeur, b["naam"]))
		self.assertTrue(frappe.db.exists("Notification Log", {"for_user": self.indiener, "document_name": b["naam"]}))

	def test_opmerking_verplicht_en_afronden_vraagt_elk_document(self):
		b = self._bied_aan([self.ligger, self.pijler], [[self.constructeur]])
		frappe.set_user(self.constructeur)
		self.assertEqual(
			foutcode(self, frappe.ValidationError, beoordeling.besluit, b["naam"], self.ligger, "niet_akkoord"),
			"beoordeling_opmerking_ontbreekt",
		)
		beoordeling.besluit(b["naam"], self.ligger, "akkoord")
		self.assertEqual(
			foutcode(self, frappe.ValidationError, beoordeling.rond_af, b["naam"]), "beoordeling_besluit_ontbreekt"
		)
		# Opnieuw besluiten vervangt het vorige.
		beoordeling.besluit(b["naam"], self.ligger, "niet_akkoord", "Maatvoering klopt niet")
		uit = beoordeling.besluit(b["naam"], self.pijler, "akkoord")
		self.assertEqual(len(uit["besluiten"]), 2)

	def test_twee_stappen_en_niet_akkoord_stopt_alleen_dat_document(self):
		b = self._bied_aan([self.ligger, self.pijler], [[self.constructeur], [self.projectleider]])
		naam = b["naam"]
		# Stap 2 heeft nog geen taak en mag nog niet besluiten.
		self.assertFalse(self._taken(self.projectleider, naam))
		frappe.set_user(self.projectleider)
		self.assertEqual(
			foutcode(self, frappe.PermissionError, beoordeling.besluit, naam, self.ligger, "akkoord"), "beoordeling_niet_jouw_stap"
		)
		b = self._beoordeel(
			self.constructeur, naam, {self.ligger: ("niet_akkoord", "Oplegging ontbreekt"), self.pijler: ("akkoord", None)}
		)
		self.assertEqual((b["status"], b["stap"]), ("lopend", 2))
		uit = {d["bestand"]: d for d in b["documenten"]}
		self.assertEqual((uit[self.ligger]["uitkomst"], uit[self.ligger]["gestopt_in_stap"]), ("niet_akkoord", 1))
		self.assertEqual(self._status(self.ligger), "concept")
		self.assertEqual(self._status(self.pijler), "ter_beoordeling")
		herzien = self._taken(self.indiener, naam)
		self.assertEqual(len(herzien), 1)
		self.assertIn("Oplegging ontbreekt", herzien[0])
		self.assertEqual(len(self._taken(self.projectleider, naam)), 1)
		# Over het gestopte document kan stap 2 niet meer besluiten.
		frappe.set_user(self.projectleider)
		self.assertEqual(
			foutcode(self, frappe.ValidationError, beoordeling.besluit, naam, self.ligger, "akkoord"), "beoordeling_gesloten"
		)
		b = self._beoordeel(self.projectleider, naam, {self.pijler: ("akkoord", None)})
		self.assertEqual(b["status"], "afgerond")
		self.assertEqual(self._status(self.pijler), "vrijgegeven")
		self.assertEqual(self._status(self.ligger), "concept")

	def test_parallel_in_een_stap_en_ter_kennisname_telt_niet_mee(self):
		b = self._bied_aan(
			[self.ligger],
			[[self.constructeur, self.projectleider, {"gebruiker": self.lezer, "rol": "ter_kennisname"}]],
		)
		naam = b["naam"]
		self.assertEqual(len(self._taken(self.lezer, naam)), 1)
		frappe.set_user(self.lezer)
		self.assertEqual(
			foutcode(self, frappe.ValidationError, beoordeling.besluit, naam, self.ligger, "akkoord"), "beoordeling_onbekend_besluit"
		)
		b = self._beoordeel(self.constructeur, naam, {self.ligger: ("akkoord", None)})
		self.assertEqual(b["status"], "lopend")
		self.assertEqual(b["voortgang"], {"klaar": 1, "totaal": 2})
		# De stap wacht niet op wie ter kennisname meekijkt.
		b = self._beoordeel(self.projectleider, naam, {self.ligger: ("akkoord", None)})
		self.assertEqual(b["status"], "afgerond")
		self.assertEqual(self._status(self.ligger), "vrijgegeven")
		self.assertFalse(self._taken(self.lezer, naam))

	def test_een_niet_akkoord_in_een_parallelle_stap_is_genoeg(self):
		b = self._bied_aan([self.ligger], [[self.constructeur, self.projectleider]])
		self._beoordeel(self.constructeur, b["naam"], {self.ligger: ("akkoord", None)})
		b = self._beoordeel(self.projectleider, b["naam"], {self.ligger: ("niet_akkoord", "Nee")})
		self.assertEqual(b["status"], "afgerond")
		self.assertEqual(b["documenten"][0]["uitkomst"], "niet_akkoord")
		self.assertEqual(self._status(self.ligger), "concept")

	def test_gesloten_beoordeling_verandert_niet(self):
		b = self._bied_aan([self.ligger], [[self.constructeur]])
		self._beoordeel(self.constructeur, b["naam"], {self.ligger: ("akkoord", None)})
		frappe.set_user(self.constructeur)
		self.assertEqual(
			foutcode(self, frappe.ValidationError, beoordeling.besluit, b["naam"], self.ligger, "akkoord"), "beoordeling_gesloten"
		)

	# --- intrekken ---

	def test_intrekken_door_de_indiener(self):
		b = self._bied_aan([self.ligger], [[self.constructeur]])
		frappe.set_user(self.constructeur)
		with self.assertRaises(frappe.PermissionError):
			beoordeling.trek_in(b["naam"])
		frappe.set_user(self.indiener)
		b = beoordeling.trek_in(b["naam"], "Verkeerde revisie")
		self.assertEqual(b["status"], "ingetrokken")
		self.assertEqual(b["documenten"][0]["uitkomst"], "ingetrokken")
		self.assertEqual(self._status(self.ligger), "concept")
		self.assertFalse(self._taken(self.constructeur, b["naam"]))
		self.assertEqual(
			frappe.db.count("Notification Log", {"for_user": self.constructeur, "document_name": b["naam"]}), 2
		)
		# Daarna kan het document opnieuw worden aangeboden.
		self.assertEqual(self._bied_aan([self.ligger], [[self.constructeur]])["status"], "lopend")

	def test_intrekken_door_een_beheerder_van_de_ruimte(self):
		b = self._bied_aan([self.ligger], [[self.constructeur]])
		frappe.set_user(self.beheerder)
		self.assertEqual(beoordeling.trek_in(b["naam"])["status"], "ingetrokken")

	# --- lezen en rechten ---

	def test_lijst_met_tabbladen(self):
		een = self._bied_aan([self.ligger], [[self.constructeur]])
		self._bied_aan([self.pijler], [[self.projectleider]])
		frappe.set_user(self.constructeur)
		lijst = beoordeling.lijst(self.ruimte, "voor_mij")
		self.assertEqual([x["naam"] for x in lijst["beoordelingen"]], [een["naam"]])
		self.assertEqual(lijst["aantallen"], {"voor_mij": 1, "ingediend": 0, "afgerond": 0})
		self.assertEqual(beoordeling.aantal_voor_mij(self.ruimte), 1)
		frappe.set_user(self.indiener)
		self.assertEqual(beoordeling.lijst(self.ruimte, "ingediend")["aantallen"]["ingediend"], 2)
		self._beoordeel(self.constructeur, een["naam"], {self.ligger: ("akkoord", None)})
		frappe.set_user(self.lezer)
		self.assertEqual([x["naam"] for x in beoordeling.lijst(self.ruimte, "afgerond")["beoordelingen"]], [een["naam"]])

	def test_buitenstaander_ziet_niets(self):
		b = self._bied_aan([self.ligger], [[self.constructeur]])
		frappe.set_user(self.buiten)
		with self.assertRaises(frappe.PermissionError):
			beoordeling.beoordeling(b["naam"])
		with self.assertRaises(frappe.PermissionError):
			beoordeling.lijst(self.ruimte)
		self.assertFalse(frappe.get_list("Dossierbeoordeling"))
		frappe.set_user(self.lezer)
		self.assertEqual(len(frappe.get_list("Dossierbeoordeling")), 1)

	def test_status_niet_direct_te_zetten_tijdens_beoordeling(self):
		self._bied_aan([self.ligger], [[self.constructeur]])
		frappe.set_user(self.indiener)
		self.assertEqual(
			foutcode(self, frappe.ValidationError, dossier.zet_eigenschappen, [self.ligger], {"status": "vrijgegeven"}),
			"beoordeling_loopt_al",
		)

	# --- de instelling vrijgeven ---

	def test_vrijgeven_vrij_is_de_standaard(self):
		frappe.local.conf.pop("openaec_dossier", None)
		self.assertEqual(dossier.instellingen()["vrijgeven"], "vrij")
		frappe.set_user(self.indiener)
		dossier.zet_eigenschappen([self.ligger], {"status": "vrijgegeven"})
		self.assertEqual(self._status(self.ligger), "vrijgegeven")

	def test_vrijgeven_alleen_via_beoordeling(self):
		frappe.local.conf["openaec_dossier"] = {"vrijgeven": "beoordeling"}
		frappe.set_user(self.indiener)
		self.assertEqual(
			foutcode(self, frappe.PermissionError, dossier.zet_eigenschappen, [self.ligger], {"status": "vrijgegeven"}),
			"dossier_vrijgeven_via_beoordeling",
		)
		# Andere statussen blijven vrij te zetten.
		dossier.zet_eigenschappen([self.ligger], {"status": "vervallen"})
		# Een beheerder van de ruimte alleen met een reden.
		frappe.set_user(self.beheerder)
		self.assertEqual(
			foutcode(self, frappe.ValidationError, dossier.zet_eigenschappen, [self.pijler], {"status": "vrijgegeven"}),
			"dossier_vrijgeven_via_beoordeling",
		)
		dossier.zet_eigenschappen([self.pijler], {"status": "vrijgegeven"}, reden="Akkoord per mail van de opdrachtgever")
		self.assertEqual(self._status(self.pijler), "vrijgegeven")
		self.assertTrue(
			frappe.db.exists("Comment", {"reference_doctype": "Opslagbestand", "reference_name": self.pijler, "comment_type": "Info"})
		)
		# Een beoordeling geeft gewoon vrij.
		frappe.set_user(self.indiener)
		dossier.zet_eigenschappen([self.ligger], {"status": "concept"})
		b = self._bied_aan([self.ligger], [[self.constructeur]])
		self._beoordeel(self.constructeur, b["naam"], {self.ligger: ("akkoord", None)})
		self.assertEqual(self._status(self.ligger), "vrijgegeven")
		self.assertEqual(dossier.keuzes()["vrijgeven"], "beoordeling")
