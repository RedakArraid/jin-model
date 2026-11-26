from __future__ import annotations

import hashlib
import re
from typing import Iterable

from .models import Address, BusinessAddress, Contact, Evidence, PageResult, Party
from .normalize import ascii_fold, clean_text
from .extract import all_rows
from .address_intelligence import parse_address, local_validation, verify_french_address
from .layout_guides import split_items_by_compartments


ROLE_LABELS_FR = {
    "buyer": "Acheteur / donneur d'ordre",
    "ordering_party": "Donneur d'ordre",
    "supplier": "Fournisseur",
    "sold_to": "Client vendu à / Sold-to",
    "bill_to": "Adresse de facturation",
    "ship_to": "Adresse de livraison",
    "deliver_to": "Destinataire de livraison",
    "invoice_to": "Destinataire de facture",
    "payer": "Payeur",
    "end_customer": "Client final",
    "consignee": "Consignataire / réceptionnaire",
    "ship_from": "Site expéditeur",
}

# Roles where an explicit business label normally exists in transactional documents.
EXPLICIT_ROLE_CONFIDENCE = {
    "ship_to": 0.98,
    "deliver_to": 0.97,
    "bill_to": 0.98,
    "invoice_to": 0.97,
    "payer": 0.96,
    "supplier": 0.96,
    "buyer": 0.95,
    "sold_to": 0.94,
    "end_customer": 0.94,
    "consignee": 0.95,
    "ship_from": 0.95,
    "ordering_party": 0.94,
}


def _fold(value: str | None) -> str:
    return " ".join(ascii_fold(value or "").casefold().split())


def _nonempty_address(addr: Address | None) -> bool:
    if addr is None:
        return False
    return any(getattr(addr, f, None) for f in ("line1", "line2", "line3", "street", "postal_code", "city", "country"))


def _party_has_content(p: Party | None) -> bool:
    if p is None:
        return False
    return bool(p.name or p.code or _nonempty_address(p.address) or p.email or p.phone or p.contact.name)


def normalize_address(addr: Address, config: dict | None = None) -> Address:
    """V5.1 component-aware address normalization.

    The parser keeps raw source lines, separates postal routing complements (BP/TSA/CS),
    CEDEX, street components, zones/buildings and only infers country with an explicit
    lower-confidence provenance handled by the business-address layer.
    """
    cfg = (config or {}).get("addresses", {}) if isinstance(config, dict) else {}
    infer_country = bool(cfg.get("infer_country_from_postal_pattern", True))
    out, _component_conf, _warnings = parse_address(addr, infer_country=infer_country)
    return out


def formatted_address(addr: Address) -> str | None:
    """Build a complete normalized postal label from typed components.

    The raw source remains available in ``address.raw``/``raw_lines``; this function
    intentionally emits the normalized, display-ready address without truncating to 3 lines.
    """
    parts: list[str] = []
    def add(value):
        v=clean_text(value)
        if v and _fold(v) not in {_fold(x) for x in parts}: parts.append(v)
    add(addr.building); add(addr.residence)
    if addr.street:
        if addr.street_name and re.match(r"^\d+(?:ERE|ER|EME|ÈME)$", _fold(addr.street_name).upper()):
            add(f"{addr.street_name} {addr.street_type or ''}".strip())
        else:
            add(" ".join(x for x in (addr.house_number, addr.street) if x))
    elif addr.line1 and not (addr.industrial_zone or addr.business_park or addr.lieu_dit):
        add(addr.line1)
    add(addr.industrial_zone); add(addr.business_park); add(addr.lieu_dit); add(addr.address_complement)
    add(addr.po_box); add(addr.tsa); add(addr.cs); add(addr.postal_routing_code)
    locality=" ".join(x for x in (addr.postal_code, addr.city) if x)
    if addr.cedex:
        locality=(locality + " CEDEX" + (f" {addr.cedex_number}" if addr.cedex_number else "")).strip()
    add(locality)
    add(addr.country)
    if not parts:
        for value in (addr.line1,addr.line2,addr.line3): add(value)
    return ", ".join(parts) if parts else None


def address_fingerprint(addr: Address) -> str | None:
    formatted = formatted_address(addr)
    if not formatted:
        return None
    canonical = re.sub(r"[^a-z0-9]", "", _fold(formatted))
    if not canonical:
        return None
    return hashlib.sha1(canonical.encode("utf-8")).hexdigest()[:12]


def _address_confidence(addr: Address, component_confidence: dict[str, float] | None = None) -> float:
    component_confidence = component_confidence or {}
    status, structural_score, _warnings = local_validation(addr, component_confidence)
    # Structural score dominates; completeness is a smaller factor.
    essential = [bool(addr.postal_code), bool(addr.city), bool(addr.street or addr.lieu_dit or addr.industrial_zone)]
    completeness = sum(essential) / len(essential)
    conf = 0.78 * structural_score + 0.22 * completeness
    if status == "INVALID_OR_INCOMPLETE":
        conf = min(conf, 0.59)
    if component_confidence.get("postal_code", 1.0) < 0.85:
        # An OCR-repaired first digit can be useful for review without making
        # the full delivery address look source-certain.
        conf = min(conf, 0.89)
    return round(max(0.0, min(0.99, conf)), 4)


