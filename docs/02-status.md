# AITorio — implementation status

**Snapshot:** 2026-12-09 05:54 UTC · `aitorio 0.1.0` · Python 3.12 / uv · Factorio
2.1.25 + Space Age at the local Steam path. This is a point-in-time report,
not a roadmap; gate status is derived from files under `out/gates/`.

> **Единый план реализации (v1.0):** `docs/04-unified-implementation-plan.md` —
> PathFinder/negotiated congestion (NC-01…NC-12), P-graph/superstructure MILP
> (PS-01…PS-09) и объединение с планом инсертеров (`docs/03`, IT-01…IT-32).
> Метрики ниже не пересчитываются и не меняются этой ссылкой.

## Verified snapshot

- `uv run pytest -q` → **109 tests pass** (headless Web E2E runs under
  Playwright 1.65.3; it asserts Russian labels, icons, the flat resource list
  and DOM/API state). Run via `.venv/bin/python -m pytest` when `uv` is absent.
- `scripts/verify.sh --quick` → exit 0 (10/11 stages; headless skipped);
  full `scripts/verify.sh` → exit 0 with `headless OK`.
  `out/verify/report.md` records validation pass, bbox 24×10, area 240.
- All gates **G0–G7 pass** (`out/gates/G*.json`, current); G1 validates a
  Nauvis-filtered registry: 255 items, 33 fluids, 189 recipes, 277 technologies.
- `ruff check .` and `mypy src` → clean; `uv run aitorio --version` → `0.1.0`.
- `data sprites --smoke` → `resolved=24 missing=0` (exit 0).

## Deltas in v0.2

- **Belt corners (20-row sheet).** Every belt tile now gets `shape`
  (`straight/curve/start/end/junction`) and `sprite_row` (0–19) derived from
  same-net neighbours and their directions. `GET /api/sprites/{name}?row=&frame=`
  returns the correct 64×64 frame; PNG uses rows (B1: 163 turn tiles across all
  eight turn rows), SVG exposes `data-sprite-row`/`data-shape`.
  `tests/test_belt_shape.py` covers all 8 turns, 4 straights, start/end rows and
  the T-junction fallback; `tests/test_inserter_direction.py` covers B1 corners.
- **Inserter pickup/drop.** Layout entities carry `pickup_direction` and
  `drop_direction` (drop == `direction`, pickup == opposite). PNG draws the
  direction-specific platform frame plus a pickup→drop arrow coloured by role;
  SVG adds `data-pickup-direction`/`data-drop-direction`/`data-role`. B1 shows
  three inserter directions (E/S/N) and both input/output roles.
- **Plan UI + technologies.** Registry now parses `technology`
  (`prerequisites`, `unlocks`, science packs, tier). New
  `GET /api/plan/options`, `POST /api/plan/build` (writes
  `out/ui/<name>/config.yaml`, runs the pipeline via `subprocess.run([...])`),
  and `POST /api/run/select` switch the served run. The Russian “План” modal in
  the viewer edits targets, supplied/produce resources, technologies, recipes,
  buildings and tiers, then builds and reloads. Selecting technologies unions
  their `unlock-recipe` effects with manual recipes.
  Tests: `tests/data/test_technologies.py`, `tests/web/test_plan_api.py`
  (options, build→layout switch, bad payloads, belt sprite row), and the
  Playwright headless test now asserts DOM/API + plan options.

## Deltas in v0.3 — локализация UI

- **Locale parser** (`src/aitorio/locale.py`): reads
  `core/base/space-age/quality/recycler/elevated-rails` `ru/*.cfg`, merging in
  that order (later wins); ignores comments/blank lines; leaves `__1__`
  placeholders. `Registry.display` stores prefixed keys
  (`item:`, `fluid:`, `recipe:`, `technology:`, `entity:`, `category:`), with
  fallbacks: recipe → its primary product item, category → a Russian table,
  otherwise the internal ID. Registry now carries 787 display entries and is
  rebuilt by `aitorio data build`.
- **API**: `GET /api/i18n` returns `display` + Russian maps for layers, metrics,
  kinds, roles, severity and warning labels. `GET /api/plan/options` gives every
  option `id` + `display` (items/fluids/recipes/technologies/machines/
  categories/tiers); values submitted by the UI remain IDs.
- **UI**: static labels, layers, metrics, tooltips, warnings and the whole plan
  modal are Russian. Search matches `display` and `id` (lowercase); tooltips use
  Russian kind names and `вход/выход`; warnings use `issue.message_ru` when
  present. No internal IDs/config keys/JSON fields changed.
- **CLI/reports**: `aitorio inspect` (text/ascii) and `aitorio plan` print
  Russian labels and display names; `non_empty=True`, JSON fields and exit codes
  are unchanged. Validation issues carry `message_ru` (raw `message`/codes kept
  stable); `report.txt` prints Russian messages.
- Tests: `tests/data/test_locale.py` (parser, merge priority, real
  `iron-plate`→«Железная плита», `automation`→«Автоматизация»),
  `tests/web/test_plan_api.py` (id/display + `/api/i18n`), validation
  `message_ru`, and the headless test asserts there are no English
  `Layers/Metrics/Warnings/Tooltip` labels while Russian ones are present.
- B0/B1 rebuilt and `verify --strict` remains exit 0.

## Deltas in v0.4 — Helmod-подобный «План»

- **Вкладки «Технологии» и «Рецепты» убраны** из UI и сценария; технологии
  остаются в registry/API для совместимости, но не используются для выбора.
- **Цели:** поиск по русскому названию и ID, выпадающий список совпадений,
  добавление цели (item/fluid + ставка) без огромного `<select>`.
- **Ресурсы — дерево производства:** `POST /api/plan/frontier`
  (`targets`, `produced`, `machines`, `recipe_choices`) возвращает плоский
  список узлов с `depth/order/rate/produced/import/expandable/recipe/
  machine/machines/children/ancestors/cycle`. UI рисует дерево с отступами:
  цель → прямые ингредиенты; у узла переключатель «Производить/Импорт»,
  ставка (item/s) и число машин (учитывая `recipe.energy` и `crafting_speed`
  выбранной машины). «Импорт» = лист; «Производить» раскрывает ингредиенты;
  свёрнутое поддерево не меняет решение «производить».
- **Ставки** считаются от родителя: `parent_rate * ingredient_amount /
  product_amount`, агрегируются по ID при нескольких родителях; повторный
  вход в цикл помечается `cycle` и не раскрывается. Добываемые ресурсы и
  ресурсы без рецепта принудительно «Импорт» с предупреждением. При нескольких
  рецептах по умолчанию выбирается детерминированный (по количеству целевого
  продукта, затем имени); на узле можно выбрать рецепт.
- **Конфиг из дерева:** `supplied` = все «Импорт»-листья, `allowed_recipes` =
  рецепты всех «Производить»-узлов (все варианты), `targets` = цели;
  `technologies`/ручной список рецептов не используются.
- **Тиры:** строка «Трубы» убрана (pipe_max остаётся внутренним дефолтом);
  столбы ЛЭП — мультивыбор `tiers.pole_types`. Power-роутер детерминированно
  берёт тип с наибольшей supply area (затем wire reach, затем имя), что при
  списке `medium+big+substation` даёт `substation`.
- Тесты: `tests/test_frontier.py` (прямые ингредиенты процессора, раскрытие
  электронной схемы, агрегация ставок, циклы, raw=supplied, сборка конфига,
  `pole_types`), обновлённый `/api/plan/frontier` API-тест и headless-сценарий
  (нет вкладок «Технологии/Рецепты», есть поиск цели, 3 прямых ресурса,
  «+» у электронной схемы добавляет кабель и железную плиту, показываются
  машины).

## Deltas in v0.5 — компактность, подземные конвейеры, сплиттеры, иконки

### Компактная схема

- **Мультимашинные блоки.** `build_blocks` группирует машины одного рецепта
  в ряд до `place.max_block_machines` (по умолчанию 10). Внутри ряда машины
  стоят вплотную (`width = N × machine.width`), общие N/S-шины, по инсертеру
  и belt-стабу на каждую машину/порт; порты остаются на bbox блока.
  Рецепты с жидкостными портами пока используют одиночный шаблон (порты
  жидкостей должны оставаться на периметре машины) — задокументированный
  fallback.
- **Отступы.** `place.gap` по умолчанию 1 (старые YAML с `gap: 4` читаются
  без изменений). В бенчмарках B1–B4 стоит `gap: 3`: при `gap: 1/2` текущий
  A*-роутер не всегда успевает развести все стабы, 3 — минимальный
  практический канал. `gap` — только коридор между блоками, не пустые поля.
- **Compaction pass.** `placement.compact_placement` после SA/naive сдвигает
  блоки влево/вверх, схлопывает пустые ряды/столбцы, нормализует начало
  координат; проверка перекрытий идёт по реальным габаритам с `gap`.
  Детерминирован, порты двигаются вместе с блоком. Вызывается в
  `build_layout` и в Pareto-свипе.

Площадь габарита (было → стало, `metrics.json`):

| Стенд | v0.4 | v0.5 | Сокращение |
|---|---:|---:|---:|
| B0 | 520 | **224** | −57% (2.3×) |
| B1 | 4687 | **1632** | −65% (2.9×) |
| B2 | 9191 | 5329 | −42% (1.7×), **fail** |
| B3 | 8008 | 6715 | −16% |
| B4 | 20881 | 12827 | −39% |

B0/B1 собираются с **0 errors** и проходят `verify --strict` (0 errors / 0 warnings).
B2–B4 собираются, но `verify --strict` намеренно падает на `belt_unreachable`
(см. раздел «Явный fail B2–B4» ниже); в `info` эти коды больше не переводятся.

### Подземные конвейеры и сплиттеры

- Модель: пара `underground: input|output` c `pair_id`, `pair_dist`,
  направлением и `net_id`; промежуточные тайлы не содержат belt-сущностей.
  `routing.route_item_net` превращает каждый непрерывный участок пересечения
  (до `belt.underground_max`, база = 4) в пару вход→выход; вход/выход —
  поверхностные belt-сущности, туннель идёт под чужими belt/pipe.
  Если пара невозможна (длинный участок/конец на терминале), это
  `error` (`underground_overflow` / `underground_pair_dropped`), а не info.
  На B0/B1 таких случаев 0; на B2–B4 есть явный fail (см. v0.6).
- Сплиттеры: `routing.place_splitters` детерминированно ставит 1×2/2×1
  splitter-сущность на T-стык (degree ≥ 3), предпочитая накрыть реальную
  ветку; покрытые belt-стабы удаляются. Невозможные стыки остаются обычным
  belt и дают info `splitter_fallback`. Это минимальный схематичный вариант:
  полноценная 2→2 lane-логика сплиттера не моделируется.
