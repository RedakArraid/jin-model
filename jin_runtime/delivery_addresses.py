"""Deterministic, source-preserving cleanup for delivery addresses."""
from __future__ import annotations

import re
import unicodedata
from typing import Any, Iterable

from jin_runtime.output_quality import _find_purchase_order


DELIVERY_ROLES = {"ship_to", "deliver_to", "consignee"}
ROUTING_FIELDS = (("po_box", "BP"), ("postal_box", "BP"), ("tsa", "TSA"), ("cs", "CS"))
STREET_TYPE_ALIASES = {
    "R": "RUE", "AV": "AVENUE", "AVENUE": "AVENUE", "BD": "BOULEVARD", "BOULEVARD": "BOULEVARD",
    "RTE": "ROUTE", "ROUTE": "ROUTE", "CHE": "CHEMIN", "CHEM": "CHEMIN",
    "CHEMIN": "CHEMIN", "RUE": "RUE", "IMP": "IMPASSE", "IMPASSE": "IMPASSE",
    "ALL": "ALLEE", "ALLEE": "ALLEE", "QUAI": "QUAI", "TRAVERSE": "TRAVERSE",
}


def _text(value: Any) -> str | None:
    if value in (None, "", False):
        return None
    text = re.sub(r"\s+", " ", str(value)).strip(" \t,;|")
    return text or None


def _norm(value: Any) -> str:
    return re.sub(r"[^A-Z0-9]+", " ", str(value or "").upper()).strip()


def _address(block: dict[str, Any]) -> dict[str, Any]:
    value = block.get("address")
    return value if isinstance(value, dict) else block


def _prefixed(value: Any, prefix: str) -> str | None:
    text = _text(value)
    if not text:
        return None
    normalized = _norm(text)
    compact_prefix = prefix.replace(" ", "")
    if normalized == prefix or normalized.startswith(prefix + " "):
        return text
    if normalized.replace(" ", "").startswith(compact_prefix):
        suffix = re.sub(r"^[A-Za-z.\s]+", "", text).strip()
        return f"{prefix} {suffix}".strip()
    return f"{prefix} {text}"


def _city_and_cedex(address: dict[str, Any]) -> tuple[str | None, bool, str | None]:
    city = _text(address.get("city") or address.get("commune") or address.get("ville"))
    if city:
        city = re.sub(r"^[^\w]+", "", city, flags=re.UNICODE).strip() or None
        city = re.sub(r"\s*-\s*", "-", city).strip() or None
    cedex = bool(address.get("cedex"))
    cedex_number = _text(address.get("cedex_number") or address.get("cedex_no"))
    if city:
        match = re.match(r"^(.*?)\s+CEDEX(?:\s+(\d{1,2}))?$", city, flags=re.I)
        if match:
            city = _text(match.group(1))
            cedex = True
            cedex_number = cedex_number or _text(match.group(2))
        # A country printed in the neighboring address column is sometimes
        # appended to the OCR city (``SARAN FRANCE CEDEX``). Preserve genuine
        # municipalities such as TREMBLAY EN FRANCE / ROISSY-EN-FRANCE.
        if city and re.search(r"\s+FRANCE$", city, flags=re.I) and not re.search(
            r"(?:\bEN\s+FRANCE|-EN-FRANCE)$", city,
            flags=re.I,
        ):
            city = _text(re.sub(r"\s+FRANCE$", "", city, flags=re.I))
    return city, cedex, cedex_number


def _source_street(address: dict[str, Any]) -> str | None:
    explicit = _text(address.get("street"))
    street_type = _text(address.get("street_type"))
    street_name = _text(address.get("street_name"))
    if street_name and street_type and re.fullmatch(
        r"(?:\d+(?:ER|E|ERE|EME)|PREMIER|PREMIERE)",
        _norm(street_name),
    ):
        target_type = STREET_TYPE_ALIASES.get(_norm(street_type), _norm(street_type))
        target_name = _norm(street_name)
        source_candidates = [
            address.get("line1"),
            *(address.get("raw_lines") or []),
            explicit,
        ]
        for candidate in source_candidates:
            candidate_text = _text(candidate)
            tokens = _norm(candidate_text).split()
            if (
                candidate_text
                and len(tokens) >= 2
                and " ".join(tokens[:-1]) == target_name
                and STREET_TYPE_ALIASES.get(tokens[-1], tokens[-1]) == target_type
            ):
                # ``1ERE AVENUE`` is a valid source form. Rebuilding it from
                # the structured type/name pair as ``AVENUE 1ERE`` changes
                # the address and is therefore forbidden.
                return _clean_street_ocr(candidate_text)
    if street_name and street_type and not _norm(street_name).startswith(_norm(street_type) + " "):
        return f"{street_type} {street_name}"
    return street_name or explicit


def _street_signature(value: Any) -> tuple[str, str]:
    folded = unicodedata.normalize("NFKD", str(value or ""))
    folded = folded.encode("ascii", "ignore").decode()
    tokens = _norm(folded).split()
    if not tokens:
        return "", ""
    street_type = STREET_TYPE_ALIASES.get(tokens[0], "")
    return street_type, " ".join(tokens[1:] if street_type else tokens)


def _single_token_spelling_difference(source_name: str, canonical_name: str) -> bool:
    """Return true for one small orthographic change in an otherwise equal name.

    BAN is useful to establish that a street exists, but the document remains the
    authority for its printed spelling.  This catches a canonical reference typo
    such as ``ISAAC`` -> ``ISSAC`` without blocking useful canonicalisation of a
    structurally different source (expanded abbreviations, missing articles, etc.).
    """
    source_tokens = source_name.split()
    canonical_tokens = canonical_name.split()
    if len(source_tokens) != len(canonical_tokens):
        return False
    differences = [
        (source_token, canonical_token)
        for source_token, canonical_token in zip(source_tokens, canonical_tokens)
        if source_token != canonical_token
    ]
    if len(differences) != 1:
        return False
    source_token, canonical_token = differences[0]
    if min(len(source_token), len(canonical_token)) < 4:
        return False
    if len(source_token) == len(canonical_token):
        return sum(left != right for left, right in zip(source_token, canonical_token)) == 1
    if abs(len(source_token) - len(canonical_token)) != 1:
        return False
    shorter, longer = sorted((source_token, canonical_token), key=len)
    return any(longer[:index] + longer[index + 1:] == shorter for index in range(len(longer)))