def _find_evidence(pages: list[PageResult], party: Party, addr: Address,
                   role: str | None = None) -> Evidence:
    if role in {"ship_to", "bill_to"} and addr.line1:
        # A recipient name may also appear in the issuer's letterhead. Prefer
        # the street inside the explicitly labelled destination block.
        for page in pages:
            unit = page.width / 595.0 if page.source_type in {"scan_ocr", "image_ocr"} else 1.0
            rows = all_rows([page], y_factor=0.46)
            segments = [
                {"text": text, "bbox": bbox, "words": words}
                for row in rows for text, bbox, words in _split_visual_row(row, page)
            ]
            for anchor_role, anchor in _explicit_role_anchors(segments, unit):
                if anchor_role != role:
                    continue
                ax, _, _, ay2 = anchor["bbox"]
                for row in rows:
                    if not (ay2 < row.bbox[1] < ay2 + page.height * 0.18):
                        continue
                    selected = [word for word in row.words if word.bbox[0] >= ax - 25 * unit]
                    source = " ".join(word.text for word in selected).strip()
                    if source and _fold(addr.line1) in _fold(source):
                        # The neighbouring supplier can share this PDF row.
                        # Cite only the contiguous address words, not its
                        # postal code or city from the next column.
                        target = _fold(addr.line1)
                        for start in range(len(selected)):
                            for end in range(start + 1, len(selected) + 1):
                                subset = selected[start:end]
                                if _fold(" ".join(word.text for word in subset)) == target:
                                    selected = subset
                                    source = " ".join(word.text for word in selected)
                                    break
                            if _fold(source) == target:
                                break
                        bbox = (min(word.bbox[0] for word in selected),
                                min(word.bbox[1] for word in selected),
                                max(word.bbox[2] for word in selected),
                                max(word.bbox[3] for word in selected))
                        return Evidence(page=page.page, bbox=bbox, source_text=source,
                                        extraction_method="business_address_role")
    candidates: list[str] = []
    if party.name:
        candidates.append(party.name)
    if addr.postal_code:
        candidates.append(addr.postal_code)
    if addr.line1:
        candidates.append(addr.line1)
    folded_candidates = [_fold(x) for x in candidates if _fold(x)]
    best = None
    best_score = -1
    for row in all_rows(pages, y_factor=0.58):
        low = _fold(row.text)
        score = 0
        for c in folded_candidates:
            if c and c in low:
                score += min(4, len(c.split()))
            elif c and len(c) >= 8 and any(tok in low for tok in c.split() if len(tok) >= 5):
                score += 1
        if score > best_score:
            best_score, best = score, row
    if best is not None and best_score > 0:
        return Evidence(page=best.page, bbox=best.bbox, source_text=best.text, extraction_method="business_address_role")
    return Evidence(page=pages[0].page if pages else None, source_text=formatted_address(addr), extraction_method="business_address_role")



ROLE_BLOCK_LABELS = {
    "bill_to": [
        "adresse de facturation", "adresse facturation", "billing address",
        "bill to", "adresse facture", "facture a expedier", "facture a",
        "facturer a l'adresse suivante", "merci de facturer a l'adresse suivante",
        "a facturer a", "a facturer", "facturer a",
    ],
    "ship_to": ["adresse de livraison", "adresse livraison", "adresse destinataire", "shipping address", "ship to", "a livrer", "à livrer", "livrer a", "livrer à", "livraison souhaitée à", "lieu de livraison"],
    "supplier": ["adresse de commande fournisseur", "supplier address", "vendor address", "adresse fournisseur"],
    "buyer": ["adresse acheteur", "buyer address", "ordering address", "adresse donneur d'ordre", "commande par"],
}
ROLE_BLOCK_LABELS["ship_to"].extend(["livraison a l'adresse", "livraison à l'adresse"])
ROLE_BLOCK_LABELS["ship_to"].append("a livrer a")
# In low-resolution scans the leading A of ADRESSE can be read as H. Keep
# this OCR variant restricted to the full delivery-role phrase.
ROLE_BLOCK_LABELS["ship_to"].append("hdresse de livraison")

_ROLE_STOP_TOKENS = (
    "code client", "n° accord", "no accord", "date de livraison", "mode de règlement", "mode de reglement",
    "communication -", "designation", "désignation", "quantite", "quantité", "prix unitaire", "montant ligne",
    "conditions generales", "conditions générales", "total brut", "total net", "page ",
    "reliquat", "par vos soins", "livrer le", "mail /", "siege social",
)


def _is_role_stop_text(value: str) -> bool:
    """Return true for real block boundaries, not inline page counters."""
    low = _fold(value)
    if re.match(r"^page\s+\d+(?:\s*/\s*\d+)?\s*$", low):
        return True
    if re.match(r"^remises?\b", low):
        return True
    return any(
        token in low for token in _ROLE_STOP_TOKENS if token != "page "
    )

_DEPARTMENT_TOKENS = (
    "comptabilite", "comptabilité", "controle factures", "contrôle factures", "service ", "departement", "département",
    "factures fournisseurs", "depot ",
)

def _split_visual_row(row, page: PageResult | None = None, gap_threshold: float = 48.0):
    if page and page.source_type in {"scan_ocr", "image_ocr"}:
        gap_threshold *= page.width / 595.0
    groups = split_items_by_compartments(
        row.words,
        page.vector_lines if page else None,
        page.vector_rectangles if page else None,
        gap_threshold=gap_threshold,
    )
    return [(group["text"], group["bbox"], group["items"]) for group in groups]

def _looks_address_line(text: str) -> bool:
    low=_fold(text)
    if re.fullmatch(r"[a-z][a-z '’.-]{1,80},\s*\d{5}", low): return True
    if re.search(r"\b\d{5}\s+[a-z]", low): return True
    if re.search(r"^\s*\d{1,5}(?:\s*(?:-|&|/|bis|ter)\s*\d*)?\s+(?:rue|avenue|av\.?|boulevard|bd\.?|route|chemin|impasse|allee|allée|place|quai)\b", low): return True
    if re.search(r"\b(?:rue|avenue|boulevard|route|chemin|impasse|allee|allée|zac|zae|zone|z\.?i\.?|tsa|b\.?p\.?|c\.?s\.?|cedex)\b", low): return True
    # A building descriptor leads a postal line; the same word at the end of
    # a company name (e.g. SOCIETE DU BATIMENT) is not a building component.
    if re.match(r"^(?:batiment|immeuble|residence)\b", low): return True
    return False

