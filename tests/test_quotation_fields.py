"""Supplier offers have their own contract, never a disguised purchase order."""
from __future__ import annotations

import pymupdf

from jin_runtime.clean_output import build_clean_output, clean_output_schema
from jin_runtime.extraction_gate import apply_extraction_gate
from jin_runtime.quotation_fields import extract_quotation


def _write(page, x, y, text):
    page.insert_text((x, y), text, fontsize=9)


def _offer_pdf(*, incomplete=False, two_page_line=False, locality_only=False,
               recipient_location="84000 AVIGNON"):
    doc = pymupdf.open()
    first = doc.new_page(width=595, height=842)
    _write(first, 55, 45, "elm.leblanc SAS")
    _write(first, 55, 60, "124, 126 rue de Stalingrad")
    _write(first, 55, 75, "F-93711 Drancy Cedex")
    _write(first, 245, 100, "Offre de prix")
    _write(first, 55, 165, "Offre redigee par : Camille Test")
    _write(first, 55, 150, "Contact commercial : Camille Vente")
    _write(first, 55, 180, "Tel. : 06 12 34 56 78")
    _write(first, 55, 195, "E-mail : camille@example.test")
    _write(first, 325, 165, "Societe : CLIENT TEST")
    _write(first, 325, 180, "A l'attention de : Lea Client")
    _write(first, 325, 195, "Adresse :" if locality_only else "Adresse : 24 rue Exemple")
    _write(first, 325, 210, recipient_location)
    _write(first, 55, 250, "Affaire / projet : Projet Test")
    _write(first, 55, 265, "Offre n° : OF-2026-42")
    _write(first, 55, 280, "Date de l'offre : 19/10/2026")
    _write(first, 55, 295, "Offre valable jusqu'au : 31/12/2026")
    _write(first, 55, 440, "Informations specifiques a votre projet :")
    _write(first, 55, 460, "INSTALLATEUR : INSTALLATEUR TEST")

    second = doc.new_page(width=595, height=842)
    _write(second, 170, 100, "Equipements")
    _write(second, 55, 115, "Code article")
    _write(second, 180, 115, "Designation")
    if two_page_line:
        _write(second, 55, 690, "7716704737")
        _write(second, 115, 690, "Produit test sur deux pages")
        page = doc.new_page(width=595, height=842)
        _write(page, 55, 48, "elm.leblanc SAS")
        _write(page, 55, 60, "124, 126 rue de Stalingrad")
        _write(page, 55, 70, "7716704737")
        _write(page, 115, 70, "suite du produit")
        _write(page, 55, 82, "7716704738")
        _write(page, 115, 82, "Autre produit")
        _write(page, 340, 82, "100,00")
        _write(page, 395, 82, "2")
        _write(page, 425, 82, "1,50")
        _write(page, 460, 82, "200,00")
        _write(page, 340, 94, "50,00")
        _write(page, 395, 94, "1")
        _write(page, 425, 94, "0,50")
        _write(page, 460, 94, "50,00")
        summary_page = page
        summary_y = 145
        subtotal = "250,00"
        eco = "3,50"
        final = "253,50"
    else:
        _write(second, 55, 170, "7716704737")
        _write(second, 115, 170, "Produit test")
        if not incomplete:
            _write(second, 340, 170, "100,00")
            _write(second, 395, 170, "2")
            _write(second, 425, 170, "1,50")
            _write(second, 460, 170, "200,00")
        summary_page = second
        summary_y = 220
        subtotal = "200,00"
        eco = "3,00"
        final = "203,00"
    _write(summary_page, 390, summary_y, "Sous-total HT")
    _write(summary_page, 460, summary_y, subtotal)
    _write(summary_page, 170, summary_y + 40, "Prix Total net hors taxes et hors eco-participation")
    _write(summary_page, 450, summary_y + 40, subtotal)
    _write(summary_page, 170, summary_y + 55, "Total eco-participation net hors taxes")
    _write(summary_page, 450, summary_y + 55, eco)
    _write(summary_page, 170, summary_y + 70, "PRIX TOTAL NET (hors taxes)")
    _write(summary_page, 450, summary_y + 70, final)
    _write(summary_page, 55, summary_y + 105, "Date de demarrage du Marche (ZFNG) : 19/10/2026")
    _write(summary_page, 55, summary_y + 120, "Date de fin du Marche : 31/12/2026")

    terms = doc.new_page(width=595, height=842)
    _write(terms, 55, 90, "Informations additionnelles")
    _write(terms, 55, 120, "Documentation")
    _write(terms, 55, 135, "Documentation du produit.")
    _write(terms, 55, 160, "Livraisons")
    _write(terms, 55, 175, "Livraison standard.")
    _write(terms, 55, 190, "Conditions")
    _write(terms, 55, 205, "Conditions generales.")
    _write(terms, 55, 400, "elm.leblanc S.A.S")
    data = doc.tobytes()
    doc.close()
    return data


