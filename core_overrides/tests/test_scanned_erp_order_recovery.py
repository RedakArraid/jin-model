"""Regression guards for scanned ERP orders with stacked item rows and footers."""

from po_ocr.address_intelligence import parse_address
from po_ocr.address_roles import build_business_addresses, recover_explicit_role_blocks
from po_ocr.extract import extract_multiline_lines_from_pages
from po_ocr.models import Address, LineItem, Totals
from po_ocr.ocr import OCRCandidate, recover_low_confidence_dimensions
from PIL import Image
from uda.business import _reconcile_scanned_footer_arithmetic_v5205

from test_order_table_header_cells import order, page


def test_low_confidence_dimension_requires_two_agreeing_ocr_reads(monkeypatch):
    source = page([
        (180, [("15XZ1", 170, 200)]),
        (220, [("153221", 170, 200)]),
    ])
    source.source_type = "scan_ocr"
    for word in source.words:
        word.source = "ocr"
    source.words[0].confidence = .9
    source.words[1].confidence = .21
    image = Image.new("RGB", (595, 842), "white")

    def read(crop, page_number, cfg, psm, scale):
        token = source.words[0].model_copy(update={"text": "15X21", "confidence": .8})
        return OCRCandidate(text=token.text, words=[token], confidence=.8, psm=psm)

    monkeypatch.setattr("po_ocr.ocr._tesseract_single", read)
    recover_low_confidence_dimensions(source, image, {})
    assert source.words[1].text == "15X21"
    assert source.ocr_diagnostics["dimension_recovery"][0]["original"] == "153221"

    source.words[1].text = "153221"
    source.words[1].confidence = .21
    def disagree(crop, page_number, cfg, psm, scale):
        token = source.words[0].model_copy(update={"text": "15X21" if psm == 7 else "15X22", "confidence": .8})
        return OCRCandidate(text=token.text, words=[token], confidence=.8, psm=psm)

    monkeypatch.setattr("po_ocr.ocr._tesseract_single", disagree)
    recover_low_confidence_dimensions(source, image, {})
    assert source.words[1].text == "153221"


def test_ocr_letter_only_customer_code_keeps_paired_numeric_material_and_all_lines():
    source = page([
        (180, [("CODE", 15, 48), ("DESIGNATION", 100, 180),
               ("QUANTITE", 310, 360), ("PU", 385, 405), ("NET", 410, 440),
               ("Montant", 490, 535), ("HT", 540, 555)]),
        (190, [("N/REF : CDE AUTO DU 25/11/26", 65, 280)]),
        (210, [("OYFXWZ", 15, 55), ("87110041680", 64, 133)]),
        (223, [("ELM JOINT DE BRULEUR", 100, 260), ("1,000", 315, 348),
               ("18,81", 395, 425), ("18,81", 505, 540)]),
        (243, [("0ZF307", 15, 55), ("87145000550", 64, 133)]),
        (256, [("CTN SANITAIRE", 100, 235), ("1,000", 315, 348),
               ("14,97", 395, 425), ("14,97", 505, 540)]),
        (276, [("OYGCEE", 15, 55), ("87186649200", 64, 133)]),
        (289, [("ELM ELECTRODE W35 NY", 100, 260), ("1,000", 315, 348),
               ("51,30", 395, 425), ("51,30", 505, 540)]),
        (340, [("NET A PAYER", 430, 540)]),
    ])

    lines = extract_multiline_lines_from_pages([source])

    assert len(lines) == 3
    assert [line.material_number for line in lines] == [
        "87110041680", "87145000550", "87186649200",
    ]
    assert [line.customer_material_number for line in lines] == [
        "OYFXWZ", "0ZF307", "OYGCEE",
    ]
    assert [line.line_total for line in lines] == [18.81, 14.97, 51.30]


