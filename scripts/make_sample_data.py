"""Generate dummy EDD inputs + reference data so the pipeline runs end-to-end.

Fictional entity (Green Leaf Wellness Ltd.) modelled on the real Acme Cannabis case:
a cannabis retailer with owners/officers, cannabis-supplier counterparties, retail
e-transfer customers, Province-of-BC debits, payroll. Thresholds come from the YAML.

    python make_sample_data.py
Creates:
    data/sample/EDD-GreenLeaf.docx
    data/sample/GreenLeaf-transactions.xlsx
    data/reference/health_canada.csv, bc_lcrb.csv, sanctions/ofac.csv
    data/sample/adverse_media/<party>.json   (one benign fixture)
"""
import csv
import json
import os
import random
from datetime import date, timedelta

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from openpyxl import Workbook

random.seed(7)
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # repo root (scripts/..)
S = os.path.join(ROOT, "data", "sample")
R = os.path.join(ROOT, "data", "reference")
for d in (S, os.path.join(S, "adverse_media"), R, os.path.join(R, "sanctions")):
    os.makedirs(d, exist_ok=True)

ENTITY = "Green Leaf Wellness Ltd."
CASE = "2048817"
PARTIES = [  # name, title, ownership
    ("Marcus Alan Reeve", "President", "50%"),
    ("Priya Nalini Devar", "Secretary", "50%"),
    ("Jordan Lee Whitfield", "Director of Ops", "N/A"),
    ("Helena Marie Vargas", "Signor", "N/A"),
    ("Thomas Earl Brinkman", "Signor", "N/A"),
]
CANNABIS_SUPPLIERS = ["Rosebud Productions Inc.", "Sweetgrass Cannabis Ltd.",
                      "Valens AgriTech", "Canopy Growth Corporation", "Pure Sunfarm Co",
                      "1235009 B.C. Ltd. d.b.a. FN Canna"]
RETAIL = ["Sean Curley", "Tyler Brimacombe", "Scott Parker", "Amelie Satsuki",
          "Timothy Green", "Rhys Peters", "Joshua Kahle", "Annie Woodhouse"]

# ---------- Word doc ----------
doc = Document()
doc.add_heading("Cannabis Business Enhanced Due Diligence", level=0)
p = doc.add_paragraph("Cannabis EDD Review"); p.alignment = WD_ALIGN_PARAGRAPH.RIGHT

doc.add_heading("KYC", level=1)
kv = doc.add_table(rows=0, cols=2); kv.style = "Table Grid"
for k, v in [("High Risk Case Number/Account Number", CASE),
             ("Customer Names", ENTITY),
             ("Occupation or Nature of Business", "Retail Cannabis Store"),
             ("Review Period", "6/4/2025 – 8/6/2026")]:
    c = kv.add_row().cells; c[0].text = k; c[1].text = v

doc.add_paragraph()
doc.add_paragraph("Direct Related Parties (Owners, Signatories, Directors, Officers)").bold = True
pt = doc.add_table(rows=1, cols=3); pt.style = "Table Grid"
for i, lbl in enumerate(["Name", "Title", "Ownership"]):
    pt.rows[0].cells[i].paragraphs[0].add_run(lbl).bold = True
for nm, ti, ow in PARTIES:
    c = pt.add_row().cells; c[0].text, c[1].text, c[2].text = nm, ti, ow

doc.add_heading("Please Check Applicable License(s)", level=2)
for label, checked in [("Business/Cannabis License (CRA)", True),
                       ("Articles of Incorporation", True),
                       ("Provincial Cannabis Retail License (BC LCRB)", True),
                       ("Micro-processing (Health Canada)", False)]:
    doc.add_paragraph(("☒ " if checked else "☐ ") + label)
doc.add_paragraph("Previous STR: No    Previous Cases: N/A")
doc.save(os.path.join(S, "EDD-GreenLeaf.docx"))

# ---------- transactions xlsx ----------
wb = Workbook()
HEADERS = ["Date", "Type", "Amount", "Direction", "Counterparty", "Description"]
start = date(2025, 6, 4)