def _extract(data):
    payload = {"document": {"primary_document_type": "quotation"},
               "quality": {"requires_human_review": True, "warnings": [
                   "Transactional page(s) detected as quotation but no structured business extraction was produced."]}}
    return apply_extraction_gate(extract_quotation(data, payload))


def test_offer_is_structured_and_does_not_create_an_order():
    payload = _extract(_offer_pdf())
    offer = payload["quotation_extraction"]
    assert offer["number"]["value"] == "OF-2026-42"
    assert offer["date"]["value"] == "2026-10-19"
    assert offer["valid_until"]["value"] == "2026-12-31"
    assert offer["seller"]["name"] == "elm.leblanc SAS"
    assert offer["seller"]["commercial_contact"]["value"] == "Camille Vente"
    assert offer["recipient"]["name"]["value"] == "CLIENT TEST"
    assert offer["recipient"]["address"]["value"] == "24 rue Exemple, 84000 AVIGNON"
    assert offer["project_details"]["installer"]["value"] == "INSTALLATEUR TEST"
    assert offer["line_items"][0]["references"]["article_number"] == "7716704737"
    assert offer["line_items"][0]["pricing"]["eco_participation_unit"] == 1.5
    assert offer["totals"]["total_net"] == 203
    assert offer["period"]["code"] == "ZFNG"
    assert offer["terms"]["delivery"] == "Livraison standard."
    assert offer["terms"]["conditions"] == "Conditions generales."
    assert offer["validation"]["status"] == "PASS"
    assert payload["extraction_decision"]["status"] == "CHECKS_PASSED"
    clean = build_clean_output(payload)
    assert clean["quotation"]["number"]["value"] == "OF-2026-42"
    assert "order" not in clean
    assert "quotation" in clean_output_schema()["properties"]


def test_incomplete_offer_stays_review_required():
    payload = _extract(_offer_pdf(incomplete=True))
    assert payload["quotation_extraction"]["validation"]["status"] == "WARNING"
    assert "QUOTATION_VALIDATION_INCOMPLETE" in {
        item["code"] for item in payload["extraction_decision"]["reasons"]
    }


def test_locality_only_recipient_address_is_preserved_but_marked_incomplete():
    payload = _extract(_offer_pdf(locality_only=True))
    address = payload["quotation_extraction"]["recipient"]["address"]
    assert address["value"] == "84000 AVIGNON"
    assert address["evidence"]["page"] == 1
    reasons = {item["code"] for item in payload["extraction_decision"]["reasons"]}
    assert "QUOTATION_RECIPIENT_ADDRESS_INCOMPLETE" in reasons
    assert "QUOTATION_RECIPIENT_ADDRESS_MISSING" not in reasons


