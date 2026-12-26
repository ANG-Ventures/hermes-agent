"""Fork canary: Desktop's Web Access Start and Stop buttons say that they restart the gateway.

Ace 2026-12-25 (Discord 1586158684738818058): the buttons keep restarting the gateway, and must say so. Upstream labels
them "Start" and "Stop", so a parity merge that takes its i18n files drops the word with nothing else red. The classic
shell says "gateway"; the redesign's wording layer says "Hermes". Card t_b5cb207a.

The rendered buttons are pinned by ``apps/desktop/src/app/settings/web-access-restart-label.test.tsx``.

RED: set ``start: 'Start'`` in any locale file below, or drop ``start`` from a redesign overlay.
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


@pytest.mark.parametrize("button", ["start", "stop"])
@pytest.mark.parametrize("shell", ["classic", "redesign"])
@pytest.mark.parametrize("locale", LOCALES)
def test_web_access_button_says_it_restarts(locale, shell, button):
    classic, restart = LOCALES[locale]
    path = I18N / (classic if shell == "classic" else f"redesign/{locale}.ts")
    label = re.search(rf"^ +{button}:\s*(['\"])(.*?)\1,?$", _web_access(path), re.M)
    assert label, f"{path.name}: no Web Access {button} label"
    assert restart in label[2], f"{path.name}: the {button} label must say that it restarts: {label[2]!r}"
