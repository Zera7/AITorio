# AITorio — план: несколько типов манипуляторов и компактные порты

> Декомпозиция полной (не MVP) поддержки типов инсертеров, их пропускной
> способности, long-handed/bulk/stack, компактных портов и area-aware
> размещения. Документ опирается на `docs/00-plan.md`, `docs/01-implementation-plan.md`
> и фактическое состояние кода/артефактов на 2026-12-09.

**Версия:** 1.0
**Статус:** план реализации (код не менялся)
**Область:** Factorio 2.1.x, Space Age, Nauvis, без quality/модулей/бобов.
**Связанные документы:** `docs/00-plan.md` (§5 блоки, §7 трассировка, §8 валидация),
`docs/01-implementation-plan.md` (W3, W4, W5, W8, W11, W12),
`docs/02-status.md` (v0.5–v0.8, текущие B0–B4).

---

## 1. Резюме, границы, ключевые решения

### 1.1. Резюме

Сейчас проект умеет **один тип инсертера на весь завод** (`tiers.inserter_max`),
не проверяет его пропускную способность и строит геометрию ячейки с запасом
2 тайла с каждой стороны. Этого достаточно для B0/B1, но:

- B0: **7 из 7** портов превышают базовый инсертер (0.84/с);
- B1: **20 из 86** портов превышают базовый, **1** — быстрый (2.4/с);
- B2: **20 из 133** портов превышают быстрый, максимум — **7.5/с**;
- long-handed в игре — **ровно 2 тайла** (`pickup=[0,-2]`, `insert=[0,2.2]`),
  а текущая геометрия рассчитана на distance 1, поэтому long-handed не нужен;
- компактные порты (margin 1, stub/шина в gap) дают оценку B1 **714 → 480**
  по площади блоков (−33%) и bbox **1705 → 1430–1550** (−9…−16%), B2 —
  item-блоки **878 → 554** (−37%), bbox **−6…−11%**.

План делает поддержку **полной**: все семейства инсертеров Nauvis
(basic, long-handed, fast, bulk/stack), выбор типа **на порт**, проверка
throughput/reach/lane, компактная геометрия, long-handed для дальней шины,
bulk/stack для высоких рейтов, fluid-only compact, area-aware placement/SA,
LP с fixed-charge/throughput, рендер, UI, миграция и бенчмарки.

### 1.2. Итоговые цифры плана

| Показатель | Значение |
|---|---|
| Workstream'ов | **8** (W0–W7) |
| Задач | **32** (`IT-01`…`IT-32`) |
| Feature-gates | **5** (`FI-0`…`FI-4`) |
| Волн/батчей | **9** (Wave 0…8) |
| Критический путь | **12 задач**, ≈ **36** условных пунктов (S=1, M=2, L=4) |
| Параллельных треков | 4–5 после Wave 2 |

### 1.3. Границы

**В scope (полная фича):**

- данные: `pickup_position`/`insert_position`, pickup/drop distance,
  `hand_size`, `bulk`, `stack_size`, `rotation_speed`, `items_per_s`, `reach`,
  `filter_count`, `rotatable`;
- конфиг: `tiers.inserter_types`, `tiers.inserter_priority`,
  `tiers.inserter_capacity_bonus`, `tiers.inserter_deny`, per-port overrides,
  `place.compact_ports`, `place.port_margin`, `place.bus_offset`,
  `place.allow_long_handed`, `place.allow_bulk`;
- выбор типа на каждый порт, несколько инсертеров на порт при нехватке
  throughput, lane/priority;
- геометрия: compact margin 1, stub/шина в gap, long-handed 2 тайла,
  bulk/stack 1×1, fluid-only compact;
- routing: компактные stub'ы в gap, резервирование коридоров, long-handed
  геометрия;
- validation: throughput, reach, lane, тип, количество, bulk/stack, gap;
- render: SVG/PNG/вьюер, data-атрибуты, tooltips;
- placement/SA: area-aware стоимость, порты/коридоры, детерминизм;
- LP: fixed-charge, throughput-совместимое число блоков, fluid-only compact,
  обратная связь LP↔layout;
- бенчмарки B0 legacy/B0c/B1c/B2c/B3/B4, миграция, DoD.

**Вне scope (сознательно):**

- quality, модули, бобы, beacon-эффекты;
- circuit network, фильтрующая логика инсертеров (`filter_count` только
  читается как статистика, фильтры не моделируются);
- анимация качания руки, точное время swing-цикла, inserter chains;
- боты, поезда, сундуки, direct insertion как отдельная фича (совместимость
  геометрии сохраняется, но новых шаблонов direct insertion нет);
- blueprint-экспорт;
- другие планеты, spoilage, Space Age-контент вне Nauvis;
- изменение модели энергии/ЛЭП, кроме передачи данных инсертеров;
- автоматический research stack-size: `capacity_bonus` задаётся конфигом.

### 1.4. Ключевые решения

| # | Решение | Значение | Почему |
|---|---|---|---|
| D1 | **Full, не MVP** | Поддерживаются все 4 семейства и все режимы; legacy — только слой совместимости, а не единственный путь. | Пользователь хочет сразу full; MVP-обходы (только fast) не решают B2 max 7.5/с. |
| D2 | **`inserter_max` совместим** | Если новых полей нет — `inserter_max` работает как раньше. Если есть `inserter_types` — список авторитетен, `inserter_max` игнорируется с deprecation-warning. | Не ломать старые YAML и B0–B4-конфиги. |
| D3 | **`inserter_model`** | `legacy` (по умолчанию при старых полях) или `types-v1` (при `inserter_types`/`compact_ports`/`inserter_priority`). | Чётко разделяет старое поведение и новую модель; B0 остаётся golden. |
| D4 | **Compact — opt-in** | `place.compact_ports: bool \| None`; `None` = legacy (margin 2, старые шины), `true` = margin 1 + stub/шина в gap. UI новых планов пишет `true`; CLI-старые конфиги — `None`. | B0 gap=1, compact невозможен; B1–B4 нельзя менять без пересборки golden. |
| D5 | **B0 legacy** | B0 остаётся в `inserter_model: legacy`: та же геометрия, margin 2, `inserter_max: inserter`, throughput-проверки выключены. B0c — отдельный full-конфиг. | Сохранить G5 `verify --strict` и golden; не выдавать ложный fail из-за 7 портов > 0.84/с. |
| D6 | **Throughput только в types-v1** | В legacy throughput/reach-проверки не добавляются; в types-v1 — жёсткие ошибки. | Обратная совместимость; полная модель включается явно. |
| D7 | **Long-handed = 2 тайла** | `pickup_distance=2`, `drop_distance=2`; геометрия ячейки +2 тайла; не «до 2». | В игре `pickup=[0,-2]`, `insert=[0,2.2]`; текущая distance 1 его не использует. |
| D8 | **Bulk/stack — 1×1** | Не увеличивают footprint; throughput = `items_per_s × capacity_bonus`; применяются на высоких рейтах, не на низких. | B2 max 7.5/с нельзя закрыть параллельными fast без роста площади. |
| D9 | **Fluid-only compact** | Компактная геометрия для жидкостных машин только если у них нет item-портов; pipe-порт остаётся на периметре. | Иначе pipe-порт и item-инсертер конфликтуют на одной стороне. |
| D10 | **LP fixed-charge — опция** | Continuous LP + fixed-charge эвристика по умолчанию; MILP по флагу `lp.milp=true`. | MILP на B4 может быть дорогим; нужен детерминированный fallback. |
| D11 | **Один SCHEMA_VERSION** | Новые поля — optional, `schema_version` остаётся `aitorio/1.0`; `meta.inserter_model` фиксирует режим. | Additive-изменения не ломают старые `layout.json`/`blocks.json`. |
| D12 | **Детерминизм** | Tie-break выбора типа: `priority` → `items_per_s` → имя; сортировка портов по `(side, role, item, y, x)`. | Одинаковый config+seed → одинаковый hash. |

---

## 2. Полный scope и что вне scope

### 2.1. Полный scope (что должно работать после фичи)

1. **Данные.** В `registry.json` у каждого инсертера есть:
   `pickup_position`, `insert_position`, `pickup_distance`, `drop_distance`,
   `hand_size`, `bulk`, `stack_size`, `rotation_speed`, `items_per_s`,
   `reach`, `filter_count`, `rotatable`, `energy`.
2. **Конфиг.** Можно задать список разрешённых типов, приоритет, бонус
   ёмкости, запреты, overrides на порт; можно включить compact и long-handed.
3. **Выбор.** Для каждого порта выбирается тип и количество инсертеров так,
   чтобы `Σ throughput ≥ port.flow`; при нехватке — параллельные инсертеры,
   затем splitting блока, затем ошибка.
4. **Геометрия.** Компактная ячейка margin 1; stub/шина в gap; long-handed
   занимает 2 тайла; bulk/stack — 1×1; fluid-only compact; row-шаблоны
   поддерживают все типы.
5. **Routing.** Компактные stub'ы достижимы в gap 1/2; шина не занимает
   площадь блока; long-handed не ломает pickup/drop; коридоры резервируются.
6. **Валидация.** Проверяются throughput, reach, pickup/drop distance, lane,
   допустимость типа, количество, bulk/stack, gap, fluid compact.
7. **Метрики.** `inserter_by_type`, `inserter_throughput`, `inserter_slack`,
   `blocks_by_template`, `area` и разбивка по типам.
8. **Рендер.** SVG/PNG/вьюер показывают тип, направление, pickup/drop,
   long-handed 2 тайла, bulk/stack; data-атрибуты для headless.
