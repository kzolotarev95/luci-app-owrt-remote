"""The same signed local catalogue covers Hub HTML without changing proxy data."""
import json
from pathlib import Path
import unittest
from tests.hub_http_fixture import HubHttpFixture, hub, ROOT


class LanguageHttpTests(HubHttpFixture):
    def test_all_owned_html_has_local_assets_including_strict_file_manager_page(self):
        for route in ['/', '/file-manager/main/', '/router-updates/', '/router/main/xray-control', '/router/main/notes', '/donate/']:
            with self.subTest(route=route):
                body,headers=self.request(route)
                self.assertEqual(body.count(b'data-hub-language-assets'),1)
                self.assertIn(b'/hub-language/assets/ui.js',body)
                self.assertIn(b'/hub-language/assets/ui.css',body)
                self.assertNotIn(b'https://translate',body)
        body,headers=self.request('/file-manager/main/')
        self.assertIn("script-src 'self'",headers['Content-Security-Policy'])

    def test_dictionary_is_public_static_and_contains_all_three_languages(self):
        raw,headers=self.request('/hub-language/assets/ui.js',cookie=False)
        self.assertIn('العربية'.encode(),raw);self.assertIn('Русский'.encode(),raw)
        self.assertNotIn(b'__HUB_LANGUAGE_CATALOG__',raw)
        self.assertIn('Remember password'.encode(),raw)
        self.assertTrue(b'\\u0632' in raw)
        self.assertIn('text/javascript',headers['Content-Type'])
        self.assertNotIn(b'vless_uuid',raw)

    def test_proxy_responses_and_json_are_not_modified(self):
        module=hub.hub_language_module()
        body=b'<html><head></head><body>device settings</body></html>'
        for path in ['/access/main/','/tachyon/main/','/cgi-bin/luci/','/api/private']:
            self.assertEqual(module.inject(path,body,'text/html'),body)
        self.assertEqual(module.inject('/',body,'application/json'),body)
        self.assertEqual(module.inject('/',body,'application/octet-stream'),body)
        self.assertEqual(module.inject('/',module.inject('/',body,'text/html'),'text/html').count(b'data-hub-language-assets'),1)

    def test_import_and_add_forms_are_hidden_in_original_html_before_javascript(self):
        raw,_=self.request('/')
        self.assertIn(b'id="routerFormWrap" hidden',raw)

    def test_localized_bundle_matches_sources_and_placeholders(self):
        assets=hub.hub_language_module().ASSETS
        self.assertEqual(assets['module'],(ROOT/'vps/hub_language.py').read_text(encoding='utf-8'))
        self.assertEqual(assets['js'],(ROOT/'vps/hub-language.js').read_text(encoding='utf-8'))
        self.assertEqual(assets['css'],(ROOT/'vps/hub-language.css').read_text(encoding='utf-8'))
        catalog=json.loads((ROOT/'vps/hub-language.json').read_text(encoding='utf-8'))
        self.assertGreater(len(catalog),600)
        for key,values in catalog.items():self.assertEqual(assets['catalog'][key],values)


if __name__=='__main__':unittest.main()
