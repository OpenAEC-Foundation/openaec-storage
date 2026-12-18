"""Beoordelingen op het projectdossier: dossierdocumenten aanbieden aan beoordelaars, in stappen, met een termijn.

Een **beoordeling** (Dossierbeoordeling) legt vaste versies vast: het bestand met het volgnummer, de documentcode en de
revisie van dat moment. Wat er daarna in de ruimte verandert, verandert de beoordeling niet. De versies krijgen de
status `ter_beoordeling`.

Beoordelaars staan in **stappen**: in één stap tegelijk, de volgende stap begint als alle beoordelaars van de stap
klaar zijn. Elke beoordelaar geeft per document een besluit (`akkoord`, `akkoord_opmerkingen`, `niet_akkoord`) en rondt
dan zijn deel af. Een beoordelaar met de rol `ter_kennisname` krijgt de taak en de melding, kan `gezien` geven, maar de
stap wacht niet op hem.

Uitkomst per document: een `niet_akkoord` in een stap stopt dat document aan het eind van die stap (de versie wordt
weer `concept` en de indiener krijgt de taak "Herzien"); de andere documenten gaan door. Na de laatste stap wordt elk
document dat nog loopt `vrijgegeven`, op de vastgelegde versie; Actueel volgt vanzelf (`dossier.bereken_actueel`).

Taken (ToDo met de beoordeling als referentie en de termijn als datum), meldingen (Notification Log) en mail zijn van
Frappe zelf; het Bureau toont ze al. Elke handeling komt in de wijzigingenlijst van de ruimte (soort `beoordeling`).

Ontwerp: `openaec-bench/docs/ontwerp/2026-12-18-goedkeuringsflow-dossier.md` (dit is fase 1).
"""

import frappe
from frappe import _
from frappe.utils import add_days, cint, escape_html, formatdate, get_fullname, get_url, getdate, now_datetime, today

from openaec_storage import dossier
from openaec_storage.rechten import is_superbeheer, mag, mag_op_plek, mag_ruimte_beheren, rol_in_ruimte, weiger

DOCTYPE = "Dossierbeoordeling"
ROLLEN = ("beoordelaar", "ter_kennisname")
BESLUITEN = ("akkoord", "akkoord_opmerkingen", "niet_akkoord", "gezien")
# Besluiten die een opmerking vragen: de indiener moet weten wat er anders moet.
MET_OPMERKING = ("akkoord_opmerkingen", "niet_akkoord")
SOORTEN = ("voor_mij", "ingediend", "afgerond")
LEESROLLEN = ("beheerder", "schrijver", "lezer")
STANDAARD_WERKDAGEN = 5
MAX_DOCUMENTEN = 200
MAX_STAPPEN = 10
MAX_PER_STAP = 20


# --- hulp --------------------------------------------------------------------------------------------


def werkdagen_na(dag, aantal: int):
	"""De datum `aantal` werkdagen (ma–vr) na `dag`."""
	d = getdate(dag)
	while aantal > 0:
		d = getdate(add_days(d, 1))
		if d.weekday() < 5:
			aantal -= 1
	return d


def _als_lijst(waarde) -> list:
	if isinstance(waarde, str):
		waarde = frappe.parse_json(waarde) if waarde.strip().startswith(("[", "{")) else [waarde]
	return list(waarde or [])


def _adres(doc) -> str:
	return get_url(f"/docs/b/{doc.ruimte}/{doc.name}")


def _zet_versiestatus(bestand: str, versie: int, status: str, alleen_als: str | None = None) -> None:
	"""De status van één versie, en van het bestand als dat zijn huidige versie is. Met `alleen_als` alleen als de
	versie nu die status heeft (een beoordeling zet niets terug dat intussen langs een andere weg is veranderd)."""
	filters = {"bestand": bestand, "volgnummer": cint(versie)}
	if alleen_als and frappe.db.get_value("Bestandsversie", filters, "revisiestatus") != alleen_als:
		return
	frappe.db.set_value("Bestandsversie", filters, "revisiestatus", status, update_modified=False)
	if cint(frappe.db.get_value("Opslagbestand", bestand, "huidige_versie")) == cint(versie):
		frappe.db.set_value("Opslagbestand", bestand, "revisiestatus", status, update_modified=False)


