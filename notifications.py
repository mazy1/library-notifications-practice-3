import json
import re
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

from configuration import Config, SMTPConfig, TelegramConfig


EMAIL = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\.[A-Za-z]{2,63}")
CHAT = re.compile(r"(?:-?[0-9]{1,20}|@[a-zA-Z0-9_]{5,32})")
TOKEN = re.compile(r"[0-9]+:[a-zA-Z0-9_-]+")


@dataclass(frozen=True)
class Attachment:
    name: str
    data: bytes


@dataclass(frozen=True)
class Notification:
    channel: str
    recipient: str
    message: str
    subject: str = ""
    attachment: Attachment | None = None


@dataclass(frozen=True)
class Outcome:
    status: str
    message: str


def validate(fields: dict, attachment: Attachment | None) -> Notification:
    channel = fields.get("channel", "")
    recipient = fields.get("recipient", "").strip()
    message = fields.get("message", "").strip()
    subject = fields.get("subject", "").strip()
    if channel not in {"email", "telegram"}:
        raise ValueError("Выберите электронную почту или Telegram.")
    if not recipient:
        raise ValueError("Укажите получателя.")
    if channel == "email":
        if len(recipient) > 254 or not EMAIL.fullmatch(recipient):
            raise ValueError("Укажите один корректный адрес электронной почты.")
        if not subject or len(subject) > 200 or "\n" in subject or "\r" in subject:
            raise ValueError("Укажите тему письма длиной до 200 символов в одну строку.")
        limit = 12000
    else:
        if not CHAT.fullmatch(recipient):
            raise ValueError("Укажите числовой ID чата или @имя доступного боту канала.")
        subject = ""
        limit = 1024 if attachment else 4096
    if not message or len(message) > limit:
        raise ValueError(f"Введите текст сообщения длиной от 1 до {limit} символов.")
    return Notification(channel, recipient, message, subject, attachment)


def send_email(notification: Notification, options: SMTPConfig, timeout: int) -> Outcome:
    if not options.host or not EMAIL.fullmatch(options.sender):
        return Outcome("failed", "Не настроено подключение к SMTP. Проверьте раздел smtp в config.toml.")
    if options.username and not options.password:
        return Outcome("failed", "В настройках SMTP отсутствует пароль.")
    if options.security == "plain" and options.host not in {"localhost", "127.0.0.1", "::1"}:
        return Outcome("failed", "Для внешнего SMTP выберите starttls или ssl.")

    mail = EmailMessage()
    mail["Subject"] = notification.subject
    mail["From"] = options.sender
    mail["To"] = notification.recipient
    mail.set_content(notification.message)
    if notification.attachment:
        file = notification.attachment
        mail.add_attachment(file.data, maintype="application", subtype="octet-stream", filename=file.name)

    smtp = None
    submitting = False
    try:
        context = ssl.create_default_context()
        if options.security == "ssl":
            smtp = smtplib.SMTP_SSL(options.host, options.port, timeout=timeout, context=context)
        else:
            smtp = smtplib.SMTP(options.host, options.port, timeout=timeout)
            if options.security == "starttls":
                smtp.starttls(context=context)
        if options.username:
            smtp.login(options.username, options.password)
        submitting = True
        smtp.send_message(mail, from_addr=options.sender, to_addrs=[notification.recipient])
    except smtplib.SMTPResponseException:
        return Outcome("failed", "SMTP-сервер отклонил запрос. Проверьте настройки и адрес получателя.")
    except smtplib.SMTPRecipientsRefused:
        return Outcome("failed", "SMTP-сервер отклонил адрес получателя.")
    except (OSError, smtplib.SMTPServerDisconnected):
        if submitting:
            return Outcome("unknown", "Связь с SMTP прервалась. Проверьте доставку перед повторной отправкой.")
        return Outcome("failed", "Не удалось подключиться к SMTP. Проверьте сервер и параметры TLS.")
    except smtplib.SMTPException:
        return Outcome("failed", "Ошибка SMTP. Проверьте параметры подключения.")
    finally:
        if smtp is not None:
            smtp.close()
    return Outcome("sent", "Письмо принято SMTP-сервером.")


def telegram_document(notification: Notification) -> tuple[bytes, str]:
    boundary = uuid4().hex
    file = notification.attachment
    fields = {"chat_id": notification.recipient, "caption": notification.message}
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        for name, value in fields.items()
    ]
    name = file.name.replace('"', "_")
    parts.extend((
        (f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{name}"\r\n'
         'Content-Type: application/octet-stream\r\n\r\n').encode(),
        file.data,
        f"\r\n--{boundary}--\r\n".encode(),
    ))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def send_telegram(notification: Notification, options: TelegramConfig, timeout: int) -> Outcome:
    if not TOKEN.fullmatch(options.token):
        return Outcome("failed", "Укажите действующий токен бота в разделе telegram файла config.toml.")
    if notification.attachment:
        method = "sendDocument"
        body, content_type = telegram_document(notification)
    else:
        method = "sendMessage"
        body = json.dumps({"chat_id": notification.recipient, "text": notification.message}, ensure_ascii=False).encode()
        content_type = "application/json"
    url = f"{options.api_base.rstrip('/')}/bot{options.token}/{method}"
    request = Request(url, data=body, headers={"Content-Type": content_type}, method="POST")
    try:
        with build_opener(NoRedirect()).open(request, timeout=timeout) as response:
            result = json.loads(response.read(1024 * 1024))
    except HTTPError as error:
        code = error.code
        error.close()
        if code in {400, 403, 404}:
            return Outcome("failed", "Telegram отклонил запрос. Проверьте ID чата и доступ бота.")
        if code == 401:
            return Outcome("failed", "Telegram отклонил токен бота.")
        if code == 429:
            return Outcome("failed", "Telegram ограничил частоту отправки. Повторите позже.")
        if code >= 500:
            return Outcome("unknown", "Telegram вернул ошибку. Проверьте чат перед повторной отправкой.")
        return Outcome("failed", "Telegram отклонил запрос на отправку.")
    except (URLError, OSError, ValueError):
        return Outcome("unknown", "Подтверждение от Telegram не получено. Проверьте чат перед повторной отправкой.")
    if not isinstance(result, dict) or result.get("ok") is not True:
        return Outcome("failed", "Telegram не принял сообщение.")
    return Outcome("sent", "Сообщение принято Telegram.")


def dispatch(notification: Notification, config: Config) -> Outcome:
    if config.mode == "demo":
        return Outcome("demo", "Демооперация выполнена. Сообщение не отправлено.")
    if notification.channel == "email":
        return send_email(notification, config.smtp, config.timeout_seconds)
    return send_telegram(notification, config.telegram, config.timeout_seconds)