def _looks_metadata_line(text: str) -> bool:
    low=_fold(text)
    return bool(re.match(
        r"^(?:tel|telephone|fax|e[_ -]?mail|email|mail|contact|correspondant|a l'attention|attention|"
        r"infos?|consigne|code d'ouverture|horaires?|reception|en express|merci de|"
        r"n[°ºo]?\s*(?:intracom|tva)|tva|siret|siren|rcs|iban|bic|"
        r"(?:ve|vir|virement|traite)\s+\d+\s*j\b|"
        r"livraison uniquement|point de terminaison|entre\s+\d{1,2}\s*h\s+et\s+\d{1,2}\s*h|"
        r"\d+\s+heures?\s+avant|appeler|prevenir)\b",
        low,
    ))

def _choose_party_and_address(lines: list[str]):
    clean=[clean_text(x).strip(" :;|") for x in lines if clean_text(x)]
    clean=[x for x in clean if not _looks_metadata_line(x)]
    clean=[x for x in clean if not re.fullmatch(r"[^A-Za-z0-9]+", ascii_fold(x))]
    if not clean: return None,None,[]
    # Wrapped inline delivery address: COMPANY / NAME - ZA ... - 12345 CITY.
    # Split at the explicit site marker, then join only the name fragments.
    for index, line in enumerate(clean):
        inline_site = re.match(r"^(.+?)\s+-\s+((?:Z\.?\s*[IA](?:\.?\s*[CE])?\.?|ZONE\b).*)$", line, re.I)
        if inline_site and not _looks_address_line(inline_site.group(1)):
            name = " ".join([*clean[:index], inline_site.group(1)])
            clean = [name, inline_site.group(2), *clean[index + 1:]]
            break
    # Free-form instructions commonly keep the company and first street on
    # the same baseline: ``SOCIETE CLIENT 21 avenue de Nimes``.  Split only at
    # an explicit numbered thoroughfare, so the company stays a party and the
    # postal parser receives a conventional street line.
    inline = re.match(
        r"^(?P<party>.+?)\s+(?P<street>\d{1,5}(?:\s*(?:BIS|TER|QUATER|[A-Z]))?\s+"
        r"(?:RUE|AVENUE|AV\.?|ROUTE|RTE\.?|BOULEVARD|BD\.?|CHEMIN|IMPASSE|ALLEE|PLACE|QUAI)\b.*)$",
        clean[0],
        flags=re.I,
    )
    if inline:
        clean = [
            clean_text(inline.group("party")).strip(" :;-/–—"),
            inline.group("street"),
            *clean[1:],
        ]
    first_addr=next((i for i,x in enumerate(clean) if _looks_address_line(x)), len(clean))
    pre=clean[:first_addr]
    addr=clean[first_addr:]
    party=None; department=[]
    if pre:
        nondept=[x for x in pre if not any(t in _fold(x) for t in _DEPARTMENT_TOKENS)
                 and not re.search(r"\b(?:scan\s*docs?|documents?|invoices?)\s+(?:center|centre)\b", _fold(x))]
        party=(nondept[-1] if nondept else pre[0])
        department=[x for x in pre if x != party]
    elif clean and not _looks_address_line(clean[0]):
        party=clean[0]; addr=clean[1:]
    return party," / ".join(department) or None,addr


def _label_word(text: str) -> str:
    return _fold(text).strip(" :;.-")


def _explicit_role_anchors(segments, unit: float = 1.0):
    """Match label words across adjacent baselines in their own narrow column."""
    words = [word for segment in segments for word in segment["words"]]
    anchors = []
    seen = set()
    for role, aliases in ROLE_BLOCK_LABELS.items():
        for alias in sorted(aliases, key=lambda value: len(value.split()), reverse=True):
            tokens = _fold(alias).split()
            for first in words:
                if _label_word(first.text) != tokens[0] or (role, id(first)) in seen:
                    continue
                matched = [first]
                for token in tokens[1:]:
                    previous = matched[-1]
                    height = max(5.0, previous.bbox[3] - previous.bbox[1])
                    candidates = []
                    for word in words:
                        if any(word is item for item in matched) or _label_word(word.text) != token:
                            continue
                        dx = word.bbox[0] - previous.bbox[2]
                        dy = word.bbox[1] - previous.bbox[1]
                        # Underlines can inflate the first OCR glyph's box into
                        # the following word. Permit modest overlap while still
                        # requiring a left-to-right progression of word centres.
                        overlap = max(unit, height * 0.65, 1.5 * min(
                            previous.bbox[2] - previous.bbox[0], word.bbox[2] - word.bbox[0],
                        )) if previous.source == word.source == "ocr" else unit
                        forwards = (word.bbox[0] + word.bbox[2]) > (previous.bbox[0] + previous.bbox[2])
                        same_row = abs(dy) <= height * 0.55 and -overlap <= dx <= 16 * unit and forwards
                        next_row = height * 0.6 < dy <= height * 2.0 and abs(word.bbox[0] - first.bbox[0]) <= 24 * unit
                        if same_row or next_row:
                            candidates.append(word)
                    if not candidates:
                        break
                    matched.append(min(candidates, key=lambda word: abs(word.bbox[1] - previous.bbox[1]) * 10 + abs(word.bbox[0] - previous.bbox[2])))
                if len(matched) != len(tokens):
                    continue
                seen.add((role, id(first)))
                bbox = (min(w.bbox[0] for w in matched), min(w.bbox[1] for w in matched),
                        max(w.bbox[2] for w in matched), max(w.bbox[3] for w in matched))
                anchors.append((role, {"text": alias, "bbox": bbox, "words": matched}))
    # Several aliases can match the same label (for example the full
    # ``merci de facturer ...`` phrase and its shorter suffix).  Treating
    # those as adjacent columns clips the inline company/address content.
    # Keep the longest overlapping match for each role and baseline.
    deduplicated = []
    for role, anchor in sorted(
        anchors,
        key=lambda item: (len(item[1]["words"]), -(item[1]["bbox"][3] - item[1]["bbox"][1])),
        reverse=True,
    ):
        word_ids = {id(word) for word in anchor["words"]}
        if any(
            existing_role == role
            and word_ids & {id(word) for word in existing["words"]}
            for existing_role, existing in deduplicated
        ):
            continue
        deduplicated.append((role, anchor))
    return deduplicated


