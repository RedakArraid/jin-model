"""Stable, consumer-oriented JSON view of the verbose core extraction."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import re
from typing import Any
import unicodedata

from jin_runtime import __version__
from jin_runtime.delivery_addresses import clean_delivery_address
from jin_runtime.output_quality import _find_purchase_order


ADDRESS_FIELDS = (
    "building", "building_number", "residence", "entrance", "floor", "unit",
    "house_number", "house_number_suffix", "street_type", "street_name", "street",
    "lieu_dit", "industrial_zone", "business_park", "address_complement",
    "po_box", "postal_box", "tsa", "cs", "postal_routing_code", "postal_code",
    "city", "cedex", "cedex_number", "district", "insee_code", "department",
    "region", "country", "country_code", "latitude", "longitude",
)
CONTACT_FIELDS = ("name", "firstname", "lastname", "department", "email", "phone", "fax")
PARTY_ROLES = (
    "buyer", "supplier", "sold_to", "bill_to", "ship_to", "deliver_to",
    "invoice_to", "payer", "end_customer", "consignee", "ship_from",
)
REFERENCE_FIELDS = (
    "material_number", "article_number", "supplier_material_number",
    "material_reference_source_prefix",
    "manufacturer_part_number", "customer_material_number", "sku", "ean", "gtin",
    "customer_order_number", "quote_number", "quote_numbers",
    "derogation_number", "derogation_numbers",
)


def _name_key(value: Any) -> str:
    text = "".join(
        char for char in unicodedata.normalize("NFKD", str(value or ""))
        if not unicodedata.combining(char)
    ).upper()
    return re.sub(r"[^A-Z0-9]+", "", text)


def _deduplicate_ocr_tokens(value: Any) -> str | None:
    text = re.sub(r"\s+", " ", str(value or "").replace("\ufffd", "")).strip(" ,;|")
    if not text:
        return None
    tokens = text.split()
    cleaned: list[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        token_key = _name_key(token)
        if (
            index + 1 < len(tokens)
            and token_key
            and token_key == _name_key(tokens[index + 1])
        ):
            cleaned.append(token)
            index += 2
            continue
        if token == "-" and cleaned and cleaned[-1] == "-":
            index += 1
            continue
        cleaned.append(token)
        index += 1
    return " ".join(cleaned).strip(" ,;|") or None


def _clean_party_name(value: Any) -> str | None:
    original = str(value or "").strip()
    if (
        not original
        or original.startswith("__")
        or re.match(r"^[:;]\s*", original)
        or re.match(r"^[.\-_*]{3,}", original)
        or re.match(r"^\+\s*\d+\b", original)
    ):
        return None
    normalized_heading = _name_key(original)
    if re.fullmatch(
        r"(?:BONDE)?COMMANDE(?:FOURNISSEUR|CLIENT)?|PURCHASEORDER|ORDER",
        normalized_heading,
    ):
        return None
    # Remove explicit billing prose before validating the party itself.  The
    # remainder may still contain the first street on the same PDF baseline;
    # that suffix is handled immediately below.
    original = re.sub(
        r"^\s*(?:MERCI\s+DE\s+)?(?:FACTURER\s+\S+\s+)?L.?ADRESSE\s+SUIVANTE\s*[:=]?\s*",
        "",
        original,
        flags=re.I,
    )
    # A narrow header column is often concatenated with the adjacent phone
    # column (and sometimes with the next party after a table separator).  The
    # mojibake-tolerant spelling also covers ``TÃ©l:`` without depending on the
    # OCR encoding used by the source PDF.
    original = re.split(
        r"\s+T[^\s:]{0,5}L(?:[^\s:]*)?\s*:",
        original,
        maxsplit=1,
        flags=re.I,
    )[0].strip(" ,;|:-")
    # ``Commandé par le dépôt`` values sometimes include the branch phone on
    # the same line (``ABBEVILLE / 03 22 24 81 17``).  Keep the branch name;
    # the phone remains available in the dedicated contact field.
    original = re.sub(
        r"\s*/\s*0\d(?:[ .-]?\d{2}){4}\s*$",
        "",
        original,
    ).strip(" ,;|:-")
    text = _deduplicate_ocr_tokens(original.replace("_", " "))
    if not text or len(text) > 120 or not any(char.isalpha() for char in text):
        return None
    party_then_numbered_street = re.match(
        r"^(?P<company>.+?)\s+\d{1,5}(?:\s*(?:BIS|TER|QUATER|[A-Z]))?\s+"
        r"(?:RUE|AVENUE|AV\.?|ROUTE|RTE\.?|BOULEVARD|BD\.?|CHEMIN|IMPASSE|QUAI|ALLEE|PLACE)\b.*$",
        text,
        flags=re.I,
    )
    if party_then_numbered_street:
        text = party_then_numbered_street.group("company").strip(" ,;|:-")
    # Adjacent PDF columns can append the first street line to the legal
    # company name (for example ``REXEL France 1ERE AVENUE``).  Preserve the
    # company prefix when the suffix is unambiguously a thoroughfare.
    company_then_street = re.match(
        r"^(?P<company>.+?\b(?:FRANCE|SASU?|SARL|EURL|HOLDING|GROUPE))\s+"
        r"(?:\d+(?:ER|E|ERE|EME)?\s+)?"
        r"(?:RUE|AVENUE|AV|ROUTE|RTE|BOULEVARD|BD|CHEMIN|IMPASSE|QUAI|ALLEE)\b.*$",
        text,
        flags=re.I,
    )
    if company_then_street:
        text = company_then_street.group("company").strip()
    folded = " ".join(
        "".join(
            char for char in unicodedata.normalize("NFKD", text)
            if not unicodedata.combining(char)
        ).upper().split()
    )
    compact = _name_key(text)
    if (
        folded in {
            "SA", "SAS", "SASU", "SARL", "EURL", "COMMANDE", "FOURNISSEUR",
            "FRANCE", "BELGIQUE", "SUISSE", "ESPAGNE", "ITALIE",
        }
        or len(compact) < 2
        or re.fullmatch(r"\d+\s+DE\s+\d+", folded)
        or re.match(r"^N(?:\s*[°º]|O|UMERO)?\s*\d*\s*[-:]", text, flags=re.I)
        or re.match(r"^(?:A\s+LIVRER|ADRESSE|LIEU)\b", folded)
        or " N DOSSIER " in f" {folded} "
        or "NDOSSIER" in compact
        or re.fullmatch(r"N\d{5,}", compact)
        or compact.startswith("PXUNITMONTANT")
        or compact.startswith("COMMANDEMAIL")
        or compact in {"COMMANDEN", "COMMANDENO", "NUMEROCOMMANDE"}
        or compact.startswith("DEEE")
        or "CONTRIBUTIONREP" in compact
        or "FORCEDESINDEPENDANTS" in compact
        or "LIVRAISONSOUHAITEE" in compact
        or compact.startswith("ACCUSEDERECEPTION")
        or compact.startswith("ENVOYEEPARMAIL")
        or compact.startswith("IMPERATIFA")
        or compact.startswith("REFERENCEANOUSRAPPELER")
        or (compact.startswith("REFERENCE") and "NCOMPTE" in compact)
        or folded.startswith(("RETOURNER ", "FOURNISSEUR "))
        or folded.startswith(("TEL ", "TEL:", "TELEPHONE ", "FAX ", "FAX:"))
        or folded.startswith("SIEGE SOCIAL ")
        or compact.startswith("PORTACHAT")
        or "FRAISDEPORT" in compact
        or compact.startswith("DATEPIECEFOURN")
        or compact.startswith("PIECEFOURNNO")
        or compact.startswith("EXEMPLAIREACHAT")
        or re.match(r"^B\.?\s*P\.?\s*\d+.*\bZ\.?\s*I\.?\b", folded)
        or sum(
            marker in compact
            for marker in ("CARRELAG", "SALLEDEBAIN", "CUISINES", "CHAUFFAGE", "CLIMATISATION")
        ) >= 3
        or (
            re.match(r"^\d{1,2}\s*H\s*\d{0,2}\b", folded)
            and re.search(r"\bRDV\b", folded)
        )
        or compact.startswith("DACTIVITESDE")
        or compact.startswith("CONTRATCADRE")
        or compact in {"DATENUMERO", "NUMERODATE"}
        or folded.startswith((
            "AVANT LE ", "AVANT LA ", "PAR COURRIER ", "COURRIER :",
        ))
        or compact.startswith("CLAPETANTIRETOUR")
        or re.match(r"^CLIENT\s+N(?:[Â°ÂºO]|UMERO)?\s*\d+", text, flags=re.I)
        or re.match(r"^[A-Z]{1,4}\.\.\.\s+", text, flags=re.I)
        or folded.startswith(("POIDS TOTAL", "TOTAL POIDS", "DOCUMENT CREE LE"))
        or " CAPITAL DE " in f" {folded} "
        or re.fullmatch(r"B\.?\s*P\.?\s*\d+", text, flags=re.I)
        or re.search(r"\b(?:B\.?\s*P\.?|CS|TSA)\s*\d{3,}\b", text, flags=re.I)
        or " SIRET" in f" {folded}"
        or (
            re.match(r"^\d", folded)
            and re.search(r"\b(?:PCE|PCS|PIECE|QUANTITE|QTE)\b", folded)
        )
        or re.match(r"^\d{6,}\s+", folded)
        or re.match(r"^\d{1,2}/\d{1,2}/\d{2,4}\s+", folded)
        or re.match(r"^\d{3,}[A-Z]?\s+(?:PARC|ZONE|ZAC|ZAE|ZA|ZI)\b", folded)
        or (
            re.match(r"^\d{3,}\b", folded)
            and " BON " in f" {folded} "
            and " REF " in f" {folded} "
        )
        or re.match(
            r"^\d+[A-Z]?\s*[,.-]?\s*(?:RUE|AVENUE|AV|ROUTE|RTE|BOULEVARD|BD|CHEMIN|IMPASSE|QUAI|ALLEE)\b",
            folded,
        )
        or any(marker in folded for marker in (
            " AU CAPITAL ", " RCS ", " N TVA ", " TVA ",
            " FAX ", " PAGE ", " CONDITIONS GENERALES ",
        ))
    ):
        return None
    return text


def _clean_contact_name(value: Any) -> str | None:
    from_table = "|" in str(value or "")
    text = _deduplicate_ocr_tokens(value)
    if not text:
        return None
    if from_table:
        text = text.split("|", 1)[0].strip()
    text = re.sub(r"^[A-Z]{1,4}\.\.\.\s*", "", text, flags=re.I)
    text = re.split(
        r"\s+(?:FAX|T[ÉE]L(?:[ÉE]PHONE)?|PAGE|E-?MAIL|PRIX(?:\s+HT)?|"
        r"MONTANT|QUANTIT[ÉE]|QTE)\s*[:/]?",
        text,
        maxsplit=1,
        flags=re.I,
    )[0].strip(" ,;|:-")
    text = re.sub(r"^(?:CONTACT|ACHETEUR|SUIVI\s+PAR)\s*:\s*", "", text, flags=re.I)
    text = re.sub(r"(?:\s+FRANCE)+$", "", text, flags=re.I).strip()
    if from_table:
        text = re.sub(r"\s+\d{1,2}$", "", text).strip()
    if (
        not text
        or len(text) > 80
        or _name_key(text) in {"RETOURA", "RETOUR", "CONTACT", "TEL", "FAX", "EMAIL", "TELECOPIE"}
        or re.fullmatch(
            r"PAGE\s*:?\s*\d+(?:\s*(?:/|DE)\s*\d+)?",
            text,
            flags=re.I,
        )
        or re.fullmatch(r"\d+\s+DE\s+\d+", text, flags=re.I)
        or re.fullmatch(r"ACHAT\s+\S+", text, flags=re.I)
        or any(marker in _name_key(text) for marker in (
            "CONTRIBUTIONREP", "ECOTAXE", "ECOCONTRIBUTION",
            "DATELIVRAISONSOUHAIT", "CONDITIONSFRANCO",
            "PORTACHAT", "FRAISDEPORT",
        ))
        or _name_key(text).startswith("DEEE")
    ):
        return None
    return text


def _clean_department(value: Any) -> str | None:
    """Keep short organisational labels, reject OCR prose and role captions."""
    text = _clean_party_name(value)
    if not text:
        return None
    text = re.split(
        r"\s*/\s*(?=(?:DEVISE|CURRENCY|MONNAIE|TYPE\s+LIVRAISON|MODE\s+LIVRAISON)\b)",
        text,
        maxsplit=1,
        flags=re.I,
    )[0].strip(" /|,;-")
    if not text:
        return None
    key = _name_key(text)
    if (
        len(text.split()) > 10
        or (text.count("/") >= 2 and len(re.sub(r"\D", "", text)) >= 10)
        or key.startswith(("AFACTURER", "ALIVRER", "ADRESSEDELIVRAISON"))
        or "AFACTURER" in key
        or "ALIVRER" in key
        or any(marker in key for marker in (
            "CATALOGUE", "PLANDEVENTE", "PROCHAINSMOIS",
            "CONDITIONSGENERALES", "MODEDEXPEDITION",
        ))
    ):
        return None
    return text


def _clean_phone(value: Any) -> str | None:
    text = _deduplicate_ocr_tokens(value)
    if not text:
        return None
    digits = re.sub(r"\D", "", text)
    if digits and len(set(digits)) == 1:
        return None
    international = text.lstrip().startswith("+") or digits.startswith("00")
    if international:
        if not 10 <= len(digits) <= 15:
            return None
    elif not (len(digits) == 10 and digits.startswith("0")):
        # Long bare identifiers are commonly SIREN/SIRET/VAT fragments, not
        # telephone numbers. A French national number must contain all ten
        # digits; international numbers must carry + or 00.
        return None
    return text


def _same_party(left: Any, right: Any) -> bool:
    left_key, right_key = _name_key(left), _name_key(right)
    if not left_key or not right_key:
        return False
    if min(len(left_key), len(right_key)) >= 6 and (
        left_key in right_key or right_key in left_key
    ):
        return True
    if min(left_key, right_key, key=len) in {"ELM", "BOSCH"} and (
        left_key in right_key or right_key in left_key
    ):
        return True
    left_words = {
        _name_key(word) for word in str(left or "").split()
        if len(_name_key(word)) >= 4
    }
    right_words = {
        _name_key(word) for word in str(right or "").split()
        if len(_name_key(word)) >= 4
    }
    return bool(left_words & right_words and {"LEBLANC", "BOSCH"} & left_words & right_words)


def clean_output_schema(version: str = "v3") -> dict[str, Any]:
    """Return a published JSON Schema for the clean extraction contract.

    V3 is the current contract. V2 remains readable through its versioned
    endpoint, but new extractions must never publish its duplicated address
    projections (``parties.*.address`` and ``delivery_address``).
    """
    normalized = str(version or "v3").strip().lower().removeprefix(
        "jin-clean-extraction-"
    )
    if normalized not in {"v2", "v3"}:
        raise ValueError(f"Unsupported clean extraction schema: {version}")
    path = Path(__file__).with_name("schemas") / f"jin-clean-extraction-{normalized}.schema.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _compact(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: item for key, child in value.items()
                if (item := _compact(child)) not in (None, "", [], {})}
    if isinstance(value, list):
        return [item for child in value if (item := _compact(child)) not in (None, "", [], {})]
    return value


def _normalize_extracted_spacing(value: Any) -> Any:
    """Publish single-spaced business values without rewriting source evidence.

    This only folds horizontal whitespace that already exists; it never inserts
    spaces around punctuation or removes meaningful single spaces in identifiers.
    Line breaks remain structural (notably multiline postal labels). Raw/source
    values and evidence, including multiline PDF text, stay verbatim.
    """
    if isinstance(value, str):
        return re.sub(r"[^\S\r\n]+", " ", value).strip()
    if isinstance(value, list):
        return [_normalize_extracted_spacing(item) for item in value]
    if isinstance(value, dict):
        return {
            key: copy.deepcopy(child) if (
                key == "evidence" or key.endswith("_evidence")
                or key.startswith(("raw_", "source_"))
                or key in {"id", "selected_address_id", "filename", "url", "uri"}
            ) else _normalize_extracted_spacing(child)
            for key, child in value.items()
        }
    return value


def _value(field: Any) -> Any:
    return field.get("value") if isinstance(field, dict) else field


def _first(*values: Any) -> Any:
    return next((value for value in values if value is not None), None)


def _first_field(*fields: Any) -> Any:
    """Select the first field carrying a business value, not metadata alone."""

    return next(
        (field for field in fields if _value(field) not in (None, "")),
        None,
    )


def _evidence(field: Any) -> dict[str, Any]:
    if not isinstance(field, dict):
        return {}
    evidence = field.get("evidence") or {}
    return _compact({
        "page": evidence.get("page"), "bbox": evidence.get("bbox"),
        "source_text": evidence.get("source_text"),
        "method": evidence.get("extraction_method"),
    })


def _field(field: Any) -> dict[str, Any] | None:
    original = _value(field)
    value = _normalize_extracted_spacing(original)
    if value in (None, ""):
        return None
    if not isinstance(field, dict):
        return _compact({"value": value, "raw_value": original if original != value else None})
    raw = _first(field.get("raw_value"), original)
    return _compact({
        "value": value,
        "site": field.get("site"),
        "raw_value": raw if raw != value else None,
        "confidence": _first(field.get("final_confidence"), field.get("confidence")),
        "status": field.get("validation_status"),
        "warnings": field.get("warnings"),
        "evidence": _evidence(field),
    })


def _contact(source: dict[str, Any]) -> dict[str, Any]:
    nested = source.get("contact") if isinstance(source.get("contact"), dict) else {}
    # Top-level phone/email values are role-level extractions. They are more
    # reliable than a nested contact assembled from the neighboring PDF column
    # (a frequent C.C.L. layout failure).
    return _compact({
        "name": _clean_contact_name(nested.get("name")),
        "firstname": _clean_contact_name(nested.get("firstname")),
        "lastname": _clean_contact_name(nested.get("lastname")),
        "department": _clean_department(nested.get("department") or source.get("department")),
        "email": source.get("email") or nested.get("email"),
        "phone": _clean_phone(source.get("phone") or nested.get("phone")),
        "fax": _clean_phone(source.get("fax") or nested.get("fax")),
    })


def _address_components(source: dict[str, Any]) -> dict[str, Any]:
    nested = source.get("address") if isinstance(source.get("address"), dict) else source
    components = {
        key: _deduplicate_ocr_tokens(nested.get(key))
        if isinstance(nested.get(key), str) else nested.get(key)
        for key in ADDRESS_FIELDS
    }
    if components.get("department"):
        components["department"] = _clean_department(components["department"])
    city = components.get("city")
    postal_code = components.get("postal_code")
    # Defensive contract repair for older/core payloads where a routing number
    # was stored as postal code and the true postal code was prefixed to city.
    if city and postal_code:
        shifted = re.match(r"^\s*(\d{5})\s+(.+)$", str(city))
        if shifted and re.fullmatch(r"\d{5}", str(postal_code)):
            components.setdefault("postal_routing_code", str(postal_code))
            components["postal_code"] = shifted.group(1)
            components["city"] = shifted.group(2).strip()
            city = components["city"]
            postal_code = components["postal_code"]
    if city and postal_code:
        city = re.sub(
            rf"^\s*{re.escape(str(postal_code))}\s+",
            "",
            str(city),
            flags=re.I,
        ).strip()
        components["city"] = city or None
    return _compact(components)


def _clean_party_code(value: Any) -> Any:
    """Apply a numeric OCR mask only to a labelled alphanumeric party code."""
    raw = "".join(str(value or "").upper().split())
    if not raw or not re.fullmatch(r"[A-Z0-9]{5,16}", raw):
        return value
    translations = str.maketrans({"O": "0", "I": "1", "L": "1", "Z": "2", "S": "5", "B": "8"})
    candidates: list[tuple[int, str]] = []
    for split in range(2, len(raw) - 2):
        prefix, suffix = raw[:split], raw[split:]
        if (
            re.fullmatch(r"[A-Z]{2,8}", prefix)
            and re.fullmatch(r"[0-9OILZSB]{3,12}", suffix)
            and re.fullmatch(r"\d{3,12}", suffix.translate(translations))
        ):
            candidates.append((split, prefix + suffix.translate(translations)))
    return max(candidates, key=lambda item: item[0])[1] if candidates else value


def _valid_luhn_identifier(value: str) -> bool:
    if not value.isdigit():
        return False
    total = 0
    parity = len(value) % 2
    for index, char in enumerate(value):
        digit = int(char)
        if index % 2 == parity:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return total % 10 == 0


def _party_registration_identifiers(source: dict[str, Any]) -> dict[str, str]:
    """Publish checksum-valid SIREN/SIRET as first-class clean fields."""
    raw_candidates = (
        source.get("siret"),
        source.get("company_registration_number"),
        source.get("siren"),
    )
    for raw in raw_candidates:
        number = re.sub(r"\D", "", str(raw or ""))
        if len(number) == 14:
            siren = number[:9]
            if _valid_luhn_identifier(number) and _valid_luhn_identifier(siren):
                return {"siren": siren, "siret": number}
        elif len(number) == 9 and _valid_luhn_identifier(number):
            return {"siren": number}
    return {}


def _party(source: dict[str, Any]) -> dict[str, Any]:
    raw_name = source.get("name")
    name = _clean_party_name(raw_name)
    legal_name = _clean_party_name(source.get("legal_name"))
    contact = _contact(source)
    if not name and re.match(r"^[.\-_*]{3,}", str(raw_name or "").strip()):
        recovered_contact = _clean_contact_name(
            re.sub(r"^[.\-_*\s]+", "", str(raw_name or ""))
        )
        if recovered_contact:
            contact.setdefault("name", recovered_contact)
    if contact.get("name") and any(
        _same_party(contact["name"], party_name)
        for party_name in (name, legal_name)
        if party_name
    ):
        contact.pop("name", None)
    return _compact({
        "id": source.get("id"), "code": _clean_party_code(source.get("code")),
        "customer_agency_code": source.get("customer_agency_code"),
        "name": name, "legal_name": legal_name,
        "department": _clean_department(source.get("department")), "contact": contact,
        "address": _address_components(source),
        "vat_number": source.get("vat_number"),
        "company_registration_number": source.get("company_registration_number"),
        **_party_registration_identifiers(source),
    })


def _party_display_name(source: dict[str, Any] | None) -> str | None:
    if not isinstance(source, dict):
        return None
    return _clean_party_name(source.get("legal_name")) or _clean_party_name(source.get("name"))


def _source_text(payload: dict[str, Any]) -> str:
    return "\n".join(
        str(page.get("text") or "")
        for page in payload.get("pages") or []
        if isinstance(page, dict)
    )


def _contact_source_text(payload: dict[str, Any]) -> str:
    """Keep compartment boundaries when a person shares a row with another party.

    Page text merges columns. Proven separate blocks must take precedence for
    contact labels, otherwise a supplier phone can become the buyer's phone.
    Preserve the remaining source for email/name corroboration and fallbacks.
    """
    blocks = payload.get("blocks") or []
    output = []
    for page in payload.get("pages") or []:
        if not isinstance(page, dict):
            continue
        for line in str(page.get("text") or "").splitlines():
            replacements = []
            for block in blocks:
                if not isinstance(block, dict) or not (block.get("metadata") or {}).get("compartmentalized"):
                    continue
                if (block.get("source") or {}).get("page") != page.get("page"):
                    continue
                text = str(block.get("text") or "").strip()
                if re.match(r"^(?:SUIVI\s+PAR|ACHETEUR|CONTACT|CORRESPONDANT|DEMANDEUR)\s*:", text, re.I) and line.strip().startswith(text + " "):
                    replacements.append(text)
            output.append(max(replacements, key=len) if replacements else line)
    return "\n".join(output)


def _source_tel_fax_pairs(source: str) -> list[tuple[str, str]]:
    """Return phone/fax pairs explicitly printed on the same source line."""
    phone = r"0[1-9](?:[ .-]?\d{2}){4}"
    pairs: list[tuple[str, str]] = []
    for raw_line in source.splitlines():
        line = "".join(
            char for char in unicodedata.normalize("NFKD", raw_line)
            if not unicodedata.combining(char)
        )
        match = re.search(
            rf"\bTEL(?:EPHONE)?\.?\s*[:=]?\s*(?P<phone>{phone})"
            rf"[^\n]{{0,80}}?\bFAX\s*[:=]?\s*(?P<fax>{phone})",
            line,
            flags=re.I,
        )
        if not match:
            continue
        clean_phone = _clean_phone(match.group("phone"))
        clean_fax = _clean_phone(match.group("fax"))
        if clean_phone and clean_fax:
            pairs.append((clean_phone, clean_fax))
    return pairs


def _source_header_parties(payload: dict[str, Any]) -> tuple[str | None, str | None]:
    """Read company names flanking an explicit ``COMMANDE FOURNISSEUR`` title."""
    for line in _source_text(payload).splitlines()[:80]:
        match = re.match(
            r"^\s*(?P<buyer>.+?)\s+COMMANDE\s+FOURNISSEUR(?:\s+(?P<supplier>.+))?\s*$",
            line,
            flags=re.I,
        )
        if match:
            return (
                _clean_party_name(match.group("buyer")),
                _clean_party_name(match.group("supplier")),
            )
    return None, None


def _source_explicit_billing_party(source: str) -> str | None:
    """Read a company following an explicit free-form billing-address lead-in."""
    for line in source.splitlines():
        match = re.search(
            r"(?:A\s+L['’]?ADRESSE\s+SUIVANTE|A\s+FACTURER\s+A)\s*[:=]\s*(.+)$",
            line,
            flags=re.I,
        )
        if match and (name := _clean_party_name(match.group(1))):
            return name
    return None


def _source_explicit_billing_address(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Recover an inline, explicitly labelled billing address from source.

    Free-form purchasing notes often print ``company + street`` after the
    lead-in and the postcode/city on the next line.  Limiting the recovery to
    those two adjacent source lines prevents a later legal footer from being
    merged into the operational billing address.
    """
    street_types = (
        r"RUE|AVENUE|AV\.?|ROUTE|RTE\.?|BOULEVARD|BD\.?|CHEMIN|IMPASSE|"
        r"ALLEE|PLACE|QUAI"
    )
    lead = re.compile(
        r"(?:MERCI\s+DE\s+)?FACTURER\s+\S+\s+L.?ADRESSE\s+SUIVANTE\s*[:=]\s*(?P<value>.+)$",
        flags=re.I,
    )
    inline = re.compile(
        rf"^(?P<party>.+?)\s+(?P<house>\d{{1,5}}(?:\s*(?:BIS|TER|QUATER|[A-Z]))?)\s+"
        rf"(?P<street_type>{street_types})\s+(?P<street_name>.+?)\s*$",
        flags=re.I,
    )
    locality = re.compile(
        r"^(?P<postal>\d{5})\s+(?P<city>[^\W\d_][\w' .-]{1,60})$",
        flags=re.I,
    )
    pages = [page for page in payload.get("pages") or [] if isinstance(page, dict)]
    if not pages:
        pages = [{"text": _source_text(payload)}]
    for page_number, page in enumerate(pages, 1):
        lines = [" ".join(str(line).split()) for line in str(page.get("text") or "").splitlines()]
        for index, line in enumerate(lines[:-1]):
            lead_match = lead.search(line)
            if not lead_match:
                continue
            street_match = inline.match(lead_match.group("value").strip(" ,;:-"))
            if not street_match:
                continue
            locality_match = locality.match(lines[index + 1].strip(" ,;:-"))
            if not locality_match:
                continue
            party = _clean_party_name(street_match.group("party"))
            if not party:
                continue
            street_type = street_match.group("street_type").rstrip(".")
            components = {
                "recipient": party,
                "house_number": street_match.group("house").strip(),
                "street_type": street_type.upper(),
                "street_name": street_match.group("street_name").strip(" ,;:-"),
                "street": " ".join((
                    street_type.upper(),
                    street_match.group("street_name").strip(" ,;:-"),
                )),
                "postal_code": locality_match.group("postal"),
                "city": locality_match.group("city").strip(" ,;:-"),
                "country": "France",
                "country_code": "FR",
            }
            street_line = " ".join((
                components["house_number"], components["street"],
            ))
            locality_line = f'{components["postal_code"]} {components["city"]}'
            return {
                "address_id": "addr_source_explicit_billing",
                "role": "bill_to",
                "role_label": "Adresse de facturation",
                "party_name": party,
                "clean_address": {
                    "status": "SOURCE_STRUCTURED",
                    "one_line": f"{party}, {street_line}, {locality_line}, FRANCE",
                    "lines": [party, street_line, locality_line, "FRANCE"],
                    "source_formatted": f"{street_line}, {locality_line}",
                    "components": components,
                },
                "formatted_address": f"{street_line}, {locality_line}",
                "role_confidence": 0.995,
                "address_confidence": 0.995,
                "evidence": {
                    "page": page_number,
                    "source_text": f"{line} | {lines[index + 1]}",
                    "extraction_method": "explicit_inline_billing_address_v1",
                },
                "warnings": ["source_structured_explicit_billing_address"],
            }
    return None


