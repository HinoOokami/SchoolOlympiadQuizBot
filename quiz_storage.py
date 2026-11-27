"""SQLite storage and validated, failure-safe import of quiz packages."""

from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import logging
from pathlib import Path, PurePosixPath
import shutil
import sqlite3
import stat
import tempfile
from uuid import uuid4
import zipfile

import openpyxl

logger = logging.getLogger(__name__)
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_EXPANDED_BYTES = 100 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 2000
MAX_ROWS = 10000
MAX_COLUMNS = 32
IMAGE_SUFFIXES = {'.png', '.jpg', '.jpeg'}


class ImportValidationError(ValueError):
    """The package is invalid; existing quiz data must remain intact."""


@dataclass(frozen=True)
class ImportResult:
    exercises: int
    years: int
    topics: int


def relative_path(value):
    """Accept portable relative paths, rejecting traversal and Windows devices."""
    text = str(value).replace('\\', '/')
    parts = text.split('/')
    devices = {'CON', 'PRN', 'AUX', 'NUL'} | {
        f'{prefix}{n}' for prefix in ('COM', 'LPT') for n in range(1, 10)
    }
    if (not text or any(p in ('', '.', '..') for p in parts)
            or any(any(ord(c) < 32 or c in ':*?"<>|' for c in p)
                   or p.endswith((' ', '.')) or p.split('.')[0].upper() in devices
                   for p in parts)):
        raise ImportValidationError('Недопустимый путь к файлу в архиве или таблице.')
    return Path(*PurePosixPath(text).parts)


def confined_file(root, name):
    root = Path(root).resolve()
    path = (root / relative_path(name)).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise ImportValidationError(f'Файл не найден или находится вне папки: {name}')
    return path


def validate_zip(archive):
    entries = archive.infolist()
    if len(entries) > MAX_ARCHIVE_ENTRIES:
        raise ImportValidationError('В архиве слишком много файлов.')
    if sum(info.file_size for info in entries) > MAX_EXPANDED_BYTES:
        raise ImportValidationError('Распакованный архив превышает 100 МиБ.')
    names = set()
    for info in entries:
        path = relative_path(info.filename.rstrip('/'))
        key = path.as_posix().casefold()
        if key in names:
            raise ImportValidationError('В архиве есть повторяющиеся имена файлов.')
        names.add(key)
        mode = info.external_attr >> 16
        if stat.S_ISLNK(mode) or (stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR)):
            raise ImportValidationError('В архиве разрешены только обычные файлы и папки.')
        if info.flag_bits & 1:
            raise ImportValidationError('Архивы с паролем не поддерживаются.')
    return entries


