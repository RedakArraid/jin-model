"""Portable regressions for scanned fees and native dual-reference orders."""

from po_ocr.address_intelligence import parse_address
from po_ocr.address_roles import _find_evidence, build_business_addresses
from po_ocr.config import load_config
from po_ocr.extract import all_rows, extract_totals
from po_ocr.models import AdditionalCharge, Address, LineItem, Party
from uda.business import (
    _dual_reference_discount_rows_v5202,
    _extract_geometry_table_items_v46,
    _merge_explicit_page_charges_v63,
    _native_table_line_items_and_charges,
    _repair_dual_reference_piece_table,
    _sanitize_summary_totals_v46,
    _semantic_text_table_items_v68,
    _supplier_code_from_order_header,
    enhance_purchase_order_with_native_structure,
)
from uda.models import SourceRef, UniversalTable
from jin_runtime.order_numbers import _explicit_geometry_prefix_is_compatible

from test_order_table_header_cells import order, page


def test_subtotal_before_shipping_is_not_a_gross_total():
    source = page([
        (350, [("TOTAL", 20, 90), ("165.30€", 510, 560)]),
        (370, [("FRAIS DE PORT", 20, 130), ("20.00€", 510, 560)]),
        (390, [("TOTAL H.T.", 20, 130), ("185.30€", 510, 560)]),
    ])
    result = order()
    result.totals.grand_total = result.totals.amount_due = result.totals.total_gross = 165.30
    result = _sanitize_summary_totals_v46(result, [source], {})
    assert result.totals.subtotal == 165.30
    assert result.totals.total_net == 185.30
    assert result.totals.grand_total is result.totals.total_gross is result.totals.amount_due is None


def test_native_article_and_internal_columns_keep_the_freight_separate():
    headers = ["Réf. article", "N° interne", "Nombre", "Désignation", "Quantité", "Prix HT", "Montant HT"]
    table = UniversalTable(id="articles", source=SourceRef(page=1), confidence=0.98, headers=headers, data=[
        headers,
        ["1234567890/GE\nTRANSPORTPD", "7654321\n1234567", "1 UNI\n1 UNI",
         "Commandé par le dépôt : ABC\nPour Cmde 1 234 567\nGICLEUR POUR BRULEUR\nTRANSPORT PIECES",
         "1,000UNI\n1,000UNI", "148,20\n20,00", "148,20\n20,00"],
    ])
    lines, charges = _native_table_line_items_and_charges([table])
    assert len(lines) == len(charges) == 1
    assert lines[0].supplier_material_number == "1234567890/GE"
    assert lines[0].customer_material_number == "7654321"
    assert lines[0].description == "GICLEUR POUR BRULEUR"
    assert lines[0].uom == "UNI"
    assert (charges[0].charge_type, charges[0].code, charges[0].amount) == ("shipping", "TRANSPORTPD", 20)


def test_geometry_table_separates_public_price_net_price_and_freight():
    source = page([
        (438, [("Référence", 18, 67), ("Désignation", 84, 150), ("P.P.", 376, 393),
               ("HT", 395, 409), ("Rem", 411, 434), ("Quantité", 440, 478),
               ("Prix", 499, 517), ("HT", 519, 530), ("Montant", 542, 578), ("HT", 579, 590)]),
        (472, [("87168340540", 18, 79), ("ECHANGEUR A PLAQUES 28KW", 84, 228),
               ("215,00", 375, 406), ("1,000", 448, 472), ("PCE", 476, 495),
               ("122,55", 500, 530), ("122,55", 553, 583)]),
        (488, [("PORT", 18, 44), ("PORT BOSCH", 84, 144), ("20,00", 380, 406),
               ("1,000", 448, 472), ("TRP", 476, 495), ("20,00", 505, 530), ("20,00", 558, 583)]),
    ])
    lines, charges = _extract_geometry_table_items_v46([source], load_config(), "EUR")
    line, = lines
    charge, = charges
    assert (line.description, line.uom) == ("ECHANGEUR A PLAQUES 28KW", "PCE")
    assert (line.gross_unit_price, line.net_unit_price, line.line_total) == (215, 122.55, 122.55)
    assert (charge.charge_type, charge.description, charge.amount) == ("shipping", "PORT BOSCH", 20)


