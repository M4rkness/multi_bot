"""Чтение Trellix без изменения сетевых подключений и запуска sudo."""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import time
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo


def norm(value):
    return re.sub(r"\s+", " ", str(value or "")).casefold().replace("ё", "е").strip()


def number(value):
    if isinstance(value, bool):
        raise ValueError("Логическое значение вместо счётчика Trellix")
    try:
        result = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"Некорректный счётчик Trellix: {value!r}") from None
    if not math.isfinite(result) or result < 0 or not result.is_integer():
        raise ValueError(f"Счётчик Trellix должен быть целым неотрицательным: {value!r}")
    return int(result)


def validate_stats(data, mode):
    values = {key: number(data[key]) for key in ("fixed", "blocked", "deleted")}
    allowed = values["fixed"] - values["blocked"] - (values["deleted"] if mode == "separate-deleted" else 0)
    if allowed < 0:
        raise ValueError("Показатели Trellix противоречат друг другу: Allowed < 0")
    if "allowed" in data and number(data["allowed"]) != allowed:
        raise ValueError("Переданный Allowed не совпадает с выбранной формулой")
    if values["deleted"] > values["fixed"]:
        raise ValueError("Deleted больше общего числа событий Trellix")
    return dict(values, allowed=allowed, allowed_mode=mode)


def calculate_stats(charts, day, mode="original"):
    def select(env, default):
        wanted = norm(os.getenv(env, default))
        found = [chart for chart in charts if wanted in norm(chart.get("title"))]
        if len(found) != 1:
            titles = [chart.get("title", "<без названия>") for chart in charts]
            raise ValueError(f"Нужен ровно один график '{wanted}', найдено {len(found)}. Графики: {titles}")
        return found[0]
    categories = select("TRELLIX_EVENT_CHART_TITLE", "описания событий угроз за последние 24 часа")
    totals = select("TRELLIX_TOTAL_CHART_TITLE", "события угроз за последние 2 недели")
    blocked = deleted = 0
    category_seen = set()
    for series in categories.get("series", []):
        for point in series.get("points", []):
            label = norm(point.get("name") or point.get("category"))
            if not label or label in category_seen:
                raise ValueError("Пустые/повторяющиеся категории Trellix: требуется проверка графика")
            category_seen.add(label)
            value = number(point.get("y"))
            if "зараженный файл удален" in label:
                deleted += value
            elif "не заблокировано" not in label:
                blocked += value
    if not category_seen:
        raise ValueError("График категорий Trellix пуст")
    tz = ZoneInfo(os.getenv("REPORT_TIMEZONE", os.getenv("TELEGRAM_TIMEZONE", "Asia/Almaty")))
    total = 0
    found = False
    last_times = set()
    for series in totals.get("series", []):
        points = series.get("points", [])
        if not points:
            raise ValueError("Пустая серия временного графика Trellix")
        def stamp(point):
            value = point.get("x", point.get("category"))
            if not isinstance(value, (int, float)) or value < 100_000_000_000:
                raise ValueError("Ожидается время точки Trellix в миллисекундах Unix")
            return value
        latest = max(points, key=stamp)
        timestamp = stamp(latest)
        if datetime.fromtimestamp(timestamp / 1000, tz).date() != day:
            raise ValueError("Последняя точка Trellix не относится к дате отчёта")
        last_times.add(timestamp)
        total += number(latest.get("y"))
        found = True
    if not found or len(last_times) != 1:
        raise ValueError("Серии временного графика Trellix не согласованы")
    return validate_stats(dict(fixed=total, blocked=blocked, deleted=deleted), mode)


def read_trellix_json(path, day, mode="original"):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if data.get("report_date") != day.isoformat():
        raise ValueError("Дата снимка Trellix не совпадает с датой отчёта")
    if "charts" in data:
        return calculate_stats(data["charts"], day, mode)
    return validate_stats(data["stats"], mode)


