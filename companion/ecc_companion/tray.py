"""System tray icon (Windows notification area)."""

from __future__ import annotations

import os
import subprocess
from typing import Callable

import pystray
from PIL import Image, ImageDraw, ImageFont

from . import config

STATE_LABELS = {
    "loading": "Carregando o modelo…",
    "ready": "Pronto",
    "error": "Erro",
}
STATE_COLORS = {
    "loading": (234, 179, 8),
    "ready": (34, 197, 94),
    "error": (239, 68, 68),
}


def _icon_image(state: str) -> Image.Image:
    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((2, 10, 62, 54), radius=10, fill=(24, 24, 27))
    try:
        font = ImageFont.truetype("segoeuib.ttf", 26)
    except OSError:
        font = ImageFont.load_default()
    draw.text((32, 32), "CC", fill=(255, 255, 255), font=font, anchor="mm")
    draw.ellipse((46, 2, 62, 18), fill=STATE_COLORS.get(state, (161, 161, 170)))
    return img


class Tray:
    def __init__(self, on_quit: Callable[[], None]) -> None:
        self._on_quit = on_quit
        self._state = "loading"
        self._detail = ""
        self.icon = pystray.Icon(
            "english-cc",
            _icon_image(self._state),
            self._title(),
            menu=pystray.Menu(
                pystray.MenuItem(lambda _item: f"English CC — {self._status_text()}", None, enabled=False),
                pystray.MenuItem("Configurar (chave do DeepL)…", self._open_config),
                pystray.MenuItem("Abrir pasta de logs", self._open_logs),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("Sair", self._quit),
            ),
        )

    def _status_text(self) -> str:
        label = STATE_LABELS.get(self._state, self._state)
        return f"{label} ({self._detail})" if self._detail else label

    def _title(self) -> str:
        return f"English CC: {self._status_text()}"

    def set_state(self, state: str, detail: str = "") -> None:
        self._state = state
        self._detail = detail
        self.icon.icon = _icon_image(state)
        self.icon.title = self._title()
        self.icon.update_menu()

    def _open_config(self, _icon=None, _item=None) -> None:
        path = config.ensure_user_config()
        try:
            # Opens with the user's editor for .json files ("edit" verb).
            os.startfile(str(path), "edit")  # noqa: S606 - our own config file
        except OSError:
            notepad = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "notepad.exe")
            subprocess.Popen([notepad, str(path)])  # noqa: S603 - our own config file

    def _open_logs(self, _icon=None, _item=None) -> None:
        os.startfile(config.log_dir())  # noqa: S606 - opens Explorer on our own folder

    def _quit(self, _icon=None, _item=None) -> None:
        self._on_quit()
        self.icon.stop()

    def run(self) -> None:
        self.icon.run()
