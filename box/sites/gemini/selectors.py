"""Declarative SelectorSpec fallback chains for gemini.google.com."""
from __future__ import annotations

from ...capabilities.locator import SelectorSpec

NEW_CHAT_URL = "https://gemini.google.com/app"
UPLOAD_ITEM_TEXT = "Upload files"

SELECTORS: dict[str, SelectorSpec] = {
    "prompt_box": SelectorSpec(
        "prompt_box",
        [
            "rich-textarea .ql-editor",
            "div[contenteditable='true'][role='textbox']",
            "rich-textarea [contenteditable='true']",
        ],
    ),
    "send_button": SelectorSpec(
        "send_button",
        [
            "button.send-button",
            "button[aria-label*='Send message' i]",
            "button[aria-label='Send']",
        ],
    ),
    "stop_button": SelectorSpec(
        "stop_button",
        [
            "button.stop",
            "button[aria-label*='Stop response' i]",
            "button[aria-label*='Stop generating' i]",
        ],
    ),
    "user_turn": SelectorSpec(
        "user_turn",
        [
            "user-query",
            "[data-turn-role='user']",
        ],
    ),
    "model_turn": SelectorSpec(
        "model_turn",
        [
            "model-response",
            "[data-turn-role='model']",
        ],
    ),
    "model_text": SelectorSpec(
        "model_text",
        [
            "message-content",
            ".model-response-text",
            ".markdown",
        ],
    ),
    "chat_links": SelectorSpec(
        "chat_links",
        [
            "a[href^='/app/']",
            "nav a[href*='/app/']",
        ],
    ),
    "upload_menu_btn": SelectorSpec(
        "upload_menu_btn",
        [
            "button[aria-label*='Open upload file menu' i]",
            "button[aria-label*='upload' i]",
            "button[aria-label*='Add files' i]",
        ],
    ),
    "upload_chip": SelectorSpec(
        "upload_chip",
        [
            "uploader-file-preview",
            ".file-preview-chip",
            "[data-test-id='uploaded-file']",
        ],
    ),
    "model_picker": SelectorSpec(
        "model_picker",
        [
            "bard-mode-switcher button",
            "button[aria-label*='mode' i]",
            "button[data-test-id='bard-mode-menu-button']",
        ],
    ),
    "model_option": SelectorSpec(
        "model_option",
        [
            ".cdk-overlay-pane [role='menuitemradio']",
            ".cdk-overlay-pane [role='menuitem']",
            ".cdk-overlay-pane button.bard-mode-list-button",
            "[role='menuitemradio']",
            "[role='menuitem']",
        ],
    ),
}
