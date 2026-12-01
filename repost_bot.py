#!/usr/bin/env python3
"""
Репостер публичных Telegram-каналов в ваш канал.

Как работает:
1. Читает публичную веб-версию каналов: https://t.me/s/<username>.
   В чужие каналы бота добавлять НЕ нужно, входить в аккаунт тоже не нужно.
2. Находит новые посты (появившиеся после прошлого запуска).
3. Чистит текст: убирает чужие ссылки и @упоминания.
   Если задан REWRITE_API_URL, переписывает текст через LLM (OpenAI-совместимый API).
4. Публикует в ВАШ канал через Bot API. Бот должен быть админом только вашего канала.
   Оформление задаётся в .env: HEADER_HTML, FOOTER_HTML, SOURCE_LABEL.

Запуск:
  python repost_bot.py           # постоянный цикл
  python repost_bot.py --once    # один проход (для cron или Планировщика задач Windows)
"""
from __future__ import annotations

import html
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv

load_dotenv()

# ---------- настройки ----------
BOT_TOKEN = os.environ["BOT_TOKEN"]
TARGET_CHAT = os.environ["TARGET_CHAT"]  # "@my_channel" или числовой id вида -100...
SOURCES = [
    s.strip().lstrip("@")
    for s in os.environ.get("SOURCE_CHANNELS", "").split(",")
    if s.strip()
]

HEADER_HTML = os.environ.get("HEADER_HTML", "")
FOOTER_HTML = os.environ.get("FOOTER_HTML", "")
SOURCE_LABEL = os.environ.get("SOURCE_LABEL", "🔗 Источник")

CHECK_INTERVAL_MIN = int(os.environ.get("CHECK_INTERVAL_MIN", "30"))
MAX_POSTS_PER_RUN = int(os.environ.get("MAX_POSTS_PER_RUN", "5"))
POST_DELAY_SEC = float(os.environ.get("POST_DELAY_SEC", "3"))

REWRITE_URL = os.environ.get("REWRITE_API_URL", "")
REWRITE_KEY = os.environ.get("REWRITE_API_KEY", "")
REWRITE_MODEL = os.environ.get("REWRITE_MODEL", "llama-3.3-70b-versatile")
REWRITE_PROMPT = os.environ.get(
    "REWRITE_PROMPT",
    "Перепиши этот пост для Telegram-канала своими словами. Сохрани смысл, язык "
    "и примерно тот же объём. Не добавляй ссылок, @упоминаний и хэштегов. "
    "Верни только текст поста, без пояснений и кавычек.",
)

STATE_FILE = Path(os.environ.get("STATE_FILE", "state.json"))
API = f"https://api.telegram.org/bot{BOT_TOKEN}"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"

# Лимиты Telegram. Считаются в UTF-16 units, поэтому берём запас.
TEXT_LIMIT = 3900
CAPTION_LIMIT = 980


@dataclass
class Post:
    channel: str
    post_id: int
    text: str
    url: str
    photo: str | None


# ---------- чтение публичного канала ----------
def fetch_channel(username: str) -> list[Post]:
    r = requests.get(f"https://t.me/s/{username}", timeout=20, headers={"User-Agent": UA})
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")

    posts: list[Post] = []
    for msg in soup.select("div.tgme_widget_message"):
        data_post = msg.get("data-post")  # формат "channel/123"
        if not data_post or "/" not in data_post:
            continue
        post_id = int(data_post.rsplit("/", 1)[1])

        text_el = msg.select_one(".tgme_widget_message_text")
        text = text_el.get_text("\n").strip() if text_el else ""

        photo = None
        wrap = msg.select_one("a.tgme_widget_message_photo_wrap")
        if wrap and wrap.get("style"):
            m = re.search(r"url\('?([^')]+)'?\)", wrap["style"])
            if m:
                photo = m.group(1)

        posts.append(Post(username, post_id, text, f"https://t.me/{data_post}", photo))
    return posts


