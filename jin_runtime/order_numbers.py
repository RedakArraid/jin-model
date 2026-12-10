"""Conservative source and cross-candidate checks for the customer's PO number.

Agreement between extractors is corroboration, never ground-truth validation.
This module deliberately never changes the extracted identifier.
"""
from __future__ import annotations

import math
import re
import unicodedata
from typing import Any


# Keep promotion and final auditing aligned: an explicit grouped header is as
# authoritative as an inline number, not a weak fallback that geometry may erase.
STRONG_ORDER_NUMBER_METHODS = frozenset({
    "explicit_attached_numero_below_order_title",
    "explicit_order_label",
    "explicit_composite_erp_order_id",
    "explicit_segmented_order_number",
    "explicit_n_de_commande",
    "inline_transaction_header",
    "spatial_order_number",
    "native_table_anchor",
    "multiblock_order_number",
    "below_numero_label_grouped_erp_value",
    "po_number_composite_duplicate_cleanup_v60",
    "explicit_reference_commande_column_v60",
    "explicit_date_piece_order_column_v60",
})

_TIME_OF_DAY = r"(?:[01]?\d|2[0-3])(?:\s*H(?:\s*[0-5]\d)?|\s*:\s*[0-5]\d)"
_TIME_RANGE = re.compile(
    rf"(?<![A-Z0-9._/\-]){_TIME_OF_DAY}\s*(?:[-–—]|A|AU|TO)\s*{_TIME_OF_DAY}(?![A-Z0-9])"
)


def contains_time_range(value: Any) -> bool:
    """Recognize explicit reception/opening hours, not digit-only ID groups.

    Both endpoints need a time marker (H or colon); identifiers such as
    PO-0800-1145 or AB8H0011H45 remain valid candidates.
    """
    text = "".join(
        char for char in unicodedata.normalize("NFKD", str(value or ""))
        if not unicodedata.combining(char)
    ).upper()
    return bool(_TIME_RANGE.search(text))


def normalize_identifier(value: Any) -> str:
    # Preserve leading zeroes, punctuation and O/0 or I/1 distinctions.
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(value or ""))).upper()


def _source_contains(value: str, text: Any) -> bool:
    if not isinstance(text, str) or not value or len(value) > 128:
        return False
    pattern = r"(?<![A-Z0-9])" + r"\s*".join(re.escape(char) for char in value) + r"(?![A-Z0-9])"
    source = unicodedata.normalize("NFKC", text).upper()
    for match in re.finditer(pattern, source):
        # PO-123 must not match a fragment of PO-123/2 or X/PO-123.
        # A sentence-ending dot or parenthesis is still legitimate punctuation.
        if re.search(r"[A-Z0-9][._/\-]+$", source[:match.start()]):
            continue
        if re.match(r"[._/\-]+[A-Z0-9]", source[match.end():]):
            continue
        return True
    return False


def _source_contains_reconstructed_separator(value: str, text: Any) -> bool:
    """Trace a canonical segmented ID when scan OCR omitted only its separator."""
    if not isinstance(text, str):
        return False
    canonical = normalize_identifier(value)
    source = normalize_identifier(text)
    if not re.fullmatch(r"\d{2}-\d{10}", canonical):
        return False
    return canonical.replace("-", "") == re.sub(r"\s+", "", source)


def _location_valid(evidence: dict[str, Any]) -> bool:
    page, bbox = evidence.get("page"), evidence.get("bbox")
    return (
        isinstance(page, int) and not isinstance(page, bool) and page > 0
        and isinstance(bbox, (list, tuple)) and len(bbox) == 4
        and all(isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) for x in bbox)
        and bbox[0] >= 0 and bbox[1] >= 0 and bbox[2] > bbox[0] and bbox[3] > bbox[1]
    )


def _order_number_candidates(suggestions: dict[str, Any]) -> list[dict[str, Any]]:
    candidates = list(
        (suggestions.get("anchored_field_candidates") or {}).get("order_number") or []
    )
    anchored = (suggestions.get("anchored_fields") or {}).get("order_number")
    if isinstance(anchored, dict):
        candidates.append(anchored)
    return candidates


def _recover_exact_geometry_location(
    identifier: str,
    evidence: dict[str, Any],
    candidates: list[dict[str, Any]],
) -> dict[str, Any]:
    """Complete missing native-table geometry with an exact same-page anchor."""
    if _location_valid(evidence) or not _source_contains(identifier, evidence.get("source_text")):
        return evidence
    page = evidence.get("page")
    if not isinstance(page, int) or isinstance(page, bool) or page <= 0:
        return evidence
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        if not str(candidate.get("source") or "").startswith("geometry_explicit_order_"):
            continue
        if normalize_identifier(candidate.get("value")) != identifier:
            continue
        if candidate.get("page") != page or not _location_valid(candidate):
            continue
        repaired = dict(evidence)
        repaired["bbox"] = candidate["bbox"]
        repaired["location_recovered_from"] = candidate.get("source")
        return repaired
    return evidence


