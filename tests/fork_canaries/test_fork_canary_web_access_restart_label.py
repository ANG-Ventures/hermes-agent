"""Fork canary: Desktop's Web Access Start and Stop buttons say that they restart the gateway.

Ace 2026-12-25 (Discord 1586158684738818058): the buttons keep restarting the gateway, and must say so. Upstream labels
them "Start" and "Stop", so a parity merge that takes its i18n files drops the word with nothing else red. The classic
shell says "gateway"; the redesign's wording layer says "Hermes". Card t_b5cb207a.

Nothing restarts the gateway for a change a running chat held off, so the text that waits for the restart names the
button that does it (card t_6bceea32).

The rendered buttons are pinned by ``apps/desktop/src/app/settings/web-access-restart-label.test.tsx``.

RED: set ``start: 'Start'`` in any locale file below, or drop ``start`` from a redesign overlay, or end a
``pendingOn`` with "once it is idle and restarts."
"""

import re
from pathlib import Path

import pytest

I18N = Path(__file__).resolve().parents[2] / "apps/desktop/src/i18n"
#: locale -> (classic file, the locale's word for "restart")
LOCALES = {
    "ar": ("ar_settings.ts", "إعادة تشغيل"),
    "de": ("de_gateway_host.ts", "neu starten"),
    "en": ("en_gateway_host.ts", "restart"),
    "es": ("es_gateway_host.ts", "reiniciar"),
    "fr": ("fr_gateway_host.ts", "redémarrer"),
    "ja": ("ja_gateway_host.ts", "再起動"),
    "ru": ("ru_gateway_host.ts", "перезапустить"),
    "zh": ("zh_gateway_host.ts", "重启"),
    "zh-hant": ("zh-hant_settings.ts", "重新啟動"),
}


def _web_access(path: Path) -> str:
    """The file's ``webAccess: { ... }`` block, up to the brace at its own indent."""
    match = re.search(r"^( +)webAccess: \{\n(.*?)^\1\}", path.read_text(encoding="utf-8"), re.M | re.S)
    assert match, f"no webAccess block in {path.name}"
    return match[2]


def _string(locale: str, shell: str, key: str) -> str:
    path = I18N / (LOCALES[locale][0] if shell == "classic" else f"redesign/{locale}.ts")
    match = re.search(rf"^ +{key}:\s*(['\"])(.*?)\1,?$", _web_access(path), re.M)
    assert match, f"{path.name}: no Web Access {key} string"
    return match[2]


@pytest.mark.parametrize("button", ["start", "stop"])
@pytest.mark.parametrize("shell", ["classic", "redesign"])
@pytest.mark.parametrize("locale", LOCALES)
def test_web_access_button_says_it_restarts(locale, shell, button):
    label = _string(locale, shell, button)
    assert LOCALES[locale][1] in label, f"{locale} {shell}: the {button} label must say that it restarts: {label!r}"


@pytest.mark.parametrize("pending", ["pendingOn", "pendingOff"])
@pytest.mark.parametrize("shell", ["classic", "redesign"])
@pytest.mark.parametrize("locale", LOCALES)
def test_web_access_pending_text_names_the_restart_button(locale, shell, pending):
    text, button = _string(locale, shell, pending), _string(locale, shell, "restartGateway")
    assert button in text, f"{locale} {shell}: {pending} must tell the user to choose {button!r}: {text!r}"


@pytest.mark.parametrize("button", ["start", "stop"])
@pytest.mark.parametrize("shell", ["classic", "redesign"])
@pytest.mark.parametrize("locale", ["zh", "zh-hant"])
def test_chinese_button_names_web_access(locale, shell, button):
    """Without an object, the Chinese label reads as "stop and restart the gateway"."""
    title, label = _string(locale, "classic", "title"), _string(locale, shell, button)
    assert title in label, f"{locale} {shell}: the {button} label must name {title!r}: {label!r}"