CHART_HELPERS = """
const knownTitles = [
 'Threat Event Descriptions in the Last 24 Hours',
 'Threat Events in the Last 2 Weeks',
 'Most Numerous Threat Event Descriptions',
 'Threat Events by System Tree Group',
 'Описания событий угроз за последние 24 часа',
 'События угроз за последние 2 недели'
];
function panelTitle(chart) {
 const own = (chart.title && chart.title.textStr) ||
   (chart.options && chart.options.title && chart.options.title.text);
 if (own) return own;
 let node = chart.renderTo || chart.container;
 for (let depth = 0; node && depth < 30; depth++) {
   const text = String(node.innerText || node.textContent || '').replace(/\\s+/g, ' ').toLowerCase();
   const matches = knownTitles.filter(t => text.includes(t.toLowerCase()));
   if (matches.length === 1) return matches[0];
   if (matches.length > 1) return '';
   if (node.parentElement) node = node.parentElement;
   else {
     try { node = node.ownerDocument.defaultView.frameElement; }
     catch (_) { return ''; }
   }
 }
 return '';
}
"""

EXTRACT = CHART_HELPERS + """
const H = window.Highcharts;
if (!H || !Array.isArray(H.charts)) return [];
return H.charts.filter(Boolean).map(c => ({
  title: panelTitle(c),
  series: (c.series || []).filter(s => !s.options.isInternal).map(s => ({
    name: s.name,
    points: (s.points || []).map(p => ({name:p.name, category:p.category, x:p.x, y:p.y}))
  }))
}));
"""

CLICK_LATEST_POINT = CHART_HELPERS + """
const H = window.Highcharts;
if (!H || !Array.isArray(H.charts)) return null;
const candidates = H.charts.filter(Boolean).map(c => ({
  chart: c, title: panelTitle(c).toLowerCase(),
  points: (c.series || []).flatMap(s => (s.points || []).filter(p =>
    Number.isFinite(Number(p.x)) && Number(p.x) >= 100000000000))
})).filter(x => x.points.length >= 5);
if (!candidates.length) return null;
const named = candidates.filter(c => c.title.includes('threat events in the last 2 weeks') ||
 c.title.includes('события угроз за последние 2 недели'));
const selected = named.length ? named : candidates;
if (selected.length !== 1) return {error:'Найдено несколько временных графиков; нужная панель не определена'};
const point = selected[0].points.reduce((a, b) => Number(a.x) >= Number(b.x) ? a : b);
if (typeof point.firePointEvent === 'function') point.firePointEvent('click');
else if (point.graphic && point.graphic.element) point.graphic.element.dispatchEvent(
  new MouseEvent('click', {bubbles:true, cancelable:true, view:window}));
else return {error:'У последней точки нет обработчика клика'};
return {x:Number(point.x), y:Number(point.y)};
"""

EXTRACT_RESULT_TABLES = """
const result = [];
for (const table of document.querySelectorAll('table')) {
  const headers = [...table.querySelectorAll('thead th')].map(x => x.innerText.trim());
  let resolved = headers;
  if (!resolved.length) {
    const first = table.querySelector('tr');
    resolved = first ? [...first.querySelectorAll('th,td')].map(x => x.innerText.trim()) : [];
  }
  const rows = [...table.querySelectorAll('tbody tr')].map(tr =>
    [...tr.querySelectorAll('td')].map(x => x.innerText.trim()));
  if (resolved.length) result.push({headers:resolved, rows});
}
for (const grid of document.querySelectorAll('[role="grid"]')) {
  const headers = [...grid.querySelectorAll('[role="columnheader"]')].map(x => x.innerText.trim());
  const rows = [...grid.querySelectorAll('[role="row"]')].map(row =>
    [...row.querySelectorAll('[role="gridcell"]')].map(x => x.innerText.trim())).filter(x => x.length);
  if (headers.length) result.push({headers, rows});
}
return result;
"""