_BLOCK_EMAIL_RE = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.I)
_BLOCK_PHONE_RE = re.compile(r"(?<!\d)(?:\+33[ .-]?(?:\(0\)[ .-]?)?|0)[1-9](?:[ .-]?\d{2}){4}(?!\d)")


def _block_contacts(lines: list[str]) -> tuple[dict[str, str], list[str]]:
    """Keep contact values with their labelled block, outside postal lines."""
    contacts: dict[str, str] = {}
    postal_lines = []
    for line in lines:
        contact_line = re.match(
            r"^(?:contact|correspondant|a\s+l['’ ]attention(?:\s+de)?|attention)\s*[:\-]?\s*(.+)$",
            clean_text(line), flags=re.I,
        )
        if contact_line:
            name = clean_text(contact_line.group(1)).strip(" :;-/")
            if name and "@" not in name and not _looks_address_line(name):
                contacts.setdefault("name", name)
        emails = _BLOCK_EMAIL_RE.findall(line)
        phones = list(_BLOCK_PHONE_RE.finditer(line))
        if emails:
            contacts.setdefault("email", emails[0])
        for index, match in enumerate(phones):
            prefix = _fold(line[:match.start()])
            key = "fax" if re.search(r"\bfax\s*[:/]?\s*$", prefix) else "phone"
            if re.search(r"\btel(?:ephone)?\.?\s*/\s*fax\b", prefix):
                key = "phone" if index == 0 else "fax"
            contacts.setdefault(key, match.group(0))
        if phones:
            name = line[:phones[0].start()].strip(" :;-/")
            name = re.sub(r"^(?:contact|a l'attention de|attention)\s*:?\s*", "", name, flags=re.I)
            if name and len(name.split()) <= 6 and not _looks_metadata_line(name) and not _looks_address_line(name):
                contacts.setdefault("name", name)
        if not emails and not phones and not contact_line and not _looks_metadata_line(line):
            postal_lines.append(line)
    return contacts, postal_lines


def _vector_bounds(page: PageResult, anchor_bbox, current_left: float, current_right: float, default_end_y: float):
    """Tighten a labelled block with real borders that surround its label."""
    ax1, ay1, ax2, ay2 = anchor_bbox
    center = (ax1 + ax2) / 2
    containing = [
        rect for rect in page.vector_rectangles
        if rect[0] - 2 <= center <= rect[2] + 2
        and rect[1] - 2 <= (ay1 + ay2) / 2 <= rect[3] + 2
        and rect[3] >= ay2 + 14
    ]
    if containing:
        cell = min(containing, key=lambda rect: (rect[2] - rect[0]) * (rect[3] - rect[1]))
        current_left = max(current_left, cell[0] - 1)
        current_right = min(current_right, cell[2] + 1)
        default_end_y = min(default_end_y, cell[3] - 1)

    verticals = [line for line in page.vector_lines if line.get("orientation") == "vertical"]
    left_guides = [
        float(line["x0"]) for line in verticals
        if float(line["x0"]) < center and float(line["y0"]) <= ay2 + 3 and float(line["y1"]) >= ay2 + 20
    ]
    right_guides = [
        float(line["x0"]) for line in verticals
        if float(line["x0"]) > center and float(line["y0"]) <= ay2 + 3 and float(line["y1"]) >= ay2 + 20
    ]
    if left_guides:
        current_left = max(current_left, max(left_guides) - 1)
    if right_guides:
        current_right = min(current_right, min(right_guides) + 1)

    horizontal_stops = [
        float(line["y0"]) for line in page.vector_lines
        if line.get("orientation") == "horizontal"
        and float(line["y0"]) >= ay2 + 14
        and float(line["x0"]) - 2 <= center <= float(line["x1"]) + 2
    ]
    if horizontal_stops:
        default_end_y = min(default_end_y, min(horizontal_stops) - 1)
    return current_left, current_right, default_end_y