def _plausible_corroborating_candidate(value: Any) -> bool:
    """Reject amounts, dates and prose before comparing independent PO candidates.

    Geometry extractors can occasionally read the fractional tail of a price
    (for example ``079,10`` from ``1 079,10``) next to a loose ``N°`` label.
    Such a monetary value is not independent evidence for a purchase-order
    identifier and must never create a source-conflict review.
    """
    text = " ".join(str(value or "").split()).strip()
    identifier = normalize_identifier(text)
    if contains_time_range(text):
        return False
    if len(identifier) < 5 or sum(char.isdigit() for char in identifier) < 2:
        return False
    # French/European amounts: 079,10, 1 079,10, 1.079,10, 1079,10 EUR.
    # Also cover dot-decimal output when the extractor normalized the comma.
    monetary = re.sub(r"\s*(?:€|EUR|EURO(?:S)?)\s*$", "", text, flags=re.I)
    if re.fullmatch(
        r"[+-]?(?:\d{1,3}(?:[ .\u00a0\u202f]\d{3})+|\d+)[,.]\d{2}",
        monetary,
    ):
        return False
    if re.fullmatch(
        r"(?:\d{1,2}[/.-]){2}\d{2,4}|\d{4}[-/]\d{1,2}[-/]\d{1,2}",
        text,
    ):
        return False
    folded = "".join(
        char for char in unicodedata.normalize("NFKD", text)
        if not unicodedata.combining(char)
    ).casefold()
    if re.search(
        r"\b(?:janvier|fevrier|mars|avril|mai|juin|juillet|aout|septembre|"
        r"octobre|novembre|decembre)\b",
        folded,
    ) and re.search(r"\b(?:le|du|au|reprise|fermeture)\b", folded):
        return False
    if len(re.findall(r"[A-Za-zÀ-ÿ]{2,}", text)) >= 4:
        return False
    return True


def _explicit_geometry_prefix_is_compatible(
    identifier: str,
    candidate: dict[str, Any],
    evidence: dict[str, Any],
) -> bool:
    """Treat a same-page explicit spatial prefix as partial corroboration."""
    candidate_value = normalize_identifier(candidate.get("value"))
    identifier_base = identifier.split("/", 1)[0]
    candidate_base = re.sub(r"^CDE(?=\d)", "", candidate_value)
    repeated_suffix = (
        str(evidence.get("extraction_method") or "")
        == "repeated_explicit_order_suffix_v61"
        and candidate_base == identifier_base
    )
    separator_only_equivalent = bool(
        re.sub(r"[^A-Z0-9]", "", candidate_value)
        == re.sub(r"[^A-Z0-9]", "", identifier)
    )
    return bool(
        str(candidate.get("source") or "").startswith("geometry_explicit_order_")
        and candidate_value
        and len(candidate_base) >= 5
        and (
            (len(candidate_value) < len(identifier) and identifier.startswith(candidate_value))
            or candidate_base == identifier_base
            or separator_only_equivalent
        )
        and (
            candidate.get("page") == evidence.get("page")
            or repeated_suffix
            or (
                isinstance(evidence.get("page"), int)
                and candidate.get("page") == evidence["page"] + 1
                and "/" in identifier
                and candidate_base == identifier_base
            )
        )
    )


def _inline_header_outranks_lower_body_candidate(
    candidate: dict[str, Any], evidence: dict[str, Any]
) -> bool:
    """Ignore a later body-level ``Commande`` reference below the PO header.

    Customer purchase orders sometimes quote their own customer's order in a
    project/line description.  The inline transaction header is the emitting
    customer's PO identifier; a geometry label several rows below on the same
    page is useful metadata, but is not a competing document identifier.
    """
    if str(evidence.get("extraction_method") or "") not in {
        "inline_transaction_header",
        "explicit_attached_numero_below_order_title",
        "explicit_order_label",
        "explicit_composite_erp_order_id",
        "explicit_n_de_commande",
    }:
        return False
    if not str(candidate.get("source") or "").startswith("geometry_explicit_order_"):
        return False
    if candidate.get("page") != evidence.get("page"):
        return False
    candidate_bbox, evidence_bbox = candidate.get("bbox"), evidence.get("bbox")
    return bool(
        isinstance(candidate_bbox, (list, tuple)) and len(candidate_bbox) == 4
        and isinstance(evidence_bbox, (list, tuple)) and len(evidence_bbox) == 4
        and all(isinstance(value, (int, float)) for value in (*candidate_bbox, *evidence_bbox))
        and candidate_bbox[1] > evidence_bbox[3] + 40
    )


