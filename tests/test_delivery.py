import json
import socketserver
import tempfile
import threading
import unittest
from contextlib import contextmanager
from email import policy
from email.parser import BytesParser
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from app import Application, MAX_BODY
from configuration import ATTACHMENT_LIMIT, Config, SMTPConfig, TelegramConfig


@contextmanager
def running(server):
    with server:
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()
        try:
            yield server
        finally:
            server.shutdown()
            worker.join()


def form(fields, attachment=None):
    boundary = "test-form-boundary"
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode()
        for key, value in fields.items()
    ]
    if attachment:
        name, content = attachment
        parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="attachment"; '
                      f'filename="{name}"\r\nContent-Type: text/plain\r\n\r\n').encode())
        parts.extend((content, b"\r\n"))
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def call(server, path, body=None, media=None, custom_header=True):
    headers = {"Content-Type": media} if media else {}
    if body is not None and custom_header:
        headers["X-Notification-Request"] = "1"
    request = Request(f"http://127.0.0.1:{server.server_port}{path}", data=body, headers=headers)
    try:
        with urlopen(request, timeout=5) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        with error:
            return error.code, json.load(error)


class SMTPRecorder(socketserver.StreamRequestHandler):
    def handle(self):
        self.wfile.write(b"220 test-smtp ESMTP\r\n")
        for line in self.rfile:
            verb = line.split(maxsplit=1)[0].upper()
            if verb == b"DATA":
                self.wfile.write(b"354 end with a dot\r\n")
                lines = []
                for content in self.rfile:
                    if content == b".\r\n":
                        break
                    lines.append(content[1:] if content.startswith(b"..") else content)
                self.server.received.append(b"".join(lines))
                self.wfile.write(b"250 delivered to fake SMTP\r\n")
            elif verb == b"QUIT":
                self.wfile.write(b"221 bye\r\n")
                return
            else:
                self.wfile.write(b"250 ok\r\n")


class TelegramRecorder(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.requests.append((self.path, self.headers["Content-Type"], body))
        denied = b"blocked" in body
        self.send_response(403 if denied else 200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"ok": not denied, "result": {"message_id": 1}}).encode())


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.log = Path(temp.name) / "journal.jsonl"

    def test_demo_records_only_metadata_and_survives_restart(self):
        config = Config(log_file=self.log)
        with running(Application(("127.0.0.1", 0), config)) as app:
            body, media = form({"channel": "email", "recipient": "reader@example.test",
                                "subject": "Срок выдачи", "message": "Текст только для получателя"},
                               ("список.txt", b"fixture file"))
            code, result = call(app, "/api/send", body, media)
            self.assertEqual((code, result["status"]), (200, "demo"))
            self.assertEqual(set(result["entry"]), {"at", "channel", "recipient", "status"})
        with running(Application(("127.0.0.1", 0), config)) as app:
            self.assertEqual(call(app, "/api/history")[1]["entries"], [result["entry"]])
        self.assertNotIn("Текст только для получателя", self.log.read_text(encoding="utf-8"))

    def test_invalid_inputs_and_large_upload_do_not_create_entries(self):
        with running(Application(("127.0.0.1", 0), Config(log_file=self.log))) as app:
            body, media = form({"channel": "email", "recipient": "bad-address", "message": "Текст"})
            self.assertEqual(call(app, "/api/send", body, media)[0], 400)
            self.assertEqual(call(app, "/api/send", body, media, custom_header=False)[0], 403)
            connection = HTTPConnection("127.0.0.1", app.server_port, timeout=5)
            try:
                connection.request("POST", "/api/send", headers={"Content-Type": media,
                    "Content-Length": str(MAX_BODY + 1), "X-Notification-Request": "1"})
                self.assertEqual(connection.getresponse().status, 413)
            finally:
                connection.close()
            body, media = form({"channel": "telegram", "recipient": "123", "message": "Текст"},
                               ("list.txt", b"x" * (ATTACHMENT_LIMIT + 1)))
            self.assertEqual(call(app, "/api/send", body, media)[0], 413)
            body, media = form({"channel": "telegram", "recipient": "123", "message": "я" * 1025},
                               ("list.txt", b"file"))
            self.assertEqual(call(app, "/api/send", body, media)[0], 400)
            self.assertEqual(call(app, "/api/history")[1]["entries"], [])

    def test_live_smtp_preserves_attachment_and_cyrillic(self):
        fake = socketserver.ThreadingTCPServer(("127.0.0.1", 0), SMTPRecorder)
        fake.received = []
        with running(fake) as smtp:
            config = Config(mode="live", log_file=self.log, smtp=SMTPConfig(
                host="127.0.0.1", port=smtp.server_address[1], security="plain", sender="library@example.test"))
            with running(Application(("127.0.0.1", 0), config)) as app:
                body, media = form({"channel": "email", "recipient": "reader@example.test", "subject": "Возврат",
                                    "message": "Верните книгу."}, ("памятка.txt", b"example"))
                code, result = call(app, "/api/send", body, media)
                self.assertEqual((code, result["status"]), (200, "sent"))
        msg = BytesParser(policy=policy.default).parsebytes(fake.received[0])
        self.assertEqual(msg["Subject"], "Возврат")
        self.assertIn("Верните книгу.", msg.get_body().get_content())
        att, = msg.iter_attachments()
        self.assertEqual(att.get_payload(decode=True), b"example")
        self.assertEqual(att.get_filename(), "памятка.txt")

    def test_live_telegram_sends_both_methods_and_logs_provider_rejection(self):
        fake = ThreadingHTTPServer(("127.0.0.1", 0), TelegramRecorder)
        fake.requests = []
        with running(fake) as telegram:
            config = Config(mode="live", log_file=self.log, telegram=TelegramConfig(
                token="123:test_token", api_base=f"http://127.0.0.1:{telegram.server_port}"))
            with running(Application(("127.0.0.1", 0), config)) as app:
                for text, attachment, status, code in [
                    ("Напоминание", None, "sent", 200),
                    ("Памятка", ("памятка.txt", b"check this file"), "sent", 200),
                    ("blocked", None, "failed", 502),
                ]:
                    body, media = form({"channel": "telegram", "recipient": "-10012345", "message": text}, attachment)
                    actual_code, result = call(app, "/api/send", body, media)
                    self.assertEqual((actual_code, result["status"]), (code, status))
                entries = call(app, "/api/history")[1]["entries"]
                self.assertEqual([x["status"] for x in entries], ["failed", "sent", "sent"])
                self.assertNotIn("token", json.dumps(call(app, "/api/settings")[1]))
        first, second, _ = fake.requests
        self.assertTrue(first[0].endswith("/sendMessage"))
        self.assertEqual(json.loads(first[2]), {"chat_id": "-10012345", "text": "Напоминание"})
        self.assertTrue(second[0].endswith("/sendDocument"))
        self.assertIn(b"multipart/form-data", second[1].encode())
        self.assertIn(b'check this file', second[2])
        self.assertIn('памятка.txt'.encode(), second[2])


if __name__ == "__main__":
    unittest.main()
