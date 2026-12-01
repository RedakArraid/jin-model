from po_ocr.config import load_config
from uda.business import enhance_purchase_order_with_native_structure
from uda.models import SourceRef, UniversalTable

from test_order_table_header_cells import order, page


def test_wrapped_discount_table_preserves_references_amounts_and_order_date():
    source = page([
        (100, [("Commande Fournisseur", 15, 145)]),
        (140, [("RIXHEIM, le 01 décembre 2026", 15, 146)]),
        (155, [("Référence : 00002541", 15, 124)]),
        (170, [("Du :12 novembre 2026", 15, 144), ("93711 DRANCY CEDEX", 290, 420)]),
        (760, [("Total H.T.", 390, 448), ("5 060,46", 493, 560)]),
    ])
    headers = ["Référence", "Désignation", "Un.", "", "Prix U.", "Remise", "Quantité", "Montant"]
    table = UniversalTable(id="discounted", source=SourceRef(page=1), confidence=0.98, headers=headers, data=[
        headers,
        ["", "Stock :", "", None, "", "", "", ""],
        ["7733701933", "Groupe extérieur multi-split", "", None, "", "", "", ""],
        ["", "Pour deux unités intérieures", "", None, "", "", "", ""],
        ["", "Climate CL5000M 53/2 E", "", None, "1 609,00", "52,50", "4,00", "3 057,12"],
        ["", "PAC 3800", "", None, "", "", "", ""],
        ["8755000541", "Compress 3800i AW", "", None, "", "", "", ""],
        ["", "7 O-S", "", None, "2 500,00", "62,00", "1,00", "950,00"],
        ["8755000541", "Compress 3800i AW 13 O-S", "", None, "2 700,00", "62,00", "1,00", "1 026,00"],
        ["7716780263", "Sonde", "", None, "13,67", "", "2,00", "27,34"],
    ])
    result = order()
    result.purchase_order.number.value = "00002541"
    result = enhance_purchase_order_with_native_structure(result, [table], [source], load_config())
    assert result.purchase_order.number.value == "00002541"
    assert result.purchase_order.order_date.value == "2026-11-12"
    assert result.purchase_order.order_date.raw_value == "12 novembre 2026"
    assert result.totals.total_net == 5060.46
    assert sum(line.line_total for line in result.lines) == 5060.46
    first, short, long, undiscounted = result.lines
    assert first.description == "Groupe extérieur multi-split Pour deux unités intérieures Climate CL5000M 53/2 E"
    assert first.supplier_material_number == "7733701933"
    assert (first.gross_unit_price, first.discount_percent, first.net_unit_price, first.line_total) == (
        1609, 52.5, 764.28, 3057.12,
    )
    assert short.supplier_material_number == long.supplier_material_number == "8755000541"
    assert (short.description, long.description) == ("Compress 3800i AW 7 O-S", "Compress 3800i AW 13 O-S")
    assert (undiscounted.net_unit_price, undiscounted.discount_percent) == (13.67, None)


def tagged_order_page(*footer_rows):
    return page([
        (80, [("TEL 03.85.99.00.44-SIRET 054800958 54161", 12, 340)]),
        (95, [("Voici notre identifiant d'adressage : 054800958_facture-fournisseur-073", 12, 490)]),
        (110, [("C O M M A N D E", 12, 150)]),
        (125, [("N. : 073-5610-011226 01.12.2026", 12, 242), ("! ELM LEBLANC !", 263, 475)]),
        (140, [("! TEL: 08.20.00.30.00 !", 263, 475)]),
        (155, [("! FAX: 01.43.11.73.17 !", 263, 475)]),
        (170, [("! 124-126 RUE DE STALINGRAD !", 263, 475)]),
        (185, [("! 93711 DRANCY CEDEX !", 263, 475)]),
        (260, [("DATE DE LIVRAISON : 04.12.2026", 12, 245)]),
        (275, [("LIEU DE LIVRAISON : RICHARDSON CHALON SUR SAONE", 12, 340)]),
        (290, [("7 RUE DE LA GUERLANDE 71880 CHATENOY LE ROYAL", 12, 340)]),
        (305, [("MODE D'EXPEDITION : Franco", 12, 340)]),
        (375, [("D E S I G N A T I O N QUANTITE UC PRIX HT UT MT. EURO", 48, 540)]),
        (410, [("Code Article : NS000 9", 12, 177)]),
        (425, [("BALLON 48L INOX #8716766630 1,00 U 439,90 U 439,90", 12, 540)]),
        (450, [("Code Article : NS001 7", 12, 177)]),
        (465, [("SORTIE SANITAIRE #8716766623 1,00 U 10,60 U 10,60", 12, 540)]),
        (495, [("MEME COMMANDE QUE LA 073-5440 DU 04/08/26", 12, 340)]),
        (525, [("TOTAL .......... 450,50", 350, 540)]),
        *footer_rows,
    ])


def test_tagged_supplier_rows_keep_customer_codes_and_reconcile_unlabelled_total_ht():
    source = tagged_order_page()
    result = order()
    result.supplier.code = "073"
    result = enhance_purchase_order_with_native_structure(result, [], [source], load_config())
    assert result.purchase_order.number.value == "073-5610-011226"
    assert result.purchase_order.expected_delivery_date.value == "2026-12-04"
    assert [(line.supplier_material_number, line.customer_material_number, line.uom, line.line_total)
            for line in result.lines] == [
        ("8716766630", "NS000 9", "U", 439.90),
        ("8716766623", "NS001 7", "U", 10.60),
    ]
    assert result.lines[0].description == "BALLON 48L INOX"
    assert result.totals.total_before_tax == result.totals.subtotal == 450.50
    assert result.totals.total_gross is result.totals.total_vat is None
    assert result.supplier.name == "ELM LEBLANC"
    assert result.supplier.address.postal_code == "93711"
    assert result.supplier.contact.phone == "08.20.00.30.00"
    assert result.supplier.contact.fax == "01.43.11.73.17"
    assert result.supplier.code is None
    assert result.buyer.contact.phone == "03.85.99.00.44"
    assert result.logistics.shipping_method == "Franco"


def test_tagged_supplier_rows_preserve_explicit_tax_and_gross_total():
    source = tagged_order_page(
        (545, [("TOTAL TVA 90,10", 350, 540)]),
        (565, [("TOTAL TTC 540,60", 350, 540)]),
    )
    result = enhance_purchase_order_with_native_structure(order(), [], [source], load_config())
    assert len(result.lines) == 2
    assert result.totals.total_vat == 90.10
    assert result.totals.total_gross == 540.60