9. **Placement/SA.** Стоимость учитывает реальные port coordinates, compact
   footprint, bus offset, long-handed; compaction не ломает коридоры.
10. **LP.** Fixed-charge за блок/инсертер, throughput-совместимое число
    блоков, fluid-only compact, обратная связь LP↔layout.
11. **Бенчмарки.** B0 legacy остаётся golden; B1c/B2c проходят strict и
    целевые площади; B3/B4 не деградируют.
12. **Миграция.** Старые YAML, `blocks.json`, `layout.json`, `inserter_deny`
    читаются с defaults; есть `aitorio config migrate`.

### 2.2. Вне scope

- Точная симуляция swing/rotation timing; используется калибруемая модель
  `items_per_s × capacity_bonus`.
- Фильтры, circuit conditions, логистические сети.
- Автоматический research/technology-прогресс: `capacity_bonus` — вход.
- Quality и модули (они меняют speed/throughput — не моделируются).
- Blueprint-сериализация.
- Direct insertion, bots, trains, chests.
- Другие планеты и non-Nauvis прототипы.
- Полная 2→2 lane-логика splitter'ов (остаётся текущая схематичная).

---

## 3. Workstreams (W0–W7)

| WS | Название | Цель | Задачи |
|---|---|---|---|
| **W0** | Данные и модель | Прототипы инсертеров → нормализованные stats; схема `inserter_plan`; артефакт `inserter_stats.json` | IT-01…IT-04 |
| **W1** | Конфиг и UI | Новые поля, legacy-совместимость, plan API, вьюер | IT-05…IT-08 |
| **W2** | Геометрия и блоки | Compact margin 1, stub/шина в gap, long-handed, bulk/stack, fluid-only, выбор шаблона | IT-09…IT-13 |
| **W3** | Выбор и throughput | Модель пропускной способности, выбор типа на порт, параллельные инсертеры, lane/priority, `inserter_plan` | IT-14…IT-17 |
| **W4** | Routing/validation/render | Компактные stub'ы, проверки throughput/reach/lane, метрики, SVG/PNG, вьюер | IT-18…IT-22 |
| **W5** | Placement/SA | Area-aware стоимость, коридоры, compaction, area-бенчмарки | IT-23…IT-25 |
| **W6** | LP/fluid | Fixed-charge LP/MILP, fluid-only compact, LP↔layout | IT-26…IT-28 |
| **W7** | Бенчмарки/миграция/приёмка | B0 legacy, B1c/B2c, миграция, FI-gates, DoD | IT-29…IT-32 |

### 3.1. Потоки данных

```text
registry.json (inserter stats)
  └─► config.yaml (inserter_types, compact_ports, capacity_bonus)
        └─► plan.json (machines/rates)
              └─► blocks.json (block template, inserter_plan per port)
                    └─► placement.json (compact footprint, port coords)
                          └─► layout.json (entities, inserter_plan, nets)
                                ├─► validation.json (throughput/reach/lane)
                                ├─► metrics.json (inserter_by_type, slack)
                                ├─► inserter_stats.json (per-port report)
                                └─► render.svg/png + viewer
```

Ключевой новый контракт — **`inserter_plan`**: для каждого блока и порта
хранится `{port_id, role, item, flow, type, count, throughput, capacity_bonus,
lane, pickup_distance, drop_distance, margin}`. Он нужен одновременно
геометрии, routing, validation, render и UI; фиксируется в IT-17 рано.

---

## 4. DAG зависимостей, волны, критический путь

### 4.1. DAG задач

```mermaid
graph TD
  subgraph W0["W0 Данные и модель"]
    IT01["IT-01 stats прототипов"]
    IT02["IT-02 rates/throughput"]
    IT03["IT-03 схема inserter_plan"]
    IT04["IT-04 inserter_stats.json"]
  end
  subgraph W1["W1 Конфиг и UI"]
    IT05["IT-05 config schema"]
    IT06["IT-06 legacy compat"]
    IT07["IT-07 plan API"]
    IT08["IT-08 viewer UI"]
  end
  subgraph W2["W2 Геометрия и блоки"]
    IT09["IT-09 compact template"]
    IT10["IT-10 long-handed"]
    IT11["IT-11 bulk/stack"]
    IT12["IT-12 fluid compact"]
    IT13["IT-13 block builder"]
  end
  subgraph W3["W3 Выбор и throughput"]
    IT14["IT-14 throughput model"]
    IT15["IT-15 per-port select"]
    IT16["IT-16 lane/priority"]
    IT17["IT-17 inserter_plan"]
  end
  subgraph W4["W4 Routing/validation/render"]
    IT18["IT-18 compact routing"]
    IT19["IT-19 validation"]
    IT20["IT-20 metrics"]
    IT21["IT-21 render"]
    IT22["IT-22 viewer overlays"]
  end
  subgraph W5["W5 Placement/SA"]
    IT23["IT-23 area-aware cost"]
    IT24["IT-24 SA/compaction"]
    IT25["IT-25 area benchmarks"]
  end
  subgraph W6["W6 LP/fluid"]
    IT26["IT-26 fixed-charge LP"]
    IT27["IT-27 fluid compact sizing"]
    IT28["IT-28 LP↔layout"]
  end
  subgraph W7["W7 Bench/migration/acceptance"]
    IT29["IT-29 B0 legacy"]
    IT30["IT-30 B1c/B2c"]
    IT31["IT-31 migration"]
    IT32["IT-32 acceptance/DoD"]
  end

  IT01 --> IT02
  IT01 --> IT03
  IT02 --> IT04
  IT03 --> IT04
  IT03 --> IT05
  IT05 --> IT06
  IT05 --> IT07
  IT02 --> IT07
  IT07 --> IT08
  IT01 --> IT09
  IT05 --> IT09
  IT09 --> IT10
  IT09 --> IT11
  IT09 --> IT12
  IT10 --> IT13
  IT11 --> IT13
  IT12 --> IT13
  IT05 --> IT13
  IT01 --> IT14
  IT02 --> IT14
  IT05 --> IT14
  IT13 --> IT15
  IT14 --> IT15
  IT15 --> IT16
  IT15 --> IT17
  IT16 --> IT17
  IT03 --> IT17
  IT13 --> IT18
  IT17 --> IT18
  IT18 --> IT19
  IT17 --> IT19
  IT14 --> IT19
  IT19 --> IT20
  IT03 --> IT21
  IT17 --> IT21
  IT20 --> IT22
  IT21 --> IT22
  IT08 --> IT22
  IT13 --> IT23
  IT17 --> IT23
  IT23 --> IT24
  IT24 --> IT25
  IT18 --> IT25
  IT14 --> IT26
  IT17 --> IT26
  IT12 --> IT27
  IT14 --> IT27
  IT15 --> IT27
  IT27 --> IT26
  IT26 --> IT28
  IT24 --> IT28
  IT25 --> IT28
  IT03 --> IT29
  IT06 --> IT29
  IT19 --> IT29
  IT18 --> IT30
  IT19 --> IT30
  IT24 --> IT30
  IT25 --> IT30
  IT05 --> IT31
  IT06 --> IT31
  IT03 --> IT31
  IT29 --> IT32
  IT30 --> IT32
  IT31 --> IT32
  IT20 --> IT32
  IT22 --> IT32
  IT28 --> IT32
```

### 4.2. Волны/батчи

Волна — батч планирования, а не строгий топологический уровень. Внутри волны
часть задач последовательна; это указано в «Условие старта».

| Wave | Задачи | Условие старта | Gate | Что блокирует |
|---|---|---|---|---|
| **0** | IT-01 | Начало | — | Все stats |
| **1** | IT-02, IT-03 | IT-01 | — | Config, geometry, selection |
| **2** | IT-04, IT-05, IT-09 | IT-02/03; IT-05 до IT-09 | **FI-0** Data/model | Config/UI, geometry |
| **3** | IT-06, IT-07, IT-10, IT-11, IT-12, IT-14 | IT-05; IT-09 | — | Full config, geometry variants, throughput |
| **4** | IT-08, IT-13, IT-15, IT-21 | IT-06/07; IT-10/11/12; IT-14 | **FI-1** Config/UI | Selection, plan, render |
| **5** | IT-16, IT-17, IT-18, IT-23 | IT-13/15; IT-17 до IT-18 | **FI-2** Blocks/selection | Routing, placement |
| **6** | IT-19, IT-24, IT-26, IT-27 | IT-18/17; IT-23; IT-14/15; IT-27 до IT-26 | — | Validation, SA, LP |
| **7** | IT-20, IT-22, IT-25, IT-28, IT-29, IT-31 | IT-19; IT-24; IT-26; IT-06 | **FI-3** Routing/validation/render | Benchmarks, final |
| **8** | IT-30, IT-32 | IT-25/19/24; всё | **FI-4** Full acceptance | Закрытие фичи |

### 4.3. Параллельные треки

| Трек | Состав | Можно вести параллельно с | Условие старта |
|---|---|---|---|
| **A. Данные/модель** | IT-01…IT-04 | Config schema (IT-05) после IT-03 | после IT-01 |
| **B. Конфиг/UI** | IT-05…IT-08 | Геометрия (IT-09…IT-13) | после IT-03 |
| **C. Геометрия** | IT-09…IT-13 | Config, throughput model | после IT-05 |
| **D. Throughput/selection** | IT-14…IT-17 | Геометрия, render | после IT-02/05 |
| **E. Routing/validation/render** | IT-18…IT-22 | Placement, LP | после IT-17 |
| **F. Placement/SA** | IT-23…IT-25 | Routing (на моках `inserter_plan`), LP | после IT-13/17 |
| **G. LP/fluid** | IT-26…IT-28 | Placement, benchmarks | после IT-14/17 |
| **H. Bench/migration** | IT-29…IT-32 | — (в конце) | после FI-3 |

