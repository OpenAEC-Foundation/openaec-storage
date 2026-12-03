"""Wat er veranderde tussen twee versies van een bestand.

Bij elke nieuwe versie rekent een achtergrondtaak de wijzigingen ten opzichte van de vorige versie uit en bewaart ze
bij de Bestandsversie (`wijzigingen`, JSON). Zo ziet Docs per versie wat er anders is, zonder iets te downloaden.
Twee willekeurige versies vergelijken kan ook (`api.vergelijk`); dat rekent de vergelijking dan meteen uit.

Hoe er vergeleken wordt, hangt af van het soort bestand:

- tekst (en alles wat als UTF-8 te lezen is): per regel, als blokken met een paar regels context;
- `.ifcx` (IFC5, JSON): per object (`path`), met de attributen die erbij kwamen, verdwenen of veranderden;
- `.ifc` (STEP): per object met een GlobalId (klasse en naam), gewijzigd als zijn regel anders is;
- `.xlsx`: per cel (blad!cel), oud en nieuw;
- `.docx`: per alinea, als tekst;
- de rest: alleen de grootte.

De uitkomst is altijd `{soort, telling: {toegevoegd, verwijderd, gewijzigd}, ...}`; per soort de details in `regels`
(tekst, docx) of `items` (ifcx, ifc, xlsx), afgekapt op `MAX_ITEMS` met `afgekapt: true`.
"""

import difflib
import io
import json
import re
import zipfile
from xml.etree import ElementTree

import frappe

# Grotere bestanden worden niet inhoudelijk vergeleken (alleen de grootte): dat kost te veel geheugen in een werker.
MAX_BYTES = 25 * 1024 * 1024
# Hoeveel regels of items de bewaarde vergelijking hoogstens bevat.
MAX_ITEMS = 500
CONTEXT = 2

TEKST_EXTENSIES = {
	"txt", "md", "csv", "tsv", "json", "xml", "html", "htm", "css", "js", "ts", "tsx", "jsx", "py", "rs", "toml",
	"yaml", "yml", "ini", "cfg", "sql", "tex", "bib", "svg", "log", "sh", "bat", "ps1", "dxf",
}  # fmt: skip


def extensie(naam: str | None) -> str:
	return (naam or "").rsplit(".", 1)[-1].lower() if "." in (naam or "") else ""


def vergelijk(naam: str, oud: bytes | None, nieuw: bytes | None) -> dict:
	"""De wijzigingen van `oud` naar `nieuw` (een eerste versie: `oud` is None). Gooit nooit: wat niet te lezen is,
	valt terug op de grootte."""
	oud = oud or b""
	nieuw = nieuw or b""
	if len(oud) > MAX_BYTES or len(nieuw) > MAX_BYTES:
		return _grootte(oud, nieuw, te_groot=True)
	ext = extensie(naam)
	for soort, functie in ((("ifcx",), _ifcx), (("ifc",), _ifc), (("xlsx", "xlsm"), _xlsx), (("docx",), _docx)):
		if ext in soort:
			try:
				return functie(oud, nieuw)
			except Exception:
				return _grootte(oud, nieuw)
	tekst_oud, tekst_nieuw = _als_tekst(oud), _als_tekst(nieuw)
	if tekst_oud is not None and tekst_nieuw is not None and (ext in TEKST_EXTENSIES or _lijkt_tekst(nieuw)):
		return _tekst(tekst_oud.splitlines(), tekst_nieuw.splitlines())
	return _grootte(oud, nieuw)


# --- terugval: grootte -------------------------------------------------------------------------------


def _grootte(oud: bytes, nieuw: bytes, te_groot: bool = False) -> dict:
	uit = {
		"soort": "binair",
		"telling": {"toegevoegd": 0, "verwijderd": 0, "gewijzigd": 0 if oud == nieuw else 1},
		"grootte_oud": len(oud),
		"grootte_nieuw": len(nieuw),
	}
	if te_groot:
		uit["te_groot"] = True
	return uit


# --- tekst -------------------------------------------------------------------------------------------


def _als_tekst(inhoud: bytes) -> str | None:
	if b"\x00" in inhoud[:8192]:
		return None
	try:
		return inhoud.decode("utf-8-sig")
	except UnicodeDecodeError:
		return None


def _lijkt_tekst(inhoud: bytes) -> bool:
	return bool(inhoud) and b"\x00" not in inhoud[:8192]


