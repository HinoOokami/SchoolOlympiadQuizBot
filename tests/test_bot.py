import asyncio
import base64
from contextlib import closing
import io
import json
import logging
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
import tomllib
import unittest
from unittest.mock import patch
from types import SimpleNamespace
import re
import shutil
import zipfile

import openpyxl
from telegram import Update, Document
from telegram.request import BaseRequest

import quiz_app as app_module
from quiz_app import build_application, read_config
from quiz_storage import QuizStorage, ImportValidationError, confined_file

logging.disable(logging.CRITICAL)
HEADERS = ['Year', 'Exercise', 'Topic', 'Task', 'Hint', 'Answer', 'Task_picture']
PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=')


def excel_bytes(rows, headers=HEADERS):
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.append(headers)
    for row in rows:
        sheet.append(row)
    output = io.BytesIO()
    workbook.save(output)
    workbook.close()
    return output.getvalue()


def package(path, rows=None, files=None, headers=HEADERS):
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
        if rows is not None:
            archive.writestr('data.xlsx', excel_bytes(rows, headers))
        for name, content in (files or {}).items():
            archive.writestr(name, content)
    return path


def row(year=2025, exercise=1, topic='Алгебра', task='Условие', hint='Подсказка', answer='Ответ', picture=None):
    return [year, exercise, topic, task, hint, answer, picture]


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.storage = QuizStorage(self.root / 'quiz.db', self.root / 'images')
        self.archive = self.root / 'data.zip'

    def load(self, rows=None, files=None, replace=True, headers=HEADERS):
        package(self.archive, rows if rows is not None else [row()], files, headers)
        return self.storage.import_archive(self.archive, replace)

    def snapshot(self):
        with self.storage.connect() as conn:
            records = {table: [tuple(r) for r in conn.execute(f'SELECT * FROM {table}')]
                       for table in ('years', 'topics', 'olympiads', 'olympiad_topics')}
        return records, {p.name: p.read_bytes() for p in self.storage.image_dir.iterdir()}

    def seed_image(self):
        self.load([row(picture='image.png')], {'image.png': PNG})

    def test_valid_import_legacy_header_zero_answer_and_multiple_topics(self):
        result = self.load([row(topic='Алгебра, Геометрия, Алгебра', answer=0)],
                           headers=['Year', 'Excercise', *HEADERS[2:]])
        task = self.storage.get_task(year=2025, exercise=1)
        self.assertEqual(task['answer'], '0')
        self.assertEqual(task['topics'], ['Алгебра', 'Геометрия'])
        self.assertEqual((result.exercises, result.years, result.topics), (1, 1, 2))

    def test_invalid_replace_preserves_entire_previous_package(self):
        self.seed_image()
        previous = self.snapshot()
        for rows in ([], [row(year='bad')], [row(exercise=1.5)], [row(year=-1)],
                     [row(year=True)], [row(answer=None)], [row(topic=' , ')],
                     [row(), row(exercise=2, year='bad')], [row(), row()],
                     [row(task='=1+1')], [row(exercise='Infinity')]):
            with self.subTest(rows=rows), self.assertRaises(ImportValidationError):
                self.load(rows)
            self.assertEqual(previous, self.snapshot())

    def test_missing_or_outside_image_is_rejected_without_changing_live_data(self):
        self.seed_image()
        previous = self.snapshot()
        for picture in ('missing.png', '../image.png', '/image.png', 'C:\\image.png', 'image.png:stream'):
            with self.subTest(picture=picture), self.assertRaises(ImportValidationError):
                self.load([row(picture=picture)], {'image.png': PNG})
            self.assertEqual(previous, self.snapshot())

    def test_failed_workbook_does_not_overwrite_image(self):
        self.seed_image()
        previous = self.snapshot()
        package(self.archive, files={'data.xlsx': b'broken', 'image.png': b'new'})
        with self.assertRaises(zipfile.BadZipFile):
            self.storage.import_archive(self.archive)
        self.assertEqual(previous, self.snapshot())

    def test_empty_and_unrelated_image_rejected_before_replace(self):
        self.seed_image()
        previous = self.snapshot()
        for content in (b'', b'not an image at all, just text'):
            with self.assertRaises(ImportValidationError):
                self.load([row(task=None, picture='pic.png')], {'pic.png': content})
            self.assertEqual(previous, self.snapshot())

    def test_transaction_failure_rolls_back_database_and_new_media(self):
        self.seed_image()
        with self.storage.connect() as conn:
            conn.execute("CREATE TRIGGER reject_new BEFORE INSERT ON olympiads BEGIN SELECT RAISE(ABORT, 'test failure'); END")
        previous = self.snapshot()
        with self.assertRaises(sqlite3.IntegrityError):
            self.load([row(exercise=2, picture='image.png')], {'image.png': PNG + b'new'})
        self.assertEqual(previous, self.snapshot())

    def test_append_updates_stable_id_and_replaces_topics_without_orphans(self):
        self.load()
        before = self.storage.get_task(year=2025, exercise=1)['id']
        self.load([row(topic='Геометрия', answer='Новый ответ'), row(exercise=2)], replace=False)
        task = self.storage.get_task(year=2025, exercise=1)
        self.assertEqual(task['id'], before)
        self.assertEqual(task['topics'], ['Геометрия'])
        self.assertEqual(task['answer'], 'Новый ответ')
        with self.storage.connect() as conn:
            self.assertEqual(conn.execute('PRAGMA foreign_keys').fetchone()[0], 1)
            self.assertEqual(conn.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_replace_allocates_new_id_and_cleans_old_media(self):
        self.seed_image()
        old_task = self.storage.get_task(year=2025, exercise=1)
        self.load([row(task='Новое условие', picture='image.png')], {'image.png': PNG + b'new'})
        task = self.storage.get_task(year=2025, exercise=1)
        self.assertNotEqual(task['id'], old_task['id'])
        self.assertNotEqual(task['task_picture'], old_task['task_picture'])
        self.assertEqual([p.name for p in self.storage.image_dir.iterdir()], [task['task_picture']])

    def test_clear_removes_links_and_images_but_preserves_users(self):
        self.seed_image()
        with self.storage.connect() as conn:
            conn.execute("INSERT INTO users VALUES(42, 'User', NULL)")
        self.assertTrue(self.storage.clear_database())
        with self.storage.connect() as conn:
            for table in ('years', 'topics', 'olympiads', 'olympiad_topics'):
                self.assertEqual(conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0], 0)
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM users').fetchone()[0], 1)
        self.assertEqual(list(self.storage.image_dir.iterdir()), [])

    def test_initialization_repairs_legacy_orphans(self):
        with closing(sqlite3.connect(self.storage.db_path)) as conn:
            with conn:
                conn.execute('INSERT INTO olympiad_topics VALUES (123, 456)')
        self.storage.init_database()
        with self.storage.connect() as conn:
            self.assertEqual(conn.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_gc_failure_keeps_committed_import_successful(self):
        self.seed_image()
        with patch.object(Path, 'unlink', side_effect=PermissionError('injected cleanup failure')):
            result = self.load([row(task='New')])
        self.assertEqual(result.exercises, 1)
        self.assertEqual(self.storage.get_task(year=2025, exercise=1)['task'], 'New')

    def test_archive_path_traversal_and_special_paths_rejected(self):
        for name in ('../evil.png', '/evil.png', 'C:/evil.png', 'folder/../../evil.png',
                     'folder\\..\\evil.png', 'CON.png', 'file.png:secret', 'folder./x.png'):
            with self.subTest(name=name), self.assertRaises(ImportValidationError):
                self.load(files={name: PNG})

    def test_archive_symlink_rejected(self):
        info = zipfile.ZipInfo('link.png')
        info.create_system = 3
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        with zipfile.ZipFile(self.archive, 'w') as archive:
            archive.writestr(info, 'outside.png')
        with self.assertRaises(ImportValidationError):
            self.storage.import_archive(self.archive)

    def test_outer_and_inner_archive_expansion_limits(self):
        package(self.archive, [row()])
        with patch('quiz_storage.MAX_EXPANDED_BYTES', 10), self.assertRaises(ImportValidationError):
            self.storage.import_archive(self.archive)
        xlsx = self.root / 'data.xlsx'
        xlsx.write_bytes(excel_bytes([row()]))
        with patch('quiz_storage.MAX_EXPANDED_BYTES', 10), self.assertRaises(ImportValidationError):
            self.storage.parse_excel_and_images(xlsx, self.root)

    def test_multiple_workbooks_and_xls_rejected(self):
        for files in ({'first.xlsx': excel_bytes([row()]), 'second.xlsx': excel_bytes([row()])}, {'old.xls': b'old'}):
            package(self.archive, files=files)
            with self.assertRaises(ImportValidationError):
                self.storage.import_archive(self.archive)

    def test_nested_package_and_mixed_case_extensions(self):
        package(self.archive, files={'folder/data.XlSx': excel_bytes([row(picture='pics/image.PNG')]),
                                     'folder/pics/image.PNG': PNG})
        self.assertEqual(self.storage.import_archive(self.archive).exercises, 1)

    def test_inaccurate_dimensions_do_not_silently_drop_tasks(self):
        source = io.BytesIO(excel_bytes([row(), row(exercise=2), row(exercise=3)]))
        edited = io.BytesIO()
        with zipfile.ZipFile(source) as original, zipfile.ZipFile(edited, 'w') as output:
            for name in original.namelist():
                content = original.read(name)
                if name == 'xl/worksheets/sheet1.xml':
                    content = re.sub(rb'<dimension[^>]*/>', b'<dimension ref="A1:G2"/>', content)
                output.writestr(name, content)
        package(self.archive, files={'tasks.xlsx': edited.getvalue()})
        self.assertEqual(self.storage.import_archive(self.archive).exercises, 3)

    def test_write_only_workbook_without_dimensions_and_ragged_rows(self):
        workbook = openpyxl.Workbook(write_only=True)
        sheet = workbook.create_sheet()
        sheet.append(HEADERS)
        sheet.append(row()[:-1])
        output = io.BytesIO()
        workbook.save(output)
        workbook.close()
        package(self.archive, files={'tasks.xlsx': output.getvalue()})
        self.assertEqual(self.storage.import_archive(self.archive).exercises, 1)

    def test_duplicate_headers_and_row_and_column_limits(self):
        for headers, rows in ((['Year', 'Exercise', 'Excercise', *HEADERS[2:]], [row()]),
                              (HEADERS + [f'Extra{i}' for i in range(30)], [row()])):
            with self.assertRaises(ImportValidationError):
                self.load(rows, headers=headers)
        with patch('quiz_storage.MAX_ROWS', 1), self.assertRaises(ImportValidationError):
            self.load([row(), row(exercise=2)])

    def test_legacy_database_media_path_cannot_escape(self):
        (self.root / 'secret.png').write_bytes(b'secret')
        with self.assertRaises(ImportValidationError):
            confined_file(self.storage.image_dir, '../secret.png')


class FakeRequest(BaseRequest):
    def __init__(self):
        self.calls = []
        self.reject_photos = False
        self.updates = []

    @property
    def read_timeout(self):
        return 5

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data=None, **kwargs):
        endpoint = url.rsplit('/', 1)[-1]
        params = request_data.parameters if request_data else {}
        self.calls.append((endpoint, params))
        if endpoint == 'getMe':
            result = {'id': 123456, 'first_name': 'ReviewBot', 'username': 'reviewbot', 'is_bot': True}
        elif endpoint in ('sendMessage', 'sendPhoto'):
            if endpoint == 'sendMessage':
                assert len(params['text'].encode('utf-16-le')) // 2 <= 4096
            if endpoint == 'sendPhoto' and self.reject_photos:
                return 400, json.dumps({'ok': False, 'description': 'Bad Request: invalid photo'}).encode()
            result = {'message_id': len(self.calls), 'date': 1,
                      'chat': {'id': int(params['chat_id']), 'type': 'private'}, 'text': params.get('text', '')}
        elif endpoint == 'deleteWebhook':
            result = True
        elif endpoint == 'getUpdates':
            await asyncio.sleep(0.01)
            result, self.updates = self.updates, []
        else:
            raise AssertionError(f'Unexpected Telegram call: {endpoint}')
        return 200, json.dumps({'ok': True, 'result': result}).encode()


class ConversationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.counter = 0
        self.apps = []
        self.app, self.transport = await self.make_app()
        self.bot = self.app.handlers[0][0].entry_points[0].callback.__self__
        package(self.root / 'seed.zip', [row(), row(year=2024, exercise=2), row(year=2023, exercise=3, topic='Другая тема')])
        self.bot.import_archive(self.root / 'seed.zip')

    async def asyncTearDown(self):
        for app in self.apps:
            await app.shutdown()
        self.directory.cleanup()

    async def make_app(self, admins=(1,)):
        transport = FakeRequest()
        # Use the production factory and real PTB routing/persistence, replacing HTTP only.
        from telegram.ext import ApplicationBuilder
        original = ApplicationBuilder.build
        def build(builder):
            return original(builder.request(transport).get_updates_request(FakeRequest()))
        with patch.object(ApplicationBuilder, 'build', build):
            app = build_application('123456:LOCAL_TEST_ONLY', admins, self.root)
        await app.initialize()
        self.apps.append(app)
        return app, transport

    async def send(self, text, user=1, app=None, chat_type='private', document=None, allow_error=False):
        target = app or self.app
        self.counter += 1
        message = {'message_id': self.counter, 'date': 1,
                   'chat': {'id': user if chat_type == 'private' else -100, 'type': chat_type},
                   'from': {'id': user, 'first_name': 'Tester', 'is_bot': False}}
        if text is not None:
            message['text'] = text
            if text.startswith('/'):
                message['entities'] = [{'type': 'bot_command', 'offset': 0, 'length': len(text.split()[0])}]
        if document:
            message['document'] = document
        transport = target.bot.request
        before = len(transport.calls)
        await target.process_update(Update.de_json({'update_id': self.counter, 'message': message}, target.bot))
        if not allow_error:
            self.assertFalse(any(params.get('text', '').startswith('Произошла ошибка.')
                                 for _, params in transport.calls[before:]), 'Unexpected handler exception')

    def current_state(self, user=1, app=None):
        return (app or self.app).handlers[0][0]._conversations.get((user, user))

    async def open_task(self, user=2):
        for text in ('/start', 'Начать', '2025', '2025 задание 1'):
            await self.send(text, user)
        self.assertEqual(self.current_state(user), app_module.TASK)

    async def test_admin_button_and_command_reentry_no_routing_conflict(self):
        for entry in (app_module.BTN_ADMIN, '/admin'):
            await self.send('/start')
            await self.send(entry)
            self.assertEqual(self.current_state(), app_module.ADMIN_MENU)
            await self.send('📁 Загрузить данные')
            self.assertEqual(self.current_state(), app_module.ADMIN_UPLOAD_REPLACE)
            await self.send('/start')
            self.assertEqual(self.current_state(), app_module.CHOOSE_YEAR)

    async def test_hint_answer_topics_cross_year_navigation_and_back(self):
        for part, expected in (('Подсказка', app_module.HINT), ('Ответ', app_module.ANSWER)):
            await self.open_task()
            await self.send(part, 2)
            self.assertEqual(self.current_state(2), expected)
            await self.send('Задачи по теме', 2)
            self.assertEqual(self.current_state(2), app_module.CHOOSE_TOPIC_EXERCISE)
            await self.send('2024 задание 2 (Алгебра)', 2)
            self.assertEqual(self.app.user_data[2]['quiz']['year'], 2024)
            await self.send('К выбору задач', 2)
            self.assertEqual(self.current_state(2), app_module.CHOOSE_EXERCISE)
            await self.send('К выбору года', 2)
            self.assertEqual(self.current_state(2), app_module.CHOOSE_YEAR)

    async def test_cancel_text_and_command_work_in_broad_text_states(self):
        for cancel in ('Отмена', 'Cancel', '/cancel'):
            for entry in (('/start', '2025'), ('/admin', '📥 Дополнить данные'), ('/admin', '🧹 Удалить данные')):
                for text in entry:
                    await self.send(text)
                await self.send(cancel)
                self.assertIsNone(self.current_state())

    async def test_private_only_and_restored_privilege_revocation(self):
        await self.send('/admin', user=2)
        self.assertIsNone(self.current_state(2))
        for restored in (app_module.ADMIN_UPLOAD_REPLACE, app_module.ADMIN_UPLOAD_APPEND, app_module.ADMIN_CONFIRM_CLEAR):
            self.app.handlers[0][0]._conversations[(2, 2)] = restored
            await self.send('✅ Да', 2)
            self.assertIsNone(self.current_state(2))
        self.assertEqual(len(self.bot.get_years_from_db()), 3)
        calls = len(self.transport.calls)
        await self.send('/admin', chat_type='group')
        self.app.handlers[0][0]._conversations[(-100, 1)] = app_module.ADMIN_CONFIRM_CLEAR
        await self.send('✅ Да', chat_type='group')
        self.assertEqual(len(self.transport.calls), calls)

    async def test_actual_persistence_reload_resumes_current_task(self):
        await self.open_task()
        await self.send('Подсказка', 2)
        await self.app.update_persistence()
        await self.app.persistence.flush()
        restarted, transport = await self.make_app()
        self.assertEqual(self.current_state(2, restarted), app_module.HINT)
        await self.send('Ответ', 2, app=restarted)
        self.assertEqual(self.current_state(2, restarted), app_module.ANSWER)
        self.assertTrue(any('✅ Ответ: Ответ' == params.get('text') for _, params in transport.calls))

    async def test_old_conversation_with_no_task_recovers(self):
        self.app.handlers[0][0]._conversations[(2, 2)] = app_module.HINT
        await self.send('Ответ', 2)
        self.assertEqual(self.current_state(2), app_module.CHOOSE_YEAR)

    async def test_replaced_or_deleted_current_task_is_not_served_from_cache(self):
        await self.open_task()
        self.bot.clear_database()
        self.transport.calls.clear()
        await self.send('Ответ', 2)
        self.assertEqual(self.current_state(2), app_module.CHOOSE_YEAR)
        self.assertFalse(any(params.get('text') == '✅ Ответ: Ответ' for _, params in self.transport.calls))

    async def test_long_text_including_emoji_is_split_without_loss(self):
        long = '🧪' * 5000 + ' текст ' * 1000
        package(self.root / 'long.zip', [row(task=long)])
        self.bot.import_archive(self.root / 'long.zip')
        await self.open_task()
        texts = [params['text'] for endpoint, params in self.transport.calls if endpoint == 'sendMessage']
        first = next(i for i, text in enumerate(texts) if text.startswith('❓ Задача:'))
        combined = ''
        for text in texts[first:]:
            if text == 'Выберите действие:':
                break
            combined += text
        self.assertEqual(combined, '❓ Задача: ' + long.strip())

    async def test_pagination_and_current_task_excluded_from_related(self):
        package(self.root / 'many.zip', [row(exercise=n) for n in range(1, 66)])
        self.bot.import_archive(self.root / 'many.zip')
        await self.send('/start', 2)
        await self.send('2025', 2)
        await self.send(app_module.BTN_NEXT, 2)
        self.assertEqual(self.app.user_data[2]['quiz']['page'], 1)
        await self.send('2025 задание 31', 2)
        await self.send('Задачи по теме', 2)
        self.assertEqual(len(self.bot.topic_exercises(type('C', (), {'user_data': self.app.user_data[2]})())), 64)

    async def test_year_pagination_and_large_manual_numbers(self):
        package(self.root / 'years.zip', [row(year=n) for n in range(2000, 2065)])
        self.bot.import_archive(self.root / 'years.zip')
        await self.send('/start', 2)
        await self.send('Начать', 2)
        await self.send(app_module.BTN_NEXT, 2)
        self.assertEqual(self.app.user_data[2]['quiz']['page'], 1)
        await self.send('9' * 100, 2)
        self.assertEqual(self.current_state(2), app_module.CHOOSE_YEAR)
        await self.send('2025', 2)
        await self.send('2025 задание ' + '9' * 100, 2)
        self.assertEqual(self.current_state(2), app_module.CHOOSE_EXERCISE)
        await self.send('2025 задание 9999999999', 2)
        self.assertEqual(self.current_state(2), app_module.CHOOSE_EXERCISE)

    async def test_multiline_topic_buttons_remain_selectable(self):
        package(self.root / 'topics.zip', [row(topic='Длинная\nтема'), row(year=2024, exercise=2, topic='Длинная\nтема')])
        self.bot.import_archive(self.root / 'topics.zip')
        await self.open_task()
        await self.send('Задачи по теме', 2)
        markup = self.transport.calls[-1][1]['reply_markup']
        if isinstance(markup, str):
            markup = json.loads(markup)
        label = markup['keyboard'][0][0]['text']
        self.assertNotIn('\n', label)
        await self.send(label, 2)
        self.assertEqual(self.current_state(2), app_module.TASK)
        self.assertEqual(self.app.user_data[2]['quiz']['year'], 2024)

    async def test_image_rejection_preserves_working_menu(self):
        package(self.root / 'photo.zip', [row(picture='pic.png')], {'pic.png': PNG})
        self.bot.import_archive(self.root / 'photo.zip')
        self.transport.reject_photos = True
        await self.open_task()
        self.assertTrue(any(p.get('text') == 'Выберите действие:' for _, p in self.transport.calls))

    async def test_upload_missing_filename_or_wrong_mime_does_not_stick(self):
        await self.send('/admin')
        await self.send('📁 Загрузить данные')
        await self.send(None, document={'file_id': 'local', 'file_unique_id': 'local', 'mime_type': 'application/octet-stream'})
        self.assertEqual(self.current_state(), app_module.ADMIN_UPLOAD_REPLACE)
        await self.send('/cancel')
        self.assertIsNone(self.current_state())

    async def test_full_admin_upload_replace_append_failure_and_retry(self):
        path = self.root / 'upload.zip'
        async def download(destination):
            shutil.copyfile(path, destination)
        async def get_file(document):
            return SimpleNamespace(download_to_drive=download)
        document = {'file_id': 'upload', 'file_unique_id': 'upload', 'file_name': 'DATA.ZIP',
                    'mime_type': 'application/octet-stream', 'file_size': 5000}
        with patch.object(Document, 'get_file', get_file):
            await self.send('/admin')
            await self.send('📁 Загрузить данные')
            package(path, [row(year='bad')])
            await self.send(None, document=document)
            self.assertEqual(self.current_state(), app_module.ADMIN_UPLOAD_REPLACE)
            self.assertEqual(len(self.bot.get_years_from_db()), 3)
            package(path, [row(picture='pic.png')], {'pic.png': PNG})
            await self.send(None, document=document)
            self.assertEqual(self.current_state(), app_module.ADMIN_MENU)
            self.assertEqual(self.bot.get_years_from_db(), [2025])
            await self.send('📥 Дополнить данные')
            package(path, [row(exercise=2, answer='Новый ответ')])
            await self.send(None, document=document)
            self.assertEqual(self.current_state(), app_module.ADMIN_MENU)
            self.assertEqual(len(self.bot.get_exercises_for_year(2025)), 2)

    async def test_admin_confirmation_clears_and_exit_restores_start(self):
        await self.send('/admin')
        await self.send('🧹 Удалить данные')
        await self.send('❌ Нет')
        self.assertTrue(self.bot.get_years_from_db())
        await self.send('🧹 Удалить данные')
        await self.send('✅ Да')
        self.assertEqual(self.bot.get_years_from_db(), [])
        self.assertEqual(self.current_state(), app_module.ADMIN_MENU)
        await self.send('↩️ Выйти')
        self.assertEqual(self.current_state(), app_module.CHOOSE_YEAR)

    async def test_clear_failure_never_reports_success(self):
        await self.send('/admin')
        await self.send('🧹 Удалить данные')
        self.transport.calls.clear()
        with patch.object(self.bot, 'clear_database', side_effect=sqlite3.OperationalError('injected lock')):
            await self.send('✅ Да', allow_error=True)
        self.assertTrue(self.bot.get_years_from_db())
        self.assertFalse(any('Все задания удалены' in params.get('text', '') for _, params in self.transport.calls))
        self.assertEqual(self.current_state(), app_module.ADMIN_CONFIRM_CLEAR)


