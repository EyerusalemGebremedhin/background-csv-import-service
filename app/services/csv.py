"""CSV parsing and structural validation for upload requests.

Only structure is validated here: the file must be non-empty, valid UTF-8,
contain the required columns, and every data row must have the same number of
fields as the header. Per-row business rules (for example an invalid email
value) are intentionally NOT checked here; they are recorded by the
background worker in a later phase.
"""

import csv
import hashlib
import io
from dataclasses import dataclass

REQUIRED_COLUMNS = ("external_id", "name", "email")


class CsvValidationError(Exception):
    """Raised when the CSV is structurally invalid (maps to HTTP 422)."""


@dataclass(frozen=True)
class ParsedCsv:
    sha256: str
    text: str
    total_rows: int


def parse_csv(content: bytes) -> ParsedCsv:
    sha256 = hashlib.sha256(content).hexdigest()

    if not content or not content.strip():
        raise CsvValidationError("CSV file is empty")

    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise CsvValidationError("CSV file is not valid UTF-8 text") from exc

    try:
        rows = list(csv.reader(io.StringIO(text)))
    except csv.Error as exc:
        raise CsvValidationError("CSV file is malformed") from exc

    if not rows:
        raise CsvValidationError("CSV file is empty")

    header = [cell.strip().lower() for cell in rows[0]]
    seen = set()
    dupes = []
    for col in header:
        if col in seen:
            dupes.append(col)
        seen.add(col)
    if dupes:
        raise CsvValidationError(
            "Duplicate column(s) in CSV header: " + ", ".join(sorted(set(dupes)))
        )
    missing = [col for col in REQUIRED_COLUMNS if col not in header]
    if missing:
        raise CsvValidationError("Missing required column(s): " + ", ".join(missing))

    data_rows = [row for row in rows[1:] if len(row) > 0]
    if not data_rows:
        raise CsvValidationError("CSV file contains no data rows")

    for row in data_rows:
        if len(row) != len(header):
            raise CsvValidationError(
                "Malformed CSV: a data row has "
                f"{len(row)} field(s) but the header has {len(header)}"
            )

    return ParsedCsv(sha256=sha256, text=text, total_rows=len(data_rows))
