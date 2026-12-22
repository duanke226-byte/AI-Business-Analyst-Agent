"""Public synthetic workbook for both automated and manual Stage 2 acceptance."""
from openpyxl import Workbook


def golden_workbook():
    book = Workbook()
    detail = book.active
    detail.title = "Raw_Data"
    detail.append(["Channel", "Spend", "IMP", "Click", "Date"])
    detail.append(["A", 100, 10000, 100, "2026-01-01"])
    detail.append(["B", 300, 15000, 200, "2026-01-01"])
    summary = book.create_sheet("Summary")
    summary.append(["Channel", "Reported CPM", "Date"])
    for channel, reported in [("A", 10), ("B", 21), ("Total", 15)]:
        summary.append([channel, reported, "2026-01-01"])
    checks = book.create_sheet("Exceptions")
    checks.append(["Channel", "SPD", "spd'000", "IMP", "Date"])
    checks.append(["missing", 200, .2, None, "2026-01-01"])
    checks.append(["zero", 100, .1, 0, "2026-01-01"])
    return book


if __name__ == "__main__":
    import sys
    golden_workbook().save(sys.argv[1])