def lopend_voor(bestand: str, versie: int | None = None) -> str | None:
	"""De lopende beoordeling waarin dit bestand (eventueel deze versie) nog open is."""
	voorwaarde = "and d.versie = %(versie)s" if versie is not None else ""
	rij = frappe.db.sql(
		f"""select b.name from `tabDossierbeoordeling Document` d join `tabDossierbeoordeling` b on b.name = d.parent
		where d.parenttype = 'Dossierbeoordeling' and d.bestand = %(bestand)s {voorwaarde}
		and d.uitkomst = 'open' and b.status = 'lopend' limit 1""",
		{"bestand": bestand, "versie": cint(versie) if versie is not None else None},
	)
	return rij[0][0] if rij else None


def lopende_per_versie(ruimte: str) -> dict[tuple[str, int], dict]:
	"""Voor Actueel en de lijst: per (bestand, versie) in een lopende beoordeling de naam, stap en termijn."""
	uit = {}
	for r in frappe.db.sql(
		"""select b.name, b.stap, b.aantal_stappen, b.termijn, d.bestand, d.versie
		from `tabDossierbeoordeling` b join `tabDossierbeoordeling Document` d
			on d.parent = b.name and d.parenttype = 'Dossierbeoordeling'
		where b.ruimte = %s and b.status = 'lopend' and d.uitkomst = 'open'""",
		ruimte,
		as_dict=True,
	):
		uit[(r.bestand, cint(r.versie))] = {
			"naam": r.name,
			"stap": cint(r.stap),
			"aantal_stappen": cint(r.aantal_stappen),
			"termijn": str(r.termijn) if r.termijn else None,
		}
	return uit


def _mag_beoordelen(ruimte: str, gebruiker: str, bestanden: list) -> bool:
	"""Een lid van de ruimte (beheerder, schrijver of lezer); een gast of iemand zonder rol alleen als hij elk
	document kan lezen (via een deling)."""
	if not gebruiker or gebruiker == "Guest" or not frappe.db.exists("User", {"name": gebruiker, "enabled": 1}):
		return False
	if rol_in_ruimte(ruimte, gebruiker) in LEESROLLEN or is_superbeheer(gebruiker):
		return True
	return all(mag_op_plek(ruimte, b.map, "read", b.name, gebruiker) for b in bestanden)


def _taak(doc, gebruiker: str, omschrijving: str, datum=None) -> None:
	frappe.get_doc(
		{
			"doctype": "ToDo",
			"allocated_to": gebruiker,
			"description": omschrijving,
			"reference_type": DOCTYPE,
			"reference_name": doc.name,
			"assigned_by": doc.indiener,
			"date": datum,
			"priority": "Medium",
			"status": "Open",
		}
	).insert(ignore_permissions=True)


def _sluit_taken(doc, gebruiker: str | None = None) -> None:
	filters = {"reference_type": DOCTYPE, "reference_name": doc.name, "status": "Open"}
	if gebruiker:
		filters["allocated_to"] = gebruiker
	for naam in frappe.get_all("ToDo", filters=filters, pluck="name", ignore_permissions=True):
		frappe.db.set_value("ToDo", naam, "status", "Closed")


def _meld(doc, gebruiker: str, onderwerp: str, tekst: str = "") -> None:
	"""Melding in het Bureau (Notification Log, soort Alert: die stuurt zelf geen mail) en een mail met de link.
	Niet aan wie de handeling zelf doet."""
	if not gebruiker or gebruiker in ("Guest", frappe.session.user):
		return
	frappe.get_doc(
		{
			"doctype": "Notification Log",
			"for_user": gebruiker,
			"from_user": frappe.session.user,
			"type": "Alert",
			"subject": onderwerp,
			"email_content": tekst,
			"document_type": DOCTYPE,
			"document_name": doc.name,
		}
	).insert(ignore_permissions=True)
	adres = _adres(doc)
	try:
		frappe.sendmail(
			recipients=[gebruiker],
			subject=onderwerp,
			message=(
				f"<p>{escape_html(onderwerp)}</p>"
				+ (f"<p>{escape_html(tekst)}</p>" if tekst else "")
				+ f'<p><a href="{adres}">{escape_html(_("Open de beoordeling"))}</a></p>'
			),
			reference_doctype=DOCTYPE,
			reference_name=doc.name,
		)
	except Exception:
		# Zonder uitgaande mail (of bij een fout daarin) blijven de taak en de melding in het Bureau over.
		frappe.log_error(title="Mail over een beoordeling niet verstuurd")