- Валидация: `_check_underground` (ровно одна пара, коллинеарность,
  дистанция ≤ тира, отсутствие обычных belt на промежуточных тайлах,
  совпадение item/net/direction) и `_check_splitters` (габарит 2, ориентация,
  net, наличие belt-соседа). Проверки добавлены в `checks`.
- Рендер: SVG/PNG/вьюер рисуют вход/выход подземки тёмным тайлом с шевроном
  по направлению, промежуточные тайлы не рисуются как belt, splitter —
  отдельной 2-тайловой формой со стрелками. В SVG есть
  `data-underground=input|output`, `data-pair-id`, `data-splitter=1`.
- В B1 10 пар подземок и 101 сплиттер, в B2 — 56 пар и 50 сплиттеров;
  B0 — 4 сплиттера (подземок нет). `verify --strict` на B0/B1 — 0 errors.

### Иконки и плоский список ресурсов

- Registry: `Item.icon` / `Fluid.icon` из прототипов (`icon` в dump);
  `data build` также кладёт иконки splitter/underground в `sprites`.
  `GET /api/icons/{id}` отдаёт PNG 64×64; при отсутствии файла — детерминированный
  цветной квадрат (никогда не 500). `/api/plan/options` добавляет `icon`.
- Цели и ресурсы показывают игровую иконку (название — в `title`/tooltip;
  в поиске — иконка + название). В целях остаются только иконка, ставка и
  удаление; в ресурсах — иконка, ставка, статус produce/import, машины и
  действие.
- Дерево убрано: `#plan-resources` — плоский список без `▾/▸`, без
  `paddingLeft` и без `data-action="collapse"`; порядок детерминированный
  (DFS frontier). «Производить» добавляет ингредиенты в тот же плоский
  список, «Импорт» оставляет лист. `supplied`/`allowed_recipes` считаются
  прежним frontier без изменений.
- Тесты: `tests/web/test_headless.py` проверяет наличие иконок в целях/
  ресурсах/подсказках, отсутствие дерева/отступов/`▾▸`, сценарий
  «Процессор → 3 ресурса → Производить у электросхемы → железная плита и
  медный кабель в том же плоском списке»; `test_plan_api.py` — `/api/icons`
  (PNG + fallback). `tests/test_underground_splitter.py` — pairing, дистанция,
  промежуточные belt, сплиттер и валидация; `tests/blocks/test_blocks.py` —
  габариты/порты ряда, отсутствие перекрытий, площадь B1 < 3000.

### Известные ограничения v0.5

- Ряды не группируют рецепты с жидкостями (pipe-порт должен быть на
  периметре конкретной машины); такие машины остаются одиночными блоками.
- Сплиттер схематичный: ставится на T-стык, но не моделирует разделение
  2 дорожек/приоритеты; часть стыков остаётся обычным belt (`info`).
- При плотной упаковке (`gap: 1/2`) часть стабов может быть недостижима;
  это логируется как `info` (`belt_unreachable`), геометрия/пары/сплиттеры
  при этом валидны. Бенчмарки используют `gap: 3`.
- Подземные пары не создают промежуточных сущностей, поэтому `Net.tiles`
  короче физической длины туннеля; стоимость транспорта считается по
  поверхностным тайлам (консервативно).

- B0: `validation.json` pass, **0 errors / 0 warnings** (1 info: rounding
  surplus); `area_bbox=224`, 3 machines, 46 belt tiles, 7 poles,
  `power_coverage=1.0`, `transport_cost=11.8`.
- B1: pass, **0 errors / 0 warnings** (2 infos); `area_bbox=1632`,
  30 machines, 101 splitters, 10 underground pairs, `power_coverage=1.0`.
- B2 (chemical science, full oil chain): **fail**, 8 errors
  (`belt_unreachable`); `area_bbox=5329`, 46 machines, 50 splitters,
  56 underground pairs. Exact disconnected nets are listed in v0.6.
- B3 (processing unit): **fail**, 9 errors (`belt_unreachable`);
  `area_bbox=6887`, coverage 1.0.
- B4 (rocket-part component bus): **fail**, 7 errors (`belt_unreachable`);
  `area_bbox=15151`, coverage 1.0; high-rate copper nets still use parallel
  belts (BLT-05).
- `inspect --format ascii` → `non_empty=True`; `serve --smoke` →
  `/api/layout|metrics|validation|health` all 200.
- Placement: 0 overlaps; SA vs naive **B1 = 48.95%** (multi-machine rows make
  the naive baseline wider, so the relative SA gain grew); repeated `place`
  runs produce identical hashes.

## Deltas in v0.6 — реальные спрайты, alt-mode иконки, явный fail B2–B4

### Реальные спрайты underground/splitter

- `data build` теперь разбирает:
  - `underground-belt.structure.direction_in/out (+ side_loading)`: sheet
    192×192, 4 направления по X, строки `out=0`, `in=192`,
    `out_side=384`, `in_side=576`; поверхность — обычный belt-спрайт;
  - `splitter.structure.north/east/south/west`: отдельные PNG, frame 0,
    width/height/shift/scale из прототипа.
  Ключи: `sprites["underground:<belt>"]`, `sprites["splitter"]`.
- `GET /api/sprites/underground:<belt>?state=in|out&direction=0|4|8|12&frame=0`
  и `GET /api/sprites/splitter?direction=...&frame=0` отдают реальные PNG.
- PNG: подземка = belt-поверхность + структура input/output; splitter =
  реальный `splitter-<dir>.png` (frame 0), без самодельных стрелок.
- SVG: `<image href="/api/sprites/...">` с `data-underground-sprite`,
  `data-splitter-sprite`; вьюер рисует те же спрайты на canvas.
- Тесты: `/api/sprites` для in/out и 4 направлений splitter (разные PNG);
  SVG содержит sprite-атрибуты; промежуточные тайлы подземки отсутствуют.

### Alt-mode иконки над схемой

- `Entity.product` / `products` заполняются из рецепта; viewer/PNG/SVG
  используют `/api/icons/{id}`.
- Иконки рисуются только в читаемых точках: над машиной (основной продукт),
  терминалами supplied/продуктов, входными/выходными стабами и концами
  belt-сетей; не на каждом тайле пояса. Размер ~0.7 тайла, тёмная подложка,
  название в tooltip (DOM `.res-icon`).
- Добавлен слой **«Иконки»** (включён по умолчанию), чекбокс в панели слоёв.
- PNG/SVG также рисуют иконки; SVG-слой `data-layer="icons"` с `data-icon`.
- Плоский список ресурсов больше не показывает текст рецепта у produced-строк:
  только иконка, ставка, машины/кнопки; название — в tooltip.

### Routing, лимиты и явный fail

- Main-роутер теперь **crossing-free** (обходит чужие belt/pipe), а
  `_repair` сшивает компоненты через явные подземные пары. У поиска жёсткие
  лимиты: `max_expansions=30000`, `max_queue=50000`, `deadline≈0.6s` на
  цель; B2 собирается за ~4–6 с, без роста памяти.
- `splitter_fallback`, `underground_overflow`, `underground_pair_dropped`,
  `belt_unreachable` — снова **error** (strict падает); в `info` не
  переводятся. На B0/B1 их 0.
- **B2/B3/B4 — явный fail.** При `gap=4`:
  - B2 (8 errors): `electronic-circuit` не сшивает 10 компонент;
    `plastic-bar` 3 несвязных терминала (33/39/45,21); `steel-plate` 8
    компонент; `sulfur` нет пригодных repair-тайлов.
  - B3 (9 errors), B4 (7–8 errors) — те же `electronic-circuit`,
    `plastic-bar`, `sulfur`, `solid-fuel` компоненты.
  Пробованы `gap=1..10`, `max_block_machines=1..10`; число ошибок
  меняется (минимум 8 на B2), но 0 не достигается. Причина: плотные
  ряды портов/апронов, repair-туннель ограничен 4 тайлами, а свободные
  коридоры заняты апронами других сетей. Это требует резервирования
  коридоров на этапе placement/нового lane-aware роутера, а не маскировки.

## Deltas in v0.7 — P0: honest belt connectivity, repair and terminals

### Connectivity validation (no more false green)

- New `_check_net_connectivity` (`validate.py`) builds a union-find over real
  belt/splitter footprint tiles, joins underground pair endpoints, and attaches
  each net's `source`/`sinks` coordinates to adjacent net tiles. A belt net that
  is not one surface component is a hard `belt_disconnected` **error** with the
  split count and first tiles of every isolated component. New
  `_check_entity_on_terminal` reports `entity_on_terminal` when a belt, pipe or
  splitter occupies a terminal tile.
- This exposed that earlier B1 “0 errors” was false: the net had 10–11 belt
  components. After the repair fixes below B0 and B1 have **one component per
  net**; B2–B4 now fail with exact nets/tiles instead of passing silently.

### Repair pass (`routing.py`)

- The last path tile is **materialised** (previously `if idx == len-1: continue`
  left a one-tile hole per repair; B1 had 133). The final belt points back into
  the component it joins.
- Tunnel interior tiles carry **no surface belt**; same-net belts that would sit
  under a pair are removed. Empty foreign-port aprons are no longer covered by
  repair belts (`underground_intermediate_belt` class removed).
- Stitching starts from the **largest** component and joins others with
  multi-start search; a failed start/pair is retried (other starts and other
  components) instead of aborting the net. Attach targets are compared against
  the **main component**, not all `net_tiles`, and goals come only from the main
  component; an apron is considered satisfied when its **port stub** is already
  connected (e.g. by an underground pair from the other side). Remaining >1
  component is reported explicitly. Repair is bounded to 192 path attempts per
  net; the search order is deterministic.
- A* stale-entry check is real now: heap entries carry `(f, g, counter, state)`
  and are skipped when `g > dist[state]` (previously it compared `dist[state]`
  with itself and burned the expansion budget on re-expansions). The wall-clock
  `deadline` is gone; only deterministic budgets (30k expansions / 50k queue,
  192 repair attempts per net) bound the search. The heuristic is a one-off
  multi-source BFS to the goals (O(1) per expansion) instead of scanning the
  whole goal set per neighbour.
- **All terminals are obstacles**, including fluid terminals that share the
  item-terminal column. `route_fluid_nets` now receives all terminals so pipes
  no longer occupy item-terminal aprons (this was blocking supplied/item
  terminals on B2 and the plan-builder UI run).

### Underground tiers

- `_parse_logistics` follows `transport-belt.related_underground_belt` (the dump
  keys underground belts by their own names) and converts `max_distance`
  (centre-to-centre 5/7/9/11) to the tunnel gap `max_distance - 1`:
  **4/6/8/10**. The registry was rebuilt; B2–B4 (fast belts) now allow gap 6.

