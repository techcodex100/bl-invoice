from fastapi import FastAPI, File, UploadFile, Response, HTTPException
from io import BytesIO
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
import pdfplumber, re, textwrap, os
from datetime import datetime

app = FastAPI(title="BL → Invoice Generator (Notify Party fix + Country Origin auto)")

BG_IMAGE_PATH = "invoicebg.jpg"

# ---------- TEXT EXTRACTION ----------
def extract_text_from_pdf_bytes(pdf_bytes: bytes) -> str:
    with pdfplumber.open(BytesIO(pdf_bytes)) as pdf:
        return "\n".join([p.extract_text() or "" for p in pdf.pages])

# ---------- CLEAN FIELD ----------
def clean_field(value: str) -> str:
    value = re.sub(r"\s+", " ", value).strip()
    words = value.split()
    half = len(words) // 2
    if len(words) % 2 == 0 and " ".join(words[:half]).lower() == " ".join(words[half:]).lower():
        value = " ".join(words[:half]).upper()
    return value

# ---------- COUNTRY DETECTION FROM EXPORTER (regex-based) ----------
def guess_country_from_exporter(exporter_text: str) -> str:
    if not exporter_text:
        return ""
    match = re.search(
        r"\b(INDIA|UAE|UNITED ARAB EMIRATES|CHINA|SINGAPORE|VIETNAM|BANGLADESH|THAILAND|MALAYSIA|PAKISTAN|SRI LANKA|INDONESIA|USA|UNITED STATES|GERMANY|ITALY|FRANCE|JAPAN|KOREA)\b",
        exporter_text,
        re.IGNORECASE
    )
    return match.group(1).upper() if match else ""