def recover_explicit_role_blocks(result, pages: list[PageResult]):
    """Recover labelled address blocks using page geometry.

    This is intentionally generic: it relies on explicit business-role labels and column
    geometry rather than supplier/customer names or document templates.
    """
    rows=all_rows(pages,y_factor=0.46)
    for page in pages:
        unit = page.width / 595.0 if page.source_type in {"scan_ocr", "image_ocr"} else 1.0
        prows=[r for r in rows if r.page==page.page]
        segments=[]
        for row in prows:
            for text,bbox,words in _split_visual_row(row, page):
                segments.append({"text":text,"bbox":bbox,"words":words})
        anchors = _explicit_role_anchors(segments, unit)
        if not anchors: continue
        # Group labels on the same header line; their x positions define column boundaries.
        for role,anchor in anchors:
            ax1,ay1,ax2,ay2=anchor["bbox"]
            # "Commandé par le dépôt : ..." is a table-section attribution,
            # not an address block headed "Commande par".  Treating it as a
            # buyer anchor can consume all following product descriptions and
            # overwrite an explicitly recovered issuer masthead.
            if role == "buyer" and anchor["text"] == "commande par" and any(
                abs(segment["bbox"][1] - ay1) <= 3 * unit
                and re.search(r"\bcommande\s+par\s+le\s+depot\b", _fold(segment["text"]))
                for segment in segments
            ):
                continue
            label_ids = {id(word) for _, label in anchors for word in label["words"]}
            label_height = max(w.bbox[3] - w.bbox[1] for w in anchor["words"])
            sidebar = ay2 - ay1 > 1.5 * label_height
            same=[(r,s) for r,s in anchors if abs(s["bbox"][1]-ay1) <= 12 * unit]
            centers=sorted([(s["bbox"][0]+s["bbox"][2])/2 for _,s in same])
            center=(ax1+ax2)/2
            left=0.0; right=float(page.width or 10000)
            lower=[c for c in centers if c<center]; upper=[c for c in centers if c>center]
            if lower: left=(max(lower)+center)/2
            elif len(same)==1: left=max(0.0,ax1-30 * unit)
            if upper: right=(min(upper)+center)/2
            elif len(same)==1:
                page_w=float(page.width or ax2+420)
                if center < page_w * 0.5:
                    right=min(page_w * 0.56, ax2+420 * unit)
                else:
                    right=min(page_w, ax2+420 * unit)
                    left=max(left, page_w * 0.44)
            if len(same) == 1 and center < page.width * .5:
                # A neighbouring addressee need not have a role caption. If
                # two independent postal blocks prove a gutter, do not import
                # its company name as this recipient's department.
                for neighbor in segments:
                    nx, ny, _, _ = neighbor["bbox"]
                    if (nx <= ax2 + 80 * unit or abs(ny - ay1) > label_height
                            or _looks_address_line(neighbor["text"])
                            or _looks_metadata_line(neighbor["text"])
                            or _is_role_stop_text(neighbor["text"])):
                        continue
                    local_lines = [seg["text"] for seg in segments
                                   if ay2 < seg["bbox"][1] < ay2 + 100 * unit
                                   and seg["bbox"][2] < nx]
                    other_lines = [seg["text"] for seg in segments
                                   if ny < seg["bbox"][1] < ny + 100 * unit
                                   and abs(seg["bbox"][0] - nx) < 18 * unit]
                    def complete_postal_block(lines):
                        parsed, _, _ = parse_address(Address(raw_lines=lines), infer_country=True)
                        return bool(parsed.street and parsed.postal_code and parsed.city)
                    if complete_postal_block(local_lines) and complete_postal_block(other_lines):
                        right = min(right, nx - 2 * unit)
            stop_candidates=[]
            for seg2 in segments:
                ystop=seg2["bbox"][1]; low2=_fold(seg2["text"])
                if ystop > ay1 + 20 * unit and _is_role_stop_text(low2):
                    stop_candidates.append(ystop)
            for _, other in anchors:
                ox1, oy1, ox2, _ = other["bbox"]
                if oy1 > ay2 + 6 * unit and left <= (ox1 + ox2) / 2 <= right:
                    stop_candidates.append(oy1)
            end_y=min(stop_candidates) - 2 * unit if stop_candidates else ay2 + 220 * unit
            left, right, end_y = _vector_bounds(page, anchor["bbox"], left, right, end_y)
            collected=[]
            for seg in segments:
                # Do not clip the label off a neighbouring address block and
                # mistake that isolated label for this block's company name.
                sx1, _, sx2, _ = seg["bbox"]
                if not (left <= (sx1 + sx2) / 2 <= right):
                    continue
                selected=[]
                for word in seg["words"]:
                    x1,y1,x2,y2=word.bbox; c=(x1+x2)/2
                    if id(word) in label_ids or not (left <= c <= right): continue
                    if y1 > end_y: continue
                    # Vertical labels sit to the left of content on the same rows.
                    # A company name can be one row above such a sidebar.
                    if sidebar:
                        if y1 < ay1 - 2 * label_height or x1 <= ax2 + 3 * unit: continue
                    elif y1 <= ay1 + 6 * unit:
                        # Inline role leads are valid too: ``A facturer a :
                        # CLIENT 21 rue ...``.  Keep only content clearly to
                        # the right of the matched label on the same baseline.
                        same_baseline_content = (
                            abs(y1 - ay1) <= max(4.0 * unit, label_height * 0.6)
                            and x1 >= ax2 + 2 * unit
                        )
                        if not same_baseline_content:
                            continue
                    selected.append(word)
                if not selected: continue
                text=clean_text(" ".join(word.text for word in selected)); low=_fold(text)
                if _is_role_stop_text(low):
                    continue
                if re.match(r"^en\s+\d+\s+exemplaire", low):
                    continue
                collected.append((min(w.bbox[1] for w in selected), min(w.bbox[0] for w in selected), max(w.bbox[2] for w in selected), text))
            # Rejoin postcode/city fragments split by a wide visual gap, while
            # leaving distant customer codes and the neighbouring column alone.
            grouped=[]
            for y, x1, x2, text in sorted(collected,key=lambda item:(item[0],item[1])):
                if grouped and abs(y-grouped[-1][0]) <= 4 * unit and -2 * unit <= x1-grouped[-1][2] <= 85 * unit:
                    grouped[-1]=(grouped[-1][0],grouped[-1][1],x2,grouped[-1][3]+" "+text)
                else:
                    grouped.append((y,x1,x2,text))
            lines=[]; seen=set()
            previous_y = None
            for y,_,_,text in grouped:
                # A completed address followed by a large vertical gap is a
                # new block, even when the next addressee has no role caption.
                if previous_y is not None and y - previous_y > 2.5 * label_height:
                    parsed, _, _ = parse_address(Address(raw_lines=lines), infer_country=True)
                    if parsed.street and parsed.postal_code and parsed.city:
                        break
                k=_fold(text)
                if k and k not in seen and not re.fullmatch(r"\d+",k):
                    lines.append(text); seen.add(k)
                    previous_y = y
            contacts, lines = _block_contacts(lines)
            party_name,department,address_lines=_choose_party_and_address(lines)
            if role == "buyer" and anchor["text"] == "commande par" and party_name and not address_lines:
                # Ordering-contact forms can name a buyer without printing its
                # postal address here. Do not retain a neighbouring vendor's
                # address or phone from the earlier full-width row parse.
                existing = getattr(result, role, None)
                if existing is not None:
                    same_name = _fold(existing.name) == _fold(party_name)
                    existing.name = existing.legal_name = party_name
                    if not same_name:
                        existing.address = Address()
                        existing.contact = Contact()
                        existing.phone = existing.fax = existing.email = None
                    for key, value in contacts.items():
                        setattr(existing.contact, key, value)
                    if department:
                        existing.contact.name = department
                    existing.department = None
                continue
            if not address_lines: continue
            candidate=Address(raw_lines=address_lines,line1=address_lines[0] if address_lines else None,
                              line2=address_lines[1] if len(address_lines)>1 else None,
                              line3=address_lines[2] if len(address_lines)>2 else None)
            cand,cc,_=parse_address(candidate,infer_country=True)
            _,cand_score,_=local_validation(cand,cc)
            existing=getattr(result,role,None)
            if existing is None:
                continue
            cur,curc,_=parse_address(existing.address,infer_country=True)
            _,cur_score,_=local_validation(cur,curc)
            # An explicit labelled geometry block is stronger evidence than a mixed generic header parse.
            # Require postal locality plus a meaningful structural score so labels cannot absorb nearby tables.
            # A named site/industrial zone may be the entire printed address:
            # do not require a street number to prefer this explicitly labelled
            # block over a truncated generic parse of the same locality.
            site_address = bool(party_name and (cand.industrial_zone or cand.business_park or cand.lieu_dit))
            explicit_good = bool(
                cand.postal_code and cand.city
                and (cand_score >= 0.72 or (site_address and cand_score >= 0.58))
            )
            if explicit_good or cand_score >= max(0.58,cur_score+0.05) or not existing.address.postal_code or not existing.address.city:
                changed_locality = bool(cur.postal_code and cand.postal_code and cur.postal_code != cand.postal_code)
                if changed_locality:
                    # Contact values inherited from the wrong former block must
                    # not survive a proven change of the role's postal locality.
                    existing.contact = Contact()
                    existing.phone = existing.fax = existing.email = None
                    existing.department = None
                existing.address=candidate
                if party_name:
                    existing.name=party_name
                    existing.legal_name=party_name
                # This block replaces the postal identity, including an
                # explicitly absent department from the corrected source.
                existing.department=department
                existing.contact.department=department
                for key,value in contacts.items():
                    setattr(existing.contact,key,value)
                    if key in {"phone","fax","email"}:
                        setattr(existing,key,value)
    return result