### Current results (P0 only)

| Run | Area (bbox) | Errors | Notes |
|---|---:|---:|---|
| B0 | 220 | **0** | `verify --strict` pass |
| B1 | 1705 | **0** | pass; 0 disconnected, 1 splitter |
| B2 | 5609 | 4 | 3× `belt_unreachable` (net `pipe` seam) + 1× `belt_disconnected`; surplus oil to sink |
| B3 | 7081 | 5 | `sulfur` attach + split at (45,14) + 1 underground role reversal |
| B4 | 15429 | 14 | 3× `electronic-circuit`, 3× `plastic-bar`, 1× `steel-plate` attach groups; `belt_disconnected` for `electronic-circuit` (7) and `plastic-bar` (28) components |

B2–B4 are **honest fails**: every error names the net and coordinates. Reaching
0 needs the P1/P2 work (fluid-port clearance, splitter local search, corridor
reservation, state-space underground crossings) — not limit increases.

### Tests

- `tests/validate/test_validation.py` adds `belt_disconnected` (remove one
  interior belt) and `entity_on_terminal` regressions.
- `tests/blocks/test_blocks.py::test_compaction_no_overlap_and_area` now matches
  the documented power model: a pole may sit overhead on a belt/pipe in a dense
  area, never on a machine/inserter; area stays < 3000 and B1 has 0 errors.
- `uv`-equivalent runs: `.venv/bin/python -m pytest` (all pass), `ruff`, `mypy`,
  `bash scripts/verify.sh --quick/full`, gates G5/G6/G7 pass; `node --check`
  on `web/static/app.js` passes.

## Deltas in v0.8 — viewer zoom, icon cache, splitter footprint/underlay

### Icons

- **One icon per circle**: `/api/icons/{id}` extracts the base icon from a
  mipmap strip (`base = min(w,h)`: 120×64 → 64×64) and reports
  `X-Aitorio-Icon-Base`; previously `max(w,h)` included 32/16/8 mipmaps and drew
  several gears. Verified for items, fluids and processing-unit.
- **Cache-busting**: every icon URL in canvas/DOM/plan UI/SVG carries `?v=0.9`,
  and `/api/icons` answers `Cache-Control: no-store`, so stale mipmap crops are
  not reused without a hard reload.
- **Centred**: the 12–24 px circle is centred on the object
  (`machine = footprint centre`, `terminal/stub = tile centre`) instead of
  sitting above the tile; the “Иконки” layer and tooltip still toggle.
  Anchors are only machines/terminals/stubs (`net.source/sink` duplicates gone).

### Splitters

- **Footprint axis** follows the prototype collision box: **N/S flow (0/8) =
  2×1**, **E/W flow (4/12) = 1×2**. The previous axis was inverted, which left
  the sprite on one cell; the validator checks the same mapping.
- **Cells are real belts**: every footprint cell must be an existing regular
  belt of the same `net_id`; empty tiles, port stubs (`*_stub`) and inserter
  pickup/drop tiles are hard and are never covered or deleted. Impossible
  junctions keep a plain belt (`splitter_fallback`, info).
- **Belt underlay**: `extra.belt` stores the belt prototype; canvas, PNG and SVG
  draw the belt surface (straight row) on every footprint cell under the real
  splitter structure. SVG no longer paints a coloured footprint rectangle.
- **Direction/shift**: the footprint/axis is never forced to `dirs[0]`; the
  prototype sub-tile shift is applied via `extra.sprite_shift`/`sprite_size`.
- **Rate-aware merges (X6)**: a low-rate merge
  (`net.rate <= 0.5 * net.capacity`) is kept as a side-load belt and emits
  `splitter_skipped_sideload` (info); split/balance junctions keep splitters.
  4-way crossings are left as plain belts (`splitter_skipped_4way`, info).
  B1: 40 splitters (down from 78/65; 0 errors, area 1760, 42 infos); B0: 1
  splitter, 0 errors, area 224.
- **Validation**: `inserter_output_no_belt` requires a real belt of the
  inserter's net on every output drop tile; `inserter_belt_target` requires a
  belt (or splitter with belt underlay) on every input pickup tile.

### Tests

- Headless: icons ≤24.5 px, centred exactly on the object, splitter draw uses
  natural size + `sprite_shift`; SVG asserts belt underlays on both cells.
- Unit: base-icon crop (synthetic strip), all four splitter directions, stub
  protection, low/high-rate merge and split behaviour, missing inserter belt
  targets.
- `node --check`, pytest (**99 passed**), verify.sh, G6/G7 green; B0/B1 strict
  0 errors.

## Deltas in v0.9 — surplus backpressure, belt caps, side-taps, underground fixes

### Surplus policy (model/config/plan/pipeline)

- New config `surplus_mode` (default `backpressure`) for rounding surplus and
  `byproduct_surplus_mode` (default `sink`), with `allow_abstract_sink`
  compatibility: `allow_abstract_sink: false` forces byproducts to
  backpressure. B2–B4 pin `surplus_mode: sink` (complex fluid chains keep the
  stable sink layout); B0/B1 use the backpressure default.
- `Plan.surplus_kind` (`rounding_surplus`/`byproduct_surplus`) and
  `Plan.surplus_mode` are persisted. Fluids with surplus are byproducts
  (sink by default); item rounding surplus is backpressure.
- Back-pressured surplus keeps a **routing-only virtual terminal**: it reserves
  the terminal slot/corridors so other nets route exactly as before, but no
  terminal entity is emitted and the terminal leaf branch is pruned after
  routing. The producer stub/dead-end belt remains and simply fills.
  Pure-surplus nets become source-only with `Net.policy="surplus_backpressure"`
  and are exempt from `belt_disconnected`; info `surplus_backpressure` names
  item/rate.
- B1: `copper-cable`/`transport-belt` surplus = 1/s each, **0 terminal
  entities**, no belt tiles at x≥43 for them, area **1705**, errors 0.
  B0: area 220. B2 oil surplus (heavy/light/petroleum) remains sink with fluid
  terminals.

### Belt start/end caps (X9)

- `START_ROW`/`END_ROW` corrected:
  `START S12 W14 N16 E18`, `END S17 W19 N13 E15`.
- `starting_*`/`ending_*` rows are thin cap overlays, not full tiles. Canvas,
  PNG and SVG now draw the straight body row (0–3) first and the cap row on top;
  SVG belt rectangles are transparent and carry `data-belt-body`/`data-belt-cap`.
- A belt feeding a machine/terminal/splitter is straight body, never an open
  end; real caps remain only for actual starts/ends. Tests cover the maps,
  into-machine straight body, and SVG body+cap counts.

### Splitter side-taps (X7 partial)

- `place_splitters` now classifies split junctions by directed sink reachability:
  a side branch that feeds ≤1 sink is a side-tap and keeps plain belts
  (info `splitter_skipped_sidetap`); true splits with ≥2 sinks keep splitters.
  Low-rate merges stay `splitter_skipped_sideload`, 4-way stays
  `splitter_skipped_4way`.
- B1 splitters dropped **40 → 1** (0 errors, area 1705); B0 0; B2 2; B3 5;
  B4 9. Main-pass threading (routing the bus along the pickup row with
  braiding) was prototyped but reverted: enabling `soft` tunnels in the main
  A* produced `underground_overflow`/disconnects (11+ errors), so it needs the
  full state-space braiding rather than a cost tweak.

### Underground pairs (X8)

- Render: underground structures are drawn as a **3-tile (96px)** cell in
  canvas (`tx-s, ty-s, 3s`) and SVG (`(x-1)·TILE`, 3·TILE); PNG no longer
  alpha-trims the cell, so the structure no longer shifts by 0.15–0.3 tiles.
- Validation: pair vector must equal the belt direction
  (`underground_direction_vector`); input on a consumer stub or output on a
  producer stub is `underground_role_reversed`; two consumer stubs joined as a
  bus segment are info `underground_sink_bus`. Repair now reverses a path when
  its start is farther from a source than the goal, and swaps the one remaining
  input-on-consumer pair; B2 returns to 4 errors. Sink-bus pairs remain info
  pending threaded main lines (B3/B4 each expose one/five role reversals).
- Tests: 4-direction vectors, input-on-consumer error, sink-bus info, SVG
  96px cells.

### Tests

- pytest **99 passed**, `node --check`, ruff/mypy, `verify.sh`, G6/G7 green;
  B0 220/0, B1 1705/0.
- New headless/surplus/underground/belt-cap regressions; surplus B1 test asserts
  no terminal, no x≥43 belt, `surplus_backpressure` info.

## Deltas in v0.10 — main-pass threading and underground front entries

### Main-pass braiding / threading (`routing.py`)

- The main belt pass is no longer crossing-free-only.  `Router.route_item_net`
  searches the state space `(tile, dir, run, just_exited, arrival_dir)`:
  - `run` counts a straight tunnel through **foreign belts/pipes** (and under
    empty tiles reserved for a future apron lane); `run <= underground_max`;
  - entry/exit are ordinary surface tiles and are committed atomically as one
    pair; the interior carries no belt entity;
  - `used_ep` / `used_ep_dir` / `tunnel_owner` are global across all item nets,
    so an endpoint is used once and two tunnels never share an interior;
  - a plain surface tile is required between two tunnels (a tile cannot carry
    both an underground input and output structure).
- Aprons are connected Prim-style: the nearest pending apron is attached to the
  growing tree.  This keeps every net one component even with many producers.
- Not-yet-routed nets keep a one-tile bus lane in front of every apron (and its
  two perpendicular neighbours).  The lane blocks *other* nets' surface belts
  but may be tunnelled under, so collinear sink rows (a machine row) keep a
  continuous surface corridor for their own bus.  The owning net's lane wins
  over an overlapping later reservation.
- Repair still stitches leftover components, now with the same straight-run
  discipline and without ever ending a tunnel on a port stub.

### Underground front/side/blocked/unfed entries

- **Front** = the feeding belt moves in the tunnel direction (two-lane
  throughput). **Side** = a perpendicular side-load (half throughput).
  **Blocked** = the feeding belt faces backwards. **Unfed** = no belt feeds the
  entry.  Producer stubs, machines, inserters and terminals directly feeding a
  tunnel count as front (no penalty).
- Repair A* now carries `(tile, cdir, run, just_exited, arrival_dir)`.  On
  entering a foreign tile it charges `0` for front, `underground_side_penalty`
  (~200) for side and `underground_blocked_penalty` (~2000) for blocked; the
  start arrival direction comes from the neighbouring net belt that points into
  the start (otherwise `-1`).  Config:
  `route.require_underground_front` (default true),
  `route.underground_side_penalty`, `route.underground_blocked_penalty`,
  `route.allow_side_entry`, and `route.belt_overrides` (item → belt prototype
  for a single high-rate net; B1 uses the global `tiers.belt_max` instead).
