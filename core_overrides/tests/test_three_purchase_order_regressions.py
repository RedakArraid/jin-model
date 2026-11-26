"""Portable regressions for scanned fees and native dual-reference orders."""

from po_ocr.address_intelligence import parse_address
from po_ocr.address_roles import _find_evidence, build_business_addresses
from po_ocr.config import load_config
from po_ocr.extract import all_rows, extract_totals
from po_ocr.models import Address, Party
from uda.business import (
    _extract_geometry_table_items_v46,
    _merge_explicit_page_charges_v63,
    _semantic_text_table_items_v68,
)
from jin_runtime.order_numbers import _explicit_geometry_prefix_is_compatible

from test_order_table_header_cells import order, page


def test_scanned_quantity_plural_and_border_glyph_recover_one_product():
    source = page([
        (180, [("DESIGNATION", 20, 120), ("QUANTITES", 300, 360),
               ("DELAI", 380, 420), ("MONTANT", 500, 560)]),
        (195, [("CODE", 20, 60), ("REFERENCE FOURNISSEUR", 100, 250),
               ("Sem/Ann", 380, 430), ("P.U NET H.T.", 460, 560)]),
        (220, [("UNITE EXT QUADRISPLIT CLIMATE 5000 M 8,2KW R32 1,00 {48/26", 20, 450)]),
        (235, [("987336 7733701936 PIECE 1.231,20 1.231,20", 20, 560)]),
        (245, [("7733701936", 100, 180)]),
    ])
    source.source_type = "scan_ocr"
    lines, _ = _semantic_text_table_items_v68([source], {})
    assert len(lines) == 1
    assert (lines[0].material_number, lines[0].customer_material_number) == (
        "7733701936", "987336",
    )
    assert (lines[0].quantity, lines[0].unit_price, lines[0].line_total) == (
        1, 1231.20, 1231.20,
    )
    assert lines[0].delivery_week == "48/26"


def test_merged_port_and_packaging_amounts_are_not_one_freight_total():
    source = page([
        (170, [("PORT EMBALLAGE EMBALLAGE FRAIS 35,00 10,02", 20, 500)]),
    ])
    assert extract_totals(all_rows([source])).total_shipping is None

    # In the physical rows, the amounts are distinct and must remain so.
    source = page([
        (170, [("EMBALLAGE", 20, 130), ("35,00", 500, 550)]),
        (190, [("PORT EMBALLAGE FRAIS", 20, 260), ("10,02", 500, 550)]),
    ])
    source.source_type = "scan_ocr"
    result, counts = _merge_explicit_page_charges_v63(order(), [source], {})
    assert counts == {"packaging": 1, "shipping": 1}
    assert [(charge.charge_type, charge.amount) for charge in result.additional_charges] == [
        ("packaging", 35.0), ("shipping", 10.02),
    ]


def test_dual_reference_discount_table_keeps_customer_codes_and_only_detail_fees():
    first = page([
        (405, [("Référence", 16, 85), ("Ref", 98, 115), ("Four", 116, 145),
               ("Nombre", 178, 220), ("Désignation", 224, 300),
               ("Quantité", 361, 415), ("P.P.", 418, 455),
               ("Rem", 458, 485), ("Prix", 486, 505), ("HT", 506, 524),
               ("Montant", 525, 561), ("HT", 562, 590)]),
        (474, [("136\u202f394", 25, 64), ("30002244", 64, 118),
               ("1", 195, 202), ("PCE", 203, 220),
               ("COMMANDE DISTANCE", 224, 355),
               ("1,000", 371, 394), ("PCE", 396, 412),
               ("197,00", 425, 452), ("49,00", 460, 477),
               ("100,47", 492, 520), ("100,47", 544, 572)]),
        (485, [("BFU 30002244", 224, 300)]),
        (496, [("Contribution REP PMCB", 224, 330), ("0,14", 555, 580)]),
        (507, [("DEEE 0.12", 224, 280), ("0,12", 555, 580)]),
        (520, [("28\u202f891", 30, 64), ("87172077500", 64, 145),
               ("1", 195, 202), ("PCE", 203, 220),
               ("TABLEAU NGVA/NGVB -4H", 224, 352),
               ("1,000", 371, 394), ("PCE", 396, 412),
               ("457,00", 425, 452), ("40,00", 460, 477),
               ("274,20", 492, 520), ("274,20", 544, 572)]),
    ])
    lines, _ = _extract_geometry_table_items_v46([first], load_config(None))
    assert [(line.customer_material_number, line.supplier_material_number)
            for line in lines] == [("136394", "30002244"), ("28891", "87172077500")]
    assert [line.uom for line in lines] == ["PCE", "PCE"]
    assert [line.description for line in lines] == [
        "COMMANDE DISTANCE BFU 30002244", "TABLEAU NGVA/NGVB -4H",
    ]
    assert [line.line_total for line in lines] == [100.47, 274.20]

    summary = page([
        (730, [("Total HT", 420, 475), ("374,67", 540, 580)]),
        (744, [("Contribution REP PMCB", 360, 480), ("0,14", 540, 580)]),
        (757, [("DEEE", 360, 405), ("0,12", 540, 580)]),
        (770, [("HT + Eco-taxes", 420, 515), ("374,93", 540, 580)]),
    ], number=2)
    result, counts = _merge_explicit_page_charges_v63(order(), [first, summary], {})
    assert counts == {"environmental_fee": 2}
    assert sorted(charge.amount for charge in result.additional_charges) == [0.12, 0.14]


def test_fra_country_and_named_site_are_not_address_complements_or_departments():
    addr, _, _ = parse_address(Address(raw_lines=["85800 GIVRAND", "FRA"]))
    assert (addr.country, addr.country_code, addr.address_complement) == (
        "France", "FR", None,
    )
    result = order()
    result.ship_to = Party(
        name="BIO habitat Givrand GV",
        department="Zone Artisanale Soleil Levant",
        address=Address(line1="85800 GIVRAND", line2="FRA", postal_code="85800", city="GIVRAND"),
    )
    addresses = build_business_addresses(result, [])
    delivery = next(item for item in addresses if item.role == "ship_to")
    assert delivery.department is None
    assert delivery.address.industrial_zone == "Zone Artisanale Soleil Levant"
    assert delivery.address.address_complement is None
    assert "Zone Artisanale Soleil Levant" in delivery.formatted_address


def test_delivery_evidence_does_not_include_neighboring_supplier_postcode():
    source = page([
        (100, [("Adresse", 20, 65), ("de", 69, 80), ("livraison", 84, 140)]),
        (121, [("BIO", 20, 40), ("habitat", 44, 82), ("ELM", 320, 350)]),
        (142, [("85800", 20, 55), ("GIVRAND", 60, 112),
               ("93711", 320, 355), ("Drancy", 360, 400)]),
    ])
    address = Address(line1="85800 GIVRAND", postal_code="85800", city="GIVRAND")
    party = Party(name="BIO habitat", address=address)
    evidence = _find_evidence([source], party, address, role="ship_to")
    assert evidence.source_text == "85800 GIVRAND"


def test_repeated_order_base_on_next_page_is_corroboration_not_conflict():
    evidence = {"page": 1, "extraction_method": "inline_transaction_header"}
    same_order = {"source": "geometry_explicit_order_number", "page": 2,
                  "value": "CDE283454"}
    other_order = {"source": "geometry_explicit_order_number", "page": 2,
                   "value": "CDE283455"}
    assert _explicit_geometry_prefix_is_compatible("283454/AC", same_order, evidence)
    assert not _explicit_geometry_prefix_is_compatible("283454/AC", other_order, evidence)