**Явно параллелится:** IT-02 и IT-03 после IT-01; IT-10/11/12 после IT-09;
IT-16 и IT-17 после IT-15; IT-19 и IT-24 после IT-18/23; IT-26 и IT-27 после
IT-14/15; IT-29 и IT-31 после IT-06/19.

**Явно НЕ параллелится:** IT-09 → IT-13; IT-13 → IT-15; IT-15 → IT-17;
IT-17 → IT-18; IT-18 → IT-19; IT-24 → IT-25; IT-25 → IT-30; IT-30 → IT-32.

### 4.4. Критический путь

```text
IT-01 → IT-03 → IT-05 → IT-09 → IT-10 → IT-13 → IT-15 → IT-17
      → IT-18 → IT-19 → IT-30 → IT-32
```

**Почему он:** данные → схема → конфиг → компактная геометрия → long-handed →
block builder → выбор типа → `inserter_plan` → компактный routing → проверки →
B1c/B2c → приёмка. Каждое звено потребляет артефакт предыдущего; обойти можно
только моком, но не принять.

**Длина:** 12 задач, суммарно **36** пунктов (S=1, M=2, L=4):
IT-01 M, IT-03 M, IT-05 M, IT-09 L, IT-10 M, IT-13 M, IT-15 L, IT-17 M,
IT-18 L, IT-19 L, IT-30 L, IT-32 L.

**Равные соседи:** ветка `IT-14 → IT-26 → IT-28 → IT-32` короче (≈16);
ветка `IT-13 → IT-23 → IT-24 → IT-30` (≈20). Они не удлиняют путь, но
блокируют приёмку LP/placement.

### 4.5. Жёсткие блокировки

| Ждущая работа | Ждёт | Почему нельзя обойти |
|---|---|---|
| IT-02 | IT-01 | Без `pickup/drop distance` и `items_per_s` нечего считать. |
| IT-03 | IT-01 | Схема `inserter_plan` зависит от набора полей stats. |
| IT-05 | IT-03 | Конфиг валидирует поля, которых ещё нет в модели. |
| IT-09 | IT-05, IT-01 | Геометрия compact зависит от `port_margin`, `bus_offset`, `long_handed`. |
| IT-13 | IT-09/10/11/12 | Нельзя выбрать шаблон, которого нет. |
| IT-15 | IT-13, IT-14 | Выбор типа работает по реальным портам и throughput. |
| IT-17 | IT-15/16 | `inserter_plan` — результат выбора и lane. |
| IT-18 | IT-13, IT-17 | Routing видит stub'ы и типы только из `inserter_plan`. |
| IT-19 | IT-18, IT-17, IT-14 | Проверять нечего до компактного routing и плана. |
| IT-23 | IT-13, IT-17 | Стоимость placement использует footprint и port coords. |
| IT-24 | IT-23 | SA/compaction не могут упаковать без новой стоимости. |
| IT-26 | IT-14, IT-17, IT-27 | Fixed-charge требует throughput и block sizing. |
| IT-30 | IT-18/19/24/25 | B1c/B2c принимаются только на полном layout. |
| IT-32 | всё | Финальная приёмка. |

---

## 5. Полная таблица задач

> Сложность: S ≈ 0.5–1 день, M ≈ 1–2 дня, L ≈ 3–5 дней (assumption: один
> разработчик; шкала относительная). «Зависит от» — только блокирующие.

### W0 — Данные и модель

| ID | WS | Задача | Зависит от | Слож. | Deliverable | Критерий приёмки |
|---|---|---|---|---|---|---|
| IT-01 | W0 | Полные stats инсертеров из dump | DAT-05, FND-02 | M | `InserterTier` + `pickup_position`, `insert_position`, `pickup_distance`, `drop_distance`, `hand_size`, `bulk`, `stack_size`, `filter_count`, `rotatable`; `data build` заполняет | fixture dump: long-handed `pickup_distance=2`, `drop_distance=2`; basic/fast/bulk/stack присутствуют; round-trip registry |
| IT-02 | W0 | Rates и эталонная таблица throughput | IT-01, DAT-05 | M | `inserter_rates.py`: `items_per_s`, `capacity_bonus`, `effective_throughput(type, bonus)`, `belt/machine rate`; `inserter_stats.json` | таблица basic 0.84, fast 2.4, long-handed 0.84, bulk/stack ≥4×; unit-тесты; B0/B1/B2 counts совпадают с XX1 |
| IT-03 | W0 | Схема `inserter_plan` и optional-поля | IT-01, FND-02 | M | `InserterPlanEntry`, `BlockInstance.inserter_plan`, `Entity` поля `inserter_type`, `throughput`, `pickup_distance`, `drop_distance`, `hand_size`, `capacity_bonus`; defaults | round-trip старых `blocks.json`/`layout.json` без новых полей; новые поля optional; `SCHEMA_VERSION` не ломается |
| IT-04 | W0 | Артефакт `inserter_stats.json` | IT-02, IT-03 | S | per-port отчёт + summary по типам; `aitorio data check --require-inserter-stats` | файл детерминирован; 0 missing stats; gate FI-0 |

### W1 — Конфиг и UI

| ID | WS | Задача | Зависит от | Слож. | Deliverable | Критерий приёмки |
|---|---|---|---|---|---|---|
| IT-05 | W1 | Config schema | IT-03 | M | `TierConfig.inserter_types`, `inserter_priority`, `inserter_capacity_bonus: float \| dict[str,float]`, `inserter_deny`; `PlaceConfig.compact_ports`, `port_margin`, `bus_offset`, `allow_long_handed`, `allow_bulk`; `inserter_overrides: dict[str,str]` (`block_id:port_id` или `recipe:port`); `inserter_model`; CLI `aitorio config check`; feature-fixture `configs/F1.yaml` | pydantic-валидация; неизвестный тип → ошибка с полем; defaults сохраняют старые конфиги; `F1` парсится; `config check` exit 0/2 |
| IT-06 | W1 | Legacy-совместимость и inference | IT-05 | S | `resolve_inserter_model(cfg)`: `legacy`/`types-v1`; `inserter_max` shorthand; `inserter_deny` фильтрует; deprecation-warning | старый B0 парсится в legacy; `inserter_max + inserter_types` → types-v1 + warning; deny всех → понятная ошибка |
| IT-07 | W1 | Plan API | IT-05/06, IT-02 | M | `/api/plan/options` отдаёт типы + stats + defaults; `/api/plan/build` принимает новые поля и пишет YAML | API-тесты: options содержат 4 типа; build с `inserter_types`/`compact_ports`; bad payload → 400 |
| IT-08 | W1 | Viewer UI | IT-07 | M | Мультивыбор типов, приоритет, compact-toggle, long-handed/bulk-toggle, per-recipe override, tooltips; `app.js` + i18n | headless: выбрать/сохранить типы, compact; DOM/API state совпадает; нет console errors |

### W2 — Геометрия и блоки

| ID | WS | Задача | Зависит от | Слож. | Deliverable | Критерий приёмки |
|---|---|---|---|---|---|---|
| IT-09 | W2 | Compact single template | IT-01, IT-05 | L | `make_template(..., compact=True)`: `port_margin=1`, stub/шина в gap, порт на bbox; `bus_offset=1` | ширина/высота `W+2/H+2`; порт на границе; stub вне bbox; 0 внутренних перекрытий; старый margin 2 не меняется |
| IT-10 | W2 | Long-handed геометрия | IT-09, IT-01 | M | Ветка `pickup_distance=2/drop_distance=2`: ячейка +2, рука через 2 тайла, `bus_offset=2` | long-handed занимает ровно 2 тайла; basic/fast не используют; тест на 4 стороны |
| IT-11 | W2 | Bulk/stack шаблоны | IT-09, IT-01 | M | 1×1 инсертер, `hand_size>1`, badge; row-шаблон поддерживает bulk/stack; нет параллельных fast при достаточном bulk | footprint не растёт; throughput ≥ flow; low-rate не выбирает bulk (info) |
| IT-12 | W2 | Fluid-only compact | IT-09, IT-03 | M | Компактный fluid-шаблон: pipe-порт на периметре, нет item-портов; row-группировка только fluid-only | pipe-порт не конфликтует с inserter; fluid machine с item-портами → legacy fallback; тест B2 |
| IT-13 | W2 | Block builder и выбор шаблона | IT-09/10/11/12, IT-05 | M | `build_blocks` выбирает template по `(model, compact, inserter types, fluid, lane)`; cache key включает config; stable block IDs; CLI `aitorio blocks build <config> -o <dir>` | B0 blocks не изменились в legacy; F1/B1c row'ы компактны; `template` уникален; тест на все ветки |

### W3 — Выбор и throughput