def test_public_price_table_keeps_printed_discounts_and_eco_fees_on_their_lines():
    header = [("Référence", 18, 67), ("Désignation", 84, 150), ("P.P.", 376, 393),
              ("HT", 395, 409), ("Quantité", 440, 478), ("Prix", 499, 517),
              ("HT", 519, 530), ("Montant", 542, 578), ("HT", 579, 590)]
    source = page([
        (375, header),
        (395, [("7716780263", 18, 79), ("SONDE EXTERIEURE", 84, 220),
               ("25,00", 375, 406), ("1,00", 448, 472), ("PCE", 476, 495),
               ("12,56", 500, 530), ("12,56", 553, 583)]),
        (408, [("DEEE", 84, 112), ("0.04", 115, 132), ("0,04", 500, 530), ("0,04", 553, 583)]),
        (421, [("Remise : 49,75", 84, 197)]),
        (440, [("7733701932", 18, 79), ("CLIMATE 5000 M", 84, 220),
               ("1", 375, 380), ("293,00", 382, 406), ("5,00", 448, 472), ("PCE", 476, 495),
               ("552,76", 500, 530), ("2", 548, 553), ("763,79", 555, 583)]),
        (453, [("- 4,1KW - R32", 84, 190)]),
        (466, [("DEEE", 84, 112), ("7.69", 115, 135), ("7,69", 500, 530), ("38,45", 553, 583)]),
        (479, [("Remises : 55,00 + 5,00", 84, 222)]),
        (500, [("ALLEGE", 84, 126)]),
    ])
    summary = page([
        (375, header),
        (480, [("TOTAL HT DU BON :", 350, 480), ("2 776,35 €", 490, 570)]),
        (500, [("TOTAL ECO-TAXES :", 350, 480), ("38,49 €", 490, 570)]),
        (520, [("TOTAL HT + ECOTAXES :", 350, 480), ("2 814,84 €", 490, 570)]),
    ], number=2)
    config = load_config()
    config["addresses"]["verification"]["enabled"] = False
    result = enhance_purchase_order_with_native_structure(order(), [], [source, summary], config)
    first, second = result.lines
    assert first.discount_percent == 49.75
    assert second.discount_percent == 57.25
    assert second.notes == ["Remises : 55,00 + 5,00"]
    assert second.description == "CLIMATE 5000 M - 4,1KW - R32"
    assert (second.gross_unit_price, second.net_unit_price, second.line_total) == (1293, 552.76, 2763.79)
    assert [(fee.parent_material_number, fee.quantity, fee.amount) for fee in result.additional_charges] == [
        ("7716780263", 1, 0.04), ("7733701932", 5, 38.45),
    ]
    assert (result.totals.subtotal, result.totals.total_before_tax, result.totals.total_gross) == (
        2776.35, 2814.84, None,
    )


def test_public_price_discount_requires_agreement_with_printed_net():
    from uda.business import _apply_printed_public_price_discount

    line = LineItem(gross_unit_price=1293, net_unit_price=552.76, line_total=2763.79)
    assert not _apply_printed_public_price_discount(line, "Remises : 55,00 + 50,00")
    assert line.discount_percent is None
    assert line.net_unit_price == 552.76


def test_order_header_reads_the_supplier_code_from_the_value_row():
    source = page([
        (160, [("Date", 20, 60), ("Fournisseur", 120, 170), ("N° Commande", 200, 260)]),
        (180, [("03/12/2026", 20, 65), ("562", 127, 151), ("123 456", 202, 260)]),
    ])
    assert _supplier_code_from_order_header([source]) == "562"


def test_explicit_vendor_column_wins_over_the_reference_inside_the_description():
    source = page([])
    source.text = (
        "N/ Référ. Designation V/ Référence Qte. Com. Qte. Liv. Qte. Rest. P.U.HT Remise\n"
        "ABC12345 1234567890 Kit intérieur 2345678901 2,00UN 2,00 1.000,00 55+5+3\n"
        "Composé de :\n2 345 678 900 Unité intérieure\n"
        "ABC12346 Module extérieur 2345678902 1,00UN 1,00 100,00 50\n"
    )
    lines, charges = _dual_reference_discount_rows_v5202([source], {})
    assert not charges
    assert [line.supplier_material_number for line in lines] == ["2345678901", "2345678902"]
    assert lines[0].customer_material_number == "ABC12345"
    assert lines[0].delivered_quantity is None
    assert lines[0].line_net_amount == 829.35
    assert lines[0].notes == ["Composé de :", "2 345 678 900 Unité intérieure"]


def test_derogation_label_between_columns_does_not_hide_the_supplier_reference():
    source = page([])
    source.text = (
        "DESIGNATION QUANTITES DELAI MONTANT\n"
        "CODE REFERENCE FOURNISSEUR Sem/Ann P.U NET H.T.\n"
        "POMPE CHALEUR 1,00 49/26\n"
        "1234567 DEROG 8765432100 BES-301026-1044 PIECE 2.746,00 2.746,00\n"
        "A765432100\n"
    )
    lines, _ = _semantic_text_table_items_v68([source], {})
    assert len(lines) == 1
    assert lines[0].supplier_material_number == "8765432100"


def test_piece_table_keeps_gross_price_description_and_freight_without_tax_code():
    source = page([
        (100, [("Article Désignation Quantité U.C.P. unit. U.A. PU Net Montant HT T", 10, 560)]),
        (120, [("C12345 8765432100 1,000 PIEC 50,00€ PIEC 25,00 25,00 6", 10, 560)]),
        (140, [("MOTEUR DE REMPLACEMENT", 40, 180), ("% 50,00", 380, 430)]),
        (160, [("Frais de livraison", 40, 120), ("20,006", 534, 560)]),
        (780, [("Taux TVA 20,00", 170, 235), ("54,00 EUR", 491, 540)]),
    ])
    result = order()
    result.lines = [LineItem(page=1, material_number="C12345", quantity=1, net_unit_price=25, line_total=25)]
    result.additional_charges = [AdditionalCharge(page=1, description="Frais de livraison", amount=20.006)]
    assert _repair_dual_reference_piece_table(result, [source], "EUR") == 1
    line = result.lines[0]
    assert (line.description, line.uom) == ("MOTEUR DE REMPLACEMENT", "PIEC")
    assert (line.gross_unit_price, line.net_unit_price, line.discount_percent) == (50, 25, 50)
    assert result.additional_charges[0].amount == 20
    assert result.totals.total_gross == 54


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