def _source_legal_company(source: str) -> str | None:
    """Recover a company from a legal footer when no header role survived."""
    for line in source.splitlines():
        match = re.match(
            r"^\s*(?P<name>.{2,80}?)\s+-\s+"
            r"(?:SASU?|SARL|EURL|S\.A\.?|SOCIETE)\b",
            line,
            flags=re.I,
        )
        if match and (name := _clean_party_name(match.group("name"))):
            return name
        match = re.match(
            r"^\s*(?P<name>.{2,80}?)\s+"
            r"(?:SASU?|SARL|EURL|S\.?A\.?)\s+AU\s+CAPITAL\b",
            line,
            flags=re.I,
        )
        if match and (name := _clean_party_name(match.group("name"))):
            return name
        match = re.match(
            r"^\s*(?:SASU?|SARL|EURL|S\.?A\.?)\s+"
            r"(?P<name>.{2,80}?)\s+(?:AU\s+CAPITAL|CAPITAL\s+SOCIAL)\b",
            line,
            flags=re.I,
        )
        if match and (name := _clean_party_name(match.group("name"))):
            return name
    return None


def _source_labeled_contact(
    source: str,
    labels: tuple[str, ...] = ("CONTACT", "ACHETEUR"),
    stop_phrases: tuple[str, ...] = (),
) -> dict[str, str]:
    """Recover a contact only when the source carries an explicit label."""
    if "DEMANDEUR" in labels:
        requester = re.search(
            r"(?im)^\s*DEMANDEUR\s*:?[ \t]+(?P<name>[^\n|]{2,120})$",
            source,
        )
        if requester:
            raw_name = requester.group("name").strip()
            tokens = raw_name.split()
            if len(tokens) >= 3:
                last = tokens[-1]
                if re.search(
                    rf"(?im)^.*\b(?:ZI|ZAC|ZAE|ZONE|RUE|AVENUE|AV|ROUTE|BD|BOULEVARD)\b"
                    rf"[^\n]*\b{re.escape(last)}\b",
                    source,
                ):
                    raw_name = " ".join(tokens[:-1])
            if name := _clean_contact_name(raw_name):
                contact = {"name": name}
                name_tokens = [
                    _name_key(token) for token in name.split()
                    if len(_name_key(token)) >= 4
                ]
                for email in re.findall(
                    r"[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}",
                    source,
                    flags=re.I,
                ):
                    if any(token in _name_key(email) for token in name_tokens):
                        contact["email"] = email
                        break
                return contact
    if "COMMANDE PAR" in labels:
        # Some ERP forms expose ``Commandé par`` as a column heading.  The
        # value is on the next row after date, order number and supplier code,
        # rather than on the same physical text line.
        lines = source.splitlines()
        for index, line in enumerate(lines[:-1]):
            key = _name_key(line)
            if (
                "DATEPIECEFOURN" not in key
                or "COMMAND" not in key
                or "PARPAGE" not in key
            ):
                continue
            row = lines[index + 1].strip()
            match = re.match(
                r"^\d{1,2}/\d{1,2}/\d{2,4}\s+\S+\s+\S+\s+"
                r"(?P<name>.+?)\s+\d+\s*/\s*\d+\s*$",
                row,
            )
            if match and (name := _clean_contact_name(match.group("name"))):
                return {"name": name}
    if "ACHETEUR" in labels:
        dotted_buyer = re.search(
            r"(?im)^\s*ACHETEUR\s+[A-Z]{1,4}\.\.\.\s*"
            r"(?P<name>[^\d\n|]{2,80})\s*$",
            source,
        )
        if dotted_buyer:
            name = _clean_contact_name(dotted_buyer.group("name"))
            if name:
                return {"name": name}
    if "PERSONNE A CONTACTER" in labels:
        person = re.search(
            r"(?im)^\s*PERSONNE\s+[AÀÂ]\s+CONTACTER\s*:?\s*"
            r"(?P<name>[^\n|]{2,80})\s*$",
            source,
        )
        if person:
            name = _clean_contact_name(person.group("name"))
            if name:
                contact = {"name": name}
                name_tokens = [
                    _name_key(token) for token in name.split()
                    if len(_name_key(token)) >= 4
                ]
                for email in re.findall(
                    r"[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}",
                    source,
                    flags=re.I,
                ):
                    if any(token in _name_key(email) for token in name_tokens):
                        contact["email"] = email
                        break
                return contact
    if "AFFAIRE SUIVIE PAR" in labels:
        followed = re.search(
            r"(?im)\bAFFAIRE\s+SUIVIE\s+PAR\s+(?P<last>[^\d\n]{2,50})\s*$"
            r"\n[^\n]*\bTVA\s+INTRA-COMM\.?\s+(?P<first>[^\d\n]{2,40})\s*$",
            source,
        )
        if followed:
            name = _clean_contact_name(
                f"{followed.group('last').strip()} {followed.group('first').strip()}"
            )
            if name:
                return {"name": name}
    label_pattern = "|".join(re.escape(label) for label in labels)
    match = re.search(
        rf"(?im)^.*?\b(?:{label_pattern})(?:\s*:\s*|\s*\.{{2,}}\s*)([^\n|]{{2,160}})",
        source,
    )
    if not match and "CONTACT" in labels:
        table = re.search(
            r"(?im)^.*\bN[Â°ºO]?\s*DOCUMENT\s+DATE\s+CONTACT\b[^\n]*\n"
            r"(?:[^\n]*\n){0,2}?"
            r"\s*\S+\s+\d{1,2}/\d{1,2}/\d{2,4}\s+"
            r"(?P<name>[^\W\d_][^\d\n]{1,50}?)"
            r"(?=\s+\d{4,}[A-Z]?\b|\s*$)",
            source,
        )
        if table:
            name = _clean_contact_name(table.group("name"))
            return {"name": name} if name else {}
    if not match:
        return {}
    raw = match.group(1).strip()
    for phrase in stop_phrases:
        if not phrase:
            continue
        boundary = re.search(rf"\b{re.escape(phrase)}\b", raw, flags=re.I)
        if boundary and boundary.start() > 0:
            raw = raw[:boundary.start()].strip()
    boundary = re.search(
        r"\s+-\s+(?=(?:\+?\d|(?:E[ -]?)?MAIL\s*:|[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}))",
        raw,
        flags=re.I,
    )
    email_boundary = re.search(
        r"[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}",
        raw,
        flags=re.I,
    )
    phone_boundary = re.search(r"(?<!\d)0\d(?:[ .-]?\d{2}){4}(?!\d)", raw)
    boundaries = [
        match.start() for match in (boundary, email_boundary, phone_boundary) if match
    ]
    raw_name = raw[:min(boundaries)] if boundaries else raw
    if "DEMANDEUR" in _name_key(match.group(0)):
        # A neighboring address column can append its final locality token to
        # the requester (``Stéphane BERTA PALUDS``).  Remove that last token
        # only when the source also carries it on an explicit postal/site line.
        tokens = raw_name.split()
        if len(tokens) >= 3:
            last = tokens[-1]
            if re.search(
                rf"(?im)^.*\b(?:ZI|ZAC|ZAE|ZONE|RUE|AVENUE|AV|ROUTE|BD|BOULEVARD)\b"
                rf"[^\n]*\b{re.escape(last)}\b",
                source,
            ):
                raw_name = " ".join(tokens[:-1])
    if source[match.end():].lstrip().startswith("|"):
        raw_name = re.sub(r"\s+\d{1,2}\s*$", "", raw_name)
    name = _clean_contact_name(raw_name)
    if not name:
        return {}
    contact = {"name": name}
    phone = re.search(
        r"(?<!\d)(?:0\d(?:[ .-]?\d{2}){4})(?!\d)",
        raw,
    )
    if phone and (cleaned_phone := _clean_phone(phone.group(0))):
        contact["phone"] = cleaned_phone
    name_tokens = [
        _name_key(token) for token in name.split()
        if len(_name_key(token)) >= 4
    ]
    for email in re.findall(r"[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}", source, flags=re.I):
        if any(token in _name_key(email) for token in name_tokens):
            contact["email"] = email
            break
    return contact