| ID | WS | Задача | Зависит от | Слож. | Deliverable | Критерий приёмки |
|---|---|---|---|---|---|---|
| IT-14 | W3 | Throughput-модель | IT-01/02/05 | M | `effective_throughput(type, capacity_bonus)`, `required_count(flow, type)`, `port_capacity(entries)`; округление вверх | basic 0.84, fast 2.4, bulk/stack ≥4×; `required_count` для 7.5/с ≥ 4 fast или 1 bulk; unit-тесты |
| IT-15 | W3 | Выбор типа на порт | IT-13, IT-14 | L | `select_inserter(port, allowed, priority, overrides)`: тип + count; tie-break; `inserter_plan` | каждый порт `Σ throughput ≥ flow`; B1 20/86 > basic, 1 > fast; B2 20/133 > fast; 0 infeasible на B1c/B2c |
| IT-16 | W3 | Lane/priority | IT-15 | M | Назначение near/far lane, `lane` в `inserter_plan`; long-handed для far при `bus_offset=2`; запрет двух инсертеров на тайл | для 1:1 поток раскладывается по 2 дорожкам; long-handed только far; 0 конфликтов тайлов |
| IT-17 | W3 | `inserter_plan` контракт | IT-15/16, IT-03 | M | Сериализация в `blocks.json`/`layout.json`; `meta.inserter_model`; cross-stage hash | round-trip; block ports ↔ plan entries 1:1; missing entry → ошибка; hash стабилен |

### W4 — Routing/validation/render

| ID | WS | Задача | Зависит от | Слож. | Deliverable | Критерий приёмки |
|---|---|---|---|---|---|---|
| IT-18 | W4 | Компактный stub/bus routing | IT-13, IT-17 | L | Stub в gap, `bus_offset`, резервирование коридоров, long-handed pickup/drop, gap 1/2 | B1c с gap 1/2: stub'ы достижимы; 0 `belt_unreachable` на B1c; B0 legacy без изменений |
| IT-19 | W4 | Валидация | IT-18/17/14 | L | Коды `inserter_throughput`, `inserter_reach`, `inserter_pickup_distance`, `inserter_drop_distance`, `inserter_lane`, `inserter_type_not_allowed`, `inserter_count`, `inserter_bulk_low_rate`, `gap_too_small_for_bus`, `inserter_plan_mismatch` | B1c/B2c: 0 throughput/reach/lane; искусственный перегруз → error; long-handed 1 тайл → error |
| IT-20 | W4 | Метрики и `inserter_stats.json` | IT-19 | M | `inserter_by_type`, `inserter_throughput`, `inserter_slack`, `blocks_by_template`, `inserter_count`; totals | метрики совпадают с ручным пересчётом; B1c/B2c отчёт непустой; детерминизм |
| IT-21 | W4 | SVG/PNG render | IT-03, IT-17 | M | `data-inserter-type`, `data-pickup-distance`, `data-drop-distance`, `data-hand-size`, `data-throughput`, `data-capacity-bonus`; long-handed 2-tile arm; bulk badge | SVG парсится; атрибуты на 100% инсертеров; PNG pixel-smoke; B0/B1c без артефактов |
| IT-22 | W4 | Viewer overlays/headless | IT-20/21, IT-08 | M | Tooltip: тип, throughput, slack, reach, lane; слой/фильтр по типу; DOM data-атрибуты | headless: counts совпадают с layout; фильтр по типу работает; нет console errors |

### W5 — Placement/SA

| ID | WS | Задача | Зависит от | Слож. | Deliverable | Критерий приёмки |
|---|---|---|---|---|---|---|
| IT-23 | W5 | Area-aware cost | IT-13, IT-17 | M | `build_context` учитывает compact footprint, `bus_offset`, port coords, `inserter_plan`; стоимость `area + λ·HPWL + inserter_penalty` | стоимость детерминирована; unit-тест на компоненты; compact-блоки не перекрываются |
| IT-24 | W5 | SA/compaction | IT-23 | L | SA-мутации с compact footprint; compaction сохраняет портовые коридоры; fixed seed | 100 прогонов без перекрытий; B1c/B2c area улучшается ≥10% vs legacy; seed → одинаковый hash |
| IT-25 | W5 | Area-бенчмарки | IT-24, IT-18 | M | B1c/B2c прогоны, отчёт area/transport; regression-порог | B1c ≤1550 (stretch ≤1430); B2c ≤5200 (stretch ≤5000); нет роста transport >5% без объяснения |

### W6 — LP/fluid

| ID | WS | Задача | Зависит от | Слож. | Deliverable | Критерий приёмки |
|---|---|---|---|---|---|---|
| IT-26 | W6 | Fixed-charge LP/MILP | IT-14/17, IT-27 | L | `lp.fixed_charge`, `lp.milp`, переменные `n_blocks`/`y_b`, стоимость блока/инсертера; fallback heuristic | continuous решает B0–B2; MILP по флагу; фиксированная стоимость уменьшает число блоков без нарушения throughput |
| IT-27 | W6 | Fluid compact + block sizing | IT-12/14/15 | M | `max_rate_per_block` с учётом типа/количества инсертеров и pipe-портов; fluid-only compact | B2 fluid-блоки не теряют pipe-порты; блок не превышает throughput; infeasible → warning/error с причиной |
| IT-28 | W6 | LP↔layout feedback | IT-26/24/25 | M | Итерация: layout metrics → число блоков/тип → пересчёт LP; лимит итераций | 2 итерации не ухудшают `J`; плато фиксируется; детерминизм |

### W7 — Бенчмарки/миграция/приёмка

| ID | WS | Задача | Зависит от | Слож. | Deliverable | Критерий приёмки |
|---|---|---|---|---|---|---|
| IT-29 | W7 | B0 legacy/golden | IT-03/06/19 | M | `B0.yaml` legacy + `B0c.yaml` full; golden `B0.layout.json`/hash | B0 legacy: area 220 (±4), 0 errors/0 warnings, старый YAML работает; B0c: 0 throughput/reach |
| IT-30 | W7 | B1c/B2c presets | IT-18/19/24/25 | L | `configs/B1c.yaml`, `configs/B2c.yaml`; прогоны, metrics, SVG | B1c: area ≤1550, 0 errors, throughput/reach 0; B2c: area ≤5200, 0 throughput/reach, belt errors ≤ baseline |
| IT-31 | W7 | Миграция/совместимость | IT-05/06/03 | M | `aitorio config migrate`; docs; старые `blocks.json`/`layout.json` читаются | старый YAML → legacy; migrate → types-v1; round-trip; старый `blocks.json` без `inserter_plan` валиден |
| IT-32 | W7 | Приёмка/DoD | всё | L | FI-0…FI-4, acceptance suite, docs, review bundle | все gates зелёные; G0–G7 не сломаны; DoD выполнен |

---

## 6. Подробные карточки задач

> Формат: цель → шаги → файлы → результат → тесты → риски.

### W0 — Данные и модель

#### IT-01 · Полные stats инсертеров · M
**Цель.** Иметь в registry всё, что нужно для выбора типа и геометрии.
**Шаги.** 1) В `_parse_logistics` читать `pickup_position`, `insert_position`,
`rotation_speed`, `filter_count`, `rotatable`. 2) Вычислить
`pickup_distance = round(abs(pickup_position[1]))`, `drop_distance =
round(abs(insert_position[1]))` (важно: `insert_position=[0,2.2]` → 2, не 3).
3) Читать `stack_size`/`bulk`, `hand_size`
(если есть; иначе 1). 4) Для long-handed зафиксировать 2/2. 5) Добавить
fixture-тесты на реальном dump и `dump-min.json`.
**Файлы.** `src/aitorio/data.py`, `src/aitorio/model.py`,
`tests/data/test_inserter_stats.py`.
**Результат.** `InserterTier` с полными полями; registry пересобран.
**Тесты.** `pytest tests/data/test_inserter_stats.py -q`; long-handed 2/2;
basic 0.84; fast 2.4.
**Риски.** В 2.1 поля `bulk/stack_size` могут называться иначе — сверить с
дампом, хранить оба варианта с default.

#### IT-02 · Rates и эталонная таблица · M
**Цель.** Единая модель «сколько предметов/с даёт инсертер и сколько требует
порт».
**Шаги.** 1) `effective_throughput(type, capacity_bonus)`; 2) `required_count`;
3) `port_capacity(entries)`; 4) таблица `inserter_stats.json` с B0/B1/B2
counts; 5) unit-тесты на округление.
**Файлы.** `src/aitorio/inserter_rates.py` (новый), `src/aitorio/model.py`,
`tests/test_inserter_throughput.py`.
**Результат.** Функции + отчёт.
**Тесты.** 7.5/с → 4 fast или 1 bulk; 0.84 → 1 basic; 2.4 → 1 fast.
**Риски.** `rotation_speed × 60` — верхняя оценка; калибровать
`capacity_bonus`, не менять базу без данных.

#### IT-03 · Схема `inserter_plan` · M
**Цель.** Зафиксировать контракт между блоками, routing, validation и render.
**Шаги.** 1) `InserterPlanEntry` (см. §3.1). 2) Optional-поля в `BlockInstance`
и `Entity`. 3) `meta.inserter_model`. 4) Round-trip старых артефактов.
**Файлы.** `src/aitorio/model.py`, `tests/test_model.py`.
**Результат.** Схема + defaults.
**Тесты.** Старый `blocks.json` без полей валиден; новый round-trip; JSON
schema стабильна.
**Риски.** Не сделать поля обязательными — иначе старые артефакты падают.

#### IT-04 · `inserter_stats.json` · S
**Цель.** Машиночитаемый отчёт для гейтов и UI.
**Шаги.** 1) Собрать per-port entries + summary. 2) Писать в `out/<run>/`.
3) `data check --require-inserter-stats`.
**Файлы.** `src/aitorio/pipeline.py`, `src/aitorio/cli.py`,
`tests/data/test_inserter_stats.py`.
**Результат.** Артефакт.
**Тесты.** Файл непустой; counts = layout; детерминизм.
**Риски.** Дублирование метрик — сделать `inserter_stats.json` источником
per-port, `metrics.json` — агрегатом.

