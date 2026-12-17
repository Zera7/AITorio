# AITorio — единый план реализации: PathFinder, P-graph и типы инсертеров

> Один согласованный план для трёх работ, которые нельзя вести отдельно:
> negotiated congestion / PathFinder (NC), P-graph / superstructure MILP (PS)
> и уже написанный план типов инсертеров `docs/03-inserter-types-plan.md`
> (IT-01…IT-32, FI-0…FI-4). Документ **не переписывает** `docs/03`: он
> ссылается на его задачи по ID и встраивает их в общие волны, зависимости,
> гейты и приёмку.

**Версия:** 1.0
**Дата:** 2026-12-09
**Статус:** план реализации; код не менялся
**Область:** Factorio 2.1.x, Space Age, Nauvis, без quality/модулей/бобов.
**Источники:** `docs/00-plan.md` (продуктовый спек), `docs/01-implementation-plan.md`
(G0–G7, DoD), `docs/02-status.md` (снимок v0.11), `docs/03-inserter-types-plan.md`
(IT-01…IT-32, FI-0…FI-4), фактический код `src/aitorio/*` и `out/B0..B4/*`.

---

## 0. Резюме и целевая архитектура

### 0.1. Что меняется

| Работа | Сейчас | После плана |
|---|---|---|
| **NC — routing** | Один проход «main-pass + repair A\*»; nets маршрутизируются по очереди, конфликты решаются туннелями/repair; B2–B4 дают 9/8/17 ошибок. | Negotiated congestion (PathFinder): rip-up/reroute, history/present cost, явный `total_overuse`, 0 ошибок на B2–B4 без маскировки. |
| **PS — synthesis** | LP непрерывно выбирает `x[r]`; побочки обрабатываются как surplus после решения; `supplied` — ручные костыли. | M/O-граф, MSG, SSG для малых графов или superstructure MILP; явные рёбра побочек и sink-политика; produce/import как ограничения; N-best структуры. |
| **IT — inserter types** | Один `inserter_max`, нет throughput/reach-проверок, геометрия margin 2. | 32 задачи `docs/03`: типы на порт, throughput/reach/lane, compact-порты, long-handed/bulk/stack, area-aware placement, FI-гейты. |

### 0.2. Целевая цепочка

```text
P-graph / superstructure MILP  →  структура и рецепты
        ↓
LP sizing                      →  количество машин
        ↓
placement (SA / sequence pair)  →  геометрия
        ↓
PathFinder (negotiated congestion) →  трассы без перегрузки
        ↓
splitter insertion / verification / render
```

Явно фиксируем два разграничения:

1. **PathFinder — это routing, не placement.** Он не двигает блоки и не меняет
   структуру. Он решает, как развести уже размещённые порты по тайлам, с
   учётом ёмкости ресурсов. Ошибка «не развелось» — это ошибка routing, а не
   повод молча двигать placement.
2. **Congestion feedback в placement — отдельный поздний шаг** (NC-F1,
   Wave 9, опционально). Он может добавить в SA-стоимость член
   `γ · congestion(history)` и пересчитывать placement по карте перегрузок
   PathFinder. Это не требуется для 0 ошибок на B2–B4, меняет golden B0/B1 и
   поэтому не входит в обязательный критический путь.

### 0.3. Текущее состояние (проверено по артефактам)

Архитектура v0.11:

```text
LP (HiGHS) → blocks → placement (sequence pair + SA) → fluids → belts
  → fold_through_outputs → place_splitters → enforce_front_entries
  → annotate_underground_entries → assign_belt_shapes → power
  → metrics → validation → render
```

Уже есть: front-entry штрафы, `fold_through_outputs`, underground-аннотации,
surplus policy (`backpressure`/`sink`), детерминизм по hash, 123 теста
(текущий прогон; в `docs/02` зафиксирован более старый снимок 109), G0–G7
зелёные. Роутер умеет state-space braiding
`(tile, dir, run, just_exited, arrival_dir)`, глобальные `used_ep` /
`tunnel_owner`, apron-лейны, repair A\* и явные ошибки с координатами.

| Стенд | Area | Errors | Warnings | Belts | Splitters | Pairs | Front | Side | Blocked | Unfed | `layout.json` SHA-256 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| **B0** | 240 | **0** | 0 | 52 | 0 | 3 | 2 | 1 | 0 | 0 | `3d9de09b…f947f4b` |
| **B1** | **1519** | **0** | 0 | **548** | **1** | 45 | **32** | **13** | 0 | 0 | `3e77c5a8…400f223ee` |
| **B2** | 5329 | **9** | 5 | 1206 | 4 | 93 | 37 | 54 | 0 | 2 | `749b74ce…7947fb2c5` |
| **B3** | 7081 | **8** | 19 | 1045 | 4 | 127 | 64 | 61 | 0 | 2 | `43f1c7ba…fbf02ba` |
| **B4** | 14098 | **17** | 42 | 2644 | 12 | 237 | 139 | 98 | 0 | 0 | `fdad3fea…0ff08ca` |

Полные SHA-256 для golden/регрессии:

```text
B0 3d9de09bdb7287db126bcafc9f8e7738dc6db765c2b2f1df3c8d8234ff947f4b
B1 3e77c5a8c6b46b0f8728e04801d5ad41b397c4fcbf50c2ad8d39fa2400f223ee
B2 749b74ce935472df13dffc6a95ec43a9719cad7cf7f206a8b00f7577947fb2c5
B3 43f1c7ba43c07f8dc490766307f06fecf1560e895fd9c226fb600ca57fbf02ba
B4 fdad3feacfaa94964f4e8e1de102eb7793c6693891a045fadce6290140ff08ca
```

Детали B1, которые нельзя потерять: `output_direct_drops=22`, **8 оставшихся
output-стабов**, `stub_belts=64`, `transport_cost=188.63`, `splitters=1`,
`belts=548`, `front=32`, `side=13`, `blocked=0`, `unfed=0`, area 1519,
0 errors / 0 warnings.

Детали B2–B4 (текущий явный fail):

- **B2 (9)**: `belt_unreachable` 7 + `belt_disconnected` 2; компоненты
  `advanced-circuit` (7), `copper-cable` (8), `copper-plate` (6); `unfed` 2.
- **B3 (8)**: `belt_unreachable` 6 + `belt_disconnected` 2; `electronic-circuit`
  (3), `plastic-bar` (2); `unfed` 2.
- **B4 (17)**: `belt_unreachable` 12 + `belt_disconnected` 4 +
  `splitter_no_input` 1; `copper-cable` (9), `electronic-circuit` (4),
  `steel-plate` (13), `rocket-fuel` (2).

Все ошибки уже именуют net и координаты. План запрещает понижать их до `info`;
цель — устранить причину, а не маскировку.

### 0.4. Ключевые решения плана

| # | Решение | Почему |
|---|---|---|
| D1 | **PathFinder — отдельный engine за флагом** `route.engine: legacy \| pathfinder`; B0/B1 по умолчанию остаются legacy. | Сохранить golden B0 byte-identical и B1-конверт; новая логика включается явно. |
| D2 | **Ресурсы слоистые**, а не «тайл занят/свободен»: surface, tunnel interior, entry/exit, port/through, splitter footprint, terminal. | Один тайл может нести surface belt и туннель под ним; смешивать эти ёмкости нельзя. |
| D3 | **Перегрузка — это превышение ёмкости ресурса**, а не любая занятость. История `h` и present `p` накапливаются только на перегруженных ресурсах. | Классический PathFinder; даёт сходимость и детерминированный rip-up. |
| D4 | **PS — upstream-выбор структуры**, MILP — production-путь, SSG — только для малых графов/тестов и N-best. | SSG экспоненциален; MILP масштабируется на B4. |
| D5 | **Побочки — явные рёбра `O→M` + sink-переменные со штрафом**, а не «surplus после LP». | Убирает ручные `supplied`-костыли и делает oil-цепочку честной. |
| D6 | **IT-18 не становится вторым роутером**: compact-stub routing сливается с NC (`NC-05/NC-06/NC-07`). | Два роутера гарантированно разойдутся; один engine должен знать про port-ресурсы. |
| D7 | **B0/B1 — legacy-режим по умолчанию** для PS и IT типов; B2+ — opt-in. | B1 не должен меняться, пока NC не докажет 0 ошибок; B2 меняется осознанно. |
| D8 | **Ошибки не понижаются до info.** Физическая невозможность — `error` с координатами; эстетика/деградация — `info`; near-capacity — `warning`. | Иначе «зелёный» отчёт перестаёт что-либо значить. |

---

## 1. Workstream NC — negotiated congestion (PathFinder)

### 1.1. Цель и место в пайплайне

Заменить ad-hoc «main-pass + repair» на итеративный negotiated-congestion
роутер, который:

- строит многотерминальные сети (net = item, несколько source/sink);
- умеет rip-up и reroute целой сети;
- ведёт историю перегрузок и настоящую стоимость;
- сходится к `total_overuse = 0` или явно падает с координатами;
- не ломает front-entry, through-output, splitter, surplus и render-механизмы.

Вход: `placement.json` + `blocks.json` + ports + terminals. Выход: те же
`Entity`/`Net`, но с ресурсной моделью, `routing_report.json` и метриками.
Placement не меняется.

### 1.2. Модель ресурсов и ёмкости

`ResourceGrid` — конечный набор ресурсов с ёмкостью и правилами совместного
использования. Ресурс адресуется `(kind, x, y[, layer/dir])`.

