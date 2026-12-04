"""Feishu Group Bot Webhook notifier with interactive cards and optional HMAC signing."""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
from typing import Any

import requests


def _gen_sign(timestamp: int, secret: str) -> str:
    string_to_sign = f"{timestamp}\n{secret}"
    hmac_code = hmac.new(
        string_to_sign.encode("utf-8"),
        digestmod=hashlib.sha256,
    ).digest()
    return base64.b64encode(hmac_code).decode("utf-8")


def _post_feishu(webhook_url: str, payload: dict[str, Any], secret: str = "") -> dict[str, Any]:
    if not webhook_url or not webhook_url.strip():
        raise ValueError("FEISHU_WEBHOOK_URL 未配置，无法发送飞书推送。")

    body = dict(payload)
    if secret and secret.strip():
        ts = int(time.time())
        body["timestamp"] = str(ts)
        body["sign"] = _gen_sign(ts, secret.strip())

    resp = requests.post(
        webhook_url.strip(),
        json=body,
        timeout=20,
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    resp.raise_for_status()
    data = resp.json()
    code = data.get("code", data.get("StatusCode", -1))
    if code != 0:
        raise RuntimeError(f"飞书 Webhook 返回错误: {data}")
    return data


def _split_markdown_chunks(text: str, max_len: int = 3800) -> list[str]:
    if len(text) <= max_len:
        return [text]

    chunks: list[str] = []
    current_lines: list[str] = []
    current_len = 0
    for line in text.splitlines():
        line_len = len(line) + 1
        if current_lines and current_len + line_len > max_len:
            chunks.append("\n".join(current_lines))
            current_lines = [line]
            current_len = line_len
        else:
            current_lines.append(line)
            current_len += line_len
    if current_lines:
        chunks.append("\n".join(current_lines))
    return chunks


def send_feishu_card(
    webhook_url: str,
    title: str,
    markdown_sections: list[str],
    *,
    header_template: str = "blue",
    footer_note: str = "",
    secret: str = "",
) -> list[dict[str, Any]]:
    """Send an interactive Feishu card (automatically splits into multiple cards if very long)."""
    all_chunks: list[str] = []
    for sec in markdown_sections:
        if sec.strip():
            all_chunks.extend(_split_markdown_chunks(sec.strip(), max_len=3600))

    if not all_chunks:
        all_chunks = ["暂无需要提醒的内容。"]

    # Group chunks into cards keeping each card well under Feishu payload limits
    cards_chunks: list[list[str]] = []
    cur_card: list[str] = []
    cur_size = 0
    for ch in all_chunks:
        if cur_card and cur_size + len(ch) > 7500:
            cards_chunks.append(cur_card)
            cur_card = [ch]
            cur_size = len(ch)
        else:
            cur_card.append(ch)
            cur_size += len(ch)
    if cur_card:
        cards_chunks.append(cur_card)

    responses: list[dict[str, Any]] = []
    total_cards = len(cards_chunks)
    for idx, chunks in enumerate(cards_chunks, start=1):
        card_title = title if total_cards == 1 else f"{title} ({idx}/{total_cards})"
        elements: list[dict[str, Any]] = []
        for i, chunk in enumerate(chunks):
            if i > 0:
                elements.append({"tag": "hr"})
            elements.append({"tag": "markdown", "content": chunk})

        if footer_note:
            elements.append({"tag": "hr"})
            elements.append(
                {
                    "tag": "note",
                    "elements": [{"tag": "plain_text", "content": footer_note}],
                }
            )

        payload = {
            "msg_type": "interactive",
            "card": {
                "config": {"wide_screen_mode": True},
                "header": {
                    "template": header_template,
                    "title": {"tag": "plain_text", "content": card_title},
                },
                "elements": elements,
            },
        }
        responses.append(_post_feishu(webhook_url, payload, secret=secret))
        if idx < total_cards:
            time.sleep(0.5)
    return responses


def send_feishu_alert(
    webhook_url: str,
    title: str,
    message: str,
    *,
    secret: str = "",
) -> dict[str, Any] | None:
    """Best-effort alert card for login/runtime failures."""
    if not webhook_url or not webhook_url.strip():
        return None
    results = send_feishu_card(
        webhook_url,
        title=title,
        markdown_sections=[message],
        header_template="red",
        footer_note="北交大课程平台每周作业与实验自动检查脚本",
        secret=secret,
    )
    return results[0] if results else None