### W1 — Конфиг и UI

#### IT-05 · Config schema · M
**Цель.** Все новые ручки — в типизированном конфиге.
**Шаги.** 1) Добавить поля в `TierConfig`/`PlaceConfig`. 2) Валидация:
типы существуют, `priority` — подмножество, `bus_offset ∈ {1,2}`,
`port_margin ≥ 1`. 3) `inserter_overrides: dict[port_id,type]`.
**Файлы.** `src/aitorio/config.py`, `tests/config/test_config_inserter.py`.
**Результат.** Схема + ошибки.
**Тесты.** Валидный YAML; неизвестный тип; `bus_offset=3`; override.
**Риски.** Слишком много полей — сгруппировать в `InserterConfig`.

#### IT-06 · Legacy-совместимость · S
**Цель.** Старые YAML не ломаются.
**Шаги.** 1) Inference `inserter_model`. 2) `inserter_max` → `[type]`.
3) `inserter_deny` фильтрует. 4) Warning при конфликте.
**Файлы.** `src/aitorio/config.py`, `tests/config/test_config_inserter.py`.
**Результат.** Функция resolve.
**Тесты.** B0 legacy; B0 + `inserter_types`; deny всех → error.
**Риски.** `inserter_deny` раньше не работал — теперь меняет поведение;
задокументировать.

#### IT-07 · Plan API · M
**Цель.** UI может выбрать типы и compact.
**Шаги.** 1) Options: `inserters` со stats, defaults. 2) Build: принимать
`inserter_types`, `inserter_priority`, `capacity_bonus`, `compact_ports`.
3) Валидация payload. 4) Писать YAML.
**Файлы.** `src/aitorio/plan_api.py`, `tests/web/test_plan_api.py`.
**Результат.** API.
**Тесты.** options/build/bad payload; config round-trip.
**Риски.** Дублирование валидации — использовать `Config`.

#### IT-08 · Viewer UI · M
**Цель.** Пользователь управляет фичей без YAML.
**Шаги.** 1) Мультивыбор типов. 2) Compact/long-handed/bulk toggle.
3) Per-recipe override. 4) Tooltips. 5) i18n.
**Файлы.** `src/aitorio/web/static/app.js`, `src/aitorio/i18n.py`,
`tests/web/test_headless.py`.
**Результат.** UI.
**Тесты.** Headless: выбор сохраняется; DOM/API; нет console errors.
**Риски.** Сложный UI — начать с типов/compact, overrides — advanced.

### W2 — Геометрия и блоки

#### IT-09 · Compact single template · L
**Цель.** Уменьшить блок на 2 тайла с каждой стороны.
**Шаги.** 1) `margin=1`: машина в `(1,1)`, ширина `W+2`. 2) Инсертер на
`0`, stub/шина в gap. 3) Порт на bbox. 4) `bus_offset`. 5) Сохранить legacy
`margin=2`.
**Файлы.** `src/aitorio/blocks.py`, `tests/blocks/test_compact_geometry.py`.
**Результат.** Compact template.
**Тесты.** Габарит `W+2/H+2`; порт на границе; stub вне bbox; 0 overlap.
**Риски.** Порт на bbox, а stub в gap — не перепутать координаты; тест на 4
стороны.

#### IT-10 · Long-handed · M
**Цель.** Дальняя шина через 2 тайла.
**Шаги.** 1) Ветка `pickup_distance=2/drop_distance=2`. 2) Ячейка +2.
3) `bus_offset=2`. 4) Валидация ровно 2.
**Файлы.** `src/aitorio/blocks.py`, `tests/blocks/test_long_handed.py`.
**Результат.** Long-handed шаблон.
**Тесты.** 4 стороны; ровно 2 тайла; basic не использует.
**Риски.** `insert_position=2.2` — округлять до 2, не 3; зафиксировать в
комментарии/тесте.

#### IT-11 · Bulk/stack · M
**Цель.** Высокие рейты без роста площади.
**Шаги.** 1) 1×1, `hand_size>1`. 2) Badge/extra. 3) Row-шаблон. 4) Low-rate
guard.
**Файлы.** `src/aitorio/blocks.py`, `tests/blocks/test_bulk_stack.py`.
**Результат.** Bulk-шаблон.
**Тесты.** Footprint 1×1; throughput; low-rate info.
**Риски.** Bulk на низком рейте — лишняя стоимость; выбирать по flow.

#### IT-12 · Fluid-only compact · M
**Цель.** Компактные жидкостные машины.
**Шаги.** 1) Fluid-only шаблон, pipe на периметре. 2) Нет item-портов.
3) Fallback для смешанных.
**Файлы.** `src/aitorio/blocks.py`, `tests/blocks/test_fluid_compact.py`.
**Результат.** Шаблон.
**Тесты.** B2 pipe-порты; нет конфликтов; mixed → legacy.
**Риски.** Pipe-порт на bbox, но труба в gap — согласовать с routing.

#### IT-13 · Block builder · M
**Цель.** Один детерминированный выбор шаблона.
**Шаги.** 1) Ключ `(model, compact, types, fluid, lane, count)`. 2) Ветки:
legacy/compact/long/bulk/fluid. 3) Stable IDs. 4) Cache.
**Файлы.** `src/aitorio/blocks.py`, `tests/blocks/test_blocks.py`.
**Результат.** Builder.
**Тесты.** B0 legacy не изменился; B1c compact; все ветки.
**Риски.** Cache key забывает поле — тест на переключение config.

### W3 — Выбор и throughput

#### IT-14 · Throughput-модель · M
**Цель.** Математика выбора.
**Шаги.** 1) `effective_throughput`. 2) `required_count`. 3) `port_capacity`.
4) Округление.
**Файлы.** `src/aitorio/inserter_rates.py`, `tests/test_inserter_throughput.py`.
**Результат.** Функции.
**Тесты.** B0/B1/B2 counts.
**Риски.** Float-погрешность — `ceil(x - 1e-9)`.

#### IT-15 · Per-port selection · L
**Цель.** Каждый порт обслужен.
**Шаги.** 1) Allowed/priority/overrides. 2) Выбрать тип с min cost, затем count.
3) Если суммарно мало — параллельные. 4) Если всё равно мало — split block.
5) Tie-break.
**Файлы.** `src/aitorio/inserter_select.py` (новый), `src/aitorio/blocks.py`.
**Результат.** `inserter_plan`.
**Тесты.** B1 20/86; B2 20/133; 0 infeasible.
**Риски.** Параллельные инсертеры могут не поместиться — сначала count по
свободным тайлам, потом split.

#### IT-16 · Lane/priority · M
**Цель.** Корректно раскладывать поток по дорожкам.
**Шаги.** 1) near/far по стороне. 2) `lane` в plan. 3) Long-handed для far.
4) Запрет конфликтов.
**Файлы.** `src/aitorio/blocks.py`, `tests/test_lane_assignment.py`.
**Результат.** Lane-правила.
**Тесты.** 1:1 на 2 дорожки; 4 стороны.
**Риски.** Направление/сторона легко перепутать — таблица в тесте.

#### IT-17 · `inserter_plan` · M
**Цель.** Зафиксировать контракт.
**Шаги.** 1) Заполнять из block builder. 2) Писать в `blocks.json`/`layout.json`.
3) Cross-stage сверка.
**Файлы.** `src/aitorio/blocks.py`, `src/aitorio/pipeline.py`,
`tests/test_inserter_plan.py`.
**Результат.** Артефакт.
**Тесты.** 1:1 порт↔entry; missing → error; hash.
**Риски.** Дублирование port info — один источник, остальные ссылаются.

### W4 — Routing/validation/render

#### IT-18 · Compact routing · L
**Цель.** Stub'ы в gap достижимы.
**Шаги.** 1) Router видит stub/bus. 2) Резерв коридоров. 3) Long-handed
pickup/drop. 4) Gap 1/2. 5) Fallback.
**Файлы.** `src/aitorio/routing.py`, `tests/test_compact_routing.py`.
**Результат.** Routing.
**Тесты.** B1c gap 1/2; 0 unreachable; B0 legacy.
**Риски.** Gap 1 может быть слишком узким — `bus_offset` и reserved corridor;
не маскировать ошибку.

#### IT-19 · Validation · L
**Цель.** Ловить все новые ошибки.
**Шаги.** 1) Throughput. 2) Reach/pickup/drop. 3) Lane. 4) Type/count.
5) Bulk low-rate info. 6) Gap/fluid.
**Файлы.** `src/aitorio/validate.py`, `tests/validate/test_inserter_validation.py`.
**Результат.** Коды.
**Тесты.** Искусственный перегруз; long-handed 1 тайл; lane conflict.
**Риски.** Слишком строго — info для эстетики, error только для физики.

#### IT-20 · Metrics · M
**Цель.** Показать эффект.
**Шаги.** 1) `inserter_by_type`. 2) `throughput/slack`. 3) `blocks_by_template`.
4) `inserter_stats.json`.
**Файлы.** `src/aitorio/validate.py`, `src/aitorio/model.py`.
**Результат.** Метрики.
**Тесты.** Ручной пересчёт; детерминизм.
**Риски.** Не раздувать `metrics.json` — per-port в отдельный файл.