def recover_registration_party_blocks(result, pages: list[PageResult]):
    """N/Id CEE and V/Id CEE explicitly identify issuer and addressee blocks.

    Restrict recovery to a purchase-order header with both labels and complete
    postal localities. Geometry isolates their columns from transaction cells.
    """
    if not pages:
        return result
    page = pages[0]
    rows = all_rows([page], y_factor=0.46)
    if not any("commande" in _fold(row.text) and row.bbox[1] < page.height * 0.25 for row in rows):
        return result
    anchors = {}
    for row in rows:
        if row.bbox[1] > page.height * 0.32:
            continue
        for word in row.words:
            token = _fold(word.text).replace(" ", "").rstrip(":")
            if token in {"n/id", "v/id"} and "cee" in _fold(row.text):
                anchors["buyer" if token == "n/id" else "supplier"] = word
    if set(anchors) != {"buyer", "supplier"}:
        return result
    for role, anchor in anchors.items():
        other = anchors["supplier" if role == "buyer" else "buyer"]
        left = anchor.bbox[0] - 8
        right = other.bbox[0] - 12 if other.bbox[0] > anchor.bbox[0] else page.width
        content = []
        previous_y = anchor.bbox[1]
        for row in reversed(rows):
            if row.bbox[1] > anchor.bbox[1] + 3:
                continue
            words = [word for word in row.words if left <= word.bbox[0] < right]
            if not words:
                continue
            y = min(word.bbox[1] for word in words)
            if previous_y - y > page.height * 0.055:
                break
            previous_y = y
            text = " ".join(word.text for word in words)
            if re.match(r"^(?:commande|fournisseur|date)\b", _fold(text)):
                break
            if re.search(r"\b(?:siret|siren|cee)\b", _fold(text)):
                continue
            content.insert(0, text)
        contacts, postal = _block_contacts(content)
        name, department, address_lines = _choose_party_and_address(postal)
        if not name or not address_lines:
            continue
        candidate = Address(raw_lines=address_lines, line1=address_lines[0],
                            line2=address_lines[1] if len(address_lines)>1 else None,
                            line3=address_lines[2] if len(address_lines)>2 else None)
        parsed, _, _ = parse_address(candidate)
        if not parsed.postal_code or not parsed.city:
            continue
        party = getattr(result, role)
        party.name = party.legal_name = name
        party.address = candidate
        party.department = department
        party.contact = Contact(**contacts)
        party.phone, party.fax, party.email = (contacts.get(key) for key in ("phone", "fax", "email"))
    return result