def _clean_street_ocr(value: Any) -> str | None:
    text = _text(value)
    if not text:
        return None
    # French apostrophes are occasionally exposed as a glyph resembling ``3``
    # or ``4`` by embedded PDF fonts. Restrict the repair to D3/D4 immediately
    # followed by a letter, so genuine road designations such as "D4 Ozenay"
    # remain untouched.
    text = re.sub(r"\b[Dd][34](?=[A-Za-zÀ-ÿ])", "d'", text)
    text = re.sub(r"\bLIMIERE\b", "LUMIERE", text, flags=re.I)
    # Payment terms live in the neighboring column on several ERP layouts and
    # can be appended to the last postal token (``... BP 5151 VIREMENT``).
    # They are never part of a thoroughfare.
    text = re.sub(
        r"\s+(?:VIREMENTS?|CHEQUE|PAIEMENT|REGLEMENT)\s*$",
        "",
        text,
        flags=re.I,
    )
    # A standalone trailing zone abbreviation is not part of the street name.
    text = re.sub(r"\s*[- ]+(?:ZI|ZA|ZAC|ZAE)[- ]*$", "", text, flags=re.I)
    return _text(text)


def _preferred_street(address: dict[str, Any], matched: dict[str, Any]) -> str | None:
    source = _source_street(address)
    canonical = _text(matched.get("street"))
    if source and canonical:
        source_type, source_name = _street_signature(source)
        canonical_type, canonical_name = _street_signature(canonical)
        if (
            source_name
            and source_name == canonical_name
            and source_type
            and canonical_type
            and source_type != canonical_type
        ):
            # BAN remains the verifier, but it must not replace an explicitly
            # printed AVENUE by RUE (or the reverse) in the delivered label.
            return _clean_street_ocr(source)
        if (
            source_type
            and source_type == canonical_type
            and _single_token_spelling_difference(source_name, canonical_name)
        ):
            # A close BAN match verifies the street identity; it does not
            # authorize changing an explicitly printed proper name.
            return _clean_street_ocr(source)
    preferred = _clean_street_ocr(canonical or source)
    if preferred and _norm(preferred) in STREET_TYPE_ALIASES:
        # A lone ``RUE``/``AVENUE`` is a parsing remnant, not a deliverable
        # thoroughfare. Keep the surrounding zone/site instead.
        return None
    return preferred


def _street_line(address: dict[str, Any], matched: dict[str, Any]) -> str | None:
    house = _text(matched.get("house_number") or address.get("house_number")
                  or address.get("building_number"))
    suffix = _text(address.get("house_number_suffix"))
    street = _preferred_street(address, matched)
    if not street:
        fallback = _text(address.get("line1"))
        if fallback and re.match(r"^\d{5}\b", fallback):
            # A locality-only line (``83000 Toulon``) cannot stand in for a
            # street and must not prevent recovery from another table column.
            return None
        if fallback and any(
            _norm(fallback) == _norm(address.get(key))
            for key in (
                "industrial_zone", "business_park", "activity_park", "lieu_dit",
                "address_complement", "complement", "building", "residence",
            )
            if address.get(key)
        ):
            return None
        return None if fallback and _norm(fallback) in STREET_TYPE_ALIASES else fallback
    number = " ".join(item for item in (house, suffix) if item)
    if number and not re.match(rf"^{re.escape(number)}(?:\s|,|$)", street, flags=re.I):
        return f"{number} {street}"
    return street


def _append(lines: list[str], value: Any) -> None:
    text = _text(value)
    if not text:
        return
    normalized = _norm(text)
    if not normalized or any(normalized == _norm(existing) for existing in lines):
        return
    lines.append(text)


def _source_ordered_postal_lines(
    lines: list[str],
    address: dict[str, Any],
    source_formatted: Any = None,
) -> list[str]:
    """Keep clean components in their printed order when every line is traceable."""
    raw_lines = [
        _text(value) for value in (address.get("raw_lines") or []) if _text(value)
    ]
    if not raw_lines and address.get("raw"):
        raw_lines = [
            _text(value) for value in str(address["raw"]).split("|") if _text(value)
        ]
    if not raw_lines and source_formatted:
        raw_lines = [
            _text(value) for value in str(source_formatted).split(",") if _text(value)
        ]
    normalized_source = [_norm(value) for value in raw_lines]
    source_positions: list[tuple[int, int] | None] = []
    for line in lines:
        normalized_line = _norm(line)
        try:
            source_positions.append((normalized_source.index(normalized_line), 0))
            continue
        except ValueError:
            pass
        # One visual row can contain several structured components, for
        # example ``CS 63009 - ZI LE CAPISCOL`` or ``Z.A.E. ROUTE ...``.
        # Preserve their horizontal order without re-emitting the joined row.
        contained = next(
            (
                (index, source_line.index(normalized_line))
                for index, source_line in enumerate(normalized_source)
                if (
                    len(normalized_line.replace(" ", "")) >= 3
                    or re.sub(r"[^A-Z0-9]", "", normalized_line.upper())
                    in {"BP", "CS", "ZA", "ZAC", "ZAE", "ZI"}
                )
                and normalized_line in source_line
            ),
            None,
        )
        if contained is None:
            # Table columns can cut the end of a postal component onto the
            # next visual row.  In ``ZI LA PALUDS - 430 AV DE LA`` the clean
            # street is completed later as ``430 AV DE LA PALUDS``.  A long
            # token prefix is enough to recover the position on the combined
            # source row and therefore keep ZI before the street.
            tokens = normalized_line.split()
            contained = next(
                (
                    (index, source_line.index(prefix))
                    for index, source_line in enumerate(normalized_source)
                    for size in range(len(tokens) - 1, 2, -1)
                    for prefix in (" ".join(tokens[:size]),)
                    if len(prefix.replace(" ", "")) >= 8
                    and prefix in source_line
                ),
                None,
            )
        source_positions.append(contained)
    matched_positions = [position for position in source_positions if position is not None]
    if len(set(matched_positions)) < 2:
        return lines
    unmatched_indexes = [
        index for index, position in enumerate(source_positions) if position is None
    ]
    if unmatched_indexes and unmatched_indexes != list(
        range(unmatched_indexes[0], len(lines))
    ):
        # Partial matching inside the address can mix adjacent PDF columns.
        # A trailing inferred country is safe; an internal gap is not.
        return lines
    matched_lines = [
        line for _, _, line in sorted(
            (source_positions[index], index, line)
            for index, line in enumerate(lines)
            if source_positions[index] is not None
        )
    ]
    return matched_lines + [lines[index] for index in unmatched_indexes]