| Ресурс | Ёмкость | Может сосуществовать | Что считается overuse |
|---|---|---|---|
| `surface(t)` | 1 net | с `tunnel(t)` под ним | два разных net на одном surface-тайле |
| `tunnel(t)` | 1 tunnel | с `surface(t)` над ним | два туннеля делят interior; туннель идёт под `entry/exit` |
| `entry(t)` / `exit(t)` | 1 endpoint | только с surface-тайлом этого net | повторное использование endpoint; entry внутри чужого туннеля |
| `port(t)` | 1 owning net | — | чужой net на port-тайле; port-тайл занят belt/pipe |
| `through(t)` | 1 owning net + rate limit | с row-шиной этого net | `rate > output_side_load_max_util · capacity` (дробная перегрузка) |
| `splitter(t)` | 1 splitter 1×2 | только regular belt того же net | два splitter-футпринта пересекаются; футпринт на stub/inserter/port |
| `terminal(t)` | 0 для routing | — | belt/pipe/splitter на терминале (уже `entity_on_terminal`) |
| `obstacle(t)` | 0 | — | machine/inserter/pole/port stub (hard) |

Правила:

- **Surface и tunnel — разные ресурсы.** Чужой belt/pipe — это занятый
  `surface`, но свободный `tunnel`; поэтому под него можно пройти туннелем.
  Обратное неверно: поверх чужого туннеля можно положить surface-тайл, но
  нельзя поставить второй entry/exit.
- **Tier не создаёт отдельный interior-ресурс.** Тир задаёт только
  `underground_max` (4/6/8/10); interior общий, два туннеля не могут делить
  один тайл.
- **Splitter 1×2** по коду: N/S flow (0/8) — 2×1, E/W flow (4/12) — 1×2.
  Оба тайла должны быть regular belt того же net; stub/inserter/port
  запрещены.
- **Port/through**: port-тайл — hard; through-тайл — row-шина с ёмкостью в
  rate. Through-side-load не может превысить
  `route.output_side_load_max_util` (сейчас 0.48).
- **Перегрузка**:
  - бинарный ресурс: `over = max(0, occ + demand - 1)`;
  - rate-ресурс: `over = max(0, (occ_rate + demand_rate) / cap - max_util)`;
  - `total_overuse = Σ over(r)`.

`ResourceGrid` обязан быть детерминированным: ресурсы сортируются по
`(kind, x, y)`, `usage` хранится как `dict[resource_id, set[net_id]]`, а не как
`set` объектов.

### 1.3. Multi-terminal сети

Net = item. Терминалы: все source-порты/терминалы и все sink-порты/терминалы.
Для каждого терминала известны `(x, y, direction, role)`.

Алгоритм дерева (Steiner-эвристика, детерминированная):

1. Выбрать корень: source с минимальным `(y, x)`, при равенстве — по
   `net_id`; если source нет (surplus backpressure) — sink с минимальным
   `(y, x)`.
2. Пока есть неподключённые терминалы: найти negotiated-кратчайший путь от
   текущего дерева до ближайшего терминала; добавить путь в дерево.
3. После подключения всех — **prune**: удалить рёбра, без которых дерево
   остаётся связным (убирает лишние петли и снижает overuse).
4. Для rip-up удалять **все** рёбра дерева и все занятия ресурсов этого net;
   затем строить заново. Частичный rip-up ветки запрещён: он оставляет
   «висячие» концы и ломает connectivity-инвариант.

Ограничения: `max_terminals = 64`; при большем числе — кластеризация по
ближайшим терминалам и backbone, но B4 (17 source + 9 sink у `copper-cable`)
в лимит укладывается. Для 2 терминалов дерево вырождается в один путь.

### 1.4. Функция стоимости

Для ресурса `r` и net `n`:

```text
C(r, n) = base(r, n) + h(r) + p(r)

p(r) = p_fac · over(r)
over(r) = max(0, occ(r \ n) + demand(n, r) - cap(r))

после итерации:
h(r) ← h(r) + h_inc · over(r)
```

`occ(r \ n)` — занятость без текущего net (при reroute он уже снят).
`demand(n, r)` — 1 для бинарных ресурсов, `rate/cap` для through.

`base` (значения по умолчанию, конфигурируемые):

| Событие | `base` | Комментарий |
|---|---:|---|
| straight step | 1.0 | длина |
| turn | 2.0 | штраф за поворот |
| tunnel step | 2.0 | каждый interior-тайл |
| front entry | 0.0 | подача вдоль туннеля |
| side entry | 200.0 | side-load, половина пропускной способности |
| blocked entry | 2000.0 | вход против подачи; фактически запрет |
| reserved apron lane | 50.0 | чужая зарезервированная полоса |
| splitter site | 10.0 | если T-стык не сможет стать splitter |
| port/through collision | ∞ | запрещено |
| terminal/obstacle | ∞ | запрещено |

Параметры (`route.pf`):

| Параметр | Default | Смысл |
|---|---:|---|
| `p_fac` | 1.0 | начальный present-фактор |
| `p_grow` | 1.5 | рост `p_fac` за итерацию |
| `p_fac_max` | 1000.0 | предел present-фактора |
| `h_inc` | 1.0 | прирост истории за единицу overuse |
| `max_iters` | 40 | предел итераций |
| `stall_iters` | 6 | нет улучшения → усилить `p_fac` |
| `overuse_tolerance` | 0.0 | допуск (для rate-ресурсов) |
| `ripup` | `all` | `all` или `fraction` |
| `ripup_fraction` | 0.5 | доля худших net при `fraction` |
| `max_expansions_per_net` | 200000 | детерминированный бюджет |
| `max_queue` | 100000 | детерминированный бюджет |

Детерминизм: все стоимости считаются в `float`, но сравнение — по
`(round(cost, 9), tile, dir, state)`; очередь — heap с `(f, g, counter, state)`;
`counter` — порядок вставки, а не время. Никаких `time`, `random` без seed,
wall-clock deadline.

### 1.5. Итерации

```text
1. Порядок сетей: (-rate, min_y, min_x, net_id).
2. Initial route: для каждого net — дерево при h=p=0.
   Если net не развёлся — запомнить unrouted, продолжить.
3. Посчитать over(r) и total_overuse.
4. Если total_overuse == 0 и unrouted == 0 — успех.
5. Обновить h(r) += h_inc · over(r).
6. Выбрать rip-up set:
   - все net, использующие перегруженные ресурсы;
   - отсортировать по (-доля overuse, -rate, net_id);
   - при ripup=fraction — первые ripup_fraction.
7. Снять ресурсы rip-up net, перестроить их в порядке шага 1.
8. p_fac ← min(p_fac · p_grow, p_fac_max).
9. Если нет улучшения stall_iters — усилить p_fac, повторить.
10. Если iterations == max_iters или stall — fail:
    routing_no_convergence с iterations, total_overuse, hotspots.
```

Недостижимость:

- для net — `max_attempts = 3`; если терминал всё ещё не достигнут, записать
  `unreachable_targets` и `blocked_by` (какие net занимают ресурсы вокруг);
- продолжить остальные net, чтобы отчёт содержал все проблемы;
- в конце — `belt_unreachable` (error) с координатами терминала и
  блокирующими net; не `info` и не «частичный успех»;
- `route.engine=legacy` не затрагивается.

### 1.6. Совместимость с текущими механизмами

| Механизм | Сейчас | Контракт NC |
|---|---|---|
| `enforce_front_entries` | Пост-пасс поворачивает belt перед input. | Сохраняется после NC; NC уже штрафует side/blocked, пост-пасс лишь докручивает. Валидатор не меняется. |
| `annotate_underground_entries` | Ставит `entry_state` после splitters. | Выполняется после финальных трасс и splitters; метрики front/side/blocked/unfed те же. |
| `fold_through_outputs` | После routing двигает sub-run и удаляет stub. | NC-06 резервирует `through` и row-шину; fold **не двигает** трассы, а только удаляет stub, если шина уже на port-row; иначе fallback. |
| `place_splitters` | Ставит splitter на T-стык после routing. | NC-07 заранее резервирует `splitter` 1×2; `place_splitters` использует план; невозможный стык — `splitter_fallback` (info), занятый план — `splitter_overuse` (error). |
| surplus/backpressure | Source-only net без терминала. | Source-only net — lowest priority; маршрутизируется как dead-end и не обязана соединяться с sink; `surplus_backpressure` остаётся info; ресурсы всё равно учитываются. |
| start/end, sprites, icons | `assign_belt_shapes` после routing. | Без изменений; `shape`/`sprite_row`/`data-*` строятся по финальным net. |
| terminals | Hard obstacles. | `terminal(t)` — capacity 0; NC никогда не пересекает; `entity_on_terminal` сохраняется. |
| fluids | Трубы route до belt. | NC работает только с belt-слоем; pipe — soft obstacle; fluid-роутер не меняется. |
| repair A\* | Сшивает компоненты. | В pathfinder-режиме repair не нужен; оставить как fallback для `legacy` и для аварийного добивания, но не как основной механизм. |

### 1.7. Explicit fail

Новые/подтверждённые коды (все — `error`, если не указано):

| Код | Когда | Поля |
|---|---|---|
| `routing_overuse` | `total_overuse > 0` после `max_iters` | `tile`, `resource`, `nets`, `overuse` |
| `routing_no_convergence` | stall/лимит итераций | `iterations`, `total_overuse`, `hotspots` |
| `belt_unreachable` | терминал не достигнут | `net`, `tile`, `blocked_by` |
| `belt_disconnected` | финальный net > 1 компоненты | `net`, `components`, `first_tiles` |
| `splitter_overuse` | запланированный splitter-сайт занят | `tile`, `net`, `entity` |
| `port_resource_conflict` | чужой net на port/through | `tile`, `port_id`, `nets` |
| `routing_budget_exceeded` | превышен детерминированный бюджет | `net`, `expansions`, `queue` |

Правило: ошибка всегда содержит координаты и имена net; `--strict` падает;
`info` для этих кодов запрещён.

### 1.8. Метрики