def check_order_number(po: dict[str, Any], suggestions: dict[str, Any]) -> dict[str, Any]:
    header = po.get("purchase_order") or po
    field = header.get("number") or header.get("order_number") or {}
    value = field.get("value") if isinstance(field, dict) else field
    identifier = normalize_identifier(value)
    evidence = dict(field.get("evidence") or {}) if isinstance(field, dict) else {}
    candidates = _order_number_candidates(suggestions)
    issues: list[str] = []
    corroboration = []
    if not identifier:
        issues.append("ORDER_NUMBER_MISSING")
    else:
        if contains_time_range(value) or len(identifier) > 128 or re.fullmatch(r"(?:\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}|\d{4}[-/]\d{2}[-/]\d{2})", identifier):
            issues.append("ORDER_NUMBER_FORMAT_SUSPICIOUS")
        evidence_method = str(evidence.get("extraction_method") or "")
        source_supported = _source_contains(identifier, evidence.get("source_text"))
        if (
            not source_supported
            and evidence_method == "explicit_segmented_order_number_reconstructed_separator"
        ):
            source_supported = _source_contains_reconstructed_separator(
                identifier, evidence.get("source_text")
            )
        if source_supported:
            evidence = _recover_exact_geometry_location(identifier, evidence, candidates)
        if not (_location_valid(evidence) and source_supported):
            issues.append("ORDER_NUMBER_EVIDENCE_MISSING")
        if evidence_method.startswith("geometry_explicit_order_"):
            for line in po.get("lines") or []:
                if not isinstance(line, dict):
                    continue
                if line.get("page") and line.get("page") != evidence.get("page"):
                    continue
                description = line.get("description") or line.get("raw_text") or ""
                references = (line.get("material_number"), line.get("supplier_material_number"),
                              line.get("customer_material_number"), line.get("article_number"))
                if _source_contains(identifier, description) and any(
                    len(normalize_identifier(reference)) >= 5
                    and normalize_identifier(reference) != identifier
                    and _source_contains(normalize_identifier(reference), value)
                    for reference in references if reference
                ):
                    issues.append("ORDER_NUMBER_OVERLAPS_PRODUCT_DESCRIPTION")
                    break
        original = header.get("number_original")
        original_value = original.get("value") if isinstance(original, dict) else original
        original_evidence = original.get("evidence") if isinstance(original, dict) else {}
        if not isinstance(original_evidence, dict):
            original_evidence = {}
        original_method = str(
            original_evidence.get("extraction_method")
            or (original.get("extraction_method") if isinstance(original, dict) else "")
            or ""
        )
        if (
            original_value
            and not (
                isinstance(original, dict)
                and original.get("disqualified_reason")
            )
            and _plausible_corroborating_candidate(original_value)
            and normalize_identifier(original_value) != identifier
            and (not original_method or original_method in STRONG_ORDER_NUMBER_METHODS)
        ):
            issues.append("ORDER_NUMBER_REPLACED_DIFFERENT_CORE_VALUE")
        seen = set()
        for candidate in candidates:
            if not isinstance(candidate, dict) or not candidate.get("value"):
                continue
            if not _plausible_corroborating_candidate(candidate["value"]):
                continue
            candidate_value = normalize_identifier(candidate["value"])
            key = (candidate_value, candidate.get("page"))
            if key in seen:
                continue
            seen.add(key)
            agrees = (
                candidate_value == identifier
                or _explicit_geometry_prefix_is_compatible(identifier, candidate, evidence)
            )
            lower_body_reference = _inline_header_outranks_lower_body_candidate(
                candidate, evidence
            )
            disqualified_original = bool(
                isinstance(original, dict)
                and original.get("disqualified_reason")
                and normalize_identifier(original_value) == candidate_value
            )
            detail = {"value": candidate["value"], "page": candidate.get("page"),
                      "bbox": candidate.get("bbox"), "agrees": agrees,
                      "source": candidate.get("source")}
            if lower_body_reference:
                detail["ignored_reason"] = "LOWER_BODY_REFERENCE_BELOW_INLINE_PO_HEADER"
            elif disqualified_original:
                detail["ignored_reason"] = str(original.get("disqualified_reason"))
            corroboration.append(detail)
            if not agrees and not lower_body_reference and not disqualified_original:
                issues.append("ORDER_NUMBER_CANDIDATES_DISAGREE")
        field_warnings = set(field.get("warnings") or []) if isinstance(field, dict) else set()
        field_warnings.discard("promoted_from_explicit_geometry_anchor")
        if isinstance(field, dict) and (
            field_warnings or field.get("validation_status") in {"WARNING", "INVALID"}
        ):
            issues.append("ORDER_NUMBER_CORE_WARNING")
    return {
        "value": value, "source_evidence": evidence,
        "status": "REVIEW_REQUIRED" if issues else "SOURCE_SUPPORTED",
        "issues": list(dict.fromkeys(issues)), "corroborating_candidates": corroboration,
        "qualification": "Source tracing and candidate agreement do not guarantee identifier accuracy; no value is inferred or replaced.",
    }