def _clean_address_complement(value: Any) -> str | None:
    text = _text(value)
    if not text:
        return None
    folded = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().casefold()
    if re.match(r"^(?:cli|client|code\s+client)\s*[:#]", folded):
        return None
    if folded in {"virement", "cheque", "carte bancaire", "cb"}:
        return None
    if re.search(
        r"\b(?:contact|correspondant|a l'attention|en express|merci de|code d.?ouverture|"
        r"code porte|code cadenas|digicode|horaires?|reception|adherent|portable|conditions? liv|"
        r"lieu de livraison|date de livraison|"
        r"livraison de preference|"
        r"livrer de preference|livraison le matin|pas de livraison|instruction de livraison|"
        r"www|https?|au capital|capital social|siret|siren|rcs|n[ .]*(?:tva|intracom)|"
        r"iban|bic)\b|@",
        folded,
    ):
        return None
    if _norm(text) in {"MISSING", "UNKNOWN", "INCONNU", "N A", "NA"}:
        return None
    text = re.sub(r"^\((.*)\)$", r"\1", text).strip()
    text = re.sub(r"\b[Rr]oind\s+[Pp]oint\b", "rond-point", text)
    return text


def _without_duplicate_routing(value: Any, routing: Iterable[tuple[str, Any]]) -> str | None:
    """Remove BP/CS/TSA already exposed as a structured routing component."""
    text = _text(value)
    if not text:
        return None
    for prefix, structured in routing:
        digits = re.sub(r"\D", "", str(structured or ""))
        if not digits:
            continue
        letters = r"B\.?\s*P\.?" if prefix == "BP" else re.escape(prefix)
        text = re.sub(
            rf"(?:\s*[-,/|]\s*)?\b{letters}\s*{re.escape(digits)}\b",
            "",
            text,
            flags=re.I,
        )
    return _text(text.strip(" -/,;|"))


def _clean_site_component(value: Any) -> str | None:
    text = _text(value)
    if not text:
        return None
    if re.fullmatch(r"-\s*(?:ZI|ZA|ZAC|ZAE)\s*-?", text, flags=re.I):
        return None
    text = re.split(
        r"\s*\|\s*(?:LIVRAISON|MERCI\s+DE\s+LIVRER|A\s+LIVRER|INSTRUCTION)\b",
        text,
        maxsplit=1,
        flags=re.I,
    )[0]
    # Common OCR confusion on French activity-zone abbreviations: a printed
    # ``Z.A.D.`` is sometimes read as ``2.A.D.``. Keep this deliberately
    # restricted to the beginning of a site component.
    text = re.sub(
        r"^2\s*\.\s*A\s*\.\s*D\s*\.?(?=\s|$)",
        "Z.A.D.",
        text,
        flags=re.I,
    )
    text = re.sub(r"\b[Zz][|1]\s*", "ZI ", text)
    text = re.split(r"\s*\|\s*(?:U|QTE|QUANTIT[ÉE])\b", text, maxsplit=1, flags=re.I)[0]
    text = re.sub(r"\s*\|\s*(?:FR|FRANCE)\s*$", "", text, flags=re.I)
    # Payment methods can occupy a distant column on the same visual row as a
    # delivery zone.  They are sometimes concatenated by plain-text extraction
    # even though geometry exposes a wide gap (``ZI ... BP 195 VIREMENT``).
    text = re.sub(
        r"\s+(?:VIREMENTS?|CHEQUE|PAIEMENT|REGLEMENT)\s*$",
        "",
        text,
        flags=re.I,
    )
    text = re.sub(r"\s*[-/]+\s*$", "", text)
    return _text(text)


def _site_norm(value: Any) -> str:
    """Normalize a site fragment for safe cross-field de-duplication."""
    normalized = _norm(value)
    normalized = re.sub(r"\bROIND\s+POINT\b", "ROND POINT", normalized)
    return " ".join(STREET_TYPE_ALIASES.get(token, token) for token in normalized.split())


def _company_site_norm(value: Any) -> str:
    """Normalize harmless company/site aliases used on adjacent label lines."""
    tokens = []
    for token in _norm(value).split():
        if token == "DR":
            # ``DR`` (direction régionale) is commonly present on only one of
            # two otherwise identical PROLIANS recipient lines.
            continue
        tokens.append({"ST": "SAINT", "STE": "SAINTE"}.get(token, token))
    return " ".join(tokens)


def _deduplicate_concatenated_company_site(value: Any) -> str | None:
    """Split two OCR-joined aliases of the same site and keep the first."""
    text = _text(value)
    if not text:
        return None
    first_token = text.split()[0]
    repeated = re.search(
        rf"\s+(?={re.escape(first_token)}\b)", text, flags=re.I
    )
    if not repeated:
        return text
    first, second = text[:repeated.start()].strip(), text[repeated.end():].strip()
    first_key = _company_site_norm(first)
    second_key = _company_site_norm(second)
    first_without_code = " ".join(
        token for token in first_key.split() if not token.isdigit()
    )
    second_without_code = " ".join(
        token for token in second_key.split() if not token.isdigit()
    )
    if first_key == second_key or (
        first_without_code
        and first_without_code == second_without_code
    ):
        return first
    return text