| Метрика | Где | Смысл |
|---|---|---|
| `routing_total_overuse` | `routing_report.json` | сумма overuse после финала (должна быть 0) |
| `routing_iterations` | `routing_report.json` | число итераций |
| `routing_ripups` | `routing_report.json` | суммарное число rip-up/reroute |
| `routing_wirelength` | `routing_report.json` / `metrics.json` | шаги путей, включая tunnel interior |
| `routing_underground_pairs` | оба | число пар |
| `routing_splitters` | оба | число splitter |
| `routing_max_overuse` | `routing_report.json` | максимум по ресурсам |
| `routing_unrouted_nets` | `routing_report.json` | число несоединённых net |
| `routing_steiner_edges` | `routing_report.json` | число рёбер деревьев |
| `routing_tunnel_tiles` | `routing_report.json` | interior-тайлы |
| `routing_history_hotspots` | `routing_report.json` | top-N ресурсов по `h` |
| `routing_runtime_s` | **только** `routing_report.json` | время; не входит в hash `layout.json`/`metrics.json` |

`belt_tiles` остаётся surface-метрикой; `wirelength` считает и туннели —
поэтому они не обязаны совпадать. `runtime_s` не попадает в детерминированные
артефакты.

### 1.9. Тесты

| Уровень | Что проверяем | Файл |
|---|---|---|
| Unit: resources | ёмкости, совместность surface/tunnel, entry/exit, port, splitter 1×2, дробный overuse | `tests/routing/test_resources.py` |
| Unit: cost | base/h/p, front<side<blocked, turn/tunnel, детерминизм | `tests/routing/test_cost.py` |
| Unit: tree | 2/4/8 терминалов, prune, точный rip-up ресурсов | `tests/routing/test_tree.py` |
| Integration: synthetic | две сети крест-накрест, три сети, сходимость за `max_iters`, одинаковый hash | `tests/routing/test_negotiated.py` |
| Integration: unreachable | замурованная сеть → `belt_unreachable` с координатами, без частичного pass | `tests/routing/test_unreachable.py` |
| Parity: legacy | B0 byte-identical; B1 legacy равен текущему | `tests/routing/test_legacy_parity.py` |
| Regression: B2–B4 | build + `verify --strict`; 0 errors; метрики; runtime | `tests/routing/test_b2_b4.py` (slow) |
| Property | overuse ≥ 0; нет ресурса сверх ёмкости; каждый net — одна компонента; нет чужого port-тайла | `tests/routing/test_properties.py` |

### 1.10. Ожидаемый эффект

| Стенд | Сейчас | Цель NC | Комментарий |
|---|---:|---:|---|
| B0 | 0 | 0 | legacy; pathfinder — smoke, hash не сравнивается |
| B1 | 0 / 1519 | 0 / ≤1519 | конверт: stubs ≤64, drops ≥22, front ≥32, side ≤13, blocked/unfed 0, splitters ≤1 |
| B2 | 9 | **0** | area ≤5329; warnings ≤5; unfed 0 |
| B3 | 8 | **0** | area ≤7081; warnings ≤19; unfed 0 |
| B4 | 17 | **0** | area ≤14380; warnings ≤42; `splitter_no_input` 0 |

Допускается рост `transport_cost`/`wirelength` до +10% на B2–B4 из-за
обходов; рост больше — отдельное объяснение в отчёте, не «зелёный по
умолчанию».

### 1.11. Задачи NC

| ID | Задача | Зависит от | Слож. | Deliverable | Критерий приёмки |
|---|---|---|---|---|---|
| **NC-01** | ResourceGrid: ресурсы, ёмкости, overuse, config `route.pf` | — | M | `src/aitorio/resources.py`; поля `RouteConfig`; unit-тесты | surface/tunnel/entry/exit/port/splitter; overuse-формула; 0 изменений пайплайна |
| **NC-02** | Cost model: base/h/p, параметры, детерминизм | NC-01 | M | `src/aitorio/routing_cost.py`; тесты | front<side<blocked; turn/tunnel; одинаковый cost при повторе |
| **NC-03** | Multi-terminal дерево и rip-up bookkeeping | NC-01, NC-02 | L | `NegotiatedRouter` (tree, prune, resource usage) | 2/4/8 терминалов; дерево связно; remove/add точны |
| **NC-04** | Negotiated loop: порядок, overuse, history/present, stall, unreachable | NC-03 | L | итеративный контроллер в `routing.py` | синтетика 2–3 сети; сходимость; явный fail |
| **NC-05** | Engine integration + legacy parity | NC-04 | L | `route.engine`; ветка в `pipeline.py`; B0/B1 parity | legacy B0 hash; pathfinder B0/B1 0 errors; B1-конверт |
| **NC-06** | Port/through/terminal resources + fold integration | NC-05 | M | port/through ресурсы; `fold_through_outputs` без пост-движения | through валиден; 0 port-conflict; B1 drops ≥22 |
| **NC-07** | Splitter/junction reservation | NC-06 | M | junction plan; 1×2 резерв; `place_splitters` использует | запланированные сайты; 0 `splitter_overuse`; fallback info |
| **NC-08** | Underground braiding/tier caps/front-side | NC-06 | M | tunnel-ресурсы; `run<=ug_max`; front/side/blocked | 0 blocked/unfed; пары легальны; front ≥ baseline |
| **NC-09** | Metrics/validation/report + `routing_report.json` | NC-08 | M | метрики, коды, отчёт | поля из §1.8; runtime отдельно; deterministic counts |
| **NC-10** | B2/B3/B4 hardening | NC-07/08/09, PS-07 | L | 0 errors на B2–B4; координаты; B1 guard | B2/B3/B4 **0**; area targets; без info-маскировки |
| **NC-11** | Determinism & performance | NC-10 | M | фиксированные бюджеты; 2-run hash; runtime | одинаковый hash; бюджет §5.4 |
| **NC-12** | Acceptance/regression suite | NC-10, IT-19 | L | `tests/routing/`, docs, gate NC-5 | B0–B4; 2 builds; отчёт; NC-5 зелёный |

### 1.12. Feature-гейты NC

| Gate | Когда | Команда/артефакт | Pass criteria | Блокирует |
|---|---|---|---|---|
| **NC-0** Contract | конец Wave 1 | `pytest tests/routing/test_resources.py tests/routing/test_cost.py -q`; `out/gates/NC0.json` | ресурсы/стоимость/детерминизм; пайплайн не изменён | NC-03 |
| **NC-1** Synthetic convergence | конец Wave 2 | `pytest tests/routing/test_tree.py tests/routing/test_negotiated.py -q`; `out/gates/NC1.json` | 2–3 сети, `total_overuse=0`, одинаковый hash | NC-04/NC-05 |
| **NC-2** Legacy parity | конец Wave 3 | build B0/B1; `verify --strict`; `out/gates/NC2.json` | B0 golden; B1 0/0, area ≤1519 | NC-06 |
| **NC-3** B2 clean | конец Wave 5 | `aitorio build configs/B2.yaml && verify --strict`; `out/gates/NC3.json` | B2 0 errors, area ≤5329, unfed 0 | NC-10 |
| **NC-4** B3/B4 clean | конец Wave 6 | build B3/B4 + `verify --strict`; `out/gates/NC4.json` | B3/B4 0 errors; area targets; runtime | NC-12 |
| **NC-5** Routing acceptance | конец Wave 8 | B0–B4 + 2 builds + `routing_report.json`; `out/gates/NC5.json` | все цели §5.3; детерминизм; explicit fail | G7 |

---

## 2. Workstream PS — process synthesis (P-graph / superstructure)

### 2.1. Цель

Сделать выбор **структуры производства** явным и проверяемым:

- какие рецепты активны (support);
- какие материалы производятся, импортируются или являются побочками;
- какие побочки потребляются, уходят в sink или запрещены;
- какие альтернативы (N-best) существуют и чем они отличаются.

LP остаётся sizing-солвером: PS выбирает support/рёбра, LP считает машины и
рейты. Это не заменяет LP, а ограничивает его.

### 2.2. M/O-граф и MSG

M/O-граф:

- **M-узлы** — item/fluid: `supplied`, `target`, `intermediate`, `byproduct`.
- **O-узлы** — рецепты: `inputs`, `outputs`, `machine`, `energy`, `allowed`.
- **Рёбра** `M→O` (вход) и `O→M` (выход) с количеством за крафт.
- Multi-output рецепт — один O с несколькими выходными рёбрами; primary =
  максимальный output, остальные — byproducts. Для oil-цепочки это
  `advanced-oil-processing` → heavy/light/petroleum; cracking — отдельные O.
- Циклы (oil cracking) — SCC; MSG не зацикливается, хранит visited.

MSG (maximal structure generation):

1. Стартовать с targets.
2. Для каждого материала, которого нет в supplied, добавить всех allowed
   producers; для каждого producer добавить все inputs и все outputs
   (byproducts).
3. Если материал не supplied и не имеет producer — структура неполна:
   `structure_infeasible` с материалом.
4. Отсечь O, не достижимые от targets и не связанные с supplied (нерелевантные
   рецепты).
5. Детерминированно отсортировать M/O/рёбра.

MSG — это надмножество; оно ещё не решение. Оно даёт границы для SSG/MILP и
диагностику «почему рецепт вообще появился».

### 2.3. SSG vs superstructure MILP

| Условие | Метод | Почему |
|---|---|---|
| `ps.mode=legacy` | ничего не выбираем, текущий LP | B0/B1 parity |
| `\|O\| ≤ 24` и `MSG edges ≤ 200` и `structures ≤ ps.max_structures` | **SSG** с лимитами | точный перебор, N-best бесплатно |
| `\|O\| > 24` или SSG-лимит | **superstructure MILP** | перебор взрывается |
| `ps.mode=ssg` / `ps.mode=milp` | принудительно | тесты/диагностика |
| N-best при MILP, `K ≤ 5` | MILP + no-good cuts | дороже, но контролируемо |

SSG:

- рекурсивно выбирать неудовлетворённый материал и ветвиться по producer;
- после каждого выбора — LP-проверка осуществимости (баланс, targets);
- лимиты: `max_structures=2000`, `max_depth=32`, `max_lp_checks=5000`;
- дедуп по active set; детерминированный порядок рецептов;
- при лимите — `ssg_limit_hit` и переход на MILP.

