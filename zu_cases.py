"""ZU uses the same scope and city attributes as Available Cases (ZU)."""
import importlib.util
import os
from pathlib import Path

from misp_case_assistant import MispClient, flatten_attributes, compact_text


def parse_sharing_group_id(value: str) -> str:
    group_id = value.strip().lstrip('0')
    if not group_id.isascii() or not group_id.isdecimal():
        raise ValueError('Введите положительный числовой Sharing Group ID, например 200.')
    return group_id


def cities_for(event):
    expected = compact_text(os.getenv('CITY_ATTRIBUTE_COMMENT', 'Город')).casefold()
    return sorted({compact_text(a.get('value')) for a in flatten_attributes(event)
                   if compact_text(a.get('comment')).casefold() == expected
                   and compact_text(a.get('value'))})


class ZuMispClient(MispClient):
    def __init__(self):
        super().__init__()
        self.excluded_group = os.getenv('EXCLUDE_SHARING_GROUP_ID', '125').strip()
        if not self.excluded_group:
            self.close()
            raise ValueError('Для ЗУ необходимо указать EXCLUDE_SHARING_GROUP_ID')
        self.sharing_group_id = '!' + self.excluded_group

    def get_case(self, event_id):
        event = super().get_case(event_id)
        if str(event.get('sharing_group_id')) == self.excluded_group or not cities_for(event):
            raise ValueError('Кейс не относится к ЗУ или не содержит город')
        return event


def load_cities():
    spec = importlib.util.spec_from_file_location('zu_available', Path(__file__).with_name('3.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    client = ZuMispClient()
    try:
        city_comment = os.getenv('CITY_ATTRIBUTE_COMMENT', 'Город')
        attrs = module.fetch_all_attributes(
            client.session, client.base_url, client.open_tag, client.excluded_group,
            city_comment, client.page_size, client.verify_ssl,
            client.max_retries, client.retry_delay, client.page_delay)
        groups, labels, _ = module.group_cases_by_city(attrs, city_comment)
        return [(labels[key], groups[key]) for key in sorted(groups)]
    finally:
        client.close()