CLICK_NEXT_PAGE = r"""
const nodes = [...document.querySelectorAll('button,a,input,img,[role="button"]')];
const next = nodes.find(el => {
  const text = [el.innerText, el.value, el.title, el.getAttribute('aria-label'), el.alt]
    .filter(Boolean).join(' ').trim().toLowerCase();
  const disabled = el.disabled || el.getAttribute('aria-disabled') === 'true' ||
    /disabled/.test(String(el.className || '').toLowerCase());
  return !disabled && /(^|\s)(next|следующая|далее)(\s|$)/i.test(text) && el.offsetParent !== null;
});
if (!next) return false;
(next.closest('button,a,[role="button"]') || next).click();
return true;
"""


def received_date(value, order="mdy"):
    """Extract a calendar date from an ePO Event Received Time cell."""
    text = str(value or "").strip()
    iso = re.search(r"\b(\d{4})-(\d{1,2})-(\d{1,2})(?=\D|$)", text)
    if iso:
        return date(int(iso.group(1)), int(iso.group(2)), int(iso.group(3)))
    local = re.search(r"\b(\d{1,2})[./](\d{1,2})[./](\d{4}|\d{2})(?=\D|$)", text)
    if not local:
        return None
    first, second, year = map(int, local.groups())
    year += 2000 if year < 100 else 0
    month, day = (first, second) if order == "mdy" else (second, first)
    try:
        return date(year, month, day)
    except ValueError:
        return None


READ_DRILLDOWN_SUMMARY = """
const visible = el => el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden';
const busy = document.readyState !== 'complete' ||
 [...document.querySelectorAll('[aria-busy="true"],.loading-mask,.x-mask-loading,.dijitProgressBarIndeterminate')].some(visible);
return {text: document.body ? document.body.innerText : '', busy};
"""


def drilldown_summary(text, day):
    """Accept the server's full result count only for a dated drill-down."""
    months = {name.casefold(): index for index, name in enumerate(
        ('January', 'February', 'March', 'April', 'May', 'June', 'July',
         'August', 'September', 'October', 'November', 'December'), 1)}
    dates = set()
    for line in text.splitlines():
        if 'threat events in the last 2 weeks' not in norm(line):
            continue
        match = re.search(r'(?:->|→)\s*([A-Za-z]+)\s+(\d{1,2}),\s*(\d{4})', line)
        if match and match[1].casefold() in months:
            dates.add(date(int(match[3]), months[match[1].casefold()], int(match[2])))
    if not dates:
        return None
    if dates != {day}:
        available = ', '.join(sorted(d.isoformat() for d in dates))
        raise RuntimeError(f'Trellix открыл выборку за {available}, нужна {day.isoformat()}. '
                           'Последняя точка графика относится к другому дню.')
    if 'event received time' not in norm(text):
        return None
    counts = set()
    for match in re.finditer(r'^\s*(\d+(?:[,\u00a0 ]\d{3})*)\s+items\s*$', text, re.MULTILINE | re.IGNORECASE):
        counts.add(int(re.sub(r'[,\s]', '', match[1])))
    if len(counts) > 1:
        raise RuntimeError('Trellix: несколько разных счётчиков items, итог неоднозначен')
    return next(iter(counts)) if counts else None


