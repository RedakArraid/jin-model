import fitz

from po_ocr.config import load_config
from po_ocr.models import Address
from po_ocr.pdf_native import normalize_native_page_rotation
from po_ocr.pipeline import PurchaseOrderOCR
from uda.business import enhance_purchase_order_with_native_structure
from uda.models import SourceRef, UniversalTable

from test_order_table_header_cells import order, page


def test_native_pipeline_uses_display_coordinates_for_rotated_text(tmp_path):
    path = tmp_path / "landscape.pdf"
    with fitz.open() as pdf:
        sheet = pdf.new_page(width=595, height=842)
        sheet.insert_text((60, 780), "BON DE COMMANDE No 1.4346", rotate=90)
        sheet.insert_text((95, 780), "Date de commande : 30.11.2026", rotate=90)
        sheet.insert_text((130, 780), "Date de livraison souhaitee : 15.04.2027", rotate=90)
        sheet.draw_line((155, 790), (155, 470))
        sheet.set_rotation(90)
        pdf.save(path)
    engine = PurchaseOrderOCR(overrides={"pdf": {"hybrid_native_ocr_enabled": False}})
    pages, _ = engine._local_pages(path, "pdf")
    result, = pages
    assert (result.rotation_applied, result.width, result.height) == (90, 842, 595)
    assert "Date de commande : 30.11.2026" in result.text
    assert "Date de livraison souhaitee : 15.04.2027" in result.text
    assert any(line["orientation"] == "horizontal" for line in result.vector_lines)


def test_page_rotation_that_would_turn_horizontal_text_sideways_is_not_baked_in():
    with fitz.open() as pdf:
        sheet = pdf.new_page()
        sheet.insert_text((50, 80), "BON DE COMMANDE No 1.4346")
        sheet.set_rotation(90)
        assert normalize_native_page_rotation(sheet) == 0
        assert sheet.rotation == 90


def test_supplier_stack_keeps_customer_codes_and_last_unpriced_article():
    headers = [
        "Réf.Fourn", "Désignation", "Code Article", "Cde Client",
        "Quantité cde.", "Quantité fac.", "Prix net", "Montant",
    ]
    products = UniversalTable(id="products", source=SourceRef(page=1), confidence=0.98, headers=headers, data=[
        headers,
        ["7733701565\n7733703987", "UE mono-split\nCLIMATE 3000i\nEco-contribution DEEE\n"
         "Module Wi-Fi\npour PAC air/air\nEco-contribution DEEE", "0240405\n0240476", "",
         "2 PI\n20 PI", "2 PI\n20 PI", "188.27\n7.69\n.14", "376.54\n15.38\n2.80"],
    ])
    summary = UniversalTable(id="summary", source=SourceRef(page=1), confidence=0.98, data=[
        ["Montant HT", "Eco-contribution DEEE", "TOTAL HT"],
        ["376.54", "18.18", "394.72 EUR"],
    ])
    source = page([
        (90, [("Date de commande : 30.11.2026", 308, 520)]),
        (130, [("E.L.M LEBLANC / BOSCH", 290, 420)]),
        (146, [("124-126, rue de Stalingrad", 290, 440)]),
        (162, [("Responsable : HERVE NOLLINGER", 20, 214), ("FR-93711", 290, 335), ("DRANCY CEDEX", 338, 429)]),
        (178, [("FRANCE", 290, 334)]),
        (194, [("Télécopie : 01 43 11 731 7", 290, 432)]),
    ])
    source.width = 842
    result = order()
    result.buyer.company_registration_number = "775 708 373 00011"
    result.buyer.vat_number = "FR71775708373"
    result.buyer.address = Address(line2="124-126, rue de Stalingrad", postal_code="93711")
    result.totals.total_vat = 775708373
    config = load_config()
    config["addresses"]["verification"]["enabled"] = False
    result = enhance_purchase_order_with_native_structure(result, [products, summary], [source], config)
    first, last = result.lines
    assert (first.supplier_material_number, first.customer_material_number, first.description) == (
        "7733701565", "0240405", "UE mono-split CLIMATE 3000i",
    )
    assert (last.supplier_material_number, last.customer_material_number, last.quantity) == (
        "7733703987", "0240476", 20,
    )
    assert last.net_unit_price is last.line_total is None
    assert [(fee.parent_material_number, fee.quantity, fee.amount) for fee in result.additional_charges] == [
        ("7733701565", 2, 15.38), ("7733703987", 20, 2.80),
    ]
    assert (result.totals.subtotal, result.totals.total_line_charges, result.totals.total_before_tax) == (
        376.54, 18.18, 394.72,
    )
    assert result.totals.total_vat is None
    assert result.supplier.name == "E.L.M LEBLANC / BOSCH"
    assert result.supplier.address.postal_code == "93711"
    assert result.buyer.address.postal_code is None