def _source_orders_person_then_organisation(
    source: str,
    person: Any,
    organisation: Any,
) -> bool:
    """Prove a two-line ``Commandé par`` person/organisation role swap."""
    person_key, organisation_key = _name_key(person), _name_key(organisation)
    if not person_key or not organisation_key:
        return False
    lines = source.splitlines()
    for index, line in enumerate(lines):
        line_key = _name_key(line)
        if "COMMANDPAR" not in line_key and "COMMANDEPAR" not in line_key:
            continue
        values = [_name_key(value) for value in lines[index + 1:index + 6] if value.strip()]
        try:
            person_index = values.index(person_key)
            organisation_index = values.index(organisation_key)
        except ValueError:
            continue
        if person_index < organisation_index:
            return True
    return False


def _looks_like_person(value: Any) -> bool:
    text = " ".join(str(value or "").split())
    words = re.findall(r"[A-Za-zÀ-ÿ][A-Za-zÀ-ÿ'’-]*", text)
    organisation_markers = {
        "SAS", "SARL", "SA", "SOCIETE", "GROUPE", "HOLDING", "DEPOT",
        "AGENCE", "CCL", "PPC", "ISERBA", "REXEL", "PROLIANS",
    }
    return bool(
        2 <= len(words) <= 5
        and not any(char.isdigit() for char in text)
        and not organisation_markers.intersection({_name_key(word) for word in words})
    )


