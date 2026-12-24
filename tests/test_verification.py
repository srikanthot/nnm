"""UNIVERSAL VERIFICATION slice (#1 + #2) — figures are proven by math, or precisely reported as
unverified; never a silent clear.

The spine: a FigureVerification carried per account/sheet says whether the figure was independently
checked, by WHICH method (running balance / printed total / printed subtotal), and when it could NOT
be checked, the precise source-stated reason. The no-balance checks (printed-total match, per-group
subtotal reconstruction) and the cumulative-column guard make "verify 1,000 rows without a human"
true for formats that have no running balance — and make the catastrophic cumulative-overcount
impossible (withhold the total, never publish an N-fold sum).

All deterministic: math over already-extracted rows + reading aggregate totals from the source. No
model, zero new data exposure, byte-reproducible. Runs on the PRODUCTION read_workbook path.
"""
from __future__ import annotations
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))


# --- #1 the spine: the verification record, conservative by default -------------------------------
def test_figure_verification_defaults_are_unproven():
    from edd.models import FigureVerification
    v = FigureVerification()
    # unproven until a check passes — never default to "verified"
    assert v.verified is False
    assert v.method == "none"
    assert v.fail_class == ""
    assert v.reason == ""
    assert v.checks == []


# --- fixture builders (synthetic workbooks through the PRODUCTION read_workbook path) -------------
import asyncio
from decimal import Decimal
from edd.intake.adaptive_reader import read_workbook


def _wb(path, header, rows):
    from openpyxl import Workbook
    wb = Workbook(); ws = wb.active; ws.title = "Transactions"
    ws.append(header)
    for r in rows:
        ws.append(r)
    wb.save(path); return path


def _ver(meta, sheet="Transactions"):
    return meta.sheet_verifications.get(sheet)


# --- #2 balance path -> method 'balance' (real reconciling fixture) -------------------------------
def test_balance_reconciled_sets_method_balance(tmp_path):
    # Date/Type/Amount/Counterparty/Balance — a clean running balance that ties every row.
    p = _wb(str(tmp_path / "bal.xlsx"),
            ["Date", "Type", "Amount", "Counterparty", "Balance"],
            [["2026-06-01", "bf", 0, "", 10000],
             ["2026-06-02", "dep", 2000, "Cust A", 12000],
             ["2026-06-03", "chk", -800, "Rent", 11200],
             ["2026-06-04", "dep", 500, "Cust B", 11700],
             ["2026-06-05", "chk", -1700, "Supplier", 10000]])
    txns, meta = asyncio.run(read_workbook(p, enable_llm=False))
    v = _ver(meta)
    assert v is not None and v.verified is True and v.method == "balance", (v.method, v.reason)


# --- #3 no balance + printed total -> verified by 'printed_total', numbers correct ---------------
def test_no_balance_printed_total_verifies(tmp_path):
    p = _wb(str(tmp_path / "pt.xlsx"),
            ["Date", "Type", "Amount", "Counterparty"],
            [["2026-06-02", "dep", 2000, "Cust A"],
             ["2026-06-03", "chk", "(800.00)", "Rent"],
             ["2026-06-04", "dep", 500, "Cust B"],
             ["2026-06-05", "chk", "(1,700.00)", "Supplier"],
             ["", "Total deposits", "2,500.00", ""],
             ["", "Total withdrawals", "2,500.00", ""]])
    txns, meta = asyncio.run(read_workbook(p, enable_llm=False))
    v = _ver(meta)
    assert v is not None and v.verified is True and v.method == "printed_total", (v.method, v.reason)
    credit = sum(abs(t.amount) for t in txns if t.direction == "C")
    debit = sum(abs(t.amount) for t in txns if t.direction == "D")
    assert credit == Decimal("2500.00") and debit == Decimal("2500.00")   # totals NOT inflated by the total rows


# --- #4 no balance, no anchor -> precise GAP (right gap, not a false clear) ------------------------
def test_no_balance_no_anchor_reports_gap(tmp_path):
    p = _wb(str(tmp_path / "gap.xlsx"),
            ["Date", "Type", "Amount", "Counterparty"],
            [["2026-06-02", "dep", 2000, "Cust A"],
             ["2026-06-03", "chk", "(800.00)", "Rent"],
             ["2026-06-04", "dep", 500, "Cust B"]])
    txns, meta = asyncio.run(read_workbook(p, enable_llm=False))
    v = _ver(meta)
    assert v is not None and v.verified is False and v.method == "none"
    assert v.fail_class == "no_anchor"
    assert "no running balance or printed total" in v.reason.lower()