# ---------- DATA EXTRACTION ----------
def extract_bl_to_data(pdf_bytes: bytes) -> dict:
    text = extract_text_from_pdf_bytes(pdf_bytes)
    text = re.sub(r"\s{2,}", " ", text).replace("\n ", "\n")

    container_seal_pattern = r'\b[A-Z]{4}\d{7} / \d{6}\b'
    containers_and_seals = re.findall(container_seal_pattern, text)

    label_pattern = r'(\d{2} X 20[’\'] FCL)\s*\nContainer & Seal nos\.:'  
    label_match = re.search(label_pattern, text)
    containers_and_seals_label = label_match.group(1) if label_match else None

    exporter_match = re.search(r"SHIPPER[:\-]?\s*(.*?)CONSIGNEE[:\-]", text, re.DOTALL | re.IGNORECASE)
    exporter = exporter_match.group(1).strip() if exporter_match else ""    

    consignee = re.search(r"CONSIGNEE[:\-]?\s*(.*?)NOTIFY PARTY[:\-]", text, re.DOTALL | re.IGNORECASE)
    consignee = consignee.group(1).strip() if consignee else ""

    # --- notify party fix ---
    notify_party_match = re.search(
        r"NOTIFY PARTY[:\-]?\s*(.*?)(?:PLACE OF ACCEPTANCE|PORT OF LOADING|VESSEL|$)",
        text, re.DOTALL | re.IGNORECASE)
    if notify_party_match:
        notify_party = notify_party_match.group(1)
        notify_party = re.sub(r"B[\/ ]?L\s*NO\.?.*?(?=\n|$)", "", notify_party, flags=re.IGNORECASE)
        notify_party = clean_field(notify_party)
    else:
        notify_party = ""

    terms_payment = re.search(r"TERMS OF PAYMENT[:\-]?\s*(.*?)(?:\n|$)", text, re.IGNORECASE)
    terms_payment = clean_field(terms_payment.group(1)) if terms_payment else ""

    pre_carriage = re.search(r"PRE-?CARRIAGE BY[:\s]*([^\n]+)", text, re.IGNORECASE)
    pre_carriage = clean_field(pre_carriage.group(1)) if pre_carriage else ""

    vessel_voyage = re.search(r"VESSEL\/VOYAGE[:\s]*([^\n]+)", text, re.IGNORECASE)
    vessel_voyage = clean_field(vessel_voyage.group(1)) if vessel_voyage else ""

    port_loading = re.search(r"PORT OF LOADING[:\s]*([^\n]+)", text, re.IGNORECASE)
    port_loading = clean_field(port_loading.group(1)) if port_loading else ""

    final_destination = re.search(r"(?:FINAL DESTINATION|PLACE OF DELIVERY)[:\s]*([^\n]+)",
                                  text, re.IGNORECASE)
    final_destination = clean_field(final_destination.group(1)) if final_destination else ""

    port_discharge = final_destination
    place_of_acceptance = port_loading

    # containers
    container_block = re.search(r"(?:Container|Marks).*?(?=HS CODE|DESCRIPTION|$)", text,
                                re.DOTALL | re.IGNORECASE)
    container_lines = []
    if container_block:
        lines = [l.strip() for l in container_block.group(0).split("\n") if l.strip()]
        for l in lines:
            if re.search(r"[A-Z]{4}\d{7}", l):
                seal = re.search(r"\b\d{4,}\b", l)
                seal_no = seal.group(0) if seal else "-"
                container_lines.append(f"{l} | Seal: {seal_no}")
    container_text = " || ".join(container_lines[:6])

    packed = ""
    if containers_and_seals:
        first_container = containers_and_seals[0]
        start_index = text.find(first_container) + len(first_container)
        gross_match = re.search(r'GROSS:', text[start_index:])
        if gross_match:
            raw_text = text[start_index:start_index + gross_match.start()].strip()
            desc_match = re.search(r'[A-Z][A-Za-z0-9\s\-]*NET WEIGHT', raw_text, re.IGNORECASE)
            if desc_match:
                packed = desc_match.group(0)

    hs_code = re.search(r"HS CODE[:\s]*([0-9A-Za-z]+)", text)
    hs_code = hs_code.group(1) if hs_code else ""

    total_net = re.search(r"TOTAL NET WEIGHT[:\s]*([0-9\.,]+\s*\w+)", text, re.IGNORECASE)
    total_net = total_net.group(1) if total_net else ""

    total_gross = re.search(r"TOTAL GROSS WEIGHT[:\s]*([0-9\.,]+\s*\w+)", text, re.IGNORECASE)
    total_gross = total_gross.group(1) if total_gross else ""

    bl_no = re.search(r"B\/L\s*NO\.?:\s*([A-Z0-9\-/]+)", text)
    bl_no = bl_no.group(1) if bl_no else ""

    po_no = re.search(r"PO[-\s]?(\d+)", text)
    po_no = f"PO-{po_no.group(1)}" if po_no else ""

    # Country origin - from exporter text
    country_origin_match = re.search(r"COUNTRY OF ORIGIN[:\s]*([A-Za-z ]+)", text, re.IGNORECASE)
    country_origin = clean_field(country_origin_match.group(1)) if country_origin_match else ""
    if not country_origin:
        country_origin = guess_country_from_exporter(exporter)

    country_final_dest_match = re.search(r"COUNTRY OF FINAL DESTINATION[:\s]*([A-Za-z ]+)", text, re.IGNORECASE)
    country_final_dest = clean_field(country_final_dest_match.group(1)) if country_final_dest_match else final_destination

    return {
        "exporter": exporter,
        "consignee": consignee,
        "notify_party": notify_party,
        "pre_carriage": pre_carriage,
        "place_of_acceptance": place_of_acceptance,
        "vessel_voyage": vessel_voyage,
        "port_loading": port_loading,
        "port_discharge": port_discharge,
        "final_destination": final_destination,
        "country_origin": country_origin,
        "country_final_dest": country_final_dest,
        "container_seal": container_text,
        "hs_code": hs_code,
        "packed": packed,
        "total_net": total_net,
        "total_gross": total_gross,
        "bl_no": bl_no,
        "po_no": po_no,
        "terms_payment": terms_payment,
        "invoice_date": datetime.now().strftime("%d-%m-%Y"),
        'containers_and_seals': containers_and_seals,
        'containers_and_seals_label': containers_and_seals_label
    }

# ---------- TEXT WRAP ----------
def draw_wrapped(c, x, y, w, text, font="Helvetica", size=8):
    lines = textwrap.wrap(text or "", width=int(w / (size * 0.6)))
    c.setFont(font, size)
    for i, line in enumerate(lines):
        c.drawString(x, y - i * (size + 2), line)