def _log(doc) -> None:
	from openaec_storage.api import _log as log

	log(doc.ruimte, "beoordeling", DOCTYPE, doc.name, doc.titel)


def _laad(naam: str):
	if not naam or not frappe.db.exists(DOCTYPE, naam):
		frappe.throw(_("Beoordeling bestaat niet"), frappe.DoesNotExistError)
	return frappe.get_doc(DOCTYPE, naam)


def _mag_zien(doc, gebruiker: str | None = None) -> bool:
	gebruiker = gebruiker or frappe.session.user
	return (
		gebruiker == doc.indiener
		or mag(doc.ruimte, "read", gebruiker)
		or any(b.gebruiker == gebruiker for b in doc.beoordelaars)
	)


def _mag_intrekken(doc, gebruiker: str | None = None) -> bool:
	gebruiker = gebruiker or frappe.session.user
	return gebruiker == doc.indiener or mag_ruimte_beheren(doc.ruimte, gebruiker)


def _mijn_rij(doc, gebruiker: str | None = None):
	"""De rij van de gebruiker in de lopende stap, of None."""
	gebruiker = gebruiker or frappe.session.user
	return next((b for b in doc.beoordelaars if b.gebruiker == gebruiker and cint(b.stap) == cint(doc.stap)), None)


def _open_documenten(doc) -> list:
	return [d for d in doc.documenten if d.uitkomst == "open"]


def _vereis_lopend(doc) -> None:
	if doc.status != "lopend":
		weiger(_("Deze beoordeling is gesloten"), "beoordeling_gesloten")


# --- rechten (hooks) ---------------------------------------------------------------------------------


def heeft_recht(doc, ptype=None, user=None, debug=False):
	"""has_permission voor Dossierbeoordeling: lezen wie de beoordeling mag zien; wijzigen alleen via de API."""
	if (ptype or "read") == "read" and doc.get("ruimte") and not doc.is_new():
		return _mag_zien(doc, user)
	return is_superbeheer(user)


def query(user=None, doctype=None):
	"""permission_query_conditions: de indiener, de leden van de ruimte en de beoordelaars."""
	user = user or frappe.session.user
	if is_superbeheer(user):
		return ""
	gebruiker = frappe.db.escape(user)
	return (
		f"(`tabDossierbeoordeling`.`indiener` = {gebruiker}"
		f" or `tabDossierbeoordeling`.`ruimte` in (select parent from `tabRuimtelid` where parenttype = 'Ruimte'"
		f" and gebruiker = {gebruiker})"
		f" or `tabDossierbeoordeling`.`name` in (select parent from `tabDossierbeoordeling Beoordelaar`"
		f" where gebruiker = {gebruiker}))"
	)


# --- aanbieden ---------------------------------------------------------------------------------------


def _schoon_stappen(stappen) -> list[list[dict]]:
	"""`[[{"gebruiker": …, "rol": "beoordelaar"}, …], …]`; een gebruiker als tekst is een beoordelaar. Elke stap
	heeft minstens één beoordelaar (die rol); een gebruiker staat in hoogstens één stap."""
	uit, gezien = [], set()
	for stap in _als_lijst(stappen):
		if isinstance(stap, (str, dict)):
			stap = [stap]
		rijen = []
		for item in stap or []:
			if isinstance(item, str):
				item = {"gebruiker": item}
			gebruiker = str((item or {}).get("gebruiker") or "").strip()
			rol = str((item or {}).get("rol") or "beoordelaar").strip()
			if not gebruiker:
				continue
			if rol not in ROLLEN:
				weiger(_("Onbekende rol: {0}").format(rol), "beoordeling_onbekende_rol")
			if gebruiker in gezien:
				weiger(_("{0} staat al in een stap").format(gebruiker), "beoordeling_dubbel")
			gezien.add(gebruiker)
			rijen.append({"gebruiker": gebruiker, "rol": rol})
		if not rijen:
			continue
		if not any(r["rol"] == "beoordelaar" for r in rijen):
			weiger(_("Elke stap heeft minstens één beoordelaar"), "beoordeling_geen_beoordelaar")
		if len(rijen) > MAX_PER_STAP:
			weiger(_("Hoogstens {0} beoordelaars per stap").format(MAX_PER_STAP), "te_groot_voor_batch")
		uit.append(rijen)
	if not uit:
		weiger(_("Kies minstens één beoordelaar"), "beoordeling_geen_beoordelaar")
	if len(uit) > MAX_STAPPEN:
		weiger(_("Hoogstens {0} stappen").format(MAX_STAPPEN), "te_groot_voor_batch")
	return uit


