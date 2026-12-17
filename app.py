import argparse
import json
import re
import sys
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from configuration import ATTACHMENT_LIMIT, ROOT, Config, load_config
from journal import Journal
from notifications import Attachment, dispatch, validate


ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
}
FIELDS = {"channel", "recipient", "subject", "message"}
MAX_BODY = ATTACHMENT_LIMIT + 128 * 1024


class RequestError(ValueError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def parse_form(media_type: str, data: bytes):
    if not media_type.lower().startswith("multipart/form-data;"):
        raise RequestError(415, "Ожидается форма multipart/form-data.")
    if "\r" in media_type or "\n" in media_type:
        raise ValueError("Некорректный тип запроса.")
    try:
        header = f"Content-Type: {media_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("ascii")
    except UnicodeEncodeError as error:
        raise ValueError("Некорректный тип запроса.") from error
    mime = BytesParser(policy=policy.default).parsebytes(header + data)
    if not mime.is_multipart() or mime.defects:
        raise ValueError("Не удалось прочитать поля формы.")

    fields = {}
    attachment = None
    seen = set()
    for part in mime.iter_parts():
        name = part.get_param("name", header="content-disposition")
        allowed = FIELDS | {"attachment"}
        if part.get_content_disposition() != "form-data" or name not in allowed or name in seen:
            raise ValueError("Форма содержит неизвестное или повторяющееся поле.")
        if part.is_multipart() or part.defects:
            raise ValueError("Некорректное поле формы.")
        seen.add(name)
        payload = part.get_payload(decode=True) or b""
        original_name = part.get_filename()
        if name == "attachment":
            if not original_name and not payload:
                continue
            if not original_name:
                raise ValueError("У файла отсутствует имя.")
            if len(payload) > ATTACHMENT_LIMIT:
                raise RequestError(413, "Размер вложения превышает 10 МБ.")
            filename = re.split(r"[/\\]", original_name)[-1]
            filename = re.sub(r'[\x00-\x1f\x7f"]', "_", filename).strip()[:180] or "attachment"
            attachment = Attachment(filename, payload)
        else:
            if original_name or len(payload) > 48_100:
                raise ValueError("Текстовое поле слишком велико или содержит файл.")
            try:
                fields[name] = payload.decode("utf-8")
            except UnicodeDecodeError as error:
                raise ValueError("Поля формы должны использовать кодировку UTF-8.") from error
    return fields, attachment


class Application(ThreadingHTTPServer):
    def __init__(self, address, config: Config):
        self.config = config
        self.journal = Journal(config.log_file)
        super().__init__(address, Handler)


class Handler(BaseHTTPRequestHandler):
    server: Application

    def setup(self):
        super().setup()
        self.connection.settimeout(20)

    def log_message(self, format, *args):
        pass

    def reply(self, status, content, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        self.end_headers()
        try:
            self.wfile.write(content)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def reply_json(self, http_status, **body):
        self.reply(http_status, json.dumps(body, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def local_request(self, check_origin=False):
        addresses = {f"{host}:{self.server.server_port}" for host in ("127.0.0.1", "localhost")}
        host = self.headers.get("Host", "").lower()
        origin = self.headers.get("Origin")
        if host not in addresses or (check_origin and origin and origin.lower() != f"http://{host}"):
            self.reply_json(403, message="Доступ разрешён только с локальной страницы приложения.")
            return False
        return True

    def do_GET(self):
        if not self.local_request():
            return
        path = urlsplit(self.path).path
        if path in ASSETS:
            filename, media = ASSETS[path]
            self.reply(200, (ROOT / "static" / filename).read_bytes(), media)
        elif path == "/api/settings":
            self.reply_json(200, mode=self.server.config.mode, attachment_limit=ATTACHMENT_LIMIT)
        elif path == "/api/history":
            try:
                entries = self.server.journal.recent()
            except OSError:
                self.reply_json(503, message="Журнал временно недоступен.")
            else:
                self.reply_json(200, entries=entries)
        else:
            self.reply_json(404, message="Страница не найдена.")

    def do_POST(self):
        if not self.local_request(check_origin=True):
            return
        if urlsplit(self.path).path != "/api/send":
            self.reply_json(404, message="Страница не найдена.")
            return
        if self.headers.get("X-Notification-Request") != "1":
            self.reply_json(403, message="Отправьте уведомление через форму приложения.")
            return
        try:
            notification = self.read_notification()
        except RequestError as error:
            self.reply_json(error.status, message=str(error))
            return
        except ValueError as error:
            self.reply_json(400, message=str(error))
            return
        except TimeoutError:
            self.reply_json(408, message="Время загрузки формы истекло.")
            return

        outcome = dispatch(notification, self.server.config)
        status = 200 if outcome.status in {"demo", "sent"} else 502
        try:
            entry = self.server.journal.record(notification, outcome)
        except OSError:
            self.reply_json(status, status=outcome.status, message=outcome.message + " Запись в журнал недоступна.")
        else:
            self.reply_json(status, status=outcome.status, message=outcome.message, entry=entry)

    def read_notification(self):
        length = self.headers.get("Content-Length", "")
        if not length.isascii() or not length.isdecimal() or len(length) > 10:
            raise RequestError(411, "Для отправки формы требуется корректный размер запроса.")
        length = int(length)
        if length > MAX_BODY:
            raise RequestError(413, "Размер вложения превышает 10 МБ.")
        data = self.rfile.read(length)
        if len(data) != length:
            raise ValueError("Форма передана не полностью.")
        fields, attachment = parse_form(self.headers.get("Content-Type", ""), data)
        return validate(fields, attachment)


def main():
    parser = argparse.ArgumentParser(description="Сервер уведомлений библиотеки")
    parser.add_argument("--config", type=Path, default=ROOT / "config.toml")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    try:
        config = load_config(args.config.resolve())
        with Application(("127.0.0.1", args.port), config) as server:
            print(f"http://127.0.0.1:{server.server_port}  ({config.mode})", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError, TypeError) as error:
        if isinstance(error, OSError):
            detail = error.strerror or "не удалось открыть порт или журнал"
        else:
            detail = "проверьте параметры config.toml и выбранный порт"
        print(f"Не удалось запустить приложение: {detail}.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
