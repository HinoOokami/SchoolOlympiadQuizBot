"""Private-chat quiz conversations and polling application."""

import asyncio
import logging
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from xml.etree.ElementTree import ParseError
import zipfile

from telegram import Update, ReplyKeyboardMarkup, ReplyKeyboardRemove
from telegram.error import TelegramError
from telegram.ext import (
    Application, CommandHandler, MessageHandler, ConversationHandler,
    filters, PicklePersistence,
)
from openpyxl.utils.exceptions import InvalidFileException

from quiz_storage import QuizStorage, ImportValidationError, MAX_UPLOAD_BYTES, confined_file

BTN_START = 'Начать'
BTN_BACK_TO_YEAR = 'К выбору года'
BTN_BACK_TO_EXERCISES = 'К выбору задач'
BTN_HINT = 'Подсказка'
BTN_ANSWER = 'Ответ'
BTN_TOPIC_EXERCISES = 'Задачи по теме'
BTN_ADMIN = '🛡️ Админка'
BTN_PREVIOUS = '⬅️ Предыдущая страница'
BTN_NEXT = 'Следующая страница ➡️'
PAGE_SIZE = 30

# Keep the previous numbers and name so existing conversation files still load.
(CHOOSE_YEAR, CHOOSE_EXERCISE, CHOOSE_TOPIC_EXERCISE, TASK, HINT, ANSWER,
 ADMIN_MENU, ADMIN_UPLOAD_REPLACE, ADMIN_UPLOAD_APPEND, ADMIN_CONFIRM_CLEAR) = range(10)

logging.basicConfig(format='%(asctime)s - %(name)s - %(levelname)s - %(message)s', level=logging.INFO)
logging.getLogger('httpx').setLevel(logging.WARNING)  # URLs include the token.
logger = logging.getLogger(__name__)


def chunks(items, size):
    return [items[i:i + size] for i in range(0, len(items), size)]


async def reply_long(message, text):
    # Also fits within 4096 UTF-16 units when all characters are emoji.
    for start in range(0, len(text), 2000):
        await message.reply_text(text[start:start + 2000])