def wait_drilldown_count(driver, By, day, before_handles, expected_count=None):
    started = time.monotonic()
    deadline = started + float(os.getenv('TRELLIX_DRILLDOWN_WAIT', '120'))
    next_report = 0.0
    contexts_seen = 0
    previous, stable_since = None, started

    def scan(depth=0):
        nonlocal contexts_seen
        contexts_seen += 1
        state = driver.execute_script(READ_DRILLDOWN_SUMMARY) or {}
        if state.get('busy'):
            return None
        text = state.get('text', '')
        result = drilldown_summary(text, day)
        if result is not None:
            # Initial zero is rendered before rows arrive. Confirm a real empty
            # result explicitly, and never accept it against a nonzero point.
            if result == 0 and (expected_count != 0 or not re.search(
                    r'no (?:items|records|results|data)|нет (?:записей|данных)', text, re.IGNORECASE)):
                return None
            return result
        if depth < 5:
            for frame in driver.find_elements(By.CSS_SELECTOR, 'iframe,frame'):
                driver.switch_to.frame(frame)
                try:
                    result = scan(depth + 1)
                    if result is not None:
                        return result
                finally:
                    driver.switch_to.parent_frame()
        return None

    while time.monotonic() < deadline:
        new_handles = set(driver.window_handles) - before_handles
        if len(new_handles) == 1:
            driver.switch_to.window(next(iter(new_handles)))
        driver.switch_to.default_content()
        contexts_seen = 0
        try:
            count = scan()
        except RuntimeError:
            raise
        except Exception as exc:
            # Frames can be replaced during navigation. Retry only browser errors.
            from selenium.common.exceptions import WebDriverException
            if not isinstance(exc, WebDriverException):
                raise
            count = None
        finally:
            driver.switch_to.default_content()
        now = time.monotonic()
        if count is None or count != previous:
            stable_since = now
            previous = count
        if count is not None and now - stable_since >= 5 and now - started >= 10:
            print(f'Trellix: выборка за {day:%d.%m.%Y}; итог списка {count} items. Переход к отчёту.', flush=True)
            return count
        if now >= next_report:
            print(f'Trellix: ожидаю загрузку и устойчивый счётчик; текущий итог: {count if count is not None else "ещё не подтверждён"}; '
                  f'осталось {max(0, int(deadline-now))} сек.', flush=True)
            next_report = now + 5
        time.sleep(1)
    raise RuntimeError('Trellix: список открыт, но не подтверждены дата выборки и итоговый счётчик items. '
                       'Частичные видимые строки не использованы как общий итог.')


def collect_today_from_drilldown(driver, By, day):
    before_handles = set(driver.window_handles)
    click_result = None
    driver.switch_to.default_content()
    contexts = [None] + driver.find_elements(By.TAG_NAME, "iframe")
    for frame in contexts:
        try:
            driver.switch_to.default_content()
            if frame is not None:
                driver.switch_to.frame(frame)
            click_result = driver.execute_script(CLICK_LATEST_POINT)
            if click_result:
                break
        except Exception:
            continue
    driver.switch_to.default_content()
    if not click_result:
        raise RuntimeError("Не удалось нажать последнюю точку графика Trellix")
    if click_result.get("error"):
        raise RuntimeError(click_result["error"])
    print(f"Trellix: нажата последняя точка графика, значение {click_result.get('y')}; ожидаю список инцидентов.")
    return wait_drilldown_count(driver, By, day, before_handles, expected_count=click_result.get('y'))