def _looks_like_organisation(value: Any) -> bool:
    key = _name_key(value)
    return any(marker in key for marker in (
        "SAS", "SARL", "SOCIETE", "GROUPE", "HOLDING", "DEPOT", "AGENCE",
        "CCL", "PPC", "ISERBA", "REXEL", "PROLIANS", "LOGISTIQUE",
        "CHAUFFAGE", "SANITAIRE",
    ))


def _source_company_site_alias(source: str, company: Any) -> str | None:
    """Expand a role-swapped company with a site printed before a supplier banner."""
    company_key = _name_key(company)
    if not company_key:
        return None
    for line in source.splitlines()[:30]:
        line_key = _name_key(line)
        if company_key not in line_key or "GROUPEBOSCH" not in line_key:
            continue
        prefix = re.split(r"\s+GROUPE\s+BOSCH\b", line, maxsplit=1, flags=re.I)[0]
        candidate = _clean_party_name(prefix)
        if candidate and _same_party(candidate, company):
            return candidate
    return _clean_party_name(company)


def _buyer_prefix_before_supplier(
    buyer_name: Any,
    supplier_name: Any,
) -> str | None:
    """Split a two-column header concatenated into one buyer name."""
    buyer = str(buyer_name or "").strip()
    supplier_words = [
        word for word in re.findall(r"[A-Za-zÀ-ÿ0-9]+", str(supplier_name or ""))
        if len(_name_key(word)) >= 3
        and _name_key(word) not in {"SAS", "SARL", "SITE", "PIECES", "DETACHEES"}
    ]
    if len(supplier_words) < 2:
        return None
    pattern = r"\b" + r"[^A-Za-zÀ-ÿ0-9]+".join(
        re.escape(word) for word in supplier_words[:2]
    ) + r"\b"
    match = re.search(pattern, buyer, flags=re.I)
    if not match:
        return None
    return _clean_party_name(buyer[:match.start()].strip(" ,;|/-"))


def _source_parallel_delivery_party(
    source: str,
    supplier_name: Any,
    current_delivery_name: Any,
) -> str | None:
    """Recover the delivery company from a two-column delivery/vendor row."""
    lines = [line.strip() for line in source.splitlines()]
    for index, line in enumerate(lines):
        folded = _name_key(line)
        # In a two-column billing/delivery block, text extraction may place
        # both identical company cells on one line (``ISERBA ISERBA``). This
        # is stronger recipient evidence than the following street line.
        if "ADRESSEDELIVRAISON" in folded and "FACTUR" in folded:
            for value in lines[index + 1:index + 4]:
                tokens = value.split()
                if len(tokens) < 2 or len(tokens) % 2:
                    continue
                middle = len(tokens) // 2
                left = " ".join(tokens[:middle])
                right = " ".join(tokens[middle:])
                candidate = _clean_party_name(left)
                if (
                    candidate
                    and _same_party(left, right)
                    and not re.match(
                        r"^(?:\d|RUE\b|AVENUE\b|ROUTE\b|CHEMIN\b|IMPASSE\b|"
                        r"ALLEE|TRAVERSE\b|QUAI\b)",
                        candidate,
                        flags=re.I,
                    )
                ):
                    current_key = _name_key(current_delivery_name)
                    current_is_address_fragment = bool(re.match(
                        r"^(?:\d|RUE|AVENUE|ROUTE|CHEMIN|IMPASSE|ALLEE|"
                        r"TRAVERSE|QUAI|ZAC|ZAE|ZA|ZI|ZONE|PARC|TECHNIPARC)",
                        current_key,
                    ))
                    if (
                        current_delivery_name
                        and not _same_party(current_delivery_name, candidate)
                        and not current_is_address_fragment
                    ):
                        # A named local agency/site (CONFOGAZ STAINS,
                        # O'CHAUFFAGE, ...) is more specific than the parent
                        # company repeated in both adjacent columns.
                        return None
                    return candidate
        if not (
            "ADRESSEDELIVRAISON" in folded
            and "COMMANDEFOURNISSEUR" in folded
        ):
            continue
        window = lines[index + 1:index + 4]
        if current_delivery_name and not any(
            _same_party(current_delivery_name, value) for value in window
        ):
            continue
        for value in window[:2]:
            candidate = _buyer_prefix_before_supplier(value, supplier_name)
            if (
                candidate
                and _name_key(candidate) != _name_key(supplier_name)
            ):
                return candidate
    return None