def recover_named_supplier_form(result, pages: list[PageResult]):
    """Bind a purchase-order 'Nom' form to its repeated postal addressee.

    A bare name is not a role anchor. Require both the supplier-order title and
    the same name in a separate, complete postal block before changing roles.
    In particular, the delivery block's telephone cannot fill the supplier form.
    """
    if not pages:
        return result
    page = pages[0]
    rows = all_rows([page], y_factor=0.46)
    titles = [row for row in rows if row.bbox[1] < page.height * 0.3
              and re.search(r"\bcommande\s+fournisseur\b", _fold(row.text))]
    if not titles:
        return result
    title = titles[0]
    segments = [(text, bbox) for row in rows for text, bbox, _ in _split_visual_row(row, page)]
    candidates = []
    for row in rows:
        if not title.bbox[3] < row.bbox[1] < page.height * 0.4:
            continue
        labels = [w for w in row.words if _label_word(w.text) == "nom"
                  and w.bbox[0] < page.width * 0.5]
        for label in labels:
            values = [w for w in row.words if label.bbox[2] < w.bbox[0] < page.width * 0.5]
            name = clean_text(" ".join(w.text for w in values)).strip(" :")
            if len(name) < 4 or _looks_address_line(name):
                continue
            matches = [box for text, box in segments if _fold(text) == _fold(name)
                       and box[0] > page.width * 0.5
                       and title.bbox[3] < box[1] < page.height * 0.4]
            for box in matches:
                address_lines = []
                last_y = box[3]
                for text, bbox in sorted(segments, key=lambda item: (item[1][1], item[1][0])):
                    if bbox[1] <= box[3] or abs(bbox[0] - box[0]) > page.width * 0.03:
                        continue
                    if bbox[1] - last_y > page.height * 0.035:
                        break
                    if _looks_metadata_line(text) or _is_role_stop_text(_fold(text)):
                        break
                    address_lines.append(text)
                    last_y = bbox[3]
                    if re.search(r"\b\d{5}\s+[A-Za-zÀ-ÿ]", text):
                        break
                candidate = Address(raw_lines=address_lines)
                parsed, _, _ = parse_address(candidate)
                if not (parsed.street and parsed.postal_code and parsed.city):
                    continue
                contact_lines = []
                for following in rows:
                    if not row.bbox[3] <= following.bbox[1] <= row.bbox[3] + page.height * 0.045:
                        continue
                    words = [w for w in following.words if w.bbox[0] < page.width * 0.5]
                    text = " ".join(w.text for w in words)
                    if re.match(r"^(?:tel|telephone|fax|e[- ]?mail)\b", _fold(text)):
                        contact_lines.append(text)
                contacts, _ = _block_contacts(contact_lines)
                candidates.append((name, parsed, contacts))
    if len(candidates) != 1:
        return result
    name, address, contacts = candidates[0]
    supplier = result.supplier
    supplier.name = supplier.legal_name = name
    supplier.address = address
    supplier.department = None
    supplier.contact = Contact(**contacts)
    supplier.phone, supplier.fax, supplier.email = (contacts.get(key) for key in ("phone", "fax", "email"))
    # Do not retain a postcode misclassified as a supplier account code. A real
    # explicitly labelled account code must survive, even if it looks postal.
    postcodes = {m.group(1) for text, _ in segments
                 for m in re.finditer(r"\b(\d{5})\s+[A-Za-zÀ-ÿ]", text)}
    code_labelled = any(re.search(r"\b(?:code|compte|n[°o]?)\s+fournisseur\b", _fold(row.text))
                        and supplier.code and supplier.code in row.text for row in rows)
    if supplier.code in postcodes and not code_labelled:
        supplier.code = None
    # Masthead contacts precede the purchase-order title and cannot belong to
    # the form below it. Correct shared Telephone / Fax labels there as well.
    header_contacts, _ = _block_contacts([text for text, box in segments if box[3] < title.bbox[1]])
    for key in ("phone", "fax", "email"):
        value = header_contacts.get(key)
        if value:
            setattr(result.buyer, key, value)
            setattr(result.buyer.contact, key, value)
    if header_contacts.get("phone") == result.buyer.fax and not header_contacts.get("fax"):
        result.buyer.fax = result.buyer.contact.fax = None
    return result


def recover_accounting_postal_notice(result, pages: list[PageResult]):
    """A relocated accounting service is bill-to only with an invoice cue.

    A legal registered-office footer or a generic change-of-address notice is
    not enough. Preserve the source spelling and require a complete street.
    """
    candidates = []
    for page in pages:
        rows = all_rows([page], y_factor=0.46)
        for row in rows:
            if not re.search(r"\bservice\s+comptabilite\b", _fold(row.text)):
                continue
            nearby = " ".join(r.text for r in rows
                              if row.bbox[1] <= r.bbox[1] <= row.bbox[3] + page.height * 0.04)
            if not re.search(r"\bfactures?\b.*\b(?:adresse|adresser|envoye|envoyee|envoyer)\b", _fold(nearby)):
                continue
            value = row.text.rsplit(":", 1)[-1].strip()
            name, department, address_lines = _choose_party_and_address([value])
            if not name or not address_lines:
                continue
            candidate = Address(raw_lines=address_lines)
            parsed, _, _ = parse_address(candidate)
            if parsed.street and parsed.postal_code and parsed.city:
                candidates.append((name, department, parsed))
    if len(candidates) == 1:
        name, department, address = candidates[0]
        result.bill_to = Party(name=name, legal_name=name, department=department, address=address)
    return result


def recover_ordering_form_addressee(result, pages: list[PageResult]):
    """Resolve an unlabelled vendor opposite an explicit ordering-contact box.

    Require an order title, the buyer caption, and a complete independent
    name/street/locality block above the next labelled postal role. Neither
    company dictionaries nor a fixed customer template are used.
    """
    for page in pages[:1]:
        if not re.search(r"\b(?:bon de commande|purchase order)\b", _fold(page.text)):
            continue
        rows = all_rows([page], y_factor=0.46)
        segments = [{"text": text, "bbox": bbox, "words": words}
                    for row in rows for text, bbox, words in _split_visual_row(row, page)]
        unit = page.width / 595.0 if page.source_type in {"scan_ocr", "image_ocr"} else 1.0
        anchors = _explicit_role_anchors(segments, unit)
        ordering = [a for role, a in anchors if role == "buyer" and a["text"] == "commande par"
                    and a["bbox"][1] < page.height * 0.35]
        if (len(ordering) != 1 or any(role == "supplier" for role, _ in anchors)
                or any(re.fullmatch(r"(?:fournisseur|supplier|vendor)\s*:?", _fold(seg["text"]))
                       for seg in segments)):
            continue
        anchor = ordering[0]
        buyer_left = (anchor["bbox"][0] + anchor["bbox"][2]) / 2 < page.width * 0.5
        opposite = lambda box: ((box[0] + box[2]) / 2 < page.width * 0.5) != buyer_left
        start = max(0, anchor["bbox"][1] - 30 * unit)
        stops = [a["bbox"][1] for _, a in anchors
                 if opposite(a["bbox"]) and a["bbox"][1] > anchor["bbox"][3]]
        if not stops:
            continue
        end = min(min(stops), anchor["bbox"][3] + page.height * 0.16)
        block = [seg["text"] for seg in sorted(segments, key=lambda s: s["bbox"][1])
                 if opposite(seg["bbox"]) and start <= seg["bbox"][1] < end]
        contacts, postal = _block_contacts(block)
        name, department, address_lines = _choose_party_and_address(postal)
        if not name or not address_lines or _looks_metadata_line(name):
            continue
        address = Address(raw_lines=address_lines)
        parsed, _, _ = parse_address(address, infer_country=True)
        if not (parsed.street and parsed.postal_code and parsed.city):
            continue
        # An explicit role block is never displaced; the addressee here is
        # admitted only after all the independent source requirements above.
        result.supplier = Party(name=name, legal_name=name, department=department,
                                address=parsed, contact=Contact(**contacts))
        for row in rows:
            code = re.search(r"\bfournisseur\s+n[°ºo]?\s*[:.-]?\s*([A-Z0-9][A-Z0-9_-]{2,19})\b", row.text, re.I)
            if code:
                result.supplier.code = code.group(1)
                break
    return result