Superstructure MILP:

```text
min  Σ_r tile_seconds_r · x_r
   + Σ_m raw_cost_m · supply_m
   + Σ_m sink_penalty_m · sink_m
   + Σ_r fixed_cost_r · y_r

s.t. Σ_r a[m,r] · x_r + supply_m - sink_m = demand_m     ∀ m
     x_r ≤ M_r · y_r
     x_r ≥ ε · y_r
     y_r ∈ {0,1}, x_r ≥ 0, supply_m ≥ 0, sink_m ≥ 0
     supply_m = 0  для produce
     sink_m = 0    для forbid
```

- `a[m,r]` — чистый выход материала `m` за крафт (registry).
- `M_r` — big-M: `max_demand / min_output_per_craft`, либо rate cap.
- `ε` — `1e-3` или `ps.min_rate`.
- `fixed_cost_r` координируется с IT-26 (fixed-charge LP), чтобы не было двух
  наборов бинарников.
- HiGHS: `mip_rel_gap=0`, `mip_abs_gap=0`, `threads=1`, `random_seed=0`,
  детерминированный `mip_max_nodes`; при лимите — LP + heuristic, статус
  `milp_limit_hit` (не «optimal»).
- Tie-break: детерминированная лексикографическая цель по имени рецепта или
  post-processing; нельзя позволять solver'у выбирать произвольно.

### 2.4. Побочки

- Каждая побочка — явное ребро `O→M`. Нет «скрытого» surplus.
- Если у M нет потребителя и M не target: кандидат в sink.
- Политика per-byproduct:
  - `sink` — разрешить `sink_m ≥ 0` со штрафом `sink_penalty_m`;
  - `backpressure` — `sink_m = 0`, производство ≤ потребление; структура
    может стать infeasible (это честный результат);
  - `forbid` — рецепт с этой побочкой не может быть активен.
- `sink`-ребро и `byproduct_sink_flow` попадают в `Plan`/`metrics.json`.
- `allow_abstract_sink` остаётся compatibility-флагом: `false` переводит
  byproducts в `backpressure`.

Для B2 oil: heavy/light/petroleum — sink с штрафом; это заменяет текущий
пост-фактум `byproduct_surplus` и делает поток видимым.

### 2.5. Produce/import и N-best

Ограничения пользователя:

| Ограничение | Семантика | Ошибка при конфликте |
|---|---|---|
| `ps.produce: [m]` | хотя бы один активный O производит m | `produce_no_producer` |
| `ps.import: [m]` | запретить все O, производящие m; добавить supply | `import_is_target` |
| `supplied` | import по умолчанию | — |
| `allowed_recipes` / `ps.recipe_deny` | фильтр O | `recipe_denied` |
| produce + import одного m | противоречие | `produce_import_conflict` |

N-best:

- SSG даёт N-best естественно;
- MILP: no-good cut `Σ_{r∈S} y_r ≤ |S|-1` (или exclusion точного набора),
  `K = ps.n_best` (default 5), diversity-фильтр по symmetric difference;
- `structures.json`: `structure_id`, active recipes, flows, byproduct sinks,
  objective, area proxy, transport proxy, external supply cost.
- Детерминизм: K фиксирован, сортировка по `(objective, structure_id)`.

### 2.6. Интеграция

```text
PS (M/O + MSG + SSG/MILP) → Plan.structure_id / active_recipes / byproduct_sinks
  → LP sizing (существующий `_solve_lp`, ограниченный support)
  → blocks → placement → NC → validation → render
```

- `Plan` расширяется: `structure_id`, `active_recipes`, `byproduct_sinks`,
  `external_supply`.
- `build_plan(cfg, reg, structure=None)`: если `structure` задан — LP только по
  active recipes; если `ps.mode=legacy` — текущее поведение.
- Сравнение вариантов: `score = area_proxy + λ·transport_proxy +
  external_supply_cost`; полный build — только для top-K, остальные — LP/HPWL
  proxy.
- B1: `ps.mode=legacy`; PS прогоняется в тесте и должен дать тот же active set,
  но артефакт B1 не меняется.
- B2: `ps.mode=auto`; структура может измениться осознанно (byproduct-рёбра,
  cracking, sink). Это фиксируется в `structures.json` и `docs/02`.
- B3/B4: `auto`; если PS ухудшает routing, допускается `legacy`-структура, но
  цель 0 ошибок всё равно обязательна.

### 2.7. Метрики

| Метрика | Артефакт | Смысл |
|---|---|---|
| `structures_enumerated` | `structures.json` | сколько структур перебрано |
| `structures_feasible` | `structures.json` | сколько прошло баланс |
| `chosen_structure_id` | `plan.json`/`metrics.json` | выбранная структура |
| `byproduct_sink_flow` | `metrics.json` | поток каждой побочки в sink |
| `external_supply_cost` | `metrics.json` | стоимость импорта |
| `msg_nodes` / `msg_edges` | `structures.json` | размер MSG |
| `ssg_limit_hit` | `structures.json` | перебор упёрся в лимит |
| `milp_status` / `milp_gap` | `structures.json` | статус/зазор |
| `n_best` | `structures.json` | число альтернатив |
| `structure_score` | `structures.json` | area+transport+supply proxy |

### 2.8. Тесты

| Уровень | Что | Файл |
|---|---|---|
| Unit: M/O | стехиометрия, multi-output oil, детерминизм | `tests/synthesis/test_mo_graph.py` |
| Unit: MSG | простая цепочка, развилка, цикл cracking, отсечение | `tests/synthesis/test_msg.py` |
| Unit: SSG | 1 структура, 2 alternatives, лимит, dedup | `tests/synthesis/test_ssg.py` |
| Unit: MILP | y/x/ε, sink, forbid, produce/import, tie-break | `tests/synthesis/test_milp.py` |
| Integration: B1 | PS даёт тот же active set; B1 legacy hash не меняется | `tests/synthesis/test_b1_parity.py` |
| Integration: B2 | oil byproducts explicit; sink flow; 0 errors | `tests/synthesis/test_b2_structure.py` |
| Integration: N-best | ≥3 альтернативы; diversity; deterministic | `tests/synthesis/test_nbest.py` |
| Property | mass balance; нет активного O без потока; sink ≥0 | `tests/synthesis/test_properties.py` |

### 2.9. Ожидаемый эффект

- Побочки oil/uranium явные; `byproduct_sink_flow` виден в отчёте.
- Меньше ручных `supplied`: пользователь задаёт produce/import, а не список
  рецептов-костылей.
- N-best альтернативы для UI/Pareto.
- B2 меняется осознанно: structure id, byproduct edges, возможно cracking;
  area ≤5329 и 0 errors — обязательны.
- B1 не меняется: legacy-структура, тот же hash/метрики.

### 2.10. Задачи PS

| ID | Задача | Зависит от | Слож. | Deliverable | Критерий приёмки |
|---|---|---|---|---|---|
| **PS-01** | M/O-граф из registry | — | M | `src/aitorio/synthesis.py`: M/O nodes+edges, multi-output | B1/B2 графы; oil 3 выхода; round-trip JSON |
| **PS-02** | MSG | PS-01 | L | MSG с targets/supplied/allowed/deny | B1 MSG ⊇ active set, без нерелевантных; B2 включает oil; циклы не зацикливаются |
| **PS-03** | SSG с лимитами | PS-02 | L | SSG + LP-проверка + dedup | простая цепочка/развилка; лимит → `ssg_limit_hit` |
| **PS-04** | Superstructure MILP | PS-02, PS-03 | L | MILP на HiGHS; статус/fallback | B2 решается; y/x/ε; deterministic tie-break |
| **PS-05** | Побочки и sink-политика | PS-04 | M | O→M edges, sink vars, policies | B2 oil sink flow; forbid/backpressure тесты |
| **PS-06** | Produce/import + N-best | PS-05 | M | constraints + no-good cuts/SSG N-best | fork produce/import; ≥3 alternatives; deterministic |
| **PS-07** | Интеграция structure→sizing→layout | PS-06, IT-13/15 | M | `Plan.structure_id` и т.д.; `build_plan` | B1 legacy; B2 новая структура; cross-stage OK |
| **PS-08** | Метрики/отчёт/API | PS-07 | M | `structures.json`, metrics, `/api/structures` | поля §2.7; deterministic |
| **PS-09** | Приёмка PS | PS-08, NC-10 | L | B2 с PS; B3/B4 auto/legacy; B0/B1 parity; docs | B2 0 errors; B1 hash; N-best; PS-4 |

### 2.11. Feature-гейты PS

| Gate | Когда | Команда/артефакт | Pass criteria | Блокирует |
|---|---|---|---|---|
| **PS-0** M/O+MSG | конец Wave 1 | `pytest tests/synthesis/test_mo_graph.py tests/synthesis/test_msg.py -q`; `out/gates/PS0.json` | B1/B2 MSG; oil multi-output; 0 нерелевантных рецептов | PS-03 |
| **PS-1** Structure solve | конец Wave 2 | `pytest tests/synthesis/test_ssg.py tests/synthesis/test_milp.py -q`; `out/gates/PS1.json` | SSG small; MILP B2; deterministic | PS-05 |
| **PS-2** Byproducts/constraints | конец Wave 3 | `pytest tests/synthesis -q`; B1 parity; `out/gates/PS2.json` | B1 unchanged; B2 sink; produce/import | PS-07 |
| **PS-3** Integration/N-best | конец Wave 4 | `aitorio synthesize configs/B2.yaml`; build B2; `out/gates/PS3.json` | structure_id; N-best; area proxy; cross-stage | PS-09 |
| **PS-4** PS acceptance | конец Wave 8 | B0/B1/B2/B3/B4 + `structures.json`; `out/gates/PS4.json` | B0/B1 parity; B2–B4 0 errors; deterministic | G7 |