@frappe.whitelist(methods=["POST"])
def bied_aan(bestanden=None, stappen=None, termijn=None, titel=None, bericht=None) -> dict:
	"""Bied dossierdocumenten ter beoordeling aan: legt per bestand de huidige versie vast, zet die op
	`ter_beoordeling` en start stap 1. Met schrijfrecht op elk bestand; alle bestanden in één ruimte, elk met een
	documentcode en niet al in een lopende beoordeling. `termijn` (datum) is standaard 5 werkdagen."""
	from openaec_storage import mapsjablonen

	ids = list(dict.fromkeys(str(b) for b in _als_lijst(bestanden) if b))
	if not ids:
		frappe.throw(_("Kies minstens één document"))
	if len(ids) > MAX_DOCUMENTEN:
		weiger(_("Hoogstens {0} documenten tegelijk").format(MAX_DOCUMENTEN), "te_groot_voor_batch")
	rijen = [dossier._bestand(b, "write") for b in ids]
	ruimte = rijen[0].ruimte
	if any(r.ruimte != ruimte for r in rijen):
		weiger(_("Alle documenten van een beoordeling staan in dezelfde ruimte"), "beoordeling_een_ruimte")
	for r in rijen:
		mapsjablonen.controleer_schrijven(r.ruimte, r.map)
		if not r.documentcode or not cint(r.huidige_versie):
			weiger(_("{0} heeft nog geen documentcode").format(r.naam), "beoordeling_geen_documentcode")
		if lopend_voor(r.name):
			weiger(_("{0} is al in beoordeling").format(r.naam), "beoordeling_loopt_al")
	stappen = _schoon_stappen(stappen)
	for stap in stappen:
		for b in stap:
			if not _mag_beoordelen(ruimte, b["gebruiker"], rijen):
				weiger(
					_("{0} is geen lid van deze ruimte en kan de documenten niet lezen").format(b["gebruiker"]),
					"beoordeling_geen_lid",
				)
	termijn = getdate(termijn) if termijn else werkdagen_na(today(), STANDAARD_WERKDAGEN)
	if termijn < getdate(today()):
		weiger(_("De termijn ligt in het verleden"), "beoordeling_termijn")
	titel = str(titel or "").strip() or (rijen[0].naam if len(rijen) == 1 else _("{0} documenten").format(len(rijen)))

	doc = frappe.get_doc(
		{
			"doctype": DOCTYPE,
			"ruimte": ruimte,
			"titel": titel[:255],
			"indiener": frappe.session.user,
			"bericht": (str(bericht or "").strip() or None),
			"termijn": termijn,
			"status": "lopend",
			"stap": 1,
			"aantal_stappen": len(stappen),
			"documenten": [
				{
					"bestand": r.name,
					"versie": cint(r.huidige_versie),
					"naam": r.naam,
					"documentcode": r.documentcode,
					"revisie": r.revisie,
					"uitkomst": "open",
				}
				for r in rijen
			],
			"beoordelaars": [
				{"stap": n, "gebruiker": b["gebruiker"], "rol": b["rol"]} for n, stap in enumerate(stappen, 1) for b in stap
			],
		}
	).insert(ignore_permissions=True)
	for r in rijen:
		_zet_versiestatus(r.name, r.huidige_versie, "ter_beoordeling")
	_log(doc)
	_start_stap(doc)
	return beoordeling(doc.name)


def _start_stap(doc) -> None:
	aantal = len(_open_documenten(doc))
	for b in doc.beoordelaars:
		if cint(b.stap) != cint(doc.stap):
			continue
		if b.rol == "ter_kennisname":
			omschrijving = _("Ter kennisname: {0}").format(doc.titel)
			onderwerp = _("{0} stuurt je ter kennisname: {1}").format(get_fullname(doc.indiener), doc.titel)
		else:
			omschrijving = _("Beoordelen: {0} ({1} documenten)").format(doc.titel, aantal)
			onderwerp = _("{0} vraagt je om te beoordelen: {1}").format(get_fullname(doc.indiener), doc.titel)
		_taak(doc, b.gebruiker, omschrijving, doc.termijn)
		tekst = " ".join(x for x in (doc.bericht, _("Termijn: {0}").format(formatdate(doc.termijn))) if x)
		_meld(doc, b.gebruiker, onderwerp, tekst)


