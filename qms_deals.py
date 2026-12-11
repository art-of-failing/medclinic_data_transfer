"""Синхронизация выгрузок usl_MK*.ods со сделками Битрикс24."""

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime
import logging
import os
from pathlib import Path
import re
import sys
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

import requests

from logger import get_logger
from qms_data import QMS_DIR, mark_processed, read_ods, read_processed
from utils import TIMEOUT, format_phone, http_session


PROCESSED_FILE = 'processed_usl_mk_files.txt'
VISIT_START = '--- Записи QMS ---'
VISIT_END = '--- Конец записей QMS ---'
BRACKETS = str.maketrans('[]', '［］')
VISIT_BLOCK = re.compile(
    rf'^{re.escape(VISIT_START)}\r?\n(.*?)^{re.escape(VISIT_END)}(?=\r?$)',
    re.MULTILINE | re.DOTALL,
)
COLUMNS = ['№', 'ФИО пациента', 'Код услуги', 'Выполненные услуги',
           'Дата последнего посещения', 'ФИО специалиста', 'Телефон']


class SyncError(RuntimeError):
    """Ошибка, которую можно вывести без данных пациента и секрета вебхука."""


def normalize_name(name):
    return tuple(name.casefold().replace('ё', 'е').split())


def read_visits(path):
    frame = read_ods(path)
    if any(list(frame.columns).count(column) != 1 for column in COLUMNS):
        raise SyncError('ожидаемые колонки QMS отсутствуют или повторяются')

    frame = frame[COLUMNS].fillna('').copy()
    frame = frame[frame['№'].str.fullmatch(r'\s*\d+\s*')].copy()
    raw_phone = frame['Телефон'].str.replace(r'\D', '', regex=True)
    frame['Телефон'] = format_phone(raw_phone.where(raw_phone.str.fullmatch(r'\d{10}|[78]\d{10}')))
    patients = defaultdict(Counter)
    locations = {}
    for row, name, code, service, date_text, doctor, phone in frame.itertuples(index=False, name=None):
        name, code, service, doctor = (' '.join(value.split()) for value in (name, code, service, doctor))
        if not name or not doctor or not service or not isinstance(phone, str):
            raise SyncError(f'строка № {row}: нужны ФИО пациента, телефон, услуга и врач')
        try:
            day = datetime.strptime(date_text.strip(), '%d.%m.%Y').date()
        except ValueError:
            raise SyncError(f'строка № {row}: неверная дата последнего посещения') from None
        label = f'{service} ({code})' if code else service
        line = f'• {day:%d.%m.%Y} — {label} — врач: {doctor}'
        # Комментарий Битрикс24 поддерживает BBCode.
        line = line.translate(BRACKETS)
        key = (phone, normalize_name(name))
        patients[key][line] += 1
        locations.setdefault(key, (row, name))
    return patients, locations


def find_visit_block(previous):
    matches = list(VISIT_BLOCK.finditer(previous))
    if previous.count(VISIT_START) != len(matches) or previous.count(VISIT_END) != len(matches) or len(matches) > 1:
        raise SyncError('в сделке повреждён блок записей QMS')
    return matches[0] if matches else None


def block_visits(match):
    return Counter(match[1].splitlines()) if match else Counter()


def render_visit_comment(visits):
    # В начале каждой строки находится дата DD.MM.YYYY.
    lines = sorted(visits.elements(), key=lambda line: (line[8:12], line[5:7], line[2:4], line))
    return '\n'.join([VISIT_START, *lines, VISIT_END])