---

## 3. Workstream MX — слияние с планом инсертеров

### 3.1. Принцип

`docs/03` уже содержит 32 задачи, 5 FI-гейтов, 9 волн и критический путь.
Мы **не переписываем** его. Мы:

- ставим каждой IT-задаче общую волну и общий гейт;
- фиксируем конфликты геометрии/throughput и порядок;
- сводим validation-коды в один реестр;
- встраиваем FI-0…FI-4 в G0–G7;
- явно говорим, что раньше, что позже, что параллельно.

### 3.2. Mapping IT-01…IT-32 → общие волны/гейты

| IT | Тема | Волна | Гейт | Статус/задел | Связка |
|---|---|---|---|---|---|
| **IT-01** | Полные stats инсертеров | W1 | FI-0 | частично: `data.py` читает `pickup_position` для `reach`, но нет `pickup/drop_distance` | NC-08, IT-10 |
| **IT-02** | Rates/throughput | W1 | FI-0 | нет | PS-07, MX-05 |
| **IT-03** | Схема `inserter_plan` | W1 | FI-0 | нет | NC-01, MX-04 |
| **IT-04** | `inserter_stats.json` | W1 | FI-0 | нет | NC-09 |
| **IT-05** | Config schema | W2 | FI-1 | нет | MX-03 |
| **IT-06** | Legacy compat | W2 | FI-1 | частично: `inserter_max` уже есть | MX-03 |
| **IT-07** | Plan API | W3 | FI-1 | нет | PS-08 |
| **IT-08** | Viewer UI | W4 | FI-1 | нет | NC-06 |
| **IT-09** | Compact single template | W3 | FI-2 | задел: row templates, margin 2 | NC-06, NC-08 |
| **IT-10** | Long-handed 2 тайла | W3 | FI-2 | нет | NC-08 |
| **IT-11** | Bulk/stack | W4 | FI-2 | нет | NC-06, MX-05 |
| **IT-12** | Fluid-only compact | W4 | FI-2 | нет | PS-07 |
| **IT-13** | Block builder/выбор шаблона | W4 | FI-1/FI-2 | задел: `build_blocks` | NC-05/06 |
| **IT-14** | Throughput-модель | W4 | FI-2 | нет | PS-07, MX-05 |
| **IT-15** | Per-port selection | W4 | FI-1/FI-2 | нет | PS-07 |
| **IT-16** | Lane/priority | W5 | FI-2 | нет | NC-06 |
| **IT-17** | `inserter_plan` контракт | W5 | FI-2 | нет | NC-06, NC-09 |
| **IT-18** | Compact stub/bus routing | W5 | FI-2 | нет | **сливается с NC-05/NC-07** |
| **IT-19** | Validation throughput/reach/lane | W6 | FI-3 | нет | NC-09 |
| **IT-20** | Metrics/inserter stats | W6 | FI-3 | нет | NC-09 |
| **IT-21** | SVG/PNG render | W6 | FI-3 | задел: pickup/drop render | NC-08 |
| **IT-22** | Viewer overlays/headless | W7 | FI-3 | задел: viewer/DOM | NC-09 |
| **IT-23** | Area-aware cost | W5 | FI-2 | нет | placement, не NC |
| **IT-24** | SA/compaction | W6 | FI-3 | нет | NC-11 |
| **IT-25** | Area benchmarks | W7 | FI-3 | нет | NC-11 |
| **IT-26** | Fixed-charge LP/MILP | W6 | G2 | нет | **координация с PS-04** |
| **IT-27** | Fluid compact sizing | W6 | FI-3 | нет | PS-07 |
| **IT-28** | LP↔layout feedback | W7 | FI-4 | нет | PS-07 |
| **IT-29** | B0 legacy/golden | W7 | FI-4 | задел: B0 golden уже есть | NC-05 |
| **IT-30** | B1c/B2c presets | W8 | FI-4 | нет | NC-10, NC-12, PS-09 |
| **IT-31** | Migration/compat | W7 | FI-4 | задел: config defaults | MX-03 |
| **IT-32** | Acceptance/DoD | W8 | FI-4 | нет | MX-06 |

> Волны IT в этой таблице — **общие** волны §4, а не волны `docs/03`.
> Внутри общей волны порядок IT-задач остаётся таким, как в `docs/03` §4.1.

### 3.3. Конфликты и порядок

| Механизм | Что меняет | Влияние на NC | Влияние на PS/LP | Порядок |
|---|---|---|---|---|
| `compact_ports` / `through_outputs` (IT-09/13) | footprint, port coords, row bus | Меняет `port`/`through` ресурсы и Steiner-цели; NC-06 должен знать port-тайлы | Меняет `max_rate_per_block`; PS-07 использует реальные порты | IT-09 в W3; NC-06 в W4; финальный re-tune NC-08 в W5 |
| `types-v1` throughput/reach (IT-14/15/17) | реальный `items_per_s`, count, lane | Влияет на rate-порог side-load и `through` | PS/LP sizing должен учитывать реальный throughput; иначе блоки «не пролезут» | IT-14/15 в W4; PS-07 в W4; MX-05 в W5 |
| Long-handed 2 тайла (IT-10) | port-ряд +2, `bus_offset=2` | Меняет координаты терминалов и длину Steiner-путей | Меняет площадь блока/HPWL | IT-10 W3; NC-08 W5 |
| Bulk/stack (IT-11) | 1×1, высокий throughput, low-rate guard | Меняет `rate/cap` и необходимость side-load | Меняет число блоков при высоких рейтах | IT-11 W4; NC-06/08 W4–W5 |
| Fluid-only compact (IT-12) | pipe-порт на периметре | Трубы остаются soft; belt-порты меняются | Меняет grouping/fluid sizing | IT-12 W4; PS-07 W4 |
| IT-18 compact routing | stub в gap, резервирование коридоров | **Дублирует NC** | — | Не делать отдельно: merge в NC-05/07; IT-18 закрывается через NC |
| IT-26 fixed-charge LP | бинарники `y_b`, стоимость блока | — | **Дублирует PS-04** | PS-04 владеет structural `y_r`; IT-26 — block-level cost; один solver, разные переменные |
| IT-23/24 placement/SA | area-aware cost, compaction | Может использовать `history` NC (NC-F1) | — | IT-23/24 после NC-08; NC-F1 — Wave 9, optional |

### 3.4. Общий реестр validation-кодов

Все коды — в `src/aitorio/validation_codes.py` (MX-02), с полями
`code`, `severity`, `stage`, `owner`, `message_ru`. Правило: **нельзя
эмитить код, которого нет в реестре**.

| Код | Severity | Stage | Owner | Смысл |
|---|---|---|---|---|
| `belt_unreachable` | error | routing | NC | терминал не достигнут |
| `belt_disconnected` | error | validation | NC | net > 1 компоненты |
| `routing_overuse` | error | routing | NC | overuse после лимита |
| `routing_no_convergence` | error | routing | NC | stall/лимит итераций |
| `routing_budget_exceeded` | error | routing | NC | детерминированный бюджет |
| `splitter_overuse` | error | routing | NC | splitter-сайт занят |
| `port_resource_conflict` | error | routing | NC | чужой net на port/through |
| `underground_front_blocked` | error | validation | NC | вход против подачи |
| `underground_entry_unfed` | warning | validation | NC | вход без подачи |
| `underground_side_entry` | info/warning | validation | NC | side-load; warning near cap |
| `splitter_fallback` | info | routing | NC | T-стык остался belt |
| `splitter_skipped_*` | info | routing | NC | sidetap/sideload/4way |
| `through_output_rate_exceeded` | warning | validation | IT/NC | side-load не влезает |
| `through_output_no_belt` | error | validation | IT/NC | through без belt |
| `through_output_item_mix` | error | validation | IT/NC | чужой item |
| `through_output_wrong_direction` | error | validation | IT/NC | belt смотрит в машину |
| `inserter_throughput` | error | validation | IT | `Σ throughput < flow` |
| `inserter_reach` | error | validation | IT | не достаёт |
| `inserter_pickup_distance` | error | validation | IT | неверная дистанция |
| `inserter_drop_distance` | error | validation | IT | неверная дистанция |
| `inserter_lane` | error | validation | IT | lane-конфликт |
| `inserter_type_not_allowed` | error | validation | IT | тип запрещён |
| `inserter_count` | error | validation | IT | не хватает инсертеров |
| `inserter_bulk_low_rate` | info | validation | IT | bulk на низком рейте |
| `gap_too_small_for_bus` | error | blocks | IT | шина не влезает |
| `inserter_plan_mismatch` | error | cross-stage | IT | port ↔ plan 1:1 |
| `structure_infeasible` | error | synthesis | PS | MSG/SSG infeasible |
| `byproduct_sink_missing` | error | synthesis | PS | побочка без sink/потребителя |
| `produce_import_conflict` | error | synthesis | PS | produce+import |
| `produce_no_producer` | error | synthesis | PS | produce без producer |
| `import_is_target` | error | synthesis | PS | import цели |
| `recipe_denied` | error | synthesis | PS | рецепт запрещён |
| `structure_limit` | info | synthesis | PS | SSG/MILP лимит |
| `entity_on_terminal` | error | validation | legacy | belt/pipe/splitter на терминале |
| `inserter_output_no_belt` | error | validation | legacy | output без belt |
| `inserter_belt_target` | error | validation | legacy | input без belt |

Политика severity:

- физическая невозможность / нарушение инварианта — **error**;
- near-capacity, деградация производительности — **warning**;
- эстетика, fallback, осознанное упрощение — **info**;
- понижение error→info запрещено; `--strict` считает warnings ошибками на
  гейте, но не меняет их severity в артефакте.

### 3.5. Общие метрики