def _tekst(oud: list[str], nieuw: list[str], soort: str = "tekst") -> dict:
	"""Regelvergelijking als blokken: `regels` is een lijst `{soort: " "|"+"|"-", tekst, oud?, nieuw?}` met regelnummers,
	en een blok wordt gescheiden door `{soort: "..."}`."""
	matcher = difflib.SequenceMatcher(a=oud, b=nieuw, autojunk=False)
	toegevoegd = verwijderd = 0
	regels: list[dict] = []
	afgekapt = False
	for groep in matcher.get_grouped_opcodes(CONTEXT):
		if regels:
			regels.append({"soort": "..."})
		for code, a1, a2, b1, b2 in groep:
			if code == "equal":
				nieuwe = [{"soort": " ", "tekst": oud[i], "oud": i + 1, "nieuw": b1 + i - a1 + 1} for i in range(a1, a2)]
			else:
				verwijderd += a2 - a1
				toegevoegd += b2 - b1
				nieuwe = [{"soort": "-", "tekst": oud[i], "oud": i + 1} for i in range(a1, a2)]
				nieuwe += [{"soort": "+", "tekst": nieuw[i], "nieuw": i + 1} for i in range(b1, b2)]
			ruimte = MAX_ITEMS - len(regels)
			if len(nieuwe) > ruimte:
				nieuwe, afgekapt = nieuwe[: max(ruimte, 0)], True
			regels.extend(nieuwe)
	uit = {"soort": soort, "telling": {"toegevoegd": toegevoegd, "verwijderd": verwijderd, "gewijzigd": 0}, "regels": regels}
	if afgekapt:
		uit["afgekapt"] = True
	return uit


# --- objecten (ifcx, ifc, xlsx) ----------------------------------------------------------------------


def _objecten(oud: dict[str, dict], nieuw: dict[str, dict], soort: str, gelijk=None) -> dict:
	"""Vergelijk twee verzamelingen objecten op sleutel. Elk object is `{label?, klasse?, waarde}`; `waarde` bepaalt of
	het gewijzigd is (of `gelijk(a, b)`). Items: `{sleutel, wat: toegevoegd|verwijderd|gewijzigd, label?, klasse?, ...}`."""
	gelijk = gelijk or (lambda a, b: a["waarde"] == b["waarde"])
	items: list[dict] = []
	telling = {"toegevoegd": 0, "verwijderd": 0, "gewijzigd": 0}
	for sleutel in sorted(set(oud) | set(nieuw), key=_natuurlijk):
		a, b = oud.get(sleutel), nieuw.get(sleutel)
		if a is None:
			wat = "toegevoegd"
		elif b is None:
			wat = "verwijderd"
		elif not gelijk(a, b):
			wat = "gewijzigd"
		else:
			continue
		telling[wat] += 1
		if len(items) < MAX_ITEMS:
			bron = b if b is not None else a
			item = {"sleutel": sleutel, "wat": wat}
			for veld in ("label", "klasse"):
				if bron.get(veld):
					item[veld] = bron[veld]
			if wat == "gewijzigd" and "details" in bron:
				item.update(bron["details"](a, b))
			elif wat == "gewijzigd":
				item["oud"], item["nieuw"] = _kort(a["waarde"]), _kort(b["waarde"])
			items.append(item)
	uit = {"soort": soort, "telling": telling, "items": items}
	if sum(telling.values()) > len(items):
		uit["afgekapt"] = True
	return uit


def _natuurlijk(sleutel: str):
	return [int(d) if d.isdigit() else d.lower() for d in re.split(r"(\d+)", sleutel)]


def _kort(waarde, lengte: int = 200):
	if isinstance(waarde, (dict, list)):
		waarde = json.dumps(waarde, ensure_ascii=False, sort_keys=True)
	if isinstance(waarde, str) and len(waarde) > lengte:
		return waarde[: lengte - 1] + "…"
	return waarde


# --- ifcx (IFC5, JSON) -------------------------------------------------------------------------------


def _ifcx_objecten(inhoud: bytes) -> dict[str, dict]:
	"""Per `path` alle lagen samengevoegd: kinderen, overerving en attributen (de laatste laag wint)."""
	if not inhoud:
		return {}
	document = json.loads(inhoud.decode("utf-8-sig"))
	objecten: dict[str, dict] = {}
	for regel in document.get("data") or []:
		pad = regel.get("path")
		if not pad:
			continue
		obj = objecten.setdefault(pad, {"children": {}, "inherits": {}, "attributes": {}})
		for veld in obj:
			obj[veld].update(regel.get(veld) or {})
	uit = {}
	for pad, obj in objecten.items():
		attributen = obj["attributes"]
		label = _ifcx_naam(attributen)
		klasse = (attributen.get("bsi::ifc::class") or {}).get("code") if isinstance(attributen.get("bsi::ifc::class"), dict) else None
		uit[pad] = {"label": label, "klasse": klasse, "waarde": obj, "details": _ifcx_details}
	return uit


def _ifcx_naam(attributen: dict) -> str | None:
	for sleutel in ("bsi::ifc::prop::Name", "bsi::ifc::prop::name", "name", "naam"):
		waarde = attributen.get(sleutel)
		if isinstance(waarde, str) and waarde:
			return waarde
	return None