class BitrixDeals:
    def __init__(self, host, user, token):
        if not all((host, user, token)):
            raise SyncError('задайте bitrix_host, bitrix_user и bitrix_token в .env')
        self.base_url = f'https://{host}.bitrix24.ru/rest/{user}/{token}'
        self.read_session = http_session()
        # Повтор POST после таймаута может создать второй контакт или сделку.
        self.write_session = requests.Session()

    def close(self):
        self.read_session.close()
        self.write_session.close()

    def call(self, method, data, *, write=False):
        session = self.write_session if write else self.read_session
        try:
            response = session.post(f'{self.base_url}/{method}', json=data, timeout=TIMEOUT,
                                    allow_redirects=False)
        except requests.RequestException as exc:
            raise SyncError(f'Битрикс24, {method}: {type(exc).__name__}') from None
        try:
            result = response.json()
        except ValueError:
            raise SyncError(f'Битрикс24, {method}: ответ не в формате JSON (HTTP {response.status_code})') from None
        if response.status_code != 200 or not isinstance(result, dict) or 'error' in result or 'result' not in result:
            code = result.get('error') if isinstance(result, dict) else None
            detail = f', {code}' if isinstance(code, str) and re.fullmatch(r'[A-Z_0-9]{1,80}', code) else ''
            raise SyncError(f'Битрикс24, {method}: HTTP {response.status_code}{detail}')
        return result

    def pages(self, method, data, key=None):
        start = 0
        while True:
            page = self.call(method, {**data, 'start': start})
            yield from (page['result'][key] if key else page['result'])
            if 'next' not in page:
                return
            start = page['next']

    def find_funnel(self):
        funnel_name = os.getenv('qms_deal_funnel', '').strip()
        stage_name = os.getenv('qms_deal_stage', '').strip()
        if not funnel_name or not stage_name:
            raise SyncError('задайте qms_deal_funnel и qms_deal_stage в .env')
        categories = self.pages('crm.category.list', {'entityTypeId': 2}, 'categories')
        ids = [int(row['id']) for row in categories if row['name'].strip().casefold() == funnel_name.casefold()]
        if len(ids) != 1:
            raise SyncError(f'ожидалась одна воронка «{funnel_name}», найдено {len(ids)}')
        category = ids[0]
        entity = f'DEAL_STAGE_{category}' if category else 'DEAL_STAGE'
        stages = list(self.pages('crm.status.list', {'filter': {'ENTITY_ID': entity}}))
        target = [row for row in stages if row['NAME'].strip().casefold() == stage_name.casefold()]
        if len(target) != 1 or target[0].get('SEMANTICS') in ('S', 'F'):
            raise SyncError(f'ожидалась одна рабочая стадия «{stage_name}» в воронке «{funnel_name}»')
        self.category = category
        self.new_stage = target[0]['STATUS_ID']
        self.new_stage_name = target[0]['NAME']
        self.stages = {row['STATUS_ID']: row.get('SEMANTICS') in ('S', 'F') for row in stages}

    def find_contact(self, phone, name):
        matches = self.call('crm.duplicate.findbycomm', {
            'entity_type': 'CONTACT', 'type': 'PHONE',
            'values': [f'+{phone}', phone, f'8{phone[1:]}', phone[1:]],
        })['result']
        ids = {int(contact_id) for contact_id in matches.get('CONTACT', ())} if matches else set()
        qms_name = normalize_name(name)
        matched = []
        for contact_id in sorted(ids):
            contact = self.call('crm.contact.get', {'id': contact_id})['result']
            crm_name = ' '.join(contact.get(field) or '' for field in ('LAST_NAME', 'NAME', 'SECOND_NAME'))
            if normalize_name(crm_name) == qms_name:
                matched.append(contact_id)
        if len(matched) > 1:
            raise SyncError('найдено несколько контактов с одинаковыми телефоном и ФИО')
        return matched[0] if matched else None

    def create_contact(self, phone, name, *, assigned_by):
        fields = {
            'NAME': name,
            'PHONE': [{'VALUE': f'+{phone}', 'VALUE_TYPE': 'MOBILE'}],
            'ASSIGNED_BY_ID': assigned_by,
        }
        return int(self.call('crm.contact.add', {'fields': fields}, write=True)['result'])

    def timeline_visit_history(self, deal_id):
        comments = self.pages('crm.timeline.comment.list', {
            'filter': {'ENTITY_ID': deal_id, 'ENTITY_TYPE': 'deal'},
            'select': ['COMMENT'],
        })
        visits = Counter()
        for comment in comments:
            visits.update(block_visits(find_visit_block(comment['COMMENT'] or '')))
        return visits

    def sync_deal_visits(self, deal, visits, dry_run):
        deal_id = int(deal['id'])
        params = {'entityTypeId': 2, 'id': deal_id}
        unpublished = visits - self.timeline_visit_history(deal_id)
        if not unpublished:
            return 'без изменений'
        stage = deal['stageId']
        if stage not in self.stages:
            raise SyncError('стадия существующей сделки отсутствует в справочнике воронки')
        move_to_new_stage = stage != self.new_stage
        if not dry_run:
            if move_to_new_stage:
                item = self.call('crm.item.update', {**params, 'fields': {'stageId': self.new_stage}},
                                 write=True)['result']['item']
                if item['stageId'] != self.new_stage:
                    raise SyncError(f'Битрикс24 не подтвердил переход сделки на стадию «{self.new_stage_name}»')
            self.call('crm.timeline.comment.add', {'fields': {
                'ENTITY_ID': deal_id, 'ENTITY_TYPE': 'deal',
                'COMMENT': render_visit_comment(unpublished),
            }}, write=True)
        if move_to_new_stage:
            return 'переоткрытие' if self.stages[stage] else f'перевод на стадию «{self.new_stage_name}»'
        return 'обновление'

    def sync(self, phone, name, visits, dry_run, *, assigned_by):
        contact_id = self.find_contact(phone, name)
        deals = []
        if contact_id is not None:
            deals = list(self.pages('crm.item.list', {
                'entityTypeId': 2,
                'filter': {'=categoryId': self.category, '=contactIds': contact_id},
                'select': ['id', 'categoryId', 'contactIds', 'stageId'],
            }, 'items'))
            if any(int(deal['categoryId']) != self.category or
                   contact_id not in map(int, deal['contactIds']) for deal in deals):
                raise SyncError('Битрикс24 вернул сделки вне заданной воронки или контакта')
        if len(deals) > 1:
            raise SyncError('в воронке найдено несколько сделок для контакта')

        if not deals:
            if dry_run:
                return 'создание', None
            if contact_id is None:
                contact_id = self.create_contact(phone, name, assigned_by=assigned_by)
            fields = {
                'title': name, 'categoryId': self.category, 'stageId': self.new_stage,
                'contactIds': [contact_id], 'assignedById': assigned_by,
            }
            item = self.call('crm.item.add', {'entityTypeId': 2, 'fields': fields},
                             write=True)['result']['item']
            deal_id = int(item['id'])
            if item['stageId'] != self.new_stage:
                raise SyncError(f'сделка #{deal_id} создана на неожиданной стадии')
            if int(item['assignedById']) != assigned_by:
                raise SyncError(f'у сделки #{deal_id} неожиданный ответственный')
            self.sync_deal_visits(item, visits, False)
            return 'создание', deal_id

        deal = deals[0]
        return self.sync_deal_visits(deal, visits, dry_run), deal['id']