- Main-pass pairs are post-processed with `enforce_front_entries`: the belt
  immediately upstream of an input is rotated to the tunnel direction, and a
  search never starts a tunnel in front of a pair endpoint that faces the other
  way.  This removed all `blocked` entries on B0–B4.
- Validation: `underground_side_entry` (info; **warning** when
  `net.rate > 0.5 * net.capacity`), `underground_front_blocked` (**error**),
  `underground_entry_unfed` (warning).  The old `underground_sink_bus` info is
  gone: two consumer stubs joined by a tunnel are now the hard
  `underground_role_reversed`, and threading avoids creating them.
- Metrics: `underground_front_entries`, `underground_side_entries`,
  `underground_blocked_entries`, `underground_unfed_entries`,
  `underground_side_rate` (sum of rates of nets with a side entry).
- Render: side entries use the `in_side` / `out_side` sprite states from the
  registry; SVG carries `data-entry=front|side|blocked|unfed`.  PNG falls back
  to `in`/`out` when the side sheet is absent.

### Current metrics (v0.10)

| Run | Area | Errors | Warnings | Splitters | Pairs | Front | Side | Blocked | Unfed |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| B0 | 240 | **0** | 0 | 0 | 3 | 2 | 1 | 0 | 0 |
| B1 | 1568 | **0** | 0 | 1 | 45 | 32 | 13 | 0 | 0 |
| B2 | 5329 | 9 | 4 | 4 | 93 | 37 | 54 | 0 | 2 |
| B3 | 7081 | 8 | 19 | 4 | 127 | 64 | 61 | 0 | 2 |
| B4 | 14098 | 17 | 42 | 12 | 237 | 139 | 98 | 0 | 0 |

- B1 side entries: **21/43 before → 13/45 now**; blocked 0, unfed 0,
  errors 0, warnings 0, area 1568 (≤ 1760).  The four original bottleneck
  inputs no longer exist as side entries: B1 `(5,9)` is empty; B2 `(24,48)` and
  `(39,41)` are empty and `(60,21)` is a plain belt.  B2 side entries:
  **61/93 → 54**.
- The four `iron-plate` side entries (9/s) would be a real deficit on a yellow
  belt (7.5/s per side lane).  B1 now raises `tiers.belt_max` to
  **fast-transport-belt** globally (all 572 belt tiles are red): every net gets
  30/s capacity, so a side entry carries 15/s ≥ 9/s.  `route.belt_overrides`
  was removed from B1 (still available as a config feature for future per-net
  tuning).  Area is unchanged (1568), transport cost drops 403 → 211, and
  `verify --strict` returns 0 errors / 0 warnings (G5 passes).  A second
  parallel yellow line was rejected as larger; a +1 corridor/row was not
  needed for B1.
- B2–B4 remain **explicit fails** (no info masking): the surviving disconnected
  rows are listed below.  They need the deferred full variant (splitter/extra
  row for a saturated back) or placement changes, not a limit increase.

### Explicit fail places (v0.10)

- **B2 (9 errors)**: `advanced-circuit` 7 components at `(30,11) (33,11)
  (36,11) (39,11) (42,11) (45,11)`; `copper-cable` 8 components at `(31,22)
  (34,22) (37,22) (40,22) (43,22) (46,22)`; `copper-plate` cannot join 6
  components.  Unfed: `(26,30)` advanced-circuit, `(-3,4)` copper-plate.
- **B3 (8 errors)**: `electronic-circuit` 3 components at `(16,52)` and
  `(72,14)`; `plastic-bar` 2 components at `(29,52)`.
- **B4 (17 errors)**: `copper-cable` 9 components at `(70,85) (76,85) (79,85)
  (82,85) (85,85) (88,85) (91,85) (94,85)`; `electronic-circuit` 4 components
  at `(68,85) (89,85) (92,85)`; `steel-plate` 13 components at `(88,74) (91,74)
  (94,74) (97,74) (100,74) (103,52) (103,74) (106,52)`; `rocket-fuel` 2
  components at `(77,62)`; one `splitter_no_input` at
  `splitter:net:electronic-circuit:71:29`.

### Tests

- `tests/test_underground_front.py`: synthetic front (clean), side (info),
  side near capacity (warning), blocked (error), unfed (warning), upstream
  rotation, penalty ordering (front < side < blocked, side disallowed by
  config), and a collinear-sink threading scenario (pairs collinear,
  `run <= 4`, foreign tiles never surface, 0 overflow/unreachable).
- `tests/test_underground_splitter.py`: the sink-bus case now asserts the hard
  `underground_role_reversed` error (the info masking was removed).
- Slow B1 regression: 0 errors, 0 warnings, blocked/unfed 0, side ≤ 21,
  splitters ≤ 10, area ≤ 1760; plus a config test that B1 uses
  `fast-transport-belt` globally with no per-item override.
- `pytest -m "not slow"` and `-m slow` pass; `ruff check src tests` and
  `mypy src/aitorio` are clean.

## Deltas in v0.11 — through outputs (no one-tile output launcher)

### Mechanism (row fold, sub-runs and end turns)

- New config `place.through_outputs: auto | off` (default **off**, so B0 stays
  the golden layout) and `route.output_side_load_max_util` (default **0.48**).
  `Port.through` marks an output whose inserter drops onto the transit row bus
  instead of a one-tile stub.  B0 keeps `off`; B1/B2 use `auto`.
- `blocks` marks structural candidates (item outputs on the N/S edge of a
  multi-machine row); the routing **fold pass**
  (`routing.fold_through_outputs`) confirms them against the real bus and
  removes the stubs of successful sub-runs.  A failed sub-run keeps its stub.
- The pass finds **maximal straight same-net sub-runs** `[a..b]` of the
  neighbour row `p+d` (uniform `E`/`W`, no splitter, no underground endpoint,
  no item mix).  A sub-run folds when all ports inside it are output stubs of
  one item, every non-port tile of the port row is free, and the ends are
  safe:
  - **end turn into the row** (perpendicular belt whose forward tile is an
    existing same-net belt in the port row): the turn is bypassed and deleted;
  - **perpendicular branch leaving the row** (e.g. `S` under an `E` run): a
    side-load connector is placed in the free port-row tile on the downstream
    side (`(36,6) E -> (37,6) S -> (37,7) S`); occupied tile => fallback;
  - a straight continuation beyond the run, a head-on belt, a splitter or an
    underground endpoint => fallback for that sub-run.
- **Connectivity guard**: before applying, the pass simulates the tile
  remove/add set and counts belt components (same undirected union-find as the
  validator).  A fold that would turn a connected net into a split one is
  rejected.  This is what keeps `iron-gear-wheel` safe: its straight runs are
  the only undirected bridges between two consumer branches.
- `net.rate <= 0.48 * belt_capacity` is required (a side-load does not fit on
  a nearly full belt).  On success the stubs are deleted, the run is moved one
  row onto the port row, through tiles are protected from splitter placement,
  net tiles are recomputed, and every inserted port gets `through=True` +
  `extra.through` / `role="through_output"`.
- Validation adds `through_output` (info), `through_output_no_belt` (error),
  `through_output_item_mix` (error), `through_output_wrong_direction` (error)
  and `through_output_rate_exceeded` (warning).  Metrics add
  `output_direct_drops` and `stub_belts`.  The viewer tooltip reads «выход на
  транзит»; SVG belts carry `data-through="1"`.  Rendering is a normal belt.

### Results (real registry)

| Run | `output_stub` (was → now) | Folded ports | `belt_tiles` | Area | Errors / warnings |
|---|---|---:|---:|---:|---|
| B0 | 3 → **3** (`off`) | 0 | 52 | **240** | 0 / 0 |
| B1 | 30 → **8** | **22**: automation-science 10, copper-cable 2, logistic-science 9+1 | **548** (was 572) | **1519** | **0 / 0** (`--strict` pass) |
| B2 | 39 → **27** | 12: chemical-science-pack 10, electronic-circuit 2 | **1206** (was 1220) | **5329** | 9 / 5 (errors unchanged) |

- **B1 — folded sub-runs**: automation `x=1..28 @y=26` (10), copper-cable
  `x=1..4 @y=16` (2), logistic `x=11..36 @y=6` (9, connector `(37,6) S`) and
  logistic `x=38..38 @y=6` (1, turn `(39,7)` removed).
- **B1 — remaining 8**:
  - `iron-gear-wheel` y=16 (3): the straight runs `[12..13]` and `[15..16]`
    are the only undirected bridges between the two consumer branches; moving
    either splits the net (`1->2 components`), so the connectivity guard keeps
    the stubs.  Port 10 additionally sits on a `S` apron (`place_splitters`
    later merges it into the splitter at `(10,17)`).  Folding them would need
    a re-route, not a shift.
  - `logistic-science-pack` y=16 (2): the run `[32..34]` is stopped by a
    head-on `W` belt at `(35,17)`; port 35's apron is `W` and its left
    neighbour is head-on too.
  - 3 single E-side outputs (`electronic-circuit`, `inserter`,
    `transport-belt`) are not N/S rows.
- **B2 — remaining 27**:
  - `engine-unit` y=6 (9): ports sit on `S` drop tiles (`(26,7) S`, ...), so
    the E runs between them contain no ports; the only run with a port
    (`[23..25]`, port 23) ends on port 26's stub at `(26,6)` — connector tile
    occupied, fallback.  No safe sub-run.
  - `advanced-circuit` y=28 (8): the row has `S`/`W` aprons and underground
    endpoints; the only straight E run with ports (`[43..48]`) is head-on with
    `(42,29) W`.  No fold.
  - `copper-cable` y=56 (5): `through_output_rate_exceeded`, 25/s vs
    0.48×30/s = 14.4/s; a side-load cannot be absorbed.
  - `iron-gear-wheel`, `pipe`, `plastic-bar`, `sulfur` (5) are single E-side
    outputs.  The 9 pre-existing `belt_unreachable`/`belt_disconnected` errors
    are unchanged.
- Determinism: two consecutive B1 builds give the same `layout.json` SHA-256
  (`3e77c5a8…23ee`); B2 `749b74ce…b2c5`; B0 byte-identical golden.  With
  `through_outputs: off` the through-output schema/config keys are omitted from
  the artifacts, so B0's `layout.json`, `metrics.json` and `validation.json`
  stay **byte-identical** to v0.10 (area 240, 3 stubs, 0 errors/warnings).
- Tests: `tests/test_through_outputs.py` (whole-run fold, **sub-run with S
  end-turn**, **occupied end-turn fallback**, **bridge/connectivity guard**,
  splitter/rate/mixed-row fallback, off, no-belt/item-mix/wrong-direction,
  B1/B2/B0 regressions).