| Метрика | Owner | Артефакт | Гейт |
|---|---|---|---|
| `area_bbox`, `belt_tiles`, `pipe_tiles`, `transport_cost` | общая | `metrics.json` | G5/G7 |
| `routing_total_overuse`, `routing_iterations`, `routing_ripups` | NC | `routing_report.json` | NC-3/4/5 |
| `routing_wirelength`, `routing_underground_pairs`, `routing_splitters` | NC | оба | NC-5 |
| `structures_enumerated`, `structures_feasible`, `chosen_structure_id` | PS | `structures.json` | PS-1/3/4 |
| `byproduct_sink_flow`, `external_supply_cost` | PS | `metrics.json` | PS-4 |
| `inserter_by_type`, `inserter_throughput`, `inserter_slack` | IT | `metrics.json`/`inserter_stats.json` | FI-2/3 |
| `blocks_by_template`, `inserter_count` | IT | `metrics.json` | FI-2/3 |
| `output_direct_drops`, `stub_belts` | B1 guard | `metrics.json` | NC-5 |

### 3.6. Встраивание feature-гейтов в G0–G7

G0–G7 остаются точками приёмки; feature-гейты **дополняют** их, не заменяют.
Команды legacy B0/B1 не меняются.

| Существующий gate | Что добавляем | Не ломать |
|---|---|---|
| **G0** Foundations/CI | unit-тесты NC-01/02, PS-01/02, IT-01/02/03 | старые тесты |
| **G1** Data | FI-0, `data check --require-inserter-stats`, MSG/граф-проверка | старый registry |
| **G2** LP | PS-0/PS-1, MILP/SSG на B1/B2, `tests/lp/test_fixed_charge.py` | B0/B1 reference |
| **G3** Blocks | FI-2, `blocks check --require-inserter-plan`, compact/inserter_plan | B0 legacy blocks |
| **G4** Placement | IT-23/24/25, area-target B1c/B2c | старый SA |
| **G5** Routing | NC-2…NC-4, B2/B3/B4 0 errors, B1 guard, `routing_report.json`, FI-3 | B0/B1 strict |
| **G6** Integration | headless types/compact, SVG attrs, `/api/structures` smoke, NC report | старые API |
| **G7** Acceptance | FI-4, PS-4, NC-5, unified DoD | DoD |

`scripts/verify.sh` получает флаги `--nc`, `--ps`, `--inserter` для отдельных
прогонов; полный `scripts/verify.sh` включает всё. Гейты пишут
`out/gates/NC*.json`, `PS*.json`, `FI*.json`.

> Если feature-гейт появляется позже базового G-гейта (например, FI-2 после
> G3, IT-24/25 после G4), соответствующий G-гейт **перезапускается** на этой
> волне с дополнительными проверками. Команды legacy B0/B1 при этом не
> меняются; «зелёный» G-гейт всегда означает прогон на актуальном коде.

### 3.7. Что раньше, что позже, что параллельно

| Когда | Что | Почему |
|---|---|---|
| **Раньше** | NC-01/02, PS-01/02, IT-01…05, MX-01/02 | контракты и данные; без них нельзя начинать алгоритмы |
| **Параллельно** | NC core (NC-03/04) ↔ PS core (PS-03/04) ↔ IT data/config | независимые модули и тесты |
| **Параллельно** | IT geometry (IT-09…13) ↔ NC-05/06 | геометрия меняет порты, но NC-05 может работать на legacy; финальный re-tune — NC-08 |
| **Позже** | IT-24/28, NC-F1 | placement/SA и congestion feedback не нужны для 0 ошибок |
| **Позже** | IT-30/32, NC-12, PS-09 | финальная приёмка после стабилизации B2–B4 |
| **Не параллелить** | IT-18 ↔ NC-05/07 | это один роутер; два параллельных роутера разойдутся |
| **Не параллелить** | PS-04 ↔ IT-26 без координации | оба вводят бинарники; один solver, разные переменные |

### 3.8. Задачи MX

| ID | Задача | Зависит от | Слож. | Deliverable | Критерий приёмки |
|---|---|---|---|---|---|
| **MX-01** | Mapping IT-01…IT-32 → волны/гейты; task board | — | S | таблица §3.2, обновление docs/03-ссылок | все 32 IT имеют волну/гейт; нет дублей |
| **MX-02** | Общий реестр validation-кодов и severity | — | M | `src/aitorio/validation_codes.py`; тест «все коды зарегистрированы» | ни один `cb.add` не использует незарегистрированный код |
| **MX-03** | Feature flags и legacy-совместимость | MX-02, IT-05/06 | M | `route.engine`, `ps.mode`, `inserter_model`; defaults | B0/B1 старые YAML работают; feature-флаги описаны |
| **MX-04** | Контракт port-геометрии | IT-09/13, NC-06 | M | `port`/`through`/`bus_offset`/`margin` в model/config; тесты | compact/long/bulk/through согласованы с NC |
| **MX-05** | Контракт throughput/rate | IT-14/15, PS-07 | M | `effective_throughput`, `required_count`, rate-порог side-load | PS/LP/NC используют одни числа; B1c/B2c counts |
| **MX-06** | Интеграционная приёмка/release | NC-12, PS-09, IT-32 | M | combined checklist, gates, docs, bundle | NC-5/PS-4/FI-4/G7 зелёные; отчёт |

---

## 4. Волны и критический путь

### 4.1. Волны

Волна — батч планирования, а не строгий топологический уровень. Внутри волны
задачи можно вести параллельно; приёмка — только через гейт.

| Wave | Цель | Задачи | Параллельные треки | Выход/гейт |
|---|---|---|---|---|
| **0** | Контракты и реестр | MX-01, MX-02 | review docs/00–03; ADR по ресурсам/структуре | контракты зафиксированы; без гейта |
| **1** | Данные и модели | NC-01, NC-02, PS-01, PS-02, IT-01…04 | NC resources/cost ↔ PS M/O/MSG ↔ IT stats | **FI-0, NC-0, PS-0** |
| **2** | Ядро алгоритмов | NC-03, NC-04, PS-03, PS-04, IT-05, IT-06, MX-03 | NC tree/loop ↔ PS SSG/MILP ↔ IT config | **NC-1, PS-1** |
| **3** | Первая интеграция | NC-05, PS-05, PS-06, IT-07, IT-09, IT-10 | NC legacy parity ↔ PS byproducts ↔ IT geometry | **NC-2, PS-2** |
| **4** | Порты, геометрия, структура | NC-06, NC-07, PS-07, IT-08, IT-11…15, MX-04 | NC ports/splitters ↔ PS integration ↔ IT compact | **FI-1, PS-3** |
| **5** | Throughput и контракт | NC-08, NC-09, PS-08, IT-16, IT-17, IT-18, IT-23, MX-05 | NC underground/metrics ↔ IT selection/plan ↔ PS report | **FI-2, NC-3** |
| **6** | Hardening и валидация | NC-10, NC-11, IT-19, IT-20, IT-21, IT-24, IT-26, IT-27 | NC B3/B4 ↔ IT validation/SA/LP | **NC-4** |
| **7** | Placement/render/bench | IT-22, IT-25, IT-28, IT-29, IT-31 | IT render/bench ↔ NC determinism | **FI-3** |
| **8** | Приёмка | NC-12, PS-09, IT-30, IT-32, MX-06 | NC/PS/IT acceptance ↔ release bundle | **NC-5, PS-4, FI-4, G7** |
| **9** | Опционально/позже | NC-F1 (congestion-aware placement), advanced braiding | не блокирует | — |

### 4.2. Критический путь

```text
NC-01 → NC-02 → NC-03 → NC-04 → NC-05 → NC-06 → NC-07 → NC-08
      → NC-09 → NC-10 → NC-12 → IT-30 → IT-32 → MX-06
```

| Задача | Слож. | Пункты |
|---|---|---:|
| NC-01 | M | 2 |
| NC-02 | M | 2 |
| NC-03 | L | 4 |
| NC-04 | L | 4 |
| NC-05 | L | 4 |
| NC-06 | M | 2 |
| NC-07 | M | 2 |
| NC-08 | M | 2 |
| NC-09 | M | 2 |
| NC-10 | L | 4 |
| NC-12 | L | 4 |
| IT-30 | L | 4 |
| IT-32 | L | 4 |
| MX-06 | M | 2 |
| **Итого** | | **42** |

**Почему он:** ресурсы → стоимость → дерево → negotiated loop → интеграция →
port/splitter/underground → метрики/валидация → B2 → B3/B4 → финальный
routing → B1c/B2c → общая приёмка. Каждое звено потребляет артефакт
предыдущего; обойти можно моком, но нельзя принять.

**Равные соседи:**

- **PS-ветка**: `PS-01 → PS-02 → PS-03 → PS-04 → PS-05 → PS-06 → PS-07 →
  NC-10` = 20 (PS) + 4 (NC-10) = 24; NC-ветка до NC-10 включительно — 28.
  PS-ветка отстаёт на 4 пункта; задержка PS-07 больше чем на 4 пункта делает
  её критической.
- **IT-ветка**: `IT-01 → IT-03 → IT-05 → IT-09 → IT-10 → IT-13 → IT-15 →
  IT-17 → IT-18 → IT-19 → IT-30 → IT-32 → MX-06` = 36 (до IT-32) + 2 = 38,
  на 4 пункта короче NC-ветки. Это зеркало расчёта `docs/03` (36 пунктов до
  IT-32); задержка больше чем на 4 пункта делает IT-ветку критической.

**Поправка на уже сделанное:** если IT-01/03/05 закрыты, вычесть их
пункты из IT-ветки; если NC-01…NC-04 уже прототипированы — вычесть 12 из
NC-ветки. Пересчёт — на старте каждого спринта. Если закрыты IT-13/15/18,
IT-ветка укорачивается, и PS-ветка становится главным риском.

### 4.3. Параллельные треки