def sync_files(directory, dry_run, logger, *, assigned_by):
    checkpoint = directory / PROCESSED_FILE
    processed = read_processed(checkpoint)
    files = sorted(path for path in directory.glob('usl_MK*.ods') if path.name not in processed)
    if not files:
        logger.info('Новых файлов usl_MK нет')
        return 0

    counts = Counter()
    failed_files = 0
    with closing(BitrixDeals(os.getenv('bitrix_host'), os.getenv('bitrix_user'),
                             os.getenv('bitrix_token'))) as bitrix:
        bitrix.find_funnel()
        for path in files:
            try:
                patients, locations = read_visits(path)
            except (OSError, BadZipFile, ParseError, KeyError, StopIteration, ValueError, SyncError) as exc:
                reason = str(exc) if isinstance(exc, SyncError) else type(exc).__name__
                logger.error('%s: ошибка чтения (%s)', path.name, reason)
                failed_files += 1
                continue

            failed = False
            for key, visits in patients.items():
                phone, _ = key
                line, name = locations[key]
                try:
                    action, deal_id = bitrix.sync(phone, name, visits, dry_run,
                                                  assigned_by=assigned_by)
                    counts[action] += 1
                    logger.info('%s%s, строка № %s: %s%s', '[Пробный запуск] ' if dry_run else '',
                                path.name, line, action, f' (сделка #{deal_id})' if deal_id else '')
                except SyncError as exc:
                    failed = True
                    counts['ошибки'] += 1
                    logger.error('%s, строка № %s: %s', path.name, line, exc)
            if failed:
                failed_files += 1
            elif not dry_run:
                mark_processed([path], checkpoint)

    logger.info('%sФайлов проверено %d, с ошибками %d. Сделки (%s)',
                'Пробный запуск. ' if dry_run else '', len(files), failed_files,
                ', '.join(f'{action}: {count}' for action, count in counts.items()) or 'нет')
    return int(bool(failed_files))


def main():
    parser = argparse.ArgumentParser(description='Синхронизация выгрузок QMS со сделками Битрикс24')
    parser.add_argument('--qms-dir', type=Path, default=Path(QMS_DIR), help='каталог выгрузок QMS')
    parser.add_argument('--dry-run', action='store_true', help='проверить сделки без записи в Битрикс24')
    args = parser.parse_args()

    logger = get_logger('qms_deals')
    handler = logging.StreamHandler()
    logger.addHandler(handler)
    try:
        if not args.qms_dir.is_dir():
            raise SyncError(f'каталог QMS не найден ({args.qms_dir})')
        try:
            assigned_by = int(os.getenv('qms_assigned_by', ''))
        except ValueError:
            raise SyncError('задайте положительный ID ответственного в qms_assigned_by в .env') from None
        if assigned_by < 1:
            raise SyncError('задайте положительный ID ответственного в qms_assigned_by в .env')
        return sync_files(args.qms_dir, args.dry_run, logger, assigned_by=assigned_by)
    except (SyncError, OSError) as exc:
        logger.error('%s', exc)
        return 1
    finally:
        logger.removeHandler(handler)


if __name__ == '__main__':
    sys.exit(main())