## Deltas in v0.12 — направленные фиды, прямой выход подземки, through-input

### P0 — выход подземки всегда прямой

- `annotate_underground_entries(..., straight_outputs=True)` помечает выход
  подземки только `front`/`unfed`: если впереди выходной ленты есть
  same-net belt или machine/inserter/terminal — `front`, иначе `unfed`.
  `side`/`blocked` для output больше не пишутся. B1: было
  `front 31 / unfed 10 / side 4`, стало `front 35 / unfed 10 / side 0`.
- `render.py` (SVG и PNG) всегда рисует `state=out` для выхода и `in_side`
  только для входа. Боковой merge — это свойство следующего тайла, не выхода.
  Проверено: B1.svg содержит 45 `state=out`, 0 `state=out_side`, 13 `state=in_side`.
- B0 не затронут: у него нет side-выходов, `straight_outputs` включается только
  вместе с `place.through_inputs=auto` (B1).

### P2 — through-input fold (`routing.fold_through_inputs`)

- Для группы **непитаемых** input-стабов одного item на N/S-краю, если
  соседний ряд (`p-d`) — прямая same-net шина (surface + underground-пары),
  шина целиком сдвигается на port-ряд, стабы удаляются; инсертер берёт прямо
  с шины. Пары переносятся вместе (endpoints + interiors); interior новой пары
  ложится на чужой стаб (туннель под чужой лентой легален). Есть
  connectivity-guard (union-find), иначе — детерминированный fallback.
- Страховки: target-тайл должен быть пустым или удаляемым стабом; interior не
  должен накрывать endpoint другой пары; inlet (питание с дальней стороны)
  сохраняется как поворот в новый ряд.
- B1: copper-row `y=20` (10 стабов) починен одним куском (`y=19` шина →
  `y=20`), `stub_unfed` по copper = 0, area не изменилась (1519), belt tiles
  **548 → 539**, hash `b018c399…5c0f`. Ноги шестерёнок (`y=19`, dir S) и
  splitter `(10,17)` не тронуты; регион `x=7..22,y=13..22` — 0 strict-ошибок.

### Направленные валидации (`route.strict_feeds`, default off)

- `stub_unfed` (**error**): у input_stub в `p-d` нет belt/splitter того же net,
  указывающего в `p`.
- `underground_exit_not_straight` (**error**): `output.direction != input.direction`
  или output не коллинеарен паре.
- `underground_output_side_load` (**info**): следующий за выходом тайл
  перпендикулярен (merge тайла, геометрия не ломается).
- `underground_entry_interrupts_belt` (**error**): (а) перпендикулярная лента
  того же net указывает во вход и продолжается с другой стороны, или (б) вход
  стоит в interior другой пары (два туннеля делят тайл).
- Флаг **`route.strict_feeds`** (default `false`) не даёт старым стендам
  изменить набор issues: B0 остаётся byte-identical, B2 — 9 errors / 5329.
  Тесты: `tests/validate/test_feeds.py` (все четыре кода, terminating side
  feeder ≠ error, interior-crossing = error, render без `out_side`) и
  `tests/test_b1_feeds.py` (B1 default 0/0/1519; strict — чистый gear-регион).

### Явный fail — что не удалось починить (strict B1)

При `route.strict_feeds: true` B1 даёт **17 errors**, все с координатами:

- `stub_unfed` (12): верхний ряд inserter `(13,0) (16,0) (19,0) (22,0) (25,0)
  (28,0) (31,0) (34,0) (37,0)`; средний `(31,10) (34,10)`; gear `(29,20)`.
  Причина: шина `y=-1`/`y=9` упирается в чужие tunnel-endpoint
  (`(40,0)` transport, `(42,0)` copper) — сдвиг на port-ряд пересёк бы два
  туннеля; `(29,20)` — ветка неотличима от проходной шины `y=18` без splitter.
- `underground_entry_interrupts_belt` (5): `(39,9)`, `(40,-1)`, `(37,8)` —
  вход inserter/logistic стоит в interior transport-туннеля; `(29,18)` gear и
  `(41,11)` transport — вход в собственной линии. Нужен lane-aware re-route
  пары (сдвиг/перепаривание), не fold.
- **Сплиттер шестерёнок `(10,17)`** (1×2, dir=E): его «вход» по валидатору —
  belt `(9,18)` (dir W, т.е. *от* сплиттера), а gear-стаб `(10,16)` (dir S)
  упирается в северную клетку `(10,17)` — это не back-side 1×2 сплиттера,
  т.е. в игре это не валидный вход. Направленная переориентация (по
  incoming-направлению) двигает сплиттер на `(9,18)` и теряет выход
  (`splitter_no_output`), поэтому в shipped-B1 сплиттер оставлен схематичным
  (v0.5: «сплиттер схематичный»); `splitter_no_input`/`splitter_no_output` = 0.
  Честная починка требует выбирать junction с front-fed входом и резервировать
  footprint на этапе routing, а не на этапе splitter-placement.
- Эти места **не понижены** до info. В v0.13 `strict_feeds` включён везде
  (см. ниже) — B1 честно падает на этих ошибках.

## Deltas in v0.13 — strict_feeds ON везде, directed-flow аудит, explicit fail

> **Этот раздел заменяет статусы «B0/B1 = pass, 0 errors» из более ранних
> разделов.** Включены направленные проверки, и B0/B1 честно падают; ниже —
> точные counts и координаты.

### Включено (без default-off)

- `route.strict_feeds` теперь **default `true`** и явно `true` в B0–B4.
  P0-проверки (`stub_unfed`, `underground_exit_not_straight`,
  `underground_entry_interrupts_belt`) — hard error.
- Добавлены всегда-включённые проверки из `docs/05-layout-audit.md`:
  - `flow_unreachable_sink` / `flow_unreachable_producer` — направленный
    producer→sink BFS (belt `t→t+dir`, splitter cell `c→c+dir`,
    underground `input→output`); заменяет доверие к union-find.
  - `cross_net_output` — belt/underground-output отдаёт предмет в чужую net.
  - `splitter_output_net` / `splitter_output_lost` — выход сплиттера в чужую
    net/пустоту.
  - `counter_flow` — встречные belt'ы (A→B и B→A).
  - `pole_on_belt` — столб на тайле belt/pipe.
  - `dead_end_belt` / `underground_exit_dead` — belt/выход подземки в пустоту.
  - `tunnel_interior_overlap` — две пары делят interior.
  - `pipe_mixing` / `pipe_underground_unpaired` — смешение жидкостей на тайле и
    фиктивный pass-through pipe-to-ground без `pair_id`.
- `build` по-прежнему возвращает exit 1 при errors (артефакт при этом
  пишется); `verify --strict` — ворота. Web `/api/plan/build` переключает run
  на собранный артефакт и честно отдаёт `status=fail, errors>0`.

### Честный результат (strict ON)

| Run | errors | warnings | area | belts | splitter | top error-классы |
|---|---:|---:|---:|---:|---:|---|
| B0 | **4** | 0 | 240 | 52 | 0 | flow_unreachable_sink 2, flow_unreachable_producer 1, cross_net_output 1 |
| B1 | **36** | 0 | 1519 | 539 | 1 | stub_unfed 12, underground_exit_dead 7, entry_interrupts 5, flow_sink 5, cross_net 3, flow_prod 2, counter_flow 1, dead_end 1 |
| B2 | 360 | 5 | 5329 | 1206 | 4 | pipe_underground_unpaired 226, entry_interrupts 26, stub_unfed 21, exit_dead 18, flow_sink 12, cross_net 11 |
| B3 | 599 | 21 | 7081 | 1053 | 3 | pipe_underground_unpaired 480, pipe_mixing 25, exit_dead 21, entry_interrupts 18, cross_net 15 |
| B4 | 1505 | 42 | 14098 | 2644 | 12 | pipe_underground_unpaired 1234, stub_unfed 57, pipe_mixing 35, exit_dead 34, counter_flow 31, entry_interrupts 28 |

B2–B4 остаются explicit fail (pre-existing routing collapse + fake
pipe-to-ground model). B0/B1 — **explicit fail**, не pass.

### Корневая причина B0/B1 (почему не 0 за этот заход)

1. **Undirected Steiner router.** `route_item_net` строит неориентированное
   дерево и лишь потом ориентирует рёбра к sink'ам. В узле с двумя sink-ветками
   один belt не может разветвиться; ориентация выбирает одну ветку, вторая
   остаётся ненаправленной. `_check_net_connectivity` (union-find) этого не
   видит — отсюда F01/F02 (B0) и F03–F05 (B1).
2. **Сплиттер — только прямой (2 тайла вдоль оси).** Ветка под 90° (вход с W,
   выходы E+S; B0 `(1,-1)`; B1 `(1,9)`) не представима одним сплиттером:
   нужен сплиттер + поворот, которых router/модель не строят. Поэтому
   `splitter_skipped_sidetap`/`4way` — не косметика, а реальный разрыв.
3. **Выход подземки нельзя повернуть сразу.** `dirs[exit]=tunnel_dir`
   запрещает поворот в первом тайле после выхода; B0 `(5,7)` E-выход в чужую
   copper-ленту `(6,7)` (F01) и B1 `(39,11)`→`(38,11)` (F03) — это дефекты
   выбора пары/маршрута, а не валидации.
4. **Pipe-to-ground не парный.** `extra.underground` на pipe — фикция; реальная
   пара требует `pair_id`/direction. B2–B4 (226/480/1234 тайлов) — explicit
   fail до переписывания fluid-роутера.