def _ifcx_details(a: dict, b: dict) -> dict:
	"""Welke attributen (en kinderen) erbij kwamen, verdwenen of anders werden."""
	veranderd = []
	for veld in ("attributes", "children", "inherits"):
		oud, nieuw = a["waarde"][veld], b["waarde"][veld]
		for sleutel in sorted(set(oud) | set(nieuw)):
			if oud.get(sleutel) != nieuw.get(sleutel):
				veranderd.append(
					{"veld": sleutel if veld == "attributes" else f"{veld}:{sleutel}", "oud": _kort(oud.get(sleutel)), "nieuw": _kort(nieuw.get(sleutel))}
				)
				if len(veranderd) >= 20:
					return {"velden": veranderd, "meer_velden": True}
	return {"velden": veranderd}


def _ifcx(oud: bytes, nieuw: bytes) -> dict:
	return _objecten(_ifcx_objecten(oud), _ifcx_objecten(nieuw), "ifcx")


# --- ifc (STEP) --------------------------------------------------------------------------------------

_STEP_REGEL = re.compile(r"#\d+\s*=\s*(IFC[A-Z0-9_]+)\s*\((.*)\)\s*;\s*$", re.S)
_STRING = re.compile(r"'((?:[^']|'')*)'")
_VERWIJZING = re.compile(r"#\d+")


def _ifc_objecten(inhoud: bytes) -> dict[str, dict]:
	"""Objecten met een GlobalId (het eerste attribuut): klasse, naam (het derde) en de regel zonder #-nummers, want
	die nummert een exporteur bij elke keer opslaan opnieuw."""
	uit: dict[str, dict] = {}
	if not inhoud:
		return uit
	tekst = inhoud.decode("utf-8", errors="replace")
	for ruw in re.split(r";[ \t]*\r?\n", tekst):
		ruw = ruw.strip()
		if not ruw.startswith("#"):
			continue
		m = _STEP_REGEL.match(ruw + ";")
		if not m:
			continue
		klasse, argumenten = m.group(1), m.group(2)
		strings = _STRING.findall(argumenten)
		if not strings or len(strings[0]) != 22 or not argumenten.lstrip().startswith("'"):
			continue
		naam = _ifc_naam(argumenten)
		uit[strings[0]] = {"klasse": klasse, "label": naam, "waarde": _VERWIJZING.sub("#", argumenten)}
	return uit


def _ifc_naam(argumenten: str) -> str | None:
	"""Het derde attribuut (Name) als het een string is."""
	delen, diepte, huidig, in_string = [], 0, [], False
	for teken in argumenten:
		if teken == "'":
			in_string = not in_string
		elif not in_string and teken == "(":
			diepte += 1
		elif not in_string and teken == ")":
			diepte -= 1
		elif not in_string and diepte == 0 and teken == ",":
			delen.append("".join(huidig).strip())
			huidig = []
			if len(delen) > 2:
				break
			continue
		huidig.append(teken)
	if len(delen) < 3:
		delen.append("".join(huidig).strip())
	if len(delen) > 2 and delen[2].startswith("'") and delen[2].endswith("'") and len(delen[2]) > 2:
		return delen[2][1:-1].replace("''", "'")
	return None


def _ifc(oud: bytes, nieuw: bytes) -> dict:
	return _objecten(_ifc_objecten(oud), _ifc_objecten(nieuw), "ifc")


# --- xlsx --------------------------------------------------------------------------------------------


def _xlsx_cellen(inhoud: bytes) -> dict[str, dict]:
	if not inhoud:
		return {}
	from openpyxl import load_workbook

	boek = load_workbook(io.BytesIO(inhoud), read_only=True, data_only=False)
	uit: dict[str, dict] = {}
	try:
		for blad in boek.worksheets:
			for rij in blad.iter_rows():
				for cel in rij:
					waarde = getattr(cel, "value", None)
					if waarde is None or waarde == "":
						continue
					coordinaat = getattr(cel, "coordinate", None)
					if coordinaat:
						uit[f"{blad.title}!{coordinaat}"] = {"waarde": waarde if isinstance(waarde, (int, float, str, bool)) else str(waarde)}
	finally:
		boek.close()
	return uit


def _xlsx(oud: bytes, nieuw: bytes) -> dict:
	return _objecten(_xlsx_cellen(oud), _xlsx_cellen(nieuw), "xlsx")


# --- docx --------------------------------------------------------------------------------------------

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _docx_alineas(inhoud: bytes) -> list[str]:
	if not inhoud:
		return []
	with zipfile.ZipFile(io.BytesIO(inhoud)) as archief:
		xml = archief.read("word/document.xml")
	wortel = ElementTree.fromstring(xml)
	alineas = []
	for alinea in wortel.iter(f"{_W}p"):
		tekst = "".join(t.text or "" for t in alinea.iter(f"{_W}t"))
		if tekst.strip():
			alineas.append(tekst)
	return alineas


