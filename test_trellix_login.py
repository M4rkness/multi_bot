"""Local browser regression: no Trellix/network or real credentials."""
import os
import unittest
from unittest.mock import patch

from trellix_report import wait_for_login


@unittest.skipUnless(os.getenv('TEST_BROWSER_LOGIN') == '1', 'Local Firefox test is opt-in')
class LoginBrowserTests(unittest.TestCase):
    def test_delayed_nested_form_submits_once(self):
        from selenium import webdriver
        from selenium.webdriver.firefox.options import Options
        from selenium.webdriver.firefox.service import Service
        options = Options()
        options.add_argument('-headless')
        driver = webdriver.Firefox(options=options, service=Service('/usr/bin/geckodriver'))
        try:
            driver.get('about:blank')
            driver.execute_script('''
              const outer = document.createElement('iframe'); document.body.append(outer);
              const inner = outer.contentDocument.createElement('iframe'); outer.contentDocument.body.append(inner);
              const doc = inner.contentDocument;
              setTimeout(() => {
                doc.body.innerHTML = '<form><input name="orion.user.name"><input type="password"><button type="submit">Login</button></form>';
                inner.contentWindow.submissions = 0;
                doc.querySelector('form').onsubmit = e => {
                  e.preventDefault();
                  inner.contentWindow.submissions++;
                  inner.contentWindow.values = [...doc.querySelectorAll('input')].map(e => e.value);
                  doc.body.innerHTML = 'Dashboard';
                  inner.contentWindow.Highcharts = {charts:[{}]};
                };
              }, 1200);
            ''')
            with patch.dict(os.environ, {'TRELLIX_USERNAME': 'fixture-user', 'TRELLIX_PASSWORD': 'fixture-pass', 'TRELLIX_LOGIN_WAIT': '15'}):
                wait_for_login(driver)
                wait_for_login(driver)  # existing authenticated session
            state = driver.execute_script('const w=document.querySelector("iframe").contentDocument.querySelector("iframe").contentWindow; return [w.submissions,w.values];')
            self.assertEqual(state, [1, ['fixture-user', 'fixture-pass']])
        finally:
            driver.quit()


if __name__ == '__main__':
    unittest.main()
