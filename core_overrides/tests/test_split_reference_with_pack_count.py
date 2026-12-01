import pytest

from po_ocr.config import load_config
from po_ocr.extract import all_rows, enhance_commercial_terms
from uda.business import _extract_geometry_table_items_v46, enhance_purchase_order_with_native_structure

from test_order_table_header_cells import order, page


def order_page(reference_x=20):
    return page([
        (110, [("COMMANDE FOURNISSEUR N° 02/524088", 305, 540)]),
        (127, [("Adresse de livraison", 44, 182)]),
        (146, [("NOVASANIT ANNEMASSE", 32, 180), ("BOSCH ELM LEBLANC", 296, 430)]),
        (160, [("7, rue Germain Sommeillier", 32, 168), ("124-126 RUE DE STALINGARD", 296, 465)]),
        (174, [("74112 ANNEMASSE Cedex", 32, 173), ("93711 DRANCY CEDEX", 296, 423)]),
        (188, [("FRANCE", 32, 80), ("FRANCE", 296, 344)]),
        (202, [("Tél. : 04 50 95 67 00 / Fax : 04 50 95 60 95", 32, 242),
               ("Tél. : 0 820 003000 / Fax : 01 43 11 73 17", 296, 499)]),
        (318, [("Nos agences et dépôt seront fermés du jeudi 17 décembre", 16, 440)]),
        (395, [("REFERENCE", 25, 82), ("NOMBRE", 102, 143), ("DESIGNATION", 216, 281),
               ("QUANTITE", 350, 399), ("PRIX", 484, 507), ("HT", 509, 522), ("MONTANT", 527, 574)]),
        (448, [("90110971", 20, 56), ("/", 58, 61), ("1", 128, 132), ("PCE", 134, 151),
               ("TRANSMETTEUR DE PRESSION", 158, 290), ("1.000", 364, 385), ("PCE", 386, 403),
               ("23,97", 498, 519), ("23,97", 552, 572)]),
        (459, [("87168351520", reference_x, reference_x + 50)]),
        (470, [("PDR", 158, 176)]),
        (481, [("Soit : 1,000", 158, 201)]),
        (499, [("11240", 20, 43), ("/", 45, 48), ("1,00", 117, 132), ("PCE", 134, 151),
               ("FRAIS PORT COMMANDE CHAUFFAGE", 158, 320), ("1.000", 364, 385), ("PCE", 386, 403),
               ("20,00", 498, 519), ("20,00", 552, 572)]),
        (525, [("Total HT", 442, 490), ("43,97 €", 541, 580)]),
        (540, [("Total TVA", 442, 490), ("8,79 €", 541, 580)]),
        (555, [("Total TTC", 442, 490), ("52,76 €", 541, 580)]),
    ])


def test_stacked_reference_column_keeps_customer_code_pack_and_freight_separate():
    source = order_page()
    result = order()
    result.ship_to.name = "NOVASANIT ANNEMASSE"
    result.commercial, result.logistics = enhance_commercial_terms(all_rows([source]), result.commercial, result.logistics)
    config = load_config()
    config["addresses"]["verification"]["enabled"] = False
    result = enhance_purchase_order_with_native_structure(result, [], [source], config)
    line, = result.lines
    assert line.supplier_material_number == line.material_number == line.article_number == "87168351520"
    assert line.customer_material_number == "90110971"
    assert line.material_reference_source_value == "87168351520"
    assert line.description == "TRANSMETTEUR DE PRESSION PDR"
    assert (line.quantity, line.uom, line.net_unit_price, line.line_total) == (1, "PCE", 23.97, 23.97)
    freight, = result.additional_charges
    assert (freight.charge_type, freight.code, freight.description, freight.amount) == (
        "shipping", "11240", "FRAIS PORT COMMANDE CHAUFFAGE", 20,
    )
    assert freight.parent_line_number is None
    assert (result.totals.subtotal, result.totals.total_before_tax, result.totals.total_gross) == (23.97, 43.97, 52.76)
    assert result.supplier.name == "BOSCH ELM LEBLANC"
    assert result.supplier.address.postal_code == "93711"
    assert result.supplier.contact.phone == "0 820 003000"
    assert result.supplier.contact.fax == "01 43 11 73 17"
    assert result.logistics.delivery_location is None


@pytest.mark.parametrize("reference_x", [62, 158])
def test_number_outside_the_reference_column_does_not_replace_the_article(reference_x):
    lines, _ = _extract_geometry_table_items_v46([order_page(reference_x)], load_config())
    line, = lines
    assert line.supplier_material_number == "90110971"
    assert line.customer_material_number is None