def _docx(oud: bytes, nieuw: bytes) -> dict:
	return _tekst(_docx_alineas(oud), _docx_alineas(nieuw), soort="docx")


def telling(wijzigingen: str | dict | None) -> dict | None:
	"""De korte samenvatting van een bewaarde vergelijking (voor de versielijst): soort en telling."""
	if not wijzigingen:
		return None
	if isinstance(wijzigingen, str):
		try:
			wijzigingen = json.loads(wijzigingen)
		except ValueError:
			return None
	uit = {"soort": wijzigingen.get("soort"), **(wijzigingen.get("telling") or {})}
	if wijzigingen.get("soort") == "binair":
		uit["grootte_oud"], uit["grootte_nieuw"] = wijzigingen.get("grootte_oud"), wijzigingen.get("grootte_nieuw")
	return uit


# --- vastleggen bij een nieuwe versie ----------------------------------------------------------------


def bij_nieuwe_versie(doc, method=None) -> None:
	"""doc_event (after_insert van Bestandsversie): reken de wijzigingen op de achtergrond uit, na de commit. In de
	tests niet: daar roept een test `bereken` zelf aan, en een werker naast de test zou rijen vasthouden."""
	if frappe.flags.in_test:
		return
	frappe.enqueue(
		"openaec_storage.wijzigingen.bereken",
		queue="short",
		timeout=300,
		enqueue_after_commit=True,
		versie=doc.name,
	)


def _inhoud(sleutels: list[str | None]) -> list[bytes | None]:
	from openaec_storage import s3

	echte = [s for s in sleutels if s]
	gelezen = dict(zip(echte, s3.lees_veel(echte), strict=True))
	uit = []
	for sleutel in sleutels:
		waarde = gelezen.get(sleutel) if sleutel else None
		if isinstance(waarde, Exception):
			raise waarde
		uit.append(waarde)
	return uit


def _te_groot(*groottes) -> bool:
	return any((g or 0) > MAX_BYTES for g in groottes)


def bereken(versie: str) -> dict | None:
	"""Reken de wijzigingen van één Bestandsversie uit ten opzichte van de vorige versie van hetzelfde bestand en bewaar
	ze. Een eerste versie telt alles als toegevoegd."""
	doc = frappe.db.get_value(
		"Bestandsversie", versie, ["name", "bestand", "volgnummer", "s3_sleutel", "grootte"], as_dict=True
	)
	if not doc:
		return None
	vorige = frappe.db.get_value(
		"Bestandsversie",
		{"bestand": doc.bestand, "volgnummer": ("<", doc.volgnummer)},
		["s3_sleutel", "grootte"],
		order_by="volgnummer desc",
		as_dict=True,
	)
	naam = frappe.db.get_value("Opslagbestand", doc.bestand, "naam")
	uitkomst = tussen(naam, vorige, doc)
	frappe.db.set_value("Bestandsversie", doc.name, "wijzigingen", json.dumps(uitkomst, ensure_ascii=False), update_modified=False)
	return uitkomst


def tussen(naam: str, oud: dict | None, nieuw: dict) -> dict:
	"""De vergelijking van twee versies (`{s3_sleutel, grootte}`); zonder de inhoud te lezen als een te groot is."""
	if _te_groot(nieuw.get("grootte"), (oud or {}).get("grootte")):
		return {
			"soort": "binair",
			"telling": {"toegevoegd": 0, "verwijderd": 0, "gewijzigd": 1},
			"grootte_oud": (oud or {}).get("grootte") or 0,
			"grootte_nieuw": nieuw.get("grootte") or 0,
			"te_groot": True,
		}
	inhoud_oud, inhoud_nieuw = _inhoud([(oud or {}).get("s3_sleutel"), nieuw.get("s3_sleutel")])
	return vergelijk(naam, inhoud_oud, inhoud_nieuw)


def vul_aan(aantal: int = 5000) -> int:
	"""Bestaande bestanden: reken voor de huidige versie van elk bestand de wijzigingen uit als die er nog niet zijn
	(achtergrondtaak na de migratie). Geeft het aantal uitgerekende versies."""
	rijen = frappe.db.sql(
		"""select v.name from `tabBestandsversie` v join `tabOpslagbestand` b on b.name = v.bestand
		where v.volgnummer = b.huidige_versie and ifnull(v.wijzigingen, '') = '' and b.verwijderd_op is null
		limit %s""",
		(int(aantal),),
	)
	klaar = 0
	for (naam,) in rijen:
		try:
			bereken(naam)
			klaar += 1
		except Exception:
			frappe.log_error(title="Wijzigingen uitrekenen mislukt", message=naam)
		frappe.db.commit()
	return klaar
