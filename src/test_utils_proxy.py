import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src import utils


class FakeOptions:
    def __init__(self):
        self.arguments = []
        self.page_load_strategy = None

    def add_argument(self, argument):
        self.arguments.append(argument)


class FakeDriver:
    def __init__(self, quit_error=None):
        self.quit_error = quit_error
        self.quit_calls = 0

    def quit(self):
        self.quit_calls += 1
        if self.quit_error is not None:
            raise self.quit_error


class ProxyExtensionTests(unittest.TestCase):
    def _launch(self, chrome, proxy):
        with mock.patch.object(utils.uc, 'ChromeOptions', FakeOptions), \
             mock.patch.object(utils.uc, 'Chrome', chrome), \
             mock.patch.object(utils, 'get_config_headless', return_value=False), \
             mock.patch.object(utils, 'get_chrome_exe_path', return_value='/chrome'), \
             mock.patch.object(utils.os.path, 'exists', return_value=True):
            return utils.get_webdriver(proxy)

    def test_authenticated_proxy_keeps_serialized_extension_until_quit(self):
        with tempfile.TemporaryDirectory() as parent:
            extension_dir = Path(parent, 'proxy-extension')
            extension_dir.mkdir()
            password = 'pass"word\\line\nnext'
            proxy = {
                'url': 'http://url-user:url-password@proxy.example',
                'username': 'proxy"user',
                'password': password,
            }
            chrome_options = []

            def chrome(*, options, **_kwargs):
                chrome_options.append(options)
                self.assertTrue((extension_dir / 'manifest.json').is_file())
                self.assertTrue((extension_dir / 'background.js').is_file())
                return FakeDriver()

            real_rmtree = shutil.rmtree
            with mock.patch.object(utils.tempfile, 'mkdtemp', return_value=str(extension_dir)), \
                 mock.patch.object(utils.shutil, 'rmtree', side_effect=real_rmtree) as rmtree:
                driver = self._launch(chrome, proxy)
                self.assertTrue(extension_dir.exists())
                rmtree.assert_not_called()

                background_js = (extension_dir / 'background.js').read_text()
                self.assertIn(json.dumps(password), background_js)
                self.assertIn('if (!details.isProxy)', background_js)
                self.assertIn("['asyncBlocking']", background_js)
                self.assertIn('callback({', background_js)
                self.assertEqual(
                    '--proxy-server=http://proxy.example:80',
                    next(argument for argument in chrome_options[0].arguments if argument.startswith('--proxy-server=')),
                )
                self.assertNotIn('url-password', ' '.join(chrome_options[0].arguments))

                driver.quit()

            self.assertFalse(extension_dir.exists())
            rmtree.assert_called_once_with(str(extension_dir), ignore_errors=True)

    def test_extension_is_removed_when_chrome_startup_fails(self):
        with tempfile.TemporaryDirectory() as parent:
            extension_dir = Path(parent, 'proxy-extension')
            extension_dir.mkdir()
            real_rmtree = shutil.rmtree
            with mock.patch.object(utils.tempfile, 'mkdtemp', return_value=str(extension_dir)), \
                 mock.patch.object(utils.shutil, 'rmtree', side_effect=real_rmtree) as rmtree:
                with self.assertRaisesRegex(RuntimeError, 'startup failed'):
                    self._launch(mock.Mock(side_effect=RuntimeError('startup failed')), {
                        'url': 'socks5://proxy.example', 'username': 'user', 'password': 'password'
                    })

            self.assertFalse(extension_dir.exists())
            rmtree.assert_called_once_with(str(extension_dir), ignore_errors=True)

    def test_extension_is_removed_when_quit_fails_and_not_repeated(self):
        with tempfile.TemporaryDirectory() as parent:
            extension_dir = Path(parent, 'proxy-extension')
            extension_dir.mkdir()
            driver = FakeDriver(RuntimeError('quit failed'))
            real_rmtree = shutil.rmtree
            with mock.patch.object(utils.tempfile, 'mkdtemp', return_value=str(extension_dir)), \
                 mock.patch.object(utils.shutil, 'rmtree', side_effect=real_rmtree) as rmtree:
                launched = self._launch(mock.Mock(return_value=driver), {
                    'url': 'http://proxy.example', 'username': 'user', 'password': 'password'
                })
                with self.assertRaisesRegex(RuntimeError, 'quit failed'):
                    launched.quit()
                with self.assertRaisesRegex(RuntimeError, 'quit failed'):
                    launched.quit()

            self.assertFalse(extension_dir.exists())
            self.assertEqual(2, driver.quit_calls)
            rmtree.assert_called_once_with(str(extension_dir), ignore_errors=True)

    def test_unauthenticated_proxy_uses_sanitized_proxy_server(self):
        driver = FakeDriver()
        chrome_options = []

        def chrome(*, options, **_kwargs):
            chrome_options.append(options)
            return driver

        self._launch(chrome, {'url': 'https://user:password@proxy.example'})
        self.assertIn('--proxy-server=https://proxy.example:443', chrome_options[0].arguments)
        self.assertNotIn('--load-extension', ' '.join(chrome_options[0].arguments))

    def test_proxy_default_ports(self):
        self.assertEqual('http://proxy.example:80', utils.get_proxy_server_url('http://proxy.example'))
        self.assertEqual('https://proxy.example:443', utils.get_proxy_server_url('https://proxy.example'))
        self.assertEqual('socks5://proxy.example:1080', utils.get_proxy_server_url('socks5://proxy.example'))


if __name__ == '__main__':
    unittest.main()