#### IT-21 · Render · M
**Цель.** Видно тип и геометрию.
**Шаги.** 1) SVG data-атрибуты. 2) PNG long-handed 2-tile arm. 3) Bulk badge.
4) Fallback.
**Файлы.** `src/aitorio/render.py`, `tests/render/test_inserter_render.py`.
**Результат.** Render.
**Тесты.** SVG парсится; атрибуты; pixel-smoke.
**Риски.** PNG-координаты long-handed — тест на 4 стороны.

#### IT-22 · Viewer overlays · M
**Цель.** Интерактивная инспекция.
**Шаги.** 1) Tooltip. 2) Фильтр по типу. 3) DOM data. 4) Headless.
**Файлы.** `src/aitorio/web/static/app.js`, `tests/web/test_headless.py`.
**Результат.** UI.
**Тесты.** Counts; filter; console.
**Риски.** Производительность на B4 — фильтр на canvas, не DOM.

### W5 — Placement/SA

#### IT-23 · Area-aware cost · M
**Цель.** SA видит компактную геометрию.
**Шаги.** 1) `build_context` с compact dims. 2) Port coords из plan.
3) `inserter_penalty`. 4) `bus_offset` в gap.
**Файлы.** `src/aitorio/placement.py`, `tests/placement/test_area_cost.py`.
**Результат.** Cost.
**Тесты.** Компоненты; детерминизм.
**Риски.** HPWL может «любить» старую геометрию — калибровать λ.

#### IT-24 · SA/compaction · L
**Цель.** Упаковать без перекрытий.
**Шаги.** 1) Мутации с compact. 2) Compaction с коридорами. 3) Seed.
**Файлы.** `src/aitorio/placement.py`, `tests/placement/test_sequence_pair.py`.
**Результат.** SA.
**Тесты.** 100 прогонов; area; hash.
**Риски.** Compaction ломает порты — двигать блок целиком, порты relative.

#### IT-25 · Area benchmarks · M
**Цель.** Доказать выигрыш.
**Шаги.** 1) B1c/B2c. 2) Отчёт. 3) Regression.
**Файлы.** `scripts/bench_inserter.sh`, `tests/benchmarks/test_area.py`.
**Результат.** Числа.
**Тесты.** B1c ≤1550; B2c ≤5200.
**Риски.** Цели из XX1 — оценка; зафиксировать must/stretch.

### W6 — LP/fluid

#### IT-26 · Fixed-charge LP · L
**Цель.** Учитывать стоимость блока/инсертера.
**Шаги.** 1) `fixed_charge`. 2) `n_blocks`/`y_b`. 3) MILP flag. 4) Heuristic.
**Файлы.** `src/aitorio/lp.py`, `tests/lp/test_fixed_charge.py`.
**Результат.** LP.
**Тесты.** B0–B2; MILP; уменьшение блоков.
**Риски.** MILP дорогой — лимит и fallback.

#### IT-27 · Fluid compact sizing · M
**Цель.** Блок не превышает throughput.
**Шаги.** 1) `max_rate_per_block`. 2) Pipe-порты. 3) Fluid-only.
**Файлы.** `src/aitorio/blocks.py`, `src/aitorio/lp.py`.
**Результат.** Sizing.
**Тесты.** B2; infeasible warning.
**Риски.** Pipe-порт на периметре ограничивает группировку.

#### IT-28 · LP↔layout · M
**Цель.** Обратная связь.
**Шаги.** 1) Metrics → blocks/type. 2) Итерации. 3) Плато.
**Файлы.** `src/aitorio/pipeline.py`, `src/aitorio/placement.py`.
**Результат.** Feedback.
**Тесты.** 2 итерации; `J`; детерминизм.
**Риски.** Осцилляция — лимит и best-tracking.

### W7 — Бенчмарки/миграция/приёмка

#### IT-29 · B0 legacy · M
**Цель.** Не сломать базу.
**Шаги.** 1) `B0.yaml` legacy. 2) `B0c.yaml`. 3) Golden. 4) Hash.
**Файлы.** `configs/B0.yaml`, `configs/B0c.yaml`, `tests/acceptance/test_inserter_types.py`.
**Результат.** Golden.
**Тесты.** Area 220 ±4; 0/0; B0c 0 throughput.
**Риски.** Обновление golden — только один раз, с записью причины.

#### IT-30 · B1c/B2c · L
**Цель.** Полные компактные бенчмарки.
**Шаги.** 1) Configs. 2) Build/verify. 3) Metrics/SVG.
**Файлы.** `configs/B1c.yaml`, `configs/B2c.yaml`, `tests/benchmarks/`.
**Результат.** Прогоны.
**Тесты.** B1c ≤1550; B2c ≤5200; throughput/reach 0.
**Риски.** B2 belt errors — не увеличить; если compact ухудшает, откатить
`bus_offset`.

#### IT-31 · Migration · M
**Цель.** Плавный переход.
**Шаги.** 1) `config migrate`. 2) Docs. 3) Old artifacts.
**Файлы.** `src/aitorio/cli.py`, `docs/03-inserter-types-plan.md` (этот файл).
**Результат.** Tool.
**Тесты.** Old → legacy; migrate → types-v1; round-trip.
**Риски.** Миграция меняет поведение `inserter_deny` — предупреждать.

#### IT-32 · Acceptance/DoD · L
**Цель.** Закрыть фичу.
**Шаги.** 1) FI-0…FI-4. 2) G0–G7. 3) Docs. 4) Bundle.
**Файлы.** `scripts/verify.sh`, `src/aitorio/gates.py`, `tests/acceptance/`.
**Результат.** Gates.
**Тесты.** Все зелёные.
**Риски.** Новые gates не должны дублировать G0–G7 — только расширять.

---

## 7. Маппинг на фазы P0–P4

| Фаза | Что входит | Задачи | Результат |
|---|---|---|---|
| **P0 — данные/модель** | Stats, rates, схема, config schema, legacy inference | IT-01…IT-06 | registry со stats, `inserter_plan` схема, старые YAML работают |
| **P1 — конфиг/UI + блоки/выбор** | Plan API, viewer, compact/long/bulk/fluid, выбор типа, lane, `inserter_plan` | IT-07…IT-17, IT-21 | полный `blocks.json` с типами и планом |
| **P2 — placement/SA** | Area-aware cost, SA/compaction, area-бенчмарки | IT-23…IT-25 | компактная упаковка, B1c/B2c-оценки |
| **P3 — routing/validation/render** | Compact routing, проверки, метрики, SVG/PNG, вьюер | IT-18…IT-22 | `layout.json` с 0 throughput/reach, отчёт, рендер |
| **P4 — LP/fluid/бенчмарки/миграция** | Fixed-charge, fluid sizing, feedback, B0/B1c/B2c, migration, DoD | IT-26…IT-32 | полная приёмка, Gates, DoD |

> Порядок фаз не означает, что P2 ждёт P3: placement и routing можно вести
> параллельно после IT-17 на моках `inserter_plan`. Критический путь идёт
> через P1 → P3 (routing), а P2/P4 — параллельные ветки.

---

## 8. Quality gates: G0–G7 + FI-0…FI-4

### 8.1. Принципы

- FI-гейты — **не задачи**, а контрольные точки фичи; они не входят в 32.
- Один гейт — одна команда/цепочка, один exit code, `out/gates/FI<N>.json`.
- Гейт без `checks`/`hashes` невалиден.
- Старые G0–G7 остаются зелёными; FI-гейты **дополняют** их, не заменяют.
- Legacy B0/B1 не должны требовать новых полей.

### 8.2. Таблица FI-гейтов

| Gate | Когда | Команда | Артефакты | Pass criteria | Блокирует |
|---|---|---|---|---|---|
| **FI-0** Data/model | После Wave 2 (IT-01…05) | `uv run pytest tests/data/test_inserter_stats.py tests/test_model.py -q && uv run aitorio data check --registry out/registry.json --require-inserter-stats` | `registry.json`, `inserter_stats.json`, `out/gates/FI0.json` | exit 0; long-handed 2/2; basic/fast/bulk/stack есть; старый `blocks.json` читается; 0 missing stats | IT-09, IT-14 |
| **FI-1** Config/UI | После Wave 4 (IT-06…08, IT-13, IT-15) | `uv run pytest tests/config tests/web/test_plan_api.py -q && uv run aitorio config check configs/F1.yaml && uv run python scripts/check_config_roundtrip.py` | `out/gates/FI1.json`, `config.roundtrip.yaml` | exit 0; B0 legacy; `inserter_types`/`compact_ports` round-trip; API options 4 типа | IT-16, IT-17 |
| **FI-2** Blocks/selection | После Wave 5 (IT-16…18, IT-23) | `uv run pytest tests/blocks tests/test_inserter_throughput.py tests/test_inserter_plan.py -q && uv run aitorio blocks build configs/F1.yaml -o out/F1 && uv run aitorio blocks check --blocks out/F1/blocks.json --require-inserter-plan` | `blocks.json`, `inserter_plan.json`, `out/gates/FI2.json` | exit 0; каждый порт throughput ≥ flow; fixture counts B1 20/86, B2 20/133; 0 infeasible; long-handed 2 | IT-19, IT-24 |
| **FI-3** Routing/validation/render | После Wave 7 (IT-19…22, IT-25) | `uv run aitorio build configs/F1.yaml && uv run aitorio verify out/F1/layout.json --strict && uv run pytest tests/validate tests/render -q && uv run aitorio render out/F1/layout.json --svg out/F1.svg` | `layout.json`, `validation.json`, `F1.svg`, `out/gates/FI3.json` | exit 0; 0 throughput/reach/lane; SVG data-атрибуты; headless OK; compact-фикстура улучшает area vs legacy | IT-30 |
| **FI-4** Full acceptance | После Wave 8 (IT-30, IT-32) | `uv run aitorio build configs/B0.yaml && uv run aitorio verify out/B0/layout.json --strict && uv run aitorio build configs/B1c.yaml && uv run aitorio build configs/B2c.yaml && uv run pytest tests/acceptance -q` | `out/gates/FI4.json`, `metrics.json`, `validation.json`, golden hashes | exit 0; B0 golden; B1c ≤1550; B2c ≤5200; throughput/reach 0; детерминизм | Закрытие фичи |