def build_business_addresses(result, pages: list[PageResult], config: dict | None = None) -> list[BusinessAddress]:
    result = recover_explicit_role_blocks(result, pages)
    result = recover_ordering_form_addressee(result, pages)
    result = recover_registration_party_blocks(result, pages)
    result = recover_named_supplier_form(result, pages)
    result = recover_accounting_postal_notice(result, pages)
    cfg = (config or {}).get("addresses", {}) if isinstance(config, dict) else {}
    min_conf = float(cfg.get("min_address_confidence", 0.60))
    role_order = cfg.get("role_priority") or [
        "buyer", "supplier", "ship_to", "bill_to", "sold_to", "deliver_to",
        "invoice_to", "payer", "end_customer", "consignee", "ship_from",
    ]
    out: list[BusinessAddress] = []
    for role in role_order:
        party = getattr(result, role, None)
        if not _party_has_content(party) or not _nonempty_address(party.address):
            continue
        # A free-form addressee parser can put a clearly postal site line in
        # ``department`` when the actual address contains only a postcode.
        # Preserve its source text, but type it as a site rather than an
        # organisational department. Do this before validation/formatting.
        site_department = str(party.department or "").strip()
        if (
            role in {"ship_to", "deliver_to"}
            and party.address.postal_code
            and not party.address.street
            and not party.address.industrial_zone
            and re.match(
                r"^(?:ZONE\s+(?:ARTISANALE|INDUSTRIELLE|D['’]?ACTIVIT[ÉE]S?)|Z\.?\s*[IAE]\.?)\b",
                site_department, re.I,
            )
        ):
            party.address.industrial_zone = site_department
            party.department = None
            if _fold(party.contact.department) == _fold(site_department):
                party.contact.department = None
        infer_country = bool(cfg.get("infer_country_from_postal_pattern", True))
        addr, component_confidence, parse_warnings = parse_address(party.address, infer_country=infer_country)
        validation_status, validation_score, validation_warnings = local_validation(addr, component_confidence)
        addr_conf = _address_confidence(addr, component_confidence)
        if addr_conf < min_conf:
            continue
        role_conf = float(EXPLICIT_ROLE_CONFIDENCE.get(role, 0.90))
        evidence = _find_evidence(pages, party, addr, role=role)
        conf = round(min(0.99, 0.55 * role_conf + 0.45 * addr_conf), 4)
        fp = address_fingerprint(addr)
        warnings: list[str] = list(dict.fromkeys(parse_warnings + validation_warnings))
        if not addr.postal_code and "postal_code_missing" not in warnings:
            warnings.append("postal_code_missing")
        if not addr.city and "city_missing" not in warnings:
            warnings.append("city_missing")

        # Optional authoritative verification against France's official BAN-backed geocoder.
        verify_cfg = cfg.get("verification", {}) if isinstance(cfg.get("verification", {}), dict) else {}
        if bool(verify_cfg.get("enabled", False)) and addr.country_code == "FR":
            vr = verify_french_address(
                addr, endpoint=str(verify_cfg.get("endpoint", "https://data.geopf.fr/geocodage/search")),
                timeout=float(verify_cfg.get("timeout_seconds", 3.5)),
            )
            addr.verification_status = vr.status
            addr.verification_provider = vr.provider
            addr.verification_score = vr.score
            addr.canonical_label = vr.label
            addr.latitude = vr.latitude
            addr.longitude = vr.longitude
            addr.verification_type = vr.result_type
            if vr.insee_code:
                addr.insee_code = vr.insee_code
            if vr.status == "VERIFIED":
                validation_status = "VERIFIED"
                validation_score = max(validation_score, float(vr.score or 0.0))
                addr_conf = max(addr_conf, min(0.995, 0.88 + 0.12 * float(vr.score or 0.0)))
            elif vr.status in {"AMBIGUOUS", "NOT_FOUND"}:
                warnings.append(f"official_address_{vr.status.lower()}")
                validation_status = vr.status
                addr_conf = min(addr_conf, 0.79 if vr.status == "AMBIGUOUS" else 0.69)
            elif vr.status == "UNAVAILABLE":
                warnings.append("official_address_verification_unavailable")
        elif addr.verification_status is None:
            addr.verification_status = "NOT_REQUESTED"
        conf = round(min(0.99, 0.55 * role_conf + 0.45 * addr_conf), 4)
        out.append(BusinessAddress(
            address_id=f"addr_{fp or len(out)+1}", role=role,
            role_label=ROLE_LABELS_FR.get(role, role), party_name=party.name,
            party_code=party.code, department=party.department,
            contact_name=party.contact.name, contact_email=party.contact.email or party.email,
            contact_phone=party.contact.phone or party.phone,
            address=addr, formatted_address=formatted_address(addr), address_fingerprint=fp,
            role_confidence=role_conf, address_confidence=addr_conf, confidence=conf,
            component_confidence=component_confidence, validation_status=validation_status, validation_score=validation_score,
            is_verified_real_address=(validation_status == "VERIFIED"),
            evidence=evidence, warnings=warnings,
        ))

    # Explicitly expose multiple business roles sharing one physical address rather
    # than deduplicating them away (e.g. buyer == ship-to on self-delivery orders).
    by_fp: dict[str, list[BusinessAddress]] = {}
    for item in out:
        if item.address_fingerprint:
            by_fp.setdefault(item.address_fingerprint, []).append(item)
    for group in by_fp.values():
        if len(group) > 1:
            roles = sorted({x.role for x in group})
            for item in group:
                item.shared_with_roles = [r for r in roles if r != item.role]
    return out