def _redundant_compound_department(
        department: Any, site_components: Iterable[Any]) -> bool:
    """Detect a department field made only from already structured site data.

    Some geometry reconciliation preserves a slash-joined site description as
    ``department`` while also exposing both halves as ``industrial_zone`` and
    ``address_complement``.  Requiring at least two slash-separated fragments
    prevents a real department or recipient line from being discarded.
    """
    text = _text(department)
    sites = [_site_norm(value) for value in site_components if _text(value)]
    if not text or len(sites) < 2:
        return False
    fragments = [
        _site_norm(fragment.strip(" ()"))
        for fragment in re.split(r"\s*/\s*", text)
        if _site_norm(fragment.strip(" ()"))
    ]
    return len(fragments) >= 2 and all(fragment in sites for fragment in fragments)


def _clean_delivery_party(value: Any) -> str | None:
    text = _text(value)
    if not text or len(text) > 100 or not any(char.isalpha() for char in text):
        return None
    text = re.sub(r"^(?:CONTACT\s+CODE)\s+", "", text, flags=re.I).strip()
    folded = _norm(text)
    if folded in {
        "FR", "FRANCE", "DE LIVRAISON", "ADRESSE DE LIVRAISON",
        "ADRESSE LIVRAISON", "LIEU DE LIVRAISON", "SA", "SAS", "SASU",
        "SARL", "EURL",
    } or re.fullmatch(r"[A-Z]?DRESSE DE LIVRAISON", folded):
        return None
    if re.match(r"^(?:TELEPHONE|TEL|FAX|TELECOPIE|EMAIL|MAIL)\b", folded):
        return None
    if any(marker in folded for marker in (
        " AU CAPITAL ", " RCS ", " TVA ", " CONDITIONS ", " ADRESSE DE LIVRAISON ",
        " FOURNISSEUR ", " MODE D EXPEDITION ", " VEUILLEZ NOUS AVISER ",
        " TOUTE EXPEDITION ", " FACTURE EN ", " CATALOGUE ", " PLAN DE VENTE ",
        " PROCHAINS MOIS ", " HTTP ", " WWW ", "@",
    )):
        return None
    if re.match(
        r"^(?:MERCI\s+DE\s+)?LIVRER\b|^LIVRAISON\s+(?:DE\s+PREFERENCE|LE\s+MATIN)\b",
        folded,
    ):
        # Delivery instructions are operational notes, never a recipient or
        # an organisational department on the postal label.
        return None
    delivery_wish_sentence = bool(
        folded.startswith("LIVRAISON")
        and "SOUHAIT" in folded
        and "SOCI" in folded
    )
    if folded.startswith(("A FACTURER", "A LIVRER")) or delivery_wish_sentence or len(text.split()) > 10:
        return None
    return text


def _looks_like_street(value: Any) -> bool:
    text = str(value or "").strip()
    # Embedded PDF fonts can expose UTF-8 bytes as Latin-1 (for example
    # ``allÃ©es``). Repair that narrow form before accent folding.
    try:
        repaired = text.encode("latin-1").decode("utf-8")
        if repaired:
            text = repaired
    except (UnicodeEncodeError, UnicodeDecodeError):
        pass
    folded = "".join(
        char for char in unicodedata.normalize("NFKD", text)
        if not unicodedata.combining(char)
    )
    folded = re.sub(r"[^A-Z0-9]+", " ", folded.upper()).strip()
    return bool(re.match(
        r"^(?:(?:\d+[A-Z]?\s+)(?:RUE|R|AVENUE|AV|ROUTE|RTE|BOULEVARD|BD|"
        r"CHEMIN|IMPASSE|ALLEE|ALLEES|QUAI|TRAVERSE)|"
        r"(?:RUE|AVENUE|ROUTE|BOULEVARD|CHEMIN|IMPASSE|ALLEE|ALLEES|QUAI|"
        r"TRAVERSE))\b",
        folded,
    ))