def wait_for_login(driver):
    """Wait for delayed/nested ePO forms; submit credentials at most once."""
    from selenium.webdriver.common.by import By
    from selenium.webdriver.common.keys import Keys
    from selenium.common.exceptions import StaleElementReferenceException, NoSuchFrameException
    username = os.getenv('TRELLIX_USERNAME', '').strip()
    password = os.getenv('TRELLIX_PASSWORD', '')
    if bool(username) != bool(password):
        raise ValueError('Заполните TRELLIX_USERNAME и TRELLIX_PASSWORD вместе')
    deadline = time.monotonic() + float(os.getenv('TRELLIX_LOGIN_WAIT', '90'))
    submitted = False
    next_report = 0

    def visible(selector, root=None):
        return next((el for el in (root or driver).find_elements(By.CSS_SELECTOR, selector)
                     if el.is_displayed() and el.is_enabled()), None)

    def inspect(depth=0):
        nonlocal submitted
        field = visible(os.getenv('TRELLIX_PASSWORD_SELECTOR', "input[type='password']"))
        if field is not None:
            if submitted:
                return False
            if not username:
                raise RuntimeError('Форма входа Trellix найдена; заполните TRELLIX_USERNAME и TRELLIX_PASSWORD в .env')
            selectors = [os.getenv('TRELLIX_USERNAME_SELECTOR', ''),
                "input[name='orion.user.name']", "input[name='j_username']",
                "input[name='username']", "input[name='userName']", "input[id='username']",
                "input[id='userName']", "input[autocomplete='username']", "input[type='email']"]
            forms = field.find_elements(By.XPATH, 'ancestor::form[1]')
            root = forms[0] if forms else driver
            user_field = next((el for selector in selectors if selector
                               for el in [visible(selector, root)] if el is not None), None)
            if user_field is None:
                candidates = [el for el in root.find_elements(By.CSS_SELECTOR, "input[type='text'],input:not([type])")
                              if el.is_displayed() and el.is_enabled()]
                if len(candidates) == 1:
                    user_field = candidates[0]
            if user_field is None:
                return False
            user_field.clear()
            user_field.send_keys(username)
            field.clear()
            field.send_keys(password)
            if user_field.get_attribute('value') != username or field.get_attribute('value') != password:
                return False
            button = visible(os.getenv('TRELLIX_LOGIN_SELECTOR', "button[type='submit'],input[type='submit'],input[type='image']"), root)
            submitted = True
            if button is not None:
                button.click()
            else:
                field.send_keys(Keys.ENTER)
            print('Trellix: поля логина и пароля заполнены, форма отправлена.', flush=True)
            return False
        if driver.execute_script("return !!(window.Highcharts && (window.Highcharts.charts || []).some(Boolean));"):
            return True
        if depth < 5:
            for frame in driver.find_elements(By.CSS_SELECTOR, 'iframe,frame'):
                driver.switch_to.frame(frame)
                try:
                    if inspect(depth + 1):
                        return True
                finally:
                    driver.switch_to.parent_frame()
        return False

    while time.monotonic() < deadline:
        driver.switch_to.default_content()
        try:
            if inspect():
                print('Trellix: дашборд доступен, вход завершён.', flush=True)
                return
        except (StaleElementReferenceException, NoSuchFrameException):
            pass
        finally:
            driver.switch_to.default_content()
        if time.monotonic() >= next_report:
            print('Trellix: ' + ('ожидаю дашборд после входа' if submitted else 'ожидаю форму входа или действующую сессию') + '.', flush=True)
            next_report = time.monotonic() + 5
        time.sleep(1)
    raise RuntimeError('Trellix: вход не завершён. Проверьте форму в браузере, данные .env и необходимость второго фактора. '
                       'При нестандартной форме задайте TRELLIX_USERNAME_SELECTOR, TRELLIX_PASSWORD_SELECTOR, TRELLIX_LOGIN_SELECTOR.')