class ConfigurationTests(unittest.TestCase):
    def test_real_polling_start_and_graceful_shutdown_with_fake_telegram(self):
        from telegram.ext import ApplicationBuilder
        transport, polling = FakeRequest(), FakeRequest()
        polling.updates = [{'update_id': 1, 'message': {'message_id': 1, 'date': 1,
            'chat': {'id': 2, 'type': 'private'},
            'from': {'id': 2, 'first_name': 'Tester', 'is_bot': False}, 'text': '/start',
            'entities': [{'type': 'bot_command', 'offset': 0, 'length': 6}]}}]
        original = ApplicationBuilder.build
        def build(builder):
            return original(builder.request(transport).get_updates_request(polling))
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(ApplicationBuilder, 'build', build):
                app = build_application('123456:LOCAL_TEST_ONLY', {1}, directory)
            async def stop_soon(application):
                asyncio.get_running_loop().call_later(0.1, application.stop_running)
            app.post_init = stop_soon
            asyncio.set_event_loop(asyncio.new_event_loop())
            try:
                app.run_polling(poll_interval=0.01, stop_signals=None, allowed_updates=[Update.MESSAGE])
            finally:
                asyncio.set_event_loop(None)
            self.assertFalse(app.running)
            self.assertFalse(app.updater.running)
            self.assertIn('getUpdates', [name for name, _ in polling.calls])
            self.assertIn('deleteWebhook', [name for name, _ in transport.calls])
            self.assertIn('sendMessage', [name for name, _ in transport.calls])
            self.assertTrue((Path(directory) / 'conversation_states.pkl').exists())

    def test_replit_is_polling_worker_with_no_port_requirement(self):
        with (Path(__file__).resolve().parents[1] / '.replit').open(encoding='utf-8-sig') as source:
            config = tomllib.loads(source.read())
        self.assertEqual(config['run'], ['python', 'SchoolOlympiadQuizBot.py'])
        self.assertTrue(config['deployment']['ignorePorts'])
        self.assertNotIn('ports', config)
        self.assertNotIn('workflows', config)

    def test_config_rejects_partial_or_empty_admin_ids(self):
        for ids in ('', '1,wrong', '0', '-1', '1,', '1,,2'):
            with patch.dict(os.environ, {'BOT_TOKEN': 'test', 'ADMIN_IDS': ids}), self.assertRaises(ValueError):
                read_config()
        with patch.dict(os.environ, {'BOT_TOKEN': 'test', 'ADMIN_IDS': '1, 2'}):
            self.assertEqual(read_config(), ('test', {1, 2}))

    def test_entrypoint_uses_managed_polling_lifecycle(self):
        with patch('quiz_app.read_config', return_value=('test', {1})), patch('quiz_app.build_application') as factory:
            app_module.main()
        factory.return_value.run_polling.assert_called_once_with(allowed_updates=[Update.MESSAGE])


if __name__ == '__main__':
    unittest.main()