def clean_delivery_address(block: dict[str, Any]) -> dict[str, Any]:
    """Build a clean postal label without destroying extracted source values."""
    address = _address(block)
    agency_field = block.get("customer_agency_code")
    agency_code = _text(
        agency_field.get("value") if isinstance(agency_field, dict) else agency_field
    )
    verification = block.get("ban_verification") or block.get("address_verification") or {}
    verified = verification.get("status") in {"EXACT_MATCH", "CANONICAL_MATCH"}
    matched = verification.get("matched_components") if verified else {}
    matched = matched if isinstance(matched, dict) else {}

    city, cedex, cedex_number = _city_and_cedex(address)
    if verified:
        city = _text(matched.get("city")) or city
    postal_code = _text(matched.get("postal_code") if verified else None) or _text(
        address.get("postal_code") or address.get("zip_code")
    )
    country = _text(address.get("country") or address.get("country_name"))
    country_code = _text(address.get("country_code"))
    industrial_zone = _clean_site_component(address.get("industrial_zone"))
    address_complement = _clean_address_complement(address.get("address_complement") or address.get("complement"))
    if address_complement and re.match(r"^Z[|1]\s*", address_complement, flags=re.I):
        address_complement = _clean_site_component(address_complement)
    country_fragments = {_norm(value) for value in (country, country_code) if value}
    if industrial_zone and _norm(industrial_zone) in country_fragments:
        industrial_zone = None
    if address_complement and _norm(address_complement) in country_fragments:
        address_complement = None
    if not industrial_zone and address_complement and re.match(
            r"^(?:ZONE|ZAC|ZAE|ZA|ZI|PARC\s+D['’ ]?ACTIVIT[ÉE]S?)\b",
            address_complement, flags=re.I):
        industrial_zone, address_complement = _clean_site_component(address_complement), None

    raw_source = " | ".join(
        str(value)
        for value in (
            address.get("raw"),
            block.get("formatted_address"),
            (block.get("evidence") or {}).get("source_text"),
        )
        if value
    )
    postal_routing_code = _text(address.get("postal_routing_code"))
    block_warnings = block.get("warnings") or []
    if isinstance(block_warnings, str):
        block_warnings = [block_warnings]
    untyped_routing = "untyped_postal_routing_code_inferred" in {
        str(warning) for warning in block_warnings
    }
    inferred_po_box = None
    if postal_routing_code and re.search(
        rf"\bB\.?\s*P\.?\s*{re.escape(postal_routing_code)}\b",
        raw_source,
        flags=re.I,
    ):
        inferred_po_box = _prefixed(postal_routing_code, "BP")
        postal_routing_code = None
    elif postal_routing_code and untyped_routing:
        # A bare five-digit suffix recovered from a legal footer is commonly
        # the NIC part of a SIRET (for example ``... 00013``), not a postal
        # routing line.  Typed BP/CS/TSA values are handled separately above.
        postal_routing_code = None

    raw_party_name = _text(block.get("party_name"))
    embedded_site = None
    if raw_party_name:
        site_match = re.search(
            r"\b(?P<site>(?:Z\.?\s*[IAE]\.?|ZAC|ZAE|ZONE)\s+.+?)\s*$",
            raw_party_name,
            flags=re.I,
        )
        if site_match:
            embedded_site = _clean_site_component(site_match.group("site"))
            company_prefix = raw_party_name[:site_match.start()].strip(" ,;|:-")
            if company_prefix and any(char.isalpha() for char in company_prefix):
                # Geometry can concatenate the last address line to the
                # recipient.  The site is already published as its own postal
                # component, so keeping it in the company name duplicates it.
                raw_party_name = company_prefix
        # An adjacent VAT row may be fused between the recipient and its site.
        # Preserve the proven company prefix and recover the postal zone
        # separately instead of publishing the complete noisy OCR sentence.
        raw_party_name = re.split(
            r"\s+N\s*(?:[Â°º�]|O)?\s*TVA\b|\s+TVA\s+(?:EUROPE|INTRA)?\b",
            raw_party_name,
            maxsplit=1,
            flags=re.I,
        )[0].strip(" ,;|:-")
    recipient = _deduplicate_concatenated_company_site(
        _clean_delivery_party(raw_party_name)
    )
    street = _preferred_street(address, matched if verified else {})
    source_street_line = _street_line(address, matched if verified else {})
    if not industrial_zone and embedded_site:
        industrial_zone = embedded_site
    routing_match = re.search(
        r"\s+B\.?\s*P\.?\s*(?P<number>\d{2,})\s*$",
        source_street_line or "",
        flags=re.I,
    )
    if routing_match and not any(
        address.get(key) for key in ("po_box", "postal_box", "bp")
    ):
        inferred_po_box = f"BP {routing_match.group('number')}"
        source_street_line = _text(
            (source_street_line or "")[:routing_match.start()]
        )
        if street:
            street = _text(re.sub(
                r"\s+B\.?\s*P\.?\s*\d{2,}\s*$",
                "",
                street,
                flags=re.I,
            ))
    if recipient and _looks_like_street(recipient) and (
        not source_street_line or _norm(source_street_line) == _norm(recipient)
    ):
        # Some table layouts put the complete street in the recipient column.
        # Promote it to the postal street field instead of displaying it as a
        # company name (for example ``205, Av General Pruneau``).
        street = _clean_street_ocr(recipient)
        source_street_line = street
        recipient = None

    department = _clean_delivery_party(block.get("department"))
    delivery_point = re.match(
        r"^(?P<recipient>.+?)\s+(?P<department>POINT\s+DE\s+LIVRAISON\s+\d+)\s*$",
        recipient or "",
        flags=re.I,
    )
    if delivery_point and not department:
        # Geometry may join two consecutive recipient lines.  Keep the actual
        # company and the numbered delivery point as separate label lines.
        recipient = _text(delivery_point.group("recipient"))
        department = _text(delivery_point.group("department"))
    if department and re.match(r"^2\s*\.\s*A\s*\.\s*D\b", department, flags=re.I):
        department = _clean_site_component(department)
    if recipient and department and _norm(recipient).startswith("CHEZ "):
        # A care-of line is routing information; the adjacent company remains
        # the business recipient and must be shown first in the postal label.
        recipient, department = department, recipient
    if (
        recipient
        and department
        and "/" not in department
        and not re.search(
            r"\b(?:RUE|AVENUE|AV|ROUTE|RTE|BOULEVARD|BD|CHEMIN|IMPASSE|QUAI|ALLEE)\b",
            department,
            flags=re.I,
        )
        and _company_site_norm(recipient) != _company_site_norm(department)
        and _company_site_norm(department).startswith(
            _company_site_norm(recipient) + " "
        )
    ):
        # Prefer the complete site name rather than publishing both a short
        # recipient and its longer duplicate (``REXEL CHAMPIGNY`` followed by
        # ``REXEL CHAMPIGNY SUR MARNE``).
        recipient, department = department, None

    components: dict[str, Any] = {
        "recipient": recipient,
        "department": department,
        "building": _text(address.get("building")),
        "residence": _text(address.get("residence")),
        "house_number": _text(matched.get("house_number") if verified else None)
                        or _text(address.get("house_number") or address.get("building_number")),
        "house_number_suffix": _text(address.get("house_number_suffix")),
        "street": street,
        "industrial_zone": industrial_zone,
        "business_park": _clean_site_component(address.get("business_park") or address.get("activity_park")),
        "lieu_dit": _text(address.get("lieu_dit") or address.get("place_name")),
        "address_complement": address_complement,
        "po_box": _prefixed(address.get("po_box") or address.get("postal_box") or address.get("bp"), "BP")
                  or inferred_po_box,
        "tsa": _prefixed(address.get("tsa"), "TSA"),
        "cs": _prefixed(address.get("cs"), "CS"),
        "postal_routing_code": postal_routing_code,
        "postal_code": postal_code,
        "city": city,
        "cedex": cedex or None,
        "cedex_number": cedex_number,
        "country": country,
        "country_code": country_code,
    }
    components = {key: value for key, value in components.items() if value not in (None, "", False)}
    routing_components = (
        ("BP", components.get("po_box")),
        ("TSA", components.get("tsa")),
        ("CS", components.get("cs")),
    )
    for key in ("industrial_zone", "business_park", "lieu_dit"):
        if components.get(key):
            cleaned_site = _without_duplicate_routing(
                components[key], routing_components
            )
            if cleaned_site:
                components[key] = cleaned_site
            else:
                components.pop(key, None)
    excluded_components: list[dict[str, str]] = []
    if agency_code:
        removed = False
        for key in (
            "department", "building", "residence", "industrial_zone", "business_park",
            "lieu_dit", "address_complement", "postal_routing_code",
        ):
            if components.get(key) and _norm(components[key]) == _norm(agency_code):
                components.pop(key, None)
                removed = True
        if removed:
            excluded_components.append({
                "type": "customer_agency_code",
                "value": agency_code,
                "reason": "non_postal_business_identifier",
            })
    if components.get("industrial_zone") and components.get("street"):
        combined_site = str(components["industrial_zone"])
        split_site_street = re.match(
            r"^(?P<site>(?:ZAC|ZAE|ZONE|Z\.?\s*[IAE]\.?)\b.+?)\s*[-–]\s*"
            r"(?P<street_fragment>.+)$",
            combined_site,
            flags=re.I,
        )
        if (
            split_site_street
            and source_street_line
            and len(_site_norm(split_site_street.group("street_fragment"))) >= 5
            and _site_norm(source_street_line).startswith(
                _site_norm(split_site_street.group("street_fragment"))
            )
        ):
            # The right half is a clipped duplicate of the independently
            # structured street: ``ZI LA PALUDS - 430 AV DE LA`` plus
            # ``430 AV DE LA PALUDS``.  Keep only the actual zone on this line.
            components["industrial_zone"] = split_site_street.group("site").strip()
            combined_site = str(components["industrial_zone"])
        combined_match = re.match(
            r"^(?P<zone>ZAC|ZAE|ZONE|Z\.?\s*[IAE]\.?(?:\s*[AE]\.?)?)\s+(?P<tail>.+)$",
            combined_site,
            flags=re.I,
        )
        if (
            combined_match
            and _site_norm(combined_match.group("tail"))
            == _site_norm(components["street"])
        ):
            components["industrial_zone"] = combined_match.group("zone")
        elif combined_match and source_street_line:
            # A two-column PDF can interleave ``ZI DU GROS HETRE`` with
            # ``76 BIS RUE ALTMAYER`` as ``ZI DU 76 BIS RUE ALTMAYER`` plus
            # ``RUE DU GROS HETRE``. Reassemble the site only when the zone
            # tail ends with the complete, independently structured street.
            tail = combined_match.group("tail")
            street_suffix = re.search(
                rf"(?P<lead>.*?)\s*{re.escape(source_street_line)}\s*$",
                tail,
                flags=re.I,
            )
            complement_site = re.match(
                r"^(?:RUE|ROUTE|AVENUE|BOULEVARD|CHEMIN|IMPASSE|ALLEE)\s+"
                r"(?P<lead>DU|DES|DE\s+LA|DE\s+L['â€™]?|DE)\s+"
                r"(?P<site>.+)$",
                str(components.get("address_complement") or ""),
                flags=re.I,
            )
            if (
                street_suffix
                and complement_site
                and _site_norm(street_suffix.group("lead"))
                == _site_norm(complement_site.group("lead"))
            ):
                components["industrial_zone"] = " ".join((
                    combined_match.group("zone"),
                    street_suffix.group("lead").strip(),
                    complement_site.group("site").strip(),
                ))
                components.pop("address_complement", None)
    if components.get("address_complement"):
        if components.get("industrial_zone"):
            zone_key = _site_norm(components["industrial_zone"])
            complement_key = _site_norm(components["address_complement"])
            trailing_instruction = complement_key[len(zone_key):].strip() \
                if complement_key.startswith(zone_key) else ""
            if trailing_instruction in {
                "VIREMENT", "CHEQUE", "PAGE", "REGLEMENT", "PAIEMENT",
            }:
                components.pop("address_complement", None)
        if not components.get("address_complement"):
            cleaned_complement = None
        else:
            cleaned_complement = _without_duplicate_routing(
                components["address_complement"],
                (
                    ("BP", components.get("po_box")),
                    ("TSA", components.get("tsa")),
                    ("CS", components.get("cs")),
                ),
            )
        if cleaned_complement:
            components["address_complement"] = cleaned_complement
        else:
            components.pop("address_complement", None)
        if components.get("address_complement") and components.get("industrial_zone"):
            zone_key = _site_norm(components["industrial_zone"])
            complement_key = _site_norm(components["address_complement"])
            trailing_instruction = complement_key[len(zone_key):].strip() \
                if complement_key.startswith(zone_key) else ""
            if trailing_instruction in {
                "VIREMENT", "CHEQUE", "PAGE", "REGLEMENT", "PAIEMENT",
            }:
                components.pop("address_complement", None)
    if (
        components.get("department")
        and components.get("city")
        and _norm(components["department"]) == _norm(components["city"])
    ):
        components.pop("department", None)
    if (
        components.get("recipient")
        and components.get("department")
        and _company_site_norm(components["recipient"])
        == _company_site_norm(components["department"])
    ):
        components.pop("department", None)
    if (
        components.get("address_complement")
        and components.get("city")
        and _norm(components["address_complement"]) == _norm(components["city"])
    ):
        components.pop("address_complement", None)
    if (
        components.get("department")
        and components.get("building")
        and _norm(components["department"]) == _norm(components["building"])
    ):
        components.pop("building", None)
    if (
        components.get("department")
        and components.get("industrial_zone")
        and (
            _site_norm(components["department"])
            == _site_norm(components["industrial_zone"])
            or (
                re.match(r"^(?:ZONE|ZAC|ZAE|ZA|ZI)\b", _norm(components["department"]))
                and _site_norm(components["industrial_zone"]).startswith(
                    _site_norm(components["department"]) + " "
                )
            )
        )
    ):
        components.pop("department", None)
    if components.get("building") and any(
        _norm(components["building"]) == _norm(components.get(key))
        for key in ("industrial_zone", "business_park", "lieu_dit", "address_complement")
        if components.get(key)
    ):
        components.pop("building", None)
    if _redundant_compound_department(
        components.get("department"),
        (
            components.get("recipient"),
            source_street_line,
            components.get("building"),
            components.get("residence"),
            components.get("industrial_zone"),
            components.get("business_park"),
            components.get("lieu_dit"),
            components.get("address_complement"),
        ),
    ):
        components.pop("department", None)
    if components.get("building") and any(
        _company_site_norm(components["building"])
        and _company_site_norm(components["building"])
        in _company_site_norm(components.get(key))
        for key in ("recipient", "department")
        if components.get(key)
    ):
        components.pop("building", None)

    lines: list[str] = []
    _append(lines, components.get("recipient"))
    _append(lines, components.get("department"))
    postal_lines: list[str] = []
    for key in ("building", "residence"):
        value = components.get(key)
        # A parser may expose ``DYNAMIKUM - BATIMENT B5`` as the department
        # and ``BATIMENT B5`` as a structured building component.  Both are
        # useful in JSON, but printing the contained fragment twice makes the
        # postal label noisy.
        if key in {"building", "residence"} and value and any(
            _norm(value) in _norm(existing) for existing in lines + postal_lines
        ):
            continue
        _append(postal_lines, value)
    _append(postal_lines, source_street_line)
    for key in ("industrial_zone", "business_park", "lieu_dit", "address_complement"):
        _append(postal_lines, components.get(key))
    for key in ("po_box", "tsa", "cs", "postal_routing_code"):
        _append(postal_lines, components.get(key))
    locality = " ".join(item for item in (postal_code, city) if item)
    if cedex:
        locality = f"{locality} CEDEX".strip()
        if cedex_number:
            locality = f"{locality} {cedex_number}"
    _append(postal_lines, locality)
    _append(postal_lines, components.get("country"))
    for line in _source_ordered_postal_lines(
        postal_lines, address, block.get("formatted_address")
    ):
        _append(lines, line)

    # Upper-case label lines are deterministic and comply with common French
    # postal-label practice; structured components retain their readable form.
    label_lines = [line.upper() for line in lines]
    warnings: list[str] = []
    if not postal_code or not city:
        warnings.append("DELIVERY_LOCALITY_INCOMPLETE")
    if not any(components.get(key) for key in ("street", "industrial_zone", "business_park", "lieu_dit")):
        warnings.append("DELIVERY_THOROUGHFARE_OR_SITE_MISSING")
    source_formatted = _text(block.get("formatted_address"))
    if source_formatted:
        source_formatted = re.sub(r",(?:\s*,)+", ",", source_formatted)
    one_line = ", ".join(label_lines)
    status = "VERIFIED_CANONICAL" if verified else "STRUCTURED_UNVERIFIED"
    if warnings:
        status = "INCOMPLETE"
    return {
        "status": status,
        "one_line": one_line or source_formatted,
        "lines": label_lines,
        "components": components,
        "source_formatted": source_formatted,
        "reference_status": verification.get("status"),
        "warnings": warnings,
        "excluded_components": excluded_components,
    }