def test_department_locality_recipient_is_preserved_without_inventing_a_street():
    payload = _extract(_offer_pdf(locality_only=True, recipient_location="73 CHAMBERY"))
    assert payload["quotation_extraction"]["recipient"]["address"]["value"] == "73 CHAMBERY"
    reasons = {item["code"] for item in payload["extraction_decision"]["reasons"]}
    assert "QUOTATION_RECIPIENT_ADDRESS_INCOMPLETE" in reasons
    assert "QUOTATION_RECIPIENT_ADDRESS_MISSING" not in reasons


def _offer_with_boundary_price_and_blank_fields():
    doc = pymupdf.open()
    first = doc.new_page(width=612, height=792)
    _write(first, 245, 100, "Offre de prix")
    second = doc.new_page(width=612, height=792)
    _write(second, 170, 110, "Equipements")
    _write(second, 55, 125, "Code article")
    _write(second, 180, 125, "Designation")
    _write(second, 55, 690, "7716704737")
    _write(second, 115, 690, "Article au bas de page")
    _write(second, 340, 711, "10,00")
    _write(second, 395, 711, "2")
    _write(second, 460, 711, "20,00")
    third = doc.new_page(width=612, height=792)
    _write(third, 390, 66, "Sous-total HT")
    _write(third, 460, 66, "20,00")
    _write(third, 170, 100, "Autres produits")
    _write(third, 55, 115, "Code article")
    _write(third, 180, 115, "Designation")
    _write(third, 55, 145, "7716704738")
    _write(third, 115, 145, "Article gratuit sans total")
    _write(third, 340, 158, "0,00")
    _write(third, 395, 158, "1")
    _write(third, 55, 185, "7716704739")
    _write(third, 115, 185, "Article sans prix")
    _write(third, 395, 196, "3")
    _write(third, 442, 196, "1,50")
    _write(third, 55, 225, "7716704740")
    _write(third, 115, 225, "Article suivant")
    _write(third, 340, 225, "5,00")
    _write(third, 395, 225, "1")
    _write(third, 460, 225, "5,00")
    _write(third, 55, 245, "7716704741")
    _write(third, 115, 245, "Article sans quantite")
    _write(third, 340, 245, "6,00")
    _write(third, 460, 245, "6,00")
    _write(third, 390, 280, "Sous-total HT")
    _write(third, 460, 280, "11,00")
    _write(third, 170, 330, "Prix Total net hors taxes et hors eco-participation")
    _write(third, 450, 330, "31,00")
    _write(third, 170, 345, "Total eco-participation net hors taxes")
    _write(third, 450, 345, "4,50")
    _write(third, 170, 360, "PRIX TOTAL NET (hors taxes)")
    _write(third, 450, 360, "35,50")
    data = doc.tobytes()
    doc.close()
    return data


def test_boundary_price_and_cross_page_subtotal_do_not_shift_later_articles():
    offer = _extract(_offer_with_boundary_price_and_blank_fields())["quotation_extraction"]
    items = offer["line_items"]
    assert [item["references"]["article_number"] for item in items] == [
        "7716704737", "7716704738", "7716704739", "7716704740", "7716704741"]
    assert (items[0]["quantity"], items[0]["pricing"]["unit_price"], items[0]["amounts"]["net"]) == (2, 10, 20)
    assert (items[1]["quantity"], items[1]["pricing"]["unit_price"], items[1]["amounts"]) == (1, 0, {})
    assert items[2]["quantity"] == 3
    assert "unit_price" not in items[2]["pricing"]
    assert items[2]["pricing"]["eco_participation_unit"] == 1.5
    assert items[2]["amounts"] == {}
    assert (items[3]["quantity"], items[3]["pricing"]["unit_price"], items[3]["amounts"]["net"]) == (1, 5, 5)
    assert items[4]["quantity"] is None
    assert items[4]["pricing"]["unit_price"] == 6
    assert items[4]["amounts"]["net"] == 6
    assert [section["subtotal"] for section in offer["sections"]] == [20, 11]
    assert offer["validation"]["totals_match"] is True
    assert offer["validation"]["status"] == "WARNING"


