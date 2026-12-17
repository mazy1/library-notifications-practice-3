"use strict";

const byId = (id) => document.getElementById(id);
const form = byId("notification-form");
const recipient = byId("recipient");
const subject = byId("subject");
const message = byId("message");
const attachment = byId("attachment");
const submitButton = byId("send");
const state = byId("history-state");
const historyList = byId("history-list");
const refreshButton = byId("refresh");

const settings = { attachment_limit: 10 * 1024 * 1024, mode: null };
const channelNames = { email: "Электронная почта", telegram: "Telegram" };
const statuses = {
  sent: "Принято сервисом",
  failed: "Ошибка",
  unknown: "Статус неизвестен",
  demo: "Демо",
};
let activeChannel = "email";
let historyRequest = 0;
const recipients = { email: "", telegram: "" };

function useChannel() {
  const channel = form.elements.channel.value;
  const telegram = channel === "telegram";
  const hint = byId("recipient-hint");
  recipients[activeChannel] = recipient.value;
  activeChannel = channel;
  recipient.type = telegram ? "text" : "email";
  recipient.value = recipients[channel];
  recipient.placeholder = telegram ? "Например, 123456789" : "reader@example.com";
  if (telegram) {
    recipient.setAttribute("pattern", "(?:-?[0-9]{1,20}|@[a-zA-Z0-9_]{5,32})");
    recipient.setAttribute("aria-describedby", "recipient-hint");
  } else {
    recipient.removeAttribute("pattern");
    recipient.removeAttribute("aria-describedby");
  }
  byId("recipient-label").textContent = telegram ? "Получатель в Telegram" : "Адрес получателя";
  hint.hidden = !telegram;
  hint.textContent = telegram ? "ID чата или @имя доступного боту канала." : "";
  byId("subject-group").hidden = telegram;
  subject.disabled = telegram;
  subject.required = !telegram;
  updateAttachmentAndMessage();
}

function updateAttachmentAndMessage() {
  const file = attachment.files[0];
  const limit = activeChannel === "email" ? 12000 : (file ? 1024 : 4096);
  const oversized = file && file.size > settings.attachment_limit;
  attachment.setCustomValidity(oversized ? "Размер файла превышает 10 МБ." : "");
  const length = Array.from(message.value).length;
  message.setCustomValidity(length > limit ? `Сократите сообщение до ${limit} символов.` : "");
  byId("message-count").textContent = `${length.toLocaleString("ru-RU")} / ${limit.toLocaleString("ru-RU")}`;
  byId("file-name").textContent = file ? file.name : "Прикрепить файл";
  byId("remove-attachment").hidden = !file;
  byId("file-limit").textContent = oversized ? "Файл слишком большой" : "До 10 МБ";
}

function result(text, kind) {
  const el = byId("result");
  el.hidden = !text;
  el.dataset.kind = kind;
  el.textContent = text;
}

function historyItem(entry) {
  const li = document.createElement("li");
  const head = document.createElement("div");
  const meta = document.createElement("div");
  const name = document.createElement("strong");
  const marker = document.createElement("span");
  const channel = document.createElement("span");
  const time = document.createElement("time");
  head.className = "history-item-head";
  meta.className = "history-item-meta";
  name.className = "history-recipient";
  name.textContent = entry.recipient;
  marker.className = "status";
  marker.dataset.status = entry.status;
  marker.textContent = statuses[entry.status] || "Запись";
  channel.textContent = channelNames[entry.channel] || entry.channel;
  time.dateTime = entry.at;
  time.textContent = new Date(entry.at).toLocaleString("ru-RU", {
    dateStyle: "short", timeStyle: "medium",
  });
  head.append(name, marker);
  meta.append(channel, time);
  li.append(head, meta);
  return li;
}

async function loadHistory() {
  const request = ++historyRequest;
  refreshButton.disabled = true;
  try {
    const response = await fetch("/api/history");
    if (!response.ok) throw new Error("Журнал недоступен.");
    const { entries } = await response.json();
    if (request !== historyRequest) return;
    historyList.replaceChildren(...entries.map(historyItem));
    state.hidden = entries.length > 0;
    state.textContent = "Пока нет операций. Здесь появятся результаты отправки.";
  } catch {
    if (request !== historyRequest) return;
    state.hidden = false;
    state.textContent = "Не удалось загрузить журнал. Попробуйте обновить его.";
  } finally {
    if (request === historyRequest) refreshButton.disabled = false;
  }
}

async function loadSettings() {
  try {
    const response = await fetch("/api/settings");
    if (!response.ok) throw new Error("Настройки недоступны.");
    Object.assign(settings, await response.json());
    const mode = byId("mode");
    mode.hidden = false;
    mode.dataset.mode = settings.mode;
    mode.textContent = settings.mode === "demo" ? "Деморежим" : "Реальная отправка";
    submitButton.disabled = false;
  } catch {
    result("Не удалось получить настройки приложения. Обновите страницу.", "error");
  }
}

async function submit(event) {
  event.preventDefault();
  if (submitButton.disabled) return;
  updateAttachmentAndMessage();
  if (!form.reportValidity()) return;

  const payload = new FormData(form);
  submitButton.disabled = true;
  form.setAttribute("aria-busy", "true");
  result(settings.mode === "demo" ? "Сохраняем демооперацию…" : "Отправляем уведомление…", "pending");
  try {
    const response = await fetch("/api/send", {
      method: "POST",
      headers: { "X-Notification-Request": "1" },
      body: payload,
    });
    const data = await response.json();
    result(data.message || "Приложение не получило результат отправки.", response.ok ? "success" : "error");
    if (data.entry) await loadHistory();
  } catch {
    result("Связь с приложением прервалась. Проверьте журнал перед повторной отправкой.", "error");
  } finally {
    submitButton.disabled = false;
    form.removeAttribute("aria-busy");
  }
}

form.querySelectorAll('input[name="channel"]').forEach((input) => input.addEventListener("change", useChannel));
message.addEventListener("input", updateAttachmentAndMessage);
attachment.addEventListener("change", updateAttachmentAndMessage);
byId("remove-attachment").addEventListener("click", () => {
  attachment.value = "";
  updateAttachmentAndMessage();
  attachment.focus();
});
refreshButton.addEventListener("click", loadHistory);
form.addEventListener("submit", submit);
useChannel();
loadSettings();
loadHistory();