def _address_lists(value: Any) -> Iterable[list[dict[str, Any]]]:
    if isinstance(value, dict):
        for key, child in value.items():
            if key in {"business_addresses", "addresses"} and isinstance(child, list):
                yield [item for item in child if isinstance(item, dict)]
            yield from _address_lists(child)
    elif isinstance(value, list):
        for child in value:
            yield from _address_lists(child)


def _repair_selected_delivery_party(
    po: dict[str, Any],
    primary: dict[str, Any],
) -> None:
    """Synchronize a proven delivery recipient with the raw party diagnosis.

    The core can occasionally retain the right-hand part of a parallel label
    (for example ``Merci de livrer si dispo``) as ``ship_to.name`` while the
    structured delivery block has already recovered the actual company in its
    department/recipient field.  Leaving those views out of sync also keeps a
    stale business-validation warning even though the published postal label
    is correct.

    Only replace a name which is itself rejected by the delivery-party cleaner,
    and only from another source-preserved, structured party component.
    """
    ship_to = po.get("ship_to")
    if not isinstance(ship_to, dict):
        ship_to = {}
    current_name = ship_to.get("name") or ship_to.get("legal_name")
    if _clean_delivery_party(current_name):
        return

    clean = primary.get("clean_address") or {}
    components = clean.get("components") or {}
    candidates = (
        components.get("recipient"),
        primary.get("party_name"),
        components.get("department"),
        primary.get("department"),
    )
    recovered_name = next(
        (name for value in candidates if (name := _clean_delivery_party(value))),
        None,
    )
    if not recovered_name:
        return

    ship_to["name"] = recovered_name
    if not _clean_delivery_party(ship_to.get("legal_name")):
        ship_to.pop("legal_name", None)
    po["ship_to"] = ship_to

    primary["party_name"] = recovered_name
    primary["clean_address"] = clean_delivery_address(primary)
    primary["formatted_address_clean"] = primary["clean_address"].get("one_line")

    validation = po.get("validation")
    if not isinstance(validation, dict):
        return
    checks = validation.get("checks")
    if not isinstance(checks, dict):
        return
    semantics = checks.get("party_role_semantics")
    if not isinstance(semantics, dict):
        return
    diagnosed = semantics.get("ship_to")
    if not isinstance(diagnosed, dict) or diagnosed.get("valid") is not False:
        return
    if _clean_delivery_party(diagnosed.get("value")):
        return

    diagnosed["value"] = recovered_name
    previous_quality = diagnosed.get("quality")
    if not isinstance(previous_quality, (int, float)):
        previous_quality = 0.0
    diagnosed["quality"] = max(previous_quality, 0.95)
    diagnosed["valid"] = True
    diagnosed["repaired_from"] = "selected_delivery_address"

    marker = "Semantically implausible/missing business party role(s): ship_to"
    original_warnings = list(validation.get("warnings") or [])
    validation["warnings"] = [warning for warning in original_warnings if warning != marker]
    errors = list(validation.get("errors") or [])
    other_invalid_checks = any(
        isinstance(check, dict) and check.get("valid") is False
        for check in checks.values()
    )
    if (
        marker in original_warnings
        and not validation["warnings"]
        and not errors
        and not other_invalid_checks
    ):
        validation["status"] = "PASS"
        po["requires_human_review"] = False