# --- besluiten ---------------------------------------------------------------------------------------


@frappe.whitelist(methods=["POST"])
def besluit(naam: str, document: str, besluit: str, opmerking: str | None = None, bijlage: str | None = None) -> dict:
	"""Eén besluit van de beoordelaar over één document (het bestand), in zijn lopende stap. Opnieuw besluiten
	vervangt het vorige, tot hij afrondt. `akkoord_opmerkingen` en `niet_akkoord` vragen een opmerking; `bijlage` is
	een bestand in de ruimte (bijv. een pdf met aantekeningen)."""
	doc = _laad(naam)
	_vereis_lopend(doc)
	rij = _mijn_rij(doc)
	if not rij or rij.klaar_op:
		weiger(_("Je bent in deze stap geen beoordelaar (meer)"), "beoordeling_niet_jouw_stap", frappe.PermissionError)
	besluit = str(besluit or "").strip()
	if besluit not in BESLUITEN:
		weiger(_("Onbekend besluit: {0}").format(besluit), "beoordeling_onbekend_besluit")
	if (rij.rol == "ter_kennisname") != (besluit == "gezien"):
		weiger(
			_("Ter kennisname geef je Gezien")
			if rij.rol == "ter_kennisname"
			else _("Kies Akkoord, Akkoord met opmerkingen of Niet akkoord"),
			"beoordeling_onbekend_besluit",
		)
	opmerking = str(opmerking or "").strip() or None
	if besluit in MET_OPMERKING and not opmerking:
		weiger(_("Geef een opmerking bij dit besluit"), "beoordeling_opmerking_ontbreekt")
	doelrij = next((d for d in doc.documenten if d.bestand == document), None)
	if not doelrij:
		frappe.throw(_("Dit document hoort niet bij de beoordeling"), frappe.DoesNotExistError)
	if doelrij.uitkomst != "open":
		weiger(_("Over dit document is al beslist"), "beoordeling_gesloten")
	if bijlage:
		b = frappe.db.get_value("Opslagbestand", bijlage, ["name", "ruimte", "map", "verwijderd_op"], as_dict=True)
		if not b or b.verwijderd_op or b.ruimte != doc.ruimte or not mag_op_plek(b.ruimte, b.map, "read", b.name):
			weiger(_("De bijlage is een bestand in deze ruimte"), "beoordeling_bijlage")
	waarden = {"besluit": besluit, "opmerking": opmerking, "bijlage": bijlage or None, "tijd": now_datetime()}
	bestaand = next(
		(x for x in doc.besluiten if cint(x.stap) == cint(doc.stap) and x.gebruiker == rij.gebruiker and x.bestand == document),
		None,
	)
	if bestaand:
		bestaand.update(waarden)
	else:
		doc.append("besluiten", {"stap": doc.stap, "gebruiker": rij.gebruiker, "bestand": document, **waarden})
	doc.save(ignore_permissions=True)
	return beoordeling(doc.name)


@frappe.whitelist(methods=["POST"])
def rond_af(naam: str) -> dict:
	"""De beoordelaar is klaar met zijn deel van de stap (een besluit op elk document dat nog loopt; ter kennisname
	geeft dit `gezien` waar nog niets staat). Is de stap daarmee rond, dan volgt de volgende stap of de uitkomst."""
	doc = _laad(naam)
	_vereis_lopend(doc)
	rij = _mijn_rij(doc)
	if not rij or rij.klaar_op:
		weiger(_("Je bent in deze stap geen beoordelaar (meer)"), "beoordeling_niet_jouw_stap", frappe.PermissionError)
	mijn = {x.bestand for x in doc.besluiten if cint(x.stap) == cint(doc.stap) and x.gebruiker == rij.gebruiker}
	ontbreekt = [d for d in _open_documenten(doc) if d.bestand not in mijn]
	if ontbreekt and rij.rol == "beoordelaar":
		weiger(
			_("Geef eerst een besluit over {0}").format(", ".join(d.naam for d in ontbreekt[:3])),
			"beoordeling_besluit_ontbreekt",
		)
	for d in ontbreekt:
		doc.append(
			"besluiten",
			{"stap": doc.stap, "gebruiker": rij.gebruiker, "bestand": d.bestand, "besluit": "gezien", "tijd": now_datetime()},
		)
	rij.klaar_op = now_datetime()
	_sluit_taken(doc, rij.gebruiker)
	_verder(doc)
	doc.save(ignore_permissions=True)
	_log(doc)
	return beoordeling(doc.name)


