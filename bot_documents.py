from pathlib import Path
import hashlib
import shutil
from uuid import uuid4

REPORT_EXTENSIONS = {'.xlsx', '.xls', '.csv', '.json'}
INSTRUCTION_EXTENSIONS = {'.md', '.docx', '.pdf', '.txt'}
FILE_EXTENSIONS = REPORT_EXTENSIONS | INSTRUCTION_EXTENSIONS


class DocumentLibrary:
    def __init__(self, base: Path):
        self.base = base
        self.folder = base / 'files'

    def migrate(self):
        """One-time copy of previously available documents; keep originals intact."""
        self.folder.mkdir(parents=True, exist_ok=True)
        marker = self.folder / '.migrated'
        if marker.exists():
            return
        candidates = list(self.base.glob('*.xlsx'))
        candidates += [p for p in self.base.iterdir() if p.suffix.casefold() in INSTRUCTION_EXTENSIONS]
        for name in ('reports', 'instructions'):
            old = self.base / name
            if old.is_dir():
                candidates.extend(old.iterdir())
        for source in candidates:
            if source.is_symlink() or not source.is_file() or source.suffix.casefold() not in FILE_EXTENSIONS:
                continue
            target = self.folder / source.name
            if target.exists():
                digest = hashlib.sha256(source.read_bytes()).hexdigest()
                if hashlib.sha256(target.read_bytes()).hexdigest() == digest:
                    continue
                target = self.folder / f'{source.stem}_{digest[:12]}{source.suffix}'
            if not target.exists():
                shutil.copy2(source, target)
        marker.touch()

    def _files(self):
        self.migrate()
        return sorted((p for p in self.folder.iterdir() if not p.is_symlink()
                       and p.is_file() and p.suffix.casefold() in FILE_EXTENSIONS),
                      key=lambda p: p.name.casefold())

    def file_id(self, path):
        return hashlib.sha256(path.name.encode('utf-8')).hexdigest()[:24]

    def menu(self, keyboard):
        return keyboard([
            [('Получить файл', 'docs:get')],
            [('Загрузить файл', 'docs:upload')],
            [('← Главное меню', 'menu:main')],
        ])

    def listing(self, keyboard):
        files = self._files()
        rows = [[(path.name[:45], f'docs:file:{self.file_id(path)}'),
                 ('🗑 Удалить', f'docs:delete:{self.file_id(path)}')] for path in files]
        rows.append([('← Документы', 'docs:menu')])
        return keyboard(rows), files

    def resolve(self, token):
        return next((path for path in self._files() if self.file_id(path) == token), None)

    def delete(self, token):
        """Remove a shared document from the list, retaining a recoverable copy."""
        path = self.resolve(token)
        if path is None:
            return None
        trash = self.folder / '.trash' / uuid4().hex
        trash.mkdir(parents=True, exist_ok=False)
        try:
            path.rename(trash / path.name)
        except FileNotFoundError:
            return None
        return path.name