def _recover_explicit_delivery_reminder(payload: dict[str, Any], po: dict[str, Any]) -> None:
    addresses = po.get("business_addresses") or []
    candidates = [block for block in addresses if block.get("role") == "ship_to"]
    if len(candidates) != 1:
        return
    primary = candidates[0]
    primary_address = _address(primary)
    primary_postal = _text(primary_address.get("postal_code"))
    street = _text(primary_address.get("street"))
    party = _text(primary.get("party_name"))
    if street and party and not primary_address.get("house_number"):
        suffix = re.search(r"\s+(\d{1,5}[A-Z])$", party, re.I)
        if suffix and any(
            re.search(rf"\b{re.escape(suffix.group(1))}\s+{re.escape(_norm(street))}\b", _norm(page.get("text")))
            for page in payload.get("pages") or []
        ):
            primary_address["house_number"] = suffix.group(1)
            primary["party_name"] = party[:suffix.start()]
            if primary.get("formatted_address"):
                primary["formatted_address"] = f"{suffix.group(1)} {primary['formatted_address']}"
    reminder = re.compile(
        r"(?im)^\s*>?\s*(?:NOUS VOUS RAPPELONS QUE\s+)?L.?ADRESSE DE LIVRAISON EST\s*:\s*\n"
        r"(?P<party>[^\n]+?)\s+-\s+(?P<house>\d{1,5}[A-Z]?)\s+"
        r"(?P<street>(?:RUE|AVENUE|ROUTE|BOULEVARD|CHEMIN|IMPASSE)\s+[^\n]+?)\s+"
        r"(?P<postal>\d{5})\s+(?P<city>[^\W\d_][^\n]{1,50})$"
    )
    def signature(address: dict[str, Any]) -> tuple:
        return (
            address.get("postal_code"),
            _street_signature(address.get("street") or ""),
            _norm(address.get("house_number")),
        )

    seen = {signature(primary_address)}
    for page in payload.get("pages") or []:
        for match in reminder.finditer(page.get("text") or ""):
            fields = match.groupdict()
            address = {
                "house_number": fields["house"],
                "street": fields["street"],
                "postal_code": fields["postal"],
                "city": fields["city"],
            }
            key = signature(address)
            if not primary_postal or key in seen:
                continue
            seen.add(key)
            label = f"{fields['house']} {fields['street']}, {fields['postal']} {fields['city']}"
            addresses.append({
                "address_id": f"delivery_reminder_{page.get('page')}_{match.start()}",
                "role": "ship_to",
                "role_label": "Rappel de livraison",
                "party_name": fields["party"],
                "address": address,
                "formatted_address": label,
                "role_confidence": 0.98,
                "address_confidence": 0.98,
                "evidence": {"page": page.get("page"), "source_text": match.group(),
                             "extraction_method": "explicit_delivery_reminder"},
            })