def _verder(doc) -> None:
	"""Is de lopende stap rond (elke beoordelaar met die rol klaar), dan: documenten met een `niet_akkoord` stoppen,
	en daarna de volgende stap of de uitkomst."""
	stap = cint(doc.stap)
	if any(b.rol == "beoordelaar" and not b.klaar_op for b in doc.beoordelaars if cint(b.stap) == stap):
		return
	# De stap is rond: ook de taken van wie ter kennisname meekeek gaan dicht.
	_sluit_taken(doc)
	niet = {x.bestand for x in doc.besluiten if cint(x.stap) == stap and x.besluit == "niet_akkoord"}
	gestopt = []
	for d in _open_documenten(doc):
		if d.bestand in niet:
			d.uitkomst = "niet_akkoord"
			d.gestopt_in_stap = stap
			_zet_versiestatus(d.bestand, d.versie, "concept", alleen_als="ter_beoordeling")
			gestopt.append(d)
	if gestopt:
		opmerkingen = "; ".join(
			f"{d.naam}: {x.opmerking}"
			for d in gestopt
			for x in doc.besluiten
			if cint(x.stap) == stap and x.bestand == d.bestand and x.besluit == "niet_akkoord" and x.opmerking
		)
		omschrijving = _("Herzien: {0}").format(", ".join(d.naam for d in gestopt))
		_taak(doc, doc.indiener, omschrijving + (f" — {opmerkingen}" if opmerkingen else ""))
	if _open_documenten(doc) and stap < cint(doc.aantal_stappen):
		doc.stap = stap + 1
		_start_stap(doc)
		return
	_sluit(doc)


def _sluit(doc) -> None:
	vrij = []
	for d in _open_documenten(doc):
		d.uitkomst = "vrijgegeven"
		_zet_versiestatus(d.bestand, d.versie, dossier.VRIJGEGEVEN, alleen_als="ter_beoordeling")
		vrij.append(d)
	doc.status = "afgerond"
	doc.afgerond_op = now_datetime()
	niet = [d for d in doc.documenten if d.uitkomst == "niet_akkoord"]
	if niet:
		onderwerp = _("Beoordeling afgerond: {0} vrijgegeven, {1} niet akkoord ({2})").format(len(vrij), len(niet), doc.titel)
	else:
		onderwerp = _("Beoordeling afgerond: alles vrijgegeven ({0})").format(doc.titel)
	_meld(doc, doc.indiener, onderwerp)


# --- intrekken ---------------------------------------------------------------------------------------


@frappe.whitelist(methods=["POST"])
def trek_in(naam: str, reden: str | None = None) -> dict:
	"""Trek een lopende beoordeling in (de indiener of een beheerder van de ruimte): de versies die nog in beoordeling
	zijn, worden weer `concept`, de open taken gaan dicht en de beoordelaars die al een taak hadden krijgen een melding."""
	doc = _laad(naam)
	_vereis_lopend(doc)
	if not _mag_intrekken(doc):
		weiger(
			_("Alleen de indiener of een beheerder van de ruimte kan intrekken"), "beoordeling_geen_recht", frappe.PermissionError
		)
	for d in _open_documenten(doc):
		d.uitkomst = "ingetrokken"
		_zet_versiestatus(d.bestand, d.versie, "concept", alleen_als="ter_beoordeling")
	doc.status = "ingetrokken"
	doc.afgerond_op = now_datetime()
	doc.reden = str(reden or "").strip() or None
	_sluit_taken(doc)
	doc.save(ignore_permissions=True)
	onderwerp = _("Beoordeling ingetrokken: {0}").format(doc.titel)
	for gebruiker in dict.fromkeys(b.gebruiker for b in doc.beoordelaars if cint(b.stap) <= cint(doc.stap)):
		_meld(doc, gebruiker, onderwerp, doc.reden or "")
	_meld(doc, doc.indiener, onderwerp, doc.reden or "")
	_log(doc)
	return beoordeling(doc.name)


# --- lezen -------------------------------------------------------------------------------------------