def collect_browser_stats(day, mode="original", processor=None):
    url = os.getenv("TRELLIX_URL", "").strip()
    if not url:
        raise ValueError("Укажите TRELLIX_URL или --trellix-json/--skip-trellix")
    parsed_url = urlparse(url)
    if parsed_url.scheme not in {"http", "https"} or not parsed_url.hostname or parsed_url.hostname in {"http", "https"}:
        raise ValueError("Некорректный TRELLIX_URL. Укажите полный URL панели Trellix в .env.")
    if day != datetime.now(ZoneInfo(os.getenv("REPORT_TIMEZONE", "Asia/Almaty"))).date():
        raise ValueError("Браузер собирает текущие показатели; для прошлой даты нужен --trellix-json")
    try:
        from selenium import webdriver
        from selenium.common.exceptions import WebDriverException
        from selenium.webdriver.chrome.options import Options as ChromeOptions
        from selenium.webdriver.chrome.service import Service as ChromeService
        from selenium.webdriver.firefox.options import Options as FirefoxOptions
        from selenium.webdriver.firefox.service import Service as FirefoxService
        from selenium.webdriver.common.by import By
    except ImportError as exc:
        raise RuntimeError("Установите requirements-report.txt для чтения Trellix через браузер") from exc
    browser = os.getenv("TRELLIX_BROWSER", "auto").strip().casefold()
    if browser == "auto":
        browser = "chrome" if any(shutil.which(name) for name in ("google-chrome", "chromium", "chromium-browser")) else "firefox"
    if browser not in {"chrome", "firefox"}:
        raise ValueError("TRELLIX_BROWSER должен быть auto, chrome или firefox")
    default_profile = Path.home() / ".config" / f"trellix-report-{browser}"
    profile = Path(os.getenv("TRELLIX_BROWSER_PROFILE", str(default_profile))).expanduser()
    profile.mkdir(parents=True, exist_ok=True)
    insecure = os.getenv("TRELLIX_ACCEPT_INSECURE_CERTS", "false").lower() == "true"
    headless = os.getenv("TRELLIX_HEADLESS", "false").lower() == "true"
    if browser == "chrome":
        options = ChromeOptions()
        options.add_argument("--user-data-dir=" + str(profile))
        if os.getenv("TRELLIX_CHROME_BINARY"):
            options.binary_location = os.environ["TRELLIX_CHROME_BINARY"]
        if headless:
            options.add_argument("--headless=new")
        options.set_capability("acceptInsecureCerts", insecure)
        service = ChromeService(executable_path=os.environ["TRELLIX_CHROMEDRIVER"]) if os.getenv("TRELLIX_CHROMEDRIVER") else ChromeService()
        driver = webdriver.Chrome(options=options, service=service)
    else:
        options = FirefoxOptions()
        options.add_argument("-profile")
        options.add_argument(str(profile))
        if os.getenv("TRELLIX_FIREFOX_BINARY"):
            options.binary_location = os.environ["TRELLIX_FIREFOX_BINARY"]
        if headless:
            options.add_argument("-headless")
        options.accept_insecure_certs = insecure
        service = FirefoxService(executable_path=os.environ["TRELLIX_GECKODRIVER"]) if os.getenv("TRELLIX_GECKODRIVER") else FirefoxService()
        driver = webdriver.Firefox(options=options, service=service)
    print(f"Trellix: открыт браузер {browser}.")
    try:
        driver.set_page_load_timeout(60)
        try:
            driver.get(url)
        except WebDriverException as exc:
            raise RuntimeError(
                f"Firefox не открыл Trellix {url}. Проверьте VPN, адрес и порт; "
                "подробности браузера: " + str(exc).splitlines()[0]
            ) from None
        wait_for_login(driver)
        print("Trellix: ожидаю дашборд и графики. VPN должен оставаться подключённым.")
        deadline = time.monotonic() + float(os.getenv("TRELLIX_BROWSER_WAIT", "180"))
        last_error = "Графики ещё не доступны"
        last_reported = ""
        next_report = 0.0
        while time.monotonic() < deadline:
            try:
                driver.switch_to.default_content()
                charts = driver.execute_script(EXTRACT) or []
                for frame in driver.find_elements(By.TAG_NAME, "iframe"):
                    try:
                        driver.switch_to.frame(frame)
                        charts.extend(driver.execute_script(EXTRACT) or [])
                    finally:
                        driver.switch_to.default_content()
                result = processor(charts) if processor else calculate_stats(charts, day, mode)
            except Exception as exc:
                last_error = str(exc)
                now = time.monotonic()
                if last_error != last_reported or now >= next_report:
                    remaining = max(0, int(deadline - now))
                    print(f"Trellix: данные пока не готовы: {last_error}. Осталось ожидания: {remaining} сек.", flush=True)
                    last_reported = last_error
                    next_report = now + 15
                time.sleep(2)
                continue
            # После перехода на список графики уже недоступны: ошибки этого
            # этапа должны завершить сбор, а не возвращать его к поиску графиков.
            if isinstance(result, dict) and result.pop("_needs_drilldown", False):
                result["total"] = collect_today_from_drilldown(driver, By, day)
                result["total_source"] = "Счётчик items в выборке за дату отчёта"
            return result
        raise RuntimeError("Не удалось получить согласованные показатели Trellix: " + last_error)
    finally:
        driver.quit()