def rows_for(account, n, kinds):
    rows = []
    for i in range(n):
        d = start + timedelta(days=random.randint(0, 420))
        ttype, direction, cps, lo, hi = random.choice(kinds)
        cp = random.choice(cps)
        amt = round(random.uniform(lo, hi), 2)
        amt = amt if direction == "C" else -amt
        rows.append([d.isoformat(), ttype, amt, direction, cp, f"{ttype} {cp}"])
    return rows


SPEC = {
    "CHQ-0": (260, [
        ("emtc", "C", RETAIL, 30, 250),                      # retail e-transfer credits
        ("paci", "C", ["MerchantPay Merchant Services", "Retail Innovation Labs Inc."], 500, 13000),
        ("emtd", "D", CANNABIS_SUPPLIERS, 1000, 12000),      # supplier e-transfers (some >$7k flag)
        ("padi", "D", ["PROVINCE OF BC"], 6000, 8000),       # cannabis purchases
        ("to", "D", ["Payroll", "Rosa Chow (rent)"], 1000, 30000),
        ("ub", "D", ["CRA Receiver General", "BC Hydro", "Fortis BC"], 200, 20000),
    ]),
    "PLAN24-0": (90, [
        ("ti", "C", ["Transfer in"], 66, 66),
        ("to", "D", ["Transfer out"], 5000, 20000),
        ("paci", "C", CANNABIS_SUPPLIERS, 2000, 10000),
    ]),
}
first = True
for acct, (n, kinds) in SPEC.items():
    ws = wb.active if first else wb.create_sheet()
    ws.title = acct; first = False
    ws.append(HEADERS)
    for r in rows_for(acct, n, kinds):
        ws.append(r)
# deliberate transactions, each triggers one of the configured rules (plus one that must NOT flag)
ws = wb["CHQ-0"]
deliberate = [
    ("2025-06-09", "da",   68950.00, "C", "Cash deposit (Brinks)"),    # June cash > $50k + over $10k
    ("2025-07-15", "wire", 45000.00, "D", "BlackForest Holdings Ltd"), # wire -> all wires flagged
    ("2025-08-02", "emtd", 11000.00, "D", "Sweetgrass Cannabis Ltd."), # big outgoing e-transfer
    ("2025-08-05", "emtc",  8500.00, "C", "Canopy Growth Corporation"),# big incoming e-transfer (>= $7k)
    ("2025-08-07", "paci", 12500.00, "C", "MerchantPay Merchant Services"),# > $10k but IGNORED (merchant)
]
for d, t, amt, dr, cp in deliberate:
    ws.append([d, t, amt, dr, cp, f"{t} {cp}"])
wb.save(os.path.join(S, "GreenLeaf-transactions.xlsx"))

# ---------- reference data ----------
with open(os.path.join(R, "health_canada.csv"), "w", newline="") as f:
    w = csv.writer(f)
    for nm in CANNABIS_SUPPLIERS:
        w.writerow([nm, "BC", "active"])
with open(os.path.join(R, "bc_lcrb.csv"), "w", newline="") as f:
    w = csv.DictWriter(f, fieldnames=["store_name", "licence", "status", "expiry"])
    w.writeheader()
    w.writerow({"store_name": ENTITY, "licence": "450271", "status": "active", "expiry": "2027-04-30"})
with open(os.path.join(R, "sanctions", "ofac.csv"), "w", newline="") as f:
    w = csv.writer(f)
    for nm in ["Ivan Petrov Sanctioned", "Global Terror Front Ltd"]:   # won't match our parties
        w.writerow([nm, "OFAC-SDN"])
# one benign adverse-media fixture so the agent has something to summarize
with open(os.path.join(S, "adverse_media", "Marcus_Alan_Reeve.json"), "w") as f:
    json.dump([{"title": "Local grower profiled", "url": "https://news.example/abc",
                "snippet": "Marcus Reeve opened a wellness store; no wrongdoing noted."}], f)

print("sample data written to", S, "and", R)