def _voortgang(doc) -> dict:
	rijen = [b for b in doc.beoordelaars if cint(b.stap) == cint(doc.stap) and b.rol == "beoordelaar"]
	return {"klaar": sum(1 for b in rijen if b.klaar_op), "totaal": len(rijen)}


def _verlopen(doc) -> bool:
	return doc.status == "lopend" and bool(doc.termijn) and getdate(doc.termijn) < getdate(today())


def _kort(doc) -> dict:
	rij = _mijn_rij(doc)
	return {
		"naam": doc.name,
		"ruimte": doc.ruimte,
		"titel": doc.titel,
		"indiener": doc.indiener,
		"indiener_naam": get_fullname(doc.indiener),
		"status": doc.status,
		"stap": cint(doc.stap),
		"aantal_stappen": cint(doc.aantal_stappen),
		"termijn": str(doc.termijn) if doc.termijn else None,
		"verlopen": _verlopen(doc),
		"voortgang": _voortgang(doc),
		"aantal_documenten": len(doc.documenten),
		"uitkomsten": {
			u: sum(1 for d in doc.documenten if d.uitkomst == u) for u in ("open", "vrijgegeven", "niet_akkoord", "ingetrokken")
		},
		"wacht_op_mij": bool(doc.status == "lopend" and rij and not rij.klaar_op),
		"aangemaakt": str(doc.creation),
		"gesloten": str(doc.afgerond_op) if doc.afgerond_op else None,
	}


@frappe.whitelist()
def lijst(ruimte: str, soort: str = "voor_mij") -> dict:
	"""De beoordelingen in een ruimte: `voor_mij` (wacht op mijn besluit in de lopende stap), `ingediend` (lopend,
	door mij ingediend) of `afgerond` (gesloten: afgerond of ingetrokken; voor een lid alle, anders waar ik bij was).
	Met de aantallen van de drie tabbladen."""
	if soort not in SOORTEN:
		frappe.throw(_("Onbekende soort: {0}").format(soort))
	gebruiker = frappe.session.user
	lid = mag(ruimte, "read")
	namen = frappe.get_all(
		DOCTYPE, filters={"ruimte": ruimte}, pluck="name", order_by="creation desc", limit_page_length=500, ignore_permissions=True
	)
	docs = [d for d in (frappe.get_doc(DOCTYPE, n) for n in namen) if lid or _mag_zien(d, gebruiker)]
	if not docs and not lid:
		frappe.throw(_("Geen toegang"), frappe.PermissionError)

	def betrokken(d) -> bool:
		return d.indiener == gebruiker or any(b.gebruiker == gebruiker for b in d.beoordelaars)

	def wacht_op_mij(d) -> bool:
		rij = _mijn_rij(d, gebruiker)
		return d.status == "lopend" and bool(rij) and not rij.klaar_op

	groepen = {
		"voor_mij": [d for d in docs if wacht_op_mij(d)],
		"ingediend": [d for d in docs if d.status == "lopend" and d.indiener == gebruiker],
		"afgerond": [d for d in docs if d.status != "lopend" and (lid or betrokken(d))],
	}
	return {
		"ruimte": ruimte,
		"soort": soort,
		"aantallen": {k: len(v) for k, v in groepen.items()},
		"beoordelingen": [_kort(d) for d in groepen[soort]],
	}


def aantal_voor_mij(ruimte: str, gebruiker: str | None = None) -> int:
	"""Hoeveel beoordelingen in deze ruimte op het besluit van de gebruiker wachten (voor de mapboom)."""
	return cint(
		frappe.db.sql(
			"""select count(distinct b.name) from `tabDossierbeoordeling` b join `tabDossierbeoordeling Beoordelaar` r
				on r.parent = b.name and r.parenttype = 'Dossierbeoordeling'
			where b.ruimte = %s and b.status = 'lopend' and r.stap = b.stap and r.gebruiker = %s and r.klaar_op is null""",
			(ruimte, gebruiker or frappe.session.user),
		)[0][0]
	)


