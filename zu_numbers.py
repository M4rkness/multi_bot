"""Общая телефонная книга участников бота."""
import json
import re
from uuid import uuid4


class PhoneBook:
    def __init__(self, api):
        self.api = api
        self.path = api.BASE_DIR / ".telegram_zu_numbers.json"

    def load(self):
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []

    def save(self, entries):
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(self.path)

    def menu(self):
        return self.api.keyboard([[("Добавить запись", "numbers:new")],
            [("Все записи", "numbers:list:0")], [("Главное меню", "menu:main")]])

    @staticmethod
    def format(entry):
        return f"{entry['name']} - [{entry['cities']}] ({entry['phone']})"

    @staticmethod
    def validate(field, text):
        text = " ".join(text.split())
        if not text or len(text) > (80 if field == "name" else 200):
            raise ValueError("Введите непустое значение допустимой длины (имя до 80, города до 200 символов).")
        if field == "phone" and (not re.fullmatch(r"\+?[\d ()-]+", text) or not 5 <= len(re.sub(r"\D", "", text)) <= 15):
            raise ValueError("Введите номер из 5–15 цифр; допустимы +, пробелы, скобки и дефисы.")
        return text

    async def callback(self, query, bot, data):
        api = self.api
        parts = query.data.split(":")
        action = parts[1]
        api.clear_interactive_state(data)
        if action == "menu":
            await api.edit_message(query.message, "ZU Numbers — общая книга номеров", self.menu())
        elif action == "new":
            data.update(state="numbers_name", numbers_draft={})
            await api.edit_message(query.message, "Введите имя:", api.keyboard([[("Отмена", "numbers:menu")]]))
        elif action == "list":
            entries = sorted(self.load(), key=lambda e: (e["name"].casefold(), e["id"]))
            page = min(max(int(parts[2]), 0), max(0, (len(entries) - 1) // 8))
            rows = [[(self.format(e)[:60], "numbers:view:" + e["id"])] for e in entries[page*8:page*8+8]]
            if page:
                rows.append([("←", f"numbers:list:{page-1}")])
            if (page+1)*8 < len(entries):
                rows.append([("→", f"numbers:list:{page+1}")])
            rows.append([("Назад", "numbers:menu")])
            await api.edit_message(query.message, "Записи ZU Numbers" if entries else "Записей пока нет.", api.keyboard(rows))
        else:
            entries = self.load()
            entry = next((e for e in entries if e["id"] == parts[2]), None)
            if entry is None:
                await api.edit_message(query.message, "Запись уже удалена.", self.menu())
                return
            key = entry["id"]
            if action == "view":
                await api.edit_message(query.message, self.format(entry), api.keyboard([
                    [("Изменить имя", f"numbers:edit:{key}:name")],
                    [("Изменить города", f"numbers:edit:{key}:cities")],
                    [("Изменить номер", f"numbers:edit:{key}:phone")],
                    [("Удалить", f"numbers:delete:{key}")], [("К списку", "numbers:list:0")]]))
            elif action == "edit" and parts[3] in {"name", "cities", "phone"}:
                data.update(state="numbers_edit", numbers_id=key, numbers_field=parts[3])
                await api.edit_message(query.message, "Текущее значение: " + entry[parts[3]] + "\nВведите новое:",
                    api.keyboard([[("Отмена", f"numbers:view:{key}")]]))
            elif action == "delete":
                await api.edit_message(query.message, "Удалить общую запись?\n" + self.format(entry),
                    api.keyboard([[("Удалить", f"numbers:confirm:{key}")], [("Отмена", f"numbers:view:{key}")]]))
            elif action == "confirm":
                self.save([e for e in entries if e["id"] != key])
                await api.edit_message(query.message, "Запись удалена.", self.menu())

    async def text(self, message, bot, data):
        state = data["state"]
        field = data["numbers_field"] if state == "numbers_edit" else state.removeprefix("numbers_")
        try:
            value = self.validate(field, message.text)
        except ValueError as exc:
            await self.api.send_temporary(bot, message.chat.id, str(exc))
            return
        if state == "numbers_edit":
            entries = self.load()
            entry = next((e for e in entries if e["id"] == data["numbers_id"]), None)
            if entry is None:
                self.api.clear_interactive_state(data)
                await self.api.send_temporary(bot, message.chat.id, "Запись уже удалена.", self.menu())
                return
            entry[field] = value
            self.save(entries)
        else:
            data["numbers_draft"][field] = value
            if field != "phone":
                data["state"] = "numbers_cities" if field == "name" else "numbers_phone"
                await self.api.send_temporary(bot, message.chat.id,
                    "Введите город или несколько городов через запятую:" if field == "name" else "Введите номер телефона:",
                    self.api.keyboard([[("Отмена", "numbers:menu")]]))
                return
            entry = dict(data["numbers_draft"], id=uuid4().hex)
            self.save(self.load() + [entry])
        self.api.clear_interactive_state(data)
        await self.api.send_temporary(bot, message.chat.id, "Сохранено:\n" + self.format(entry), self.menu())