def _reconcile_clean_parties(
    parties: dict[str, dict[str, Any]],
    primary_delivery: dict[str, Any] | None,
    payload: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    """Remove OCR pollution and align parties with source-backed address roles."""
    source = _source_text(payload)
    contact_source = _contact_source_text(payload)
    source_key = _name_key(source)
    header_buyer, header_supplier = _source_header_parties(payload)
    explicit_bill_to = _source_explicit_billing_party(source)
    legal_company = _source_legal_company(source)
    raw_po = _find_purchase_order(payload)
    raw_header = raw_po.get("purchase_order") or raw_po
    order_number = _value(
        _first_field(raw_header.get("number"), raw_header.get("order_number"))
    )

    def is_order_reference(value: Any) -> bool:
        return bool(
            value
            and order_number
            and _name_key(value) == _name_key(order_number)
        )

    supplier = dict(parties.get("supplier") or {})
    current_supplier_name = _party_display_name(supplier)
    supplier_alias = header_supplier
    if not supplier_alias and "ELMLEBLANC" in source_key:
        supplier_alias = "ELM LEBLANC"
    initial_buyer_candidate = _party_display_name(parties.get("buyer"))
    initial_bill_to = parties.get("bill_to") or {}
    initial_bill_to_names = (
        _party_display_name(initial_bill_to),
        _clean_party_name(initial_bill_to.get("department")),
    )
    role_swapped_buyer_alias = None
    if (
        supplier_alias
        and current_supplier_name
        and initial_buyer_candidate
        and _same_party(initial_buyer_candidate, supplier_alias)
        and not _same_party(current_supplier_name, supplier_alias)
        and any(
            candidate and _same_party(current_supplier_name, candidate)
            for candidate in initial_bill_to_names
        )
    ):
        # Two-column forms can invert both ends: the true supplier is parsed
        # as buyer, while the client/billing organisation is parsed as
        # supplier.  Agreement with the explicit billing role proves the swap.
        role_swapped_buyer_alias = _source_company_site_alias(
            source, current_supplier_name
        )
    if supplier_alias and (
        not current_supplier_name
        or "COMMANDE" in _name_key(current_supplier_name)
        or role_swapped_buyer_alias
        or (
            order_number
            and _name_key(order_number) in _name_key(current_supplier_name)
        )
    ):
        role_was_unreliable = bool(
            not current_supplier_name
            or role_swapped_buyer_alias
            or (
                order_number
                and _name_key(order_number) in _name_key(current_supplier_name)
            )
        )
        supplier["name"] = supplier_alias
        supplier.pop("legal_name", None)
        if role_was_unreliable:
            supplier.pop("address", None)
            supplier.pop("contact", None)
        parties["supplier"] = supplier

    bill_to_party = dict(parties.get("bill_to") or {})
    current_bill_to_name = _party_display_name(bill_to_party)
    if (
        explicit_bill_to
        and (
            not current_bill_to_name
            or _name_key(explicit_bill_to).endswith(_name_key(current_bill_to_name))
        )
    ):
        bill_to_party["name"] = explicit_bill_to
        bill_to_party.pop("legal_name", None)
        parties["bill_to"] = bill_to_party
    supplier_name = _party_display_name(parties.get("supplier"))
    delivery = primary_delivery if isinstance(primary_delivery, dict) else {}
    components = delivery.get("components") if isinstance(delivery.get("components"), dict) else {}
    # The normalized recipient/department have already passed the address
    # cleanup stage.  Prefer them to the raw role fields, which can still
    # contain a nearby heading (for example ``COMMANDE N°``).
    delivery_name = _clean_party_name(components.get("recipient") or delivery.get("party_name"))
    delivery_department = _clean_party_name(components.get("department") or delivery.get("department"))
    delivery_zone = _clean_party_name(components.get("industrial_zone"))
    if delivery_name and delivery_zone and _same_party(delivery_name, delivery_zone):
        # Some layouts put the industrial zone on the first postal line.  It
        # is an address component, not the recipient.  Prefer the explicitly
        # named depot/company when the source provides one in parentheses.
        depot = re.search(
            # D.P.T / . deliberately accepts the accented OCR characters in
            # ``Dépôt à livrer`` while keeping this source pattern ASCII.
            r"(?im)\bD.P.T\s+.\s+LIVRER\s*:[^\n(]{0,80}"
            r"\((?P<recipient>[^)\n]{2,80})\)",
            source,
        )
        if depot and (explicit_recipient := _clean_party_name(depot.group("recipient"))):
            delivery_name = explicit_recipient
    if (
        delivery_department
        and _name_key(delivery_name) in {
            "DEPOTENLEVEMENT", "DEPOTSENLEVEMENT",
            "DEPOTENLEVEMENTS", "DEPOTSENLEVEMENTS",
        }
    ):
        delivery_name = delivery_department
    if delivery_name and _same_party(delivery_name, supplier_name):
        delivery_name = delivery_department or delivery_name
    if not delivery_name:
        delivery_name = delivery_department

    parallel_delivery_name = _source_parallel_delivery_party(
        source, supplier_name, delivery_name
    )
    if parallel_delivery_name and not _same_party(parallel_delivery_name, delivery_name):
        if delivery_name:
            delivery_department = delivery_name
        delivery_name = parallel_delivery_name
        delivery["party_name"] = delivery_name
        components["recipient"] = delivery_name
        components["department"] = delivery_department
        delivery["components"] = components
        _refresh_delivery_label(delivery)

    initial_buyer_name = _party_display_name(parties.get("buyer"))
    if (
        delivery_name
        and delivery_department
        and initial_buyer_name
        and not parallel_delivery_name
        and _same_party(delivery_department, initial_buyer_name)
        and not _same_party(delivery_name, initial_buyer_name)
    ):
        # In parallel billing/delivery columns the client company can be the
        # first destination line and the following label its local site.
        delivery_name, delivery_department = delivery_department, delivery_name
        delivery["party_name"] = delivery_name
        components["recipient"] = delivery_name
        components["department"] = delivery_department
        delivery["components"] = components
        _refresh_delivery_label(delivery)

    # A delivery site parsed as supplier is a frequent two-column role swap.
    # A source-backed supplier alias can safely repair it.
    if (
        supplier_alias
        and delivery_name
        and supplier_name
        and _same_party(supplier_name, delivery_name)
    ):
        supplier = dict(parties.get("supplier") or {})
        supplier["name"] = supplier_alias
        supplier.pop("legal_name", None)
        supplier.pop("address", None)
        supplier.pop("contact", None)
        parties["supplier"] = supplier
        supplier_name = supplier_alias

    if delivery_name:
        ship_to = dict(parties.get("ship_to") or {})
        ship_to["name"] = delivery_name
        if (
            ship_to.get("legal_name")
            and _name_key(ship_to["legal_name"]) != _name_key(delivery_name)
        ):
            ship_to.pop("legal_name", None)
        contact = dict(ship_to.get("contact") or {})
        for key, value in (delivery.get("contact") or {}).items():
            if value:
                contact.setdefault(key, value)
        if delivery_department:
            ship_to["department"] = delivery_department
        if contact.get("name") and _same_party(contact["name"], delivery_name):
            contact.pop("name", None)
        if contact.get("department") and (
            _same_party(contact["department"], delivery_name)
            or _same_party(contact["department"], delivery_department)
        ):
            contact.pop("department", None)
        if ship_to.get("department") and _same_party(ship_to["department"], delivery_name):
            ship_to.pop("department", None)
        if contact:
            ship_to["contact"] = contact
        else:
            ship_to.pop("contact", None)
        parties["ship_to"] = ship_to

    buyer = dict(parties.get("buyer") or {})
    buyer_name = _party_display_name(buyer)
    parallel_bill_to_name = _party_display_name(parties.get("bill_to"))
    if (
        parallel_delivery_name
        and parallel_bill_to_name
        and _same_party(parallel_delivery_name, parallel_bill_to_name)
        and not _same_party(buyer_name, parallel_bill_to_name)
    ):
        # Identical company cells under explicit billing and delivery columns
        # are stronger than an address fragment parsed as the buyer name.
        buyer_name = parallel_bill_to_name
        buyer["name"] = buyer_name
        buyer.pop("legal_name", None)
    explicitly_labeled_buyer = _source_labeled_contact(
        contact_source, labels=("ACHETEUR",)
    ).get("name")
    if (
        header_buyer
        and buyer_name
        and explicitly_labeled_buyer
        and _same_party(buyer_name, explicitly_labeled_buyer)
    ):
        # ``Acheteur`` names a person, whereas the company before the explicit
        # COMMANDE FOURNISSEUR title is the client organisation.
        buyer_name = header_buyer
        buyer["name"] = buyer_name
        buyer.pop("legal_name", None)
    if (
        buyer_name
        and delivery_zone
        and _same_party(buyer_name, delivery_zone)
        and not _same_party(buyer_name, delivery_name)
    ):
        # A locality extracted from ``ZA DE ...`` is an address component,
        # not the legal buyer. Let the explicit billing/company roles win.
        buyer.pop("name", None)
        buyer.pop("legal_name", None)
        buyer_name = None
    if (
        buyer_name
        and "ELMLEBLANC" in source_key
        and re.search(r"\s+GROUPE\s+BOSCH\s*$", buyer_name, flags=re.I)
    ):
        clean_buyer_prefix = _clean_party_name(
            re.sub(r"\s+GROUPE\s+BOSCH\s*$", "", buyer_name, flags=re.I)
        )
        if clean_buyer_prefix:
            buyer_name = clean_buyer_prefix
            buyer["name"] = buyer_name
            buyer.pop("legal_name", None)
    if is_order_reference(buyer_name):
        buyer.pop("name", None)
        buyer.pop("legal_name", None)
        buyer_name = None
    replacement_kind = None
    if not buyer_name or _same_party(buyer_name, supplier_name):
        original_buyer_name = buyer_name
        bill_to = parties.get("bill_to") or {}
        bill_to_name = _party_display_name(bill_to)
        if is_order_reference(bill_to_name):
            bill_to = dict(bill_to)
            bill_to.pop("name", None)
            bill_to.pop("legal_name", None)
            bill_to_name = None
            if bill_to:
                parties["bill_to"] = bill_to
            else:
                parties.pop("bill_to", None)
        source_alias = None
        if "PIECESXPRESS" in source_key:
            source_alias = "PIECES XPRESS"
        elif "BIOHABITAT" in source_key:
            source_alias = "BIO HABITAT"
        if legal_company and _same_party(legal_company, supplier_name):
            legal_company = None
        buyer_prefix = _buyer_prefix_before_supplier(buyer_name, supplier_name)
        replacement = (
            role_swapped_buyer_alias or bill_to_name or source_alias or header_buyer
            or legal_company or buyer_prefix
        )
        replacement_kind = (
            "role_swap" if role_swapped_buyer_alias
            else "bill_to" if bill_to_name
            else "source_alias" if source_alias
            else "source_header" if header_buyer
            else "source_legal" if legal_company
            else "buyer_prefix" if buyer_prefix
            else None
        )
        if (
            not replacement
            and delivery_name
            and (
                parallel_delivery_name
                or not _same_party(delivery_name, supplier_name)
            )
        ):
            replacement = delivery_name
            replacement_kind = "delivery"
        if replacement:
            buyer["name"] = replacement
            buyer.pop("legal_name", None)
            buyer_name = replacement
            if replacement_kind == "bill_to":
                bill_to_contact = dict(bill_to.get("contact") or {})
                bill_to_address = dict(bill_to.get("address") or {})
                if bill_to_address:
                    buyer["address"] = bill_to_address
                if bill_to_contact:
                    buyer["contact"] = bill_to_contact
                elif original_buyer_name and _same_party(original_buyer_name, supplier_name):
                    buyer.pop("contact", None)
            elif replacement_kind == "source_alias":
                # A source-level alias repairs a role swap but does not prove
                # that the phone/email extracted from the swapped block belongs
                # to the repaired buyer.
                buyer.pop("contact", None)
            elif replacement_kind in {"delivery", "buyer_prefix"}:
                delivery_contact = dict((parties.get("ship_to") or {}).get("contact") or {})
                labeled_contact = _source_labeled_contact(
                    contact_source, stop_phrases=(delivery_name or "",)
                )
                for key, value in {**delivery_contact, **labeled_contact}.items():
                    buyer.setdefault("contact", {}).setdefault(key, value)
    contact = dict(buyer.get("contact") or {})
    # In some two-column layouts the person following ``Commandé par`` is
    # parsed as the company while the company/site is parsed as its contact.
    # Swap only when that alleged contact agrees with the proven delivery site.
    if (
        buyer_name
        and delivery_name
        and contact.get("name")
        and re.search(r"\bCOMMAND\S*\s+PAR\b", source, flags=re.I)
        and (
            _same_party(contact["name"], delivery_name)
            or (
                _looks_like_person(buyer_name)
                and _looks_like_organisation(contact["name"])
                and _source_orders_person_then_organisation(
                    source, buyer_name, contact["name"]
                )
            )
        )
        and not _same_party(buyer_name, delivery_name)
    ):
        person_name = buyer_name
        buyer_name = contact["name"]
        buyer["name"] = buyer_name
        buyer.pop("legal_name", None)
        contact["name"] = person_name
    supplier_contact = (parties.get("supplier") or {}).get("contact") or {}
    raw_buyer = raw_po.get("buyer") if isinstance(raw_po.get("buyer"), dict) else {}
    raw_nested_contact = (
        raw_buyer.get("contact")
        if isinstance(raw_buyer.get("contact"), dict)
        else {}
    )
    for key in ("email", "phone", "fax"):
        if (
            contact.get(key)
            and supplier_contact.get(key)
            and _name_key(contact[key]) == _name_key(supplier_contact[key])
        ):
            candidate = raw_nested_contact.get(key)
            candidate = _clean_phone(candidate) if key in {"phone", "fax"} else candidate
            if candidate and _name_key(candidate) != _name_key(supplier_contact[key]):
                contact[key] = candidate
            else:
                contact.pop(key, None)
    # ``Acheteur:`` is an unambiguous client-side role and therefore safely
    # outranks a line-item description accidentally parsed as a person.
    contact.update(_source_labeled_contact(
        contact_source,
        labels=(
            "ACHETEUR", "SUIVI PAR", "CORRESPONDANT", "AFFAIRE SUIVIE PAR",
            "PERSONNE A CONTACTER", "DEMANDEUR", "COMMANDE PAR",
        ),
        stop_phrases=(delivery_name or "",),
    ))
    if not contact.get("name") and re.search(
        r"(?im)\bN\S*\s*DOCUMENT\s+DATE\s+CONTACT\b", source
    ):
        contact.update(_source_labeled_contact(
            contact_source, labels=("CONTACT",), stop_phrases=(delivery_name or "",)
        ))

    # A phone and a fax printed on the same line belong to the same party.
    # Column extraction can keep the phone on the buyer while leaking the fax
    # into the supplier.  Repair only when the buyer owns the paired phone and
    # the supplier does not, so genuinely ambiguous shared contacts are left
    # untouched.
    for source_phone, source_fax in _source_tel_fax_pairs(source):
        if not (
            contact.get("phone")
            and _name_key(contact["phone"]) == _name_key(source_phone)
            and supplier_contact.get("fax")
            and _name_key(supplier_contact["fax"]) == _name_key(source_fax)
            and (
                not supplier_contact.get("phone")
                or _name_key(supplier_contact["phone"]) != _name_key(source_phone)
            )
        ):
            continue
        contact["fax"] = source_fax
        supplier = dict(parties.get("supplier") or {})
        repaired_supplier_contact = dict(supplier.get("contact") or {})
        repaired_supplier_contact.pop("fax", None)
        if repaired_supplier_contact:
            supplier["contact"] = repaired_supplier_contact
        else:
            supplier.pop("contact", None)
        parties["supplier"] = supplier
        supplier_contact = repaired_supplier_contact
        break

    bill_to_name = _party_display_name(parties.get("bill_to"))
    if (
        buyer_name
        and bill_to_name
        and _same_party(buyer_name, bill_to_name)
        and len(_name_key(bill_to_name)) > len(_name_key(buyer_name))
        and (
            not delivery_name
            or _same_party(delivery_name, bill_to_name)
            or not _same_party(buyer_name, delivery_name)
        )
    ):
        # When both explicit destination roles agree on a longer company
        # name, expand a buyer truncated by column OCR (for example
        # ``SERVICE RAPIDE`` -> ``GAZ SERVICE RAPIDE``).
        buyer_name = bill_to_name
        buyer["name"] = buyer_name
        buyer.pop("legal_name", None)

    delivery_city = components.get("city")
    if (
        buyer_name
        and delivery_name
        and _name_key(delivery_name).startswith("PPC")
        and "PPC" not in _name_key(buyer_name)
        and (
            _same_party(buyer_name, delivery_name)
            or (
                len(_name_key(buyer_name)) >= 4
                and _name_key(delivery_name).endswith(_name_key(buyer_name))
            )
        )
    ):
        buyer_name = delivery_name
        buyer["name"] = buyer_name
        buyer.pop("legal_name", None)
    elif (
        buyer_name
        and delivery_name
        and delivery_city
        and _name_key(buyer_name) == "PPC"
        and _name_key(delivery_name) == "PPC"
    ):
        site_city = re.sub(
            r"\s+\d+(?:ER|E|EME)?\s+ARRONDISSEMENT\s*$",
            "",
            str(delivery_city),
            flags=re.I,
        ).strip()
        if site_city and len(site_city) <= 45:
            buyer_name = f"PPC {site_city}".strip()
            buyer["name"] = buyer_name
            buyer.pop("legal_name", None)
    elif (
        buyer_name
        and delivery_name
        and delivery_city
        and _name_key(buyer_name) == _name_key(delivery_city)
        and _name_key(buyer_name) != _name_key(delivery_name)
    ):
        buyer_name = (
            delivery_name
            if _name_key(delivery_name).endswith(_name_key(buyer_name))
            else f"{delivery_name} {buyer_name}".strip()
        )
        buyer["name"] = buyer_name
        buyer.pop("legal_name", None)
    elif (
        buyer_name
        and delivery_name
        and not _same_party(buyer_name, delivery_name)
        and re.search(
            rf"\bAGENCE\s+DE\s+{re.escape(str(buyer_name))}\b",
            source,
            flags=re.I,
        )
    ):
        # A branch name can be split across the page heading (city) and the
        # explicit delivery recipient (business activity).  A sentence such
        # as ``l'agence de LANGON`` proves that the city is the site suffix.
        buyer_name = f"{delivery_name} {buyer_name}".strip()
        buyer["name"] = buyer_name
        buyer.pop("legal_name", None)
    elif (
        buyer_name
        and delivery_name
        and _name_key(delivery_name) == "PPC"
        and "PPC" not in _name_key(buyer_name)
    ):
        buyer_name = (
            delivery_name
            if "PARTEDIS" in _name_key(buyer_name)
            else f"PPC {buyer_name}".strip()
        )
        buyer["name"] = buyer_name
        buyer.pop("legal_name", None)
    elif (
        buyer_name
        and delivery_name
        and _name_key(buyer_name) == _name_key(delivery_name)
        and buyer_name != delivery_name
    ):
        buyer_name = delivery_name
        buyer["name"] = buyer_name
        buyer.pop("legal_name", None)
    if contact.get("name") and buyer_name and _same_party(contact["name"], buyer_name):
        contact.pop("name", None)
    if contact:
        buyer["contact"] = contact
    else:
        buyer.pop("contact", None)
    if buyer:
        parties["buyer"] = buyer
    ship_to = dict(parties.get("ship_to") or {})
    if primary_delivery and not _party_display_name(ship_to) and buyer_name:
        ship_to["name"] = buyer_name
        parties["ship_to"] = ship_to
    return {role: party for role, party in parties.items() if party}


def _align_party_addresses(
    parties: dict[str, dict[str, Any]],
    addresses: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Publish the best structured address for each already-resolved role."""
    for role, party in parties.items():
        candidates = [item for item in addresses if item.get("role") == role]
        if not candidates:
            continue
        party_name = _party_display_name(party)
        matching = [
            item for item in candidates
            if not party_name
            or not item.get("party_name")
            or _same_party(party_name, item.get("party_name"))
        ]
        if not matching:
            continue
        candidate = max(
            matching,
            key=lambda item: sum(
                (item.get("components") or {}).get(key) not in (None, "")
                for key in ADDRESS_FIELDS
            ),
        )
        components = {
            key: value for key, value in (candidate.get("components") or {}).items()
            if key in ADDRESS_FIELDS and value not in (None, "")
        }
        if not components:
            continue
        current = dict(party.get("address") or {})
        current_score = sum(current.get(key) not in (None, "") for key in ADDRESS_FIELDS)
        candidate_score = sum(components.get(key) not in (None, "") for key in ADDRESS_FIELDS)
        current_has_street = any(current.get(key) for key in (
            "street", "street_name", "house_number", "po_box", "industrial_zone",
        ))
        candidate_has_street = any(components.get(key) for key in (
            "street", "street_name", "house_number", "po_box", "industrial_zone",
        ))
        if (
            candidate_score > current_score
            or (candidate_has_street and not current_has_street)
            or not current.get("postal_code")
            or not current.get("city")
        ):
            party["address"] = components
    return parties


def _align_primary_delivery_party(
    primary_delivery: dict[str, Any] | None,
    parties: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    """Reflect a proven supplier/ship-to role repair in the clean postal label."""
    if not isinstance(primary_delivery, dict):
        return primary_delivery
    delivery = primary_delivery
    supplier_name = _party_display_name(parties.get("supplier"))
    ship_to_name = _party_display_name(parties.get("ship_to"))
    shown_name = _clean_party_name(delivery.get("party_name"))
    missing_recipient = not shown_name and bool(ship_to_name)
    components = dict(delivery.get("components") or {})
    industrial_zone = _clean_party_name(components.get("industrial_zone"))
    generic_recipient = bool(
        shown_name and ship_to_name
        and _name_key(shown_name) in {
            "DEPOTENLEVEMENT", "DEPOTSENLEVEMENT",
            "DEPOTENLEVEMENTS", "DEPOTSENLEVEMENTS",
        }
        and not _same_party(ship_to_name, shown_name)
    )
    zone_recipient = bool(
        shown_name and industrial_zone and ship_to_name
        and _same_party(shown_name, industrial_zone)
        and not _same_party(ship_to_name, shown_name)
    )
    supplier_recipient = bool(
        shown_name and supplier_name and ship_to_name
        and _same_party(shown_name, supplier_name)
        and not _same_party(ship_to_name, supplier_name)
    )
    if not (
        missing_recipient or supplier_recipient or zone_recipient
        or generic_recipient
    ):
        return delivery

    delivery["party_name"] = ship_to_name
    components["recipient"] = ship_to_name
    if components.get("department") and _same_party(components["department"], ship_to_name):
        components.pop("department", None)
    delivery["components"] = components

    if zone_recipient:
        # The former "recipient" was actually a postal zone. Rebuild from
        # the corrected components and the source sequence instead of keeping
        # that zone artificially pinned to the first line.
        source_formatted = delivery.get("source_formatted")
        if source_formatted:
            source_parts = [
                part.strip()
                for part in str(source_formatted).split(",")
                if part.strip()
            ]
            zone_key = _name_key(components.get("industrial_zone"))
            street_key = _name_key(components.get("street"))
            if (
                zone_key
                and street_key
                and any(zone_key == _name_key(part) for part in source_parts)
                and any(street_key in _name_key(part) for part in source_parts)
            ):
                # Source parts are used only to recover ordering. The address
                # cleaner will still emit the reconciled structured components.
                delivery["formatted_lines"] = source_parts
        return _refresh_delivery_label(delivery)

    raw_lines = list(delivery.get("formatted_lines") or [])
    if missing_recipient or zone_recipient:
        raw_lines.insert(0, ship_to_name.upper())
    elif raw_lines:
        raw_lines[0] = ship_to_name.upper()
    else:
        raw_lines = [ship_to_name.upper()]
    clean_lines: list[str] = []
    for line in raw_lines:
        if not any(_name_key(line) == _name_key(existing) for existing in clean_lines):
            clean_lines.append(line)
    delivery["formatted_lines"] = clean_lines
    delivery["formatted"] = ", ".join(clean_lines)
    return _sync_address_value_contract(delivery)


def _sync_address_value_contract(address: dict[str, Any]) -> dict[str, Any]:
    """Expose the normalized and source labels through the stable field contract.

    ``formatted*`` remains available for backwards compatibility.  New
    consumers can consistently read ``normalized_value`` first, then ``value``
    when no normalized label exists.
    """
    lines = [str(line) for line in address.get("formatted_lines") or [] if str(line).strip()]
    normalized_value = "\n".join(lines) if lines else address.get("formatted")
    source_value = address.get("source_formatted") or normalized_value
    if source_value and normalized_value and re.search(
        r"\bB\.?\s*P\.?\s*\d+\s+(?:VIREMENTS?|CHEQUE|PAIEMENT|REGLEMENT)\b",
        source_value, re.I,
    ):
        source_value = address.get("formatted") or normalized_value
    if normalized_value:
        address["normalized_value"] = normalized_value
    else:
        address.pop("normalized_value", None)
    if source_value:
        address["value"] = source_value
    else:
        address.pop("value", None)
    return address


def _publish_address_value_contract(address: dict[str, Any]) -> dict[str, Any]:
    """Remove legacy presentation aliases from the public clean contract."""
    _sync_address_value_contract(address)
    for key in ("formatted", "formatted_lines", "source_formatted"):
        address.pop(key, None)
    return address


def _refresh_delivery_label(delivery: dict[str, Any]) -> dict[str, Any]:
    """Keep the printable label synchronized with reconciled components."""
    components = dict(delivery.get("components") or {})
    if not components:
        return delivery
    source_formatted = delivery.get("source_formatted")
    # The existing formatted lines already went through postal cleanup and
    # source-order reconstruction. Prefer them when reconciling a recipient;
    # falling back to a contaminated diagnostic ``source_formatted`` can put a
    # Z.I./Z.A. after the street and reintroduce legal-footer fragments.
    source_lines = list(delivery.get("formatted_lines") or [])
    if not source_lines and source_formatted:
        source_lines = [
            part.strip() for part in str(source_formatted).split(",") if part.strip()
        ]
    refreshed = clean_delivery_address({
        "role": delivery.get("role"),
        "party_name": components.get("recipient") or delivery.get("party_name"),
        "department": components.get("department") or delivery.get("department"),
        "address": {
            **components,
            "raw_lines": source_lines,
        },
        "formatted_address": source_formatted,
        "address_verification": delivery.get("verification") or {},
        "customer_agency_code": delivery.get("customer_agency_code"),
    })
    delivery["party_name"] = refreshed.get("components", {}).get("recipient")
    if refreshed.get("components", {}).get("department"):
        delivery["department"] = refreshed["components"]["department"]
    else:
        delivery.pop("department", None)
    delivery["components"] = refreshed.get("components") or components
    delivery["formatted_lines"] = refreshed.get("lines") or delivery.get("formatted_lines")
    delivery["formatted"] = refreshed.get("one_line") or delivery.get("formatted")
    return _sync_address_value_contract(delivery)


def _business_address(source: dict[str, Any]) -> dict[str, Any]:
    verification = source.get("address_verification") or source.get("ban_verification") or {}
    clean_address = source.get("clean_address") if isinstance(source.get("clean_address"), dict) else {}
    clean_components = (
        clean_address.get("components")
        if isinstance(clean_address.get("components"), dict)
        else {}
    )
    role = source.get("role")
    party_name = _clean_party_name(
        clean_components.get("recipient") or source.get("party_name")
    )
    department = _clean_department(
        clean_components.get("department") or source.get("department")
    )
    if clean_components:
        # Rebuild the printable label from the already-normalized components.
        # Party reconciliation can invalidate a noisy first line while the
        # component map is correct; keeping the former ``one_line`` would make
        # the UI and JSON disagree (for example a fax instruction or CLI id
        # still displayed after its component was rejected).
        refreshed = clean_delivery_address({
            "role": role,
            "party_name": party_name,
            "department": department,
            "address": {
                **clean_components,
                "raw_lines": list(clean_address.get("lines") or []),
            },
            "formatted_address": (
                clean_address.get("source_formatted")
                or source.get("formatted_address")
            ),
            "address_verification": verification,
            "customer_agency_code": source.get("customer_agency_code"),
        })
        clean_components = refreshed.get("components") or clean_components
        clean_address = {**clean_address, **refreshed}
        # Do not fall back to a stale raw party after the address cleaner has
        # proven that it was actually a street (for example ``4 allées ...``).
        party_name = _clean_party_name(clean_components.get("recipient"))
    source_id = source.get("address_id")
    # One physical address may legitimately be reused for several business
    # roles.  Keep each JSON object independently addressable for consumers.
    clean_id = f"{source_id}:{role}" if source_id and role else source_id
    address = _compact({
        "id": clean_id, "role": role,
        "role_label": source.get("role_label"),
        "party_name": party_name,
        "party_code": _clean_party_code(source.get("party_code")),
        "department": _clean_department(
            clean_components.get("department") or department
        ),
        "customer_agency_code": source.get("customer_agency_code"),
        "contact": {
            "name": _clean_contact_name(source.get("contact_name")),
            "email": source.get("contact_email"),
            "phone": _clean_phone(source.get("contact_phone")),
        },
        "formatted": clean_address.get("one_line") or source.get("formatted_address"),
        "formatted_lines": clean_address.get("lines"),
        "source_formatted": clean_address.get("source_formatted")
                            if clean_address.get("source_formatted") != clean_address.get("one_line") else None,
        "components": clean_components or _address_components(source),
        "normalization": {
            "status": clean_address.get("status"),
            "reference_status": clean_address.get("reference_status"),
            "warnings": clean_address.get("warnings"),
            "excluded_components": clean_address.get("excluded_components"),
        },
        "role_confidence": source.get("role_confidence"),
        "address_confidence": source.get("address_confidence"),
        "verification": verification,
        "evidence": _evidence(source), "warnings": source.get("warnings"),
    })
    return _sync_address_value_contract(address)


def _complete_business_addresses(
    purchase_order: dict[str, Any],
    addresses: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Promote role-owned postal data when no address record exists.

    Core extractors can still attach a postal block directly to a party. V3
    does not publish that duplicate shape, so it is converted here into the
    canonical role address before party reconciliation.
    """
    represented = {
        _canonical_address_role(address.get("role"))
        for address in addresses
        if address.get("role")
    }
    completed = list(addresses)
    for role in PARTY_ROLES:
        canonical_role = _canonical_address_role(role)
        if canonical_role in represented:
            continue
        party = purchase_order.get(role)
        if not isinstance(party, dict):
            continue
        components = _address_components(party)
        if not components:
            continue
        completed.append(_business_address({
            "address_id": "party",
            "role": canonical_role,
            "party_name": _party_display_name(party),
            "party_code": party.get("code"),
            "department": party.get("department"),
            "address": components,
            "evidence": party.get("evidence"),
        }))
        represented.add(canonical_role)
    return completed


_CANONICAL_ADDRESS_ROLES = {
    "deliver_to": "ship_to",
    "delivery_address": "ship_to",
    "consignee": "ship_to",
    "invoice_to": "bill_to",
}


def _canonical_address_role(value: Any) -> str:
    role = str(value or "unknown").strip().lower() or "unknown"
    return _CANONICAL_ADDRESS_ROLES.get(role, role)


def _address_record(address: dict[str, Any]) -> dict[str, Any]:
    """Return the postal record, without duplicating its owning party.

    The role is represented by the parent key in ``order.addresses``. Party
    identity, internal code and contact data live exclusively in
    ``order.parties``. ``normalized_value`` is a derived printable label and
    is deliberately retained for UI/export consumers.
    """
    record = dict(address)
    for key in (
        "role",
        "role_label",
        "party_name",
        "party_code",
        "customer_agency_code",
        "department",
        "contact",
    ):
        record.pop(key, None)
    components = dict(record.get("components") or {})
    components.pop("recipient", None)
    components.pop("department", None)
    if components:
        record["components"] = components
    else:
        record.pop("components", None)
    return _compact(record)


def _merge_address_party_metadata(
    parties: dict[str, dict[str, Any]],
    addresses: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Move role identity metadata to its single canonical owner."""
    for address in addresses:
        role = _canonical_address_role(address.get("role"))
        if role == "unknown":
            continue
        party = parties.setdefault(role, {})
        if not _party_display_name(party) and address.get("party_name"):
            party["name"] = address["party_name"]
        if not party.get("code") and address.get("party_code"):
            party["code"] = address["party_code"]
        if not party.get("customer_agency_code") and address.get("customer_agency_code"):
            party["customer_agency_code"] = address["customer_agency_code"]
        if not party.get("department") and address.get("department"):
            party["department"] = address["department"]
        address_contact = address.get("contact") or {}
        if isinstance(address_contact, dict) and address_contact:
            contact = dict(party.get("contact") or {})
            for key, value in address_contact.items():
                if value not in (None, "") and not contact.get(key):
                    contact[key] = value
            if contact:
                party["contact"] = contact
    return {role: _compact(party) for role, party in parties.items() if _compact(party)}


def _canonicalize_parties(
    parties: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Merge role aliases into one identity owner without overwriting facts."""
    canonical: dict[str, dict[str, Any]] = {}
    for raw_role, raw_party in parties.items():
        if not isinstance(raw_party, dict):
            continue
        role = _canonical_address_role(raw_role)
        target = canonical.setdefault(role, {})
        for key, value in raw_party.items():
            if key == "address" or value in (None, "", [], {}):
                continue
            if key in {"name", "legal_name"}:
                value = _clean_party_name(value)
                if not value:
                    continue
            if key == "contact" and isinstance(value, dict):
                contact = target.setdefault("contact", {})
                if isinstance(contact, dict):
                    for contact_key, contact_value in value.items():
                        if contact_value not in (None, "") and not contact.get(contact_key):
                            contact[contact_key] = contact_value
                continue
            if not target.get(key):
                target[key] = value
    return {
        role: _compact(party)
        for role, party in canonical.items()
        if role != "unknown" and _compact(party)
    }


def _selection_id_matches(selected_id: Any, address_id: Any) -> bool:
    selected = str(selected_id or "").strip()
    candidate = str(address_id or "").strip()
    if not selected or not candidate:
        return False
    return candidate == selected or candidate.rsplit(":", 1)[0] == selected


def _address_fingerprint(address: dict[str, Any]) -> str:
    """Return a role-independent identity for one physical postal address."""
    components = {
        key: value
        for key, value in (address.get("components") or {}).items()
        if key not in {"recipient", "department"} and value not in (None, "")
    }
    if components:
        normalized = {
            key: _name_key(value) if isinstance(value, str) else value
            for key, value in sorted(components.items())
        }
        return "components:" + json.dumps(
            normalized, ensure_ascii=True, sort_keys=True, default=str
        )
    label = (
        address.get("value")
        or address.get("normalized_value")
        or address.get("formatted")
    )
    if label:
        return "label:" + _name_key(label)
    return "id:" + str(address.get("id") or id(address))


def _deduplicate_address_candidates(
    candidates: list[dict[str, Any]],
    preferred: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    ordered = ([preferred] if preferred is not None else []) + [
        candidate for candidate in candidates if candidate is not preferred
    ]
    unique: list[dict[str, Any]] = []
    seen: set[str] = set()
    for candidate in ordered:
        fingerprint = _address_fingerprint(candidate)
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        unique.append(candidate)
    return unique


def _role_address_contract(
    addresses: list[dict[str, Any]],
    primary_delivery: dict[str, Any] | None,
    legacy_selection: dict[str, Any] | None,
    preferred_by_role: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Build one canonical address container per business role.

    A selected address appears exactly once. Other candidates are exposed as
    alternatives only when ambiguity genuinely exists; no convenience alias
    copies the selected delivery address elsewhere in the contract.
    """
    grouped: dict[str, list[dict[str, Any]]] = {}
    for address in addresses:
        role = _canonical_address_role(address.get("role"))
        grouped.setdefault(role, []).append(address)

    selected_delivery_id = (legacy_selection or {}).get("selected_address_id")
    if primary_delivery:
        selected_delivery_id = primary_delivery.get("id") or selected_delivery_id

    result: dict[str, dict[str, Any]] = {}
    for role, candidates in grouped.items():
        selected: dict[str, Any] | None = None
        preferred = _deduplicate_address_candidates(
            list((preferred_by_role or {}).get(role) or [])
        )
        if len(preferred) == 1:
            preferred_fingerprint = _address_fingerprint(preferred[0])
            selected = next(
                (
                    candidate for candidate in candidates
                    if _address_fingerprint(candidate) == preferred_fingerprint
                ),
                None,
            )
        elif role == "ship_to" and selected_delivery_id:
            selected = next(
                (
                    candidate for candidate in candidates
                    if _selection_id_matches(selected_delivery_id, candidate.get("id"))
                ),
                None,
            )
        candidates = _deduplicate_address_candidates(candidates, selected)
        if selected is not None:
            selected = candidates[0]
        elif len(candidates) == 1 and role != "unknown":
            selected = candidates[0]

        alternatives = [
            _address_record(candidate)
            for candidate in candidates
            if candidate is not selected
        ]
        role_contract: dict[str, Any] = {
            "status": "SELECTED" if selected is not None else "AMBIGUOUS",
            "selected": _address_record(selected) if selected is not None else None,
            "alternatives": alternatives,
        }
        result[role] = _compact(role_contract)
    return result


def canonicalize_clean_output_v3(payload: dict[str, Any]) -> dict[str, Any]:
    """Normalize an already-versioned V3 payload after persisted-data migration."""
    if payload.get("schema_version") != "jin-clean-extraction-v3":
        raise ValueError("Only jin-clean-extraction-v3 can be canonicalized")
    canonical = copy.deepcopy(payload)
    order = canonical.get("order")
    if not isinstance(order, dict):
        return canonical

    raw_parties = {
        str(role): dict(party)
        for role, party in (order.get("parties") or {}).items()
        if isinstance(party, dict)
    }
    order["parties"] = _canonicalize_parties(raw_parties)

    flat_addresses: list[dict[str, Any]] = []
    preferred_by_role: dict[str, list[dict[str, Any]]] = {}
    for raw_role, block in (order.get("addresses") or {}).items():
        if not isinstance(block, dict):
            continue
        role = _canonical_address_role(raw_role)
        selected = block.get("selected")
        if isinstance(selected, dict) and selected:
            selected_record = {**selected, "role": role}
            flat_addresses.append(selected_record)
            preferred_by_role.setdefault(role, []).append(selected_record)
        for alternative in block.get("alternatives") or []:
            if isinstance(alternative, dict) and alternative:
                flat_addresses.append({**alternative, "role": role})
    order["addresses"] = _role_address_contract(
        flat_addresses,
        None,
        None,
        preferred_by_role,
    )
    return canonical


def upgrade_clean_output_v2_to_v3(payload: dict[str, Any]) -> dict[str, Any]:
    """One-way data migration from the duplicated V2 address contract.

    This function is intentionally a migration utility, not a runtime fallback:
    persisted Studio documents can be rewritten once and all subsequent code
    can consume the canonical V3 structure only.
    """
    if payload.get("schema_version") == "jin-clean-extraction-v3":
        return canonicalize_clean_output_v3(payload)
    if payload.get("schema_version") != "jin-clean-extraction-v2":
        raise ValueError("Only jin-clean-extraction-v2 can be migrated to v3")

    migrated = copy.deepcopy(payload)
    order = migrated.get("order")
    if not isinstance(order, dict):
        migrated["schema_version"] = "jin-clean-extraction-v3"
        return migrated

    parties = {
        str(role): dict(party)
        for role, party in (order.get("parties") or {}).items()
        if isinstance(party, dict)
    }
    addresses = [
        dict(address)
        for address in (order.get("addresses") or [])
        if isinstance(address, dict)
    ]
    represented_roles = {
        _canonical_address_role(address.get("role")) for address in addresses
    }
    for role, party in parties.items():
        components = party.get("address")
        canonical_role = _canonical_address_role(role)
        if (
            isinstance(components, dict)
            and components
            and canonical_role not in represented_roles
        ):
            addresses.append({
                "id": f"migrated:{canonical_role}",
                "role": canonical_role,
                "components": copy.deepcopy(components),
            })
            represented_roles.add(canonical_role)

    legacy_delivery = order.get("delivery_address")
    if isinstance(legacy_delivery, dict) and legacy_delivery:
        delivery_id = legacy_delivery.get("id")
        if not any(
            _selection_id_matches(delivery_id, address.get("id"))
            or _address_fingerprint(legacy_delivery) == _address_fingerprint(address)
            for address in addresses
        ):
            addresses.append(dict(legacy_delivery))

    parties = _canonicalize_parties(_merge_address_party_metadata(parties, addresses))
    order["parties"] = {
        role: _compact({key: value for key, value in party.items() if key != "address"})
        for role, party in parties.items()
    }
    order["addresses"] = _role_address_contract(
        addresses,
        legacy_delivery if isinstance(legacy_delivery, dict) else None,
        order.get("delivery_address_selection"),
    )
    order.pop("delivery_address", None)
    order.pop("delivery_address_selection", None)
    migrated["schema_version"] = "jin-clean-extraction-v3"
    return canonicalize_clean_output_v3(migrated)


def _line(source: dict[str, Any]) -> dict[str, Any]:
    refs = {key: source.get(key) for key in REFERENCE_FIELDS}
    description = source.get("description")
    if description:
        description = re.sub(
            r"(?<![A-Z0-9])(\d{1,4})\s*[Xx×]\s*[Zz]\s*(\d{1,4})(?=(?:\s*(?:MM|CM|M))?\b)",
            lambda match: f"{match.group(1)}X2{match.group(2)}",
            str(description),
        )
    return _compact({
        "line_number": source.get("line_number"), "references": refs,
        "description": description,
        "notes": source.get("notes") if "sequential_discount_derived_from_printed_rates" in (source.get("warnings") or []) else None,
        "product_family": source.get("product_family") or source.get("category"),
        "quantity": _first(source.get("quantity"), source.get("ordered_quantity")),
        "unit": source.get("uom"),
        "pricing": {
            "unit_price": source.get("unit_price"),
            "gross_unit_price": source.get("gross_unit_price"),
            "net_unit_price": source.get("net_unit_price"),
            "price_unit": source.get("price_unit"), "currency": source.get("currency"),
            "discount_percent": source.get("discount_percent"),
            "discount_amount": source.get("discount_amount"),
        },
        "amounts": {
            "net": source.get("line_net_amount"), "total": source.get("line_total"),
        },
        "delivery": {
            "date": _first(
                source.get("requested_delivery_date"),
                source.get("delivery_date"),
            ),
            "confirmed_date": source.get("confirmed_delivery_date"),
            "week": _first(
                source.get("delivery_week"),
                source.get("delivery_period"),
            ),
            "period": source.get("delivery_period"),
            "schedule": source.get("delivery_schedule") or source.get("schedule_lines"),
            "site": source.get("delivery_site"),
        },
        "status": source.get("validation_status"), "confidence": source.get("confidence"),
        "reference_confidence": source.get("material_reference_confidence"),
        "reference_status": source.get("material_reference_status"),
        "warnings": source.get("warnings"),
        "evidence": {
            "page": source.get("page"), "bbox": source.get("bbox"),
            "source_material_reference": source.get("material_reference_source_value"),
        },
    })


def _charge(source: dict[str, Any]) -> dict[str, Any]:
    return _compact({
        "type": source.get("charge_type"), "description": source.get("description"),
        "reference": source.get("supplier_reference") or source.get("code"),
        "quantity": source.get("quantity"), "unit_price": source.get("unit_price"),
        "amount": source.get("amount"), "currency": source.get("currency"),
        "page": source.get("page"), "bbox": source.get("bbox"),
    })


def build_clean_output(payload: dict[str, Any], source_filename: str | None = None) -> dict[str, Any]:
    """Create a compact contract without deleting diagnostic fields from payload."""
    po = _find_purchase_order(payload)
    header = po.get("purchase_order") or po if po else {}
    document = payload.get("document") or po.get("document") or {}
    source_quality = payload.get("quality") or {}
    document_type = (
        document.get("primary_document_type")
        or document.get("detected_document_type")
        or document.get("document_type")
    )
    decision = payload.get("extraction_decision") or {}
    output_quality = payload.get("output_quality") or {}
    validation = po.get("validation") or {}
    totals = po.get("totals") or {}
    grouped_numbers = [
        field for item in payload.get("customer_order_references") or []
        if (field := _field(item))
    ]

    parties = {role: _party(po.get(role) or {}) for role in PARTY_ROLES}
    addresses = [_business_address(item) for item in po.get("business_addresses") or []]
    explicit_billing_address = _source_explicit_billing_address(payload)
    if explicit_billing_address:
        addresses = [
            item for item in addresses if item.get("role") != "bill_to"
        ] + [_business_address(explicit_billing_address)]
    addresses = _complete_business_addresses(po, addresses)
    delivery_addresses = [item for item in addresses if item.get("role") == "ship_to"]
    primary_delivery = delivery_addresses[0] if len(delivery_addresses) == 1 else None
    parties = _reconcile_clean_parties(parties, primary_delivery, payload)
    parties = _align_party_addresses(parties, addresses)
    primary_delivery = _align_primary_delivery_party(primary_delivery, parties)
    for address in addresses:
        _publish_address_value_contract(address)
    parties = _canonicalize_parties(_merge_address_party_metadata(parties, addresses))
    parties = {
        role: _compact({key: value for key, value in party.items() if key != "address"})
        for role, party in parties.items()
    }
    role_addresses = _role_address_contract(
        addresses,
        primary_delivery,
        po.get("delivery_address_selection"),
    )
    order_fields = {
        "customer_order_number": _field(
            _first_field(header.get("number"), header.get("order_number"))
        ),
        "order_date": _field(header.get("order_date")),
        "currency": _field(header.get("currency")),
        "customer_reference": _field(header.get("customer_reference")),
        "supplier_reference": _field(header.get("vendor_reference")),
        "quote_number": _field(header.get("quote_number")),
        "quote_numbers": [
            field for item in header.get("quote_numbers") or []
            if (field := _field(item))
        ],
        "derogation_number": _field(header.get("derogation_number")),
        "derogation_numbers": [
            field for item in header.get("derogation_numbers") or []
            if (field := _field(item))
        ],
        "contract_number": _field(header.get("contract_number")),
        "project_number": _field(header.get("project_number")),
        "requested_delivery_date": _field(
            _first_field(
                header.get("expected_delivery_date"),
                header.get("required_date"),
            )
        ),
        "customer_agency_code": _field(
            _first_field(
                header.get("customer_agency_code"),
                po.get("customer_agency_code"),
            )
        ),
    }
    clean = {
        "schema_version": "jin-clean-extraction-v3",
        "generator": {"runtime": __version__, "core": document.get("engine_version")},
        "document": {
            "filename": source_filename or document.get("filename"),
            "sha256": document.get("sha256"), "mime_type": document.get("mime_type"),
            "type": document_type,
            "classification": {
                "document_type": document_type,
                "confidence": source_quality.get("classification_confidence"),
                "source": "jin-model",
            },
            "format": document.get("format_family") or document.get("format"),
            "page_count": document.get("page_count") or len(po.get("pages") or payload.get("pages") or []),
            "languages": document.get("detected_languages") or document.get("language"),
            "processing_seconds": document.get("processing_duration_seconds"),
            "order_structure": document.get("order_structure"),
            "grouped_order_count": document.get("grouped_order_count"),
            "references": {
                "customer_order_number": _field(
                    (payload.get("document_references") or {}).get("customer_order_number")
                ),
                "request_for_quotation_number": _field(
                    (payload.get("document_references") or {}).get("request_for_quotation_number")
                ),
                "referenced_order_number": _field(
                    (payload.get("document_references") or {}).get("referenced_order_number")
                ),
                "customer_order_numbers": grouped_numbers,
            },
            "tax_identifiers": payload.get("document_tax_identifiers"),
        },
        "order": {
            **order_fields,
            "customer_order_numbers": grouped_numbers,
            "groups": payload.get("grouped_orders"),
            "parties": parties,
            "addresses": role_addresses,
            "line_items": [_line(item) for item in po.get("lines") or []],
            "additional_charges": [_charge(item) for item in po.get("additional_charges") or []],
            "quote_references": po.get("quote_references"),
            "derogation_references": po.get("derogation_references"),
            "totals": {key: totals.get(key) for key in (
                "subtotal", "total_discount", "total_surcharge", "total_freight", "total_shipping",
                "total_net", "total_before_tax", "total_vat", "total_tax", "total_gross",
                "grand_total", "amount_due", "currency",
            )} | ({"calculated_document_net": totals.get("calculated_document_net")}
                  if totals.get("total_net") is None else {}),
            "commercial_terms": po.get("commercial"), "logistics": po.get("logistics"),
            "tax_identifiers": po.get("tax_identifiers"),
        } if po else None,
        "quotation": payload.get("quotation_extraction"),
        "quality": {
            "classification_confidence": source_quality.get("classification_confidence"),
            "decision": decision.get("status"), "requires_review": decision.get("requires_review", True),
            "review_reasons": decision.get("reasons"),
            "business_validation": validation,
            "output_audit": {
                "status": output_quality.get("status"),
                "issues": output_quality.get("issues"),
                "repairs": output_quality.get("repair_count"),
            },
            "order_number": payload.get("order_number_check"),
            "qualification": decision.get("qualification"),
        },
        "reference_data": payload.get("reference_data"),
    }
    clean["order"] = _normalize_extracted_spacing(clean["order"])
    clean["quotation"] = _normalize_extracted_spacing(clean["quotation"])
    clean["document"]["references"] = _normalize_extracted_spacing(clean["document"]["references"])
    clean["quality"]["order_number"] = _normalize_extracted_spacing(clean["quality"]["order_number"])
    compact = _compact(clean)
    compact.setdefault("quality", {})
    return compact