| Трек | Состав | Параллельно с | Условие старта |
|---|---|---|---|
| **A. NC core** | NC-01…NC-05 | PS core, IT data/config | с Wave 1 |
| **B. PS core** | PS-01…PS-07 | NC core, IT data/config | с Wave 1 |
| **C. IT data/config** | IT-01…IT-08 | NC/PS core | с Wave 1 |
| **D. IT geometry** | IT-09…IT-13 | NC-05/06 | после IT-05 |
| **E. IT selection** | IT-14…IT-17 | NC-06/07, PS-07 | после IT-13 |
| **F. Validation/render** | IT-19…22, NC-09 | NC-10, IT-24 | после IT-17/NC-08 |
| **G. Placement** | IT-23…25 | NC-10/11 | после IT-17; NC-F1 — позже |
| **H. Acceptance** | NC-12, PS-09, IT-30/32, MX-06 | — | после NC-4/FI-3 |

### 4.4. Жёсткие блокировки

| Ждущая работа | Ждёт | Почему нельзя обойти |
|---|---|---|
| NC-03 | NC-01/02 | без ресурсов/стоимости нет negotiated-поиска |
| NC-04 | NC-03 | rip-up требует дерева и bookkeeping |
| NC-06 | NC-05 | port-ресурс не зависит от конкретной геометрии; IT-13 поставляет координаты через MX-04, финальный re-tune — NC-08 |
| NC-10 | NC-07/08/09, PS-07 | B2–B4 нельзя закрыть без портов, подземки и стабильной структуры |
| PS-03 | PS-02 | SSG перебирает только MSG |
| PS-04 | PS-02/03 | MILP нужен граф и policy выбора |
| PS-07 | PS-06, IT-13/15 | sizing должен видеть реальные блоки/throughput |
| IT-15 | IT-13/14 | выбор типа работает по реальным портам и throughput |
| IT-17 | IT-15/16 | `inserter_plan` — результат выбора/lane |
| IT-18 | IT-13/17 | **сливается с NC**, не отдельный роутер |
| IT-30 | IT-18/19/24/25, NC-10/NC-12 | B1c/B2c — полный layout; B2 должен быть уже без belt-ошибок |
| MX-06 | NC-12, PS-09, IT-32 | финальная приёмка |

> В объединённом плане `IT-32` (финальная приёмка IT) зависит также от
> `NC-12`/`PS-09`: нельзя закрыть фичу инсертеров на layout, который ещё
> падает по routing/structure. Поэтому цепочка `NC-12 → IT-30 → IT-32`
> легальна и входит в критический путь.

---

## 5. Гейты и приёмка

### 5.1. Цепочка гейтов

```text
Wave 0 contracts
  → Wave 1: FI-0 + NC-0 + PS-0
    → Wave 2: NC-1 + PS-1
      → Wave 3: NC-2 + PS-2
        → Wave 4: FI-1 + PS-3
          → Wave 5: FI-2 + NC-3
            → Wave 6: NC-4
              → Wave 7: FI-3
                → Wave 8: NC-5 + PS-4 + FI-4 + G7
```

G0–G7 остаются внешней цепочкой; feature-гейты встраиваются в них (§3.6).
Гейт без `checks`/`hashes` невалиден; `status` — только `pass`/`fail`.

### 5.2. Числовые цели

| Стенд | Сейчас | Цель area | Errors | Warnings | Дополнительные guards |
|---|---:|---:|---:|---:|---|
| **B0** | 240 | **240, byte-identical** | 0 | 0 | golden hash `3d9de09b…`; stubs 3; splitters 0 |
| **B1** | 1519 | **≤1519** | **0** | **0** | belts ≤600; `output_direct_drops ≥22`; `stub_belts ≤64`; front ≥32; side ≤13; blocked/unfed 0; splitters ≤1; transport ≤208 |
| **B2** | 5329 | **≤5329** | **0** (было 9) | ≤5 | unfed 0; все splitter валидны; `byproduct_sink_flow` явный |
| **B3** | 7081 | **≤7081** | **0** (было 8) | ≤19 | unfed 0; splitter errors 0 |
| **B4** | 14098 | **≤14380** (+2%) | **0** (было 17) | ≤42 | `splitter_no_input` 0; parallel belts info допустим |

B1-конверт — это **guard**, а не «примерно»: превышение любого пункта —
провал NC-5/B1, пока не зафиксировано отдельное решение с обоснованием.
B0 всегда собирается с `route.engine=legacy`, `ps.mode=legacy`,
`inserter_model=legacy`, `through_outputs=off`; pathfinder-B0 — smoke
(0 errors, area 240), hash не сравнивается.

### 5.3. Детерминизм

- 2 прогона `aitorio build` с одинаковым config+seed → одинаковый SHA-256
  `layout.json`, `blocks.json`, `plan.json`, `structures.json`.
- `metrics.json` — детерминированный; `routing_report.json` содержит
  `runtime_s`, поэтому в hash не входит.
- Tie-break: NC — `(cost, tile, dir, state)`; PS — `(objective, structure_id)`;
  IT — `priority → items_per_s → name`, порты `(side, role, item, y, x)`.
- Float: `ceil(x - 1e-9)`; MILP `threads=1`, `random_seed=0`; никаких
  wall-clock deadline в выборе маршрута.
- 3-й прогон — только для slow-теста, не для гейта.

### 5.4. Runtime-бюджет

| Стенд | Полный build | NC routing | Комментарий |
|---|---:|---:|---|
| B0 | ≤10 s | ≤3 s | legacy, smoke |
| B1 | ≤45 s | ≤15 s | golden guard |
| B2 | ≤90 s | ≤30 s | текущий routing ~4–6 s; запас на negotiation |
| B3 | ≤120 s | ≤45 s | больше машин/жидкостей |
| B4 | ≤180 s | ≤120 s | 110 машин, 227 инсертеров |
| `verify --strict` | +≤60 s | — | без render/headless |

Измерять `time.perf_counter` внутри pipeline и `/usr/bin/time -p` в гейте;
писать в `out/gates/*.json` и `routing_report.json`. Превышение —
`routing_budget_exceeded` или провал гейта, не «предупреждение».

### 5.5. Severity/explicit fail

- `error` — физическая невозможность, нарушение инварианта, overuse,
  disconnected, throughput/reach, infeasible structure.
- `warning` — near-capacity, деградация, side-entry у предела, rate exceeded.
- `info` — fallback, эстетика, осознанное упрощение.
- **Запрещено** переводить error в info, чтобы пройти strict.
- Каждая ошибка routing/structure содержит `tile`/`net`/`port`/`structure_id`;
  `validation.json` + `report.txt` — машиночитаемы и человекочитаемы.
- `verify --strict` = warnings как errors на гейте; severity в артефакте не
  меняется.

### 5.6. DoD (общий)

- [ ] **NC:** NC-0…NC-5 зелёные; B2/B3/B4 0 errors; B1-конверт; B0 golden;
      `routing_report.json`; explicit fail с координатами.
- [ ] **PS:** PS-0…PS-4 зелёные; B1 legacy parity; B2 structure/byproducts
      явные; N-best; `structures.json`; deterministic.
- [ ] **IT:** FI-0…FI-4 зелёные; все 32 IT закрыты или явно отображены;
      `inserter_plan` 1:1; compact/long/bulk/fluid; throughput/reach 0.
- [ ] **G0–G7:** без регрессий; `scripts/verify.sh` полный зелёный.
- [ ] **Детерминизм:** 2 build → одинаковый hash; runtime в бюджете.
- [ ] **Политика:** ни одна ошибка не понижена до info; все коды в реестре.
- [ ] **Документы:** `docs/02` ссылка на 04; `docs/03` не переписан;
      `docs/04` обновлён; review bundle собран.
- [ ] **Артефакты:** `routing_report.json`, `structures.json`,
      `inserter_stats.json`, `out/gates/*.json`.

---

## 6. Риски и митигации

| # | Риск | Вероятность | Влияние | Митигация | Гейт |
|---|---|---|---|---|---|
| R1 | **PathFinder не сходится / осциллирует** | Высокая | Высокое | history+present, stall-детект, `p_fac` рост, `max_iters`; fallback legacy + explicit fail; не маскировать | NC-1/3/4 |
| R2 | **Детерминизм ломается** (float, порядок rip-up, solver) | Средняя | Высокое | фиксированный порядок, tie-break, `threads=1`, no wall-clock, 2-run hash | NC-5/PS-4 |
| R3 | **SSG комбинаторный взрыв** | Высокая | Среднее | лимиты `max_structures/max_depth/max_lp_checks`; MILP fallback; `ssg_limit_hit` | PS-1/3 |
| R4 | **Дробное округление PS/LP** (MILP continuous, ceil машин) | Средняя | Высокое | fixed-point integerization, пересчёт balance, sink adjustment, тесты | PS-4/PS-9 |
| R5 | **Конфликт compact ports/through с NC** | Высокая | Высокое | MX-04, NC-06 port-ресурсы, fold без пост-движения, re-route affected | FI-1/NC-3 |
| R6 | **Регрессия B0 golden** | Средняя | Высокое | legacy defaults, feature flags, `through_outputs=off`, PS/IT legacy, hash-тест | NC-2/NC-5 |
| R7 | **Runtime выходит за бюджет** | Средняя | Среднее | детерминированные бюджеты, кэш шаблонов, per-net caps, fallback; не MILP по умолчанию | NC-4/5 |
| R8 | **B1 регрессия** (area/stubs/front/splitters) | Средняя | Высокое | B1-конверт §5.2; прогон после каждой волны; fail без waiver | NC-2/5 |
| R9 | **Multi-output/oil смоделирован неверно** | Средняя | Высокое | registry-тесты, B2 oil fixture, MSG/SSG/MILP сверка | PS-0/2/4 |
| R10 | **Разъезд validation-кодов/severity** | Средняя | Среднее | MX-02 единый реестр; тест «код зарегистрирован»; policy §5.5 | G0/G5/G7 |

---

## 7. Порядок внедрения: первый спринт