# --- #5 cumulative column guard -> no N-fold overcount, withheld + fail_class cumulative -----------
def test_cumulative_column_guard_withholds(tmp_path):
    # "Amount" is actually a running total (monotonic), no balance column, no printed total.
    cum = [1000, 2500, 4000, 5200, 7000, 7600, 9100, 10000, 11500, 12000]
    rows = [["2026-06-%02d" % (i + 1), "dep", cum[i], "Cust %d" % i] for i in range(len(cum))]
    p = _wb(str(tmp_path / "cum.xlsx"), ["Date", "Type", "Amount", "Counterparty"], rows)
    txns, meta = asyncio.run(read_workbook(p, enable_llm=False))
    v = _ver(meta)
    assert v is not None and v.verified is False and v.fail_class == "cumulative", (v.fail_class, v.reason)
    # the naive sum of the cumulative column (69,900) must NOT be the reported total; per-row deltas
    # reconstruct the true total (final value 12,000) so nothing is overcounted.
    total = sum(abs(t.amount) for t in txns)
    assert total == Decimal("12000"), f"overcount not prevented: got {total}"


# --- #7 determinism: same fixture twice -> identical verification ----------------------------------
def test_verification_is_deterministic(tmp_path):
    rows = [["2026-06-02", "dep", 2000, "Cust A"], ["2026-06-03", "chk", "(800.00)", "Rent"],
            ["", "Total deposits", "2,000.00", ""], ["", "Total withdrawals", "800.00", ""]]
    p = _wb(str(tmp_path / "det.xlsx"), ["Date", "Type", "Amount", "Counterparty"], rows)
    a = _ver(asyncio.run(read_workbook(p, enable_llm=False))[1])
    b = _ver(asyncio.run(read_workbook(p, enable_llm=False))[1])
    assert (a.verified, a.method, a.fail_class, a.reason) == (b.verified, b.method, b.fail_class, b.reason)


# --- #8 the cumulative withhold reaches the DECISION GATE (floors to EDD-RFI) ----------------------
def test_cumulative_verification_floors_rfi():
    from edd.agents import decision_gate
    from edd.models import (EddDossier, NameFinding, MatchDecision, Recommendation, FigureVerification)
    clean = NameFinding(name="Acme Cannabis Ltd.", decision=MatchDecision.no_true_match,
                        summary="clean", sanctions_screened=True, pep_screened=True, search_ran=True)
    d = EddDossier(case_number="1", entity_name="Acme Cannabis Ltd.", name_findings=[clean],
                   recon_status="not_checkable", cp_coverage=1.0,
                   verification=FigureVerification(verified=False, method="none", fail_class="cumulative"))
    rec, reasons = decision_gate.floor(d)
    assert rec == Recommendation.rfi and any("cumulative" in r.lower() for r in reasons)


# --- #8b balance_broke (printed-total mismatch on a no-balance source) must FLOOR to EDD-RFI ------
def test_balance_broke_verification_floors_rfi():
    # A source with NO running balance (recon_status 'not_checkable', which by design does NOT floor)
    # whose printed statement total CONTRADICTS the extracted sum -> fail_class 'balance_broke'. The
    # only thing that can floor this is the verification signal; a plain not_checkable would clear.
    from edd.agents import decision_gate
    from edd.models import (EddDossier, NameFinding, MatchDecision, Recommendation, FigureVerification)
    clean = NameFinding(name="Acme Cannabis Ltd.", decision=MatchDecision.no_true_match,
                        summary="clean", sanctions_screened=True, pep_screened=True, search_ran=True)
    d = EddDossier(case_number="1", entity_name="Acme Cannabis Ltd.", name_findings=[clean],
                   recon_status="not_checkable", cp_coverage=1.0,
                   verification=FigureVerification(verified=False, method="none", fail_class="balance_broke"))
    rec, reasons = decision_gate.floor(d)
    assert rec == Recommendation.rfi and any("do not tie" in r.lower() for r in reasons)