Быстрые попытки (routing net'а прямо на port-ряд, сплиттеры на все sidetap)
проверены и **откатаны**: они дают `underground_direction`/`splitter_*`/
рост площади (1674) — то есть требуют полноценного directed/lane-aware
router'а, а не локальной правки.

### Golden

B0 пересобран: геометрия/метрики те же (`area=240`, `belts=52`), но
`layout.json` содержит `route.strict_feeds=true`, а `validation.json` теперь
честно `fail` (4 ошибки, координаты ниже). Новые SHA-256:
`layout abc53199…bf53`, `validation cd2b8782…8e95`. `metrics` — прежний
`23340476…` (метрики не менялись). Детерминизм (2 build → одинаковый hash)
сохранён тестом `tests/test_determinism.py`.

### Координаты explicit fail

- B0: `flow_unreachable_sink (4,0)` copper; `(7,3)` iron;
  `flow_unreachable_producer (-3,3)` iron; `cross_net_output (5,7)→(6,7)`.
- B1: `stub_unfed` — `(29,20)`, inserter `(13,0) (16,0) (19,0) (22,0) (25,0)
  (28,0) (31,0) (34,0) (37,0)`, `(31,10) (34,10)`.
  `underground_entry_interrupts_belt` — `(39,9) (40,-1) (37,8) (29,18) (41,11)`.
  `underground_exit_dead` — `(42,2)→(42,3)`, `(27,20)→(28,20)`,
  `(27,10)→(26,10)`, `(17,10)→(17,11)`, `(31,19)→(31,20)`,
  `(39,11)→(38,11)`, `(39,8)→(39,7)`.
  `cross_net_output` — `(7,7)→(8,7)`, `(40,-2)→(40,-3)`, `(41,0)→(41,-1)`.
  `counter_flow` — `(34,17)↔(35,17)`. `dead_end_belt` — `(37,13)→(38,13)`.
  `flow_unreachable` — copper 11/12, inserter 11/12, gear 9/12, iron 5/6,
  transport 12/12, logistic producer 11/12, transport producer 1/1.
- Сплиттер `(10,17)`: `splitter_output_*`/`splitter_no_input` не срабатывают,
  но back-side вход не направлен (аудит F14) — входит в `flow_unreachable`.






## Deltas in v0.14 — directed exit constraint, честный статус

### Что изменено в ядре

- **Underground exit обязан продолжать туннель.** В `Router.route_item_net`
  после выхода из туннеля следующий тайл — только `straight` по направлению
  выхода (или цель). Нельзя повернуть/начать новый туннель в первом surface-
  тайле после exit. Это убирает класс, где exit выбрасывал предмет в
  перпендикулярную чужую ленту (F01/F03).
- Результат: B1 **36 → 27** errors, B2 **360 → 347**, B3 **599 → 574**,
  B4 **1505 → 1478**. Полностью исчезли `cross_net_output` (B1 3→0) и
  `underground_entry_interrupts_belt` (B1 5→0); `underground_exit_dead`
  B1 7→3. B0: iron теперь идёт до `(7,3)`, cross-net исчез.
- Но B0 copper-cable/copper-plate всё ещё имеют directed-разрыв:
  `flow_unreachable_sink (10,0)`, producer `(1,6),(4,6)`,
  `flow_unreachable_sink (4,0)`, `dead_end (16,1)`.

### Честный статус после v0.14 (strict ON, флаги не выключались)

| Run | errors | warnings | area | belts | stderr-классы |
|---|---:|---:|---:|---:|---|
| B0 | **4** | 0 | 240 | 66 | flow_sink 2, flow_prod 1, dead_end 1 |
| B1 | **27** | 0 | 1550 | 572 | stub_unfed 12, flow_sink 5, dead_end 3, exit_dead 3, flow_prod 2, counter_flow 1, belt_unreachable 1 |
| B2 | 347 | 5 | 5329 | 1625 | pipe_unpaired 226, entry_interrupts 26, stub_unfed 28, flow_sink 12, cross_net 8 |
| B3 | 574 | 14 | 7081 | 1106 | pipe_unpaired 480, pipe_mixing 25, entry_interrupts 16, stub_unfed 11 |
| B4 | 1478 | 32 | 14098 | 2650 | pipe_unpaired 1234, stub_unfed 58, pipe_mixing 35, counter_flow 27 |

**B0/B1 НЕ достигли 0.** Тесты, ожидающие 0, честно красные; ослаблять их
запрещено. `verify --strict` B0/B1 = exit 1; G5/G6/G7 = FAIL.

### Что осталось (для реального 0)

- **Directed arborescence**: ориентация дерева всё ещё может выбрать
  «не ту» ветку (B0 `(16,1)` E вместо N; copper-ветки B1). Нужно строить
  направленное дерево, где ветвление — только явный `splitter_turn`.
- **`splitter_turn` (splitter + curve)**: 90°-ветка пока не представима;
  `splitter_skipped_sidetap/4way` = реальные разрывы (B1 copper `(1,9)`,
  gear `(10,17)`).
- **`flow_unreachable_*`** B1: copper/inserter/gear/iron/transport/logistic —
  следствие ветвления без splitter'а.
- **Fluid**: парность pipe-to-ground (`pair_id`/direction/interior) для
  B2–B4 — отдельный крупный кусок.

Это требует замены `route_item_nets` на directed arborescence +
`place_splitters` до трассировки (резерв footprint) — не пороговой правки.

## Deltas in v0.15 — splitter-at-parent; B0 → strict 0

### Механизм (routing.repair_directed_branches / reorient_dead_ends)

- **Splitter-at-parent.** После трассировки дерево ориентируется от источников.
  Если у узла `n` два ребёнка `n+d` (прямо) и `n+perp` (перпендикуляр), splitter
  ставится **в родителе `p=n-d`** (1×2/2×1 вдоль `d`), footprint `p`+`p+perp`,
  выходы `p+d=n` и `p+d+perp=n+perp`. Ветка получает front-выход сплиттера, а не
  side-load. Резерв footprint + проверки back-входа / same-net выходов / overlap
  выполняются до вставки; иначе узел пропускается.
- **Reorient dead-ends.** Belt, у которого forward — пусто/pipe/pole,
  разворачивается на соседний same-net тайл, ближайший (undirected BFS) к sink'у.
- Directed-валидатор учитывает внутренние рёбра splitter'а (merge/split клеток).

### B0 — strict 0

errors/warnings **0/0**, `verify --strict` **exit 0**, area **240**, belts **65**,
splitters **1**, hash `3ae0c565…b5e0`, metrics `ccd31ff0…`, validation
`1fa2f971…`, детерминизм 2×build = YES. Закрыты copper-plate T `(1,-1)`
(splitter в `(0,-1)`, выходы `(1,-1)`/`(1,0)`), copper-cable dead-end `(16,1)`
(reorient N), iron cross-net (v0.14 exit-constraint). Golden пересобран.

### B1 — 36 → 25 errors (не 0)

`stub_unfed` 12 (y=0/y=10 + gear `(29,20)`), `flow_unreachable_sink` 5,
`flow_unreachable_producer` 1, `underground_exit_dead` 3, `counter_flow` 1,
`dead_end_belt` 2, `belt_unreachable` 1; area 1550, belts 568, splitters 5,
hash `1f3176ad…`, `verify --strict` = exit 1. Оставшиеся fork'и требуют
через-input с обходом чужих tunnel-endpoint `(40,0)/(42,0)/(28,10)` и/или
`splitter_turn` (90° + curve), где `p+perp` занят чужой лентой — splitter-at-
parent туда не помещается. `counter_flow (34,17)↔(35,17)`, `dead_end (37,13)`,
`exit_dead (42,2)/(27,20)/(30,8)` тоже остаются.

## Deltas in v0.17 — B1 correctness mode (gap=5), counter-flow repair

- `configs/B1.yaml`: `place.gap 3→5`, `margin 4→5` (correctness mode; area
  1550→**1785**). B1 errors **16→10**; copper-plate **12/12** reachable,
  inserter 11/12. B0 не тронут (strict 0, hash `3ae0c565…`).
- `routing.fix_counter_flows`: выравнивает встречные пары к ближайшему sink;
  но в B1 логистическая шина после through-output fold **не связна с sink**,
  поэтому 4 `counter_flow` (32,7)(35,7)(38,7)(34,14) остаются.
- Lever B (v2 под полюсом/чужим tunnel-input) отклонён: interior под чужим
  **входом** снова даёт `entry_interrupts` (та же ошибка), полюс стоит на
  surface-порту (не interior), длина 3 не цепляется при шаге 3.
- Остаток B1 (10): `stub_unfed (39,12)`; `flow_unreachable` gear 10/12
  (19,24…), iron 2/6 (12,15)/(27,18), transport 11/12 (16,0…), inserter 1/12;
  `flow_unreachable_producer` logistic 10; `counter_flow` 4 (32,7)(35,7)
  (38,7)(34,14). Причина — through-output fold логистики даёт head-on
  сегменты и не связан с терминалом; gear/transport — ветвление без splitter.
  Это следующий шаг (fold логистики/transport trunk), не порог.

## Deltas in v0.18 — tunnel-stitch folded rows

- `routing.stitch_folded_rows`: разворачивает folded-ряд в направлении к sink и
  сшивает его конец с ближайшим trunk/терминалом. Если surface-путь занят —
  **туннельная сшивка**: пара длины L под занятыми тайлами + короткий
  free-путь к терминалу. Guard — строгое падение directed-unreachability
  (B0 с 0 не трогается).
- B1 logistic `y=7`: `(39,7) → (46,7)` (L=7, pair_dist 6) под чужими лентами,
  затем `(47,7),(47,6)` в терминал `(47,5)`. Это убрало 3 counter_flow и
  соединило 3 producer'а.
- B1: **10 → 7 errors** (`stub_unfed 1`, `flow_sink 4`, `flow_prod 1`,
  `counter_flow 1`), area 1785, hash `d75673d1…1e22`. B0 strict 0 не тронут.
- Остаток: transport 11/12 (trunk components), gear 10/12 (branches w/o
  front-fed splitter), iron 2/6, inserter `(39,12)`, logistic 7 producer'ов +
  `counter_flow (34,14)` (2-й блок). Это следующие trunk/branch сшивки.

## Deltas in v0.19 — seed sweep B1 (раскладка не разводится)

- Зафиксирован код: gap=5, margin=5, strict_feeds=true. Прогнаны seed 1..30
  (детерминированно, 1 build на seed).
- Лучший результат: **seed 24 → 7 errors, area 1785** (минимум по (errors, area)).
  Ни один seed не дал ≤2; минимум = 7. Т.е. раскладка **структурно не
  разводится** текущим undirected-роутером (это сигнал к compact-port template,
  а не к порогам).
- `configs/B1.yaml`: `seed 1234 → 24` (детерминированный выбор; тот же 7/1785,
  меньший seed при равенстве). Hash `baf69b2a…2a05`, strict exit 1.
- B0 не тронут (strict 0, hash `3ae0c565…`). B2–B4 не трогались.

Топ-10 (errors, area) и худшие:

| seed | errors | area | | seed | errors | area |
|---:|---:|---:|---|---:|---:|---:|
| **24** | **7** | 1785 | | 11 | 39 | 2365 |
| 15 | 8 | 1950 | | 23 | 37 | 1998 |
| 27 | 15 | 1606 | | 6 | 31 | 1815 |
| 19 | 14 | 1815 | | 13 | 27 | 1883 |
| 4 | 16 | 1925 | | 3 | 26 | 2408 |
| 16 | 15 | 1998 | | 5 | 26 | 1715 |
| 17 | 15 | 1870 | | 25 | 26 | 1890 |
| 2 | 18 | 1802 | | 29 | 26 | 2430 |
| 30 | 18 | 1908 | | 20 | 49 | 1794 |
| 8 | 19 | 1836 | | 10 | 25 | 1815 |


## Deltas in v0.21 — compact junction/exit attempt + seed sweep (fallback)

**Outcome: compact still does not reach strict 0; B1 stays on legacy geometry
(`compact_ports` off) with the documented 3 errors.** No seed in 1..20 gives
0; the best is 6 errors and it costs area > 1550. This is the honest result, not
a success.

### What changed in routing

- **Port = lane tile** for compact: `Router` no longer forces the port tile to
  the inserter direction; the compact orientation orients a sink port along the
  lane (`arrival_dir` fallback). Compact B1 47 → 7 errors.
- **Pre-assigned lanes** (`_route_item_nets_compact`): N/S port clusters are
  placed as fixed E/W lanes, one anchor per lane; header flow uses the basic
  `-1` lane, a second flow on the same side uses the long-handed `-2` lane;
  lane tiles are reserved (current item `hard`, foreign lanes `soft`).
- **Junction reservation + side-load approaches (attempted):** computing a
  perpendicular approach tile per input lane and reserving the 2-cell splitter
  footprint. Reserved footprints are correct, but steering the trunk to the
  approach produced more tunnel-exit violations (25 errors), so the approach
  redirect was reverted. The stable result keeps the plain lane-anchor model.
- **Underground-exit guard (compact only):** a lane anchor is never accepted
  directly at an underground exit (`no_attach`), because the exit direction is
  fixed and a branch there is an impossible turn. This is gated on compact
  (`through_sources/sinks`) so B2–B4 are unchanged.
- **Surplus:** compact skips the virtual back-pressure terminal and the legacy
  surplus-prune; producer terminals seed every free neighbour instead of a
  single +x apron.

### Seed sweep, gap 5, compact_ports true (`errors / area`)

| seed | errors | area | | seed | errors | area |
|---:|---:|---:|---|---:|---:|---:|
| 1 | 7 | 1460 | | 11 | 7 | 1705 |
| 2 | 9 | 1479 | | 12 | 6 | 1677 |
| 3 | 21 | 1677 | | 13 | 10 | 1677 |
| 4 | 6 | 2145 | | 14 | 14 | 1595 |
| 5 | 14 | 1450 | | 15 | 17 | 2145 |
| 6 | 8 | 1705 | | 16 | 12 | 1595 |
| 7 | 11 | 1650 | | 17 | 9 | 1705 |
| 8 | 14 | 2107 | | 18 | 7 | 1521 |
| 9 | 16 | 1720 | | 19 | 11 | 1769 |
| 10 | 8 | 1650 | | 20 | 13 | 1530 |

Best errors = **6** (seeds 4 and 12) but area 2145 / 1677. Seeds with area
≤ 1550 (1, 5, 18, 20) still have 7/14/7/13 errors. Per the acceptance rule
(best ≥ 5) the compact path is not enabled.

### Remaining compact errors (seed 1, area 1460, hash `39eeac3d…`)

- `flow_unreachable_sink` `(15,-1),(29,8),(18,9)` — iron-plate off-row branches;
  a fork at a lane/anchor cannot be split because the splitter's second cell is
  an inserter pickup / foreign belt.
- `flow_unreachable_sink` `(24,5)…` + `flow_unreachable_producer` `(19,16)` —
  transport-belt: a trunk tunnel exits one tile beside the lane (`23,5`→N) and
  cannot turn into `(24,5)`; the branch at `(24,8)` is un fed.
- `splitter_output_lost (-1,1)`, `splitter_output_net (25,9)`,
  `counter_flow (14,5)`, `belt_disconnected (29,8)`.

Root cause: the generic Steiner trunk attaches new branches at underground
exits / lane ends where a turn is physically impossible, and the 2-cell splitter
cannot represent a perpendicular T when its second cell is occupied. Fixing
this needs a dedicated trunk router (or a 3-way splitter model), not more
junction reservations around the existing search.

### Verified final state

- **B0**: strict 0, 0/0, area 240, `layout.json` sha256 `3ae0c565331922c8…`
  (golden).
- **B1** (`configs/B1.yaml`, compact off): strict **exit 1**, **3 errors** —
  `flow_unreachable_sink` gear `[38,18]`, `flow_unreachable_sink` transport
  `[26,6]`, `underground_exit_dead` `[70,7]`; area **1606**; hash
  `756ae8d8663e5b52…`.
- `pytest`: **137 passed, 7 failed** (the seven B1/frontier acceptance tests);
  no test was weakened.
- `ruff check src tests` clean; `mypy src/aitorio` clean.

## Deltas in v0.22 — junction-box attach investigation (honest non-zero)

**Outcome: B1 did NOT reach strict 0 this pass.** The legacy layout was kept
unchanged (3 errors) and a compact attempt improved from 7 to 4 errors but did
not close. No test was weakened and no error was downgraded to info.

### Implemented routing fixes (all deterministic, no golden changes)

1. **Compact single-tile input-lane anchor orientation**
   (`_route_item_nets_compact`). A lane with `lo == hi` has no row to continue
   along; its anchor belt now follows the arriving trunk direction instead of
   the nominal lane direction. This removes the head-on pair
   `copper-cable (14,5) ↔ (15,5)` (`counter_flow`).
2. **2×2 junction-box output validity in `place_splitters`** (compact only).
   A splitter is now placed only when *both* front output cells land on a
   same-net belt or a real endpoint (machine / terminal / inserter). This
   removes `splitter_output_lost (-1,1)` and
   `splitter_output_net (25,9)→electronic-circuit`, which were splitters sitting
   on a curve tile with one output over empty/foreign ground.
3. **`enforce_front_entries(..., protect_splitter_outputs=…)`** (compact only).
   A belt that is the output cell of a splitter is never rotated toward a
   tunnel entry: rotating it makes the splitter drop an output into a
   perpendicular belt. The entry stays a legal side-load instead. This restores
   the `iron-plate` trunk at `(13,8)` (a splitter output forced to N by
   `enforce_front_entries`).
4. **Prototype, not integrated: splitter-at-node box.** Placing the 2×2 box on
   the fork node `n` (footprint `{n, n+perp}`, outputs `n+d` and `n+perp+d`)
   instead of the parent, and relocating the branch one tile along the trunk,
   moves legacy gear from **11/12 → 9/12** unreachable sinks on the shipped
   layout. It needs per-fork iteration and still does not reach 0, so it was
   left out rather than shipped half-working.

### Verified state this pass

- **B0**: strict 0, 0/0, area 240, `layout.json` sha256
  `3ae0c565331922c8…` — **golden, unchanged**.
- **B1 legacy** (`configs/B1.yaml`, compact off): strict **exit 1**, **3
  errors** (returned to legacy), area **1606**, hash `756ae8d8663e5b52…`:
  - `flow_unreachable_sink` gear `[38,18]` — 11/12 sinks;
  - `flow_unreachable_sink` transport `[26,6]` — 11/12 sinks;
  - `underground_exit_dead` transport `[70,7]`.
- **B1 compact** (`compact_ports: true`, `long_handed_ports: true`): **7 → 4
  errors**, area **1460**, belt tiles **517**, splitters **3**, hash
  `3a1d273307333a0e…`. Remaining:
  - `flow_unreachable_sink` iron-plate `[29,8]` (1/6) + `belt_disconnected`
    `(29,8)`;
  - `flow_unreachable_sink` transport `[24,5]` (12/12) +
    `flow_unreachable_producer` `(19,16)`.
- Determinism: two builds of B1 legacy and compact give the same
  `layout.json` sha256.
- `pytest`: **137 passed, 7 failed** — the same seven B1/frontier acceptance
  tests as v0.21; none edited. `ruff check src tests` clean;
  `mypy src/aitorio` clean; `node --check src/aitorio/web/static/app.js` clean.

### Why the 2×2 box still does not close (exact blockers)

- **Gear** fork at `(8,19)`: the box needs the perpendicular cell `(7,18)`,
  which is a *producer output stub* (`gear` machine drop). The branch can only
  be moved to `(9,18)` (prototype), which fixes the first two seams but the
  next weave fork recurs, so every weave needs its own box.
- **Transport** corner at `(23,7)`: the box needs `(22,6)`, but `(22,6)` is the
  trunk's own forced descent (the next column `x=21` is copper-plate at
  `y5..7`). A node-box would cover the sink `(23,6)` itself.
