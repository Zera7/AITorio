from __future__ import annotations

import socket
import threading
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.slow


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_headless_api_and_state(b0_cfg, tmp_path, monkeypatch, request):
    """Verify /api/*, icons and the flat plan list via a real headless browser.

    Skips explicitly (not silently) when Playwright or its browsers are missing.
    """
    pytest.importorskip("playwright.sync_api")
    import httpx
    import uvicorn
    from playwright.sync_api import Error, sync_playwright

    from aitorio.data import load_registry
    from aitorio.pipeline import build_layout
    from aitorio.web import server as viewer

    out_root = tmp_path / "out"
    monkeypatch.setattr(viewer, "OUT_ROOT", out_root)
    initial = out_root / "B0"
    result = build_layout(b0_cfg, load_registry(viewer.ROOT / "out/registry.json"), initial)
    assert result["validation"].errors == 0
    app = viewer.create_app(initial)
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()

    def stop_server():
        server.should_exit = True
        th.join(timeout=5)

    request.addfinalizer(stop_server)
    base = f"http://127.0.0.1:{port}"
    for _ in range(200):
        try:
            if httpx.get(base + "/api/health", timeout=0.2, trust_env=False).is_success:
                break
        except httpx.RequestError:
            pass
        if not th.is_alive():
            pytest.fail("local viewer server exited before reporting healthy")
        time.sleep(0.05)
    else:
        pytest.fail("local viewer server did not report healthy")

    with sync_playwright() as pw:
        try:
            browser = pw.chromium.launch()
        except Error as exc:
            if "Executable doesn't exist" in str(exc):
                pytest.skip("Playwright Chromium is missing; run playwright install chromium")
            raise
        try:
            page = browser.new_page()
            console_errors: list[str] = []
            page.on("console", lambda msg: console_errors.append(msg.text)
                    if msg.type == "error" else None)
            page.goto(base + "/")
            page.wait_for_function(
                "() => window.__AITORIO_STATE__ && window.__AITORIO_STATE__.ready === true",
                timeout=15000,
            )
            state = page.evaluate("() => window.__AITORIO_STATE__")
            api = httpx.get(base + "/api/layout", timeout=5).json()
            assert state["entities"] == len(api["entities"])
            assert state["bbox"]["width"] == api["bbox"]["width"]
            dom = page.evaluate("() => document.querySelectorAll('#overlay .ent').length")
            assert dom == len(api["entities"])
            assert page.evaluate("() => !!document.getElementById('plan-panel')")
            # alt-mode resource icons + togglable layer
            assert page.evaluate(
                "() => document.querySelectorAll('#overlay .res-icon').length") > 0
            assert page.evaluate(
                "() => !!document.querySelector('#layers input[data-layer=\"icons\"]')")
            page.click('#layers input[data-layer="icons"]')
            page.wait_for_timeout(200)
            assert page.evaluate(
                "() => document.querySelectorAll('#overlay .res-icon').length") == 0
            page.click('#layers input[data-layer="icons"]')
            page.wait_for_timeout(200)
            assert page.evaluate(
                "() => document.querySelectorAll('#overlay .res-icon').length") > 0
            # Icons keep a fixed, small screen size at deep zoom and are centred
            # exactly on the machine/terminal/stub.
            canvas = page.evaluate(
                "() => { const c=document.getElementById('canvas'); const r=c.getBoundingClientRect();"
                " return {x:r.x+r.width/2, y:r.y+r.height/2}; }")
            page.evaluate(
                "([x,y]) => { const c=document.getElementById('canvas');"
                " for (let i=0;i<12;i++) c.dispatchEvent(new WheelEvent('wheel',"
                " {deltaY:-100, clientX:x, clientY:y, bubbles:true, cancelable:true})); }",
                [canvas["x"], canvas["y"]])
            page.wait_for_timeout(300)
            icons = page.evaluate(
                "() => Array.from(document.querySelectorAll('#overlay .res-icon')).map(d => {"
                " const r=d.getBoundingClientRect();"
                " return {w:r.width,h:r.height,entityId:d.dataset.entityId,"
                "   left:parseFloat(d.style.left),top:parseFloat(d.style.top),"
                "   centerX:parseFloat(d.dataset.centerX),centerY:parseFloat(d.dataset.centerY),"
                "   anchorX:parseFloat(d.dataset.anchorX),anchorY:parseFloat(d.dataset.anchorY)}; })")
            assert icons
            assert max(i["w"] for i in icons) <= 24.5
            assert max(i["h"] for i in icons) <= 24.5
            ents = {e["entity_id"]: e for e in api["entities"]}
            for i in icons:
                e = ents[i["entityId"]]
                if e["kind"] == "machine":
                    ex, ey = e["x"] + e["width"] / 2, e["y"] + e["height"] / 2
                else:
                    ex, ey = e["x"] + 0.5, e["y"] + 0.5
                assert abs(i["anchorX"] - ex) < 1e-6, (i, e["entity_id"])
                assert abs(i["anchorY"] - ey) < 1e-6, (i, e["entity_id"])
                assert abs(i["left"] + i["w"] / 2 - i["centerX"]) <= 1.0
                assert abs(i["top"] + i["h"] / 2 - i["centerY"]) <= 1.0
            # Splitter canvas draw uses the PNG's natural size (no stretch).
            splitters = [e for e in api["entities"] if e["kind"] == "splitter"]
            sprite = None
            if splitters:
                direction = splitters[0]["direction"]
                sprite = page.request.get(f"{base}/api/sprites/splitter?direction={direction}")
                if sprite.ok:
                    page.wait_for_function("() => !!window.__AITORIO_SPLITTER_DRAW__")
                else:
                    assert sprite.status == 503, (sprite.status, sprite.text())
            split = page.evaluate("() => window.__AITORIO_SPLITTER_DRAW__")
            if sprite is not None and sprite.ok:
                assert split and split["naturalWidth"] > 0 and split["naturalHeight"] > 0
                assert abs(split["width"] - split["naturalWidth"] * split["scale"]) < 0.5
                assert abs(split["height"] - split["naturalHeight"] * split["scale"]) < 0.5
                # prototype sub-tile shift is applied (contract: entity.extra.sprite_shift)
                ent = next(e for e in api["entities"]
                           if e["entity_id"] == split["entityId"])
                assert split["shiftX"] == ent["extra"]["sprite_shift"][0]
                assert split["shiftY"] == ent["extra"]["sprite_shift"][1]
                assert abs(split["width"] - ent["extra"]["sprite_size"][0] * split["scale"]) < 0.5
            else:
                assert split is None
            plan = httpx.get(base + "/api/plan/options", timeout=10).json()
            assert plan["technologies"] and plan["items"]
            assert plan["items"][0].get("icon", "").startswith("/api/icons/")
            # icon endpoint returns a PNG (real game icon or coloured fallback)
            icon = httpx.get(base + "/api/icons/iron-plate", timeout=10)
            assert icon.status_code == 200
            assert icon.headers.get("content-type", "").startswith("image/png")
            assert len(icon.content) > 100
            # Russian UI: no English static labels
            panel = page.evaluate("() => document.getElementById('panel').textContent")
            for ru in ("Слои", "Метрики", "Предупреждения", "Подсказка", "Конвейеры", "Машины"):
                assert ru in panel, ru
            for en in ("Layers", "Metrics", "Warnings", "Tooltip", "hover the map"):
                assert en not in panel, en
            page.click("#plan-open")
            page.wait_for_function(
                "() => document.getElementById('plan-panel') && "
                "document.getElementById('plan-panel').dataset.ready === '1'",
                timeout=15000,
            )
            modal = page.evaluate("() => document.getElementById('plan-panel').textContent")
            for ru in ("Цели", "Ресурсы", "Здания", "Тиры", "Построить"):
                assert ru in modal, ru
            nav = page.evaluate(
                "() => (document.querySelector('.plan-tabs') || {}).textContent || ''")
            assert "Технологии" not in nav and "Рецепты" not in nav
            assert page.evaluate("() => !!document.getElementById('goal-search')")
            assert page.evaluate(
                "() => !document.querySelector('#plan-targets select')")
            # targets are icons (no textual names), with a name in the tooltip
            page.wait_for_function(
                "() => document.querySelectorAll('#plan-targets [data-target-item]').length > 0",
                timeout=10000)
            assert page.evaluate(
                "() => Array.from(document.querySelectorAll('#plan-targets [data-target-item]'))"
                ".every(r => !!r.querySelector('img.plan-icon'))")
            # clear the config-derived targets, then add processing-unit via search
            page.evaluate(
                "() => document.querySelectorAll('#plan-targets [data-action=\"remove-target\"]')"
                ".forEach(b => b.click())")
            page.wait_for_function(
                "() => document.querySelectorAll('#plan-targets [data-target-item]').length === 0",
                timeout=10000)
            page.fill("#goal-search", "процессор")
            page.wait_for_selector('#goal-suggestions [data-item-id="processing-unit"]', timeout=10000)
            assert page.evaluate(
                "() => !!document.querySelector("
                "'#goal-suggestions [data-item-id=\"processing-unit\"] img.plan-icon')")
            page.click('#goal-suggestions [data-item-id="processing-unit"]')
            page.wait_for_function(
                "() => { const ids = Array.from(document.querySelectorAll("
                "'#plan-resources [data-depth=\"1\"]')).map(e => e.dataset.resourceName).sort();"
                " return JSON.stringify(ids) === JSON.stringify("
                "['advanced-circuit','electronic-circuit','sulfuric-acid']); }",
                timeout=15000,
            )
            # flat list: 4 rows total, every row has an icon, no tree controls/indent
            assert page.evaluate(
                "() => document.querySelectorAll('#plan-resources [data-resource-name]').length") == 4
            assert page.evaluate(
                "() => Array.from(document.querySelectorAll("
                "'#plan-resources [data-resource-name]')).every(r => "
                "!!r.querySelector('img.plan-icon') && !r.style.paddingLeft)")
            assert page.evaluate(
                "() => document.querySelectorAll('#plan-resources [data-action=\"collapse\"],"
                " #plan-resources .plan-collapse').length") == 0
            resources_text = page.evaluate(
                "() => document.getElementById('plan-resources').textContent")
            assert "▾" not in resources_text and "▸" not in resources_text
            assert "Импорт" in resources_text and "Производить" in resources_text
            page.click('.plan-tab[data-plan-tab="resources"]')
            page.wait_for_selector("#plan-resources", state="visible", timeout=10000)
            # expand electronic-circuit -> copper-cable + iron-plate in the same flat list
            page.click('[data-resource-name="electronic-circuit"] [data-action="produce"]')
            page.wait_for_function(
                "() => !!document.querySelector('[data-resource-name=\"copper-cable\"]') && "
                "!!document.querySelector('[data-resource-name=\"iron-plate\"]')",
                timeout=15000)
            ec = page.evaluate(
                "() => { const r = document.querySelector("
                "'[data-resource-name=\"electronic-circuit\"]');"
                " return { state: r.dataset.produceState, machines: r.dataset.machines,"
                " text: r.textContent }; }")
            assert ec["state"] == "produce"
            assert float(ec["machines"]) > 0
            assert "автомат" in ec["text"] or "машин" in ec["text"]
            # the list stays flat after the update (no depth indentation / collapse)
            assert page.evaluate(
                "() => Array.from(document.querySelectorAll("
                "'#plan-resources [data-resource-name]')).every(r => !r.style.paddingLeft)")
            # changing a target rate must keep the produced decision
            page.click('.plan-tab[data-plan-tab="targets"]')
            page.fill('#plan-targets [data-target-rate]', "2")
            page.click('.plan-tab[data-plan-tab="resources"]')
            page.wait_for_timeout(500)
            ec2 = page.evaluate(
                "() => { const r = document.querySelector("
                "'[data-resource-name=\"electronic-circuit\"]');"
                " return { state: r.dataset.produceState, machines: r.dataset.machines }; }")
            assert ec2["state"] == "produce" and float(ec2["machines"]) > 0

            page.reload()
            page.click("#plan-open")
            page.wait_for_selector('#plan-targets [data-target-item="electronic-circuit"]')
            page.fill('#plan-targets [data-target-rate]', "0.5")
            with page.expect_response("**/api/plan/build", timeout=60_000) as submit:
                page.click("#plan-build")
            assert submit.value.ok
            page.wait_for_selector("#plan-panel", state="hidden")
            page.wait_for_function("() => window.__AITORIO_STATE__?.ready === true")
            rebuilt_run = page.request.get(base + "/api/run").json()["run"]
            assert Path(rebuilt_run) == out_root / "ui/ui-plan"
            assert (Path(rebuilt_run) / "plan.json").is_file()
            rebuilt = page.request.get(base + "/api/layout").json()
            assert rebuilt["config"]["targets"] == {"electronic-circuit": 0.5}
            assert page.request.get(base + "/api/validation").json()["errors"] == 0
            assert page.evaluate("() => window.__AITORIO_STATE__.entities") == len(rebuilt["entities"])
            assert page.request.post(base + "/api/run/select", data={"run": str(initial)}).ok
            assert page.request.get(base + "/api/layout").json()["config"]["targets"] == {
                "electronic-circuit": 1.0,
            }
            assert page.request.post(base + "/api/run/select", data={"run": rebuilt_run}).ok
            assert not console_errors, console_errors
        finally:
            browser.close()