class QuizBot(QuizStorage):
    def __init__(self, admin_ids, db_path='quiz_bot.db', image_dir='images'):
        super().__init__(db_path, image_dir)
        self.admin_ids = set(admin_ids)

    @staticmethod
    def state(context):
        return context.user_data.setdefault('quiz', {})

    async def start(self, update, context):
        self.save_user_to_db(update.effective_user)
        context.user_data.pop('quiz', None)
        keyboard = [[BTN_START]]
        if update.effective_user.id in self.admin_ids:
            keyboard.append([BTN_ADMIN])
        await update.message.reply_text(
            f'Привет! Нажмите «{BTN_START}», чтобы выбрать год.',
            reply_markup=ReplyKeyboardMarkup(keyboard, resize_keyboard=True))
        if not self.get_years_from_db():
            await update.message.reply_text('Пока нет заданий. Администратор может загрузить их через /admin.')
        return CHOOSE_YEAR

    async def year_menu(self, update, context, reset=True):
        if reset:
            context.user_data.pop('quiz', None)
        years = self.get_years_from_db()
        keyboard, page = self.page_keyboard([str(year) for year in years], self.state(context))
        if update.effective_user.id in self.admin_ids:
            keyboard.append([BTN_ADMIN])
        await update.message.reply_text(
            f'Выберите год. {page}' if years else 'Пока нет доступных заданий.',
            reply_markup=ReplyKeyboardMarkup(keyboard or [[BTN_START]], resize_keyboard=True))
        return CHOOSE_YEAR

    async def choose_year(self, update, context):
        if update.message.text in (BTN_PREVIOUS, BTN_NEXT):
            state = self.state(context)
            state['page'] = state.get('page', 0) + (1 if update.message.text == BTN_NEXT else -1)
            return await self.year_menu(update, context, reset=False)
        try:
            year = int(update.message.text)
            if not 0 < year <= 2147483647:
                raise ValueError()
        except ValueError:
            return await self.year_menu(update, context)
        if not self.get_exercises_for_year(year):
            await update.message.reply_text('В этом году нет заданий. Выберите год из списка.')
            return await self.year_menu(update, context)
        self.state(context).update(year=year, page=0)
        return await self.exercise_menu(update, context)

    def page_keyboard(self, buttons, state):
        pages = max(1, (len(buttons) + PAGE_SIZE - 1) // PAGE_SIZE)
        page = min(max(0, state.get('page', 0)), pages - 1)
        state['page'] = page
        keyboard = chunks(buttons[page * PAGE_SIZE:(page + 1) * PAGE_SIZE], 2)
        navigation = ([BTN_PREVIOUS] if page else []) + ([BTN_NEXT] if page + 1 < pages else [])
        if navigation:
            keyboard.append(navigation)
        return keyboard, f'Страница {page + 1} из {pages}.'

    async def exercise_menu(self, update, context):
        state = self.state(context)
        year = state.get('year')
        exercises = self.get_exercises_for_year(year)
        if not exercises:
            return await self.year_menu(update, context)
        buttons = [f"{year} задание {ex['excercise']}" for ex in exercises]
        keyboard, page = self.page_keyboard(buttons, state)
        keyboard.append([BTN_BACK_TO_YEAR])
        await update.message.reply_text(f'Выберите задание для {year} года. {page}',
            reply_markup=ReplyKeyboardMarkup(keyboard, resize_keyboard=True))
        return CHOOSE_EXERCISE

    async def choose_exercise(self, update, context):
        state = self.state(context)
        if update.message.text in (BTN_PREVIOUS, BTN_NEXT):
            state['page'] = state.get('page', 0) + (1 if update.message.text == BTN_NEXT else -1)
            return await self.exercise_menu(update, context)
        match = re.fullmatch(r'([0-9]{1,10}) задание ([0-9]{1,10})', update.message.text)
        if not match or int(match[1]) != state.get('year') or not 0 < int(match[2]) <= 2147483647:
            await update.message.reply_text('Пожалуйста, выберите задание из списка.')
            return await self.exercise_menu(update, context)
        return await self.select_task(update, context, self.get_task(year=int(match[1]), exercise=int(match[2])))

    async def select_task(self, update, context, task):
        if task is None:
            await update.message.reply_text('Задание больше не доступно. Выберите другое.')
            return await self.year_menu(update, context)
        self.state(context).update(year=task['year'], task_id=task['id'], page=0)
        return await self.show_part(update, context, 'task', TASK)

    def current_task(self, context):
        task_id = self.state(context).get('task_id')
        return self.get_task(task_id=task_id) if task_id is not None else None

    async def show_part(self, update, context, part, next_state):
        task = self.current_task(context)
        if task is None:
            await update.message.reply_text('Нет активной задачи: данные могли измениться. Выберите задачу заново.')
            return await self.year_menu(update, context)
        title = {'task': '❓ Задача', 'hint': '💡 Подсказка', 'answer': '✅ Ответ'}[part]
        await reply_long(update.message, f"{title}: {task[part] or ''}")
        picture = task[part + '_picture']
        if picture:
            try:
                path = confined_file(self.image_dir, picture)
                with path.open('rb') as image:
                    await update.message.reply_photo(photo=image)
            except (ImportValidationError, OSError, TelegramError):
                logger.warning('Could not send image for task %s', task['id'])
                await update.message.reply_text('Не удалось показать изображение. Сообщите администратору.')
        keyboard = []
        if part == 'task':
            keyboard.append([BTN_HINT, BTN_ANSWER])
        elif part == 'hint':
            keyboard.append([BTN_ANSWER])
        keyboard.extend([[BTN_TOPIC_EXERCISES], [BTN_BACK_TO_EXERCISES, BTN_BACK_TO_YEAR]])
        await update.message.reply_text('Выберите действие:', reply_markup=ReplyKeyboardMarkup(keyboard, resize_keyboard=True))
        return next_state

    async def show_hint(self, update, context):
        return await self.show_part(update, context, 'hint', HINT)

    async def show_answer(self, update, context):
        return await self.show_part(update, context, 'answer', ANSWER)

    async def show_topic_exercises(self, update, context):
        self.state(context)['page'] = 0
        return await self.topic_menu(update, context)

    def topic_exercises(self, context):
        task = self.current_task(context)
        if task is None:
            return []
        return [row for row in self.get_all_exercises_by_topics_with_matching_topics(task['topics'])
                if row['id'] != task['id']]

    async def topic_menu(self, update, context):
        if self.current_task(context) is None:
            return await self.year_menu(update, context)
        exercises = self.topic_exercises(context)
        if not exercises:
            await update.message.reply_text('Нет других заданий по этим темам.')
            return await self.show_part(update, context, 'task', TASK)
        buttons = [f"{r['year']} задание {r['excercise']} ({' '.join(r['matching_topics'].split())[:50]})" for r in exercises]
        keyboard, page = self.page_keyboard(buttons, self.state(context))
        keyboard.append([BTN_BACK_TO_EXERCISES, BTN_BACK_TO_YEAR])
        await update.message.reply_text(f'Задания по совпадающим темам. {page}',
            reply_markup=ReplyKeyboardMarkup(keyboard, resize_keyboard=True))
        return CHOOSE_TOPIC_EXERCISE

    async def choose_topic_exercise(self, update, context):
        state = self.state(context)
        if update.message.text in (BTN_PREVIOUS, BTN_NEXT):
            state['page'] = state.get('page', 0) + (1 if update.message.text == BTN_NEXT else -1)
            return await self.topic_menu(update, context)
        match = re.fullmatch(r'([0-9]{1,10}) задание ([0-9]{1,10})(?: \(.*\))?', update.message.text)
        if match:
            for task in self.topic_exercises(context):
                if (task['year'], task['excercise']) == (int(match[1]), int(match[2])):
                    return await self.select_task(update, context, self.get_task(task_id=task['id']))
        await update.message.reply_text('Пожалуйста, выберите задание из списка.')
        return await self.topic_menu(update, context)

    async def back_to_exercises(self, update, context):
        self.state(context)['page'] = 0
        return await self.exercise_menu(update, context)

    async def cancel(self, update, context):
        context.user_data.pop('quiz', None)
        await update.message.reply_text('Операция отменена. Для начала отправьте /start.', reply_markup=ReplyKeyboardRemove())
        return ConversationHandler.END

    async def authorize_admin(self, update):
        if update.effective_user.id in self.admin_ids:
            return True
        await update.message.reply_text('❌ Доступ запрещён.', reply_markup=ReplyKeyboardRemove())
        return False

    async def admin_start(self, update, context):
        if not await self.authorize_admin(update):
            return ConversationHandler.END
        return await self.admin_menu_template(update, context)

    async def admin_menu_template(self, update, context):
        keyboard = [['📁 Загрузить данные', '📥 Дополнить данные'], ['🧹 Удалить данные', '↩️ Выйти']]
        await update.message.reply_text(
            '🛡️ Админ-панель:\n📁 — заменить все задания\n📥 — добавить или обновить задания\n🧹 — удалить все задания и изображения',
            reply_markup=ReplyKeyboardMarkup(keyboard, resize_keyboard=True))
        return ADMIN_MENU

    async def admin_menu(self, update, context):
        if not await self.authorize_admin(update):
            return ConversationHandler.END
        choice = update.message.text
        if choice == '↩️ Выйти':
            return await self.start(update, context)
        if choice in ('📁 Загрузить данные', '📥 Дополнить данные'):
            await update.message.reply_text('Отправьте ZIP с одним Excel .xlsx и изображениями. /cancel — отмена.',
                                             reply_markup=ReplyKeyboardRemove())
            return ADMIN_UPLOAD_REPLACE if choice == '📁 Загрузить данные' else ADMIN_UPLOAD_APPEND
        if choice == '🧹 Удалить данные':
            await update.message.reply_text('Точно удалить все задания и изображения? Список пользователей сохранится.',
                reply_markup=ReplyKeyboardMarkup([['✅ Да', '❌ Нет']], resize_keyboard=True))
            return ADMIN_CONFIRM_CLEAR
        return await self.admin_menu_template(update, context)

    async def admin_upload_file(self, update, context, replace=True):
        if not await self.authorize_admin(update):
            return ConversationHandler.END
        next_state = ADMIN_UPLOAD_REPLACE if replace else ADMIN_UPLOAD_APPEND
        document = update.message.document
        if document is None or not (document.file_name or '').lower().endswith('.zip'):
            await update.message.reply_text('Отправьте ZIP-архив с расширением .zip или /cancel.')
            return next_state
        if document.file_size is not None and document.file_size > MAX_UPLOAD_BYTES:
            await update.message.reply_text('ZIP превышает 20 МиБ.')
            return next_state
        try:
            remote = await document.get_file()
            with tempfile.TemporaryDirectory(prefix='quiz-upload-') as directory:
                path = Path(directory) / 'upload.zip'
                await remote.download_to_drive(path)
                result = await asyncio.to_thread(self.import_archive, path, replace)
        except (ImportValidationError, zipfile.BadZipFile, InvalidFileException, ParseError, KeyError) as error:
            await reply_long(update.message, f'❌ Данные не загружены: {error}')
            return next_state
        except (OSError, RuntimeError, TelegramError, sqlite3.Error):
            logger.exception('Quiz package upload failed')
            await update.message.reply_text('❌ Не удалось загрузить пакет. Повторите попытку или /cancel.')
            return next_state
        await update.message.reply_text(f'✅ Загружено заданий: {result.exercises}; годов: {result.years}; тем: {result.topics}.')
        return await self.admin_menu_template(update, context)

    async def admin_upload_append(self, update, context):
        return await self.admin_upload_file(update, context, replace=False)

    async def admin_confirm_clear(self, update, context):
        if not await self.authorize_admin(update):
            return ConversationHandler.END
        if update.message.text == '✅ Да':
            images_cleared = await asyncio.to_thread(self.clear_database)
            context.user_data.pop('quiz', None)
            await update.message.reply_text('🧹 Все задания удалены.' + (
                '' if images_cleared else ' Часть изображений удалить не удалось; проверьте журнал.'))
        else:
            await update.message.reply_text('Удаление отменено.')
        return await self.admin_menu_template(update, context)

    async def unknown_text(self, update, context):
        await update.message.reply_text('Выберите действие кнопкой меню или отправьте /start. /cancel — отмена.')


async def error_handler(update, context):
    logger.error('Update failed', exc_info=(type(context.error), context.error, context.error.__traceback__))
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text('Произошла ошибка. Повторите действие или отправьте /start.')
        except TelegramError:
            logger.warning('Could not notify user about an error')


def build_application(token, admin_ids, data_dir='.'):
    directory = Path(data_dir)
    directory.mkdir(parents=True, exist_ok=True)
    bot = QuizBot(admin_ids, directory / 'quiz_bot.db', directory / 'images')
    persistence = PicklePersistence(filepath=directory / 'conversation_states.pkl', update_interval=5)
    app = Application.builder().token(token).persistence(persistence).concurrent_updates(False).build()
    private = filters.ChatType.PRIVATE

    def text(button, callback):
        return MessageHandler(private & filters.Text([button]), callback)

    def plain(callback):
        return MessageHandler(private & filters.TEXT & ~filters.COMMAND, callback)

    # Exact controls precede broad handlers, which would otherwise hide cancellation.
    common = [text('Отмена', bot.cancel), text('Cancel', bot.cancel), text(BTN_START, bot.year_menu),
              text(BTN_ADMIN, bot.admin_start), text(BTN_BACK_TO_YEAR, bot.year_menu)]
    actions = [text(BTN_HINT, bot.show_hint), text(BTN_ANSWER, bot.show_answer),
               text(BTN_TOPIC_EXERCISES, bot.show_topic_exercises),
               text(BTN_BACK_TO_EXERCISES, bot.back_to_exercises)]
    states = {
        CHOOSE_YEAR: [plain(bot.choose_year)],
        CHOOSE_EXERCISE: [plain(bot.choose_exercise)],
        CHOOSE_TOPIC_EXERCISE: [text(BTN_BACK_TO_EXERCISES, bot.back_to_exercises), plain(bot.choose_topic_exercise)],
        TASK: actions + [plain(bot.unknown_text)], HINT: actions + [plain(bot.unknown_text)],
        ANSWER: actions + [plain(bot.unknown_text)], ADMIN_MENU: [plain(bot.admin_menu)],
        ADMIN_UPLOAD_REPLACE: [MessageHandler(private & (filters.Document.ALL | filters.TEXT) & ~filters.COMMAND, bot.admin_upload_file)],
        ADMIN_UPLOAD_APPEND: [MessageHandler(private & (filters.Document.ALL | filters.TEXT) & ~filters.COMMAND, bot.admin_upload_append)],
        ADMIN_CONFIRM_CLEAR: [plain(bot.admin_confirm_clear)],
    }
    app.add_handler(ConversationHandler(
        entry_points=[CommandHandler('start', bot.start, filters=private),
                      CommandHandler('admin', bot.admin_start, filters=private),
                      text(BTN_ADMIN, bot.admin_start), text(BTN_START, bot.year_menu)],
        states={state: common + callbacks for state, callbacks in states.items()},
        fallbacks=[CommandHandler('cancel', bot.cancel, filters=private)],
        name='main_conversation', persistent=True, allow_reentry=True))
    app.add_error_handler(error_handler)
    return app


def read_config():
    token = os.getenv('BOT_TOKEN', '').strip()
    if not token:
        raise ValueError('BOT_TOKEN не задан!')
    raw_ids = os.getenv('ADMIN_IDS', '').strip().split(',')
    if any(not re.fullmatch(r'[1-9][0-9]*', value.strip()) for value in raw_ids):
        raise ValueError('ADMIN_IDS: укажите положительные ID администраторов через запятую.')
    return token, {int(value.strip()) for value in raw_ids}


def main():
    token, admin_ids = read_config()
    app = build_application(token, admin_ids, os.getenv('BOT_DATA_DIR', '.'))
    logger.info('Запуск бота в режиме polling...')
    app.run_polling(allowed_updates=[Update.MESSAGE])


if __name__ == '__main__':
    main()