def test_continuation_page_and_overlapping_price_row_are_not_lost_or_duplicated():
    offer = _extract(_offer_pdf(two_page_line=True))["quotation_extraction"]
    assert [item["references"]["article_number"] for item in offer["line_items"]] == [
        "7716704737", "7716704738"
    ]
    assert [item["amounts"]["net"] for item in offer["line_items"]] == [200, 50]
    assert "Stalingrad" not in offer["line_items"][0]["description"]
    assert offer["validation"]["status"] == "PASS"


def _offer_with_shifted_continuation_prices(*, subtotal="2 360,00", truncated=False):
    doc = pymupdf.open()
    first = doc.new_page(width=612, height=792)
    _write(first, 245, 100, "Offre de prix")
    _write(first, 170, 680, "Thermostats")
    _write(first, 55, 695, "Code article")
    _write(first, 180, 695, "Designation")
    second = doc.new_page(width=612, height=792)
    _write(second, 55, 80, "7724001291")
    _write(second, 115, 80, "Thermostat filaire à" if truncated else "Thermostat filaire")
    _write(second, 55, 92, "7724001292")
    _write(second, 115, 92, "Thermostat sans fil")
    _write(second, 340, 92, "54,00")
    _write(second, 395, 92, "20")
    _write(second, 425, 92, "0,14")
    _write(second, 460, 92, "1 080,00")
    _write(second, 115, 104, "programmation hebdomadaire")
    _write(second, 340, 104, "64,00")
    _write(second, 395, 104, "20")
    _write(second, 425, 104, "0,14")
    _write(second, 460, 104, "1 280,00")
    _write(second, 390, 128, "Sous-total HT")
    _write(second, 460, 128, subtotal)
    _write(second, 170, 170, "Prix Total net hors taxes et hors eco-participation")
    _write(second, 450, 170, subtotal)
    _write(second, 170, 185, "Total eco-participation net hors taxes")
    _write(second, 450, 185, "5,60")
    _write(second, 170, 200, "PRIX TOTAL NET (hors taxes)")
    _write(second, 450, 200, "2 365,60")
    _write(second, 170, 240, "Autres produits")
    _write(second, 55, 255, "Code article")
    _write(second, 180, 255, "Designation")
    data = doc.tobytes()
    doc.close()
    return data


def test_shifted_page_start_prices_require_arithmetic_and_subtotal_evidence():
    offer = _extract(_offer_with_shifted_continuation_prices())["quotation_extraction"]
    first, second = offer["line_items"]
    assert first["references"]["article_number"] == "7724001291"
    assert (first["quantity"], first["pricing"]["unit_price"], first["amounts"]["net"]) == (20, 54, 1080)
    assert first["pricing"]["evidence"]["page"] == 2
    assert "54,00" in first["pricing"]["evidence"]["source_text"]
    assert second["references"]["article_number"] == "7724001292"
    assert (second["quantity"], second["pricing"]["unit_price"], second["amounts"]["net"]) == (20, 64, 1280)
    assert first["pricing"]["eco_participation_unit"] == second["pricing"]["eco_participation_unit"] == .14
    assert offer["validation"]["status"] == "PASS"

    unreconciled = _extract(_offer_with_shifted_continuation_prices(subtotal="2 361,00"))["quotation_extraction"]
    assert unreconciled["line_items"][0]["quantity"] is None
    assert unreconciled["validation"]["status"] == "WARNING"

    truncated = _extract(_offer_with_shifted_continuation_prices(truncated=True))["quotation_extraction"]
    assert truncated["line_items"][0]["amounts"]["net"] == 1080
    assert "DESCRIPTION_TRUNCATED_AT_PAGE_BREAK" in truncated["line_items"][0]["warnings"]
    assert truncated["validation"]["status"] == "WARNING"


def test_order_with_offer_reference_is_not_treated_as_quotation():
    payload = {"document": {"primary_document_type": "purchase_order"}}
    assert "quotation_extraction" not in extract_quotation(_offer_pdf(), payload)