# ---------- PDF GENERATION ----------
def generate_invoice(data: dict) -> bytes:
    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    width, height = A4

    if os.path.exists(BG_IMAGE_PATH):
        c.drawImage(ImageReader(BG_IMAGE_PATH), 0, 0, width=width, height=height)

    y_left = height - 120
    c.setFont("Helvetica-Bold", 10)
    c.drawString(40, y_left, "Exporter:")
    draw_wrapped(c, 40, y_left - 15, 250, data["exporter"])

    y_left -= 90
    c.setFont("Helvetica-Bold", 10)
    c.drawString(40, y_left, "Consignee:")
    draw_wrapped(c, 40, y_left - 15, 250, data["consignee"])

    # right side layout
    c.setFont("Helvetica-Bold", 9)
    c.drawRightString(width - 200, height - 120, "Invoice No. & Date:")
    c.setFont("Helvetica", 8)
    draw_wrapped(c, width - 170, height - 120, 200, f"{data['bl_no']} | {data['invoice_date']}")

    c.setFont("Helvetica-Bold", 9)
    c.drawRightString(width - 200, height - 160, "Buyer's Order No.:")
    c.setFont("Helvetica", 8)
    draw_wrapped(c, width - 170, height - 160, 200, data['po_no'])

    # ✅ Notify Party aligned just below header area
    c.setFont("Helvetica-Bold", 9)
    c.drawRightString(width - 225, height - 200, "Notify Party:")
    c.setFont("Helvetica", 7)
    draw_wrapped(c, width - 230, height - 200, 200, data['notify_party'])

    c.setFont("Helvetica-Bold", 9)
    c.drawRightString(width - 200, height - 260, "Country of Origin:")
    c.setFont("Helvetica", 8)
    draw_wrapped(c, width - 170, height - 260, 200, data['country_origin'])

    c.setFont("Helvetica-Bold", 9)
    c.drawRightString(width - 150, height - 280, "Country of Final Destination:")
    c.setFont("Helvetica", 8)
    draw_wrapped(c, width - 120, height - 280, 200, data['country_final_dest'])

    c.setFont("Helvetica-Bold", 9)
    c.drawRightString(width - 200, height - 310, "Terms of Payment:")
    c.setFont("Helvetica", 8)
    draw_wrapped(c, width - 170, height - 310, 200, data['terms_payment'])

    # transport section
    y_transport = y_left - 40
    c.setFont("Helvetica-Bold", 9)
    c.drawString(40, y_left - 75, "Pre-Carriage By:")
    c.setFont("Helvetica", 8)
    c.drawString(40, y_left - 85, data["pre_carriage"])

    c.setFont("Helvetica-Bold", 9)
    c.drawString(170, y_left - 75, "Place of Acceptance:")
    c.setFont("Helvetica", 8)
    c.drawString(170, y_left - 85, data["place_of_acceptance"])

    c.setFont("Helvetica-Bold", 9)
    c.drawString(40, y_left - 105, "Vessel/Voyage:")
    c.setFont("Helvetica", 8)
    c.drawString(40, y_left - 115, data["vessel_voyage"])

    c.setFont("Helvetica-Bold", 9)
    c.drawString(170, y_left - 105, "Port of Loading:")
    c.setFont("Helvetica", 8)
    c.drawString(170, y_left - 115, data["port_loading"])

    c.setFont("Helvetica-Bold", 9)
    c.drawString(40, y_left - 135, "Port of Discharge:")
    c.setFont("Helvetica", 8)
    c.drawString(40, y_left - 145, data["port_discharge"])

    c.setFont("Helvetica-Bold", 9)
    c.drawString(170, y_left - 135, "Final Destination:")
    c.setFont("Helvetica", 8)
    c.drawString(170, y_left - 145, data["final_destination"])

    # goods section
    y_goods = y_transport - 150
    c.setFont("Helvetica-Bold", 9)
    c.drawString(40, y_goods, "Sr No.")
    c.drawString(200, y_goods, "Description of Goods")
    c.drawString(360, y_goods, "No. of Units")
    c.drawString(440, y_goods, "Rate")
    c.drawString(505, y_goods, "Amount (USD)")

    c.setFont("Helvetica-Bold", 8)
    c.drawString(35, y_goods - 30, data['containers_and_seals_label'] or "")
    c.setFont("Helvetica-Bold", 9)
    c.drawString(35, y_goods - 40, "Container & Seal nos.:")

    y_goods -= 60
    c.setFont("Helvetica", 8)
    for i, line in enumerate(data['containers_and_seals'][:6]):
        draw_wrapped(c, 35, y_goods - i * 15, 500, line)

    packed = data['packed']   
    hs_code = data['hs_code']
    total_net = data['total_net']
    total_gross = data['total_gross']

    x = 150
    start_y = y_goods - (15 + 10)
    line_height = 15

    c.drawString(x, start_y, f"{packed}")
    c.drawString(x, start_y - line_height, f"HS CODE: {hs_code}")
    c.drawString(x, start_y - 2*line_height, f"NET: {total_net}")
    c.drawString(x, start_y - 3*line_height, f"GROSS: {total_gross}")

    # declaration
    y_decl = 70
    c.setFont("Helvetica-Bold", 9)
    c.drawString(40, y_decl, "Declaration:")
    c.setFont("Helvetica", 8)
    draw_wrapped(c, 40, y_decl - 15, 450,
                 "We declare that the above information is true and correct to the best of our knowledge.")

    c.setFont("Helvetica", 8)
    c.drawRightString(width - 60, y_decl, "For CODEX AUTOMATION KEY")
    c.line(width - 150, y_decl - 75, width - 40, y_decl - 75)
    c.drawRightString(width - 40, y_decl - 90, "Authorised Signatory")

    c.save()
    buf.seek(0)
    return buf.read()

# ---------- API ----------
@app.post("/generate-invoice/")
async def generate_invoice_from_pdf(file: UploadFile = File(...)):
    if not file.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files allowed")

    pdf_bytes = await file.read()
    data = extract_bl_to_data(pdf_bytes)
    pdf_bytes = generate_invoice(data)

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": "attachment; filename=invoice_final.pdf"}
    )
