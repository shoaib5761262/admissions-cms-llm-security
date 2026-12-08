"""Campus Management System prototype: online admissions for a women's university.

The package is organised by job:

    config      admission settings (programmes, seats, fees, merit weights)
    db          SQLite schema, connection helper and audit log
    admissions  applicants, applications and the application state machine
    documents   upload validation, storage and text extraction
    payments    fee vouchers, the signed payment callback and reconciliation
    merit       merit calculation, merit lists, offers and later rounds
    screening   the LLM document-screening agent and the policy layer around it
    synthetic   synthetic applicants, board records and certificates
    simulation  one full admission cycle, end to end
"""

__version__ = "1.0.0"