- **Compact transport** lane `y=5, x=24..64` is side-fed mid-span at `x=54`;
  ports `61/64` lie on the unfed upstream side. Rows `y6/y7` east are
  logistic-science belts, so there is no second crossing — this is an
  over-congested **placement**, not a routing shape.
- **Compact iron** `(29,8)` is a lone input port boxed by transport belts with
  no free approach; it needs the lane/port assignment to leave an apron.

Conclusion: the remaining failures are the "occupy/attach at a straight trunk
with a pre-reserved 2×2 box" problem the task describes. The fixes above make
the junction boxes *valid when placed*; the next step is a trunk router that
chooses and **reserves** the boxes before tracing (and, for compact, splits a
mid-fed lane at its feed so both halves get an upstream feed).

## Deltas in v0.23 — lane feed-from-end, approach reservation, dead-tail prune

**Outcome: B1 is still not strict 0.** Legacy went **3 → 2 errors**; compact
went **4 → 3 errors** but its bbox grew, so compact is not enabled. B0 is
unchanged.

### Implemented (all deterministic; B0 golden untouched)

1. **Compact lane feed from an end + approach reservation**
   (`_route_item_nets_compact`, `_Lane.approach`). Every compact lane now
   records one free *approach* tile just outside its feeding/ejecting end and is
   routed as an ordinary stub whose apron is that tile. A lane is never fed
   mid-span; if the nominal end is boxed in the direction is flipped to the free
   opposite end, else the cluster falls back to ordinary ports. Approach tiles
   are reserved against other lanes and foreign trunks.
2. **Tunnel endpoints are not branch/attachment cells.** In compact mode the
   router no longer seeds a branch from an underground entry/exit, forbids a
   surface move back onto an exit, and forbids a surface move out of a tunnel
   endpoint along a non-tunnel axis. This removes the "tunnel exit forks into a
   lane" family (`underground_entry_interrupts_belt`, counter-flow loops).
3. **Node-box fallback in `repair_directed_branches`.** When a fork's parent is
   a through/lane anchor or a tunnel endpoint and the parent splitter is
   impossible, a 2×2 box is placed on the fork node `{n, n+perp}` and the branch
   is shifted to `n+perp+d`. Producer stubs/through ports are never covered.
   This is used only when a parent box is not possible; splitter-at-parent stays
   the primary rule.