Цель спринта — **не менять пайплайн**, зафиксировать контракты и получить
зелёные unit-гейты NC-0/PS-0. Все задачи можно вести параллельно; код не
ломает B0/B1.

### 7.1. NC-01 · ResourceGrid · M

**Цель.** Описать ресурсы и перегрузку так, чтобы NC-02…NC-04 не меняли
модель.

**Шаги.**
1. `ResourceKind` (`surface`, `tunnel`, `entry`, `exit`, `port`, `through`,
   `splitter`, `terminal`, `obstacle`).
2. `ResourceGrid`: `add(kind, tile, cap)`, `occ`, `overuse`, `usage`,
   `resource_id`; сортировка `(kind, x, y)`.
3. Правила совместности: surface+tunnel; entry/exit эксклюзивны; port —
   owning net; splitter 1×2; terminal/obstacle cap 0.
4. `RouteConfig.pf`: `p_fac`, `p_grow`, `p_fac_max`, `h_inc`, `max_iters`,
   `stall_iters`, `overuse_tolerance`, `ripup`, `ripup_fraction`,
   `max_expansions_per_net`, `max_queue`.
5. Unit-тесты, без подключения к pipeline.

**Файлы.** `src/aitorio/resources.py` (новый), `src/aitorio/config.py`,
`tests/routing/test_resources.py`.

**Тесты.** surface cap 1; tunnel cap 1; surface+tunnel coexisting; entry reuse
→ overuse; port foreign → overuse; splitter 1×2; дробный through-overuse;
детерминированный порядок.

**Результат.** `pytest tests/routing/test_resources.py -q` зелёный; B0/B1 не
пересобираются.

**Риск.** Перемоделировать splitter/through; держать ресурсы минимальными,
остальное — в `base`/validation.

### 7.2. NC-02 · Cost model · M

**Цель.** Единая формула `base + h + p`, чтобы NC-04 был только контроллером.

**Шаги.**
1. `routing_cost.py`: `CostModel.base(event)`, `history`, `present`,
   `entry_penalty`.
2. Таблица base из §1.4; параметры из `route.pf`.
3. Детерминированный tie-break `(round(cost,9), tile, dir, state)`.
4. Тесты на порядок front<side<blocked, turn/tunnel, повторяемость.

**Файлы.** `src/aitorio/routing_cost.py`, `src/aitorio/config.py`,
`tests/routing/test_cost.py`.

**Результат.** `pytest tests/routing/test_cost.py -q` зелёный; NC-0 готов
(вместе с NC-01).

### 7.3. PS-01 · M/O-граф · M

**Цель.** Явно представить материалы/рецепты/побочки.

**Шаги.**
1. `synthesis.py`: `MaterialNode`, `OperationNode`, `MOEdge`.
2. Заполнение из `Registry.recipes` (`ingredients/results`, amounts).
3. Multi-output: primary + byproducts; oil fixture.
4. Детерминированная сериализация; CLI `aitorio synthesize --graph`.
5. Тесты B1/B2 counts, oil 3 выхода.

**Файлы.** `src/aitorio/synthesis.py` (новый), `tests/synthesis/test_mo_graph.py`.

**Результат.** Граф B1/B2; JSON round-trip; `pytest tests/synthesis/test_mo_graph.py -q`.

### 7.4. PS-02 · MSG · M

**Цель.** Отсечь нерелевантные рецепты до SSG/MILP.

**Шаги.**
1. `msg(graph, targets, supplied, allowed, deny)`.
2. Рекурсия по producers; add inputs/outputs; visited/SCC.
3. Prune недостижимых от targets; проверка «нет producer и не supplied».
4. Тесты: простая цепочка, развилка, oil cracking, запрещённый рецепт,
   детерминизм.

**Файлы.** `src/aitorio/synthesis.py`, `tests/synthesis/test_msg.py`.

**Результат.** `pytest tests/synthesis/test_msg.py -q`; PS-0 готов (вместе с
PS-01).

### 7.5. MX-02 · Единый реестр validation-кодов · M

**Цель.** Не допустить «код-призрак» и произвольный severity.

**Шаги.**
1. `validation_codes.py`: dataclass/словарь `code → severity/stage/owner`.
2. Заполнить существующие коды из `validate.py`/`routing.py` + новые из §3.4.
3. Тест: сканировать `cb.add(...)`/`warnings.append({"code": ...})` и
   проверить, что код зарегистрирован.
4. Обновить таблицу §3.4.

**Файлы.** `src/aitorio/validation_codes.py` (новый),
`tests/validate/test_codes.py`, `docs/04`.

**Результат.** `pytest tests/validate/test_codes.py -q`; ни один код не
эмитится вне реестра.

### 7.6. Порядок и ожидаемый итог спринта

```text
День 1–2: NC-01 + PS-01 + MX-02 (параллельно)
День 2–3: NC-02 (после NC-01); PS-02 (после PS-01)
День 3–4: unit-гейты NC-0, PS-0; review контрактов
```

**Ожидаемый результат:** 5 PR, ни один не меняет `layout.json`/`metrics.json`;
`pytest` зелёный; NC-0 и PS-0 готовы; B0/B1 не пересобираются; следующие
задачи (NC-03/04, PS-03/04) можно запускать сразу.

---

## 8. Связь с существующими документами

| Документ | Роль | Что делает 04 |
|---|---|---|
| `docs/00-plan.md` | Продуктовый/технический спек, §5 блоки, §7 routing, §8 validation | Не добавляет продуктовых требований; уточняет алгоритмы NC/PS в рамках спека |
| `docs/01-implementation-plan.md` | Исходный план, W0–W12, G0–G7, DoD | Сохраняет G0–G7 как внешнюю цепочку; расширяет их feature-гейтами NC/PS/FI; исходные ID не переименовываются |
| `docs/02-status.md` | Снимок v0.11, метрики B0–B4, ограничения | Даёт baseline; в 02 добавлена ссылка на 04; метрики не меняются |
| `docs/03-inserter-types-plan.md` | IT-01…IT-32, FI-0…FI-4, 9 волн, критический путь | **Не переписывается**; 04 маппит IT на общие волны/гейты и фиксирует конфликты |

Правило приоритета: продуктовые требования — `00`; детали IT — `03`;
кросс-воркстрим порядок/гейты — `04`; фактические метрики — `02`.

---

## 9. Что НЕ входит

- **Blueprint export** и сериализация в игровой формат.
- **Боты, поезда, сундуки, логистические сети.**
- **Quality, модули, beacons, бобы.**
- **Другие планеты, spoilage, Space Age-контент вне Nauvis.**
- **Circuit network и фильтрующая логика инсертеров** (`filter_count` — только
  статистика).
- **Полная 2→2 lane-логика splitter** (остаётся текущая схематичная; NC
  резервирует footprint, но не моделирует приоритеты дорожек).
- **Direct insertion как новая фича** (совместимость геометрии сохраняется).
- **Анимация** качания руки/движения; рендер остаётся статичным.
- **Congestion-aware placement (NC-F1)** — отдельный поздний шаг; не входит
  в обязательный критический путь.
- **Многослойная подземка сверх тиров** (4/6/8/10) и произвольная braiding-
  логика за пределами одного interior-слоя.
- **Автоматический research/technology-прогресс**; `capacity_bonus` — вход.
- **Переписывание `docs/03`**; он остаётся источником истины по IT-задачам.

---

## Приложение A. Эскиз конфига (не менять B0/B1)

```yaml
# B2+ — новые возможности включаются явно
route:
  engine: pathfinder        # legacy | pathfinder (default legacy)
  pf:
    p_fac: 1.0
    p_grow: 1.5
    h_inc: 1.0
    max_iters: 40
    stall_iters: 6
    overuse_tolerance: 0.0
    ripup: all
    max_expansions_per_net: 200000
    max_queue: 100000
  output_side_load_max_util: 0.48

ps:
  mode: auto                # legacy | auto | ssg | milp
  max_structures: 2000
  n_best: 5
  sink_penalty: 1.0
  byproduct_policy:
    heavy-oil: sink
    light-oil: sink
    petroleum-gas: sink
  produce: []
  import: []
  recipe_deny: []

tiers:
  inserter_types: [inserter, fast-inserter, long-handed-inserter]
  inserter_priority: [fast-inserter, inserter, long-handed-inserter]
  inserter_capacity_bonus: 1.0

place:
  compact_ports: true
  port_margin: 1
  bus_offset: 1
  allow_long_handed: true
  allow_bulk: true
```

B0/B1 не задают `route.engine`, `ps.mode`, `inserter_types`, `compact_ports` —
работают legacy-путём; `layout.json`/`metrics.json` остаются byte-identical.

## Приложение B. Быстрый чек-лист приёмки

```bash
# 1. Контракты
uv run pytest tests/routing/test_resources.py tests/routing/test_cost.py -q
uv run pytest tests/synthesis/test_mo_graph.py tests/synthesis/test_msg.py -q
uv run pytest tests/validate/test_codes.py -q

# 2. NC
uv run aitorio build configs/B0.yaml && uv run aitorio verify out/B0/layout.json --strict
uv run aitorio build configs/B1.yaml && uv run aitorio verify out/B1/layout.json --strict
uv run aitorio build configs/B2.yaml && uv run aitorio verify out/B2/layout.json --strict

# 3. PS
uv run aitorio synthesize configs/B2.yaml
uv run aitorio build configs/B2.yaml && uv run aitorio verify out/B2/layout.json --strict

# 4. IT
uv run pytest tests/blocks tests/test_inserter_throughput.py -q
uv run aitorio build configs/B1c.yaml && uv run aitorio verify out/B1c/layout.json --strict

# 5. Общая приёмка
uv run pytest tests/acceptance -q
scripts/verify.sh
```

**Ожидаемый результат:** exit 0; B0 golden; B1 0/0 и конверт; B2/B3/B4
0 errors; B1c/B2c throughput/reach 0; 2 build → одинаковый hash; SVG/API/
headless зелёные.
