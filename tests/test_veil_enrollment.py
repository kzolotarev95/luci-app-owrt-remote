"""First-time Veil enrollment at the Hub's HTTP boundary."""
import json
import urllib.error
import urllib.request
from unittest import mock

from tests.hub_http_fixture import HubHttpFixture


class EnrollmentTests(HubHttpFixture):
    def setUp(self):
        super().setUp()
        self.app.public_url = "https://hub.example"
        self.app.veil = mock.Mock()
        self.app.veil.enroll.return_value = {"hub_pub": "b" * 64, "port": 8446}
        self.origin = f"http://127.0.0.1:{self.server.server_port}"

    def post(self, path, payload, headers=None):
        request = urllib.request.Request(
            self.origin + "/api/veil/enrollment/" + path,
            json.dumps(payload).encode(),
            {"Content-Type": "application/json", **(headers or {})},
        )
        try:
            response = urllib.request.urlopen(request, timeout=5)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            return response.status if hasattr(response, "status") else response.code, json.load(response)

    def issue(self, origin=None):
        return self.post("start/main", {}, {
            "Cookie": "owrt_remote_session=session-test",
            "X-Veil-Enrollment": "1",
            "Origin": origin or self.origin,
        })

    def test_owner_issues_code_and_router_can_claim_only_once(self):
        self.assertEqual(self.post("start/main", {})[0], 401)
        self.assertEqual(self.issue("https://unrelated.example")[0], 403)
        status, response = self.issue()
        self.assertEqual(status, 200, response)
        token = response["command"].split("; rc=")[0].split()[-1]
        payload = {"token": token, "device_pub": "a" * 64}
        self.assertEqual(self.post("claim", payload), (200, {
            "device_id": "main", "host": "hub.example", "hub_pub": "b" * 64, "port": 8446,
        }))
        self.assertEqual(self.post("claim", payload)[0], 403)
        self.app.veil.enroll.assert_called_once_with("main", "a" * 64)

    def test_expired_code_and_changed_router_identity_are_rejected(self):
        for update in ("update veil_enrollments set expires=0", "update routers set vless_uuid='new' where id='main'"):
            status, response = self.issue()
            self.assertEqual(status, 200, response)
            token = response["command"].split("; rc=")[0].split()[-1]
            with self.app.conn() as conn:
                conn.execute(update)
            self.assertEqual(self.post("claim", {"token": token, "device_pub": "a" * 64})[0], 403)
        self.app.veil.enroll.assert_not_called()