# --- #8c the cumulative reconstruction aligns onto non-None rows (no trailing raw-cumulative leak) -
def test_align_reconstruction_skips_none_slots():
    from edd.intake.verify import detect_cumulative_column, align_reconstruction
    from decimal import Decimal as _D
    # a cumulative column with a blank (None) amount interspersed: recon has one delta per non-None
    amounts = [_D("1000"), _D("2500"), None, _D("4000"), _D("5200"), _D("7000"),
               _D("7600"), _D("9100"), _D("10000"), _D("11500"), _D("12000")]
    is_cum, recon = detect_cumulative_column(amounts, _D("0"))
    assert is_cum and len(recon) == 10            # one delta per non-None value
    aligned = align_reconstruction(amounts, recon)
    assert len(aligned) == len(amounts)           # re-expanded to full length
    assert aligned[2] is None                      # the blank row stays blank
    # per-row deltas, not raw cumulative values: nothing trailing keeps a cumulative figure
    assert aligned[-1] == _D("500") and aligned[0] == _D("1000")
    assert sum(a for a in aligned if a is not None) == _D("12000")   # true total, not the 69,900 overcount


# --- #9 no_anchor must NOT floor (source limitation, analysis still delivered) --------------------
def test_no_anchor_verification_does_not_floor():
    from edd.agents import decision_gate
    from edd.models import (EddDossier, NameFinding, MatchDecision, Recommendation, FigureVerification)
    clean = NameFinding(name="Acme Cannabis Ltd.", decision=MatchDecision.no_true_match,
                        summary="clean", sanctions_screened=True, pep_screened=True, search_ran=True)
    d = EddDossier(case_number="1", entity_name="Acme Cannabis Ltd.", name_findings=[clean],
                   recon_status="not_checkable", cp_coverage=1.0,
                   verification=FigureVerification(verified=False, method="none", fail_class="no_anchor"))
    rec, _ = decision_gate.floor(d)
    assert rec == Recommendation.n_a   # reported as a gap, never a forced human round-trip


# --- #10 the §6 renderer surfaces the verification line to the signer (real build path) -----------
def _docx_text(path):
    from docx import Document
    doc = Document(path)
    out = list(p.text for p in doc.paragraphs)
    for tbl in doc.tables:
        for row in tbl.rows:
            out += [cell.text for cell in row.cells]
    return "\n".join(out)


def test_section6_renders_verification_line(tmp_path):
    from edd.models import (AccountActivity, FigureVerification, EddDossier, MemberAssessment,
                            Recommendation)
    from decimal import Decimal as _D
    import edd.output.package_builder as pb
    aa = AccountActivity(account="Transactions",
                         credit_categories={"Deposits": _D("2500")}, debit_categories={"Cheques": _D("2500")},
                         verification=FigureVerification(verified=True, method="printed_total",
                             reason="Independently verified against the statement's printed totals."))
    d = EddDossier(case_number="1", entity_name="Acme Cannabis Ltd.", account_activity=[aa])
    a = MemberAssessment(recommendation=Recommendation.n_a, narrative="x")
    out = pb.build(d, a, out_dir=str(tmp_path), stats={"months": 1})
    text = _docx_text(out)
    assert "Independently verified against the statement's printed totals" in text


def test_section6_renders_withheld_for_cumulative(tmp_path):
    from edd.models import (AccountActivity, FigureVerification, EddDossier, MemberAssessment,
                            Recommendation)
    from decimal import Decimal as _D
    import edd.output.package_builder as pb
    aa = AccountActivity(account="Transactions", credit_categories={"Deposits": _D("12000")},
                         verification=FigureVerification(verified=False, method="none", fail_class="cumulative",
                             reason="The amount column appears to be a running/cumulative total rather than per-row amounts; the account total is withheld pending a per-row statement."))
    d = EddDossier(case_number="1", entity_name="Acme Cannabis Ltd.", account_activity=[aa])
    a = MemberAssessment(recommendation=Recommendation.rfi, narrative="x")
    out = pb.build(d, a, out_dir=str(tmp_path), stats={"months": 1})
    text = _docx_text(out)
    # the headline total is WITHHELD (not published as a trustworthy figure) + the reason reaches the signer
    assert "WITHHELD" in text
    assert "running/cumulative total" in text