def _reconcile_supplier_order_contacts(payload: dict[str, Any], po: dict[str, Any]) -> None:
    supplier = po.get("supplier") or {}
    if not supplier.get("code"):
        return
    source = "\n".join(page.get("text") or "" for page in payload.get("pages") or [])
    if not re.search(r"(?im)^COMMANDE FOURNISSEUR\s*$", source):
        return
    match = re.search(
        rf"(?im)^Fournisseur\.+[ \t]+{re.escape(supplier['code'])}\s+"
        r"T[ée]l\.?[ \t]*(\d{10})[ \t]*\nFax\.?[ \t]*(\d{10})\b", source,
    )
    if not match:
        return
    phone, fax = match.groups()
    supplier.update(phone=phone, fax=fax)
    supplier["contact"] = {**(supplier.get("contact") or {}), "phone": phone, "fax": fax}
    buyer = po.get("buyer") or {}
    for contact in (buyer, buyer.get("contact") or {}):
        if re.sub(r"\D", "", str(contact.get("phone") or "")) == phone:
            contact.pop("phone", None)
    for block in po.get("business_addresses") or []:
        if block.get("role") != "supplier":
            continue
        block.update(contact_phone=phone, contact_fax=fax)
        address = _address(block)
        if _norm(address.get("address_complement")) == "ADRESSE DE LIVRAISON":
            address.pop("address_complement", None)
            address["raw_lines"] = [
                line for line in address.get("raw_lines") or []
                if _norm(line) != "ADRESSE DE LIVRAISON"
            ]
            block["formatted_address"] = re.sub(
                r",\s*adresse de livraison\b", "", block.get("formatted_address") or "", flags=re.I,
            )


def enrich_delivery_addresses(payload: dict[str, Any]) -> dict[str, Any]:
    """Attach the clean view to delivery blocks and expose selection metadata."""
    po = _find_purchase_order(payload)
    if po:
        _reconcile_supplier_order_contacts(payload, po)
        _recover_explicit_delivery_reminder(payload, po)
    seen: set[int] = set()
    delivery_blocks: list[dict[str, Any]] = []
    for addresses in _address_lists(payload):
        for block in addresses:
            if id(block) in seen:
                continue
            seen.add(id(block))
            if str(block.get("role") or "").lower() not in DELIVERY_ROLES:
                continue
            clean = clean_delivery_address(block)
            block["clean_address"] = clean
            block["formatted_address_clean"] = clean.get("one_line")
            delivery_blocks.append(block)

    if po:
        # The verbose core response may expose copied address lists at several
        # levels. Selection must use only the canonical purchase-order list.
        primary = [block for block in po.get("business_addresses") or []
                   if isinstance(block, dict)
                   and str(block.get("role") or "").lower() == "ship_to"]
        if len(primary) == 1:
            _repair_selected_delivery_party(po, primary[0])
        po["delivery_address_selection"] = {
            "status": "SELECTED" if len(primary) == 1 else "MISSING" if not primary else "AMBIGUOUS",
            "candidate_count": len(primary),
            "selected_address_id": primary[0].get("address_id") if len(primary) == 1 else None,
        }
    return payload