# ---------- очистка и переписывание ----------
def clean(text: str) -> str:
    text = re.sub(r"https?://\S+|t\.me/\S+", "", text)
    text = re.sub(r"@\w+", "", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def rewrite(text: str) -> str:
    if not REWRITE_URL or not text:
        return text
    r = requests.post(
        REWRITE_URL,
        headers={"Authorization": f"Bearer {REWRITE_KEY}"},
        json={
            "model": REWRITE_MODEL,
            "temperature": 0.7,
            "messages": [
                {"role": "system", "content": REWRITE_PROMPT},
                {"role": "user", "content": text},
            ],
        },
        timeout=60,
    )
    r.raise_for_status()
    return clean(r.json()["choices"][0]["message"]["content"])


# ---------- сборка поста ----------
def build_text(body: str, post: Post, limit: int) -> str:
    link_line = f'🔗 <a href="{html.escape(post.url)}">{html.escape(SOURCE_LABEL)}</a>'
    tail = "\n\n".join(x for x in (link_line, FOOTER_HTML) if x)
    head = f"{HEADER_HTML}\n\n" if HEADER_HTML else ""
    while True:
        text = head + (html.escape(body) + "\n\n" if body else "") + tail
        if len(text) <= limit:
            return text
        if not body:
            raise ValueError("Шапка и подпись сами по себе длиннее лимита Telegram")
        body = body[:-100]  # режем тело, оформление не трогаем


# ---------- Telegram Bot API ----------
def tg(method: str, files=None, **params):
    data = {k: (str(v).lower() if isinstance(v, bool) else v)
            for k, v in params.items() if v is not None}
    for _ in range(5):
        r = requests.post(f"{API}/{method}", data=data, files=files, timeout=60)
        j = r.json()
        if j.get("ok"):
            return j["result"]
        if r.status_code == 429:
            time.sleep(j.get("parameters", {}).get("retry_after", 5))
            continue
        raise RuntimeError(f"{method}: {j}")
    raise RuntimeError(f"{method}: слишком много повторов")


def publish(post: Post, body: str) -> None:
    if post.photo:
        try:
            img = requests.get(post.photo, timeout=30, headers={"User-Agent": UA})
            img.raise_for_status()
            caption = build_text(body, post, CAPTION_LIMIT)
            tg("sendPhoto", files={"photo": ("photo.jpg", img.content)},
               chat_id=TARGET_CHAT, caption=caption, parse_mode="HTML")
            return
        except Exception as e:
            print(f"  фото не отправилось ({e}), публикую текстом")
    text = build_text(body, post, TEXT_LIMIT)
    tg("sendMessage", chat_id=TARGET_CHAT, text=text,
       parse_mode="HTML", disable_web_page_preview=True)


# ---------- состояние (какие посты уже обработаны) ----------
def load_state() -> dict:
    return json.loads(STATE_FILE.read_text(encoding="utf-8")) if STATE_FILE.exists() else {}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------- основной проход ----------
def run_once(state: dict) -> None:
    for ch in SOURCES:
        try:
            posts = sorted(fetch_channel(ch), key=lambda p: p.post_id)
        except Exception as e:
            print(f"[{ch}] не загрузилось: {e}")
            continue
        if not posts:
            continue

        # Первый запуск: запоминаем точку и ничего не публикуем, чтобы не залить канал старыми постами.
        if ch not in state:
            state[ch] = posts[-1].post_id
            save_state(state)
            print(f"[{ch}] первый запуск, запомнил точку {state[ch]}")
            continue

        new = [p for p in posts if p.post_id > state[ch]][:MAX_POSTS_PER_RUN]
        for p in new:
            body = clean(p.text)
            if not body and not p.photo:
                state[ch] = p.post_id
                save_state(state)
                continue
            try:
                if body:
                    body = rewrite(body)
                publish(p, body)
            except Exception as e:
                # Пост не трогаем, попробуем в следующем проходе. Прогресс по каналу сохранён.
                print(f"[{ch}/{p.post_id}] ошибка, повторю в следующий раз: {e}")
                break
            state[ch] = p.post_id
            save_state(state)
            print(f"[{ch}/{p.post_id}] опубликовано")
            time.sleep(POST_DELAY_SEC)


def main() -> None:
    if not SOURCES:
        sys.exit("Укажите SOURCE_CHANNELS в .env (через запятую, без @)")
    state = load_state()
    if "--once" in sys.argv:
        run_once(state)
        return
    while True:
        run_once(state)
        time.sleep(CHECK_INTERVAL_MIN * 60)


if __name__ == "__main__":
    main()
