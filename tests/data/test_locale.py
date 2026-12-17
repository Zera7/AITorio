from __future__ import annotations

import pytest

from aitorio.locale import build_display, load_locale, parse_locale_file


def test_parse_locale_file(tmp_path):
    p = tmp_path / "x.cfg"
    p.write_text(
        "; comment\n# another\n\n[item-name]\niron-plate=Железная плита\n\n"
        "[technology-name]\nautomation=Автоматизация\n",
        encoding="utf-8",
    )
    parsed = parse_locale_file(p)
    assert parsed["item-name"]["iron-plate"] == "Железная плита"
    assert parsed["technology-name"]["automation"] == "Автоматизация"


def test_merge_priority(tmp_path):
    core = tmp_path / "core" / "locale" / "ru"
    base = tmp_path / "base" / "locale" / "ru"
    core.mkdir(parents=True)
    base.mkdir(parents=True)
    (core / "core.cfg").write_text("[item-name]\nfoo=Из ядра\nbar=Только ядро\n", encoding="utf-8")
    (base / "base.cfg").write_text("[item-name]\nfoo=Из базы\n", encoding="utf-8")
    merged = load_locale(tmp_path)
    assert merged["item-name"]["foo"] == "Из базы"  # base overrides core
    assert merged["item-name"]["bar"] == "Только ядро"


def test_real_locale_translations(registry):
    try:
        disp = build_display(load_locale())
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"Factorio locale unavailable: {exc}")
    assert disp.get("item:iron-plate") == "Железная плита"
    assert disp.get("technology:automation") == "Автоматизация"
    # registry display is prefixed and falls back only when a key is absent
    assert registry.display.get("item:iron-plate") == "Железная плита"
    assert registry.display.get("technology:automation") == "Автоматизация"
    assert registry.display.get("recipe:electronic-circuit") != "electronic-circuit"
    assert registry.display.get("category:crafting") == "Сборка"