def test_ocr_letter_only_word_without_paired_material_is_not_an_item():
    source = page([
        (180, [("CODE", 15, 48), ("DESIGNATION", 100, 180),
               ("QUANTITE", 310, 360), ("PU", 385, 405),
               ("Montant", 490, 535)]),
        (190, [("N/REF : CDE AUTO DU 25/11/26", 65, 280)]),
        (210, [("NOTES", 15, 55), ("LIVRAISON", 90, 170)]),
        (230, [("0ZF307", 15, 55), ("87145000550", 64, 133)]),
        (243, [("CTN SANITAIRE", 100, 235), ("1,000", 315, 348),
               ("14,97", 395, 425), ("14,97", 505, 540)]),
    ])
    lines = extract_multiline_lines_from_pages([source])
    assert len(lines) == 1
    assert lines[0].description == "CTN SANITAIRE"


def test_scan_delivery_label_and_postal_ocr_are_recovered_without_changing_source():
    source = page([
        (210, [("Port avance", 20, 120), ("hdresse", 300, 340),
               ("de", 344, 357), ("livraison", 361, 420)]),
        (230, [("YONNELEC SERVICE ACHAT", 300, 485)]),
        (248, [("100 RUE BELLOCIER", 300, 450)]),
        (266, [("Z.I. DES SABLONS", 300, 450)]),
        (284, [("B9107SENS CEDEX", 300, 450)]),
        (340, [("CODE", 15, 48), ("DESIGNATION", 100, 180),
               ("QUANTITE", 310, 360), ("Montant HT", 490, 555)]),
    ])
    result = recover_explicit_role_blocks(order(), [source])
    parsed, confidence, warnings = parse_address(result.ship_to.address)

    assert result.ship_to.name == "YONNELEC SERVICE ACHAT"
    assert "B9107SENS CEDEX" in result.ship_to.address.raw_lines
    assert (parsed.postal_code, parsed.city, parsed.cedex) == ("89107", "SENS", True)
    assert parsed.address_complement is None
    assert confidence["postal_code"] < 0.9
    assert "postal_code_first_digit_ocr_recovered" in warnings
    ship_to = next(address for address in build_business_addresses(result, [source])
                   if address.role == "ship_to")
    assert ship_to.address_confidence < 0.9
    assert "100 RUE BELLOCIER" in ship_to.evidence.source_text
    isolated, _, _ = parse_address(Address(raw_lines=["B9107SENS CEDEX"]))
    assert isolated.postal_code is None


def test_scanned_footer_ttc_requires_complete_line_tax_arithmetic_and_eur():
    result = order()
    result.lines = [
        LineItem(material_number="87110041680", quantity=1, unit_price=18.81,
                 line_total=18.81),
        LineItem(material_number="87186649200", quantity=1, unit_price=772.68,
                 line_total=772.68),
    ]
    result.totals = Totals(total_vat=158.30)
    source = page([
        (790, [("Taux TVA", 160, 230), ("20,00", 240, 290),
               ("949,79", 530, 560), ("EUR", 565, 585)]),
        (806, [("MT TVA", 160, 220), ("158,30", 240, 290)]),
    ], number=2)
    source.source_type = "scan_ocr"

    _, recovered = _reconcile_scanned_footer_arithmetic_v5205(result, [source], {})

    assert recovered == 1
    assert (result.totals.total_net, result.totals.total_vat,
            result.totals.total_gross, result.totals.amount_due) == (
                791.49, 158.30, 949.79, 949.79,
            )
    result.totals = Totals(total_vat=158.30)
    next(word for word in source.words if word.text == "EUR").text = "XUR"
    _, recovered = _reconcile_scanned_footer_arithmetic_v5205(result, [source], {})
    assert recovered == 0
    next(word for word in source.words if word.text == "XUR").text = "EUR"
    next(word for word in source.words if word.text == "MT TVA").text = "Taux TVA"
    _, recovered = _reconcile_scanned_footer_arithmetic_v5205(result, [source], {})
    assert recovered == 0