class QuizStorage:
    def __init__(self, db_path='quiz_bot.db', image_dir='images'):
        self.db_path = str(db_path)
        self.image_dir = Path(image_dir)
        self.image_dir.mkdir(parents=True, exist_ok=True)
        self.init_database()

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys = ON')
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def init_database(self):
        with self.connect() as conn:
            conn.executescript('''
                CREATE TABLE IF NOT EXISTS years (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, year INTEGER UNIQUE);
                CREATE TABLE IF NOT EXISTS topics (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE);
                CREATE TABLE IF NOT EXISTS olympiads (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    year_id INTEGER REFERENCES years(id) ON DELETE CASCADE,
                    excercise INTEGER, task TEXT, task_picture TEXT,
                    hint TEXT, hint_picture TEXT, answer TEXT, answer_picture TEXT,
                    UNIQUE(year_id, excercise));
                CREATE TABLE IF NOT EXISTS olympiad_topics (
                    olympiad_id INTEGER REFERENCES olympiads(id) ON DELETE CASCADE,
                    topic_id INTEGER REFERENCES topics(id) ON DELETE CASCADE,
                    UNIQUE(olympiad_id, topic_id));
                CREATE INDEX IF NOT EXISTS idx_olympiad_topics_topic ON olympiad_topics(topic_id);
                CREATE INDEX IF NOT EXISTS idx_olympiad_topics_olympiad ON olympiad_topics(olympiad_id);
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY, first_name TEXT, username TEXT);
            ''')
            # Repair dangling junction rows left by the previous implementation.
            conn.execute('''DELETE FROM olympiad_topics
                WHERE NOT EXISTS (SELECT 1 FROM olympiads WHERE id = olympiad_id)
                   OR NOT EXISTS (SELECT 1 FROM topics WHERE id = topic_id)''')

    def save_user_to_db(self, user):
        with self.connect() as conn:
            conn.execute('''INSERT INTO users(id, first_name, username) VALUES (?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET first_name=excluded.first_name,
                username=excluded.username''', (user.id, user.first_name, user.username))

    @staticmethod
    def clean_value(value):
        return '' if value is None else str(value).strip()

    @staticmethod
    def positive_integer(value, label, row_num):
        try:
            number = Decimal(str(value))
            if (isinstance(value, bool) or not number.is_finite()
                    or number != number.to_integral_value() or not 0 < number <= 2147483647):
                raise ValueError()
            return int(number)
        except (InvalidOperation, ValueError):
            raise ImportValidationError(f'Строка {row_num}: {label} должен быть положительным целым числом.') from None

    def _read_excel(self, excel_path, image_dir):
        if Path(excel_path).suffix.lower() != '.xlsx':
            raise ImportValidationError('Поддерживается только Excel .xlsx; сохраните .xls в новом формате.')
        # XLSX is itself a ZIP: enforce limits before openpyxl expands its XML.
        with zipfile.ZipFile(excel_path) as archive:
            validate_zip(archive)
        # Own the input stream explicitly: openpyxl's lazy row iterator can keep
        # a ZipExtFile open after early validation failure on Windows.
        source = Path(excel_path).open('rb')
        try:
            workbook = openpyxl.load_workbook(source, read_only=True, data_only=False)
        except BaseException:
            source.close()
            raise
        rows = None
        try:
            sheet = workbook.active
            if sheet is None:
                raise ImportValidationError('В книге нет активного листа.')
            # Worksheet dimensions are optional and may be wrong. Stream actual
            # rows instead of silently truncating a replacement to the metadata.
            sheet.reset_dimensions()
            rows = sheet.iter_rows()
            headers = [self.clean_value(c.value) for c in next(rows, ())]
            if len(headers) > MAX_COLUMNS:
                raise ImportValidationError('Лимит таблицы: 32 столбца.')
            headers = ['Exercise' if name == 'Excercise' else name for name in headers]
            if any(name and headers.count(name) > 1 for name in headers):
                raise ImportValidationError('В таблице есть повторяющиеся заголовки.')
            required = ['Year', 'Exercise', 'Topic', 'Task', 'Hint', 'Answer']
            missing = [name for name in required if name not in headers]
            if missing:
                raise ImportValidationError('Нет столбцов: ' + ', '.join(missing))
            idx = {name: i for i, name in enumerate(headers) if name}
            records, seen = [], set()
            for row_num, cells in enumerate(rows, 2):
                if row_num > MAX_ROWS + 1:
                    raise ImportValidationError('В таблице более 10000 строк данных.')
                if len(cells) > MAX_COLUMNS:
                    raise ImportValidationError(f'Строка {row_num}: более 32 столбцов.')
                if not any(self.clean_value(c.value) for c in cells):
                    continue
                if any(c.data_type == 'f' for c in cells):
                    raise ImportValidationError(f'Строка {row_num}: замените формулы готовыми значениями.')
                values = {name: cells[i].value if i < len(cells) else None for name, i in idx.items()}
                year = self.positive_integer(values['Year'], 'Year', row_num)
                exercise = self.positive_integer(values['Exercise'], 'Exercise', row_num)
                if (year, exercise) in seen:
                    raise ImportValidationError(f'Строка {row_num}: повтор года и номера задания.')
                seen.add((year, exercise))
                topics = list(dict.fromkeys(t.strip() for t in self.clean_value(values['Topic']).split(',') if t.strip()))
                if not topics:
                    raise ImportValidationError(f'Строка {row_num}: не указана тема.')
                record = {'year': year, 'exercise': exercise, 'topics': topics}
                for part in ('Task', 'Hint', 'Answer'):
                    text = self.clean_value(values[part])
                    picture = self.clean_value(values.get(part + '_picture'))
                    if not text and not picture:
                        raise ImportValidationError(f'Строка {row_num}: заполните {part} или {part}_picture.')
                    picture_path = None
                    if picture:
                        picture_path = confined_file(image_dir, picture)
                        if picture_path.suffix.lower() not in IMAGE_SUFFIXES:
                            raise ImportValidationError(f'Строка {row_num}: изображение должно быть PNG или JPEG.')
                        if picture_path.stat().st_size > 10 * 1024 * 1024:
                            raise ImportValidationError(f'Строка {row_num}: изображение превышает 10 МиБ.')
                        with picture_path.open('rb') as image:
                            signature = image.read(32)
                        is_png = picture_path.suffix.lower() == '.png'
                        if (len(signature) < 20 or (is_png and not signature.startswith(b'\x89PNG\r\n\x1a\n'))
                                or (not is_png and not signature.startswith(b'\xff\xd8\xff'))):
                            raise ImportValidationError(f'Строка {row_num}: файл не похож на корректное PNG/JPEG.')
                    record[part.lower()] = text
                    record[part.lower() + '_picture'] = picture_path
                records.append(record)
            if not records:
                raise ImportValidationError('В таблице нет заданий. Существующие данные сохранены.')
            return records
        finally:
            if rows is not None:
                rows.close()
            workbook.close()
            source.close()

    def parse_excel_and_images(self, excel_path, image_dir, replace=True):
        records = self._read_excel(excel_path, image_dir)
        created, pictures = [], {}
        try:
            # Unique immutable names ensure failed imports never overwrite live files.
            for record in records:
                for key in ('task_picture', 'hint_picture', 'answer_picture'):
                    source = record[key]
                    if source is not None and source not in pictures:
                        name = f'{uuid4().hex}{source.suffix.lower()}'
                        destination = self.image_dir / name
                        with destination.open('xb') as output:
                            created.append(destination)
                            with source.open('rb') as image:
                                shutil.copyfileobj(image, output)
                        pictures[source] = name
                    record[key] = pictures.get(source)
            with self.connect() as conn:
                if replace:
                    conn.execute('DELETE FROM olympiad_topics')
                    conn.execute('DELETE FROM olympiads')
                    conn.execute('DELETE FROM topics')
                    conn.execute('DELETE FROM years')
                for record in records:
                    conn.execute('INSERT OR IGNORE INTO years(year) VALUES (?)', (record['year'],))
                    year_id = conn.execute('SELECT id FROM years WHERE year=?', (record['year'],)).fetchone()[0]
                    conn.execute('''INSERT INTO olympiads
                        (year_id, excercise, task, task_picture, hint, hint_picture, answer, answer_picture)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(year_id, excercise) DO UPDATE SET
                        task=excluded.task, task_picture=excluded.task_picture,
                        hint=excluded.hint, hint_picture=excluded.hint_picture,
                        answer=excluded.answer, answer_picture=excluded.answer_picture''',
                        (year_id, record['exercise'], *(record[key] for key in
                         ('task', 'task_picture', 'hint', 'hint_picture', 'answer', 'answer_picture'))))
                    task_id = conn.execute('SELECT id FROM olympiads WHERE year_id=? AND excercise=?',
                                           (year_id, record['exercise'])).fetchone()[0]
                    conn.execute('DELETE FROM olympiad_topics WHERE olympiad_id=?', (task_id,))
                    for topic in record['topics']:
                        conn.execute('INSERT OR IGNORE INTO topics(name) VALUES (?)', (topic,))
                        topic_id = conn.execute('SELECT id FROM topics WHERE name=?', (topic,)).fetchone()[0]
                        conn.execute('INSERT INTO olympiad_topics VALUES (?, ?)', (task_id, topic_id))
                conn.execute('DELETE FROM topics WHERE id NOT IN (SELECT topic_id FROM olympiad_topics)')
        except BaseException:
            for path in created:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    logger.warning('Could not remove uncommitted image %s', path.name)
            raise
        self.cleanup_images()
        return ImportResult(len(records), len({r['year'] for r in records}),
                            len({t for r in records for t in r['topics']}))

    def import_archive(self, zip_path, replace=True):
        if Path(zip_path).stat().st_size > MAX_UPLOAD_BYTES:
            raise ImportValidationError('ZIP превышает 20 МиБ.')
        with tempfile.TemporaryDirectory(prefix='quiz-import-') as directory:
            root = Path(directory)
            with zipfile.ZipFile(zip_path) as archive:
                entries = validate_zip(archive)
                for info in entries:
                    if info.is_dir():
                        continue
                    destination = root / relative_path(info.filename)
                    if destination.suffix.lower() not in IMAGE_SUFFIXES | {'.xlsx'}:
                        continue
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(info) as source, destination.open('xb') as output:
                        shutil.copyfileobj(source, output)
            excel_files = [p for p in root.rglob('*') if p.is_file() and p.suffix.lower() == '.xlsx']
            if len(excel_files) != 1:
                raise ImportValidationError('ZIP должен содержать ровно один файл Excel .xlsx.')
            return self.parse_excel_and_images(excel_files[0], excel_files[0].parent, replace)

    def clear_database(self):
        with self.connect() as conn:
            conn.execute('DELETE FROM olympiad_topics')
            conn.execute('DELETE FROM olympiads')
            conn.execute('DELETE FROM topics')
            conn.execute('DELETE FROM years')
        return self.cleanup_images()

    def cleanup_images(self):
        """Best-effort collection after COMMIT; failures only leave unused files."""
        try:
            with self.connect() as conn:
                names = {name for row in conn.execute(
                    'SELECT task_picture, hint_picture, answer_picture FROM olympiads')
                    for name in row if name}
            retained = {(self.image_dir / relative_path(name)).resolve() for name in names}
            for path in self.image_dir.iterdir():
                if path.is_file() and not path.is_symlink() and path.resolve() not in retained:
                    path.unlink()
            return True
        except (OSError, sqlite3.Error, ImportValidationError):
            logger.exception('Image cleanup incomplete; quiz data is already committed')
            return False

    def get_years_from_db(self):
        with self.connect() as conn:
            return [row[0] for row in conn.execute('SELECT year FROM years ORDER BY year')]

    def get_exercises_for_year(self, year):
        with self.connect() as conn:
            return [dict(row) for row in conn.execute('''SELECT o.excercise FROM olympiads o
                JOIN years y ON o.year_id=y.id WHERE y.year=? ORDER BY o.excercise''', (year,))]

    def get_task(self, task_id=None, year=None, exercise=None):
        with self.connect() as conn:
            condition, args = ('o.id=?', (task_id,)) if task_id is not None else (
                'y.year=? AND o.excercise=?', (year, exercise))
            row = conn.execute(f'''SELECT o.*, y.year FROM olympiads o
                JOIN years y ON y.id=o.year_id WHERE {condition}''', args).fetchone()
            if row is None:
                return None
            task = dict(row)
            task['topics'] = [r[0] for r in conn.execute('''SELECT t.name FROM topics t
                JOIN olympiad_topics ot ON ot.topic_id=t.id
                WHERE ot.olympiad_id=? ORDER BY t.name''', (task['id'],))]
            return task

    def get_all_exercises_by_topics_with_matching_topics(self, topic_list):
        if not topic_list:
            return []
        with self.connect() as conn:
            placeholders = ','.join('?' for _ in topic_list)
            return [dict(row) for row in conn.execute(f'''
                SELECT o.id, y.year, o.excercise, GROUP_CONCAT(t.name, ', ') AS matching_topics
                FROM olympiads o JOIN years y ON y.id=o.year_id
                JOIN olympiad_topics ot ON ot.olympiad_id=o.id
                JOIN topics t ON t.id=ot.topic_id WHERE t.name IN ({placeholders})
                GROUP BY o.id ORDER BY y.year, o.excercise''', topic_list)]
