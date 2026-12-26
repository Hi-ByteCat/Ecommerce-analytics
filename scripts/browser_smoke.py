"""Launch a temporary application and verify the real browser workflow."""
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.request import urlopen
from playwright.sync_api import sync_playwright, expect


def navigate(page, view, visible_selector):
    button = page.locator(f'[data-nav="{view}"]')
    expect(button).to_be_visible()
    button.click()
    expect(page.locator(visible_selector)).to_be_visible()


def check_mobile_width(page):
    page.wait_for_function("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve(true))))")
    width = page.evaluate('document.documentElement.scrollWidth')
    assert width <= 390, (width, page.evaluate("""Array.from(document.querySelectorAll('body *'))
        .filter(el => el.getBoundingClientRect().right > 390)
        .map(el => [el.tagName, el.id, el.getAttribute('class'), el.getBoundingClientRect().right]).slice(0, 15)"""))


root = Path(__file__).resolve().parents[1]
with tempfile.TemporaryDirectory(prefix='analytics-browser-') as folder:
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    env = {**os.environ, 'DATABASE_URL': f'sqlite:///{folder}/test.db', 'SETUP_TOKEN': 'browser-test-setup'}
    with open(Path(folder)/'server.log', 'w+') as log:
        process = subprocess.Popen([sys.executable, '-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', str(port)], cwd=root, env=env, stdout=log, stderr=log)
        try:
            base = f'http://127.0.0.1:{port}'
            for _ in range(100):
                try:
                    urlopen(base+'/api/health', timeout=1).close()
                    break
                except OSError:
                    if process.poll() is not None:
                        log.seek(0)
                        raise RuntimeError(log.read())
                    time.sleep(.1)
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page(viewport={'width':1280,'height':1000})
                errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.goto(base)
                page.locator('#auth summary').click()
                page.locator('#setup [name=setup_token]').fill('browser-test-setup')
                page.locator('#setup [name=username]').fill('admin')
                page.locator('#setup [name=password]').fill('browser-password-123')
                page.locator('#setup button').click()
                expect(page.locator('#notice')).to_contain_text('初始化完成')
                page.locator('#login [name=username]').fill('admin')
                page.locator('#login [name=password]').fill('browser-password-123')
                page.locator('#login button').click()
                expect(page.locator('#workspace')).to_be_visible()
                navigate(page, 'sources', '#demo')
                page.locator('#demo').click()
                expect(page.locator('#source option')).to_have_count(1)
                navigate(page, 'query', '#query')
                page.locator('#query button').click()
                expect(page.locator('#execute')).to_be_visible()
                page.locator('#query [name=channel]').fill('网页')
                expect(page.locator('#execute')).to_be_hidden()
                page.locator('#query [name=channel]').fill('')
                page.locator('#query button').click()
                expect(page.locator('#plan')).to_contain_text('支付金额')
                page.locator('#execute').click()
                expect(page.locator('#result')).to_contain_text('300.00')
                expect(page.locator('#history tr')).to_have_count(1)
                navigate(page, 'sources', '#import')
                page.locator('#import [name=name]').fill('CSV 导入')
                page.locator('#import [name=file]').set_input_files(root/'examples/orders.csv')
                page.locator('#import [name=refund_file]').set_input_files(root/'examples/refunds.csv')
                page.locator('#import button').click()
                expect(page.locator('#source option')).to_have_count(2)
                navigate(page, 'overview', '#overview-source')
                page.locator('#overview-source').select_option(label='CSV 导入')
                page.locator('#overview-months').select_option('3')
                expect(page.locator('#kpi-payment')).to_contain_text('300.00')
                expect(page.locator('#kpi-refund')).to_contain_text('50.00')
                january = page.locator('#trend-chart').get_by_role('button', name='2026年1月，支付金额¥300.00，退款金额¥10.01')
                january.focus()
                expect(page.locator('.ov-chart-tip')).to_be_visible()
                expect(page.locator('.ov-chart-tip')).to_contain_text('¥10.01')
                for channel, amount in [('移动端', '¥200.00'), ('网页', '¥100.00')]:
                    row = page.locator('#channel-chart li').filter(has_text=channel)
                    expect(row).to_contain_text(amount)
                navigate(page, 'query', '#query')
                expect(page.locator('#history')).to_contain_text('演示订单')
                page.locator('#source').select_option(label='CSV 导入')
                page.locator('#query [name=metric]').select_option('refund_amount')
                page.locator('#query [name=start_date]').fill('2026-02-01')
                page.locator('#query [name=end_date]').fill('2026-02-01')
                page.locator('#query button').click()
                expect(page.locator('#plan')).to_contain_text('退款发生日')
                page.locator('#execute').click()
                expect(page.locator('#result')).to_contain_text('39.99')
                navigate(page, 'reconcile', '#reconcile')
                page.locator('#bill-source').select_option(label='CSV 导入')
                csv_source = page.locator('#bill-source').input_value()
                page.locator('#reconcile [name=bill]').set_input_files(root/'examples/channel-bill.csv')
                page.locator('#reconcile button').click()
                expect(page.locator('#bill-summary')).to_contain_text('差额 2.00 元')
                expect(page.locator('#bill-rows')).to_contain_text('待核对')
                expect(page.locator('#bill-rows')).to_contain_text('金额不符')
                reports = page.locator('#bill-history tr')
                expect(reports).to_have_count(1)
                first_report = page.locator('#bill-summary').inner_text()
                page.locator('#reconcile [name=start_date]').fill('2026-01-31')
                page.locator('#reconcile [name=end_date]').fill('2026-01-31')
                page.locator('#reconcile [name=bill]').set_input_files({
                    'name': 'january.csv', 'mimeType': 'text/csv',
                    'buffer': b'order_id,refund_id,refund,refund_day\ndemo-001,R-01,10.01,2026-01-31\n',
                })
                page.locator('#reconcile button').click()
                expect(page.locator('#bill-summary')).to_contain_text('系统 10.01 元')
                expect(page.locator('#bill-summary')).to_contain_text('2026-01-31 至 2026-01-31')
                expect(page.locator('#bill-rows tr')).to_have_count(0)
                expect(reports).to_have_count(2)
                page.locator('#bill-source').select_option(label='演示订单')
                expect(page.locator('#bill-result')).to_be_hidden()
                expect(page.locator('#bill-history-empty')).to_be_visible()
                expect(reports).to_have_count(0)
                page.locator('#bill-source').select_option(label='CSV 导入')
                expect(reports).to_have_count(2)
                reports.last.get_by_role('button').click()
                expect(page.locator('#bill-summary')).to_have_text(first_report)
                expect(page.locator('#bill-rows')).to_contain_text('金额不符')
                navigate(page, 'audit', '#audit-refresh')
                page.locator('#audit-refresh').click()
                expect(page.locator('#audit tr').first).to_be_visible()

                # Seed a second page through the API, then page through the actual table.
                login = page.request.post(base + '/api/login', data={
                    'username': 'admin', 'password': 'browser-password-123',
                })
                assert login.ok, login.text()
                headers = {'Authorization': 'Bearer ' + login.json()['access_token']}
                for index in range(20):
                    plan = page.request.post(base + '/api/previews', headers=headers, data={
                        'source_id': 1, 'metric': 'paid_orders',
                        'start_date': '2026-01-01', 'end_date': '2026-01-31',
                    })
                    assert plan.ok, plan.text()
                    result = page.request.post(
                        base + '/api/previews/' + plan.json()['id'] + '/execute', headers=headers,
                    )
                    assert result.ok, result.text()
                    report = page.request.post(
                        base + f'/api/sources/{csv_source}/reconciliations', headers=headers,
                        data={'csv_text': f'order_id,refund_id,refund\ndemo-001,R-01,{index + 100}.00\n'},
                    )
                    assert report.ok, report.text()
                navigate(page, 'query', '#refresh')
                page.locator('#refresh').click()
                expect(page.locator('#history tr')).to_have_count(20)
                page.locator('#history-more').click()
                expect(page.locator('#history tr')).to_have_count(22)
                expect(page.locator('#history-more')).to_be_hidden()
                expect(page.locator('#history tr').last).to_contain_text('300.00')
                navigate(page, 'reconcile', '#reconcile')
                page.locator('#bill-source').select_option(label='演示订单')
                page.locator('#bill-source').select_option(label='CSV 导入')
                expect(reports).to_have_count(20)
                page.locator('#bill-history-more').click()
                expect(reports).to_have_count(22)
                expect(page.locator('#bill-history-more')).to_be_hidden()
                reports.last.get_by_role('button').click()
                expect(page.locator('#bill-summary')).to_have_text(first_report)
                navigate(page, 'overview', '#overview-source')
                expect(page.locator('#kpi-payment')).to_contain_text('300.00')
                (root/'artifacts').mkdir(exist_ok=True)
                page.screenshot(path=root/'artifacts/workbench.png', full_page=True)
                page.set_viewport_size({'width':390,'height':844})
                check_mobile_width(page)
                navigate(page, 'users', '#user')
                check_mobile_width(page)
                page.locator('#user [name=username]').fill('viewer')
                page.locator('#user [name=password]').fill('browser-viewer-123')
                page.locator('#user [name=sources]').fill('1')
                page.locator('#user button').click()
                expect(page.locator('#users')).to_contain_text('viewer')
                page.locator('#logout').click()
                expect(page.locator('#auth')).to_be_visible()
                page.locator('#login [name=username]').fill('viewer')
                page.locator('#login [name=password]').fill('browser-viewer-123')
                page.locator('#login button').click()
                expect(page.locator('#workspace')).to_be_visible()
                for view in ('sources', 'reconcile', 'users', 'audit'):
                    expect(page.locator(f'[data-nav="{view}"]')).to_be_hidden()
                navigate(page, 'overview', '#overview-source')
                expect(page.locator('#overview-source option')).to_have_count(1)
                expect(page.locator('#overview-source option')).to_have_text('演示订单')
                navigate(page, 'query', '#query')
                expect(page.locator('#history tr')).to_have_count(0)
                expect(reports).to_have_count(0)
                expect(page.locator('#bill-summary')).to_be_empty()
                assert not errors, errors
                browser.close()
                print('PASS browser: setup, login, demo, filtered overview, preview invalidation, execute, history pagination, audit, multi-day refund CSV import, billing period, historical report selection, source and session switching, mobile navigation, logout')
        finally:
            process.terminate()
            process.wait(timeout=10)
