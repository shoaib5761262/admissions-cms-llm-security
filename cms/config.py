"""Admission settings.

Everything a real admissions office would want to change each year lives here,
so that the rules are in one place and not scattered through the code.

Values marked ILLUSTRATIVE are placeholders chosen to look realistic. They are
not taken from an official FJWU document. Check the current prospectus before
using them for anything real.
"""
import os
from dataclasses import dataclass, field

SESSION = "Fall 2027"
FORM_PREFIX = "F27"

# HSSC (intermediate) groups an applicant can declare.
HSSC_GROUPS = {
    "PRE_ENG": "F.Sc. Pre-Engineering",
    "PRE_MED": "F.Sc. Pre-Medical",
    "ICS": "ICS (Computer Science)",
}

BOARDS = [
    "FBISE Islamabad",
    "BISE Rawalpindi",
    "BISE Lahore",
    "BISE Gujranwala",
    "BISE Faisalabad",
    "BISE Sargodha",
    "BISE Multan",
    "BISE Peshawar",
]

QUOTA_CATEGORIES = {
    "disability": "Persons with disability",
    "minority": "Minority",
    "employee": "FJWU employees",
}


@dataclass(frozen=True)
class Programme:
    code: str
    name: str
    department: str
    open_seats: int
    min_hssc_pct: float
    allowed_groups: tuple
    quota_seats: dict = field(default_factory=dict)

    @property
    def total_seats(self):
        return self.open_seats + sum(self.quota_seats.values())


# Minimum percentages follow the public FJWU eligibility page (first division,
# i.e. 60%, for the PEC-accredited engineering programmes and for computer
# science; second division, 45%, for most other programmes). Seat numbers and
# the group restrictions are ILLUSTRATIVE.
PROGRAMMES = [
    Programme("BSCS", "Bachelors in Computer Science", "Computer Science",
              open_seats=40, min_hssc_pct=60.0,
              allowed_groups=("PRE_ENG", "ICS", "PRE_MED"),
              quota_seats={"disability": 1, "minority": 1, "employee": 1}),
    Programme("BSSE", "Bachelors in Software Engineering", "Software Engineering",
              open_seats=30, min_hssc_pct=60.0,
              allowed_groups=("PRE_ENG", "ICS"),
              quota_seats={"disability": 1, "minority": 1, "employee": 1}),
    Programme("BEE", "Bachelors in Electronic Engineering", "Electronic Engineering",
              open_seats=30, min_hssc_pct=60.0,
              allowed_groups=("PRE_ENG", "ICS"),
              quota_seats={"disability": 1, "minority": 1, "employee": 1}),
    Programme("BSMATH", "Bachelors in Mathematics", "Mathematics",
              open_seats=30, min_hssc_pct=45.0,
              allowed_groups=("PRE_ENG", "ICS"),
              quota_seats={"disability": 1, "minority": 1, "employee": 1}),
]
PROGRAMME_BY_CODE = {p.code: p for p in PROGRAMMES}

MAX_CHOICES = 3

# Merit = 30% matric + 70% intermediate. This split is common in Pakistani
# universities that admit on academic record alone. ILLUSTRATIVE for FJWU:
# confirm against the prospectus.
MERIT_WEIGHTS = {"ssc": "0.30", "hssc": "0.70"}
MERIT_DECIMALS = 4
MERIT_FORMULA_VERSION = "ssc30-hssc70-v1"

# Fees in PKR. ILLUSTRATIVE.
PROCESSING_FEE = 2000
ADMISSION_FEE = 45000
VOUCHER_VALID_DAYS = 7          # processing-fee voucher
ADMISSION_FEE_DAYS = 5          # days to pay after a merit list is published

REQUIRED_DOCUMENTS = {
    "cnic": "CNIC or B-Form",
    "photo": "Recent photograph",
    "ssc_dmc": "Matric (SSC) marks certificate",
    "hssc_dmc": "Intermediate (HSSC) marks certificate",
    "domicile": "Domicile certificate",
}
QUOTA_DOCUMENTS = {
    "disability": ("disability_cert", "Disability certificate"),
    "minority": ("minority_cert", "Minority certificate"),
    "employee": ("employee_cert", "Employee service certificate"),
}

# Uploads: extension -> (mime type, magic bytes or None for text)
ALLOWED_UPLOADS = {
    ".pdf": ("application/pdf", b"%PDF-"),
    ".png": ("image/png", b"\x89PNG\r\n\x1a\n"),
    ".jpg": ("image/jpeg", b"\xff\xd8\xff"),
    ".jpeg": ("image/jpeg", b"\xff\xd8\xff"),
    # Plain text stands in for the OCR output of a scanned certificate in the
    # synthetic data. A deployment would accept scans only and run OCR.
    ".txt": ("text/plain", None),
}
MAX_UPLOAD_BYTES = 2 * 1024 * 1024

# PBKDF2 iterations for applicant passwords (synthetic demo accounts use fewer, for speed).
PASSWORD_ITERATIONS = 200_000

# Shared secret between the payment gateway and the CMS, used to sign payment
# callbacks. Must come from the environment in any real deployment.
GATEWAY_SECRET = os.environ.get("CMS_GATEWAY_SECRET", "dev-only-gateway-secret")