@frappe.whitelist()
def beoordeling(naam: str) -> dict:
	"""Alles van één beoordeling: de documenten op hun vastgelegde versie (met of er intussen een nieuwere is), de
	stappen met beoordelaars en hun besluiten, en wat de gebruiker mag."""
	doc = _laad(naam)
	if not _mag_zien(doc):
		frappe.throw(_("Geen toegang"), frappe.PermissionError)
	rij = _mijn_rij(doc)
	besluiten = [
		{
			"stap": cint(x.stap),
			"gebruiker": x.gebruiker,
			"gebruiker_naam": get_fullname(x.gebruiker),
			"van_mij": x.gebruiker == frappe.session.user,
			"document": x.bestand,
			"besluit": x.besluit,
			"opmerking": x.opmerking,
			"bijlage": x.bijlage,
			"bijlage_naam": frappe.db.get_value("Opslagbestand", x.bijlage, "naam") if x.bijlage else None,
			"tijd": str(x.tijd) if x.tijd else None,
		}
		for x in doc.besluiten
	]
	documenten = []
	for d in doc.documenten:
		b = frappe.db.get_value("Opslagbestand", d.bestand, ["map", "huidige_versie", "verwijderd_op"], as_dict=True)
		documenten.append(
			{
				"bestand": d.bestand,
				"versie": cint(d.versie),
				"naam": d.naam,
				"map": b.map if b else None,
				"documentcode": d.documentcode,
				"revisie": d.revisie,
				"uitkomst": d.uitkomst,
				"gestopt_in_stap": cint(d.gestopt_in_stap) or None,
				"nieuwere_versie": bool(b) and cint(b.huidige_versie) > cint(d.versie),
				"verwijderd": not b or bool(b.verwijderd_op),
			}
		)
	stappen = [
		{
			"stap": n,
			"beoordelaars": [
				{
					"gebruiker": b.gebruiker,
					"naam": get_fullname(b.gebruiker),
					"rol": b.rol,
					"klaar_op": str(b.klaar_op) if b.klaar_op else None,
				}
				for b in doc.beoordelaars
				if cint(b.stap) == n
			],
		}
		for n in range(1, cint(doc.aantal_stappen) + 1)
	]
	return {
		**_kort(doc),
		"bericht": doc.bericht,
		"reden": doc.reden,
		"ruimte_naam": frappe.db.get_value("Ruimte", doc.ruimte, "naam"),
		"documenten": documenten,
		"stappen": stappen,
		"besluiten": besluiten,
		"mijn_rol": rij.rol if rij else None,
		"mag_besluiten": bool(doc.status == "lopend" and rij and not rij.klaar_op),
		"mag_intrekken": doc.status == "lopend" and _mag_intrekken(doc),
	}


@frappe.whitelist()
def kandidaten(ruimte: str) -> list[dict]:
	"""Wie in deze ruimte beoordelaar kan zijn (voor het scherm Aanbieden): de leden behalve gasten."""
	if not mag(ruimte, "read"):
		frappe.throw(_("Geen toegang"), frappe.PermissionError)
	leden = frappe.get_all(
		"Ruimtelid",
		filters={"parent": ruimte, "parenttype": "Ruimte", "rol": ("in", LEESROLLEN)},
		fields=["gebruiker", "rol"],
		order_by="idx asc",
		ignore_permissions=True,
	)
	return [
		{"gebruiker": lid.gebruiker, "naam": get_fullname(lid.gebruiker), "rol": lid.rol}
		for lid in leden
		if frappe.db.get_value("User", lid.gebruiker, "enabled")
	]


# --- vrijgeven alleen via een beoordeling ------------------------------------------------------------


def vereis_vrijgeven(rij, reden: str | None) -> None:
	"""Met `openaec_dossier.vrijgeven: beoordeling` zet niemand de status direct op `vrijgegeven`, behalve een
	beheerder van de ruimte met een reden (die als opmerking bij het bestand komt). Met `vrij` (standaard) mag het."""
	if dossier.instellingen()["vrijgeven"] != "beoordeling":
		return
	if not mag_ruimte_beheren(rij.ruimte):
		weiger(
			_("Vrijgeven gaat in dit project via een beoordeling"), "dossier_vrijgeven_via_beoordeling", frappe.PermissionError
		)
	reden = str(reden or "").strip()
	if not reden:
		weiger(_("Geef een reden om zonder beoordeling vrij te geven"), "dossier_vrijgeven_via_beoordeling")
	frappe.get_doc(
		{
			"doctype": "Comment",
			"comment_type": "Info",
			"reference_doctype": "Opslagbestand",
			"reference_name": rij.name,
			"content": _("Vrijgegeven zonder beoordeling: {0}").format(reden),
		}
	).insert(ignore_permissions=True)