### 8.3. Встраивание в существующие G0–G7

| Существующий gate | Расширение | Что добавить | Не ломать |
|---|---|---|---|
| **G0** Foundations/CI | Юнит-тесты схемы/rates | `tests/data/test_inserter_stats.py`, `tests/test_inserter_throughput.py` в `pytest -m "not slow"` | старые тесты |
| **G1** Data | `data check --require-inserter-stats` | `inserter_stats.json`, long-handed 2/2 | старый registry |
| **G2** LP | Fixed-charge unit-тесты | `tests/lp/test_fixed_charge.py` | B0/B1 эталон |
| **G3** Blocks | `blocks check --require-inserter-plan` для types-v1 | `inserter_plan`, compact geometry | B0 legacy blocks |
| **G4** Placement | Area-target для B1c/B2c | `place --check-area`; `pareto` | старый SA |
| **G5** Routing | Compact build + verify | `B1c.yaml` в дополнение к B0/B1 | B0/B1 strict |
| **G6** Integration | Headless UI + SVG attrs | `test_headless` проверяет типы/compact | старые API |
| **G7** Acceptance | FI-4 | `tests/acceptance/test_inserter_types.py` | DoD |

**Правило:** G0–G7 не меняют свои команды для legacy B0/B1; FI-гейты
добавляются как отдельные проверки в `scripts/verify.sh` (флаг `--inserter`),
чтобы можно было прогнать фичу отдельно.

---

## 9. Метрики и приёмка

### 9.1. Целевые числа

| Run | Режим | Area target | Errors | Throughput/reach | Комментарий |
|---|---|---:|---:|---|---|
| **B0 legacy** | `legacy`, compact=None | **220 ±4** (≤224) | 0 / 0 | legacy-проверки выключены | Golden-геометрия; 7 портов > 0.84 не валят strict |
| **B0c** | `types-v1`, compact=true | ≤224 | 0 | 0 | Демонстрация full на малом кейсе; fast/parallel |
| **B1 legacy** | `legacy` | ≤1800 (текущий 1705) | 0 | выключены | Не менять существующий тест |
| **B1c** | `types-v1`, compact=true | **≤1550 must**, **≤1430 stretch** | 0 | 0 | XX1: 1705 → 1430–1550; блоки 714 → 480 |
| **B2 legacy** | `legacy` | ≤5650 (текущий 5609) | ≤4 (baseline) | выключены | Не увеличивать belt-ошибки |
| **B2c** | `types-v1`, compact=true | **≤5200 must**, **≤5000 stretch** | ≤4 (baseline) | 0 | XX1: −6…−11%; item-блоки 878 → 554 |
| **B3** | `types-v1`/legacy | ≤7081 +2% | ≤5 (baseline) | 0 | Без регрессии |
| **B4** | `types-v1`/legacy | ≤15429 +2% | ≤10 (baseline) | 0 | Без регрессии |

> «Baseline» — точное число из `out/gates/FI4.json` на момент старта фичи.
> Legacy B2–B4 сохраняют свои существующие `belt_unreachable`; фича не обязана
> их чинить, но не имеет права увеличивать.

### 9.2. Throughput-приёмка

- Для каждого порта: `Σ effective_throughput(type_i, bonus) ≥ flow - 1e-6`.
- B0: 7/7 портов > 0.84 — в legacy не проверяется; в B0c должны быть
  закрыты fast/parallel/bulk.
- B1: 20/86 > basic; 1 > fast 2.4 — в B1c 0 infeasible.
- B2: 20/133 > fast; max 7.5 — в B2c 0 infeasible, используются bulk/stack
  или параллельные fast.
- Код `inserter_throughput` — только `error`; `inserter_slack` — `info`.

### 9.3. Reach-приёмка

- `pickup_distance`/`drop_distance` берутся из прототипа; long-handed — ровно 2.
- Инсертер должен доставать до belt **и** machine на своих pickup/drop тайлах.
- `inserter_reach`, `inserter_pickup_distance`, `inserter_drop_distance` — 0
  ошибок на B1c/B2c/B3/B4.
- Long-handed с distance 1 → error `inserter_long_handed_geometry`.

### 9.4. Детерминизм

- 3 прогона `aitorio build` с одинаковым config+seed → одинаковый sha256
  `layout.json`, `blocks.json`, `inserter_stats.json`.
- Tie-break: `priority` → `items_per_s` → имя; сортировка портов
  `(side, role, item, y, x)`.
- Float-округление: `ceil(x - 1e-9)`; без `time`/`random` без seed.

### 9.5. UI/headless

- `/api/plan/options` содержит `inserters` (id/display/stats) и defaults.
- `POST /api/plan/build` с `inserter_types`/`compact_ports` создаёт run.
- Headless: выбрать 2 типа, compact, long-handed; проверить `window.__AITORIO_STATE__`
  и DOM; нет console errors.
- SVG: `data-inserter-type`, `data-pickup-distance`, `data-drop-distance`,
  `data-hand-size`, `data-throughput` на 100% инсертеров.

---

## 10. Тест-матрица

| Уровень | Что проверяем | Файлы | Команда | Gate |
|---|---|---|---|---|
| **Unit: data** | pickup/drop, long-handed 2/2, bulk/stack, items_per_s | `tests/data/test_inserter_stats.py` | `pytest tests/data -q` | FI-0 |
| **Unit: rates** | effective throughput, required_count, округление | `tests/test_inserter_throughput.py` | `pytest tests/test_inserter_throughput.py -q` | FI-0 |
| **Unit: config** | schema, legacy inference, deny, overrides | `tests/config/test_config_inserter.py` | `pytest tests/config -q` | FI-1 |
| **Unit: geometry** | compact W+2, port on bbox, stub in gap, long-handed, bulk 1×1, fluid | `tests/blocks/test_compact_geometry.py`, `test_long_handed.py`, `test_bulk_stack.py`, `test_fluid_compact.py` | `pytest tests/blocks -q` | FI-2 |
| **Unit: selection** | per-port type/count, lane, tie-break | `tests/test_inserter_selection.py`, `test_lane_assignment.py` | `pytest tests/test_inserter_selection.py -q` | FI-2 |
| **Unit: validation** | throughput/reach/lane/gap/type | `tests/validate/test_inserter_validation.py` | `pytest tests/validate -q` | FI-3 |
| **Unit: render** | SVG attrs, long-handed arm, bulk badge | `tests/render/test_inserter_render.py` | `pytest tests/render -q` | FI-3 |
| **Integration** | B0 legacy, B1c, B2c build+verify; `inserter_plan` 1:1 | `tests/acceptance/test_inserter_types.py`, `tests/benchmarks/` | `aitorio build ... && verify --strict` | FI-3/4 |
| **Headless** | plan UI, API options/build, tooltips, no console | `tests/web/test_headless.py`, `tests/web/test_plan_api.py` | `pytest tests/web -q` | FI-1/3 |
| **Pixel-smoke** | PNG non-empty; long-handed 2 tiles; bulk badge; no overlap | `tests/render/test_pixel_smoke.py` | `pytest tests/render -q` | FI-3 |
| **Benchmarks** | area B1c/B2c, throughput counts, transport | `scripts/bench_inserter.sh` | `bash scripts/bench_inserter.sh` | FI-4 |
| **Determinism** | 3 runs same hash | `tests/test_determinism.py` | `pytest tests/test_determinism.py -q` | FI-4 |
| **Migration** | old YAML/artifacts, `config migrate` | `tests/test_migration.py` | `pytest tests/test_migration.py -q` | FI-4 |
| **Fuzz** | битые config/registry → ошибка, не падение | `tests/test_fuzz.py` | `pytest tests/test_fuzz.py -q` | FI-4 |

---

## 11. Риски и митигации