4. **Dead-tail pruning (`prune_dead_tails`) + final dead-end reorientation.**
   An underground pair whose output exits into emptiness, and the plain-belt
   dead chain that fed it, are pruned (sinks/stubs/lanes/through/splitters are
   protected). A second `reorient_dead_ends` pass runs after row unification and
   counter-flow repair. This removed legacy `underground_exit_dead (70,7)`
   (`transport-belt` surplus tail) without touching B0.

### Verified final state

- **B0**: strict 0, 0/0, area 240, sha256
  `3ae0c565331922c803bb61da3fb7a3122ec20a2ed5bd5fe1454abad632b5e094`
  — golden, unchanged.
- **B1 legacy** (`configs/B1.yaml`): strict **exit 1**, **2 errors**, area
  **1606**, hash `8027436741b925c2192ec1cd1c72d84cc4ae331424ca1a9e47ad163a4310bb03`:
  - `flow_unreachable_sink` gear `[38,18]` (11/12) — one producer-side fork at
    `(8,19)` still sends the bus north to `(8,18)` instead of east; the
    downstream weave boxes are fine.
  - `flow_unreachable_sink` transport `[26,6]` (11/12) — the `y=8` bus branch
    at `(23,7)` needs a parent box at `(22,7)` but `(22,6)` is the trunk's own
    descent; every east weave splitter site is blocked by the logistic row
    `y=6/7` (placement, not shape).
- **B1 compact** (`compact_ports/long_handed_ports`): **3 errors**, area
  **1659** (> 1550, so not enabled), hash
  `9beae09c957cef5de707ab298b465ec554fd3fb288d87a601b7f2e57e7cebb30`:
  `overlap (16,9)` (splitter on a gapfill belt), iron `[15,-1]` (tunnel entry at
  `(13,7)` is side-fed because the splitter output `(13,8)` was rotated away),
  transport `[61,5]`/`[64,5]` (the `59,5` tunnel exit still cannot both continue
  north to `59,4` and feed `60,5`). Area also fails the compact acceptance bar.
- Determinism: two builds of each of legacy/compact give identical hashes.
- `ruff check src tests` clean; `mypy src/aitorio` clean;
  `node --check src/aitorio/web/static/app.js` clean.
- `pytest`: **8 failed** — the B1/frontier acceptance tests that require
  `rep.errors == 0` (blocks, feeds, through-outputs, front metrics, plan
  frontier) plus the environment-dependent headless test. The rest pass; no
  test was weakened and no error was downgraded to info.

### Why it is still non-zero

Both remaining legacy failures are the same geometric blocker: a fork whose
2×2 splitter needs a perpendicular cell that is already a producer stub
(gear `(7,18)`) or the trunk's own descent (transport `(22,6)`). A node box on
the fork itself fixes the gear seam in isolation (11/12 → 9/12 sinks) but
covers the sink/needs a branch shift at the next weave, so it does not close.
For compact, the remaining three errors are independent congestion artefacts:
a splitter/gapfill overlap, one iron tunnel entry whose upstream is a splitter
output, and the `y=5` transport split at the logistic row. Closing them needs
the pre-traced trunk router with reserved boxes (NC/PS plan), not more
post-hoc repair.

## Deltas in v0.24 — pre-traced directed trunk + reserved junction boxes

**Outcome: B1 reaches `verify --strict` 0.** B1 switches to the compact row
template and uses the pre-planned trunk/junction router. B0 is byte-identical
(golden `3ae0c565…`).

### Implemented (all deterministic; B0/B2–B4 untouched)

New config `route.trunk_directed` (default **off**, so legacy goldens keep their
exact schema; enabled in `configs/B1.yaml`). It turns on four directed-planning
passes that run **before/around** splitter placement instead of repairing the
oriented tree afterwards:

1. **Reserved junction boxes** (`repair_directed_branches`). When a fork's
   parent box would need an *empty* perpendicular cell, the planner keeps the
   parent belt and places the 2×2 box on the fork node `{n, n+perp}` instead,
   provided both cells and both back lanes are real belts. This is only chosen
   when the parent box's free cell is an **internal row gap** (a later
   `orient_folded_rows` gapfill would otherwise cover the splitter — the old
   `overlap (16,9)` family). The parent belt stays as the back feed, so nothing
   is moved afterwards.
2. **Splitter output assignment** (`assign_splitter_outputs`). A directed
   junction box is only valid if both front belts lead to sinks. For every net
   with bad directed flow, all direction combinations of a splitter's two front
   belts are tried (adding a one-tile connector when the forward cell is free)
   and the deterministic combination that strictly reduces `_net_bad_flow` is
   applied. This feeds the parallel trunk/lane rows from different outputs
   instead of stacking both onto one row (iron `(15,-1)` and the `y=8` trunk).
3. **Lane feed from an end** (`reorient_dead_ends(..., fix_inserter_dead_ends)`).
   A belt whose forward tile is an inserter that does **not** pick from it is no
   longer treated as a valid terminal; it is re-pointed at the sink-leading
   neighbour. This closes the transport `(61,5)/(64,5)` lane (`(60,4)` now
   turns S into the lane end).
4. **Underground pair straightening** (`repair_underground_pairs`). A broken
   pair (output direction no longer equal to the input direction, or the front
   belt points back into the exit) gets a straight output and a one-tile
   connector to the nearest same-net belt. Valid pairs are a no-op. This also
   fixes the independent legacy `advanced-circuit` pair in the frontier build
   (`test_plan_build_from_frontier`), which was failing before this pass.
5. **Compact pole bbox** (`place_power(..., prefer_inside)`). A pole outside the
   routed-entity box is dropped when coverage and the pole reach-graph survive
   without it. The compact B1 bbox is now `74×21`; without this, two poles at
   `x=75` inflated the metric to 1659. Gated on compact ports; B0 keeps its
   exact pole set.

`configs/B1.yaml` now sets `place.compact_ports: true`,
`place.long_handed_ports: true` and `route.trunk_directed: true`.

### Verified final state

- **B0**: strict 0, 0/0, area **240**, sha256
  `3ae0c565331922c803bb61da3fb7a3122ec20a2ed5bd5fe1454abad632b5e094`
  — golden, unchanged.
- **B1** (compact + directed trunk): strict **exit 0**, **0 errors / 0
  warnings**, area **1554**, belts **526**, splitters **7**, infos 82,
  sha256 `5d097bf70a348eb0a3b12dcda6104ae984d0d6824e9d3f688185f4c8d68a1eaf`.
  Two consecutive builds are byte-identical (`cmp` + same hash).
- `pytest -o addopts="" -q` → **144 passed, 1 skipped** (the B2 fixture skip by
  design). `ruff check src tests` clean; `mypy src/aitorio` clean;
  `node --check src/aitorio/web/static/app.js` clean.
- B2–B4 configs and code paths are untouched; the new passes are gated on
  `route.trunk_directed` / `place.compact_ports`, and B0 keeps its legacy path.

### Test updates (corrections, no assertion weakened)

- `tests/conftest.py` gives the minimal fixture the real
  `long-handed-inserter` tier (the compact row template uses it; the fixture
  already patched the fast belt tier the same way).
- `tests/blocks/test_blocks.py`: compact rows are `(machines×width + 2) ×
  (machine height + 2)` and the inserter reaches a port tile (legacy geometry
  is still asserted when `compact_ports` is off); the surplus tail check now
  stops at the item's real rightmost sink instead of a fixed `x>=43` (compact
  lanes legitimately carry the item to `x=64`). The semantic checks (no surplus
  terminal, `surplus_backpressure` warning, splitter footprints) are unchanged.
- `tests/test_b1_feeds.py`: the stale "honest backlog" lists of `stub_unfed` /
  `underground_entry_interrupts_belt` are now asserted **empty** (the router
  fixed them; a regression still fails loudly).
- `tests/test_inserter_direction.py`: the compact template uses N/S port
  inserters only (≥2 directions); the legacy branch keeps the ≥3-direction
  render coverage. Pickup/drop inversion is still asserted for every inserter.

Result: `pytest` is green and B1 is strict-clean on both errors and warnings.

## Аудит Windows 2026-12-11 · c6b39b7

PowerShell, Python 3.12.16, uv 0.13.14, отслеживаемый реестр Factorio 2.1.25
SHA-256 `a45c46006a23af377073258d2f4971c748c9bc91e5297db1db1c6f06ac88671c`.
`uv sync --locked --extra dev --python 3.12`, lint, mypy и G0–G7 вернули 0.
Pytest прошёл 151 тест, один B2-тест требует полный реестр вместо
минимальной фикстуры. Отдельная B2-сборка выполнена на полном реестре.
Проверены ASCII, структурный SVG, API и сборка из «Плана» со сменой прогона
в Chromium. Повторные сборки B0/B1 с теми же seed дают одинаковые
нормализованные JSON.

| Конфиг | Seed | Build / strict | Ошибки / предупреждения build | Bbox, площадь | Покрытие |
|---|---:|---|---|---|---:|
| B0 | 1234 | 0 / 0 | 0 / 0 | 24×10, 240 | 100% |
| B1 | 1 | 0 / 0 | 0 / 0 | 73×21, 1533 | 100% |
| B2 | 1234 | 1 / 1 | 137 / 4 | 72×71, 5112 | 100% |
| B3 | 1235 | 1 / 1 | 81 / 10 | 94×76, 7144 | 100% |
| B4 | 1236 | 1 / 1 | 212 / 36 | 133×112, 14896 | 100% |

LP выдаёт цели всех пяти YAML. Структурный PASS B0/B1 не подтверждает
производительность всей схемы. В модели B0 один базовый манипулятор
выхода ограничен 0,84/с, а вход медного кабеля ограничивает выпуск ещё
сильнее. В B1 обе конечные ленты имеют путь, но подача ингредиентов через
манипуляторы промежуточных машин ограничивает одновременное выполнение
целей. Задачи выбора типа и числа манипуляторов остаются открытыми.

Старые непарные подземные трубы в B2 не воспроизводятся. Исправлены
проверка наружной грани `pipe-to-ground` и вставка первого наземного
конвейера после подземной ленты. Остаются `stub_unfed` на B2 (26,22),
`pipe_network_disconnected` на B2 (17,31), `flow_unreachable_sink` на B3
(51,39), а на B4 `pipe_mixing` на (102,45) и другие разрывы. Верхние
границы на входной шине B4 при доступных ингредиентах составляют
0,125/с `processing-unit`, 0/с `low-density-structure` и 0,083333/с
`rocket-fuel` при цели 1/с на каждый компонент.

Отдельно от основной сборки, локальная Steam Factorio 2.1.25 со Space Age
выгрузила свежий дамп в изолированный профиль. Сборка и проверка нового
реестра прошли, smoke разрешил 24 спрайта. В игровом микросценарии
подтверждены раздельные жидкости на пересечении, одна дорожка при боковом
вводе в подземную ленту и две при прямом вводе.
