"""Optional read-only reconciliation against the user's full November workbook.

Run with BONUS_REFERENCE_WORKBOOK=/path/to/02_Отчетность_202611_fin_new.xlsx
python -m pytest tests/test_bonus_workbook.py -q. No workbook or DB is modified.
Excel's historical Свод2 omits 2023 reversals; Свод1 and UNIT+PL are the
consistent controls. Web Свод2 must agree with these, not repeat that omission.
"""
import os
import posixpath
import re
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import datetime, timedelta
from zipfile import ZipFile

import pytest

import pl_report as pr

NS = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'


@pytest.fixture(scope='module')
def reference_workbook():
    filename = os.getenv('BONUS_REFERENCE_WORKBOOK')
    if not filename:
        pytest.skip('Set BONUS_REFERENCE_WORKBOOK to run the external Excel reconciliation')
    with ZipFile(filename) as book:
        strings = []
        with book.open('xl/sharedStrings.xml') as stream:
            for _, element in ET.iterparse(stream, events=('end',)):
                if element.tag == NS + 'si':
                    strings.append(''.join(t.text or '' for t in element.iter(NS + 't')))
                    element.clear()
        rels = {r.attrib['Id']: r.attrib['Target'] for r in ET.fromstring(book.read('xl/_rels/workbook.xml.rels'))}
        sheets = {}
        for sheet in ET.fromstring(book.read('xl/workbook.xml')).find(NS + 'sheets'):
            target = rels[sheet.attrib['{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id']]
            sheets[sheet.attrib['name']] = target.lstrip('/') if target.startswith('/') else posixpath.normpath('xl/' + target)

        def sheet_rows(name):
            with book.open(sheets[name]) as stream:
                for _, element in ET.iterparse(stream, events=('end',)):
                    if element.tag != NS + 'row':
                        continue
                    cells = {}
                    for cell in element.findall(NS + 'c'):
                        value = cell.findtext(NS + 'v')
                        if value is not None and cell.get('t') == 's':
                            value = strings[int(value)]
                        cells[cell.attrib['r']] = value
                    yield int(element.attrib['r']), cells
                    element.clear()

        totals = defaultdict(lambda: defaultdict(pr._empty_months))
        for rn, cells in sheet_rows('base_факт'):
            row = {re.sub(r'\d+', '', key): value for key, value in cells.items()}
            if rn == 4:
                assert (row['C'], row['D'], row['R']) == ('Строка отчета', 'Период', 'п_ф')
            if rn <= 4 or not row.get('C') or not row.get('D') or not row.get('T'):
                continue
            period = datetime(1899, 12, 30) + timedelta(days=float(row['D']))
            totals[period.year, row['R']][row['C']][period.month] += float(row['T']) / 1000
        controls = {name: dict(sheet_rows(name)) for name in ('Свод1', 'UNIT+PL')}
    return totals, controls


@pytest.mark.parametrize('name', ['Свод1', 'UNIT+PL'])
def test_all_monthly_and_mixed_annual_controls(reference_workbook, monkeypatch, name):
    totals, controls = reference_workbook
    monkeypatch.setattr(pr, '_fetch_year', lambda year, pf, allocation='all': totals[year, pf])
    monkeypatch.setattr(pr, '_fetch_statya3_detail', lambda *args: {})
    monkeypatch.setattr(pr, '_project_hierarchy', lambda *args: [])
    monkeypatch.setattr(pr, '_project_hierarchy_gm', lambda *args: [])
    sheet = controls[name]
    cells = {key: value for row in sheet.values() for key, value in row.items()}
    row_numbers = ([53, 56, 58, 60, 61, 62, 63, 64, 65, 66, 69, 77, 79] if name == 'Свод1'
                   else [53, 56, 57, 58, 59, 60, 61, 62, 63, 64, 67, 75, 77])
    labels = ['ПРИБЫЛЬ', *pr.BONUS_ACCRUAL_LINES, 'Начисление бонусов',
              *pr.BONUS_PAYMENT_LINES, 'Оплата бонусов', *pr.BONUS_REVERSAL_LINES,
              'Сторно начислений бонусов', pr.INVESTMENT_LINE,
              'Итого финансирование', '💰 ЧИСТАЯ ПРИБЫЛЬ / КЭШ ФЛОУ']
    group = defaultdict(float)
    checked = 0
    for cell, raw in sheet[5].items():
        col = re.sub(r'\d+', '', cell)
        pf = cells.get(col + '6')
        if pf not in ('факт', 'план', 'прогноз'):
            continue
        serial = float(raw)
        annual = serial < 10000  # Year summary cell, not an Excel date serial.
        if not annual:
            period = datetime(1899, 12, 30) + timedelta(days=serial)
            svod = pr.svod1(period.year, pf)
            svod2 = pr.svod2(period.year, pf)
            rows = {r['label']: r for r in svod['rows']}
            rows2 = {r['label']: r for r in svod2['rows']}
        for label, rn in zip(labels, row_numbers):
            expected = float(cells[col + str(rn)] or 0)
            actual = group[label] if annual else rows[label]['vals'][period.month - 1]
            assert actual == pytest.approx(expected, abs=1e-7, rel=0), f'{name}!{col}{rn}: {label}'
            if not annual:
                assert rows2[label]['vals'][period.month - 1] == pytest.approx(expected, abs=1e-7, rel=0)
                group[label] += actual
            checked += 1
        if annual:
            group.clear()
    assert checked == 65 * len(labels)  # 60 monthly columns + 5 annual, incl. mixed fact/forecast.