| # | Риск | Вероятность | Влияние | Митигация |
|---|---|---|---|---|
| R1 | **B0 legacy regression** (gap=1, margin) | Высокая | Высокое | `inserter_model=legacy` + golden hash; compact только opt-in; отдельный B0c; G5 остаётся на B0 |
| R2 | **Routing в gap 1/2**: stub'ы недостижимы, long-handed не проходит | Высокая | Высокое | IT-18 резервирует коридоры; `bus_offset` 1/2; long-handed 2; fallback `belt_unreachable` не маскировать; B1c gate |
| R3 | **B2 throughput**: 20 портов > fast, max 7.5 | Высокая | Высокое | Bulk/stack + параллельные fast; `required_count`; split block; IT-15/19; B2c gate |
| R4 | **LP fixed-charge**: MILP дорогой/нестабильный | Средняя | Среднее | Continuous + heuristic по умолчанию; MILP флаг; лимит; детерминированный fallback |
| R5 | **Bulk/stack на низких рейтах** | Средняя | Низкое | Low-rate guard: выбирать fast/basic, если flow < fast.items_per_s; info `inserter_bulk_low_rate` |
| R6 | **Schema/UI**: старые `blocks.json`/`layout.json` ломаются | Средняя | Высокое | Optional-поля; defaults; round-trip тесты; `SCHEMA_VERSION` не бампать; migration |
| R7 | **Детерминизм**: tie-break/float/порядок | Средняя | Высокое | Явный tie-break; сортировка; `ceil(-1e-9)`; 3-run hash |
| R8 | **Long-handed 2.2** неправильно округляется до 3 | Средняя | Среднее | `ceil(abs(2.2))=3` — плохо; использовать `round`/`int` после проверки; тест ровно 2 |
| R9 | **Fluid compact**: pipe-порт конфликтует с item-инсертером | Средняя | Среднее | Fluid-only template; pipe на периметре; mixed → legacy; B2 тест |
| R10 | **Area target не достигается** (B1 ≤1430) | Средняя | Среднее | Must 1550 / stretch 1430; bus_offset/long-handed; если нет — зафиксировать 1550 и причину |
| R11 | **Headless/UI** ломается из-за новых полей | Низкая | Среднее | API backward compat; DOM selectors; `test_plan_api` + headless |
| R12 | **`inserter_deny`** меняет старое поведение | Низкая | Среднее | Warning/migration note; deny только filters; тест |
| R13 | **Performance** на B4 (110 машин, 227 инсертеров) | Средняя | Среднее | Кэш шаблонов; O(n) selection; не гонять MILP по умолчанию |
| R14 | **Несколько инсертеров на порт** не помещаются | Средняя | Среднее | Сначала count по свободным тайлам; затем split block; error с причиной |

---

## 12. Миграция и совместимость

### 12.1. Старые YAML

```yaml
# Было (B0–B4) — работает без изменений, legacy-режим
tiers:
  belt_max: transport-belt
  inserter_max: inserter
  inserter_deny: [fast-inserter]   # раньше игнорировался, теперь фильтрует
place:
  gap: 1
  margin: 4
```

```yaml
# Стало (types-v1)
tiers:
  belt_max: transport-belt
  inserter_types: [inserter, fast-inserter, long-handed-inserter]
  inserter_priority: [fast-inserter, inserter, long-handed-inserter]
  inserter_capacity_bonus: 1.0
  inserter_deny: []
place:
  compact_ports: true
  port_margin: 1
  bus_offset: 1          # 2 — дальняя шина + long-handed
  allow_long_handed: true
  allow_bulk: true
```

### 12.2. Правила

| Объект | Правило |
|---|---|
| `inserter_max` | Если `inserter_types` нет — `[inserter_max or "inserter"]`; если есть — `inserter_max` игнорируется с warning `deprecated_inserter_max` |
| `inserter_deny` | Всегда фильтрует resolved-список; если пусто — `ConfigError` с перечнем |
| `compact_ports` | `None` = legacy (margin 2); `true` = compact; `false` = явный legacy |
| `inserter_model` | Явно или inference: новые поля → `types-v1`, иначе `legacy` |
| `blocks.json` | Новые поля optional; старый файл без `inserter_plan` читается; при `types-v1` отсутствие плана → ошибка |
| `layout.json` | Новые поля optional; `meta.inserter_model`; старые вьюеры игнорируют |
| `SCHEMA_VERSION` | Остаётся `aitorio/1.0` для additive; бамп только при rename/remove |
| Golden B0 | Обновляется один раз; причина и hash — в `docs/02-status.md`/gate |
| `inserter_deny` | Поведение меняется (был no-op); отметить в release notes |

### 12.3. CLI

```bash
# Проверить старый конфиг
uv run aitorio config check configs/B0.yaml

# Мигрировать в types-v1 (с явными типами/compact)
uv run aitorio config migrate configs/B0.yaml --to types-v1 -o configs/B0c.yaml

# Прогнать фичу
uv run aitorio build configs/B1c.yaml
uv run aitorio verify out/B1c/layout.json --strict
```

---

## 13. Открытые вопросы и assumptions

| # | Вопрос/assumption | Статус |
|---|---|---|
| A1 | В 2.1.25 поля bulk/stack называются `stack_size`/`bulk`; проверить по dump. | **Assumption**, проверить в IT-01 |
| A2 | `items_per_s = rotation_speed × 60` — верхняя оценка; реальный throughput калибруется `capacity_bonus`. | **Assumption** |
| A3 | Basic 0.84, fast 2.4, long-handed 0.84; bulk/stack ≥4×. | **Assumption** по XX1/игре |
| A4 | Long-handed: `pickup=[0,-2]`, `insert=[0,2.2]` → модель 2/2. | **Факт из XX1**, подтвердить дампом |
| A5 | Compact default: `None` = legacy; UI новых планов пишет `true`. | **Решение** (D4) |
| A6 | B0 остаётся legacy; throughput-проверки в legacy выключены. | **Решение** (D5/D6) |
| A7 | B1c must ≤1550 / stretch ≤1430; B2c must ≤5200 / stretch ≤5000. | **Цель** на основе XX1; уточнить после IT-25 |
| A8 | Несколько инсертеров на порт разрешены; при нехватке — split block. | **Решение** |
| A9 | Fluid-only compact возможен; mixed fluid/item — legacy. | **Решение** (D9) |
| A10 | LP fixed-charge — continuous + heuristic; MILP по флагу. | **Решение** (D10) |
| A11 | Фильтры/circuit не моделируются; `filter_count` — только stats. | **Вне scope** |
| A12 | B2–B4 существующие `belt_unreachable` не обязаны быть исправлены этой фичей. | **Ограничение** |
| A13 | `inserter_priority` — порядок предпочтения типов, не игровой priority. | **Уточнение** |
| A14 | `capacity_bonus` — множитель к `items_per_s`; stack/bulk default 4.0, конфиг может переопределить. | **Assumption** |

---

## 14. Definition of Done (full-фича)

- [ ] **Данные:** `registry.json` содержит полные stats; long-handed 2/2;
      basic/fast/long/bulk/stack; `inserter_stats.json` детерминирован.
- [ ] **Конфиг:** `inserter_types`, `inserter_priority`, `inserter_capacity_bonus`,
      `inserter_deny`, overrides, `compact_ports`, `port_margin`, `bus_offset`,
      `allow_long_handed`, `allow_bulk`; старые YAML работают.
- [ ] **Выбор:** каждый порт получает тип/количество; `Σ throughput ≥ flow`;
      B0c 7/7, B1c 20/86, B2c 20/133 обработаны; 0 infeasible на full-конфигах.
- [ ] **Геометрия:** compact margin 1; stub/шина в gap; long-handed 2;
      bulk/stack 1×1; fluid-only compact; row-шаблоны для всех типов.
- [ ] **Routing:** B1c gap 1/2 без `belt_unreachable`; B0 legacy без изменений;
      коридоры зарезервированы.
- [ ] **Validation:** `inserter_throughput`, `inserter_reach`,
      `inserter_pickup_distance`, `inserter_drop_distance`, `inserter_lane`,
      `inserter_type_not_allowed`, `inserter_count`, `gap_too_small_for_bus`,
      `inserter_plan_mismatch`; 0 ошибок на B1c/B2c/B3/B4.
- [ ] **Метрики:** `inserter_by_type`, `inserter_throughput`, `inserter_slack`,
      `blocks_by_template`, area; отчёт читается.
- [ ] **Render:** SVG data-атрибуты; PNG long-handed/bulk; вьюер tooltips;
      headless зелёный.
- [ ] **Placement/SA:** area-aware cost; 100 прогонов без перекрытий;
      B1c ≤1550, B2c ≤5200; детерминизм.
- [ ] **LP/fluid:** fixed-charge; fluid sizing; LP↔layout; B0–B2 решаются.
- [ ] **Бенчмарки:** B0 legacy golden; B0c/B1c/B2c; B3/B4 без регрессии.
- [ ] **Миграция:** `config migrate`; старые `blocks.json`/`layout.json`
      читаются; `inserter_deny` задокументирован.
- [ ] **Гейты:** FI-0…FI-4 зелёные; G0–G7 не сломаны; `scripts/verify.sh`
      зелёный; артефакты в `out/gates/`.
- [ ] **Детерминизм:** 3 прогона → одинаковый hash.
- [ ] **Документация:** этот план, `docs/02-status.md`-дельта, migration note,
      DoD-чеклист.

---

## Приложение A. Быстрый чек-лист проверки

```bash
# 1. Данные/модель
uv run pytest tests/data/test_inserter_stats.py -q
uv run aitorio data check --registry out/registry.json --require-inserter-stats

# 2. Конфиг/UI
uv run pytest tests/config tests/web/test_plan_api.py -q
uv run aitorio config check configs/B1c.yaml

# 3. Блоки/выбор
uv run pytest tests/blocks tests/test_inserter_throughput.py -q
uv run aitorio blocks build configs/F1.yaml -o out/F1
uv run aitorio blocks check --blocks out/F1/blocks.json --require-inserter-plan

# 4. Routing/validation/render
uv run aitorio build configs/F1.yaml
uv run aitorio verify out/F1/layout.json --strict
uv run aitorio render out/F1/layout.json --svg out/F1.svg

# 5. Финальная приёмка
uv run aitorio build configs/B0.yaml && uv run aitorio verify out/B0/layout.json --strict
uv run aitorio build configs/B2c.yaml
uv run pytest tests/acceptance -q
```

**Ожидаемый результат:** exit 0 на всех командах; B0 legacy — 0 errors/0
warnings; B1c/B2c — 0 throughput/reach/lane; area в целях; SVG валиден;
hash стабилен.
