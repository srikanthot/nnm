"""Local end-to-end entry point (no install needed).

Setup (once):
    python -m venv .venv && .venv\\Scripts\\activate      # Windows  (.venv/bin/activate on mac/linux)
    pip install -r requirements.txt
    copy .env.example .env            # set AZURE_OPENAI_ENDPOINT + AZURE_OPENAI_API_KEY
    python fetch_reference.py         # download the screening/registry lists into data/reference/

Run — the easy way (drop your files in data/source/ and go):
    1. Put the EDD Word document (.docx) and the transactions (.xlsx) in  data/source/
    2. python run_local.py

Run — explicit paths:
    python run_local.py <word.docx> <transactions.xlsx> [out_dir]

This is a thin bootstrap: it puts src/ on the path and delegates to edd.cli.main(), so
`python run_local.py` and the installed `edd-run` console command share ONE code path.
"""
import os
import sys

if __name__ == "__main__":
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "src"))
    from edd.cli import main
    sys.exit(main())
