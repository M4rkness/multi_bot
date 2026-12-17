"""Local checkpoint and Excel file for a completed MISP case export."""
import json
import os
import re
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path
from tempfile import mkstemp

from zu_cases import parse_sharing_group_id


CASE_HEADERS = (
    "ID",
    "Дата события",
    "Название/описание",
    "Payload type",
    "Сообщение Discussion ОЦИБ ТОО Inova Tech",
    "Дата публикации сообщения",
)
CASE_STATUS_HEADERS = (*CASE_HEADERS, "Статус")
CASE_SCOPE_LABELS = {"ca": "ЦА", "zu": "ЗУ"}
CASE_STATUS_OPTIONS = {
    "open": "Open",
    "closed": "Close",
    "ongoing": "Ongoing",
    "all": "Все",
}
CASE_STATUS_DESCRIPTIONS = {**CASE_STATUS_OPTIONS, "both": "Открытые и закрытые"}


@dataclass
class CaseExportSnapshot:
    key: str
    from_date: str
    to_date: str
    status: str
    sharing_group_id: str | None
    rows: list[list[str]]
    scope: str = "zu"
    source: str = "external"

    @classmethod
    def load(cls, path: Path, *, scope: str = "zu", source: str = "external") -> "CaseExportSnapshot":
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.pop("version") != 1:
                raise ValueError("unsupported version")
            snapshot = cls(**data)
            if (snapshot.scope != scope
                    or snapshot.source != source
                    or not re.fullmatch(r"[0-9a-f]{32}", snapshot.key)
                    or date.fromisoformat(snapshot.from_date) > date.fromisoformat(snapshot.to_date)
                    or snapshot.status not in CASE_STATUS_DESCRIPTIONS
                    or (snapshot.sharing_group_id is not None
                        and parse_sharing_group_id(snapshot.sharing_group_id) != snapshot.sharing_group_id)
                    or not isinstance(snapshot.rows, list)
                    or not all(isinstance(row, list) and len(row) == len(CASE_STATUS_HEADERS)
                               and all(isinstance(value, str) for value in row) for row in snapshot.rows)):
                raise ValueError("invalid fields")
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"Сохранённую выгрузку {CASE_SCOPE_LABELS[scope]} не удалось прочитать.") from exc
        return snapshot

    def save(self, path: Path) -> None:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        data = {"version": 1, **asdict(self)}
        if self.source == "external":
            data.pop("source")
        if self.scope == "zu":
            data.pop("scope")  # Keep the format of existing ZU snapshots.
        fd, temporary = mkstemp(prefix=f".{self.scope}-", suffix=".json", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump(data, file, ensure_ascii=False)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)

    def write_xlsx(self, path: Path) -> None:
        from openpyxl import Workbook
        from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
        from openpyxl.styles import Alignment, Font
        from openpyxl.utils import get_column_letter

        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = f"Кейсы {CASE_SCOPE_LABELS[self.scope]}"
        sheet.append(CASE_STATUS_HEADERS)
        for cell in sheet[1]:
            cell.font = Font(bold=True)
        for column, width in enumerate((14, 16, 45, 22, 65, 25, 14), start=1):
            sheet.column_dimensions[get_column_letter(column)].width = width
        for row_index, row in enumerate(self.rows, start=2):
            for column, value in enumerate(row, start=1):
                cell = sheet.cell(row_index, column, ILLEGAL_CHARACTERS_RE.sub("", value))
                cell.data_type = "s"
                if column in (3, 5):
                    cell.alignment = Alignment(vertical="top", wrap_text=True)
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions

        fd, temporary = mkstemp(prefix=f".{self.scope}-", suffix=".xlsx", dir=path.parent)
        os.close(fd)
        try:
            workbook.save(temporary)
            os.replace(temporary, path)
        finally:
            workbook.close()
            Path(temporary).unlink(missing_ok=True)


ZuExportSnapshot = CaseExportSnapshot
